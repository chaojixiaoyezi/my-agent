# LLM: 新 owner 网络默认模板的唯一权威是宿主根下 config/new_owner_network_defaults.json（H3 宿主配置目录，模型工具只读）；
#   文档不存在时取 AgentConfig 随包默认（与 agent_config.yaml 同值），逐字节等于改动前写死的种子。只在 permissions.json
#   真正缺失、首次初始化时现读，不缓存：管理员切换后下一个新 owner 立即生效，既有 owner 的权限文件从不改写。
#   审计组账号固定最小权限，不读普通用户模板；永久基线（metadata、回环、未指定地址、localhost）不能出现在模板 allow 里。
#   external_group（新群组 owner）模板存同目录独立文档 config/new_owner_network_defaults.external_group.json，未单独设置前
#   沿用 external 模板；主文档形状不变，旧版本回滚后照常读取、照常种子个人外部与本地 owner。
# 模块用途: 读取并校验新 owner 的宿主网络默认模板，投影生效值及来源。
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
from dataclasses import dataclass
from pathlib import Path

from ..common import nofollow_fs
from ..common.configured_home import configured_home_root
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    read_bytes_beneath,
)
from ..common.strict_json import decode_strict_json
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
NETWORK_DEFAULTS_DOCUMENT_PARTS = ("config", "new_owner_network_defaults.json")
TEMPLATE_SOURCES = ("external", "external_group", "local")
# 模板来源与 AgentConfig / agent_config.yaml 键名一一对应。
TEMPLATE_CONFIG_KEYS = {
    "external": "new_owner_network_template_external",
    "external_group": "new_owner_network_template_external_group",
    "local": "new_owner_network_template_local",
}
# LLM: 主文档只存 external/local 两份模板（bcbda47d8 等旧版本读取端要求 templates 恰为这两个键，旧出站审计账本也只收
#   这两个来源的 changed/before/after）；external_group 存在同目录的独立文档里，旧版本回滚后看不到也不受影响。
#   全局修订号 = 主文档 revision + 群组文档 revision：每次提交恰好让其中一份加一（旧版本回滚期间的提交也一样），单调递增。
BASE_TEMPLATE_SOURCES = ("external", "local")
GROUP_TEMPLATE_SOURCE = "external_group"
NETWORK_GROUP_DEFAULTS_SCHEMA = "new-owner-network-defaults.external-group.v1"
# 对外展示的群组模板文档位置模板，不暴露宿主真实路径。
NETWORK_GROUP_DEFAULTS_DOCUMENT = "<my_agent_home>/config/new_owner_network_defaults.external_group.json"
NETWORK_GROUP_DEFAULTS_DOCUMENT_PARTS = ("config", "new_owner_network_defaults.external_group.json")
_TEMPLATE_FIELDS = frozenset({"enabled", "egress"})
_DOCUMENT_FIELDS = frozenset({"schema_version", "revision", "templates", "last_change"})
_GROUP_DOCUMENT_FIELDS = frozenset({"schema_version", "revision", "template", "last_change"})
_EGRESS_FIELDS = ("mode", "allow", "deny", "denied_ports")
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


def default_external_network_template() -> dict[str, object]:
    return {"enabled": True}


def default_local_network_template() -> dict[str, object]:
    return {"enabled": False, "egress": {"mode": "public_only", "allow": []}}


# AgentConfig 使用这里同一组工厂；每个来源的初始模板都是独立副本。
def packaged_network_templates() -> dict[str, dict]:
    return {"external": default_external_network_template(),
            "external_group": default_external_network_template(),
            "local": default_local_network_template()}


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
    return {"mode": mode, "enabled": block["enabled"], "egress_mode": egress_mode, "sha256": network_defaults_digest(block)}


# 函数用途: 计算 JSON 值的规范 SHA-256 摘要。
def network_defaults_digest(value: object) -> str:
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
            f"随包默认模板字段 {exc.field} 不合法，新 owner 未初始化；请修正随包网络模板默认值后重启。") from None
    if checked != templates:
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID", "随包默认模板不是规范形式，新 owner 未初始化；请修正随包网络模板默认值后重启。")
    return checked


# LLM: 与 owner 权限文件同口径的 no-follow 有界读（上限 1 MiB，与 permissions.json 读取上限一致）；不存在返回 None，
#   其余失败一律按不可读报告，不猜默认。平台缺 dir_fd 时按同模块 portable 链读取（部署策略同做法）。
# 函数用途: 读取模板文档（默认主文档，或指定的群组文档）原始字节。
def _read_document(root: Path, parts: tuple[str, str] = NETWORK_DEFAULTS_DOCUMENT_PARTS,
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
def parse_base_network_defaults(raw: bytes) -> NetworkDefaultsSnapshot:
    try:
        document = decode_strict_json(raw)
        if type(document) is not dict or document.keys() != _DOCUMENT_FIELDS:
            raise ValueError("fields")
        revision, templates = document["revision"], document["templates"]
        if (document["schema_version"] != NETWORK_DEFAULTS_SCHEMA or type(revision) is not int or revision < 1
                or type(templates) is not dict or templates.keys() != set(BASE_TEMPLATE_SOURCES)):
            raise ValueError("schema")
        for source in BASE_TEMPLATE_SOURCES:
            if normalize_network_template(templates[source], source) != templates[source]:
                raise ValueError("template")
        _check_last_change(document["last_change"], revision)
    except (ValueError, RecursionError):
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID",
            f"{NETWORK_DEFAULTS_DOCUMENT} 内容不合法，新 owner 未初始化；请从备份恢复该文件，"
            "或删除它回到随包默认后重新提交模板。") from None
    return NetworkDefaultsSnapshot(revision, "admin_document", templates, document["last_change"])


# LLM: 群组文档与主文档同口径严格解码、逐字段核对；last_change 的修订号是提交时的全局修订号（不小于本文档修订号），
#   changed 恒为 ["external_group"]，before/after 覆盖三个来源。
# 函数用途: 把群组模板文档字节解析为 (文档修订号, 模板, 最近一次修改)，内容不合法时失败关闭。
def parse_group_network_defaults(raw: bytes) -> tuple[int, dict, dict]:
    try:
        document = decode_strict_json(raw)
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
    except (ValueError, RecursionError):
        raise NetworkDefaultsUnavailable(
            "NEW_OWNER_NETWORK_DEFAULTS_INVALID",
            f"{NETWORK_GROUP_DEFAULTS_DOCUMENT} 内容不合法，新群组 owner 未初始化；请从备份恢复该文件，"
            "或删除它回到沿用 external 模板后重新提交 external_group。") from None
    return revision, template, last


# 函数用途: 读取并解析群组模板文档，不存在返回 None。
def read_group_network_defaults(root: Path) -> tuple[int, dict, dict] | None:
    raw = _read_document(root, NETWORK_GROUP_DEFAULTS_DOCUMENT_PARTS, NETWORK_GROUP_DEFAULTS_DOCUMENT)
    return None if raw is None else parse_group_network_defaults(raw)


# 函数用途: 读取主文档（缺失即随包默认）得到 external/local 的权威快照，不读群组文档。
def read_base_network_defaults(root: Path) -> NetworkDefaultsSnapshot:
    raw = _read_document(root)
    if raw is None:
        return NetworkDefaultsSnapshot(0, "packaged_default", _validated_packaged_templates(), None)
    return parse_base_network_defaults(raw)


# LLM: 群组模板单独设置过取群组文档；否则有主文档时沿用其 external 模板（两键旧文档的回退规则），没有主文档取随包默认。
#   最近一次修改按全局修订号判定：群组文档 last_change 的修订号等于当前全局修订号时它最新，否则是主文档那条（主文档
#   last_change 记本文档修订号，提交前全局修订号 = 其 previous_revision + 当时未变的群组文档修订号）。
# 函数用途: 由主文档快照与群组文档合成三来源快照，并给出最近一次修改的提交前全局修订号（供回放判定）。
def combine_network_defaults(base: NetworkDefaultsSnapshot,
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
    return combine_network_defaults(read_base_network_defaults(root), read_group_network_defaults(root))[0]


# LLM: 个人外部 owner（及无账号登记的本地 owner）只读主文档，与改动前同一次读取；群组文档损坏不影响它们。
# 函数用途: 返回外部来源个人（飞书等 providers/<p>/users/<id>）新 owner 首次 permissions.json 的 network 块。
def external_owner_network_block(root: str | Path) -> dict:
    return copy.deepcopy(read_base_network_defaults(Path(root)).templates["external"])


# 普通本地 owner 只读取主文档，独立的群组模板不参与首次种子。
def local_owner_network_block(root: str | Path) -> dict:
    return copy.deepcopy(read_base_network_defaults(Path(root)).templates["local"])


# LLM: 单独设置过群组模板时只读群组文档；否则按回退规则读主文档。只影响之后首次初始化的群组，既有 owner 从不改写。
# 函数用途: 返回外部来源群组（providers/<p>/groups/<id>）新 owner 首次 permissions.json 的 network 块。
def external_group_owner_network_block(root: str | Path) -> dict:
    root = Path(root)
    group = read_group_network_defaults(root)
    if group is not None:
        return copy.deepcopy(group[1])
    base = read_base_network_defaults(root)
    return copy.deepcopy(base.templates.get(GROUP_TEMPLATE_SOURCE, base.templates["external"]))


# LLM: 参数中心与 user_config 展示共用：只认配置的宿主根，无可信根或读取失败如实报 unknown，不回落 YAML 或 Python 默认。
# 函数用途: 返回某个模板配置键的当前生效值与来源（admin_document / packaged_default / unknown）。
def template_config_value(config: object | None, key: str) -> tuple[object, str]:
    source = next((name for name, item in TEMPLATE_CONFIG_KEYS.items() if item == key), None)
    if source is None or config is None:
        return "unknown", "unknown"
    try:
        root = configured_home_root(config)
        if not root or not Path(root).expanduser().is_absolute():
            return "unknown", "unknown"
        base, group = read_base_network_defaults(Path(root).expanduser()), read_group_network_defaults(Path(root).expanduser())
    except (OSError, ValueError, TypeError):
        return "unknown", "unknown"
    # 来源按模板各自判定：只单独设置过群组模板时，external/local 仍报随包默认。
    explicit_group = source == GROUP_TEMPLATE_SOURCE and group is not None
    return combine_network_defaults(base, group)[0].template(source), "admin_document" if explicit_group else base.source


__all__ = [
    "GROUP_TEMPLATE_SOURCE",
    "NETWORK_DEFAULTS_DOCUMENT",
    "NETWORK_DEFAULTS_SCHEMA",
    "NETWORK_GROUP_DEFAULTS_DOCUMENT",
    "NETWORK_GROUP_DEFAULTS_SCHEMA",
    "TEMPLATE_CONFIG_KEYS",
    "TEMPLATE_SOURCES",
    "NetworkDefaultsSnapshot",
    "NetworkDefaultsUnavailable",
    "NetworkDefaultsUpdateError",
    "external_group_owner_network_block",
    "external_owner_network_block",
    "local_owner_network_block",
    "normalize_network_template",
    "packaged_network_templates",
    "read_network_defaults",
    "template_config_value",
    "template_summary",
]
