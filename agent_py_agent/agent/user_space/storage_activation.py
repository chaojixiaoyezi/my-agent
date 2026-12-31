"""单维护车道的存储切换：每次一个发现页或一个重试页；不启动任务。"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import sys
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from ..common import runtime_process_discovery as fence
from ..common.runtime_launch_paths import RuntimeLayout
from ..contracts.storage_lane_budget import lane_cycle_generation
from ..runtime_db.schema import runtime_db_path
from ..runtime_db.storage_generation import (
    EXPORT_TOKEN_KEY,
    raise_storage_generation,
    storage_headers,
)
from . import owner_state as state
from . import storage_control as control
from .owner_resolver import _owner_id, owner_identity_from_owner_id

_LOG = logging.getLogger(__name__)
_MAIN = "local/main"
# 首次复查失败用户的等待时间；连续失败加倍，最多等一轮重新发现。
_STORAGE_ACTIVATION_RETRY_SECONDS = 3600
# 已结束的用户发现轮次之间的间隔，重启不从头计时。
_STORAGE_ACTIVATION_REPASS_SECONDS = 24 * 3600
# 续片有独立进度合同；其余瞬态码共享一户的短重试预算，不能靠轮换原因重新取满。
# 引用清点每拍都往前走，也算续片：按失败翻倍等待的话，几千片永远做不完。
_PROGRESS = frozenset({"more", "yielded", "RETIRE_BUDGET_EXHAUSTED", "references_pending"})
# 同户无进展时，最多连续安排几次立即重试。
_IMMEDIATE_RETRY_COUNT = 3
# 用尽立即重试后首次等待的秒数；此后翻倍，以上述失败用户的首次等待时间封顶。
_FIRST_RETRY_SECONDS = 60
# 确认有短正文余量的同户续片最短间隔（秒）。
_K2A_CATCHUP_SECONDS = 10
# 单网关每个续片间隔最多服务的户数，正常分钟拍不占快片名额。
_K2A_CATCHUP_OWNERS_COUNT = 2
# 业务行前进不改变旧件身份：续办时仍要逐字核对原绑定，只重新取得本次修订。
_OLD_PROOF = frozenset({
    "RETIRE_PROOF_CHANGED", "RETIRE_LOCK_BUSY", "RETIRE_BUDGET_EXHAUSTED",
    "RETIRE_MERGED_IMAGE_CHANGED", "RETIRE_RECHECK_REQUIRED",
})


@dataclass(frozen=True)
class _ReleaseLayout(RuntimeLayout):
    """离线发行包的前缀在 releases/<版>/runtime；仍按发行目录识别旧版本。"""

    moved_runtime: Path | None = None

    def prefix(self, path):
        if self.moved_runtime and path.is_relative_to(self.moved_runtime) and ".." not in path.parts:
            return self.target
        return super().prefix(path)

    def stamp(self):
        import stat

        if (self.prefix(self.target) != self.target or self.target.parent != self.releases
                or self.target.resolve(strict=True) != self.target
                or (self.target / "runtime").resolve(strict=True) != (self.moved_runtime or self.target / "runtime")):
            raise ValueError("inventory_gap")
        info = (self.target / "runtime/my-agent-release.json").lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns <= 0:
            raise ValueError("inventory_gap")
        return info.st_dev, info.st_ino, info.st_mtime_ns

    def _managed(self, executable, prefix):
        if self.moved_runtime and executable.parent == self.moved_runtime / "bin":
            return super()._managed(executable, self.moved_runtime)
        if prefix is not None and prefix.parent == self.releases:
            return super()._managed(executable, prefix / "runtime")
        return super()._managed(executable, prefix)


def current_layout(prefix=None):
    declared = Path(sys.prefix)
    here = declared.resolve(strict=True)
    launch = Path(sys.executable).parent.parent
    if launch != declared and launch.name == "runtime" and launch.resolve(strict=True) == here:
        declared = launch
    release = declared.parent.resolve(strict=True) if declared != here and declared.name == "runtime" else here.parent
    pinned = release.parent.name == "releases" and "runtime" in (declared.name, here.name)
    base = release.parents[1] if pinned else prefix or here.parent
    if prefix is not None and prefix != base:
        raise ValueError("inventory_gap")
    current = (base / "current").resolve(strict=True)
    if pinned or current.parent == base / "releases":
        target = release if pinned else current
        moved = here if here != target / "runtime" else None
        if moved and Path(sys.executable).resolve(strict=True).parent != moved / "bin":
            raise ValueError("identity_changed")
        layout = _ReleaseLayout(target, base, base / "releases", moved_runtime=moved)
    else:
        layout = RuntimeLayout(here, base, base / "releases")
    if current != layout.target:
        raise ValueError("identity_changed")
    layout.stamp()
    return layout


def discover(layout):
    result = fence.discover_runtime_processes(layout, inventory_factory=fence.HostInventory)
    if result.status == "ready":
        own = [p for p in result.targets if p.pid == os.getpid()]
        if (result.old or result.unattributed or result.retry_at is not None or len(own) != 1
                or own[0].runtime_path != Path(layout.target.name) or own[0].kind != "target"
                or own[0].start_ns <= 0):
            return fence.FenceResult("inventory_gap")
    return result


def _raised(root):
    with control.runtime_snapshot(runtime_db_path(root)) as db:
        if db.execute("SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone():
            raise state.OwnerStateError("handoff_pending")
        return storage_headers(db)[1]


def _core_idle(details):
    # 空主户可放行独立核心域，但不是短正文的升代见证。
    if not isinstance(details, dict):
        return False
    core = [details.get(d.name) for e in control.ENABLED if not e.prepare for d in e.domains]
    return bool(core) and all(code == "idle" for code in core)


def _deferred_main(db):
    # 到期或主动通知仍须走完整访问。
    return db.execute("""SELECT 1 FROM owner_rechecks c WHERE c.owner=? AND c.due>?
                         AND NOT EXISTS (SELECT 1 FROM queue q WHERE q.owner=c.owner)""",
                      (_MAIN, time.time())).fetchone() is not None


def _canonical(owner):
    identity = owner_identity_from_owner_id(owner)
    if _owner_id(identity) != owner or (owner != _MAIN and identity.provider != "feishu"):
        raise ValueError("invalid_owner")
    return owner


def _entry(root, entry, stored, deadline, options):
    fresh = {}

    def proof_for(domain):
        previous = stored.get(domain.name)
        if entry.proof_for is None:
            raise state.OwnerStateError("RETIRE_PROOF_MISSING")
        proof = entry.proof_for(root, domain, previous)
        if previous is not None and (not proof or proof.binding() != previous):
            raise state.OwnerStateError("RETIRE_PROOF_CHANGED")
        if proof:
            fresh[domain.name] = proof.binding()
        return proof

    # 核验、升代和前一组的耗时不占本组的片；调用方明确指定的绝对截止点不续期。
    if deadline is None:
        deadline = time.monotonic() + 2
    outcomes = entry.activate(root, ready=True, proof_for=proof_for, deadline_s=deadline, **options)
    if set(outcomes) != {d.name for d in entry.domains}:
        raise ValueError("missing_domain")
    codes = {}
    for domain in entry.domains:
        imported, retired = outcomes[domain.name]
        code = imported.state
        if code == "imported":
            code = "ready" if retired is None or retired.state == "retired" else retired.state
            # 仅核实到原名仍在、尚未改名的 K1 断链。旧写者、暂名、来源或户身份有疑均照旧拒绝。
            if (code == "RETIRE_MERGED_IMAGE_UNVERIFIED" and imported.retained and not retired.removed
                    and domain.name in fresh and domain in control.CoreStateMigration.domains):
                code = "RETIRE_SOURCE_KEPT"
        if code not in control.REASONS:
            code = "activation_unverified"
        if code in _OLD_PROOF and domain.name in fresh:
            stored[domain.name] = fresh[domain.name]
        elif code != "busy" and code not in _OLD_PROOF:
            stored.pop(domain.name, None)
        codes[domain.name] = code
    return codes


def _activate(root, proofs, deadline, layout, details, plans, main_raised=True, cycle_generation=0, *, k2a_idle=None):
    from ..memory_store.retention_scan import release_owner_pin_builds

    keep_pins = False
    try:
        checked = []
        for entry in control.ENABLED:
            if k2a_idle is not None:
                if entry.domains != (state.LOCAL_STORE_SHORT_BODY,):
                    continue
                if not k2a_idle():
                    return "foreground"
            work = entry.prepare(layout) if entry.prepare else None
            if k2a_idle is not None:
                if work is None:
                    return "activation_unverified"
                work.catchup_idle = k2a_idle
            if work:
                work.cycle_generation = cycle_generation
                # 续点只记负面调度提示，不缓存引用、资格、证明或写句柄。
                work.plan = plans.setdefault(root, work.plan)
                plans.move_to_end(root)
                if len(plans) > state._OWNER_STATE_MAX_ENTRIES:
                    plans.popitem(last=False)
            options = {"work": work} if work else {}
            eligible = entry.eligible(root, **options)
            if eligible is True:
                if k2a_idle is not None and work.catchup is not None:
                    # 投影补账没有短正文页回执；沿普通拍调度，不借前一页的正向提示。
                    return "LOCAL_STORE_PROJECTION_PENDING"
                checked.append((entry, options))
            elif eligible is False:
                reason = work.reason if work else "idle"
                if reason not in control.REASONS:
                    reason = "activation_unverified"
                details.update((d.name, reason) for d in entry.domains)
            else:
                raise ValueError("domain_gate_unconfirmed")
        if checked:
            # 先升代；只有原位域且没有已确认的状态库时，不制造无法回导的空第三代。
            with state._owner(root) as owner:
                owner.check()
                if all(entry.prepare for entry, _ in checked) and not owner.state_file():
                    return "LOCAL_STORE_OWNER_WITNESS_REQUIRED"
                if not _raised(root):
                    if k2a_idle is not None:
                        return "LOCAL_STORE_OWNER_GENERATION_REQUIRED"
                    # 补账只用原来已切换的户。即使本拍另一个域可升代，也须等下次从头复核。
                    ordinary = []
                    for entry, options in checked:
                        # absent: 这个域没有补账工作时 options 里没有 work（None），就没有 catchup
                        if getattr(options.get("work"), "catchup", None) is not None:
                            details[state.LOCAL_STORE_SHORT_BODY.name] = "LOCAL_STORE_OWNER_GENERATION_REQUIRED"
                        else:
                            ordinary.append((entry, options))
                    if not ordinary:
                        return "LOCAL_STORE_OWNER_GENERATION_REQUIRED"
                    checked = ordinary
                    raise_storage_generation(runtime_db_path(root))
                owner.check()
                if not _raised(root):
                    return "generation_pending"
                confirmed = {}
                for entry, options in checked:
                    if k2a_idle is not None and not k2a_idle():
                        return "foreground"
                    # 先核本户。页首的主户代标只能提前延期，不能替代绑定与退源时的实时核验。
                    if not main_raised and entry.domains == (state.LOCAL_STORE_SHORT_BODY,):
                        confirmed[state.LOCAL_STORE_SHORT_BODY.name] = "LOCAL_STORE_MAIN_GENERATION_REQUIRED"
                        continue
                    confirmed.update(_entry(root, entry, proofs, deadline, options))
                owner.check()
                details.update(confirmed)
        codes = details.values()
        outcome = None
        for code in codes:
            if control.bucket(code) == "failed":
                outcome = code
                break
        if outcome is None:
            for priority in (control.RETRY, control.RECHECK, {"RETIRE_SOURCE_KEPT"}):
                for code in codes:
                    if code in priority:
                        outcome = code
                        break
                if outcome is not None:
                    break
        if outcome is None:
            outcome = "ready" if "ready" in codes else "idle"
        short = details.get(state.LOCAL_STORE_SHORT_BODY.name)
        keep_pins = (
            control.bucket(outcome) != "failed"
            and short in {"references_pending", "MEMORY_RETENTION_PIN_SOURCE_CHANGED", "more", "yielded",
                          "RETIRE_BUDGET_EXHAUSTED"}
        )
        return outcome
    except state.OwnerStateError as exc:
        return exc.code if exc.code in control.REASONS else "activation_unverified"
    except (OSError, sqlite3.Error) as exc:
        if state._activation_interrupted(exc):
            if isinstance(exc, BlockingIOError) or isinstance(exc, sqlite3.Error) and state._sqlite_busy(exc):
                return "busy"
            return "activation_interrupted"
        return "activation_db_unavailable" if isinstance(exc, sqlite3.Error) else "activation_io_unavailable"
    except Exception as exc:
        # 不输出异常正文或路径；未知错误只延期复查，不作立即重放的证明。
        _LOG.warning("activation_unverified error=%s", type(exc).__name__)
        return "activation_unverified"
    finally:
        if not keep_pins:
            release_owner_pin_builds(root)


def _enqueue_due(db, progress, now):
    # 到期与入队同一事务。入队后 due 置空，保留原延时供连续失败时翻倍。
    # 系统时钟若回拨到排期之前，以当前时刻重算原等待期；走表达式索引，仍然一片 16 户。
    future = db.execute("SELECT owner FROM owner_rechecks WHERE due-delay>? LIMIT 16", (now,)).fetchall()
    if future:
        with db:
            db.executemany("UPDATE owner_rechecks SET due=?+delay WHERE owner=?", ((now, k) for k, in future))
    if progress.get("main_checked"):
        due = db.execute("""SELECT owner,proofs FROM owner_rechecks
                            WHERE due<=? ORDER BY due LIMIT 16""", (now,)).fetchall()
    else:
        due = db.execute("SELECT owner,proofs FROM owner_rechecks WHERE owner=? AND due<=?",
                         (_MAIN, now)).fetchall()
    if due:
        with db:
            db.executemany("INSERT OR IGNORE INTO queue VALUES(?,?)", due)
            db.executemany("UPDATE owner_rechecks SET due=NULL WHERE owner=?", ((k,) for k, _ in due))


def _retry_delay(previous):
    # 1..3 表示立即重试的次数，此后才是等待秒数；共用同一套有界节拍。
    if previous < _IMMEDIATE_RETRY_COUNT:
        return previous + 1
    return min(max(_FIRST_RETRY_SECONDS, previous * 2), _STORAGE_ACTIVATION_RETRY_SECONDS)


def _record(db, owner, code, details, proofs):
    # record 用 REPLACE；旧结果及其外键行在同一事务内被替换。
    failed = control.bucket(code) == "failed"
    waiting = failed or ((code in control.RETRY or code in control.RECHECK) and code not in _PROGRESS)
    due = None
    row = db.execute("""SELECT c.delay FROM owner_rechecks c JOIN results r ON r.owner=c.owner
                        WHERE c.owner=? AND r.outcome=?""", (owner, control.bucket(code))).fetchone()
    if waiting:
        if failed:
            _LOG.warning("storage_activation deferred reason=%s", code)
            delay = min(row[0] * 2, _STORAGE_ACTIVATION_REPASS_SECONDS) if row else _STORAGE_ACTIVATION_RETRY_SECONDS
        else:
            # due=NULL 表示已经排队；定时入队后保留的是上次秒数。
            delay = _retry_delay(row[0] if row else 0)
        if failed or delay > _IMMEDIATE_RETRY_COUNT:
            due = time.time() + delay
    control.record(db, owner, code, details)
    if waiting:
        db.execute("INSERT INTO owner_rechecks VALUES(?,?,?,?)", (owner, due, delay, json.dumps(proofs)))
    elif row and code == "references_pending":
        # 一圈清点要分好几拍，中间几拍不算清点成功：上一圈白做以后定下的间隔留着，下次再白做就接着拉开。
        db.execute("INSERT INTO owner_rechecks VALUES(?,NULL,?,?)", (owner, row[0], json.dumps(proofs)))
    return due is not None


class Activation:
    """每个网关持一份。脏通知只提交规范身份，原凭据必须由域重验。"""

    def __init__(self, home):
        self.home = Path(home)
        self._wake = object()
        self._settled = None
        self._wake_at = self._settled_at = 0.0
        self._not_before = 0.0
        self._waited = "ready", ()  # 上次写进日志的等待原因和进程号
        self._main_header_delay = 0
        self._plans = OrderedDict()
        # 进程内排期不是退源权限。正常队列与发现游标不因快片被消费或重排。
        self._k2a_due = OrderedDict()
        self._projection_due = OrderedDict()  # owner → (monotonic due, one normal page's relative store)
        self._k2a_slots = deque(maxlen=_K2A_CATCHUP_OWNERS_COUNT)
        self._k2a_paused_until = 0.0
        self._old_after = 0
        self._old_end = None

    @property
    def idle(self):
        return self._settled is self._wake and self._settled_at <= time.time() < self._wake_at

    def _note_k2a(self, owner, code, short, plan):
        # absent: 这个根还没有计划时 self._plans.get(root) 为 None，没有 retirement_stock
        if code == short == "more" and getattr(plan, "retirement_stock", False):
            if owner in self._k2a_due or self._catchup_room():
                self._k2a_due[owner] = time.monotonic() + _K2A_CATCHUP_SECONDS
                self._k2a_due.move_to_end(owner)
        elif code != "foreground" or short not in (None, "foreground"):
            self._k2a_due.pop(owner, None)

    def _catchup_room(self):
        return len(self._k2a_due) + len(self._projection_due) < state._OWNER_STATE_MAX_ENTRIES

    def has_projection(self, owner):
        return owner in self._projection_due

    def note_projection(self, owner, store):
        if not store:
            self._projection_due.pop(owner, None)
        elif owner in self._projection_due or self._catchup_room():
            self._projection_due[_canonical(owner)] = time.monotonic() + _K2A_CATCHUP_SECONDS, store
            self._projection_due.move_to_end(owner)

    @property
    def catchup_at(self):
        if not self._k2a_due and not self._projection_due:
            return None
        # Release discovery backoff applies to body activation, never grants or gates ordinary index maintenance.
        body = max(next(iter(self._k2a_due.values())), self._not_before) if self._k2a_due else math.inf
        index = next(iter(self._projection_due.values()))[0] if self._projection_due else math.inf
        slot = self._k2a_slots[0] if len(self._k2a_slots) == _K2A_CATCHUP_OWNERS_COUNT else 0.0
        return max(min(body, index), slot, self._k2a_paused_until)

    def catchup_tick(self, keep_waiting):
        from .storage_migration import idle_foreground_window

        due = self.catchup_at
        now = time.monotonic()
        if due is None or now < due or not keep_waiting():
            return
        idle = idle_foreground_window()
        if idle is None:
            self._k2a_paused_until = now + _K2A_CATCHUP_SECONDS
            return
        while self._k2a_slots and self._k2a_slots[0] <= now:
            self._k2a_slots.popleft()
        capacity = _K2A_CATCHUP_OWNERS_COUNT - len(self._k2a_slots)
        # Merge only bounded due heads. Charge one common rolling slot per owner; each family needs its own due hint.
        heads = [(at, key) for key, at in islice(self._k2a_due.items(), capacity)
                 if self._not_before <= now and at <= now]
        heads.extend((at, key) for key, (at, _) in islice(self._projection_due.items(), capacity) if at <= now)
        owners = list(dict.fromkeys(key for _, key in sorted(heads, key=lambda row: row[0])))[:capacity]
        following = now + _K2A_CATCHUP_SECONDS
        bodies, indexes = [], []
        for owner in owners:
            if (body := self._k2a_due.get(owner)) is not None:
                if self._not_before <= now and body <= now:
                    bodies.append(owner)
                if body < following:
                    self._k2a_due[owner] = following
                    self._k2a_due.move_to_end(owner)
            if (entry := self._projection_due.get(owner)) is not None:
                at, store = entry
                if at <= now:
                    indexes.append((owner, store))
                if at < following:
                    self._projection_due[owner] = following, store
                    self._projection_due.move_to_end(owner)
            self._k2a_slots.append(following)

        def available():
            return idle() and keep_waiting()

        for owner, store in indexes:
            if not available():
                return
            try:
                from .owner_maintenance import continue_derived_index

                root = self.home / "owners" / _canonical(owner)
                more = continue_derived_index(self.home, root, store, available, now=time.time())
                if available():
                    self.note_projection(owner, store if more else "")
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                self._projection_due.pop(owner, None)
        if bodies and available():
            try:
                self._catchup_pages(bodies, available)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                for owner in bodies:
                    self._k2a_due.pop(owner, None)

    def _queued_k2a(self, owners):
        short = state.LOCAL_STORE_SHORT_BODY.name
        if state.LOCAL_STORE_SHORT_BODY not in control.domains():
            self._k2a_due.clear()
            return (), 0
        with control.snapshot(self.home, readonly_shm=True) as db:
            progress = control.read(db, "progress", {}) if db is not None and not control.has_pending(db) else {}
            if (not progress.get("main_checked") or progress.get("domains") != [
                    [d.name, d.layout_version] for d in control.domains()] or self.idle):
                self._k2a_due.clear()
                return (), 0
            queued = []
            for owner in owners:
                if (db.execute("""SELECT 1 FROM queue q JOIN results r ON r.owner=q.owner
                                  WHERE q.owner=? AND r.reason='more'""", (owner,)).fetchone()
                        and control.read(db, "domains:" + owner, {}).get(short) == "more"):
                    queued.append(owner)
                else:
                    self._k2a_due.pop(owner, None)
        return queued, lane_cycle_generation(progress)

    def _catchup_pages(self, owners, still_idle):
        from ..io.sqlite_scope import sqlite_owner_lane

        queued, generation = self._queued_k2a(owners)
        if not queued or not still_idle():
            return
        # 只借分钟拍已排队的顺序，不借其发行栅栏、主户升代、pin 或工作区凭据。
        layout = current_layout()
        main = self.home / "owners" / _MAIN
        if not still_idle():
            return
        main_raised = discover(layout).status == "ready" and _raised(main)
        if not main_raised:
            self._k2a_due.clear()
            return
        for owner in queued:
            if not still_idle():
                return
            root = self.home / "owners" / _canonical(owner)
            details = {}
            with sqlite_owner_lane(root):
                code = _activate(root, {}, None, layout, details, self._plans,
                                 main_raised, generation, k2a_idle=still_idle)
            if still_idle():
                self._note_k2a(owner, code, details.get(state.LOCAL_STORE_SHORT_BODY.name), self._plans.get(root))
            # 正常队列、核心域凭据及发现结果均留给正常拍；快片只推进原域的原有断点。

    def _settle(self, db, progress, token):
        now = time.time()
        if self._old_end or db.execute("SELECT 1 FROM owner_rechecks WHERE due-delay>? LIMIT 1", (now,)).fetchone():
            return
        self._settled_at = now
        if progress.get("main_checked"):
            due = db.execute("SELECT due FROM owner_rechecks WHERE due IS NOT NULL ORDER BY due LIMIT 1").fetchone()
        else:
            due = db.execute("SELECT due FROM owner_rechecks WHERE owner=? AND due IS NOT NULL", (_MAIN,)).fetchone()
        self._wake_at = progress["repass_at"]
        if due:
            # 主户未过门时，不为还不能处理的其他用户启动空轮。
            self._wake_at = min(self._wake_at, due[0]) if progress.get("main_checked") else due[0]
        self._settled = token

    def notify(self, owner):
        if not control.ENABLED:
            return
        # 即便同一户已有重试，片内发生的新通知也要另给 rowid；提交只消费本次已见的那一条。
        control.enqueue(self.home, """INSERT OR REPLACE INTO queue VALUES(?,COALESCE(
                        (SELECT proofs FROM queue WHERE owner=?),'{}'))""", (_canonical(owner), owner))
        self._wake = object()

    def notify_projection(self, owner):
        """只提前复查已预约且仍等投影的本户。原证明、计时及各库等待不变。"""
        if state.LOCAL_STORE_SHORT_BODY not in control.domains():
            return
        owner = _canonical(owner)
        # 一条语句同时核对当前原因、预约和去重；已有排位不换 rowid，也不覆盖在途证明。
        queued = control.enqueue(self.home, """INSERT INTO queue(owner,proofs)
                SELECT c.owner,c.proofs FROM owner_rechecks c JOIN results r ON r.owner=c.owner
                WHERE c.owner=? AND r.reason='LOCAL_STORE_PROJECTION_PENDING'
                ON CONFLICT(owner) DO NOTHING""", (owner,))
        if queued == 1:
            self._wake = object()

    def _old_drops(self, db, progress, now):
        # 旧版已丢队的结果只触发重新发现，不能从旧行取路径、身份或凭据。每个控制器至多一轮。
        if self._old_end == 0:
            return
        if self._old_end is None:
            # 管理员停服修权后立即复查。每个控制器只做一次；仅限已排期的权限拒绝，原延时留给再次失败翻倍。
            with db:
                db.execute("""UPDATE owner_rechecks SET due=? WHERE due>?
                              AND EXISTS (SELECT 1 FROM results r WHERE r.owner=owner_rechecks.owner
                                          AND r.outcome='failed' AND r.reason=?)""",
                           (now, now, control.PERMISSION_DENIED))
            self._old_end = 0
            if not progress.get("main_checked"):
                # 旧版可能把未过主户的整轮记成完成；启动时只重开一次，仍按原户的 due 避让。
                if progress.get("done"):
                    progress.update(after=None, done=False)
                return
            previous = db.execute("""SELECT 1 FROM results r WHERE owner=? AND outcome='failed'
                                     AND NOT EXISTS(SELECT 1 FROM owner_rechecks c WHERE c.owner=r.owner)""",
                                  (_MAIN,)).fetchone()
            if previous:
                progress.update(main_checked=False, after=None, done=False)
                return
            if not db.execute(
                    "SELECT 1 FROM totals WHERE kind='feishu' AND outcome='failed' AND n>0 LIMIT 1").fetchone():
                return
            # 固定初始上界，正常重排和新写都不会把尾部推远；只走 rowid 范围，不在条件里过滤原因。
            last = db.execute("SELECT rowid FROM results ORDER BY rowid DESC LIMIT 1").fetchone()
            self._old_end = last[0] if last else 0
        rows = db.execute("""SELECT r.rowid,r.kind,r.outcome,c.owner FROM results r
                             LEFT JOIN owner_rechecks c ON c.owner=r.owner
                             WHERE r.rowid>? AND r.rowid<=? ORDER BY r.rowid LIMIT 16""",
                          (self._old_after, self._old_end)).fetchall()
        if any(k == "feishu" and outcome == "failed" and saved is None for _, k, outcome, saved in rows):
            progress.update(after=None, done=False)
            self._old_end = 0
        elif len(rows) < 16 or rows[-1][0] >= self._old_end:
            self._old_end = 0
        else:
            self._old_after = rows[-1][0]

    def tick(self):
        if not control.ENABLED or self.idle or time.monotonic() < self._not_before:
            return
        self._settled = None
        try:
            self._tick(self._wake)
        except (OSError, sqlite3.Error) as exc:
            # 账本自身正忙时也不能把进程内游标标成完成；下一片重读持久化进度。
            if not state._activation_interrupted(exc):
                raise

    def _tick(self, token):
        completed = ()

        # 函数用途: 保留本拍已执行的发现页，换库只重新核对排期和写结果。
        def step(db):
            nonlocal completed
            if control.has_pending(db):
                self._settled_at = time.time()
                self._wake_at = self._settled_at + fence.STORAGE_FENCE_RECHECK_SECONDS
                self._settled = token
                return
            signature = [[d.name, d.layout_version] for d in control.domains()]
            progress = control.read(db, "progress", {})
            if progress.get("domains") != signature:
                progress = {"domains": signature, "cycle_generation": lane_cycle_generation(progress)}
            now = time.time()
            if progress.get("done"):
                due = progress.get("repass_at")
                if (type(due) not in (int, float) or not math.isfinite(due)
                        or due > now + _STORAGE_ACTIVATION_REPASS_SECONDS):
                    # 兼容无时钟的旧账本和时钟回拨；正常重启不续期。
                    progress["repass_at"] = now + _STORAGE_ACTIVATION_REPASS_SECONDS
                    with db:
                        control.write(db, "progress", progress)
                if now >= progress["repass_at"]:
                    # 即使本片主户再次失败并直接进入 done，也必须消费旧轮期限。
                    progress.pop("repass_at")
                    progress.update(main_checked=False, after=None, done=False, retry_next=False,
                                    cycle_generation=lane_cycle_generation(progress, wrapped=True))
            self._old_drops(db, progress, now)
            _enqueue_due(db, progress, now)
            queued = db.execute("SELECT rowid,owner,proofs FROM queue ORDER BY rowid LIMIT 16").fetchall()
            if progress.get("done"):
                if progress.get("main_checked"):
                    waiting = not queued
                else:
                    waiting = (not db.execute("SELECT 1 FROM queue WHERE owner=?", (_MAIN,)).fetchone()
                               and os.path.lexists(self.home / "owners" / _MAIN))
                if waiting:
                    self._settle(db, progress, token)
                    return
            waiting_for = ()
            try:
                layout = current_layout()
                seen = discover(layout)
                status, waiting_for = seen.status, seen.waiting_for
            except (ValueError, OSError):
                status = "visibility_unknown"
            progress["discovery"] = status if status in control.DISCOVERY else "inventory_gap"
            if (status, waiting_for) != self._waited:
                self._waited = status, waiting_for
                if status != "ready":
                    _LOG.warning("STORAGE_ACTIVATION_WAITING reason=%s pids=%s", status, list(waiting_for))
            if status != "ready":
                progress["reason"] = progress["discovery"]
                self._not_before = time.monotonic() + fence.STORAGE_FENCE_RECHECK_SECONDS
            else:
                page = self._advance(db, progress, queued, layout, completed)
                if page is not None:
                    first, completed = page
                    self._record_page(db, progress, first, completed)
            if progress.get("done"):
                progress.setdefault("repass_at", time.time() + _STORAGE_ACTIVATION_REPASS_SECONDS)
            else:
                progress.pop("repass_at", None)
            with db:
                control.write(db, "progress", progress)
            if progress.get("done"):
                active = (db.execute("SELECT 1 FROM queue LIMIT 1") if progress.get("main_checked")
                          else db.execute("SELECT 1 FROM queue WHERE owner=?", (_MAIN,)))
                if not active.fetchone():
                    self._settle(db, progress, token)

        control.write_step(self.home, step)

    def _advance(self, db, progress, queued, layout, completed):
        from ..owner_wake_discovery import OwnerHomeDiscoveryPage, OwnerHomeDiscoveryTarget

        owners = self.home / "owners"
        main = owners / _MAIN
        # 换过注册表时没有本轮游标，不能沿用上个布局的域结果。
        present = os.path.lexists(main)
        main_raised = False
        first = present and not (progress.get("main_checked") or "main_checked" in progress and _deferred_main(db))
        if not present:
            row = db.execute("SELECT rowid FROM queue WHERE owner=?", (_MAIN,)).fetchone()
            if row:
                # 不把账本写事务带进其他户的核验。due-delay 仍是本次排期时刻。
                with db:
                    db.execute("DELETE FROM queue WHERE rowid=? AND owner=?", (row[0], _MAIN))
                    delay = _STORAGE_ACTIVATION_RETRY_SECONDS
                    db.execute("UPDATE owner_rechecks SET due=?,delay=? WHERE owner=?",
                               (time.time() + delay, delay, _MAIN))
            queued = [item for item in queued if item[1] != _MAIN]
            if progress.get("done"):
                if not progress.get("main_checked"):
                    # 主户在升代前离场，本轮还没发现其他户。即使有单户通知，也先恢复正常分页。
                    progress.update(after=None, done=False, retry_next=False)
                elif not queued:
                    return
        elif not first:
            idle = False
            try:
                idle = _core_idle(control.read(db, "domains:" + _MAIN, {}))
                if not idle or os.path.lexists(runtime_db_path(main)):
                    main_raised = _raised(main)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                if not idle and state._activation_interrupted(exc) and _deferred_main(db):
                    self._main_header_delay = _retry_delay(self._main_header_delay)
                    if self._main_header_delay > _IMMEDIATE_RETRY_COUNT:
                        self._not_before = time.monotonic() + self._main_header_delay
                    # 已完成的轮次只欠本次通知；保留游标和重扫期限，下拍仍先核实主户。
                    progress["reason"] = "updating"
                    if not progress.get("done"):
                        progress.update(main_checked=False, retry_next=bool(queued))
                    return
            first = not (idle or main_raised)
        self._main_header_delay = 0
        retry = bool(queued) and (progress.get("done") or progress.get("retry_next"))
        if first:
            retry = False
        else:
            progress["main_checked"] = True
            if not retry:
                queued = []

        cycle_generation = lane_cycle_generation(progress)

        def visit(root, *, ready):
            owner = root.relative_to(owners).as_posix()
            if first and root != main:
                raise state.OwnerStateError("main_required")
            if not ready or (root != main and root.parts[-3] != "feishu"):
                return None
            _canonical(owner)
            row = db.execute("SELECT rowid,proofs FROM queue WHERE owner=?", (owner,)).fetchone()
            # 发现页可能先于该户退避截止点到达；未到期的不重放，也不丢掉已保存的凭据。
            if not row and db.execute("SELECT 1 FROM owner_rechecks WHERE owner=? AND due>?",
                                      (owner, time.time())).fetchone():
                return None
            proofs = json.loads(row[1]) if row else {}
            # 只复用本拍已执行的结果，不消费后来通知的 rowid，也不移植旧凭据。
            for item in completed:
                if item and item[0] == owner and item[1] is not None:
                    return owner, item[1], proofs, None, item[4]
            if time.monotonic() >= deadline:
                # 发现页已越过本户；以原队列承接未执行项，保留原证明和已发布的状态。
                return owner, None, proofs, row[0] if row else None, {}
            plan = self._plans.get(root)
            if row and plan is not None and plan.timed_recheck is not None:
                # 通知可先入队，不能借此缩短逐库等待。只有到期入队才同时满足这两个条件。
                timed = db.execute("""SELECT r.reason FROM owner_rechecks c JOIN results r ON r.owner=c.owner
                                      WHERE c.owner=? AND c.due IS NULL AND c.delay>?""",
                                   (owner, _IMMEDIATE_RETRY_COUNT)).fetchone()
                if timed and timed[0] in control.RECHECK:
                    plan.resume_timed_recheck()
            details = {}
            # 页截止只决定是否开始访问下一户，不能让已准入的户每次都拿到过期的片。
            code = _activate(root, proofs, None, layout, details, self._plans,
                             root == main or main_raised, cycle_generation)
            short = details.get(state.LOCAL_STORE_SHORT_BODY.name)
            self._note_k2a(owner, code, short, self._plans.get(root))
            if short not in control.RETRY and short not in control.RECHECK:
                self._plans.pop(root, None)
            for domain in control.domains():
                details.setdefault(domain.name, code)
            return owner, code, proofs, row[0] if row else None, details

        def page(owners_dir, *, after_cursor=None, limit=None):
            items = tuple(OwnerHomeDiscoveryTarget(None, owners / _canonical(k)) for _, k, _ in queued)
            return OwnerHomeDiscoveryPage(items, None, len(items))

        deadline = time.monotonic() + 2
        after = progress.get("after")
        cursor = state.Cursor(not first, tuple(after) if after else None)
        try:
            following, results = state.advance_slice(
                owners, None, cursor=cursor, limit=1 if first else 16, ready=True, visit=visit,
                discover_page=page if retry else None)
        except state.OwnerStateError as exc:
            progress["reason"] = "main_required" if exc.code == "main_required" else "owner_page_incomplete"
            return
        progress["retry_next"] = not retry
        progress["reason"] = "ready"
        if not retry:
            progress.update(main_checked=following.main_checked, after=following.after, done=following.done)
        return first, results

    # 函数用途: 只登记已返回的结果，不能因控制库坏页重新执行用户域维护。
    def _record_page(self, db, progress, first, results):
        main = self.home / "owners" / _MAIN
        again = []
        for item in results:
            if not item:
                continue
            owner, code, proofs, rowid, details = item
            if rowid is not None:
                db.execute("DELETE FROM queue WHERE owner=? AND rowid=?", (owner, rowid))
            waiting = code is not None and _record(db, owner, code, details, proofs)
            if code is None or not waiting and (code in control.RETRY or code in control.RECHECK):
                again.append((code is not None, owner, json.dumps(proofs)))
            if code is None:
                progress["reason"] = "RETIRE_BUDGET_EXHAUSTED"
                continue
            if code != "ready":
                progress["reason"] = code
            progress["visited"] = progress.get("visited", 0) + 1
        # 这一拍没轮到的户排在前面，做过一片的排到它们后面；否则大账号每拍都占着队首，别人一直等。
        for _, owner, proofs in sorted(again, key=lambda row: row[0]):
            db.execute("""INSERT INTO queue VALUES(?,?) ON CONFLICT(owner)
                          DO UPDATE SET proofs=excluded.proofs""", (owner, proofs))
        if first:
            item = results[0] if results else None
            if item and item[1] is not None:
                try:
                    if _core_idle(item[4]) or _raised(main):
                        return
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    if state._activation_interrupted(exc):
                        progress.update(main_checked=False, done=False, reason="updating")
                        return
            # 主户有工作且尚未确认升代，保留原到期及通知路径。
            progress.update(main_checked=False, done=True)
            if not results or progress["reason"] == "ready":
                progress["reason"] = "main_required"
