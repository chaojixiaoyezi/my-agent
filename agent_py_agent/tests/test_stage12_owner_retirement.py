from test_hotfix_20261203_w2_retire import _tick, _world

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.gateway_parts import owner_retention


def test_regular_kept_owner_rechecks_after_shared_cooldown(tmp_path, monkeypatch):
    supervisor, pool, managed, _, _, clock = _world(tmp_path, monkeypatch, ordinary=1, managed=1)
    checked = []
    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness",
                        lambda home, **_kwargs: checked.append(home.name) or owner_wake_discovery.OwnerRetirementState.PRESENT)
    try:
        clock.now = 200
        _tick(supervisor)
        maintenance = supervisor._owner_retire_maintenance
        maintenance.future.result(timeout=5)
        _tick(supervisor)
        maintenance.future.result(timeout=5)
        _tick(supervisor)

        clock.now += owner_retention._OWNER_RETIRE_PERIOD_SECONDS
        _tick(supervisor)
        assert maintenance.future is None
        assert checked == ["ordinary-0", "managed-0"]

        clock.now = 200 + owner_retention.OWNER_MEMORY_PRESSURE_RECHECK_SECONDS
        _tick(supervisor)
        maintenance.future.result(timeout=5)
        assert checked == ["ordinary-0", "managed-0", "ordinary-0", "managed-0"]
        assert pool.active_count() == managed.gauges()["cached"] == 1
    finally:
        owner_retention.shutdown_owner_retirement(supervisor)


def test_readiness_reads_native_active_runtime_without_tree_walk(tmp_path, monkeypatch):
    home = tmp_path
    database = home / "runtime.db"
    repo = owner_wake_discovery.RuntimeRepository(database)
    run = repo.create_task_run(task_id="task-stage12")
    (home / "tasks").mkdir()
    (home / "runs").mkdir()
    original_scandir = owner_wake_discovery.os.scandir

    def guard_scandir(path):
        assert path not in {home / "runs", home / "tasks"}
        return original_scandir(path)

    def forbid_reconcile(*args, **kwargs):
        raise AssertionError("retirement must not reconcile a task")

    monkeypatch.setattr(owner_wake_discovery.os, "scandir", guard_scandir)
    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids", forbid_reconcile)
    assert owner_wake_discovery.owner_retirement_readiness(home) is owner_wake_discovery.OwnerRetirementState.PRESENT
    assert repo.get_task_run(run["task_run_id"])["closed_at"] == 0


def test_legacy_records_must_receive_complete_valid_readiness_proof(tmp_path, monkeypatch):
    roots = tmp_path / "data" / "conversations"
    links = roots / "tasks"
    links.mkdir(parents=True)
    link = links / "legacy.json"
    readiness = owner_wake_discovery.owner_retirement_readiness
    states = owner_wake_discovery.OwnerRetirementState
    assert readiness(tmp_path) is states.SETTLED
    link.write_text('{"task_id":"legacy","status":"active"}', encoding="utf-8")
    assert readiness(tmp_path) is states.PRESENT
    link.write_text('{"task_id":"legacy","status":"done"}', encoding="utf-8")
    assert readiness(tmp_path) is states.SETTLED
    link.write_text('{"task_id":"mismatch","status":"done"}', encoding="utf-8")
    assert readiness(tmp_path) is states.UNKNOWN
    link.unlink()

    read = owner_wake_discovery._RetirementRead
    monkeypatch.setattr(owner_wake_discovery, "_RetirementRead", lambda deadline: read(deadline, entries=0))
    link.write_text('{"task_id":"legacy","status":"done"}', encoding="utf-8")
    assert readiness(tmp_path) is states.UNKNOWN


def test_concurrent_wake_publication_invalidates_settled_read(tmp_path, monkeypatch):
    wake_queue = tmp_path / "conversations" / "wake_queue" / "urgent"
    wake_queue.mkdir(parents=True)

    def publish_during_probe(*_args):
        (wake_queue / "source.json").write_text('{"wake_signal_id":"new"}', encoding="utf-8")
        return False

    monkeypatch.setattr(owner_wake_discovery, "_retirement_scheduler_present", publish_during_probe)
    assert (owner_wake_discovery.owner_retirement_readiness(tmp_path)
            is owner_wake_discovery.OwnerRetirementState.UNKNOWN)


def test_expired_retirement_deadline_preserves_owner(tmp_path):
    assert (owner_wake_discovery.owner_retirement_readiness(tmp_path, deadline=0)
            is owner_wake_discovery.OwnerRetirementState.UNKNOWN)


def test_readiness_page_resumes_unexamined_candidates_after_budget(tmp_path, monkeypatch):
    supervisor, _, _, _, _, clock = _world(tmp_path, monkeypatch, ordinary=3)
    checked = []

    def observe(home, *, deadline, **_kwargs):
        checked.append(home.name)
        clock.now = deadline
        return owner_wake_discovery.OwnerRetirementState.UNKNOWN

    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", observe)
    try:
        clock.now = 200
        for name in ("ordinary-0", "ordinary-1", "ordinary-2"):
            _tick(supervisor)
            maintenance = supervisor._owner_retire_maintenance
            maintenance.future.result(timeout=5)
            assert checked[-1] == name
            _tick(supervisor)
            clock.now = maintenance.future.result(timeout=5) + owner_retention._OWNER_RETIRE_PERIOD_SECONDS
        assert checked == ["ordinary-0", "ordinary-1", "ordinary-2"]
    finally:
        owner_retention.shutdown_owner_retirement(supervisor)
