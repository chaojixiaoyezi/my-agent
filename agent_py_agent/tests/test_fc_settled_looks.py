"""没变过的不再打开、一步里只看一眼：变了马上看见；刚写完的不算没变；坏的、换成链接的照样拒绝。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import json_io, settled_files, step_looks
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.conversation import store_wakes
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.scheduler.monitor_attention import request_attention_flush
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space import (
    kept_files,
    owner_maintenance,
    owner_policy,
    temporary_grants,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.kept_file_families import resolve_kept_path
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner, resolve_owner_home

KEPT_VIEW = False


@pytest.fixture()
def later(monkeypatch):
    """让刚写的文件看起来已经放了一会儿：只拨“看的时刻”，不动文件自己的时间。"""
    ahead = [5_000_000_000]
    clock = SimpleNamespace(time_ns=time.time_ns)
    monkeypatch.setattr(settled_files, "time", clock)
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda ns: time.time_ns() + ahead[0] - ns >= 2_000_000_000)
    return ahead


def _a_tick_later():
    """文件系统的时间一格是几毫秒：同一格里改两次，时间看不出来（产品靠“放稳 2 秒”躲开，这里拨了钟，就真的等一格）。"""
    time.sleep(0.02)


class _Reads(list):
    def __call__(self, name):
        self.append(name)
        return Path(name).read_bytes()


def test_an_unchanged_file_is_not_opened_again_and_every_change_is_seen(tmp_path, later):
    path, reads = tmp_path / "a.json", _Reads()
    path.write_bytes(b"one")
    assert settled_files.settled_bytes(path, reads) == settled_files.settled_bytes(path, reads) == b"one"
    assert len(reads) == 1
    _a_tick_later()
    path.write_bytes(b"two")  # 原地改写，大小没变
    assert settled_files.settled_bytes(path, reads) == b"two" and len(reads) == 2
    (tmp_path / "new").write_bytes(b"six")
    os.replace(tmp_path / "new", path)  # 换了一个文件
    assert settled_files.settled_bytes(path, reads) == b"six" and len(reads) == 3
    _a_tick_later()
    path.chmod(0o600)  # 内容没变，权限变了：由读的人重新判断
    assert settled_files.settled_bytes(path, reads) == b"six" and len(reads) == 4
    path.unlink()
    with pytest.raises(FileNotFoundError):
        settled_files.settled_bytes(path, reads)


def test_a_file_written_a_moment_ago_is_read_every_time(tmp_path):
    path, reads = tmp_path / "a.json", _Reads()
    path.write_bytes(b"one")
    for _ in range(3):
        assert settled_files.settled_bytes(path, reads) == b"one"
    assert len(reads) == 3


def test_a_slow_read_does_not_make_a_fresh_file_look_settled(tmp_path, monkeypatch):
    path, now = tmp_path / "a.json", [time.time_ns()]
    monkeypatch.setattr(settled_files, "time", SimpleNamespace(time_ns=lambda: now[0]))
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda ns: now[0] - ns >= 2_000_000_000)
    path.write_bytes(b"one")
    now[0] = path.stat().st_mtime_ns + 1_000_000

    def slow(name):
        now[0] += 60_000_000_000
        return Path(name).read_bytes()

    reads = _Reads()
    assert settled_files.settled_bytes(path, slow) == b"one"
    assert settled_files.settled_bytes(path, reads) == b"one" and len(reads) == 1


def test_a_link_is_never_remembered(tmp_path, later):
    target, link, reads = tmp_path / "real", tmp_path / "link", _Reads()
    target.write_bytes(b"one")
    link.symlink_to(target)
    assert settled_files.settled_bytes(link, reads) == settled_files.settled_bytes(link, reads) == b"one"
    assert len(reads) == 2


def test_a_folder_is_listed_again_only_after_it_changed(tmp_path, later, monkeypatch):
    listed, folder = [], tmp_path / "grants"
    scandir = os.scandir
    monkeypatch.setattr(settled_files.os, "scandir", lambda name: listed.append(name) or scandir(name))
    assert settled_files.settled_names(folder) == ()
    folder.mkdir()
    (folder / "b").touch()
    (folder / "a").touch()
    assert settled_files.settled_names(folder) == settled_files.settled_names(folder) == ("a", "b")
    assert len(listed) == 1
    _a_tick_later()
    (folder / "c").touch()
    assert settled_files.settled_names(folder) == ("a", "b", "c") and len(listed) == 2


# 只想知道"多不多"的人不把大文件夹整个列出来，没列全的也不能当成全部记下来。
def test_a_limited_listing_is_not_taken_for_the_whole(tmp_path, later):
    for number in range(5):
        (tmp_path / f"{number}").touch()
    assert len(settled_files.settled_names(tmp_path, limit=2)) == 3
    assert settled_files.settled_names(tmp_path) == ("0", "1", "2", "3", "4")
    assert settled_files.settled_names(tmp_path, limit=5) == ("0", "1", "2", "3", "4")


def _home(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    return home_paths_with_owner(home, resolve_owner_home(home.root))


def test_none_of_the_files_read_this_way_is_kept_as_a_row(tmp_path):
    home = _home(tmp_path)
    settings = [home.owner_retention_json, home.owner_memory_policy_json, home.owner_skill_policy_json,
                home.owner_tool_policy_json, home.owner_permissions_json, home.owner_temporary_grants_dir / "a.json"]
    assert [path for path in settings if resolve_kept_path(path) is not None] == []


def test_a_grant_added_changed_or_removed_counts_at_once(tmp_path, later):
    folder = tmp_path / "grants"
    assert temporary_grants.grants_report_for_dir(folder).grants == []
    folder.mkdir()
    path = folder / "grant_a.json"
    row = {"grant_id": "grant_a", "status": "active", "target_owner": "local/a", "grantee_owner": "local/b"}
    path.write_text(json.dumps(row), encoding="utf-8")
    for _ in range(2):
        assert [grant.status for grant in temporary_grants.grants_report_for_dir(folder).grants] == ["active"]
    _a_tick_later()
    path.write_text(json.dumps({**row, "status": "revokd"}), encoding="utf-8")
    assert [grant.status for grant in temporary_grants.grants_report_for_dir(folder).grants] == ["revokd"]
    _a_tick_later()
    path.write_text("{", encoding="utf-8")
    broken = temporary_grants.grants_report_for_dir(folder)
    assert broken.grants == [] and len(broken.load_errors) == 1
    path.unlink()
    assert temporary_grants.grants_report_for_dir(folder).grants == []


@pytest.mark.skipif(os.name == "nt", reason="符号链接")
def test_a_permission_file_behind_a_swapped_folder_is_refused_not_missing(tmp_path, later):
    home, other = tmp_path / "owner", tmp_path / "elsewhere"
    (home / "config").mkdir(parents=True)
    path = home / "config" / "permissions.json"
    path.write_bytes(b'{"n": 1}')
    for _ in range(2):
        assert owner_policy._read_owner_policy_bytes(path, root=home) == b'{"n": 1}'
    other.mkdir()
    (home / "config").rename(tmp_path / "moved")
    (home / "config").symlink_to(other)
    with pytest.raises(NoFollowPathError):
        owner_policy._read_owner_policy_bytes(path, root=home)  # 链接后面没有这个文件，也不能当成“没有规定”
    (other / "permissions.json").write_bytes(b'{"n": 2}')
    with pytest.raises(NoFollowPathError):
        owner_policy._read_owner_policy_bytes(path, root=home)


def _person(tmp_path, name="ou_settled"):
    home = tmp_path / "owners" / "providers" / "feishu" / "users" / name
    home.mkdir(parents=True)
    return home


def _count(monkeypatch, module, name):
    seen, original = [], getattr(module, name)

    def counted(*args, **kwargs):
        seen.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return seen


def test_a_step_looks_at_the_log_once_and_its_own_commit_makes_it_look_again(tmp_path, monkeypatch):
    home = _person(tmp_path)
    path, row = kept_files.db_path_for_root(home, "user"), home / "conversations" / "wake_queue" / "urgent" / "a.json"
    kept_files.write(row, b"{}")
    looks = _count(monkeypatch, store_wakes, "_look_at_runtime_log")
    with sqlite_wakeup(True):
        first = store_wakes._kept_db_family_stamp(path)
        assert store_wakes._kept_db_family_stamp(path) == first and len(looks) == 1
        kept_files.write(row, b'{"n": 1}')
        assert store_wakes._kept_db_family_stamp(path) != first and len(looks) == 2
    store_wakes._kept_db_family_stamp(path)
    assert len(looks) == 3


def test_a_long_step_does_not_trust_what_was_fresh_when_it_looked(monkeypatch):
    now = [1_000_000_000_000]
    monkeypatch.setattr(step_looks, "time", SimpleNamespace(time_ns=lambda: now[0]))
    monkeypatch.setattr(store_wakes, "cache_entry_trustworthy", lambda ns: now[0] - ns >= 2_000_000_000)
    fresh = ((1, 2, 3, now[0], now[0]),)
    settled = ((1, 2, 3, now[0] - 3_000_000_000, 0),)
    with step_looks.one_step():
        now[0] += 60_000_000_000  # 这一步走了一分钟
        assert store_wakes._kept_stamp_trustworthy(settled)
        assert not store_wakes._kept_stamp_trustworthy(fresh)
        step_looks.forget_all()  # 等完模型，重新看
        assert store_wakes._kept_stamp_trustworthy(fresh)
    assert store_wakes._kept_stamp_trustworthy(fresh)


def test_folder_and_file_entries_are_asked_once_and_own_writes_are_seen(tmp_path):
    path = tmp_path / "folder" / "a.json"
    with sqlite_wakeup(True):
        assert step_looks.entry(path) is None and step_looks.entry(path.parent) is None
        json_io.write_private_json_file_atomic_unlocked(path, {"n": 1})
        assert step_looks.entry(path) is not None and step_looks.entry(path.parent) is not None
        before = step_looks.entry(path)
        json_io.write_private_json_file_atomic_unlocked(path, {"n": 2})
        assert step_looks.entry(path) != before


def test_the_schema_number_is_read_without_scanning_the_catalogue(tmp_path):
    asked = []
    conn = sqlite3.connect(":memory:")
    conn.set_trace_callback(asked.append)
    assert schema.read_runtime_schema_generation(conn) == (False, 0, None)
    conn.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)")
    assert schema.read_runtime_schema_generation(conn) == (True, 0, None)
    conn.execute("INSERT INTO metadata VALUES('schema_generation', '1')")
    asked.clear()
    present, number, _raw = schema.read_runtime_schema_generation(conn)
    assert (present, number) == (True, 1) and not [text for text in asked if "sqlite_master" in text]
    assert schema.read_runtime_schema_generation(conn, metadata_present=False) == (False, 0, None)
    conn.execute("DROP TABLE metadata")
    with pytest.raises(sqlite3.OperationalError):
        schema.read_runtime_schema_generation(conn, metadata_present=True)  # 调用方说有，读不到就是坏了
    conn.execute("CREATE TABLE metadata(other TEXT)")
    with pytest.raises(sqlite3.OperationalError):
        schema.read_runtime_schema_generation(conn)  # 表在、列不对，也是坏了
    conn.close()


def _wakes(home):
    store = ConversationStore(home / "conversations")
    store.threads.write(ConversationThread(thread_id="t", canonical_user_id="u"))
    return store.wakes


_SIGNAL = {"thread_id": "t", "root_task_id": "r", "reason": "agent_event", "summary": "s", "dedupe_key": "one"}


def _schedule(home):
    root = home / "conversations"
    with sqlite_wakeup(True):
        return discovery.owner_wake_schedule(home, discovery._pending_owner_id(home), root)


def test_an_unchanged_database_is_not_asked_again_for_the_plan(tmp_path, monkeypatch):
    home = _person(tmp_path)
    wakes = _wakes(home)
    wakes.raise_signal(_SIGNAL)
    monkeypatch.setattr(store_wakes, "cache_entry_trustworthy", lambda _ns: True)
    assert _schedule(home)[:2] == (True, True)
    asked = _count(monkeypatch, kept_files, "probe_dir_generation")
    assert _schedule(home)[:2] == (True, True) and asked == []
    for folder in ("normal", "urgent"):
        queue = home / "conversations" / "wake_queue" / folder
        for name in kept_files.listing(queue, "*.json"):
            kept_files.remove(queue / name)
    assert _schedule(home)[:2] == (True, False) and asked
    asked.clear()
    assert _schedule(home)[:2] == (True, False) and asked == []
    wakes.raise_signal({**_SIGNAL, "dedupe_key": "two"})
    assert _schedule(home)[:2] == (True, True) and asked


def test_a_fresh_log_is_never_the_reason_to_skip_a_look(tmp_path, monkeypatch):
    home = _person(tmp_path)
    _wakes(home).raise_signal(_SIGNAL)
    monkeypatch.setattr(store_wakes, "cache_entry_trustworthy", lambda _ns: False)
    asked = _count(monkeypatch, kept_files, "probe_dir_generation")
    for _ in range(3):
        asked.clear()
        assert _schedule(home)[:2] == (True, True) and asked


def test_a_folder_not_taken_over_yet_is_looked_at_every_time(tmp_path, monkeypatch):
    """库没动过、文件还在磁盘上：别的进程往旧文件夹里放一张字条，下一拍就要看见。"""
    home = _person(tmp_path)
    folder = home / "conversations" / "wake_queue" / "urgent"
    folder.mkdir(parents=True)
    monkeypatch.setattr(kept_files, "_WRITABLE_PROCESS", False)
    monkeypatch.setattr(store_wakes, "cache_entry_trustworthy", lambda _ns: True)
    assert _schedule(home)[:2] == (True, False)
    assert _schedule(home)[:2] == (True, False)
    wake = {"wake_signal_id": "wake_1", "thread_id": "t", "root_task_id": "r", "reason": "agent_event", "urgency": "urgent",
            "summary": "s", "status": "pending", "created_at": time.time()}
    (folder / "wake_1.json").write_text(json.dumps(wake), encoding="utf-8")
    assert _schedule(home)[:2] == (True, True)


def _scheduler(tmp_path):
    home = _home(tmp_path)
    repository = SchedulerRepository(home.owner_home_dir / "scheduler", owner_provider="local", owner_kind="main",
                                     owner_id="main")
    service = SchedulerService(repository, conversation_store=ConversationStore(home.owner_home_dir / "conversations"))
    for _ in range(50):
        service.prepare_tick_slice(now=1000, deadline=time.monotonic() + 10, limit=16)
        if not service.tick_slice_pending():
            return repository, service
    raise AssertionError("一个没有任务的人没有收尾")


def test_speaking_does_not_wake_the_lane_of_someone_without_schedules(tmp_path):
    repository, service = _scheduler(tmp_path)
    home = SimpleNamespace(owner_provider="local", owner_kind="main", owner_id="local/main")
    agent, progress = SimpleNamespace(scheduler_service=service, home_paths=home), service._tick_progress
    assert not repository.store_path.exists() and service.tick_slice_idle(now=1001)
    request_attention_flush(agent)
    assert progress.attention_request is progress._attention_seen and service.tick_slice_idle(now=1002)
    repository.store_path.parent.mkdir(parents=True, exist_ok=True)
    repository.store_path.write_text("{}", encoding="utf-8")  # 别的进程建了账本
    assert not service.tick_slice_idle(now=1003)
    request_attention_flush(agent)
    assert progress.attention_request.owner_id == "local/main"


def test_one_pass_proves_the_layout_once_and_still_notices_another_writer(tmp_path, monkeypatch):
    home = _home(tmp_path)
    marker = owner_maintenance._maintenance_state_path(home.owner_home_dir)
    proofs = _count(monkeypatch, owner_maintenance, "_maintenance_marker")
    policy = SimpleNamespace(legal_hold=False, applied=True, load_errors=())

    def one_pass():
        return owner_maintenance.run_owner_storage_maintenance_slice(
            home, {}, policy, now=2_000_000, quota_max_ms=1000, quota_max_entries=64)

    assert one_pass()["completed"] is not None and proofs == []  # 旧布局里不再逐个通道重新证明“没搬走”
    pass_through = owner_maintenance.run_storage_maintenance_slice

    def someone_else_took_over(previous, adapters, **options):
        def step(cursor, budget):
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"schema_generation": 1, "maintenance_epoch": 9}), encoding="utf-8")
            return {"cursor": {"offset": 99}, "complete": True, "items": 0, "bytes": 0}

        return pass_through(previous, dict.fromkeys(adapters, step), **options)

    monkeypatch.setattr(owner_maintenance, "run_storage_maintenance_slice", someone_else_took_over)
    result = one_pass()
    assert result["errors"][0]["error_code"] == "MAINTENANCE_FENCE_CONFLICT" and result["completed"] == []
    assert {"offset": 99} not in result["cursors"].values()
