"""一步之内同一个小文件只读一次：自己改的马上看见，别人改的下一步看见，要改回去的永远直接读，坏的照样拒绝。"""
from __future__ import annotations

import json
import threading

import pytest

from agent_py_agent.agent.common import json_io, step_looks
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.settings import owner_permission_config

KEPT_VIEW = False


@pytest.fixture()
def reads(monkeypatch):
    seen = []
    original = json_io._read_raw_file_bytes

    def reading(path, *args, **kwargs):
        seen.append(str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(json_io, "_read_raw_file_bytes", reading)
    return seen


def _value(path):
    return json_io.read_json_object_once_per_step(path, context="test").payload


def test_one_step_reads_once_and_the_next_step_reads_again(tmp_path, reads):
    path = tmp_path / "policy.json"
    path.write_text('{"n": 1}', encoding="utf-8")
    with sqlite_wakeup(True):
        assert _value(path) == _value(path) == {"n": 1}
        assert reads == [str(path)]
        path.write_text('{"n": 2}', encoding="utf-8")
    with sqlite_wakeup(True):
        assert _value(path) == {"n": 2}
    assert _value(path) == {"n": 2} and _value(path) == {"n": 2}
    assert len(reads) == 4  # 不在一步里的每次都读


def test_waiting_for_the_model_forgets_what_was_seen(tmp_path, reads):
    path = tmp_path / "policy.json"
    path.write_text('{"n": 1}', encoding="utf-8")
    with sqlite_wakeup(True):
        assert _value(path) == {"n": 1}
        path.write_text('{"n": 2}', encoding="utf-8")
        step_looks.forget_all()
        assert _value(path) == {"n": 2}


def test_what_this_thread_wrote_is_seen_at_once(tmp_path):
    path = tmp_path / "policy.json"
    with sqlite_wakeup(True):
        assert _value(path) == {}
        json_io.write_private_json_file_atomic_unlocked(path, {"n": 1})
        assert _value(path) == {"n": 1}
        json_io.write_private_json_file_atomic_unlocked(path, {"n": 2})
        assert _value(path) == {"n": 2}


def test_a_step_belongs_to_its_own_thread(tmp_path, reads):
    path = tmp_path / "policy.json"
    path.write_text('{"n": 1}', encoding="utf-8")
    with sqlite_wakeup(True):
        assert _value(path) == {"n": 1}
        path.write_text('{"n": 2}', encoding="utf-8")
        other = []
        worker = threading.Thread(target=lambda: other.append(_value(path)))
        worker.start()
        worker.join()
        assert other == [{"n": 2}]


@pytest.mark.parametrize("body", ["{", "null", "[]", '{"schema_version": "tool-policy.v9"}'])
def test_a_damaged_tool_policy_is_refused_in_every_look_of_the_step(tmp_path, body):
    home = home_paths(tmp_path / "home")
    home.owner_tool_policy_json.parent.mkdir(parents=True)
    home.owner_tool_policy_json.write_text(body, encoding="utf-8")
    with sqlite_wakeup(True):
        for _ in range(2):
            with pytest.raises(owner_permission_config.ApprovalModeError):
                owner_permission_config.read_owner_tool_policy(home, once_per_step=True)


def test_a_missing_tool_policy_is_the_default_and_one_written_later_counts(tmp_path):
    home = home_paths(tmp_path / "home")
    home.owner_tool_policy_json.parent.mkdir(parents=True)
    default = owner_permission_config.default_tool_policy_payload()
    with sqlite_wakeup(True):
        assert owner_permission_config.read_owner_tool_policy(home, once_per_step=True) == default
        home.owner_tool_policy_json.write_text(json.dumps({**default, "permission_mode": "auto"}), encoding="utf-8")
        assert owner_permission_config.read_owner_tool_policy(home, once_per_step=True)["permission_mode"] == "auto"


def test_a_read_that_will_be_written_back_never_uses_an_earlier_look(tmp_path):
    home = home_paths(tmp_path / "home")
    home.owner_tool_policy_json.parent.mkdir(parents=True)
    default = owner_permission_config.default_tool_policy_payload()
    home.owner_tool_policy_json.write_text(json.dumps(default), encoding="utf-8")
    with sqlite_wakeup(True):
        owner_permission_config.read_owner_tool_policy(home, once_per_step=True)
        home.owner_tool_policy_json.write_text(json.dumps({**default, "added_elsewhere": 1}), encoding="utf-8")
        assert owner_permission_config.read_owner_tool_policy(home)["added_elsewhere"] == 1
