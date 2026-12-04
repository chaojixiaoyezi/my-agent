"""用同一代 Gateway 的周期维护验证两个渠道的旧格式合包和热更新冷静期。"""

import json
import time
from collections import Counter
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import store_io as compact
from agent_py_agent.agent.conversation.compact_checkpoint import _read_cold_payload
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as terminal
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.observability import task_call_retention as telemetry
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.settings.live_switches import live_config_write_scope
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.test_stage12_compact_evidence_packing import _raw, _ref
from agent_py_agent.tests.test_stage12_gateway_loose_file_packing import _values
from agent_py_agent.tests.test_stage12_task_call_packing import old_task
from agent_py_agent.tests.test_stage12_tool_result_packing import body, legacy_path

_DAY = 86400
_RECORDS = 1024


def _legacy_owner_files(owner, channel, start):
    compact_root = owner / "compact"
    evidence = compact_root / "evidence" / "legacy-thread"
    evidence.mkdir(parents=True, exist_ok=True)
    task_dir = owner / "data/telemetry/task_calls"
    task_dir.mkdir(parents=True, exist_ok=True)
    owner_id = "local/main" if channel == "local" else "providers/feishu/users/ou-stage12"
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    originals = {}
    payloads, results, calls = [], [], []
    for index in range(_RECORDS):
        data = {"receipt": index, "messages": [f"{channel} 的历史消息 {index}"]}
        raw = _raw(data)
        ref = _ref(raw)
        path = evidence / ref["ref"]
        path.write_bytes(raw)
        originals[path] = raw
        payloads.append((ref, data, raw))

        result, receipt, blob = body(index + (_RECORDS if channel == "feishu" else 0))
        path = legacy_path(owner, blob)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob.data)
        originals[path] = blob.data
        results.append((receipt, result, blob))

        task_id = f"legacy-{index:04d}"
        meta, frames, round_row = old_task(task_dir, owner_id, task_id, int(start) + index)
        originals[task_dir / f"{task_id}.json"] = meta
        originals[task_dir / f"{task_id}.rounds.jsonl"] = frames
        calls.append((task_id, meta, frames, round_row))
    return originals, (owner, compact_root, inspector, payloads, results, calls)


def _legacy_input_files(paths, start):
    expected = {}
    for channel, user_id in (("local", "main"), ("feishu", "ou-stage12")):
        for index in range(_RECORDS):
            key = f"{channel}-{index:04d}"
            submitted, _, receipt = _values(paths, key)
            submitted["metadata"]["channel"] = channel
            submitted["user_id"] = user_id
            receipt = replace(
                receipt,
                prepared_request=submitted,
                client_input_digest=delivery._prepared_request_digest(submitted),
                prepared_payload_digest=delivery._prepared_payload_digest(submitted),
                updated_at=start,
            )
            path = delivery.gateway_input_receipt_path(paths, key)
            write_json_file_atomic(path, receipt.to_dict())
            expected[path] = (key, receipt, path.read_bytes())
    return expected


def _verify_reads(owners, paths, inputs):
    for owner, compact_root, inspector, payloads, results, calls in owners:
        for ref, data, raw in payloads:
            assert compact.read_packed(compact_root, ("evidence", "legacy-thread", ref["ref"]), max_bytes=len(raw)) == raw
            assert _read_cold_payload(compact_root, "legacy-thread", ref) == data
        for receipt, result, blob in results:
            assert blobs.read_packed(owner, blob.digest) == blob.data
            assert blobs.rehydrate_tool_result(receipt, owner) == result
        with telemetry._pack_db(owner) as index:
            assert index is not None, owner
            for task_id, meta, frames, _ in calls:
                pointer = index.execute("SELECT * FROM task_calls WHERE task_id = ?", (task_id,)).fetchone()
                assert pointer is not None, (owner, task_id)
                assert telemetry._read_pointer(owner, pointer) == meta
                generation = json.loads(meta)["_rounds"]["generation"]
                assert b"".join(telemetry._round_image(owner, index, task_id, generation, len(frames))) == frames
        for task_id, _, _, round_row in calls:
            detail = inspector.get_task_call(task_id)
            assert detail["rounds"] == [round_row], (owner, task_id)
            assert detail["rounds_coverage"]["status"] == "complete", (owner, task_id)
    for key, receipt, raw in inputs.values():
        assert terminal.lookup_gateway_terminal_segment(paths, "input_receipts", f"{key}.json") == raw
        assert delivery.read_gateway_input_receipt(paths, key, snapshot_only=True) == receipt


def test_gateway_ready_auto_pack_hot_grace_and_authorized_retirement(tmp_path, monkeypatch):
    base = ensure_my_agent_home(tmp_path / "home")
    scoped = ensure_owner_home(base.root, OwnerIdentity.provider_user("feishu", "ou-stage12"))
    paths = gateway_paths_from_root(tmp_path / "gateway")
    start = time.time()
    inputs = _legacy_input_files(paths, start)
    originals = {path: entry[2] for path, entry in inputs.items()}
    owners = []
    for owner, channel in ((base.owner_home_dir, "local"), (scoped.home_dir, "feishu")):
        loose, evidence = _legacy_owner_files(owner, channel, start)
        originals.update(loose)
        owners.append(evidence)

    def set_policy(path, *, owner_hold=False):
        policy = json.loads(path.read_bytes())
        policy.update(
            maintenance_enabled=True,
            maintenance_interval_seconds=1,
            legal_hold=owner_hold,
            legal_hold_task_ids=["legacy-0000"],
        )
        write_json_file_atomic(path, policy)

    set_policy(base.owner_retention_json)
    set_policy(scoped.retention_json)

    config_path = tmp_path / "agent.yaml"

    def publish_config(days):
        with live_config_write_scope([config_path]):
            config_path.write_text(
                "storage_migration_cpu_budget_percent: 100\n"
                "owner_maintenance_scan_interval_seconds: 1\n"
                "retention_scan_slice_ms: 75\n"
                "retention_scan_slice_entries: 512\n"
                f"legacy_segment_unlink_grace_days: {days}\n",
                encoding="utf-8",
            )

    publish_config(7)
    config = load_config(config_path)
    context = GatewayRunContext(agent=SimpleNamespace(config=config, home_paths=base),
                                paths=paths, config_path=config_path)
    ready = Event()
    object.__setattr__(context, "cold_start_ready_event", ready)

    # 仅推进调度时钟并向原合包入口透传测试墙钟。真实 I/O、校验、游标和回执均由生产代码产生。
    offset = 0.0
    now = start
    monotonic = time.monotonic
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(
        **{**vars(time), "monotonic": lambda: monotonic() + offset}
    ))
    migration = gateway_loops._GatewayStorageMigrationController(context)
    # 启动静默窗走真实判断，留存控制器本身使用真实单调时钟及跨模块的绝对截止时间。
    offset = -gateway_loops.STARTUP_GRACE_WINDOW_SECONDS - 1
    retention = gateway_loops._GatewayOwnerMaintenanceController(context)
    offset = 0.0

    migration_packed = Counter()
    migration_unlinked = Counter()
    migration_calls = Counter()
    migration_completed = Counter()
    owner_calls = Counter()
    owner_completed = Counter()
    owner_graces = Counter()
    active_owner = None
    task_packed = Counter()
    task_unlinked = Counter()
    dispatch = gateway_loops._compact_legacy_slice
    maintain = telemetry.maintain_task_call_telemetry_lane
    compact_tasks = telemetry._compact_legacy_slice

    def observe_dispatch(kind, source, options, *, still_idle):
        receipt = dispatch(kind, source, {**options, "now": now}, still_idle=still_idle)
        if receipt is not None:
            assert not receipt.get("errors") and not receipt.get("error"), (kind, source, receipt)
            assert kind in {"compact_evidence", "tool_result_blobs", "gateway_terminal"}
            key = kind, (source.root if kind == "gateway_terminal" else source)
            observation = (*key, options["unlink_grace_seconds"], now)
            migration_calls[observation] += 1
            migration_completed[observation] += receipt["complete"]
            migration_packed[key] += receipt["packed"]
            migration_unlinked[key] += receipt["unlinked"]
        return receipt

    def observe_owner_lane(request):
        nonlocal active_owner
        if request.cursor.get("phase") != "legacy_pack":
            return maintain(request)
        assert request.kind == "task_call_telemetry" and not request.legal_hold
        active_owner = request.home.owner_home_dir
        try:
            receipt = maintain(request)
            observation = active_owner, now
            owner_calls[observation] += 1
            owner_completed[observation] += receipt["complete"]
            return receipt
        finally:
            active_owner = None

    def observe_task_pack(owner, **kwargs):
        assert owner == active_owner, "W3 仅能从 owner 留存通道进入"
        receipt = compact_tasks(owner, **kwargs)
        assert not receipt["errors"], (owner, receipt)
        owner_graces[owner, kwargs["unlink_grace_seconds"], now] += 1
        task_packed[owner] += receipt["packed"]
        task_unlinked[owner] += receipt["unlinked"]
        return receipt

    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", observe_dispatch)
    monkeypatch.setattr(telemetry, "maintain_task_call_telemetry_lane", observe_owner_lane)
    monkeypatch.setattr(telemetry, "_compact_legacy_slice", observe_task_pack)
    for _ in range(24):
        migration.tick()
    assert not migration_calls
    assert all(path.is_file() for path in originals)
    ready.set()

    expected = {("gateway_terminal", paths.root): len(inputs)}
    for owner, compact_root, *_ in owners:
        expected["compact_evidence", compact_root] = _RECORDS
        expected["tool_result_blobs", owner] = _RECORDS

    migration_elapsed = 0.0

    def periodic_until(predicate, *, advance_migration=True, advance_retention=True):
        nonlocal offset, migration_elapsed
        for _ in range(8_000):
            if advance_retention:
                report = retention.tick(now=now)
                assert not report["failed"] and not report["refused"], report
            if advance_migration:
                # 推进迁移车道的周期时钟。留存拍仍使用宿主截止时间。
                migration_elapsed += 1.0
                offset = migration_elapsed
                try:
                    migration.tick()
                finally:
                    offset = 0.0
            if predicate():
                return
        pytest.fail(
            f"周期维护未达到预期状态: now={now} grace={config.legacy_segment_unlink_grace_days} "
            f"packed={migration_packed} unlinked={migration_unlinked} "
            f"task_packed={task_packed} task_unlinked={task_unlinked} "
            f"owner_calls={owner_calls} owner_graces={owner_graces}"
        )

    periodic_until(lambda: migration_packed == expected
                   and all(task_packed[owner] == 2 * _RECORDS for owner, *_ in owners))
    assert not (migration_unlinked.total() or task_unlinked.total())
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    _verify_reads(owners, paths, inputs)
    print(f"7 天配置首次维护：双渠道保留并读回 {len(originals)} 个原件")

    publish_config(30)
    now = start + 8 * _DAY
    # 先独立运行 owner 拍，证明 W3 的部署配置刷新来自 owner 留存入口。
    periodic_until(lambda: all(owner_completed[owner, now] for owner, *_ in owners), advance_migration=False)
    # 上轮已完成的 legacy_pack 游标会先恢复到 packed 阶段。只采用实际合包调用的策略。
    observed_graces = {(owner, grace) for owner, grace, timestamp in owner_graces if timestamp == now}
    assert observed_graces == {(owner, 30 * _DAY) for owner, *_ in owners}, owner_graces
    periodic_until(
        lambda: all(migration_completed[kind, source, 30 * _DAY, now] for kind, source in expected),
        advance_retention=False,
    )
    assert config.legacy_segment_unlink_grace_days == 30
    assert not (migration_unlinked.total() or task_unlinked.total())
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    print(f"第 8 天按实时 30 天配置完成复扫：双渠道保留 {len(originals)} 个原件")

    # owner 保全应阻止飞书 W3 删除。解除后，仅两边的逐任务保全仍阻止回收。
    set_policy(scoped.retention_json, owner_hold=True)
    publish_config(0)
    now += 2
    periodic_until(
        lambda: task_unlinked[base.owner_home_dir] == 2 * (_RECORDS - 1),
        advance_migration=False,
    )
    assert owner_graces[base.owner_home_dir, 0, now], owner_graces
    assert task_unlinked[scoped.home_dir] == 0
    assert json.loads((scoped.data_dir / "maintenance.json").read_bytes())["apply_outcome"] == "legal_hold"
    periodic_until(lambda: migration_unlinked == expected, advance_retention=False)
    assert all(path.read_bytes() == raw for path, raw in originals.items()
               if path.is_relative_to(scoped.home_dir / "data/telemetry/task_calls"))
    set_policy(scoped.retention_json)
    now += 2
    periodic_until(
        lambda: task_unlinked[scoped.home_dir] == 2 * (_RECORDS - 1),
        advance_migration=False,
    )
    assert config.legacy_segment_unlink_grace_days == 0
    protected = {owner / "data/telemetry/task_calls" / name for owner, *_ in owners
                 for name in ("legacy-0000.json", "legacy-0000.rounds.jsonl")}
    assert {path for path in originals if path.exists()} == protected
    assert all(path.read_bytes() == originals[path] for path in protected)
    _verify_reads(owners, paths, inputs)
    print(f"第 8 天按实时 0 天配置回收：读回合包数据，按两边任务保全保留 {len(protected)} 个原件")
