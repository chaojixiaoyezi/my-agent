# LLM: owner 身份与路径沿同一 v2 布局解析，插件安装不能自行指定归属；纯解析不创建文件或初始化 Agent。
# 模块用途: 解析各用户规范目录；显式初始化时从规范根私有创建目录/种子，拒子链接，不给W补建权限。
from __future__ import annotations

import contextlib
import json
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..common.json_io import (
    _read_raw_file_bytes,
    private_directory,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import ensure_private_dir
from ..common.path_segments import safe_path_segment
from ..io.verified_read_cache import resolve_directory_cached
from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS
from .home_layout import MyAgentHomePaths, _write_seed_file, reset_damaged_quota
from .home_layout_v2 import owner_memory_navigation, publish_owner_seed_at
from .owner_policy_seed_payloads import (
    default_memory_policy_payload,
    default_permissions_payload,
    default_quota_payload,
    default_retention_payload,
    default_skill_policy_payload,
    default_tool_policy_payload,
)
from .persona_templates import (
    SOUL_TEMPLATE,
    USER_TEMPLATE,
    persona_templates_for_owner,
)


# LLM: 普通local/user与管理员local/main分离；身份仅决定规范路径，本类型不认证或物化目录。
# 类用途: 表示本地或通道用户的稳定归属，禁止普通用户认领管理员编号。
@dataclass(frozen=True)
class OwnerIdentity:
    provider: str
    owner_kind: str
    owner_id: str

    @classmethod
    def local_main(cls) -> OwnerIdentity:
        return cls(provider="local", owner_kind="main", owner_id="main")

    # LLM: 与LocalUserStore共用owners/local布局，保留main只给管理员；纯构造不写文件。
    # 函数用途: 生成普通本地用户的规范身份。
    @classmethod
    def local_user(cls, user_id: str) -> OwnerIdentity:
        uid = safe_path_segment(user_id)
        if uid == "main":
            raise ValueError("local/main is reserved for admin owner")
        return cls(provider="local", owner_kind="user", owner_id=uid)

    @classmethod
    def provider_user(cls, provider: str, owner_id: str) -> OwnerIdentity:
        return cls(provider=safe_path_segment(provider), owner_kind="user", owner_id=safe_path_segment(owner_id))

    @classmethod
    def provider_group(cls, provider: str, owner_id: str) -> OwnerIdentity:
        return cls(provider=safe_path_segment(provider), owner_kind="group", owner_id=safe_path_segment(owner_id))


# LLM: 每个 owner 权威位置显式保存；插件目录与自学习 Skill 提案目录归 data，不能由工作目录、权限模式或包字段改变。
# 类用途: 给宿主提供同一用户的规范路径，纯解析结果本身不授予操作权限。
@dataclass(frozen=True)
class OwnerHomeResult:
    root: Path
    identity: OwnerIdentity
    owner_id: str
    home_dir: Path
    agents_md: Path
    soul_md: Path
    user_md: Path
    memory_md: Path
    memory_hot_md: Path
    permissions_json: Path
    quota_json: Path
    retention_json: Path
    memory_policy_json: Path
    skill_policy_json: Path
    tool_policy_json: Path
    daily_memory_dir: Path
    lessons_memory_dir: Path
    routing_memory_dir: Path
    routing_index_md: Path
    memory_candidates_jsonl: Path
    memory_ops_jsonl: Path
    long_term_dir: Path
    long_term_jsonl: Path
    curator_dir: Path
    curator_state_json: Path
    curator_runs_dir: Path
    tasks_dir: Path
    runs_dir: Path
    agents_dir: Path
    compact_dir: Path
    workspace_dir: Path
    artifacts_dir: Path
    audit_dir: Path
    data_dir: Path
    plugins_dir: Path
    artifact_backups_dir: Path
    skill_proposals_dir: Path
    skill_learning_dir: Path
    decision_outcomes_jsonl: Path
    decision_reach_counts_json: Path
    context_calibration_json: Path
    scheduler_dir: Path
    scheduler_store_json: Path
    scheduler_history_jsonl: Path
    logs_dir: Path
    cache_dir: Path
    tmp_dir: Path
    trash_dir: Path
    capability_requests_dir: Path
    temporary_grants_dir: Path
    audit_log_jsonl: Path


@dataclass(frozen=True)
class OwnerHomeLocation:
    """同一规范路径解析的轻量结果；不装配业务路径，也不认证owner。"""

    root: Path
    identity: OwnerIdentity
    owner_home_dir: Path


# LLM: S4-5n2：宿主根经 resolve_directory_cached 规范化——输入仍解析到同一目录、缓存的规范路径（末级不跟随）打开后仍是
#   同一目录且内核真实路径不变才复用，否则照原样 Path.expanduser().resolve()；结果相同，每次 owner 解析不再逐级 lstat。
# 函数用途: 把宿主根解析为规范路径并定位指定 owner 的家目录，不创建目录、不认证 owner。
def resolve_owner_home_location(root: str | Path, identity: OwnerIdentity | None = None) -> OwnerHomeLocation:
    home = resolve_directory_cached(root)
    resolved = identity or OwnerIdentity.local_main()
    return OwnerHomeLocation(home, resolved, _owner_home_dir(home, resolved))


def resolve_owner_home(root: str | Path, identity: OwnerIdentity | None = None) -> OwnerHomeResult:
    location = resolve_owner_home_location(root, identity)
    return _owner_home_result(location.root, location.identity, location.owner_home_dir)


# LLM: 仅原C/默认owner物化者调用；规范根内子目录显式no-follow新建0700，种子排他0600，既有目录不chmod，不给W补建能力。
#   permissions.json 缺失时先渲染种子（外部来源读管理员网络默认模板），模板不可读即在创建任何目录之前失败关闭。
# 函数用途: 初始化可信owner的缺失目录与种子，拒绝受管子链接，不修改其它owner或用户工作区。
def ensure_owner_home(root: str | Path, identity: OwnerIdentity | None = None) -> OwnerHomeResult:
    result = resolve_owner_home(root, identity)
    permissions = None if result.permissions_json.exists() else _permissions_seed_payload(result)
    ensure_private_dir(result.root)
    for directory in _owner_directories(result):
        ensure_private_dir(directory, canonical_root=result.root)
    for path, content in _owner_seed_files(result):
        _write_seed_file(path, content, canonical_root=result.root)
    _upgrade_untouched_group_persona(result)
    _write_seed_jsons(result, permissions)
    if (result.identity.provider, result.identity.owner_kind) != ("local", "user"):
        # 受管本机用户的上限由管理员逐个设定，默认值会比它宽，坏了照旧拒绝写入，等管理员重设。
        reset_damaged_quota(result.quota_json)
    if permissions is None:
        _release_interrupted_seed_link(result.permissions_json)
    return result


# LLM: 只接受规范owner编号形状（local/<id>、providers/<p>/users|groups/<id>），逐段经原安全段校验；不接受路径或别名。
# 函数用途: 把完整owner编号解析为原owner身份，纯解析不读写文件。
def owner_identity_from_owner_id(owner_id: str) -> OwnerIdentity:
    parts = owner_id.split('/') if isinstance(owner_id, str) else []
    if len(parts) == 2 and parts[0] == 'local':
        return OwnerIdentity.local_main() if parts[1] == 'main' else OwnerIdentity.local_user(parts[1])
    if len(parts) == 4 and parts[0] == 'providers' and parts[2] in ('users', 'groups'):
        return (OwnerIdentity.provider_user if parts[2] == 'users' else OwnerIdentity.provider_group)(parts[1], parts[3])
    raise ValueError('owner_id 必须是 local/<id> 或 providers/<provider>/users|groups/<id>')


def canonical_owner_home_ref(root: Path, owner: Path) -> str:
    """Authenticate the canonical *shape* without creating or opening the owner."""
    identity = owner_identity_from_owner_id(owner.relative_to(root / "owners").as_posix())
    if _owner_home_dir(root, identity) != owner:
        raise ValueError("owner home is not canonical")
    return owner.relative_to(root).as_posix()


def owner_identity_from_config(config: Any) -> OwnerIdentity:
    provider = safe_path_segment(getattr(config, "my_agent_owner_provider", "local"))
    kind = safe_path_segment(getattr(config, "my_agent_owner_kind", "main"))
    owner_id = safe_path_segment(getattr(config, "my_agent_owner_id", "main"))
    if provider == "local" and kind == "main":
        return OwnerIdentity.local_main()
    if kind == "group":
        return OwnerIdentity.provider_group(provider, owner_id)
    return OwnerIdentity.provider_user(provider, owner_id)


# LLM: 替换所有 owner 作用域路径，不能沿用本地主用户的插件、会话、策略或 Skill 提案目录；不写入状态。
#   MyAgentHomePaths 新增 owner_* 路径必须在这里重设；test_gateway_per_user_scoping 按字段全集守卫，漏了就会失败。
# 函数用途: 将基础宿主路径投影到指定可信 owner，供冷用户管理入口直接使用。
def home_paths_with_owner(paths: MyAgentHomePaths, owner: OwnerHomeResult) -> MyAgentHomePaths:
    return replace(
        paths,
        owner_provider=owner.identity.provider,
        owner_kind=owner.identity.owner_kind,
        owner_id=owner.owner_id,
        owner_home_dir=owner.home_dir,
        # owner_sessions_dir 必须按 scoped owner 重设(OwnerHomeResult 没有 sessions_dir 字段,曾被漏掉→
        # 所有用户的会话落到 base owner 的 sessions,跨用户会话泄露)。按 home_dir/sessions 派生,与 base 布局一致。
        owner_sessions_dir=owner.home_dir / "sessions",
        owner_soul_md=owner.soul_md,
        owner_user_md=owner.user_md,
        owner_agents_md=owner.agents_md,
        owner_memory_md=owner.memory_md,
        owner_memory_hot_md=owner.memory_hot_md,
        owner_memory_dir=owner.home_dir / "memory",
        owner_permissions_json=owner.permissions_json,
        owner_quota_json=owner.quota_json,
        owner_retention_json=owner.retention_json,
        owner_memory_policy_json=owner.memory_policy_json,
        owner_skill_policy_json=owner.skill_policy_json,
        owner_tool_policy_json=owner.tool_policy_json,
        owner_memory_daily_dir=owner.daily_memory_dir,
        owner_memory_lessons_dir=owner.lessons_memory_dir,
        owner_memory_routing_dir=owner.routing_memory_dir,
        owner_memory_routing_index_md=owner.routing_index_md,
        owner_memory_candidates_jsonl=owner.memory_candidates_jsonl,
        owner_memory_ops_jsonl=owner.memory_ops_jsonl,
        owner_memory_long_term_dir=owner.long_term_dir,
        owner_memory_long_term_jsonl=owner.long_term_jsonl,
        owner_memory_curator_dir=owner.curator_dir,
        owner_memory_curator_state_json=owner.curator_state_json,
        owner_memory_curator_runs_dir=owner.curator_runs_dir,
        owner_tasks_dir=owner.tasks_dir,
        owner_runs_dir=owner.runs_dir,
        owner_agents_dir=owner.agents_dir,
        owner_compact_dir=owner.compact_dir,
        owner_workspace_dir=owner.workspace_dir,
        owner_artifacts_dir=owner.artifacts_dir,
        owner_audit_dir=owner.audit_dir,
        owner_data_dir=owner.data_dir,
        owner_plugins_dir=owner.plugins_dir,
        owner_artifact_backups_dir=owner.artifact_backups_dir,
        owner_skill_proposals_dir=owner.skill_proposals_dir,
        owner_skill_learning_dir=owner.skill_learning_dir,
        owner_decision_outcomes_jsonl=owner.decision_outcomes_jsonl,
        owner_decision_reach_counts_json=owner.decision_reach_counts_json,
        owner_context_calibration_json=owner.context_calibration_json,
        owner_scheduler_dir=owner.scheduler_dir,
        owner_scheduler_store_json=owner.scheduler_store_json,
        owner_scheduler_history_jsonl=owner.scheduler_history_jsonl,
        owner_logs_dir=owner.logs_dir,
        owner_cache_dir=owner.cache_dir,
        owner_tmp_dir=owner.tmp_dir,
        owner_trash_dir=owner.trash_dir,
        owner_capability_requests_dir=owner.capability_requests_dir,
        owner_temporary_grants_dir=owner.temporary_grants_dir,
        owner_audit_log_jsonl=owner.audit_log_jsonl,
    )


# LLM: local/user必须与账号库共享同一物理目录；手工构造的main/user也必须拒绝，不初始化home。
# 函数用途: 按规范身份选择唯一用户空间路径。
def _owner_home_dir(root: Path, identity: OwnerIdentity) -> Path:
    return _owner_home_in(root / "owners", identity)


def _owner_home_in(owners: Path, identity: OwnerIdentity) -> Path:
    """只拼接规范布局；发现器已拿到 owners 目录，不从其父目录重新猜测目录名。"""
    if identity.provider == "local" and identity.owner_kind == "main":
        return owners / "local" / "main"
    if identity.provider == "local" and identity.owner_kind == "user":
        return owners / "local" / OwnerIdentity.local_user(identity.owner_id).owner_id
    bucket = "users" if identity.owner_kind == "user" else "groups"
    return owners / "providers" / identity.provider / bucket / identity.owner_id


# LLM: 与 home_layout_v2 的本地主用户路径保持一致，新增权威字段须同步两侧及 owner 隔离测试；
#   skill_proposals_dir / skill_learning_dir / decision_outcomes_jsonl / decision_reach_counts_json /
#   context_calibration_json 只声明位置，不进入初始化目录清单，由首次生成提案、学习请求、决策结果记录、
#   到达计数合并或上下文校准比值写盘时创建。
# 函数用途: 从可信身份的 home 生成完整规范位置，不创建目录或加载用户状态。
def _owner_home_result(root: Path, identity: OwnerIdentity, home_dir: Path) -> OwnerHomeResult:
    memory = home_dir / "memory"
    data = home_dir / "data"
    scheduler = data / "scheduler"
    return OwnerHomeResult(
        root=root,
        identity=identity,
        owner_id=_owner_id(identity),
        home_dir=home_dir,
        agents_md=home_dir / "AGENTS.md",
        soul_md=home_dir / "SOUL.md",
        user_md=home_dir / "USER.md",
        memory_md=home_dir / "memory.md",
        memory_hot_md=home_dir / "memory-hot.md",
        permissions_json=home_dir / "permissions.json",
        quota_json=home_dir / "quota.json",
        retention_json=home_dir / "retention.json",
        memory_policy_json=home_dir / "memory_policy.json",
        skill_policy_json=home_dir / "skill_policy.json",
        tool_policy_json=home_dir / "tool_policy.json",
        daily_memory_dir=memory / "daily",
        lessons_memory_dir=memory / "lessons",
        routing_memory_dir=memory / "routing",
        routing_index_md=memory / "routing" / "INDEX.md",
        memory_candidates_jsonl=memory / "candidates.jsonl",
        memory_ops_jsonl=memory / "ops.jsonl",
        long_term_dir=memory / "long_term",
        long_term_jsonl=memory / "long_term" / "memory.jsonl",
        curator_dir=memory / "curator",
        curator_state_json=memory / "curator" / "state.json",
        curator_runs_dir=memory / "curator" / "runs",
        tasks_dir=home_dir / "tasks",
        runs_dir=home_dir / "runs",
        agents_dir=home_dir / "agents",
        compact_dir=home_dir / "compact",
        workspace_dir=home_dir / "workspace",
        artifacts_dir=home_dir / "artifacts",
        audit_dir=home_dir / "audit",
        data_dir=data,
        plugins_dir=data / "plugins",
        artifact_backups_dir=data / "artifact_backups",
        skill_proposals_dir=data / "skill_proposals",
        skill_learning_dir=data / "skill_learning",
        decision_outcomes_jsonl=data / "decision" / "outcomes.jsonl",
        decision_reach_counts_json=data / "decision" / "reach_counts.json",
        context_calibration_json=data / "context" / "calibration.json",
        scheduler_dir=scheduler,
        scheduler_store_json=scheduler / "store.json",
        scheduler_history_jsonl=scheduler / "history.jsonl",
        logs_dir=home_dir / "logs",
        cache_dir=home_dir / "cache",
        tmp_dir=home_dir / "tmp",
        trash_dir=home_dir / "trash",
        capability_requests_dir=home_dir / "capability_requests",
        temporary_grants_dir=home_dir / "temporary_grants",
        audit_log_jsonl=home_dir / "audit_log.jsonl",
    )


# LLM: ensure_owner_home 按这份清单建目录（副作用在调用方）。config/ 是 H3 宿主配置目录（capability_config.yaml 的唯一用户位置，
#   对模型工具只读）：提前建出来，Linux 命令沙箱才能把它挂成只读，模型命令不能抢先建目录再写（bwrap 只能挂已存在的路径）。
# 函数用途: 列出新建 owner home 的目录，提前建立私密交互保护挂载点，防止旧进程看到后来创建的密钥。
def _owner_directories(result: OwnerHomeResult) -> tuple[Path, ...]:
    return (
        result.home_dir,
        result.home_dir / "config",
        result.daily_memory_dir,
        result.lessons_memory_dir,
        result.routing_memory_dir,
        result.long_term_dir,
        result.curator_runs_dir,
        result.tasks_dir,
        result.runs_dir,
        result.agents_dir,
        result.compact_dir / "conversations",
        result.workspace_dir,
        result.artifacts_dir,
        result.audit_dir,
        result.data_dir,
        result.home_dir.joinpath(*PRIVATE_INTERACTIONS_OWNER_PARTS),
        result.artifact_backups_dir,
        result.scheduler_dir,
        result.logs_dir,
        result.cache_dir,
        result.tmp_dir,
        result.trash_dir,
        result.capability_requests_dir,
        result.temporary_grants_dir,
        result.home_dir / "skills" / ".drafts",
        result.home_dir / "tools" / ".drafts",
    )


def _owner_seed_files(result: OwnerHomeResult) -> tuple[tuple[Path, str], ...]:
    soul, user, agents = persona_templates_for_owner(result.identity.owner_kind)
    return (
        (result.soul_md, soul),
        (result.user_md, user),
        (result.agents_md, agents),
        *owner_memory_navigation(result.memory_md, result.memory_hot_md),
        (result.routing_index_md, "# Owner Memory Routing Index\n\n"),
        (result.memory_candidates_jsonl, ""),
        (result.memory_ops_jsonl, ""),
        (result.long_term_jsonl, ""),
    )


# LLM: 外部来源个人（providers/<p>/users/<id>）与其它非 local/main 身份的首次 network 块取管理员 external 模板（缺文档即
#   随包默认，逐字节等于旧种子）；外部群组（providers/<p>/groups/<id>）取 external_group 模板（未单独设置时沿用 external，
#   与改动前同值）；local 普通用户（local/<uid>）交给 reseeded_local_user_network_block：无账号登记取
#   external 模板，已启用账号与 LocalUserLifecycle 同口径（审计组最小权限、其余取本地模板），登记不可读/未启用按关网；
#   只有 local/main 保持原管理员种子。只在 permissions.json 缺失时调用，既有 owner 的权限文件从不重写。
# 函数用途: 渲染新 owner 首次 permissions.json 的内容。
def _permissions_seed_payload(result: OwnerHomeResult) -> dict[str, object]:
    payload = default_permissions_payload()
    identity = result.identity
    if identity.provider == "local" and identity.owner_kind == "main":
        return payload
    from .new_owner_network_defaults import (
        external_group_owner_network_block,
        external_owner_network_block,
        reseeded_local_user_network_block,
    )

    if identity.provider == "local" and identity.owner_kind == "user":
        payload["network"] = reseeded_local_user_network_block(result.root, identity.owner_id)
    elif identity.owner_kind == "group":
        payload["network"] = external_group_owner_network_block(result.root)
    else:
        payload["network"] = external_owner_network_block(result.root)
    return payload


def _owner_seed_jsons(result: OwnerHomeResult,
                      permissions: dict[str, object] | None) -> tuple[tuple[Path, dict[str, object]], ...]:
    seeds = () if permissions is None else ((result.permissions_json, permissions),)
    return seeds + (
        (result.quota_json, default_quota_payload()),
        (result.retention_json, default_retention_payload()),
        (result.memory_policy_json, default_memory_policy_payload()),
        (result.skill_policy_json, default_skill_policy_payload()),
        (result.tool_policy_json, default_tool_policy_payload()),
    )


# LLM: local/user编号不再落入providers/local，且不得产生冒充管理员的local/main。
# 函数用途: 返回与规范目录一致的公开owner编号。
def _owner_id(identity: OwnerIdentity) -> str:
    if identity.provider == "local" and identity.owner_kind == "main":
        return "local/main"
    if identity.provider == "local" and identity.owner_kind == "user":
        return f"local/{OwnerIdentity.local_user(identity.owner_id).owner_id}"
    bucket = "users" if identity.owner_kind == "user" else "groups"
    return f"providers/{identity.provider}/{bucket}/{identity.owner_id}"


def _upgrade_untouched_group_persona(result: OwnerHomeResult) -> None:
    """Replace only exact old built-in seeds for an existing group owner."""

    if result.identity.owner_kind != "group":
        return
    group_templates = persona_templates_for_owner("group")
    for path, old, new in zip(
        (result.soul_md, result.user_md),
        (SOUL_TEMPLATE, USER_TEMPLATE),
        group_templates[:2],
        strict=True,
    ):
        try:
            if _read_raw_file_bytes(path) == old.encode("utf-8"):
                write_private_text_file_atomic_unlocked(path, new)
        except (OSError, UnicodeDecodeError):
            continue


# LLM: 种子文件只在「不存在」时创建，绝不覆盖（mc4-3107：并发 append 如学习排除名单先建文件时放弃写入）。
#   先在同目录写完整私有临时文件并刷盘，再用 publish_exclusive 原子“仅在目标不存在时发布”：最终路径一出现即为完整 JSON，
#   写入/刷盘中途失败（如 ENOSPC）只留下自己的临时文件并清掉，下次初始化可重试，不会留下 0 字节或半截的最终文件。
# 函数用途: 不存在时原子发布种子 JSON（不覆盖既有文件）。
def _write_seed_jsons(result: OwnerHomeResult, permissions: dict[str, object] | None) -> None:
    missing = []
    for path, payload in _owner_seed_jsons(result, permissions):
        if path.exists():
            _release_interrupted_seed_link(path)
        else:
            missing.append((path, payload))
    if missing:
        with private_directory(result.home_dir) as parent:
            for path, payload in missing:
                content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                publish_owner_seed_at(parent, path, content.encode("utf-8"))


# LLM: 发布在 os.link 之后、删临时名之前被强杀时，最终文件多出一个同目录临时名（st_nlink==2），no-follow 读取方按
#   多链接拒绝且下次初始化见文件已存在不再重写。只在目标是普通文件且链接数>1 时扫描同目录 _write_seed_jsons 自己的
#   临时名（.<name>.*.seed），删掉与目标同 (st_dev, st_ino) 的普通文件；外部硬链接与其它名字不动，仍按原规则拒绝。
# 函数用途: 清理种子原子发布中断后残留的同 inode 临时名，恢复最终文件的单一链接。
def _release_interrupted_seed_link(path: Path) -> None:
    try:
        target = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(target.st_mode) or target.st_nlink < 2:
        return
    prefix = "." + path.name + "."
    with private_directory(path.parent) as parent, os.scandir(path.parent if parent is None else parent) as entries:
        for entry in entries:
            if not (entry.name.startswith(prefix) and entry.name.endswith(".seed")):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(entry.path, dir_fd=parent)


__all__ = [
    "OwnerHomeResult",
    "OwnerIdentity",
    "ensure_owner_home",
    "home_paths_with_owner",
    "owner_identity_from_config",
    "resolve_owner_home",
]
