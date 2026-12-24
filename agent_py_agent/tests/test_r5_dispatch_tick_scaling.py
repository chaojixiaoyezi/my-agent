"""R5-D：派发维护段的每拍代价随变化走，不随 home 的累计规模走。

锁定：
- 回执域完整发现之后，一次不经写前登记的目录变化（如封存搬走旧回执）只花一拍、一次读库，与回执总数无关；
- 3000 个终态文件时，终态投影空载拍不开 SQLite；一次经产品写口的终态写入当拍即被领取确认，此后不重扫终态目录；
- 就绪索引、入箱账本与回执域都已结论时，空载拍不开 SQLite（库文件刚写过、已核读缓存不可信时也一样）；
- 写前登记的新回执、外部放入或崩溃留下脏行的待派发请求、到期的延期收尾，都在下一拍被处理；
- 延期收尾遇到整进程争用（预算耗尽、锁或投影读忙）时本步即停，其余条目保持到期、下一步再取。
- 进程确认目录之前仍按精确目录戳比对：未经登记写入的离线回执由首轮发现找回；
- 空载证明的库戳与已核读缓存同一套核验（父链、权限、侧车）并带 WAL 文件头，粗粒度时间戳下也看得出 WAL 重写；
  被轮询的写代次令牌不因其它库的写入被淘汰。
local/main 与飞书 owner 的回执、请求与收尾走同一条路径，各带一例。
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import (
    inbox_fairness,
    input_delivery_service,
    recovery,
    recovery_pending_index,
    request_ready_index,
    request_worker,
    terminal_closeout_due,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import _RecoveryContext
from agent_py_agent.agent.gateway_parts.request_ready_index import (
    pending_ready_change,
    reconcile_ready_slice,
    select_ready_requests,
)
from agent_py_agent.agent.io import verified_read_cache
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield

_OWNERS = ("local/main", "ou_feishu_syn_owner")


def _home(tmp_path: Path, receipts: int):
    """合成网关：receipts 条已消费回执及其已结论的恢复投影行，外加空的就绪索引与入箱账本。"""
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    request_worker.ensure_gateway_folders(paths)
    receipt_dir = paths.root / "input_receipts"
    (receipt_dir / "state").mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = []
    for number in range(receipts):
        request_id = f"rcpt-{number:06d}"
        path = receipt_dir / f"{request_id}.json"
        path.write_text(json.dumps({"schema_version": "gateway_input_receipt.v1", "id": request_id,
                                    "owner_id": _OWNERS[number % 2], "state": "consumed"}), encoding="utf-8")
        rows.append(("receipt", request_id, number + 1, 0, recovery_pending_index.projection_file_stamp(path)))
    info = receipt_dir.lstat()
    identity = f"{info.st_dev}:{info.st_ino}"
    stamp = f"{identity}:{info.st_mtime_ns}:{info.st_ctime_ns}"
    with recovery_pending_index.RecoveryPendingIndex(paths.root).connect() as db:
        db.executemany("INSERT OR REPLACE INTO entries(kind, request_id, version, pending, stamp) VALUES (?,?,?,?,?)",
                       rows)
        db.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", [
            ("sequence", str(receipts + 1)), ("progress_receipt", "1"), ("quarantined_receipt", "0"),
            ("identity_receipt", identity), ("directory_receipt", stamp), ("pass_receipt", stamp),
            ("cookie_receipt", ""), ("scan_after_receipt", str(time.time() + 3600.0))])
    (receipt_dir / "state" / "reconcile_cursor.json").write_text(json.dumps(
        {"schema_version": "gateway_input_reconcile_cursor.v1", "last_name": "", "updated_at": time.time()}),
        encoding="utf-8")
    with inbox_fairness._connect(paths, create=True) as conn:
        assert conn is not None
    return paths, receipt_dir, SimpleNamespace(config=AgentConfig())


def _input_tick(paths, agent) -> dict:
    inbox_fairness.reconcile_gateway_inbox(paths, limit=16, slice_ms=2000)
    return input_delivery_service.reconcile_gateway_input_receipts(
        paths, agent, limit=16, deadline=time.monotonic() + 2.0)


def _settle_all(paths, agent) -> None:
    for _ in range(8):
        settled = _input_tick(paths, agent).get("receipt_domain_settled") is True
        if settled and not reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 2.0):
            return
    pytest.fail("合成网关没有在 8 拍内追平")


@pytest.fixture(autouse=True)
def _full_ledger_budget(monkeypatch):
    # 账本维护探测默认只给 0.12 s 开库预算；负载很高的主机上预算耗尽会被当作推迟（返回 None），与空载证明无从区分。
    monkeypatch.setattr(inbox_fairness, "_ledger_return_wait", lambda _paths: 5.0)


@pytest.fixture
def connects(monkeypatch):
    opened = []
    real = sqlite3.connect

    def counting(*args, **kwargs):
        opened.append(str(args[0]) if args else "")
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    verified_read_cache.clear_verified_read_cache()
    # 空载证明在 2 秒粗粒度窗口内立起时，戳离开窗口要再读一次库；负载高时几拍就跨过 2 秒，这里按已离开窗口计。
    monkeypatch.setattr(recovery_pending_index, "cache_entry_trustworthy", lambda _ns: True, raising=False)
    return opened


def _ticks_to_settle_after_one_change(tmp_path, receipts, connects) -> tuple[int, int]:
    paths, receipt_dir, agent = _home(tmp_path, receipts)
    _settle_all(paths, agent)
    # 一次不经写前登记的目录变化：封存搬走一条早已结论的旧回执。
    (receipt_dir / "rcpt-000001.json").unlink()
    connects.clear()
    for tick in range(1, 41):
        if _input_tick(paths, agent).get("receipt_domain_settled") is True:
            return tick, len(connects)
    return 41, len(connects)


def test_one_receipt_directory_change_costs_the_same_on_small_and_large_homes(tmp_path, connects):
    small = _ticks_to_settle_after_one_change(tmp_path / "small", 64, connects)
    large = _ticks_to_settle_after_one_change(tmp_path / "large", 1536, connects)
    # d4d923dc3：每次目录变化都从头重扫全部回执（每拍约 7 条、每拍约 3 次开库），1536 条要两百多拍。
    assert small[0] <= 2 and large[0] <= 2, f"拍数随回执总数增长：small={small} large={large}"
    assert large[1] <= small[1] + 2 <= 8, f"开库次数随回执总数增长：small={small} large={large}"


def test_idle_ticks_open_no_database_while_nothing_changes(tmp_path, connects):
    paths, _receipt_dir, agent = _home(tmp_path, 256)
    _settle_all(paths, agent)
    # 追平时最后一片还写了审计检查点：写后第一拍读一次库重建证明，此后不再开库。
    _input_tick(paths, agent)
    reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 2.0)
    connects.clear()
    for _ in range(5):
        assert _input_tick(paths, agent).get("receipt_domain_settled") is True
        settled = []
        assert reconcile_ready_slice(paths.inbox, on_settled=settled.append,
                                     deadline=time.monotonic() + 2.0) is False and settled
    assert connects == [], f"空载拍仍在开库：{connects}"

    # 本进程写账本（新预约）后，下一拍必须重新读账本并报告它的到期等待。
    with inbox_fairness._connect(paths, create=True) as conn:
        conn.execute("INSERT INTO inbox_reservations(request_id, ticket, owner, size, source, pid, process_start, "
                     "probe_at) VALUES (?,?,?,?,?,?,?,?)",
                     ("req-feishu-1", "t1", _OWNERS[1], 64, "http", 1, "", time.time() + 120.0))
    wait = inbox_fairness.reconcile_gateway_inbox(paths, limit=16, slice_ms=2000)
    assert wait is not None and 0.0 < wait <= 125.0


@pytest.mark.parametrize("owner", _OWNERS)
def test_registered_receipt_is_reconciled_on_the_next_tick(tmp_path, connects, owner):
    paths, _receipt_dir, agent = _home(tmp_path, 128)
    _settle_all(paths, agent)
    request_id = "rcpt-new-" + owner.replace("/", "-")
    write_json_file_atomic(input_delivery_service.gateway_input_receipt_path(paths, request_id),
                           {"schema_version": "gateway_input_receipt.v1", "id": request_id,
                            "owner_id": owner, "state": "consumed"})
    index = recovery_pending_index.RecoveryPendingIndex(paths.root)
    with index._read_connection() as db:
        query = "SELECT pending FROM entries WHERE kind='receipt' AND request_id=?"
        assert db.execute(query, (request_id,)).fetchone() == (1,), "写前登记即成待核行"
    assert _input_tick(paths, agent).get("receipt_domain_settled") is not True, "下一拍不能沿用旧空载证明"
    with index._read_connection() as db:
        assert db.execute(query, (request_id,)).fetchone() == (0,), "下一拍即结清"
    assert _input_tick(paths, agent).get("receipt_domain_settled") is True


def test_new_and_dirty_pending_requests_are_published_on_the_next_slice(tmp_path, connects):
    paths, _receipt_dir, agent = _home(tmp_path, 16)
    _settle_all(paths, agent)
    payload = {"id": "ext-feishu", "kind": "ask", "status": "pending", "user_id": _OWNERS[1],
               "created_at": 1.0, "not_before_at": 0.0}
    (paths.inbox / "ext-feishu.json").write_text(json.dumps(payload), encoding="utf-8")
    seen = []
    reconcile_ready_slice(paths.inbox, on_settled=seen.append, deadline=time.monotonic() + 2.0)
    assert not seen, "外部放入改了目录戳：本片有活"
    names = [path.name for path, _payload in select_ready_requests(paths.inbox, now=time.time()).candidates]
    assert "ext-feishu.json" in names

    while reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 2.0):
        pass
    torn = {"id": "torn-main", "kind": "ask", "status": "pending", "user_id": _OWNERS[0],
            "created_at": 2.0, "not_before_at": 0.0}
    with pytest.raises(RuntimeError):
        with pending_ready_change(paths.inbox / "torn-main.json", torn):
            (paths.inbox / "torn-main.json").write_text(json.dumps(torn), encoding="utf-8")
            raise RuntimeError("crash between write and confirm")
    seen.clear()
    reconcile_ready_slice(paths.inbox, on_settled=seen.append, deadline=time.monotonic() + 2.0)
    assert not seen, "本进程留下的脏行：本片有活"
    while reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 2.0):
        pass
    names = [path.name for path, _payload in select_ready_requests(paths.inbox, now=time.time()).candidates]
    assert "torn-main.json" in names


def _due(paths, owner: str, request_id: str) -> Path:
    """一条无终态也无意图的 processing 记录，经产品登记入口记成到期的延期收尾。"""
    attempt_id = "att-" + request_id
    payload = {"schema_version": "gateway_request.v1", "id": request_id, "kind": "ask", "status": "processing",
               "execution_attempt_id": attempt_id, "lease_epoch": 1, "owner_id": owner,
               "created_at": time.time() - 20.0}
    (paths.processing / f"{request_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    assert terminal_closeout_due.note_deferred_terminal_closeout(paths, payload) == "noted"
    return terminal_closeout_due._directory(paths) / terminal_closeout_due._record_name(owner, request_id, attempt_id)


def test_due_closeouts_drain_at_once_and_stop_on_process_wide_contention(tmp_path, monkeypatch):
    paths, _receipt_dir, agent = _home(tmp_path, 0)
    context = _RecoveryContext(time.time(), 1, 60, False, agent, None)
    moot = _due(paths, _OWNERS[0], "co-moot-main")
    assert recovery.recover_deferred_terminal_closeouts(paths, context) is None
    assert not moot.exists(), "无终态也无意图的到期收尾当拍结清"

    records = {"co-busy-feishu": _due(paths, _OWNERS[1], "co-busy-feishu"),
               "co-next-main": _due(paths, _OWNERS[0], "co-next-main")}
    attempts = []

    def contended(_paths, entry, _context):
        attempts.append(entry.request_id)
        if entry.request_id == attempts[0]:
            raise BlockingIOError("local IO resource budget expired")
        return True

    monkeypatch.setattr(recovery, "_recover_deferred_terminal_closeout", contended)
    wait = recovery.recover_deferred_terminal_closeouts(paths, context)
    assert len(attempts) == 1, "整进程争用：本步只等完一条失败的收尾预算"
    assert wait == 0.0, "其余条目保持到期，车道立即续取"
    recovery.recover_deferred_terminal_closeouts(paths, context)
    busy, other = attempts[0], attempts[1]
    assert other != busy, "下一步接着处理其余到期条目"
    assert records[busy].exists() and not records[other].exists(), "失败条目按退避保留，成功条目结清"


def _terminal_home(tmp_path: Path, count: int):
    """合成网关：count 个已结论的终态文件及其恢复投影行、发现元数据与终态投影游标。"""
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    request_worker.ensure_gateway_folders(paths)
    rows = []
    for number in range(count):
        request_id = f"term-{number:06d}"
        path = paths.terminal / f"{request_id}.json"
        path.write_text(json.dumps({"id": request_id, "owner_id": _OWNERS[number % 2]}), encoding="utf-8")
        rows.append(("terminal", request_id, number + 1, 0, recovery_pending_index.projection_file_stamp(path)))
    info = paths.terminal.lstat()
    identity = f"{info.st_dev}:{info.st_ino}"
    stamp = f"{identity}:{info.st_mtime_ns}:{info.st_ctime_ns}"
    with recovery_pending_index.RecoveryPendingIndex(paths.root).connect() as db:
        db.executemany("INSERT OR REPLACE INTO entries(kind, request_id, version, pending, stamp) VALUES (?,?,?,?,?)",
                       rows)
        db.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", [
            ("sequence", str(count + 1)), ("progress_terminal", "1"), ("quarantined_terminal", "0"),
            ("identity_terminal", identity), ("directory_terminal", stamp), ("pass_terminal", stamp),
            ("cookie_terminal", ""), ("scan_after_terminal", str(time.time() + 3600.0))])
    recovery._write_terminal_projection_cursor(
        paths.root / "projection_state" / "terminal_cursor.json",
        recovery._TerminalProjectionCursor(last_name="", directory_stamp=recovery._terminal_directory_stamp(
            paths.terminal), full_scan_at=time.time(), caught_up=True))
    return paths


def _terminal_tick(paths) -> dict:
    page: dict = {}
    recovery.repair_gateway_terminal_projections(paths, agent=None, limit=16, page_report=page, slice_ms=2000)
    return page


def _settle_terminal(paths) -> list[dict]:
    # 游标检查点只有 10 ms 预算（_TERMINAL_RECOVERY_FINAL_IO_SECONDS），忙时推迟到下一拍并报 scan_pending，不是重扫。
    pages = []
    for _ in range(10):
        pages.append(_terminal_tick(paths))
        if pages[-1].get("scan_pending") is False:
            return pages
    pytest.fail(f"终态投影没有在 10 拍内空载：{pages}")


def test_terminal_write_is_picked_up_in_one_tick_and_idle_ticks_open_nothing(tmp_path, connects, monkeypatch):
    # 只替代派生投影的核对结果（合成终态没有标记与展示投影）；领取、确认、发现与游标仍走产品路径。
    monkeypatch.setattr(recovery, "_terminal_projection_marker_matches", lambda _paths, _canonical: True)
    monkeypatch.setattr(recovery, "_terminal_projection_settled", lambda _paths, _canonical: True)
    paths = _terminal_home(tmp_path, 3000)
    _settle_terminal(paths)
    # 首拍是每 60 s 一次的已知键审计（轮转位置要写库）；下一拍读一次库立起空载证明，之后的空载拍不再开库。
    _terminal_tick(paths)
    connects.clear()
    for _ in range(5):
        page = _terminal_tick(paths)
        assert page.get("scan_pending") is False and page.get("selected") == 0, page
    assert connects == [], f"终态空载拍仍在开库：{connects}"

    request_id = "term-new-feishu"
    write_json_file_atomic(paths.terminal / f"{request_id}.json", {"id": request_id, "owner_id": _OWNERS[1]})
    index = recovery_pending_index.RecoveryPendingIndex(paths.root)
    query = "SELECT pending FROM entries WHERE kind='terminal' AND request_id=?"
    with index._read_connection() as db:
        assert db.execute(query, (request_id,)).fetchone() == (1,), "写前登记即成待核行"
    page = _terminal_tick(paths)
    assert page.get("selected") == 1, page
    with index._read_connection() as db:
        assert db.execute(query, (request_id,)).fetchone() == (0,), "下一拍即领取并确认"
    # d4d923dc3：终态目录一变就从头分页重扫 3000 个终态（discovery_advanced），几百拍都不空载。
    connects.clear()
    pages = _settle_terminal(paths)
    assert not any(page.get("discovery_advanced") or page.get("selected") for page in pages), pages
    assert len(connects) <= 1, f"写后至多读一次库重建证明，不重扫终态目录：{connects}"


@pytest.mark.parametrize("owner", _OWNERS)
def test_receipt_written_while_no_gateway_ran_is_found_by_the_first_pass(tmp_path, connects, owner):
    # 回滚到旧版本、离线恢复或解包时写入的回执不经写前登记、目录身份不变；本进程确认目录之前仍按精确目录戳比对，
    #   首轮发现找回它，不能先报已结论再等整点全量扫描。
    paths, receipt_dir, agent = _home(tmp_path, 64)
    request_id = "rcpt-offline-001"
    (receipt_dir / f"{request_id}.json").write_text(json.dumps(
        {"schema_version": "gateway_input_receipt.v1", "id": request_id, "owner_id": owner, "state": "consumed"}),
        encoding="utf-8")
    index = recovery_pending_index.RecoveryPendingIndex(paths.root)
    query = "SELECT 1 FROM entries WHERE kind='receipt' AND request_id=?"
    for _ in range(12):
        summary = _input_tick(paths, agent)
        with index._read_connection() as db:
            if db.execute(query, (request_id,)).fetchone() is not None:
                return
        assert summary.get("receipt_domain_settled") is not True, "离线回执尚未发现就报了已结论"
    pytest.fail("离线写入的回执没有在 12 拍内被首轮发现找回")


def test_idle_proof_is_not_reused_after_projection_directory_permission_drift(tmp_path, connects):
    paths, _receipt_dir, agent = _home(tmp_path, 64)
    _settle_all(paths, agent)
    _input_tick(paths, agent)
    connects.clear()
    assert _input_tick(paths, agent).get("receipt_domain_settled") is True
    assert not [db for db in connects if "recovery_pending" in db], connects
    state = paths.root / "projection_state"
    mode = stat.S_IMODE(state.stat().st_mode)
    state.chmod(0o777)
    try:
        summary = _input_tick(paths, agent)
    finally:
        state.chmod(mode)
    # 进程内证明不能越过原读口的父链与权限核验：这一拍回到原读库路径，按原规则失败关闭。
    assert summary.get("receipt_domain_settled") is not True and summary.get("errors"), summary


def test_wal_restart_at_unchanged_size_changes_the_stamp_on_coarse_timestamps(tmp_path, monkeypatch):
    paths, _receipt_dir, _agent = _home(tmp_path, 64)
    db_path = recovery_pending_index.RecoveryPendingIndex(paths.root).path
    wal = Path(f"{db_path}-wal")
    external = sqlite3.connect(db_path)  # 另一进程的写者：不换本进程的写代次令牌。
    try:
        for number in range(8):
            external.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"r5-grow-{number}", "x" * 512))
            external.commit()
        assert external.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0] == 0
        size = wal.stat().st_size
        real_stat, real_lstat = os.stat, os.lstat

        class _Coarse:
            # 模拟时间戳粒度很粗的文件系统：同一时间片内的提交不改 mtime/ctime。
            def __init__(self, info):
                self._info = info

            def __getattr__(self, name):
                return 0 if name in {"st_mtime_ns", "st_ctime_ns"} else getattr(self._info, name)

        monkeypatch.setattr(os, "stat", lambda *a, **kw: _Coarse(real_stat(*a, **kw)))
        monkeypatch.setattr(os, "lstat", lambda *a, **kw: _Coarse(real_lstat(*a, **kw)))
        before = recovery_pending_index.database_files_stamp(db_path)
        external.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('r5-external', '1')")
        external.commit()
        assert wal.stat().st_size == size, "WAL 从头重写，大小不变"
        assert before is not None and recovery_pending_index.database_files_stamp(db_path) != before
    finally:
        external.close()


def test_polled_write_token_survives_churn_of_other_keys():
    hot = ("r5-hot-db", 1, "receipt")
    token = recovery_pending_index.projection_write_token(hot)
    for number in range(4 * recovery_pending_index._WRITE_TOKEN_MAX_ENTRIES):
        recovery_pending_index.note_projection_write(("r5-churn-db", number))
        if number % 64 == 0:
            assert recovery_pending_index.projection_write_token(hot) is token, f"第 {number} 次写后热令牌被淘汰"
    assert recovery_pending_index.projection_write_token(hot) is token


def test_proof_taken_inside_the_coarse_window_is_rechecked_once_the_stamp_ages(tmp_path, monkeypatch):
    paths, _receipt_dir, _agent = _home(tmp_path, 64)
    db_path = recovery_pending_index.RecoveryPendingIndex(paths.root).path
    monkeypatch.setattr(recovery_pending_index, "cache_entry_trustworthy", lambda _ns: False, raising=False)
    young = recovery_pending_index.database_files_stamp(db_path)
    monkeypatch.setattr(recovery_pending_index, "cache_entry_trustworthy", lambda _ns: True)
    aged = recovery_pending_index.database_files_stamp(db_path)
    # 同一粗时间片里的提交可能不改戳：窗口内立起的证明只沿用到戳离开窗口，届时戳变、必须重读一次库。
    assert young is not None and aged is not None and young != aged
