"""用同一代 Gateway 的周期维护验证两个渠道的旧格式合包和热更新冷静期。"""

import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import serialize_private_json_no_newline
from agent_py_agent.agent.common.json_io import write_json_file_atomic as write_owner_json
from agent_py_agent.agent.conversation import store_io as compact
from agent_py_agent.agent.conversation.compact_checkpoint import _read_cold_payload
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as terminal
from agent_py_agent.agent.gateway_parts.io import (
    gateway_lock_retirement_scope,
    gateway_turn_transition,
)
from agent_py_agent.agent.gateway_parts.owner_retention import lookup_sealed_receipt
from agent_py_agent.agent.gateway_parts.paths import gateway_paths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.observability import task_call_retention as telemetry
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.settings.live_switches import (
    live_config_write_scope,
    refresh_live_switches,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import (
    _partial_retry_at,
    owner_retention_maintenance_at,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.runtime_paths import (
    apply_runtime_paths_to_config,
    resolve_runtime_paths_for_agent,
)
from agent_py_agent.agent.user_space.storage_migration import legacy_segment_unlink_guard
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests import test_stage12_gateway_loose_file_packing as gateway_fixtures
from agent_py_agent.tests.test_stage12_compact_evidence_packing import _raw, _ref
from agent_py_agent.tests.test_stage12_gateway_loose_file_packing import _values
from agent_py_agent.tests.test_stage12_task_call_packing import old_task
from agent_py_agent.tests.test_stage12_tool_result_packing import body, legacy_path
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import (
    _old_birth,
    _turn_lock,
    _write_stop_fact,
)

_DAY = 86400
# 迁移每片最多 512 项，W3 每片最多合包 128 个原件（每任务两件）。两边都必须跨片。
_MIGRATION_ENTRIES = 512
_RECORDS = _MIGRATION_ENTRIES + 1
_TASKS = 65


@pytest.fixture(autouse=True)
def _legacy_loose_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.mark.parametrize("publish_hold", [False, True], ids=["deployed-grace", "owner-hold"])
def test_legacy_unlink_guard_rechecks_policy_already_published(tmp_path, publish_hold):
    base = ensure_my_agent_home(tmp_path / "home")
    scoped = ensure_owner_home(base.root, OwnerIdentity.provider_user("feishu", "ou-stage12-policy"))
    config_path = tmp_path / "agent.yaml"
    config_path.write_text("legacy_segment_unlink_grace_days: 7\n", encoding="utf-8")
    config = load_config(config_path)
    refresh_live_switches(config)
    now = time.time()

    checked = Event()
    continue_unlink = Event()

    def unlink_when_authorized():
        for home in (base.owner_home_dir, scoped.home_dir):
            with legacy_segment_unlink_guard(config, home, now - 8 * _DAY, now=now) as allowed:
                assert allowed
        checked.set()
        assert continue_unlink.wait(5)
        allowed_after = []
        for home in (base.owner_home_dir, scoped.home_dir):
            with legacy_segment_unlink_guard(config, home, now - 8 * _DAY, now=now) as allowed:
                allowed_after.append(allowed)
        return allowed_after

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(unlink_when_authorized)
        try:
            assert checked.wait(5)
            if publish_hold:
                policy = json.loads(scoped.retention_json.read_bytes())
                write_owner_json(scoped.retention_json, {**policy, "legal_hold": True})
            else:
                with live_config_write_scope((config_path,)):
                    config_path.write_text("legacy_segment_unlink_grace_days: 30\n", encoding="utf-8")
                # 受理者尚未应用，发布者已经完成新快照。
                assert config.legacy_segment_unlink_grace_days == 7
        finally:
            continue_unlink.set()
        assert pending.result(timeout=5) == [publish_hold, False]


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

    # W3 合包前还要逐项核验任务头和轮次，单个目录项至少占一拍，复扫也要重新走。
    for index in range(_TASKS):
        task_id = f"legacy-{index:04d}"
        meta, frames, round_row = old_task(task_dir, owner_id, task_id, int(start) + index)
        originals[task_dir / f"{task_id}.json"] = meta
        originals[task_dir / f"{task_id}.rounds.jsonl"] = frames
        calls.append((task_id, meta, frames, round_row))
    return originals, (owner, compact_root, inspector, payloads, results, calls)


def _legacy_input_files(paths, start):
    expected = {}
    (paths.root / "input_receipts").mkdir(parents=True, mode=0o700, exist_ok=True)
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
            # 先造旧版静态快照。当前 Gateway 的入站发表会创建现代索引和锁旁车。
            raw = serialize_private_json_no_newline(receipt.to_dict()).encode("utf-8")
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
                handle.write(raw)
            expected[path] = (key, receipt, raw)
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


# 双渠道各域跨片，使用真实持久化、策略复扫和回收，保留每拍的生产额度。
@pytest.mark.timeout(1200)
def test_gateway_ready_auto_pack_hot_grace_and_authorized_retirement(tmp_path, monkeypatch):
    base = ensure_my_agent_home(tmp_path / "home")
    scoped = ensure_owner_home(base.root, OwnerIdentity.provider_user("feishu", "ou-stage12"))
    paths = gateway_paths_from_root(base.owner_workspace_dir / "runtime/services/gateway")
    start = time.time()
    inputs = _legacy_input_files(paths, start)
    originals = {path: entry[2] for path, entry in inputs.items()}
    owners = []
    for owner, channel in ((base.owner_home_dir, "local"), (scoped.home_dir, "feishu")):
        loose, evidence = _legacy_owner_files(owner, channel, start)
        originals.update(loose)
        owners.append(evidence)

    retention_interval = 1

    def set_policy(path, *, owner_hold=False):
        policy = json.loads(path.read_bytes())
        policy.update(
            maintenance_enabled=True,
            maintenance_interval_seconds=retention_interval,
            legal_hold=owner_hold,
            legal_hold_task_ids=["legacy-0000"],
        )
        write_owner_json(path, policy)

    set_policy(base.owner_retention_json)
    set_policy(scoped.retention_json)

    config_path = tmp_path / "agent.yaml"

    def publish_config(days):
        with live_config_write_scope([config_path]):
            config_path.write_text(
                "storage_migration_cpu_budget_percent: 100\n"
                "owner_maintenance_scan_interval_seconds: 1\n"
                "retention_scan_slice_ms: 75\n"
                f"retention_scan_slice_entries: {_MIGRATION_ENTRIES}\n"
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
        **{**vars(time), "monotonic": lambda: monotonic() + offset, "time": lambda: now}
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
    owner_cursor = {}
    owner_completed = Counter()
    owner_graces = Counter()
    active_owner = None
    task_packed = Counter()
    task_unlinked = Counter()
    receipt_errors = []
    dispatch = gateway_loops._compact_legacy_slice
    maintain = telemetry.maintain_task_call_telemetry_lane
    compact_tasks = telemetry._compact_legacy_slice

    def observe_dispatch(kind, source, options, *, still_idle):
        receipt = dispatch(kind, source, {**options, "now": now}, still_idle=still_idle)
        if receipt is not None:
            key = kind, (source.root if kind == "gateway_terminal" else source)
            if receipt.get("errors") or receipt.get("error"):
                receipt_errors.append((*key, receipt))
            observation = (*key, options["unlink_grace_seconds"], now)
            migration_calls[observation] += 1
            migration_completed[observation] += receipt["complete"]
            migration_packed[key] += receipt["packed"]
            migration_unlinked[key] += receipt["unlinked"]
        return receipt

    def observe_owner_lane(request):
        nonlocal active_owner
        if request.cursor.get("phase") != "legacy_pack":
            receipt = maintain(request)
            owner_cursor[request.home.owner_home_dir] = receipt["cursor"]
            return receipt
        active_owner = request.home.owner_home_dir
        if request.kind != "task_call_telemetry" or request.legal_hold:
            receipt_errors.append((request.kind, active_owner, "owner 留存授权不匹配", request.legal_hold))
        try:
            receipt = maintain(request)
            observation = active_owner, now
            owner_cursor[active_owner] = receipt["cursor"]
            owner_completed[observation] += receipt["complete"]
            return receipt
        finally:
            active_owner = None

    # 只做投影的维护拍也能封段。单项可在返回后执行，按入队时的 owner 核验，不能沿用下一拍的授权。
    projected_owner = ContextVar("projected_owner", default=None)
    advance_projection = telemetry.advance_legacy_pack_without_unlink
    acquire = telemetry._slice_workers.acquire

    def observe_projection(request, result):
        owner = request.home.owner_home_dir
        if request.kind != "task_call_telemetry" or request.legal_hold:
            receipt_errors.append((request.kind, owner, "owner 投影授权不匹配", request.legal_hold))
        with projected_owner.set(owner):
            return advance_projection(request, result)

    def observe_acquire(owner, options, operation):
        admitted = projected_owner.get()
        _period, _size, _grace, allow_unlink, _held = options
        if owner != admitted or allow_unlink is not False:
            receipt_errors.append(("后台封段须获对应 owner 的不可删除授权", owner, admitted, options))

        def observed():
            with projected_owner.set(admitted):
                return operation()

        return acquire(owner, options, observed)

    def observe_task_pack(owner, **kwargs):
        projected = projected_owner.get()
        expected_owner = active_owner if projected is None else projected
        if owner != expected_owner:
            receipt_errors.append(("W3 只能从对应 owner 的留存通道进入", owner, expected_owner))
        receipt = compact_tasks(owner, **kwargs)
        if projected is not None and receipt["unlinked"]:
            receipt_errors.append(("投影封段不得删除原件", projected, receipt))
        if receipt["errors"]:
            receipt_errors.append(("task_call_telemetry", owner, receipt))
        owner_graces[owner, kwargs["unlink_grace_seconds"], now] += 1
        task_packed[owner] += receipt["packed"]
        task_unlinked[owner] += receipt["unlinked"]
        return receipt

    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", observe_dispatch)
    monkeypatch.setattr(telemetry, "maintain_task_call_telemetry_lane", observe_owner_lane)
    monkeypatch.setattr(telemetry, "advance_legacy_pack_without_unlink", observe_projection)
    monkeypatch.setattr(telemetry._slice_workers, "acquire", observe_acquire)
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
    retention_now = start

    def next_retention_tick(pending_owners):
        deadlines = []
        for owner in pending_owners:
            try:
                marker = json.loads((owner / "data/maintenance.json").read_bytes())
            except FileNotFoundError:
                return retention_now
            storage = marker.get("storage_maintenance", {})
            cursor = storage.get("cursors", {}).get("task_call_telemetry", {})
            lane_complete = ("task_call_telemetry" in storage.get("completed", ())
                             or cursor.get("complete") is True)
            # 隔了两天以上才又轮到的那一拍只记日期，下一次按到期时刻走。
            noted_only = marker.get("clock_gap_preserved_at") == marker.get("last_attempt_at")
            if (marker.get("maintenance_partial") is True and not noted_only
                    and marker.get("maintenance_partial_stalled") is not True and not lane_complete):
                return retention_now
            last_attempt = marker.get("last_attempt_at", 0)
            # 配额可能单独到期；封段停滞时还要观察原留存周期与续片退避。
            due = owner_retention_maintenance_at(owner, now=retention_now, marker=marker)
            retry = _partial_retry_at(marker, last_attempt)
            deadlines.extend(
                deadline for deadline in (due, last_attempt + retention_interval, retry)
                if deadline is not None and deadline > retention_now
            )
        return min(deadlines, default=retention_now)

    def w3_progress(pending_owners):
        return tuple((task_packed[owner], task_unlinked[owner], owner_completed[owner, now])
                     for owner in pending_owners)

    def periodic_until(predicate, *, advance_migration=True, migration_complete=None, retention_pending=None):
        nonlocal offset, migration_elapsed, retention_now
        retention_now = max(now, retention_now)
        roots = [owner for owner, *_ in owners]
        window_start = monotonic()
        last_progress = None
        unchanged = 0
        phase_limit = 2_000
        for tick in range(1, phase_limit + 1):
            pending_owners = retention_pending() if retention_pending is not None else []
            if pending_owners:
                previous_progress = w3_progress(pending_owners)
                report = retention.tick(now=retention_now)
                assert not receipt_errors, receipt_errors
                assert not report["failed"] and not report["refused"], report
                if previous_progress == w3_progress(pending_owners):
                    retention_now = next_retention_tick(retention_pending())
            if advance_migration and (migration_complete is None or not migration_complete()):
                # 推进迁移车道的周期时钟。留存拍仍使用宿主截止时间。
                migration_elapsed += 1.0
                offset = migration_elapsed
                try:
                    migration.tick()
                finally:
                    offset = 0.0
                assert not receipt_errors, receipt_errors
            done = predicate()
            if tick % 50 and not done and tick < phase_limit:
                continue
            # 观察轮次页续点而不只看合包数。重复调度、无变化的已完成回执不算新进度。
            packed = tuple(migration_packed[key] for key in expected)
            unlinked = tuple(migration_unlinked[key] for key in expected)
            completed = tuple(key for key, count in migration_completed.items() if count)
            progress = packed, unlinked, completed, w3_progress(roots), tuple(owner_cursor.get(o) for o in roots)
            unchanged = unchanged + 1 if progress == last_progress else 0
            last_progress = progress
            duration = (monotonic() - window_start) * 1000 / (tick % 50 or 50)
            phases = tuple(owner_cursor.get(o, {}).get("phase") for o in roots)
            status = (
                f"tick={tick} ms/tick={duration:.1f} grace={config.legacy_segment_unlink_grace_days} "
                f"migration_packed={packed} unlinked={unlinked} "
                f"task_packed={tuple(task_packed[o] for o in roots)} "
                f"w3_progress={w3_progress(roots)} phases={phases}"
            )
            print(status)
            if done:
                return
            if unchanged >= 5:
                pytest.fail(f"周期维护连续 250 拍无可见进展：{status}")
            if tick == phase_limit:
                pytest.fail(f"周期维护达到分阶段拍数上限：{status}")
            window_start = monotonic()

    def migration_packed_all():
        return migration_packed == expected

    def pending_pack_owners():
        return [owner for owner, *_ in owners if task_packed[owner] != 2 * _TASKS]

    # 两条车道交替推进至各自达标，已达标车道停止发送额外拍。
    periodic_until(lambda: migration_packed_all() and not pending_pack_owners(),
                   migration_complete=migration_packed_all, retention_pending=pending_pack_owners)
    assert all(migration_calls[kind, source, 7 * _DAY, now] > 1 for kind, source in expected)
    assert all(owner_graces[owner, 7 * _DAY, now] > 1 for owner, *_ in owners)
    assert not (migration_unlinked.total() or task_unlinked.total())
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    _verify_reads(owners, paths, inputs)
    print(f"7 天配置首次维护：双渠道保留并读回 {len(originals)} 个原件")

    publish_config(30)
    now = start + 8 * _DAY
    # 先独立运行 owner 拍，证明 W3 的部署配置刷新来自 owner 留存入口。
    periodic_until(
        lambda: all(owner_completed[owner, now] for owner, *_ in owners),
        advance_migration=False,
        retention_pending=lambda: [owner for owner, *_ in owners if not owner_completed[owner, now]],
    )
    # 上轮已完成的 legacy_pack 游标会先恢复到 packed 阶段。只采用实际合包调用的策略。
    observed_graces = {(owner, grace) for owner, grace, timestamp in owner_graces if timestamp == now}
    assert observed_graces == {(owner, 30 * _DAY) for owner, *_ in owners}, owner_graces
    # 机器快时，上一阶段已把每个人整理完、看过一遍；一小时内不再看他，换了配置也从下一次轮到时起用。
    migration_elapsed += gateway_loops._OWNER_STORAGE_REVISIT_SECONDS
    periodic_until(
        lambda: all(migration_completed[kind, source, 30 * _DAY, now] for kind, source in expected),
    )
    assert config.legacy_segment_unlink_grace_days == 30
    assert not (migration_unlinked.total() or task_unlinked.total())
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    print(f"第 8 天按实时 30 天配置完成复扫：双渠道保留 {len(originals)} 个原件")

    # 整个 owner 的保全覆盖飞书 W1/W2/W3。解除后只剩两边的逐任务保全。
    set_policy(scoped.retention_json, owner_hold=True)
    publish_config(0)
    now += 2

    def scoped_decision():
        return json.loads((scoped.data_dir / "maintenance.json").read_bytes())["apply_outcome"]

    # 飞书 owner 到了自己的时刻才重新判定；本机 owner 一路没有停顿时，删完那一拍它还没轮到，所以两件事都要等到。
    periodic_until(
        lambda: task_unlinked[base.owner_home_dir] == 2 * (_TASKS - 1) and scoped_decision() == "legal_hold",
        advance_migration=False,
        retention_pending=lambda: [base.owner_home_dir],
    )
    assert owner_graces[base.owner_home_dir, 0, now], owner_graces
    assert task_unlinked[scoped.home_dir] == 0
    scoped_sources = {("compact_evidence", scoped.home_dir / "compact"), ("tool_result_blobs", scoped.home_dir)}
    expected_unheld = {key: value for key, value in expected.items() if key not in scoped_sources}
    # 上轮已完成整理的用户在一小时内不重扫；推进单调时钟越过复查间隔后验证 0 天配置生效。
    migration_elapsed += gateway_loops._OWNER_STORAGE_REVISIT_SECONDS
    periodic_until(
        lambda: migration_unlinked == Counter(expected_unheld)
        and all(migration_completed[kind, source, 0, now] for kind, source in scoped_sources),
    )
    held_originals = {path: raw for path, raw in originals.items() if path.is_relative_to(scoped.home_dir)}
    assert all(path.read_bytes() == raw for path, raw in held_originals.items())
    print(f"第 8 天按实时 0 天配置复扫：飞书 owner 保全覆盖 {len(held_originals)} 个原件")
    set_policy(scoped.retention_json)
    now += 2
    periodic_until(
        lambda: task_unlinked[scoped.home_dir] == 2 * (_TASKS - 1),
        advance_migration=False,
        retention_pending=lambda: [scoped.home_dir],
    )
    migration_elapsed += gateway_loops._OWNER_STORAGE_REVISIT_SECONDS
    periodic_until(lambda: migration_unlinked == expected)
    assert config.legacy_segment_unlink_grace_days == 0
    protected = {owner / "data/telemetry/task_calls" / name for owner, *_ in owners
                 for name in ("legacy-0000.json", "legacy-0000.rounds.jsonl")}
    assert {path for path in originals if path.exists()} == protected
    assert all(path.read_bytes() == originals[path] for path in protected)
    _verify_reads(owners, paths, inputs)
    print(f"第 8 天按实时 0 天配置回收：读回合包数据，按两边任务保全保留 {len(protected)} 个原件")


def test_host_pack_turn_keeps_both_channels_under_legal_hold(tmp_path, monkeypatch):
    host = ensure_my_agent_home(tmp_path / "host")
    scoped = ensure_owner_home(host.root, OwnerIdentity.provider_user("feishu", "ou-stage12-hold"))
    fallback = home_paths_with_owner(host, scoped)
    paths = gateway_paths_from_root(host.owner_workspace_dir / "runtime/services/gateway")
    config_path = tmp_path / "agent.yaml"
    # 此用例核对冻结与解冻，生产切片预算由上面的完整集成用例覆盖。
    config_path.write_text("storage_migration_cpu_budget_percent: 100\n"
                           "retention_scan_slice_ms: 5000\n"
                           "legacy_segment_unlink_grace_days: 0\n", encoding="utf-8")
    config = load_config(config_path)
    migration = gateway_loops._GatewayStorageMigrationController(
        GatewayRunContext(agent=SimpleNamespace(config=config, home_paths=fallback),
                          paths=paths, config_path=config_path),
    )
    start = gateway_fixtures._NOW
    now = start
    host_policy = json.loads(host.owner_retention_json.read_bytes())
    fallback_policy = json.loads(fallback.owner_retention_json.read_bytes())
    write_owner_json(fallback.owner_retention_json, {**fallback_policy, "maintenance_enabled": True, "legal_hold": False})
    write_owner_json(host.owner_retention_json, {**host_policy, "maintenance_enabled": True, "legal_hold": False})

    def values_for_channel(paths, key):
        submitted, response, receipt = _values(paths, key)
        channel, _ = key.split("-", 1)
        submitted["metadata"]["channel"] = channel
        submitted["user_id"] = "main" if channel == "local" else "ou-stage12-hold"
        return submitted, response, replace(
            receipt, prepared_request=submitted,
            client_input_digest=delivery._prepared_request_digest(submitted),
            prepared_payload_digest=delivery._prepared_payload_digest(submitted),
        )

    originals, primary = {}, {}
    monkeypatch.setattr(gateway_fixtures, "_values", values_for_channel)

    def finish(key, *, success):
        raw_primary = gateway_fixtures._finish(paths, key, new=False, success=success, sealed_stream=True)
        primary[key] = {paths.root / relative: raw for relative, raw in raw_primary.items()}
        folder = paths.done if success else paths.failed
        stream = folder / f"{key}.chunks.jsonl"
        stream.write_bytes(json.dumps({"event": "delta", "text": key}).encode() + b"\n")
        marker = recovery._terminal_projection_marker_path(paths, key)
        originals.update((path, path.read_bytes()) for path in (folder / f"{key}.json", marker, stream))

    receipts = []
    dispatch = gateway_loops._compact_legacy_slice

    def observe_dispatch(kind, source, options, *, still_idle):
        assert kind == "gateway_terminal" and source == paths
        report = dispatch(kind, source, {**options, "now": now}, still_idle=still_idle)
        receipts.append(report)
        return report

    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", observe_dispatch)
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(**{**vars(time), "time": lambda: now}))

    def sweep():
        receipts.clear()
        for _ in range(100):
            assert migration._host_pack_turn()
            report = receipts[-1]
            assert report is not None and not report["errors"], report
            if report["complete"]:
                return Counter({field: sum(report[field] for report in receipts)
                                for field in ("packed", "unlinked", "cohort_packed", "cohort_unlinked")})
        pytest.fail(f"宿主终态扫描未收尾: {receipts}")

    for channel in ("local", "feishu"):
        finish(f"{channel}-before", success=True)
    assert sweep()["unlinked"] == 6
    assert all(not path.exists() for files in primary.values() for path in files)
    for channel in ("local", "feishu"):
        finish(f"{channel}-held", success=False)
    assert len(originals) == 12
    for key in primary:
        with gateway_turn_transition(paths, key):
            assert _turn_lock(paths, key).is_file()

    write_owner_json(host.owner_retention_json, {**host_policy, "maintenance_enabled": True, "legal_hold": True})
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    with standalone_lifecycle_guard(paths.root) as lifecycle, gateway_lock_retirement_scope(paths, lifecycle) as drained:
        assert drained
        for day in (366, 374):
            now = start + day * _DAY
            held = sweep()
            assert held["unlinked"] == held["cohort_unlinked"] == 0
            assert all(path.read_bytes() == raw for path, raw in originals.items())
            assert all(path.read_bytes() == raw for key, files in primary.items() if key.endswith("-held")
                       for path, raw in files.items())
            assert all(_turn_lock(paths, key).is_file() for key in primary)
            with terminal._segment_index(paths) as db:
                assert set(db.execute("SELECT name,stream_only FROM gw_seg_cohort")) == {
                    (f"{key}.json", 0) for key in primary
                }

        write_owner_json(host.owner_retention_json, {**host_policy, "maintenance_enabled": True, "legal_hold": False})
        thawed = sweep()
        assert thawed["unlinked"] == 6 and thawed["cohort_unlinked"] == 12
        assert all(not _turn_lock(paths, key).exists() for key in primary)
        with terminal._segment_index(paths) as db:
            assert list(db.execute("SELECT name FROM gw_seg_cohort")) == []

    for path, raw in originals.items():
        assert not path.exists()
        assert lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) == raw


def _configured_host_migration(tmp_path, host, gateway_root):
    config_path = tmp_path / "explicit-gateway.yaml"
    config_path.write_text(
        f"gateway_workspace: {json.dumps(str(gateway_root))}\n"
        "legacy_segment_unlink_grace_days: 0\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    resolution = resolve_runtime_paths_for_agent(config, tmp_path, host)
    assert "gateway_workspace" in resolution.explicit_overrides
    apply_runtime_paths_to_config(config, resolution)
    agent = SimpleNamespace(config=config, home_paths=host, root=tmp_path)
    paths = gateway_paths(agent)
    assert paths.root == gateway_root
    context = GatewayRunContext(agent=agent, paths=paths, config_path=config_path)
    return paths, gateway_loops._GatewayStorageMigrationController(context)


@pytest.mark.parametrize("suffix", ["gateway", "workspace/runtime/services/gateway"], ids=["short", "owner-suffix"])
def test_external_gateway_uses_startup_owner_policy_for_both_channels(tmp_path, monkeypatch, suffix):
    host = ensure_my_agent_home(tmp_path / "host")
    scoped = ensure_owner_home(host.root, OwnerIdentity.provider_user("feishu", "ou-external"))
    paths, migration = _configured_host_migration(tmp_path, host, tmp_path / "volume" / suffix)
    paths.root.mkdir(parents=True, mode=0o700)
    terminal.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)

    def set_hold(path, hold):
        policy = json.loads(path.read_bytes())
        write_owner_json(path, {**policy, "maintenance_enabled": True, "legal_hold": hold})

    set_hold(scoped.retention_json, False)
    set_hold(host.owner_retention_json, True)

    def values_for_channel(paths, key):
        submitted, response, receipt = _values(paths, key)
        channel = key.split("-", 1)[0]
        submitted["metadata"]["channel"] = channel
        submitted["user_id"] = "main" if channel == "local" else "ou-external"
        return submitted, response, replace(
            receipt, prepared_request=submitted,
            client_input_digest=delivery._prepared_request_digest(submitted),
            prepared_payload_digest=delivery._prepared_payload_digest(submitted),
        )

    monkeypatch.setattr(gateway_fixtures, "_values", values_for_channel)
    legacy, native, projections = {}, {}, {}
    for channel in ("local", "feishu"):
        for index in range(4):
            key = f"{channel}-external-{index}"
            is_native = index == 3
            success = is_native or index % 2 == 0
            primary = gateway_fixtures._finish(paths, key, new=is_native, success=success)
            (native if is_native else legacy).update(primary)
            folder = paths.done if success else paths.failed
            marker = recovery._terminal_projection_marker_path(paths, key)
            for path in (folder / f"{key}.json", marker):
                projections[path.relative_to(paths.root).as_posix()] = path.read_bytes()
    assert len(legacy) == 18 and len(native) == 6 and len(projections) == 16
    assert all(not (paths.root / relative).exists() for relative in native)
    gateway_fixtures._verify(paths, native)

    now = gateway_fixtures._NOW + 366 * _DAY
    reports = []
    dispatch = gateway_loops._compact_legacy_slice

    def observe_dispatch(kind, source, options, *, still_idle):
        assert kind == "gateway_terminal" and source == paths
        assert options["max_ms"] == 75 and migration.cpu_budget == 0.25
        report = dispatch(kind, source, {**options, "now": now}, still_idle=still_idle)
        assert report is not None and not report["errors"], report
        reports.append((options["allow_unlink"], report))
        return report

    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", observe_dispatch)
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(**{**vars(time), "time": lambda: now}))

    def sweep(allow_unlink):
        reports.clear()
        for _ in range(100):
            migration._host_pack_turn()
            assert reports
            if reports[-1][1]["complete"]:
                assert {allowed for allowed, _ in reports} == {allow_unlink}
                return Counter({field: sum(report[field] for _, report in reports)
                                for field in ("packed", "unlinked", "cohort_unlinked")})
        pytest.fail(f"外置 Gateway 终态扫描未收尾: {reports}")

    held = sweep(False)
    assert held["packed"] == len(legacy)
    assert held["unlinked"] == held["cohort_unlinked"] == 0
    assert all((paths.root / relative).read_bytes() == raw for relative, raw in (legacy | projections).items())
    gateway_fixtures._verify(paths, legacy | native)

    # 让请求 owner 与启动宿主持相反状态，删除只应取启动宿主当前授权。
    set_hold(scoped.retention_json, True)
    set_hold(host.owner_retention_json, False)
    thawed = sweep(True)
    assert thawed["unlinked"] == len(legacy) and thawed["cohort_unlinked"] == len(projections)
    assert all(not (paths.root / relative).exists() for relative in legacy | native | projections)
    gateway_fixtures._verify(paths, legacy | native)
    assert all(lookup_sealed_receipt(paths, relative) == raw for relative, raw in projections.items())
    with terminal._segment_index(paths) as db:
        assert db.execute("SELECT name FROM gw_seg_cohort").fetchall() == []


@pytest.mark.parametrize(
    "shape, allowed",
    [
        ("startup-custom", True),
        ("other-owner-custom", False),
        ("invalid-id", False),
        ("normalized-id", False),
        ("internal-symlink", False),
        ("external-symlink", False),
        ("parent-traversal", False),
    ],
)
def test_gateway_host_policy_requires_unambiguous_owner_path(tmp_path, shape, allowed):
    host = ensure_my_agent_home(tmp_path / "host")
    other = ensure_owner_home(host.root, OwnerIdentity.provider_user("feishu", "ou-other"))
    suffix = "workspace/runtime/services/gateway"
    outside = tmp_path / "volume"
    if shape == "startup-custom":
        root = host.owner_workspace_dir / "custom-gateway"
    elif shape == "other-owner-custom":
        root = other.workspace_dir / "custom-gateway"
    elif shape == "invalid-id":
        root = host.owners_dir / "unknown-owner" / suffix
    elif shape == "normalized-id":
        root = host.owners_dir / "local" / "other-" / suffix
    elif shape == "internal-symlink":
        outside.mkdir()
        link = host.owners_dir / "local" / "linked"
        link.symlink_to(outside, target_is_directory=True)
        root = link / suffix
    elif shape == "external-symlink":
        outside.symlink_to(other.home_dir, target_is_directory=True)
        root = outside / "custom-gateway"
    else:
        outside.mkdir()
        root = outside / ".." / other.home_dir.relative_to(tmp_path) / "custom-gateway"
    root.mkdir(parents=True)
    paths, migration = _configured_host_migration(tmp_path, host, root)
    assert migration._host_pack_owner_root(paths) == (host.owner_home_dir if allowed else None)
