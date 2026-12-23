# LLM: 子代理精确线程通过 ThreadStore 写入原目录；已有线程补齐必须在原线程锁内读最新状态，不能覆盖并发模型选择或 Compact。
# 模块用途: 按稳定运行身份创建或恢复子代理线程，保留原 owner、谱系和目录冲突校验。
"""Agent ConversationThread exact-id materialization and collision checks."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from ..capability.subagent_entry_authority import PACKAGE_ENTRY_PURPOSE, SubagentEntryInitialization
from ..gateway_parts.io import locked_file_transition
from ..runtime_errors import DataCorruptionError
from ..settings.thread_model_selection import (
    SUBAGENT_MODEL_ADVICE_KEY,
    PendingSubagentModelAdvice,
    fill_missing_child_model,
)
from .learning_source import thread_source_projection
from .models import ConversationThread
from .store_io import now, read_json_object_report, safe_file_stem
from .store_threads import (
    normalized_runtime_workspace_roots,
)

# 仅真正新建且携带宿主建议或 typed 包入口材料的 child 获得资格；旧 thread / pending 绝不补发。
SUBAGENT_FIRST_REQUEST_KEY = "host_subagent_first_request.v1"

if TYPE_CHECKING:
    from .store_threads import ThreadStore


# LLM: 子代理线程仅使用宿主生成的精确ID；在原线程锁内重读后补身份，不从模型属性覆盖主线typed身份。
# records are re-read under the original thread transaction before filling missing identity;
# the transition lock only serializes materialization and cannot guard model/Compact updates.
# LLM: typed advice/包入口材料只初始化新 thread；原 advice marker 字节不变，existing 不重放资格，发送仍走原子栅栏。
# 函数用途: 为确定运行物化独立线程及待验证建议，已有记录只在原线程锁内补缺失身份。
def ensure_agent_thread_record(
    store: ThreadStore,
    request: dict[str, Any],
    staged: StagedAgentThread | None = None,
) -> ConversationThread:
    thread_id = str(request.get("thread_id") or "").strip()
    agent_run_id = str(request.get("agent_run_id") or "").strip()
    if not thread_id or safe_file_stem(thread_id) != thread_id:
        raise ValueError("agent thread_id must be a safe exact identifier")
    if not agent_run_id:
        raise ValueError("agent_run_id is required")
    from ..user_space import kept_files

    path = store.storage.thread_path(thread_id)
    kept_transition = store.storage.threads_dir / "transitions" / f"agent-{thread_id}.transition"
    transition = kept_transition if kept_files.will_use_kept(kept_transition) else path.with_name(f".{path.name}.agent-thread")
    with locked_file_transition(transition):
        if staged is not None:
            # 新线程由原子写事务核对首次写入，竞争者已落盘时不得覆盖。
            if staged.path is None:
                from ..gateway_parts.io import GatewayInitialWriteConflict

                if kept_files.active_ref(path) is not None and kept_files.exists(path):
                    raise GatewayInitialWriteConflict(path)
                store.write(staged.thread)
            else:
                store.write(staged.thread, prepared_path=staged.path)
            return staged.thread
        current = now(request.get("now"))
        expected_metadata = _agent_metadata(request, thread_id, agent_run_id)
        payload, error = read_json_object_report(
            path,
            context="conversation.agent_thread.read",
        )
        if error is not None:
            raise DataCorruptionError(str(error))
        if payload:
            return store.update_atomic(
                thread_id,
                lambda latest: _ensure_existing_agent_thread(
                    latest,
                    request=request,
                    expected_metadata=expected_metadata,
                    current=current,
                ),
            )
        thread = _new_agent_thread(request, thread_id, agent_run_id, expected_metadata, current)
        store.write(thread)
        return thread


@dataclass(frozen=True)
class StagedAgentThread:
    request: dict[str, Any]
    thread: ConversationThread
    path: Path | None


def stage_agent_thread(store: ThreadStore, request: dict[str, Any], stack: ExitStack) -> StagedAgentThread:
    from ..common.json_io import write_private_json_file_atomic_no_newline_unlocked
    from ..common.nofollow_fs import ensure_private_dir
    from ..user_space import kept_files

    thread_id, run_id = request["thread_id"], request["agent_run_id"]
    metadata = _agent_metadata(request, thread_id, run_id)
    thread = _new_agent_thread(request, thread_id, run_id, metadata, now(request.get("now")))
    target = store.storage.thread_path(thread_id)
    if kept_files.will_use_kept(target):
        return StagedAgentThread(request, thread, None)
    # 会话目录可独立挂载；在正式线程目录的卷上预写，原首写事务仍只做原子替换。
    parent = target.parent
    ensure_private_dir(parent)
    path = Path(stack.enter_context(TemporaryDirectory(dir=parent, prefix=".pending-"))) / "thread.json"
    write_private_json_file_atomic_no_newline_unlocked(path, thread.to_dict(), durable=True)
    return StagedAgentThread(request, thread, path)


def _agent_metadata(request, thread_id, agent_run_id):
    return {
        "thread_kind": "agent",
        "agent_run_id": agent_run_id,
        "parent_agent_thread_id": str(
            request.get("parent_agent_thread_id") or ""
        ).strip(),
        "root_agent_thread_id": str(
            request.get("root_agent_thread_id") or thread_id
        ).strip(),
        "agent_depth": max(0, int(request.get("agent_depth") or 0)),
    }


def _new_agent_thread(request, thread_id, agent_run_id, expected_metadata, current):
    advice = request.get("model_advice")
    entry = request.get("package_entry_initialization")
    if entry is not None and (not isinstance(entry, SubagentEntryInitialization)
                              or entry.run_id != agent_run_id or entry.thread_id != thread_id):
        raise ValueError("subagent package entry requires an exact host preparation")
    if advice is not None:
        if not isinstance(advice, PendingSubagentModelAdvice):
            raise ValueError("subagent model advice requires a host preparation")
        expected_metadata[SUBAGENT_MODEL_ADVICE_KEY] = advice.pending_metadata(run_id=agent_run_id, thread_id=thread_id)
        expected_metadata[SUBAGENT_FIRST_REQUEST_KEY] = {
            "schema": SUBAGENT_FIRST_REQUEST_KEY, "status": "unsubmitted",
            "operation_id": advice.operation_id, "child_run_id": agent_run_id,
            "child_thread_id": thread_id,
        }
    elif entry is not None:
        expected_metadata[SUBAGENT_FIRST_REQUEST_KEY] = {
            "schema": SUBAGENT_FIRST_REQUEST_KEY, "status": "unsubmitted",
            "child_run_id": agent_run_id, "child_thread_id": thread_id, "purpose": PACKAGE_ENTRY_PURPOSE,
        }
    thread = ConversationThread(
        thread_id=thread_id,
        canonical_user_id=str(
            request.get("canonical_user_id") or agent_run_id
        ).strip(),
        owner_id=str(request.get("owner_id") or "").strip(),
        owner_home=str(request.get("owner_home") or "").strip(),
        # 子代理线程来源由宿主在 spawn 边界冻结；坏值或旧入口缺省时归一为空（未知、不可学）。
        # 已有线程走 _ensure_existing_agent_thread，不覆盖创建时的来源。
        learning_source=thread_source_projection(request.get("learning_source")) or {},
        model_profile_id=str(request.get("model_profile_id") or "default"),
        model_selection_revision=1,
        model_selection_source="explicit" if request.get("explicit_model") is True else "inherited",
        model_selection_last_explicit_revision=int(request.get("explicit_model") is True),
        # 子代理档位只在物化新线程时写入一次；已有线程（恢复、重放）保持创建时的档位。
        reasoning_effort=str(request.get("reasoning_effort") or ""),
        title=str(request.get("title") or agent_run_id).strip()[:240],
        created_at=current,
        updated_at=current,
        cwd=str(request.get("cwd") or "").strip(),
        runtime_workspace_roots=normalized_runtime_workspace_roots(
            request.get("runtime_workspace_roots")
        ),
        metadata=expected_metadata,
    )
    return thread


# LLM: Called only with the current record from ThreadStore.update_atomic; preserve model,
# Compact, pending decision metadata and unknown extension fields. Changed lineage is a collision.
# 函数用途: 在原线程文件锁中补缺失身份，确需补空模型时同次前进继承版本；不补首次资格、不自行写盘。
def _ensure_existing_agent_thread(
    thread: ConversationThread,
    *,
    request: dict[str, Any],
    expected_metadata: dict[str, object],
    current: float,
) -> ConversationThread:
    expected_id = str(request.get("thread_id") or "").strip()
    if thread.thread_id != expected_id:
        raise DataCorruptionError(f"agent thread identity is invalid: {expected_id}")
    if thread.channel_bindings:
        raise DataCorruptionError(
            f"agent thread collides with a channel-bound thread: {expected_id}"
        )
    metadata = dict(thread.metadata or {})
    existing_kind = str(metadata.get("thread_kind") or "").strip()
    existing_run_id = str(metadata.get("agent_run_id") or "").strip()
    if existing_kind not in {"", "agent"} or existing_run_id not in {
        "",
        str(expected_metadata["agent_run_id"]),
    }:
        raise DataCorruptionError(f"agent thread run identity conflicts: {expected_id}")
    for key in ("parent_agent_thread_id", "root_agent_thread_id"):
        existing = str(metadata.get(key) or "").strip()
        expected = str(expected_metadata.get(key) or "").strip()
        if existing and expected and existing != expected:
            raise DataCorruptionError(
                f"agent thread lineage conflicts: {expected_id}:{key}"
            )
    expected_owner = str(request.get("owner_id") or "").strip()
    expected_owner_home = str(request.get("owner_home") or "").strip()
    if thread.owner_id and expected_owner and thread.owner_id != expected_owner:
        raise DataCorruptionError(f"agent thread owner conflicts: {expected_id}")
    if (
        thread.owner_home
        and expected_owner_home
        and thread.owner_home != expected_owner_home
    ):
        raise DataCorruptionError(f"agent thread owner home conflicts: {expected_id}")
    requested_cwd = str(request.get("cwd") or "").strip()
    requested_roots = normalized_runtime_workspace_roots(
        request.get("runtime_workspace_roots")
    )
    if thread.cwd and requested_cwd and thread.cwd != requested_cwd:
        raise DataCorruptionError(f"agent thread cwd conflicts: {expected_id}")
    if (
        thread.runtime_workspace_roots
        and requested_roots
        and thread.runtime_workspace_roots != requested_roots
    ):
        raise DataCorruptionError(
            f"agent thread workspace roots conflict: {expected_id}"
        )
    metadata.update(
        {
            key: value
            for key, value in expected_metadata.items()
            if value not in {"", None}
        }
    )
    thread = fill_missing_child_model(thread, str(request.get("model_profile_id") or "default"),
                                      explicit=request.get("explicit_model") is True)
    updated = replace(
        thread,
        canonical_user_id=(
            thread.canonical_user_id
            or str(request.get("canonical_user_id") or "").strip()
        ),
        owner_id=thread.owner_id or expected_owner,
        owner_home=thread.owner_home or expected_owner_home,
        title=thread.title or str(request.get("title") or "").strip()[:240],
        cwd=thread.cwd or requested_cwd,
        runtime_workspace_roots=thread.runtime_workspace_roots or requested_roots,
        metadata=metadata,
        updated_at=max(thread.updated_at, current),
    )
    return updated
