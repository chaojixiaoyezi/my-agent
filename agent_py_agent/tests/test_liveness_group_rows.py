"""只注入一轮进程表和原有回收接口的替身，不创建或操作真实子进程。"""
from __future__ import annotations

import errno
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from agent_py_agent.agent.agent_core.orchestration import git_progress_adapter as git


def _stat(pid, state="X", *, threads=1, group=100, session=100):
    # comm 内含右括号和非 ASCII；第 20 列为仍在该线程组的线程数。
    fields = [state, 1, group, session, 0, -1, *([0] * 9), 20, -2, threads, 0, 456]
    return f"{pid} (g) it".encode() + b"\xff) " + " ".join(map(str, fields)).encode() + b"\n"


class TestGitGroupObservation(TestCase):
    def setUp(self):
        self.rows = {100: _stat(100, "Z"), 101: _stat(101)}
        self.clock = SimpleNamespace(monotonic=Mock(return_value=0), sleep=self.advance)
        self.system = SimpleNamespace(
            O_RDONLY=0, path=SimpleNamespace(join=lambda root, name, leaf: int(name)),
            scandir=Mock(side_effect=lambda root: nullcontext([SimpleNamespace(name=str(i)) for i in self.rows])),
            open=Mock(side_effect=lambda pid, flags: pid), read=Mock(side_effect=self.read),
            close=Mock(), killpg=Mock(side_effect=ProcessLookupError(errno.ESRCH, "absent")),
        )
        self.reap = Mock(return_value=True)
        self.signal = Mock(return_value=True)
        changes = patch.multiple(
            git, _HAS_PROC=True, _HAS_WAITID=True, sys=SimpleNamespace(platform="linux"),
            os=self.system, time=self.clock, _signal_pinned=self.signal, _reap=self.reap,
            _wait_root_exit_unreaped=Mock(return_value=git._EXITED_UNREAPED),
        )
        changes.start()
        self.addCleanup(changes.stop)

    def advance(self, seconds):
        self.clock.monotonic.return_value += seconds

    def read(self, pid, size):
        row = self.rows[pid]
        if isinstance(row, OSError):
            raise row
        return row[:size]

    def scan(self, root=100):
        return git._linux_group_has_live_members(100, root, 1, "fixture")

    def settle(self):
        return git._settle(SimpleNamespace(pid=100), 100, 3, False)

    def test_exited_group_needs_no_destructive_signal(self):
        self.rows.update({102: _stat(102, "Z"), 103: _stat(103, "R", group=103, session=103)})
        self.assertEqual(self.settle(), "clean")
        self.signal.assert_not_called()
        self.reap.assert_called_once()
        self.system.killpg.assert_called_once_with(100, 0)
        self.system.scandir.assert_called_once()
        self.assertEqual(self.system.close.call_args_list, [call(101), call(102), call(103)])

    def test_exited_member_and_esrch(self):
        self.rows.update({101: _stat(101, threads=0), 102: ProcessLookupError(errno.ESRCH, "gone")})
        self.assertIs(self.scan(), False)

    def test_live_and_unverified_members_still_block(self):
        for row in (_stat(102, "R"), _stat(102, threads=2), _stat(102, session=7),
                    _stat(102)[:25], _stat(200)):
            with self.subTest(row=row):
                self.rows[102] = row
                self.assertIs(self.scan(), True)

    def test_partial_listing_never_confirms_exit(self):
        for row in (PermissionError(), FileNotFoundError(errno.ENOENT, "hidden"),
                    b"truncated", _stat(102, "Z", threads=3), _stat(102, "Z", session=7)):
            with self.subTest(row=row):
                self.rows[102] = row
                self.assertIsNone(self.scan())

    def test_entry_limit_and_deadline(self):
        self.rows[102] = _stat(102, "Z")
        with patch.object(git, "_MAX_PROC_SCAN_ENTRIES", 2):
            self.assertIsNone(self.scan())
        self.system.close.side_effect = lambda pid: self.advance(1)
        self.assertIsNone(self.scan())

    def test_unpinned_scope_cannot_exclude_x(self):
        self.assertIs(self.scan(root=99), True)
        with patch.object(git, "_HAS_WAITID", False):
            self.assertIs(self.scan(), True)
        with patch.object(git.sys, "platform", "darwin"):
            self.assertIs(self.scan(), True)
        del self.rows[100]
        self.assertIsNone(self.scan())

    def test_legacy_z_does_not_add_a_signal(self):
        self.rows[101] = b"101 (git) Z 1 100 100 0 -1 0"
        self.assertEqual(self.settle(), "clean")
        self.signal.assert_not_called()

    def test_identity_loss_does_not_scan(self):
        git._wait_root_exit_unreaped.return_value = git._IDENTITY_LOST
        self.assertEqual(self.settle(), "unconfirmed")
        self.system.scandir.assert_not_called()
        self.signal.assert_not_called()

    def test_visible_after_reap_still_needs_its_own_proof(self):
        self.system.killpg.side_effect = None
        self.assertEqual(self.settle(), "unconfirmed")
        self.system.scandir.assert_called_once()
        self.signal.assert_not_called()
        self.assertTrue(all(probe == call(100, 0) for probe in self.system.killpg.call_args_list))
