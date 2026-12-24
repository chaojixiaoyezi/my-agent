"""旧数据整理：一个人整理过一遍，一小时内说多少句话都不再为他从头看；到时间、换了日子、没做完的照旧要看。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.user_space import storage_migration as migration
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_m1_storage_lanes import _Lanes


def _talk(lanes, number):
    """说一句话：他的运行库变了，网关也收到"这个人刚动过"的提示。"""
    for owner in lanes.homes:
        (owner / "runtime.db-wal").write_bytes(b"x" * (number + 1))
    for identity in lanes.ids:
        lanes.registry.note_completed_turn(identity)


@pytest.fixture()
def lanes(tmp_path, monkeypatch):
    ready = _Lanes(tmp_path, monkeypatch)
    ready.warm()
    ready.run(gateway_loops._OWNER_STORAGE_REVISIT_SECONDS)
    ready.run()
    return ready


def test_talking_does_not_restart_the_tidying_within_the_hour(lanes):
    _talk(lanes, 0)
    lanes.run()
    first = dict(lanes.domains)
    for number in range(1, 6):
        _talk(lanes, number)
        lanes.run()
        assert not lanes.domains, number
    lanes.run(gateway_loops._OWNER_STORAGE_REVISIT_SECONDS)
    assert set(lanes.domains) == set(lanes.homes)
    assert set(first.values()) <= {len(migration.DOMAIN_ORDER)}


def test_a_new_day_looks_at_everybody_at_once(lanes, monkeypatch):
    _talk(lanes, 0)
    lanes.run()
    _talk(lanes, 1)
    tomorrow = int((lanes.clock.epoch + 86_400) * 1_000_000_000)
    monkeypatch.setattr(gateway_loops, "_calendar_time_ns", lambda: tomorrow)
    lanes.run()
    assert set(lanes.domains) == set(lanes.homes)


def test_unfinished_tidying_is_taken_up_again_without_waiting_for_the_hour(lanes, monkeypatch):
    owner = lanes.homes[1]
    lanes.clock.offset += gateway_loops._OWNER_STORAGE_REVISIT_SECONDS
    _talk(lanes, 0)
    settled = migration.run_storage_migration_slice
    with monkeypatch.context() as patch:
        patch.setattr(migration, "run_storage_migration_slice", lambda home, **options: {
            **settled(home, **options), **({"reason": "retirement_deferred"} if home == owner else {})})
        lanes.run()
    assert owner in lanes.controller._retry or owner in lanes.controller._backlog
    lanes.run()
    assert lanes.domains[owner]


def test_talking_does_not_restart_the_upgrade_check_within_the_hour(lanes):
    _talk(lanes, 0)
    lanes.run(gateway_loops._OWNER_STORAGE_REVISIT_SECONDS)
    assert lanes.visits == dict.fromkeys(lanes.homes, 1)
    for number in range(1, 6):
        _talk(lanes, number)
        lanes.run()
        assert not lanes.visits, number
    lanes.run(gateway_loops._OWNER_STORAGE_REVISIT_SECONDS)
    assert lanes.visits == dict.fromkeys(lanes.homes, 1)


def test_an_unfinished_upgrade_check_is_taken_up_again_without_waiting_for_the_hour(lanes, monkeypatch):
    owner = lanes.homes[1]
    _talk(lanes, 0)
    with monkeypatch.context() as patch:
        patch.setattr(lanes.worker._proofs, "finish", lambda *_args, **_options: False)
        lanes.run(gateway_loops._OWNER_STORAGE_REVISIT_SECONDS)
        assert lanes.visits[owner] == 1
    lanes.run()
    assert lanes.visits[owner] == 1
    lanes.run()
    assert not lanes.visits
