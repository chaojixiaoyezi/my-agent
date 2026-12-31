"""存储维护隔一拍再核实同一事实，不应把相同进度重新落盘。"""
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control


def test_the_log_names_the_process_that_keeps_the_storage_waiting(tmp_path, monkeypatch, caplog):
    running = activation.Activation(tmp_path)
    monkeypatch.setattr(activation, "current_layout", object)
    seen = activation.fence.FenceResult
    for result in (seen("inventory_gap", unclear=(41,)), seen("inventory_gap", unclear=(41,)),
                   seen("unattributed", unattributed=((42, 7),)), seen("ready")):
        monkeypatch.setattr(activation, "discover", lambda layout, result=result: result)
        running._not_before = 0
        running.tick()
    assert [record.getMessage() for record in caplog.records if "STORAGE_ACTIVATION_WAITING" in record.msg] == [
        "STORAGE_ACTIVATION_WAITING reason=inventory_gap pids=[41]",
        "STORAGE_ACTIVATION_WAITING reason=unattributed pids=[42]"]


@pytest.mark.parametrize("size", [45_000, 450_000])
def test_progress_on_repeated_fence(tmp_path, monkeypatch, size):
    with control.ledger(tmp_path) as db, db:
        db.execute("""WITH RECURSIVE ids(i) AS (VALUES (1) UNION ALL SELECT i+1 FROM ids WHERE i<?)
                      INSERT INTO results SELECT 'providers/feishu/users/old-'||i, 'feishu','dormant','idle'
                      FROM ids""", (size,))
        db.execute("INSERT INTO totals VALUES('feishu','dormant',?)", (size,))
    original = control.ledger
    counts = []

    @contextmanager
    def observed(home):
        with original(home) as db:
            before = db.total_changes
            yield db
            counts.append(db.total_changes - before)

    monkeypatch.setattr(control, "ledger", observed)
    monkeypatch.setattr(activation, "current_layout", object)
    for status in ("inventory_gap", "inventory_gap", "visibility_unknown"):
        monkeypatch.setattr(activation, "discover", lambda layout, code=status: activation.fence.FenceResult(code))
        activation.Activation(tmp_path).tick()
        with control.snapshot(tmp_path) as db:
            assert control.read(db, "progress")["discovery"] == status
    owner_writes = []
    with original(tmp_path) as db, db:
        for owner in ("local/main", "providers/feishu/users/old-1"):
            control.record(db, owner, "idle", {"domain": "idle"})
            before = db.total_changes
            control.record(db, owner, "idle", {"domain": "idle"})
            owner_writes.append(db.total_changes - before)
            control.record(db, owner, "idle", {"domain": "ready"})
            assert control.read(db, "domains:" + owner) == {"domain": "ready"}
            activation._record(db, owner, "busy", {}, {})
            activation._record(db, owner, "busy", {}, {})
            assert db.execute("SELECT delay FROM owner_rechecks WHERE owner=?", (owner,)).fetchone() == (2,)
            control.record(db, owner, "ready", {})
            assert db.execute("SELECT 1 FROM owner_rechecks WHERE owner=?", (owner,)).fetchone() is None
            assert db.execute("SELECT outcome FROM results WHERE owner=?", (owner,)).fetchone() == ("activated",)
    print(size, counts, owner_writes)
    assert counts == [1, 0, 1]
    assert owner_writes == [0, 0]
