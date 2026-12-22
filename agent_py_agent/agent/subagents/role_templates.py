"""LLM: Role defaults share common shell/self-discovery/owner-task groups; exact/read-only grants remain bounded.

模块用途: 加载角色快照与通用工具默认值；自身发现、交互终端和命令都受原父授权交集控制。
"""

# LLM: 角色模板只提供既有权限上界，统一发现入口用tool_search和self_map，不恢复退役模型工具。
# 模块用途: 为直属及递归子代理提供一致的角色、工具偏好和权限模板。
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..common.nofollow_fs import read_bytes_beneath
from ..common.owner_memory import MEMORY_WRITE_TOOLS
from ..common.value_parsing import StringListOptions, string_list
from ..tooling.write_boundary import WRITE_TOOL_ORDER

_ROLE_TEMPLATE_LIST_OPTIONS = StringListOptions(split_commas=True)
ROLE_TEMPLATE_ATTRIBUTE_KEY = "role_template"
WEB_TOOLS = ["web_search", "web_fetch"]
READ_ONLY_TOOLS = ["list_files", "read_file", "search_text", "read_artifact", *WEB_TOOLS]
# LLM: Writable role defaults consume the canonical file-mutation order; role
# templates may narrow this list but must not silently omit an available editor.
# 常量用途: 给执行和报告类角色提供统一、有序的默认文件写工具。
REPORT_WRITE_TOOLS = list(WRITE_TOOL_ORDER)
SHELL_TOOL = "run_command"
PROCESS_SESSION_TOOL = "process_session"
# LLM: Default writable children receive PTY access without per-spawn tool plumbing;
# exact and read-only scopes still use their own explicit grants and final owner policy.
# 常量用途: 普通执行子代理开箱携带命令、后台续接与交互终端，不依靠主代理逐项补工具。
SHELL_SESSION_TOOLS = (SHELL_TOOL, PROCESS_SESSION_TOOL, "terminal_session")
CAPABILITY_REQUEST_TOOL = "capability_request"
# LLM: 子代理专属的结构化经验入口；只写本 run 的 lessons.jsonl，不碰用户空间。与 capability_request 一样由
#   注册表默认隐藏、只随子代理 allowed_tools 显式下发；主线程没有 child run，不提供。
# 常量用途: 统一引用 record_lesson 工具名，供角色默认、派工预设、层级调度与 runner 提示共用。
RECORD_LESSON_TOOL = "record_lesson"
COLLABORATION_TOOLS: list[str] = []
# LLM: Self-management is separate from delegation and business writes; explicit exact grants and owner caps still apply.
# 常量用途: 主子代理复用 Goal 与 Todo 工具；叶子可管理自己的目标和清单，不因此获得派工权限。
AGENT_PROGRESS_TOOLS = ["task_progress", "get_goal", "create_goal", "update_goal"]
RETIRED_MODEL_SUBAGENT_CONTROL_TOOLS = frozenset(
    {
        "inspect_agent_tree",
        "dispatch_subagents",
        "schedule_child_subagents",
        "raise_event",
        "watch_stream",
        "publish_audit_update",
    }
)
# LLM: Role snapshots expose the same recursive edge-local control at every
# depth. Host lifecycle owns activity reporting; do not add polling, manual
# dispatch, model self-report events, or ancestor-wide controls here.
# 配置用途: worker 保留通用执行能力；coordinator 额外获得创建、只读状态、直属插话、取消和权限裁决，进展由宿主回传。
# 每个角色默认都能用 record_lesson 记可复用做法（可选），经验随结果交回宿主。
# 宿主凭据和本人消息工具沿同一 owner/资源/原来源门，默认执行孩子也需要这些通用通道，不能只能在主代理手写凭据脚本。
# LLM: 当前 owner 的通用任务工具是默认候选，父实时快照、角色和资源门仍取交集；不能将未配置能力默认为 ready。
# 常量用途: 给普通执行子代理和后台续跑复用同一凭据、云资源、本人消息与通知别人的入口。
OWNER_TASK_TOOLS = ("request_credentials", "feishu_cloud", "send_message", "notify_people")
# LLM: 三个发现入口共用当前owner事实；子代理仍与父实时快照取交集，不因目录可见增加工具、路径或秘密权限。
# 常量用途: 为主、子和后台复用tool_search目录/搜索与只读self_map的统一入口组。
SELF_DISCOVERY_TOOLS = ("tool_search", "self_map")
ROLE_BASE_TOOLS = [
    *SELF_DISCOVERY_TOOLS,
    *AGENT_PROGRESS_TOOLS,
    *READ_ONLY_TOOLS,
    *REPORT_WRITE_TOOLS,
    *SHELL_SESSION_TOOLS,
    *COLLABORATION_TOOLS,
    CAPABILITY_REQUEST_TOOL,
    RECORD_LESSON_TOOL,
    *OWNER_TASK_TOOLS,
]
# LLM: This is the complete edge-local management surface. Leaf role snapshots
# remove every item; only a typed can_spawn_children coordinator may inherit it.
# 配置用途: 定义协调角色管理直属下级所需的创建、只读状态、插话、取消、权限答复和未决申请查看入口。
DIRECT_CHILD_CONTROL_TOOLS = [
    "create_subagents",
    "list_agents",
    "send_guidance",
    "cancel_subagents",
    "resolve_capability_requests",
    "list_pending_requests",
]
COORDINATOR_TOOLS = [
    *DIRECT_CHILD_CONTROL_TOOLS,
    # 交接板含收件人本人签收与独立验收，不属于管理孩子；末级可显式继承，动作另守身份与角色门。
    "manage_handoff_board",
    # 独立审核不是管理下级；叶可显式继承该工具，但实际动作仍由原handler按身份/同工作范围裁决。
    "manage_requirement_provenance",
    *ROLE_BASE_TOOLS,
]


# LLM: Every model-facing tool snapshot, including persisted legacy grants,
# must pass this single retirement/dependency closure before prompt or execution exposure.
# run_command includes run_in_background, so its same-session continuation tool is inseparable.
# 函数用途: 清理已退休工具，并保证能启动后台命令的子代理同时能查询、等待和停止该命令。
def active_model_tools(value: object) -> list[str]:
    if not isinstance(value, list | tuple | set):
        return []
    tools = [
        tool
        for tool in dict.fromkeys(
            str(item or "").strip()
            for item in value
            if str(item or "").strip()
        )
        if tool.partition(":")[0] not in RETIRED_MODEL_SUBAGENT_CONTROL_TOOLS
    ]
    if SHELL_TOOL in tools and PROCESS_SESSION_TOOL not in tools:
        tools.insert(tools.index(SHELL_TOOL) + 1, PROCESS_SESSION_TOOL)
    return tools


def active_model_subagent_tools(value: object) -> list[str]:
    return [name for name in active_model_tools(value) if name.partition(":")[0] not in MEMORY_WRITE_TOOLS]


@dataclass(frozen=True)
class RoleTemplate:
    id: str
    name: str
    name_zh: str
    summary: str
    summary_zh: str
    scope: str
    handles_multiple_targets: bool
    use_when_zh: list[str]
    do_not_use_when_zh: list[str] = field(default_factory=list)
    default_tools: list[str] = field(default_factory=list)
    inherit_base_tools: bool = True
    can_write: bool = False
    can_accept: bool = False
    can_run_tests: bool = False
    can_spawn_children: bool = False
    depends_on_outputs: bool = False
    output_contract: dict[str, Any] = field(default_factory=dict)
    output_contract_zh: str = ""
    prompt_zh: str = ""
    source: str = "builtin"
    source_path: str = ""
    disabled: bool = False
    source_sha256: str = ""


class RoleTemplateDisabledError(ValueError):
    """显式禁用不能被未知角色的默认工具分支重新放行。"""

    def __init__(self, template_id: str):
        self.template_id = template_id
        self.error_code = "STATE_CONFLICT"
        super().__init__(f"角色模板已禁用: {template_id}")


@dataclass(frozen=True)
class RoleTemplateIssue:
    template_id: str
    source_path: str
    message: str


@dataclass(frozen=True)
class RoleTemplateRegistration:
    source: str
    source_path: str
    sha256: str = ""


@dataclass(frozen=True)
class RoleTemplateStore:
    templates: dict[str, RoleTemplate]
    issues: list[RoleTemplateIssue] = field(default_factory=list)
    source_hashes: dict[str, str] = field(default_factory=dict)

    def get(self, template_id: str) -> RoleTemplate | None:
        template = self.templates.get(_clean_id(template_id))
        return template if template is not None and not template.disabled else None

    def for_identity(self, role: str) -> RoleTemplate | None:
        # 禁用检查与所用模板必须来自同一份来源快照。
        template_id = resolve_role_template_id(self, role, default_id="")
        return self.get(template_id) if template_id else None

    def all(self) -> list[RoleTemplate]:
        return [self.templates[key] for key in sorted(self.templates) if not self.templates[key].disabled]

    def is_disabled(self, template_id: str) -> bool:
        template = self.templates.get(_clean_id(template_id))
        return template is not None and template.disabled


# 角色模板库缓存最多保留的（用户目录, 排除路径）组合数；超出淘汰最久未用的一组。
_ROLE_TEMPLATE_STORE_CACHE_MAX_COUNT = 64
# (用户目录元组, 排除路径元组) -> (来源文件指纹, 模板库)；命中时返回容器副本，模板对象本身不可变共享。
_ROLE_TEMPLATE_STORE_CACHE: OrderedDict = OrderedDict()
_ROLE_TEMPLATE_STORE_CACHE_LOCK = threading.Lock()


# LLM: 60-TUI 子代理创建在创建锁内对每个孩子整库重读、哈希并解析全部模板文件；按来源文件身份指纹缓存，
#   任何文件出现、消失或改写（ino、size、mtime、ctime）都重读，内容语义与逐次加载一致。
#   指纹先于读取计算，读取期间的改动只会让下一次指纹不符而重读；返回新容器，调用方改动不污染缓存。
# 函数用途: 加载内置与用户角色模板库，来源未变时复用已解析结果。
def load_role_template_store(
    user_template_dir: str | Path | Iterable[str | Path] | None = None,
    *,
    exclude_paths: Iterable[Path] = (),
) -> RoleTemplateStore:
    directories = _iter_user_template_dirs(user_template_dir)
    excluded = set(exclude_paths)
    key = (tuple(str(directory) for directory in directories), tuple(sorted(str(item) for item in excluded)))
    fingerprint = _template_sources_fingerprint(directories, excluded)
    with _ROLE_TEMPLATE_STORE_CACHE_LOCK:
        cached = _ROLE_TEMPLATE_STORE_CACHE.get(key)
        if cached is not None and cached[0] == fingerprint:
            _ROLE_TEMPLATE_STORE_CACHE.move_to_end(key)
            return _role_template_store_copy(cached[1])
    templates: dict[str, RoleTemplate] = {}
    issues: list[RoleTemplateIssue] = []
    source_hashes: dict[str, str] = {}
    for path in _builtin_template_paths():
        _load_template_file(path, templates, issues, source="builtin")
    for directory in directories:
        _load_user_templates(directory, templates, issues, exclude_paths=excluded, source_hashes=source_hashes)
    store = RoleTemplateStore(templates=templates, issues=issues, source_hashes=source_hashes)
    with _ROLE_TEMPLATE_STORE_CACHE_LOCK:
        _ROLE_TEMPLATE_STORE_CACHE[key] = (fingerprint, store)
        _ROLE_TEMPLATE_STORE_CACHE.move_to_end(key)
        while len(_ROLE_TEMPLATE_STORE_CACHE) > _ROLE_TEMPLATE_STORE_CACHE_MAX_COUNT:
            _ROLE_TEMPLATE_STORE_CACHE.popitem(last=False)
    return _role_template_store_copy(store)


# LLM: 只复制三层容器；RoleTemplate/Issue 为冻结对象可共享，已知调用方会改 store.templates 字典本身。
# 函数用途: 给调用方一份不与缓存共享容器的模板库。
def _role_template_store_copy(store: RoleTemplateStore) -> RoleTemplateStore:
    return RoleTemplateStore(templates=dict(store.templates), issues=list(store.issues),
                             source_hashes=dict(store.source_hashes))


# LLM: 与加载同一枚举规则（内置目录与各用户目录的 *.json，跳过隐藏名与排除路径）；只 lstat 不读内容、不跟随链接，
#   目录缺失与文件不可 stat 也记入指纹，状态一变即重读。
# 函数用途: 计算一组角色模板来源文件的身份指纹。
def _template_sources_fingerprint(directories: list[Path], excluded: set[Path]) -> tuple:
    entries = [_template_file_identity(path) for path in _builtin_template_paths()]
    for directory in directories:
        if not directory.exists():
            entries.append((str(directory), None))
            continue
        entries.extend(_template_file_identity(path) for path in sorted(directory.glob("*.json"))
                       if not path.name.startswith(".") and path not in excluded)
    return tuple(entries)


# 函数用途: 取单个模板文件的 (路径, ino, 大小, mtime, ctime) 身份；不可 stat 记 None。
def _template_file_identity(path: Path) -> tuple:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return (str(path), None)
    return (str(path), info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def template_for_role(
    role: str,
    user_template_dir: str | Path | Iterable[str | Path] | None = None,
) -> RoleTemplate | None:
    return load_role_template_store(user_template_dir=user_template_dir).get(role)


def template_for_role_identity(
    role: str,
    user_template_dir: str | Path | Iterable[str | Path] | None = None,
) -> RoleTemplate | None:
    return load_role_template_store(user_template_dir=user_template_dir).for_identity(role)


# LLM: The creation-time role snapshot freezes both machine capability scalars
# and the one current soft prompt. Consumers must never treat prompt_zh/name_zh
# as authority for tools, paths, identity, or lifecycle decisions.
# 函数用途: 把创建时选定的角色能力和当前角色说明冻结到任务，供重启后的 runner 保持一致行为。
def role_template_snapshot(template: RoleTemplate | None) -> dict[str, object]:
    if template is None:
        return {}
    return {
        "id": template.id,
        "name_zh": template.name_zh,
        "source": template.source,
        "source_path": template.source_path,
        "inherit_base_tools": template.inherit_base_tools,
        "can_write": template.can_write,
        "can_accept": template.can_accept,
        "can_run_tests": template.can_run_tests,
        "can_spawn_children": template.can_spawn_children,
        "depends_on_outputs": template.depends_on_outputs,
        "output_contract": dict(template.output_contract or {}),
        "prompt_zh": template.prompt_zh,
    }


def role_template_snapshot_for_role(
    role: str,
    user_template_dir: str | Path | Iterable[str | Path] | None = None,
) -> dict[str, object]:
    return role_template_snapshot(template_for_role_identity(role, user_template_dir))


def role_template_snapshot_for_task(task: object) -> dict[str, object]:
    attrs = getattr(task, "attributes", {}) or {}
    if isinstance(attrs, dict):
        snapshot = attrs.get(ROLE_TEMPLATE_ATTRIBUTE_KEY)
        if isinstance(snapshot, dict) and snapshot.get("id"):
            return dict(snapshot)
    return role_template_snapshot_for_role(str(getattr(task, "role", "") or ""))


def is_self_authorized_root_task(task: object) -> bool:
    parent_id = str(getattr(task, "parent_id", "") or "").strip()
    if parent_id:
        return False
    attrs = getattr(task, "attributes", {}) or {}
    if isinstance(attrs, dict) and bool(attrs.get("self_authorized_root")):
        return True
    return bool(role_template_snapshot_for_task(task).get("can_spawn_children"))


def role_template_id_for_role(
    role: str,
    user_template_dir: str | Path | Iterable[str | Path] | None = None,
    *,
    default_id: str | None = None,
) -> str:
    store = load_role_template_store(user_template_dir=user_template_dir)
    return resolve_role_template_id(store, role, default_id=default_id)


def resolve_role_template_id(store: Any, role: str, *, default_id: str | None = None) -> str:
    cleaned = _clean_id(role)
    if not cleaned:
        return _valid_template_default(store, default_id)
    if callable(getattr(store, "is_disabled", None)) and store.is_disabled(cleaned):
        raise RoleTemplateDisabledError(cleaned)
    exact = store.get(cleaned)
    if exact is not None:
        return exact.id
    return _valid_template_default(store, default_id)


def _valid_template_default(store: Any, default_id: str | None) -> str:
    cleaned = _clean_id(default_id)
    if cleaned and store.get(cleaned):
        return cleaned
    return ""


def role_template_index_text(
    user_template_dir: str | Path | Iterable[str | Path] | None = None,
    *,
    limit: int = 12,
    include_source_path: bool = False,
) -> str:
    store = load_role_template_store(user_template_dir=user_template_dir)
    lines = [_index_line(item, include_source_path=include_source_path) for item in store.all()[:limit]]
    return "\n".join(lines)


def role_template_detail_text(
    user_template_dir: str | Path | Iterable[str | Path] | None = None,
    *,
    roles: list[str] | tuple[str, ...] | None = None,
    limit: int = 12,
    store: RoleTemplateStore | None = None,
) -> str:
    # 预览显式传入内存副本，和运行时复用同一个渲染器，不创建临时覆盖文件。
    if store is None:
        store = load_role_template_store(user_template_dir=user_template_dir)
    templates = _selected_templates(store, roles=roles, limit=limit)
    return "\n".join(_detail_lines(item) for item in templates)


def _selected_templates(
    store: RoleTemplateStore,
    *,
    roles: list[str] | tuple[str, ...] | None,
    limit: int,
) -> list[RoleTemplate]:
    if not roles:
        return store.all()[:limit]
    selected: list[RoleTemplate] = []
    for role in roles:
        template_id = resolve_role_template_id(store, role)
        template = store.get(template_id)
        if template is not None:
            selected.append(template)
    return selected[:limit]


def _capability_tags(item: RoleTemplate) -> str:
    tags = []
    if item.can_spawn_children:
        tags.append("spawn_children")
    if item.can_write:
        tags.append("write")
    if item.can_run_tests:
        tags.append("test")
    if item.depends_on_outputs:
        tags.append("depends_on_outputs")
    if item.can_accept:
        tags.append("accept")
    return ",".join(tags) or "read_only"


def _index_line(item: RoleTemplate, *, include_source_path: bool) -> str:
    line = (
        f"- {item.id}: {item.name_zh}；{item.summary_zh}；"
        f"适用={_compact_role_rules(item.use_when_zh)}；"
        f"不适用={_compact_role_rules(item.do_not_use_when_zh, max_chars=48)}；"
        f"能力={_capability_tags(item)}"
    )
    if include_source_path:
        line += f"；模板位置={item.source_path}"
    return line


def _compact_role_rules(items: list[str], *, max_chars: int = 80) -> str:
    text = "；".join(item.strip() for item in items if item.strip()) or "未设置"
    return text if len(text) <= max_chars else text[:max_chars].rstrip() + "..."


def _detail_lines(item: RoleTemplate) -> str:
    return "\n".join([
        f"- {item.id}: {item.name_zh}",
        f"  用途: {item.summary_zh}",
        f"  适用: {'；'.join(item.use_when_zh) or '未设置'}",
        f"  不适用: {'；'.join(item.do_not_use_when_zh) or '未设置'}",
        f"  默认工具: {', '.join(item.default_tools) or 'none'}",
        f"  输出合同: {item.output_contract_zh or '未设置'}",
        f"  系统提示片段: {item.prompt_zh or '未设置'}",
    ])


def _iter_user_template_dirs(value: str | Path | Iterable[str | Path] | None) -> list[Path]:
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        return [Path(value)]
    return [Path(item) for item in value if str(item).strip()]


def _load_user_templates(
    directory: Path,
    templates: dict[str, RoleTemplate],
    issues: list[RoleTemplateIssue],
    *,
    exclude_paths: set[Path] | None = None,
    source_hashes: dict[str, str] | None = None,
) -> None:
    if not directory.exists():
        return
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith(".") or path in (exclude_paths or set()):
            continue  # 跳过隐藏文件(如 macOS 打包产生的 ._ AppleDouble 元数据,二进制非 JSON)
        _load_template_file(path, templates, issues, source="user", source_hashes=source_hashes)


def _builtin_template_paths() -> list[Path]:
    directory = Path(__file__).with_name("role_template_catalog").joinpath("builtin")
    return sorted(p for p in directory.glob("*.json") if not p.name.startswith("."))


def _load_template_file(
    path: Path,
    templates: dict[str, RoleTemplate],
    issues: list[RoleTemplateIssue],
    *,
    source: str,
    source_hashes: dict[str, str] | None = None,
) -> None:
    try:
        raw = read_bytes_beneath(path.parent, (path.name,)) if source == 'user' else path.read_bytes()
        if raw is None:
            return
        if source_hashes is not None:
            source_hashes[str(path)] = hashlib.sha256(raw).hexdigest()
        payload = json.loads(raw.decode('utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        issues.append(RoleTemplateIssue("", str(path), f"invalid JSON: {exc}"))
        return
    for item in _iter_template_payloads(payload):
        _register_template(
            templates,
            issues,
            item,
            registration=RoleTemplateRegistration(source=source, source_path=str(path),
                                                    sha256=hashlib.sha256(raw).hexdigest()),
        )


def _iter_template_payloads(payload: object) -> list[dict[str, object]]:
    if isinstance(payload, dict) and isinstance(payload.get("templates"), list):
        return [item for item in payload["templates"] if isinstance(item, dict)]
    if isinstance(payload, dict):
        return [payload]
    return []


def _register_template(
    templates: dict[str, RoleTemplate],
    issues: list[RoleTemplateIssue],
    payload: dict[str, object],
    *,
    registration: RoleTemplateRegistration,
) -> None:
    template_id = _clean_id(payload.get("id"))
    if not valid_role_template_id(payload.get("id")):
        issues.append(RoleTemplateIssue(template_id, registration.source_path, "invalid template id"))
        return
    if registration.source == "user" and template_id in templates:
        payload = merge_role_template_payload(templates[template_id], payload)
    issue = _validate_payload(template_id, payload, registration.source_path,
                              allow_empty_use_when=registration.source == 'user')
    if issue:
        issues.append(issue)
        return
    template = _template_from_payload(
        payload,
        source=registration.source,
        source_path=registration.source_path,
        source_sha256=registration.sha256,
    )
    templates[template.id] = template


def valid_role_template_id(value: object) -> bool:
    """文件名只能使用模板标识字符；在任何路径拼接之前调用。"""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value) is not None


def merge_role_template_payload(lower: RoleTemplate, payload: dict[str, object]) -> dict[str, object]:
    """软说明按字段覆盖；旧文件省略能力时继续安全关闭，显式继承才沿下层能力。"""
    merged = {**asdict(lower), **payload}
    if payload.get("inherit_capabilities") is not True:
        for name in ("can_write", "can_accept", "can_run_tests", "can_spawn_children", "depends_on_outputs"):
            if name not in payload:
                merged[name] = False
        if "default_tools" not in payload:
            merged["default_tools"] = []
    return merged


def _validate_payload(
    template_id: str,
    payload: dict[str, object],
    source_path: str,
    *,
    allow_empty_use_when: bool = False,
) -> RoleTemplateIssue | None:
    if not template_id:
        return RoleTemplateIssue("", source_path, "missing template id")
    if str(payload.get("scope") or "").strip().lower() != "role":
        return RoleTemplateIssue(template_id, source_path, "role template must describe a broad role")
    if payload.get("handles_multiple_targets") is not True:
        return RoleTemplateIssue(template_id, source_path, "role template must describe a broad role")
    for field_name in ("name_zh", "summary_zh", "output_contract_zh"):
        if not str(payload.get(field_name) or "").strip():
            return RoleTemplateIssue(template_id, source_path, f"missing {field_name}")
    if not _role_template_list(payload.get("use_when_zh")) and not (
            allow_empty_use_when and payload.get('use_when_zh') == []):
        return RoleTemplateIssue(template_id, source_path, "missing use_when_zh")
    return None


def _template_from_payload(payload: dict[str, object], *, source: str, source_path: str,
                           source_sha256: str = "") -> RoleTemplate:
    return RoleTemplate(
        id=_clean_id(payload.get("id")),
        name=str(payload.get("name") or "").strip(),
        name_zh=str(payload.get("name_zh") or "").strip(),
        summary=str(payload.get("summary") or "").strip(),
        summary_zh=str(payload.get("summary_zh") or "").strip(),
        scope=str(payload.get("scope") or "").strip().lower(),
        handles_multiple_targets=payload.get("handles_multiple_targets") is True,
        use_when_zh=_role_template_list(payload.get("use_when_zh")),
        do_not_use_when_zh=_role_template_list(payload.get("do_not_use_when_zh")),
        default_tools=_role_template_list(payload.get("default_tools")),
        inherit_base_tools=payload.get("inherit_base_tools", True) is True,
        can_write=bool(payload.get("can_write", False)),
        can_accept=bool(payload.get("can_accept", False)),
        can_run_tests=bool(payload.get("can_run_tests", False)),
        can_spawn_children=bool(payload.get("can_spawn_children", False)),
        depends_on_outputs=bool(payload.get("depends_on_outputs", False)),
        output_contract=dict(payload.get("output_contract") or {}),
        output_contract_zh=str(payload.get("output_contract_zh") or "").strip(),
        prompt_zh=str(payload.get("prompt_zh") or "").strip(),
        source=source,
        source_path=source_path,
        disabled=payload.get("disabled") is True,
        source_sha256=source_sha256,
    )


def _role_template_list(value: object) -> list[str]:
    return string_list(value, _ROLE_TEMPLATE_LIST_OPTIONS)


def _clean_id(value: object) -> str:
    return str(value or "").strip().lower().replace("-", "_")
