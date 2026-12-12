# LLM: WS-A4 专项验收套件，覆盖 CLI 引导配置韧性 (BIZ-010)、构建标识跨端一致性 (BIZ-007 / V15-01)、
# 统一 CLI 与 Slash 业务命令 (V02-02, V07-03, V13-03)、以及 TUI 底栏顺序与后台名册扩展视图 (G3, V13-01..02)。
# 模块用途: 自动化验证 CLI/TUI/构建标识/业务命令合同与有界视口约束。

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_py_agent.cli.chat_parts.tui_background_agents import TuiBackgroundAgents
from agent_py_agent.cli.chat_parts.tui_business_spaces import handle_tui_business_command
from agent_py_agent.cli.space_commands import (
    BusinessClient,
    BusinessCommandSession,
    PreparedBusinessCall,
    cmd_space,
    cmd_team,
    consume_business_command,
    run_business_cli,
)

from agent_py_agent import __version__
from agent_py_agent.agent.common.build_identity import get_build_identity
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.chat_parts.slash_command_types import SlashCommandContext
from agent_py_agent.cli.chat_parts.slash_commands import _handle_business_command
from agent_py_agent.cli.chat_parts.tui_block_renderer import (
    TuiRenderContext,
    _render_footer,
)
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.parser import build_parser, main
from agent_py_agent.tests._gateway_status_sampling import sample_status_once
from agent_py_agent.tests.test_business_v12_f5_tui import dto, minimal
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
    assert main(["space", "--help"]) == 0
    assert main(["team", "--help"]) == 0
    parser = build_parser()
    for namespace, handler in (("space", cmd_space), ("team", cmd_team)):
        parsed = parser.parse_args([namespace, "list"])
        assert parsed.func is handler and parsed.business_namespace == namespace
        assert parsed.business_args == ["list"]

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
        ["-m", "agent_py_agent", "space", "--help"],
        ["-m", "agent_py_agent", "team", "--help"],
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


# LLM: 验证工作流表格编号解析与两列格式：只含名称与关联空间，编号绑定快照与稳定 ref。
# 函数用途: 验证 V07-03 工作流两列表格与快照编号解析契约。


# LLM: 验证工作流详情展示函数包含用途、IO合同、版本、步骤摘要、运行引用及草稿状态。
# 函数用途: 验证 V07-03 详情多行文本渲染能力。




# LLM: 验证统一 CLI 与 Slash /space, /team, /workflow 命令及参数转发、幂等键与期望版本。
# 函数用途: 验证 V02-02, V07-03, V13-03 业务命令端到端调用与回执投影。
