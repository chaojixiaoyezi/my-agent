"""全局写入边界测试共用的文件状态快照。"""
import hashlib


def physical_snapshot(root):
    return {str(path.relative_to(root)): (path.stat().st_mode,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)
            for path in sorted(root.rglob('*'))}
