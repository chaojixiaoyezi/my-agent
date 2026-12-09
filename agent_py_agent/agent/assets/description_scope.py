# LLM: 叶子模块：只依赖 W0 描述块纯函数、common 层 nofollow 文件原语与脱敏函数和标准库，原存储（工作流、固定脚本）
#   与工具都可直接导入而不形成导入环；不新增锁，旁路文件只在调用方已持原存储锁时写。
# 模块用途: 工作流与固定脚本的描述旁路文件 <owner_home>/data/asset_descriptions/<kind>/<id>.json 的有界读与原子写，
#   描述作用域与锁内合并（R2）；描述块不进描述符 metadata，严格解码、运行摘要与基线写回都碰不到它。
#   其它写入口（插件、业务空间、提升、回滚、绑定、运行摘要折叠）没有作用域，旁路文件保持原样。
#   另给查看命令与 complete_draft 提供 skill 描述只读投影与共享/内置发现根（同样不导入存储）。
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..common.log_redaction import redact_sensitive_text
from ..common.nofollow_fs import (
    list_names_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_text_atomic_beneath,
)
from .asset_description import (
    DESCRIPTION_KEY,
    apply_description,
    description_block_of,
    description_view,
    public_description_fields,
    require_description_for_logic_change,
)

_SCOPE = ContextVar('asset_description_scope', default=None)
# 描述旁路文件的结构版本。
_SIDECAR_SCHEMA = 'asset_description_sidecar.v1'
# 描述旁路文件根，相对 owner 根。
_SIDECAR_DIR = ('data', 'asset_descriptions')
# 描述放在旁路文件里的资产种类；skill 的描述块在自己目录的 skill_meta.json。
SIDECAR_KINDS = frozenset({'workflow', 'script'})


# LLM: 只认非空文本；文本合法性提前用纯函数校验，失败时尚未进入任何存储锁。
# 函数用途: 规范调用方给的描述参数，缺省或空白返回 None。
def requested_text(description, *, by_kind, by_display=''):
    if description is None or isinstance(description, str) and not description.strip():
        return None
    apply_description(None, description, by_kind=by_kind, by_display=by_display)
    # 与资产编解码同一脱敏口：描述对模型可见，凭据样式片段不落盘。
    return redact_sensitive_text(description.strip())


# LLM: 作用域只绑定同一 owner、同一 kind、同一资产，且只消费一次；嵌套保存其它资产不受影响。
#   approval_error 是工具在锁外算好的 P1-4 拒绝（未批准时非 None）：锁内只在"已有资产且逻辑确实变了"时抛出，
#   只改描述或新建不受影响；锁内不读调度账本、不新增锁。
# 函数用途: 为一次受 R2 约束的保存打开描述作用域，供原存储在锁内合并描述块。
@contextmanager
def description_scope(owner_home, kind, asset_id, description=None, *, by_kind='agent', by_display='',
                      change_summary='', approval_error=None):
    state = {'key': (str(Path(owner_home).absolute()), kind, asset_id),
             'text': requested_text(description, by_kind=by_kind, by_display=by_display),
             'by_kind': by_kind, 'by_display': by_display, 'change_summary': change_summary, 'consumed': False,
             'approval_error': approval_error}
    token = _SCOPE.set(state)
    try:
        yield state
    finally:
        _SCOPE.reset(token)


# LLM: 资产 ID 已由原存储或工具按安全 ID 校验；这里只拼固定目录，nofollow 原语再逐段核验，不跟随链接。
# 函数用途: 返回描述旁路文件相对 owner 根的路径片段。
def _sidecar_parts(kind, asset_id):
    if kind not in SIDECAR_KINDS or not isinstance(asset_id, str) or not asset_id:
        raise ValueError(f'ASSET_DESCRIPTION_SIDECAR_INVALID: {kind}')
    return (*_SIDECAR_DIR, kind, asset_id + '.json')


# LLM: nofollow 有界读；缺失、损坏、超限、种类或 ID 不符都按"无描述"返回 None，读路径不因描述坏掉而失败。
#   上限远大于 4000 字正文加 20 条历史（历史只记版本、时间、作者和摘要）。
# 函数用途: 读取一个工作流或固定脚本的描述块（W0 格式，未归一化）。
def read_description_block(owner_home, kind, asset_id, *, max_bytes=256 * 1024):
    try:
        raw = read_bytes_beneath(Path(owner_home), _sidecar_parts(kind, asset_id), max_bytes=max_bytes)
        payload = json.loads(raw) if raw is not None else None
    except (OSError, ValueError, UnicodeError):
        return None
    if (not isinstance(payload, dict) or payload.get('schema_version') != _SIDECAR_SCHEMA
            or payload.get('kind') != kind or payload.get('id') != asset_id):
        return None
    block = payload.get('description')
    return dict(block) if isinstance(block, dict) else None


# LLM: 先列一次目录，只读确有旁路文件的资产；目录缺失或不可读时整体按无描述处理。
# 函数用途: 批量读取一组资产的描述块，返回 {asset_id: block}。
def read_description_blocks(owner_home, kind, asset_ids):
    if kind not in SIDECAR_KINDS:
        return {}
    try:
        names = frozenset(list_names_beneath(Path(owner_home), (*_SIDECAR_DIR, kind)))
    except (OSError, ValueError):
        return {}
    result = {}
    for asset_id in asset_ids:
        if isinstance(asset_id, str) and asset_id + '.json' in names:
            block = read_description_block(owner_home, kind, asset_id)
            if block is not None:
                result[asset_id] = block
    return result


# LLM: 只在调用方已持原存储锁（资产根锁 + 集合锁）时调用；同目录临时文件刷盘后原子替换，不建锁文件。
# 函数用途: 写入一个工作流或固定脚本的描述旁路文件。
def _write_description_block(owner_home, kind, asset_id, block, owner_id):
    text = json.dumps({'schema_version': _SIDECAR_SCHEMA, 'kind': kind, 'id': asset_id, 'owner': owner_id,
                       'description': block}, ensure_ascii=False, sort_keys=True, allow_nan=False) + '\n'
    write_text_atomic_beneath(Path(owner_home), _sidecar_parts(kind, asset_id), text)


# LLM: 只在调用方已持原存储锁时调用；文件不存在视为已删除，链接或非普通文件按 nofollow 原语报错。
# 函数用途: 删除一个工作流或固定脚本的描述旁路文件。
def remove_description_block(owner_home, kind, asset_id):
    unlink_file_beneath(Path(owner_home), _sidecar_parts(kind, asset_id))


# LLM: 调用方必须持原存储锁；正文相同不写；返回写后（或未变）的描述块，供 set_asset_description 复用。
# 函数用途: 在锁内按需更新一个资产的描述旁路文件。
def update_description_block(owner_home, kind, asset_id, text, *, by_kind, by_display='', change_summary='',
                             owner_id=''):
    block = read_description_block(owner_home, kind, asset_id)
    if text == description_view(block)['text']:
        return block
    block = apply_description(block, text, by_kind=by_kind, by_display=by_display, change_summary=change_summary)
    _write_description_block(owner_home, kind, asset_id, block, owner_id)
    return block


# LLM: 调用方必须持有原存储锁；logic_changed 是惰性回调，只有本资产的作用域生效时才计算，其它写入口零额外成本。
#   描述块不进 metadata：返回的 metadata 一律去掉同名键；需要写旁路文件时返回一个提交函数，由原存储在锁内、
#   定义落盘前调用（失败最多出现"描述比逻辑新"，不会出现"逻辑改了描述却没改"）。新建时残留的旁路文件
#   （同 ID 删除后重建、基线删除后升级）一律视为过期：有描述就覆盖成新块，没有就删除。
# 函数用途: 生成要落盘的 metadata 与可选的描述旁路文件提交函数，并在作用域内执行 R2。
def merge_description(owner_home, kind, asset_id, metadata, *, created, logic_changed, owner_id=''):
    merged = {key: value for key, value in dict(metadata).items() if key != DESCRIPTION_KEY}
    state = _SCOPE.get()
    if (state is None or state['consumed']
            or state['key'] != (str(Path(owner_home).absolute()), kind, asset_id)):
        return merged, (lambda: remove_description_block(owner_home, kind, asset_id)) if created else None
    state['consumed'] = True
    text = state['text']
    if created or logic_changed():
        if not created and state.get('approval_error') is not None:
            raise state['approval_error']
        require_description_for_logic_change(True, text, created=created)
    previous = None if created else read_description_block(owner_home, kind, asset_id)
    if text is None or (not created and text == description_view(previous)['text']):
        return merged, None
    block = apply_description(previous, text, by_kind=state['by_kind'], by_display=state['by_display'],
                              change_summary=state['change_summary'])
    return merged, lambda: _write_description_block(owner_home, kind, asset_id, block, owner_id)


# LLM: list 与目录摘要只带描述前 200 字、描述版本与来源，不带历史。
# 函数用途: 生成工具 list 每一行的描述摘要字段。
def description_list_fields(block, *, limit=200) -> dict:
    view = description_view(block)
    return {'description': view['text'][:limit], 'description_revision': view['revision'],
            'description_source': view['source']}


# LLM: 目录描述符 metadata 只放无历史的预览块（正文截前 200 字），模型可见的列表、拓扑、插件出口都不会带全文和历史；
#   全文与历史只在详情按需读侧文件。
# 函数用途: 把一个描述块压成可放进目录描述符的预览块，空描述返回 None。
def description_preview_block(block, *, limit=200):
    view = description_view(block)
    if not view['text']:
        return None
    return {'text': view['text'][:limit], 'revision': view['revision'], 'updated_at': view['updated_at'],
            'updated_by': view['updated_by'], 'source': view['source'], 'history': [],
            'truncated': len(view['text']) > limit}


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
