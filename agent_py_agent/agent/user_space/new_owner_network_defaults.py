"""按账号来源初始化网络权限，并在原部署事务中修改模板与补记审计。"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import write_bytes_atomic_beneath
from ..settings.new_owner_network_defaults import (
    BASE_TEMPLATE_SOURCES,
    GROUP_TEMPLATE_SOURCE,
    NETWORK_DEFAULTS_DOCUMENT,
    NETWORK_DEFAULTS_DOCUMENT_PARTS,
    NETWORK_DEFAULTS_SCHEMA,
    NETWORK_GROUP_DEFAULTS_DOCUMENT,
    NETWORK_GROUP_DEFAULTS_DOCUMENT_PARTS,
    NETWORK_GROUP_DEFAULTS_SCHEMA,
    TEMPLATE_CONFIG_KEYS,
    TEMPLATE_SOURCES,
    NetworkDefaultsSnapshot,
    NetworkDefaultsUnavailable,
    NetworkDefaultsUpdateError,
    combine_network_defaults,
    external_group_owner_network_block,
    external_owner_network_block,
    local_owner_network_block,
    network_defaults_digest,
    normalize_network_template,
    packaged_network_templates,
    parse_base_network_defaults,
    parse_group_network_defaults,
    read_base_network_defaults,
    read_group_network_defaults,
    read_network_defaults,
    template_config_value,
    template_summary,
)

NETWORK_DEFAULTS_AUDIT_KIND = "defaults_update"
NETWORK_DEFAULTS_AUDIT_OWNER = "local/main"
AUDIT_ENTRY_FIELDS = ("actor_owner_id", "previous_revision", "revision", "changed", "before", "after")
_UPDATE_FIELDS = frozenset({"expected_revision", *TEMPLATE_SOURCES})


# LLM: 审计组账号的最小权限下限：关网且出站只到公网，与改动前本地种子逐字节相同；任何普通用户模板都不能放宽它。
#   本地账号登记不可读或未启用时的种子也取这一块（失败关闭）；没有账号登记的本地 owner 取 external 模板，不走这里。
# 函数用途: 返回审计组账号首次种子使用的 network 块（每次新副本）。
def audit_group_network_block() -> dict[str, object]:
    return {"enabled": False, "egress": {"mode": "public_only", "allow": []}}


# LLM: 审计组不读文档：模板文档损坏时审计组账号仍按最小权限创建，普通模板也无从放宽它；普通本地账号只读主文档。
# 函数用途: 返回新本地账号首次 permissions.json 的 network 块。
def local_user_network_block(root: str | Path, *, in_audit_group: bool) -> dict:
    if in_audit_group:
        return audit_group_network_block()
    return local_owner_network_block(root)


# LLM: local/<uid> 首次种子按 owner 的来历分三类：uid 不可能是登记账号（validate_local_user_id 拒绝）或账号登记不存在
#   （如瘦 TUI 以自己的 uid 首次连入）取管理员 external 模板，随包默认 {"enabled": true} 与 #203 前的种子逐字节相同；
#   账号登记不可读或不是 enabled 按最小权限（关网）；已启用账号与 LocalUserLifecycle 同口径（审计组最小权限，其余取本地模板）。
#   先校验 uid 再读登记，才能区分“不可能登记”与“登记不可读”；只读账号登记，不取账号锁、不改登记；
#   模板文档不可读时与外部来源同样抛 NetworkDefaultsUnavailable 拒绝初始化。
# 函数用途: 返回本地普通账号首次或重建 permissions.json 时的 network 块。
def reseeded_local_user_network_block(root: str | Path, user_id: str) -> dict:
    from ..plugin_host.errors import HostAPIError
    from ..plugin_host.owner_context import validate_local_user_id
    from .local_user_store import LocalUserStore

    try:
        validate_local_user_id(user_id)
    except HostAPIError:
        return external_owner_network_block(root)
    try:
        user = LocalUserStore(root).get(user_id)
    except (HostAPIError, OSError, ValueError, TypeError):
        return audit_group_network_block()
    if user is None:
        return external_owner_network_block(root)
    if user.status != "enabled":
        return audit_group_network_block()
    return local_user_network_block(root, in_audit_group=user.in_audit_group)


# LLM: 请求只含 expected_revision 与至少一个模板；未出现的模板保持原值。校验全部完成才进入锁，拒绝时没有任何副作用。
#   external_group 存在独立文档，与 external/local 同一请求无法一次原子提交，必须单独提交（每次提交恰好改一份文档）。
# 函数用途: 校验修改请求并返回期望修订号与规范化后的模板变更。
def _validated_update_request(request: object) -> tuple[int, dict[str, dict]]:
    if (type(request) is not dict or not request.keys() <= _UPDATE_FIELDS or "expected_revision" not in request
            or not request.keys() & set(TEMPLATE_SOURCES)):
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", field="body")
    if GROUP_TEMPLATE_SOURCE in request and request.keys() & set(BASE_TEMPLATE_SOURCES):
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", field=GROUP_TEMPLATE_SOURCE)
    expected = request["expected_revision"]
    if type(expected) is not int or expected < 0:
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", field="expected_revision")
    changes = {source: normalize_network_template(request[source], source) for source in TEMPLATE_SOURCES
               if source in request}
    return expected, changes


# 函数用途: 写入失败后重读全局修订号，读不到或不合法返回 None。
def _observed_revision(root: Path) -> int | None:
    try:
        return read_network_defaults(root).revision
    except NetworkDefaultsUnavailable:
        return None


# 函数用途: 写入失败后重读被写那份文档自身的修订号（缺失为 0），读不到或不合法返回 None。
def _observed_document_revision(root: Path, parts: tuple[str, str]) -> int | None:
    try:
        if parts == NETWORK_DEFAULTS_DOCUMENT_PARTS:
            return read_base_network_defaults(root).revision
        group = read_group_network_defaults(root)
        return 0 if group is None else group[0]
    except NetworkDefaultsUnavailable:
        return None


# 函数用途: 生成写入出站审计账本的条目字段（不含请求摘要和时间，账本自带记录时间）。
def audit_entry_fields(change: dict) -> dict[str, object]:
    return {"operation_id": change["operation_id"], **{key: change[key] for key in AUDIT_ENTRY_FIELDS}}


# LLM: 文档锁内重读并比对修订号（CAS）；与 last_change 完全相同的请求（同操作者、同期望修订号、同请求摘要）按回放成功，
#   并按原 operation_id 幂等补记账本，不写第二条。内容不变不写盘、不记审计。真正修改前先确认上一条修改已入账（幂等），
#   确认不了就不开始，保证每次修改恰好一条账本记录；新文档一次原子替换，写入异常后按重读结果报告 committed /
#   not_started / unknown；提交后入账失败报 committed + 待补记，原请求重发即补记、不会再改模板。
#   CAS 与回放都按全局修订号（主文档 + 群组文档）；external/local 修改只写主文档，last_change 与账本条目保持旧两来源形状
#   （回滚后旧版本可读、可原样补记）；external_group 修改只写群组文档，条目按全局修订号并覆盖三个来源。群组模板尚在沿用
#   external 时显式提交同值也落盘钉住（之后改 external 不再带动群组）。
# 函数用途: 以修订号 CAS 更新模板并写一条审计，返回 (快照, 是否改变, 是否回放)。
def update_network_defaults(root: str | Path, request: object, *, actor_owner_id: str,
                            publish_audit: Callable[[dict], bool],
                            deadline_s: float | None = None) -> tuple[NetworkDefaultsSnapshot, bool, bool]:
    expected, changes = _validated_update_request(request)
    request_digest = network_defaults_digest({"expected_revision": expected, "templates": changes})
    root = Path(root)
    try:
        with locked_json_path(root.joinpath(*NETWORK_DEFAULTS_DOCUMENT_PARTS), deadline_s=deadline_s):
            base, group = read_base_network_defaults(root), read_group_network_defaults(root)
            current, last_previous = combine_network_defaults(base, group)
            last = current.last_change
            if current.revision != expected:
                if (last is not None and last_previous == expected
                        and last["request_sha256"] == request_digest and last["actor_owner_id"] == actor_owner_id):
                    if not publish_audit(audit_entry_fields(last)):
                        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_AUDIT_PENDING", effect="committed",
                                                         details={"current_revision": current.revision})
                    return current, False, True
                raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_CONFLICT",
                                                 details={"current_revision": current.revision})
            templates = {**current.templates, **changes}
            group_update = GROUP_TEMPLATE_SOURCE in changes
            if templates == current.templates and not (group_update and not current.external_group_explicit):
                return current, False, False
            if last is not None and not publish_audit(audit_entry_fields(last)):
                raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_AUDIT_UNAVAILABLE",
                                                 details={"current_revision": current.revision})
            sources = TEMPLATE_SOURCES if group_update else BASE_TEMPLATE_SOURCES
            previous = current.revision if group_update else base.revision
            change = {
                "operation_id": uuid.uuid4().hex,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "actor_owner_id": actor_owner_id,
                "previous_revision": previous,
                "revision": previous + 1,
                "request_sha256": request_digest,
                "changed": ([GROUP_TEMPLATE_SOURCE] if group_update else
                            [source for source in sources if templates[source] != current.templates[source]]),
                "before": {source: template_summary(current.templates[source]) for source in sources},
                "after": {source: template_summary(templates[source]) for source in sources},
            }
            if group_update:
                parts = NETWORK_GROUP_DEFAULTS_DOCUMENT_PARTS
                payload = {"schema_version": NETWORK_GROUP_DEFAULTS_SCHEMA, "revision": 1 + (group[0] if group else 0),
                           "template": templates[GROUP_TEMPLATE_SOURCE], "last_change": change}
            else:
                parts = NETWORK_DEFAULTS_DOCUMENT_PARTS
                payload = {"schema_version": NETWORK_DEFAULTS_SCHEMA, "revision": change["revision"],
                           "templates": {source: templates[source] for source in sources}, "last_change": change}
            encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
            if len(encoded) > 1_048_576:
                raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", field="body")
            try:
                write_bytes_atomic_beneath(root, parts, encoded)
            except OSError as exc:
                observed = _observed_document_revision(root, parts)
                effect = ("committed" if observed == payload["revision"] else
                          "not_started" if observed == payload["revision"] - 1 else "unknown")
                raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_WRITE_UNCERTAIN", effect=effect,
                                                 details={"observed_revision": _observed_revision(root)}) from exc
            committed = (combine_network_defaults(base, parse_group_network_defaults(encoded)) if group_update
                         else combine_network_defaults(parse_base_network_defaults(encoded), group))[0]
            if not publish_audit(audit_entry_fields(change)):
                raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_AUDIT_PENDING", effect="committed",
                                                 details={"current_revision": committed.revision})
            return committed, True, False
    except BlockingIOError as exc:
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_BUSY") from exc


__all__ = [
    "AUDIT_ENTRY_FIELDS",
    "GROUP_TEMPLATE_SOURCE",
    "NETWORK_DEFAULTS_AUDIT_KIND",
    "NETWORK_DEFAULTS_AUDIT_OWNER",
    "NETWORK_DEFAULTS_DOCUMENT",
    "NETWORK_DEFAULTS_SCHEMA",
    "NETWORK_GROUP_DEFAULTS_DOCUMENT",
    "NETWORK_GROUP_DEFAULTS_SCHEMA",
    "TEMPLATE_CONFIG_KEYS",
    "TEMPLATE_SOURCES",
    "NetworkDefaultsSnapshot",
    "NetworkDefaultsUnavailable",
    "NetworkDefaultsUpdateError",
    "audit_entry_fields",
    "audit_group_network_block",
    "external_group_owner_network_block",
    "external_owner_network_block",
    "local_user_network_block",
    "normalize_network_template",
    "packaged_network_templates",
    "read_network_defaults",
    "reseeded_local_user_network_block",
    "template_config_value",
    "template_summary",
    "update_network_defaults",
]
