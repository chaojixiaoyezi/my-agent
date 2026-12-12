# LLM: 认证结果只按结构状态码/宿主错误码分类：2xx=verified、401=rejected、403=权限不足、网络/超时=不可达；403与不可达绝不当作密码错误。
#   写回只在原配额+记录锁内按准确ref/代次/密文比较，迟到或换代不污染新代；不发新卡、不重试、不变更其它凭据。
# 模块用途: 保存准确代次的认证验证/拒绝事实并提供无正文、无秘密的安全错误事实；同时维护空间凭据账：
#   有界使用轨迹、去重通知外发箱与监控声明的凭据目标（只存opaque ref/origin/alias/任务或监控标识/结果码/时间，零明文，全部有条数上限）。
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

from ..common.json_io import locked_json_path, write_private_json_file_atomic_unlocked
from ..common.nofollow_fs import read_text_beneath
from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS
from ..tooling.models import ToolHandlerOutcome
from ..tooling.web_fetch_runtime import RawResponseParts
from .owner_quota import OwnerQuotaChange

_LOGGER = logging.getLogger(__name__)
# 已验证凭据再次成功时，距上次写回超过该秒数才刷新 verified_at，避免每次成功调用都重写记录。
CREDENTIAL_VERIFIED_REFRESH_SECONDS = 300
_UNREACHABLE_CODES = frozenset({'NETWORK_REQUEST_FAILED', 'NETWORK_TIMEOUT', 'TOOL_TIMEOUT',
                                'NETWORK_HOST_RESOLUTION_FAILED'})
_OUTCOME_TEXT = {
    'verified': '凭据认证成功',
    'rejected': '凭据被拒(401)',
    'forbidden': '权限不足(403)，账号已认证但无权访问该资源；未判定密码错误',
    'unreachable': '目标不可达（DNS/连接/超时）；未判定密码错误',
    'blocked': '目标被出站网络策略拒绝；未判定密码错误',
    'http_error': '目标返回非认证类错误；未判定密码错误',
}


# LLM: 状态码只从两种原宿主响应类型读取；不从正文、任意dict或布尔/浮点值猜认证状态。
# 函数用途: 给登录刷新和验证记录共用同一个准确 HTTP 状态投影。
def credential_http_status(response):
    status = (response.status if isinstance(response, RawResponseParts) else
              response.result_envelope.get('http_status') if isinstance(response, ToolHandlerOutcome) else None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


# LLM: 分类只看typed状态码与宿主错误码；未知一律http_error，不升级为rejected。
# 函数用途: 将一次认证请求的结果归入 verified/rejected/forbidden/unreachable/blocked/http_error。
def classify_credential_response(response) -> str:
    status = credential_http_status(response)
    if status is not None:
        if 200 <= status < 300:
            return 'verified'
        return {401: 'rejected', 403: 'forbidden'}.get(status, 'http_error')
    code = str(getattr(response, 'error_code', '') or '') if isinstance(response, ToolHandlerOutcome) else ''
    if code in _UNREACHABLE_CODES:
        return 'unreachable'
    if code.startswith('NETWORK_') and code.endswith('_BLOCKED'):
        return 'blocked'
    return 'http_error'


# LLM: 只对明确401生成拒绝事实；同引用同代首次拒绝才携opaque ref/generation并要求处理，迟到/重复不要求；登录错误只留code/status不传body。
#   其它结果只附加分类事实，不改变原成功/失败；2xx按节流写回verified。
# 函数用途: 把原认证结果交给工具和模型安全解释，供原通知链精确去重；不冒称密码具体哪里错误或自动发卡。
def credential_response_outcome(agent, path, row, response, *, login_response=False):
    outcome = classify_credential_response(response)
    if login_response and outcome == 'verified':
        # 登录端点 2xx 只说明应答（可能是 MFA 挑战或缺会话），以随后受保护业务请求的 2xx 作为验证依据。
        return response
    recorded = record_credential_verification(agent, path, row, response)
    _record_usage(agent, row, outcome)
    if outcome == 'rejected':
        _LOGGER.warning('凭据被拒(401) credential_ref=%s generation=%s record_updated=%s',
                        row.get('credential_ref'), row.get('generation'), recorded)
    elif outcome in ('forbidden', 'unreachable', 'blocked'):
        _LOGGER.info('credential_authentication outcome=%s credential_ref=%s password_rejected=false',
                     outcome, row.get('credential_ref'))
    # 单任务私卡（access_scope='task'）沿既有 required_user_action 通知槽交付；空间共享池凭据（group/owner）在此去重通知本空间。
    if outcome == 'rejected' and recorded and str(row.get('access_scope') or 'task') != 'task':
        notify_credential_event(agent, 'rejected', {**row, 'verification_status': 'rejected'})
    if outcome != 'rejected':
        if login_response and isinstance(response, ToolHandlerOutcome):
            status = credential_http_status(response)
            return replace(response, output='登录请求未完成。' + (f'目标服务返回 HTTP {status}。' if status else ''),
                result_envelope={'http_status': status, 'credential_authentication': _facts(row, outcome, recorded)}
                if status is not None else {'credential_authentication': _facts(row, outcome, recorded)})
        if isinstance(response, ToolHandlerOutcome):
            return replace(response, result_envelope={**response.result_envelope,
                                                      'credential_authentication': _facts(row, outcome, recorded)})
        return response
    text = ('凭据被拒(401)：目标服务拒绝了本次凭据认证，已标记 rejected。请由本空间成员通过安全凭据卡更新或撤销；未自动发卡、未改用其它账号重试。'
            if recorded else '凭据被拒(401)：目标服务拒绝了本次凭据认证；该凭据此前已标记 rejected，未新增拒绝记录。')
    facts = {'status': 'rejected', 'outcome': 'rejected', 'http_status': 401, 'record_updated': recorded,
             'user_action_required': recorded}
    if recorded:
        facts.update(credential_ref=row['credential_ref'], generation=row['generation'])
    fields = {'output': text,
        'ok': False, 'error_code': 'PERMISSION_BLOCKED', 'result_envelope': {'http_status': 401,
            'credential_authentication': facts}}
    return replace(response, **fields) if isinstance(response, ToolHandlerOutcome) else ToolHandlerOutcome('web_fetch', **fields)


# LLM: 事实只含opaque ref/代次/分类/是否写回，无账号、请求头或正文。
# 函数用途: 生成非401结果附带的认证分类事实。
def _facts(row, outcome, recorded):
    facts = {'outcome': outcome, 'status': outcome, 'record_updated': bool(recorded),
             'credential_ref': str(row.get('credential_ref') or ''), 'message': _OUTCOME_TEXT.get(outcome, outcome)}
    if outcome in ('forbidden', 'unreachable', 'blocked', 'http_error'):
        facts['password_rejected'] = False
    return facts


# LLM: 只写不含秘密的有界使用轨迹；失败只记日志，不改变认证结果。
# 函数用途: 记录一次 web_fetch 认证请求的使用结果。
def _record_usage(agent, row, outcome):

    record_credential_usage(agent, credential_ref=row.get('credential_ref'), origin=row.get('origin'),
                            outcome=outcome, consumer='web_fetch')


# LLM: 原配额/记录锁内比较引用、正整数generation、密文及非rejected状态；只有首次转换写入，迟到/并发/重复不重写时间或污染新代。
#   401首次转换为rejected并返回True；2xx把unverified转为verified（已verified时按节流刷新verified_at），返回False（不产生用户处理义务）。
# 函数用途: 在实际认证结果后一次记录准确凭据代次的验证/拒绝事实；不改监控或传出秘密。
def record_credential_verification(agent, path, row, response):
    from ..common.json_io import read_json_object_report
    from .task_credentials import _credential_mutation, _save_credential_row, credential_path
    outcome = classify_credential_response(response)
    if outcome not in ('rejected', 'verified'):
        return False
    if type(row.get('generation')) is not int or row['generation'] <= 0:
        return False
    if credential_path(agent.home_paths.owner_home_dir, row.get('credential_ref')) != path:
        return False
    now = time.time()
    if (outcome == 'verified' and row.get('verification_status') == 'verified'
            and isinstance(row.get('verified_at'), (int, float))
            and now - float(row['verified_at']) < CREDENTIAL_VERIFIED_REFRESH_SECONDS):
        return False
    with _credential_mutation(agent, path) as admission:
        latest = read_json_object_report(path, context='credentials.verification').payload
        if (type(latest.get('generation')) is not int or latest.get('generation') != row['generation']
                or latest.get('credential_ref') != row['credential_ref'] or latest.get('ciphertext') != row['ciphertext']
                or latest.get('status') != 'ready' or latest.get('verification_status') == 'rejected'):
            return False
        if outcome == 'rejected':
            latest.update(verification_status='rejected', authentication_error='credentials_rejected', verified_at=now)
        else:
            previous = latest.get('verified_at')
            if (latest.get('verification_status') == 'verified' and isinstance(previous, (int, float))
                    and now - float(previous) < CREDENTIAL_VERIFIED_REFRESH_SECONDS):
                return False
            latest.update(verification_status='verified', verified_at=now)
            latest.pop('authentication_error', None)
        _save_credential_row(admission, path, latest)
    return outcome == 'rejected'


# ---- 空间凭据账（R5/R6）：有界使用轨迹、去重通知与监控凭据目标 ----
# 账目录放在受保护私密交互目录的点前缀子目录：顶层原卡扫描只读 *.json 文件，不会把账当成原卡。
_LEDGER_PARTS = (*PRIVATE_INTERACTIONS_OWNER_PARTS, '.credential-ledger')
_REF_RE = re.compile(r'cred_[0-9a-f]{32}\Z')
_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z')
_OUTCOMES = frozenset({'verified', 'rejected', 'forbidden', 'unreachable', 'http_error', 'missing', 'unusable',
                       'materialized', 'succeeded', 'failed', 'not_started', 'blocked'})
_NOTICE_KINDS = frozenset({'submitted', 'rejected', 'replaced', 'revoked', 'expiring'})

# 每条凭据保留的最近使用记录条数上限，超出丢弃最旧，365 天运行也不会无界增长。
SPACE_CREDENTIAL_USAGE_TRAIL_ENTRIES = 16
# 同一凭据/任务/结果在该秒数内重复使用不再写账（避免高频调用写放大）；超出后才在同一条上累计窗口次数并刷新最近时间。
SPACE_CREDENTIAL_USAGE_COALESCE_SECONDS = 60
# 每个空间保留的去重通知条数上限（含已投递与投递失败），超出丢弃最旧。
SPACE_CREDENTIAL_NOTIFICATION_ENTRIES = 256
# 每个空间记录声明了凭据目标的监控数量上限，超出丢弃最久未更新的绑定。
SPACE_CREDENTIAL_JOB_BINDING_COUNT = 512
# 单个监控可声明的凭据目标（origin 或系统别名）数量上限。
SPACE_CREDENTIAL_JOB_TARGETS_COUNT = 16


# LLM: 路径只由受控目录与opaque ref拼成，ref格式不合法直接拒绝，不能借参数穿越目录。
# 函数用途: 返回一条凭据的使用轨迹文件路径。
def usage_path(owner_home, credential_ref) -> Path:
    if not isinstance(credential_ref, str) or _REF_RE.fullmatch(credential_ref) is None:
        raise ValueError('凭据引用无效')
    return Path(owner_home).joinpath(*_LEDGER_PARTS, 'usage-' + credential_ref + '.json')


def _notifications_path(owner_home) -> Path:
    return Path(owner_home).joinpath(*_LEDGER_PARTS, 'notifications.json')


def _jobs_path(owner_home) -> Path:
    return Path(owner_home).joinpath(*_LEDGER_PARTS, 'jobs.json')


def read_job_binding_ledger(owner_home) -> dict:
    """迁移和改写前严格读取旧账。展示读口会把损坏当作空账，不能用于接管绑定。"""
    path = _jobs_path(owner_home)
    text = read_text_beneath(Path(owner_home), path.relative_to(owner_home).parts)
    if text is None:
        return {'schema': 'credential-job-targets.v1', 'jobs': {}}
    payload = json.loads(text)
    if (not isinstance(payload, dict) or payload.get('schema') != 'credential-job-targets.v1'
            or not isinstance(payload.get('jobs'), dict) or len(payload['jobs']) > SPACE_CREDENTIAL_JOB_BINDING_COUNT):
        raise ValueError('旧版监控凭据账格式无效')
    return payload


# LLM: 读取沿no-follow原语；缺失返回空对象，损坏只计为空并记日志类型，不把正文写入日志。
# 函数用途: 安全读取一份账文件。
def _read(owner_home, path: Path) -> dict:
    relative = path.relative_to(Path(owner_home)).parts
    try:
        text = read_text_beneath(Path(owner_home), relative)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ValueError) as exc:
        _LOGGER.warning('credential_ledger_read_failed file=%s error_type=%s', path.name, type(exc).__name__)
        return {}
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        _LOGGER.warning('credential_ledger_corrupt file=%s', path.name)
        return {}
    return value if isinstance(value, dict) else {}


# LLM: 写入先过原owner配额再取文件锁；配额来源可为Agent或冷路径inputs.quota，二者都缺时只读不写。
# 函数用途: 在配额与文件锁内完成一次账文件读改写。
@contextmanager
def _ledger_write(owner_home, path: Path, quota=None, *, admission=None):
    if quota is None and admission is None:
        # 写入必须经过原owner磁盘配额；没有配额来源时不落盘（调用方记日志），绝不绕过配额。
        raise RuntimeError('凭据账写入缺少owner配额')
    with (quota.admission() if admission is None else nullcontext(admission)) as admission:
        with locked_json_path(path):
            payload = read_job_binding_ledger(owner_home) if path == _jobs_path(owner_home) else _read(owner_home, path)
            state = {'payload': payload, 'changed': False}
            yield state
            if state['changed']:
                text = json.dumps(state['payload'], ensure_ascii=False, sort_keys=True)
                if admission is not None:
                    admission.check([OwnerQuotaChange(path, len(text.encode()))])
                write_private_json_file_atomic_unlocked(path, state['payload'], durable=False)


def _quota_of(agent):
    return getattr(agent, 'owner_quota', None)


class _BlockingQuota:
    """把冷路径 inputs.quota 的阻塞策略原样带进账写入；不新增配额来源。"""

    def __init__(self, quota, blocking):
        self._quota, self._blocking = quota, bool(blocking)

    def admission(self):
        return self._quota.admission(blocking=self._blocking)


# LLM: 冷路径不能在网关回调里无界等待配额锁；沿原 inputs.blocking 透传；缺配额返回None，随后写入被拒并只记日志。
# 函数用途: 为账写入包装调用方的配额与阻塞策略。
def blocking_quota(quota, blocking=True):
    return None if quota is None else _BlockingQuota(quota, blocking)


def _safe_id(value) -> str:
    text = str(value or '').strip()
    return text if _ID_RE.fullmatch(text) else ''


def current_consumer_run(agent):
    """任务身份和目标同取本轮快照，调度账不可读时不推断绑定。"""
    current = getattr(agent, '_current_run_params', None)
    task_id = _safe_id(getattr(current, 'task_id', '') or getattr(current, 'run_id', ''))
    repository = getattr(agent, 'scheduler_repository', None)
    if task_id and repository is not None:
        try:
            run = repository.get_active_run(task_id)
            if isinstance(run, dict) and run.get('run_id') == task_id and _safe_id(run.get('job_id')):
                return task_id, run
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            pass
    return task_id, {}


def current_consumer(agent) -> tuple[str, str]:
    task_id, run = current_consumer_run(agent)
    return task_id, _safe_id(run.get('job_id'))


# LLM: 账只记录不含秘密的结构化事实；写失败只记日志，绝不阻断或改变工具结果与凭据状态。
# 函数用途: 追加一条有界使用记录（同任务同结果在合并窗口内只累计次数）。
def record_credential_usage(agent, *, credential_ref, origin, outcome, consumer, task_id=None, job_id=None) -> bool:
    if outcome not in _OUTCOMES:
        outcome = 'failed'
    home_paths = getattr(agent, 'home_paths', None)
    if home_paths is None:
        return False
    if task_id is None or job_id is None:
        auto_task, auto_job = current_consumer(agent)
        task_id = auto_task if task_id is None else _safe_id(task_id)
        job_id = auto_job if job_id is None else _safe_id(job_id)
    try:
        path = usage_path(home_paths.owner_home_dir, credential_ref)
        now = time.time()
        with _ledger_write(home_paths.owner_home_dir, path, _quota_of(agent)) as state:
            payload = state['payload']
            entries = [item for item in payload.get('entries', []) if isinstance(item, dict)]
            last = entries[-1] if entries else None
            same = (last is not None and last.get('task_id') == task_id and last.get('job_id') == job_id
                    and last.get('outcome') == outcome and last.get('consumer') == str(consumer))
            if same and now - float(last.get('last_at') or 0) < SPACE_CREDENTIAL_USAGE_COALESCE_SECONDS:
                return True
            if same:
                last.update(last_at=now, count=int(last.get('count') or 1) + 1)
            else:
                entries.append({'at': now, 'last_at': now, 'count': 1, 'task_id': task_id, 'job_id': job_id,
                                'credential_ref': credential_ref, 'origin': str(origin or ''),
                                'outcome': outcome, 'consumer': str(consumer)})
            payload.update(schema='credential-usage.v1', credential_ref=credential_ref,
                           entries=entries[-SPACE_CREDENTIAL_USAGE_TRAIL_ENTRIES:], updated_at=now)
            state['changed'] = True
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _LOGGER.warning('credential_usage_record_failed credential_ref=%s error_type=%s', credential_ref, type(exc).__name__)
        return False
    _LOGGER.info('credential_usage credential_ref=%s origin=%s outcome=%s consumer=%s task_id=%s job_id=%s',
                 credential_ref, origin, outcome, consumer, task_id, job_id)
    return True


# LLM: 只读；无记录返回空列表，坏行过滤，不解密任何东西。
# 函数用途: 读取一条凭据的最近使用轨迹（最旧在前）。
def read_credential_usage(owner_home, credential_ref) -> list[dict]:
    try:
        path = usage_path(owner_home, credential_ref)
    except ValueError:
        return []
    entries = _read(owner_home, path).get('entries', [])
    keys = ('at', 'last_at', 'count', 'task_id', 'job_id', 'credential_ref', 'origin', 'outcome', 'consumer')
    return [{key: item.get(key) for key in keys} for item in entries if isinstance(item, dict)][-SPACE_CREDENTIAL_USAGE_TRAIL_ENTRIES:]


# LLM: 去重键只由事件种类、opaque ref、代次与可选期限组成；同一事实首次登记返回通知，重复返回None。
# 函数用途: 在空间通知外发箱登记一次结构化通知，不投递网络。
def record_credential_notification(owner_home, quota, *, kind, row, extra='') -> dict | None:
    if kind not in _NOTICE_KINDS or not isinstance(row, dict):
        return None
    ref = row.get('credential_ref')
    if not isinstance(ref, str) or _REF_RE.fullmatch(ref) is None:
        return None
    generation = row.get('generation', 1) if type(row.get('generation', 1)) is int else 0
    key = hashlib.sha256(json.dumps([kind, ref, generation, str(extra)]).encode()).hexdigest()[:40]
    notice = {'key': key, 'kind': kind, 'credential_ref': ref, 'generation': generation,
              'origin': str(row.get('origin') or ''), 'alias': str(row.get('alias') or ''),
              'access_scope': str(row.get('access_scope') or 'task'),
              'submitter': str(row.get('submitter_actor_id') or ''),
              'expires_at': row.get('ready_expires_at'), 'at': time.time(), 'delivery': 'pending'}
    if row.get('replaced_by'):
        notice['replaced_by'] = str(row['replaced_by'])
    path = _notifications_path(owner_home)
    try:
        with _ledger_write(owner_home, path, quota) as state:
            items = [item for item in state['payload'].get('items', []) if isinstance(item, dict)]
            if any(item.get('key') == key for item in items):
                return None
            items.append(notice)
            state['payload'].update(schema='credential-notifications.v1', items=items[-SPACE_CREDENTIAL_NOTIFICATION_ENTRIES:])
            state['changed'] = True
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _LOGGER.warning('credential_notification_record_failed kind=%s credential_ref=%s error_type=%s',
                        kind, ref, type(exc).__name__)
        return None
    _LOGGER.log(logging.WARNING if kind == 'rejected' else logging.INFO,
                'credential_notification kind=%s credential_ref=%s generation=%s origin=%s alias=%s',
                    kind, ref, generation, notice['origin'], notice['alias'])
    return notice


# LLM: 只读外发箱；调用方决定展示范围，内容本身已不含秘密。
# 函数用途: 返回空间内全部已登记通知（最旧在前）。
def read_credential_notifications(owner_home) -> list[dict]:
    items = _read(owner_home, _notifications_path(owner_home)).get('items', [])
    return [dict(item) for item in items if isinstance(item, dict)]


def _mark_delivery(owner_home, quota, key, status):
    path = _notifications_path(owner_home)
    with _ledger_write(owner_home, path, quota) as state:
        for item in state['payload'].get('items', []):
            if isinstance(item, dict) and item.get('key') == key and item.get('delivery') != status:
                item['delivery'] = status
                item['delivered_at'] = time.time()
                state['changed'] = True


_NOTICE_TEXT = {
    'submitted': '凭据已提交',
    'rejected': '凭据被拒(401)，已标记 rejected，请由本空间成员通过安全凭据卡更新',
    'replaced': '凭据已被新卡替换，后续任务自动改用新凭据',
    'revoked': '凭据已撤销',
    'expiring': '凭据即将到期，请及时通过安全凭据卡更新',
}


# LLM: 目标只取本空间宿主事实：群=本群，个人=本人，local/main=已绑定管理员飞书身份；解析失败返回空，不猜目标。
# 函数用途: 解析空间管理员/告警通道的投递目标。
def _space_alert_target(agent) -> tuple[str, str]:
    home = getattr(agent, 'home_paths', None)
    kind = getattr(home, 'owner_kind', '')
    if kind in ('group', 'user') and getattr(home, 'owner_provider', '') == 'feishu':
        # home.owner_id 是目录层规范键（providers/feishu/groups/<chat>）；投递目标须是身份里的群 chat_id / 用户 open_id。
        from .owner_resolver import owner_identity_from_config

        identity = owner_identity_from_config(agent.config)
        return ('feishu', identity.owner_id) if identity.owner_kind == kind and identity.owner_id else ('', '')
    if kind == 'main':
        try:
            from ..capability.channel_message_target import resolve_message_target

            channel, actor, _service, error = resolve_message_target(agent, 'feishu')
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return '', ''
        return (str(channel or 'feishu'), str(actor)) if actor and not error else ('', '')
    return '', ''


# LLM: 尽力投递普通主动文本，不用控制卡、不重试；失败只更新外发箱状态，绝不抛出到工具或回调路径。
# 函数用途: 将外发箱中待投递的通知送到空间管理员/告警通道，单次最多处理limit条。
def deliver_pending_credential_notifications(agent, *, limit=8) -> int:
    home = getattr(agent, 'home_paths', None)
    service = getattr(agent, 'delivery_service', None)
    if home is None or service is None:
        return 0
    pending = [item for item in read_credential_notifications(home.owner_home_dir) if item.get('delivery') == 'pending'][:limit]
    if not pending:
        return 0
    channel, target = _space_alert_target(agent)
    delivered = 0
    for notice in pending:
        status = 'no_target'
        if channel and target:
            try:
                from ..conversation.channels import DeliveryContext, ReplyEnvelope

                label = notice['alias'] or notice['origin']
                text = (f"[凭据通知] {label}：{_NOTICE_TEXT.get(notice['kind'], notice['kind'])}"
                        f"（credential_ref={notice['credential_ref']}，第 {notice['generation']} 代）。")
                receipt = service.deliver(DeliveryContext(channel=channel, target=target, mode='proactive',
                                                          idempotency_key='credential-notice-' + notice['key']),
                                          ReplyEnvelope(content=text))
                status = 'delivered' if getattr(receipt, 'delivery_status', '') in {'delivered', 'sent', 'confirmed'} else 'failed'
            except Exception as exc:  # noqa: BLE001 - 通知投递是尽力而为，不能改变凭据或工具结果
                _LOGGER.warning('credential_notification_delivery_failed key=%s error_type=%s', notice['key'], type(exc).__name__)
                status = 'failed'
        try:
            _mark_delivery(home.owner_home_dir, _quota_of(agent), notice['key'], status)
        except (OSError, RuntimeError, TypeError, ValueError):
            pass
        delivered += status == 'delivered'
    return delivered


# LLM: 登记+尽力投递合一入口；去重命中时不再投递。
# 函数用途: 发出一次去重的空间凭据通知。
def notify_credential_event(agent, kind, row, *, extra='') -> bool:
    home = getattr(agent, 'home_paths', None)
    if home is None:
        return False
    notice = record_credential_notification(home.owner_home_dir, _quota_of(agent), kind=kind, row=row, extra=extra)
    if notice is None:
        return False
    deliver_pending_credential_notifications(agent)
    return True


def bind_job_credential_targets(owner_home, job_id, targets, *, admission):
    """只给旧版和账本展示写副本。复用调度事务的配额，返回仅可撤回本次写入的操作。"""
    job = _safe_id(job_id)
    if not job:
        raise ValueError('监控标识无效')
    path = _jobs_path(owner_home)
    with _ledger_write(owner_home, path, admission=admission) as state:
        before = dict(state['payload'])
        jobs = dict(before['jobs'])
        if targets:
            jobs[job] = {'targets': list(targets)[:SPACE_CREDENTIAL_JOB_TARGETS_COUNT], 'updated_at': time.time()}
        else:
            jobs.pop(job, None)
        if len(jobs) > SPACE_CREDENTIAL_JOB_BINDING_COUNT:
            ordered = sorted(jobs.items(), key=lambda item: float(item[1].get('updated_at') or 0))
            jobs = dict(ordered[-SPACE_CREDENTIAL_JOB_BINDING_COUNT:])
        state['payload'].update(schema='credential-job-targets.v1', jobs=jobs)
        state['changed'] = True

    def restore():
        with _ledger_write(owner_home, path, admission=admission) as current:
            if current['payload'] == state['payload']:
                current.update(payload=before, changed=True)

    return restore


# 只给展示和兼容性核对读，不能据此授权某一轮。
# 函数用途: 读取一个监控声明的凭据目标。
def job_credential_targets(owner_home, job_id) -> list[str]:
    job = _safe_id(job_id)
    if not job:
        return []
    entry = (_read(owner_home, _jobs_path(owner_home)).get('jobs') or {}).get(job)
    targets = entry.get('targets') if isinstance(entry, dict) else None
    return [str(item) for item in targets if isinstance(item, str)] if isinstance(targets, list) else []


# LLM: 只读；返回全部监控声明，供账本展示哪些监控依赖哪个目标。
# 函数用途: 读取空间内全部监控凭据目标声明。
def all_job_credential_targets(owner_home) -> dict[str, list[str]]:
    jobs = _read(owner_home, _jobs_path(owner_home)).get('jobs') or {}
    return {job: [str(item) for item in entry.get('targets', []) if isinstance(item, str)]
            for job, entry in jobs.items() if isinstance(entry, dict) and _safe_id(job)}
