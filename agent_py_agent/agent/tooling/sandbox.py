# LLM: 原bwrap权限底图不变；资源启动器只在独立子进程内施加限制再exec，不用多线程Gateway的preexec_fn。
# 模块用途: 构造进程隔离与子进程软/硬资源守卫，不在此签发新文件、网络或owner权限。

from __future__ import annotations

"""run_command 沙箱(多用户隔离 1 层):用 bubblewrap 把命令隔离进 owner home。

0 层(path_access_policy)拦的是文件【工具】的 path 参数;但 run_command 跑的脚本【内部】
的 open()/rm/cat 绕过应用层检查——这层靠 bwrap 让命令跑在一个【根视图只有自己 owner home
+ 系统只读库】的 mount/pid namespace 里:`rm -rf /` 只删沙箱视图(系统库 ro 删不掉、别人家
根本没 mount)、`ps` 只看到自己进程;**但放行外网**(--share-net + DNS + TLS 证书),外部
API/web/url 正常——这是硬约束,沙箱只隔离文件/进程,不断网。

bwrap 优先使用运行环境安装的兼容版本,再退到仓库内置离线版本。多用户 owner-scoped
命令把这层视为安全硬门:bwrap 缺失或自检失败时必须拒绝执行,不允许降级宿主 shell。
"""

import errno
import json
import os
import platform
import sys
from dataclasses import asdict, dataclass, field, replace
from functools import cached_property
from pathlib import Path

# 独立资源启动器在进入bwrap前运行，只依赖最小标准库并尽早exec，避免编译完整模块与污染stderr。
_IS_RESOURCE_LAUNCHER = __name__ == "__main__" and sys.argv[1:2] == ["--resource-launcher"]
if not _IS_RESOURCE_LAUNCHER:
    import argparse
    import logging
    import shlex
    import shutil
    import stat
    import subprocess
    import tempfile
    import threading
    from collections import OrderedDict
    from collections.abc import Iterable, Sequence

    from ..common.home_paths import sandbox_tmp_parts
    from ..common.nofollow_fs import open_directory_beneath
    from ..common.process_spawn import spawn_run
    from ..path_access_policy import (
        HOST_STATE_LOCK_SUFFIX,
        SQLITE_SIDECAR_SUFFIXES,
        AgentsSourceProtectionError,
        owner_home_containing,
        persona_mount_protection_snapshot,
        persona_sandbox_root,
        task_root_containing,
        validate_persona_configuration,
        validate_persona_source_identity,
    )
    from .write_boundary import ordered_write_scope_roots

    # 按 stat 键记忆成功的 bwrap --version 探测结果（容量上限 16），避免同一二进制在每次 availability() 重复派生子进程。
    _bwrap_binary_probe_entries: OrderedDict[tuple[str, int, int, int, int], SandboxReadiness] = OrderedDict()
    _bwrap_credential_probe_entries: OrderedDict[tuple[str, int, int, int, int], bool] = OrderedDict()
    _bwrap_binary_probe_lock = threading.Lock()

# 仓库内置 bwrap(随 my-agent 分发,内网装不了包也自带)。
_VENDOR_BWRAP = Path(__file__).resolve().parents[2] / "vendor" / "bin" / "bwrap.linux-x86_64"

# 命令运行需要的系统只读根(库/工具/证书目录)。只 bind 存在的。
_SYSTEM_RO_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/alternatives")

# B7 allowlist 底图按宿主平台列出最小系统依赖目录；不以根目录、用户目录或 private 别名兜底。
SYSTEM_READ_ROOTS_BY_PLATFORM: dict[str, tuple[str, ...]] = {
    "Linux": (
        "/bin", "/sbin", "/lib", "/lib64", "/usr/bin", "/usr/sbin",
        "/usr/lib", "/usr/lib64", "/usr/share", "/etc/alternatives",
    ),
    "Darwin": ("/System/Library", "/usr/bin", "/usr/lib", "/usr/share", "/bin", "/sbin"),
}

# /proc 挂载方式探测结果缓存: "proc"=真实 procfs 可用, "dir"=必须空目录, None=未探测。
_PROC_MOUNT_KIND: str | None = None


# LLM: 只接受宿主配置；默认不限制虚拟地址空间，nice/OOM只是相对优先级，不保证Gateway永不OOM。
# 类用途: 固定本次子命令的资源上限，0表示不额外施加该硬上限。
@dataclass(frozen=True)
class ResourceLimits:
    nice_increment: int = 5
    max_memory_mb: int = 0
    max_processes: int = 0
    oom_score_adj: int = 300

    # LLM: 不接受负nice/负OOM降低保护，也不接受bool或溢出值；错误在启动前暴露，不静默解除限制。
    # 函数用途: 校验安全范围内的结构化资源配置。
    def __post_init__(self):
        bounds = {"nice_increment": 19, "max_memory_mb": (2**63 - 1) // (1024**2),
                  "max_processes": 2**31 - 1, "oom_score_adj": 1000}
        for name, maximum in bounds.items():
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError(f"SANDBOX_RESOURCE_LIMIT_INVALID: {name}")

    # LLM: 环境仅在父进程构造spec时读取；模型命令内改env不能回头改变这份冻结配置。
    # 函数用途: 从宿主环境读取内存、进程数、nice与OOM偏置，未设置沿安全默认。
    @classmethod
    def from_environment(cls):
        names = {"max_memory_mb": "MY_AGENT_TOOL_MAX_MEMORY_MB", "max_processes": "MY_AGENT_TOOL_MAX_PIDS",
                 "nice_increment": "MY_AGENT_TOOL_NICE", "oom_score_adj": "MY_AGENT_TOOL_OOM_SCORE_ADJ"}
        values = {name: int(os.environ[env]) for name, env in names.items() if env in os.environ}
        return cls(**values)


# LLM: 包装发生在权限底图完成之后；原生helper仅接绝对命令，缺失时Python argv逐字节不变，不改变session或增加preexec。
# 函数用途: 在原命令前增加独立资源启动器，避免在fork后的Gateway解释器执行Python。
def wrap_resource_command(argv: list[str], limits: ResourceLimits | None = None) -> list[str]:
    selected = limits if limits is not None else ResourceLimits.from_environment()
    if not any(asdict(selected).values()):
        return list(argv)
    helper = find_sandbox_helper()
    if helper and argv and os.path.isabs(argv[0]):
        return [helper, "--nice", str(selected.nice_increment), "--oom-score-adj", str(selected.oom_score_adj),
                "--max-memory-mb", str(selected.max_memory_mb), "--max-processes", str(selected.max_processes), "--", *argv]
    return [sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()), "--resource-launcher",
            json.dumps(asdict(selected), separators=(",", ":")), *argv]


# LLM: 只能在独立启动器调用；不提升nice、不减小已有OOM偏置，软防护失败明确记unavailable但不拒绝普通工具。
# 函数用途: 在子进程安装优先级并收集平台不支持的保护项。
def _apply_child_resources(limits: ResourceLimits) -> list[dict]:
    unavailable = []
    if os.name == "posix" and limits.nice_increment:
        try:
            os.nice(limits.nice_increment)
        except (AttributeError, OSError, NotImplementedError) as error:
            unavailable.append({"resource": "nice", "error_type": type(error).__name__})
    if platform.system() == "Linux":
        try:
            path = Path("/proc/self/oom_score_adj")
            current = int(path.read_text())
            path.write_text(str(max(current, limits.oom_score_adj)))
        except (OSError, ValueError) as error:
            unavailable.append({"resource": "oom_score_adj", "error_type": type(error).__name__})
        unavailable.extend(_apply_linux_ceilings(limits))
    return unavailable


# LLM: AS是虚拟内存而非RSS，NPROC按真实UID计数且root可豁免；仅显式正配置启用，不承诺进程树聚合限额。
# 函数用途: 在Linux子进程设置可选硬上限，缺能力明确返回而不误报已应用。
def _apply_linux_ceilings(limits: ResourceLimits) -> list[dict]:
    requested = {"RLIMIT_AS": limits.max_memory_mb * 1024**2, "RLIMIT_NPROC": limits.max_processes}
    if not any(requested.values()):
        return []
    try:
        import resource
    except ImportError:
        return [{"resource": name, "error_type": "ImportError"} for name, value in requested.items() if value]
    return [report for name, value in requested.items() if value
            and (report := _set_child_ceiling(resource, name, value)) is not None]


# LLM: 软硬都只收紧继承限制，不尝试提权调高；内核不支持时报告unavailable，真正施加失败拒绝执行。
# 函数用途: 对一个受支持资源设置子进程软硬上限。
def _set_child_ceiling(resource, name, requested):
    number = getattr(resource, name, None)
    if number is None:
        return {"resource": name, "error_type": "Unsupported"}
    try:
        inherited = resource.getrlimit(number)
        ceiling = min([requested, *(value for value in inherited if value != resource.RLIM_INFINITY)])
        resource.setrlimit(number, (ceiling, ceiling))
    except NotImplementedError:
        return {"resource": name, "error_type": "NotImplementedError"}
    except OSError as error:
        if error.errno not in {errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL}:
            raise
        return {"resource": name, "error_type": type(error).__name__}
    return None


# LLM: 只在独立解释器运行，配置在父进程冻结；软防护不支持时不污染子命令stderr，硬上限失败拒绝执行。
# 函数用途: 施加资源限制后原样exec原沙箱命令，失败留结构化诊断且不执行未受控命令。
def _resource_launcher(argv: list[str]) -> int:
    try:
        if len(argv) < 2:
            raise ValueError("missing resource policy or command")
        limits = ResourceLimits(**json.loads(argv[0]))
        _apply_child_resources(limits)
        os.execvp(argv[1], argv[1:])
    except (OSError, TypeError, ValueError, OverflowError) as error:
        sys.stderr.write(json.dumps({"error_code": "SANDBOX_RESOURCE_GUARD_FAILED", "error_type": type(error).__name__}) + "\n")
        return 98
    return 98


if _IS_RESOURCE_LAUNCHER:  # pragma: no cover - 独立资源启动器快速出口
    raise SystemExit(_resource_launcher(sys.argv[2:]))


def _proc_mount_args() -> list[str]:
    """决定沙箱 /proc 挂载方式。

    真机(或有 mount 权限的容器)挂真实 procfs:`/proc/self/exe` 等自省路径对
    go/python 等发行版(trimmed)二进制成立——它们靠 /proc/self/exe 推导自身根目录
    (实测 测试机: bwrap 空 /proc 里 `go version` 报 "binary is trimmed and GOROOT
    is not set", --proc 挂真实 procfs 后正常)。挂载后立即 --remount-ro 锁只读
    (Docker 同款):/proc 只供读取,防改 /proc/sys 内核全局参数;进程隔离不变
    (bwrap 挂的是新 pid namespace 里的 procfs, 宿主进程列表照样不可见)。
    嵌套容器(Docker Desktop/K8s hardened runtime)内核常拒 mount("proc"), 回退旧行为
    `--dir /proc`(空目录, 进程隔离仍在)。
    """
    global _PROC_MOUNT_KIND
    if _PROC_MOUNT_KIND is None:
        bwrap = find_bwrap()
        _PROC_MOUNT_KIND = "dir"
        if bwrap:
            # 探测挂载与真实沙箱一致(_SYSTEM_RO_ROOTS):动态链接二进制(env/sh)的
            # interpreter /lib64/ld-linux-x86-64.so.2 独立于 /usr,不挂就 execvp 失败,
            # 会误判成"内核拒 mount(proc)"(实测 RHEL 系 测试机)。
            probe_args = [bwrap, "--unshare-pid", "--proc", "/proc"]
            for ro in _SYSTEM_RO_ROOTS:
                if Path(ro).exists():
                    probe_args += ["--ro-bind", ro, ro]
            probe_args += ["--chdir", "/", "--", "/usr/bin/env", "true"]
            try:
                probe = spawn_run(
                    probe_args,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                probe = None
            if probe is not None and probe.returncode == 0:
                _PROC_MOUNT_KIND = "proc"
    if _PROC_MOUNT_KIND == "proc":
        # 挂完立即锁只读(Docker 同款):/proc 只供读取(/proc/self/exe 自省等),
        # 防沙箱内进程改 /proc/sys 等内核全局参数;只读不影响 go/python 自省。
        return ["--proc", "/proc", "--remount-ro", "/proc"]
    return ["--dir", "/proc"]
# 放行外网必须的:DNS 解析 + TLS 证书(https API),否则沙箱内连不上/证书校验失败。
_NETWORK_RO_FILES = (
    "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf",
    "/etc/ssl", "/etc/pki", "/etc/ca-certificates",
)


# LLM: 这是多用户 shell 隔离二进制的唯一发现入口；生产镜像优先使用系统包版本，
#   vendor binary 只作同架构离线兜底。不要在调用方重复平台判断或另造发现逻辑。
# 函数用途: 在 Linux 执行节点寻找可运行的 bwrap 文件；其他平台明确返回不可用。
def find_bwrap() -> str | None:
    """找可用 bwrap:Linux 系统包优先→同架构内置版本→None。"""
    if platform.system() != "Linux":
        return None
    system_bwrap = shutil.which("bwrap")
    if system_bwrap and os.access(system_bwrap, os.X_OK):
        return system_bwrap
    if platform.machine() in ("x86_64", "amd64"):
        if _VENDOR_BWRAP.exists() and os.access(_VENDOR_BWRAP, os.X_OK):
            return str(_VENDOR_BWRAP)
    return None


_VENDOR_BIN = Path(__file__).resolve().parents[2] / "vendor" / "bin"
# helper一次性自检超时（秒）：只在本进程首次发现时执行，不让坏二进制阻塞后续命令。
_SANDBOX_HELPER_PROBE_TIMEOUT_SECONDS = 10
_SANDBOX_HELPER_LOCK = threading.Lock()
_SANDBOX_HELPER: list[str | None] = []


# LLM: 原生pre-exec的唯一发现入口；锁内只自检一次，失败返回None，由调用方保持旧Python安全路径。
# 函数用途: 返回当前架构可执行且自检通过的helper绝对路径。
def find_sandbox_helper() -> str | None:
    with _SANDBOX_HELPER_LOCK:
        if not _SANDBOX_HELPER:
            _SANDBOX_HELPER.append(_probe_sandbox_helper())
        return _SANDBOX_HELPER[0]


# LLM: 无参数探针必须返回BAD_ARGV，证明可exec且没有执行命令；不探测Landlock、不施加资源或网络限制。
# 函数用途: 在Linux查找本架构helper，缺失、超时或架构错误时停用优化。
def _probe_sandbox_helper() -> str | None:
    from ..attempt.landlock_launcher import BAD_ARGV_EXIT_CODE

    if platform.system() != "Linux":
        return None
    candidate = _VENDOR_BIN / f"my-agent-sandbox-helper.linux-{platform.machine()}"
    if not os.access(candidate, os.X_OK):
        return None
    try:
        probe = spawn_run([str(candidate)], capture_output=True,
                          timeout=_SANDBOX_HELPER_PROBE_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return str(candidate) if probe.returncode == BAD_ARGV_EXIT_CODE else None


# LLM: 这是镜像构建、worker 启动、K8s readiness 共用的结构化 sandbox 事实。
#   code 是机器裁决字段，detail 只作人类诊断；不要解析 detail 决定是否放行。
# 类用途: 保存 bwrap 自检是否通过、失败代码、二进制版本和已完成检查项。
@dataclass(frozen=True)
class SandboxReadiness:
    ready: bool
    code: str
    detail: str
    bwrap_path: str = ""
    version: str = ""
    checks: tuple[str, ...] = ()

    # LLM: 序列化字段供 CLI/K8s/doctor 消费，字段名属于稳定诊断协议。
    # 函数用途: 把自检结论转成可输出的 JSON 字典。
    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# LLM: SandboxSpec 是唯一 bwrap 挂载合同，workspace 必须已由 PathAccessPolicy 裁决；allowlist 不挂根文件系统。
#   新 system_read_roots 只承载平台底图，不能替代 public_ro_roots 的宿主授权事实。
# 类用途: 描述已裁决工作目录、读模式、系统读根和本轮明确可写目录。
@dataclass(frozen=True)
class SandboxSpec:
    owner_home: Path           # 自己 owner home；默认读写，任务边界存在时改为只读底图
    workspace: Path            # 命令的工作目录(chdir),应在 owner_home 下
    public_ro_roots: tuple[Path, ...] = ()  # 公共只读区(全局 skills 等)
    # None 保留普通 owner shell 的“自己家可写”语义；显式 tuple 表示本轮存在结构化
    # write boundary，此时 owner home 只读，只有这些根以嵌套 rw bind 重新开放。
    write_roots: tuple[Path, ...] | None = None
    bwrap_path: str | None = None
    protected_persona_root: Path | None = None
    # Host-authored control metadata remains read-only even when a broader parent root is writable.
    read_only_paths: tuple[Path, ...] = ()
    write_scope_denied_roots: tuple[Path, ...] = ()
    full_access: bool = False
    # Most owner commands intentionally retain network access.  Pure helper
    # programs (for example a learned source request/response adapter) can opt
    # into a network namespace with no host interface instead of growing a
    # second sandbox implementation.
    network_access: bool = True
    # 整根只读形态：根文件系统先只读挂载，hidden_paths 可再覆盖隐藏区域并只重挂授权读根；write_roots 单独可写。
    # 默认 False 时两种既有形态的 argv 逐字节不变。
    read_only_root: bool = False
    # B7 插件只读根模式；None/hide_home 保持旧实现，allowlist 从空根构造有限视图。
    read_mode: str | None = None
    # allowlist 模式下，宿主平台所需的系统只读根；与用户授权根分开投影。
    system_read_roots: tuple[Path, ...] = ()
    # B7：收窄读形态只挂真实目标，再用 --symlink 恢复宿主已核验的入口路径。
    preserve_public_read_root_aliases: bool = False
    # H2：最后以只读空 tmpfs 隐藏宿主目录；模型命令隐藏托管存储，G1 整根只读插件形态隐藏宿主凭据 secrets 目录。
    hidden_paths: tuple[Path, ...] = ()
    # C4：仅当前受控子进程可见的无名只读凭据 FD 绑定（默认 None 保持既有 argv 逐字节不变）。
    credential_file: object | None = field(default=None, kw_only=True, repr=False)
    # Layer 3：本路由出站代理 socket 所在的私有目录，按原路径只读挂入（connect 不受只读挂载影响）；
    #   排在全部挂载之后、--chdir 之前。默认 None 时 argv 逐字节不变。
    credential_rpc: Path | None = field(default=None, kw_only=True, repr=False)
    egress_socket_dir: Path | None = field(default=None, kw_only=True)
    # 宿主只为这一次运行新建、用完即删的文件夹。给出时 /tmp 放在它里面，随它一起删。
    scratch_root: Path | None = field(default=None, kw_only=True)
    # 父进程冻结配置；启动器只给本次命令施加限制，不改变宿主或其它owner。
    resource_limits: ResourceLimits | None = None

    # LLM: 普通工具命令默认从父进程环境冻结资源守卫；整根只读插件/核验形态未显式传参时保持纯 bwrap argv。
    # 函数用途: 初始化冻结的 ResourceLimits，兼顾工具命令默认保护与 read_only_root 形态兼容。
    def __post_init__(self) -> None:
        if self.resource_limits is None:
            object.__setattr__(
                self,
                "resource_limits",
                ResourceLimits(nice_increment=0, oom_score_adj=0)
                if self.read_only_root
                else ResourceLimits.from_environment(),
            )


# LLM: 仅投影原底图既定的/tmp源，不创建目录或授予权限；人格核验必须与发出的同一scratch挂载匹配。
# 函数用途: 统一临时区源路径的选择，避免构造器与权威根遮蔽判定各算一套。
def _bwrap_tmp_root(spec: SandboxSpec) -> Path:
    if spec.scratch_root is not None:
        return Path(spec.scratch_root) / ".sandbox-tmp"
    home = Path(spec.owner_home)
    work = Path(spec.write_roots[0]) if spec.write_roots else spec.workspace
    task = task_root_containing(work, home) if work.is_relative_to(home) else None
    if task is not None:
        return task.joinpath(*sandbox_tmp_parts(work.relative_to(task), task=True))
    return home.joinpath(*sandbox_tmp_parts(work.absolute(), task=False))


def _prepare_bwrap_tmp(spec: SandboxSpec) -> tuple[Path, Path]:
    """个人目录和一次性文件夹由宿主安放，可以经链接到达；命令写得到的是它里面，从那里起只接受真实目录。"""
    base = Path(spec.owner_home if spec.scratch_root is None else spec.scratch_root)
    target = _bwrap_tmp_root(spec)
    try:
        real_base = base.resolve(strict=True)
        parts = target.relative_to(base).parts
        os.close(open_directory_beneath(real_base, parts, create=True, require_dir_fd=True))
    except (OSError, ValueError) as exc:
        raise SandboxUnavailable(
            f"SANDBOX_TMP_UNAVAILABLE: 命令未启动，检查临时目录 {target} 各级是否为可访问的真实目录：{exc}"
        ) from exc
    return target, real_base.joinpath(*parts)


def _protect_bwrap_tmp(argv: list[str], target: Path, canonical: Path) -> None:
    """宽写根下固定可改名的祖先。只覆盖已有同源视图，保留同级目录的写权限。"""
    mounts = _mount_snapshot(argv)
    for container in dict.fromkeys((target.parent, canonical.parent)):
        mount = _effective_mount(container, mounts)
        if mount is None or not mount.writable or mount.source != mount.target:
            continue
        ancestors = {path for path in container.parents
                     if path != mount.target and path.is_relative_to(mount.target)}
        _append_persona_ancestors(argv, ancestors)
        argv.extend(("--ro-bind", str(container), str(container)))


# LLM: 这是 bwrap 文件系统/进程隔离策略的唯一 argv 构造点。owner_home 和已授权
#   workspace 是仅有的可写挂载；新增挂载必须同步安全测试和设计文档。
# 函数用途: 根据用户目录和本次工作目录构造 bubblewrap 启动参数。
def _build_bwrap_base_argv(spec: SandboxSpec) -> list[str]:
    """构造 bwrap argv:文件/进程隔离到 owner home,但放行外网。"""
    bwrap = spec.bwrap_path or find_bwrap()
    if not bwrap:
        raise SandboxUnavailable("bwrap 不可用(仓库内置缺失且系统未装)")
    if spec.read_mode not in (None, "hide_home", "allowlist"):
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: RESTRICTED_READ_MODE_INVALID")
    if spec.read_mode == "allowlist":
        if not spec.read_only_root or spec.full_access or spec.write_roots is None:
            raise SandboxUnavailable("SANDBOX_UNAVAILABLE: ALLOWLIST_SCOPE_INVALID")
        return _allowlist_root_argv(bwrap, spec)
    if spec.read_only_root:
        return _read_only_root_argv(bwrap, spec)
    if spec.full_access:
        argv = [
            bwrap,
            "--die-with-parent",
            "--new-session",
            "--share-net" if spec.network_access else "--unshare-net",
            "--bind",
            "/",
            "/",
            # hardened Linux 上，根目录 bind 会继承 bwrap 的 nodev 语义；必须在其后
            # 显式重新挂真实设备树，否则 Full Access 连 /dev/null 都打不开，pytest
            # 和 subprocess capture 会报 EACCES。会话运行时 也在根挂载后重挂 /dev；本项
            # 使用 --dev-bind，才能在 SELinux enforcing 的 RHEL 系测试镜像保留设备能力。
            "--dev-bind",
            "/dev",
            "/dev",
        ]
        if spec.write_scope_denied_roots:
            _append_write_scope_mounts(argv, _normalized_roots(spec.write_roots, preserve_nested=True), spec.write_scope_denied_roots)
        _append_readonly_mounts(argv, spec.read_only_paths)
        _append_hidden_mounts(argv, spec.hidden_paths)
        argv += ["--chdir", str(spec.workspace)]
        return argv
    argv = [
        bwrap,
        "--die-with-parent",   # 父进程死则沙箱死,不留孤儿
        "--unshare-pid",       # 进程隔离:ps 只看到自己
        "--unshare-uts",
        "--unshare-ipc",
        "--share-net" if spec.network_access else "--unshare-net",
        "--new-session",
        # 优先挂真实 procfs(go/python 等靠 /proc/self/exe 推导根目录的 trimmed 二进制必需);
        # 嵌套容器内核拒 mount("proc") 时回退空 /proc 目录(旧行为,进程隔离仍在)。
        *_proc_mount_args(),
        "--dev", "/dev",
    ]
    # 首写根决定临时区归属，项目子目录切换不改变任务的 /tmp。旧工作区中的同名链接完全不碰。
    tmp_root, canonical_tmp = _prepare_bwrap_tmp(spec)
    argv += ["--bind", str(tmp_root), "/tmp"]
    for ro in _SYSTEM_RO_ROOTS:
        if Path(ro).exists():
            argv += ["--ro-bind", ro, ro]
    for ro in _NETWORK_RO_FILES:  # DNS + TLS 证书,外网/https 必需
        if Path(ro).exists():
            argv += ["--ro-bind", ro, ro]
    write_roots = _normalized_roots(spec.write_roots, preserve_nested=bool(spec.write_scope_denied_roots))
    read_roots = _normalized_roots(
        spec.public_ro_roots, preserve_nested=spec.preserve_public_read_root_aliases
    )
    # 会话运行时 的 split filesystem policy 同样先给进程可读根，再只对明确 writable roots
    # 开写权限。顺序不能反：read root 可以是 write root 的父目录。
    for root in read_roots:
        if root.exists() and not _is_relative_to(root, spec.owner_home):
            argv += ["--ro-bind", str(root), str(root)]
    if spec.write_roots is None:
        # 普通 owner shell 没有更窄的任务合同：自己家仍可读写。
        argv += ["--bind", str(spec.owner_home), str(spec.owner_home)]
    else:
        # 子代理/受约束任务：owner home 只是输入底图。先整体只读，再把结构化授权根
        # 逐个覆盖成可写，shell 重定向、脚本 open()、cp/mv 都无法绕过文件工具门。
        argv += ["--ro-bind", str(spec.owner_home), str(spec.owner_home)]
    # 工作区可能在 owner home 外(例如容器把当前项目挂到 /workspace)。target 已经过
    # PathAccessPolicy 裁决；如果它已在只读根里就不重复挂载。
    if not _is_relative_to(spec.workspace, spec.owner_home):
        writable_workspace = spec.write_roots is None or any(
            _is_relative_to(spec.workspace, root) for root in write_roots
        )
        visible_from_read_root = any(
            _is_relative_to(spec.workspace, root) for root in read_roots
        )
        if not visible_from_read_root:
            argv += [
                "--bind" if writable_workspace else "--ro-bind",
                str(spec.workspace),
                str(spec.workspace),
            ]
    # 最后覆盖结构化写根。这样只读源码树里可以有一个明确获批的构建/输出子目录，
    # 而不会把整个只读父目录升级为可写。
    _append_write_scope_mounts(argv, write_roots, spec.write_scope_denied_roots)
    # Broad owner-home write access must not include host-authoritative policy and ledgers.
    # Apply these mounts after writable roots so the more specific read-only paths win.
    if spec.scratch_root is None:  # 一次性文件夹没有下一条命令，脚本自己还要往里写结果
        _protect_bwrap_tmp(argv, tmp_root, canonical_tmp)
    _append_readonly_mounts(argv, spec.read_only_paths)
    # 无论 owner home 当前是 rw 还是 ro，都把需要真人确认的长期人格文件明确覆盖成
    # 只读挂载。update_persona 在宿主进程执行，不走 shell，确认后的正式写入仍可完成。
    _append_hidden_mounts(argv, spec.hidden_paths)
    argv += ["--chdir", str(spec.workspace)]
    return argv


# LLM: allowlist 不得隐式重开 cwd；metadata_ancestor仅允许已授权根的祖先作为cwd，平台只给元数据/空目录脚手架，不授予目录内容读取。
#   单个根解析失败（启动前被删、权限变化）只当它不覆盖 cwd，由调用方给结构化拒绝，不抛未处理异常（3a 终审补）。
# 函数用途: 判断工作目录是否已经包含在系统、只读授权或写根中，只读文件系统事实，不新授权限。
def allowlisted_directory(path: Path, roots: tuple[Path, ...], *, metadata_ancestor: bool = False) -> bool:
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    return any(_is_relative_to(resolved, root) or (metadata_ancestor and _is_relative_to(root, resolved))
               for root in _resolved_existing_roots(roots))


# LLM: 只做 strict 解析并跳过解析失败的根；不放宽任何根，结果只会让覆盖判定更严。
# 函数用途: 把根列表解析成真实路径，删掉已不存在或无法解析的根。
def _resolved_existing_roots(roots: tuple[Path, ...]) -> tuple[Path, ...]:
    resolved: list[Path] = []
    for root in roots:
        try:
            resolved.append(Path(root).expanduser().resolve(strict=True))
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    return tuple(resolved)


# LLM: allowlist 从空 tmpfs 根搭视图，不挂宿主 /；只读系统/授权根与显式写根分层覆盖，别名只恢复获准入口。
#   Layer 3 出站 socket 目录要到 build_bwrap_argv 末尾（--remount-ro / 之后）才 --ro-bind，它的挂载点须先进脚手架，
#   否则 bwrap 要在只读根上建目录（EROFS）而启动失败；无出站目录时脚手架与 argv 逐字节不变。
# 函数用途: 构造 B7 有限读 bwrap 视图，未列出的宿主目录不会进入插件进程。
def _allowlist_root_argv(bwrap: str, spec: SandboxSpec) -> list[str]:
    if spec.write_roots is None or not spec.system_read_roots:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: ALLOWLIST_ROOTS_UNAVAILABLE")
    mount_roots = (*spec.system_read_roots, *spec.public_ro_roots,
                   *spec.write_roots, *spec.hidden_paths, *spec.read_only_paths)
    if spec.credential_rpc is not None:
        mount_roots = (*mount_roots, spec.credential_rpc.parent)
    if spec.egress_socket_dir is not None:
        mount_roots = (*mount_roots, spec.egress_socket_dir)
    argv = [
        bwrap, "--die-with-parent", "--unshare-pid", "--unshare-uts", "--unshare-ipc",
        "--share-net" if spec.network_access else "--unshare-net", "--new-session", "--tmpfs", "/",
    ]
    _append_allowlist_scaffold(argv, mount_roots)
    argv += ["--dev", "/dev", *_proc_mount_args()]
    _append_allowlist_system_mounts(argv, spec.system_read_roots)
    for root in _normalized_roots(spec.public_ro_roots, preserve_nested=True):
        if root.exists():
            argv += ["--ro-bind", str(root), str(root)]
    _append_write_scope_mounts(argv, _normalized_roots(spec.write_roots, preserve_nested=bool(spec.write_scope_denied_roots)), spec.write_scope_denied_roots)
    _append_allowlist_symlink_aliases(argv, spec)
    _append_hidden_mounts(argv, spec.hidden_paths)
    _append_readonly_mounts(argv, spec.read_only_paths)
    argv += ["--remount-ro", "/", "--chdir", str(spec.workspace)]
    return argv


# LLM: 空根没有宿主祖先目录；先创建绑定点和 /dev、/proc、/tmp 的骨架，内容仍由后续精确挂载决定。
# 函数用途: 为有限读 bwrap 挂载准备最少的目录入口，不复制未授权父目录内容。
def _append_allowlist_scaffold(argv: list[str], roots: tuple[Path, ...]) -> None:
    directories = {Path("/dev"), Path("/proc"), Path("/tmp")}
    for raw in roots:
        path = Path(raw).expanduser().absolute()
        target = path if path.is_dir() else path.parent
        directories.add(target)
        directories.update(target.parents)
    for directory in sorted(directories, key=lambda item: (len(item.parts), str(item))):
        if directory != Path("/"):
            argv += ["--dir", str(directory)]


# LLM: 系统目录 symlink 以已解析来源挂到空 root 的原始位置和真实位置，避免把符号链接当作 mount destination。
# 函数用途: 将平台系统根挂为只读，并保留系统命令使用的标准目录别名。
def _append_allowlist_system_mounts(argv: list[str], roots: tuple[Path, ...]) -> None:
    mounts: list[tuple[Path, Path]] = []
    for raw in roots:
        original = Path(raw).expanduser().absolute()
        try:
            resolved = original.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not resolved.is_dir():
            continue
        mounts.extend(((resolved, resolved), (resolved, original)))
    for source, target in dict.fromkeys(mounts):
        argv += ["--ro-bind", str(source), str(target)]


# LLM: root 已按 realpath 只读挂载时，只在更宽的已挂目录未包含别名的情况下补 --symlink，避免覆盖系统目录自带入口。
# 函数用途: 恢复显式 R/W/E symlink 根，同时不重复创建已由系统或授权父目录带入的别名。
def _append_allowlist_symlink_aliases(argv: list[str], spec: SandboxSpec) -> None:
    roots = (*spec.public_ro_roots, *(spec.write_roots or ()))
    mounted_directories = [
        root for root in (*spec.system_read_roots, *_normalized_roots(spec.public_ro_roots, preserve_nested=True),
                          *_normalized_roots(spec.write_roots))
        if Path(root).is_dir()
    ]
    for target, alias in _symlink_root_aliases(roots):
        alias_path = Path(alias).expanduser().absolute()
        if any(_lexically_within(alias_path, Path(root).expanduser().absolute()) for root in mounted_directories):
            continue
        argv += ["--symlink", str(target), str(alias)]


# LLM: 只比较POSIX词法字符串，不resolve别名，不通过高频ValueError判断普通不包含。
# 函数用途: 快速判断挂载路径层级，区分兄弟前缀、相对路径和双斜杠根。
def _lexically_within(path: Path, root: Path) -> bool:
    return _str_lexically_within(os.fspath(path), os.fspath(root))


# LLM: 纯字符串词法包含判断，语义与 _lexically_within 完全一致，避免高频构造或转换 Path 对象。
# 函数用途: 直接在 POSIX 路径字符串上判断层级包含关系。
def _str_lexically_within(sp: str, sr: str) -> bool:
    if sp == sr:
        return True
    if sr == '/':
        return sp.startswith('/') and not sp.startswith('//')
    if sr == '//':
        return sp.startswith('//')
    if sr == '.':
        return not sp.startswith('/')
    return sp.startswith(sr) and sp[len(sr):len(sr) + 1] == '/'


# LLM: 纯字符串词法祖先序列，与 tuple(str(p) for p in Path(s).parents) 严格等价，不触发 pathlib 对象分配。
# 函数用途: 返回 POSIX 路径字符串的全部词法父路径字符串。
def _str_parents(s: str) -> tuple[str, ...]:
    if s in ("/", "//", ".", ""):
        return ()
    res: list[str] = []
    if s.startswith("//") and not s.startswith("///"):
        root, prefix, body = "//", "//", s[2:].strip("/")
    elif s.startswith("/"):
        root, prefix, body = "/", "/", s.lstrip("/")
    else:
        root, prefix, body = ".", "", s.strip("/")
    while "/" in body:
        body = body.rsplit("/", 1)[0].rstrip("/")
        if body:
            res.append(prefix + body)
    res.append(root)
    return tuple(res)


# LLM: 等于 _str_parents(s) 的第一项。规范绝对路径直接切掉最后一段，其余写法仍由原函数裁决。
# 函数用途: 返回最近一级词法父路径字符串，没有上级时返回 None。
def _str_parent(s: str) -> str | None:
    cut = s.rfind("/")
    if cut > 0 and s[0] == "/" and cut < len(s) - 1 and "//" not in s:
        return s[:cut]
    parents = _str_parents(s)
    return parents[0] if parents else None


# LLM: 整根只读后再挂新的 /dev、/proc，最后逐个可写绑定 write_roots；受保护只读路径最后覆盖。不挂私有 /tmp：
#   owner home 或工作区可能就在 /tmp 下（测试与部分部署），tmpfs 会把它们整个盖住；需要临时文件的进程应由调用方把
#   TMPDIR 指到某个写根里。不收窄读范围、不隔离网络，只防改写——这是插件进程试点的边界，不能替代 owner 墙形态。
# 函数用途: 构造"整个文件系统只读、个别目录可写"的 bwrap 参数。
def _read_only_root_argv(bwrap: str, spec: SandboxSpec) -> list[str]:
    argv = [
        bwrap, "--die-with-parent", "--unshare-pid", "--unshare-uts", "--unshare-ipc",
        "--share-net" if spec.network_access else "--unshare-net", "--new-session",
        "--ro-bind", "/", "/", "--dev", "/dev", *_proc_mount_args(),
    ]
    _append_hidden_root_remounts(argv, spec)
    _append_write_scope_mounts(argv, _normalized_roots(spec.write_roots, preserve_nested=bool(spec.write_scope_denied_roots)), spec.write_scope_denied_roots)
    _append_symlink_aliases(argv, spec)
    _append_readonly_mounts(argv, spec.read_only_paths)
    argv += ["--chdir", str(spec.workspace)]
    return argv


# LLM: B7 hide_home 保留原行为：private_read_roots 并入 hidden_paths 后先 tmpfs 覆盖，再挂回工作目录与授权读根；
#   符号链接别名以 --symlink 重建，写根仍按原权限挂回。allowlist 独立走 _allowlist_root_argv，不修改本路径。
# 函数用途: 在 hide_home 的整根只读视图里隐藏指定根，再恢复插件工作目录和授权读根。
def _append_hidden_root_remounts(argv: list[str], spec: SandboxSpec) -> None:
    hidden = _normalized_roots(spec.hidden_paths)
    if not hidden:
        return
    for root in hidden:
        if root.is_dir():
            argv += ["--tmpfs", str(root)]
    reexpose = (spec.workspace, *_normalized_roots(
        spec.public_ro_roots, preserve_nested=spec.preserve_public_read_root_aliases
    ))
    for path in reexpose:
        if path.exists():
            argv += ["--ro-bind", str(path), str(path)]


# 收窄读需要恢复每个授权别名，写入遇到祖先禁令时也须保留子根。
def _normalized_roots(raw_roots: tuple[Path, ...] | None, *, preserve_nested: bool = False) -> tuple[Path, ...]:
    if raw_roots is None:
        return ()
    roots: list[Path] = []
    for raw in raw_roots:
        try:
            root = Path(raw).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if preserve_nested:
            if root not in roots:
                roots.append(root)
            continue
        # 已开放父根时不重复挂子根；遇到更宽父根则替换已有子根。
        if any(_is_relative_to(root, existing) for existing in roots):
            continue
        roots = [existing for existing in roots if not _is_relative_to(existing, root)]
        roots.append(root)
    return tuple(roots)


# LLM: 仅恢复明确授权根；途中目录含软链接时，即使终端文件不是 symlink 也须恢复原始入口。
#   直接指向同一获准 realpath 绕过中间目录链，不挂父目录或兄弟数据，不推导新读根。
# 函数用途: 找出授权根真实目标与原始入口，不再仅检查最后一个节点是否为软链接。
def _symlink_root_aliases(raw_roots: tuple[Path, ...]) -> tuple[tuple[Path, Path], ...]:
    aliases: list[tuple[Path, Path]] = []
    for raw in raw_roots:
        try:
            alias = Path(raw).expanduser().absolute()
            target = alias.resolve(strict=True)
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        if alias != target and (target, alias) not in aliases:
            aliases.append((target, alias))
    return tuple(aliases)


# LLM: --symlink 只补回 policy 明确授权的入口；必须在目标根挂载后、最后只读覆盖前执行。
# 函数用途: 在收窄读 bwrap 视图里恢复 R/W/E 根的 symlink 名称，不把别名父目录挂进沙箱。
def _append_symlink_aliases(argv: list[str], spec: SandboxSpec) -> None:
    if not spec.preserve_public_read_root_aliases:
        return
    roots = (*spec.public_ro_roots, *(spec.write_roots or ()))
    for target, alias in _symlink_root_aliases(roots):
        argv += ["--symlink", str(target), str(alias)]


# LLM: 普通拒写只收紧已可见的同源挂载，不能增加读权；祖先RO重挂保留已有效的隐藏与窄授权，不创建宿主文件。
# 函数用途: 把本次允许与禁止范围按路径具体程度编译成 Linux 挂载顺序。
def _append_write_scope_mounts(
    argv: list[str], allowed: tuple[Path, ...], forbidden: tuple[Path, ...],
) -> None:
    for root, writable in ordered_write_scope_roots(allowed, forbidden):
        if not root.exists():
            continue
        if writable:
            argv += ["--bind", str(root), str(root)]
        elif _scope_readonly_mount_visible(root, argv):
            _append_mount_preserving_children(argv, ("--ro-bind", str(root), str(root)))


# LLM: 只消费本次已发mount的最终覆盖；空根、tmpfs、异源和symlink不能授权真实宿主源，根目录不能由禁止规则重挂。
# 函数用途: 判断普通只读限制是否会保持既有可见范围，而非重露隐藏或未挂载目录。
def _scope_readonly_mount_visible(path: Path, argv: list[str]) -> bool:
    if path == Path(path.anchor):
        return False
    mount = _effective_mount(path, _mount_snapshot(argv))
    return mount is not None and not mount.alias and mount.source == mount.target


# LLM: 只按宿主策略的瞬时后缀判定；try-bind仅容忍源在exec前消失，存在时仍必须只读，不扩大持久路径例外。
# 函数用途: 识别SQLite侧车和宿主锁文件，避免删除竞态中止整个bwrap启动。
def _is_ephemeral_readonly_sidecar(path: Path) -> bool:
    return path.name.endswith((*SQLITE_SIDECAR_SUFFIXES, HOST_STATE_LOCK_SUFFIX))


# LLM: 识别landlock_launcher和原生helper的前置分隔符，不把用户命令内部的--当成挂载区结尾。
# 函数用途: 返回bwrap挂载选项的扫描上界下标，隔离--之后的用户命令参数。
def _bwrap_mount_limit(argv: list[str]) -> int:
    if "--" not in argv:
        return len(argv)
    first = argv.index("--")
    helper = find_sandbox_helper()
    wrapped = any("landlock_launcher" in str(item) for item in argv[:first]) or bool(helper and argv[:1] == [helper])
    start = first + 1 if wrapped else 0
    return argv.index("--", start) if "--" in argv[start:] else len(argv)


# 只有 bwrap 的实际失败源或完整目标路径才能触发重试，不能用路径子串匹配。
def _sidecar_retry_matches(line: str, source: str, target: str) -> bool:
    source_failure = "bwrap: Can't find source path "
    bind_failure = "bwrap: Can't bind mount "
    if line.startswith(source_failure):
        return line.startswith(f"{source_failure}{source}: ")
    if line.startswith(bind_failure):
        return (line.startswith(f"{bind_failure}/oldroot{source} on ")
                or f" on /newroot{target}: " in line)
    return False


# 只裁剪已确认失败的瞬时 try-bind；隐私遮罩及其他硬挂载失败均须原样返回。
def prune_transient_bwrap_sidecar_mounts(argv: list[str], stderr: str) -> list[str] | None:
    errors = tuple(line for line in stderr.splitlines() if line.startswith("bwrap: "))
    if not errors:
        return None
    limit = _bwrap_mount_limit(argv)
    if any("bwrap:" in str(item) for item in argv[limit + 1:]):
        return None
    # 遮罩的源是 /dev/null，失败来自目标而非侧车源消失，不能归因给同一目标的 try-bind。
    for index in range(limit - 2):
        if argv[index:index + 2] != ["--ro-bind", HIDDEN_FILE_MASK_SOURCE]:
            continue
        target = argv[index + 2]
        if any(line.startswith(
            f"bwrap: Can't bind mount /oldroot{HIDDEN_FILE_MASK_SOURCE} on /newroot{target}: "
        ) for line in errors):
            return None
    pruned: list[str] = []
    matched_stderr = False
    index = 0
    while index < limit:
        if index + 2 < limit and argv[index] == '--ro-bind-try':
            source, target = argv[index + 1:index + 3]
            if _is_ephemeral_readonly_sidecar(Path(source)):
                matched = any(_sidecar_retry_matches(line, source, target) for line in errors)
                matched_stderr = matched_stderr or matched
                if matched or not Path(source).exists():
                    index += 3
                    continue
        pruned.append(argv[index])
        index += 1
    pruned.extend(argv[limit:])
    return pruned if matched_stderr and len(pruned) < len(argv) else None


# LLM: 只删最终 argv 中可证明不改视图的同源瞬时侧车 try-bind：其后有确定生效的同位/祖先挂载（如最终隐藏 tmpfs）把它整体盖住，
#   或它之前的有效覆盖是同源硬 RO 祖先；名下另有挂载、父目录可写或异源时一律保留逐项只读，try 失败仍走裁剪重试。
# 函数用途: 省略父目录已只读或已隐藏的数据库侧车/锁文件挂载，减少 exec 前侧车消失导致的 bwrap 失败与重试。
def _without_redundant_sidecar_mounts(argv: list[str]) -> list[str]:
    mounts: list[tuple[int, str, str, tuple[str, ...]]] = []
    for index, flag in enumerate(argv):
        if flag in {"--bind", "--ro-bind", "--ro-bind-try", "--dev-bind", "--symlink"}:
            mounts.append((index, flag, os.fspath(Path(argv[index + 2])), tuple(argv[index:index + 3])))
        elif flag in {"--tmpfs", "--proc", "--dev"}:
            mounts.append((index, flag, os.fspath(Path(argv[index + 1])), ()))
    candidates = {position for position, (_, flag, target, arguments) in enumerate(mounts)
                  if flag == "--ro-bind-try" and os.fspath(Path(arguments[1])) == target
                  and _is_ephemeral_readonly_sidecar(Path(target))}
    if not candidates:
        return argv
    # 任何挂载（含 try/symlink）落在侧车名之下时，省略会改变其挂载点所在文件系统，保守保留。
    nested = {parent for _, _, target, _ in mounts for parent in _str_parents(target)}
    # 后发 try-bind 源缺失会被 bwrap 跳过，symlink 不是挂载，二者都不能证明盖住了先前侧车。
    shadowed: set[int] = set()
    covered_later: set[str] = set()
    for position in range(len(mounts) - 1, -1, -1):
        _, flag, target, _ = mounts[position]
        if position in candidates and (target in covered_later
                                       or any(parent in covered_later for parent in _str_parents(target))):
            shadowed.add(position)
        if flag in {"--bind", "--ro-bind", "--dev-bind", "--tmpfs", "--proc", "--dev"}:
            covered_later.add(target)
    removed: set[int] = set()
    latest: dict[str, int] = {}
    for position, (index, _, target, _) in enumerate(mounts):
        if position in candidates and target not in nested:
            cover = max((latest.get(path, -1) for path in (target, *_str_parents(target))), default=-1)
            _, cover_flag, cover_target, cover_arguments = mounts[cover] if cover >= 0 else (0, "", "", ())
            same_source_readonly_parent = (cover_flag == "--ro-bind" and cover_target != target
                                           and os.fspath(Path(cover_arguments[1])) == cover_target)
            if position in shadowed or same_source_readonly_parent:
                removed.update(range(index, index + 3))
                continue
        latest[target] = position
    return [value for index, value in enumerate(argv) if index not in removed] if removed else argv


# LLM: 缺失项快跳；瞬时侧车try-bind容忍exec前删除，持久路径仍硬RO；列表追加同次投影，有效同源硬RO祖先才覆盖去重，不跨调用缓存权限。
# 函数用途: 将存在的绝对保护路径只读覆盖到沙箱，省略精确或祖先仍生效的重复挂载。
def _append_readonly_mounts(argv: list[str], paths: tuple[Path, ...]) -> None:
    seen: set[str] = set()
    mounts: list[_MountProjection] = list(_mount_snapshot(argv))
    latest_at_target: dict[str, int] = {}
    latest_in_subtree: dict[str, int] = {}
    for idx, mount in enumerate(mounts):
        _record_mount_overlap_index(os.fspath(mount.target), idx, latest_at_target, latest_in_subtree)
    resolved_parents: dict[Path, Path] = {}
    for raw in paths:
        try:
            path = raw.expanduser()
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                path = path.resolve(strict=False)
                if not path.exists():
                    continue
            else:
                parent = path.parent
                resolved_parent = resolved_parents.get(parent)
                if resolved_parent is None:
                    resolved_parent = parent.resolve(strict=False)
                    resolved_parents[parent] = resolved_parent
                path = resolved_parent / path.name if path.name else resolved_parent
        except (OSError, RuntimeError):
            continue
        path_str = os.fspath(path)
        if path_str in seen:
            continue
        seen.add(path_str)
        flag = '--ro-bind-try' if _is_ephemeral_readonly_sidecar(path) else '--ro-bind'
        arguments = (flag, path_str, path_str)
        if _readonly_mount_unchanged_indexed(path_str, arguments, mounts, latest_at_target, latest_in_subtree):
            continue
        argv.extend(arguments)
        idx = len(mounts)
        mounts.append(_MountProjection(path, path, arguments=arguments))
        _record_mount_overlap_index(path_str, idx, latest_at_target, latest_in_subtree)


# LLM: 仅在单次只读挂载追加循环内维护目标与祖先最新下标，等价于逆序扫描完整挂载列表的首个词法交叠项。
# 函数用途: 记录一条挂载在当前挂载表中的精确位置与祖先子树位置，避免成千路径逐条逆序全表扫描。
def _record_mount_overlap_index(
    target_str: str,
    index: int,
    latest_at_target: dict[str, int],
    latest_in_subtree: dict[str, int],
) -> None:
    latest_at_target[target_str] = index
    latest_in_subtree[target_str] = index
    for parent_str in _str_parents(target_str):
        latest_in_subtree[parent_str] = index


# LLM: 按精确路径和子树的最新下标定位最后一个交叠挂载。
# 函数用途: 用路径深度级查表判断只读保护路径是否已被同次挂载覆盖且未发生子挂载变更。
def _readonly_mount_unchanged_indexed(
    path_str: str,
    arguments: tuple[str, str, str],
    mounts: Sequence[_MountProjection],
    latest_at_target: dict[str, int],
    latest_in_subtree: dict[str, int],
) -> bool:
    idx = latest_in_subtree.get(path_str, -1)
    for parent_str in _str_parents(path_str):
        parent_idx = latest_at_target.get(parent_str, -1)
        if parent_idx > idx:
            idx = parent_idx
    if idx < 0:
        return False
    mount = mounts[idx]
    target_str = os.fspath(mount.target)
    if target_str == path_str and mount.arguments == arguments:
        return True
    return (
        arguments == ("--ro-bind", path_str, path_str)
        and _str_lexically_within(path_str, target_str)
        and not mount.writable
        and not mount.alias
        and mount.arguments == ("--ro-bind", target_str, target_str)
    )


# LLM: 对非软链接隐藏目录复用已解析父目录，避免对每个Owner的托管子目录重复逐级realpath；软链接仍完整resolve并核验目标为目录。
# 函数用途: 将存在的隐藏目录候选解析为规范路径字符串，不存在或非目录时返回None。
def _resolve_existing_hidden_dir(raw: Path, resolved_parents: dict[Path, Path]) -> str | None:
    try:
        candidate = Path(raw).expanduser()
        st = candidate.lstat()
        if stat.S_ISLNK(st.st_mode):
            resolved = candidate.resolve(strict=False)
            return os.fspath(resolved) if resolved.is_dir() else None
        if not stat.S_ISDIR(st.st_mode):
            return None
        parent = candidate.parent
        resolved_parent = resolved_parents.get(parent)
        if resolved_parent is None:
            resolved_parent = parent.resolve(strict=False)
            resolved_parents[parent] = resolved_parent
        path = resolved_parent / candidate.name if candidate.name else resolved_parent
        return os.fspath(path)
    except (OSError, RuntimeError):
        return None


# LLM: H2：宿主托管存储对模型命令隐藏。只盖已存在的目录（宿主按 owner 布局列出），排在所有挂载之后才能压过可写父目录；
#   --tmpfs 换成空目录、--remount-ro 让它只读，写进去也不会落到真实存储。改动须同步 test_host_managed_store_access.py。
# 函数用途: 在 bwrap 参数末尾用只读空目录盖住要隐藏的宿主托管存储。
def _append_hidden_mounts(argv: list[str], paths: tuple[Path, ...]) -> None:
    seen: set[str] = set()
    resolved_parents: dict[Path, Path] = {}
    for raw in paths:
        path_str = _resolve_existing_hidden_dir(raw, resolved_parents)
        if path_str is None or path_str in seen:
            continue
        seen.add(path_str)
        argv += ["--tmpfs", path_str, "--remount-ro", path_str]


# 宿主独占单文件的只读遮罩来源；启动校验按 (--ro-bind, 本来源, 位置) 精确三元组识别最终遮罩。
HIDDEN_FILE_MASK_SOURCE = "/dev/null"


# LLM: 目录仍由 tmpfs 隐藏；普通文件只在其 canonical 名称及同次非别名 bind 仍暴露宿主内容的位置逐个遮罩，不挂父目录、不放宽既有挂载。
# 函数用途: 计算宿主独占普通文件的精确遮罩参数，调用方须排在全部业务挂载、最终保护与人格占位之后、--chdir 之前。
def _hidden_file_masks(argv: list[str], paths: tuple[Path, ...]) -> list[str]:
    # Exact single-file masks for host-exclusive regular files at every location a host bind still exposes.
    files: list[Path] = []
    for raw in paths:
        candidate = Path(raw).expanduser()
        try:
            if candidate.is_file():
                files.append(candidate.resolve(strict=True))
        except (OSError, RuntimeError):
            continue
    if not files:
        return []
    mounts = _mount_snapshot(argv)
    bindings = tuple((mount.source.resolve(strict=False), mount.target)
                     for mount in mounts if mount.source is not None and not mount.alias)
    masks: list[str] = []
    seen: set[str] = set()
    for source in dict.fromkeys(files):
        locations = {source, *(target / source.relative_to(root)
                               for root, target in bindings if source.is_relative_to(root))}
        for location in sorted(locations):
            mount = _effective_mount(location, mounts)
            text = os.fspath(location)
            # Unmounted, tmpfs/proc/dev and symlink-alias locations do not expose host content.
            if mount is None or mount.source is None or mount.alias or text in seen:
                continue
            seen.add(text)
            masks += ["--ro-bind", HIDDEN_FILE_MASK_SOURCE, text]
    return masks


# LLM: 所有 POSIX shell 命令都必须经此入口，保证管道任一阶段失败会成为命令失败。
# 函数用途: 找到 bash 并构造开启 pipefail 的 argv；缺失时明确拒绝而非静默退回 /bin/sh。
def strict_posix_shell_argv(command: str) -> list[str]:
    """构造严格 POSIX shell argv，避免 ``pytest | tail`` 被末段退出码伪装成成功。"""
    bash = next(
        (candidate for candidate in ("/bin/bash", "/usr/bin/bash") if Path(candidate).is_file()),
        shutil.which("bash"),
    )
    if not bash:
        raise SandboxUnavailable("STRICT_SHELL_NOT_FOUND:需要 bash -o pipefail")
    return [bash, "-o", "pipefail", "-c", command]


# LLM: ShellTool 前后台执行都必须经这个包装入口，返回 argv 后调用方必须 shell=False。
# 函数用途: 把用户命令包装成在 bwrap 中执行的严格 bash 命令。
def wrap_shell_command(command: str, spec: SandboxSpec) -> list[str]:
    """把命令包进 bwrap，并让任一管道阶段失败都返回非零。"""
    return [*build_bwrap_argv(spec), "--", *strict_posix_shell_argv(command)]


# LLM: owner-scoped shell 必须把此异常转换为 SANDBOX_UNAVAILABLE，禁止捕获后直跑。
# 类用途: 表示节点缺少可用隔离能力，调用方应拒绝本次命令或阻止 worker 启动。
class SandboxUnavailable(RuntimeError):
    """bwrap 不可用或未通过安全自检；owner-scoped 调用方必须拒绝执行。"""


class MissingMemoryMount(SandboxUnavailable):
    """缺失的文件不能让 bwrap 在真实用户目录创建空挂载点。"""


def _bwrap_binary_stat_key(bwrap: str) -> tuple[str, int, int, int, int] | None:
    try:
        st = os.stat(bwrap)
    except OSError:
        return None
    resolved = os.path.realpath(bwrap)
    return (resolved, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))


# 函数用途: 清空 bwrap 二进制版本探测的内存条目，供测试环境隔离使用。
def _reset_bwrap_binary_probe_state() -> None:
    with _bwrap_binary_probe_lock:
        _bwrap_binary_probe_entries.clear()
        _bwrap_credential_probe_entries.clear()


def require_bwrap_credential_support(bwrap_path: str | None = None, *, timeout: float = 5.0) -> str:
    """核验实际使用的 bwrap 二进制支持 --ro-bind-data 与 --perms，不支持时在 spawn 前失败关闭。"""
    bwrap = bwrap_path or find_bwrap()
    if not bwrap:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: BWRAP_NOT_FOUND")
    stat_key = _bwrap_binary_stat_key(bwrap)
    if stat_key is not None:
        with _bwrap_binary_probe_lock:
            cached = _bwrap_credential_probe_entries.get(stat_key)
            if cached is True:
                _bwrap_credential_probe_entries.move_to_end(stat_key)
                return bwrap
    try:
        completed = spawn_run(
            [bwrap, "--help"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxUnavailable(f"SANDBOX_UNAVAILABLE: BWRAP_CREDENTIAL_PROBE_FAILED:{exc}") from exc
    help_text = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    supported = (
        completed.returncode == 0
        and "--ro-bind-data" in help_text
        and "--perms" in help_text
    )
    if not supported:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: BWRAP_CREDENTIAL_BIND_UNSUPPORTED")
    if stat_key is not None and _bwrap_binary_stat_key(bwrap) == stat_key:
        with _bwrap_binary_probe_lock:
            _bwrap_credential_probe_entries[stat_key] = True
            _bwrap_credential_probe_entries.move_to_end(stat_key)
            while len(_bwrap_credential_probe_entries) > 16:
                _bwrap_credential_probe_entries.popitem(last=False)
    return bwrap


def _credential_file_bwrap_mounts(bwrap_path: str | None, credential_file: object | None) -> list[str]:
    """在沙箱私有 /dev/shm 内为当前进程挂载 0600 只读凭据文件视图，绝不挂入宿主凭据目录。"""
    if credential_file is None:
        return []
    bwrap = require_bwrap_credential_support(bwrap_path)
    if not bwrap:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: BWRAP_NOT_FOUND")
    read_fd = getattr(credential_file, "read_fd", None)
    target = str(getattr(credential_file, "child_mount", None) or getattr(credential_file, "env_path", "") or "")
    target_path = Path(target)
    if (
        type(read_fd) is not int
        or read_fd < 3
        or not target.startswith("/dev/shm/")
        or ".." in target_path.parts
        or target_path.parent == Path("/dev/shm")
    ):
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: CREDENTIAL_FD_MOUNT_SPEC_INVALID")
    parent_dir = os.fspath(target_path.parent)
    return [
        "--tmpfs",
        "/dev/shm",
        "--dir",
        parent_dir,
        "--tmpfs",
        parent_dir,
        "--perms",
        "0600",
        "--ro-bind-data",
        str(read_fd),
        target,
        "--remount-ro",
        parent_dir,
    ]


# LLM: 版本读取只证明二进制可加载；full probe 还必须执行 namespace/mount 行为验证。
# 函数用途: 执行 bwrap --version，按 stat 键记忆成功结果，并把加载失败转换成结构化 readiness。
def _probe_binary(bwrap: str, *, timeout: float) -> SandboxReadiness:
    stat_key = _bwrap_binary_stat_key(bwrap)
    if stat_key is not None:
        with _bwrap_binary_probe_lock:
            recorded = _bwrap_binary_probe_entries.get(stat_key)
            if recorded is not None:
                _bwrap_binary_probe_entries.move_to_end(stat_key)
                return recorded if recorded.bwrap_path == bwrap else replace(recorded, bwrap_path=bwrap)
    try:
        result = spawn_run(
            [bwrap, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return SandboxReadiness(
            False,
            "BWRAP_BINARY_UNUSABLE",
            f"bwrap 二进制无法启动:{exc}",
            bwrap_path=bwrap,
        )
    version = (result.stdout or result.stderr).strip()
    if result.returncode != 0:
        return SandboxReadiness(
            False,
            "BWRAP_VERSION_FAILED",
            f"bwrap --version 退出码 {result.returncode}",
            bwrap_path=bwrap,
            version=version,
        )
    readiness = SandboxReadiness(
        True,
        "SANDBOX_BINARY_READY",
        "bwrap 二进制可启动",
        bwrap_path=bwrap,
        version=version,
        checks=("binary",),
    )
    if stat_key is not None and _bwrap_binary_stat_key(bwrap) == stat_key:
        with _bwrap_binary_probe_lock:
            _bwrap_binary_probe_entries[stat_key] = readiness
            _bwrap_binary_probe_entries.move_to_end(stat_key)
            while len(_bwrap_binary_probe_entries) > 16:
                _bwrap_binary_probe_entries.popitem(last=False)
    return readiness


# LLM: probe 失败统一复用 binary provenance，避免各分支丢失版本和已完成检查证据。
# 函数用途: 构造带 bwrap 路径、版本和前序 checks 的失败 readiness。
def _probe_failure(
    code: str,
    detail: str,
    *,
    bwrap: str,
    binary: SandboxReadiness,
) -> SandboxReadiness:
    return SandboxReadiness(
        False,
        code,
        detail,
        bwrap_path=bwrap,
        version=binary.version,
        checks=binary.checks,
    )


# LLM: 这里执行真实 namespace/mount 验收；临时路径和哨兵只活在一次 probe 内。
# 函数用途: 在给定临时根目录运行 bwrap，验证 owner 写入及隔离外文件不可见。
def _probe_isolation(
    probe_root: Path,
    *,
    bwrap: str,
    binary: SandboxReadiness,
    timeout: float,
) -> SandboxReadiness | None:
    owner_home = probe_root / "owner"
    owner_home.mkdir()
    outside = probe_root / "outside-sentinel"
    outside.write_text("must-not-be-visible", encoding="utf-8")
    marker = owner_home / "probe-ok"
    command = (
        "set -eu; printf sandbox-ready > ./probe-ok; "
        f"test ! -e {shlex.quote(str(outside))}; test ! -e /etc/passwd"
    )
    argv = wrap_shell_command(
        command,
        SandboxSpec(owner_home=owner_home, workspace=owner_home, bwrap_path=bwrap),
    )
    result = spawn_run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        output = (result.stderr or result.stdout).strip()[-1000:]
        return _probe_failure(
            "BWRAP_ISOLATION_FAILED",
            f"bwrap 隔离自检失败(exit={result.returncode}):{output}",
            bwrap=bwrap,
            binary=binary,
        )
    if not marker.exists() or marker.read_text(encoding="utf-8") != "sandbox-ready":
        return _probe_failure(
            "BWRAP_WRITE_CHECK_FAILED",
            "沙箱未能在 owner home 写入自检标记",
            bwrap=bwrap,
            binary=binary,
        )
    return None


# LLM: TemporaryDirectory 生命周期单独封装，避免 probe 主裁决函数堆叠 with/if 嵌套。
# 函数用途: 创建一次性 probe 根目录并返回隔离检查失败；通过时返回 None。
def _probe_temporary_root(
    *,
    bwrap: str,
    binary: SandboxReadiness,
    timeout: float,
) -> SandboxReadiness | None:
    with tempfile.TemporaryDirectory(prefix="my-agent-sandbox-") as tmp:
        return _probe_isolation(Path(tmp), bwrap=bwrap, binary=binary, timeout=timeout)


# LLM: 这是生产执行节点的真实隔离验收，不得退化成 exists()/--version 检查。
#   自测只在临时目录写 marker，不读用户数据，也不发网络请求。
# 函数用途: 验证 bwrap 真能创建隔离环境、写自己的目录且看不到隔离外哨兵文件。
def probe_sandbox(
    *,
    bwrap_path: str | None = None,
    binary_only: bool = False,
    timeout: float = 8.0,
) -> SandboxReadiness:
    bwrap = bwrap_path or find_bwrap()
    if not bwrap:
        return SandboxReadiness(
            False,
            "BWRAP_NOT_FOUND",
            f"当前执行环境不支持 bwrap:{platform.system()}/{platform.machine()}",
        )
    binary = _probe_binary(bwrap, timeout=timeout)
    if not binary.ready or binary_only:
        return binary
    try:
        failure = _probe_temporary_root(bwrap=bwrap, binary=binary, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _probe_failure(
            "BWRAP_ISOLATION_ERROR",
            f"bwrap 隔离自检异常:{exc}",
            bwrap=bwrap,
            binary=binary,
        )
    if failure:
        return failure
    return SandboxReadiness(
        True,
        "SANDBOX_READY",
        "bwrap 文件与进程隔离自检通过",
        bwrap_path=bwrap,
        version=binary.version,
        checks=("binary", "namespace", "owner_write", "outside_hidden", "host_etc_hidden"),
    )


# LLM: worker 启动和其他强隔离入口调用本函数形成 fail-closed 硬门；异常文本只诊断，
#   调用方不得捕获后继续执行用户命令。
# 函数用途: 要求当前节点通过完整 sandbox 自检，否则抛出明确异常阻止启动或执行。
def require_sandbox_ready() -> SandboxReadiness:
    report = probe_sandbox()
    if not report.ready:
        raise SandboxUnavailable(f"{report.code}:{report.detail}")
    return report


# LLM: 此 CLI 是镜像构建、worker startupProbe、人工诊断共用入口，不是模型工具。
# 函数用途: 输出 sandbox readiness JSON，并用退出码表达节点是否可以执行用户命令。
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查当前执行节点的 bwrap sandbox 是否可用")
    parser.add_argument("--binary-only", action="store_true", help="只验证二进制能启动，不创建隔离环境")
    parser.add_argument("--quiet", action="store_true", help="不输出 JSON，只返回退出码")
    args = parser.parse_args(argv)
    report = probe_sandbox(binary_only=args.binary_only)
    if not args.quiet:
        print(json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True))
    return 0 if report.ready else 1


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except (ValueError, OSError):
        return False


__all__ = [
    "ResourceLimits",
    "SYSTEM_READ_ROOTS_BY_PLATFORM",
    "SandboxReadiness",
    "SandboxSpec",
    "SandboxUnavailable",
    "build_bwrap_argv",
    "find_bwrap",
    "probe_sandbox",
    "prune_transient_bwrap_sidecar_mounts",
    "require_bwrap_credential_support",
    "require_sandbox_ready",
    "wrap_resource_command",
    "wrap_shell_command",
]


# LLM: 本次persona根只由冻结入口签发；namespace名称和host权威是同一不可变定位事实，不保存配置/CAS或授予权限。
# 类用途: 保存底图构造前的人格原名与canonical配置根，后续步骤不再次转换PathLike或选根。
@dataclass(frozen=True)
class _PersonaRootProjection:
    namespace_root: Path
    authority_root: Path


# LLM: 只在底图发出前解析人格根一次；返回canonical元数据权威，不授予读写且不冻结后续内核bind；解析错误必须拒绝启动。
# 函数用途: 一次保存人格原名及配置所属原host根，后改host-only别名或PathLike值不能选择另一个空配置。
def _freeze_persona_root(spec: SandboxSpec) -> _PersonaRootProjection | None:
    try:
        root = persona_sandbox_root(spec.owner_home, spec.protected_persona_root)
        if root is None:
            return None
        namespace_root = root.expanduser().absolute()
        return _PersonaRootProjection(namespace_root, namespace_root.resolve(strict=False))
    except (AgentsSourceProtectionError, OSError, RuntimeError) as error:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: PATH_AGENTS_SOURCE_PROTECTION_INVALID") from error


# LLM: 只保存同次已发mount及原始参数以恢复更窄覆盖；空覆盖不授读权，不能从spec重新推导别名权限。
# 类用途: 记录人格投影所用挂载事实，祖先加固重挂时保留同一视图的精确子挂载。
@dataclass(frozen=True)
class _MountProjection:
    source: Path | None
    target: Path
    writable: bool = False
    alias: bool = False
    arguments: tuple[str, ...] = ()


# LLM: 查表随快照走，不放进程全局：两条命令同时构造时不会互相挤掉对方的表，也不会跨调用留下路径权限。
# 类用途: 同一轮不可变挂载快照，附带按目标查最新挂载、异名挂载和各上级目录结论的查表。
class _MountSnapshot(tuple):
    @cached_property
    def targets(self) -> dict[str, tuple[int, _MountProjection]]:
        return {os.fspath(mount.target): (idx, mount) for idx, mount in enumerate(self)}

    @cached_property
    def remapped(self) -> tuple[_MountProjection, ...]:
        return tuple(mount for mount in self if mount.source is not None and mount.source != mount.target)

    @cached_property
    def covering(self) -> dict[str, tuple[int, _MountProjection] | None]:
        return {}

    @cached_property
    def resolved_parents(self) -> dict[Path, Path]:
        return {}

    # LLM: 与 path.resolve(strict=False) 同值。沿用只读挂载与隐藏目录的既有做法：上级目录每次构造只解析一次，末段每次都当场
    #   lstat，是软链接就完整解析；不存在或读不到时与原函数一样按名字拼回，缺失和身份仍由后面的核验裁决。
    # 函数用途: 解析一个保护名称的真实宿主路径，不为同目录的每个名称重走全部上级。
    def resolve(self, path: Path) -> Path:
        parent = path.parent
        resolved = self.resolved_parents.get(parent)
        if resolved is None:
            resolved = self.resolved_parents[parent] = parent.resolve(strict=False)
        if path.is_symlink() or path.name in ("", ".."):
            return path.resolve(strict=False)
        return resolved / path.name


# LLM: 只解析本模块argv，ro-bind及ro-bind-try同为RO；原参数供祖先重挂恢复，不从别名新增授权或模拟内核成功。
# 函数用途: 冻结底图源、目标、写位和必要的空视图只读参数，供投影及挂载次序保护共用。
def _mount_snapshot(argv: list[str]) -> _MountSnapshot:
    mounts: list[_MountProjection] = []
    for index, flag in enumerate(argv):
        if flag in {"--bind", "--ro-bind", "--ro-bind-try", "--dev-bind"}:
            mounts.append(_MountProjection(Path(argv[index + 1]), Path(argv[index + 2]), flag not in {"--ro-bind", "--ro-bind-try"},
                                           arguments=tuple(argv[index:index + 3])))
        elif flag == "--ro-bind-data":
            mounts.append(_MountProjection(None, Path(argv[index + 2]), writable=False,
                                           arguments=tuple(argv[index:index + 3])))
        elif flag == "--symlink":
            mounts.append(_MountProjection(Path(argv[index + 1]), Path(argv[index + 2]), alias=True,
                                           arguments=tuple(argv[index:index + 3])))
        elif flag in {"--tmpfs", "--proc", "--dev"}:
            mounts.append(_MountProjection(None, Path(argv[index + 1]),
                                           arguments=_empty_mount_arguments(argv, index)))
    return _MountSnapshot(mounts)


# LLM: 只保留同次空视图紧邻的remount-ro，不把全根稍后的策略或其它mount复制成新授权。
# 函数用途: 提取一条空挂载及其精确只读标志，供祖先重挂恢复原覆盖。
def _empty_mount_arguments(argv: list[str], index: int) -> tuple[str, ...]:
    end = index + 2
    end += 2 if argv[end:end + 2] == ["--remount-ro", argv[index + 1]] else 0
    return tuple(argv[index:end])


# LLM: 后发者胜：自身挂载与最近上级的结论里下标大的那个。逐级结论与展开全部上级相同，同一份快照里每个目录只算一次。
# 函数用途: 求一个词法路径自身及全部上级中最后生效的挂载。
def _latest_covering_mount(mounts: _MountSnapshot, path_str: str) -> tuple[int, _MountProjection] | None:
    pending = [path_str]
    while (parent := _str_parent(pending[-1])) is not None and parent not in mounts.covering:
        pending.append(parent)
    latest = None if parent is None else mounts.covering[parent]
    while pending:
        location = pending.pop()
        own = mounts.targets.get(location)
        if own is not None and (latest is None or own[0] > latest[0]):
            latest = own
        if pending:
            mounts.covering[location] = latest
    return latest


# LLM: 后发父覆盖压过旧子mount；只比较已保存的词法坐标，不能再resolve根或把骨架/symlink当新读源。
# 函数用途: 找到最终底图覆盖一个namespace路径的有效挂载。
def _effective_mount(path: Path, mounts: _MountSnapshot) -> _MountProjection | None:
    latest = _latest_covering_mount(mounts, os.fspath(path))
    return latest[1] if latest is not None else None


# LLM: 已发symlink/异名bind沿同批mount映射回host源；元数据根缺mount时只准入口冻结权威，隐藏覆盖不能变成读授权。
#   其它已核验来源的宿主定位不授予读权；返回路径仍不保证最终内核bind前无竞争。
# 函数用途: 从冻结namespace名称链投影人格源，host-only根使用已保存权威而不晚读可变别名。
def _persona_projected_source(
    path: Path, mounts: _MountSnapshot, *, unmounted_root: Path | None = None
) -> Path | None:
    location = path.expanduser().absolute()
    for _ in range(64):
        mount = _effective_mount(location, mounts)
        if mount is None or (mount.source is None and mount.target == Path("/")):
            return unmounted_root if unmounted_root is not None else mounts.resolve(location)
        if mount.source is None:
            return None
        source = location if mount.source == mount.target else mount.source / location.relative_to(mount.target)
        if not mount.alias:
            return mounts.resolve(source)
        location = source
    raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: namespace alias cycle")


# LLM: 逐段展开原名及每次readlink目标（包括..），每个symlink都按同次mount快照核父写位；不重解析授权根或扩大读写面。
#   canonical自绑定不能防目标链目录项unlink/recreate；缺失默认路径仍可选，异常和循环失败关闭，不承诺内核bind前无竞争。
# 函数用途: 对完整人格名称链及链接目标链中位于实际可写父目录的symlink失败关闭。
def _reject_persona_mutable_alias(
    path: Path,
    mounts: _MountSnapshot,
    *,
    checked_nodes: set[Path] | None = None,
) -> None:
    original = path.expanduser().absolute()
    if checked_nodes is not None and original.parent in checked_nodes:
        # 登记过的目录，每一级上级都在同一趟里核过不是链接；直接从它往下核。
        parent, pending = original.parent, [original.name]
    else:
        parent, pending = Path(original.anchor), list(original.parts[1:])
    links = 0
    while pending:
        part = pending.pop(0)
        if part == "..":
            parent = parent.parent
            continue
        node = parent / part
        if checked_nodes is not None and node in checked_nodes:
            parent = node
            continue
        try:
            metadata = node.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISLNK(metadata.st_mode):
            if checked_nodes is not None:
                checked_nodes.add(node)
            parent = node
            continue
        if _persona_parent_writable(parent, mounts):
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: mutable persona alias")
        links += 1
        if links > 64:
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: persona alias cycle")
        target = node.readlink()
        if target.is_absolute():
            parent = Path(target.anchor)
            pending = [*target.parts[1:], *pending]
        else:
            pending = [*target.parts, *pending]


# LLM: 对已冻结host源反向遍历bind/symlink事实；每个候选必须正向核回同一source且仍有有效mount，不能增读或跟随后改spec。
# 函数用途: 枚举同一保护源在当前namespace中的所有有效名称，包括/tmp异名和多层显式别名。
def _persona_namespace_names(path: Path, mounts: _MountSnapshot) -> tuple[Path, ...]:
    source = mounts.resolve(path)
    names = {path, source}
    pending = list(names)
    while pending:
        location = pending.pop()
        for mount in mounts.remapped:
            if mount.source is None or not _lexically_within(location, mount.source):
                continue
            name = mount.target / location.relative_to(mount.source)
            if name not in names:
                names.add(name)
                pending.append(name)
        if len(names) > 4096:
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: namespace aliases")
    return tuple(sorted((name for name in names if _persona_path_visible(name, mounts)
                         and _persona_projected_source(name, mounts) == source), key=str))


# LLM: 结果与逐个展开 path.parents 再去掉根目录完全相同。目录一旦收过，它的全部上级也已收过，上千个用户共用的上级只走一遍。
# 函数用途: 收集一批保护路径的全部上级目录，不含根目录。
def _ancestor_directories(paths: Iterable[Path]) -> set[Path]:
    root, found = Path("/"), set()
    for path in paths:
        parent = path.parent
        while parent not in found and parent != root:
            found.add(parent)
            parent = parent.parent
    return found


# LLM: 异名祖先只按冻结底图原写位绑定同源，并恢复同次有效子mount；已有mount根不重挂，不能借/tmp投影重露限制。
# 函数用途: 给异名名称链添加防rename节点，同时保持原精确拒写、隐藏及业务子目录权限。
def _append_persona_namespace_ancestors(
    argv: list[str], paths: tuple[Path, ...], mounts: _MountSnapshot
) -> None:
    for parent in sorted(_ancestor_directories(paths), key=lambda path: (len(path.parts), str(path))):
        mount = _effective_mount(parent, mounts)
        source = _persona_projected_source(parent, mounts)
        if (mount is not None and mount.target != parent and not mount.alias and source is not None and source != parent
                and _persona_parent_writable(parent, mounts) and source.is_dir()):
            _append_mount_preserving_children(argv, ("--bind", str(source), str(parent)))


# LLM: 元数据权威由入口冻结；仅原底图scratch遮蔽的host-only根不作换源，显式异名覆盖仍拒绝。
#   共享祖先先去重再核原写位和来源，不改变任何名称投影或配置身份复核。
#   身份/配置代次返回前复核，路径argv仍不消除最后核验到内核bind的竞争；普通同级业务写位保持原权限。
# 函数用途: 按同次来源和全部有效namespace别名保护人格及必要名称祖先，未知或不安全链失败关闭。
def _append_persona_readonly_mounts(
    argv: list[str], root: _PersonaRootProjection | None, spec: SandboxSpec, *, mounts_snapshot: _MountSnapshot
) -> list[str]:
    if root is None:
        return []
    placeholders: list[str] = []
    try:
        namespace_root = root.namespace_root
        authority_root = root.authority_root
        projected_root = _persona_projected_source(namespace_root, mounts_snapshot, unmounted_root=authority_root)
        covering = _effective_mount(namespace_root, mounts_snapshot)
        # /tmp重映射会隐藏其下未显式重挂的宿主根；它仍仅是冻结配置的host-only权威，不能改选scratch里的同名配置。
        scratch_shadow = (not spec.read_only_root and not spec.full_access
                          and namespace_root != Path("/tmp") and namespace_root.is_relative_to("/tmp")
                          and covering is not None and covering.target == Path("/tmp")
                          and covering.writable and not covering.alias and covering.source == _bwrap_tmp_root(spec))
        if projected_root is not None and projected_root != authority_root and not scratch_shadow:
            raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: changed authority root")
        checked_alias_nodes: set[Path] = set()
        _reject_persona_mutable_alias(namespace_root, mounts_snapshot, checked_nodes=checked_alias_nodes)
        snapshot = persona_mount_protection_snapshot(authority_root, all_owners=spec.full_access)
        for item in snapshot:
            _reject_persona_mutable_alias(item.path, mounts_snapshot, checked_nodes=checked_alias_nodes)
        projection = [(name, mounts_snapshot.resolve(item.path)) for item in snapshot
                      for name in _persona_namespace_names(item.path, mounts_snapshot)]
        sources = dict(projection)
        paths = tuple(path for path in sources if sources[path].exists() or path.name != "persona"
                      or _persona_parent_writable(path.parent, mounts_snapshot))
        ancestors = {parent for parent in _ancestor_directories(canonical for _, canonical in projection)
                     if _persona_parent_writable(parent, mounts_snapshot)
                     and _persona_projected_source(parent, mounts_snapshot) == parent}
        identities = {item.path: item.identity for item in snapshot if item.identity is not None}
        _append_persona_ancestors(argv, ancestors)
        _append_persona_namespace_ancestors(argv, paths, mounts_snapshot)
        _append_persona_paths(argv, paths, placeholders, sources=sources, identities=identities)
        # Check even configured sources outside the visible view; lost identity is not an absent default path.
        for path, identity in identities.items():
            validate_persona_source_identity(path, identity)
        for item in snapshot:
            validate_persona_configuration(item)
    except (AgentsSourceProtectionError, OSError, RuntimeError) as error:
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: PATH_AGENTS_SOURCE_PROTECTION_INVALID") from error
    return placeholders


# LLM: 只绑定原可写祖先并保留仍有效的更窄覆盖；不得重露main隐藏/拒写，也不能吞掉明确允许的业务子目录。
# 函数用途: 建立防rename的祖先挂载节点，保留本轮底图已有的精确权限。
def _append_persona_ancestors(argv: list[str], ancestors: set[Path]) -> None:
    for parent in sorted(ancestors, key=lambda path: (len(path.parts), str(path))):
        if parent.is_dir():
            _append_mount_preserving_children(argv, ("--bind", str(parent), str(parent)))


# LLM: 原名称与canonical源分开；配置identity随同一投影传递，不能重读原别名或丢掉必需身份。
# 函数用途: 为底图内所有可见保护名称逐条添加同源只读覆盖。
def _append_persona_paths(
    argv: list[str], paths: tuple[Path, ...], placeholders: list[str], *,
    sources: dict[Path, Path] | None = None, identities: dict[Path, str] | None = None
) -> None:
    for protected in paths:
        if sources is None:
            _append_persona_path(argv, protected, placeholders)
        else:
            source = sources[protected]
            _append_persona_path(argv, protected, placeholders, source=source,
                                 expected_identity=(identities or {}).get(source))


# LLM: 必需配置identity先复核，失踪/替换绝不能静默跳过；默认缺persona仅try-bind，禁止tmpfs挂载点在可写宿主父目录创建0755目录。
#   缺失源由bwrap跳过，不保证保护命令运行中随后新建的目录；这里不承担宿主目录初始化或权限修复。
# 函数用途: 保护已有canonical人格源，缺失默认目录不创建宿主占位，必需配置身份仍失败关闭。
def _append_persona_path(
    argv: list[str], protected: Path, placeholders: list[str], *,
    source: Path | None = None, expected_identity: str | None = None
) -> None:
    actual = protected if source is None else source
    if expected_identity is not None:
        validate_persona_source_identity(actual, expected_identity)
    if not actual.exists():
        if protected.name == "persona":
            placeholders += ["--ro-bind-try", str(actual), str(protected)]
        return
    if actual.is_file() and actual.stat().st_nlink != 1:
        raise AgentsSourceProtectionError("persona hardlink")
    argv += ["--ro-bind", str(actual), str(protected)]


# LLM: 保护名称必须已有最终mount授权，异名与canonical同等处理；精确source一致性由反投影调用方检查，隐藏覆盖不回退。
# 函数用途: 判断当前namespace名称是否有非空底图，不能为未挂宿主原名增加读取入口。
def _persona_path_visible(path: Path, mounts: _MountSnapshot) -> bool:
    location = path
    for _ in range(64):
        mount = _effective_mount(location, mounts)
        if mount is None or mount.source is None:
            return False
        if not mount.alias:
            return True
        location = mount.source / location.relative_to(mount.target)
    raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: namespace alias cycle")


# LLM: 只消费同次mount写位，symlink名称沿冻结namespace指向实际mount；readonly/隐藏覆盖和循环均不能授予父写权。
# 函数用途: 判断canonical或异名祖先的实际写位，不解析spec或从Full Access标志另开权限。
def _persona_parent_writable(path: Path, mounts: _MountSnapshot) -> bool:
    location = path
    for _ in range(64):
        mount = _effective_mount(location, mounts)
        if mount is None or mount.source is None:
            return False
        if not mount.alias:
            return mount.writable
        location = mount.source / location.relative_to(mount.target)
    raise AgentsSourceProtectionError("PATH_AGENTS_SOURCE_PROTECTION_INVALID: namespace alias cycle")


# LLM: 只移除随后恢复的子挂载影子，ro-bind-try与ro-bind同组三参数处理；非挂载选项与同目标挂载保留。
# 函数用途: 从argv清掉旧子挂载的影子副本，空挂载与紧邻的remount-ro成组移除。
def _remove_shadowed_mount_arguments(argv: list[str], arguments: set[tuple[str, ...]]) -> None:
    removed: set[int] = set()
    for index, flag in enumerate(argv):
        if flag in {'--bind', '--ro-bind', '--ro-bind-try', '--dev-bind', '--symlink'}:
            entry = tuple(argv[index:index + 3])
        elif flag in {'--tmpfs', '--proc', '--dev'}:
            entry = _empty_mount_arguments(argv, index)
        else:
            continue
        if entry in arguments:
            removed.update(range(index, index + len(entry)))
    argv[:] = [value for index, value in enumerate(argv) if index not in removed]


# LLM: 父挂载之后只重放同次有效子覆盖，并移除其旧影子项；不读取新授权，不改变B7及人格防rename语义。
# 函数用途: 线性筛选并压缩重挂子边界，避免多层祖先造成平方CPU与重复挂载膨胀。
def _append_mount_preserving_children(argv: list[str], arguments: tuple[str, ...]) -> None:
    target_str = os.fspath(Path(arguments[2]))
    relevant: list[tuple[str, tuple[str, ...]]] = []
    shadowed: set[tuple[str, ...]] = set()
    for index, flag in enumerate(argv):
        if flag in {'--bind', '--ro-bind', '--ro-bind-try', '--dev-bind', '--symlink'}:
            m_target = os.fspath(Path(argv[index + 2])) if argv[index + 2].endswith('/') and argv[index + 2] not in ('/', '//') else argv[index + 2]
            entry = tuple(argv[index:index + 3])
        elif flag in {'--tmpfs', '--proc', '--dev'}:
            m_target = os.fspath(Path(argv[index + 1])) if argv[index + 1].endswith('/') and argv[index + 1] not in ('/', '//') else argv[index + 1]
            entry = _empty_mount_arguments(argv, index)
        else:
            continue
        if _str_lexically_within(m_target, target_str):
            relevant.append((m_target, entry))
            if m_target != target_str:
                shadowed.add(entry)
        elif _str_lexically_within(target_str, m_target):
            relevant.append((m_target, entry))
    if not shadowed:
        argv.extend(arguments)
        return
    covered: set[str] = set()
    descendants_rev: list[tuple[str, ...]] = []
    for m_target, entry in reversed(relevant):
        if m_target in covered or any(parent in covered for parent in _str_parents(m_target)):
            continue
        covered.add(m_target)
        if m_target != target_str and _str_lexically_within(m_target, target_str):
            descendants_rev.append(entry)
    _remove_shadowed_mount_arguments(argv, shadowed)
    argv.extend(arguments)
    for entry in reversed(descendants_rev):
        argv.extend(entry)


# LLM: 严格H2隐藏只能最后生效；投影仍使用移除前的完整底图。read_only_root/hide_home允许原workspace/public重挂，不移动其隐藏。
# 函数用途: 暂移owner/full/allowlist的精确空目录覆盖，等待所有人格bind完成后最终重施。
def _defer_strict_hidden_mounts(argv: list[str], spec: SandboxSpec) -> None:
    if spec.read_only_root and spec.read_mode != "allowlist":
        return
    hidden = {str(Path(raw).resolve(strict=False)) for raw in spec.hidden_paths}
    for index in range(len(argv) - 4, -1, -1):
        if (argv[index] == "--tmpfs" and argv[index + 1] in hidden
                and argv[index + 2:index + 4] == ["--remount-ro", argv[index + 1]]):
            del argv[index:index + 4]


# LLM: 末尾普通deny与首次挂载共用可见性闸，不重露根或tmpfs；更窄明确授权仍保留，绝对readonly与最终严格隐藏不变。
# 函数用途: 在人格加固后收束原写边界和隐藏范围，所有恢复仅消费同次已挂视图。
def _append_final_mount_protections(argv: list[str], spec: SandboxSpec) -> None:
    allowed = _normalized_roots(spec.write_roots, preserve_nested=True)
    for path, writable in ordered_write_scope_roots(allowed, spec.write_scope_denied_roots):
        if not writable and path.exists() and _scope_readonly_mount_visible(path, argv):
            _append_mount_preserving_children(argv, ("--ro-bind", str(path), str(path)))
    _append_readonly_mounts(argv, spec.read_only_paths)
    if not spec.read_only_root or spec.read_mode == "allowlist":
        _append_hidden_mounts(argv, spec.hidden_paths)


def _log_memory_mount(owner: Path, path: Path, *, event: str, reason: str) -> None:
    level = logging.INFO if event == "memory_seed_restored" else logging.WARNING
    logging.getLogger(__name__).log(level, event, extra={
        "event": event, "owner_relative_path": str(path.relative_to(owner)), "reason": reason,
    })


def _protect_missing_memory_mounts(argv: list[str], spec: SandboxSpec) -> None:
    """只保护宿主已列为绝对只读的记忆根，不给其他可选路径增加挂载。"""
    if not spec.read_only_paths:
        return
    from ..common.owner_memory import owner_memory_roots

    roots = owner_memory_roots(spec.owner_home)
    protected = roots.keys() & set(spec.read_only_paths)
    if not protected:
        return
    mounts = _mount_snapshot(argv)
    for path in sorted(protected):
        mount = _effective_mount(path, mounts)
        if mount is None or not mount.writable or _persona_projected_source(path, mounts) != path:
            continue
        # 文件不能用 tmpfs 或空挂载点，交给宿主种子入口独占恢复后再挂只读。
        if path.is_symlink():
            _log_memory_mount(spec.owner_home, path, event="memory_mount_refused", reason="symlink")
            raise MissingMemoryMount("记忆路径不是普通文件或目录，命令未启动。请改用已授权文件工具并让父级核对目录。")
        if roots[path] and not path.exists():
            argv.extend(("--tmpfs", str(path), "--remount-ro", str(path)))
        elif not roots[path]:
            _append_memory_seed_mount(argv, spec.owner_home, path)
        else:
            _log_memory_mount(spec.owner_home, path, event="memory_mount_refused", reason="directory_not_readonly")
            raise MissingMemoryMount("无法确认记忆目录只读，命令未启动。请改用已授权文件工具并让父级核对目录。")


def _append_memory_seed_mount(argv: list[str], owner: Path, path: Path) -> None:
    from ..path_access_policy import agent_home_root_for_owner, owner_home_containing
    from ..user_space.home_layout_v2 import restore_owner_memory_seed

    try:
        root = agent_home_root_for_owner(owner)
        if root is not None and owner_home_containing(path, root) == owner and not path.exists():
            if restore_owner_memory_seed(root, owner, path):
                _log_memory_mount(owner, path, event="memory_seed_restored", reason="missing")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("不是独立普通文件")
    except (OSError, RuntimeError, ValueError) as error:
        _log_memory_mount(owner, path, event="memory_mount_refused", reason=type(error).__name__)
        raise MissingMemoryMount(
            "无法恢复并只读挂载记忆导航或策略文件，命令未启动。请改用已授权文件工具并让父级核对用户目录。"
        ) from error
    argv.extend(("--ro-bind", str(path), str(path)))


def _full_access_owners_root(home: Path) -> Path | None:
    """只接受完整的用户目录。用户编号、平台名本身也可能叫 owners。"""
    for owners in home.parents:
        if owners.name == "owners" and owner_home_containing(home, owners.parent) == home:
            if home == owners / "local/users":
                raise SandboxUnavailable("SANDBOX_UNAVAILABLE: PATH_AGENTS_SOURCE_PROTECTION_INVALID: owner container")
            return owners
    return None


def _isolate_other_owners(argv: list[str], home: Path, owners: Path) -> None:
    """只在原挂载决策完成后收窄视图，不能用全权标记猜本人原来可写。"""
    mounts = _mount_snapshot(argv)
    covering = _effective_mount(home, mounts)
    if covering is None or covering.alias or covering.source not in (None, covering.target):
        raise SandboxUnavailable("SANDBOX_UNAVAILABLE: OWNER_MOUNT_SOURCE_INVALID")
    # 单独重建容器内挂载。原来被后发父挂载盖掉的写根绝不能重新生效。
    owners_str = os.fspath(owners)
    _remove_shadowed_mount_arguments(argv, {
        mount.arguments for mount in mounts if _str_lexically_within(os.fspath(mount.target), owners_str)
    })
    if covering.source is None:
        if covering.target.is_relative_to(owners):
            argv.extend(("--tmpfs", str(owners), "--remount-ro", str(owners)))
        return
    # 先在空目录上建本人挂载点再封住各级父目录，不能在宿主上创建占位或递归改掉本人的写位。
    argv.extend(("--tmpfs", str(owners), "--dir", str(home), "--remount-ro", str(owners),
                 "--bind" if covering.writable else "--ro-bind", str(home), str(home)))
    start = next(i for i, mount in enumerate(mounts) if mount is covering)
    for mount in mounts[start + 1:]:
        if mount.target.is_relative_to(home):
            argv.extend(mount.arguments)


# LLM: 原完整底图与人格保护完成后才套资源启动器；原网络/owner/别名/新session标志均不变，不在父进程施加限制。
#   宿主独占单文件遮罩排在全部挂载与人格占位之后、--chdir 之前，任何业务重挂都不能再压过它。
# 函数用途: 组合原沙箱与人格拒写，确保新增祖先挂载不会擦掉既有安全限制或合法B7重挂。
def build_bwrap_argv(spec: SandboxSpec) -> list[str]:
    authority_root = _freeze_persona_root(spec)
    argv = _build_bwrap_base_argv(spec)
    mounts = _mount_snapshot(argv)
    chdir = argv[-2:]
    del argv[-2:]
    _defer_strict_hidden_mounts(argv, spec)
    placeholders = _append_persona_readonly_mounts(argv, authority_root, spec, mounts_snapshot=mounts)
    _append_final_mount_protections(argv, spec)
    # 父目录已只读或最终被隐藏覆盖的侧车 try-bind 不改变视图：先省略，单文件遮罩再按最终挂载计算。
    mounted = _without_redundant_sidecar_mounts([*argv, *placeholders])
    # 即使只构造 argv 也可能恢复缺失种子：只原子发布宿主规范内容，不覆盖已有文件。
    _protect_missing_memory_mounts(mounted, spec)
    masks = _hidden_file_masks(mounted, spec.hidden_paths)
    cred_mounts = _credential_file_bwrap_mounts(spec.bwrap_path, spec.credential_file)
    egress = spec.egress_socket_dir
    egress_mounts = ["--ro-bind", str(egress), str(egress)] if egress is not None else []
    if spec.credential_rpc is not None:
        root = str(spec.credential_rpc.parent)
        egress_mounts.extend(["--ro-bind", root, root])
    # 凭据先重挂私有 /dev/shm，再只读挂回本次原出站代理的 socket 目录。
    mounted.extend((*masks, *cred_mounts, *egress_mounts))
    if spec.full_access and authority_root is not None:
        home = authority_root.authority_root
        owners = _full_access_owners_root(home)
        if owners is not None:
            _isolate_other_owners(mounted, home, owners)
    return wrap_resource_command([*mounted, *chdir], spec.resource_limits)


# LLM: CLI必须等所有argv构造器完成定义再启动；只移动启动时机，不把binary成功升级成完整隔离成功。
# 入口用途: 让模块运行与先import后main使用同一完整探针链和原退出码。
if __name__ == "__main__":  # pragma: no cover - 容器/K8s 真实探针入口
    raise SystemExit(_resource_launcher(sys.argv[2:]) if _IS_RESOURCE_LAUNCHER else main())
