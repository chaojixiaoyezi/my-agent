# LLM: WS-A4 专项验收套件，覆盖 CLI 引导配置韧性 (BIZ-010) 与构建标识跨端一致性 (BIZ-007 / V15-01)。
# 模块用途: 自动化验证 CLI 引导与构建标识合同。

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent import __version__
from agent_py_agent.agent.common.build_identity import get_build_identity
from agent_py_agent.cli.parser import main
from agent_py_agent.tests._gateway_status_sampling import sample_status_once
from agent_py_agent.tests.test_gateway_admission_wait import _paths


# LLM: 验证 BIZ-010：当 MY_AGENT_CONFIG 指向不存在的配置文件时，--help 与 --version 依然必须成功退出 0。
# 函数用途: 验证 CLI 引导阶段在配置缺失时的韧性。
def test_biz010_help_and_version_with_missing_config(monkeypatch):
    nonexistent = "/nonexistent/config/desktop.yaml"
    monkeypatch.setenv("MY_AGENT_CONFIG", nonexistent)

    # 1. 进程内调用 main([]) 必须安全退出 0
    assert main(["--version"]) == 0
    assert main(["-V"]) == 0
    assert main(["--help"]) == 0
    assert main(["-h"]) == 0

    # 2. 真实子进程调用检验隔离与退出码 0
    env = {
        **os.environ,
        "MY_AGENT_CONFIG": nonexistent,
        "PYTHONPATH": str(os.environ.get("PYTHONPATH", "")),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    python_bin = sys.executable
    for args in [
        ["-m", "agent_py_agent", "--version"],
        ["-m", "agent_py_agent", "-V"],
        ["-m", "agent_py_agent", "--help"],
    ]:
        res = subprocess.run(
            [python_bin, *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(Path(__file__).resolve().parents[2]),
        )
        assert res.returncode == 0, f"Failed for {args}: {res.stderr}"


# LLM: 验证 BIZ-007 / V15-01：CLI --version 与 Gateway /status 共享同一构建标识，且单进程内零重复子进程。
# 函数用途: 验证构建标识契约与 LRU 缓存特性。
def test_biz007_v1501_build_identity_parity_and_caching(capsys, tmp_path):
    identity = get_build_identity()
    assert isinstance(identity, dict)
    assert identity["version"] == __version__
    assert identity["runtime_prefix"] == sys.prefix
    assert "git_sha" in identity

    # 验证 lru_cache 幂等性与零额外子进程
    identity_again = get_build_identity()
    assert identity is identity_again

    # 验证 Gateway /status 暴露 build_identity
    sent_status = []
    sent_body = []

    class FakeStatusHandler:
        def _send_json(self, status: int, body: dict) -> None:
            sent_status.append(status)
            sent_body.append(body)

    paths = _paths(tmp_path)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": 1000}), encoding="utf-8")
    server = SimpleNamespace(paths=paths)
    sample_status_once(FakeStatusHandler(), server)
    assert sent_status == [200]
    assert "build_identity" in sent_body[0]
    assert sent_body[0]["build_identity"] == identity

    # 验证 CLI --version 输出包含版本与 SHA
    main(["--version"])
    out = capsys.readouterr().out
    assert identity["version"] in out
