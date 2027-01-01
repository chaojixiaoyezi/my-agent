"""只读投影部署数据根和 owner 数据路径。"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..path_access_policy import TASK_ROOT_LAYOUT, is_real_path, real_path
from .step_looks import step_real_directory


# LLM: 每项 owner 持久权威有明确路径字段；插件与自学习 Skill 提案位于原受保护 data 内，调用方不能从包或用户正文重建地址。
# 类用途: 保存 my-agent 根目录和当前 owner 的全部规范文件/目录路径。
@dataclass(frozen=True)
class MyAgentHomePaths:
    root: Path
    templates_dir: Path
    soul_md: Path
    user_md: Path
    agents_md: Path
    memory_md: Path
    memory_hot_md: Path
    config_dir: Path
    scripts_dir: Path
    workspace_dir: Path
    workspace_tasks_dir: Path
    data_dir: Path
    providers_dir: Path
    memory_archive_dir: Path
    skills_dir: Path
    tools_dir: Path
    role_templates_dir: Path
    logs_dir: Path
    cache_dir: Path
    tmp_dir: Path
    # admin 级临时授权目录(my-agent home 根下,在所有 owner home 的上级、不属于任何 owner home、
    # 也不在 workspace_roots)。owner-scoped(降权)agent 写不到它(write_file 触发 ①归一被重定向、
    # run_command 经 bwrap 根视图无此 mount、PathAccessPolicy owner 墙直接拦),只有框架启动时读取判
    # bypass、以及真人 admin(真实文件权限)写授权不受 owner 墙限制 → 堵 bypass 自授权漏洞(F11④)。
    admin_grants_dir: Path
    shared_dir: Path
    shared_builtin_dir: Path
    shared_skills_dir: Path
    shared_optional_skills_dir: Path
    shared_role_templates_dir: Path
    shared_policy_templates_dir: Path
    shared_scripts_dir: Path
    shared_indexes_dir: Path
    shared_indexes_skills_jsonl: Path
    shared_indexes_role_templates_jsonl: Path
    owners_dir: Path
    local_owners_dir: Path
    owner_home_dir: Path
    owner_soul_md: Path
    owner_user_md: Path
    owner_agents_md: Path
    owner_memory_md: Path
    owner_memory_hot_md: Path
    owner_permissions_json: Path
    owner_quota_json: Path
    owner_retention_json: Path
    owner_memory_policy_json: Path
    owner_skill_policy_json: Path
    owner_tool_policy_json: Path
    owner_sessions_dir: Path
    owner_memory_dir: Path
    owner_memory_daily_dir: Path
    owner_memory_lessons_dir: Path
    owner_memory_routing_dir: Path
    owner_memory_routing_index_md: Path
    owner_memory_candidates_jsonl: Path
    owner_memory_ops_jsonl: Path
    owner_memory_long_term_dir: Path
    owner_memory_long_term_jsonl: Path
    owner_memory_curator_dir: Path
    owner_memory_curator_state_json: Path
    owner_memory_curator_runs_dir: Path
    owner_tasks_dir: Path
    owner_runs_dir: Path
    owner_agents_dir: Path
    owner_compact_dir: Path
    owner_workspace_dir: Path
    owner_artifacts_dir: Path
    owner_audit_dir: Path
    owner_data_dir: Path
    owner_plugins_dir: Path
    owner_artifact_backups_dir: Path
    owner_skill_proposals_dir: Path
    owner_skill_learning_dir: Path
    owner_decision_outcomes_jsonl: Path
    owner_decision_reach_counts_json: Path
    owner_context_calibration_json: Path
    owner_scheduler_dir: Path
    owner_scheduler_store_json: Path
    owner_scheduler_history_jsonl: Path
    owner_logs_dir: Path
    owner_cache_dir: Path
    owner_tmp_dir: Path
    owner_trash_dir: Path
    owner_capability_requests_dir: Path
    owner_temporary_grants_dir: Path
    owner_audit_log_jsonl: Path
    identity_dir: Path
    canonical_users_dir: Path
    linked_identities_jsonl: Path
    provider_identity_dir: Path
    global_index_dir: Path
    global_index_owners_jsonl: Path
    global_index_active_tasks_jsonl: Path
    global_index_active_runs_jsonl: Path
    global_index_active_agents_jsonl: Path
    system_dir: Path
    system_schema_version_json: Path
    system_config_dir: Path
    system_audit_dir: Path
    system_metrics_dir: Path
    system_doctor_dir: Path
    system_backups_dir: Path
    owner_provider: str = ""
    owner_kind: str = ""
    owner_id: str = ""


def resolve_my_agent_home(value: str | Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    source = env if env is not None else os.environ
    env_value = source.get("MY_AGENT_HOME")
    raw = value if value is not None else env_value if env_value else "~/.my-agent"
    return step_real_directory(Path(raw).expanduser())


def home_paths(root: str | Path | None = None) -> MyAgentHomePaths:
    home = resolve_my_agent_home(root)
    return MyAgentHomePaths(
        root=home,
        **_root_home_path_fields(home),
        **v2_home_path_fields(home),
    )


def _root_home_path_fields(home: Path) -> dict[str, Path]:
    workspace_dir = home / "workspace"
    templates_dir = home / "templates"
    return {
        # 种子模板收进 templates/,不散落在 home 根目录(对齐 参考实现 的干净根)
        "templates_dir": templates_dir,
        "soul_md": templates_dir / "SOUL.md",
        "user_md": templates_dir / "USER.md",
        "agents_md": templates_dir / "AGENTS.md",
        "memory_md": templates_dir / "memory.md",
        "memory_hot_md": templates_dir / "memory-hot.md",
        "config_dir": home / "config",
        "scripts_dir": home / "scripts",
        "workspace_dir": workspace_dir,
        "workspace_tasks_dir": workspace_dir / "tasks",
        "data_dir": home / "data",
        "providers_dir": home / "providers",
        "memory_archive_dir": home / "memory_archive",
        "skills_dir": home / "skills",
        "tools_dir": home / "tools",
        "role_templates_dir": home / "role_templates",
        "logs_dir": home / "logs",
        "cache_dir": home / "cache",
        "tmp_dir": home / "tmp",
        "admin_grants_dir": home / "admin_grants",
    }


def v2_home_path_fields(home: Path) -> dict[str, Path]:
    return {
        **_shared_path_fields(home),
        **_owner_path_fields(home),
        **_identity_path_fields(home),
        **_global_index_path_fields(home),
        **_system_path_fields(home),
    }


def _shared_path_fields(home: Path) -> dict[str, Path]:
    shared_dir = home / "shared"
    shared_indexes_dir = shared_dir / "indexes"
    return {
        "shared_dir": shared_dir,
        "shared_builtin_dir": shared_dir / "builtin",
        "shared_skills_dir": shared_dir / "skills",
        "shared_optional_skills_dir": shared_dir / "optional_skills",
        "shared_role_templates_dir": shared_dir / "role_templates",
        "shared_policy_templates_dir": shared_dir / "policy_templates",
        "shared_scripts_dir": shared_dir / "scripts",
        "shared_indexes_dir": shared_indexes_dir,
        "shared_indexes_skills_jsonl": shared_indexes_dir / "skills.jsonl",
        "shared_indexes_role_templates_jsonl": shared_indexes_dir / "role_templates.jsonl",
    }


def _owner_path_fields(home: Path) -> dict[str, Path]:
    owners_dir = home / "owners"
    return {
        "owners_dir": owners_dir,
        "local_owners_dir": owners_dir / "local",
        **owner_root_path_fields(owners_dir / "local" / "main"),
    }


def owner_root_path_fields(owner_home_dir: Path) -> dict[str, Path]:
    """从已核验的 owner 根投影路径字段。"""
    return {
        "owner_home_dir": owner_home_dir,
        "owner_soul_md": owner_home_dir / "SOUL.md",
        "owner_user_md": owner_home_dir / "USER.md",
        "owner_agents_md": owner_home_dir / "AGENTS.md",
        "owner_memory_md": owner_home_dir / "memory.md",
        "owner_memory_hot_md": owner_home_dir / "memory-hot.md",
        "owner_permissions_json": owner_home_dir / "permissions.json",
        "owner_quota_json": owner_home_dir / "quota.json",
        "owner_retention_json": owner_home_dir / "retention.json",
        "owner_memory_policy_json": owner_home_dir / "memory_policy.json",
        "owner_skill_policy_json": owner_home_dir / "skill_policy.json",
        "owner_tool_policy_json": owner_home_dir / "tool_policy.json",
        "owner_sessions_dir": owner_home_dir / "sessions",
        **_owner_memory_path_fields(owner_home_dir / "memory"),
        **_owner_workspace_path_fields(owner_home_dir),
    }


# LLM: This mapping is the sole owner Memory layout contract consumed by HomePaths and composition root wiring.
# 函数用途: 返回 Candidate、Daily、long-term、lesson、routing 与 Curator 的规范路径字段。
def _owner_memory_path_fields(owner_memory_dir: Path) -> dict[str, Path]:
    return {
        "owner_memory_dir": owner_memory_dir,
        "owner_memory_daily_dir": owner_memory_dir / "daily",
        "owner_memory_lessons_dir": owner_memory_dir / "lessons",
        "owner_memory_routing_dir": owner_memory_dir / "routing",
        "owner_memory_routing_index_md": owner_memory_dir / "routing" / "INDEX.md",
        "owner_memory_candidates_jsonl": owner_memory_dir / "candidates.jsonl",
        "owner_memory_ops_jsonl": owner_memory_dir / "ops.jsonl",
        "owner_memory_long_term_dir": owner_memory_dir / "long_term",
        "owner_memory_long_term_jsonl": owner_memory_dir / "long_term" / "memory.jsonl",
        "owner_memory_curator_dir": owner_memory_dir / "curator",
        "owner_memory_curator_state_json": owner_memory_dir / "curator" / "state.json",
        "owner_memory_curator_runs_dir": owner_memory_dir / "curator" / "runs",
    }


# LLM: 与 owner_resolver 的可信 owner 投影保持同一布局；这里只声明路径，不创建插件目录或安装状态。
#   自学习 Skill 提案目录只在首次生成提案时创建，且名字不能是 Curator 迁移会清理的 learning_drafts。
# 函数用途: 生成 owner 工作与控制数据的规范位置，插件不会随业务工作区变化迁移。
def _owner_workspace_path_fields(owner_home_dir: Path) -> dict[str, Path]:
    owner_data_dir = owner_home_dir / "data"
    scheduler_dir = owner_data_dir / "scheduler"
    return {
        "owner_tasks_dir": owner_home_dir / "tasks",
        "owner_runs_dir": owner_home_dir / "runs",
        "owner_agents_dir": owner_home_dir / "agents",
        "owner_compact_dir": owner_home_dir / "compact",
        "owner_workspace_dir": owner_home_dir / "workspace",
        "owner_artifacts_dir": owner_home_dir / "artifacts",
        "owner_audit_dir": owner_home_dir / "audit",
        "owner_data_dir": owner_data_dir,
        "owner_plugins_dir": owner_data_dir / "plugins",
        "owner_artifact_backups_dir": owner_data_dir / "artifact_backups",
        "owner_skill_proposals_dir": owner_data_dir / "skill_proposals",
        "owner_skill_learning_dir": owner_data_dir / "skill_learning",
        "owner_decision_outcomes_jsonl": owner_data_dir / "decision" / "outcomes.jsonl",
        "owner_decision_reach_counts_json": owner_data_dir / "decision" / "reach_counts.json",
        # 上下文校准比值缓存（按分词身份，只有数字）：context_calibration_carry 唯一读写。
        "owner_context_calibration_json": owner_data_dir / "context" / "calibration.json",
        "owner_scheduler_dir": scheduler_dir,
        "owner_scheduler_store_json": scheduler_dir / "store.json",
        "owner_scheduler_history_jsonl": scheduler_dir / "history.jsonl",
        "owner_logs_dir": owner_home_dir / "logs",
        "owner_cache_dir": owner_home_dir / "cache",
        "owner_tmp_dir": owner_home_dir / "tmp",
        "owner_trash_dir": owner_home_dir / "trash",
        "owner_capability_requests_dir": owner_home_dir / "capability_requests",
        "owner_temporary_grants_dir": owner_home_dir / "temporary_grants",
        "owner_audit_log_jsonl": owner_home_dir / "audit_log.jsonl",
    }


def _identity_path_fields(home: Path) -> dict[str, Path]:
    identity_dir = home / "identity"
    return {
        "identity_dir": identity_dir,
        "canonical_users_dir": identity_dir / "canonical_users",
        "linked_identities_jsonl": identity_dir / "linked_identities.jsonl",
        "provider_identity_dir": identity_dir / "provider_identity",
    }


def _global_index_path_fields(home: Path) -> dict[str, Path]:
    global_index_dir = home / "global_index"
    return {
        "global_index_dir": global_index_dir,
        "global_index_owners_jsonl": global_index_dir / "owners.jsonl",
        "global_index_active_tasks_jsonl": global_index_dir / "active_tasks.jsonl",
        "global_index_active_runs_jsonl": global_index_dir / "active_runs.jsonl",
        "global_index_active_agents_jsonl": global_index_dir / "active_agents.jsonl",
    }


def _system_path_fields(home: Path) -> dict[str, Path]:
    system_dir = home / "system"
    return {
        "system_dir": system_dir,
        "system_schema_version_json": system_dir / "schema_version.json",
        "system_config_dir": system_dir / "config",
        "system_audit_dir": system_dir / "audit",
        "system_metrics_dir": system_dir / "metrics",
        "system_doctor_dir": system_dir / "doctor",
        "system_backups_dir": system_dir / "backups",
    }


# measured: 01-01 主人定的 90 天。线上 80 天长到 100 多 GB，定 180 天要占满大半块盘。只管没改过保留天数（默认 365）的人，改过的照他的，0 是一直留着。
UNUSED_TASK_DAYS = 90
# 收走的任务文件夹先放在 tasks、runs 各自的这个目录下，里面按收走的日期分。
UNUSED_TRASH = "unused-trash"


# LLM: 新目录由运行归档建立，记账按编号反查；两处必须用同一条算法，所以只写在这里。
# 函数用途: 由运行身份算出它在 runs/<日期>/ 下的目录名，不含任何可读的用户文字。
def owner_run_storage_key(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def sandbox_tmp_parts(work: Path, *, task: bool) -> tuple[str, ...]:
    """任务内传相对任务根的位置，挂载和收口共用。任务外的共享工作区按绝对路径在本人缓存中分开。"""
    if task and work == Path("work"):
        key = "work"
    elif task and work == Path("."):
        key = "root"
    else:
        key = hashlib.sha256(os.fsencode(work)).hexdigest()
    return ("tmp" if task else "cache", ".sandbox-tmp", key)


def resolved_work_paths(owner_home: str | Path, task_path: str | Path) -> tuple[Path, Path]:
    """发布和回收也用这里，须现查。完整目录已证实无链接时，其祖先无需另查。"""
    owner, path = Path(owner_home).expanduser(), Path(task_path).expanduser()
    if path.is_relative_to(owner) and is_real_path(path, strict=True):
        return owner, path
    return real_path(owner), real_path(path)


def canonical_task_root(owner_home: str | Path, task_path: str | Path) -> tuple[Path, Path] | None:
    owner, path = resolved_work_paths(owner_home, task_path)
    for name, depth in TASK_ROOT_LAYOUT:
        root = owner / name
        if path.is_relative_to(root) and len(path.parts) == len(root.parts) + depth:
            return root, path
    return None
