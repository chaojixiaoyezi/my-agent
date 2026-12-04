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
from agent_py_agent.agent.gateway_parts import business_api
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


def _wire(monkeypatch, execute, owner_of=lambda handler: "owner-a", *, allowed=True):
    monkeypatch.setattr(business_api, "_native_source", lambda handler: True)

    def native_context(handler, _server):
        owner = owner_of(handler)
        home = Path.cwd()
        host = SimpleNamespace(home_paths=SimpleNamespace(owner_id=owner, owner_home_dir=home),
                               config=SimpleNamespace(business_spaces_enabled=True))
        return (business_api.bind_business_context(host, authorize=lambda *_: allowed),
                SimpleNamespace(owner_id=owner, owner_home=home))

    monkeypatch.setattr(business_api, "native_business_context", native_context)
    monkeypatch.setattr(business_api, "_native_json", lambda handler: handler.request)
    monkeypatch.setattr(business_api, "execute_business", execute)
    import agent_py_agent.agent.gateway_parts.business_ui_http as ui_http
    monkeypatch.setattr(ui_http, "enforce_browser_request_token", lambda *a: None)


def _call(action, owner, server=None):
    handler = _Handler({})
    params = {"agent_id": "agent-test"} if action == "background_agents.get" else {}
    handler.request, handler.owner = {"action": action, "request_id": "admission-test", "params": params}, owner
    business_api.handle_client_business(handler, server)
    return handler


def _assert_busy(handler, *, reason=None, counts=None):
    assert handler.status == 503 and handler.json is None
    assert handler.sent_headers["Retry-After"] == str(business_api._LIST_METHOD_RETRY_AFTER_SECONDS)
    payload = json.loads(handler.wfile.getvalue())
    assert payload["error"]["code"] == "GATEWAY_LIST_BUSY" and payload["effect_outcome"] == "not_started"
    assert payload["request_id"] == handler.request["request_id"]
    details = {item["key"]: item["value"] for item in payload["error"]["details"]}
    if reason is not None:
        assert details["reason"] == reason
    if counts is not None:
        assert {key: details[key] for key in counts} == counts
    assert details["next_action"] and details["retry_after_seconds"] == 2
    assert "owner_id" not in details


@pytest.fixture
def admission(monkeypatch):
    fresh = business_api._ListMethodAdmission(business_api._LIST_METHODS)
    monkeypatch.setattr(business_api, "_LIST_ADMISSION", fresh)
    return fresh


def test_list_method_cap_returns_fast_503_with_retry_after(monkeypatch, admission):
    executed = []
    _wire(monkeypatch, lambda request, context, services: executed.append(context.owner_id) or (200, {"ok": 1}),
          owner_of=lambda handler: handler.owner)
    # 两个 owner 各占满自己的 2 席：方法 4 席真满，第三个 owner 立即 503，不进领域。
    for owner in ("a", "a", "b", "b"):
        assert admission.enter("background_agents.list", owner)
    assert business_api._LIST_METHOD_CONCURRENCY_COUNT == 4
    try:
        _assert_busy(_call("background_agents.list", "c"), reason="method_capacity",
                     counts={"method_in_use": 4, "method_limit": 4, "owner_in_use": 0, "owner_limit": 2})
        assert executed == []
    finally:
        for owner in ("a", "a", "b", "b"):
            admission.leave("background_agents.list", owner)
    handler = _call("background_agents.list", "c")
    assert handler.status == 200 and executed == ["c"]
    # 正常返回后席位全部归还，owner 表清空（引用计数归零即删）。
    assert admission.methods == {"background_agents.list": 0, "background_agents.get": 0}
    assert admission.owners == {}


def test_owner_subquota_leaves_method_seats_for_other_owners(monkeypatch, admission):
    executed = []
    _wire(monkeypatch, lambda request, context, services: executed.append(context.owner_id) or (200, {"ok": 1}),
          owner_of=lambda handler: handler.owner)
    held = [admission.enter("background_agents.get", "hog") for _ in range(business_api._LIST_METHOD_OWNER_CONCURRENCY_COUNT)]
    assert held == [True, True]
    try:
        # 同一 owner 第三个并发名册读：自己的子配额已满，即使方法还有空席也只回 503。
        _assert_busy(_call("background_agents.get", "hog"), reason="owner_capacity",
                     counts={"method_in_use": 2, "method_limit": 4, "owner_in_use": 2, "owner_limit": 2})
        # 其它 owner 照常拿到空席；同一 owner 的另一个名册方法不受影响。
        assert _call("background_agents.get", "other").status == 200
        assert _call("background_agents.list", "hog").status == 200
        assert executed == ["other", "hog"]
    finally:
        for _ in held:
            admission.leave("background_agents.get", "hog")
    assert admission.owners == {}


def test_owner_table_is_reference_counted_and_bounded(admission):
    # 一万个不同 owner 依次进出：表项随引用归零删除，任何时刻表项数不超过在途请求数。
    for index in range(10_000):
        owner = f"owner-{index}"
        assert admission.enter("background_agents.list", owner)
        assert len(admission.owners) == 1
        admission.leave("background_agents.list", owner)
    assert admission.owners == {} and admission.methods["background_agents.list"] == 0
    # 拒绝路径不留表项。
    for owner in ("a", "a", "b", "b"):
        assert admission.enter("background_agents.list", owner)
    assert admission.enter("background_agents.list", "c") is False
    assert set(admission.owners) == {("background_agents.list", "a"), ("background_agents.list", "b")}
    for owner in ("a", "a", "b", "b"):
        admission.leave("background_agents.list", owner)
    assert admission.owners == {}


def test_roster_reads_keep_general_workers_for_control(monkeypatch, admission):
    executed = []
    _wire(monkeypatch, lambda request, context, services: executed.append(request["action"]) or (200, {"ok": 1}),
          owner_of=lambda handler: handler.owner)
    server = SimpleNamespace(max_request_workers=4)
    roster_cap = 4 - business_api._LIST_CONTROL_RESERVED_WORKERS_COUNT
    assert admission.enter("background_agents.list", "a", 4) and admission.enter("background_agents.get", "b", 4)
    assert roster_cap == 2
    try:
        # 名册合计已占 4-2 个工人：再来的名册读（任何 owner、任何名册方法）都回 503……
        _assert_busy(_call("background_agents.get", "c", server), reason="control_workers_reserved",
                     counts={"roster_in_use": 2, "roster_limit": 2, "control_workers_reserved": 2})
        _assert_busy(_call("background_agents.list", "d", server))
        # ……而业务控制动作不经名册闸，照常执行。
        assert _call("background_agents.suspend", "c", server).status == 200
        assert executed == ["background_agents.suspend"]
    finally:
        admission.leave("background_agents.list", "a")
        admission.leave("background_agents.get", "b")
    # 生产默认 128 工人时，控制预留不收紧方法上限：两个方法合计仍可各用满 4 席。
    big = SimpleNamespace(max_request_workers=128)
    seats = [(action, owner) for action in sorted(business_api._LIST_METHODS) for owner in ("a", "a", "b", "b")]
    assert all(admission.enter(action, owner, big.max_request_workers) for action, owner in seats)
    for action, owner in seats:
        admission.leave(action, owner)
    assert admission.owners == {}


def test_genuinely_full_lane_under_concurrency(monkeypatch, admission):
    release, entered, lock = threading.Event(), [], threading.Lock()

    def execute(request, context, services):
        with lock:
            entered.append(context.owner_id)
        release.wait(10)
        return 200, {"ok": 1}

    _wire(monkeypatch, execute, owner_of=lambda handler: handler.owner)
    handlers, threads = [], []
    for owner in ("a", "a", "a", "b", "b", "b"):
        handler = _Handler({})
        handler.request = {"action": "background_agents.list", "request_id": "concurrent-test", "params": {}}
        handler.owner = owner
        handlers.append(handler)
        threads.append(threading.Thread(target=business_api.handle_client_business, args=(handler, None)))
    for thread in threads:
        thread.start()
    deadline = threading.Event()
    for _ in range(500):
        with lock:
            if len(entered) == 4:
                break
        deadline.wait(0.02)
    try:
        with lock:
            assert sorted(entered) == ["a", "a", "b", "b"]
        # 方法 4 席被两个 owner 各 2 席占满：第三个 owner 也是真满载 503。
        _assert_busy(_call("background_agents.list", "c"))
    finally:
        release.set()
        for thread in threads:
            thread.join(10)
    busy = [handler for handler in handlers if handler.status == 503]
    assert len(busy) == 2 and sorted(handler.owner for handler in busy) == ["a", "b"]
    for handler in busy:
        _assert_busy(handler)
    assert sorted(handler.status for handler in handlers) == [200, 200, 200, 200, 503, 503]
    assert admission.owners == {} and admission.methods["background_agents.list"] == 0


def test_unentitled_caller_cannot_observe_busy_counts(monkeypatch, admission):
    _wire(monkeypatch, lambda *args: pytest.fail("saturated request entered the business domain"), allowed=False)
    for _ in range(2):
        assert admission.enter("background_agents.list", "owner-a")
    try:
        denied = _call("background_agents.list", "owner-a")
        assert denied.status == 403 and denied.json["request_id"] == "admission-test"
        assert denied.json["error"]["code"] == "CAPABILITY_DENIED"
        assert denied.json["error"]["details"] == []
        assert denied.sent_headers == {}
    finally:
        for _ in range(2):
            admission.leave("background_agents.list", "owner-a")
    assert not admission.owners and not any(admission.methods.values())


def test_native_client_receives_each_saturation_reason(tmp_path, monkeypatch, admission):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent, post_gateway_json
    from agent_py_agent.cli.space_commands import BusinessClient

    home = tmp_path / 'agent-home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    settings = AgentConfig(model_backend='echo', enable_tools=False, business_spaces_enabled=True,
                           gateway_http_max_request_workers=6, my_agent_home=str(home))
    agent = SimpleAgent(settings, tmp_path / 'workspace')
    paths = gateway_paths_from_root(agent.home_paths.root / 'gateway')
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        thin = GatewayChatClientAgent(SimpleNamespace(), SimpleNamespace(gateway_port=server.server.server_address[1]),
                                      tmp_path, [tmp_path], SimpleNamespace(root=agent.home_paths.root))
        def transport(route, request, *, timeout):
            # 这条只验网络封套和拒绝原因，独立性能验收继续使用生产客户端默认等待。
            return post_gateway_json(thin, route, request, timeout=max(timeout, 120), conversation_id='admission-wire')

        client = BusinessClient(transport)
        space = client.call('spaces.create', {'name': 'Admission fixture'})
        assert space['ok'], space
        added = client.call('background_agents.create', {'name': 'Admission reader', 'space_id': space['data']['space_id']})
        assert added['ok'], added
        assert server.server.max_request_workers == 6
        action, own = 'background_agents.list', agent.home_paths.owner_id
        cases = [
            ('method_capacity', [(action, 'fixture-only-a'), (action, 'fixture-only-b')] * 2),
            ('owner_capacity', [(action, own)] * 2),
            ('control_workers_reserved', [(action, 'fixture-only-a'), ('background_agents.get', 'fixture-only-b')] * 2),
        ]
        for reason, occupants in cases:
            held = []
            try:
                for seat in occupants:
                    assert admission.enter(*seat, 6)
                    held.append(seat)
                prepared = client.prepare(action, {'limit': 1})
                receipt = client.send(prepared)
                assert receipt['http_status'] == 503 and receipt['effect_outcome'] == 'not_started', (reason, receipt)
                assert receipt['request_id'] == prepared.payload()['request_id']
                assert receipt['error']['code'] == 'GATEWAY_LIST_BUSY'
                details = {item['key']: item['value'] for item in receipt['error']['details']}
                assert details['reason'] == reason and details['next_action']
                assert 'fixture-only-' not in json.dumps(receipt)
                assert sum(admission.methods.values()) == len(occupants)
            finally:
                for seat in reversed(held):
                    admission.leave(*seat)
            assert not admission.owners and not any(admission.methods.values())
        assert client.call(action, {'limit': 1})['http_status'] == 200
    finally:
        server.stop()


def test_non_list_actions_are_not_capped(monkeypatch):
    monkeypatch.setattr(business_api, "_native_source", lambda handler: True)
    monkeypatch.setattr(business_api, "native_business_context", lambda handler, server: ("ctx", "svc"))
    monkeypatch.setattr(business_api, "_native_json", lambda handler: {"action": ["not", "hashable"]})
    monkeypatch.setattr(business_api, "execute_business", lambda request, context, services: (400, {"bad": 1}))
    import agent_py_agent.agent.gateway_parts.business_ui_http as ui_http
    monkeypatch.setattr(ui_http, "enforce_browser_request_token", lambda *a: None)
    handler = _Handler({})
    business_api.handle_client_business(handler, None)
    assert handler.status == 400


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
