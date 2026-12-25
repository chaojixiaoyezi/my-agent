"""竞争者在我取得写权前已完成，最后发表的运行应排在最前。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from agent_py_agent.agent import run_intent_index as intents
from agent_py_agent.agent.memory_archive import runtime_fact_source as facts
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("writer", ["progress", "terminal", "approved"])
def test_locator_uses_actual_publication_order(tmp_path, monkeypatch, writer):
    root = tmp_path / "owners/local/main"
    requests = root / "memory_archive/runtime_facts"

    def publish(name):
        facts.write_runtime_fact_source(facts.RuntimeFactSourceRequest(root=root, request_id=name, run_id=name))

    with kept_files.writable_process_scope(), ThreadPoolExecutor(max_workers=1) as pool:
        try:
            publish("target")
            publish("start")
            tx = kept_files.transaction
            earlier = []

            @contextmanager
            def interleave(owner, *, scope, durable, wait_ms=None):
                if not earlier:
                    earlier.append("other")
                    pool.submit(publish, "other").result(timeout=10)
                with tx(owner, scope=scope, durable=durable, wait_ms=wait_ms) as conn:
                    yield conn

            monkeypatch.setattr(kept_files, "transaction", interleave)
            if writer == "progress":
                publish("target")
            elif writer == "terminal":
                facts.update_runtime_fact_terminal(facts.RuntimeFactTerminalRequest(root, "target", "cancelled"))
            else:
                facts.write_approved_runtime_fact_source(facts.ApprovedRuntimeFactSourceRequest(
                    root, "target", "当前目标", [], [], [], [],
                ))
            rows, errors = intents.read_locator(requests, limit=12)
            assert not errors and earlier == ["other"]
            assert [row["directory"] for row in rows] == ["target", "other", "start"]
            assert rows[0]["updated_at_ns"] == kept_files.stat_file(requests / "target/task.json").st_mtime_ns
        finally:
            kept_files.close_connections(root, scope="user")
