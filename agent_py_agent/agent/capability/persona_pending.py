# 模块用途: 在原人设待确认记录持久化领取与回执，确认与取消共用单记录锁。
from __future__ import annotations

import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..common.json_io import (
    terminal_json_path,
    write_private_json_file_atomic,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import read_bytes_beneath

_DIR_NAME = "pending_persona"
# 待确认画像变更的默认存活秒数，超时后丢弃。
_DEFAULT_TTL_SECONDS = 24 * 3600
# token 由 uuid4().hex 生成;取用时严格校验(卡片 value.token 属外部输入,防路径穿越)。
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


@dataclass(frozen=True)
class PendingPersona:
    token: str
    owner_provider: str
    owner_kind: str
    owner_id: str
    target: str  # 只允许 soul；USER/AGENTS 由 owner Agent 自主维护。
    content: str
    created_at: float
    action: str = "add"
    entry_id: str = ""
    expected_sha256: str = ""
    rollback_version: int | None = None
    expected_revision: int | None = None

    def is_expired(self, ttl_seconds: float = _DEFAULT_TTL_SECONDS, *, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) - self.created_at > ttl_seconds


class PersonaConfirmationDenied(PermissionError):
    """原发起人以外的身份不能读取确认回执。"""


@dataclass
class PersonaConfirmation:
    path: Path
    record: PendingPersona
    _payload: dict

    @property
    def claimed(self) -> bool:
        return self._payload.get('status') == 'claimed'

    @property
    def receipt(self) -> dict | None:
        return self._payload['receipt'] if self._payload.get('status') == 'completed' else None

    @property
    def clicked_by(self) -> dict | None:
        return self._payload.get('clicked_by')

    def claim(self, expected_sha256: str, expected_revision: int) -> None:
        self._save({'status': 'claimed', 'expected_sha256': expected_sha256, 'expected_revision': expected_revision})
        self.record = replace(self.record, expected_sha256=expected_sha256, expected_revision=expected_revision)

    def save_clicked_by(self, facts: dict) -> None:
        self._save({'clicked_by': facts})

    def complete(self, receipt: dict) -> None:
        self._save({'status': 'completed', 'receipt': receipt, 'completed_at': time.time()})

    def _save(self, updates: dict) -> None:
        payload = {**self._payload, **updates}
        write_private_json_file_atomic_unlocked(self.path, payload)
        self._payload = payload


@contextmanager
def confirm(root: str | Path, token: str, operator: str):
    path = _record_path(root, token)
    if path is None or not path.is_file():
        yield None
        return
    with terminal_json_path(path, blocking=False) as retire_lock:
        payload = _read_payload(path)
        record = _record_from_dict(payload)
        if record is None or record.token != token or payload is None:
            if payload is None:
                retire_lock()
            yield None
            return
        if not operator or operator != record.owner_id:
            raise PersonaConfirmationDenied('only the original owner can confirm')
        status = payload.get('status', 'pending')
        if status == 'pending' and not record.is_expired():
            yield PersonaConfirmation(path, record, payload)
        elif status == 'claimed':
            if not record.expected_sha256 or record.expected_revision is None:
                raise ValueError('claimed persona has no frozen revision')
            yield PersonaConfirmation(path, record, payload)
        elif status == 'completed' and not _purgeable(payload, _DEFAULT_TTL_SECONDS, time.time()):
            if not isinstance(payload.get('receipt'), dict):
                raise ValueError('completed persona has no receipt')
            yield PersonaConfirmation(path, record, payload)
        else:
            yield None


def add(
    root: str | Path,
    owner: tuple[str, str, str],
    target: str,
    content: str,
    *,
    action: str = "add",
    entry_id: str = "",
    expected_sha256: str = "",
    rollback_version: int | None = None,
    expected_revision: int | None = None,
) -> str:
    """登记一条待确认写入,返回 token(uuid4)。owner=(provider, owner_kind, owner_id)。
    顺手清过期(自愈,防堆积)。"""
    if str(target or "").strip().lower() != "soul":
        raise ValueError("only SOUL changes use pending persona confirmation")
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        raise ValueError('expected persona revision must be a nonnegative integer')
    provider, owner_kind, owner_id = owner
    token = uuid.uuid4().hex
    record = PendingPersona(
        token=token,
        owner_provider=str(provider),
        owner_kind=str(owner_kind),
        owner_id=str(owner_id),
        target=str(target),
        content=str(content),
        created_at=time.time(),
        action=str(action or "add"),
        entry_id=str(entry_id or ""),
        expected_sha256=str(expected_sha256 or ""),
        rollback_version=(int(rollback_version) if rollback_version is not None else None),
        expected_revision=expected_revision,
    )
    purge_expired(root)
    write_private_json_file_atomic(_pending_dir(root) / f"{token}.json", asdict(record))
    return token


def load(root: str | Path, token: str, ttl_seconds: float = _DEFAULT_TTL_SECONDS) -> PendingPersona | None:
    """读一条待确认记录(不删除);缺失/损坏/过期返回 None。"""
    path = _record_path(root, token)
    if path is None or not path.exists():
        return None
    try:
        data = _read_payload(path)
    except OSError:
        return None
    record = _record_from_dict(data)
    if record is None or record.token != token or data.get('status', 'pending') != 'pending' or record.is_expired(ttl_seconds):
        return None
    return record


def pop(root: str | Path, token: str, ttl_seconds: float = _DEFAULT_TTL_SECONDS) -> PendingPersona | None:
    """兼容旧调用者，原子取走待确认记录。缺失、损坏和过期返回 None。"""
    path = _record_path(root, token)
    if path is None or not path.is_file():
        return None
    with terminal_json_path(path) as retire_lock:
        record = _pop_locked(path, ttl_seconds) if load(root, token, ttl_seconds) is not None else None
        retire_lock()
        return record


# LLM: 调用方已持原记录锁，确认与取消不可同时赢得原token；原子rename仍防其它进程重复写入。
# 函数用途: 领取准确原待确认记录，副作用只限删除这一条pending文件。
def _pop_locked(path,ttl_seconds):
    claim = path.parent / f"{path.stem}.claim.{uuid.uuid4().hex}"
    try:
        os.replace(path, claim)  # 原子领取:并发下只有一个 replace 成功,其余 FileNotFoundError
    except OSError:
        return None
    try:
        data = json.loads(claim.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _unlink_quiet(claim)
        return None
    _unlink_quiet(claim)
    record = _record_from_dict(data)
    if record is None or record.is_expired(ttl_seconds):
        return None
    return record


def purge_expired(root: str | Path, ttl_seconds: float = _DEFAULT_TTL_SECONDS, *, now: float | None = None) -> int:
    """清掉过期/损坏的待确认记录,返回清理条数。目录不存在返回 0。"""
    directory = _pending_dir(root)
    if not directory.is_dir():
        return 0
    cutoff = now if now is not None else time.time()
    removed = 0
    for path in directory.glob("*.json"):
        try:
            if not _purgeable(_read_payload(path), ttl_seconds, cutoff):
                continue
            with terminal_json_path(path, blocking=False) as retire_lock:
                if _purgeable(_read_payload(path), ttl_seconds, cutoff):
                    retire_lock()
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        continue
                    removed += 1
        except OSError:
            continue
    return removed


def _purgeable(payload, ttl_seconds, cutoff) -> bool:
    if payload is None:
        return True
    if payload.get('status') == 'claimed':
        # 未知副作用尚未结清，超时不能擦除原确认凭证。
        return False
    try:
        recorded_at = payload.get('completed_at') if payload.get('status') == 'completed' else payload['created_at']
        return cutoff - float(recorded_at) > ttl_seconds
    except (KeyError, TypeError, ValueError):
        return True


def _pending_dir(root: str | Path) -> Path:
    return Path(root) / _DIR_NAME


def _record_path(root: str | Path, token: str) -> Path | None:
    if not token or not _TOKEN_RE.match(str(token)):
        return None  # 非法 token(含路径穿越)直接拒绝
    return _pending_dir(root) / f"{token}.json"


def _read_payload(path: Path) -> dict | None:
    raw = read_bytes_beneath(path.parent.parent, (_DIR_NAME, path.name))
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _record_from_dict(data: object) -> PendingPersona | None:
    if not isinstance(data, dict):
        return None
    try:
        revision = data.get('expected_revision')
        if revision is not None and (type(revision) is not int or revision < 0):
            return None
        record = PendingPersona(
            token=str(data["token"]),
            owner_provider=str(data["owner_provider"]),
            owner_kind=str(data["owner_kind"]),
            owner_id=str(data["owner_id"]),
            target=str(data["target"]),
            content=str(data["content"]),
            created_at=float(data["created_at"]),
            action=str(data.get("action") or "add"),
            entry_id=str(data.get("entry_id") or ""),
            expected_sha256=str(data.get("expected_sha256") or ""),
            rollback_version=(
                int(data["rollback_version"])
                if data.get("rollback_version") is not None
                else None
            ),
            expected_revision=revision,
        )
        return record if record.target == "soul" else None
    except (KeyError, TypeError, ValueError):
        return None


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


__all__ = ["PendingPersona", "PersonaConfirmationDenied", "add", "cancel", "confirm", "load", "pop", "purge_expired"]


# LLM: 取消与confirm共用原记录锁；允许过期记录被关闭，但不复活确认、不改已提交SOUL，也不建立另一批准账。
# 函数用途: 验证原发起人并幂等取消准确人设提案，点击审计仅在首次赢得原行时记录。
def cancel(root,token,operator):
    from ..user_space.interaction_actor_audit import (
        interaction_actor_text,
        interaction_audit_host,
        record_interaction_actor,
    )
    path=_record_path(root,token)
    if path is None:
        raise ValueError('人设引用无效')
    missing = {'wrote': False, 'owner_id': None, 'reply_text': '原卡已处理，取消没有撤销或修改已完成的操作。'}
    if not path.is_file():
        return missing
    with terminal_json_path(path) as retire_lock:
        if not path.is_file():
            retire_lock()
            return missing
        data=_read_payload(path)
        record=_record_from_dict(data)
        if record is None or record.token != token or not operator or operator!=record.owner_id:
            return {'wrote':False,'owner_id':None,'reply_text':'只有原发起人可以取消这条长期设定。'}
        if data.get('status','pending') not in {'pending','cancelled'}:
            return {'wrote':False,'owner_id':None,'reply_text':'原卡已处理，未修改已有设定。'}
        facts=data.get('cancelled_by')
        if data.get('status')!='cancelled':
            owner={'provider':record.owner_provider,'owner_kind':record.owner_kind,'owner_id':record.owner_id}
            payload={'kind':'persona','channel':'feishu','owner':owner,'input_id':token}
            facts=record_interaction_actor(interaction_audit_host(root,owner),payload,decision='cancel',actor=operator)
            write_private_json_file_atomic_unlocked(path,{**data,'status':'cancelled','cancelled_by':facts})
        return {'wrote':False,'owner_id':operator,'clicked_by':facts,
                'reply_text':interaction_actor_text(facts)+' 已取消这条人设提案；已有长期设定未改变。'}
