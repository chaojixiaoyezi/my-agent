# LLM: 文件参数与内部引用共用原owner/path边界；发现先剪枝，glob按路径段解释，指纹不能制造强快照。
# 模块用途: 校验参数、定位可读产物及有界枚举安全文件，不从文档、缓存或忽略参数推导权限。
from __future__ import annotations

import base64
import binascii
import fnmatch
import hashlib
import heapq
import json
import logging
import os
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..common.cancellation import raise_if_cancelled
from ..common.nofollow_fs import open_user_binary
from ..common.step_looks import external_result
from ..common.text_file_window import artifact_row
from ..concurrency.daemon_executor import (
    DeferredCall,
    DurableDaemonThreadPoolExecutor,
    SharedDeferredCalls,
)
from ..contracts.error_taxonomy import ERROR_CONTRACTS
from ..path_access_policy import PathAccessDecision, opened_where_allowed
from .models import ToolFailureStage, ToolHandlerOutcome

# 路径最多 4096 字符：超长拒绝，防异常输入。
_MAX_PATH_CHARS = 4096
# 搜索查询最多 4000 字符：超长拒绝，防异常输入。
_MAX_SEARCH_QUERY_CHARS = 4000
# 搜索命中行最多 500 字符：超长行截断，防撑爆结果。
_MAX_SEARCH_LINE_CHARS = 500
# 写文件正文最多 100 万字符：超长拒绝，防异常输入。
_MAX_WRITE_TEXT_CHARS = 1_000_000
# 编辑、打补丁和覆盖已有文件要把原文件整份读进 Gateway，解码、替换、编码时同时有好几份；最多 32 MB，
#   按最占内存的文字算约 500 MB。更大的文件交给工具子进程改。
# measured: 12-22 30 MB、近 200 万行的文件改一处多占 500 MB，只有一行的 205 MB；没有上限时 100 MB 日志要 1.4 GB，1 GB 的会让整个进程被系统杀掉。
_WHOLE_FILE_MAX_BYTES = 32 * 1024 * 1024
# 文件查找与内容搜索共用候选及整次扫描预算，原生程序与 Python 路径都不能绕过：
# 结果标为不完整，不能据此判定“没有匹配”；只保护单个 Gateway 不被大目录长期占住。
_FALLBACK_SCAN_MAX_FILES = 20_000
# 单次扫描最多 8 秒；等待无输出的原生管道也计入同一预算。
_FALLBACK_SCAN_MAX_SECONDS = 8.0
# 文件发现命令参数允许累计的最大字节数，避免超过系统参数上限。
_DISCOVERY_ARG_MAX_BYTES = 192 * 1024


class FileTooLargeError(ValueError):
    """The existing file is too large to be changed in the memory of the gateway."""


# 函数用途: 读出要在内存里修改的整个文件；超过上限时说明多大、什么都没改、该怎么做。
def read_whole_file(target: Path) -> bytes:
    with target.open("rb") as handle:
        data = handle.read(_WHOLE_FILE_MAX_BYTES + 1)
    if len(data) > _WHOLE_FILE_MAX_BYTES:
        raise FileTooLargeError(
            f"文件 {target.name} 有 {target.stat().st_size / (1 << 20):.1f} MB，文件工具一次最多修改 "
            f"{_WHOLE_FILE_MAX_BYTES >> 20} MB 的已有文件；没有改动任何内容。"
            "请用 run_command 在子进程里改（例如 sed -i，或逐行读写的 python 脚本），或先把文件拆小；要整份换掉就先删除原文件再写。"
        )
    return data


_INTERNAL_AGENT_STATUS_FILES = frozenset(
    {
        "final_report.md",
        "state.json",
        "summary.md",
        "checkpoint.json",
        "canonical_state.json",
    }
)
_INTERNAL_AGENT_STATUS_DIRS = frozenset({"compactions", "progress"})
_IGNORED_DISCOVERY_FALLBACK_NOTICE = (
    "说明：显式 glob 在默认可见文件中没有命中，已自动检查常见忽略目录；"
    "如需严格排除这些目录，请显式传 include_ignored=false。"
)


@dataclass(frozen=True)
class TextParamOptions:
    name: str = "value"
    max_chars: int = _MAX_WRITE_TEXT_CHARS
    allow_empty: bool = False
    strip: bool = False


def _has_control_chars(text: str) -> bool:
    return any(ord(char) < 32 for char in text)


def _required_path(value: Any, *, name: str = "path") -> str:
    if value is None:
        raise ValueError(f"缺少必填参数 {name}")
    if not isinstance(value, (str, Path)):
        raise ValueError(f"{name} 参数必须是字符串路径")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{name} 不能为空")
    if len(text) > _MAX_PATH_CHARS:
        raise ValueError(f"{name} 过长，最多 {_MAX_PATH_CHARS} 个字符")
    if _has_control_chars(text):
        raise ValueError(f"{name} 包含不支持的控制字符")
    return text


def _optional_path(value: Any, *, default: str = ".") -> str:
    if value is None:
        return default
    return _required_path(value)


# LLM: 只读异常上的结构化 access_code，绝不解析消息文字；码必须已在错误合同登记且属于 permission 才按原码上报。
# 函数用途: 把路径解析失败的异常转成工具结果，权限类拒绝报原权限码并标 authorization，其余仍报参数错误。
def path_resolution_error_outcome(tool_name: str, exc: BaseException) -> ToolHandlerOutcome:
    code = str(getattr(exc, "access_code", "") or "").strip()
    contract = ERROR_CONTRACTS.get(code) if code else None
    if contract is not None and contract.category == "permission":
        return ToolHandlerOutcome(
            tool_name,
            False,
            str(exc),
            error_code=code,
            failure_stage=ToolFailureStage.AUTHORIZATION.value,
        )
    return ToolHandlerOutcome(
        tool_name,
        False,
        str(exc),
        error_code="TOOL_INVALID_ARGUMENTS",
    )


def _text_param(
    value: Any,
    *,
    options: TextParamOptions | None = None,
    name: str = "value",
    max_chars: int = _MAX_WRITE_TEXT_CHARS,
    allow_empty: bool = False,
    strip: bool = False,
) -> str:
    values = options or TextParamOptions(name, max_chars, allow_empty, strip)
    name = str(values.name)
    max_chars = int(values.max_chars)
    allow_empty = bool(values.allow_empty)
    strip = bool(values.strip)
    if value is None:
        raise ValueError(f"缺少必填参数 {name}")
    if not isinstance(value, (str, int, float, bool)):
        raise ValueError(f"{name} 参数必须是字符串或标量文本")
    text = str(value)
    if strip:
        text = text.strip()
    if not allow_empty and text == "":
        raise ValueError(f"{name} 不能为空")
    if len(text) > max_chars:
        raise ValueError(f"{name} 过长，最多 {max_chars} 个字符")
    return text


def _int_param(value: Any, *, name: str, default: int, min_value: int | None = None) -> int:
    if value is None:
        parsed = default
    else:
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} 必须是整数") from exc
    if min_value is not None and parsed < min_value:
        raise ValueError(f"{name} 不能小于 {min_value}")
    return parsed


def _bool_param(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true"}:
            return True
        if text in {"0", "false"}:
            return False
    return default


# LLM: 只有实际观察到链接才允许跳过，任意OSError消息不能代替结构化类型。
# 类用途: 区分发现入口的链接排除与需要披露的I/O失败。
class _DiscoverySymlink(OSError):
    pass


def _mark_scan_timeout(state, reason: str = 'time_limit') -> None:
    """只记录当前扫描的预算耗尽事实，不把部分结果升级为完整覆盖。"""
    state.limited = True
    state.limit_reason = state.limit_reason or reason
    if not getattr(state, 'budget_exhausted', False):
        state.limit_path = getattr(state, 'current_path', None)
    state.budget_exhausted = True


def _scan_budget_expired(state, path: Path | None = None, *, reason: str = 'time_limit') -> bool:
    if path is not None:
        state.current_path = path
    if time.monotonic() - state.started_at < _FALLBACK_SCAN_MAX_SECONDS:
        return False
    _mark_scan_timeout(state, reason)
    return True


def _scan_budget_details(tool, state) -> dict[str, object]:
    path = getattr(state, 'limit_path', None)
    return {
        'budget_seconds': _FALLBACK_SCAN_MAX_SECONDS,
        'elapsed_seconds': round(max(0.0, time.monotonic() - state.started_at), 6),
        'exhausted': bool(getattr(state, 'budget_exhausted', False)),
        'limit_path': tool.display_path(path) if path is not None else '',
        'suggested_actions': ['narrow_path', 'exclude_runtime_directories'],
    }


_DISCOVERY_DEADLINES = SharedDeferredCalls("discovery-deadline", resident=True)
_DISCOVERY_STOPS = DurableDaemonThreadPoolExecutor(max_workers=8, thread_name_prefix="discovery-stop")
# 文件发现操作可并行占用的截止时间观察槽位上限。
_DISCOVERY_DEADLINE_CAPACITY = 256
_DISCOVERY_DEADLINE_SLOTS = threading.BoundedSemaphore(_DISCOVERY_DEADLINE_CAPACITY)


def _stop_discovery_process(process: subprocess.Popen[str], signal_module: object) -> None:
    # TERM/KILL 后均有界等待；kill 后再次 wait 回收进程。
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=1)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if hasattr(signal_module, "SIGKILL"):
            process.kill()
    except OSError:
        return
    with suppress(subprocess.TimeoutExpired, OSError):
        process.wait(timeout=1)


def _finish_discovery_read(process: subprocess.Popen[str], stop: Callable[[subprocess.Popen[str]], None]) -> None:
    # 取消回调仅请求停止，读取方负责关闭 stdout。
    try:
        stop(process)
    finally:
        if process.stdout is not None:
            with suppress(OSError):
                process.stdout.close()


@contextmanager
def _discovery_process_budget(process, state, stop, *, on_timeout=None, from_now=False, reason='rg_time_limit'):
    """期限堆只提交短通知，实际停止与原子进程回收仍由原回调负责；from_now 从此刻而不是从整次扫描开始计时。"""
    if state is None:
        yield
        return
    if not _DISCOVERY_DEADLINE_SLOTS.acquire(blocking=False):
        stop(process)
        raise RuntimeError("DISCOVERY_DEADLINE_CAPACITY: original process stop requested; retry discovery later")
    gate = threading.Lock()
    closed = False
    assigned = None

    def expire():
        try:
            if process.poll() is not None:
                return
            _mark_scan_timeout(state, reason)
            if on_timeout is not None:
                on_timeout()
            stop(process)
        except Exception:
            logging.getLogger(__name__).exception("DISCOVERY_TIMEOUT_STOP_FAILED")

    def submit_expiry():
        nonlocal assigned
        with gate:
            if not closed:
                assigned = _DISCOVERY_STOPS.submit(expire)

    handle = DeferredCall(submit_expiry)
    try:
        elapsed = 0.0 if from_now else time.monotonic() - state.started_at
        remaining = max(0.0, _FALLBACK_SCAN_MAX_SECONDS - elapsed)
        _DISCOVERY_DEADLINES.start(handle, remaining)
        yield
    finally:
        try:
            with gate:
                closed = True
            handle.cancel()
            if assigned is not None:
                external_result(assigned)
        finally:
            _DISCOVERY_DEADLINE_SLOTS.release()


# LLM: 发现入口不继承直接读取链接的语义；逐级lstat只是变化检测，不声称原子文件系统快照。
# 函数用途: 拒绝发现路径中的链接分量，保留普通读取工具原有语义。
def _discovery_nofollow_stat(path: Path):
    info = None
    for component in reversed((path, *path.parents)):
        info = component.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise _DiscoverySymlink()
    return info


# LLM: 只记录已观察身份和代次，不以相同mtime证明强快照。
# 函数用途: 统一目录、文件与已打开FD的变化检测字段。
def _discovery_identity(info) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass
class _DiscoveryCursor:
    kind: str
    root_id: tuple[int, ...]
    query_sig: str
    after_entry: str = ""
    candidate: str = ""
    file_id: tuple[int, ...] = ()
    byte_offset: int = 0
    line: int = 0
    phase: str = "discovery"
    skip: int = 0
    matches: int = 0
    context_offset: int = 0
    context_line: int = 0
    after_file_id: tuple[int, ...] = ()
    # 有序发现已处理到的位置，独立于最后交付项 after_entry；目录选取位置以 / 结尾。零命中页靠它严格前进。
    scan_after: str = ""


class _CursorSourceChanged(Exception):
    def __init__(self, reason: str, after_entry: str = "") -> None:
        super().__init__(reason)
        self.after_entry = after_entry


def _cursor_source_changed(tool: str, error: _CursorSourceChanged) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        tool, False,
        f"续读来源或查询已变化（{error}）。本次未写入文件。请从原路径发起新查询后重新定位最后交付项。",
        error_code="CURSOR_SOURCE_CHANGED",
        result_envelope={"after_entry": error.after_entry, "cursor": "", "reason": str(error)},
    )


def _cursor_key_is_valid(key: object) -> bool:
    if not isinstance(key, str) or len(key) > _MAX_PATH_CHARS or "\0" in key:
        return False
    path = Path(key)
    return not path.anchor and ".." not in path.parts and (not key or path.as_posix() == key)


def _cursor_scan_position_is_valid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = value[:-1] if value.endswith("/") else value
    return not value or (bool(text) and _cursor_key_is_valid(text))


def _cursor_identity_is_valid(value: object, length: int) -> bool:
    return isinstance(value, list) and len(value) == length and all(type(n) is int for n in value)


def _parse_discovery_cursor(token: object, *, kind: str) -> _DiscoveryCursor | None:
    # JSON 转义和 base64 会放大两个显示路径，仍须在解码前限制输入。
    if not isinstance(token, str) or len(token) > _MAX_PATH_CHARS * 32:
        raise ValueError("cursor 须为上一页返回的字符串，首个游标页请传入空字符串。未开始扫描。")
    if not token:
        return None
    try:
        data = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
    except (binascii.Error, UnicodeError, ValueError, RecursionError):
        raise ValueError("cursor 解码失败，请复制上一页的完整 cursor。未开始扫描。") from None
    if (
        not isinstance(data, dict)
        or type(data.get("v")) is not int or data["v"] != 1
        or data.get("kind") != kind
        or not isinstance(data.get("query_sig"), str)
        or not _cursor_identity_is_valid(data.get("root_id"), 2)
        or not _cursor_scan_position_is_valid(data.get("scan_after", ""))
        or not (_cursor_identity_is_valid(data.get("file_id"), 4)
                or (data.get("file_id") == [] and data.get("scan_after")))
        or (data.get("after_file_id") and not _cursor_identity_is_valid(data["after_file_id"], 4))
        or not _cursor_key_is_valid(data.get("after_entry"))
        or not _cursor_key_is_valid(data.get("candidate", data.get("after_entry")))
        or data.get("phase") not in ("known_matches", "discovery")
        or any(type(data.get(field, 0)) is not int or data.get(field, 0) < 0 for field in
               ("byte_offset", "line", "skip", "matches", "context_offset", "context_line"))
    ):
        raise ValueError("cursor 字段或版本无效，请复制同一工具上一页的 cursor。未开始扫描。")
    file_id = tuple(data["file_id"])
    candidate = data.get("candidate", data["after_entry"])
    byte_offset, line = data.get("byte_offset", 0), data.get("line", 0)
    context_offset, context_line = data.get("context_offset", 0), data.get("context_line", 0)
    if not candidate:
        # 尚未交付或打开任何文件的游标只靠已处理位置前进，不能带文件身份或行位置。
        invalid = (not data.get("scan_after") or file_id or data["after_entry"] or data.get("after_file_id")
                   or byte_offset or line or context_offset or context_line or data.get("matches", 0))
    else:
        invalid = (
            len(file_id) != 4 or not 0 <= context_offset <= byte_offset <= file_id[2]
            or not 0 <= context_line <= line <= byte_offset
            or bool(byte_offset) != bool(line) or data.get("matches", 0) > line
            or (kind == "find" and (data["after_entry"] != candidate or byte_offset))
        )
    if invalid:
        raise ValueError("cursor 中的文件或行位置无效，请重新发起查询。未开始扫描。")
    return _DiscoveryCursor(
        kind, tuple(data["root_id"]), data["query_sig"], data["after_entry"], candidate,
        file_id, byte_offset, line, data["phase"], data.get("skip", 0), data.get("matches", 0),
        context_offset, context_line, tuple(data.get('after_file_id') or ()), data.get("scan_after", ""),
    )


def _encode_discovery_cursor(cursor: _DiscoveryCursor) -> str:
    payload = asdict(cursor)
    if not payload["scan_after"]:
        # 没有越过最后交付项的已处理位置时保持原有游标形状。
        del payload["scan_after"]
    raw = json.dumps({"v": 1, **payload}, separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _bind_discovery_cursor(
    tool, target: Path, cursor: _DiscoveryCursor | None, *, kind: str, query: tuple,
    include_ignored: bool, ignored_names, offset: int,
) -> _DiscoveryCursor:
    signature = hashlib.sha256(json.dumps(
        (kind, str(tool.workspace_root), str(target), query), separators=(",", ":"),
    ).encode("ascii")).hexdigest()
    try:
        root_id = _discovery_identity(_discovery_nofollow_stat(target))[:2]
        if cursor is None:
            return _DiscoveryCursor(kind, root_id, signature, skip=offset)
        if cursor.query_sig != signature:
            raise _CursorSourceChanged("query_sig", cursor.after_entry)
        if cursor.root_id != root_id:
            raise _CursorSourceChanged("root_id", cursor.after_entry)
        anchors = [(cursor.candidate, cursor.file_id)] if cursor.candidate else []
        if cursor.after_file_id and cursor.after_entry != cursor.candidate:
            anchors.append((cursor.after_entry, cursor.after_file_id))
        for key, expected in anchors:
            item = target / key
            info = _discovery_nofollow_stat(item)
            if (
                _discovery_identity(info)[:4] != expected
                or not stat.S_ISREG(info.st_mode)
                or _safe_discovery_path(tool, item, root=target, include_ignored=include_ignored,
                                        ignored_names=ignored_names, path_stat=info) is None
            ):
                raise _CursorSourceChanged("file_id", cursor.after_entry)
    except OSError:
        if cursor is not None:
            raise _CursorSourceChanged("source_unavailable", cursor.after_entry) from None
        raise
    return cursor


# LLM: include_ignored只过滤噪声；path_stat只复用本步nofollow观察，不跨出堆保存信任或绕过路径策略。
# 函数用途: 在目录下降和文件交出前统一执行忽略、nofollow及权限检查。
def _safe_discovery_path(tool, item: Path, *, root: Path, include_ignored: bool, ignored_names,
                         path_stat=None) -> Path | None:
    try:
        relative = item.relative_to(root)
    except ValueError:
        return None
    if not include_ignored:
        if any(part in ignored_names for part in relative.parts[:-1]):
            return None
        # 只剪宽根下的运行态子树；显式进入该目录或其后代时仍可发现文件。
        if (any(relative.parts[index:index + 2] == ("workspace", "runtime")
                for index in range(len(relative.parts) - 1))
                and not any(root.parts[index:index + 2] == ("workspace", "runtime")
                            for index in range(len(root.parts) - 1))):
            return None
    try:
        info = path_stat if path_stat is not None else _discovery_nofollow_stat(item)
    except _DiscoverySymlink:
        return None
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        return None
    if not include_ignored and stat.S_ISDIR(info.st_mode) and relative.parts and item.name in ignored_names:
        return None
    if tool.path_access_policy.is_host_managed_store_resolved(item):
        return None
    try:
        safe = tool.resolve_path(item)
    except ValueError:
        return None
    return safe if safe == item else None


# LLM: 入堆复用scandir的nofollow叶观察；出堆重新完整核祖先链与权限，不缓存安全裁决；排序与预算不变。
# 函数用途: 供find/search共用有界、可取消的安全候选流，消除同一步内重复的完整父链lstat。
def _iter_discovery_files(tool, target: Path, *, include_ignored: bool, ignored_names,
                          scan_state, admit, observe=None):
    pending = [('', target)]
    examined = 0
    try:
        while pending:
            raise_if_cancelled()
            if _scan_budget_expired(scan_state):
                return
            _, item = heapq.heappop(pending)
            try:
                info = _discovery_nofollow_stat(item)
            except _DiscoverySymlink:
                continue
            safe = _safe_discovery_path(tool, item, root=target, include_ignored=include_ignored,
                                        ignored_names=ignored_names, path_stat=info)
            if safe is None:
                continue
            scan_state.current_path = safe if stat.S_ISDIR(info.st_mode) else safe.parent
            if observe is not None:
                observe(safe)
            if stat.S_ISREG(info.st_mode):
                if not admit(scan_state):
                    return
                yield safe
                continue
            with os.scandir(safe) as entries:
                for entry in entries:
                    raise_if_cancelled()
                    examined += 1
                    if examined > _FALLBACK_SCAN_MAX_FILES:
                        scan_state.limited = True
                        scan_state.limit_reason = scan_state.limit_reason or 'entry_limit'
                        return
                    if _scan_budget_expired(scan_state, safe):
                        return
                    child = safe / entry.name
                    child_info = entry.stat(follow_symlinks=False)
                    accepted = _safe_discovery_path(tool, child, root=target,
                        include_ignored=include_ignored, ignored_names=ignored_names, path_stat=child_info)
                    if accepted is None:
                        continue
                    if observe is not None:
                        observe(accepted)
                    key = accepted.relative_to(target).as_posix()
                    if stat.S_ISDIR(child_info.st_mode):
                        key += '/'
                    heapq.heappush(pending, (key, accepted))
            if observe is not None:
                observe(safe)
    except OSError:
        scan_state.limited = True
        scan_state.limit_reason = scan_state.limit_reason or 'filesystem_error'


# LLM: 两后端共用按段glob；整段双星可在任意位置消费零或多段，普通星号不跨目录，始终区分大小写。
# 函数用途: 用有界位置集合匹配路径，避免多处双星的指数变体展开或递归回溯。
def _discovery_matches_glob(display_path: str, basename: str, pattern: str) -> bool:
    if '/' not in pattern:
        return fnmatch.fnmatchcase(basename, pattern)
    parts = display_path.split('/')
    positions = {0}
    for segment in pattern.split('/'):
        if not positions:
            return False
        if segment == '**':
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {index + 1 for index in positions if index < len(parts)
                         and fnmatch.fnmatchcase(parts[index], segment)}
    return len(parts) in positions


# LLM: 原生程序不得自行遍历未经策略准入的目录；argv保留有帽，触顶是partial而非完整无匹配。
# 函数用途: 生成可交给rg的有限文件批次，目录下降与文件筛选只执行共同发现政策。
def _discovery_file_batch(tool, target: Path, *, include_ignored: bool, ignored_names,
                          scan_state, admit, file_glob: str = '') -> list[Path]:
    result: list[Path] = []
    retained = 0
    for item in _iter_discovery_files(tool, target, include_ignored=include_ignored,
            ignored_names=ignored_names, scan_state=scan_state, admit=admit):
        if file_glob and not _discovery_matches_glob(tool.display_path(item), item.name, file_glob):
            continue
        cost = len(os.fsencode(item)) + 64
        if retained + cost > _DISCOVERY_ARG_MAX_BYTES:
            scan_state.limited = True
            scan_state.limit_reason = scan_state.limit_reason or 'candidate_byte_limit'
            break
        retained += cost
        result.append(item)
    return result


def _discovery_result_envelope(
    page_window: dict[str, object],
    *,
    included_ignored_fallback: bool,
) -> dict[str, object]:
    envelope: dict[str, object] = {"page_window": page_window}
    if included_ignored_fallback:
        envelope["discovery"] = {
            "included_ignored": True,
            "reason": "explicit_pattern_no_visible_matches",
        }
    return envelope


def _ignored_discovery_fallback_notice() -> str:
    return _IGNORED_DISCOVERY_FALLBACK_NOTICE


# LLM: 仅把运行控制/状态投影转为结构化指引；runner 显式交给模型的 context bundle 必须可按普通文件读取。
#   allowed 是读者自己的读取裁决（随 resolve_path 的结果带来）；没有它就只认路径形状，不看状态文件的内容。
# 函数用途: 识别误当产物读取的内部状态路径，不阻止子代理阅读自己的任务上下文材料。
def _internal_agent_status_ref(
    path: Path,
    *,
    include_agent_directory: bool = False,
    allowed: Callable[[Path], PathAccessDecision] | None = None,
) -> dict[str, object] | None:
    run_id = _internal_agent_status_run_id(path, include_agent_directory=include_agent_directory)
    return _internal_agent_status_payload(path, run_id, allowed) if run_id is not None else None


def _internal_agent_status_run_id(path: Path, *, include_agent_directory: bool = False) -> str | None:
    """只识别路径形状，让目录遍历能在消费内部状态之前剪枝。"""
    parts = path.parts
    for index in range(len(parts) - 1):
        if parts[index] != "work" or parts[index + 1] != "agents":
            continue
        relative = parts[index + 2 :]
        if include_agent_directory and not relative:
            return ""
        if not relative:
            continue
        run_id = relative[0]
        if not run_id.startswith(("subagent-", "run-")):
            continue
        if include_agent_directory:
            return run_id
        leaf = relative[1] if len(relative) > 1 else ""
        if leaf not in _INTERNAL_AGENT_STATUS_FILES and leaf not in _INTERNAL_AGENT_STATUS_DIRS:
            continue
        return run_id
    return None


# LLM: The host-generated final report is the one model-visible handoff file inside an agent
# workspace. This exact leaf exception must not authorize sibling state files or directory access.
# 函数用途: 判断路径是否为完成信封明确暴露、可由 read_file 读取的精确子代理交接报告。
def _readable_agent_final_report(path: Path) -> bool:
    parts = path.parts
    for index in range(len(parts) - 1):
        if parts[index : index + 2] != ("work", "agents"):
            continue
        relative = parts[index + 2 :]
        return bool(
            len(relative) == 2
            and str(relative[0]).startswith(("subagent-", "run-"))
            and relative[1] == "final_report.md"
        )
    return False


# LLM: A model may retain the correct run id but combine it with a stale durable-task
# directory. Resolve only the exact final_report leaf through the owner's typed agent
# projection, then validate the canonical run directory and every filesystem boundary.
# 函数用途: 当子代理报告路径里的任务目录过期时，按唯一 run_id 找回其真实最终报告；其他内部文件不做跳转。
def _canonical_agent_final_report_target(
    path: Path,
) -> Path | None:
    location = _agent_final_report_location(path)
    if location is None:
        return None
    owner_home, run_id = location
    state = _read_json_object(owner_home / "agents" / run_id / "state.json")
    if str(state.get("run_id") or "").strip() != run_id:
        return None
    final_ref = str(state.get("final_report_ref") or "").strip()
    run_dir_ref = str(state.get("agent_run_workspace_dir") or "").strip()
    if not final_ref or not run_dir_ref:
        return None
    try:
        owner_root = owner_home.expanduser().resolve(strict=False)
        run_dir = Path(run_dir_ref).expanduser().resolve(strict=False)
        candidate = Path(final_ref).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    if (
        run_dir.name != run_id
        or candidate != run_dir / "final_report.md"
        or not _readable_agent_final_report(candidate)
        or not candidate.is_file()
        or not candidate.is_relative_to(owner_root)
    ):
        return None
    return candidate


# LLM: Owner lookup is permitted only for the canonical tasks/.../work/agents/<run>/final_report
# shape. The run id remains opaque and no fuzzy basename search participates in authority.
# 函数用途: 从一个精确子代理报告地址拆出 owner home 和 run_id，供权威索引定位使用。
def _agent_final_report_location(path: Path) -> tuple[Path, str] | None:
    parts = path.expanduser().resolve(strict=False).parts
    for work_index in range(len(parts) - 3):
        if parts[work_index : work_index + 2] != ("work", "agents"):
            continue
        relative = parts[work_index + 2 :]
        if len(relative) != 2 or relative[1] != "final_report.md":
            continue
        run_id = str(relative[0])
        if not run_id.startswith(("subagent-", "run-")):
            return None
        task_indexes = [
            index for index, part in enumerate(parts[:work_index]) if part == "tasks"
        ]
        if not task_indexes:
            return None
        return Path(*parts[: task_indexes[-1]]), run_id
    return None


# LLM: 内部 agent 文件不是模型状态 API；拒绝结果只给事件等待和真实产物读取顺序，
# 不能建议已从模型 surface 删除的 inspect 工具。
# 函数用途: 把误读子代理内部状态文件转换成安全的结构化指引。
def _internal_agent_status_payload(path: Path, run_id: str, allowed: Callable | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "ok": False,
        "error": "internal_agent_status_ref",
        "message": "This path is an internal agent status surface; do not list_files/copy it directly. Wait for the direct-child lifecycle event; the child's real output files are listed in child_result_index_row.read_order below.",
        "run_id": run_id,
        "path": str(path),
        "next_action": "await_direct_child_lifecycle_event",
        "result_fields_to_read": ["child_result_index.read_order", "child_result_index.expected_outputs"],
    }
    result_surface = {} if allowed is None else _internal_agent_result_surface(path, run_id, allowed)
    if result_surface:
        payload["child_result_index_row"] = result_surface
    return payload


# LLM: 状态文件放在用户命令写得到的地方，可以伪造；里面列的产物只当线索，读者自己读不到的一律当作没有，
#   否则伪造一份状态就能打听别人文件的大小和行数。
# 函数用途: 从子代理状态文件取出状态和读者读得到的产物。
def _internal_agent_result_surface(path: Path, run_id: str, allowed: Callable) -> dict[str, object]:
    run_dir = _internal_agent_run_dir(path, run_id)
    if run_dir is None:
        return {}
    state = _state_for_reader(run_dir / "canonical_state.json", allowed) or _state_for_reader(run_dir / "state.json", allowed)
    if not state:
        return {}
    attrs = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
    artifact_registry_refs = _artifact_registry_refs(attrs)
    artifact_refs = _string_list(state.get("artifact_refs"))
    declared_output_refs = _declared_output_refs(state, attrs)
    refs = _unique_strings([
        *[str(item.get("path") or "") for item in artifact_registry_refs],
        *artifact_refs,
        *declared_output_refs,
    ])
    rows = [artifact_row(ref, data) for ref in refs if (data := _bytes_for_reader(Path(ref).expanduser(), allowed)) is not None]
    primary_refs = [row["path"] for row in rows]
    return {
        "run_id": run_id,
        "status": _text(state.get("status")),
        "verification_status": _text(state.get("verification_status")),
        "read_order": primary_refs,
        "primary_artifact_refs": primary_refs,
        "primary_artifact_stats": rows,
        "expected_outputs": declared_output_refs,
        "artifact_registry_refs": artifact_registry_refs,
        "last_progress_summary": _text(state.get("last_progress_summary")),
    }


def _internal_agent_run_dir(path: Path, run_id: str) -> Path | None:
    if not run_id:
        return None
    parts = path.parts
    for index in range(len(parts) - 2):
        if parts[index] == "work" and parts[index + 1] == "agents" and parts[index + 2] == run_id:
            return Path(*parts[: index + 3])
    return None


# 函数用途: 读出读者读得到的一个文件；越界、缺失或不是普通文件时当作没有。
def _bytes_for_reader(path: Path, allowed: Callable[[Path], PathAccessDecision]) -> bytes | None:
    try:
        if not allowed(path).allowed:
            return None
        with open_user_binary(path) as source:
            return source.read() if opened_where_allowed(source.fileno(), path, allowed) else None
    except OSError:  # absent: 产物已删除、换成了链接或目录
        return None


def _state_for_reader(path: Path, allowed: Callable[[Path], PathAccessDecision]) -> dict[str, object]:
    try:
        value = json.loads(_bytes_for_reader(path, allowed) or b"{}")
    except ValueError:  # absent: 写到一半或不是 JSON 的状态当作还没有状态
        return {}
    return value if isinstance(value, dict) else {}


def _read_json_object(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _artifact_registry_refs(attrs: object) -> list[dict[str, object]]:
    if not isinstance(attrs, dict):
        return []
    rows = attrs.get("artifact_registry_refs")
    if not isinstance(rows, list):
        return []
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        path = _text(item.get("path"))
        if not path or path in seen:
            continue
        seen.add(path)
        result.append({
            "artifact_id": _text(item.get("artifact_id")),
            "path": path,
            "kind": _text(item.get("kind")),
            "status": _text(item.get("status")),
            "size_bytes": item.get("size_bytes") if isinstance(item.get("size_bytes"), int) else 0,
        })
    return result


def _declared_output_refs(state: dict[str, object], attrs: object) -> list[str]:
    refs: list[str] = []
    for source in (state, attrs if isinstance(attrs, dict) else {}):
        for key in ("declared_output_refs", "output_files", "output_refs", "artifact_refs"):
            refs.extend(_string_list(source.get(key)))
    return _unique_strings(refs)


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list | tuple | set):
        return []
    return [_text(item) for item in value if _text(item)]


def _unique_strings(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        text = _text(value)
        if text and text not in result:
            result.append(text)
    return result


def _text(value: object) -> str:
    return str(value or "").strip()
