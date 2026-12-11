# LLM: 普通发现只读明确根；有快照只投影enabled_entries，不补扫或执行正文。
# 模块用途: 共用安全codec和根声明提供技能资产投影及准确来源匹配。
"""安全投影Skill资产，统一头部/侧文件绑定并消费已冻结的授权元数据。"""

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..capability.skill_snapshot import SkillSnapshotError
from ..capability.skills import (
    _as_list,
    skill_catalog_roots,
    skill_enabled,
    split_skill_frontmatter,
)
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import list_names_beneath, read_bytes_beneath, write_text_atomic_beneath
from . import (
    _FATAL_ASSET_READ_ERRORS,
    asset_root_lock,
    canonical_skill_name,
    next_asset_revision,
    plain_asset_error_reason,
    record_asset_load_error,
    safe_asset_id,
    skill_asset_id,
    valid_skill_reference,
)
from .asset_description import DESCRIPTION_KEY, AssetDescriptionError
from .description_scope import description_preview_block
from .descriptor import AssetDescriptor, AssetRefs, clean_json

# 常量用途: 启停前像核对在任何写入之前失败时的结构化原因，调用方据此确认本次没有写入原生字节。
SKILL_ENABLED_CAS_REFUSED = 'enabled_preimage_changed_before_write'


# LLM: 不resolve模型路径以保留链接拒绝，输入必须是目录或准确SKILL.md，不从元数据取得路径。
# 函数用途: 规范单个技能位置，所有实际读写仍沿nofollow链执行。
def _directory(value):
    path = Path(value).absolute()
    if path.name == 'SKILL.md':
        return path.parent
    if path.suffix == '.md':
        raise ValueError('技能文件必须名为SKILL.md')
    return path


# LLM: 根须来自调用方授权；普通单链接文件有界读取，缺失可空，损坏和链接拒绝不能吞掉。
# 函数用途: 安全读取技能正文或侧元数据的UTF-8文本，不创建文件。
def _text(directory, filename):
    raw = read_bytes_beneath(directory, (filename,), max_bytes=4 * 1024 * 1024)
    return None if raw is None else raw.decode('utf-8')


# LLM: Card和资产提取只用一个有界安全codec。
# 函数用途: 从唯一frontmatter入口取得头部。
def _frontmatter(text):
    return split_skill_frontmatter(text)[0]


# LLM: JSON侧文件缺失是合法空扩展，非法JSON/非对象明确失败；不把坏内容覆盖成新对象。
# 函数用途: 读取同目录技能扩展，供提取及锁内更新复用。
def _sidecar(directory):
    text = _text(directory, 'skill_meta.json')
    value = {} if text is None else json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('skill_meta.json必须是对象')
    return value


# LLM: 引用沿既有AssetRefs类型与安全ID校验，排序去重后统一限额；普通扩展仍由侧文件覆盖。
# 函数用途: 为提取、catalog和快照提供唯一的头部/侧文件引用并集合并。
def _merged_metadata(front, side, *, max_refs_per_kind=64):
    front_refs = AssetRefs.from_dict(front.get('refs', {})).to_dict()
    side_refs = AssetRefs.from_dict(side.get('refs', {})).to_dict()
    refs = {kind: sorted(set(front_refs[kind]) | set(side_refs[kind]))[:max_refs_per_kind]
            for kind in ('workflows', 'scripts', 'skills', 'monitors')}
    if 'skill_dir' in front_refs or 'skill_dir' in side_refs:
        refs['skill_dir'] = side_refs.get('skill_dir', front_refs.get('skill_dir', ''))
    return {**front, **side, 'refs': refs}


# LLM: Owner身份由可信调用参数给出，frontmatter/sidecar不能扩权；refs单独求并集，正文无回传。
# 函数用途: 提取单个技能的标准字典，支持目录和SKILL.md路径。
def extract_skill_descriptor(skill_dir_or_md_path, owner_id=''):
    directory = _directory(skill_dir_or_md_path)
    text = _text(directory, 'SKILL.md')
    if text is None:
        raise FileNotFoundError('Skill正文不存在')
    return _descriptor(directory, _merged_metadata(_frontmatter(text), _sidecar(directory)), owner_id)


# LLM: 共用资产键派生，已合法ID保持原值；非ASCII名称绝不直接拼成未验证路径。
# 函数用途: 为中文、空格等技能目录名生成可供资产协议使用的确定性ID。
def _skill_id(name):
    return skill_asset_id(name)


# LLM: 特殊目录身份仍从目录派生；enabled沿已合并头部/原侧文件的严格bool，出处保留在metadata，不授执行权。
# 函数用途: 将技能元数据转成插件可显示的标准提取Key，不携带正文或磁盘路径。
def _descriptor(directory, meta, owner_id):
    extensions = {key: meta.get(key, default) for key, default in (('when_to_use', ''), ('category', 'general'))}
    if any(not isinstance(value, str) for value in extensions.values()):
        raise ValueError('Skill适用场景和分类必须是字符串')
    summary = meta.get('description', meta.get('summary', ''))
    if not isinstance(summary, str):
        raise ValueError('Skill说明必须是字符串')
    special = _skill_id(directory.name) != directory.name
    refs = meta.get('refs', {})
    if not isinstance(refs, dict):
        raise ValueError('Skill refs必须是对象')
    refs = {**refs, **({'skill_dir': directory.name} if special else {})}
    descriptor = AssetDescriptor(id=_skill_id(directory.name if special else meta.get('id', directory.name)), kind='skill',
        name=directory.name if special else meta.get('name') or directory.name,
        summary=summary.strip(),
        version=str(meta.get('version', '1.0.0')), owner_id=owner_id,
        metadata={**meta.get('metadata', {}), **extensions}, enabled=meta.get('enabled', True),
        access_targets=meta.get('access_targets', ()), data_sources=meta.get('data_sources', ()),
        credential_refs=meta.get('credential_refs', ()), io_contract=meta.get('io_contract', {}),
        refs=refs, tags=_as_list(meta.get('tags'))).to_dict()
    return {**descriptor, **descriptor['metadata']}


# LLM: None保留、空容器清空；原路径锁保护读改写，全部验证后原子提交，未知侧元数据保留且统一去秘密键。
# 函数用途: 更新提取Key但绝不改SKILL.md正文，返回更新后的描述符。
def update_skill_extraction_keys(skill_dir, *, access_targets=None, data_sources=None, credential_refs=None, io_contract=None, tags=None):
    directory = _directory(skill_dir)
    if _text(directory, 'SKILL.md') is None:
        raise FileNotFoundError('Skill正文不存在')
    updates = {'access_targets': access_targets, 'data_sources': data_sources, 'credential_refs': credential_refs,
               'io_contract': io_contract, 'tags': tags}
    with locked_json_path(directory / 'skill_meta.json'):
        text = _text(directory, 'SKILL.md')
        if text is None:
            raise FileNotFoundError('Skill正文不存在')
        meta = {**_sidecar(directory), **{key: value for key, value in updates.items() if value is not None}}
        descriptor = _descriptor(directory, _merged_metadata(_frontmatter(text), meta), '')
        write_text_atomic_beneath(directory, ('skill_meta.json',), json.dumps(
            clean_json(meta), ensure_ascii=False, allow_nan=False) + '\n')
    return descriptor


# LLM: 只遍历显式root且逐层nofollow，坏子树隔离；中断不作为坏文件吞掉。
# 函数用途: 收集一个根目录中的准确SKILL.md路径，不创建目录或缓存。
def _skill_paths(root, *, skip_learned=False):
    path = Path(root).absolute()
    if path.name == 'SKILL.md':
        yield path
        return
    pending = [()]
    while pending:
        parts = pending.pop()
        try:
            names = sorted(list_names_beneath(path, parts))
        except InterruptedError:
            raise
        except OSError:
            continue
        if 'SKILL.md' in names:
            yield path.joinpath(*parts, 'SKILL.md')
            continue
        if len(parts) >= 6:
            continue
        pending.extend((*parts, name) for name in reversed(names)
                       if not name.startswith('.') and not (skip_learned and not parts and name == 'learned')
                       and path.joinpath(*parts, name).is_dir())


# LLM: 根共用服务声明；仅同来源同目录遮蔽，显式其它来源仍可查询。
# 函数用途: 枚举实际文件和准确来源，不拿请求ID拼路径。
def _catalog_paths(home, extra_roots=(), workspace_root=None):
    home, seen = Path(home).absolute(), set()
    for root, source in skill_catalog_roots(home, workspace_root, extra_roots):
        for path in _skill_paths(root, skip_learned=root == home / 'skills'):
            key = (source, path.parent.name)
            if key not in seen:
                seen.add(key)
                yield path, source


# LLM: 保留内部路径入口，不能用它绕过已提供的授权快照。
# 函数用途: 复用唯一根声明枚举路径。
def _owner_skill_paths(home, extra_roots, workspace_root=None):
    for path, _ in _catalog_paths(home, extra_roots, workspace_root):
        yield path


# LLM: 显式来源保留plugin包段，裸名仅在已发现别名内匹配。
# 函数用途: 判断准确来源引用是否命中真实身份。
def _reference_matches(reference, aliases, source):
    if ':' not in reference:
        return reference in aliases
    requested_source, _, name = reference.rpartition(':')
    return requested_source == source and name in aliases


# LLM: 来源、稳定引用和hash只来自发现事实，头部或sidecar不能覆盖。
# 函数用途: 为标准资产附加不可伪造的投影身份和可选正文。
def _catalog_projection(descriptor, source, stable_id, content_hash, text, include_body):
    descriptor = {**descriptor, 'metadata': {
        **descriptor['metadata'], 'source': source, 'stable_id': stable_id, 'content_hash': content_hash}}
    if include_body:
        descriptor['body_markdown'] = text
    return descriptor


# LLM: 显式描述块只认 skill_meta.json 顶层键；SKILL.md 头部或 metadata 里的同名键一律丢弃，避免正文伪造描述历史。
#   描述符只放无历史的预览块（正文前 200 字），列表、拓扑、插件出口不带全文和历史；详情按需读侧文件全文。
# 函数用途: 把侧文件里的描述块压成预览放进描述符 metadata，目录发现和授权快照两条路径共用。
def _with_sidecar_description(descriptor, side):
    descriptor.pop(DESCRIPTION_KEY, None)
    descriptor['metadata'].pop(DESCRIPTION_KEY, None)
    preview = description_preview_block(side.get(DESCRIPTION_KEY)) if isinstance(side.get(DESCRIPTION_KEY), dict) else None
    if preview is not None:
        descriptor['metadata'][DESCRIPTION_KEY] = preview
    return descriptor


# LLM: 按发现根逐个核对来源与稳定引用，必须唯一命中；只读当前 owner 目录发现结果，不跟随链接。
# 函数用途: 找到一个 skill 描述符对应的准确目录。
def _owner_skill_directory(home, descriptor):
    source = descriptor['metadata'].get('source', '')
    stable = descriptor['metadata'].get('stable_id', '')
    matches = []
    for path, found in _catalog_paths(home):
        try:
            if found == source and _catalog_descriptor(path, found, '', False)['metadata']['stable_id'] == stable:
                matches.append(path.parent)
        except (ValueError, OSError):
            continue
    if len(matches) != 1:
        raise AssetDescriptionError('ASSET_NOT_FOUND', f"skill {descriptor['id']} 的目录不唯一或不存在")
    return _directory(matches[0])


# LLM: 目录描述符只带预览块；详情要全文与历史时才按目录读 skill_meta.json，找不到或没有显式块返回 None。
# 函数用途: 读取一个 skill 的完整显式描述块。
def read_skill_description_block(owner_home, descriptor):
    try:
        meta = _sidecar(_owner_skill_directory(Path(owner_home).absolute(), descriptor))
    except (AssetDescriptionError, OSError, ValueError):
        return None
    return dict(meta[DESCRIPTION_KEY]) if isinstance(meta.get(DESCRIPTION_KEY), dict) else None


# LLM: 来源和内容hash来自发现事实；稳定引用保留原生Unicode名称，安全资产ID仍从实际目录派生。
# 函数用途: 从发现文件生成来源固定的资产描述符。
def _catalog_descriptor(path, source, owner_id, include_body):
    text = _text(path.parent, 'SKILL.md')
    if text is None:
        raise FileNotFoundError('Skill正文不存在')
    side = _sidecar(path.parent)
    meta = _merged_metadata(_frontmatter(text), side)
    descriptor = _with_sidecar_description(_descriptor(path.parent, meta, owner_id), side)
    name = meta.get('name') or path.parent.name
    stable_id = valid_skill_reference(f'{source}:{name}')
    return _catalog_projection(descriptor, source, stable_id, sha256(text.encode('utf-8')).hexdigest(), text, include_body)


# LLM: 只读取entry中已授权的准确路径，nofollow与正文hash先于引用发表；侧开关不能复活禁用条目。
# 函数用途: 在快照组装时冻结合并refs和描述符metadata，不返回正文或新增候选。
def _freeze_skill_asset_metadata(entry):
    directory = Path(entry.path).parent
    if entry.frozen_path:
        from ..capability.skill_learning_versions import read_frozen_learned_body

        text = read_frozen_learned_body(entry)
    else:
        text = _text(directory, 'SKILL.md')
    if text is None:
        raise FileNotFoundError('Skill正文不存在')
    if sha256(text.encode('utf-8')).hexdigest() != entry.content_sha256:
        raise SkillSnapshotError('SKILL_SNAPSHOT_STALE', f'skill={entry.stable_id}')
    side = _sidecar(directory)
    meta = _merged_metadata(_frontmatter(text), side)
    if not entry.enabled or meta.get('enabled', True) is False:
        raise SkillSnapshotError('ASSET_DISABLED_BY_OWNER', f'skill={entry.stable_id}')
    descriptor = _with_sidecar_description(_descriptor(directory, meta, ''), side)
    fields = {key: descriptor[key] for key in
              ('version', 'access_targets', 'data_sources', 'credential_refs', 'io_contract')}
    return descriptor['refs'], descriptor['metadata'], fields


# LLM: 元数据只消费冻结entry并复核当前侧开关；只有显式include_body沿read_body核原hash/guard，不补扫候选。
# 函数用途: 将已启用条目投影为资产，目录/L1不提前读取Skill正文。
def _snapshot_descriptor(home, snapshot, entry, include_body):
    stable_id = valid_skill_reference(entry.stable_id)
    if stable_id != f'{entry.source}:{entry.name}':
        raise ValueError('Skill快照身份不一致')
    try:
        if not skill_enabled(Path(entry.path)):
            raise SkillSnapshotError('ASSET_DISABLED_BY_OWNER', f'skill={stable_id}')
        text = snapshot.read_body(stable_id) if include_body else ''
    except (InterruptedError, SkillSnapshotError):
        raise
    except (OSError, RuntimeError) as exc:
        raise ValueError('已授权Skill快照正文不可读') from exc
    if include_body and sha256(text.encode('utf-8')).hexdigest() != entry.content_sha256:
        raise ValueError('Skill快照正文已变化')
    directory = Path(entry.path).parent
    meta = {**entry.asset_fields, 'refs': entry.refs, 'metadata': entry.asset_metadata, 'id': _skill_id(directory.name),
            'name': entry.name, 'description': entry.description,
            'when_to_use': entry.when_to_use, 'category': entry.category, 'tags': list(entry.tags)}
    descriptor = _descriptor(directory, meta, home.name)
    return _catalog_projection(descriptor, entry.source, stable_id, entry.content_sha256, text, include_body)


def _skill_snapshot_error_reason(error) -> str:
    code = str(getattr(error, 'code', '') or '')
    message = str(getattr(error, 'message', '') or '')
    if code == 'SKILL_INVALID_FRONTMATTER' or 'frontmatter' in message.lower():
        return 'SKILL.md 头部格式损坏'
    if any(token in message for token in ('Expecting ', 'Unterminated string', 'Extra data',
                                          'Invalid control character', 'skill_meta.json')):
        return '元数据 JSON 格式损坏'
    return plain_asset_error_reason(ValueError(message or code or 'SKILL_READ_FAILED'))


# LLM: enabled_entries是唯一候选集合；别名只来自冻结逻辑名和实际目录，不拿别名拼路径或扩大来源。
# 函数用途: 投影授权快照并隔离无关损坏条目，按需将快照发现阶段的损坏Skill转为逐项错误。
def _snapshot_descriptors(home, snapshot, requested, include_body, *, errors=None):
    priority = {'workspace': 0, 'owner': 1, 'learned': 2, 'shared': 3, 'builtin': 4}
    entries = sorted(enumerate(snapshot.enabled_entries()),
                     key=lambda item: (priority.get(item[1].source, 5), item[0]))
    claimed = set()
    for _, entry in entries:
        if not entry.enabled:
            continue
        directory = Path(entry.path).parent.name
        aliases = (entry.name, directory, _skill_id(directory), _skill_id(entry.name))
        if requested is not None and not _reference_matches(requested, aliases, entry.source):
            continue
        try:
            descriptor = _snapshot_descriptor(home, snapshot, entry, include_body)
        except _FATAL_ASSET_READ_ERRORS:
            raise
        except (ValueError, OSError) as exc:
            if requested is not None:
                raise ValueError('请求的Skill快照损坏或不可读') from exc
            sid = _skill_id(directory or entry.name or '<unknown>')
            if sid not in claimed:
                claimed.add(sid)
                record_asset_load_error(errors, kind='skill', asset_id=sid, exc=exc, source=entry.source)
            continue
        claimed.add(descriptor['id'])
        yield Path(entry.path).parent.name, descriptor
    if requested is None and errors is not None:
        raw_errors = sorted(
            enumerate(getattr(snapshot, 'errors', ()) or ()),
            key=lambda item: (priority.get(getattr(item[1], 'source', ''), 5), item[0]),
        )
        for _, err in raw_errors:
            code = str(getattr(err, 'code', '') or '')
            source = str(getattr(err, 'source', '') or '')
            if code == 'ASSET_DISABLED_BY_OWNER' or source == 'capability_package':
                continue
            err_path = Path(str(getattr(err, 'path', '') or ''))
            raw_name = err_path.parent.name if err_path.name == 'SKILL.md' else err_path.name
            sid = _skill_id(raw_name) if raw_name else '<unknown>'
            if sid in claimed:
                continue
            claimed.add(sid)
            record_asset_load_error(
                errors,
                kind='skill',
                asset_id=sid,
                reason=_skill_snapshot_error_reason(err),
                error_type=code or 'SkillLoadError',
                source=source,
            )


# LLM: 有快照时不补扫；普通发现保留原稳定逻辑名、实际目录与安全键别名，来源仍精确匹配。
# 函数用途: 为列表和详情提供同一有序授权描述符流。
def _owner_descriptors(owner_home, extra_roots=(), *, workspace_root=None,
                       skill_snapshot=None, requested=None, include_body=False, errors=None):
    home = Path(owner_home).absolute()
    if skill_snapshot is not None:
        yield from _snapshot_descriptors(home, skill_snapshot, requested, include_body, errors=errors)
        return
    claimed = set()
    for path, source in _catalog_paths(home, extra_roots, workspace_root):
        aliases = (path.parent.name, _skill_id(path.parent.name))
        try:
            descriptor = _catalog_descriptor(path, source, home.name, include_body)
        except _FATAL_ASSET_READ_ERRORS:
            raise
        except (ValueError, OSError) as exc:
            if requested is not None and _reference_matches(requested, aliases, source):
                raise ValueError('请求的Skill文件损坏或不可读') from exc
            if requested is None:
                sid = _skill_id(path.parent.name)
                if sid not in claimed:
                    claimed.add(sid)
                    record_asset_load_error(errors, kind='skill', asset_id=sid, exc=exc, source=source)
            continue
        aliases += (descriptor['id'], descriptor['name'],
                    descriptor['metadata']['stable_id'].rsplit(':', 1)[-1],
                    canonical_skill_name(descriptor['metadata']['stable_id']))
        if requested is None:
            claimed.add(descriptor['id'])
        if requested is None or _reference_matches(requested, aliases, source):
            yield path.parent.name, descriptor


# LLM: 展示排序保持首个裸ID优先，显式来源详情不受列表去重影响；空快照不补扫，损坏项按需回传。
# 函数用途: 列出当前授权技能的标准字典。
def list_owner_skill_descriptors(owner_home, extra_roots=(), *,
                                 workspace_root: str | Path | None = None,
                                 skill_snapshot: Any | None = None,
                                 errors: list[dict[str, str]] | None = None):
    found = {}
    for _, descriptor in _owner_descriptors(
        owner_home, extra_roots, workspace_root=workspace_root, skill_snapshot=skill_snapshot, errors=errors
    ):
        found.setdefault(descriptor['id'], descriptor)
    return [found[key] for key in sorted(found)]


# LLM: stable_id严格匹配来源，原目录名仅用于既有只读查找，不作为磁盘路径。
# 函数用途: 读取裸ID或准确来源技能，并可附带同一授权版本的正文。
def get_owner_skill_descriptor(owner_home, skill_id, extra_roots=(), *,
                                workspace_root: str | Path | None = None,
                                skill_snapshot: Any | None = None, include_body=False):
    if not isinstance(skill_id, str) or not skill_id:
        raise ValueError('Skill引用必须是非空字符串')
    if ':' in skill_id:
        valid_skill_reference(skill_id)
    for _, descriptor in _owner_descriptors(
        owner_home, extra_roots, workspace_root=workspace_root, skill_snapshot=skill_snapshot,
        requested=skill_id, include_body=include_body
    ):
        return descriptor
    # 只说本 owner 的标准可写根与核对入口，不列其它根、不扫描磁盘；下一轮工具调用或下一次运行重建快照后可见。
    raise FileNotFoundError(
        f'Owner技能不存在: {skill_id}。普通 Skill 写到 {Path(owner_home) / "workspace" / ".agents" / "skills"}'
        '/<skill_id>/SKILL.md（或本轮 cwd 下的 .agents/skills/<skill_id>/SKILL.md）后，下一轮工具调用或下一次运行即可找到；'
        '先用 skill_search 列出已有 Skill 核对 id')


# LLM: 仅当前Owner原生skills目录可修改，builtin/shared/workspace不借裸ID扩权；正文与授权快照不重写。
# 类用途: 为跨用户投递提供原生技能启停入口，沿原侧元数据与资产恢复锁持久化。
class SkillAdapter:
    # LLM: 可信Owner根由调用方给出，构造不建目录、不扫描其它来源。
    # 函数用途: 绑定可管理的原生技能目录。
    def __init__(self, owner_home):
        self.owner_home = Path(owner_home).absolute()

    @contextmanager
    def _enabled_state(self, skill_id, *, writing):
        from .workspace_assets import _strict_skill_paths

        safe_asset_id(skill_id)
        with ExitStack() as locks:
            if writing:
                locks.enter_context(asset_root_lock(self.owner_home))
            matches = [path.parent for path in _strict_skill_paths(self.owner_home)
                       if extract_skill_descriptor(path)['id'] == skill_id]
            if len(matches) != 1:
                raise ValueError('Owner技能不存在或身份不唯一')
            directory = matches[0]
            if writing:
                locks.enter_context(locked_json_path(directory / 'skill_meta.json'))
            meta = _sidecar(directory)
            body = _text(directory, 'SKILL.md')
            if body is None:
                raise FileNotFoundError('Skill正文不存在')
            parts = (*directory.relative_to(self.owner_home).parts, 'skill_meta.json')
            yield directory, parts, body, meta

    def plan_enabled(self, skill_id, enabled):
        """读取一次原生启停前像并预测本次写入的版本摘要。"""
        # 预读不创建锁文件，写入前在原配额与资产锁内核对摘要。
        with self._enabled_state(skill_id, writing=False) as (directory, parts, body, meta):
            descriptor = _descriptor(directory, _merged_metadata(_frontmatter(body), meta), meta.get('owner_id', ''))
            original_sha = _enabled_state_sha(parts, body, meta)
            revision = next_asset_revision(meta)
            planned = {**meta, 'enabled': enabled, 'revision': revision}
            return {
                'original_revision': revision - 1,
                'original_sha': original_sha,
                'planned_sha': (_enabled_state_sha(parts, body, planned)
                                if bool(descriptor.get('enabled', True)) != enabled else original_sha),
                'staged_ref': list(parts),
            }

    # 配额先于资产和侧文件锁，条件写入在原子替换前核对完整前像。
    def set_enabled(self, skill_id, enabled, *, admission=None, expected_sha=None):
        from ..user_space.owner_quota import OwnerQuotaChange, owner_quota_enforcer_from_policy

        safe_asset_id(skill_id)
        if type(enabled) is not bool:
            raise ValueError('enabled必须是布尔值')
        home = self.owner_home
        if admission is None:
            with owner_quota_enforcer_from_policy(home).admission() as quota:
                return self.set_enabled(skill_id, enabled, admission=quota, expected_sha=expected_sha)
        with self._enabled_state(skill_id, writing=True) as (directory, parts, body, meta):
            if expected_sha is not None and _enabled_state_sha(parts, body, meta) != expected_sha:
                raise SkillSnapshotError('REVISION_CONFLICT', '启停前像已变化', reason=SKILL_ENABLED_CAS_REFUSED)
            meta.update(enabled=enabled, revision=next_asset_revision(meta))
            descriptor = _descriptor(directory, _merged_metadata(_frontmatter(body), meta), meta.get('owner_id', ''))
            raw = json.dumps(clean_json(meta), ensure_ascii=False, allow_nan=False) + '\n'
            admission.check((OwnerQuotaChange(home.joinpath(*parts), len(raw.encode())),))
            write_text_atomic_beneath(home, parts, raw)
        return descriptor


def _enabled_state_sha(parts, body, meta):
    # 侧文件的格式变化不改启停版本，正文、规范目录和侧文件修订共同绑定前像。
    encoded = json.dumps([list(parts), body, clean_json(meta)], ensure_ascii=False,
                         sort_keys=True, separators=(',', ':'), allow_nan=False)
    return sha256(encoded.encode()).hexdigest()
