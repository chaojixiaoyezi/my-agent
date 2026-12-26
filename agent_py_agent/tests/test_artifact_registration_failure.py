"""文件成功后登记拒写的回执，以及仅剩不完整末行的原登记。"""
import errno
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.artifacts import registry_locator as locator
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.tests import test_ask_flush as ask
from agent_py_agent.tests.test_artifact_locator_flush import _OWNERS, _request


def _disk_full(monkeypatch, *, partial):
    write = os.write
    failed = []

    def deny(fd, data):
        if failed and failed[-1] == fd or b'"schema_version": "artifact_registry.v1"' in bytes(data):
            if partial and not failed:
                failed.append(fd)
                return write(fd, data[:51])
            failed.append(None)
            raise OSError(errno.ENOSPC, "no space left on device")
        return write(fd, data)

    monkeypatch.setattr(os, "write", deny)
    return failed


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_registration_refusal_reaches_tool_answer(tmp_path, monkeypatch, channel):
    agent = ask._owner_agent(tmp_path, channel)
    paths = ask.gateway_paths(agent)
    with ask.kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        ask.kept_files.enable_gateway_on_startup(paths.root)
        ask.ensure_gateway_folders(paths)
        model = ask._Append(["只写一次"])
        monkeypatch.setattr(ask.http, "post_json", model)
        failed = _disk_full(monkeypatch, partial=False)
        rid = ask._question(agent, paths, channel, pool, "在工作区 fixture.txt 追加只写一次")
        assert failed and model.main_calls == 2
        root = Path(ask.read_json_file(paths.terminal / f"{rid}.json")["conversation_runtime"]["task_path"])
        assert (root.parents[2] / "fixture.txt").read_text() == "只写一次\n"
        assert not registry.latest_artifact_records(root)
        answer = model.prompts[-1]
        assert "ARTIFACT_REGISTRATION_FAILED" in answer
        assert "文件已写" in answer and "未登记" in answer and "ENOSPC" in answer
        assert "不要重复" in answer


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("cut", ["short_write", "cut_utf8"])
def test_unfinished_final_line_does_not_hide_other_files(tmp_path, monkeypatch, owner, cut):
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
    else:
        with ledger.open("ab") as target:
            target.write(b'{"agent_id": "\xe4')
    report = registry.latest_artifact_records_report(root, max_bytes=64 * 1024)
    assert not report.errors and report.records == {first.artifact_id: first}
    assert registry.bounded_registry_report(ledger.read_bytes()).records == report.records
    assert registry.resolve_artifact_record(root, first.artifact_id) == first
    assert ledger.read_bytes().startswith(original)
    # 带完整换行的坏行和中间损坏仍阻断，不得把前一个版本当成最新版。
    ledger.write_bytes(original + b'{"bad":\n' + original)
    assert registry.latest_artifact_records_report(root, max_bytes=64 * 1024).errors
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
