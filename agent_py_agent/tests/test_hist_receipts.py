"""同一操作在两档合成历史上的文件调用数。时钟只用来跨越业务期限。"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.gateway_parts import stop_convergence as stops
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.session_lock import service as session_lock
from agent_py_agent.agent.subagents.cancellation import checkpoint_stopped_runner
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_s4_5g_idle_floor import DAY, _fs_calls, _settle_directory

_SIZES = (200, 2000)
_NOW = 1_800_000_000.0
_OWNERS = (OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_history"))


# 函数用途: 交替使用普通终端和飞书身份，按控制入口的身份摘要生成真实格式的回执。
def _receipt(number):
    owner = _OWNERS[number % 2]
    channel = "tui" if owner.provider == "local" else "feishu"
    scope = control_service.GatewayControlScope(
        owner.owner_id, channel, "room", {"message_id": f"history-{number}"}, resolved_owner=owner)
    operation, digest = ops.gateway_control_operation_identity(scope, "/stop")
    receipt = ops._new_control_operation_receipt(scope, "stop", "/stop", operation, digest)
    return replace(receipt, state="completed", updated_at=_NOW - DAY + number,
                   result={"kind": "stop", "ok": True, "message": "已停止"})


# 函数用途: 在隔离根写入合成历史，另一个进程可只凭路径原子替换同一回执。
def _store(paths, receipt):
    path = ops.gateway_control_operation_path(paths, receipt.operation_id)
    path.write_text(json.dumps(receipt.to_dict()), encoding="utf-8")
    return path


# 函数用途: 测到完整一轮结束，不能只量第一小片。
def _pass(paths, now=_NOW, entries=4096):
    removed = 0
    for _ in range(256):
        result = ops.prune_terminal_control_operations(
            paths, now=now, retention_days=7, max_entries=entries, max_ms=5000)
        removed += result["removed"]
        if not result["budget_exhausted"]:
            return removed
    raise AssertionError("回执分片未结束")


# 函数用途: 丢掉保留车道的全部内存证明和目录游标，模拟进程重启。
def _cold(paths):
    with ops._CONTROL_RETENTION_SCAN_LOCK:
        ops._CONTROL_RETENTION_PROOFS.pop(paths.root, None)
        scan = ops._CONTROL_RETENTION_SCANS.pop(paths.root, None)
    if scan is not None:
        scan.close()


# 函数用途: 在报告里保留两档原始计数，同一业务动作只允许常数波动。
def _compare(capsys, label, rows):
    with capsys.disabled():
        print(label, rows, flush=True)
    for key in rows[0]:
        assert rows[1][key] <= rows[0][key] + 8, (key, rows)


# 函数用途: 旧版进程换名、当前版本新增、重启、单条到龄和损坏修复均只读取相关回执。
def test_receipt_changes_restart_and_expiry(tmp_path, monkeypatch, capsys):
    rows = []
    read = ops._control_retention_raw
    reads = Counter()

    # 函数用途: 记录实际读过的回执名，独立于目录列名和日历读写。
    def count(root, name):
        reads[name] += 1
        return read(root, name)

    monkeypatch.setattr(ops, "_control_retention_raw", count)
    for size in _SIZES:
        paths = gateway_paths_from_root(tmp_path / str(size))
        (paths.root / "control_operations").mkdir(parents=True)
        for i in range(size):
            _store(paths, _receipt(i))
        oldest = _store(paths, replace(_receipt(size), updated_at=_NOW - 7 * DAY + 4))
        damaged = _store(paths, replace(_receipt(size + 1), updated_at=_NOW - 9 * DAY))
        saved = damaged.read_bytes()
        damaged.write_bytes(b"{")
        _settle_directory(paths)
        assert _pass(paths, entries=61) == 0
        reads.clear()
        changed = _receipt(1)
        target = ops.gateway_control_operation_path(paths, changed.operation_id)
        staged = paths.root / "replacement"
        staged.write_text(json.dumps(replace(changed, updated_at=_NOW - 8 * DAY).to_dict()), encoding="utf-8")
        subprocess.run([sys.executable, "-I", "-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])",
                        staged, target], check=True)
        fresh = replace(_receipt(size + 2), updated_at=_NOW - 9 * DAY)
        ops._write_control_receipt(paths, fresh.operation_id, fresh)
        _settle_directory(paths)
        with _fs_calls() as change:
            assert _pass(paths) == 2
        assert not target.exists() and not ops.gateway_control_operation_path(paths, fresh.operation_id).exists()
        assert damaged.exists() and oldest.exists()
        _cold(paths)
        _settle_directory(paths)
        with _fs_calls() as restart:
            assert _pass(paths, _NOW + 1) == 0
        damaged.write_bytes(saved)
        with _fs_calls() as repair:
            assert _pass(paths, _NOW + 2) == 1
        assert not damaged.exists() and oldest.exists()
        with _fs_calls() as expiry:
            assert _pass(paths, _NOW + 5) == 1
        assert not oldest.exists()
        rows.append(dict(change=sum(change.values()), restart=sum(restart.values()), repair=sum(repair.values()),
                         expiry=sum(expiry.values()), reads=reads.total()))
        _cold(paths)
    _compare(capsys, "receipt", rows)
    assert max(row["reads"] for row in rows) <= 10


# 函数用途: 部分完成时插入新回执再重启，已验证的年轻回执跨分片、重启和原整点审计都不再打开。
def test_resume_changed_directory_without_reopening_young_receipts(tmp_path, monkeypatch, capsys):
    rows = []
    read = ops._control_retention_raw
    reads = Counter()

    # 函数用途: 对照正文读取次数，避免把过期锁内复核计作历史重读。
    def count(root, name):
        reads[name] += 1
        return read(root, name)

    monkeypatch.setattr(ops, "_control_retention_raw", count)
    clock = SimpleNamespace(now=1.0, time=time.time)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(ops, "time", clock)
    for size in _SIZES:
        reads.clear()
        paths = gateway_paths_from_root(tmp_path / str(size))
        (paths.root / "control_operations").mkdir(parents=True)
        for i in range(size):
            _store(paths, _receipt(i))
        part = ops.prune_terminal_control_operations(
            paths, now=_NOW, retention_days=7, max_entries=size // 2, max_ms=5000)
        assert part["budget_exhausted"] and reads.total() == size // 2
        _cold(paths)
        new = _store(paths, replace(_receipt(size), updated_at=_NOW - 8 * DAY))
        _settle_directory(paths)
        assert _pass(paths, entries=53) == 1 and not new.exists()
        del reads[new.name]
        duplicate = reads.total() - size
        _settle_directory(paths)
        assert _pass(paths) == 0
        clock.now += ops._CONTROL_FULL_AUDIT_SECONDS + 1
        with _fs_calls() as audit:
            assert _pass(paths, _NOW + ops._CONTROL_FULL_AUDIT_SECONDS + 1) == 0
        # 模拟最后一片还没写完时进程退出。原有整片仍可用，换代和新到期项仍按原片宽核验。
        _cold(paths)
        with (paths.root / "projection_state" / "control_receipt_calendar.bin").open("ab") as handle:
            handle.write(b"partial")
        late = _store(paths, replace(_receipt(size + 1), updated_at=_NOW - 8 * DAY))
        _settle_directory(paths)
        with _fs_calls() as resumed:
            assert _pass(paths, _NOW + ops._CONTROL_FULL_AUDIT_SECONDS + 2, entries=128) == 1
        assert not late.exists()
        del reads[late.name]
        rows.append(dict(repeated=duplicate, audit=sum(audit.values()), rereads=reads.total() - size,
                         recovered=sum(resumed.values())))
        _cold(paths)
    _compare(capsys, "resume", rows)
    assert all(row["rereads"] == 0 for row in rows)


# 函数用途: 生成数周前仅欠冻结执行器物证的终态回执与旧版登记。
def _waiting(paths, number):
    receipt = _receipt(number)
    root, run = f"request-{number}", f"run-{number}"
    when = _NOW - 21 * DAY
    ids = dict(roots=[root], requests=[], processes=[], turns=[])
    manifest = dict(schema=stops.STOP_MANIFEST_SCHEMA, complete=True, frozen_at=when, stop_started_at=when,
                    thread_ids=["thread"], candidates=ids, acted=ids, stop_requests=[], stop_attempts=[],
                    stop_request_generations={}, late_proof_window_seconds=600,
                    runner_refs=[[root, run, "attempt", "session"]])
    convergence = dict(pending=[dict(kind="runner", id=run, missing=["physical_exit"])], pending_count=1)
    receipt = replace(receipt, state="physical_exit_unconfirmed", updated_at=when, stop_manifest=manifest,
                      result=dict(kind="stop", ok=False, message="未确认", details=dict(convergence=convergence)))
    _store(paths, receipt)
    path = paths.root / "stop_obligations" / f"{receipt.operation_id}.json"
    path.write_text(json.dumps(dict(schema_version=stops._OBLIGATION_SCHEMA,
                                    operation_id=receipt.operation_id, noted_at=when)), encoding="utf-8")
    return receipt


# 函数用途: 按真实车道的页宽取到本拍到期的全部义务，不能靠截断掩盖唤醒风暴。
def _drain(agent, paths):
    for _ in range(256):
        wait = ops.drain_stop_obligations(agent, paths)
        if wait != 0:
            return wait
    raise AssertionError("停止车道没有退避")


# 函数用途: 为原代核验提供受控会话，实际执行既有子代理撤权和终态证据判断。
def _agent(finished, visits, archived=()):
    # 函数用途: 尚无物证时保持执行中，指定的同代会话随后发表退出时刻。
    def load(run):
        visits[run] += 1
        done = run in finished
        session = dict(schema_version="runner_session_pool.v1", run_id=run, attempt_id="attempt",
                       session_id="session", started_at=_NOW - 22 * DAY,
                       status="completed" if done else "running", ended_at=_NOW - DAY if done else 0)
        attrs = {"runner_session": session}
        if run in archived:
            attrs["runner_session_history"] = [session]
            attrs["runner_session"] = dict(session, attempt_id="next", session_id="next", status="running", ended_at=0)
        return SimpleNamespace(id=run, attributes=attrs, status="CANCELLED")

    persistence = SimpleNamespace(workspace=Path("subagents"), checkpoint_runner_exits=lambda refs: False,
                                  _cached_run_ref=lambda run, path: load(run))
    manager = SimpleNamespace(load=load, persistence=persistence)

    # 函数用途: 复用原代会话检查，保留终态、未知两种结果的真实分支。
    def checkpoint(run, attempt, session, *, now):
        return checkpoint_stopped_runner(manager, run, attempt, session, now=now)

    manager.lifecycle = SimpleNamespace(checkpoint_stopped_runner=checkpoint)
    return SimpleNamespace(subagents=manager)


# 函数用途: 在无关清理、重启和新停止到来时，旧义务不再整批撕开退避窗口。
def test_quiet_proofs_do_not_restart_on_cleanup_or_reboot(tmp_path, monkeypatch, capsys):
    clock = SimpleNamespace(now=_NOW, monotonic=time.monotonic)
    clock.time = lambda: clock.now
    monkeypatch.setattr(stops, "time", clock)
    monkeypatch.setattr(ops, "time", clock)
    monkeypatch.setattr(stops, "_INDEXES", {})
    monkeypatch.setattr(stops, "_CLEANUPS", stops.OrderedDict())
    monkeypatch.setattr(control_service, "_request_agent_for_scope", lambda agent, scope: agent)
    rows, cases = [], []
    for size in _SIZES:
        paths = gateway_paths_from_root(tmp_path / str(size))
        for directory in ("control_operations", "stop_obligations"):
            (paths.root / directory).mkdir(parents=True)
        waits = [_waiting(paths, i) for i in range(size)]
        (paths.root / "stop_obligations" / "broken.json").write_bytes(b"{")
        assert stops.due_stop_obligations(paths)[0]
        for receipt in waits:
            stops.mark_stop_obligation_state(paths, receipt.operation_id, _NOW - DAY, manifest=receipt.stop_manifest)
            for step in (0, 0.25, 0.75, 1.75, 3.75, 7.75, 15.75, 31.75):
                stops.defer_stop_obligation(paths, receipt.operation_id, now=_NOW + step, quiet_until=math.inf)
        clock.now = _NOW + 36
        assert stops.due_stop_obligations(paths)[0] == []
        done, visits = set(), Counter()
        agent = _agent(done, visits)
        stops.note_cleanup_started("other")
        stops.run_tracked_cleanup("other", lambda: (True, True))
        with _fs_calls() as cleanup:
            ops.drain_stop_obligations(agent, paths)
            clock.now += 0.5
            _drain(agent, paths)
        before = visits.total()
        stops._INDEXES.clear()
        clock.now += 1
        fresh = _receipt(size)
        _store(paths, fresh)
        assert stops.note_stop_obligation(paths, fresh.operation_id)
        # 两条车道并发启动，保留车道可能先来。此时停止车道还没有内存索引。
        _settle_directory(paths)
        past = time.time() - 60
        os.utime(paths.root / "stop_obligations", (past, past))
        with _fs_calls() as cold:
            first = ops.prune_terminal_control_operations(
                paths, now=clock.now, retention_days=7, max_entries=4096, max_ms=5000)
        _cold(paths)
        with _fs_calls() as restart:
            wait = _drain(agent, gateway_paths_from_root(paths.root))
        assert not (paths.root / "stop_obligations" / f"{fresh.operation_id}.json").exists()
        _settle_directory(paths)
        os.utime(paths.root / "stop_obligations", (past, past))
        with _fs_calls() as retention:
            checked = ops.prune_terminal_control_operations(
                paths, now=clock.now, retention_days=7, max_entries=4096, max_ms=5000)
        rows.append(dict(cleanup=sum(cleanup.values()), proofs=before, restart=sum(restart.values()),
                         rechecks=visits.total() - before, cold=sum(cold.values()), retention=sum(retention.values())))
        assert wait is not None
        cases.append((paths, waits, agent, done, visits, first, checked, stops._INDEXES.pop(stops._root_key(paths))))
        clock.now = _NOW
    _compare(capsys, "quiet", rows)
    assert all(row["proofs"] == row["rechecks"] == 0 for row in rows)
    for paths, waits, agent, done, visits, first, checked, index in cases:
        size = len(waits)
        assert first["examined"] == 1 and first["kept_referenced"] == size and not first["budget_exhausted"]
        assert checked["examined"] == 0 and checked["kept_referenced"] == size and not checked["budget_exhausted"]
        stops._INDEXES[stops._root_key(paths)] = index
        clock.now = _NOW + 37.5
        visits.clear()
        done.add("run-1")
        cleanup_key = stops.stop_authority_close_key("request-1")
        stops.note_cleanup_started(cleanup_key)
        stops.run_tracked_cleanup(cleanup_key, lambda: (True, True))
        targeted = ops.drain_stop_obligations(agent, paths)
        assert targeted == stops._STOP_CHECK_BASE_SECONDS
        clock.now += targeted
        _drain(agent, paths)
        assert visits == {"run-1": 1}
        closed = ops.read_gateway_control_operation(paths, waits[1].operation_id)
        assert closed.state == "physical_exit_unconfirmed"
        assert closed.result["details"]["convergence"]["identity_observation_closed"] is True
        assert not (paths.root / "stop_obligations" / f"{closed.operation_id}.json").exists()
        # 停机跨过到期时刻后应立即核证一次；仍未知的原代继续留在封顶间隔。
        waited = dict(stops._INDEXES[stops._root_key(paths)].records)
        stops._INDEXES.clear()
        clock.now = max(record["next_check_at"] for record in waited.values())
        urgent = _receipt(size + 1)
        _store(paths, urgent)
        assert stops.note_stop_obligation(paths, urgent.operation_id)
        new, page, _ = stops.due_stop_batches(paths)
        assert new == [urgent.operation_id] and len(page) + 1 == stops._STOP_OBLIGATION_PAGE_RECORDS
        ops.drain_stop_obligations(agent, paths, page=new)
        assert not (paths.root / "stop_obligations" / f"{urgent.operation_id}.json").exists()
        ops.drain_stop_obligations(agent, paths, page=page)
        index = stops._INDEXES[stops._root_key(paths)]
        assert all(index.records[op]["next_check_at"] == clock.now + min(stops.DAY_SECONDS, 2 * waited[op]["delay"])
                   for op in page)
        _settle_directory(paths)
        os.utime(paths.root / "stop_obligations", (past, past))
        _pass(paths, clock.now)
        lost = paths.root / "stop_obligations" / f"{waits[0].operation_id}.json"
        lost.unlink()
        _pass(paths, clock.now)
        assert json.loads(lost.read_bytes())["noted_at"] == waits[0].stop_manifest["frozen_at"]
        _cold(paths)
        stops._INDEXES.clear()


# 函数用途: 真实推进未知原代至封顶，外进程换代立即结清，机器重启只认原会话的退出证据。
def test_quiet_external_change_and_machine_boot(tmp_path, monkeypatch, capsys):
    clock = SimpleNamespace(now=_NOW, monotonic=time.monotonic, boot="machine-a")
    clock.time = lambda: clock.now
    monkeypatch.setattr(stops, "time", clock)
    monkeypatch.setattr(ops, "time", clock)
    monkeypatch.setattr(session_lock, "_host_boot_id", lambda: clock.boot)
    monkeypatch.setattr(stops, "_INDEXES", {})
    monkeypatch.setattr(control_service, "_request_agent_for_scope", lambda agent, scope: agent)
    rows = []
    for size in _SIZES:
        clock.now, clock.boot = _NOW, "machine-a"
        paths = gateway_paths_from_root(tmp_path / str(size))
        for folder in ("control_operations", "stop_obligations"):
            (paths.root / folder).mkdir(parents=True)
        for i in range(size):
            _store(paths, _receipt(i))
        first, second = (_waiting(paths, i) for i in (size, size + 1))
        done, visits, archived = set(), Counter(), set()
        agent = _agent(done, visits, archived)
        for expected in (0.25, 0.5, 1, 2, 4, 8, 16, 32):
            assert _drain(agent, paths) == expected
            if expected < 32:
                clock.now += expected
        visits.clear()
        stops._INDEXES.clear()
        target = ops.gateway_control_operation_path(paths, first.operation_id)
        staged = paths.root / "old-version"
        staged.write_text(json.dumps(_receipt(size).to_dict()), encoding="utf-8")
        subprocess.run([sys.executable, "-I", "-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])",
                        staged, target], check=True)
        calendar = paths.root / "projection_state" / "stop_obligation_calendar.log"
        calendar.parent.mkdir(exist_ok=True)
        with calendar.open("ab") as handle:
            handle.write(b"torn")
        with _fs_calls() as replaced:
            assert _drain(agent, paths) == 32
        assert not visits and not (paths.root / "stop_obligations" / target.name).exists()
        # 外进程用原文件名重新登记，旧的退避不能推迟核验，原代依然没有退出证据。
        registration = paths.root / "stop_obligations" / f"{second.operation_id}.json"
        staged.write_bytes(registration.read_bytes())
        subprocess.run([sys.executable, "-I", "-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])",
                        staged, registration], check=True)
        with _fs_calls() as changed:
            assert _drain(agent, paths) == stops._STOP_CHECK_BASE_SECONDS
        assert visits and registration.exists()
        clock.boot = "machine-b"
        stops._INDEXES.clear()
        run = f"run-{size + 1}"
        done.add(run)
        archived.add(run)
        with _fs_calls() as reboot:
            assert _drain(agent, paths) is None
        final = ops.read_gateway_control_operation(paths, second.operation_id)
        assert final.state == "physical_exit_unconfirmed"
        assert final.result["details"]["convergence"]["identity_observation_closed"]
        assert set(visits) == {run}
        # 原代退出证据超过一页，按原有每页上限核完全部后就停止预约。
        many = _waiting(paths, size + 2)
        damaged = paths.root / "stop_obligations" / "overflow.json"
        damaged.write_text(json.dumps(dict(schema_version=stops._OBLIGATION_SCHEMA,
                                           operation_id=damaged.stem, noted_at=10 ** 512)), encoding="utf-8")
        root = many.stop_manifest["acted"]["roots"][0]
        refs = [[root, f"child-{i}", "attempt", "session"] for i in range(2 * stops._STOP_PENDING_DETAIL_RECORDS + 1)]
        many.stop_manifest["runner_refs"] = refs
        many.result["details"]["convergence"]["pending_count"] = len(refs)
        _store(paths, many)
        done.update(ref[1] for ref in refs)
        stops._INDEXES.clear()
        with _fs_calls() as pages:
            for delay in (0.25, 0.5):
                assert _drain(agent, paths) == delay
                clock.now += delay
            assert _drain(agent, paths) is None
        assert all(visits[ref[1]] == 1 for ref in refs)
        assert not damaged.exists()
        rows.append(dict(replaced=sum(replaced.values()), changed=sum(changed.values()),
                         reboot=sum(reboot.values()), pages=sum(pages.values())))
    _compare(capsys, "identity", rows)


# 函数用途: 只等物证的旧停止越看越少，最多一天一次；重启沿用预约，新写入仍在两秒内叫醒。
def test_old_stops_without_a_proof_are_looked_at_ever_more_rarely(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=_NOW, monotonic=time.monotonic)
    clock.time = lambda: clock.now
    monkeypatch.setattr(stops, "time", clock)
    monkeypatch.setattr(stops, "_INDEXES", {})
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in ("control_operations", "stop_obligations"):
        (paths.root / folder).mkdir(parents=True)
    receipt = _waiting(paths, 1)
    looks, end = 0, _NOW + 30 * stops.DAY_SECONDS
    while clock.now < end:
        page, wait = stops.due_stop_obligations(paths)
        if not page:
            clock.now += wait
            continue
        looks += 1
        stops.defer_stop_obligation(paths, receipt.operation_id, quiet_until=math.inf)
        if looks == 25:
            stops.checkpoint_quiet_obligations(paths)
            stops._INDEXES.clear()
    assert looks < 60, "三十天里每 30 秒看一次是 86,400 次"
    record = stops._INDEXES[stops._root_key(paths)].records[receipt.operation_id]
    assert record["next_check_at"] - record["last_check_at"] == stops.DAY_SECONDS

    stops.mark_stop_obligation_state(paths, receipt.operation_id, 0.0, manifest=receipt.stop_manifest)
    root = receipt.stop_manifest["acted"]["roots"][0]
    stops._note_stop_facts_changed(stops._root_key(paths), root)
    page, wait = stops.due_stop_obligations(paths)
    assert page == [receipt.operation_id] or wait <= stops._STOP_CHECK_MAX_SECONDS
