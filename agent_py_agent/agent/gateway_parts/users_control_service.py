# LLM: 管理入口只认已认证 local/main，沿原 LocalUserStore/Lifecycle；兼容旧操作对象与 c1 原生密码接口，不建立第二账号库。
# 模块用途: 为 Gateway、IM、direct 和管理员代理提供同源用户管理，回执只输出公开字段。
from __future__ import annotations

import inspect
import os
import shlex
import sqlite3
import uuid
from pathlib import Path

from ..conversation.control_commands import ConversationControlResult
from ..plugin_host.errors import HostAPIError
from ..session_lock.passwords import hash_password, validate_password_policy
from ..user_space.approval_mode import is_permission_admin
from ..user_space.local_user_lifecycle import LocalUserLifecycle, LocalUserOperation, now_utc
from ..user_space.local_user_store import LocalUserStore, parse_local_user, validate_local_user_id
from ..user_space.owner_admin_controls import (
    _validate_change,
    list_local_user_ids,
    read_owner_admin_controls,
    set_owner_admin_controls,
)
from ..user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home

_PUBLIC_FIELDS = frozenset({"user_id", "status", "revision", "display_name", "created_at", "updated_at",
                            "quota_revision", "has_running_work", "has_password", "owner"})
_USER_ACTIONS = frozenset({"create_user", "list_users", "get_user", "set_user_password", "enable_user", "disable_user"})
FEISHU_LOGIN_USERNAME_OPERATIONS = {
    "feishu-info": "get_feishu_login_username",
    "feishu-bind": "set_feishu_login_username",
    "feishu-clear": "clear_feishu_login_username",
}
FEISHU_LOGIN_USERNAME_READ_ACTION = FEISHU_LOGIN_USERNAME_OPERATIONS["feishu-info"]


# LLM: 仅在 create 已成功返回后构造；后续写入失败不代表账号未创建，不删除账号或猜测失败步骤是否已经提交。
# 类用途: 明确交代账号已创建、初始化阶段未确认及不重复创建的补完动作。
class LocalUserInitializationIncomplete(HostAPIError):
    # LLM: 公开内容只含已校验 UID、固定阶段及动作名，不保留底层异常、密码或散列。
    # 函数用途: 保存部分创建的安全恢复信息。
    def __init__(self, uid, stage, pending_actions):
        super().__init__("USER_INITIALIZATION_INCOMPLETE", 409, outcome="unknown",
                         message="账号已创建，但初始化尚未确认；请按回执补完，不要重复创建。")
        self.public_details = {"account_created": True, "owner_id": f"local/{uid}",
            "initialization_stage": stage, "stage_outcome": "unconfirmed", "pending_actions": list(pending_actions)}


# LLM: owner_id 只能是同一普通本地 UID 的显式别名；同时提供 user_id 时必须一致，不允许目标偷换。
# 函数用途: 将管理参数归一为一个经过严格校验的本地用户名。
def local_user_id(params):
    refs = [params[key] for key in ("user_id", "owner_id") if key in params]
    ids = []
    for ref in refs:
        if type(ref) is not str:
            raise ValueError("invalid user reference")
        parts = ref.strip().split("/")
        if parts[:2] == ["local", "users"] and len(parts) == 3:
            ref = parts[2]
        elif parts[:1] == ["local"] and len(parts) == 2:
            ref = parts[1]
        elif len(parts) != 1:
            raise ValueError("invalid user reference")
        ids.append(validate_local_user_id(ref.strip()))
    if not ids or len(set(ids)) != 1:
        raise ValueError("conflicting user reference")
    return ids[0]


# LLM: 从同一次权威记录构建白名单公开视图；public_view 存在时复用，不允许 hash 或内部回执进入输出。
# 函数用途: 展示普通账号状态、密码是否设置和规范 Owner ID。
def local_user_view(store, uid):
    record = store.read_record(uid)
    if record is None:
        raise HostAPIError("USER_NOT_FOUND", 404)
    user = parse_local_user(record["user"], uid)
    public = user.public_view() if hasattr(user, "public_view") else user.to_dict()
    view = {key: value for key, value in public.items() if key in _PUBLIC_FIELDS}
    view.update(owner_id=f"local/{uid}", has_password=bool(public.get("has_password", record["user"].get("password_hash"))))
    return view


# LLM: 只按实际签名适配 operation 或 c1 的幂等键/actor 参数；不捕获 TypeError 后重做副作用。
# 函数用途: 将同一管理员操作交给当前版本的原生生命周期方法。
def _lifecycle_call(lifecycle, action, uid, arguments=None):
    method = getattr(lifecycle, action)
    parameters = inspect.signature(method).parameters
    key = uuid.uuid4().hex
    options = {"operation": LocalUserOperation("admin-controls", "0" * 64, key), "idempotency_key": key,
               "actor_owner": OwnerIdentity.local_main(), **(arguments or {})}
    if "quotas" in parameters and "quota" in options:
        options["quotas"] = options.pop("quota")
    return method(uid, **{name: value for name, value in options.items() if name in parameters})


# LLM: 优先复用 c1 原生 set_password；旧版仅在原用户锁内 CAS 修订与原子保存 hash，慢哈希在锁外。
# 函数用途: 设置登录密码，不保存或返回密码明文。
def set_local_user_password(lifecycle, uid, password):
    if type(password) is not str:
        raise ValueError("password required")
    validate_password_policy(password)
    user = lifecycle.store.get(uid)
    if user is None:
        raise HostAPIError("USER_NOT_FOUND", 404)
    if hasattr(lifecycle, "set_password"):
        return _lifecycle_call(lifecycle, "set_password", uid, {"password": password, "expected_revision": user.revision})
    hashed = hash_password(password)
    store = lifecycle.store
    with store.locked(("local_users", f"{uid}.json")):
        record = store.read_record(uid)
        if record is None or record["user"]["revision"] != user.revision:
            raise HostAPIError("REVISION_CONFLICT", 409)
        record["user"].update(password_hash=hashed, revision=user.revision + 1, updated_at=now_utc())
        store.save(uid, record)


_DEFAULT_SET_LOCAL_USER_PASSWORD = set_local_user_password


# LLM: 创建前校验密码、展示名、配额和控制；旧接口后续改密失败明确报告已创建及补完动作，不盲目回滚并发数据。
# 函数用途: 用原事务创建用户，并按当前生命周期版本设置初始密码。
def _create_user(lifecycle, uid, params):
    from ..user_space.owner_quota import LocalUserQuotaLimits
    password = params.get("password")
    if password is not None:
        if type(password) is not str:
            raise ValueError("invalid password")
        validate_password_policy(password)
    display = params.get("display_name", "")
    if type(display) is not str or len(display) > 80:
        raise ValueError("invalid display name")
    quota = params.get("quotas")
    LocalUserQuotaLimits.parse(quota)
    arguments = {"display_name": display, "quota": quota}
    native_password = (
        "password" in inspect.signature(lifecycle.create).parameters
        and set_local_user_password is _DEFAULT_SET_LOCAL_USER_PASSWORD
    )
    if native_password:
        arguments["password"] = password
    _lifecycle_call(lifecycle, "create", uid, arguments)
    if password is not None and not native_password:
        try:
            set_local_user_password(lifecycle, uid, password)
        except (ValueError, OSError) as exc:
            pending = ["set_user_password"] + (["set_controls"] if params.get("controls") is not None else [])
            raise LocalUserInitializationIncomplete(uid, "password", pending) from exc


# LLM: store 是账号唯一权威；构造器只在声明支持时接收 gateway_root，让合入 c1 后使用原生任务/唤醒撤销。
# 函数用途: 创建兼容当前基线和 c1 的生命周期服务。
def _lifecycle(store, gateway_root):
    options = {"gateway_root": gateway_root} if "gateway_root" in inspect.signature(LocalUserLifecycle).parameters else {}
    return LocalUserLifecycle(store, **options)


# LLM: 再核可信管理员门及原全局治理拒门；账号与 policy 保持原权威，创建后控制失败返回部分完成，不冒充无副作用。
# 函数用途: 为斜杠命令与管理员工具执行同一用户管理动作，返回不含秘密的结构化结果。
def manage_local_users(home, action, params, *, gateway_root=None):
    if not is_permission_admin(home):
        raise PermissionError("administrator required")
    if action not in _USER_ACTIONS:
        raise ValueError("invalid user action")
    store = LocalUserStore(home.root)
    if action == "list_users":
        users = []
        for uid in list_local_user_ids(home):
            target = home_paths_with_owner(home, store.owner_home(uid))
            users.append({**local_user_view(store, uid), "controls": read_owner_admin_controls(target)})
        return {"ok": True, "action": action, "users": users}
    uid = local_user_id(params)
    target = home_paths_with_owner(home, store.owner_home(uid))
    controls = params.get("controls")
    if controls is not None:
        _validate_change(home, target, controls)
    lifecycle = _lifecycle(store, gateway_root)
    if action == "create_user":
        _create_user(lifecycle, uid, params)
        if controls is not None:
            try:
                set_owner_admin_controls(home, target, controls, actor="local/main")
            except (ValueError, OSError) as exc:
                raise LocalUserInitializationIncomplete(uid, "controls", ["set_controls"]) from exc
    elif action == "set_user_password":
        set_local_user_password(lifecycle, uid, params.get("password"))
    elif action in {"disable_user", "enable_user"}:
        _change_user_status(lifecycle, home, target, uid, action, params)
    return {"ok": True, "action": action, "owner_id": target.owner_id, "user": local_user_view(store, uid),
            "controls": read_owner_admin_controls(target)}


def delete_local_user(agent, params, *, gateway_root, authorize):
    """只由前台管理员工具调用，不扩展斜杠命令或插件管理权限。"""
    authorize()
    if gateway_root is None:
        raise HostAPIError("HOST_NOT_READY", 503, message="未取得宿主运行队列，未删除。请稍后重试或保留账号。")
    store = LocalUserStore(agent.home_paths.root)
    uid = local_user_id(params)
    user = store.get(uid)
    result = LocalUserLifecycle(store, revalidate=authorize).delete(
        uid, actor_owner=OwnerIdentity.local_main(),
        expected_revision=params.get("expected_revision", user.revision if user else None),
        running_work=lambda uid: _has_local_user_work(agent, store.owner_home(uid), gateway_root))
    return {"ok": True, "owner_id": f"local/{uid}", "action": "delete_user", **result}


def _has_local_user_work(agent, home, gateway_root):
    from contextlib import closing
    from types import SimpleNamespace

    from ..conversation.session_tasks import SESSION_TASK_TERMINAL_STATUSES
    from ..conversation.task_state import conversation_task_link_is_terminal
    from ..plugin_host.gateway_runtime import runtime_rows
    from ..subagents.services.persistence.owner_capacity import registered_owner_creation_workspaces
    from ..subagents.services.persistence.run_index import SubagentRunIndex
    from ..user_space.managed_dispatch_recovery import (
        canonical_conversation_root,
        legacy_conversation_root,
    )
    from ..user_space.managed_user_governance import _managed_scheduler
    from ..user_space.runtime_paths import runtime_paths_for_agent
    from .paths import gateway_paths_from_root
    from .request_owner_binding import frozen_request_owner

    uid = home.identity.owner_id
    pool = getattr(agent, "_managed_owner_pool", None)
    if pool is not None and pool.in_use(uid):
        return True
    scoped = SimpleNamespace(owner_home_dir=home.home_dir, owner_workspace_dir=home.workspace_dir)
    paths = runtime_paths_for_agent(SimpleNamespace(), home.home_dir, scoped)
    # 先 pending 后 processing，覆盖认领时的原子移动。收到取消并不是已经结束。
    try:
        for root in (gateway_root, paths["gateway_workspace"]):
            queue = gateway_paths_from_root(root)
            for folder in (queue.inbox, queue.processing):
                with closing(runtime_rows(SimpleNamespace(root=root), folder)) as rows:
                    for row in rows:
                        if (root != gateway_root or row.get("owner_id") == home.owner_id
                                or frozen_request_owner(row) == home.identity
                                or row.get("user_id") == uid and (row.get("metadata") or {}).get("channel") == "local"):
                            return True
        if not home.home_dir.exists():
            return False
        for root in (canonical_conversation_root(home), legacy_conversation_root(home)):
            with closing(runtime_rows(home, root / "background_claims")) as rows:
                if any(row.get("status") in {"running", "claimed"} for row in rows):
                    return True
            with closing(runtime_rows(home, root / "session_tasks")) as rows:
                if any(row.get("status") not in SESSION_TASK_TERMINAL_STATUSES for row in rows):
                    return True
            with closing(runtime_rows(home, root / "tasks")) as rows:
                if any(not conversation_task_link_is_terminal(row.get("status")) for row in rows):
                    return True
        if home.scheduler_store_json.exists():
            active, errors = _managed_scheduler(home).active_runs_by_job()
            if active or errors:
                return True
        # 管理列表会截断到最近 200 个线程，不能用作删除依据。
        users = LocalUserStore(home.root)
        for path in home.agents_dir.glob("*/state.json"):
            state = users.read_json(path.relative_to(home.root).parts)
            if state and state.get("status") in {"queued", "running", "active", "claimed", "waiting"}:
                return True
        workspaces = {paths["subagent_workspace"], *registered_owner_creation_workspaces(scoped)}
        for workspace in workspaces:
            if not workspace.resolve().is_relative_to(home.home_dir):
                raise ValueError("unverified workspace")
            index = workspace / SubagentRunIndex.filename
            if index.is_symlink():
                raise ValueError("unverified run index")
            if index.exists() and SubagentRunIndex(workspace, read_only=True).active_counts()[0]:
                return True
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        raise HostAPIError("HOST_NOT_READY", 503, message=(
            f"无法完整核实运行状态（{type(exc).__name__}），未删除。请稍后重试或保留账号。")) from None
    return False


# LLM: 启停始终提交读取到的准确修订，原生 lifecycle 负责撤销；启用只清管理员 disabled，不顺带放开其它开关。
# 函数用途: 修改账号启停状态并保留管理员其它控制。
def _change_user_status(lifecycle, home, target, uid, action, params):
    user = lifecycle.store.get(uid)
    if user is None:
        raise HostAPIError("USER_NOT_FOUND", 404)
    arguments = {"expected_revision": user.revision}
    if action == "disable_user":
        arguments["reason"] = params.get("reason", "")
    _lifecycle_call(lifecycle, "disable" if action == "disable_user" else "enable", uid, arguments)
    if action == "enable_user" and read_owner_admin_controls(target).get("disabled"):
        set_owner_admin_controls(home, target, {"disabled": False}, actor="local/main")


def manage_feishu_login_username(home, action, params):
    """管理员精确定位一名已建档飞书用户并管理其登录别名。"""
    from ..common.nofollow_fs import open_directory_beneath
    from ..user_space.managed_owner_identity import (
        managed_owner_identity_view,
        resolve_managed_owner_target,
    )
    from ..user_space.user_auth import _feishu_owner, _feishu_record

    if not is_permission_admin(home):
        raise HostAPIError("COMMAND_ADMIN_REQUIRED", 403, message="请从本机管理员主会话执行。")
    if action not in FEISHU_LOGIN_USERNAME_OPERATIONS.values():
        raise HostAPIError("TOOL_INVALID_ARGUMENTS", message="请选择查看、绑定或清除飞书登录账号名。")
    binding = action == FEISHU_LOGIN_USERNAME_OPERATIONS["feishu-bind"]
    fields = set(params)
    target_fields = fields & {"owner_id", "open_id"}
    if (len(target_fields) != 1 or fields - target_fields != ({"login_username"} if binding else set())
            or binding and type(params["login_username"]) is not str):
        raise HostAPIError("TOOL_INVALID_ARGUMENTS",
                           message="请填写一个目标（owner_id 或 open_id），绑定时同时填写新的 login_username。")
    read_only = action == FEISHU_LOGIN_USERNAME_READ_ACTION
    root = Path(home.root)
    target_key = next(iter(target_fields))
    selector = params[target_key]
    if target_key == "open_id":
        if type(selector) is not str:
            raise HostAPIError("TOOL_INVALID_ARGUMENTS", message="open_id 须为准确的飞书用户 ID 字符串。")
        selector = "open_id:" + selector
    owner_id = resolve_managed_owner_target(root, selector)
    prefix = "providers/feishu/users/"
    if not owner_id.startswith(prefix):
        raise HostAPIError("IDENTITY_OWNER_MISMATCH", 409,
                           message="此目标归属其他渠道，请使用飞书用户的规范 owner_id 或 open_id。")
    uid = owner_id.removeprefix(prefix)
    expected_owner = OwnerIdentity.provider_user("feishu", uid)
    try:
        owner = _feishu_owner(root, uid, _feishu_record(root, uid, ""))
    except HostAPIError as error:
        guidance = {
            "ADMIN_OWNER_FORBIDDEN": "目标已绑定管理员身份，请核对飞书管理员绑定。",
            "IDENTITY_AMBIGUOUS": "目标 open_id 有多个身份绑定，请先核对飞书身份索引。",
            "USER_DISABLED": "目标飞书身份已停用，请先核对飞书身份索引。",
        }
        raise HostAPIError(error.code, error.status,
                           message=guidance.get(error.code, "无法核验飞书身份，请核对飞书身份索引。")) from None
    if owner != expected_owner:
        raise HostAPIError("IDENTITY_OWNER_MISMATCH", 409,
                           message="此 open_id 未绑定到同一飞书用户空间，请核对飞书身份索引。")
    owner_home = resolve_owner_home(root, owner).home_dir
    try:
        os.close(open_directory_beneath(root, owner_home.relative_to(root).parts, require_dir_fd=True))
    except FileNotFoundError:
        raise HostAPIError("IDENTITY_NOT_FOUND", 404,
                           message="找不到目标飞书用户空间，请核对 open_id 或请用户先发起飞书私聊。") from None
    except OSError as error:
        raise HostAPIError("STORE_UNAVAILABLE", 503,
                           message=f"无法核验目标飞书用户空间（{type(error).__name__}），请检查目录。") from None
    identity = managed_owner_identity_view(root, owner_id)
    snapshot = _manage_feishu_credential(root, uid, read_only=read_only, binding=binding,
                                         login_username=params.get("login_username"))
    return {
        "ok": True, "action": action, "account_source": "feishu", "owner_id": owner_id, **identity,
        "login_username": snapshot.login_username if snapshot else None,
        "has_password": bool(snapshot and snapshot.password_hash),
    }


def _manage_feishu_credential(root, uid, *, read_only, binding, login_username):
    from ..session_lock.store import CredentialUpdateError, SessionLockStore

    write_started = False
    try:
        try:
            snapshot = SessionLockStore.open_existing(root).credential_snapshot(uid)
        except FileNotFoundError:
            snapshot = None
        if not read_only:
            if snapshot is None or not snapshot.password_hash:
                raise HostAPIError("PASSWORD_NOT_CONFIGURED", 409,
                                   message="目标尚未设置飞书解锁密码，请让用户先完成飞书私聊首设。")
            write_started = True
            snapshot = SessionLockStore.open_existing(root, read_only=False).write_credentials(
                uid, expected=snapshot, login_username=login_username,
                clear_username=not binding, require_existing=True,
            )
    except HostAPIError:
        raise
    except CredentialUpdateError as error:
        raise HostAPIError(error.code, 409, message=str(error)) from None
    except (OSError, ValueError, sqlite3.Error) as error:
        raise HostAPIError(
            "STORE_UNAVAILABLE", 503, outcome="unknown" if write_started else "not_started",
            message=f"飞书凭据库操作失败（{type(error).__name__}），请先查看当前账号名并核对凭据库。",
        ) from None
    return snapshot


def render_feishu_login_username(result):
    username = result["login_username"] or "未绑定"
    title = result["display_name"] or "未获取显示名"
    return f"{title} · {result['open_id']} · {result['owner_id']} · 登录账号名 {username}"


# LLM: Gateway 权限只取已认证 scope，不借 base agent 的管理员身份；入口不加载目标用户 Agent 或模型。
# 函数用途: 处理 Gateway/IM 用户管理命令。
def execute_users_control(agent, paths, command, scope):
    from .control_service import resolve_gateway_scope_owner
    if resolve_gateway_scope_owner(agent, scope) != OwnerIdentity.local_main():
        return _admin_required()
    return _execute_users(agent.home_paths, command, paths.root if paths else None)


# LLM: direct 只核宿主真实 home，不读取 Gateway 凭据或信任模型参数。
# 函数用途: 本地终端直接执行用户管理。
def execute_users_direct(agent, command):
    home = getattr(agent, "home_paths", None)
    if not is_permission_admin(home):
        return _admin_required()
    return _execute_users(home, command, None)


# LLM: 拒绝在任何读写之前返回稳定错误码，不含用户输入。
# 函数用途: 统一非管理员命令回执。
def _admin_required():
    return ConversationControlResult("users", False, "请从本机管理员主会话管理用户。", error_code="COMMAND_ADMIN_REQUIRED")


# LLM: 错误文案不拼接原异常和参数；部分创建必须返回补完信息；成功只用公开视图，停用不承诺资源已物理退出。
# 函数用途: 将共享事务结果转换成中文命令回执。
def _execute_users(home, command, gateway_root):
    if not command.valid:
        return ConversationControlResult("users", False, command.usage)
    if command.operation in FEISHU_LOGIN_USERNAME_OPERATIONS:
        params = {"owner_id": command.name}
        if command.operation == "feishu-bind":
            params["login_username"] = shlex.split(command.value)[2]
        try:
            result = manage_feishu_login_username(home, FEISHU_LOGIN_USERNAME_OPERATIONS[command.operation], params)
        except HostAPIError as error:
            details = {"effect_outcome": error.outcome, **getattr(error, "details", {})}
            message = error.message
            if "next_action" in details:
                message += "\n" + details["next_action"]
            for candidate in details.get("candidates", ()):
                message += f"\n- {candidate['owner_id']} · {candidate.get('login_username') or '未绑定'}"
            return ConversationControlResult("users", False, message, error_code=error.code, details=details)
        return ConversationControlResult("users", True, render_feishu_login_username(result), details=result)
    mapping = {"list": "list_users", "info": "get_user", "create": "create_user", "password": "set_user_password",
               "enable": "enable_user", "disable": "disable_user"}
    parts = command.value.split(maxsplit=3)
    params = {"user_id": command.name}
    if command.operation in {"create", "password"}:
        params["password"] = parts[2] if len(parts) >= 3 else None
    if command.operation == "create":
        params["display_name"] = parts[3] if len(parts) == 4 else ""
    if command.operation == "disable":
        params["reason"] = " ".join(parts[2:])
    try:
        report = manage_local_users(home, mapping[command.operation], params, gateway_root=gateway_root)
    except LocalUserInitializationIncomplete as exc:
        return ConversationControlResult("users", False, exc.message, error_code=exc.code, details=exc.public_details)
    except HostAPIError as exc:
        return ConversationControlResult("users", False, "用户管理未完成，请核对用户名、状态或存储。", error_code=exc.code)
    except (ValueError, KeyError):
        return ConversationControlResult("users", False, "用户参数无效；密码至少8位，须含大小写字母和数字。", error_code="TOOL_INVALID_ARGUMENTS")
    except (OSError, PermissionError):
        return ConversationControlResult("users", False, "用户管理未完成；请重新查询当前状态，勿盲目重试写入。", error_code="TOOL_PERSISTENCE_FAILED")
    if command.operation == "list":
        lines = [f"{row['user_id']} · {row['status']} · {row['owner_id']}" for row in report["users"]]
        return ConversationControlResult("users", True, "本地普通用户：\n" + ("\n".join(lines) or "暂无账号。"), details={"users": report["users"]})
    user = report["user"]
    message = f"用户 {user['user_id']} · {user['status']} · {user['owner_id']} · 密码{'已设置' if user['has_password'] else '未设置'}。"
    if command.operation == "disable":
        message += "账号已停用；活动资源是否停止需另行核对。"
    return ConversationControlResult("users", True, message, details={"user": user, "controls": report["controls"]})
