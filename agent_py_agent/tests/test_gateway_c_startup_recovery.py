"""重启标志的只读检查与确认消费。"""
import time

from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.restart_service import (
    COMPLETED_SCHEMA,
    consume_restart_marker,
    restart_completed_path,
)


def test_original_marker_can_be_peeked_without_consuming(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    paths = gateway_paths_from_root(tmp_path)
    marker = {"schema": COMPLETED_SCHEMA, "old_pid": 999999999, "drained_at": time.time()}
    target = restart_completed_path(paths)
    write_json_file_atomic(target, marker)
    before = target.read_bytes()
    assert consume_restart_marker(paths, old_pid_alive=lambda _: False, consume=False) == marker
    assert target.read_bytes() == before
    assert consume_restart_marker(paths, old_pid_alive=lambda _: False) == marker
    assert not target.exists()
