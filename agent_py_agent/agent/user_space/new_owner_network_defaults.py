# LLM: 新 owner 网络默认模板的唯一权威是宿主根下 config/new_owner_network_defaults.json（H3 宿主配置目录，模型工具只读）；
#   文档不存在时取 AgentConfig 随包默认（与 agent_config.yaml 同值），逐字节等于改动前写死的种子。只在 permissions.json
#   真正缺失、首次初始化时现读，不缓存：管理员切换后下一个新 owner 立即生效，既有 owner 的权限文件从不改写。
#   审计组账号固定最小权限，不读普通用户模板；永久基线（metadata、回环、未指定地址、localhost）不能出现在模板 allow 里。
#   external_group（新群组 owner）模板存同目录独立文档 config/new_owner_network_defaults.external_group.json，未单独设置前
#   沿用 external 模板；主文档形状不变，旧版本回滚后照常读取、照常种子个人外部与本地 owner。
#   审计轨迹在宿主出站审计账本（/admin/network-policies/audit，kind=defaults_update）：文档只留最近一次修改 last_change
#   作回放判定与补记依据，提交后按同一 operation_id 幂等写入账本，下一次修改前先确认上一条已入账，每次修改恰好一条。
# 模块用途: 读取、校验并按修订号 CAS 更新新 owner 网络默认模板，给各来源首次种子提供 network 块。
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..common import nofollow_fs
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..contracts.gates.network_safety import (
    PERMANENT_BLOCKED_HOSTS,
    PERMANENT_BLOCKED_NETWORKS,
    PERMANENT_LOOPBACK_NETWORKS,
    NetworkEgressInvalid,
    parsed_egress_rules,
    resolve_network_egress_policy,
    validate_network_egress,
)

NETWORK_DEFAULTS_SCHEMA = "new-owner-network-defaults.v1"
# 对外展示的文档位置模板，不暴露宿主真实路径。
NETWORK_DEFAULTS_DOCUMENT = "<my_agent_home>/config/new_owner_network_defaults.json"
# 模板修改审计条目在出站审计账本里的类别与记账 owner（模板属宿主级配置，记在宿主管理员 local/main 名下）。
NETWORK_DEFAULTS_AUDIT_KIND = "defaults_update"
NETWORK_DEFAULTS_AUDIT_OWNER = "local/main"
_DOCUMENT_PARTS = ("config", "new_owner_network_defaults.json")
TEMPLATE_SOURCES = ("external", "external_group", "local")
# 模板来源与 AgentConfig / agent_config.yaml 键名一一对应；随包默认只从这三个字段取。
TEMPLATE_CONFIG_KEYS = {
    "external": "new_owner_network_template_external",
    "external_group": "new_owner_network_template_external_group",
    "local": "new_owner_network_template_local",
}
# LLM: 主文档只存 external/local 两份模板（bcbda47d8 等旧版本读取端要求 templates 恰为这两个键，旧出站审计账本也只收
#   这两个来源的 changed/before/after）；external_group 存在同目录的独立文档里，旧版本回滚后看不到也不受影响。
#   全局修订号 = 主文档 revision + 群组文档 revision：每次提交恰好让其中一份加一（旧版本回滚期间的提交也一样），单调递增。
_DOCUMENT_TEMPLATE_SOURCES = ("external", "local")
GROUP_TEMPLATE_SOURCE = "external_group"
NETWORK_GROUP_DEFAULTS_SCHEMA = "new-owner-network-defaults.external-group.v1"
# 对外展示的群组模板文档位置模板，不暴露宿主真实路径。
NETWORK_GROUP_DEFAULTS_DOCUMENT = "<my_agent_home>/config/new_owner_network_defaults.external_group.json"
_GROUP_DOCUMENT_PARTS = ("config", "new_owner_network_defaults.external_group.json")
_TEMPLATE_FIELDS = frozenset({"enabled", "egress"})
_DOCUMENT_FIELDS = frozenset({"schema_version", "revision", "templates", "last_change"})
_GROUP_DOCUMENT_FIELDS = frozenset({"schema_version", "revision", "template", "last_change"})
_UPDATE_FIELDS = frozenset({"expected_revision", *TEMPLATE_SOURCES})
_EGRESS_FIELDS = ("mode", "allow", "deny", "denied_ports")
# 账本条目字段：修订号、操作者、变化来源与前后模式摘要；不含 allow 原文、请求原文或凭据。
AUDIT_ENTRY_FIELDS = ("actor_owner_id", "previous_revision", "revision", "changed", "before", "after")
# 永久基线网段：云 metadata、回环，以及运行判定同样当作本机的未指定地址（与 netns 出站基线同为 0.0.0.0/8、::/128）。
_BASELINE_NETWORKS = (
    *PERMANENT_BLOCKED_NETWORKS,
    *PERMANENT_LOOPBACK_NETWORKS,
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::/128"),
)
_BASELINE_DOMAINS = (*sorted(PERMANENT_BLOCKED_HOSTS), "localhost")


# LLM: 读失败与内容非法分两个码；种子尚未写入、也没有创建任何 owner 目录，修复文档后原样重试即可。
# 类用途: 新 owner 网络默认模板文档不可读或不合法，调用方失败关闭。
class NetworkDefaultsUnavailable(OSError):
    # 函数用途: 保存稳定错误码与可执行的中文说明。
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# LLM: 只携带结构化字段（错误码、字段路径、副作用、细节），给人看的下一步由管理入口按错误码给出。
# 类用途: 模板修改请求被拒绝或写入结果需要核对。
class NetworkDefaultsUpdateError(ValueError):
    # 函数用途: 保存错误码、出错字段、副作用状态和可公开的细节。
    def __init__(self, code: str, *, field: str = "", effect: str = "not_started", details: dict | None = None):
        super().__init__(code)
        self.code, self.field, self.effect = code, field, effect
        self.details = dict(details or {})


# LLM: 模板内容是规范化后的 network 块；每次取用都给深拷贝，调用方改动不会回写共享快照。last_change 为 None 表示随包默认。
#   external_group_explicit 为 False 表示群组模板尚未单独设置：有主文档时沿用其 external 模板，否则取随包默认。
# 类用途: 一次读取得到的模板修订号、来源、模板与最近一次修改记录。
@dataclass(frozen=True)
class NetworkDefaultsSnapshot:
    revision: int
    source: str
    templates: dict
    last_change: dict | None
    external_group_explicit: bool = False

    # 函数用途: 返回某个来源模板的独立副本。
    def template(self, source: str) -> dict:
        return copy.deepcopy(self.templates[source])


# LLM: 随包默认只取 AgentConfig 字段默认（测试锁定与 agent_config.yaml 同值），不在这里再写一份；每次返回新副本。
# 函数用途: 返回各来源的随包默认 network 块。
def packaged_network_templates() -> dict[str, dict]:
    from ..settings.config import AgentConfig

    fields = AgentConfig.__dataclass_fields__
    return {source: fields[key].default_factory() for source, key in TEMPLATE_CONFIG_KEYS.items()}


# LLM: 审计组账号的最小权限下限：关网且出站只到公网，与改动前本地种子逐字节相同；任何普通用户模板都不能放宽它。
#   本地账号登记不可读或未启用时的种子也取这一块（失败关闭）；没有账号登记的本地 owner 取 external 模板，不走这里。
# 函数用途: 返回审计组账号首次种子使用的 network 块（每次新副本）。
def audit_group_network_block() -> dict[str, object]:
    return {"enabled": False, "egress": {"mode": "public_only", "allow": []}}


# LLM: 单条规则按解析后的结构判断：网段与基线网段有任何重叠即拒（部分重叠也算想放行基线）；精确主机是基线域名或其子域、
#   通配后缀与基线域名互为父子（会匹配到基线主机）都拒。解析不了的条目交给规范校验器报字段错误。
# 函数用途: 判断一条 allow 规则是否触碰永久基线。
def _rule_touches_baseline(rule) -> bool:
    network = rule.network
    if network is not None:
        return any(network.version == reserved.version and network.overlaps(reserved) for reserved in _BASELINE_NETWORKS)
    if rule.host:
        return any(rule.host == domain or rule.host.endswith(f".{domain}") for domain in _BASELINE_DOMAINS)
    suffix = rule.suffix
    return any(suffix == domain or suffix.endswith(f".{domain}") or domain.endswith(f".{suffix}")
               for domain in _BASELINE_DOMAINS)


# LLM: 先于规范校验逐条检查，使放行基线的尝试得到专用错误码，而不是笼统的格式错误；只看 allow，deny 只会更严。
# 函数用途: 拒绝模板 allow 中触碰永久基线的条目。
def _reject_baseline_allow(values: object, field: str) -> None:
    if type(values) not in (list, tuple):
        return
    for index, text in enumerate(values):
        if type(text) is not str:
            continue
        try:
            (rule,) = parsed_egress_rules((text,))
        except NetworkEgressInvalid:
            continue
        if _rule_touches_baseline(rule):
            raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_BASELINE_PROTECTED", field=field,
                                             details={"index": index, "entry": rule.text})


# 函数用途: 找出规范校验失败的具体 egress 子字段，给出可直接修正的字段路径。
def _egress_error_field(egress: dict, field: str) -> str:
    for name in _EGRESS_FIELDS:
        if name in egress:
            try:
                validate_network_egress({name: egress[name]})
            except NetworkEgressInvalid:
                return f"{field}.egress.{name}"
    return f"{field}.egress"


# LLM: 与管理员逐 owner 修改同一规范校验器；只保留调用方给出的 egress 键（与 _explicit_policy 同口径），egress 为 null
#   或省略表示按身份默认出站策略。存储形式即规范形式，读回时据此核对文档未被篡改。
# 函数用途: 校验并规范化一个模板 network 块，不合法时给出字段路径与专用错误码。
def normalize_network_template(value: object, field: str) -> dict[str, object]:
    if type(value) is not dict or not value.keys() <= _TEMPLATE_FIELDS:
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", field=field)
    if type(value.get("enabled")) is not bool:
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", field=f"{field}.enabled")
    block: dict[str, object] = {"enabled": value["enabled"]}
    egress = value.get("egress")
    if egress is None:
        return block
    if type(egress) is not dict:
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_REQUEST_INVALID", field=f"{field}.egress")
    _reject_baseline_allow(egress.get("allow"), f"{field}.egress.allow")
    try:
        validated = validate_network_egress(egress)
    except NetworkEgressInvalid:
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_EGRESS_INVALID",
                                         field=_egress_error_field(egress, field)) from None
    block["egress"] = {key: list(validated[key]) if type(validated[key]) is tuple else validated[key] for key in egress}
    return block


# LLM: 模板只用于非管理员 owner，出站默认按非管理员身份解析：关网即 default_closed，有效模式 allowlist 即 allowlist，
#   其余（open/public_only）即 default_open。三种模式名只是投影，权威仍是 #195 network 字段本身。
# 函数用途: 生成模板的模式、开关、有效出站模式与内容摘要。
def template_summary(block: dict) -> dict[str, object]:
    egress_mode = resolve_network_egress_policy(block.get("egress"), local_admin=False).mode
    if not block["enabled"]:
        mode = "default_closed"
    else:
        mode = "allowlist" if egress_mode == "allowlist" else "default_open"
    return {"mode": mode, "enabled": block["enabled"], "egress_mode": egress_mode, "sha256": _digest(block)}


# 函数用途: 计算 JSON 值的规范 SHA-256 摘要。
def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


# LLM: 随包默认也走同一校验，配置默认被改坏时失败关闭，不把非法块写进新 owner。
# 函数用途: 返回校验过的随包默认模板。
def _validated_packaged_templates() -> dict[str, dict]:
    templates = packaged_network_templates()
    try:
        checked = {source: normalize_network_template(templates[source], source) for source in TEMPLATE_SOURCES}
    except NetworkDefaultsUpdateError as exc:
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID",
            f"随包默认模板字段 {exc.field} 不合法，新 owner 未初始化；请修正 AgentConfig 默认值后重启。") from None
    if checked != templates:
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID", "随包默认模板不是规范形式，新 owner 未初始化；请修正 AgentConfig 默认值后重启。")
    return checked


# LLM: 与 owner 权限文件同口径的 no-follow 有界读（上限 1 MiB，与 permissions.json 读取上限一致）；不存在返回 None，
#   其余失败一律按不可读报告，不猜默认。平台缺 dir_fd 时按同模块 portable 链读取（部署策略同做法）。
# 函数用途: 读取模板文档（默认主文档，或指定的群组文档）原始字节。
def _read_document(root: Path, parts: tuple[str, str] = _DOCUMENT_PARTS,
                   display: str = NETWORK_DEFAULTS_DOCUMENT) -> bytes | None:
    try:
        return read_bytes_beneath(root, parts, max_bytes=1_048_576,
                                  require_dir_fd=nofollow_fs._supports_dir_fd())
    except ManagedFileReadLimitExceeded:
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID",
            f"{display} 超过读取上限，新 owner 未初始化；请从备份恢复该文件，或删除后重新提交模板。") from None
    except OSError as exc:
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_UNAVAILABLE",
            f"无法读取 {display}（{type(exc).__name__}），新 owner 未初始化；"
            "请检查宿主 config 目录权限与磁盘后重试。") from None


# LLM: 最近一次修改记录是回放判定与账本补记的依据，字段与类型逐项核对，修订号必须与文档修订号一致。
# 函数用途: 校验文档中的 last_change，不合法时抛 ValueError。
def _check_last_change(entry: object, revision: int) -> None:
    if (type(entry) is not dict or entry.get("revision") != revision or type(entry.get("previous_revision")) is not int
            or not 0 <= entry["previous_revision"] < revision or type(entry.get("operation_id")) is not str
            or len(entry["operation_id"]) != 32 or type(entry.get("request_sha256")) is not str
            or type(entry.get("actor_owner_id")) is not str or type(entry.get("changed")) is not list
            or type(entry.get("before")) is not dict or type(entry.get("after")) is not dict):
        raise ValueError("last_change")


# LLM: 严格解码（重复键、非有限数都拒）并逐字段核对：模板必须已是规范形式且不触碰基线，last_change 带回放判定所需字段。
# 函数用途: 把文档字节解析为快照，内容不合法时失败关闭。
def _parse_document(raw: bytes) -> NetworkDefaultsSnapshot:
    from ..plugin_host.owner_context import reject_constant, unique_object

    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
        if type(document) is not dict or document.keys() != _DOCUMENT_FIELDS:
            raise ValueError("fields")
        revision, templates = document["revision"], document["templates"]
        if (document["schema_version"] != NETWORK_DEFAULTS_SCHEMA or type(revision) is not int or revision < 1
                or type(templates) is not dict or templates.keys() != set(_DOCUMENT_TEMPLATE_SOURCES)):
            raise ValueError("schema")
        for source in _DOCUMENT_TEMPLATE_SOURCES:
            if normalize_network_template(templates[source], source) != templates[source]:
                raise ValueError("template")
        _check_last_change(document["last_change"], revision)
    except (ValueError, UnicodeDecodeError, RecursionError, NetworkDefaultsUpdateError):
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID",
            f"{NETWORK_DEFAULTS_DOCUMENT} 内容不合法，新 owner 未初始化；请从备份恢复该文件，"
            "或删除它回到随包默认后重新提交模板。") from None
    return NetworkDefaultsSnapshot(revision, "admin_document", templates, document["last_change"])


# LLM: 群组文档与主文档同口径严格解码、逐字段核对；last_change 的修订号是提交时的全局修订号（不小于本文档修订号），
#   changed 恒为 ["external_group"]，before/after 覆盖三个来源。
# 函数用途: 把群组模板文档字节解析为 (文档修订号, 模板, 最近一次修改)，内容不合法时失败关闭。
def _parse_group_document(raw: bytes) -> tuple[int, dict, dict]:
    from ..plugin_host.owner_context import reject_constant, unique_object

    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
        if type(document) is not dict or document.keys() != _GROUP_DOCUMENT_FIELDS:
            raise ValueError("fields")
        revision, template, last = document["revision"], document["template"], document["last_change"]
        if (document["schema_version"] != NETWORK_GROUP_DEFAULTS_SCHEMA or type(revision) is not int or revision < 1
                or normalize_network_template(template, GROUP_TEMPLATE_SOURCE) != template):
            raise ValueError("schema")
        head = last.get("revision") if type(last) is dict else None
        if type(head) is not int or head < revision:
            raise ValueError("last_change")
        _check_last_change(last, head)
        if last["changed"] != [GROUP_TEMPLATE_SOURCE] or any(
                last[side].keys() != set(TEMPLATE_SOURCES) for side in ("before", "after")):
            raise ValueError("last_change")
    except (ValueError, UnicodeDecodeError, RecursionError, NetworkDefaultsUpdateError):
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID",
            f"{NETWORK_GROUP_DEFAULTS_DOCUMENT} 内容不合法，新群组 owner 未初始化；请从备份恢复该文件，"
            "或删除它回到沿用 external 模板后重新提交 external_group。") from None
    return revision, template, last


# 函数用途: 读取并解析群组模板文档，不存在返回 None。
def _read_group_document(root: Path) -> tuple[int, dict, dict] | None:
    raw = _read_document(root, _GROUP_DOCUMENT_PARTS, NETWORK_GROUP_DEFAULTS_DOCUMENT)
    return None if raw is None else _parse_group_document(raw)


# 函数用途: 读取主文档（缺失即随包默认）得到 external/local 的权威快照，不读群组文档。
def _read_base(root: Path) -> NetworkDefaultsSnapshot:
    raw = _read_document(root)
    if raw is None:
        return NetworkDefaultsSnapshot(0, "packaged_default", _validated_packaged_templates(), None)
    return _parse_document(raw)


# LLM: 群组模板单独设置过取群组文档；否则有主文档时沿用其 external 模板（两键旧文档的回退规则），没有主文档取随包默认。
#   最近一次修改按全局修订号判定：群组文档 last_change 的修订号等于当前全局修订号时它最新，否则是主文档那条（主文档
#   last_change 记本文档修订号，提交前全局修订号 = 其 previous_revision + 当时未变的群组文档修订号）。
# 函数用途: 由主文档快照与群组文档合成三来源快照，并给出最近一次修改的提交前全局修订号（供回放判定）。
def _combined(base: NetworkDefaultsSnapshot,
              group: tuple[int, dict, dict] | None) -> tuple[NetworkDefaultsSnapshot, int | None]:
    group_revision = 0 if group is None else group[0]
    revision = base.revision + group_revision
    group_template = group[1] if group is not None else base.templates.get(GROUP_TEMPLATE_SOURCE,
                                                                           base.templates["external"])
    templates = {"external": base.templates["external"], GROUP_TEMPLATE_SOURCE: group_template,
                 "local": base.templates["local"]}
    if group is not None and group[2]["revision"] == revision:
        last, previous = group[2], group[2]["previous_revision"]
    elif base.last_change is not None:
        last, previous = base.last_change, base.last_change["previous_revision"] + group_revision
    else:
        last, previous = None, None
    source = "admin_document" if base.source == "admin_document" or group is not None else "packaged_default"
    return NetworkDefaultsSnapshot(revision, source, templates, last, group is not None), previous


# LLM: 文档缺失即随包默认（修订号 0）；不写盘、不缓存，每次调用反映当前文档（主文档与群组文档各读一次）。
# 函数用途: 读取当前生效的新 owner 网络默认模板。
def read_network_defaults(root: str | Path) -> NetworkDefaultsSnapshot:
    root = Path(root)
    return _combined(_read_base(root), _read_group_document(root))[0]


# LLM: 个人外部 owner（及无账号登记的本地 owner）只读主文档，与改动前同一次读取；群组文档损坏不影响它们。
# 函数用途: 返回外部来源个人（飞书等 providers/<p>/users/<id>）新 owner 首次 permissions.json 的 network 块。
def external_owner_network_block(root: str | Path) -> dict:
    return copy.deepcopy(_read_base(Path(root)).templates["external"])


# LLM: 单独设置过群组模板时只读群组文档；否则按回退规则读主文档。只影响之后首次初始化的群组，既有 owner 从不改写。
# 函数用途: 返回外部来源群组（providers/<p>/groups/<id>）新 owner 首次 permissions.json 的 network 块。
def external_group_owner_network_block(root: str | Path) -> dict:
    root = Path(root)
    group = _read_group_document(root)
    if group is not None:
        return copy.deepcopy(group[1])
    base = _read_base(root)
    return copy.deepcopy(base.templates.get(GROUP_TEMPLATE_SOURCE, base.templates["external"]))


# LLM: 审计组不读文档：模板文档损坏时审计组账号仍按最小权限创建，普通模板也无从放宽它；普通本地账号只读主文档。
# 函数用途: 返回新本地账号首次 permissions.json 的 network 块。
def local_user_network_block(root: str | Path, *, in_audit_group: bool) -> dict:
    if in_audit_group:
        return audit_group_network_block()
    return copy.deepcopy(_read_base(Path(root)).templates["local"])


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
    if GROUP_TEMPLATE_SOURCE in request and request.keys() & set(_DOCUMENT_TEMPLATE_SOURCES):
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
        if parts == _DOCUMENT_PARTS:
            return _read_base(root).revision
        group = _read_group_document(root)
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
    request_digest = _digest({"expected_revision": expected, "templates": changes})
    root = Path(root)
    try:
        with locked_json_path(root.joinpath(*_DOCUMENT_PARTS), deadline_s=deadline_s):
            base, group = _read_base(root), _read_group_document(root)
            current, last_previous = _combined(base, group)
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
            sources = TEMPLATE_SOURCES if group_update else _DOCUMENT_TEMPLATE_SOURCES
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
                parts = _GROUP_DOCUMENT_PARTS
                payload = {"schema_version": NETWORK_GROUP_DEFAULTS_SCHEMA, "revision": 1 + (group[0] if group else 0),
                           "template": templates[GROUP_TEMPLATE_SOURCE], "last_change": change}
            else:
                parts = _DOCUMENT_PARTS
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
            committed = (_combined(base, _parse_group_document(encoded)) if group_update
                         else _combined(_parse_document(encoded), group))[0]
            if not publish_audit(audit_entry_fields(change)):
                raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_AUDIT_PENDING", effect="committed",
                                                 details={"current_revision": committed.revision})
            return committed, True, False
    except BlockingIOError as exc:
        raise NetworkDefaultsUpdateError("NEW_OWNER_NETWORK_DEFAULTS_BUSY") from exc


# LLM: 参数中心与 user_config 展示共用：只认配置的宿主根，无可信根或读取失败如实报 unknown，不回落 YAML 或 Python 默认。
# 函数用途: 返回某个模板配置键的当前生效值与来源（admin_document / packaged_default / unknown）。
def template_config_value(config: object | None, key: str) -> tuple[object, str]:
    from .home_root import configured_home_root

    source = next((name for name, item in TEMPLATE_CONFIG_KEYS.items() if item == key), None)
    if source is None or config is None:
        return "unknown", "unknown"
    try:
        root = configured_home_root(config)
        if not root or not Path(root).expanduser().is_absolute():
            return "unknown", "unknown"
        base, group = _read_base(Path(root).expanduser()), _read_group_document(Path(root).expanduser())
    except (OSError, ValueError, TypeError):
        return "unknown", "unknown"
    # 来源按模板各自判定：只单独设置过群组模板时，external/local 仍报随包默认。
    explicit_group = source == GROUP_TEMPLATE_SOURCE and group is not None
    return _combined(base, group)[0].template(source), "admin_document" if explicit_group else base.source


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
