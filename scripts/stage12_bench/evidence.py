"""用调度器实际终态与宿主日志汇总隔离验收证据。"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from bench_stage12_real import emit

LOG_MARKERS = (
    'SCHEDULER_TICK_HELD', 'GATEWAY_OWNER_RETIRE_SLOW', 'GATEWAY_BACKGROUND_TICK_SLOW',
)


def report_runs(lab: Path, agent, jobs: list[dict], rounds: int, *, preflight: bool) -> dict:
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
        expected_count = 1 if preflight else ((rounds + 1) // 2 if job['seconds'] > 600 else rounds)
        work = sorted((row for row in rows if row['started_at']), key=lambda row: row['started_at'])
        if sum(row['status'] == 'done' for row in work) < expected_count:
            issue_counts['missing_successful_round'] += 1
        for previous, following in zip(work, work[1:]):
            if previous['ended_at'] > following['started_at']:
                issue_counts['single_flight_overlap'] += 1
        for row in rows:
            duration = row['ended_at'] - row['started_at'] if row['started_at'] else None
            claim_delay = row['claimed_at'] - row['scheduled_for'] if row['claimed_at'] else None
            structured = row.get('structured_result')
            metrics = structured.get('output_data') if isinstance(structured, dict) else None
            if row['status'] == 'done' and duration is not None:
                if not isinstance(metrics, dict) or metrics.get('name') != job['name']:
                    issue_counts['missing_worker_receipt'] += 1
                else:
                    elapsed = metrics['finished_at'] - metrics['started_at']
                    durations.append(elapsed)
                    if elapsed < job['seconds'] or min(metrics['rows'], metrics['file_bytes'], metrics['cpu_seconds']) <= 0:
                        issue_counts['insufficient_real_work'] += 1
            if claim_delay is not None and claim_delay > 20:
                issue_counts['claim_delay_over_20_seconds'] += 1
            if row.get('use_llm') or row.get('model_call_count', 0):
                issue_counts['model_path'] += 1
            if row.get('dispatch_admitted') and not row.get('wake_signal_id'):
                issue_counts['admitted_without_wake'] += 1
            outcomes[row['status']] += 1
            emit(lab, 'scheduler_terminal', owner=owner, job_id=job_id, run_id=row['run_id'],
                 status=row['status'], scheduled_for=row['scheduled_for'], started_at=row['started_at'],
                 claim_delay_seconds=claim_delay, elapsed_seconds=duration,
                 error_code=row.get('error_code'), wake_signal_id=row.get('wake_signal_id'),
                 model_call_count=row.get('model_call_count'), worker=metrics)
        for row in active.values():
            if row.get('job_id') == job_id:
                issue_counts['still_active'] += 1
                emit(lab, 'scheduler_unsettled', owner=owner, job_id=job_id, run_id=row.get('run_id'),
                     status=row.get('status'), wake_signal_id=row.get('wake_signal_id'))
    overview = dict(owner=owner, status_counts=outcomes, issue_counts=issue_counts,
                    successful_worker_durations=durations, job_count=len(jobs), preflight=preflight)
    emit(lab, 'scheduler_overview', **overview)
    return overview


def report_maintenance(lab: Path, agent, window_start: float) -> set[str]:
    owner = agent.home_paths.owner_id
    marker = Path(agent.home_paths.owner_home_dir) / 'data/maintenance.json'
    try:
        receipt = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        emit(lab, 'owner_maintenance', owner=owner, current=False, error_type=type(error).__name__)
        return set()
    storage = receipt.get('storage_maintenance', {})
    lanes = set(storage.get('lane_reports', {}))
    fresh = receipt.get('last_attempt_at', 0) >= window_start and receipt.get('apply_outcome') == 'applied'
    emit(lab, 'owner_maintenance', owner=owner, current=fresh, last_attempt_at=receipt.get('last_attempt_at'),
         apply_outcome=receipt.get('apply_outcome'), lane_reports=sorted(lanes))
    return lanes if fresh else set()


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
