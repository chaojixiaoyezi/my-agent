"""K2a scheduling receipts are not authority. The page recorder never opens a store."""
from __future__ import annotations

from itertools import groupby
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_migration as activity
from agent_py_agent.cli import gateway_loops as gateway

MAIN = "local/main"
FEISHU = "providers/feishu/users/toy"
THIRD = "providers/feishu/users/third"


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


class Notice:
    """An actual ordinary deadline can interrupt a wait; no hidden extra timer."""
    def __init__(self, clock, *, end=120.0, notices=()):
        self.clock = clock
        self.end = end
        self.notices = list(notices)
        self.stopped = False
        self.noticed = False
        self.waits = []
        self.arrival = None

    def is_set(self):
        return self.stopped or self.noticed

    def clear(self):
        self.noticed = False

    def wait(self, seconds):
        self.waits.append(seconds)
        if self.is_set():
            return True
        target = self.clock.now + seconds
        if self.notices and self.notices[0] <= target:
            self.clock.now = self.notices.pop(0)
            self.noticed = True
            return True
        self.clock.now = min(target, self.end)
        self.stopped = self.clock.now >= self.end
        if self.arrival:
            self.arrival(self.clock.now)
        return self.is_set()


def _run(tmp, monkeypatch, *, stock, end=120.0, notices=(), on_wait=None, on_page=None, hinted=False):
    clock = Clock()
    monkeypatch.setattr(gateway, "time", clock)
    monkeypatch.setattr(activation, "time", clock)
    lane = activation.Activation(tmp)
    notice = Notice(clock, end=end, notices=notices)
    notice.arrival = on_wait
    regular, fast = [], []
    def received(owner, more):
        # On the base the regular pass has no short-page receipt consumer.
        if note := getattr(lane, "_note_k2a", None):
            code = "more" if more else "ready"
            note(owner, code, code, SimpleNamespace(retirement_stock=more))
    def pages(owners, still_idle):
        for owner in owners:
            if not still_idle():
                break
            fast.append((clock.now, owner))
            if on_page:
                on_page(owner, clock)
            stock[owner] -= 1
            received(owner, bool(stock[owner]))
    lane._catchup_pages = pages
    ctrl = gateway._GatewayOwnerMaintenanceController.__new__(gateway._GatewayOwnerMaintenanceController)
    ctrl.interval = 60.0
    ctrl._storage_pass = lane
    ctrl._maintenance_pages_left = 0
    ctrl._maintenance_rechecks = set()
    def ordinary():
        regular.append(clock.now)
        for owner, count in stock.items():
            if count:
                stock[owner] -= 1
                received(owner, bool(stock[owner]))
    ctrl.tick = ordinary
    if hinted:
        stop = SimpleNamespace(is_set=lambda: notice.stopped)
        ctrl._wake_hints = SimpleNamespace(_closed_event=stop, _scheduler_changes=0, backstop=60.0,
                                           _continuation_share=0.0, note_maintenance_tick=lambda *args: None)
        ctrl._hint_kind = "maintenance"
        ctrl._wake_event = notice
        ctrl._refresh_base_deadline = False
        ctrl._startup_started_at = -1000.
        ctrl._publish_scheduler_history_continuation = lambda hints: None
    else:
        stop = notice
    gateway._run_hinted_controller(ctrl, stop, gateway._LoopSite("maintenance", "test.tick", "test", 60.0))
    return regular, fast, notice


@pytest.mark.parametrize("owner", [MAIN, FEISHU])
@pytest.mark.parametrize("hinted", [False, True])
def test_confirmed_stock_gets_only_short_steps_between_ordinary_ticks(tmp_path, monkeypatch, owner, hinted):
    regular, fast, _ = _run(tmp_path, monkeypatch, stock={owner: 4}, hinted=hinted)
    assert regular == [0, 60]
    assert fast == [(10, owner), (20, owner), (30, owner)]


def test_two_slots_rotate_ordinary_fifo_not_replaced(tmp_path, monkeypatch):
    regular, fast, _ = _run(tmp_path, monkeypatch, stock={MAIN: 20, FEISHU: 20, THIRD: 20})
    assert regular == [0, 60]
    rounds = [(when, [owner for _, owner in group]) for when, group in groupby(fast, key=lambda r: r[0])]
    assert rounds[:3] == [(10, [MAIN, FEISHU]), (20, [THIRD, MAIN]), (30, [FEISHU, THIRD])]
    assert all(len(set(owners)) == len(owners) <= 2 for _, owners in rounds)
    assert 60 not in [when for when, _ in rounds]


def test_global_foreground_pauses_all_and_resumes_next_slot(tmp_path, monkeypatch):
    active = [False]
    def activity_at(when):
        if when == 10 and not active[0]:
            activity.note_foreground_start()
            active[0] = True
        if when == 30 and active[0]:
            activity.note_foreground_end()
            active[0] = False
    try:
        _, fast, _ = _run(tmp_path, monkeypatch, stock={MAIN: 3, FEISHU: 3}, on_wait=activity_at)
    finally:
        if active[0]:
            activity.note_foreground_end()
    assert fast == [(30, MAIN), (30, FEISHU), (40, MAIN), (40, FEISHU)]


def test_arrival_inside_first_page_prevents_other_owner_in_same_window(tmp_path, monkeypatch):
    def interrupt_first(owner, clock):
        if clock.now == 10 and owner == MAIN:
            with activity.foreground_activity():
                pass
    _, fast, _ = _run(tmp_path, monkeypatch, stock={MAIN: 2, FEISHU: 2}, on_page=interrupt_first)
    assert fast == [(10, MAIN), (20, FEISHU)]


def test_normal_hint_preempts_a_short_wait(tmp_path, monkeypatch):
    regular, fast, _ = _run(tmp_path, monkeypatch, stock={MAIN: 4}, end=72, notices=[7], hinted=True)
    assert regular == [0, 7, 67]
    assert fast == [(17, MAIN), (27, MAIN)]


@pytest.mark.parametrize("hinted", [False, True])
def test_no_stock_keeps_original_minute_wait_without_extra_probe(tmp_path, monkeypatch, hinted):
    regular, fast, notice = _run(tmp_path, monkeypatch, stock={MAIN: 1, FEISHU: 0}, hinted=hinted)
    assert regular == [0, 60] and fast == []
    assert notice.waits == [60, 60]


def test_only_a_retired_body_plus_more_schedules_a_visit(tmp_path):
    lane = activation.Activation(tmp_path)
    from agent_py_agent.agent.user_space.local_store_short_body import _WorkspacePlan
    plan = _WorkspacePlan()
    note = getattr(lane, "_note_k2a", None)
    record = getattr(plan, "note_retirement_page", None)
    assert callable(note) and callable(record)
    for code, left, count, expected in (("more", False, 1, True), ("complete", True, 1, True),
                                        ("more", False, 0, False), ("complete", False, 1, False),
                                        ("yielded", True, 1, False), ("references_pending", True, 0, False)):
        record({"state": code, "counts": {"retired": count}}, left)
        note(MAIN, "more", "more", plan)
        assert (lane.catchup_at is not None) == expected
    record({"state": "more", "counts": {"retired": 2}}, False)
    note(MAIN, "more", "LOCAL_STORE_PROJECTION_PENDING", plan)
    assert lane.catchup_at is None
    note(MAIN, "busy", "more", plan)
    assert lane.catchup_at is None


def test_a_receipt_cannot_create_a_store_or_ledger(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(activation, "time", clock)
    lane = activation.Activation(tmp_path)
    # Even with a scheduler hint, an absent control ledger cannot admit anything.
    note = getattr(lane, "_note_k2a", None)
    if note:
        note(MAIN, "more", "more", SimpleNamespace(retirement_stock=True))
        clock.now = 10
        lane.catchup_tick(lambda: True)
        assert lane.catchup_at is None
    assert not list(tmp_path.iterdir())


def test_fast_visits_never_age_a_held_siblings_minute_backoff(tmp_path):
    from agent_py_agent.agent.user_space.local_store_short_body import WorkspacePass, _WorkspacePlan

    plan = _WorkspacePlan(visit=4, recheck_at=12)
    fast = WorkspacePass(plan=plan)
    fast.catchup_idle = lambda: True  # time signal only; no workspace or release in this test
    for _ in range(6):
        assert fast.check(tmp_path) == "LOCAL_STORE_ACTIVATION_HELD"
    assert plan.visit == 4
    ordinary = WorkspacePass(plan=plan)
    assert ordinary.check(tmp_path) == "LOCAL_STORE_ACTIVATION_HELD"
    assert plan.visit == 5


def test_positive_scheduler_receipts_do_not_consume_the_ordinary_queue(tmp_path):
    from agent_py_agent.agent.user_space import storage_control as control

    lane = activation.Activation(tmp_path)
    short = activation.state.LOCAL_STORE_SHORT_BODY.name
    progress = {"main_checked": True, "cycle_generation": 3,
                "domains": [[d.name, d.layout_version] for d in control.domains()]}
    with control.ledger(tmp_path) as db, db:
        control.write(db, "progress", progress)
        for owner in (MAIN, FEISHU):
            control.record(db, owner, "more", {short: "more"})
            db.execute("INSERT INTO queue VALUES(?,?)", (owner, "{}"))
    def readback():
        with control.snapshot(tmp_path) as db:
            return (db.execute("SELECT rowid,owner,proofs FROM queue ORDER BY rowid").fetchall(),
                    control.read(db, "progress"), db.execute("SELECT * FROM results ORDER BY owner").fetchall())
    before = readback()
    read_queue = getattr(lane, "_queued_k2a", None)
    assert callable(read_queue)
    assert read_queue([FEISHU, MAIN]) == ([FEISHU, MAIN], 3)
    assert readback() == before
    assert not (tmp_path / "owners").exists()
