# LLM: 自学习 S1 的唯一 Skill 提案权威。只接受带精确 task/run 来源的子代理 lesson Candidate，按固定模板
#   （不调用模型）渲染草稿，存为 <owner_home>/data/skill_proposals/<proposal_id>.json；正式 SKILL.md 只经 confirm
#   写入：用户CLI或已认证人类控制显式确认，runner仅提案，不得因enable_self_learning自动确认，
#   两者都在同一 owner 目录锁内复核提案版本、来源 hash、目标不存在、frontmatter 解析与 agent_generated guard
#   （从不 force）再原子安装。目录名不得改成 learning_drafts：Curator 每次持 lease 前的 Memory 迁移会递归迁走并
#   删除该名字的目录。不要为本模块注册任何模型可调用的确认工具。
# 模块用途: 生成、列出、查看、确认或拒绝自学习 Skill 提案；任何确认失败都不写目标 Skill 并保持提案待确认。
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from ..common.cancellation import raise_if_cancelled
from ..common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import file_identity_snapshot
from ..contracts.gates.skill_guard import SkillScanResult, install_decision, scan_skill
from ..contracts.skill_proposal_status import PROPOSAL_COMMITTED as PROPOSAL_COMMITTED
from ..contracts.skill_proposal_status import PROPOSAL_PENDING as PROPOSAL_PENDING
from ..contracts.skill_proposal_status import PROPOSAL_REJECTED as PROPOSAL_REJECTED
from ..contracts.skill_proposal_status import PROPOSAL_STATUSES as PROPOSAL_STATUSES
from ..memory_store.candidate_models import _MAX_CONTENT_CHARS, MemoryCandidate
from ..memory_store.candidates import CandidateService, CandidateStoreCorruptError
from ..user_space.owner_quota import (
    OwnerQuotaChange,
    OwnerQuotaExceeded,
    OwnerQuotaUnavailable,
    owner_quota_enforcer_from_policy,
)
from . import skill_proposal_cache, skill_proposal_index
from .skill_snapshot import skill_content_sha256
from .skills import parse_skill_file

_PROPOSAL_WRITE = threading.local()
_LOGGER = logging.getLogger(__name__)

SKILL_PROPOSAL_SCHEMA_VERSION = "my-agent.skill-proposal.v1"
SKILL_PROPOSAL_TRIGGER = "subagent_lesson_candidate"


# 结构化结果码：调用方和 CLI 只按这些码判断，不解析 message。
CODE_COMMITTED = "SKILL_PROPOSAL_COMMITTED"
CODE_REJECTED = "SKILL_PROPOSAL_REJECTED"
CODE_INVALID_ID = "SKILL_PROPOSAL_INVALID_ID"
CODE_NOT_FOUND = "SKILL_PROPOSAL_NOT_FOUND"
CODE_CORRUPT = "SKILL_PROPOSAL_CORRUPT"
CODE_NOT_PENDING = "SKILL_PROPOSAL_NOT_PENDING"
CODE_REVISION_MISMATCH = "SKILL_PROPOSAL_REVISION_MISMATCH"
CODE_DRAFT_MISMATCH = "SKILL_PROPOSAL_DRAFT_MISMATCH"
CODE_DRAFT_INVALID = "SKILL_PROPOSAL_DRAFT_INVALID"
CODE_SOURCE_MISSING = "SKILL_PROPOSAL_SOURCE_MISSING"
CODE_SOURCE_UNREADABLE = "SKILL_PROPOSAL_SOURCE_UNREADABLE"
CODE_SOURCE_REDACTED = "SKILL_PROPOSAL_SOURCE_REDACTED"
CODE_SOURCE_CHANGED = "SKILL_PROPOSAL_SOURCE_CHANGED"
CODE_SOURCE_INACTIVE = "SKILL_PROPOSAL_SOURCE_INACTIVE"
CODE_TARGET_EXISTS = "SKILL_PROPOSAL_TARGET_EXISTS"
CODE_GUARD_BLOCKED = "SKILL_PROPOSAL_GUARD_BLOCKED"
CODE_INSTALL_FAILED = "SKILL_PROPOSAL_INSTALL_FAILED"
CODE_RECORD_WRITE_FAILED = "SKILL_PROPOSAL_RECORD_WRITE_FAILED"

# 来源 Candidate 仍能支撑提案的状态：rejected/superseded/expired 是审核或保留期的否定结论，blocked_* 表示
# 证据或冲突未解决；promoted 只说明它已成为正式 lesson，用户仍可选择另装为 Skill。
_ACTIVE_SOURCE_STATUSES = frozenset({"observed", "pending_review", "approved", "promoted"})
_PROPOSAL_ID_RE = re.compile(r"[0-9a-f]{24}")
_SKILL_NAME_RE = re.compile(r"lesson-[0-9a-f]{12}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_LOCK_NAME = skill_proposal_cache.PROPOSAL_WRITE_LOCK
_STAGING_PREFIX = ".staging-"
_DESCRIPTION_PREFIX = "子代理经验："
# 提案描述摘录字符数。
_DESCRIPTION_EXCERPT_CHARS = 160
# 适用场景摘录字符数。
_SCENARIO_EXCERPT_CHARS = 240
# 单次自动裁剪 S1 失效待确认提案的默认最大条数。
_S1_PRUNE_DEFAULT_BATCH_COUNT = 50
# 单次 S1 裁剪扫描在启用游标断点续扫前的最大检查文件数。
_S1_PRUNE_MAX_INSPECT_COUNT = skill_proposal_cache.PROPOSAL_CHANGE_WINDOW
_PRUNE_CURSOR_NAME = ".skill-proposals-prune-cursor.json"
_PRUNABLE_SOURCE_CODES = frozenset({
    CODE_SOURCE_MISSING,
    CODE_SOURCE_CHANGED,
    CODE_SOURCE_REDACTED,
})
_BODY_TEMPLATE = """# 子代理经验 {skill_name}

本 Skill 由宿主按固定模板从一条子代理经验候选生成，经用户确认后安装；宿主没有调用模型改写内容。

## 经验

{lesson}

## 适用场景

{scenario}

## 使用方式

把上面的经验当作参考做法。应用前先核对当前任务的实际文件、工具结果和用户要求；与当前事实冲突时以当前事实为准。

## 来源

- 触发：{trigger}
- 记忆候选：{candidate_id}
- 来源任务：{task_ids}
- 来源运行：{run_ids}
"""


# LLM: code 是唯一机器判断字段；message 只供人读，detail 只放 ID、状态、版本、guard 结论等结构化事实。
# 类用途: 表示一次被拒绝的提案读取、确认或拒绝；确认链内抛出后由服务转成结构化结果。
class SkillProposalError(Exception):
    # LLM: 构造时复制 detail，调用方之后修改原字典不能改写已经抛出的拒绝事实。
    # 函数用途: 保存结果码、人读说明与结构化细节。
    def __init__(self, code: str, message: str = "", *, detail: dict[str, object] | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail = dict(detail or {})


# LLM: 来源只保存 Candidate 精确身份、正文 hash 与 task/run ID；正文本身不复制进来源字段。
# 类用途: 说明提案来自哪条子代理经验候选、哪个任务和哪次运行。
@dataclass(frozen=True)
class SkillProposalSource:
    candidate_id: str
    content_hash: str
    task_ids: tuple[str, ...]
    run_ids: tuple[str, ...]


# LLM: before 固定为 absent：S1 只新增 owner Skill，从不覆盖、合并或修改任何已有 Skill。
# 类用途: 说明确认后要安装的 owner Skill 名称和安装前必须满足的状态。
@dataclass(frozen=True)
class SkillProposalTarget:
    skill_name: str
    before: str = "absent"


# LLM: sha256 覆盖 render_skill_markdown 的完整文本，也等于安装后 Skill 快照条目的 content_sha256。
# 类用途: 保存宿主按固定模板生成的 Skill 草稿（描述、适用场景、正文与校验值）。
@dataclass(frozen=True)
class SkillProposalDraft:
    description: str
    when_to_use: str
    body: str
    sha256: str


# LLM: 一条提案对应一个文件；revision 只在确认或拒绝时加一，status 只在待确认/已提交/已拒绝三态间单向变化。
#   receipt 是确认或拒绝回执，只保存时间、安装路径、hash 与 guard 结论等结构化事实。
# 类用途: 表示一条等待用户确认的自学习 Skill 提案及其当前状态。
@dataclass(frozen=True)
class SkillProposal:
    proposal_id: str
    revision: int
    status: str
    source: SkillProposalSource
    target: SkillProposalTarget
    draft: SkillProposalDraft
    created_at: str
    updated_at: str
    trigger: str = SKILL_PROPOSAL_TRIGGER
    receipt: dict[str, object] = field(default_factory=dict)
    schema_version: str = SKILL_PROPOSAL_SCHEMA_VERSION

    # LLM: 输出字段名是持久化协议；来源/目标/草稿保持嵌套对象，ID 序列写成 JSON 数组。
    # 函数用途: 把提案转换成写入 JSON 文件与 CLI 输出共用的字典。
    def to_record(self) -> dict[str, object]:
        record = asdict(self)
        record["source"]["task_ids"] = list(self.source.task_ids)
        record["source"]["run_ids"] = list(self.source.run_ids)
        return record

    # LLM: 严格解析 schema、状态、ID 绑定、来源、目标与草稿 hash；任何不合规都抛 ValueError，读取方报告为
    #   SKILL_PROPOSAL_CORRUPT，不能部分加载后继续确认。
    # 函数用途: 从提案 JSON 恢复并校验一条提案。
    @classmethod
    def from_record(cls, payload: object) -> SkillProposal:
        if not isinstance(payload, dict) or payload.get("schema_version") != SKILL_PROPOSAL_SCHEMA_VERSION:
            raise ValueError("unsupported skill proposal schema")
        proposal = cls(
            proposal_id=_required_text(payload, "proposal_id"),
            revision=_revision(payload.get("revision")),
            status=_required_text(payload, "status"),
            source=_source_from(payload.get("source")),
            target=_target_from(payload.get("target")),
            draft=_draft_from(payload.get("draft")),
            created_at=_required_text(payload, "created_at"),
            updated_at=_required_text(payload, "updated_at"),
            trigger=_required_text(payload, "trigger"),
            receipt=_mapping(payload.get("receipt"), "receipt"),
        )
        _validate_proposal(proposal)
        return proposal


# LLM: ok/code 是确认与拒绝的结构化结果；proposal 为操作后的当前记录（被拒时为 None），detail 只放结构化事实。
# 类用途: 返回一次确认或拒绝是否成功、结果码和相关细节。
@dataclass(frozen=True)
class SkillProposalOutcome:
    ok: bool
    code: str
    proposal: SkillProposal | None = None
    detail: dict[str, object] = field(default_factory=dict)


# LLM: 服务只新增 <owner_home>/data/skill_proposals 下的提案与 <owner_home>/skills/lesson-* 下的 Skill；
#   所有写操作都在同一 owner 目录锁内完成。Candidate 当前态仍由 owner candidates.jsonl 权威持有，这里只读。
#   构造不创建目录；只有真正生成第一条提案时才创建提案目录。
# 类用途: 为一个 owner 生成、列出、查看、确认或拒绝自学习 Skill 提案。
class SkillProposalService:
    # LLM: 路径全部来自 owner 规范布局；skills 根与 SkillsService 的 owner 根同一推导（owner_home/skills）。
    # 函数用途: 绑定当前 owner 的提案目录、Skill 根、候选账本和 guard 配置。
    def __init__(self, home_paths: object, *, config: object | None = None) -> None:
        self.directory = Path(home_paths.owner_skill_proposals_dir)
        self.skills_root = Path(home_paths.owner_home_dir) / "skills"
        self.candidates_path = Path(home_paths.owner_memory_candidates_jsonl)
        self.config = config
        self.home_paths = home_paths

    # LLM: 目录不存在时直接返回空列表且不创建目录；任何损坏文件都抛 SKILL_PROPOSAL_CORRUPT，不跳过坏记录。
    # 函数用途: 按创建时间列出当前 owner 的提案，可按状态过滤。
    def list(self, status: str | None = None) -> list[SkillProposal]:
        if not self.directory.is_dir():
            return []
        records = [_read_proposal(path) for path in _proposal_files(self.directory)]
        selected = [item for item in records if status is None or item.status == status]
        return sorted(selected, key=lambda item: (item.created_at, item.proposal_id))

    def page(self, *, limit: int, status: str | None = None,
             before: tuple[str, str] | None = None, inclusive: bool = False, capture=None):
        """按更新时间无关的创建键分页，正文仍逐条读取原档。"""
        from .skill_proposal_index import ProposalIndexUnavailable, index_for, proposal_source_stamp

        if not self.directory.exists():
            return (), None
        projection = index_for(self.directory)
        keys, observation = projection.page(
            self.directory, read=_read_proposal, scan_limit=_S1_PRUNE_MAX_INSPECT_COUNT,
            status=status, before=before, inclusive=inclusive, limit=limit,
        )
        if observation is None:
            return (), None
        rows = []
        for proposal_id, indexed_status, created_at in keys:
            raise_if_cancelled()
            try:
                item = self.show(proposal_id)
            except SkillProposalError as exc:
                if exc.code != CODE_NOT_FOUND:
                    raise
                projection.stale(f"{proposal_id}.json", observation.source[0])
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED") from exc
            if (item.status, item.created_at) != (indexed_status, created_at):
                projection.stale(f"{proposal_id}.json", observation.source[0])
                raise ProposalIndexUnavailable("SKILL_PROPOSAL_INDEX_CHANGED")
            rows.append(item)
        frozen = tuple(rows)

        verified, pending = observation.verify(self.directory, _read_proposal, frozen)
        # 合流后同一批稳定的卡片共用已验证的来源，跟随者只需核对指纹。
        guard = threading.Lock()

        def confirm():
            nonlocal verified
            if confirm.pending or proposal_source_stamp(self.directory) != verified:
                with guard:
                    if confirm.pending or proposal_source_stamp(self.directory) != verified:
                        verified, pending = observation.verify(self.directory, _read_proposal, frozen)
                        confirm.pending = bool(pending)

        confirm.pending = bool(pending)
        if capture is not None:
            capture(confirm)
        return frozen, observation.version

    def _adoption_source(self) -> list | None:
        directory = skill_proposal_index.directory_generation(self.directory)
        if directory is None:
            return None
        changes = skill_proposal_cache.proposal_changes_stamp(self.directory)
        return [list(directory), list(changes) if changes else None]

    def adoption_due(self, store, *, interval_seconds: int) -> bool:
        """稳定代次只读续点和目录身份，避免打开已结清的历史提案。"""
        from .skill_learning_maintenance import learning_reconcile_due

        source = self._adoption_source()
        if source is None:
            return False
        cursor = store.proposal_adoption_cursor()
        return (
            source != cursor.get("source")
            or bool(cursor.get("scan"))
            or (
                cursor.get("retry") is True
                and (
                    self._candidate_source_stamp() != cursor.get("candidate_source")
                    or learning_reconcile_due(
                        cursor.get("checked_at", 0), time.time(), interval_seconds=interval_seconds,
                    )
                )
            )
        )

    def _candidate_source_stamp(self) -> list:
        path = self.candidates_path
        manifest = path.with_name(path.name + ".manifest.json")
        return [list(stamp) if stamp else None for stamp in map(_candidate_file_generation, (path, manifest))]

    def adopt_pending_committed(self, store, *, batch_count: int, interval_seconds: int) -> None:
        """用现有变更提示和排序索引读取有界批次，按原提案文件身份记结清回执。"""
        from .skill_learning_migration import adopt_committed_lessons

        if not self.adoption_due(store, interval_seconds=interval_seconds):
            return
        source = self._adoption_source()
        if source is None:
            return
        batch_count = batch_count or _S1_PRUNE_DEFAULT_BATCH_COUNT
        cursor = store.proposal_adoption_cursor()
        scan = cursor.get("scan") or {}
        publication = skill_proposal_cache.read_proposal_publication(
            self.directory, _S1_PRUNE_MAX_INSPECT_COUNT,
        )
        if publication is not None and publication[3]:
            if skill_proposal_cache.proposal_writer_active(self.directory):
                return
            publication = None
        position = list(publication[:2]) if publication else None
        target = scan.get("source", source)
        target_position = scan.get("position", position)
        retry = bool(scan.get("retry"))
        last = cursor.get("source")
        previous_position = cursor.get("position")
        names = None
        next_scan = {}
        if (
            not scan and not cursor.get("retry") and last and source[0][:2] == last[0][:2]
            and source[1] != last[1] and publication and previous_position
        ):
            lineage, end, changed, _pending = publication
            first = end - len(changed)
            if lineage == previous_position[0] and first <= previous_position[1] < end:
                offset = previous_position[1] - first
                picked = changed[offset : offset + batch_count]
                names = tuple(dict.fromkeys(picked))
                target_position = [lineage, previous_position[1] + len(picked)]
                if target_position[1] != end:
                    target = last
        if names is None:
            names, continuation = self._adoption_page(scan, batch_count)
            if continuation is not None:
                next_scan = {"source": target, "position": target_position, **continuation}
            elif names is None:
                return

        prepared = []
        retry_ids: set[str] = set()
        for filename in names:
            proposal_id = filename.removesuffix(".json")
            if not _PROPOSAL_ID_RE.fullmatch(proposal_id):
                continue
            path = self.directory / filename
            try:
                signature = self._adoption_signature(path)
                if signature is None or store.settled_proposal(proposal_id, signature):
                    continue
                item = _read_proposal(path)
                if signature != self._adoption_signature(path):
                    retry = True
                    continue
                if item.status == PROPOSAL_COMMITTED:
                    prepared.append((signature, item))
            except (SkillProposalError, OSError, ValueError) as exc:
                retry = True
                _LOGGER.warning("Proposal adoption deferred for %s: %s", proposal_id, getattr(exc, "code", type(exc).__name__))
        accepted = adopt_committed_lessons(
            store, self, proposals=[item for _, item in prepared], retry_ids=retry_ids,
        )
        settled = [
            (item.proposal_id, {
                "signature": signature, "revision": item.revision,
                "sha256": item.draft.sha256, "outcome": "adopted" if item.target.skill_name in accepted else "settled",
            })
            for signature, item in prepared if item.proposal_id not in retry_ids
        ]
        retry = retry or bool(retry_ids)
        if next_scan:
            next_scan["retry"] = retry
        checkpoint = {
            "source": target, "position": target_position, "scan": next_scan,
            "candidate_source": self._candidate_source_stamp(), "checked_at": time.time(), "retry": retry,
        }
        store.save_proposal_adoption_cursor(checkpoint, settled)

    def _adoption_page(self, scan: dict, limit: int) -> tuple[tuple[str, ...] | None, dict | None]:
        from ..user_space.directory_paging import directory_page

        if "directory" not in scan:
            try:
                keys, _ = skill_proposal_index.index_for(self.directory).page(
                    self.directory, read=_read_proposal, scan_limit=limit, status=PROPOSAL_COMMITTED,
                    before=tuple(scan["before"]) if scan.get("before") else None, inclusive=False, limit=limit,
                )
                names = tuple(f"{proposal_id}.json" for proposal_id, _, _ in keys)
                if len(keys) < limit:
                    return names, None
                return names, {"before": [keys[-1][2], keys[-1][0]]}
            except skill_proposal_index.ProposalIndexUnavailable as exc:
                if exc.code in {"SKILL_PROPOSAL_INDEX_WARMING", "SKILL_PROPOSAL_INDEX_BUSY"}:
                    return None, None
            except (SkillProposalError, OSError, ValueError):
                # 索引拒绝部分视图时按原目录续点隔离坏叶；已结清叶按身份跳过。
                pass
        names, checkpoint, complete = directory_page(
            self.directory, (), scan.get("directory", {}), limit, require_dir_fd=False,
        )
        return tuple(names), None if complete else {"directory": checkpoint}

    @staticmethod
    def _adoption_signature(path: Path) -> list | None:
        try:
            info, changed = file_identity_snapshot(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise OSError("proposal is not a regular file")
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed]

    # LLM: 先校验 ID 形状再拼路径，防止路径穿越；只读，不创建目录。
    # 函数用途: 读取一条提案的完整内容供用户确认前查看。
    def show(self, proposal_id: str) -> SkillProposal:
        path = self._existing_path(proposal_id)
        return _read_proposal(path)

    # LLM: 只由用户CLI或已认证control调用，必须带确认方看到的revision；确认后按原来源/hash纳入统一维护登记，runner不能自动确认。
    #   成功时安装 Skill 并把提案标为 committed（revision+1），回执 confirmed_by 记录确认方。
    # 函数用途: 确认一条提案，复核全部前提后安装为正式 owner Skill。
    def confirm(self, proposal_id: str, expected_revision: int, *, actor: str = "user") -> SkillProposalOutcome:
        outcome = self._resolve(proposal_id, expected_revision, lambda path, item: self._commit_locked(path, item, actor))
        if outcome.ok and outcome.proposal is not None:
            from .skill_learning_migration import adopt_committed_lessons
            from .skill_learning_store import SkillLearningStore
            try:
                adopt_committed_lessons(
                    SkillLearningStore.for_home(self.home_paths), self, proposals=(outcome.proposal,),
                )
            except (SkillProposalError, OSError, ValueError, RuntimeError):
                # 正式确认已成功，纳管失败不能改写安装回执或删除内容；下一维护批重试原来源。
                return replace(outcome,detail={**outcome.detail,'maintenance_adoption':'pending_retry'})
        return outcome

    # LLM: 拒绝只改提案状态（revision+1），从不读写 Skill 目录或 Candidate 账本。
    # 函数用途: 用户拒绝一条提案，之后同一候选内容不会再生成新提案。
    def reject(self, proposal_id: str, expected_revision: int) -> SkillProposalOutcome:
        return self._resolve(proposal_id, expected_revision, _reject_locked)

    # LLM: 仅清理仍处于待确认且来源明确缺失/变更/脱敏的 S1 提案；已确认/已拒绝标记与来源停用/不可读一律保留；
    #   必须先完全释放 S1 目录/配额锁再进入 SkillLearningStore.state_lock() 清理关联 candidate 资产，严禁跨锁嵌套。
    # 函数用途: 按有界批次清理来源已永久失效的待确认 S1 提案及对应 candidate 资产登记。
    def prune_orphaned(self, *, batch_count: int = 0) -> int:
        if isinstance(batch_count, bool):
            raise ValueError("batch_count must be a non-negative integer")
        requested = int(batch_count)
        if requested < 0:
            raise ValueError("batch_count must be a non-negative integer")
        if not self.directory.is_dir():
            return 0
        limit = requested if requested > 0 else _S1_PRUNE_DEFAULT_BATCH_COUNT
        inspect_budget = max(limit * 16, _S1_PRUNE_MAX_INSPECT_COUNT)
        from ..user_space.directory_paging import directory_page

        pruned_ids: list[str] = []
        # 此维护续点不是提案变动，放在同一 owner 数据目录的同级路径。
        cursor_path = self.directory.with_name(_PRUNE_CURSOR_NAME)
        saved_cursor = _read_prune_cursor(cursor_path)
        source = [self._adoption_source(), self._candidate_source_stamp()]
        if saved_cursor.get("settled_source") == source:
            return 0
        cursor = saved_cursor if saved_cursor.get("scan_source") == source else {}
        try:
            names, next_cursor, exhausted = directory_page(
                self.directory, (), cursor, inspect_budget, require_dir_fd=False,
            )
        except (OSError, TypeError, ValueError) as exc:
            if cursor and self.directory.is_dir():
                with locked_json_path(cursor_path):
                    if _read_prune_cursor(cursor_path) == cursor:
                        cursor_path.unlink(missing_ok=True)
            raise SkillProposalError("SKILL_PROPOSAL_PRUNE_SCAN_FAILED", type(exc).__name__, detail={
                "effect_outcome": "not_started",
                "next_action": "候选提案裁剪将在下一维护批从当前原生目录重试。",
            }) from exc
        from ..conversation.background_shutdown import (
            BackgroundAdmissionClosed,
            check_maintenance_admission,
        )
        from .skill_learning_store import SkillLearningStore

        candidates = CandidateService(self.candidates_path, read_checkpoint=check_maintenance_admission)
        learning_store = SkillLearningStore.for_home(self.home_paths)
        retry = bool(cursor.get("retry"))
        to_prune: list[tuple[Path, SkillProposal, tuple | None]] = []
        for name in names:
            raise_if_cancelled()
            check_maintenance_admission()
            if name.startswith(".") or not name.endswith(".json"):
                continue
            path = self.directory / name
            try:
                if _PROPOSAL_ID_RE.fullmatch(path.stem):
                    signature = self._adoption_signature(path)
                    if signature is None or learning_store.settled_proposal(path.stem, signature):
                        continue
                proposal = _read_proposal(path)
            except (SkillProposalError, OSError):
                retry = True
                continue
            if proposal.status != PROPOSAL_PENDING:
                continue
            try:
                source_generation = _candidate_file_generation(self.candidates_path)
                _verify_source(candidates, proposal.source)
            except BackgroundAdmissionClosed:
                raise
            except OSError:
                retry = True
                continue
            except SkillProposalError as exc:
                if exc.code == CODE_SOURCE_UNREADABLE:
                    retry = True
                if exc.code in _PRUNABLE_SOURCE_CODES:
                    try:
                        if _candidate_file_generation(self.candidates_path) != source_generation:
                            continue
                    except OSError:
                        continue
                    to_prune.append((path, proposal, source_generation))
                    if len(to_prune) == limit:
                        # 本区间可能还有未检查记录，下轮从本区间重读。
                        break
        check_maintenance_admission()
        advance = len(to_prune) < limit
        if to_prune:
            # 候选点读可能等待自己的锁。仅在删除时取得提案锁并重读完整提案作 CAS。
            with self._locked() as admission:
                for path, expected, source_generation in to_prune:
                    try:
                        if (_read_proposal(path) != expected
                                or _candidate_file_generation(self.candidates_path) != source_generation):
                            continue
                        with skill_proposal_index.proposal_change(path) as publish:
                            with skill_proposal_cache.publishing_proposal(
                                path, limit=_S1_PRUNE_MAX_INSPECT_COUNT, admission=admission,
                            ):
                                path.unlink()
                            publish(None)
                    except (SkillProposalError, OSError):
                        continue
                    pruned_ids.append(expected.proposal_id)
        if advance:
            # 单独串行化维护续点。空转维护也不会首次创建提案锁文件。
            try:
                with (owner_quota_enforcer_from_policy(self.skills_root.parent).admission() as admission,
                      locked_json_path(cursor_path)):
                    if _read_prune_cursor(cursor_path) == saved_cursor:
                        if exhausted and retry:
                            cursor_path.unlink(missing_ok=True)
                        else:
                            checkpoint = (
                                {"settled_source": source} if exhausted
                                else {**next_cursor, "scan_source": source, "retry": retry}
                            )
                            _write_prune_cursor(cursor_path, checkpoint, admission=admission)
            except (OSError, OwnerQuotaExceeded, OwnerQuotaUnavailable):
                # 续点未落盘，下次有界重读本批。
                pass
        if pruned_ids:
            if learning_store.registry_path.exists():
                deleted_ids = set(pruned_ids)
                with learning_store.state_lock():
                    registry = learning_store.load_registry()
                    cleaned_assets = _prune_candidate_assets(
                        registry.assets,
                        origin="S1",
                        deleted_proposal_ids=deleted_ids,
                    )
                    if cleaned_assets != registry.assets:
                        learning_store.save_registry(replace(registry, assets=cleaned_assets))
        return len(pruned_ids)

    # LLM: 确认/拒绝共用的锁内骨架：重读提案、要求 pending 与 revision 相等后才执行动作；任何拒绝都转成结构化结果。
    # 函数用途: 在 owner 锁内执行一次确认或拒绝，并把失败统一包装为结果码。
    def _resolve(
        self,
        proposal_id: str,
        expected_revision: int,
        action: Callable[[Path, SkillProposal], SkillProposalOutcome],
    ) -> SkillProposalOutcome:
        try:
            path = self._existing_path(proposal_id)
            with self._locked():
                current = _read_proposal(path)
                _require_pending(current, expected_revision)
                return action(path, current)
        except SkillProposalError as exc:
            return SkillProposalOutcome(False, exc.code, detail=exc.detail)
        except (OwnerQuotaExceeded,OwnerQuotaUnavailable):
            return SkillProposalOutcome(False,"SKILL_PROPOSAL_STORAGE_LIMIT")

    # LLM: 提案 CAS 后复验草稿及当前来源，再经目标及 guard 检查安装并写 committed；
    #   写 committed 失败时删除刚安装的目标，保证失败不留下正式 Skill。副作用：写 skills/<name>/ 与提案文件。
    # 函数用途: 在锁内复核并安装一条待确认提案。
    def _commit_locked(self, path: Path, proposal: SkillProposal, actor: str) -> SkillProposalOutcome:
        _verify_draft(proposal)
        _verify_source(CandidateService(self.candidates_path), proposal.source)
        target = self.skills_root / proposal.target.skill_name
        _require_absent(target)
        # 暂存目录的创建与回收也改变父目录代次。只记录这两个短操作，中间扫描不占增量窗口。
        with skill_proposal_index.proposal_change(path) as publish:
            with skill_proposal_cache.publishing_proposal(
                path, limit=_S1_PRUNE_MAX_INSPECT_COUNT, admission=_PROPOSAL_WRITE.held[2],
            ):
                stage = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=self.directory))
            publish(proposal)
        try:
            _PROPOSAL_WRITE.held[2].check([OwnerQuotaChange(stage/proposal.target.skill_name/'SKILL.md',len(render_skill_markdown(proposal.target.skill_name,proposal.draft).encode()))])
            staged, scan = _stage_and_scan(stage, proposal, self.config)
            committed = _committed_proposal(proposal, target, scan, actor)
            _PROPOSAL_WRITE.held[2].check([OwnerQuotaChange(path,len(_encode_record(committed)))])
            _install(staged, target)
            try:
                _write_record(path, committed)
            except SkillProposalError:
                shutil.rmtree(target, ignore_errors=True)
                raise
        finally:
            with skill_proposal_index.proposal_change(path) as publish:
                with skill_proposal_cache.publishing_proposal(
                    path, limit=_S1_PRUNE_MAX_INSPECT_COUNT, admission=_PROPOSAL_WRITE.held[2],
                ):
                    shutil.rmtree(stage, ignore_errors=True)
                publish(proposal)
        return SkillProposalOutcome(True, CODE_COMMITTED, committed, {"skill_path": str(target / "SKILL.md")})

    # LLM: 暂存文件完整后以不覆盖链接发布；不向无锁读者暴露半成品。
    # 函数用途: 提案文件不存在时创建它并返回提案，已存在时返回 None。
    def _create_if_absent(self, proposal: SkillProposal) -> SkillProposal | None:
        path = self.directory / f"{proposal.proposal_id}.json"
        encoded = _encode_record(proposal)
        with self._locked() as admission:
            admission.check([OwnerQuotaChange(path, len(encoded))])
            with skill_proposal_index.proposal_change(path) as publish:
                with skill_proposal_cache.publishing_proposal(
                    path, limit=_S1_PRUNE_MAX_INSPECT_COUNT, admission=admission,
                    reserved=(OwnerQuotaChange(path, len(encoded)),),
                ):
                    with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".proposal-", delete=False) as staging:
                        stage = Path(staging.name)
                        try:
                            staging.write(encoded)
                            staging.close()
                            os.link(stage, path)
                        except FileExistsError:
                            return None
                        finally:
                            stage.unlink(missing_ok=True)
                publish(proposal)
        return proposal

    # LLM: 提案 ID 必须是 24 位小写十六进制，才能拼出提案路径；符号链接或非普通文件按不存在处理。
    # 函数用途: 把用户输入的提案 ID 转成已存在的提案文件路径。
    def _existing_path(self, proposal_id: str) -> Path:
        text = str(proposal_id or "").strip()
        if not _PROPOSAL_ID_RE.fullmatch(text):
            raise SkillProposalError(CODE_INVALID_ID, detail={"proposal_id": text[:64]})
        path = self.directory / f"{text}.json"
        if path.is_symlink() or not path.is_file():
            raise SkillProposalError(CODE_NOT_FOUND, detail={"proposal_id": text})
        return path

    # LLM: 同一 owner 的提案写入共用线程锁 + 文件锁。原子文件读取不加入写锁队列。
    # 函数用途: 返回当前 owner 提案目录的互斥临界区。
    @contextmanager
    def _locked(self):
        held = getattr(_PROPOSAL_WRITE, "held", None)
        if held is not None and held[0] == os.getpid():
            if held[1] != self.directory:
                raise OwnerQuotaUnavailable("finish the active owner proposal write before entering another owner")
            yield held[2]
            return
        with owner_quota_enforcer_from_policy(self.skills_root.parent).admission() as admission:
            with locked_json_path(self.directory / _LOCK_NAME):
                _PROPOSAL_WRITE.held = (os.getpid(), self.directory, admission)
                try:
                    yield admission
                finally:
                    del _PROPOSAL_WRITE.held
        skill_proposal_index.advance_unverified(self.directory, _read_proposal, _S1_PRUNE_MAX_INSPECT_COUNT,
                                                read_error=SkillProposalError)


# LLM: 资格只看结构化字段：MemoryCandidate、lesson 类型、subagent_lesson 来源（排除 model_inferred 自省）、同时具备
#   task 与 run 来源、状态仍有效、正文未脱敏且 hash 形状合法；不读取正文做任何判断。
# 函数用途: 判断一条记忆候选能否生成 Skill 提案。
def lesson_candidate_eligible(candidate: object) -> bool:
    if not isinstance(candidate, MemoryCandidate):
        return False
    return (
        candidate.candidate_type == "lesson"
        and candidate.origin == "subagent_lesson"
        and bool(candidate.source_task_ids)
        and bool(candidate.source_run_ids)
        and candidate.status in _ACTIVE_SOURCE_STATUSES
        and not candidate.content_redacted_at
        and bool(str(candidate.content or "").strip())
        and bool(_SHA256_RE.fullmatch(str(candidate.content_hash or "")))
    )


# LLM: 纯有界分类器：直接校验原始 candidate.content 与真实来源 scope 元数据，绝不把 render_lesson_draft() 模板头
#   与触发节计入判断，也不赋予入队或发布权限；格式异常、超长或缺少 scope 一律收口为普通 lesson。
# 函数用途: 将一条 lesson 候选互斥判定为普通记忆 ('lesson') 或自动技能 ('skill')。
def lesson_carrier(candidate: MemoryCandidate) -> Literal["lesson", "skill"]:
    if not isinstance(candidate, MemoryCandidate):
        return "lesson"
    if candidate.candidate_type != "lesson":
        return "lesson"
    raw_content = candidate.content
    scope = candidate.scope
    if not isinstance(raw_content, str) or not isinstance(scope, Mapping):
        return "lesson"
    scope_type = scope.get("scope_type", "")
    scope_key = scope.get("scope_key", "")
    applies_when = scope.get("applies_when", "")
    if not isinstance(scope_type, str) or not scope_type.strip():
        return "lesson"
    if not isinstance(scope_key, str) or not scope_key.strip():
        return "lesson"
    if applies_when is not None and not isinstance(applies_when, str):
        return "lesson"
    body = _normalized_newlines(raw_content).strip()
    if not body or len(raw_content) > _MAX_CONTENT_CHARS or len(body) > _MAX_CONTENT_CHARS:
        return "lesson"
    when_text = _one_line(applies_when) if isinstance(applies_when, str) else ""
    if when_text and len(when_text) > _MAX_CONTENT_CHARS:
        return "lesson"
    from .skill_learning_validation import _validate_skill_procedure

    try:
        _validate_skill_procedure({"body": body, "when_to_use": when_text})
    except (TypeError, ValueError):
        return "lesson"
    return "skill"


# LLM: S1 与 S3 共用此精确 candidate 资产清理函数；仅移除或裁剪 state=='candidate' 且 provenance 关联已删提案的行，
#   trial / active / established 等已采纳资产及无关来源记录保持原样。
# 函数用途: 过滤 registry.assets 中与指定已删提案精确绑定的 candidate 记录。
def _prune_candidate_assets(
    assets: Mapping[str, object],
    *,
    origin: str,
    deleted_proposal_ids: set[str],
) -> dict[str, object]:
    if not deleted_proposal_ids or not assets:
        return dict(assets)
    updated: dict[str, object] = {}
    for identity, raw_row in assets.items():
        if not isinstance(raw_row, dict) or raw_row.get("state") != "candidate":
            updated[identity] = raw_row
            continue
        provenance = raw_row.get("provenance")
        if isinstance(provenance, list):
            kept_refs = [
                ref
                for ref in provenance
                if not (
                    isinstance(ref, dict)
                    and ref.get("origin") == origin
                    and ref.get("proposal_id") in deleted_proposal_ids
                )
            ]
            if len(kept_refs) == len(provenance):
                updated[identity] = raw_row
            elif kept_refs:
                updated[identity] = {**raw_row, "provenance": kept_refs}
            continue
        if raw_row.get("origin") == origin and raw_row.get("proposal_id") in deleted_proposal_ids:
            continue
        updated[identity] = raw_row
    return updated


def _candidate_file_generation(path: Path) -> tuple | None:
    """候选存储的权威叶身份。变动时延后裁剪，不持候选锁，不读正文。"""
    try:
        info, changed = file_identity_snapshot(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError("candidate authority is not a regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def _read_prune_cursor(path: Path) -> dict:
    if not path.is_file() or path.is_symlink():
        return {}
    report = read_json_object_report(path, context="skill_proposals.prune_cursor")
    if report.load_error is not None or not isinstance(report.payload, dict):
        return {}
    # 旧游标为按名称扫描的字符串；升级时从原生目录头重扫一次。
    value = report.payload.get("cursor")
    return value if isinstance(value, dict) else {}


def _write_prune_cursor(path: Path, cursor: dict, *, admission=None) -> None:
    payload = {"cursor": cursor}
    if admission is not None:
        encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        admission.check([OwnerQuotaChange(path, len(encoded))])
    write_json_file_atomic_unlocked(path, payload)


# LLM: proposal_id 由 candidate_id 与正文 hash 确定（候选身份或正文变化都得到新 ID），目标名只取正文 hash 前 12 位，
#   让不同任务里的同一经验指向同一个 Skill 名，先确认的一条安装后其余会得到 TARGET_EXISTS。
# 函数用途: 从一条合格 lesson 候选构造 revision=1 的待确认提案。
def build_lesson_proposal(candidate: MemoryCandidate, *, now: str) -> SkillProposal:
    skill_name = lesson_skill_name(candidate.content_hash)
    return SkillProposal(
        proposal_id=skill_proposal_id(candidate.candidate_id, candidate.content_hash),
        revision=1,
        status=PROPOSAL_PENDING,
        source=SkillProposalSource(
            candidate_id=candidate.candidate_id,
            content_hash=candidate.content_hash,
            task_ids=tuple(candidate.source_task_ids),
            run_ids=tuple(candidate.source_run_ids),
        ),
        target=SkillProposalTarget(skill_name=skill_name),
        draft=render_lesson_draft(candidate, skill_name),
        created_at=now,
        updated_at=now,
    )


# LLM: 截断到 24 位十六进制只作文件名与 CLI 参数；身份绑定仍由 from_record 重新计算校验。
# 函数用途: 计算提案稳定编号 sha256(candidate_id + content_hash) 的前 24 位。
def skill_proposal_id(candidate_id: str, content_hash: str) -> str:
    return hashlib.sha256(f"{candidate_id}{content_hash}".encode()).hexdigest()[:24]


# LLM: 目标名只由正文 hash 决定，格式固定为 lesson-<12 位十六进制>，不会含路径分隔符。
# 函数用途: 计算提案要安装的 owner Skill 目录名。
def lesson_skill_name(content_hash: str) -> str:
    return f"lesson-{content_hash[:12]}"


# LLM: 固定模板、不调用模型；frontmatter 值压成单行并去掉解析器会截断的 # 与会被剥掉的尾部引号，保证安装后解析
#   得到的 description/when_to_use 与草稿完全一致。适用场景来自 Candidate scope.applies_when（只供人读）。
# 函数用途: 按固定模板把一条 lesson 候选渲染成 Skill 草稿并计算完整 SKILL.md 的 sha256。
def render_lesson_draft(candidate: MemoryCandidate, skill_name: str) -> SkillProposalDraft:
    lesson = _normalized_newlines(candidate.content).strip()
    scenario = _one_line(candidate.scope.get("applies_when", ""))
    unsigned = SkillProposalDraft(
        description=_frontmatter_value(_DESCRIPTION_PREFIX + _excerpt(_one_line(lesson), _DESCRIPTION_EXCERPT_CHARS)),
        when_to_use=_frontmatter_value(_when_to_use_text(scenario)),
        body=_BODY_TEMPLATE.format(
            skill_name=skill_name,
            lesson=lesson,
            scenario=scenario or "与来源子代理任务相似的工作。",
            trigger=SKILL_PROPOSAL_TRIGGER,
            candidate_id=candidate.candidate_id,
            task_ids="、".join(candidate.source_task_ids),
            run_ids="、".join(candidate.source_run_ids),
        ),
        sha256="",
    )
    return replace(unsigned, sha256=skill_content_sha256(render_skill_markdown(skill_name, unsigned)))


# LLM: 确认安装与草稿 hash 共用这一个渲染函数；只使用 name/description/when_to_use 三个 frontmatter 字段。
# 函数用途: 把草稿渲染成要写入的完整 SKILL.md 文本。
def render_skill_markdown(skill_name: str, draft: SkillProposalDraft) -> str:
    return (
        f"---\nname: {skill_name}\ndescription: {draft.description}\n"
        f"when_to_use: {draft.when_to_use}\n---\n\n{draft.body.rstrip()}\n"
    )


# LLM: 适用场景只作人读说明；applies_when 是“何时适用”的条件说明（账本经验取 when_to_use、结构化 lessons 取任务
#   goal），不是任务目标本身，措辞统一叫“适用场景”，避免把条件标签误标成任务目标。没有来源说明时使用固定文案。
# 函数用途: 生成 frontmatter 的 when_to_use 文案。
def _when_to_use_text(scenario: str) -> str:
    if not scenario:
        return "处理与来源子代理任务相似的工作时参考。"
    return "处理与来源子代理任务相似的工作时参考；适用场景：" + _excerpt(scenario, _SCENARIO_EXCERPT_CHARS)


# LLM: 与 skills._parse_meta 的极简 YAML 子集对齐：# 之后会被当作注释截掉，值两端引号会被剥掉。
# 函数用途: 把任意文本转成可无损写入单行 frontmatter 的值。
def _frontmatter_value(text: str) -> str:
    return _one_line(text).replace("#", "＃").rstrip("\"' ")


# LLM: 非打印字符和各种空白一律压成单个空格，避免换行或分隔符破坏 frontmatter 行结构。
# 函数用途: 把文本压成单行。
def _one_line(value: object) -> str:
    printable = "".join(char if char.isprintable() else " " for char in str(value or ""))
    return " ".join(printable.split())


# LLM: 摘录只用于短描述，完整经验仍原样保留在正文里。
# 函数用途: 超长文本截断并加省略号。
def _excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# LLM: 统一成 LF，保证写入文本与 SkillsService 读回（通用换行）后的 hash 一致。
# 函数用途: 把 CRLF/CR 换行统一为 LF。
def _normalized_newlines(value: object) -> str:
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n")


# LLM: 用户确认的是看过的草稿；文件内容被改动但 hash 未同步时拒绝，防止安装未经确认的内容。
# 函数用途: 校验草稿重新渲染后的 sha256 与记录一致。
def _verify_draft(proposal: SkillProposal) -> None:
    actual = skill_content_sha256(render_skill_markdown(proposal.target.skill_name, proposal.draft))
    if actual != proposal.draft.sha256:
        raise SkillProposalError(CODE_DRAFT_MISMATCH, detail={"expected": proposal.draft.sha256, "actual": actual})


# LLM: 来源必须仍存在、未脱敏、正文 hash 未变且状态有效；账本损坏时 fail closed，不猜测替代来源。
# 函数用途: 确认前重读来源 Candidate 并核对它仍能支撑这条提案。
def _verify_source(candidates: CandidateService, source: SkillProposalSource) -> None:
    from ..conversation.background_shutdown import BackgroundAdmissionClosed

    detail: dict[str, object] = {"candidate_id": source.candidate_id}
    try:
        candidate = candidates.get(source.candidate_id)
    except KeyError as exc:
        raise SkillProposalError(CODE_SOURCE_MISSING, detail=detail) from exc
    except BackgroundAdmissionClosed:
        raise
    except (CandidateStoreCorruptError, OSError) as exc:
        raise SkillProposalError(CODE_SOURCE_UNREADABLE, str(exc), detail=detail) from exc
    detail["candidate_status"] = candidate.status
    if candidate.content_redacted_at or not str(candidate.content or "").strip():
        raise SkillProposalError(CODE_SOURCE_REDACTED, detail=detail)
    if candidate.content_hash != source.content_hash:
        raise SkillProposalError(CODE_SOURCE_CHANGED, detail=detail)
    if candidate.status not in _ACTIVE_SOURCE_STATUSES:
        raise SkillProposalError(CODE_SOURCE_INACTIVE, detail=detail)


# LLM: 目标（含悬空符号链接）只要存在就拒绝；S1 从不覆盖已有 Skill。
# 函数用途: 确认目标 Skill 目录尚不存在。
def _require_absent(target: Path) -> None:
    if target.exists() or target.is_symlink():
        raise SkillProposalError(CODE_TARGET_EXISTS, detail={"skill_path": str(target)})


# LLM: 在提案目录的临时目录里写 SKILL.md，先按 require_frontmatter 解析并核对名称，再以 agent_generated 来源扫描；
#   install_decision 从不 force，caution/dangerous 都被拒绝。返回暂存 Skill 目录与扫描结论。
# 函数用途: 暂存草稿并通过解析和安全扫描两道检查。
def _stage_and_scan(stage: Path, proposal: SkillProposal, config: object | None) -> tuple[Path, SkillScanResult]:
    name = proposal.target.skill_name
    skill_dir = stage / name
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_bytes(render_skill_markdown(name, proposal.draft).encode("utf-8"))
    try:
        card = parse_skill_file(skill_md, source="owner", require_frontmatter=True)
    except (OSError, UnicodeError, ValueError) as exc:
        raise SkillProposalError(CODE_DRAFT_INVALID, str(exc)) from exc
    if card.name != name:
        raise SkillProposalError(CODE_DRAFT_INVALID, detail={"parsed_name": card.name})
    scan = scan_skill(skill_dir, source="agent_generated", skill_name=name, config=config)
    allowed, reason = install_decision(scan, force=False)
    if not allowed:
        raise SkillProposalError(CODE_GUARD_BLOCKED, reason, detail=_scan_detail(scan))
    return skill_dir, scan


# LLM: guard 细节只输出结论与 pattern ID，不复制命中的原文行。
# 函数用途: 把扫描结果压成结构化细节。
def _scan_detail(scan: SkillScanResult) -> dict[str, object]:
    return {
        "verdict": scan.verdict,
        "trust_level": scan.trust_level,
        "findings": [finding.pattern_id for finding in scan.findings],
    }


# LLM: os.replace 整目录移动；替换前在锁内再查一次目标不存在。任何 OS 错误都报 INSTALL_FAILED，目标保持原样。
# 函数用途: 把暂存 Skill 目录原子移动到 owner skills 目录。
def _install(staged: Path, target: Path) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _require_absent(target)
        os.replace(staged, target)
    except OSError as exc:
        raise SkillProposalError(CODE_INSTALL_FAILED, f"{type(exc).__name__}: {exc}") from exc


# LLM: 回执记录安装路径、内容 hash、guard 结论与确认方（user/auto）；revision 加一让旧版本号的重复确认被拒。
# 函数用途: 生成已提交状态的新提案记录。
def _committed_proposal(proposal: SkillProposal, target: Path, scan: SkillScanResult, actor: str) -> SkillProposal:
    now = _utc_now()
    receipt = {
        "committed_at": now,
        "confirmed_by": actor,
        "skill_path": str(target / "SKILL.md"),
        "skill_sha256": proposal.draft.sha256,
        "guard_verdict": scan.verdict,
        "guard_trust_level": scan.trust_level,
    }
    return replace(proposal, revision=proposal.revision + 1, status=PROPOSAL_COMMITTED, updated_at=now, receipt=receipt)


# LLM: 拒绝与确认共用 pending/revision 前置检查；这里只写提案文件，不碰 Skill 与 Candidate。
# 函数用途: 在锁内把提案标为已拒绝。
def _reject_locked(path: Path, proposal: SkillProposal) -> SkillProposalOutcome:
    now = _utc_now()
    rejected = replace(
        proposal,
        revision=proposal.revision + 1,
        status=PROPOSAL_REJECTED,
        updated_at=now,
        receipt={"rejected_at": now},
    )
    _write_record(path, rejected)
    return SkillProposalOutcome(True, CODE_REJECTED, rejected)


# LLM: 只有待确认且版本与用户看到的一致才允许继续；bool 不能冒充版本号。
# 函数用途: 校验提案仍待确认且 revision 匹配。
def _require_pending(proposal: SkillProposal, expected_revision: int) -> None:
    detail: dict[str, object] = {
        "proposal_id": proposal.proposal_id,
        "status": proposal.status,
        "revision": proposal.revision,
    }
    if proposal.status != PROPOSAL_PENDING:
        raise SkillProposalError(CODE_NOT_PENDING, detail=detail)
    if isinstance(expected_revision, bool) or expected_revision != proposal.revision:
        raise SkillProposalError(CODE_REVISION_MISMATCH, detail={**detail, "expected_revision": expected_revision})


# LLM: 读取失败、JSON 损坏、schema 不合规或文件名与 proposal_id 不一致都报 CORRUPT；文件消失报 NOT_FOUND。
# 函数用途: 严格读取一条提案文件。
def _read_proposal(path: Path) -> SkillProposal:
    if not path.is_file():
        raise SkillProposalError(CODE_NOT_FOUND, detail={"proposal_id": path.stem})
    report = read_json_object_report(path, context="skill_proposals.read")
    try:
        if report.load_error is not None:
            raise ValueError("unreadable skill proposal JSON")
        proposal = SkillProposal.from_record(report.payload)
    except (TypeError, ValueError) as exc:
        raise SkillProposalError(CODE_CORRUPT, str(exc), detail={"path": str(path)}) from exc
    if proposal.proposal_id != path.stem:
        raise SkillProposalError(CODE_CORRUPT, "proposal_id does not match file name", detail={"path": str(path)})
    return proposal


# LLM: 调用方已持 owner 锁；temp+replace 原子替换，写失败统一报 RECORD_WRITE_FAILED。
# 函数用途: 原子覆盖一条提案文件。
def _write_record(path: Path, proposal: SkillProposal) -> None:
    try:
        held = getattr(_PROPOSAL_WRITE, "held", None)
        admission = held[2] if held is not None and held[:2] == (os.getpid(), path.parent) else None
        reserved = ()
        if admission is not None:
            reserved = (OwnerQuotaChange(path, len(_encode_record(proposal))),)
            admission.check(reserved)
        with skill_proposal_index.proposal_change(path) as publish:
            with skill_proposal_cache.publishing_proposal(
                path, limit=_S1_PRUNE_MAX_INSPECT_COUNT, admission=admission, reserved=reserved,
            ):
                write_json_file_atomic_unlocked(path, proposal.to_record())
            publish(proposal)
    except (OSError, TypeError, ValueError) as exc:
        raise SkillProposalError(CODE_RECORD_WRITE_FAILED, f"{type(exc).__name__}: {exc}") from exc


# LLM: 与 write_json_file_atomic_unlocked 同一格式（indent=2、sort_keys、非 ASCII 原样），保证创建与更新文件格式一致。
# 函数用途: 把提案编码成 UTF-8 JSON 字节。
def _encode_record(proposal: SkillProposal) -> bytes:
    return (json.dumps(proposal.to_record(), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


# LLM: 只列出 <24 位 ID>.json；锁文件、原子写临时文件和 .staging-* 暂存目录都以点开头，一律排除。
# 函数用途: 返回提案目录里的提案文件路径。
def _proposal_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.glob("*.json") if not path.name.startswith("."))


# LLM: 规范化失败直接报错，不回退为宽松解析。
# 函数用途: 读取一个必填且非空的字符串字段。
def _required_text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"skill proposal field {key} must be a non-empty string")
    return value


# LLM: revision 必须是正整数，bool 不能冒充。
# 函数用途: 读取提案版本号。
def _revision(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("skill proposal revision must be a positive integer")
    return value


# LLM: 缺省视为空对象；存在但不是对象时报错。
# 函数用途: 读取一个 JSON 对象字段。
def _mapping(value: object, key: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"skill proposal field {key} must be an object")
    return dict(value)


# LLM: ID 序列只接受非空字符串数组。
# 函数用途: 读取 task/run ID 列表。
def _string_tuple(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ValueError(f"skill proposal field {key} must be a list of ids")
    return tuple(value)


# LLM: 来源字段形状在这里解析，语义约束（ID 格式、来源齐全）由 _validate_proposal 统一检查。
# 函数用途: 解析提案来源对象。
def _source_from(value: object) -> SkillProposalSource:
    data = _mapping(value, "source")
    return SkillProposalSource(
        candidate_id=_required_text(data, "candidate_id"),
        content_hash=_required_text(data, "content_hash"),
        task_ids=_string_tuple(data.get("task_ids"), "source.task_ids"),
        run_ids=_string_tuple(data.get("run_ids"), "source.run_ids"),
    )


# LLM: 目标字段形状在这里解析，名称格式与 before 取值由 _validate_proposal 检查。
# 函数用途: 解析提案目标对象。
def _target_from(value: object) -> SkillProposalTarget:
    data = _mapping(value, "target")
    return SkillProposalTarget(
        skill_name=_required_text(data, "skill_name"),
        before=_required_text(data, "before"),
    )


# LLM: 草稿四个字段都必须是非空字符串；sha256 形状由 _validate_proposal 检查。
# 函数用途: 解析提案草稿对象。
def _draft_from(value: object) -> SkillProposalDraft:
    data = _mapping(value, "draft")
    return SkillProposalDraft(
        description=_required_text(data, "description"),
        when_to_use=_required_text(data, "when_to_use"),
        body=_required_text(data, "body"),
        sha256=_required_text(data, "sha256"),
    )


# LLM: 语义约束集中一处：ID 形状与来源绑定、状态枚举、触发原因、候选 ID 前缀、正文 hash、来源齐全、目标名绑定、
#   before=absent 与草稿 hash 形状；任一不满足都视为损坏。
# 函数用途: 校验已解析提案的全部结构化约束。
def _validate_proposal(proposal: SkillProposal) -> None:
    source = proposal.source
    checks = (
        (bool(_PROPOSAL_ID_RE.fullmatch(proposal.proposal_id)), "proposal_id"),
        (proposal.proposal_id == skill_proposal_id(source.candidate_id, source.content_hash), "proposal_id_binding"),
        (proposal.status in PROPOSAL_STATUSES, "status"),
        (proposal.trigger == SKILL_PROPOSAL_TRIGGER, "trigger"),
        (source.candidate_id.startswith("memory-candidate-"), "source.candidate_id"),
        (bool(_SHA256_RE.fullmatch(source.content_hash)), "source.content_hash"),
        (bool(source.task_ids) and bool(source.run_ids), "source.provenance"),
        (bool(_SKILL_NAME_RE.fullmatch(proposal.target.skill_name)), "target.skill_name"),
        (proposal.target.skill_name == lesson_skill_name(source.content_hash), "target.binding"),
        (proposal.target.before == "absent", "target.before"),
        (bool(_SHA256_RE.fullmatch(proposal.draft.sha256)), "draft.sha256"),
    )
    failed = [name for ok, name in checks if not ok]
    if failed:
        raise ValueError("invalid skill proposal field: " + ",".join(failed))


# LLM: 统一 UTC ISO 时间，只作展示与排序，不参与状态机判断。
# 函数用途: 返回当前 UTC 时间字符串。
def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


__all__ = [
    "CODE_COMMITTED",
    "CODE_CORRUPT",
    "CODE_DRAFT_INVALID",
    "CODE_DRAFT_MISMATCH",
    "CODE_GUARD_BLOCKED",
    "CODE_INSTALL_FAILED",
    "CODE_INVALID_ID",
    "CODE_NOT_FOUND",
    "CODE_NOT_PENDING",
    "CODE_RECORD_WRITE_FAILED",
    "CODE_REJECTED",
    "CODE_REVISION_MISMATCH",
    "CODE_SOURCE_CHANGED",
    "CODE_SOURCE_INACTIVE",
    "CODE_SOURCE_MISSING",
    "CODE_SOURCE_REDACTED",
    "CODE_SOURCE_UNREADABLE",
    "CODE_TARGET_EXISTS",
    "PROPOSAL_COMMITTED",
    "PROPOSAL_PENDING",
    "PROPOSAL_REJECTED",
    "PROPOSAL_STATUSES",
    "SKILL_PROPOSAL_SCHEMA_VERSION",
    "SKILL_PROPOSAL_TRIGGER",
    "SkillProposal",
    "SkillProposalDraft",
    "SkillProposalError",
    "SkillProposalOutcome",
    "SkillProposalService",
    "SkillProposalSource",
    "SkillProposalTarget",
    "build_lesson_proposal",
    "lesson_candidate_eligible",
    "lesson_carrier",
    "lesson_skill_name",
    "render_lesson_draft",
    "render_skill_markdown",
    "skill_proposal_id",
]
