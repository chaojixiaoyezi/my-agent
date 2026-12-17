"""跟踪同次 POSIX 启动中宿主能观察到的进程实例。"""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ..common.process_identity import linux_process_exited
from . import process_registry

# 原组长存活期间，两次后代关系采样之间的最短间隔。
_LIVE_SAMPLE_INTERVAL_SECONDS = 0.02
# 进程范围观察的单次限时，复核旧实例时分出其中一半。
_SCOPE_PROBE_SECONDS = 0.01
# 一次启动最多保留的已观测进程实例数。
_MAX_SCOPE_INSTANCE_COUNT = 8192
# 存活采样期间，每次最多复核这么多个已登记实例的退出状态。
_MAX_EXIT_CHECK_COUNT = 64


@dataclass(frozen=True)
class ScopeObservation:
    state: Literal['active', 'unknown', 'closed_empty']
    reason: str


class ProcessLaunchScope:
    """原启动组与本次见过的后代。未观察到的脱组后代不在此证明内。"""

    def __init__(self, process: subprocess.Popen, birth_token: str) -> None:
        self.process = process
        self.generation = (process.pid, birth_token)
        self.platform = sys.platform
        self.capability = f'{self.platform}_pgid_and_observed_descendants'
        self._members: set[tuple[int, str]] = set()
        self._pending: deque[tuple[int, str]] = deque()
        self._unidentified = 0
        self._tracking_failure = ''
        self._group_closed = False
        self._next_sample = 0.0
        self.initial_exit: ScopeObservation | None = None

    def sample_live(self) -> None:
        """只在原组长未回收时沿内核关系读取；部分读取仍可保留逐条核实的实例。"""
        if self.platform != 'darwin':
            return
        now = time.monotonic()
        pid, birth = self.generation
        if not birth or self.process.returncode is not None or now < self._next_sample:
            return
        self._next_sample = now + _LIVE_SAMPLE_INTERVAL_SECONDS
        # 先给旧实例留一段轮转预算，另一段留给本拍的新内核关系。
        self._check_members(now + _SCOPE_PROBE_SECONDS / 2, limit=_MAX_EXIT_CHECK_COUNT)
        try:
            snapshot, _ = process_registry._darwin_process_tree_snapshot(pid, deadline=now + _SCOPE_PROBE_SECONDS)
            current = snapshot.get(pid)
            if not current:
                return
            if not process_registry._birth_token_matches(pid, birth, current):
                self._tracking_failure = 'leader_identity_changed'
                return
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
        for pid in termination.get('unresolved_pids', ()):
            if pid not in known:
                self._retain(pid, '')

    def _retain(self, pid: int, token: str) -> None:
        if pid == self.process.pid:
            return
        # 保留精确内核出生标识。仅有秒级投影的 PID 仍须等到明确消失。
        if '#kb=' in token:
            token = 'kernel:' + token.rsplit('#kb=', 1)[1]
        if not (token.startswith('kernel:') and token.removeprefix('kernel:')
                or token.startswith('proc:') and token.removeprefix('proc:').isdecimal()):
            token = ''
        instance = (pid, token)
        if instance in self._members:
            return
        if len(self._members) >= _MAX_SCOPE_INSTANCE_COUNT:
            self._tracking_failure = 'observed_instance_limit_reached'
            return
        self._members.add(instance)
        self._pending.append(instance)
        if not token:
            self._unidentified += 1

    def _check_members(self, deadline: float, *, limit: int = _MAX_SCOPE_INSTANCE_COUNT) -> None:
        # 每批最多轮转一圈，已确认退出的原实例单调移除。
        for _ in range(min(limit, len(self._pending))):
            if time.monotonic() >= deadline:
                break
            instance = self._pending[0]
            pid, birth = instance
            gone = (process_registry._process_instance_terminated(pid, birth)
                    if birth else _observed_pid_gone(pid))
            if gone:
                self._members.remove(instance)
                self._pending.popleft()
                if not birth:
                    self._unidentified -= 1
            else:
                self._pending.rotate(-1)

    def observe_exit(self, probe_group_gone: Callable[[], bool | None], *,
                     deadline: float | None = None) -> ScopeObservation:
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
        self._check_members(deadline if deadline is not None else time.monotonic() + _SCOPE_PROBE_SECONDS)
        if self._unidentified:
            return ScopeObservation('unknown', 'observed_instance_identity_unavailable')
        if self._members:
            return ScopeObservation('unknown', 'observed_descendants_unsettled')
        return ScopeObservation('closed_empty', 'original_group_and_observed_descendants_gone')


def _observed_pid_gone(pid: int) -> bool:
    """缺出生身份时，只认已观察 PID 的 ESRCH 或 Linux 确证退出。"""
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.ESRCH
    return linux_process_exited(pid)
