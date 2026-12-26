# LLM: 目录覆盖不授执行或写权；批量沿原canonical/nofollow/锁，调度按单job恢复，已提交决定仅补历史，不建第二资产库。
# 模块用途: 合并项目、Owner和内置资产/规则，提供带CAS与持久化回滚的两阶段批量保存和晋升。
import base64
import json
import logging
import math
import os
import re
import stat
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import fields, replace
from hashlib import sha256
from heapq import nsmallest
from itertools import chain, islice
from pathlib import Path

from ..capability.skills import split_skill_frontmatter
from ..common import step_looks
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.json_io import _flock_shared_descriptor, _funlock_descriptor, locked_json_path
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    NoFollowPathError,
    _supports_dir_fd,
    list_names_beneath,
    open_directory_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
    write_text_atomic_beneath,
)
from ..common.process_spawn import spawn_run
from ..tooling.input_schema import clone_json_value
from . import (
    _FATAL_ASSET_READ_ERRORS,
    MAX_ASSET_BYTES,
    TRANSACTION_FILE,
    _open_readonly_lock_beneath,
    _verify_directory_beneath,
    asset_generation_marker,
    asset_root_lock,
    asset_root_read_gate,
    asset_root_reading,
    asset_writer_holds_generation,
    bounded_asset_locks,
    check_readonly_asset_lock,
    flock_shared_bounded,
    next_asset_revision,
    note_asset_root_changed,
    pass_asset_writer_turnstile,
    record_asset_load_error,
    safe_asset_id,
    sanitize_error_asset_id,
    skill_asset_id,
    workspace_asset_home,
)
from .descriptor import ASSET_KINDS, AssetDescriptor, clean_json

_BATCH_FILE = '.asset-batch.json'
_LOGGER = logging.getLogger(__name__)
# 根与集合的已提交列表共享同一有界驻留表。权限与文件系统访问每次单独核验。
_CATALOG_KINDS = ('script', 'workflow')
_CATALOG_HIDDEN_FIELDS = frozenset({'code', 'entrypoint_path', 'steps', 'body_markdown'})
# 资产目录对外显示一页最多容纳的行数。
_CATALOG_PAGE_ROWS = 256
# 资产清单分段读取或展示时单批最多处理的行数。
_ASSET_LIST_CHUNK_ROWS = 32
# 资产目录扫描每个切片最多处理的目录项数。
_CATALOG_SCAN_SLICE_ENTRIES = 256
_CATALOG_COLD_MAX_BYTES = MAX_ASSET_BYTES
# 手工更改叶文件可能不刷新集合目录，完整验证须定期重做。
_CATALOG_REVALIDATE_SECONDS = 5.0
_CATALOG_SNAPSHOTS: OrderedDict = OrderedDict()
_CATALOG_LOCK = threading.Lock()
# 只记录排队或正在构建的根，单个短生命周期后台读取器负责冷启动。
_CATALOG_REFRESH_PENDING = OrderedDict()
_CATALOG_REFRESH_WORKER = None
_BATCH_LIMIT = MAX_ASSET_BYTES * 16
_DESCRIPTOR_FIELDS = frozenset(item.name for item in fields(AssetDescriptor)) | {'schema_version'}
# 已提交集合的缓存上限。冷重建互斥锁表只保存持有者和等待者。
_LIST_CACHE_MAX_ENTRIES = 256
_LIST_CACHE_LOCK = threading.Lock()
# 列表 key -> [单飞锁, 持有与等待者引用数]；只在 _LIST_CACHE_LOCK 内读改。
_LIST_BUILD_LOCKS: dict = {}


# LLM: 所有叶均经原nofollow且有界读取，缺失与损坏分别处理，不创建目录。
# 函数用途: 取得受信资产根内的一份文本或JSON对象。
def _text(root, parts, *, limit=MAX_ASSET_BYTES):
    raw = read_bytes_beneath(root, parts, max_bytes=limit)
    return None if raw is None else raw.decode('utf-8')


# LLM: JSON结构不宽松修复，不让损坏资产变成空集合或触发低优先级回退。
# 函数用途: 安全读取可缺失的JSON对象。
def _object(root, parts):
    text = _text(root, parts)
    value = json.loads(text) if text is not None else None
    if value is not None and not isinstance(value, dict):
        raise ValueError('资产元数据必须是JSON对象')
    return value


# LLM: 附件与undo保持原始字节；UTF8仍用原文本格式，二进制只在传输和undo内以显式base64包装，不建旁路副本。
# 函数用途: 冻结一个资产叶并生成可JSON保存的无损内容。
def _file_content(root, parts):
    raw = read_bytes_beneath(root, parts, max_bytes=MAX_ASSET_BYTES)
    if raw is None:
        return None
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return {'data_base64': base64.b64encode(raw).decode('ascii')}


# LLM: 二进制包装仅允许一个明确字段，先限编码体积再严格解码；不接受路径或可执行对象。
# 函数用途: 校验草稿资源或恢复记录的文本/二进制内容。
def _content_bytes(content):
    if content is None:
        return None
    if isinstance(content, str):
        return content.encode('utf-8')
    if (not isinstance(content, dict) or set(content) != {'data_base64'}
            or not isinstance(content['data_base64'], str) or len(content['data_base64']) > MAX_ASSET_BYTES * 2):
        raise ValueError('资产内容必须是文本或data_base64对象')
    return base64.b64decode(content['data_base64'], validate=True)


# LLM: 只打开已有锁，读取前后比同名inode；无锁期间出生锁亦失败关闭，绝不创建或收紧权限。
# 函数用途: 为冷读取得根事务锁或技能/监控的既有锁。
@contextmanager
def _read_lock(root, parts):
    root_lock = tuple(parts) == ('.asset-batch.lock',)
    with asset_root_read_gate(root) if root_lock else nullcontext():
        if root_lock:
            # 根共享锁前先穿写者闸门：已有写者排队时新读者在此等待，存量读者读完即放行写者。
            pass_asset_writer_turnstile(root)
        with _read_lock_file(root, parts, root_lock):
            yield


# LLM: 进程内读者闸与写者闸门之后才取文件锁；锁身份前后各核一次，退出总回收描述符。
# 函数用途: 取一个资产锁文件的共享锁并在持锁期间标记本线程正在读该根。
@contextmanager
def _read_lock_file(root, parts, root_lock):
    descriptor = None
    try:
        descriptor = _open_readonly_lock_beneath(root, parts)
    except FileNotFoundError:
        pass
    try:
        if descriptor is not None and root_lock:
            flock_shared_bounded(descriptor)
        elif descriptor is not None:
            _flock_shared_descriptor(descriptor)
        check_readonly_asset_lock(root, parts, descriptor)
        try:
            with asset_root_reading(root) if root_lock else nullcontext():
                yield
        finally:
            check_readonly_asset_lock(root, parts, descriptor)
    finally:
        if descriptor is not None:
            _funlock_descriptor(descriptor)
            os.close(descriptor)


# LLM: 内部视图不运行Store构造器，避免mkdir；领域解码与已有Store相同，所有写口保持禁止。
# 函数用途: 为明确来源构造无IO的脚本或工作流只读视图。
def _store_view(root, kind):
    from .script_store import ScriptStore
    from .workflow_store import _LegacyView

    cls = ScriptStore if kind == 'script' else _LegacyView
    view = object.__new__(cls)
    view.owner_home, view.collection, view.filename = root, kind + 's', kind + '.json'
    view._read_only, view.is_admin, view._global_roots, view.workspace_root = True, False, (), None
    return view


# LLM: 脚本/工作流复用原Store严格解码及集合锁（只读视图只开已有锁、拒绝未提交批量）。
# 函数用途: 从一个根读出脚本或工作流的原始记录行。
def _store_records(root, kind, *, requested=None, excluded=()):
    view = _store_view(root, kind)
    with view._locked():
        values = ({requested: view._get(requested)} if requested is not None else view._local_records(excluded))
        return [value for value in values.values() if value is not None]


# 函数用途: 把一行资产记录脱敏为目录行：去掉代码、入口、步骤与正文，其余字段走统一脱敏口。
def _catalog_row(row):
    return clean_json({key: value for key, value in row.items() if key not in _CATALOG_HIDDEN_FIELDS})


class _CatalogRows(tuple):
    # 函数用途: 内部只读快照按字段共用重复值，展示和完整列表对外逐行深拷贝。
    def __new__(cls, rows):
        samples = {}

        # 函数用途: 每列只与首个同型字符串或空容器比较，不索引任意正文。
        def shared(key, value):
            if type(value) is str or (type(value) in (list, dict) and not value):
                first = samples.setdefault((key, type(value)), value)
                if first == value:
                    return first
            return value

        return super().__new__(cls, ({key: shared(key, value) for key, value in row.items()} for row in rows))

    def __init__(self, rows):
        self._display = {}
        # 只随本页保存读前的来源戳，不另存正文、任务或文件句柄。
        self.names = None
        self.revision = None
        self.sources = {}
        self.failed = frozenset()

    def display_row(self, index):
        # 只投影遮蔽后选中的一页。并发首读可分别计算，换代时随原快照释放。
        row = self._display.get(index)
        if row is None:
            row = _catalog_row(self[index])
            self._display[index] = row
        return clone_json_value(row)


def _directory_stamp(root, parts):
    try:
        # 没有的文件夹看一眼就够了；有的再证明整条路上没有链接
        info = os.lstat(os.path.join(root, *parts))
        _verify_directory_beneath(root, parts)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise NoFollowPathError('资产目录已更换或不可访问')
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _generation_stamp(root, identity, source, *, dir_fd=None):
    if identity is None:
        return None, None, None
    return identity, source, asset_generation_marker(root, dir_fd=dir_fd)


def _display_stamp(root, identity, source, *, dir_fd=None):
    # 没有展示来源就没有待比较的完整戳；有来源时仍走与严格读相同的完整复核。
    if source is None:
        return None
    return _generation_stamp(root, identity, source, dir_fd=dir_fd)


def _catalog_stamp(root, kind, make_stamp=_generation_stamp):
    """在同一已核验根下观察集合，求代次戳时仍使用原目录句柄。"""
    if not _supports_dir_fd():
        root_stamp = _directory_stamp(root, ())
        if root_stamp is None:
            return make_stamp(root, None, None)
        _assert_no_pending_batch(root)
        return make_stamp(root, root_stamp[:2], _directory_stamp(root, (kind + 's',)))
    try:
        parent = open_directory_beneath(root, ())
    except FileNotFoundError:
        return make_stamp(root, None, None)
    try:
        info = os.fstat(parent)
        _assert_no_pending_batch(root, dir_fd=parent)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            collection = os.open(kind + 's', flags, dir_fd=parent)
        except FileNotFoundError:
            stamp = None
        else:
            try:
                observed = os.fstat(collection)
                stamp = observed.st_dev, observed.st_ino, observed.st_mtime_ns, observed.st_ctime_ns
            finally:
                os.close(collection)
        return make_stamp(root, (info.st_dev, info.st_ino), stamp, dir_fd=parent)
    finally:
        os.close(parent)


def _assert_no_pending_batch(root, *, dir_fd=None):
    target = root / _BATCH_FILE if dir_fd is None else _BATCH_FILE
    try:
        os.stat(target, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise AssetCatalogPending()


def _monitor_catalog_stamp(root, make_stamp=_generation_stamp):
    root_stamp = _directory_stamp(root, ())
    if root_stamp is None:
        return make_stamp(root, None, None)
    _assert_no_pending_batch(root)
    directories = _directory_stamp(root, ('data', 'monitors'))
    files = []
    for parts in (('data', 'scheduler', 'store.json'), ('data', 'business_v13', 'monitor_rules.json')):
        try:
            info = os.lstat(os.path.join(root, *parts))
            _verify_directory_beneath(root, parts[:-1])
        except FileNotFoundError:
            files.append(None)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise NoFollowPathError('监控目录来源不是单链接普通文件')
        files.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size))
    signature = (directories, *files) if directories is not None or any(files) else None
    return make_stamp(root, root_stamp[:2], signature)


def _catalog_entry(root, kind):
    with _CATALOG_LOCK:
        return _CATALOG_SNAPSHOTS.get((root, kind))


def _catalog_is_current(root, entry, stamp, *, kind):
    if entry is None or time.monotonic() - entry[2] >= _CATALOG_REVALIDATE_SECONDS:
        return False
    saved = entry[0]
    if saved == stamp:
        return True
    if kind == 'monitor':
        return False  # 监控 badge 也依赖独立的调度器定义和绑定签名。
    # 写者仍在根锁内时允许同一实际目录的旧已提交视图，避免所有读者挤入冷构建。
    return (saved[0] == stamp[0] and saved[1] is not None and stamp[1] is not None
            and saved[1][:2] == stamp[1][:2] and asset_writer_holds_generation(root, saved[2]))


def _committed_catalog_rows(root, kind, stamp, *, allow_stale=False):
    if stamp[1] is None:
        return ()
    entry = _catalog_entry(root, kind)
    if _catalog_is_current(root, entry, stamp, kind=kind):
        return entry[1]
    _request_catalog_refresh(root, kind)
    if entry is not None:
        if allow_stale:
            return entry[1]
        raise AssetCatalogStale()
    raise AssetCatalogInitializing()


# LLM: RF-W5（20-TUI P1-6 根因）：提示词展示读不能随 5 秒复核窗口抖动。已有提交条目但未通过当前核验（超龄、来源戳变化）
#   或批量事务未提交时，返回最后一次已提交的行并照常请求后台刷新；完全没有条目才算冷态（抛 AssetCatalogInitializing）。
#   只给展示用；脚本/工作流工具执行仍走 catalog_assets 的严格 AssetCatalogStale/Pending 语义。
# 函数用途: 读一个来源根的已提交目录行，供展示面使用，不因复核超龄而丢行。
def _committed_display_rows(root, kind, stamp_reader):
    if step_looks.entry(root) is None:
        return ()
    try:
        # 一句话里提示词的几个段落各要一次同样的目录行，来源目录只看一遍。
        stamp = step_looks.once(("asset view", str(root), kind), lambda: stamp_reader(root, _display_stamp))
    except AssetCatalogPending:
        entry = _catalog_entry(root, kind)
        if entry is not None:
            return entry[1]
        if kind != 'monitor' and _directory_stamp(root, (kind + 's',)) is None:
            return ()  # 与无待提交批量时同口径：集合目录不存在，已提交真相就是空，不算冷态。
        raise AssetCatalogInitializing() from None
    if stamp is None:
        return ()
    return _committed_catalog_rows(root, kind, stamp, allow_stale=True)


def committed_monitor_badges(root, *, allow_stale=False):
    if allow_stale:
        rows = _committed_display_rows(root, 'monitor', _monitor_catalog_stamp)
    else:
        rows = _committed_catalog_rows(root, 'monitor', _monitor_catalog_stamp(root))
    return [rows.display_row(i) for i in range(min(len(rows), _CATALOG_PAGE_ROWS))]


def _remember_catalog(root, kind, stamp, rows, *, verified_at=None, complete=True):
    key = root, kind
    if not isinstance(rows, _CatalogRows):
        rows = _CatalogRows(rows)
    if verified_at is None and complete and not rows and kind != 'monitor' and _stays_empty(root, kind, stamp):
        verified_at = math.inf
    with _CATALOG_LOCK:
        existing = _CATALOG_SNAPSHOTS.get(key)
        if (not complete and existing is not None and existing[3] and existing[0] == stamp
                and time.monotonic() - existing[2] < _CATALOG_REVALIDATE_SECONDS):
            return
        _CATALOG_SNAPSHOTS[key] = (stamp, rows, time.monotonic() if verified_at is None else verified_at, complete)
        _CATALOG_SNAPSHOTS.move_to_end(key)
        while len(_CATALOG_SNAPSHOTS) > _LIST_CACHE_MAX_ENTRIES:
            _CATALOG_SNAPSHOTS.popitem(last=False)


def publish_asset_catalog(root, previous_marker, changes):
    # 已持根写锁。只重读变动 ID，整集合标记才允许失效后由读口重建。
    root = Path(root).absolute()
    for kind in _CATALOG_KINDS:
        try:
            stamp = _catalog_stamp(root, kind)
            entry = _catalog_entry(root, kind)
            modified = changes.get(kind + 's', ())
            if None in changes or modified is None:
                continue
            verified_at = None
            if entry is not None and entry[3] and entry[0][-1] == previous_marker and entry[0][0] == stamp[0]:
                verified_at = min(entry[2], time.monotonic())
                rows = {row['id']: row for row in entry[1]}
                if not modified and entry[0][1] != stamp[1]:
                    continue
            elif stamp[1] is None or modified and _collection_contains_only(root, kind, modified):
                rows = {}
            else:
                continue
            if modified:
                view = _store_view(root, kind)
                with view._locked():
                    for asset_id in modified:
                        value = view._list_entry(asset_id)
                        if value is None:
                            rows.pop(asset_id, None)
                        else:
                            rows[asset_id] = value
            published = _CatalogRows(rows[key] for key in sorted(rows))
            if verified_at is not None:
                prior = entry[1]
                published.sources = {key: source for key, source in prior.sources.items() if key not in modified}
                if stamp[1] == entry[0][1]:
                    published.names = prior.names
            _remember_catalog(root, kind, stamp, published, verified_at=verified_at)
        except (OSError, ValueError, TypeError) as exc:
            _LOGGER.warning('ASSET_CATALOG_PUBLISH_FAILED kind=%s error=%s; canonical commit is retained', kind,
                            type(exc).__name__)


# LLM: 定时重看是怕有人就地改了叶文件；一样都没有的集合没有叶文件可改，往里放任何一样都会动这个文件夹自己的时间。
# 函数用途: 这个集合是不是空的，而且以后只凭它的戳就能认出不再是空的。
def _stays_empty(root, kind, stamp):
    return (stamp[1] is not None and cache_entry_trustworthy(max(stamp[1][2:]))
            and _collection_contains_only(root, kind, ()))


def _collection_contains_only(root, kind, ids):
    # 冷写至多扫过这次提交涉及的 ID，遇到任何其它条目就交给冷读初始化。
    directory = _verify_directory_beneath(root, (kind + 's',))
    with os.scandir(directory) as entries:
        return all(entry.name == '.assets.lock' or entry.name in ids for entry in entries)


# LLM: 来源事实由遍历根决定，覆盖任何正文伪造的作用域；scope_layer全局与source_scope内置分别展示。
# 函数用途: 给一份独立资产字典标记实际来源。
def _project(record, layer, workspace):
    return {**record, 'scope_layer': 'global' if layer == 'builtin' else layer,
            'source_scope': layer, 'workspace_root': str(workspace) if layer == 'workspace' else ''}


# LLM: 技能路径来自已发现目录，不用asset_id猜路径；正文/扩展复用现有codec，额外元数据仅展示。
# 函数用途: 读取一个已发现技能并保留CAS与晋升出处。
def _skill_record(path, *, include_body, source='owner'):
    from .skill_adapter import _catalog_descriptor, _sidecar

    record = _catalog_descriptor(path, source, '', include_body)
    sidecar = _sidecar(path.parent)
    record['metadata'] = {**sidecar.get('metadata', {}), **record['metadata']}
    record['revision'] = sidecar.get('revision', 0)
    AssetDescriptor.from_dict({key: value for key, value in record.items() if key in _DESCRIPTOR_FIELDS})
    return record


# LLM: 监控仍读canonical data/monitors绑定和Scheduler事实；workspace仅为模板，不注册或启动定时任务。
# 函数用途: 取得监控模板或Owner监控的描述符，保留版本及出处。
def _monitor_record(root, identifier, layer):
    from .monitor_adapter import _jobs, get_monitor_descriptor

    parts = ('monitors', identifier + '.json') if layer == 'workspace' else ('data', 'monitors', identifier + '.json')
    binding = _object(root, parts)
    if layer == 'workspace':
        if binding is None:
            return None
        descriptor = AssetDescriptor.from_dict({key: value for key, value in binding.items() if key in _DESCRIPTOR_FIELDS})
        if descriptor.id != identifier or descriptor.kind != 'monitor':
            raise ValueError('监控模板身份不匹配')
        return descriptor.to_dict() | {'schedule_spec': binding.get('schedule_spec', {})}
    job = next((row for row in _jobs(root) if row.get('job_id') == identifier), None)
    if job is not None and job.get('status') == 'deleted':
        return None
    try:
        record = get_monitor_descriptor(root, identifier, job)
    except FileNotFoundError:
        return None
    if binding:
        record['revision'] = binding.get('revision', 0)
        record['metadata'] = {**binding.get('metadata', {}), **record['metadata']}
    return record


# LLM: 覆盖只投影调用方授权的根，冷读不建.agent、锁或Owner；快照授权由调用方另行传给原Skill服务。
# 类用途: 提供四类资产与规则的workspace > owner > builtin只读发现入口。
class WorkspaceAssetOverlay:
    # LLM: 不resolve内部链接、不创建根；builtin_roots是资产家目录序列，不是权限或自动共享来源。
    # 函数用途: 绑定项目、Owner和显式内置资产根。
    def __init__(self, workspace_root=None, *, owner_home=None, builtin_roots=()):
        self.workspace_root = Path(workspace_root).absolute() if workspace_root is not None else None
        self.owner_home = Path(owner_home).absolute() if owner_home is not None else None
        self.builtin_roots = tuple(Path(root).absolute() for root in builtin_roots)

    # LLM: 项目.agent逐段核验；来源顺序唯一，不从描述符source_scope或metadata恢复路径。once_per_step 只给提示词展示用。
    # 函数用途: 枚举当前视图的准确根与优先级。
    def _layers(self, *, once_per_step=False):
        if self.workspace_root is not None:
            yield (step_looks.once(('asset home', str(self.workspace_root)), lambda: workspace_asset_home(self.workspace_root))
                   if once_per_step else workspace_asset_home(self.workspace_root)), 'workspace'
        if self.owner_home is not None:
            yield self.owner_home, 'owner'
        for root in self.builtin_roots:
            yield root, 'builtin'

    # LLM: 根既有锁包住本来源读取，未提交批量不隐式修复；损坏高优先级资产明确失败，不执行正文。
    # 函数用途: 依准确kind/id取得一份有效资产详情，缺失返回None。
    def get_asset(self, asset_kind, asset_id):
        if asset_kind not in ASSET_KINDS:
            raise ValueError('未知资产kind')
        safe_asset_id(asset_id)
        for root, layer in self._layers():
            with _read_lock(root, ('.asset-batch.lock',)):
                self._check_batch(root)
                records = self._records(root, layer, asset_kind, requested=asset_id)
                if records:
                    return _project(records[0], layer, self.workspace_root)
        return None

    def list_assets(self, asset_kind=None, *, errors=None):
        """列出允许来源中的资产，保留完整列表描述符与固定遮蔽顺序；单条坏项按ID隔离记错。"""
        if asset_kind is not None and asset_kind not in ASSET_KINDS:
            raise ValueError('未知资产kind')
        if asset_kind is not None and asset_kind not in _CATALOG_KINDS:
            return self._list_other_assets(asset_kind) if errors is None else self._list_other_assets(asset_kind, errors=errors)
        layers = tuple(self._layers())
        if asset_kind is not None:
            return self._merged_catalog(layers, asset_kind) if errors is None else self._merged_catalog(layers, asset_kind, errors=errors)
        for _attempt in range(2):
            attempt_errors = [] if errors is not None else None
            initial = tuple(asset_generation_marker(root) for root, _layer in layers)
            rows = [row for kind in ('script',) for row in (
                self._merged_catalog(layers, kind)
                if attempt_errors is None else self._merged_catalog(layers, kind, errors=attempt_errors))]
            found = {}
            claimed = {'skill': set(), 'monitor': set()}
            for root, layer in layers:
                for kind in ('skill', 'monitor'):
                    layer_failed = set()
                    records = (self._records(root, layer, kind, excluded=claimed[kind])
                               if attempt_errors is None else
                               self._records(root, layer, kind, excluded=claimed[kind],
                                             errors=attempt_errors, failed_ids=layer_failed))
                    for row in records:
                        found.setdefault((kind, row['id']), _project(row, layer, self.workspace_root))
                        claimed[kind].add(row['id'])
                    claimed[kind].update(layer_failed)
            if initial == tuple(asset_generation_marker(root) for root, _layer in layers):
                if errors is not None and attempt_errors:
                    errors.extend(attempt_errors)
                return sorted([*rows, *found.values()], key=lambda row: (row['kind'], row['id']))
        raise AssetCatalogChanged()

    def _layer_catalog(self, root, kind, excluded, *, errors=None, failed_ids=None, layer=''):
        stamp = _catalog_stamp(root, kind)
        if stamp[1] is None:
            return ()
        entry = _catalog_entry(root, kind)
        if entry is not None and entry[3] and _catalog_is_current(root, entry, stamp, kind=kind):
            return entry[1]
        with _list_build_lock((root, kind)):
            stamp = _catalog_stamp(root, kind)
            if stamp[1] is None:
                return ()
            entry = _catalog_entry(root, kind)
            if entry is not None and entry[3] and _catalog_is_current(root, entry, stamp, kind=kind):
                return entry[1]
            layer_errors = [] if errors is not None else None
            layer_failed = set()
            rows, observed = (
                _load_complete_catalog(root, kind, excluded)
                if layer_errors is None else
                _load_complete_catalog(root, kind, excluded, errors=layer_errors, failed_ids=layer_failed)
            )
            if not excluded and not layer_errors and not layer_failed and _catalog_stamp(root, kind) == observed:
                _remember_catalog(root, kind, observed, rows)
            if errors is not None and layer_errors:
                errors.extend({**item, 'source': layer} if layer else item for item in layer_errors)
            if failed_ids is not None:
                failed_ids.update(layer_failed)
            return rows

    def _merged_catalog(self, layers, kind, *, errors=None):
        found = {}
        claimed = set()
        for root, layer in layers:
            layer_failed = set()
            rows = (self._layer_catalog(root, kind, claimed)
                    if errors is None else
                    self._layer_catalog(root, kind, claimed, errors=errors, failed_ids=layer_failed, layer=layer))
            for row in rows:
                if row['id'] not in claimed:
                    found[row['id']] = _project(clone_json_value(row), layer, self.workspace_root)
                    claimed.add(row['id'])
            claimed.update(layer_failed)
        return [found[identifier] for identifier in sorted(found)]

    def _list_other_assets(self, kind, *, errors=None):
        found = {}
        claimed = set()
        for root, layer in self._layers():
            with _read_lock(root, ('.asset-batch.lock',)):
                self._check_batch(root)
                layer_failed = set()
                records = (self._records(root, layer, kind, excluded=claimed)
                           if errors is None else
                           self._records(root, layer, kind, excluded=claimed, errors=errors, failed_ids=layer_failed))
                for row in records:
                    found.setdefault(row['id'], _project(row, layer, self.workspace_root))
                    claimed.add(row['id'])
                claimed.update(layer_failed)
        return [found[identifier] for identifier in sorted(found)]

    # LLM: 此入口绝不把读取变成恢复写；协调记录不是第二套canonical资产存储。
    # 函数用途: 拒绝进程中断留下的未提交批量。
    def _check_batch(self, root):
        if _text(root, (_BATCH_FILE,), limit=_BATCH_LIMIT) is not None:
            raise ValueError('资产批量事务未提交，请显式写操作恢复')

    # LLM: 脚本/工作流复用原Store严格解码及集合锁，skill/monitor复用原适配器和格式。
    # 函数用途: 从一个准确来源枚举资产，不返回被遮蔽的ID。
    def _records(self, root, layer, kind, *, requested=None, excluded=(), errors=None, failed_ids=None):
        if kind in {'script', 'workflow'}:
            return _store_records(root, kind, requested=requested, excluded=excluded)
        if errors is None and failed_ids is None:
            return _other_records(root, layer, kind, requested, excluded)
        return _other_records(root, layer, kind, requested, excluded, errors=errors, failed_ids=failed_ids)

    def catalog_assets(self, asset_kind):
        """只读取一页已提交脱敏目录，冷态由独立有界后台读者初始化。"""
        return self._catalog_page(asset_kind, allow_stale=False)[0]

    # LLM: RF-W5 展示视图：与 catalog_assets 同一来源层与遮蔽顺序，但已提交条目超龄/待批量时沿用最后提交行；
    #   某一层完全没有条目（冷态）时跳过该层并把 complete 置 False，由调用方决定占位。只读，不构造可写 Store。
    # 函数用途: 返回 (目录行, 是否所有来源层都已有提交条目)。
    def committed_catalog_view(self, asset_kind):
        return self._catalog_page(asset_kind, allow_stale=True)

    def _catalog_page(self, asset_kind, *, allow_stale):
        if asset_kind not in _CATALOG_KINDS:
            raise ValueError('未知资产kind')
        found = {}
        failed = set()
        complete = True
        for root, layer in self._layers(once_per_step=allow_stale):
            if allow_stale:
                try:
                    rows = _committed_display_rows(
                        root, asset_kind, lambda path, make_stamp: _catalog_stamp(path, asset_kind, make_stamp))
                except AssetCatalogInitializing:
                    complete = False
                    continue
            else:
                rows = _committed_catalog_rows(root, asset_kind, _catalog_stamp(root, asset_kind))
            for i, row in enumerate(rows[:_CATALOG_PAGE_ROWS]):
                if row['id'] not in found and row['id'] not in failed:
                    found[row['id']] = rows, i, layer
            if isinstance(rows, _CatalogRows):
                failed.update(rows.failed)
            if len(found) > _CATALOG_PAGE_ROWS:
                found = {key: found[key] for key in sorted(found)[:_CATALOG_PAGE_ROWS]}
        page = []
        for key in sorted(found):
            rows, index, layer = found[key]
            page.append(_project(rows.display_row(index), layer, self.workspace_root))
        return page, complete

    # LLM: 规则合并按低到高顺序保留全部正文，项目根AGENTS及.agent/AGENTS均参与；正文不是文件权限。
    # 函数用途: 返回规则来源、有界正文与路径，供会话人格快照入口显式使用。
    def list_agents(self):
        sources = [(root, ('AGENTS.md',), 'builtin') for root in reversed(self.builtin_roots)]
        if self.owner_home is not None:
            sources.append((self.owner_home, ('AGENTS.md',), 'owner'))
        if self.workspace_root is not None:
            sources.extend((self.workspace_root, parts, 'workspace') for parts in
                           (('AGENTS.md',), ('.agent', 'AGENTS.md')))
        return [{'source_scope': layer, 'scope_layer': 'global' if layer == 'builtin' else layer,
                 'workspace_root': str(self.workspace_root) if layer == 'workspace' else '',
                 'path': str(root.joinpath(*parts)), 'content': text}
                for root, parts, layer in sources if (text := _text(root, parts)) is not None]


# 类用途: 出锁解码时读到锁内快照之外的文件，须回到锁内实读。
class _SnapshotMiss(LookupError):
    pass


class AssetCatalogInitializing(LookupError):
    code = 'ASSET_CATALOG_INITIALIZING'
    reason = '当前提交的资产目录尚未建立'

    def __init__(self):
        super().__init__(f'{self.code}: {self.reason}，读取没有写入；可重试或使用相应资产工具显式查询')


class AssetCatalogStale(AssetCatalogInitializing):
    code = 'ASSET_CATALOG_STALE'
    reason = '旧资产目录未通过当前来源或提交代核验'


class AssetCatalogPending(ValueError):
    def __init__(self):
        super().__init__('ASSET_BATCH_PENDING: 资产批量事务未提交，读取没有写入；请查询原操作回执')


class AssetCatalogChanged(BlockingIOError):
    def __init__(self):
        super().__init__('ASSET_CATALOG_CHANGED: 完整目录读取期间发生提交，读取没有写入；请重试查询')


def _request_catalog_refresh(root, kind):
    global _CATALOG_REFRESH_WORKER

    key = root, kind
    worker = None
    with _CATALOG_LOCK:
        if key in _CATALOG_REFRESH_PENDING or len(_CATALOG_REFRESH_PENDING) >= _LIST_CACHE_MAX_ENTRIES:
            return
        _CATALOG_REFRESH_PENDING[key] = None
        if _CATALOG_REFRESH_WORKER is None:
            worker = _CATALOG_REFRESH_WORKER = threading.Thread(
                target=_refresh_catalogs, name='asset-catalog-refresh', daemon=True)
    if worker is not None:
        # Thread.start 会等待线程完成启动，不能占住热目录共用的内存锁。
        try:
            worker.start()
        except RuntimeError as exc:
            with _CATALOG_LOCK:
                _CATALOG_REFRESH_PENDING.clear()
                _CATALOG_REFRESH_WORKER = None
            _LOGGER.warning('ASSET_CATALOG_REFRESH_START_FAILED kind=%s reason=%s', kind, type(exc).__name__)


def _refresh_catalogs():
    global _CATALOG_REFRESH_WORKER

    try:
        _drain_catalog_refreshes()
    finally:
        suspended = ()
        with _CATALOG_LOCK:
            # 正常退场已原子交还 worker 引用。意外退出只回收属于当前线程的工作。
            if _CATALOG_REFRESH_WORKER is threading.current_thread():
                suspended = tuple(work for work in _CATALOG_REFRESH_PENDING.values() if work is not None)
                _CATALOG_REFRESH_PENDING.clear()
                _CATALOG_REFRESH_WORKER = None
        for work in suspended:
            work.close()


# 函数用途: 核验后仍是同一页时只更新核验时间，不重复打开集合或覆盖并发提交。
def _renew_catalog(key, rows, observed):
    with _CATALOG_LOCK:
        entry = _CATALOG_SNAPSHOTS.get(key)
        if entry is None or entry[1] is not rows or entry[0] != observed:
            return False
        _CATALOG_SNAPSHOTS[key] = observed, rows, time.monotonic(), entry[3]
        _CATALOG_SNAPSHOTS.move_to_end(key)
        return True


def _drain_catalog_refreshes():
    global _CATALOG_REFRESH_WORKER

    # measured: 12-25 两类用户 200 和 2000 项的稳定集合均只核验一次；原循环轮转各根的分片，失败即出队。
    while True:
        with _CATALOG_LOCK:
            if not _CATALOG_REFRESH_PENDING:
                _CATALOG_REFRESH_WORKER = None
                return
            key, work = next(iter(_CATALOG_REFRESH_PENDING.items()))
        root, kind = key
        if work is None:
            work = _read_background_catalog(root, kind)
        try:
            next(work)
        except StopIteration as done:
            rows, observed, complete = done.value
            try:
                if not _renew_catalog(key, rows, observed):
                    current = _monitor_catalog_stamp(root) if kind == 'monitor' else _catalog_stamp(root, kind)
                    if current == observed:
                        _remember_catalog(root, kind, observed, rows, complete=complete)
            except (OSError, ValueError) as exc:
                _LOGGER.debug('ASSET_CATALOG_INITIALIZING kind=%s reason=%s', kind, type(exc).__name__)
        except (OSError, ValueError, TypeError, AssetCatalogInitializing, _SnapshotMiss) as exc:
            _LOGGER.debug('ASSET_CATALOG_INITIALIZING kind=%s reason=%s', kind, type(exc).__name__)
        else:
            with _CATALOG_LOCK:
                _CATALOG_REFRESH_PENDING[key] = work
                _CATALOG_REFRESH_PENDING.move_to_end(key)
            continue
        with _CATALOG_LOCK:
            del _CATALOG_REFRESH_PENDING[key]


class _CapturedReadError:
    __slots__ = ('error',)

    def __init__(self, error):
        self.error = error


def _capture_store_texts(view, names, *, read, tolerate_errors=False):
    if not tolerate_errors:
        return {(name, filename): read(name, filename)
                for name in names for filename in (TRANSACTION_FILE, view.filename)}
    captured = {}
    for name in names:
        for filename in (TRANSACTION_FILE, view.filename):
            try:
                captured[(name, filename)] = read(name, filename)
            except (*_FATAL_ASSET_READ_ERRORS, AssetCatalogInitializing):
                raise
            except (OSError, ValueError) as exc:
                captured[(name, filename)] = _CapturedReadError(exc)
    return captured


# 函数用途: 戳在观察时就要可信，刚改过的文件下一次仍需实读。
def _settled_at(started, timestamps):
    return cache_entry_trustworthy(max(timestamps) + time.time_ns() - started)


# 函数用途: 原地写不改变目录时间，展示页还要看元数据本身；链接不参与复用。
def _catalog_leaf(path):
    try:
        info = os.lstat(path)
    # absent: 绑定或描述文件尚不存在，出现后会得到实际文件戳
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise NoFollowPathError('资产目录来源不是单链接普通文件')
    return cache_stat_signature(info)


# 函数用途: 文件戳只有整数和缺失标记，按完整元组取摘要，避免每页长驻数千个整数对象。
def _stamp_digest(signature):
    return sha256(repr(signature).encode('ascii')).digest() if signature is not None else None


# 函数用途: 子目录戳证明上次读到的事务文件仍缺席，元数据戳识别文件内容变化。
def _store_source(view, name):
    directory = view.owner_home / view.collection / name
    started = time.time_ns()
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or (os.name == 'nt' and directory.is_junction()):
        raise NoFollowPathError('资产条目不是普通目录')
    folder = cache_stat_signature(info)
    leaf = _catalog_leaf(directory / view.filename)
    if _settled_at(started, folder[3:] + (leaf[3:] if leaf else ())):
        return _stamp_digest((folder, leaf)), leaf[2] if leaf is not None else None
    return None


# 函数用途: 只在同一个实际根内复用上次结果，集合变化时重新选出首页。
def _previous_page(root, kind, observed):
    entry = _catalog_entry(root, kind)
    if entry is None or entry[0][0] != observed[0]:
        return _CatalogRows(()), None
    # 有命中时不再为每批取锁，仍须拒绝锁文件被换成链接。
    _catalog_leaf(root / '.asset-batch.lock')
    if kind != 'monitor':
        _catalog_leaf(root / (kind + 's') / '.assets.lock')
    rows = entry[1]
    return rows, rows.names if entry[0][1] == observed[1] else None


# 函数用途: 绑定只覆盖监控子树，调度定义与批量锁仍随原来源戳逐次核验。
def _catalog_revision(root, directory, observed, prior):
    from ..capability.skill_learning_versions import managed_tree_revision

    revision = managed_tree_revision(root, directory, register=not prior and prior.names is None)
    return (observed, revision) if revision is not None else None


# 函数用途: 按原名单顺序发布一页，损坏的高层记录仍遮蔽低层同名项，不充当完整列表。
def _background_page(names, records, sources, errors, settled, revision):
    rows = _CatalogRows(records[name] for name in names[:_CATALOG_PAGE_ROWS] if name in records)
    rows.names = tuple(names[:_CATALOG_PAGE_ROWS + 1]) if settled else None
    rows.sources = sources
    # 保留读前代次。读到一半再写入只会使下一次失配，不能把新代次贴到旧行上。
    if settled and not errors and all(source is not None for source in sources.values()):
        rows.revision = revision
    rows.failed = frozenset(error['id'] for error in errors)
    for error in errors:
        _LOGGER.warning('ASSET_CATALOG_RECORD_INVALID kind=%s id=%s error=%s',
                        error['kind'], error['id'], error['error_type'])
    return rows


# 函数用途: 只记任务定义的摘要，公共调度文件换代时仅重算其中变动的任务。
def _monitor_source(directory, identifier, job):
    started = time.time_ns()
    binding = _catalog_leaf(directory / (identifier + '.json')) if directory is not None else None
    if binding and not _settled_at(started, binding[3:]):
        return None
    return _stamp_digest(binding), sha256(json.dumps(job).encode()).digest() if job is not None else None


# 函数用途: 监控名单由两份共享定义和绑定目录决定；原地修改只需重读受影响的绑定。
def _read_background_monitors(root):
    from .monitor_adapter import _monitor_badge, _monitor_identifiers, _monitor_inventory

    started = time.time_ns()
    observed = _monitor_catalog_stamp(root)
    if observed[1] is None:
        return (), observed, True
    prior, names = _previous_page(root, 'monitor', observed)
    directory = root / 'data' / 'monitors' if observed[1][0] is not None else None
    settled = all(_settled_at(started, part[2:4]) for part in observed[1] if part is not None)
    revision = _catalog_revision(root, directory, observed, prior) if directory is not None else None
    if names is not None and settled and not prior.failed and revision == prior.revision:
        if revision is not None:
            return prior, observed, len(names) <= _CATALOG_PAGE_ROWS
        # 没有绑定的任务只依赖已核过的目录和共享文件，不逐个试打开。
        for name in names[:_CATALOG_PAGE_ROWS]:
            old = prior.sources.get(name)
            if old is None or (old[0] is not None and _stamp_digest(_catalog_leaf(directory / (name + '.json'))) != old[0]):
                break
        else:
            return prior, observed, len(names) <= _CATALOG_PAGE_ROWS
    errors = []
    with bounded_asset_locks(time.monotonic() + 0.02), _read_lock(root, ('.asset-batch.lock',)):
        if _monitor_catalog_stamp(root) != observed:
            raise AssetCatalogChanged()
        if any(observed[1][1:]):
            jobs, names = _monitor_inventory(root, errors=errors)
        else:
            jobs = {}
            if names is None:
                names = _monitor_identifiers(root, jobs, errors=errors)
    records = {row['id']: row for row in prior[:_CATALOG_PAGE_ROWS]}
    sources = {}
    for start in range(0, min(len(names), _CATALOG_PAGE_ROWS), _ASSET_LIST_CHUNK_ROWS):
        page = names[start:min(start + _ASSET_LIST_CHUNK_ROWS, _CATALOG_PAGE_ROWS)]
        changed = []
        for name in page:
            source = _monitor_source(directory, name, jobs.get(name))
            sources[name] = source
            if source is None or prior.sources.get(name) != source:
                changed.append(name)
        if changed:
            with bounded_asset_locks(time.monotonic() + 0.02), _read_lock(root, ('.asset-batch.lock',)):
                if _monitor_catalog_stamp(root) != observed:
                    raise AssetCatalogChanged()
                for name in changed:
                    try:
                        records[name] = _monitor_badge(root, name, jobs.get(name))
                    except _FATAL_ASSET_READ_ERRORS:
                        raise
                    except (OSError, ValueError, TypeError, KeyError) as exc:
                        records.pop(name, None)
                        sources.pop(name, None)
                        record_asset_load_error(errors, kind='monitor', asset_id=name, exc=exc)
        yield
    rows = _background_page(names, records, sources, errors, settled, revision)
    return rows, observed, len(names) <= _CATALOG_PAGE_ROWS and not errors


# 函数用途: 集合未换代沿用首页名单，逐项复用仍可信的已提交行，只有变动项进入读锁。
def _read_background_catalog(root, kind):
    if kind == 'monitor':
        return (yield from _read_background_monitors(root))
    view = _store_view(root, kind)
    remaining = _CATALOG_COLD_MAX_BYTES

    # 函数用途: 按本页剩余预算读取发生变化的元数据或事务文件。
    def read(name, filename):
        nonlocal remaining
        try:
            raw = read_bytes_beneath(root, (view.collection, name, filename), max_bytes=remaining)
        except ManagedFileReadLimitExceeded as exc:
            raise AssetCatalogInitializing() from exc
        if raw is None:
            return None
        remaining -= len(raw)
        return raw.decode('utf-8')

    started = time.time_ns()
    observed = _catalog_stamp(root, kind)
    if observed[1] is None:
        return (), observed, True
    prior, names = _previous_page(root, kind, observed)
    settled = _settled_at(started, observed[1][2:])
    revision = _catalog_revision(root, root / view.collection, observed, prior)
    same = names is not None and settled and revision == prior.revision
    if same and revision is not None and not prior.failed:
        return prior, observed, len(names) <= _CATALOG_PAGE_ROWS
    if names is None or not settled:
        # 扫 ID 从不持根锁。多留一个名字辨别是否还有后续页。
        names = []
        with os.scandir(_verify_directory_beneath(root, (view.collection,))) as entries:
            while page := list(islice(entries, _CATALOG_SCAN_SLICE_ENTRIES)):
                names = nsmallest(_CATALOG_PAGE_ROWS + 1, chain(names, (
                    safe_asset_id(entry.name) for entry in page if not entry.name.startswith('.'))))
                yield
    records = {row['id']: row for row in prior[:_CATALOG_PAGE_ROWS]}
    sources, errors = {}, []
    for start in range(0, min(len(names), _CATALOG_PAGE_ROWS), _ASSET_LIST_CHUNK_ROWS):
        page = names[start:min(start + _ASSET_LIST_CHUNK_ROWS, _CATALOG_PAGE_ROWS)]
        changed = []
        for name in page:
            source = _store_source(view, name)
            sources[name] = source
            if source is None or prior.sources.get(name) != source:
                changed.append(name)
                records.pop(name, None)
            elif source[1] is not None:
                remaining -= source[1]
                if remaining < 0:
                    raise AssetCatalogInitializing()
        if changed:
            same = False
            with bounded_asset_locks(time.monotonic() + 0.02), _read_lock(root, ('.asset-batch.lock',)):
                if _catalog_stamp(root, kind) != observed:
                    raise AssetCatalogChanged()
                with view._locked():
                    texts = _capture_store_texts(view, changed, read=read, tolerate_errors=True)
                    if any(texts[name, TRANSACTION_FILE] is not None for name in changed):
                        raise AssetCatalogPending()
            failed = set()
            for row in _decode_store_texts(root, kind, changed, texts, errors=errors, failed_ids=failed):
                records[row['id']] = row
            for name in failed:
                sources.pop(name, None)
        yield
    if same and not prior.failed and len(prior) <= _CATALOG_PAGE_ROWS:
        return prior, observed, len(names) <= _CATALOG_PAGE_ROWS
    rows = _background_page(names, records, sources, errors, settled, revision)
    return rows, observed, len(names) <= _CATALOG_PAGE_ROWS and not errors


def _load_complete_catalog(root, kind, excluded, *, errors=None, failed_ids=None):
    for _attempt in range(2):
        attempt_errors = [] if errors is not None else None
        attempt_failed = set()
        try:
            result = (
                _read_complete_catalog(root, kind, excluded)
                if attempt_errors is None else
                _read_complete_catalog(root, kind, excluded, errors=attempt_errors, failed_ids=attempt_failed)
            )
        except AssetCatalogChanged:
            continue
        if errors is not None and attempt_errors:
            errors.extend(attempt_errors)
        if failed_ids is not None:
            failed_ids.update(attempt_failed)
        return result
    raise AssetCatalogChanged()


def _read_complete_catalog(root, kind, excluded, *, errors=None, failed_ids=None):
    # 显式完整结果保留 ID 名单，原文只在固定的小批次内存活，批次间释放根锁。
    tolerate = errors is not None
    view = _store_view(root, kind)
    page, sources = [], {}

    # 函数用途: 完整列表也能为下次展示提供首页，排除过低层同名项的名单不能复用。
    def read(name, filename):
        if filename == TRANSACTION_FILE and not excluded and len(page) <= _CATALOG_PAGE_ROWS:
            page.append(name)
            if len(page) <= _CATALOG_PAGE_ROWS:
                sources[name] = _store_source(view, name)
        return view._text(name, filename)

    with _read_lock(root, ('.asset-batch.lock',)):
        started = time.time_ns()
        observed = _catalog_stamp(root, kind)
        settled = observed[1] is not None and _settled_at(started, observed[1][2:])
        with view._locked():
            raw_ids = (view._ids(excluded=excluded, errors=errors, failed_ids=failed_ids)
                       if tolerate else (name for name in view._ids() if name not in excluded))
            ids = iter(raw_ids)
            names = list(islice(ids, _ASSET_LIST_CHUNK_ROWS))
            texts = _capture_store_texts(view, names, read=read, tolerate_errors=tolerate)
    rows = []
    while names:
        batch_errors = [] if tolerate else None
        batch_failed = set()
        try:
            batch_rows = (_decode_store_texts(root, kind, names, texts, errors=batch_errors, failed_ids=batch_failed)
                          if tolerate else _decode_store_texts(root, kind, names, texts))
        except _SnapshotMiss:
            # 旧格式新增读取叶时也仅重读本批，保留原集合锁和校验。
            batch_errors = [] if tolerate else None
            batch_failed = set()
            with _read_lock(root, ('.asset-batch.lock',)):
                if _catalog_stamp(root, kind) != observed:
                    raise AssetCatalogChanged() from None
                with view._locked():
                    locked_view = _store_view(root, kind)
                    locked_view._ids = lambda: list(names)
                    batch_rows = [value
                                  for value in locked_view._local_records(
                                      (), errors=batch_errors, failed_ids=batch_failed).values()
                                  if value is not None]
        rows.extend(batch_rows)
        if errors is not None and batch_errors:
            errors.extend(batch_errors)
        if failed_ids is not None:
            failed_ids.update(batch_failed)
        names = list(islice(ids, _ASSET_LIST_CHUNK_ROWS))
        if names:
            with _read_lock(root, ('.asset-batch.lock',)):
                if _catalog_stamp(root, kind) != observed:
                    raise AssetCatalogChanged()
                with view._locked():
                    texts = _capture_store_texts(view, names, read=read, tolerate_errors=tolerate)
    published = _CatalogRows(rows)
    published.sources = sources
    if settled:
        published.names = tuple(page)
    return published, observed


# LLM: 解码沿原 Store 的 _local_records/_list_entry 严格路径，只把 _ids/_text 两个读口换成锁内拷下的快照，结果与锁内实读同源；
#   读到快照外的文件抛 _SnapshotMiss。
# 函数用途: 出锁后把拷下的原文解码成列表记录行。
def _decode_store_texts(root, kind, names, texts, *, errors=None, failed_ids=None):
    view = _store_view(root, kind)

    def text(asset_id, filename):
        try:
            value = texts[(asset_id, filename)]
        except KeyError:
            raise _SnapshotMiss(asset_id, filename) from None
        if isinstance(value, _CapturedReadError):
            raise value.error
        return value

    view._ids, view._text = (lambda: list(names)), text
    return [value for value in view._local_records((), errors=errors, failed_ids=failed_ids).values() if value is not None]


@contextmanager
def _list_build_lock(key, *, wait=True):
    with _LIST_CACHE_LOCK:
        slot = _LIST_BUILD_LOCKS.get(key)
        if slot is None:
            slot = _LIST_BUILD_LOCKS[key] = [threading.Lock(), 0]
        slot[1] += 1
    try:
        if not slot[0].acquire(blocking=wait):
            raise AssetCatalogInitializing()
        try:
            yield
        finally:
            slot[0].release()
    finally:
        with _LIST_CACHE_LOCK:
            slot[1] -= 1
            if not slot[1]:
                del _LIST_BUILD_LOCKS[key]


# LLM: 技能与监控只用真实发现位置；先按目录身份排除遮蔽技能再解码正文，拒绝任意内部链接，单条损坏按ID隔离。
# 函数用途: 枚举一个来源的技能或监控描述符，排除高优先级已认领的ID。
def _other_records(root, layer, kind, requested, excluded, *, errors=None, failed_ids=None):
    if kind == 'skill':
        rows = []
        for path in _strict_skill_paths(root):
            identifier = skill_asset_id(path.parent.name)
            if identifier in excluded:
                continue
            try:
                with _read_lock(path.parent, ('skill_meta.json.lock',)):
                    row = _skill_record(path, include_body=requested is not None, source=layer)
            except _FATAL_ASSET_READ_ERRORS:
                raise
            except (OSError, ValueError, TypeError, KeyError) as exc:
                if requested is not None or errors is None:
                    raise
                record_asset_load_error(errors, kind='skill', asset_id=identifier, exc=exc, source=layer)
                if failed_ids is not None:
                    failed_ids.add(identifier)
                continue
            if row['id'] not in excluded and (requested is None or row['id'] == requested):
                rows.append(row)
        return rows
    from .monitor_adapter import _jobs

    parent = ('monitors',) if layer == 'workspace' else ('data', 'monitors')
    identifiers = set()
    for name in list_names_beneath(root, parent):
        if not name.endswith('.json'):
            continue
        stem = name[:-5]
        if requested is None and stem in excluded:
            continue
        try:
            identifiers.add(safe_asset_id(stem))
        except ValueError as exc:
            if requested is not None or errors is None:
                raise
            record_asset_load_error(errors, kind='monitor', asset_id=stem, exc=exc, source=layer)
            if failed_ids is not None:
                failed_ids.add(sanitize_error_asset_id(stem))
    if layer != 'workspace':
        for job in _jobs(root):
            if job.get('status') == 'deleted':
                continue
            raw_job_id = job.get('job_id')
            if requested is None and raw_job_id in excluded:
                continue
            try:
                identifiers.add(safe_asset_id(raw_job_id))
            except ValueError as exc:
                if requested is not None or errors is None:
                    raise
                record_asset_load_error(errors, kind='monitor', asset_id=raw_job_id, exc=exc, source=layer)
                if failed_ids is not None:
                    failed_ids.add(sanitize_error_asset_id(raw_job_id))
    identifiers = {requested} if requested is not None else identifiers - set(excluded)
    rows = []
    for identifier in sorted(identifiers):
        safe_asset_id(identifier)
        try:
            with _read_lock(root, (*parent, identifier + '.json.lock')):
                record = _monitor_record(root, identifier, layer)
        except _FATAL_ASSET_READ_ERRORS:
            raise
        except (OSError, ValueError, TypeError, KeyError) as exc:
            if requested is not None or errors is None:
                raise
            record_asset_load_error(errors, kind='monitor', asset_id=identifier, exc=exc, source=layer)
            if failed_ids is not None:
                failed_ids.add(identifier)
            continue
        if record is not None:
            rows.append(record)
    return rows


# LLM: 逐段no-follow遍历技能分类，普通说明文件忽略但链接明确失败；最大深度与原Skill发现口一致，不创建缓存。
# 函数用途: 安全发现SKILL.md，允许Owner的learned及分类子目录。
def _strict_skill_paths(root):
    pending = [('skills',)]
    while pending:
        parts = pending.pop()
        names = list_names_beneath(root, parts)
        if 'SKILL.md' in names:
            yield root.joinpath(*parts, 'SKILL.md')
            continue
        if len(parts) >= 7 or not names:
            continue
        if not _supports_dir_fd():
            base = _verify_directory_beneath(root, parts)
            for name in reversed(names):
                if name.startswith('.'):
                    continue
                metadata = (base / name).lstat()
                if stat.S_ISLNK(metadata.st_mode):
                    raise NoFollowPathError('技能目录不能包含符号链接')
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append((*parts, name))
            continue
        directory = open_directory_beneath(root, parts)
        try:
            for name in reversed(names):
                if name.startswith('.'):
                    continue
                metadata = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISLNK(metadata.st_mode):
                    raise NoFollowPathError('技能目录不能包含符号链接')
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append((*parts, name))
        finally:
            os.close(directory)


# LLM: 只编译或调用固定shell的语法检查模式，不执行待保存代码，也不运行输入声明的任意解释器路径。
# 函数用途: 在批量暂存前验证Python或Shell入口语法。
def _validate_code(code, options):
    if not isinstance(code, str) or len(code.encode('utf-8')) > MAX_ASSET_BYTES:
        raise ValueError('脚本代码无效或超过安全预算')
    interpreter = Path(options['interpreter']).name
    if re.fullmatch(r'python(?:\d+(?:\.\d+)*)?', interpreter):
        compile(code, options['entrypoint'], 'exec', dont_inherit=True)
    elif interpreter in {'sh', 'bash'}:
        checked = spawn_run(['/bin/' + interpreter, '-n'], input=code, text=True, capture_output=True, timeout=5)
        if checked.returncode:
            raise ValueError('脚本Shell语法无效')
    else:
        raise ValueError('该脚本解释器尚无安全语法校验器')


# LLM: 本入口只接受描述符加各kind既有负载，未知字段拒绝；平铺描述符仅为同一schema的传输形式。
# 函数用途: 拆出严格描述符、CAS前提和负载字段，不执行IO。
def _split_item(item):
    if not isinstance(item, dict):
        raise ValueError('批量项必须是对象')
    values = dict(item)
    expected = values.pop('expected_revision', None)
    if expected is not None and (type(expected) is not int or expected < 0):
        raise ValueError('expected_revision必须是非负整数')
    descriptor = values.pop('descriptor', None)
    if descriptor is None:
        descriptor = {key: values.pop(key) for key in tuple(values) if key in _DESCRIPTOR_FIELDS}
    descriptor = AssetDescriptor.from_dict(descriptor.to_dict() if isinstance(descriptor, AssetDescriptor) else descriptor)
    if 'kind' in values and values.pop('kind') != descriptor.kind:
        raise ValueError('批量kind与描述符不一致')
    if 'id' in values and values.pop('id') != descriptor.id:
        raise ValueError('批量id与描述符不一致')
    return descriptor, values, expected


# LLM: 技能正文沿唯一frontmatter codec，资源只接受安全相对叶及文本/显式base64，不能覆盖SKILL或元数据。
# 函数用途: 验证技能正文、头部和可选配套资源，生成canonical文件集合。
def _skill_files(descriptor, values):
    if values.keys() - {'body_markdown', 'files'}:
        raise ValueError('技能批量项包含未知字段')
    body = values.get('body_markdown')
    if not isinstance(body, str) or not body.strip():
        raise ValueError('技能正文不能为空')
    header, _ = split_skill_frontmatter(body)
    if not isinstance(header.get('name'), str) or not header['name'].strip():
        raise ValueError('技能frontmatter必须包含name')
    from .skill_adapter import _descriptor

    _descriptor(Path(descriptor.id), {**header, **descriptor.to_dict()}, descriptor.owner_id)
    result = {('skills', descriptor.id, 'SKILL.md'): body,
              ('skills', descriptor.id, 'skill_meta.json'): _json(descriptor.to_dict())}
    resources = values.get('files', {})
    if not isinstance(resources, dict):
        raise ValueError('技能files必须为相对路径到文本的对象')
    for name, content in resources.items():
        parts = _resource_parts(name)
        if len(parts) == 1 and parts[0].casefold() in {'skill.md', 'skill_meta.json'}:
            raise ValueError('技能资源不能覆盖权威正文或元数据')
        if content is None:
            raise ValueError('技能资源不能为空内容对象')
        _content_bytes(content)
        result[('skills', descriptor.id, *parts)] = content
    return result


# LLM: 资源路径不是任意宿主路径，逐段安全ID且禁锁/事务叶；用于写入和晋升同一格式。
# 函数用途: 校验技能资源的有限深度相对路径。
def _resource_parts(name):
    if not isinstance(name, str) or '\\' in name:
        raise ValueError('技能资源路径无效')
    parts = tuple(name.split('/'))
    if len(parts) > 8:
        raise ValueError('技能资源路径过深')
    for part in parts:
        safe_asset_id(part)
        if part.endswith('.lock') or part == 'asset-transaction.json':
            raise ValueError('技能资源不能使用锁或事务文件名')
    return parts


# LLM: 定时模板验证沿Scheduler唯一schema，省略every anchor时固定0仅表示模板，不注册或启动任务。
# 函数用途: 验证并规范监控调度声明，保留显式enabled展示值。
def _validate_schedule(spec):
    from ..scheduler.schedule import validate_schedule

    if not isinstance(spec, dict):
        raise ValueError('监控schedule_spec必须是对象')
    enabled = spec.get('enabled', False)
    if type(enabled) is not bool:
        raise ValueError('监控enabled必须是布尔值')
    schedule = dict(spec)
    if schedule.get('kind') == 'every':
        schedule.setdefault('anchor_at', 0)
    return validate_schedule(schedule) | {'enabled': enabled}


# LLM: 四种负载复用既有定义schema和路径；本阶段仅构造内存计划，不创建根、锁或正式资产。
# 函数用途: 完成单项描述符、语法及schema预检并生成canonical写入计划。
def _prepare_item(item, scope, workspace):
    from .script_store import _script_options

    descriptor, values, expected = _split_item(item)
    if descriptor.kind == 'script':
        from .asset_metadata import normalize_member_of, normalize_trigger_matchers
        metadata = dict(descriptor.metadata)
        for key, normalize in (('member_of', normalize_member_of), ('trigger_matchers', normalize_trigger_matchers)):
            if key in metadata:
                metadata[key] = normalize(metadata[key])
        descriptor = replace(descriptor, metadata=metadata)
    descriptor = replace(descriptor, scope_layer=scope, source_scope=scope,
                         workspace_root=str(workspace) if scope == 'workspace' else '')
    kind, identifier = descriptor.kind, descriptor.id
    if kind == 'script':
        if values.keys() - {'code', 'entrypoint', 'interpreter', 'timeout_seconds'}:
            raise ValueError('脚本批量项包含未知字段')
        options = _script_options(values.get('entrypoint', 'main.py'), values.get('interpreter', 'python3'),
                                  values.get('timeout_seconds', 120))
        _validate_code(values.get('code'), options)
        payload = descriptor.to_dict() | options
        updates = {('scripts', identifier, options['entrypoint']): values['code']}
        metadata = ('scripts', identifier, 'script.json')
    elif kind == 'workflow':
        raise ValueError('旧工作流引擎已退役，未写入。请改用固定脚本和监控。')
    elif kind == 'skill':
        updates = _skill_files(descriptor, values)
        metadata, payload = ('skills', identifier, 'skill_meta.json'), descriptor.to_dict()
    else:
        if values.keys() - {'schedule_spec'}:
            raise ValueError('监控批量项包含未知字段')
        payload = descriptor.to_dict() | {'schedule_spec': _validate_schedule(values.get('schedule_spec', {}))}
        metadata = (('monitors', identifier + '.json') if scope == 'workspace'
                    else ('data', 'monitors', identifier + '.json'))
        updates = {}
    updates[metadata] = _json(payload)
    return {'descriptor': descriptor, 'metadata': metadata, 'payload': payload, 'updates': updates, 'expected': expected}


# LLM: 与原Store序列化一致，禁止NaN且按UTF8预算校验；不会写盘或自动脱敏代码。
# 函数用途: 编码canonical资产JSON。
def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n'


# LLM: 描述符批量共享安全ID，在大小写不敏感文件系统也不允许同一事务认领相同目标。
# 函数用途: 验证整个草稿包并检测重复身份或目标路径。
def _prepare_batch(items, scope, workspace):
    if not isinstance(items, list):
        raise ValueError('items必须是对象列表')
    plans = [_prepare_item(item, scope, workspace) for item in items]
    keys = [(plan['descriptor'].kind, plan['descriptor'].id.casefold()) for plan in plans]
    if len(set(keys)) != len(keys):
        raise ValueError('批量资产身份重复')
    paths = [tuple(part.casefold() for part in parts) for plan in plans for parts in plan['updates']]
    if len(set(paths)) != len(paths):
        raise ValueError('批量资产目标重复')
    for plan in plans:
        for parts, content in plan['updates'].items():
            _validate_batch_path(parts)
            if content is not None and len(_content_bytes(content)) > MAX_ASSET_BYTES:
                raise ValueError('资产文件超过安全预算')
    return plans


# LLM: journal文件undo只接受四类canonical资产；Scheduler必须用单job变更，禁止原整store快照回滚覆盖正常tick。
# 函数用途: 校验计划与恢复记录中的资产相对路径。
def _validate_batch_path(parts):
    if not isinstance(parts, (tuple, list)) or not parts:
        raise ValueError('批量恢复路径无效')
    if parts[0] in {'scripts', 'workflows', 'skills'} and len(parts) >= 3:
        safe_asset_id(parts[1])
        if parts[0] != 'skills' and len(parts) != 3:
            raise ValueError('资产路径深度无效')
        _resource_parts('/'.join(parts[2:]))
    elif len(parts) == 2 and parts[0] == 'monitors' or len(parts) == 3 and tuple(parts[:2]) == ('data', 'monitors'):
        if not parts[-1].endswith('.json'):
            raise ValueError('监控元数据路径无效')
        safe_asset_id(parts[-1][:-5])
    else:
        raise ValueError('批量恢复目标不属于canonical资产')


# LLM: root锁后按词法顺序取得原集合/单项锁，Scheduler叶与原Repository共用store.json.lock，禁止另取可重入锁。
# 函数用途: 为批量发表或恢复建立和普通Store/适配器相同的写锁集合。
@contextmanager
def _canonical_locks(root, paths):
    targets = set()
    for parts in paths:
        if tuple(parts) == ('data', 'scheduler', 'store.json'):
            targets.add(tuple(parts))
            continue
        _validate_batch_path(parts)
        if parts[0] in {'scripts', 'workflows'}:
            targets.add((parts[0], '.assets'))
        elif parts[0] == 'skills':
            targets.update({('skills', '.assets'), ('skills', parts[1], 'skill_meta.json')})
        else:
            targets.update({(*parts[:-1], '.assets'), tuple(parts)})
    with ExitStack() as stack:
        for parts in sorted(targets):
            _verify_directory_beneath(root, parts[:-1], create=True)
            stack.enter_context(locked_json_path(root.joinpath(*parts)))
            _verify_directory_beneath(root, parts[:-1])
        yield


# LLM: 调用方已持有原根/集合锁；复用脚本历史规则和入口别名，不读取投影路径。
# 函数用途: 合并脚本旧历史并规划过时入口叶的清理。
def _inherit_script(plan, old):
    from .script_store import _preserve_history, _record_descriptor

    descriptor = _preserve_history(plan['descriptor'], _record_descriptor(old))
    old_entry, entry = old['entrypoint'], plan['payload']['entrypoint']
    if old_entry.casefold() == entry.casefold():
        code = plan['updates'].pop(('scripts', descriptor.id, entry))
        plan['updates'][('scripts', descriptor.id, old_entry)] = code
        plan['payload']['entrypoint'] = old_entry
    elif old_entry != entry:
        plan['updates'][('scripts', descriptor.id, old_entry)] = None
    return descriptor


# LLM: 原Store旧undo先在同锁恢复再检查目标版本；技能和监控按已有schema验证，所有路径来自本计划。
# 函数用途: 读取并校验实际目标资产，为CAS取得正确的旧版本。
def _existing_target(root, plan):
    descriptor = plan['descriptor']
    kind, identifier = descriptor.kind, descriptor.id
    if kind in {'script', 'workflow'}:
        view = _store_view(root, kind)
        view._read_only = False
        old = view._get(identifier)
        if kind == 'script' and old is not None:
            plan['descriptor'] = _inherit_script(plan, old)
    elif kind == 'skill' and _text(root, ('skills', identifier, 'SKILL.md')) is not None:
        _skill_record(root / 'skills' / identifier / 'SKILL.md', include_body=False)
    previous = _object(root, plan['metadata'])
    if previous is not None and previous.get('id', identifier) != identifier:
        raise ValueError('已有资产身份不匹配')
    if kind == 'monitor' and previous is not None:
        AssetDescriptor.from_dict({key: value for key, value in previous.items() if key in _DESCRIPTOR_FIELDS})
    return previous


# LLM: CAS和旧记录解码必须在同一根锁、集合锁内；最终历史合并后的JSON仍检查可读字节预算。
# 函数用途: 冻结下一版元数据及所有最终更新叶，元数据保持最后发表。
def _finalize_plans(root, plans):
    for plan in plans:
        previous = _existing_target(root, plan)
        revision = next_asset_revision(previous, plan['expected'])
        descriptor, payload = replace(plan['descriptor'], revision=revision), plan['payload']
        payload.update(descriptor.to_dict())
        plan['descriptor'] = descriptor
        plan['updates'].pop(plan['metadata'], None)
        plan['updates'][plan['metadata']] = _json(payload)
        if any(content is not None and len(_content_bytes(content)) > MAX_ASSET_BYTES for content in plan['updates'].values()):
            raise ValueError('最终资产内容超过安全字节预算')


# LLM: 先快照全部目标叶，包含严格单链接检查，再出生任何暂存或正式内容；stage名只由宿主随机生成。
# 函数用途: 生成完整undo记录及有限的阶段一暂存计划。
def _batch_entries(root, plans):
    token, entries = uuid.uuid4().hex, []
    for plan in plans:
        for parts, content in plan['updates'].items():
            previous = _file_content(root, parts)
            entries.append({'parts': list(parts), 'previous': previous,
                            'stage': '.' + parts[-1] + '.stage-' + token, 'content': content})
    journal = {'schema_version': 'asset_batch.v1', 'entries': [
        {key: value for key, value in entry.items() if key != 'content'} for entry in entries]}
    if len(_json(journal).encode('utf-8')) > _BATCH_LIMIT:
        raise ValueError('批量恢复记录超过安全预算')
    return entries, journal


# LLM: 即使目标为删除也先nofollow读当前叶，防止共享unlink原语删除硬链接；替换前再次核验同一安全形状。
# 函数用途: 在已持有业务锁时无损保存或清除一个canonical文本/资源叶。
def _put_text(root, parts, content):
    read_bytes_beneath(root, parts, max_bytes=MAX_ASSET_BYTES)
    if content is None:
        unlink_file_beneath(root, parts)
    elif isinstance(content, dict):
        write_bytes_atomic_beneath(root, parts, _content_bytes(content))
    else:
        write_text_atomic_beneath(root, parts, content)


# LLM: 先undo再发表资产/job/due；旧版资产批次和调度批次都按持久提交位恢复，提交后只补调度账与引用索引。
# 函数用途: 执行两阶段批量提交，成功时删除暂存和undo才返回。
def _commit_staged(root, entries, journal, *, admission=None):
    from .script_store_support import apply_scheduler_batch

    _decode_journal(_json(journal))
    write_text_atomic_beneath(root, (_BATCH_FILE,), _json(journal))
    try:
        for entry in entries:
            if entry['content'] is not None:
                _put_text(root, (*entry['parts'][:-1], entry['stage']), entry['content'])
        for entry in entries:
            parts = tuple(entry['parts'])
            if entry['content'] is not None:
                staged = _file_content(root, (*parts[:-1], entry['stage']))
                if _content_bytes(staged) != _content_bytes(entry['content']):
                    raise ValueError('资产暂存内容已变化')
            _put_text(root, parts, entry['content'])
        apply_scheduler_batch(root, journal.get('scheduler_jobs', {}), journal.get('scheduler_runs', {}),
            admission=admission, history=journal.get('scheduler_history', ()))
        if journal['schema_version'] == 'asset_batch.v2' or 'asset_history' in journal:
            journal = {**journal, 'committed': True}
            write_text_atomic_beneath(root, (_BATCH_FILE,), _json(journal))
        _finish_batch(root, journal, admission=admission)
        _note_batch_changes(root, entries)
    except BaseException:
        current = _text(root, (_BATCH_FILE,), limit=_BATCH_LIMIT)
        decided = _decode_journal(current) if current is not None else journal
        if not decided.get('committed'):
            _restore_batch(root, journal['entries'], journal.get('scheduler_jobs'), journal.get('scheduler_runs'))
        raise


# 已提交的旧批次继续补调度历史，忽略旧版本发布义务。
# 函数用途: 幂等补齐已提交批量的取消历史，再清阶段文件和事务记录。
def _finish_batch(root, journal, *, admission=None):
    from ..common.json_io import append_private_jsonl_records
    from ..user_space.owner_quota import OwnerQuotaChange
    from .script_store_support import scheduler_batch_repository

    records = journal.get('scheduler_history', [])
    if records:
        repo = scheduler_batch_repository(root)
        history = repo._new_history_rows_unlocked(records)
        if admission is not None and history:
            size = len(''.join(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n' for row in history).encode())
            admission.check([OwnerQuotaChange(repo.history_path, size, append=True)])
        if history:
            append_private_jsonl_records(repo.history_path, history)
    _clean_stages(root, journal['entries'])
    unlink_file_beneath(root, (_BATCH_FILE,))


# LLM: 仅清理本事务记录中的安全暂存叶，既有文件也须为单链接普通文件；不递归删除用户资源。
# 函数用途: 清除已提交或回滚事务的暂存文件。
def _clean_stages(root, entries):
    for entry in entries:
        parts = (*entry['parts'][:-1], entry['stage'])
        read_bytes_beneath(root, parts, max_bytes=MAX_ASSET_BYTES)
        unlink_file_beneath(root, parts)


# LLM: 持root/canonical全锁恢复旧资产及精确job/run，保留其它调度写入，store及due修复成功后才清undo。
# 函数用途: 在同一根锁和canonical锁集合内恢复失败批量。
def _restore_batch(root, entries, scheduler_jobs=None, scheduler_runs=None):
    from .script_store_support import apply_scheduler_batch

    for entry in reversed(entries):
        _put_text(root, tuple(entry['parts']), entry['previous'])
    apply_scheduler_batch(root, scheduler_jobs or {}, scheduler_runs or {}, previous=True)
    _clean_stages(root, entries)
    unlink_file_beneath(root, (_BATCH_FILE,))


# LLM: 已持root/store锁的已提交恢复调用；沿共享规范根构造器打开原Scheduler，不信journal自报Owner，复核后同步due。
# 函数用途: 将恢复后的Owner调度权威重新投影到原共享DueIndex。
def _sync_batch_scheduler(root):
    from .script_store_support import scheduler_batch_repository

    repo = scheduler_batch_repository(root)
    repo._sync_due_index_unlocked(repo._load_store_unlocked())


# LLM: v1仅恢复原资产叶；v2显式增加单job/run前后事实，旧整库undo失败关闭，完整结构核验后才恢复。
# 函数用途: 解码一个可由进程重启继续恢复的批量undo记录。
def _decode_journal(text):
    journal = json.loads(text)
    if not isinstance(journal, dict) or journal.get('schema_version') not in {'asset_batch.v1', 'asset_batch.v2'}:
        raise ValueError('批量恢复记录损坏')
    keys = {'schema_version', 'entries'}
    if 'asset_history' in journal:
        keys.update({'asset_history', 'committed'})
        if type(journal.get('committed')) is not bool or not isinstance(journal['asset_history'], list):
            raise ValueError('资产历史恢复结构损坏')
        identities = set()
        for item in journal['asset_history']:
            if (not isinstance(item, dict) or set(item) != {'kind', 'id', 'payload', 'previous', 'updates'}
                    or item['kind'] not in ('script', 'workflow') or not isinstance(item['payload'], dict)
                    or item['payload'].get('id') != item['id']):
                raise ValueError('资产历史恢复身份损坏')
            identity = (item['kind'], safe_asset_id(item['id']))
            if identity in identities:
                raise ValueError('资产历史恢复身份重复')
            identities.add(identity)
            for texts in (item['previous'], item['updates']):
                if not isinstance(texts, dict) or item['kind'] + '.json' not in texts:
                    raise ValueError('资产历史恢复正文缺失')
                for name, content in texts.items():
                    safe_asset_id(name)
                    if content is not None and (not isinstance(content, str) or len(content.encode('utf-8')) > MAX_ASSET_BYTES):
                        raise ValueError('资产历史恢复正文损坏')
    if journal['schema_version'] == 'asset_batch.v2':
        from .script_store_support import validate_scheduler_batch

        keys.update({'scheduler_jobs', 'scheduler_runs', 'committed', 'scheduler_history'})
        if set(journal) != keys:
            raise ValueError('调度批量恢复结构损坏')
        validate_scheduler_batch(journal)
    elif set(journal) != keys:
        raise ValueError('批量恢复结构损坏')
    if not isinstance(journal['entries'], list):
        raise ValueError('批量恢复entries必须为列表')
    seen = set()
    for entry in journal['entries']:
        if not isinstance(entry, dict) or set(entry) != {'parts', 'previous', 'stage'}:
            raise ValueError('批量恢复项无效')
        parts = entry['parts']
        _validate_batch_path(parts)
        key = tuple(part.casefold() for part in parts)
        if key in seen or not isinstance(entry['stage'], str) or not re.fullmatch(
                re.escape('.' + parts[-1] + '.stage-') + '[a-f0-9]{32}', entry['stage']):
            raise ValueError('批量恢复路径重复或暂存名无效')
        seen.add(key)
        previous = entry['previous']
        if previous is not None and len(_content_bytes(previous)) > MAX_ASSET_BYTES:
            raise ValueError('批量恢复内容无效')
    return journal


# LLM: 原资产写与Scheduler入口均先持root锁；单job恢复共用store锁，恢复阶段不再次取quota/root锁。
# 函数用途: 在下一个显式可写操作前恢复进程中断的整个批量。
def _recover_batch(root):
    text = _text(root, (_BATCH_FILE,), limit=_BATCH_LIMIT)
    if text is None:
        return
    journal = _decode_journal(text)
    entries = journal['entries']
    paths = [entry['parts'] for entry in entries]
    if journal.get('scheduler_jobs'):
        paths.append(('data', 'scheduler', 'store.json'))
    with _canonical_locks(root, paths):
        if journal.get('committed'):
            if journal['schema_version'] == 'asset_batch.v2':
                _sync_batch_scheduler(root)
            _finish_batch(root, journal)
        else:
            _restore_batch(root, entries, journal.get('scheduler_jobs'), journal.get('scheduler_runs'))
    if journal.get('committed'):
        _note_batch_changes(root, entries, recovered=True)


def _note_batch_changes(root, entries, *, recovered=False):
    for entry in entries:
        parts = tuple(entry['parts'])
        if len(parts) < 2 or parts[0] not in ('scripts', 'workflows'):
            continue
        content = _file_content(root, parts) if recovered else entry['content']
        if _content_bytes(content) != _content_bytes(entry['previous']):
            note_asset_root_changed(root, parts[0], parts[1])


# LLM: scope显式且不由描述符推导；旧快照先ACK，整个batch提交决定持久后才发新历史，失败保留义务。
# 函数用途: 原子保存四类资产草稿，失败回滚全部正式叶，返回已提交描述符与作用域。
def commit_asset_batch(items, *, scope='owner', workspace_root=None, owner_home):
    if scope not in {'owner', 'workspace'} or scope == 'workspace' and workspace_root is None:
        raise ValueError('scope必须为owner或带workspace_root的workspace')
    workspace = Path(workspace_root).absolute() if workspace_root is not None else None
    plans = _prepare_batch(items, scope, workspace)
    result = {'scope': scope, 'workspace_root': str(workspace) if scope == 'workspace' else '',
              'items': [], 'committed': True}
    if not plans:
        return result
    root = workspace_asset_home(workspace, create=True) if scope == 'workspace' else Path(owner_home).absolute()
    if scope == 'owner':
        root.mkdir(parents=True, exist_ok=True)
    with asset_root_lock(root):
        with _canonical_locks(root, [parts for plan in plans for parts in plan['updates']]):
            _finalize_plans(root, plans)
            entries, journal = _batch_entries(root, plans)
            if scope == 'owner' and any(plan['descriptor'].kind == 'script' for plan in plans):
                # 旧版 v1 通过这两个键识别已提交的批次。空列表保留崩溃恢复语义，无需补发任何快照。
                journal.update(asset_history=[], committed=False)
                if len(_json(journal).encode('utf-8')) > _BATCH_LIMIT:
                    raise ValueError('批量恢复记录超过安全预算')
            _commit_staged(root, entries, journal)
            result['items'] = [plan['descriptor'].to_dict() for plan in plans]
    return result


# LLM: 附件根只能来自真实发现，中文派生ID不能拼物理路径；nofollow读取文本/二进制，不复制锁或同步元数据。
# 函数用途: 找到准确技能目录并无损冻结其资源，供同一批量事务复制。
def _skill_resources(root, identifier):
    directory = next((path.parent.relative_to(root).parts for path in _strict_skill_paths(root)
        if _skill_record(path, include_body=False, source='workspace')['id'] == identifier), None)
    if directory is None:
        raise FileNotFoundError('项目技能来源目录不存在')
    pending, resources = [()], {}
    while pending:
        relative = pending.pop()
        for name in list_names_beneath(root, (*directory, *relative)):
            if name.startswith('.') or name.endswith('.lock') or not relative and name in {'SKILL.md', 'skill_meta.json'}:
                continue
            parts = (*relative, name)
            _resource_parts('/'.join(parts))
            try:
                text = _file_content(root, (*directory, *parts))
            except OSError:
                _verify_directory_beneath(root, (*directory, *parts))
                pending.append(parts)
            else:
                resources['/'.join(parts)] = text
    return resources


# LLM: Skill正文与附件在同一来源根和技能锁内冻结，先释放来源再获取Owner目标锁；其它资产沿完整单记录读口。
# 函数用途: 冻结一份晋升来源，避免正常并发批量提交产生混版正文和资源。
def _promotion_source(workspace, kind, identifier):
    if kind != 'skill':
        return WorkspaceAssetOverlay(workspace).get_asset(kind, identifier), {}
    safe_asset_id(identifier)
    root = workspace_asset_home(workspace)
    with _read_lock(root, ('.asset-batch.lock',)):
        WorkspaceAssetOverlay(workspace)._check_batch(root)
        path = next((path for path in _strict_skill_paths(root) if skill_asset_id(path.parent.name) == identifier), None)
        if path is None:
            return None, {}
        with _read_lock(path.parent, ('skill_meta.json.lock',)):
            record = _project(_skill_record(path, include_body=True, source='workspace'), 'workspace', workspace)
            resources = _skill_resources(root, identifier)
    return record, resources


# LLM: 晋升来源是锁内冻结的单版本，目标CAS由commit_asset_batch在Owner锁内检查；来源投影不授跨Owner权限。
# 函数用途: 将项目资产复制到Owner原canonical存储，保留原项目版本与晋升出处。
def promote_to_owner(asset_kind, asset_id, *, workspace_root, owner_home, expected_revision=None):
    workspace = Path(workspace_root).absolute()
    record, resources = _promotion_source(workspace, asset_kind, asset_id)
    if record is None:
        raise FileNotFoundError('项目资产不存在')
    descriptor = AssetDescriptor.from_dict({key: value for key, value in record.items() if key in _DESCRIPTOR_FIELDS})
    descriptor = replace(descriptor, metadata={**descriptor.metadata,
        'promoted_from_workspace': str(workspace), 'promoted_from_revision': descriptor.revision})
    item = {'descriptor': descriptor.to_dict(), 'expected_revision': expected_revision}
    if asset_kind == 'script':
        item.update({key: record[key] for key in ('code', 'entrypoint', 'interpreter', 'timeout_seconds')})
    elif asset_kind == 'workflow':
        raise ValueError('旧工作流引擎已退役，未发布。请改用固定脚本和监控。')
    elif asset_kind == 'skill':
        item.update(body_markdown=record['body_markdown'], files=resources)
    else:
        item['schedule_spec'] = record['schedule_spec']
    return commit_asset_batch([item], owner_home=owner_home)
