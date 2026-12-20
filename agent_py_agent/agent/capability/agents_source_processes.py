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
    _declared_children,
    _PersonaOwnerMemo,
    _process_owner_memo,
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
class FullAccessSourceConfigurations:
    """整根代次参与准入比较，退役通知只遍历实际冻结的五字段 CAS。"""

    stamp: tuple[tuple[int, ...] | None, ...]
    entries: tuple[tuple[str, tuple[object, ...]], ...]

    def __iter__(self):
        return iter(self.entries)

    def __len__(self):
        return len(self.entries)


@dataclass(frozen=True)
class _FullAccessSourceMemo:
    layout: _PersonaOwnerMemo
    inputs: tuple[tuple[Path, tuple[int, ...]], ...]
    configurations: FullAccessSourceConfigurations


_full_access_memo = None
# CAS 只缓存一根。默认治理的核验随布局对象一起失效，交替启动不同数据根也不重扫。
_validated_default_layouts = WeakSet()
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


# PTY 在 Popen 前也直接比较同一冻结对象，不能在此只比较可迭代的显式来源而丢掉整根代次。
def process_source_configurations_current(configurations, *, owner_home=None, full_access=False):
    try:
        if full_access:
            return process_source_configurations(owner_home, full_access=True) == configurations
        return all(_fresh_owner_configuration(home) == expected for home, expected in configurations)
    except (AgentsContractError, OSError, ValueError):
        return False


def _full_access_configurations(root):
    global _full_access_memo
    layout = _process_owner_memo(root)
    with _full_access_memo_lock:
        previous = _full_access_memo
        check_defaults = layout not in _validated_default_layouts
    if previous is not None and previous.layout is layout and _source_inputs_current(previous.inputs):
        return previous.configurations

    # 未选源的普通 owner 在两种治理模式下都是默认 revision 0。每代仍验证已有治理权威，
    # 否则损坏的账号、策略或被调包的本地目录会被当成有效默认来源。
    if check_defaults:
        _validate_default_governance(layout)
    inputs = _source_configuration_stamps(layout.process_homes)
    entries = tuple((str(home), _current_configuration(home, root)) for home in layout.process_homes)
    configurations = FullAccessSourceConfigurations(layout.stamp, entries)
    current = _source_inputs_current(inputs)
    with _full_access_memo_lock:
        if check_defaults:
            _validated_default_layouts.add(layout)
        if current and _full_access_memo is previous:
            _full_access_memo = _FullAccessSourceMemo(layout, inputs, configurations)
    return configurations


def _validate_default_governance(layout):
    from .agents_source_repository import source_admin_locked

    explicit = set(layout.process_homes)
    for group in layout.home_groups:
        for home in _governance_candidates(group):
            if home not in explicit:
                source_admin_locked(home)


def _governance_candidates(group):
    """平台同组的治理权威只可能位于对应账号子目录。保留原账号顺序和逐文件核验。"""
    from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
    from ..user_space.managed_user_governance import provider_owner_governance

    # 布局枚举只接纳规范段名，每组属于同一平台及作用域。本地组不适用平台目录规则。
    provider = provider_owner_governance(group[0])
    if provider is None:
        return group
    root, _, policy = provider
    bucket = policy.parents[1].relative_to(root).parts
    try:
        descriptor = open_directory_beneath(root, bucket, require_dir_fd=True)
    # absent: 平台该作用域未建治理目录，组内不存在任何治理文件。
    except FileNotFoundError:
        return ()
    except (NoFollowPathError, PermissionError):
        # 目录不可列举或包含链接时，只能由原治理仓库判定每个账号的缺失、拒绝或错误码。
        return group
    try:
        # 能读取目录项不代表可以穿过目录查询账户。后者被禁止时保留仓库的错误裁决。
        if not os.access(".", os.X_OK, dir_fd=descriptor):
            return group
        return _declared_children(descriptor, group, lambda home: home.name)
    finally:
        os.close(descriptor)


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


def _source_configuration_stamps(homes):
    from .agents_source_repository import AgentsSourceRepository

    directories = {}
    try:
        for home in homes:
            # 首次选源前配置文件本来就不存在。用最近既有目录核实缺失，与可选治理输入同一规则。
            for path in AgentsSourceRepository.configuration_input_paths(home):
                _record_optional_source_input(path, directories)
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
    if bound_root is None:
        return False
    # 默认 owner 不在显式 CAS 里。先按已绑定的根核对布局，平台名和用户编号本身也可以是 owners。
    changed = Path(owner_home)
    return owner_home_containing(changed, bound_root) == changed or agent_home_root_for_owner(changed) == bound_root


# LLM: 冻结依赖必须仍能对应规范owner；根失效抛来源错误，由外层鲜活比较失败关闭。
# 函数用途: 重读已有owner的唯一完整CAS，不回退到空集合或默认许可。
def _fresh_owner_configuration(home):
    path = Path(home)
    root = agent_home_root_for_owner(path)
    if root is None:
        raise AgentsContractError("AGENTS_SOURCE_RESOURCE_UNCONFIRMED", "owner_root")
    return _current_configuration(path, root)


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
