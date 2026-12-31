# LLM: 读取器只处理已授权来源；Host暂存归档另施10MiB预算，tar先全量预检再转ZIP，不安装或执行。
# 模块用途: 有界规范化归档、拒绝危险成员并复用原ZIP完整性检查，保留同次字节快照。

from __future__ import annotations

import gzip
import hashlib
import io
import os
import stat
import struct
import tarfile
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .capability_package_manifest import MAX_CAPABILITY_FILES
from .common.nofollow_fs import NoFollowPathError, open_user_regular, resolve_owner_path
from .common.strict_json import load_strict_json
from .plugin_manifest import PluginManifest, PluginPackageError


# LLM: 预算只属于本地包读取，不扩展执行权限；调用方若开放配置须同步 YAML、dataclass 与安装入口。
# 类用途: 限制归档、展开内容、单成员与描述文件；新内容库允许更多私有文件，旧协议仍有独立成员上限。
@dataclass(frozen=True)
class PackageReadLimits:
    archive_bytes: int = 64 * 1024 * 1024
    expanded_bytes: int = 128 * 1024 * 1024
    member_bytes: int = 64 * 1024 * 1024
    manifest_bytes: int = 512 * 1024
    directory_bytes: int = 1024 * 1024
    members: int = MAX_CAPABILITY_FILES + 1
    legacy_members: int = 128

    # LLM: 这里不是能力路由限制，零值不能代表无限读取；预算必须是显式正整数。
    # 函数用途: 拒绝无效预算，避免布尔值或负值绕开读取上限。
    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value <= 0
            for value in (
                self.archive_bytes,
                self.expanded_bytes,
                self.member_bytes,
                self.manifest_bytes,
                self.directory_bytes,
                self.members,
                self.legacy_members,
            )
        ):
            raise ValueError("插件包读取预算必须是正整数")


_DEFAULT_LIMITS = PackageReadLimits()
HOST_PACKAGE_LIMITS = PackageReadLimits(archive_bytes=10 * 1024 * 1024,
    expanded_bytes=10 * 1024 * 1024, member_bytes=10 * 1024 * 1024, members=256)


# LLM: 仅规范化已有plugin.json协议；gzip解压和tar头部均有预算，禁止extract/链接/特殊成员，ZIP保留原字节。
# 函数用途: 在内存预检ZIP或tar.gz，再将安全tar按固定元数据转为确定性ZIP供唯一安装器读取。
def normalize_plugin_archive_bytes(raw_bytes: bytes) -> bytes:
    if not isinstance(raw_bytes, bytes):
        raise PluginPackageError('invalid_archive', '插件归档必须是字节。')
    _check_limit(len(raw_bytes), HOST_PACKAGE_LIMITS.archive_bytes)
    if not raw_bytes.startswith(b'\x1f\x8b'):
        inspect_plugin_package(raw_bytes, limits=HOST_PACKAGE_LIMITS)
        return raw_bytes
    try:
        # 单独限制包括PAX头和padding在内的解压流，不能等TarFile构造后才检查炸弹。
        budget = HOST_PACKAGE_LIMITS.expanded_bytes + 1024 * 1024
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as compressed:
            raw_tar = compressed.read(budget + 1)
        _check_limit(len(raw_tar), budget)
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode='r:', ignore_zeros=True) as archive:
            members, names, total = [], set(), 0
            for item in archive:
                _check_limit(len(members) + 1, HOST_PACKAGE_LIMITS.members)
                name = item.name
                path = PurePosixPath(name)
                if (not name or name != path.as_posix() or path.is_absolute()
                        or any(part in {'.', '..', ''} for part in name.split('/'))
                        or any(char in name for char in ('\\', ':', '\x00'))
                        or archive_path_key(name) in names
                        or not (item.isfile() or item.isdir()) or item.sparse is not None):
                    raise PluginPackageError('invalid_archive', 'tar包含危险或重复成员。')
                total += item.size
                _check_limit(total, HOST_PACKAGE_LIMITS.expanded_bytes)
                if item.isdir() and item.size:
                    raise PluginPackageError('invalid_archive', 'tar目录不能携带正文。')
                members.append(item)
                names.add(archive_path_key(name))
            output = io.BytesIO()
            with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as canonical:
                for item in sorted(members, key=lambda row: row.name):
                    if item.isdir():
                        continue
                    with archive.extractfile(item) as stream:
                        content = stream.read(item.size + 1)
                    if len(content) != item.size:
                        raise PluginPackageError('invalid_archive', 'tar成员正文长度无效。')
                    info = zipfile.ZipInfo(item.name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.external_attr = (stat.S_IFREG | 0o600) << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    canonical.writestr(info, content)
        result = output.getvalue()
        inspect_plugin_package(result, limits=HOST_PACKAGE_LIMITS)
        return result
    except PluginPackageError:
        raise
    except (OSError, ValueError, EOFError, tarfile.TarError, zlib.error) as exc:
        raise PluginPackageError('invalid_archive', '插件tar.gz归档无效。') from exc


# LLM: bytes 和 manifest 一起固定校验时内容；sha256 是完整性标识，不证明作者可信或允许执行。
# 类用途: 将已经检查过的包交给后续安装服务，后续不能再次打开原来源代替这些字节。
@dataclass(frozen=True)
class PluginPackageSnapshot:
    manifest: PluginManifest
    archive_bytes: bytes

    # LLM: 摘要始终读取本快照的全部原始字节，不依据文件名、mtime 或 manifest 自报值。
    # 函数用途: 为候选包的内容地址和重复安装判断提供稳定标识。
    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.archive_bytes).hexdigest()


# LLM: 来源路径的权限必须由宿主入口先核对；本函数仅读取普通文件，错误不打印路径或包正文。
# 函数用途: 读取一个本地候选包并返回不可变快照，不创建文件或调用插件实现。
def read_plugin_package(
    source: Path,
    *,
    limits: PackageReadLimits = _DEFAULT_LIMITS,
) -> PluginPackageSnapshot:
    try:
        content = _read_source(resolve_owner_path(source.parent) / source.name, limits.archive_bytes)
    except NoFollowPathError as exc:
        raise PluginPackageError("invalid_source", "插件包来源必须是本人目录内的普通文件。") from exc
    except OSError as exc:
        raise PluginPackageError("source_unavailable", "无法读取插件包来源。") from exc
    return inspect_plugin_package(content, limits=limits)


# LLM: 用非阻塞打开再按描述符确认普通文件，避免 FIFO 卡死；读取次数和字节预算不受自报大小影响。
# 函数用途: 从已经授权的来源取得一份有界字节快照，底层 I/O 异常由公开入口脱敏。
def _read_source(source: Path, limit: int) -> bytes:
    with os.fdopen(open_user_regular(source), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise PluginPackageError("invalid_source", "插件包来源必须是普通文件。")
        _check_limit(metadata.st_size, limit)
        return stream.read(limit + 1)


# LLM: 安装保存必须使用本次已检查的字节；先执行宿主明确成员预算，读描述后旧 v1-v6 另施加原 128 成员上限。
# 函数用途: 核对静态描述、归档结构和逐文件摘要，并保留完整包快照。
def inspect_plugin_package(
    content: bytes,
    *,
    limits: PackageReadLimits = _DEFAULT_LIMITS,
) -> PluginPackageSnapshot:
    if not isinstance(content, bytes):
        raise PluginPackageError("invalid_archive", "插件包必须是不可变字节。")
    _check_limit(len(content), limits.archive_bytes)
    validate_zip_directory(content, limits)
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            manifest = _verified_manifest(archive, limits)
            return PluginPackageSnapshot(manifest, content)
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        EOFError,
        NotImplementedError,
        RuntimeError,
        OSError,
        UnicodeError,
        zlib.error,
    ) as exc:
        raise PluginPackageError("invalid_archive", "插件包归档损坏或使用了不支持的格式。") from exc


# LLM: 声明、归档成员和摘要必须三方精确匹配；Python 核对 wheel，v6 和内容包核对文件，旧协议成员上限保持。
# 函数用途: 从已预检的归档读取描述并验证全部 wheel 或随包文件字节，不展开到磁盘。
def _verified_manifest(archive: zipfile.ZipFile, limits: PackageReadLimits) -> PluginManifest:
    members = validate_zip_members(archive.infolist(), limits)
    if "plugin.json" not in members:
        raise PluginPackageError("invalid_archive", "插件包缺少描述文件。")
    manifest = _read_manifest(read_zip_member(archive, members["plugin.json"], limits.manifest_bytes))
    if not manifest.is_capability_pack:
        _check_limit(len(members), min(limits.members, limits.legacy_members))
    declared = manifest.files if manifest.is_capability_pack or manifest.entry is not None else manifest.wheels
    if set(members) != {"plugin.json", *(item.path for item in declared)}:
        raise PluginPackageError("invalid_archive", "插件包成员与描述不一致。")
    for item in declared:
        data = read_zip_member(archive, members[item.path], limits.member_bytes)
        if hashlib.sha256(data).hexdigest() != item.sha256:
            raise PluginPackageError("digest_mismatch", "插件包成员内容摘要不匹配。")
    return manifest


# LLM: 调用方先复核原安装/激活，再传已验证快照；这里只读明确声明的私有成员，不代表权限或维持旧代有效。
# 函数用途: 有界读取一个归档资源并核对摘要，不解压、不执行；调用方须在返回前再次核对激活。
def read_plugin_member(package: PluginPackageSnapshot, member_path: str, *, max_bytes: int) -> bytes:
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("资源读取预算无效")
    declared = next((item for item in package.manifest.files if item.path == member_path), None)
    if declared is None:
        raise PluginPackageError("member_missing", "包中没有声明这个资源。")
    with zipfile.ZipFile(io.BytesIO(package.archive_bytes)) as archive:
        content = read_zip_member(archive, archive.getinfo(member_path), max_bytes)
    if hashlib.sha256(content).hexdigest() != declared.sha256:
        raise PluginPackageError("digest_mismatch", "包资源内容摘要不匹配。")
    return content


# LLM: 外包与 wheel 共用有界目录预检；ZipFile 构造前限制实际计数，正文仍由标准库校验，不信 EOCD 自报值。
# 函数用途: 在分配 ZIP 目录对象前检查单卷、非 ZIP64 尾部和内存预算，不读取或执行成员代码。
def validate_zip_directory(content: bytes, limits: PackageReadLimits) -> None:
    _check_limit(len(content), limits.archive_bytes)
    end = content.rfind(b"PK\x05\x06", max(0, len(content) - 65557))
    if end < 0 or end + 22 > len(content):
        raise PluginPackageError("invalid_archive", "插件包 ZIP 目录无效。")
    _, disk, start_disk, disk_count, declared_count, size, offset, comment_size = (
        struct.unpack_from("<4s4H2LH", content, end)
    )
    if (
        disk
        or start_disk
        or disk_count != declared_count
        or end + 22 + comment_size != len(content)
        or (end >= 20 and content[end - 20 : end - 16] == b"PK\x06\x07")
        or declared_count == 65535
        or size == 0xFFFFFFFF
        or offset == 0xFFFFFFFF
        or offset + size != end
    ):
        raise PluginPackageError("invalid_archive", "插件包须为单卷、非 ZIP64 的标准归档。")
    _check_limit(size, limits.directory_bytes)
    _check_limit(declared_count, limits.members)
    cursor = offset
    count = 0
    while cursor < end:
        count += 1
        _check_limit(count, limits.members)
        if cursor + 46 > end or content[cursor : cursor + 4] != b"PK\x01\x02":
            raise PluginPackageError("invalid_archive", "插件包 ZIP 目录条目无效。")
        name_size, extra_size, member_comment_size, member_disk = struct.unpack_from(
            "<4H", content, cursor + 28
        )
        if member_disk or not name_size:
            raise PluginPackageError("invalid_archive", "插件包 ZIP 目录成员无效。")
        cursor += 46 + name_size + extra_size + member_comment_size
    if cursor != end or count != declared_count:
        raise PluginPackageError("invalid_archive", "插件包 ZIP 目录计数或边界不一致。")


# LLM: 外包默认拒绝目录；wheel 可显式允许规范空目录，但链接、别名和特殊文件始终拒绝；调用方仍须有界读取内容。
# 函数用途: 检查 ZIP 成员与展开预算，返回精确名称表，避免包和内部 wheel 各维护一套路径规则。
def validate_zip_members(
    items: list[zipfile.ZipInfo], limits: PackageReadLimits, *, allow_directories: bool = False,
) -> dict[str, zipfile.ZipInfo]:
    _check_limit(len(items), limits.members)
    result = {}
    folded = set()
    total = 0
    for item in items:
        name = item.filename
        path = PurePosixPath(name)
        mode = item.external_attr >> 16
        if (
            not name
            or name != item.orig_filename
            or name != path.as_posix() + ("/" if item.is_dir() else "")
            or path.is_absolute()
            or any(part in {".", ".."} for part in path.parts)
            or "\\" in name
            or ":" in name
            or "\x00" in name
            or archive_path_key(path.as_posix()) in folded
            or item.is_dir() and (not allow_directories or item.file_size != 0)
            or item.flag_bits & 1
            or item.external_attr & 0x10 and not item.is_dir()
            or stat.S_IFMT(mode) not in {0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG}
            or item.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
        ):
            raise PluginPackageError("invalid_archive", "插件包包含无效、重复或非普通文件成员。")
        _check_limit(item.file_size, limits.member_bytes)
        total += item.file_size
        _check_limit(total, limits.expanded_bytes)
        result[name] = item
        folded.add(archive_path_key(path.as_posix()))
    return result


# LLM: 仅用于碰撞比较，不改写实际成员名；Unicode 等价和大小写别名在不同宿主文件系统上必须得到同一裁决。
# 函数用途: 为 ZIP 预检与安装目标计划生成统一的可移植路径键。
def archive_path_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


# LLM: 外包和内部 wheel 共用实际读取上限，不能只信 ZIP 大小；标准库完成 CRC/重叠检测，不调用 extract。
# 函数用途: 有界读取已验证成员供摘要、描述或 wheel 元数据核对，不写文件系统。
def read_zip_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo, limit: int) -> bytes:
    _check_limit(member.file_size, limit)
    with archive.open(member) as stream:
        content = stream.read(limit + 1)
    _check_limit(len(content), limit)
    if len(content) != member.file_size:
        raise PluginPackageError("invalid_archive", "插件包成员长度不一致。")
    return content


# LLM: manifest 沿公共严格 JSON 入口读取；已分类的包错误原样保留，避免把 v8 宿主 API 冲突洗成通用错误。
# 函数用途: 恢复不可变描述并脱敏损坏 JSON，保留设计规定的结构化拒绝原因。
def _read_manifest(content: bytes) -> PluginManifest:
    try:
        payload = load_strict_json(content)
        return PluginManifest.from_payload(payload)
    except PluginPackageError:
        raise
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise PluginPackageError("invalid_manifest", "插件包描述无效。") from exc


# LLM: 大小异常只返回稳定分类，不回显包路径或正文；不能因超限降级为无界读取。
# 函数用途: 对归档和展开预算执行同一上限检查。
def _check_limit(actual: int, limit: int) -> None:
    if actual > limit:
        raise PluginPackageError("package_limit", "插件包超过读取预算。")
