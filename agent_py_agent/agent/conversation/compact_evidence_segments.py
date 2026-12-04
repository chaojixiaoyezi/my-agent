"""Compact 段的持久化格式，供存储和覆盖证明共用。"""
from __future__ import annotations

import hashlib
import json

# Compact 证据段的默认体积上限，单位字节。
DEFAULT_MAX_BYTES = 50 * 1024 * 1024
PROOF_NAME = '.transcript-coverage.v1.json'
PROOF_SCHEMA = 'conversation_transcript_coverage_proof.v1'
PROOF_KEYS = frozenset({'schema', 'thread_id', 'checkpoint_id', 'messages_root', 'hot_identity', 'through',
                         'rows', 'chain_sha256', 'uncovered', 'seal'})

INDEX_SCHEMA = '''
CREATE TABLE IF NOT EXISTS volumes(bucket TEXT PRIMARY KEY, number INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS items(path TEXT, sha TEXT, volume TEXT NOT NULL, packed REAL NOT NULL,
 size INTEGER NOT NULL, PRIMARY KEY(path,sha));
CREATE TABLE IF NOT EXISTS heads(path TEXT PRIMARY KEY, sha TEXT NOT NULL, native INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pending(path TEXT PRIMARY KEY, sha TEXT NOT NULL, stamp TEXT NOT NULL,
 packed REAL NOT NULL, retry REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS pending_age ON pending(packed,path) WHERE retry=0;
CREATE INDEX IF NOT EXISTS pending_retry ON pending(retry,packed,path) WHERE retry>0;
CREATE TABLE IF NOT EXISTS vacuum_due(volume TEXT PRIMARY KEY, retry REAL NOT NULL);
CREATE INDEX IF NOT EXISTS vacuum_age ON vacuum_due(retry);
CREATE TABLE IF NOT EXISTS spill_cleanup(name TEXT PRIMARY KEY, next_part INTEGER, total INTEGER, retry REAL);
CREATE INDEX IF NOT EXISTS spill_due ON spill_cleanup(retry);
CREATE TABLE IF NOT EXISTS cursors(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS graph(path TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL,
 refs INTEGER NOT NULL DEFAULT 0 CHECK(refs>=0), touched REAL NOT NULL, expanded INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS graph_due ON graph(scope,kind,refs,touched);
CREATE INDEX IF NOT EXISTS graph_missing ON graph(scope) WHERE kind='node' AND expanded=0;
CREATE TABLE IF NOT EXISTS edges(parent TEXT, child TEXT, PRIMARY KEY(parent,child));
CREATE TABLE IF NOT EXISTS pins(scope TEXT, checkpoint TEXT, path TEXT, generation INTEGER NOT NULL,
 committed INTEGER NOT NULL, PRIMARY KEY(scope,checkpoint,path));
CREATE INDEX IF NOT EXISTS pin_objects ON pins(scope,path);
CREATE INDEX IF NOT EXISTS pin_candidates ON pins(scope,committed,generation);
CREATE TABLE IF NOT EXISTS graph_state(scope TEXT, key TEXT, value TEXT, PRIMARY KEY(scope,key));
'''
OBJECT_SCHEMA = '''CREATE TABLE {alias}.records(original_relpath TEXT NOT NULL, raw BLOB NOT NULL,
 sha256 TEXT NOT NULL, packed_at REAL NOT NULL, visible INTEGER NOT NULL, span TEXT, size INTEGER NOT NULL, rollback_sha TEXT,
 PRIMARY KEY(original_relpath,sha256))'''
SCHEMA_READY = 1


def segment_frame(path, sha, packed, size):
    return (json.dumps(dict(original_relpath=path, sha256=sha, packed_at=float(packed), byte_length=size),
                       ensure_ascii=False, separators=(',', ':')) + '\n').encode()


def seal_coverage_proof(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
