"""四类一等公民资产（监控、工作流、固定脚本、skill）共用的描述块；纯函数，不读写存储。

存储约定（各存储自己负责落盘，本模块只管描述块本身）：
- 工作流、固定脚本、skill：放在描述符 metadata 的 DESCRIPTION_KEY 键下。描述符按严格字段表编解码，
  新增顶层字段会让回退后的旧版本拒读整条记录，所以描述只能放进 metadata。
- 监控（调度 job）：由调度存储决定落点，描述块格式与这里一致。

描述块格式：
    {"text": str, "revision": int, "updated_at": float(epoch 秒), "updated_by": {"kind": "user|agent", "display": str},
     "source": "user|agent", "history": [{"revision": int, "at": float, "by": {...}, "summary": str}, ...]}
历史只记版本、时间、修改人和改动摘要，不存旧正文，避免记录随每次改动膨胀。
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping
from datetime import datetime

DESCRIPTION_KEY = 'asset_description'
DESCRIPTION_SOURCES: tuple[str, ...] = ('user', 'agent')
# 描述正文最多的字符数。
DESCRIPTION_MAX_SIZE = 4000
# 描述历史最多保留的条数，只留最新的。
DESCRIPTION_HISTORY_ENTRIES = 20
# 单条历史里改动摘要最多的字符数。
DESCRIPTION_CHANGE_SUMMARY_MAX_SIZE = 200
# 修改人显示名最多的字符数。
DESCRIPTION_DISPLAY_MAX_SIZE = 64


# LLM: 错误码放在消息开头并带冒号，沿用资产工具按前缀识别错误码的约定。
# 类用途: 描述写入或 R2 校验失败时携带稳定错误码。
class AssetDescriptionError(ValueError):
    # LLM: code 只取调用方给定的稳定错误码，消息给人看。
    # 函数用途: 保存错误码并生成"错误码: 说明"格式的消息。
    def __init__(self, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.code = code


# LLM: 非文本返回空串；只压掉换行和首尾空白，不改正文内容。
# 函数用途: 把短字段压成有界单行文本。
def _bounded_line(value, limit: int) -> str:
    if not isinstance(value, str):
        return ''
    return ' '.join(value.split())[:limit]


# LLM: bool 不算数字；负数、非有限值都按 0 处理，读路径不抛错。
# 函数用途: 读取非负的 epoch 秒。
def _epoch(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    return number if number == number and 0.0 <= number < float('inf') else 0.0


# LLM: 修改人类型只认 user/agent，其它值一律按 agent 读；显示名截断到上限。
# 函数用途: 归一化"修改人"字段。
def _by(value) -> dict:
    if not isinstance(value, Mapping):
        return {'kind': 'agent', 'display': 'agent'}
    kind = value.get('kind') if value.get('kind') in DESCRIPTION_SOURCES else 'agent'
    return {'kind': kind, 'display': _bounded_line(value.get('display'), DESCRIPTION_DISPLAY_MAX_SIZE) or kind}


# LLM: 坏条目丢弃而不是报错；版本号必须是正整数。
# 函数用途: 归一化一条描述历史。
def _history_entry(value) -> dict | None:
    if not isinstance(value, Mapping):
        return None
    revision = value.get('revision')
    if type(revision) is not int or revision < 1:
        return None
    return {'revision': revision, 'at': _epoch(value.get('at')), 'by': _by(value.get('by')),
            'summary': _bounded_line(value.get('summary'), DESCRIPTION_CHANGE_SUMMARY_MAX_SIZE)}


# LLM: 纯函数，缺失或损坏的描述块按"无描述"读取，绝不抛错：读路径不能因为描述坏了而失败。
# 函数用途: 把存储里的描述块归一化成固定结构。
def description_view(block) -> dict:
    empty = {'text': '', 'revision': 0, 'updated_at': 0.0, 'updated_by': None, 'source': 'none', 'history': []}
    if not isinstance(block, Mapping):
        return empty
    text = block.get('text')
    if not isinstance(text, str) or not text.strip():
        return empty
    revision = block.get('revision')
    revision = revision if type(revision) is int and revision >= 1 else 1
    by = _by(block.get('updated_by'))
    source = block.get('source') if block.get('source') in DESCRIPTION_SOURCES else by['kind']
    raw_history = block.get('history') if isinstance(block.get('history'), list) else []
    history = [entry for entry in map(_history_entry, raw_history) if entry is not None]
    return {'text': text.strip()[:DESCRIPTION_MAX_SIZE], 'revision': revision, 'updated_at': _epoch(block.get('updated_at')),
            'updated_by': by, 'source': source, 'history': history[-DESCRIPTION_HISTORY_ENTRIES:]}


# LLM: 纯函数，不修改入参；正文去首尾空白后必须非空且不超上限，修改人只认 user/agent。
# 函数用途: 生成写入新描述后的描述块：版本加一，追加一条历史，历史只留最新若干条。
def apply_description(block, text, *, by_kind: str, by_display: str = '', now: float | None = None,
                      change_summary: str = '') -> dict:
    if not isinstance(text, str):
        raise AssetDescriptionError('ASSET_DESCRIPTION_INVALID', '描述必须是文本')
    text = text.strip()
    if not text:
        raise AssetDescriptionError('ASSET_DESCRIPTION_INVALID', '描述不能为空')
    if len(text) > DESCRIPTION_MAX_SIZE:
        raise AssetDescriptionError('ASSET_DESCRIPTION_INVALID', f'描述最多 {DESCRIPTION_MAX_SIZE} 字，当前 {len(text)} 字')
    if by_kind not in DESCRIPTION_SOURCES:
        raise AssetDescriptionError('ASSET_DESCRIPTION_INVALID', '修改人类型只能是 user 或 agent')
    current = description_view(block)
    at = round(_epoch(time.time() if now is None else now), 3)
    revision = current['revision'] + 1
    by = {'kind': by_kind, 'display': _bounded_line(by_display, DESCRIPTION_DISPLAY_MAX_SIZE) or by_kind}
    summary = (_bounded_line(change_summary, DESCRIPTION_CHANGE_SUMMARY_MAX_SIZE)
               or ('首次写入描述' if current['revision'] == 0 else '更新描述'))
    history = [*current['history'], {'revision': revision, 'at': at, 'by': by, 'summary': summary}]
    return {'text': text, 'revision': revision, 'updated_at': at, 'updated_by': by, 'source': by_kind,
            'history': history[-DESCRIPTION_HISTORY_ENTRIES:]}


# LLM: 0 表示从未写过，返回空串；其余按本机时区输出带偏移的 ISO 8601，精确到秒。
# 函数用途: 把 epoch 秒转成接口用的时间文本。
def _iso(epoch: float) -> str:
    if epoch <= 0:
        return ''
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec='seconds')


# LLM: 纯函数，只输出对外字段；没有描述时 source 为 none、正文为空串、修改人为 None。
# 函数用途: 生成接口和查看命令共用的描述字段。
def public_description_fields(block, *, include_history: bool = False) -> dict:
    view = description_view(block)
    fields = {'description': view['text'], 'description_revision': view['revision'],
              'description_updated_at': _iso(view['updated_at']),
              'description_updated_by': dict(view['updated_by']) if view['updated_by'] else None,
              'description_source': view['source']}
    if include_history:
        fields['description_history'] = [{'revision': entry['revision'], 'at': _iso(entry['at']),
                                          'by': dict(entry['by']), 'summary': entry['summary']}
                                         for entry in view['history']]
    return fields


# LLM: 纯函数，metadata 不是映射时按无描述处理。
# 函数用途: 从资产描述符 metadata 里取出描述块。
def description_block_of(metadata) -> dict | None:
    if not isinstance(metadata, Mapping):
        return None
    block = metadata.get(DESCRIPTION_KEY)
    return dict(block) if isinstance(block, Mapping) else None


# LLM: 纯函数，返回新字典，不修改调用者的 metadata。
# 函数用途: 把描述块放回资产描述符 metadata。
def with_description_block(metadata, block: Mapping) -> dict:
    merged = dict(metadata) if isinstance(metadata, Mapping) else {}
    merged[DESCRIPTION_KEY] = dict(block)
    return merged


# LLM: 规范 JSON 比较，键顺序不同不算改动；缺失与 None 视为相同；无法序列化的值按 repr 比较。
# 函数用途: 判断一次修改有没有动到"逻辑"字段，供 R2 校验使用。
def logic_changed(before, after, logic_keys: Iterable[str]) -> bool:
    before = before if isinstance(before, Mapping) else {}
    after = after if isinstance(after, Mapping) else {}
    for key in logic_keys:
        if _canonical(before.get(key)) != _canonical(after.get(key)):
            return True
    return False


# LLM: 只用于相等比较，不落盘。
# 函数用途: 生成值的规范 JSON 文本。
def _canonical(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    except (TypeError, ValueError):
        return repr(value)


# LLM: R2：逻辑有改动而调用方没给描述时拒绝；只改描述、或者逻辑没变，都放行。新建同码，但不说成"修改"。
# 函数用途: 执行"改逻辑必须同时给出描述"的校验。
def require_description_for_logic_change(changed: bool, description, *, created: bool = False) -> None:
    if changed and not (isinstance(description, str) and description.strip()):
        raise AssetDescriptionError('ASSET_DESCRIPTION_STALE', (
            '新建时必须给出 description：在这次调用最外层的 description 参数（和 definition 同级）里'
            '写给人看的完整逻辑描述，不要写进 definition 或 metadata') if created else
            '这次修改动了逻辑，请同时在 description 里给出修改后的完整描述')


# LLM: R4 提示用：只做大小写不敏感的子串匹配，短于 3 个字符的名字或 ID 不参与，避免误报。
# 函数用途: 找出描述正文里提到、但不在引用列表里的资产。
def mentioned_but_unreferenced(text, candidates: Iterable[tuple[str, str, str]],
                               referenced: Iterable[tuple[str, str]]) -> list[dict]:
    if not isinstance(text, str) or not text.strip():
        return []
    haystack = text.casefold()
    known = {(kind, asset_id) for kind, asset_id in referenced}
    found = []
    for kind, asset_id, name in candidates:
        if (kind, asset_id) in known:
            continue
        needles = [value for value in (asset_id, name) if isinstance(value, str) and len(value.strip()) >= 3]
        if any(_mentions(haystack, needle.casefold()) for needle in needles):
            found.append({'kind': kind, 'id': asset_id})
    return found


_ID_NEEDLE = re.compile(r'[0-9a-z_-]+')


# 函数用途: ID 形式的名字只按完整 ID 匹配，"app-check" 不算提到了 "tui1-app-check" 里的子串。
def _mentions(haystack: str, needle: str) -> bool:
    if _ID_NEEDLE.fullmatch(needle) is None:
        return needle in haystack
    return re.search(rf'(?<![0-9a-z_-]){re.escape(needle)}(?![0-9a-z_-])', haystack) is not None
