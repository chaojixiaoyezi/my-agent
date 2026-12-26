"""小片能装下一份原件即可补链。写门内只核对本次读取的来源版本。"""
import json
import os

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.conversation import ledger_gc, runtime_reconciliation
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS
from agent_py_agent.tests.test_recovered_task_history import missing_link


def _source(env, key="job", size=0):
    path = env.root / "agents" / key / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "id": key, "owner": env.home.owner_id, "attributes": {"conversation_thread_id": env.thread},
        "status": "RUNNING", "goal": key, "latest_summary": "x" * size,
    }))
    return path


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("count", [10000, 100000])
def test_link_reads_one_copy(tmp_path, channel, count, monkeypatch):
    env = missing_link(tmp_path, channel)
    with env.repo.transaction() as conn:
        conn.execute("""
            WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<?)
            INSERT INTO agent_runs(agent_run_id, task_run_id, run_id, status, created_at, updated_at)
            SELECT 'older-'||i, task_run_id, 'older-'||i, 'done', created_at, updated_at
            FROM n, agent_runs WHERE run_id='job'""", (count,))
        assert conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == count + 1
    source = _source(env, size=count).stat()
    read = nofollow_fs._read_descriptor
    lookup = RuntimeRepository.task_link_run
    bodies, queries = [], []

    def observe(fd, limit, *, expected=None):
        if os.path.samestat(source, os.fstat(fd)):
            bodies.append(limit)
        return read(fd, limit, expected=expected)

    def run(repo, key, **options):
        queries.append(key)
        return lookup(repo, key, **options)

    monkeypatch.setattr(nofollow_fs, "_read_descriptor", observe)
    monkeypatch.setattr(RuntimeRepository, "task_link_run", run)
    measured = []
    size = source.st_size
    for budget in (size * 2, size):
        bodies.clear()
        queries.clear()
        page = env.store.tasks.heal_broken_links(env.store.threads.require(env.thread), max_bytes=budget)
        measured.append((len(bodies), len(queries), page["bytes"], page["rebuilt_task_links"]))
        if env.link.exists():
            assert env.store.tasks.load("job").goal == "job"
            env.link.unlink()
    assert measured == [(1, 1, size, 1)] * 2


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("change", [
    "replacement", "higher_priority", "locator", "canonical", "goal", "attempt", "unused_goal", "epoch",
])
def test_recheck_source_version(tmp_path, monkeypatch, channel, change):
    env = missing_link(tmp_path, channel)
    path = _source(env)
    primary = env.store.storage.root.parent / "subagents/job/task.json"
    primary.parent.mkdir(parents=True)
    if change in {"locator", "canonical"}:
        canonical = env.root / "runs/project/work/agents/job/canonical_state.json"
        canonical.parent.mkdir(parents=True)
        path.rename(canonical)
        primary.write_text(json.dumps({
            "run_id": "job", "schema_version": "subagent-state-locator.v1",
            "agent_run_workspace_dir": str(canonical.parent), "canonical_state_ref": str(canonical),
        }))
        path = primary if change == "locator" else canonical
    if change == "goal":
        path.unlink()
    original = runtime_reconciliation.link_from_run

    def replace_after_read(store, thread, key, remaining, costs):
        proof = original(store, thread, key, remaining, costs)
        assert proof.status == "active"
        monkeypatch.setattr(runtime_reconciliation, "link_from_run", original)
        if change == "attempt":
            env.repo.create_attempt(env.run["agent_run_id"])
        elif change == "epoch":
            with env.repo.transaction() as conn:
                conn.execute("UPDATE agent_runs SET workspace_epoch=workspace_epoch+1 WHERE run_id='job'")
        elif change in {"goal", "unused_goal"}:
            with env.repo.transaction() as conn:
                conn.execute("UPDATE tasks SET goal='已经更新' WHERE conversation_task_id='job'")
        elif change == "higher_priority":
            primary.write_bytes(path.read_bytes())
        else:
            new = path.with_suffix(".new")
            new.write_bytes(path.read_bytes())
            new.replace(path)
        return proof

    monkeypatch.setattr(runtime_reconciliation, "link_from_run", replace_after_read)
    report = env.store.tasks.heal_broken_links(env.store.threads.require(env.thread))
    if change == "unused_goal":
        assert report["rebuilt_task_links"] == 1 and env.store.tasks.load("job").goal == "job"
    else:
        assert report["unresolved_task_links"] == 1 and not env.link.exists()


@pytest.mark.parametrize("channel", CHANNELS)
def test_slice_defers_second_source(tmp_path, channel):
    env = missing_link(tmp_path, channel)
    store = env.store
    store.tasks.bind({"thread_id": env.thread, "task_id": "next", "goal": "第二项"})
    store.storage.task_path("next").unlink()
    budget = max(_source(env, key).stat().st_size for key in ("job", "next"))
    thread = store.threads.require(env.thread)
    first = store.tasks.heal_broken_links(thread, max_bytes=budget)
    assert first["cursor"]["active"] == 1 and first["rebuilt_task_links"] == 1 and not first["complete"]
    second = store.tasks.heal_broken_links(thread, cursor=first["cursor"], max_bytes=budget)
    assert second["rebuilt_task_links"] == 1
    assert all(store.tasks.load(key).goal == key for key in ("job", "next"))


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("short", [0, 1])
def test_ledger_single_copy_budget(tmp_path, channel, short):
    env = missing_link(tmp_path, channel)
    store = env.store
    path = store.storage.thread_path(env.thread)
    body = _source(env, size=10000)
    thread = store.threads.require(env.thread)
    budget = (3 * ledger_gc._source_bytes(path) + ledger_gc._heal_read_budget(store, thread, {}, 16)
              + body.stat().st_size - short)
    cursor = {"phase": "threads", "thread": path.name, "directory_complete": True}
    report = store.gc_stale_ledger_records(owner_root=env.root, max_bytes=budget, cursor=cursor)
    assert not report["errors"] and report["bytes"] == budget
    assert report["rebuilt_task_links"] == 1 - short and report["unresolved_task_links"] == short
    assert env.link.exists() == (not short)


@pytest.mark.parametrize("channel", CHANNELS)
def test_remainder_keeps_first_member(tmp_path, channel):
    env = missing_link(tmp_path, channel)
    store = env.store
    size = _source(env).stat().st_size
    thread = store.threads.require(env.thread)
    page = store.tasks.heal_broken_links(thread, max_bytes=size - 1, partial_slice=True)
    assert page["cursor"]["active"] == 0 and not page["complete"] and not env.link.exists()
    page = store.tasks.heal_broken_links(thread, cursor=page["cursor"], max_bytes=size)
    assert page["rebuilt_task_links"] == 1 and env.link.is_file()
