"""公司通讯录在真实进程里的表现：两个进程只读一遍、读到一半被杀不丢旧的、两万人的公司读得完也省内存。"""
from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.tests._feishu_company import employee, fake_company

ROOT = Path(__file__).resolve().parents[2]
SMALL = {f'od-{index}': (f'部门{index}', '0') for index in range(30)}
# 子进程自己打开通讯录、自己连飞书替身；先报到，然后每个名字输出一行 JSON。
# peak_mb 是从报到起多占的内存峰值，只有 Linux 能把峰值清零重算。
ASK = '''
import json, re, sys, time
from pathlib import Path
from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.feishu_directory import find_by_name
from agent_py_agent.tests._feishu_company import asking_agent

base, home, *names = sys.argv[1:]
feishu._FEIHSU_API_BASE = base
agent = asking_agent(Path(home))
process = Path('/proc/self')

def memory(field):
    return int(re.search(field + r':\\s+(\\d+)', (process / 'status').read_text())[1]) / 1024 if process.exists() else 0

if process.exists():
    (process / 'clear_refs').write_text('5')
before = memory('VmRSS')
print('ready', flush=True)
for name in names:
    started = time.perf_counter()
    lookup = find_by_name(agent, name)
    while lookup.status == 'syncing':
        time.sleep(0.05)
        lookup = find_by_name(agent, name)
    print(json.dumps({'status': lookup.status, 'labels': [one.label for one in lookup.people], 'reason': lookup.reason,
                      'ms': (time.perf_counter() - started) * 1000, 'peak_mb': memory('VmHWM') - before}), flush=True)
'''


def _ask(service, home, *names):
    process = subprocess.Popen([sys.executable, '-c', ASK, service.base, str(home), *names], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == 'ready\n'
    return process


def _answers(process):
    output, _ = process.communicate(timeout=300)
    assert process.returncode == 0
    return [json.loads(line) for line in output.splitlines()]


def _files(home):
    return sorted(path.suffix for path in (home / 'data' / 'feishu-directory').iterdir())


@pytest.fixture
def company(monkeypatch):
    with fake_company(monkeypatch, SMALL, [employee(f'p{index}', f'员工{index}号', f'od-{index % 30}') for index in range(200)]) as service:
        yield service


def test_two_processes_read_the_company_once(tmp_path, company):
    # 先开始的那个停在半路，直到另一个也在找人。
    release = threading.Event()
    company.script['children'] = [lambda call: release.wait(60) and company._usual(call)]
    processes = [_ask(company, tmp_path, name) for name in ('员工7号', '员工8号')]
    time.sleep(1)
    release.set()
    assert [[answer['labels'] for answer in _answers(process)] for process in processes] == [[['员工7号']], [['员工8号']]]
    assert len(company.of('find_by_department')) == 1 + len(SMALL) and len(company.of('children')) == 1
    assert _files(tmp_path) == ['.lock', '.sqlite3']


def test_a_killed_process_leaves_the_old_directory_and_the_next_one_reads_it_again(tmp_path, company):
    assert _answers(_ask(company, tmp_path, '员工7号'))[0]['status'] == 'found'
    (file,) = (tmp_path / 'data' / 'feishu-directory').glob('*.sqlite3')
    before = file.read_bytes()

    # 换成要重新读的情形，读到一半杀掉：没有收尾的机会。
    file.rename(tmp_path / 'kept')
    reached, release = threading.Event(), threading.Event()
    company.script['find_by_department'] = [company._usual] * 10 + [lambda call: reached.set() or release.wait(60) and None] * 5
    process = _ask(company, tmp_path, '员工7号')
    assert reached.wait(60)
    (tmp_path / 'kept').rename(file)
    process.send_signal(signal.SIGKILL)
    process.communicate(timeout=60)
    release.set()
    assert _files(tmp_path) == ['.building', '.lock', '.sqlite3'] and file.read_bytes() == before
    company.script.clear()
    # 被杀的进程可能还有请求排在后面才到，总次数说明不了问题；真去重读，新进程得先登录一次。
    logins = len(company.of('auth'))
    assert _answers(_ask(company, tmp_path, '员工7号'))[0]['status'] == 'found' and len(company.of('auth')) == logins

    # 真要重读时，留下的半份不碍事，读完也不再留着。
    file.unlink()
    assert _answers(_ask(company, tmp_path, '员工7号'))[0]['labels'] == ['员工7号']
    assert _files(tmp_path) == ['.lock', '.sqlite3']


def test_twenty_thousand_people_in_fifteen_hundred_departments(tmp_path, monkeypatch):
    departments = {f'od-{index:04d}': (f'部门{index}', '0' if index < 20 else f'od-{index % 20:04d}' if index < 300 else f'od-{20 + index % 280:04d}')
                   for index in range(1500)}
    staff = [employee(f'p{index:05d}', f'员工{index}号', f'od-{index % 1500:04d}', en_name=f'Staff {index}') for index in range(20000)]
    staff.append(employee('leaf', '叶文', 'od-0042', 'od-0043', nickname='大叶子'))
    with fake_company(monkeypatch, departments, staff) as service:
        started = time.monotonic()
        answers = _answers(_ask(service, tmp_path, '大叶子', *['员工777号'] * 20, *['大叶紫'] * 20))
        calls = len(service.calls) - len(service.of('auth'))
    first, known, unknown = answers[0], answers[1:21], answers[21:]
    (file,) = (tmp_path / 'data' / 'feishu-directory').glob('*.sqlite3')
    print(f'calls={calls} first_lookup_s={first["ms"] / 1000:.1f} process_s={time.monotonic() - started:.1f} '
          f'peak_mb={first["peak_mb"]:.1f} file_mb={file.stat().st_size / 1e6:.1f} '
          f'known_ms={min(one["ms"] for one in known):.2f} unknown_ms={min(one["ms"] for one in unknown):.2f}')
    assert first['labels'] == ['叶文'] and all(one['labels'] == ['员工777号'] for one in known)
    assert all(one['status'] == 'none' and '大叶子' in one['reason'] for one in unknown)
    # 根部门的成员 1 次、部门列表 30 页、每个部门的成员 1 次。
    assert calls == 1 + 30 + 1500
    assert min(one['ms'] for one in known) < 5 and min(one['ms'] for one in unknown) < 5
    assert first['peak_mb'] < 40, '边读边写，内存不随公司大小增长'
