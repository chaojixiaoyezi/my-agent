"""共用 LocalStore 候选路径预检，保留各维护入口的候选规则。"""

from pathlib import Path

from ..common.host_path_safety import is_real_directory_within


def local_store_candidate_path_allowed(home: Path, path: Path) -> bool:
    """检查可信根下的父目录、库叶和正文目录，拒绝符号链接。"""
    return (
        is_real_directory_within(home, path.parent)
        and not path.is_symlink()
        and not (path.parent / "files").is_symlink()
    )


def local_store_database_candidate_exists(home: Path, path: Path) -> bool:
    """FTS 候选要求实际存在的数据库文件。"""
    return local_store_candidate_path_allowed(home, path) and path.is_file()
