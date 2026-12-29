# LLM: C可选非阻塞仍走原锁/私有writer；默认True及序列化、权限和部分写失败语义保持，不能跳过锁忙写入。
# 模块用途: 复用原JSON和私有追加原语；显式单次replace与原deadline只限资源等待，不授写权，默认重试和字节保留。
# LLM: JSON 共用原线程/OS 锁；非阻塞准入不另建锁名，可选展示谓词仅在原 append 锁后复核，不保存或序列化。
# 模块用途: 提供元数据读取、原子写与共享锁；已失效展示等待不新追加，普通写保持原协议。

from __future__ import annotations

import errno
import json
import math
import os
import sqlite3
import stat
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from ..observability.gateway_exec_stall import mark_wait, restore_wait
from . import cache_freshness, settled_files, step_looks, text_file_window
from .cache_freshness import cache_stat_signature
from .fast_dataclass import fast_frozen
from .home_paths import canonical_task_root
from .nofollow_fs import (
    NoFollowPathError,
    descriptor_is_at,
    ensure_private_dir,
    open_directory_beneath,
    open_private_directory,
    open_private_lock_at_path_tightened,
    open_private_regular,
    private_root_for,
    read_bytes_beneath,
)
from .value_parsing import decode_json_document

_KEPT_FILES_MOD = None


def _kept_files():
    global _KEPT_FILES_MOD
    if _KEPT_FILES_MOD is None:
        from ..user_space import kept_files as mod
        _KEPT_FILES_MOD = mod
    return _KEPT_FILES_MOD


_O_BINARY = int(os.__dict__.get("O_BINARY", 0))
_O_NOFOLLOW = int(os.__dict__.get("O_NOFOLLOW", 0))
_FCHMOD = os.__dict__.get("fchmod")
_PC_CASE_SENSITIVE = os.pathconf_names.get("PC_CASE_SENSITIVE") if "pathconf_names" in os.__dict__ else None
_CASE_INSENSITIVE_DEVS: dict[int, bool] = {}


def _read_raw_file_bytes(path: str | os.PathLike[str]) -> bytes:
    descriptor = open_private_regular(path)
    try:
        size = int(os.fstat(descriptor).st_size)
        if size > 0:
            first = os.read(descriptor, size + 1)
            if len(first) == size:
                return first
            chunks = [first] if first else []
        else:
            chunks = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        os.close(descriptor)


def read_private_text(path: Path) -> str:
    with os.fdopen(open_private_regular(path), "r", encoding="utf-8") as source:
        return source.read()


def _write_all_bytes(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write while staging managed JSON file")
        view = view[written:]


# 函数用途: 补齐私有文件所在的文件夹；个人目录里从这个人的目录起逐级不跟链接，别处照旧。
def _ensure_private_parent(ensure_parent: Callable, parent: Path) -> None:
    home = private_root_for(parent)
    if home is None:
        ensure_parent(parent)
        return
    ensure_parent(home.parent)
    ensure_parent(parent, canonical_root=home.parent)


def _private_parent(path: Path, ensure_parent: Callable | None = None):
    return private_directory(path.parent, ensure_parent)


@contextmanager
def private_scandir(directory: Path):
    with private_directory(directory) as fd, os.scandir(directory if fd is None else fd) as entries:
        yield entries


@contextmanager
def private_directory(directory: Path, ensure_parent: Callable | None = None):
    folder = Path(os.path.abspath(directory))
    if os.name == "nt":
        if ensure_parent is not None and not folder.exists():
            _ensure_private_parent(ensure_parent, folder)
        yield None
        return
    try:
        parent = open_private_directory(folder)
    except FileNotFoundError:  # absent: 文件夹还没建，只有允许建的写入口才补齐。
        if ensure_parent is None:
            raise
        _ensure_private_parent(ensure_parent, folder)
        parent = open_private_directory(folder)
    try:
        yield parent
    finally:
        os.close(parent)


def _same_stage(parent, tmp, original) -> bool:
    try:
        named = os.stat(tmp.name if parent is not None else tmp, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:  # absent: 暂存文件被移走，不能继续发布或清理。
        return False
    return named.st_nlink == 1 and stat.S_ISREG(named.st_mode) and os.path.samestat(original, named)


def _publish_private_bytes(path, data, *, ensure_parent, durable, replace_once=False, deadline=None, observe=None):
    """同一父句柄覆盖创建、改名、失败清理和目录同步。临时名换过就不再触碰。"""
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    with _private_parent(path, ensure_parent) as parent:
        name = tmp.name if parent is not None else tmp
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY
        fd = os.open(name, flags, 0o600, dir_fd=parent)
        published = False
        initial = None
        try:
            initial = os.fstat(fd)
            if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
                raise NoFollowPathError(f"私有暂存文件已变化 {tmp}")
            if stat.S_IMODE(initial.st_mode) != 0o600 or os.name == "nt":
                _ensure_private_stage_mode(fd, tmp)
            check_io_deadline(deadline)
            _write_all_bytes(fd, data)
            if durable:
                os.fsync(fd)
            if parent is None:
                os.close(fd)
                fd = -1
            before = os.fstat(fd) if observe is not None else None
            if not _same_stage(parent, tmp, initial):
                raise NoFollowPathError(f"暂存名称不再指向本次写入的文件 {tmp}")
            _replace_with_retry(tmp, path, keep_mode=False, replace_once=replace_once, deadline=deadline,
                                directory_fd=parent)
            published = True
            if before is not None:
                after = os.fstat(fd)
                if (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size):
                    step_looks.remember_record(verified_json_commit, path, (cache_stat_signature(after), observe))
            if durable and parent is not None:
                os.fsync(parent)
        finally:
            if fd >= 0:
                os.close(fd)
            if not published and initial is not None and _same_stage(parent, tmp, initial):
                try:
                    os.unlink(name, dir_fd=parent)
                except FileNotFoundError:  # absent: 暂存文件已经被移走，不再补删同名后来者。
                    pass


def _ensure_private_stage_mode(fd: int, path: Path) -> None:
    # 创建模式还会经过 umask。只在属主位缺失时更正原 FD，避免重复改元数据。
    if os.name == "nt":
        os.chmod(path, 0o600)
    elif stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
        os.fchmod(fd, 0o600)


# LLM: 错误格式化只在实际错误路径加载原实现，避免SDK正常预载拉入模型账本；签名、异常和返回值原样保留。
# 函数用途: 延迟取得统一错误报告器，不复制错误分类逻辑。
def runtime_error_report(exc: BaseException, *, context: str = "") -> dict[str, Any]:
    from ..runtime_errors import runtime_error_report as report
    return report(exc, context=context)


try:
    import fcntl
except ImportError:  # pragma: no cover - Windows import guard.
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX import guard.
    msvcrt = None


# LLM: 路径锁包装在持有/等待期间由调用方强引用，弱表只回收真正无人使用的锁，不依赖解释器裸锁的弱引用支持。
# 类用途: 为同一路径提供可安全弱缓存的线程锁句柄。
class _PathLock:
    """可弱引用的 per-path 锁包装。

    包装统一暴露 __weakref__。语义:只要还有
    线程在临界区内、或在等这把锁,就持有本对象的强引用(见 _locked_json_path),弱字典不会
    回收它——互斥语义绝不破;一旦没人用了,GC 自动回收,锁表不再每见一个新文件就永久泄漏一把锁。
    """

    __slots__ = ("lock", "observed_path", "__weakref__")

    # LLM: 包装拥有唯一非重入锁；持有者不能只保留裸锁而丢弃包装。
    # 函数用途: 初始化此路径的唯一线程互斥锁。
    def __init__(self, observed_path: str = "") -> None:
        self.lock = threading.Lock()
        self.observed_path = observed_path

    # LLM: 只转发内部线程锁的占用布尔态，供既有测试与断言检查临界区是否仍持有，不改变锁所有权。
    # 函数用途: 查询当前路径线程锁是否处于加锁状态。
    def locked(self) -> bool:
        return self.lock.locked()


# 分片只按规范路径；每片弱引用只保留仍被等待者或持有者引用的锁。
_PATH_LOCK_SHARD_COUNT = 16
# 每个路径锁分片可保留的目录计数条目上限。
_PATH_LOCK_ROOTS_PER_SHARD = 32
_PATH_LOCK_SHARDS = tuple(
    (threading.Lock(), weakref.WeakValueDictionary(), OrderedDict())
    for _ in range(_PATH_LOCK_SHARD_COUNT)
)


def _path_lock_snapshot() -> dict[str, _PathLock]:
    """在诊断中读取活跃锁的短暂投影。"""
    active: dict[str, _PathLock] = {}
    for guard, locks, _roots in _PATH_LOCK_SHARDS:
        with guard:
            items = list(locks.items())
        for raw_key, handle in items:
            label = raw_key if isinstance(raw_key, str) else str(Path(handle.observed_path).resolve())
            active[label] = handle
    return active


class _JsonByteSource(Protocol):
    def read_bytes(self) -> bytes: ...

    def __str__(self) -> str: ...


# LLM: deadline仅是原调用方传入的单调时钟资源上界，不授予路径/owner/执行权；过期不启动下一IO，原source在门外处理未结。
# 函数用途: 在固定读写步骤及最后提交前核本次预算，不等待、不吞异常或改持久状态。
# LLM: 与文本模式写入逐字节等价：newline=None 按平台把 "\n" 换成 os.linesep，"" 与 "\n" 原样，其它值同文本模式替换；
#   errors 与原 open(errors=...) 同义。3.14t 上二进制写不再为每次写入创建 TextIOWrapper/查编解码器。
# 函数用途: 按文本模式的换行与错误处理规则把字符串编码成 UTF-8 字节。
def _encode_text(content: str, *, newline: str | None = None, errors: str = "strict") -> bytes:
    target = os.linesep if newline is None else newline
    if target not in ("", "\n"):
        content = content.replace("\n", target)
    return content.encode("utf-8", errors)


class LocalIOBudgetExpired(BlockingIOError):
    """本片没时间再读写，原件本身没有报错。"""


def check_io_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise LocalIOBudgetExpired("local IO resource budget expired")


# LLM: 保存显式归档根锚点和符号链接警告；同一回合的快照写入共用此结果，避免重复遍历目录链。
# 类用途: 保存私有目录链的锚点、目标、收紧状态与结构化警告，避免后续写入再次遍历目录。
@dataclass(frozen=True)
class PrivateDirectoryChainResult:
    root: Path
    directory: Path
    directories_private: bool
    warning: dict[str, object] | None = None


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class JsonObjectReadReport:
    payload: dict[str, Any]
    load_error: dict[str, object] | None = None


@dataclass(frozen=True)
class JsonlObjectsReadReport:
    records: list[dict[str, Any]]
    load_errors: list[dict[str, object]]


def read_json_object(path: Path, *, parse_nested_string: bool = False) -> dict[str, Any]:
    """Read a JSON object, returning an empty dict for missing or malformed files."""

    return read_json_object_report(path, parse_nested_string=parse_nested_string).payload


def read_json_object_report(
    path: _JsonByteSource,
    *,
    parse_nested_string: bool = False,
    context: str = "json_io.read_json_object",
) -> JsonObjectReadReport:
    """Read a JSON object and preserve a model-visible error for malformed files."""

    try:
        kept = _kept_files() if isinstance(path, Path) else None
        if kept is not None and kept.active_ref(path) is not None:
            raw = kept.read(path)
        else:
            # 普通路径用原始 FD；首读字节数恰等于 fstat 的非零大小便返回，否则继续读。其他来源用自己的 read_bytes()。
            raw = _read_raw_file_bytes(path) if isinstance(path, (str, os.PathLike)) else path.read_bytes()
        payload = decode_json_document(raw)
        if parse_nested_string and isinstance(payload, str):
            payload = json.loads(payload)
    except FileNotFoundError:
        return JsonObjectReadReport({})
    except (OSError, sqlite3.Error, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return JsonObjectReadReport({}, _json_object_load_error(path, exc, context))
    if isinstance(payload, dict):
        return JsonObjectReadReport(payload)
    return JsonObjectReadReport(
        {},
        _json_object_load_error(path, ValueError(f"JSON root is {type(payload).__name__}, expected object"), context),
    )


# LLM: 只给看一眼的读用。拿着锁读了要改回去的，用 read_json_object_report 直接读，否则会把别人刚写的盖掉。
# 函数用途: 读一个配置类的小文件，同一步里只读一次。
def read_json_object_once_per_step(path: Path, *, context: str) -> JsonObjectReadReport:
    return read_json_object_report(step_looks.StepFile(path, _read_raw_file_bytes), context=context)


# LLM: 每次都问一下文件变过没有，没变就不打开，所以拿它读到的一定是现在的内容；给反复刷新的展示和采样用。
# 函数用途: 读一个不常变的小 JSON 文件。
def read_settled_json_report(path: Path, *, context: str) -> JsonObjectReadReport:
    return read_json_object_report(settled_files.SettledFile(path, _read_raw_file_bytes), context=context)


def _json_object_load_error(path: _JsonByteSource, exc: BaseException, context: str) -> dict[str, object]:
    report = runtime_error_report(exc, context=context)
    report["path"] = str(path)
    return report


def write_json_file(path: Path, payload: object, *, sort_keys: bool = True) -> None:
    """Write JSON payloads with parent creation and a trailing newline."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n",
        encoding="utf-8",
    )


def _write_stage_text_default_mode(tmp: Path, content: str) -> None:
    data = _encode_text(content)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_BINARY
    try:
        fd = os.open(tmp, flags, 0o666)
    except FileNotFoundError:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, flags, 0o666)
    try:
        _write_all_bytes(fd, data)
    finally:
        os.close(fd)


def write_text_file_atomic(path: Path, content: str) -> None:
    """原子写任意文本:temp+replace,与 JSON 原子写同一把 per-path 锁。
    LocalStore blob 等"半写即损坏"的内容写入统一走这里(体检实锤:records
    的 write_text 非原子,崩溃可留半截内容文件)。"""
    with _locked_json_path(path):
        _atomic_write_text_unlocked(path, content)


def write_text_file_atomic_unlocked(path: Path, content: str) -> None:
    """Atomically replace a text file when the caller already holds ``locked_json_path``."""

    _atomic_write_text_unlocked(path, content)


# LLM: 可选blocking只选择原同一锁等待；默认True及JSON字节、权限、替换和失败语义保持，C不得绕过锁忙写入。
# 函数用途: 在原路径锁下原子写JSON，短事务可显式非阻塞失败。
def write_json_file_atomic(path: Path, payload: object, *, sort_keys: bool = True, blocking: bool = True) -> None:
    """Write JSON payloads via temp-file replace under a per-path lock."""

    with _locked_json_path(path, blocking=blocking):
        write_json_file_atomic_unlocked(path, payload, sort_keys=sort_keys)


def write_json_file_atomic_unlocked(path: Path, payload: object, *, sort_keys: bool = True) -> None:
    """temp+replace 原子写,但【不】自己取 per-path 锁。"""

    kept = _kept_files()
    if kept.active_ref(path) is not None:
        kept.write(path, (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n").encode("utf-8"))
        return
    _atomic_write_text_unlocked(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n",
    )


# LLM: JSONL 的记录边界只有一个：物理 LF。禁止用 str.splitlines()——它会在
# U+000B/U+000C/U+001C-U+001E/U+0085(NEL)/U+2028/U+2029 处切开，而这些字符完全可以是
# 合法 JSON 字符串的内容（真实事故：子代理 transcript 里一个 U+0085 把一条记录切成两条，
# 按 LF 读 0 个错误、按 splitlines 读 19 个错误，child 被判 conversation transcript is
# unreadable 而整体 FAILED）。这里只做边界切分，不清洗字符、不吞坏行：真正的半行/截断/
# 非法 JSON 仍然交给调用方逐条报结构化错误。
# 函数用途: 按 JSONL 记录边界（物理 LF）切分文本，保留字符串内的 NEL/U+2028/U+2029 等字符。
def jsonl_lines(text: str) -> tuple[str, ...]:
    if not text:
        return ()
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    # 兼容 CRLF 写入方：只在记录末尾去掉一个 \r，绝不把记录内部的字符当边界。
    return tuple(line[:-1] if line.endswith("\r") else line for line in lines)


def jsonl_line_count(text: str) -> int:
    """在分配记录和诊断对象前按 JSONL 物理 LF 边界计数。"""
    return text.count("\n") + int(bool(text) and not text.endswith("\n"))


def complete_jsonl_end(handle: BinaryIO, size: int) -> int:
    """在已打开的描述符上分块倒读，返回快照内最后一个物理 LF 后的字节偏移。"""
    position = size
    while position:
        step = min(position, 65536)
        position -= step
        handle.seek(position)
        block = handle.read(step)
        if len(block) != step:
            raise OSError("canonical transcript truncated during snapshot")
        index = block.rfind(b"\n")
        if index >= 0:
            return position + index + 1
    return 0


# LLM: 读 JSONL 文件也必须走同一条边界规则；调用方拿到的是记录列表，不是"文本行"。
# 函数用途: 读一个 JSONL 文件的记录列表（仅按 LF 切分）。
def read_jsonl_text_lines(path: Path) -> tuple[str, ...]:
    if isinstance(path, Path):
        kept = _kept_files()
        if kept.active_ref(path) is not None:
            return jsonl_lines(kept.read(path).decode("utf-8"))
        # 原始字节按 UTF-8 解码，不做通用换行转换，裸 CR 保持原样。
        return jsonl_lines(_read_raw_file_bytes(path).decode("utf-8"))
    # 冻结读视图已经持有原文字节，沿其受信入口消费。
    return jsonl_lines(path.read_text(encoding="utf-8"))


def read_jsonl_objects(path: Path) -> list[dict[str, Any]]:
    """Read JSONL objects, skipping blank or malformed rows."""

    return read_jsonl_objects_report(path).records


def read_jsonl_objects_report(path: Path, *, context: str = "json_io.read_jsonl_objects") -> JsonlObjectsReadReport:
    """Read JSONL objects and preserve recoverable diagnostics for bad rows."""

    records: list[dict[str, Any]] = []
    load_errors: list[dict[str, object]] = []
    try:
        # 冻结叶读口没有相邻路径权限，只有普通路径可查询分段旁车。
        snapshot = _read_capped_jsonl_segments(path) if isinstance(path, Path) else None
        if snapshot is None:
            try:
                lines, cap = read_jsonl_text_lines(path), 0
            except FileNotFoundError:  # absent: missing JSONL file has zero committed rows
                return JsonlObjectsReadReport([], [])
        else:
            lines, cap = snapshot
    except (OSError, UnicodeDecodeError) as exc:
        return JsonlObjectsReadReport([], [_jsonl_load_error(path, exc, context, line_no=0)])
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            load_errors.append(_jsonl_load_error(path, exc, context, line_no=line_no))
            continue
        if isinstance(payload, dict):
            records.append(payload)
            continue
        load_errors.append(
            _jsonl_load_error(
                path,
                ValueError(f"JSONL row is {type(payload).__name__}, expected object"),
                context,
                line_no=line_no,
            )
        )
    return JsonlObjectsReadReport(records[-cap:] if cap else records, load_errors)


def _jsonl_load_error(path: Path, exc: BaseException, context: str, *, line_no: int) -> dict[str, object]:
    report = runtime_error_report(exc, context=context)
    report["path"] = str(path)
    if line_no:
        report["line"] = line_no
    return report


def _atomic_write_text_unlocked(path: Path, content: str) -> None:
    """temp+replace 原子写文本,不自取锁(调用方已持 _locked_json_path,锁不可重入)。"""
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        kept.write(path, _encode_text(content))
        return
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    replaced = False
    try:
        _write_stage_text_default_mode(tmp, content)
        _replace_with_retry(tmp, path)
        replaced = True
    finally:
        if not replaced:
            _unlink_tmp_file(tmp)


# LLM: 默认确保直接父目录存在（缺失按 0700 逐级新建、已存在一律不动，见 nofollow_fs.ensure_private_dir）；
#   若调用方已完成目录链准备或要保留符号链接目标权限，可关闭该步，临时文件仍出生即 0600；路径锁仍由调用方持有。
#   replace_once仅供固定C写叶显式限制替换次数，不证明来源或权限；联验test_common_single_replace与私有写回归。
# LLM: preserve_bytes显式用于原流水裁剪，surrogateescape及禁换行翻译使坏UTF8/CRLF可原样往返；默认编码/换行不变。
# LLM: 私有写须先flush/fsync临时FD，再replace并同步父目录；失败不向调用方发布缓存成功。
# LLM: durable=False 只给非权威投影（遥测元数据、运行事实进度）：仍是同目录原子 replace，读者只会看到旧或新完整内容，
#   但不 fsync 临时文件与父目录，断电后可能回到旧版本或留下不可解析文件，调用方读者必须把它当作缺失；默认 True 不变。
# 函数用途: 在既有锁内替换0600正文（默认耐久），保留原字节及单次替换选项。
def write_private_text_file_atomic_unlocked(
    path: Path,
    content: str,
    *,
    ensure_parent_private: bool = True,
    replace_once: bool = False,
    preserve_bytes: bool = False,
    durable: bool = True,
) -> None:
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        data = (_encode_text(content, newline="", errors="surrogateescape") if preserve_bytes else _encode_text(content))
        kept.write(path, data, durable=durable)
        return
    data = _encode_text(content, newline="", errors="surrogateescape") if preserve_bytes else _encode_text(content)
    _publish_private_bytes(path, data, ensure_parent=ensure_private_dir if ensure_parent_private else None,
                           durable=durable, replace_once=replace_once)


# LLM: 只有目标已是单链接普通文件、权限已收紧到0600且字节与待写正文完全相同才算“未变”；链接、宽权限、
#   大小不同或读失败一律按“已变”交给原耐久写，所以跳过时磁盘内容与权限都和重写后相同，崩溃语义不变。
# 函数用途: 判断私有文本文件当前字节是否已等于待写正文，供每轮投影写做内容幂等跳过。
def private_text_file_matches(path: Path, content: str) -> bool:
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        try:
            return kept.read(path) == content.encode("utf-8")
        except FileNotFoundError:  # absent: kept row not yet created cannot match pending write
            return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
        return False
    expected = content.encode("utf-8")
    if info.st_size != len(expected):
        return False
    try:
        return _read_raw_file_bytes(path) == expected
    except OSError:  # absent: unreadable or vanished target cannot match pending write
        return False


# LLM: 调用方须已持原路径锁；未变时不写不刷盘，已变时走原耐久私有写，返回值只表示是否发生替换。
# 函数用途: 在既有锁内做内容幂等的私有原子写。
def write_private_text_file_if_changed_unlocked(path: Path, content: str, *, ensure_parent_private: bool = True) -> bool:
    if private_text_file_matches(path, content):
        return False
    write_private_text_file_atomic_unlocked(path, content, ensure_parent_private=ensure_parent_private)
    return True


# LLM: 与 write_private_text_file_atomic 同一把锁；比较与替换在同一临界区，避免比较后被并发写者改动。
# 函数用途: 自取锁做内容幂等的私有原子写，返回是否发生替换。
def write_private_text_file_if_changed(path: Path, content: str, *, ensure_parent_private: bool = True) -> bool:
    with _locked_json_path(path):
        return write_private_text_file_if_changed_unlocked(path, content, ensure_parent_private=ensure_parent_private)


# LLM: 仅在 memory_archive 锚点下逐级确保目录存在（缺失按 0700 逐级新建、已存在一律不动）；发现符号链接时保留目标权限并返回结构化原因码，调用方仍可私有写文件。
# 函数用途: 准备私有目录链；符号链接及其下级目录不收紧，但确保快照目录存在。
def ensure_private_directory_chain(
    root: Path,
    directory: Path,
) -> PrivateDirectoryChainResult:
    anchor = Path(os.path.abspath(root))
    target = Path(os.path.abspath(directory))
    try:
        relative = target.relative_to(anchor)
    except ValueError as exc:
        raise ValueError("private directory must be below its anchor") from exc
    if anchor.is_symlink():
        return _skip_private_directory_chain(anchor, target, anchor)
    current = anchor
    for component in relative.parts:
        current = current / component
        if current.is_symlink():
            return _skip_private_directory_chain(anchor, target, current)
        ensure_private_dir(current)
    return PrivateDirectoryChainResult(anchor, target, True)


# LLM: 符号链接可能指向搬迁后的归档；缺失下级目录按默认掩码创建，但绝不对链接或目标执行 chmod。
# 函数用途: 遇到符号链接时保留该级及后代目录的权限，返回单条结构化警告供快照写入者记录。
def _skip_private_directory_chain(
    anchor: Path,
    target: Path,
    symlink_path: Path,
) -> PrivateDirectoryChainResult:
    target.mkdir(parents=True, exist_ok=True)
    warning = {
        "reason_code": "private_directory_symlink_skipped",
        "severity": "warning",
        "path": symlink_path.relative_to(anchor).as_posix(),
        "message": "检测到目录符号链接，跳过该级及下级目录权限收紧。",
    }
    return PrivateDirectoryChainResult(anchor, target, False, warning)


# LLM: 使用与 write_text_file_atomic 相同的 per-path 线程锁 + fcntl；父目录确保可由显式参数关闭，防止链接目标被改动。
#   durable 只透传给锁内写叶（默认 True 保持耐久）；非耐久只供非权威投影显式选择。
# 函数用途: 自取锁，以 0600 文件原子替换文本；仅在 ensure_parent_private 为真时确保直接父目录存在（缺失 0700 逐级新建）。
def write_private_text_file_atomic(
    path: Path,
    content: str,
    *,
    ensure_parent_private: bool = True,
    durable: bool = True,
) -> None:
    with _locked_json_path(path):
        write_private_text_file_atomic_unlocked(
            path,
            content,
            ensure_parent_private=ensure_parent_private,
            durable=durable,
        )


def write_private_bytes_file_atomic_unlocked(
    path: Path,
    content: bytes,
    *,
    ensure_parent_private: bool = True,
    durable: bool = True,
) -> None:
    data = bytes(content)
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        kept.write(path, data, durable=durable)
        return
    _publish_private_bytes(path, data, ensure_parent=ensure_private_dir if ensure_parent_private else None,
                           durable=durable)


def write_private_bytes_file_atomic(
    path: Path,
    content: bytes,
    *,
    ensure_parent_private: bool = True,
    durable: bool = True,
) -> None:
    with _locked_json_path(path):
        write_private_bytes_file_atomic_unlocked(
            path,
            content,
            ensure_parent_private=ensure_parent_private,
            durable=durable,
        )


# LLM: 输出与 write_json_file_atomic 逐字节一致（indent=2、可选 sort_keys、尾换行），只是权限走私有；
#   已持锁的调用方用 unlocked 版本，避免不可重入的 per-path 锁自死锁。
# 函数用途: 以仅本人可读写的权限原子替换一个 JSON 文件（自取锁）。
# LLM: 可选blocking只透传原锁，默认True和字节/权限不变；C锁忙异常不能当成未需要的写。
# 函数用途: 让原私有写者可立即拒绝争用，仍使用同一序列化和原子落盘。
def write_private_json_file_atomic(path: Path, payload: object, *, sort_keys: bool = True, blocking: bool = True,
                                   durable: bool = True) -> None:
    with _locked_json_path(path, blocking=blocking):
        write_private_json_file_atomic_unlocked(path, payload, sort_keys=sort_keys, durable=durable)


# LLM: 与 write_json_file_atomic_unlocked 同格式；调用方须已持有 locked_json_path(path)；durable 默认 True。
# 函数用途: 持锁场景下以仅本人可读写的权限原子替换一个 JSON 文件。
def write_private_json_file_atomic_unlocked(path: Path, payload: object, *, sort_keys: bool = True,
                                            durable: bool = True) -> None:
    write_private_text_file_atomic_unlocked(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n",
        durable=durable,
    )


# LLM: 少数既有入口（Gateway 队列文件）原来不带尾换行；要把它们改成私有写又不改内容，
#   就需要一个不带尾换行的私有变体。缩进、sort_keys 与调用方原实现一致。
# 函数用途: 以仅本人可读写的权限原子替换一个 JSON 文件，且不加尾换行（自取锁）。
def write_private_json_file_atomic_no_newline(
    path: Path, payload: object, *, sort_keys: bool = True, durable: bool = False, commit_barrier=None,
) -> None:
    options = {"durable": durable, "commit_barrier": commit_barrier} if durable else {}
    with _locked_json_path(path):
        write_private_json_file_atomic_no_newline_unlocked(path, payload, sort_keys=sort_keys, **options)


# LLM: 无尾换行私有 JSON 的规范序列化。内容去重（gateway_parts/io.update_json_file_atomic）必须用
#   同一函数把 updater 结果转成文本、再与磁盘原文逐字比较：比较文本与落盘文本同源，任何一边
#   单独改 json.dumps 参数都会让“跳过”与“写入”的字节语义分叉（mc4-501 的教训）。
# 函数用途: 把 JSON 载荷序列化为无尾换行私有写入原语将落盘的精确文本。
def serialize_private_json_no_newline(payload: object, *, sort_keys: bool = True) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=sort_keys)


# 函数用途: 终态那一行记的是这次请求结束的时间，归档按它排队；其他记录记写入时间，返回 None。
def _kept_payload_mtime_ns(family_name: str, payload: object) -> int | None:
    if family_name != "gateway_request_terminal" or not isinstance(payload, dict):
        return None
    completed_at = payload.get("completed_at")
    if type(completed_at) not in (int, float) or not math.isfinite(completed_at) or completed_at <= 0:
        return None
    return int(completed_at * 1_000_000_000)


@contextmanager
def observe_json_commit(path: Path):
    """只为同一步要立即读回的私有散件留一份实际写入的文本，不替代读改写的原锁。"""
    step_looks.remember_record(observe_json_commit, path, True)
    try:
        yield
    finally:
        step_looks.forget_records(observe_json_commit)


def verified_json_commit(path: Path) -> tuple[tuple[int, ...], str] | None:
    prior = step_looks.known_record(verified_json_commit, path)
    if prior is None:
        return None
    stamp, text = prior
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 原件已被打包或删除，按原读取协议重新确认
        return None
    if stat.S_ISREG(info.st_mode) and cache_stat_signature(info) == stamp:
        return stamp, text
    return None


# LLM: 调用方须持原JSON锁；C固定preview可显式一次replace，False保旧重试及keyword形状，原deadline/codec/权限/清理不变。
# 函数用途: 原子替换无尾换行私有JSON，固定C事务失败不sleep或重投；普通调用仍保原策略。
def write_private_json_file_atomic_no_newline_unlocked(
    path: Path, payload: object, *, sort_keys: bool = True, deadline: float | None = None,
    replace_once: bool = False, durable: bool = False, commit_barrier=None,
) -> None:
    check_io_deadline(deadline)
    kept = _kept_files()
    ref = kept.active_ref(path)
    if ref is not None:
        data = _encode_text(serialize_private_json_no_newline(payload, sort_keys=sort_keys))
        check_io_deadline(deadline)
        wait_ms = None if deadline is None else max(0, int((deadline - time.monotonic()) * 1000))
        kept.write(path, data, mtime_ns=_kept_payload_mtime_ns(ref.family.name, payload), durable=durable, wait_ms=wait_ms)
        if durable and commit_barrier is not None:
            commit_barrier(path)
        return
    content = serialize_private_json_no_newline(payload, sort_keys=sort_keys)
    check_io_deadline(deadline)
    observe = (os.name == "posix" and not durable and deadline is None and not replace_once
               and step_looks.known_record(observe_json_commit, path))
    _publish_private_bytes(path, _encode_text(content), durable=durable, deadline=deadline, replace_once=replace_once,
                           ensure_parent=ensure_durable_private_dir if durable else ensure_private_dir,
                           observe=content if observe else None)
    if durable and commit_barrier is not None:
        commit_barrier(path)


# LLM: JSON 对象格式（indent=2、可选 sort_keys、尾换行、父目录自动创建），权限走私有：
# 函数用途: 以仅本人可读写的权限写一个 JSON 对象文件（父目录自动创建，带尾换行）。
def write_private_json_object(path: Path, payload: dict[str, object], *, sort_keys: bool = True) -> None:
    write_private_text_file_atomic(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n",
    )


# LLM: JSONL 整文件替换（每行一条、ensure_ascii=False、可选 sort_keys、尾换行）。
# 函数用途: 以仅本人可读写的权限原子替换一个 JSONL 文件（自取锁）。
def write_private_jsonl_records(path: Path, records: list[dict[str, object]], *, sort_keys: bool = True) -> None:
    content = "\n".join(json.dumps(record, ensure_ascii=False, sort_keys=sort_keys) for record in records)
    write_private_text_file_atomic(path, (content + "\n") if content else "")


# LLM: 追加无法原子替换整文件；这里只保证私有：目录 0700、新文件出生 0600、已有文件先收紧再追加，
#   锁沿用 locked_json_path；可选展示谓词在取得原锁后复核，不保存或序列化。
# 函数用途: 私有追加文本；展示已失效或资源预算过期不新追加，普通调用保留原字节和锁语义。
# LLM: 可选blocking只透传原锁，默认True和字节/权限不变；C锁忙异常不能当成未需要的写。
# 函数用途: 让原私有写者可立即拒绝争用，仍使用同一序列化和原子落盘。
def append_private_text(path: Path, content: str, *, still_current: Callable[[], bool] | None = None, blocking: bool = True, deadline: float | None = None) -> None:
    check_io_deadline(deadline)
    with _locked_json_path(path, blocking=blocking):
        check_io_deadline(deadline)
        if still_current is not None and not still_current():
            return
        check_io_deadline(deadline)
        append_private_text_unlocked(path, content, deadline=deadline)


# LLM: 调用方须已持原JSON双层锁；仅承接原append锁内权限与末写，不取锁、不增加目录或source，C由原活window消费。
# 函数用途: 在已有锁内按原0600收紧规则追加文本，保留原deadline与失败字节边界。
def append_private_text_unlocked(path: Path, content: str, *, deadline: float | None = None) -> None:
    _append_private_unlocked(path, content, deadline=deadline, newline=None)


# 函数用途: 锁内私有追加的共用叶；newline="" 时按 content 的 UTF-8 字节原样落盘（不做平台换行转换）。
def _append_private_unlocked(path: Path, content: str, *, deadline: float | None, newline: str | None,
                             verify: Callable[[int, os.stat_result], None] | None = None) -> None:
    mode = os.O_WRONLY if verify is None else os.O_RDWR
    descriptor = open_private_regular(path, mode | os.O_APPEND | os.O_CREAT)
    try:
        info = os.fstat(descriptor) if verify is not None or _FCHMOD is not None else None
        if os.name == "nt":
            _tighten_private_file(path)
        elif _FCHMOD is not None and stat.S_IMODE(info.st_mode) & 0o077:
            try:
                _FCHMOD(descriptor, 0o600)
            except OSError:  # keep: append still proceeds when existing owner cannot fchmod
                pass
        check_io_deadline(deadline)
        data = _encode_text(content, newline=newline)
        check_io_deadline(deadline)
        _write_all_bytes(descriptor, data)
        if verify is not None:
            verify(descriptor, info)
    finally:
        os.close(descriptor)


def appended_file_stat(path: Path, opened: os.stat_result) -> os.stat_result:
    """写后确认名字仍指向追加句柄，避免将新占用同名的文件误记为已提交。"""
    current = path.lstat()
    if current.st_nlink != 1 or not os.path.samestat(opened, current):
        raise NoFollowPathError(f"已追加但账本路径已变更，提交未确认，请核对原件：{path}")
    return current


# LLM: 仅将原JSONL编码交给已有锁内append叶，调用方已准备父目录/原锁；不改sort_keys、尾换行或原异常。
# 直接追加时顺带返回尾部检查用过的写前文件信息。新建、封尾和通用写口没有这份证明。
def append_private_jsonl_records_unlocked(
    path: Path, records: list[dict[str, object]], *, sort_keys: bool = True, deadline: float | None = None,
    verify: Callable[[int, os.stat_result], None] | None = None,
) -> os.stat_result | None:
    if not records:
        return None
    check_io_deadline(deadline)
    blob = "".join(json.dumps(record, ensure_ascii=False, sort_keys=sort_keys) + "\n" for record in records)
    check_io_deadline(deadline)
    # 验证和追加共用同一描述符；只有缺席或半行才进入封尾流程。
    if os.name != "nt":
        try:
            descriptor = open_private_regular(path, os.O_RDWR | os.O_APPEND)
        except FileNotFoundError:  # absent: 通用追加入口负责首次创建。
            descriptor = -1
        if descriptor >= 0:
            try:
                info = os.fstat(descriptor)
                size = int(info.st_size)
                if not size or os.pread(descriptor, 1, size - 1) == b"\n":
                    if stat.S_IMODE(info.st_mode) & 0o077:
                        os.fchmod(descriptor, 0o600)
                    data = _encode_text(blob, newline="")
                    check_io_deadline(deadline)
                    _write_all_bytes(descriptor, data)
                    if verify is not None:
                        verify(descriptor, info)
                    return info
            finally:
                os.close(descriptor)
    seal_private_jsonl_tail_unlocked(path)
    # 按大小/长度记行定位的调用方（如调度历史索引）要求物理字节与 UTF-8 长度一致；Windows 文本模式会把 LF 写成 CRLF。
    _append_private_unlocked(path, blob, deadline=deadline, newline="", verify=verify)
    return None


# LLM: 调用方持原锁；缺失/链接不动，其余打开错误原样上抛；完整对象补LF，半行先0600留档再截回末个LF刷盘。
# 函数用途: 与 store_messages._seal_torn_jsonl_tail 同算法封住崩溃残尾；按大小预记偏移的调用方须先封再量。
def seal_private_jsonl_tail_unlocked(path: Path, *, before_repair: Callable[[int, Path | None, int], None] | None = None) -> str:
    try:
        handle = os.fdopen(open_private_regular(path, os.O_RDWR | _O_NOFOLLOW), "r+b", buffering=0)
    except FileNotFoundError:  # absent: 首次追加还没有正文，无需检查残尾。
        return ""
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EINVAL} and path.is_symlink():
            return ""
        raise
    with handle:
        size = os.fstat(handle.fileno()).st_size
        handle.seek(max(size - 1, 0))
        if not size or handle.read(1) == b"\n":
            return ""
        end = complete_jsonl_end(handle, size)
        handle.seek(end)
        tail = handle.read(size - end)
        try:
            completed = isinstance(json.loads(tail.decode("utf-8")), dict)
        except (ValueError, UnicodeError, RecursionError):
            completed = False
        if completed:
            if before_repair is not None:
                before_repair(size + 1, None, 0)
            handle.seek(size)
            handle.write(b"\n")
        else:
            sidecar = path.with_name(f".{path.name}.torn-{time.time_ns() // 1_000_000}")
            if before_repair is not None:
                before_repair(end, sidecar, len(tail))
            with os.fdopen(open_private_regular(sidecar, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as kept:
                kept.write(tail)
                kept.flush()
                os.fsync(kept.fileno())
            handle.truncate(end)
        os.fsync(handle.fileno())
    return "completed" if completed else "quarantined"


# LLM: 原锁只取一次，锁内共用JSONL封口/追加叶；格式、权限、blocking和deadline保持，不改变任意文本追加。
# 函数用途: 私有追加原JSONL；显式deadline与blocking沿同一锁到末写，空批仍不操作。
# LLM: 可选blocking只透传原锁，默认True和字节/权限不变；C锁忙异常不能当成未需要的写。
# 函数用途: 让原私有写者可立即拒绝争用，仍使用同一序列化和原子落盘。
def append_private_jsonl_records(path: Path, records: list[dict[str, object]], *, sort_keys: bool = True, blocking: bool = True, deadline: float | None = None) -> None:
    if not records:
        return
    check_io_deadline(deadline)
    options = {} if deadline is None else {"deadline": deadline}
    with _locked_json_path(path, blocking=blocking):
        append_private_jsonl_records_unlocked(path, records, sort_keys=sort_keys, **options)


def append_private_jsonl_capped(
    path: Path, record: dict[str, object], *, max_records: int, segmented: bool = False,
    admit: Callable[[dict[Path, int | None]], object] | None = None,
    write_commit: Callable[[Callable[[], object]], object] | None = None,
    deadline: float | None = None,
) -> None:
    """在原路径锁内预留物理峰值，再提交同一份分段计划。调用方先持有适用的 owner 配额锁。"""
    check_io_deadline(deadline)
    if write_commit is None:
        ensure_private_dir(path.parent)
    else:
        write_commit(lambda: ensure_private_dir(path.parent))
    options = {} if write_commit is None else {"birth_commit": write_commit}
    if deadline is not None:
        options["deadline_s"] = deadline
    with _locked_json_path(path, **options):
        check_io_deadline(deadline)
        _append_jsonl_capped_unlocked(path, record, max_records=max_records,
                                      segmented=segmented, admit=admit, write_commit=write_commit)


def _capped_sidecar(path: Path, name: str) -> Path:
    return path.with_name(f".{path.name}.capped-{name}")


def _capped_info(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "capped JSONL path must be a regular file")
    return info


def _capped_identity(info):
    return (info.st_dev, info.st_ino) if info is not None else None


@contextmanager
def _open_capped_file(path: Path, info, *, append: bool = False):
    flags = os.O_RDWR | os.O_APPEND if append else os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "r+b" if append else "rb") as handle:
        seen = os.fstat(handle.fileno())
        if not stat.S_ISREG(seen.st_mode) or _capped_identity(seen) != _capped_identity(info):
            raise OSError(errno.EAGAIN, "capped JSONL file identity changed")
        yield handle


@dataclass(frozen=True, slots=True)
class _CappedState:
    cap: int
    active: tuple[int, int]
    previous: tuple[int, int]
    committed_size: int
    active_count: int


def _read_capped_state(marker: Path, info) -> _CappedState:
    with _open_capped_file(marker, info) as handle:
        values = json.loads(handle.read(512))
    if (not isinstance(values, list) or len(values) != 7
            or any(type(item) is not int or item < 0 for item in values) or not values[0]):
        raise ValueError("invalid capped JSONL state")
    cap, device, inode, previous_device, previous_inode, size, count = values
    active, previous = (device, inode), (previous_device, previous_inode)
    if count > min(cap, size) or active == previous:
        raise ValueError("invalid capped JSONL count or segment identity")
    return _CappedState(cap, active, previous, size, count)


def _read_capped_jsonl_segments(path: Path):
    marker = _capped_sidecar(path, "state")
    previous = _capped_sidecar(path, "previous")
    for _ in range(4):
        state = _capped_info(marker)
        if state is None:
            return None
        active, prior = _capped_info(path), _capped_info(previous)
        if active is None:
            return (), 0
        try:
            committed = _read_capped_state(marker, state)
            known_active = _capped_identity(active) == committed.active and active.st_size >= committed.committed_size
            active_size = committed.committed_size if known_active else active.st_size
            snapshots = [(path, active, active_size)]
            if known_active and prior is not None and _capped_identity(prior) == committed.previous:
                snapshots.insert(0, (previous, prior, prior.st_size))
            lines = []
            for segment, info, size in snapshots:
                with _open_capped_file(segment, info) as handle:
                    data = handle.read(size)
                # 仅消费完整 LF 记录。并发追加或崩溃残尾都不会被误读成已提交对象。
                data = data[:data.rfind(b"\n") + 1]
                lines.extend(jsonl_lines(data.decode("utf-8")))
        except UnicodeDecodeError:
            raise
        except (ValueError, TypeError) as exc:
            raise OSError(errno.EINVAL, "invalid capped JSONL state") from exc
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.EAGAIN):
                raise
            continue
        current = (_capped_identity(_capped_info(item)) for item in (marker, path, previous))
        if tuple(current) == tuple(map(_capped_identity, (state, active, prior))):
            return lines, committed.cap
    raise BlockingIOError(errno.EAGAIN, "capped JSONL rotated while reading")


def read_capped_jsonl_snapshot_bytes_unlocked(path: Path) -> bytes:
    """调用者持原路径锁。旧单叶保留原始字节，分段提供可独立恢复的完整逻辑快照。"""
    snapshot = _read_capped_jsonl_segments(path)
    if snapshot is None:
        info = _capped_info(path)
        if info is None:
            raise FileNotFoundError(path)
        with _open_capped_file(path, info) as handle:
            return handle.read()
    lines, cap = snapshot
    return "".join(line + "\n" for line in (lines[-cap:] if cap else lines)).encode("utf-8")


def restore_private_capped_jsonl_snapshot_unlocked(path: Path, content: bytes | None) -> None:
    """调用者持原路径锁。发布一个可独立读取的单叶并移除先前分段，适合备份恢复。"""
    if content is None:
        path.unlink(missing_ok=True)
    else:
        write_private_text_file_atomic_unlocked(
            path, content.decode("utf-8", "surrogateescape"), preserve_bytes=True,
        )
    marker = _capped_sidecar(path, "state")
    for name in ("previous", "next", "link"):
        _capped_sidecar(path, name).unlink(missing_ok=True)
    _capped_sidecar(marker, "next").unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    if path.parent.is_dir():
        _sync_parent_directory(path)


def _inspect_legacy_capped_active(path: Path, info):
    with _open_capped_file(path, info) as handle:
        data = handle.read()
    lines = data.split(b"\n")
    good = []
    for line in lines:
        try:
            value = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeError, RecursionError):
            continue
        if isinstance(value, dict):
            good.append(value)
    clean = not lines[-1] and len(good) == len(lines) - 1
    return len(good), None if clean else good


def _append_jsonl_capped_unlocked(
    path: Path, record, *, max_records: int, segmented: bool,
    admit=None, write_commit=None,
) -> None:
    marker = _capped_sidecar(path, "state")
    if not segmented or max_records <= 0:
        if admit is not None or write_commit is not None:
            raise ValueError("admitted capped JSONL requires a positive segmented retention limit")
        records = read_jsonl_objects_report(path).records + [record]
        records = records[-max_records:] if max_records > 0 else records
        write_private_text_file_atomic_unlocked(path, "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records))
        if marker.exists():
            _unlink_tmp_file(marker)
            _unlink_tmp_file(_capped_sidecar(path, "previous"))
        return
    _append_segmented_capped_unlocked(path, record, max_records=max_records,
                                      admit=admit, write_commit=write_commit)


def _stage_capped_file(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
        _ensure_private_stage_mode(handle.fileno(), path)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _replace_capped_file(stage: Path, target: Path, *, keep_mode: bool, replace_once: bool) -> None:
    _replace_with_retry(stage, target, keep_mode=keep_mode, replace_once=replace_once)
    _sync_parent_directory(target)


def _encode_capped_state(state: _CappedState) -> bytes:
    # 先预留确定字节数，再创建可能占用新 inode 的 staging 文件。
    fields = (state.cap, *state.active, *state.previous, state.committed_size, state.active_count)
    return ("[" + ",".join(f"{field:20d}" for field in fields) + "]").encode("ascii")


_CAPPED_STATE_BYTES = len(_encode_capped_state(_CappedState(0, (0, 0), (0, 0), 0, 0)))


def _publish_capped_state(marker: Path, state: _CappedState, *, replace_once: bool = False) -> None:
    stage = _capped_sidecar(marker, "next")
    _stage_capped_file(stage, _encode_capped_state(state))
    _replace_capped_file(stage, marker, keep_mode=False, replace_once=replace_once)


def _append_segmented_capped_unlocked(path: Path, record, *, max_records: int, admit, write_commit):
    previous = _capped_sidecar(path, "previous")
    pending = _capped_sidecar(path, "next")
    link = _capped_sidecar(path, "link")  # 清理旧版轮转可能遗留的 staging 链接。
    marker = _capped_sidecar(path, "state")
    state_pending = _capped_sidecar(marker, "next")
    marker_size = _CAPPED_STATE_BYTES
    if max_records >= 10**20:
        marker_size = len(_encode_capped_state(_CappedState(max_records, (0, 0), (0, 0), 0, 0)))
    infos = {target: _capped_info(target) for target in (path, previous, pending, link, marker, state_pending)}
    physical = {target: info.st_size if info is not None else None for target, info in infos.items()}
    peak = physical.copy()
    peak_bytes = sum(size or 0 for size in peak.values())
    operations = []
    replace_once = write_commit is not None

    def project(target, size):
        nonlocal peak, peak_bytes
        physical[target] = size
        total = sum(n or 0 for n in physical.values())
        if total > peak_bytes:
            peak, peak_bytes = physical.copy(), total

    def unlink(target):
        if physical[target] is not None:
            operations.append(lambda: target.unlink(missing_ok=True))
            project(target, None)

    def stage(payload):
        operations.append(lambda: _stage_capped_file(pending, payload))
        project(pending, len(payload))

    def publish_state(make_state):
        def publish():
            state = make_state()
            if replace_once:
                _publish_capped_state(marker, state, replace_once=True)
            else:
                _publish_capped_state(marker, state)

        operations.append(publish)
        project(state_pending, marker_size)
        # rename 移动临时文件而非复制。接下来的投影同时反映两条路径变化。
        physical[state_pending] = None
        project(marker, marker_size)

    def publish_active():
        operations.append(lambda: _replace_capped_file(
            pending, path, keep_mode=False, replace_once=replace_once,
        ))
        size = physical[pending]
        physical[pending] = None
        project(path, size)

    def staged_state(size, count, prior_id):
        return lambda: _CappedState(max_records, _capped_identity(pending.lstat()), prior_id, size, count)

    blob = _encode_text(json.dumps(record, ensure_ascii=False) + "\n", newline="")
    for scratch in (pending, link, state_pending):
        unlink(scratch)
    info, prior, marker_info = infos[path], infos[previous], infos[marker]
    active_id, prior_id = _capped_identity(info), _capped_identity(prior)
    state = _read_capped_state(marker, marker_info) if marker_info is not None and info is not None else None

    if info is None:
        unlink(previous)
        unlink(marker)
        stage(blob)
        publish_state(staged_state(len(blob), 1, (0, 0)))
        publish_active()
    else:
        linked = (active_id == prior_id) + (active_id == _capped_identity(infos[link]))
        if info.st_nlink != 1 + linked:
            raise OSError(errno.EINVAL, "capped JSONL active file has an unexpected hard link")
        if hasattr(os, "fchmod") and stat.S_IMODE(info.st_mode) != 0o600:
            def tighten():
                with _open_capped_file(path, info) as handle:
                    os.fchmod(handle.fileno(), 0o600)
            operations.append(tighten)

        known = state is not None and state.active == active_id and info.st_size >= state.committed_size
        committed_size = state.committed_size if known else info.st_size
        count, repair = (state.active_count, None) if known else _inspect_legacy_capped_active(path, info)
        if known and info.st_size > committed_size:
            def truncate():
                with _open_capped_file(path, info, append=True) as handle:
                    handle.truncate(committed_size)
                    handle.flush()
                    os.fsync(handle.fileno())
            operations.append(truncate)
            project(path, committed_size)
        if repair is not None or (state is not None and state.cap != max_records):
            rows = read_jsonl_objects_report(path).records if state is not None else repair
            rows = (rows + [record])[-max_records:]
            payload = _encode_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in rows), newline="")
            stage(payload)
            publish_active()
            cleaned = _CappedState(max_records, (0, 0), (0, 0), len(payload), len(rows))
            publish_state(lambda: _CappedState(
                cleaned.cap, _capped_identity(path.lstat()), cleaned.previous, cleaned.committed_size, cleaned.active_count,
            ))
            unlink(previous)
        elif count < max_records and active_id != prior_id:
            before_append = _CappedState(max_records, active_id, state.previous if known else (0, 0), committed_size, count)
            if not known:
                publish_state(lambda: before_append)

            def append():
                with _open_capped_file(path, info, append=True) as handle:
                    handle.write(blob)
                    handle.flush()
                    os.fsync(handle.fileno())
            operations.append(append)
            project(path, committed_size + len(blob))
            publish_state(lambda: _CappedState(
                max_records, active_id, before_append.previous, committed_size + len(blob), count + 1,
            ))
        else:
            stage(blob)
            if active_id != prior_id:
                # 活跃段已足够覆盖 N。先退役旧前段，避免让旧前段和新硬链接同时计费。
                unlink(previous)

                def link_active():
                    os.link(path, previous, follow_symlinks=False)
                    if _capped_identity(_capped_info(previous)) != active_id:
                        raise OSError(errno.EAGAIN, "capped JSONL rotation identity changed")
                operations.append(link_active)
                project(previous, committed_size)
            publish_state(staged_state(len(blob), 1, active_id))
            publish_active()

    if admit is not None:
        admit(peak)
    # 同一个原路径锁包住预算计算和提交。全局写窗口只覆盖阶段末写，预算检查在窗口外。
    for operation in operations:
        if write_commit is None:
            operation()
        else:
            write_commit(operation)


# LLM: 只收紧不放松：比 0600 宽（group/other 任一位）才 chmod；失败只放弃收紧，不抛给调用方。
# 函数用途: 把已存在文件的权限收紧到仅本人可读写。
def _tighten_private_file(path: Path) -> None:
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            os.chmod(path, 0o600)
    except OSError:
        return


def _is_case_insensitive_device(dev: int, parent_str: str) -> bool:
    cached = _CASE_INSENSITIVE_DEVS.get(dev)
    if cached is not None:
        return cached
    insensitive = False
    if _PC_CASE_SENSITIVE is not None:
        try:
            insensitive = os.pathconf(parent_str, _PC_CASE_SENSITIVE) == 0
        except OSError:  # absent: filesystems without PC_CASE_SENSITIVE pathconf treat POSIX names as exact
            insensitive = False
    _CASE_INSENSITIVE_DEVS[dev] = insensitive
    return insensitive


# LLM: common与Gateway共用此唯一工厂；返回包装的强引用必须保留至等待和临界区全部结束。
# 函数用途: 取得同一规范路径可弱缓存的线程锁句柄。
def path_thread_lock(path: Path) -> _PathLock:
    observed = os.path.abspath(os.fspath(path))
    key = _path_lock_key(path)
    guard, locks, _roots = _PATH_LOCK_SHARDS[hash(key) % _PATH_LOCK_SHARD_COUNT]
    with guard:
        handle = locks.get(key)
        if handle is None:
            handle = _PathLock(observed)
            locks[key] = handle
        return handle


def _is_kept_gateway_lock_only_path(path: Path) -> bool:
    parts = path.parts
    if len(parts) < 3 or parts[-2] not in ("turn_transitions", "terminal_replays"):
        return False
    return _kept_files().is_enabled(Path(*parts[:-2]), scope="gateway")


def _path_lock_key(path: Path) -> tuple[int, int, str] | str:
    if _kept_files().will_use_kept(path) or _is_kept_gateway_lock_only_path(path):
        return os.path.abspath(os.fspath(path))
    # 保留 Windows 实际大小写/挂载点及非常规路径的原解析；文件夹存在时用 (父目录 dev, ino, 文件名) 而不做 realpath。
    if os.name == "nt" or path.name in ("", ".", ".."):
        return str(path.resolve())
    abs_str = os.path.abspath(os.fspath(path))
    parent_str, leaf_name = os.path.split(abs_str)
    if not leaf_name or leaf_name in (".", ".."):
        return str(path.resolve())
    try:
        # 同一步里往同一个文件夹连着写几次，文件夹是哪一个只认一次；真有人把它换掉，跨进程的文件锁照样互斥。
        parent = step_looks.file_look(parent_str, _path_lock_key, lambda: step_looks.entry(parent_str))
        if parent is None or stat.S_ISLNK(parent.st_mode):
            parent = os.stat(parent_str)
    except OSError:
        return str(path.resolve())
    if not stat.S_ISDIR(parent.st_mode):
        return str(path.resolve())
    dev, ino = int(parent.st_dev), int(parent.st_ino)
    normalized_leaf = leaf_name.casefold() if _is_case_insensitive_device(dev, parent_str) else leaf_name
    return (dev, ino, normalized_leaf)


def _root_matches(canonical: str, identity: tuple[int, int], observed: str | None = None) -> bool:
    if canonical == observed:
        return True  # 已按同一路径取得目录身份。
    try:
        current = os.lstat(canonical)
    except OSError:
        return False
    return stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == identity


_path_lock = path_thread_lock


# LLM: 默认仍等待原双层锁；blocking=False 任一层繁忙即失败，调用方不能因此绕开原子读改写。
# LLM: birth_commit只包原lock FD open/create/chmod，等待/身份核验/close仍门外，默认None原链不变。
# 函数用途: 取得原双层锁，可将每次准确FD出生交给当前C末门。
@contextmanager
def locked_json_path(path: Path, *, blocking: bool = True, birth_commit: Callable | None = None, category=None,
                     deadline_s: float | None = None, on_file_busy: Callable | None = None):
    """公开的"线程锁 + fcntl.flock(LOCK_EX)"双层临界区(与 io/jsonl.py 同手法)。

    供需要把 读-改-写 整段做成原子的调用方使用:
    进入即对 path 的 per-path 线程锁 + 同名 .lock 文件的 OS 排他锁双重持有,
    退出释放。临界区内落盘请用 write_json_file_atomic_unlocked(锁已持有)。
    提供 deadline_s 时，两层锁共用同一个绝对单调时钟截止点，优先于 blocking。
    提供 on_file_busy 时，持线程锁后先非阻塞试文件锁；文件锁被别的描述符占着才进入 on_file_busy() 返回的上下文，
    再按 blocking/deadline_s 等文件锁。"""

    options = {} if birth_commit is None else {"birth_commit": birth_commit}
    if category is not None:
        options["category"] = category
    if deadline_s is not None:
        options["deadline_s"] = deadline_s
    if on_file_busy is not None:
        options["on_file_busy"] = on_file_busy
    with _locked_json_path(path, blocking=blocking, **options):
        yield


def directory_identity(root: Path, parts: tuple[str, ...]) -> tuple[int, int]:
    """逐段打开现有目录并读取设备和 inode。"""
    descriptor = open_directory_beneath(root, parts, require_dir_fd=True)
    try:
        info = os.fstat(descriptor)
        return info.st_dev, info.st_ino
    finally:
        os.close(descriptor)


@contextmanager
def locked_rooted_json_path(root: Path, parts: tuple[str, ...]) -> Iterator[None]:
    """使用既有 JSON 记录锁，需要时创建私有父目录。"""
    parent_parts = parts[:-1]
    ensure_private_dir(root)
    ensure_private_dir(root.joinpath(*parent_parts), canonical_root=root)
    before = directory_identity(root, parent_parts)
    with locked_json_path(root.joinpath(*parts)):
        if directory_identity(root, parent_parts) != before:
            raise NoFollowPathError("JSON 记录加锁期间父目录身份发生变化")
        yield


# LLM: 持有 _PathLock 强引用到释放，非阻塞失败不能释放别人的锁；文件锁失败也必须释放已取得的线程锁。
# LLM: 可选birth_commit沿原链透传，不缓存callback，也不把线程锁/flock等待搬进Root。
# 函数用途: 按原顺序取线程/OS锁，全部退出归还，FD出生可固定委托。
_LOCK_ORDER_ENTRY_POINTS: tuple = ()


def _lock_order_entry_points():
    # concurrency 的公开入口也链接回本模块。首次取锁时再绑定，之后避免热路径导入。
    global _LOCK_ORDER_ENTRY_POINTS
    if not _LOCK_ORDER_ENTRY_POINTS:
        from ..concurrency.lock_order import (
            category_for_path,
            lock_wait_start,
            ordered_lock,
            record_lock_timing,
        )

        _LOCK_ORDER_ENTRY_POINTS = (category_for_path, ordered_lock, lock_wait_start, record_lock_timing)
    return _LOCK_ORDER_ENTRY_POINTS


@contextmanager
def _locked_json_path(path: Path, *, blocking: bool = True, birth_commit: Callable | None = None, category=None,
                      deadline_s: float | None = None, on_file_busy: Callable | None = None):
    if _kept_files().owns_write(path):
        with _kept_files().locked_path_scope(path):
            yield
        return
    category_for_path, ordered_lock, _, _ = _lock_order_entry_points()
    handle = path_thread_lock(path)  # 保持包装强引用直到临界区结束。
    level = category_for_path(path, category)
    lock_options = {} if deadline_s is None else {"deadline_s": deadline_s}
    with ordered_lock(level, handle.lock, blocking=blocking, observed_path=path, **lock_options) as acquired:
        if not acquired:
            reason = "共享文件线程锁繁忙" if deadline_s is None else "共享文件线程锁取锁超时"
            raise BlockingIOError(reason)
        if _kept_files().active_ref(path) is not None or _is_kept_gateway_lock_only_path(path):
            with _kept_files().locked_path_scope(path):
                yield
            return
        options = {} if birth_commit is None else {"birth_commit": birth_commit}
        if level is not None:
            options["category"] = level
        if on_file_busy is not None:
            with _file_lock_after_busy_hook(path, blocking, options, deadline_s, on_file_busy):
                yield
            return
        if deadline_s is not None:
            options["deadline_s"] = deadline_s
        with _locked_file_path(path, blocking=blocking, **options):
            yield


# LLM: 锁文件必须与数据文件同口径私有：文件 0600、不跟随符号链接，缺失目录按 0700 新建、已存在的目录
#   一律不动（lkp 2026-10-03 修正，与上下文快照的符号链接口径一致）；原来用 Path.open("a+")+mkdir
#   会按 umask 落成 0644/0755，同机他用户能打开并 flock(LOCK_EX) 卡住宿主写入（be 2026-10-03 实测 2158 个 0644）。
#   改成经 open_private_lock_beneath 拿 fd 再 flock；只 flock、不写内容；保留 blocking=False（同一 OS 锁的 LOCK_NB）
#   与进程内线程锁层。已存在的 0644 锁在打开时无条件收紧到 0600（自愈存量），只做在我们已知的锁路径上。
# LLM: 锁文件可能被孤儿清理器删除或替换（gateway 请求锁 sidecar）：拿锁后核对 fd 与锁路径的
#   (st_dev, st_ino) 一致；不一致说明名字已换或已删——在旧 inode 上持锁不再是互斥保证（阻塞迟到者场景），
#   close 后重开重试；超上限按锁竞争失败（BlockingIOError），与既有线程锁失败语义一致。
_JSON_LOCK_IDENTITY_RETRY_COUNT = 5


# LLM: birth_commit只供原FD出生叶，所有flock等待与finally回收仍在原调用层。
# 函数用途: 在原同名锁文件上获取排他权，忙碌或异常时回收同一FD。
# LLM: 调用方已持本路径线程锁。先非阻塞试文件锁，无争用即返回、不触发钩子；文件锁被别的描述符占着（别的进程，
#   或本进程读者的共享锁）才进入 on_file_busy() 给出的上下文（如写者闸门），再按原 blocking/deadline_s 等文件锁。
#   退出按进入的逆序释放：先文件锁，后钩子上下文。
# 函数用途: 文件锁有争用时先进入调用方的排队上下文再等文件锁。
@contextmanager
def _file_lock_after_busy_hook(path: Path, blocking: bool, options: dict, deadline_s: float | None,
                               on_file_busy: Callable):
    with ExitStack() as locks:
        try:
            locks.enter_context(_locked_file_path(path, blocking=False, **options))
        except BlockingIOError:
            locks.enter_context(on_file_busy())
            waiting = dict(options) if deadline_s is None else {**options, "deadline_s": deadline_s}
            locks.enter_context(_locked_file_path(path, blocking=blocking, **waiting))
        yield


@contextmanager
def shared_json_file_lock(path: Path, *, blocking: bool = True, category=None, deadline_s: float | None = None):
    """共享同一个已核验 inode，保留原排他写者的文件屏障。"""
    from ..concurrency.lock_order import check_order, note_acquired, note_released

    lock_identity = object()
    lock_id = id(lock_identity)
    try_acquire = not blocking and deadline_s is None
    check_order(category, lock_id, try_acquire=try_acquire)
    with _locked_file_path(path, blocking=blocking, category=category, deadline_s=deadline_s, shared=True):
        note_acquired(category, lock_id, try_acquire=try_acquire)
        try:
            yield
        finally:
            note_released(lock_id)


@contextmanager
def _locked_file_path(path: Path, *, blocking: bool = True, birth_commit: Callable | None = None,
                      deadline_s: float | None = None, category=None, shared: bool = False):
    options = {} if birth_commit is None else {"birth_commit": birth_commit}
    if deadline_s is not None:
        options["deadline_s"] = deadline_s
    _, _, lock_wait_start, record_lock_timing = _lock_order_entry_points()
    started_at = lock_wait_start("file")
    acquired_at = None
    try:
        if shared:
            options["shared"] = True
        token = mark_wait("json.file", category, path, context_manager=True)
        try:
            descriptor = _acquire_verified_lock_descriptor(path, blocking=blocking, **options)
        finally:
            restore_wait(token)
        acquired_at = time.monotonic_ns() if started_at is not None else None
        try:
            yield descriptor
        finally:
            try:
                _funlock_descriptor(descriptor)
            finally:
                os.close(descriptor)
    finally:
        record_lock_timing(category, "file", started_at, acquired_at)


@contextmanager
def terminal_json_path(path: Path, *, blocking: bool = True, retire_empty_lock: bool = False):
    """终态提交后显式申请清除 sidecar；实际脱链是退出前最后一个受保护动作。"""
    category_for_path, ordered_lock, _, _ = _lock_order_entry_points()
    handle = path_thread_lock(path)
    requested = []
    level = category_for_path(path, None)
    with ordered_lock(level, handle.lock, blocking=blocking, observed_path=path) as acquired:
        if not acquired:
            raise BlockingIOError("共享文件线程锁繁忙")
        if _kept_files().active_ref(path) is not None or _is_kept_gateway_lock_only_path(path):
            with _kept_files().locked_path_scope(path):
                yield lambda: requested.append(True)
                if requested:
                    lock_path = path.with_name(path.name + ".lock")
                    if os.path.lexists(lock_path) and not _kept_files().exists(path):
                        try:
                            with _private_parent(lock_path) as parent:
                                os.unlink(lock_path.name if parent is not None else lock_path, dir_fd=parent)
                        except FileNotFoundError:  # absent: legacy lock sidecar already removed
                            pass
            return
        with _locked_file_path(path, blocking=blocking, category=level) as descriptor:
            yield lambda: requested.append(True)
            if requested:
                lock_path = path.with_name(path.name + ".lock")
                with _private_parent(path) as parent:
                    if retire_empty_lock:
                        info = os.fstat(descriptor)
                        if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1:
                            return
                    else:
                        try:
                            os.stat(path.name if parent is not None else path, dir_fd=parent, follow_symlinks=False)
                        except FileNotFoundError:  # absent: 旧收尾合同仅在原件已移走后退役锁。
                            pass
                        else:
                            return
                    if _descriptor_matches_lock_path(descriptor, lock_path, directory_fd=parent):
                        os.unlink(lock_path.name if parent is not None else lock_path, dir_fd=parent)


# LLM: 取锁重试循环独立成函数（压平临界区的嵌套）：每轮"打开→取锁→核对身份"；身份不符说明锁文件
#   被清理器换掉，关闭后重开重试；取锁本身异常时关闭描述符再冒泡；超上限抛 BlockingIOError。
# LLM: 每轮重开都重新调用原birth_commit；不扩大原5次身份重试、不在callback内flock或校验。
# 函数用途: 在原最多五轮中取得同路径真实锁FD，出生来源每次重新核。
def _acquire_verified_lock_descriptor(path: Path, *, blocking: bool = True, birth_commit: Callable | None = None,
                                      deadline_s: float | None = None, shared: bool = False) -> int:
    lock_path = path.with_name(path.name + ".lock")
    attempts = 0
    flock = _flock_shared_descriptor if shared else _flock_descriptor
    while deadline_s is not None or attempts < _JSON_LOCK_IDENTITY_RETRY_COUNT:
        check_io_deadline(deadline_s)
        attempts += 1
        descriptor = (_open_private_lock_descriptor(lock_path) if birth_commit is None
                      else birth_commit(lambda: _open_private_lock_descriptor(lock_path)))
        try:
            if deadline_s is None:
                flock(descriptor, blocking=blocking)
            else:
                if shared:
                    _flock_until(descriptor, deadline_s, acquire=flock)
                else:
                    _flock_until(descriptor, deadline_s)
                check_io_deadline(deadline_s)
        except BaseException:
            os.close(descriptor)
            raise
        if _descriptor_matches_lock_path(descriptor, lock_path):
            return descriptor
        os.close(descriptor)
    raise BlockingIOError("锁文件身份反复变化，放弃取锁")


def _flock_until(descriptor: int, deadline_s: float, *, acquire=None) -> None:
    # 两层锁共用同一预算，文件锁从 1ms 退避至 16ms。
    delay_ms = 1
    acquire = acquire or _flock_descriptor
    while True:
        check_io_deadline(deadline_s)
        try:
            acquire(descriptor, blocking=False)
            return
        except BlockingIOError:
            remaining = deadline_s - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay_ms / 1000, remaining))
            delay_ms = min(delay_ms * 2, 16)


# 函数用途: 核对锁文件描述符与锁路径当前指向同一个 inode。
# LLM: 加锁方身份核对（json_io 侧）：比较描述符与锁路径的 (st_dev, st_ino)，只看 inode 身份，
#   不看 mtime/权限；路径缺失或不可 stat 一律视为不匹配（fail-closed），由调用方重开重试。
# 函数用途: 核对锁描述符与锁路径当前指向同一个 inode。
def _descriptor_matches_lock_path(descriptor: int, lock_path: Path, *, directory_fd: int | None = None) -> bool:
    if directory_fd is None and descriptor_is_at(descriptor, lock_path):
        return True
    try:
        fd_stat = os.fstat(descriptor)
        path_stat = (os.lstat(lock_path) if directory_fd is None
                     else os.stat(lock_path.name, dir_fd=directory_fd, follow_symlinks=False))
    except OSError:
        return False
    return (stat.S_ISREG(fd_stat.st_mode) and stat.S_ISREG(path_stat.st_mode)
            and fd_stat.st_nlink == path_stat.st_nlink == 1
            and (fd_stat.st_dev, fd_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino))


# LLM: 调用方给的是完整锁路径；这里把绝对路径拆成“已存在的最近祖先 + 其余缺失段”（与其余锁/目录调用点共用
#   nofollow_fs.split_existing_anchor），让缺失目录仍统一经 no-follow 原语创建（0700；已存在的目录一律不动）。
# 函数用途: 打开一个私有锁文件描述符，顺带把已存在的宽权限锁收紧到 0600。
def _open_private_lock_descriptor(lock_path: Path) -> int:
    return open_private_lock_at_path_tightened(lock_path)


# LLM: 不支持 OS 锁的平台沿原告警策略；支持时两种等待模式使用同一 flock，默认行为不变。
# 函数用途: 执行原排他文件锁操作，可选择立即报告锁竞争。
def _flock_exclusive(handle, *, blocking: bool = True) -> None:
    _flock_descriptor(handle.fileno(), blocking=blocking)


# LLM: 文件对象与裸FD复用同一跨平台解锁协议，不改变锁文件身份校验。
# 函数用途: 释放当前文件对象持有的OS锁。
def _flock_unlock(handle) -> None:
    _funlock_descriptor(handle.fileno())


# LLM: 与 _flock_exclusive 同一 OS 锁，只是作用于裸描述符（私有锁原语给的是 fd，不是文件对象）。
# LLM: Windows固定锁文件首字节；LK_NBLCK加有界睡眠循环实现真正阻塞，非阻塞只尝试一次。
# 函数用途: 在同一锁文件FD上取得POSIX或Windows排他锁。
def _flock_descriptor(descriptor: int, *, blocking: bool = True) -> None:
    if fcntl is not None:
        fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    elif msvcrt is not None:
        _windows_lock_descriptor(descriptor, blocking=blocking)
    else:
        from .file_lock_support import warn_file_lock_unavailable_once
        warn_file_lock_unavailable_once()


# LLM: 只读快照只需与写者互斥，读者之间共享同一锁文件；Windows/无OS锁平台沿原排他协议，解锁仍走 _funlock_descriptor。
# 函数用途: 在同一锁文件FD上取得POSIX共享锁。
def _flock_shared_descriptor(descriptor: int, *, blocking: bool = True) -> None:
    if fcntl is not None:
        fcntl.flock(descriptor, fcntl.LOCK_SH | (0 if blocking else fcntl.LOCK_NB))
    else:
        _flock_descriptor(descriptor, blocking=blocking)


# LLM: 并发 + 非阻塞模式下阻塞取锁会把调用方的“立即返回”语义变成挂起，故只在非阻塞失败时抛原竞争错误。
# LLM: Windows取锁/解锁均定位首字节，不依赖调用者当前文件位置。
# 函数用途: 释放同一FD上的跨平台排他锁。
def _funlock_descriptor(descriptor: int) -> None:
    if fcntl is not None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    elif msvcrt is not None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)


# LLM: 锁首字节可超过空文件EOF；仅竞争错误可等待，真实IO错误立即抛出，不写锁文件内容。
# 函数用途: 使用msvcrt取得Windows跨进程锁，保留blocking=False语义。
def _windows_lock_descriptor(descriptor: int, *, blocking: bool) -> None:
    import errno

    while True:
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            if not blocking:
                raise BlockingIOError(exc.errno, "共享文件OS锁繁忙") from exc
            time.sleep(0.01)


# LLM: POSIX父目录fsync保证replace耐久；Windows无目录fsync接口，依赖文件fsync及原replace协议。
# 函数用途: 在私有文件原子替换后同步其父目录，错误交给调用方保留未确认状态。
def _sync_parent_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = open_private_directory(path.parent)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def ensure_durable_private_dir(directory: Path, *, canonical_root: Path | None = None) -> None:
    """确保新建目录链逐层同步，既有目录沿原私有约定。"""
    missing = []
    current = directory
    while not current.exists() and not current.is_symlink() and current != current.parent:
        missing.append(current)
        current = current.parent
    ensure_private_dir(directory, canonical_root=canonical_root)
    for created in reversed(missing):
        _sync_parent_directory(created)


# LLM: 所有原子写（JSON、JSONL 账本、文本）都经这里替换；替换前先让临时文件带上目标原来的权限位，
#   否则 600 的配置/账本每写一次就按 umask 变成 644（2026-10-02 ae 在 P18 发现生产 desktop.yaml 被放宽）。
#   keep_mode=False 只给私有写（write_private_text_file_atomic_unlocked）：临时文件已是 0600，不能抄回旧的 0644。
#   replace_once只缩小原资源重试，不建deadline或签权；None且默认False仍八次原sleep，联验guidance原预算及私有写清理。
# 函数用途: 原子替换临时文件；显式单次或原deadline遇PermissionError立即抛原对象，默认仍八次重试。
def _replace_with_retry(tmp: Path, path: Path, *, keep_mode: bool = True, deadline: float | None = None,
                        replace_once: bool = False, directory_fd: int | None = None) -> None:
    check_io_deadline(deadline)
    if keep_mode:
        _keep_target_mode(tmp, path)
    last_error: OSError | None = None
    for attempt in range(8):
        check_io_deadline(deadline)
        try:
            if directory_fd is None:
                tmp.replace(path)
            else:
                os.replace(tmp.name, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            step_looks.forget_file(path)
            return
        except PermissionError as exc:
            if replace_once or deadline is not None:
                raise
            last_error = exc
            time.sleep(0.01 * (attempt + 1))
    if last_error is not None:
        raise last_error


# LLM: 目标不存在（新建）时不改临时文件权限，沿用调用方/umask 的默认；只抄权限位，不改属主。
# 函数用途: 把目标文件现有的权限位抄到临时文件上。副作用：chmod 临时文件。
def _keep_target_mode(tmp: Path, path: Path) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    os.chmod(tmp, mode)


def _unlink_tmp_file(tmp: Path) -> None:
    try:
        tmp.unlink()
    except OSError:
        pass


# LLM: 文件代次指纹守门的整文件行缓存(批4 性能小修;指纹与粗窗口判断共用 common/cache_freshness)。
#   契约:①指纹是 (dev, ino, size, mtime_ns, ctime_ns)——原子替换必然换 inode,只比 mtime+size 会在
#   同一时间片漏掉整代替换;②缓存值是 tuple[str] 不可变行,跨调用方共享零污染;③mtime 距现在不足
#   _CACHE_TRUST_AGE_SECONDS 时只返回本次读到的行、不写缓存,窗口内先读后写的 ABA 不会被缓存住;
#   ④容量上限 FIFO 逐出,防长跑进程缓存无界膨胀。高频轮询的 jsonl 台账(协作收件箱/产物注册表)读路径用它。
_TEXT_LINES_CACHE: dict[str, tuple[tuple[int, int, int, int, int], tuple[str, ...]]] = {}
_TEXT_LINES_CACHE_GUARD = threading.Lock()
# 文本行缓存最多缓存的条目数；超出按 LRU 逐出，防止大目录扫描撑爆内存。
_TEXT_LINES_CACHE_MAX_COUNT = 64


# LLM: 只在文件代次指纹未变时命中；近期写入（窗口内）读到的行不入缓存，下一次调用必然重读。
#   单文件超过 text_file_window._CHUNK_BYTES（64 KiB）时直接走磁盘读取并清除旧缓存项，把缓存文本总量封顶在 64×64 KiB=4 MiB。
#   读取失败与 read_text 同语义上抛，不吞异常、不改返回类型；改动须同步 test_common_safe_id_and_paths。
# 函数用途: 读一个 JSONL 文件的记录列表，小文件未换代时走进程内缓存；刚写过或超 64 KiB 时不缓存本次结果。
def read_text_lines_cached(path: Path) -> tuple[str, ...]:
    stat = path.stat()
    key = str(path)
    if stat.st_size > text_file_window._CHUNK_BYTES:
        # 原先缓存过的小文件一旦长超 64 KiB，顺手摘除旧条目，避免死条目占用名额。
        with _TEXT_LINES_CACHE_GUARD:
            _TEXT_LINES_CACHE.pop(key, None)
        return read_jsonl_text_lines(path)
    signature = cache_stat_signature(stat)
    with _TEXT_LINES_CACHE_GUARD:
        hit = _TEXT_LINES_CACHE.get(key)
        if hit is not None and hit[0] == signature:
            return hit[1]
    lines = read_jsonl_text_lines(path)
    try:
        current = path.stat()
    except OSError:
        return lines
    if (cache_stat_signature(current) != signature
            or current.st_size > text_file_window._CHUNK_BYTES
            or not cache_freshness.cache_entry_trustworthy(current.st_mtime_ns)):
        return lines
    with _TEXT_LINES_CACHE_GUARD:
        while len(_TEXT_LINES_CACHE) >= _TEXT_LINES_CACHE_MAX_COUNT:
            _TEXT_LINES_CACHE.pop(next(iter(_TEXT_LINES_CACHE)))
        _TEXT_LINES_CACHE[key] = (signature, lines)
    return lines


_WORKSPACE_PIN_REVISION = ("data", "retention_workspace_pin_revision")


def _managed_pin_owner(owner: Path) -> bool:
    boundary = next((parent for parent in owner.parents if parent.name == "owners"), None)
    if boundary is None:
        return False
    scope = owner.relative_to(boundary).parts
    return ((len(scope) == 2 and scope[0] == "local") or
            (len(scope) == 4 and scope[0] == "providers" and scope[2] in {"users", "groups"}))


def workspace_pin_owner(state_path: Path) -> Path | None:
    """定位留存投影实际读入的 owner 规范任务状态。"""
    state_path = state_path.absolute()
    task = state_path.parent.parent
    if state_path != task / "work/state.json":
        return None
    root = task.parent if task.parent.name == "audits" else task.parent.parent
    owner = root.parent
    if _managed_pin_owner(owner):
        if root == owner / "runs" and step_looks.directory_without_links(task):
            return owner
        if canonical_task_root(owner, task) == (root, task):
            return owner
    return None


def formal_pin_publication(path: Path, formal: Path, authority: Path):
    owner = formal.absolute().parent.parent.parent
    managed = (path == authority and formal.absolute() == owner / "memory/long_term/memory.jsonl"
               and _managed_pin_owner(owner))
    return _pin_source_publication(owner if managed else None, durable=True)


def _workspace_pin_revision_bytes(owner: Path) -> bytes | None:
    return read_bytes_beneath(owner, _WORKSPACE_PIN_REVISION, max_bytes=32)


def workspace_pin_publication(state_path: Path):
    """调用方先持源文件锁，再在同一 owner 的提交门内替换正式状态。"""
    return _pin_source_publication(workspace_pin_owner(state_path), durable=False)


@contextmanager
def _pin_source_publication(owner: Path | None, *, durable: bool):
    if owner is None:
        yield
        return
    marker = owner.joinpath(*_WORKSPACE_PIN_REVISION)
    with locked_json_path(marker):
        # 先换代次再发表源。工作区回收只在一次扫描与移动间比对，重启不会沿用断电前的扫描。
        write_private_text_file_atomic_unlocked(marker, uuid.uuid4().hex, durable=durable)
        yield


def workspace_pin_revision(owner: Path) -> bytes | None:
    with locked_json_path(owner.joinpath(*_WORKSPACE_PIN_REVISION), blocking=False):
        return _workspace_pin_revision_bytes(owner)


@contextmanager
def workspace_pin_commit(owner: Path, expected: bytes | None):
    """只保护最终原子移动。批次的扫描、摘要与递归清理都在门外。"""
    with locked_json_path(owner.joinpath(*_WORKSPACE_PIN_REVISION), blocking=False):
        yield _workspace_pin_revision_bytes(owner) == expected

__all__ = [
    "JsonObjectReadReport", "JsonlObjectsReadReport", "PrivateDirectoryChainResult",
    "appended_file_stat", "private_directory", "private_scandir",
    "append_private_jsonl_capped",
    "append_private_jsonl_records", "append_private_jsonl_records_unlocked",
    "append_private_text", "append_private_text_unlocked", "check_io_deadline",
    "formal_pin_publication", "workspace_pin_commit", "workspace_pin_owner",
    "workspace_pin_publication", "workspace_pin_revision",
    "ensure_private_directory_chain", "jsonl_lines", "locked_json_path", "path_thread_lock",
    "read_json_object", "read_json_object_report", "read_jsonl_objects",
    "read_jsonl_objects_report", "read_jsonl_text_lines", "read_text_lines_cached",
    "runtime_error_report", "serialize_private_json_no_newline", "write_json_file",
    "write_json_file_atomic", "write_json_file_atomic_unlocked",
    "write_private_json_file_atomic",
    "write_private_json_file_atomic_no_newline", "write_private_json_file_atomic_no_newline_unlocked",
    "write_private_json_file_atomic_unlocked", "write_private_json_object",
    "write_private_jsonl_records", "write_private_text_file_atomic",
    "write_private_text_file_atomic_unlocked", "write_text_file_atomic", "write_text_file_atomic_unlocked",
]
