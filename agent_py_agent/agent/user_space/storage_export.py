"""已封口的小域回导。进程盘点、停服和交接由调用方负责。

发布方必须冻结写者并交付完整清单；车道、版本和旁锁都不能代替该前提。
先在户库记录计划，再在运行库绑定令牌；仅全员验证后消费令牌并复原代际。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.runtime_process_discovery import FenceResult, RuntimeProcess
from ..io.readonly_sqlite import _projection_directory, _regular_file_stat
from ..io.sqlite_scope import current_connection_scope, sqlite_owner_lane
from ..runtime_db.schema import published_blob_headers, runtime_db_path
from ..runtime_db.storage_generation import (
    EXPORT_TOKEN_KEY,
    restore_storage_generation,
    storage_headers,
)
from . import owner_state as state
from . import storage_rebind
from .owner_state import Domain, OwnerStateError, Row, canonical_digest

# 原名之外，最多登记八个独立新暂名；这是每项的持久重试上限。
_EXPORT_TEMP_RETRY_COUNT = 8


@dataclass
class ExportSummary:
    kept_temps: int = 0


@dataclass(frozen=True)
class ExportObservation:
    """可信发布控制器的全范围 290 结果；受限 PID 范围不能用于回导。"""
    result: FenceResult
    full_inventory: bool
    observed_ns: int


@dataclass(frozen=True)
class ExportFence:
    """发布者须自停服起持续封住重启和写者；新鲜观测不能替代该合同。"""
    exporter: RuntimeProcess
    publish: Callable[[], ExportObservation]
    # 同一次停服核验的文件身份交给最后的交接检查；进程重入没有这份证据，必须重读。
    verified_files: dict = field(default_factory=dict, repr=False, compare=False)

    def check(self):
        before = time.monotonic_ns()
        observation = self.publish()
        _require(type(observation) is ExportObservation and observation.full_inventory is True
                 and type(observation.observed_ns) is int
                 and before <= observation.observed_ns <= time.monotonic_ns(), "FENCE_STALE")
        result, expected = observation.result, self.exporter
        _require(type(result) is FenceResult and result.status == "ready" and result.old == ()
                 and result.unattributed == () and result.retry_at is None, "FENCE_UNCERTAIN")
        _require(type(expected) is RuntimeProcess and type(expected.pid) is int and expected.pid == os.getpid()
                 and type(expected.start_ns) is int and expected.start_ns > 0 and expected.kind == "target"
                 and isinstance(expected.runtime_path, Path)
                 and expected.runtime_path.parts == (expected.runtime_path.name,)
                 and expected.runtime_path.name not in ("", "..") and expected.reason == "exec_path"
                 and type(result.targets) is tuple and len(result.targets) == 1
                 and type(result.targets[0]) is RuntimeProcess and type(result.targets[0].pid) is int
                 and type(result.targets[0].start_ns) is int and result.targets[0] == expected, "FENCE_NOT_ALONE")
        seen = {expected.pid}
        _require(type(result.foreign_python) is tuple, "FENCE_UNCERTAIN")
        for identity in result.foreign_python:
            _require(type(identity) is tuple and len(identity) == 2
                     and all(type(n) is int and n > 0 for n in identity)
                     and identity[0] not in seen, "FENCE_UNCERTAIN")
            seen.add(identity[0])


@dataclass(frozen=True)
class Grant:
    """冻结清单的域版号及本次允许落回的旧路径（含未结项）。"""
    domain: Domain | state._LocalStoreDomain
    rev: int
    targets: tuple[str, ...]
    # 默认只收调用方的原凭据；封口后核心域可续本户已提交的意图，不改写冻结授权。
    retire_proofs: tuple[state.RetireProof, ...] = ()
    # 已由上一批交回文件，尚未重导。保留域水位，但没有本轮写目标。
    file_owned: bool = False


@dataclass(frozen=True)
class OwnerExport:
    root: Path
    epoch: str
    grants: tuple[Grant, ...]
    # 仅全户冻结清单携带。独立调用不能据当前头推断已经消费过本批令牌。
    prior: dict | None = None
    # Bound by the global stopped batch; no FR grants leaves legacy tokens byte-identical.
    file_domains: tuple[tuple[int, str, str], ...] = ()


@dataclass(frozen=True)
class _File:
    name: str
    payload: bytes
    sqlite: bool
    lock_id: tuple[int, int] | None
    parent: tuple[int, int]
    sha: str


@dataclass(frozen=True)
class _Plan:
    grant: Grant
    digest: tuple[int, str]
    files: tuple[_File, ...]
    retained: dict
    delta: dict
    workspaces: tuple[Row, ...] = ()


@dataclass(frozen=True)
class _Candidate:
    temp: str
    stamp: tuple | None
    reappeared: bool
    attempt: int


def _require(ok, why):
    if not ok:
        raise OwnerStateError("OWNER_STATE_EXPORT_" + why)


@contextmanager
def _scratch(item):
    if not item.sqlite:
        yield item.payload
        return
    # 仅接收完整、独立、无需 WAL 的旧库页像，不回放日志或执行导出器提供的 SQL。
    _require(item.payload[:16] == b"SQLite format 3\x00" and item.payload[18:20] == b"\x01\x01", "SQLITE_FORMAT")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(item.payload)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        _require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                 and db.execute("PRAGMA foreign_key_check").fetchone() is None, "SQLITE_CHECK")
        yield db


def _lock_id(path, *, optional=False):
    lock = _regular_file_stat(path.with_name(path.name + ".lock"), require_owner=True)
    if lock is None and optional:
        return None
    _require(lock and not lock.st_mode & 0o022, "SIDECAR_REQUIRED")
    return state._identity(lock)


def _check_db(path):
    _require(not any(os.path.lexists(f"{path}{ext}") for ext in ("-wal", "-shm", "-journal")), "SQLITE_NOT_DRAINED")


def _encode(root, grant, rows, retained, missing, delta, phase):
    domain = grant.domain
    _require(domain.export_live is not None, "LIVE_HOOK_REQUIRED")
    allowed = state._names(root, domain)
    names = set(grant.targets)
    _require(names and len(names) == len(grant.targets) and (retained.keys() | missing) <= names <= allowed.keys(),
             "TARGET_SET")
    if missing:
        cooperative = {s.pattern for s in domain.sources if not s.sqlite and s.writer_lock == "json_io"}
        _require(missing <= cooperative, "SOURCE_UNCERTAIN")
    remaining = state._OWNER_STATE_MAX_BYTES
    files, imported = [], []
    for name, payload in chain(domain.exporter(rows), domain.export_live(rows)):
        _require(name in names and isinstance(payload, bytes), "TARGET_UNAPPROVED")
        names.remove(name)
        remaining -= len(payload)
        _require(remaining >= 0, "BYTE_LIMIT")
        path = root / name
        _require(not path.name.startswith(".export-"), "TARGET_UNAPPROVED")
        with _projection_directory(path, read_only=True, require_private_directory=False) as (fd, _):
            state._legacy_source(root, name, parents_only=True)
            if allowed[name]:
                _require(name in retained, "SQLITE_SOURCE_REQUIRED")
                _check_db(path)
            optional = not allowed[name] and (phase == "exported" or (name in missing and name not in delta))
            lock = _lock_id(path, optional=optional)
            item = _File(name, payload, allowed[name], lock, state._identity(os.fstat(fd)),
                         hashlib.sha256(payload).hexdigest())
        if name in delta:
            # 只认原写者已经完整交付的最终像。需要拼接、改写或删行时须重新封口。
            _require(delta[name].stamp[-1] == item.sha, "TARGET_REAPPEARED")
        if phase != "exported":
            with _scratch(item) as scratch:
                batch = state._checked_rows(domain.importer(name, scratch), state._OWNER_STATE_MAX_ROWS - len(imported))
                _require(domain.verifier(name, scratch) == canonical_digest(batch), "SOURCE_VERIFY")
                imported.extend(batch)
        files.append(item)
    _require(not names, "TARGET_MISSING")
    digest = canonical_digest(rows)
    if phase != "exported":
        _require(canonical_digest(state._checked_rows(imported)) == digest, "DIGEST_MISMATCH")
    return _Plan(grant, digest, tuple(files), retained, delta)


def _waterline(db, ticket, grants):
    names = {g.domain.name for g in grants}
    _require(names and len(names) == len(grants)
             and names == {r[0] for r in db.execute("SELECT domain FROM meta")}, "INCOMPLETE_DOMAINS")
    active = []
    if any(g.file_owned for g in grants):
        _require(db.execute("SELECT current FROM export_binding").fetchall() == [(ticket.epoch,)], "BINDING_CHANGED")
    for grant in grants:
        status = state._status(db, grant.domain, ticket)
        _require(type(grant.rev) is int and grant.rev > 0, "STALE_WATERLINE")
        if grant.file_owned:
            _require(not grant.targets and not grant.retire_proofs and status.state == "exported"
                     and status.rev == grant.rev and (grant.domain is state.LOCAL_STORE_SHORT_BODY
                                                    or grant.domain.whole_file_after_export), "STALE_WATERLINE")
        else:
            active.append((grant, status))
    phase = active[0][1].state if active else "exported"
    shift = {"imported": 0, "exporting": 1, "exported": 2}.get(phase)
    _require(shift is not None and all(s.state == phase and s.rev == g.rev + shift for g, s in active),
             "STALE_WATERLINE")
    return phase


def _sources(db, grant, phase):
    retained, missing, pending = {}, set(), []
    targets = set(grant.targets)
    for name, *stamp, status in db.execute(
            "SELECT source,dev,ino,size,mtime_ns,sha256,phase FROM domain_sources WHERE domain=?",
            (grant.domain.name,)):
        _require(name in targets, "TARGET_SET")
        _require((phase == "exported") == (status == "exported"), "SOURCE_UNCERTAIN")
        if status in ("retained", "exported"):
            retained[name] = tuple(stamp)
        elif status in ("absent", "retired"):
            missing.add(name)
        elif phase == "imported" and status in ("retiring", "verified"):
            pending.append((grant, name, tuple(stamp)))
        else:
            _require(False, "SOURCE_UNCERTAIN")
    if grant.domain.name == state.LOCAL_STORE_SHORT_BODY.name:
        _require(grant.domain is state.LOCAL_STORE_SHORT_BODY and not grant.retire_proofs
                 and not (retained or missing or pending), "LOCAL_STORE_SOURCE_CONFLICT")
    else:
        _require(retained or missing or pending, "SOURCE_UNCERTAIN")
    return retained, missing, pending


def _retire_proof(db, ticket, spec, grant, name, stamp):
    from . import core_state

    proofs = [p for p in grant.retire_proofs if p.source == name]
    if len(proofs) == 1:
        return proofs[0]
    if proofs or not any(grant.domain is domain for domain in core_state.CoreStateMigration.domains):
        raise OwnerStateError("RETIRE_PROOF_MISSING")
    # 与维护方 proof_for(..., None) 的续办分支共用同一还原器；清单、水位与意图取自
    # 同一个读事务。这里不进入 retained 新签路径，也不把还原结果写回冻结授权。
    saved = db.execute("SELECT proof FROM retire_intents WHERE domain=? AND source=?",
                       (grant.domain.name, name)).fetchone()
    if not saved or ticket.epoch != spec.epoch:
        raise OwnerStateError("RETIRE_PROOF_CHANGED")
    return core_state._restore_intent(spec.root, grant.domain, ticket.epoch, name, stamp, saved[0])


class RetireBlocked(OwnerStateError):
    """只交付经核实的结构化退源事实；调用方不解析异常正文。"""

    def __init__(self, reason, name, ticket, root, domain):
        from .core_state import CoreStateMigration
        from .owner_resolver import _owner_id, owner_identity_from_owner_id

        super().__init__("OWNER_STATE_EXPORT_RETIRE_IN_PROGRESS")
        # _owner 核实过两种目录布局；仅重建规范编号，绝不回传绝对路径。
        owner = "/".join(root.parts[-2:] if root.parent.name == "local" else root.parts[-4:])
        self.owner = _owner_id(owner_identity_from_owner_id(owner))
        if self.owner != owner:
            raise OwnerStateError(self.code)
        if not isinstance(reason, str) or not re.fullmatch(
                r"(?:RETIRE|OWNER_STATE)_[A-Z0-9_]{1,64}|fenced|retiring|verified", reason):
            reason = "RETIRE_CHECK_UNVERIFIED"
        self.reason = reason
        self.kept_aside = None
        if self.reason in {"RETIRE_ASIDE_UNVERIFIED", "RETIRE_ASIDE_FOREIGN",
                           "RETIRE_ASIDE_UNVERSIONED", "RETIRE_ASIDE_INVALID"}:
            # 只允许固定核心域声明的相对名。epoch 来自已核实、绑定本户的 ticket。
            if any(domain is core and name == core.sources[0].pattern for core in CoreStateMigration.domains):
                self.kept_aside = f"{name}.retiring-{ticket.epoch}"
            kept = f" {self.kept_aside}" if self.kept_aside else ""
            advice = (f"已保留暂存文件{kept}，其中可能有尚未导入的新数据。"
                      "系统无法判断能否丢弃该文件，重跑命令也无法解决。"
                      "不要删除或移动它，否则无法在原位置核对来源。请管理员将本条消息交给维护人员。")
        # 维护任务可以重新取证，冻结批次不能。例如 RETIRE_PROOF_CHANGED 不可按维护重试码处理。
        elif self.reason in {"RETIRE_BUDGET_EXHAUSTED", "RETIRE_LOCK_BUSY", "RETIRE_RECHECK_REQUIRED",
                             "OWNER_STATE_READ_BUSY", "fenced", "retiring", "verified"}:
            advice = "旧件退源尚未完成，进度已保留。再次运行 storage export-back --all 将从这里继续。"
        else:
            advice = ("退源记录或来源状态异常，再次运行 storage export-back --all 也无法继续。"
                      "请管理员保留现状，将本条消息交给维护人员。")
        self.decision = f"用户 {self.owner}（{self.reason}）：{advice}"
        self.args = (f"{self.code}：{self.decision}",)


def _finish_retire(owner, ticket, spec, pending):
    deadline = time.monotonic() + state._OWNER_STATE_BUSY_TIMEOUT_MS / 1000
    for grant, name, proof in pending:
        result = state.retire_source(spec.root, grant.domain, proof=proof, ready=True, deadline_s=deadline)
        if result.state == "retired":
            continue
        # 旧名变化时退源机可能已撤回到 retained。其余状态仍须由 _plans 完整重核。
        with state._state(owner, ticket) as (db, _):
            _, _, remaining = _sources(db, grant, "imported")
        if any(source == name for _, source, _ in remaining):
            raise RetireBlocked(result.state, name, ticket, spec.root, grant.domain)


def _header(owner, spec, *, claim=None):
    # 写端同一次借用核定见证和代际，避免先走一次只读准入再开写连接。
    with state._runtime(owner) as db:
        ticket = storage_rebind.export_ticket(db, owner, spec)
        prior, raised = storage_headers(db)
        marker = db.execute("SELECT value FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()
        marker = tuple(marker) if marker is not None else None
        if claim is not None:
            _require(ticket.epoch == spec.epoch, "WITNESS_CHANGED")
            _require(raised and prior == claim[0] and marker in (None, (claim[1],)), "HEADER_CHANGED")
            if marker is None:
                db.execute("INSERT INTO metadata VALUES (?,?)", (EXPORT_TOKEN_KEY, claim[1]))
        return ticket, prior, raised, marker


def _rows(db, domain):
    return state._checked_rows(Row(*r) for r in db.execute(
        f"SELECT key,revision,value FROM {domain.name}_rows ORDER BY key"))


def _preview(root, domain, rows, retained, missing):
    current = state._snapshots(root, domain, check_only=True)
    _require({n: stamp for n, stamp in current.items() if n not in missing} == retained, "SOURCE_CHANGED")
    found = missing & current.keys()
    if not found:
        return rows, {}
    sources = tuple(s for s in domain.sources if s.pattern in found and not s.sqlite and s.writer_lock == "json_io")
    _require(len(sources) == len(found), "TARGET_REAPPEARED")
    delta = state._snapshots(root, replace(domain, sources=sources))
    _require({n: snap.stamp for n, snap in delta.items()} == {n: current[n] for n in found}, "TARGET_REAPPEARED")
    planned = {r.key: r for r in rows}
    for row in state._checked_rows(r for snap in delta.values() for r in snap.rows):
        old = planned.get(row.key)
        if not old or row.revision > old.revision:
            planned[row.key] = row
        elif old.revision == row.revision and old != row:
            raise OwnerStateError("OWNER_STATE_ROW_CONFLICT")
    return state._checked_rows(planned.values()), delta


def _plans(owner, ticket, spec, prior, raised, marker, *, resume=True):
    inputs, pending = [], []
    with state._state(owner, ticket) as (db, _):
        phase = _waterline(db, ticket, spec.grants)
        receipt = storage_rebind.check_receipt(db, ticket, spec, phase)
        _require(raised or phase == "exported", "PHASE")
        _require(phase != "imported" or marker is None, "HEADER_CHANGED")
        for grant in spec.grants:
            if grant.file_owned:
                continue
            retained, missing, unfinished = _sources(db, grant, phase)
            for _, name, stamp in unfinished:
                if not resume:
                    raise RetireBlocked("RETIRE_RECHECK_REQUIRED", name, ticket, spec.root, grant.domain)
                try:
                    proof = _retire_proof(db, ticket, spec, grant, name, stamp)
                except OwnerStateError as exc:
                    raise RetireBlocked(exc.code, name, ticket, spec.root, grant.domain) from exc
                pending.append((grant, name, proof))
            inputs.append((grant, _rows(db, grant.domain), retained, missing))
    if pending:
        _finish_retire(owner, ticket, spec, pending)
        return _plans(owner, ticket, spec, prior, raised, marker, resume=False)
    plans, used, paths = [], set(), set()
    for grant, rows, retained, missing in inputs:
        if grant.domain is state.LOCAL_STORE_SHORT_BODY:
            # 授权是完整、精确且有序的工作区清单。令牌下的行摘要绑定每个工作区身份。
            _require(rows and grant.targets == tuple(r.key for r in rows), "LOCAL_STORE_WORKSPACES")
            plans.append(_Plan(grant, canonical_digest(rows), (), {}, {}, rows))
            continue
        delta = {}
        if phase == "imported":
            rows, delta = _preview(spec.root, grant.domain, rows, retained, missing)
        plan = _encode(spec.root, grant, rows, retained, missing, delta, phase)
        for item in plan.files:
            key = item.parent, Path(item.name).name.casefold()
            _require(key not in paths and item.lock_id not in used, "OVERLAPPING_TARGETS")
            paths.add(key)
            if item.lock_id:
                used.add(item.lock_id)
        plans.append(plan)
    vector = [(p.grant.domain.name, p.grant.domain.layout_version, p.grant.rev, p.digest,
               [(f.name, f.sqlite, f.lock_id, f.sha) for f in p.files]) for p in plans]
    vector.extend((g.domain.name, g.domain.layout_version, g.rev, "file_owned", [])
                  for g in spec.grants if g.file_owned)
    if spec.file_domains:
        vector.append(("fr_export_all.v1", spec.file_domains))
    token = hashlib.sha256(json.dumps((spec.epoch, prior, vector), sort_keys=True).encode()).hexdigest()
    _require(ticket.epoch == spec.epoch or receipt == token, "BINDING_CHANGED")
    return phase, plans, token


def _temp_name(token, domain, item):
    # 重入时须独立复算单叶及其物理父目录，数据库中的任意字符串都不是路径授权。
    identity = json.dumps((token, domain, item.name, item.parent)).encode()
    return ".export-" + hashlib.sha256(identity).hexdigest()


def _attempt_name(base, attempt):
    return f"{base}-{attempt}" if attempt else base


def _attempt(temp, base):
    return next((n for n in range(_EXPORT_TEMP_RETRY_COUNT + 1) if temp == _attempt_name(base, n)), None)


def _intent(owner, ticket, spec, plans, token, phase):
    targets = {(p.grant.domain.name, f.name): f for p in plans for f in p.files}
    with state._state(owner, ticket, write=phase != "exported") as (db, _):
        _require(_waterline(db, ticket, spec.grants) == phase, "STALE_WATERLINE")
        if phase == "imported":
            db.execute("""CREATE TABLE IF NOT EXISTS export_targets(
                domain TEXT REFERENCES meta(domain),source TEXT,token TEXT NOT NULL,sha256 TEXT NOT NULL,
                candidate TEXT,temp_name TEXT,reappeared INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(domain,source)) WITHOUT ROWID""")
        legacy = "temp_name" not in {r[1] for r in db.execute("PRAGMA table_info(export_targets)")}
        if legacy and phase != "exported":
            db.execute("ALTER TABLE export_targets ADD COLUMN temp_name TEXT")
            db.execute("ALTER TABLE export_targets ADD COLUMN reappeared INTEGER NOT NULL DEFAULT 0")
            # 旧批次没有记录过临时名，绝不猜旧暂存归属。续做时只认新登记的名字。
            for (domain, name), item in targets.items():
                db.execute("UPDATE export_targets SET temp_name=? WHERE domain=? AND source=? AND token=?",
                           (_temp_name(token, domain, item), domain, name, token))
            legacy = False
        if phase == "imported":
            for plan in plans:
                grant = plan.grant
                domain = grant.domain
                for snap in plan.delta.values():
                    state._verify_and_merge(db, domain, snap)
                _require(canonical_digest(_rows(db, domain)) == plan.digest, "STALE_WATERLINE")
                for f in plan.files:
                    delta = plan.delta.get(f.name)
                    db.execute("INSERT INTO export_targets VALUES(?,?,?,?,?,?,?)",
                               (domain.name, f.name, token, f.sha, json.dumps(delta.stamp) if delta else None,
                                _temp_name(token, domain.name, f), int(delta is not None)))
                state._bump(db, domain, grant.rev, "exporting")
        columns = "NULL,0" if legacy else "temp_name,reappeared"
        actual = {}
        file_owned = {g.domain.name for g in spec.grants if g.file_owned}
        for domain, name, batch, sha, raw, temp, appeared in db.execute(
                f"SELECT domain,source,token,sha256,candidate,{columns} FROM export_targets"):
            if domain in file_owned:
                continue  # 上一批的目标不参与本次发布，留给该域重导时一并撤销。
            item = targets.get((domain, name))
            _require(item and batch == token and sha == item.sha, "MANIFEST_CHANGED")
            attempt = 0 if legacy else _attempt(temp, _temp_name(token, domain, item))
            _require(attempt is not None, "TEMP_UNVERIFIED")
            stamp = tuple(json.loads(raw)) if raw is not None else None
            _require(appeared in (0, 1) and (stamp is not None or not appeared), "MANIFEST_CHANGED")
            _require(stamp is None or (len(stamp) == 5 and all(type(x) is int for x in stamp[:4])
                                      and stamp[2] == len(item.payload) and stamp[-1] == sha), "CANDIDATE_CHANGED")
            actual[domain, name] = _Candidate(temp, stamp, bool(appeared), attempt)
        _require(actual.keys() == targets.keys(), "MANIFEST_CHANGED")
        return actual


def _observe(root, item):
    if item.sqlite:
        _check_db(root / item.name)
    with state._read_source(root, item.name, item.sqlite, state._OWNER_STATE_MAX_BYTES) as current:
        return current[0] if current else None


@contextmanager
def _existing_sidecar(path, item):
    # 沿用 json_io 的线程锁与文件锁及身份重试；开叶时不允许临时新建旁锁。
    with _projection_directory(path, read_only=True, require_private_directory=False) as (fd, verify):
        _require(state._identity(os.fstat(fd)) == item.parent, "PARENT_CHANGED")
        if item.lock_id is None:
            _require(_lock_id(path, optional=True) is None, "TARGET_REAPPEARED")
            yield fd, verify
            return

        def existing(_create):
            verify()
            _require(_lock_id(path) == item.lock_id, "SIDECAR_CHANGED")
            return os.open(path.name + ".lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)

        with locked_json_path(path, blocking=False, birth_commit=existing):
            verify()
            _require(_lock_id(path) == item.lock_id, "SIDECAR_CHANGED")
            yield fd, verify


def _stat(fd, leaf):
    try:
        return os.stat(leaf, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _private(info, links):
    _require(info and stat.S_ISREG(info.st_mode) and info.st_nlink == links
             and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600, "TEMP_UNVERIFIED")


def _check_temp(fd, item, candidate, *, links):
    # 只有已登记的 inode、长度、时间、内容、链接数都吻合才可续做或去掉暂名。
    temp = candidate.temp
    _require(candidate.stamp and not candidate.reappeared, "TEMP_UNVERIFIED")
    info = _stat(fd, temp)
    _private(info, links)
    _require(state._stamp(info, item.payload) == candidate.stamp, "TEMP_UNVERIFIED")
    with os.fdopen(os.open(temp, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
        opened = os.fstat(stream.fileno())
        _private(opened, links)
        _require(state._identity(opened) == state._identity(info)
                 and stream.read(len(item.payload) + 1) == item.payload, "TEMP_UNVERIFIED")
    now = _stat(fd, temp)
    _private(now, links)
    _require(state._stamp(now, item.payload) == candidate.stamp, "TEMP_UNVERIFIED")


class TempAttemptsExhausted(OwnerStateError):
    def __init__(self, paths):
        super().__init__("OWNER_STATE_EXPORT_TEMP_ATTEMPTS_EXHAUSTED")
        self.decision = (f"本项暂存名已用尽，当前留下 {len(paths)} 个未登记的暂存件（用户目录内：{'、'.join(paths)}）。"
                         "这些文件已保留，未删除；仅释放磁盘空间也不能让同一批次取得新名字，"
                         "管理员可暂缓回退，将这条状态输出交给维护人员核查。")
        self.args = (f"{self.code}：{self.decision}",)


def _next_candidate(owner, ticket, fd, plan, item, token, candidate):
    # 旧件没有可验身份，绝不以该名字打开、改动或清理它。新名先登记再独占创建。
    base = _temp_name(token, plan.grant.domain.name, item)
    where = (" WHERE domain=? AND source=? AND token=? AND temp_name=? AND candidate IS NULL AND reappeared=0")
    expected = (plan.grant.domain.name, item.name, token, candidate.temp)
    if candidate.attempt == _EXPORT_TEMP_RETRY_COUNT:
        with state._state(owner, ticket) as (db, _):
            _require(db.execute("SELECT 1 FROM export_targets" + where, expected).fetchone(), "MANIFEST_CHANGED")
        leaves = (_attempt_name(base, n) for n in range(candidate.attempt + 1))
        paths = [str(Path(item.name).with_name(leaf)) for leaf in leaves if _stat(fd, leaf) is not None]
        raise TempAttemptsExhausted(paths)
    attempt = candidate.attempt + 1
    new = _attempt_name(base, attempt)
    with state._state(owner, ticket, write=True) as (db, _):
        _require(db.execute("UPDATE export_targets SET temp_name=?" + where, (new, *expected)).rowcount == 1,
                 "MANIFEST_CHANGED")
    return replace(candidate, temp=new, attempt=attempt)


def _stage(owner, ticket, fd, plan, item, token, candidate):
    # 出生前已经登记此名；只有指纹也已提交，才允许用本件发布。
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(candidate.temp, flags, 0o600, dir_fd=fd), "wb") as writer:
        os.fchmod(writer.fileno(), 0o600)
        writer.write(item.payload)
        writer.flush()
        os.fsync(writer.fileno())
        info = os.fstat(writer.fileno())
        _private(info, 1)
        stamp = state._stamp(info, item.payload)
        _require(stamp[2] == len(item.payload), "CANDIDATE_CHANGED")
    with state._state(owner, ticket, write=True) as (db, _):
        _require(db.execute("""UPDATE export_targets SET candidate=? WHERE domain=? AND source=?
                          AND token=? AND temp_name=? AND candidate IS ? AND reappeared=0""",
                            (json.dumps(stamp), plan.grant.domain.name, item.name, token, candidate.temp,
                             json.dumps(candidate.stamp) if candidate.stamp else None)).rowcount == 1,
                 "MANIFEST_CHANGED")
    return replace(candidate, stamp=stamp)


def _verify_link(fd, item, candidate):
    # 两个名字指向同一已验候选，是唯一许可的双链接中间态。
    _check_temp(fd, item, candidate, links=2)
    final = _stat(fd, Path(item.name).name)
    _private(final, 2)
    _require(state._stamp(final, item.payload) == candidate.stamp, "TEMP_UNVERIFIED")


def _finish_link(fd, item, candidate):
    _verify_link(fd, item, candidate)
    os.unlink(candidate.temp, dir_fd=fd)


def _publish_new(fd, item, candidate):
    try:
        os.link(candidate.temp, Path(item.name).name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    except FileExistsError as exc:
        raise OwnerStateError("OWNER_STATE_EXPORT_TARGET_REAPPEARED") from exc
    _finish_link(fd, item, candidate)


def _sync_directory(fd, verify):
    os.fsync(fd)
    verify()


def _install(owner, ticket, plan, item, token, candidate):
    root = owner.path.parent
    path = root / item.name
    create = item.name not in plan.retained
    with _existing_sidecar(path, item) as (fd, verify):
        def recheck():
            owner.check()
            owner.state_file(ticket)
            verify()
            state._legacy_source(root, item.name, parents_only=True)
            _require(_lock_id(path, optional=True) == item.lock_id, "SIDECAR_CHANGED")

        temp = _stat(fd, candidate.temp)
        if temp and temp.st_nlink == 2:
            _require(create, "TEMP_UNVERIFIED")
            recheck()
            _finish_link(fd, item, candidate)
        else:
            before = _observe(root, item)
            if candidate.stamp and before == candidate.stamp:
                _require(not temp, "TEMP_UNVERIFIED")
            else:
                _require(not candidate.reappeared, "TARGET_REAPPEARED")
                _require(before == plan.retained.get(item.name), "TARGET_REAPPEARED" if create else "SOURCE_CHANGED")
                if temp and candidate.stamp is None:
                    recheck()
                    _private(_stat(fd, candidate.temp), 1)
                    candidate = _next_candidate(owner, ticket, fd, plan, item, token, candidate)
                    temp = None
                if not temp:
                    try:
                        candidate = _stage(owner, ticket, fd, plan, item, token, candidate)
                    except (OSError, sqlite3.Error, OwnerStateError) as exc:
                        # 最后一个名字出生后写满，当次就说明上限。建件前失败、已登记件或身份拒绝仍报原错。
                        if (candidate.attempt != _EXPORT_TEMP_RETRY_COUNT or candidate.stamp is not None
                                or (isinstance(exc, OwnerStateError) and not isinstance(exc.__cause__, sqlite3.Error))):
                            raise
                        remaining = _stat(fd, candidate.temp)
                        if remaining is None:
                            raise
                        _private(remaining, 1)
                        _require(_observe(root, item) == before, "TARGET_REAPPEARED" if create else "SOURCE_CHANGED")
                        recheck()
                        _next_candidate(owner, ticket, fd, plan, item, token, candidate)
                        raise
                recheck()
                _check_temp(fd, item, candidate, links=1)
                if create:
                    _publish_new(fd, item, candidate)
                else:
                    _require(_observe(root, item) == before, "SOURCE_CHANGED")
                    os.replace(candidate.temp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
        _sync_directory(fd, verify)
        return candidate


def _verify(root, plan, candidates, *, token, published, epoch, lowered, results):
    if plan.grant.domain is state.LOCAL_STORE_SHORT_BODY:
        from ..local_storage.short_body_export import export_workspace
        from ..local_storage.short_body_inventory import merge

        for workspace in plan.workspaces:
            summary = export_workspace(root, workspace, token, epoch=epoch, verify_only=published, lowered=lowered)
            if results is not None:
                merge(results, summary)
        return {}
    snaps = state._snapshots(root, plan.grant.domain)
    _require(set(snaps) == set(plan.grant.targets), "OUTPUT_SET")
    for f in plan.files:
        stamp = snaps[f.name].stamp
        candidate = candidates[plan.grant.domain.name, f.name]
        _require(stamp == candidate.stamp and stamp[-1] == f.sha, "OUTPUT_CHANGED")
        _require(_lock_id(root / f.name, optional=True) == f.lock_id, "SIDECAR_CHANGED")
        info = _regular_file_stat(root / f.name, require_owner=True)
        _require(info and (not info.st_mode & 0o022 if candidate.reappeared
                           else stat.S_IMODE(info.st_mode) == 0o600), "OUTPUT_MODE")
    rows = state._checked_rows(row for snap in snaps.values() for row in snap.rows)
    _require(canonical_digest(rows) == plan.digest, "DIGEST_MISMATCH")
    return snaps


def _publish(owner, ticket, spec, plans, snapshots):
    with state._state(owner, ticket, write=True) as (db, _):
        _require(_waterline(db, ticket, spec.grants) == "exporting", "STALE_WATERLINE")
        for plan, snaps in zip(plans, snapshots):
            grant = plan.grant
            for name, snap in snaps.items():
                db.execute("""INSERT INTO domain_sources VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(domain,source)
                           DO UPDATE SET dev=excluded.dev,ino=excluded.ino,size=excluded.size,
                           mtime_ns=excluded.mtime_ns,sha256=excluded.sha256,row_count=excluded.row_count,
                           digest=excluded.digest,phase=excluded.phase""",
                           (grant.domain.name, name, *snap.stamp, len(snap.rows), snap.digest, "exported"))
            state._bump(db, grant.domain, grant.rev + 1, "exported")


def _matches_prior(current, frozen, *, raised):
    """只在已降代后接纳严格等于旧版首笔外置的后像（含导出中补记的历史首笔）。"""
    if current == frozen:
        return True
    if raised or not isinstance(frozen, dict) or not isinstance(current, dict) or current.keys() != frozen.keys():
        return False
    try:
        return current == published_blob_headers(frozen)
    except ValueError:
        return False


def _lowered(owner, ticket, spec, prior, marker, *, summary):
    # 原头复原与消费令牌同一事务。此后旧件可被两版合法改写，旧旁锁也可重建；
    # 从换件回执取本批令牌，不再从已经归还的文件或正文反推。
    _require(marker is None and _matches_prior(prior, spec.prior, raised=False)
             and ticket.epoch != spec.epoch, "HEADER_CHANGED")
    workspaces = ()
    with state._state(owner, ticket) as (db, _):
        phase = _waterline(db, ticket, spec.grants)
        _require(phase == "exported", "PHASE")
        token = storage_rebind.check_receipt(db, ticket, spec, phase)
        _require(type(token) is str and re.fullmatch("[0-9a-f]{64}", token), "BINDING_CHANGED")
        # 只读本批数据库回执。不读取已交出的文件、旧候选 stamp 或保留清单。
        expected = {(g.domain.name, name) for g in spec.grants
                    if not g.file_owned and g.domain is not state.LOCAL_STORE_SHORT_BODY for name in g.targets}
        # 旧票可没有 temp_name。已交还的文件允许继续变化，统计仅使用本批回执，不据旧暂名操作文件。
        column = "temp_name" if summary is not None and any(
            r[1] == "temp_name" for r in db.execute("PRAGMA table_info(export_targets)")
        ) else "NULL"
        rows = db.execute(f"SELECT domain,source,{column} FROM export_targets WHERE token=?", (token,)).fetchall()
        _require({(domain, name) for domain, name, _ in rows} == expected, "BINDING_CHANGED")
        if summary is not None:
            for _, _, temp in rows:
                if isinstance(temp, str) and re.fullmatch(r"\.export-[0-9a-f]{64}", base := temp.rpartition("-")[0]):
                    summary.kept_temps += _attempt(temp, base) or 0
        for grant in spec.grants:
            if grant.domain is state.LOCAL_STORE_SHORT_BODY and not grant.file_owned:
                workspaces = _rows(db, grant.domain)
                _require(workspaces and grant.targets == tuple(r.key for r in workspaces), "LOCAL_STORE_WORKSPACES")
    return ticket, prior, False, token, workspaces


def _prepare(owner, spec, *, restore, results, summary=None):
    with sqlite_owner_lane(spec.root):
        ticket, prior, raised, marker = _header(owner, spec)
        _require(spec.prior is not None or not any(g.file_owned for g in spec.grants), "HEADER_CHANGED")
        if spec.prior is not None:
            if not raised:
                return _lowered(owner, ticket, spec, prior, marker, summary=summary)
            _require(_matches_prior(prior, spec.prior, raised=raised), "HEADER_CHANGED")
        phase, plans, token = _plans(owner, ticket, spec, prior, raised, marker)
        _require((raised or phase == "exported") and (not restore or phase == "exported"), "PHASE")
        if not plans:
            # 全部域尚未重导也要换件、持票并进入全户恢复屏障，不制造空目标或假水位。
            _require(raised and spec.prior == prior and phase == "exported", "PHASE")
            if marker is None and not restore:
                _header(owner, spec, claim=(prior, token))
            else:
                _require(marker == (token,), "HEADER_CHANGED")
            return ticket, prior, raised, token, ()
        if phase == "exported":
            _require(marker == ((token,) if raised else None), "HEADER_CHANGED")
        else:
            _require(marker in (None, (token,)), "HEADER_CHANGED")
        candidates = _intent(owner, ticket, spec, plans, token, phase)
        if phase != "exported":
            _header(owner, spec, claim=(prior, token))
            for plan in plans:
                for item in plan.files:
                    key = (plan.grant.domain.name, item.name)
                    candidates[key] = _install(owner, ticket, plan, item, token, candidates[key])
        snapshots = [_verify(spec.root, plan, candidates, token=token, published=phase == "exported",
                             epoch=spec.epoch, lowered=not raised, results=results)
                     for plan in plans]
        if phase == "exported":
            _require(all({name: snap.stamp for name, snap in snaps.items()} == plan.retained
                         for plan, snaps in zip(plans, snapshots)), "MANIFEST_CHANGED")
        else:
            _publish(owner, ticket, spec, plans, snapshots)
        if summary is not None:
            summary.kept_temps += sum(c.attempt for c in candidates.values())
        return ticket, prior, raised, token, tuple(w for plan in plans for w in plan.workspaces)


def _process(spec, fence, *, restore, results, summary):
    with state._owner(spec.root) as owner:
        ticket, prior, raised, token, workspaces = _prepare(owner, spec, restore=restore, results=results, summary=summary)
        if not restore and raised:
            storage_rebind.rotate(owner, ticket, spec, prior, token, fence)
        if restore and raised:
            _require(ticket.epoch != spec.epoch, "BINDING_REQUIRED")
            fence.check()
            owner.check()
            _require(restore_storage_generation(runtime_db_path(spec.root), export_token=token,
                                                expected_prior=prior), "RESTORE_FAILED")
            owner.check()
        if restore and workspaces:
            from ..local_storage.short_body_export import export_workspace

            with sqlite_owner_lane(spec.root):
                for workspace in workspaces:
                    owner.check()
                    export_workspace(spec.root, workspace, token, epoch=spec.epoch, verify_only=True,
                                     lowered=True, cleanup=True)


def prepare_legacy_before_fr_readback(owners, fence):
    """Finish legacy leaves in their original lanes without rotating a DB or lowering any generation."""
    _require(type(fence) is ExportFence and current_connection_scope() is None, "FENCE_REQUIRED")
    for spec in owners:
        fence.check()
        with state._owner(spec.root) as owner:
            try:
                _prepare(owner, spec, restore=False, results=None)
            finally:
                state._ROUTE_SLOTS.pop(spec.root, None)


def export_back(owners: tuple[OwnerExport, ...], *, sealed: bool = False, fence: ExportFence | None = None,
                before_restore: Callable[[], None] | None = None, short_bodies: dict | None = None,
                summary: ExportSummary | None = None) -> int:
    """仅适用已封口的小域；旧件须持原锁，已退 JSON 只在缺席时重建；分两遍串行，重试须使用同一冻结清单。"""
    _require(sealed is True and isinstance(owners, tuple) and owners, "NOT_SEALED")
    _require(len({spec.epoch for spec in owners}) == len(owners), "DUPLICATE_OWNER")
    _require(type(fence) is ExportFence and callable(fence.publish), "FENCE_REQUIRED")
    _require(current_connection_scope() is None, "ACTIVE_LEASE")
    fence.check()
    # 导出器本身也可能预读过，不能在失败重入时命中尚未换件的旧正例。
    state._MOVED.clear()
    try:
        from .fr_export_state import require_exported

        # A direct lowering caller needs the frozen FR grant as well.
        require_exported(owners, _header)
        for restore in (False, True):
            if restore and before_restore is not None:
                before_restore()
            for spec in owners:
                fence.check()
                try:
                    _process(spec, fence, restore=restore, results=None if restore else short_bodies,
                             summary=None if restore else summary)
                finally:
                    from ..memory_store.retention_scan import release_owner_pin_builds

                    release_owner_pin_builds(spec.root)
                    state._ROUTE_SLOTS.pop(spec.root, None)
    finally:
        state._MOVED.clear()
    return len(owners)
