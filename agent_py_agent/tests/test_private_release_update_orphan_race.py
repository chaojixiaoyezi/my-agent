"""离线 --update 停服务到切换之间的遗留/竞态后台进程，以及更新成功后自动拉起服务。

只在临时 prefix 与合成 /proc 中运行：信号经替身 pidfd 记录且只改合成样本，裸 PID 信号一律判失败；
服务命令与 systemctl 全部拦截，不启动真实 Gateway/适配器，也不接触本机安装或 ~/.my-agent。
"""
from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.tests.test_private_release import _bundle
from scripts.private_release import installer

LEGACY_BUSY_PREFIX = '请先退出本安装的 TUI 并停止 Gateway 后重试；活动 PID: '
# 合成PID取Linux pid_max(2^22)之上，避免与宿主真实PID（含本进程祖先）相撞。
FAKE_PID = 5_000_000


# LLM: 只推进本例的单调时钟并触发合成进程的到期退出；不真实睡眠。
# 函数用途: 让有界沉降可在毫秒内确定地重放秒级等待。
class FakeClock:
    def __init__(self):
        self.now = 1_000.0
        self.slept = 0.0
        self.on_tick = []

    def monotonic(self):
        return self.now

    def time(self):
        return time.time()

    def time_ns(self):
        # 安装器发布前用墙钟给零时间版本戳定时（360）；与 time() 一样走真实墙钟。
        return time.time_ns()

    def sleep(self, seconds):
        self.now += seconds
        self.slept += seconds
        for callback in list(self.on_tick):
            callback(self.now)


# LLM: 合成样本只写本例临时目录；stat字段位置沿内核格式，exe链接决定存活与出生身份。
# 函数用途: 建立一条可被安装器读取的Linux进程观察样本。
def _proc_entry(root, pid, executable, *, ppid=1, tty=0, argv=(), cwd=None, starttime=None):
    entry = root / str(pid)
    entry.mkdir()
    (entry / 'exe').symlink_to(executable)
    fields = ['S', str(ppid), '0', '0', str(tty), *(['0'] * 14), str(starttime or pid)]
    (entry / 'stat').write_text(f'{pid} (synthetic) ' + ' '.join(fields))
    (entry / 'cmdline').write_bytes(b'\0'.join(arg if isinstance(arg, bytes) else arg.encode() for arg in argv) + b'\0')
    if cwd is not None:
        (entry / 'cwd').symlink_to(cwd)
    return entry


# LLM: 进程退出只删除合成exe链接；stat/cmdline保留以模拟内核僵尸前的残留读口。
# 函数用途: 让合成进程从安装器视角消失。
def _exit(proc, pid):
    (proc / str(pid) / 'exe').unlink(missing_ok=True)


# LLM: 用另一打开文件描述试探非阻塞排它锁；BSD/Linux flock对同进程不同描述同样冲突，不改变安装器自己的锁。
# 函数用途: 判断此刻安装锁是否被持有。
def _install_lock_held(prefix):
    with (prefix / '.install.lock').open('a') as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(probe, fcntl.LOCK_UN)
        return False


# LLM: 仅重定位安装器的/proc读口与pidfd接口；裸os.kill直接失败，任何信号都只落到合成样本。
# 函数用途: 提供带假时钟、pidfd记录与锁观察的隔离进程树。
@pytest.fixture
def race(tmp_path, monkeypatch):
    proc = tmp_path / 'proc'
    proc.mkdir()
    prefix = (tmp_path / 'install').resolve()
    tools = tmp_path / 'bin'
    tools.mkdir()
    shell = tools / 'bash'
    shell.write_text('synthetic shell')

    def mapped_path(value='.'):
        text = str(value)
        return proc if text == '/proc' else proc / text[6:] if text.startswith('/proc/') else Path(value)

    monkeypatch.setattr(installer, 'Path', mapped_path)
    clock = FakeClock()
    monkeypatch.setattr(installer, 'time', clock)
    handles, sent, opened = {}, [], []
    case = SimpleNamespace(proc=proc, prefix=prefix, shell=shell, clock=clock, sent=sent, opened=opened,
                           on_signal=None, tmp=tmp_path)

    def pidfd_open(pid):
        descriptor = os.open(proc / str(pid) / 'exe', os.O_RDONLY)
        handles[descriptor] = pid
        opened.append(pid)
        return descriptor

    def pidfd_send_signal(descriptor, sig):
        pid = handles[descriptor]
        sent.append((pid, sig, prefix.exists() and _install_lock_held(prefix)))
        (case.on_signal or (lambda pid, sig: _exit(proc, pid)))(pid, sig)

    def bare_kill(*args):
        raise AssertionError(f'不能用裸PID发信号: {args}')

    monkeypatch.setattr(installer.os, 'pidfd_open', pidfd_open, raising=False)
    monkeypatch.setattr(installer.signal, 'pidfd_send_signal', pidfd_send_signal, raising=False)
    monkeypatch.setattr(installer.os, 'kill', bare_kill)
    return case


# LLM: 首装走真实install；随后在已装发行内放一个解释器文件，供合成进程exe指向本安装releases。
# 函数用途: 建立已有v1安装与可解析的本安装解释器路径。
def _installed(case):
    installer.install(_bundle(case.tmp / 'v1'), case.prefix)
    python = case.prefix / 'releases/test.1/runtime/bin/python3'
    python.parent.mkdir(parents=True)
    python.write_text('synthetic interpreter')
    return python


def _monitor(case, pid, python, parent):
    # 外部循环启动的是本安装内的脚本。相对参数需要真实 cwd 和文件才能证明归属。
    script = case.prefix / 'tools/monitor.py'
    script.parent.mkdir(exist_ok=True)
    script.touch()
    _proc_entry(case.proc, pid, python, ppid=parent, cwd=case.prefix, argv=['python3', 'tools/monitor.py', '--quiet'])


# LLM: 只替换main在停服务前后的外部依赖；install保持真实，以观察锁内沉降与current切换。
# 函数用途: 以 --update 驱动main，停服务替身在返回前执行race_window（模拟窗口内新出现的进程）。
def _drive_update(case, monkeypatch, race_window, events):
    bundle = _bundle(case.tmp / 'v2', 'test.2')
    monkeypatch.setattr(installer, '__file__', str(bundle / 'installer.py'))
    monkeypatch.setattr(sys, 'argv', ['installer', '--update'])
    monkeypatch.setattr(installer, 'resolve_install_prefix', lambda _requested: case.prefix)
    monkeypatch.setattr(installer, 'skill_link_preflight', lambda _prefix: [])
    monkeypatch.setattr(installer, '_update_service_paths', lambda _prefix: SimpleNamespace(root=case.tmp / 'svc'))
    monkeypatch.setattr(installer, '_supervisor_unit_name', lambda _root: 'my-agent-gw-supervisor.service')
    monkeypatch.setattr(installer, 'plan_supervisor_unit_reconcile', lambda _prefix, unit: {
        'unit': unit, 'unit_path': case.tmp / 'absent.service', 'unit_before': None, 'unit_after': None})
    monkeypatch.setattr(installer, 'apply_supervisor_unit_reconcile', lambda _plan, restore=False: None)
    monkeypatch.setattr(installer, '_linux_bwrap_preflight', lambda _prefix: None)
    monkeypatch.setattr(installer, '_unattended_gateway_notice', lambda *_: None)
    real_verify = installer.verify
    verified = []
    monkeypatch.setattr(installer, 'verify', lambda root: verified.append(Path(root).resolve()) or real_verify(root))

    def update_services(prefix, *, restore=None):
        if restore is None:
            events.append(('stop', None))
            race_window()
            return (True, False, 'all')
        events.append(('restore', restore))
        return restore

    monkeypatch.setattr(installer, 'update_services', update_services)
    return bundle.resolve(), verified


def test_sleeping_owned_wrapper_without_child_is_stopped_through_pidfd(race, capsys):
    case = race
    script = case.prefix / 'data/monitor_loop.sh'
    script.parent.mkdir(parents=True)
    script.write_text('while true; do python3 tools/monitor.py --quiet; sleep 10; done')
    absolute = _proc_entry(case.proc, FAKE_PID + 1, case.shell, ppid=FAKE_PID + 90, argv=['bash', str(script)])
    relative = _proc_entry(case.proc, FAKE_PID + 2, case.shell, argv=['bash', '-e', 'monitor_loop.sh'],
                           cwd=case.prefix / 'data')
    assert absolute.exists() and relative.exists()
    assert installer.active_processes(case.prefix) == []  # 休眠中没有本安装解释器子进程，旧发现路径看不到它们。
    assert installer.cleanup_orphan_background_processes(case.prefix, timeout=0) == []
    assert [(pid, sig) for pid, sig, _ in case.sent] == [(FAKE_PID + 1, signal.SIGTERM), (FAKE_PID + 2, signal.SIGTERM)]
    assert case.opened == [FAKE_PID + 1, FAKE_PID + 2]
    out = capsys.readouterr().out
    assert f'已清理本安装休眠包装脚本：PID {FAKE_PID + 1} PPID {FAKE_PID + 90} (bash {script})' in out


def test_borrowed_python_survives_cleanup_and_settle(race, capsys):
    race.prefix = race.tmp / 'agent_py_agent'
    python = _installed(race)
    outside = race.tmp / 'web server.py'
    outside.touch()
    (race.prefix / 'data/link').symlink_to(outside)
    log = race.prefix / 'data/gateway.log'
    log.touch()
    # 入口后面的都是那个程序自己的数据：读我们的日志、参数里碰巧有我们的名字，都不算我们的进程。
    foreign = [[str(python), str(outside), '长' * 250], [str(python), '-m', 'uvicorn', 'other.app'],
               ['python3', 'data/link'], ['python3', 'data'],
               [str(python), str(outside), '--follow', str(log)], [str(python), str(outside), '--job', 'agent_py_agent_daily'],
               [str(python), '-Im', 'other.report', str(log)], [str(python), '-c', 'import report; report.main()', str(log)]]
    for offset, argv in enumerate(foreign):
        _proc_entry(race.proc, FAKE_PID + offset, python, argv=argv, cwd=race.prefix)
    ours = [['python3', '-m', 'agent_py_agent', 'gateway', 'run'], ['python3', '-Imagent_py_agent', 'adapter', 'run'],
            [str(python), '-I', '-c', 'from agent_py_agent.cli import main; main()']]
    for offset, argv in enumerate(ours, 10):
        _proc_entry(race.proc, FAKE_PID + offset, python, argv=argv)
    (_proc_entry(race.proc, FAKE_PID + 13, python) / 'cmdline').unlink()

    def exit_together(pid, sig):
        _exit(race.proc, pid)
        _exit(race.proc, FAKE_PID)  # 外部程序恰好自行退出。

    race.on_signal = exit_together
    installer.cleanup_orphan_background_processes(race.prefix, timeout=0)
    assert race.opened == [FAKE_PID + i for i in (10, 11, 12, 13)]
    lines = capsys.readouterr().out.splitlines()
    for offset, argv in enumerate(foreign):
        assert (f"没有停 PID {FAKE_PID + offset}：{' '.join(argv)[:200]}。它用着本安装自带的 Python，"
                "但不是 my-agent 的程序；它会继续用旧版目录，方便时请自己重启它。") in lines
    assert installer._settle_update_background(race.prefix) == ([], None)
    assert race.clock.slept == 0 and len(race.sent) == 4


def test_busy_error_only_names_the_terminal_client(race):
    python = _installed(race)
    for i, tty in enumerate((0, 34816)):
        _proc_entry(race.proc, FAKE_PID + i, python, tty=tty, ppid=FAKE_PID if i else 1,
                    argv=[str(python), '-m', 'other.app', 'Z' * (0 if i else 280)])
    with pytest.raises(ValueError, match=f'交互进程再更新：PID {FAKE_PID + 1}'):
        installer.assert_interactive_processes_exited(race.prefix)
    assert str(FAKE_PID) not in str(installer._busy_installation_error(race.prefix, installer.active_processes(race.prefix)))
    with pytest.raises(ValueError) as error:
        installer.install(_bundle(race.tmp / 'new', 'new'), race.prefix, settle_background_on_update=True)
    assert f'活动 PID: [{FAKE_PID + 1}]' in str(error.value) and str(FAKE_PID) not in str(error.value)
    assert race.opened == [] and race.clock.slept == 0
    _exit(race.proc, FAKE_PID + 1)
    assert installer._busy_installation_error(race.prefix, [FAKE_PID + 1]) is None


@pytest.mark.parametrize('wrapper', [False, True])
def test_only_eight_ancestors_can_prove_a_child_belongs(race, wrapper):
    python = _installed(race)
    script = race.prefix / 'run.sh'
    script.touch()
    argv = ['bash', str(script)] if wrapper else ['python3', '-m', 'agent_py_agent']
    _proc_entry(race.proc, FAKE_PID, race.shell if wrapper else python, argv=argv)
    for i in range(1, 10):
        _proc_entry(race.proc, FAKE_PID + i, python if i >= 8 else race.shell, ppid=FAKE_PID + i - 1,
                    argv=['python3'] if i >= 8 else ['bash', '-c', 'other'])
    def finish(pid, sig):
        if pid != FAKE_PID:
            _exit(race.proc, pid)
            _exit(race.proc, FAKE_PID)

    race.on_signal = finish
    installer.cleanup_orphan_background_processes(race.prefix, timeout=0)
    assert set(race.opened) == {FAKE_PID, FAKE_PID + 8}
    assert [pid for pid, _, _ in race.sent] == [FAKE_PID, FAKE_PID + 8]


@pytest.mark.parametrize('already_running', [False, True])
def test_foreign_at_switch_does_not_delay_the_update(race, monkeypatch, capsys, already_running):
    python = _installed(race)
    events = []

    def window():
        _proc_entry(race.proc, FAKE_PID, python, argv=[str(python), '-m', 'uvicorn', 'other.app'])

    if already_running:
        window()
    _drive_update(race, monkeypatch, (lambda: None) if already_running else window, events)
    assert installer.main() == 0 and (race.prefix / 'current').resolve().name == 'test.2'
    assert race.opened == [] and race.clock.slept == 0
    assert capsys.readouterr().out.count(f'没有停 PID {FAKE_PID}：') == 1
    assert [event for event, _ in events] == ['stop', 'restore']


@pytest.mark.parametrize('tty', [0, 42])
def test_process_first_seen_after_initialize(race, monkeypatch, capsys, tty):
    py, initialize = _installed(race), installer.initialize_data
    _drive_update(race, monkeypatch, lambda: None, [])

    def start(*args):
        initialize(*args)
        _proc_entry(race.proc, FAKE_PID, py, tty=tty, argv=[str(py), '-m', 'other.app'])

    monkeypatch.setattr(installer, 'initialize_data', start)
    assert installer.main() == (1 if tty else 0)
    assert (race.prefix / 'current').resolve().name == ('test.1' if tty else 'test.2')
    assert not race.sent and capsys.readouterr().out.count('没有停 PID') == (0 if tty else 1)


def test_cleanup_rechecks_when_a_pid_is_reused_by_a_borrower(race, monkeypatch):
    python = _installed(race)
    entry = _proc_entry(race.proc, FAKE_PID, python, argv=['python3', '-m', 'agent_py_agent'])
    old = installer.inspect_active_processes(race.prefix)
    _exit(race.proc, FAKE_PID)
    entry.rename(race.proc / 'exited')
    _proc_entry(race.proc, FAKE_PID, python, argv=[str(python), '-m', 'other.app'], starttime=99)
    monkeypatch.setattr(installer, 'inspect_active_processes', lambda _: old)
    assert installer.cleanup_orphan_background_processes(race.prefix, timeout=0) == []
    assert not race.opened


@pytest.mark.parametrize('change', ['exec', 'cwd'])
def test_same_python_exec_after_pidfd_open_gets_no_signal(race, monkeypatch, change):
    python = _installed(race)
    for folder in (race.tmp, race.prefix):
        (folder / 'run.py').touch()
    entry = _proc_entry(race.proc, FAKE_PID, python, argv=[str(python), 'run.py'], cwd=race.prefix)
    open_pidfd = installer._open_pidfd

    def change_command(pid):
        fd = open_pidfd(pid)
        if change == 'cwd':
            (entry / 'cwd').unlink()
            (entry / 'cwd').symlink_to(race.tmp)
        else:
            (entry / 'cmdline').write_bytes(b'python3\0-m\0other.app\0')
        return fd

    monkeypatch.setattr(installer, '_open_pidfd', change_command)
    assert installer.cleanup_orphan_background_processes(race.prefix, timeout=0) == []
    assert race.sent == [] and installer._settle_update_background(race.prefix) == ([], None)


@pytest.mark.parametrize('owner', ['local/main', 'providers/feishu/users/worker'])
def test_only_stopped_data_scripts_get_the_restart_notice(race, capsys, owner):
    python = _installed(race)
    data = race.prefix / 'data'
    if owner != 'local/main':
        data.symlink_to(data.rename(race.tmp / 'mounted-data'))
    task = data / 'owners' / owner / 'tasks/night shift'
    task.mkdir(parents=True)
    script, wrapper, outside = task / 'run report.py', task / 'start.sh', race.tmp / 'other.py'
    for path in (script, wrapper, outside):
        path.touch()
    _proc_entry(race.proc, FAKE_PID, race.shell, argv=['bash', '-e', '--', wrapper.name], cwd=task)
    _proc_entry(race.proc, FAKE_PID + 1, python, ppid=FAKE_PID, argv=[str(python), '-B', script.name], cwd=task)
    _proc_entry(race.proc, FAKE_PID + 2, python, argv=[str(python), '-BX', 'utf8', str(script)])
    _proc_entry(race.proc, FAKE_PID + 3, race.shell, argv=['bash', str(wrapper)])
    _proc_entry(race.proc, FAKE_PID + 4, python, argv=['python3', str(outside), str(script)])
    _proc_entry(race.proc, FAKE_PID + 5, python, argv=['python3', '-m', 'agent_py_agent', str(script)])
    _proc_entry(race.proc, FAKE_PID + 6, python, tty=42, argv=['python3', str(script)])
    installer.cleanup_orphan_background_processes(race.prefix, timeout=0)
    # 外面的程序拿我们的脚本当参数（+4），也还是外面的程序。
    assert sorted(race.opened) == [FAKE_PID + offset for offset in (0, 1, 2, 3, 5)]
    notice = '这个不会自己回来，需要的话请重新拉起'
    lines = capsys.readouterr().out.splitlines()
    assert sum(notice in line for line in lines) == 4
    for offset in (0, 1, 2, 3, 5):
        line, = [line for line in lines if f'：PID {FAKE_PID + offset} PPID' in line]
        assert line.endswith(notice) == (offset < 4)


def test_only_exited_tasks_are_reported_when_another_stays_alive(race, capsys):
    py = _installed(race)
    job = race.prefix / 'data/job.py'
    job.touch()
    task = _proc_entry(race.proc, FAKE_PID, py, argv=[str(py), str(job)])
    _proc_entry(race.proc, FAKE_PID + 1, py, argv=['python3', '-m', 'agent_py_agent'])

    def close(pid, sig):
        if pid == FAKE_PID and sig == signal.SIGTERM:
            with (task / 'cmdline').open('ab') as stream:
                stream.write(b'--closing\0')
        elif pid == FAKE_PID:
            _exit(race.proc, pid)

    race.on_signal = close
    with pytest.raises(ValueError, match=str(FAKE_PID + 1)):
        installer.cleanup_orphan_background_processes(race.prefix, timeout=0)
    assert race.sent[-2][:2] == (FAKE_PID, signal.SIGKILL)
    assert capsys.readouterr().out.count('需要的话请重新拉起') == 1


@pytest.mark.parametrize('count', [1, 10])
def test_wait_only_checks_liveness_and_each_ancestor_is_sampled_once(race, monkeypatch, count):
    python, original, reads = _installed(race), Path.open, Counter()

    def track(path, *args, **kwargs):
        if path.name in ('cmdline', 'stat'):
            reads[path] += 1
        return original(path, *args, **kwargs)

    def stop(pid, sig):
        if pid % 2 == 0 or sig == signal.SIGKILL:
            _exit(race.proc, pid)

    workers = [_proc_entry(race.proc, FAKE_PID + i, python, argv=['python3', '-m', 'agent_py_agent'])
               for i in range(2 * count)]
    race.on_signal = stop
    monkeypatch.setattr(Path, 'open', track)
    installer.cleanup_orphan_background_processes(race.prefix)
    assert [reads[path / 'cmdline'] for path in workers] == [3, 4] * count
    parents = [_proc_entry(race.proc, FAKE_PID + i, race.shell, ppid=FAKE_PID + i - 1, argv=['bash', '-c', 'other'])
               for i in range(30, 38)]
    for i in range(count):
        _proc_entry(race.proc, FAKE_PID + 40 + i, python, ppid=FAKE_PID + 37, argv=['python3'])
    reads.clear()
    assert installer._settle_update_background(race.prefix) == ([], None)
    assert [reads[path / 'stat'] for path in parents] == [count] * 8


def test_sleeping_unowned_interactive_or_ancestor_wrappers_are_never_touched(race, monkeypatch):
    case = race
    owned = case.prefix / 'data/monitor_loop.sh'
    owned.parent.mkdir(parents=True)
    owned.write_text('synthetic loop')
    shared = case.tmp / 'other/shared.sh'
    shared.parent.mkdir()
    shared.write_text('synthetic shared job')
    _proc_entry(case.proc, FAKE_PID + 1, case.shell, argv=['bash', str(shared)])
    _proc_entry(case.proc, FAKE_PID + 2, case.shell, argv=['bash', '-c', f'while true; do {owned}; sleep 10; done'],
                cwd=case.prefix)
    _proc_entry(case.proc, FAKE_PID + 3, case.shell, tty=34816, argv=['bash', str(owned)])
    _proc_entry(case.proc, FAKE_PID + 4, case.shell, argv=['bash', 'shared.sh'], cwd=shared.parent)
    _proc_entry(case.proc, FAKE_PID + 5, case.shell, argv=[b'bash', b'\xff\xfe.sh'], cwd=case.prefix)
    # 安装器自身祖先链：父进程由一个无tty、脚本位于prefix内的升级包装器拉起，也绝不能被当作遗留脚本停止。
    _proc_entry(case.proc, os.getppid(), case.shell, ppid=FAKE_PID + 6, argv=['bash', str(case.tmp / 'new.run')])
    _proc_entry(case.proc, FAKE_PID + 6, case.shell, argv=['bash', str(owned)])
    foreign = installer._process_identity

    def identity(pid):
        value = foreign(pid)
        return (value[0] + 1, *value[1:]) if value is not None and pid == FAKE_PID + 7 else value

    _proc_entry(case.proc, FAKE_PID + 7, case.shell, argv=['bash', str(owned)])
    monkeypatch.setattr(installer, '_process_identity', identity)
    assert installer.cleanup_orphan_background_processes(case.prefix, timeout=0) == []
    assert case.sent == [] and case.opened == []


def test_update_transient_child_in_race_window_settles_inside_lock(race, monkeypatch, capsys):
    case = race
    python = _installed(case)
    events = []

    def spawn_transient():
        # 外部周期任务(PPID不在本安装)恰在停服务后拉起一个0.25秒就退出的本安装解释器脚本（短于单轮0.5秒自然等待）。
        _proc_entry(case.proc, FAKE_PID + 90, case.shell, argv=['bash', str(case.tmp / 'cron_loop.sh')])
        _monitor(case, FAKE_PID + 10, python, FAKE_PID + 90)
        exit_at = case.clock.now + 0.25
        held = []

        def tick(now):
            held.append(_install_lock_held(case.prefix))
            if now >= exit_at:
                _exit(case.proc, FAKE_PID + 10)
        case.clock.on_tick.append(tick)
        case.held = held

    bundle, verified = _drive_update(case, monkeypatch, spawn_transient, events)
    assert installer.main() == 0
    assert (case.prefix / 'current').resolve().name == 'test.2'
    assert case.held and all(case.held)  # 等待全程持有.install.lock
    assert 0.25 <= case.clock.slept < installer._UPDATE_SETTLE_WAIT_SECONDS
    assert case.sent == []  # 自然退出，不发任何信号
    assert verified.count(bundle) == 1  # main已全量校验，停服务后不再重复哈希bundle
    assert [event for event, _ in events] == ['stop', 'restore']
    assert isinstance(events[1][1], installer.CompletedUpdateRestore) and tuple(events[1][1]) == (True, False, 'all')
    assert '安装完成：test.2' in capsys.readouterr().out


def test_update_new_owned_wrapper_and_child_in_race_window_are_cleaned_inside_lock(race, monkeypatch, capsys):
    case = race
    python = _installed(case)
    script = case.prefix / 'data/monitor_loop.sh'
    events = []

    def spawn_wrapper():
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text('while true; do python3 tools/monitor.py --quiet; sleep 10; done')
        _proc_entry(case.proc, FAKE_PID + 20, case.shell, argv=['bash', str(script)])
        _monitor(case, FAKE_PID + 21, python, FAKE_PID + 20)

    _drive_update(case, monkeypatch, spawn_wrapper, events)
    assert installer.main() == 0
    assert (case.prefix / 'current').resolve().name == 'test.2'
    # 先停包装脚本再停子进程，全部经pidfd且在安装锁内；TERM即退出，不升级KILL。
    assert case.sent == [(FAKE_PID + 20, signal.SIGTERM, True), (FAKE_PID + 21, signal.SIGTERM, True)]
    assert case.clock.slept == pytest.approx(installer._UPDATE_SETTLE_WAIT_SECONDS)
    assert [event for event, _ in events] == ['stop', 'restore']
    out = capsys.readouterr().out
    assert f'已清理遗留后台进程：PID {FAKE_PID + 21} PPID {FAKE_PID + 20}' in out


def test_direct_install_default_still_fails_immediately_with_legacy_prefix(race):
    case = race
    python = _installed(case)
    _proc_entry(case.proc, FAKE_PID + 90, case.shell, argv=['bash', '/srv/jobs/cron_loop.sh'])
    _monitor(case, FAKE_PID + 30, python, FAKE_PID + 90)
    with pytest.raises(ValueError) as error:
        installer.install(_bundle(case.tmp / 'v2', 'test.2'), case.prefix)
    text = str(error.value)
    assert text.startswith(f'{LEGACY_BUSY_PREFIX}[{FAKE_PID + 30}]；详情: PID {FAKE_PID + 30} PPID {FAKE_PID + 90}')
    assert '父进程: bash /srv/jobs/cron_loop.sh' in text and f'ps -fp {FAKE_PID + 90}' in text
    assert case.clock.slept == 0 and case.sent == []
    assert (case.prefix / 'current').resolve().name == 'test.1'


def test_settle_never_waits_for_or_signals_interactive_process(race):
    case = race
    python = _installed(case)
    _proc_entry(case.proc, FAKE_PID + 40, python, tty=34816, argv=['python3', '-m', 'agent_py_agent'])
    _monitor(case, FAKE_PID + 41, python, 1)
    with pytest.raises(ValueError) as error:
        installer.install(_bundle(case.tmp / 'v2', 'test.2'), case.prefix, settle_background_on_update=True)
    assert str(error.value).startswith(f'{LEGACY_BUSY_PREFIX}[{FAKE_PID + 40}, {FAKE_PID + 41}]')
    assert case.clock.slept == 0 and case.sent == []
    assert (case.prefix / 'current').resolve().name == 'test.1'


def test_update_persistent_unowned_respawning_child_rolls_back_with_actionable_error(race, monkeypatch, capsys):
    case = race
    python = _installed(case)
    parent = FAKE_PID + 90
    loop = case.tmp / 'ops/cron_loop.sh'
    events = []
    children = []

    def spawn(pid):
        _monitor(case, pid, python, parent)
        children.append(pid)

    def respawn(pid, sig):
        # 外部常驻循环：本安装子进程一停就立即再拉起新子进程。
        _exit(case.proc, pid)
        spawn(children[-1] + 1)

    def window():
        loop.parent.mkdir()
        loop.write_text('while true; do python3 tools/monitor.py --quiet; done')
        _proc_entry(case.proc, parent, case.shell, argv=['bash', str(loop)])
        spawn(FAKE_PID + 50)

    case.on_signal = respawn
    _drive_update(case, monkeypatch, window, events)
    assert installer.main() == 1
    err = capsys.readouterr().err
    latest = children[-1]
    assert f'安装失败：{LEGACY_BUSY_PREFIX}[{latest}]；详情: PID {latest} PPID {parent}' in err
    assert f'父进程: bash {loop}' in err and f'ps -fp {parent}' in err and 'cron' in err
    assert parent not in [pid for pid, _, _ in case.sent]
    assert {pid for pid, _, _ in case.sent} == set(children[:-1]) and all(held for _, _, held in case.sent)
    assert case.clock.slept <= 3.0  # 有界：2轮×(0.5秒自然等待+清理两阶段各0.5秒)
    assert (case.prefix / 'current').resolve().name == 'test.1'
    assert [event for event, _ in events] == ['stop', 'restore']
    assert type(events[1][1]) is tuple  # 失败回滚只恢复原状态，不走更新成功的确保启动


# LLM: 真实update_services停启流程只拦截准确启动器与systemctl；HOME隔离到临时目录，systemd回答由用例给定。
# 函数用途: 建立已停服务的已有安装，供--update成功/失败后检查实际发出的启停命令。
@pytest.fixture
def stopped_installation(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'user-home'))
    monkeypatch.setattr(installer, 'active_processes', lambda _: [])
    monkeypatch.setattr(installer.shutil, 'which', lambda _: None)
    prefix = (tmp_path / 'install').resolve()
    installer.install(_bundle(tmp_path / 'v1'), prefix)
    service = installer.workspace_path(prefix) / 'workspace/runtime/services/gateway'
    service.mkdir(parents=True)
    bundle = _bundle(tmp_path / 'v2', 'test.2')
    launcher = str(prefix / 'bin/my-agent-preview')
    case = SimpleNamespace(prefix=prefix, service=service, commands=[], systemctl=[], replies={})
    original_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == 'systemctl':
            case.systemctl.append(command[1:])
            code, out = case.replies.get(command[2], (0, ''))
            return subprocess.CompletedProcess(command, code, stdout=out, stderr='')
        if command[0] != launcher:
            return original_run(command, **kwargs)
        case.commands.append(command[1:])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(installer.subprocess, 'run', run)
    monkeypatch.setattr(installer, 'cleanup_orphan_background_processes', lambda _prefix: [])
    monkeypatch.setattr(installer, '__file__', str(bundle / 'installer.py'))
    monkeypatch.setattr(sys, 'argv', ['installer', '--update'])
    monkeypatch.setattr(installer, 'resolve_install_prefix', lambda _requested: prefix)
    monkeypatch.setattr(installer, 'skill_link_preflight', lambda _prefix: [])
    monkeypatch.setattr(installer, '_linux_bwrap_preflight', lambda _prefix: None)
    monkeypatch.setattr(installer, '_unattended_gateway_notice', lambda *_: None)
    return case


def _configure_feishu(prefix):
    config = prefix / 'data/config/agent_config.yaml'
    config.write_text(config.read_text(encoding='utf-8') + 'feishu_app_id: "cli_synthetic"\n'
                      'feishu_app_secret: "synthetic-secret"\n', encoding='utf-8')


def test_update_success_starts_stopped_gateway_and_configured_feishu_daemon(stopped_installation, capsys):
    case = stopped_installation
    _configure_feishu(case.prefix)
    assert installer.main() == 0
    assert (case.prefix / 'current').resolve().name == 'test.2'
    assert case.commands == [
        ['gateway', 'stop', '--timeout', '3', '--kill'],
        ['gateway', 'start', '--ready-timeout', '1200'],
        ['adapter', 'start', '--daemon', '--channel', 'feishu']]
    assert not (case.service / 'maintenance_lock.json').exists()
    out = capsys.readouterr().out
    assert '离线更新完成，已在后台启动：Gateway、feishu 通道适配器（--daemon）' in out
    assert out.index('下面会显示进度') < out.index('离线更新步骤：gateway start')


def test_update_success_without_feishu_starts_gateway_only(stopped_installation, capsys):
    case = stopped_installation
    assert installer.main() == 0
    assert case.commands == [['gateway', 'stop', '--timeout', '3', '--kill'],
                             ['gateway', 'start', '--ready-timeout', '1200']]
    assert '离线更新完成，已在后台启动：Gateway\n' in capsys.readouterr().out


def test_update_failure_rollback_does_not_start_previously_stopped_services(stopped_installation, monkeypatch, capsys):
    case = stopped_installation
    _configure_feishu(case.prefix)

    def fail(*args, **kwargs):
        raise ValueError('synthetic switch failure')

    monkeypatch.setattr(installer, 'initialize_data', fail)
    assert installer.main() == 1
    assert 'synthetic switch failure' in capsys.readouterr().err
    assert case.commands == [['gateway', 'stop', '--timeout', '3', '--kill']]
    assert (case.prefix / 'current').resolve().name == 'test.1'
    assert not (case.service / 'maintenance_lock.json').exists()


@pytest.mark.parametrize('owned', [True, False])
def test_update_success_starts_enabled_supervisor_unit_only_for_this_prefix(stopped_installation, monkeypatch, tmp_path, owned):
    case = stopped_installation
    monkeypatch.setattr(installer.shutil, 'which', lambda name: '/usr/bin/systemctl' if name == 'systemctl' else None)
    case.replies.update({'is-active': (3, 'inactive\n'), 'is-enabled': (0, 'enabled\n'), 'show': (0, '\n')})
    target = case.prefix if owned else tmp_path / 'other-install'
    unit = tmp_path / 'user-home/.config/systemd/user/my-agent-gw-supervisor.service'
    unit.parent.mkdir(parents=True)
    unit.write_text(f'[Service]\nExecStart=:{target}/bin/my-agent gateway supervisor\n[Install]\nWantedBy=default.target\n')
    assert installer.main() == 0
    assert case.commands[-1] == ['gateway', 'start', '--ready-timeout', '1200']
    started = [command for command in case.systemctl if command[1] == 'start']
    assert started == ([['--user', 'start', 'my-agent-gw-supervisor.service']] if owned else [])


def test_legacy_restore_tuple_keeps_original_scope(stopped_installation):
    case = stopped_installation
    _configure_feishu(case.prefix)
    (case.service / 'maintenance_lock.json').write_text('{}')
    assert installer.update_services(case.prefix, restore=(False, False, 'all')) == (False, False, 'all')
    assert case.commands == [] and not (case.service / 'maintenance_lock.json').exists()
