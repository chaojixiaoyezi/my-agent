"""策展软事实的有界事实戳。只比较输入代次，不判断内容，也不授予运行权。"""
from __future__ import annotations

import hashlib
import os
from itertools import islice


def _stamp(path, *, probe_db: bool = True):
    if probe_db:
        from ..user_space import kept_files

        tok = kept_files.change_token(path)
        if tok is not None:
            return ("kept", int(tok))
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return ()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stores(home):
    yield home / "conversations"
    yield home / "data/conversations"
    # 只读一小页工作区，超出预算视为证据不足，不把目录前缀签成完整的空闲证明。
    try:
        with os.scandir(home / "workspace/runtime/workspaces") as entries:
            page = list(islice(entries, 17))
            names = sorted(entry.name for entry in page if entry.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return
    if len(page) > 16:
        raise OSError("curator workspace revision budget")
    for name in names:
        yield home / "workspace/runtime/workspaces" / name / "conversations"


def dispatch_stamp(home, state, catalog, *, probe_db: bool = True):
    """消息追加同时原子发布线程活动；只看目录代次，不按历史消息文件数扫描。"""
    stores = tuple(
        (str(root), _stamp(root / "messages", probe_db=probe_db), _stamp(root / "threads", probe_db=probe_db))
        for root in _stores(home)
    )
    if state is None:
        identity = _stamp(home / "memory/curator/state.json", probe_db=False)
    else:
        # 失败写入本身、心跳和退避回执均不是新工作；同因新请求也必须能打破旧退避。
        identity = (tuple(state.pending_reasons), sorted(state.pending_reason_generations.items()),
                    state.pending_requested_at, state.compact_wake_generation, state.last_run_at)
    fields = identity, stores, _stamp(home / "memory_policy.json", probe_db=False), catalog
    return hashlib.blake2b(repr(fields).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()
