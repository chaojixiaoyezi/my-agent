"""脚本演进的发布、草稿与旁路教训；机器决定只依赖结构化证据。"""
from __future__ import annotations

import ast
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from ..assets import _verify_directory_beneath, safe_asset_id
from ..assets.mutation_ledger import evolution_value_hash
from ..assets.revision_history import (
    asset_fingerprint,
    blob_put,
)
from ..assets.script_store import ScriptStore
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import read_bytes_beneath, write_text_atomic_beneath
from .asset_evolution_replay import (
    evolution_descriptor,
    merge_evolution_candidate,
    replay_evolution_candidate,
)
from .skill_learning_promotion import _commit


# LLM: 所有路径段来自宿主固定集合或safe_asset_id；原JSON writer保留nofollow与原子替换。
# 函数用途: 读取有界演进记录，不创建目录。
def read_evolution_json(home, parts):
    raw = read_bytes_beneath(Path(home), tuple(parts), max_bytes=4194304)
    value = json.loads(raw) if raw is not None else None
    if value is not None and not isinstance(value, dict):
        raise ValueError('evolution record must be an object')
    return value


# LLM: 调用者拥有领域锁；不保存回放输入或输出，只写JSON值。
# 函数用途: 原子保存一份演进记录。
def write_evolution_json(home, parts, value):
    write_text_atomic_beneath(Path(home), tuple(parts), json.dumps(value, ensure_ascii=False,
                                                                sort_keys=True, allow_nan=False) + '\n')


# LLM: 候选以精确代码hash和base编号去重，正文留blob；通知属于volatile出口，不写Tier1。
# 函数用途: 保存可人工处理的补丁提案。
def save_evolution_proposal(home, script_id, code, *, replay=None,
                            reason='', candidate=None, commit=None):
    safe_asset_id(script_id)
    digest = hashlib.sha256(code.encode()).hexdigest()
    identity = hashlib.sha256(json.dumps([script_id, digest, None], sort_keys=True).encode()).hexdigest()[:24]
    parts = ('data', 'asset_evolution', 'candidates', 'script', script_id, identity + '.json')
    # LLM: 本次同步回调才有写权；目录与记录沿原来源短门提交。
    # 函数用途: 去重创建提案，不把第二次后台重试变成新候选。
    def save():
        parent = _verify_directory_beneath(Path(home), parts[:-1], create=True)
        with locked_json_path(parent / parts[-1]):
            old = read_evolution_json(home, parts)
            if old is not None:
                return old
            sha = blob_put(home, code.encode())
            value = {'schema_version': 'asset_evolution_candidate.v1', 'candidate_id': identity,
                     'kind': 'script', 'asset_id': script_id, 'code_sha256': sha,
                     'base_version': None, 'status': 'proposal', 'reason': reason,
                     'replay': replay or {}, 'created_at': datetime.now(timezone.utc).isoformat(),
                     'overrides': {key: candidate[key] for key in ('summary', 'io_contract', 'entrypoint', 'interpreter', 'timeout_seconds')
                                   if candidate and key in candidate}}
            write_evolution_json(home, parts, value)
            return value
    return _commit(commit, save)


# 已有脚本只按当前修订执行回放与 CAS，不能从旧版本试用记录恢复代码。
def route_existing_script(home, script_id, code, *, maintenance_mode='observe', candidate=None,
                           replay=None, commit=None):
    store = ScriptStore(home)
    candidate = dict(candidate or {})
    gate = replay_evolution_candidate if replay is None else replay
    for attempt in range(2):
        old = store.get_script(script_id)
        if old is None or old.get('source_scope', 'owner') != 'owner':
            return {'status': 'skipped', 'reason': 'owner_script_missing'}
        descriptor, options = merge_evolution_candidate(script_id, candidate.get('summary', old['summary']), candidate, old)
        verdict = gate(home, script_id, code, descriptor, options=options)
        if verdict['verdict'] != 'passed' or maintenance_mode != 'autonomous':
            reason = 'observe_mode' if maintenance_mode != 'autonomous' else verdict['verdict']
            proposal = save_evolution_proposal(home, script_id, code,
                                               replay=verdict, reason=reason, candidate=candidate, commit=commit)
            return {'status': 'proposal', 'asset_id': script_id, 'candidate_id': proposal['candidate_id'], 'replay': verdict}
        new_payload = descriptor.to_dict() | options
        old_payload = evolution_descriptor(old).to_dict() | {key: old[key] for key in options}
        if asset_fingerprint(payload=new_payload, code=code) == asset_fingerprint(payload=old_payload, code=old['code']):
            return {'status': 'unchanged', 'asset_id': script_id, 'replay': verdict}
        try:
            submitted = _commit(commit, lambda: store.save_script(descriptor, code, expected_revision=old['revision'], **options))
        except ValueError:
            current = store.get_script(script_id)
            if attempt == 0 and current is not None and current['revision'] != old['revision']:
                continue
            proposal = save_evolution_proposal(home, script_id, code,
                                               replay=verdict, reason='cas_conflict', candidate=candidate, commit=commit)
            return {'status': 'proposal', 'asset_id': script_id, 'candidate_id': proposal['candidate_id'], 'reason': 'cas_conflict'}
        return {'status': 'promoted', 'asset_id': script_id, 'revision': submitted['revision'], 'replay': verdict}
    raise AssertionError('bounded CAS loop exhausted')


# LLM: AST位置由解析器确定，拒绝修改嵌套函数或类的另一个词法作用域。
# 类用途: 替换主函数内的完整字面量而非子串。
class _LiftEvolutionLiteralsLift(ast.NodeTransformer):
    def __init__(self, *, main, names, lifted):
        self._main = main
        self._names = names
        self._lifted = lifted

    # LLM: 原函数签名不变；嵌套定义整个保留。
    # 函数用途: 仅访问当前main函数的语句。
    def visit_FunctionDef(self, node):
        return self.generic_visit(node) if node is self._main else node

    # LLM: 类体和lambda的inputs绑定未知，不能隐式捕获调用参数。
    # 函数用途: 保留嵌套类。
    def visit_ClassDef(self, node):
        return node

    # LLM: lambda可能遮蔽inputs，保守不提升其中的字面量。
    # 函数用途: 保留lambda局部作用域。
    def visit_Lambda(self, node):
        return node

    # LLM: default仍是原常量，除调用方明确提供参数外行为不变。
    # 函数用途: 用inputs.get替换完整常量。
    def visit_Constant(self, node):
        if type(node.value) is str and node.value in self._names:
            key = self._names[node.value]
            self._lifted[key] = node.value
            return ast.copy_location(ast.Call(ast.Attribute(ast.Name('inputs', ast.Load()), 'get', ast.Load()),
                                               [ast.Constant(key), ast.Constant(node.value)], []), node)
        return node


# LLM: 仅替换main(inputs)作用域中完整字符串常量；模块常量、docstring及局部遮蔽inputs的函数不动。
# 函数用途: 将已验证的会话字面量确定性提升为带原默认值的输入。
def lift_evolution_literals(code, literals):
    import re

    tree = ast.parse(code)
    main = next((node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main'
                 and node.args.args and node.args.args[0].arg == 'inputs'), None)
    if main is None:
        return code, {}
    values = sorted({value for value in literals if isinstance(value, str)})
    names = {}
    for value in values:
        kind = ('time' if re.fullmatch(r'\d\d:\d\d', value) else
                'monitor_alias' if re.fullmatch(r'job[\w-]+', value) else
                'date' if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) else
                'ip' if re.fullmatch(r'(?:\d{1,3}\.){3}\d{1,3}', value) else 'file_name')
        names[value] = kind + '_' + hashlib.sha256(value.encode()).hexdigest()[:6]
    lifted = {}

    _LiftEvolutionLiteralsLift(main=main, names=names, lifted=lifted).visit(main)
    ast.fix_missing_locations(tree)
    return (ast.unparse(tree) + '\n', lifted) if lifted else (code, {})


# LLM: 不执行网络草稿；无准确原输入/输出证明则不生成草稿，等价失败也不能晋升。
# 函数用途: 验证字面量提升后的行为并保存原提取库DRAFT。
def route_new_script(home, request, target, code, family, *, runner_factory=None, commit=None):
    from ..assets.descriptor import access_target_requires_network
    from ..assets.turn_extractor import _script_spec, save_evolution_draft
    from ..workflows import ScriptRunner
    from .asset_promotion import _stage_dir

    execution = target.get('execution', {})
    lifted_code, defaults = lift_evolution_literals(code, target.get('literals', []))
    network = any(access_target_requires_network(item) for item in target.get('access_targets', []))
    original_inputs = original_evolution_inputs(home, request, execution)
    if original_inputs is None or not execution.get('output_hash'):
        return {'status': 'skipped', 'reason': 'original_snapshot_unavailable'}
    stem = Path(target.get('path') or target.get('asset_id') or 'script').stem
    import re
    name = re.sub(r'[^A-Za-z0-9_-]', '-', stem).strip('-')[:64] or 'script'
    name = name + '-' + family[:8]
    doc = ast.get_docstring(ast.parse(code)) or stem
    spec = _script_spec(name, name, lifted_code,
                        {'type': 'object', 'properties': {key: {'type': 'string', 'default': value} for key, value in defaults.items()}},
                        {'type': 'object', 'properties': {key: {} for key in target.get('io_contract', {}).get('outputs', [])}})
    spec['descriptor']['summary'] = doc.splitlines()[0][:160]
    spec['descriptor']['metadata'] = {'member_of': request.get('member_of', [])}
    spec['descriptor']['access_targets'] = target.get('access_targets', [])
    if not network:
        factory = ScriptRunner if runner_factory is None else runner_factory
        with _stage_dir(Path(home)) as stage:
            ScriptStore(stage).save_script(evolution_descriptor(spec['descriptor']), spec['entry_source'])
            result = factory(stage, use_sandbox=True, restrict_to_roots=True).run_script(name, original_inputs)
            if not result.ok or evolution_value_hash(result.output_data) != execution['output_hash']:
                return {'status': 'skipped', 'reason': 'equivalence_mismatch'}
    proposal = _commit(commit, lambda: save_evolution_draft(home, family, spec,
                        run_id=request['run_id'], thread_id=request.get('thread_id', ''),
                        created_at=request['created_at'], member_of=request.get('member_of', [])))
    return {'status': 'draft', 'asset_id': name, 'proposal_id': proposal['proposal_id'],
            'independent_reuse': proposal.get('independent_reuse', False), 'network': network}


# LLM: 原输入不复制到演进请求；只按同Owner/thread准确call_id从原会话取回，并复核输入hash。
# 函数用途: 在有界消息窗口中取得原执行输入，缺失时拒绝等价检查。
def original_evolution_inputs(home, request, execution, *, message_limit=32):
    if execution.get('input_hash') == evolution_value_hash({}):
        return {}
    if not request.get('thread_id'):
        return None
    from ..assets.turn_extractor import _tool_invocations
    from ..conversation.store import ConversationStore

    store = ConversationStore(Path(home) / 'conversations')
    rows, errors = store.messages.recent_report(request['thread_id'], limit=message_limit)
    if errors:
        return None
    for call in _tool_invocations(rows, home):
        inputs = call['arguments'].get('inputs')
        if (call['call_id'] == execution.get('call_id') and isinstance(inputs, dict)
                and evolution_value_hash(inputs) == execution.get('input_hash')):
            return inputs
    return None
