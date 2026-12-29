# LLM: 读取workspace优先再Owner和全局；写入只看显式target_scope，版本CAS在原根锁/集合锁内，不执行代码。
# 模块用途: 分层管理固化脚本、项目覆盖、动态查询范围、候选评估和运行摘要。
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import stat
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import fields, replace
from hashlib import sha256
from pathlib import Path

from ..common.log_redaction import has_contextual_redaction
from ..common.nofollow_fs import (
    NoFollowPathError,
    _openat_directory,
    _supports_dir_fd,
    ensure_private_dir,
    open_directory_beneath,
    read_bytes_beneath,
)
from . import (
    _FATAL_ASSET_READ_ERRORS,
    MAX_ASSET_BYTES,
    TRANSACTION_FILE,
    AssetPostCommitReadbackError,
    _AssetStore,
    next_asset_revision,
    positive_timeout,
    record_asset_load_error,
    safe_asset_id,
)
from .descriptor import (
    AssetDescriptor,
    RuntimeSummary,
    clean_json,
    execution_definition_ref,
)

# 只保存小型、已净化的不可变元数据投影；碰撞只替换一个槽，读方始终持有同一条完整记录。
_prepared_descriptors: list[tuple[tuple, str] | None] = [None] * 128


# LLM: 参数只是脚本执行声明，不授予解释器或网络权限；安全单叶也不能以大小写别名覆写权威元数据。
# 函数用途: 统一校验保存和恢复时的代码入口、解释器和超时。
def _script_options(entrypoint, interpreter, timeout_seconds):
    safe_asset_id(entrypoint)
    if entrypoint.casefold() in {"script.json", TRANSACTION_FILE} or not isinstance(interpreter, str) or not interpreter.strip():
        raise ValueError("无效脚本入口或解释器")
    return {"entrypoint": entrypoint, "interpreter": interpreter, "timeout_seconds": positive_timeout(timeout_seconds)}


# LLM: 平铺JSON中的描述符与执行声明分别验证，未知普通字段不吞掉；不消费代码路径字段。
# 函数用途: 恢复存储的脚本契约，拒绝错误kind和损坏参数。
def _decode_script(payload):
    values = dict(payload)
    options = _script_options(*(values.pop(name) for name in ("entrypoint", "interpreter", "timeout_seconds")))
    descriptor = AssetDescriptor.from_dict(values)
    if descriptor.kind != "script":
        raise ValueError("脚本存储只接受script描述符")
    return descriptor, options


# LLM: 只恢复标准字段，代码/执行声明和实时源投影不能混入严格描述符；不执行额外IO。
# 函数用途: 给锁内历史合并与源更新共用严格描述符解码。
def _record_descriptor(record):
    names = {item.name for item in fields(AssetDescriptor)}
    return AssetDescriptor.from_dict({key: value for key, value in record.items() if key in names})


# LLM: 幂等凭据属于存储运行事实，普通定义保存不能抹除。
# 函数用途: 普通脚本保存时保护未提供的运行摘要。
def _preserve_history(descriptor, old):
    summary = old.runtime_summary if descriptor.runtime_summary == RuntimeSummary() else descriptor.runtime_summary
    metadata = dict(descriptor.metadata)
    if '_run_summary_spool' in old.metadata:
        metadata['_run_summary_spool'] = old.metadata['_run_summary_spool']
    if '_run_summary_generation' in old.metadata:
        metadata['_run_summary_generation'] = old.metadata['_run_summary_generation']
    else:
        metadata.pop('_run_summary_generation', None)
    return replace(descriptor, runtime_summary=summary, metadata=metadata)


# LLM: 平铺脚本记录须含 code；启停开关和 owner 归属不算逻辑，供描述 R2 判定。
# 函数用途: 计算固定脚本记录的逻辑身份。
def _logic_ref(record):
    return execution_definition_ref({**record, 'enabled': True, 'owner_id': ''}, kind='script')


def script_logic_changed(previous, current):
    # 声明会改变失败重试和投递权限，不能当成只改描述绕过原审批。
    from .script_effects import script_effects

    return script_effects(previous) != script_effects(current) or _logic_ref(previous) != _logic_ref(current)


class ScriptDrawerError(ValueError):
    def __init__(self, code: str, message: str):
        self.error_code = code
        super().__init__(message)


def _portable_drawer_identity(drawer: Path, *, create: bool = False) -> tuple[tuple[int, int], ...]:
    # 无 dir_fd 的平台逐层复核，创建下一级前也要拒绝 Windows 目录联接。
    owner = drawer.parent.parent
    identities = []
    for path in (owner, drawer.parent, drawer):
        if create and path != owner:
            ensure_private_dir(path, canonical_root=owner)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.is_junction():
            raise NoFollowPathError("脚本数据目录含链接或非目录")
        identities.append((info.st_dev, info.st_ino))
    return tuple(identities)


def prepare_script_drawer(owner_home: Path, script_id: str, stack: ExitStack):
    """创建或打开抽屉，保留原目录身份至运行结束，供沙箱准备和启动前复核。"""
    parts = ("script_data", safe_asset_id(script_id))
    drawer = owner_home.joinpath(*parts)
    use_fd = _supports_dir_fd()
    try:
        if use_fd:
            observed = []
            fd = open_directory_beneath(owner_home, parts, create=True, observations=observed)
            stack.callback(os.close, fd)
            expected = tuple(observed)
        else:
            expected = _portable_drawer_identity(drawer, create=True)
    except OSError as exc:
        raise ScriptDrawerError(
            "SCRIPT_DRAWER_UNAVAILABLE",
            "无法安全打开脚本数据目录，脚本未启动。请确认目录可访问且各级都不是链接后重试。",
        ) from exc

    def verify():
        try:
            if use_fd:
                os.close(open_directory_beneath(owner_home, parts, expected_identities=expected))
            elif _portable_drawer_identity(drawer) != expected:
                raise NoFollowPathError("脚本数据目录身份变化")
        except OSError as exc:
            raise ScriptDrawerError(
                "SCRIPT_DRAWER_CHANGED",
                "脚本数据目录已变化或无法复核，脚本未启动。请确认原数据目录已恢复后重试。",
            ) from exc

    return drawer, verify


def remove_script_drawer(owner_home: os.PathLike | str, script_id: str) -> bool:
    """只删除已核验的 script_data 父目录下的一个抽屉。"""
    safe_asset_id(script_id)
    owner = Path(owner_home).absolute()
    if not _supports_dir_fd():
        drawer = owner / "script_data" / script_id
        try:
            _portable_drawer_identity(drawer)
        except FileNotFoundError:
            return False
        shutil.rmtree(drawer)
        return True

    if not shutil.rmtree.avoids_symlink_attacks:
        raise NoFollowPathError("当前平台不支持按目录描述符安全删除脚本数据")
    try:
        parent = open_directory_beneath(owner, ("script_data",), require_dir_fd=True)
    except FileNotFoundError:
        return False
    try:
        try:
            target = os.stat(script_id, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(target.st_mode):
            raise ValueError("script_data 脚本目录无效")

        def retry_readonly(func, path, exc):
            # 只修复已打开的抽屉内父目录，不对可被换掉的路径或硬链接文件 chmod。
            parts = Path(path).parts
            if (not isinstance(exc, PermissionError) or func not in (os.unlink, os.rmdir)
                    or len(parts) < 2 or parts[0] != script_id or ".." in parts):
                raise exc
            with ExitStack() as stack:
                current = parent
                for part in parts[:-1]:
                    current = _openat_directory(current, part)
                    stack.callback(os.close, current)
                os.fchmod(current, 0o700)
                func(parts[-1], dir_fd=current)

        shutil.rmtree(script_id, dir_fd=parent, onexc=retry_readonly)
        return True
    finally:
        os.close(parent)


# LLM: 每个写操作共用根锁及原集合锁；workspace仅用于读取覆盖，写入必须显式指定，路径不从投影恢复。
# 类用途: 在Owner空间管理固化脚本，供工具、工作流和Broker共用。
class ScriptStore(_AssetStore):
    # LLM: 项目根只来自显式宿主参数或同Owner运行栈，冷读不创建.agent，不从资产正文取权限。
    # 函数用途: 绑定脚本Owner写根、项目读取覆盖及全局只读来源。
    def __init__(self, owner_home, *, extra_roots=(), is_admin: bool = False, workspace_root=None, for_execution=False):
        from ..workflows.datasource_runtime import script_workspace_root
        if workspace_root is None:
            workspace_root = script_workspace_root(owner_home)
        super().__init__(owner_home, "scripts", "script.json", extra_roots=extra_roots, is_admin=is_admin,
                         workspace_root=workspace_root)
        self._for_execution = for_execution

    @staticmethod
    def _project_record(record):
        return {**record, 'script_name': record['name']} if record is not None else None

    # LLM: 只投影本次已提交的定义快照，不能用并发新聚合覆盖显式摘要或fold快照；错误阶段保持。
    # 函数用途: 给保存/更新读回隐藏内部摘要元数据，不改变本次写入返回的摘要时点。
    def _readback_after_commit(self, asset_id):
        record = super()._readback_after_commit(asset_id)
        try:
            record = self._project_record(record)
            metadata = dict(record['metadata'])
            metadata.pop('_run_summary_spool', None)
            metadata.pop('_run_summary_generation', None)
            return {**record, 'metadata': metadata}
        except Exception as exc:
            raise AssetPostCommitReadbackError('脚本已提交但展示投影失败') from exc

    # LLM: 标记只存在于返回副本，不写共享元数据，不从元数据取得路径或写入权。
    # 函数用途: 给全局脚本的详情或列表补充真实来源标记。
    def _mark_global(self, record):
        return {**record, 'scope_layer': 'global', 'source_scope': 'builtin', 'workspace_root': '',
                'metadata': {**record['metadata'], 'asset_scope': 'global'}}

    # LLM: 全局和Owner列表均只读元数据；继承基座事务校验，不加载代码或返回执行路径。
    # 函数用途: 严格解码一条脚本列表投影。
    def _list_entry(self, script_id):
        payload = self._read(script_id)
        if payload is None:
            return None
        descriptor, options = _decode_script(payload)
        return descriptor.to_dict() | options

    # LLM: 不重入锁；先校验元数据再nofollow读代码，路径只是展示，后续执行仍须冻结代码或重新核验。
    # 函数用途: 锁内取得包含安全代码副本的完整脚本记录。
    def _get(self, script_id):
        text = self._metadata_text(script_id)
        return None if text is None else self._materialize_script(script_id, text)

    def _materialize_script(self, script_id, text):
        # 先按原 nofollow/事务路径取得本次叶。缓存不含脚本正文、文件句柄或授权结论。
        prepared = self._prepared_metadata(script_id, text)
        name = prepared["entrypoint"]
        code = self._text(script_id, name)
        if code is None:
            raise ValueError("脚本代码文件缺失")
        record = prepared | {"code": code, "entrypoint_path": str(self.owner_home / self.collection / script_id / name)}
        return {**record, 'execution_definition_ref': execution_definition_ref(record)}

    def _prepared_metadata(self, script_id, text):
        # 目录时间或 revision 都不能证明叶未变；仅完整元数据内容相同且无动态脱敏上下文才复用。
        key = None
        if len(text) <= 65536 and not has_contextual_redaction():
            raw = text.encode('utf-8') if isinstance(text, str) else text
            key = (self.owner_home, script_id, type(text), sha256(raw).digest())
            slot = hash(key) % len(_prepared_descriptors)
            found = _prepared_descriptors[slot]
            if found is not None and found[0] == key:
                return json.loads(found[1])
        descriptor, options = _decode_script(self._decode_metadata(script_id, text))
        record = descriptor.to_dict() | options
        if key is not None:
            serialized = json.dumps(record, separators=(',', ':'))
            if len(serialized) <= 65536:
                _prepared_descriptors[slot] = (key, serialized)
        return record

    # LLM: 缺记录是正常查询结果，但更新必须显式失败；不隐式新建空脚本。
    # 函数用途: 锁内为写操作取得已存在脚本。
    def _required(self, script_id):
        value = self._get(script_id)
        if value is None:
            raise KeyError(script_id)
        return value

    # LLM: scope只由显式参数决定，目标CAS在锁内检查；保留旧历史、入口别名及提交后读回阶段，不执行代码。
    # 函数用途: 保存Owner或项目脚本，返回包含递增revision的完整记录。
    def save_script(self, descriptor, code, *, entrypoint="main.py", interpreter="python3", timeout_seconds=120,
                    target_scope='owner', expected_revision=None):
        descriptor = AssetDescriptor.from_dict(descriptor.to_dict())
        options = _script_options(entrypoint, interpreter, timeout_seconds)
        if descriptor.kind != "script" or not isinstance(code, str):
            raise ValueError("必须提供script描述符与文本代码")
        target = self._target_store(target_scope)
        with target._locked():
            old = target._get(descriptor.id)
            next_asset_revision(old, expected_revision)
            if old:
                descriptor = _preserve_history(descriptor, _record_descriptor(old))
                previous_effects = (old.get('metadata') or {}).get('effects') if isinstance(old.get('metadata'), dict) else None
                if previous_effects and 'effects' not in descriptor.metadata:
                    # 宿主更新不带声明时沿用原声明，不因此丢失或产生新版本。
                    descriptor = replace(descriptor, metadata={**descriptor.metadata, 'effects': previous_effects})
            else:
                # 生命周期只在持根锁的新建时生成；同ID删除后重建不能复用旧摘要或调用方身份。
                descriptor = replace(descriptor, metadata={**descriptor.metadata,
                    '_run_summary_generation': uuid.uuid4().hex})
                if 'effects' not in descriptor.metadata:
                    # 宿主登记（候选固化、草稿提升、资产图采纳）不替模型猜副作用，显式记 undeclared（按 external 对待）。
                    descriptor = replace(descriptor, metadata={**descriptor.metadata, 'effects': 'undeclared'})
            if old and old["entrypoint"].casefold() == entrypoint.casefold():
                entrypoint = options["entrypoint"] = old["entrypoint"]
            # 描述块不进 metadata，只由描述作用域写旁路文件（写在目标根，Owner 层才有作用域）；R2 在锁内对照旧记录判定。
            from .description_scope import merge_description
            metadata, write_description = merge_description(
                target.owner_home, 'script', descriptor.id, descriptor.metadata, created=old is None,
                logic_changed=lambda: script_logic_changed(old, descriptor.to_dict() | options | {'code': code}),
                owner_id=descriptor.owner_id)
            descriptor = replace(descriptor, metadata=metadata)
            files = {entrypoint: code}
            if old and old["entrypoint"] != entrypoint:
                files[old["entrypoint"]] = None
            if write_description is not None:
                write_description()
            target._write(descriptor.to_dict() | options, files)
            return target._readback_after_commit(descriptor.id)

    # LLM: 同作用域可信执行栈只读已验快照；其它冷读沿readonly视图，坏记录不回退，不跨Owner枚举。
    # 函数用途: 优先读取项目、再Owner、最后全局脚本的安全代码副本。
    def get_script(self, script_id):
        safe_asset_id(script_id)
        from ..workflows.datasource_runtime import script_execution_record
        snapshot = script_execution_record(self.owner_home, script_id, self.workspace_root)
        if snapshot is not None:
            return snapshot
        if self.workspace_root is not None:
            from .workspace_assets import WorkspaceAssetOverlay

            record = WorkspaceAssetOverlay(self.workspace_root, owner_home=self.owner_home,
                                         builtin_roots=self._global_roots).get_asset('script', script_id)
            return self._summary_projection(self._project_record(record))
        with self._locked():
            record = self._get(script_id)
        return self._summary_projection(self._project_record(record if record is not None else self._global_get(script_id)))

    # LLM: 有workspace走同一只读覆盖入口，不创建.agent；只投影元数据，单条损坏按项记错不遮蔽其余脚本。
    # 函数用途: 按ID稳定列出项目、Owner和全局脚本的去重元数据。
    def list_scripts(self, *, errors=None):
        if self.workspace_root is not None:
            from .workspace_assets import WorkspaceAssetOverlay

            overlay = WorkspaceAssetOverlay(self.workspace_root, owner_home=self.owner_home,
                                            builtin_roots=self._global_roots)
            records = overlay.list_assets('script') if errors is None else overlay.list_assets('script', errors=errors)
        else:
            failed_ids = set()
            with self._locked():
                local = self._local_records(errors=errors, failed_ids=failed_ids)
            records = self._merge_globals(local, errors=errors, failed_ids=failed_ids)
        projected = []
        for row in records:
            try:
                projected.append(self._project_record(row))
            except _FATAL_ASSET_READ_ERRORS:
                raise
            except (OSError, ValueError, TypeError, KeyError) as exc:
                if errors is None:
                    raise
                record_asset_load_error(errors, kind='script', asset_id=row.get('id', '<unknown>'), exc=exc)
        return projected

    # 函数用途: 在原来源的读取边界内按小批取指纹，批次之间不持根锁或集合锁。
    @contextmanager
    def _hash_read(self):
        from .workspace_assets import _read_lock

        gate = _read_lock(self.owner_home, ('.asset-batch.lock',)) if self._read_only else nullcontext()
        with gate, self._locked():
            yield

    # 函数用途: 同一把锁内核验定义和入口，匹配代码不需要打开运行摘要库。
    def _script_digest(self, view, name):
        from ..workflows.datasource_runtime import script_execution_record

        text = view._metadata_text(name)
        if text is None:
            return None
        prepared = view._prepared_metadata(name, text)
        snapshot = script_execution_record(self.owner_home, name, self.workspace_root)
        code = snapshot["code"] if snapshot is not None else view._text(name, prepared["entrypoint"])
        if code is None:
            raise ValueError("脚本代码文件缺失")
        raw = code.encode("utf-8")
        # 运行栈冻结的正文不能冒充磁盘上同名文件的当前内容。
        path = None if snapshot is not None else str(view.owner_home / view.collection / name / prepared["entrypoint"])
        return sha256(raw).hexdigest(), path, len(raw)

    # 函数用途: 保持原项目、本人、全局的遮蔽顺序，按 ID 依次给出指纹；坏项不暴露低层同名脚本。
    def iter_code_hashes(self):
        from .workspace_assets import _ASSET_LIST_CHUNK_ROWS, WorkspaceAssetOverlay

        overlay = WorkspaceAssetOverlay(self.workspace_root, owner_home=self.owner_home,
                                        builtin_roots=self._global_roots)
        layers, names = [], set()
        for root, layer in overlay._layers():
            view = self if layer == "owner" and self.workspace_root is None else self._global_view(root)
            errors = []
            with view._hash_read():
                identifiers = set(view._ids(errors=errors))
            for error in errors:
                logging.getLogger(__name__).warning("SCRIPT_HASH_INVALID_ID id=%s error=%s",
                                                    error["id"], error["error_type"])
            layers.append((view, identifiers))
            names.update(identifiers)
        ordered = sorted(names)
        for start in range(0, len(ordered), _ASSET_LIST_CHUNK_ROWS):
            page = ordered[start:start + _ASSET_LIST_CHUNK_ROWS]
            pending, digests = set(page), {}
            for view, identifiers in layers:
                selected = pending & identifiers
                if not selected:
                    continue
                with view._hash_read():
                    for name in selected:
                        try:
                            digest = self._script_digest(view, name)
                        except (OSError, ValueError, TypeError, KeyError) as exc:
                            pending.remove(name)
                            logging.getLogger(__name__).warning("SCRIPT_HASH_UNAVAILABLE id=%s error=%s",
                                                                name, type(exc).__name__)
                        else:
                            if digest is not None:
                                pending.remove(name)
                                digests[name] = digest
            for name in page:
                if name in digests:
                    digest, path, size = digests[name]
                    yield digest, name, path, size

    # LLM: 删除前验证代码及元数据，基座拒绝所有链接和未支持目录；不执行文件。
    # 函数用途: 删除单个脚本目录，缺失返回False。
    def delete_script(self, script_id):
        safe_asset_id(script_id)
        with self._locked():
            if self._get(script_id) is None:
                return False
            deleted = self._delete(script_id)
            if deleted:
                from .description_scope import remove_description_block
                # 同锁内尽力清掉描述旁路文件与持久化抽屉目录；定义已删，清理失败不改删除结果。
                try:
                    remove_description_block(self.owner_home, 'script', script_id)
                except (OSError, ValueError):
                    pass
                try:
                    remove_script_drawer(self.owner_home, script_id)
                except (OSError, ValueError):
                    pass
            return deleted

    # 函数用途: 仅在运行摘要库已存在时按索引轻量读取最近几次运行结果，冷读绝不建库。
    def recent_runs(self, script_id: str, *, limit: int = 5) -> list[dict]:
        safe_asset_id(script_id)
        db_path = self.owner_home / 'data' / 'asset_run_summary.sqlite3'
        if limit <= 0 or not db_path.is_file() or db_path.is_symlink():
            return []
        try:
            from ..workflows.run_summary_index import RunSummaryIndex, generation

            snapshot = self._summary_snapshot(script_id)
            if snapshot is None:
                return []
            gen = generation(snapshot.get('metadata') or {})
            with RunSummaryIndex(self.owner_home).connection() as conn:
                rows = conn.execute(
                    'SELECT payload FROM summary_runs INDEXED BY summary_order '
                    'WHERE kind=? AND asset_id=? AND generation=? AND payload IS NOT NULL '
                    'ORDER BY run_at DESC, run_id DESC LIMIT ?',
                    ('script', script_id, gen, int(limit)),
                ).fetchall()
            return [clean_json(json.loads(row[0])) for row in rows if row and row[0]]
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return []

    # LLM: 沿本Owner原锁和元数据事务更新运行闸，不读取其他Owner或执行代码，保留代码、声明及历史。
    # 函数用途: 开启或停用已有固化脚本并返回持久化描述符。
    def set_enabled(self, script_id: str, enabled: bool) -> AssetDescriptor:
        if type(enabled) is not bool:
            raise ValueError('enabled必须是布尔值')
        with self._locked():
            record = self._required(script_id)
            descriptor = replace(_record_descriptor(record), enabled=enabled)
            self._write(descriptor.to_dict() | {key: record[key]
                for key in ('entrypoint', 'interpreter', 'timeout_seconds')})
            return _record_descriptor(self._readback_after_commit(script_id))

    # LLM: 展示投影直读聚合；存储私有迁移元数据不进入公开定义，保留旧调度固定引用。
    # 函数用途: 为公开脚本读口返回最新事务摘要。
    def _summary_projection(self, record):
        if record is None or record.get('scope_layer', 'owner') != 'owner':
            return record
        from ..workflows.run_summary_spool import project
        metadata = dict(record.get('metadata', {}))
        # 启动只消费定义，最新统计由本轮 ingest 在同一连接内合并并返回。公开查看仍现读聚合。
        if not self._for_execution:
            summary = project(self.owner_home, 'script', record['id'], RuntimeSummary.from_dict(record['runtime_summary']), metadata)
            record = {**record, 'runtime_summary': summary.to_dict()}
        metadata.pop('_run_summary_spool', None)
        metadata.pop('_run_summary_generation', None)
        return {**record, 'metadata': metadata}

    # LLM: 仅用于摘要来源选择，不供执行；并发事务中原子元数据版本可认领来源，但不恢复事务或写其目录。
    # 函数用途: 无锁读取完整安全元数据快照，保留原返回字段并有限重读原子替换。
    def _summary_snapshot(self, script_id):
        try:
            raw = read_bytes_beneath(self.owner_home, (self.collection, script_id, self.filename),
                                     max_bytes=MAX_ASSET_BYTES, snapshot_retries=2 if _supports_dir_fd() else 0)
        except FileNotFoundError:
            return None
        if raw is None:
            return None
        return self._materialize_script(script_id, raw)

    # LLM: 不走get_script的Owner根锁；只认实际只读来源，项目覆盖不把摘要写到同名Owner。
    # 函数用途: 为摘要选择实际来源，返回记录及是否允许写本Owner。
    def _summary_source(self, script_id):
        safe_asset_id(script_id)
        if self.workspace_root is not None:
            from . import workspace_asset_home

            view = self._global_view(workspace_asset_home(self.workspace_root))
            record = view._summary_snapshot(script_id)
            if record is not None:
                return {**record, 'scope_layer': 'workspace', 'source_scope': 'workspace'}, False
        record = self._summary_snapshot(script_id)
        if record is not None:
            return record, not self._read_only
        for root in self._global_roots:
            view = self._global_view(root)
            record = view._summary_snapshot(script_id)
            if record is not None:
                return view._mark_global(record), False
        raise KeyError(script_id)

    # LLM: 非阻塞调用直接提交SQLite聚合，不取Owner根锁；返回值仍保持旧定义快照契约。
    # 函数用途: 记录脚本摘要，可显式同步保存定义快照，run_id用于跨调用与重启幂等。
    def record_run_summary(self, script_id, status, duration_ms, run_at=None, *, last_error="", blocking=True, run_id=""):
        from ..workflows import run_summary_spool

        if type(blocking) is not bool:
            raise ValueError('blocking必须是布尔值')
        record, writable = self._summary_source(script_id)
        if not writable:
            return record
        run_summary_spool.record(self.owner_home, 'script', script_id,
                                {'status': status, 'duration_ms': duration_ms, 'run_at': run_at,
                                 'last_error': last_error, 'run_id': run_id},
                                 RuntimeSummary.from_dict(record['runtime_summary']), record['metadata'])
        return self.fold_run_summaries(script_id) if blocking else record

    # LLM: 原根锁下重新读定义，SQLite负责去重；写回固定大小摘要，ACK失败可重放。
    # 函数用途: 显式迁移本脚本旧spool并保存摘要快照，项目及全局来源仍保持只读。
    def fold_run_summaries(self, script_id):
        from ..workflows import run_summary_spool

        selected, writable = self._summary_source(script_id)
        if not writable:
            return selected
        with self._locked():
            record = self._required(script_id)
            descriptor = _record_descriptor(record)
            options = {key: record[key] for key in ('entrypoint', 'interpreter', 'timeout_seconds')}

            # LLM: 回调只提交同一锁内取得的定义；不能先ACK或独立保存幂等清单。
            # 函数用途: 以原资产事务原子提交合并的摘要及幂等元数据。
            def commit(summary, metadata):
                self._write(replace(descriptor, runtime_summary=summary, metadata=metadata).to_dict() | options)

            run_summary_spool.fold(self.owner_home, 'script', script_id, descriptor.runtime_summary,
                                   descriptor.metadata, commit)
            return self._readback_after_commit(script_id)
