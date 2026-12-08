# LLM: 描述块格式与 R2 判定沿 asset_description；本模块只负责三类资产的落点、锁内合并与写入口，不新增任何锁。
# 模块用途: 工作流、固定脚本、skill 的描述读写：
#   - 工作流、固定脚本：描述块在描述符 metadata["asset_description"]。原存储锁内由 merge_description 合并：
#     入参自带的描述块一律忽略并沿用旧块；只有工具打开的 description_scope 或 set_asset_description 才写新块。
#   - skill：显式描述块在 skill 目录 skill_meta.json 的顶层 asset_description 键；没有显式块时取 SKILL.md
#     头部 description，来源记 agent、版本 0，展示为"来自 SKILL.md"。内置、共享、插件、工作区 skill 只读。
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path

from . import safe_asset_id
from .asset_description import (
    DESCRIPTION_KEY,
    AssetDescriptionError,
    apply_description,
    description_block_of,
    description_view,
    public_description_fields,
    require_description_for_logic_change,
)

_SCOPE = ContextVar('asset_description_scope', default=None)
# 显式描述块可以写入的 skill 来源；其余来源（builtin/shared/plugin/workspace）只读。
_WRITABLE_SKILL_SOURCES = frozenset({'owner', 'learned'})


# LLM: 只认非空文本；文本合法性提前用纯函数校验，失败时尚未进入任何存储锁。
# 函数用途: 规范调用方给的描述参数，缺省或空白返回 None。
def _requested_text(description, *, by_kind, by_display=''):
    if description is None or isinstance(description, str) and not description.strip():
        return None
    apply_description(None, description, by_kind=by_kind, by_display=by_display)
    return description.strip()


# LLM: 作用域只绑定同一 owner、同一 kind、同一资产，且只消费一次；嵌套保存其它资产不受影响。
# 函数用途: 为一次受 R2 约束的保存打开描述作用域，供原存储在锁内合并描述块。
@contextmanager
def description_scope(owner_home, kind, asset_id, description=None, *, by_kind='agent', by_display='',
                      change_summary=''):
    state = {'key': (str(Path(owner_home).absolute()), kind, asset_id),
             'text': _requested_text(description, by_kind=by_kind, by_display=by_display),
             'by_kind': by_kind, 'by_display': by_display, 'change_summary': change_summary, 'consumed': False}
    token = _SCOPE.set(state)
    try:
        yield state
    finally:
        _SCOPE.reset(token)


# LLM: 调用方必须持有原存储锁；logic_changed 是惰性回调，只有本资产的作用域生效时才计算，其它写入口零额外成本。
# 函数用途: 生成要落盘的 metadata：沿用旧描述块，或在作用域内按 R2 写入新描述块。
def merge_description(owner_home, kind, asset_id, previous_metadata, metadata, *, created, logic_changed):
    block = description_block_of(previous_metadata)
    state = _SCOPE.get()
    if (state is not None and not state['consumed']
            and state['key'] == (str(Path(owner_home).absolute()), kind, asset_id)):
        state['consumed'] = True
        text = state['text']
        if created or logic_changed():
            require_description_for_logic_change(True, text)
        if text is not None and text != description_view(block)['text']:
            block = apply_description(block, text, by_kind=state['by_kind'], by_display=state['by_display'],
                                      change_summary=state['change_summary'])
    merged = {key: value for key, value in dict(metadata).items() if key != DESCRIPTION_KEY}
    if block is not None:
        merged[DESCRIPTION_KEY] = block
    return merged


# LLM: 逻辑身份沿执行引用；启停开关和 owner 归属不算逻辑，展示字段已由工作流执行引用排除。
# 函数用途: 计算工作流定义字典（to_dict 形状）的逻辑身份。
def workflow_logic_ref(value):
    from .workflow_store import execution_definition_ref

    descriptor = {**value['descriptor'], 'enabled': True, 'owner_id': ''}
    return execution_definition_ref({**value, 'descriptor': descriptor, 'enabled': True})


# LLM: 平铺脚本记录须含 code；启停开关和 owner 归属不算逻辑。
# 函数用途: 计算固定脚本记录的逻辑身份。
def script_logic_ref(record):
    from .descriptor import execution_definition_ref

    return execution_definition_ref({**record, 'enabled': True, 'owner_id': ''}, kind='script')


# LLM: CAS 只比较存储 revision；不一致不写任何字节。
# 函数用途: 校验调用方给的 expected_revision。
def _check_revision(current, expected_revision):
    if expected_revision is not None and expected_revision != current:
        raise AssetDescriptionError('ASSET_REVISION_CONFLICT', f'expected={expected_revision}, actual={current}')


# LLM: Wave 2 回填和插件写入口共用；R2 不适用于只改描述。原存储锁内读、比对 CAS、写回，不新建锁；
#   描述只放 metadata，历史指纹不变，因此不产生新的逻辑版本，运行统计代次保持。
# 函数用途: 从代码写入工作流、固定脚本或 skill 的描述，返回对外描述字段与新的存储 revision。
def set_asset_description(owner_home, kind, asset_id, text, *, by_kind, by_display='', change_summary='',
                          expected_revision=None) -> dict:
    if kind not in ('workflow', 'script', 'skill'):
        raise AssetDescriptionError('ASSET_KIND_INVALID', 'kind 只能是 workflow、script 或 skill')
    text = _requested_text(text, by_kind=by_kind, by_display=by_display)
    if text is None:
        raise AssetDescriptionError('ASSET_DESCRIPTION_INVALID', '描述不能为空')
    options = {'by_kind': by_kind, 'by_display': by_display, 'change_summary': change_summary}
    if kind == 'skill':
        return _set_skill_description(Path(owner_home), asset_id, text, options, expected_revision)
    safe_asset_id(asset_id)
    if kind == 'workflow':
        from .workflow_store import WorkflowStore

        store = WorkflowStore(owner_home)
        with store._locked():
            current = store._get(asset_id)
            if current is None:
                raise AssetDescriptionError('ASSET_NOT_FOUND', f'当前 owner 没有工作流 {asset_id}')
            _check_revision(current.descriptor.revision, expected_revision)
            if description_view(description_block_of(current.descriptor.metadata))['text'] != text:
                with description_scope(owner_home, 'workflow', asset_id, text, **options):
                    current = store._save(current)
        return {'kind': 'workflow', 'id': asset_id, 'revision': current.descriptor.revision,
                **public_description_fields(description_block_of(current.descriptor.metadata))}
    from .script_store import ScriptStore, _record_descriptor

    store = ScriptStore(owner_home)
    with store._locked():
        record = store._get(asset_id)
        if record is None:
            raise AssetDescriptionError('ASSET_NOT_FOUND', f'当前 owner 没有固定脚本 {asset_id}')
        _check_revision(record['revision'], expected_revision)
        block = description_block_of(record.get('metadata'))
        if description_view(block)['text'] != text:
            descriptor = _record_descriptor(record)
            metadata = {**descriptor.metadata, DESCRIPTION_KEY: apply_description(block, text, **options)}
            store._write(replace(descriptor, metadata=metadata).to_dict()
                         | {key: record[key] for key in ('entrypoint', 'interpreter', 'timeout_seconds')})
            record = store._readback_after_commit(asset_id)
    return {'kind': 'script', 'id': asset_id, 'revision': record['revision'],
            **public_description_fields(description_block_of(record.get('metadata')))}


# LLM: 显式块优先；没有显式块时用 SKILL.md 头部 description（即描述符 summary），版本 0、来源 agent，不写盘。
# 函数用途: 生成 skill 的对外描述字段，额外给出 description_origin 供查看命令标注"来自 SKILL.md"。
def skill_description_fields(descriptor, *, include_history=False) -> dict:
    metadata = descriptor.get('metadata') if isinstance(descriptor, dict) else None
    block = description_block_of(metadata)
    if description_view(block)['text']:
        return {**public_description_fields(block, include_history=include_history), 'description_origin': 'block'}
    summary = descriptor.get('summary') if isinstance(descriptor, dict) else ''
    summary = summary.strip() if isinstance(summary, str) else ''
    fields = {'description': summary, 'description_revision': 0, 'description_updated_at': '',
              'description_updated_by': None, 'description_source': 'agent' if summary else 'none',
              'description_origin': 'skill_md' if summary else 'none'}
    if include_history:
        fields['description_history'] = []
    return fields


# LLM: 只在当前 owner 原生 skill 目录写侧文件；先按授权根找准确目录和来源，再在原资产根锁与侧文件锁内读改写。
#   CAS 比对侧文件 revision（缺省 0），写入沿 next_asset_revision 递增；不改 SKILL.md 正文和内容 hash。
# 函数用途: 写入或更新 skill 的显式描述块；内置、共享、插件、工作区 skill 拒绝写入。
def _set_skill_description(owner_home, skill_id, text, options, expected_revision):
    from ..common.json_io import locked_json_path
    from ..common.nofollow_fs import write_text_atomic_beneath
    from . import asset_root_lock, next_asset_revision
    from .descriptor import clean_json
    from .skill_adapter import (
        _catalog_descriptor,
        _catalog_paths,
        _directory,
        _sidecar,
        get_owner_skill_descriptor,
    )

    home = owner_home.absolute()
    try:
        descriptor = get_owner_skill_descriptor(home, skill_id, skill_roots(home))
    except FileNotFoundError:
        raise AssetDescriptionError('ASSET_NOT_FOUND', f'当前 owner 没有 skill {skill_id}') from None
    source = descriptor['metadata'].get('source', '')
    if source not in _WRITABLE_SKILL_SOURCES:
        raise AssetDescriptionError('ASSET_READ_ONLY', f'{source or "该"} skill 只读：显示 SKILL.md 自带描述，'
                                    '不能写描述；需要不同描述时请先复制成自己的 skill')
    stable = descriptor['metadata'].get('stable_id', '')
    matches = []
    for path, found in _catalog_paths(home):
        try:
            if found == source and _catalog_descriptor(path, found, '', False)['metadata']['stable_id'] == stable:
                matches.append(path.parent)
        except (ValueError, OSError):
            continue
    if len(matches) != 1:
        raise AssetDescriptionError('ASSET_NOT_FOUND', f'skill {skill_id} 的目录不唯一或不存在')
    directory = _directory(matches[0])
    parts = (*directory.relative_to(home).parts, 'skill_meta.json')
    with asset_root_lock(home), locked_json_path(directory / 'skill_meta.json'):
        meta = _sidecar(directory)
        current = meta.get('revision', 0)
        _check_revision(current, expected_revision)
        block = meta.get(DESCRIPTION_KEY) if isinstance(meta.get(DESCRIPTION_KEY), dict) else None
        if description_view(block)['text'] != text:
            meta[DESCRIPTION_KEY] = apply_description(block, text, **options)
            meta['revision'] = next_asset_revision(meta)
            write_text_atomic_beneath(home, parts, json.dumps(clean_json(meta), ensure_ascii=False,
                                                              allow_nan=False) + '\n')
            meta = _sidecar(directory)
    return {'kind': 'skill', 'id': descriptor['id'], 'revision': meta.get('revision', 0),
            **public_description_fields(meta.get(DESCRIPTION_KEY))}


# LLM: 与 SkillService.base_roots 同序加入共享与内置根；home 根只按 owners/ 布局从 owner 根推出，纯路径计算，
#   不读模型参数、不建目录；不在 owners/ 布局下（测试或旧单 owner home）时没有共享/内置根。
# 函数用途: 给 skill 查看和描述写入返回额外的共享/内置发现根。
def skill_roots(owner_home):
    from ..common.home_paths import home_paths

    home = Path(owner_home).absolute()
    root = next((parent.parent for parent in home.parents if parent.name == 'owners'), None)
    if root is None:
        return ()
    paths = home_paths(root)
    return ((paths.shared_skills_dir, 'shared'), (paths.shared_builtin_dir, 'builtin'))
