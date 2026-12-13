"""策展软事实的有界事实戳。只比较输入代次，不判断内容，也不授予运行权。"""
from __future__ import annotations

import hashlib
import os
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

from .curator_due import parse_time, range_failure_backoff
from .curator_models import curator_failure_retry_seconds


def _stamp(path):
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return ()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _digest(fields):
    return hashlib.blake2b(repr(fields).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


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


def _catalog(home):
    from ..owner_activity_index import orphan_owner_ref
    from ..settings.model_profiles import model_catalog_generation
    from ..user_space.owner_resolver import owner_identity_from_owner_id

    ref = orphan_owner_ref(home)
    if not ref:
        return ()
    root, name = ref
    identity = owner_identity_from_owner_id(name)
    paths = SimpleNamespace(config_dir=root / "config", owner_provider=identity.provider,
                            owner_kind=identity.owner_kind, owner_id=identity.owner_id)
    return model_catalog_generation(paths), _stamp(paths.config_dir / "agent_config.yaml")


def source_revision(home, state=None):
    """消息追加同时原子发布线程活动；只看目录代次，不按历史消息文件数扫描。"""
    if home is None:
        return ""
    home = Path(home)
    try:
        stores = tuple((str(root), _stamp(root / "messages"), _stamp(root / "threads")) for root in _stores(home))
        if state is None:
            identity = _stamp(home / "memory/curator/state.json")
        else:
            # 失败写入本身、心跳和退避回执均不是新工作；同因新请求也必须能打破旧退避。
            identity = (tuple(state.pending_reasons), sorted(state.pending_reason_generations.items()),
                        state.pending_requested_at, state.compact_wake_generation, state.last_run_at)
        return _digest((identity, stores, _stamp(home / "memory_policy.json"), _catalog(home)))
    except (OSError, ValueError):
        return ""


def retry_deadline(home, state, now, *, config=None):
    """旧版失败仍按原时间与连续失败次数；新回执只约束它实际看到的那一代。"""
    if state.active_lease:
        return None
    retry = getattr(state, "dispatch_retry", {})
    if retry:
        if (config is not None and retry["config"] != config.revision()
                or retry["revision"] != source_revision(home, state)):
            return None
        if retry["attempt"]:
            return retry["until"] if now < retry["until"] <= now + 3600 else None
    failure = parse_time(state.last_failure_at)
    if not state.last_failure_code or failure is None or range_failure_backoff(state):
        return None
    delay = curator_failure_retry_seconds(
        state.last_failure_code, max(30, min(300, config.interval_seconds)) if config else 300,
        consecutive_failures=max(0, int(state.consecutive_failures or 0)),
    )
    due = failure.timestamp() + delay
    return due if now < due else None
