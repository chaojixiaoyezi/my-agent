"""策展软事实的有界事实戳。只比较输入代次，不判断内容，也不授予运行权。"""
from __future__ import annotations

import hashlib
import stat

from ..common import step_looks
from ..common.cache_freshness import cache_stat_signature
from ..user_space import kept_files


# 函数用途: 旧版仍可在已入库的目录旁发布文件，两个来源都要核对。
def _disk_stamp(path):
    info = step_looks.entry(path)
    return cache_stat_signature(info) if info is not None else ()


def _stamp(path):
    tok = kept_files.change_token(path)
    if tok is not None:
        return ("kept", int(tok))
    return _disk_stamp(path)


def _stores(home):
    yield home / "conversations"
    yield home / "data/conversations"
    # 只读一小页工作区，超出预算视为证据不足，不把目录前缀签成完整的空闲证明。
    directory = home / "workspace/runtime/workspaces"
    names = step_looks.names(directory, limit=16)
    if len(names) > 16:
        raise OSError("curator workspace revision budget")
    for name in names:
        if step_looks.kind(directory / name) == stat.S_IFDIR:
            yield directory / name / "conversations"


# 函数用途: 原始审计按日原位追加，目录时间只能证明名字没变，不能证明行没变。
def audit_shards(home):
    from .curator_audit_cursor import _AUDIT_CURSOR_PREFIX_MAX_COUNT

    root = home / "audit"
    names = step_looks.names(root, limit=_AUDIT_CURSOR_PREFIX_MAX_COUNT)
    if len(names) > _AUDIT_CURSOR_PREFIX_MAX_COUNT:
        raise OSError("curator audit revision budget")
    return tuple(root / name for name in names if name.endswith(".jsonl"))


# 函数用途: 候选清理队列和派生索引不算新候选，旧 JSONL 仍按原件判变。
def candidate_revision(path):
    from .candidate_ledger import read_manifest
    from .candidates import CandidateStoreCorruptError

    stamp = _disk_stamp(path)
    if not stamp or not stamp[2]:
        return ()
    try:
        header = read_manifest(path)
    except CandidateStoreCorruptError as error:
        raise ValueError(f"候选清单不可读 {path}") from error
    if header is None:
        return stamp
    return (header["count"], header["root"]) if header["count"] else ()


# 函数用途: 只看有实际内容的来源，压缩唤醒与待补反馈用原库的键查，不看库和 WAL 时间。
def runtime_work(connection):
    from .promotion import has_pending_memory_feedback_reviews

    if connection is None:
        return 0, False
    wake = connection.execute("SELECT value FROM metadata WHERE key='curator.compact.wake'").fetchone()
    return int(wake[0]) if wake else 0, has_pending_memory_feedback_reviews(connection)


# 函数用途: 派发查证只借一次只读连接，不启用未搬的文件类，不建库。
def dispatch_stamp(home, state, catalog):
    """消息追加同时原子发布线程活动；只看目录代次，不按历史消息文件数扫描。"""
    with kept_files.readonly_probe_scope(home) as connection:
        roots = tuple(_stores(home))
        stores = tuple((str(root), _stamp(root / "messages"), _stamp(root / "threads")) for root in roots)
        if state is None:
            # 发现新工作还要区分旧写者、审计、候选和正式记忆。维护标记、派生库不参与。
            identity = (
                _disk_stamp(home / "memory/curator/state.json"),
                tuple(_disk_stamp(root / "threads") for root in roots),
                tuple((path.name, _disk_stamp(path)) for path in audit_shards(home)),
                candidate_revision(home / "memory/candidates.jsonl"),
                _disk_stamp(home / "memory/long_term/memory.jsonl.manifest.json"),
                _disk_stamp(home / "memory/long_term/memory.jsonl"),
                tuple(_disk_stamp(home / name) for name in (
                    "memory/daily", "memory/lessons", "memory/curator/transactions", "USER.md",
                    "data/skill_learning/requests", "data/skill_learning/requests_overflow",
                )),
                runtime_work(connection()),
            )
        else:
            # 拒绝或失败的回执沿用原身份，升级不能清除供应商退避。
            identity = (tuple(state.pending_reasons), sorted(state.pending_reason_generations.items()),
                        state.pending_requested_at, state.compact_wake_generation, state.last_run_at)
    fields = identity, stores, _stamp(home / "memory_policy.json"), catalog
    return hashlib.blake2b(repr(fields).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()
