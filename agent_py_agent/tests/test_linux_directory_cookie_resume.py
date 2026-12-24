"""Linux 活动请求索引使用同一目录流，并在写事务提交后才确认页。"""

import json
import subprocess
import sys
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import request_active_index as active
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux 活动目录流")


@pytest.fixture(autouse=True)
def _legacy_disk_spool():
    with kept_files.writable_process_scope(False):
        yield


def _spool(root, count):
    paths = gateway_paths_from_root(root)
    paths.inbox.mkdir(parents=True)
    paths.processing.mkdir()
    expected = {f"request-{index:04}.json" for index in range(count)}
    for name in sorted(expected):
        (paths.inbox / name).write_text(json.dumps({"id": name, "user_id": "cursor-owner"}))
    return paths, expected


def _members(inbox):
    with active.private_projection_connection(active._database(inbox), read_only=True) as db:
        return {name for name, in db.execute("SELECT name FROM active_members")}


def _reconcile(inbox, *, on_restart=None):
    """VirtioFS 可能暂时拒绝目录身份，按公开入口的失败合同有界重试。"""
    for _ in range(8):
        try:
            return active.reconcile_active_slice(inbox, wait=True)
        except active._LinuxScanSourceChanged:
            if on_restart is not None:
                on_restart()
    pytest.fail("目录身份持续不一致")


@pytest.mark.parametrize("count", [0, 220])
def test_linux_active_scan_completes_after_transaction_rollback(tmp_path, monkeypatch, count):
    paths, expected = _spool(tmp_path / "spool", count)
    projection = active.private_projection_connection
    injected = False

    @contextmanager
    def fail_once(*args, **kwargs):
        nonlocal injected
        with projection(*args, **kwargs) as db:
            yield db
            if not kwargs.get("read_only") and not injected:
                coverage = db.execute("SELECT complete FROM active_coverage").fetchone()
                member = db.execute("SELECT 1 FROM active_members LIMIT 1").fetchone()
                if (coverage is not None and coverage[0]) or member is not None:
                    injected = True
                    raise BlockingIOError("fixture: roll back actual adoption transaction")

    monkeypatch.setattr(active, "private_projection_connection", fail_once)
    with pytest.raises(BlockingIOError, match="roll back actual"):
        for _ in range(8):
            try:
                active.reconcile_active_slice(paths.inbox, wait=True)
            except active._LinuxScanSourceChanged:
                continue
            pytest.fail("未触发实际写事务回滚")
        pytest.fail("目录流反复返回不一致的文件身份")
    key = str(active._database(paths.inbox))
    scan = active._LINUX_IDLE_SCANS[key][0]
    assert scan.pages
    assert _members(paths.inbox) == set()
    for _ in range(8):
        if not _reconcile(paths.inbox):
            break
    else:
        pytest.fail("Linux 活动目录流未到达 EOF")
    assert not scan.pages
    assert scan.entries is None
    assert key not in active._LINUX_IDLE_SCANS
    assert _members(paths.inbox) == expected
    state = active._pass_state(active._database(paths.inbox))
    assert state.covered == state.generation and state.done


def test_linux_active_restart_from_committed_prefix(tmp_path):
    paths, expected = _spool(tmp_path / "spool", 220)
    for index in range(2380):
        (paths.inbox / f"sidecar-{index:04}.lock").touch()
    assert _reconcile(paths.inbox)
    assert _members(paths.inbox)
    assert not active._pass_state(active._database(paths.inbox)).covered
    script = """
import sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts import request_active_index as active
from agent_py_agent.agent.user_space import kept_files

inbox = Path(sys.argv[1])
names = []
original = active._unregistered_members

def observe(db, inbox, directory, page, **kwargs):
    if directory == inbox:
        names.extend(page)
    return original(db, inbox, directory, page, **kwargs)

active._unregistered_members = observe
with kept_files.writable_process_scope(False):
    for _ in range(8):
        try:
            if not active.reconcile_active_slice(inbox, wait=True):
                break
        except active._LinuxScanSourceChanged:
            names.clear()
    else:
        raise AssertionError("restarted scan did not reach EOF")
    assert active._pass_state(active._database(inbox)).covered
assert len(names) == len(set(names)) == 2600
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(paths.inbox)], check=True, timeout=60)
    assert _members(paths.inbox) == expected
    for _ in range(8):
        if not _reconcile(paths.inbox):
            break
    else:
        pytest.fail("父进程未确认目录扫描结束")


def test_linux_active_scan_restarts_after_directory_replacement(tmp_path):
    paths, expected = _spool(tmp_path / "spool", 220)
    assert _reconcile(paths.inbox)
    prefix = _members(paths.inbox)
    assert 0 < len(prefix) < len(expected)
    paths.inbox.rename(paths.inbox.with_name("previous-pending"))
    paths.inbox.mkdir()
    replacement = {f"replacement-{index:04}.json" for index in range(220)}
    for name in sorted(replacement):
        (paths.inbox / name).write_text(json.dumps({"id": name, "user_id": "cursor-owner"}))
    for _ in range(8):
        if not _reconcile(paths.inbox):
            break
    else:
        pytest.fail("活动目录替换后未重新建立覆盖")
    assert _members(paths.inbox) == prefix | replacement
    state = active._pass_state(active._database(paths.inbox))
    assert state.covered == state.generation and state.done


def test_linux_active_lane_reopens_before_first_page_on_identity_mismatch(tmp_path, monkeypatch):
    paths, expected = _spool(tmp_path / "spool", 220)
    original = active.open_directory_beneath
    wrong_open = False

    def open_with_mismatch(root, relative_parts, **kwargs):
        nonlocal wrong_open
        if not wrong_open:
            wrong_open = True
            # 返回真实的其他目录描述符，验证首次打开后只能在身份相符时读取。
            return original(root, ("processing",), **kwargs)
        return original(root, relative_parts, **kwargs)

    monkeypatch.setattr(active, "open_directory_beneath", open_with_mismatch)
    active._run_lane(paths.inbox)
    assert wrong_open
    assert _members(paths.inbox) == expected
    state = active._pass_state(active._database(paths.inbox))
    assert state.covered == state.generation and state.done


@pytest.mark.parametrize("count", [2048, 2600])
def test_public_linux_reconcile_reuses_exact_directory_frontier(tmp_path, monkeypatch, count):
    paths, expected = _spool(tmp_path / "spool", 12)
    non_members = {f"sidecar-{index:04}.lock" for index in range(count - len(expected))}
    for name in sorted(non_members):
        (paths.inbox / name).touch()

    observed = []
    unregistered_members = active._unregistered_members

    def observe(db, inbox, directory, names, **kwargs):
        if directory == paths.inbox:
            observed.extend(names)
        return unregistered_members(db, inbox, directory, names, **kwargs)

    monkeypatch.setattr(active, "_unregistered_members", observe)
    assert _reconcile(paths.inbox, on_restart=observed.clear)
    state = active._pass_state(active._database(paths.inbox))
    assert state.covered == ""
    for _ in range(6):
        if not _reconcile(paths.inbox, on_restart=observed.clear):
            break
    else:
        pytest.fail("公开同步入口反复重扫首批目录项，无法到达真实 EOF")
    assert len(observed) == count and set(observed) == expected | non_members
    assert _members(paths.inbox) == expected
    assert state.done and state.covered == state.generation
    assert str(active._database(paths.inbox)) not in active._LINUX_IDLE_SCANS


def test_public_linux_scan_cap_evicts_only_idle_and_timer_closes_idle(tmp_path, monkeypatch):
    import threading

    limit = active._ACTIVE_INDEX_LINUX_SCAN_MAX_COUNT
    monkeypatch.setattr(active, "_ACTIVE_INDEX_PAGE_ENTRIES_COUNT", 1)
    monkeypatch.setattr(active, "_ACTIVE_INDEX_STEP_DIRECTORY_PAGES_COUNT", 1)
    closed = threading.Event()
    idle_scans = []
    original_close = active._LinuxActiveScan.close
    held_paths, _ = _spool(tmp_path / "held", 3)
    assert _reconcile(held_paths.inbox)
    held_key = str(active._database(held_paths.inbox))
    held_scan = active._LINUX_IDLE_SCANS[held_key][0]

    def track_close(scan):
        was_open = scan.entries is not None
        original_close(scan)
        if was_open and scan is held_scan:
            closed.set()

    monkeypatch.setattr(active._LinuxActiveScan, "close", track_close)
    state = active._pass_state(active._database(held_paths.inbox))
    with state.step_lock, active._borrow_linux_active_scan(held_paths.inbox) as borrowed:
        assert borrowed is held_scan
        for index in range(limit):
            paths, _ = _spool(tmp_path / str(index), 3)
            assert _reconcile(paths.inbox)
            key = str(active._database(paths.inbox))
            idle_scans.append(active._LINUX_IDLE_SCANS[key][0])
        assert borrowed.entries is not None
        assert idle_scans[0].entries is None
        assert all(scan.entries is not None for scan in idle_scans[1:])

    # 用真实计时器触发全部空闲租约的到期，避免等生产宽限期。
    with active._LINUX_SCAN_LOCK:
        for key, (scan, _) in active._LINUX_IDLE_SCANS.items():
            active._LINUX_IDLE_SCANS[key] = scan, 0.0
        assert active._LINUX_SCAN_TIMER is not None
        active._LINUX_SCAN_TIMER.cancel()
        active._LINUX_SCAN_TIMER = None
        active._schedule_linux_scan_expiry()
    assert closed.wait(5)
    assert not active._LINUX_IDLE_SCANS
    assert held_scan.entries is None
    assert all(scan.entries is None for scan in idle_scans)


def test_public_linux_foreground_and_lane_share_scan(tmp_path, monkeypatch):
    paths, expected = _spool(tmp_path / "spool", 220)
    assert _reconcile(paths.inbox)
    committed = _members(paths.inbox)
    assert 0 < len(committed) < len(expected)
    key = str(active._database(paths.inbox))
    scan = active._LINUX_IDLE_SCANS[key][0]
    owners = []
    original_page = active._LinuxActiveScan.page

    def page(owner, index):
        owners.append(owner)
        return original_page(owner, index)

    monkeypatch.setattr(active._LinuxActiveScan, "page", page)
    active._run_lane(paths.inbox)
    assert owners and all(owner is scan for owner in owners)
    assert scan.entries is None
    assert _members(paths.inbox) == expected
    assert key not in active._LINUX_IDLE_SCANS


def test_public_linux_lane_aborts_locked_page_and_restarts_without_coverage(tmp_path, monkeypatch):
    paths, expected = _spool(tmp_path / "spool", 220)
    scanned = []
    original_page = active._LinuxActiveScan.page

    def page(scan, index):
        scanned.append(scan)
        return original_page(scan, index)

    with monkeypatch.context() as patches:
        patches.setattr(active._LinuxActiveScan, "page", page)
        patches.setattr(active, "_unregistered_members", lambda *args, **kwargs: None)
        patches.setattr(active, "_ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS", 0.0)
        active._run_lane(paths.inbox)

    assert scanned and all(scan.entries is None for scan in scanned)
    key = str(active._database(paths.inbox))
    assert key not in active._LINUX_IDLE_SCANS
    state = active._pass_state(active._database(paths.inbox))
    assert not state.done and state.covered == ""
    assert _members(paths.inbox) == set()
    for _ in range(8):
        if not _reconcile(paths.inbox):
            break
    else:
        pytest.fail("执行业务重新唤醒后未能完成目录扫描")
    assert _members(paths.inbox) == expected
    assert state.done and state.covered == state.generation


@pytest.mark.parametrize("covered_by", ["inventory", "empty_birth"])
@pytest.mark.parametrize("folder", ["pending", "processing"])
def test_published_linux_coverage_rejects_replaced_source(tmp_path, covered_by, folder):
    paths, _ = _spool(tmp_path / "spool", 0)
    database = active._database(paths.inbox)
    if covered_by == "inventory":
        assert not _reconcile(paths.inbox)
    else:
        path = paths.inbox / "peer.json"
        payload = {"id": "peer", "user_id": "peer-owner"}
        with active.private_projection_connection(database) as db:
            intent = active.register_active_intent(db, path, payload)
        path.write_text(json.dumps(payload))
        with active.private_projection_connection(database) as db:
            active.resolve_active_intent(db, path, intent, payload)

    shards = ("user:cursor-owner",)
    before = active.read_active_shards(paths.inbox, shards, limit=32)
    assert before.gap == "" and before.names == ()
    assert active.read_active_frontiers(paths.inbox, shards) == (before.generation, before.committed)

    directory = paths.inbox.parent / folder
    directory.rename(directory.with_name(f"old-{folder}"))
    directory.mkdir()
    restored = directory / "restored.json"
    restored.write_text(json.dumps({"id": "restored", "user_id": "cursor-owner"}))

    assert active.read_active_shards(paths.inbox, shards, limit=32).gap == "STATUS_ACTIVE_INDEX_REBUILDING"
    assert active.read_active_frontiers(paths.inbox, shards) != (before.generation, before.committed)
    for _ in range(8):
        if not _reconcile(paths.inbox):
            break
    else:
        pytest.fail("旧目录覆盖撤销后没有重新核验恢复目录")
    after = active.read_active_shards(paths.inbox, shards, limit=32)
    assert after.gap == "" and after.names == (restored.name,)
    assert after.generation != before.generation


def test_linux_rebuild_in_other_process_replaces_frontier_authority(tmp_path):
    paths, expected = _spool(tmp_path / "spool", 1)
    assert not _reconcile(paths.inbox)
    shards = ("user:cursor-owner",)
    before = active.read_active_shards(paths.inbox, shards, limit=32)
    assert not before.gap and set(before.names) == expected

    old = paths.inbox.with_name("old-pending")
    paths.inbox.rename(old)
    paths.inbox.mkdir()
    for name in expected:
        (paths.inbox / name).write_bytes((old / name).read_bytes())

    script = """
import sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts import request_active_index as active
from agent_py_agent.agent.user_space import kept_files

inbox = Path(sys.argv[1])
with kept_files.writable_process_scope(False):
    for _ in range(8):
        try:
            if not active.reconcile_active_slice(inbox, wait=True):
                break
        except active._LinuxScanSourceChanged:
            continue
    else:
        raise AssertionError("restarted process failed to certify replacement")
    assert active._pass_state(active._database(inbox)).covered
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(paths.inbox)], check=True, timeout=30)

    # 同名同分片不会推进水位；只有覆盖代次轮换才能拒绝旧的两段读证明。
    frontier = active.read_active_frontiers(paths.inbox, shards)
    assert frontier is not None
    assert frontier[1] == before.committed
    assert frontier[0] != before.generation
    assert active.read_active_shards(paths.inbox, shards, limit=32).gap == "STATUS_ACTIVE_INDEX_REBUILDING"
    assert not _reconcile(paths.inbox)
    current = active.read_active_shards(paths.inbox, shards, limit=32)
    assert not current.gap and set(current.names) == expected
    assert (current.generation, current.committed) == frontier


def test_legacy_linux_coverage_requires_reconciliation_before_binding(tmp_path):
    paths, expected = _spool(tmp_path / "spool", 1)
    assert not _reconcile(paths.inbox)
    database = active._database(paths.inbox)
    shards = ("user:cursor-owner",)
    before = active.read_active_shards(paths.inbox, shards, limit=32)
    assert not before.gap
    with active.private_projection_connection(database) as db:
        db.execute("ALTER TABLE active_coverage DROP COLUMN source_identity")

    assert active.read_active_shards(paths.inbox, shards, limit=32).gap == "STATUS_ACTIVE_INDEX_REBUILDING"
    assert active.read_active_frontiers(paths.inbox, shards) is None
    with active.private_projection_connection(database, read_only=True) as db:
        assert "source_identity" not in {column[1] for column in db.execute("PRAGMA table_info(active_coverage)")}
    assert not _reconcile(paths.inbox)
    current = active.read_active_shards(paths.inbox, shards, limit=32)
    assert not current.gap and set(current.names) == expected
    assert current.generation == before.generation


def test_linux_shard_rechecks_source_at_return_and_proves_missing_directory(tmp_path, monkeypatch):
    paths, _ = _spool(tmp_path / "spool", 0)
    paths.processing.rmdir()
    assert not _reconcile(paths.inbox)
    shards = ("user:cursor-owner",)
    before = active.read_active_shards(paths.inbox, shards, limit=32)
    assert not before.gap

    original = active._matches_source
    checked = 0

    def create_on_first_check(inbox, source):
        nonlocal checked
        result = original(inbox, source)
        checked += 1
        if checked == 1:
            assert result
            paths.processing.mkdir()
            (paths.processing / "arrived.json").write_text(json.dumps({"id": "arrived", "user_id": "cursor-owner"}))
        return result

    monkeypatch.setattr(active, "_matches_source", create_on_first_check)
    during = active.read_active_shards(paths.inbox, shards, limit=32)
    assert checked == 2 and during.gap == "STATUS_ACTIVE_INDEX_REBUILDING"
    assert not during.names
    assert active.read_active_frontiers(paths.inbox, shards) is None
    assert not _reconcile(paths.inbox)
    after = active.read_active_shards(paths.inbox, shards, limit=32)
    assert not after.gap and after.names == ("arrived.json",)
    assert after.generation != before.generation


def test_linux_replaced_source_revalidates_existing_member_owner(tmp_path):
    paths, expected = _spool(tmp_path / "spool", 1)
    assert not _reconcile(paths.inbox)
    name, = expected
    old_shards = ("user:cursor-owner",)
    new_shards = ("user:new-owner",)
    assert active.read_active_shards(paths.inbox, old_shards, limit=32).names == (name,)

    paths.inbox.rename(paths.inbox.with_name("previous-pending"))
    paths.inbox.mkdir()
    (paths.inbox / name).write_text(json.dumps({"id": name, "user_id": "new-owner"}))
    assert active.read_active_shards(paths.inbox, new_shards, limit=32).gap == "STATUS_ACTIVE_INDEX_REBUILDING"
    assert not _reconcile(paths.inbox)
    old = active.read_active_shards(paths.inbox, old_shards, limit=32)
    new = active.read_active_shards(paths.inbox, new_shards, limit=32)
    assert not old.gap and not old.names
    assert not new.gap and new.names == (name,)
