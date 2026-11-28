"""验证协调者逐条提交已准备的旧运行库存。"""

import json
from functools import partial
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundCommitRefused,
    BackgroundShutdown,
    commit_transition_gate,
)
from agent_py_agent.agent.subagents.coordination import subagent_creation_guard
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.test_hc65_owner_capacity_migration import _write_flat_legacy_run
from agent_py_agent.tests.test_r3_owner_capacity_source import _legacy_source


@pytest.fixture
def home(tmp_path):
    return ensure_my_agent_home(tmp_path / "home")


def _service(source):
    manager = SimpleNamespace(workspace=source, creation_guard=partial(subagent_creation_guard, source))
    return SubAgentPersistenceService(manager, start_maintenance=False)


def _rows(index):
    with index.committed() as db:
        return db.execute("SELECT run_id,active,pending FROM runs ORDER BY run_id").fetchall()


class _CommitTrace:
    def __init__(self, index):
        self.index = index
        self.control = BackgroundShutdown()
        self.inside = False
        self.after = []
        self.before = self._state()

    def _state(self):
        return _rows(self.index), self.index.coverage()["complete"]

    def __call__(self, operation):
        assert self._state() == (self.after[-1] if self.after else self.before)
        def guarded():
            assert not self.inside
            self.inside = True
            try:
                result = operation()
                self.after.append(self._state())
                return result
            finally:
                self.inside = False

        with self.control.commit_scope():
            return commit_transition_gate(guarded, owner="local/main", watermark="prepared-run-index")


def test_prepared_flat_terminal_projection_and_completion_use_commit(home, monkeypatch):
    service = _service(_legacy_source(home))
    source = service.workspace / "legacy-run" / "task.json"
    row = json.loads(source.read_text(encoding="utf-8"))
    source.write_text(json.dumps({**row, "status": "DONE"}), encoding="utf-8")
    assert service.run_index.coverage()["inventory_ready"]
    assert _rows(service.run_index) == []
    commit = _CommitTrace(service.run_index)
    original_load = service.load
    reads = []

    def load(run_id):
        assert not commit.inside
        reads.append(run_id)
        return original_load(run_id)

    monkeypatch.setattr(service, "load", load)
    result = service.backfill_run_index(batch_size=1, commit=commit)

    assert reads == ["legacy-run"]
    assert result["complete"] and result["loaded"] == 1 and not result["errors"]
    assert commit.after
    assert commit.after[-1] == ([("legacy-run", 0, 0)], True)
    assert _rows(service.run_index) == [("legacy-run", 0, 0)]


@pytest.mark.parametrize("mutation", ["terminal-replace", "remove-source", "revoke-coordinator"])
def test_prepared_flat_revalidation_discards_stale_active_projection(home, monkeypatch, mutation):
    service = _service(_legacy_source(home))
    path = service.workspace / "legacy-run" / "task.json"
    commit = _CommitTrace(service.run_index)
    original_load = service.load
    prepared = []

    def load(run_id):
        assert not commit.inside
        task = original_load(run_id)
        if not prepared:
            assert task.status == "RUNNING"
            prepared.append(run_id)
            if mutation == "terminal-replace":
                row = json.loads(path.read_text(encoding="utf-8"))
                replacement = path.with_name("replacement.json")
                replacement.write_text(json.dumps({**row, "status": "DONE"}), encoding="utf-8")
                replacement.replace(path)
            elif mutation == "remove-source":
                path.unlink()
            else:
                commit.control.stop()
        return task

    monkeypatch.setattr(service, "load", load)
    if mutation == "revoke-coordinator":
        with pytest.raises(BackgroundCommitRefused):
            service.backfill_run_index(batch_size=1, commit=commit)
        assert not service.run_index.coverage()["complete"]
    else:
        service.backfill_run_index(batch_size=1, commit=commit)
    assert prepared == ["legacy-run"]
    assert all(not active for rows, _ in commit.after for _, active, _ in rows)
    assert all(not active for _, active, _ in _rows(service.run_index))
    if mutation == "terminal-replace":
        # 下一片重新读真实终态源，最终库存不能因首片失效而把此 run 当缺失。
        final = service.backfill_run_index(batch_size=1, commit=commit)
        assert final["complete"] and not final["errors"]
        assert _rows(service.run_index) == [("legacy-run", 0, 0)]


def test_c_keeps_cold_inventory_incomplete_after_one_bounded_batch(home, monkeypatch):
    project = home.owner_workspace_dir / "runtime" / "workspaces" / "preparation-required"
    for number in range(270):
        _write_flat_legacy_run(project, f"legacy-{number:03d}", "RUNNING")
    source = project / "subagents"
    index = SubagentRunIndex(source)
    with index.connect(write=True):
        pass
    service = _service(source)
    index = service.run_index
    before = index.coverage()
    assert not before["complete"] and not before["inventory_ready"]
    commit = _CommitTrace(index)
    original_load = service.load
    reads = []

    def no_full_inventory():
        pytest.fail("协调者不得调用整目录库存枚举")

    def load(run_id):
        assert not commit.inside
        reads.append(run_id)
        assert len(reads) <= 1
        return original_load(run_id)

    with monkeypatch.context() as guard:
        guard.setattr(index, "_inventory", no_full_inventory)
        guard.setattr(service, "load", load)
        count = 0
        for _ in range(20):
            report = service.backfill_run_index(batch_size=1, commit=commit)
            assert not report["complete"] and 0 <= report["loaded"] <= 1
            with index.committed() as db:
                updated = db.execute("SELECT count(*) FROM inventory").fetchone()[0]
            assert 0 <= updated - count <= 1
            count = updated
            if count:
                break
    assert count == 1 and not index.coverage()["complete"]
    assert len(_rows(index)) <= 1

    # 原独立维护入口仍能建立完整库存并索引真实旧运行。
    for _ in range(3):
        report = service.backfill_run_index(batch_size=256)
        assert not report["errors"]
        if report["complete"]:
            break
    assert report["complete"]
    assert _rows(index) == [(f"legacy-{number:03d}", 1, 0) for number in range(270)]


def test_c_rechecks_exact_pending_without_losing_unresolved_row(home, monkeypatch):
    service = _service(_legacy_source(home))
    index = service.run_index
    index.mark_pending("unresolved-run")
    before = index.coverage()
    assert before["inventory_ready"] and before["pending"] == 1 and not before["complete"]
    commit = _CommitTrace(index)
    original_load = service.load
    reads = []

    def no_full_inventory():
        pytest.fail("协调者不得为一条未决提交扫描全目录")

    def load(run_id):
        assert not commit.inside
        assert run_id in {"legacy-run", "unresolved-run"}
        reads.append(run_id)
        assert len(reads) <= 2
        return original_load(run_id)

    with monkeypatch.context() as guard:
        guard.setattr(index, "_inventory", no_full_inventory)
        guard.setattr(service, "load", load)
        report = service.backfill_run_index(batch_size=1, commit=commit)
    assert not report["complete"] and report["pending"] == 1
    assert ("unresolved-run", 1, 1) in _rows(index)
    assert not index.coverage()["complete"]


def test_c_recovers_only_one_pending_with_flat_canonical_evidence(home, monkeypatch):
    service = _service(_legacy_source(home))
    index = service.run_index
    path = service.workspace / "legacy-run" / "task.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**row, "status": "DONE"}), encoding="utf-8")
    index.mark_pending("legacy-run")
    index.mark_pending("unresolved-run")
    assert _rows(index) == [("legacy-run", 1, 1), ("unresolved-run", 1, 1)]
    commit = _CommitTrace(index)

    def no_full_inventory():
        pytest.fail("协调者只可点查当前批次的未决 ID")

    monkeypatch.setattr(index, "_inventory", no_full_inventory)
    report = service.backfill_run_index(batch_size=1, commit=commit)

    assert report["recovered"] == 1 and report["pending"] and not report["complete"]
    assert commit.after[-1] == ([("legacy-run", 0, 0), ("unresolved-run", 1, 1)], False)
    assert _rows(index) == [("legacy-run", 0, 0), ("unresolved-run", 1, 1)]


@pytest.mark.parametrize(
    ("case", "error_type"),
    [("missing", "FileNotFoundError"), ("symlink", "NoFollowPathError"), ("bad-json", "JSONDecodeError")],
)
def test_c_prepared_inventory_keeps_source_error_type_and_repairs_bad_json(home, case, error_type):
    service = _service(_legacy_source(home))
    index = service.run_index
    path = service.workspace / "legacy-run" / "task.json"
    original = path.read_bytes()
    if case == "missing":
        path.unlink()
    elif case == "symlink":
        target = path.with_name("external.json")
        path.rename(target)
        path.symlink_to(target)
    else:
        path.write_bytes(b"{")
    commit = _CommitTrace(index)

    report = service.backfill_run_index(batch_size=1, commit=commit)
    with index.committed() as db:
        done, recorded = db.execute(
            "SELECT done,error_type FROM inventory WHERE run_id=?", ("legacy-run",),
        ).fetchone()
    assert _rows(index) == []
    assert recorded == error_type
    if case == "bad-json":
        assert not done and not report["complete"]
        assert report["errors"] == [{"run_id": "legacy-run", "error_type": error_type}]
        path.write_bytes(original)
        report = service.backfill_run_index(batch_size=1, commit=commit)
        assert report["complete"] and not report["errors"]
        assert _rows(index) == [("legacy-run", 1, 0)]
    else:
        assert done and report["complete"] and not report["errors"]


def test_c_does_not_skip_repaired_link_using_stale_source_error(home):
    service = _service(_legacy_source(home))
    index = service.run_index
    path = service.workspace / "legacy-run" / "task.json"
    target = path.with_name("saved-task.json")
    path.rename(target)
    path.symlink_to(target)
    commit = _CommitTrace(index)
    repaired = []

    def replace_link_before_commit(operation):
        if not repaired:
            assert path.is_symlink()
            target.replace(path)
            repaired.append(True)
        return commit(operation)

    stale = service.backfill_run_index(batch_size=1, commit=replace_link_before_commit)
    assert repaired == [True]
    assert stale["loaded"] == 0 and not stale["complete"]
    assert _rows(index) == []
    with index.committed() as db:
        assert db.execute("SELECT done,error_type FROM inventory").fetchall() == [(0, "")]

    retry = service.backfill_run_index(batch_size=1, commit=commit)
    assert retry["complete"] and retry["loaded"] == 1
    assert _rows(index) == [("legacy-run", 1, 0)]


def test_c_rejects_canonical_link_before_loading_valid_flat_locator(home, monkeypatch):
    from agent_py_agent.agent.subagents.services.agent_run_state import (
        canonical_state_path_from_payload,
    )

    service = _service(_legacy_source(home))
    index = service.run_index
    locator = service.workspace / "legacy-run" / "task.json"
    payload = json.loads(locator.read_text(encoding="utf-8"))
    task_workspace = home.owner_workspace_dir / "legacy-task"
    run_workspace = task_workspace / "work" / "agents" / "legacy-run"
    run_workspace.mkdir(parents=True)
    payload.update(task_workspace_dir=str(task_workspace), agent_run_workspace_dir=str(run_workspace))
    locator.write_text(json.dumps(payload), encoding="utf-8")
    canonical = run_workspace / "canonical_state.json"
    target = task_workspace / "other-state.json"
    target.write_text(json.dumps(payload), encoding="utf-8")
    canonical.symlink_to(target)
    assert locator.is_file() and not locator.is_symlink()
    assert canonical_state_path_from_payload(payload) == canonical

    def reject_load(run_id):
        pytest.fail(f"规范状态链接被拒绝前不应读取正文：{run_id}")

    monkeypatch.setattr(service, "load", reject_load)
    commit = _CommitTrace(index)
    report = service.backfill_run_index(batch_size=1, commit=commit)

    assert report["complete"] and report["loaded"] == 0 and not report["errors"]
    assert commit.after[-1] == ([], True)
    assert _rows(index) == []
    with index.committed() as db:
        assert db.execute("SELECT done,error_type FROM inventory").fetchall() == [(1, "NoFollowPathError")]


def test_c_rejects_invalid_inventory_complete_bit_without_touching_source(home, monkeypatch):
    from agent_py_agent.agent.subagents.services.persistence.run_index import (
        SubagentRunIndexUnavailable,
    )

    service = _service(_legacy_source(home))
    index = service.run_index
    locator = service.workspace / "legacy-run" / "task.json"
    original = locator.read_bytes()
    with index.connect(write=True) as db:
        db.execute("UPDATE meta SET value=2 WHERE key='complete'")

    def reject_operation(*_args, **_kwargs):
        pytest.fail("库存完成位非法时不得加载正文或获得写入资格")

    monkeypatch.setattr(service, "load", reject_operation)
    with pytest.raises(SubagentRunIndexUnavailable):
        service.backfill_run_index(batch_size=1, commit=reject_operation)

    with index.committed() as db:
        assert db.execute("SELECT value FROM meta WHERE key='complete'").fetchone() == (2,)
        assert db.execute("SELECT done,error_type FROM inventory").fetchall() == [(0, "")]
    assert _rows(index) == []
    assert locator.read_bytes() == original
