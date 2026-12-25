"""60-TUI P1-5/0.5 回归：孤儿复活预算/退避/隔离、模型档案不可用的持久阻断、派工 CLI 捕获 ModelProfileError、
重复 inactive attempt 结果标记放弃。

现场：6 个绑定已停用档案的 run 被反复拉起 32–63 次；7 分钟 255 次派工，122 次 ModelProfileError profile_disabled。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep as sweep
from agent_py_agent.agent.agent_core.orchestration.dispatch import orphan_revive_ledger as ledger
from agent_py_agent.agent.settings import model_profiles
from agent_py_agent.agent.settings.model_provider_schema import ModelProfileError
from agent_py_agent.agent.subagents.services import runner_result_service as results
from agent_py_agent.cli import _dispatch


def test_backoff_then_quarantine_within_one_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger.random, "uniform", lambda low, high: 1.0)
    allowed, skipped = ledger.gate_revivals(tmp_path, ["r1"], generation="g1", now=1000.0)
    assert allowed == ["r1"] and skipped == {}
    ledger.record_revivals(tmp_path, ["r1"], generation="g1", now=1000.0)
    assert ledger.gate_revivals(tmp_path, ["r1"], generation="g1", now=1059.0) == ([], {"r1": "backoff"})
    assert ledger.gate_revivals(tmp_path, ["r1"], generation="g1", now=1061.0) == (["r1"], {})
    now = 1061.0
    for _ in range(ledger.ORPHAN_REVIVE_BUDGET_COUNT - 1):
        ledger.record_revivals(tmp_path, ["r1"], generation="g1", now=now)
        now += ledger.ORPHAN_REVIVE_BACKOFF_MAX_SECONDS + 1
    assert ledger.gate_revivals(tmp_path, ["r1"], generation="g1", now=now) == ([], {"r1": "quarantined"})
    # 模型目录一变即重置预算。
    assert ledger.gate_revivals(tmp_path, ["r1"], generation="g2", now=now) == (["r1"], {})


def test_backoff_doubles_and_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger.random, "uniform", lambda low, high: 1.0)
    delays = []
    now = 0.0
    for _ in range(ledger.ORPHAN_REVIVE_BUDGET_COUNT - 1):
        ledger.record_revivals(tmp_path, ["r1"], generation="g", now=now)
        entry = ledger._load(ledger.revive_ledger_path(tmp_path))["r1"]
        delays.append(entry["next_at"] - now)
        now = entry["next_at"]
    assert delays[:4] == [60.0, 120.0, 240.0, 480.0]
    assert max(delays) == ledger.ORPHAN_REVIVE_BACKOFF_MAX_SECONDS


def test_blocked_until_catalog_generation_changes(tmp_path):
    ledger.record_blocked(tmp_path, ["r1", "r2"], reason="profile_disabled", generation="g1", now=5.0)
    assert ledger.gate_revivals(tmp_path, ["r1", "r2", "r3"], generation="g1", now=10_000.0) == (
        ["r3"], {"r1": "blocked", "r2": "blocked"})
    assert ledger.gate_revivals(tmp_path, ["r1"], generation="g2", now=10_000.0) == (["r1"], {})


def test_corrupt_ledger_degrades_to_allow(tmp_path):
    ledger.revive_ledger_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert ledger.gate_revivals(tmp_path, ["r1"], generation="g", now=1.0) == (["r1"], {})
    ledger.record_revivals(tmp_path, ["r1"], generation="g", now=1.0)
    assert ledger.gate_revivals(tmp_path, ["r1"], generation="g", now=2.0)[1] == {"r1": "backoff"}


def test_sweep_gate_filters_blocked_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(model_profiles, "model_catalog_generation", lambda home: "gen-a")
    ledger.record_blocked(tmp_path, ["bad"], reason="profile_disabled", generation="gen-a")
    agent = SimpleNamespace(home_paths=object())
    manager = SimpleNamespace(workspace=tmp_path)
    tasks = [SimpleNamespace(id="bad"), SimpleNamespace(id="good")]
    kept, counts, generation, bindings = sweep._gate_orphan_revivals(agent, manager, tasks)
    assert [task.id for task in kept] == ["good"] and counts == {"blocked": 1} and generation == "gen-a"
    assert bindings == {}
    sweep._record_orphan_revivals(manager, ["good"], generation, bindings)
    kept, counts, _generation, _bindings = sweep._gate_orphan_revivals(agent, manager, tasks)
    assert kept == [] and counts == {"blocked": 1, "backoff": 1}


def test_sweep_gate_fails_open_when_generation_unavailable(tmp_path, monkeypatch):
    def broken(home):
        raise ModelProfileError("no identity")

    monkeypatch.setattr(model_profiles, "model_catalog_generation", broken)
    tasks = [SimpleNamespace(id="x")]
    kept, counts, generation, bindings = sweep._gate_orphan_revivals(SimpleNamespace(home_paths=None),
                                                                     SimpleNamespace(workspace=tmp_path), tasks)
    assert kept == tasks and counts == {} and generation == "" and bindings == {}


class _Threads:
    def __init__(self):
        self.rows = {}

    def load(self, thread_id):
        return self.rows.get(thread_id)


def _bound_manager(tmp_path, runs):
    threads = _Threads()
    for run_id, (profile_id, revision) in runs.items():
        threads.rows["th-" + run_id] = SimpleNamespace(model_profile_id=profile_id, model_selection_revision=revision)
    tasks = {run_id: SimpleNamespace(id=run_id, agent_thread_id="th-" + run_id) for run_id in runs}
    manager = SimpleNamespace(workspace=tmp_path, conversation_store=SimpleNamespace(threads=threads),
                              load=lambda run_id: tasks[run_id])
    return manager, threads, tasks


def test_unchanged_disabled_profile_is_never_relaunched_until_rebind_or_catalog_change(tmp_path, monkeypatch):
    # 回放：run 绑定的档案已停用。首次派工在子进程里抛 ModelProfileError 并经派工 CLI 记阻断；
    #   此后目录与绑定都不变时，无论扫描多少拍都零重拉；显式改绑（修订号推进）或目录变化后各放行一次。
    catalog = {"generation": "cat-1"}
    monkeypatch.setattr(model_profiles, "model_catalog_generation", lambda home: catalog["generation"])
    manager, threads, tasks = _bound_manager(tmp_path, {"bad": ("disabled-profile", 3), "ok": ("live", 1)})
    agent = SimpleNamespace(home_paths=object(), subagents=manager)
    _dispatch._record_profile_block(agent, SimpleNamespace(run_ids=["bad"]),
                                    ModelProfileError("停用", reason="profile_disabled"))
    relaunches = []
    for _beat in range(50):
        kept, counts, generation, bindings = sweep._gate_orphan_revivals(agent, manager, [tasks["bad"]])
        relaunches.extend(task.id for task in kept)
        assert counts == {"blocked": 1}
    assert relaunches == []
    # 显式改绑：同一档案目录，线程选择修订号推进到新档案。
    threads.rows["th-bad"] = SimpleNamespace(model_profile_id="live", model_selection_revision=4)
    kept, counts, generation, bindings = sweep._gate_orphan_revivals(agent, manager, [tasks["bad"]])
    assert [task.id for task in kept] == ["bad"] and counts == {}
    assert bindings == {"bad": "live:4"}
    # 改绑后再次确认不可用（仍记阻断）；目录变化后再放行。
    _dispatch._record_profile_block(agent, SimpleNamespace(run_ids=["bad"]),
                                    ModelProfileError("停用", reason="profile_disabled"))
    assert sweep._gate_orphan_revivals(agent, manager, [tasks["bad"]])[1] == {"blocked": 1}
    catalog["generation"] = "cat-2"
    assert [task.id for task in sweep._gate_orphan_revivals(agent, manager, [tasks["bad"]])[0]] == ["bad"]


def test_binding_reader_fails_open_per_run(tmp_path):
    manager, threads, tasks = _bound_manager(tmp_path, {"a": ("p", 1)})

    class _Broken:
        def load(self, thread_id):
            raise OSError("unreadable")

    missing = SimpleNamespace(id="b", agent_thread_id="th-missing")
    no_thread = SimpleNamespace(id="c", agent_thread_id="")
    assert ledger.run_model_bindings(manager, [tasks["a"], missing, no_thread]) == {"a": "p:1"}
    broken = SimpleNamespace(conversation_store=SimpleNamespace(threads=_Broken()))
    assert ledger.run_model_bindings(broken, [tasks["a"]]) == {}
    assert ledger.run_model_bindings(SimpleNamespace(), [tasks["a"]]) == {}


def test_dispatch_cli_catches_model_profile_error_and_blocks_runs(tmp_path, monkeypatch, capsys):
    launches = []

    class _Agent:
        capability_config_path = ""
        subagents = SimpleNamespace(workspace=tmp_path)
        home_paths = object()
        tools = None

        def dispatch_subagents(self, *args, **kwargs):
            raise ModelProfileError("这个模型未启用。", reason="profile_disabled")

    options = SimpleNamespace(start_runners=False, mutate_state=True, planner=True, watch=False, run_ids=["run-1"])
    monkeypatch.setattr(_dispatch, "_expected_attempt_ids", lambda args: {})
    monkeypatch.setattr(_dispatch, "_subagents_dispatch_options", lambda args: options)
    monkeypatch.setattr(_dispatch, "make_agent", lambda args: _Agent())
    monkeypatch.setattr(_dispatch, "load_capability_config", lambda path: {})
    monkeypatch.setattr(_dispatch, "make_capability_router", lambda *a: None)
    monkeypatch.setattr(_dispatch, "_dispatch_params", lambda options: {})
    monkeypatch.setattr(_dispatch, "mark_background_launch",
                        lambda agent, opts, update: launches.append(update) or SimpleNamespace(ok=True))
    monkeypatch.setattr(model_profiles, "model_catalog_generation", lambda home: "gen-z")
    args = SimpleNamespace(capability_config="cap.json", skill_dir=None)
    assert _dispatch.cmd_subagents_dispatch(args) == 3
    assert [getattr(update, "status", None) for update in launches][-1] == "failed"
    assert "model_profile_unavailable:profile_disabled" in str(launches[-1])
    assert ledger.gate_revivals(tmp_path, ["run-1"], generation="gen-z")[1] == {"run-1": "blocked"}
    assert "profile_disabled" in capsys.readouterr().err


class _Manager:
    runtime_db = None  # 显式无库的文件模式，和真实管理器同名

    def __init__(self, task):
        self.task, self.mutations = task, 0

    def mutate(self, run_id, reducer):
        self.mutations += 1
        reducer(self.task)
        return self.task


def _task(**overrides):
    values = {"id": "r1", "status": "PLANNING", "takeover_by": None, "runner_active_attempt_id": "",
              "runner_abandoned_attempt_ids": []}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_inactive_duplicate_attempt_is_marked_abandoned_once():
    task = _task()
    manager = _Manager(task)
    params = SimpleNamespace(attempt_id="att-9", dry_run=False)
    results._abandon_inactive_duplicate_attempt(manager, task, params)
    results._abandon_inactive_duplicate_attempt(manager, task, params)
    assert task.runner_abandoned_attempt_ids == ["att-9"] and manager.mutations == 1


@pytest.mark.parametrize("overrides,params", [
    ({"runner_active_attempt_id": "att-live"}, {"attempt_id": "att-9", "dry_run": False}),
    ({"status": "TAKEN_OVER"}, {"attempt_id": "att-9", "dry_run": False}),
    ({}, {"attempt_id": "", "dry_run": False}),
    ({}, {"attempt_id": "att-9", "dry_run": True}),
])
def test_other_stale_results_do_not_touch_the_run(overrides, params):
    task = _task(**overrides)
    manager = _Manager(task)
    results._abandon_inactive_duplicate_attempt(manager, task, SimpleNamespace(**params))
    assert task.runner_abandoned_attempt_ids == [] and manager.mutations == 0


def test_model_catalog_generation_changes_with_catalog(tmp_path, monkeypatch):
    files = {name: tmp_path / name for name in ("own.json", "admin.json", "shared.json")}
    monkeypatch.setattr(model_profiles, "model_profiles_path", lambda home: files["own.json"])
    import agent_py_agent.agent.settings.shared_model_catalog as shared
    monkeypatch.setattr(shared, "_admin_profiles_path", lambda home: files["admin.json"])
    monkeypatch.setattr(shared, "shared_catalog_path", lambda home: files["shared.json"])
    first = model_profiles.model_catalog_generation(object())
    assert model_profiles.model_catalog_generation(object()) == first
    files["own.json"].write_text("{}", encoding="utf-8")
    assert model_profiles.model_catalog_generation(object()) != first
