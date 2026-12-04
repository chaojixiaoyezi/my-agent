"""宿主可信根及候选目录的路径预检。"""

from pathlib import Path


def is_real_directory_within(root: str | Path, directory: Path) -> bool:
    """预检调用方提供的可信根和规范候选路径，逐级拒绝根下的符号链接。"""
    current = Path(root)
    try:
        parts = directory.relative_to(current).parts
    except ValueError:
        return False
    for part in parts:
        current = current / part
        if current.is_symlink():
            return False
    return directory.is_dir()
