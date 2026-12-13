# -*- coding: utf-8 -*-
"""包入口：支持 python -m alien_helper 启动。"""

import sys
from .app import main

if __name__ == "__main__":
    raise SystemExit(main())
