"""my-agent Home 初始化与原公开路径入口。"""

# LLM: 共享初始化只由原默认/C消费，W existing-only入口独立，私有owner种子不能合并到全局拒门。
# 模块用途: 私有创建规范Home及种子；受管子目录no-follow，已有目录不chmod。

from __future__ import annotations

import errno
import json
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..common.home_paths import MyAgentHomePaths as MyAgentHomePaths
from ..common.home_paths import home_paths as home_paths
from ..common.home_paths import resolve_my_agent_home as resolve_my_agent_home
from ..common.json_io import _read_raw_file_bytes, read_private_text, write_private_json_file_atomic
from ..common.nofollow_fs import (
    create_private_file_beneath,
    ensure_private_dir,
    open_private_regular,
)
from ..common.step_looks import step_real_path
from ..common.value_parsing import decode_json_document
from .home_layout_v2 import v2_home_directories, v2_seed_files, v2_seed_jsons
from .home_memory_seeds import (
    default_memory_hot_md,
    default_memory_md,
    default_memory_route_index_md,
)
from .owner_policy_seed_payloads import default_quota_payload
from .persona_templates import AGENTS_TEMPLATE, SOUL_TEMPLATE, USER_TEMPLATE

DEFAULT_ROUTE_INDEX = Path("memory") / "routing" / "INDEX.md"
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RouteIndexTarget:
    path: Path
    authority_root: Path


# LLM: 共享Home同时涉及原共享种子/索引与local/main；只能由原默认/C初始化，W需消费worker_home既有资源。
# LLM: 规范子目录显式rooted no-follow创建0700，种子FD排他0600；不chmod已有目录，不改变用户选择根或W权限。
def ensure_my_agent_home(root: str | Path | None = None) -> MyAgentHomePaths:

    paths = home_paths(root)
    ensure_private_dir(paths.root)
    for directory in _HOME_DIRECTORIES(paths):
        ensure_private_dir(directory, canonical_root=paths.root)
    _write_seed_file(paths.soul_md, SOUL_TEMPLATE, canonical_root=paths.root)
    _write_seed_file(paths.user_md, USER_TEMPLATE, canonical_root=paths.root)
    _write_seed_file(paths.agents_md, AGENTS_TEMPLATE, canonical_root=paths.root)
    _upgrade_default_persona_templates(paths)  # 存量部署:旧空壳根模板升级为新模板(管理员自定义的不动)
    _write_seed_file(paths.memory_md, default_memory_md(), canonical_root=paths.root)
    _write_seed_file(paths.memory_hot_md, default_memory_hot_md(), canonical_root=paths.root)
    _write_seed_file(paths.owner_memory_routing_index_md, default_memory_route_index_md(), canonical_root=paths.root)
    for path, content in v2_seed_files(paths):
        _write_seed_file(path, content, canonical_root=paths.root)
    for path, payload in v2_seed_jsons(paths):
        _write_seed_json(path, payload)
    reset_damaged_quota(paths.owner_quota_json)
    _upgrade_default_quota_policy(paths)
    _sync_skill_index(paths)
    _sync_declarative_indexes(paths)
    _cleanup_legacy_dirs(paths)
    return paths


def _sync_declarative_indexes(paths: MyAgentHomePaths) -> None:
    """把共享 role template 扫进管理员 capability 索引。"""
    try:
        from ..capability.declarative_index import sync_role_template_index

        sync_role_template_index(
            paths.shared_role_templates_dir, paths.shared_indexes_role_templates_jsonl
        )
    except Exception:  # noqa: BLE001 - home 初始化健壮性优先,索引失败不影响加载器直接加载
        pass


def _sync_skill_index(paths: MyAgentHomePaths) -> None:
    """把内置 skill 镜像进 home/shared/builtin,并扫描内置 + 用户自定义(shared/skills)的
    skill 合并写进 skills.jsonl 索引,使其在 home 可见、可被 capability 发现。失败不阻塞
    home 初始化——检索仍可回退源码 registry,功能不丢。"""
    try:
        from ..capability.builtin_seed import sync_skill_index

        sync_skill_index(*_skill_index_paths(paths))
    except Exception:  # noqa: BLE001 - home 初始化健壮性优先于 seed,失败可回退源码加载
        pass


# 函数用途: 返回技能索引同步与管理员刷新共用的四个规范路径（内置镜像、共享技能、索引、指纹）。
def _skill_index_paths(paths: MyAgentHomePaths) -> tuple[Path, Path, Path, Path]:
    return (
        paths.shared_builtin_dir,
        paths.shared_skills_dir,
        paths.shared_indexes_skills_jsonl,
        paths.cache_dir / "skill_index.fingerprint",
    )


# LLM: 管理员刷新与启动同步共用同一组规范路径；与初始化不同，异常原样上抛给 HTTP/CLI 入口如实报告。
# 函数用途: 对已有 Home 强制重扫共享/内置技能，原子重写索引与指纹并返回结构化回执。
def refresh_shared_skill_index(paths: MyAgentHomePaths) -> dict[str, object]:
    from ..capability.builtin_seed import refresh_skill_index

    return refresh_skill_index(*_skill_index_paths(paths))


# 已废弃、代码不再读写的 legacy 目录(顶层规范位置已迁到 shared/ 和 owners/)。ensure 时
# 清掉(仅空目录,非空保留避免误删),并不再创建(见 _HOME_DIRECTORIES)。
_LEGACY_DIR_FIELDS = (
    "skills_dir",
    "tools_dir",
    "role_templates_dir",
    "scripts_dir",
    "memory_archive_dir",
    "shared_optional_skills_dir",
)


def _cleanup_legacy_dirs(paths: MyAgentHomePaths) -> None:
    """删除已废弃的 legacy 目录,仅删空目录——非空(用户误放了东西)则保留不动,避免误删。
    失败不阻塞启动。"""
    for field in _LEGACY_DIR_FIELDS:
        directory = getattr(paths, field, None)
        if directory is not None:
            _remove_dir_if_empty(Path(directory))


def _remove_dir_if_empty(directory: Path) -> None:
    # 让内核判空，既不遍历旧归档，也不会误删检查后才写进去的文件。
    try:
        directory.rmdir()
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENOTEMPTY, errno.EEXIST):
            _LOGGER.warning("LEGACY_DIRECTORY_KEPT path=%s reason=%s", directory, error)


def _HOME_DIRECTORIES(paths: MyAgentHomePaths) -> tuple[Path, ...]:
    # 顶层 legacy 目录(skills/tools/role_templates/scripts/memory_archive)不再
    # 创建——规范位置已迁到 shared/ 和 owners/(废弃清理见 _cleanup_legacy_dirs)。
    return (
        paths.config_dir,
        paths.templates_dir,
        paths.data_dir,
        paths.providers_dir,
        paths.logs_dir,
        paths.cache_dir,
        paths.tmp_dir,
        paths.admin_grants_dir,
        *v2_home_directories(paths),
    )


# LLM: 本叶子只属于Home共享初始化；拒门先于I/O，原规范根内FD排他创建0600，已有普通内容不覆盖；不借owner种子绕共享拒门。
# 函数用途: 只写本次确实新建的Home文本种子，拒绝链接/特殊叶；FD关闭后返回，不改已有权限。
def _write_seed_file(path: Path, content: str, *, canonical_root: Path | None = None) -> None:

    root = canonical_root if canonical_root is not None else path.parent
    try:
        descriptor = create_private_file_beneath(root, path.relative_to(root).parts)
    except FileExistsError:
        return
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)


def _upgrade_default_persona_templates(paths: MyAgentHomePaths) -> None:
    """把旧的空壳根模板(# SOUL / # USER / # AGENTS)升级为结构化新模板;管理员已改过的(非空壳)一律不动。
    _write_seed_file 幂等不覆盖既有文件,故存量部署的旧根模板需在此单独升级,新用户才能继承新模板。"""
    _upgrade_one_stub(paths.soul_md, "# SOUL", SOUL_TEMPLATE)
    _upgrade_one_stub(paths.user_md, "# USER", USER_TEMPLATE)
    _upgrade_one_stub(paths.agents_md, "# AGENTS", AGENTS_TEMPLATE)


def _upgrade_one_stub(path: Path, stub: str, template: str) -> None:
    """单个根模板:内容恰为旧空壳(strip 后等于 stub)才升级为 template,否则不动。"""
    try:
        if path.exists() and path.read_bytes().strip() == stub.encode():  # 按字节比：半截或别的编码只说明不是旧空壳
            path.write_text(template, encoding="utf-8")
    except OSError:
        pass


# LLM: 原Home种子受同一拒门，守住O_EXCL/0600/并发先创建不覆盖；不能扩大到owner私有种子。
# 函数用途: 先拒受限写者，再按原独占创建合同写缺失JSON。
def _write_seed_json(path: Path, payload: Mapping[str, object]) -> None:

    if os.path.lexists(path):  # 名字已经占着就不新建，断开的链接也算
        return
    content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        descriptor = open_private_regular(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError:
        return
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)


def reset_damaged_quota(path: Path) -> None:
    """配额文件坏了（断电后空的或半截），这个人的定时轮次会全部停住。坏文件另存，换成新用户的默认配额；能读懂的设置一律不动。"""
    try:
        raw = _read_raw_file_bytes(path)
    # absent: 现在读不到（属主或权限不对、磁盘报错）不等于内容坏了：文件不动，只有他自己的写入照旧被配额核验拒绝并说明原因
    except OSError as error:
        _LOGGER.warning("OWNER_QUOTA_UNREADABLE path=%s reason=%s 配额文件读不到，没有改动它；请检查文件的属主和权限", path, error)
        return
    try:
        if not isinstance(decode_json_document(raw), dict):
            raise ValueError("quota root is not an object")
    except ValueError as error:
        kept = path.with_name(f"{path.name}.damaged-{time.time_ns()}")
        with os.fdopen(open_private_regular(kept, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as handle:
            handle.write(raw)
        write_private_json_file_atomic(path, default_quota_payload())
        _LOGGER.warning("OWNER_QUOTA_RESET path=%s kept_as=%s reason=%s 配额文件坏了，已另存并换成默认配额；原来单独设过的上限需要重设",
                        path, kept.name, error)


# LLM: Only the byte-for-byte semantic legacy seed may migrate automatically. Any custom quota
# value is administrator policy and must remain untouched even when it equals a common round number.
# 函数用途: 把未修改过的 quota.v1 默认 100GB 应用扫描迁移成 quota.v2 默认不限容量。
def _upgrade_default_quota_policy(paths: MyAgentHomePaths) -> None:
    legacy_default = {
        "schema_version": "quota.v1",
        "max_active_agents": 1000,
        "max_subagents": 50,
        "max_depth": 4,
        "max_disk_mb": 102400,
    }
    try:
        payload = json.loads(read_private_text(paths.owner_quota_json))
        if payload == legacy_default:
            # 配额策略是宿主运行状态，私有落盘：目录缺失按 0700 建、文件出生 0600、原子替换。
            write_private_json_file_atomic(paths.owner_quota_json, default_quota_payload())
    except (OSError, json.JSONDecodeError):
        return


def safe_task_slug(task_name: str, *, max_chars: int = 80) -> str:
    text = str(task_name or "task").strip().lower()
    slug = _collapse_dashes("".join(_slug_char(char) for char in text)).strip("-_")
    return _trim_slug(slug, max_chars=max_chars)


def _slug_char(char: str) -> str:
    return char if char.isalnum() or char in {"_", "-"} else "-"


def _collapse_dashes(text: str) -> str:
    while "--" in text:
        text = text.replace("--", "-")
    return text


def _trim_slug(slug: str, *, max_chars: int) -> str:
    if not slug:
        return "task"
    return slug[:max_chars].strip("-_") or "task"


def task_workspace_path(
    home: str | Path,
    template: str,
    *,
    date: str,
    task_name: str,
) -> Path:
    task_slug = safe_task_slug(task_name)
    rendered = str(template or "tasks/{date}/{task_slug}").format(
        date=date,
        task_slug=task_slug,
        task_name=task_slug,
    )
    path = Path(rendered)
    if path.is_absolute():
        return path
    return Path(home) / path


def resolve_route_index_target(root: Path, raw_index: str | None, *, home_paths: object | None = None) -> RouteIndexTarget:
    candidate = Path(raw_index).expanduser() if raw_index else DEFAULT_ROUTE_INDEX
    if candidate.is_absolute():
        return RouteIndexTarget(path=candidate.resolve(), authority_root=root)
    workspace_index = (root / candidate).resolve()
    if raw_index or workspace_index.exists() or home_paths is None:
        return RouteIndexTarget(path=workspace_index, authority_root=root)
    home_index = getattr(home_paths, "owner_memory_routing_index_md", None)
    home_root = getattr(home_paths, "owner_home_dir", None)
    if home_index is not None and home_root is not None:
        return RouteIndexTarget(path=Path(home_index).resolve(), authority_root=Path(home_root).resolve())
    return RouteIndexTarget(path=workspace_index, authority_root=root)


# LLM: Runtime lesson routing must use the current owner's deterministic formal index; a
# workspace memory/routing file is legacy data for explicit migration, never a fallback authority.
# 函数用途: 返回 owner home 与其唯一 memory/routing/INDEX.md 相对路径。
def runtime_route_root_and_index(agent) -> tuple[Path, str]:
    home = getattr(agent, "home_paths", None)
    owner_root = getattr(home, "owner_home_dir", None)
    owner_index = getattr(home, "owner_memory_routing_index_md", None)
    if owner_root is None or owner_index is None:
        raise RuntimeError("owner memory routing authority is unavailable")
    root = step_real_path(owner_root)
    index = step_real_path(owner_index)
    try:
        relative_index = index.relative_to(root).as_posix()
    except ValueError as exc:
        raise RuntimeError("owner memory routing index escapes owner home") from exc
    return root, relative_index
