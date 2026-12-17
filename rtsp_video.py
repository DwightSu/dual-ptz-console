"""Threaded RTSP-to-MJPEG video worker and snapshot manager using OpenCV."""

from __future__ import annotations

import os
import threading
import time
from typing import Iterator

# Configure OpenCV FFmpeg backend for low-latency TCP RTSP before opening streams.
os.environ.setdefault(
    "OPENCV_FFMPEG_CAPTURE_OPTIONS",
    "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|max_delay;500000",
)

import cv2


class RtspStreamWorker:
    """Maintains one RTSP VideoCapture on demand and encodes JPEG frames."""

    def __init__(self, key: str, profile: str, rtsp_url: str, max_width: int = 1280):
        self.key = key
        self.profile = profile
        self.rtsp_url = rtsp_url
        self.max_width = max_width

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._viewers = 0
        self._last_demand = 0.0
        self._running = False
        self._thread: threading.Thread | None = None

        self.latest_jpeg: bytes | None = None
        self.frame_seq: int = 0
        self.fps: float = 0.0
        self.resolution: str = ""
        self.connected: bool = False
        self.last_error: str = ""

    def acquire(self) -> None:
        with self._lock:
            self._viewers += 1
            self._last_demand = time.monotonic()
            self._ensure_started_locked()

    def release(self) -> None:
        with self._lock:
            self._viewers = max(0, self._viewers - 1)
            self._last_demand = time.monotonic()

    def ensure_active(self) -> None:
        with self._lock:
            self._last_demand = time.monotonic()
            self._ensure_started_locked()

    def _ensure_started_locked(self) -> None:
        if not self._running:
            self._running = True
            self._thread = threading.Thread(target=self._run, name=f"rtsp-{self.key}-{self.profile}", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._cond.notify_all()

    def wait_frame(self, last_seq: int, timeout: float = 2.0) -> tuple[int, bytes | None]:
        with self._lock:
            self._last_demand = time.monotonic()
            self._ensure_started_locked()
            if self.frame_seq == last_seq:
                self._cond.wait_for(lambda: self.frame_seq != last_seq or not self._running, timeout=timeout)
            return self.frame_seq, self.latest_jpeg

    def _run(self) -> None:
        cap: cv2.VideoCapture | None = None
        fps_count = 0
        fps_t0 = time.monotonic()
        try:
            while True:
                with self._lock:
                    if not self._running:
                        break
                    if self._viewers == 0 and (time.monotonic() - self._last_demand) > 15.0:
                        self._running = False
                        break

                if cap is None or not cap.isOpened():
                    if cap is not None:
                        cap.release()
                    cap = cv2.VideoCapture(self.rtsp_url, cv2.CAP_FFMPEG)
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    if not cap.isOpened():
                        with self._lock:
                            self.connected = False
                            self.last_error = "RTSP open failed"
                        time.sleep(1.5)
                        continue

                ok, frame = cap.read()
                if not ok or frame is None:
                    with self._lock:
                        self.connected = False
                        self.last_error = "RTSP read failed"
                    cap.release()
                    cap = None
                    time.sleep(0.5)
                    continue

                h, w = frame.shape[:2]
                if w > self.max_width:
                    scale = self.max_width / float(w)
                    frame = cv2.resize(frame, (self.max_width, int(h * scale)), interpolation=cv2.INTER_AREA)

                enc_ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
                if not enc_ok:
                    continue

                fps_count += 1
                now = time.monotonic()
                dt = now - fps_t0
                jpeg_bytes = buf.tobytes()

                with self._lock:
                    self.latest_jpeg = jpeg_bytes
                    self.frame_seq += 1
                    self.connected = True
                    self.last_error = ""
                    self.resolution = f"{w}x{h}"
                    if dt >= 1.0:
                        self.fps = round(fps_count / dt, 1)
                        fps_count = 0
                        fps_t0 = now
                    self._cond.notify_all()
        finally:
            if cap is not None:
                cap.release()
            with self._lock:
                self.connected = False
                self._running = False


class RtspStreamManager:
    """Manages RTSP stream workers for all cameras and stream profiles."""

    def __init__(self, controller):
        self.controller = controller
        self._lock = threading.Lock()
        self._workers: dict[tuple[str, str], RtspStreamWorker] = {}

    def get_worker(self, cam_key: str, profile: str = "sub") -> RtspStreamWorker:
        prof = "main" if profile == "main" else "sub"
        with self._lock:
            k = (cam_key, prof)
            worker = self._workers.get(k)
            if worker is None:
                cam = self.controller.get(cam_key)
                url = cam.get_rtsp_url(prof, with_credentials=True)
                max_w = 1280 if prof == "main" else 960
                worker = RtspStreamWorker(cam_key, prof, url, max_width=max_w)
                self._workers[k] = worker
            return worker

    def get_snapshot(self, cam_key: str, profile: str = "sub", timeout: float = 5.0) -> bytes | None:
        worker = self.get_worker(cam_key, profile)
        worker.ensure_active()
        if worker.latest_jpeg is not None:
            return worker.latest_jpeg
        deadline = time.monotonic() + timeout
        seq = worker.frame_seq
        while time.monotonic() < deadline:
            seq, jpg = worker.wait_frame(seq, timeout=max(0.2, deadline - time.monotonic()))
            if jpg is not None:
                return jpg
        return None

    def iter_mjpeg(self, cam_key: str, profile: str = "sub") -> Iterator[bytes]:
        worker = self.get_worker(cam_key, profile)
        worker.acquire()
        seq = 0
        try:
            while True:
                seq, jpg = worker.wait_frame(seq, timeout=3.0)
                if jpg is not None:
                    yield jpg
        finally:
            worker.release()

    def status(self) -> dict:
        with self._lock:
            out = {}
            for (cam_key, prof), w in self._workers.items():
                out[f"{cam_key}:{prof}"] = {
                    "connected": w.connected,
                    "fps": w.fps,
                    "resolution": w.resolution,
                    "viewers": w._viewers,
                    "error": w.last_error,
                }
            return out

    def stop_all(self) -> None:
        with self._lock:
            for w in self._workers.values():
                w.stop()
