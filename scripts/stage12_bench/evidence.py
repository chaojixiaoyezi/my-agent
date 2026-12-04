"""用调度器实际终态与宿主日志汇总隔离验收证据。"""
from __future__ import annotations

import json
import math
import re
import time
from collections import Counter
from pathlib import Path

from bench_stage12_real import emit

from agent_py_agent.agent.common.nofollow_fs import read_bytes_snapshot_beneath
from agent_py_agent.agent.scheduler.schedule import monitor_dispatch_after
from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id

LOG_MARKERS = (
    'SCHEDULER_TICK_HELD', 'GATEWAY_OWNER_RETIRE_SLOW', 'GATEWAY_BACKGROUND_TICK_SLOW',
)
_LOG_TAG = re.compile(r'^(?:\[([a-z][a-z0-9_-]*)\]|([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+))(?=\s|$)\s*(.*)')
_LOG_FIELD = re.compile(r'([a-z][a-z0-9_]*)=([^\s]+)\s*')
_LOG_LEVEL = re.compile(
    r'^(?:(?:ERROR|CRITICAL):[\w.]+:|\d{4}-\d{2}-\d{2}[ T][\d:.,+-]+\s+(?:ERROR|CRITICAL)\s+)',
)
_HTTP_ACCESS = re.compile(
    r'^(?:\[gateway-http\]\s+)?(?:[\d.:]+ - - \[[^\]]+\] )?"[A-Z]+ [^"]+ HTTP/\d(?:\.\d)?" ([1-5]\d{2})(?:\s|$)',
)
_GATEWAY_STOP = re.compile(
    r'^\[gateway-run\] status=stopped pid=(\d+) reason=.+? drain_complete=(true|false) '
    r'interrupted_model_calls=(\d+) surviving_background_sessions=(\d+)$',
)
_GATEWAY_START = re.compile(r'^\[gateway-run\] status=(starting|running) pid=(\d+)(?:\s|$)')
_ERROR_VALUE = re.compile(r'(?:^|_)(?:BUSY|CONFLICT|FAILED|ERROR|UNAVAILABLE)(?:_|$)')
_CLIENT_LOG_ERROR = re.compile(
    r'^(?:(?:WARNING|ERROR):agent_py_agent\.agent\.adapter\.[\w.]+:)?'
    r'(?:停止飞书运输失败|停止适配器 channel=feishu) error_type=([\w.]+)$',
)
MAX_CLAIM_DELAY_SECONDS = 20
# 只使用领域通道实际提交的计数。items 包含目录发现、扫描等预算计量。
APPLIED_STORAGE_FIELDS = {
    'runtime_history': ('slimmed', 'deleted_events', 'deleted_llm_records', 'retired_tool_operations',
                        'deleted_result_blobs', 'retired_task_trees', 'expired_tombstones', 'deleted_items'),
    'local_events': ('deleted_items',),
    'conversation_messages': ('deleted_items',),
    'session_task_payloads': ('deleted_items',),
    'subagents': ('deleted_items',),
}
EXPECTED_STORAGE_LANES = frozenset(APPLIED_STORAGE_FIELDS)


def observe_skipped_slots(lab: Path, agent, jobs: list[dict], slots: tuple[float, ...], period: int,
                          proofs: dict[tuple[str, str, float], dict]) -> None:
    """在仍启用的计划上观察持久化周期水位，早于下一到期及 misfire 宽限。"""
    store = json.loads(agent.scheduler_repository.store_path.read_text())
    observed = time.time()
    owner = agent.home_paths.owner_id
    for job in jobs:
        if job['seconds'] <= period:
            continue
        job_id = job['job_id']
        state = store['jobs'][job_id]
        if state['status'] != 'active' or state.get('last_run_status') != 'done':
            continue
        next_slot = state['next_run_at']
        ended = state['last_run_at']
        anchored_next_slot = slots[0] + (int((ended - slots[0]) // period) + 1) * period
        if next_slot != anchored_next_slot:
            continue
        for slot in slots[1:]:
            key = (owner, job_id, slot)
            if (key in proofs or not slot <= ended <= observed < next_slot
                    or observed > slot + state['misfire_grace_seconds']):
                continue
            proof = dict(owner=owner, job_id=job_id, scheduled_for=slot,
                         observed_at=observed, last_run_at=ended, next_run_at=next_slot,
                         job_version=state['version'])
            proofs[key] = proof
            emit(lab, 'scheduler_overlap_watermark', proof)


def _report_slots(lab, owner, job_id, slots, rows, overlap_policy, skip_proofs, issues):
    by_slot = {}
    for row in rows:
        slot = row['scheduled_for']
        if row.get('trigger') != 'due' or slot not in slots:
            issues['unexpected_scheduler_terminal'] += 1
            continue
        by_slot.setdefault(slot, []).append(row)
    earlier_run = None
    for slot in slots:
        matches = by_slot.get(slot, [])
        prior = earlier_run
        overlaps = prior is not None and prior['started_at'] <= slot < prior['ended_at']
        disposition = 'execute'
        slot_issue = None
        if overlaps and overlap_policy == 'skip':
            disposition = 'skip'
            proof = skip_proofs.get((owner, job_id, slot))
            if matches:
                slot_issue = 'overlapping_slot_executed_under_skip'
            elif (not proof or proof['last_run_at'] != prior['ended_at']
                  or prior['created_at'] >= slot):
                slot_issue = 'overlap_skip_unverified'
        elif overlaps and overlap_policy == 'coalesce' and any(
            slot < later < prior['ended_at'] for later in slots
        ):
            disposition = 'coalesced_into_later_slot'
            if matches:
                slot_issue = 'extra_coalesced_occurrence'
        elif len(matches) != 1 or matches[0]['status'] != 'done' or not matches[0]['started_at']:
            slot_issue = 'missing_or_duplicate_successful_slot'
        if slot_issue:
            issues[slot_issue] += 1
        for row in matches:
            if row['started_at']:
                earlier_run = row
        emit(lab, 'scheduler_due_slot', dict(owner=owner, job_id=job_id, scheduled_for=slot,
             expected=disposition, issue=slot_issue, run_ids=[row['run_id'] for row in matches],
             overlapping_run_id=prior['run_id'] if overlaps else None))


def report_runs(lab: Path, agent, jobs: list[dict], slots: tuple[float, ...], *, preflight: bool,
                overlap_policy: str, skip_proofs: dict[tuple[str, str, float], dict],
                observed_files: tuple[str, ...]) -> dict:
    repo = agent.scheduler_repository
    owner = agent.home_paths.owner_id
    store = json.loads(repo.store_path.read_text())
    active = store.get('runs', {})
    issue_counts: Counter[str] = Counter()
    durations: list[float] = []
    outcomes: Counter[str] = Counter()
    for job in jobs:
        job_id = job['job_id']
        rows, errors = repo.history(job_id=job_id, limit=32)
        if errors:
            issue_counts['history_errors'] += len(errors)
        if len(rows) == 32:
            issue_counts['history_observation_limit_reached'] += 1
        _report_slots(lab, owner, job_id, slots, rows, overlap_policy, skip_proofs, issue_counts)
        work = sorted((row for row in rows if row['started_at']), key=lambda row: row['started_at'])
        preceding_by_run = {following['run_id']: previous for previous, following in zip(work, work[1:])}
        for row in rows:
            duration = row['ended_at'] - row['started_at'] if row['started_at'] else None
            claim_delay = row['claimed_at'] - row['scheduled_for'] if row['claimed_at'] else None
            prior = preceding_by_run.get(row['run_id'])
            waiting_for_prior = False
            if prior is not None:
                if prior['ended_at'] > row['started_at']:
                    issue_counts['single_flight_overlap'] += 1
                waiting_for_prior = prior['started_at'] <= row['scheduled_for'] < prior['ended_at']
            if row['scheduled_for'] > row['created_at'] or (
                row['started_at'] and row['created_at'] > row['started_at']
            ):
                issue_counts['invalid_execution_timeline'] += 1
            dispatch_eligible = monitor_dispatch_after(
                # dispatch_after 也含实际预留时刻。以原计划和可执行起点为准，才能测到晚预留。
                {**row, 'dispatch_after': 0}, owner_id=owner,
                window_seconds=agent.scheduler_service.monitor_jitter_window_seconds,
            )
            if waiting_for_prior:
                dispatch_eligible = max(dispatch_eligible, prior['ended_at'])
            post_slot_delay = row['claimed_at'] - dispatch_eligible if claim_delay is not None else None
            structured = row.get('structured_result')
            metrics = structured.get('output_data') if isinstance(structured, dict) else None
            if row['status'] == 'done' and duration is not None:
                if claim_delay is None:
                    issue_counts['successful_terminal_without_claim'] += 1
                required_metrics = ('started_at', 'finished_at', 'rows', 'file_bytes', 'cpu_seconds')
                if (not isinstance(metrics, dict) or metrics.get('name') != job['name']
                        or any(type(metrics.get(field)) not in (int, float) for field in required_metrics)):
                    issue_counts['missing_worker_receipt'] += 1
                else:
                    elapsed = metrics['finished_at'] - metrics['started_at']
                    durations.append(elapsed)
                    if (metrics.get('duration_seconds') != job['seconds'] or elapsed < job['seconds']
                            or min(metrics['rows'], metrics['file_bytes'], metrics['cpu_seconds']) <= 0):
                        issue_counts['insufficient_real_work'] += 1
                    for field, expected_families in (
                        ('db_rows_by_family', ('tool_operations', 'records')),
                        ('file_bytes_by_family', observed_files),
                    ):
                        measured = metrics.get(field)
                        missing = [family for family in expected_families
                                   if not isinstance(measured, dict)
                                   or type(measured.get(family)) is not int or measured[family] <= 0]
                        if missing:
                            issue_counts['missing_worker_family_observation'] += len(missing)
                            emit(lab, 'worker_family_observation_missing', dict(owner=owner, job_id=job_id,
                                 run_id=row['run_id'], field=field, families=missing))
            if post_slot_delay is not None and post_slot_delay > MAX_CLAIM_DELAY_SECONDS:
                issue_counts['claim_delay_over_20_seconds'] += 1
            if row.get('use_llm') or row.get('model_call_count', 0):
                issue_counts['model_path'] += 1
            if row.get('dispatch_admitted') and not row.get('wake_signal_id'):
                issue_counts['admitted_without_wake'] += 1
            outcomes[row['status']] += 1
            emit(lab, 'scheduler_terminal', dict(owner=owner, job_id=job_id, run_id=row['run_id'],
                 status=row['status'], scheduled_for=row['scheduled_for'], started_at=row['started_at'],
                 planned_work_seconds=job['seconds'],
                 reservation_delay_seconds=row['created_at'] - row['scheduled_for'],
                 dispatch_eligible_at=dispatch_eligible, claim_delay_seconds=claim_delay,
                 claim_after_eligible_seconds=post_slot_delay,
                 waited_for_previous_run=waiting_for_prior, elapsed_seconds=duration,
                 error_code=row.get('error_code'), delivery_status=row.get('delivery_status'),
                 wake_signal_id=row.get('wake_signal_id'),
                 model_call_count=row.get('model_call_count'), worker=metrics))
        for row in active.values():
            if row.get('job_id') == job_id:
                issue_counts['still_active'] += 1
                emit(lab, 'scheduler_unsettled', dict(owner=owner, job_id=job_id, run_id=row.get('run_id'),
                     status=row.get('status'), wake_signal_id=row.get('wake_signal_id')))
    overview = dict(owner=owner, status_counts=outcomes, issue_counts=issue_counts,
                    successful_worker_durations=durations, job_count=len(jobs), preflight=preflight,
                    scheduler_interval_overlap_policy=overlap_policy)
    emit(lab, 'scheduler_overview', overview)
    return overview


class MaintenanceEvidence:
    """从同一隔离 owner 维护文件采样，逐通道留存本代的实做证明。"""

    def __init__(self, lab: Path, agent, window_start: float) -> None:
        self.lab = lab
        self.owner = agent.home_paths.owner_id
        identity = owner_identity_from_owner_id(self.owner)
        if self.owner != 'local/main' and self.owner != f'providers/feishu/users/{identity.owner_id}':
            raise ValueError('BENCH_MAINTENANCE_OWNER_INVALID')
        self.owner_parts = ('home', 'owners', *self.owner.split('/'))
        if (agent.home_paths.root != lab / 'home'
                or Path(agent.home_paths.owner_home_dir) != lab.joinpath(*self.owner_parts)):
            raise ValueError('BENCH_MAINTENANCE_OWNER_PATH_MISMATCH')
        self.window_start = window_start
        self.parent_identity = None
        self.epochs = (0, 0, 0)
        self.generation = None
        self.current = False
        self.source_issue = None
        self.read_issue = 'receipt_not_observed'
        self.applied: dict[str, dict] = {}
        self.failed: dict[str, str] = {}
        self.offline_required = False
        self.local_event_cycle = None
        self.local_event_cycle_complete = False

    def observe(self) -> None:
        try:
            leaf = read_bytes_snapshot_beneath(
                self.lab, (*self.owner_parts, 'data', 'maintenance.json'),
                max_bytes=1024 * 1024, require_dir_fd=True,
            )
            if leaf is None:
                self._unverified('receipt_missing')
                return
            if self.parent_identity is not None and leaf.parents != self.parent_identity:
                self._unverified('maintenance_owner_directory_changed', source=True)
                return
            self.parent_identity = leaf.parents
            receipt = json.loads(leaf.content)
            storage = receipt.get('storage_maintenance', {})
            lanes = storage.get('lane_reports', {})
            if not isinstance(lanes, dict):
                raise ValueError('storage_maintenance.lane_reports')
        except (OSError, ValueError, AttributeError) as error:
            self._unverified('maintenance_receipt_unreadable', details={'error_type': type(error).__name__})
            return
        if any(owner.get('owner_id', self.owner) != self.owner for owner in (receipt, storage)):
            self._unverified('maintenance_receipt_owner_mismatch', source=True)
            return
        if (receipt.get('schema_version') != 'owner-maintenance.v1'
                or any(type(row.get('schema_generation')) is not int or row['schema_generation'] != 1
                       for row in (receipt, storage))):
            self._unverified('maintenance_schema_generation_unverified', source=True)
            return
        observed = time.time()
        started = storage.get('pass_started_at')
        attempts = (receipt.get('last_attempt_at'), receipt.get('last_applied_at'), started, leaf.stat.st_mtime)
        if any(type(mark) not in (int, float) or not math.isfinite(mark) or not self.window_start <= mark <= observed
               for mark in attempts):
            self._unverified('maintenance_receipt_outside_window')
            return
        epochs = (receipt.get('retention_decision_epoch'), storage.get('maintenance_epoch'),
                  receipt.get('maintenance_epoch'))
        if any(type(epoch) is not int for epoch in epochs) or not 0 < epochs[0] <= epochs[1] <= epochs[2]:
            self._unverified('maintenance_epoch_unverified', source=True)
            return
        if any(current < prior for current, prior in zip(epochs, self.epochs)):
            self._unverified('maintenance_epoch_regressed', source=True)
            return
        fingerprint = receipt.get('retention_policy_fingerprint')
        generation = (started, epochs[0], fingerprint)
        if self.generation is not None and started < self.generation[0]:
            self._unverified('maintenance_pass_regressed', source=True)
            return
        observe_lanes = self.epochs[1] != epochs[1]
        self.epochs = epochs
        if generation != self.generation:
            self.applied.clear()
            self.local_event_cycle = None
            self.local_event_cycle_complete = False
            self.generation = generation
        if (receipt.get('apply_outcome') != 'applied' or receipt.get('legal_hold')
                or storage.get('deferred_reason') or storage.get('errors')):
            self._unverified('owner_maintenance_not_applied', source=bool(storage.get('errors')),
                             details={'deferred_reason': storage.get('deferred_reason'),
                                      'apply_outcome': receipt.get('apply_outcome'), 'errors': storage.get('errors')})
            return
        self.current = not self.source_issue
        self.read_issue = None
        if observe_lanes and self.current:
            self._record_lanes(lanes, epochs)

    def _unverified(self, issue, *, source=False, details: dict | None = None) -> None:
        self.current = False
        self.read_issue = issue
        if source:
            self.source_issue = issue
        emit(self.lab, 'owner_maintenance_unverified', {'owner': self.owner, 'issue': issue, **(details or {})})

    def _record_lanes(self, lanes, epochs) -> None:
        for lane, fields in APPLIED_STORAGE_FIELDS.items():
            if lane not in lanes:
                continue
            report = lanes[lane]
            if not isinstance(report, dict):
                self.failed[lane] = 'invalid_storage_lane_receipt'
                continue
            counts = {key: report.get(key, 0) for key in fields}
            counter_valid = all(type(count) is int and count >= 0 for count in counts.values())
            deferred = report.get('deferred_reason')
            tolerated = (None, '', 'budget_exhausted')
            if lane == 'local_events':
                skipped = report.get('skipped', {})
                offline = (deferred == 'offline_vacuum_required'
                           and isinstance(skipped, dict) and type(skipped.get('vacuum_deferred')) is int
                           and skipped['vacuum_deferred'] == 1 and type(report.get('freed_bytes')) is int
                           and report['freed_bytes'] == 0)
                self.offline_required |= offline
                tolerated += ('below_threshold',)
                if offline:
                    tolerated += ('offline_vacuum_required',)
                cycle = report.get('cycle_generation')
                if type(cycle) is int and cycle >= 0 and not report.get('errors') and deferred in tolerated:
                    if self.local_event_cycle is not None and cycle < self.local_event_cycle:
                        self.failed[lane] = 'local_event_cycle_regressed'
                    if (report.get('complete') is True and self.local_event_cycle is not None
                            and cycle == self.local_event_cycle + 1):
                        self.local_event_cycle_complete = True
                    self.local_event_cycle = cycle
            emit(self.lab, 'owner_maintenance_lane_slice', dict(owner=self.owner, lane=lane, maintenance_epoch=epochs[1],
                 retention_decision_epoch=epochs[0], pass_started_at=self.generation[0],
                 items=report.get('items'), applied_counts=counts, complete=report.get('complete'),
                 deferred_reason=deferred, errors=report.get('errors'), cycle_generation=report.get('cycle_generation')))
            if report.get('errors') or deferred not in tolerated or not counter_valid:
                self.failed[lane] = deferred or ('storage_lane_errors' if report.get('errors')
                                                 else 'invalid_applied_storage_count')
            elif any(counts.values()):
                self.applied[lane] = dict(maintenance_epoch=epochs[1], counts=counts)

    def report(self) -> dict:
        verified = set(self.applied) - self.failed.keys() if self.current else set()
        physical = 'unverified'
        if self.offline_required:
            physical = 'offline_vacuum_required'
        elif 'local_events' in verified and self.local_event_cycle_complete:
            physical = 'cycle_complete'
        emit(self.lab, 'owner_maintenance', dict(owner=self.owner, current=self.current, maintenance_epoch=self.epochs[1],
             verified_lanes=sorted(verified), unverified_lanes=sorted(EXPECTED_STORAGE_LANES - verified),
             applied_lane_proofs=self.applied, failed_lanes=self.failed, issue=self.source_issue or self.read_issue,
             physical_reclamation=physical))
        return dict(verified_lanes=verified, physical_reclamation=physical)


def _log_fields(body: str) -> dict:
    if body.startswith('{'):
        fields = json.loads(body)
        if not isinstance(fields, dict):
            raise ValueError('invalid_diagnostic_object')
        return fields
    result = {}
    position = 0
    while match := _LOG_FIELD.match(body, position):
        key, value = match.groups()
        if key in {'message', 'detail', 'body', 'prompt', 'response', 'content'}:
            break
        result[key] = value
        position = match.end()
    return result


def _fault_fields(fields: dict) -> dict:
    selected = {}
    for field in ('status', 'outcome', 'error_code', 'reason_code', 'code', 'reason', 'control_state', 'delivery_status'):
        value = fields.get(field)
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_]+', value) and _ERROR_VALUE.search(value.upper()):
            selected[field] = value
    for field in ('status', 'control_state', 'delivery_status'):
        value = fields.get(field)
        if isinstance(value, str) and value.lower() in {'timeout', 'timed_out', 'transport_unknown', 'rejected'}:
            selected[field] = value
    for field in ('error_code', 'error_type'):
        value = fields.get(field)
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', value):
            if value.lower() not in {'none', 'unknown', 'null', 'ok'}:
                selected[field] = value
    for field in ('failed', 'errors', 'failed_action_count', 'isolated_error_count'):
        value = fields.get(field)
        if (type(value) is int and value > 0) or (isinstance(value, list) and value):
            selected[field] = len(value) if isinstance(value, list) else value
    for field in ('http_status', 'status_code'):
        value = fields.get(field)
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            value = int(value)
        if type(value) is int and value != 200:
            selected[field] = value
    return selected


def _log_fault(line: str) -> tuple[str, dict] | None:
    if stop := _GATEWAY_STOP.match(line):
        if stop.groups()[1:] != ('true', '0', '0'):
            return 'gateway_drain_failed', dict(drain_complete=stop[2] == 'true',
                                                 interrupted_model_calls=int(stop[3]),
                                                 surviving_background_sessions=int(stop[4]))
        return None
    if (line == 'Traceback (most recent call last):' or line.startswith(('Exception in thread ', 'Fatal Python error:'))
            or re.match(r'^(?:[\w.]+\.)?[A-Za-z_][\w]*(?:Error|Exception|Interrupt):', line)):
        return 'uncaught_exception', {}
    if _LOG_LEVEL.match(line):
        return 'error_log_level', {}
    if error := _CLIENT_LOG_ERROR.match(line):
        return 'feishu_transport_error', dict(error_type=error[1])
    if access := _HTTP_ACCESS.match(line):
        status = int(access[1])
        return ('http_access_non_200', {'http_status': status}) if status != 200 else None
    if not (match := _LOG_TAG.match(line)):
        return None
    bracket, code, body = match.groups()
    if bracket and not bracket.startswith(('gateway-', 'feishu-')):
        return None
    details = _fault_fields(_log_fields(body))
    if (code and (code in LOG_MARKERS or _ERROR_VALUE.search(code))
            or bracket and bracket.endswith(('-error', '-failed')) or details):
        return code or bracket, details
    return None


def report_operational_audit(lab: Path, exit_facts: dict, *, client_capture_closed: bool) -> dict:
    """从已关闭输出和当前轮结构化回执逐条登记错误，验证停机证明。"""
    counts = Counter()
    coverage_issues = []
    observed = set()
    lifecycle = []
    ready_pid = exit_facts.get('pid')
    files = ('gateway.log', 'client.stderr.log', 'evidence.jsonl')
    ledger = lab / 'operational-errors.jsonl'
    with ledger.open('x', encoding='utf-8') as output:
        for name in files:
            try:
                stream = (lab / name).open(encoding='utf-8')
            except OSError as error:
                coverage_issues.append(f'{name}:unreadable:{type(error).__name__}')
                continue
            with stream:
                try:
                    records = _audit_source(lab, stream, name, observed, lifecycle, coverage_issues, exit_facts)
                    for number, issue, fields in records:
                        counts[issue] += 1
                        output.write(json.dumps(dict(source=name, line=number, issue=issue, **fields)) + '\n')
                except (OSError, UnicodeError) as error:
                    coverage_issues.append(f'{name}:unreadable:{type(error).__name__}')
    if not exit_facts.get('stop_requested') or exit_facts.get('forced') or exit_facts.get('returncode') != 0:
        coverage_issues.append('gateway_process_clean_exit_unverified')
    if lifecycle != [('starting', ready_pid), ('running', ready_pid), ('stopped', ready_pid, 'true', 0, 0)]:
        coverage_issues.append('gateway_lifecycle_or_drain_unverified')
    required = {'gateway_ready', 'gateway_exit', 'tui_status', 'feishu_status', 'feishu_adapter_exit',
                'client_http:tui', 'client_http:feishu', 'client_http:feishu_callback'}
    if not client_capture_closed or not required <= observed:
        coverage_issues.append('client_or_gateway_receipts_incomplete')
    result = dict(verified=not coverage_issues, clean=not counts and not coverage_issues,
                  fault_counts=dict(counts), coverage_issues=coverage_issues, ledger=ledger.name)
    emit(lab, 'operational_audit', result)
    return result


def _audit_source(lab: Path, stream, name: str, observed: set, lifecycle: list, coverage_issues: list, exit_facts: dict):
    for number, raw in enumerate(stream, 1):
        if not raw.endswith('\n'):
            coverage_issues.append(f'{name}:truncated_line:{number}')
            break
        line = raw.rstrip('\r\n')
        try:
            if name == 'evidence.jsonl':
                receipt = json.loads(line)
                event = receipt['event']
                if (event in {'tui_status', 'feishu_status'}
                        or event == 'feishu_adapter_exit' and receipt.get('status') == 'exited'
                        or event == 'gateway_ready' and receipt.get('pid') == exit_facts.get('pid')
                        or event == 'gateway_exit' and all(receipt.get(key) == value for key, value in exit_facts.items())):
                    observed.add(event)
                if (event == 'client_http' and receipt.get('http_status') == 200
                        and receipt.get('client') in {'tui', 'feishu', 'feishu_callback'}):
                    observed.add(f'client_http:{receipt["client"]}')
                fault = _receipt_fault(event, receipt)
            else:
                if timing := re.match(r'^GATEWAY_PREPARE_OPERATION_SLOW op=([^ ]+) elapsed_ms=(\d+)', line):
                    emit(lab, 'gateway_prepare_slow', dict(operation=timing[1], elapsed_ms=int(timing[2])))
                if name == 'gateway.log':
                    if start := _GATEWAY_START.match(line):
                        lifecycle.append((start[1], int(start[2])))
                    if stop := _GATEWAY_STOP.match(line):
                        lifecycle.append(('stopped', int(stop[1]), stop[2], int(stop[3]), int(stop[4])))
                fault = _log_fault(line)
        except (KeyError, ValueError, TypeError) as error:
            coverage_issues.append(f'{name}:unreadable_record:{number}:{type(error).__name__}')
            continue
        if fault:
            yield number, *fault


def _receipt_fault(event: str, receipt: dict) -> tuple[str, dict] | None:
    if event not in {'gateway_startup_probe', 'client_http', 'tui_status', 'feishu_status', 'foreground_probe_error',
                     'foreground_tool', 'feishu_adapter_exit', 'scheduler_terminal', 'owner_maintenance_unverified',
                     'owner_maintenance_lane_slice', 'bench_failure', 'gateway_exit'}:
        return None
    details = _fault_fields(receipt)
    if event == 'scheduler_terminal':
        if receipt.get('status') in {'failed', 'unknown', 'timeout', 'timed_out'}:
            details['status'] = receipt['status']
        elif receipt.get('status') == 'cancelled' and receipt.get('error_code') == 'job_paused':
            # 基准显式暂停的结果仍留在原始回执，漏执行时由逐槽判据阻断。
            details.pop('error_code', None)
    if event == 'feishu_status' and (receipt.get('delivered') is not True or receipt.get('unknown') is True
                                     or receipt.get('callback_code') not in {0, None}):
        details['client_status'] = 'callback_or_delivery_failed'
    if event == 'foreground_tool' and receipt.get('tool_error_code'):
        details['error_code'] = receipt['tool_error_code']
    if event == 'gateway_exit' and (receipt.get('returncode') != 0 or receipt.get('forced')
                                    or receipt.get('stop_requested') is not True):
        details.update(returncode=receipt.get('returncode'), forced=receipt.get('forced'),
                       stop_requested=receipt.get('stop_requested'))
    if receipt.get('ok') is False or details or event in {'bench_failure', 'foreground_probe_error'}:
        return event, details | {key: receipt[key] for key in ('owner', 'request_id', 'run_id', 'client', 'route')
                                 if key in receipt}
    return None
