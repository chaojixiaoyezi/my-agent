"""Manual Compact through its real parser on one owner's ordinary retained runs."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import segment_store
from agent_py_agent.agent.memory_archive.artifact.reader import (
    ReadToolOutputArtifactRequest,
    read_tool_output_artifact,
)
from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
    ExternalizeToolOutputRequest,
    externalize_tool_output_record,
)
from agent_py_agent.agent.user_space import run_dir_pack
from agent_py_agent.cli.parser import main
from agent_py_agent.tests.test_fr_export_resumed_run import _write_output
from agent_py_agent.tests.test_fr_monitor_run_pack import _maintain, _run, _toy_env


@pytest.fixture
def normal_runs(tmp_path, monkeypatch):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, "local")
    wiring.finish(ctx)
    config = tmp_path / "private_config.yaml"
    config.write_text(f"my_agent_home: {ctx.home}\nmodel_backend: echo\nmodel_name: CompactEcho\n"
                      "prompt_files: []\nenable_tools: false\nstream_enabled: false\n")
    samples = []
    for n in (7301, 7302):
        task, root = _run(env, n)
        body = f"ordinary historical output {n}\n" + "x" * (512 * 1024)
        record = _write_output(root, task, task, "report", body)
        path = Path(record["output_path"])
        assert path.is_file() and path.with_suffix(".blob").is_file()
        samples.append(SimpleNamespace(task=task, root=root, path=path, ref=record["scoped_call_id"], body=body))
    return env, config, sorted(samples, key=lambda item: item.root)


def _retire(env, samples):
    assert _maintain(env)["packed_runs"] == len(samples)
    assert all(not sample.root.exists() for sample in samples)


def _compact(config, subject, capsys, *, as_json=True):
    capsys.readouterr()
    command = ["--config", str(config), "memory-compact", "--apply", "--run-id", subject.task,
               "--task-id", subject.task, "--request-id", subject.task]
    if as_json:
        command.append("--json")
    code = main(command)
    stdout = capsys.readouterr().out
    return code, json.loads(stdout) if as_json else stdout


def _assert_applied(code, result, subject):
    hard = [check["name"] for check in result["post_compact_self_check"]["checks"]
            if check["severity"] == "hard" and not check["ok"]] if "post_compact_self_check" in result else []
    assert (code, result["ok"], hard) == (0, True, []), result["compact_status"]
    check, = [check for check in result["post_compact_self_check"]["checks"] if check["name"] == "restore_refs_exist"]
    assert check["severity"] == "hard" and check["ok"]
    ref, = result["restore_refs"]["source_refs"]["tool_outputs"]
    assert ref["scoped_call_id"] == subject.ref and ref["exists"] is True
    assert result["content_preserved"] is True


def _eio(patch, env, path):
    key = path.relative_to(env.root).as_posix()
    cause = OSError(errno.EIO, "ordinary archived member read", str(path))
    _, relative, member = run_dir_pack._locate(path)
    with run_dir_pack._packed_run_snapshot(env.root) as snapshot:
        revision = snapshot.unit(relative)["files"][member]
        row = snapshot.store._lookup(key, revision)
        target = row["segment"], row["offset"], row["length"]
        archive = snapshot.store.root
    normal = segment_store.read_frame
    calls = []

    def read(root, row, offset, length):
        # 模拟该已发表成员的底层文件读失败，保留 SegmentStore 的真实异常封装。
        if root == archive and (row["segment"], offset, length) == target:
            calls.append(key)
            raise cause
        return normal(root, row, offset, length)

    patch.setattr(segment_store, "read_frame", read)
    return key, cause, calls


def _assert_incomplete(code, result, key, cause):
    assert (code, result["ok"], result["compact_status"]) == (2, False, "blocked_incomplete_sources")
    assert result["content_preserved"] is True and "restore_refs" not in result
    issue, = result["source_load_errors"]
    assert (issue["error_code"], issue["path"], issue["errno"], issue["error_type"], issue["reason"],
            issue["effect_outcome"]) == (
        "COMPACT_TOOL_INDEX_INCOMPLETE", key, cause.errno, type(cause).__name__, cause.strerror, "not_started",
    )
    return issue


def test_manual_compact_after_real_retirement_keeps_the_hard_source_check(normal_runs, capsys):
    env, config, samples = normal_runs
    _, subject = samples
    _assert_applied(*_compact(config, subject, capsys), subject)
    _retire(env, samples)
    _assert_applied(*_compact(config, subject, capsys), subject)
    assert not subject.root.exists()
    output = read_tool_output_artifact(ReadToolOutputArtifactRequest(
        env.root, subject.ref, run_id=subject.task, task_id=subject.task, request_id=subject.task,
        scope_mode="current_run", max_chars=0,
    ))
    assert output["ok"] and output["content_hash_verified"] and output["content"] == subject.body


def test_unrelated_index_eio_isolated_when_all_its_rows_are_proven(normal_runs, capsys, monkeypatch):
    env, config, samples = normal_runs
    peer, subject = samples
    _retire(env, samples)
    with monkeypatch.context() as patch:
        key, _, reads = _eio(patch, env, peer.root / run_dir_pack._TOOL_INDEX_MEMBER)
        code, report = _compact(config, subject, capsys)
    assert reads == [key]
    _assert_applied(code, report, subject)
    assert all(not run.root.exists() for run in samples)


def test_inline_member_and_multiple_peer_rows_are_verified_through_the_cli(normal_runs, capsys, monkeypatch):
    env, config, samples = normal_runs
    peer, subject = samples
    _write_output(peer.root, peer.task, peer.task, "summary", "ordinary inline peer summary")
    inline = _write_output(subject.root, subject.task, subject.task, "summary", "ordinary inline report")
    assert not Path(inline["output_path"]).with_suffix(".blob").exists()
    _retire(env, samples)
    with monkeypatch.context() as patch:
        key, _, reads = _eio(patch, env, peer.root / run_dir_pack._TOOL_INDEX_MEMBER)
        code, result = _compact(config, subject, capsys)
    assert reads == [key] and code == 0 and result["post_compact_self_check"]["ok"] is True
    refs = result["restore_refs"]["source_refs"]["tool_outputs"]
    assert [(ref["scoped_call_id"], ref["exists"]) for ref in refs] == [
        (subject.ref, True), (inline["scoped_call_id"], True),
    ]
    assert not subject.root.exists()


def test_scoped_index_eio_keeps_cause_and_manual_recovery_in_both_cli_outputs(normal_runs, capsys, monkeypatch):
    env, config, samples = normal_runs
    _, subject = samples
    _retire(env, samples)
    with monkeypatch.context() as patch:
        key, cause, reads = _eio(patch, env, subject.root / run_dir_pack._TOOL_INDEX_MEMBER)
        code, result = _compact(config, subject, capsys)
        text_code, stdout = _compact(config, subject, capsys, as_json=False)
    assert reads == [key, key] and text_code == 2
    issue = _assert_incomplete(code, result, key, cause)
    assert issue.get("recommended_action") == "wait_for_local_progress" and issue.get("retryable") is False
    assert "原始材料" in issue["next_action"] and "原请求" in issue["next_action"]
    assert f"next_action={issue['next_action']}" in stdout
    assert not subject.root.exists()


def test_peer_index_eio_without_complete_independent_evidence_stays_unknown(normal_runs, capsys, monkeypatch):
    env, config, samples = normal_runs
    peer, subject = samples
    # An ordinary small call has no separate wrapper; the independent wrapper rows do not cover the index.
    small = externalize_tool_output_record(ExternalizeToolOutputRequest(
        root=peer.root / "work", tool="task_status", call_id="small", output="done", ok=True,
        run_id=peer.task, task_id=peer.task, request_id=peer.task, attempt_id=peer.task,
    ))
    assert not small["output_externalized"]
    _retire(env, samples)
    with monkeypatch.context() as patch:
        key, cause, reads = _eio(patch, env, peer.root / run_dir_pack._TOOL_INDEX_MEMBER)
        _assert_incomplete(*_compact(config, subject, capsys), key, cause)
    assert reads == [key] and all(not run.root.exists() for run in samples)


def test_scoped_sidecar_io_failure_cannot_be_a_successful_source_check(normal_runs, capsys, monkeypatch):
    env, config, samples = normal_runs
    _, subject = samples
    _retire(env, samples)
    with monkeypatch.context() as patch:
        key, cause, reads = _eio(patch, env, subject.path.with_suffix(".blob"))
        _assert_incomplete(*_compact(config, subject, capsys), key, cause)
    assert reads == [key] and not subject.root.exists()
