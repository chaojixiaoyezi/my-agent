"""macOS 真回环的单席冒烟：两轮工具结果需逐会话对齐，峰值用内核物理占用而不是 RSS。"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "darwin" or sys.version_info < (3, 14), reason="Darwin rusage_info_v4 + Python 3.14")
def test_loopback_sse_tool_results_and_measured_pid(tmp_path):
    lab = tmp_path / "samples"
    cmd = [sys.executable, "-X", f"gil={int(sys._is_gil_enabled())}", "-m", "scripts.bench.measure_gateway_http_heap",
           str(lab), "--inline", "--windows", "4", "--waves", "2", "--period", "0", "--payload", "8192",
           "--idle", "0"]
    reply = subprocess.run(cmd, capture_output=True, text=True)
    assert reply.returncode == 0, (reply.stdout, reply.stderr)
    result = json.loads(reply.stdout.splitlines()[-1])
    assert (result["turns_verified"], result["model_sse_verified"], result["tools_verified"]) == (8, 16, 8)
    samples = [json.loads(line) for line in (lab / "samples.jsonl").read_text().splitlines()]
    assert samples[0]["phase"] == "before" and samples[-1]["phase"] == "end"
    assert all(item["pid"] == result["measured_pid"] and
               item["lifetime_peak_phys_bytes"] >= item["phys_bytes"] > 0 for item in samples)
    starts = samples[-1]["births"]
    assert all(starts[family] > 0 for family in ("gateway-http", "my-agent-model-pool", "my-agent-tool-wait-pool"))


@pytest.mark.parametrize("rc", [0, 2])
def test_stage_preserves_real_gateway_return_code(tmp_path, rc):
    from scripts.bench import sample_live_gateway_stage

    facts = tmp_path / "facts.jsonl"
    facts.write_text(json.dumps({"phase": "ready"}) + "\n" + json.dumps({"phase": "cli_return", "rc": rc}) + "\n")
    closed = json.loads(facts.read_text().splitlines()[-1])
    if rc:
        with pytest.raises(SystemExit) as outcome:
            sample_live_gateway_stage.check_cli_return(closed)
        assert outcome.value.code == rc
    else:
        sample_live_gateway_stage.check_cli_return(closed)
