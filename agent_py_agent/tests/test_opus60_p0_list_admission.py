"""60-TUI P0-2/0.4 回归：名册 N+1 批量首页、服务端名册方法并发上限（owner 公平子配额、引用计数 owner 表、
控制预留）、TUI 单飞与忙退避。

现场：background_agents.list 每个助手各取一次任务索引页（每次独占锁+刷新），121/128 个 HTTP 工人卡住。
"""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.cli.chat_parts import tui_background_agents as tui_agents


def _reader(path):
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError):
        return {}, {"code": "BAD", "path": str(path)}


def _task_dir(tmp_path, layout):
    root = tmp_path / "session_tasks"
    root.mkdir()
    count = 0
    for thread_id, total in layout:
        for index in range(total):
            count += 1
            payload = {"task_id": f"t{count}", "target_thread_id": thread_id, "created_at": float(count)}
            (root / f"t{count:03d}.json").write_text(json.dumps(payload), encoding="utf-8")
    return root


@pytest.mark.parametrize("limit", [1, 3, 100])
def test_first_pages_equal_per_key_pages(tmp_path, limit):
    root = _task_dir(tmp_path, [("th-a", 5), ("th-b", 2), ("", 3), ("th-c", 0), ("th-d", 4)])
    index = SessionListIndex(root, kind="session_task", reader=_reader)
    keys = ["th-a", "th-b", "th-c", "th-d", "th-missing"]
    expected = {key: index.page(limit=limit, filter_key=key) for key in keys}
    batched = index.first_pages(keys, limit=limit)
    assert set(batched) == set(keys)
    for key in keys:
        assert batched[key]["items"] == expected[key]["items"], key
        assert batched[key]["coverage"] == expected[key]["coverage"], key
        assert bool(batched[key]["next_cursor"]) == bool(expected[key]["next_cursor"]), key
        if expected[key]["next_cursor"]:
            follow = index.page(limit=limit, cursor=batched[key]["next_cursor"], filter_key=key)
            assert follow["coverage"] != "expired", "批量首页给出的游标必须能续页"


def test_first_pages_uses_one_connection(tmp_path, monkeypatch):
    root = _task_dir(tmp_path, [("th-a", 3), ("th-b", 3), ("th-c", 3)])
    index = SessionListIndex(root, kind="session_task", reader=_reader)
    index.page(limit=10)
    opened = []
    real = SessionListIndex._connection

    def counting(self, **kwargs):
        opened.append(1)
        return real(self, **kwargs)

    monkeypatch.setattr(SessionListIndex, "_connection", counting)
    pages = index.first_pages(["th-a", "th-b", "th-c"], limit=100)
    assert opened == [1], "N 个助手只允许一次索引连接（原来是 N 次独占锁+刷新）"
    assert [len(pages[key]["items"]) for key in ("th-a", "th-b", "th-c")] == [3, 3, 3]


def test_keyed_first_page_query_work_is_independent_of_key_history(tmp_path):
    root = _task_dir(tmp_path, [])
    index = SessionListIndex(root, kind="session_task", reader=_reader)
    with index._connection() as conn:
        count = 0

        def meter():
            nonlocal count
            count += 1
            return 0

        def measure():
            nonlocal count
            count = 0
            conn.set_progress_handler(meter, 16)
            try:
                rows = index._keyed_first_page_rows(conn, ["th-a", "th-b", ""], 4)
            finally:
                conn.set_progress_handler(None, 0)
            assert [row["sort_at"] for row in rows["th-a"]] == [4, 3, 2, 1]
            assert [row["sort_at"] for row in rows["th-b"]] == [4, 3, 2, 1]
            assert rows[""] == []
            return count

        conn.executemany("INSERT INTO entries VALUES(?, ?, ?, ?, ?)",
                         [(f"{key}-{i}.json", i, key, "stamp", 1) for key in ("th-a", "th-b") for i in range(1, 5)])
        sparse = measure()
        conn.executemany("INSERT INTO entries VALUES(?, ?, ?, ?, ?)",
                         [(f"{key}-older-{i}.json", -i, key, "stamp", 1) for key in ("th-a", "th-b") for i in range(2048)])
        assert measure() <= sparse + 2


class _Handler:
    def __init__(self, body):
        raw = json.dumps(body).encode()
        self.headers = SimpleNamespace()
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers = {}
        self.json = None

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers[name] = value

    def end_headers(self):
        pass

    def _send_json(self, status, body):
        self.status, self.json = status, body


























class _Client:
    def __init__(self, status):
        self.status, self.calls, self.entered, self.release = status, 0, threading.Event(), threading.Event()

    def call(self, action, params):
        self.calls += 1
        self.entered.set()
        self.release.wait(5)
        return {"ok": False, "http_status": self.status, "data": {}}


def test_tui_refresh_is_single_flight_and_marks_busy():
    client = _Client(503)
    projection = tui_agents.TuiBackgroundAgents(client)
    first = threading.Thread(target=projection.refresh)
    first.start()
    assert client.entered.wait(5)
    projection.refresh()  # 在途时第二次直接放弃
    client.release.set()
    first.join(5)
    assert client.calls == 1
    assert projection.busy is True


def test_tui_observation_backs_off_with_jitter_up_to_cap(monkeypatch):
    waits = []
    stop = threading.Event()

    class _Stop:
        def is_set(self):
            return len(waits) >= 8

        def wait(self, seconds):
            waits.append(seconds)

    class _Projection:
        busy, count, running_count, coverage, read_denied, rows = True, None, None, "unknown", False, ()

        def __init__(self, *args):
            pass

        def refresh(self):
            pass

    monkeypatch.setattr(tui_agents, "TuiBackgroundAgents", _Projection)
    monkeypatch.setattr(tui_agents, "business_client_for_agent", lambda *a, **k: None)
    import agent_py_agent.cli.chat_parts.tui_background_approvals as approvals
    monkeypatch.setattr(approvals, "start_background_approval_observation", lambda *a: None)
    monkeypatch.setattr(tui_agents.random, "uniform", lambda low, high: 1.0)
    navigation = SimpleNamespace(root_runtime=SimpleNamespace(session_id="s"), update_business_agents=lambda p: None)
    thread = tui_agents.start_business_observation(SimpleNamespace(config=None), navigation, _Stop())
    thread.join(5)
    stop.set()
    assert waits[:5] == [5.0, 10.0, 20.0, 40.0, 60.0]
    assert max(waits) == tui_agents.TUI_LIST_BUSY_BACKOFF_MAX_SECONDS
