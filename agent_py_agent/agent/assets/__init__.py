# LLM: 资产写根只来自宿主构造与显式target_scope；根事务锁协调资产及原Scheduler，持锁标记和投影字段不能授权。
# 模块用途: 共用nofollow、分层读取、CAS版本、批量恢复协调及提交后读回错误合同。
from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import sys
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path

from ..common.json_io import (
    _flock_descriptor,
    _flock_shared_descriptor,
    _funlock_descriptor,
    locked_json_path,
)
from ..common.log_redaction import redact_sensitive_text
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    NoFollowPathError,
    _portable_directory,
    _supports_dir_fd,
    _validate_relative_parts,
    list_names_beneath,
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_text_atomic_beneath,
)

# 单个资产文件允许读取的最大字节数上限。
MAX_ASSET_BYTES = 16 * 1024 * 1024
TRANSACTION_FILE = "asset-transaction.json"
_FATAL_ASSET_READ_ERRORS = (InterruptedError, BlockingIOError, NoFollowPathError)


# 函数用途: 清洗单条坏记录的展示代号，避免控制字符或路径段进入提示文案。
def sanitize_error_asset_id(raw_id: object) -> str:
    text = re.sub(r"[\x00-\x1f\x7f/\\]+", "_", str(raw_id or "")).strip()
    return text[:128] if text else "<unknown>"


# 函数用途: 将单条资产读取或校验异常转换为不含路径、秘密或命令行指令的简明中文原因。
def plain_asset_error_reason(exc: BaseException) -> str:
    if isinstance(exc, json.JSONDecodeError):
        return "元数据 JSON 格式损坏"
    if isinstance(exc, UnicodeDecodeError):
        return "文件编码不是有效 UTF-8"
    if isinstance(exc, ManagedFileReadLimitExceeded):
        return "文件体积超过安全上限"
    if isinstance(exc, FileNotFoundError):
        return "定义文件缺失"
    if isinstance(exc, (NotADirectoryError, IsADirectoryError)):
        return "资产目录结构损坏"
    if isinstance(exc, PermissionError):
        return "文件或凭据不可读"
    if isinstance(exc, OSError):
        return "文件读取失败"
    if isinstance(exc, KeyError):
        key = exc.args[0] if exc.args and isinstance(exc.args[0], str) else ""
        return f"缺少必填字段 {key}" if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key) else "缺少必填字段"
    field_name = getattr(exc, "field", "")
    expected = getattr(exc, "expected", "")
    actual = getattr(exc, "actual_type", "")
    if isinstance(field_name, str) and field_name and isinstance(expected, str) and expected:
        return f"字段 {field_name} 类型无效（期望 {expected}，实际 {actual or 'unknown'}）"
    raw = str(exc or "").strip()
    if "事务未提交" in raw:
        return "资产保存事务未完成"
    raw = raw.removeprefix("ASSET_DESCRIPTOR_INVALID:").strip()
    raw = raw.split("；此校验不写入资产", 1)[0].strip()
    raw = re.sub(r"(?:/[A-Za-z0-9_.-]+){2,}", "<path>", redact_sensitive_text(raw))
    raw = " ".join(raw.split())[:120]
    return raw or f"定义格式无效（{type(exc).__name__}）"


# 函数用途: 记录单条资产读取失败，保持可读兄弟资产继续返回。
def record_asset_load_error(
    errors: list[dict[str, str]] | None,
    *,
    kind: str,
    asset_id: object,
    exc: BaseException | None = None,
    reason: str = "",
    error_type: str = "",
    source: str = "",
) -> dict[str, str]:
    entry = {
        "kind": kind,
        "id": sanitize_error_asset_id(asset_id),
        "error_type": error_type or (type(exc).__name__ if exc is not None else "ValueError"),
        "reason": reason or (plain_asset_error_reason(exc) if exc is not None else "定义不可读"),
    }
    if source:
        entry["source"] = source
    if errors is not None:
        errors.append(entry)
    return entry


# LLM: ID永远是单个路径段，禁止绝对路径、分隔符及点目录；不从metadata取得路径。
# 函数用途: 校验资产ID或入口文件名，返回原字符串。
def safe_asset_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("资产ID必须是1至128位安全标识符")
    return value


# LLM: Unicode只用于逻辑名称，绝不代替safe_asset_id作为磁盘路径校验；不strip或清洗身份。
# 函数用途: 校验中文等原生Skill名称，拒绝分隔符、点穿越和控制字符。
def _skill_reference_part(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\w[\w.-]{0,127}", value) or ".." in value:
        raise ValueError("技能名称必须是1至128位安全逻辑标识符")
    return value


# LLM: 技能来源是逻辑命名域，名称可为Unicode；脚本/工作流目录仍只认严格safe_asset_id。
# 函数用途: 校验裸技能名和准确来源引用，保留原始身份。
def valid_skill_reference(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("技能引用必须是字符串")
    parts = value.split(":")
    if len(parts) == 1:
        return _skill_reference_part(value)
    if len(parts) == 2 and parts[0] in {"owner", "workspace", "shared", "builtin", "learned"}:
        _skill_reference_part(parts[1])
    elif len(parts) == 3 and parts[0] == "plugin":
        _skill_reference_part(parts[1])
        _skill_reference_part(parts[2])
    else:
        raise ValueError("技能引用来源或形状无效")
    return value


# LLM: 仅为已发现的名称派生安全资产键，不作为外部逻辑引用校验或磁盘路径授权。
# 函数用途: 为Unicode等名称生成与技能目录投影一致的确定性安全ID。
def skill_asset_id(name):
    try:
        return safe_asset_id(name)
    except ValueError:
        if not isinstance(name, str) or not name:
            raise ValueError('Skill名称或ID必须是非空字符串') from None
        slug = re.sub(r'[^A-Za-z0-9_.-]+', '_', name).strip('_.-')[:72] or 'name'
        return f'skill_{slug}_{sha256(name.encode("utf-8")).hexdigest()[:16]}'


# LLM: 先校验来源引用，再为AssetRefs派生安全键；步骤仍保留精确逻辑引用，此键不用于猜物理路径。
# 函数用途: 为工作流依赖摘要取得严格ASCII的技能资产键。
def canonical_skill_name(value: str) -> str:
    return skill_asset_id(valid_skill_reference(value).rsplit(":", 1)[-1])


# LLM: 只表示_write正常返回后的读回失败，不能包装写入自身异常。
# 类用途: 区分已提交但无法确认读回与提交前失败。
class AssetPostCommitReadbackError(RuntimeError):
    pass


# LLM: 缺失目标版本为0，旧记录缺revision也为0；只能在同一资产写锁内调用，调用者身份另行校验。
# 函数用途: 校验目标CAS，返回下一次持久化版本。
def next_asset_revision(previous, expected_revision=None):
    current = previous.get('revision', 0) if previous is not None else 0
    if type(current) is not int or current < 0:
        raise ValueError('资产revision损坏')
    if expected_revision is not None:
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('expected_revision必须是非负整数')
        if expected_revision != current:
            raise ValueError(f'ASSET_REVISION_CONFLICT: expected={expected_revision}, actual={current}')
    return current + 1


# LLM: POSIX沿用dir_fd打开后关闭；缺少dir_fd的平台（Windows）走_portable_directory逐段lstat拒绝链接与非目录。
# 函数用途: 统一校验或按需创建受管子目录，避免Windows上os.open打开目录报PermissionError。
def _verify_directory_beneath(root, parts=(), *, create=False):
    _validate_relative_parts(parts, allow_empty=True)
    if not _supports_dir_fd():
        return _portable_directory(root, parts, create=create)
    os.close(open_directory_beneath(root, parts, create=create))
    return Path(root).joinpath(*parts)


# LLM: POSIX走open_readonly_file_beneath；Windows无dir_fd时先逐段校验父目录再lstat核验单链接普通文件。
# 函数用途: 安全打开已存在的只读锁文件描述符，缺失时抛FileNotFoundError。
def _open_readonly_lock_beneath(root, parts):
    if not _supports_dir_fd():
        target = _verify_directory_beneath(root, parts[:-1]) / parts[-1]
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or int(info.st_nlink) != 1:
            raise PermissionError('资产锁不是单链接普通文件')
        return os.open(target, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    return open_readonly_file_beneath(root, parts)


def check_readonly_asset_lock(root, parts, descriptor, *, label='资产锁'):
    """重新打开同名锁，拒绝读取期间出现、消失或被替换的锁。"""
    try:
        current = _open_readonly_lock_beneath(root, parts)
    except FileNotFoundError:
        if descriptor is not None:
            raise BlockingIOError(f'{label}已消失，请重试') from None
        return
    try:
        if descriptor is None:
            raise BlockingIOError(f'{label}已出现，请重试')
        before, after = os.fstat(descriptor), os.fstat(current)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise BlockingIOError(f'{label}已变化，请重试')
    finally:
        os.close(current)


# LLM: 只有显式写操作可调用create=True；逐段从授权workspace打开.agent，不resolve内部链接。
# 函数用途: 校验或创建项目资产根，冷读缺失时仅返回词法位置。
def workspace_asset_home(workspace_root, *, create=False):
    root = Path(os.path.abspath(workspace_root))
    try:
        _verify_directory_beneath(root, ('.agent',), create=create)
    except FileNotFoundError:
        if create:
            raise
    return root / '.agent'


# LLM: 仅线程本地记录已持锁根，防止Scheduler恢复递归取同一flock；它不是身份、权限或跨线程锁。
# 函数用途: 判断当前同步调用栈是否已持有此资产根锁。
def asset_root_lock_held(home):
    return str(Path(home).absolute()) in getattr(_ASSET_LOCK_CONTEXT, 'roots', ())


_ASSET_LOCK_CONTEXT = threading.local()
# 写者闸门锁：写者持根线程锁后非阻塞拿不到根文件锁时才建出并持它再等根文件锁，读者只穿过不停留；macOS flock 无写者优先，没有闸门时连续读者会饿死写者。
_ASSET_TURNSTILE_PARTS = ('.asset-batch.turnstile.lock',)
# 根锁文件同时充当跨进程资产代次标记：写者退出前刷新其时间戳，读者只 stat 不取锁。
_ASSET_GENERATION_MARKER_PARTS = ('.asset-batch.lock',)
_UTIME_CAN_NOFOLLOW = os.utime in os.supports_follow_symlinks
_ASSET_GENERATION_LOCK = threading.Lock()
_ASSET_WRITER_MARKERS = {}
# 进程内单调序号只在真实提交时分配，淘汰不影响其它根的代次。
_ASSET_GENERATION = 0
# （根绝对路径, 集合名或 None=整根）-> 最近一次推进取得的序号；按最久未推进淘汰。
_ASSET_ROOT_GENERATIONS: OrderedDict = OrderedDict()
# 进程内代次用于诊断，缓存以跨进程实际提交标记核对新旧。
_ASSET_ROOT_GENERATION_MAX_ENTRIES = 4096
# 读者在写者闸门上礼让的最长秒数：超过就不再等、直接去取根共享锁，避免跨根读写互等成环；调用链截止点更早时以截止点为准。
_ASSET_TURNSTILE_PASS_MAX_SECONDS = 2.0
# 当前调用链取资产根锁（闸门/根读/根写）的单调钟绝对截止点；None 表示照旧无限等待。
_ASSET_LOCK_DEADLINE: ContextVar[float | None] = ContextVar('asset_lock_deadline', default=None)
# 有界取共享锁时非阻塞重试的最长退避秒数。
_ASSET_LOCK_POLL_MAX_SECONDS = 0.016
# 本进程内同时在同一资产根共享锁内读取的线程上限：60 个读者线程同时在锁内逐个读文件时，GIL 交接把每段拉长到秒级，
#   超过写者闸门礼让上限，写者就再也等不到存量读者读完。其余读者在进程内排队，排队时不持任何文件锁。
_ASSET_ROOT_READERS_PER_PROCESS_COUNT = 2
# 资产根绝对路径 -> [进程内读者闸, 正在使用该闸的线程数]；引用归零即删，表项数不超过正在读的根数。
_ASSET_READ_GATES: dict[str, list] = {}
_ASSET_READ_GATES_LOCK = threading.Lock()

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows 沿原首字节锁协议
    _fcntl = None


# LLM: 只表示在调用方给定的截止点前没取到资产根锁；不是损坏或权限失败，调用方据此跳过本拍而不是改写数据。
# 类用途: 有界取资产根锁超时。
class AssetLockBusy(BlockingIOError):
    pass


# LLM: 截止点随 contextvar 只作用于当前调用链，退出即复原；嵌套时取更早的截止点，不放宽外层预算。
# 函数用途: 让一段调用里所有资产根锁的取锁等待共用一个截止点。
@contextmanager
def bounded_asset_locks(deadline_s):
    outer = _ASSET_LOCK_DEADLINE.get()
    token = _ASSET_LOCK_DEADLINE.set(deadline_s if outer is None else min(outer, deadline_s))
    try:
        yield
    finally:
        _ASSET_LOCK_DEADLINE.reset(token)


# 有截止点时沿原平台锁协议非阻塞尝试，根、闸门与集合共享同一预算。
# 函数用途: 按当前调用链预算取共享 flock。
def flock_shared_bounded(descriptor):
    deadline_s = _ASSET_LOCK_DEADLINE.get()
    if deadline_s is None:
        _flock_shared_descriptor(descriptor)
        return
    delay = 0.001
    while True:
        try:
            if _fcntl is None:
                _flock_descriptor(descriptor, blocking=False)
            else:
                _fcntl.flock(descriptor, _fcntl.LOCK_SH | _fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline_s - time.monotonic()
            if remaining <= 0:
                raise AssetLockBusy('资产根锁繁忙') from None
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _ASSET_LOCK_POLL_MAX_SECONDS)


# LLM: 进程内代次按（根, 集合）分开推进，只在该根该集合真实改动的成功提交后变化；整根推进（未声明改动范围的写者）对该根
#   所有集合生效；从未推进或已被淘汰的条目报0。
#   跨进程写者靠根锁文件时间戳（asset_generation_marker）。
# 函数用途: 返回本进程某资产根某集合的写代次，供列表缓存判定是否有真实改动提交过。
def asset_root_generation(root, collection):
    key = str(Path(root).absolute())
    with _ASSET_GENERATION_LOCK:
        return max(_ASSET_ROOT_GENERATIONS.get((key, None), 0),
                   _ASSET_ROOT_GENERATIONS.get((key, collection), 0))


# LLM: 写者在持本根锁期间真的改了字节（写入、删除、恢复）时调用；collection 为改动所在集合，None 表示整根。
#   只记在本线程当前持有的这个根上；未持锁时什么都不做。声明跟踪改动的提交据此决定推进哪些代次，没有记录就不推进。
# 函数用途: 记录本次根锁事务确有改动及改动所在集合。
def note_asset_root_changed(home, collection=None, asset_id=None):
    marks = getattr(_ASSET_LOCK_CONTEXT, 'changes', {}).get(str(Path(home).absolute()))
    if marks is not None:
        if collection not in marks:
            marks[collection] = set() if asset_id is not None else None
        if asset_id is None:
            marks[collection] = None
        elif marks[collection] is not None:
            marks[collection].add(asset_id)


def _merge_asset_changes(target, source):
    for collection, ids in source.items():
        if collection not in target or ids is None:
            target[collection] = ids
        elif target[collection] is not None:
            target[collection].update(ids)


# LLM: 只 lstat 不打开、不取锁、不创建；缺失记 None，出现/换 inode/时间戳变化都算新代次。
# 函数用途: 取得一个资产根的跨进程写代次标记。
def asset_generation_marker(root, *, dir_fd=None):
    target = Path(root).joinpath(*_ASSET_GENERATION_MARKER_PARTS) if dir_fd is None else _ASSET_GENERATION_MARKER_PARTS[0]
    try:
        info = os.stat(target, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def asset_writer_holds_generation(root, marker):
    key = str(Path(root).absolute())
    with _ASSET_GENERATION_LOCK:
        return key in _ASSET_WRITER_MARKERS and _ASSET_WRITER_MARKERS[key] == marker


# 函数用途: 写提交时发布脱敏资产目录；失败只吞掉，不影响已完成的写入。
def _publish_asset_catalog(home, previous_marker, changes):
    from .workspace_assets import publish_asset_catalog

    try:
        publish_asset_catalog(home, previous_marker, changes)
    except (OSError, ValueError, TypeError) as exc:
        logging.getLogger(__name__).warning('ASSET_CATALOG_PUBLISH_FAILED error=%s; canonical commit retained',
                                            type(exc).__name__)


# LLM: 只在仍持根锁、且本次提交成功并确有改动时调用：为改动的集合（None 为整根）各取下一个序号，再刷新根锁文件时间戳；
#   平台不支持不跟随链接的 utime 时只靠进程内代次与缓存 TTL。
# 函数用途: 宣告本根（或其中若干集合）已有真实写入，使所有进程的列表缓存失效。
def _bump_asset_generation(home, collections=None):
    global _ASSET_GENERATION

    key = str(Path(home).absolute())
    with _ASSET_GENERATION_LOCK:
        for collection in (None,) if collections is None else sorted(collections):
            _ASSET_GENERATION += 1
            _ASSET_ROOT_GENERATIONS[(key, collection)] = _ASSET_GENERATION
            _ASSET_ROOT_GENERATIONS.move_to_end((key, collection))
        while len(_ASSET_ROOT_GENERATIONS) > _ASSET_ROOT_GENERATION_MAX_ENTRIES:
            _ASSET_ROOT_GENERATIONS.popitem(last=False)
    if _UTIME_CAN_NOFOLLOW:
        try:
            os.utime(Path(home).joinpath(*_ASSET_GENERATION_MARKER_PARTS), follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass


# LLM: 同线程已在读或写本根时不再穿闸门：嵌套读若在等待中的写者闸门上排队，会与该写者等本线程释放根锁互锁。
#   只打开已有闸门，缺失直接放行；取到共享锁立即释放，绝不创建或改权限。礼让有上限（见 _ASSET_TURNSTILE_PASS_MAX_SECONDS），
#   不同根之间读写交错也不会因闸门互等成环。
# 函数用途: 读者取根共享锁前让位于已在排队的写者。
def pass_asset_writer_turnstile(root):
    key = str(Path(root).absolute())
    if key in getattr(_ASSET_LOCK_CONTEXT, 'roots', ()) or key in getattr(_ASSET_LOCK_CONTEXT, 'reading', ()):
        return
    try:
        descriptor = _open_readonly_lock_beneath(root, _ASSET_TURNSTILE_PARTS)
    except FileNotFoundError:
        return
    outer = _ASSET_LOCK_DEADLINE.get()
    limit = time.monotonic() + _ASSET_TURNSTILE_PASS_MAX_SECONDS
    try:
        with bounded_asset_locks(limit):
            flock_shared_bounded(descriptor)
        _funlock_descriptor(descriptor)
    except AssetLockBusy:
        # 闸门只是写者优先的礼让：调用链自己的截止点到了照常报忙；只是礼让上限到了就不再等，直接去取根共享锁。
        if outer is not None and outer <= limit:
            raise
    finally:
        os.close(descriptor)


# LLM: 只限本进程同一根的并发共享锁读者数，不改跨进程语义；线程已持（读或写）任一资产根时直接放行，
#   不在进程内排队，避免跨根嵌套读互等成环。排队受调用链截止点约束，超时抛 AssetLockBusy；闸表按引用计数回收。
# 函数用途: 在取根共享锁之前限制本进程同时读取同一资产根的线程数。
@contextmanager
def asset_root_read_gate(root):
    if getattr(_ASSET_LOCK_CONTEXT, 'roots', ()) or getattr(_ASSET_LOCK_CONTEXT, 'reading', ()):
        yield
        return
    key = str(Path(root).absolute())
    with _ASSET_READ_GATES_LOCK:
        entry = _ASSET_READ_GATES.get(key)
        if entry is None:
            entry = _ASSET_READ_GATES[key] = [threading.BoundedSemaphore(_ASSET_ROOT_READERS_PER_PROCESS_COUNT), 0]
        entry[1] += 1
    try:
        deadline_s = _ASSET_LOCK_DEADLINE.get()
        if deadline_s is None:
            entry[0].acquire()
        elif not entry[0].acquire(timeout=max(0.0, deadline_s - time.monotonic())):
            raise AssetLockBusy('资产根读者排队超时')
        try:
            yield
        finally:
            entry[0].release()
    finally:
        with _ASSET_READ_GATES_LOCK:
            entry[1] -= 1
            if entry[1] == 0 and _ASSET_READ_GATES.get(key) is entry:
                del _ASSET_READ_GATES[key]


# LLM: 仅线程本地记录正在读的根，给闸门判定嵌套读；不是身份、权限或跨线程锁。
# 函数用途: 在一次根共享锁读取期间标记当前线程正在读此根。
@contextmanager
def asset_root_reading(root):
    previous = getattr(_ASSET_LOCK_CONTEXT, 'reading', ())
    _ASSET_LOCK_CONTEXT.reading = (*previous, str(Path(root).absolute()))
    try:
        yield
    finally:
        _ASSET_LOCK_CONTEXT.reading = previous


# LLM: 本进程写者先在根线程锁上排队，排队期间不开任何描述符；拿到后非阻塞试根文件锁，无争用一次拿到，不碰闸门、
#   不在根下多建文件（小 owner 根的目录项数与配额前台扫描口径不变）。根文件锁被占（读者持共享锁或别的进程写者在内）
#   才建出并持闸门再等根文件锁。闸门只在持根线程锁时进入，锁序为 根线程锁→闸门→根文件锁。
# 函数用途: 按写者闸门协议取得资产根排他锁，压进调用方的 ExitStack。
def _enter_asset_root_locks(locks, home, options):
    locks.enter_context(locked_json_path(
        home / '.asset-batch', on_file_busy=lambda: locked_json_path(home / '.asset-batch.turnstile', **options),
        **options))


# LLM: 普通写、Scheduler写和批量写共用根锁；恢复前标记当前线程，退出复原，保持根线程锁→闸门→根文件锁→canonical锁序。
#   deadline_s（缺省取 bounded_asset_locks 的截止点）为单调钟绝对截止点，闸门与根锁共用，超时抛 AssetLockBusy 且不留任何锁。
#   只发布已提交且确有字节改动的集合，空转与回滚不推进代次。
# 函数用途: 为一次可写资产操作取得跨进程事务协调权。
@contextmanager
def asset_root_lock(home, *, deadline_s=None):
    from .workspace_assets import _recover_batch

    _verify_directory_beneath(home, ())
    deadline_s = _ASSET_LOCK_DEADLINE.get() if deadline_s is None else deadline_s
    options = {} if deadline_s is None else {'deadline_s': deadline_s}
    with ExitStack() as locks:
        try:
            _enter_asset_root_locks(locks, home, options)
        except BlockingIOError as exc:
            if deadline_s is None or isinstance(exc, AssetLockBusy):
                raise
            raise AssetLockBusy('资产根锁繁忙') from exc
        key = str(Path(home).absolute())
        previous = getattr(_ASSET_LOCK_CONTEXT, 'roots', ())
        _ASSET_LOCK_CONTEXT.roots = (*previous, key)
        changes = getattr(_ASSET_LOCK_CONTEXT, 'changes', None)
        if changes is None:
            changes = _ASSET_LOCK_CONTEXT.changes = {}
        outer_marks = changes.get(key)
        marks = changes[key] = {}
        previous_marker = asset_generation_marker(home)
        with _ASSET_GENERATION_LOCK:
            _ASSET_WRITER_MARKERS[key] = previous_marker
        recovered = {}
        committed = False
        try:
            _recover_batch(home)
            recovered, marks = marks, {}
            changes[key] = marks
            yield
            committed = True
        except AssetPostCommitReadbackError:
            committed = True
            raise
        finally:
            try:
                if outer_marks is None:
                    changes.pop(key, None)
                else:
                    changes[key] = outer_marks
                if committed:
                    _merge_asset_changes(recovered, marks)
                if outer_marks is not None:
                    _merge_asset_changes(outer_marks, recovered)
                if recovered:
                    _bump_asset_generation(home, None if None in recovered else recovered)
                    _publish_asset_catalog(home, previous_marker, recovered)
            finally:
                _ASSET_LOCK_CONTEXT.roots = previous
                with _ASSET_GENERATION_LOCK:
                    _ASSET_WRITER_MARKERS.pop(key, None)


# LLM: 超时与运行耗时不是授权；拒绝bool、非有限数和零/负超时。
# 函数用途: 校验脚本和工作流的正超时。
def positive_timeout(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("超时必须是正有限数")
    return value


# LLM: 根只来自可信构造参数；自动发现只认owners祖先，extra按顺序去重，不resolve链接、不创建候选目录。
# 函数用途: 推导默认全局根及额外只读根，排除本Owner自身。
def _global_roots(owner_home, extra_roots):
    if isinstance(extra_roots, (str, bytes, os.PathLike)):
        raise ValueError('extra_roots必须是根目录序列')
    default = next((parent.parent for parent in owner_home.parents if parent.name == 'owners'), None)
    roots = (default, *extra_roots) if default is not None else tuple(extra_roots)
    return tuple(dict.fromkeys(path for root in roots
                               if (path := Path(os.path.abspath(root))) != owner_home))


# LLM: 根由宿主构造传入，payload不能重定位；根锁加集合锁协调批量事务，显式workspace写仍复用canonical格式。
# 类用途: 复用元数据和侧文件的nofollow读取、原子替换、异常回滚与受控删除。
class _AssetStore:
    # LLM: workspace仅登记读取来源，构造器绝不创建.agent；Owner根沿原初始化，来源字段不参与授权。
    # 函数用途: 准备Owner根并登记项目覆盖和额外只读来源。
    def __init__(self, owner_home, collection, filename, *, extra_roots=(), is_admin=False, workspace_root=None):
        self.owner_home = Path(owner_home).absolute()
        self.workspace_root = Path(workspace_root).absolute() if workspace_root is not None else None
        self._global_roots = _global_roots(self.owner_home, extra_roots)
        self._read_only, self.is_admin = False, is_admin is True
        self.owner_home.mkdir(parents=True, exist_ok=True)
        _verify_directory_beneath(self.owner_home, ())
        self.collection, self.filename = collection, filename

    # LLM: is_admin是可信宿主核实后传入的身份事实，不接受1等真值；拒绝发生在任何目录创建前，不从资产正文授权。
    # 函数用途: 显式为管理员构造全局写存储，不再向其它全局根兜底。
    @classmethod
    def for_global_admin(cls, global_root, *, is_admin=True):
        if is_admin is not True:
            raise PermissionError('仅管理员可修改全局脚本或工作流')
        store = cls(global_root, is_admin=True)
        store._global_roots = ()
        return store

    # LLM: 不调用构造器，避免mkdir或权限收紧；内部视图复用同一领域解码，禁止再递归兜底或写入。
    # 函数用途: 为一个明确全局根建立无IO的只读存储视图。
    def _global_view(self, root):
        view = object.__new__(type(self))
        view.owner_home, view.collection, view.filename = root, self.collection, self.filename
        view._read_only, view.is_admin, view._global_roots = True, False, ()
        view.workspace_root = None
        return view

    # LLM: 只接受显式target_scope，忽略描述符中的来源路径；返回写视图不回退到其它来源。
    # 函数用途: 为保存和删除选择实际Owner或项目写根。
    def _target_store(self, target_scope):
        if target_scope == 'owner':
            return self
        if target_scope != 'workspace' or self.workspace_root is None or self._read_only:
            raise ValueError('workspace写入必须显式提供workspace_root与target_scope')
        view = self._global_view(workspace_asset_home(self.workspace_root, create=True))
        view._read_only = False
        view._scope_workspace = str(self.workspace_root)
        return view

    # LLM: 只读打开同一OS锁，正常或异常退出都核身份；锁变优先报重试、未变保留原读取错误，不创建或chmod。
    # 函数用途: 协调全局只读快照，所有出口均核对锁身份并回收锁和FD。
    @contextmanager
    def _readonly_locked(self):
        try:
            descriptor = _open_readonly_lock_beneath(self.owner_home, (self.collection, '.assets.lock'))
        except FileNotFoundError:
            try:
                yield
            finally:
                self._check_readonly_lock(None)
            return
        try:
            flock_shared_bounded(descriptor)
            try:
                self._check_readonly_lock(descriptor)
                yield
            finally:
                try:
                    self._check_readonly_lock(descriptor)
                finally:
                    _funlock_descriptor(descriptor)
        finally:
            os.close(descriptor)

    def _check_readonly_lock(self, descriptor):
        check_readonly_asset_lock(self.owner_home, (self.collection, '.assets.lock'), descriptor, label='全局资产锁')

    # LLM: 写者先取跨资产根锁再取原集合锁；全局只读视图只打开已有锁且拒绝未完成批量，不创建或chmod。
    # 函数用途: 为领域存储提供与实际来源匹配的读写临界区。
    @contextmanager
    def _locked(self):
        if self._read_only:
            with self._readonly_locked():
                if read_bytes_beneath(self.owner_home, ('.asset-batch.json',), max_bytes=MAX_ASSET_BYTES * 16) is not None:
                    raise ValueError('资产批量事务未提交，请显式写操作恢复')
                yield
            return
        _verify_directory_beneath(self.owner_home, (self.collection,), create=True)
        # 存储的所有写入都经 _put 记下改动，只读与无改动的事务不推进代次。
        with asset_root_lock(self.owner_home):
            with locked_json_path(self.owner_home / self.collection / ".assets"):
                yield

    # LLM: 只在Owner确认缺失并释放其锁后调用；顺序查根且首命中返回，坏记录明确失败，不使用真假值判缺失。
    # 函数用途: 读取只读全局资产并标记真实来源。
    def _global_get(self, asset_id):
        for root in self._global_roots:
            view = self._global_view(root)
            with view._locked():
                record = view._get(asset_id)
                if record is not None:
                    return view._mark_global(record)
        return None

    # LLM: 普通列表复用领域读取；脚本子类覆写为仅元数据，不读取代码或执行资产。
    # 函数用途: 取得一条列表投影，默认适用于工作流定义。
    def _list_entry(self, asset_id):
        return self._get(asset_id)

    # LLM: 不重试或补写，保留读取故障cause；中断及BaseException继续传播。
    # 函数用途: 为已提交资产提供类型明确的读回失败。
    def _readback_after_commit(self, asset_id):
        try:
            record = self._get(asset_id)
            if record is None:
                raise FileNotFoundError("已提交资产读回缺失")
            return record
        except InterruptedError:
            raise
        except Exception as exc:
            raise AssetPostCommitReadbackError(f"资产{asset_id}提交后读回失败") from exc

    def _asset_kind(self) -> str:
        if self.collection == "scripts":
            return "script"
        if self.collection == "workflows":
            return "workflow"
        return self.collection.rstrip("s")

    # LLM: 排除已由高优先级根认领的ID后才读取，避免低优先级坏记录击穿Owner遮蔽；单条损坏只记错不清空整表。
    # 函数用途: 锁内按ID收集当前根的列表条目。
    def _local_records(self, excluded=(), *, errors=None, failed_ids=None):
        try:
            candidate_ids = self._ids(excluded=excluded, errors=errors, failed_ids=failed_ids)
        except TypeError:
            candidate_ids = self._ids()
        records = {}
        for asset_id in candidate_ids:
            if asset_id in excluded:
                continue
            try:
                record = self._list_entry(asset_id)
            except _FATAL_ASSET_READ_ERRORS:
                raise
            except (OSError, ValueError, TypeError, KeyError) as exc:
                if errors is None:
                    raise
                record_asset_load_error(errors, kind=self._asset_kind(), asset_id=asset_id, exc=exc)
                if failed_ids is not None:
                    failed_ids.add(asset_id)
                continue
            if record is not None:
                records[asset_id] = record
        return records

    # LLM: 调用方已释放Owner锁，各全局根逐个取锁，不形成跨根锁环；高优先级坏记录同样遮蔽同名低优先级记录。
    # 函数用途: 合并Owner和全局列表，同ID保留第一份并按ID稳定排序。
    def _merge_globals(self, records, *, errors=None, failed_ids=None):
        claimed = set(records) | set(failed_ids or ())
        for root in self._global_roots:
            view = self._global_view(root)
            with view._locked():
                layer_failed = set()
                for asset_id, record in view._local_records(claimed, errors=errors, failed_ids=layer_failed).items():
                    records[asset_id] = view._mark_global(record)
                    claimed.add(asset_id)
                claimed.update(layer_failed)
                if failed_ids is not None:
                    failed_ids.update(layer_failed)
        return [records[asset_id] for asset_id in sorted(records)]

    # LLM: 严格nofollow读取包含单链接普通文件检查，缺失返回None；损坏不吞掉。
    # 函数用途: 安全读取资产目录中的有界文本，不创建目录。
    def _text(self, asset_id, filename):
        parts = (self.collection, safe_asset_id(asset_id), safe_asset_id(filename))
        limit = MAX_ASSET_BYTES * 16 if filename == TRANSACTION_FILE else MAX_ASSET_BYTES
        value = read_bytes_beneath(self.owner_home, parts, max_bytes=limit)
        return value.decode("utf-8") if value is not None else None

    # LLM: Owner原锁下先恢复；只读全局不能恢复写，遇未提交事务明确失败交管理员处理；ID匹配和严格JSON保持。
    # 函数用途: 按来源安全读取权威元数据，不将全局读取变成隐式修复。
    def _read(self, asset_id):
        if self._read_only:
            if self._text(asset_id, TRANSACTION_FILE) is not None:
                raise ValueError('全局资产事务未提交，请管理员恢复')
        else:
            self._recover(asset_id)
        text = self._text(asset_id, self.filename)
        if text is None:
            return None
        payload = json.loads(text)
        if not isinstance(payload, dict) or payload.get("id") != asset_id:
            raise ValueError("资产元数据ID与目录不匹配")
        return payload

    # LLM: 全局只读视图禁止所有叶写入；写根仍复用原nofollow临时文件+fsync+rename，None仅删管理叶。
    # 函数用途: 在已持锁的可写根保存或清除侧文件。
    def _put(self, asset_id, filename, content):
        if self._read_only:
            raise PermissionError('全局资产视图只读')
        parts = (self.collection, safe_asset_id(asset_id), safe_asset_id(filename))
        if content is None:
            unlink_file_beneath(self.owner_home, parts)
        else:
            write_text_atomic_beneath(self.owner_home, parts, content)

    # LLM: root/canonical锁下先保护已提交前像并冻结候选证据，再写undo；提交后历史失败只保留发表债务。
    # 函数用途: 在根锁及集合锁下发布元数据和侧文件，失败或重启恢复一致旧版。
    def _write(self, payload, side_files=None):
        if self.collection in ('scripts', 'workflows'):
            from .asset_metadata import normalize_member_of, normalize_trigger_matchers
            metadata = dict(payload.get('metadata', {}))
            for key, normalize in (('member_of', normalize_member_of), ('trigger_matchers', normalize_trigger_matchers)):
                if key in metadata:
                    metadata[key] = normalize(metadata[key])
            payload = {**payload, 'metadata': metadata}
        asset_id = safe_asset_id(payload["id"])
        workspace = getattr(self, '_scope_workspace', '')
        before = self._read(asset_id)
        payload = {**payload, 'revision': next_asset_revision(before),
                   'scope_layer': 'workspace' if workspace else 'owner',
                   'source_scope': 'workspace' if workspace else 'owner', 'workspace_root': workspace}
        updates = dict(side_files or {})
        updates[self.filename] = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        for content in updates.values():
            if content is not None and len(content.encode("utf-8")) > MAX_ASSET_BYTES:
                raise ValueError("资产文件超过安全读取字节预算")
        previous = {name: self._text(asset_id, name) for name in updates}
        journal = json.dumps({"schema_version": "asset_transaction.v1", "previous": previous}, ensure_ascii=False)
        if len(journal.encode("utf-8")) > MAX_ASSET_BYTES * 16:
            raise ValueError("资产事务恢复记录过大")
        from .version_hook import prepare_commit, protect_preimage
        protect_preimage(self, before)
        prepare_commit(self, payload, previous, updates)
        self._put(asset_id, TRANSACTION_FILE, journal)
        try:
            for name, content in updates.items():
                self._put(asset_id, name, content)
            self._put(asset_id, TRANSACTION_FILE, None)
        except BaseException:
            self._recover(asset_id)
            raise
        if any(content != previous[name] for name, content in updates.items()):
            note_asset_root_changed(self.owner_home, self.collection, asset_id)
        result = self._history_notify('save', payload=payload, previous=previous, updates=updates)
        from .version_hook import acknowledge_callback
        acknowledge_callback(self, result)

    # LLM: 事务完成后才通知，导入与回调异常不进入undo，也不伪装canonical保存失败。
    # 函数用途: 非致命通知历史旁账并向已有工具上下文回报失败。
    def _history_notify(self, action, *, asset_id=None, payload=None, previous=None, updates=None):
        try:
            from .version_hook import record_committed, record_deleted
            if action == 'delete':
                return record_deleted(self, asset_id)
            return record_committed(self, payload, previous, updates)
        except Exception as exc:
            module = sys.modules.get(f'{__package__}.version_hook')
            variable = getattr(module, '_VERSION_OPERATION', None)
            state = variable.get() if variable is not None else None
            receipt = {'recorded': False, 'error_code': getattr(exc, 'code', 'TOOL_EXECUTION_FAILED')}
            if state is not None:
                state['recording'] = receipt
            logging.getLogger(__name__).warning('asset history callback failed: %s', type(exc).__name__)
            return receipt

    # LLM: 只读固定undo叶，先校验全部恢复名和值再写；恢复再失败保留undo，下次读取仍拒绝混合版本。
    # 函数用途: 锁内恢复进程中断的保存，全部旧叶恢复后才删除事务记录。
    def _recover(self, asset_id):
        text = self._text(asset_id, TRANSACTION_FILE)
        if text is None:
            return
        journal = json.loads(text)
        if not isinstance(journal, dict) or set(journal) != {"schema_version", "previous"} or journal["schema_version"] != "asset_transaction.v1":
            raise ValueError("损坏的资产事务记录")
        previous = journal["previous"]
        if not isinstance(previous, dict) or self.filename not in previous or len({str(key).casefold() for key in previous}) != len(previous):
            raise ValueError("无效资产恢复目标")
        for name, content in previous.items():
            safe_asset_id(name)
            if name.casefold() == TRANSACTION_FILE or content is not None and (not isinstance(content, str) or len(content.encode("utf-8")) > MAX_ASSET_BYTES):
                raise ValueError("无效资产恢复文件")
        for name, content in reversed(tuple(previous.items())):
            self._put(asset_id, name, content)
        self._put(asset_id, TRANSACTION_FILE, None)

    # LLM: 不扫Owner外路径，点开头只属于集合内部锁；非法目录名逐项隔离记错，不阻断合法兄弟资产列出。
    # 函数用途: 列出集合中可能存在的安全资产目录ID。
    def _ids(self, *, excluded=(), errors=None, failed_ids=None):
        try:
            names = list_names_beneath(self.owner_home, (self.collection,))
        except FileNotFoundError:
            return []
        valid = []
        for name in sorted(names):
            if name.startswith(".") or name in excluded:
                continue
            try:
                valid.append(safe_asset_id(name))
            except ValueError as exc:
                if errors is None:
                    raise
                record_asset_load_error(errors, kind=self._asset_kind(), asset_id=name, exc=exc)
                if failed_ids is not None:
                    failed_ids.add(sanitize_error_asset_id(name))
        return valid

    # LLM: 删除最后一个canonical副本前必须确认完整历史，未确认的证据不能随目录删除；链接和子目录仍拒绝。
    # 函数用途: 在可写根受控删除单个资产目录，缺失返回False。
    def _delete(self, asset_id):
        if self._read_only:
            raise PermissionError('全局资产视图只读')
        safe_asset_id(asset_id)
        parts = (self.collection, asset_id)
        try:
            names = list_names_beneath(self.owner_home, parts)
        except FileNotFoundError:
            return False
        previous = {name: self._text(asset_id, name) for name in names}
        from .version_hook import protect_preimage
        protect_preimage(self, self._read(asset_id))
        try:
            for name in names:
                self._put(asset_id, name, None)
            if _supports_dir_fd():
                parent = open_directory_beneath(self.owner_home, (self.collection,))
                try:
                    os.rmdir(asset_id, dir_fd=parent)
                finally:
                    os.close(parent)
            else:
                _verify_directory_beneath(self.owner_home, parts).rmdir()
        except BaseException:
            for name, content in previous.items():
                self._put(asset_id, name, content)
            raise
        note_asset_root_changed(self.owner_home, self.collection, asset_id)
        self._history_notify('delete', asset_id=asset_id)
        return True


# LLM: 延迟导出避免descriptor与Store初始化环；只暴露资产服务，不执行发现、写盘或权限检查。
# 函数用途: 为原assets包提供项目覆盖、晋升和批量保存的公共导入口。
def __getattr__(name):
    if name in {'WorkspaceAssetOverlay', 'promote_to_owner', 'commit_asset_batch'}:
        from . import workspace_assets

        return getattr(workspace_assets, name)
    raise AttributeError(name)
