# LLM: 通知接管只冻结已认证管理员的原会话绑定，版本属于原 job/run；不改 creator、来源、模型或执行权限。
# 模块用途: 校验持久通知接管引用，投递时重核原绑定/登录代次；显式/new仅跟随同owner同三元组后继。
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, copy_context
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from ..contracts.gates.network_safety import (
    GatewayEndpointConfig,
    NetworkSafetySettings,
    _canonical_ip,
)
from ..conversation.background_process_owner import canonical_observation_owner_id
from ..conversation.business_access import BusinessError
from ..conversation.host_actor import HostActorError
from ..plugin_host.errors import HostAPIError
from ..runtime_db.schema import runtime_db_path
from ..settings.defaults import config_value_or_default
from ..tooling.web import _default_network_resolver, _network_safety_error, _normalize_url
from ..tooling.web_fetch_runtime import (
    _connection_timed_out,
    _PinnedHTTPSConnection,
    _start_request_deadline,
    _target_for,
)
from ..user_space.admin_channel_identity import find_admin_channel_identity
from ..user_space.owner_policy import OwnerServiceStore
from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from .schedule import ScheduleValidationError

SCHEMA = 'scheduler_notification_binding.v1'
_FIELDS = frozenset({'schema_version', 'version', 'owner', 'source_thread_id', 'binding', 'admin_bound_at', 'request_id'})


# LLM: 原账本解析及写入共用严格形状；未知引用不得成为外发地址，owner 仍由原 repository 核对。
# 函数用途: 校验通知接管元数据，缺省表示继续原通知来源。
def normalize_notification_binding(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != _FIELDS or value.get('schema_version') != SCHEMA:
        raise ScheduleValidationError('通知接管记录无效')
    binding = value.get('binding')
    if (type(value.get('version')) is not int or value['version'] < 1
            or not isinstance(value.get('owner'), dict)
            or set(value['owner']) != {'provider', 'kind', 'id'}
            or any(not isinstance(item, str) or not item for item in value['owner'].values())
            or not isinstance(binding, dict) or set(binding) != {'channel', 'conversation_id', 'actor_id'}
            or any(not isinstance(item, str) or not item or item != item.strip() for item in binding.values())
            or any(not isinstance(value.get(key), str) or not value[key] for key in ('source_thread_id', 'request_id'))
            or isinstance(value.get('admin_bound_at'), bool)
            or not isinstance(value.get('admin_bound_at'), (int, float))
            or not math.isfinite(value['admin_bound_at'])):
        raise ScheduleValidationError('通知接管记录无效')
    return value


# LLM: 原认证登录代次和 ThreadStore 是投递锚；注销/重绑/重置使旧目标失效，不猜新管理员或借最新绑定。
# 函数用途: 在接管写入和投递时核对准确私人目标，沿显式/new链返回同通道后继，不猜最近会话。
def bound_notification_thread(agent, value, *, follow_latest_channel_session=True):
    value = normalize_notification_binding(value)
    home = agent.home_paths
    owner = {'provider': home.owner_provider, 'kind': home.owner_kind, 'id': home.owner_id}
    if value is None or value['owner'] != owner or owner['provider'] != 'local' or owner['kind'] != 'main':
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    binding = value['binding']
    identity = find_admin_channel_identity(home.root, binding['channel'], binding['actor_id'])
    if identity is None or identity.bound_at != value['admin_bound_at']:
        raise HostActorError('CHANNEL_ACTOR_IDENTITY_CONFLICT')
    thread = agent.conversation_store.threads.require(value['source_thread_id'])
    if follow_latest_channel_session:
        from ..conversation.store_threads import resolve_thread_successor_chain
        thread = agent.conversation_store.threads.require(resolve_thread_successor_chain(agent.conversation_store, thread.thread_id,
            binding=[binding['channel'], binding['actor_id'], binding['conversation_id']]))
    if thread.owner_id != owner['id'] or thread.owner_home != str(home.owner_home_dir) or not any(
            row.channel == binding['channel'] and row.channel_user_id == binding['actor_id']
            and row.channel_conversation_id == binding['conversation_id'] for row in thread.channel_bindings):
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    resolved, error = agent.conversation_store.threads.resolve_report(channel=binding['channel'],
        channel_conversation_id=binding['conversation_id'], channel_user_id=binding['actor_id'])
    if error or resolved is None or (resolved.thread_id != thread.thread_id if follow_latest_channel_session else
            resolved.owner_id != thread.owner_id or resolved.owner_home != thread.owner_home):
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    return thread


def enqueue_completed_notification(agent, *, owner_id, event_kind, event_id, payload):
    """主投递完成后追加独立通知；故障不传播，不借消息正文推导 owner 或事件身份。"""
    if not bool(getattr(getattr(agent, 'config', None), 'notify_delivery_enabled', False)):
        return
    try:
        if owner_id != agent.home_paths.owner_id:
            return
        enqueue_event(agent, owner_id=owner_id, event_kind=event_kind, event_id=event_id,
                      payload=payload)
    except Exception as exc:
        # 通知是原投递之后的独立副作用，只记录类型，避免 URL、密钥或消息正文进入日志。
        import logging
        logging.getLogger(__name__).warning('notify enqueue failed: %s', type(exc).__name__)


_OWNER_NETWORK_DISABLED = object()
NOTIFY_DRAIN_BATCH = 20
NOTIFY_WORKERS = 2

_executor = None
_worker_slots = None
_worker_lock = threading.Lock()
_cursor_key = os.urandom(32)
_dns_slots = None


def _resolve_bounded(host, timeout):
    """系统解析不可强杀；用有界 daemon 槽隔离，超时后不增开线程补偿。"""
    global _dns_slots
    with _worker_lock:
        if _dns_slots is None:
            _dns_slots = threading.BoundedSemaphore(_limit('NOTIFY_WORKERS'))
        slots = _dns_slots
    if timeout <= 0 or not slots.acquire(blocking=False):
        raise TimeoutError('resolver capacity or deadline')
    done, results, errors = threading.Event(), [], []
    resolver = _default_network_resolver

    def resolve():
        try:
            results.append(tuple(resolver(host)))
        except BaseException as error:
            errors.append(error)
        finally:
            slots.release()
            done.set()

    try:
        threading.Thread(target=resolve, name='notify-dns', daemon=True).start()
    except BaseException:
        slots.release()
        raise
    if not done.wait(timeout=timeout):
        raise TimeoutError('resolver deadline')
    if errors:
        raise errors[0]
    return results[0]


def _limit(name):
    return globals()[name]


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _config(call):
    return call.context.host.config


def _timeout(config):
    value = getattr(config, 'tool_http_timeout', 30)
    return float(value) if type(value) in (int, float) and math.isfinite(value) and value > 0 else 30.0


def _agent_egress(agent):
    from ..user_space.owner_policy import owner_network_scope

    enabled, egress = owner_network_scope(agent)
    if not enabled:
        return _OWNER_NETWORK_DISABLED
    return egress if egress is not None and egress.restricts else None


def _validate_url(value, config, previous=(), *, deadline=None, egress=None):
    """配置检查和发送共用有界解析；传入期限时 DNS 消耗计入同次 HTTP 总预算。"""
    deadline = time.monotonic() + _timeout(config) if deadline is None else deadline
    try:
        if egress is _OWNER_NETWORK_DISABLED:
            # owner 已关网：不解析 DNS、不发送；错误码与其他宿主网络工具一致。
            raise BusinessError('NETWORK_DISABLED')
        if type(value) is not str or any(ord(char) <= 32 or ord(char) == 127 for char in value):
            raise ValueError('url')
        url = _normalize_url(value)
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.fragment or '\\' in url:
            raise ValueError('https')
        host = (parts.hostname or '').lower().rstrip('.')
        literal = _canonical_ip(host)
        resolved = (literal,) if literal else _resolve_bounded(host, deadline - time.monotonic())
        settings = NetworkSafetySettings(
            allowed_private_hosts=tuple(config_value_or_default(config, 'allowed_private_hosts') or ()),
            allow_private_resolution=False, previous_resolved_ips=tuple(previous),
            gateway_endpoint=GatewayEndpointConfig(getattr(config, 'gateway_port', None)), egress_policy=egress)
        if not resolved:
            raise ValueError('outbound')
        error = _network_safety_error('notify', url, lambda _host: resolved, settings)
        if error is not None:
            code = str(error.reported_error_code or '')
            if code.startswith('EGRESS_'):
                # owner 出站拒绝只公开原因码、host:port、模式与下一步（不含 URL 路径或令牌）。
                findings = ((error.result_envelope or {}).get('network_safety_gate') or {}).get('findings') or [{}]
                evidence = findings[0].get('evidence') or {}
                raise BusinessError('OUTBOUND_DOMAIN_DENIED', details={
                    'egress_code': code, 'mode': str(evidence.get('mode') or ''),
                    'destination': str(evidence.get('destination') or ''), 'message': str(evidence.get('message') or '')})
            raise ValueError('outbound')
        return url, resolved
    except BusinessError:
        raise
    except TimeoutError:
        raise BusinessError('HOST_NOT_READY') from None
    except (ValueError, TypeError, OSError):
        # 不把异常文本（可能含 URL token）放进错误详情或回执。
        raise BusinessError('OUTBOUND_DOMAIN_DENIED') from None


def _secret_env(value):
    if value and (type(value) is not str or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', value) is None):
        raise BusinessError('INVALID_SCHEMA')
    return value or ''


def _own_channel(rows, channel_id, owner_id):
    row = rows.get(channel_id)
    if row is None or row.get('owner_id') != owner_id:
        raise BusinessError('RESOURCE_NOT_FOUND')
    return row


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PinnedHandler(HTTPSHandler):
    """urllib 连接复用原安全传输的 IP pin 与原域名 TLS 校验，禁用环境代理。"""
    def __init__(self, url, pin_ip):
        super().__init__()
        self.target = _target_for(url, pin_ip)

    def https_open(self, request):
        connections = []

        def connection(_host, timeout=None):
            import ssl
            conn = _PinnedHTTPSConnection(self.target, timeout, ssl.create_default_context())
            connections.append(conn)
            # 与原传输共用总期限中断，不能被持续滴流的响应头拖成长连接。
            _start_request_deadline(conn, timeout)
            return conn

        try:
            return self.do_open(connection, request)
        except Exception:
            if any(_connection_timed_out(conn) for conn in connections):
                raise TimeoutError() from None
            raise
        finally:
            for conn in connections:
                conn._request_deadline_timer.cancel()
                conn.close()


def _send_webhook(url, *, body, headers, timeout, pin_ip):
    """唯一真实传输边界；测试在此替换，既不读响应正文也不跟随重定向。"""
    opener = build_opener(ProxyHandler({}), _NoRedirect(), _PinnedHandler(url, pin_ip))
    request = Request(url, body, headers, method='POST')
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(response.status)
    except HTTPError as error:
        try:
            return int(error.code)
        finally:
            error.close()


def _get_delivery(repo, owner_id, outbox_id):
    # 点查也在 SQL 中核 scope/owner，不先读异主正文再做 Python 筛选。
    with repo._runtime_connection() as connection:
        row = connection.execute('SELECT * FROM outbox_entries WHERE scope=? AND owner_id=? AND outbox_id=?',
            ('notify', owner_id, outbox_id)).fetchone()
    if row is None:
        raise BusinessError('RESOURCE_NOT_FOUND')
    return repo._outbox_row_to_dict(row)


def _attempt(repo, row, channels, config, clock, egress=None):
    """一次领取只做一次发送；总预算从解析前开始，结算必须仍持有准确 claim。"""
    started = time.monotonic()
    deadline = started + _timeout(config)
    evidence = {'ok': False, 'http_status': 0, 'error_code': ''}
    try:
        if not getattr(config, 'notify_delivery_enabled', False):
            raise BusinessError('HOST_NOT_READY')
        channel = _own_channel(channels, row['payload']['channel_id'], row['owner_id'])
        if not channel['enabled'] and not row['payload'].get('test'):
            raise BusinessError('HOST_NOT_READY')
        url, resolved = _validate_url(channel['url'], config, channel.get('resolved_ips', ()), deadline=deadline, egress=egress)
        body = _json({key: row['payload'][key] for key in ('event', 'event_id', 'payload')})
        headers = {'Content-Type': 'application/json', 'Idempotency-Key': row['effect_key']}
        if channel['secret_env']:
            secret = os.environ.get(channel['secret_env'])
            if not secret:
                raise BusinessError('HOST_NOT_READY')
            headers['X-MyAgent-Signature'] = 'sha256=' + hmac.digest(secret.encode(), body, 'sha256').hex()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('delivery deadline')
        status = _send_webhook(url, body=body, headers=headers, timeout=remaining, pin_ip=resolved[0])
        evidence.update(ok=200 <= status < 300, http_status=status)
        if not evidence['ok']:
            evidence['error_code'] = 'NETWORK_REQUEST_FAILED'
    except (BusinessError, HostAPIError) as error:
        evidence['error_code'] = error.code
        if isinstance(error, BusinessError) and error.details.get('egress_code'):
            evidence['egress_code'] = error.details['egress_code']
    except TimeoutError:
        evidence['error_code'] = 'TOOL_TIMEOUT'
    except Exception:
        # 外部传输可抛任意库异常；只记结构化类别，不保存 URL、密钥或远端回显。
        evidence['error_code'] = 'NETWORK_REQUEST_FAILED'
    evidence['latency_ms'] = max(0, int((time.monotonic() - started) * 1000))
    return repo.settle_outbox_for_claim(
        claim=row, status='ACKED' if evidence['ok'] else 'FAILED', provider_evidence=evidence,
        next_retry_at=0 if evidence['ok'] else clock() + max(1.0, _timeout(config)))


def _submit(function, args=()):
    """执行器的队列也有界：满载不排内存任务，耐久 pending 留给下一次触发。"""
    global _executor, _worker_slots
    with _worker_lock:
        if _executor is None:
            workers = _limit('NOTIFY_WORKERS')
            _executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='notify')
            _worker_slots = threading.BoundedSemaphore(workers)
        slots = _worker_slots
        if not slots.acquire(blocking=False):
            return None
        try:
            context = copy_context()
            future = Context().run(_executor.submit, context.run, function, *args)
        except BaseException:
            slots.release()
            raise
    future.add_done_callback(lambda _future: slots.release())
    return future


def _read_channels(home, owner_id):
    store = OwnerServiceStore(home, owner_id=owner_id)
    store._readonly = True
    return {row['channel_id']: row for row in store.list('notify_channels')}


def _recover_expired(repo, owner_id, config, clock):
    """每次消费只回收一片过期领取；副作用不明仍保持至少一次语义。"""
    return repo.recover_outbox_for_scope(
        scope='notify', owner_id=owner_id, now=clock(), lease_seconds=max(1.0, 2 * _timeout(config)),
        limit=min(100, _limit('NOTIFY_DRAIN_BATCH')))


def notification_deadline(home, config=None):
    """只读原 owner 的自动通知责任；分别走状态/期限索引，不读 ACKED 历史。"""
    from ..io.sqlite_probe import quiescent_sqlite_probe

    owner_id = canonical_observation_owner_id(Path(home))
    if (not owner_id or not runtime_db_path(home).is_file()
            or config is not None and not getattr(config, 'notify_delivery_enabled', False)):
        return None
    deadlines = []
    with quiescent_sqlite_probe(Path(home), runtime_db_path(home), legacy=Path(home) / "data" / "runtime.db") as conn:
        if conn is None:
            return 0.0
        for status in ('PENDING', 'FAILED', 'IN_FLIGHT'):
            column = 'claimed_at' if status == 'IN_FLIGHT' else 'next_retry_at'
            ordering = 'claimed_at,outbox_id' if status == 'IN_FLIGHT' else 'next_retry_at,created_at,outbox_id'
            row = conn.execute(f'SELECT {column} FROM outbox_entries WHERE scope=? AND owner_id=? '
                'AND status=? AND json_extract(payload_json,\'$.event\')=\'scheduler_delivery\' '
                f'ORDER BY {ordering} LIMIT 1', ('notify', owner_id, status)).fetchone()
            if row is not None:
                deadlines.append(row[0] + (max(1.0, 2 * _timeout(config)) if status == 'IN_FLIGHT' else 0))
    return min(deadlines) if deadlines else None


def resume_notifications(agent, *, now=None):
    """由既有调度 tick 重试一片责任；满载保留 outbox，不另建 owner 队列或定时器。"""
    config, paths = agent.config, agent.home_paths
    if not getattr(config, 'notify_delivery_enabled', False):
        return None
    home, owner_id = paths.owner_home_dir, paths.owner_id
    if canonical_observation_owner_id(Path(home)) != owner_id:
        raise BusinessError('RESOURCE_NOT_FOUND')
    clock = getattr(agent, 'business_v13_clock', time.time)
    deadline = notification_deadline(home, config)
    if deadline is None or deadline > (clock() if now is None else now):
        return None
    repo = agent.prepare_notification_outbox_repository()
    return _kick(repo, home, owner_id, config, clock, True, _agent_egress(agent))


def _drain(repo, home, owner_id, config, clock, automatic_only=False, egress=None):
    if not getattr(config, 'notify_delivery_enabled', False):
        return []
    _recover_expired(repo, owner_id, config, clock)
    # 集合有自然上限，一批只读一次；逐条领取避免结算失败时把未开始的整批锁死。
    channels = _read_channels(home, owner_id)
    results = []

    def claim():
        outbox_id = ''
        if automatic_only:
            # 原入队触发保持通用事件语义；周期续跑只消费已完成调度的自动通知。
            with repo._runtime_connection() as conn:
                row = conn.execute("SELECT outbox_id FROM outbox_entries WHERE scope=? AND owner_id=? "
                    "AND status IN ('PENDING','FAILED') AND next_retry_at<=? "
                    "AND json_extract(payload_json,'$.event')='scheduler_delivery' "
                    "ORDER BY next_retry_at,created_at,outbox_id LIMIT 1", ('notify', owner_id, clock())).fetchone()
            if row is None:
                return []
            outbox_id = row[0]
        return repo.claim_outbox_for_scope(scope='notify', owner_id=owner_id,
            claimed_by='notify-' + uuid.uuid4().hex, batch_size=1, now=clock(), outbox_id=outbox_id)

    for _ in range(min(100, _limit('NOTIFY_DRAIN_BATCH'))):
        if not getattr(config, 'notify_delivery_enabled', False):
            break
        rows = claim()
        if not rows:
            break
        results.append(_attempt(repo, rows[0], channels, config, clock, egress))
    return results


def _kick(repo, home, owner_id, config, clock, automatic_only=False, egress=None):
    return _submit(_drain, (repo, home, owner_id, config, clock, automatic_only, egress))


def enqueue_event(agent, *, owner_id, event_kind, event_id, payload):
    """只消费调度器已认证的结构化事件；不需要或伪造 V13/通道绑定调用上下文。"""
    config = agent.config
    if not getattr(config, 'notify_delivery_enabled', False):
        return []
    paths = agent.home_paths
    identity = OwnerIdentity(paths.owner_provider, paths.owner_kind, Path(paths.owner_home_dir).name)
    owner = resolve_owner_home(paths.root, identity)
    if (not owner_id or owner_id != paths.owner_id or owner_id != owner.owner_id
            or owner.home_dir.resolve() != Path(paths.owner_home_dir).resolve()):
        raise BusinessError('RESOURCE_NOT_FOUND')
    if identity.owner_kind == 'user':
        from ..plugin_host.owner_context import owner_state
        from ..user_space.local_user_store import LocalUserStore
        owner_state(LocalUserStore(paths.root), identity)
    if (type(event_kind) is not str or re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', event_kind) is None
            or type(event_id) is not str or not event_id or type(payload) is not dict):
        raise BusinessError('INVALID_SCHEMA')
    _json(payload)
    home = owner.home_dir
    channels = _read_channels(home, owner_id)
    repo = agent.prepare_notification_outbox_repository()
    receipts = []
    for channel in channels.values():
        if channel.get('owner_id') != owner_id or not channel['enabled'] or event_kind not in channel['events']:
            continue
        key = hashlib.sha256(f'{owner_id}|{channel["channel_id"]}|{event_id}'.encode()).hexdigest()
        receipts.append(repo.enqueue_outbox(scope='notify', owner_id=owner_id, effect_key=key,
            payload={'channel_id': channel['channel_id'], 'event': event_kind,
                     'event_id': event_id, 'payload': payload}))
    _kick(repo, home, owner_id, config, getattr(agent, 'business_v13_clock', time.time), False, _agent_egress(agent))
    return receipts
