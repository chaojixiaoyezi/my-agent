"""宿主私密凭据子进程材料化（0700/0600 无名只读 FD）、单次授权消费句柄与 C6 结构化诊断。"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..conversation.im_tool_approval import approval_recipient
from ..conversation.tool_approval_scope import tool_approval_scope, tool_approval_scope_is_current
from .owner_resolver import owner_identity_from_config
from .task_credential_schema import credential_ready_expired
from .task_credential_storage import CredentialInputError, read_credential_row
from .task_credentials import (
    credential_origin,
    credential_path,
)

CREDENTIAL_REF_PATTERN = r"^cred_[0-9a-f]{32}$"
CREDENTIAL_FILE_ENV = "MY_AGENT_CREDENTIAL_FILE"
CREDENTIAL_FILES_ENV = "MY_AGENT_CREDENTIAL_FILES"
LINUX_CHILD_CREDENTIAL_DIR = "/dev/shm/.my-agent-credential"
LINUX_CHILD_CREDENTIAL_MOUNT = f"{LINUX_CHILD_CREDENTIAL_DIR}/credential.json"
_CREDENTIAL_REF_RE = re.compile(CREDENTIAL_REF_PATTERN)


def is_valid_credential_ref(value: object) -> bool:
    return isinstance(value, str) and _CREDENTIAL_REF_RE.fullmatch(value) is not None


@dataclass(frozen=True)
class ChildCredentialFile:
    """传递给受控沙箱子进程的只读无名文件描述符句柄；repr 排除路径细节。"""

    env_path: str = field(repr=False)
    read_fd: int
    child_mount: str | None = field(default=None, repr=False)
    _state: dict[str, bool] = field(default_factory=lambda: {"fd_closed": False}, repr=False, compare=False)

    def __repr__(self) -> str:
        return f"ChildCredentialFile(read_fd={self.read_fd})"

    def __reduce__(self):
        raise TypeError("ChildCredentialFile is non-serializable")

    @property
    def fd_closed(self) -> bool:
        return bool(self._state.get("fd_closed", False))

    def rewind(self) -> None:
        os.lseek(self.read_fd, 0, os.SEEK_SET)


def _uid_tag() -> str:
    getuid = getattr(os, "getuid", None)
    return str(getuid()) if callable(getuid) else "0"


def credential_staging_root() -> Path:
    """返回宿主凭据无名化中转父目录路径（供沙箱 hidden_paths 遮蔽，不主动持久化空目录）。"""
    return Path(tempfile.gettempdir()).resolve(strict=False) / f".my-agent-cred-stage-{_uid_tag()}"


def credential_scratch_parent() -> Path:
    """返回携卡子进程私有临时写区的父目录路径（供沙箱 private_read_roots 隔离同 UID 邻居）。"""
    return Path(tempfile.gettempdir()).resolve(strict=False) / f".my-agent-cred-scratch-{_uid_tag()}"


def _ensure_private_host_dir(path: Path) -> Path:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = os.open(path, os.O_RDONLY | nofollow)
    try:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(errno.ENOTDIR, "credential private root is not a directory")
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise PermissionError("credential private root uid mismatch")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(dir_fd, 0o700)
    finally:
        os.close(dir_fd)
    return path


def _try_prune_empty_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        os.rmdir(path)


def _allocate_private_child_dir(
    parent_path: Path,
    *,
    prefix: str,
    resolve_child: bool = False,
) -> tuple[Path, Path]:
    """核验共享 0700 父目录并分配唯一 0700 子目录；并发兄弟正常回收空父目录引发 ENOENT 时有界重试。"""
    for attempt in range(8):
        child: Path | None = None
        try:
            parent = _ensure_private_host_dir(parent_path)
            raw_child = Path(tempfile.mkdtemp(prefix=prefix, dir=os.fspath(parent)))
            child = raw_child.resolve(strict=False) if resolve_child else raw_child
            os.chmod(child, 0o700)
            return parent, child
        except OSError as exc:
            if child is not None:
                _try_prune_empty_dir(child)
                _try_prune_empty_dir(parent_path)
            if exc.errno != errno.ENOENT or attempt == 7:
                raise
    raise RuntimeError("unreachable")


def _force_rmtree(path: Path) -> bool:
    """回收携卡子进程私有临时目录（处理子进程可能创建的只读子目录或文件），返回是否已确认不存在。"""
    root = path.resolve(strict=False)

    def _on_err(func, target, _exc_info):
        with contextlib.suppress(OSError):
            target_path = Path(target)
            parent = target_path.parent
            if (parent == root or root in parent.parents) and not parent.is_symlink():
                os.chmod(parent, 0o700)
            if not target_path.is_symlink():
                os.chmod(target_path, 0o700)
            if func in (os.open, os.scandir, os.listdir) and not target_path.is_symlink() and target_path.is_dir():
                shutil.rmtree(target_path, **callback)
                return
            func(target)

    callback = {"onexc": _on_err} if sys.version_info >= (3, 12) else {"onerror": _on_err}
    if path.exists() or path.is_symlink():
        if not path.is_symlink():
            with contextlib.suppress(OSError):
                os.chmod(path, 0o700)
        shutil.rmtree(path, **callback)
    return not path.exists() and not path.is_symlink()


@contextmanager
def credential_scratch_dir() -> Iterator[tuple[Path, dict[str, bool]]]:
    """为单次携卡子进程分配独立 0700 临时写区，退出后立即递归删除并回收空父目录。"""
    parent, scratch = _allocate_private_child_dir(
        credential_scratch_parent(),
        prefix="run-",
        resolve_child=True,
    )
    state = {"scratch_cleaned": False}
    try:
        yield scratch, state
    finally:
        try:
            state["scratch_cleaned"] = _force_rmtree(scratch)
        finally:
            _try_prune_empty_dir(parent)


def _resolve_child_backend(sandbox_backend: str, *, slot_index: int = 0) -> tuple[str, str | None]:
    from ..tooling.sandbox import SandboxUnavailable

    normalized = str(sandbox_backend or "").strip().lower()
    if normalized in {"darwin", "macos", "seatbelt"}:
        return "darwin", None
    if normalized in {"linux", "bwrap"}:
        if type(slot_index) is not int or slot_index < 0:
            raise ValueError("credential slot_index must be a non-negative integer")
        mount = (
            LINUX_CHILD_CREDENTIAL_MOUNT
            if slot_index == 0
            else f"{LINUX_CHILD_CREDENTIAL_DIR}/credential_{slot_index}.json"
        )
        return "linux", mount
    raise SandboxUnavailable(f"SANDBOX_UNAVAILABLE: CREDENTIAL_FD_UNSUPPORTED_BACKEND:{normalized or 'unknown'}")


@contextmanager
def credential_file_for_child(
    material: Any,
    *,
    sandbox_backend: str,
    slot_index: int = 0,
) -> Iterator[ChildCredentialFile]:
    """先创建 0700/0600 排他文件、核验 inode 后立即 unlink 文件与空目录，再写入秘密并仅向子进程暴露只读 FD。"""
    from ..tooling.sandbox import SandboxUnavailable

    if os.name != "posix":
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_FD_POSIX_REQUIRED")
    backend_kind, child_mount = _resolve_child_backend(sandbox_backend, slot_index=slot_index)
    raw_values = getattr(material, "values", None)
    if not isinstance(raw_values, Mapping):
        raise CredentialInputError(
            "CREDENTIAL_INPUT_UNAVAILABLE",
            "凭据材料缺少有效字段映射，未启动子进程。",
            stage="materialization",
            effect_outcome="not_started",
        )
    payload_bytes = json.dumps(
        {
            "credential_ref": str(getattr(material, "credential_ref", "") or ""),
            "origin": str(getattr(material, "origin", "") or ""),
            "target_url": str(getattr(material, "target_url", "") or ""),
            "values": {str(k): str(v) for k, v in raw_values.items()},
        },
        ensure_ascii=False,
    ).encode("utf-8")

    stage_root, stage_dir = _allocate_private_child_dir(
        credential_staging_root(),
        prefix="fd-",
    )
    write_fd: int | None = None
    read_fd: int | None = None
    file_path: str | None = None

    fd_state = {"fd_closed": False}

    with ExitStack() as stack:
        def _cleanup_fds_and_dirs() -> None:
            nonlocal write_fd, read_fd, file_path
            if write_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(write_fd)
                write_fd = None
            if read_fd is not None:
                try:
                    os.close(read_fd)
                    fd_state["fd_closed"] = True
                except OSError as close_err:
                    fd_state["fd_closed"] = close_err.errno == errno.EBADF
                read_fd = None
            else:
                fd_state["fd_closed"] = True
            if file_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(file_path)
                file_path = None
            _try_prune_empty_dir(stage_dir)
            _try_prune_empty_dir(stage_root)

        stack.callback(_cleanup_fds_and_dirs)
        write_fd, file_path = tempfile.mkstemp(prefix="cred-", dir=os.fspath(stage_dir))
        os.fchmod(write_fd, 0o600)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        cloexec = getattr(os, "O_CLOEXEC", 0)
        read_fd = os.open(file_path, os.O_RDONLY | nofollow | cloexec)
        os.set_inheritable(read_fd, False)

        write_stat = os.fstat(write_fd)
        read_stat = os.fstat(read_fd)
        if (
            not stat.S_ISREG(write_stat.st_mode)
            or not stat.S_ISREG(read_stat.st_mode)
            or (write_stat.st_dev, write_stat.st_ino) != (read_stat.st_dev, read_stat.st_ino)
            or stat.S_IMODE(read_stat.st_mode) != 0o600
            or (hasattr(os, "getuid") and read_stat.st_uid != os.getuid())
        ):
            raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_FD_INODE_VERIFICATION_FAILED")

        # 写入前仍移除文件名和本次私有目录。只在退出时裁剪共享父目录，减少与兄弟脚本
        # 在核验父目录后、分配私有目录前发生的删除竞争。
        os.unlink(file_path)
        file_path = None
        _try_prune_empty_dir(stage_dir)

        if os.fstat(read_fd).st_nlink != 0:
            raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_FD_UNLINK_INCOMPLETE")

        view = memoryview(payload_bytes)
        written = 0
        while written < len(view):
            written += os.write(write_fd, view[written:])
        os.close(write_fd)
        write_fd = None
        os.lseek(read_fd, 0, os.SEEK_SET)

        env_path = f"/dev/fd/{read_fd}" if backend_kind == "darwin" else str(child_mount)
        yield ChildCredentialFile(env_path=env_path, read_fd=read_fd, child_mount=child_mount, _state=fd_state)


class HostCredentialUse:
    """挂在 ToolInvocationContext.credential_use 上的不可序列化宿主授权凭据访问器。"""

    def __init__(
        self,
        agent: Any,
        params: Any,
        *,
        turn_redaction: Any,
        redaction: Any,
        armed: bool = False,
    ) -> None:
        self._agent = agent
        self._params = params
        self._turn_redaction = turn_redaction
        self._redaction = redaction
        self._armed = bool(armed)
        self.pre_script_authority = None

    def __repr__(self) -> str:
        return "HostCredentialUse()"

    @property
    def is_subagent(self) -> bool:
        from ..runtime_context import is_main_agent_run

        return not is_main_agent_run(self._agent, self._params)

    def __reduce__(self):
        raise TypeError("HostCredentialUse is non-serializable")

    @property
    def redaction(self) -> Any:
        return self._redaction

    @property
    def turn_redaction(self) -> Any:
        return self._turn_redaction

    def begin_invocation(self, invocation_redaction: Any) -> HostCredentialUse:
        return HostCredentialUse(
            self._agent,
            self._params,
            turn_redaction=self._turn_redaction,
            redaction=invocation_redaction,
            armed=True,
        )

    def disarm(self) -> None:
        self._armed = False
        self.pre_script_authority = None

    def register_values(self, values: Iterable[str]) -> Any:
        self._turn_redaction.register_values(values)
        self._redaction = self._redaction.with_credential_values(values)
        return self._redaction

    @contextmanager
    def _bound_run_params(self, params=None) -> Iterator[Any]:
        existing = getattr(self._agent, "_current_run_params", None)
        params = self._params if params is None else params
        if existing is not None or params is None:
            yield existing
            return
        self._agent._current_run_params = params
        try:
            yield params
        finally:
            self._agent._current_run_params = None

    def script_http_handler(self):
        # RPC 线程不会自动继承当前 RunParams。只传递身份，授权仍逐次从宿主复核。
        from ..runtime_context import bind_run_scope, snapshot_run_scope
        from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

        state = snapshot_run_scope(self._agent)
        params = getattr(self._agent, "_current_run_params", None)

        def invoke(call, lease, material, *, network, effects, cancel):
            with bind_run_scope(self._agent, state), self._bound_run_params(params):
                try:
                    lease.verify_before_attempt(material=material)
                    return self._script_http(call, lease, material, network=network, effects=effects, cancel=cancel)
                except CredentialInputError as exc:
                    return {"error_code": exc.code, "message": f"{exc} 请用 request_credentials 查询当前卡片。"}
                except RuntimeDatabaseDeferred as exc:
                    # 50 个合法调用中，实际单库容量拒绝被上层包装为通用 RPC 错误；只公开已观察的固定原因，不复制异常正文。
                    if exc.reason != "sqlite_connection_capacity_database":
                        raise
                    return {"error_code": exc.error_code, "message": "单库连接名额暂满（sqlite_connection_capacity_database）。请先核对请求结果，勿重复提交。"}

        return invoke

    def _script_http(self, call, lease, material, *, network, effects, cancel):
        """固定脚本复用受管 HTTP 请求构造、逐跳检查、认证和响应脱敏。"""
        from copy import copy
        from urllib.parse import urljoin, urlsplit

        from ..contracts.gates.network_safety import NetworkEgressPolicy
        from ..tooling.models import ToolHandlerOutcome
        from .task_credential_http import credential_authenticated_request

        def _error(code, message):
            return {"error_code": code, "message": message}

        agent = self._agent
        web = copy(agent.tools.tools["web_fetch"])
        if network is not None:
            web.network_egress_policy = NetworkEgressPolicy.from_record(network)
            if web.network_egress_policy is None:
                return _error("NETWORK_ACCESS_DISABLED", "出站权限不可读，未发送。请核对空间权限。")
        base = urlsplit(material.target_url)._replace(path="/", query="", fragment="").geturl()
        path = call["path_or_url"]
        if not isinstance(path, str) or not path.strip():
            return _error("TOOL_INVALID_ARGUMENTS", "缺少请求路径，未发送。请提供相对路径或同源 URL。")
        url = urljoin(base, path)
        if credential_origin(url) != material.origin:
            return _error("CREDENTIAL_BINDING_INVALID", "不能跨站或降级，未发送。请用相对路径或卡片同源 URL。")
        request = web._request_parts({"url": url, "credential_ref": material.credential_ref,
            "method": call["method"], "headers": call.get("headers"), "body": call.get("body")}, "auto", web.max_chars)
        # 后续只读策略在这里按 effects 和规范化后的 request.method 裁决。
        if any(key.lower() in {"host", "content-length", "transfer-encoding", "connection",
                               "proxy-authorization", "cookie", "authorization", "upgrade"} for key in request.headers):
            return _error("TOOL_INVALID_ARGUMENTS", "未发送。请删除自填的认证、路由和传输头，由宿主设置。")

        def authenticate(ref, raw, send):
            def checked_send(outbound):
                cancel.raise_if_cancelled()
                lease.verify_before_attempt(material=material)
                return send(outbound)

            return credential_authenticated_request(agent, ref, raw, send=checked_send,
                                                     credential_use=self, expected_material=material)

        web.credential_authenticator = authenticate
        response = web._fetch_raw_request(request, credential_use=self)
        if isinstance(response, ToolHandlerOutcome):
            if response.error_code == "ARTIFACT_TOO_LARGE":
                return _error(response.error_code, f"{response.output}。请求已发送，请分页获取。")
            return _error(response.error_code, f"{response.output} {response.next_action}"[:2048])
        headers = {k: v for k, v in response.headers.items()
                   if k.lower() not in {"set-cookie", "set-cookie2", "content-encoding", "transfer-encoding"}}
        return {"status": response.status, "headers": headers, "body": response.body}

    def session_scope(self) -> dict[str, object]:
        inactive = {
            "active": False,
            "owner_id": "",
            "owner_home": "",
            "channel": "",
            "actor_id": "",
            "thread_id": "",
            "root_task_id": "",
            "run_id": "",
            "attempt_id": "",
        }
        with self._bound_run_params() as current:
            if current is None:
                return inactive
            run_or_task = str(getattr(current, "run_id", "") or getattr(current, "task_id", "") or "").strip()
            if not run_or_task:
                return inactive
            try:
                scope = tool_approval_scope(self._agent, run_or_task)
                is_current = bool(scope.active and tool_approval_scope_is_current(self._agent, scope))
                channel, actor = approval_recipient(self._agent, scope) if scope.active else ("", "")
                owner = owner_identity_from_config(self._agent.config)
                home = getattr(self._agent, "home_paths", None)
            except (OSError, ValueError):
                return inactive
            return {
                "active": is_current,
                "owner_id": str(owner.owner_id or ""),
                "owner_home": str(getattr(home, "owner_home_dir", "") or ""),
                "channel": str(channel or ""),
                "actor_id": str(actor or ""),
                "thread_id": str(getattr(scope, "thread_id", "") or ""),
                "root_task_id": str(getattr(scope, "root_task_id", "") or ""),
                "run_id": str(getattr(scope, "run_id", "") or run_or_task),
                "attempt_id": str(getattr(current, "execution_attempt_id", "") or ""),
            }

    def verify_execution_current(
        self,
        *,
        credential_ref: str = "",
        expected_generation: int | None = None,
    ) -> None:
        """在重试启动或脚本真实执行前复核当前调用权与凭据有效状态。"""
        if not self._armed:
            raise CredentialInputError(
                "CREDENTIAL_NOT_AUTHORIZED",
                "当前凭据调用句柄未处于已批准工具执行期内，拒绝继续使用。",
                stage="authorization",
                effect_outcome="not_started",
            )
        with self._bound_run_params() as current:
            if current is None:
                raise CredentialInputError(
                    "CREDENTIAL_TASK_NOT_ACTIVE",
                    "当前没有活动任务上下文，已停止执行。",
                    stage="authorization",
                    effect_outcome="not_started",
                )
            scope = tool_approval_scope(self._agent, str(current.run_id or current.task_id))
            if not scope.active or not tool_approval_scope_is_current(self._agent, scope):
                raise CredentialInputError(
                    "CREDENTIAL_TASK_NOT_ACTIVE",
                    "当前执行 attempt 已失效或被取消，拒绝重试携卡子进程。",
                    stage="authorization",
                    effect_outcome="not_started",
                )
            if self.pre_script_authority is not None:
                self.pre_script_authority(scope)
            if credential_ref:
                row = read_credential_row(
                    credential_path(self._agent.home_paths.owner_home_dir, credential_ref),
                    stage="credential_recheck",
                    effect_outcome="not_started",
                )
                if (
                    not row
                    or row.get("status") != "ready"
                    or row.get("verification_status") == "rejected"
                    or credential_ready_expired(row, now=time.time())
                    or (expected_generation is not None and int(row.get("generation", 1)) != int(expected_generation))
                ):
                    raise CredentialInputError(
                        "CREDENTIAL_INPUT_UNAVAILABLE",
                        "凭据已过期、已撤销或已换代，拒绝继续启动子进程。",
                        stage="credential_state",
                        effect_outcome="not_started",
                    )
                if row.get("access_scope") in ("owner", "group"):
                    from .task_credential_groups import (
                        select_space_credential,
                        space_credential_error,
                    )

                    # 租约已写入子进程文件。排队期间即使同名轮换也只能拒绝，不能拿新卡的状态放行旧文件。
                    origin, alias = row["origin"], row.get("alias")
                    selection = select_space_credential(
                        self._agent, ("alias", alias) if alias else ("origin", origin),
                        explicit_ref=credential_ref, require_origin=origin, scope=scope, notify_expiry=False,
                    )
                    if selection.status != "selected":
                        raise space_credential_error(selection, stage="credential_state")
                    if selection.credential_ref != credential_ref:
                        raise CredentialInputError(
                            "CREDENTIAL_INPUT_UNAVAILABLE",
                            "凭据已被替换，未启动子进程。请用当前凭据重新执行。",
                            stage="credential_state",
                            effect_outcome="not_started",
                        )

    # LLM: web_fetch 未给 credential_ref 时只读本空间池预选同origin的已配置HTTP凭据；不授权、不解密（随后仍走原认证器全部门），
    #   没匹配到卡的公开 URL 仍可匿名请求，执行身份失效则在发送前拒绝。
    # 函数用途: 为 web_fetch 自动匹配本空间凭据，返回选择结论或 None。
    def space_credential_for_url(self, url: str) -> Any:
        if not self._armed:
            return None
        from ..capability.runtime_config_reload import capability_config_for_agent
        from .task_credential_groups import (
            _current_scope,
            select_space_credential,
            subagent_credential_scope,
        )

        with self._bound_run_params() as current:
            if current is None:
                return None
            grant = subagent_credential_scope(self._agent, _current_scope(self._agent)) if self.is_subagent else None
            try:
                capability = capability_config_for_agent(self._agent)
                if capability is None or not capability.im_task_credentials_enabled:
                    return None
                selection = select_space_credential(self._agent, ('origin', credential_origin(url)), consumer='http',
                                                    authorize=False, task_scope=grant)
                return None if selection.status == 'not_granted' else selection
            except CredentialInputError:
                raise
            except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
                return None

    def _require_target_resolution(self):
        from ..capability.runtime_config_reload import capability_config_for_agent

        if not self._armed:
            raise CredentialInputError(
                "CREDENTIAL_NOT_AUTHORIZED",
                "凭据目标只能在宿主已完成授权的工具执行期内解析，未执行解密。",
                stage="authorization",
                effect_outcome="not_started",
            )
        capability = capability_config_for_agent(self._agent)
        if capability is None or not capability.im_task_credentials_enabled:
            raise CredentialInputError('TOOL_UNAVAILABLE', '当前未启用私人凭据输入，未解析凭据目标。',
                                       stage='configuration', effect_outcome='not_started')

    def script_binding_targets(self, bindings):
        """只读脚本精确绑定的原卡，验签后投影站点和任务授权，不选替代卡或解密。"""
        from dataclasses import asdict

        from .task_credential_forms import assert_credential_record_signature
        from .task_credential_groups import (
            authorize_space_caller,
            invalid_task_binding,
            space_pool_scope,
            subagent_credential_scope,
        )

        with self._bound_run_params():
            self._require_target_resolution()
            scope = authorize_space_caller(self._agent, space_pool_scope(self._agent))
            grant = subagent_credential_scope(self._agent, scope)
            owner = asdict(owner_identity_from_config(self._agent.config))
            home = self._agent.home_paths.owner_home_dir
            targets = []
            for binding in bindings:
                ref = binding['credential_ref']
                row = read_credential_row(credential_path(home, ref), stage='script_binding')
                if not row or row['owner'] != owner or row['credential_ref'] != ref:
                    raise invalid_task_binding('脚本原有绑定无法在当前空间核实', binding_source='script')
                assert_credential_record_signature(self._agent, row)
                origin = credential_origin(row['origin'])
                item = {'target': origin, 'granted_to_task': grant.allows(row)}
                # 同站点可有多份绑定，只展示脚本与签名记录共同确认的别名。
                alias = binding.get('alias', '').strip().lower()
                if alias and alias == row.get('alias') and not is_valid_credential_ref(alias):
                    item.update(target=alias, origin=origin)
                targets.append(item)
            return targets

    def resolve_space_target(self, target: str, *, consumer: str = 'shell', binding_source: str = 'command') -> Any:
        """每次从当前空间解析，实际解密仍由调用入口复核。"""
        from .task_credential_groups import require_space_credential

        with self._bound_run_params() as current:
            self._require_target_resolution()
            if self.pre_script_authority is not None:
                from .task_credentials import scheduled_card_selection

                scope = tool_approval_scope(self._agent, current.run_id)
                selection, _ = scheduled_card_selection(self._agent, self.pre_script_authority, scope, target=target)
                return selection
            return require_space_credential(self._agent, target, consumer=consumer, binding_source=binding_source)

    # LLM: 只读当前空间池与监控声明，不授权、不解密；供隐式解析判断候选目标是否存在。
    # 函数用途: 读取当前计划运行所属监控声明的凭据目标列表（非计划运行返回空）。
    def job_credential_targets(self) -> list[str]:
        from .task_credential_verification import current_consumer_run

        with self._bound_run_params():
            try:
                _task, run = current_consumer_run(self._agent)
                if self.is_subagent and run.get('pre_script'):
                    return []
                targets = run.get('credential_targets')
                return targets.copy() if isinstance(targets, list) else []
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                return []

    # LLM: 只读池，返回本空间已登记（曾提交）凭据的origin集合，供隐式解析匹配命令/输入中的URL；不暴露其它字段。
    # 函数用途: 列出本空间凭据池已登记的origin与别名。
    def space_targets(self) -> tuple[frozenset[str], frozenset[str]]:
        from dataclasses import asdict

        from .task_credential_groups import (
            credential_was_submitted,
            pool_member_rows,
            read_space_credential_rows,
            space_pool_scope,
            subagent_credential_scope,
        )

        with self._bound_run_params() as current:
            grant = None
            if self.is_subagent:
                grant = subagent_credential_scope(self._agent, tool_approval_scope(self._agent, current.run_id))
            try:
                scope = space_pool_scope(self._agent)
                if not scope:
                    return frozenset(), frozenset()
                home = self._agent.home_paths.owner_home_dir
                rows, _unreadable = read_space_credential_rows(home)
                owner = asdict(owner_identity_from_config(self._agent.config))
                submitted = [row for row in rows if row.get('access_scope') == scope and row.get('owner') == owner
                             and credential_was_submitted(row)]
                members = pool_member_rows(home, owner, scope, submitted, task_scope=grant)
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                return frozenset(), frozenset()
            return (frozenset(str(row['origin']) for row in members),
                    frozenset(str(row['alias']) for row in members if row.get('alias')))

    @contextmanager
    def __call__(
        self,
        reference: str,
        *,
        consumer: str,
        target_url: str | None = None,
        expected_generation: int | None = None,
        browser_consumer: Mapping[str, str] | None = None,
    ) -> Iterator[Any]:
        if not self._armed:
            raise CredentialInputError(
                "CREDENTIAL_NOT_AUTHORIZED",
                "凭据材料只能在宿主已完成授权的工具执行期内读取，未执行解密。",
                stage="authorization",
                effect_outcome="not_started",
            )
        if not is_valid_credential_ref(reference):
            raise CredentialInputError(
                "TOOL_INVALID_ARGUMENTS",
                "credential_ref 必须为形如 cred_<32位小写十六进制> 的宿主凭据引用。",
                stage="validation",
                effect_outcome="not_started",
            )
        from .task_credentials import authorized_credential_material

        with self._bound_run_params():
            with authorized_credential_material(
                self._agent,
                reference,
                consumer=consumer,
                target_url=target_url,
                expected_generation=expected_generation,
                browser_consumer=browser_consumer,
                pre_script_authority=self.pre_script_authority,
            ) as material:
                # 在任何工具副作用与首个明文出口之前完成回合级与调用级净化绑定；脱敏额度耗尽时拒绝移交凭据。
                if bool(getattr(self._turn_redaction, "withheld", False)):
                    updated_redaction = None
                else:
                    try_reg = getattr(self._turn_redaction, "try_register", None)
                    if callable(try_reg):
                        updated_redaction = try_reg(material)
                    else:
                        updated_redaction = self._turn_redaction.register(material)
                        if bool(getattr(self._turn_redaction, "withheld", False)):
                            updated_redaction = None
                if updated_redaction is None or bool(getattr(self._turn_redaction, "withheld", False)):
                    raise CredentialInputError(
                        "CREDENTIAL_INPUT_UNAVAILABLE",
                        "当前回合凭据脱敏额度（256 项 / 512 KiB）已满，本次未向执行器移交凭据且未启动执行；请开启新回合后继续。",
                        stage="runtime_gate",
                        effect_outcome="not_started",
                    )
                self._redaction = self._redaction.with_credential_values(
                    getattr(updated_redaction.snapshot.secret_values, "credential_values", ())
                )
                yield material

    open = __call__


def _canonical_failure_stage(stage: str, code: str, effect_outcome: str) -> str:
    lowered = str(stage or "").strip().lower()
    if lowered in {"protocol", "authorization", "validation", "runtime_gate", "execution", "effect_reconciliation", "persistence"}:
        return lowered
    if code == "TOOL_INVALID_ARGUMENTS":
        return "validation"
    if code in {"CREDENTIAL_NOT_AUTHORIZED", "CREDENTIAL_BINDING_INVALID", "CREDENTIAL_TASK_NOT_ACTIVE", "CREDENTIAL_CHANNEL_UNAVAILABLE"}:
        return "authorization"
    if effect_outcome != "not_started":
        return "execution"
    return "runtime_gate"


def classify_credential_exception(
    exc: BaseException,
    *,
    tool_name: str = "run_command",
    credential_ref: str = "",
    default_stage: str = "authorization",
    effect_outcome: str = "not_started",
) -> dict[str, str]:
    """将凭据/沙箱前置或执行期异常映射为 C6 统一结构（error_code, failure_stage, effect_outcome, next_action, message）。"""
    from ..tooling.sandbox import SandboxUnavailable

    ref_hint = credential_ref if is_valid_credential_ref(credential_ref) else "cred_<32位十六进制>"
    if isinstance(exc, SandboxUnavailable):
        # 外码保持 SANDBOX_UNAVAILABLE；内因、阶段与下一步只取产出方挂在异常上的结构化字段，不解析消息文本，未挂时内因记 unknown。
        return {
            "error_code": "SANDBOX_UNAVAILABLE",
            "inner_code": str(getattr(exc, "inner_code", "") or "unknown"),
            "failure_stage": "runtime_gate",
            "detail_stage": str(getattr(exc, "stage", "") or "sandbox_prepare"),
            "effect_outcome": effect_outcome,
            "message": f"{tool_name} 无法为携卡执行建立受保护 OS 沙箱隔离（{type(exc).__name__}），未启动子进程。",
            "next_action": str(getattr(exc, "next_action", "") or (
                f'改用已授权的 HTTP 入口 web_fetch(url="...", credential_ref="{ref_hint}") '
                "或受保护浏览器入口，或恢复当前系统沙箱后端后再重试。"
            )),
        }
    if isinstance(exc, CredentialInputError):
        code = str(exc.code or "CREDENTIAL_INPUT_UNAVAILABLE")
        eff = str(exc.effect_outcome or effect_outcome)
        raw_stage = str(exc.stage or default_stage)
        if exc.diagnostic.get("reason") in {"target_not_granted", "binding_invalid"}:
            next_action = exc.diagnostic["next_action"]
        elif code == "NETWORK_DISABLED":
            next_action = "请确认本次脚本允许联网并取得网络授权后重试。离线运行请移除凭据和网络请求。"
        elif code == "TOOL_INVALID_ARGUMENTS":
            if tool_name == 'scripts':
                next_action = ('请用 scripts(action="run", script_id=原脚本ID, credentials=["https://<目标系统地址>"])；'
                               'credentials 传非空系统 URL 或别名数组，勿传空串或明文。')
            else:
                next_action = (f'请修正参数后重试，例如 {tool_name}(command="python3 query.py", credential_ref="{ref_hint}")；'
                               '不要传入空串、明文密码或后台/PTY标志。')
        elif code in {"CREDENTIAL_NOT_AUTHORIZED", "CREDENTIAL_BINDING_INVALID", "CREDENTIAL_TASK_NOT_ACTIVE", "CREDENTIAL_CHANNEL_UNAVAILABLE"}:
            next_action = (
                '请回到原授权聊天/会话由本人发起调用，或先调用 request_credentials(operation="find", url="...") '
                "核实当前会话可用的凭据引用；禁止盲目原样重试。"
            )
        else:
            code = "CREDENTIAL_INPUT_UNAVAILABLE" if code not in {"TOOL_UNAVAILABLE"} else code
            next_action = (
                f'请先调用 request_credentials(operation="status", credential_ref="{ref_hint}") 核实状态，'
                "若已过期或撤销，请向本人重新发送凭据卡更新后再执行。"
            )
        return {
            "error_code": code,
            "failure_stage": _canonical_failure_stage(raw_stage, code, eff),
            "detail_stage": raw_stage,
            "effect_outcome": eff,
            "message": str(exc),
            "next_action": next_action,
        }

    typed_code = str(getattr(exc, "error_code", "") or getattr(exc, "code", "") or "").strip()
    if typed_code:
        raw_stage = str(getattr(exc, "stage", "") or default_stage)
        eff = str(getattr(exc, "effect_outcome", "") or effect_outcome)
        next_action = (
            '请回到原授权聊天/会话由本人发起调用，或先调用 request_credentials(operation="find", url="...") '
            "核实当前会话可用的凭据引用；禁止盲目原样重试。"
            if typed_code in {"CREDENTIAL_NOT_AUTHORIZED", "CREDENTIAL_BINDING_INVALID", "CREDENTIAL_TASK_NOT_ACTIVE"}
            else f'请先调用 request_credentials(operation="status", credential_ref="{ref_hint}") 查询状态；需要更新时请本人在原会话的安全凭据卡处理。'
        )
        return {
            "error_code": typed_code,
            "failure_stage": _canonical_failure_stage(raw_stage, typed_code, eff),
            "detail_stage": raw_stage,
            "effect_outcome": eff,
            "message": str(exc) or f"凭据不可用或未获授权（{typed_code}），未启动子进程。",
            "next_action": next_action,
        }

    fallback_code = "CREDENTIAL_NOT_AUTHORIZED" if default_stage == "authorization" and isinstance(exc, ValueError) else "CREDENTIAL_INPUT_UNAVAILABLE"
    return {
        "error_code": fallback_code,
        "failure_stage": _canonical_failure_stage(default_stage, fallback_code, effect_outcome),
        "detail_stage": default_stage,
        "effect_outcome": effect_outcome,
        "message": str(exc) or f"凭据准备失败（{type(exc).__name__}），未启动子进程。",
        "next_action": (
            f'请通过 request_credentials(operation="status", credential_ref="{ref_hint}") 核实凭据状态，不要原样盲目重试。'
        ),
    }


def build_credential_telemetry(
    *,
    request_id: str = "",
    call_id: str = "",
    credential_ref: str = "",
    effective_credential_ref: str = "",
    generation: int | None = None,
    access_scope: str = "",
    origin: str = "",
    redaction_sites: tuple[str, ...] = ("stream", "outcome", "log", "turn"),
    status_code: str = "OK",
    failure_stage: str = "",
    effect_outcome: str = "succeeded",
    fd_closed: bool = True,
    scratch_cleaned: bool = True,
    process_tree_reaped: bool = True,
    launch_id: str = "",
) -> dict[str, object]:
    """构造不含任何秘密值、宿主机文件路径或请求正文的 C6 结构化审计回执；launch_id 非空时绑定本次启动尝试。"""
    safe_origin = ""
    if origin:
        with contextlib.suppress(ValueError):
            safe_origin = credential_origin(origin)
    cleanup_confirmed = bool(fd_closed and scratch_cleaned and process_tree_reaped)
    receipt: dict[str, object] = {
        "credential_ref": credential_ref if is_valid_credential_ref(credential_ref) else "",
        "effective_credential_ref": (
            effective_credential_ref
            if is_valid_credential_ref(effective_credential_ref)
            else (credential_ref if is_valid_credential_ref(credential_ref) else "")
        ),
        "generation": int(generation) if isinstance(generation, int) and not isinstance(generation, bool) else 0,
        "access_scope": str(access_scope or ""),
        "origin": safe_origin,
        "redaction_sites": list(redaction_sites),
        "status_code": str(status_code or ""),
        "effect_outcome": str(effect_outcome or ""),
        "fd_closed": bool(fd_closed),
        "scratch_cleaned": bool(scratch_cleaned),
        "process_tree_reaped": bool(process_tree_reaped),
        "cleanup_confirmed": cleanup_confirmed,
    }
    if request_id:
        receipt["request_id"] = str(request_id)
    if call_id:
        receipt["call_id"] = str(call_id)
    if launch_id:
        receipt["launch_id"] = str(launch_id)
    if failure_stage:
        receipt["failure_stage"] = str(failure_stage)
    return receipt


__all__ = [
    "CREDENTIAL_FILES_ENV",
    "CREDENTIAL_FILE_ENV",
    "CREDENTIAL_REF_PATTERN",
    "LINUX_CHILD_CREDENTIAL_DIR",
    "LINUX_CHILD_CREDENTIAL_MOUNT",
    "ChildCredentialFile",
    "HostCredentialUse",
    "build_credential_telemetry",
    "classify_credential_exception",
    "credential_file_for_child",
    "credential_scratch_dir",
    "credential_scratch_parent",
    "credential_staging_root",
    "is_valid_credential_ref",
]
