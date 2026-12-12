"""W9 共用的 owner、事务、分页与查询文本校验。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from ..plugin_host.errors import HostAPIError


# LLM: 时间只取本次调用注入的时钟，不创建全局状态。
# 函数用途: 把当前业务时间转成带时区的字符串。
def w9_now(call):
    return datetime.fromtimestamp(call.clock(), timezone.utc).isoformat()


# LLM: 每个调用沿 W0 的 scope 检查获取原生存储，不恢复展示身份。
# 函数用途: 取得当前 owner 的 v13 存储。
def _w9_store(call):
    from .v13_store import v13_store_for
    return v13_store_for(call, "owner")


# LLM: 读取后核 owner，不把其它 owner 的存在情况公开。
# 函数用途: 读取本 owner 的一条记录。
def w9_get(call, collection, record_id):
    record = _w9_store(call).get(collection, record_id)
    if record is not None:
        if record.get("owner_id", call.owner_id) != call.owner_id:
            raise HostAPIError("RESOURCE_NOT_FOUND", 404)
        call.context.check(call.action, {"owner_id": call.owner_id, "record_id": record_id})
    return record


# LLM: 原存储只读列表不制造新记录，逐行保留 owner 授权。
# 函数用途: 列出当前 owner 的集合内容。
def w9_list(call, collection):
    records = _w9_store(call).list(collection)
    return [row for row in records if row.get("owner_id", call.owner_id) == call.owner_id]


# LLM: 幂等指纹只存摘要；真实副作用必须在锁内 mutate 中执行，秘密收据由 receipt_view 裁剪。
# 函数用途: 在 W0 原事务内写入并保留现场实时授权。
def w9_write(call, collection, mutate, receipt_view=None):
    digest = hashlib.sha256(json.dumps({"action": call.action, "params": call.params,
        "expected_revision": call.expected_revision}, sort_keys=True, ensure_ascii=False,
        separators=(",", ":")).encode()).hexdigest()

    # LLM: 真正执行 mutate 前复核活跃上下文；重放由原生存储负责。
    # 函数用途: 为锁内写操作加上本次业务的实时权限检查。
    def checked(records):
        call.context.check(call.action, {"owner_id": call.owner_id})
        return mutate(records)

    return _w9_store(call).transaction(collection, checked,
        idempotency_key=call.idempotency_key, params_digest=digest, receipt_view=receipt_view)


# LLM: 分页交给原有 HMAC 游标实现，绑定实际查询及内容，不自行管理密钥。
# 函数用途: 对公开投影分页并报告覆盖范围。
def w9_page(call, collection, items):
    revision = hashlib.sha256(json.dumps([str(call.owner_home), collection, items],
        sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return call.services.spaces.page(call.action, call.params, items, {"revision": revision},
        actor=call.services.actor(call.context))


# LLM: 空间来源由 W0 决定，调用者显式给定空间仍须原实时门验证。
# 函数用途: 获取并核验本次调用的空间。
def w9_require_space(call, space_id=None):
    from ..gateway_parts.business_api_v13 import v13_call_frozen, v13_resolve_space
    if space_id is None:
        page = v13_call_frozen(call, "spaces.list", {"state": "active", "limit": 2})
        items = page["items"]
        if len(items) != 1 or page.get("next_cursor"):
            raise HostAPIError("INVALID_SCHEMA", 400)
        space_id = items[0]["space_id"]
    return v13_resolve_space(call, space_id)["space_id"]


# LLM: 逐事件重核完整性；合法多owner旧token仅标未验证，不恢复W9空间，不阻断其它来源。
# 函数用途: 获取当前owner有可信来源关联的耐久推送，缺历史输入显式标为未验证。
def w9_push_entries(call):
    from ..gateway_parts.input_delivery_service import read_gateway_input_receipt
    from ..gateway_parts.remote_push_service import read_push_json
    root = call.context.host.home_paths.root / "remote_push"
    entries = read_push_json(root, "receipts.json").get("entries", {})
    tokens = {row["token_id"]: row for row in read_push_json(root, "tokens.json").get("tokens", [])}
    paths = getattr(call.context.host, "business_v13_gateway_paths", None)
    results = []
    for entry in entries.values():
        receipt = entry.get("receipt", {})
        if entry.get("accepted") is not True or receipt.get("target_owner") != call.owner_id:
            continue
        result = {**entry, "source_verified": False}
        request_id = receipt.get("run_id", "")
        if paths is None or not re.fullmatch(r"req_remote_[0-9a-f]{64}", request_id):
            results.append(result)
            continue
        source = read_gateway_input_receipt(paths, request_id, blocking=False)
        if source is None:
            results.append(result)
            continue
        request = source.prepared_request
        metadata, conversation = request.get("metadata", {}), request.get("conversation", {})
        user = request.get("user_id", "")
        token_id = user.removeprefix("remote-push:") if isinstance(user, str) else ""
        token = tokens.get(token_id)
        if (source.request_id != request_id or request.get("id") != request_id
                or receipt.get("push_id") != "push_" + request_id.removeprefix("req_remote_")
                or request.get("owner_id") != call.owner_id
                or request.get("source") != "remote_push" or request.get("input_origin") != "remote_push"
                or metadata.get("remote_push_id") != receipt.get("push_id")
                or metadata.get("client_input_digest") != entry.get("digest")
                or conversation.get("thread_id") != receipt.get("thread_id")
                or conversation.get("channel") != "remote_push"
                or conversation.get("channel_user_id") != user
                or not user.startswith("remote-push:") or token is None
                or not isinstance(token.get("allowed_target_owners"), list)
                or call.owner_id not in token["allowed_target_owners"]):
            raise HostAPIError("HOST_NOT_READY", 503)
        if token["allowed_target_owners"] != [call.owner_id]:
            results.append(result)
            continue
        result.update(token_id=token_id, space_id=token.get("space_id"),
            prompt=request.get("prompt", ""), source_verified=True)
        results.append(result)
    return results


# LLM: 词法检查保留引号和注释语义，拒绝多语句和写语句。
# 函数用途: 检查查询必须是单条 SELECT 或 WITH SELECT。
def w9_check_query(statement):
    if not isinstance(statement, str) or not statement.strip():
        raise HostAPIError("QUERY_REJECTED", 400)
    tokens = re.findall(r"--[^\n]*(?:\n|$)|/\*[\s\S]*?\*/|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]*\]|[A-Za-z_][A-Za-z_0-9]*|;|[^\s]", statement)
    significant = [token for token in tokens if not token.startswith(("--", "/*"))]
    if significant and significant[-1] == ";":
        significant.pop()
    words = [token.upper() for token in significant if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", token)]
    if (not significant or ";" in significant or not words or words[0] not in ("SELECT", "WITH")
            or "SELECT" not in words or any(word in {
                "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER", "ATTACH", "DETACH",
                "PRAGMA", "VACUUM", "REINDEX", "ANALYZE", "BEGIN", "COMMIT", "ROLLBACK"
            } for word in words)):
        raise HostAPIError("QUERY_REJECTED", 400)


# LLM: 多集合共用 W0 日志提交点；只派发一次 mutate，回执与审计保持同笔提交。
# 函数用途: 在同一原事务内更新多个 W9 集合。
def w9_write_many(call, collections, mutate, receipt_view=None):
    digest = hashlib.sha256(json.dumps({"action": call.action, "params": call.params,
        "expected_revision": call.expected_revision}, sort_keys=True, ensure_ascii=False,
        separators=(",", ":")).encode()).hexdigest()

    # LLM: 多集合提交前核本次活跃上下文，不从记录推断权限。
    # 函数用途: 给多集合变更加实时授权。
    def checked(records):
        call.context.check(call.action, {"owner_id": call.owner_id})
        return mutate(records)

    return _w9_store(call).transaction_many(collections, checked,
        idempotency_key=call.idempotency_key, params_digest=digest, receipt_view=receipt_view)
