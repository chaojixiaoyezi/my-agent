# LLM: 界面/工具共用 owner→thread 锁及 CAS；不发网络。
# 模块用途: 在原模型目录和会话存储修改或恢复决策覆盖，按后台或会话作用范围读回有效值及版本。
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace

from ..common.json_io import locked_json_path
from .decision_settings_projection import decision_profile, decision_settings_projection
from .decision_settings_schema import (
    CHILD_MODEL_CANDIDATES_KEY,
    DecisionSettingsAccessError,
    DecisionSettingsConflict,
    DecisionSettingsUnknownFields,
    decision_field_scopes,
    empty_decision_settings,
    migrate_retired_decision_settings,
    validate_decision_field,
    validate_decision_settings,
)
from .model_profiles import _save_profiles, model_profiles_path, read_model_profiles
from .model_provider_schema import ModelProfileError
from .owner_configuration_guard import OwnerConfigurationGuard, owner_configuration_guard
from .thread_model_selection import _require_owner


# LLM: 入口上下文必须来自原认证 owner；restore 只提供同事务 set/unset，不接受路径、owner 或 store。
#   多出的顶层字段一律拒绝（不静默丢弃），异常 DecisionSettingsUnknownFields 带未知字段与本操作接受的字段，供调用方指给模型。
#   patch/reset 接受可选的 reason（仅记录与展示，不参与任何机器判断），其余动作仍不接受。
# 函数用途: 在进行任何文件访问前检查可信 owner 上下文和明确请求结构。
def _validate_request(context: object, operation: str, payload: dict, thread_id: str) -> str:
    home = context.home_paths
    if any(not str(getattr(home, field, "") or "").strip() for field in ("owner_provider", "owner_kind", "owner_id")):
        raise DecisionSettingsAccessError("决策设置需要已验证的用户身份。")
    if type(operation) is not str or operation not in {"read", "patch", "reset", "restore"} or type(payload) is not dict:
        raise ModelProfileError("决策设置操作无效。")
    allowed = {"scope"} if operation == "read" else {"scope", "expected_revision"}
    if operation == "patch":
        allowed.update(("changes", "reason"))
    elif operation == "reset":
        allowed.update(("fields", "reason"))
    elif operation == "restore":
        allowed.update(("set", "unset"))
    unknown = set(payload) - allowed
    if unknown:
        raise DecisionSettingsUnknownFields(sorted(unknown), sorted(allowed))
    scope = payload.get("scope", "owner")
    if type(scope) is not str or scope not in {"owner", "thread"} or scope == "thread" and not thread_id:
        raise ModelProfileError("会话临时设置需要当前会话编号。")
    return scope


# LLM: CAS 同时比较实际读取的 owner/thread 代次，不接受 bool 或省略字段来绕过版本复查。
# 函数用途: 拒绝基于旧快照的修改，让调用方重新读取最新设置。
def _check_revision(payload: dict, owner: dict, thread: dict) -> None:
    expected = payload.get("expected_revision")
    if type(expected) is not dict or set(expected) != {"owner", "thread"} or any(type(value) is not int or value < 0 for value in expected.values()):
        raise ModelProfileError("修改决策设置需要完整有效的 expected_revision。")
    if expected != {"owner": owner["revision"], "thread": thread["revision"]}:
        raise DecisionSettingsConflict("决策设置已被修改，请重新读取后再提交。")


# LLM: 新写字段使用原范围与模型目录校验；reset/restore 的 unset 可清理旧范围字段，restore 的 set/unset 必须同次提交。
# 函数用途: 从原事务快照生成下一版覆盖；恢复精确前值时只写一次，拒绝交集或空操作。
def _patch_settings(context: object, data: dict, current: dict, operation: str, payload: dict, *, scope: str, model_origin: bool) -> dict:
    overrides = dict(current["overrides"])
    if operation in {"patch", "restore"}:
        changes = payload.get("changes") if operation == "patch" else payload.get("set")
        removed = payload.get("unset") if operation == "restore" else []
        if (type(changes) is not dict or type(removed) is not list
                or not changes and not removed or len(changes) + len(removed) > len(decision_field_scopes())
                or any(type(key) is not str for key in removed) or len(removed) != len(set(removed))
                or set(changes).intersection(removed)):
            raise ModelProfileError("字段修改需要非空 changes 对象。" if operation == "patch"
                                    else "字段恢复需要非空且互不重叠的 set/unset。")
        for key, value in changes.items():
            normalized = validate_decision_field(key, value, scope=scope)
            if key.endswith("profile_id") and normalized:
                decision_profile(context, data, normalized, require_enabled=False)
            overrides[key] = normalized
        for key in removed:
            if key not in decision_field_scopes():
                raise ModelProfileError("决策设置包含未登记的字段或接入点。")
            overrides.pop(key, None)
    else:
        fields = payload.get("fields")
        if type(fields) is not list or not fields or len(fields) > len(decision_field_scopes()) or any(type(key) is not str for key in fields):
            raise ModelProfileError("恢复继承需要非空 fields 字段路径列表。")
        for key in fields:
            # 恢复继承不限制当前可写范围，否则旧版本遗留的线程后台字段将无法清理。
            if key not in decision_field_scopes():
                raise ModelProfileError("决策设置包含未登记的字段或接入点。")
            overrides.pop(key, None)
    if model_origin:
        previous = current["overrides"].get(CHILD_MODEL_CANDIDATES_KEY)
        proposed = overrides.get(CHILD_MODEL_CANDIDATES_KEY)
        # 空列表或 reset 会恢复父级选择；单个运行的有效范围不能给同 owner 其它会话及未来子孙授予权限。
        if previous != proposed and (not previous or not proposed or not set(proposed).issubset(previous)):
            raise DecisionSettingsAccessError(
                f"{scope} 的 {CHILD_MODEL_CANDIDATES_KEY} 只能由模型缩减为本层已有授权的非空子集；本次修改均未保存。"
                "请用 decision_read 查看本层 overrides，需要新增授权或恢复继承时由用户在 /model 决策设置中操作。"
            )
    return {**current, "revision": current["revision"] + 1, "overrides": overrides}


# LLM: thread 访问沿原身份检查，缺 owner 的旧记录仍受可信 store 上界；有 owner_home 时不能丢掉宿主归属再比较。
# 函数用途: 读取原线程并拒绝跨 owner 引用，不初始化会话模型或写显示数据。
def _load_thread(context: object, thread_id: str):
    thread = context.conversation_store.threads.load(thread_id)
    if thread is None:
        raise ModelProfileError("当前会话不存在，请重新打开会话。")
    _check_thread_owner(context, thread)
    return thread


# LLM: 与原 thread 模型选择共用身份检查；额外拒绝有持久 owner_home 却缺可信 home 的上下文。
# 函数用途: 在锁内核对最新会话归属，防止外部调用方传错存储或线程。
def _check_thread_owner(context: object, thread: object) -> None:
    try:
        _require_owner(context, thread)
    except ModelProfileError as exc:
        raise DecisionSettingsAccessError("决策设置不能访问其他用户的会话。") from exc
    if getattr(thread, "owner_home", "") and not getattr(context.home_paths, "owner_home_dir", ""):
        raise DecisionSettingsAccessError("决策设置缺少已验证的会话归属。")


# LLM: owner 锁持有期间调用原 thread.update_atomic；与原覆盖共用完整 CAS。
# 函数用途: 原子修改会话设置，保留 Compact、模型选择和其他线程状态。
def _update_thread(context: object, data: dict, thread_id: str, operation: str, payload: dict, *, model_origin: bool) -> dict:
    before = {}

    # LLM: 原 thread 锁内核对身份及两层版本。
    # 函数用途: 在最新线程快照上提交字段操作，保持其他状态不变。
    def update(latest):
        _check_thread_owner(context, latest)
        current = validate_decision_settings(migrate_retired_decision_settings(latest.decision_settings))
        _check_revision(payload, data["decision_settings"], current)
        before.update(decision_settings_projection(context, data, latest, scope="thread"))
        return replace(latest, decision_settings=_patch_settings(context, data, current, operation, payload, scope="thread", model_origin=model_origin))

    saved = context.conversation_store.threads.update_atomic(thread_id, update)
    result = decision_settings_projection(context, data, saved, scope="thread")
    return {**result, "before": before}


# LLM: 原 owner 锁下按 owner 可写字段执行 CAS/保存/读回；restore 的 set/unset 一起提交，携带 thread 时冻结继承版本。
# 函数用途: 修改或恢复用户长期覆盖后读回正式文件；线程身份不会把本次 owner 写入变成临时覆盖。
def _owner_operation(context: object, path, data: dict, thread: object, operation: str, payload: dict, scope: str, *, model_origin: bool) -> dict:
    before = decision_settings_projection(context, data, thread, scope=scope)
    if operation == "read":
        return before
    temporary = thread.decision_settings if thread is not None else empty_decision_settings()
    _check_revision(payload, data["decision_settings"], temporary)
    updated = deepcopy(data)
    updated["decision_settings"] = _patch_settings(context, data, data["decision_settings"], operation, payload, scope="owner", model_origin=model_origin)
    _save_profiles(path, updated)
    return {**decision_settings_projection(context, read_model_profiles(path), thread, scope=scope), "before": before}


# LLM: 锁顺序固定 owner→thread，返回前已完成持久读回；不得在文件锁内执行设置通知或取消逻辑。
# 宿主非阻塞读取不取锁：目录与线程文件都经临时文件替换原子写入，单次写事务只改其中一个文件，
# 读到的总是已提交版本；读者之间不再互相挤成 settings_busy，调用方仍在调用前后复核版本。
# 函数用途: 执行一次设置文件事务，供公共入口在锁外发布成功提交通知。
def _execute_transaction(context: object, operation: str, payload: dict, thread_id: str, scope: str, blocking: bool, *, model_origin: bool) -> dict:
    path = model_profiles_path(context.home_paths)
    if operation == "read" and not blocking:
        thread = _load_thread(context, thread_id) if thread_id else None
        return _owner_operation(context, path, read_model_profiles(path), thread, operation, payload, scope, model_origin=model_origin)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    with locked_json_path(path, blocking=blocking):
        data = read_model_profiles(path)
        if scope == "thread" and operation != "read":
            return _update_thread(context, data, thread_id, operation, payload, model_origin=model_origin)
        if thread_id:
            store = context.conversation_store.threads
            with locked_json_path(store.storage.thread_path(thread_id), blocking=blocking):
                thread = _load_thread(context, thread_id)
                return _owner_operation(context, path, data, thread, operation, payload, scope, model_origin=model_origin)
        return _owner_operation(context, path, data, None, operation, payload, scope, model_origin=model_origin)


# LLM: 手动群覆盖先过群配置门并持策略锁到原 CAS 提交；read 保持免新增授权，通知仍在锁外。
# 函数用途: 共用设置事务；保存并记账后，在文件锁和群策略锁外调用宿主的提交回调。
def execute_decision_settings_operation(context: object, operation: str, payload: dict, *, thread_id: str = "", blocking: bool = True,
                                        model_origin: bool = False, on_commit: Callable[[object, dict], None] | None = None,
                                        configuration_guard: OwnerConfigurationGuard | None = None) -> dict:
    scope = _validate_request(context, operation, payload, thread_id)
    if type(blocking) is not bool or not blocking and operation != "read":
        raise ModelProfileError("非阻塞选项仅供宿主读取决策设置。")
    guard = (owner_configuration_guard(context, configuration_guard, thread_id=thread_id)
             if operation != "read" else nullcontext())
    with guard:
        result = _execute_transaction(context, operation, payload, thread_id, scope, blocking, model_origin=model_origin)
    result = _record_settings_operation(context, operation, payload, result)
    if operation != "read" and on_commit is not None:
        try:
            on_commit(context, result)
        except Exception:
            logging.getLogger(__name__).warning("决策设置已保存；进程内取消通知失败，应用前仍须重新核对版本。")
    return result


# 函数用途: 在设置落盘并释放群策略锁后记录公开原因。
def _record_settings_operation(context, operation, payload, result):
    if operation in {"patch", "reset"}:
        # reason 只记录与展示（截断 200 字），不参与任何机器判断；写进与模型档案同一目录的修改账本，
        # /settings history 一类的入口可显示；超长时回执标明，让调用方知道原因被截断。
        from .parameter_changes import record_decision_change

        reason = str(payload.get("reason") or "").strip()
        fields = sorted(payload.get("changes", payload.get("fields", []))) if operation == "patch" else sorted(payload.get("fields") or [])
        record_decision_change(context.home_paths, operation=operation, fields=fields, reason=reason)
        result["recorded_reason"] = reason[:200]
        result["reason_truncated"] = len(reason) > 200
    return result
