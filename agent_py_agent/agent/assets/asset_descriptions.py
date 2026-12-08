# LLM: 描述块格式与 R2 判定沿 asset_description；作用域与锁内合并在叶子模块 description_scope（原存储直接导入它，
#   不经本模块，避免导入环）；本模块只负责三类资产的描述写入口，不新增任何锁。
# 模块用途: 工作流、固定脚本、skill 的描述读写：
#   - 工作流、固定脚本：描述块在描述符 metadata["asset_description"]。原存储锁内由 merge_description 合并：
#     入参自带的描述块一律忽略并沿用旧块；只有工具打开的 description_scope 或 set_asset_description 才写新块。
#   - skill：显式描述块在 skill 目录 skill_meta.json 的顶层 asset_description 键；没有显式块时取 SKILL.md
#     头部 description，来源记 agent、版本 0，展示为"来自 SKILL.md"。内置、共享、插件、工作区 skill 只读。
from __future__ import annotations

import json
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
)
from .description_scope import description_scope, requested_text, skill_roots

# 显式描述块可以写入的 skill 来源；其余来源（builtin/shared/plugin/workspace）只读。
_WRITABLE_SKILL_SOURCES = frozenset({'owner', 'learned'})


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
    text = requested_text(text, by_kind=by_kind, by_display=by_display)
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
