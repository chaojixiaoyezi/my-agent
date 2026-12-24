"""旧终态诊断迁移和原恢复索引隔离的私有目录回归。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.gateway_parts.durable_commit import TERMINAL_COMMIT_TOKEN
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path
from agent_py_agent.agent.gateway_parts.queue_service import archive_request
from agent_py_agent.agent.gateway_parts.recovery import (
    _same_terminal_response,
    _terminal_projection_file_stamp,
    _terminal_projection_marker_path,
    mark_gateway_terminal_projection_complete,
    repair_gateway_terminal_projections,
)
from agent_py_agent.agent.gateway_parts import recovery as _recovery_mod
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    projection_file_stamp,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes
from agent_py_agent.tests.test_hc65_terminal_replay_and_request_episodes import _claim


def _archived(tmp_path, *, error_code=None):
    agent, paths, claim = _claim(tmp_path)
    request_id = claim.request_id
    response = {"id": request_id, "ok": True, "status": "done", "response": "已冻结"}
    if error_code is not None:
        response = {"id": request_id, "ok": False, "status": "failed", "error": "已冻结", "error_code": error_code}
    archived = archive_request(
        paths, claim.path, paths.failed if error_code is not None else paths.done, request_id, terminal_response=response,
        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
    )
    assert archived.terminal_committed
    canonical = archived.terminal_path
    payload = read_json_file(canonical)
    proof = {"schema_version": "gateway_capability_closeout.v1", "request_id": request_id,
             "owner_id": agent.home_paths.owner_id, "parent_task_id": request_id,
             "reason": "parent_turn_ended", "acknowledged": True, "requests": {}, "terminal_response": response,
             **{key: payload[key] for key in ("execution_attempt_id", "lease_epoch", "lease_owner")}}
    return agent, paths, canonical, dict(payload, capability_closeout=proof), response


def _cycle(paths, agent):
    return repair_gateway_terminal_projections(paths, agent=agent)


def _cursor(paths):
    cursor_path = paths.root / "projection_state" / "terminal_cursor.json"
    if kept_files.is_enabled(paths.root, scope="gateway"):
        return dict(_recovery_mod._KEPT_TERMINAL_CURSORS.get(cursor_path, {}))
    return read_json_file(cursor_path)


@pytest.mark.parametrize(("originally_tokenless", "error_code"), [
    (True, "TRANSIENT_ERROR"),
    (True, "ACTIVE_TURN_OUTCOME_UNCERTAIN"),
    (False, "TRANSIENT_ERROR"),
])
def test_old_isolated_version_retries_matcher_once_and_preserves_original_authority(
    tmp_path, monkeypatch, originally_tokenless, error_code,
):
    with kept_files.writable_process_scope(False):
        _run_old_isolated_version_retries_matcher_once(tmp_path, monkeypatch, originally_tokenless, error_code)


def _run_old_isolated_version_retries_matcher_once(
    tmp_path, monkeypatch, originally_tokenless, error_code,
):
    from agent_py_agent.agent.gateway_parts import recovery

    agent, paths, canonical, old, response = _archived(tmp_path, error_code=error_code)
    if originally_tokenless:
        old.pop(TERMINAL_COMMIT_TOKEN)
    request_id = canonical.stem
    chunk = gateway_chunk_path(paths, request_id)
    chunk.write_text('{"seq":1}\n', encoding="utf-8")
    destination = paths.failed / chunk.name
    old["terminal_response"] = dict(response, chunk_stream_path=str(destination), input_settlement_errors=1)
    write_json_file_atomic(canonical, old)
    write_json_file_atomic(paths.failed / canonical.name, old)
    index = RecoveryPendingIndex(paths.root)
    index.refresh("terminal", paths.terminal, force=True)
    [(key, version)] = index.page("terminal")
    stamp = projection_file_stamp(canonical)
    assert index.quarantine("terminal", key, version, stamp)
    # 发布前隔离行未带匹配规则标签。直接构造原索引格式，不造正文或提交令牌。
    with index.connect() as db:
        db.execute("UPDATE entries SET stamp=? WHERE kind='terminal' AND request_id=?", (stamp, key))
    assert index.page("terminal") == ()
    assert index.quarantined_page("terminal") == ((key, version),)

    def unexpected(*args, **kwargs):
        pytest.fail("补投影期间调用了模型")

    settled = []
    native_settle = recovery._settle_recovered_guidance

    def observe_settlement(turn_id, payload, terminal_response, *args, **kwargs):
        settled.append((turn_id, terminal_response))
        return native_settle(turn_id, payload, terminal_response, *args, **kwargs)

    monkeypatch.setattr(agent, "run", unexpected)
    monkeypatch.setattr(recovery, "_settle_recovered_guidance", observe_settlement)
    for _ in range(5):
        _, errors = _cycle(paths, agent)
        assert not errors
        if _cursor(paths)["caught_up"]:
            break
    assert _cursor(paths)["caught_up"] is True
    assert _cursor(paths)["settlement_pending"] is False
    assert _cursor(paths)["quarantined"] == 0
    final = read_json_file(canonical)
    assert final["terminal_response"] == response
    assert final["capability_closeout"] == old["capability_closeout"]
    assert final.get(TERMINAL_COMMIT_TOKEN) == old.get(TERMINAL_COMMIT_TOKEN)
    metadata = final["terminal_response_migration"]
    assert metadata["input_settlement_errors"] == 1
    assert metadata["chunk_stream_path"] == str(destination)
    assert metadata["previous_sha256"] != metadata["verified_sha256"]
    assert kept_bytes(destination).decode("utf-8") == '{"seq":1}\n'
    assert index.quarantined_page("terminal") == ()
    _, errors = _cycle(paths, agent)
    assert not errors
    assert read_json_file(canonical) == final
    assert settled == [(request_id, response)]


@pytest.mark.parametrize("diagnostic", [-1, True, False, 1.0, "1", None, [], {}])
def test_negative_or_nonnative_counts_remain_exact_mismatches(tmp_path, diagnostic):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path)
    frozen = {"id": "example", "ok": True, "response": "已冻结"}
    observed = dict(frozen, input_settlement_errors=diagnostic)
    assert not _same_terminal_response(paths, "example", observed, frozen)


def test_additive_metadata_cannot_mask_replaced_existing_field_or_answer(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path)
    frozen = {"id": "example", "ok": True, "response": "已冻结", "number": 1}
    assert _same_terminal_response(paths, "example", dict(frozen, input_settlement_errors=2), frozen)
    assert _same_terminal_response(paths, "example", dict(frozen, input_settlement_errors=0), frozen)
    assert not _same_terminal_response(None, "example", dict(frozen, input_settlement_errors=2), frozen)
    assert not _same_terminal_response(paths, "example", dict(frozen, input_settlement_errors=2, number=True), frozen)
    assert not _same_terminal_response(paths, "example", dict(frozen, input_settlement_errors=2, response="改写"), frozen)
    assert not _same_terminal_response(paths, "example", dict(frozen, input_settlement_errors=2),
                                       dict(frozen, input_settlement_errors=1))


@pytest.mark.parametrize("unsettled", ["none", "no_token", "no_confirmation", "pending", "hot_request"])
def test_same_bad_version_is_not_reported_twice_and_unsettled_authority_stays_visible(tmp_path, unsettled):
    agent, paths, canonical, payload, response = _archived(tmp_path)
    request_id = canonical.stem
    write_json_file_atomic(paths.responses / canonical.name, response)
    marker_path = mark_gateway_terminal_projection_complete(paths, request_id, response, settlement_pending=False)
    marker = read_json_file(marker_path)

    bad = dict(payload, terminal_response=dict(response, input_settlement_errors=True))
    if unsettled == "no_token":
        bad.pop(TERMINAL_COMMIT_TOKEN)
        marker.pop(TERMINAL_COMMIT_TOKEN)
    if unsettled == "no_confirmation":
        marker.pop(TERMINAL_COMMIT_TOKEN)
    if unsettled == "pending":
        marker["settlement_pending"] = True
    if unsettled == "hot_request":
        write_json_file_atomic(paths.processing / canonical.name, payload)
    write_json_file_atomic(canonical, bad)
    marker.update(display_derivation_version=0, canonical_stamp=_terminal_projection_file_stamp(canonical))
    write_json_file_atomic(marker_path, marker)

    _, errors = _cycle(paths, agent)
    [error] = errors
    assert error["quarantined"] is True
    index = RecoveryPendingIndex(paths.root)
    [(key, version)] = index.quarantined_page("terminal")
    for _ in range(4):
        assert _cycle(paths, agent)[1] == []
    cursor = _cursor(paths)
    assert cursor["caught_up"] is True
    # 游标只报告本轮可运行欠账，原件和隔离票仍在，不能当作结算成功。
    assert cursor["settlement_pending"] is False
    assert cursor["quarantined"] == 1
    assert index.quarantined_page("terminal") == ((key, version),)
    assert read_json_file(canonical) == bad

    # 文件变化由原有审计发现。新版本必须重新裁决，旧版本仍不能被重新报告。
    changed = dict(bad, terminal_response=dict(response, input_settlement_errors="invalid"))
    raw_changed = json.dumps(changed, ensure_ascii=False).encode("utf-8")
    if kept_files.will_use_kept(canonical):
        kept_files.write(canonical, raw_changed)
    else:
        canonical.write_bytes(raw_changed)
    _, errors = _cycle(paths, agent)
    assert len(errors) == 1 and errors[0]["quarantined"] is True
    [(same, new_version)] = index.quarantined_page("terminal")
    assert same == key and new_version > version
    assert _cycle(paths, agent)[1] == []


@pytest.mark.parametrize("exact_capability_proof", [False, True])
def test_invalid_frozen_chunk_target_is_rejected_before_any_business_settlement(tmp_path, monkeypatch,
                                                                            exact_capability_proof):
    from agent_py_agent.agent.gateway_parts import input_delivery_service, recovery

    agent, paths, canonical, payload, response = _archived(tmp_path)
    request_id = canonical.stem
    source = gateway_chunk_path(paths, request_id)
    source.write_text('{"seq":1}\n', encoding="utf-8")
    invalid = dict(response, chunk_stream_path=str(paths.failed / source.name))
    payload["terminal_response"] = invalid
    if exact_capability_proof:
        payload["capability_closeout"]["terminal_response"] = invalid
    else:
        payload.pop("capability_closeout")
    write_json_file_atomic(canonical, payload)
    archived_projection = paths.done / canonical.name
    response_path = paths.responses / canonical.name
    marker = _terminal_projection_marker_path(paths, request_id)
    originals = {path: path.read_bytes() if path.exists() else None
                 for path in (canonical, source, archived_projection, response_path, marker)}
    reached = []

    def unexpected(*args, **kwargs):
        reached.append(True)
        raise AssertionError("终态目标无效时触发了结算或发布")

    monkeypatch.setattr(recovery, "_settle_recovered_guidance", unexpected)
    monkeypatch.setattr(recovery, "_recover_parent_capability_closeout", unexpected)
    monkeypatch.setattr(recovery, "_finish_gateway_conversation_claim", unexpected)
    monkeypatch.setattr(recovery, "_commit_gateway_terminal_request", unexpected)
    monkeypatch.setattr(input_delivery_service, "settle_gateway_inputs_for_turn", unexpected)
    _, errors = _cycle(paths, agent)
    [error] = errors
    assert error["quarantined"] is True
    assert error["effect_outcome"] == "not_started"
    assert "chunk_stream_path" in error["reason"]
    assert reached == []
    assert {path: path.read_bytes() if path.exists() else None for path in originals} == originals
    assert not (paths.failed / source.name).exists()
