# LLM: 显式维护展示副本；整档验证后删页、TTL先发墓碑，open后立即承担FD清理，不读取模型或业务账本。
# 模块用途: 在原归档根有界合页和按保留策略回收原文，不自动执行生产清理。
from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from itertools import islice
from pathlib import Path
from threading import RLock

from ..common.bounded_read import read_at_most
from ..common.nofollow_fs import open_directory_beneath
from ..common.sharded_dir_routing import (
    clear_legacy_flat_empty_mark,
    confirm_and_mark_legacy_flat_empty,
    hex_prefix_bucket,
    is_hex_bucket_name,
    legacy_fallback_enabled,
    read_routing_state,
)
from ..memory_store.retention_models import MemoryRetentionPolicy
from .display_archive import (
    _ARCHIVE_ID,
    _MAX_PAGE_BYTES,
    DISPLAY_BUNDLE_SCHEMA,
    DisplayArchiveError,
    _bundle_limit,
    _fdopen_owned,
    _validate_bundle,
    _validate_page_rows,
    validate_display_archive_reference,
)

_PAGE_NAME = re.compile(r"(?:0|[1-9][0-9]*)\.json\Z")
# 展示归档维护将保留天数换算为秒所用的每日秒数。
_DISPLAY_ARCHIVE_DAY_SECONDS = 86400
# 每个处理名额最多枚举16个目录项，跳过与非UUID名称同样消耗扫描预算。
_DISPLAY_ARCHIVE_SCAN_MULTIPLIER_ENTRIES = 16
# 小批维护至少允许枚举64项，避免少量未到期归档挡住本批有效工作。
_DISPLAY_ARCHIVE_MIN_SCAN_BUDGET_ENTRIES = 64
# 只读探测须能判空全部256个空桶，但仍对无关条目设硬上限。
_DISPLAY_ARCHIVE_PROBE_BUDGET_ENTRIES = 512

# 只保留有限个目录/操作的内存进度；新进程从归档根父目录的游标文件恢复，不向归档目录写游标文件。
_scan_cursors: OrderedDict[tuple[int, int, str], int] = OrderedDict()
# 活状态保存(迭代器, 剩余重放量)和实际位置；位置须与_scan_cursors一致才可续读，重放也消耗原扫描预算。
_live_scans: OrderedDict[tuple[int, int, str], tuple[ExitStack, object, int]] = OrderedDict()
# 各目录/操作按所属owner维护周期计算的单调时钟截止时间；其它owner的调用次数不缩短其续扫寿命。
_scan_recent: OrderedDict[tuple[int, int, str], float] = OrderedDict()
_scan_waiting: set[tuple[int, int, str]] = set()
_scan_cursor_lock = RLock()
_CURSOR_FILE = ".display_archives.cursor.json"


# LLM: 维护只接受Store或明确的会话存储根；不猜Home路径，根缺失不新建。
# 函数用途: 取得显示归档根，兼容直接传入display_archives目录。
def _root(value) -> Path:
    storage = getattr(value, "storage", None)
    root = Path(storage.root if storage is not None else value)
    return root if root.name == "display_archives" else root / "display_archives"


# LLM: 非有限时间与负预算在任何文件修改前拒绝，max为0允许显式停用本次维护。
# 函数用途: 统一校验调用方的时钟、天数和处理上限。
def _options(now, days, maximum):
    now = time.time() if now is None else now
    if (type(now) not in (int, float) or not math.isfinite(now)
            or any(type(day) not in (int, float) or not math.isfinite(day) or day < 0 for day in days)
            or type(maximum) is not int or maximum < 0):
        raise ValueError("维护时间、期限或批次上限无效")
    return now


# LLM: 仅POSIX严格dirfd维护；在根目录inode上非阻塞flock串行两种维护，不增每档锁文件。
# 函数用途: 固定归档根并取得本次维护锁，退出释放全部描述符。
@contextmanager
def _locked_root(root):
    import fcntl
    fd = open_directory_beneath(root, (), require_dir_fd=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


# LLM: 从固定父FD打开并核一次fstat；open成功后任一校验异常都关闭FD，成功才转交调用者。
# 函数用途: 固定一个待维护的UUID目录。
def _open_directory(parent, name):
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(before.st_mode):
        raise OSError("归档目录形状无效")
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        opened = os.fstat(fd)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError("归档目录已变更")
        return fd
    except BaseException:
        os.close(fd)
        raise


# LLM: 普通单链接叶前后stat一致且有界；fdopen构造前也承担关闭责任，返回stat供删除复核。
# 函数用途: 在同一归档描述符下读取JSON与其文件身份。
def _read(fd, name, limit):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with _fdopen_owned(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise ValueError("归档叶形状或大小无效")
        raw = read_at_most(stream, limit + 1)
        after = os.fstat(stream.fileno())
    if len(raw) > limit or _signature(before) != _signature(after):
        raise ValueError("归档叶读取期间变化")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("归档JSON必须是对象")
    return value, before


# LLM: 精确inode、字节数和修改时间用于删除前复核，不按正文或文件名猜身份。
# 函数用途: 构造普通叶的变更签名。
def _signature(value):
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


# LLM: 同目录0600临时叶刷盘后replace；fdopen失败关闭裸FD，失败不删原页并清理临时名。
# 函数用途: 原子发表合页或过期墓碑并清理自己的临时文件。
def _replace(fd, name, raw):
    temporary = f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with _fdopen_owned(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            old = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            old = None
        if old is not None and (not stat.S_ISREG(old.st_mode) or old.st_nlink != 1):
            raise OSError("拒绝替换链接或特殊文件")
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass


# LLM: 删除只针对已读回身份且仍普通单链接的叶；缺失是幂等成功，变化则保留。
# 函数用途: 清理被完整替代的单页或已过期载荷。
def _unlink(fd, name, expected):
    try:
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1 or _signature(current) != _signature(expected):
        raise OSError("归档叶删除前变化")
    os.unlink(name, dir_fd=fd)


# LLM: 磁盘manifest允许TTL附加字段，但调用引用仍严格六字段；页数与计数必须为非负整数。
# 函数用途: 校验当前归档身份和索引。
def _manifest(fd, archive_id):
    value, metadata = _read(fd, "manifest.json", 4096)
    reference = {key: value[key] for key in ("schema", "archive_id", "thread_id", "page_count", "row_count", "char_count")}
    validate_display_archive_reference(reference)
    if (value["archive_id"] != archive_id or type(value["page_count"]) is not int or value["page_count"] < 1
            or any(type(value[key]) is not int or value[key] < 0 for key in ("row_count", "char_count"))):
        raise ValueError("归档索引无效")
    return value, metadata


# LLM: 删除目录前核根下该名称仍指向本次打开inode，rmdir本身只接受空目录，不跟随链接。
# 函数用途: 安全回收已清空的UUID目录并刷盘。
def _remove_directory(root, fd, archive_id):
    actual = os.stat(archive_id, dir_fd=root, follow_symlinks=False)
    opened = os.fstat(fd)
    if not stat.S_ISDIR(actual.st_mode) or (actual.st_dev, actual.st_ino) != (opened.st_dev, opened.st_ino):
        raise OSError("存根目录删除前变化")
    os.rmdir(archive_id, dir_fd=root)
    os.fsync(root)


# LLM: 单档合页大小受读接口上限约束；已有bundle仅在逐页匹配后用于崩溃续清理。
# 函数用途: 无损发表合页并删除已替代的独立页，返回是否回收了页文件。
def _compact(fd, manifest):
    count = manifest["page_count"]
    limit = _bundle_limit(count)
    if count > limit // 2:
        raise ValueError("合页页数超出有界容量")
    try:
        bundle, _ = _read(fd, "pages_bundle.json", limit)
    except FileNotFoundError:
        bundle = None
    pages = _validate_bundle(bundle, manifest) if bundle is not None else []
    originals = []
    total_bytes = 0
    for index in range(count):
        try:
            value, metadata = _read(fd, f"{index}.json", _MAX_PAGE_BYTES)
        except FileNotFoundError:
            if bundle is None:
                raise
            continue
        rows = value.get("rows")
        _validate_page_rows(rows)
        total_bytes += metadata.st_size
        if total_bytes > limit:
            raise ValueError("原页累计超过合页预算")
        if bundle is not None and pages[index] != rows:
            raise ValueError("原页与合页不同")
        if bundle is None:
            pages.append(rows)
        originals.append((f"{index}.json", metadata))
    if not originals:
        return False
    if bundle is None:
        bundle = {"schema": DISPLAY_BUNDLE_SCHEMA, "archive_id": manifest["archive_id"], "thread_id": manifest["thread_id"], "pages": pages}
        raw = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) > limit:
            raise ValueError("合页超过读取上限")
        _replace(fd, "pages_bundle.json", raw)
    readback, _ = _read(fd, "pages_bundle.json", limit)
    if _validate_bundle(readback, manifest) != pages:
        raise ValueError("合页读回不一致")
    for name, metadata in originals:
        _unlink(fd, name, metadata)
    os.fsync(fd)
    return True


# LLM: 只检查当前窗口内的目录项，沿原dirfd与逐档错误合同处理；成功名额耗尽后不多取下一项。
#   续扫迭代器可能给出已被删除的旧名，按已枚举计入预算但不算检查或错误。
# 函数用途: 扫描一个有界窗口，返回实际枚举数、是否达到处理上限及已消失项数。
def _scan_entries(scans, entries, budget, maximum, action, result):
    inspected = vanished = 0
    for name, parent, unsafe_bucket in islice(entries, budget):
        inspected += 1
        if unsafe_bucket:
            result["errors"] += 1
        if parent is None:
            continue
        try:
            fd = _open_directory(parent, name)
        except FileNotFoundError:
            vanished += 1
            if parent == scans.root_descriptor:
                scans.flat_remaining -= 1
            continue
        except OSError:
            result["scanned"] += 1
            result["errors"] += 1
            continue
        result["scanned"] += 1
        try:
            key = action(parent, fd, name)
            result[key or "skipped"] += 1
            if key == "removed" and parent == scans.root_descriptor:
                scans.flat_remaining -= 1
        except (OSError, ValueError, KeyError, DisplayArchiveError):
            result["errors"] += 1
        finally:
            os.close(fd)
        if result["compacted"] + result["expired"] + result["removed"] >= maximum:
            return inspected, True, vanished
    return inspected, False, vanished


# 类用途: 持有同一维护扫描的根、桶和各自迭代器，以及旧布局观察结果。
class _ArchiveScan(ExitStack):
    include_flat = True
    flat_remaining = 0
    root_descriptor: int


# LLM: 桶名、桶中的占位项以及坏桶都消耗预算；每条有效归档仅交给实际父FD处理。
# 函数用途: 惰性枚举两种目录布局，暂停时只持有至多一个桶。
def _archive_scan_entries(descriptor, scans, entries):
    for entry in entries:
        name = entry.name
        if is_hex_bucket_name(name):
            try:
                bucket = _open_directory(descriptor, name)
            except FileNotFoundError:
                yield name, None, False
                continue
            except OSError:
                yield name, None, True
                continue
            try:
                yield name, None, False
                with os.scandir(bucket) as children:
                    for child in children:
                        valid = _ARCHIVE_ID.fullmatch(child.name) and hex_prefix_bucket(child.name) == name
                        yield child.name, bucket if valid else None, False
            finally:
                os.close(bucket)
        elif _ARCHIVE_ID.fullmatch(name):
            scans.flat_remaining += 1
            yield name, descriptor if scans.include_flat else None, False
        else:
            yield name, None, False


# LLM: 独立打开根FD，不延长维护锁；ExitStack按序关闭活桶、根迭代器和根FD。
# 函数用途: 为已锁归档根打开一个可跨调用续读的迭代器。
def _open_scan(root):
    scans = _ArchiveScan()
    descriptor = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=root)
    scans.root_descriptor = descriptor
    scans.callback(os.close, descriptor)
    try:
        entries = scans.enter_context(os.scandir(descriptor))
        archives = _archive_scan_entries(descriptor, scans, entries)
        scans.callback(archives.close)
    except BaseException:
        scans.close()
        raise
    return scans, archives


# LLM: 只有整轮均无剩余平铺项才可标记，写者只创建分桶，因此断点后也不会遗漏新平铺项。
#   已标记却在整轮里看到平铺项（标记之后由旧版本写入或从备份恢复），撤销标记让读者与维护重新看得见它们（T8-03）。
# 函数用途: 使用已完成扫描的根身份发表旧布局退役状态，或撤销已失真的标记。
def _mark_completed_archive_scan(root_path, root_info, scans, result):
    if not scans.include_flat and scans.flat_remaining:
        try:
            clear_legacy_flat_empty_mark(root_path, strategy="hash_prefix_2")
        except BlockingIOError:
            pass
        return
    if result["errors"] or not scans.include_flat or scans.flat_remaining:
        return
    try:
        confirm_and_mark_legacy_flat_empty(
            root_path, strategy="hash_prefix_2",
            is_legacy_entry=lambda entry: bool(_ARCHIVE_ID.fullmatch(entry.name)),
            scanned_root=root_info,
        )
    except BlockingIOError:
        # 同根首次发表进行中，下一轮再写退役标记，无需延长维护锁。
        pass


# LLM: 游标只写归档根父目录下的普通单链接点文件，且父目录中的display_archives须仍是已锁根inode；坏、缺、超出sys.maxsize或身份不符一律视为0。
#   保存失败只放弃跨进程续点，不改变本次维护结果，也不向归档目录写任何文件。
# 函数用途: 为新进程读取（offset为None）或保存某维护操作的续扫偏移。
def _persisted_cursor(root_path, root_info, operation, offset=None):
    identity = [int(root_info.st_dev), int(root_info.st_ino)]
    try:
        parent = open_directory_beneath(root_path.parent, (), require_dir_fd=True)
    except (OSError, ValueError):
        return 0
    try:
        current = os.stat(root_path.name, dir_fd=parent, follow_symlinks=False)
        if [current.st_dev, current.st_ino] != identity:
            return 0
        try:
            saved, _ = _read(parent, _CURSOR_FILE, 4096)
        except (FileNotFoundError, ValueError):
            saved = {}
        value = saved.get(operation)
        loaded = (value[2] if isinstance(value, list) and len(value) == 3 and value[:2] == identity
                  and type(value[2]) is int and 0 <= value[2] <= sys.maxsize else 0)
        if offset is None or offset == loaded:
            return loaded
        saved[operation] = [*identity, offset]
        _replace(parent, _CURSOR_FILE, json.dumps(saved, separators=(",", ":")).encode())
        return offset
    except (OSError, ValueError):
        return 0
    finally:
        os.close(parent)


# LLM: 两个既有维护周期内保留活扫描；显式直调的零周期只在资源清退时沿用原正默认，不启用已停用的日常维护。
#   最近记录最多保留两倍活扫描容量加一；压力下先丢非活元数据，过期时才关闭仍占名额的ExitStack。
# 函数用途: 让停止维护的目录/操作交还迭代器名额和FD，返回该键此前是否仍是本进程活跃键；调用方须持有_scan_cursor_lock。
def _forget_idle_scans(key, idle_seconds):
    now = time.monotonic()
    for idle, deadline in tuple(_scan_recent.items()):
        if deadline > now:
            continue
        del _scan_recent[idle]
        _scan_cursors.pop(idle, None)
        _scan_waiting.discard(idle)
        dropped = _live_scans.pop(idle, None)
        if dropped is not None:
            dropped[0].close()
    known = _scan_recent.pop(key, None) is not None
    _scan_recent[key] = now + 2 * (idle_seconds or MemoryRetentionPolicy.maintenance_interval_seconds)
    for idle in tuple(_scan_recent):
        if len(_scan_recent) <= 2 * 128 + 1:
            break
        if idle not in _live_scans:
            del _scan_recent[idle]
            _scan_cursors.pop(idle, None)
            _scan_waiting.discard(idle)
    return known


# LLM: 原根flock保护同目录维护；游标按真实根inode及操作隔离，同进程保留活迭代器续读，每个枚举项都计入预算，回绕共用同一预算。
#   活迭代器最多128个且不因他键到来被中途淘汰；名额满时新键只从目录头查一个预算窗口、不推进游标，占用者走到目录尾时若有人等待即让出。
#   同进程丢失活迭代器仍从头开新一轮；首次或闲置清退后的持久前缀按预算分次重放，剩余量和实际位置分开保存。
#   一次进程重启可需多片有界恢复；逐片重启无法仅靠标量偏移同时保证固定重放预算和尾部进展。
#   等待键的目录头一窗走到目录尾即已完整查过一轮，退出等待，不再令占用者让出。
# 函数用途: 小批维护从上次位置续扫，避免固定前缀挡住后续可处理归档，也不让续扫代价随偏移线性增长。
def _maintain(value, maximum, action, *, idle_seconds):
    result = {"scanned": 0, "compacted": 0, "expired": 0, "removed": 0, "skipped": 0, "errors": 0, "backlog": 0}
    if maximum == 0:
        return result
    scan_budget = max(_DISPLAY_ARCHIVE_MIN_SCAN_BUDGET_ENTRIES, maximum * _DISPLAY_ARCHIVE_SCAN_MULTIPLIER_ENTRIES)
    root_path = _root(value)
    try:
        with _locked_root(root_path) as root:
            root_info = os.fstat(root)
            include_flat = legacy_fallback_enabled(root_path)
            # 两个闭包都名为action，限定名才区分合页和TTL；身份取已锁住的FD，不重走路径。
            operation = action.__qualname__
            cursor_key = (int(root_info.st_dev), int(root_info.st_ino), operation)
            with _scan_cursor_lock:
                known = _forget_idle_scans(cursor_key, idle_seconds)
                offset = _scan_cursors.get(cursor_key)
                live = _live_scans.pop(cursor_key, None)
                if live is not None and live[2] != offset:
                    live[0].close()
                    live = None
                waiting = live is None and len(_live_scans) >= 128
                if waiting:
                    _scan_waiting.add(cursor_key)
                else:
                    _scan_waiting.discard(cursor_key)
            if waiting:
                # 名额已满：临时迭代器只查目录头一个预算窗口，不改内存或持久游标，等占用者跑完一轮让出。
                scans, entries = _open_scan(root)
                with scans:
                    scans.include_flat = include_flat
                    inspected, hit_limit, _ = _scan_entries(scans, entries, scan_budget, maximum, action, result)
                    if inspected < scan_budget and not hit_limit:
                        _mark_completed_archive_scan(root_path, root_info, scans, result)
                result["backlog"] = int(inspected == scan_budget)
                if inspected < scan_budget and not hit_limit:
                    with _scan_cursor_lock:
                        _scan_waiting.discard(cursor_key)
                return result
            replay = live[1][1] if live is not None else (
                0 if offset is not None or known else _persisted_cursor(root_path, root_info, operation))
            offset = offset if live is not None else 0
            scans, entries = (live[0], live[1][0]) if live is not None else (None, None)
            try:
                if scans is None:
                    scans, entries = _open_scan(root)
                scans.include_flat = include_flat
                replay_limit = min(replay, scan_budget)
                replayed = sum(1 for _ in islice(entries, replay_limit))
                replay -= replayed
                offset += replayed
                scan_budget -= replayed
                if replayed < replay_limit:
                    # 目录缩短时重新检查；前缀与重开后的枚举共用本次剩余预算。
                    scans.close()
                    offset = replay = 0
                    scans, entries = _open_scan(root)
                    scans.include_flat = include_flat
                inspected, hit_limit, vanished = _scan_entries(scans, entries, scan_budget, maximum, action, result)
                result["backlog"] = int(inspected == scan_budget)
                position = max(0, offset + inspected - result["removed"] - vanished)
                if inspected < scan_budget and not hit_limit:
                    # 走到目录尾：关闭旧迭代器；有键等待名额时就此让出，否则从头只补到本次起点，回绕与正常检查共用本次预算。
                    _mark_completed_archive_scan(root_path, root_info, scans, result)
                    scans.close()
                    scans, position = None, 0
                    if offset and not _scan_waiting:
                        removed_before_wrap = result["removed"]
                        limit = min(offset, scan_budget - inspected)
                        scans, entries = _open_scan(root)
                        scans.include_flat = legacy_fallback_enabled(root_path)
                        wrapped, hit_limit, vanished = _scan_entries(scans, entries, limit, maximum, action, result)
                        position = max(0, wrapped - (result["removed"] - removed_before_wrap) - vanished)
                        if wrapped < limit and not hit_limit:
                            _mark_completed_archive_scan(root_path, root_info, scans, result)
                            scans.close()
                            scans, position = None, 0
            except BaseException:
                if scans is not None:
                    scans.close()
                raise
            with _scan_cursor_lock:
                if scans is not None and len(_live_scans) >= 128:
                    # 并发调用抢满名额时不超额保留，下轮从头开新一轮。
                    scans.close()
                    scans, position = None, 0
                if scans is not None:
                    _live_scans[cursor_key] = (scans, (entries, replay), position)
                _scan_cursors[cursor_key] = position
                _scan_cursors.move_to_end(cursor_key)
                while len(_scan_cursors) > 128:
                    # 只淘汰未持活迭代器的键，占用者的游标须与迭代器一同保留。
                    del _scan_cursors[next(key for key in _scan_cursors if key not in _live_scans)]
            _persisted_cursor(root_path, root_info, operation, position)
    except FileNotFoundError:
        pass
    except (OSError, ImportError):
        result["errors"] += 1
    return result


# LLM: 仅处理manifest修改时间满阈值的已发布归档；过期档不合页，失败不删除唯一副本。
# 函数用途: 把超过一天的多页展示无损合成一个私有bundle。
def compact_display_archives(store_or_root, *, now: float | None = None, min_age_days: float = 1.0, max_archives: int = 1000, idle_seconds: float = MemoryRetentionPolicy.maintenance_interval_seconds) -> dict[str, int]:
    now = _options(now, (min_age_days,), max_archives)
    # LLM: 回调运行于原根锁内，只修改本次已打开UUID目录。
    # 函数用途: 判断单档年龄后执行合页。
    def action(root, fd, archive_id):
        manifest, metadata = _manifest(fd, archive_id)
        if manifest.get("expired") is True or metadata.st_mtime > now - min_age_days * _DISPLAY_ARCHIVE_DAY_SECONDS:
            return None
        return "compacted" if _compact(fd, manifest) else None
    return _maintain(store_or_root, max_archives, action, idle_seconds=idle_seconds)


# LLM: pin整档保护；14天先刷盘墓碑再删载荷，墓碑按expired_at另保留30天，绝不递归删除未知文件。
# 函数用途: 显式回收过期展示正文，再清除达到存根期限的空档。
def prune_expired_display_archives(store_or_root, *, now: float | None = None, ttl_days: float = 14.0, pinned_archive_ids: set[str] | None = None, remove_expired_dirs_after_days: float = 30.0, max_archives: int = 1000, idle_seconds: float = MemoryRetentionPolicy.maintenance_interval_seconds) -> dict[str, int]:
    now = _options(now, (ttl_days, remove_expired_dirs_after_days), max_archives)
    pins = frozenset(pinned_archive_ids or ())
    # LLM: 先预检所有已知载荷；墓碑已发表但删除中断时重跑可继续收尾，不触碰链接。
    # 函数用途: 对单档完成过期或存根删除。
    def action(root, fd, archive_id):
        if archive_id in pins:
            return None
        try:
            manifest, metadata = _manifest(fd, archive_id)
        except FileNotFoundError:
            # 进程在最后unlink/rmdir之间崩溃时仅剩空目录；另保留完整存根期限，不能删新producer。
            if not os.listdir(fd) and os.fstat(fd).st_mtime <= now - remove_expired_dirs_after_days * _DISPLAY_ARCHIVE_DAY_SECONDS:
                _remove_directory(root, fd, archive_id)
                return "removed"
            return None
        expired = manifest.get("expired") is True
        if not expired and metadata.st_mtime > now - ttl_days * _DISPLAY_ARCHIVE_DAY_SECONDS:
            return None
        payloads = []
        for name in os.listdir(fd):
            if name == "pages_bundle.json" or _PAGE_NAME.fullmatch(name):
                leaf = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(leaf.st_mode) or leaf.st_nlink != 1:
                    raise OSError("过期载荷不是普通单链接文件")
                payloads.append((name, leaf))
        if not expired:
            manifest = {**manifest, "expired": True, "expired_at": now}
            _replace(fd, "manifest.json", json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode())
        for name, leaf in payloads:
            _unlink(fd, name, leaf)
        os.fsync(fd)
        expired_at = manifest.get("expired_at")
        if (expired and type(expired_at) in (int, float) and math.isfinite(expired_at)
                and expired_at <= now - remove_expired_dirs_after_days * _DISPLAY_ARCHIVE_DAY_SECONDS
                and os.listdir(fd) == ["manifest.json"]):
            _unlink(fd, "manifest.json", metadata)
            try:
                _remove_directory(root, fd, archive_id)
            except OSError:
                # 普通rmdir故障恢复同一墓碑，让下一轮直接续清；真正进程崩溃由上面的空目录期限兜底。
                if not os.listdir(fd):
                    _replace(fd, "manifest.json", json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode())
                raise
            return "removed"
        return "expired" if not expired else None
    return _maintain(store_or_root, max_archives, action, idle_seconds=idle_seconds)


# LLM: 只推进通道续点；归档内部进度仍由冻结的领域维护器独占，不另写状态。
# 函数用途: 返回下一根或下一阶段，全部走完时回绕为空游标。
def _display_archive_lane_next(roots, index, phase):
    if phase == "compact":
        return {"root": roots[index], "phase": "expire"}
    if index + 1 < len(roots):
        return {"root": roots[index + 1], "phase": "compact"}
    return {}


# LLM: 只做一次有界的只读探测并关闭迭代器；缺失、链接或非目录不创建写门。
# 函数用途: 检查规范会话根中是否实际存在归档目录项。
def _display_archive_lane_nonempty(root):
    directory = Path(root) / "display_archives"
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return False
        descriptor = open_directory_beneath(directory, (), require_dir_fd=True)
        try:
            scans, entries = _open_scan(descriptor)
            with scans:
                state = read_routing_state(directory)
                scans.include_flat = state is None or state["legacy_flat_empty"] is not True
                for index, (_, parent, unsafe_bucket) in enumerate(
                    islice(entries, _DISPLAY_ARCHIVE_PROBE_BUDGET_ENTRIES), start=1,
                ):
                    # 探测预算用完时由维护器续扫，避免将长前缀后的归档判空；已标记却见到平铺项时也要维护器来撤销标记（T8-03）。
                    if (parent is not None or unsafe_bucket or index == _DISPLAY_ARCHIVE_PROBE_BUDGET_ENTRIES
                            or (not scans.include_flat and scans.flat_remaining)):
                        return True
                # 最后一次移除若正好达到预算，仍允许补完退役扫描。
                return state is not None and scans.include_flat
        finally:
            os.close(descriptor)
    except (FileNotFoundError, NotADirectoryError):
        return False


# LLM: 每片至多一个规范根/阶段，经协调器写门调用原维护器；法律保留与不完整pin关闭删除，不引入新删除路径。
# 函数用途: 将既有1/14/30天归档生命周期接入所有者维护调度。
def maintain_display_archives_lane(request) -> dict:
    from ..common.json_io import read_json_object_report
    from ..user_space.owner_maintenance import _positive_interval
    from ..user_space.storage_lanes import owner_conversation_roots, validate_lane_receipt

    if request.legal_hold:
        return validate_lane_receipt({
            "cursor": request.cursor, "complete": True, "items": 0, "bytes": 0,
            "deferred_reason": "legal_hold",
        })
    if os.name == "nt":
        return validate_lane_receipt({
            "cursor": {}, "complete": True, "items": 0, "bytes": 0,
            "deferred_reason": "posix_only",
        })

    roots = sorted(str(root) for root in owner_conversation_roots(request.home))
    after = request.cursor.get("root", "")
    if not isinstance(after, str):
        after = ""
    index = next((index for index, root in enumerate(roots) if root >= after), len(roots))
    if index == len(roots):
        return validate_lane_receipt({"cursor": {}, "complete": True, "items": 0, "bytes": 0})
    root = roots[index]
    phase = request.cursor.get("phase") if root == after else "compact"
    if phase not in ("compact", "expire"):
        phase = "compact"
    cursor = {"root": root, "phase": phase}
    following = _display_archive_lane_next(roots, index, phase)
    result = dict(scanned=0, compacted=0, expired=0, removed=0, skipped=0, errors=0, backlog=0)
    policy = read_json_object_report(request.home.owner_retention_json, context="display_archive_maintenance.policy").payload
    idle_seconds = _positive_interval(policy.get("maintenance_interval_seconds"))
    pins_incomplete = 0
    pin_errors = []
    maximum = max(1, min(128, request.budget.max_items or 128))
    try:
        nonempty = _display_archive_lane_nonempty(root)
    except OSError:
        nonempty = False
        result["errors"] = 1
    if nonempty:
        if phase == "compact":
            result = request.run_write(lambda: compact_display_archives(
                Path(root), now=request.now, min_age_days=1.0, max_archives=maximum, idle_seconds=idle_seconds,
            ))
        else:
            from datetime import datetime, timezone

            from ..memory_store.retention_scan import current_retention_pins

            pins, _ = current_retention_pins(
                request.home, tuple(Path(path) for path in roots), pin_errors,
                now=datetime.fromtimestamp(request.now, timezone.utc),
            )
            if not pins.complete:
                pins_incomplete = 1
            else:
                result = request.run_write(lambda: prune_expired_display_archives(
                    Path(root), now=request.now, ttl_days=14.0, pinned_archive_ids=set(pins.ids),
                    remove_expired_dirs_after_days=30.0, max_archives=maximum, idle_seconds=idle_seconds,
                ))

    changed = result["compacted"] + result["expired"] + result["removed"]
    # 锁忙或中断补试一片，持续坏档则推进以免饿死后续根；下一轮仍会再访。
    # retry只属于通道游标，不改领域维护器的游标文件格式或另建恢复状态。
    retried = root == after and request.cursor.get("retry") is True
    retry = bool(result["backlog"]) or changed >= maximum or (bool(result["errors"]) and not retried)
    next_cursor = cursor if retry else following
    if result["errors"] and changed < maximum and retry:
        next_cursor = {**cursor, "retry": True}
    skipped = {"compacted": result["compacted"], "kept": result["skipped"]}
    if pins_incomplete:
        skipped["pins_incomplete"] = pins_incomplete
    errors = []
    if result["errors"] or pin_errors:
        errors.append({
            "code": "display_archive_errors",
            "path": str(Path(root).relative_to(request.home.owner_home_dir)),
        })
    return validate_lane_receipt({
        "cursor": next_cursor, "complete": not next_cursor,
        "items": result["scanned"], "bytes": 0,
        "deleted_items": result["expired"] + result["removed"],
        "skipped": skipped, "errors": errors, "backlog": int(retry),
    })
