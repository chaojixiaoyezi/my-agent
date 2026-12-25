"""用普通监控的内存配置核对回执，不运行更新、停服或导回。"""

from agent_py_agent.cli.older_package import _told
from agent_py_agent.cli.prepare_runtime_db_rollback import _monitors_losing_settings


def test_lone_affected_rule_of_two_remains_identifiable():
    rules = [
        {"id": "first", "policy": {"run_timeout_seconds": 43}},
        {"id": "second", "policy": {"queue_timeout_seconds": 15}},
    ]
    store = {"jobs": {"daily": {"name": "双规则", "rules": rules}}}
    notice, = _monitors_losing_settings(store, frozenset({"queue_timeout_seconds"}))
    assert _told(notice["settings"]) == "run_timeout_seconds=43（规则 first）"


def test_a_job_setting_is_not_attributed_to_a_rule():
    assert _told([{"rule_id": "", "run_timeout_seconds": 22}]) == "run_timeout_seconds=22"


def test_each_of_two_affected_rules_keeps_its_own_value():
    settings = [{"rule_id": "first", "run_timeout_seconds": 22}, {"rule_id": "second", "run_timeout_seconds": 43}]
    assert _told(settings) == "run_timeout_seconds=22（规则 first）、run_timeout_seconds=43（规则 second）"
