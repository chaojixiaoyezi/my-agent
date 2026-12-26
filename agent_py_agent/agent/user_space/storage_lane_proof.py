"""可丢的车道完结证明。只省略无变化的复查，不能替代域游标、恢复日志或删除授权。"""
from __future__ import annotations

import hashlib
import json
import math
import stat
import time
from collections import OrderedDict
from pathlib import Path

from ..common.cleanup_calendar import DAY_SECONDS
from ..common.keyed_heap import KeyedHeap
from ..common.nofollow_fs import append_text_beneath, read_bytes_beneath, write_bytes_atomic_beneath
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES
from ..local_storage.cold_segment_engine import source_stamp

# 完结时间不随命中续期。外部改写即使没有活动提示且元数据碰撞，也由每日限页复核接手。
_STORAGE_LANE_AUDIT_SECONDS = 86400
# 一个人的旧数据隔这么久看一遍就够。他每说一句话库就变一次，照着变化去看，等于每句话都从头看一遍。
# measured: 12-23 的逐次账单里旧数据整理看一遍约 200 次文件调用，12-24 的账单里升级检查看一遍 225 次；晚一小时没有差别
OWNER_STORAGE_REVISIT_SECONDS = 3600
# 单份车道完结提示的编码字节上限，越界即按未证处理。
_STORAGE_PROOF_MAX_BYTES = 64 * 1024
# 单个 owner 一条车道最多跟踪的库文件、侧车、旧件和发现目录数。
_STORAGE_PROOF_MAX_SOURCES = 384
_VERSION = "storage-lane-idle.v1"


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


class EmptyWakeProofs:
    """单个网关的一份可丢提示。只存空库代次的摘要，不落路径、用户资料或到期时间。"""

    parts = ("projection_state", "runtime_wake_empty.bin")

    # 函数用途: 复用车道的冷户容量，只由唤醒投影工位使用，收尾在工位退出后。
    def __init__(self, root, capacity):
        self.root = root
        self.capacity = capacity
        self.known = OrderedDict()
        self.pending = []
        self.saved = 0
        self.loaded = False
        self.replace = False

    # 函数用途: 首次冷访才取旧页，损坏或过大的提示不参与判断，由下一页覆盖重建。
    def load(self):
        self.loaded = True
        self.replace = True
        size = hashlib.sha256().digest_size
        raw = read_bytes_beneath(self.root, self.parts, max_bytes=2 * self.capacity * size)
        if raw:
            if len(raw) % size:
                raise ValueError(f"空唤醒代次文件尾部不完整，实有 {len(raw)} 字节，每条应为 {size} 字节")
            self.saved = len(raw) // size
            self.known = OrderedDict.fromkeys(raw[pos:pos + size] for pos in range(max(0, len(raw) - self.capacity * size), len(raw), size))
        self.replace = False

    # 函数用途: 绑定来源、用户和此版读取语义，旧版进程在库内或日志中写入都使原值失配。
    @staticmethod
    def token(owner, path, version):
        from ..runtime_db.schema import RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION

        return bytes.fromhex(_digest(("empty-wake.v1", RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION, owner, str(path), version)))

    # 函数用途: 只记真正读完的空库，缓存有界，冷热替换时仍由原查询保证覆盖。
    def note(self, token):
        if token not in self.known:
            self.known[token] = None
            self.pending.append(token)
            if len(self.known) > self.capacity:
                self.known.popitem(last=False)
        return len(self.pending) >= STORAGE_LANE_SLICE_ENTRIES

    # 函数用途: 满一页才合写。文件满两代时原子保留最近一代，落盘失败不影响内存和实际唤醒。
    def flush(self):
        page, self.pending = self.pending, []
        if self.replace or self.saved + len(page) > 2 * self.capacity:
            write_bytes_atomic_beneath(self.root, self.parts, b"".join(self.known))
            self.saved = len(self.known)
            self.replace = False
        else:
            self.replace = True
            append_text_beneath(self.root, self.parts, b"".join(page))
            self.saved += len(page)
            self.replace = False


def _stamp(root, relative, parents, sources):
    # 票据会跨进程读取；目录名来自上次观察，不把它当成任意路径的读取许可。
    parts = relative.split("/")
    if len(parts) > 16 or any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts):
        raise ValueError("invalid storage source")
    path = root
    try:
        for part in parts[:-1]:
            path = path / part
            if path not in parents:
                if not stat.S_ISDIR(path.lstat().st_mode):
                    raise ValueError("unverified storage directory")
                parents.add(path)
        info = (path / parts[-1]).lstat()
    except FileNotFoundError:
        return None
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError("unverified storage source")
    # 只读连接也会建空日志，末连接会删掉它。主库同轮受检时两者等价，孤立或多链接日志仍保留原戳。
    if (relative.endswith("-wal") and sources.get(relative[:-4]) is not None
            and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 0):
        return None
    return list(source_stamp(relative, info))


def _owner_identity(owner):
    info = owner.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("unverified storage owner")
    return [info.st_dev, info.st_ino]


class StorageObservation:
    """先观察、后推进、发表前复核。每个库单独记主文件、侧车及发现目录的代次。"""

    def __init__(self, owner, version):
        self.owner = owner
        self.version = version
        self.sources = {}
        self._parents = set()
        self.due = None
        self.valid = True
        try:
            self.identity = _owner_identity(owner)
        except (OSError, ValueError):
            self.valid = False

    def prefix(self):
        # 仅供续页；不是完结凭证，只有连续收齐两类合包末页才会发表完结凭证。
        return time.time(), self.owner, self.identity, self.version, self.sources.copy(), self.due

    def resume(self, prefix):
        completed, owner, identity, version, sources, due = prefix
        now = time.time()
        if (not self.valid or owner != self.owner or identity != self.identity or version != self.version
                or sources != self.sources or not completed <= now < completed + _STORAGE_LANE_AUDIT_SECONDS
                or due is not None and now >= due):
            return False
        self.expires(due)
        return True

    def watch(self, path):
        if not self.valid:
            return
        try:
            name = path.relative_to(self.owner).as_posix()
            if name not in self.sources:
                if len(self.sources) >= _STORAGE_PROOF_MAX_SOURCES:
                    self.valid = False
                    return
                self.sources[name] = _stamp(self.owner, name, self._parents, self.sources)
        except (OSError, ValueError):
            self.valid = False

    def database(self, path):
        for suffix in ("", "-wal", "-journal"):
            self.watch(path.with_name(path.name + suffix))

    def expires(self, deadline):
        if deadline is not None:
            if type(deadline) not in (int, float) or not math.isfinite(deadline):
                self.valid = False
            elif self.due is None or deadline < self.due:
                self.due = deadline


class StorageRechecks:
    """只有本车道持有。预约按截止时刻取，停滞起点在复查期间仍保留。"""

    # 函数用途: 复用原车道的容量和基础间隔。
    def __init__(self, capacity, interval):
        self.capacity = capacity
        self.interval = interval
        self.since = OrderedDict()
        self.due = KeyedHeap()

    # 函数用途: 冷页不能把未到期的复查提前。
    def __contains__(self, owner):
        return owner in self.due

    # 函数用途: 返回需要重访的人数，不数已交办的。
    def __len__(self):
        return len(self.due)

    # 函数用途: 有新活动、实际推进或确认完成，清掉旧预约和停滞起点。
    def forget(self, owner):
        self.since.pop(owner, None)
        self.due.discard(owner)

    # 函数用途: 原地停留越久，复查越稀。容量溢出仍由冷盘页覆盖。
    def later(self, owner):
        now = time.monotonic()
        waited = now - self.since.setdefault(owner, now)
        self.since.move_to_end(owner)
        self.due.put(owner, now + max(self.interval, min(DAY_SECONDS, waited / 4)))
        if len(self.since) > self.capacity:
            self.forget(next(iter(self.since)))

    # 函数用途: 只交出到期的一个人，复查后再决定是否继续等待。
    def take_due(self, now):
        if not self.due or self.due.first()[0] > now:
            return None
        owner = self.due.first()[1]
        self.due.discard(owner)
        return owner


class StorageLaneProofs:
    """一条车道只由原线程使用。最近票据与定时提醒各有界，淘汰后由原有磁盘页接管。"""

    max_owners = 16384
    max_cached_sources = 65536

    def __init__(self, lane):
        self.parts = ("data", "storage-migration", f"{lane}-idle.json")
        self._recent = OrderedDict()
        self._count = 0
        self._deadlines = KeyedHeap()

    def take_due(self):
        now = time.time()
        if self._deadlines and self._deadlines.first()[0] <= now:
            owner = self._deadlines.first()[1]
            self._deadlines.discard(owner)
            return owner
        return None

    def _forget(self, owner):
        old = self._recent.pop(owner, None)
        if old is not None:
            self._count -= len(old["sources"])

    def _keep(self, owner, record):
        self._forget(owner)
        self._recent[owner] = record
        self._count += len(record["sources"])
        while self._count > self.max_cached_sources or len(self._recent) > self.max_owners:
            self._forget(next(iter(self._recent)))
        self._deadlines.discard(owner)
        if record["due"] is not None and len(self._deadlines) < self.max_owners:
            self._deadlines.put(owner, record["due"])

    def _read(self, owner):
        if _stamp(owner, "/".join(self.parts), set(), {}) is None:
            return None
        data = read_bytes_beneath(owner, self.parts, max_bytes=_STORAGE_PROOF_MAX_BYTES)
        if not data:
            return None
        payload = json.loads(data)
        record = payload["record"]
        if (not isinstance(record, dict) or payload["sha256"] != _digest(record)
                or record["schema"] != _VERSION or record["lane"] != self.parts[-1]):
            return None
        return record

    @staticmethod
    def _matches(owner, record, version, now):
        completed = record["completed"]
        due = record["due"]
        sources = record["sources"]
        if not (type(completed) in (int, float) and completed <= now < completed + _STORAGE_LANE_AUDIT_SECONDS
                and (due is None or type(due) in (int, float) and now < due)
                and isinstance(sources, dict) and 0 < len(sources) <= _STORAGE_PROOF_MAX_SOURCES
                and record["version"] == version and record["identity"] == _owner_identity(owner)):
            return False
        parents = set()
        return all(stamp == _stamp(owner, name, parents, sources) for name, stamp in sources.items())

    # LLM: 只认查完、当时没事可做的那一次；没查完的没有记录。换了策略、到了它自己的期限就不算。
    # 函数用途: 这个人是不是一小时内刚查完，这期间他的库再怎么变都不必重查。
    def looked_recently(self, owner, policy):
        record, now = self._recent.get(owner), time.time()
        return (record is not None and 0 <= now - record["completed"] < OWNER_STORAGE_REVISIT_SECONDS
                and (record["due"] is None or now < record["due"]) and record["version"] == _digest(policy))

    def begin(self, owner, policy):
        """只从原有的分页、活动、重试和到期入口调用，不逐拍遍历缓存或读票。"""
        now = time.time()
        version = _digest(policy)
        try:
            record = self._recent.get(owner)
            if record is None:
                record = self._read(owner)
            if record and self._matches(owner, record, version, now):
                self._keep(owner, record)
                return None
        except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            pass  # 损坏、读不到或无法核对，必须按原流程推进。
        self._forget(owner)
        self._deadlines.discard(owner)
        return StorageObservation(owner, version)

    def finish(self, observation, policy, *, durable=True):
        now = time.time()
        if not observation.valid or policy is None:
            return False
        owner = observation.owner
        record = {"schema": _VERSION, "lane": self.parts[-1], "identity": observation.identity,
                  "version": observation.version, "completed": now, "due": observation.due,
                  "sources": observation.sources}
        try:
            if not self._matches(owner, record, _digest(policy), now):
                return False
            if durable:
                raw = json.dumps({"record": record, "sha256": _digest(record)}, separators=(",", ":")).encode()
                if len(raw) > _STORAGE_PROOF_MAX_BYTES:
                    return False
                write_bytes_atomic_beneath(owner, self.parts, raw)
        except (OSError, TypeError, ValueError, OverflowError):
            return False
        self._keep(owner, record)
        return True


class LegacySweep:
    """分页合包只能用同一轮从头到尾的有界来源。中途接管或丢失前缀时，不签本轮。"""

    max_sources = _STORAGE_PROOF_MAX_SOURCES

    def __init__(self, owner):
        self.owner = owner
        self.cursor = None
        self.index = None
        self.sources = {}
        self.valid = False
        self.due = None

    def page(self, scan, before, after, due=None):
        if before is None:
            self.sources.clear()
            self.valid = True
        elif self.cursor != _digest(before):
            self.valid = False
        self.cursor = None if after is None else _digest(after)
        self.index = Path(scan.key[0])
        self.due = due
        if not self.valid or scan.overflow:
            self.valid = False
            return
        for name, stamp in scan.stamps.items():
            # 索引按分页推进持续写游标，不属于散文件；只在完整轮末核对最终索引代次。
            if name in (scan.key[0], scan.key[0] + "-wal", scan.key[0] + "-journal"):
                continue
            if self.sources.setdefault(name, stamp) != stamp or len(self.sources) > _STORAGE_PROOF_MAX_SOURCES:
                self.valid = False
                break

    def seal(self, proof):
        if self.cursor is not None or not self.valid or not self.sources:
            proof.valid = False
            return
        for name, stamp in self.sources.items():
            path = Path(name)
            proof.watch(path)
            expected = list(stamp) if stamp is not None else None
            if proof.sources.get(path.relative_to(self.owner).as_posix()) != expected:
                proof.valid = False
                return
        proof.database(self.index)
        proof.expires(self.due)
