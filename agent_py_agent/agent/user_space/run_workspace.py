
from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.cache_freshness import cache_stat_signature
from ..common.json_io import (
    _sync_parent_directory,
    append_private_jsonl_records_unlocked,
    locked_json_path,
    private_text_file_matches,
    read_private_text,
    terminal_json_path,
    workspace_pin_owner,
    workspace_pin_publication,
    write_private_json_file_atomic,
    write_private_json_file_atomic_unlocked,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    BinaryFileSnapshot,
    _openat_directory,
    ensure_private_dir,
    open_directory_beneath,
    open_readonly_file_beneath,
    publish_exclusive,
    read_bytes_beneath,
    read_bytes_snapshot_beneath,
    read_tail_snapshot_beneath,
)
from ..contracts.state_machine import REGISTERED_STATES, VERIFICATION_STATES
from ..path_access_policy import resolve_access_path
from .home_layout import task_workspace_path
from .task_title import (
    collapse_dashes,
    concise_task_title,
    looks_like_machine_id,
    prompt_fingerprint,
    workspace_slug_char,
)

if TYPE_CHECKING:
    from .context_bundle_artifacts import MainContextBundleArtifactUpdateRequest

_RUN_WORKSPACE_FINISH_STATUSES = frozenset(
    {"DONE", "FAILED", "CANCELLED", "ABANDONED", "TIMEOUT", "CHANNEL_ERROR", "BLOCKED"}
)


@dataclass(frozen=True)
class RunWorkspacePaths:
    root: Path
    work_dir: Path
    output_dir: Path
    runtime_dir: Path
    agents_dir: Path
    logs_dir: Path
    collab_dir: Path
    collab_blackboard_md: Path
    collab_messages_jsonl: Path
    collab_findings_jsonl: Path
    collab_evidence_packets_dir: Path
    artifacts_dir: Path
    artifact_manifest_json: Path
    summaries_dir: Path
    task_yaml: Path
    workspace_json: Path
    state_json: Path
    timeline_jsonl: Path
    delivery_contract: dict | None = None


# run_workspace.json 里记这一轮任务链接所在会话库的键（运行目录页 run_workspace_locks 读同一个键）。
RUN_TASK_LINK_STORE_KEY = "task_link_store"


@dataclass(frozen=True)
class EnsureRunWorkspaceRequest:
    home: str | Path
    template: str
    task_name: str
    user_prompt: str
    request_id: str = ""
    run_id: str = ""
    task_id: str = ""
    owner_id: str = ""
    owner_home: str = ""
    source: str = "run"
    created_at: str | None = None
    delivery_contract: dict | None = None
    # 这一轮的代理把任务链接写在哪个会话库（相对 owner_home 的路径，如 workspace/runtime/workspaces/<scope>/
    # conversations）。本版新建的运行记进 run_workspace.json，运行目录页按它精确找链接，不必逐个工作区探。
    task_link_store: str = ""
    on_initial_state: Callable[[Path, Callable], None] | None = None


# LLM: 该请求只携带 host 已裁决的结构化终态与精确 workspace 身份，不能放入模型正文或推断字段。
# 类用途: 描述一次 standalone 工作区收尾要核对的身份、状态和审计时间。
@dataclass(frozen=True)
class FinishRunWorkspaceRequest:
    root: str | Path
    request_id: str = ""
    run_id: str = ""
    task_id: str = ""
    status: str = "DONE"
    verification_status: str = "UNVERIFIED"
    runtime_status: str = "ok"
    runtime_reason: str = ""
    runtime_source: str = ""
    finished_at: str | None = None


# LLM: 终态规范化值只在一次 finish 调用内部流转，不是新的持久 schema 或第二状态源。
# 类用途: 把已经校验的状态、验证状态、终结运行 ID 和时间作为一个整体传给锁内写入逻辑。
@dataclass(frozen=True)
class _RunWorkspaceTerminal:
    status: str
    verification: str
    run_id: str
    finished_at: str
    updated_at: float


def ensure_run_workspace(request: EnsureRunWorkspaceRequest) -> RunWorkspacePaths:
    return activate_run_workspace(run_workspace_paths(request).root, request)


@dataclass
class _DirectoryBirth:
    root: Path
    owner: Path
    task_id: str
    run_id: str
    pid: int
    directory: os.stat_result
    work: os.stat_result | None = None
    pending: bool = True

    def publish(self) -> os.stat_result:
        if not self.pending or self.pid != os.getpid() or not os.path.samestat(self.directory, self.root.lstat()):
            raise ValueError(f"新建目录已交出或已换件，未重复发表 {self.root}")
        self.pending = False
        return self.directory


@dataclass(frozen=True)
class WorkspaceCleanup:
    status: str
    files: int = 0
    directories: int = 0
    failed_kind: str = ""


def remove_unmodified_run_workspace(
    root: str | Path,
    *,
    owner_home: str | Path,
    task_id: str,
    run_id: str = "",
    birth: _DirectoryBirth | None = None,
) -> WorkspaceCleanup:
    """只消费本进程仍持有的创建凭据。原件内容相似、任务被替代均不能作创建证明。"""
    kept = WorkspaceCleanup("kept")
    if (not task_id or not run_id or not owner_home or not isinstance(birth, _DirectoryBirth)
            or not birth.pending or birth.pid != os.getpid() or birth.run_id != run_id or birth.task_id != task_id
            or birth.root != Path(root) or birth.owner != Path(owner_home)):
        return kept
    birth.pending = False
    target = birth.root
    try:
        parts = target.relative_to(birth.owner).parts
        if len(parts) != 3 or parts[0] not in ("tasks", "runs") or ".." in parts:
            return kept
        with ExitStack() as stack:
            parent = open_directory_beneath(birth.owner, parts[:-1], require_dir_fd=True)
            stack.callback(os.close, parent)
            current = _openat_directory(parent, target.name)
            stack.callback(os.close, current)
            if (not os.path.samestat(os.fstat(current), birth.directory)
                    or not _unchanged_empty_run(current, birth)):
                return kept
            # 不逐件删除。先用同一父目录句柄独占改名，再看一次原目录，后来者可以安全占用原名。
            private = f".withdraw-{uuid.uuid4().hex}"
            publish_exclusive(target.name, private, directory=parent)
            return _withdraw_empty_run(parent, current, private, birth)
    except (OSError, RuntimeError, ValueError) as exc:  # keep: 未取得可核验的私名就不清理。
        logging.getLogger(__name__).warning("未撤销运行目录 task=%s run=%s path=%s: %s", task_id, run_id, target, exc)
        return kept


def _unchanged_empty_run(current: int, birth: _DirectoryBirth) -> bool:
    with os.scandir(current) as entries:
        first = next(entries, None)
        if birth.work is None:
            return first is None
        if first is None or first.name != "work" or next(entries, None) is not None:
            return False
    work = _openat_directory(current, "work")
    try:
        if cache_stat_signature(os.fstat(work)) != cache_stat_signature(birth.work):
            return False
        with os.scandir(work) as contents:
            return next(contents, None) is None
    finally:
        os.close(work)


def _withdraw_empty_run(parent: int, current: int, private: str, birth: _DirectoryBirth) -> WorkspaceCleanup:
    removed = 0
    location = birth.root.with_name(private)
    reason = "目录内容已变化"
    try:
        if not os.path.samestat(os.stat(private, dir_fd=parent, follow_symlinks=False), birth.directory):
            raise FileExistsError("私名不再指向本次创建的目录")
        if _unchanged_empty_run(current, birth):
            if birth.work is not None:
                os.rmdir("work", dir_fd=current)
                removed += 1
            if not os.path.samestat(os.stat(private, dir_fd=parent, follow_symlinks=False), birth.directory):
                raise FileExistsError("原目录在撤销过程中被替换")
            os.rmdir(private, dir_fd=parent)
            return WorkspaceCleanup("removed", directories=removed + 1)
    except (OSError, ValueError) as exc:  # keep: 只恢复名字，任何后来写入的内容必须原样保留。
        reason = str(exc)
    try:
        if not os.path.samestat(os.stat(private, dir_fd=parent, follow_symlinks=False), birth.directory):
            raise FileExistsError("私名不再指向本次创建的目录，停止恢复")
        publish_exclusive(private, birth.root.name, directory=parent)
        location = birth.root
    except OSError as exc:  # keep: 不得覆盖已占用的原名，保留完整目录并告知准确位置。
        reason = f"{reason}，原名未恢复 {exc}"
    if not removed and location == birth.root:
        return WorkspaceCleanup("kept")
    code = "RUN_WORKSPACE_PARTIAL_CLEANUP" if removed else "RUN_WORKSPACE_RELOCATED"
    logging.getLogger(__name__).warning(
        "%s task=%s run=%s files=0 directories=%d failed_kind=directory path=%s: %s",
        code, birth.task_id, birth.run_id, removed, location, reason,
    )
    return WorkspaceCleanup("partial" if removed else "relocated", directories=removed, failed_kind="directory")


# LLM: 这是 standalone 主运行工作区的唯一终态写入口；只接受结构化运行结果和精确
# request/run/task 身份，不解析模型正文，也不扫描 output/ 猜“是否完成”。
#   终态 state 与 timeline 走私有写（0600/0700），存量宽权限文件下次写入即收紧；内容逐字节不变。
# 函数用途: 在一次顶层运行真正返回时原子结束 state.json，并给 timeline 留一条可审计终态。
def finish_run_workspace(request: FinishRunWorkspaceRequest) -> RunWorkspacePaths | None:
    status = str(request.status or "").strip().upper()
    verification = str(request.verification_status or "").strip().upper()
    if status not in REGISTERED_STATES or status not in _RUN_WORKSPACE_FINISH_STATUSES:
        raise ValueError(f"run workspace finish status is invalid: {status}")
    if verification not in VERIFICATION_STATES:
        raise ValueError(f"run workspace verification status is invalid: {verification}")
    paths = _run_workspace_paths_for_root(Path(request.root).expanduser().resolve(strict=False))
    identity = _workspace_identity(paths.root)
    terminal = _RunWorkspaceTerminal(
        status=status,
        verification=verification,
        run_id=str(request.run_id or request.request_id or request.task_id or "").strip(),
        finished_at=str(request.finished_at or _now_iso()),
        updated_at=time.time(),
    )
    if not identity or not _finish_identity_matches(identity, request):
        return None
    changed = False
    with locked_json_path(paths.state_json):
        current = _read_json_object(paths.state_json)
        if not current and empty_workspace_state(paths.state_json, missing_ok=True):
            # 目录可以被下一次运行接管，不能沿用取锁前的身份。
            if paths.state_json.exists():
                from . import read_packed_run_file

                if read_packed_run_file(paths.state_json) is not None:
                    return None
                identity = _workspace_identity(paths.root)
            else:
                owner = workspace_pin_owner(paths.state_json) or run_workspace_owner_home(paths.root)
                if owner is None or not request.run_id:
                    return None
                identity = _empty_workspace_identity(paths.state_json, owner, missing_ok=True)
            if not _finish_identity_matches(identity, request):
                return None
            current = _initial_state(identity)
        if not current or not _finish_state_identity_matches(current, request):
            return None
        if (
            str(current.get("status") or "").strip().upper() == terminal.status
            and str(current.get("terminal_run_id") or "").strip() == terminal.run_id
            and str(current.get("finished_at") or "").strip()
        ):
            return paths
        updated = _finished_state_payload(current, request, terminal)
        with workspace_pin_publication(paths.state_json):
            write_private_json_file_atomic_unlocked(paths.state_json, updated)
        changed = True
    if changed:
        append_run_event(paths.timeline_jsonl, _finish_timeline_payload(
            request, terminal.status, terminal.verification, terminal.finished_at,
        ), identity=identity)
    return paths


# LLM: 终态 payload 保留已有 artifact/blocker 等任务事实，只覆盖 host 有权裁决的运行字段。
# 函数用途: 生成要原子写入 state.json 的最终状态；成功运行同时把进度设为 100%。
def _finished_state_payload(
    current: dict[str, object],
    request: FinishRunWorkspaceRequest,
    terminal: _RunWorkspaceTerminal,
) -> dict[str, object]:
    updated = {
        **current,
        "status": terminal.status,
        "verification_status": terminal.verification,
        "current_step": "",
        "runtime_status": str(request.runtime_status or ""),
        "runtime_reason": str(request.runtime_reason or ""),
        "runtime_source": str(request.runtime_source or ""),
        "terminal_run_id": terminal.run_id,
        "finished_at": terminal.finished_at,
        "updated_at": terminal.updated_at,
    }
    if terminal.status == "DONE":
        updated["progress"] = 1.0
    return updated


# 运行归档只创建身份所需目录，正文由各自的私有写入口建立父目录。
def first_run_root(owner: Path, task_id: str, created_at: float) -> Path:
    from ..common.home_paths import owner_run_storage_key

    return owner / "runs" / datetime.fromtimestamp(created_at).date().isoformat() / owner_run_storage_key(task_id)


def _private_first_directory(stack: ExitStack, owner: Path, path: Path):
    if os.name == "nt":
        if resolve_access_path(path) != path or not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError(f"首绑目录类型已变化，请核对原目录 {path}")
        return path
    descriptor = open_directory_beneath(owner, path.relative_to(owner).parts, require_dir_fd=True)
    stack.callback(os.close, descriptor)
    if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o700:
        raise ValueError(f"首绑目录权限已变化，请核对原目录 {path}")
    return descriptor


def recover_first_directory(owner: Path, task_id: str, created_at: float) -> Path:
    """只补空路径首绑。目录已建时必须还是规范的私有空目录，不能接管任何已有内容。"""
    root = first_run_root(owner, task_id, created_at)
    if not os.path.lexists(root):
        create_run_directory(root, owner=owner, task_id=task_id, run_id=task_id)
        return root
    with ExitStack() as stack:
        current = _private_first_directory(stack, owner, root)
        with os.scandir(current) as entries:
            entry = next(entries, None)
            if entry is not None:
                if entry.name != "work" or next(entries, None) is not None or not entry.is_dir(follow_symlinks=False):
                    raise FileExistsError(f"首绑目录已有内容，未覆盖，请核对任务来源 {root}")
                work = root / "work"
                with os.scandir(_private_first_directory(stack, owner, work)) as contents:
                    if next(contents, None) is not None:
                        raise FileExistsError(f"首绑工作目录已有内容，未覆盖，请核对任务来源 {work}")
    _sync_parent_directory(root)
    return root


@contextmanager
def pending_run_directory(root: Path, *, owner: Path, task_id: str, run_id: str):
    """凭据不跨创建作用域，交出目录、异常退出或跨进程后不能再用。"""
    if not task_id or not run_id or root.parent.parent not in (owner / "runs", owner / "tasks"):
        raise ValueError(f"缺少准确运行编号或本人任务根，未创建 {root}")
    if not root.is_absolute() or ".." in root.parts or (os.name == "nt" and resolve_access_path(root) != root):
        raise ValueError(f"新运行路径含别名，未创建目录，请核对宿主目录 {root}")
    # 按当前户根逐段创建并拒绝链接，未建日目录时不必先从卷根逐段解析不存在的叶子。
    ensure_private_dir(root.parent, canonical_root=owner)
    birth = None
    try:
        with ExitStack() as stack:
            work = root / "work"
            if os.name == "nt":
                root.mkdir(mode=0o700)
                birth = _DirectoryBirth(root, owner, task_id, run_id, os.getpid(), root.lstat())
                work.mkdir(mode=0o700)
                birth.work = work.lstat()
            else:
                # 两级目录都从同一个父句柄往下建，不沿后来换入的链接建立子目录。
                parent = open_directory_beneath(owner, root.parent.relative_to(owner).parts, require_dir_fd=True)
                stack.callback(os.close, parent)
                os.mkdir(root.name, mode=0o700, dir_fd=parent)
                directory = _openat_directory(parent, root.name)
                stack.callback(os.close, directory)
                birth = _DirectoryBirth(root, owner, task_id, run_id, os.getpid(), os.fstat(directory))
                os.mkdir("work", mode=0o700, dir_fd=directory)
                birth.work = os.stat("work", dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISDIR(birth.work.st_mode):
                raise ValueError(f"刚建的工作目录已被替换 {work}")
        yield birth
    finally:
        if birth is not None and birth.pending:
            remove_unmodified_run_workspace(root, owner_home=owner, task_id=task_id, run_id=run_id, birth=birth)


def create_run_directory(root: Path, *, owner: Path, task_id: str, run_id: str) -> os.stat_result:
    with pending_run_directory(root, owner=owner, task_id=task_id, run_id=run_id) as birth:
        return birth.publish()


def activate_run_workspace(
    root: str | Path,
    request: EnsureRunWorkspaceRequest,
    *, new_link: os.stat_result | None = None,
) -> RunWorkspacePaths:
    """Project the current execution onto an existing or newly resolved task directory.

    Conversation task links remain the per-execution lifecycle authority.  The
    files directly under ``work/`` describe whichever execution currently owns
    that reusable project directory, while ``timeline.jsonl`` preserves prior
    activations.
    """

    # 经包门面延迟取打包入口（run_dir_pack 用到 owner_state 与月段，不能成为本模块的静态依赖）。
    from . import RUN_PACK_ORIGIN, RUN_PACK_ORIGIN_KEY, restore_packed_run, run_pack_origin_due

    root = Path(root).expanduser()
    if new_link is not None:
        if (not stat.S_ISDIR(new_link.st_mode) or not os.path.samestat(new_link, root.lstat())
                or resolve_access_path(root) != root):
            raise ValueError(f"刚登记的目录已经变化，请核对运行目录 {root}")
    else:
        # 不把经过别名的旧根解析成另一个户的路径；目录恢复和后续读写都使用原来的名称。
        root = Path(os.path.abspath(root))
        restore_packed_run(root)
    paths = _run_workspace_paths_for_root(root)
    if not new_link:
        _activation_identity(paths.workspace_json)
    # 首次独立运行可能连个人目录也没有。由卷根逐段建立，不把既有别名当作创建锚点。
    ensure_private_dir(paths.work_dir, canonical_root=Path(root.anchor))
    # work/ 下的运行投影走私有写（0600/0700），存量宽权限文件下次写入即收紧；内容逐字节不变。
    # 同一任务的交付合同首写冻结；重试不得因配置或日期变化改交付落点。
    with terminal_json_path(paths.workspace_json, retire_empty_lock=True) as retire:
        current = _activation_identity(paths.workspace_json)
        if new_link and current:
            raise FileExistsError(f"运行身份已被占用，未覆盖，请按原链接恢复 {paths.workspace_json}")
        existing = bool(current)
        same_activation = _same_run_activation(current, request)
        payload = _workspace_identity_payload(request, paths)
        # 本版新建的规范运行根带归属标记（只有带标记的才整目录打包）；已有的只沿用原有的，旧版建的永远不带。
        if run_pack_origin_due(paths.root, request.home, existing=existing, current=current):
            payload[RUN_PACK_ORIGIN_KEY] = RUN_PACK_ORIGIN
            # 这一轮任务链接所在的会话库，建运行时记一次（同一任务再激活沿用首写，链接仍在当初绑定它的库）；
            # 旧版建的运行没有它，运行目录页把它留着并计数。
            kept = current.get(RUN_TASK_LINK_STORE_KEY) if current.get("task_id") == request.task_id else None
            if kept is not None and not isinstance(kept, str):
                raise ValueError("invalid frozen task link store")
            link_store = request.task_link_store if kept is None else kept
            if link_store:
                payload[RUN_TASK_LINK_STORE_KEY] = link_store
        frozen = current.get("delivery_contract") if (
            current.get("task_id") == request.task_id and current.get("owner_id") == request.owner_id
        ) else None
        if frozen is not None:
            if not isinstance(frozen, dict):
                raise ValueError("invalid frozen delivery contract")
            payload["delivery_contract"] = frozen
        elif request.delivery_contract is not None:
            payload["delivery_contract"] = request.delivery_contract
        # 仅同一已激活执行、冻结合同及私有身份文件完全一致时，
        # updated_at 仍表示上次投影变更；不把每次工具调用变成一次新激活。
        repeated = _same_workspace_projection(paths, request, current, payload) if same_activation else None
        if repeated is None:
            # 同一任务原先冻结的交付位置和会话库不能从重启后的配置推断。
            write_private_json_file_atomic_unlocked(paths.workspace_json, payload)
        if new_link:
            retire()
    paths = replace(paths, delivery_contract=payload.get("delivery_contract"))
    # 首次绑定已有会话任务记录；独立任务和既有目录沿用原任务卡。
    if not new_link:
        _write_task_yaml(paths.task_yaml, request)
    # 旧清单里的条目仍归续作，首次登记前无需建立空清单。
    if paths.artifact_manifest_json.exists():
        _activate_artifact_manifest(paths.artifact_manifest_json, request)
    _activate_task_state(paths.state_json, request, repeated=repeated, new_link=new_link is not None)
    # 初次运行的身份已经有保存时间。换代时才需要把两次身份并列记下。
    if existing and not same_activation:
        append_run_event(paths.timeline_jsonl, _timeline_payload(request), identity=current)
    return paths


def run_workspace_paths(request: EnsureRunWorkspaceRequest) -> RunWorkspacePaths:
    return _run_workspace_paths_for_root(_resolve_run_workspace_root(request))


def _run_workspace_paths_for_root(root: Path) -> RunWorkspacePaths:
    work = root / "work"
    return RunWorkspacePaths(
        root=root,
        work_dir=work,
        output_dir=root / "output",
        runtime_dir=work / "runtime",
        agents_dir=work / "agents",
        logs_dir=work / "logs",
        collab_dir=work / "collab",
        collab_blackboard_md=work / "collab" / "blackboard.md",
        collab_messages_jsonl=work / "collab" / "messages.jsonl",
        collab_findings_jsonl=work / "collab" / "findings.jsonl",
        collab_evidence_packets_dir=work / "collab" / "evidence_packets",
        artifacts_dir=work / "refs" / "artifacts",
        artifact_manifest_json=work / "refs" / "artifacts" / "manifest.json",
        summaries_dir=work / "summaries",
        task_yaml=work / "task.yaml",
        workspace_json=work / "run_workspace.json",
        state_json=work / "state.json",
        timeline_jsonl=work / "timeline.jsonl",
    )


# LLM: task.yaml 走私有写（0600/0700）；YAML 序列化与旧实现逐字节一致；同一执行重复激活时字节相同则不重写不刷盘。
# 函数用途: 把运行工作区请求写成 task.yaml。
def _write_task_yaml(path: Path, request: EnsureRunWorkspaceRequest) -> None:
    # task_id 是机器身份，task_title 才是人类标题；两者不能再互相兜底。
    # 身份文件含 owner/来源等运行数据，走私有原子写（0600/0700）；文本逐字节不变。
    text = _task_card_text(dict(_identity_values(request), task_title=_workspace_task_name(request),
                                owner_id=request.owner_id, owner_home=request.owner_home, source=request.source))
    with locked_json_path(path):
        if not private_text_file_matches(path, text):
            write_private_text_file_atomic_unlocked(path, text, durable=False)


def _task_card_text(identity: dict) -> str:
    fields = ("task_id", "task_title", "request_id", "run_id", "owner_id", "owner_home", "source")
    key = str(identity.get("task_id") or identity.get("run_id") or identity.get("request_id") or "").strip()
    return "".join(f'{field}: "{_yaml_escape(key if field == "task_id" else identity[field])}"\n'
                   for field in fields)


def _missing_task_card(owner, card):
    from ..common import nofollow_fs as fs

    if os.name == "nt":
        return fs.inspect_file_snapshot_beneath(owner, card) is None
    try:
        return not fs.stat_regular_file_beneath(owner, card).st_size  # 上一次导回写到一半断了电，会留下空卡
    except FileNotFoundError:  # absent: 只有工作区身份原件齐备才会补卡。
        return True


def task_card_output(scope, work, ws):
    from ..common.home_paths import owner_run_storage_key
    from . import RUN_PACK_ORIGIN, RUN_PACK_ORIGIN_KEY

    if (ws.get(RUN_PACK_ORIGIN_KEY) == RUN_PACK_ORIGIN and ws.get(RUN_TASK_LINK_STORE_KEY)
            and ws.get("schema_version") == "run_workspace.v1" and ws.get("owner_home") == str(scope.owner_root)
            and ws.get("owner_id") == scope.owner_id and ws.get("task_root") == str(work.parent)
            and ws.get("work_dir") == str(work) and ws.get("output_dir") == str(work.parent / "output")
            and isinstance(ws.get("task_id"), str) and ws["task_id"]
            and ws["task_id"] == ws.get("run_id") == ws.get("request_id")
            and owner_run_storage_key(ws["task_id"]) == work.parent.name):
        return _task_card_text(ws).encode()


def export_task_cards(owner: Path, check: Callable[[], None] | None, *, disk_for=None) -> int:
    """预检和停服写入共用首绑原件及编码，已存在的卡片不改写。"""
    from ..common import nofollow_fs as fs
    from .home_indexes import task_ref_lookup_scope
    from .run_workspace_locks import _valid_since

    written = 0
    together = sys.platform == "linux"  # 全部写好再一起等落盘，和 kept_files.write_back 一样；别处的 sync 不等写完，逐张等
    scope = task_ref_lookup_scope(owner)
    for day in fs.list_names_beneath(owner, ("runs",)):
        if _valid_since(day) is None:
            continue
        confirmed = False
        for key in fs.list_names_beneath(owner, ("runs", day)):
            if not re.fullmatch(r"[0-9a-f]{24}", key):
                continue
            parts = ("runs", day, key, "work")
            card = (*parts, "task.yaml")
            if not _missing_task_card(owner, card):
                continue
            work = owner.joinpath(*parts)
            data = task_card_output(scope, work, _activation_identity(work / "run_workspace.json"))
            if not data:
                continue
            if disk_for is not None:
                disk_for(work).add_file(len(data))
                continue
            if not confirmed:  # 一次核对要读配置和整张进程表。同一天的卡动手前核一次，逐张核时 4.5 万张要六分钟（12-31 实测）
                check()
                confirmed = True
            fs.write_chunks_atomic_beneath(owner, card, (data,), durable=not together)
            written += 1
    if written and together:
        os.sync()
    return written


def _workspace_identity_payload(request: EnsureRunWorkspaceRequest, paths: RunWorkspacePaths) -> dict[str, object]:
    return {
        "schema_version": "run_workspace.v1",
        **({"delivery_contract": request.delivery_contract} if request.delivery_contract is not None else {}),
        "request_id": request.request_id,
        "run_id": request.run_id,
        "task_id": request.task_id,
        "task_root": str(paths.root),
        "output_dir": str(paths.output_dir),
        "work_dir": str(paths.work_dir),
        "task_title": _workspace_task_name(request),
        "prompt_fingerprint": prompt_fingerprint(request.user_prompt),
        "owner_id": request.owner_id,
        "owner_home": request.owner_home,
        "task_name": request.task_name,
        "source": request.source,
        "updated_at": _now_iso(),
    }


# LLM: work/state.json shares one numeric Unix-seconds timestamp contract with task-workspace
# projection writers. Human-readable activation/finish times remain in their dedicated ISO fields.
# 函数用途: 创建主任务运行状态；updated_at 固定为浮点时间，避免子代理写入时来回变类型。
def _task_state_payload(request: EnsureRunWorkspaceRequest) -> dict[str, object]:
    return _initial_state(_identity_values(request))


def _initial_state(identity: dict) -> dict[str, object]:
    run_id = str(identity.get("run_id") or identity.get("request_id") or identity.get("task_id") or "").strip()
    return {
        "version": 1,
        "task_id": identity.get("task_id") or run_id,
        "primary_run_id": run_id,
        "status": "RUNNING",
        "verification_status": "",
        "progress": 0.0,
        "current_step": "",
        "latest_summary": "",
        "blockers": [],
        "artifact_refs": [],
        "evidence_refs": [],
        "child_run_ids": [],
        "updated_at": time.time(),
    }


def read_workspace_state_bytes(owner: Path, path: Path) -> bytes:
    """在原户根下读取完整状态。代次核对覆盖替换和原位写入，不把清理器的字节预算带进执行。"""
    parts = path.relative_to(owner).parts
    if not parts or ".." in path.parts:
        raise ValueError(f"任务状态路径未限定在原所有者目录内 {path}")
    if os.name == "nt":
        before = path.lstat()
        raw = read_bytes_beneath(owner, parts)
    else:
        # 内核能在打开时拒绝整条路径上的链接时，直接查验返回的普通文件。其它平台按原目录句柄逐层打开。
        no_links = os.__dict__.get("O_NOFOLLOW_ANY", 0)
        if no_links and path.is_absolute():
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | no_links)
        else:
            descriptor = open_readonly_file_beneath(owner, parts)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError(f"任务状态必须是单链接普通文件 {path}")
            with open(descriptor, "rb", closefd=False) as source:
                raw = source.read(before.st_size)
        finally:
            os.close(descriptor)
    if (raw is None or len(raw) != before.st_size or before.st_nlink != 1
            or cache_stat_signature(before) != cache_stat_signature(path.lstat())):
        raise ValueError(f"任务状态在读取时变化，保留原件，请重新核对 {path}")
    return raw


def empty_workspace_state(path: Path, *, missing_ok: bool = False) -> bool:
    if path.name != "state.json" or path.parent.name != "work":
        return False
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 激活先放回打包件，恢复入口另核原件和同次结束证明
        return missing_ok
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 0


def _empty_workspace_identity(path: Path, owner: Path, *, missing_ok: bool = False) -> dict:
    from . import read_packed_run_file
    from .kept_file_families import extract_user_owner_root
    from .run_workspace_locks import _STATE_MAX_BYTES

    root = path.parent.parent
    if (owner not in root.parents or not empty_workspace_state(path, missing_ok=missing_ok)
            or read_packed_run_file(path) is not None):
        return {}
    source = read_bytes_snapshot_beneath(owner, path.with_name("run_workspace.json").relative_to(owner).parts,
                                         max_bytes=_STATE_MAX_BYTES)
    if source is None:
        return {}
    identity = json.loads(source.content)
    if (not isinstance(identity, dict) or identity.get("schema_version") != "run_workspace.v1"
            or identity.get("task_root") != str(root) or identity.get("owner_home") != str(owner)
            or not all(isinstance(identity.get(key, ""), str) for key in ("task_id", "run_id", "request_id"))
            or not any(identity.get(key, "").strip() for key in ("task_id", "run_id", "request_id"))):
        return {}
    missing = not path.exists()
    if missing and (not identity.get("run_id", "").strip() or not identity.get("task_id", "").strip()):
        return {}
    scope = extract_user_owner_root(root.parts)
    if scope and (missing or identity.get("owner_id")):
        boundary = next(parent for parent in scope[0].parents if parent.name == "owners")
        if scope[0] != owner or identity.get("owner_id") != owner.relative_to(boundary).as_posix():
            return {}
    return identity


def unwritten_workspace_state(path: Path, *, owner: Path | None = None, missing_ok: bool = False) -> dict:
    """只从当前目录的冻结身份重建初态。没有终态证据时继续保护本次运行。"""
    owner = owner or workspace_pin_owner(path)
    identity = _empty_workspace_identity(path, owner, missing_ok=missing_ok) if owner is not None else {}
    return _initial_state(identity) if identity else {}


def _last_finish(path, owner, identity):
    from .run_workspace_locks import _STATE_MAX_BYTES

    timeline = read_tail_snapshot_beneath(
        owner, path.with_name("timeline.jsonl").relative_to(owner).parts, max_bytes=_STATE_MAX_BYTES,
    )
    if timeline is None:
        return None
    lines = timeline.content.splitlines()
    if timeline.stat.st_size > len(timeline.content):
        lines = lines[1:]
    for line in reversed(lines):
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError(f"运行时间线记录应为对象 {path.with_name('timeline.jsonl')}")
        if event.get("event_type") == "run_workspace_saved":
            break
        if event.get("event_type") != "run_workspace_finished":
            continue
        if (all(event.get(key) == identity.get(key) for key in ("run_id", "request_id", "task_id"))
                and isinstance(event.get("status"), str) and event["status"] in _RUN_WORKSPACE_FINISH_STATUSES
                and isinstance(event.get("created_at"), str) and event["created_at"]
                and isinstance(event.get("verification_status"), str)
                and event["verification_status"] in VERIFICATION_STATES):
            return event
        break
    return None


def _run_finish(owner, identity):
    """普通会话可能没有结束事件，只认同户同任务的这次运行和当前尝试同时收口。"""
    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from ..runtime_db.repository import RuntimeRepository

    db = owner / "runtime.db"
    if not all(identity.get(k) for k in ("run_id", "owner_id", "task_id")) or db.is_symlink() or not db.is_file():
        return None
    row = RuntimeRepository(db, read_only=True, existing_only=True).task_link_run(identity["run_id"])
    if (row is None or row["owner_id"] != identity["owner_id"] or row["conversation_task_id"] != identity["task_id"]
            or row["status"] not in AGENT_RUN_TERMINAL_STATUSES or row["attempt_status"] != row["status"]
            or not isinstance(row["ended_at"], (float, int)) or not row["ended_at"]):
        return None
    return {"status": row["status"].upper(), "verification_status": "UNVERIFIED",
            "created_at": datetime.fromtimestamp(row["ended_at"], timezone.utc).isoformat()}


def repair_empty_workspace_state(path: Path, owner: Path, *, task_id: str = "", status: str = "",
                                 empty_run_id: str = "") -> bool:
    """沿原状态写门恢复投影，只有同次运行的结束证明能补终态。"""
    if not path.with_name("run_workspace.json").is_file():
        return False
    if not path.exists():
        # 缺名且无结束证明时连锁文件也不创建。进入原写门后仍重新核实。
        identity = _empty_workspace_identity(path, owner, missing_ok=True)
        if not identity or not (_last_finish(path, owner, identity) or _run_finish(owner, identity)):
            return False
    with locked_json_path(path, blocking=False):
        identity = _empty_workspace_identity(path, owner, missing_ok=True)
        if not identity or (task_id and identity.get("task_id") != task_id):
            return False
        state = _initial_state(identity)
        if empty_run_id and state["primary_run_id"] != empty_run_id:
            return False
        event = _last_finish(path, owner, identity) or _run_finish(owner, identity)
        if event is None and (status or not path.exists()):
            return False
        if event is not None:
            if status and event["status"] != status:
                return False
            request = FinishRunWorkspaceRequest(
                root=path.parent.parent, task_id=identity.get("task_id"), request_id=identity.get("request_id"),
                run_id=identity.get("run_id"), runtime_status=event.get("runtime_status", ""),
                runtime_reason=event.get("runtime_reason", ""), runtime_source=event.get("runtime_source", ""),
            )
            terminal = _RunWorkspaceTerminal(event["status"], event["verification_status"],
                                             state["primary_run_id"], event["created_at"], time.time())
            state = _finished_state_payload(state, request, terminal)
            if status:
                state["current_step"] = status
        with workspace_pin_publication(path):
            write_private_json_file_atomic_unlocked(path, state, durable=False)
        logging.getLogger(__name__).warning("RUN_WORKSPACE_STATE_REBUILT path=%s run=%s status=%s",
                                             path, state["primary_run_id"], state["status"])
        return True


def _artifact_manifest_payload(request: EnsureRunWorkspaceRequest) -> dict[str, object]:
    return {
        "version": 1,
        "request_id": request.request_id,
        "run_id": request.run_id,
        "task_id": request.task_id,
        "owner_id": request.owner_id,
        "owner_home": request.owner_home,
        "artifacts": [],
        "updated_at": _now_iso(),
    }


def append_run_event(path: Path, event: dict, *, identity: dict | None = None, duplicate=None) -> None:
    """父任务、子代理和沙箱共用原时间线锁，首写同一批保存父运行的出生记录和本次事件。"""
    with locked_json_path(path):
        try:
            first = path.lstat().st_size == 0
        except FileNotFoundError:  # absent: 尚无事件时由首个写者补首行。
            first = True
        if not first and duplicate is not None and duplicate(path, event):
            return
        events = []
        if first:
            parent = identity if identity is not None else _activation_identity(path.with_name("run_workspace.json"))
            if parent.get("schema_version") == "run_workspace.v1" and parent.get("updated_at"):
                saved = {name: parent.get(name, "") for name in (
                    "request_id", "run_id", "task_id", "owner_id", "owner_home", "source",
                )}
                events.append(dict(saved, event_type="run_workspace_saved", created_at=parent["updated_at"]))
        events.append(event)
        append_private_jsonl_records_unlocked(path, events, sort_keys=True)


def _timeline_payload(request: EnsureRunWorkspaceRequest) -> dict[str, object]:
    return {
        "event_type": "run_workspace_saved",
        "request_id": request.request_id,
        "run_id": request.run_id,
        "task_id": request.task_id,
        "owner_id": request.owner_id,
        "owner_home": request.owner_home,
        "source": request.source,
        "created_at": _now_iso(),
    }


# LLM: timeline 终态记录必须与 state.json 使用同一请求事实，不得二次推导或改写状态。
# 函数用途: 把已核验的工作区终态整理成一条追加式审计事件。
def _finish_timeline_payload(
    request: FinishRunWorkspaceRequest,
    status: str,
    verification_status: str,
    finished_at: str,
) -> dict[str, object]:
    return {
        "event_type": "run_workspace_finished",
        "request_id": request.request_id,
        "run_id": request.run_id,
        "task_id": request.task_id,
        "status": status,
        "verification_status": verification_status,
        "runtime_status": request.runtime_status,
        "runtime_reason": request.runtime_reason,
        "runtime_source": request.runtime_source,
        "created_at": finished_at,
    }


def _date_key(value: str | None) -> str:
    if not value:
        return date.today().isoformat()
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return value[:10]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _workspace_task_name(request: EnsureRunWorkspaceRequest) -> str:
    # LLM: task_id/request_id/run_id 只参与身份与撞名后缀，绝不能成为目录标题候选。
    # 人类: 先用明确任务名，没有就从用户原话提取；两者都空才退到 task。
    task_name = str(request.task_name or "").strip()
    if task_name and not looks_like_machine_id(task_name):
        return concise_task_title(task_name)
    return concise_task_title(str(request.user_prompt or "task"))


def _resolve_run_workspace_root(request: EnsureRunWorkspaceRequest) -> Path:
    base = task_workspace_path(
        request.home,
        request.template,
        date=_date_key(request.created_at),
        task_name=_workspace_task_name(request),
    )
    if _workspace_matches_request(base, request):
        return base
    suffix = safe_workspace_suffix(request)
    if not suffix:
        return _next_available_workspace(base)
    candidate = base.with_name(f"{base.name}-{suffix}")
    if _workspace_matches_request(candidate, request):
        return candidate
    return _next_available_workspace(candidate)


# LLM: 任务目录复用判定(R8 接力实锤修复:此前只按 request_id/run_id/task_id
#   三个机器 ID 匹配,新 run 三 ID 全新永不命中,同 prompt 接力被迫开
#   "-run-<ns>" 新目录——接力变重做,原 progress/产物/expected_outputs 声明全部
#   失效,违背配置注释"同一 prompt 会复用同一个任务目录"的承诺)。补
#   prompt_fingerprint 匹配:逐字相同的 prompt 即同一任务(resume 语义),复用
#   同目录接续;fingerprint 已随 _workspace_identity_payload 落盘多轮,旧目录
#   天然可比。机器 ID 匹配保留在前(同 run 重入最强证据)。
# 函数用途: 判断"这个已存在的任务目录就是本次请求要的那个吗"。
def _workspace_matches_request(root: Path, request: EnsureRunWorkspaceRequest) -> bool:
    if not root.exists():
        return True
    state = _activation_identity(root / "work" / "run_workspace.json")
    if not state:
        return False
    request_values = _identity_values(request)
    state_values = {
        "request_id": str(state.get("request_id") or "").strip(),
        "run_id": str(state.get("run_id") or "").strip(),
        "task_id": str(state.get("task_id") or "").strip(),
    }
    for key, value in request_values.items():
        if value and state_values.get(key) == value:
            return True
    request_fingerprint = prompt_fingerprint(request.user_prompt)
    state_fingerprint = str(state.get("prompt_fingerprint") or "").strip()
    return bool(request_fingerprint and state_fingerprint and request_fingerprint == state_fingerprint)


def _activation_identity(path: Path) -> dict[str, object]:
    """只有确实缺席才允许按新配置创建。选目录和落笔前都要核实原约定。"""
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 只有初次落盘前没有身份文件时才允许采用本轮约定
        return {}
    message = f"RUN_WORKSPACE_IDENTITY_INVALID 文件 {path} 未替换，请核对或恢复原工作区身份后再续作"
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{message}，期望普通文件")
    try:
        payload = json.loads(read_private_text(path))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"{message}，{exc}") from exc
    if not isinstance(payload, dict) or not payload:
        raise ValueError(f"{message}，期望非空 JSON 对象")
    return payload


def _workspace_identity(root: Path) -> dict[str, object]:
    return _read_json_object(root / "work" / "run_workspace.json")


# LLM: 只读任务根下 run_workspace.json（schema run_workspace.v1）的 owner_home，并要求任务根确实位于该 owner_home
#   之内；元数据缺失、版本不符、字段为空或指向别处都返回 None，调用方不得据此扩大查找范围。不写文件。
# 函数用途: 从任务工作区的身份元数据里找出它所属 owner 的家目录，供后台续跑查 owner 级工具索引。
def run_workspace_owner_home(task_root: str | Path) -> Path | None:
    root = Path(os.path.abspath(Path(task_root).expanduser()))
    identity = _workspace_identity(root)
    owner_home = str(identity.get("owner_home") or "").strip()
    if identity.get("schema_version") != "run_workspace.v1" or not owner_home:
        return None
    owner = Path(owner_home).expanduser().resolve(strict=False)
    return owner if owner in root.parents else None


def _read_json_object(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(read_private_text(path))
    # absent: 不完整的投影不提供任何状态或身份，保留原件供排查
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _identity_values(
    request: EnsureRunWorkspaceRequest | FinishRunWorkspaceRequest | MainContextBundleArtifactUpdateRequest,
) -> dict[str, str]:
    return {
        "request_id": str(request.request_id or "").strip(),
        "run_id": str(request.run_id or "").strip(),
        "task_id": str(request.task_id or "").strip(),
    }


# LLM: workspace identity 必须逐项等于所有非空入参；不允许任意一个命中就放行。
# 函数用途: 防止一次运行把另一个任务目录错误写成终态。
def _finish_identity_matches(
    identity: dict[str, object],
    request: FinishRunWorkspaceRequest,
) -> bool:
    incoming = {key: value for key, value in _identity_values(request).items() if value}
    return bool(incoming) and all(
        str(identity.get(key) or "").strip() == value for key, value in incoming.items()
    )


# LLM: 锁内 state 还要再核对 canonical task/run，避免 identity 检查后被并发激活替换。
# 函数用途: 在真正写 state.json 前做最后一次当前执行身份确认。
def _finish_state_identity_matches(
    state: dict[str, object],
    request: FinishRunWorkspaceRequest,
) -> bool:
    expected_task_id = str(request.task_id or request.run_id or request.request_id or "").strip()
    expected_run_id = str(request.run_id or request.request_id or request.task_id or "").strip()
    state_task_id = str(state.get("task_id") or "").strip()
    state_run_id = str(state.get("primary_run_id") or "").strip()
    return bool(
        expected_task_id
        and expected_run_id
        and (not state_task_id or state_task_id == expected_task_id)
        and (not state_run_id or state_run_id == expected_run_id)
    )


def _same_run_activation(
    state: dict[str, object],
    request: EnsureRunWorkspaceRequest,
) -> bool:
    incoming = _identity_values(request)
    present = {key: value for key, value in incoming.items() if value}
    return bool(present) and all(str(state.get(key) or "").strip() == value for key, value in present.items())


def safe_workspace_suffix(request: EnsureRunWorkspaceRequest) -> str:
    source = str(request.run_id or request.request_id or request.task_id or "").strip()
    if not source:
        return ""
    return collapse_dashes("".join(workspace_slug_char(char) for char in source.lower())).strip("-_")[:24].strip("-_")


def _next_available_workspace(root: Path) -> Path:
    if not root.exists():
        return root
    for index in range(2, 1000):
        candidate = root.with_name(f"{root.name}-{index}")
        if not candidate.exists():
            return candidate
    return root.with_name(f"{root.name}-{datetime.now(timezone.utc).strftime('%H%M%S%f')}")


def _yaml_escape(value: object) -> str:
    return str(value or "").replace('"', '\\"')


# LLM: 只在原叶锁内比较；严格 FD 快照核父链、普通单链接、文件身份和代次，宽权限或平台不支持时仍走原私有耐久写。
# 函数用途: 核对磁盘是否已是这份投影的规范字节（仅复用原更新时间）。
def _matching_projection(owner: Path, path: Path, payload: dict, stamp: object) -> BinaryFileSnapshot | None:
    expected = (json.dumps({**payload, "updated_at": stamp}, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    try:
        snapshot = read_bytes_snapshot_beneath(
            owner, path.relative_to(owner).parts, max_bytes=len(expected), require_dir_fd=True,
        )
    except (ValueError, OSError):
        return None
    if snapshot is None or stat.S_IMODE(snapshot.stat.st_mode) != 0o600 or snapshot.content != expected:
        return None
    return snapshot


# LLM: 身份不全、换请求、换运行、换属主或非受管工作区均不复用；旧时间戳须是原写入口生成的有效 UTC 时间。
# 函数用途: 仅为已存在且完全相同的运行身份投影生成本次激活内的短期见证。
def _same_workspace_projection(paths, request, current, payload) -> BinaryFileSnapshot | None:
    if not all((request.run_id, request.request_id, request.task_id, request.owner_id, request.owner_home)):
        return None
    owner = Path(request.owner_home)
    if owner != Path(request.home) or workspace_pin_owner(paths.state_json) != owner:
        return None
    stamp = current.get("updated_at")
    if not isinstance(stamp, str):
        return None
    try:
        prior = datetime.fromisoformat(stamp)
        if prior.tzinfo != timezone.utc or prior.isoformat() != stamp or prior > datetime.fromisoformat(payload["updated_at"]):
            return None
    except ValueError:
        return None
    return _matching_projection(owner, paths.workspace_json, payload, stamp)


# LLM: 不把工作区见证当作执行授权。持状态锁读回完整目标状态，复核同一父链、同一身份文件和正文；变化时保留原 pin 提交。
# 函数用途: 确认该运行仍在同一目录，且本次刷新只会重复发布已经落盘的运行中状态。
def _same_active_projection(path, owner, state, stamp, repeated: BinaryFileSnapshot) -> bool:
    if type(stamp) is not float or not 0 < stamp <= state["updated_at"]:
        return False
    same = _matching_projection(owner, path, state, stamp)
    if same is None or same.parents != repeated.parents:
        return False
    try:
        current = read_bytes_snapshot_beneath(
            owner, path.with_name("run_workspace.json").relative_to(owner).parts,
            max_bytes=len(repeated.content), require_dir_fd=True,
        )
    except (ValueError, OSError):
        return False
    return (current is not None and current.parents == repeated.parents and current.content == repeated.content
            and current.changed_ns == repeated.changed_ns and stat.S_IMODE(current.stat.st_mode) == 0o600
            and (current.stat.st_dev, current.stat.st_ino) == (repeated.stat.st_dev, repeated.stat.st_ino))


# LLM: 任务状态 JSON 走私有写（0600/0700）；结构不变。
# 函数用途: 写入运行工作区的任务状态文件。
def _activate_task_state(
    path: Path, request: EnsureRunWorkspaceRequest, *, repeated: BinaryFileSnapshot | None = None,
    new_link: bool = False,
) -> None:
    incoming = _task_state_payload(request)
    if new_link:
        incoming["current_step"] = "RUNNING"
    publish = request.on_initial_state if new_link else None
    with (terminal_json_path(path, retire_empty_lock=True) if publish else locked_json_path(path)) as retire:
        if empty_workspace_state(path, missing_ok=True):
            with workspace_pin_publication(path):
                # 冻结身份已经落盘，初态可重建，不让每句话再等一次同步。
                write_private_json_file_atomic_unlocked(path, incoming, durable=False)
            if publish:
                publish(path, retire)
            return
        current = _read_json_object(path)
        if not current:
            # An unreadable projection is evidence worth preserving for doctor/query
            # commands; do not silently erase it while activating a new run.
            return
        current_task_id = str(current.get("task_id") or "").strip()
        incoming_task_id = str(incoming.get("task_id") or "").strip()
        if current_task_id == incoming_task_id:
            # EXEC-35c(真机 2026-08-16): 同 task 新一轮执行接管(自动续跑/run
            # --resume)时, 旧终态字段(finished_at/progress/runtime_reason/
            # finished_status)必须重置——否则 materialize_promoted_task_workspace
            # 把 finished 投影当终态拒绝复用, 工具全被 BINDING_FAILED 拦。
            # 只重置本轮执行投影字段, 不碰 artifact/evidence 历史。
            previous_stamp = current.get("updated_at")
            for key in ("finished_at", "finished_status", "runtime_reason"):
                current.pop(key, None)
            current.update(
                {
                    "task_id": incoming["task_id"],
                    "primary_run_id": incoming["primary_run_id"],
                    "status": incoming["status"],
                    "progress": incoming.get("progress", 0.0),
                    "verification_status": incoming.get("verification_status", ""),
                    "updated_at": incoming["updated_at"],
                }
            )
            if repeated is not None and _same_active_projection(
                path, Path(request.owner_home), current, previous_stamp, repeated,
            ):
                return
            with workspace_pin_publication(path):
                write_private_json_file_atomic_unlocked(path, current)
            return
        with workspace_pin_publication(path):
            write_private_json_file_atomic_unlocked(path, incoming)


# LLM: 产物清单 JSON 走私有写（0600/0700）；结构不变。
# 函数用途: 写入运行工作区的产物清单文件。
def _activate_artifact_manifest(path: Path, request: EnsureRunWorkspaceRequest) -> None:
    """Move workspace-level artifact metadata to the current execution identity."""

    incoming = _artifact_manifest_payload(request)
    # 断电后只剩空文件时没有要保住的产物记录，和没建过一样重写。
    if not path.stat().st_size:
        write_private_json_file_atomic(path, incoming, durable=False)
        return
    current = _read_json_object(path)
    if not current:
        return
    if _same_run_activation(current, request):
        return
    incoming["artifacts"] = list(current.get("artifacts") or [])
    write_private_json_file_atomic(path, incoming)


__all__ = [
    "EnsureRunWorkspaceRequest",
    "FinishRunWorkspaceRequest",
    "RunWorkspacePaths",
    "activate_run_workspace",
    "ensure_run_workspace",
    "finish_run_workspace",
    "remove_unmodified_run_workspace",
    "run_workspace_owner_home",
    "run_workspace_paths",
]
