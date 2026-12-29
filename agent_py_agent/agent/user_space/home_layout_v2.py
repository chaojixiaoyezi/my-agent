"""v2 Home 初始化目录与种子清单。"""

# LLM: 插件权威沿 owner data，不新增自动启用种子，已移除旧目录不可恢复。
# 模块用途: 生成 owner v2 目录与首次初始化种子清单，保留路径投影入口。

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..common.home_paths import home_paths, owner_root_path_fields, v2_home_path_fields
from ..common.json_io import _private_parent, _same_stage
from ..common.nofollow_fs import NoFollowPathError, publish_exclusive
from .owner_policy_seed_payloads import (
    default_memory_policy_payload,
    default_permissions_payload,
    default_quota_payload,
    default_retention_payload,
    default_skill_policy_payload,
    default_tool_policy_payload,
)
from .persona_templates import (
    AGENTS_TEMPLATE,
    SOUL_TEMPLATE,
    USER_TEMPLATE,
    persona_templates_for_owner,
)

HOME_SCHEMA_VERSION = "my-agent-home.v2"


def v2_home_directories(paths: Any) -> tuple[Path, ...]:
    return (
        *_shared_directories(paths),
        *_owner_directories(paths),
        *_identity_directories(paths),
        *_system_directories(paths),
    )


def _shared_directories(paths: Any) -> tuple[Path, ...]:
    return (
        paths.shared_builtin_dir,
        paths.shared_skills_dir,
        paths.shared_role_templates_dir,
        paths.shared_policy_templates_dir,
        paths.shared_scripts_dir,
        paths.shared_indexes_dir,
    )


# LLM: The directory list contains only canonical v2 authorities and required runtime roots, including Curator runs.
# 函数用途: 返回初始化时必须创建的 owner 目录集合。
def _owner_directories(paths: Any) -> tuple[Path, ...]:
    return (
        paths.local_owners_dir,
        paths.owner_home_dir,
        paths.owner_sessions_dir,
        paths.owner_memory_daily_dir,
        paths.owner_memory_lessons_dir,
        paths.owner_memory_routing_dir,
        paths.owner_memory_long_term_dir,
        paths.owner_memory_curator_runs_dir,
        paths.owner_tasks_dir,
        paths.owner_runs_dir,
        paths.owner_agents_dir,
        paths.owner_compact_dir / "conversations",
        paths.owner_workspace_dir,
        paths.owner_artifacts_dir,
        paths.owner_audit_dir,
        paths.owner_data_dir,
        paths.owner_artifact_backups_dir,
        paths.owner_scheduler_dir,
        paths.owner_logs_dir,
        paths.owner_cache_dir,
        paths.owner_tmp_dir,
        paths.owner_trash_dir,
        paths.owner_capability_requests_dir,
        paths.owner_temporary_grants_dir,
        paths.owner_home_dir / "skills" / ".drafts",
        paths.owner_home_dir / "skills" / ".archive",
        paths.owner_home_dir / "role_templates",
    )


def _identity_directories(paths: Any) -> tuple[Path, ...]:
    return (
        paths.identity_dir,
        paths.canonical_users_dir,
        paths.provider_identity_dir,
        paths.global_index_dir,
    )


def _system_directories(paths: Any) -> tuple[Path, ...]:
    return (
        paths.system_config_dir,
        paths.system_audit_dir,
        paths.system_metrics_dir,
        paths.system_doctor_dir,
        paths.system_backups_dir,
    )


def _seed_from_template(template_path: Path, default: str) -> str:
    """owner 文件从根级"种子模板"复制内容;模板不存在或为空则用 default 兜底。"""
    try:
        text = Path(template_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return default
    return text if text.strip() else default


# LLM: memory.md / memory-hot.md 的种子只有这一处权威：根级模板非空就复制，否则用 home_memory_seeds 的正式默认导航文本
#   （与 Memory 迁移判定"当前/旧导航"用的默认文本相同，避免新 owner 的种子被迁移误当旧正文）。修改时同步 memory_store/migration.py。
# 函数用途: 返回新 owner 的 memory.md 与 memory-hot.md 初始内容。
def owner_navigation_seeds(paths: Any) -> tuple[str, str]:
    from .home_memory_seeds import default_memory_hot_md, default_memory_md

    return (
        _seed_from_template(paths.memory_md, default_memory_md()),
        _seed_from_template(paths.memory_hot_md, default_memory_hot_md()),
    )


def owner_memory_navigation(md: Path, hot: Path) -> tuple[tuple[Path, str], ...]:
    # Scoped owners must start with the same public v2 navigation that migration
    # would otherwise install. Do not seed another owner from a private template.
    from .home_memory_seeds import default_memory_hot_md, default_memory_md

    return ((md, default_memory_md()), (hot, default_memory_hot_md()))


def restore_owner_memory_seed(root: Path, owner: Path, path: Path) -> bool:
    """仅恢复缺失的规范导航或策略种子，不接受子进程正文，已有内容永不覆盖。"""
    if owner.resolve(strict=True) != owner or not owner.is_relative_to(root / "owners"):
        raise ValueError("用户目录与规范路径不符")
    paths = owner_root_path_fields(owner)
    if path == paths["owner_memory_policy_json"]:
        seed = json.dumps(default_memory_policy_payload(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    else:
        md, hot = paths["owner_memory_md"], paths["owner_memory_hot_md"]
        if path not in (md, hot):
            raise ValueError("仅恢复记忆导航和策略文件")
        layout = home_paths(root)
        if owner == layout.owner_home_dir:
            navigation, hot_navigation = owner_navigation_seeds(layout)
            seed = hot_navigation if path == hot else navigation
        else:
            seed = dict(owner_memory_navigation(md, hot))[path]
    return publish_owner_seed(path, seed.encode("utf-8"))


def publish_owner_seed(path: Path, content: bytes) -> bool:
    """同目录完整写入、刷盘后原子发布；并发创建者先发布则放弃，绝不截短已有文件。"""
    with _private_parent(path) as parent:
        return publish_owner_seed_at(parent, path, content)


def publish_owner_seed_at(parent: int | None, path: Path, content: bytes) -> bool:
    """同批文件沿用初始化者已打开的父目录，发布成功后临时名已消失。"""
    stage = path.with_name(f".{path.name}.{secrets.token_hex(16)}.seed")
    temporary = stage if parent is None else stage.name
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
    original = None
    try:
        try:
            original = os.fstat(descriptor)
            view = memoryview(content)
            while view:
                count = os.write(descriptor, view)
                if not count:
                    raise OSError(f"种子文件写入不完整，未发布：{path}")
                view = view[count:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if not _same_stage(parent, stage, original):
            raise NoFollowPathError(f"种子文件暂存名已变化，未发布：{path}")
        try:
            publish_exclusive(temporary, path if parent is None else path.name, directory=parent)
            original = None
        except FileExistsError:  # absent: 本次没有创建种子，保留先发布的文件。
            return False
        return True
    finally:
        if original is not None and _same_stage(parent, stage, original):
            os.unlink(temporary, dir_fd=parent)


def _owner_persona_seed(template_path: Path, default: str, owner_kind: object, index: int) -> str:
    """Keep administrator templates, but adapt the untouched built-in seed for groups."""

    seeded = _seed_from_template(template_path, default)
    if str(owner_kind or "").strip().lower() != "group" or seeded != default:
        return seeded
    return persona_templates_for_owner("group")[index]


# LLM: Seeds create empty Candidate/ops/long-term files; no legacy store, lesson body, or memory mirror is generated.
# 函数用途: 返回新 owner 首次写入的文本文件与安全初始内容。
def v2_seed_files(paths: Any) -> tuple[tuple[Path, str], ...]:
    # owner 的人格/记忆从根级"种子模板"复制(管理员可在根级 SOUL.md/USER.md 等预设默认,
    # 新 owner 初始化时继承一份、之后各自改自己的;根级模板为空则用下方兜底文案)。
    return (
        (
            paths.owner_soul_md,
            _owner_persona_seed(paths.soul_md, SOUL_TEMPLATE, paths.owner_kind, 0),
        ),
        (
            paths.owner_user_md,
            _owner_persona_seed(paths.user_md, USER_TEMPLATE, paths.owner_kind, 1),
        ),
        (
            paths.owner_agents_md,
            _owner_persona_seed(paths.agents_md, AGENTS_TEMPLATE, paths.owner_kind, 2),
        ),
        (paths.owner_memory_md, owner_navigation_seeds(paths)[0]),
        (paths.owner_memory_hot_md, owner_navigation_seeds(paths)[1]),
        (paths.owner_memory_routing_index_md, "# Owner Memory Routing Index\n\n"),
        (paths.owner_memory_candidates_jsonl, ""),
        (paths.owner_memory_ops_jsonl, ""),
        (paths.owner_memory_long_term_jsonl, ""),
        (paths.shared_indexes_skills_jsonl, ""),
        (paths.shared_indexes_role_templates_jsonl, ""),
        (paths.linked_identities_jsonl, ""),
        (paths.global_index_owners_jsonl, ""),
        (paths.global_index_active_tasks_jsonl, ""),
        (paths.global_index_active_runs_jsonl, ""),
        (paths.global_index_active_agents_jsonl, ""),
        (paths.owner_audit_log_jsonl, ""),
    )


def v2_seed_jsons(paths: Any) -> tuple[tuple[Path, dict[str, object]], ...]:
    return (
        (paths.system_schema_version_json, _schema_version_payload()),
        (paths.owner_permissions_json, default_permissions_payload()),
        (paths.owner_quota_json, default_quota_payload()),
        (paths.owner_retention_json, default_retention_payload()),
        (paths.owner_memory_policy_json, default_memory_policy_payload()),
        (paths.owner_skill_policy_json, default_skill_policy_payload()),
        (paths.owner_tool_policy_json, default_tool_policy_payload()),
    )


def owner_retention_view(owner_root: Path) -> SimpleNamespace:
    """从可信 owner 根读取路径布局，供只读引用扫描使用。"""
    return SimpleNamespace(**owner_root_path_fields(owner_root))


def _schema_version_payload() -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": HOME_SCHEMA_VERSION,
        "created_at": now,
        "updated_at": now,
        "read_version": HOME_SCHEMA_VERSION,
        "writer_version": HOME_SCHEMA_VERSION,
    }


__all__ = [
    "owner_navigation_seeds", "owner_retention_view",
    "v2_home_directories", "v2_home_path_fields", "v2_seed_files", "v2_seed_jsons",
]
