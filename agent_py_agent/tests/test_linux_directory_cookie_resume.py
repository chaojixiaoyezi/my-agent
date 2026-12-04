"""Linux 活动请求索引使用同一目录流，并在写事务提交后才确认页。"""

import json
import subprocess
import sys
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import request_active_index as active
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux 活动目录流")


def _spool(root, count):
    paths = gateway_paths_from_root(root)
    paths.inbox.mkdir(parents=True)
    paths.processing.mkdir()
    expected = {f"request-{index:04}.json" for index in range(count)}
    for name in sorted(expected):
        (paths.inbox / name).write_text(json.dumps({"id": name, "user_id": "cursor-owner"}))
    return paths, expected


def _members(inbox):
    with active.private_projection_connection(active._database(inbox), read_only=True) as db:
        return {name for name, in db.execute("SELECT name FROM active_members")}


@pytest.mark.parametrize("count", [0, 220])
def test_linux_active_scan_completes_after_transaction_rollback(tmp_path, monkeypatch, count):
    paths, expected = _spool(tmp_path / "spool", count)
    projection = active.private_projection_connection
    injected = False

    @contextmanager
    def fail_once(*args, **kwargs):
        nonlocal injected
        with projection(*args, **kwargs) as db:
            yield db
            if not kwargs.get("read_only") and not injected:
                coverage = db.execute("SELECT complete FROM active_coverage").fetchone()
                member = db.execute("SELECT 1 FROM active_members LIMIT 1").fetchone()
                if (coverage is not None and coverage[0]) or member is not None:
                    injected = True
                    raise BlockingIOError("fixture: roll back actual adoption transaction")

    monkeypatch.setattr(active, "private_projection_connection", fail_once)
    with active._linux_active_scan(paths.inbox) as scan:
        with pytest.raises(BlockingIOError, match="roll back actual"):
            for _ in range(8):
                try:
                    active._reconcile_active_slice(paths.inbox, wait=True, scan=scan)
                except active._LinuxScanSourceChanged:
                    continue
                pytest.fail("未触发实际写事务回滚")
            pytest.fail("目录流反复返回不一致的文件身份")
        assert scan.pages
        assert _members(paths.inbox) == set()
        for _ in range(8):
            if not active._reconcile_active_slice(paths.inbox, wait=True, scan=scan):
                break
        else:
            pytest.fail("Linux 活动目录流未到达 EOF")
        assert not scan.pages
        assert scan.entries is None
    assert _members(paths.inbox) == expected
    state = active._pass_state(active._database(paths.inbox))
    assert state.covered == state.generation and state.done


def test_linux_active_restart_from_committed_prefix(tmp_path):
    paths, expected = _spool(tmp_path / "spool", 220)
    with active._linux_active_scan(paths.inbox) as scan:
        assert active._reconcile_active_slice(paths.inbox, wait=True, scan=scan)
        assert 0 < len(_members(paths.inbox)) < len(expected)
    script = """
import sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts import request_active_index as active

inbox = Path(sys.argv[1])
with active._linux_active_scan(inbox) as scan:
    for _ in range(8):
        if not active._reconcile_active_slice(inbox, wait=True, scan=scan):
            break
    else:
        raise AssertionError("restarted scan did not reach EOF")
assert active._pass_state(active._database(inbox)).covered
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(paths.inbox)], check=True, timeout=15)
    assert _members(paths.inbox) == expected


def test_linux_active_scan_restarts_after_directory_replacement(tmp_path):
    paths, expected = _spool(tmp_path / "spool", 220)
    with active._linux_active_scan(paths.inbox) as scan:
        assert active._reconcile_active_slice(paths.inbox, wait=True, scan=scan)
        prefix = _members(paths.inbox)
        assert 0 < len(prefix) < len(expected)
        paths.inbox.rename(paths.inbox.with_name("previous-pending"))
        paths.inbox.mkdir()
        replacement = {f"replacement-{index:04}.json" for index in range(220)}
        for name in sorted(replacement):
            (paths.inbox / name).write_text(json.dumps({"id": name, "user_id": "cursor-owner"}))
        for _ in range(8):
            if not active._reconcile_active_slice(paths.inbox, wait=True, scan=scan):
                break
        else:
            pytest.fail("活动目录替换后未重新建立覆盖")
    assert _members(paths.inbox) == prefix | replacement
    state = active._pass_state(active._database(paths.inbox))
    assert state.covered == state.generation and state.done


def test_linux_active_lane_reopens_before_first_page_on_identity_mismatch(tmp_path, monkeypatch):
    paths, expected = _spool(tmp_path / "spool", 220)
    original = active.open_directory_beneath
    wrong_open = False

    def open_with_mismatch(root, relative_parts, **kwargs):
        nonlocal wrong_open
        if not wrong_open:
            wrong_open = True
            # 返回真实的其他目录描述符，验证首次打开后只能在身份相符时读取。
            return original(root, ("processing",), **kwargs)
        return original(root, relative_parts, **kwargs)

    monkeypatch.setattr(active, "open_directory_beneath", open_with_mismatch)
    active._run_lane(paths.inbox)
    assert wrong_open
    assert _members(paths.inbox) == expected
    state = active._pass_state(active._database(paths.inbox))
    assert state.covered == state.generation and state.done
