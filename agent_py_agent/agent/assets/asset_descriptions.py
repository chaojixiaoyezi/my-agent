# LLM: 描述块格式与 R2 判定沿 asset_description；作用域与锁内合并在叶子模块 description_scope（原存储直接导入它，
#   不经本模块，避免导入环）；本模块只负责三类资产的描述写入口，不新增任何锁。
# 模块用途: 工作流、固定脚本、skill 的描述读写：
#   - 工作流、固定脚本：描述块在旁路文件 data/asset_descriptions/<kind>/<id>.json（不进描述符 metadata）。
#     只有工具打开的 description_scope（原存储锁内 merge_description）或 set_asset_description 才写新块。
#   - skill：显式描述块在 skill 目录 skill_meta.json 的顶层 asset_description 键；没有显式块时取 SKILL.md
#     头部 description，来源记 agent、版本 0，展示为"来自 SKILL.md"。内置、共享、插件、工作区 skill 只读。
from __future__ import annotations

import json
from pathlib import Path

from . import safe_asset_id
from .asset_description import (
    DESCRIPTION_KEY,
    AssetDescriptionError,
    apply_description,
    description_view,
    public_description_fields,
)
from .description_scope import (
    read_description_block,
    requested_text,
    skill_roots,
    update_description_block,
)

# 显式描述块可以写入的 skill 来源；其余来源（builtin/shared/plugin/workspace）只读。
_WRITABLE_SKILL_SOURCES = frozenset({'owner', 'learned'})


# LLM: CAS 只比较存储 revision；不一致不写任何字节。
# 函数用途: 校验调用方给的 expected_revision。
def _check_revision(current, expected_revision):
    if expected_revision is not None and expected_revision != current:
        raise AssetDescriptionError('ASSET_REVISION_CONFLICT', f'expected={expected_revision}, actual={current}')


# LLM: 调用方已持原存储锁；没有描述时版本为 0。R3 回填靠它做到"锁内确认没人改过描述才写"。
# 函数用途: 校验调用方给的 expected_description_revision。
def _check_description_revision(block, expected_description_revision):
    actual = description_view(block)['revision']
    if expected_description_revision is not None and actual != expected_description_revision:
        raise AssetDescriptionError('ASSET_REVISION_CONFLICT',
                                    f'description expected={expected_description_revision}, actual={actual}')


# LLM: Wave 2 回填和插件写入口共用；R2 不适用于只改描述。原存储锁内读定义、比对 CAS，只写描述旁路文件，
#   不重写定义：存储 revision 与历史版本都不变，运行统计代次保持；正文相同不写。expected_description_revision
#   给出时在同一把锁内再核描述版本（没有描述为 0），供 R3 回填绝不覆盖用户刚写的描述。
# 函数用途: 从代码写入工作流、固定脚本或 skill 的描述，返回对外描述字段与资产当前的存储 revision。
def set_asset_description(owner_home, kind, asset_id, text, *, by_kind, by_display='', change_summary='',
                          expected_revision=None, expected_description_revision=None) -> dict:
    if kind not in ('workflow', 'script', 'skill'):
        raise AssetDescriptionError('ASSET_KIND_INVALID', 'kind 只能是 workflow、script 或 skill')
    text = requested_text(text, by_kind=by_kind, by_display=by_display)
    if text is None:
        raise AssetDescriptionError('ASSET_DESCRIPTION_INVALID', '描述不能为空')
    options = {'by_kind': by_kind, 'by_display': by_display, 'change_summary': change_summary}
    if kind == 'skill':
        return _set_skill_description(Path(owner_home), asset_id, text, options, expected_revision,
                                      expected_description_revision)
    safe_asset_id(asset_id)
    if kind == 'workflow':
        from .workflow_store import WorkflowStore

        store = WorkflowStore(owner_home)
        with store._locked():
            current = store._get(asset_id)
            if current is None:
                raise AssetDescriptionError('ASSET_NOT_FOUND', f'当前 owner 没有工作流 {asset_id}')
            revision = current.descriptor.revision
            _check_revision(revision, expected_revision)
            _check_description_revision(read_description_block(store.owner_home, 'workflow', asset_id),
                                        expected_description_revision)
            block = update_description_block(store.owner_home, 'workflow', asset_id, text,
                                             owner_id=current.descriptor.owner_id, **options)
        return {'kind': 'workflow', 'id': asset_id, 'revision': revision, **public_description_fields(block)}
    from .script_store import ScriptStore

    store = ScriptStore(owner_home)
    with store._locked():
        record = store._get(asset_id)
        if record is None:
            raise AssetDescriptionError('ASSET_NOT_FOUND', f'当前 owner 没有固定脚本 {asset_id}')
        _check_revision(record['revision'], expected_revision)
        _check_description_revision(read_description_block(store.owner_home, 'script', asset_id),
                                    expected_description_revision)
        block = update_description_block(store.owner_home, 'script', asset_id, text,
                                         owner_id=record.get('owner_id', ''), **options)
    return {'kind': 'script', 'id': asset_id, 'revision': record['revision'], **public_description_fields(block)}


# LLM: 只在当前 owner 原生 skill 目录写侧文件；先按授权根找准确目录和来源，再在原资产根锁与侧文件锁内读改写。
#   CAS 比对侧文件 revision（缺省 0），写入沿 next_asset_revision 递增；不改 SKILL.md 正文和内容 hash。
# 函数用途: 写入或更新 skill 的显式描述块；内置、共享、插件、工作区 skill 拒绝写入。
def _set_skill_description(owner_home, skill_id, text, options, expected_revision, expected_description_revision=None):
    from ..common.json_io import locked_json_path
    from ..common.nofollow_fs import write_text_atomic_beneath
    from . import asset_root_lock, next_asset_revision
    from .descriptor import clean_json
    from .skill_adapter import _owner_skill_directory, _sidecar, get_owner_skill_descriptor

    home = owner_home.absolute()
    try:
        descriptor = get_owner_skill_descriptor(home, skill_id, skill_roots(home))
    except FileNotFoundError:
        raise AssetDescriptionError('ASSET_NOT_FOUND', f'当前 owner 没有 skill {skill_id}') from None
    source = descriptor['metadata'].get('source', '')
    if source not in _WRITABLE_SKILL_SOURCES:
        raise AssetDescriptionError('ASSET_READ_ONLY', f'{source or "该"} skill 只读：显示 SKILL.md 自带描述，'
                                    '不能写描述；需要不同描述时请先复制成自己的 skill')
    directory = _owner_skill_directory(home, descriptor)
    parts = (*directory.relative_to(home).parts, 'skill_meta.json')
    with asset_root_lock(home), locked_json_path(directory / 'skill_meta.json'):
        meta = _sidecar(directory)
        current = meta.get('revision', 0)
        _check_revision(current, expected_revision)
        block = meta.get(DESCRIPTION_KEY) if isinstance(meta.get(DESCRIPTION_KEY), dict) else None
        _check_description_revision(block, expected_description_revision)
        if description_view(block)['text'] != text:
            meta[DESCRIPTION_KEY] = apply_description(block, text, **options)
            meta['revision'] = next_asset_revision(meta)
            write_text_atomic_beneath(home, parts, json.dumps(clean_json(meta), ensure_ascii=False,
                                                              allow_nan=False) + '\n')
            meta = _sidecar(directory)
    return {'kind': 'skill', 'id': descriptor['id'], 'revision': meta.get('revision', 0),
            **public_description_fields(meta.get(DESCRIPTION_KEY))}
