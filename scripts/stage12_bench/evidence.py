"""用调度器实际终态与宿主日志汇总隔离验收证据。"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from pathlib import Path

from bench_stage12_real import emit

from agent_py_agent.agent.scheduler.schedule import monitor_dispatch_after

LOG_MARKERS = (
    'SCHEDULER_TICK_HELD', 'GATEWAY_OWNER_RETIRE_SLOW', 'GATEWAY_BACKGROUND_TICK_SLOW',
)
MAX_CLAIM_DELAY_SECONDS = 20
# 两侧都须实际处理与本轮大库对应的维护通道。
EXPECTED_STORAGE_LANES = frozenset({'runtime_history', 'local_events', 'conversation_messages',
                                    'session_task_payloads', 'subagents'})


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
            emit(lab, 'scheduler_overlap_watermark', **proof)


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
        emit(lab, 'scheduler_due_slot', owner=owner, job_id=job_id, scheduled_for=slot,
             expected=disposition, issue=slot_issue, run_ids=[row['run_id'] for row in matches],
             overlapping_run_id=prior['run_id'] if overlaps else None)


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
                    if elapsed < job['seconds'] or min(metrics['rows'], metrics['file_bytes'], metrics['cpu_seconds']) <= 0:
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
                            emit(lab, 'worker_family_observation_missing', owner=owner, job_id=job_id,
                                 run_id=row['run_id'], field=field, families=missing)
            if post_slot_delay is not None and post_slot_delay > MAX_CLAIM_DELAY_SECONDS:
                issue_counts['claim_delay_over_20_seconds'] += 1
            if row.get('use_llm') or row.get('model_call_count', 0):
                issue_counts['model_path'] += 1
            if row.get('dispatch_admitted') and not row.get('wake_signal_id'):
                issue_counts['admitted_without_wake'] += 1
            outcomes[row['status']] += 1
            emit(lab, 'scheduler_terminal', owner=owner, job_id=job_id, run_id=row['run_id'],
                 status=row['status'], scheduled_for=row['scheduled_for'], started_at=row['started_at'],
                 reservation_delay_seconds=row['created_at'] - row['scheduled_for'],
                 dispatch_eligible_at=dispatch_eligible, claim_delay_seconds=claim_delay,
                 claim_after_eligible_seconds=post_slot_delay,
                 waited_for_previous_run=waiting_for_prior, elapsed_seconds=duration,
                 error_code=row.get('error_code'), wake_signal_id=row.get('wake_signal_id'),
                 model_call_count=row.get('model_call_count'), worker=metrics)
        for row in active.values():
            if row.get('job_id') == job_id:
                issue_counts['still_active'] += 1
                emit(lab, 'scheduler_unsettled', owner=owner, job_id=job_id, run_id=row.get('run_id'),
                     status=row.get('status'), wake_signal_id=row.get('wake_signal_id'))
    overview = dict(owner=owner, status_counts=outcomes, issue_counts=issue_counts,
                    successful_worker_durations=durations, job_count=len(jobs), preflight=preflight,
                    scheduler_interval_overlap_policy=overlap_policy)
    emit(lab, 'scheduler_overview', **overview)
    return overview


def report_maintenance(lab: Path, agent, window_start: float) -> set[str]:
    owner = agent.home_paths.owner_id
    marker = Path(agent.home_paths.owner_home_dir) / 'data/maintenance.json'
    try:
        receipt = json.loads(marker.read_text(encoding='utf-8'))
        storage = receipt.get('storage_maintenance', {})
        lanes = storage.get('lane_reports', {})
        if not isinstance(lanes, dict):
            raise ValueError('storage_maintenance.lane_reports')
    except (OSError, ValueError, AttributeError) as error:
        emit(lab, 'owner_maintenance', owner=owner, current=False, error_type=type(error).__name__)
        return set()
    epochs = (receipt.get('retention_decision_epoch'), storage.get('maintenance_epoch'), receipt.get('maintenance_epoch'))
    attempts = (receipt.get('last_attempt_at'), receipt.get('last_applied_at'))
    fresh = (receipt.get('schema_version') == 'owner-maintenance.v1'
             and all(type(attempt) in (int, float) and attempt >= window_start for attempt in attempts)
             and receipt.get('apply_outcome') == 'applied'
             and not storage.get('deferred_reason') and not storage.get('errors')
             and all(type(epoch) is int for epoch in epochs) and 0 < epochs[0] <= epochs[1] <= epochs[2])
    verified = set()
    expected = {}
    for lane in sorted(EXPECTED_STORAGE_LANES):
        report = lanes.get(lane, {})
        if not isinstance(report, dict):
            expected[lane] = dict(present=True, error='invalid_storage_lane_receipt')
            continue
        items = report.get('items')
        deferred = report.get('deferred_reason')
        errors = report.get('errors', [])
        expected[lane] = dict(present=lane in lanes, items=items, deferred_reason=deferred, errors=errors)
        if fresh and type(items) is int and items > 0 and not deferred and not errors:
            verified.add(lane)
    emit(lab, 'owner_maintenance', owner=owner, current=fresh, last_attempt_at=receipt.get('last_attempt_at'),
         apply_outcome=receipt.get('apply_outcome'), lane_reports=sorted(lanes),
         expected_lane_reports=expected, verified_lanes=sorted(verified),
         unverified_lanes=sorted(EXPECTED_STORAGE_LANES - verified))
    return verified


def report_gateway_log(lab: Path) -> dict[str, int]:
    counts = dict.fromkeys(LOG_MARKERS, 0)
    prepare = re.compile(r'GATEWAY_PREPARE_OPERATION_SLOW op=([^ ]+) elapsed_ms=(\d+)')
    with (lab / 'gateway.log').open(encoding='utf-8', errors='replace') as log:
        for line in log:
            for marker in LOG_MARKERS:
                counts[marker] += marker in line
            if timing := prepare.search(line):
                emit(lab, 'gateway_prepare_slow', operation=timing[1], elapsed_ms=int(timing[2]))
    emit(lab, 'gateway_health_log_counts', counts=counts)
    return counts
