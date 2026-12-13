# -*- coding: utf-8 -*-
"""新 UI 的浏览器预览服务：只托管 webui 静态目录，不需要 Python 桥。

用途：评审视觉与动效（页面会自动进入预览模式，用模拟数据驱动渲染）。
运行：.venv\\Scripts\\python.exe tools\\preview_web.py [--port 43917] [--open]
"""

import argparse
import http.server
import os
import socketserver
import threading
import webbrowser


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=43917)
    parser.add_argument("--open", action="store_true", help="启动后自动用默认浏览器打开")
    args = parser.parse_args()

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "alien_helper", "webui"))
    if not os.path.isfile(os.path.join(root, "index.html")):
        print("找不到 webui/index.html：%s" % root)
        return 1

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=root, **kw)

        def log_message(self, fmt, *a):  # 静默访问日志
            pass

    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("127.0.0.1", args.port), QuietHandler) as httpd:
        url = "http://127.0.0.1:%d/index.html" % args.port
        print("UI preview: %s" % url, flush=True)
        print("静态根目录: %s" % root, flush=True)
        if args.open:
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
