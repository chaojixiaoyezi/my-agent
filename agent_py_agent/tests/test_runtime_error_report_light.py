"""普通异常的报错报告不加载压缩、记忆归档和子代理模块。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import agent_py_agent

_HEAVY = ("agent_py_agent.agent.subagents", "agent_py_agent.agent.memory_archive",
          "agent_py_agent.agent.conversation.compact_guard")


# 函数用途: /status 等冷进程读库超时报错时，报告本身不应拉起整套压缩与子代理栈。
def test_plain_error_report_loads_no_compaction_stack(tmp_path):
    root = Path(agent_py_agent.__file__).resolve().parents[1]
    env = {**os.environ, "HOME": str(tmp_path), "MY_AGENT_HOME": str(tmp_path / ".my-agent"),
           "PYTHONPATH": os.pathsep.join(p for p in (str(root), os.environ.get("PYTHONPATH", "")) if p)}
    script = (
        "import json, sys\n"
        "from agent_py_agent.agent.runtime_errors import runtime_error_report\n"
        "before = set(sys.modules)\n"
        "report = runtime_error_report(OSError('database is locked'), context='status.read')\n"
        f"loaded = sorted(m for m in set(sys.modules) - before if m.startswith({_HEAVY!r}))\n"
        "print(json.dumps({'loaded': loaded, 'has_compact': 'compact_capacity' in report}))\n"
    )
    done = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120,
                          check=False)
    assert done.returncode == 0, done.stderr[-4000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == {"loaded": [], "has_compact": False}
