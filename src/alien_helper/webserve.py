# -*- coding: utf-8 -*-
"""内置 Web 服务：托管 webui 静态资源 + 提供 JSON 接口（无需 Python↔JS 桥）。

接口：
- ``GET  /api/state``                 → 完整 UI 状态快照
- ``GET  /api/events?since=<seq>``    → 增量日志事件 + 最新状态
- ``POST /api/action``                → ``{"name": "...", "args": [...]}``，返回 ``{ok, state}``

这样做的好处：页面运行在独立的 Chromium 进程里，只通过 HTTP 与 Python 通信，
不依赖 pywebview / pythonnet 的 JS 注入通道（本机上那条通道会长时间阻塞首帧）。
"""

import http.server
import json
import mimetypes
import os
import socket
import socketserver
import threading
import urllib.parse
from typing import Any, Callable, Optional, Tuple

from .constants import resource_root

DEFAULT_PORT = 43917


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name == "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


class ApiHandler(http.server.SimpleHTTPRequestHandler):
    """静态文件 + /api/* 接口的统一处理器。"""

    web_dir: str = ""
    host: Any = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=self.web_dir, **kwargs)

    # ---------------------------------------------------------------- 输出
    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    def _json(self, payload: Any, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_media_file(self, path: Optional[str], mime: str) -> None:
        if not path or not os.path.isfile(path):
            self.send_error(404)
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            self.send_error(404)
            return

        range_hdr = (self.headers.get("Range") or "").strip()
        start, end = 0, max(0, size - 1)
        partial = False
        if range_hdr.startswith("bytes=") and size > 0:
            spec = range_hdr[6:].split(",", 1)[0].strip()
            if "-" in spec:
                lo_s, hi_s = spec.split("-", 1)
                try:
                    if not lo_s and hi_s:
                        suffix = max(1, int(hi_s))
                        start = max(0, size - suffix)
                        end = size - 1
                        partial = True
                    elif lo_s:
                        start = int(lo_s)
                        end = int(hi_s) if hi_s else size - 1
                        if start >= size or end < start:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.end_headers()
                            return
                        end = min(end, size - 1)
                        partial = True
                except ValueError:
                    partial = False

        length = (end - start + 1) if size > 0 else 0
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-cache")
        http.server.SimpleHTTPRequestHandler.end_headers(self)

        if length <= 0:
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                rem = length
                while rem > 0:
                    chunk = f.read(min(65536, rem))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    rem -= len(chunk)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            pass

    # ---------------------------------------------------------------- 路由
    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/favicon.ico":
            ico = os.path.join(resource_root(), "assets", "app.ico")
            if os.path.isfile(ico):
                self._serve_media_file(ico, "image/x-icon")
            else:
                self._serve_media_file(os.path.join(self.web_dir, "logo.png"), "image/png")
            return
        if path == "/api/state":
            self._json({"ok": True, "state": self.host.snapshot()})
            return
        if path == "/api/events":
            since = 0
            if "?" in self.path:
                query = self.path.split("?", 1)[1]
                for part in query.split("&"):
                    if part.startswith("since="):
                        try:
                            since = int(part[6:] or 0)
                        except ValueError:
                            since = 0
            self._json(self.host.get_events(since))
            return
        if path in ("/api/bg", "/api/bg-poster"):
            slot = "poster" if path == "/api/bg-poster" else "main"
            bg_path, bg_mime = self.host.get_background_file(slot)
            self._serve_media_file(bg_path, bg_mime)
            return
        if path.startswith("/api/bg-web/"):
            root = self.host.get_web_wallpaper_root()
            if not root:
                self.send_error(404)
                return
            rel = urllib.parse.unquote(path[len("/api/bg-web/"):]).lstrip("/")
            if not rel:
                rel = "index.html"
            candidate = os.path.abspath(os.path.join(root, rel))
            try:
                if os.path.commonpath([os.path.abspath(root), candidate]) != os.path.abspath(root):
                    self.send_error(403)
                    return
            except ValueError:
                self.send_error(403)
                return
            if not os.path.isfile(candidate):
                self.send_error(404)
                return
            mime, _ = mimetypes.guess_type(candidate)
            if candidate.lower().endswith((".html", ".htm")):
                mime = "text/html; charset=utf-8"
            elif candidate.lower().endswith(".js"):
                mime = "application/javascript; charset=utf-8"
            elif candidate.lower().endswith(".css"):
                mime = "text/css; charset=utf-8"
            self._serve_media_file(candidate, mime or "application/octet-stream")
            return
        super().do_GET()

    def do_POST(self):  # noqa: N802
        if self.path.split("?", 1)[0] != "/api/action":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception as exc:
            self._json({"ok": False, "error": "bad request: %s" % exc}, 400)
            return

        name = str(payload.get("name") or "")
        args = payload.get("args") or []
        if not isinstance(args, list):
            args = [args]

        fn: Optional[Callable[..., Any]] = getattr(self.host, name, None)
        if fn is None or name.startswith("_") or not callable(fn):
            self._json({"ok": False, "error": "unknown action: %s" % name,
                        "state": self.host.snapshot()}, 404)
            return

        try:
            result = fn(*args)
        except Exception as exc:
            self._json({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                        "state": self.host.snapshot()}, 500)
            return

        if not isinstance(result, dict):
            result = {"ok": True}
        result.setdefault("state", self.host.snapshot())
        self._json(result)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def start_server(web_dir: str, host: Any, port: int = DEFAULT_PORT) -> Tuple[_Server, str]:
    """启动服务，返回 (server, index URL)。端口占用时自动顺延。"""
    handler = type("BoundApiHandler", (ApiHandler,), {"web_dir": web_dir, "host": host})
    last_err: Exception = RuntimeError("no free port")
    for candidate in range(port, port + 20):
        if not _port_free(candidate):
            continue
        try:
            httpd = _Server(("127.0.0.1", candidate), handler)
        except OSError as exc:
            last_err = exc
            continue
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd, "http://127.0.0.1:%d/index.html" % candidate
    raise last_err
