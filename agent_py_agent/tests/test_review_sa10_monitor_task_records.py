"""SA-10 独立存储审查。只造本次测试的记录；不运行调度、不伪造发布见证、不以缺失判定触发清理。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import store_tasks
from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.local_storage.segment_store import SegmentStore, initialize_segments
from agent_py_agent.agent.local_storage.stream_frames import SegmentRecord
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import owner_state
from agent_py_agent.agent.user_space import task_record_pack as pack
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

CHANNELS = ("local_main", "feishu")


def _root(tmp_path, channel):
    identity = (OwnerIdentity.local_main() if channel == "local_main"
                else OwnerIdentity.provider_user("feishu", "ou_sa10_review"))
    root = Path(resolve_owner_home(tmp_path.resolve() / "demo", identity).home_dir)
    root.mkdir(mode=0o700, parents=True)
    return root


@pytest.mark.parametrize("channel", CHANNELS)
def test_witness_read_busy_is_not_a_confirmed_missing_task(tmp_path, channel):
    """原始读票真实发生 SQLITE_BUSY，低层仍有可逐字回读的帧；上层不能当作「确定没有」或列为幽灵。"""
    root = _root(tmp_path, channel)
    store = ConversationStore(root / "conversations", initialize=False)
    task = "count-tiles"
    path = store.storage.task_path(task)
    relative = path.relative_to(root).as_posix()
    with RuntimeRepository(root / "runtime.db").transaction() as db:
        db.execute("SELECT 1")
    # 只在独立目录建月段/定位，不改运行库见证，不运行 pack/retire/heal。
    with closing(sqlite3.connect(":memory:")) as catalog, closing(sqlite3.connect(root / "runtime.db")) as writer:
        initialize_segments(catalog)
        archive = root / "archive"
        archive.mkdir(mode=0o700)
        segment = SegmentStore(archive, catalog, scope="review", stream=pack.TASK_RECORD_STREAM)
        source = tmp_path / "source.json"
        raw = json.dumps(ThreadTaskLink("thread-review", task, "count", status="completed").to_dict()).encode()
        source.write_bytes(raw)
        rev = pack._revision(source.stat(), raw)
        segment.append(SegmentRecord(relative, rev, 1_700_000_000, raw), source_stamp=rev)
        assert segment.read(relative, rev).payload == raw
        # 回退日志模式的正常独占提交窗口：不改系统时钟、不注入异常、不改文件访问策略。
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            with owner_state._owner(root) as owner, pytest.raises(owner_state.OwnerStateError) as busy:
                owner_state._confirmed_file_row_ticket(owner)
            assert busy.value.code == "OWNER_STATE_READ_BUSY"
            link, error = store.tasks.load_report(task)
            # 主人 12-18 规则：忙读不吞成“一个都不缺”，幽灵判定照 EAGAIN 抛出；台账回收在边界计为
            # LEDGER_GC_UNAVAILABLE，这一轮一个成员都不剔除。
            with pytest.raises(BlockingIOError):
                store_tasks._absent_task_links(store.storage, (task,))
            assert (link is None, bool(error)) == (True, True)
        finally:
            writer.rollback()


@pytest.mark.parametrize("channel", CHANNELS)
def test_one_discovery_page_does_not_enumerate_the_whole_tasks_directory(tmp_path, monkeypatch, channel):
    """过上限一个文件就足以区分物理枚举与记账计数；无需性能阈值、假激活或任何可退役候选。"""
    root = _root(tmp_path, channel)
    tasks = root / "conversations/tasks"
    tasks.mkdir(parents=True)
    limit = pack._TASK_RECORD_PACK_PAGE_ENTRIES
    for n in range(limit + 17):
        (tasks / f"note-{n:04}.txt").touch()

    yielded = []
    real_sorted_names = pack._sorted_names

    def observe_names(directory):
        names = real_sorted_names(directory)
        if isinstance(names, list):
            yielded.extend(name for name, _ in names)  # 此时真实目录枚举和排序已结束。
            return names

        def counted():
            for name, is_dir in names:
                yielded.append(name)
                yield name, is_dir
        return counted()

    monkeypatch.setattr(pack, "_sorted_names", observe_names)
    page = pack._Page(time.time(), time.monotonic() + 30, 0)
    cursor, done = pack._discover(root, None, "", page, frozenset(), frozenset())
    assert cursor and not done and not page.pairs and not page.orphans
    assert len(yielded) <= limit

THREAD, OLD, NEW = "thread-review-blue", "old-count", "new-count"
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
R1117 = "3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c"
# 每个状态均从同一类保留全部原件的独立来源构造，没有删源、启用票或服务。
PHASES = ("loose", "member_published", "pair_published", "member_moved", "pair_moved")


def _snapshots(tmp_path, channel, phase, connection):
    from dataclasses import replace
    from shutil import copy2
    from types import SimpleNamespace

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.conversation import task_history
    from agent_py_agent.agent.conversation.execution_threads import IM_TASK_EXECUTION_KEY
    from agent_py_agent.agent.conversation.models import TASK_LINK_PACK_ORIGIN, ConversationThread

    root = _root(tmp_path, channel)
    store = ConversationStore(root / "conversations", initialize=False)
    thread_path = store.storage.thread_path(THREAD)
    h = task_history.history_root(thread_path)
    source_thread = tmp_path / "source" / "threads" / thread_path.name
    source_thread.parent.mkdir(parents=True)
    thread = ConversationThread(THREAD, "reader", task_ids=(OLD, NEW),
                                metadata={IM_TASK_EXECUTION_KEY: {"root_task_id": NEW}})
    source_thread.write_text(json.dumps(replace(thread, task_history_version=1).to_dict()))
    with locked_json_path(source_thread):
        task_history.initialize(source_thread, thread)
    origin_h = task_history.history_root(source_thread)
    origin = {thread_path: source_thread}
    for leaf in ("index.json", "pages/0.json"):
        origin[h / leaf] = origin_h / leaf
    for task in (OLD, NEW):
        path = store.storage.task_path(task)
        annotated = {"pack_origin": TASK_LINK_PACK_ORIGIN} if task == NEW else {}
        model = ThreadTaskLink(THREAD, task, "count tiles", status="completed", **annotated)
        source = tmp_path / "source" / path.name
        source.write_text(json.dumps(model.to_dict()))
        origin[path] = source
        member = task_history._member_parts(task)
        origin[h.joinpath(*member)] = origin_h.joinpath(*member)

    initialize_segments(connection)
    (root / "archive").mkdir(mode=0o700)
    data = store.storage.task_path(NEW)
    member = h.joinpath(*task_history._member_parts(NEW))
    streams = {}
    for path, source in origin.items():
        source.chmod(0o600)
        if (path, phase) not in ((member, "member_moved"), (member, "pair_moved"), (data, "pair_moved")):
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy2(source, path)
    for path, stages in ((member, PHASES[1:]), (data, PHASES[2:])):
        if phase in stages:
            kind, actual, relative = pack._locate(path)
            assert actual == root
            segments = SegmentStore(root / "archive", connection, scope="fixture", stream=kind)
            source = origin[path]
            raw = source.read_bytes()
            rev = pack._revision(source.stat(), raw)
            segments.append(SegmentRecord(relative, rev, 1_700_000_000, raw), source_stamp=rev)
            assert segments.read(relative, rev).payload == raw
            streams[kind] = segments

    def read_frames(paths):
        # 只接读者；数据确由两套原版段组件发表和核验。测试不替 K0 签发任何见证。
        out = {}
        for path in paths:
            located = pack._locate(path)
            if not located:
                continue
            kind, actual, relative = located
            parts = streams.get(kind)
            if actual == root and parts is not None:
                revision = parts.latest_revision(relative)
                if revision is not None:
                    mtime, mode, _digest = pack.parse_revision(revision)
                    out[path] = pack.TurnFile(path, parts.read(relative, revision).payload, mtime, mode, True)
        return out

    return SimpleNamespace(root=root, store=store, record=data, member=member, origin=origin, read=read_frames)


def _attach_snapshot_reader(monkeypatch, x):
    from agent_py_agent.agent import user_space

    monkeypatch.setattr(pack, "read_packed_task_files", x.read)
    monkeypatch.setattr(user_space, "read_packed_task_files", x.read)


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("phase", PHASES)
def test_readers_keep_both_halves_at_each_published_checkpoint(tmp_path, monkeypatch, channel, phase):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.im_task_status import _waiting_input_runs
    from agent_py_agent.agent.owner_wake_discovery import _task_run_link_snapshot

    with closing(sqlite3.connect(":memory:")) as db:
        x = _snapshots(tmp_path, channel, phase, db)
        _attach_snapshot_reader(monkeypatch, x)
        assert x.store.tasks.load_report(NEW)[0].status == "completed"
        assert x.store.tasks.link_report(THREAD, NEW)[0].status == "completed"
        assert x.store.tasks.contains_task(THREAD, NEW)
        assert x.store.tasks.task_ids_page(THREAD) == ((OLD, NEW), None)
        assert x.store.tasks.heal_broken_links(x.store.threads.require(THREAD))["pruned_task_ids"] == 0
        assert _task_run_link_snapshot([x.store], NEW)[0] == {"completed"}
        if channel == "feishu":
            assert _waiting_input_runs(x.store, None, None, SimpleNamespace(target_thread_id=THREAD)) == (NEW, set())


@pytest.mark.parametrize("channel", CHANNELS)
def test_late_input_mutation_preserves_archive_fields_and_publishes_a_loose_revision(tmp_path, monkeypatch, channel):
    from agent_py_agent.agent.conversation.input_dependency_index import (
        update_task_input_refs_from_store,
    )

    with closing(sqlite3.connect(":memory:")) as db:
        x = _snapshots(tmp_path, channel, "pair_moved", db)
        _attach_snapshot_reader(monkeypatch, x)
        before = x.store.tasks.load(NEW)
        updated = update_task_input_refs_from_store(x.store, NEW, "input-review")
        assert updated.status == before.status == "completed"
        assert updated.input_dependency_refs == ("input-review",)
        assert updated.to_dict() == {**before.to_dict(), "input_dependency_refs": ["input-review"]}
        assert x.store.tasks.load(NEW) == updated and x.record.exists()
        assert x.origin[x.member].read_bytes() == x.read((x.member,))[x.member].data


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("operation", ("goal", "continuation"))
def test_late_edit_is_not_lost_when_a_published_loose_record_moves_after_precheck(
        tmp_path, monkeypatch, channel, operation):
    from agent_py_agent.agent.common.json_io import locked_json_path

    with closing(sqlite3.connect(":memory:")) as db:
        x = _snapshots(tmp_path, channel, "pair_published", db)
        _attach_snapshot_reader(monkeypatch, x)
        # 确定性交错：在本来就同时可读的两副本间切换。fixture 用 rename 留存字节，不调用退役或造清理凭据。
        # 成员先切到已发表副本；记录仍在，第一次 restore 自然判无需放回。
        x.member.rename(tmp_path / "saved-member")
        real_restore = store_tasks._restore_packed_link
        moved = []

        def after_probe(path, *, blocking=True):
            assert blocking is True
            result = real_restore(path, blocking=blocking)
            if not moved and path == x.record:
                assert path.read_bytes() == x.read((path,))[path].data
                with locked_json_path(path):
                    path.rename(tmp_path / "saved-record")
                moved.append(True)
            return result

        monkeypatch.setattr(store_tasks, "_restore_packed_link", after_probe)
        if operation == "goal":
            changed = x.store.tasks.update_goal({"task_id": NEW, "goal": "count green tiles"})
            success = changed is not None and x.store.tasks.load(NEW).goal == "count green tiles"
        else:
            changed = x.store.tasks.append_continuation_ref({"task_id": NEW, "row": {"message_id": "m-review"}})
            success = changed is not None and x.store.tasks.load(NEW).continuation_refs == ({"message_id": "m-review"},)
        assert moved and x.store.tasks.contains_task(THREAD, NEW)
        assert success, "the existing completed record was readable but the late mutation was discarded"


_OLD_READER = """
import hashlib, json, sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.due_index import _earliest_due_at
root, thread_id, old, new = json.load(sys.stdin)
store = ConversationStore(Path(root) / 'conversations', initialize=False)
tasks = store.tasks
before = {task: (getattr(link, 'status', None), err is not None)
          for task in (old, new) for link, err in [tasks.load_report(task)]}
by_identity = {task: tasks.contains_task(thread_id, task) for task in (old, new)}
history = list(tasks.task_ids_page(thread_id)[0])
thread = store.threads.load_report(thread_id)[0]
healed = tasks.heal_broken_links(thread)
listed, errs = tasks.list_report(thread_id)
queried, ctx_errs, _, _ = tasks.context_report(thread_id)
by_id = {task: getattr(tasks.link_report(thread_id, task)[0], 'status', None) for task in (old, new)}
sources = {}
cwd = Path.cwd().resolve()
for name, module in tuple(sys.modules.items()):
    if name == 'agent_py_agent' or name.startswith('agent_py_agent.'):
        p = Path(module.__file__).resolve() if getattr(module, '__file__', None) else None
        if p is not None:
            assert p.is_relative_to(cwd) and p.suffix == '.py'
            sources[str(p.relative_to(cwd))] = hashlib.sha256(p.read_bytes()).hexdigest()
schedule = {'jobs': {'later': {'status': 'active', 'job_id': 'later', 'next_run_at': 1_700_086_400}},
            'runs': {'o': {'status': 'done', 'run_id': old}, 'n': {'status': 'done', 'run_id': new}}}
print(json.dumps({'before': before, 'by_identity': by_identity, 'history': history, 'pruned': healed['pruned_task_ids'],
                  'complete': healed['complete'], 'list': [x.task_id for x in listed],
                  'context': [x.task_id for x in queried], 'errors': bool(errs or ctx_errs),
                  'control': by_id, 'due': _earliest_due_at(schedule, now=1_700_000_000),
                  'sources': sources}))
"""


@pytest.fixture(scope="module")
def archives():
    import os

    from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders

    repo = Path(__file__).resolve().parents[2]
    if not (repo / ".git").exists():
        pytest.skip("旧版回读需精确本地 Git 归档")
    with FrozenReaders() as frozen:
        current = frozen._tree(R1208)
        canonical, old_env = frozen._tree(R1117)
        supplied = os.environ.get("MY_AGENT_B2_LEGACY_EXPORT")
        historical = Path(supplied).resolve(strict=True) if supplied else canonical
        yield {"1208": (*current, current[0]), "1117": (historical, {**old_env, "PYTHONPATH": str(historical)}, canonical)}


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("version", ("1208", "1117"))
def test_archived_reader_preserves_old_members_on_rollback_and_never_creates_a_new_member(
        tmp_path, archives, channel, version):
    import hashlib
    import subprocess
    import sys

    tree, env, canonical = archives[version]
    for stage in ("member_moved", "pair_moved"):
        child = tmp_path / stage
        child.mkdir()
        with closing(sqlite3.connect(":memory:")) as db:
            x = _snapshots(child, channel, stage, db)
            before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in x.origin if p.exists()}
            inp = json.dumps([str(x.root), THREAD, OLD, NEW])
            proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD_READER],
                                  cwd=tree, env=env, input=inp, capture_output=True, text=True, timeout=120)
            assert proc.returncode == 0, proc.stderr[-1500:]
            out = json.loads(proc.stdout.splitlines()[-1])
            files = out.pop("sources")
            assert files and all(hashlib.sha256((canonical / rel).read_bytes()).hexdigest() == digest
                                 for rel, digest in files.items())
            assert out["complete"] and out["pruned"] == 0 and not out["errors"]
            # 旧版先按 ID 读记录；中途仍有散件时可按 ID 定位，但历史分页已看不到成员。
            assert out["by_identity"] == {OLD: True, NEW: stage == "member_moved"}
            assert out["history"] == out["list"] == out["context"] == [OLD]
            assert out["due"] == 1_700_086_400
            status = "completed" if stage == "member_moved" else None
            assert out["before"] == {OLD: ["completed", False], NEW: [status, False]}
            assert out["control"] == {OLD: "completed", NEW: status}
            assert not x.member.exists()
            assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in x.origin if p.exists()} == before
            assert all(x.read((p,))[p].data == x.origin[p].read_bytes() for p in (x.member, x.record))
