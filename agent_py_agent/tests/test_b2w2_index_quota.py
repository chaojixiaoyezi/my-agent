# LLM: 有限配额 owner 与真实遥测来源、真实分片投影和真实配额门（admission/check、对账、精确用量）；不打补丁。
# 模块用途: 验证读索引来源分片目录与旧单文件同口径属于宿主运行时：不计 owner 配额、不挤掉 owner 写入，且不是模型写入通道。
from __future__ import annotations

import json
import shutil

from agent_py_agent.agent.local_storage import owner_read_index as ori
from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
from agent_py_agent.agent.observability.telemetry_ledger import PARTS, ToolCallRecord
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.user_space import owner_quota as quota
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_quota_payload

SOURCE = (*PARTS, 'tool_calls.jsonl')


# 函数用途: 写入不少于给定字节数的遥测卷（约 1.3 KB/行）。
def _telemetry(owner, minimum_bytes):
    path = owner.joinpath(*SOURCE)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines, size = [], 0
    while size < minimum_bytes:
        n = len(lines)
        lines.append(json.dumps(ToolCallRecord(
            call_id=f'call-{n:08d}', tool_name=f'tool_{n % 37}', started_at=1_700_000_000.0 + n * 30,
            ended_at=1_700_000_000.0 + n * 30 + 1, duration_ms=float(n % 997), args_summary={'q': 'x' * 900},
        ).to_dict(), separators=(',', ':')) + '\n')
        size += len(lines[-1])
    path.write_text(''.join(lines))


# 函数用途: 经真实配额门写入一个 owner 文件，返回投影。
def _owner_write(owner, name, size=4096):
    path = owner / 'workspace' / name
    with quota.owner_quota_enforcer_from_policy(owner).admission() as admission:
        projection = admission.check([quota.OwnerQuotaChange(path=path, final_size=size)])
        path.write_bytes(b'y' * size)
    return projection


# LLM: 基线（单文件）不计读索引；8124ebf 把 55 MiB 分片计入 32 MiB 配额并拒绝全部 owner 写入。
# 函数用途: 有限配额 owner 投影大来源后，用量仍为基线值且 owner 写入被接纳。
def test_projected_shard_is_not_counted_and_owner_writes_are_admitted(tmp_path):
    owner = home_paths(tmp_path / 'isolated').owner_home_dir
    (owner / 'workspace').mkdir(parents=True)
    policy = default_quota_payload()
    policy['max_disk_mb'] = 32
    (owner / 'quota.json').write_text(json.dumps(policy), encoding='utf-8')
    (owner / 'workspace' / 'note.txt').write_bytes(b'x' * 1024)
    baseline = quota.owner_logical_usage_bytes(owner, exact=True)
    _owner_write(owner, 'w1.bin')
    _telemetry(owner, 24 * 1024 * 1024)
    index = OwnerReadIndex(owner)
    for _ in range(40):
        view = index.advance('telemetry', SOURCE)
        if view['status'] != 'partial':
            break
    assert view['status'] == 'complete'
    shard = owner / 'cache' / 'owner_read_index' / (index._source_id('telemetry', SOURCE) + '.v2.sqlite3')
    assert shard.stat().st_size > 32 * 1024 * 1024
    assert quota.owner_logical_usage_bytes(owner, exact=True) == baseline + 4096
    projection = _owner_write(owner, 'w2.bin')
    assert projection.used_bytes < 32 * 1024 * 1024
    for _ in range(600):
        quota.reconcile_owner_quota_slice(owner, max_entries=4096, max_ms=200)
        if not quota.owner_quota_reconcile_pending(owner):
            break
    assert not quota.owner_quota_reconcile_pending(owner)
    assert (quota.owner_quota_pressure(owner) or {}).get('level') != 'critical'
    _owner_write(owner, 'w3.bin')
    assert quota.owner_logical_usage_bytes(owner, exact=True) == baseline + 3 * 4096


# LLM: 扫描跳过真实分片目录、声明变更在其下被丢弃；同名普通文件仍照常计费（只豁免目录）。
# 函数用途: 四处共享口径对分片目录一致。
def test_quota_sites_exempt_only_a_real_shard_directory(tmp_path):
    owner = tmp_path / 'owner'
    shard_dir = owner / 'cache' / 'owner_read_index'
    shard_dir.mkdir(parents=True)
    (shard_dir / 'a.v2.sqlite3').write_bytes(b'x' * 5000)
    assert ori._SHARD_PARTS in quota._QUOTA_RUNTIME_DIRS
    assert quota.owner_logical_usage_bytes(owner, exact=True) == 0
    changes = [quota.OwnerQuotaChange(path=shard_dir / 'b.v2.sqlite3', final_size=10)]
    assert quota._normalized_owner_changes(owner, changes) == {}
    assert quota._quota_excluded(('cache',), 'owner_read_index', shard_dir.lstat())
    assert quota._quota_name_needs_stat(('cache',), 'owner_read_index')
    shutil.rmtree(shard_dir)
    shard_dir.write_bytes(b'y' * 700)
    assert not quota._quota_excluded(('cache',), 'owner_read_index', shard_dir.lstat())
    assert quota.owner_logical_usage_bytes(owner, exact=True) == 700


# LLM: cache/ 整根属于宿主运行状态（HOST_STATE_OWNER_DIRS），模型文件工具在分片目录下的任何写入都被拒，豁免不成为绕过配额的通道。
# 函数用途: 模型写入边界拒绝分片目录下的路径。
def test_model_write_boundary_refuses_paths_under_the_shard_directory(tmp_path):
    home = tmp_path / 'owners' / 'local' / 'main'
    (home / 'cache' / 'owner_read_index').mkdir(parents=True)
    policy = PathAccessPolicy(mode='full', agent_home_root=tmp_path, owner_scope_root=home)
    for target in (home.joinpath(*ori._SHARD_PARTS, 'x.v2.sqlite3'), home.joinpath(*ori._SHARD_PARTS, 'nested', 'payload.bin'),
                   home.joinpath(*ori._SHARD_PARTS)):
        decision = policy.check_write(target)
        assert (decision.allowed, decision.code) == (False, 'PATH_HOST_STATE_WRITE_BLOCKED'), target
