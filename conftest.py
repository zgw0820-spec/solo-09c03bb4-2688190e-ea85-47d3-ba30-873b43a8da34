"""pytest 引导：确保仓库根目录与 samples 目录可导入。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "samples"))
