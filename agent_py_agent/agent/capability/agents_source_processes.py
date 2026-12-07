# LLM: 按owner来源依赖协调本进程的提交和PTY准入；配置CAS和资源仍由原仓库及注册表持有。
# 模块用途: 用结构化来源版本给宿主进程绑定边界并在提交前请求原注册表退役，不检查stdin文本。
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Condition, Lock, get_ident
from time import monotonic
from weakref import WeakSet

from ..path_access_policy import (
    PathAccessPolicy,
    _persona_owner_directories,
    _persona_owner_homes,
    agent_home_root_for_owner,
    owner_home_containing,
)
from ._agents_contract_fields import AgentsContractError

_boundary = Condition()
_exclusive_holder = None
_exclusive_depth = 0
_pending_change = None
_changing_owners = set()
_changing_roots = set()
_admission_threads = {}
_admissions = {}
_launches = {}
_registries = WeakSet()


@dataclass(frozen=True)
class _FullAccessSourceMemo:
    root: Path
    inputs: tuple[tuple[Path, tuple[int, ...]], ...] = ()
    configurations: tuple[tuple[str, tuple[object, ...]], ...] = ()


_full_access_memo = None
_full_access_memo_lock = Lock()


def register_source_registry(registry):
    with _boundary:
        _registries.add(registry)


@contextmanager
def source_process_boundary(*, deadline=None, admission=None, owner_home=None, full_access=False):
    """协调来源换代与进程准入，等候使用调用方的原始截止时间。"""
    global _exclusive_holder, _exclusive_depth

    if admission is not None:
        with _source_admission(owner_home, full_access, admission, deadline):
            yield
        return

    # 保留仓库切源和插件操作之间的可重入串行合同。仓库校验过
    # 授权和候选 CAS 后，由 retire_source_resources 冻结实际依赖。
    caller = get_ident()
    with _boundary:
        if caller in _admission_threads:
            raise AgentsContractError("AGENTS_SOURCE_RESOURCE_UNCONFIRMED", "process_admission")
        while _exclusive_holder not in (None, caller):
            _wait_source_boundary(deadline)
        _check_source_deadline(deadline)
        _exclusive_holder = caller
        _exclusive_depth += 1
    try:
        yield
    finally:
        with _boundary:
            _exclusive_depth -= 1
            if not _exclusive_depth:
                _changing_owners.clear()
                _changing_roots.clear()
                _exclusive_holder = None
                _boundary.notify_all()


@contextmanager
def _source_admission(owner_home, full_access, admission, deadline):
    if admission not in ("lookup", "launch"):
        raise ValueError("invalid source process admission")
    root, home = _canonical_source_owner(owner_home)
    scope = (root, None if full_access else home)
    is_launch = admission == "launch"
    caller = get_ident()
    with _boundary:
        while root is not None and _admission_blocked(scope, is_launch):
            if _exclusive_holder == caller or caller in _admission_threads:
                raise AgentsContractError("AGENTS_SOURCE_RESOURCE_UNCONFIRMED", "process_admission")
            _wait_source_boundary(deadline)
        _check_source_deadline(deadline)
        _add_holder(_admission_threads, caller)
        if root is not None:
            _add_holder(_admissions, scope)
            if is_launch:
                _add_holder(_launches, scope)
    try:
        yield
    finally:
        with _boundary:
            _remove_holder(_admission_threads, caller)
            if root is not None:
                _remove_holder(_admissions, scope)
                if is_launch:
                    _remove_holder(_launches, scope)
                if _pending_change is not None and scope in (_pending_change, (_pending_change[0], None)):
                    _boundary.notify_all()


def _admission_blocked(scope, is_launch):
    root, home = scope
    if scope in _changing_owners or (home is None and root in _changing_roots):
        return True
    if _pending_change is None or scope not in (_pending_change, (_pending_change[0], None)):
        return False
    # 仍在等待原 Popen 时允许已有终端核验，从最后一个相关启动结束起给换代让行。
    return is_launch or not _intersecting_admissions(_launches, _pending_change)


def _intersecting_admissions(holders, changed_scope):
    return holders.get(changed_scope, 0) or holders.get((changed_scope[0], None), 0)


def _add_holder(holders, key):
    holders[key] = holders.get(key, 0) + 1


def _remove_holder(holders, key):
    count = holders[key] - 1
    if count:
        holders[key] = count
    else:
        del holders[key]


def _check_source_deadline(deadline):
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError("AGENTS_SOURCE_BOUNDARY_TIMEOUT")


def _wait_source_boundary(deadline):
    _check_source_deadline(deadline)
    remaining = None if deadline is None else max(0.0, deadline - monotonic())
    _boundary.wait(remaining)


def _canonical_source_owner(owner_home):
    if owner_home:
        home = Path(str(owner_home)).expanduser().absolute()
        root = agent_home_root_for_owner(home)
        if root is not None and owner_home_containing(home, root) == home:
            return root, home
    return None, None


# LLM: 读取唯一repository的完整五字段CAS；FullAccess按同一严格owner集合冻结依赖，配置坏即拒绝启动。
# 函数用途: 为新进程保存当前来源版本，不拉正文或新增配置文件。
def process_source_configurations(owner_home, *, full_access=False):
    root, home = _canonical_source_owner(owner_home)
    # 非规范嵌入式PTY没有owner来源配置；不能根据cwd推断成某个真实owner。
    if root is None:
        return ()
    if full_access:
        return _full_access_configurations(root)
    return ((str(home), _current_configuration(home, root)),)


# LLM: FullAccess逐次核验缓存的源文件和枚举范围，结构/权限失败拒绝复用。
# 函数用途: 比较启动依赖集合和唯一仓库完整CAS，不使用正文或时间戳作版本。
def process_source_configurations_current(configurations, *, owner_home=None, full_access=False):
    try:
        current = (process_source_configurations(owner_home, full_access=True) if full_access else
                   tuple((home, _fresh_owner_configuration(home)) for home, _ in configurations))
        return (tuple(home for home, _ in current) == tuple(home for home, _ in configurations)
                and all(_same_source_configuration(now, expected)
                        for (_, now), (_, expected) in zip(current, configurations)))
    except (AgentsContractError, OSError, ValueError):
        return False


def _full_access_configurations(root):
    global _full_access_memo
    with _full_access_memo_lock:
        previous = _full_access_memo
    if previous is not None and previous.root == root and _source_inputs_current(previous.inputs):
        return previous.configurations

    replacement = _FullAccessSourceMemo(root)
    try:
        # 枚举前记录目录身份，读取前记录文件身份，发表前逐项复核。
        directories = _source_enumeration_stamps(root)
        homes = _persona_owner_homes(root)
        inputs = _source_configuration_stamps(homes, directories)
        configurations = tuple((str(home), _current_configuration(home, root)) for home in homes)
        if _source_inputs_current(inputs):
            replacement = _FullAccessSourceMemo(root, inputs, configurations)
        return configurations
    finally:
        # 只持一份根快照，磁盘操作不占锁；较早开始的刷新不能覆盖已发表的更新。
        with _full_access_memo_lock:
            if _full_access_memo is previous:
                _full_access_memo = replacement


def _source_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _source_inputs_current(inputs):
    try:
        return bool(inputs) and all(
            _source_stamp(os.stat(path, follow_symlinks=False)) == expected for path, expected in inputs
        )
    except (OSError, ValueError, NotImplementedError):
        return False


def _record_source_directory(path, stamps):
    if path in stamps:
        return
    if path.parent != path:
        _record_source_directory(path.parent, stamps)
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(path)
    stamps[path] = _source_stamp(info)


def _source_enumeration_stamps(root):
    stamps = {}
    local = root / "owners/local"
    providers = root / "owners/providers"
    try:
        for path in (local, local / "users", providers):
            _record_source_directory(path, stamps)
        for provider in _persona_owner_directories(providers):
            for scope in ("users", "groups"):
                _record_source_directory(provider / scope, stamps)
    except (OSError, ValueError, NotImplementedError):
        return None
    return stamps


# LLM: 存在即按普通文件印记；缺失时印记最深既有祖先目录，首次创建任一中间段或文件都会改变该目录身份。
# 函数用途: 让可缺失的治理依赖参与来源备忘复核，而不因缺文件关闭整根备忘。
def _record_optional_source_input(path, stamps):
    ancestor = path
    while True:
        try:
            info = os.stat(ancestor, follow_symlinks=False)
            break
        except FileNotFoundError:
            if ancestor.parent == ancestor:
                raise
            ancestor = ancestor.parent
    if ancestor != path:
        _record_source_directory(ancestor, stamps)
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("optional source input is not a regular file")
    _record_source_directory(path.parent, stamps)
    stamps[path] = _source_stamp(info)


def _source_configuration_stamps(homes, directories):
    if directories is None:
        return ()
    from .agents_source_repository import AgentsSourceRepository

    try:
        for home in homes:
            for path in AgentsSourceRepository.configuration_input_paths(home):
                _record_source_directory(path.parent, directories)
                info = os.stat(path, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return ()
                directories[path] = _source_stamp(info)
            for path in AgentsSourceRepository.configuration_optional_input_paths(home):
                _record_optional_source_input(path, directories)
    except (OSError, ValueError, RuntimeError):
        return ()
    # 先重验配置叶，再重验祖先及枚举目录，防止父路径置换把相同叶节点伪装成命中。
    return tuple(reversed(directories.items()))


# LLM: 通知只比较结构化依赖；FullAccess的同一规范root新增owner也命中，不能靠旧数组缺项跳过退役。
# 函数用途: 判断本资源是否受一次来源换代影响，不授予跨owner停止权限。
def process_source_change_affects(configurations, owner_home, proposed_cas, *, bound_scope=(None, False)):
    bound_owner_home, full_access = bound_scope
    if any(home == owner_home and cas != proposed_cas for home, cas in configurations):
        return True
    if not full_access or not bound_owner_home or any(home == owner_home for home, _ in configurations):
        return False
    bound_root = agent_home_root_for_owner(Path(bound_owner_home))
    changed_root = agent_home_root_for_owner(Path(owner_home))
    return bound_root is not None and bound_root == changed_root


# LLM: 冻结依赖必须仍能对应规范owner；根失效抛来源错误，由外层鲜活比较失败关闭。
# 函数用途: 重读已有owner的唯一完整CAS，不回退到空集合或默认许可。
def _fresh_owner_configuration(home):
    path = Path(home)
    root = agent_home_root_for_owner(path)
    if root is None:
        raise AgentsContractError("AGENTS_SOURCE_RESOURCE_UNCONFIRMED", "owner_root")
    return _current_configuration(path, root)


# LLM: 完整冻结CAS包括revision；不能只比较定位或正文摘要，否则同来源版本变更被误接受。
# 函数用途: 判定一个来源版本是否仍与启动快照完全一致。
def _same_source_configuration(current, expected):
    return current == expected


# LLM: 延迟导入避免repository→通知模块→repository环；只读配置，不加载内容或改变权限。
# 函数用途: 从唯一owner来源服务取得结构化版本。
def _current_configuration(home, root):
    from .agents_source_repository import AgentsSourceRepository
    repo = AgentsSourceRepository(owner=str(home.relative_to(root / "owners")), owner_home=home,
                                  path_policy=PathAccessPolicy.from_values(mode="full", agent_home_root=root))
    return repo.configuration().configuration_cas


# LLM: 调用方已核原授权/旧CAS/权限且持来源事务锁；原注册表不能确认退役时抛错，不能提交或消费授权。
# 函数用途: 在切源配置落盘前要求本进程已登记资源退出。
def retire_source_resources(owner_home, proposed_cas):
    global _pending_change

    root, home = _canonical_source_owner(owner_home)
    with _boundary:
        if _exclusive_holder != get_ident():
            raise AgentsContractError("AGENTS_SOURCE_RESOURCE_UNCONFIRMED", "source_transaction")
        if root is not None:
            _pending_change = scope = (root, home)
            try:
                while _intersecting_admissions(_admissions, scope):
                    _boundary.wait()
                # 通知与原配置提交都在外层事务内，冻结直到其退出。
                _changing_owners.add(scope)
                _changing_roots.add(root)
            finally:
                _pending_change = None
                _boundary.notify_all()
        registries = tuple(_registries)
    for registry in registries:
        registry.retire_agents_source(str(owner_home), proposed_cas)
