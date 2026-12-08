# LLM: 纯函数叶子模块（只依赖标准库、W0 描述块与 S3 的纯指纹规范化）：不读写文件、不取锁、不调模型；
#   运行时胶水（存储、执行、切换、通知）在 monitor_shadow.py。记录形状、参数校验、逐轮比对、计数与视图文本都在这里，
#   便于单元测试，也不让新模块加入运行时导入强连通分量。
# 模块用途: 监控影子运行（job50 试点）的记录格式、候选与策略校验、逐轮一致性比对、切换判定和展示文本。
from __future__ import annotations

import json
import math
import re
from collections import Counter
from copy import deepcopy

from ..assets.asset_description import AssetDescriptionError, apply_description
from ..assets.usage_fingerprints import normalize_args

SHADOW_SCHEMA = 'scheduler_monitor_shadow.v1'
# 影子记录旁路文件所在的调度根子目录名。
SHADOW_DIR_NAME = 'shadows'
SHADOW_STATUSES = ('shadowing', 'diverged', 'switched', 'stopped', 'rolled_back')
ACTIVE_STATUSES = frozenset({'shadowing', 'diverged'})
STEP_POLICIES = ('replay', 'run', 'block')
# 纯计算节点：影子里照常执行。
PURE_MODES = frozenset({'condition', 'condition_branch'})
# 可按 replay/run/block 处理的脚本类节点（script_transform 只有带 script_id 时才算脚本）。
SCRIPT_MODES = frozenset({'deterministic_script', 'script', 'script_transform', 'hybrid'})
# 模型分析节点：影子里真实调用模型（分析器本身不允许调用工具）。
ANALYSIS_MODES = frozenset({'llm_skill_analysis', 'llm_prompt'})
# 影子比较日志最多保留的轮次数。
SHADOW_ROUND_LOG_ENTRIES = 200
# 切换前定义归档的最短保留秒数（30 天）。
SHADOW_ARCHIVE_RETENTION_SECONDS = 30 * 86400
# 差异通知的最短间隔秒数（24 小时）。
SHADOW_DIVERGENCE_NOTICE_SECONDS = 86400
# 生产调用明细保留 31 天；比较一直等不到明细的轮次超过此秒数后记为跳过。
SHADOW_PENDING_COMPARE_MAX_SECONDS = 31 * 86400
# 一轮影子执行的租约秒数；进程中途退出时，过期后该轮记为跳过。
SHADOW_RUN_LEASE_SECONDS = 3600
# 每轮差异文本最多保留的字符数。
SHADOW_DIFF_MAX_SIZE = 600
# 已处理轮次编号的去重窗口条数。
SHADOW_SEEN_RUN_IDS_ENTRIES = 256
# 等待比较的已执行轮次最多条数。
SHADOW_COMPARE_QUEUE_ENTRIES = 16
# 记录里保留的通知回执条数。
SHADOW_NOTICE_LOG_ENTRIES = 20
# 一致性规格里效果脚本与声明事实的条数上限。
SHADOW_PARITY_ITEMS_COUNT = 32
# 逐步策略最多条数。
SHADOW_STEP_POLICIES_COUNT = 128
# 事实提取正则的最大字符数。
SHADOW_FACT_REGEX_MAX_SIZE = 200
# 参与事实正则匹配的生产输出最大字符数。
SHADOW_FACT_BODY_MAX_SIZE = 65536
# 视图里列出的最近比较轮次数。
SHADOW_VIEW_ROUNDS_COUNT = 10
# switch_policy.min_rounds 的上限（与设置参数一致）。
SHADOW_MIN_ROUNDS_MAX_COUNT = 10000
# switch_policy.min_hours 的上限小时数（与设置参数一致）。
SHADOW_MIN_HOURS_MAX_COUNT = 720
_ID = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')
_FACT_NAME = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')
_PRODUCTION_FIELDS = frozenset({'exit_code', 'count', 'args', 'stdout_regex'})
_STATUS_TEXT = {'shadowing': '比对中', 'diverged': '有差异（继续比对）', 'switched': '已切换', 'stopped': '已停止',
                'rolled_back': '已回退'}


# LLM: code 放在消息开头并带冒号，工具按 code 返回结构化失败；只在写入前抛出，不代表任何副作用。
# 类用途: 影子运行输入、状态与回退前置条件的稳定错误。
class ShadowInputError(ValueError):
    # LLM: code 只取本模块与 monitor_shadow 约定的固定错误码。
    # 函数用途: 保存错误码并生成"错误码: 说明"格式的消息。
    def __init__(self, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.code = code


# LLM: 统一的参数错误出口，所有校验失败都是 SCHEDULER_SHADOW_INVALID。
# 函数用途: 抛出影子参数无效错误。
def _invalid(message: str):
    raise ShadowInputError('SCHEDULER_SHADOW_INVALID', message)


# LLM: 只接受有限 JSON；值只用于校验，不改写。
# 函数用途: 确认对象可以按 JSON 持久化。
def _require_json(value, field: str) -> None:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        _invalid(f'{field} 必须是有限 JSON')


# LLM: 只接受 kind=workflow 的已发布版本；提示词候选明确拒绝（v1 范围），inputs 原样作为工作流运行输入。
# 函数用途: 规范化影子候选 {kind, id, version, inputs}。
def normalize_candidate(raw) -> dict:
    if not isinstance(raw, dict):
        _invalid('candidate 必须是对象 {kind: "workflow", id, version}')
    if raw.get('kind') != 'workflow':
        raise ShadowInputError('SCHEDULER_SHADOW_CANDIDATE_UNSUPPORTED',
                               '影子运行目前只支持已发布的工作流候选（kind=workflow）；不支持提示词候选，'
                               '请先把逻辑做成工作流、publish 出版本号后再 shadow_start')
    extra = set(raw) - {'kind', 'id', 'version', 'inputs'}
    if extra:
        _invalid('candidate 只接受 kind、id、version、inputs')
    identifier, version = raw.get('id'), raw.get('version')
    if not isinstance(identifier, str) or not _ID.match(identifier):
        _invalid('candidate.id 必须是工作流 ID')
    if type(version) is not int or version < 1:
        _invalid('candidate.version 必须是已发布的整数版本号（publish 返回的版本）')
    inputs = raw.get('inputs', {})
    if not isinstance(inputs, dict):
        _invalid('candidate.inputs 必须是对象')
    _require_json(inputs, 'candidate.inputs')
    return {'kind': 'workflow', 'id': identifier, 'version': version, 'inputs': deepcopy(inputs)}


# LLM: 用 W0 同一校验（非空、<=4000 字）；只校验不落盘。
# 函数用途: 校验并返回切换后要写入的监控描述。
def normalize_description_after_switch(text) -> str:
    try:
        return apply_description(None, text, by_kind='agent')['text']
    except AssetDescriptionError as exc:
        raise ShadowInputError(exc.code, str(exc).split(': ', 1)[-1]) from exc


# LLM: 路径只做字符串规范化（去掉前导 ./），不访问文件系统；用于与 S3 记录的生产调用路径做后缀匹配。
# 函数用途: 规范化一组生产脚本路径。
def _paths(raw, field: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 8:
        _invalid(f'{field} 必须是最多 8 个路径的数组')
    result = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item) > 300:
            _invalid(f'{field} 的每一项必须是非空路径（最多 300 字）')
        value = item.strip()
        while value.startswith('./'):
            value = value[2:]
        result.append(value)
    return list(dict.fromkeys(result))


# LLM: 效果脚本必须给出影子侧身份 script_id（工作流步骤引用的固定脚本），生产侧按资产 ID 或声明路径匹配；
#   compare_args=false 时只比较调用次数。label 缺省用 script_id。
# 函数用途: 规范化一致性规格里的效果脚本列表。
def normalize_effect_scripts(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > SHADOW_PARITY_ITEMS_COUNT:
        _invalid(f'parity.effect_scripts 必须是最多 {SHADOW_PARITY_ITEMS_COUNT} 项的数组')
    result, labels = [], set()
    for item in raw:
        if not isinstance(item, dict) or set(item) - {'label', 'script_id', 'production_paths', 'compare_args'}:
            _invalid('parity.effect_scripts 每项只接受 label、script_id、production_paths、compare_args')
        script_id = item.get('script_id')
        if not isinstance(script_id, str) or not _ID.match(script_id):
            _invalid('parity.effect_scripts[].script_id 必须是工作流步骤引用的固定脚本 ID')
        label = item.get('label', script_id)
        if not isinstance(label, str) or not label.strip() or len(label) > 64 or label in labels:
            _invalid('parity.effect_scripts[].label 必须是不重复的非空短名（最多 64 字）')
        compare_args = item.get('compare_args', True)
        if type(compare_args) is not bool:
            _invalid('parity.effect_scripts[].compare_args 必须是布尔值')
        labels.add(label)
        result.append({'label': label.strip(), 'script_id': script_id,
                       'production_paths': _paths(item.get('production_paths'), 'production_paths'),
                       'compare_args': compare_args})
    return result


# LLM: 事实提取语言只有两种取值方式：影子侧按键路径取步骤输出（$exit_code/$status 取步骤事实，末段 $len 取长度）；
#   生产侧按脚本引用取退出码/次数/参数，或对生产输出正文做一次正则 search。没有任何可执行代码。
# 函数用途: 规范化一致性规格里的声明事实列表。
def normalize_facts(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > SHADOW_PARITY_ITEMS_COUNT:
        _invalid(f'parity.facts 必须是最多 {SHADOW_PARITY_ITEMS_COUNT} 项的数组')
    result, names = [], set()
    for item in raw:
        if not isinstance(item, dict) or set(item) - {'name', 'production', 'shadow'}:
            _invalid('parity.facts 每项只接受 name、production、shadow')
        name = item.get('name')
        if not isinstance(name, str) or not _FACT_NAME.match(name) or name in names:
            _invalid('parity.facts[].name 必须是不重复的短名（字母数字._-）')
        names.add(name)
        production, shadow = item.get('production'), item.get('shadow')
        if not isinstance(production, dict) or set(production) - {'script', 'field', 'regex', 'group', 'occurrence'}:
            _invalid('parity.facts[].production 只接受 script、field、regex、group、occurrence')
        if not isinstance(shadow, dict) or set(shadow) - {'step_id', 'path'}:
            _invalid('parity.facts[].shadow 只接受 step_id、path')
        script, field = production.get('script'), production.get('field', 'exit_code')
        if not isinstance(script, str) or not script.strip() or len(script) > 300:
            _invalid('parity.facts[].production.script 必须是脚本 ID、效果脚本 label 或路径')
        if field not in _PRODUCTION_FIELDS:
            _invalid('parity.facts[].production.field 只能是 exit_code、count、args 或 stdout_regex')
        occurrence = production.get('occurrence', 'first')
        if occurrence not in ('first', 'last'):
            _invalid('parity.facts[].production.occurrence 只能是 first 或 last')
        regex, group = production.get('regex'), production.get('group', 0)
        if field == 'stdout_regex':
            if not isinstance(regex, str) or not regex or len(regex) > SHADOW_FACT_REGEX_MAX_SIZE:
                _invalid(f'stdout_regex 需要 1～{SHADOW_FACT_REGEX_MAX_SIZE} 字的 regex')
            try:
                compiled = re.compile(regex)
            except re.error:
                _invalid('parity.facts[].production.regex 不是合法正则')
            if type(group) is not int or not 0 <= group <= compiled.groups:
                _invalid('parity.facts[].production.group 超出正则分组范围')
        elif regex is not None:
            _invalid('只有 field=stdout_regex 才能给 regex')
        step_id, path = shadow.get('step_id'), shadow.get('path', '')
        if not isinstance(step_id, str) or not _ID.match(step_id):
            _invalid('parity.facts[].shadow.step_id 必须是候选工作流的步骤 ID')
        if not isinstance(path, str) or len(path) > 200:
            _invalid('parity.facts[].shadow.path 必须是最多 200 字的键路径')
        result.append({'name': name, 'production': {'script': script.strip(), 'field': field, 'occurrence': occurrence,
                                                     **({'regex': regex, 'group': group} if field == 'stdout_regex' else {})},
                       'shadow': {'step_id': step_id, 'path': path}})
    return result


# LLM: 至少要有一项可比较的内容，否则"每轮都一致"毫无意义；effect 脚本与事实分别规范化。
# 函数用途: 规范化一致性规格 {effect_scripts, facts}。
def normalize_parity(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) - {'effect_scripts', 'facts'}:
        _invalid('parity 必须是对象 {effect_scripts, facts}')
    parity = {'effect_scripts': normalize_effect_scripts(raw.get('effect_scripts')), 'facts': normalize_facts(raw.get('facts'))}
    if not parity['effect_scripts'] and not parity['facts']:
        _invalid('parity 至少要列出一个效果脚本或一个声明事实')
    return parity


# LLM: 策略按 step_id 保存在影子记录里，不改已发布工作流；脚本类节点可 replay/run/block，run 必须显式 read_only=true；
#   replay 的 accept_exit_codes 声明哪些生产退出码算本步成功（包装脚本把原脚本的信号退出码转成 0 时用，缺省 [0]）；
#   非脚本的非纯节点（agent_task、通知、审批、工具、HTTP、子工作流）只能 block；纯节点与模型分析节点不接受策略。
#   steps 为 {step_id: (mode, script_id)}；返回每个被声明步骤的 {policy, fallback, read_only, production_paths}。
# 函数用途: 规范化逐步策略。
def normalize_step_policies(raw, steps: dict) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > SHADOW_STEP_POLICIES_COUNT:
        _invalid(f'step_policies 必须是 step_id 到策略的对象（最多 {SHADOW_STEP_POLICIES_COUNT} 项）')
    result = {}
    for step_id, value in raw.items():
        if step_id not in steps:
            _invalid(f'step_policies 引用了候选工作流里不存在的步骤 {step_id}')
        value = {'policy': value} if isinstance(value, str) else value
        if not isinstance(value, dict) or set(value) - {'policy', 'fallback', 'read_only', 'production_paths', 'accept_exit_codes'}:
            _invalid('step_policies 每项只接受 policy、fallback、read_only、production_paths、accept_exit_codes')
        policy, fallback = value.get('policy'), value.get('fallback', 'block')
        read_only = value.get('read_only', False)
        if policy not in STEP_POLICIES or fallback not in ('block', 'run') or type(read_only) is not bool:
            _invalid('policy 只能是 replay、run 或 block，fallback 只能是 block 或 run，read_only 必须是布尔值')
        mode, script_id = steps[step_id]
        scripted = mode in SCRIPT_MODES and bool(script_id)
        if mode in PURE_MODES or mode in ANALYSIS_MODES or (mode == 'script_transform' and not script_id):
            _invalid(f'步骤 {step_id}（{mode}）在影子里照常执行，不接受策略')
        if not scripted and policy != 'block':
            _invalid(f'步骤 {step_id}（{mode}）不是脚本步骤，只能 block')
        if (policy == 'run' or policy == 'replay' and fallback == 'run') and not read_only:
            _invalid(f'步骤 {step_id} 用 run 必须同时声明 read_only=true（只读、无外部副作用）')
        codes = value.get('accept_exit_codes', [0])
        if (not isinstance(codes, list) or not 1 <= len(codes) <= 8
                or any(type(code) is not int or not 0 <= code <= 255 for code in codes)):
            _invalid('step_policies.accept_exit_codes 必须是 1～8 个 0～255 的整数')
        if policy != 'replay' and codes != [0]:
            _invalid('只有 replay 策略才能给 accept_exit_codes')
        result[step_id] = {'policy': policy, 'fallback': fallback if policy == 'replay' else 'block', 'read_only': read_only,
                           'production_paths': _paths(value.get('production_paths'), 'step_policies.production_paths'),
                           'accept_exit_codes': sorted(set(codes))}
    return result


# LLM: shadow_start 没给 parity 时的缺省：候选工作流里每个带 script_id 的脚本步骤都当效果脚本（同一脚本只列一次），
#   按 S3 归属的资产 ID 与生产调用对应、比较参数；没有脚本步骤时返回空规格，由 normalize_parity 照常拒绝。
# 函数用途: 由候选工作流的步骤推出缺省一致性规格。
def default_parity(steps: dict) -> dict:
    effects, seen = [], set()
    for step_id, (mode, script_id) in steps.items():
        if mode in SCRIPT_MODES and script_id and script_id not in seen and len(effects) < SHADOW_PARITY_ITEMS_COUNT:
            seen.add(script_id)
            effects.append({'label': step_id[:64], 'script_id': script_id})
    return {'effect_scripts': effects}


# LLM: shadow_start 没给 step_policies 时的缺省：脚本步骤一律 replay（复用本轮生产同一调用，找不到就 block），
#   退出码只认 0，与真实工作流运行时的判定相同；非脚本步骤不列，按原规则 block。
# 函数用途: 由候选工作流的步骤推出缺省逐步策略。
def default_step_policies(steps: dict) -> dict:
    return {step_id: 'replay' for step_id, (mode, script_id) in steps.items()
            if mode in SCRIPT_MODES and script_id}


# LLM: None 表示沿用设置参数（scheduler_shadow_min_rounds / scheduler_shadow_min_hours，/settings 可调）；一致率要求固定 100%。
# 函数用途: 规范化切换策略。
def normalize_switch_policy(raw) -> dict:
    if raw is None:
        return {'min_rounds': None, 'min_hours': None}
    if not isinstance(raw, dict) or set(raw) - {'min_rounds', 'min_hours'}:
        _invalid('switch_policy 只接受 min_rounds、min_hours（一致率固定要求 100%）')
    rounds, hours = raw.get('min_rounds'), raw.get('min_hours')
    if rounds is not None and (type(rounds) is not int or not 1 <= rounds <= SHADOW_MIN_ROUNDS_MAX_COUNT):
        _invalid(f'switch_policy.min_rounds 必须是 1～{SHADOW_MIN_ROUNDS_MAX_COUNT} 的整数')
    if hours is not None and (type(hours) not in (int, float) or not math.isfinite(hours)
                              or not 0 <= hours <= SHADOW_MIN_HOURS_MAX_COUNT):
        _invalid(f'switch_policy.min_hours 必须是 0～{SHADOW_MIN_HOURS_MAX_COUNT} 的数')
    return {'min_rounds': rounds, 'min_hours': hours}


# LLM: 效果脚本只能 block 或 replay（replay 只复用生产已发生的同一调用），不能在影子里真的运行；按 script_id 交叉核对。
# 函数用途: 校验逐步策略与效果脚本声明不冲突。
def check_effect_policies(parity: dict, policies: dict, steps: dict) -> None:
    effect_ids = {item['script_id'] for item in parity['effect_scripts']}
    for step_id, (_mode, script_id) in steps.items():
        policy = policies.get(step_id, {})
        if script_id in effect_ids and (policy.get('policy') == 'run' or policy.get('fallback') == 'run'):
            _invalid(f'步骤 {step_id} 调用的是效果脚本 {script_id}，影子里只能 block 或 replay，不能 run')
    for fact in parity['facts']:
        if fact['shadow']['step_id'] not in steps:
            _invalid(f"parity.facts {fact['name']} 引用了不存在的步骤 {fact['shadow']['step_id']}")


# LLM: 新记录从 shadowing 开始；baseline 冻结开始时的逻辑版本，只比较之后开始的生产轮次；revision 是本记录自己的 CAS 版本。
# 函数用途: 构造一条新的影子记录。
def new_record(job_id: str, owner: dict, spec: dict, *, logic_version: int, description_revision: int, now: float) -> dict:
    return {
        'schema_version': SHADOW_SCHEMA, 'job_id': job_id, 'owner': dict(owner), 'revision': 1, 'status': 'shadowing',
        'created_at': now, 'updated_at': now, 'reason': '',
        'candidate': deepcopy(spec['candidate']), 'description_after_switch': spec['description_after_switch'],
        'parity': deepcopy(spec['parity']), 'step_policies': deepcopy(spec['step_policies']),
        'switch_policy': deepcopy(spec['switch_policy']),
        'baseline': {'logic_version': logic_version, 'description_revision': description_revision, 'since': now},
        'counters': {'compared': 0, 'matched': 0, 'consecutive_matched': 0, 'skipped': 0, 'streak_started_at': 0.0},
        'cursor': {'ended_at': now, 'seen_run_ids': []},
        'active': None, 'compare_queue': [], 'rounds': [], 'last_divergence': None, 'last_divergence_notice_at': 0.0,
        'switch_pending': None, 'switch': None, 'archive': None, 'rollback': None, 'notices': [],
    }


# LLM: 读路径宽容：形状不对、job 或 owner 不符都按"没有影子记录"返回 None，不让坏文件拖垮 /schedule 视图。
# 函数用途: 解码影子记录旁路文件。
def parse_record(raw: bytes | str | None, job_id: str, owner: dict | None = None) -> dict | None:
    if raw is None:
        return None
    try:
        record = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    if (not isinstance(record, dict) or record.get('schema_version') != SHADOW_SCHEMA or record.get('job_id') != job_id
            or record.get('status') not in SHADOW_STATUSES or type(record.get('revision')) is not int
            or (owner is not None and record.get('owner') != owner)):
        return None
    for key, default in (('counters', {}), ('cursor', {}), ('rounds', []), ('compare_queue', []), ('notices', [])):
        if not isinstance(record.get(key), type(default)):
            record[key] = deepcopy(default)
    return record


# LLM: 按脚本输出合同给中性值：string→''、integer/number→0、boolean→false、array→[]、object→{}、null 或可空→null；
#   未声明类型的必填键给 ''。只用于影子里被 block 的步骤，不会写回任何正式运行。
# 函数用途: 生成符合步骤输出合同的中性结果。
def neutral_output(contract) -> dict:
    contract = contract if isinstance(contract, dict) else {}
    keys = contract.get('outputs', contract.get('expected_output_keys', ()))
    keys = list(keys) if isinstance(keys, (list, tuple)) else []
    types = contract.get('output_types') if isinstance(contract.get('output_types'), dict) else {}
    nullable = contract.get('nullable_outputs') if isinstance(contract.get('nullable_outputs'), (list, tuple)) else ()
    neutral = {'string': '', 'integer': 0, 'number': 0, 'boolean': False, 'array': [], 'object': {}, 'null': None}
    result = {}
    for key in dict.fromkeys([*keys, *types]):
        if not isinstance(key, str):
            continue
        kind = types.get(key)
        result[key] = deepcopy(neutral[kind]) if kind in neutral else (None if key in nullable else '')
    return result


# LLM: 固定脚本经引擎运行时没有 argv，影子侧参数只取步骤输入里显式的 argv 列表（命令行脚本迁移约定），
#   再用 S3 同一 normalize_args 规范化，保证与生产调用的规范化参数可比；没有 argv 时为空串。
# 函数用途: 计算影子侧一次脚本调用的规范化参数。
def shadow_args(inputs) -> str:
    argv = inputs.get('argv') if isinstance(inputs, dict) else None
    if not isinstance(argv, list) or not all(type(token) in (str, int, float) for token in argv):
        return ''
    return normalize_args([str(token) for token in argv])


# LLM: 路径只做字符串比较：相等或以 /路径 结尾。
# 函数用途: 判断一条生产调用的脚本路径是否命中声明的路径。
def _path_matches(invocation: dict, paths: list[str]) -> bool:
    path = str(invocation.get('path') or '')
    return bool(path) and any(path == item or path.endswith('/' + item) for item in paths)


# LLM: 效果脚本身份：S3 已按代码内容归属到登记脚本（asset_id 非空）时只认资产 ID；没有归属（未登记或内容不同）时才按
#   声明的生产路径匹配。只认 script 种类。
# 函数用途: 判断一条生产调用是否属于某个效果脚本。
def production_matches(invocation: dict, script_id: str, paths: list[str]) -> bool:
    if invocation.get('kind') != 'script':
        return False
    asset = invocation.get('asset_id')
    if asset:
        return asset == script_id
    return _path_matches(invocation, paths)


# LLM: 显式映射（回放步骤声明的生产路径、事实的脚本引用）是 agent 的断言：资产 ID 相等或路径命中都算，例如包装脚本
#   job50_scan 回放生产里已登记为 run_round 的 run_round.sh 调用。
# 函数用途: 判断一条生产调用是否命中显式声明的脚本引用。
def production_refers(invocation: dict, script_id: str, paths: list[str]) -> bool:
    return invocation.get('kind') == 'script' and (
        bool(script_id) and invocation.get('asset_id') == script_id or _path_matches(invocation, paths))


# LLM: 按效果脚本分组计数：compare_args 时键是规范化参数，否则统一为空串（只比次数）。
# 函数用途: 生成生产侧与影子侧的效果调用多重集。
def effect_multisets(effect_scripts: list[dict], production: list[dict], shadow: list[dict]) -> tuple[dict, dict]:
    prod, shad = {}, {}
    for spec in effect_scripts:
        compare = spec['compare_args']
        prod[spec['label']] = Counter((str(row.get('args') or '') if compare else '') for row in production
                                      if production_matches(row, spec['script_id'], spec['production_paths']))
        shad[spec['label']] = Counter((str(row.get('args') or '') if compare else '') for row in shadow
                                      if row.get('script_id') == spec['script_id'])
    return prod, shad


# LLM: 键路径按 . 分段；dict 取键、list 取整数下标，末段 $len 取长度；任何一段取不到返回 None。
# 函数用途: 按键路径从步骤输出取一个值。
def key_path_value(value, path: str):
    for part in [segment for segment in str(path or '').split('.') if segment]:
        if part == '$len':
            return len(value) if isinstance(value, (list, dict, str)) else None
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


# LLM: $exit_code/$status/$outcome 取影子步骤事实，其余按键路径取输出；步骤未执行返回 None。
# 函数用途: 计算一条声明事实的影子侧取值。
def shadow_fact_value(fact: dict, steps: dict):
    step = steps.get(fact['shadow']['step_id'])
    if not isinstance(step, dict):
        return None
    path = fact['shadow']['path']
    if path in ('$exit_code', '$status', '$outcome'):
        return step.get(path[1:])
    return key_path_value(step.get('output'), path)


# LLM: 脚本引用按效果脚本 label 先换成其 script_id 与路径，否则既当资产 ID 也当路径；body_of 由运行时注入（读生产输出），
#   只对前 64K 字做一次 search，返回分组文本。
# 函数用途: 计算一条声明事实的生产侧取值。
def production_fact_value(fact: dict, invocations: list[dict], effect_scripts: list[dict], body_of):
    spec = fact['production']
    effect = next((item for item in effect_scripts if item['label'] == spec['script']), None)
    if effect is not None:
        matches = [row for row in invocations if production_matches(row, effect['script_id'], effect['production_paths'])]
    else:
        matches = [row for row in invocations if production_refers(row, spec['script'], [spec['script']])]
    if spec['field'] == 'count':
        return len(matches)
    if not matches:
        return None
    row = matches[0] if spec['occurrence'] == 'first' else matches[-1]
    if spec['field'] == 'exit_code':
        return row.get('exit_code')
    if spec['field'] == 'args':
        return row.get('args')
    body = body_of(row) if callable(body_of) else None
    if not isinstance(body, str):
        return None
    found = re.search(spec['regex'], body[:SHADOW_FACT_BODY_MAX_SIZE])
    return found.group(spec['group']) if found else None


# LLM: 数字与数字串按数值比较（10 与 "10" 相等，布尔不当数字），其余按 JSON 文本比较；两边都取不到也算相等。
# 函数用途: 比较两侧的事实取值。
def fact_values_equal(left, right) -> bool:
    # LLM: 布尔不当数字；只接受整数/小数形状的数字串。
    # 函数用途: 把可比较的数值统一成 float，其余返回 None。
    def number(value):
        if type(value) in (int, float):
            return float(value)
        if isinstance(value, str) and re.fullmatch(r'\s*-?\d+(?:\.\d+)?\s*', value):
            return float(value)
        return None
    a, b = number(left), number(right)
    if a is not None and b is not None:
        return a == b
    return json.dumps(left, ensure_ascii=False, sort_keys=True, default=str) == json.dumps(
        right, ensure_ascii=False, sort_keys=True, default=str)


# LLM: 只展示有界短文本；参数串已由 S3/影子侧规范化与脱敏，不含正文。
# 函数用途: 把一组参数计数差异压成一行。
def _counter_text(counter: Counter) -> str:
    return '、'.join(f'{(key or "（无参数）")[:80]}×{count}' for key, count in sorted(counter.items())[:4]) or '无'


# LLM: 一轮一致 = 每个效果脚本的多重集相等且每条事实相等；影子运行失败本身就是差异。差异文本有界，只含规范化参数与事实值。
# 函数用途: 比较一轮生产调用与影子结果，返回 {matched, diff, checked}。
def compare_round(parity: dict, production: list[dict], shadow: dict, body_of=None) -> dict:
    lines = []
    if shadow.get('status') != 'succeeded':
        lines.append(f"影子运行未成功：{shadow.get('error') or shadow.get('status') or 'unknown'}")
    prod, shad = effect_multisets(parity['effect_scripts'], production, shadow.get('invocations') or [])
    for label in prod:
        if prod[label] != shad[label]:
            missing, extra = prod[label] - shad[label], shad[label] - prod[label]
            lines.append(f'{label}：生产 {sum(prod[label].values())} 次、影子 {sum(shad[label].values())} 次'
                         + (f'；仅生产 {_counter_text(missing)}' if missing else '')
                         + (f'；仅影子 {_counter_text(extra)}' if extra else ''))
    steps = shadow.get('steps') if isinstance(shadow.get('steps'), dict) else {}
    # 回放的生产输出过不了脚本输出合同（例如不是 JSON）：切换后真实运行同一脚本会在这一步失败，不能算一致。
    for step_id, info in steps.items():
        if isinstance(info, dict) and info.get('error') == 'REPLAY_OUTPUT_CONTRACT_MISMATCH':
            lines.append(f'{step_id}：回放的生产输出不符合脚本输出合同（例如不是 JSON），切换后这一步会失败')
    values = shadow.get('fact_values') if isinstance(shadow.get('fact_values'), dict) else {}
    for fact in parity['facts']:
        left = production_fact_value(fact, production, parity['effect_scripts'], body_of)
        right = values[fact['name']] if fact['name'] in values else shadow_fact_value(fact, steps)
        if not fact_values_equal(left, right):
            lines.append(f"{fact['name']}：生产 {json.dumps(left, ensure_ascii=False, default=str)[:80]}，"
                         f"影子 {json.dumps(right, ensure_ascii=False, default=str)[:80]}")
    diff = '；'.join(lines)
    if len(diff) > SHADOW_DIFF_MAX_SIZE:
        diff = diff[:SHADOW_DIFF_MAX_SIZE - 1] + '…'
    return {'matched': not lines, 'diff': diff, 'checked': len(prod) + len(parity['facts'])}


# LLM: 计数只由本函数推进：跳过的轮次不比较也不计数；一致轮次续接连续计数（连续段起点取首轮开始时间），
#   差异轮次清零连续计数并置 diverged；之后再一致恢复 shadowing（最近差异保留在 last_divergence）。日志最多 200 轮。
# 函数用途: 把一轮比较结果并入影子记录。
def apply_round_outcome(record: dict, entry: dict) -> dict:
    record = deepcopy(record)
    counters = record['counters']
    counters.setdefault('skipped', 0)
    if entry['outcome'] == 'skipped':
        counters['skipped'] = int(counters.get('skipped') or 0) + 1
    else:
        counters['compared'] = int(counters.get('compared') or 0) + 1
        if entry['outcome'] == 'matched':
            counters['matched'] = int(counters.get('matched') or 0) + 1
            if not int(counters.get('consecutive_matched') or 0):
                counters['streak_started_at'] = float(entry.get('started_at') or entry.get('ended_at') or 0.0)
            counters['consecutive_matched'] = int(counters.get('consecutive_matched') or 0) + 1
            if record['status'] == 'diverged':
                record['status'], record['reason'] = 'shadowing', ''
        else:
            counters['consecutive_matched'], counters['streak_started_at'] = 0, 0.0
            record['status'], record['reason'] = 'diverged', '最近一轮与生产不一致'
            record['last_divergence'] = {'run_id': entry['run_id'], 'at': entry.get('compared_at', 0.0),
                                         'diff': entry.get('diff', '')}
    record['rounds'] = [*record['rounds'], entry][-SHADOW_ROUND_LOG_ENTRIES:]
    return record


# LLM: 生产逻辑版本变化（监控在影子期间被修改）：不切换，置 diverged 并以新定义重新计数，只比较此后开始的轮次。
# 函数用途: 把"监控在影子期间被修改"并入影子记录。
def restart_for_edit(record: dict, *, logic_version: int, description_revision: int, now: float) -> dict:
    record = deepcopy(record)
    record['status'], record['reason'] = 'diverged', '监控在影子期间被修改'
    record['baseline'] = {'logic_version': logic_version, 'description_revision': description_revision, 'since': now}
    record['counters'] = {'compared': 0, 'matched': 0, 'consecutive_matched': 0,
                          'skipped': int(record['counters'].get('skipped') or 0), 'streak_started_at': 0.0}
    record['compare_queue'], record['switch_pending'] = [], None
    record['last_divergence'] = {'run_id': '', 'at': now, 'diff': '监控在影子期间被修改，已按新定义重新计数'}
    return record


# LLM: 只在 diverged、出现了比上次通知更新的差异、且距上次通知满 24 小时时通知（更早的差异在满 24 小时后补发一次）。
# 函数用途: 判断是否该发影子差异通知。
def divergence_notice_due(record: dict, *, now: float) -> bool:
    divergence = record.get('last_divergence') or {}
    last = float(record.get('last_divergence_notice_at') or 0.0)
    return (record.get('status') == 'diverged' and float(divergence.get('at') or 0.0) > last
            and now - last >= SHADOW_DIVERGENCE_NOTICE_SECONDS)


# LLM: 记录里显式给出的阈值优先，否则用调用方读到的设置参数；一致率固定 100%（连续一致才计数），switch_pending 时不重复切换。
# 函数用途: 返回本记录的有效切换阈值 (min_rounds, min_hours)。
def effective_switch_policy(record: dict, *, default_rounds: int, default_hours: float) -> tuple[int, float]:
    policy = record.get('switch_policy') if isinstance(record.get('switch_policy'), dict) else {}
    rounds = policy.get('min_rounds') if type(policy.get('min_rounds')) is int else default_rounds
    hours = policy.get('min_hours') if type(policy.get('min_hours')) in (int, float) else default_hours
    return rounds, float(hours)


# LLM: 只有活动状态、无未完成切换、连续一致轮数与连续段时长都达标时才切换。
# 函数用途: 判断是否到了自动切换的时候。
def switch_due(record: dict, *, now: float, min_rounds: int, min_hours: float) -> bool:
    counters = record.get('counters') or {}
    started = float(counters.get('streak_started_at') or 0.0)
    return (record.get('status') in ACTIVE_STATUSES and not record.get('switch_pending')
            and int(counters.get('consecutive_matched') or 0) >= min_rounds
            and started > 0 and now - started >= min_hours * 3600.0)


# LLM: 进度只给轮数与小时数，时间由调用方格式化；不含正文。
# 函数用途: 生成影子进度短文本。
def progress_text(record: dict, *, now: float, min_rounds: int, min_hours: float) -> str:
    counters = record.get('counters') or {}
    started = float(counters.get('streak_started_at') or 0.0)
    hours = max(0.0, (now - started) / 3600.0) if started else 0.0
    return (f"连续一致 {int(counters.get('consecutive_matched') or 0)}/{min_rounds} 轮，"
            f"连续 {hours:.1f}/{min_hours:g} 小时，累计比较 {int(counters.get('compared') or 0)} 轮、"
            f"一致 {int(counters.get('matched') or 0)} 轮、跳过 {int(counters.get('skipped') or 0)} 轮")


# LLM: /schedule <ID> 的一行影子状态；fmt 由调用方给出（本机时间格式）。
# 函数用途: 生成监控详情里的影子状态行。
def status_line(record: dict, *, now: float, min_rounds: int, min_hours: float, fmt) -> str:
    candidate = record.get('candidate') or {}
    head = f"影子运行：{_STATUS_TEXT.get(record.get('status'), record.get('status'))}  workflow:{candidate.get('id')} v{candidate.get('version')}"
    if record.get('status') in ACTIVE_STATUSES:
        head += '  ' + progress_text(record, now=now, min_rounds=min_rounds, min_hours=min_hours)
        divergence = record.get('last_divergence') or {}
        if divergence.get('at'):
            head += f"  最近差异 {fmt(divergence['at'])}"
    elif record.get('status') == 'switched':
        switch = record.get('switch') or {}
        head += f"  切换于 {fmt(switch.get('at'))}，可 shadow_rollback 一步回退（归档保留至 {fmt((record.get('archive') or {}).get('expires_at'))}）"
    elif record.get('reason'):
        head += f"  {record['reason']}"
    return head


# LLM: /schedule shadow <ID> 的正文：状态行 + 最近 10 轮已比较（不含跳过）的一致性与差异，最新在前。
# 函数用途: 生成影子比较明细文本行。
def rounds_lines(record: dict, *, now: float, min_rounds: int, min_hours: float, fmt, count: int = SHADOW_VIEW_ROUNDS_COUNT) -> list[str]:
    lines = [status_line(record, now=now, min_rounds=min_rounds, min_hours=min_hours, fmt=fmt)]
    compared = [row for row in record.get('rounds') or [] if row.get('outcome') in ('matched', 'mismatched')][-count:]
    if not compared:
        lines.append('暂无已比较的轮次。')
    for row in reversed(compared):
        text = f"{fmt(row.get('ended_at'))}  {row.get('run_id')}  {'一致' if row['outcome'] == 'matched' else '不一致'}"
        if row.get('diff'):
            text += f"：{row['diff']}"
        if row.get('flags'):
            text += f"（下游使用了被拦截结果：{'、'.join(row['flags'][:5])}）"
        lines.append(text)
    skipped = sum(1 for row in record.get('rounds') or [] if row.get('outcome') == 'skipped')
    if skipped:
        lines.append(f'另有 {skipped} 轮未比较（影子仍在运行、生产未成功或使用账不可用），不计入。')
    return lines


# LLM: 工具 shadow_status 的结构化投影：不含 parity 原始正则以外的正文；最近轮次最多 10 条。
# 函数用途: 生成影子状态的结构化视图。
def status_view(record: dict, *, now: float, min_rounds: int, min_hours: float, fmt) -> dict:
    counters = record.get('counters') or {}
    return {
        'job_id': record['job_id'], 'status': record['status'], 'reason': record.get('reason', ''),
        'candidate': {key: (record.get('candidate') or {}).get(key) for key in ('kind', 'id', 'version')},
        'switch_policy': {'min_rounds': min_rounds, 'min_hours': min_hours, 'required_parity_percent': 100},
        'counters': {key: counters.get(key, 0) for key in ('compared', 'matched', 'consecutive_matched', 'skipped')},
        'progress': progress_text(record, now=now, min_rounds=min_rounds, min_hours=min_hours),
        'baseline_logic_version': (record.get('baseline') or {}).get('logic_version'),
        'shadow_running': bool(record.get('active')), 'awaiting_compare': len(record.get('compare_queue') or []),
        'last_divergence': record.get('last_divergence'),
        'switch': record.get('switch'), 'rollback': record.get('rollback'),
        'archive_expires_at': fmt((record.get('archive') or {}).get('expires_at')) if record.get('archive') else '',
        'recent_rounds': [{'run_id': row.get('run_id'), 'ended_at': fmt(row.get('ended_at')), 'outcome': row.get('outcome'),
                           'reason': row.get('reason', ''), 'diff': row.get('diff', ''), 'flags': row.get('flags', [])}
                          for row in (record.get('rounds') or [])[-SHADOW_VIEW_ROUNDS_COUNT:]][::-1],
        'text': '\n'.join(rounds_lines(record, now=now, min_rounds=min_rounds, min_hours=min_hours, fmt=fmt)),
    }
