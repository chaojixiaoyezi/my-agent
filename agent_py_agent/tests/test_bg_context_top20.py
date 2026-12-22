"""ag16：后台上下文 limit=20 待处理唤醒有序前 N 条读取复杂度与语义一致性合同。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    ConversationStore,
    background_claim,
    store_index,
    store_wakes,
)
from agent_py_agent.agent.conversation.background_context import (
    BACKGROUND_PENDING_WAKE_PROMPT_LIMIT_COUNT,
    model_visible_wake_signal,
    pending_wake_payload,
    prepare_background_context,
)
from agent_py_agent.agent.conversation.models import (
    BackgroundMainAgentReport,
    ConversationThread,
    WakeSignal,
)
from agent_py_agent.agent.settings import AgentConfig

_LIMIT_COUNT = BACKGROUND_PENDING_WAKE_PROMPT_LIMIT_COUNT
_INITIAL_WAKE_COUNT = 2000
_EXPANDED_WAKE_COUNT = 4000
_MAX_CALLS_MULTIPLIER_COUNT = 3


@dataclass(frozen=True)
class _ContextRequest:
    thread_id: str
    task_id: str = ""
    reason: str = "agent_event"
    wake_signal: dict[str, Any] | None = None


def _create_threads(
    store: ConversationStore,
    *,
    channel: str = "internal",
    count: int = 4,
) -> list[ConversationThread]:
    user_id = "main" if channel == "internal" else "ou_synthetic_owner"
    return [
        store.threads.get_or_create(
            {
                "canonical_user_id": user_id,
                "channel_user_id": user_id,
                "channel": channel,
                "channel_conversation_id": f"{channel}-conv-{idx}",
                "now": 1.0 + idx,
            }
        )
        for idx in range(count)
    ]


def _write_synthetic_wake(
    root: Path,
    *,
    kind: str,
    wake_id: str,
    thread_id: str,
    created_at: float,
    urgency: str | None = None,
    status: str = "pending",
    reason: str = "agent_event",
    root_task_id: str = "",
) -> Path:
    signal = WakeSignal(
        wake_signal_id=wake_id,
        thread_id=thread_id,
        urgency=kind if urgency is None else urgency,
        severity="info",
        reason=reason,
        source_agent_id="child-1",
        parent_agent_id="main",
        root_task_id=root_task_id,
        summary=f"wake {wake_id}",
        created_at=created_at,
        handled_at=0.0 if status == "pending" else created_at,
        status=status,
    )
    path = root / "wake_queue" / kind / f"{wake_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(signal.to_dict(), ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    return path


def _populate_wake_range(
    root: Path,
    threads: list[ConversationThread],
    *,
    start: int,
    end: int,
) -> None:
    for idx in range(start, end):
        kind = "urgent" if idx % 2 == 0 else "normal"
        # 打乱文件名与创建时间顺序，并构造同优先级相同时间戳以覆盖稳定排序规则。
        scrambled = ((idx * 7919) + 104729) % 1_000_000
        wake_id = f"wake-{scrambled:06d}-{idx:05d}"
        created_at = 1000.0 + float((idx * 37) % 500) + float(idx // 500) * 0.25
        thread = threads[idx % len(threads)]
        _write_synthetic_wake(
            root,
            kind=kind,
            wake_id=wake_id,
            thread_id=thread.thread_id,
            created_at=created_at,
        )


def _full_scan_reference(
    root: Path,
    *,
    limit: int = _LIMIT_COUNT,
    include_normal: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """独立按磁盘文件全扫构造修前参考真值：先全局排序截断前 limit 条，并收集全部读取错误。"""
    signals: list[WakeSignal] = []
    errors: list[dict[str, Any]] = []
    kinds = ("urgent", "normal") if include_normal else ("urgent",)
    for kind in kinds:
        directory = root / "wake_queue" / kind
        paths = sorted(
            path
            for path in directory.glob("*.json")
            if store_index._canonical_scan_name(path.name, "*.json")
        )
        for path in paths:
            payload, error = store_wakes._read_wake_signal_payload(path)
            if error is not None:
                errors.append(error)
            if payload is None:
                continue
            signal, signal_error = store_wakes._wake_signal_from_payload(path, payload)
            if signal_error is not None:
                errors.append(signal_error)
                continue
            if signal is not None and signal.status == "pending":
                signals.append(signal)
    signals.sort(key=lambda item: (0 if item.urgency == "urgent" else 1, item.created_at))
    selected = signals if limit <= 0 else signals[:limit]
    return [item.to_dict() for item in selected], errors


@contextmanager
def _count_fingerprints_and_json_loads(monkeypatch):
    counts = {"fingerprints": 0, "json_loads": 0}
    real_fingerprint = store_index._file_fingerprint
    real_loads = json.loads

    def counted_fingerprint(path: Path):
        counts["fingerprints"] += 1
        return real_fingerprint(path)

    def counted_loads(raw, *args, **kwargs):
        counts["json_loads"] += 1
        return real_loads(raw, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store_index, "_file_fingerprint", counted_fingerprint)
        patch.setattr(json, "loads", counted_loads)
        yield counts


def test_top20_wake_context_counts_stay_bounded_from_2000_to_4000(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    threads = _create_threads(store, channel="internal", count=4)
    target_thread = threads[0]
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"))
    request = _ContextRequest(thread_id=target_thread.thread_id)

    _populate_wake_range(root, threads, start=0, end=_INITIAL_WAKE_COUNT)
    # 预热一次现有会话与队列索引，随后测量稳态构造后台上下文与 limit=20 读取。
    prepare_background_context(agent=agent, store=store, thread=target_thread, request=request)

    with _count_fingerprints_and_json_loads(monkeypatch) as report_2000:
        signals_2000, errors_2000 = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not errors_2000
    assert len(signals_2000) == _LIMIT_COUNT

    with _count_fingerprints_and_json_loads(monkeypatch) as ctx_2000:
        prepared_2000 = prepare_background_context(
            agent=agent,
            store=store,
            thread=target_thread,
            request=request,
        )

    _populate_wake_range(root, threads, start=_INITIAL_WAKE_COUNT, end=_EXPANDED_WAKE_COUNT)
    prepare_background_context(agent=agent, store=store, thread=target_thread, request=request)

    with _count_fingerprints_and_json_loads(monkeypatch) as report_4000:
        signals_4000, errors_4000 = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not errors_4000
    assert len(signals_4000) == _LIMIT_COUNT

    with _count_fingerprints_and_json_loads(monkeypatch) as ctx_4000:
        prepared_4000 = prepare_background_context(
            agent=agent,
            store=store,
            thread=target_thread,
            request=request,
        )

    expected_4000, _ = _full_scan_reference(root, limit=_LIMIT_COUNT)
    assert [item.to_dict() for item in signals_4000] == expected_4000
    assert prepared_4000.payload.pending_wake_signals == [
        model_visible_wake_signal(row) or {}
        for row in expected_4000
        if row["thread_id"] == target_thread.thread_id
    ]
    assert isinstance(prepared_2000.payload.pending_wake_signals, list)

    budget = _MAX_CALLS_MULTIPLIER_COUNT * _LIMIT_COUNT
    summary = (report_2000, report_4000, ctx_2000, ctx_4000)
    assert report_2000["fingerprints"] <= budget, summary
    assert report_2000["json_loads"] <= budget, summary
    assert report_4000["fingerprints"] <= budget, summary
    assert report_4000["json_loads"] <= budget, summary
    assert report_2000 == report_4000, summary

    assert ctx_2000["fingerprints"] <= budget, summary
    assert ctx_2000["json_loads"] <= budget, summary
    assert ctx_4000["fingerprints"] <= budget, summary
    assert ctx_4000["json_loads"] <= budget, summary
    assert ctx_2000 == ctx_4000, summary


@pytest.mark.parametrize("channel", ["internal", "feishu"])
def test_top20_ordering_global_slice_then_thread_filter_and_corrupt_errors(
    tmp_path: Path,
    channel: str,
) -> None:
    root = tmp_path / channel / "conversations"
    store = ConversationStore(root)
    t0, t1, t2, t3 = _create_threads(store, channel=channel, count=4)
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"))

    # 构造 14 条 urgent（含相同时间戳、跨线程混排）+ 30 条 normal（含已处理残留与相同时间戳）。
    for idx in range(14):
        thread = (t0, t1, t2)[idx % 3]
        created_at = 50.0 + float(idx // 3)
        _write_synthetic_wake(
            root,
            kind="urgent",
            wake_id=f"wake-u-{13 - idx:02d}",
            thread_id=thread.thread_id,
            created_at=created_at,
        )
    for idx in range(30):
        # t3 的所有唤醒都排在全局前 20 名之外，验证"先全局取 20 条再按线程筛"不会越界捞出 t3。
        thread = t3 if idx >= 10 else (t0, t1, t2)[idx % 3]
        created_at = 200.0 + float(idx // 2)
        _write_synthetic_wake(
            root,
            kind="normal",
            wake_id=f"wake-n-{29 - idx:02d}",
            thread_id=thread.thread_id,
            created_at=created_at,
        )
    _write_synthetic_wake(
        root,
        kind="urgent",
        wake_id="wake-already-handled",
        thread_id=t0.thread_id,
        created_at=1.0,
        status="handled",
    )

    # 注入三类损坏记录：语法损坏 JSON、非对象 JSON、字段建模失败 JSON。
    corrupt_syntax = root / "wake_queue" / "urgent" / "wake-bad-syntax.json"
    corrupt_syntax.write_text("{corrupt json", encoding="utf-8")
    corrupt_list = root / "wake_queue" / "normal" / "wake-bad-list.json"
    corrupt_list.write_text("[]", encoding="utf-8")
    corrupt_field = root / "wake_queue" / "normal" / "wake-bad-created-at.json"
    corrupt_field.write_text(
        json.dumps(
            {
                "wake_signal_id": "wake-bad-created-at",
                "thread_id": t0.thread_id,
                "urgency": "normal",
                "status": "pending",
                "created_at": "not-a-float",
            }
        ),
        encoding="utf-8",
    )

    # 热索引前后逐轮比对独立全扫参考真值。
    expected_rows, expected_errors = _full_scan_reference(root, limit=_LIMIT_COUNT)
    assert len(expected_rows) == _LIMIT_COUNT
    assert {err["path"] for err in expected_errors} == {
        str(corrupt_syntax),
        str(corrupt_list),
        str(corrupt_field),
    }

    for _ in range(2):
        signals, load_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
        assert [item.to_dict() for item in signals] == expected_rows
        assert load_errors == expected_errors

        for thread in (t0, t1, t2, t3):
            expected_for_thread = [
                model_visible_wake_signal(row) or {}
                for row in expected_rows
                if row["thread_id"] == thread.thread_id
            ]
            assert pending_wake_payload(store, thread.thread_id, limit=_LIMIT_COUNT) == [
                row for row in expected_rows if row["thread_id"] == thread.thread_id
            ]
            prepared = prepare_background_context(
                agent=agent,
                store=store,
                thread=thread,
                request=_ContextRequest(thread_id=thread.thread_id),
            )
            assert prepared.payload.pending_wake_signals == expected_for_thread
            wake_error_paths = {
                err.get("path")
                for err in prepared.payload.load_errors
                if err.get("context") == "conversation.wake_signal.read"
            }
            assert wake_error_paths == {
                str(corrupt_syntax),
                str(corrupt_list),
                str(corrupt_field),
            }
        # t3 虽有待处理唤醒，但均在全局 top-20 之外，按线程后筛结果必须为空。
        assert pending_wake_payload(store, t3.thread_id, limit=_LIMIT_COUNT) == []


def test_newly_written_and_deleted_wakes_take_effect_immediately_and_keep_batching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    t_target, t_other = _create_threads(store, channel="internal", count=2)
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"))
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})

    # 先写入 30 条 urgent 唤醒预热索引。
    for idx in range(30):
        _write_synthetic_wake(
            root,
            kind="urgent",
            wake_id=f"wake-seed-{idx:03d}",
            thread_id=t_other.thread_id,
            created_at=100.0 + float(idx),
        )
    initial, errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not errors
    assert [item.wake_signal_id for item in initial] == [
        f"wake-seed-{idx:03d}" for idx in range(_LIMIT_COUNT)
    ]

    # 1) 刚通过 WakeStore 写入的高优更早唤醒，下一次读取立刻出现在队首。
    inserted_first = store.wakes.raise_signal(
        {
            "thread_id": t_target.thread_id,
            "urgency": "urgent",
            "reason": "task_input_resolved",
            "root_task_id": "task-batch-1",
            "now": 10.0,
        }
    )
    after_write, errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not errors
    assert [item.to_dict() for item in after_write] == _full_scan_reference(
        root, limit=_LIMIT_COUNT
    )[0]
    assert after_write[0].wake_signal_id == inserted_first.wake_signal_id

    prepared_after_write = prepare_background_context(
        agent=agent,
        store=store,
        thread=t_target,
        request=_ContextRequest(thread_id=t_target.thread_id),
    )
    assert [
        row["wake_signal_id"] for row in prepared_after_write.payload.pending_wake_signals
    ] == [inserted_first.wake_signal_id]

    # 2) 再为同一会话、同一任务写入一条排在全局 top-20 之外的同原因普通唤醒，验证消费合批仍完整。
    inserted_sibling = store.wakes.raise_signal(
        {
            "thread_id": t_target.thread_id,
            "urgency": "normal",
            "reason": "task_input_resolved",
            "root_task_id": "task-batch-1",
            "now": 500.0,
        }
    )
    # 全局 top-20 已被 31 条 urgent 占满，因此后台上下文先取 20 再筛只看到 inserted_first。
    assert [
        row["wake_signal_id"]
        for row in pending_wake_payload(store, t_target.thread_id, limit=_LIMIT_COUNT)
    ] == [inserted_first.wake_signal_id]

    claimed_requests: list[dict[str, Any]] = []

    def fake_run_claimed(_execution, req: dict[str, Any]) -> BackgroundMainAgentReport:
        claimed_requests.append(req)
        return BackgroundMainAgentReport(
            req["thread_id"],
            req["task_id"],
            req["reason"],
            "ok",
            req["route_channel"],
            req["route_target"],
            req["now"],
        )

    monkeypatch.setattr(background_claim, "run_claimed", fake_run_claimed)
    reports = scheduler.tick_thread(t_target.thread_id, now=600.0)
    assert len(reports) == 1
    assert claimed_requests[0]["wake_signal"].metadata["batched_wake_signal_ids"] == [
        inserted_first.wake_signal_id,
        inserted_sibling.wake_signal_id,
    ]

    # 3) 消费确认（删除）与直接磁盘删除后，下一次查询均不再出现，后排唤醒补进 top-20。
    after_consume, errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not errors
    assert inserted_first.wake_signal_id not in {item.wake_signal_id for item in after_consume}
    assert [item.to_dict() for item in after_consume] == _full_scan_reference(
        root, limit=_LIMIT_COUNT
    )[0]

    store.wakes.mark_handled("wake-seed-000", now=601.0)
    (root / "wake_queue" / "urgent" / "wake-seed-001.json").unlink()
    after_delete, errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not errors
    assert [item.wake_signal_id for item in after_delete] == [
        f"wake-seed-{idx:03d}" for idx in range(2, 2 + _LIMIT_COUNT)
    ]
    assert [item.to_dict() for item in after_delete] == _full_scan_reference(
        root, limit=_LIMIT_COUNT
    )[0]


def _atomic_replace_text(target: Path, content: str) -> None:
    """按产品原子写同一方式（同目录临时文件 + os.replace）模拟另一进程改写同名唤醒文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    # 产品目前保证的是：晚于本进程最近一次写入至少一个目录时钟刻度的外部改动一定看得到。先等刻度走过去，再当“另一进程”写。
    probe = target.parent.with_name(".clock-probe")
    probe.touch()
    while probe.stat().st_mtime_ns <= target.parent.stat().st_mtime_ns:
        probe.touch()
    staged = target.parent / f".{target.name}.external.tmp"
    staged.write_text(content, encoding="utf-8")
    staged.replace(target)


def test_exceeding_max_entries_eviction_keeps_front_wakes_and_load_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    max_entries = 25
    for kind in ("urgent", "normal"):
        store.storage.indexes.get(f"wake:{kind}").max_entries = max_entries
    t0, t1 = _create_threads(store, channel="internal", count=2)
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"))

    # 先写入不超过 max_entries 的前排高优唤醒与两类坏账（语法损坏 + 字段建模失败），预热全局与按线程视图。
    for idx in range(12):
        _write_synthetic_wake(
            root,
            kind="urgent",
            wake_id=f"wake-front-{idx:03d}",
            thread_id=t0.thread_id,
            created_at=1.0 + float(idx),
        )
    for idx in range(8):
        _write_synthetic_wake(
            root,
            kind="normal",
            wake_id=f"wake-norm-early-{idx:03d}",
            thread_id=t1.thread_id,
            created_at=50.0 + float(idx),
        )
    urgent_bad_syntax = root / "wake_queue" / "urgent" / "wake-000-bad-syntax.json"
    urgent_bad_syntax.write_text("{corrupt urgent json", encoding="utf-8")
    urgent_bad_field = root / "wake_queue" / "urgent" / "wake-001-bad-field.json"
    urgent_bad_field.write_text(
        json.dumps(
            {
                "wake_signal_id": "wake-001-bad-field",
                "thread_id": t0.thread_id,
                "urgency": "urgent",
                "status": "pending",
                "created_at": "not-a-number",
            }
        ),
        encoding="utf-8",
    )

    warm_global, warm_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert len(warm_global) == _LIMIT_COUNT
    assert len(warm_errors) == 2
    warm_t0, warm_t0_errors = store.wakes.pending_report(
        limit=_LIMIT_COUNT, thread_id=t0.thread_id
    )
    assert len(warm_t0) == 12
    assert len(warm_t0_errors) == 2

    # 继续发布大量较晚唤醒使两个目录文件数均超过 max_entries，并新增损坏文件，触发 ScanIndex 预算淘汰。
    for idx in range(35):
        store.wakes.raise_signal(
            {
                "thread_id": t0.thread_id,
                "urgency": "urgent",
                "reason": "agent_event",
                "now": 200.0 + float(idx),
            }
        )
    for idx in range(25):
        store.wakes.raise_signal(
            {
                "thread_id": t1.thread_id,
                "urgency": "normal",
                "reason": "agent_event",
                "now": 400.0 + float(idx),
            }
        )
    normal_bad_syntax = root / "wake_queue" / "normal" / "wake-002-bad-normal.json"
    _atomic_replace_text(normal_bad_syntax, "{corrupt normal json")

    expected_global, expected_errors = _full_scan_reference(root, limit=_LIMIT_COUNT)
    assert {err["path"] for err in expected_errors} == {
        str(urgent_bad_syntax),
        str(urgent_bad_field),
        str(normal_bad_syntax),
    }
    assert [row["wake_signal_id"] for row in expected_global[:12]] == [
        f"wake-front-{idx:03d}" for idx in range(12)
    ]

    # 1) 按线程带 limit 读取（selected_paths 热路径触发 LRU 淘汰后进入 _pending_kind_ordered）绝不能丢前排或坏账。
    expected_all_rows, _ = _full_scan_reference(root, limit=0)
    expected_t0_top20 = [
        row for row in expected_all_rows if row["thread_id"] == t0.thread_id
    ][:_LIMIT_COUNT]
    t0_signals, t0_errors = store.wakes.pending_report(
        limit=_LIMIT_COUNT, thread_id=t0.thread_id
    )
    assert [item.to_dict() for item in t0_signals] == expected_t0_top20
    assert {err["path"] for err in t0_errors} == {
        str(urgent_bad_syntax),
        str(urgent_bad_field),
        str(normal_bad_syntax),
    }

    # 2) 全局 limit=20 与 prepare_background_context 在超 max_entries 时回退全扫，前排唤醒和报错与修前完全一致。
    with _count_fingerprints_and_json_loads(monkeypatch) as overflow_counts:
        global_signals, global_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert [item.to_dict() for item in global_signals] == expected_global
    assert global_errors == expected_errors
    assert overflow_counts["fingerprints"] >= 49 + 34

    prepared = prepare_background_context(
        agent=agent,
        store=store,
        thread=t0,
        request=_ContextRequest(thread_id=t0.thread_id),
    )
    assert prepared.payload.pending_wake_signals == [
        model_visible_wake_signal(row) or {}
        for row in expected_global
        if row["thread_id"] == t0.thread_id
    ]
    assert {
        err.get("path")
        for err in prepared.payload.load_errors
        if err.get("context") == "conversation.wake_signal.read"
    } == {
        str(urgent_bad_syntax),
        str(urgent_bad_field),
        str(normal_bad_syntax),
    }


def test_cross_process_replace_after_rank20_promotes_into_top20_or_reports_error(
    tmp_path: Path,
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    t_target, t_other = _create_threads(store, channel="feishu", count=2)
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"))

    # 预置 25 条 urgent（100..124）与 15 条 normal（200..214），并预热本进程索引。
    urgent_paths: list[Path] = []
    for idx in range(25):
        urgent_paths.append(
            _write_synthetic_wake(
                root,
                kind="urgent",
                wake_id=f"wake-u-{idx:03d}",
                thread_id=t_target.thread_id if idx >= 21 else t_other.thread_id,
                created_at=100.0 + float(idx),
            )
        )
    normal_paths: list[Path] = []
    for idx in range(15):
        normal_paths.append(
            _write_synthetic_wake(
                root,
                kind="normal",
                wake_id=f"wake-n-{idx:03d}",
                thread_id=t_target.thread_id,
                created_at=200.0 + float(idx),
            )
        )

    initial_signals, initial_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not initial_errors
    assert [item.wake_signal_id for item in initial_signals] == [
        f"wake-u-{idx:03d}" for idx in range(_LIMIT_COUNT)
    ]

    # 1) 另一进程把第 23 名（wake-u-022，原 created_at=122.0）原子替换成 created_at=5.0，下一次读取须跃入队首。
    promoted_path = urgent_paths[22]
    promoted_payload = json.loads(promoted_path.read_text(encoding="utf-8"))
    promoted_payload["created_at"] = 5.0
    _atomic_replace_text(
        promoted_path,
        json.dumps(promoted_payload, ensure_ascii=False, sort_keys=True),
    )

    after_promote, promote_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not promote_errors
    assert after_promote[0].wake_signal_id == "wake-u-022"
    assert after_promote[0].created_at == 5.0
    assert [item.to_dict() for item in after_promote] == _full_scan_reference(
        root, limit=_LIMIT_COUNT
    )[0]

    prepared_promoted = prepare_background_context(
        agent=agent,
        store=store,
        thread=t_target,
        request=_ContextRequest(thread_id=t_target.thread_id),
    )
    assert [
        row["wake_signal_id"] for row in prepared_promoted.payload.pending_wake_signals
    ] == ["wake-u-022"]

    # 2) 另一进程把第 21 名之后的 urgent（wake-u-024）写坏语法，并把排在 25 条 urgent 之后的 normal（wake-n-010）写坏字段。
    corrupted_urgent_path = urgent_paths[24]
    _atomic_replace_text(corrupted_urgent_path, "{corrupted by other process")
    corrupted_normal_path = normal_paths[10]
    bad_normal_payload = json.loads(corrupted_normal_path.read_text(encoding="utf-8"))
    bad_normal_payload["created_at"] = "corrupt-timestamp"
    _atomic_replace_text(
        corrupted_normal_path,
        json.dumps(bad_normal_payload, ensure_ascii=False, sort_keys=True),
    )

    expected_rows, expected_errors = _full_scan_reference(root, limit=_LIMIT_COUNT)
    assert {err["path"] for err in expected_errors} == {
        str(corrupted_urgent_path),
        str(corrupted_normal_path),
    }

    for _ in range(2):
        signals_after_corrupt, errors_after_corrupt = store.wakes.pending_report(
            limit=_LIMIT_COUNT
        )
        assert [item.to_dict() for item in signals_after_corrupt] == expected_rows
        assert errors_after_corrupt == expected_errors

    # 3) 另一进程通过真实 ConversationStore.wakes.cache_delivery 原子更新同名唤醒元数据，本进程也能立即看见。
    other_process_store = ConversationStore(root)
    other_process_store.wakes.cache_delivery("wake-u-022", {"prompt": "cross-process-delivery"})
    refreshed_signals, refreshed_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert refreshed_signals[0].wake_signal_id == "wake-u-022"
    assert refreshed_signals[0].metadata["owner_delivery"] == {
        "prompt": "cross-process-delivery"
    }
    assert refreshed_errors == expected_errors


def test_concurrent_interleaved_scan_and_stamp_never_misses_front_wake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    root = tmp_path / "conversations"
    store = ConversationStore(root)
    t0, t1 = _create_threads(store, channel="internal", count=2)

    urgent_paths: list[Path] = []
    for idx in range(25):
        urgent_paths.append(
            _write_synthetic_wake(
                root,
                kind="urgent",
                wake_id=f"wake-u-{idx:03d}",
                thread_id=t0.thread_id if idx == 22 else t1.thread_id,
                created_at=100.0 + float(idx),
            )
        )

    # 先预热一次索引，再改写第 25 名触发一次非稳态扫描。
    warm_signals, warm_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not warm_errors
    assert len(warm_signals) == _LIMIT_COUNT

    tail_payload = json.loads(urgent_paths[24].read_text(encoding="utf-8"))
    tail_payload["created_at"] = 124.5
    _atomic_replace_text(
        urgent_paths[24],
        json.dumps(tail_payload, ensure_ascii=False, sort_keys=True),
    )

    urgent_index = store.storage.indexes.get("wake:urgent")
    orig_note_complete = store_index.ScanIndex.note_ordered_scan_complete
    orig_prepare = store_index.ScanIndex.prepare_ordered_scan

    a_before_stamp = threading.Event()
    allow_a_stamp = threading.Event()
    b_entered_prepare = threading.Event()
    allow_b_finish = threading.Event()
    thread_ids: dict[str, int] = {}

    def hooked_note_complete(self, *args, **kwargs):
        if self is urgent_index and threading.get_ident() == thread_ids.get("A"):
            a_before_stamp.set()
            assert allow_a_stamp.wait(timeout=5.0)
        return orig_note_complete(self, *args, **kwargs)

    def hooked_prepare(self, *args, **kwargs):
        if self is urgent_index and threading.get_ident() == thread_ids.get("B"):
            b_entered_prepare.set()
            assert allow_b_finish.wait(timeout=5.0)
        return orig_prepare(self, *args, **kwargs)

    results: dict[str, Any] = {}
    errors_caught: list[BaseException] = []

    def run_thread_a() -> None:
        thread_ids["A"] = threading.get_ident()
        try:
            results["A"] = store.wakes.pending_report(limit=_LIMIT_COUNT)
        except BaseException as exc:
            errors_caught.append(exc)

    def run_thread_b() -> None:
        thread_ids["B"] = threading.get_ident()
        try:
            results["B"] = store.wakes.pending_report(limit=_LIMIT_COUNT)
        except BaseException as exc:
            errors_caught.append(exc)

    with monkeypatch.context() as patch:
        patch.setattr(store_index.ScanIndex, "note_ordered_scan_complete", hooked_note_complete)
        patch.setattr(store_index.ScanIndex, "prepare_ordered_scan", hooked_prepare)

        thread_a = threading.Thread(target=run_thread_a, name="wake-scan-A")
        thread_a.start()
        assert a_before_stamp.wait(timeout=5.0)

        # 线程 A 已扫完旧版本并停在盖章前；此时把第 23 名提升到队首（created_at=1.0）。
        front_payload = json.loads(urgent_paths[22].read_text(encoding="utf-8"))
        front_payload["created_at"] = 1.0
        _atomic_replace_text(
            urgent_paths[22],
            json.dumps(front_payload, ensure_ascii=False, sort_keys=True),
        )

        # 线程 B 完成新目录列表与 usable 探测后停在 prepare_ordered_scan，再放行线程 A 盖章。
        thread_b = threading.Thread(target=run_thread_b, name="wake-scan-B")
        thread_b.start()
        assert b_entered_prepare.wait(timeout=5.0)

        allow_a_stamp.set()
        thread_a.join(timeout=5.0)
        assert not thread_a.is_alive()

        allow_b_finish.set()
        thread_b.join(timeout=5.0)
        assert not thread_b.is_alive()

    assert not errors_caught
    expected_rows, expected_errors = _full_scan_reference(root, limit=_LIMIT_COUNT)
    assert expected_rows[0]["wake_signal_id"] == "wake-u-022"
    assert expected_rows[0]["created_at"] == 1.0

    # 交错结束后，下一次读取绝不能因为线程 A 的旧盖章而漏掉队首的 wake-u-022。
    after_signals, after_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert after_errors == expected_errors
    assert after_signals[0].wake_signal_id == "wake-u-022"
    assert after_signals[0].created_at == 1.0
    assert [item.to_dict() for item in after_signals] == expected_rows


def test_directory_replacement_and_inode_reuse_see_new_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    t0, t1 = _create_threads(store, channel="internal", count=2)

    urgent_dir = root / "wake_queue" / "urgent"
    for idx in range(25):
        _write_synthetic_wake(
            root,
            kind="urgent",
            wake_id=f"wake-u-{idx:03d}",
            thread_id=t0.thread_id if idx == 22 else t1.thread_id,
            created_at=100.0 + float(idx),
        )

    warm_signals, warm_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not warm_errors
    assert [item.wake_signal_id for item in warm_signals] == [
        f"wake-u-{idx:03d}" for idx in range(_LIMIT_COUNT)
    ]

    # 1) 整个 urgent 目录被换成另一份全新目录（不同 st_ino），其中第 23 名跃升到队首。
    replacement_root = tmp_path / "replacement_stage"
    for idx in range(25):
        _write_synthetic_wake(
            replacement_root,
            kind="urgent",
            wake_id=f"wake-u-{idx:03d}",
            thread_id=t0.thread_id if idx == 22 else t1.thread_id,
            created_at=2.0 if idx == 22 else 100.0 + float(idx),
        )
    old_dir_stat = urgent_dir.stat()
    backup_dir = root / "wake_queue" / "urgent.old"
    urgent_dir.rename(backup_dir)
    (replacement_root / "wake_queue" / "urgent").rename(urgent_dir)
    new_dir_stat = urgent_dir.stat()
    assert (new_dir_stat.st_dev, new_dir_stat.st_ino) != (
        old_dir_stat.st_dev,
        old_dir_stat.st_ino,
    )

    with _count_fingerprints_and_json_loads(monkeypatch) as dir_swap_counts:
        after_swap, swap_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not swap_errors
    assert after_swap[0].wake_signal_id == "wake-u-022"
    assert after_swap[0].created_at == 2.0
    assert [item.to_dict() for item in after_swap] == _full_scan_reference(
        root, limit=_LIMIT_COUNT
    )[0]
    # 目录换代按全扫处理，全部 25 个文件都会走指纹核验。
    assert dir_swap_counts["fingerprints"] >= 25

    # 先再读一次回到稳态索引。
    re_warmed, re_warm_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)
    assert not re_warm_errors
    assert re_warmed[0].wake_signal_id == "wake-u-022"

    # 2) 同一文件名（wake-u-023，原排第 24 名）连续两次原子替换后恰好复用旧 inode，
    # 同时另一文件（wake-u-024）正常换新 inode；必须按四元组指纹发现 wake-u-023 的新内容。
    target_path = urgent_dir / "wake-u-023.json"
    old_target_ino = target_path.stat().st_ino
    step1_payload = json.loads(target_path.read_text(encoding="utf-8"))
    step1_payload["summary"] = "intermediate atomic replace"
    _atomic_replace_text(
        target_path,
        json.dumps(step1_payload, ensure_ascii=False, sort_keys=True),
    )
    step2_payload = json.loads(target_path.read_text(encoding="utf-8"))
    step2_payload["created_at"] = 0.5
    step2_payload["summary"] = "second atomic replace reusing old inode with longer summary text"
    _atomic_replace_text(
        target_path,
        json.dumps(step2_payload, ensure_ascii=False, sort_keys=True),
    )
    other_path = urgent_dir / "wake-u-024.json"
    other_payload = json.loads(other_path.read_text(encoding="utf-8"))
    other_payload["created_at"] = 124.75
    _atomic_replace_text(
        other_path,
        json.dumps(other_payload, ensure_ascii=False, sort_keys=True),
    )

    real_take_inodes = store_index._take_scan_inodes

    def reused_inode_snapshot(directory: Path, pattern: str, names):
        inodes = real_take_inodes(directory, pattern, names)
        if inodes is not None and directory == urgent_dir and "wake-u-023.json" in inodes:
            inodes = dict(inodes)
            inodes["wake-u-023.json"] = old_target_ino
        return inodes

    real_fp = store_index._file_fingerprint

    def reused_inode_fp(path: Path):
        fp = real_fp(path)
        if fp is not None and path == target_path:
            return (old_target_ino, fp[1], fp[2], fp[3])
        return fp

    with monkeypatch.context() as patch:
        patch.setattr(store_index, "_take_scan_inodes", reused_inode_snapshot)
        patch.setattr(store_index, "_file_fingerprint", reused_inode_fp)
        after_reuse, reuse_errors = store.wakes.pending_report(limit=_LIMIT_COUNT)

    assert not reuse_errors
    assert after_reuse[0].wake_signal_id == "wake-u-023"
    assert after_reuse[0].created_at == 0.5
    assert [item.to_dict() for item in after_reuse] == _full_scan_reference(
        root, limit=_LIMIT_COUNT
    )[0]


