"""每轮上下文包(D)与运行事实(F)结算后由 owner 维护打包进本户月段；读回核对后才删原件及其锁。

热路径照旧写原文件。打包只在已装版本通过存储升代门（同 K2a）且本户 K0 见证已确认时运行，
次序固定：追加帧 → 发表定位 → 读回逐字节核对 → 持原锁、核 inode 后删原件，再删锁。任一步中断
只留原件或已核的打包件；重跑按 (相对路径, 修订) 幂等，不重复追加。读者一律先读原件，缺失才读
同一相对路径最新打包的版本；修订号带原元数据。

只打包本版首次建立的回合：运行事实里带本版写入的归属标记（runtime_fact_source.TURN_PACK_ORIGIN_KEY，
建立后不变），上下文包跟随同请求的事实。旧版写的、或归属读不清的旧存量从不打包，原样留给新旧两版读；
启用时刻（_activated_ns）只作预筛。回退不导回：旧版看不到已打包的新回合，只报缺失（主人 12-17）。
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from ..common import step_looks
from ..common.bounded_read import read_at_most
from ..common.json_io import locked_json_path, terminal_json_path
from ..common.nofollow_fs import open_directory_beneath
from ..common.safe_id import safe_id
from ..common.settled_files import kind_now
from ..io.sqlite_scope import sqlite_owner_lane
from ..local_storage.cold_segment_engine import file_stamp, unlink_verified_leaf
from ..local_storage.segment_store import SegmentStore
from ..local_storage.stream_frames import SegmentError, SegmentRecord
from . import kept_files
from . import owner_state as k0
from .context_bundle_rendering import render_markdown_bundle
from .home_layout import safe_task_slug
from .kept_file_families import FAMILIES
from .turn_file_source import LooseFirstTurnFile

# 每轮上下文包与运行事实结算后，再等多久才由 owner 维护打包进本户月段并删除原件及其锁。
TURN_FILE_PACK_GRACE_SECONDS = 3600
# 每轮文件打包单页最多处理的文件数；一次维护一户只走一页，页小以压住单拍 CPU。
_TURN_FILE_PACK_PAGE_FILES = 8
# 每轮文件打包单页最多检查的目录项数（含锁和跳过项），到数即带续点交还。
_TURN_FILE_PACK_PAGE_ENTRIES = 256
# 每轮文件打包单页发现阶段的墙钟预算；用尽即不再取新文件。
_TURN_FILE_PACK_PAGE_MS = 40
# 每轮文件打包一页失败（忙、身份变化等）后，本户等多久再试同一续点。
_TURN_FILE_PACK_RETRY_SECONDS = 300
# 回收工具清单前最多读多少条已打包的上下文包 JSON 找引用；超过即算引用集不完整，本轮不回收清单。
_MANIFEST_REF_ROWS = 2048

BUNDLE_STREAM, FACT_STREAM = "context_bundle", "runtime_fact"
_BUNDLE_PARTS = ("memory_archive", "snapshots", "context_bundles")
_FACT_PARTS = ("memory_archive", "runtime_facts")
_SEGMENT_ROOT = "archive"
_LATEST_PREFIX = "latest_context_bundle"
_REVISION = re.compile(r"v1-(-?[0-9]+)-([0-7]{4})-([0-9a-f]{64})")
_LATEST = ("SELECT revision FROM segment_lookup WHERE scope=? AND kind=? AND id=? "
           "ORDER BY packed_at DESC, revision DESC LIMIT 1")
_HAS = "SELECT 1 FROM segment_lookup WHERE scope=? AND kind=? AND id=? AND revision=?"


@dataclass(frozen=True)
class TurnFile:
    """一份每轮文件的原字节与元数据；本身可交给 read_json_object_report。"""
    path: Path
    data: bytes
    mtime_ns: int
    mode: int
    packed: bool

    def read_bytes(self) -> bytes:
        return self.data

    def __str__(self) -> str:
        return str(self.path)


def _read_kept_turn_file(path: Path) -> TurnFile | None:
    from .context_bundle import _kept_day_latest_bundle_path
    from .kept_file_families import resolve_kept_path

    if path.name == f"{_LATEST_PREFIX}.json":
        latest_target = _kept_day_latest_bundle_path(path)
        if latest_target is not None:
            hit = kept_files.read_with_stat(latest_target)
            if hit is not None:
                return TurnFile(latest_target, hit[0], hit[1].st_mtime_ns, 0o600, False)
    ref = resolve_kept_path(path)
    if ref is not None and kept_files.is_family_marked(ref.root, ref.family):
        hit = kept_files.read_with_stat(path)
        if hit is not None:
            return TurnFile(path, hit[0], hit[1].st_mtime_ns, 0o600, False)
        return None
    if path.suffix == ".md":
        located = _locate(path)
        if located is not None and located[0] == BUNDLE_STREAM:
            json_sibling = path.with_suffix(".json")
            resolved_latest = _kept_day_latest_bundle_path(json_sibling)
            if resolved_latest is not None:
                json_sibling = resolved_latest
            sibling_ref = resolve_kept_path(json_sibling)
            if sibling_ref is not None and kept_files.is_family_marked(sibling_ref.root, sibling_ref.family):
                hit = kept_files.read_with_stat(json_sibling)
                if hit is not None:
                    bundle = json.loads(hit[0].decode("utf-8"))
                    if not isinstance(bundle, dict):
                        raise ValueError("turn_json_not_object")
                    md_bytes = render_markdown_bundle(bundle, json_path=str(json_sibling)).encode("utf-8")
                    return TurnFile(path, md_bytes, hit[1].st_mtime_ns, 0o600, False)
    return None


def _current_packed_turn_file(path):
    return read_packed_turn_file(path)


class TurnFileSource(LooseFirstTurnFile):
    """保留原构造口和读者；数据库行优先，其次磁盘散件，缺失才查找老月段。"""

    __slots__ = ()

    def __init__(self, path: str | Path):
        super().__init__(path, _current_packed_turn_file)

    def read_bytes(self) -> bytes:
        kept_hit = _read_kept_turn_file(self.path)
        if kept_hit is not None:
            return kept_hit.data
        return super().read_bytes()

    def exists(self) -> bool:
        if _read_kept_turn_file(self.path) is not None:
            return True
        return super().exists()

    def mtime_ns(self) -> int:
        kept_hit = _read_kept_turn_file(self.path)
        if kept_hit is not None:
            return kept_hit.mtime_ns
        return super().mtime_ns()


def read_turn_file(path: str | Path) -> TurnFile | None:
    """D/F 唯一读口：数据库行或原件在则直接读，否则读老月段打包件；都没有返回 None，打包件坏抛 OSError。"""
    path = Path(path)
    kept_hit = _read_kept_turn_file(path)
    if kept_hit is not None:
        return kept_hit
    try:
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            data = handle.read()
    except FileNotFoundError:
        return read_packed_turn_file(path)
    return TurnFile(path, data, info.st_mtime_ns, stat.S_IMODE(info.st_mode), False)


def _locate(path: Path):
    parts = path.absolute().parts
    if len(parts) > 6 and parts[-5:-2] == _BUNDLE_PARTS:
        return BUNDLE_STREAM, Path(*parts[:-5]), "/".join(parts[-5:])
    if len(parts) > 5 and parts[-4:-2] == _FACT_PARTS and parts[-1] == "task.json":
        return FACT_STREAM, Path(*parts[:-4]), "/".join(parts[-4:])
    return None


def parse_revision(revision: str) -> tuple[int, int, str] | None:
    match = _REVISION.fullmatch(revision)
    return (int(match[1]), int(match[2], 8), match[3]) if match else None


def read_packed_turn_file(path: str | Path) -> TurnFile | None:
    """原件缺失回退读口：数据库行已在库里则直接返回，否则读本户老月段；都没有返回 None。"""
    return read_packed_turn_files((path,)).get(Path(path))


# LLM: 来问的人都是原件已经不在了才来：别的线程可能刚打完第一包、收走了原件，这一步里早先看到的“没有”答不了这个问题，
#   所以每次都现在看一眼。
# 函数用途: 这个人有没有某个流的月段文件夹。
def has_packed_stream(root: Path, stream: str) -> bool:
    return kind_now(str(root / _SEGMENT_ROOT / "segments" / stream)) in (stat.S_IFDIR, stat.S_IFLNK)


def read_packed_turn_files(paths) -> dict[Path, TurnFile]:
    """同户同流的几个路径只开一次 owner_state；已在 runtime.db 的行直接返回，老月段照旧可读。"""
    groups: dict[tuple[str, Path], list[tuple[Path, str]]] = {}
    found: dict[Path, TurnFile] = {}
    for path in map(Path, paths):
        kept_hit = _read_kept_turn_file(path)
        if kept_hit is not None and not path.is_file():
            found[path] = kept_hit
            continue
        located = _locate(path)
        if (located is not None and has_packed_stream(located[1], located[0])
                and path.parent.is_dir()):
            groups.setdefault(located[:2], []).append((path, located[2]))
    for (stream, root), items in groups.items():
        found.update(_read_packed(stream, root, items))
    return found


def _read_packed(stream, root, items):
    found = {}
    path = items[0][0]
    try:
        with k0._owner(root) as owner:
            ticket = k0._confirmed_file_row_ticket(owner)
            with k0._file_row_snapshot(owner, ticket, blocking=False) as db:
                if not k0._segment_schema_current(db):
                    raise k0.OwnerStateError("OWNER_STATE_FR_SCHEMA_REQUIRED")
                store = SegmentStore(root / _SEGMENT_ROOT, db, scope=owner.key, stream=stream)
                for path, relative in items:
                    row = db.execute(_LATEST, (owner.key, stream, relative)).fetchone()
                    if row is None:
                        continue
                    meta, record = parse_revision(row[0]), store.read(relative, row[0])
                    if meta is None or hashlib.sha256(record.payload).hexdigest() != meta[2]:
                        raise SegmentError("segment_payload_mismatch: digest")
                    found[path] = TurnFile(path, record.payload, meta[0], meta[1], True)
    except (OSError, ValueError, KeyError, sqlite3.Error, k0.OwnerStateError, SegmentError) as exc:
        raise OSError(errno.EIO, f"TURN_FILE_PACKED_UNREADABLE: {type(exc).__name__}", str(path)) from exc
    return found


def packed_bundle_manifest_refs(root: str | Path) -> tuple[frozenset[str], bool]:
    """本户已打包上下文包（每条修订）里仍引用的工具清单 sha；第二项为集合是否完整。

    打包件不进回收站，它们引用的清单与留在原处的快照一样受保护。读不了、坏件或超过上限都返回
    不完整，调用方本轮不回收清单。本户从没打包过上下文包时不开 owner_state。"""
    root = Path(root).absolute()
    if not os.path.isdir(root / _SEGMENT_ROOT / "segments" / BUNDLE_STREAM):
        return frozenset(), True
    shas = set()
    try:
        with k0._owner(root) as owner:
            ticket = k0._confirmed_file_row_ticket(owner)
            with k0._file_row_snapshot(owner, ticket, blocking=False) as db:
                if not k0._segment_schema_current(db):
                    return frozenset(), False
                rows = db.execute("SELECT id, revision FROM segment_lookup WHERE scope=? AND kind=? AND id LIKE ? "
                                  "LIMIT ?", (owner.key, BUNDLE_STREAM, "%.json", _MANIFEST_REF_ROWS + 1)).fetchall()
                if len(rows) > _MANIFEST_REF_ROWS:
                    return frozenset(), False
                store = SegmentStore(root / _SEGMENT_ROOT, db, scope=owner.key, stream=BUNDLE_STREAM)
                for relative, revision in rows:
                    bundle = _json(store.read(relative, revision).payload)
                    manifest = bundle.get("tool_manifest")
                    if isinstance(manifest, dict):
                        sha = str(manifest.get("manifest_sha256") or "").strip()
                        if sha and str(manifest.get("manifest_ref") or "").strip():
                            shas.add(sha)
    except (OSError, ValueError, KeyError, sqlite3.Error, k0.OwnerStateError, SegmentError):
        return frozenset(), False
    return frozenset(shas), True


def read_packed_bytes(path: str | Path) -> bytes:
    """原件缺失时的回退：返回打包件原字节；没有打包件抛 FileNotFoundError。"""
    found = read_packed_turn_file(path)
    if found is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    return found.data


def turn_file_mtime_ns(path: str | Path) -> int:
    """原件取 stat；原件缺失取打包件记录的原 mtime_ns；都没有抛 FileNotFoundError。"""
    return TurnFileSource(path).mtime_ns()


# ---- 打包 ----


@dataclass
class _Item:
    stream: str
    parts: tuple[str, ...]
    name: str
    info: os.stat_result | None = None
    data: bytes = b""

    @property
    def relative(self) -> str:
        return "/".join((*self.parts, self.name))


def _revision(info, data):
    return f"v1-{info.st_mtime_ns}-{stat.S_IMODE(info.st_mode):04o}-{hashlib.sha256(data).hexdigest()}"


def _read_leaf(root, parts, name, now, activated_ns):
    """no-follow 读一个已过宽限、且写于本户启用之后的单链接普通文件；形状、时间或读取前后身份不符返回 None。"""
    limit = k0._OWNER_STATE_MAX_BYTES  # 导回单件上限；更大的原件留在原处。
    parent = open_directory_beneath(root, parts, require_dir_fd=True)
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                or info.st_mtime_ns <= activated_ns
                or info.st_mtime_ns > (now - TURN_FILE_PACK_GRACE_SECONDS) * 1_000_000_000):
            return None
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            data = read_at_most(handle, limit + 1)
            after = os.fstat(handle.fileno())
    finally:
        os.close(parent)
    if file_stamp(before) != file_stamp(after) or file_stamp(before) != file_stamp(info) or len(data) != info.st_size:
        return None
    return before, data


def _json(data):
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("turn_json_not_object")
    return payload


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno) or type(exc).__name__


def _fact_terminal(payload):
    # 与事实目录退休同一终态集合（tool_output_retention._retire_fact_dir）。
    from ..memory_archive.tool_output_retention import _TERMINAL_FACT_PHASES

    progress = payload.get("runtime_progress") if isinstance(payload, dict) else None
    phase = progress.get("phase") if isinstance(progress, dict) else None
    return (payload.get("source") == "runtime_fact_source" and isinstance(phase, str)
            and phase in _TERMINAL_FACT_PHASES)


def _new_turn(payload):
    """本版首次建立的回合：运行事实里带本版归属标记。旧版写的、或归属读不清的一律不打包。"""
    from ..memory_archive.runtime_fact_source import TURN_PACK_ORIGIN, TURN_PACK_ORIGIN_KEY

    return isinstance(payload, dict) and payload.get(TURN_PACK_ORIGIN_KEY) == TURN_PACK_ORIGIN


def _held(payload, held):
    task_id = payload.get("task_id") if isinstance(payload, dict) else None
    return isinstance(task_id, str) and task_id in held


def _bundle_settled(root, bundle, page, held):
    """同请求运行事实（原件或打包件）由本版建立且已终态才算结算；没有事实、归属不明、事实超过单件上限都留
    原件。保全任务不动。这次关联读取记入本页目录项额度。"""
    scope = bundle.get("scope") if isinstance(bundle, dict) else None
    scope = scope if isinstance(scope, dict) else {}
    request_id = scope.get("request_id")
    if _held(scope, held) or not isinstance(request_id, str) or not request_id:
        return False
    fact = root.joinpath(*_FACT_PARTS, safe_id(request_id, default="run"), "task.json")
    if fact in page.kept_paths:
        return False
    page.entries += 1
    try:
        try:
            if fact.stat().st_size > k0._OWNER_STATE_MAX_BYTES:
                return False
        # absent: 原件不在时事实可能已打包，交给下面的 read_turn_file 读打包件
        except FileNotFoundError:
            pass
        found = read_turn_file(fact)
        if found is None or len(found.data) > k0._OWNER_STATE_MAX_BYTES:
            return False
        payload = _json(found.data)
    except OSError as exc:
        page.keep(f"turn_unreadable:{_errno_name(exc)}", fact)
        return False
    except ValueError:
        page.keep("turn_corrupt_json", fact)
        return False
    return _fact_terminal(payload) and _new_turn(payload)


def _request_snapshot(name):
    stem, dot, suffix = name.rpartition(".")
    return (bool(dot) and suffix in ("json", "md") and not name.startswith(_LATEST_PREFIX)
            and name != "tombstone.json" and stem == safe_task_slug(stem, max_chars=120))


def _day(name):
    try:
        return date.fromisoformat(name).isoformat() == name
    # absent: 名字不是 ISO 日期就不是日目录
    except ValueError:
        return False


def _latest_copy_ns(directory):
    """本日 latest 副本（普通文件）的 mtime；没有或读不了返回 None。

    读者的“最新快照”是全部散件里 (mtime, 目录, 是否 latest 副本, 名) 最大的一个
    （context_bundle._latest_bundle_candidates）。latest 副本从不打包；同目录原件 mtime 不晚于它，
    就不可能是最新答案，打包它不改答案。这样每页只读每个日目录一次，不再统计全部历史快照的新旧。"""
    try:
        info = os.stat(directory / f"{_LATEST_PREFIX}.json", follow_symlinks=False)
    except OSError:
        return None
    return info.st_mtime_ns if stat.S_ISREG(info.st_mode) else None


def _behind_latest_copy(mtime_ns, latest_ns):
    return latest_ns is not None and mtime_ns <= latest_ns


class _Page:
    def __init__(self, now, deadline, activated_ns):
        self.now, self.deadline, self.activated_ns = now, deadline, activated_ns
        self.entries = self.bytes = self.kept = 0
        self.reasons: dict[str, int] = {}
        self.kept_paths: set[Path] = set()
        self.items: list[_Item] = []
        self.orphans: list[_Item] = []

    def keep(self, reason: str, path: Path | None = None, *, count: bool = True) -> None:
        if path is not None:
            if path in self.kept_paths:
                return
            self.kept_paths.add(path)
        if count:
            self.kept += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def receipt(self) -> dict:
        return {"kept": self.kept, **({"kept_reasons": dict(self.reasons)} if self.reasons else {})}

    def full(self):
        return (len(self.items) >= _TURN_FILE_PACK_PAGE_FILES or self.entries >= _TURN_FILE_PACK_PAGE_ENTRIES
                or self.bytes >= k0._OWNER_STATE_MAX_BYTES or time.monotonic() >= self.deadline)

    def fits(self, data):
        return not self.items or self.bytes + len(data) <= k0._OWNER_STATE_MAX_BYTES


def _sorted_names(directory, page):
    try:
        with os.scandir(directory) as entries:
            return sorted((entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries), True
    # absent: 目录不在或这个名字不是目录：没有名字可扫
    except (FileNotFoundError, NotADirectoryError):
        return [], True
    except OSError as exc:
        page.keep(f"turn_unreadable:{_errno_name(exc)}", directory)
        return [], False


def _bundle_discover(root, after, page, held):
    """按 (日期/名) 全序续扫；返回 (续点, 是否扫完)。latest 副本不动；原件要本日 latest 副本不早于它才打包。

    每次列目录（含读本日 latest 副本时间）、每个目录项、关联读同名 JSON 和同请求事实都记入本页目录项
    额度；用尽即带续点交还，下一拍从续点接着走。"""
    base = root.joinpath(*_BUNDLE_PARTS)
    after_day = after.partition("/")[0]
    # 启用前一天及更早的日目录只有旧存量，不列目录；日名按本地或 UTC 都不早于这一天。
    first_day = date.fromordinal(date.fromtimestamp(page.activated_ns / 1e9).toordinal() - 1).isoformat()
    page.entries += 1
    days, _ = _sorted_names(base, page)
    for day, is_dir in days:
        if not is_dir or not _day(day) or day < after_day or day < first_day:
            continue
        if page.full():
            return after, False
        page.entries += 1
        latest_ns = _latest_copy_ns(base / day)
        names, listed = _sorted_names(base / day, page)
        if not listed:
            after = f"{day}~"
            continue
        for name, _ in names:
            key = f"{day}/{name}"
            if key <= after:
                continue
            if page.full():
                return after, False
            page.entries += 1
            if name.endswith(".lock"):
                body = name[:-5]
                if _request_snapshot(body) and not os.path.lexists(base / day / body):
                    page.orphans.append(_Item(BUNDLE_STREAM, (*_BUNDLE_PARTS, day), body))
                after = key
                continue
            if not _request_snapshot(name):
                after = key
                continue
            bundle, target = None, base / day / name
            try:
                read = _read_leaf(root, (*_BUNDLE_PARTS, day), name, page.now, page.activated_ns)
                if read is not None and name.endswith(".md"):
                    # MD 跟同名 JSON 走：JSON 已打包，或仍是散件但不晚于本日 latest 副本。
                    target = base / day / (name[:-3] + ".json")
                    if target not in page.kept_paths:
                        page.entries += 1
                        sibling = read_turn_file(target)
                        if sibling is not None and (sibling.packed or _behind_latest_copy(sibling.mtime_ns, latest_ns)):
                            bundle = _json(sibling.data)
                elif read is not None and _behind_latest_copy(read[0].st_mtime_ns, latest_ns):
                    bundle = _json(read[1])
            # absent: 列目录之后已被删掉：没有这一件
            except FileNotFoundError:
                read = None
            except OSError as exc:
                page.keep(f"turn_unreadable:{_errno_name(exc)}", target)
                read = None
            except ValueError:
                page.keep("turn_corrupt_json", target)
                read = None
            if read is None or bundle is None or not _bundle_settled(root, bundle, page, held):
                after = key
                continue
            if not page.fits(read[1]):
                return after, False
            page.items.append(_Item(BUNDLE_STREAM, (*_BUNDLE_PARTS, day), name, *read))
            page.bytes += len(read[1])
            after = key
    return after, True


def _fact_discover(root, after, page, held):
    """按事实目录名续扫；未终态、保全任务留原件。目录和有界 locator 原样保留，locator 指向的
    task.json 经 read_turn_file 读打包件，答案不变。"""
    facts = root.joinpath(*_FACT_PARTS)
    if page.full():
        return after, False
    page.entries += 1
    names, _ = _sorted_names(facts, page)
    if not names:
        return "", True
    for name, is_dir in names:
        if name <= after or not is_dir or name.startswith("."):
            continue
        if page.full():
            return after, False
        page.entries += 1
        parts = (*_FACT_PARTS, name)
        fact_path = facts / name / "task.json"
        payload = None
        try:
            read = _read_leaf(root, parts, "task.json", page.now, page.activated_ns)
            if read is not None:
                payload = _json(read[1])
        except FileNotFoundError:
            if os.path.lexists(facts / name / "task.json.lock") and not os.path.lexists(fact_path):
                page.orphans.append(_Item(FACT_STREAM, parts, "task.json"))
            read = None
        except OSError as exc:
            page.keep(f"turn_unreadable:{_errno_name(exc)}", fact_path)
            read = None
        except ValueError:
            page.keep("turn_corrupt_json", fact_path)
            read = None
        if payload is None or not _fact_terminal(payload) or _held(payload, held) or not _new_turn(payload):
            after = name
            continue
        if not page.fits(read[1]):
            return after, False
        page.items.append(_Item(FACT_STREAM, parts, "task.json", *read))
        page.bytes += len(read[1])
        after = name
    return after, True


def _held_task_ids(home):
    """读本户留存策略；缺失、坏或全户保全时返回 None（不打包）。"""
    from ..memory_store.retention_models import MemoryRetentionPolicy

    try:
        policy = MemoryRetentionPolicy.from_payload(json.loads(Path(home.owner_retention_json).read_bytes()))
    # keep: legal_hold_or_policy（回执原因，调用方 :594）；策略读不了与全户保全同样处理，本轮不打包、原件不动
    except (OSError, ValueError, TypeError):
        return None
    return None if policy.legal_hold else frozenset(policy.legal_hold_task_ids)


def _main_granted(root):
    """飞书等非主户：主户也须已升代、无导回交接（同 K2a）。本户的门在 _write_page 里与写票同取。"""
    from .local_store_short_body import _catchup_grant, _main

    main = _main(root)
    if main == root:
        return True
    with k0._owner(main) as primary:
        return bool(_catchup_grant(main, primary, require_ticket=False))


def _activated_ns(root):
    """本户打包门已开（同 _write_page：已装版本已升代、无导回、本户 K0 见证已确认）时返回 owner_state meta
    最早的 imported_at（纳秒），只作预筛：更早改过的原件不读。放行只看事实里的本版归属标记（_new_turn）。

    门没开（例如只导入过别的 K0 域、还没装这一版）、没有行或读不了都返回 None，不打包。"""
    from .local_store_short_body import _catchup_grant

    try:
        if not _main_granted(root):
            return None
        with k0._owner(root) as owner:
            ticket = _catchup_grant(root, owner, require_ticket=True)
            if not ticket or not ticket.published:
                return None
            with k0._file_row_snapshot(owner, ticket, blocking=False) as db:
                row = db.execute("SELECT MIN(imported_at) FROM meta").fetchone()
    # keep: not_activated（回执原因，调用方 rest_for）；启用时刻读不了就不打包，原件不动，宽限后再看
    except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError):
        return None
    value = row[0] if row else None
    return int(value * 1_000_000_000) if type(value) in (int, float) and value > 0 else None


class _Changed(OSError):
    """原件在打包后被改写或替换；保留原件，下一页按新修订再打包。"""


def _retire_leaf(root, item, *, packed_stamp):
    """持原锁（事实另持家族锁），核同一 inode 后删原件；原件不在时删锁。返回是否删了原件。"""
    path = root.joinpath(*item.parts, item.name)
    with ExitStack() as stack:
        if item.stream == FACT_STREAM:
            from ..memory_archive.runtime_fact_source import _runtime_fact_fence_path

            stack.enter_context(locked_json_path(_runtime_fact_fence_path(path.parent.parent), blocking=False))
        retire = stack.enter_context(terminal_json_path(path, blocking=False))
        parent = open_directory_beneath(root, item.parts, require_dir_fd=True)
        stack.callback(os.close, parent)
        removed = False
        if packed_stamp is not None:
            unlink_verified_leaf(parent, item.name, packed_stamp, changed=_Changed())
            removed = True
        try:
            os.stat(item.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            retire()
        return removed


def _write_page(root, page):
    from .local_store_short_body import _catchup_grant

    counts = {"packed": 0, "bytes": 0, "locks": 0, "locks_kept": 0}
    streams = {item.stream for item in page.items}
    with k0._owner(root) as owner:
        # 门同 K2a：已装版本已升代、无导回令牌、无恢复待办、本户 K0 见证已确认；就用这张票开写。
        # 门读不了与门关同样处理：续点不动，宽限后再看。
        try:
            ticket = _main_granted(root) and _catchup_grant(root, owner, require_ticket=True)
        # keep: storage_fence（回执原因）；门读不了与门关同样处理，本页不写、原件不动，宽限后再看
        except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError):
            ticket = None
        if not ticket or not ticket.published:
            return {**counts, "reason": "storage_fence"}
        with sqlite_owner_lane(root), k0._state(owner, ticket, write=True, nonblocking=True) as (db, _):
            if k0._export_pending(db, ticket):
                return {**counts, "reason": "export_pending"}
            k0._install_file_row_step(db)
            k0._install_segment_step(db)
            # 结构章在同一短写事务；月段追加各用自己的短事务，不持写票做文件 I/O。不写 FileRows
            # 标记：回退不导回这两个流，export-back 不因它们拒绝。
            db.commit()
            stores = {stream: SegmentStore(root / _SEGMENT_ROOT, db, scope=owner.key, stream=stream)
                      for stream in streams}
            os.close(open_directory_beneath(root, (_SEGMENT_ROOT,), create=True, require_dir_fd=True))
            for item in page.items:
                store = stores[item.stream]
                revision = _revision(item.info, item.data)
                if db.execute(_HAS, (owner.key, item.stream, item.relative, revision)).fetchone() is None:
                    store.append(SegmentRecord(item.relative, revision, float(page.now), item.data),
                                 source_stamp=revision)
                if store.read(item.relative, revision).payload != item.data:
                    raise SegmentError("segment_readback_failed: keep the original")
                item_path = root.joinpath(*item.parts, item.name)
                try:
                    _retire_leaf(root, item, packed_stamp=file_stamp(item.info))
                except BlockingIOError:
                    page.keep("turn_busy", item_path)
                    continue
                except _Changed:
                    page.keep("turn_changed", item_path)
                    continue
                except FileNotFoundError:
                    page.keep("turn_gone", item_path)
                    continue
                counts["packed"] += 1
                counts["bytes"] += len(item.data)
            for item in page.orphans:
                if db.execute("SELECT 1 FROM segment_lookup WHERE scope=? AND kind=? AND id=? LIMIT 1",
                              (owner.key, item.stream, item.relative)).fetchone() is None:
                    continue
                try:
                    _retire_leaf(root, item, packed_stamp=None)
                except BlockingIOError:
                    counts["locks_kept"] += 1
                    page.keep("lock_busy", count=False)
                    continue
                counts["locks"] += 1
    step_looks.forget_all()  # 这一页收走了一些原件，这一步里早先看过的不再算数
    return counts


def pack_turn_files_slice(home, prior: dict, *, now: float) -> dict:
    """一次 owner 维护至多一页（先 D 后 F）。返回发布到 storage_maintenance.turn_file_pack 的有界状态。"""
    prior = prior if isinstance(prior, dict) else {}
    cursor = {key: prior[key] for key in ("bundle_after", "fact_after") if isinstance(prior.get(key), str)}
    activated = prior.get("activated_ns")
    if type(activated) is int and activated > 0:
        cursor["activated_ns"] = activated
    rest = prior.get("resume_at")
    if type(rest) in (int, float) and rest > now:
        return {**cursor, "resume_at": rest, "pending": False}
    root = Path(home.owner_home_dir).absolute()
    root_fd = open_directory_beneath(root, (), require_dir_fd=True)
    try:
        os.stat(".", dir_fd=root_fd)
    finally:
        os.close(root_fd)

    def rest_for(seconds: float, reason: str, receipt: dict) -> dict:
        return {**cursor, "resume_at": now + seconds, "pending": False, "reason": reason, **receipt}

    bundle_kept = kept_files.is_family_marked(root, FAMILIES["user_context_bundle"])
    fact_kept = kept_files.is_family_marked(root, FAMILIES["user_runtime_fact_task"])
    if (
        (bundle_kept or not root.joinpath(*_BUNDLE_PARTS).is_dir())
        and (fact_kept or not root.joinpath(*_FACT_PARTS).is_dir())
        and not root.joinpath(*_BUNDLE_PARTS).is_dir()
        and not root.joinpath(*_FACT_PARTS).is_dir()
    ):
        # 新回合行已经在 runtime.db 里，不再打包成月段；磁盘也没有遗留散件目录时直接休眠。
        return {
            **({"activated_ns": cursor["activated_ns"]} if "activated_ns" in cursor else {}),
            "resume_at": now + TURN_FILE_PACK_GRACE_SECONDS,
            "pending": False,
            "packed": 0,
            "bytes": 0,
            "locks": 0,
            "locks_kept": 0,
            "kept": 0,
        }

    held = _held_task_ids(home)
    if held is None:
        return rest_for(TURN_FILE_PACK_GRACE_SECONDS, "legal_hold_or_policy", {})
    if "activated_ns" not in cursor:
        # 启用时刻只取一次并随续点保存；还没启用的户一小时后再看，不扫目录。
        activated = _activated_ns(root)
        if activated is None:
            return rest_for(TURN_FILE_PACK_GRACE_SECONDS, "not_activated", {})
        cursor["activated_ns"] = activated
    # 先只读发现；有可打包件才在写页里核门（升代、导回、K0 见证），无件的整轮不碰运行库。
    page = _Page(now, time.monotonic() + _TURN_FILE_PACK_PAGE_MS / 1000, cursor["activated_ns"])
    bundle_after, bundle_done = _bundle_discover(root, cursor.get("bundle_after", ""), page, held)
    fact_after, fact_done = cursor.get("fact_after", ""), False
    if bundle_done:
        fact_after, fact_done = _fact_discover(root, fact_after, page, held)
    counts = {"packed": 0, "bytes": 0, "locks": 0, "locks_kept": 0}
    if page.items or page.orphans:
        try:
            counts = _write_page(root, page)
        except (OSError, ValueError, sqlite3.Error, SegmentError, k0.OwnerStateError) as exc:
            # 未核件一个都没删；短暂休息后从同一续点重来，不在坏状态上逐拍空转。
            reason = exc.code if isinstance(exc, k0.OwnerStateError) else type(exc).__name__
            return rest_for(_TURN_FILE_PACK_RETRY_SECONDS, reason, page.receipt())
        reason = counts.pop("reason", None)
        if reason:
            # 门未开或导回待办：续点不动，宽限后再看。
            return rest_for(TURN_FILE_PACK_GRACE_SECONDS, reason, page.receipt())
    if bundle_done and fact_done:
        # 一轮走完：续点清零，到下一次宽限后的维护才再列目录。
        return {"activated_ns": cursor["activated_ns"], "resume_at": now + TURN_FILE_PACK_GRACE_SECONDS,
                "pending": False, **counts, **page.receipt()}
    return {"activated_ns": cursor["activated_ns"], "bundle_after": bundle_after, "fact_after": fact_after,
            "pending": True, **counts, **page.receipt()}


__all__ = [
    "BUNDLE_STREAM",
    "FACT_STREAM",
    "TURN_FILE_PACK_GRACE_SECONDS",
    "TurnFile",
    "TurnFileSource",
    "pack_turn_files_slice",
    "packed_bundle_manifest_refs",
    "read_packed_turn_file",
    "read_turn_file",
    "turn_file_mtime_ns",
]
