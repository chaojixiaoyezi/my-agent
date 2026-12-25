"""New compact threads use the canonical ledger; legacy projections remain optional accelerators."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import compact_checkpoint as cp
from agent_py_agent.agent.conversation import compact_checkpoint_scan as scan
from agent_py_agent.agent.conversation.checkpoint_offset_store import CheckpointOffsetStore


def _files(root):
    return {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}


@pytest.fixture(scope='module', params=('local', 'feishu'))
def compacted(tmp_path_factory, request):
    """Two registered /compact controls in a fresh physical owner, with an in-process Echo backend."""
    from agent_py_agent.agent.backends import get_backend
    from agent_py_agent.agent.backends.base import EchoBackend
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.control_service import (
        GatewayControlScope,
        _execute_registered_compact_control,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        _gateway_conversation_payload,
    )
    from agent_py_agent.agent.gateway_parts.request_context import (
        GatewayConversationLoadRequest,
        gateway_conversation_context,
    )
    from agent_py_agent.agent.gateway_parts.request_history import (
        append_gateway_conversation_message,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_config

    channel = request.param
    work = tmp_path_factory.mktemp('compact-' + channel).resolve()
    home = work / 'home'
    workspace = work / 'workspace'
    workspace.mkdir()
    uid = 'ou_synthetic_compact_451'
    owner = {} if channel == 'local' else {
        'my_agent_owner_provider': 'feishu', 'my_agent_owner_kind': 'user', 'my_agent_owner_id': uid,
    }
    cfg = AgentConfig(model_backend='echo', my_agent_home=str(home), model_context_window_tokens=1_000_000,
                      max_tokens=512, prompt_files=[], **owner)
    cfg.config_sources = {'model_context_window_tokens': {'source': 'test'}}
    assert not any((cfg.api_key, cfg.api_base, cfg.mcp_servers, cfg.extension_plugins,
                    cfg.computer_use_enabled, cfg.computer_use_observation_enabled, cfg.config_path))
    agent = SimpleAgent(cfg, workspace)
    try:
        agent.backend = get_backend('echo', cfg)
        assert type(agent.backend) is EchoBackend
        if channel == 'local':
            fields = _gateway_conversation_payload(GatewayAskParams(prompt='fixture', chat_session_id='synthetic-451'))
        else:
            fields = {'channel': channel, 'channel_conversation_id': 'oc_synthetic_451',
                      'channel_user_id': uid, 'canonical_user_id': uid}
        binding = {k: fields[k] for k in ('channel', 'channel_conversation_id', 'channel_user_id')}
        scope = GatewayControlScope(fields['channel_user_id'], fields['channel'], fields['channel_conversation_id'],
                                    resolved_owner=owner_identity_from_config(cfg))
        envelope = {'kind': 'ask', 'conversation': fields, 'user_id': fields['canonical_user_id'],
                    'source': 'http:feishu' if channel == 'feishu' else 'http:chat'}
        root = agent.home_paths.owner_compact_dir
        assert root == home / ('owners/local/main' if channel == 'local' else 'owners/providers/feishu/users/' + uid) / 'compact'
        gateway = gateway_paths(agent)
        assert gateway.root.is_relative_to(home)
        observations, heads = [], []
        for generation in (1, 2):
            ctx = gateway_conversation_context(GatewayConversationLoadRequest(agent, envelope, 'seed-451', 'fixture'))
            # One opening exchange and two batches of five pairs, as in the file-count fixture.
            for i in range(6 if generation == 1 else 5):
                for role in ('user', 'assistant'):
                    assert append_gateway_conversation_message(
                        agent, {}, ctx, request_id=f'seed-{generation}-{i}', role=role,
                        content=f'Fixture {generation}.{i}.{role}: ' + '0123456789abcdef ' * 240)
            before = _files(root)
            result = _execute_registered_compact_control(agent, gateway, parse_conversation_control('/compact'), scope)
            thread = agent.conversation_store.threads.resolve(**binding)
            assert result.ok and thread is not None and thread.compact_generation == generation, result.error_code
            after = _files(root)
            observations.append((before, after))
            heads.append(thread.compact_checkpoint_id)
        header = agent.conversation_store.storage.thread_path(thread.thread_id)
        assert json.loads(header.read_text()) == json.loads(json.dumps(thread.to_dict()))
        yield SimpleNamespace(root=root, header=header, heads=heads, observations=observations, channel=channel)
    finally:
        agent.tools.close_mcp_clients()


@pytest.mark.parametrize('generation,added', [(1, 6), (2, 1)])
def test_publication_does_not_create_any_offset_files(compacted, generation, added):
    before, after = compacted.observations[generation - 1]
    births = sorted(after - before)
    assert (len(births), sorted(f for f in after if '.offsets.sqlite3' in f)) == (added, []), births


def _readback(root, header, heads):
    """Used unchanged in each release process; check distinct, nonempty facts before comparing digests."""
    import hashlib
    import json
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.compact_checkpoint import (
        committed_compact_checkpoint_chain,
        load_latest_committed_compact_checkpoint,
    )
    from agent_py_agent.agent.conversation.compact_checkpoint_scan import checkpoint_row_lookup
    from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
    from agent_py_agent.agent.conversation.compact_summary_view import resolve_compact_summary_view
    from agent_py_agent.agent.conversation.models import ConversationThread

    t = ConversationThread.from_dict(json.loads(header.read_text()))
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_compact_dir=root), backend=None)
    latest = load_latest_committed_compact_checkpoint(agent, t)
    rows = committed_compact_checkpoint_chain(agent, t)
    assert len(rows) == len(heads) == 2 and heads[0] != heads[1]
    assert [r['generation'] for r in rows] == [1, 2]
    assert [r['checkpoint_id'] for r in rows] == heads and latest['checkpoint_id'] == heads[-1] == t.compact_checkpoint_id
    assert rows[1]['previous_checkpoint_id'] == heads[0] and not rows[0]['previous_checkpoint_id']
    with checkpoint_row_lookup(root / 'conversations' / (t.thread_id + '.jsonl')) as lookup:
        for row in rows:
            raw = lookup(row['checkpoint_id'])
            assert raw['summary_sha256'] == hashlib.sha256(row['summary'].encode()).hexdigest()
            payload = (json.dumps(row['operation_evidence'], ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode()
            assert len(payload) == raw['operation_evidence_ref']['byte_length']
            assert hashlib.sha256(payload).hexdigest() == raw['operation_evidence_ref']['sha256']
        assert lookup('missing') is None
    view = resolve_compact_summary_view(agent, t, THREAD_COMPACT_SCOPE)
    ids = sorted(view.source_message_ids)
    assert ids == sorted(set().union(*(r['source_message_ids'] for r in rows))) and ids
    assert all(view.source_message_ids.covers_checkpoint(h) for h in heads)
    assert view.checkpoint_id == t.compact_checkpoint_id and view.summary == t.summary
    assert view.operation_evidence == rows[-1]['operation_evidence']
    return hashlib.sha256(json.dumps([rows, heads, ids, view.summary, view.operation_evidence],
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def test_reopen_without_projection_preserves_rows_summary_and_lineage(compacted, tmp_path):
    # A new path with a different ledger inode ensures this is not the writer's cache.
    reopened = tmp_path / 'compact'
    shutil.copytree(compacted.root, reopened, ignore=shutil.ignore_patterns('*.offsets.sqlite3*'))
    expected = _readback(compacted.root, compacted.header, compacted.heads)
    assert _readback(reopened, compacted.header, compacted.heads) == expected
    assert not any('.offsets.sqlite3' in f for f in _files(compacted.root))


_RELEASES = ('155d6e71a514093a82a6c9c988487b53176a606f', '1c0e8c325dd6332915bf5089c6e300bef8e35d44')


@pytest.fixture(scope='session')
def reader_source(tmp_path_factory):
    repo = Path(__file__).resolve().parents[2]
    cache = {}

    def get_source(commit):
        if not (repo / '.git').exists():
            pytest.skip('source archive has no git object database; rerun in a git worktree')
        if commit not in cache:
            checkout = tmp_path_factory.mktemp('reader-' + commit[:9])
            archive = checkout / 'source.tar'
            with archive.open('xb') as target:
                subprocess.run(['git', '-C', str(repo), 'archive', commit, 'agent_py_agent/__init__.py',
                                'agent_py_agent/agent', 'agent_py_agent/config'], stdout=target, check=True)
            with tarfile.open(archive) as packed:
                packed.extractall(checkout, filter='data')
            cache[commit] = checkout
        return cache[commit]
    return get_source


@pytest.mark.parametrize('release', _RELEASES, ids=['1208', '1217.1'])
def test_exact_rollback_reader_without_offset_db(compacted, tmp_path, reader_source, release):
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli.kept_export import export_person

    checkout = reader_source(release)
    # 退回前先把库里的记录（对话头等）写回旧文件；旧版自己不读库。
    owner_home = compacted.root.parent
    export_person(owner_home)
    # The base still writes a projection. Both base and candidate must be readable *without* it.
    data = tmp_path / 'rollback-compact'
    shutil.copytree(compacted.root, data, ignore=shutil.ignore_patterns('*.offsets.sqlite3*'))
    expected = _readback(data, compacted.header, compacted.heads)
    script = 'import sys,json\nfrom pathlib import Path\n' + inspect.getsource(_readback) + """
root, header, heads = sys.argv[1:]
answer = _readback(Path(root), Path(header), json.loads(heads))
sources = [Path(m.__file__).resolve() for n,m in sys.modules.items()
           if n.startswith('agent_py_agent') and getattr(m,'__file__',None)]
assert sources and all(p.is_relative_to(Path.cwd()) for p in sources)
print(answer)
"""
    env = {**os.environ, 'PYTHONPATH': str(checkout), 'PYTHONDONTWRITEBYTECODE': '1'}
    child = subprocess.run([sys.executable, '-X', 'gil=0', '-c', script, str(data), str(compacted.header),
                            json.dumps(compacted.heads)], cwd=checkout, env=env, capture_output=True,
                           text=True, timeout=90)
    kept_files.close_connections(owner_home, scope='user')
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == expected and not any('.offsets.sqlite3' in f for f in _files(data))


def _row(n, body_length=0):
    summary = f'fixture-{n}' + 'x' * body_length
    return {'schema': 'conversation_compact_checkpoint.v1', 'thread_id': 'fixture', 'generation': n,
            'checkpoint_id': f'legacy-{n}', 'previous_checkpoint_id': f'legacy-{n-1}' if n > 1 else '',
            'summary': summary, 'summary_sha256': hashlib.sha256(summary.encode()).hexdigest()}


def _line(row):
    return (json.dumps(row, sort_keys=True) + '\n').encode()


def test_valid_existing_projection_is_used_for_cold_read(tmp_path, monkeypatch):
    path = tmp_path / 'fixture.jsonl'
    row = _row(1)
    path.write_bytes(_line(row))
    # Model a genuine inherited projection with its own fixed snapshot; do not use an older writer.
    store = CheckpointOffsetStore(path)
    with store.connection() as conn, path.open('rb', buffering=0) as handle:
        from agent_py_agent.agent.common.cache_freshness import cache_stat_signature

        index = scan._scan_index(handle, cache_stat_signature(path.stat()), None, cp._validate_hot_checkpoint_row, conn)
        store.publish(conn, index, cp._validate_hot_checkpoint_row)
    used = []
    original = CheckpointOffsetStore.lookup

    def counted(*args):
        used.append(args[1])
        return original(*args)

    monkeypatch.setattr(CheckpointOffsetStore, 'lookup', staticmethod(counted))
    with scan.checkpoint_row_lookup(path, validator=cp._validate_hot_checkpoint_row) as lookup:
        assert lookup('legacy-1') == row
    assert used == ['legacy-1']


def test_broken_summary_is_rejected_without_a_projection(tmp_path):
    path = tmp_path / 'fixture.jsonl'
    row = _row(1)
    row['summary_sha256'] = '0' * 64
    path.write_bytes(_line(row))
    with pytest.raises(OSError, match='summary digest'):
        with scan.checkpoint_row_lookup(path, validator=cp._validate_hot_checkpoint_row):
            pass


@pytest.mark.parametrize('trigger', ['line', 'byte'])
def test_hot_rotation_keeps_only_current_ledger_rows_and_archived_generations(tmp_path, trigger):
    work = tmp_path.resolve()
    ledger = work / 'conversations' / 'fixture.jsonl'
    ledger.parent.mkdir(mode=0o700)
    if trigger == 'line':
        before = [_row(n) for n in range(1, 65)]
        extra = _row(65)
    else:
        before = [_row(1)]
        # Exactly one byte below the real threshold; one more row forces rotation.
        before = [_row(1, cp._ACTIVE_CHECKPOINT_BYTE_BUDGET - len(_line(before[0])) - 1)]
        extra = _row(2)
    ledger.write_bytes(b''.join(_line(r) for r in before))
    cp._maintain_active_checkpoints(work, 'fixture', ledger)
    old_ino = ledger.stat().st_ino
    with scan.checkpoint_row_lookup(ledger, validator=cp._validate_hot_checkpoint_row) as lookup:
        assert lookup('legacy-1') == before[0]
    with ledger.open('ab') as handle:
        handle.write(_line(extra))
    cp._maintain_active_checkpoints(work, 'fixture', ledger)
    assert ledger.stat().st_ino != old_ino
    with scan.checkpoint_row_lookup(ledger, validator=cp._validate_hot_checkpoint_row) as lookup:
        assert lookup('legacy-1') is None and lookup(extra['checkpoint_id']) == extra
    assert cp._cold_checkpoint(work, 'fixture', 'legacy-1', fallback_hot=False) == before[0]


def test_reader_does_not_return_old_inode_after_atomic_rotation(tmp_path):
    path = tmp_path / 'fixture.jsonl'
    replacement = tmp_path / 'new-ledger'
    path.write_bytes(_line(_row(1)))
    replacement.write_bytes(_line(_row(2)))
    with scan.checkpoint_row_lookup(path, validator=cp._validate_hot_checkpoint_row) as lookup:
        os.replace(replacement, path)
        with pytest.raises(OSError, match='source changed'):
            lookup('legacy-1')
    with scan.checkpoint_row_lookup(path, validator=cp._validate_hot_checkpoint_row) as fresh:
        assert fresh('legacy-1') is None and fresh('legacy-2') == _row(2)
