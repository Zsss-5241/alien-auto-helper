# -*- coding: utf-8 -*-
"""Web 版启动入口（Chromium --app 窗口 + 本地 HTTP 接口）。

窗口化打包后 sys.stdout / sys.stderr 为 None，未捕获异常还会弹模态框造成"假死"；
这里统一接管 stdio，并把崩溃栈写入 %LOCALAPPDATA%\\AlienAutoHelper\\crash.txt。
"""

import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _ensure_stdio() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _crash_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "AlienAutoHelper")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "crash.txt")


def _write_crash() -> None:
    try:
        with open(_crash_path(), "w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
    except Exception:
        pass


def _excepthook(exc_type, exc, tb) -> None:
    try:
        with open(_crash_path(), "w", encoding="utf-8") as f:
            f.write("".join(traceback.format_exception(exc_type, exc, tb)))
    except Exception:
        pass


def main() -> int:
    _ensure_stdio()
    sys.excepthook = _excepthook
    from alien_helper.web_desktop import main as run

    try:
        return run()
    except SystemExit:
        raise
    except BaseException:
        _write_crash()
        raise


if __name__ == "__main__":
    raise SystemExit(main())
