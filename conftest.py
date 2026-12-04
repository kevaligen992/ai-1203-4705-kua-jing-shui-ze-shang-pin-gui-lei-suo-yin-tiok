"""pytest 引导：确保以仓库根目录运行 pytest 时可导入 ``src/`` 下的业务包。

README 约定的运行方式是 ``PYTHONPATH=src``；本文件让不带 PYTHONPATH 的
``pytest`` / 隐藏测试收集同样可用，且不影响 ``unittest discover``（后者按
README 显式设置 PYTHONPATH=src）。
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
