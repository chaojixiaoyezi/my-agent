"""两条隔离的工具回合，验收已启动、无需密钥的本地 Chat 模型；不会启动模型。

在仓库根目录用项目解释器运行（需要已开启 prefix caching、窗口至少 262144 的
chat_template 模型），把端口和模型名换成测试实例的实际值：

    python -X gil=0 -m scripts.measure_compact_cache --port 8000 --model demo --confirm-real-model

固定 600 秒采样，之后只排空在途调用；临时 home 内只提供合成文件回执。
只从本轮各自新建的 llm_call_records 汇总；无记录、零分母、未压缩均不算验收通过。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

_WINDOW_SECONDS = 600
_TRIGGER = 155_000
_SUMMARY = "compact_live_tool_summary"


def _worker(port: int, model: str, until: float, window: int) -> None:
    from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.conversation.authority import (
        CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
    )
    from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
    from agent_py_agent.agent.conversation.compact_summary_view import (
        AppliedCompactContext,
        resolve_compact_summary_view,
    )
    from agent_py_agent.agent.conversation.models import ConversationHistorySeed
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    workspace = Path.cwd()
    home = workspace / "agent-home"
    target = f"http://127.0.0.1:{port}/v1"
    config = AgentConfig(
        my_agent_home=str(home), model_backend="openai_compatible", model_name=model, api_base=target,
        api_key="synthetic-local", prompt_files=[], model_context_window_tokens=262_144,
        model_reasoning_control="chat_template", max_tokens=8192, max_tool_rounds=80,
        memory_compact_trigger_percent=80, memory_compact_auto_trigger_max_tokens=_TRIGGER,
        memory_compact_summary_max_output_tokens=4096, memory_compact_reasoning_level="low",
        memory_compact_remote_enabled=False, llm_call_records_enabled=True, enable_self_learning=False,
        tool_output_externalize_min_chars=1_000_000, tool_output_externalize_on_low_headroom=False,
        provider_max_concurrent_requests=1,
    )
    agent = SimpleAgent(config, workspace)
    if agent.backend.api_base.rstrip("/") != target or agent.home_paths.root.resolve() != home.resolve():
        raise RuntimeError("测试实例或临时空间不符，未发送模型请求")
    policy = runtime_compact_policy(agent)
    if policy.trigger_tokens != _TRIGGER:
        raise RuntimeError("实际压缩线不是 155000，未发送模型请求")
    # 正常模型和原生工具协议；handler 不接触模型指定的任意文件或外部数据。
    count = 0

    def synthetic_read(_params):
        nonlocal count
        if time.monotonic() >= until:
            raise InterruptedError("采样已结束")
        count += 1
        rows = [f"window {window} page {count} row {i}: material {count*i:07d} batch {i:04d}"
                for i in range(320)]
        return ToolHandlerOutcome(tool="read_file", ok=True, output="\n".join(rows))

    agent.tools.tools["read_file"].execute = synthetic_read
    store = agent.conversation_store
    db = runtime_db_path(agent.home_paths.owner_home_dir)
    facts = {"db": str(db.relative_to(workspace)), "trigger": policy.trigger_tokens}
    (workspace / "facts.json").write_text(json.dumps(facts))
    seq = 0
    while time.monotonic() < until:
        seq += 1
        request = f"sample-{window}-{seq}"
        thread = store.threads.get_or_create({"channel": "test", "channel_conversation_id": request})
        task = (f"在第 {window} 组抽检中，依次用 read_file 阅读 page01.txt 至 page48.txt，"
                "每轮只读一份，核对各页末行的批次。读完全部以后只报告页数和末批次。")
        store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": task,
                               "metadata": {"conversation_request_id": request}})
        view = resolve_compact_summary_view(agent, thread, THREAD_COMPACT_SCOPE)
        before = count
        run = RunParams(
            save=False, allowed_tools=["read_file"], context_scope="conversation", request_id=request,
            run_id=request, task_attributes={CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR: True,
                                             "conversation_thread_id": thread.thread_id},
            conversation_history_seed=ConversationHistorySeed(),
            compact_context=AppliedCompactContext(thread.thread_id, THREAD_COMPACT_SCOPE, view),
        )
        try:
            agent.run(task, params=run)
        except InterruptedError:
            if time.monotonic() < until:
                raise
            return
        if time.monotonic() >= until:
            return
        if count == before:
            raise RuntimeError("没有完整工具回合，停止该窗口以免空转")


def _stats(rows):
    completed = [r for r in rows if r[1] == "completed" and r[2] > 0]
    total = sum(r[2] for r in completed)
    cached = sum(r[3] for r in completed)
    return {
        "calls": len(rows), "counted": len(completed), "input": total, "cached": cached,
        "hit_pct": round(100 * cached / total, 3) if total else None,
        "p50_ms": statistics.median(r[4] for r in completed) if completed else None,
        "p50_uncached": statistics.median(r[2] - r[3] for r in completed) if completed else None,
    }


def _report(windows, started, finished):
    groups = defaultdict(list)
    evidence = []
    for root, proc in windows:
        try:
            facts = json.loads((root / "facts.json").read_text())
            path = (root / facts["db"]).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise FileNotFoundError("缺少本窗口的临时计量库")
            conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT purpose, status, input_tokens, cached_tokens, latency_ms FROM llm_call_records "
                    "WHERE started_at >= ? AND started_at < ?", (started, finished),
                ).fetchall()
            finally:
                conn.close()
        except (OSError, ValueError, sqlite3.Error) as exc:
            evidence.append({"exit": proc.returncode, "unavailable": type(exc).__name__})
            continue
        for row in rows:
            groups[row[0] or "unspecified"].append(row)
        evidence.append({"exit": proc.returncode, "trigger": facts["trigger"], "summary": _stats(
            [row for row in rows if row[0] == _SUMMARY])})
    result = {k: _stats(v) for k, v in groups.items()}
    total = _stats([row for rows in groups.values() for row in rows])
    complete = all(w["exit"] == 0 and w.get("summary", {}).get("counted") for w in evidence)
    complete = bool(complete and result.get("main", {}).get("counted") and total["calls"] == total["counted"])
    in_band = complete and 93 * total["input"] <= 100 * total["cached"] <= 96 * total["input"]
    print(json.dumps({"seconds": _WINDOW_SECONDS, "windows": evidence, "by_type": result, "total": total,
                      "complete": complete, "in_93_to_96_band": in_band}))
    return in_band


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-real-model", action="store_true", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or args.port == 8420 or not args.model.strip():
        parser.error("必须明确指定本地测试模型和独立服务端口")
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="compact-cache-") as tmp:
        windows = []
        started, until = time.time(), time.monotonic() + _WINDOW_SECONDS
        try:
            for index in (1, 2):
                root = Path(tmp).resolve() / f"window-{index}"
                root.mkdir(mode=0o700)
                env = dict(PATH=os.defpath, PYTHONPATH=str(repo), HOME=str(root),
                           MY_AGENT_HOME=str(root / "agent-home"), TMPDIR=str(root), NO_PROXY="127.0.0.1")
                with (root / "window.log").open("xb") as log:
                    proc = subprocess.Popen(
                        [sys.executable, "-X", "gil=0", "-c",
                         "import sys; from scripts.measure_compact_cache import _worker; "
                         "_worker(int(sys.argv[1]),sys.argv[2],float(sys.argv[3]),int(sys.argv[4]))",
                         str(args.port), args.model, str(until), str(index)],
                        cwd=root, env=env, stdout=log, stderr=log,
                    )
                windows.append((root, proc))
            for _, proc in windows:
                try:
                    proc.wait(timeout=max(0.1, until + 90 - time.monotonic()))
                except subprocess.TimeoutExpired:
                    break
        finally:
            for _, proc in windows:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        return 0 if _report(windows, started, started + _WINDOW_SECONDS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
