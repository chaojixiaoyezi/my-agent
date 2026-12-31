"""公开展示副本按 UTC 日追加，停服导回才写旧目录。两种布局均不参与模型输入或终答恢复。"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import stat
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from time import time, time_ns
from types import SimpleNamespace

from ..common import hot_json, nofollow_fs
from ..common.bounded_read import read_at_most
from ..common.nofollow_fs import (
    _supports_dir_fd,
    ensure_private_dir,
    open_directory_beneath,
    open_private_regular,
)
from ..common.sharded_dir_routing import hex_prefix_bucket
from ..path_access_policy import owner_home_by_layout

_EPOCH = date(1970, 1, 1)
DISPLAY_ARCHIVE_SCHEMA = "display_archive_ref.v1"
# 展示归档：单页最多 256 行，控制分页行数。
DISPLAY_PAGE_ROWS_COUNT = 256
# 展示归档：单页最多 12000 字符，控制分页大小。
DISPLAY_PAGE_CHARS = 12_000
# 展示归档：每段最多 2000 字符，超长行拆段。
DISPLAY_ROW_CHARS = 2_000
# 展示归档单页最大 256000 字节：控制分页存储体积。
_MAX_PAGE_BYTES = 256_000
# 展示归档合页的总读取上限，独立于资产投递包的大小限制。
_MAX_DISPLAY_ARCHIVE_BUNDLE_BYTES = 16 * 1024 * 1024
DISPLAY_BUNDLE_SCHEMA = "display_archive_bundle.v1"
_ID = re.compile(r"[A-Za-z0-9_-]{1,160}\Z")
_ARCHIVE_ID = re.compile(r"[0-9a-f]{32}\Z")


# LLM: 公开错误只带稳定机器码和安全说明，不透露服务器磁盘路径。
# 类用途: 向 Gateway 返回原文缺失、引用非法或损坏的准确类别。
class DisplayArchiveError(ValueError):
    # LLM: 错误码与说明分开保存，调用方不得按自然语言判断授权或归档状态。
    # 函数用途: 保存可公开的错误类型和说明。
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _day_path(root, day):
    return Path(root) / "display_days" / f"{_EPOCH + timedelta(days=day)}.pages"


def _line(value):
    return (hot_json.dumps(value, ensure_ascii=False, compact=True) + "\n").encode()


def archive_display_rows(agent: object, *, thread_id: str, rows: Iterable[Mapping]) -> dict[str, object]:
    store = agent.conversation_store
    if not _ID.fullmatch(thread_id) or store.threads.load(thread_id) is None:
        raise DisplayArchiveError("DISPLAY_THREAD_INVALID", "原文没有有效的会话身份。")
    sizes = []
    with BytesIO() as body:
        page: list[dict[str, object]] = []
        page_chars = row_count = char_count = 0
        for row_index, raw in enumerate(rows):
            if not isinstance(raw, Mapping) or not isinstance(raw.get("text"), str):
                raise DisplayArchiveError("DISPLAY_ROW_INVALID", "原文行格式错误。")
            text = raw["text"]
            kind = str(raw.get("kind") or "text")[:48]
            count = max(1, (len(text) + DISPLAY_ROW_CHARS - 1) // DISPLAY_ROW_CHARS)
            for part_index in range(count):
                chunk = text[part_index * DISPLAY_ROW_CHARS:(part_index + 1) * DISPLAY_ROW_CHARS]
                if page and (len(page) >= DISPLAY_PAGE_ROWS_COUNT or page_chars + len(chunk) > DISPLAY_PAGE_CHARS):
                    sizes.append(body.write(_line(page)))
                    page, page_chars = [], 0
                page.append({"kind": kind, "text": chunk, "row_index": row_index,
                             "part_index": part_index, "part_count": count})
                page_chars += len(chunk)
            row_count += 1
            char_count += len(text)
        if page or not sizes:
            sizes.append(body.write(_line(page)))
        counts = dict(thread_id=thread_id, page_count=len(sizes), row_count=row_count, char_count=char_count)
        key = secrets.token_hex(4)
        header = _line({"schema": "display_day.v1", "key": key, **counts, "page_bytes": sizes})
        record = header + body.getvalue()
    day = int(time() // 86400)
    if len(header) > 1 << 20 or len(record) >= 1 << 32 or not 0 <= day < 1 << 16:
        raise OSError("展示归档日期、索引或记录长度超出引用范围")
    path = _day_path(store.storage.root, day)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    try:
        fd = open_private_regular(path, flags)
    except FileNotFoundError:
        ensure_private_dir(path.parent, canonical_root=owner_home_by_layout(path))
        fd = open_private_regular(path, flags)
    try:
        if os.write(fd, record) != len(record):
            raise OSError("展示归档写入不完整")
        # 只取本描述符追加后的偏移，不能取可能已经被别的写者推进的文件尾。
        offset = os.lseek(fd, 0, os.SEEK_CUR) - len(record)
    finally:
        os.close(fd)
    if not 0 <= offset < 1 << 44:
        raise OSError("展示归档偏移超出引用范围")
    return _day_reference(day, len(record), offset, key, counts)


def _day_reference(day, size, offset, key, counts):
    return {"schema": DISPLAY_ARCHIVE_SCHEMA, "archive_id": f"{day:04x}{size:08x}0{offset:011x}{key}", **counts}


def read_display_archive_page(store: object, reference: object, page_index: object) -> dict[str, object]:
    archive_id, thread_id = validate_display_archive_reference(reference)
    if isinstance(page_index, bool) or not isinstance(page_index, int) or page_index < 0:
        raise DisplayArchiveError("DISPLAY_PAGE_INVALID", "原文页码无效。")
    if archive_id[12] == "0":
        manifest, rows = _read_day(store.storage.root, archive_id, thread_id, page_index)
    else:
        manifest, rows = _read_legacy(store, archive_id, thread_id, page_index)
    count = manifest["page_count"]
    _validate_page_rows(rows)
    return {"ok": True, "reference": manifest, "rows": rows, "page_index": page_index,
            "page_count": count, "has_previous": page_index > 0, "has_next": page_index + 1 < count}


def _day_index(raw, day, offset):
    header = json.loads(raw)
    sizes, count = header["page_bytes"], header["page_count"]
    if (header["schema"] != "display_day.v1" or type(count) is not int or count < 1
            or not isinstance(sizes, list) or count != len(sizes)
            or any(type(n) is not int or not 0 < n <= _MAX_PAGE_BYTES for n in sizes)
            or any(type(header[k]) is not int or header[k] < 0 for k in ("row_count", "char_count"))
            or not re.fullmatch("[0-9a-f]{8}", header["key"])):
        raise ValueError("索引与记录不符")
    counts = {k: header[k] for k in ("thread_id", "page_count", "row_count", "char_count")}
    return _day_reference(day, len(raw) + sum(sizes), offset, header["key"], counts), sizes


def export_display_days(owner, check, *, disk_for=None):
    """停服导回按原引用逐页写回。清单最后发表，重做时保留旧版已接手的目录。给了 disk_for 就只记要写多少，不动盘。"""
    from ..user_space.kept_files import write_back
    from ..user_space.storage_lanes import owner_conversation_roots

    def put(files):
        if disk_for is None:
            write_back((owner.joinpath(*target), body, time_ns()) for target, body in files)
            return
        disk = disk_for(owner)
        for target, body in files:
            disk.add_file(len(body))
            if target[-1] == "manifest.json":
                disk.add_file(1)  # 每份副本自己的文件夹

    written = 0
    for root in owner_conversation_roots(SimpleNamespace(owner_home_dir=owner, owner_workspace_dir=owner / "workspace")):
        parts = root.relative_to(owner).parts
        for name in nofollow_fs.list_names_beneath(owner, (*parts, "display_days")):
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.pages", name):
                if disk_for is None:  # 一次核对要读整张进程表和配置，一天的页一起核一次；逐页核时几万页要拖上几个钟头
                    check()
                manifests = []
                with _fdopen_owned(open_private_regular(root / "display_days" / name)) as stream:
                    put(_day_files(owner, parts, name, stream, manifests))
                put(manifests)
                written += len(manifests)
    return written


# LLM: 只交出还没有清单的那些副本的页；一份副本的页全部写完，它的清单才进 manifests，由调用方在各页落盘以后发表。
# 函数用途: 把一天合着放的展示副本拆回旧版的逐页文件，一份一份交给调用方去写。
def _day_files(owner, parts, name, stream, manifests):
    manifest = None
    # 短写可能没留下换行，下一份完整表头仍从自己的实际偏移开始。
    while line := stream.readline(2 * (1 << 20)):
        start = line.rfind(b'{"schema":"display_day.v1",')
        try:
            if start >= 0:
                day = (date.fromisoformat(name[:10]) - _EPOCH).days
                ref, sizes = _day_index(line[start:], day, stream.tell() - len(line) + start)
                key, _ = validate_display_archive_reference(ref)
                dest = (*parts, "display_archives", hex_prefix_bucket(key), key)
                target = (*dest, "manifest.json")
                manifest = None if nofollow_fs.regular_file_exists_beneath(owner, target) else target
                index = 0
                continue
            if manifest is None:
                continue
            if len(line) != sizes[index] or not line.endswith(b"\n"):
                raise ValueError("展示页已截断")
            _validate_page_rows(json.loads(line))
        except (ValueError, KeyError, TypeError, RecursionError) as exc:  # keep: 坏副本不发表清单，原件不动，其余记录仍导回。
            logging.getLogger(__name__).warning("跳过损坏的展示副本 %s@%d: %s", name, stream.tell(), exc)
            manifest = None
            continue
        yield (*dest, f"{index}.json"), b'{"rows":' + line[:-1] + b'}'
        index += 1
        if index == len(sizes):
            manifests.append((manifest, _line(ref)[:-1]))
            manifest = None


def _read_day(root, archive_id, thread_id, index):
    day = int(archive_id[:4], 16)
    size = int(archive_id[4:12], 16)
    offset = int(archive_id[13:24], 16)
    try:
        with _fdopen_owned(open_private_regular(_day_path(root, day)), buffering=0) as source:
            info = os.fstat(source.fileno())
            if info.st_nlink == 0:
                raise FileNotFoundError("展示日文件已移除")
            if info.st_nlink > 1 or offset + size > info.st_size:
                raise ValueError("记录已截断")
            source.seek(offset)
            data = source.read(min(size, 65536))
            if b"\n" not in data and size > 65536:
                data += source.read(min(size, 1 << 20) - len(data))
            start = data.index(b"\n") + 1
            ref, sizes = _day_index(data[:start], day, offset)
            if ref["archive_id"] != archive_id or ref["thread_id"] != thread_id:
                raise ValueError("索引与记录不符")
            if index >= len(sizes):
                raise DisplayArchiveError("DISPLAY_PAGE_INVALID", "原文页码超出范围。")
            start += sum(sizes[:index])
            length = sizes[index]
            if start + length <= len(data):
                raw = data[start:start + length]
            else:
                source.seek(offset + start)
                raw = source.read(length)
            if len(raw) != length or raw.find(b"\n") != length - 1:
                raise ValueError("页已截断")
            return ref, json.loads(raw)
    except FileNotFoundError as exc:
        if day + 15 <= int(time() // 86400):
            raise DisplayArchiveError("DISPLAY_ARCHIVE_EXPIRED", "展示原文已按保留策略过期，请保留现有预览。") from exc
        raise DisplayArchiveError("DISPLAY_ARCHIVE_UNAVAILABLE", "原文归档不可读取。") from exc
    except DisplayArchiveError:
        raise
    except OSError as exc:
        raise DisplayArchiveError("DISPLAY_ARCHIVE_UNAVAILABLE", "原文归档不可读取。") from exc
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise DisplayArchiveError("DISPLAY_ARCHIVE_INVALID", "原文归档身份或索引损坏。") from exc


def _read_legacy(store, archive_id, thread_id, page_index):
    directory = resolve_display_archive_dir(_archive_root(store), archive_id)
    manifest = _read_json_bounded(directory / "manifest.json", 4096)
    count = manifest.get("page_count")
    if (manifest.get("schema") != DISPLAY_ARCHIVE_SCHEMA or manifest.get("archive_id") != archive_id
            or manifest.get("thread_id") != thread_id or type(count) is not int or count < 1):
        raise DisplayArchiveError("DISPLAY_ARCHIVE_INVALID", "原文归档身份或索引损坏。")
    if manifest.get("expired") is True:
        raise DisplayArchiveError("DISPLAY_ARCHIVE_EXPIRED", "展示原文已按保留策略过期，请保留现有预览。")
    if page_index >= count:
        raise DisplayArchiveError("DISPLAY_PAGE_INVALID", "原文页码超出范围。")
    try:
        data = _read_json_bounded(directory / f"{page_index}.json", _MAX_PAGE_BYTES)
        rows = data.get("rows")
    except DisplayArchiveError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            raise
        bundle = _read_json_bounded(directory / "pages_bundle.json", _bundle_limit(count))
        rows = _validate_bundle(bundle, manifest)[page_index]
    return manifest, rows


# LLM: 只用已校验的磁盘page_count估算读取上限，总大小始终受16MiB硬界限制。
# 函数用途: 给合页读取保留JSON封装余量而不允许无界读取。
def _bundle_limit(count: int) -> int:
    return min(_MAX_DISPLAY_ARCHIVE_BUNDLE_BYTES, max(_MAX_PAGE_BYTES, _MAX_PAGE_BYTES * count))


# 函数用途: 校验合页内容并返回原样行列表。
def _validate_bundle(bundle: dict, manifest: dict) -> list:
    pages = bundle.get("pages")
    if (bundle.get("schema") != DISPLAY_BUNDLE_SCHEMA
            or bundle.get("archive_id") != manifest["archive_id"]
            or bundle.get("thread_id") != manifest["thread_id"]
            or not isinstance(pages, list) or len(pages) != manifest["page_count"]):
        raise DisplayArchiveError("DISPLAY_ARCHIVE_INVALID", "原文合页身份或索引损坏。")
    for rows in pages:
        _validate_page_rows(rows)
    return pages


# LLM: API只接收不透明身份与原六字段引用；额外路径或TTL字段均不可作为调用引用。
# 函数用途: 在任何文件访问前严格校验显示引用，计数仅供展示而非文件定位。
def validate_display_archive_reference(reference: object) -> tuple[str, str]:
    allowed = {"schema", "archive_id", "thread_id", "page_count", "row_count", "char_count"}
    if not isinstance(reference, dict) or set(reference) - allowed:
        raise DisplayArchiveError("DISPLAY_REF_INVALID", "原文引用格式无效。")
    archive_id, thread_id = reference.get("archive_id"), reference.get("thread_id")
    if (reference.get("schema") != DISPLAY_ARCHIVE_SCHEMA or not isinstance(archive_id, str)
            or not _ARCHIVE_ID.fullmatch(archive_id) or not isinstance(thread_id, str)
            or not _ID.fullmatch(thread_id)):
        raise DisplayArchiveError("DISPLAY_REF_INVALID", "原文引用格式无效。")
    return archive_id, thread_id


# LLM: 归档根只来自规范owner的ConversationStore，不读取客户端工作目录，也不跟随归档根链接。
def _archive_root(store: object) -> Path:
    root = Path(store.storage.root) / "display_archives"
    if root.is_symlink():
        raise DisplayArchiveError("DISPLAY_ARCHIVE_UNAVAILABLE", "原文归档不可读取。")
    return root


# 函数用途: 安全读取小型原文页；缺失、损坏或过大的文件明确报错，不透露服务器路径。
def _read_json_bounded(path: Path, maximum: int) -> dict:
    try:
        descriptor = _open_archive_file(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with _fdopen_owned(descriptor) as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink > 1:
                raise ValueError("not regular")
            if metadata.st_nlink == 0:
                raise FileNotFoundError("archive leaf detached")
            raw = read_at_most(stream, maximum + 1)
            after = os.fstat(stream.fileno())
            if not stat.S_ISREG(after.st_mode) or after.st_nlink > 1:
                raise ValueError("not regular")
            if after.st_nlink == 0:
                raise FileNotFoundError("archive leaf detached")
        if len(raw) > maximum:
            raise ValueError("oversize")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("not object")
        return payload
    except (OSError, ValueError, RecursionError) as exc:
        raise DisplayArchiveError("DISPLAY_ARCHIVE_UNAVAILABLE", "完整原文缺失或损坏，请保留现有预览。") from exc


# LLM: 成功返回后所有权仅归文件对象；构造抛错时本层关闭裸FD，不二次关闭成功封装的资源。
def _fdopen_owned(descriptor: int, *, buffering: int = -1):
    try:
        return os.fdopen(descriptor, "rb", buffering=buffering)
    except BaseException:
        os.close(descriptor)
        raise


def display_archive_dir(root: Path, archive_id: str) -> Path:
    if not _ARCHIVE_ID.fullmatch(archive_id):
        raise DisplayArchiveError("DISPLAY_REF_INVALID", "原文引用格式无效。")
    return root / hex_prefix_bucket(archive_id) / archive_id


# LLM: 只有真正的缺失可以触发旧路径查询；坏目录或链接不能被当作缺失。
# 函数用途: 优先定位分桶归档，旧标记可能早于一次恢复，缺桶时仍检查平铺目录。
def resolve_display_archive_dir(root: Path, archive_id: str) -> Path:
    sharded = display_archive_dir(root, archive_id)
    try:
        try:
            with _archive_directory(root, sharded.relative_to(root).parts):
                return sharded
        except FileNotFoundError:
            with _archive_directory(root, (archive_id,)):
                return root / archive_id
    except OSError as exc:
        raise DisplayArchiveError("DISPLAY_ARCHIVE_UNAVAILABLE", "原文归档不可读取。") from exc


# LLM: POSIX使用原逐段目录合同；便携分支逐段lstat拒绝链接，与原便携文件打开合同一致。
# 函数用途: 固定归档的桶或UUID目录，退出关闭描述符。
@contextmanager
def _archive_directory(root: Path, parts: tuple[str, ...]):
    if _supports_dir_fd():
        descriptor = open_directory_beneath(root, parts, require_dir_fd=True)
        try:
            yield descriptor
        finally:
            os.close(descriptor)
        return
    directory = root
    for part in ("", *parts):
        directory = directory / part
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise NotADirectoryError("unsafe archive directory")
    yield None


# LLM: 两种布局都从归档根逐段nofollow打开；不从路径形状推导其他受管根。
def _open_archive_file(path: Path, flags: int) -> int:
    directory = path.parent
    root = directory.parent
    if root.name == hex_prefix_bucket(directory.name) and root.parent.name == "display_archives":
        root = root.parent
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    with _archive_directory(root, directory.relative_to(root).parts) as descriptor:
        if descriptor is not None:
            return os.open(path.name, flags | no_follow, 0o600, dir_fd=descriptor)
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise OSError("unsafe archive file")
        return os.open(path, flags | no_follow, 0o600)


# LLM: 磁盘行同样是不可信输入；单页行数、字符及分片字段受限，损坏不得变成无界渲染。
# 函数用途: 校验磁盘页大小和分片字段，防止损坏记录拖垮终端。
def _validate_page_rows(rows: object) -> None:
    valid = isinstance(rows, list) and len(rows) <= DISPLAY_PAGE_ROWS_COUNT
    chars = 0
    for row in rows if valid else ():
        if (not isinstance(row, dict) or not isinstance(row.get("text"), str)
                or len(row["text"]) > DISPLAY_ROW_CHARS or not isinstance(row.get("kind"), str)
                or any(type(row.get(key)) is not int for key in ("row_index", "part_index", "part_count"))
                or row["row_index"] < 0 or not 0 <= row["part_index"] < row["part_count"]):
            valid = False
            break
        chars += len(row["text"])
    if not valid or chars > DISPLAY_PAGE_CHARS:
        raise DisplayArchiveError("DISPLAY_ARCHIVE_INVALID", "原文页面格式损坏。")
