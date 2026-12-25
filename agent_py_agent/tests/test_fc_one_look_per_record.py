"""大小、版本、正文要同一眼看到：别人正好在改这条记录时，看的人只会看到改前或改后，不会报错，也不会说“都处理完了”。"""
import json
import threading

import pytest

from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir(mode=0o700)
    kept_files.enable_gateway_on_startup(root)
    yield gateway_paths_from_root(root)
    kept_files.close_connections(root, scope="gateway")


def test_a_record_that_somebody_keeps_changing_can_always_be_read(paths):
    record, stop = paths.processing / "busy.json", threading.Event()
    kept_files.write(record, b'{"text": ""}')

    def keep_changing():
        number = 0
        while not stop.is_set():
            number += 1
            kept_files.write(record, json.dumps({"text": "x" * (number % 97)}).encode(), durable=False)

    writer = threading.Thread(target=keep_changing)
    writer.start()
    try:
        for _ in range(400):
            body, info = io.read_bounded_kept_record(record, 4096, excess_reason="too large")
            assert set(json.loads(body)["text"]) <= {"x"}
            assert info.st_size == len(body)
    finally:
        stop.set()
        writer.join(30)


def test_a_record_over_the_limit_is_refused_and_a_missing_one_is_none(paths):
    record = paths.processing / "large.json"
    kept_files.write(record, json.dumps({"text": "x" * 500}).encode())

    with pytest.raises(ValueError, match="too large"):
        io.read_bounded_kept_record(record, 100, excess_reason="too large")
    assert io.read_bounded_kept_record(paths.processing / "gone.json", 100, excess_reason="too large") is None


def test_a_request_that_ends_right_after_an_empty_page_is_not_called_settled(paths, monkeypatch):
    index = RecoveryPendingIndex(paths.root)
    assert index.maintenance_page("terminal", paths.terminal, after="", limit=8) == ((), 0)

    page = index.page

    def page_then_somebody_finishes(*args, **options):
        seen = page(*args, **options)
        kept_files.write(paths.terminal / "just-now.json", b'{"id": "just-now"}')
        return seen

    monkeypatch.setattr(index, "page", page_then_somebody_finishes)

    assert index.maintenance_page("terminal", paths.terminal, after="", limit=8) == ((), None)
