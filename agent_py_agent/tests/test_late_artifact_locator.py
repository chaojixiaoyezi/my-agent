"""定位游标经过仍在运行的任务后，终态问答仍要能按编号找回登记。"""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.artifacts import registry_locator as locator
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.subagents.models import SubAgentTask, TaskStatus
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.tests import test_ask_flush as ask
from agent_py_agent.tests.test_artifact_locator_flush import _OWNERS, _history, _request
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _FEISHU_USER


@pytest.mark.parametrize("channel", ["tui", "feishu"])
@pytest.mark.parametrize("size", [45_000, 450_000])
def test_late_publication_survives_loss_of_locator_tail(tmp_path, monkeypatch, channel, size):
    agent = ask._owner_agent(tmp_path, channel)
    paths = ask.gateway_paths(agent)
    owner = "local/main" if channel == "tui" else f"providers/feishu/users/{_FEISHU_USER}"
    home = agent.home_paths.root / "owners" / owner
    db_path = home.joinpath(*locator._PARTS)
    observed = []
    append = registry._append_record
    resolve = ask.request_worker._resolve_request_agent
    people = []

    def remember(*args, **kwargs):
        person = resolve(*args, **kwargs)
        people.append(person)
        return person

    def before_publish(root, record, **kwargs):
        person = people[-1]
        _history(home, 0, size)
        page = locator.discover_main(home, person.conversation_store, person.home_paths.owner_id,
                                     person.subagents.runtime_db)
        with locator.connection(home) as db:
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        observed.append(page)
        append(root, record, **kwargs)

    monkeypatch.setattr(ask.request_worker, "_resolve_request_agent", remember)
    monkeypatch.setattr(registry, "_append_record", before_publish)
    with ask.kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        ask.kept_files.enable_gateway_on_startup(paths.root)
        ask.ensure_gateway_folders(paths)
        monkeypatch.setattr(ask.http, "post_json", ask._Append(["正文"]))
        rid = ask._question(agent, paths, channel, pool, "在工作区 fixture.txt 追加正文")
        terminal = ask.read_json_file(paths.terminal / f"{rid}.json")
        root = Path(terminal["conversation_runtime"]["task_path"])
        record, = registry.latest_artifact_records(root).values()
        assert observed[0]["coverage"] == "complete" and observed[0]["examined"] == 1
        assert not home.joinpath(*locator._pending_parts(record.artifact_id, root)).exists()
        assert retire_parked_runtime_connections(db_path, damaged=True)
        ask._cut_wal(db_path, 0)
        with locator.connection(home) as db:
            assert not db.execute("SELECT 1 FROM refs WHERE artifact_id=?", (record.artifact_id,)).fetchone()
            assert db.execute("SELECT value FROM meta WHERE key='main_discovery_after'").fetchone() == (str(observed[0]["after"]),)
        reads = []
        read = locator.read_bytes_beneath

        def count(base, parts, **kwargs):
            reads.append(base.joinpath(*parts))
            return read(base, parts, **kwargs)

        monkeypatch.setattr(locator, "read_bytes_beneath", count)
        expected = (str(root.relative_to(home)), record.run_id, record.task_id)
        assert locator.lookup(home, record.artifact_id) == expected
        assert locator.lookup(home, "missing") is None
        assert reads == [registry.registry_path(root)]
        assert registry.resolve_artifact_record(root, record.artifact_id) == record
        with locator.connection(home) as db:
            assert not db.execute("SELECT 1 FROM meta WHERE key GLOB 'open:*'").fetchone()
            assert db.execute("SELECT count(*) FROM refs WHERE artifact_id=?", (record.artifact_id,)).fetchone() == (1,)
        retire_parked_runtime_connections(db_path)


def _active_child(home, owner, workspace, index, run_id):
    request = _request(home, owner, run_id)
    task = SubAgentTask(id=run_id, goal="记录", thought="", plan=[], owner=owner, status=TaskStatus.RUNNING,
                        agent_run_workspace_dir=str(request.workspace_root))
    index.upsert(task)
    directory = workspace / task.id
    directory.mkdir()
    (directory / "task.json").write_text(json.dumps({"id": task.id, "owner": owner,
        "agent_run_workspace_dir": str(request.workspace_root)}))
    return task, request


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("entry", ["lookup", "list", "handoff"])
def test_child_registration_after_discovery(tmp_path, owner, entry):
    home = tmp_path / "owners" / owner
    store = ConversationStore(home / "workspace/conversations")
    workspace = store.storage.root.parent / "subagents"
    index = SubagentRunIndex(workspace)
    task, request = _active_child(home, owner, workspace, index, "late")
    assert locator.discover(home, store, owner)["after"] == 1
    with locator.connection(home) as db:
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    record = registry.register_artifact(request)
    task.status = TaskStatus.DONE
    index.upsert(task)
    path = home.joinpath(*locator._PARTS)
    assert retire_parked_runtime_connections(path, damaged=True)
    ask._cut_wal(path, 0)
    if entry == "handoff":
        checked = []
        locator.restore_refs_for_handoff(home, lambda: checked.append(True))
        assert checked
        # 回切后只允许使用旧表旧键，不调用新版查找来补数据。
        retire_parked_runtime_connections(path)
        with locator.connection(home) as db:
            assert db.execute("SELECT run_id FROM refs WHERE artifact_id=?", (record.artifact_id,)).fetchone() == ("late",)
    elif entry == "list":
        rows, after = locator.page(home, task_id=record.task_id)
        assert after is None and rows == [(record.artifact_id, str(request.workspace_root.relative_to(home)), "late", "task")]
    assert locator.lookup(home, record.artifact_id) == (str(request.workspace_root.relative_to(home)), "late", "task")
    retire_parked_runtime_connections(path)


@pytest.mark.parametrize("owner", _OWNERS)
def test_recheck_page_never_reports_absence_before_last_page(tmp_path, monkeypatch, owner):
    home = tmp_path / "owners" / owner
    store = ConversationStore(home / "workspace/conversations")
    workspace = store.storage.root.parent / "subagents"
    index = SubagentRunIndex(workspace)
    tasks = {}
    for i in range(locator._DISCOVERY_MAX_RECORDS + 1):
        run_id = f"child-{i}"
        tasks[run_id] = _active_child(home, owner, workspace, index, run_id)
    assert locator.discover(home, store, owner)["coverage"] == "partial"
    assert locator.discover(home, store, owner)["coverage"] == "complete"
    with locator.connection(home) as db:
        last = db.execute("SELECT value FROM meta WHERE key GLOB 'open:*' ORDER BY key DESC LIMIT 1").fetchone()
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    task, request = tasks[json.loads(last[0])[1]]
    record = registry.register_artifact(request)
    for task, _ in tasks.values():
        task.status = TaskStatus.DONE
        index.upsert(task)
    path = home.joinpath(*locator._PARTS)
    assert retire_parked_runtime_connections(path, damaged=True)
    ask._cut_wal(path, 0)
    reads = []
    read = locator.read_bytes_beneath

    def count(base, parts, **kwargs):
        reads.append(parts)
        return read(base, parts, **kwargs)

    monkeypatch.setattr(locator, "read_bytes_beneath", count)
    with pytest.raises(ValueError, match="ARTIFACT_LOCATOR_DISCOVERY_INCOMPLETE"):
        locator.lookup(home, record.artifact_id)
    assert len(reads) == locator._DISCOVERY_MAX_RECORDS
    assert locator.lookup(home, record.artifact_id)[1] == request.run_id
    assert locator.lookup(home, "nothing") is None
    assert len(reads) == len(tasks)
    retire_parked_runtime_connections(path)
