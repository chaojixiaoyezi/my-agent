
# LLM: canonical 补丁预检和原子变更复用精确路径；普通诊断收集故障不改变权限、执行顺序或部分提交事实。
# 模块用途: 应用增改移删文本补丁，报告已提交引用、差异及可独立降级的有限语法反馈。

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..common.encoding_detect import decode_bytes, encode_like_original
from ..common.file_version import StaleFileVersionError, check_file_version, file_version
from ..user_space.owner_quota import OwnerQuotaChange, OwnerQuotaExceeded, OwnerQuotaUnavailable
from ._filesystem_display import build_text_diff_display
from ._filesystem_helpers import (
    _MAX_WRITE_TEXT_CHARS,
    FileTooLargeError,
    _text_param,
    read_whole_file,
)
from ._filesystem_read import (
    FileSystemAccessOptions,
    FileSystemTool,
    WriteScopeError,
    owner_quota_error_result,
)
from ._filesystem_write import (
    _atomic_write_bytes,
    _open_anchored_parent,
    _stat_anchored_leaf,
    _write_scope_denied_outcome,
    write_not_started,
)
from ._persona_write_guard import _persona_approval_write_error
from .file_syntax_diagnostics import (
    FileSyntaxDiagnostics,
    attach_syntax_diagnostics,
    update_syntax_diagnostics,
)
from .filesystem_path_recovery import locate_path_hint, stale_write_hint, stale_write_result
from .models import (
    EffectResolverPolicy,
    IdempotencyPolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    classify_tool_os_error,
    os_error_outcome,
)
from .write_boundary import APPLY_PATCH_NAME, BUILTIN_FILE_WRITE_POLICIES

# 缺上下文预览最多 4000 字符：控制补丁回执体积。
_MAX_MISSING_CONTEXT_PREVIEW_CHARS = 4_000
_PARTIAL_PATCH_NEXT_ACTION = (
    "先用 read_file 读取已提交的 files_modified 与失败目标 failed_path 核实当前文本和最新 file_version，"
    "再只针对尚未生效的剩余改动重做补丁；禁止原样重提整份补丁。"
)


class PatchTargetMissingError(ValueError):
    """apply_patch 的 Update/Delete 目标文件不存在：是路径/状态问题，不是补丁格式错。

    专门区分于补丁解析错/上下文未命中(那些才是 TOOL_INVALID_ARGUMENTS，改补丁文本可修)。
    分流到 PATH_NOT_FOUND，引导模型先确认路径或用 read_file/list_files 定位，而不是
    反复重写补丁文本。仍继承 ValueError，既有 except ValueError 调用方不受影响。
    """


# LLM: 批量补丁不是文件系统事务；保留已提交路径与失败目标，不得把部分写入说成零副作用。failed_effect 是失败那一项自己的
#   副作用："none" 仅在预检/版本复核证明该目标未被改动时给出，其余一律 "unknown"。
# 类用途: 将多文件执行中途失败的事实带回工具结果。
class PatchApplyError(OSError):
    # LLM: 只保存本次执行的结构化路径与异常类型；不执行补偿覆盖，避免毁掉并发修改。
    # 函数用途: 包装补丁执行失败和此前已生效的路径。
    def __init__(self, cause: Exception, touched: list[str], failed_path: str, *, failed_effect: str = "unknown"):
        super().__init__(str(cause))
        self.touched = list(touched)
        self.failed_path = failed_path
        self.failed_effect = failed_effect
        self.cause = cause
        if isinstance(cause, StaleFileVersionError):
            self.error_code = "STALE_VERSION"
        elif isinstance(cause, OSError):
            code, _, _, _ = classify_tool_os_error(
                cause,
                is_mutating=failed_effect != "none",
                effect_outcome="not_started" if failed_effect == "none" else "unknown",
            )
            self.error_code = code
        else:
            self.error_code = "TOOL_RUNTIME_ERROR"


# LLM: The patch schema stays 会话运行时 and now routes small exact
# replacements toward edit_file; hints are selection guidance, not authority.
# 函数用途: 构建 apply_patch 的模型说明，讲清多文件补丁语法和少量局部修改的更合适入口。
def _build_apply_patch_model_spec() -> ToolModelSpec:
    return ToolModelSpec(
        name=APPLY_PATCH_NAME,
        description=(
            "改文本用 *** Begin Patch 到 *** End Patch，文件头如 *** Update File: a.txt。"
            "新增、删除、上下文行以 +、-、空格开头。小段替换用 edit_file。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "patch": {
                    "type": "string",
                    "description": (
                        "首尾独占行。*** Add File:、*** Update File:、*** Delete File: 后空一格接相对路径。"
                        "仅 Update 可紧跟 *** Move to: 新路径，正文不能为空。追加先用 -/+ 重写末行，再加新行。"
                    ),
                },
                "expected_versions": {"type": "object", "additionalProperties": {"type": "string"},
                                      "description": "路径到 read_file 的 file_version 映射，过期重读合并"},
            },
            "required": ["patch"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="filesystem",
            use_cases=(
                "局部修改已有代码、配置或文档",
                "一次补丁里处理多个相关文件",
                "安全删除单个文本文件，使用 *** Delete File 而不是 rm/rmdir/unlink",
            ),
            avoid_when=(
                "只改已有文件的一处或少数片段时优先用 edit_file",
                "要完整重写一个文件时用 write_file",
                "要写 PDF、XLSX、图片等二进制文件时用 write_file 的 data_base64",
            ),
            keywords=("patch", "apply patch", "修改文件", "局部编辑", "新增文件", "删除文件"),
            examples=(
                '{"tool": "apply_patch", "patch": "*** Begin Patch\\n*** Update File: notes.txt\\n-last line\\n+last line\\n+appended line\\n*** End Patch\\n"}',
                '{"tool": "apply_patch", "patch": "*** Begin Patch\\n*** Update File: notes.txt\\n-old\\n+new\\n*** End Patch\\n"}',
                '{"tool": "apply_patch", "patch": "*** Begin Patch\\n*** Add File: notes.txt\\n+hello\\n*** End Patch\\n"}',
                '{"tool": "apply_patch", "patch": "*** Begin Patch\\n*** Delete File: obsolete.txt\\n*** End Patch\\n"}',
            ),
        ),
    )


# LLM: 权限和执行仍由统一工具链处理；有限语法回执只含已提交地址，不能更改写入结果或建立另一验收通道。
# 类用途: 提供多文件补丁工具，报告精确引用、部分失败及可选语法观察。
class ApplyPatchTool(FileSystemTool):
    model_spec = _build_apply_patch_model_spec()
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating"),
        idempotency_policy=IdempotencyPolicy("operation"),
        promotes_task=True,
        mutates_workspace=True,
        file_write=BUILTIN_FILE_WRITE_POLICIES[APPLY_PATCH_NAME],
    )

    def __init__(
        self,
        workspace_root: Path,
        workspace_roots: list[Path] | None = None,
        access_options: FileSystemAccessOptions | None = None,
    ):
        super().__init__(
            workspace_root,
            workspace_roots,
            access_options,
        )

    # LLM: 资源锁目标来自完整补丁协议；移动必须同时包含源与目的路径，不从正文猜测。
    # 函数用途: 解析整份补丁的全部写入资源，供统一执行入口使用。
    # seq 253 #5：apply_patch 的写目标在 patch 文本里（Add/Update/Delete File
    # 逐目标），不在 resource_scopes 参数中——经协议从 patch 结构化解析全部
    # 目标文件，operation lock 逐目标覆盖（多文件 patch 全上锁）。
    def effective_write_roots(
        self,
        arguments: dict[str, Any],
        write_boundary: dict[str, Any] | None,
        workspace_root: Path,
    ) -> tuple[str, ...]:
        _ = write_boundary
        try:
            patch = _text_param(
                arguments.get("patch"), name="patch", max_chars=_MAX_WRITE_TEXT_CHARS
            )
            changes = _parse_simple_patch(patch)
        except (ValueError, TypeError):
            return ()
        roots: list[str] = []
        for change in changes:
            for raw_path in (change.get("path"), change.get("move_to")):
                if not raw_path:
                    continue
                try:
                    path = Path(str(raw_path))
                    if not path.is_absolute():
                        path = workspace_root / path
                    roots.append(str(path.resolve()))
                except (OSError, RuntimeError, ValueError):
                    try:
                        roots.append(str(Path(workspace_root).resolve()))
                    except Exception:
                        pass
        return tuple(dict.fromkeys(roots))

    # LLM: artifact_refs 和语法观察只来自实际提交；诊断预算属于本次调用，部分失败保留原 effect，不解析输出正文。
    # 函数用途: 应用补丁，返回引用、删除记录、差异及可选观察，展示不参与权限和成功判断。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        diagnostics = FileSyntaxDiagnostics() if self.enable_file_syntax_diagnostics else None
        patch_started = False
        parsed_changes: list[dict[str, Any]] = []
        try:
            patch = _text_param(params.get("patch"), name="patch", max_chars=_MAX_WRITE_TEXT_CHARS)
            changes = _parse_simple_patch(patch)
            parsed_changes = changes
            versions = _patch_expected_versions(changes, self, params.get("expected_versions"))
            if approval_error := _persona_patch_approval_error(changes, self):
                return ToolHandlerOutcome(
                    "apply_patch",
                    False,
                    approval_error,
                    error_code="PERSONA_WRITE_REQUIRES_TOOL",
                    effect_outcome="not_started",
                )
            quota_changes, display = _preview_patch_quota_changes(changes, self)
            with self.quota_changes(quota_changes):
                patch_started = True
                touched = _apply_simple_patch(changes, self, versions=versions, diagnostics=diagnostics)
        except StaleFileVersionError as exc:
            return stale_write_result(self, exc)
        except (OwnerQuotaExceeded, OwnerQuotaUnavailable) as exc:
            outcome = owner_quota_error_result("apply_patch", exc)
            if not patch_started and not outcome.effect_outcome:
                outcome.effect_outcome = "not_started"
            return outcome
        except PatchApplyError as exc:
            untouched = exc.error_code == "STALE_VERSION" or exc.failed_effect == "none"
            failed_effect = "none" if untouched else exc.failed_effect
            envelope = {
                "files_modified": exc.touched,
                "failed_path": exc.failed_path,
                "artifact_refs": _patch_artifact_refs(self, exc.touched, versions),
                "partial_commit": bool(exc.touched),
                "failed_path_effect": failed_effect,
            }
            if exc.touched:
                return attach_syntax_diagnostics(ToolHandlerOutcome(
                    "apply_patch",
                    False,
                    _patch_failure_message(exc),
                    error_code="TOOL_PARTIAL_COMMIT",
                    reported_error_code=exc.error_code,
                    effect_outcome="failed" if untouched else "unknown",
                    next_action=_PARTIAL_PATCH_NEXT_ACTION,
                    result_envelope=envelope,
                ), diagnostics)
            return attach_syntax_diagnostics(ToolHandlerOutcome(
                "apply_patch",
                False,
                _patch_failure_message(exc),
                error_code=exc.error_code,
                next_action=stale_write_hint(self, exc.cause) if exc.error_code == "STALE_VERSION" else "",
                effect_outcome="not_started" if untouched else "unknown",
                result_envelope=envelope,
            ), diagnostics)
        except PatchTargetMissingError as exc:
            # 目标文件不存在(Update/Delete)→PATH_NOT_FOUND(改路径/先定位)，而非
            # TOOL_INVALID_ARGUMENTS——后者会让模型反复重写补丁文本而非确认路径。
            return ToolHandlerOutcome(
                "apply_patch",
                False,
                str(exc),
                error_code="PATH_NOT_FOUND", next_action=locate_path_hint(),
                effect_outcome="not_started",
            )
        except WriteScopeError as exc:
            return _write_scope_denied_outcome(
                self,
                "apply_patch",
                exc,
                denied_path=_patch_denied_path(exc, parsed_changes, self.workspace_root),
            )
        except FileTooLargeError as exc:
            return ToolHandlerOutcome("apply_patch", False, str(exc), error_code="ARTIFACT_TOO_LARGE", effect_outcome="not_started")
        except ValueError as exc:
            return ToolHandlerOutcome(
                "apply_patch",
                False,
                str(exc),
                error_code="TOOL_INVALID_ARGUMENTS",
                effect_outcome="not_started",
            )
        except OSError as exc:
            return os_error_outcome(
                "apply_patch",
                exc,
                action_label="补丁写入",
                effect_outcome="not_started" if not patch_started else "",
                stage="patch",
                is_mutating=patch_started,
            )
        return attach_syntax_diagnostics(ToolHandlerOutcome(
            "apply_patch",
            True,
            "已应用补丁: " + ", ".join(touched),
            result_envelope={
                "files_modified": list(touched),
                "artifact_refs": _patch_artifact_refs(self, touched, versions),
                **({"display": display} if display else {}),
            },
        ), diagnostics)


# LLM: 失败说明只按结构化字段选：什么都没提交且失败那一项确定没动过时直说"没执行、什么都没改"，部分提交明确指引重读剩余项。
#   纯函数。
# 函数用途: 生成补丁失败时给模型和用户看的说明。
def _patch_failure_message(exc: PatchApplyError) -> str:
    if not exc.touched and exc.failed_effect == "none":
        return f"补丁没有执行，什么都没改：{exc.failed_path} 没删成（{exc}）。"
    if exc.touched:
        return (
            f"补丁部分提交：已提交 {len(exc.touched)} 个路径（{', '.join(exc.touched)}）；"
            f"失败目标 {exc.failed_path}: {exc}。{_PARTIAL_PATCH_NEXT_ACTION}"
        )
    return f"补丁未全部完成，已提交 {len(exc.touched)} 个路径；失败目标 {exc.failed_path}: {exc}"


# LLM: 只用预检路径及实际提交清单；保留删除墓碑供原 registry 更新，不重新猜 cwd 或扫描文件。
# 函数用途: 把显示文件名还原为本次验证的绝对引用，移动同时报告新文件与旧地址删除。
def _patch_artifact_refs(tool: FileSystemTool, touched: list[str], versions: dict) -> list[dict[str, str]]:
    paths = {tool.display_path(path): path for path in versions}
    return [
        {"path": str(paths[name]), "kind": "file", "status": "ready" if paths[name].is_file() else "deleted"}
        for name in dict.fromkeys(touched) if name in paths
    ]


def _parse_simple_patch(patch: str) -> list[dict[str, Any]]:
    lines = _patch_lines(patch)
    changes: list[dict[str, Any]] = []
    index = 1
    while index < len(lines) - 1:
        change, index = _parse_patch_change(lines, index)
        changes.append(change)
    if not changes:
        raise ValueError("apply_patch 没有任何变更")
    return changes


def _patch_lines(patch: str) -> list[str]:
    lines = patch.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0] != "*** Begin Patch":
        raise ValueError("apply_patch 必须以 *** Begin Patch 开始")
    if lines[-1] == "":
        lines = lines[:-1]
    if not lines or lines[-1] != "*** End Patch":
        raise ValueError("apply_patch 必须以 *** End Patch 结束")
    return lines


def _parse_patch_change(lines: list[str], index: int) -> tuple[dict[str, Any], int]:
    line = lines[index]
    if line.startswith("*** Add File: "):
        return _parse_add_file(lines, index)
    if line.startswith("*** Delete File: "):
        return {"type": "delete", "path": line.removeprefix("*** Delete File: ").strip()}, index + 1
    if line.startswith("*** Update File: "):
        return _parse_update_file(lines, index)
    raise ValueError(
        f"未知补丁段: {line}。文件头必须把相对路径写在同一行，且冒号后保留一个空格；"
        "例如：*** Update File: notes.txt。完整最小示例："
        "*** Begin Patch\\n*** Update File: notes.txt\\n-old\\n+new\\n*** End Patch"
    )


# LLM: Add headers require a non-empty relative path and at least one + line, matching 会话运行时's add_line+ grammar; empty files should use write_file explicitly.
# 函数用途: 解析新增文件段；缺路径或没有任何新增行时给模型可直接照抄的格式错误。
def _parse_add_file(lines: list[str], index: int) -> tuple[dict[str, Any], int]:
    path = lines[index].removeprefix("*** Add File: ").strip()
    if not path:
        raise ValueError("Add File 缺少相对路径；正确格式：*** Add File: notes.txt")
    body: list[str] = []
    index += 1
    while index < len(lines) - 1 and not lines[index].startswith("*** "):
        if not lines[index].startswith("+"):
            raise ValueError(f"新增文件 {path} 的内容行必须以 + 开头")
        body.append(lines[index][1:])
        index += 1
    if not body:
        raise ValueError(
            f"Add File 段不能为空: {path}；文件内容的每一行都必须以 + 开头"
        )
    content = "\n".join(body) + ("\n" if body else "")
    return {"type": "add", "path": path, "content": content}, index


# LLM: 每个 @@ 对应独立 hunk，保留显式上下文和 EOF 标记；不得把不相邻块拼成一个字符串。
# 函数用途: 解析更新/移动段；空补丁不能伪装成成功，并用完整追加示例帮助模型一次修对。
def _parse_update_file(lines: list[str], index: int) -> tuple[dict[str, Any], int]:
    path = lines[index].removeprefix("*** Update File: ").strip()
    if not path:
        raise ValueError("Update File 缺少相对路径；正确格式：*** Update File: notes.txt")
    index += 1
    move_to, index = _parse_optional_move(lines, index)
    old: list[str] = []
    new: list[str] = []
    chunks: list[dict[str, Any]] = []
    context = ""
    end_of_file = False
    while index < len(lines) - 1:
        line = lines[index]
        if line == "*** End of File":
            end_of_file = True
            index += 1
            break
        if line.startswith("*** "):
            break
        if line.startswith("@@"):
            if old or new:
                chunks.append({"old": old, "new": new, "context": context, "eof": False})
                old, new = [], []
            context = line[2:].lstrip()
        else:
            _append_update_line(line, old, new)
        index += 1
    if old or new:
        chunks.append({"old": old, "new": new, "context": context, "eof": end_of_file})
    if not move_to and not any(chunk["old"] != chunk["new"] for chunk in chunks):
        raise ValueError(
            f"Update File 段不能为空或只有未变上下文: {path}。"
            "替换示例：-old\\n+new；末尾追加示例："
            "-last line\\n+last line\\n+appended line"
        )
    return {"type": "update", "path": path, "move_to": move_to, "chunks": chunks}, index


def _parse_optional_move(lines: list[str], index: int) -> tuple[str, int]:
    if index < len(lines) - 1 and lines[index].startswith("*** Move to: "):
        return lines[index].removeprefix("*** Move to: ").strip(), index + 1
    return "", index


# LLM: Update line parsing remains byte-explicit and safe; malformed lines get a complete prefixed-line example instead of a vague parser error that causes blind retries.
# 函数用途: 把一行 Update 补丁分到旧内容、新内容或共同上下文；漏写前缀时直接说明空格也是语法的一部分。
def _append_update_line(current: str, old: list[str], new: list[str]) -> None:
    if current == "":
        old.append("")
        new.append("")
        return
    if current.startswith(" "):
        old.append(current[1:])
        new.append(current[1:])
        return
    if current.startswith("-"):
        old.append(current[1:])
        return
    if current.startswith("+"):
        new.append(current[1:])
        return
    raise ValueError(
        f"无法解析 Update 补丁行: {current}。每行必须以 +（新增）、-（删除）"
        "或一个真实空格（未变化上下文）开头；例如：-old\\n+new。"
        "不要直接写没有前缀的文件正文。"
    )


# LLM: 同份补丁共享局部诊断预算和版本；外部变化必须报部分提交，已提交观察保留，不回滚并发写入。
# 函数用途: 顺序执行预检补丁，复核版本并透传本次调用的可选语法观察。
def _apply_simple_patch(changes: list[dict[str, Any]], tool: FileSystemTool, *, versions: dict | None = None,
                        diagnostics: FileSyntaxDiagnostics | None = None) -> list[str]:
    touched: list[str] = []
    for change in changes:
        target = tool.resolve_write_path(str(change["path"]))
        expected_target_version: str | None = versions.get(target) if versions is not None else None
        destination = target
        expected_dest_version: str | None = expected_target_version
        previous_count = len(touched)
        try:
            if expected_target_version is None:
                expected_target_version = file_version(target)
            if change.get("type") == "update":
                destination = _patch_destination(change, target, tool)
            if destination != target:
                expected_dest_version = (
                    versions.get(destination)
                    if versions is not None and destination in versions
                    else file_version(destination)
                )
            else:
                expected_dest_version = expected_target_version
            if versions is not None:
                check_file_version(target, versions.get(target))
            _apply_patch_change(change, target, tool, touched, diagnostics)
            if versions is not None:
                changed = (tool.resolve_write_path(name) for name in touched[previous_count:])
                versions.update((path, file_version(path)) for path in changed)
        except (OSError, ValueError) as exc:
            if isinstance(exc, WriteScopeError) and not touched:
                raise
            unchanged = isinstance(exc, StaleFileVersionError) or (write_not_started(exc) and len(touched) == previous_count) or _patch_target_proven_unchanged(
                target,
                destination=destination,
                expected_target_version=expected_target_version,
                expected_dest_version=expected_dest_version,
                committed_in_step=len(touched) > previous_count,
            )
            raise PatchApplyError(exc, touched, tool.display_path(target),
                                  failed_effect="none" if unchanged else "unknown") from exc
    return touched


def _patch_target_proven_unchanged(
    target: Path,
    *,
    destination: Path,
    expected_target_version: str | None,
    expected_dest_version: str | None,
    committed_in_step: bool,
) -> bool:
    """确认失败步骤未改动目标文件；stat 异常或指纹变化均按未证明处理。"""
    try:
        if expected_target_version is None or file_version(target) != expected_target_version:
            return False
        if (
            destination != target
            and not committed_in_step
            and (expected_dest_version is None or file_version(destination) != expected_dest_version)
        ):
            return False
        return True
    except OSError:
        return False


# LLM: 单目标分发不拥有版本或事务权威；调用方持有预算和提交列表，失败不得隐藏已发生的副作用。
# 函数用途: 分发增删改操作，并传递同一份本次调用语法观察。
def _apply_patch_change(change: dict, target: Path, tool: FileSystemTool, touched: list[str],
                        diagnostics: FileSyntaxDiagnostics | None = None) -> None:
    kind = str(change["type"])
    if kind == "add":
        _apply_add_patch(change, target, tool, touched, diagnostics)
    elif kind == "delete":
        _apply_delete_patch(target, tool, touched, diagnostics)
    elif kind == "update":
        _apply_update_patch(change, target, tool, touched, diagnostics)
    else:
        raise ValueError(f"未知补丁类型: {kind}")


# LLM: 版本映射只能指向当前补丁实际目标，权限仍由 resolve_write_path 决定；不构造任务目录所有权。
# 函数用途: 验证预期版本并冻结预检前文件状态，供整份补丁后续核对。
def _patch_expected_versions(changes: list, tool: FileSystemTool, expected: object) -> dict[Path, str]:
    if expected is not None and not isinstance(expected, dict):
        raise ValueError("expected_versions 必须是路径到版本字符串的对象")
    paths = list(_persona_patch_paths(changes, tool))
    versions = {path: file_version(path) for path in paths}
    for raw, version in (expected or {}).items():
        path = tool.resolve_write_path(raw)
        if path not in versions:
            raise ValueError("expected_versions 只能包含当前补丁的目标路径")
        versions[path] = check_file_version(path, version)
    return versions


# LLM: 预检必须按补丁顺序模拟同路径的连续变更，并同时生成与最终字节一致的 UI diff；UI 数据不能反向改变配额裁决。
# 函数用途: 在真正写盘前验证全部目标、计算配额变化，并整理单文件或多文件差异预览。
def _patch_denied_path(
    exc: WriteScopeError,
    changes: list[dict[str, Any]],
    workspace_root: Path,
) -> str:
    explicit_target = str(getattr(exc, "target_path", "") or "").strip()
    if explicit_target:
        return explicit_target
    msg = str(exc)
    if "target=" in msg:
        raw_target = msg.partition("target=")[2]
        if " workspace_roots=" in raw_target:
            raw_target = raw_target.partition(" workspace_roots=")[0]
        else:
            raw_target = raw_target.split(None, 1)[0]
        target_token = raw_target.strip()
        if target_token:
            return target_token
    candidates: list[str] = []
    for change in changes:
        for raw in (change.get("move_to"), change.get("path")):
            text = str(raw or "").strip()
            if not text:
                continue
            candidates.append(text)
            path = Path(text).expanduser()
            if not path.is_absolute():
                path = workspace_root / path
            resolved = str(path.resolve(strict=False))
            if resolved in msg or text in msg:
                return text
    return candidates[0] if candidates else ""


def _preview_patch_quota_changes(
    changes: list[dict[str, Any]],
    tool: FileSystemTool,
) -> tuple[list[OwnerQuotaChange], dict[str, Any]]:
    """Validate the complete text patch and project its final file sizes before mutation."""

    states: dict[Path, bytes | None] = {}
    display_files: list[dict[str, Any]] = []

    def current_bytes(path: Path) -> bytes | None:
        if path in states:
            return states[path]
        if not path.exists():
            return None
        if not path.is_file():
            raise ValueError(f"补丁目标不是文件: {tool.display_path(path)}")
        states[path] = read_whole_file(path)
        return states[path]

    for change in changes:
        kind = str(change["type"])
        target = tool.resolve_write_path(str(change["path"]))
        try:
            existing = current_bytes(target)
        except FileTooLargeError:
            if kind != "delete":
                raise
            # 删除不需要内容，只是不展示被删的正文。
            existing = b""
        if kind == "add":
            if existing is not None:
                raise ValueError(f"新增文件已存在: {tool.display_path(target)}")
            added_content = str(change["content"])
            states[target] = added_content.encode("utf-8")
            display_files.append(
                build_text_diff_display(tool.display_path(target), "", added_content)
            )
            continue
        if kind == "delete":
            if existing is None:
                raise PatchTargetMissingError(f"删除文件不存在: {tool.display_path(target)}")
            deleted_content = _decode_patch_display_text(existing)
            if deleted_content is not None:
                display_files.append(
                    build_text_diff_display(tool.display_path(target), deleted_content, "")
                )
            states[target] = None
            continue
        if kind != "update":
            raise ValueError(f"未知补丁类型: {kind}")
        if existing is None:
            raise PatchTargetMissingError(f"更新文件不存在: {tool.display_path(target)}")
        content = decode_bytes(existing)[0].replace("\r\n", "\n").replace("\r", "\n")
        updated_text = _apply_update_chunks(change, content, tool.display_path(target))
        updated = encode_like_original(updated_text, existing)
        destination = _patch_destination(change, target, tool)
        if destination != target and current_bytes(destination) is not None:
            raise ValueError(f"移动目标已存在，未覆盖: {tool.display_path(destination)}")
        states[destination] = updated
        if destination != target:
            states[target] = None
        display_files.append(
            build_text_diff_display(
                tool.display_path(destination),
                content,
                updated_text,
            )
        )
    quota_changes = [
        OwnerQuotaChange(path, None if content is None else len(content))
        for path, content in states.items()
    ]
    return quota_changes, _patch_display(display_files)


# LLM: 删除补丁可能命中历史上允许的二进制文件；展示解码失败必须静默省略该文件，不能改变原有删除语义。
# 函数用途: 尝试把补丁目标字节解成 UTF-8 文本供差异展示。
def _decode_patch_display_text(content: bytes) -> str | None:
    try:
        return decode_bytes(content)[0]
    except UnicodeError:
        return None


# LLM: 单文件沿用diff schema，多文件保存完整执行时快照；只在持久展示归档后生成有界传输预览。
# 函数用途: 保留补丁当时的全部文件差异，不从之后可能被修改的磁盘文件重建。
def _patch_display(files: list[dict[str, Any]]) -> dict[str, Any]:
    if len(files) == 1:
        return files[0]
    if not files:
        return {}
    return {
        "kind": "patch",
        "files": files,
        "hidden_files": 0,
    }


def _persona_patch_approval_error(changes: list[dict[str, Any]], tool: FileSystemTool) -> str:
    """整份补丁先预检，避免先改普通文件、后碰 SOUL 时留下半份变更。"""
    for target in _persona_patch_paths(changes, tool):
        if error := _persona_approval_write_error(target, tool.protected_persona_root):
            return error
    return ""


def _persona_patch_paths(changes: list[dict[str, Any]], tool: FileSystemTool) -> Iterator[Path]:
    for change in changes:
        yield tool.resolve_write_path(str(change.get("path") or ""))
        if move_to := str(change.get("move_to") or "").strip():
            yield tool.resolve_write_path(move_to)


# LLM: 新增仍用 create_only 防并发覆盖；发布和 touched 登记后隔离诊断收集普通异常，取消仍传播。
# 函数用途: 创建补丁文件并汇集可选语法回执，诊断故障不制造部分写入失败。
def _apply_add_patch(
    change: dict[str, Any],
    target: Path,
    tool: FileSystemTool,
    touched: list[str],
    diagnostics: FileSyntaxDiagnostics | None = None,
) -> None:
    if target.exists():
        raise ValueError(f"新增文件已存在: {tool.display_path(target)}")
    observation = _atomic_write_bytes(target, str(change["content"]).encode("utf-8"), create_only=True, diagnostics=diagnostics)
    touched.append(tool.display_path(target))
    update_syntax_diagnostics(diagnostics, observation)


def _unlink_patch_file(target: Path, tool: FileSystemTool, expected_version: str | None = None) -> None:
    parent_fd: int | None = None
    try:
        parent_fd = _open_anchored_parent(target, tool.granted_external_roots)
        if parent_fd is None:
            if not target.exists():
                raise PatchTargetMissingError(f"删除文件不存在: {tool.display_path(target)}")
            if not target.is_file():
                raise ValueError(f"删除目标不是文件: {tool.display_path(target)}")
            return target.unlink()
        if (info := _stat_anchored_leaf(parent_fd, target, expected_version)) is None:
            raise FileNotFoundError(target)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"删除目标不是文件: {tool.display_path(target)}")
        os.unlink(target.name, dir_fd=parent_fd)
    except FileNotFoundError as exc:
        raise PatchTargetMissingError(f"删除文件不存在: {tool.display_path(target)}") from exc
    except OSError as exc:
        if parent_fd is None or expected_version is None or not isinstance(exc, StaleFileVersionError):
            exc.write_not_started = True
        raise
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


# LLM: unlink 成功才记提交并移除观察；隔离 discard 普通异常，诊断不可用时不输出旧地址，取消仍传播。
# 函数用途: 删除补丁文件并更新可选诊断，不因观察清理失败中止真实文件修改。
def _apply_delete_patch(target: Path, tool: FileSystemTool, touched: list[str],
                        diagnostics: FileSyntaxDiagnostics | None = None) -> None:
    _unlink_patch_file(target, tool)
    touched.append(tool.display_path(target))
    update_syntax_diagnostics(diagnostics, deleted_path=target)


# LLM: 移动先登记目标再删除源；诊断收集统一隔离普通异常，真实发布或删除失败仍保留原部分提交语义。
# 函数用途: 按原编码和权限更新或移动文件，诊断失败不阻断源删除，也不让旧观察残留到回执。
def _apply_update_patch(
    change: dict[str, Any],
    target: Path,
    tool: FileSystemTool,
    touched: list[str],
    diagnostics: FileSyntaxDiagnostics | None = None,
) -> None:
    if not target.exists():
        raise PatchTargetMissingError(f"更新文件不存在: {tool.display_path(target)}")
    observed_version = file_version(target)
    original = read_whole_file(target)
    content = decode_bytes(original)[0].replace("\r\n", "\n").replace("\r", "\n")
    updated = _apply_update_chunks(change, content, tool.display_path(target))
    destination = _patch_destination(change, target, tool)
    if destination != target and destination.exists():
        raise ValueError(f"移动目标已存在，未覆盖: {tool.display_path(destination)}")
    check_file_version(target, observed_version)
    observation = _atomic_write_bytes(destination, encode_like_original(updated, original),
                        create_only=destination != target, file_mode=target.stat().st_mode & 0o777,
                        expected_version=observed_version if destination == target else "absent", diagnostics=diagnostics)
    touched.append(tool.display_path(destination))
    update_syntax_diagnostics(diagnostics, observation)
    if destination != target:
        check_file_version(target, observed_version)
        _unlink_patch_file(target, tool, expected_version=observed_version)
        touched.append(tool.display_path(target))
        update_syntax_diagnostics(diagnostics, deleted_path=target)


# LLM: 先在原行数组定位各块、最后逆序应用；歧义必须要求更多上下文。
# 函数用途: 应用独立的多 hunk，保留未改区域；删除、EOF 与纯追加均有明确语义。
def _apply_update_chunks(change: dict[str, Any], content: str, display_path: str) -> str:
    lines = content.split("\n")
    trailing_newline = bool(lines and lines[-1] == "")
    if trailing_newline:
        lines.pop()
    cursor = 0
    replacements: list[tuple[int, int, list[str]]] = []
    for chunk in change["chunks"]:
        context = chunk["context"]
        if context:
            positions = [i for i in range(cursor, len(lines)) if lines[i] == context]
            if len(positions) != 1:
                raise ValueError(f"补丁跳转上下文未唯一命中: {display_path}: {context}")
            cursor = positions[0] + 1
        old, new = chunk["old"], chunk["new"]
        if not old:
            replacements.append((len(lines), 0, new))
            continue
        matches = [i for i in range(cursor, len(lines) - len(old) + 1)
                   if lines[i:i + len(old)] == old and (not chunk["eof"] or i + len(old) == len(lines))]
        if len(matches) != 1:
            expected = "\n".join(old)[:_MAX_MISSING_CONTEXT_PREVIEW_CHARS]
            reason = "未命中" if not matches else "不唯一"
            raise ValueError(
                f"补丁上下文{reason}: {display_path}\n未找到唯一的以下补丁原始行:\n{expected}\n"
                "匹配按「精确→忽略行尾空白→忽略首尾空白」三级放宽，"
                "所以上下文包含空格与缩进差异通常仍能命中；"
                "请 read_file 读取最新原文并增加上下文；局部修改也可用 edit_file。"
            )
        start = matches[0]
        replacements.append((start, len(old), new))
        cursor = start + len(old)
    for start, count, new in reversed(replacements):
        lines[start:start + count] = new
    return "\n".join(lines) + ("\n" if trailing_newline and lines else "")


def _patch_destination(change: dict[str, Any], target: Path, tool: FileSystemTool) -> Path:
    move_to = str(change.get("move_to") or "").strip()
    return tool.resolve_write_path(move_to) if move_to else target
