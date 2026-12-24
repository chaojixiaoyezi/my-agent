"""I12 的 58 条现场终态结构回放，使用合成请求身份及可唤醒根。"""
from __future__ import annotations

import json
from collections import Counter

import pytest

from agent_py_agent.agent.gateway_parts.io import (
    GATEWAY_REQUEST_FINGERPRINT_SCHEMA,
    gateway_request_fingerprint,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.response_renderer import (
    read_gateway_terminal_envelope_report,
    read_gateway_terminal_response_file,
    validate_gateway_terminal_envelope_report,
)

# 从 58 个严格匹配的现场 canonical/目录/public 三联读取。按槽排序，仅保留脱敏结构。
# 精确来源摘要和现场数量见 controls/evidence/I12_PLAN.md。
_ROWS = (
    ('w01', 'failed', 3, 1795241077.754603, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w02', 'failed', 3, 1795241036.176867, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w03', 'done', 1, 1795238714.539086, 'waiting', 'completed', '已完成', '', (True, True, 'replay-root-w03')),
    ('w04', 'failed', 3, 1795240979.80589, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w05', 'failed', 3, 1795241014.253582, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w06', 'failed', 3, 1795241048.255292, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w07', 'failed', 3, 1795240698.461549, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w08', 'failed', 3, 1795240876.485909, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w09', 'failed', 3, 1795240906.680059, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w10', 'failed', 3, 1795240563.298421, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w11', 'failed', 3, 1795240904.9745579, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w12', 'failed', 3, 1795240929.499543, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w13', 'failed', 3, 1795240833.4946291, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w14', 'failed', 3, 1795240935.300003, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w15', 'failed', 3, 1795240564.165967, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w16', 'failed', 3, 1795240944.308513, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w17', 'failed', 3, 1795240461.406569, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w18', 'failed', 3, 1795240987.206383, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w19', 'failed', 3, 1795240950.222673, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w20', 'failed', 3, 1795240678.895634, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w21', 'failed', 3, 1795240881.176683, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w22', 'failed', 3, 1795240818.8906, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w23', 'failed', 3, 1795241003.841908, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w24', 'failed', 3, 1795241065.614017, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w25', 'failed', 3, 1795240822.9874098, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w26', 'failed', 3, 1795241055.0036778, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w27', 'failed', 3, 1795240908.0763452, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w28', 'failed', 3, 1795240873.006273, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w29', 'failed', 3, 1795240498.1046631, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w30', 'failed', 3, 1795240839.003073, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w31', 'failed', 3, 1795240526.395966, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w32', 'failed', 3, 1795240905.822599, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w33', 'failed', 3, 1795240831.222193, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w34', 'failed', 3, 1795240993.1940968, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w35', 'failed', 3, 1795240757.298666, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w36', 'failed', 3, 1795240693.0161762, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w37', 'failed', 3, 1795240914.280019, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w38', 'failed', 3, 1795240906.298151, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w39', 'failed', 3, 1795240739.228842, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w40', 'failed', 3, 1795240979.326207, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w41', 'failed', 3, 1795240768.0576398, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w42', 'failed', 3, 1795240558.679754, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w44', 'failed', 3, 1795240998.6019359, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w45', 'failed', 3, 1795240794.6182148, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w46', 'failed', 3, 1795240802.217661, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w47', 'done', 1, 1795237763.2562618, 'waiting', 'completed', '已完成', '', (True, True, 'replay-root-w47')),
    ('w48', 'failed', 3, 1795240900.061467, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w49', 'failed', 3, 1795240761.7184188, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w51', 'failed', 3, 1795240729.65596, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w52', 'failed', 3, 1795240963.88936, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w53', 'failed', 3, 1795241008.688473, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w54', 'failed', 3, 1795240856.1448052, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w55', 'failed', 3, 1795240756.7721112, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w56', 'failed', 3, 1795240936.782041, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w57', 'failed', 3, 1795240907.932009, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w58', 'failed', 3, 1795240684.7136042, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w59', 'failed', 3, 1795240736.846025, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
    ('w60', 'failed', 3, 1795240955.259883, 'waiting', 'failed', '执行失败', 'TRANSIENT_ERROR', ()),
)


def _legacy_row(row: tuple) -> dict:
    slot, status, attempts, ended, outer, phase, message, code, work = row
    request_id = f"replay-{slot}"
    response = {
        "id": request_id, "status": status, "ok": status == "done", "attempts": attempts,
        "status_phase": phase, "status_message": message, "error_code": code, "ended_at": ended,
    }
    if work:
        response["foreground_work"] = dict(zip(("foreground_ended", "work_pending", "wakeable_root"), work))
    record = {
        "id": request_id, "kind": "ask", "prompt": "synthetic I12 replay",
        "schema_version": "gateway_terminal_request.v1", "status": status, "ok": status == "done",
        "status_phase": outer, "status_message": "等待执行", "turn_phase": "closed",
        "terminal_response": response,
    }
    record["request_fingerprint_schema"] = GATEWAY_REQUEST_FINGERPRINT_SCHEMA
    record["request_fingerprint"] = gateway_request_fingerprint(record, request_id)
    return record


def _assert_display(projected: dict, original: dict) -> None:
    response = original["terminal_response"]
    assert projected["status_phase"] == response["status_phase"]
    assert projected["status_message"] == response["status_message"]
    assert projected["terminal_response"] == response
    if "foreground_work" in response:
        assert projected["foreground_work"] == response["foreground_work"]
        assert projected["foreground_work"] is not response["foreground_work"]
        assert projected["foreground_work"]["work_pending"] is True
        assert projected["foreground_work"]["wakeable_root"]
    else:
        assert "foreground_work" not in projected


def test_canonical_snapshot_replays_all_58_real_terminal_shapes_and_leaves_w50_waiting(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    seen = Counter()
    originals = {}
    for row in _ROWS:
        original = _legacy_row(row)
        name = original["id"] + ".json"
        path = paths.terminal / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(original), encoding="utf-8")
        originals[path] = path.read_bytes()
        snapshot = read_gateway_terminal_envelope_report(path)
        assert snapshot.load_error is None
        _assert_display(snapshot.payload, original)
        assert read_gateway_terminal_response_file(path) == original["terminal_response"]
        seen[(snapshot.payload["status"], bool(snapshot.payload.get("foreground_work")))] += 1
    assert seen == {("failed", False): 56, ("done", True): 2}
    assert tuple(row[0] for row in _ROWS if row[1] == "done") == ("w03", "w47")
    pending = paths.inbox / "replay-w50.json"
    pending.parent.mkdir(parents=True)
    pending.write_text('{"id":"replay-w50","status":"pending","status_phase":"waiting"}', encoding="utf-8")
    assert read_gateway_terminal_envelope_report(paths.terminal / pending.name).payload == {}
    assert json.loads(pending.read_bytes())["status_phase"] == "waiting"
    assert all(path.read_bytes() == data for path, data in originals.items())
    assert not list(tmp_path.rglob("*.lock"))


def test_projection_rejects_invalid_fingerprint_before_deriving_terminal_display():
    original = _legacy_row(_ROWS[0])
    original["prompt"] = "a different request"
    result = validate_gateway_terminal_envelope_report(original, request_id=original["id"])
    assert result.load_error is not None
    assert result.payload == {}


@pytest.mark.parametrize("status,phase", [("cancelled", "interrupted"), ("failed", "failed"), ("done", "completed")])
def test_old_terminal_missing_inner_phase_uses_structured_outcome(status, phase):
    original = _legacy_row(_ROWS[0])
    response = original["terminal_response"]
    response.update(status=status, ok=status == "done")
    response.pop("status_phase")
    response.pop("status_message")
    original["foreground_work"] = {"work_pending": True, "wakeable_root": "stale"}
    result = validate_gateway_terminal_envelope_report(original, request_id=original["id"])
    assert result.payload["status_phase"] == phase
    assert result.payload["status_message"] != original["status_message"]
    assert "foreground_work" not in result.payload
    assert "status_phase" not in response and "status_message" not in response


def test_terminal_response_with_message_but_no_phase_preserves_canonical_message():
    original = _legacy_row(_ROWS[0])
    response = original["terminal_response"]
    response.pop("status_phase")
    response["status_message"] = "请求因阶段性故障结束"
    result = validate_gateway_terminal_envelope_report(original, request_id=original["id"])
    assert result.payload["status_phase"] == "failed"
    assert result.payload["status_message"] == response["status_message"]


def test_writer_and_maintenance_rebuild_display_without_rewriting_the_58_canonicals(tmp_path):
    from agent_py_agent.agent.gateway_parts import recovery

    paths = gateway_paths_from_root(tmp_path)
    examples = []
    for row in _ROWS:
        original = _legacy_row(row)
        response = original["terminal_response"]
        request_id = original["id"]
        constructed = recovery._terminal_gateway_request_payload(request_id, original, response)
        _assert_display(constructed, original)
        name = request_id + ".json"
        canonical = paths.terminal / name
        projection = getattr(paths, original["status"]) / name
        write_json_file_atomic(canonical, original)
        write_json_file_atomic(projection, original)
        write_json_file_atomic(paths.responses / name, response)
        # 原 marker 判断三个 stamps 已就绪，旧投影语义仍需交维护器复验。
        marker = {
            "schema_version": "gateway_terminal_projection_complete.v1",
            "request_id": request_id,
            "projection_folder": projection.parent.name,
            "canonical_stamp": recovery._terminal_projection_file_stamp(canonical),
            "projection_stamp": recovery._terminal_projection_file_stamp(projection),
            "response_stamp": recovery._terminal_projection_file_stamp(paths.responses / name),
        }
        write_json_file_atomic(recovery._terminal_projection_marker_path(paths, request_id), marker)
        examples.append((original, projection, canonical, canonical.read_bytes()))

    repaired = 0
    for round_index in range(12):
        count, errors = recovery.repair_gateway_terminal_projections(
            paths, agent=None, limit=8, full_scan=round_index == 0,
        )
        assert errors == []
        assert count <= 8
        repaired += count
        if repaired == 58:
            break
    assert repaired == 58
    for original, projection, canonical, frozen in examples:
        _assert_display(json.loads(projection.read_bytes()), original)
        assert canonical.read_bytes() == frozen
        assert recovery._terminal_projection_marker_matches(paths, canonical)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=8) == (0, [])


def test_real_gateway_client_reads_all_terminal_phases_and_waiting_separately(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    identity = {"user_id": "replay-user", "channel": "feishu"}
    rows = []
    for sample in _ROWS:
        original = _legacy_row(sample)
        original["user_id"] = identity["user_id"]
        original["metadata"] = identity
        request_id = original["id"]
        original["request_fingerprint"] = gateway_request_fingerprint(original, request_id)
        path = paths.terminal / (request_id + ".json")
        write_json_file_atomic(path, original)
        rows.append((original, path, path.read_bytes()))
    write_json_file_atomic(paths.inbox / "replay-w50.json", {
        "id": "replay-w50", "status": "pending", "status_phase": "waiting",
        "user_id": identity["user_id"], "metadata": identity,
    })

    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        assert server.server is not None
        port = server.server.server_address[1]
        client = NetworkGatewayObserver(SimpleNamespace(
            config=agent.config,
            gateway_request_identity=lambda: identity,
            gateway_network_headers=lambda: GatewayClientCredentials(agent.home_paths.root).headers(),
        ), f"http://127.0.0.1:{port}")
        for original, path, before in rows:
            status, result = client.request_json("GET", f"/result/{original['id']}")
            response = original["terminal_response"]
            assert status == 200, result
            if response.get("foreground_work"):
                assert result["status"] == result["status_phase"] == "work_pending"
                assert result["ok"] is False and result["turn_phase"] == "closed"
                assert result["error_code"] == result["error"] == ""
            else:
                assert result["status"] == response["status"]
                assert result["status_phase"] == response["status_phase"]
                assert result["status_message"] == response["status_message"]
            assert path.read_bytes() == before
        status, waiting = client.request_json("GET", "/result/replay-w50")
        assert status == 202 and waiting["status_phase"] == "waiting"
    finally:
        server.stop()


def test_both_file_cli_observers_finish_from_the_only_sealed_terminal(tmp_path, monkeypatch):
    import time

    from agent_py_agent.agent.gateway_parts import owner_retention
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli import gateway_client as ask_client
    from agent_py_agent.cli.chat_parts import gateway_client as chat_client
    from agent_py_agent.tests.test_scale_s7_gateway_sealer_anchor_and_optin import _seal, _settled

    paths = gateway_paths_from_root(tmp_path)
    request_id = "sealed-cli-request"
    with kept_files.writable_process_scope(False):
        _, expected = _settled(paths, request_id)
        _seal(paths)
    terminal = paths.terminal / f"{request_id}.json"
    chunks = paths.processing / f"{request_id}.chunks.jsonl"
    assert not terminal.exists() and not (paths.responses / terminal.name).exists()

    terminal_key = f"requests/terminal/{terminal.name}"
    allowed_keys = {
        terminal_key,
        f"requests/done/{chunks.name}",
        f"requests/failed/{chunks.name}",
        f"responses/{chunks.name}",
    }

    def durable_files():
        return {
            path.relative_to(paths.root): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
            for path in paths.root.rglob("*")
            if path.is_file()
            and path.name != "gateway_state.sqlite3-shm"
            and not (path.name == "gateway_state.sqlite3-wal" and path.stat().st_size == 0)
        }

    kept_files.close_connections(paths.root)
    before = durable_files()
    lookup = owner_retention.lookup_sealed_receipt
    observations = []

    def observe(root, relative, *, no_repair=False, deadline=None):
        assert root.root == paths.root
        assert relative in allowed_keys
        assert no_repair is True
        observations.append(relative)
        return lookup(root, relative, no_repair=no_repair, deadline=deadline)

    def reject_writer(*args, **kwargs):
        pytest.fail("CLI 观察器不应进入封存索引写入或重建入口")

    monkeypatch.setattr(owner_retention, "lookup_sealed_receipt", observe)
    monkeypatch.setattr(owner_retention, "_receipt_index", reject_writer)
    monkeypatch.setattr(owner_retention, "_rebuild_receipt_index", reject_writer)
    with kept_files.writable_process_scope(False):
        ask_result = ask_client._wait_for_gateway_response(ask_client.GatewayPollRequest(
            chunks, terminal, time.time() + 0.3, ask_client.ThinkingSpinner(), False,
        ))
        ask_observations = tuple(observations)
        observations.clear()
        chat_result = chat_client.poll_gateway_chunks(chat_client.GatewayChunkPollRequest(
            chunks, terminal, time.time() + 0.3, lambda _text: None, [0],
        ))
    assert ask_result.payload == chat_result == expected
    assert ask_observations.count(terminal_key) == 1
    assert observations.count(terminal_key) == 1
    kept_files.close_connections(paths.root)
    assert durable_files() == before


@pytest.mark.parametrize("folder", ["processing", "inbox"])
def test_hot_file_cli_poll_skips_cold_terminal_lookup(tmp_path, monkeypatch, folder):
    from agent_py_agent.agent.gateway_parts import owner_retention, response_renderer

    paths = gateway_paths_from_root(tmp_path)
    request_id = "still-working"
    terminal = paths.terminal / f"{request_id}.json"
    hot = getattr(paths, folder) / terminal.name
    hot.parent.mkdir(parents=True, exist_ok=True)
    hot.write_text('{"id":"still-working","status_phase":"waiting"}', encoding="utf-8")

    def unexpected(*args, **kwargs):
        pytest.fail("热记录仍在途时不应查封存终态")

    monkeypatch.setattr(owner_retention, "lookup_sealed_receipt", unexpected)
    assert response_renderer.read_gateway_terminal_response_file_when_ready(
        terminal, state=response_renderer.GatewayResponsePollState(), request_id=request_id,
    ) == {}
