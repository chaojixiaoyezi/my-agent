# LLM: 此模块只把完成工具的公开展示保存为不可变页；模型输入/副作用账本不变，失败不能重执行工具。
# 模块用途: 在有界预览之前保留完整工具原文，让TUI通过已鉴权引用按页读取而非读取宿主文件。

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from ...common.mapping_types import is_mapping


# LLM: 调用方必须是完成的真实ToolResult；child使用agent_thread_id而非父conversation_thread_id。
# 函数用途: 对本次输出保存公开原文归档；无会话或归档失败时返回明确展示缺口，不影响执行结果。
def archive_tool_display(
    event: Any,
    raw_display: object,
    *,
    preprojected: Mapping[str, Any] | None = None,
) -> dict[str, object]:
    agent = event.request.agent
    attrs = getattr(event.request.params, "task_attributes", None)
    attrs = attrs if isinstance(attrs, dict) else {}
    thread_id = str(attrs.get("agent_thread_id") or attrs.get("conversation_thread_id") or "")
    if not thread_id or getattr(agent, "conversation_store", None) is None:
        return {}
    from ...conversation.display_archive import archive_display_rows
    try:
        rows = _safe_rows(event, raw_display, preprojected=preprojected)
        writer = getattr(event.request.params, "on_chunk", None)
        publish = getattr(type(writer), "archive_tool_rows", None)
        if callable(publish):
            if writer.thread_id != thread_id:
                return {"schema": "display_archive_error.v1", "error_code": "DISPLAY_ARCHIVE_WRITE_FAILED"}
            return publish(writer, rows)
        return archive_display_rows(agent, thread_id=thread_id, rows=rows)
    except Exception:  # noqa: BLE001 显示归档失败不能使已执行工具重跑，错误不泄露宿主路径
        return {"schema": "display_archive_error.v1", "error_code": "DISPLAY_ARCHIVE_WRITE_FAILED"}


# LLM: 富展示只读取白名单字段并按现有公开文本策略脱敏；不因全文查看暴露内部参数或密钥。
# 函数用途: 逐行产出安全原文，先于客户端预览裁剪保存，不复制巨量JSON事件。
def _safe_rows(
    event: Any,
    raw_display: object,
    *,
    preprojected: Mapping[str, Any] | None = None,
) -> Iterator[dict[str, str]]:
    from .round_execution import _public_progress_text
    if isinstance(raw_display, dict) and raw_display.get("kind") in {"patch", "diff", "write", "command"}:
        for row in _display_rows(raw_display, preprojected):
            text = row["text"] if "ready" in row else _public_progress_text(event, row["text"], max_chars=None)
            yield {"kind": row["kind"], "text": text}
        return
    if preprojected is not None and "plain_row" in preprojected:
        yield {"kind": "text", "text": preprojected["plain_row"]}
        return
    for row in _original_output(event).split("\n"):
        yield {"kind": "text", "text": _public_progress_text(event, row, max_chars=None)}


# LLM: 只读取handler结构化采集事实，旧预览truncated同样不能当完整原文；不解析输出中的省略文字。
# 函数用途: 判断命令原展示是否已经丢失内容，让事件和完整页同时如实提示缺口。
def command_display_incomplete(display: object) -> bool:
    return isinstance(display, dict) and display.get("kind") == "command" and (
        display.get("capture_complete") is False or display.get("stdout_truncated") is True
        or display.get("stderr_truncated") is True
    )


# LLM: 原始工具内容只能沿注册索引和哈希验证读取，禁止把客户端路径作为宿主读权限。
# 函数用途: 外置结果复用已有工具归档；小结果使用真实ToolResult，不读取当前业务文件。
def _original_output(event: Any) -> str:
    result = event.result
    archive = result.metadata.get("archive_output_record")
    if not is_mapping(archive) or not archive.get("output_externalized"):
        return str(result.output or "")
    from ...memory_archive.artifact.reader import (
        ReadToolOutputArtifactRequest,
        read_tool_output_artifact,
    )
    from ...settings.defaults import config_value_or_default
    from ..run_task_workspace_writer import current_run_tool_output_archive_root
    ref = str(archive.get("scoped_call_id") or archive.get("call_id") or "")
    payload = read_tool_output_artifact(ReadToolOutputArtifactRequest(
        root=current_run_tool_output_archive_root(event.request.agent, event.request.params),
        artifact_ref=ref, max_chars=-1, run_id=str(event.call.run_id or ""),
        task_id=str(getattr(event.request.params, "task_id", "") or ""),
        index_lookup_timeout_ms=int(config_value_or_default(
            getattr(event.request.agent, "config", None), "tool_artifact_index_lookup_timeout_ms",
        )),
    ))
    if not payload.get("ok"):
        raise ValueError("original display output unavailable")
    return str(payload.get("content") or "")


def format_diff_archive_prefix(row: Mapping[str, Any]) -> tuple[str, str]:
    row_kind = str(row.get("kind") or "context")
    mark = "+" if row_kind == "add" else "-" if row_kind == "remove" else " "
    number = row.get("new_line") if mark == "+" else row.get("old_line")
    return row_kind, f"{number or ''} {mark} "


# LLM: kind和capture字段来自handler协议；不把文本解释为状态，采集缺口在第一页显示且不能隐式恢复。
# 函数用途: 序列化实际写入、差异和stdout/stderr；超采集上限只展示已保留部分并说明缺失。
def _display_rows(
    display: dict[str, Any],
    preprojected: Mapping[str, Any] | None = None,
) -> Iterator[dict[str, str]]:
    kind = display.get("kind")
    if display.get("path"):
        if preprojected is not None and "path" in preprojected:
            yield {"kind": "header", "text": preprojected["path"], "ready": "1"}
        else:
            yield {"kind": "header", "text": str(display["path"])}
    if kind == "patch":
        sub_files = preprojected["files"] if preprojected is not None and "files" in preprojected else ()
        for index, item in enumerate(display.get("files", [])):
            if isinstance(item, dict):
                item_pre = sub_files[index] if index < len(sub_files) else None
                yield from _display_rows(item, item_pre)
    if kind == "diff":
        raw_lines = display.get("lines", [])
        if preprojected is not None and "rows" in preprojected and isinstance(raw_lines, list):
            for ready_row in preprojected["rows"]:
                yield {"kind": ready_row["kind"], "text": ready_row["text"], "ready": "1"}
            tail_lines: Iterable[Any] = raw_lines[180:]
        else:
            tail_lines = raw_lines
        for row in tail_lines:
            if isinstance(row, dict):
                row_kind, prefix = format_diff_archive_prefix(row)
                yield {"kind": row_kind, "text": f"{prefix}{row.get('text') or ''}"}
    if kind == "write":
        raw_lines = display.get("lines", [])
        if preprojected is not None and "lines" in preprojected and isinstance(raw_lines, list):
            ready_lines = preprojected["lines"]
            for line_text in ready_lines:
                yield {"kind": "text", "text": line_text, "ready": "1"}
            start_number = len(ready_lines) + 1
            tail_lines = raw_lines[len(ready_lines):]
        else:
            start_number = 1
            tail_lines = raw_lines
        for number, text in enumerate(tail_lines, start_number):
            yield {"kind": "text", "text": f"{number} {text}"}
        if display.get("binary"):
            yield {"kind": "text", "text": f"二进制内容：{display.get('bytes', 0)} 字节"}
    if kind == "command":
        if command_display_incomplete(display):
            yield {"kind": "notice", "text": "命令输出采集不完整：以下仅为已保存内容；未保留部分无法恢复。"}
        code = display.get("return_code")
        yield {"kind": "header", "text": f"退出码：{code if code is not None else '未知'}"}
        ready_streams = preprojected["streams"] if preprojected is not None and "streams" in preprojected else {}
        for stream in ("stdout", "stderr"):
            if stream in ready_streams:
                yield {"kind": stream, "text": ready_streams[stream], "ready": "1"}
            else:
                for text in str(display.get(stream) or "").split("\n"):
                    yield {"kind": stream, "text": text}
    if kind not in {"patch", "diff", "write", "command"}:
        yield {"kind": "text", "text": str(display.get("summary") or "")}
    for field in ("hidden_lines", "hidden_files"):
        if display.get(field):
            yield {"kind": "notice", "text": f"执行工具已省略 {display[field]} 项，归档不能恢复未提供的原文。"}
