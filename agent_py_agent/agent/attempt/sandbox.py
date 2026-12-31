# LLM: attempt 沙箱负责平台执行边界；Seatbelt 读规则含根一级最低启动读取和链节点精确 metadata，不据规则形状宣称真进程成功。
#   同步 run 复用 process_run 的取消/超时组回收且不继承 stdin，PTY 仍由 build_argv 构造独立终端。
#   独立 Landlock 启动器按 Python 导入器的真实 origin 定位；隔离解释器显式 -B，不能改写发行 runtime。
#   Darwin固定owner保护压成规范布局regex；动态人格来源、现有路径别名每次复核，缓存仅复用最终字符串。
#   SBPL出口执行768B硬门，Git控制文件/真实gitdir别名在所有写allow之后拒写；未知保护事实失败关闭。
# 模块用途: 为不同平台构造执行隔离，批处理等待可被本 run 取消，不消费 Gateway 输入、不绕过隔离。
"""AttemptExecutionSandbox（3.txt E.4-E.8）：attempt 级平台执行网关。

- Linux：bwrap/namespace（复用 agent.tooling.sandbox 的挂载构造与自检）。
- macOS：Seatbelt（sandbox-exec）SBPL profile。
- 共享 workspace / owner 系统状态只读或不可见；独立 attempt 默认只写 view + staging，
  生产进程有显式写边界时只写该边界，cwd 可以保持只读（E.4/E.5）。
- readiness 失败（E.6）：任何可能写文件的 shell/build/test/child 进程
  handler=0，抛 SandboxUnavailableError（SANDBOX_UNAVAILABLE）；绝不退回
  "只设 cwd" 的宿主 shell（E.7）。
- owner_scope_root 为空、单租户或 admin 不取消 sandbox（E.8）：单租户/全权
  形态走 full_access 档（文件语义不变：bwrap 整根 bind / Seatbelt 不 deny），
  网关统一 + 进程隔离仍生效；readiness 失败同样 fail-closed，不退回宿主。

R2 建立机制与平台测试；G6（2026-08-10）接入生产工具执行主链：ShellTool
前台/后台、PTY 会话的 spawn 统一经本网关（tooling/shell._sandbox_exec），
AttemptSandboxSpec 由执行时真实上下文构造（attempt_view=任务工作目录、
staging_root=同任务目录、shared_workspace=owner home）。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import platform
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from ..user_space.task_credential_material import ChildCredentialFile
    from .egress_broker import EgressRoute
    from .netns_egress import NetnsEgressPlan

from ..common.cancellation import raise_if_cancelled
from ..common.process_spawn import spawn_popen, spawn_run
from ..path_access_policy import (
    AgentsSourceProtectionError,
    _macos_all_owner_paths,
    agent_home_root_for_owner,
    host_managed_store_dirs,
    host_readonly_paths,
    host_readonly_patterns,
    macos_hidden_pattern,
    macos_host_alias_paths,
    macos_owner_prefix,
    macos_persona_ancestor_patterns,
    macos_readonly_patterns,
    owner_home_containing,
    persona_process_projection,
    persona_sandbox_root,
    resolve_protection_paths,
)
from ..tooling.sandbox import (
    HIDDEN_FILE_MASK_SOURCE,
    SYSTEM_READ_ROOTS_BY_PLATFORM,
    SandboxReadiness,
    SandboxSpec,
    SandboxUnavailable,
    _effective_mount,
    _mount_snapshot,
    allowlisted_directory,
    build_bwrap_argv,
    find_bwrap,
    find_sandbox_helper,
    probe_sandbox,
)
from ..tooling.write_boundary import SandboxWriteProtection, ordered_write_scope_roots
from . import landlock_launcher
from .process_run import SandboxProcessOptions, run_sandbox_process

SandboxReadMode = Literal["hide_home", "allowlist"]

# 单条 macOS Seatbelt 字符串字面量允许的最大 UTF-8 字节数（低于 TinyScheme 1024B 缓冲上限）。
_SEATBELT_LITERAL_MAX_BYTES = 768

_PREBUILT_RULESETS: dict[tuple[int, ...], int] = {}
_PREBUILT_RULESETS_LOCK = threading.Lock()


# LLM: 仅前台spawn把可信helper的deny换成预建fd；缓存fd不关闭以兼容并发pass_fds，失败保持原argv交helper自建并fail-closed。
# 函数用途: 复用按端口集合隔离的ruleset，返回新argv及只能传给helper的fd。
def adopt_prebuilt_landlock_ruleset(argv: list[str]) -> tuple[list[str], tuple[int, ...]]:
    helper = find_sandbox_helper()
    if not helper or argv[:2] != [helper, "--deny"] or len(argv) < 4:
        return argv, ()
    try:
        ports = tuple(sorted({int(port) for port in argv[2].split(",") if port}))
        if not ports or any(port < 0 or port > 65535 for port in ports):
            return argv, ()
        with _PREBUILT_RULESETS_LOCK:
            fd = _PREBUILT_RULESETS.get(ports)
            if fd is None:
                fd = _PREBUILT_RULESETS[ports] = landlock_launcher.build_connect_tcp_ruleset(set(ports))
    except (ValueError, landlock_launcher.LandlockUnavailable, landlock_launcher.LandlockApplyError, OSError):
        return argv, ()
    return [helper, "--landlock-fd", str(fd), *argv[3:]], (fd,)


# LLM: 宿主隐私、网络与环境来源上界沿原请求传递，不是授权存储；凭据来源不能由模型参数覆盖。
# 类用途: 携带一次 Shell/PTY 调用的宿主隐私与网络限制，减少长参数串而不增加第二套权限判断。
@dataclass(frozen=True)
class SandboxHostPolicy:
    private_roots: tuple[object, ...] = ()
    network_access: bool = True
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)
    full_access_other_owner_homes: str = field(default="read_only", kw_only=True)
    host_exclusive_paths: tuple[Path, ...] = field(default=(), kw_only=True, repr=False)
    exact_read_scope: bool = field(default=False, kw_only=True)
    foreground_admin_full_access: bool = field(default=False, kw_only=True)
    # Layer 3：已规划好的 owner 出站路由（plan_sandbox_egress 的结果）；None 表示不经出站代理，规则逐字节不变。
    egress_route: EgressRoute | None = field(default=None, kw_only=True, repr=False)
    # Layer 2：可选 Linux netns + veth + nftables 出站与入站默认拒绝规划；None 表示不启用 L2，规则逐字节不变。
    netns_egress_plan: NetnsEgressPlan | None = field(default=None, kw_only=True, repr=False)


class SandboxUnavailableError(SandboxUnavailable):
    """SANDBOX_UNAVAILABLE：节点缺隔离能力时 handler=0 的载体。

    继承 tooling.sandbox.SandboxUnavailable（G6）：生产 spawn 的既有
    except SandboxUnavailable 捕获链无需改动即对本网关的 fail-closed 生效。
    """


# LLM: 只接受三种最终事实：位置未挂载、被空 tmpfs 覆盖，或恰为 /dev/null 精确单文件遮罩；同次 bind 别名入口逐个核对，不授予新路径或启动进程。
# 函数用途: 拒绝最终仍由宿主 bind 暴露的现存隐藏文件，任何遮罩缺失、被压过或形状不符都失败关闭。
def _require_linux_file_isolation(hidden_paths: tuple[Path, ...], argv: list[str]) -> None:
    paths = tuple(Path(path).expanduser() for path in hidden_paths)
    try:
        files = tuple(path.resolve(strict=True) for path in paths if path.is_file())
        if not files:
            return
        mounts = _mount_snapshot(argv)
        bindings = tuple(
            (mount.source.resolve(strict=False), mount.target)
            for mount in mounts if mount.source is not None and not mount.alias
        )
    except (OSError, RuntimeError) as exc:
        raise SandboxUnavailableError(
            "SANDBOX_UNAVAILABLE: HOST_EXCLUSIVE_FILE_ISOLATION_UNAVAILABLE"
        ) from exc
    for source in files:
        # 同一宿主来源可能从 owner 别名等 bind 入口再次出现，不能只核 canonical 名称。
        locations = {source, *(target / source.relative_to(root)
                               for root, target in bindings if source.is_relative_to(root))}
        for location in locations:
            mount = _effective_mount(location, mounts)
            # Unmounted locations and empty tmpfs are invisible; a host-visible location needs the exact final mask.
            if mount is None or mount.arguments[:1] == ("--tmpfs",):
                continue
            if mount.arguments != ("--ro-bind", HIDDEN_FILE_MASK_SOURCE, os.fspath(location)):
                raise SandboxUnavailableError(
                    "SANDBOX_UNAVAILABLE: HOST_EXCLUSIVE_FILE_ISOLATION_UNAVAILABLE"
                )


# LLM: allowlist 的系统底图只能取当前平台声明的窄目录；解析后的根不得成为用户目录或 /private 下的别名。
# 函数用途: 校验并展开当前平台必需的只读系统目录，缺失/越界时失败关闭。
def system_read_roots_for_platform(platform_name: str | None = None) -> tuple[Path, ...]:
    selected = platform_name or platform.system()
    raw_roots = SYSTEM_READ_ROOTS_BY_PLATFORM.get(selected)
    if raw_roots is None:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: SYSTEM_READ_ROOTS_UNAVAILABLE")
    roots: list[Path] = []
    for raw in raw_roots:
        original = Path(raw).expanduser()
        if not original.is_absolute() or _is_forbidden_system_root(original):
            raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: SYSTEM_READ_ROOT_INVALID")
        try:
            resolved = original.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if _is_forbidden_system_root(resolved):
            raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: SYSTEM_READ_ROOT_INVALID")
        if not resolved.is_dir():
            continue
        roots.extend((original.absolute(), resolved))
    if not roots:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: SYSTEM_READ_ROOTS_UNAVAILABLE")
    return tuple(dict.fromkeys(roots))


# LLM: 系统白名单根既拒绝直接宽根，也拒绝解析后落入用户家目录或 private 的符号链接。
# 函数用途: 判断平台系统目录是否越过允许的底图边界。
def _is_forbidden_system_root(path: Path) -> bool:
    forbidden = (Path("/Users"), Path("/home"), Path("/private"))
    return path == Path("/") or any(root == path or root in path.parents for root in forbidden)


# LLM: 沙箱规格区分 cwd/显式写根；host 环境来源仅擦洗默认继承，不授予文件、网络或工具权限。
#   Production process tools set implicit_attempt_write_roots=False with an explicit host boundary; hide_home keeps its prior projection.
# 类用途: 描述一次命令的读模式、授权根、保护路径和网络范围，供 Linux/macOS 共用。
@dataclass(frozen=True)
class AttemptSandboxSpec:
    """attempt 级沙箱合同：独立 attempt 写 view/staging；生产调用服从显式写根。"""

    attempt_view: Path       # 本 attempt 唯一可写工作根（E.1）
    staging_root: Path       # 发布源 staging 区（H 节），可写
    shared_workspace: Path   # 共享 workspace：只读或不可见（E.4/E.5）
    owner_home: Path         # owner home 底图（只读；persona 文件强制只读）
    # 网络开关是两个平台共用的通用选项：False 时 Linux bwrap 用 --unshare-net，macOS Seatbelt 在规则最后加 (deny network*)。
    network_access: bool = True
    foreground_admin_full_access: bool = field(default=False, kw_only=True)
    bwrap_path: str | None = None
    macos_sandbox_exec: str | None = None
    # G6：生产 spawn 接线字段（tooling/shell._sandbox_exec 透传）。
    full_access: bool = False  # 单租户/显式全权：文件语义不变，网关统一+进程隔离
    protected_persona_root: Path | None = None  # SOUL/USER/AGENTS.md 强制只读
    extra_write_roots: tuple[Path, ...] = ()  # __sandbox_write_roots 结构化授权根
    public_read_roots: tuple[Path, ...] = ()  # __sandbox_read_roots 只读根
    protected_write_paths: tuple[Path, ...] = ()  # 锁、安装与宿主状态，最后绝对只读
    write_scope_denied_roots: tuple[Path, ...] = ()  # 普通祖先只读根，可被更具体正式写根覆盖
    # Standalone attempt views are writable by definition. Production shell sets False whenever
    # an explicit write-boundary list exists, so a read-only cwd never becomes an implicit RW root.
    implicit_attempt_write_roots: bool = True
    # 整根只读形态：Linux 根文件系统只读，private_read_roots 可 tmpfs 隐藏并按 public_read_roots / extra_write_roots 重挂授权范围；
    # macOS 仍由 Seatbelt 读拒绝规则表达同一合同，写权限只落显式写根。
    read_only_root: bool = False
    # B7 只读根模式；None 保留非插件调用的历史语义，hide_home 继续走原实现。
    read_mode: SandboxReadMode | None = None
    # allowlist 专用的平台系统只读根，和宿主授权的 public_read_roots 分开记录。
    system_read_roots: tuple[Path, ...] = ()
    # owner 隔离形态下要拒读的宿主根：总有 my-agent 家目录根（其它 owner、配置与密钥、发布记录），开关打开时对非本机管理员
    # 再加用户家目录。拒读后仍放行本 owner home、attempt view、staging、授权读根和写根。Linux bwrap 本来就不挂载这些路径；
    # macOS 由 Seatbelt 读拒绝实现。full_access 不生效。
    private_read_roots: tuple[Path, ...] = ()
    # H2：对模型命令完全隐藏的宿主托管存储目录（插件安装库、包库），任何模式都生效（含 full_access）：Linux 盖一层只读空
    # tmpfs，macOS 在规则最后拒读写。模型 shell 隐藏托管存储；G1 插件沙箱只隐藏宿主客户端凭据及 secrets 目录，不隐藏自身环境。
    hidden_paths: tuple[Path, ...] = ()
    # H3：按正则拒写的宿主托管位置（path_access_policy.host_readonly_patterns：所有任务的核验记录），只有 macOS Seatbelt 能表达；
    # Linux bwrap 只能挂已存在的路径，忽略这一项（只保护 protected_write_paths 里的本任务记录，已知边界）。
    protected_write_patterns: tuple[str, ...] = ()
    # 目录祖先保护必须匹配实际 vnode 类型，不能把同层普通业务文件当任务目录拒写。
    protected_directory_write_patterns: tuple[str, ...] = ()
    # 业务任务目录允许在原写根下创建，但不允许删除/挪走保护记录的祖先。
    protected_directory_unlink_patterns: tuple[str, ...] = ()
    # G4（Gateway 本机信任，第 (1) 层）：模型命令沙箱要拒绝连本机 Gateway 的实际绑定端口（回环）。macOS 规则写
    # `(deny network-outbound (remote tcp "*:<port>"))`——必须用 `*:` 而不是 `localhost:`，否则沙箱里用 IPv6 连
    # `::ffff:127.0.0.1` 能绕过且 Gateway 认成 127.0.0.1（ae 实测、be 复核）。只由模型 shell 的 _sandbox_exec 填写；
    # 插件进程沙箱不填（它要连 /plugin-host/query，网络由 M 线 B7 管）。端口取运行中 Gateway 实际绑定值，不写死配置。
    deny_gateway_ports: tuple[int, ...] = ()
    # 仅宿主源配置投影，同步 run 默认环境必须剥离这些准确来源，不影响文件/网络授权。
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)
    restrict_process_info: bool = field(default=False, kw_only=True)
    # 宿主只为这一次运行新建、用完即删的文件夹；Linux 的 /tmp 放在它里面，随它一起删。
    scratch_root: Path | None = field(default=None, kw_only=True)
    # C4：仅当前受控子进程可见的只读无名凭据 FD 绑定（默认 None 保持既有规则逐字节不变）。
    credential_rpc: Path | None = field(default=None, kw_only=True, repr=False)
    credential_file: ChildCredentialFile | None = field(default=None, kw_only=True, repr=False)
    # Layer 3：owner 出站路由。非 None 且 network_access=True 时强制经宿主出站代理：Linux 改 --unshare-net + 命名空间内
    #   转发器 + bind 代理 Unix socket；macOS 只放行代理端口并注入代理环境。None 时 argv/规则逐字节不变。
    egress_route: EgressRoute | None = field(default=None, kw_only=True, repr=False)
    # Layer 2：可选 Linux netns + veth + nftables 规划；None 时保持现有 L1 沙箱行为逐字节不变。
    netns_egress_plan: NetnsEgressPlan | None = field(default=None, kw_only=True, repr=False)


class SandboxBackend(Protocol):
    """可信宿主沙箱后端；探测与 argv 构造必须使用同一次构造的实例。"""

    def probe(self, *, binary_only: bool = False) -> SandboxReadiness: ...
    def require_ready(self) -> SandboxReadiness: ...
    def build_argv(self, command_argv: list[str]) -> list[str]: ...


SandboxFactory = Callable[[AttemptSandboxSpec], SandboxBackend]


# LLM: 只负责平台规则和就绪门；同步 run 的取消及回收交给 process_run，不新增无沙箱旁路，联测 attempt 与 verifier。
# 类用途: 为本次命令构建 Linux/macOS 沙箱，并把同步等待接到共用的可取消进程执行器。
class AttemptExecutionSandbox:
    """跨平台 attempt 沙箱。按宿主平台选择 Linux bwrap 或 macOS Seatbelt。

    用法：
        sandbox = AttemptExecutionSandbox(spec)
        sandbox.require_ready()          # fail-closed：不可用抛异常
        result = sandbox.run([...argv...], timeout=120)

    G6：生产 spawn 每调用构造一个实例（spec 随任务目录变化）。readiness
    探测只依赖平台与二进制路径（自检用临时目录，与 spec 路径无关），故按
    (platform, bwrap_path, macos_sandbox_exec) 进程级缓存——高频工具轮不会
    每次重复 subprocess 试跑。
    """

    supports_credential_file: bool = True
    _READINESS_CACHE: dict[tuple, SandboxReadiness] = {}

    def __init__(self, spec: AttemptSandboxSpec):
        self.spec = spec
        self._ready: SandboxReadiness | None = None
        self._platform = platform.system()

    @classmethod
    def _cached_readiness(cls, key: tuple) -> SandboxReadiness | None:
        return cls._READINESS_CACHE.get(key)

    @classmethod
    def _cache_readiness(cls, key: tuple, report: SandboxReadiness) -> SandboxReadiness:
        cls._READINESS_CACHE[key] = report
        return report

    # ---------------------------------------------------------------- 探测
    def probe(self, *, binary_only: bool = False) -> SandboxReadiness:
        """平台 readiness 探测。Linux 走 bwrap 完整隔离自检；macOS 走
        sandbox-exec 存在 + profile 编译试跑；其他平台明确不可用。"""
        if self._platform == "Linux":
            return probe_sandbox(
                bwrap_path=self.spec.bwrap_path, binary_only=binary_only
            )
        if self._platform == "Darwin":
            return self._probe_macos(binary_only=binary_only)
        return SandboxReadiness(
            False,
            "SANDBOX_UNSUPPORTED_PLATFORM",
            f"当前平台无 attempt 沙箱实现: {self._platform}",
        )

    def _probe_macos(self, *, binary_only: bool) -> SandboxReadiness:
        # 这里只回答随系统提供的程序是否可用。实际启动仍由 _macos_argv 重新选路径。
        binary_key = (self._platform, "binary")
        if binary_only and not self.spec.macos_sandbox_exec and (ready := self._cached_readiness(binary_key)):
            return ready
        sandbox_exec = self.spec.macos_sandbox_exec or shutil.which("sandbox-exec")
        if not sandbox_exec:
            return SandboxReadiness(
                False,
                "SEATBELT_NOT_FOUND",
                "macOS 缺少 sandbox-exec（Seatbelt）",
            )
        if binary_only:
            ready = SandboxReadiness(True, "SEATBELT_BINARY_READY", "sandbox-exec 存在", checks=("binary",))
            if not self.spec.macos_sandbox_exec and sandbox_exec == "/usr/bin/sandbox-exec":
                self._cache_readiness(binary_key, ready)
            return ready
        # profile 编译试跑：真实沙箱内只读校验（写系统目录必须失败）。
        probe_root = tempfile.mkdtemp(prefix="my-agent-seatbelt-")
        try:
            try_path = Path(probe_root) / "shared"
            try_path.mkdir()
            profile = self._macos_profile(
                attempt_view=Path(probe_root) / "view",
                staging=Path(probe_root) / "staging",
                shared=try_path,
            )
            denied = spawn_run(
                [
                    sandbox_exec,
                    "-p",
                    profile,
                    "--",
                    "/bin/sh",
                    "-c",
                    f"touch {shlex.quote(str(try_path / 'x'))}",
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return SandboxReadiness(
                False,
                "SEATBELT_PROBE_ERROR",
                f"Seatbelt 自检异常:{exc}",
                bwrap_path=sandbox_exec,
            )
        finally:
            shutil.rmtree(probe_root, ignore_errors=True)
        if denied.returncode == 0:
            return SandboxReadiness(
                False,
                "SEATBELT_ISOLATION_FAILED",
                "sandbox-exec 未能拦截共享目录写入",
                bwrap_path=sandbox_exec,
            )
        return SandboxReadiness(
            True,
            "SEATBELT_READY",
            "Seatbelt 编译+写拦截自检通过",
            bwrap_path=sandbox_exec,
            checks=("binary", "profile_compile", "shared_write_blocked"),
        )

    def require_ready(self) -> SandboxReadiness:
        """E.6：readiness 失败 → 抛 SANDBOX_UNAVAILABLE（handler=0 由调用方
        以异常拒绝执行实现）。探测结果按平台二进制缓存，避免高频 spawn 重复
        试跑；缓存只存 ready 事实（含失败），spec 路径不影响结论。"""
        if self._ready is None:
            key = (self._platform, self.spec.bwrap_path, self.spec.macos_sandbox_exec,
                   self.spec.network_access and self.spec.egress_route is None)
            cached = self._cached_readiness(key)
            if cached is not None:
                self._ready = cached
            else:
                self._ready = self._cache_readiness(key, _network_checked(self.probe(), self._platform, self.spec))
        if not self._ready.ready:
            raise SandboxUnavailableError(
                f"SANDBOX_UNAVAILABLE: {self._ready.code}: {self._ready.detail}"
            )
        if self.spec.netns_egress_plan is not None:
            from .netns_egress import probe_netns_egress_readiness

            l2_ready = probe_netns_egress_readiness(
                platform_name=self._platform,
                config=self.spec.netns_egress_plan.config,
            )
            if not l2_ready.ready:
                raise SandboxUnavailableError(
                    f"SANDBOX_UNAVAILABLE: {l2_ready.code}: {l2_ready.detail}"
                )
        return self._ready

    # ---------------------------------------------------------------- 执行
    # LLM: 先验证跨平台共享的受限读模式；None 保留旧调用合同，未知值必须在平台分派前拒绝。
    # 函数用途: 检查平台就绪状态和读模式，再组装对应平台的命令包装参数。
    def build_argv(self, command_argv: list[str]) -> list[str]:
        """把命令包装进平台沙箱（E.9：LSP/构建器/validator/后台 shell/脚本
        子进程同一网关入口）。不探测直接构造——调用方必须先 require_ready。"""
        self.require_ready()
        if self.spec.read_mode not in (None, "hide_home", "allowlist"):
            raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_READ_MODE_INVALID")
        if self._platform == "Linux":
            return self._linux_argv(command_argv)
        if self._platform == "Darwin":
            return self._macos_argv(command_argv)
        raise SandboxUnavailableError(
            f"SANDBOX_UNAVAILABLE: 平台无沙箱实现: {self._platform}"
        )

    # LLM: extra_write_roots 来自当前工具的结构化 allowed_write_roots，首项是 canonical
    # task work 临时根；v8 隐藏根必须仍存在才能挂 tmpfs，缺失要失败关闭；写根顺序保持原合同。
    #   隐藏文件必须由最终目录挂载或精确单文件遮罩保护；校验先于 Landlock 包装与任何业务进程启动。
    # 函数用途: 为 Linux 组装 bwrap 参数，验证文件隔离，并让任务临时区与当前项目目录分离。
    def _linux_argv(self, command_argv: list[str], *, netns_name: str | None = None) -> list[str]:
        if self.spec.read_mode == "allowlist" and (
            not self.spec.read_only_root or self.spec.full_access or self.spec.implicit_attempt_write_roots
        ):
            raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: ALLOWLIST_SCOPE_INVALID")
        if self.spec.read_only_root and any(
            not Path(root).is_dir() for root in self.spec.private_read_roots
        ):
            raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: PRIVATE_READ_ROOT_MISSING")
        implicit_roots = (
            (self.spec.attempt_view, self.spec.staging_root)
            if self.spec.implicit_attempt_write_roots
            else ()
        )
        spec = SandboxSpec(
            owner_home=self.spec.owner_home,
            workspace=self.spec.attempt_view,
            public_ro_roots=self.spec.public_read_roots,
            write_roots=(
                *self.spec.extra_write_roots,
                *implicit_roots,
            ),
            bwrap_path=self.spec.bwrap_path,
            protected_persona_root=persona_sandbox_root(self.spec.owner_home, self.spec.protected_persona_root),
            read_only_paths=self.spec.protected_write_paths,
            write_scope_denied_roots=self.spec.write_scope_denied_roots,
            full_access=self.spec.full_access,
            network_access=self.spec.network_access,
            read_only_root=self.spec.read_only_root,
            read_mode=self.spec.read_mode,
            system_read_roots=self.spec.system_read_roots,
            preserve_public_read_root_aliases=self.spec.read_only_root,
            # B7：整根只读形态下，private_read_roots（v8/受限策略的隐藏根）并进 hidden_paths，由 _read_only_root_argv
            # tmpfs 盖住再把工作目录/写根挂回去；H2 的 hidden_paths（插件库）照旧。owner 隔离形态的 private_read_roots
            # 仍走 bwrap 不挂载语义，不受影响（那条路径不读 hidden_paths 的收窄逻辑）。
            # allowlist 从空根显式挂载，不暴露私有祖先；再遮盖祖先会盖掉获准子路径。
            hidden_paths=((*self.spec.private_read_roots, *self.spec.hidden_paths)
                          if self.spec.read_only_root and self.spec.read_mode != "allowlist"
                          else self.spec.hidden_paths),
            credential_file=self.spec.credential_file,
            credential_rpc=self.spec.credential_rpc,
            scratch_root=self.spec.scratch_root,
        )
        route = self.spec.egress_route if self.spec.network_access else None
        if route is not None:
            spec, command_argv = _linux_egress_spec(spec, route, command_argv)
        netns_plan = self.spec.netns_egress_plan
        netns_prefix: list[str] = []
        if netns_plan is not None and route is None:
            if not netns_plan.network_access or not self.spec.network_access:
                spec = replace(spec, network_access=False)
            else:
                from .netns_egress import probe_netns_egress_readiness

                l2_ready = probe_netns_egress_readiness(
                    platform_name=self._platform,
                    config=netns_plan.config,
                )
                if not l2_ready.ready:
                    raise SandboxUnavailableError(f"SANDBOX_UNAVAILABLE: {l2_ready.code}: {l2_ready.detail}")
                target_ns = netns_name or (netns_plan.topology.netns_name if netns_plan.topology is not None else "")
                if not target_ns:
                    raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: NETNS_PLAN_MISSING_TOPOLOGY")
                netns_prefix = [l2_ready.ip_path, "netns", "exec", target_ns]
                spec = replace(spec, network_access=True)
        argv = build_bwrap_argv(spec)
        _require_linux_file_isolation(spec.hidden_paths, argv)
        wrapped = self._wrap_with_landlock([*argv, "--", *command_argv])
        return [*netns_prefix, *wrapped] if netns_prefix else wrapped

    # LLM: G5：登记了 Gateway 端口且 Landlock 就绪时，用启动器把 bwrap argv 包一层（exec bwrap 前按端口拒绝）。包不包只看
    #   landlock_net_readiness——它和 gateway_isolation_fact 读同一个探测，所以“包了”必然 applied、“没包”必然 unavailable:<原因>，
    #   不会出现“报了 applied 其实没挡”。环境没能力时不包、命令照跑（如实报 unavailable、靠第 (2) 层兜底）；施加失败的 fail-closed
    #   在启动器里（exec 前失败即非零退出、不 exec）。没登记端口时原样返回，Linux 既有 argv 逐字节不变。
    #   -B 必须显式传入：-I 会忽略 PYTHONDONTWRITEBYTECODE，离线包启动器不能往不可变 runtime 写标准库缓存。
    #   资源层为原生helper时合成单跳，仍先施加Landlock再应用资源限制，非helper路径保持原argv。
    # 函数用途: Linux 下按就绪情况给 bwrap argv 套 Landlock 端口拒绝启动器，启动过程不写字节码缓存。
    def _wrap_with_landlock(self, bwrap_argv: list[str]) -> list[str]:
        ports = self.spec.deny_gateway_ports
        if not ports:
            return bwrap_argv
        ready, _reason = landlock_net_readiness(self.spec.bwrap_path)
        if not ready:
            return bwrap_argv
        deny = ",".join(str(port) for port in dict.fromkeys(ports))
        helper = find_sandbox_helper()
        if helper and bwrap_argv[:1] == [helper]:
            return [helper, "--deny", deny, *bwrap_argv[1:]]
        # -I 隔离模式跑启动器：忽略 PYTHONPATH/用户 site，避免 Gateway 的 PYTHONPATH 或脚本目录遮住 ctypes/os（ae 复审）。
        return [sys.executable, "-I", "-B", str(_LANDLOCK_LAUNCHER), "--deny", deny, "--", *bwrap_argv]

    # LLM: 本沙箱这次对 Gateway 端口隔离的结构化事实，唯一来源是模块级 gateway_isolation_status（见其注释）：
    #   按“平台 + 本 spec 登记的端口 + Landlock 就绪”算，和 /status、_wrap_with_landlock 的包裹决定同一个探测。不依赖副作用。
    # 函数用途: 返回本沙箱这次对 Gateway 端口隔离的结构化事实。
    def gateway_isolation_fact(self) -> str:
        if ((self.spec.egress_route is not None or self.spec.netns_egress_plan is not None)
                and self.spec.network_access and self.spec.deny_gateway_ports and self._platform == "Linux"):
            # 出站路由或 L2 netns 下，宿主回环与 Gateway 端口在命名空间/nftables 层不可达。
            return "applied"
        return gateway_isolation_status(self.spec.deny_gateway_ports, bwrap_path=self.spec.bwrap_path)

    # LLM: macOS与Linux共用显式写根和保护投影；权限已明确时不能从cwd或attempt_view推断写许可。
    # Linux; never infer write permission from attempt_view/cwd when the boundary is explicit.
    # 函数用途: 为 macOS 命令生成压缩并有界复用的Seatbelt参数；动态人格来源仍每次复核。
    def _macos_argv(self, command_argv: list[str]) -> list[str]:
        sandbox_exec = self.spec.macos_sandbox_exec or shutil.which("sandbox-exec")
        if not sandbox_exec:
            raise SandboxUnavailableError(
                "SANDBOX_UNAVAILABLE: SEATBELT_NOT_FOUND: 缺少 sandbox-exec"
            )
        profile = build_macos_sandbox_profile(self.spec)
        route = self.spec.egress_route if self.spec.network_access else None
        if route is not None:
            command_argv = [*_macos_egress_env_prefix(route, command_argv), *command_argv]
        return [sandbox_exec, "-p", profile, "--", *command_argv]

    # LLM: 就绪/argv 仍走唯一平台边界；allowlist cwd 复用插件工厂的同一根覆盖判定，未获准则 Popen 前结构化拒绝。
    #   macOS 显式传工作目录，Linux 靠 bwrap --chdir；同步进程带宿主来源擦洗上界，不从业务 argv 推断秘密。
    # 函数用途: 执行非交互沙箱命令并响应本 run 的取消；已取消不启动，运行中取消回收完整组后抛 ToolCancelled。
    def run(
        self,
        command_argv: list[str],
        *,
        timeout: float = 120.0,
        grace_seconds: float = 2.0,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess:
        """超时返回原 143；取消抛共用 ToolCancelled。脱组后代的写边界仍由平台沙箱保护。"""
        raise_if_cancelled()
        self.require_ready()
        options = SandboxProcessOptions(timeout, grace_seconds, capture_output,
                                        _sandbox_process_cwd(self.spec, self._platform), self.spec.host_credential_env_names)
        netns_plan = self.spec.netns_egress_plan
        if netns_plan is not None and netns_plan.network_access and self.spec.network_access and self._platform == "Linux":
            from .netns_egress import NetnsEgressError, default_netns_manager

            manager = default_netns_manager()
            try:
                handle = manager.provision(netns_plan)
            except NetnsEgressError as exc:
                raise SandboxUnavailableError(f"SANDBOX_UNAVAILABLE: {exc.code}: {exc.detail}") from exc
            try:
                ns_name = handle.topology.netns_name if handle.topology is not None else None
                argv = self._linux_argv(command_argv, netns_name=ns_name)
                if self.spec.credential_file is not None:
                    return _run_credentialed_sandbox_process(argv, options, self.spec.credential_file)
                return run_sandbox_process(argv, options)
            finally:
                report = handle.teardown()
                if not report.ok:
                    logging.getLogger("agent_py_agent.egress.netns").warning(
                        "netns_teardown_incomplete netns=%s veth=%s errors=%s",
                        report.netns_name,
                        report.veth_host,
                        report.errors,
                    )
        argv = self.build_argv(command_argv)
        if self.spec.credential_file is not None:
            return _run_credentialed_sandbox_process(argv, options, self.spec.credential_file)
        return run_sandbox_process(argv, options)

    # ------------------------------------------------------ macOS SBPL 构造
    # LLM: 规则只投影结构化沙箱事实；Full Access保留精确人格/控制路径拒写，不能放宽宿主私有根或禁网。
    # broad write deny but still applies precise persona/control-path denies.
    # LLM: 普通允许/禁止按共享路径优先级编译；精确锁与宿主保护最后覆盖，不能由窄写根穿透。同步文件门与 Linux 同文件测试。
    # 函数用途: 用真实Unicode路径生成基础Seatbelt规则，让授权目录可写且绝对保护仍只读。
    @staticmethod
    def _macos_profile(
        *,
        attempt_view: Path,
        staging: Path,
        shared: Path,
        protected_persona_root: Path | None = None,
        write_roots: tuple[Path, ...] = (),
        write_protection: SandboxWriteProtection | None = None,
        implicit_attempt_write_roots: bool = True,
        full_access: bool = False,
    ) -> str:
        """Seatbelt 策略：默认放行（mach/网络/进程语义同 bwrap：隔离文件为主）
        → 禁所有文件写 → 只对 attempt view + staging + extra 授权根
        （+ /dev 设备）重新开写。共享 workspace 保持只读（file-read* 默认
        放行，file-write* 拒绝）。

        full_access（单租户/显式全权，G6）：不加 file-write deny，文件语义
        与宿主一致，网关统一 + readiness 检查仍生效；persona 文件若在可写
        区内仍以更精确的 literal deny 强制只读。"""
        protection = write_protection or SandboxWriteProtection()
        protected_write_paths, write_scope_denied_roots = protection.absolute_paths, protection.denied_roots
        if full_access:
            lines = ["(version 1)", "(allow default)"]
            lines.extend(_macos_write_scope_rules(write_roots, write_scope_denied_roots))
            lines.extend(_readonly_path_denies(protected_write_paths))
            persona_denies = _persona_file_literal_denies(protected_persona_root, all_owners=True)
            if persona_denies:
                lines.extend(persona_denies)
            return "\n".join(lines)
        effective_write_roots = [str(path.resolve()) for path in write_roots]
        if implicit_attempt_write_roots:
            effective_write_roots.extend(
                (str(attempt_view.resolve()), str(staging.resolve()))
            )
        effective_write_roots = list(dict.fromkeys(effective_write_roots))
        lines = [
            "(version 1)",
            "(allow default)",
            "(deny file-write*)",
            '(allow file-write* (subpath "/dev") (literal "/dev/null")'
            + "".join(f' (subpath {_seatbelt_string_literal(root)})' for root in effective_write_roots)
            + ")",
        ]
        lines.extend(_macos_write_scope_rules(tuple(Path(path) for path in effective_write_roots), write_scope_denied_roots))
        lines.extend(_readonly_path_denies(protected_write_paths))
        persona_denies = _persona_file_literal_denies(protected_persona_root)
        if persona_denies:
            # Seatbelt 后写覆盖先写（本机实测 2026-09-26）：这些 deny 写在写根 allow 之后才生效，
            # persona 文件在可写区内也保持只读。顺序不能调换。
            lines.extend(persona_denies)
        return "\n".join(lines)

# LLM: 只缓存已格式化的不可变规则，键含规范cwd/owner/写根/网络以及全部额外边界；不缓存来源、目录或就绪裁决。
# 函数用途: 有界复用完整profile字符串，最多保留128个不同边界。
@lru_cache(maxsize=128)
def _cached_macos_profile(key: tuple, rules: tuple[str, ...]) -> str:
    return "\n".join(rules)


def _custom_or_aliased(paths, declared):
    selected = tuple(path for path in paths if path in declared)
    actual = iter(resolve_protection_paths(selected))
    return tuple(path for path in paths if path not in declared or next(actual) != path)


# LLM: 生成前和返回前核验人格/任意本地来源，异常或保护集合变化失败关闭；默认名称通配，自定义来源保留精确路径和祖先。
#   只复用最终字符串；符号链接、来源配置、显式保护与所有spec边界的当前投影均参与cache输入。
# 函数用途: 生成生产完整Seatbelt配置，不让规则数量随普通owner数量线性增长。
def build_macos_sandbox_profile(spec: AttemptSandboxSpec) -> str:
    root = persona_sandbox_root(spec.owner_home, spec.protected_persona_root)
    agent = agent_home_root_for_owner(root) if root is not None else None
    full = spec.full_access and agent is not None
    compact = full and bool(spec.protected_write_patterns) and spec.foreground_admin_full_access is not True
    # 具体宿主投影可带额外 owner 声明；布局投影不展开为每个 owner 的路径。
    declared = tuple(dict.fromkeys(
        home for path in (*spec.protected_write_paths, *spec.hidden_paths)
        if (home := owner_home_containing(path, agent)) is not None
    )) if compact else ()
    memo, items = _sandbox_persona_projection(root, all_owners=spec.full_access, declared_homes=declared)
    paths = tuple(item.path for item in items)
    persona_rules: list[str] = []
    readonly_aliases: tuple[Path, ...] = ()
    hidden_aliases: tuple[Path, ...] = ()
    if memo is not None:
        persona_rules = _macos_persona_rules(agent, compact=compact)
        if compact:
            spec = _compact_macos_host_spec(spec, agent, declared)
            explicit = {root, *memo.process_homes}
            paths = tuple(item.path for item in items if item.path.parent in explicit or item.identity
                          or item.configuration or item.path.is_symlink())
        if compact or spec.foreground_admin_full_access is True:
            homes = dict.fromkeys((*memo.macos_alias_homes, *memo.process_homes, *declared))
            if spec.foreground_admin_full_access is True:
                homes.pop(agent / "owners/local/main", None)
            readonly_aliases, hidden_aliases = macos_host_alias_paths(tuple(homes))
    base = AttemptExecutionSandbox._macos_profile(
        attempt_view=spec.attempt_view, staging=spec.staging_root, shared=spec.shared_workspace,
        write_roots=spec.extra_write_roots, full_access=spec.full_access,
        implicit_attempt_write_roots=spec.implicit_attempt_write_roots,
        write_protection=SandboxWriteProtection((), spec.write_scope_denied_roots))
    readonly = spec.protected_write_paths
    if agent is not None and not spec.full_access and spec.protected_write_patterns:
        declared = set(host_readonly_paths(agent, root))
        declared_hidden = set(host_managed_store_dirs(agent, root))
        readonly = _custom_or_aliased(readonly, declared)
        hidden = _custom_or_aliased(spec.hidden_paths, declared_hidden)
        spec = replace(spec, hidden_paths=hidden)
        persona_rules.extend(_pattern_write_denies(macos_readonly_patterns(agent, root)))
    write_denies = [*_readonly_path_denies((*readonly, *readonly_aliases)), *_readonly_path_denies(paths), *persona_rules]
    if full or any(path.is_file() for path in paths):
        write_denies.append("(deny file-link)")
    rules = (base, *_spec_rules(spec, persona_paths=(*paths, *readonly_aliases, *hidden_aliases),
                               write_denies=tuple(write_denies)), *_hidden_path_rules(hidden_aliases))
    cred_key = (
        (spec.credential_file.read_fd, spec.credential_file.env_path)
        if spec.credential_file is not None
        else None
    )
    source_key = _persona_projection_key(memo, items)
    key = (spec.attempt_view.resolve(strict=False), root.resolve(strict=False) if root is not None else None,
           tuple(path.resolve(strict=False) for path in spec.extra_write_roots), spec.network_access, cred_key, source_key)
    profile = _cached_macos_profile(key, rules)
    # 复核本次实际编译的来源，最后核实布局。已失效的启动不应替下一次启动预先发布新布局。
    current = _sandbox_persona_projection(root, all_owners=spec.full_access, declared_homes=declared, expected_layout=memo)
    if source_key != _persona_projection_key(*current) or (memo is not None and not memo.is_current()):
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: PATH_AGENTS_SOURCE_PROTECTION_INVALID: changed protection")
    return profile


def _persona_projection_key(memo, items):
    # 单 owner 沿用路径集合比较。全权档还要防止普通 owner 变更以及路径相同但来源换代。
    if memo is None:
        return frozenset(item.path for item in items)
    return memo.stamp, items


# LLM: 只替换本次已核验owner的标准声明；自定义保护和canonical别名保留，固定正则覆盖未来owner，不再枚举。
#   原spec不可变，动态来源身份仍由完整profile入口前后复核，不能把字符串压缩当成权限缓存。
# 函数用途: 在最终编译层压缩具体宿主快照，兼容一次枚举的旧API而不膨胀Seatbelt配置。
def _compact_macos_host_spec(spec: AttemptSandboxSpec, agent: Path, homes: tuple[Path, ...]) -> AttemptSandboxSpec:
    compact = _macos_all_owner_paths(agent)
    readonly = {path for home in homes for path in host_readonly_paths(agent, home)}
    hidden = {path for home in homes for path in host_managed_store_dirs(agent, home)}
    changes = {
        'protected_write_paths': tuple(path for path in spec.protected_write_paths if path not in readonly),
        'hidden_paths': tuple(path for path in spec.hidden_paths if path not in hidden),
    }
    for field_name, projected_name, operation in (
        ('protected_write_patterns', 'patterns', ''),
        ('protected_directory_write_patterns', 'directory_write_patterns', 'write'),
        ('protected_directory_unlink_patterns', 'directory_unlink_patterns', 'unlink'),
    ):
        declared = {pattern for home in homes for pattern in host_readonly_patterns(agent, home, directory_operation=operation)}
        custom = tuple(pattern for pattern in getattr(spec, field_name) if pattern not in declared)
        changes[field_name] = tuple(dict.fromkeys((*custom, *getattr(compact, projected_name))))
    return replace(spec, **changes)


def _macos_persona_rules(agent: Path, *, compact: bool) -> list[str]:
    pattern = rf"^{macos_owner_prefix(agent)}/(SOUL\.md|USER\.md|AGENTS\.md|persona)(/|$)"
    rules = _pattern_write_denies((pattern,))
    if not compact:  # 紧凑的宿主投影自身已经包含这组目录规则。
        rules.extend(_pattern_write_denies(macos_persona_ancestor_patterns(agent), directories=True))
    return rules


def _macos_owner_read_scope(spec: AttemptSandboxSpec) -> tuple[Path, Path] | None:
    """返回宿主投影的规范 owner/owners 边界；受限插件模式不额外重开 owner。"""
    if spec.full_access or spec.read_mode is not None or not spec.protected_write_patterns:
        return None
    home = persona_sandbox_root(spec.owner_home, spec.protected_persona_root)
    agent = agent_home_root_for_owner(home) if home is not None else None
    if agent is None:
        return None
    return home, agent / "owners"


# owner 墙先施加，随后 private 规则只能收窄；写根仍不能越过其它 owner。
def _macos_cross_owner_rules(spec: AttemptSandboxSpec) -> list[str]:
    scope = _macos_owner_read_scope(spec)
    if scope is None:
        return []
    home, owners = scope
    roots = {path.resolve(strict=False) for path in (*spec.extra_write_roots, *((spec.attempt_view, spec.staging_root) if spec.implicit_attempt_write_roots else ()))}
    writable = {path for path in roots if home == path or home in path.parents}
    # 宿主外的显式写根可重放，兄弟owner与覆盖owners的宽祖先不可在墙之后重新放行。
    replay = writable | {path for path in roots if path != owners and owners not in path.parents and path not in owners.parents}
    return [f"(deny file-read* file-write* (subpath {_seatbelt_string_literal(str(owners))}))",
            f"(allow file-read* (subpath {_seatbelt_string_literal(str(home))}))",
            *(f"(allow file-write* (subpath {_seatbelt_string_literal(str(path))}))" for path in sorted(writable)),
            *_macos_write_scope_rules(tuple(sorted(replay)), spec.write_scope_denied_roots),
            *_ancestor_metadata_rules((owners,), {home})]


# LLM: H2正则只用本次规范owner锚点及原声明，不取环境变量；在读放行之后拒绝，覆盖尚未创建的托管位置。
# 函数用途: 为压缩宿主投影补齐当前owner或全owner存储的读写隐藏。
def _macos_host_hidden_rules(spec: AttemptSandboxSpec) -> list[str]:
    if not spec.protected_write_patterns:
        return []
    home = persona_sandbox_root(spec.owner_home, spec.protected_persona_root)
    agent = agent_home_root_for_owner(home) if home is not None else None
    if agent is None:
        return []
    pattern = macos_hidden_pattern(agent, None if spec.full_access else home, foreground_admin_full_access=spec.foreground_admin_full_access)
    return [f"(deny file-read* file-write* (regex {_seatbelt_string_literal(pattern)}))"]


# LLM: Full Access 和普通形态共用同一条目顺序；绝对保护由调用方最后追加，不能在这里被写授权覆盖。
# 函数用途: 按原优先级和真实Unicode路径编译普通禁止与窄授权，空禁止列表保持原规则。
def _macos_write_scope_rules(allowed: tuple[Path, ...], denied: tuple[Path, ...]) -> list[str]:
    if not denied:
        return []
    lines = []
    for root, writable in ordered_write_scope_roots(allowed, denied):
        encoded = _seatbelt_string_literal(str(root))
        lines.append(f'({"allow" if writable else "deny"} file-write* (literal {encoded}) (subpath {encoded}))')
    return lines


# LLM: 两平台同步run共用cwd判定；获准根的祖先仅以元数据/空目录脚手架可达，其余cwd仍拒绝，不扩大内容读取。
#   macOS 用 Popen cwd 显式切目录；Linux cwd=None 由已构造 argv 的 --chdir 在命名空间内切换。
# 函数用途: 决定同步沙箱启动使用的工作目录，未获准时在启动前抛结构化不可用错误。
def _sandbox_process_cwd(spec: AttemptSandboxSpec, platform_name: str) -> Path | None:
    roots = (*spec.system_read_roots, *spec.public_read_roots, *spec.extra_write_roots)
    if spec.read_mode == "allowlist" and not allowlisted_directory(spec.attempt_view, roots, metadata_ancestor=True):
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_CWD_NOT_ALLOWLISTED")
    return spec.attempt_view if platform_name == "Darwin" else None


# LLM: 只读隔离事实由平台沙箱实现决定，是 Shell 回执 external_host_paths_hidden 的唯一来源：Linux bwrap 只挂载授权根，
#   未挂载的宿主路径看不到；macOS Seatbelt 是 allow default 加写拒绝，读取不受限，宿主路径读得到。不能把 owner 隔离模式
#   一律说成“宿主路径已隐藏”。平台读边界变化时（例如给 Seatbelt 加读拒绝）必须同步这里与 test_sandbox.py。
# 函数用途: 判断当前平台的进程沙箱是否隐藏未授权的宿主路径。
def sandbox_hides_host_paths(platform_name: str | None = None) -> bool:
    return (platform_name or platform.system()) == "Linux"


# LLM: Seatbelt 规则“后写覆盖先写”（本机实测 2026-09-26：先拒绝根再放行子目录，子目录可读；顺序颠倒则子目录也被拒）。
#   公开解释器根可能有 symlink 别名；拒读范围按真实路径裁决，但显式授权的原路径和 realpath 都必须放行。
#   所以先写全部拒读根（my-agent 根，开关打开时还有用户家目录），再逐个放行本 owner 的可见范围，最后放行上层目录的元数据；
#   与 Linux 挂载视图对齐；途中软链接仅补 literal metadata，不授予别名父目录读取。写规则保持原样。
# 函数用途: 按真实Unicode路径生成owner隔离的读拒绝与放行；Full Access或无拒读根时返回空列表。
def _private_read_rules(spec: AttemptSandboxSpec) -> list[str]:
    if spec.full_access or not spec.private_read_roots:
        return []
    hidden = tuple(sorted({Path(path).resolve(strict=False) for path in spec.private_read_roots}))
    visible = {Path(path).resolve(strict=False) for path in (
        spec.owner_home, spec.shared_workspace, spec.attempt_view, spec.staging_root,
        *spec.system_read_roots, *spec.public_read_roots, *spec.extra_write_roots)}
    visible.update(Path(path).expanduser().absolute() for path in spec.public_read_roots)
    visible.update(Path(path).expanduser().absolute() for path in spec.extra_write_roots)
    scope = _macos_owner_read_scope(spec)
    link_roots = (*visible, *spec.system_read_roots, *spec.public_read_roots, *spec.extra_write_roots)
    if scope is not None:
        home, owners = scope

        def foreign(path: Path) -> bool:
            return path.is_relative_to(owners) and not (
                path.is_relative_to(home) or home.is_relative_to(path))

        # 正根也必须与 owner 墙取交集，含通向其它 owner 的链接；祖先仅能恢复本 owner。
        visible = {home if path.is_relative_to(owners) and home.is_relative_to(path) else path
                   for path in visible if not foreign(path) and not foreign(path.resolve(strict=False))}
        link_roots = tuple(path for path in link_roots
                           if not foreign(Path(path).absolute()) and not foreign(Path(path).resolve(strict=False)))
    allowed = []
    for path in sorted(visible):
        predicate = f"(subpath {_seatbelt_string_literal(str(path))})"
        if scope is not None and owners.is_relative_to(path):
            predicate = (f"(require-all {predicate} (require-any "
                         f"(subpath {_seatbelt_string_literal(str(home))}) "
                         f"(require-not (subpath {_seatbelt_string_literal(str(owners))}))))")
        allowed.append(f"(allow file-read* {predicate})")
    return [*(f"(deny file-read* (subpath {_seatbelt_string_literal(str(root))}))" for root in hidden),
            *allowed, *_symlink_metadata_rules(link_roots),
            *_ancestor_metadata_rules(hidden, visible)]


# LLM: allowlist 先拒读再放授权根；3a 在 macOS 26.4 沙箱外实测仅 metadata 的 / 导致 SIGABRT，根一级 read-data 才能启动。
#   / 只用 literal，风险是可见顶层目录名，不可读其子目录；路径链节点只补 metadata，不能给 subpath/data。
# 函数用途: 按真实Unicode路径生成有限读规则，保留最小启动读取与链接解析，不递归开放宿主根。
def _allowlist_read_rules(spec: AttemptSandboxSpec) -> list[str]:
    visible: set[Path] = set()
    for raw in (*spec.system_read_roots, *spec.public_read_roots, *spec.extra_write_roots):
        try:
            path = Path(raw).expanduser().absolute()
            visible.update((path, path.resolve(strict=False)))
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    allowed = sorted(_seatbelt_string_literal(str(path)) for path in visible)
    return ["(deny file-read*)",
            '(allow file-read-data (literal "/"))',
            *(f"(allow file-read* (subpath {path}))" for path in allowed),
            *_symlink_metadata_rules((*spec.system_read_roots, *spec.public_read_roots, *spec.extra_write_roots)),
            *_ancestor_metadata_rules((Path("/"),), visible)]


# LLM: 仅 lstat/readlink 当前节点；不存在或不可读取时不猜目标、不扩权。逐分量链解析调用，无写入副作用。
# 函数用途: 读取一个真实软链接的目标文本，普通路径或不可核验节点返回 None。
def _readlink_node(path: Path) -> str | None:
    try:
        if not stat.S_ISLNK(path.lstat().st_mode):
            return None
        return os.readlink(path)
    except OSError:
        return None


# LLM: 逐分量 lstat/readlink，最多解引用 40 个软链接；相对目标和 .. 按当时当前位置处理，不能提前 normpath 跳掉节点。
#   只返回经过的链接名称，不授权目标/父目录数据；循环、缺路径仅保留已观察到的 metadata，不据此判启动成功。
# 函数用途: 找齐放行路径途中的软链接节点，避免仅 realpath 和原路径漏掉中间目录别名。
def _symlink_path_nodes(raw: Path) -> tuple[Path, ...]:
    try:
        parts = Path(raw).expanduser().absolute().parts
    except (OSError, RuntimeError, TypeError, ValueError):
        return ()
    pending = deque(parts[1:])
    current, hops = Path("/"), 0
    nodes: list[Path] = []
    while pending and hops < 40:
        part = pending.popleft()
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        target = _readlink_node(candidate)
        if target is None:
            current = candidate
            continue
        nodes.append(candidate)
        hops += 1
        parsed = Path(target)
        if parsed.is_absolute():
            current = Path("/")
        pending.extendleft(reversed(parsed.parts[1:] if parsed.is_absolute() else parsed.parts))
    return tuple(dict.fromkeys(nodes))


# LLM: 仅对已授权路径的真实链接及其祖先给literal metadata；解析链中的安装bin不能获得subpath或read-data。
# 函数用途: 补齐链接链祖先的精确元数据读取，保留旧链接节点API和未授权兄弟目录的拒读。
def _symlink_metadata_rules(roots: tuple[Path, ...]) -> list[str]:
    nodes = {node for root in roots for node in _symlink_path_nodes(root)}
    paths = sorted({_seatbelt_string_literal(str(path)) for node in nodes for path in (node, *node.parents)})
    return [f"(allow file-read-metadata (literal {path}))" for path in paths]


# LLM: 拒读根按 subpath 连同根目录本身一起拒绝；放行子目录之后，根与放行目录之间的上层目录仍拿不到元数据。git、node 的
#   realpath、python -m venv 规范化路径时要逐级 lstat，会报 Operation not permitted 退出（2026-09-26 本机复现，owner 工作区
#   在 ~/.my-agent 之下）。所以只对这些上层目录按 literal 放行 file-read-metadata：能 stat 目录本身，仍不能列目录、不能读同级。
# 函数用途: 用真实Unicode名称生成放行目录祖先的精确元数据规则；没有这类目录时返回空列表。
def _ancestor_metadata_rules(hidden_roots: tuple[Path, ...], visible: set[Path]) -> list[str]:
    ancestors = sorted({_seatbelt_string_literal(str(parent)) for path in visible for parent in path.parents
                        if any(parent == root or root in parent.parents for root in hidden_roots)})
    if not ancestors:
        return []
    return ["(allow file-read-metadata " + " ".join(f"(literal {path})" for path in ancestors) + ")"]


# LLM: H2：宿主托管存储对模型命令既不可读也不可写。Seatbelt 后写覆盖先写，所以这些拒绝必须排在整份规则最后，压过 owner home 的读放行；
#   存储在 owner home 内，上层目录本来就可读，不需要额外的元数据放行。改动须同步 test_host_managed_store_access.py 的真实 sandbox-exec 用例。
# 函数用途: 将实际托管存储目录按真实Unicode路径转成Seatbelt读写拒绝，覆盖所有读放行。
def _hidden_path_rules(paths: tuple[Path, ...]) -> list[str]:
    roots = sorted({_seatbelt_string_literal(str(Path(path).resolve(strict=False))) for path in paths})
    return [f"(deny file-read* file-write* (subpath {root}))" for root in roots]


# LLM: 命名无关的投影只增加拒写；Full Access与文件门共用全owner集合，已有多链接启动前失败关闭。
# 函数用途: 给可见owner的人格文件、完整persona控制域和本地来源生成Seatbelt精确拒写。
def _persona_file_literal_denies(protected_persona_root: Path | None, *, all_owners: bool = False) -> list[str]:
    if protected_persona_root is None:
        return []
    memo, items = _sandbox_persona_projection(protected_persona_root, all_owners=all_owners)
    paths = tuple(item.path for item in items)
    rules = _readonly_path_denies(paths)
    if memo is not None:
        rules.extend(_macos_persona_rules(memo.owners.parent, compact=False))
    if memo is not None or any(path.is_file() for path in paths):
        rules.append("(deny file-link)")
    return rules


# LLM: 要求断网时，平台沙箱本身可用还不够，必须真能隔离网络：Linux 实跑一次 bwrap --unshare-net（容器里缺 NET_ADMIN
#   时回环配置会失败），macOS 实跑一次带 (deny network*) 的 Seatbelt。失败按沙箱不可用 fail-closed，
#   不能让命令以“bwrap 启动失败”的形态跑完再被误判成程序自己的输出。结果由 require_ready 随 readiness 缓存。
#   隔离解释器显式禁写缓存，不依赖会被 -I 忽略的环境变量。
# 函数用途: 平台沙箱可用且要求断网时，无缓存写入地探测能否切断网络；其余情况原样返回平台探测结果。
def _network_checked(report: SandboxReadiness, platform_name: str, spec: AttemptSandboxSpec) -> SandboxReadiness:
    if not report.ready or (spec.network_access and spec.egress_route is None):
        return report
    command = [sys.executable, "-I", "-B", "-S", "-c", "pass"]
    if platform_name == "Linux":
        argv = [str(spec.bwrap_path or find_bwrap()), "--unshare-net", "--ro-bind", "/", "/", "--dev", "/dev", "--", *command]
    else:
        binary = spec.macos_sandbox_exec or shutil.which("sandbox-exec")
        argv = [str(binary), "-p", "(version 1)\n(allow default)\n(deny network*)", "--", *command]
    try:
        completed = spawn_run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is None or completed.returncode != 0:
        return SandboxReadiness(False, "SANDBOX_NETWORK_ISOLATION_UNAVAILABLE", "本机沙箱无法切断网络")
    return SandboxReadiness(True, "SANDBOX_READY", "沙箱可用且能切断网络")


# LLM: spec附加规则按固定顺序拼接；所有写allow之后复核Git指针/别名并拒写控制文件，随后祖先、隐藏、断网与端口拒绝；
#   隐藏路径排在读放行之后，断网与端口拒绝排最后（Seatbelt 后写覆盖先写；两条 deny 先后不影响结果）。上级目录规则只拒写，
#   不影响前面的读规则。G4 的端口拒绝只在 deny_gateway_ports 非空时出现，空时逐字节不变。
# 函数用途: 按owner墙、private/授权读边界、绝对拒写、Git保护、祖先、隐藏和网络顺序汇总规则。
def _macos_credential_fd_rules(spec: AttemptSandboxSpec) -> list[str]:
    cred_file = spec.credential_file
    if cred_file is None:
        return []
    read_fd = getattr(cred_file, "read_fd", None)
    env_path = str(getattr(cred_file, "env_path", "") or "")
    if type(read_fd) is not int or read_fd < 3 or env_path != f"/dev/fd/{read_fd}":
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: CREDENTIAL_FD_SPEC_INVALID")
    fd_literal = _seatbelt_string_literal(env_path)
    return [
        '(allow file-read-metadata (literal "/dev") (literal "/dev/fd"))',
        f"(allow file-read* (literal {fd_literal}))",
        f"(deny file-write* (literal {fd_literal}))",
    ]


# LLM: 携卡沙箱与普通沙箱同口径接入前台子进程准入（T7-03）：每次单次 spawn+wait 外层申请名额（不包重试循环），
#   owner 键与准入超时的 143 结果都复用 process_run 的同一实现；排队耗掉的时间计入同一总期限，
#   仅在物理退出确认后归还名额，未见退出时留探针交闸门后台确证。
# 函数用途: 在携卡沙箱内运行非交互命令，受前台子进程准入约束；可识别的侧车竞态在同一期限内重试。
def _run_credentialed_sandbox_process(
    argv: list[str],
    options: SandboxProcessOptions,
    credential_file: ChildCredentialFile,
) -> subprocess.CompletedProcess:
    from ..common.cancellation import register_cancellation_callback
    from ..common.subprocess_admission import (
        SubprocessAdmissionTimeout,
        global_subprocess_admission,
        record_lease_process_exit,
    )
    from ..tooling._subprocess_env_scrub import scrub_subprocess_env
    from ..tooling.process_output_capture import ProcessOutputCapture
    from ..tooling.sandbox import prune_transient_bwrap_sidecar_mounts
    from .process_run import (
        _admission_timeout_result,
        _close_process_pipes,
        _drain_stopped_process,
        _ProcessRun,
        _sandbox_admission_owner_key,
        _wait_for_process,
    )

    deadline = time.monotonic() + max(0.0, options.timeout)
    owner_key = _sandbox_admission_owner_key(options)
    current_argv = argv
    result = None
    for attempt in range(4):
        raise_if_cancelled()
        remaining = options.timeout if attempt == 0 else max(0.0, deadline - time.monotonic())
        if result is not None and remaining <= 0:
            return result
        if attempt > 0:
            credential_file.rewind()
        try:
            with global_subprocess_admission().slot(
                owner_key=owner_key,
                kind="sandbox",
                timeout_seconds=remaining,
                check_cancelled=raise_if_cancelled,
            ) as lease:
                proc: subprocess.Popen | None = None
                try:
                    run_timeout = remaining if lease.state != "active" else max(0.0, deadline - time.monotonic())
                    if lease.state == "active" and remaining > 0 and run_timeout <= 0:
                        return _admission_timeout_result(argv, options)
                    spawn_argv, landlock_fds = adopt_prebuilt_landlock_ruleset(current_argv)
                    child_env = scrub_subprocess_env(
                        dict(os.environ),
                        host_credential_env_names=options.host_credential_env_names,
                    )
                    child_env["MY_AGENT_CREDENTIAL_FILE"] = str(credential_file.env_path)
                    pass_fds = tuple(dict.fromkeys((*landlock_fds, int(credential_file.read_fd))))
                    proc = spawn_popen(
                        spawn_argv,
                        cwd=options.cwd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE if options.capture_output else None,
                        stderr=subprocess.PIPE if options.capture_output else None,
                        start_new_session=True,
                        env=child_env,
                        pass_fds=pass_fds,
                    )
                    state = _ProcessRun(proc, options.grace_seconds)
                    try:
                        if options.capture_output:
                            state.capture = ProcessOutputCapture(proc)
                        with register_cancellation_callback(state.stop):
                            result = _wait_for_process(state, argv, run_timeout)
                    except BaseException:
                        state.stop()
                        _drain_stopped_process(state)
                        raise
                    finally:
                        state.close()
                        if state.capture is not None:
                            state.capture.finish(0)
                        _close_process_pipes(proc)
                finally:
                    record_lease_process_exit(lease, proc)
        except SubprocessAdmissionTimeout as exc:
            return _admission_timeout_result(argv, options, detail=str(exc))
        result.args = argv
        if options.capture_output and result.returncode not in (0, 143) and not result.stdout and attempt < 3:
            pruned = prune_transient_bwrap_sidecar_mounts(current_argv, result.stderr or "")
            if pruned is not None:
                current_argv = pruned
                continue
        return result


def _spec_rules(spec: AttemptSandboxSpec, *, persona_paths: tuple[Path, ...] | None = None,
                write_denies: tuple[str, ...] = ()) -> list[str]:
    read_rules = _allowlist_read_rules(spec) if spec.read_mode == "allowlist" else _private_read_rules(spec)
    rpc = ([f"(allow network-outbound (remote unix-socket (literal {_seatbelt_string_literal(str(spec.credential_rpc))})))"]
           if spec.credential_rpc else [])
    process_rules = (["(deny process-info* (require-all (require-not (target self)) (require-not (target children))))"]
                     if spec.restrict_process_info else [])
    return [*process_rules, *_macos_cross_owner_rules(spec), *read_rules, *write_denies, *_macos_git_write_denies(spec),
            *_ancestor_write_denies(spec, persona_paths=persona_paths), *_pattern_write_denies(spec.protected_write_patterns),
            *_pattern_write_denies(spec.protected_directory_write_patterns, directories=True),
            *_pattern_write_denies(spec.protected_directory_unlink_patterns, directories=True, unlink_only=True),
            *_macos_host_hidden_rules(spec), *_hidden_path_rules(spec.hidden_paths),
            *_macos_credential_fd_rules(spec), *_network_rules(spec.network_access),
            *_gateway_port_denies(spec.deny_gateway_ports), *_macos_egress_rules(spec), *rpc]


# LLM: 正则拒写（H3）：模式是 POSIX ERE，按 JSON 字符串写进规则（本机实测 SBPL 的 regex 认普通字符串）。只拒写，排在写根放行
#   之后才能盖过它（Seatbelt 后写覆盖先写）；目录规则必须限制 vnode 类型，业务祖先只保护删除/改名。没有模式时返回空列表。
# 函数用途: 按顶层分支拆分超长正则并逐条验证字节硬门；目录vnode和unlink操作边界保持不变。
def _pattern_write_denies(patterns: tuple[str, ...], *, directories: bool = False, unlink_only: bool = False) -> list[str]:
    filters=[f'(regex {_seatbelt_string_literal(chunk)})' for pattern in dict.fromkeys(patterns)
             for chunk in _seatbelt_regex_chunks(pattern)]
    if directories:
        filters=[f'(require-all (vnode-type DIRECTORY) {value})' for value in filters]
    operation='file-write-unlink' if unlink_only else 'file-write*'
    return [f'(deny {operation} {value})' for value in filters]


# LLM: 只拆括号/字符类之外且未转义的|，保留各完整分支的锚点；组内表达式不能安全拆时由字面量出口失败关闭。
# 函数用途: 将等价顶层正则分支按最终SBPL字节装箱，不截断路径或误拆字符类。
def _seatbelt_regex_chunks(pattern: str) -> tuple[str, ...]:
    if len(json.dumps(pattern, ensure_ascii=False).encode("utf-8")) < _SEATBELT_LITERAL_MAX_BYTES:
        return (pattern,)
    chunks, chunk = [], ""
    for branch in _regex_top_level_branches(pattern):
        _seatbelt_string_literal(branch)
        candidate = f"{chunk}|{branch}" if chunk else branch
        if chunk and len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) >= _SEATBELT_LITERAL_MAX_BYTES:
            chunks.append(chunk)
            chunk = branch
        else:
            chunk = candidate
    return (*chunks, chunk)


# LLM: POSIX ERE的字符类可含首位]与[:class:]/[.collation.]/[=equivalence=]，类内|永远不是分支。
# 函数用途: 跳过一个完整字符类，返回其后的索引，不把内嵌类的]错当外层结束。
def _regex_class_end(pattern: str, start: int) -> int:
    index = start + 1
    if pattern[index:index + 1] == "^":
        index += 1
    if pattern[index:index + 1] == "]":
        index += 1
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if pattern[index:index + 2] in {"[:", "[.", "[="}:
            end = pattern.find(pattern[index + 1] + "]", index + 2)
            index = len(pattern) if end < 0 else end + 2
            continue
        if char == "]":
            return index + 1
        index += 1
    return index


# LLM: 仅返回顶层|的原始切片，保留转义、组和POSIX字符类；语法错误仍交原生编译拒绝，不猜等价改写。
# 函数用途: 找到可以独立装箱的正则分支，不修改分支正文。
def _regex_top_level_branches(pattern: str) -> list[str]:
    branches, start, depth, index = [], 0, 0, 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            index = _regex_class_end(pattern, index)
            continue
        if char in "()":
            depth += 1 if char == "(" else -1
        if char == "|" and depth == 0:
            branches.append(pattern[start:index])
            start = index + 1
        index += 1
    return [*branches, pattern[start:]]


# LLM: 仅从本次打开FD读取普通Git指针；非阻塞open防FIFO卡死，类型/超限/空目标失败关闭，不执行git或写文件。
# 函数用途: 安全读取.git或commondir的真实目录，保留合法路径空格，不把特殊文件当文本。
def _git_pointer_path(path: Path, *, gitfile: bool = False) -> Path | None:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("invalid Git control pointer type")
            text = stream.read(65537)
    except FileNotFoundError:
        return None
    if len(text) > 65536 or (gitfile and not text.startswith("gitdir: ")):
        raise ValueError("invalid Git control pointer")
    value = (text[len("gitdir: "):] if gitfile else text).rstrip("\r\n")
    if not value or "\n" in value:
        raise ValueError("invalid Git control pointer")
    return (path.parent / value).resolve(strict=False)


# LLM: 短TTL只复用目录列名发现，不缓存Git指针内容或授权；逐个stat所有已扫描目录，变化或过期即重扫。
# 类用途: 按真实根保存有界发现快照；锁避免并发命令重复扫描，不跨不同根复用。
class _MacosGitMarkerCache:
    max_entries = 64
    entries: OrderedDict[Path, tuple] = OrderedDict()
    lock = threading.RLock()


# 函数用途: 保留目录身份与链接变化事实（命中免 resolve）；仅缺失/非目录可略过，其他IO错误仍失败关闭。
def _macos_git_directory_stamp(directory: Path) -> tuple:
    try:
        linfo = directory.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return (None, None)
    link_sig = (linfo.st_dev, linfo.st_ino, linfo.st_mtime_ns, linfo.st_mode)
    if not stat.S_ISLNK(linfo.st_mode):
        return (link_sig, None)
    actual = directory.resolve(strict=False)
    try:
        tinfo = directory.stat()
    except (FileNotFoundError, NotADirectoryError):
        return (link_sig, (actual, None))
    return (link_sig, (actual, tinfo.st_dev, tinfo.st_ino, tinfo.st_mtime_ns, tinfo.st_mode))


# LLM: 每根及全部祖先始终查.git；向下仅查3层/128目录并剪重目录，广度优先按realpath去环。
#   默认最多复用5秒且逐目录mtime核实；新仓库创建改变父目录mtime，Git指针内容仍每次现读。
# 函数用途: 有界发现已有worktree控制入口；缺失根无现成仓库，实际扫描IO错误仍失败关闭。
def _macos_git_markers(spec: AttemptSandboxSpec, *, ttl_seconds: float = 5.0) -> tuple[Path, ...]:
    roots = {Path(path).resolve(strict=False) for path in (spec.attempt_view, *spec.extra_write_roots,
             *((spec.staging_root,) if spec.implicit_attempt_write_roots else ()))}
    markers = {parent / ".git" for root in roots for parent in (root, *root.parents)
               if (parent / ".git").exists() or (parent / ".git").is_symlink()}
    discoveries: dict[Path, tuple] = {}
    for root in sorted(roots):
        markers.update(_macos_git_root_markers(root, ttl_seconds=ttl_seconds, discoveries=discoveries))
    return tuple(sorted(markers))


# 函数用途: 复用同一真实根的完整扫描签名；扫描期间变化的目录不写缓存，下一轮必须重查。
def _macos_git_root_markers(root: Path, *, ttl_seconds: float, discoveries: dict[Path, tuple]) -> tuple[Path, ...]:
    cache = _MacosGitMarkerCache
    with cache.lock:
        now = time.monotonic()
        cached = cache.entries.get(root)
        if cached is not None:
            created, signatures, markers = cached
            if now - created < ttl_seconds and all(
                _macos_git_directory_stamp(path) == stamp for path, stamp in signatures
            ):
                cache.entries.move_to_end(root)
                return markers
            del cache.entries[root]
        pending = deque([(root, root, 0)])
        traversed: set[Path] = set()
        signatures, found = [], set()
        while pending and len(traversed) < 128:
            directory, candidate_actual, depth = pending.popleft()
            stamp = _macos_git_directory_stamp(directory)
            actual = stamp[1][0] if stamp[1] is not None else candidate_actual
            if actual in traversed:
                continue
            signatures.append((directory, stamp))
            traversed.add(actual)
            # 仅同次调用的重叠根复用原枚举，跨调用快照仍严格按各自root及签名单独校验。
            discovery = discoveries.get(actual)
            if discovery is None or discovery[0] != stamp:
                marker, children = _macos_git_scan_directory(directory, descend=True)
                discoveries[actual] = (stamp, marker, children)
            else:
                _, marker, children = discovery
            if marker is not None:
                found.add(marker)
            if depth < 3:
                pending.extend((child, actual / child.name, depth + 1) for child in children)
        markers = tuple(sorted(found))
        if all(_macos_git_directory_stamp(path) == stamp for path, stamp in signatures):
            cache.entries[root] = (now, tuple(signatures), markers)
            while len(cache.entries) > cache.max_entries:
                cache.entries.popitem(last=False)
        return markers


# LLM: scandir分类错误不能像os.walk那样静默吞掉；仅缺失/非目录可略过，.git自身不跟入对象库。
# 函数用途: 列出一层近根仓库候选，剪去重目录；实际IO错误交给Git保护失败关闭链。
def _macos_git_scan_directory(directory: Path, *, descend: bool) -> tuple[Path | None, list[Path]]:
    pruned = {"node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache",
              ".pytest_cache", ".ruff_cache", "target", "build", "dist"}
    marker, children = None, []
    try:
        entries = os.scandir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return marker, children
    with entries:
        for entry in entries:
            if entry.name == ".git":
                marker = directory / ".git"
                continue
            if not descend or entry.name in pruned:
                continue
            try:
                is_directory = entry.is_dir(follow_symlinks=True)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if is_directory:
                children.append(directory / entry.name)
    return marker, sorted(children)


# LLM: 所有模式保留已有Git控制文件及真实gitdir/commondir别名拒写；不再无条件增加全局.git正则。
#   新仓库可在授权写根内初始化，下次命令重新发现；未来仓库的额外通配只由显式保护模式签发，未知指针仍失败关闭。
# 函数用途: 精确保护已发现仓库的hooks/config及祖先，不阻止空工作区合法git init或放宽普通写边界。
def _macos_git_write_denies(spec: AttemptSandboxSpec) -> list[str]:
    rules: list[str] = []
    paths: set[Path] = set()
    directories: set[Path] = set()
    try:
        for marker in _macos_git_markers(spec):
            gitdir = _git_pointer_path(marker, gitfile=True) if marker.is_file() else marker.resolve(strict=False)
            if gitdir is None:
                raise ValueError("Git control pointer disappeared")
            common = _git_pointer_path(gitdir / "commondir") or gitdir
            if marker.is_file() or marker.is_symlink():
                paths.add(marker)
            for directory in {gitdir, common}:
                directories.add(directory)
                for name in ("hooks", "config", "config.worktree", "commondir"):
                    path = directory / name
                    paths.update((path, path.resolve(strict=False)))
        directories.update(parent for path in paths for parent in path.parents)
        directories.update(parent for path in tuple(directories) for parent in path.parents)
        rules.extend(f'(deny file-write* (subpath {_seatbelt_string_literal(str(path))}))' for path in sorted(paths))
        rules.extend(f'(deny file-write-unlink (literal {_seatbelt_string_literal(str(path))}))' for path in sorted(directories))
    except (OSError, RuntimeError, ValueError) as error:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: GIT_CONTROL_PROTECTION_INVALID") from error
    return rules


# LLM: 沙箱通用规则含任意来源的所有祖先；Seatbelt 的 subpath/literal 拒绝只认当前路径，命令先把上级目录改名
#   （mv ~/.my-agent ~/.my-agent2）、写完再改回，只读覆盖、人格文件、隐藏路径就全部落空。所以给每个受保护路径的全部上级目录
#   （直到/）各加Unicode原名literal拒绝：只拦改名/删除/chmod/touch祖先节点，普通子路径写仍沿原授权（本机实测
#   mkdir -p、git、cp、tar 均正常）。只拒写，所以排在私有读规则之后、隐藏路径之前都不改变读裁决。Linux 只读挂载跟着
#   目录项走，不需要这条。改动须同步 test_host_files_access.py 的真实 sandbox-exec 用例。
# 函数用途: 复用本次来源与别名投影保护所有祖先和目录节点，不把业务目录整树只读或再次枚举owner。
def _ancestor_write_denies(spec: AttemptSandboxSpec, *, persona_paths: tuple[Path, ...] | None = None) -> list[str]:
    protected = [*spec.protected_write_paths, *spec.hidden_paths]
    root = persona_sandbox_root(spec.owner_home, spec.protected_persona_root)
    persona = [root] if root is not None else []
    if root is not None:
        if persona_paths is None:
            _, items = _sandbox_persona_projection(root, all_owners=spec.full_access)
            persona_paths = tuple(item.path for item in items)
        protected.extend(persona_paths)
    resolved = resolve_protection_paths(tuple(Path(path) for path in (*protected, *persona)))
    ancestors = {parent for path in resolved for parent in path.parents}
    ancestors.update(Path(path).resolve(strict=False) for path in persona)
    ancestors.update(resolve_protection_paths(tuple(Path(path) for path in protected if Path(path).is_dir())))
    if not ancestors:
        return []
    literals = sorted(_seatbelt_string_literal(str(path)) for path in ancestors)
    return ["(deny file-write* " + " ".join(f"(literal {path})" for path in literals) + ")"]


# LLM: 断网只看结构化 network_access；规则放在整份配置最后（Seatbelt 后写覆盖先写），full_access 也同样生效。
#   默认 True 时不加任何规则，现有调用方的配置逐字节不变。改动同步 test_attempt_sandbox.py。
# 函数用途: 按网络开关生成 macOS 的断网规则。
def _network_rules(network_access: bool) -> list[str]:
    return [] if network_access else ["(deny network*)"]


# LLM: G4（Gateway 本机信任第 (1) 层）：按端口拒绝连本机 Gateway。必须用 `*:<port>` 而不是 `localhost:<port>`——
#   后者挡不住沙箱里用 IPv6 连 `::ffff:127.0.0.1`（IPv4 映射地址），而 Gateway 只绑 IPv4、会把它认成 127.0.0.1 即本机管理员
#   （ae 实测、be 复核，证据 gateway-local-trust-20261003/mapped_v4_verify.py）。两条 deny 的先后不影响结果（都拒）；
#   端口为空（本进程没有运行中的 Gateway）时返回空列表，配置逐字节不变。改动同步 test_attempt_sandbox.py。
# 函数用途: 为每个 Gateway 绑定端口生成 macOS 的出站拒绝规则。
def _gateway_port_denies(ports: tuple[int, ...]) -> list[str]:
    return [f'(deny network-outbound (remote tcp "*:{port}"))' for port in dict.fromkeys(ports)]


# LLM: Layer 3 macOS 强制路由：先拒绝全部 IP 出站，再只放行本路由代理端口（localhost 只匹配 127.0.0.1/::1，
#   ::ffff:127.0.0.1 也被拒）；Unix socket 只放行本次写根内（命令自己的 socket），宿主数据库/守护进程 socket 与本机 DNS
#   都不可达。规则排在最后（Seatbelt 后写覆盖先写）；无路由或已断网时返回空列表，配置逐字节不变。
#   代理端口放行必须是最后一条网络规则：实测 `(deny network-outbound (remote unix-socket))` 对约 1/6 的端口值也命中 TCP connect
#   （按端口值确定、可复现，如 49990/64919），排在其后会把代理端口盖成 EPERM；放最后后全 65535 端口扫描只放行代理端口。
# 函数用途: 生成 macOS 出站路由的 Seatbelt 规则。
def _macos_egress_rules(spec: AttemptSandboxSpec) -> list[str]:
    route = spec.egress_route
    if route is None or not spec.network_access:
        return []
    port = int(route.port)
    if not 0 < port < 65536:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: EGRESS_ROUTE_INVALID")
    roots = (*spec.extra_write_roots, *((spec.attempt_view, spec.staging_root) if spec.implicit_attempt_write_roots else ()))
    literals = dict.fromkeys(_seatbelt_string_literal(str(Path(root).resolve(strict=False))) for root in roots)
    return ['(deny network-outbound (remote ip "*:*"))',
            "(deny network-outbound (remote unix-socket))",
            *(f"(allow network-outbound (remote unix-socket (subpath {literal})))" for literal in literals),
            f'(allow network-outbound (remote tcp "localhost:{port}"))']


# LLM: 代理环境经 /usr/bin/env 注入（与所有启动路径共用 argv，不依赖各处 env 构造）：覆盖继承的 HTTP(S)_PROXY、清掉
#   ALL_PROXY、NO_PROXY 置空让回环目标也经代理得到明确 403。命令首参含“=”会被 env 当成赋值，失败关闭。
# 函数用途: 生成 macOS 出站路由的命令前缀。
def _macos_egress_env_prefix(route: EgressRoute, command_argv: list[str]) -> list[str]:
    if not command_argv or "=" in str(command_argv[0]):
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: EGRESS_COMMAND_ARGV_UNSUPPORTED")
    proxy = route.proxy_url()
    if "socks5" in getattr(route, "protocols", ("http",)):
        socks_proxy = route.socks5_proxy_url()
        return ["/usr/bin/env",
                *(f"{name}={proxy}" for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")),
                *(f"{name}={socks_proxy}" for name in ("ALL_PROXY", "all_proxy")),
                "NODE_USE_ENV_PROXY=1", "NO_PROXY=", "no_proxy="]
    return ["/usr/bin/env", "-u", "ALL_PROXY", "-u", "all_proxy",
            *(f"{name}={proxy}" for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")),
            "NODE_USE_ENV_PROXY=1", "NO_PROXY=", "no_proxy="]


# LLM: Layer 3 Linux 强制路由：改 --unshare-net（复用 L1 已验证的命名空间），只读挂入解释器基础前缀与转发器脚本，
#   并把代理 socket 目录按原路径挂入；命令前面加转发器，由它在命名空间回环上起代理端口、注入代理环境后 exec 原命令。
#   转发器前提缺失时以 SANDBOX_UNAVAILABLE 失败关闭（规划阶段已先行检查，正常不会走到）。
# 函数用途: 把 bwrap 规格与命令改写为经出站代理的形态。
def _linux_egress_spec(spec: SandboxSpec, route: EgressRoute, command_argv: list[str]) -> tuple[SandboxSpec, list[str]]:
    from .egress_broker import (
        _EGRESS_ROUTE_MAX_TUNNELS_COUNT,
        EgressUnavailable,
        egress_forwarder_runtime,
    )

    if route.kind != "uds" or not route.socket_path:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: EGRESS_ROUTE_INVALID")
    try:
        python, script, roots = egress_forwarder_runtime()
    except EgressUnavailable as exc:
        raise SandboxUnavailableError(f"SANDBOX_UNAVAILABLE: {exc.reason}") from exc
    socket_dir = Path(route.socket_path).parent
    updated = replace(spec, network_access=False, public_ro_roots=tuple(dict.fromkeys((*spec.public_ro_roots, *roots))),
                      egress_socket_dir=socket_dir)
    max_tunnels = route.max_tunnels or _EGRESS_ROUTE_MAX_TUNNELS_COUNT
    extra = ["--socks5"] if "socks5" in getattr(route, "protocols", ("http",)) else []
    return updated, [python, "-I", "-S", "-B", script, "--uds", route.socket_path,
                     "--max-tunnels", str(max_tunnels), *extra, "--", *command_argv]


# LLM: G4：进程内登记运行中 Gateway 的实际绑定端口（server_address 的端口），供模型命令沙箱按端口拒绝。
#   由 Gateway 启动时登记、停机时注销（gateway_parts.http_service）；模型命令在 Gateway 进程内执行，所以读得到。
#   不是运行 Gateway 的进程（CLI run、测试）注册表为空，不加端口规则——“同机其它 Gateway”不在第 (1) 层范围，靠第 (2) 层。
_LOCAL_GATEWAY_PORTS: set[int] = set()
_LOCAL_GATEWAY_PORTS_LOCK = threading.Lock()


# LLM: 端口必须是真正的 int（来自 server_address[1]）且为正；float/str/None/bool 一律不收——不做 int() 强转，
#   否则 1.5 会被当成 1。取不到合法端口时不登记（不等于要拒所有端口）。
# 函数用途: 把一个对象规整成合法端口号，非法返回 None。
def _coerce_port(port: object) -> int | None:
    if not isinstance(port, int) or isinstance(port, bool) or port <= 0:
        return None
    return port


# LLM: 幂等登记一个 Gateway 绑定端口。有副作用：改进程级注册表。
# 函数用途: Gateway 绑定成功后登记它的实际端口，供模型命令沙箱拒绝。
def register_gateway_bound_port(port: object) -> None:
    value = _coerce_port(port)
    if value is None:
        return
    with _LOCAL_GATEWAY_PORTS_LOCK:
        _LOCAL_GATEWAY_PORTS.add(value)


# LLM: 幂等注销；端口不在表里或非法时静默返回。有副作用：改进程级注册表。
# 函数用途: Gateway 停机时注销它的端口。
def unregister_gateway_bound_port(port: object) -> None:
    value = _coerce_port(port)
    if value is None:
        return
    with _LOCAL_GATEWAY_PORTS_LOCK:
        _LOCAL_GATEWAY_PORTS.discard(value)


# LLM: 读当前进程内已登记的 Gateway 端口快照（排序，稳定）；模型命令沙箱构造时调用。
# 函数用途: 返回本进程运行中 Gateway 的全部绑定端口。
def gateway_bound_ports() -> tuple[int, ...]:
    with _LOCAL_GATEWAY_PORTS_LOCK:
        return tuple(sorted(_LOCAL_GATEWAY_PORTS))


# G5：使用真实模块路径；无源码发行包的独立启动器是可被 CPython 执行的 .pyc。
_LANDLOCK_LAUNCHER = Path(
    importlib.util.find_spec("agent_py_agent.agent.attempt.landlock_launcher").origin
)


# LLM: G5：判断本机 Linux 环境能不能用 Landlock 按端口拒绝（不施加、不限制本进程，只查询——在 Gateway 进程里调是安全的）。
#   逐项探 ae 列的前提：架构认识、内核 ABI≥4（网络规则需要 v4）、bwrap 不是 setuid（no_new_privs 下 setuid 位失效、bwrap 起不来）。
#   非 Linux 返回 NOT_LINUX。返回 (是否就绪, 原因码)：不就绪时原因码进 gateway_isolation 的 unavailable:<原因>，命令照跑、靠第 (2) 层兜底。
#   userns 等 bwrap 自身前提由既有 bwrap 就绪探测覆盖，这里不重复。
# 函数用途: 探测 Linux Landlock 网络端口拒绝是否可用，返回 (ready, reason_code)。
def landlock_net_readiness(bwrap_path: str | None = None) -> tuple[bool, str]:
    if platform.system() != "Linux":
        return False, "NOT_LINUX"
    nums = landlock_launcher.syscall_numbers()
    if nums is None:
        return False, "LANDLOCK_UNKNOWN_ARCH"
    import ctypes

    if landlock_launcher.landlock_abi(ctypes.CDLL(None, use_errno=True), nums) < 4:
        return False, "LANDLOCK_NET_UNSUPPORTED"
    if _bwrap_is_setuid(bwrap_path):
        return False, "BWRAP_SETUID"
    return True, "LANDLOCK_READY"


# LLM: bwrap 带 setuid 位时，no_new_privs（启动器施加 Landlock 必设）会让 setuid 失效，无非特权 userns 的机器上 bwrap 起不来。
#   路径取不到（缺 bwrap）时返回 False——缺 bwrap 由既有沙箱就绪探测拦，不在本判定里重复报。只读文件元数据。
# 函数用途: 判断 bwrap 可执行文件是否带 setuid 位。
def _bwrap_is_setuid(bwrap_path: str | None) -> bool:
    path = bwrap_path or find_bwrap()
    if not path:
        return False
    try:
        return bool(os.stat(path).st_mode & stat.S_ISUID)
    except OSError:
        return False


# LLM: G4/G5：Gateway 端口隔离的唯一事实来源，供沙箱对象（按本 spec 端口）和 /status（按进程登记端口）同口径调用——
#   一个事实只有一处定义。no_ports→not_applicable（没登记端口、无从隔离）；macOS→applied（Seatbelt 恒可表达）；
#   Linux→按 landlock_net_readiness 真实探测：就绪 applied，否则 unavailable:<原因码>；其它平台→unavailable:unsupported_platform。
#   bwrap_path 透传给 Linux 的 setuid 探测（/status 不传，内部用 find_bwrap）。只读结构化入参与系统探测，不施加任何隔离。
# 函数用途: 按平台与登记端口给出 Gateway 端口隔离的结构化事实。
def gateway_isolation_status(ports: tuple[int, ...], *, system: str | None = None,
                            bwrap_path: str | None = None) -> str:
    if not ports:
        return "not_applicable"
    resolved = system or platform.system()
    if resolved == "Darwin":
        return "applied"
    if resolved == "Linux":
        ready, reason = landlock_net_readiness(bwrap_path)
        return "applied" if ready else f"unavailable:{reason}"
    return "unavailable:unsupported_platform"


# LLM: 同一批deny之间没有allow，父前缀可覆盖子项；目录及缺失路径保留literal+subpath合同，文件仍literal。
#   不改变拒写范围、Linux挂载或父前缀去重，不把/A误当/AB的父目录，不缓存文件类型或链接观察。
# 函数用途: 合并重复的只读前缀，生成宽授权之后生效的最小Seatbelt拒写集合。
def _readonly_path_denies(paths: tuple[Path, ...]) -> list[str]:
    denies: list[str] = []
    resolved: set[Path] = set()
    for raw in paths:
        try:
            path = Path(raw).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        resolved.add(path)
    parents: set[Path] = set()
    for path in sorted(resolved, key=lambda item: (len(item.parts), str(item))):
        if any(parent in parents for parent in path.parents):
            continue
        encoded = _seatbelt_string_literal(str(path))
        if path.is_file():
            denies.append(f"(deny file-write* (literal {encoded}))")
        else:
            parents.add(path)
            denies.append(f"(deny file-write* (literal {encoded}) (subpath {encoded}))")
    return denies


__all__ = [
    "AttemptSandboxSpec",
    "AttemptExecutionSandbox",
    "SandboxReadMode",
    "SandboxUnavailableError",
    "system_read_roots_for_platform",
    "sandbox_hides_host_paths",
    "register_gateway_bound_port",
    "unregister_gateway_bound_port",
    "gateway_bound_ports",
    "gateway_isolation_status",
    "landlock_net_readiness",
]


# LLM: sandbox异常沿既有SANDBOX_UNAVAILABLE链返回；不得捕获投影失败后改用空列表或宿主执行。
# 函数用途: 安全读取人格保护路径并拒绝无法按路径约束的文件别名。
def _sandbox_persona_projection(root: Path | None, *, all_owners: bool, declared_homes: tuple[Path, ...] = (),
                                expected_layout=None):
    if root is None:
        return None, ()
    try:
        memo, items = persona_process_projection(root, all_owners=all_owners, declared_homes=declared_homes,
                                                expected_layout=expected_layout)
        if any(item.path.is_file() and item.path.stat().st_nlink != 1 for item in items):
            raise AgentsSourceProtectionError("persona hardlink")
        return memo, items
    except (AgentsSourceProtectionError, OSError, RuntimeError) as error:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: PATH_AGENTS_SOURCE_PROTECTION_INVALID") from error



# LLM: SBPL只复用JSON的引号/反斜杠转义并保留Unicode；所有路径/regex共用768B严格出口，超限抛结构化不可用而不截路径。
# 函数用途: 编码真实Unicode路径/regex并执行严格768B出口硬门，超长不可拆字面量在启动前失败关闭。
def _seatbelt_string_literal(value: str) -> str:
    encoded = json.dumps(value, ensure_ascii=False)
    if len(encoded.encode("utf-8")) >= _SEATBELT_LITERAL_MAX_BYTES:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: SBPL_LITERAL_TOO_LONG")
    return encoded
