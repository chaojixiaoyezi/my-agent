"""跟踪同次 POSIX 启动中宿主能观察到的进程实例。"""
from __future__ import annotations

import subprocess
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from . import process_registry

_LIVE_SAMPLE_INTERVAL = 0.02
_SCOPE_PROBE_SECONDS = 0.01
_MAX_SCOPE_INSTANCES = 8192
_MAX_EXIT_CHECKS = 64


@dataclass(frozen=True)
class ScopeObservation:
    state: Literal['active', 'unknown', 'closed_empty']
    reason: str


class ProcessLaunchScope:
    """Darwin 原组与实时见过的后代。这个范围不能为未曾观察到的后代作证。"""

    capability = 'darwin_pgid_and_observed_descendants'

    def __init__(self, process: subprocess.Popen, birth_token: str) -> None:
        self.process = process
        self.generation = (process.pid, birth_token)
        self._members: set[tuple[int, str]] = set()
        self._pending: deque[tuple[int, str]] = deque()
        self._tracking_failure = ''
        self._group_closed = False
        self._next_sample = 0.0
        self.initial_exit: ScopeObservation | None = None

    def sample_live(self) -> None:
        """只在原组长未回收时沿内核关系读取；部分读取仍可保留逐条核实的实例。"""
        now = time.monotonic()
        pid, birth = self.generation
        if not birth or self.process.returncode is not None or now < self._next_sample:
            return
        self._next_sample = now + _LIVE_SAMPLE_INTERVAL
        try:
            snapshot, _ = process_registry._darwin_process_tree_snapshot(pid, deadline=now + _SCOPE_PROBE_SECONDS)
            current = snapshot.get(pid)
            if not current:
                return
            if not process_registry._birth_token_matches(pid, birth, current):
                self._tracking_failure = 'leader_identity_changed'
                return
            if len(self._members) + len(snapshot) > _MAX_SCOPE_INSTANCES:
                self._check_members(now + _SCOPE_PROBE_SECONDS)
            for member, token in snapshot.items():
                self._retain(member, token)
        except (OSError, ValueError, subprocess.SubprocessError):
            # 瞬时失读不替换已知成员或原组长身份。
            return

    def retain_termination(self, termination: dict) -> None:
        if termination.get('method') == 'identity_changed':
            self._tracking_failure = 'leader_identity_changed'
            return
        instances = termination.get('unresolved_instances', ())
        for row in instances:
            self._retain(row['pid'], row['birth_token'])
        # 终止回执明确知道某成员存在，却没有可核对的出生身份。
        known = {row['pid'] for row in instances}
        if any(pid != self.process.pid and pid not in known for pid in termination.get('unresolved_pids', ())):
            self._tracking_failure = 'observed_instance_identity_unavailable'

    def _retain(self, pid: int, token: str) -> None:
        if pid == self.process.pid:
            return
        # 与原生 libproc 快照使用同一微秒身份，拒绝仅有 ps 秒级投影的目标。
        if '#kb=' in token:
            token = 'kernel:' + token.rsplit('#kb=', 1)[1]
        if not token.startswith('kernel:') or not token.removeprefix('kernel:'):
            self._tracking_failure = 'observed_instance_identity_unavailable'
            return
        instance = (pid, token)
        if instance in self._members:
            return
        if len(self._members) >= _MAX_SCOPE_INSTANCES:
            self._tracking_failure = 'observed_instance_limit_reached'
            return
        self._members.add(instance)
        self._pending.append(instance)

    def _check_members(self, deadline: float) -> None:
        # 每拍按游标检查有限成员；已退出的原实例单调移除，晚到同号 PID 不会被重新绑定。
        for _ in range(min(_MAX_EXIT_CHECKS, len(self._pending))):
            if time.monotonic() >= deadline:
                break
            pid, birth = self._pending[0]
            if process_registry._process_instance_terminated(pid, birth):
                self._members.remove((pid, birth))
                self._pending.popleft()
            else:
                self._pending.rotate(-1)

    def observe_exit(self, probe_group_gone: Callable[[], bool | None]) -> ScopeObservation:
        """只观察原 Popen、原组和已登记实例，不重新枚举其它进程树。"""
        if not self.generation[1]:
            return ScopeObservation('unknown', 'leader_identity_unavailable')
        if self._tracking_failure:
            return ScopeObservation('unknown', self._tracking_failure)
        if self.process.returncode is None:
            return ScopeObservation('active', 'leader_not_reaped')
        if not self._group_closed:
            try:
                group_gone = probe_group_gone()
            except OSError:
                group_gone = None
            if group_gone is None:
                return ScopeObservation('unknown', 'original_group_unreadable')
            if group_gone is False:
                return ScopeObservation('active', 'original_group_visible')
            # 原组消失后，同一个数字组号即使复用也不能覆盖本代证据。
            self._group_closed = True
        self._check_members(time.monotonic() + _SCOPE_PROBE_SECONDS)
        if self._members:
            return ScopeObservation('unknown', 'observed_descendants_unsettled')
        return ScopeObservation('closed_empty', 'original_group_and_observed_descendants_gone')
