"""固定脚本执行器，按本次授权运行当前定义并清理临时目录。"""
# LLM: 仅执行授权nofollow快照；debug可禁摘要但不绕过数据源、沙箱、超时或清理，不冒称内核隔离。
# 模块用途: 执行Owner脚本并脱敏回执，正式运行回写摘要，内存调试不改资产计数和修订。
from __future__ import annotations

import inspect
import json
import logging
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
from itertools import islice
from pathlib import Path

from ..assets.delivery_contracts import AssetDisabledError
from ..assets.descriptor import (
    access_target_requires_network,
    execution_definition_ref,
    output_contract_fields,
)
from ..assets.script_effects import (
    allows_external_effects,
    classify_started_failure,
    script_effects,
)
from ..assets.script_store import ScriptDrawerError, ScriptStore, prepare_script_drawer
from ..attempt.egress_broker import SandboxEgressPlan, plan_sandbox_egress
from ..attempt.sandbox import (
    AttemptExecutionSandbox,
    AttemptSandboxSpec,
    SandboxUnavailableError,
    gateway_bound_ports,
    system_read_roots_for_platform,
)
from ..common.cancellation import ToolCancelled, raise_if_cancelled
from ..common.credential_artifact_paths import (
    is_blocked_credential_debug_path,
    path_contains_credential_echo,
)
from ..common.log_redaction import (
    credential_echo_variants,
    read_redacted_output_window,
    redact_sensitive_output_text,
    redact_sensitive_value,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    ensure_private_dir,
    open_directory_beneath,
    private_directory,
    read_bytes_beneath,
    read_text_beneath,
    write_text_atomic_beneath,
)
from ..common.process_spawn import spawn_popen, spawn_run
from ..common.subprocess_admission import (
    SubprocessAdmissionTimeout,
    global_subprocess_admission,
    record_lease_process_exit,
)
from ..io.sqlite_scope import release_idle_scope_connections
from ..path_access_policy import (
    HostSandboxPaths,
    owner_home_containing,
    persona_process_protected_paths,
    real_path,
    resolve_access_path,
    resolve_protection_paths,
)
from ..plugin_sandbox import resolve_python_runtime_prefixes
from ..tooling._subprocess_env_scrub import scrub_subprocess_env
from ..tooling.host_output_redaction import HostOutputStreamRedactor
from ..tooling.process_launch_scope import ProcessLaunchScope
from ..tooling.write_boundary import SandboxWriteProtection, ordered_write_scope_roots
from ..user_space.managed_owner_generation import (
    ManagedOwnerGenerationError,
    foreground_admission_owner_key,
    require_managed_owner_generation,
)
from .datasource_runtime import (
    sdk_preload_bootstrap,
)
from .drawer_secret_guard import DrawerSecretGuard, quarantine_dir
from .models import ScriptExecutionResult, payload, safe_path
from .run_artifacts import (
    RunArtifactBatch,
    RunOutError,
    current_run_out_target,
    read_run_out_manifest,
)

# 原生工作流脚本标准输出与错误流保留的最大字节数。
MAX_OUTPUT_BYTES = 1024 * 1024
# 绑定宿主创建的暂存目录与原 owner 权限解析器；纯文件操作不读取权限。
_SCRIPT_STAGING_SCOPE = ContextVar('_SCRIPT_STAGING_SCOPE', default=None)

# 输入 v2 保留完整 stdin；大 JSON 不进入单个环境变量，避免 E2BIG。
SCRIPT_INPUT_INLINE_MAX_BYTES = 8192
SCRIPT_ENVIRONMENT_MAX_BYTES = 65536
# 原生工作流步骤回执保留的输出预览最大字符数。
PREVIEW_CHARS = 4096
_TIMING_FIELDS = ('configuration_load_ms', 'directory_discovery_ms', 'environment_setup_ms',
                  'process_start_ms', 'execution_ms')
_JSON_OUTPUT_TYPES = {
    'string': (str,), 'integer': (int,), 'number': (int, float),
    'boolean': (bool,), 'object': (dict,), 'array': (list,), 'null': (type(None),),
}
# 嵌套 shell 启动前拒绝的下一步：只给不放宽执行环境的恢复路径。
_NESTED_SHELL_NEXT_ACTION = (
    '本次范围约束需要系统沙箱，bash/sh 固化脚本无法由 Python 守卫执行，未启动子进程；恢复系统沙箱后端后重试，'
    '或把脚本改写为 python3 后在同一范围内运行；不要放宽执行环境或改用未受控 shell 绕过。'
)
_PYTHON_GUARD_CODE = """# LLM: Python守卫只作OS沙箱的补充，冻结路径与端口；用户代码执行前安装，不冒称内核隔离。
# 函数用途: 初始化脚本的文件metadata与网络出口检查。
def _init_guard():
    import errno, ipaddress, json, os, re, socket, stat, sys, threading, types
    from contextlib import contextmanager
    from operator import index
    from pathlib import Path
    from urllib.parse import unquote
    cfg = json.loads(os.environ.pop("MY_AGENT_SCRIPT_GUARD_JSON", "{}"))
    entrypoint = sys.argv.pop(1)
    sys.argv[0] = entrypoint
    read_roots = tuple(Path(p) for p in cfg.get("read_roots", ()))
    runtime_roots = tuple(Path(p) for p in cfg.get("runtime_read_roots", ()))
    write_roots = tuple(Path(p) for p in cfg.get("write_roots", ()))
    write_rules = tuple((Path(root), allowed) for root, allowed in cfg.get("write_scope_rules", ()))
    protected_paths = tuple(Path(p) for p in cfg.get("protected_write_paths", ()))
    write_patterns = tuple(re.compile(p, re.IGNORECASE) for p in cfg.get("protected_write_patterns", ()))
    directory_write_patterns = tuple(re.compile(p, re.IGNORECASE) for p in cfg.get("protected_directory_write_patterns", ()))
    directory_unlink_patterns = tuple(re.compile(p, re.IGNORECASE) for p in cfg.get("protected_directory_unlink_patterns", ()))
    denied_roots = tuple(Path(p) for p in cfg.get("denied_roots", ()))
    exclusive_roots = tuple(Path(p) for p in cfg.get("host_exclusive_paths", ()))
    owner_scope = Path(cfg["owner_scope_root"]) if cfg.get("owner_scope_root") else None
    exact_read_scope = cfg.get("read_scope_mode") == "exact"
    app_home = Path(cfg["agent_home_root"]) if owner_scope is not None else None
    protected_nodes = frozenset(tuple(part.casefold() for part in parent.parts)
        for root in (*protected_paths, *exclusive_roots) for parent in root.parents)
    allow_net = bool(cfg.get("network_access", False))
    denied_ports = {int(p) for p in cfg.get("denied_ports", ()) if int(p) > 0}
    block_subproc = bool(cfg.get("block_subprocess", False))
    cred_files_raw = [str(item) for item in (cfg.get("credential_read_files") or ()) if str(item or "")]
    if cfg.get("credential_read_file"):
        cred_files_raw.append(str(cfg["credential_read_file"]))
    _guard_tls = threading.local()
    fsdecode = os.fsdecode
    perm_err = PermissionError
    eacces = errno.EACCES
    w_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    # LLM: 纯路径层级比较，不读取文件系统或匹配字符串前缀。
    # 函数用途: 判断路径是否在明确的根目录内。
    def _under(target, roots):
        return any(target == r or r in target.parents for r in roots)

    # LLM: 绝对保护沿宿主路径门的大小写口径，普通允许/禁止根仍使用原路径层级规则。
    # 函数用途: 拒绝保护子树的大小写别名，不把其祖先的业务文件一起拒绝。
    def _protected(target, roots):
        parts = tuple(part.casefold() for part in target.parts)
        return any(parts[:len(root.parts)] == tuple(part.casefold() for part in root.parts) for root in roots)

    # 冻结owner墙的app home身份在用户代码前取得；宿主解释器根只有严格位于app home内才参与豁免，宽根不能开放控制面。
    home_identity, home_nodes = None, {}
    if app_home is not None:
        home_info = os.stat(app_home)
        home_identity = (home_info.st_dev, home_info.st_ino)
    owner_visible = (owner_scope, app_home / "shared") if app_home is not None else ()
    home_runtime_roots = tuple(root for root in runtime_roots if app_home is not None and app_home in root.parents)

    # LLM: 规范拼写沿宿主大小写口径比较；firmlink、大小写等不经symlink的别名逐层比对目录身份，只缓存元数据事实不读内容。
    # 函数用途: 返回已解析目标相对规范app home的各段，不在app home内时返回None。
    def _app_home_parts(target):
        if _protected(target, (app_home,)):
            return target.parts[len(app_home.parts):]
        for index in range(len(target.parts), 0, -1):
            node = str(Path(*target.parts[:index]))
            if node not in home_nodes:
                previous = getattr(_guard_tls, "active", False)
                _guard_tls.active = True
                try:
                    info = os.lstat(node)
                    home_nodes[node] = (info.st_dev, info.st_ino) == home_identity
                except OSError:
                    home_nodes[node] = False
                finally:
                    _guard_tls.active = previous
            if home_nodes[node]:
                return target.parts[index:]
        return None

    # LLM: 沿PathAccessPolicy._owner_scope_decision：app home内只放本owner与shared，owners下其余子树恒拒，其它数据/控制路径
    #   仅由宿主计算的解释器运行根豁免；app home外保持原行为，正向授权根不是全局白名单，也不能越过本墙。
    # 函数用途: 判断已解析目标是否越过冻结owner读取边界，未冻结owner墙时不拒绝。
    def _owner_denied(target):
        parts = _app_home_parts(target) if owner_scope is not None else None
        if parts is None:
            return False
        canonical = app_home.joinpath(*parts)
        return not _under(canonical, owner_visible) and (
            _protected(canonical, (app_home / "owners",)) or not _under(canonical, home_runtime_roots))

    # 隐藏来源与越过owner墙的正根都不能进入metadata祖先豁免，nofollow链也不能直接打开它们；合法根的祖先只给metadata。
    read_ancestors = frozenset(parent for root in (*read_roots, *runtime_roots, *write_roots) if not _owner_denied(root)
        for parent in root.parents
        if not _protected(parent, exclusive_roots)
        and not any(_under(parent, (private,)) and not _under(root, (private,)) for private in denied_roots))

    # LLM: 原生OS路径不展开波浪号；仅内部解析暂时绕过metadata包装，用户PathLike先在TLS豁免之外转换。
    # 函数用途: 无递归地得到读取或写入操作的真实目标。
    def _resolve(raw):
        raw = fsdecode(raw)
        previous = getattr(_guard_tls, "active", False)
        _guard_tls.active = True
        try:
            return Path(raw).resolve(strict=False)
        finally:
            _guard_tls.active = previous

    cred_file_paths = (
        frozenset(p for raw_item in cred_files_raw for p in (Path(raw_item), _resolve(raw_item)))
        if cred_files_raw
        else frozenset()
    )

    def _is_cred_file(target, raw):
        if not cred_file_paths:
            return False
        try:
            raw_path = Path(fsdecode(raw))
        except Exception:
            raw_path = None
        return target in cred_file_paths or (raw_path is not None and raw_path in cred_file_paths)

    # LLM: 已解析的路径只消费冻结根，不重复跟随lstat允许观察的symlink叶节点；宿主专有来源最先拒，owner墙先于正根附加授权。
    # 函数用途: 执行私有读取限制的路径裁决。
    def _check_read_target(target, raw):
        if _is_cred_file(target, raw):
            return
        if _protected(target, exclusive_roots) or _owner_denied(target):
            raise perm_err(eacces, "Permission denied", str(raw))
        if _under(target, denied_roots) and not _under(target, (*read_roots, *runtime_roots)):
            raise perm_err(eacces, "Permission denied", str(raw))
        if exact_read_scope and not _under(target, (*read_roots, *runtime_roots)):
            raise perm_err(eacces, "script exact read scope denied", str(raw))

    # LLM: 文件内容读取沿用真实目标边界，不能由符号链接逃出获准根。
    # 函数用途: 检查一次普通文件读取。
    def _check_read(raw):
        _check_read_target(_resolve(raw), raw)

    # LLM: 先拒绝绝对路径、祖先及原宿主记录/目录投影，再消费ordered规则；目录unlink与创建分责，不误拦同名普通文件。
    # 函数用途: 让Python回退同样保住冻结范围与任务保护，最具体规则生效且同层deny胜。
    def _check_write(raw, *, directory=False, unlink=False):
        target = _resolve(raw)
        if _is_cred_file(target, raw):
            raise perm_err(eacces, "Permission denied", str(raw))
        if (_protected(target, (*protected_paths, *exclusive_roots))
                or tuple(part.casefold() for part in target.parts) in protected_nodes
                or any(pattern.search(str(target)) for pattern in write_patterns)):
            raise perm_err(eacces, "Permission denied", str(raw))
        if directory_write_patterns or unlink and directory_unlink_patterns:
            previous = getattr(_guard_tls, "active", False)
            _guard_tls.active = True
            try:
                directory = directory or target.is_dir()
            finally:
                _guard_tls.active = previous
            if directory and any(pattern.search(str(target)) for pattern in
                    (*directory_write_patterns, *(directory_unlink_patterns if unlink else ()))):
                raise perm_err(eacces, "Permission denied", str(raw))
        for root, allowed in reversed(write_rules):
            if _under(target, (root,)):
                if allowed:
                    return
                break
        raise perm_err(eacces, "Permission denied", str(raw))

    # LLM: 仅从内核FD路径表还原dir_fd真实目录；未知或非整数FD一律拒绝，不信任调用方传入的相对父目录。
    # 函数用途: 将dir_fd还原成绝对目录路径以供沙箱边界核验。
    def _fd_path(dir_fd):
        if type(dir_fd) is not int or dir_fd < 0:
            raise perm_err(eacces, "script dir_fd access denied")
        previous = getattr(_guard_tls, "active", False)
        _guard_tls.active = True
        try:
            if Path("/proc/self/fd").is_dir():
                return Path(os.readlink(f"/proc/self/fd/{dir_fd}"))
            import fcntl
            raw = fcntl.fcntl(dir_fd, getattr(fcntl, "F_GETPATH", 50), bytes(1024)).split(bytes([0]), 1)[0]
            if raw:
                return Path(fsdecode(raw))
        except Exception:
            pass
        finally:
            _guard_tls.active = previous
        raise perm_err(eacces, "script dir_fd access denied")

    # LLM: dir_fd和文件FD还原真实目标；目录创建与unlink标志来自审计事件，不从脚本参数自报保护豁免。
    # 函数用途: 将路径或文件描述符修改交给同一个写门并保留目录操作语义。
    def _check_mutation(path, dir_fd=None, *, directory=False, unlink=False):
        if type(path) is int:
            _check_write(str(_fd_path(path)), directory=directory, unlink=unlink)
            return
        text = fsdecode(path)
        if dir_fd not in (None, -1, getattr(os, "AT_FDCWD", -100)) and not Path(text).is_absolute():
            text = str(_fd_path(dir_fd) / text)
        _check_write(text, directory=directory, unlink=unlink)

    # LLM: metadata仅豁免必需祖先或既有FD；dir_fd先还原真实父路径，lstat保留symlink/..顺序，末尾斜杠和点必须跟随目标。
    # 函数用途: 阻断私有文件存在性、权限和属性探测，保留合法路径解析与nofollow目录链。
    def _check_stat(path, dir_fd=None, *, follow_symlinks=True):
        if dir_fd is not None and type(dir_fd) is not int:
            raise perm_err(eacces, "script dir_fd access denied")
        follow_symlinks = bool(follow_symlinks)
        if getattr(_guard_tls, "active", False) or type(path) is int:
            return
        text = fsdecode(path)
        _guard_tls.active = True
        try:
            if dir_fd is not None and dir_fd != getattr(os, "AT_FDCWD", None) and not Path(text).is_absolute():
                text = str(_fd_path(dir_fd) / text)
            lexical = Path(text).absolute()
            follow_leaf = follow_symlinks or text.endswith((os.sep, os.sep + '.', os.sep + '..')) or lexical.name == '..'
            target = _resolve(text) if follow_leaf else _resolve(lexical.parent) / lexical.name
            if target not in read_ancestors:
                _check_read_target(target, path)
        finally:
            _guard_tls.active = False

    original_stat, original_lstat, original_access, original_open = os.stat, os.lstat, os.access, os.open
    original_close = os.close
    linux_without_proc = sys.platform == "linux" and not os.path.isdir("/proc/self/fd")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory_flags = getattr(os, "O_DIRECTORY", 0) | nofollow
    readonly_flags = directory_flags | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    directory_fds = {}

    def _native_open(path, flags, mode=0o777, *, dir_fd=None):
        previous = getattr(_guard_tls, "active", False)
        _guard_tls.active = True
        try:
            return original_open(path, flags, mode, dir_fd=dir_fd)
        finally:
            _guard_tls.active = previous

    def _directory_identity(info):
        return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None

    def _remember_directory(fd, path, flags):
        if not linux_without_proc:
            return
        directory_fds.pop(fd, None)
        if flags & directory_flags != directory_flags or flags & ~readonly_flags:
            return
        path = Path(os.path.abspath(path))
        try:
            if _resolve(path) == path:
                identity = _directory_identity(os.fstat(fd))
                if identity and identity == _directory_identity(original_lstat(path)):
                    directory_fds[fd] = (path, identity)
        except (OSError, RuntimeError, ValueError):
            # 原绝对打开仍有效，但不能据此签发相对读能力。
            pass

    def _guarded_close(fd):
        fd = index(fd)
        directory_fds.pop(fd, None)
        return original_close(fd)

    def _named_directory(path):
        descriptor = _native_open(path.anchor, directory_flags)
        try:
            for part in path.parts[1:]:
                child = _native_open(part, directory_flags, dir_fd=descriptor)
                parent, descriptor = descriptor, child
                original_close(parent)
            return descriptor
        except BaseException:
            original_close(descriptor)
            raise

    def _uses_relative_fd(path, dir_fd):
        return (linux_without_proc and not getattr(_guard_tls, "active", False)
                and type(dir_fd) is int and dir_fd >= 0 and not os.path.isabs(path))

    @contextmanager
    def _relative_read_parent(raw, dir_fd):
        name = fsdecode(raw)
        proof = directory_fds.get(dir_fd)
        if not proof or name in ("", ".", "..") or os.sep in name:
            raise perm_err(eacces, "script dir_fd access denied")
        path, expected = proof
        # 只对守卫自己核准打开的目录补证，实际读使用重新逐段打开的同名句柄。
        descriptor = _named_directory(path)
        try:
            if (_directory_identity(os.fstat(descriptor)) != expected
                    or _directory_identity(os.fstat(dir_fd)) != expected):
                raise perm_err(eacces, "script dir_fd access denied")
            yield path / name, descriptor
            verified = _named_directory(path)
            try:
                if _directory_identity(os.fstat(verified)) != expected:
                    raise perm_err(eacces, "script dir_fd access denied")
            finally:
                original_close(verified)
        finally:
            original_close(descriptor)

    def _check_open_path(path, flags):
        if flags & w_flags:
            _check_write(path)
        elif not ((flags & getattr(os, "O_DIRECTORY", 0)) and _resolve(path) in read_ancestors):
            _check_read(path)

    # LLM: 还原dir_fd相对路径；只读O_DIRECTORY允许沿read_ancestors逐层打开nofollow目录句柄，其余读写仍按冻结根裁决。
    # 函数用途: 包装os.open以支持SDK严格nofollow目录链并阻断dir_fd越界打开。
    def _guarded_open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None and type(dir_fd) is not int:
            raise perm_err(eacces, "script dir_fd access denied")
        raw = os.fspath(path)
        flags, mode = int(flags), int(mode)
        if getattr(_guard_tls, "active", False):
            return _native_open(raw, flags, mode, dir_fd=dir_fd)
        if _uses_relative_fd(raw, dir_fd) and flags & nofollow and not flags & ~readonly_flags:
            descriptor = None
            try:
                with _relative_read_parent(raw, dir_fd) as (absolute, parent):
                    _check_open_path(absolute, flags)
                    descriptor = _native_open(raw, flags, mode, dir_fd=parent)
                _remember_directory(descriptor, absolute, flags)
                return descriptor
            except BaseException:
                if descriptor is not None:
                    _guarded_close(descriptor)
                raise
        text = fsdecode(raw)
        if dir_fd is not None and dir_fd != getattr(os, "AT_FDCWD", None) and not Path(text).is_absolute():
            text = str(_fd_path(dir_fd) / text)
        _check_open_path(text, flags)
        descriptor = _native_open(raw, flags, mode, dir_fd=dir_fd)
        try:
            _remember_directory(descriptor, text, flags)
        except BaseException:
            _guarded_close(descriptor)
            raise
        return descriptor

    # LLM: PathLike只转换一次，传入内核的路径与验证路径相同；保留FD与不跟随叶链接语义。
    # 函数用途: 包装stat并保留原返回值和关键字参数。
    def _guarded_stat(path, *, dir_fd=None, follow_symlinks=True):
        raw = path if type(path) is int else os.fspath(path)
        follow_symlinks = bool(follow_symlinks)
        if not follow_symlinks and type(raw) is not int and _uses_relative_fd(raw, dir_fd):
            with _relative_read_parent(raw, dir_fd) as (absolute, parent):
                _check_stat(absolute, follow_symlinks=False)
                return original_stat(raw, dir_fd=parent, follow_symlinks=False)
        _check_stat(raw, dir_fd, follow_symlinks=follow_symlinks)
        return original_stat(raw, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    # LLM: 检查链接叶本身但不允许父目录链接绕进私有根；原始系统函数只收到同一份路径。
    # 函数用途: 包装lstat并拒绝dir_fd旁路。
    def _guarded_lstat(path, *, dir_fd=None):
        raw = path if type(path) is int else os.fspath(path)
        if type(raw) is not int and _uses_relative_fd(raw, dir_fd):
            return _guarded_stat(raw, dir_fd=dir_fd, follow_symlinks=False)
        _check_stat(raw, dir_fd, follow_symlinks=False)
        return original_lstat(raw, dir_fd=dir_fd)

    # LLM: 拒绝私有路径时抛PermissionError，合法路径原样返回布尔值，不伪造可达性。
    # 函数用途: 包装access的路径与关键字参数。
    def _guarded_access(path, mode, *, dir_fd=None, effective_ids=False, follow_symlinks=True):
        raw = path if type(path) is int else os.fspath(path)
        mode, effective_ids, follow_symlinks = int(mode), bool(effective_ids), bool(follow_symlinks)
        _check_stat(raw, dir_fd, follow_symlinks=follow_symlinks)
        return original_access(raw, mode, dir_fd=dir_fd, effective_ids=effective_ids, follow_symlinks=follow_symlinks)

    # LLM: 不发DNS查询；规范IPv4/IPv6、mapped与历史数值IPv4形式仍指向同一回环边界。
    # 函数用途: 判断一个目标主机名是否属于本机或回环地址。
    def _local_host(host):
        host = fsdecode(host).lower().rstrip('.')
        if host in ("", "0.0.0.0", "::", "::1", "localhost") or host.startswith(("127.", "::ffff:127.")):
            return True
        try:
            address = ipaddress.ip_address(host.split('%', 1)[0])
            mapped = getattr(address, "ipv4_mapped", None)
            return address.is_loopback or address.is_unspecified or bool(mapped and mapped.is_loopback)
        except ValueError:
            try:
                packed = socket.inet_aton(host)
                return packed[0] == 127 or packed == bytes(4)
            except OSError:
                return False

    # LLM: 先核网络总开关，再核宿主实际登记端口；非IP的AF_UNIX目标不从端口规则另行授权。
    # 函数用途: 在socket操作前拒绝禁网或本机Gateway连接。
    def _check_network(address):
        if not allow_net:
            raise perm_err("script network access denied")
        if not denied_ports or not isinstance(address, (tuple, list)) or len(address) < 2:
            return
        try:
            port = int(address[1])
        except (TypeError, ValueError):
            return
        if port in denied_ports and _local_host(address[0]):
            raise perm_err(f"script gateway port access denied: {port}")

    original_connect, original_connect_ex = socket.socket.connect, socket.socket.connect_ex
    original_sendto, original_create_connection = socket.socket.sendto, socket.create_connection

    # LLM: connect在进入原生方法前检查，不依赖原生方法是否发出审计事件。
    # 函数用途: 守住TCP或已连接UDP的目标地址。
    def _guarded_connect(client, address):
        _check_network(address)
        return original_connect(client, address)

    # LLM: connect_ex不能靠整数错误码旁路PermissionError，合法调用保留原整数结果。
    # 函数用途: 检查返回错误码形式的连接操作。
    def _guarded_connect_ex(client, address):
        _check_network(address)
        return original_connect_ex(client, address)

    # LLM: 同时支持sendto(data,address)与sendto(data,flags,address)，检查发生在原生发送之前。
    # 函数用途: 拒绝未连接UDP向禁用目标发包。
    def _guarded_sendto(client, data, *args, **kwargs):
        _check_network(args[-1] if args else kwargs.get("address"))
        return original_sendto(client, data, *args, **kwargs)

    # LLM: 高层入口先检查原始地址，后续解析得到的实际socket.connect仍再次检查。
    # 函数用途: 守住标准库便捷连接入口并保留所有可选参数。
    def _guarded_create_connection(address, *args, **kwargs):
        _check_network(address)
        return original_create_connection(address, *args, **kwargs)

    # LLM: 审计钩子沿原网络/子进程规则；修改操作先还原dir_fd或文件FD，不能用scratch同名路径穿过绝对保护。
    # 函数用途: 在低层文件修改与网络操作前执行真实目标边界检查。
    def _audit(event, args):
        if event in ("socket.connect", "socket.sendto"):
            _check_network(args[1])
        elif not allow_net and event in ("socket.bind", "socket.getaddrinfo"):
            raise perm_err("script network access denied")
        if block_subproc and event in (
            "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
            "os.fork", "os.forkpty", "os.spawn", "ctypes.dlopen", "gc.get_objects", "gc.get_referrers",
        ):
            raise perm_err(eacces, "Subprocess execution denied without inner OS sandbox")
        if event == "open":
            if getattr(_guard_tls, "active", False):
                return
            path_arg, mode, flags = args[0], args[1], args[2]
            if isinstance(path_arg, int):
                return
            is_w = bool(flags & w_flags) or any(c in str(mode or "") for c in ("w", "a", "+", "x"))
            (_check_write if is_w else _check_read)(path_arg)
        elif event in ("os.mkdir", "os.remove", "os.unlink", "os.rmdir", "os.chmod", "os.chown", "os.truncate", "os.utime"):
            fd_index = {"os.mkdir": 2, "os.remove": 1, "os.unlink": 1, "os.rmdir": 1,
                        "os.chmod": 2, "os.chown": 3, "os.utime": 3}.get(event)
            _check_mutation(args[0], args[fd_index] if fd_index is not None and len(args) > fd_index else None,
                            directory=event == "os.mkdir", unlink=event in ("os.remove", "os.unlink", "os.rmdir"))
        elif event in ("os.rename", "os.replace", "os.link"):
            _check_mutation(args[0], args[2] if len(args) > 2 else None, unlink=event != "os.link")
            _check_mutation(args[1], args[3] if len(args) > 3 else None, unlink=event != "os.link")
        elif event == "os.symlink":
            _check_write(args[0])
            _check_mutation(args[1], args[2] if len(args) > 2 else None)
        elif event in ("os.listdir", "os.scandir", "os.readlink"):
            if args and not getattr(_guard_tls, "active", False):
                _check_read(str(_fd_path(args[0])) if isinstance(args[0], int) else args[0])
        elif event == "sqlite3.connect":
            raw_db = str(args[0] or "") if args else ""
            if raw_db and raw_db != ":memory:" and not raw_db.startswith("file::memory:"):
                if raw_db.startswith("file:"):
                    db_path, _, query = raw_db[5:].partition("?")
                    if db_path and db_path != ":memory:" and "mode=memory" not in query:
                        (_check_read if "mode=ro" in query else _check_write)(unquote(db_path))
                else:
                    _check_write(raw_db)

    with open(entrypoint, "rb") as _f:
        code = compile(_f.read(), entrypoint, "exec")
    main_mod = types.ModuleType("__main__")
    main_mod.__file__ = entrypoint
    main_mod.__builtins__ = __builtins__
    sys.modules["__main__"] = main_mod
    for module in (os, sys.modules.get("posix")):
        if module is not None:
            module.stat, module.lstat, module.access, module.open = _guarded_stat, _guarded_lstat, _guarded_access, _guarded_open
            if linux_without_proc:
                module.close = _guarded_close
    # 能力集合也含可直接调用的原生别名；替换而非追加，保留能力探测但不遗留未守卫入口。
    replacements = ((original_stat, _guarded_stat), (original_lstat, _guarded_lstat), (original_access, _guarded_access), (original_open, _guarded_open))
    for name in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks", "supports_effective_ids"):
        functions = getattr(os, name, set())
        for original, guarded in replacements:
            if original in functions:
                functions.remove(original)
                functions.add(guarded)
    socket.socket.connect, socket.socket.connect_ex = _guarded_connect, _guarded_connect_ex
    socket.socket.sendto, socket.create_connection = _guarded_sendto, _guarded_create_connection
    sys.addaudithook(_audit)
    return code, main_mod.__dict__

_code, _main_globals = _init_guard()
del _init_guard
exec(_code, _main_globals)
"""


# LLM: 此异常只表示冻结代码为空或缺失，不把路径违规或坏描述符降级为旧格式。
# 类用途: 让缺失入口返回明确的可修复错误码。
class ScriptInputTransportError(ValueError):
    """旧 env-only 脚本须声明迁移协议，不静默改成默认空输入。"""

    def __init__(self, error_code):
        self.error_code = error_code
        super().__init__(error_code)


class _EntrypointMissing(ValueError):
    pass


class _HistorySnapshotMissing(ValueError):
    """保留回执里的异常类型名。凭据租约绑定的定义已变化，当前尝试不得启动。"""


class ScriptCredentialLease:
    """固化脚本单次运行的不可序列化宿主凭据租约；每次真实尝试独立校验权限与版本。"""

    def __init__(
        self,
        *,
        credential_ref: str,
        credential_use: object,
        authority_check=None,
        expected_definition_ref: str = "",
        declared_origins: tuple[str, ...] = (),
    ) -> None:
        self.credential_ref = str(credential_ref or "")
        self.credential_use = credential_use
        self.authority_check = authority_check
        self.expected_definition_ref = str(expected_definition_ref or "")
        self.declared_origins = tuple(str(o) for o in declared_origins if str(o))

    def __repr__(self) -> str:
        return "ScriptCredentialLease()"

    def __reduce__(self):
        raise TypeError("ScriptCredentialLease is non-serializable")

    # LLM: Q-04：已解出材料时按材料的有效引用与代次复核卡片（换卡后有效引用可能不同于请求引用）；解出材料之前只核调用权，
    #   卡片状态由取材料时在锁内核验。
    # 函数用途: 每次真实尝试前复核执行授权与凭据调用权，已有材料时连同卡片状态与代次，并核脚本定义未漂移。
    def verify_before_attempt(self, actual_definition_ref: str = "", material: object = None) -> None:
        if callable(self.authority_check):
            self.authority_check()
        verify_fn = getattr(self.credential_use, "verify_execution_current", None)
        if callable(verify_fn):
            if material is None:
                verify_fn()
            else:
                verify_fn(credential_ref=str(getattr(material, "credential_ref", "") or self.credential_ref),
                          expected_generation=int(getattr(material, "generation", 1)))
        if self.expected_definition_ref and actual_definition_ref and actual_definition_ref != self.expected_definition_ref:
            raise _HistorySnapshotMissing("script_definition_drift_during_credential_run")


def _sanitize_or_block_credential_run_out(
    folder: Path,
    cred_lease: ScriptCredentialLease | tuple[ScriptCredentialLease, ...],
    *,
    max_files: int = 64,
    max_bytes: int = 64 * 1024 * 1024,
) -> None:
    """先经有界清单核验数量与字节上限，再拦截调试/敏感路径组件并净化合法文本产物。"""
    run_out_dir = folder / "run_out"
    try:
        dir_stat = run_out_dir.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(dir_stat.st_mode) or not stat.S_ISDIR(dir_stat.st_mode):
        raise RunOutError(
            "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED",
            archive_phase="credential_artifact_gate",
            path_role="run_out_dir",
        )
    manifest = read_run_out_manifest(folder, max_files=max_files, max_bytes=max_bytes)
    if not manifest:
        return
    leases = cred_lease if isinstance(cred_lease, tuple) else (cred_lease,)
    redactions = tuple(
        tr for lease in leases if (tr := getattr(lease.credential_use, "turn_redaction", None)) is not None
    )
    for parts, _size in manifest:
        rel_parts = parts[1:]
        parent_parts = rel_parts[:-1]
        if parent_parts and is_blocked_credential_debug_path(parent_parts):
            raise RunOutError(
                "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_subdir",
            )
        if is_blocked_credential_debug_path(rel_parts):
            raise RunOutError(
                "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_file",
            )
        if path_contains_credential_echo(rel_parts, redactions):
            raise RunOutError(
                "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_name",
            )
    for parts, size in manifest:
        try:
            raw_bytes = read_bytes_beneath(folder, parts, max_bytes=size)
        except NoFollowPathError as exc:
            raise RunOutError(
                "SCRIPT_RUN_OUT_LINK_REJECTED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_file",
            ) from exc
        except ValueError as exc:
            raise RunOutError(
                "SCRIPT_RUN_OUT_LIMIT_EXCEEDED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_file",
            ) from exc
        except OSError as exc:
            raise RunOutError(
                "SCRIPT_RUN_OUT_HARVEST_FAILED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_file",
            ) from exc
        if raw_bytes is None or len(raw_bytes) != size:
            raise RunOutError(
                "SCRIPT_RUN_OUT_HARVEST_FAILED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_file",
            )
        if b"\x00" in raw_bytes:
            raise RunOutError(
                "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_binary",
            )
        try:
            text = raw_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise RunOutError(
                "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED",
                archive_phase="credential_artifact_gate",
                path_role="run_out_binary",
            ) from exc
        safe_text = text
        if redactions:
            for tr in redactions:
                safe_text = tr.public_text(safe_text)
        else:
            safe_text = str(redact_sensitive_value(text))
        if safe_text != text:
            write_text_atomic_beneath(folder, parts, safe_text, file_mode=0o600)


# LLM: 权威入口沿宿主workspace覆盖与nofollow；项目根只读代码，Owner仍为执行/权限根；缺失才读旧Owner格式。
# 函数用途: 取得脚本配置和冻结代码，返回目录仅供兼容调用方展示。
def load_script(owner_home, script_id, *, workspace_root=None):
    folder = safe_path(owner_home, 'scripts', script_id)
    try:
        asset = ScriptStore(owner_home, workspace_root=workspace_root, for_execution=True).get_script(script_id)
    except ValueError as exc:
        if str(exc) == '脚本代码文件缺失':
            raise _EntrypointMissing(str(exc)) from exc
        raise
    if asset is None:
        raw = read_text_beneath(owner_home, ('scripts', script_id, 'meta.json'))
        if raw is None:
            raise _EntrypointMissing('脚本不存在')
        data = json.loads(raw)
        safe_path(folder, data['entrypoint'])
        data['code'] = read_text_beneath(owner_home, ('scripts', script_id, data['entrypoint']))
    else:
        data = payload(asset)
    metadata = {**data.get('descriptor', {}), **data}
    if not metadata.get('code'):
        raise _EntrypointMissing('脚本入口为空或缺失')
    return folder, metadata


# LLM: 仅识别macOS外层Seatbelt已生效时嵌套sandbox_apply返回71的精确内核事实；其它错误一律按未就绪失败关闭。
# 函数用途: 判断当前进程是否已处于禁止再次sandbox_apply的外层macOS Seatbelt沙箱内。
@lru_cache(maxsize=1)
def _outer_seatbelt_active():
    if sys.platform != 'darwin':
        return False
    try:
        res = spawn_run([shutil.which('sandbox-exec') or '/usr/bin/sandbox-exec', '-p',
                         '(version 1)(allow default)(deny file-write* (literal "/dev/null"))', '/usr/bin/true'],
                        capture_output=True, timeout=5, check=False)
        return res.returncode == 71 and b'sandbox_apply: Operation not permitted' in (res.stderr or b'')
    except (OSError, subprocess.SubprocessError):
        return False


# LLM: 非strict且外层Seatbelt已锁死71时直接跳过内层sandbox_apply；其它情况必须先通过require_ready（未就绪直接抛SandboxUnavailableError失败关闭）。
# 函数用途: 决定是否需要再套一层子进程平台沙箱包装，或在需要包装时校验平台沙箱就绪。
def _can_apply_sandbox(sandbox: AttemptExecutionSandbox, *, strict: bool = False) -> bool:
    if not strict and _outer_seatbelt_active():
        return False
    sandbox.require_ready()
    return True


@contextmanager
def bind_script_staging_scope(stage, identity, *, resolve_network):
    """绑定本次真实暂存目录的原 owner 权限读取入口。"""
    token = _SCRIPT_STAGING_SCOPE.set((stage.absolute(), identity, resolve_network))
    try:
        yield
    finally:
        _SCRIPT_STAGING_SCOPE.reset(token)


def _resolve_staging_network_scope(owner_home, network_enabled, network_egress):
    binding = _SCRIPT_STAGING_SCOPE.get()
    if binding is None:
        return network_egress
    stage, identity, resolve_network = binding
    if owner_home != stage and owner_home.resolve() != stage.resolve():
        return network_egress
    reason = 'OWNER_PERMISSIONS_UNAVAILABLE'
    try:
        current = owner_home.stat(follow_symlinks=False)
    except OSError:
        current = None
    if network_enabled and current is not None and (current.st_dev, current.st_ino) == identity:
        effective, error = resolve_network(network_egress)
        if effective is not None:
            return effective
        reason = error or reason
    elif not network_enabled:
        reason = 'NETWORK_DISABLED'
    refusal = _network_sandbox_refusal(reason)
    refusal.next_action = '暂存脚本未启动；请由宿主核对本次验证与原 owner 的有效网络上界。'
    raise refusal


@contextmanager
def _credential_socket_directory():
    if sys.platform != "linux":
        with tempfile.TemporaryDirectory(prefix="cr-") as root:
            yield Path(root)
        return

    # bwrap 会重挂 /tmp；与出站代理共用选址，避免在持久用户临时区留下挂载点。
    from ..attempt.egress_broker import EgressUnavailable, _default_socket_root

    try:
        directory = _default_socket_root()
    except EgressUnavailable as exc:
        refusal = SandboxUnavailableError(f"SANDBOX_UNAVAILABLE: {exc.reason}")
        refusal.inner_code = exc.reason
        refusal.next_action = "脚本未启动。请恢复宿主 /dev/shm 或 XDG_RUNTIME_DIR 的写入权限后重试。"
        raise refusal from exc
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


def require_script_credential_network(enabled, access):
    if enabled and access:
        return
    from ..user_space.task_credential_storage import CredentialInputError

    reason = ('当前空间或上级权限已关闭网络' if not enabled else '本次运行或脚本访问范围未开放网络')
    raise CredentialInputError(
        'NETWORK_DISABLED', f'{reason}，无法使用卡片，脚本未启动。',
        stage='runtime_gate', effect_outcome='not_started',
    )


def _network_sandbox_refusal(reason):
    """只接受系统出站边界；外层 Seatbelt 的存在无法证明外层网络策略。"""
    refusal = SandboxUnavailableError(f'SANDBOX_UNAVAILABLE: {reason}')
    refusal.error_code = 'SANDBOX_UNAVAILABLE'
    refusal.inner_code, refusal.stage, refusal.effect_outcome = reason, 'sandbox_prepare', 'not_started'
    refusal.next_action = '本次网络策略需要系统隔离，脚本未启动；请恢复宿主沙箱或出站代理后重试。'
    return refusal


# LLM: 分类不授予资源或凭据，显式覆盖及空声明既有行为不变。
# 函数用途: 按共享目标type或旧kind推导网络开关。
def _network_access(metadata, override):
    if override is not None:
        if type(override) is not bool:
            raise ValueError('network_access必须是布尔值')
        return override
    targets = metadata.get('access_targets', ())
    return not targets or any(access_target_requires_network(target) for target in targets)


# LLM: 从宿主副本清洗凭据及旧run-out，仅添加引用占位符；HOME与TMPDIR指向本次冻结scratch，数据抽屉单独注入。
# 函数用途: 准备脚本输入和不携带宿主密钥的环境。
def _environment(metadata, folder, input_json, *, host_credential_env_names=frozenset(), work_context=None,
                 drawer_dir: Path | None = None):
    environment = scrub_subprocess_env(dict(os.environ), host_credential_env_names=host_credential_env_names)
    # 不继承另一运行或操作者环境伪造的工作上下文；只有本启动器可注入当前冻结值。
    for key in tuple(environment):
        if key.startswith(('MY_AGENT_SCRIPT_INPUT_', 'MY_AGENT_CREDENTIAL_RPC_')) or key in (
                'MY_AGENT_SCRIPT_WORK_CONTEXT_JSON', 'MY_AGENT_SCRIPT_WORK_CONTEXT_FILE', 'MY_AGENT_RUN_OUT',
                'MY_AGENT_SCRIPT_WATERMARK_JSON', 'MY_AGENT_SCRIPT_DATA_DIR',
                'MY_AGENT_DATA_SOURCES_JSON', 'MY_AGENT_DATASOURCE_RUNTIME_MANIFEST', 'MY_AGENT_DATASOURCE_RUNTIME_SECRET',
                'MY_AGENT_CREDENTIAL_FILE', 'MY_AGENT_CREDENTIAL_FILES'):
            environment.pop(key, None)
    environment.update(PYTHONIOENCODING='utf-8', PAGER='cat', GIT_PAGER='cat', HOME=str(folder), TMPDIR=str(folder))
    if drawer_dir is not None:
        environment['MY_AGENT_SCRIPT_DATA_DIR'] = str(drawer_dir)
    protocol = metadata.get('metadata', {}).get('script_input_protocol', 'script-input.v1')
    if protocol not in ('script-input.v1', 'script-input.v2'):
        raise ScriptInputTransportError('SCRIPT_INPUT_PROTOCOL_INVALID')
    environment['MY_AGENT_SCRIPT_INPUT_PROTOCOL'] = protocol
    if len(input_json.encode('utf-8')) <= SCRIPT_INPUT_INLINE_MAX_BYTES:
        environment.update(MY_AGENT_SCRIPT_INPUT_JSON=input_json, MY_AGENT_SCRIPT_INPUT_MODE='inline')
    else:
        if protocol != 'script-input.v2':
            raise ScriptInputTransportError('SCRIPT_INPUT_PROTOCOL_REQUIRED')
        # 本次授权 scratch 内的固定叶沿原 nofollow writer 发布，不扩大读取根。
        write_text_atomic_beneath(folder, ('input.json',), input_json, file_mode=0o600)
        environment.update(MY_AGENT_SCRIPT_INPUT_MODE='file', MY_AGENT_SCRIPT_INPUT_FILE=str(folder / 'input.json'))
    if work_context is not None:
        environment['MY_AGENT_SCRIPT_WORK_CONTEXT_JSON'] = json.dumps(work_context, ensure_ascii=False, allow_nan=False)
    watermark_payload = None
    if isinstance(work_context, dict) and 'watermark' in work_context:
        watermark_payload = work_context['watermark']
    elif isinstance(input_json, str):
        try:
            parsed_in = json.loads(input_json)
            if isinstance(parsed_in, dict) and isinstance(parsed_in.get('watermark'), dict):
                watermark_payload = parsed_in['watermark']
        except Exception:
            pass
    if watermark_payload is not None:
        environment['MY_AGENT_SCRIPT_WATERMARK_JSON'] = json.dumps(watermark_payload, ensure_ascii=False, allow_nan=False)
    for ref in metadata.get('credential_refs', ()):
        if ref.get('credential_id') and ref.get('target'):
            environment['CREDENTIAL_REF_' + ref['credential_id'].upper()] = ref['target']
    return environment


# LLM: 缓存按异常类型有界；每种异常周期内最多一条，不因异常文案变化导致周期任务刷屏。
# 函数用途: 为运行摘要诊断保存最近一次警告时间。
@lru_cache(maxsize=128)
def _summary_warning_clock(error_type):
    return [float('-inf')]


# LLM: 只给离开本次 run_script 的异常写入当次 launch_id（覆盖同一异常对象上旧尝试的值），不改类型、消息或因果链；
#   冻结异常对象拒绝写属性时保留原异常，不能让回执字段掩盖真实失败。
# 函数用途: 让启动前拒绝与执行期异常都带本次启动尝试的身份，供上层回执原样复制。
def _stamp_launch_id(exc: BaseException, launch_id: str) -> None:
    _stamp_attribute(exc, 'launch_id', launch_id)


# LLM: 只给离开 run_script 的异常附加回执事实；冻结异常对象拒绝写属性时保留原异常。
# 函数用途: 在异常对象上写入一个附加回执属性。
def _stamp_attribute(exc: BaseException, name: str, value: object) -> None:
    try:
        setattr(exc, name, value)
    except AttributeError:
        pass


# LLM: 取消已在途时拆除步骤的异常不能替换取消；只按阶段/路径角色/类型/errno 记一条脱敏前诊断（调用方统一脱敏），
#   由 run_script 附到同一 launch_id 的取消回执，回收事实仍由各步骤自己核实后写入 capture。
# 函数用途: 记录一次取消拆除期间的清理错误，供回执单独检查。
def _record_teardown_error(capture, stage, path_role, exc):
    capture.setdefault('teardown_errors', []).append({'stage': stage, 'path_role': path_role,
        'exception_type': type(exc).__name__, 'errno': getattr(exc, 'errno', None), 'message': str(exc)})


# LLM: 摘要失败不能覆盖执行事实；按签名兼容旧Store，正式Store走spool且不重试已进入的写操作。
# 函数用途: 尽力将成功、失败及超时累计到脚本摘要。
def _record_summary(owner_home, result):
    try:
        record = ScriptStore(owner_home).record_run_summary
        parameters = inspect.signature(record).parameters
        status = 'succeeded' if result.ok else 'timed_out' if result.error_code == 'SCRIPT_TIMEOUT' else 'failed'
        options = {'status': status, 'duration_ms': result.duration_ms}
        accepts_kwargs = any(p.kind == p.VAR_KEYWORD for p in parameters.values())
        if 'blocking' in parameters or accepts_kwargs:
            options['blocking'] = False
        if 'run_id' in parameters or accepts_kwargs:
            identity = [result.script_id, result.started_at, result.ended_at]
            options['run_id'] = sha256(json.dumps(identity).encode('utf-8')).hexdigest()
        if 'run_at' in parameters:
            options['run_at'] = datetime.fromtimestamp(result.ended_at, timezone.utc).isoformat()
        if 'last_error' in parameters or accepts_kwargs:
            options['last_error'] = redact_sensitive_value(result.error_code or result.stderr_preview[:200])
        record(result.script_id, **options)
    except Exception as exc:
        error_type = type(exc).__name__
        clock = _summary_warning_clock(error_type)
        now = time.monotonic()
        if now - clock[0] >= 60:
            clock[0] = now
            error = str(redact_sensitive_value(str(exc)))[:512]
            logging.getLogger(__name__).warning('script summary write failed error_type=%s error=%s',
                                               error_type, error, extra={'error_type': error_type, 'error': error})


def _script_group_gone(pid):
    """零信号只观察原组号；无权限与仍有成员都不能当作回收。"""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return None
    return False


def _terminate(process, *, birth=None, deadline=None):
    """在同一有界预算内使用原 Popen 和出生身份终止原进程树。"""
    from ..tooling.process_registry import (
        capture_owned_process_birth,
        serialize_cleanup_receipt,
        terminate_process_tree,
    )

    deadline = deadline if deadline is not None else time.monotonic() + 0.5
    # 自然退出时原 Popen 尚未回收，仍可按出生身份枚举原树。同组孤儿已退出不足以签发整树证明。
    if birth is None:
        birth = capture_owned_process_birth(process.pid) if process.returncode is None else ''
    receipt = terminate_process_tree(process.pid, process, expected_birth_token=birth,
                                     grace_seconds=0, deadline=deadline)
    return receipt.confirmed and receipt.tree_observation_complete is True, serialize_cleanup_receipt(receipt)


def _cleanup_process(process, *, birth=None, require_tree_coverage: bool = False, scope=None):
    """分别核实即时清理回执及准入承担的原组和已观察实例。"""
    deadline = time.monotonic() + 0.5
    group_only = not require_tree_coverage and os.name == 'posix' and process.returncode is not None
    facts = {'pid': process.pid, 'birth_token': birth or '', 'tree_observation_complete': False}
    tree_confirmed = False
    group_gone = None
    try:
        if group_only:
            # 组长已经回收，组号可能复用。只观察组是否存在，不能再用它发送终止信号。
            group_gone = _script_group_gone(process.pid)
            if group_gone is True:
                return {}
        else:
            tree_confirmed, termination = _terminate(process, birth=birth, deadline=deadline)
            if termination is not None:
                facts['termination'] = termination
                if scope is not None:
                    scope.retain_termination(termination)
                if scope is not None and scope.platform == 'darwin':
                    termination['observed_tree_snapshot_complete'] = termination.get('tree_observation_complete') is True
                    termination['observed_instances_confirmed'] = termination.get('confirmed') is True
                    termination.update(confirmed=False, tree_observation_complete=False)
                facts['tree_observation_complete'] = termination.get('tree_observation_complete') is True
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
            if os.name == 'posix':
                group_gone = _script_group_gone(process.pid)
                while group_gone is False and tree_confirmed and time.monotonic() < deadline:
                    time.sleep(min(0.005, max(0, deadline - time.monotonic())))
                    group_gone = _script_group_gone(process.pid)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        facts.update(exception_type=type(exc).__name__, errno=getattr(exc, 'errno', None),
                     message=str(exc))
    if scope is not None:
        scope.initial_exit = scope.observe_exit(lambda: group_gone, deadline=deadline)
        if tree_confirmed and scope.initial_exit.state == 'closed_empty' and 'exception_type' not in facts:
            return {}
        facts.update(admission_scope_state=scope.initial_exit.state, admission_scope_reason=scope.initial_exit.reason)
    elif ('exception_type' not in facts and process.returncode is not None
          and _script_exit_probe(process, facts, group_gone=group_gone)):
        return {}
    if group_only:
        facts.setdefault('message', '仍可观察到原组号' if group_gone is False else '无法核实原进程组退出')
        next_action = '核实原进程组及本次操作副作用；不要向已回收组长的组号发送终止信号'
    elif scope is not None and scope.platform == 'darwin':
        facts.setdefault('message', '原组或已观察实例尚未确认退出' if tree_confirmed
                         else '本次清理未能核实原组和已观察实例的退出结果')
        next_action = '核实原组及本次已观察的进程实例，并确认操作副作用后再决定是否重试'
    else:
        facts.setdefault('message', '原进程树仍有实例或原进程组退出未核实' if facts['tree_observation_complete']
                         else '未能完整枚举原进程树，无法核实所有后代退出')
        next_action = '核实原进程树退出（含已脱离原组的后代）及本次操作副作用，证据不足时不要原样重试'
    return {**facts, 'error_code': 'SCRIPT_CLEANUP_ERROR', 'leader_exited': process.returncode is not None,
            'group_cleanup_verified': False, 'group_gone': group_gone, 'effect_outcome': 'unknown',
            'next_action': next_action}


def _script_exit_probe(process, cleanup, *, group_gone=None, scope=None):
    """迟到回收沿同一个 Popen、原出生标识和覆盖证据观察，探针绝不发终止信号。"""
    from ..tooling.process_registry import _process_instance_terminated

    if scope is not None and (scope.process is not process or scope.generation[0] != process.pid):
        return False
    if process.returncode is None and process.poll() is None:
        return False
    if scope is not None:
        return scope.observe_exit(lambda: _script_group_gone(process.pid)).state == 'closed_empty'
    termination = cleanup.get('termination') or {}
    # 组消失、已知实例已退出和空的未决列表都不能补回缺失的原树覆盖。
    if termination.get('tree_observation_complete') is not True:
        return False
    unresolved = {item['pid']: item['birth_token'] for item in termination.get('unresolved_instances', ())}
    if any(pid != process.pid and pid not in unresolved for pid in termination.get('unresolved_pids', ())):
        return False
    if any(pid != process.pid and not _process_instance_terminated(pid, birth) for pid, birth in unresolved.items()):
        return False
    if os.name == 'posix':
        return (_script_group_gone(process.pid) if group_gone is None else group_gone) is True
    return True


def _record_script_lease_exit(lease, process, cleanup, *, scope=None):
    from ..tooling.process_registry import process_registry

    if process is None or cleanup == {} or (scope is not None and scope.initial_exit is not None
                                             and scope.initial_exit.state == 'closed_empty'):
        record_lease_process_exit(lease, process)
        return
    if cleanup is None:
        cleanup = {}
    # 未托管 CLI 也需要回收调用返回时仍存活的直接子进程。
    if process.returncode is None:
        try:
            process_registry.retain_child_reap(process)
        except RuntimeError as exc:
            cleanup['reap_registration_error'] = type(exc).__name__
    lease.exit_confirmed = False
    lease.exit_probe = lambda: _script_exit_probe(process, cleanup, scope=scope)


# 函数用途: 取脚本进程准入的 owner 公平份额键：用 run_script 记下的 owner 根，直接调用时退回脚本目录。
def _script_admission_owner_key(capture, folder) -> str:
    owner = capture.get('admission_owner') if isinstance(capture, dict) else None
    return str(owner or folder)


@contextmanager
def _checking_script_credential(index: int):
    """仅携带本次租约的序号，换卡后仍能定位请求中的目标，不把材料带出执行期。"""
    try:
        yield
    except Exception as exc:
        _stamp_attribute(exc, 'script_credential_index', index)
        raise


# LLM: Q-04：与 f22876f77 的携卡 shell 同一合同。排队等名额期间受管 owner 代次、执行授权、卡片状态与代次都可能变化；
#   名额内、启动之前按已解出材料再核一次。不通过就不启动：名额由 _execute 归还，凭据 FD 与 scratch 由 _prepare 关闭清理，
#   错误按原类型上抛，回执记未启动。
# 函数用途: 拿到名额后复核 owner 代次、脚本凭据和暂存脚本的出站计划。
def _recheck_before_launch(cred_leases: tuple[ScriptCredentialLease, ...], capture: dict) -> None:
    require_managed_owner_generation("native_script_launch")
    lease_materials = capture.get('cred_lease_materials')
    if lease_materials:
        for idx, (lease, mat) in enumerate(lease_materials):
            with _checking_script_credential(idx):
                lease.verify_before_attempt(capture.get('definition_ref', ''), mat)
    elif cred_leases:
        single_mat = capture.get('cred_material')
        for idx, lease in enumerate(cred_leases):
            with _checking_script_credential(idx):
                lease.verify_before_attempt(capture.get('definition_ref', ''), single_mat if idx == 0 else None)
    staging_network_check = capture.get('staging_network_check')
    if staging_network_check is not None:
        staging_network_check()
    if drawer_check := capture.get('drawer_check'):
        drawer_check()


# LLM: 原始失败及清理事实写入调用方持有的 capture，输出读取或关闭异常也不能丢失硬失败。
#   T7-03: spawn+轮询+进程组回收整段持有前台子进程准入名额（仅 Gateway 托管生效，CLI 立即放行且期限不变），
#   排队时间计入脚本期限；排队耗尽期限按未启动的 SCRIPT_TIMEOUT 交回，排队中取消照常抛 ToolCancelled（未启动）；
#   Darwin/Linux 按原组和已观察实例归还名额，凭据回执仍要求原清理证明。Q-04：拿到名额后、Popen 之前先跑 prelaunch_check。
# 函数用途: 真正启动脚本并返回退出码、输出及超时或输出超限标记。
def _execute(command, folder, environment, input_json, timeout, capture, *, cred_file=None, cred_redaction=None):
    # 连同数据源/守卫/继承环境与 argv 一起检查；不能截断环境或误报进程已启动。
    cred_files = list(capture.get('cred_files') or ()) if isinstance(capture, dict) else []
    if not cred_files:
        single = cred_file if cred_file is not None else (capture.get('cred_file') if isinstance(capture, dict) else None)
        if single is not None:
            cred_files = [single]
    cred_redaction = cred_redaction if cred_redaction is not None else (capture.get('cred_redaction') if isinstance(capture, dict) else None)
    size = sum(len((str(key) + '=' + str(value)).encode('utf-8')) + 1 for key, value in environment.items())
    size += sum(len(str(arg).encode('utf-8')) + 1 for arg in command)
    if size > SCRIPT_ENVIRONMENT_MAX_BYTES:
        raise ScriptInputTransportError('SCRIPT_ENVIRONMENT_LIMIT')
    spawn_cmd = command
    pass_fds: tuple[int, ...] = ()
    if cred_files:
        from ..attempt.sandbox import adopt_prebuilt_landlock_ruleset

        spawn_cmd, landlock_fds = adopt_prebuilt_landlock_ruleset(command) if isinstance(command, list) else (command, ())
        pass_fds = tuple(dict.fromkeys((*landlock_fds, *(int(cf.read_fd) for cf in cred_files))))
    from ..tooling.process_registry import capture_owned_process_birth, observe_owned_posix_root

    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stdin.write(input_json.encode('utf-8'))
        stdin.seek(0)
        raise_if_cancelled()
        admission_deadline = time.monotonic() + timeout
        try:
            with global_subprocess_admission().slot(
                owner_key=_script_admission_owner_key(capture, folder),
                kind='script',
                timeout_seconds=timeout,
                check_cancelled=raise_if_cancelled,
            ) as lease:
                process, cleanup, scope = None, None, None
                try:
                    run_timeout = timeout if lease.state != 'active' else max(0.0, admission_deadline - time.monotonic())
                    if lease.state == 'active' and timeout > 0 and run_timeout <= 0:
                        raise SubprocessAdmissionTimeout('Subprocess admission deadline exhausted before launch')
                    prelaunch_check = capture.get('prelaunch_check') if isinstance(capture, dict) else None
                    if prelaunch_check is not None:
                        prelaunch_check()
                    if cred_files:
                        # 50 个同账号脚本有 16 个持闲置库；准入后的凭据复核也会重借 runtime.db，应在这里还掉再等子进程。
                        release_idle_scope_connections()
                    launching = time.monotonic()
                    process = spawn_popen(
                        spawn_cmd,
                        cwd=folder,
                        env=environment,
                        stdin=stdin,
                        stdout=stdout,
                        stderr=stderr,
                        start_new_session=os.name == 'posix',
                        **({'pass_fds': pass_fds} if pass_fds else {}),
                    )
                    running = time.monotonic()
                    capture['started'] = True
                    capture['phase'] = 'started'
                    capture.setdefault('timings', dict.fromkeys(_TIMING_FIELDS, 0.0))['process_start_ms'] += (running - launching) * 1000
                    deadline, error = time.monotonic() + run_timeout, ''
                    birth, natural_exit = '', False
                    cancel_rpc = None
                    try:
                        if start_rpc := capture.pop('start_rpc', None):
                            cancel_rpc = start_rpc(process.pid)
                        birth = capture_owned_process_birth(process.pid)
                        # Linux 只绑定本次启动的精确 procfs 身份，弱文本指纹不能补建准入范围。
                        if os.name == 'posix' and (sys.platform == 'darwin'
                                or sys.platform == 'linux' and birth.startswith('proc:')):
                            scope = ProcessLaunchScope(process, birth)
                        while not (natural_exit := (
                                observe_owned_posix_root(process) is True if os.name == 'posix'
                                else process.poll() is not None)):
                            raise_if_cancelled()
                            if scope is not None:
                                scope.sample_live()
                            if os.fstat(stdout.fileno()).st_size + os.fstat(stderr.fileno()).st_size > MAX_OUTPUT_BYTES:
                                error = 'SCRIPT_OUTPUT_LIMIT'
                                break
                            if time.monotonic() >= deadline:
                                error = 'SCRIPT_TIMEOUT'
                                break
                            time.sleep(0.01)
                    finally:
                        if cancel_rpc is not None:
                            cancel_rpc()
                        capture['error_code'] = error
                        if os.name == 'nt' and natural_exit:
                            # Windows 普通直执行的原名额只承载 Popen。本次没有发树终止命令或观察作业对象。
                            cleanup = {}
                            capture['process_cleanup_observation'] = {
                                'leader_exited': True, 'tree_reaped': False, 'tree_coverage': 'unverified',
                                'code': 'SCRIPT_WINDOWS_PROCESS_TREE_UNOBSERVED',
                            }
                        else:
                            cleanup = _cleanup_process(process, birth=birth, require_tree_coverage=True, scope=scope)
                            darwin_scope = scope is not None and scope.platform == 'darwin'
                            capture['process_tree_reaped'] = not darwin_scope and cleanup == {}
                            if scope is not None and (darwin_scope or cleanup):
                                observation = scope.initial_exit
                                complete = cleanup.get('tree_observation_complete', False)
                                capture['process_cleanup_observation'] = {
                                    'leader_exited': process.returncode is not None,
                                    'tree_reaped': False,
                                    'tree_observation_complete': complete,
                                    'tree_coverage': 'verified' if complete else 'unverified',
                                    'containment_capability': scope.capability,
                                    'admission_scope_state': observation.state,
                                    'admission_scope_reason': observation.reason,
                                }
                        capture.update(cleanup_error=cleanup, exit_code=process.returncode)
                        capture['timings']['execution_ms'] += (time.monotonic() - running) * 1000
                finally:
                    _record_script_lease_exit(lease, process, cleanup, scope=scope)
        except SubprocessAdmissionTimeout as exc:
            # 排队等名额就耗尽了期限：进程没有启动，按未启动的超时交回（started 保持未置位）。
            capture['error_code'] = 'SCRIPT_TIMEOUT'
            return None, '', f'timeout waiting for subprocess admission ({exc})', 'SCRIPT_TIMEOUT', {}
        stdout_size = os.fstat(stdout.fileno()).st_size
        stderr_size = os.fstat(stderr.fileno()).st_size
        if stdout_size + stderr_size > MAX_OUTPUT_BYTES:
            error = error or 'SCRIPT_OUTPUT_LIMIT'
        capture['error_code'] = error
        secrets = ()
        if cred_redaction is not None:
            secrets = cred_redaction.snapshot.secret_values
            if max(stdout_size, stderr_size) > MAX_OUTPUT_BYTES:
                configured = set(secrets).difference(getattr(secrets, 'credential_values', ()))
                secrets = (*secrets, *credential_echo_variants(configured))

        def read_output(stream, size, *, limit=MAX_OUTPUT_BYTES, tail=False):
            raw = read_redacted_output_window(stream, size=size, limit=limit, tail=tail, secret_values=secrets)
            if cred_redaction is not None:
                redactor = HostOutputStreamRedactor(secret_values=cred_redaction.snapshot.secret_values)
                raw = redactor.feed(raw) + redactor.finish()
            return raw.decode('utf-8', 'replace')

        out = read_output(stdout, stdout_size)
        if stderr_size > MAX_OUTPUT_BYTES:
            # 首尾分别脱敏，避免中段被省略后拼出伪造的上下文。UTF-8 每个字符至多四字节。
            capture['stderr_head'] = read_output(stderr, stderr_size, limit=PREVIEW_CHARS * 4)
        err = read_output(stderr, stderr_size, tail=True)
        return process.returncode, out, err, error, cleanup


# LLM: 解析前限制 JSON 结构深度，忽略字符串中的括号；不依赖解释器不稳定的 C 栈上限。
# 函数用途: 拒绝过深的脚本输出，避免解析与序列化递归失控。
def _check_json_depth(text):
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            previously_escaped = escaped
            escaped = not escaped and char == '\\'
            quoted = previously_escaped or char != '"'
            continue
        if char == '"':
            quoted = True
            continue
        depth += int(char in '[{') - int(char in ']}')
        if depth > 128:
            raise ValueError('JSON 输出结构过深')


# LLM: 只接受JSON类型名，可空与字段存在性分开处理，不隐式增加必选字段。
# 函数用途: 校验输出声明并返回必选字段、可空字段和类型表。
def _output_contract_fields(contract):
    return output_contract_fields(contract)


# LLM: 只读已解析的输出和冻结合同；不改判错误码，只把"缺哪些键、实际有哪些键、怎么改"说清楚。
# 函数用途: 为输出合同错误生成可直接照做的说明（脚本步骤、直接运行脚本与工作流收尾共用）。
def output_contract_error_message(code, output, contract, *, subject='脚本 stdout 最后打印的 JSON 对象', stdout=''):
    expected, nullable, output_types = _output_contract_fields(contract)
    output = output if isinstance(output, dict) else {}
    produced = '、'.join(str(key)[:40] for key in list(output)[:12]) or '（空）'
    if code == 'SCRIPT_MISSING_OUTPUT_KEYS':
        missing = '、'.join([str(key)[:40] for key in expected if key not in output][:12])
        return (f'{code}: {subject}缺少 io_contract.outputs 声明的键 {missing}；实际产出的键: {produced}。'
                '改法：让它输出这些键，或把 io_contract.outputs 改成实际产出的键。')
    if code == 'SCRIPT_NULL_OUTPUT_VALUE':
        nulls = '、'.join([str(key)[:40] for key in expected if key in output and output[key] is None and key not in nullable][:12])
        return (f'{code}: {subject}里的 {nulls} 为 null，但 io_contract 没有声明可空；实际产出的键: {produced}。'
                '改法：输出实际值，或把这些键加入 io_contract.nullable_outputs。')
    if code == 'SCRIPT_OUTPUT_TYPE_MISMATCH':
        wrong = '；'.join(f'{key} 期望 {name}、实际 {type(output[key]).__name__}' for key, name in output_types.items()
                         if key in output and output[key] is not None and type(output[key]) not in _JSON_OUTPUT_TYPES[name])
        return f'{code}: {subject}的键类型与 io_contract.output_types 不符：{wrong[:400]}。改法：按声明类型输出，或修改 output_types。'
    if code == 'SCRIPT_INVALID_JSON':
        return (f'{code}: {subject}不是一个合法 JSON 对象（stdout 只能有最后一行 json.dumps({{...}})，不能混入其它文字）；'
                f'stdout 开头: {stdout[:80]!r}')
    return ''


# LLM: 正常与恢复输出共用严格校验；bool不是数字，显式nullable只豁免null值。
# 函数用途: 解析标准输出并核对字段存在性、非空和可选类型。
def parse_script_output(stdout, contract):
    try:
        _check_json_depth(stdout)
        output = payload(json.loads(stdout))
        if not isinstance(output, dict):
            return {}, 'SCRIPT_INVALID_JSON'
    except (ValueError, TypeError, RecursionError):
        return {}, 'SCRIPT_INVALID_JSON'
    expected, nullable, output_types = _output_contract_fields(contract)
    if any(key not in output for key in expected):
        return output, 'SCRIPT_MISSING_OUTPUT_KEYS'
    if any(output[key] is None and key not in nullable for key in expected):
        return output, 'SCRIPT_NULL_OUTPUT_VALUE'
    for key, name in output_types.items():
        if key not in output or output[key] is None and key in nullable:
            continue
        if type(output[key]) not in _JSON_OUTPUT_TYPES[name]:
            return output, 'SCRIPT_OUTPUT_TYPE_MISMATCH'
    return output, ''


def _parse_flexible_script_output(stdout: str, contract: dict):
    """固定脚本宽松输出解析：允许空输出（监控静默）或纯文本，仅在显式 v1 信封时解包投递意向。"""
    stripped = stdout.strip()
    if not stripped:
        return {}, (), ''
    try:
        _check_json_depth(stripped)
        value = json.loads(stripped)
    except (ValueError, TypeError, RecursionError):
        return {}, (), ''
    if isinstance(value, dict) and 'protocol_version' in value:
        return _parse_result_envelope(stripped, contract)
    if isinstance(value, dict):
        return payload(value), (), ''
    return {}, (), ''


def _apply_extra_credential_sandbox_rules(command: list[str], cred_files: list) -> list[str]:
    """当携带多个凭据 FD 时，为第 2..N 个只读 FD 补齐 macOS Seatbelt 规则或 Linux bwrap 挂载。"""
    if len(cred_files) <= 1 or not isinstance(command, list):
        return command
    if sys.platform == 'darwin':
        if len(command) >= 3 and command[1] == '-p' and isinstance(command[2], str):
            first_fd = getattr(cred_files[0], 'read_fd', None)
            extra_lines: list[str] = []
            for cf in cred_files[1:]:
                rfd = getattr(cf, 'read_fd', None)
                epath = str(getattr(cf, 'env_path', '') or '')
                if type(rfd) is not int or rfd < 3 or epath != f'/dev/fd/{rfd}':
                    raise SandboxUnavailableError('SANDBOX_UNAVAILABLE: CREDENTIAL_FD_SPEC_INVALID')
                lit = json.dumps(epath)
                extra_lines.append(f'(allow file-read* (literal {lit}))')
                extra_lines.append(f'(deny file-write* (literal {lit}))')
            extra_block = '\n'.join(extra_lines)
            profile = command[2]
            anchor = f'(deny file-write* (literal "/dev/fd/{first_fd}"))'
            if anchor in profile:
                profile = profile.replace(anchor, f'{anchor}\n{extra_block}', 1)
            else:
                profile = f'{profile}\n{extra_block}'
            return [command[0], command[1], profile, *command[3:]]
        return command
    if sys.platform.startswith('linux'):
        from ..user_space.task_credential_material import LINUX_CHILD_CREDENTIAL_DIR

        extra_mounts: list[str] = []
        for cf in cred_files[1:]:
            rfd = getattr(cf, 'read_fd', None)
            target = str(getattr(cf, 'child_mount', None) or getattr(cf, 'env_path', '') or '')
            if type(rfd) is not int or rfd < 3 or not target.startswith(f'{LINUX_CHILD_CREDENTIAL_DIR}/'):
                raise SandboxUnavailableError('SANDBOX_UNAVAILABLE: CREDENTIAL_FD_MOUNT_SPEC_INVALID')
            extra_mounts.extend(['--perms', '0600', '--ro-bind-data', str(rfd), target])
        for idx in range(len(command) - 1):
            if command[idx] == '--remount-ro' and command[idx + 1] == LINUX_CHILD_CREDENTIAL_DIR:
                return [*command[:idx], *extra_mounts, *command[idx:]]
    return command


def _normalized_runner_cred_entries(runner) -> tuple[tuple[str, ScriptCredentialLease], ...]:
    """统一归一多凭据 _credential_leases 与旧单凭据 _credential_lease。"""
    raw_multi = getattr(runner, '_credential_leases', None)
    if raw_multi:
        entries: list[tuple[str, ScriptCredentialLease]] = []
        for item in raw_multi:
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], ScriptCredentialLease):
                entries.append((str(item[0] or ''), item[1]))
            elif isinstance(item, ScriptCredentialLease):
                entries.append(('', item))
        return tuple(entries)
    single: ScriptCredentialLease | None = getattr(runner, '_credential_lease', None)
    if single is not None:
        return (('', single),)
    return ()
# LLM: 这里只核形状；人名是否在监控的通知名单里由宿主投递入口核对，脚本写手机号、邮箱也不会被拿去查人。
# 函数用途: 校验一条脚本消息自带的加急方式 urgent 和转告 notify（people 写监控名单里的称呼，不写就是全部）。
def _valid_intent_reach(intent) -> bool:
    from ..conversation.channels import URGENT_KINDS

    notify = intent.get('notify', {})
    if not isinstance(notify, dict) or set(notify) - {'people', 'urgent'}:
        return False
    names = notify.get('people', [])
    return (isinstance(names, list) and all(isinstance(name, str) and name.strip() for name in names)
            and all(isinstance(kinds, list) and all(kind in URGENT_KINDS for kind in kinds)
                    for kinds in (intent.get('urgent', []), notify.get('urgent', []))))


# LLM: 新控制字段仅在显式协议中解析；旧业务JSON即使含delivery_intents也原样保留；全批先验再有任何受理。
# 函数用途: 解开版本化结果，校验业务IO和不可变投递意向，不发送消息或登记成功。
def _parse_result_envelope(stdout, contract):
    try:
        _check_json_depth(stdout)
        value = json.loads(stdout)
    except (ValueError, TypeError, RecursionError):
        return {}, (), 'SCRIPT_INVALID_JSON'
    if not isinstance(value, dict) or 'protocol_version' not in value:
        output, error = parse_script_output(stdout, contract)
        return output, (), error
    if (value.get('protocol_version') != 'script-output.v1'
            or set(value) - {'protocol_version', 'result', 'delivery_intents'}
            or not isinstance(value.get('result'), dict)
            or not isinstance(value.get('delivery_intents', []), list)):
        return {}, (), 'SCRIPT_INVALID_JSON'
    output, error = parse_script_output(json.dumps(value['result'], allow_nan=False), contract)
    if error:
        return output, (), error
    intents = {}
    for intent in value.get('delivery_intents', []):
        if (not isinstance(intent, dict)
                or set(intent) - {'request_key', 'message', 'output_refs', 'status', 'urgent', 'notify'}
                or not isinstance(intent.get('request_key'), str) or not intent['request_key'].strip()
                or not isinstance(intent.get('message', ''), str) or intent.get('status', 'requested') != 'requested'
                or not isinstance(intent.get('output_refs', []), (list, tuple)) or not _valid_intent_reach(intent)):
            return output, (), 'SCRIPT_INVALID_JSON'
        refs = intent.get('output_refs', [])
        if any(not isinstance(ref, str) or not ref or Path(ref).is_absolute()
               or '..' in Path(ref).parts or '\\' in ref for ref in refs):
            return output, (), 'SCRIPT_INVALID_JSON'
        normalized = {'request_key': intent['request_key'], 'message': intent.get('message', ''),
                      'output_refs': list(dict.fromkeys(refs)), 'status': 'requested',
                      **{key: intent[key] for key in ('urgent', 'notify') if key in intent}}
        if intent['request_key'] in intents and intents[intent['request_key']] != normalized:
            return output, (), 'SCRIPT_INVALID_JSON'
        intents[intent['request_key']] = normalized
    return output, tuple(intents.values()), ''


# LLM: 共享前缀保留别名与realpath；runner跳过缺失目录，额外请求其原有解释器安装根。
# 函数用途: 选择venv或便携Python启动路径及只读根，不改沙箱策略。
def _interpreter_runtime(interpreter: str) -> tuple[str | None, tuple[Path, ...]]:
    if interpreter != 'python3':
        return shutil.which(interpreter, path=os.defpath), ()
    if not sys.executable:
        return None, ()
    resolved_exec = Path(sys.executable).expanduser().resolve(strict=False)
    prefix_dir = real_path(Path(sys.prefix).expanduser())
    roots = resolve_python_runtime_prefixes(executable=resolved_exec, strict=False)
    candidate = prefix_dir / 'bin' / Path(sys.executable).name
    executable = str(resolved_exec)
    if candidate.is_file() and not candidate.is_symlink():
        executable = str(candidate)
    elif candidate.is_symlink():
        target = Path(os.path.normpath(os.path.join(str(candidate.parent), os.readlink(candidate))))
        if any(target.is_relative_to(r) for r in roots):
            executable = str(candidate)
    return executable, roots


def _linux_python_loader_argv(argv, env, executable, runtime_roots):
    """空 proc 下用原沙箱已只读挂载的解释器库目录补足 ELF 查找。"""
    from sysconfig import get_config_var

    from ..tooling.sandbox import _bwrap_mount_limit, _effective_mount, _mount_snapshot

    limit = _bwrap_mount_limit(argv)
    mounts_argv = argv[:limit]
    if not any(mounts_argv[index:index + 2] == ['--dir', '/proc'] for index in range(limit - 1)):
        return argv
    env.pop('LD_LIBRARY_PATH', None)
    soname = get_config_var('INSTSONAME') or get_config_var('LDLIBRARY')
    if not isinstance(soname, str) or not soname.startswith('libpython') or '/' in soname or '.so' not in soname:
        return argv
    base = Path(sys.base_prefix).resolve(strict=False)
    if base not in runtime_roots or Path(executable).resolve(strict=False) != Path(sys.executable).resolve(strict=False):
        return argv
    mounts = _mount_snapshot(mounts_argv)

    def readonly(path):
        mount = _effective_mount(path, mounts)
        return mount is not None and not mount.alias and not mount.writable and mount.source == mount.target

    for candidate in (get_config_var('LIBDIR'), base / 'lib'):
        if not candidate or not Path(candidate).is_absolute():
            continue
        try:
            directory = Path(candidate).resolve(strict=True)
            library = (directory / soname).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if (not directory.is_relative_to(base) or any(char in str(directory) for char in ':;$')
                or not library.is_relative_to(directory) or not library.is_file()):
            continue
        if all(readonly(path) for path in (directory, directory / soname, library)) and not any(
            mount.target.is_relative_to(directory) and (mount.writable or mount.alias or mount.source != mount.target)
            for mount in mounts
        ):
            return [*mounts_argv, '--setenv', 'LD_LIBRARY_PATH', str(directory), *argv[limit:]]
    return argv


@lru_cache(maxsize=1)
def _sdk_native_read_files(executable: str) -> tuple[Path, ...]:
    """只在新鲜隔离解释器内预载可信SDK，冻结其实际原生依赖叶，绝不枚举长驻宿主插件。"""
    if sys.platform != 'darwin':
        return ()
    probe = sdk_preload_bootstrap() + '''
import agent_py_agent.agent.workflows.runtime_sdk
import ctypes,json,os
from pathlib import Path
dyld=ctypes.CDLL(None)
dyld._dyld_image_count.restype=ctypes.c_uint32
dyld._dyld_get_image_name.argtypes=[ctypes.c_uint32]
dyld._dyld_get_image_name.restype=ctypes.c_char_p
count=dyld._dyld_image_count()
if count>1024: raise RuntimeError('SDK_NATIVE_IMAGE_BUDGET_EXCEEDED')
paths=[]
for index in range(count):
    raw=dyld._dyld_get_image_name(index)
    if raw:
        path=Path(os.fsdecode(raw))
        if path.is_absolute() and path.is_file(): paths.append(str(path.resolve()))
body=json.dumps(list(dict.fromkeys(paths)))
if len(body)>65536: raise RuntimeError('SDK_NATIVE_PATH_BUDGET_EXCEEDED')
print(body)
'''
    result = spawn_run([executable, '-I', '-B', '-S', '-c', probe, str(Path(__file__).resolve().parents[3])],
        env={'PATH': os.defpath}, capture_output=True, timeout=10, check=False)
    if result.returncode or len(result.stdout) > 65536:
        summary = redact_sensitive_output_text(result.stderr.decode('utf-8', errors='replace'))[-512:]
        raise SandboxUnavailableError('SANDBOX_UNAVAILABLE: SDK_NATIVE_DEPENDENCIES_UNAVAILABLE '
            f'returncode={result.returncode} stdout_bytes={len(result.stdout)} stderr={summary}; '
            '脚本未启动，请核实隔离Python解释器可导入当前SDK，禁止扩大读取根后盲目重试')
    values = json.loads(result.stdout)
    if not isinstance(values, list) or any(not isinstance(value, str) or not Path(value).is_absolute()
                                          or not Path(value).is_file() for value in values):
        raise SandboxUnavailableError('SANDBOX_UNAVAILABLE: SDK_NATIVE_DEPENDENCIES_INVALID')
    # dyld返回规范镜像名，而load command可使用opt等软链接别名；仅补解析到已加载叶的原拼写，避免扩父目录。
    links = spawn_run(['/usr/bin/otool', '-L', *values], env={'PATH': os.defpath},
        capture_output=True, timeout=10, check=False)
    if links.returncode or len(links.stdout) > 262144:
        raise SandboxUnavailableError('SANDBOX_UNAVAILABLE: SDK_NATIVE_LINKS_UNAVAILABLE '
            f'returncode={links.returncode} stdout_bytes={len(links.stdout)}; '
            '脚本未启动，请核实otool可读取当前SDK的原生依赖文件，禁止扩大读取根后重试')
    loaded = set(values)
    aliases = []
    for line in links.stdout.decode('utf-8').splitlines():
        if not line.startswith('\t'):
            continue
        path = Path(line.strip().split(' (compatibility version', 1)[0])
        if path.is_absolute() and str(path.resolve(strict=False)) in loaded:
            aliases.append(path)
    return tuple(dict.fromkeys([*(Path(value) for value in values), *aliases]))


# LLM: 容器祖先不是私有目录；macOS的/home数据卷别名仍是宽根，拒绝home严格祖先，不授予读写。
# 函数用途: 判断一个候选是否是不能当作私有目录挂载的宽容器根。
def _is_broad_container_root(path: Path, home_dir: Path) -> bool:
    resolved = path.resolve(strict=False)
    home = home_dir.resolve(strict=False)
    return (len(resolved.parts) <= 2
        or resolved in {Path(p).resolve(strict=False) for p in ('/private/tmp', '/private/var', '/home')}
        or resolved == home.parent
        or resolved != home and home.is_relative_to(resolved))


# LLM: 保留Owner与明确my-agent私有根，但不把宽容器或位于Owner外部的workspace祖先变成拒写挂载。
# 函数用途: 从宿主Owner布局生成不会意外重挂整台宿主的私有根列表。
def _script_private_roots(owner: Path, workspace: Path | None) -> tuple[Path, ...]:
    owner = owner.resolve(strict=False)
    home = Path.home().resolve(strict=False)
    workspace = workspace.resolve(strict=False) if workspace is not None else None
    owners = next((p for p in owner.parents[:4] if p.name == 'owners'), None)
    candidates = (owner, owner.parent, owner.parent.parent, *((owners, owners.parent) if owners is not None else ()))
    return tuple(dict.fromkeys(root for root in candidates
        if not _is_broad_container_root(root, home)
        and (workspace is None or root == owner or (owners is not None and root.is_relative_to(owners.parent))
             or not workspace.is_relative_to(root))))


# LLM: 只冻结宿主给出的有效owner墙与规范app home；非空墙必须位于该app home的规范owner布局内，缺根、相对路径或
#   owners容器失败关闭；空墙保留直接runner与管理员原行为。
# 函数用途: 一次性归一化并校验脚本执行的owner读取边界。
def _owner_read_boundary(owner_scope_root, agent_home_root):
    home = Path(agent_home_root).expanduser() if agent_home_root is not None and str(agent_home_root).strip() else None
    if owner_scope_root is None or not str(owner_scope_root).strip():
        return None, real_path(home) if home is not None else None
    scope = Path(owner_scope_root).expanduser()
    if home is None or not scope.is_absolute() or not home.is_absolute():
        raise ValueError('owner读取边界需要宿主冻结的绝对owner墙与app home根')
    scope, home = real_path(scope), real_path(home)
    if owner_home_containing(scope, home) is None:
        raise ValueError('owner读取边界必须位于宿主app home的规范owner布局内')
    return scope, home


def _validate_exact_owner_roots(resolved_roots, owner_scope, app_home):
    """exact原生读根须先与owner墙相交；不能把宽正根交给子进程后只依赖Python拒绝。"""
    if owner_scope is None:
        return
    for target in resolved_roots:
        if app_home.is_relative_to(target) or (target.is_relative_to(app_home)
                and not any(target.is_relative_to(allowed) for allowed in (owner_scope, app_home / 'shared'))):
            raise ValueError('SCRIPT_EXACT_READ_ROOT_OWNER_DENIED: '
                f'root={target}; owner={owner_scope}; 脚本未启动，请移除跨owner、控制目录或覆盖app home的宽读取根，'
                '改为当前owner/shared或已授权外部业务的具体路径')


# LLM: 固化脚本仅接收 JSON；宿主必须在调用前完成 Owner、审批和工具权限检查。
# 类用途: 按 Owner 的脚本配置执行 Python、bash 或 sh，且不调用任何模型。
class ScriptRunner:
    RUN_OUT_MAX_FILES = 64
    RUN_OUT_MAX_BYTES = 64 * 1024 * 1024

    # LLM: 仅绑定宿主路径/owner墙/可选归档配额；None不注入目录或改变原执行链，不从业务输入授予权限。
    # 函数用途: 保存Owner、数据源workspace、绝对保护、普通拒写范围及冻结owner墙。
    def __init__(
        self,
        owner_home: str | Path,
        *,
        use_sandbox: bool = True,
        strict_sandbox: bool = False,
        extra_write_roots: tuple[str | Path, ...] = (),
        public_read_roots: tuple[str | Path, ...] = (),
        restrict_to_roots: bool = False,
        read_scope_mode: str = 'policy',
        workspace_root: str | Path | None = None,
        work_context=None,
        host_credential_env_names: frozenset[str] = frozenset(),
        host_exclusive_paths: tuple[str | Path, ...] = (),
        delivery_handler=None,
        write_protection: SandboxWriteProtection | None = None,
        host_path_protection: HostSandboxPaths | None = None,
        owner_scope_root: str | Path | None = None,
        agent_home_root: str | Path | None = None,
        run_out_quota: object = None,
        network_egress: dict[str, object] | None = None,
        network_enabled: bool = True,
    ):
        self.owner_home = Path(owner_home).absolute()
        # Layer 3：宿主下发的 owner 出站记录（owner_policy.owner_egress_record 形状）；None 不施加出站层，执行链不变。
        self.network_egress = dict(network_egress) if isinstance(network_egress, dict) else None
        # L1：宿主下发的 owner/父级网络总开关；False 时任何脚本声明或调用覆盖都只能断网运行。
        if type(network_enabled) is not bool:
            raise ValueError('network_enabled必须是布尔值')
        self.network_enabled = network_enabled
        self.owner_scope_root, self.agent_home_root = _owner_read_boundary(owner_scope_root, agent_home_root)
        self.scripts_root = self.owner_home / 'scripts'
        self.use_sandbox, self.strict_sandbox = use_sandbox, strict_sandbox
        protection = write_protection or SandboxWriteProtection()
        host = host_path_protection or HostSandboxPaths()
        # 七组声明共用一次父目录核对，仍由原解析器处理别名和中途换代，按原顺序分还各组。
        groups = tuple(tuple(Path(p).expanduser() for p in group) for group in (
            extra_write_roots, public_read_roots, host_exclusive_paths, protection.absolute_paths,
            protection.denied_roots, host.readonly, host.hidden))
        resolved = iter(resolve_protection_paths(tuple(p for group in groups for p in group)))
        (self.extra_write_roots, self.public_read_roots, self.host_exclusive_paths,
         absolute, denied, readonly, hidden) = (tuple(islice(resolved, len(group))) for group in groups)
        self.restrict_to_roots = bool(restrict_to_roots)
        if read_scope_mode not in ('policy', 'exact'):
            raise ValueError('SCRIPT_READ_SCOPE_MODE_INVALID: read_scope_mode 必须为 policy 或 exact')
        self.read_scope_mode = read_scope_mode
        if read_scope_mode == 'exact':
            _validate_exact_owner_roots((*self.public_read_roots, *self.extra_write_roots),
                                       self.owner_scope_root, self.agent_home_root)
        self.workspace_root = Path(workspace_root).absolute() if workspace_root is not None else None
        self.work_context = payload(work_context) if work_context is not None else None
        self.host_credential_env_names = frozenset(host_credential_env_names)
        self.delivery_handler = delivery_handler
        self.run_out_quota = run_out_quota
        self.write_protection = SandboxWriteProtection(absolute_paths=absolute, denied_roots=denied)
        self.host_path_protection = HostSandboxPaths(
            readonly=readonly, hidden=hidden,
            patterns=tuple(host.patterns), directory_write_patterns=tuple(host.directory_write_patterns),
            directory_unlink_patterns=tuple(host.directory_unlink_patterns))

    # LLM: 只消费构造期宿主冻结的workspace和scope；scratch由本次实际目录覆盖，身份不来自业务inputs。
    # 函数用途: 投影只读SDK工作上下文，无工作区时不伪造cwd作为工作区。
    def _work_context(self, folder):
        if self.workspace_root is None:
            if self.work_context is not None:
                raise ValueError('工作上下文缺少宿主workspace_root')
            return None
        workspace = real_path(self.workspace_root)
        context = payload(self.work_context or {})
        declared = context.get('workspace_root')
        if declared and str(declared) != str(self.workspace_root) and real_path(declared) != workspace:
            raise ValueError('工作上下文workspace_root与宿主不一致')
        scope = context.get('effective_path_scope', {
            'read_roots': [str(path) for path in dict.fromkeys((workspace, *self.public_read_roots, *self.extra_write_roots))],
            'write_roots': [str(path) for path in self.extra_write_roots]})
        if not isinstance(scope, dict) or set(scope) != {'read_roots', 'write_roots'}:
            raise ValueError('工作上下文路径范围无效')
        for roots in scope.values():
            if not isinstance(roots, (list, tuple)) or any(not isinstance(path, str) or not Path(path).is_absolute() for path in roots):
                raise ValueError('工作上下文路径范围必须为绝对路径列表')
        return {'schema_version': 'script-work-context.v1', 'workspace_root': str(workspace),
            'scratch_dir': str(real_path(folder)), 'run_id': context.get('run_id', ''),
            'task_id': context.get('task_id', ''), 'effective_path_scope': scope}

    # LLM: 仅消费本次IO声明的引用，并从原产物账核对ready/hash/归属；真实受理必须由宿主原投递入口返回operation引用。
    # 函数用途: 在正常退出且全批有效后交接请求，不把requested或上传完成伪装成sent。
    def _admit_delivery(self, intents, output, metadata, context, *, receipts=None):
        if not intents:
            return ()
        from ..artifacts.registry import resolve_artifact_record_report
        from ..conversation.channels import ChannelAttachment
        from ..delivery.attachment_content import verify_attachment_content

        if not context or not context.get('run_id') or not callable(self.delivery_handler):
            raise ValueError('投递意向缺少宿主原运行或投递入口')
        declared = set()
        for key in output_contract_fields(metadata.get('io_contract', {}))[0]:
            value = output.get(key)
            declared.update([value] if isinstance(value, str) else [item for item in value if isinstance(item, str)]
                            if isinstance(value, list) else [])
        checked = []
        for intent in intents:
            attachments = []
            for ref in intent['output_refs']:
                if ref not in declared:
                    raise ValueError('投递引用未在本次输出合同中声明')
                report = resolve_artifact_record_report(self.workspace_root, ref)
                row = report.record
                if report.errors or row is None or row.status != 'ready':
                    raise ValueError('投递引用未命中已登记ready产物')
                attachment = ChannelAttachment(row.artifact_id, row.path, Path(row.path).name,
                    row.kind, row.sha256, row.size_bytes, str(self.owner_home))
                verify_attachment_content(attachment)
                attachments.append(attachment)
            checked.append((intent, tuple(attachments)))
        receipts = receipts if receipts is not None else []
        for intent, attachments in checked:
            try:
                receipt = self.delivery_handler(run_id=context['run_id'], task_id=context.get('task_id', ''),
                    request_key=intent['request_key'], message=intent['message'], attachments=attachments,
                    **{key: intent[key] for key in ('urgent', 'notify') if key in intent})
            except ValueError:
                # 宿主入口带错误码的明确拒绝发生在持久受理前；此前已受理的条目由调用方按 receipts 判定。
                raise
            except BaseException as exc:
                # 受理途中的其它异常（I/O、取消等）说明不了这一条是否已受理。
                _stamp_attribute(exc, 'delivery_admission_unverified', True)
                raise
            if (not isinstance(receipt, dict) or not receipt.get('operation_ref')
                    or receipt.get('status') not in ('accepted', 'sent', 'unknown', 'partial', 'failed')):
                invalid = ValueError('宿主投递入口未返回原操作回执')
                _stamp_attribute(invalid, 'delivery_admission_unverified', True)
                raise invalid
            receipts.append(payload(receipt))
        return tuple(receipts)

    # 函数用途: 冻结代码、绑定连接，投影宿主及人格保护并清理本次临时目录。
    @contextmanager
    def _prepare(self, script_id, inputs, timeout_seconds, network_access, *, capture=None):
        import platform as _platform
        from contextlib import ExitStack

        network_egress = _resolve_staging_network_scope(self.owner_home, self.network_enabled, self.network_egress)
        capture = capture if capture is not None else {}
        if _SCRIPT_STAGING_SCOPE.get() is not None:
            def recheck_staging_network():
                current = _resolve_staging_network_scope(self.owner_home, self.network_enabled, self.network_egress)
                if current != network_egress:
                    refusal = _network_sandbox_refusal('OWNER_PERMISSIONS_CHANGED')
                    refusal.next_action = '原 owner 权限在等待期间变化，脚本未启动；请重新发起本次暂存验证。'
                    raise refusal

            capture['staging_network_check'] = recheck_staging_network
        cred_entries = _normalized_runner_cred_entries(self)
        cred_leases = tuple(lease for _target, lease in cred_entries)
        has_cred = bool(cred_leases)
        timings = capture.setdefault('timings', dict.fromkeys(_TIMING_FIELDS, 0.0))
        clock = time.monotonic()
        _, metadata = load_script(self.owner_home, script_id, workspace_root=self.workspace_root)
        capture['definition_ref'] = execution_definition_ref(metadata, kind='script')
        if has_cred:
            for idx, lease in enumerate(cred_leases):
                with _checking_script_credential(idx):
                    lease.verify_before_attempt(capture['definition_ref'])
            # 准备沙箱和等待进程名额期间无需占用工具领取、执行权复核留下的连接。
            release_idle_scope_connections()
            if not self.use_sandbox or os.name != 'posix' or sys.platform not in ('darwin', 'linux'):
                raise SandboxUnavailableError('SANDBOX_UNAVAILABLE: SCRIPT_CREDENTIAL_SANDBOX_REQUIRED')
            if sys.platform == 'linux':
                from ..tooling.sandbox import require_bwrap_credential_support

                require_bwrap_credential_support()
        output_contract_fields(metadata.get('io_contract', {}))
        if metadata.get('enabled', True) is False:
            raise AssetDisabledError('script', script_id, scope_layer=metadata.get('scope_layer', 'owner'))
        interpreter = metadata.get('interpreter', 'python3')
        if interpreter not in ('python3', 'bash', 'sh'):
            raise ValueError('仅支持 python3、bash、sh')
        executable, runtime_read_roots = _interpreter_runtime(interpreter)
        if not executable:
            raise ValueError('解释器不可用')
        declared_timeout = float(metadata.get('timeout_seconds') or 30)
        timeout = (
            declared_timeout
            if timeout_seconds is None
            else (min(declared_timeout, float(timeout_seconds)) if self.restrict_to_roots else float(timeout_seconds))
        )
        if not math.isfinite(timeout) or not 0 < timeout <= 3600:
            raise ValueError('脚本超时必须为 (0, 3600] 秒')
        offline_test = capture.get('offline_test') is True
        # 离线试跑仍拒绝绑定旧数据源的定义，不读取数据源存储。
        if offline_test and (has_cred or metadata.get('data_sources')
                             or (metadata.get('access_contract') or {}).get('data_sources')):
            raise ValueError('离线试跑不支持凭据和数据源，未启动。请将计算逻辑拆成独立脚本，用 inputs 传测试数据。')
        extra_writes = () if offline_test else self.extra_write_roots
        input_json = json.dumps(payload(inputs), ensure_ascii=False, allow_nan=False)
        timings['configuration_load_ms'] += (time.monotonic() - clock) * 1000
        clock = time.monotonic()
        root = self.owner_home / 'tmp' / 'script_exec'
        # tmp 是命令写得到的：暂存目录用随机名建在先打开的文件夹里，也只从那里删。上级中途被换成链接时，
        # 链接那头没有这个随机名，后面按路径的读取只会找不到。没有目录句柄的平台照旧按路径。
        scratch = ExitStack()
        root_fd = scratch.enter_context(private_directory(root, ensure_private_dir))
        staging_root = root / f'{script_id}_{uuid.uuid4().hex[:16]}'
        staging_name = staging_root if root_fd is None else staging_root.name
        try:
            os.mkdir(staging_name, 0o700, dir_fd=root_fd)
        except BaseException:
            scratch.close()
            raise
        folder = staging_root
        capture['scratch_folder'] = folder
        cred_stack = ExitStack()
        rpc_socket = None
        cred_files: list = []
        cancelling: ToolCancelled | None = None
        # 出站规划持有路由租约：脚本进程组由 _execute 回收后，在本上下文退出时释放。
        egress: SandboxEgressPlan | None = None
        try:
            drawer_dir, drawer_check = prepare_script_drawer(
                staging_root if offline_test else self.owner_home, script_id, cred_stack)
            capture['drawer_dir'] = drawer_dir
            capture['drawer_check'] = drawer_check
            capture['scratch_folder'] = folder
            entrypoint = safe_path(folder, metadata.get('entrypoint', 'main.py'))
            write_text_atomic_beneath(self.owner_home, (*folder.relative_to(self.owner_home).parts, entrypoint.name),
                                      metadata['code'], file_mode=0o700)
            access = not offline_test and _network_access(metadata, network_access)
            if has_cred:
                require_script_credential_network(self.network_enabled, access)
            requested_network = access and self.network_enabled
            egress = plan_sandbox_egress(network_egress, network_access=requested_network)
            net_allowed = egress.network_access
            if egress.fact:
                capture['egress'] = egress.fact
            capture['network_access'] = net_allowed
            if requested_network and not net_allowed:
                raise _network_sandbox_refusal(egress.fact.partition(':')[2])
            denied_ports = gateway_bound_ports()
            context = self._work_context(folder)
            if offline_test and context is not None:
                context['effective_path_scope'] = {**context['effective_path_scope'], 'write_roots': []}
            target = current_run_out_target(self.owner_home) if self.run_out_quota is not None and not offline_test else None
            if target is not None:
                try:
                    descriptor = open_directory_beneath(folder, ('run_out',), create=True, require_dir_fd=True)
                except OSError as exc:
                    raise RunOutError('SCRIPT_RUN_OUT_HARVEST_FAILED', archive_phase='run_out_prepare',
                                      path_role='run_out_dir') from exc
                os.close(descriptor)
                capture['run_out_target'] = target
                if context is not None:
                    context['run_out_dir'] = str(folder / 'run_out')
            capture['work_context'] = context
            env = _environment(metadata, folder, input_json,
                host_credential_env_names=self.host_credential_env_names, work_context=context,
                drawer_dir=drawer_dir)
            if not net_allowed:
                env['MY_AGENT_CREDENTIAL_RPC_NETWORK_DISABLED'] = '1'
            if target is not None:
                env['MY_AGENT_RUN_OUT'] = str(folder / 'run_out')
            sdk_root = resolve_access_path(Path(__file__)).parents[2]
            private_roots = _script_private_roots(self.owner_home, self.workspace_root) if (self.restrict_to_roots or has_cred) else ()
            host = self.host_path_protection
            protected_paths = tuple(dict.fromkeys((*self.write_protection.absolute_paths, *host.readonly)))
            denied_write_roots = tuple(dict.fromkeys((*private_roots, *self.write_protection.denied_roots)))
            hidden_paths = tuple(dict.fromkeys((*host.hidden, *self.host_exclusive_paths)))
            quarantine = quarantine_dir(self.owner_home)
            if not any(quarantine.is_relative_to(path) for path in hidden_paths) and (
                has_cred or quarantine.is_dir()
            ):
                hidden_paths = (*hidden_paths, quarantine)
            if has_cred:
                from ..user_space.task_credential_material import (
                    CREDENTIAL_FILE_ENV,
                    CREDENTIAL_FILES_ENV,
                    credential_file_for_child,
                    credential_staging_root,
                )

                hidden_paths = tuple(dict.fromkeys((*hidden_paths, credential_staging_root())))
                rpc_targets = {}
                cred_files_map: dict[str, str] = {}
                lease_materials: list[tuple[ScriptCredentialLease, object]] = []
                for idx, (target_key, lease) in enumerate(cred_entries):
                    with _checking_script_credential(idx):
                        material = cred_stack.enter_context(
                            lease.credential_use(lease.credential_ref, consumer='shell')
                        )
                        if lease.declared_origins and str(getattr(material, 'origin', '') or '') not in lease.declared_origins:
                            from ..user_space.task_credential_storage import CredentialInputError

                            raise CredentialInputError(
                                'CREDENTIAL_BINDING_INVALID',
                                f'凭据{(" " + target_key) if target_key else ""}的站点'
                                f' {getattr(material, "origin", "") or "未知"} 不在这个固化脚本声明的访问站点'
                                f'（{"、".join(lease.declared_origins)}）内，凭据未下发、脚本未启动。'
                                '要用到其它系统，请用 scripts(action="save") 另存为新的 script_id 再运行。',
                                stage='authorization',
                                effect_outcome='not_started',
                            )
                        cf = cred_stack.enter_context(
                            credential_file_for_child(material, sandbox_backend=_platform.system(), slot_index=idx)
                        )
                    cred_files.append(cf)
                    lease_materials.append((lease, material))
                    map_key = target_key or str(getattr(material, 'origin', '') or lease.credential_ref)
                    if map_key:
                        rpc_targets[map_key] = (lease, material)
                        cred_files_map[map_key] = str(cf.env_path)
                from .credential_rpc import credential_rpc

                rpc_stack = cred_stack.enter_context(ExitStack())
                capture['close_rpc'] = rpc_stack.close
                socket_root = rpc_stack.enter_context(_credential_socket_directory())
                rpc_socket, capture['start_rpc'] = rpc_stack.enter_context(credential_rpc(
                    rpc_targets, folder, network_egress, script_effects(metadata), env, socket_root=socket_root))
                if interpreter != 'python3':
                    python, runtime_read_roots = _interpreter_runtime('python3')
                    env.update(PYTHONPATH=str(sdk_root.parent), PYTHONSAFEPATH='1', PYTHONDONTWRITEBYTECODE='1',
                               PATH=str(Path(python).parent) + os.pathsep + env.get('PATH', os.defpath))
                env[CREDENTIAL_FILE_ENV] = str(cred_files[0].env_path)
                env[CREDENTIAL_FILES_ENV] = json.dumps(cred_files_map, ensure_ascii=False)
                capture['cred_material'] = lease_materials[0][1]
                capture['cred_lease_materials'] = tuple(lease_materials)
                capture['cred_file'] = cred_files[0]
                capture['cred_files'] = tuple(cred_files)
                capture['cred_redaction'] = getattr(cred_leases[-1].credential_use, 'redaction', None)
            first_cred_file = cred_files[0] if cred_files else None
            command = [executable, '-I', '-B', str(entrypoint)] if interpreter == 'python3' else [executable, str(entrypoint)]
            applied_sandbox = False
            exact_read_scope = self.read_scope_mode == 'exact'
            system_read_roots = system_read_roots_for_platform() if exact_read_scope and sys.platform in ('darwin', 'linux') else ()
            if exact_read_scope and (interpreter == 'python3' or rpc_socket):
                runtime_read_roots = (*runtime_read_roots, *_sdk_native_read_files(
                    executable if interpreter == 'python3' else python))
            drawer_check()
            if exact_read_scope and self.owner_scope_root is not None:
                # 临时目录和解释器只在启动前才齐备，不能沿用构造时的路径观察。
                roots = resolve_protection_paths(tuple(map(Path, (folder, drawer_dir, *runtime_read_roots, sdk_root))))
                _validate_exact_owner_roots(roots, self.owner_scope_root, self.agent_home_root)
            child_cwd = drawer_dir
            if self.use_sandbox:
                shared_root = child_cwd if (self.restrict_to_roots or has_cred or offline_test) else self.owner_home
                shared_skill_roots = ()
                if (sys.platform.startswith('linux') and self.owner_scope_root is not None
                        and self.agent_home_root is not None and not exact_read_scope
                        and not self.restrict_to_roots and not has_cred):
                    # 普通 owner 已有共享 Skill 的读取权限。Linux 空根沙箱需要显式只读挂载。
                    skills = self.agent_home_root / 'shared' / 'skills'
                    if skills.is_dir() and skills.resolve(strict=False) == skills:
                        shared_skill_roots = (skills,)
                sandbox = AttemptExecutionSandbox(AttemptSandboxSpec(
                    attempt_view=child_cwd, staging_root=folder, scratch_root=folder,
                    shared_workspace=shared_root, owner_home=shared_root,
                    extra_write_roots=(folder, drawer_dir, *extra_writes),
                    public_read_roots=tuple(dict.fromkeys((folder, drawer_dir, *runtime_read_roots,
                                                          *self.public_read_roots, sdk_root,
                                                          *shared_skill_roots))),
                    private_read_roots=private_roots,
                    protected_write_paths=protected_paths,
                    write_scope_denied_roots=denied_write_roots,
                    protected_persona_root=self.owner_home,
                    hidden_paths=hidden_paths,
                    protected_write_patterns=host.patterns,
                    protected_directory_write_patterns=host.directory_write_patterns,
                    protected_directory_unlink_patterns=host.directory_unlink_patterns,
                    implicit_attempt_write_roots=not exact_read_scope and not has_cred,
                    read_only_root=exact_read_scope,
                    read_mode='allowlist' if exact_read_scope else None,
                    system_read_roots=system_read_roots,
                    network_access=net_allowed,
                    deny_gateway_ports=denied_ports if net_allowed else (),
                    credential_file=first_cred_file,
                    credential_rpc=rpc_socket,
                    restrict_process_info=True,
                    egress_route=egress.route,
                ))
                if _can_apply_sandbox(sandbox, strict=self.strict_sandbox or has_cred):
                    applied_sandbox = True
            if (not net_allowed or egress.route is not None) and not applied_sandbox:
                raise _network_sandbox_refusal('NESTED_SHELL_SANDBOX_UNAVAILABLE')
            enforces_scope = exact_read_scope or self.restrict_to_roots or has_cred or bool(self.owner_scope_root or hidden_paths or protected_paths
                or denied_write_roots or host.patterns or host.directory_write_patterns or host.directory_unlink_patterns)
            guarded = enforces_scope and interpreter == 'python3'
            if guarded:
                guard = safe_path(folder, '_sandbox_guard.py')
                write_text_atomic_beneath(self.owner_home, (*folder.relative_to(self.owner_home).parts, guard.name),
                                          _PYTHON_GUARD_CODE, file_mode=0o700)
                resolved_folder = real_path(folder)
                resolved_drawer = real_path(drawer_dir)
                write_roots = (resolved_folder, resolved_drawer, *extra_writes, Path('/dev'))
                persona_paths = resolve_protection_paths(persona_process_protected_paths(self.owner_home))
                guard_cfg = {
                    'read_scope_mode': self.read_scope_mode,
                    'read_roots': [str(p) for p in (resolved_folder, resolved_drawer, *self.public_read_roots, *self.extra_write_roots, sdk_root)],
                    'runtime_read_roots': [str(p) for p in (*runtime_read_roots, *system_read_roots)],
                    'owner_scope_root': str(self.owner_scope_root or ''),
                    'agent_home_root': str(self.agent_home_root or ''),
                    'write_roots': [str(p) for p in write_roots],
                    'write_scope_rules': [(str(root), allowed) for root, allowed in ordered_write_scope_roots(write_roots, denied_write_roots)],
                    'protected_write_paths': [str(p) for p in (*protected_paths, *persona_paths)],
                    'protected_write_patterns': host.patterns,
                    'protected_directory_write_patterns': host.directory_write_patterns,
                    'protected_directory_unlink_patterns': host.directory_unlink_patterns,
                    'denied_roots': [str(p) for p in private_roots],
                    'host_exclusive_paths': [str(p) for p in hidden_paths],
                    'network_access': net_allowed,
                    'denied_ports': list(denied_ports),
                    'block_subprocess': not applied_sandbox,
                }
                if cred_files:
                    guard_cfg['credential_read_file'] = str(cred_files[0].env_path)
                    guard_cfg['credential_read_files'] = [str(cf.env_path) for cf in cred_files]
                env['MY_AGENT_SCRIPT_GUARD_JSON'] = json.dumps(guard_cfg)
                command = [executable, '-I', '-B', str(guard), str(entrypoint)]
            elif enforces_scope and not applied_sandbox:
                refusal = SandboxUnavailableError('SANDBOX_UNAVAILABLE: NESTED_SHELL_SANDBOX_UNAVAILABLE')
                refusal.inner_code, refusal.stage, refusal.effect_outcome = (
                    'NESTED_SHELL_SANDBOX_UNAVAILABLE', 'sandbox_prepare', 'not_started')
                refusal.next_action = _NESTED_SHELL_NEXT_ACTION
                raise refusal
            if interpreter == 'python3':
                # 仅预载包定位和凭据模块。上方隔离探针仍加载完整 SDK，保留原生叶的精确读权限。
                bootstrap = sdk_preload_bootstrap() + 'runpy.run_path(sys.argv.pop(1),run_name="__main__")'
                command = [*command[:3], '-c', bootstrap, str(sdk_root.parent), *command[3:]]
            timings['environment_setup_ms'] += (time.monotonic() - clock) * 1000
            clock = time.monotonic()
            if applied_sandbox:
                command = sandbox.build_argv(command)
                if len(cred_files) > 1:
                    command = _apply_extra_credential_sandbox_rules(command, cred_files)
                if sys.platform == 'linux' and (interpreter == 'python3' or rpc_socket):
                    command = _linux_python_loader_argv(
                        command, env, executable if interpreter == 'python3' else python, runtime_read_roots)
            timings['directory_discovery_ms'] += (time.monotonic() - clock) * 1000
            yield metadata, (command, str(child_cwd), env, input_json, timeout)
        except ToolCancelled as exc:
            # 取消是本次尝试的首要终态：下方各拆除步骤照常执行，其异常只记诊断，不能替换取消而改判为配置/清理失败。
            cancelling = exc
            raise
        finally:
            if egress is not None:
                egress.release()
            try:
                try:
                    cred_stack.close()
                except Exception as exc:
                    if cancelling is None:
                        raise
                    _record_teardown_error(capture, 'credential_close', 'credential_file', exc)
                finally:
                    # 回收回执只写已核实事实：关闭失败时也读凭据文件自身状态，不留默认值冒充已关闭。
                    if cred_files:
                        capture['cred_fd_closed'] = all(cf.fd_closed for cf in cred_files)
            finally:
                with scratch:
                    if capture.get('run_out_target') is None:
                        shutil.rmtree(staging_name, ignore_errors=True, dir_fd=root_fd)
                        capture['cred_scratch_cleaned'] = not staging_root.exists()
                    else:
                        try:
                            shutil.rmtree(staging_name, dir_fd=root_fd)
                            capture['cred_scratch_cleaned'] = True
                        except OSError as exc:
                            capture['cred_scratch_cleaned'] = False
                            if cancelling is not None:
                                _record_teardown_error(capture, 'scratch_cleanup', 'staging_root', exc)
                            else:
                                raise RunOutError('SCRIPT_RUN_OUT_HARVEST_FAILED', archive_phase='scratch_cleanup',
                                                  path_role='staging_root') from exc

    # LLM: 原摘要/超时/沙箱链不变；run-out清理前暂存、清理后发表；归档异常硬失败并透传有界脱敏首因。
    # 函数用途: 执行脚本并返回结构化结果，单步调试可显式禁止资产摘要写入。
    def run_script(self, script_id, inputs=None, *, timeout_seconds: int | float | None = None,
                   network_access: bool | None = None, record_summary: bool = True,
                   require_json_output: bool = True, offline_test: bool = False):
        from ..tooling.sandbox import SandboxUnavailable
        from ..user_space.task_credential_storage import CredentialInputError

        if type(record_summary) is not bool:
            raise ValueError('record_summary必须是布尔值')
        if type(require_json_output) is not bool:
            raise ValueError('require_json_output必须是布尔值')
        if type(offline_test) is not bool:
            raise ValueError('offline_test必须是布尔值')
        cred_entries = _normalized_runner_cred_entries(self)
        cred_leases = tuple(lease for _target, lease in cred_entries)
        has_cred = bool(cred_leases)
        # 每次启动尝试在第一道启动前闸门之前取得唯一 launch_id；重试同一逻辑任务会得到新值，不能用可重现的 run_id 代替。
        launch_id = uuid.uuid4().hex
        started_at, timer = time.time(), time.monotonic()
        metadata, output, stdout, stderr, error, exit_code = {}, {}, '', '', '', None
        cleanup, capture, execution_error = {}, {'phase': 'preflight', 'timings': dict.fromkeys(_TIMING_FIELDS, 0.0)}, {}
        # 脚本进程与同一 owner 的 shell、沙箱与受控命令共用一个准入份额键（Q-20：受管代次的 user_id 优先，否则 owner 根）。
        capture['admission_owner'] = foreground_admission_owner_key(self.owner_scope_root or self.owner_home)
        capture['offline_test'] = offline_test
        delivery_receipts = []
        batch, envelope_parsed, output_dir, output_artifacts = None, False, '', ()
        delivery_unverified = False
        propagate: Exception | None = None
        teardown: list[dict] = []
        try:
            inputs = payload({} if inputs is None else inputs)
            with self._prepare(script_id, inputs, timeout_seconds, network_access, capture=capture) as prepared:
                metadata, execution = prepared
                # 工具初查后脚本可能已更新。两条解析路径都以本次绑定的代码和输出合同为准。
                contract = metadata.get('io_contract', {})
                strict_output = require_json_output or any(output_contract_fields(contract))
                parse_envelope = _parse_result_envelope if strict_output else _parse_flexible_script_output
                # 原生脚本进程启动前复核受管原代次；失效时进程未启动。排队拿到名额后、启动前再核一次（Q-04）。
                require_managed_owner_generation("native_script_launch")
                drawer = DrawerSecretGuard(self.owner_home, script_id) if capture.get('cred_lease_materials') else None

                def prelaunch_check():
                    _recheck_before_launch(cred_leases, capture)
                    if drawer is not None:
                        drawer.start()

                capture['prelaunch_check'] = prelaunch_check
                try:
                    exit_code, stdout, stderr, error, cleanup = _execute(*execution, capture)
                finally:
                    try:
                        if close_rpc := capture.pop('close_rpc', None):
                            close_rpc()
                    finally:
                        if drawer is not None:
                            error, stdout, stderr = drawer.finish(capture, error, stdout, stderr)
                scratch_folder = Path(capture.get('scratch_folder') or execution[1])
                if capture.get('run_out_target') is not None and not error and exit_code == 0 and not cleanup:
                    capture['phase'] = 'finalize'
                    output, intents, error = parse_envelope(stdout, contract)
                    envelope_parsed = True
                    if not error:
                        if has_cred:
                            _sanitize_or_block_credential_run_out(
                                scratch_folder,
                                cred_leases,
                                max_files=self.RUN_OUT_MAX_FILES,
                                max_bytes=self.RUN_OUT_MAX_BYTES,
                            )
                        batch = RunArtifactBatch(capture['run_out_target'], self.run_out_quota)
                        batch.stage(scratch_folder, max_files=self.RUN_OUT_MAX_FILES, max_bytes=self.RUN_OUT_MAX_BYTES)
            if cleanup:
                if exit_code is None and not error:
                    error = 'SCRIPT_CLEANUP_ERROR'
            if not error and exit_code != 0:
                error = 'SCRIPT_EXIT_NONZERO'
            if not error and not envelope_parsed:
                capture['phase'] = 'finalize'
                output, intents, error = parse_envelope(stdout, contract)
            if cleanup:
                error = error or 'SCRIPT_CLEANUP_ERROR'
            if not error and intents and not offline_test and not allows_external_effects(metadata):
                error = 'SCRIPT_DELIVERY_REQUEST_INVALID'
                stderr = 'read_only 脚本不能发送消息，未投递。请移除投递请求，或确认需要发送后用 effects="external" 重新保存。'
            if not error:
                # 数字口令替换后可能不再是合法 JSON，先按原合同解析，再脱敏交付。
                if has_cred:
                    for lease in cred_leases:
                        turn_red = getattr(lease.credential_use, 'turn_redaction', None)
                        if turn_red is not None:
                            output = turn_red.redact_value(output)
                            intents = turn_red.redact_value(intents)
                if not offline_test:
                    self._admit_delivery(intents, output, metadata, capture.get('work_context'), receipts=delivery_receipts)
                if batch is not None and batch.artifacts:
                    output_dir, output_artifacts = batch.publish()
        except ToolCancelled as exc:
            # 取消必须继续上抛（调用方据此停止），但先按同一份回执装配记下阶段、清理与回收事实；
            #   _execute 的 finally 已回收进程组，_prepare 退出已关 FD 并清 scratch。
            propagate = exc
            teardown = list(capture.get('teardown_errors', ()))
        except (SandboxUnavailableError, SandboxUnavailable, CredentialInputError) as exc:
            if isinstance(exc, SandboxUnavailable) and not capture.get('started'):
                exc.error_code = getattr(exc, 'error_code', 'SANDBOX_UNAVAILABLE')
                exc.stage = getattr(exc, 'stage', 'sandbox_prepare')
                exc.effect_outcome = getattr(exc, 'effect_outcome', 'not_started')
                exc.next_action = getattr(exc, 'next_action', '请恢复宿主系统沙箱后重试；脚本未启动。')
            if not capture.get('started'):
                _stamp_launch_id(exc, launch_id)
                raise
            propagate = exc
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if has_cred and not capture.get('started') and not isinstance(
                exc, (_EntrypointMissing, _HistorySnapshotMissing, AssetDisabledError, ScriptInputTransportError, RunOutError)
            ) and getattr(exc, 'script_credential_index', None) is not None:
                _stamp_launch_id(exc, launch_id)
                raise
            delivery_unverified = getattr(exc, 'delivery_admission_unverified', False) is True
            cleanup = capture.get('cleanup_error', cleanup)
            exit_code = capture.get('exit_code', exit_code)
            error = capture.get('error_code') or ('SCRIPT_CLEANUP_ERROR' if cleanup else 'SCRIPT_CONFIGURATION_ERROR')
            if delivery_unverified:
                error = 'SCRIPT_RESULT_UNAVAILABLE'
            if isinstance(exc, _EntrypointMissing):
                error = 'ENTRYPOINT_MISSING'
            if isinstance(exc, _HistorySnapshotMissing):
                error = 'SCRIPT_REVISION_DRIFT'
            if isinstance(exc, AssetDisabledError):
                error = exc.error_code
            if isinstance(exc, (ScriptInputTransportError, ScriptDrawerError, ManagedOwnerGenerationError, RunOutError)):
                error = exc.error_code
            stderr = str(exc)
            execution_error = {'exception_type': type(exc).__name__, 'errno': getattr(exc, 'errno', None), 'message': str(exc)}
            if isinstance(exc, AssetDisabledError):
                execution_error['next_action'] = exc.details['next_action']
            if isinstance(exc, RunOutError):
                execution_error.update(exc.diagnostics())
        except Exception as exc:
            if not capture.get('started'):
                _stamp_launch_id(exc, launch_id)
                raise
            # 进程已启动，先沿正常回执路径保留退出、清理与投递事实，再上抛原异常。
            propagate = exc
        finally:
            if batch is not None and not batch.published:
                try:
                    batch.discard()
                except RunOutError as exc:
                    if propagate is not None:
                        teardown.append({'stage': 'run_out_discard', 'path_role': 'run_out_batch',
                            'exception_type': type(exc).__name__, 'errno': getattr(exc, 'errno', None), 'message': str(exc)})
                    else:
                        error = exc.error_code
                    stderr += '\n归档清理失败: ' + str(exc)
        if propagate is not None:
            delivery_unverified = getattr(propagate, 'delivery_admission_unverified', False) is True
            cleanup = capture.get('cleanup_error', cleanup)
            exit_code = capture.get('exit_code', exit_code)
            error = 'CANCELLED' if isinstance(propagate, ToolCancelled) else 'SCRIPT_RESULT_UNAVAILABLE'
            execution_error = {'exception_type': type(propagate).__name__, 'message': str(propagate)}
        if cleanup:
            stderr += '\n进程组清理失败: ' + cleanup['message']
        # 后置检查可能已撤回进程输出并换成宿主诊断，不能再从旁路带回原首段。
        stderr_head = capture.get('stderr_head') if not execution_error and error == capture.get('error_code') else None
        if has_cred:
            for lease in cred_leases:
                turn_red = getattr(lease.credential_use, 'turn_redaction', None)
                if turn_red is not None:
                    output = turn_red.redact_value(output)
                    stdout = turn_red.public_text(stdout)
                    stderr = turn_red.public_text(stderr)
                    if stderr_head is not None:
                        stderr_head = turn_red.public_text(stderr_head)
                    cleanup = turn_red.redact_value(cleanup)
                    execution_error = turn_red.redact_value(execution_error)
                    teardown = turn_red.redact_value(teardown)
                    inputs = turn_red.redact_value(inputs)
                    delivery_receipts = list(turn_red.redact_value(delivery_receipts))
        if stderr and not has_cred:
            stderr = redact_sensitive_output_text(stderr)
        if stderr_head is not None and not has_cred:
            stderr_head = redact_sensitive_output_text(stderr_head)
        stderr_preview = (stderr if stderr_head is None else stderr_head)[:PREVIEW_CHARS]
        ended_at, elapsed = time.time(), (time.monotonic() - timer) * 1000
        # 原进程退出只证明执行结束，不能证明写入、扣费或发命令未发生；按实际沙箱出站、清理与声明裁决。
        #   已有投递受理回执（或受理途中出错）时，宿主侧可能已发出消息，失败不能判确定。
        effects = script_effects(metadata)
        # 回收时子进程可能返回 0，隔离错误不能覆盖宿主已确认的超时事实。
        failure_outcome, effect_basis = classify_started_failure(
            error_code=capture.get('error_code') or error, exit_code=exit_code, cleanup_failed=bool(cleanup),
            network_access=capture.get('network_access'), effects=effects,
            delivery_unverified=bool(delivery_receipts) or delivery_unverified,
        ) if capture.get('started') and error else ('', '')
        context = {'script_id': script_id, 'error_code': error, 'exit_code': exit_code,
                   'stderr_preview': stderr_preview, 'stdout_tail': stdout[-PREVIEW_CHARS:],
                   'stderr_tail': stderr[-PREVIEW_CHARS:], 'input_payload': inputs, 'inputs': inputs,
                   'io_contract': metadata.get('io_contract', {})}
        if cleanup:
            context['cleanup_error'] = cleanup
        if error in ('SCRIPT_DRAWER_UNAVAILABLE', 'SCRIPT_DRAWER_CHANGED'):
            context['error_message'] = stderr
        elif contract_message := output_contract_error_message(error, output, metadata.get('io_contract', {}), stdout=stdout):
            context['error_message'] = contract_message
        if execution_error:
            context['execution_error'] = execution_error
        if teardown:
            context['teardown_errors'] = teardown
        if effect_basis:
            context.update(effect_basis=effect_basis, script_effects=effects)
        result = ScriptExecutionResult(script_id, not error, exit_code, elapsed, started_at, ended_at,
                                       output, stdout[:PREVIEW_CHARS], stderr_preview, error,
                                       bool(error), redact_sensitive_value(context) if error else {})
        result.phase = capture['phase'] if error else 'terminal'
        result.effect_outcome = failure_outcome if capture.get('started') and error else (
            'confirmed' if not error else 'not_started')
        result.execution_definition_ref = capture.get('definition_ref', '')
        result.output_dir, result.output_artifacts = output_dir, output_artifacts
        result.preparation_timings = capture['timings']
        result.delivery_receipts = tuple(delivery_receipts)
        # 效果回执与下方回收回执绑定同一次启动尝试。
        result.launch_id = launch_id
        result.process_cleanup_observation = capture.get('process_cleanup_observation', {})
        result.full_stdout = stdout
        result.stderr_tail = stderr[-PREVIEW_CHARS:]
        result.started = bool(capture.get('started'))
        result.cleanup_failed = bool(cleanup)
        if has_cred:
            from ..user_space.task_credential_material import build_credential_telemetry

            lease_materials = list(capture.get('cred_lease_materials') or ())
            if not lease_materials:
                mat0 = capture.get('cred_material')
                lease_materials = [(lease, mat0 if idx == 0 else None) for idx, lease in enumerate(cred_leases)]
            telemetries = [
                build_credential_telemetry(
                    credential_ref=lease.credential_ref,
                    effective_credential_ref=str(getattr(mat, 'credential_ref', '') or lease.credential_ref),
                    generation=int(getattr(mat, 'generation', 1)) if mat is not None else 0,
                    access_scope=str(getattr(mat, 'access_scope', '') or ''),
                    origin=str(getattr(mat, 'origin', '') or ''),
                    status_code='OK' if result.ok else str(error or 'SCRIPT_FAILED'),
                    failure_stage='' if result.ok else ('runtime_gate' if result.effect_outcome == 'not_started' else 'execution'),
                    effect_outcome='succeeded' if result.ok else str(result.effect_outcome or 'unknown'),
                    fd_closed=bool(capture.get('cred_fd_closed', True)),
                    scratch_cleaned=bool(capture.get('cred_scratch_cleaned', True)),
                    process_tree_reaped=capture.get('process_tree_reaped') is True,
                    launch_id=launch_id,
                )
                for lease, mat in lease_materials
            ]
            self._last_credential_telemetries = telemetries
            self._last_credential_telemetry = telemetries[0]
        if propagate is not None:
            _stamp_launch_id(propagate, launch_id)
            _stamp_attribute(propagate, 'script_result', result)
            raise propagate
        if record_summary and not offline_test:
            _record_summary(self.owner_home, result)
        return result
