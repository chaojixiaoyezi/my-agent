"""原生协议重启提示：只认本宿主已验证的结构化阳性；不发凭据、不授予工具权限。"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import time

from ..common.nofollow_fs import (
    create_private_file_beneath,
    open_directory_beneath,
    open_readonly_file_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)
from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS
from ..tooling.runtime_contracts import ProviderToolCapability

# 只限制冷启动接纳旧观测的年龄；命中不续期，进程内仍走原 memo/主动撤销。
_restart_ttl_seconds = 86400
_miss = (OSError, ValueError, OverflowError, TypeError, RecursionError)


@dataclass(frozen=True, slots=True, repr=False)
class SharedProbeScope:
    """明确发布的相同档案沿用进程内单飞；不接触任何成员的签名服务或缓存目录。"""
    root: Path
    profile_id: str
    generations: tuple[str, str]


@dataclass(frozen=True, slots=True, repr=False)
class ProbeProfile:
    root: Path
    owner: tuple[str, ...]
    profile_id: str
    generations: tuple[str, str]

    @property
    def slot(self) -> str:
        # 每个 owner 最多 256 个槽；碰撞只会冷探测，完整身份由 MAC 复核。
        return hashlib.sha256(self.profile_id.encode()).hexdigest()[:2]

    @property
    def proof(self) -> tuple[str, ...]:
        return (*self.owner, "cache", "probe-v1", self.slot + ".proof")

    @property
    def epoch(self) -> tuple[str, ...]:
        return (*self.owner, *PRIVATE_INTERACTIONS_OWNER_PARTS, "probe-v1", self.slot + ".epoch")

    def read_private(self, parts: tuple[str, ...], limit: int, *, check_only: bool = False) -> bytes:
        fd = open_readonly_file_beneath(self.root, parts)
        try:
            meta = os.fstat(fd)
            if (meta.st_uid != os.getuid() or meta.st_mode & 0o077 or meta.st_nlink != 1
                    or meta.st_size > limit):
                raise ValueError("private probe file unavailable")
            return b"" if check_only else os.read(fd, limit + 1)
        finally:
            os.close(fd)

    def revoke(self) -> None:
        # 先换代再摘内存。迟到的发布即使覆盖文件，也只持有过时代次，重启后验签失败。
        try:
            self.read_private(self.epoch, 16)
            write_bytes_atomic_beneath(self.root, self.epoch, secrets.token_bytes(16))
        except _miss:
            try:
                unlink_file_beneath(self.root, self.proof)
            except _miss:
                pass


@dataclass(frozen=True, slots=True, repr=False)
class ProbeTicket:
    profile: ProbeProfile
    epoch: bytes
    sign: Callable[[ProbeProfile, bytes, bool], bytes]

    def tag(self, backend, key, body: bytes, *, create: bool) -> bytes:
        # 进程内传输对象编号不可跨重启，只有原生适配器的未替换传输能走到这里。
        # 以完整当前材料认证，不使用进程内短指纹作持久身份；文件中没有可移植的凭据摘要。
        profile = self.profile
        identity = (
            str(profile.root), profile.owner, profile.profile_id, profile.generations,
            *key[:4], key[-2], backend.name, backend.native_schema_dialect,
            getattr(backend, "anthropic_version", ""), backend.session_header,
            sorted((k.lower(), v) for k, v in backend.custom_headers.items()), backend.api_key,
        )
        data = json.dumps(identity, ensure_ascii=True, separators=(",", ":")).encode()
        return self.sign(profile, self.epoch + body + b"\0" + data, create)

    def restore(self, backend, key) -> ProviderToolCapability | None:
        try:
            payload = self.profile.read_private(self.profile.proof, 128)
            body, mac = payload[:-32], payload[-32:]
            if body[:1] not in (b"N", b"F") or not hmac.compare_digest(self.tag(backend, key, body, create=False), mac):
                return None
            observed = body[1:].decode("ascii")
            age = time() - datetime.fromisoformat(observed).timestamp()
            if not 0 <= age < _restart_ttl_seconds:
                return None
            full = body[:1] == b"F"
            return ProviderToolCapability(
                backend.name, key[1], key[2], key[3], True, "live_probe_returned_structured_tool_call", observed,
                schema_dialect=backend.native_schema_dialect if full else "",
                shallow_schema="supported" if full else "unknown", off_list_calls="supported" if full else "unknown",
                schema_evidence="live_schema_nonce_probe" if full else "",
            )
        except _miss:
            return None

    def save(self, backend, key, result: ProviderToolCapability) -> None:
        if (not result.native_supported or result.evidence != "live_probe_returned_structured_tool_call"
                or result.strict_schema or not result.observed_at
                or (result.provider, result.endpoint, result.model, result.stream) != (backend.name, *key[1:4])):
            return
        full = (result.schema_evidence == "live_schema_nonce_probe" and not result.schema_retry_not_before
                and result.schema_dialect == backend.native_schema_dialect
                and result.shallow_schema == result.off_list_calls == "supported")
        try:
            body = (b"F" if full else b"N") + result.observed_at.encode("ascii")
            payload = body + self.tag(backend, key, body, create=True)
            if self.profile.read_private(self.profile.epoch, 16) == self.epoch:
                write_bytes_atomic_beneath(self.profile.root, self.profile.proof, payload, durable=False)
        except _miss:
            pass


def begin_probe(backend, key, scope, sign: Callable[[ProbeProfile, bytes, bool], bytes]) -> ProbeTicket | None:
    """只在冷单飞领头者调用；无受信归属或原生传输已被替换时，不读取或发布跨重启证据。"""
    profile = getattr(backend, "_probe_profile", None)
    if (not isinstance(profile, ProbeProfile) or scope is None
            or scope.owner_home != profile.root.joinpath(*profile.owner)
            or key[4] != getattr(backend, "_builtin_probe_transport", None)
            or getattr(backend, "auth_ref", None) or not backend.api_key.strip()
            or any(name in vars(backend) for name in (
                "generate", "probe_tool_capability", "_probe_tool_capability_uncached", "_probe_native_schema_uncached",
                "_generate_capability_probe", "_observe_schema_probe"))):
        return None
    try:
        # 只沿既有的受保护 owner 存储操作，拒绝目录链接、非本用户和公开可写的存储。
        # 只看写位：老的本机 owner（TUI 的 local/main）这个目录是 0755，按 0o077 判会让 TUI 每次重启都重新探测；
        # 别人能读到的只是撤销代次（不是密钥），证明文件本身仍是 0600 且带签名。
        fd = open_directory_beneath(profile.root, (*profile.owner, *PRIVATE_INTERACTIONS_OWNER_PARTS), require_dir_fd=True)
        try:
            meta = os.fstat(fd)
            if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
                return None
        finally:
            os.close(fd)
        try:
            epoch = profile.read_private(profile.epoch, 16)
        except FileNotFoundError:
            # 仅为每个槽的撤销代次，不是密钥。并发初始化失败可直接冷探测。
            epoch = secrets.token_bytes(16)
            with os.fdopen(create_private_file_beneath(profile.root, profile.epoch), "wb") as stream:
                stream.write(epoch)
        return ProbeTicket(profile, epoch, sign) if len(epoch) == 16 else None
    except _miss:
        return None
