"""接管写回 pending 状态后中断的回队时，不得占满下一轮恢复期限。"""
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import io, request_ready_index
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("coalesce", [False, True])
def test_busy_requeue_can_be_resumed_with_the_same_record(tmp_path, coalesce):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    kept_files.enable_gateway_on_startup(paths.root)
    source = paths.processing / "later.json"
    target = paths.inbox / source.name
    payload = {"id": source.stem, "user_id": "main", "status": "pending", "kind": "ask"}
    io.write_json_file_atomic(source, payload)
    with closing(sqlite3.connect(kept_files.db_path_for_root(paths.root))) as other:
        other.execute("BEGIN IMMEDIATE")
        with io.gateway_request_deadline_scope(0, cleanup=True), pytest.raises(BlockingIOError):
            request_ready_index.move_pending_request(source, target, payload, coalesce=coalesce, inbox_paths=paths)
        assert io.read_json_file(source) == payload and not kept_files.exists(target)
    request_ready_index.move_pending_request(source, target, payload, coalesce=coalesce, inbox_paths=paths)
    assert io.read_json_file(target) == payload and not kept_files.exists(source)
