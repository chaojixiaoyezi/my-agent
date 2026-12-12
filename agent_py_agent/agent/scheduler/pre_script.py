"""监控的先跑脚本（纯函数）：把一次运行结果折成观察，并拼进本轮模型提示。运行本身在 execution.py。"""
from __future__ import annotations

import json
import time
from dataclasses import replace

# 交给模型的脚本输出最多保留的字节数（按 UTF-8 计）。
_STDOUT_MAX_BYTES = 8192
# 交给模型的报错尾部最多保留的字节数（按 UTF-8 计）。
_STDERR_MAX_BYTES = 2048
DRAWER_FAILURES = {
    "SCRIPT_DRAWER_CREDENTIAL_QUARANTINED": "把账号密码写进了本地文件，文件已隔离",
    "SCRIPT_DRAWER_QUARANTINE_FAILED": "把账号密码写进了本地文件，尚未确认隔离成功",
    "SCRIPT_DRAWER_SCAN_INCOMPLETE": "保存的文件没能检查完，无法确认是否含有账号密码",
}
_STATUSES = frozenset({"started", "quiet", "output", "failed", "interrupted"})


def _bounded(text: object, limit: int, *, tail: bool = False) -> str:
    value = str(text or "")
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    cut = raw[-limit:] if tail else raw[:limit]
    note = "…（前面已截断）\n" if tail else "\n…（后面已截断）"
    body = cut.decode("utf-8", errors="ignore")
    return f"{note}{body}" if tail else f"{body}{note}"


# LLM: 只有明确退出码 0、没打印、无错误才算安静；结果形状不明一律交给模型，绝不当成"没新东西"。
# 函数用途: 把 scripts 工具一次 run 的结果折成先跑脚本观察。
def observation_from_result(ok: bool, output: object) -> dict[str, object]:
    data: dict = {}
    if isinstance(output, dict):
        data = output
    elif isinstance(output, str) and output.strip():
        try:
            loaded = json.loads(output)
        except ValueError:
            loaded = None
        data = loaded if isinstance(loaded, dict) else ({"stdout": output} if ok else {"error_message": output})
    nested = data.get("result") if isinstance(data.get("result"), dict) else {}
    merged = {**nested, **{key: value for key, value in data.items() if key != "result"}}
    stdout = str(merged.get("stdout") or merged.get("stdout_preview") or "")
    if not stdout.strip() and isinstance(merged.get("output_data"), dict) and merged["output_data"]:
        stdout = json.dumps(merged["output_data"], ensure_ascii=False)
    stderr = str(merged.get("stderr_tail") or merged.get("stderr") or merged.get("stderr_preview") or "")
    exit_code = merged.get("exit_code", merged.get("returncode"))
    exit_code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
    error_code = str(merged.get("error_code") or "")
    error_message = str(merged.get("error_message") or merged.get("error") or "")
    failed = (not ok) or merged.get("ok") is False or bool(error_code) or (exit_code is not None and exit_code != 0)
    if failed:
        status = "failed"
    elif exit_code == 0 and not stdout.strip() and not error_message:
        status = "quiet"
    else:
        status = "output"
    return {
        "status": status,
        **({"started": merged["started"]} if type(merged.get("started")) is bool else {}),
        **({"stage": "monitor_authority"} if merged.get("stage") == "monitor_authority" else {}),
        "exit_code": exit_code,
        "stdout": _bounded(stdout, _STDOUT_MAX_BYTES),
        "stderr_tail": _bounded(stderr, _STDERR_MAX_BYTES, tail=True),
        "error_code": error_code[:120],
        "error_message": _bounded(error_message, 1024),
        "observed_at": time.time(),
    }


# 函数用途: 生成交给模型的先跑脚本结果段；失败时要求先排查、修不了再问用户。
def pre_script_block(script_id: str, observation: dict) -> str:
    status = observation.get("status")
    if status == "interrupted":
        return (
            f"\n\n[先跑脚本 {script_id} 的结果]\n"
            "上一次运行中途中断，结果未知，系统没有自动重跑。"
            "先查看脚本的数据目录或目标系统，确认做到了哪一步，再决定要不要补做；不要直接重跑会产生副作用的步骤。"
        )
    lines = [f"\n\n[先跑脚本 {script_id} 的结果]"]
    if status == "failed" and observation.get("started") is False:
        reason = " ".join(str(observation[key]) for key in ("error_code", "error_message") if observation.get(key))
        lines.append(f"脚本未运行。启动失败的原因是 {reason}" if reason else "脚本未运行。请核对本轮启动回执。")
        if observation.get("error_code") in ("SCHEDULER_CONFLICT", "CREDENTIAL_TASK_NOT_ACTIVE"):
            lines.append("保留最新设置，无需询问用户，不要改脚本或补跑本轮。")
            return "\n".join(lines)
        if observation.get("stage") == "monitor_authority":
            lines.append("只说明上述身份问题和所需决定，不要改脚本或重跑本轮。")
            return "\n".join(lines)
        lines.append("向用户说明原因和所需决定，不要改脚本或重跑业务。"
                     "如凭据失效，请让本人通过安全卡更新，再为监控重新绑定凭据。")
        return "\n".join(lines)
    if observation.get("exit_code") is not None:
        lines.append(f"退出码：{observation['exit_code']}")
    if reason := DRAWER_FAILURES.get(observation.get("error_code")):
        lines.append(f"错误：{observation['error_code']}，脚本{reason}。")
        # 检查未完成时，宿主把脱敏后的扫描诊断附在最后一行并提取为错误摘要。
        # stderr 还可能含有子进程原文，只有隔离已替换整个输出时才可转述。
        if observation["error_code"] == "SCRIPT_DRAWER_SCAN_INCOMPLETE":
            if diagnostic := observation.get("error_message"):
                lines.append(f"检查详情：{diagnostic}")
        elif observation.get("stderr_tail"):
            lines.append("错误输出（末尾）：\n" + str(observation["stderr_tail"]))
        lines.append(
            "脚本出错了。只用 scripts view 检查代码，改为只保存必要的少量进度，不存账号密码。"
            "不要打开这些文件或重跑业务。用 scripts save 提交修改，暂存后由系统询问用户。"
        )
        return "\n".join(lines)
    if observation.get("error_code"):
        lines.append(f"错误：{observation['error_code']} {observation.get('error_message') or ''}".rstrip())
    elif observation.get("error_message"):
        lines.append(f"错误：{observation['error_message']}")
    if observation.get("stdout"):
        lines.append("输出：\n" + str(observation["stdout"]))
    if observation.get("stderr_tail"):
        lines.append("错误输出（末尾）：\n" + str(observation["stderr_tail"]))
    if status == "failed":
        lines.append(
            "脚本出错了。先根据上面的报错排查原因（接口变了、密码改了、数据拿不全等），能修就修好并用 scripts save 重新保存；"
            "只修这个脚本，不重跑业务。修改暂存后由系统询问用户，不要再发消息。修不了就说明原因。"
        )
    else:
        lines.append("请按上面监控的说明处理这段输出。")
    return "\n".join(lines)


# 函数用途: 把先跑脚本结果追加到本轮模型提示；与失败排查上下文同一注入方式。
def inject_pre_script_context(kwargs: dict, run: dict, observation: dict) -> dict:
    block = pre_script_block(str(run.get("pre_script") or ""), observation)
    updated = dict(kwargs)
    wake = updated.get("wake_signal")
    if isinstance(wake, dict):
        metadata = dict(wake.get("metadata") or {})
        base = str(metadata.get("scheduler_prompt") or run.get("prompt") or "").strip()
        metadata["scheduler_prompt"] = f"{base}{block}".strip()
        updated["wake_signal"] = {**wake, "metadata": metadata}
    elif hasattr(wake, "metadata") and isinstance(wake.metadata, dict):
        metadata = dict(wake.metadata)
        base = str(metadata.get("scheduler_prompt") or run.get("prompt") or "").strip()
        metadata["scheduler_prompt"] = f"{base}{block}".strip()
        updated["wake_signal"] = replace(wake, metadata=metadata)
    return updated


__all__ = [
    "inject_pre_script_context",
    "observation_from_result",
    "pre_script_block",
    "_STATUSES",
]
