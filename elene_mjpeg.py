"""Zero-dependency MJPEG over HTTP server for Generalplus (1b3f:8301) elene dashcams.

Reads live 1280x720 JPEG frames from offset 0 of the virtual `elene` file
with OS page-cache bypass (F_NOCACHE on macOS, O_DIRECT on Linux).

Code Attribution:
  Timestamp: 2026-12-05
  Author: Gemini CLI
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import http.server
import mmap
import os
import struct
import sys
import threading
import time

# Control command protocol decoded from libidvr.so (CmdData::makeCmdAny / MyDvr::syncTime)
CMD_MAGIC = 0xAA55
CMD_SYNC_TIME = 0x0013


def sync_time(elene_path: str, dt: datetime.datetime | None = None) -> datetime.datetime:
    """Sync dashcam RTC clock by writing a 512-byte uncached command packet to elene offset 0.

    Packet layout (little-endian, 10-byte header + 6-byte payload, zero-padded to 512 bytes):
      uint16 magic   = 0xAA55
      uint16 cmd_id  = 0x0013 (syncTime)
      uint16 param   = 0x0000
      uint16 length  = 6
      uint16 resv    = 0x0000
      uint8[6]       = [year - 2000, month, day, hour, minute, second]

    Code Attribution:
      Timestamp: 2026-12-05
      Author: Gemini CLI
    """
    now = dt or datetime.datetime.now()
    year_offset = max(0, min(255, now.year - 2000))
    pkt = struct.pack(
        "<5H6B",
        CMD_MAGIC,
        CMD_SYNC_TIME,
        0,
        6,
        0,
        year_offset,
        now.month,
        now.day,
        now.hour,
        now.minute,
        now.second,
    ).ljust(512, b"\x00")

    flags = os.O_RDWR
    if sys.platform.startswith("linux") and hasattr(os, "O_DIRECT"):
        flags |= os.O_DIRECT
    fd = os.open(elene_path, flags)
    try:
        if sys.platform == "darwin":
            fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
        os.lseek(fd, 0, os.SEEK_SET)
        if sys.platform.startswith("linux") and hasattr(os, "O_DIRECT"):
            # O_DIRECT requires a page-aligned buffer for writes as well.
            buf = mmap.mmap(-1, 512)
            try:
                buf[:512] = pkt
                os.writev(fd, [buf])
            finally:
                buf.close()
        else:
            os.write(fd, pkt)
        os.fsync(fd)
    finally:
        os.close(fd)
    return now


class EleneCamera:
    """Thread-safe live JPEG frame reader for Generalplus elene virtual stream."""

    READ_SIZE = 128 * 1024  # 128 KB (512-byte aligned for O_DIRECT)

    def __init__(self, elene_path: str, max_fps: float = 25.0) -> None:
        self.elene_path = elene_path
        self.min_interval = 1.0 / max(1.0, max_fps)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._latest_jpeg: bytes = b""
        self._latest_frame_id: int = -1
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _open_uncached(self) -> int:
        # Bypass OS page cache so repeated offset-0 reads fetch fresh camera frames.
        flags = os.O_RDONLY
        if sys.platform.startswith("linux") and hasattr(os, "O_DIRECT"):
            flags |= os.O_DIRECT
        fd = os.open(self.elene_path, flags)
        if sys.platform == "darwin":
            # F_NOCACHE = 48 on macOS
            fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
        return fd

    def _read_raw(self, fd: int) -> bytes:
        if sys.platform.startswith("linux") and hasattr(os, "O_DIRECT"):
            # O_DIRECT requires a page-aligned buffer.
            buf = mmap.mmap(-1, self.READ_SIZE)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                n = os.readv(fd, [buf])
                return bytes(buf[:n])
            finally:
                buf.close()
        return os.pread(fd, self.READ_SIZE, 0)

    def _capture_loop(self) -> None:
        fd: int | None = None
        while not self._stop.is_set():
            t0 = time.perf_counter()
            try:
                if fd is None:
                    fd = self._open_uncached()
                buf = self._read_raw(fd)
                if len(buf) >= 32:
                    # Bytes 12..15 store a monotonic little-endian uint32 frame counter.
                    frame_id = struct.unpack_from("<I", buf, 12)[0]
                    start = buf.find(b"\xff\xd8\xff")
                    end = buf.find(b"\xff\xd9", start) if start != -1 else -1
                    if start != -1 and end != -1:
                        jpeg = buf[start : end + 2]
                        with self._cond:
                            if frame_id != self._latest_frame_id:
                                self._latest_jpeg = jpeg
                                self._latest_frame_id = frame_id
                                self._cond.notify_all()
            except OSError as exc:
                print(f"[elene] Read error ({exc}), retrying in 1s...", flush=True)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = None
                time.sleep(1.0)
                continue

            elapsed = time.perf_counter() - t0
            sleep_for = self.min_interval - elapsed
            if sleep_for > 0:
                time.sleep(sleep_for)

        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def start(self) -> None:
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def wait_frame(self, last_id: int, timeout: float = 2.0) -> tuple[int, bytes]:
        with self._cond:
            self._cond.wait_for(
                lambda: self._latest_frame_id != last_id or self._stop.is_set(),
                timeout=timeout,
            )
            return self._latest_frame_id, self._latest_jpeg

    def get_snapshot(self) -> bytes:
        with self._lock:
            return self._latest_jpeg


HTML_PAGE = b"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <title>Dashcam Live Stream (elene)</title>
  <style>
    body { margin: 0; background: #111; color: #eee; font-family: -apple-system, sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; min-height: 100vh; }
    img { max-width: 96vw; max-height: 86vh; border: 2px solid #333; border-radius: 8px; }
    p { margin: 10px 0 0; font-size: 14px; color: #aaa; }
  </style>
</head>
<body>
  <img src="/stream.mjpg" alt="Live Dashcam Stream" />
  <p>1280x720 Live MJPEG via elene (Offset 0, Uncached) &middot; <a href="/snapshot.jpg" style="color:#6cf">Snapshot JPG</a></p>
</body>
</html>
"""


def run_server(elene_path: str, host: str, port: int, max_fps: float) -> None:
    cam = EleneCamera(elene_path, max_fps=max_fps)
    cam.start()

    class StreamHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(HTML_PAGE)))
                self.end_headers()
                self.wfile.write(HTML_PAGE)
                return

            if path == "/snapshot.jpg":
                jpeg = cam.get_snapshot()
                if not jpeg:
                    _, jpeg = cam.wait_frame(-1, timeout=3.0)
                if not jpeg:
                    self.send_error(503, "No frame available yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(jpeg)
                return

            if path == "/stream.mjpg":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                last_id = -1
                try:
                    while True:
                        last_id, jpeg = cam.wait_frame(last_id, timeout=3.0)
                        if not jpeg:
                            continue
                        header = (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                        )
                        self.wfile.write(header + jpeg + b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    return

            self.send_error(404, "Not found")

        def log_message(self, format, *args) -> None:
            return

    server = http.server.ThreadingHTTPServer((host, port), StreamHandler)
    print(f"MJPEG server running at http://{host}:{port} (source: {elene_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        cam.stop()
        server.server_close()


if __name__ == "__main__":
    # macOS Silicon optimization: Force main and spawned sub-processes to E-Cores
    if sys.platform == "darwin":
        os.system(f"taskpolicy -b -p {os.getpid()}")

    parser = argparse.ArgumentParser(description="Live MJPEG HTTP Server for Generalplus elene dashcam")
    parser.add_argument("--path", default="/Volumes/NO NAME/elene", help="Path to elene virtual stream file")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host")
    parser.add_argument("--port", type=int, default=8090, help="Bind port")
    parser.add_argument("--fps", type=float, default=20.0, help="Target max FPS")
    parser.add_argument("--sync-time", action="store_true", help="Sync dashcam RTC to host local time on startup")
    parser.add_argument("--sync-time-only", action="store_true", help="Sync dashcam RTC to host local time and exit")
    args = parser.parse_args()

    if args.sync_time or args.sync_time_only:
        synced = sync_time(args.path)
        print(f"[elene] Synced dashcam RTC to {synced.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
        if args.sync_time_only:
            sys.exit(0)

    run_server(args.path, args.host, args.port, args.fps)
