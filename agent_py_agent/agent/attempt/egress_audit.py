"""按宿主数据根保存出站审计，读取只返回结构化事实的有界页。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..gateway_parts.recovery_pending_index import (
    _has_projection_wal,
    _open_projection_writer,
    _prepare_projection_writer_close,
    _projection_sidecar_identities,
    _remember_projection_wal_binding,
    maintain_private_projection,
)
from ..io.readonly_sqlite import (
    _projection_directory,
    _regular_file_stat,
    _regular_identity,
    _verify_sidefiles,
    readonly_sqlite_connection,
)
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import SQLITE_POOLED_CAPACITY_WAIT_SECONDS, checkout_budgeted_writer
from ..io.sqlite_scope import ensure_private_sqlite_birth
from ..user_space.owner_resolver import _owner_id, owner_identity_from_owner_id

# 管理审计接口单页最多返回的行数。
EGRESS_AUDIT_PAGE_MAX = 100
# 游标包含两个摘要和一个 SQL 行位置，严格限制解码输入大小。
_EGRESS_AUDIT_CURSOR_MAX_CHARS = 256
# SQL 正整数行号上限。
_SQLITE_ROW_ID_MAX = 2**63 - 1

_DECISIONS = frozenset({"allow", "deny", "error"})
_MODES = frozenset({"open", "public_only", "allowlist"})
_PROTOCOLS = frozenset({"http", "socks5", "netns"})
_DIRECTIONS = frozenset({"inbound", "outbound", "forward"})


class EgressAuditCursorError(ValueError):
    error_code = "INVALID_CURSOR"


class EgressAuditUnavailable(RuntimeError):
    error_code = "EGRESS_AUDIT_UNAVAILABLE"


def _unavailable(operation: str, exc: BaseException) -> EgressAuditUnavailable:
    error_type = type(exc).__name__
    if operation == "append":
        guidance = "写入未确认。检查宿主审计目录权限、磁盘空间和 SQLite 锁，再用原操作编号补记"
    elif operation == "maintain":
        guidance = "维护未完成。保留原事件并检查宿主审计目录权限和 SQLite 锁"
    else:
        guidance = "读取未完成。检查宿主审计目录权限和 SQLite 锁，再按原筛选重新获取"
    return EgressAuditUnavailable(f"EGRESS_AUDIT_UNAVAILABLE ({operation}/{error_type}) {guidance}。")


def _safe_owner_id(owner_id: str) -> str:
    identity = owner_identity_from_owner_id(owner_id)
    if _owner_id(identity) != owner_id:
        raise ValueError("owner_id 不规范")
    return owner_id


def _audit_host(host: str) -> str:
    # 只接受 IP 或规范主机名，拒绝完整 URL、用户信息、路径及接口 zone。
    if not isinstance(host, str) or "%" in host:
        return ""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        candidate = host.lower().removesuffix(".")
        labels = candidate.split(".")
        if len(candidate) <= 253 and all(
            label and len(label) <= 63 and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
            for label in labels
        ):
            return candidate
        return ""


@contextmanager
def _writer(path: Path):
    """复用宿主 SQLite 私有目录、代次核验和预算写租，不把权威事件账当可重建投影。"""
    ensure_private_dir(path.parent, canonical_root=path.parents[2])
    deadline = time.monotonic() + SQLITE_POOLED_CAPACITY_WAIT_SECONDS
    with _projection_directory(path) as (parent_fd, verify_parent), locked_json_path(path, deadline_s=deadline):
        verify_parent()
        _verify_sidefiles(path)
        ensure_private_sqlite_birth(path, parent_fd=parent_fd)
        info = _regular_file_stat(path, require_owner=True)
        if info is None:
            raise OSError("egress audit database identity missing")
        identity = info.st_dev, info.st_ino

        def verify():
            verify_parent()
            _verify_sidefiles(path)
            if _regular_identity(path, require_owner=True) != identity:
                raise OSError("egress audit database identity changed")

        sidecars = _projection_sidecar_identities(path)

        def open_connection():
            timeout = max(0.0, deadline - time.monotonic())
            db = _open_projection_writer(
                path, identity, verify, info.st_size, timeout,
                active_wal=_has_projection_wal(sidecars), is_wal_projection=False,
            )
            try:
                db.execute("PRAGMA journal_mode=WAL").close()
                db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}").close()
                with db:
                    _ensure_schema(db)
                return db
            except BaseException:
                db.close()
                raise

        with checkout_budgeted_writer(
            path, identity, open_connection=open_connection,
            prepare_close=lambda db: _prepare_projection_writer_close(db, path, identity),
            retain_connection=lambda db: db._projection_checkpoint_disabled,
        ) as db:
            verify()
            remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
            db.execute(f"PRAGMA busy_timeout={remaining_ms}").close()
            old_sidecars = getattr(db, "_projection_sidecar_binding", None)
            if _has_projection_wal(old_sidecars) and old_sidecars[1:] != sidecars[1:]:
                raise OSError("egress audit WAL identity changed")
            with db:
                yield db
                verify()
            _remember_projection_wal_binding(db, path, identity, old_sidecars, sidecars)


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS egress_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            decision TEXT,
            recorded_at REAL NOT NULL,
            payload TEXT NOT NULL,
            operation_id TEXT UNIQUE
        );
        CREATE INDEX IF NOT EXISTS egress_by_owner ON egress_events(owner_id, id);
        CREATE INDEX IF NOT EXISTS egress_by_decision ON egress_events(decision, id);
        CREATE INDEX IF NOT EXISTS egress_by_owner_decision ON egress_events(owner_id, decision, id);
        CREATE TABLE IF NOT EXISTS egress_cursor_key (id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS egress_netns_counters (
            generation TEXT NOT NULL,
            rule_id TEXT NOT NULL,
            packets INTEGER NOT NULL,
            PRIMARY KEY (generation, rule_id)
        ) WITHOUT ROWID;
    """).close()
    db.execute("INSERT OR IGNORE INTO egress_cursor_key VALUES (1, ?)", (secrets.token_bytes(32),)).close()


def _scope(owner_id: str | None, decision: str | None) -> str:
    raw = json.dumps([owner_id, decision], ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _signed_cursor(secret: bytes, scope: str, row_id: int) -> str:
    raw = f"{scope}.{row_id}".encode("ascii")
    return base64.urlsafe_b64encode(raw + hmac.digest(secret, raw, "sha256")).decode("ascii")


def _cursor_position(cursor: str, secret: bytes, scope: str) -> int:
    try:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= _EGRESS_AUDIT_CURSOR_MAX_CHARS:
            raise ValueError
        blob = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True)
        raw, signature = blob[:-32], blob[-32:]
        previous_scope, value = raw.decode("ascii").split(".")
        position = int(value)
        if (not hmac.compare_digest(signature, hmac.digest(secret, raw, "sha256"))
                or previous_scope != scope or not 1 <= position <= _SQLITE_ROW_ID_MAX
                or cursor != _signed_cursor(secret, scope, position)):
            raise ValueError
        return position
    except (UnicodeError, ValueError):
        raise EgressAuditCursorError("审计游标无效；请按原筛选条件从第一页重新获取。") from None


def _broker_decision_payload(
    *, decision: str, code: str, policy_mode: str, host: str = "", port: int = 0,
    protocol: str = "", attempt_id: str = "", policy_sha256: str = "",
    packets: int | None = None, direction: str = "", operation_id: str | None = None,
    rule_id: str = "", transport_protocol: str = "",
) -> tuple[dict[str, object], str | None]:
    # C/W 宿主 broker 只从自己的真实监听及裁决点追加，不能经此入口更新策略或执行维护。
    if decision not in _DECISIONS or policy_mode not in _MODES:
        raise ValueError("不合法的出站判定")
    if protocol and (not isinstance(protocol, str) or protocol not in _PROTOCOLS):
        raise ValueError("不合法的出站协议")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", code):
        raise ValueError("不合法的出站判定原因码")
    if attempt_id and (not isinstance(attempt_id, str) or len(attempt_id) > 128 or not attempt_id.isascii()):
        raise ValueError("不合法的 attempt_id")
    if policy_sha256 and (not isinstance(policy_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", policy_sha256)):
        raise ValueError("不合法的策略摘要")
    if packets is not None and (type(packets) is not int or packets < 0):
        raise ValueError("不合法的数据包计数")
    if direction and (not isinstance(direction, str) or direction not in _DIRECTIONS):
        raise ValueError("不合法的流量方向")
    if operation_id is not None:
        if not isinstance(operation_id, str) or len(operation_id) not in (32, 36):
            raise ValueError("操作编号必须为 UUID")
        operation_id = uuid.UUID(operation_id).hex
    payload: dict[str, object] = {"code": code, "policy_mode": policy_mode}
    if protocol:
        payload["protocol"] = protocol
    if attempt_id:
        payload["attempt_id"] = attempt_id
    if policy_sha256:
        payload["policy_sha256"] = policy_sha256
    if packets is not None:
        payload["packets"] = packets
    if direction:
        payload["direction"] = direction
    safe_host = _audit_host(host)
    if safe_host and type(port) is int and 1 <= port <= 65535:
        payload.update(host=safe_host, port=port)
    if rule_id:
        if not re.fullmatch(r"[0-9a-f]{64}", rule_id):
            raise ValueError("不合法的规则摘要")
        payload["rule_id"] = rule_id
    if transport_protocol:
        if transport_protocol not in ("tcp", "udp"):
            raise ValueError("不合法的传输协议")
        payload["transport_protocol"] = transport_protocol
    return payload, operation_id


def _insert_event(db, kind, owner_id, decision, payload, operation_id) -> None:
    packed = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    with closing(db.execute(
        "INSERT INTO egress_events(kind, owner_id, decision, recorded_at, payload, operation_id) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(operation_id) DO NOTHING",
        (kind, owner_id, decision, time.time(), packed, operation_id),
    )) as write:
        inserted = write.rowcount == 1
    if not inserted:
        with closing(db.execute(
            "SELECT kind, owner_id, decision, payload FROM egress_events WHERE operation_id=?",
            (operation_id,),
        )) as prior:
            if prior.fetchone() != (kind, owner_id, decision, packed):
                raise ValueError("审计操作编号已绑定其他事件")


class EgressAuditStore:
    def __init__(self, home_root: Path):
        # 调用者传入规范宿主根，存储不从当前目录、owner_id 或进程环境寻找其他根。
        root = Path(home_root)
        if not root.is_absolute():
            raise ValueError("需要规范宿主数据根")
        self.path = root / "data" / "egress-audit" / "events.sqlite3"

    def append_policy_update(self, *, owner_id: str, actor_owner_id: str, old_sha256: str, new_sha256: str,
                             network_enabled: bool, policy_mode: str, operation_id: str | None = None) -> None:
        _safe_owner_id(actor_owner_id)
        digests = (new_sha256,) if old_sha256 == "absent" else (old_sha256, new_sha256)
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in digests):
            raise ValueError("策略摘要必须为 SHA-256，只有旧版本允许 absent")
        if operation_id is not None:
            if not isinstance(operation_id, str) or len(operation_id) not in (32, 36):
                raise ValueError("操作编号必须为 UUID")
            operation_id = uuid.UUID(operation_id).hex
        if type(network_enabled) is not bool or policy_mode not in _MODES:
            raise ValueError("不合法的出站策略审计值")
        self._append(
            "policy_update", owner_id, None,
            {"actor_owner_id": actor_owner_id, "old_sha256": old_sha256, "new_sha256": new_sha256,
             "network_enabled": network_enabled, "policy_mode": policy_mode},
            operation_id=operation_id,
        )

    # LLM: 新 owner 网络默认模板修改与逐 owner 修改同一账本；owner_id 记宿主管理员（模板属宿主级配置），operation_id 取模板
    #   文档 last_change 的同一编号，重复补记按原编号幂等、内容不同即拒绝。只存修订号、变化来源与前后模式摘要，不存 allow 原文。
    #   主文档条目仍只收 external/local 两个来源；群组文档条目 changed 恰为 ["external_group"]，前后摘要覆盖三个来源。
    # 函数用途: 追加一条新 owner 网络默认模板修改审计。
    def append_defaults_update(self, *, owner_id: str, actor_owner_id: str, operation_id: str, previous_revision: int,
                               revision: int, changed: list, before: dict, after: dict) -> None:
        _safe_owner_id(actor_owner_id)
        if not isinstance(operation_id, str) or len(operation_id) not in (32, 36):
            raise ValueError("操作编号必须为 UUID")
        sources = {"external", "external_group", "local"} if changed == ["external_group"] else {"external", "local"}
        if (type(previous_revision) is not int or type(revision) is not int or not 0 <= previous_revision < revision
                or type(changed) is not list or not changed or not set(changed) <= sources
                or not all(_defaults_summary_valid(side, sources) for side in (before, after))):
            raise ValueError("不合法的默认模板审计值")
        self._append(
            "defaults_update", owner_id, None,
            {"actor_owner_id": actor_owner_id, "previous_revision": previous_revision, "revision": revision,
             "changed": changed, "before": before, "after": after},
            operation_id=uuid.UUID(operation_id).hex,
        )

    def append_broker_decision(self, *, owner_id: str, decision: str, code: str, policy_mode: str,
                               host: str = "", port: int = 0, protocol: str = "",
                               attempt_id: str = "", policy_sha256: str = "",
                               packets: int | None = None, direction: str = "",
                               operation_id: str | None = None) -> None:
        payload, op_id = _broker_decision_payload(
            decision=decision, code=code, policy_mode=policy_mode, host=host, port=port,
            protocol=protocol, attempt_id=attempt_id, policy_sha256=policy_sha256,
            packets=packets, direction=direction, operation_id=operation_id,
        )
        self._append("broker_decision", owner_id, decision, payload, operation_id=op_id)

    def _append(self, kind: str, owner_id: str, decision: str | None, payload: dict[str, object],
                *, operation_id: str | None = None) -> None:
        _safe_owner_id(owner_id)
        try:
            with _writer(self.path) as db:
                _insert_event(db, kind, owner_id, decision, payload, operation_id)
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("append", exc) from exc

    def netns_counter_positions(self, generation: str) -> tuple[dict[str, int], bool]:
        try:
            with _writer(self.path) as db, closing(db.execute(
                "SELECT rule_id, packets FROM egress_netns_counters WHERE generation = ?", (generation,),
            )) as cursor:
                positions = dict(cursor)
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("read", exc) from exc
        finalized = positions.pop("", None) is not None
        return positions, finalized

    def append_netns_counter_batch(self, generation: str, batch) -> None:
        """原事件和该规则新水位在同一个事务提交。"""
        try:
            with _writer(self.path) as db:
                for rule_id, previous, current, record in batch:
                    owner_id = _safe_owner_id(record["owner_id"])
                    decision = record["decision"]
                    fields = {key: value for key, value in record.items() if key != "owner_id"}
                    payload, op_id = _broker_decision_payload(protocol="netns", **fields)
                    if (
                        not op_id or payload.get("rule_id") != rule_id
                        or type(previous) is not int or type(current) is not int
                        or not 0 <= previous < current or payload.get("packets") != current - previous
                    ):
                        raise ValueError("计数批次的规则身份或包数量与水位不一致")
                    with closing(db.execute(
                        "SELECT packets FROM egress_netns_counters WHERE generation=? AND rule_id=?",
                        (generation, rule_id),
                    )) as cursor:
                        row = cursor.fetchone()
                    persisted = row[0] if row is not None else 0
                    if persisted == current:
                        _insert_event(db, "broker_decision", owner_id, decision, payload, op_id)
                        continue
                    if persisted != previous:
                        raise ValueError("计数批次的原水位已变化")
                    _insert_event(db, "broker_decision", owner_id, decision, payload, op_id)
                    db.execute(
                        "INSERT INTO egress_netns_counters(generation, rule_id, packets) VALUES (?,?,?) "
                        "ON CONFLICT(generation, rule_id) DO UPDATE SET packets=excluded.packets",
                        (generation, rule_id, current),
                    ).close()
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("append", exc) from exc

    def finalize_netns_counters(self, generation: str) -> None:
        try:
            with _writer(self.path) as db:
                db.execute(
                    "INSERT OR IGNORE INTO egress_netns_counters(generation, rule_id, packets) VALUES (?, '', 0)",
                    (generation,),
                ).close()
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("append", exc) from exc

    def retire_netns_counters(self, generation: str) -> None:
        try:
            with _writer(self.path) as db:
                db.execute("DELETE FROM egress_netns_counters WHERE generation=?", (generation,)).close()
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("append", exc) from exc

    def page(self, *, owner_id: str | None = None, decision: str | None = None, limit: int = EGRESS_AUDIT_PAGE_MAX,
             cursor: str | None = None) -> dict:
        if owner_id is not None:
            _safe_owner_id(owner_id)
        if decision is not None and decision not in _DECISIONS:
            raise ValueError("decision 只接受 allow、deny 或 error")
        if type(limit) is not int or not 1 <= limit <= EGRESS_AUDIT_PAGE_MAX:
            raise ValueError("limit 超出出站审计分页上限")
        scope = _scope(owner_id, decision)
        conditions, args = [], []
        if owner_id is not None:
            conditions.append("owner_id = ?")
            args.append(owner_id)
        if decision is not None:
            conditions.append("decision = ?")
            args.append(decision)
        try:
            with _projection_directory(self.path, read_only=True) as (_parent_fd, verify_parent):
                verify_parent()
                if _regular_file_stat(self.path, require_owner=True) is None:
                    raise FileNotFoundError
        except FileNotFoundError:
            if cursor is not None:
                raise EgressAuditCursorError("审计游标所属账本不存在；请从第一页重新获取。") from None
            return _page_result([], None)
        except (OSError, ValueError) as exc:
            raise _unavailable("read", exc) from exc
        try:
            with readonly_sqlite_connection(self.path, timeout=SQLITE_POOLED_CAPACITY_WAIT_SECONDS) as db:
                with closing(db.execute("SELECT secret FROM egress_cursor_key WHERE id=1")) as query:
                    key = query.fetchone()
                if key is None or not isinstance(key[0], bytes) or len(key[0]) != 32:
                    raise sqlite3.DatabaseError("egress audit cursor key missing")
                if cursor is not None:
                    conditions.append("id < ?")
                    args.append(_cursor_position(cursor, key[0], scope))
                sql = "SELECT id, kind, owner_id, decision, recorded_at, payload FROM egress_events"
                if conditions:
                    sql += " WHERE " + " AND ".join(conditions)
                with closing(db.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit + 1))) as query:
                    rows = query.fetchall()
                entries = [_event_row(row) for row in rows[:limit]]
        except EgressAuditCursorError:
            raise
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("read", exc) from exc
        next_cursor = _signed_cursor(key[0], scope, rows[limit - 1][0]) if len(rows) > limit else None
        return _page_result(entries, next_cursor)


    def maintenance_step(self, *, owner_id: str, legal_hold: bool = False) -> dict:
        """security_audit 只封存或保留。此维护拍仅回收空闲 SQLite 页，不删除任何行。"""
        _safe_owner_id(owner_id)
        if legal_hold:
            return {"state": "preserved", "reason": "legal_hold"}
        try:
            self.path.lstat()
        except FileNotFoundError:
            return {"state": "preserved", "reason": "not_created"}
        try:
            with _writer(self.path) as db:
                result = maintain_private_projection(db)
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("maintain", exc) from exc
        return {"state": "preserved", **result}


# 函数用途: 校验默认模板审计的一侧摘要：恰含给定来源，各含模式、开关、有效出站模式与 SHA-256。
def _defaults_summary_valid(side: object, sources: set[str]) -> bool:
    return type(side) is dict and side.keys() == sources and all(
        type(item) is dict and item.keys() == {"mode", "enabled", "egress_mode", "sha256"}
        and item["mode"] in {"default_open", "default_closed", "allowlist"} and type(item["enabled"]) is bool
        and item["egress_mode"] in _MODES and isinstance(item["sha256"], str)
        and re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is not None
        for item in side.values())


def _event_row(row: tuple) -> dict:
    row_id, kind, owner_id, decision, recorded_at, raw = row
    payload = json.loads(raw)
    if not isinstance(payload, dict) or kind not in {"broker_decision", "policy_update", "defaults_update"}:
        raise ValueError("invalid egress audit row")
    fields = ({"code", "policy_mode", "host", "port", "protocol", "attempt_id", "policy_sha256", "packets", "direction",
               "rule_id", "transport_protocol"}
              if kind == "broker_decision" else
              {"actor_owner_id", "previous_revision", "revision", "changed", "before", "after"}
              if kind == "defaults_update" else {
        "actor_owner_id", "old_sha256", "new_sha256", "network_enabled", "policy_mode",
    })
    entry = {field: payload[field] for field in fields if field in payload}
    entry.update(id=row_id, kind=kind, owner_id=owner_id, recorded_at=recorded_at)
    if decision is not None:
        entry["decision"] = decision
    return entry


def _page_result(entries: list, next_cursor: str | None) -> dict:
    return {"entries": entries, "next_cursor": next_cursor,
            "coverage": {"state": "persisted_events_only"}}
