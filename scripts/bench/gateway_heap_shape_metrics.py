"""形状对照的聚合观测，不读取请求、凭据、真实历史或自由线程帧。"""

from __future__ import annotations

import ctypes
import gc
import dataclasses
import sys
import sqlite3
import tracemalloc
from collections import Counter, deque
from collections.abc import Mapping
from pathlib import Path

import _sqlite3

from agent_py_agent.agent.conversation import (
    compact,
    compact_summary_view,
    message_scan,
    message_selection,
    store_tasks,
    store_threads,
)
from agent_py_agent.agent.gateway_parts.request_event_hub import hub_for_paths
from agent_py_agent.agent.observability.health_metrics import health_provider_snapshot

_SQLITE_STATUS_IDS = {"allocator_bytes": 0, "pagecache_configured_pages": 1, "pagecache_overflow_bytes": 2}
_sqlite_module = getattr(_sqlite3, "__file__", None)


def sqlite_status():
    if _sqlite_module is None:
        # nm 指向内建 Python 的本地 SQLite 符号。CDLL(None) 可能取到另一个 SQLite 库并误报 0。
        return {"status": "SQLITE_ALLOCATOR_SYMBOL_UNEXPORTED", "version": sqlite3.sqlite_version}
    try:
        status = ctypes.CDLL(_sqlite_module).sqlite3_status64
    except AttributeError:
        return {"status": "SQLITE_ALLOCATOR_SYMBOL_UNEXPORTED", "version": sqlite3.sqlite_version}
    status.argtypes = [
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_longlong),
        ctypes.POINTER(ctypes.c_longlong),
        ctypes.c_int,
    ]
    status.restype = ctypes.c_int
    out = {}
    for label, opcode in _SQLITE_STATUS_IDS.items():
        current, high = ctypes.c_longlong(), ctypes.c_longlong()
        rc = status(opcode, ctypes.byref(current), ctypes.byref(high), 0)
        if rc:
            raise RuntimeError(f"sqlite3_status64({label}) returned {rc}")
        out[label] = [current.value, high.value]
    return {"status": "ok", **out}


def structured_sizes(roots):
    """已知数据容器的去重可达尺寸；不越到对象的任意 referrers、线程帧或解释器全局。"""
    seen, by_size, by_count = set(), Counter(), Counter()
    todo = list(roots)
    while todo:
        obj = todo.pop()
        key = id(obj)
        if key in seen:
            continue
        seen.add(key)
        cls = type(obj).__name__
        by_size[cls] += sys.getsizeof(obj)
        by_count[cls] += 1
        if isinstance(obj, Mapping):
            for key, val in obj.items():
                todo.extend((key, val))
        elif isinstance(obj, (tuple, list, deque, set, frozenset)):
            todo.extend(obj)
        elif not isinstance(obj, type) and dataclasses.is_dataclass(obj):
            if hasattr(obj, "__dict__"):
                todo.append(vars(obj))
            else:
                todo.extend(getattr(obj, field.name) for field in dataclasses.fields(obj))
    return {
        "objects": sum(by_count.values()),
        "reachable_bytes": sum(by_size.values()),
        "top_types": [[k, n, by_count[k]] for k, n in by_size.most_common(12)],
    }


_TYPE_NAMES = frozenset(
    {
        "SimpleAgent",
        "ConversationStore",
        "ConversationThread",
        "MessageLogEntry",
        "ModelResponse",
        "ToolResult",
        "RequestEvent",
        "_RequestContinuation",
        "GatewayRequestContinuations",
        "GatewayConversationContext",
        "_LoadEntry",
        "RuntimeRepository",
        "TrackedSQLiteConnection",
        "OpenAICompatibleBackend",
        "HTTPResponse",
    }
)


def tracked_types():
    # GIL=1 单独观测做一次：只是可被 GC 枚举对象的本体/__dict__，不等于该类型深层独占大小。
    counts, used = Counter(), Counter()
    for obj in gc.get_objects():
        typ = type(obj)
        name = typ.__name__
        if name not in _TYPE_NAMES:
            continue
        key = f"{typ.__module__}.{name}"
        counts[key] += 1
        used[key] += sys.getsizeof(obj)
        attrs = getattr(obj, "__dict__", None)
        if attrs is not None:
            used[key] += sys.getsizeof(attrs)
    return {k: {"objects": counts[k], "shallow_bytes": used[k]} for k in sorted(counts)}


def snapshot(gateway_root, *, trace=False):
    hub = hub_for_paths(gateway_root)
    refs = {}
    # 分片缓存的 bytes 是产品预算口径；不要当成精确工作集。
    caches = {
        "thread_records": store_threads._THREAD_RECORD_CACHE.stats(),
        "task_link_records": store_tasks._TASK_LINK_CACHE.stats(),
    }
    with compact._LOAD_CACHE_LOCK:
        caches["compact_history"] = {
            "entries": len(compact._LOAD_CACHE),
            "bytes": compact._LOAD_CACHE_TOTAL["bytes"],
        }
        if trace:
            refs["compact_history"] = tuple(compact._LOAD_CACHE.values())
    if hub is not None:
        with hub._lock:
            topics = tuple(hub._topics.values())
        rings = tuple(tuple(topic.ring.copy()) for topic in topics)
        caches["request_rings"] = {"topics": len(topics), "events": sum(len(r) for r in rings)}
        if trace:
            refs["request_rings"] = rings
    else:
        caches["request_rings"] = {"bound": False}
    if trace:
        # 测量代码只在 GIL=1 独立过程执行对象分类。复制根引用后不持业务锁遍历。
        if not sys._is_gil_enabled():
            raise ValueError("traced object-size attribution requires -X gil=1")
        refs["thread_records"] = store_threads._THREAD_RECORD_CACHE.items()
        refs["task_link_records"] = store_tasks._TASK_LINK_CACHE.items()
        with store_threads._BINDING_LOOKUP_CACHE_LOCK:
            refs["thread_bindings"] = tuple(store_threads._BINDING_LOOKUP_CACHE.items())
        with message_selection._POSITION_CACHE_LOCK:
            refs["message_positions"] = tuple(message_selection._POSITION_CACHE.items())
        # GIL=1 快照只拿 tuple，不更改缓存策略，计可达数据、非独占归因。
        refs["transcript_dedupe"] = tuple(message_scan._DEDUPE_INDEX_CACHE.items())
        with compact_summary_view._SUMMARY_CACHE_LOCK:
            refs["compact_summary_cache"] = tuple(compact_summary_view._SUMMARY_VIEWS.items())
        for name, values in refs.items():
            caches.setdefault(name, {}).update(structured_sizes(values))
    return {
        "cache_measure": caches,
        "tracked_types": tracked_types() if trace else None,
        "registered_cache_budget": health_provider_snapshot("caches"),
        "sqlite_process_bytes": sqlite_status(),
    }


def trace_top():
    if not sys._is_gil_enabled() or not tracemalloc.is_tracing():
        raise ValueError("use a separate -X gil=1 trace")
    workdir = Path.cwd()
    rows = []
    for item in tracemalloc.take_snapshot().statistics("lineno")[:20]:
        top = item.traceback[0]
        path = Path(top.filename)
        label = str(path.relative_to(workdir)) if path.is_relative_to(workdir) else "/".join(path.parts[-2:])
        rows.append({"path_line": f"{label}:{top.lineno}", "bytes": item.size, "blocks": item.count})
    return rows


def trace_inventory():
    return {
        str(item.traceback[0]): (item.size, item.count)
        for item in tracemalloc.take_snapshot().statistics("lineno")
    }


def trace_diff(current, baseline):
    root = Path.cwd()
    out = []
    for loc in current.keys() | baseline.keys():
        size, blocks = current.get(loc, (0, 0))
        old_size, old_blocks = baseline.get(loc, (0, 0))
        path, _, line = loc.rpartition(":")
        path = Path(path)
        name = str(path.relative_to(root)) if path.is_relative_to(root) else "/".join(path.parts[-2:])
        out.append(
            {
                "path_line": f"{name}:{line}",
                "bytes": size,
                "delta_bytes": size - old_size,
                "blocks": blocks,
                "delta_blocks": blocks - old_blocks,
            }
        )
    return sorted(out, key=lambda row: (-abs(row["delta_bytes"]), row["path_line"]))[:20]
