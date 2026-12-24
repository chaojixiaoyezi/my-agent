
# LLM: 路径只读、Agent快照和显式重载共用优先级；选源失败不重选，stat LRU只在进程内复用，不写盘或初始化owner。
#   agent 读取会缓存快照，显式重载可能更新 router.config；改动须复核编排、Compact 与运行配置测试。
# 模块用途: 读取并按文件版本重载能力配置，保持真实配置优先级，不让占位对象意外开启可选能力。

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from pathlib import Path

from ..common import step_looks
from .capability_config import (
    CapabilityConfig,
    InvalidCapabilityPolicySwitch,
    _coerce_capability_value,
    _config_stat_key,
    bundled_capability_config_path,
    default_capability_config_path,
    load_capability_config,
    load_capability_config_report,
)
from .capability_config_models import CapabilityConfigReloadResult, CapabilityConfigSnapshot
from .config_diagnostics import ConfigParseDiagnostic
from .config_field_metadata import metadata_keys
from .config_io import load_simple_yaml

_LEGACY_WARNING_CACHE: OrderedDict[tuple, str | None] = OrderedDict()
_LEGACY_WARNING_CACHE_LOCK = threading.RLock()
# 旧能力配置告警去重缓存的最大条目数。
_LEGACY_WARNING_CACHE_MAX_SIZE = 64

DEPLOYMENT_ACTION_POLICY_SWITCH_KEYS = metadata_keys(CapabilityConfig, "action_policy")
DEPLOYMENT_CAPABILITY_KEYS = metadata_keys(CapabilityConfig, "host_capability")


def deployment_approval_migration_diagnostics(
    *, workspace_root: str | Path, home_root: str | Path,
) -> tuple[ConfigParseDiagnostic, ...]:
    """启动时提示部署者核对 1117/1203 的审批开关旧位置；不改变配置来源或写入文件。"""
    legacy = default_capability_config_path(workspace_root)
    current = default_capability_config_path(home_root)
    if legacy == current:
        return ()

    def notice(code: str, message: str) -> ConfigParseDiagnostic:
        return ConfigParseDiagnostic(str(legacy), None, None, code, message, "warning", True)

    try:
        if not legacy.is_file():
            return ()
        if current.is_file() and legacy.samefile(current):
            return ()
        parse_diagnostics: list[ConfigParseDiagnostic] = []
        raw = load_simple_yaml(legacy, diagnostics=parse_diagnostics)
    except FileNotFoundError:
        return ()
    except TypeError as error:
        return (notice(
            "APPROVAL_SWITCH_LEGACY_PARSE_ERROR",
            f"旧审批配置包含无法解析的字段（{type(error).__name__}），本次未迁移或写入配置。"
            f"请核对旧字段及部署配置 {current} 中的审批开关。",
        ),)
    except (OSError, UnicodeError, RuntimeError) as error:
        return (notice(
            "APPROVAL_SWITCH_LEGACY_UNREADABLE",
            f"旧审批配置读取失败（{type(error).__name__}），本次未迁移或写入配置。"
            f"请人工核对旧配置及部署配置 {current} 中的审批开关。",
        ),)

    diagnostics = [notice(
        "APPROVAL_SWITCH_LEGACY_PARSE_ERROR",
        f"旧配置存在语法错误（{parse_diagnostics[0].code}，第 {parse_diagnostics[0].line} 行），"
        f"本次未迁移或写入配置。请核对原文件和部署配置 {current}。",
    )] if parse_diagnostics else []
    for key in sorted(DEPLOYMENT_ACTION_POLICY_SWITCH_KEYS & raw.keys()):
        try:
            value = _coerce_capability_value(key, raw[key])
        except InvalidCapabilityPolicySwitch as error:
            diagnostics.append(notice(
                "APPROVAL_SWITCH_LEGACY_INVALID",
                f"旧配置中的 {key} 为不支持的 {error.value_type} 值，本次未迁移或写入配置。"
                f"请核实预期策略，并在部署配置 {current} 写入 true 或 false。",
            ))
            continue
        yaml_value = "true" if value else "false"
        diagnostics.append(notice(
            "APPROVAL_SWITCH_CONFIG_MOVED",
            f"旧配置中的 {key}: {yaml_value} 已不参与审批裁决，本次未迁移或写入配置。"
            f"请在部署配置 {current} 核对该键，保留原策略时填入 {key}: {yaml_value}。"
            "回滚旧版前保留旧文件中的同值设置。",
        ))
    return tuple(diagnostics)


# LLM: 部署边界只读共享home的配置，owner局部快照不得覆盖；坏配置向上传递，调用方必须失败关闭。
# 函数用途: 从整机唯一位置读取审批及受控飞书后端配置，缺文件时使用随包默认。
def deployment_capability_config(home: object) -> CapabilityConfig:
    root = getattr(home, "root", None)
    if root is None or not Path(root).is_absolute():
        raise ValueError("部署配置未绑定共享数据目录。")
    path = default_capability_config_path(root)
    try:
        path.lstat()
    except FileNotFoundError:
        path = bundled_capability_config_path()
    config, diagnostics = load_capability_config_report(path)
    if error := next((item for item in diagnostics if item.severity == "error"), None):
        raise ValueError(f"部署能力配置解析失败（{error.code}）。")
    return config


# LLM: 参数中心、Agent 与冷宿主共用同一纯路径选择：有真实 capability_config_path 用它的，否则按
#   原构造 root 用 default_capability_config_path，不能拿
#   agent_config 用户文件同目录猜——两者目录不同（owner home 与用户配置目录是两回事，2026-10-01 评审抓出）。
# 函数用途: 返回运行时实际读取的 capability 配置文件路径（按 agent 对象解析，没有 agent 信息时给默认路径）。
def capability_config_path_for(agent: object) -> Path:
    return _capability_user_path(
        root=getattr(agent, "root", "."), user_path=getattr(agent, "capability_config_path", ""),
    )


# LLM: 原 Agent 显式路径优先于构造 root 的默认位置；root 可以与 owner home 不同，不从配置身份或 actor 猜路径。
# 函数用途: 统一既有 Agent 与冷读取的文件选择，不创建文件或附加缓存。
def _capability_user_path(*, root: str | Path, user_path: str | Path | None) -> Path:
    return Path(str(user_path or "") or default_capability_config_path(root))


# LLM: "从 agent 对象取 capability 配置"的唯一权威入口：优先 agent 上的运行时快照
#   _capability_config_runtime_snapshot，否则按 capability_config_path/默认路径加载并把
#   快照缓存回 agent（副作用）。缓存里不是 CapabilityConfig 的对象一律不认，
#   改走文件加载，防止非配置对象的属性被当成开关（2026-09-27 能力包合入时发现）。
#   用户位置不存在是常态（生产 Gateway 的 owner home 下通常没有这份配置）：回落读随包默认
#   （只读、不缓存），值与 dataclass 默认一致；这样“建好用户文件后下一次调用就能读到”，
#   不必重启，也保证展示层 running_value 与运行时看到同一组默认值。
#   本次已选用户文件后读取失败必须返回 None；仅本次确认缺用户文件且随包读取失败保留原默认合同，不能读后二次 exists 改选来源。
#   旧候选位置（<root>/agent_py_agent/config/capability_config.yaml）不再当用户配置读：
#   那里存在非随包默认文件时给结构化告警（配置告警里能看到），不静默合并。
#   新增运行时读 capability 配置的地方应一律走这里，不要从 agent.config 或 capability_router.config 上找。
# 函数用途: 运行时想读 capability_config.yaml 里的开关时，从 agent 拿配置对象；没有配置文件时给默认值。
def capability_config_for_agent(agent: object):
    snapshot = getattr(agent, "_capability_config_runtime_snapshot", None)
    config = getattr(snapshot, "config", None)
    # 只认真正的 CapabilityConfig：替身对象上自动生成的属性不是配置，不能让它的“真值”打开能力开关。
    if isinstance(config, CapabilityConfig):
        # 兼容显式内存注入；真实文件快照必须每次按完整 stat 身份重新核验。
        if not isinstance(snapshot, CapabilityConfigSnapshot):
            return config
        stat_key = _snapshot_stat_key(snapshot.path)
        if stat_key == getattr(snapshot, "_runtime_stat_key", None) and stat_key[1] != -1:
            return config
        try:
            result = reload_capability_config_if_changed(snapshot, router=getattr(agent, "capability_router", None))
        except (OSError, TypeError, ValueError):
            return None
        object.__setattr__(result.snapshot, "_runtime_stat_key", stat_key)
        agent._capability_config_runtime_snapshot = result.snapshot
        return result.snapshot.config
    root = getattr(agent, "root", None)
    user_path = _capability_user_path(
        root=root or ".", user_path=getattr(agent, "capability_config_path", ""),
    )
    loaded, snapshot, selected_user = step_looks.once(
        ("capability config", str(user_path), str(root)), lambda: _read_capability_config(user_path, root))
    if snapshot is not None:
        try:
            agent._capability_config_runtime_snapshot = snapshot
        except AttributeError:
            pass
    # 只消费本次已确认的来源；读取中移走/新建文件都不能重选，存在性未知也不能冒充缺用户文件。
    if loaded is None and selected_user is False:
        return CapabilityConfig()
    return loaded


# LLM: B1-R1/R2（PRO-MSG-020/021）：只给收件箱这类“读不准就关”的安全开关用，其它能力原有回落不变。先走原
#   capability_config_for_agent（同一路径优先级、快照与 stat 复核），再核来源：选中的用户文件必须同一次解析零诊断；
#   没选中用户文件时，随包模板必须真的读成功且零诊断；两者都没读成功时原入口回的默认对象不算来源。宿主显式内存
#   注入的 CapabilityConfig 原样认可。返回 (配置或 None, 拒绝码)。
# 函数用途: 返回有可靠来源的能力配置，来源坏了或读不到就给出拒绝码。
def capability_config_with_trusted_source(agent: object) -> tuple[CapabilityConfig | None, str]:
    config = capability_config_for_agent(agent)
    if not isinstance(config, CapabilityConfig):
        return None, "CONFIG_UNREADABLE"
    snapshot = getattr(agent, "_capability_config_runtime_snapshot", None)
    if isinstance(snapshot, CapabilityConfigSnapshot) and snapshot.config is config:
        if getattr(snapshot, "_parse_diagnostic_count", None) != 0:
            return None, "CONFIG_PARSE_ERROR"
        return config, ""
    if snapshot is not None and getattr(snapshot, "config", None) is config:
        return config, ""
    try:
        bundled, diagnostics = load_capability_config_report(bundled_capability_config_path())
    except (OSError, TypeError, ValueError):
        return None, "CONFIG_SOURCE_UNAVAILABLE"
    if diagnostics:
        return None, "CONFIG_PARSE_ERROR"
    return bundled, ""


# LLM: 只接受可信宿主显式提供的原构造 root/准确覆盖路径；这不是授权，也不能默认换成 owner home。缺文件沿原随包默认，不创建锁或缓存。
# 函数用途: 无 Agent 地按原路径优先级读取能力开关；坏配置返回 None，由调用方关闭可选能力。
def capability_config_for_paths(*, root: str | Path, user_path: str | Path | None = None) -> CapabilityConfig | None:
    if not isinstance(root, (str, Path)) or not str(root):
        raise ValueError("能力配置要求可信宿主提供原构造 root")
    config, _snapshot, _selected_user = _read_capability_config(_capability_user_path(root=root, user_path=user_path), root)
    return config


# LLM: 唯一来源选择随结果保留，失败也不能丢；selected_user 的 False 仅表示本次确认缺文件，None 表示未核实，不能补默认开启。
# 函数用途: 只读能力配置、可选用户快照及本次选源事实；调用方不再用读后的文件状态改变失败合同。
def _read_capability_config(
    user_path: Path, root: object,
) -> tuple[CapabilityConfig | None, CapabilityConfigSnapshot | None, bool | None]:
    selected_user = None
    try:
        selected_user = user_path.exists()
        snapshot = load_capability_config_snapshot(user_path) if selected_user else None
        loaded = snapshot.config if snapshot is not None else load_capability_config(bundled_capability_config_path())
    except (OSError, TypeError, ValueError):
        return None, None, selected_user
    _attach_legacy_location_warning(loaded, root)
    return loaded, snapshot, selected_user


# LLM: 保留原旧候选位置，缺文件立即返回；同inode无需正文，双文件stat LRU最多64，读失败不缓存，诊断不授配置权限。
# 函数用途: 复用旧位置告警或无告警结果，任一文件改变都重新比较。
def _legacy_location_warning(root: object) -> str | None:
    if root is None:
        return None
    project_root = Path(root)
    legacy = project_root.joinpath("agent_py_agent", "config", "capability_config.yaml")
    if not legacy.exists():
        return None
    bundled = bundled_capability_config_path()
    legacy_key, target_key = _config_stat_key(legacy), _config_stat_key(bundled)
    cacheable = legacy_key[1] != -1 and target_key[1] != -1
    if cacheable and legacy_key[1:3] == target_key[1:3]:
        return None
    key = (*legacy_key, str(bundled), target_key)
    with _LEGACY_WARNING_CACHE_LOCK:
        if key in _LEGACY_WARNING_CACHE:
            _LEGACY_WARNING_CACHE.move_to_end(key)
            return _LEGACY_WARNING_CACHE[key]
        warning = (f"旧位置 {legacy} 有一份 capability 配置文件（不是随包默认），已不再读取；"
                   f"用户 capability 配置统一放在 {project_root.joinpath('config', 'capability_config.yaml')}。")
        try:
            result = None if legacy.read_bytes() == bundled.read_bytes() else warning
        except OSError:
            return warning
        if cacheable:
            _LEGACY_WARNING_CACHE[key] = result
            if len(_LEGACY_WARNING_CACHE) > _LEGACY_WARNING_CACHE_MAX_SIZE:
                _LEGACY_WARNING_CACHE.popitem(last=False)
        return result


# 函数用途: 把旧位置告警挂到加载出的 CapabilityConfig.config_warnings（配置告警展示能看到）。
def _attach_legacy_location_warning(config: CapabilityConfig, root: object) -> None:
    warning = _legacy_location_warning(root)
    if warning and warning not in (config.config_warnings or []):
        config.config_warnings = [*config.config_warnings, warning]


def capability_config_version(config_path: str | Path) -> str:
    path = Path(config_path)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return "missing"
    return hashlib.sha256(data).hexdigest()


# LLM: 与 _config_stat_key 保持同一六字段键；热路径不先 exists，避免一次读取产生两次 stat。
# 函数用途: 获取能力文件完整身份，读失败返回与原 LRU 一致的不可缓存哨兵。
def _snapshot_stat_key(path: Path) -> tuple:
    try:
        stat = path.stat()
    except OSError:
        return (str(path), -1, -1, -1, -1, -1)
    return (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


# LLM: 沿用 stat LRU 加载真实配置，将初始身份附在本进程快照上，不改变公开 DTO 或文件格式。
# 函数用途: 加载可在下次读取时重新核验的能力快照。
def load_capability_config_snapshot(config_path: str | Path) -> CapabilityConfigSnapshot:
    path = Path(config_path)
    stat = path.stat()
    # 配置仍经原 load_capability_config 入口取得（保留既有替换/观测接缝）；诊断随后从同一 stat 代次的缓存取，
    # 不重新解析。两者若不属于同一文件代次，下面的 stat 复核会拒绝发布。
    parsed = load_capability_config(path)
    diagnostics = load_capability_config_report(path)[1]
    version = capability_config_version(path)
    stat_key = (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if _snapshot_stat_key(path) != stat_key:
        # 解析与哈希属于不同文件代次时不发布；下次调用沿原入口重新读取。
        raise ValueError("能力配置在加载期间发生变化。")
    snapshot = CapabilityConfigSnapshot(
        path=path,
        config=parsed,
        version=version,
        mtime_ns=stat.st_mtime_ns,
        size=stat.st_size,
    )
    object.__setattr__(snapshot, "_runtime_stat_key", stat_key)
    # B1-R1：与配置同一次解析的诊断数，只供安全开关判断选中文件是否有坏行；不改其它能力的回落行为。
    object.__setattr__(snapshot, "_parse_diagnostic_count", len(diagnostics))
    return snapshot


def reload_capability_config_if_changed(
    snapshot: CapabilityConfigSnapshot,
    *,
    router: object | None = None,
) -> CapabilityConfigReloadResult:
    current_version = capability_config_version(snapshot.path)
    if current_version == snapshot.version:
        return CapabilityConfigReloadResult(snapshot=snapshot, changed=False, message="unchanged")
    reloaded = load_capability_config_snapshot(snapshot.path)
    if router is not None and hasattr(router, "config"):
        router.config = reloaded.config
    return CapabilityConfigReloadResult(snapshot=reloaded, changed=True, message="reloaded")
