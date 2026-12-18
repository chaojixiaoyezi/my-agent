import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.owner_resolver import (
    owner_identity_from_owner_id,
    resolve_owner_home,
)

source, base, owner = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3]
assert base == Path(os.environ['MY_AGENT_HOME']).resolve()
assert sys.version_info[:3] == (3, 14, 3) and not sys._is_gil_enabled() and sqlite3.sqlite_version == '3.50.4'
assert owner in ('local/main', 'providers/feishu/users/cold')
home = resolve_owner_home(base, owner_identity_from_owner_id(owner))
assert home.home_dir == base / 'owners' / owner
home.home_dir.mkdir(mode=0o700, parents=True)
ws = home.home_dir / 'workspace/runtime/workspaces/fixture'
db = ws / 'local_store/local.db'
mode = sys.argv[4]
assert mode in ('fresh', 'existing-empty')
if mode == 'existing-empty':
    # A pre-existing SQLite file, not hand-written product DDL or a manually assigned stamp.
    # 1117 enables incremental vacuum only for a zero-length file.
    db.parent.mkdir(mode=0o700, parents=True)
    db.touch(mode=0o600)
    with closing(sqlite3.connect(db)) as c:
        c.execute('PRAGMA auto_vacuum=NONE')
        c.execute('VACUUM')
        assert c.execute('PRAGMA auto_vacuum').fetchone() == (0,)
        assert not c.execute('SELECT 1 FROM sqlite_schema').fetchone()
    assert db.stat().st_size > 0
store = LocalStore(db)
assert store.fts_available
conv = ConversationStore(ws / 'conversations', compact_root=home.compact_dir)
tid = conv.threads.create(canonical_user_id=owner, title='synthetic fixture').thread_id
with RuntimeRepository(home.home_dir / 'runtime.db').transaction() as rdb:
    assert rdb.execute("SELECT count(*) FROM sqlite_schema WHERE type='table'").fetchone()[0] > 0
messages, records = [], []
for i, text in enumerate(('cedar needle one', 'cedar needle two 中文', 'cedar needle three')):
    msg = conv.messages.append({'thread_id': tid, 'role': 'user', 'content': text})
    messages.append(msg.message_id)
    row = store.upsert_record(source_type='conversation_message', source_id=msg.message_id,
                              title=f'fixture {i}', content=text)
    records.append(row.id)
    leaf = store.root / row.content_path
    assert leaf.parent == store.root / 'files' and leaf.read_bytes() == text.encode()
    assert store.get_record(row.id).content == text
with closing(sqlite3.connect(store.db_path)) as c:
    stamp = c.execute("SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'").fetchone()[0]
    vacuum = c.execute('PRAGMA auto_vacuum').fetchone()[0]
    assert vacuum == (2 if mode == 'fresh' else 0)
    assert stamp == _local_schema_fingerprint(True)
    assert not c.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'ls_body*'").fetchone()
    assert c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
for modname, module in tuple(sys.modules.items()):
    if modname == 'agent_py_agent' or modname.startswith('agent_py_agent.'):
        path = getattr(module, '__file__', None)
        assert not path or Path(path).resolve().is_relative_to(source)
print(json.dumps(dict(records=records, thread=tid, messages=messages, stamp=stamp, sqlite=sqlite3.sqlite_version, vacuum=vacuum)))
