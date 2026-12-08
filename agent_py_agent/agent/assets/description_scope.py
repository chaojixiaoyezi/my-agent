# LLM: 叶子模块：只依赖 W0 描述块纯函数与标准库，原存储（工作流、固定脚本）与工具都可直接导入而不形成导入环；不新增锁。
# 模块用途: 描述作用域与锁内合并：工具在一次保存外打开作用域，原存储在自己的锁内按 R2 合并描述块；
#   其它写入口（插件、业务空间、提升、回滚、绑定、运行摘要折叠）没有作用域，一律沿用锁内旧块。
#   另给查看命令与 complete_draft 提供 skill 描述只读投影与共享/内置发现根（同样不导入存储）。
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .asset_description import (
    DESCRIPTION_KEY,
    apply_description,
    description_block_of,
    description_view,
    public_description_fields,
    require_description_for_logic_change,
)

_SCOPE = ContextVar('asset_description_scope', default=None)


# LLM: 只认非空文本；文本合法性提前用纯函数校验，失败时尚未进入任何存储锁。
# 函数用途: 规范调用方给的描述参数，缺省或空白返回 None。
def requested_text(description, *, by_kind, by_display=''):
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
             'text': requested_text(description, by_kind=by_kind, by_display=by_display),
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
