"""固定脚本的失败分类。"""
import pytest

from agent_py_agent.agent.assets.script_effects import classify_started_failure


@pytest.mark.parametrize(('facts', 'expected'), [
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=1, cleanup_failed=False, network_access=False, has_sources=False,
          effects='undeclared'), ('failed', 'sandbox_no_network')),
    (dict(error_code='SCRIPT_TIMEOUT', exit_code=-9, cleanup_failed=False, network_access=False, has_sources=False,
          effects='external'), ('failed', 'sandbox_no_network')),
    (dict(error_code='SCRIPT_MISSING_OUTPUT_KEYS', exit_code=0, cleanup_failed=False, network_access=True,
          has_sources=False, effects='external'), ('failed', 'process_completed')),
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=2, cleanup_failed=False, network_access=True, has_sources=False,
          effects='read_only'), ('failed', 'declared_read_only')),
    (dict(error_code='SCRIPT_TIMEOUT', exit_code=None, cleanup_failed=False, network_access=True, has_sources=True,
          effects='idempotent'), ('failed', 'declared_idempotent')),
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=1, cleanup_failed=False, network_access=True, has_sources=False,
          effects='undeclared'), ('unknown', 'undetermined')),
    (dict(error_code='SCRIPT_TIMEOUT', exit_code=-9, cleanup_failed=False, network_access=False, has_sources=True,
          effects='external'), ('unknown', 'undetermined')),
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=1, cleanup_failed=True, network_access=False, has_sources=False,
          effects='read_only'), ('unknown', 'process_cleanup_unverified')),
])
def test_started_failure_classification_follows_enforcement_and_declarations(facts, expected):
    assert classify_started_failure(**facts) == expected
