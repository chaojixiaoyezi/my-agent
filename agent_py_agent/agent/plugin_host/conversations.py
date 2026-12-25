# LLM: B1仅接收A0调用，显式目录限有效管理员；默认摘要不公开路径，绑定事实及回执共原线程原子提交。
# 模块用途: 管理线程生命周期、目录绑定和完整历史，不因管理员安装或目录参数改变数据owner。
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from uuid import uuid4

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    NoFollowPathError,
    inspect_file_snapshot_beneath,
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    read_bytes_snapshot_beneath,
    write_text_atomic_beneath,
)
from ..conversation.context_usage import context_usage_from_thread
from ..conversation.message_scan import (
    TRANSCRIPT_MAX_SEGMENT_BYTES,
    TRANSCRIPT_ROTATE_BYTES,
    MessageReadDeferred,
    _manifest_chunk_witness,
    _validate_transcript_manifest,
)
from ..conversation.message_scan import (
    TRANSCRIPT_ROTATE_ROWS as DELETE_BATCH_SIZE,
)
from ..conversation.models import ConversationThread
from ..conversation.store_io import ImmutableJsonIndex
from ..conversation.store_threads import _drop_cached_thread, create_thread_atomic
from ..conversation.transcript_position_index import (
    quiesce_transcript_derived,
    transcript_derived_paths,
)
from ..gateway_parts.io import locked_file_transition, update_json_file_atomic
from . import contracts
from .action_specs import action_spec
from .authorization import workspace_directory
from .cursors import CursorCodec
from .errors import HostAPIError
from .model_settings_v2_handlers import (
    configured_thread,
    creation_schema,
    settings_base_revision,
    settings_fields,
)
from .schemas import (
    PAGE_MAX_BYTES,
    REQUEST_MAX_BYTES,
    canonical_json,
    integer,
    text,
    thaw,
    validate_object,
)

# 游标允许续读的固定窗口，单位秒；并非授权有效期，返回前仍重核A0。
CURSOR_LIFETIME_SECONDS = 900
_STATE_KEY = "plugin_host_v2"
_THREAD_ACTIONS = frozenset({"create", "get", "list", "rename", "archive", "restore"})


# LLM: DTO不自证授权；A0未安装时拒绝就绪，不能使用本模块自建发行器。
# 函数用途: 取得当前真实owner上下文，并核对来源对象的一致性。
def read_context(authorized):
    if not isinstance(authorized, contracts.AuthorizedCall):
        raise HostAPIError("PLUGIN_TOKEN_INVALID", 401)
    try:
        context = contracts.resolve_read_context(authorized)
    except ModuleNotFoundError as error:
        if error.name != __package__ + ".authorization":
            raise
        raise HostAPIError("HOST_NOT_READY", 503) from None
    if (context.identity != authorized.effective_owner or context.source_binding is not authorized.binding
            or context.owner_home.identity != context.identity):
        raise HostAPIError("RESOURCE_NOT_FOUND", 404)
    return context


# LLM: 摘要是比较工具，不是授权；输入必须是可序列化的宿主公共结构。
# 函数用途: 计算分页过滤和幂等载荷的稳定摘要。
def digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


# LLM: 内部时间戳只投影为UTC，不公开任何宿主路径或运行元数据。
# 函数用途: 格式化线程与消息公共时间。
def public_time(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


# LLM: 冻结游标绑定安装、激活、授权修订、owner、动作和过滤；宿主codec必须提供MAC，不能用普通JSON代替。
# 类用途: 共用线程和消息页的有时效游标封套。
class BoundCursor:
    # LLM: 只保存宿主端口，不产生游标或持久化。
    # 函数用途: 绑定本次调用和不含cursor的有效过滤参数。
    def __init__(self, codec, authorized, context, filters):
        self.codec = codec
        self.authorized = authorized
        binding = authorized.binding
        self.binding = digest([context.owner_home.owner_id, binding.installation_ref, binding.activation_id,
                               binding.package_sha256, binding.grant_revision, context.user_revision,
                               binding.policy_digest, authorized.resource_scope, authorized.call.action, filters])

    # LLM: codec拒绝和绑定/时效变化统一过期，原授权撤销仍由A0优先处理。
    # 函数用途: 校验游标并返回固定快照及位置。
    def decode(self, token):
        if token is None:
            return None
        try:
            row = (thaw(self.codec.decode(self.authorized, token, {"binding": self.binding}).position)
                   if isinstance(self.codec, CursorCodec) else self.codec.decode(token))
            if (not isinstance(row, dict) or row.get("binding") != self.binding or row.get("v") != 1
                    or type(row.get("expires")) not in (int, float) or row["expires"] <= time.time()
                    or type(row.get("offset")) is not int or row["offset"] < 0 or not isinstance(row.get("anchor"), dict)):
                raise ValueError
            return row
        except (HostAPIError, ValueError, TypeError, KeyError):
            raise HostAPIError("CURSOR_EXPIRED", 409) from None

    # LLM: 续页不滑动延长期限；返回长度须满足A0的opaque游标上限。
    # 函数用途: 生成绑定当前快照的下一页游标。
    def encode(self, anchor, offset, expires):
        row = {"v": 1, "binding": self.binding, "anchor": anchor, "offset": offset, "expires": expires}
        token = (self.codec.encode(self.authorized, digest(anchor), row, {"binding": self.binding})
                 if isinstance(self.codec, CursorCodec) else self.codec.encode(row))
        if not isinstance(token, str) or not 0 < len(token) <= 2048:
            raise HostAPIError("HOST_NOT_READY", 503)
        return token


# LLM: 元数据仍在唯一canonical记录内；未登记旧线程保持空，已登记却缺revision视为损坏，不另猜版本。
# 函数用途: 读取本领域线程状态，旧线程没有该字段时保持空。
def thread_state(thread):
    if _STATE_KEY not in thread.metadata:
        return {}
    state = thread.metadata[_STATE_KEY]
    if not isinstance(state, dict) or type(state.get("revision")) is not int or state["revision"] < 1:
        raise HostAPIError("CORRUPT_THREAD", 500)
    return state


# LLM: 只读owner内两种原消息位置的fstat，不创建路径或跟随链接；只缺失可视为空，其它错误失败关闭。
# 函数用途: 取得消息字节总数及各在用账本的纳秒修改时间，供摘要和设置共用。
def message_ledger_fingerprint(thread):
    if not thread.owner_home:
        return (0, 0)
    stamps = []
    for prefix in (("data", "conversations", "messages"), ("conversations", "messages")):
        try:
            with os.fdopen(open_readonly_file_beneath(thread.owner_home, (*prefix, thread.thread_id + ".jsonl")), "rb") as handle:
                stat = os.fstat(handle.fileno())
                stamps.append((stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise HostAPIError("CORRUPT_THREAD", 500) from None
    return (sum(row[0] for row in stamps), *(row[1] for row in stamps)) if stamps else (0, 0)


# LLM: 首次迁移冻结已有消息字节，旧插件无锚时从0兼容；后续永不重置，避免CAS在设置写后复活。
# 函数用途: 为插件状态补上固定消息字节基线，不写独立账本。
def message_revision_state(thread, state):
    return {"msg_bytes": 0 if thread_state(thread) else message_ledger_fingerprint(thread)[0], **state}


# LLM: 所有入口共用唯一修订；原Store计数加固定锚后的消息字节增量，旧线程用完整记录/消息指纹。
# 函数用途: 初始空线程返回1，其余原生变化和同tick追加都使旧CAS失效，读取不迁移状态。
def thread_revision(thread):
    state = thread_state(thread)
    msg_fp = message_ledger_fingerprint(thread)
    if state:
        anchor = state.get("msg_bytes", 0)
        if type(anchor) is not int or anchor < 0 or anchor > msg_fp[0]:
            raise HostAPIError("CORRUPT_THREAD", 500)
        return state["revision"] + msg_fp[0] - anchor
    if (not thread.compact_generation and not thread.summary and settings_base_revision(thread) == 1
            and thread.updated_at == thread.created_at and thread.title in {"", "新会话"} and msg_fp == (0, 0)):
        return 1
    return int(digest({**thread.to_dict(), "_msg_fp": list(msg_fp)})[:15], 16) + 2


# LLM: 不先验证不可见对象的损坏字段；无法读取创建来源时只认明确ID授权，仍取两层范围的交集。
# 函数用途: 判断某个线程ID是否落在当前安装范围内。
def thread_scoped(tid, state, authorized):
    state = state if isinstance(state, Mapping) else {}
    for scope in (authorized.binding.grant.get("threads", {}), authorized.resource_scope.get("threads", {})):
        if not isinstance(scope, Mapping):
            return False
        if scope.get("scope") in ("owner", "owner_all", "all"):
            continue
        if tid not in scope.get("explicit_ids", ()) and not (
            scope.get("created_by_installation") is True
            and state.get("installation_ref") == authorized.binding.installation_ref
        ):
            return False
    return True


# LLM: owner核对先于范围，范围先于内部状态诊断；名称或路径不授予权限。
# 函数用途: 判断当前安装是否有权读取或修改某个线程。
def thread_visible(thread, authorized, context):
    return (thread.owner_id == context.owner_home.owner_id and thread.owner_home == str(context.owner_home.home_dir)
            and thread_scoped(thread.thread_id, thread.metadata.get(_STATE_KEY), authorized))


# LLM: 默认沿持久绑定/谱系隐藏路径；设置继承真实owner策略，用量只投影原公开数值。
# 函数用途: 为创建、查询、列表和回执生成一致的线程摘要。
def thread_summary(thread, authorized, *, include_workspace=None):
    state = thread_state(thread)
    if state.get("workspace_ref") not in (None, "default"):
        raise HostAPIError("CORRUPT_THREAD", 500)
    result = {"thread_id": thread.thread_id, "title": thread.title, "status": thread.status,
            "revision": thread_revision(thread), "workspace_ref": state.get("workspace_ref"),
            "created_by_installation": state.get("installation_ref") == authorized.binding.installation_ref,
            "created_at": public_time(thread.created_at), "updated_at": public_time(thread.updated_at)}
    result.update(settings_fields(thread))
    result["context_usage"] = context_usage_from_thread(thread)
    if include_workspace is None:
        include_workspace = state.get("has_workspace_binding") is True or bool(getattr(thread, "forked_from_thread_id", ""))
    if include_workspace:
        result.update(workspace_root=thread_workspace(thread), cwd=thread.cwd,
                      forked_from_thread_id=getattr(thread, "forked_from_thread_id", ""),
                      forked_from_message_id=getattr(thread, "forked_from_message_id", ""),
                      fork_lineage_depth=getattr(thread, "fork_lineage_depth", 0))
    return result


# LLM: 新模型字段是权威，旧记录只沿原metadata/cwd兼容，不创建第二份工作区账。
# 函数用途: 取得线程已经持久化的工作目录。
def thread_workspace(thread):
    return getattr(thread, "workspace_root", "") or thread.metadata.get("workspace_root") or thread.cwd


# LLM: 字段存在时更新原模型；旧模型只在原metadata保存兼容信息，不修改owner_home或runtime身份。
# 函数用途: 构造目录绑定所需的线程替换字段。
def workspace_changes(thread, directory):
    changes = {"cwd": str(directory), "runtime_workspace_roots": (str(directory),)}
    if "workspace_root" in thread.__dataclass_fields__:
        changes["workspace_root"] = str(directory)
    else:
        changes["metadata"] = {**thread.metadata, "workspace_root": str(directory)}
    return changes


# LLM: B1细化字段仍位于A0调用之后，不代替或放宽入站授权；A0须同步workspace_ref/max_content_bytes才能HTTP使用。
# 函数用途: 在静态动作目录基础上校验本领域有效参数。
def domain_payload(call):
    schema = action_spec(call.action).payload_schema
    if call.action == "conversations.threads.create":
        schema = creation_schema(schema)
        schema["properties"]["workspace_ref"] = {**text(128, 1, r"^[A-Za-z0-9_-]+$"), "default": "default"}
    if call.action == "conversations.messages.list":
        schema["properties"]["max_content_bytes"] = {**integer(65536, 1), "default": 16384}
    return validate_object(thaw(call.payload), schema)


# LLM: 宿主组合根注入原owner Store解析器、MAC和默认会话事实；不初始化Agent，不另建会话库。
# 类用途: 接收已授权调用的会话领域适配器。
class ConversationDomain:
    actions = frozenset({*("conversations.threads." + name for name in _THREAD_ACTIONS),
                         "conversations.messages.list", "conversations.messages.send",
                         "conversations.requests.poll", "conversations.requests.cancel", "conversations.requests.stream"})

    # LLM: 构造不读写业务状态；store_resolver应沿owner_conversation_store_from_config原规范路径打开。
    # 函数用途: 绑定原存储、游标与默认线程观察入口。
    def __init__(self, store_resolver, cursor_codec, *, default_thread, request_ports=None):
        self.store_resolver, self.cursor_codec, self.default_thread = store_resolver, cursor_codec, default_thread
        self.request_ports = request_ports

    # LLM: 读写前及返回前重核A0；分发只接受本领域固定七个动作，禁止动态执行方法。
    # 函数用途: 执行线程生命周期或完整历史查询。
    def call(self, authorized):
        context = read_context(authorized)
        action = authorized.call.action.removeprefix("conversations.")
        if action in {"messages.send", "requests.poll", "requests.cancel"}:
            from .requests import RequestDomain
            return RequestDomain(self).call(authorized, context)
        caps = authorized.binding.capabilities
        if action == "messages.list":
            required = {"chat.history"}
        elif action in {"threads.get", "threads.list"}:
            required = {"read", "chat", "chat.history"}
        elif action == "threads.create":
            required = {"chat"}
        elif action.removeprefix("threads.") in _THREAD_ACTIONS and action.startswith("threads."):
            required = {"threads.manage"}
        else:
            raise HostAPIError("UNSUPPORTED_ACTION")
        if not caps.intersection(required):
            raise HostAPIError("CAPABILITY_DENIED", 403)
        payload = domain_payload(authorized.call)
        store = self.store_resolver(context)
        if action == "messages.list":
            from .history import history_page
            thread = self.require_thread(store, payload["thread_id"], authorized, context)
            result = contracts.DomainResult(200, history_page(store, thread, payload, authorized, context, self.cursor_codec))
        elif action == "threads.get":
            result = contracts.DomainResult(200, thread_summary(self.require_thread(store, payload["thread_id"], authorized, context), authorized))
        elif action == "threads.list":
            result = contracts.DomainResult(200, self.list_page(store, payload, authorized, context))
        else:
            result = self.mutate(store, action, payload, authorized, context)
        read_context(authorized)
        return result

    # 函数用途: 为当前订阅创建独立的增量进度读取器，逐帧复核原授权。
    def stream(self, authorized):
        from .streams import request_events
        return request_events(self, authorized)

    # LLM: 不可信ID只经原路径验证；未能证明范围的坏记录也统一404，显式有权者可见损坏但不能覆盖。
    # 函数用途: 取得同owner且授权范围内的真实线程。
    def require_thread(self, store, tid, authorized, context):
        try:
            thread, error = store.threads.load_report(tid)
        except ValueError:
            raise HostAPIError("RESOURCE_NOT_FOUND", 404) from None
        if error:
            if thread_scoped(tid, {}, authorized):
                raise HostAPIError("CORRUPT_THREAD", 500)
            raise HostAPIError("RESOURCE_NOT_FOUND", 404)
        if thread is None or not thread_visible(thread, authorized, context):
            raise HostAPIError("RESOURCE_NOT_FOUND", 404)
        thread_state(thread)
        return thread

    # LLM: 只读列举使用原Store；任何坏记录阻止幂等全扫描，避免遗漏旧提交再写。
    # 函数用途: 返回线程集合或明确损坏，不忽略错误。
    def all_threads(self, store):
        threads, errors = store.threads.list_report(limit=0)
        if errors:
            raise HostAPIError("CORRUPT_THREAD", 500)
        return threads

    # LLM: 显式过滤限管理员且展开目录；无过滤沿绑定/谱系选择摘要，所有公开字段共绑原MAC快照。
    # 函数用途: 按owner和安装范围列线程，保留旧默认摘要及完整项目摘要。
    def list_page(self, store, payload, authorized, context):
        filters = {key: value for key, value in payload.items() if key != "cursor"}
        cursor = BoundCursor(self.cursor_codec, authorized, context, filters)
        saved = cursor.decode(payload.get("cursor"))
        threads = sorted(self.all_threads(store), key=lambda row: (row.created_at, row.thread_id))
        directory = workspace_directory(context, payload["workspace_dir"]) if "workspace_dir" in payload else None
        rows = [thread_summary(row, authorized, include_workspace=True if directory is not None else None) for row in threads
                if thread_visible(row, authorized, context)
                and (payload["status"] == "all" or row.status == payload["status"])
                and (directory is None or thread_workspace(row) == str(directory))]
        anchor = {"sha256": digest(rows), "record_count": len(rows)}
        if saved and (saved["anchor"] != anchor or saved["offset"] > len(rows)):
            raise HostAPIError("CURSOR_EXPIRED", 409)
        offset = saved["offset"] if saved else 0
        selected = rows[offset:offset + payload["limit"]]
        end = offset + len(selected)
        token = cursor.encode(anchor, end, saved["expires"] if saved else time.time() + CURSOR_LIFETIME_SECONDS) if end < len(rows) else None
        page = {"items": selected, "next_cursor": token, "snapshot_id": digest(anchor), "complete": token is None, "load_errors": []}
        if len(canonical_json(page).encode("utf-8")) > PAGE_MAX_BYTES:
            raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
        return page

    # LLM: receipt、目录和生命周期共原子JSON；同owner/install/action/key串行，目录写在短提交中重新核验。
    # 函数用途: 在原线程锁中完成幂等、CAS、生命周期修改或目录切换。
    def mutate(self, store, action, payload, authorized, context):
        key = authorized.call.idempotency_key
        if not isinstance(key, str) or re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key) is None:
            raise HostAPIError("INVALID_SCHEMA")
        if action != "threads.create":
            self.require_thread(store, payload["thread_id"], authorized, context)
        from ..user_space import kept_files

        receipt_key = digest([context.owner_home.owner_id, authorized.binding.installation_ref, action, key])
        fingerprint = digest(payload)
        kept_lock = store.storage.threads_dir / "transitions" / f"plugin-{receipt_key}.transition"
        lock_target = (
            kept_lock
            if kept_files.will_use_kept(kept_lock)
            else (store.storage.threads_dir / (".plugin-" + receipt_key))
        )
        with locked_file_transition(lock_target), ExitStack() as activity_locks:
            read_context(authorized)
            for row in self.all_threads(store):
                receipt = thread_state(row).get("receipts", {}).get(receipt_key)
                if receipt is not None:
                    if not thread_visible(row, authorized, context):
                        raise HostAPIError("RESOURCE_NOT_FOUND", 404)
                    if receipt["payload_hash"] != fingerprint:
                        raise HostAPIError("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD", 409)
                    return contracts.DomainResult(receipt["http_status"], receipt["data"])
            if action == "threads.create":
                row = self.new_thread(payload, authorized, context)
                result, row = self.receipted(row, authorized, receipt_key, fingerprint, 201)
                read_context(authorized)
                create_thread_atomic(store.threads, row)
                return result

            # LLM: CAS用公共修订，状态只推进原Store计数，消息锚保留；receipt须与最终落盘版本相同。
            # 函数用途: 在线程原子提交内复验权限并应用目录或生命周期变更。
            def update(row):
                read_context(authorized)
                if not thread_visible(row, authorized, context):
                    raise HostAPIError("RESOURCE_NOT_FOUND", 404)
                if action == "threads.archive":
                    self.check_archive(store, row, context, activity_locks)
                state = thread_state(row)
                revision = thread_revision(row)
                if revision != payload.get("expected_revision", revision):
                    raise HostAPIError("REVISION_CONFLICT", 409)
                state = message_revision_state(row, {**state, "revision": state.get("revision", revision) + 1})
                if action == "threads.workspace.switch":
                    changes = workspace_changes(row, workspace_directory(context, payload["workspace_dir"]))
                    state["has_workspace_binding"] = True
                else:
                    changes = {"title": payload["title"]} if action == "threads.rename" else {"status": "archived" if action == "threads.archive" else "active"}
                metadata = {**changes.pop("metadata", row.metadata), _STATE_KEY: state}
                updated = replace(row, **changes, metadata=metadata, updated_at=time.time())
                return self.receipted(updated, authorized, receipt_key, fingerprint, 200)[1]

            updated = store.threads.update_atomic(payload["thread_id"], update)
            receipt = thread_state(updated)["receipts"][receipt_key]
            return contracts.DomainResult(200, receipt["data"])

    # LLM: 创建仍须本安装有权；显式管理员目录与绑定标记同次提交，默认不借daemon cwd，owner home不变。
    # 函数用途: 构造绑定默认家目录或已核项目目录的未绑定通道线程。
    def new_thread(self, payload, authorized, context):
        if payload["workspace_ref"] != "default":
            raise HostAPIError("RESOURCE_NOT_FOUND", 404)
        if any(scope.get("created_by_installation") is not True for scope in (
            authorized.binding.grant.get("threads", {}), authorized.resource_scope.get("threads", {})
        )):
            raise HostAPIError("CAPABILITY_DENIED", 403)
        current = time.time()
        state = {"installation_ref": authorized.binding.installation_ref, "revision": 1, "workspace_ref": "default"}
        if "workspace_dir" in payload:
            state["has_workspace_binding"] = True
        directory = (workspace_directory(context, payload["workspace_dir"]) if "workspace_dir" in payload
                     else context.owner_home.home_dir)
        row = ConversationThread(thread_id="thread-" + uuid4().hex, canonical_user_id=context.owner_home.owner_id,
                                  owner_id=context.owner_home.owner_id, owner_home=str(context.owner_home.home_dir),
                                  title=payload["title"], cwd=str(directory),
                                  created_at=current, updated_at=current, metadata={_STATE_KEY: state})
        from ..user_space.home_layout import home_paths
        from ..user_space.owner_resolver import home_paths_with_owner
        return configured_thread(replace(row, **workspace_changes(row, directory)), payload,
            home_paths_with_owner(home_paths(context.owner_home.root), context.owner_home))

    # LLM: 直接领域调用供W5/W6接线；两层创建范围须许可，不沿用源安装权限或回执。
    # 函数用途: 使用统一分叉处理器保留偏好并兼容消息边界别名。
    def fork(self, store, payload, authorized, context):
        from .thread_settings_v2 import ThreadSettingsV2Handlers
        self.require_thread(store, payload["source_thread_id"], authorized, context)
        if any(scope.get("created_by_installation") is not True for scope in (
                authorized.binding.grant.get("threads", {}), authorized.resource_scope.get("threads", {}))):
            raise HostAPIError("CAPABILITY_DENIED", 403)
        return ThreadSettingsV2Handlers(store, context, authorized=authorized).fork_thread(payload)

    # LLM: 回执与绑定事实同次提交且共用查询摘要；默认仍隐藏路径，绑定/分叉回执保留完整目录与谱系。
    # 函数用途: 保存生命周期或目录操作的准确原始结果。
    def receipted(self, row, authorized, key, fingerprint, status):
        data = thread_summary(row, authorized)
        state = thread_state(row)
        receipt = {"payload_hash": fingerprint, "activation_id": authorized.binding.activation_id,
                   "http_status": status, "data": data}
        state = {**state, "receipts": {**state.get("receipts", {}), key: receipt}}
        return contracts.DomainResult(status, data), replace(row, metadata={**row.metadata, _STATE_KEY: state})

    # LLM: 在线程锁内冻结task_ids，锁原goal及默认/任务独立claim至线程提交；已结案TaskLink不等于claim已结算。
    # 函数用途: 阻止归档默认线程、活跃回合、独立执行车道或任何未终结目标。
    def check_archive(self, store, row, context, activity_locks):
        from ..conversation.run_claim import detached_task_claim_scope_id
        from ..conversation.store_threads import _read_thread_record_report

        # 发表标记完成前保留前任锚点；标记完成后允许用户删除归档历史，活动后继自行保持可见。
        successors = set((row.metadata.get("succession_by_binding") or {}).values())
        if row.metadata.get("successor_thread_id"):
            successors.add(row.metadata["successor_thread_id"])
        for identifier in successors:
            child, error = _read_thread_record_report(store.storage.thread_path(identifier), thread_id=identifier)
            if error or child is None or child.metadata.get("succession_published") is not True:
                raise HostAPIError("THREAD_BUSY", 409)

        scopes = [row.thread_id, *(detached_task_claim_scope_id(row.thread_id, task_id) for task_id in store.tasks.iter_task_ids(row.thread_id))]
        activity_locks.enter_context(locked_file_transition(store.storage.goal_path(row.thread_id)))
        for scope in scopes:
            activity_locks.enter_context(locked_file_transition(store.storage.background_claim_path(scope)))
        goals, goal_error = store.goals.list_report(row.thread_id)
        if goal_error:
            raise HostAPIError("CORRUPT_THREAD", 500)
        for scope in scopes:
            claim, claim_error = store.claims.load_report(row.thread_id, claim_scope_id=scope)
            if claim_error:
                raise HostAPIError("CORRUPT_THREAD", 500)
            if claim.get("status") in {"running", "claimed"}:
                raise HostAPIError("THREAD_BUSY", 409)
        if (self.default_thread(context, row.thread_id) or row.active_task_ids
                or any(goal.status not in {"complete", "cleared", "cancelled"} for goal in goals)):
            raise HostAPIError("THREAD_BUSY", 409)


# 按会话归属登记删除范围，并在原消息锁下分批回收。
_MARKER_SCHEMA = "plugin_thread_delete.v1"
_INDEX_NAME = re.compile(r"[0-9a-f]{64}\.json")
_SHARDS = tuple(f"{value:02x}" for value in range(256))
_NODE_STORE_MEMBERS = (
    ".nodes.sqlite3-wal",
    ".nodes.sqlite3-shm",
    ".nodes.sqlite3-journal",
    ".nodes.sqlite3",
)
_NODE_STORE_LOCKS = (
    ".nodes.sqlite3.lock",
    ".nodes.sqlite3.recovery-intent.json.lock",
    ".nodes.sqlite3.generation.lock",
)


def _parts(root, path):
    return path.relative_to(root).parts


def _observe_file(root, parts):
    try:
        snapshot = inspect_file_snapshot_beneath(root, parts, require_dir_fd=True)
    except FileNotFoundError:
        return None
    return snapshot.stat if snapshot is not None else None


def _identity(root, parts):
    info = _observe_file(root, parts)
    return [info.st_dev, info.st_ino] if info is not None else None


def _directory_identity(root, parts):
    try:
        descriptor = open_directory_beneath(root, parts, require_dir_fd=True)
    except FileNotFoundError:
        return None
    try:
        stat_result = os.fstat(descriptor)
        return [stat_result.st_dev, stat_result.st_ino]
    finally:
        os.close(descriptor)


def _unlink(root, parts, *, stamp=None, identity=None):
    # 不打开 SQLite 文件，避免释放本进程已经持有的文件锁。
    try:
        parent = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
    except FileNotFoundError:
        return
    try:
        try:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise NoFollowPathError("thread deletion member is not a private regular file")
        if ((identity is not None and identity != [info.st_dev, info.st_ino])
                or (stamp is not None and _file_stamp(stamp) != _file_stamp(info))):
            raise NoFollowPathError("thread deletion member was replaced")
        os.unlink(parts[-1], dir_fd=parent)
        os.fsync(parent)
        return True
    finally:
        os.close(parent)


def _file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _same_inode(value):
    return type(value) is list and len(value) == 2 and all(type(part) is int for part in value)


def _unlink_sealed(root, parts, expected_digest, byte_limit, *, expected_size=None):
    snapshot = read_bytes_snapshot_beneath(root, parts, max_bytes=byte_limit, require_dir_fd=True)
    if snapshot is None:
        return 0
    raw = snapshot.content
    if ((expected_size is not None and len(raw) != expected_size)
            or hashlib.sha256(raw).hexdigest() != expected_digest):
        raise NoFollowPathError("thread deletion member does not match its canonical digest")
    _unlink(root, parts, stamp=snapshot.stat)
    return len(raw)


def _read_json(root, parts, limit):
    raw = read_bytes_beneath(root, parts, max_bytes=limit, require_dir_fd=True)
    if raw is None:
        return None
    value = json.loads(raw)
    if type(value) is not dict:
        raise ValueError("invalid deletion metadata")
    return value


def _layout(root, hot):
    raw = _read_json(root, _parts(root, hot.with_suffix(".manifest.json")), REQUEST_MAX_BYTES)
    if raw is None:
        return 0, [], None
    state = _manifest_chunk_witness(raw, encode=False)
    stage = None
    if state.get("phase") == "prepared":
        before, after = state["before"], state["after"]
        _validate_transcript_manifest(before, hot)
        _validate_transcript_manifest(after, hot)
        stage = state.get("new_identity")
        if (not _same_inode(stage) or after is None
                or (before is not None and before["segment_count"] >= after["segment_count"])):
            raise ValueError("invalid prepared transcript layout")
        layouts = (before, after)
    else:
        _validate_transcript_manifest(state, hot)
        layouts = (state,)
    roots = [[layout["segment_count"], layout.get("index")] for layout in layouts
             if layout is not None and layout["segment_count"]]
    return (roots[-1][0] if roots else 0), roots, stage


def _extra_rotation_members(root, archive, hot, segments, archive_identity):
    if archive_identity and not segments:
        directory = open_directory_beneath(root, archive, require_dir_fd=True)
        try:
            with os.scandir(directory) as entries:
                if next(entries, None) is not None:
                    return True
        finally:
            os.close(directory)
    following = segments + 1
    next_segment = (*archive, f"seg-{following:020d}.jsonl")
    next_stage = (*_parts(root, hot)[:-1], f".{hot.name}.rotation-{following}.stage")
    return _identity(root, next_segment) is not None or _identity(root, next_stage) is not None


def _marker(root, parts):
    state = _read_json(root, parts, REQUEST_MAX_BYTES)
    if state is None:
        return None
    integers = ("segments", "next_segment", "index_bucket")
    if (type(state) is not dict or state.get("schema") != _MARKER_SCHEMA
            or any(type(state.get(name)) is not int for name in integers)
            or (state.get("revision") is not None and (type(state["revision"]) is not int or state["revision"] < 1))
            or not 0 <= state["segments"] < 2**63 or not 1 <= state["next_segment"] <= state["segments"] + 1
            or not 0 <= state["index_bucket"] <= len(_SHARDS) + 1
            or type(state.get("index_roots")) is not list or len(state["index_roots"]) > 2
            or any(type(root_ref) is not list or len(root_ref) != 2 or type(root_ref[0]) is not int
                   or not 0 < root_ref[0] <= state["segments"] or type(root_ref[1]) is not dict
                   for root_ref in state["index_roots"])
            or (state["segments"] and (
                not state["index_roots"] or state["index_roots"][-1][0] != state["segments"]))
            or (state.get("hot_stamp") is not None and (
                type(state["hot_stamp"]) is not list or len(state["hot_stamp"]) != 5
                or any(type(part) is not int for part in state["hot_stamp"])))
            or any(not _same_inode(state.get(name))
                   for name in ("metadata_identity", "manifest_identity", "archive_identity", "index_identity",
                                "stage_identity")
                   if name == "metadata_identity" or state.get(name) is not None)):
        raise ValueError("invalid thread deletion marker")
    return state


def _save(root, parts, state):
    write_text_atomic_beneath(root, parts, canonical_json(state))


def _remove_empty(root, parts):
    try:
        parent = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
    except FileNotFoundError:
        return True
    try:
        try:
            os.rmdir(parts[-1], dir_fd=parent)
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                return False
            if error.errno != errno.ENOENT:
                raise
        else:
            os.fsync(parent)
        return True
    finally:
        os.close(parent)


@dataclass
class _DeleteReadBudget:
    max_bytes: int = TRANSCRIPT_MAX_SEGMENT_BYTES
    size: int = 0

    def exhausted(self):
        return self.size >= self.max_bytes

    def charge(self, *, size):
        self.size += size


def _delete_index_bucket(root, parts, required_prefix, budget, read_budget):
    node_members = set()
    try:
        directory = open_directory_beneath(root, parts, require_dir_fd=True)
    except FileNotFoundError:
        return budget, True
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if required_prefix is None:
                    if name in _SHARDS:
                        continue
                    if name == ".gc-quarantine":
                        # GC 保留原摘要文件名，隔离目录只接受叶子，并沿用本批预算。
                        budget, emptied = _delete_index_bucket(root, (*parts, name), "", budget, read_budget)
                        if not emptied:
                            return budget, False
                        continue
                    if name in _NODE_STORE_LOCKS:
                        continue
                    if name in _NODE_STORE_MEMBERS:
                        node_members.add(name)
                        continue
                if _INDEX_NAME.fullmatch(name) is None or (
                    required_prefix is not None and not name.startswith(required_prefix)
                ):
                    raise NoFollowPathError("unexpected transcript index member")
                if not budget or read_budget.max_bytes - read_budget.size < TRANSCRIPT_ROTATE_BYTES:
                    return budget, False
                size = _unlink_sealed(root, (*parts, name), name.removesuffix(".json"), TRANSCRIPT_ROTATE_BYTES)
                read_budget.charge(size=size)
                budget -= 1
    finally:
        os.close(directory)
    if node_members:
        from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard

        if not budget:
            return budget, False
        # 消息锁已封住写入。整批只排空一次连接，删除不签发恢复意图。
        try:
            with runtime_db_generation_guard(root.joinpath(*parts, ".nodes.sqlite3"),
                                             exclusive=True, create_intent=False):
                for name in _NODE_STORE_MEMBERS:
                    if name in node_members:
                        if not budget:
                            return budget, False
                        _unlink(root, (*parts, name))
                        budget -= 1
        except RuntimeDatabaseDeferred as exc:
            raise NoFollowPathError("transcript index generation is busy") from exc
    if required_prefix is not None and not _remove_empty(root, parts):
        return budget, False
    return budget, True


def _segment_descriptor(index, roots, number, budget):
    values = [index.get(root_ref, f"segment:{number}", read_budget=budget)
              for end, root_ref in roots if number <= end]
    if not values or type(values[0]) is not dict or any(value != values[0] for value in values):
        raise NoFollowPathError("missing or conflicting transcript segment descriptor")
    value = values[0]
    start, end, content_hash = value.get("start"), value.get("end"), value.get("sha256")
    if (type(start) is not int or type(end) is not int or not 0 <= start < end
            or end - start > TRANSCRIPT_MAX_SEGMENT_BYTES or type(content_hash) is not str
            or _INDEX_NAME.fullmatch(f"{content_hash}.json") is None):
        raise NoFollowPathError("invalid transcript segment descriptor")
    return end - start, content_hash


def _cleanup_archives(root, archive, state):
    budget = DELETE_BATCH_SIZE
    lookup_budget, bytes_budget = _DeleteReadBudget(), _DeleteReadBudget()
    index_parts = (*archive, "index")
    index = ImmutableJsonIndex(root, index_parts)
    while state["next_segment"] <= state["segments"] and budget:
        number = state["next_segment"]
        parts = (*archive, f"seg-{number:020d}.jsonl")
        if _identity(root, parts) is not None:
            try:
                size, content_hash = _segment_descriptor(index, state["index_roots"], number, lookup_budget)
            except MessageReadDeferred:
                return False
            if size > bytes_budget.max_bytes - bytes_budget.size:
                return False
            _unlink_sealed(root, parts, content_hash, size, expected_size=size)
            bytes_budget.charge(size=size)
        state["next_segment"] += 1
        budget -= 1
    if state["next_segment"] <= state["segments"]:
        return False

    while state["index_bucket"] <= len(_SHARDS) and budget:
        bucket = state["index_bucket"]
        shard = _SHARDS[bucket - 1] if bucket else None
        parts = (*index_parts, shard) if shard is not None else index_parts
        budget, emptied = _delete_index_bucket(root, parts, shard, budget, bytes_budget)
        if not emptied:
            return False
        state["index_bucket"] += 1
    if state["index_bucket"] <= len(_SHARDS):
        return False
    # 扫描顺序不能决定代次锁寿命。旧删除记录可能已扫完全部桶，只剩守卫生成的锁。
    for name in _NODE_STORE_LOCKS:
        if not budget:
            return False
        if _unlink(root, (*index_parts, name)):
            budget -= 1
    return True


def _pending(thread_id, code, instruction):
    return {"thread_id": thread_id, "deleted": False, "cleanup_pending": True,
            "cleanup_code": code, "next_action": instruction}


def _check_resume(state, handler, params, thread_id, operation_id):
    home = handler.context.owner_home
    if (state.get("thread_id") != thread_id or state.get("owner_id") != home.owner_id
            or state.get("owner_home") != str(home.home_dir)
            or (handler.authorized is not None and not thread_scoped(
                thread_id, {"installation_ref": state.get("installation_ref")}, handler.authorized))):
        raise HostAPIError("RESOURCE_NOT_FOUND", 404)
    revision = params.get("expected_revision")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise HostAPIError("INVALID_SCHEMA")
    if revision is not None and revision != state["revision"]:
        raise HostAPIError("REVISION_CONFLICT", 409)
    if state.get("operation_id") != operation_id:
        raise HostAPIError("THREAD_DELETE_PENDING", 409, message="请使用发起删除时的幂等键重试。")


def _deletion_paths(storage, thread_id):
    try:
        metadata, hot = storage.thread_path(thread_id), storage.message_path(thread_id)
    except (TypeError, ValueError):
        raise HostAPIError("RESOURCE_NOT_FOUND", 404) from None
    marker = (*_parts(storage.root, hot)[:-1], ".thread-delete", f"{hot.stem}.json")
    return metadata, hot, marker


def _preflight(store, context, authorized, thread_id, marker):
    try:
        state = _marker(store.storage.root, marker)
    except (OSError, ValueError):
        state = None
    if state is None:
        ConversationDomain(None, None, default_thread=lambda *_: False).require_thread(store, thread_id, authorized, context)
        return
    owner = context.owner_home
    if (state.get("thread_id") != thread_id or state.get("owner_id") != owner.owner_id
            or state.get("owner_home") != str(owner.home_dir)
            or not thread_scoped(thread_id, {"installation_ref": state.get("installation_ref")}, authorized)):
        raise HostAPIError("RESOURCE_NOT_FOUND", 404)


def _forget_hot(root, hot, expected_stamp):
    from ..conversation.message_selection import _POSITION_CACHE, _POSITION_CACHE_LOCK

    parts = _parts(root, hot)
    info = _observe_file(root, parts)
    if info is not None:
        if list(_file_stamp(info)) != expected_stamp:
            raise NoFollowPathError("thread deletion hot transcript was replaced")
        _unlink(root, parts, stamp=info)
        with _POSITION_CACHE_LOCK:
            _POSITION_CACHE.pop((info.st_dev, info.st_ino), None)


def _detach_indexes(storage, thread_id):
    from ..user_space import kept_files

    for index in (storage.bindings_path, storage.user_latest_path):
        present = (
            kept_files.exists(index)
            if kept_files.active_ref(index) is not None
            else (_identity(storage.root, _parts(storage.root, index)) is not None)
        )
        if present:
            with suppress(FileNotFoundError):  # absent: concurrently removed binding index needs no detach
                update_json_file_atomic(index, lambda data: {
                    key: value for key, value in data.items() if value != thread_id
                }, require_existing=True)


def delete_thread(handler, params, *, operation_id=None, commit=None):
    storage = handler.store.storage
    root, thread_id = storage.root, params.get("thread_id", "")
    metadata, hot, marker = _deletion_paths(storage, thread_id)
    metadata_parts, hot_parts = _parts(root, metadata), _parts(root, hot)
    manifest_parts = _parts(root, hot.with_suffix(".manifest.json"))
    if handler.authorized is not None:
        _preflight(handler.store, handler.context, handler.authorized, thread_id, marker)
    elif _marker(root, marker) is None:
        handler._require(params)
    archive = (*hot_parts[:-1], "archive", hot.stem)

    with locked_json_path(hot), locked_json_path(metadata), ExitStack() as locks:
        from ..conversation.store_threads import _drop_thread_overlay
        from ..conversation.thread_read_index import publish_thread
        from ..user_space import kept_files

        try:
            metadata_is_kept = kept_files.active_ref(metadata) is not None
            state = _marker(root, marker)
            if metadata_is_kept:
                try:
                    observed = [0, kept_files.stat(metadata).revision]
                except FileNotFoundError:  # absent: thread metadata already deleted in prior attempt
                    observed = None
            else:
                observed = _identity(root, metadata_parts)
        except (OSError, ValueError, sqlite3.Error):
            raise HostAPIError("THREAD_DELETE_STATE_UNREADABLE", 503, "unknown",
                               "无法确认线程删除状态。请修复存储后使用原请求重试。") from None
        if state is not None:
            _check_resume(state, handler, params, thread_id, operation_id)
            if observed is not None and state["metadata_identity"] != observed:
                raise HostAPIError("THREAD_DELETE_SOURCE_CHANGED", 409, "unknown",
                                   "线程元数据已变更，请核对本地存储和原删除记录。")
        if observed is not None or state is None:
            owner_domain = ConversationDomain(None, None, default_thread=lambda *_: False)
            if handler.authorized is not None:
                owner_domain.require_thread(handler.store, thread_id, handler.authorized, handler.context)
            row = handler._require(params)
            owner_domain.check_archive(handler.store, row, handler.context, locks)
            if state is None:
                try:
                    segments, index_roots, stage_identity = _layout(root, hot)
                    hot_info = _observe_file(root, hot_parts)
                    archive_identity = _directory_identity(root, archive)
                    if _extra_rotation_members(root, archive, hot, segments, archive_identity):
                        return _pending(thread_id, "THREAD_DELETE_ROTATION_UNPUBLISHED",
                                        "请核对或恢复未发表的转录轮转后使用原请求重试。")
                    index_identity = _directory_identity(root, (*archive, "index")) if archive_identity else None
                    state = {
                        "schema": _MARKER_SCHEMA, "thread_id": thread_id, "owner_id": row.owner_id,
                        "owner_home": row.owner_home, "installation_ref": thread_state(row).get("installation_ref"),
                        "operation_id": operation_id, "revision": params.get("expected_revision"),
                        "metadata_identity": observed, "segments": segments, "index_roots": index_roots,
                        "stage_identity": stage_identity,
                        "hot_stamp": list(_file_stamp(hot_info)) if hot_info is not None else None,
                        "manifest_identity": _identity(root, manifest_parts),
                        "archive_identity": archive_identity, "index_identity": index_identity,
                        "next_segment": 1, "index_bucket": 0,
                    }
                except (OSError, ValueError, TypeError, KeyError):
                    raise HostAPIError("THREAD_DELETE_LAYOUT_UNSAFE", 409, "not_started",
                                       "无法核验线程冷热文件归属。请修复清单或文件链接后重试。") from None
                _save(root, marker, state)

        # 先关闭活跃入口。掉电后用已刷盘的删除记录继续，已清除成员允许缺失。
        try:
            manifest_identity = _identity(root, manifest_parts)
            if manifest_identity is not None and manifest_identity != state["manifest_identity"]:
                raise NoFollowPathError("thread deletion transcript manifest was replaced")
            if state["segments"]:
                for field, parts in (("archive_identity", archive), ("index_identity", (*archive, "index"))):
                    identity = _directory_identity(root, parts)
                    if identity is not None and identity != state[field]:
                        raise NoFollowPathError("thread deletion archive was replaced")
            locks.enter_context(quiesce_transcript_derived(hot))
            if observed is not None:
                if metadata_is_kept:
                    kept_files.remove(metadata, missing_ok=True)
                    _drop_thread_overlay(metadata)
                    _drop_cached_thread(metadata)
                    publish_thread(handler.store.threads, metadata)
                else:
                    _unlink(root, metadata_parts)
                    _drop_cached_thread(metadata)
            for member in transcript_derived_paths(hot):
                _unlink(root, _parts(root, member))
            _forget_hot(root, hot, state.get("hot_stamp"))
            _detach_indexes(storage, thread_id)
            if state["stage_identity"] is not None:
                stage = f'.{hot.name}.rotation-{state["segments"]}.stage'
                _unlink(root, (*hot_parts[:-1], stage), identity=state["stage_identity"])
            if state["segments"] and not _cleanup_archives(root, archive, state):
                _save(root, marker, state)
                return _pending(thread_id, "THREAD_DELETE_BATCH_PENDING", "请使用原请求继续清理。")
            if state["segments"]:
                if not _remove_empty(root, (*archive, "index")) or not _remove_empty(root, archive):
                    raise NoFollowPathError("unproven transcript archive members remain")
            _unlink(root, manifest_parts)
        except (OSError, ValueError, sqlite3.Error):
            with suppress(OSError):
                _save(root, marker, state)
            return _pending(thread_id, "THREAD_DELETE_STORAGE_BLOCKED", "请核查线程存储后使用原请求重试。")

        result = {"thread_id": thread_id, "deleted": True}
        if commit is not None:
            commit(result, state.get("installation_ref"))
        # 回执先持久化。若现场无法移除记录，重放仍可使用已提交回执。
        if commit is None:
            _unlink(root, marker)
        else:
            with suppress(OSError):
                _unlink(root, marker)
        return result
