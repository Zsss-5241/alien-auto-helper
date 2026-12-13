# -*- coding: utf-8 -*-
"""PyInstaller 打包与源码启动统一入口脚本。"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from alien_helper.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
