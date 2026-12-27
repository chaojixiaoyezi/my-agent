"""在独立目录中产生唯一的复制源，每个工具都要有成功的原始回执。"""

import json
import re
from pathlib import Path

from .gateway import gateway


# 函数用途: 让建库和预热使用同样的飞书个人身份。
def people():
    return [f"ou_hist_{i:02d}" for i in range(1, 21)]


# 函数用途: 若失败，指向保留的运行日志，不把未就绪或提前退出当作零次调用。
def gateway_errors(path: Path):
    content = path.read_text(encoding="utf-8")
    # 维护摘要可能只给出非零失败数，不另打一行 ERROR。后续成功也不能覆盖这次失败。
    errors = re.findall(
        r'^.*(?:Traceback|Exception in thread|\bERROR\b|_FAILED\b|status=failed|'
        r'"(?:failed|errors|isolated|refused)"\s*:\s*[1-9]\d*\b).*$',
        content, re.MULTILINE,
    )
    if "status=stopped" not in content or "drain_complete=true" not in content:
        raise RuntimeError(f"网关缺少完整停机证明，见 {path}，错误行 {errors[:3]}")
    return errors[:3]


def check_log(path: Path):
    if errors := gateway_errors(path):
        raise RuntimeError(f"种子网关日志异常，见 {path}，错误行 {errors}")


# 函数用途: 问答数量、工具次数及最终应答都来自产品回执。
def answered(response, calls):
    if not response["ok"] or response["status"] != "done" or response["tool_calls"] != calls:
        raise RuntimeError(f"请求 {response['id']} 未按预期完成，状态 {response['status']}，"
                           f"期望工具 {calls} 次，实际 {response['tool_calls']} 次")
    return response["id"]


# 函数用途: 核实工具真正成功，不能只相信模型给出的结束文字。
def check_tools(owner, expected):
    index = owner / "blobs/tool_outputs/index.jsonl"
    actual = {rid: [] for rid in expected}
    turns = set()
    calls = set()
    with index.open(encoding="utf-8") as lines:
        for line in lines:
            entry = json.loads(line)
            rid = entry["request_id"]
            if rid not in expected:
                continue
            if not entry["ok"] or entry["turn_id"] in turns or entry["call_id"] in calls:
                raise RuntimeError(f"请求 {rid} 的工具失败、重复或未逐轮执行，见 {index}")
            turns.add(entry["turn_id"])
            calls.add(entry["call_id"])
            actual[rid].append(entry["tool"])
    if actual != expected:
        raise RuntimeError(f"工具成功回执应为 {expected}，实有 {actual}，见 {index}")


# 函数用途: 运行真实的普通、工具、终端、飞书及控制操作，停机后才允许读模板。
def seed(root):
    from agent_py_agent.agent.user_space.runtime_paths import _workspace_scope_id

    home = root / "home"
    owner = home / "owners/local/main"
    tools = [
        ("read_file", {"path": "notes.txt"}),
        ("remember", {"action": "add", "content": "本项目使用 UTC 保存时间", "kind": "fact",
                      "subject_key": "history.timezone", "origin": "user_explicit"}),
        ("schedule", {"action": "create", "name": "历史监控", "description": "检查进度并报告。",
                      "prompt": "请报告检查结果", "schedule_kind": "every", "every_seconds": 3600,
                      "delivery": {"mode": "origin"}}),
        ("run_command", {"command": "printf history", "run_in_background": True}),
    ]
    with gateway(root) as client:
        answered(client.ask(), 0)
        # 只记首问建出的目录，后续工具的产物和个人配置都不复制。
        workspace = owner / "workspace/runtime/workspaces" / _workspace_scope_id(owner)
        layout = {p.relative_to(workspace) for p in workspace.glob("**/")}
        expected = {answered(client.ask([tool]), 1): [tool[0]] for tool in tools}
        answered(client.terminal(), 0)
        client.control("/new")
        # 让子代理在飞书种子问答期间启动，避免刚创建就停止而进入两分钟退出核实。
        helper = client.ask([("create_subagents", {"items": [{"goal": "核对内容"}, {"goal": "核对日期"}]})])
        expected[helper["id"]] = ["create_subagents"]
        for user in people():
            answered(client.ask(user=user), 0)
        client.control("/stop")
    check_log(root / "gateway.log")
    check_tools(owner, expected)
    for user in people():
        db = home / "owners/providers/feishu/users" / user / "runtime.db"
        if not db.is_file():
            raise RuntimeError(f"飞书请求没有到达个人目录 {db}")
    return layout
