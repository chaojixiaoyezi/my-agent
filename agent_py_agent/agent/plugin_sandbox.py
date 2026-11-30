# LLM: 旧版插件进程沙箱受 plugin_process_sandbox 控制，复用 AttemptExecutionSandbox；启用沙箱时保留 G1 凭据路径的 H2 隐藏。
#   v8 事件插件无条件强制沙箱，默认 hide_home：隐藏 Gateway 用户家目录，仅放行插件环境、插件数据和核验过的解释器前缀。
#   旧格式受限策略可显式选择 allowlist；系统必要读根按平台窄列，不能借 /、/Users、/home 或 /private 扩大底图。
#   v8 与旧插件受限策略共用同一 AttemptSandboxSpec 工厂；network:false 全断网，network:true 仍受 G4/G5 端口边界约束：
#   macOS 由 Seatbelt 端口拒绝，Linux 只在 Landlock 端口拒绝就绪（landlock_net_readiness）时放行，启动时再按
#   gateway_isolation_fact 复核、未 applied 失败关闭（Phase A1）。owner 出站策略收窄时插件网络经宿主出站代理（Layer 3）。
#   沙箱不可用时调用方须在启动前结构化拒绝，不能退回无沙箱启动。
#   allowlist cwd 覆盖判定与同步 Attempt.run 共用 tooling/sandbox，不在两条入口各写一套。
#   改动须同步 plugin_runtime、plugin_enable_tool、plugin_management、tooling/sandbox 与测试。
# 模块用途: 为插件候选、业务与面板共用平台沙箱规格，并提供启动前能力检查。

from __future__ import annotations

import platform
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from .attempt.sandbox import (
    AttemptExecutionSandbox,
    AttemptSandboxSpec,
    SandboxFactory,
    SandboxReadMode,
    SandboxUnavailableError,
    _seatbelt_string_literal,
    gateway_bound_ports,
    landlock_net_readiness,
    system_read_roots_for_platform,
)
from .gateway_parts.local_client_token import local_client_credential_path
from .path_access_policy import agent_home_root_for_owner
from .plugin_permissions.paths import host_exclusive_paths
from .tooling.sandbox import allowlisted_directory

# 插件数据目录下给沙箱内进程用的临时目录名；TMPDIR 指向它，保证临时文件也落在唯一可写处
SANDBOX_TMP_DIRECTORY = ".tmp"
PLUGIN_GATEWAY_PORT_ISOLATION_ERROR_CODE = "PLUGIN_GATEWAY_PORT_ISOLATION_UNAVAILABLE"


# LLM: v8 事件插件的安全底座选项（B7）：隐藏根是 Gateway 用户家目录；公开只读根只来自解释器前缀，端口只来自 G4 登记表。
#   只由宿主事实构造，不接受包声明路径；None 根对 v8 是不可用，不能解释为放行。
# 类用途: 把 v8 的断网与收窄读两项打包，避免 spec 构造参数过多。
@dataclass(frozen=True)
class PluginV8Sandbox:
    network: bool
    hidden_read_root: Path | None
    public_read_roots: tuple[Path, ...] = ()
    host_exclusive_roots: tuple[Path, ...] = field(default=(), kw_only=True, repr=False)


# LLM: 仅承载宿主核验后的有限读、写、程序根、网络和读模式事实；hide_home 保持 B7 原行为，allowlist 不隐式公开 cwd。
#   程序根可为单文件，构造规格时不扩大到其父目录；平台系统根由沙箱底座按结构化清单另行加入。
# 类用途: 为 v8 与旧格式策略共用的沙箱工厂提供受限权限输入。
@dataclass(frozen=True)
class PluginRestrictedSandbox:
    read_roots: tuple[Path, ...]
    write_roots: tuple[Path, ...]
    execute_roots: tuple[Path, ...]
    network: bool
    hidden_read_root: Path | None
    read_mode: SandboxReadMode = "hide_home"
    host_exclusive_roots: tuple[Path, ...] = field(default=(), kw_only=True, repr=False)


PluginSandboxPolicy = PluginV8Sandbox | PluginRestrictedSandbox


# LLM: 启用时的结构化运行时事实；path 保留 PATH 命中的别名，realpath 是实际固定启动文件，两者都要避开 my-agent 数据根。
# 类用途: 暂存一个插件解释器的候选路径和已解析路径，供 v8 权限裁决使用。
@dataclass(frozen=True)
class PluginInterpreterPaths:
    name: str
    path: Path | None = None
    realpath: Path | None = None


# LLM: None 仅表示旧版宽读；所有模式都从可信 owner 布局屏蔽宿主配置，不能因广范围工作视图公开来源。
#   host_exclusive_roots 是宿主冻结的配置来源（含 HOME/数据根之外的 file: 凭据），各分支都与布局、策略来源合并隐藏。
# 函数用途: 为插件进程生成统一 AttemptSandboxSpec，保留旧版宽读兼容分支。
def plugin_sandbox_spec(*, cwd: Path, data_dir: Path, owner_home: Path,
                        sandbox_policy: PluginSandboxPolicy | None = None,
                        host_exclusive_roots: tuple[Path, ...] = ()) -> AttemptSandboxSpec:
    hidden = tuple(dict.fromkeys((*_plugin_host_hidden_paths(owner_home), *host_exclusive_roots)))
    if sandbox_policy is None:
        return AttemptSandboxSpec(
            attempt_view=cwd, staging_root=data_dir, shared_workspace=owner_home, owner_home=owner_home,
            extra_write_roots=(data_dir,), implicit_attempt_write_roots=False, read_only_root=True,
            hidden_paths=hidden,
        )
    if isinstance(sandbox_policy, PluginV8Sandbox):
        sandbox_policy = PluginRestrictedSandbox(
            read_roots=sandbox_policy.public_read_roots,
            write_roots=(),
            execute_roots=(),
            network=sandbox_policy.network,
            hidden_read_root=sandbox_policy.hidden_read_root,
            read_mode="hide_home",
            host_exclusive_roots=sandbox_policy.host_exclusive_roots,
        )
    return plugin_restricted_sandbox_spec(
        cwd=cwd, data_dir=data_dir, owner_home=owner_home, policy=sandbox_policy,
        host_exclusive_roots=host_exclusive_roots,
    )


# LLM: 候选/业务/面板共用可信规范根；HOME 与数据根分离时两处均隐藏，宿主独占来源不能被业务放行覆盖。
#   目录根只开放该目录；文件型 execute_root 不带父目录；cwd 根覆盖判定与 Attempt.run 共用同一函数。
# 函数用途: 将有限 R/W/E 根、网络开关和隐藏根投影为跨平台 AttemptSandboxSpec。
def plugin_restricted_sandbox_spec(
    *, cwd: Path, data_dir: Path, owner_home: Path, policy: PluginRestrictedSandbox,
    host_exclusive_roots: tuple[Path, ...] = (),
) -> AttemptSandboxSpec:
    if type(policy.network) is not bool:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_NETWORK_INVALID")
    if policy.read_mode not in ("hide_home", "allowlist"):
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_READ_MODE_INVALID")
    hidden_root = (
        _required_directory(policy.hidden_read_root)
        if policy.read_mode == "hide_home" or policy.hidden_read_root is not None
        else None
    )
    data_root = _required_directory(data_dir)
    public_roots = _verified_access_roots((*policy.read_roots, *policy.execute_roots))
    write_roots = _verified_access_roots((*policy.write_roots, data_root))
    system_roots = (
        system_read_roots_for_platform()
        if policy.read_mode == "allowlist"
        else ()
    )
    private_roots = _plugin_private_roots(owner_home, hidden_root) if policy.read_mode == "hide_home" else ()
    if any(
        hidden.is_relative_to(Path(root).resolve(strict=True))
        for hidden in private_roots for root in (*system_roots, *public_roots, *write_roots)
    ):
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_ROOT_COVERS_HIDDEN_ROOT")
    if policy.read_mode == "allowlist" and not allowlisted_directory(
        cwd, (*system_roots, *public_roots, *write_roots)
    ):
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_CWD_NOT_ALLOWLISTED")
    hidden_paths = tuple(dict.fromkeys((*_plugin_host_hidden_paths(owner_home), *policy.host_exclusive_roots,
                                        *host_exclusive_roots)))
    return AttemptSandboxSpec(
        attempt_view=cwd, staging_root=data_dir, shared_workspace=cwd, owner_home=cwd,
        extra_write_roots=write_roots, implicit_attempt_write_roots=False, read_only_root=True,
        hidden_paths=hidden_paths, network_access=policy.network,
        private_read_roots=private_roots,
        public_read_roots=public_roots, read_mode=policy.read_mode, system_read_roots=system_roots,
        deny_gateway_ports=gateway_bound_ports(),
    )


# LLM: 只投影可信 owner 布局，不从 HOME 或包声明猜数据根，也不创建目录或读取凭据。
# 函数用途: 给所有插件模式返回统一的宿主独占隐藏路径。
def _plugin_host_hidden_paths(owner_home: Path) -> tuple[Path, ...]:
    from .user_space.home_layout import home_paths

    root = agent_home_root_for_owner(owner_home)
    credential = local_client_credential_path(root or owner_home)
    sources = host_exclusive_paths(home_paths(root)) if root is not None else ()
    return tuple(dict.fromkeys((*sources, Path(owner_home) / "config", credential, credential.parent)))


# LLM: 可重新放行的隐私底图与最后绝对隐藏的来源分开；已有祖先覆盖时不重复挂载后代。
# 函数用途: 合并系统 HOME 与可信数据根，避免 HOME/MY_AGENT_HOME 分离漏保护。
def _plugin_private_roots(owner_home: Path, hidden_home: Path | None) -> tuple[Path, ...]:
    root = agent_home_root_for_owner(owner_home)
    candidates = tuple(dict.fromkeys(path for path in (hidden_home, root) if path is not None))
    return tuple(path for path in candidates if not any(other != path and path.is_relative_to(other) for other in candidates))


# LLM: 从 owner 布局、Gateway 进程和固定解释器事实推出唯一 v8 沙箱白名单；任何根或前缀不完整都返回 sandbox_unavailable。
#   解释器候选路径及 realpath 若落在 my-agent 数据根内，先于运行时前缀探测以 interpreter_inside_hidden_root 拒绝，不能被探测故障掩盖。
# 函数用途: 为插件构造隐藏 Gateway 家目录、已存在的安装前缀及 G4 Gateway 端口规则。
def plugin_v8_sandbox_options(
    owner_home: Path,
    network: bool,
    interpreter: PluginInterpreterPaths | None = None,
) -> tuple[PluginV8Sandbox | None, str]:
    data_root = agent_home_root_for_owner(owner_home)
    try:
        data_root = _required_directory(data_root)
        hidden_root = _required_directory(Path.home())
    except (OSError, RuntimeError, TypeError, ValueError):
        return None, "sandbox_unavailable"
    try:
        if interpreter is not None and _interpreter_path_in_root(interpreter, data_root):
            return None, "interpreter_inside_hidden_root"
        prefixes = _interpreter_prefixes(interpreter)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None, "sandbox_unavailable"
    if any(_is_relative_to(prefix, data_root) for prefix in prefixes):
        return None, "interpreter_inside_hidden_root"
    return PluginV8Sandbox(
        network=network,
        hidden_read_root=hidden_root,
        public_read_roots=prefixes,
    ), ""


# LLM: 拒绝缺失、悬空或非目录路径；沙箱白名单不能把不存在的根当成“无需挂载”。
# 函数用途: 将一个宿主路径核成已存在目录，否则以沙箱不可用失败关闭。
def _required_directory(path: object) -> Path:
    if path is None:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: V8_READ_ROOT_UNAVAILABLE")
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: V8_READ_ROOT_UNAVAILABLE") from exc
    if not resolved.is_dir():
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: V8_READ_ROOT_UNAVAILABLE")
    return resolved


# LLM: 显式解释器目录需同时公开原路径与严格 realpath；symlink 别名在隐藏家目录下仍需要自身读授权。
# 函数用途: 校验解释器相关路径为已存在目录，并返回原路径与真实目录。
def _read_directory_paths(path: object) -> tuple[Path, ...]:
    original = Path(path).expanduser().absolute()
    resolved = _required_directory(original)
    return tuple(dict.fromkeys((original, resolved)))


# LLM: R/W/E 根必须仍指向普通文件或目录；保留输入别名和 strict realpath，文件根只授权文件本身。
# 函数用途: 校验受限策略路径并返回原路径/真实路径配对。
def _verified_access_roots(raw_roots: tuple[Path, ...]) -> tuple[Path, ...]:
    roots: list[Path] = []
    for raw in raw_roots:
        try:
            original = Path(raw).expanduser().absolute()
            resolved = original.resolve(strict=True)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_ROOT_UNAVAILABLE") from exc
        if not (resolved.is_dir() or resolved.is_file()):
            raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: RESTRICTED_ROOT_UNAVAILABLE")
        roots = list(dict.fromkeys((*roots, original, resolved)))
    return tuple(roots)


# LLM: Python 使用 Gateway 的 sys.prefix/base_prefix；Node 使用真实可执行文件的两级上级；未知运行时不能扩大读范围。
# 函数用途: 返回当前插件解释器实际需要读取的安装目录，任何目录缺失都视为沙箱不可用。
def _interpreter_prefixes(interpreter: PluginInterpreterPaths | None) -> tuple[Path, ...]:
    if interpreter is None:
        return _python_runtime_prefixes()
    name = interpreter.name.casefold()
    if "python" in name:
        return _python_runtime_prefixes()
    if name not in {"node", "nodejs"} or interpreter.realpath is None:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: INTERPRETER_PREFIX_UNAVAILABLE")
    executable = Path(interpreter.realpath).expanduser().resolve(strict=True)
    if len(executable.parents) < 2:
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: INTERPRETER_PREFIX_UNAVAILABLE")
    return (_required_directory(executable.parents[1]),)


# LLM: 默认严格保留插件prefix/base_prefix策略与别名，仅显式executable才补真实安装根。
# 函数用途: 共用Python根解析，允许runner保留跳过缺失目录的既有策略。
def resolve_python_runtime_prefixes(*, executable: str | Path | None = None, strict: bool = True) -> tuple[Path, ...]:
    values: list[str | Path] = [sys.prefix, sys.base_prefix]
    if executable is not None:
        values.append(Path(executable).expanduser().resolve(strict=strict).parent.parent)
    prefixes: list[Path] = []
    for value in values:
        if strict:
            prefixes.extend(_read_directory_paths(value))
        else:
            original = Path(value).expanduser().absolute()
            resolved = original.resolve(strict=False)
            if resolved.is_dir():
                prefixes.extend((original, resolved))
    return tuple(dict.fromkeys(prefixes))


# LLM: 复用脚本runner的解释器安装根解析，额外严格核验prefix/base_prefix并保留别名；缺失根仍失败关闭，不接受模型路径。
# 函数用途: 让插件与脚本挂载同一Python运行时，兼容便携发行版和符号链接。
def _python_runtime_prefixes() -> tuple[Path, ...]:
    from .workflows.script_runner import _interpreter_runtime

    _executable, runtime_roots = _interpreter_runtime("python3")
    prefixes = []
    for value in (sys.prefix, sys.base_prefix, *runtime_roots):
        prefixes.extend(_read_directory_paths(value))
    return tuple(dict.fromkeys(prefixes))


# LLM: 同时检查 PATH 命中别名和启动时固定的真实路径；符号链接别名落在数据根内也不能经 realpath 绕开拒绝。
# 函数用途: 判断候选解释器或其真实目标是否位于 my-agent 数据根。
def _interpreter_path_in_root(interpreter: PluginInterpreterPaths, root: Path) -> bool:
    candidates = (interpreter.path, interpreter.realpath)
    for candidate in candidates:
        if candidate is None:
            continue
        path = Path(candidate).expanduser().absolute()
        if _is_relative_to(path, root) or _is_relative_to(path.resolve(strict=True), root):
            return True
    return False


# LLM: 路径比较只在真实路径上做祖先关系，不用字符串前缀，避免 sibling 名称相似造成错判。
# 函数用途: 判断路径是否位于指定目录内。
def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


# LLM: 规格仍只由统一工厂构造；宿主来源最后覆盖业务放行。Linux 单文件来源由编译器在 --chdir 前精确遮罩，不扩大到父目录。
# 函数用途: 把插件启动命令按给定沙箱规格包进平台沙箱，返回新的完整 argv。
def sandboxed_plugin_argv(argv: list[str], spec: AttemptSandboxSpec, *,
                          sandbox_factory: SandboxFactory | None = None) -> list[str]:
    system = platform.system()
    directories = tuple(Path(path).resolve() for path in spec.hidden_paths if Path(path).is_dir())
    sandbox = (AttemptExecutionSandbox if sandbox_factory is None else sandbox_factory)(spec)
    if sandbox_factory is not None:
        sandbox.require_ready()
    if system == "Linux" and spec.network_access and spec.deny_gateway_ports:
        # Phase A1：联网插件在 Linux 必须真的拿到 Gateway 端口隔离（Landlock 或出站代理的独立网络命名空间）。
        fact_of = getattr(sandbox, "gateway_isolation_fact", None)
        fact = fact_of() if callable(fact_of) else "unavailable:backend_unproven"
        if fact != "applied":
            raise SandboxUnavailableError(f"SANDBOX_UNAVAILABLE: {PLUGIN_GATEWAY_PORT_ISOLATION_ERROR_CODE}: {fact}")
    command = sandbox.build_argv(argv)
    # 自定义后端也必须支持原平台 overlay 语法，不能省略宿主隐藏规则来兼容。
    if sandbox_factory is not None and (
        (system == "Linux" and "--chdir" not in command)
        or (system == "Darwin" and ("-p" not in command or command.index("-p") + 1 >= len(command)))
    ):
        raise SandboxUnavailableError("SANDBOX_UNAVAILABLE: BACKEND_ARGV_FORMAT_UNSUPPORTED")
    if system == "Linux":
        # 公共 hide_home 编译器会重新挂回业务根；宿主独占目录必须在这些挂载之后再次覆盖。
        overlays = [value for root in dict.fromkeys(directories)
                    for value in ("--tmpfs", str(root), "--remount-ro", str(root))]
        position = command.index("--chdir")
        command[position:position] = overlays
    elif system == "Darwin":
        index = command.index("-p") + 1
        command[index] += "".join(
            f"\n(deny process-exec (subpath {_seatbelt_string_literal(str(Path(path).resolve()))}))"
            for path in dict.fromkeys(spec.hidden_paths)
        )
    return command


# LLM: 只读平台自检结论，不启动插件；开关关闭时恒为空串。供启用与显式调用在建运行/起进程之前结构化拒绝。
# 函数用途: 沙箱开关打开时检查本机沙箱是否可用，不可用返回原因码 sandbox_unavailable。
# LLM: 启用策略按类型结构化传入，网络与受限根检查不读取展示文本；候选、业务和面板最终使用同一规格工厂。
#   宿主来源与实际启动同集合进入预检规格；Linux 单文件来源由启动编译器精确遮罩，并由启动校验失败关闭，预检不因其拒绝。
# 函数用途: 沙箱启用时检查平台能力；网络端口隔离不可用或规格缺失时返回结构化原因。
def plugin_sandbox_problem(
    enabled: bool, owner_home: Path, *, sandbox_policy: PluginSandboxPolicy | None = None,
    host_exclusive_roots: tuple[Path, ...] = (),
    sandbox_factory: SandboxFactory | None = None,
) -> str:
    if not enabled:
        return ""
    try:
        spec = plugin_sandbox_spec(
            cwd=owner_home, data_dir=owner_home, owner_home=owner_home, sandbox_policy=sandbox_policy,
            host_exclusive_roots=host_exclusive_roots,
        )
        if sandbox_policy is not None and sandbox_policy.network and platform.system() == "Linux":
            # Phase A1：与命令沙箱、/status 同一 Landlock 就绪探测；不就绪时联网插件不启用。
            ready, _reason = landlock_net_readiness(spec.bwrap_path)
            if not ready:
                return "gateway_port_isolation_unavailable"
        (AttemptExecutionSandbox if sandbox_factory is None else sandbox_factory)(spec).require_ready()
    except SandboxUnavailableError:
        return "sandbox_unavailable"
    return ""


# owner 网络总开关关闭（含坏权限）时的插件出站记录模式：插件按 L1 断网启动，不经出站代理、不记代理失败。
PLUGIN_OWNER_NETWORK_DISABLED_MODE = "disabled"
# owner 策略读不到或记录损坏时的插件出站记录模式：交给出站规划按 EGRESS_POLICY_INVALID 断网（失败关闭）。
PLUGIN_OWNER_NETWORK_INVALID_MODE = "invalid"


# LLM: 插件进程按其 owner 的 permissions.v1 network 段（含 Option B 身份默认）走 L1 + Layer 3：总开关关闭返回
#   {"mode": "disabled"}（断网启动），读不到策略返回 {"mode": "invalid"}（失败关闭），策略不收窄返回 None（argv 逐字节不变）。
#   ceiling 为客户端创建期的同形记录：每次实际启动都重读 owner 策略并与它取交集（收窄立即生效、放宽以创建期为上界）。
#   宿主全局内网白名单不在插件运行上下文中，插件只认 owner 自己的 allow 条目（更严）。
# 函数用途: 为插件 owner 生成本次启动的出站规划记录。
def plugin_owner_egress_record(
    owner: object, *, ceiling: object = None, config: object | None = None,
) -> dict[str, object] | None:
    from collections.abc import Mapping
    from types import SimpleNamespace

    from .contracts.gates.network_safety import NetworkEgressPolicy, cap_network_egress
    from .settings.netns_egress_config import netns_config_record
    from .user_space.home_layout import home_paths
    from .user_space.owner_policy import owner_egress_record, resolve_effective_owner_policy
    from .user_space.owner_resolver import home_paths_with_owner

    closed = (PLUGIN_OWNER_NETWORK_DISABLED_MODE, PLUGIN_OWNER_NETWORK_INVALID_MODE)
    if isinstance(ceiling, Mapping) and ceiling.get("mode") in closed:
        return {"mode": ceiling["mode"]}
    try:
        paths = home_paths_with_owner(home_paths(owner.root), owner)  # type: ignore[attr-defined]
        policy = resolve_effective_owner_policy(paths)
    except (AttributeError, OSError, TypeError, ValueError):
        return {"mode": PLUGIN_OWNER_NETWORK_INVALID_MODE}
    if not policy.network_enabled:
        return {"mode": PLUGIN_OWNER_NETWORK_DISABLED_MODE}
    egress = policy.network_egress
    if ceiling is not None:
        bound = NetworkEgressPolicy.from_record(ceiling)
        if bound is None:
            return {"mode": PLUGIN_OWNER_NETWORK_INVALID_MODE}
        egress = cap_network_egress(egress, bound)
    # 仅透传部署参数，插件内网权限仍只来自原 owner 策略。
    record = owner_egress_record(SimpleNamespace(home_paths=paths), egress)
    if record is not None and (settings := netns_config_record(config)) is not None:
        record["netns_config"] = settings
    return record


# LLM: Layer 3 在调用 sandboxed_plugin_argv 之前套到规格上。每次实际启动（含重连刷新）都重新规划，路由失效后不沿用旧端口；
#   owner 关网按 L1 断网，无法强制时断网启动；无记录或规格本就断网时原样返回，argv 逐字节不变。返回的规划持有路由租约，
#   调用方须在插件传输存活期间保留它，丢弃即释放路由。
# 函数用途: 按 owner 出站记录返回本次插件启动的沙箱规格及其出站规划（无规划时为 None）。
def plugin_egress_plan(spec: AttemptSandboxSpec, egress_record: object) -> tuple[AttemptSandboxSpec, object]:
    from collections.abc import Mapping

    if egress_record is None or not spec.network_access:
        return spec, None
    if isinstance(egress_record, Mapping) and egress_record.get("mode") == PLUGIN_OWNER_NETWORK_DISABLED_MODE:
        return replace(spec, network_access=False, egress_route=None, netns_egress_plan=None), None
    from .attempt.egress_broker import plan_sandbox_egress

    plan = plan_sandbox_egress(egress_record, network_access=True)
    return replace(
        spec,
        network_access=plan.network_access,
        egress_route=plan.route,
        netns_egress_plan=plan.netns_plan if plan.network_access else None,
    ), plan


def plugin_egress_spec(spec: AttemptSandboxSpec, egress_record: object) -> AttemptSandboxSpec:
    """预检只产出规格。需要代理或策略无效时按断网编译，真实启动再规划路由。"""
    from .contracts.gates.network_safety import NetworkEgressPolicy

    if egress_record is None or not spec.network_access:
        return spec
    policy = NetworkEgressPolicy.from_record(egress_record)
    if policy is None or policy.restricts:
        return replace(spec, network_access=False, egress_route=None, netns_egress_plan=None)
    return spec

# LLM: 没有宿主来源（未经可信配置的直接构造）时不附加参数，原两参预检调用与客户端工厂参数形状不变；
#   有来源时原样转交，预检规格与实际客户端消费同一集合。空集合与省略等价，不改变任何隐藏结果。
# 函数用途: 为不带受限策略的预检调用及客户端工厂组装宿主独占来源参数。
def host_source_arguments(host_exclusive_roots: tuple[Path, ...]) -> dict[str, tuple[Path, ...]]:
    return {"host_exclusive_roots": tuple(host_exclusive_roots)} if host_exclusive_roots else {}
