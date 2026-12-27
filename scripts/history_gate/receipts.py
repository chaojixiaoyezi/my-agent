"""生成控制回执、目标已退役的停止登记和已退出的后台进程记录。"""

import json
import os
from dataclasses import replace

from agent_py_agent.agent.gateway_parts.control_operation_service import (
    GatewayControlOperationReceipt,
    _new_control_operation_receipt,
    _write_control_receipt,
    gateway_control_operation_identity,
    read_gateway_control_operation,
)
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.stop_convergence import (
    _obligation_directory,
    note_stop_obligation,
)
from agent_py_agent.agent.tooling.process_session_records import validate_process_record
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root

from .history import digest, spread, write_json


# 函数用途: 消息号、控制操作号及输入摘要一同换代。孤立停止登记不再有执行体或待办回执。
def controls(seed, owner, tasks, plan, files):
    service = "workspace/runtime/services/gateway"
    originals = (json.loads(p.read_bytes()) for p in (seed / service / "control_operations").glob("*.json"))
    template = GatewayControlOperationReceipt.from_dict(next(r for r in originals if r["command_kind"] == "new"))
    paths = gateway_paths_from_root(owner.home_dir / service)
    directory = paths.root / "control_operations"
    directory.mkdir(parents=True, exist_ok=True)
    completed = set()
    threads = list(dict.fromkeys(t.thread for t in tasks))
    positions = {tid: i for i, tid in enumerate(threads)}
    for i, task in enumerate(spread(tasks, plan["control_receipts"])):
        message = digest(template.client_message_id, i, 32)
        scope = GatewayControlScope("local-agent", "chat", "history", {"message_id": message}, True, owner.identity)
        op, checksum = gateway_control_operation_identity(scope, template.command_text)
        next_thread = threads[(positions[task.thread] + 1) % len(threads)]
        details = dict(template.result["details"], predecessor_thread_id=task.thread, thread_id=next_thread)
        result = dict(template.result, details=details, message=f"已归档 {task.thread}，已启用 {next_thread}。")
        receipt = replace(template, operation_id=op, input_digest=checksum, client_message_id=message, result=result,
                          conversation_thread_id=task.thread, created_at=task.stamp, updated_at=task.stamp + 1)
        value = receipt.to_dict()
        GatewayControlOperationReceipt.from_dict(value)
        files.json(directory / (op + ".json"), value, task.stamp + 1)
        completed.add(op)
    for task in spread(tasks, plan["stop_registrations"]):
        message = digest(task.key + "/gone", 0, 32)
        scope = GatewayControlScope("local-agent", "chat", "history", {"message_id": message}, True, owner.identity)
        op, _ = gateway_control_operation_identity(scope, "/stop")
        if not note_stop_obligation(paths, op, noted_at=task.stamp):
            raise ValueError(f"停止登记未写入 {paths.root} {op}")
        os.utime(_obligation_directory(paths) / (op + ".json"), (task.stamp, task.stamp))
    return {"control_receipts": len(completed),
            "stop_registrations": sum(1 for _ in _obligation_directory(paths).glob("*.json"))}


def undecided(owner, count, now):
    """只完成受理，保留未执行、没有结果的旧控制操作。"""
    paths = gateway_paths_from_root(owner.home_dir / "workspace/runtime/services/gateway")
    for i in range(count):
        message = digest("prepared", i, 32)
        scope = GatewayControlScope("local-agent", "chat", "history", {"message_id": message}, True, owner.identity)
        op, checksum = gateway_control_operation_identity(scope, "/new")
        receipt = _new_control_operation_receipt(scope, "new", "/new", op, checksum)
        at = now - (31 + i % 10) * 86400 - i
        _write_control_receipt(paths, op, replace(receipt, created_at=at, updated_at=at))
        os.utime(paths.root / "control_operations" / (op + ".json"), (at, at))
    observed = read_gateway_control_operation(paths, op, read_only=True)
    if observed is None or observed.state != "prepared":
        raise ValueError(f"{paths.root} 的旧控制回执 {op} 未处于 prepared")
    return count


# 函数用途: 仅复制终态和退出证明，所有进程身份改为合成值，绝不复用种子进程身份。
def background(seed, owner, store, tasks, count):
    original, = process_session_store_root(seed, seed).glob("bg-*.json")
    source = validate_process_record(json.loads(original.read_bytes()))
    if source["status"] != "exited" or source["exit_code"] != 0:
        raise ValueError(f"种子命令尚未正常退出 {original}")
    home = owner.home_dir
    root = process_session_store_root(home, home)
    (root / ".background_jobs").mkdir(parents=True)
    for i, task in enumerate(spread([t for t in tasks if t.folder], count)):
        key = task.key
        at = task.stamp
        sid = f"bg-{int(at)}-{digest(key, i, 16)}"
        log = root / ".background_jobs" / (sid + ".log")
        log.write_text("history", encoding="utf-8")
        os.utime(log, (at, at))
        record = dict(source, session_id=sid, cwd=str(home), output_file=str(log), spawn_nonce=digest(sid, i, 32),
                      reserved_at=at, birth_handshake_at=at, started_at=at, finished_at=at + 1,
                      access_scope={"conversation_id": task.thread, "owner_home": str(home), "owner_id": owner.owner_id},
                      execution_scope={"attempt_id": task.name("attempt"), "run_id": key, "root_task_id": key,
                                       "thread_id": task.thread, "owner_home": str(home)},
                      completion_target={"run_id": key, "task_id": key, "thread_id": task.thread,
                                         "store_root": str(store)},
                      completion_notice_id="wake-" + digest(sid, i, 16))
        for j, prefix in enumerate(("launcher_", "", "child_")):
            record[prefix + "pid"] = 2_000_000_000 + i * 3 + j
            field = "launcher_birth_token" if j == 0 else prefix + "pid_birth_token"
            record[field] = "history-" + digest(sid, j, 32)
        write_json(root / (sid + ".json"), validate_process_record(record), at + 1)
    return sum(1 for _ in root.glob("bg-*.json"))
