"""同一轮内的工具共享已确认的晋升，历史页、停止门和真实的旧版读写均独立核对。"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import user_space
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation import task_history, task_promotion
from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.user_space import home_indexes
from agent_py_agent.cli.resume_loop import _resume_workspace_facts, _ResumeSearch
from agent_py_agent.tests._old_release_trees import child, release_1208
from agent_py_agent.tests.test_fc_owner_idle_calls import (
    _count_owner_fs_calls,
    _make_owner_scheduler,
)


def _question(tmp_path, kind, size=1024):
    _, agent, _, _, thread_id = _make_owner_scheduler(tmp_path, kind)
    return _prepare(agent, thread_id, size)


def _prepare(agent, thread_id, size):
    home = agent.home_paths
    store = agent.conversation_store
    thread = store.threads.require(thread_id)
    history = tuple(f"done-{n}" for n in range(size))
    for key in history:
        link = ThreadTaskLink(thread_id, key, "已完成", status="completed")
        store.storage.task_path(key).write_text(json.dumps(link.to_dict()))
    task_history.initialize(store.storage.thread_path(thread_id), replace(thread, task_ids=history))
    task = "request-reading"
    store.threads.write(replace(thread, task_ids=history[-task_history.PAGE_SIZE:], task_history_version=1,
                                last_user_request_id=task, last_user_message_id="user-reading"))
    attrs = {"conversation_thread_id": thread_id}
    params = RunParams(request_id=task, run_id=task, task_id=task, attempt_id="attempt-reading",
                       source="gateway", root_user_prompt="打开文件", task_attributes=attrs)
    agent._current_run_params = params
    return SimpleNamespace(agent=agent, home=home, store=store, thread=thread_id, params=params, attrs=attrs,
                           task=task, owner=Path(home.owner_home_dir))


def _promote(env):
    return task_promotion.promote_work_tool(env.agent, env.params)


def _complete(env):
    return task_promotion.complete_current_conversation_task(
        env.agent, env.attrs, source="gateway", current_task_id=env.task,
    )


@pytest.mark.parametrize("kind", ["main", "user"])
def test_first_and_later_cost_with_paged_history(tmp_path, monkeypatch, kind):
    from collections import Counter

    from agent_py_agent.agent.agent_core import run_task_workspace_writer
    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.user_space import run_workspace

    totals = []
    for size in (1024, 10240):
        env = _question(tmp_path / str(size), kind, size)
        restores, bindings, transitions, published = [], [], [], []
        task_path = env.store.storage.task_path(env.task)
        writes = Counter()
        searched = []
        matches = run_workspace._workspace_matches_request

        def observe_candidate(root, request):
            searched.append(root)
            return matches(root, request)

        link_revisions = []
        publish = json_io._replace_with_retry

        def recorded(tmp, path, **options):
            if path == task_path or path.name in ("run_workspace.json", "state.json"):
                writes[path.name] += 1
            if path == task_path:
                row = json.loads(tmp.read_bytes())
                link_revisions.append((row["status"], row["task_path"]))
            return publish(tmp, path, **options)

        bind = env.store.tasks.bind
        restore = user_space.restore_packed_run
        append = home_indexes.append_private_jsonl_records_unlocked

        def record_bind(request, **options):
            bindings.append(request["task_id"])
            return bind(request, **options)

        def record_restore(root):
            restores.append(root)
            return restore(root)

        def record_append(path, rows, **options):
            published.extend((path.name, row["status"]) for row in rows if row.get("task_id") == env.task)
            return append(path, rows, **options)

        def transition(action, execute):
            transitions.append(action)
            return execute()

        env.params.active_turn_transition_callback = transition
        with monkeypatch.context() as patch:
            patch.setattr(run_workspace, "_workspace_matches_request", observe_candidate)
            patch.setattr(env.store.tasks, "bind", record_bind)
            patch.setattr(json_io, "_replace_with_retry", recorded)
            patch.setattr(user_space, "restore_packed_run", record_restore)
            patch.setattr(home_indexes, "append_private_jsonl_records_unlocked", record_append)
            with _count_owner_fs_calls(env.home.root) as first:
                link = _promote(env)
            root = Path(link.task_path)
            assert root.parent.parent == env.owner / "runs"
            unselected = replace(env.params, task_attributes={"conversation_thread_id": env.thread})
            assert run_task_workspace_writer.plan_new_workspace(env.agent, unselected, "另一次激活", env.task) is None
            assert not searched
            assert not Path(env.params.delivery_contract["task_workspace"]["output_dir"]).exists()
            work = root / "work"
            assert not (work / "task.yaml").exists()
            scope = SimpleNamespace(owner_root=env.owner, owner_id=env.home.owner_id)
            assert _resume_workspace_facts(scope, work, _ResumeSearch(), env.task)["task_id"] == env.task
            with _count_owner_fs_calls(env.home.root) as later:
                for _ in range(4):
                    assert _promote(env) is True
            assert transitions == ["task_promotion"] * 5
            assert bindings == [env.task] and restores == []
            assert not later
            assert writes == {task_path.name: 2, "run_workspace.json": 1, "state.json": 1}
            assert link_revisions == [("active", ""), ("active", str(root))]
            assert env.store.tasks.load(env.task).task_path == str(root)
            with _count_owner_fs_calls(env.home.root) as close:
                assert _complete(env)
            state = work / "state.json"
            assert json.loads(state.read_bytes())["status"] == "DONE"
            assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == [
                "work", "work/run_workspace.json", "work/state.json",
            ]
            assert sorted(published) == [(name, status) for name in ("active_runs.jsonl", "active_tasks.jsonl")
                                         for status in ("active", "done")]
            paths = (task_path, state, env.home.global_index_active_tasks_jsonl, env.home.global_index_active_runs_jsonl)
            stamps = [p.stat().st_mtime_ns for p in paths]
            env.store.tasks.update_status({"task_id": env.task, "status": "completed"})
            assert stamps == [p.stat().st_mtime_ns for p in paths]
            assert len(published) == 4
            assert writes == {task_path.name: 3, "run_workspace.json": 1, "state.json": 2}
            # 已完成的同状态重放仍修复丢失的投影，只补缺的那一份。
            env.home.global_index_active_runs_jsonl.unlink()
            env.store.tasks.update_status({"task_id": env.task, "status": "completed"})
            assert published[4:] == [("active_runs.jsonl", "done")]
            assert writes == {task_path.name: 3, "run_workspace.json": 1, "state.json": 2}
            assert link_revisions == [("active", ""), ("active", str(root)), ("completed", str(root))]
            successor = _promote(env)
            assert successor.task_id != env.task and successor.task_path == str(root)
            assert env.store.tasks.load(env.task).status in ("superseded", "completed")
            totals.append((len(first), len(later), len(close)))
    print(kind, "首轮、后四次、收尾的打开及目录事件", totals)
    assert all(b <= a + 2 for a, b in zip(*totals, strict=True))


@pytest.mark.parametrize("kind", ["main", "user"])
def test_recheck_contract_turn_and_supersession(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    stopped = False

    def transition(action, execute):
        if stopped:
            raise InterruptedError(action)
        return execute()

    env.params.active_turn_transition_callback = transition
    original = _promote(env)
    root = Path(original.task_path)
    output = env.params.delivery_contract["task_workspace"]["output_dir"]
    restore = user_space.restore_packed_run
    calls = []

    def record(root):
        calls.append(root)
        return restore(root)

    monkeypatch.setattr(user_space, "restore_packed_run", record)
    assert _promote(env) is True and not calls
    env.params.delivery_contract["task_workspace"]["output_dir"] = str(tmp_path / "changed")
    assert _promote(env).task_id == env.task
    assert env.params.delivery_contract["task_workspace"]["output_dir"] == output
    env.agent._current_run_task_workspace = str(tmp_path / "elsewhere")
    assert _promote(env).task_id == env.task
    assert env.agent._current_run_task_workspace == str(root)
    assert calls == [root, root]
    stopped = True
    with pytest.raises(InterruptedError):
        _promote(env)
    stopped = False
    env.store.tasks.update_status({"task_id": env.task, "status": "superseded"})
    assert _promote(env) is None
    assert env.store.tasks.load(env.task).status == "superseded"


_OLD = """
from types import SimpleNamespace
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_promotion import promote_current_conversation_task
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
from agent_py_agent.cli.resume_loop import _load_task_facts
home, owner, store, thread, task, root = sys.argv[1:]
ident = OwnerIdentity.local_main() if owner == "local/main" else OwnerIdentity.provider_user("feishu", owner.split("/")[-1])
paths = home_paths_with_owner(home_paths(Path(home)), resolve_owner_home(Path(home), ident))
params = RunParams(source="gateway", task_id=task, run_id=task, request_id=task, root_user_prompt="继续",
                   task_attributes={"conversation_thread_id": thread, "conversation_task_id": task})
agent = SimpleNamespace(home_paths=paths, config=SimpleNamespace(), conversation_store=ConversationStore(Path(store)),
                        _current_run_params=params, root=paths.owner_home_dir / "workspace")
work = Path(root) / "work"
assert not (work / "task.yaml").exists()
assert agent.conversation_store.threads.require(thread).active_task_ids == (task,)
assert agent.conversation_store.tasks.load(task).status == "active"
link = promote_current_conversation_task(agent)
assert link.task_path == root and link.status == "active"
assert (work / "task.yaml").is_file() and (work / "collab/blackboard.md").exists()
assert _load_task_facts(agent, root)["task_id"] == task
print(json.dumps(json.loads((work / "state.json").read_bytes())["task_id"]))
"""


@pytest.mark.parametrize("kind", ["main", "user"])
def test_release_1208_itself_resumes_and_seeds(tmp_path, monkeypatch, kind):
    from agent_py_agent.tests.test_fr_monitor_run_pack import _toy_env

    ctx, target, wiring = _toy_env(tmp_path, monkeypatch, "local" if kind == "main" else "feishu")
    wiring.finish(ctx)
    agent = SimpleNamespace(home_paths=target.home, conversation_store=target.store, config=SimpleNamespace(),
                            root=target.root / "workspace", subagent_run_ids_for_request=lambda task_id: ())
    env = _prepare(agent, target.thread, 1024)
    root = Path(_promote(env).task_path)
    assert not (root / "work/collab").exists()
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert child(release_1208(), _OLD, env.home.root, env.home.owner_id, env.store.storage.root,
                 env.thread, env.task, root) == env.task
    wiring.finish(ctx)
    assert _complete(env)


@pytest.mark.parametrize("kind", ["main", "user"])
def test_crash_after_reserving_link_keeps_original_day(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.agent_core import run_task_workspace_writer as writer
    from agent_py_agent.agent.user_space import run_workspace

    env = _question(tmp_path, kind)

    def crash(root, request, *, new_link):
        assert new_link
        raise OSError("首次落盘中断")

    with monkeypatch.context() as patch:
        patch.setattr(writer, "activate_run_workspace", crash)
        assert _promote(env) is None
    original = env.store.tasks.load(env.task)
    work = Path(original.task_path) / "work"
    assert work.is_dir() and not list(work.iterdir())
    assert env.params.work_tool_binding is None
    # 下一次启动没有上次留在内存的参数；即使已跨日，也必须查原位置的存档。
    env.attrs = {"conversation_thread_id": env.thread}
    env.params = replace(env.params, task_attributes=env.attrs, attempt_id="attempt-recovery")
    env.agent._current_run_params = env.params
    monkeypatch.setattr(run_workspace, "_date_key", lambda _: "2001-01-01")
    seen = []
    restore = user_space.restore_packed_run

    def restored(root):
        seen.append(root)
        return restore(root)

    monkeypatch.setattr(user_space, "restore_packed_run", restored)
    assert _promote(env).task_path == original.task_path
    assert seen == [Path(original.task_path)]
    assert _complete(env)


@pytest.mark.parametrize("kind", ["main", "user"])
def test_same_workspace_identity_refreshed_by_full_promotion_and_published_workspace_stays(tmp_path, kind):
    from agent_py_agent.agent.user_space.run_workspace import remove_unmodified_run_workspace

    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    work = root / "work"

    def cleanup():
        return remove_unmodified_run_workspace(root, owner_home=env.owner, task_id=env.task,
                                               run_id=env.params.run_id).status == "removed"

    assert not cleanup()
    for path in (work / "run_workspace.json", work / "state.json"):
        before = path.read_bytes()
        changed = json.dumps(dict(json.loads(before), task_id="other")).encode()
        path.write_bytes(changed)
        assert _promote(env).task_id == env.task
        assert json.loads(path.read_bytes())["task_id"] == env.task
    env.store.tasks.update_status({"task_id": env.task, "status": "superseded"})
    blackboard = work / "collab" / "blackboard.md"
    blackboard.parent.mkdir()
    blackboard.write_text("有真实内容")
    assert not cleanup() and blackboard.read_text() == "有真实内容"
    blackboard.unlink()
    blackboard.symlink_to(work / "state.json")
    assert not cleanup()
    blackboard.unlink()
    assert not cleanup() and root.is_dir()


@pytest.mark.parametrize("kind", ["main", "user"])
def test_shared_creation_guard_reacts_to_directory_replacement(tmp_path, kind):
    from agent_py_agent.agent.common.step_looks import one_step
    from agent_py_agent.agent.subagents import coordination

    owner = tmp_path / ("local/main" if kind == "main" else "providers/feishu/users/synthetic")
    owner.mkdir(parents=True)
    workspace = owner / "agents"
    with one_step():
        assert not coordination.creation_root_sidecars_exist(workspace, "root")
    moved = owner / "moved"
    moved.mkdir()
    workspace.symlink_to(moved)
    expected = coordination._root_guard_path_at(moved / ".create-subagents.guard", "root")
    expected.parent.mkdir(parents=True)
    expected.touch()
    with one_step():
        assert coordination._root_guard_path(workspace, "root") == expected
        assert coordination.creation_root_sidecars_exist(workspace, "root")


@pytest.mark.parametrize("kind", ["main", "user"])
def test_sparse_run_pack_recovery_and_export_after_new_activation(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.user_space import run_workspace
    from agent_py_agent.tests.test_fr_monitor_run_pack import _maintain, _readers, _toy_env

    ctx, target, wiring = _toy_env(tmp_path, monkeypatch, "local" if kind == "main" else "feishu")
    wiring.finish(ctx)
    agent = SimpleNamespace(home_paths=target.home, conversation_store=target.store, config=SimpleNamespace(),
                            root=target.root / "workspace", subagent_run_ids_for_request=lambda task_id: ())
    env = _prepare(agent, target.thread, 1024)
    root = Path(_promote(env).task_path)
    assert _complete(env)
    runs = [(env.task, root)]
    before = _readers(target, runs)
    assert before[env.task][2]["task_id"] == env.task
    assert before[env.task][-1] == []
    archived = _maintain(target)
    assert archived["packed_runs"] == 1 and not root.exists(), archived
    assert _readers(target, runs) == before
    request = run_workspace.EnsureRunWorkspaceRequest(
        home=env.owner, template="runs/{date}/{task_name}", task_name="新一轮", user_prompt="继续",
        task_id=env.task, run_id="resume", request_id="resume", source="gateway",
        owner_id=env.home.owner_id, owner_home=str(env.owner),
    )
    paths = run_workspace.activate_run_workspace(root, request)
    events = [json.loads(line) for line in paths.timeline_jsonl.read_text().splitlines()]
    assert [item["run_id"] for item in events] == [env.task, "resume"]
    state = paths.state_json.read_bytes()
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert paths.state_json.read_bytes() == state


@pytest.mark.parametrize("kind", ["main", "user"])
def test_thread_identity_checked_again_before_completion(tmp_path, kind):
    env = _question(tmp_path, kind)
    link = _promote(env)
    path = env.store.storage.task_path(env.task)
    changed = json.dumps(replace(link, thread_id="other-thread").to_dict()).encode()
    path.write_bytes(changed)
    assert not _complete(env)
    assert path.read_bytes() == changed
    assert json.loads((Path(link.task_path) / "work/state.json").read_bytes())["status"] == "RUNNING"


@pytest.mark.parametrize("kind", ["main", "user"])
def test_retire_only_own_empty_sidecar(tmp_path, kind):
    from agent_py_agent.agent.common.json_io import terminal_json_path

    folder = tmp_path / ("local/main" if kind == "main" else "providers/feishu/users/synthetic")
    folder.mkdir(parents=True)
    path = folder / "state.json"
    path.write_bytes(b"{}")
    lock = path.with_name("state.json.lock")
    with terminal_json_path(path, retire_empty_lock=True) as retire:
        lock.write_bytes(b"keep")
        retire()
    assert lock.read_bytes() == b"keep"
    lock.write_bytes(b"")
    with terminal_json_path(path, retire_empty_lock=True) as retire:
        lock.rename(folder / "old")
        lock.touch()
        retire()
    assert lock.is_file()
    with terminal_json_path(path, retire_empty_lock=True) as retire:
        retire()
    assert not lock.exists() and path.read_bytes() == b"{}"


@pytest.mark.parametrize("kind", ["main", "user"])
def test_committed_link_rechecked_on_same_step_replacement(tmp_path, monkeypatch, kind):
    import os

    from agent_py_agent.agent.common import json_io, step_looks
    from agent_py_agent.agent.conversation.store_tasks import update_task_link_file

    for size in (1024, 10240):
        env = _question(tmp_path / str(size), kind, size)
        _promote(env)
        path = env.store.storage.task_path(env.task)

        def read_link():
            return env.store.tasks.load(env.task)

        with step_looks.one_step():
            update_task_link_file(path, lambda data: dict(data, goal="原件"))
            with _count_owner_fs_calls(path) as calls:
                assert read_link().goal == "原件"
            if os.name == "posix":
                assert json_io.verified_json_commit(path) is not None
                assert not calls
            prior = path.stat()
            other = path.with_name("replacement")
            other.write_text(path.read_text().replace("原件", "新件"))
            os.utime(other, ns=(prior.st_atime_ns, prior.st_mtime_ns))
            other.replace(path)
            assert json_io.verified_json_commit(path) is None
            with _count_owner_fs_calls(path) as changed:
                assert read_link().goal == "新件"
            assert changed == [f"open:{path}"]

        replace_file = json_io._replace_with_retry

        def race(tmp, target, **options):
            replace_file(tmp, target, **options)
            if target == path:
                other.write_text(path.read_text().replace("提交", "换代"))
                other.replace(path)

        with monkeypatch.context() as patch, step_looks.one_step():
            patch.setattr(json_io, "_replace_with_retry", race)
            update_task_link_file(path, lambda data: dict(data, goal="提交"))
            assert json_io.verified_json_commit(path) is None
            assert read_link().goal == "换代"
        assert json_io.verified_json_commit(path) is None
        assert _complete(env)


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("size", [1024, 10240])
def test_thread_rechecks_pagination_and_terminal_guard_files(tmp_path, monkeypatch, kind, size):
    from agent_py_agent.agent.conversation import ConversationStore, agent_activity
    from agent_py_agent.agent.conversation.store_threads import _owner_kept_tx
    from agent_py_agent.agent.gateway_parts.io import locked_file_transition
    from agent_py_agent.agent.subagents import coordination
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.home_layout import home_paths

    home = home_paths(tmp_path)
    owner = "local/main" if kind == "main" else "providers/feishu/users/ou_pagination"
    folder = home.root / "owners" / owner
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(home.root)
        store = ConversationStore(folder / "conversations")
        thread = store.threads.create(owner_id=owner, owner_home=str(folder), title="分页")
        path = store.storage.thread_path(thread.thread_id)
        assert kept_files.active_ref(path)
    task = "task-linked"
    link = ThreadTaskLink(thread.thread_id, task, "任务", status="completed")
    history = tuple(f"prior-{n}" for n in range(size))
    current = replace(thread, task_ids=(task,), task_history_version=0)
    root = task_history.history_root(path)
    with kept_files.writable_process_scope(True), locked_file_transition(path):
        with _owner_kept_tx(path), _count_owner_fs_calls(root) as initial:
            assert task_history.add_and_recent(path, current, task, link) == ((task,), 0)
        assert not initial and not root.exists()
        task_history.initialize(path, replace(current, task_ids=history + (task,)))
        with _owner_kept_tx(path), _count_owner_fs_calls(root) as paged:
            recent, version = task_history.add_and_recent(path, current, task, link)
        assert paged and version == 1 and recent == (*history[-(task_history.PAGE_SIZE - 1):], task)

    workspace = folder / "agents"
    checked = []
    check = coordination.creation_root_sidecars_exist

    def observed(folder, key):
        checked.append(key)
        return check(folder, key)

    waits = []
    monkeypatch.setattr(coordination, "creation_root_sidecars_exist", observed)
    monkeypatch.setattr(agent_activity, "retire_terminal_creation_root",
                        lambda folder, tasks, selected: waits.append(selected.task_id) or True)
    agent_activity.close_task_creation_root(workspace, store.tasks, link)
    assert checked == [task] and not waits
    stamp = coordination._root_guard_path(workspace, task)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    agent_activity.close_task_creation_root(workspace, store.tasks, link)
    assert waits == [task]


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/ou_pagination"])
def test_append_reuses_checked_index_and_rejects_replacement(tmp_path, monkeypatch, owner):
    import os

    from agent_py_agent.agent.user_space.home_layout import home_paths

    for size in (1024, 10240):
        home = home_paths(tmp_path / str(size))
        path = home.global_index_active_tasks_jsonl
        path.parent.mkdir(parents=True, exist_ok=True)

        def ref(key):
            root = home.root / "owners" / owner / "runs" / "2026-01-01" / key
            return home_indexes.TaskIndexRef(owner, key, root, "done")

        with path.open("w") as rows:
            for n in range(size):
                print(json.dumps(home_indexes._task_payload(ref(str(n)))), file=rows)
        task = ref("current")
        before = path.stat().st_size
        stamps = []
        stamp = home_indexes._index_file_stamp

        def checked(filename):
            stamps.append(filename)
            return stamp(filename)

        with monkeypatch.context() as patch:
            patch.setattr(home_indexes, "_index_file_stamp", checked)
            home_indexes.register_task_ref(home, replace(task, status="active"))
            home_indexes.register_task_ref(home, task)
            assert len(stamps) == (4 if os.name == "nt" else 2)
            home_indexes.register_task_ref(home, task)

        with path.open("rb") as rows:
            rows.seek(before)
            assert [json.loads(line)["status"] for line in rows] == ["active", "done"]
        if os.name != "posix":
            continue
        append = home_indexes.append_private_jsonl_records_unlocked

        def swapped(target, records, *, sort_keys):
            observed = append(target, records, sort_keys=sort_keys)
            target.rename(target.with_name("retired"))
            target.touch()
            return observed

        with monkeypatch.context() as patch:
            patch.setattr(home_indexes, "append_private_jsonl_records_unlocked", swapped)
            with pytest.raises(OSError, match="INDEX_REPLACED_DURING_APPEND"):
                home_indexes.register_task_ref(home, replace(task, status="active"))
        home_indexes.register_task_ref(home, task)
        assert json.loads(path.read_bytes())["status"] == "done"
