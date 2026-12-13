"""只用合成 owner、空来源投影和已有观测结果，不启动网关或后台排空者。"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import usage_source_maintenance as lane
from agent_py_agent.agent.conversation import usage_sources
from agent_py_agent.agent.conversation.usage_sources import UsageSourceIndex, UsageSourcePaths
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(lane, "monotonic", lambda: clock.now)
    monkeypatch.setattr(UsageSourcePaths, "_next_safety", 0.0)
    monkeypatch.setattr(UsageSourcePaths, "_visits", type(UsageSourcePaths._visits)())
    return clock


def _layout(root, scoped):
    identity = OwnerIdentity.provider_user("feishu", "synthetic") if scoped else OwnerIdentity.local_main()
    owner = resolve_owner_home(root, identity)
    home = SimpleNamespace(owner_home_dir=owner.home_dir, owner_workspace_dir=owner.workspace_dir)
    base = owner.workspace_dir / "runtime/workspaces/example" if scoped else owner.home_dir
    source = base / "conversations/model_usage"
    source.mkdir(mode=0o700, parents=True)
    return home, UsageSourceIndex(source)


def _step(home, cursor, clock):
    request = StorageLaneRequest("usage_sources", home, clock.now, cursor, StorageLaneBudget(4, None, None),
                                 False, False, None, None)
    return validate_lane_receipt(lane.maintain_usage_sources_lane(request))


def _finish(home, clock, cursor=None):
    total = 0
    for _ in range(16):
        result = _step(home, cursor or {}, clock)
        assert not result.get("errors")
        total += result["items"]
        cursor = result["cursor"]
        if result["complete"]:
            return cursor, total
    pytest.fail("bounded source pass did not finish")


def _marker(receipt, now, *, pending=("usage_sources",)):
    lane_report = {key: value for key, value in receipt.items() if key != "cursor"}
    storage = {"schema_generation": 1, "partial": True, "continuation_pending": True,
               "pending_kinds": list(pending), "lane_reports": {"usage_sources": lane_report},
               "cursors": {"usage_sources": receipt["cursor"]}, "errors": []}
    marker = {"schema_generation": 1, "maintenance_partial": True, "storage_maintenance": storage,
              "last_attempt_at": now, "last_daily_cleanup_at": now}
    maintenance._record_partial_progress(None, marker, {}, now)
    maintenance._record_partial_progress(None, marker, dict(marker), now)
    return marker


def test_due_safety_slots_do_not_rewrite_the_same_owner_or_back_off_for_300s(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(owner_quota, "owner_quota_reconcile_pending", lambda *args, **kwargs: False)
    homes = [_layout(tmp_path / str(n), bool(n))[0] for n in range(3)]
    cursors = [_finish(home, clock)[0] for home in homes]
    clock.now += 301
    assert _step(homes[0], cursors[0], clock)["items"] > 0
    for n, pending in enumerate([("usage_sources",), ("usage_sources", "global_indexes")], 1):
        home = homes[n]
        receipt = _step(home, cursors[n], clock)
        assert receipt["deferred_reason"] == "source_recheck_paced" and not receipt["complete"]
        assert receipt["items"] == 0 and receipt["cursor"] == cursors[n]
        marker = _marker(receipt, clock.now, pending=pending)
        assert marker["maintenance_partial_stalled"] is False
        due = maintenance.owner_retention_maintenance_at(home.owner_home_dir, now=clock.now, marker=marker)
        assert due == clock.now + n * 0.25
        # 旧进程写过的误判也不能再多等五分钟。
        marker["maintenance_partial_stalled"] = True
        assert maintenance.owner_retention_maintenance_at(home.owner_home_dir, now=clock.now, marker=marker) == due
    for n in (1, 2):
        clock.now += 0.25
        assert _finish(homes[n], clock, cursors[n])[1] > 0


@pytest.mark.parametrize("pending,reason", [
    (("usage_sources",), "source_index_partial"),
    (("usage_sources", "local_events"), "source_recheck_paced"),
])
def test_a_real_stall_still_waits_for_the_pressure_interval(clock, pending, reason):
    receipt = {"cursor": {}, "complete": False, "items": 0, "bytes": 0, "errors": [], "deferred_reason": reason}
    marker = _marker(receipt, clock.now, pending=pending)
    assert marker["maintenance_partial_stalled"] is True
    assert maintenance._partial_retry_at(marker, clock.now) == clock.now + 300


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("spelling", ["parent", "writer_alias", "reader_alias"])
def test_normal_directory_spellings_share_invalidation(tmp_path, clock, monkeypatch, scoped, spelling):
    home, index = _layout(tmp_path, scoped)
    owner = home.owner_home_dir
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    if spelling == "parent":
        alternate = alternate / ".."
    else:
        # 只模拟宿主可信根的解析结果，不在文件系统创建别名。
        resolve = Path.resolve

        def resolved(path, *args, **kwargs):
            if path == alternate:
                return tmp_path
            return resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", resolved)
    directory = index.directory
    if spelling == "reader_alias":
        owner = alternate / owner.relative_to(tmp_path)
    else:
        directory = alternate / directory.relative_to(tmp_path)
    roots = owner, owner / "workspace/runtime/workspaces"
    ticket, state = UsageSourcePaths.visit(*roots, continuing=False, now=clock.now)
    assert state is None
    UsageSourcePaths.finished(ticket, clock.now)
    UsageSourcePaths.dirty(directory)
    next_ticket, state = UsageSourcePaths.visit(*roots, continuing=False, now=clock.now)
    assert state is None and next_ticket is not None


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("change", ["missing", "inode", "stamp"])
def test_observed_identity_change_reopens_one_pass(tmp_path, clock, monkeypatch, scoped, change):
    home, index = _layout(tmp_path, scoped)
    cursor, _ = _finish(home, clock)
    index.plan(since=0, until=1)
    assert _step(home, cursor, clock)["items"] == 0
    with monkeypatch.context() as patch:
        if change == "stamp":
            stamp = usage_sources._stamp
            dev, ino, modified, created = stamp(index.directory)
            patch.setattr(usage_sources, "_stamp", lambda path: (
                (dev, ino, modified + 1, created) if path == index.directory else stamp(path)))
            index.stamps()
        else:
            identity = usage_sources._identity
            dev, ino, *rest = identity(index.path)
            observed = None if change == "missing" else (dev, ino + 1, *rest)
            patch.setattr(usage_sources, "_identity", lambda path: observed if path == index.path else identity(path))
            if change == "missing":
                with pytest.raises(ValueError, match="unavailable"):
                    index.plan(since=0, until=1)
            else:
                index.plan(since=0, until=1)
    cursor, work = _finish(home, clock, cursor)
    assert work > 0
    assert _step(home, cursor, clock)["items"] == 0


def test_settled_visit_does_not_probe_the_filesystem(tmp_path, clock, monkeypatch):
    home, _ = _layout(tmp_path, True)
    cursor, _ = _finish(home, clock)

    def unexpected(*args, **kwargs):
        pytest.fail("no fresh filesystem probes on a settled tick")

    with monkeypatch.context() as patch:
        for name in ("stat", "lstat", "scandir"):
            patch.setattr(os, name, unexpected)
        patch.setattr(Path, "resolve", unexpected)
        assert _step(home, cursor, clock)["items"] == 0
