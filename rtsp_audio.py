"""ONVIF RTSP Backchannel two-way audio engine (PCMA RX + PCMU TX over RTSP TCP)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import socket
import struct
import threading
import time
from typing import Callable

import numpy as np


def _build_alaw_decode_lut() -> np.ndarray:
    """Build 256-entry ITU-T G.711 A-law -> int16 lookup table."""
    lut = np.zeros(256, dtype=np.int16)
    for idx in range(256):
        a = idx ^ 0x55
        t = (a & 0x0F) << 4
        seg = (a & 0x70) >> 4
        if seg == 0:
            t += 8
        elif seg == 1:
            t += 0x108
        else:
            t = (t + 0x108) << (seg - 1)
        lut[idx] = t if (a & 0x80) else -t
    return lut


_ALAW_DECODE_LUT = _build_alaw_decode_lut()
_ULAW_EXP_LUT = np.array([
    0, 0, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 3, 3, 3, 3,
    4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4,
    5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5,
    5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5,
    6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6,
    6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6,
    6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6,
    6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
    7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7,
], dtype=np.uint8)


def pcma_to_pcm16(payload: bytes) -> bytes:
    """Decode G.711 A-law bytes into 8000 Hz Int16 LE PCM."""
    if not payload:
        return b""
    arr = np.frombuffer(payload, dtype=np.uint8)
    return _ALAW_DECODE_LUT[arr].tobytes()


def pcm16_to_pcmu(pcm_bytes: bytes) -> bytes:
    """Encode 8000 Hz Int16 LE PCM into ITU-T G.711 u-law bytes."""
    if not pcm_bytes:
        return b""
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.int32)
    sign = np.where(samples < 0, 0x80, 0x00)
    mag = np.abs(samples)
    mag = np.minimum(mag, 32635) + 0x84
    exp = _ULAW_EXP_LUT[(mag >> 7) & 0xFF].astype(np.int32)
    mantissa = (mag >> (exp + 3)) & 0x0F
    ulaw = (~(sign | (exp << 4) | mantissa)) & 0xFF
    return ulaw.astype(np.uint8).tobytes()


class OnvifBackchannelAudio:
    """Manages an RTSP TCP session with ONVIF backchannel for full-duplex audio."""

    def __init__(self, camera):
        self.camera = camera
        self._lock = threading.Lock()
        self._listeners: dict[int, tuple[asyncio.AbstractEventLoop, Callable[[bytes], None]]] = {}
        self._listening: set[int] = set()
        self._talkers: set[int] = set()
        self._next_client_id = 1

        self._tx_buf = bytearray()
        self._tx_cond = threading.Condition(self._lock)

        self._running = False
        self._thread: threading.Thread | None = None

        self.rtsp_state: str = "idle"
        self.last_error: str = ""
        self.rx_packets: int = 0
        self.tx_packets: int = 0
        self.rx_level: float = 0.0
        self.tx_level: float = 0.0

    def register_client(self, loop: asyncio.AbstractEventLoop, on_pcm: Callable[[bytes], None]) -> int:
        with self._lock:
            cid = self._next_client_id
            self._next_client_id += 1
            self._listeners[cid] = (loop, on_pcm)
            return cid

    def unregister_client(self, cid: int) -> None:
        with self._lock:
            self._listeners.pop(cid, None)
            self._listening.discard(cid)
            self._talkers.discard(cid)
            self._check_idle_locked()
            if not self._talkers:
                self._tx_buf.clear()

    def set_client_listen(self, cid: int, enabled: bool) -> None:
        with self._lock:
            if enabled:
                self._listening.add(cid)
                self._ensure_started_locked()
            else:
                self._listening.discard(cid)
                self._check_idle_locked()

    def set_client_talk(self, cid: int, enabled: bool) -> None:
        with self._lock:
            if enabled:
                self._talkers.add(cid)
                self._ensure_started_locked()
            else:
                self._talkers.discard(cid)
                if not self._talkers:
                    self._tx_buf.clear()
                self._check_idle_locked()

    def _check_idle_locked(self) -> None:
        if not self._listening and not self._talkers:
            self._running = False
            self._tx_cond.notify_all()

    def _ensure_started_locked(self) -> None:
        if not self._running:
            self._running = True
            self.rtsp_state = "connecting"
            self.last_error = ""
            self._thread = threading.Thread(target=self._session_loop, name="rtsp-backchannel", daemon=True)
            self._thread.start()

    def push_tx_pcm(self, pcm_bytes: bytes) -> None:
        """Accept raw 8000 Hz Int16 LE PCM from browser mic."""
        if not pcm_bytes:
            return
        # Ensure even byte count for int16
        if len(pcm_bytes) % 2:
            pcm_bytes = pcm_bytes[:-1]
        if not pcm_bytes:
            return
        arr = np.frombuffer(pcm_bytes, dtype=np.int16)
        rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)) / 32768.0) if len(arr) else 0.0
        with self._lock:
            if not self._talkers:
                return
            self.tx_level = min(1.0, rms * 3.0)
            self._tx_buf.extend(pcm_bytes)
            # Cap latency buffer at ~200ms (3200 bytes)
            if len(self._tx_buf) > 3200:
                del self._tx_buf[: len(self._tx_buf) - 3200]
            self._tx_cond.notify_all()

    def status_dict(self) -> dict:
        with self._lock:
            return {
                "rtsp_state": self.rtsp_state,
                "error": self.last_error,
                "rx_packets": self.rx_packets,
                "tx_packets": self.tx_packets,
                "rx_level": round(self.rx_level, 3),
                "tx_level": round(self.tx_level, 3),
                "talkers": len(self._talkers),
                "clients": len(self._listeners),
            }

    def _dispatch_rx_pcm(self, pcm: bytes) -> None:
        if not pcm:
            return
        arr = np.frombuffer(pcm, dtype=np.int16)
        rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)) / 32768.0) if len(arr) else 0.0
        with self._lock:
            self.rx_packets += 1
            self.rx_level = min(1.0, rms * 3.0)
            targets = [self._listeners[cid] for cid in self._listening if cid in self._listeners]
        for loop, cb in targets:
            if not loop.is_closed():
                loop.call_soon_threadsafe(cb, pcm)

    @staticmethod
    def _digest_header(username: str, password: str, realm: str, nonce: str, method: str, uri: str) -> str:
        ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()
        resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()
        return f'Digest username="{username}", realm="{realm}", nonce="{nonce}", uri="{uri}", response="{resp}"'

    @staticmethod
    def _parse_sdp_tracks(sdp: str, base_uri: str) -> tuple[str, str]:
        """Return (rx_audio_control_uri, tx_backchannel_control_uri)."""
        rx_ctrl = ""
        tx_ctrl = ""
        cur_media = ""
        cur_dir = ""
        cur_ctrl = ""
        cur_fmts = ""

        def _resolve(ctrl: str) -> str:
            if not ctrl:
                return ""
            if ctrl.startswith("rtsp://"):
                return ctrl
            return base_uri.rstrip("/") + "/" + ctrl.lstrip("/")

        def _flush():
            nonlocal rx_ctrl, tx_ctrl
            if cur_media == "audio" and cur_ctrl:
                if cur_dir == "sendonly" or ("0" in cur_fmts.split() and cur_dir != "recvonly"):
                    if not tx_ctrl:
                        tx_ctrl = _resolve(cur_ctrl)
                else:
                    if not rx_ctrl:
                        rx_ctrl = _resolve(cur_ctrl)

        for raw_line in sdp.splitlines():
            line = raw_line.strip()
            if line.startswith("m="):
                _flush()
                parts = line[2:].split()
                cur_media = parts[0] if parts else ""
                cur_fmts = " ".join(parts[3:]) if len(parts) > 3 else ""
                cur_dir = ""
                cur_ctrl = ""
            elif cur_media == "audio":
                if line in ("a=sendonly", "a=recvonly", "a=sendrecv"):
                    cur_dir = line[2:]
                elif line.startswith("a=control:"):
                    cur_ctrl = line.split(":", 1)[1].strip()
        _flush()
        return rx_ctrl or (base_uri.rstrip("/") + "/trackID=2"), tx_ctrl or (base_uri.rstrip("/") + "/trackID=4")

    def _session_loop(self) -> None:
        while True:
            with self._lock:
                if not self._running:
                    self.rtsp_state = "idle"
                    self.rx_level = 0.0
                    self.tx_level = 0.0
                    return
            try:
                self._run_one_rtsp_session()
            except Exception as exc:
                with self._lock:
                    self.rtsp_state = "error"
                    self.last_error = str(exc)
                time.sleep(1.5)

    def _run_one_rtsp_session(self) -> None:
        # Ensure camera TwoWayAudio channel is enabled (helpful on some Hikvision-based FW).
        try:
            self.camera.set_audio_config(enabled=True)
        except Exception:
            pass

        ip = self.camera.ip
        port = self.camera.cfg.get("rtsp_port", 554)
        user = self.camera.username
        pwd = self.camera.password
        raw_uri = self.camera.get_rtsp_url("sub", with_credentials=False)
        # Strip query params if needed; clean RTSP path works cleanly for DESCRIBE/SETUP.
        uri = raw_uri.split("?")[0]

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5.0)
        sock.connect((ip, port))
        recv_buf = bytearray()
        cseq = 1
        realm = ""
        nonce = ""
        session_id = ""
        rx_channel = 0
        tx_channel = 2

        def _read_exact(n: int) -> bytes:
            while len(recv_buf) < n:
                chunk = sock.recv(8192)
                if not chunk:
                    raise ConnectionError("RTSP socket closed")
                recv_buf.extend(chunk)
            out = bytes(recv_buf[:n])
            del recv_buf[:n]
            return out

        def _read_rtsp_response() -> tuple[str, str]:
            # Skip any interleaved '$' packets while waiting for an RTSP reply.
            while True:
                if len(recv_buf) == 0:
                    chunk = sock.recv(8192)
                    if not chunk:
                        raise ConnectionError("RTSP socket closed")
                    recv_buf.extend(chunk)
                if recv_buf[0] == 0x24:  # '$'
                    while len(recv_buf) < 4:
                        recv_buf.extend(sock.recv(8192))
                    plen = struct.unpack("!H", recv_buf[2:4])[0]
                    del recv_buf[:4]
                    _read_exact(plen)
                    continue
                idx = recv_buf.find(b"\r\n\r\n")
                if idx == -1:
                    chunk = sock.recv(8192)
                    if not chunk:
                        raise ConnectionError("RTSP socket closed")
                    recv_buf.extend(chunk)
                    continue
                head_bytes = bytes(recv_buf[:idx])
                del recv_buf[: idx + 4]
                head = head_bytes.decode("utf-8", "ignore")
                m = re.search(r"Content-Length:\s*(\d+)", head, re.I)
                body = _read_exact(int(m.group(1))).decode("utf-8", "ignore") if m else ""
                return head, body

        def _send_req(method: str, req_uri: str, extra: list[str] | None = None) -> tuple[str, str]:
            nonlocal cseq, realm, nonce
            for attempt in range(2):
                lines = [f"{method} {req_uri} RTSP/1.0", f"CSeq: {cseq}", "Require: www.onvif.org/ver20/backchannel"]
                cseq += 1
                if realm and nonce:
                    lines.append(f"Authorization: {self._digest_header(user, pwd, realm, nonce, method, req_uri)}")
                if extra:
                    lines.extend(extra)
                sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
                head, body = _read_rtsp_response()
                status_line = head.splitlines()[0] if head else ""
                if " 401 " in status_line and attempt == 0:
                    rm = re.search(r'realm="([^"]+)"', head)
                    nm = re.search(r'nonce="([^"]+)"', head)
                    if rm and nm:
                        realm, nonce = rm.group(1), nm.group(1)
                        continue
                return head, body
            raise RuntimeError("RTSP auth failed")

        try:
            head, sdp = _send_req("DESCRIBE", uri, ["Accept: application/sdp"])
            if " 200 " not in head.splitlines()[0]:
                raise RuntimeError(f"DESCRIBE failed: {head.splitlines()[0]}")

            m_base = re.search(r"Content-Base:\s*(\S+)", head, re.I)
            base_uri = m_base.group(1).strip() if m_base else (uri + "/")
            rx_ctrl, tx_ctrl = self._parse_sdp_tracks(sdp, base_uri)

            h2, _ = _send_req("SETUP", rx_ctrl, [f"Transport: RTP/AVP/TCP;unicast;interleaved={rx_channel}-{rx_channel + 1}"])
            if " 200 " not in h2.splitlines()[0]:
                raise RuntimeError(f"SETUP RX failed: {h2.splitlines()[0]}")
            sm = re.search(r"Session:\s*([^;\r\n]+)", h2)
            if not sm:
                raise RuntimeError("Missing RTSP Session header")
            session_id = sm.group(1).strip()

            h4, _ = _send_req(
                "SETUP",
                tx_ctrl,
                [f"Transport: RTP/AVP/TCP;unicast;interleaved={tx_channel}-{tx_channel + 1}", f"Session: {session_id}"],
            )
            if " 200 " not in h4.splitlines()[0]:
                raise RuntimeError(f"SETUP TX backchannel failed: {h4.splitlines()[0]}")

            hp, _ = _send_req("PLAY", base_uri, [f"Session: {session_id}", "Range: npt=0.000-"])
            if " 200 " not in hp.splitlines()[0]:
                raise RuntimeError(f"PLAY failed: {hp.splitlines()[0]}")

            with self._lock:
                self.rtsp_state = "streaming"
                self.last_error = ""

            sock.settimeout(0.02)
            tx_seq = 1
            tx_ts = 0
            tx_ssrc = int.from_bytes(os.urandom(4), "big")
            next_tx_time = time.monotonic()
            next_keepalive = time.monotonic() + 25.0

            while True:
                with self._lock:
                    if not self._running:
                        break
                    talking = bool(self._talkers)

                # 1. Read incoming interleaved RTP frames & RTSP responses
                try:
                    chunk = sock.recv(16384)
                    if not chunk:
                        raise ConnectionError("RTSP peer disconnected")
                    recv_buf.extend(chunk)
                except socket.timeout:
                    pass

                while len(recv_buf) >= 4:
                    if recv_buf[0] == 0x24:  # '$'
                        ch = recv_buf[1]
                        plen = struct.unpack("!H", recv_buf[2:4])[0]
                        if len(recv_buf) < 4 + plen:
                            break
                        pkt = bytes(recv_buf[4 : 4 + plen])
                        del recv_buf[: 4 + plen]
                        if ch == rx_channel and len(pkt) > 12:
                            self._handle_rx_rtp(pkt)
                    elif recv_buf.startswith(b"RTSP/1.0"):
                        idx = recv_buf.find(b"\r\n\r\n")
                        if idx == -1:
                            break
                        del recv_buf[: idx + 4]
                    else:
                        nxt = recv_buf.find(b"$")
                        if nxt == -1:
                            recv_buf.clear()
                        else:
                            del recv_buf[:nxt]

                # 2. Send 20ms-paced PCMU backchannel RTP packets while talking
                now = time.monotonic()
                if talking:
                    if now >= next_tx_time:
                        pcm_chunk = None
                        with self._lock:
                            if len(self._tx_buf) >= 320:
                                pcm_chunk = bytes(self._tx_buf[:320])
                                del self._tx_buf[:320]
                        if pcm_chunk is not None:
                            ulaw = pcm16_to_pcmu(pcm_chunk)
                            rtp = struct.pack("!BBHII", 0x80, 0, tx_seq & 0xFFFF, tx_ts & 0xFFFFFFFF, tx_ssrc) + ulaw
                            frame = b"$" + bytes([tx_channel]) + struct.pack("!H", len(rtp)) + rtp
                            sock.sendall(frame)
                            tx_seq += 1
                            tx_ts += 160
                            with self._lock:
                                self.tx_packets += 1
                            next_tx_time += 0.020
                            if now - next_tx_time > 0.1:
                                next_tx_time = now
                        else:
                            next_tx_time = now + 0.010
                else:
                    next_tx_time = now
                    with self._lock:
                        self.tx_level = 0.0

                # 3. RTSP Keepalive
                if now >= next_keepalive:
                    lines = [f"GET_PARAMETER {base_uri} RTSP/1.0", f"CSeq: {cseq}", f"Session: {session_id}"]
                    cseq += 1
                    if realm and nonce:
                        lines.append(f"Authorization: {self._digest_header(user, pwd, realm, nonce, 'GET_PARAMETER', base_uri)}")
                    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
                    next_keepalive = now + 25.0

            # Clean TEARDOWN on stop
            try:
                sock.settimeout(1.5)
                lines = [f"TEARDOWN {base_uri} RTSP/1.0", f"CSeq: {cseq}", f"Session: {session_id}"]
                if realm and nonce:
                    lines.append(f"Authorization: {self._digest_header(user, pwd, realm, nonce, 'TEARDOWN', base_uri)}")
                sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
            except Exception:
                pass
        finally:
            sock.close()

    def _handle_rx_rtp(self, pkt: bytes) -> None:
        v_p_x_cc = pkt[0]
        pt = pkt[1] & 0x7F
        cc = v_p_x_cc & 0x0F
        offset = 12 + cc * 4
        if v_p_x_cc & 0x10:  # Extension header
            if len(pkt) < offset + 4:
                return
            ext_words = struct.unpack("!H", pkt[offset + 2 : offset + 4])[0]
            offset += 4 + ext_words * 4
        end = len(pkt)
        if v_p_x_cc & 0x20:  # Padding
            pad = pkt[-1]
            if pad < end - offset:
                end -= pad
        if end <= offset:
            return
        payload = pkt[offset:end]
        if pt == 8:  # PCMA
            pcm = pcma_to_pcm16(payload)
            self._dispatch_rx_pcm(pcm)
