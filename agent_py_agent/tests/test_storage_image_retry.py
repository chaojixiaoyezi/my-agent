"""正常导入后业务行可以继续前进；每张退源票仍须匹配同一代的已提交后像。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_storage_enabled import MAIN, _seed
from agent_py_agent.tests.test_storage_enabled import home as home

CHANGED = "RETIRE_MERGED_IMAGE_CHANGED"


def _payload(root, domain):
    return core.Snapshot(*state.read_snapshot(root, domain)).payload(domain)


def _path(root, domain):
    return root / domain.sources[0].pattern


def test_full_controller_resumes_after_maintenance_writes(home, monkeypatch):
    # 只让第一张退源票自然越过两秒期限。导入、票、清单、标记、游标和重试都走原入口。
    root = home / "owners" / MAIN
    for i in range(200):
        peer = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", f"example-{i:03d}"))
        _seed(peer.home_dir)
    agent = SimpleNamespace(home_paths=home_paths(home), config=AgentConfig())
    ctrl = loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=agent))
    ctrl._startup_started_at -= loops.STARTUP_GRACE_WINDOW_SECONDS + 1
    retire = state.retire_source
    delayed = []

    def once(owner, domain, **options):
        if owner == root and not delayed:
            delayed.append(domain.name)
            time.sleep(max(0., options["deadline_s"] - time.monotonic()) + .01)
        return retire(owner, domain, **options)

    monkeypatch.setattr(state, "retire_source", once)
    start = time.time()
    ctrl.tick(now=start)
    assert delayed == [core.MAINTENANCE.name]
    assert control.status(home)["domains"][delayed[0]]["reason"] == "RETIRE_BUDGET_EXHAUSTED"
    assert all(_path(root, domain).is_file() for domain in core.DOMAINS)
    revisions = [state.read_snapshot(root, domain)[0] for domain in core.DOMAINS]
    assert revisions[0] > 1, revisions
    ready = None
    changed = 0
    for tick in range(2, 22):
        ctrl.tick(now=start + (tick - 1) * 60)
        result = control.status(home)
        codes = [result["domains"][d.name]["reason"] for d in core.DOMAINS]
        changed += CHANGED in codes
        if ready is None and codes == ["ready"] * 3:
            ready = tick
        activated = result["counts"]["feishu"]["activated"]
        if activated:
            break
    print("first revisions, tick, changed, ready, Feishu:", revisions, tick, changed, ready, activated)
    assert ready == 2 and activated and tick == 3, (revisions, tick, changed, ready, activated, codes)
    assert all(not _path(root, domain).exists() for domain in core.DOMAINS)
    assert _payload(root, core.MAINTENANCE)["maintenance_epoch"] >= 1


@pytest.mark.parametrize("domain", core.DOMAINS, ids=lambda d: d.name)
def test_committed_write_after_proof_retries_from_source_and_current_rows(home, monkeypatch, domain):
    root = home / "owners" / MAIN
    path = _path(root, domain)
    original = path.read_bytes()
    proofs = []
    retire = state.retire_source

    def race(owner, target, **options):
        if owner == root and target is domain:
            proofs.append(options["proof"])
            if len(proofs) == 1:
                with core.writer(path, domain) as current:
                    assert current.moved
                    current.update(lambda doc: {"after_import": 1})
        return retire(owner, target, **options)

    monkeypatch.setattr(state, "retire_source", race)
    activation.Activation(home).tick()
    status = control.status(home)["domains"][domain.name]
    assert status["reason"] == CHANGED and path.read_bytes() == original
    assert status["state"] == "dormant" and "等待核对" not in status["message"]
    assert _payload(root, domain) == {"after_import": 1}
    # 新控制器，不送脏通知；必须让持久队列重取同源新票，不倒灌已由业务删除的字段。
    activation.Activation(home).tick()
    assert len(proofs) == 2 and proofs[0].binding() == proofs[1].binding()
    assert control.status(home)["domains"][domain.name]["reason"] == "ready"
    assert not path.exists() and _payload(root, domain) == {"after_import": 1}


def test_original_writer_cannot_be_hidden_by_new_row_writes(home):
    root = home / "owners" / MAIN
    domain = core.MAINTENANCE
    path = _path(root, domain)
    assert activation._raised(root) is False
    from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation

    assert raise_storage_generation(root / "runtime.db")
    assert state.activate(root, domain, ready=True).changed
    proof = control.ENABLED[0].proof_for(root, domain, None)
    with core.writer(path, domain):
        prior = maintenance._read_fts_maintenance_state(path)
        assert maintenance._write_local_fts_projection(path, prior, {"cursor": "new", "next_at": 3}).ran
    json_io.write_private_json_file_atomic(path, {"example": "旧版新写"})
    result = state.retire_source(root, domain, ready=True, proof=proof, deadline_s=time.monotonic() + 10)
    assert result.state == "RETIRE_SOURCE_CHANGED" and path.is_file()
    with pytest.raises(state.OwnerStateError, match="RETIRE_SOURCE_CHANGED"):
        control.ENABLED[0].proof_for(root, domain, None)
    with pytest.raises(core.CoreConflict):
        state.activate(root, domain, ready=True)
    assert path.is_file() and _payload(root, domain)["example"] == "来源"


def test_later_write_does_not_certify_an_older_unwitnessed_image(home):
    from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation

    root = home / "owners" / MAIN
    domain = core.CURSOR
    path = _path(root, domain)
    original = path.read_bytes()
    assert raise_storage_generation(root / "runtime.db")
    assert state.activate(root, domain, ready=True).changed
    revision, _, epoch = state.read_snapshot(root, domain)
    # 旧写者只有逐行 CAS，不携整幅业务前后像。新写者不能从该断点补造连续凭据。
    state.write_rows(root, domain, [state.Row('["legacy"]', 0, b"1")],
                     expected_rev=revision, expected_epoch=epoch, ready=True)
    with core.writer(path, domain) as current:
        current.update(lambda doc: {**doc, "later": 2})
    peer = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", "example"))
    _seed(peer.home_dir)
    runner = activation.Activation(home)
    for _ in range(12):
        runner.tick()
        if runner.idle:
            break
    report = control.status(home)
    result = report["domains"][domain.name]
    assert report["counts"]["feishu"]["activated"] == 1, result
    assert report["counts"]["local"] == {"activated": 0, "dormant": 1, "failed": 0}
    assert result["state"] == "dormant" and result["reason"] == "RETIRE_SOURCE_KEPT"
    assert "保留原件" in result["message"] and "无需操作" in result["message"]
    assert all(report["domains"][d.name]["reason"] == "ready" for d in core.DOMAINS if d is not domain)
    assert runner.idle
    # 控制层留源并非给断链补签。底层再次按真实凭据退源仍须拒绝。
    proof = control.ENABLED[0].proof_for(root, domain, None)
    denied = state.retire_source(root, domain, ready=True, proof=proof, deadline_s=time.monotonic()+10)
    assert denied.state == "RETIRE_MERGED_IMAGE_UNVERIFIED"
    assert path.read_bytes() == original
    assert _payload(root, domain) == {"example": "来源", "legacy": 1, "later": 2}
