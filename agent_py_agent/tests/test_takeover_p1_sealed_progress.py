"""真实 HTTP/SSE 观察与同一 Gateway 封存前后原行号、字节游标。"""
from __future__ import annotations

import http.client
import json
import os
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.gateway_parts import (
    owner_retention,
    progress_reader,
    request_event_routes,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.chat_parts.gateway_client import (
    GatewayChunkPollRequest,
    NetworkGatewayObserver,
)
from agent_py_agent.tests.test_gateway_receipt_archive import _settled

TOKEN = "isolated-progress-test-token"
REQUEST = "sealed-request"
WIRE_TIMEOUT = 60


@contextmanager
def _running_http(paths):
    auth = AuthMiddleware(AuthManager(admin_user_id="admin"), auth_token=TOKEN)
    home = paths.root.parent / "host-home"
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=home, owner_home_dir=home / "owners" / "local" / "main"))
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth))
    server.start()
    try:
        yield server.server.server_address[1]
    finally:
        server.stop()


@contextmanager
def _request(port, path, *, user="alice", cursor=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=WIRE_TIMEOUT)
    headers = {"X-Gateway-Token": TOKEN, "X-User-Id": user, "X-Channel": "web"}
    if cursor is not None:
        headers["Last-Event-ID"] = cursor
    try:
        connection.request("GET", path, headers=headers)
        yield connection.getresponse()
    finally:
        connection.close()


def _get_json(port, path, *, user="alice"):
    with _request(port, path, user=user) as response:
        return response.status, json.loads(response.read())


def _event_frames(response):
    frame = {}
    while field := response.readline():
        if field == b"\n":
            yield frame
            frame = {}
            continue
        kind, _, value = field.decode().strip().partition(": ")
        frame[kind] = json.loads(value) if kind == "data" else value


def _settled_replay(paths):
    from agent_py_agent.agent.gateway_parts.recovery import (
        _terminal_gateway_request_payload,
        mark_gateway_terminal_projection_complete,
    )
    from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions

    response = {"id": REQUEST, "ok": True, "status": "done", "ended_at": 1, "output": "answer"}
    submitted = {"id": REQUEST, "user_id": "alice", "prompt": "hello",
                 **GatewayAskExecutionOptions(sealed_chunk_replay=True).to_payload()}
    terminal = _terminal_gateway_request_payload(REQUEST, submitted, response)
    write_json_file_atomic(paths.terminal / f"{REQUEST}.json", terminal)
    write_json_file_atomic(paths.done / f"{REQUEST}.json", terminal)
    write_json_file_atomic(paths.responses / f"{REQUEST}.json", response)
    mark_gateway_terminal_projection_complete(paths, REQUEST, response)
    return paths.done / f"{REQUEST}.chunks.jsonl"


def _seal(paths):
    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        result = owner_retention.seal_gateway_receipts_slice(paths, before=100, max_entries=8, max_ms=1000)
    assert result["errors"] == [] and result["sealed_requests"] == 1, result


def _encode(text, *, kind="assistant_commentary"):
    return json.dumps({"kind": kind, "text": text}, ensure_ascii=False).encode() + b"\n"


@pytest.mark.skipif(os.name == "nt", reason="松散流物理清退需原生 POSIX")
@pytest.mark.parametrize("legacy", [False, True], ids=["done", "legacy-response"])
def test_wire_progress_and_sse_resume_after_seal(tmp_path, monkeypatch, legacy):
    from agent_py_agent.tests.kept_helpers import put_kept

    with kept_files.writable_process_scope(False):
        _run_wire_progress_and_sse_resume_after_seal(tmp_path, monkeypatch, legacy, put_kept)


def _run_wire_progress_and_sse_resume_after_seal(tmp_path, monkeypatch, legacy, put_kept):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    loose = _settled_replay(paths)
    original = [_encode("第 1 行"), _encode("不应公开", kind="thinking"), _encode("第 3 行")]
    original += [_encode("内部账", kind="thinking") for _ in range(4, 201)]
    original += [_encode(f"公开第 {row} 行") for row in range(201, 207)]
    original += [_encode("末尾内部事件", kind="thinking")]
    content = b"".join(original) + b'{"kind":"assistant_commentary","text":"half'
    if legacy:
        loose.parent.mkdir(parents=True, exist_ok=True)
        loose.touch()
        loose = loose.replace(paths.responses / loose.name)
        loose.write_bytes(content)
    else:
        put_kept(loose, content)
    monkeypatch.setattr(request_event_routes, "STREAM_CHUNK_READ_MAX_BYTES", 1024)

    with _running_http(paths) as port:
        progress = f"/progress/{REQUEST}"
        events = f"/client/requests/{REQUEST}/events"
        status, first = _get_json(port, progress)
        assert status == 200 and first["next"] == 200
        assert [event["text"] for event in first["events"]] == ["第 1 行", "第 3 行"]
        with _request(port, events) as response:
            assert response.status == 200
            frame = next(frame for frame in _event_frames(response) if frame.get("event") == "progress")
        first_cursor = frame["id"]
        assert frame["data"]["event"]["text"] == "第 1 行"

        with progress_reader.open_request_progress(paths, REQUEST) as opened:
            assert opened.read(len(original[0])) == original[0]
            _seal(paths)
            assert not loose.exists()
            assert opened.read(len(original[1])) == original[1]
        assert not (paths.terminal / f"{REQUEST}.json").exists()

        after_seal = sorted(path.relative_to(paths.root) for path in paths.root.rglob("*.lock"))
        status, second = _get_json(port, f"{progress}?since={first['next']}")
        assert status == 200 and second["next"] == len(original)
        assert [event["text"] for event in second["events"]] == [f"公开第 {row} 行" for row in range(201, 207)]
        assert _get_json(port, f"{progress}?since={second['next']}") == (
            200, {"request_id": REQUEST, "events": [], "next": len(original)})
        assert _get_json(port, progress, user="bob")[0] == 403
        with _request(port, events, user="bob", cursor=first_cursor) as response:
            assert response.status == 403

        with _request(port, events, cursor=first_cursor) as response:
            assert response.status == 200
            resumed = list(_event_frames(response))
        assert all(frame["event"] != "reset" for frame in resumed)
        resumed_rows = [frame["data"]["event"]["text"] for frame in resumed if frame["event"] == "progress"]
        assert resumed_rows == ["第 3 行"] + [f"公开第 {row} 行" for row in range(201, 207)]
        terminal = resumed[-1]
        assert terminal["event"] == "terminal" and terminal["data"]["result"]["status"] == "done"
        cursor = request_event_routes.DurableCursor.parse(terminal["id"])
        assert (cursor.line, cursor.offset) == (len(original), len(b"".join(original)))
        assert "不应公开" not in repr(resumed) and "half" not in repr(resumed)

        observer = NetworkGatewayObserver(SimpleNamespace(config=SimpleNamespace(gateway_auth_token=TOKEN),
            gateway_request_identity=lambda: {"user_id": "alice", "channel": "web"}), f"http://127.0.0.1:{port}")
        observer.cursor = first_cursor
        seen = []
        result = observer(GatewayChunkPollRequest(tmp_path / "client-absent.chunks.jsonl", tmp_path / f"{REQUEST}.json",
            time.time() + WIRE_TIMEOUT, lambda _: None, [0], on_event=lambda event: seen.append(event) is None))
        assert result["status"] == "done"
        assert [event["text"] for event in seen] == resumed_rows
        assert observer.cursor == terminal["id"] and observer.line_cursor == len(original)

        chunks = gateway_chunk_path(paths, REQUEST)
        rows, offset, invalid = progress_reader.read_request_progress_bytes(chunks, len(original[0]), max_bytes=180)
        assert not invalid and offset > len(original[0])
        assert json.loads(rows[0])["kind"] == "thinking"  # CLI 原 typed 白名单接手，保原字节游标。
        assert sorted(path.relative_to(paths.root) for path in paths.root.rglob("*.lock")) == after_seal


@pytest.mark.skipif(os.name == "nt", reason="松散流物理清退需原生 POSIX")
def test_sealed_sse_cursor_pins_verified_record_and_corrupt_index_defers(tmp_path, monkeypatch):
    from agent_py_agent.tests.kept_helpers import put_kept

    with kept_files.writable_process_scope(False):
        _run_sealed_sse_cursor_pins_verified_record_and_corrupt_index_defers(tmp_path, monkeypatch, put_kept)


def _run_sealed_sse_cursor_pins_verified_record_and_corrupt_index_defers(tmp_path, monkeypatch, put_kept):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    loose = _settled_replay(paths)
    put_kept(loose, b"".join(_encode(str(row)) for row in range(40)))
    _seal(paths)
    observed = []
    original = owner_retention.lookup_sealed_receipt

    def track(paths, relative, **kwargs):
        if relative.endswith(".chunks.jsonl"):
            observed.append(kwargs)
        return original(paths, relative, **kwargs)

    monkeypatch.setattr(owner_retention, "lookup_sealed_receipt", track)
    monkeypatch.setattr(request_event_routes, "STREAM_CHUNK_READ_MAX_BYTES", 130)
    reader = request_event_routes.RequestReplayReader(paths, REQUEST)
    count = 0
    while True:
        rows, more = reader.read_page()
        count += len(rows)
        if not more:
            break
    assert count == 40 and observed == [{"no_repair": True}]
    index = paths.root / "archive" / "receipts-index.sqlite3"
    index.write_bytes(b"damaged-index")
    before = {path.name for path in index.parent.iterdir()}
    with pytest.raises(progress_reader.ProgressArchiveUnavailable):
        progress_reader.read_request_progress_lines(paths, REQUEST, 35)
    assert index.read_bytes() == b"damaged-index"
    assert {path.name for path in index.parent.iterdir()} == before


def test_unfinished_terminal_reference_keeps_loose_stream(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _, _, loose = _settled(paths, REQUEST, pending=True)
    loose.write_bytes(_encode("仍然可阅"))
    write_json_file_atomic(paths.processing / f"{REQUEST}.json", {"id": REQUEST, "status": "processing"})
    result = owner_retention.seal_gateway_receipts_slice(paths, before=100, max_entries=8, max_ms=1000)
    assert result["sealed_requests"] == 0 and loose.exists()
    assert progress_reader.read_request_progress_lines(paths, REQUEST, 0)[1] == 1


def test_oversize_archive_source_stays_loose_and_read_is_bounded(tmp_path, monkeypatch):
    from agent_py_agent.tests.kept_helpers import put_kept

    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        _, _, loose = _settled(paths, REQUEST)
        row = _encode("进度" * 30)
        offset = owner_retention._RECEIPT_MAX_FILE_BYTES // len(row) + 1
        put_kept(loose, row * offset)
        report = owner_retention.seal_gateway_receipts_slice(paths, before=100, max_entries=8, max_ms=1000)
        assert report["sealed_requests"] == 0 and loose.exists()
        assert report["deferred_requests"][0]["reason"] == "source_exceeds_read_limit"
        reads = []
        original = progress_reader._read_line_bytes

        def observe(handle, limit):
            data = original(handle, limit)
            reads.append(len(data))
            return data

        monkeypatch.setattr(progress_reader, "_read_line_bytes", observe)
        first, cursor = progress_reader.read_request_progress_lines(paths, REQUEST, 0, limit=5)
        assert len(first) == cursor == 5 and sum(reads) == len(row) * 5


@pytest.mark.skipif(os.name == "nt", reason="松散流物理清退需原生 POSIX")
def test_plugin_host_progress_resumes_signed_position_after_seal(tmp_path):
    from agent_py_agent.agent.plugin_host import streams
    from agent_py_agent.agent.plugin_host.errors import HostAPIError

    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        loose = _settled_replay(paths)
        content = "封存后继续读" * 2000
        loose.write_bytes(_encode(content) + _encode("下一行"))
        facts = {"request_id": REQUEST, "terminal": {"status": "succeeded"}}
        event, position, more = streams.request_progress(paths, facts, {})
        assert more and position["content_offset"] > 0 and position["line_sha256"]
        parts = [event[1]["text"]]
        _seal(paths)
        assert not loose.exists()
        while more:
            event, position, more = streams.request_progress(paths, facts, position)
            if event:
                parts.append(event[1]["text"])
        assert "".join(parts) == content + "下一行"
        assert position["offset"] == len(_encode(content) + _encode("下一行"))
        with pytest.raises(HostAPIError) as rejected:
            streams.request_progress(paths, facts, dict(position, sha256="0" * 64))
        assert rejected.value.code == "CURSOR_EXPIRED"


def test_real_tui_ask_freezes_first_chunk_replay_offer(tmp_path, monkeypatch):
    from functools import partial

    from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
        supports_sealed_chunk_replay,
    )
    from agent_py_agent.agent.gateway_parts.request_http_client import post_gateway_ask
    from agent_py_agent.cli.chat_parts.gateway_client import ChatRequestContent, submit_chat_request
    from agent_py_agent.tests.test_local_ask_owner_transport import _client, _http_case

    with _http_case(tmp_path, monkeypatch) as (agent, _, server):
        client = _client(agent, server)

        workspace = client.gateway_request_workspace()

        def submit_legacy(message):
            return submit_gateway_ask(
                server.paths,
                params=GatewayAskParams(
                    prompt="测试原进度", chat_session_id="replay", client_message_id=message, agent=client,
                    workspace_root=workspace["cwd"], workspace_roots=workspace["roots"],
                ),
                submit_request=partial(post_gateway_ask, client),
            )[0]

        def submit_current(message):
            return submit_chat_request(
                server.paths,
                ChatRequestContent(prompt="测试原进度", inject=[], prompt_files=[], save=True, show_prompt=False,
                                   resume_context=None, chat_session_id="replay", client_message_id=message),
                client,
            )[0]

        old_request = submit_legacy("legacy-first")
        assert submit_current("legacy-first") == old_request
        old_receipt = read_gateway_input_receipt(server.paths, old_request)
        assert not supports_sealed_chunk_replay(old_receipt.prepared_request)

        new_request = submit_current("current-first")
        assert submit_legacy("current-first") == new_request
        new_receipt = read_gateway_input_receipt(server.paths, new_request)
        assert supports_sealed_chunk_replay(new_receipt.prepared_request)
        assert new_receipt.prepared_request["client_capabilities"]["chunk_replay_protocol"] == "sealed_v1"


@pytest.mark.parametrize("bad", [True, 1, "SEALED_V1", ["sealed_v1"], {"value": "sealed_v1"}])
def test_unknown_chunk_replay_offer_cannot_be_frozen(bad):
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskExecutionOptions,
        supports_sealed_chunk_replay,
    )

    options = GatewayAskExecutionOptions.from_payload({"client_capabilities": {"chunk_replay_protocol": bad}})
    assert not options.sealed_chunk_replay
    assert not supports_sealed_chunk_replay(options.to_payload())
