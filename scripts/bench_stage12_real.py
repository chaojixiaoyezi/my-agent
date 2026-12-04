#!/usr/bin/env python3
"""以本机隔离生产数据副本运行 Gateway、飞书 webhook 与 TUI 控制客户端。"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import tarfile
import time
from hashlib import sha256
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REPO = Path(__file__).resolve().parents[1]
CALLBACK_USER = 'ou_stage12_local_replay'
CONFIG_NAME = 'stage12-config.yaml'
DATA = (
    'runtime.db', 'runtime.db-wal', 'conversations', 'data/conversations', 'compact', 'tasks', 'runs',
    'data/local_store', 'data/telemetry', 'data/tool_operation_results', 'data/scheduler',
    'workspace/runtime/services/gateway/responses',
    'workspace/runtime/services/gateway/input_receipts',
)
FEISHU_OWNER = f'providers/feishu/users/{CALLBACK_USER}'
DEFERRED_FAMILIES = (
    'tasks', 'runs', 'compact', 'workspace_conversations', 'workspace_local_store_files',
    'second_workspace_local_store', 'data/conversations', 'data/telemetry', 'data/tool_operation_results',
    'workspace/runtime/services/gateway/input_receipts', 'workspace/runtime/services/gateway/responses',
)


def emit(lab: Path, kind: str, **fields) -> None:
    with (lab / 'evidence.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'event': kind, 'time': time.time(), **fields}) + '\n')


def reserve_ports() -> tuple[int, int]:
    with socket.socket() as gateway, socket.socket() as adapter:
        gateway.bind(('127.0.0.1', 0))
        adapter.bind(('127.0.0.1', 0))
        return gateway.getsockname()[1], adapter.getsockname()[1]


def snapshot_jobs(scheduler: Path, lab: Path, owner_id: str) -> None:
    path = scheduler / 'store.json'
    store = json.loads(path.read_text())
    if owner_id == FEISHU_OWNER:
        owner = {'id': owner_id, 'kind': 'user', 'provider': 'feishu'}
        store['owner'] = owner
        for job in store['jobs'].values():
            job['owner'] = owner
    for job in store['jobs'].values():
        if job.get('status') == 'active':
            job['status'] = 'paused'
    counts = {key: len(store.get(key, {})) for key in ('jobs', 'runs')}
    # 保留历史与旧定义供升级读取，阻止宿主重派发克隆时尚未完成的旧 run。
    store['runs'] = {}
    path.write_text(json.dumps(store, ensure_ascii=False), encoding='utf-8')
    for child in scheduler.iterdir():
        if child.name in {'history.jsonl', 'store.json'} or child.name.startswith('history.'):
            continue
        quarantine = lab / 'disabled-scheduler' / owner_id
        quarantine.mkdir(parents=True, exist_ok=True)
        child.rename(quarantine / child.name)
    emit(lab, 'legacy_scheduler_isolated', owner=owner_id, **counts)


def prepare(lab: Path, source: Path, gateway_port: int, deferred: tuple[str, ...], overlap_policy: str) -> None:
    home = lab / 'home'
    for name in ('tmp', 'os-home'):
        (lab / name).mkdir()
    for owner_id in ('local/main', FEISHU_OWNER):
        owner = home / 'owners' / owner_id
        owner.mkdir(parents=True)
        populate_owner(source, owner, lab, owner_id, deferred)
    config = {
        'my_agent_home': str(home), 'gateway_port': gateway_port,
        'gateway_per_user_owner_scoping': True,
        'model_backend': 'echo', 'enable_self_learning': False,
        'gateway_auth_token': secrets.token_hex(32),
        'background_owner_workers': 72, 'background_threads_per_owner': 36,
        'gateway_conversation_status_wait_seconds': 10,
        'scheduler_interval_overlap_policy': overlap_policy,
    }
    config_text = ''.join(f'{key}: {json.dumps(value)}\n' for key, value in config.items())
    (lab / CONFIG_NAME).write_text(config_text, encoding='utf-8')



def populate_owner(source: Path, owner: Path, lab: Path, owner_id: str, deferred: tuple[str, ...]) -> None:
    from hashlib import sha1

    workspace_id = owner.name + '-' + sha1(str(owner).encode()).hexdigest()[:12]
    local_store_dirs = list(source.glob('workspace/runtime/workspaces/*/local_store'))
    largest = max(local_store_dirs, default=None, key=lambda path: (path / 'local.db').stat().st_size)
    paths = [(source / relative, owner / relative) for relative in DATA if relative not in deferred]
    for original in local_store_dirs:
        if original != largest and 'second_workspace_local_store' in deferred:
            continue
        identifier = workspace_id if original == largest else original.parent.name
        target_workspace = owner / 'workspace/runtime/workspaces' / identifier
        target_store = target_workspace / 'local_store'
        if 'workspace_local_store_files' in deferred:
            paths.extend((original / leaf, target_store / leaf) for leaf in
                         ('local.db', 'local.db-wal', 'events.jsonl', 'events-daily'))
        else:
            paths.append((original, target_store))
        if 'workspace_conversations' not in deferred:
            paths.append((original.parent / 'conversations', target_workspace / 'conversations'))
        if 'compact' not in deferred:
            paths.append((original.parent / 'compact', target_workspace / 'compact'))
    copied = []
    for original, target in paths:
        if not original.exists():
            continue
        if original.is_symlink():
            raise RuntimeError(f'克隆输入含顶层链接 {original.relative_to(source)}')
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['/bin/cp', '-cRP', str(original), str(target)], check=True)
        copied.append(str(original.relative_to(source)))
    if largest is not None:
        # 只把实验室内真实母本另克隆为脚本可读输入，生产运行库仍按原宿主保护策略隐藏。
        scan_data = owner / 'workspace/stage12-scan-data'
        scan_data.mkdir()
        pairs = ((source / 'runtime.db', 'operations.sqlite'),
                 (largest / 'local.db', 'records.sqlite'),
                 (source / 'runtime.db-wal', 'operations.sqlite-wal'),
                 (largest / 'local.db-wal', 'records.sqlite-wal'))
        for original, name in pairs:
            if original.is_file():
                subprocess.run(['/bin/cp', '-cP', str(original), str(scan_data / name)], check=True)
        history = 'data/scheduler/history.jsonl'
        target = scan_data / history
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['/bin/cp', '-cP', str(source / history), str(target)], check=True)
    snapshot_jobs(owner / 'data/scheduler', lab, owner_id)
    emit(lab, 'snapshot_ready', owner=owner_id, runtime_bytes=(owner / 'runtime.db').stat().st_size,
         scheduler_history_bytes=(owner / 'data/scheduler/history.jsonl').stat().st_size,
         workspace_local_db_bytes=(largest / 'local.db').stat().st_size if largest else 0,
         deferred_families=deferred, copied_families=copied)


def profile_for(lab: Path, private_home: Path, gateway: int, callback: int) -> str:
    # 全进程树禁止服务外出站，原用户目录禁止读取，写权限由本次隔离实验目录限定。
    lab_path = json.dumps(str(lab))
    blocked = json.dumps(str(private_home))
    rules = [
        '(version 1)', '(allow default)', '(deny network*)',
        f'(deny file-read* (subpath {blocked}))', '(deny file-write*)',
        f'(allow file-write* (subpath {lab_path}) (literal "/dev/null"))',
    ]
    for port in (gateway, callback):
        rules.append(f'(allow network-bind (local ip "localhost:{port}"))')
        rules.append(f'(allow network-inbound (local ip "localhost:{port}"))')
        rules.append(f'(allow network-outbound (remote ip "localhost:{port}"))')
    return '\n'.join(rules)


def freeze_harness(lab: Path) -> Path:
    scripts = Path(__file__).resolve().parent
    entry = scripts / 'bench_stage12_real.py'
    output = lab / 'harness'
    checksums = {}
    for original in (entry, *(scripts / 'stage12_bench').glob('*.py')):
        relative = original.relative_to(scripts)
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        contents = original.read_bytes()
        target.write_bytes(contents)
        checksums[str(relative)] = sha256(contents).hexdigest()
    emit(lab, 'harness_source', sha256=checksums)
    return output / entry.name


def freeze_product(lab: Path, revision: str) -> Path:
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}'],
                                     cwd=REPO, text=True).strip()
    product = lab / 'product'
    product.mkdir()
    with subprocess.Popen(['git', 'archive', '--format=tar', commit, 'agent_py_agent'], cwd=REPO,
                          stdout=subprocess.PIPE) as archive:
        with tarfile.open(fileobj=archive.stdout, mode='r|') as package:
            package.extractall(product, filter='data')
        if archive.wait():
            raise RuntimeError('无法导出候选提交')
    emit(lab, 'product_source', commit=commit, frozen=True)
    return product


def execute(args) -> None:
    if sys.platform != 'darwin':
        raise RuntimeError('此实验使用 macOS APFS 克隆与 Seatbelt 隔离')
    lab = args.lab.resolve()
    source = args.source.resolve(strict=True)
    real_user_home = Path.home().resolve()
    real_home = real_user_home / '.my-agent'
    if not lab.is_relative_to(Path('/private/tmp')) or not source.is_relative_to(Path('/private/tmp')):
        raise ValueError('隔离数据及结果必须位于 /private/tmp')
    if source.is_relative_to(real_home) or source.is_relative_to(lab) or lab.is_relative_to(source):
        raise ValueError('输入必须为独立生产快照，且不得与运行根重叠')
    if (source / 'runtime.db').stat().st_size < 1024 ** 3:
        raise ValueError('runtime.db 未达到该实验的真实生产快照最低体积')
    if args.rounds not in (0, 2, 3):
        raise ValueError('正式放行须选择 2 或 3 轮，0 轮只用于实时协议诊断')
    os.umask(0o077)
    lab.mkdir(mode=0o700)
    gateway_port, callback_port = reserve_ports()
    runner = freeze_harness(lab)
    deferred = tuple(sorted(set(args.defer_family)))
    emit(lab, 'coverage_plan', deferred_families=deferred, eligible_for_full_gate=not deferred,
         scheduler_interval_overlap_policy=args.overlap_policy)
    prepare(lab, source, gateway_port, deferred, args.overlap_policy)
    product = freeze_product(lab, args.product_revision)
    profile = lab / 'seatbelt.sb'
    profile.write_text(profile_for(lab, real_user_home, gateway_port, callback_port))
    env = {
        'HOME': str(lab / 'os-home'), 'TMPDIR': str(lab / 'tmp'),
        'MY_AGENT_HOME': str(lab / 'home'), 'MY_AGENT_CONFIG': str(lab / CONFIG_NAME),
        'PYTHONPATH': str(product), 'PYTHONDONTWRITEBYTECODE': '1',
        'PATH': f'{Path(sys.executable).parent}:/opt/homebrew/bin:/usr/bin:/bin',
    }
    subprocess.run(['/usr/bin/sandbox-exec', '-f', str(profile), sys.executable,
                    str(runner), '--lab', str(lab), '--source', str(source),
                    '--rounds', str(args.rounds), '--inside', str(gateway_port), str(callback_port),
                    '--long-owner', args.long_owner, *(['--preflight'] if args.preflight else []),
                    *(arg for family in deferred for arg in ('--defer-family', family))],
                   cwd=product, env=env, check=True)


def request(port: int, route: str, body=None, headers=None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = Request(f'http://127.0.0.1:{port}{route}', data=data,
                  headers={'Content-Type': 'application/json', **(headers or {})})
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def event(key: str, token: str, conversation_id: str) -> dict:
    return {
        'schema': '2.0',
        'header': {'event_type': 'im.message.receive_v1', 'event_id': key, 'token': token},
        'event': {
            'sender': {'sender_id': {'open_id': CALLBACK_USER}, 'sender_type': 'user'},
            'message': {'message_id': key, 'chat_id': conversation_id, 'chat_type': 'p2p',
                        'message_type': 'text', 'create_time': str(int(time.time() * 1000)),
                        'content': json.dumps({'text': '/status'})},
        },
    }


def wait_gateway(port: int, headers: dict, proc: subprocess.Popen) -> int:
    stop = time.monotonic() + 120
    while time.monotonic() < stop and proc.poll() is None:
        try:
            status, _ = request(port, '/status', headers=headers)
            if status == 200:
                return status
        except (URLError, OSError):
            pass
        time.sleep(0.25)
    raise RuntimeError(f'隔离 Gateway 未就绪，子进程状态={proc.poll()}，见 gateway.log')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='隔离的 owner 快照目录')
    parser.add_argument('--lab', type=Path, required=True, help='全新的隔离运行目录')
    parser.add_argument('--product-revision', default='HEAD', help='固定被测源码提交，默认启动时的 HEAD')
    parser.add_argument('--rounds', type=int, choices=(0, 2, 3), default=3)
    parser.add_argument('--overlap-policy', choices=('skip', 'coalesce', 'backlog'), default='skip',
                        help='仅应用于本次隔离 Gateway 的定时任务重叠策略')
    parser.add_argument('--long-owner', choices=('chat', 'feishu'), default='chat',
                        help='三个超期任务中，指定拥有两项的通道')
    parser.add_argument('--defer-family', action='append', default=[], choices=DEFERRED_FAMILIES,
                        help='记录尚未封存的数据族并提前做周期诊断，不作为全库放行依据')
    parser.add_argument('--preflight', action='store_true', help='实际大库上的单条调度诊断，不作为放行依据')
    parser.add_argument('--inside', type=int, nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        from stage12_bench.driver import run
        run(args, *args.inside)
    else:
        execute(args)


if __name__ == '__main__':
    main()
