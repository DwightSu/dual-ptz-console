"""Asyncio HTTP/1.1 + RFC 6455 WebSocket server for the Dual-Camera ONVIF Console."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import struct
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import config
from onvif_client import DualPtzController
from rtsp_audio import OnvifBackchannelAudio
from rtsp_video import RtspStreamManager

STATIC_DIR = Path(__file__).resolve().parent / "static"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_pack(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


async def _ws_recv(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    try:
        hdr = await reader.readexactly(2)
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    mask_key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length else b""
    if masked and payload:
        arr = bytearray(payload)
        for i in range(len(arr)):
            arr[i] ^= mask_key[i & 3]
        payload = bytes(arr)
    return opcode, payload


class ConsoleServer:
    """Hosts the web UI, REST APIs, MJPEG streams, and WebSocket audio bridge."""

    def __init__(self):
        self.controller = DualPtzController()
        self.videos = RtspStreamManager(self.controller)
        self.audio = OnvifBackchannelAudio(self.controller.get("visible"))

    async def start(self) -> None:
        print("正在初始化双目摄像头 ONVIF / RTSP 服务...")
        statuses = await asyncio.to_thread(self.controller.initialize_all)
        for k, st in statuses.items():
            print(f"  [{k}] {st['ip']} online={st['online']} onvif_ok={st['onvif_ok']} err={st['last_error']}")

        server = await asyncio.start_server(
            self.handle_client,
            config.SERVER_HOST,
            config.SERVER_PORT,
            reuse_address=True,
        )
        print(f"双目云台控制台已启动: http://127.0.0.1:{config.SERVER_PORT}")
        async with server:
            await server.serve_forever()

    @staticmethod
    async def _send_response(
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        content_type: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        hdrs = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                hdrs.append(f"{k}: {v}")
        writer.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("utf-8") + body)
        await writer.drain()

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        await self._send_response(writer, status, "OK" if status < 400 else "Error", "application/json; charset=utf-8", body)

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            writer.close()
            return

        lines = raw_head.decode("utf-8", "ignore").split("\r\n")
        if not lines or len(lines[0].split(" ")) < 2:
            writer.close()
            return
        method, raw_target = lines[0].split(" ")[:2]
        headers: dict[str, str] = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        parsed = urlparse(raw_target)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # Handle WebSocket upgrade
        if path == "/ws/audio" and headers.get("upgrade", "").lower() == "websocket":
            await self._handle_ws_audio(reader, writer, headers)
            return

        # Read request body if Content-Length present
        body_bytes = b""
        clen = int(headers.get("content-length", "0") or "0")
        if clen > 0:
            try:
                body_bytes = await asyncio.wait_for(reader.readexactly(min(clen, 1024 * 1024)), timeout=5.0)
            except Exception:
                writer.close()
                return

        try:
            if method == "GET" and path in ("/", "/index.html"):
                html_path = STATIC_DIR / "index.html"
                data = html_path.read_bytes()
                await self._send_response(writer, 200, "OK", "text/html; charset=utf-8", data)
                return

            if method == "GET" and path == "/api/status":
                if qs.get("refresh", ["0"])[0] == "1":
                    await asyncio.to_thread(self.controller.initialize_all)
                payload = {
                    "cameras": {k: c.status_dict() for k, c in self.controller.cameras.items()},
                    "streams": self.videos.status(),
                    "audio": self.audio.status_dict(),
                }
                await self._send_json(writer, 200, payload)
                return

            if method == "GET" and path.startswith("/api/video/"):
                cam_key = path.split("/")[-1]
                prof = qs.get("profile", [self.controller.get(cam_key).cfg.get("default_profile", "sub")])[0]
                await self._handle_mjpeg(writer, cam_key, prof)
                return

            if method == "GET" and path.startswith("/api/snapshot/"):
                cam_key = path.split("/")[-1]
                prof = qs.get("profile", [self.controller.get(cam_key).cfg.get("default_profile", "sub")])[0]
                jpg = await asyncio.to_thread(self.videos.get_snapshot, cam_key, prof, 6.0)
                if jpg is None:
                    await self._send_json(writer, 503, {"ok": False, "error": "Camera snapshot timeout"})
                else:
                    await self._send_response(writer, 200, "OK", "image/jpeg", jpg)
                return

            if method == "POST" and path == "/api/ptz/move":
                req = json.loads(body_bytes.decode("utf-8") or "{}")
                res = await asyncio.to_thread(
                    self.controller.ptz_move,
                    req.get("target", "auto"),
                    float(req.get("pan", 0.0)),
                    float(req.get("tilt", 0.0)),
                    float(req.get("zoom", 0.0)),
                )
                await self._send_json(writer, 200 if res.get("ok") else 502, res)
                return

            if method == "POST" and path == "/api/ptz/stop":
                req = json.loads(body_bytes.decode("utf-8") or "{}")
                res = await asyncio.to_thread(self.controller.ptz_stop, req.get("target", "auto"))
                await self._send_json(writer, 200 if res.get("ok") else 502, res)
                return

            if method == "GET" and path == "/api/ptz/presets":
                target = qs.get("target", ["thermal"])[0]
                presets = await asyncio.to_thread(self.controller.get(target).get_presets)
                await self._send_json(writer, 200, {"ok": True, "target": target, "presets": presets})
                return

            if method == "POST" and path == "/api/ptz/preset":
                req = json.loads(body_bytes.decode("utf-8") or "{}")
                target = req.get("target", "thermal")
                action = req.get("action", "goto")
                cam = self.controller.get(target)
                if action == "goto":
                    res = await asyncio.to_thread(cam.goto_preset, str(req.get("token", "1")))
                elif action == "set":
                    res = await asyncio.to_thread(cam.set_preset, str(req.get("name", "")), req.get("token"))
                elif action == "remove":
                    res = await asyncio.to_thread(cam.remove_preset, str(req.get("token", "")))
                else:
                    res = {"ok": False, "error": f"Unknown preset action: {action}"}
                await self._send_json(writer, 200 if res.get("ok") else 400, res)
                return

            if method == "GET" and path == "/api/light/status":
                st = await asyncio.to_thread(self.controller.light_status)
                await self._send_json(writer, 200, {"ok": True, "status": st})
                return

            if method == "POST" and path == "/api/light":
                req = json.loads(body_bytes.decode("utf-8") or "{}")
                res = await asyncio.to_thread(
                    self.controller.set_light,
                    req.get("action"),
                    req.get("mode"),
                    int(req.get("white_brightness", 60)),
                    int(req.get("ir_brightness", 60)),
                    req.get("relay_id"),
                    req.get("relay_active"),
                    req.get("ircut_mode"),
                    req.get("channel"),
                    req.get("enabled"),
                    req.get("brightness"),
                )
                await self._send_json(writer, 200 if res.get("ok") else 502, res)
                return

            if method == "GET" and path == "/api/audio/config":
                cfg = await asyncio.to_thread(self.controller.get("visible").get_audio_config)
                await self._send_json(writer, 200, {"ok": True, "config": cfg, "rtsp": self.audio.status_dict()})
                return

            if method == "POST" and path == "/api/audio/config":
                req = json.loads(body_bytes.decode("utf-8") or "{}")
                res = await asyncio.to_thread(
                    self.controller.get("visible").set_audio_config,
                    req.get("speaker_volume"),
                    req.get("mic_volume"),
                    req.get("noise_reduce"),
                    True,
                )
                await self._send_json(writer, 200 if res.get("ok") else 502, res)
                return

            await self._send_json(writer, 404, {"ok": False, "error": f"Not found: {path}"})
        except KeyError as exc:
            await self._send_json(writer, 404, {"ok": False, "error": str(exc)})
        except Exception as exc:
            await self._send_json(writer, 500, {"ok": False, "error": str(exc)})
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_mjpeg(self, writer: asyncio.StreamWriter, cam_key: str, profile: str) -> None:
        worker = self.videos.get_worker(cam_key, profile)
        worker.acquire()
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: multipart/x-mixed-replace; boundary=frame\r\n"
            b"Cache-Control: no-store, no-cache\r\n"
            b"Pragma: no-cache\r\n"
            b"Connection: close\r\n\r\n"
        )
        await writer.drain()
        seq = 0
        try:
            while True:
                seq, jpg = await asyncio.to_thread(worker.wait_frame, seq, 2.5)
                if jpg is None:
                    continue
                part = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                    + jpg
                    + b"\r\n"
                )
                writer.write(part)
                await writer.drain()
        except (ConnectionError, TimeoutError, asyncio.CancelledError):
            pass
        finally:
            worker.release()

    async def _handle_ws_audio(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, headers: dict[str, str]
    ) -> None:
        key = headers.get("sec-websocket-key", "")
        if not key:
            writer.close()
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        writer.write(resp.encode("ascii"))
        await writer.drain()

        loop = asyncio.get_running_loop()
        write_lock = asyncio.Lock()
        closed = False

        async def _send_frame(opcode: int, payload: bytes) -> None:
            nonlocal closed
            if closed:
                return
            try:
                async with write_lock:
                    writer.write(_ws_pack(opcode, payload))
                    await writer.drain()
            except Exception:
                closed = True

        def _on_rx_pcm(pcm: bytes) -> None:
            if not closed:
                loop.create_task(_send_frame(0x2, pcm))

        cid = self.audio.register_client(loop, _on_rx_pcm)

        async def _status_loop() -> None:
            try:
                while not closed:
                    st = {"type": "status", **self.audio.status_dict()}
                    await _send_frame(0x1, json.dumps(st).encode("utf-8"))
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                pass

        status_task = asyncio.create_task(_status_loop())
        try:
            while not closed:
                frame = await _ws_recv(reader)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:  # Close
                    await _send_frame(0x8, b"")
                    break
                if opcode == 0x9:  # Ping
                    await _send_frame(0xA, payload)
                elif opcode == 0x1:  # Text JSON command
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except Exception:
                        continue
                    cmd = msg.get("cmd")
                    if cmd == "listen":
                        self.audio.set_client_listen(cid, bool(msg.get("enabled")))
                    elif cmd == "talk":
                        self.audio.set_client_talk(cid, bool(msg.get("enabled")))
                    elif cmd == "status":
                        st = {"type": "status", **self.audio.status_dict()}
                        await _send_frame(0x1, json.dumps(st).encode("utf-8"))
                elif opcode == 0x2:  # Binary uplink PCM (8000 Hz Int16 LE)
                    self.audio.push_tx_pcm(payload)
        except Exception:
            pass
        finally:
            closed = True
            status_task.cancel()
            self.audio.unregister_client(cid)
            try:
                writer.close()
            except Exception:
                pass


def main() -> None:
    srv = ConsoleServer()
    try:
        asyncio.run(srv.start())
    except KeyboardInterrupt:
        srv.videos.stop_all()


if __name__ == "__main__":
    main()
