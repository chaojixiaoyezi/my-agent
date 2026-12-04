"""在 Seatbelt 内驱动真实协议和调度器，记录独立验收回执。"""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from bench_stage12_real import (
    CONFIG_NAME,
    COVERAGE_NAME,
    DEFAULT_PERIOD_SECONDS,
    emit,
    event,
    request,
)
from stage12_bench.evidence import (
    EXPECTED_STORAGE_LANES,
    MAX_CLAIM_DELAY_SECONDS,
    MaintenanceEvidence,
    observe_skipped_slots,
    report_operational_audit,
    report_runs,
)

from agent_py_agent.agent.adapter import feishu as feishu_module
from agent_py_agent.agent.adapter import manager as manager_module
from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.manager import ChannelManager, configure_gateway_client
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_only_execution import execute_read_only_tool
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import load_config
from agent_py_agent.agent.user_space.owner_resolver import (
    owner_identity_from_config,
    owner_identity_from_owner_id,
)
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.cli.chat_parts import control_runtime as control

MONITORS_PER_OWNER = 15
WORKLOAD_BY_PERIOD = {
    300: ((360, 345, 330), (65, 85, 105, 125, 145, 155)),
    600: ((660, 660, 660), (120, 180, 300)),
}


def thread_for(agent, channel: str, conversation_id: str, actor: str):
    return agent.conversation_store.threads.get_or_create({
        'channel': channel, 'channel_conversation_id': conversation_id,
        'channel_user_id': actor, 'canonical_user_id': actor,
        'owner_id': agent.home_paths.owner_id, 'owner_home': str(agent.home_paths.owner_home_dir),
    })


def monitor_durations(period_seconds: int, *, preflight: bool, long_jobs: int) -> tuple[int, ...]:
    overdue, ordinary = WORKLOAD_BY_PERIOD[period_seconds]
    if preflight:
        return (ordinary[0],)
    long = overdue[:2] if long_jobs == 2 else overdue[2:]
    return long + tuple(ordinary[index % len(ordinary)] for index in range(len(long), MONITORS_PER_OWNER))


def schedule(agent, lab: Path, anchor: float, channel: str, *, preflight: bool, long_jobs: int,
             period_seconds: int = DEFAULT_PERIOD_SECONDS) -> list[dict]:
    owner = Path(agent.home_paths.owner_home_dir)
    source = Path(__file__).with_name('workload.py').read_text()
    scan_data = owner / 'workspace/stage12-scan-data'
    if not (scan_data / 'records.sqlite').is_file():
        raise RuntimeError('未找到真实 Workspace LocalStore')
    job_facts = []
    store = ScriptStore(owner)
    durations = monitor_durations(period_seconds, preflight=preflight, long_jobs=long_jobs)
    # 300 秒三轮的 backlog 长任务可能合法等待逾半个周期，保留这轮欠账供实测。
    backlog_grace = period_seconds if period_seconds == 300 and agent.config.scheduler_interval_overlap_policy == 'backlog' else None
    for index, seconds in enumerate(durations):
        name = f'stage12-{channel}-monitor-{index:02d}'
        # 各项监控拥有独立的资产身份，复用同一份可校验的工作负载代码。
        spec = AssetDescriptor(name, 'script', '真实生产副本完整性监控')
        definition = store.save_script(spec, source, timeout_seconds=900)
        definition_ref = execution_definition_ref('script', name, definition)
        actor = 'local-agent' if channel == 'chat' else owner_identity_from_config(agent.config).owner_id
        slot = name if channel == 'chat' else 'oc_' + name
        thread = thread_for(agent, channel, slot, actor)
        inputs = {'data_root': str(scan_data), 'owner_root': str(owner), 'name': name, 'seconds': seconds}
        job, _ = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
            name=name, prompt='', thread_id=thread.thread_id,
            schedule={'kind': 'every', 'every_seconds': period_seconds, 'anchor_at': anchor, 'timezone': 'UTC'},
            misfire_grace_seconds=backlog_grace,
            execution_target={'kind': 'script', 'asset_id': name, 'input_ref': {'inputs': inputs},
                              'execution_definition_ref': definition_ref},
            delivery={'mode': 'none'},
        ))
        job_facts.append({'name': name, 'job_id': job['job_id'], 'seconds': seconds,
                          'channel': channel, 'thread_id': thread.thread_id, 'asset_id': name,
                          'misfire_grace_seconds': job['misfire_grace_seconds']})
    emit(lab, 'jobs_registered', dict(owner=agent.home_paths.owner_id, jobs=job_facts, anchor=anchor,
         period_seconds=period_seconds, preflight=preflight))
    return job_facts


def probe_status(lab: Path, adapter_port: int, token: str, cli, received: dict, changed: threading.Condition,
                 conversation_id: str, feishu_actor: str) -> None:
    key = 'om_stage12_' + uuid.uuid4().hex
    started = time.monotonic()
    state = control.ChatControlState(True, 0, '', 0., conversation_id)
    cmd = parse_conversation_control('/status', allow_scoped_stop=True)
    result = control.execute_chat_control(control.ChatControlExecution(cli, True, state), cmd, message_id=key)
    tui_ms = (time.monotonic() - started) * 1000
    emit(lab, 'tui_status', dict(ms=tui_ms, ok=result.ok,
         error_code=result.error_code, control_state=result.control_state,
         has_snapshot=result.status is not None, user_role=getattr(result.status, 'user_role', None),
         verbose_level=getattr(result.status, 'verbose_level', None),
         has_permission_mode=bool(getattr(result.status, 'permission_mode', '')),
         has_im_task_status=bool(result.status and result.status.im_task_status), request_id=key))
    started = time.monotonic()
    status, callback = request(adapter_port, '/feishu/callback', event(key, token, conversation_id, feishu_actor))
    with changed:
        delivered = changed.wait_for(lambda: key in received, timeout=15)
        output = received.pop(key, '')
    feishu_ms = (time.monotonic() - started) * 1000
    lines = output.splitlines()
    route_visible = any(line.startswith('主控路由：') for line in lines)
    tasks_visible = any(line.startswith('独立后台任务：') for line in lines)
    emit(lab, 'feishu_status', dict(ms=feishu_ms, http_status=status, callback_code=callback.get('code'),
         delivered=delivered, unknown='当前会话状态尚未发布' in output, route_visible=route_visible,
         tasks_visible=tasks_visible, normal_user='用户身份：普通用户' in lines, request_id=key))
    if status != 200 or not delivered or not result.ok or not result.status or not tasks_visible:
        raise RuntimeError('状态协议验收失败，见 evidence.jsonl')
    if max(tui_ms, feishu_ms) > 10000:
        raise RuntimeError('状态协议验收失败，见 evidence.jsonl')


def probe_tool(lab: Path, agent, channel: str) -> bool:
    request_id = 'stage12-read-' + uuid.uuid4().hex
    root = Path(agent.home_paths.owner_home_dir)
    path = root / 'workspace/stage12-scan-data/data/scheduler/history.jsonl'
    started = time.monotonic()
    params = RunParams(request_id=request_id, run_id=request_id, save=True)
    try:
        reply, output = execute_read_only_tool(agent, params, tool_name='read_file',
            arguments={'path': str(path), 'start_line': 1, 'end_line': 1})
        elapsed_ms = (time.monotonic() - started) * 1000
        ok = bool(reply.result.ok and output) and elapsed_ms <= 20000
        emit(lab, 'foreground_tool', dict(owner=agent.home_paths.owner_id, channel=channel,
             path='host_tool_runtime', request_id=request_id, ok=ok, ms=elapsed_ms,
             tool_error_code=reply.result.error_code))
        return ok
    except (OSError, RuntimeError, ValueError) as error:
        emit(lab, 'foreground_tool', dict(owner=agent.home_paths.owner_id, channel=channel,
             path='host_tool_runtime', request_id=request_id, ok=False, error_type=type(error).__name__,
             ms=(time.monotonic() - started) * 1000))
        return False


def pause_plan(agent, jobs: list[dict]) -> None:
    for job in jobs:
        agent.scheduler_repository.pause_job(job['job_id'], expected_version=None, reason='bench_window_elapsed')


def _wait_gateway(lab: Path, port: int, headers: dict, gateway) -> None:
    stop_at = time.monotonic() + 120
    while time.monotonic() < stop_at and gateway.poll() is None:
        try:
            status, payload = request(port, '/status', headers=headers)
            if status == 200:
                return
            emit(lab, 'gateway_startup_probe', dict(http_status=status, error_code=payload.get('error_code')))
        except (URLError, OSError) as error:
            if not isinstance(getattr(error, 'reason', error), ConnectionRefusedError):
                emit(lab, 'gateway_startup_probe', dict(ok=False, error_type=type(error).__name__))
        time.sleep(0.25)
    raise RuntimeError(f'BENCH_GATEWAY_NOT_READY：隔离 Gateway 未就绪，子进程状态={gateway.poll()}，见 gateway.log')


def _audited_http_open(lab: Path, client: str, port: int, transport):
    covered = False

    def open_request(target, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *, context=None):
        nonlocal covered
        options = {}
        if data is not None:
            options['data'] = data
        if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
            options['timeout'] = timeout
        if context is not None:
            options['context'] = context
        url = urlsplit(getattr(target, 'full_url', ''))
        if url.scheme != 'http' or url.netloc != f'127.0.0.1:{port}':
            return transport(target, **options)
        route = url.path.partition('/')[2].partition('/')[0] or '/'
        try:
            response = transport(target, **options)
        except HTTPError as error:
            emit(lab, 'client_http', dict(client=client, route=route, http_status=error.code))
            raise
        except (URLError, OSError) as error:
            emit(lab, 'client_http', dict(client=client, route=route, ok=False, error_type=type(error).__name__))
            raise
        status = response.status
        if status != 200 or not covered:
            emit(lab, 'client_http', dict(client=client, route=route, http_status=status))
            covered |= status == 200
        return response

    return open_request


def _stop_gateway(gateway) -> dict:
    requested = gateway.poll() is None
    forced = False
    if requested:
        gateway.terminate()
        try:
            gateway.wait(timeout=25)
        except subprocess.TimeoutExpired:
            forced = True
            gateway.kill()
            gateway.wait()
    return dict(pid=gateway.pid, returncode=gateway.returncode, stop_requested=requested, forced=forced)


def run(args, gateway_port: int, callback_port: int) -> None:
    lab = args.lab
    home = lab / 'home'
    owner = home / 'owners/local/main'
    # 防止把内层参数直接传入脚本绕过隔离环境。
    if Path(os.environ.get('HOME', '/')).resolve() != lab / 'os-home':
        raise RuntimeError('仅允许在准备好的隔离进程入口执行')
    try:
        with socket.create_connection(('127.0.0.1', 1), timeout=1):
            raise RuntimeError('隔离探测发现未授权连接成功')
    except PermissionError:
        emit(lab, 'egress_denied', dict(transport='127.0.0.1:1'))
    cfg = load_config(lab / CONFIG_NAME)
    coverage = json.loads((lab / COVERAGE_NAME).read_text(encoding='utf-8'))
    if coverage['period_seconds'] != args.period_seconds:
        raise ValueError('BENCH_PERIOD_BINDING_MISMATCH：所选周期与实验封存计划不一致')
    local_owner_id, feishu_owner_id = coverage['run_owner_ids']
    feishu_identity = owner_identity_from_owner_id(feishu_owner_id)
    if (local_owner_id != 'local/main' or feishu_identity.provider != 'feishu' or feishu_identity.owner_kind != 'user'
            or feishu_owner_id != f'providers/feishu/users/{feishu_identity.owner_id}'):
        raise ValueError('BENCH_COVERAGE_OWNER_BINDING_INVALID')
    workspace = owner
    command = [sys.executable, '-m', 'agent_py_agent', '--config', str(lab / CONFIG_NAME),
               'gateway', 'run', '--workspace-root', str(workspace)]
    outcome = None
    exit_facts = {}
    client_log = (lab / 'client.stderr.log').open('w', encoding='utf-8')
    try:
        with client_log, redirect_stderr(client_log), (lab / 'gateway.log').open('w') as log, subprocess.Popen(
            command, cwd=lab / 'product', stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        ) as gateway:
            try:
                started = time.monotonic()
                headers = {'X-Gateway-Token': cfg.gateway_auth_token}
                _wait_gateway(lab, gateway_port, headers, gateway)
                emit(lab, 'gateway_ready', dict(pid=gateway.pid, ms=(time.monotonic() - started) * 1000))
                agent = SimpleAgent(cfg, workspace, workspace_roots=[workspace], defer_mcp_connect=True)
                if Path(agent.home_paths.owner_home_dir) != owner:
                    raise RuntimeError('Gateway 客户端 owner 与隔离副本不一致')
                scoped_cfg = load_config(lab / CONFIG_NAME)
                scoped_cfg.my_agent_owner_provider = 'feishu'
                scoped_cfg.my_agent_owner_kind = 'user'
                scoped_cfg.my_agent_owner_id = feishu_identity.owner_id
                scoped_root = home / 'owners' / feishu_owner_id
                scoped_agent = SimpleAgent(scoped_cfg, scoped_root, workspace_roots=[scoped_root], defer_mcp_connect=True)
                if (Path(scoped_agent.home_paths.owner_home_dir) != scoped_root
                        or scoped_agent.home_paths.owner_id != feishu_owner_id):
                    raise RuntimeError('飞书客户端 owner 与隔离副本不一致')
                tui_open = _audited_http_open(lab, 'tui', gateway_port, urllib.request.urlopen)
                feishu_open = _audited_http_open(lab, 'feishu', gateway_port, manager_module.open_authenticated_request)
                with patch.object(urllib.request, 'urlopen', tui_open), patch.object(
                    manager_module, 'open_authenticated_request', feishu_open,
                ):
                    outcome = probe(lab, agent, scoped_agent, callback_port, args.rounds, preflight=args.preflight,
                                    long_owner=args.long_owner, coverage=coverage, period_seconds=args.period_seconds)
            finally:
                exit_facts = _stop_gateway(gateway)
                emit(lab, 'gateway_exit', exit_facts)
    except BaseException as error:
        emit(lab, 'bench_failure', dict(error_type=type(error).__name__))
        raise
    finally:
        audit = report_operational_audit(lab, exit_facts, client_capture_closed=client_log.closed)
    if outcome is not None:
        outcome['clean'] &= audit['clean']
        emit(lab, 'round_window_complete', dict(**outcome, operational_audit=audit,
             full_gate_pass=outcome['eligible_for_full_gate'] and outcome['clean']))
    if not audit['clean']:
        raise RuntimeError('BENCH_OPERATIONAL_AUDIT_BLOCKED：检查 operational-errors.jsonl 及 operational_audit 回执')
    if outcome is not None and not outcome['clean']:
        raise RuntimeError('真实周期验收存在缺失或失败，请检查 evidence.jsonl')
    if outcome is not None and outcome['input_eligible_for_full_gate'] and not outcome['eligible_for_full_gate']:
        raise RuntimeError('BENCH_LOCAL_EVENTS_PHYSICAL_RECLAMATION_UNVERIFIED：原生物理回收义务未闭合，见 evidence.jsonl')


def probe(lab: Path, agent, scoped_agent, callback_port: int, rounds: int, *, preflight: bool,
          long_owner: str, coverage: dict, period_seconds: int = DEFAULT_PERIOD_SECONDS) -> dict | None:
    cfg = agent.config
    feishu_actor = owner_identity_from_config(scoped_agent.config).owner_id
    overlap_policy = cfg.scheduler_interval_overlap_policy
    token = secrets.token_hex(16)
    manager = ChannelManager(cfg.gateway_port, delivery_state_dir=lab / 'feishu-delivery')
    configure_gateway_client(manager, agent)
    client = GatewayChatClientAgent(None, cfg, agent.root, [agent.root], agent.home_paths)
    adapter = FeishuAdapter({
        'my_agent_home': str(agent.home_paths.root), 'gateway_port': cfg.gateway_port,
        'gateway_auth_token': cfg.gateway_auth_token, 'feishu_connection_mode': 'webhook',
        'feishu_verification_token': token, 'feishu_session_lock_enabled': False,
    }, callback_port=callback_port, workspace_root=agent.root, live_config=None)
    got: dict[str, str] = {}
    changed = threading.Condition()

    def reply(message_id, text, idempotency_key='', *, reply_in_thread=None,
              require_fragment_receipts=False, require_active=None, fragments=None) -> bool:
        with changed:
            got[message_id] = str(text)
            changed.notify_all()
        return True

    adapter.reply_message = reply
    adapter.send_message = lambda *_args, **_kw: False
    adapter.on_message(manager.route_message)
    manager.register_adapter(adapter)
    original_server = feishu_module.GatewayBoundedHTTPServer

    def loopback_server(server_address, request_handler_class, bind_and_activate=True, *,
                        config=None, control_lane_workers=0, pending_connection_limit=0):
        if server_address != ('0.0.0.0', callback_port):
            raise RuntimeError('飞书 webhook 监听参数与实验预留端口不一致')
        return original_server(
            ('127.0.0.1', callback_port), request_handler_class, bind_and_activate,
            config=config, control_lane_workers=control_lane_workers,
            pending_connection_limit=pending_connection_limit,
        )

    # 原真实服务器、回调和适配器生命周期照常运行，仅外层绑定在本机环回地址。
    try:
        with patch.object(feishu_module, 'GatewayBoundedHTTPServer', loopback_server):
            manager.start_all()
        if adapter._server is None or adapter._server.server_address[0] != '127.0.0.1':
            raise RuntimeError('飞书 webhook 未在本机环回地址启动')
        challenge_status, challenge = request(callback_port, '/feishu/callback', {'type': 'url_verification',
                                              'token': token, 'challenge': 'stage12-local'})
        emit(lab, 'client_http', dict(client='feishu_callback', route='callback_challenge', http_status=challenge_status))
        if challenge_status != 200 or challenge.get('challenge') != 'stage12-local':
            raise RuntimeError('本机飞书 webhook 握手失败')
        cid = 'oc_stage12_shared_status'
        thread_for(agent, 'chat', cid, 'local-agent')
        thread_for(scoped_agent, 'feishu', cid, feishu_actor)
        emit(lab, 'wire_config', dict(tui_owner=agent.home_paths.owner_id,
             feishu_owner=scoped_agent.home_paths.owner_id, conversation_id=cid,
             feishu='loopback webhook/adapter/Gateway/durable delivery/local sink', tui='normal control client',
             local_replay_verification_token=True, platform_login_exercised=False,
             scheduler_interval_overlap_policy=overlap_policy))
        probe_status(lab, callback_port, token, client, got, changed, cid, feishu_actor)
        if rounds == 0 and not preflight:
            return
        window_start = time.time()
        anchor = window_start + (50 if preflight else 120)
        maintenance = [MaintenanceEvidence(lab, scope, window_start) for scope in (agent, scoped_agent)]
        local_jobs = schedule(agent, lab, anchor, 'chat', preflight=preflight, long_jobs=1 + (long_owner == 'chat'),
                              period_seconds=period_seconds)
        feishu_jobs = schedule(scoped_agent, lab, anchor, 'feishu', preflight=preflight,
                               long_jobs=1 + (long_owner == 'feishu'), period_seconds=period_seconds)
        if time.time() >= anchor:
            raise RuntimeError('注册完毕时起始周期已开始，无法判定首次准时率')
        scopes = ((agent, local_jobs), (scoped_agent, feishu_jobs))
        slots = tuple(anchor + index * period_seconds for index in range(1 if preflight else rounds))
        final_slot = slots[-1]
        longest = max(job['seconds'] for _, jobs in scopes for job in jobs)
        spill = max(0, longest - period_seconds) * (len(slots) - 1) if overlap_policy != 'skip' else 0
        deadline = final_slot + (230 if preflight else longest + spill + 120)
        jitter = max(scoped.scheduler_service.monitor_jitter_window_seconds for scoped, _ in scopes)
        # 留出最后一个补跑的错峰及领取预算，同时在下一计划槽到来前暂停。
        pause_delay = max(180, spill + jitter + MAX_CLAIM_DELAY_SECONDS * len(slots) + 10)
        if pause_delay >= period_seconds:
            raise RuntimeError('BENCH_PAUSE_WINDOW_UNAVAILABLE：调度补跑预算占满下一周期，见已登记计划')
        stop_new_plans = final_slot + pause_delay
        tool_probe_results = []
        status_failures = 0
        paused = False
        skip_proofs = {}
        next_tool_probe = anchor + 30
        while time.time() < deadline:
            now = time.time()
            if not paused and now >= stop_new_plans:
                for scoped, jobs in scopes:
                    pause_plan(scoped, jobs)
                paused_at = time.time()
                paused = True
                emit(lab, 'registration_paused_after_final_slot', dict(paused_at=paused_at,
                     final_slot=final_slot, next_slot=final_slot + period_seconds))
                if paused_at >= final_slot + period_seconds:
                    raise RuntimeError('BENCH_SCHEDULER_PAUSE_LATE：暂停完成时下一周期已到，见 evidence.jsonl')
            for evidence in maintenance:
                evidence.observe()
            if not paused and 0 < stop_new_plans - now <= 55:
                # 暂停前保留写门时间，避免长前台探针拖到未计划的下一周期。
                if overlap_policy == 'skip' and len(slots) > 1:
                    for scoped, jobs in scopes:
                        observe_skipped_slots(lab, scoped, jobs, slots, period_seconds, skip_proofs)
                time.sleep(min(5, max(0, stop_new_plans - time.time())))
                continue
            try:
                probe_status(lab, callback_port, token, client, got, changed, cid, feishu_actor)
            except (OSError, RuntimeError) as error:
                status_failures += 1
                emit(lab, 'foreground_probe_error', dict(error_type=type(error).__name__))
            now = time.time()
            if not paused and next_tool_probe <= now < stop_new_plans - 55:
                tool_probe_results += [probe_tool(lab, agent, 'chat'), probe_tool(lab, scoped_agent, 'feishu')]
                next_tool_probe = now + 90
            if not paused and overlap_policy == 'skip' and len(slots) > 1 and now >= slots[1]:
                # 控制面探针之间只保留每个已登记长任务、每个到期槽的一条水位证据。
                for scoped, jobs in scopes:
                    observe_skipped_slots(lab, scoped, jobs, slots, period_seconds, skip_proofs)
            # 这里只调节前台采样频率，实际监控脚本的运行时间完全由真实工作填满。
            time.sleep(25 if paused else min(25, max(0, stop_new_plans - time.time())))
        reports = [report_runs(
            lab, scoped, jobs, slots, preflight=preflight, overlap_policy=overlap_policy,
            skip_proofs=skip_proofs,
            observed_files=tuple(coverage['observed_workload_file_families'][scoped.home_paths.owner_id]),
        ) for scoped, jobs in scopes]
        for evidence in maintenance:
            evidence.observe()
        maintenance_reports = {evidence.owner: evidence.report() for evidence in maintenance}
        storage_verified = all(report['verified_lanes'] == EXPECTED_STORAGE_LANES
                               for report in maintenance_reports.values())
        physical = {owner: report['physical_reclamation'] for owner, report in maintenance_reports.items()}
        input_eligible = coverage['eligible_for_full_gate']
        eligible_for_full_gate = input_eligible and all(state == 'cycle_complete' for state in physical.values())
        gate_blockers = dict(
            input_coverage=[] if input_eligible else coverage['source_owner_pair_issues'] or ['input_coverage_incomplete'],
            physical_reclamation={owner: state for owner, state in physical.items() if state != 'cycle_complete'},
            logical_maintenance={owner: sorted(EXPECTED_STORAGE_LANES - report['verified_lanes'])
                                 for owner, report in maintenance_reports.items()
                                 if report['verified_lanes'] != EXPECTED_STORAGE_LANES},
        )
        clean = (paused and not status_failures and bool(tool_probe_results)
                 and all(tool_probe_results) and all(not report['issue_counts'] for report in reports) and storage_verified)
        return dict(coverage, count=rounds, preflight=preflight, clean=clean, anchor=anchor, expected_slots=slots,
                    status_failures=status_failures, storage_verified=storage_verified,
                    local_events_physical_reclamation=physical, input_eligible_for_full_gate=input_eligible,
                    eligible_for_full_gate=eligible_for_full_gate, period_seconds=period_seconds,
                    storage_gate_blockers=gate_blockers, successful_tool_samples=sum(tool_probe_results),
                    tool_samples=len(tool_probe_results))
    finally:
        result = manager.stop_all().get(adapter.adapter_name)
        emit(lab, 'feishu_adapter_exit', dict(ok=result is not None and result.status == 'exited',
             status=result.status if result is not None else 'exit_unconfirmed',
             error_code=result.reason_code if result is not None else 'BENCH_FEISHU_EXIT_UNCONFIRMED'))
