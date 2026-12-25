"""恢复回队后只提示真正可派的请求，合并批次不逐条打扰派发者。"""
import sqlite3
import time
from contextlib import ExitStack, closing

import pytest

from agent_py_agent.agent.gateway_parts import io, recovery, request_event_hub, request_ready_index
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files


def test_recovery_requeue_notifies_after_commit_and_coalesces(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    kept_files.enable_gateway_on_startup(paths.root)
    notices = []

    def retry(key, due=0):
        source = paths.processing / f"{key}.json"
        io.write_json_file_atomic(source, {"id": key, "status": "processing"})
        recovery._publish_pending_retry(paths, source, paths.inbox / source.name, {
            "id": key, "kind": "ask", "user_id": "main", "status": "pending", "not_before_at": due,
        })

    with ExitStack() as stack:
        reader = stack.enter_context(closing(sqlite3.connect(kept_files.db_path_for_root(paths.root))))

        def observe():
            notices.append([r[0] for r in reader.execute(
                "SELECT key FROM gateway_record_lookup WHERE family='gateway_request_pending' ORDER BY key")])

        stack.callback(request_event_hub.subscribe_dispatch_ready(paths, observe))
        with pytest.raises(InterruptedError), kept_files.one_commit(paths.root):
            retry("undone")
            raise InterruptedError
        retry("later", time.time() + 3600)
        assert notices == []
        with kept_files.one_commit(paths.root):
            retry("first")
            assert notices == []
        assert notices == [["first.json", "later.json"]]
        with request_ready_index.coalesce_ready_notifications(paths.inbox):
            retry("second")
            retry("third")
            assert len(notices) == 1
        assert len(notices) == 2
        assert notices[-1] == ["first.json", "later.json", "second.json", "third.json"]
