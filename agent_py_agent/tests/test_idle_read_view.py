"""源代次可用时，空闲维护只在必要时重建。"""

from dataclasses import replace

from agent_py_agent.agent.gateway_parts import read_views


def test_unchanged_stamp_defers_only_periodic_rebuild(monkeypatch):
    view = read_views.ReadView("idle", refresh_interval_seconds=2)
    stamp = [1]
    entry = view._scope("scope", lambda: ({}, "complete"), lambda: stamp[0])
    snapshot = view._build_and_publish(entry, raise_errors=True, export=False)
    now = snapshot.published_monotonic + 3
    monkeypatch.setattr(read_views.time, "monotonic", lambda: now)
    builds = []
    monkeypatch.setattr(view, "_kick", lambda *a, **kw: builds.append(True))
    view.maintain(limit=1)
    assert not builds and not view._stale(entry, snapshot)
    assert view._stale(entry, replace(snapshot, coverage="initializing"))
    assert view._stale(entry, replace(snapshot, published_monotonic=now - 61))
    entry.write_seq += 1
    assert view._stale(entry, snapshot)
    entry.write_seq -= 1
    entry.failure = read_views._RefreshFailure("OSError", 1, now)
    assert view._stale(entry, snapshot)
    entry.failure = None
    now = snapshot.published_monotonic + 0.1
    stamp[0] += 1
    assert view._stale(entry, snapshot)
    stamp.clear()
    assert view._stale(entry, snapshot)
    entry.stamp = None
    assert not view._stale(entry, snapshot)
    now += 2
    assert view._stale(entry, snapshot)
