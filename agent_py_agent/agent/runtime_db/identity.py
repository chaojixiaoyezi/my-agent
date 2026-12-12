"""运行库的物理文件身份；不引入建库和运行状态依赖。"""

import os
from pathlib import Path


def runtime_db_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.lstat(path)
        return info.st_dev, info.st_ino
    except FileNotFoundError:
        return None
