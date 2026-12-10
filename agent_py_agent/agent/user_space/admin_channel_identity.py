# LLM: 管理员私聊绑定仍由密码验证后的原调用发起；拒门先于W的目录锁和写，原快照/绑定schema保持。
# 模块用途: 读取、绑定和解除管理员的通道身份，查询不授写权或触发Agent初始化。
# LLM: 本模块是“哪些 IM 私聊身份已证明是管理员”的唯一权威（config/admin-channel-identities.json，0600，目录 0700）。
#   绑定只认 (channel, user_id) 的结构化精确匹配，不存昵称、正文或密码；只有 /admin 验证成功后的 Gateway 与本机 CLI 能写。
#   查询方遇到损坏文件 fail-closed（视为未绑定），写方遇到损坏文件拒绝覆盖。改动时同步检查 request_worker 的 owner 解析、
#   admin_control_service、cli/admin_identity_commands.py 与 test_admin_identity_store.py。
# 模块用途: 保存、列出、查询和解除管理员的 IM 私聊身份绑定，供 Gateway owner 解析与本机 CLI 共用。

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    read_bytes_beneath,
    regular_file_exists_beneath,
    write_bytes_atomic_beneath,
)
from . import owner_resolver
from .admin_password import (
    CONFIG_DIR_NAME,
    AdminPasswordError,
    read_private_config_json,
    write_private_config_json,
)

ADMIN_CHANNEL_IDENTITIES_SCHEMA = "admin_channel_identities.v1"
_IDENTITIES_FILE = "admin-channel-identities.json"


# LLM: 文案固定，不含路径以外的秘密；调用方据此拒绝写入，不能把损坏当作“没有绑定”再覆盖。
# 类用途: 表示绑定文件不可读、已损坏或绑定参数无效。
class AdminIdentityStoreError(RuntimeError):
    pass


# LLM: channel 已规范为小写，user_id 保持渠道原样（渠道 ID 区分大小写）；key 形如 feishu:ou_x，也是 CLI 参数格式。
# 类用途: 表示一条已绑定为管理员的 IM 私聊身份及绑定时间。
@dataclass(frozen=True)
class AdminChannelIdentity:
    channel: str
    user_id: str
    bound_at: float = 0.0

    # LLM: key 只由两个结构化字段拼成，用于展示、CLI 定位和失败节流，不参与授权判断以外的推断。
    # 函数用途: 返回 `渠道:用户ID` 形式的身份键。
    @property
    def key(self) -> str:
        return f"{self.channel}:{self.user_id}"


# LLM: 只投影同一次原安全读出的完整绑定事实，版本不授管理员权；仅可信C首次prepare消费，不能由wire反序列化自证来源。
# 类用途: 把已校验的管理员绑定列表和该次内容版本一起交给宿主，防止两次读取混配。
@dataclass(frozen=True)
class AdminChannelIdentitySnapshot:
    identities: tuple[AdminChannelIdentity, ...]
    version: str


# LLM: 路径只由可信 home 根推导。
# 函数用途: 返回管理员 IM 身份绑定文件位置。
def admin_channel_identities_path(home_root: str | Path) -> Path:
    return Path(home_root) / CONFIG_DIR_NAME / _IDENTITIES_FILE


# LLM: 两个字段都必须非空且不含空白；channel 统一小写，与 owner 解析的 casefold 口径一致。
# 函数用途: 规范并校验一对渠道身份，非法时抛 AdminIdentityStoreError。
def normalize_admin_channel_identity(channel: object, user_id: object) -> tuple[str, str]:
    normalized_channel = str(channel or "").strip().casefold()
    normalized_user = str(user_id or "").strip()
    if not normalized_channel or not normalized_user or any(
        character.isspace() for character in normalized_channel + normalized_user
    ):
        raise AdminIdentityStoreError("渠道身份必须是非空、无空白的渠道名和用户 ID。")
    return normalized_channel, normalized_user


# LLM: 只按第一个冒号切分，冒号前是渠道名；不做模糊匹配。
# 函数用途: 把 CLI 参数 `feishu:ou_x` 解析成渠道身份。
def parse_admin_channel_identity_key(value: object) -> tuple[str, str]:
    channel, separator, user_id = str(value or "").strip().partition(":")
    if not separator:
        raise AdminIdentityStoreError("身份格式应为 渠道:用户ID，例如 feishu:ou_xxx。")
    return normalize_admin_channel_identity(channel, user_id)


# 函数用途: 列出全部已绑定的管理员 IM 身份。
def list_admin_channel_identities(home_root: str | Path) -> list[AdminChannelIdentity]:
    return _validated_identities(_read_identity_payload(home_root))


# LLM: 只沿现有read_private_config_json的no-follow读取；错误仍用原固定说明，不回显绑定内容或路径。
# 函数用途: 为列表和C快照共用一次私有配置读取，不创建文件或锁。
def _read_identity_payload(home_root):
    try:
        return read_private_config_json(home_root, _IDENTITIES_FILE)
    except AdminPasswordError as exc:
        raise AdminIdentityStoreError("管理员身份绑定记录无法读取，未做任何更改。") from exc


# LLM: 保留当前main全部schema、精确身份及有限时间校验；同一解析结果服务原find和C快照，不能多一套管理员判据。
# 函数用途: 将原绑定对象校验成身份列表，缺失保持空列表，损坏不降为有效绑定。
def _validated_identities(payload) -> list[AdminChannelIdentity]:
    if payload is None:
        return []
    rows = payload.get("identities")
    if payload.get("schema") != ADMIN_CHANNEL_IDENTITIES_SCHEMA or not isinstance(rows, list):
        raise AdminIdentityStoreError("管理员身份绑定记录已损坏，未做任何更改。")
    identities: list[AdminChannelIdentity] = []
    for row in rows:
        if not isinstance(row, dict):
            raise AdminIdentityStoreError("管理员身份绑定记录已损坏，未做任何更改。")
        channel, user_id = normalize_admin_channel_identity(row.get("channel"), row.get("user_id"))
        try:
            bound_at = float(row.get("bound_at") or 0.0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AdminIdentityStoreError("管理员身份绑定记录已损坏，未做任何更改。") from exc
        if not math.isfinite(bound_at):
            raise AdminIdentityStoreError("管理员身份绑定记录已损坏，未做任何更改。")
        identities.append(AdminChannelIdentity(channel, user_id, bound_at))
    return identities


# LLM: 仅真实C首次prepare调用；身份与版本来自同一次no-follow读，规范JSON版本不受空白影响，未知内容拒绝而不补来源。
# 函数用途: 读取一份不可变绑定快照，不写状态、不二次读取、不把版本摘要当管理员许可。
def read_admin_channel_identity_snapshot(home_root: str | Path) -> AdminChannelIdentitySnapshot:
    payload = _read_identity_payload(home_root)
    identities = tuple(_validated_identities(payload))
    if payload is None:
        return AdminChannelIdentitySnapshot(identities, "none")
    try:
        content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise AdminIdentityStoreError("管理员身份绑定记录已损坏，未做任何更改。") from error
    return AdminChannelIdentitySnapshot(identities, hashlib.sha256(content.encode("utf-8")).hexdigest())


# LLM: 查询是授权入口，任何读取或格式错误都 fail-closed 返回 None；只做 (channel, user_id) 精确匹配。
# 函数用途: 查找某个 IM 身份是否已绑定为管理员。
def find_admin_channel_identity(
    home_root: str | Path,
    channel: object,
    user_id: object,
) -> AdminChannelIdentity | None:
    try:
        wanted = normalize_admin_channel_identity(channel, user_id)
        identities = list_admin_channel_identities(home_root)
    except AdminIdentityStoreError:
        return None
    return next((item for item in identities if (item.channel, item.user_id) == wanted), None)


# LLM: 开关读显式配置，基础 owner 必须正是 local/main；Gateway、C 与工具共用同一启用判据，不各自另写。
# 函数用途: 判断当前配置是否允许已绑定的 IM 私聊按本机管理员身份生效。
def admin_channel_identity_enabled_for_config(config: object) -> bool:
    if not bool(getattr(config, "admin_channel_identity_enabled", False)):
        return False
    return owner_resolver.owner_identity_from_config(config) == owner_resolver.OwnerIdentity.local_main()


# LLM: Gateway owner 解析与工具文案共用同一有效管理员绑定判据；开关关闭或非 local/main 时不读绑定文件直接返回 None。
# 函数用途: 按当前配置判断指定渠道身份是否为有效管理员绑定，支持快照读取或按需向上抛出读取异常。
def find_active_admin_channel_identity(
    config: object,
    home_root: str | Path | None,
    channel: object,
    user_id: object,
    *,
    binding_snapshot: AdminChannelIdentitySnapshot | None = None,
    raise_on_error: bool = False,
) -> AdminChannelIdentity | None:
    if not admin_channel_identity_enabled_for_config(config) or not home_root:
        return None
    if binding_snapshot is not None:
        if type(binding_snapshot) is not AdminChannelIdentitySnapshot:
            raise ValueError("admin_binding_snapshot_required")
        try:
            wanted = normalize_admin_channel_identity(channel, user_id)
        except AdminIdentityStoreError:
            if raise_on_error:
                raise
            return None
        return next((item for item in binding_snapshot.identities if (item.channel, item.user_id) == wanted), None)
    if raise_on_error:
        wanted = normalize_admin_channel_identity(channel, user_id)
        identities = list_admin_channel_identities(home_root)
        return next((item for item in identities if (item.channel, item.user_id) == wanted), None)
    return find_admin_channel_identity(home_root, channel, user_id)


def _corrupt_identities_archive_name(home_root: str | Path, moment: float) -> str:
    try:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(moment))
    except (OSError, OverflowError, ValueError):
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(0))
    stem = Path(_IDENTITIES_FILE).stem
    suffix = Path(_IDENTITIES_FILE).suffix
    candidate = f"{stem}.corrupt-{stamp}{suffix}"
    counter = 1
    while regular_file_exists_beneath(home_root, (CONFIG_DIR_NAME, candidate)):
        candidate = f"{stem}.corrupt-{stamp}-{counter}{suffix}"
        counter += 1
    return candidate


def _archive_corrupt_identities_file(home_root: str | Path, moment: float) -> str | None:
    try:
        raw = read_bytes_beneath(home_root, (CONFIG_DIR_NAME, _IDENTITIES_FILE))
    except OSError as exc:
        raise AdminIdentityStoreError("管理员身份绑定记录无法读取，未做任何更改。") from exc
    if raw is None:
        return None
    archived_name = _corrupt_identities_archive_name(home_root, moment)
    try:
        write_bytes_atomic_beneath(home_root, (CONFIG_DIR_NAME, archived_name), raw)
        os.chmod(Path(home_root) / CONFIG_DIR_NAME, 0o700)
    except OSError as exc:
        raise AdminIdentityStoreError("管理员身份绑定记录无法写入，未做任何更改。") from exc
    return archived_name


# LLM: 有副作用：在文件锁内读改写绑定文件（0600）；同一身份重复绑定只刷新 bound_at，不产生重复行。
#   默认损坏文件抛 AdminIdentityStoreError 不覆盖；仅经 IM 私聊管理员密码核验通过的登录显式传 replace_corrupt=True，
#   在同一路径锁内把损坏原件按时间戳移存到同级私有 config 目录后再写入新绑定，绝不删除原件。
# 函数用途: 把一个 IM 私聊身份登记为管理员。
def bind_admin_channel_identity(
    home_root: str | Path,
    channel: object,
    user_id: object,
    *,
    now: float | None = None,
    replace_corrupt: bool = False,
) -> AdminChannelIdentity:

    identity = AdminChannelIdentity(*normalize_admin_channel_identity(channel, user_id), time.time() if now is None else float(now))
    path = admin_channel_identities_path(home_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_json_path(path):
        try:
            existing = list_admin_channel_identities(home_root)
        except AdminIdentityStoreError:
            if not replace_corrupt:
                raise
            _archive_corrupt_identities_file(home_root, identity.bound_at)
            existing = []
        else:
            if replace_corrupt and identity.channel == "feishu" and any(
                item.channel == "feishu" and not (item.user_id.startswith("ou_") and len(item.user_id) > 3)
                for item in existing
            ):
                _archive_corrupt_identities_file(home_root, identity.bound_at)
                existing = [
                    item for item in existing
                    if item.channel != "feishu" or (item.user_id.startswith("ou_") and len(item.user_id) > 3)
                ]
        others = [item for item in existing if item.key != identity.key]
        _write_identities(home_root, [*others, identity])
    return identity


# LLM: 有副作用：在文件锁内删除一条精确匹配的绑定；返回是否确实删除。损坏文件抛错不覆盖。
# 函数用途: 解除一个 IM 身份的管理员绑定（/admin logout 或本机 CLI）。
# LLM: 解除管理员绑定只由原C/默认入口执行；拒门先于锁和写，既有身份解析与删除回执不变。
# 函数用途: 阻止W从解绑入口改全局身份表，普通模式仍返回原是否删除事实。
def remove_admin_channel_identity(home_root: str | Path, channel: object, user_id: object) -> bool:

    key = AdminChannelIdentity(*normalize_admin_channel_identity(channel, user_id)).key
    path = admin_channel_identities_path(home_root)
    if not path.exists():
        return False
    with locked_json_path(path):
        identities = list_admin_channel_identities(home_root)
        remaining = [item for item in identities if item.key != key]
        if len(remaining) == len(identities):
            return False
        _write_identities(home_root, remaining)
    return True


# LLM: 有副作用：调用方已持文件锁；整表原子替换，行按 key 排序便于人工查看。
# 函数用途: 保存绑定列表。
# LLM: 原整表私有原子写的最后入口同守进程拒门；不可从调用私有leaf绕过公开绑定入口。
# 函数用途: 保护管理员身份表落盘，不更改排序、schema或原错误转换。
def _write_identities(home_root: str | Path, identities: list[AdminChannelIdentity]) -> None:

    rows = [
        {"channel": item.channel, "user_id": item.user_id, "bound_at": item.bound_at}
        for item in sorted(identities, key=lambda item: item.key)
    ]
    try:
        write_private_config_json(
            home_root,
            _IDENTITIES_FILE,
            {"schema": ADMIN_CHANNEL_IDENTITIES_SCHEMA, "identities": rows},
        )
    except OSError as exc:
        raise AdminIdentityStoreError("管理员身份绑定记录无法写入，未做任何更改。") from exc


__all__ = [
    "AdminChannelIdentity",
    "AdminChannelIdentitySnapshot",
    "AdminIdentityStoreError",
    "admin_channel_identities_path",
    "admin_channel_identity_enabled_for_config",
    "bind_admin_channel_identity",
    "find_active_admin_channel_identity",
    "find_admin_channel_identity",
    "list_admin_channel_identities",
    "normalize_admin_channel_identity",
    "parse_admin_channel_identity_key",
    "remove_admin_channel_identity",
    "read_admin_channel_identity_snapshot",
]
