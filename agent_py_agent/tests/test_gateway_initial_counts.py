"""首屏计数只能看到领取或退回的同一侧，两边合计不能丢失或重复。"""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import current_thread

import pytest

from agent_py_agent.agent.gateway_parts.http_handlers import _StatusRequestCounts
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("requeue", [False, True])
def test_claim_during_initial_count(tmp_path, monkeypatch, channel, requeue):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    view = _StatusRequestCounts(paths)
    queued, running = paths.inbox / "one.json", paths.processing / "one.json"
    source, target = (running, queued) if requeue else (queued, running)
    caller, borrow = current_thread(), kept_files.read_leaf
    counts = []

    def trace(sql):
        if "COUNT(" in sql.upper() and "FROM KEPT_FILES " in sql.upper():
            counts.append(sql)

    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=1) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        kept_files.write(source, json.dumps({"id": "one", "metadata": {"channel": channel}}).encode())

        @contextmanager
        def move_after_first_count(root, scope):
            start = len(counts)
            with borrow(root, scope) as conn:
                if current_thread() is not caller:
                    yield conn
                    return
                conn.set_trace_callback(trace)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)
            if not start and counts:
                pool.submit(kept_files.move, source, target).result()

        try:
            with monkeypatch.context() as patch:
                patch.setattr(kept_files, "read_leaf", move_after_first_count)
                entry = view._scope(str(paths.root), view.build, view.stamp)
            assert entry.snapshot.data == {"pending": int(not requeue), "processing": int(requeue)}
            assert len(counts) == 1
            assert view._counted_rows() == {"pending": int(requeue), "processing": int(not requeue)}
        finally:
            view.close()
            kept_files.close_connections(paths.root, scope="gateway")
