"""G025: 验证启用凭据脱敏快照时 read_file 按页单流读取且保留跨行/跨页边界脱敏。"""
from __future__ import annotations

import builtins
import io
import os
from dataclasses import dataclass, field
from pathlib import Path

from agent_py_agent.agent.settings.secret_ref import configured_credential_snapshot
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool
from agent_py_agent.agent.tooling.host_output_redaction import HostOutputRedaction

# 冷读单页固定文件打开上限：编码样本探测 1 次 + 构建版本索引扫描 1 次 + 当前页读取流 1 次 = 3 次。
_MAX_COLD_PAGE_OPENS = 3
# 冷读单页固定 stat 上限：路径权限检查 1 次 + 存在/文件类型/外层前置版本 4 次 + 索引建前建后 2 次 + 页流打开与读后复核 2 次 + 外层后置版本 1 次 = 10 次。
_MAX_COLD_PAGE_STATS = 10


@dataclass
class _SyntheticCredentialConfig:
    credential: str = field(default="", metadata={"secret_ref": True})


def _synthetic_redaction_policy(monkeypatch, env_name: str, secret_value: str) -> HostOutputRedaction:
    monkeypatch.setenv(env_name, secret_value)
    snapshot = configured_credential_snapshot(_SyntheticCredentialConfig(f"env:{env_name}"))
    assert snapshot.secret_values == (secret_value,)
    return HostOutputRedaction(snapshot=snapshot)


def _measure_read_file_syscalls(
    monkeypatch,
    *,
    workspace: Path,
    target: Path,
    policy: HostOutputRedaction,
    params: dict[str, object],
):
    target_paths = {
        os.path.abspath(os.fsdecode(os.fspath(target))),
        os.path.abspath(os.fsdecode(os.fspath(target.resolve()))),
    }
    counts = {"open": 0, "stat": 0}
    real_open = io.open
    real_stat = os.stat

    def counted_open(file, *args, **kwargs):
        if isinstance(file, (str, bytes, os.PathLike)):
            if os.path.abspath(os.fsdecode(os.fspath(file))) in target_paths:
                counts["open"] += 1
        return real_open(file, *args, **kwargs)

    def counted_stat(path, *args, **kwargs):
        if isinstance(path, (str, bytes, os.PathLike)):
            if os.path.abspath(os.fsdecode(os.fspath(path))) in target_paths:
                counts["stat"] += 1
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch_ctx:
        patch_ctx.setattr(io, "open", counted_open)
        patch_ctx.setattr(builtins, "open", counted_open)
        patch_ctx.setattr(os, "stat", counted_stat)
        reader = ReadFileTool(workspace, max_chars=100_000)
        reader._host_output_redaction = policy
        result = reader.execute(params)
    return result, counts["open"], counts["stat"]


def test_read_file_with_redaction_does_not_reopen_or_stat_per_line(tmp_path: Path, monkeypatch) -> None:
    secret = "SYNTHETIC_G025_CREDENTIAL_987654"
    policy = _synthetic_redaction_policy(monkeypatch, "SYNTHETIC_G025_SECRET", secret)

    lines = [
        f"line-{index:04d} token={secret}" if index in (5, 500) else f"line-{index:04d} ordinary-value"
        for index in range(1, 1001)
    ]
    source = (tmp_path / "thousand_lines.txt").resolve()
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")

    res_10, opens_10, stats_10 = _measure_read_file_syscalls(
        monkeypatch,
        workspace=tmp_path,
        target=source,
        policy=policy,
        params={"path": str(source), "end_line": 10},
    )
    res_1000, opens_1000, stats_1000 = _measure_read_file_syscalls(
        monkeypatch,
        workspace=tmp_path,
        target=source,
        policy=policy,
        params={"path": str(source)},
    )

    assert res_10.ok, res_10.output
    assert res_1000.ok, res_1000.output
    assert secret not in res_10.output
    assert secret not in res_1000.output
    assert "1: line-0001 ordinary-value" in res_1000.output
    assert f"5: line-0005 token={'*' * len(secret)}" in res_1000.output
    assert f"500: line-0500 token={'*' * len(secret)}" in res_1000.output
    assert "1000: line-1000 ordinary-value" in res_1000.output

    assert (
        opens_10 == opens_1000 <= _MAX_COLD_PAGE_OPENS
        and stats_10 == stats_1000 <= _MAX_COLD_PAGE_STATS
    ), {
        "read_10": {"open": opens_10, "stat": stats_10},
        "read_1000": {"open": opens_1000, "stat": stats_1000},
    }


def test_read_file_redacts_credential_spanning_two_lines(tmp_path: Path, monkeypatch) -> None:
    secret_head = "SYNTHETIC_MULTILINE_HEAD_9182"
    secret_tail = "SYNTHETIC_MULTILINE_TAIL_7364"
    multiline_secret = f"{secret_head}\n{secret_tail}"
    policy = _synthetic_redaction_policy(monkeypatch, "SYNTHETIC_G025_MULTILINE", multiline_secret)

    source = (tmp_path / "multiline_secret.txt").resolve()
    source.write_text(
        f"normal header\nbefore {secret_head}\n{secret_tail} after\nnormal footer\n",
        encoding="utf-8",
    )

    full_reader = ReadFileTool(tmp_path, max_chars=10_000)
    full_reader._host_output_redaction = policy
    full = full_reader.execute({"path": str(source)})
    assert full.ok, full.output
    assert secret_head not in full.output
    assert secret_tail not in full.output
    assert "1: normal header" in full.output
    assert f"2: before {'*' * len(secret_head)}" in full.output
    assert f"3: {'*' * len(secret_tail)} after" in full.output
    assert "4: normal footer" in full.output

    head_page_reader = ReadFileTool(tmp_path, max_chars=10_000)
    head_page_reader._host_output_redaction = policy
    head_only = head_page_reader.execute({"path": str(source), "start_line": 2, "end_line": 2})
    assert head_only.ok, head_only.output
    assert secret_head not in head_only.output
    assert f"2: before {'*' * len(secret_head)}" in head_only.output

    tail_page_reader = ReadFileTool(tmp_path, max_chars=10_000)
    tail_page_reader._host_output_redaction = policy
    tail_only = tail_page_reader.execute({"path": str(source), "start_line": 3, "end_line": 3})
    assert tail_only.ok, tail_only.output
    assert secret_tail not in tail_only.output
    assert f"3: {'*' * len(secret_tail)} after" in tail_only.output
