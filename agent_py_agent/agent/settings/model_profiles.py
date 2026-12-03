# LLM: 原目录保存同时轮换持久代次；pending 采用沿原锁复核，普通读不迁移落盘，密钥不进快照或公开投影。 C显式非阻塞模式只复用原锁，默认调用与权限不变。
# 原选择读取的可选上下文捕获仅复用此次开关事实，退出清理；不能移动既有模型冻结点或成为配置缓存。
# LLM: 显式config/home解析叶与原Agent wrapper共用默认/共享/凭据算法；修改须联验embedding与thread默认。
# 模块用途: 管理主/子模型与决策入口，提供原目录版本及含输入模态的公开列表，不另建配置或请求路径。

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, fields, replace
from pathlib import Path
from uuid import UUID, uuid4

from ..common.json_io import locked_json_path
from ..user_space.group_authorization_context import group_capability_guard
from .model_provider_schema import (
    SCHEMA,
    ModelProfileError,
    ModelProfileGeneration,
    migrate_v1,
    migrate_v2,
    migrate_v3,
    migrate_v4,
    migrate_v5,
    resolved_model,
    validate_catalog_generation,
    validate_model,
    validate_provider,
    validate_provider_id,
)
from .model_provider_schema import (
    validate_model_profile as validate_model_profile,
)
from .shared_model_catalog import (
    initial_profile_key,
    public_shared_profiles,
    resolve_shared_model,
    set_initial_profile,
    set_shared_profile,
    shared_model_provider_id,
    shared_profile_key,
)


# LLM: 只捕获原选择路径已读取的脱敏设置，不读第二次目录；上下文退出清理，不能作为授权或长期缓存。
# 类用途: 为宿主同一工作片提供原模型冻结时的选择编号及决策开关。
@dataclass(frozen=True)
class SelectedModelRead:
    profile_id: str
    decision_settings: dict


# LLM: 正式有 Home 的模型选择只能走 v6 目录，缺模型不保留内存 echo；纯内存测试桩仅在下方无 Home 显式分支保留。
#   来源浅副本保留加载时的不可变基线，不重新注册或读取配置。
# 函数用途: 清除全部连接投影并保留非模型偏好及秘密擦洗上界，不制造可调用后端。
def _unconfigured_model_projection(base_config):
    from .secret_ref import freeze_managed_secret_environment

    defaults = type(base_config)()
    empty = {item.name: getattr(defaults, item.name) for item in fields(defaults) if item.metadata.get("model_projection", False)}
    config = replace(freeze_managed_secret_environment(base_config), **empty)
    sources = getattr(config, "config_sources", {})
    config.config_sources = copy(sources) if isinstance(sources, dict) else {}
    config.config_sources.update({key: {"source": "model_unconfigured", "priority": 90} for key in empty})
    return config


_SELECTED_MODEL_READ: ContextVar[list[SelectedModelRead] | None] = ContextVar("selected_model_read", default=None)
# 写前检查：execute_model_profile_operation 在目录锁内、落盘前调用 check(写前快照, 写后快照)，抛错就不落盘。
_WRITE_CHECK: ContextVar[Callable[[dict, dict], None] | None] = ContextVar("model_profile_write_check", default=None)


# LLM: 目前只有 manage_models 进这个作用域（检查来自 settings.embedding_selection.catalog_write_check，be 复审 M1）；
#   TUI/IM 的人工管理不进，行为不变。检查在同一把目录锁里跑，没有“查完再写”的竞态；作用域随 with 退出还原。
# 函数用途: 让这个作用域里的模型目录写入在落盘前先过一遍 check，不通过（抛 ModelProfileError）就不写。
@contextmanager
def model_profile_write_check(check: Callable[[dict, dict], None]):
    token = _WRITE_CHECK.set(check)
    try:
        yield
    finally:
        _WRITE_CHECK.reset(token)


# LLM: 仅原 selected_model_config 的首次读取填充当前作用域；不改变解析顺序、网络或文件读写，嵌套退出还原。
# 函数用途: 让 Gateway 在原模型冻结期间复用已读设置，关闭增强时不为检查开关额外读盘。
@contextmanager
def capture_selected_model_read():
    captured: list[SelectedModelRead] = []
    token = _SELECTED_MODEL_READ.set(captured)
    try:
        yield captured
    finally:
        _SELECTED_MODEL_READ.reset(token)


# LLM: 零 I/O 读当前作用域里原模型冻结时捕获的选择与决策设置（selected_model_config 首次读取填充）；作用域外、
#   本地模式或测试没有捕获时返回 None，调用方只能按"未知"展示，不能据此再读目录或改变任何判定。
# 函数用途: 给状态行这类纯展示的消费者复用已读的决策开关，不再读模型目录。
def captured_selected_model_read() -> SelectedModelRead | None:
    captured = _SELECTED_MODEL_READ.get()
    return captured[-1] if captured else None


# LLM: 路径只由可信 home/owner 身份决定，不接受客户端指定路径或从模型名拼文件名。
# 函数用途: 返回当前用户配置文件的位置，不创建目录。
def model_profiles_path(home_paths: object) -> Path:
    identity = [str(getattr(home_paths, key, "")) for key in ("owner_provider", "owner_kind", "owner_id")]
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()
    return Path(home_paths.config_dir) / "model-profiles" / f"{digest}.json"


# LLM: v1—v5 只经对应显式迁移；v5 保留真实代次，新版必须已有有效代次，未知版本不能猜测。
# 函数用途: 归一原目录版本且保持只读，把版本分派与模型内容校验分开。
def _migrated_profile_data(data: dict) -> dict:
    migrations = {"owner_model_profiles.v1": migrate_v1, "owner_model_profiles.v2": migrate_v2,
                  "owner_model_profiles.v3": migrate_v3, "owner_model_profiles.v4": migrate_v4,
                  "owner_model_profiles.v5": migrate_v5}
    migration = migrations.get(data["schema"])
    if migration is not None:
        return migration(data)
    if data["schema"] != SCHEMA:
        raise ModelProfileError("模型配置结构无效。")
    validate_catalog_generation(data["catalog_generation"])
    return data


# LLM: v1—v4 只读迁移的代次明确未知，v5 必须有真实随机代次；未知/损坏不覆盖，不能从读取伪造旧事件。
# 函数用途: 读取原模型目录并校验用途、引用与持久版本，普通读取不会写文件。
def read_model_profiles(path: Path) -> dict:
    from .decision_settings_schema import (
        empty_decision_settings,
        migrate_retired_decision_settings,
        validate_decision_settings,
    )

    if not path.exists():
        return {"schema": SCHEMA, "selected": "default", "providers": {}, "profiles": {},
                "decision_settings": empty_decision_settings(), "catalog_generation": None}
    try:
        data = _migrated_profile_data(json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(data["profiles"], dict) or not isinstance(data["providers"], dict):
            raise ModelProfileError("模型配置结构无效。")
        data["decision_settings"] = validate_decision_settings(
            migrate_retired_decision_settings(data["decision_settings"])
        )
        data["providers"] = {validate_provider_id(key): validate_provider(row) for key, row in data["providers"].items()}
        for profile_id, row in data["profiles"].items():
            UUID(profile_id)
            data["profiles"][profile_id] = validate_model(row)
            if row["provider_id"] not in data["providers"]:
                raise ModelProfileError("模型引用的服务商不存在。")
        if data["selected"] != "default" and data["selected"] not in data["profiles"] and not shared_profile_key(data["selected"]):
            raise ModelProfileError("模型配置选择无效。")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        logging.getLogger(__name__).warning("模型目录校验未通过，未覆盖已有配置，原因=catalog_invalid")
        raise ModelProfileError("模型配置文件损坏，未覆盖已有配置。") from exc
    return data


# LLM: 必须持原目录锁；所有管理/OAuth/设置写入与随机代次同次 replace，0600 临时文件及失败旧版本保持。
# 函数用途: 原子保存唯一私有目录，成功后才更新调用方内存版本，使旧 pending 失效。
def _save_profiles(path: Path, data: dict) -> None:
    saved = {**data, "schema": SCHEMA, "catalog_generation": uuid4().hex}
    fd, name = tempfile.mkstemp(prefix=".models-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(saved, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        data.update(saved)
    finally:
        Path(name).unlink(missing_ok=True)


# LLM: 锁路径只来自可信宿主；统一当前 owner→管理员→发布目录，重复路径去重，不接受快照提供路径。
# 函数用途: 给准备和最终采用返回同一原目录锁序；后续线程 CAS 必须在这些锁之后。
def _generation_paths(agent: object, profile_id: str) -> tuple[Path, ...]:
    from .shared_model_catalog import _admin_profiles_path, shared_catalog_path

    home = agent.home_paths
    if any(not isinstance(getattr(home, key, None), str) or not getattr(home, key).strip()
           for key in ("owner_provider", "owner_kind", "owner_id")):
        raise ModelProfileError("模型目录版本需要已验证的用户身份。")
    paths = [model_profiles_path(home)]
    if profile_id == "default" or shared_profile_key(profile_id):
        paths.extend((_admin_profiles_path(home), shared_catalog_path(home)))
    return tuple(dict.fromkeys(path.resolve() for path in paths))


# LLM: 只 stat 不读正文、不取锁；任一目录文件出现/消失/替换/改写都会改变结果。孤儿复活阻断据此判断“配置是否变过”。
# 函数用途: 返回当前 owner 模型目录（个人+管理员+发布目录）的代次指纹。
def model_catalog_generation(home_paths: object) -> str:
    import hashlib

    from .shared_model_catalog import _admin_profiles_path, shared_catalog_path

    parts = []
    for path in (model_profiles_path(home_paths), _admin_profiles_path(home_paths), shared_catalog_path(home_paths)):
        try:
            info = path.stat()
        except OSError:
            parts.append(f"{path}:missing")
            continue
        parts.append(f"{path}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


# LLM: 复用原线程/OS 锁，不新增锁表；先配置后调用方原线程锁，锁内禁止网络或重入配置/OAuth 管理。
# 函数用途: 在异常和非阻塞竞争时正确释放已持目录锁，让可选增强及时保留原方案。
@contextmanager
def _locked_model_catalogs(agent: object, profile_id: str, *, blocking: bool):
    with ExitStack() as stack:
        for path in _generation_paths(agent, profile_id):
            stack.enter_context(locked_json_path(path, blocking=blocking))
        yield


# LLM: 初始化只能在已持有全部原目录锁且有权修改来源时调用；代次和解析读取同一来源，秘密不进入返回值。
# 函数用途: 读取或初始化一个已授权模型的原目录版本，共享同时需要发布和管理员来源代次。
def _profile_generation(agent: object, profile_id: str, *, initialize: bool) -> ModelProfileGeneration | None:
    from .shared_model_catalog import _admin_profiles_path, _save_catalog, _shared_source

    paths = _generation_paths(agent, profile_id)
    shared_key = shared_profile_key(profile_id)
    if shared_key:
        data, catalog = _shared_source(agent.home_paths, profile_id)
        resolved_model(data, shared_key)
        path = _admin_profiles_path(agent.home_paths)
    else:
        path = paths[0]
        data, catalog = read_model_profiles(path), None
        _resolved_profile(agent, data, profile_id)
    if initialize:
        if data["catalog_generation"] is None:
            _save_profiles(path, data)
        if catalog is not None and catalog["catalog_generation"] is None:
            _save_catalog(agent.home_paths, catalog)
    generation = data["catalog_generation"]
    shared_generation = catalog["catalog_generation"] if catalog is not None else None
    if generation is None or catalog is not None and shared_generation is None:
        return None
    authority = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
    return ModelProfileGeneration(profile_id, authority, generation, shared_generation)


# LLM: 普通 read/off 不写；只有宿主已确认增强启用才传 initialize，旧 shared 非管理员未知须 retain；先快照后解析配置再 guard。
# 函数用途: 返回可持久化的模型版本，必要时自动迁移本 owner 旧目录；默认部署模型无可证明目录版本。
def model_profile_generation(agent: object, profile_id: str, *, initialize: bool = False) -> ModelProfileGeneration | None:
    from ..user_space.approval_mode import is_permission_admin

    if profile_id == "default":
        return None
    if not initialize or shared_profile_key(profile_id) and not is_permission_admin(agent.home_paths):
        return _profile_generation(agent, profile_id, initialize=False)
    with _locked_model_catalogs(agent, profile_id, blocking=False):
        return _profile_generation(agent, profile_id, initialize=True)


# LLM: True 区间持所有原配置锁到调用方 CAS 完成；失效/旧未知为 False，竞争非阻塞抛出；不得锁内探针或重入 settings。
# 函数用途: 防止准备后的配置、凭据、OAuth 或共享撤销变化被旧建议覆盖，不自行采用模型或发送请求。
@contextmanager
def model_profile_generation_guard(agent: object, expected: ModelProfileGeneration | None, *, blocking: bool = False):
    if expected is None:
        yield False
        return
    if not isinstance(expected, ModelProfileGeneration):
        raise ModelProfileError("模型目录版本需要原类型快照。")
    with _locked_model_catalogs(agent, expected.profile_id, blocking=blocking):
        try:
            current = _profile_generation(agent, expected.profile_id, initialize=False)
        except (ModelProfileError, OSError):
            current = None
        yield current == expected


# LLM: available 保持聊天可选语义，available_for 显式声明用途；OAuth 不暴露 token，不能误选 decision。
#   正式默认只能是目录引用或管理员初始共享，不公开平铺部署连接或内存 echo 作为选择旁路。
# 函数用途: 提供模型和服务商的脱敏列表及原输入模态声明；决策配置可管理，但不会进入普通聊天的可选集合。
def public_model_profiles(data: dict, config: object) -> dict:
    from .model_oauth_schema import has_credential

    rows = []
    for profile_id, row in data["profiles"].items():
        provider = data["providers"][row["provider_id"]]
        try:
            resolved_model(data, profile_id, capability=row["capability"])
            available = True
        except ModelProfileError:
            available = False
        rows.append({"id": profile_id, **row, "api_base": provider["api_base"],
                     "provider_name": provider["display_name"], "has_key": bool(provider["api_key"]),
                     "auth_mode": provider.get("auth", {}).get("mode", "api_key"),
                     "available": available and row["capability"] == "agentic",
                     "available_for": [row["capability"]] if available else []})
    providers = [{"id": key, **{field: row[field] for field in (
        "display_name", "api_base", "enabled", "capabilities", "session_header")},
        "has_key": bool(row["api_key"]), "header_names": sorted(row["custom_headers"]),
        "auth_mode": row.get("auth", {}).get("mode", "api_key"), "signed_in": bool(row.get("auth") and has_credential(row))}
        for key, row in data["providers"].items()]
    return {"ok": True, "selected": data["selected"], "profiles": rows, "providers": providers}


# LLM: 只给经本入口的 decision_read（本地与 Gateway TUI 的决策菜单）附加近 24 小时的点位诊断；模型侧（含飞书等 IM 对话）
#   看 audit_records topic=decision 的同一份 point_diagnostics。begin_decision_stage 与 user_config 的设置读取不走这里，
#   决策热路径不多读文件。诊断只读 decision_reach_counts 与决策结果日志的同窗口行，读不到 effective 视图时原样返回。
#   结果类别计数取 decision_outcome_summary 的 result_categories_by_point（按 24 小时窗口全部行逐点归，含 dropped 补充行），
#   与审计诊断共用同一来源，不再由本文件按 recent 行自归。
# 函数用途: 在决策设置读取结果上附加每个点位“最近检查几次、调用几次、为什么没触发、结果是什么类别”。
def _with_point_diagnostics(agent: object, result: dict) -> dict:
    if not isinstance(result, dict) or not isinstance(result.get("effective"), dict):
        return result
    from ..conversation.decision_outcome_log import decision_outcome_summary
    from ..conversation.decision_reach_counts import (
        decision_point_diagnostics,
        decision_reach_summary,
    )
    from .decision_settings_schema import POINTS

    since = time.time() - 86400
    home_paths = getattr(agent, "home_paths", None)
    reach = decision_reach_summary(home_paths, since=since)
    outcomes = decision_outcome_summary(home_paths, since=since, thread_ids=None)
    categories = outcomes.get("result_categories_by_point") or {}
    modes = {point: row.get("effective_mode") for point, row in (result["effective"].get("points") or {}).items()}
    return {**result, "point_diagnostics": decision_point_diagnostics(POINTS, modes, reach, categories),
            "diagnostics_window_hours": 24}


class ModelSelectionConflict(ModelProfileError):
    """条件写入未开始，调用方需读回原窗口再决定是否重新提交。"""

    def __init__(self, field: str, expected: object, actual: object):
        super().__init__(f"模型选择条件 {field} 不符（预期 {expected!r}，当前 {actual!r}）。请读取本窗口模型列表后重新确认。")
        self.field = field


def _select_model(agent, payload, thread_id, *, blocking, selection_authority_check):
    from .thread_model_selection import thread_model_profile_id

    if not thread_id:
        raise ModelProfileError("选择模型需要当前会话；修改新会话默认值请使用 set_default。")
    profile_id = str(payload.get("profile_id") or "")
    expected_thread = payload.get("expected_thread_id")
    expected_provider = payload.get("expected_provider_id")
    expected_revision = payload.get("expected_revision")
    if expected_thread is not None and (type(expected_thread) is not str or not expected_thread):
        raise ModelProfileError("expected_thread_id 必须是模型列表返回的非空线程编号。")
    if expected_provider is not None and (type(expected_provider) is not str or not expected_provider):
        raise ModelProfileError("expected_provider_id 必须是模型列表返回的非空服务商编号。")
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        raise ModelProfileError("expected_revision 必须是模型列表返回的非负整数。")
    if expected_thread is not None and expected_thread != thread_id:
        raise ModelSelectionConflict("expected_thread_id", expected_thread, thread_id)

    path = model_profiles_path(agent.home_paths)
    with group_capability_guard(agent, "assistant.configure", thread_id=thread_id, blocking=blocking):
        # 目录与线程保持原加锁顺序；锁内完成条件核验及原线程 CAS，不进行网络操作。
        # 卡片冻结的是完整目录。将其版本检查放在选择原事务内，只获取一次目录锁。
        lock_scope = profile_id if selection_authority_check is None else "default"
        with _locked_model_catalogs(agent, lock_scope, blocking=blocking):
            if selection_authority_check is not None:
                selection_authority_check()
            data = read_model_profiles(path)
            if expected_provider is not None:
                chosen = _default_for_owner(agent) if profile_id == "default" else profile_id
                provider = (shared_model_provider_id(agent.home_paths, chosen) if shared_profile_key(chosen)
                            else data["profiles"].get(chosen, {}).get("provider_id"))
                if provider != expected_provider:
                    raise ModelSelectionConflict("expected_provider_id", expected_provider, provider)
            if expected_revision is not None:
                actual = agent.conversation_store.threads.require(thread_id).model_selection_revision
                if actual != expected_revision:
                    raise ModelSelectionConflict("expected_revision", expected_revision, actual)
            else:
                # 旧线程在首次无条件选择前沿原语义物化默认。
                thread_model_profile_id(agent, thread_id, blocking=blocking)
            thread_model_profile_id(agent, thread_id, select=profile_id, expected_revision=expected_revision, blocking=blocking)
            return _model_selection_projection(agent, data, thread_id, blocking=blocking)


# LLM: 手动群目录写入先持原群授权策略锁；自动 seed/增强物化不走此手动门。select 只改 thread，set_default 只改未来默认，set_shared 只改管理员发布引用，
#   set_initial 只改共享目录里的初始模型；select 可携带 expected_revision 原线程 CAS，save_profile 显式编辑独立连接；add_models 按连接批量新增。
# LLM: blocking=False只由原C完整逻辑事务在T外层传入；同一目录/群/线程锁和原CAS不改，不授予新的操作或网络权限。
# 函数用途: 管理模型与决策设置；决策操作不初始化生成选择，网络只在显式认证/目录/连接测试时发生，回执不含令牌。
def execute_model_profile_operation(
    agent: object, operation: str, payload: dict, *, thread_id: str = "", blocking: bool = True, read_only: bool = False,
    selection_authority_check: Callable[[], None] | None = None,
) -> dict:
    lock_options = {} if blocking else {"blocking": False}
    if read_only and operation not in {"list", "decision_read", "decision_models", "auth_status", "auth_parameters"}:
        raise ModelProfileError("当前模型入口只接受只读查询。")
    read_options = {"blocking": False} if read_only else {}
    decision_operations = {"decision_read": "read", "decision_patch": "patch", "decision_reset": "reset"}
    if operation in decision_operations:
        from .decision_settings import execute_decision_settings_operation

        result = execute_decision_settings_operation(agent, decision_operations[operation], payload.get("decision", {}), thread_id=thread_id, **read_options)
        return _with_point_diagnostics(agent, result) if operation == "decision_read" else result
    if operation == "decision_models":
        from .decision_settings import execute_decision_settings_operation

        execute_decision_settings_operation(agent, "read", payload.get("decision", {}), thread_id=thread_id, **read_options)
        view = _model_selection_projection(agent, read_model_profiles(model_profiles_path(agent.home_paths)), "")
        return {"ok": True, "scope": "owner", "profiles": [row for row in view["profiles"] if row.get("capability") == "decision"],
                **({"warning": view["warning"]} if view.get("warning") else {})}
    if operation == "decision_probe":
        from .decision_probe import probe_decision_model

        return probe_decision_model(agent, payload, thread_id=thread_id)
    path = model_profiles_path(agent.home_paths)
    if operation == "select":
        return _select_model(agent, payload, thread_id, blocking=blocking,
                             selection_authority_check=selection_authority_check)
    if thread_id and operation != "list":
        from .thread_model_selection import _require_owner, thread_model_profile_id

        if read_only:
            _require_owner(agent, agent.conversation_store.threads.require(thread_id))
        else:
            thread_model_profile_id(agent, thread_id, **lock_options)
    if operation == "set_shared":
        set_shared_profile(agent, payload.get("profile_id"), payload.get("enabled"))
        operation = "list"
    if operation == "set_initial":
        set_initial_profile(agent, payload.get("profile_id"))
        operation = "list"
    if operation == "list":
        return _model_selection_projection(agent, read_model_profiles(path), thread_id, read_only=read_only, **lock_options)
    if operation in {"auth_start", "auth_poll", "auth_status", "auth_parameters", "auth_cancel", "auth_logout",
                     "auth_browser_start", "auth_browser_complete"}:
        from .model_oauth import execute_oauth

        return execute_oauth(agent, operation, payload, read_only=read_only)
    if operation in {"discover", "probe"}:
        from .model_provider_network import execute_provider_network

        return execute_provider_network(agent, read_model_profiles(path), operation, payload)
    from .model_provider_operations import mutate_profiles

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    added = None
    with group_capability_guard(agent, "assistant.configure", thread_id=thread_id, **lock_options), locked_json_path(path, **lock_options):
        data = read_model_profiles(path)
        check = _WRITE_CHECK.get()
        before = deepcopy(data) if check is not None else None
        selected = str(payload.get("profile_id") or "")
        if operation == "set_default" and shared_profile_key(selected):
            resolve_shared_model(agent.home_paths, selected)
            data["selected"] = selected
        else:
            added = mutate_profiles(data, "select" if operation == "set_default" else operation, payload)
        if check is not None:
            check(before, data)
        _save_profiles(path, data)
    result = _model_selection_projection(agent, data, thread_id, **lock_options)
    return {**result, "added_models": added} if operation == "add_models" else result


# LLM: 列表可能沿原线程选择懒物化；C复用原非阻塞模式，不能把展示误当无副作用。
# LLM: 列表只含私有及显式共享公开字段；选择编号、版本与保存时间取同一原线程快照，不能拼接不同版本。
# 函数用途: 为菜单和只读自我目录说明会话、默认、共享及来源完整性，不显示其它用户私有模型。
def _model_selection_projection(
    agent: object, data: dict, thread_id: str, *, blocking: bool = True, read_only: bool = False,
) -> dict:
    from ..user_space.approval_mode import is_permission_admin

    result = public_model_profiles(data, agent.config)
    result["inventory_status"] = {"private": "complete", "shared": "complete"}
    try:
        shared = public_shared_profiles(agent.home_paths)
        initial = initial_profile_key(agent.home_paths)
    except (ModelProfileError, OSError):
        shared, initial = [], ""
        result["inventory_status"]["shared"] = "unavailable"
        result["warning"] = "共享模型目录暂不可用；仍可选择自己的私有模型或显式部署配置。"
    result["can_share"] = is_permission_admin(agent.home_paths)
    result["initial_profile"] = initial
    if result["can_share"]:
        shared_keys = {shared_profile_key(row["id"]) for row in shared}
        for row in result["profiles"]:
            row["shared_enabled"] = row["id"] in shared_keys
            row["initial_for_others"] = "shared:" + row["id"] == initial
    elif initial:
        _use_initial_default(result, shared, initial)
    result["profiles"].extend(shared)
    result.update(default_selected=data["selected"], selection_scope="thread" if thread_id else "owner_default",
                  thread_id=thread_id)
    if thread_id:
        from .thread_model_selection import (
            _require_owner,
            read_thread_model_profile_id,
            thread_model_profile_id,
        )

        thread = agent.conversation_store.threads.require(thread_id)
        if read_only:
            selected = read_thread_model_profile_id(agent, thread, owner_default=data["selected"])
        else:
            _require_owner(agent, thread)
            if not thread.model_profile_id:
                thread_model_profile_id(agent, thread_id, blocking=blocking)
                thread = agent.conversation_store.threads.require(thread_id)
            selected = thread.model_profile_id
        result.update(selected=selected, selection_revision=thread.model_selection_revision,
                      saved_at=thread.model_selection_selected_at, adoption_status="pending")
    selected_row = next((row for row in result["profiles"] if row["id"] == result["selected"]), {})
    result["selection_available"] = bool(selected_row and selected_row.get("available", True))
    result["selected_provider_id"] = selected_row.get("provider_id")
    if not result["selection_available"]:
        # 共享目录读不出时管理员初始模型无从判定；保留目录不可用提示，不能误报成“尚未配置模型”。
        result["warning"] = (result["warning"]
                             if result["selected"] == "default" and result["inventory_status"]["shared"] == "unavailable"
                             else "管理员指定的初始模型暂不可用，请在 /model 另选模型；系统没有自动切换到其他模型。"
                             if result["selected"] == "default" and initial and not result["can_share"]
                             else "尚未配置模型，请先通过 /model 新增并选择模型。" if result["selected"] == "default"
                             else "本会话选定模型已不可用，请重新选择；系统没有自动切换到其他模型。")
    return result


# LLM: 只给普通用户：default 行换成管理员初始模型的公开字段（default_source=admin_initial），可用性沿共享行；
#   原模型已删除（共享行不再展示）时显示为不可用，与运行时明确报错一致。部署默认行此时不再展示给普通用户。
# 函数用途: 让普通用户在 /model 和 IM 的模型列表里看到"默认"实际会用哪个模型。
def _use_initial_default(result: dict, shared: list[dict], initial: str) -> None:
    row = next((row for row in shared if row["id"] == initial), None)
    default = {key: value for key, value in (row or {}).items() if key != "shared"} or {
        "model_name": "管理员指定的初始模型（原配置已删除）", "model_backend": "", "model_context_window_tokens": 0,
        "available": False, "available_for": []}
    default.update(id="default", default_source="admin_initial", api_base="（管理员指定的初始模型）")
    result["profiles"] = [default, *(row for row in result["profiles"] if row["id"] != "default")]


# LLM: provider/model/secret/protocol 仍按原引用整组冻结；可选宿主捕获仅复制本次已读公开选择与决策设置，不另读目录。
#   捕获记录的是选择引用本身（default 仍记 default）；普通用户的 default 在管理员指定初始模型时解析为该共享引用。
#   capability 显式声明用途（agentic/embedding/decision），决定档案能力校验，默认 agentic 保持现有消费者行为不变。
# 函数用途: 从原Agent取部署默认和home后委托唯一解析叶，片内覆盖不会污染默认值。
def selected_model_config(agent: object, *, profile_id: str | None = None, capability: str = "agentic"):
    from .model_scope import deployment_model_config

    return selected_model_config_for_resources(
        deployment_model_config(agent), agent.home_paths, profile_id=profile_id, capability=capability,
    )


# LLM: 正式目录、捕获、共享与凭据沿唯一算法；只有单元测试显式传入无 Home 的内存 echo 才原样返回，不是正式目录旁路。
#   仅在独立来源浅副本上更新模型条目，保留文件基线及明确作用域覆盖。
# 函数用途: 从真实配置和owner home解析指定用途的模型档案，保持默认选择与读取捕获语义。
def selected_model_config_for_resources(base_config: object, home_paths: object, *,
                                        profile_id: str | None = None, capability: str = "agentic"):
    if home_paths is None:
        if profile_id not in (None, "default") or capability != "agentic":
            raise ModelProfileError("无 Home 的内存测试桩不能引用正式模型目录。", reason="profile_not_found")
        return base_config if getattr(base_config, "model_backend", "") == "echo" else _unconfigured_model_projection(base_config)
    data = read_model_profiles(model_profiles_path(home_paths))
    selected = data["selected"] if profile_id is None else profile_id
    captured = _SELECTED_MODEL_READ.get()
    if captured is not None and not captured:
        captured.append(SelectedModelRead(selected, deepcopy(data["decision_settings"])))
    if selected == "default":
        selected = _default_for_owner_for_home(home_paths)
        if selected == "default":
            return _unconfigured_model_projection(base_config)
    row = _resolved_profile_for_home(home_paths, data, selected, capability=capability)
    # 未声明容量和采样保持未知/不发送；环境来源与凭据一同来自本次解析。
    config = replace(base_config, **row)
    # 输出上限不在这里夹取（后端工厂按 effective_max_output_tokens 统一处理）；max_tokens 仍按模型档案优先级冻结，
    # 任务级覆盖配置改不动它，与原行为一致。
    fields = {*row, "api_key_env", "max_tokens"}
    sources = getattr(config, "config_sources", {})
    config.config_sources = copy(sources) if isinstance(sources, dict) else {}
    config.config_sources.update({key: {
        "source": "owner_model_profile", "priority": 90, "profile_id": selected,
    } for key in fields})
    return config


# LLM: 管理员 default 表示尚未选择目录模型，不回落内存 echo；普通用户的初始模型仍按管理员显式共享解析。
#   撤销共享会清除初始引用并回到未配置；原模型被删或目录损坏均明确报错。只读。
# 函数用途: 从原代理委托显式目录解析叶，保留管理员初始共享与未配置边界。
def _default_for_owner(agent: object) -> str:
    return _default_for_owner_for_home(agent.home_paths)


# LLM: owner默认只读原admin/initial共享引用；不从配置或模型正文重判身份，旧Agent入口委托此唯一纯叶。
# 函数用途: 为显式home保留管理员部署默认和普通用户初始共享模型的原选择规则。
def _default_for_owner_for_home(home_paths: object) -> str:
    from ..user_space.approval_mode import is_permission_admin

    if is_permission_admin(home_paths):
        return "default"
    return initial_profile_key(home_paths) or "default"


# LLM: 解析本 owner 或已授权共享的指定用途；不存在给出结构化原因，OAuth 路径由可信 home 生成，不接受客户端指定。
# 函数用途: 将原Agent的home交给唯一档案解析叶，保能力校验和OAuth路径。
def _resolved_profile(agent: object, data: dict, selected: str, *, capability: str = "agentic") -> dict:
    return _resolved_profile_for_home(agent.home_paths, data, selected, capability=capability)


# LLM: 本地和共享引用共用原能力/凭据解析，model_auth_ref仍锚定真实owner目录；不写目录或回退模型。
# 函数用途: 用明确home解析一个已有档案，保持共享授权与OAuth引用路径。
def _resolved_profile_for_home(home_paths: object, data: dict, selected: str, *, capability: str = "agentic") -> dict:
    if shared_profile_key(selected):
        return resolve_shared_model(home_paths, selected, capability=capability)
    if selected not in data["profiles"]:
        raise ModelProfileError("任务原模型配置已不存在，不能静默换成其它模型。", reason="profile_not_found")
    row = resolved_model(data, selected, capability=capability)
    if row.get("model_auth_ref"):
        row["model_auth_ref"]["path"] = str(model_profiles_path(home_paths))
    return row


# LLM: 子代理 model 只解析有权引用的 agentic 用途；decision 同名不制造歧义，显式错误编号不能换选。
#   09-30 用户要求：显式指定时，管理员可选自己目录里的任意模型；普通用户只能选自己添加的模型（管理员共享的引用
#   和按名匹配都不算），想用管理员开放的模型就省略 model 继承父级（父级会话本来就能用）。权限只看宿主 owner 身份。
# 函数用途: 找到子代理的生成模型；普通用户只认自己的模型，决策、未知或越权配置在创建前拒绝。
def resolve_child_model_profile(agent: object, model: object) -> str:
    from ..user_space.approval_mode import is_permission_admin

    if not isinstance(model, str) or not model.strip():
        raise ModelProfileError("子代理 model 请填写 /model 中已新增的模型名称或配置编号；省略则继承父级。")
    data = read_model_profiles(model_profiles_path(agent.home_paths))
    profiles = data["profiles"]
    model = model.strip()
    admin = is_permission_admin(agent.home_paths)
    if shared_profile_key(model) and not admin:
        raise ModelProfileError("普通用户派子代理只能指定自己添加的模型；想用管理员开放的模型，请省略 model（子代理继承当前会话的模型）。")
    permitted = _child_model_scope(agent, data)
    if model in profiles or shared_profile_key(model):
        _resolved_profile(agent, data, model)
        _require_child_model_allowed(model, permitted)
        return model
    rows = public_model_profiles(data, agent.config)["profiles"]
    if admin:
        rows.extend(public_shared_profiles(agent.home_paths))
    # 先核授权再按来源去重：只准 shared 引用时，不能用同源私有编号替换它。
    by_source = {}
    for row in rows:
        ref = row["id"]
        if "agentic" in row["available_for"] and (permitted is None or ref in permitted):
            by_source.setdefault(shared_profile_key(ref) or ref, {"id": ref, "model_name": row["model_name"]})
    available = list(by_source.values())
    matches = [row["id"] for row in available if row["model_name"] == model]
    if len(matches) == 1:
        _resolved_profile(agent, data, matches[0])
        _require_child_model_allowed(matches[0], permitted)
        return matches[0]
    if matches:
        reason = "模型名称有多个配置，请使用编号。"
    elif permitted is not None:
        reason = "当前父会话允许范围内没有这个可用模型；请省略 model 继承父级。"
    else:
        reason = "当前用户尚未新增或启用这个模型，请通过 /model 核实配置，或省略 model 继承父级。"
    raise ModelProfileError(reason + " 可用配置：" + json.dumps(available, ensure_ascii=False))


def _scheduler_fixed_profile(task: object) -> str:
    ref = (getattr(task, "attributes", None) or {}).get("host_model_profile.v1")
    fixed_profile = ref.get("scheduler_fixed_profile_id", "") if isinstance(ref, dict) else ""
    if not isinstance(fixed_profile, str):
        raise ModelProfileError("子代理原定时模型授权引用损坏。")
    return fixed_profile


# LLM: 递归 runner 的会话链接仍拥有根工作目录，选模先取已登记直接父线程；主轮和预检才使用会话链接，标签仅作诊断。
# 函数用途: 返回当前父会话的 canonical 编号；脱离会话或调度固定绑定保留原继承路径。
def _inheritance_parent(agent: object, *, require_run_identity: bool = False) -> tuple[str, str]:
    from ..conversation.authority import current_conversation_task_attributes
    from ..runtime_context import current_subagent_run_id
    from .model_scope import current_model_selection

    run_id = current_subagent_run_id(agent)
    manager = getattr(agent, "subagents", None)
    if run_id and manager is not None:
        try:
            task = manager.load(run_id)
        except (FileNotFoundError, KeyError):
            # 父运行尚未登记时继续检查原调度/会话绑定，其它读取错误保持可见。
            task = None
        thread_id = getattr(task, "agent_thread_id", "")
        if isinstance(thread_id, str) and thread_id.strip():
            return thread_id.strip(), _scheduler_fixed_profile(task)
    if run_id and require_run_identity:
        raise ModelProfileError("当前子代理的规范父线程缺失，不能核实跨档授权。请省略 model 继承会话选择。")
    # 调度执行线程不是选模来源；固定策略保留片内配置，继承策略只读原会话。
    selection = current_model_selection(agent)
    if selection is not None:
        if selection.selection_source == "scheduler_fixed":
            return "", selection.profile_id
        if selection.selection_source == "scheduler_inherit":
            return selection.selection_thread_id, ""
    attrs = current_conversation_task_attributes(agent)
    thread_id = attrs.get("conversation_thread_id")
    if isinstance(thread_id, str) and thread_id.strip():
        return thread_id.strip(), ""
    # Gateway 预检在生成 RunParams 前已建立同线程的选择快照；只借线程身份，不能借快照中的旧模型编号。
    return (selection.thread_id if selection is not None and selection.selection_source == "thread" else ""), ""


def _child_model_scope(
    agent: object, data: dict, *, parent_thread_id: str | None = None, child_task: object = None,
) -> frozenset[str] | None:
    """只看宿主的直接父级、规范谱系和已校验的决策设置。缺失谱系不授予跨档。"""
    from .decision_settings import _load_thread
    from .decision_settings_schema import CHILD_MODEL_CANDIDATES_KEY
    from .model_scope import current_model_selection

    owner_ids = data["decision_settings"]["overrides"].get(CHILD_MODEL_CANDIDATES_KEY)
    allowed = frozenset(owner_ids) if owner_ids else None
    parent_profile = ""
    # 首请求核对已登记任务的原固定档，不能借当下执行者的上下文。
    fixed_profile = _scheduler_fixed_profile(child_task) if child_task is not None else ""
    if parent_thread_id is None:
        parent_thread_id, fixed_profile = _inheritance_parent(agent, require_run_identity=True)
        if not parent_thread_id and fixed_profile:
            parent_thread_id = current_model_selection(agent).thread_id
    lineage = []
    child_thread_id = getattr(child_task, "agent_thread_id", "")
    seen = {child_thread_id} if child_thread_id else set()
    while parent_thread_id:
        if parent_thread_id in seen:
            raise ModelProfileError("子代理的父线程谱系包含循环，无法核实模型授权。请检查父运行绑定。")
        seen.add(parent_thread_id)
        thread = _load_thread(agent, parent_thread_id)
        if not lineage:
            parent_profile = thread.model_profile_id
        lineage.append(thread)
        if thread.metadata.get("thread_kind") != "agent":
            break
        parent_thread_id = thread.metadata.get("parent_agent_thread_id")
    # 从根向直接父级缩小范围；下级的新名单不能替一个未授权另选的上级解锁。
    for thread in reversed(lineage):
        thread_ids = thread.decision_settings["overrides"].get(CHILD_MODEL_CANDIDATES_KEY)
        if thread_ids:
            allowed = frozenset(thread_ids) if allowed is None else allowed.intersection(thread_ids)
        elif not fixed_profile and thread.model_selection_source == "explicit" and allowed is None:
            allowed = frozenset((thread.model_profile_id,))
    if fixed_profile:
        # 定时固定档始终可继承。祖先显式选用的普通档案不能成为隐式候选。
        return (allowed or frozenset()).union((fixed_profile,))
    if allowed is None:
        return None
    # 原父档始终可继承，白名单只授权另选；子孙不能靠再派工放宽祖先约束。
    return (allowed or frozenset()).union((parent_profile,) if parent_profile else ())


class _ChildModelScopeDenied(ModelProfileError):
    error_code = "TOOL_PERMISSION_DENIED"


def _require_child_model_allowed(profile_id: str, allowed: frozenset[str] | None) -> None:
    if allowed is not None and profile_id not in allowed:
        raise _ChildModelScopeDenied(
            f"items[].model 对应的档案 {profile_id} 超出父会话的子代理模型授权。该批尚未创建。"
            "请省略 model 继承父档；需要另选时，请由用户在决策设置的「子代理执行模型候选」中授权该档案编号。",
            reason="child_model_scope_denied",
        )


# LLM: 交叉核对仅是宿主预检材料，不是模型引用或去重账；最终初始化前移除，任务持久属性和公开 DTO 不增加字段。
# 函数用途: 消费这次准备的诊断，不输出配置正文或凭据，也不跨创建缓存。
def emit_model_inheritance_diagnostic(attrs: dict) -> None:
    diagnostic = attrs.pop("host_model_inheritance_diagnostic.v1", None)
    if not isinstance(diagnostic, list) or len(diagnostic) != 3:
        return
    logging.getLogger(__name__).warning(
        "MODEL_INHERITANCE_LABEL_MISMATCH parent_thread_id=%s canonical_profile_id=%s label_profile_id=%s",
        *diagnostic,
    )


# LLM: 宿主属性先移除伪造值；显式 model 仍走原解析器，普通继承以父线程为权威，不随标签或 owner 默认漂移。
# 函数用途: 在 child 创建前记录选定模型，子孙和恢复引用创建时模型而不随父会话后续切换。
def inherit_model_profile(attrs: dict, agent: object, *, model: object = None, emit_diagnostic: bool = True) -> None:
    attrs.pop("host_model_profile.v1", None)
    attrs.pop("host_model_inheritance_diagnostic.v1", None)
    attrs.pop("host_model_selection_source", None)
    parent_thread_id, fixed_profile = _inheritance_parent(agent)
    ref = {"scheduler_fixed_profile_id": fixed_profile} if fixed_profile else {}
    if model is not None and model != "":
        attrs["host_model_profile.v1"] = {**ref, "profile_id": resolve_child_model_profile(agent, model)}
        attrs["host_model_selection_source"] = "explicit"
        return
    sources = getattr(getattr(agent, "config", None), "config_sources", {})
    source = sources.get("model_name", {}) if isinstance(sources, dict) else {}
    selected = source.get("profile_id") if source.get("source") == "owner_model_profile" else "default"
    if fixed_profile and not parent_thread_id:
        selected = fixed_profile
    if parent_thread_id and getattr(agent, "conversation_store", None) is not None:
        from .thread_model_selection import thread_model_profile_id

        canonical = thread_model_profile_id(agent, parent_thread_id)
        if canonical != (selected or "default"):
            attrs["host_model_inheritance_diagnostic.v1"] = [parent_thread_id, canonical, selected or "default"]
        selected = canonical
        if fixed_profile and canonical != fixed_profile:
            data = read_model_profiles(model_profiles_path(agent.home_paths))
            allowed = _child_model_scope(agent, data)
            if allowed is not None and canonical not in allowed:
                # 撤销只影响此后创建的任务。原父线程的已选档案保持原来的执行绑定。
                selected = fixed_profile
    if emit_diagnostic:
        emit_model_inheritance_diagnostic(attrs)
    attrs["host_model_profile.v1"] = {**ref, "profile_id": selected or "default"}


# LLM: 任务先经 owner/dispatch 授权；冻结引用仅按 inherited 来源初始化空 child，不进入手动群配置门、不覆盖已有选择。
# 函数用途: 给重启后的子代理恢复其独立线程模型；父会话后续切换不会覆盖子代理。
def inherited_model_config(agent: object, task: object):
    attrs = getattr(task, "attributes", {}) or {}
    ref = attrs.get("host_model_profile.v1")
    if ref is not None and (not isinstance(ref, dict) or not isinstance(ref.get("profile_id"), str)):
        raise ModelProfileError("子代理模型配置引用损坏。")
    profile_id = ref["profile_id"] if ref is not None else "default"
    store = getattr(agent, "conversation_store", None)
    thread_id = str(getattr(task, "agent_thread_id", "") or "")
    thread = store.threads.load(thread_id) if store is not None and thread_id else None
    if thread is not None:
        from .thread_model_selection import initialize_inherited_thread_model, thread_model_config

        if not thread.model_profile_id:
            initialize_inherited_thread_model(agent, thread_id, profile_id,
                                              explicit=attrs.get("host_model_selection_source") == "explicit")
        return thread_model_config(agent, thread_id)
    return selected_model_config(agent, profile_id=profile_id)
