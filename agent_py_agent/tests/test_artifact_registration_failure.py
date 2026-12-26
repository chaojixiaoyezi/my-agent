"""文件成功后登记拒写的回执，以及仅剩不完整末行的原登记。"""
import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_call_archive_record import (
    archive_tool_call_record,
    archive_tool_output_projection,
)
from agent_py_agent.agent.agent_core.tool_context.reducer import render_tool_result_for_live_prompt
from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallRecordParams
from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.artifacts import registry_locator as locator
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult, ToolSuccessFacts
from agent_py_agent.tests import test_ask_flush as ask
from agent_py_agent.tests._tool_runtime_harness import canonical_history_call
from agent_py_agent.tests.test_artifact_locator_flush import _OWNERS, _request
from agent_py_agent.tests.test_artifact_registry import _empty_tool_loop_params


def _disk_full(monkeypatch, *, partial, short=False):
    write = os.write
    failed = []

    def deny(fd, data):
        if failed and failed[-1] == fd or b'"schema_version": "artifact_registry.v1"' in bytes(data):
            if partial and not failed:
                failed.append(fd)
                return write(fd, data[:51])
            failed.append(None)
            if short:
                return 0
            raise OSError(errno.ENOSPC, "no space left on device")
        return write(fd, data)

    monkeypatch.setattr(os, "write", deny)
    return failed


@pytest.mark.parametrize("channel", ["tui", "feishu"])
@pytest.mark.parametrize("reason", ["ENOSPC", "ShortWriteError"])
def test_registration_refusal_reaches_tool_answer(tmp_path, monkeypatch, channel, reason):
    agent = ask._owner_agent(tmp_path, channel)
    paths = ask.gateway_paths(agent)
    with ask.kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        ask.kept_files.enable_gateway_on_startup(paths.root)
        ask.ensure_gateway_folders(paths)
        model = ask._Append(["只写一次"])
        monkeypatch.setattr(ask.http, "post_json", model)
        failed = _disk_full(monkeypatch, partial=False, short=reason == "ShortWriteError")
        rid = ask._question(agent, paths, channel, pool, "在工作区 fixture.txt 追加只写一次")
        assert failed and model.main_calls == 2
        root = Path(ask.read_json_file(paths.terminal / f"{rid}.json")["conversation_runtime"]["task_path"])
        assert (root.parents[2] / "fixture.txt").read_text() == "只写一次\n"
        assert not registry.latest_artifact_records(root)
        answer = model.prompts[-1]
        assert "ARTIFACT_REGISTRATION_FAILED" in answer
        assert "文件已写" in answer and "未登记" in answer and reason in answer
        assert "不要重复" in answer


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("kind", ["read_artifact", "path", "source_ref", "deleted"])
def test_registration_reports_only_the_effect_on_this_path(tmp_path, monkeypatch, owner, kind):
    request = _request(tmp_path / "owners" / owner, owner, "prior")
    path = request.path
    original = path.stat()
    agent = SimpleNamespace(root=request.workspace_root, config=SimpleNamespace())
    params = _empty_tool_loop_params()
    tool = "read_artifact" if kind == "read_artifact" else "file_operation"
    call = canonical_history_call(tool, {}, run_id=params.run_id)
    output = "检查文件"
    details = {}
    if kind == "read_artifact":
        output = json.dumps({"reads_artifact_body": True, "artifact_ref": str(path)})
    elif kind == "deleted":
        path.unlink()
        details["artifact_refs"] = [{"path": str(path), "status": "deleted"}]
    elif kind == "source_ref":
        target = path.with_name("copy")
        size = target.write_bytes(path.read_bytes())
        details.update(source_ref=str(path), target_path=str(target), bytes_written=size)
    else:
        details.update(path=str(path))
    outcome = ToolHandlerOutcome(tool, True, output, result_envelope=details)
    projection = archive_tool_output_projection(agent, params, call, outcome)
    result = ToolResult.succeeded(call, output, facts=ToolSuccessFacts(
        refs=projection.refs, metadata={**projection.metadata, "handler_details": details}))
    _disk_full(monkeypatch, partial=False)
    row = archive_tool_call_record(agent, ToolCallRecordParams(
        params=params, tool_rounds=1, idx=1, call=call, result=result))
    answer = render_tool_result_for_live_prompt(result, row)
    effects = [item["effect_outcome"] for item in row["artifact_registration_failures"]]
    assert "ENOSPC" in answer
    if kind == "deleted":
        assert effects == ["deleted"] and "文件已删除" in answer
    else:
        assert effects == (["reference_only", "file_written"] if kind == "source_ref" else ["reference_only"])
        assert "引用登记未确认" in answer and "文件已写" not in answer and "文件已删除" not in answer
        assert path.stat().st_mtime_ns == original.st_mtime_ns and path.read_text() == "prior"


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("cut", ["short_write", "cut_utf8", "opening", "nested", "complete"])
def test_unfinished_final_line_does_not_hide_other_files(tmp_path, monkeypatch, caplog, owner, cut):
    home = tmp_path / "owners" / owner
    request = _request(home, owner, "first")
    root = request.workspace_root
    ledger = registry.registry_path(root)
    first = registry.register_artifact(request)
    original = ledger.read_bytes()
    other = root / "other"
    other.write_text("独立")
    if cut == "short_write":
        with monkeypatch.context() as patch:
            _disk_full(patch, partial=True)
            with pytest.raises(OSError) as exc:
                registry.register_artifact(replace(request, path=other))
            assert exc.value.errno == errno.ENOSPC
    elif cut == "complete":
        ledger.write_bytes(original[:-1])
    else:
        with ledger.open("ab") as target:
            target.write({"opening": b"{", "cut_utf8": b'{"agent_id": "\xe4',
                          "nested": b'{"agent_id": "run", "metadata": {}'}[cut])
    before = ledger.read_bytes()
    caplog.clear()
    report = registry.latest_artifact_records_report(root, max_bytes=64 * 1024)
    assert not report.errors and report.records == {first.artifact_id: first}
    assert registry.bounded_registry_report(ledger.read_bytes()).records == report.records
    assert registry.resolve_artifact_record(root, first.artifact_id) == first
    assert ledger.read_bytes() == before
    second = registry.register_artifact(replace(request, path=other))
    after = ledger.read_bytes()
    assert after.startswith(before)
    assert after[len(before):].splitlines()[0] == b""
    found = {first.artifact_id: first, second.artifact_id: second}
    assert registry.latest_artifact_records(root) == found
    assert registry.bounded_registry_report(after).records == found
    bounded = registry.latest_artifact_records_report(root, max_bytes=64 * 1024)
    assert bounded.records == found and not bounded.errors
    assert bounded.rows_read == (2 if cut == "complete" else 3)
    # 只报告补过哪一处换行。仅凭末字节是右括号无法断定整个对象已完成。
    assert caplog.text.count("ARTIFACT_REGISTRY_INCOMPLETE_TAIL") == 1
    assert f"offset={len(before)} action=closed_missing_lf" in caplog.text
    assert ledger.read_bytes() == after
    # 带完整换行的坏行和中间损坏仍阻断，不得把前一个版本当成最新版。
    ledger.write_bytes(original + b'{"bad":\n' + original)
    assert registry.latest_artifact_records_report(root, max_bytes=64 * 1024).errors
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
