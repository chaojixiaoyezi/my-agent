
from __future__ import annotations

import secrets
import shutil
import time
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..common.directory_lock import locked_private_directory
from ..common.json_io import read_json_object_report, write_private_json_object
from ..common.nofollow_fs import ensure_private_dir
from ..common.opaque_id import validate_opaque_id
from ..conversation.session_list_index import SessionListIndex
from ..runtime_errors import runtime_error_report

if TYPE_CHECKING:
    from ..settings.config import AgentConfig

from .models import Session, generate_session_id


class SessionManager:

    def __init__(self, config: AgentConfig):
        self.config = config
        self._session_root = Path(config.session_workspace)
        # 缺失目录经统一私有原语逐级按 0700 新建（pbfix 口径）；已存在的目录一律不动。
        ensure_private_dir(self._session_root)

    def _get_session_path(self, session_id: str) -> Path:
        """获取会话文件路径（B.2：ID 拼路径前必须过拒绝式校验）。"""
        validate_opaque_id(session_id, kind="session_id")
        return self._session_root / session_id / "session.json"

    def create_session(
        self,
        user_id: str | None = None,
        channel: str = "chat",
        metadata: dict | None = None,
    ) -> Session:
        if user_id is None:
            user_id = self.config.user_id

        while True:
            now_time = time.time()
            session = Session(
                session_id=generate_session_id(),
                user_id=user_id,
                created_at=now_time,
                updated_at=now_time,
                last_active_channel=channel,
                metadata=metadata or {},
            )
            if self.save_session(session):
                return session

    def load_session(self, session_id: str) -> Session | None:
        session_file = self._get_session_path(session_id)
        if not session_file.exists():
            return None

        session, _load_error = self.load_session_report(session_id)
        return session

    def load_session_report(self, session_id: str) -> tuple[Session | None, dict[str, Any] | None]:
        session_file = self._get_session_path(session_id)
        if not session_file.exists():
            return None, None
        return _read_session_report(session_file, session_id)

    def _session_lock(self, session_id: str):
        # 锁在会话目录外，删除会话不切换锁身份；每个工作区最多留下 256 个锁。
        bucket = sha256(session_id.encode()).hexdigest()[:2]
        return locked_private_directory(self._session_root, lock_name=f".session-{bucket}.lock")

    def _publish_session(self, path: Path, session: Session) -> None:
        write_private_json_object(path, session.to_dict())
        self._list_index().publish(path)

    def save_session(self, session: Session) -> bool:
        path = self._get_session_path(session.session_id)
        with self._session_lock(session.session_id):
            current = self.load_session(session.session_id)
            if current is None:
                if session.incarnation or session.revision or path.exists():
                    return False
            elif (session.incarnation, session.created_at, session.revision) != (
                current.incarnation, current.created_at, current.revision
            ):
                return False
            saved = replace(
                session, incarnation=session.incarnation or secrets.token_hex(16), revision=session.revision + 1,
            )
            write_private_json_object(path, saved.to_dict())
            session.incarnation = saved.incarnation
            session.revision = saved.revision
            self._list_index().publish(path)
            return True

    def _list_index(self) -> SessionListIndex:
        def read(path):
            session, error = _read_session_report(path, path.parent.name)
            return session.to_dict() if session is not None else {}, error
        return SessionListIndex(self._session_root, kind="session", reader=read)

    def list_page(self, user_id: str | None = None, *, limit: int = 50, cursor: str | None = None) -> dict:
        page = self._list_index().page(limit=limit, cursor=cursor,
                                       filter_key=self.config.user_id if user_id is None else user_id)
        return {**page, "items": [Session.from_dict(item) for item in page["items"]]}

    def touch_session(self, session_id: str, channel: str | None = None) -> bool:
        observed_at = time.time()
        path = self._get_session_path(session_id)
        observed = self.load_session(session_id)
        if observed is None:
            return False
        with self._session_lock(session_id):
            current = self.load_session(session_id)
            if current is None or (current.incarnation, current.created_at) != (
                observed.incarnation, observed.created_at
            ):
                return False
            if observed_at <= current.updated_at:
                return True
            current.updated_at = observed_at
            if channel:
                current.last_active_channel = channel
            current.revision += 1
            self._publish_session(path, current)
            return True

    def list_sessions(self, user_id: str | None = None) -> list[Session]:
        sessions, _load_errors = self.list_sessions_report(user_id)
        return sessions

    def list_sessions_report(self, user_id: str | None = None) -> tuple[list[Session], list[dict[str, Any]]]:
        if user_id is None:
            user_id = self.config.user_id

        sessions: list[Session] = []
        load_errors: list[dict[str, Any]] = []
        if not self._session_root.exists():
            return sessions, load_errors

        for session_dir in sorted(self._session_root.iterdir()):
            session, error = self._load_session_for_user_report(session_dir, user_id)
            if session is not None:
                sessions.append(session)
            if error is not None:
                load_errors.append(error)

        # 按更新时间倒序
        sessions.sort(key=lambda s: s.updated_at, reverse=True)
        return sessions, load_errors

    def delete_session(self, session_id: str) -> bool:
        path = self._get_session_path(session_id)
        with self._session_lock(session_id):
            if not path.parent.exists():
                return False
            shutil.rmtree(path.parent)
            self._list_index().publish(path)
            return True

    def session_exists(self, session_id: str) -> bool:
        session_file = self._get_session_path(session_id)
        return session_file.exists()


    def _load_session_for_user_report(
        self,
        session_dir: Path,
        user_id: str,
    ) -> tuple[Session | None, dict[str, Any] | None]:
        if not session_dir.is_dir():
            return None, None
        session_file = session_dir / "session.json"
        if not session_file.exists():
            return None, None
        session, error = _read_session_report(session_file, session_dir.name)
        if error is not None:
            return None, error
        return (session, None) if session is not None and session.user_id == user_id else (None, None)


def _read_session_report(path: Path, session_id: str) -> tuple[Session | None, dict[str, Any] | None]:
    report = read_json_object_report(path, context="session.manager.session.read")
    if report.load_error is not None:
        return None, _session_load_error(path, session_id, report.load_error)
    try:
        return Session.from_dict(report.payload), None
    except (KeyError, TypeError, ValueError) as exc:
        return None, _session_load_error(path, session_id, runtime_error_report(exc, context="session.manager.session.read"))


def _session_load_error(path: Path, session_id: str, report: dict[str, Any]) -> dict[str, Any]:
    payload = dict(report)
    payload["path"] = str(path)
    payload["session_id"] = session_id
    return payload


__all__ = ["SessionManager"]
