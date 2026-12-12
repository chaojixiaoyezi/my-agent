"""工作区监听的确定性回归：真实 nofollow/epoch 读取与 Event 控制的搜索交错。"""
from __future__ import annotations

import gc
import importlib
import importlib.util
import itertools
import os
import sqlite3
import sys
import threading
import types
import weakref
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import validate_object
from agent_py_agent.agent.user_space.owner_epoch import activate_owner_epoch


@pytest.fixture(scope='module')
def contracts():
    return {'actions': [{'name': 'fs_watch.subscribe',
                  'workstream': 'W7',
                  'item': 'G2',
                  'surface': 'client_business_v13',
                  'effect': 'control',
                  'admin': False,
                  'idempotency_required': True,
                  'expected_revision_required': False,
                  'switch': None,
                  'params_schema': {'type': 'object',
                                    'properties': {'root': {'type': 'string',
                                                            'minLength': 1,
                                                            'maxLength': 4096,
                                                            'x-path-rule': 'workspace-relative POSIX path; '
                                                                           "reject absolute, '..' segments, NUL, "
                                                                           "leading '-', and any resolved target "
                                                                           'outside the confined root (symlinks '
                                                                           'resolved before the check)'},
                                                   'recursive': {'type': 'boolean'},
                                                   'max_depth': {'type': 'integer', 'minimum': 0, 'maximum': 8},
                                                   'include_globs': {'type': 'array',
                                                                     'items': {'type': 'string',
                                                                               'minLength': 1,
                                                                               'maxLength': 256},
                                                                     'maxItems': 16},
                                                   'exclude_globs': {'type': 'array',
                                                                     'items': {'type': 'string',
                                                                               'minLength': 1,
                                                                               'maxLength': 256},
                                                                     'maxItems': 16}},
                                    'required': ['root'],
                                    'additionalProperties': False},
                  'result_schema': {'type': 'object',
                                    'properties': {'subscription_id': {'type': 'string',
                                                                       'minLength': 1,
                                                                       'maxLength': 128,
                                                                       'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'},
                                                   'epoch': {'type': 'integer', 'minimum': 0},
                                                   'seq': {'type': 'integer', 'minimum': 0},
                                                   'snapshot': {'$ref': '#/$defs/FsSnapshot'}},
                                    'required': ['subscription_id', 'epoch', 'seq', 'snapshot'],
                                    'additionalProperties': False},
                  'errors': [{'code': 'INVALID_SCHEMA',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'fix the request'},
                             {'code': 'BUSINESS_ACCESS_DENIED',
                              'http_status': 403,
                              'retry_safe': False,
                              'meaning': 'caller lacks access'},
                             {'code': 'HOST_NOT_READY',
                              'http_status': 503,
                              'retry_safe': True,
                              'meaning': 'feature switch off or dependency unavailable; retry after enabling'},
                             {'code': 'IDEMPOTENCY_CONFLICT',
                              'http_status': 409,
                              'retry_safe': False,
                              'meaning': 'same idempotency_key with different params'},
                             {'code': 'OUTCOME_UNKNOWN',
                              'http_status': 503,
                              'retry_safe': False,
                              'meaning': 'query state before any retry; never blind-retry'},
                             {'code': 'PATH_OUTSIDE_WORKSPACE',
                              'http_status': 403,
                              'retry_safe': False,
                              'meaning': 'path rejected by confinement (traversal, symlink escape, internal '
                                         'dir)'},
                             {'code': 'LIMIT_EXCEEDED',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'a bound from gap158_limits.py or config was hit; details.limit'}],
                  'cas': 'none',
                  'owner_isolation': 'owner from authenticated context only; foreign ids behave as absent; '
                                     'storage/registries keyed by owner_id',
                  'notes': 'Pull-based: bounded os.scandir walk (<= FS_WATCH_MAX_ENTRIES_PER_SCAN entries, depth '
                           '<= max_depth) of the subscribed root only; no OS watcher threads. Subscriptions are '
                           'process-local, keyed by owner, bound to the owner epoch, capped by '
                           'FS_WATCH_MAX_SUBSCRIPTIONS_PER_OWNER.'},
                 {'name': 'fs_watch.events',
                  'workstream': 'W7',
                  'item': 'G2',
                  'surface': 'client_business_v13',
                  'effect': 'read',
                  'admin': False,
                  'idempotency_required': False,
                  'expected_revision_required': False,
                  'switch': None,
                  'params_schema': {'type': 'object',
                                    'properties': {'subscription_id': {'type': 'string',
                                                                       'minLength': 1,
                                                                       'maxLength': 128,
                                                                       'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'},
                                                   'after_seq': {'type': 'integer', 'minimum': 0},
                                                   'limit': {'type': 'integer',
                                                             'minimum': 1,
                                                             'maximum': 100,
                                                             'default': 50}},
                                    'required': ['subscription_id', 'after_seq'],
                                    'additionalProperties': False},
                  'result_schema': {'type': 'object',
                                    'properties': {'subscription_id': {'type': 'string',
                                                                       'minLength': 1,
                                                                       'maxLength': 128,
                                                                       'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'},
                                                   'epoch': {'type': 'integer', 'minimum': 0},
                                                   'events': {'type': 'array',
                                                              'items': {'$ref': '#/$defs/FsEvent'},
                                                              'maxItems': 100},
                                                   'next_seq': {'type': 'integer', 'minimum': 0},
                                                   'overflow': {'type': 'boolean'}},
                                    'required': ['subscription_id', 'epoch', 'events', 'next_seq', 'overflow'],
                                    'additionalProperties': False},
                  'errors': [{'code': 'INVALID_SCHEMA',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'fix the request'},
                             {'code': 'BUSINESS_ACCESS_DENIED',
                              'http_status': 403,
                              'retry_safe': False,
                              'meaning': 'caller lacks access'},
                             {'code': 'HOST_NOT_READY',
                              'http_status': 503,
                              'retry_safe': True,
                              'meaning': 'feature switch off or dependency unavailable; retry after enabling'},
                             {'code': 'RESOURCE_NOT_FOUND',
                              'http_status': 404,
                              'retry_safe': False,
                              'meaning': 'absent or owned by another owner (indistinguishable)'}],
                  'cas': 'none',
                  'owner_isolation': 'owner from authenticated context only; foreign ids behave as absent; '
                                     'storage/registries keyed by owner_id',
                  'notes': 'Rescans at most once per FS_WATCH_MIN_SCAN_INTERVAL_SECONDS and diffs (inode, size, '
                           'mtime_ns); ring of FS_WATCH_EVENT_RING events; after_seq older than the ring -> one '
                           'overflow event (client must remount). CAS for edits uses workspace.files.read sha256 '
                           '+ workspace.files.write expected_sha256.'},
                 {'name': 'fs_watch.remount',
                  'workstream': 'W7',
                  'item': 'G2',
                  'surface': 'client_business_v13',
                  'effect': 'control',
                  'admin': False,
                  'idempotency_required': True,
                  'expected_revision_required': False,
                  'switch': None,
                  'params_schema': {'type': 'object',
                                    'properties': {'subscription_id': {'type': 'string',
                                                                       'minLength': 1,
                                                                       'maxLength': 128,
                                                                       'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'}},
                                    'required': ['subscription_id'],
                                    'additionalProperties': False},
                  'result_schema': {'type': 'object',
                                    'properties': {'subscription_id': {'type': 'string',
                                                                       'minLength': 1,
                                                                       'maxLength': 128,
                                                                       'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'},
                                                   'epoch': {'type': 'integer', 'minimum': 0},
                                                   'seq': {'type': 'integer', 'minimum': 0},
                                                   'snapshot': {'$ref': '#/$defs/FsSnapshot'}},
                                    'required': ['subscription_id', 'epoch', 'seq', 'snapshot'],
                                    'additionalProperties': False},
                  'errors': [{'code': 'INVALID_SCHEMA',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'fix the request'},
                             {'code': 'BUSINESS_ACCESS_DENIED',
                              'http_status': 403,
                              'retry_safe': False,
                              'meaning': 'caller lacks access'},
                             {'code': 'HOST_NOT_READY',
                              'http_status': 503,
                              'retry_safe': True,
                              'meaning': 'feature switch off or dependency unavailable; retry after enabling'},
                             {'code': 'IDEMPOTENCY_CONFLICT',
                              'http_status': 409,
                              'retry_safe': False,
                              'meaning': 'same idempotency_key with different params'},
                             {'code': 'OUTCOME_UNKNOWN',
                              'http_status': 503,
                              'retry_safe': False,
                              'meaning': 'query state before any retry; never blind-retry'},
                             {'code': 'RESOURCE_NOT_FOUND',
                              'http_status': 404,
                              'retry_safe': False,
                              'meaning': 'absent or owned by another owner (indistinguishable)'}],
                  'cas': 'none',
                  'owner_isolation': 'owner from authenticated context only; foreign ids behave as absent; '
                                     'storage/registries keyed by owner_id',
                  'notes': 'New epoch, fresh snapshot event; seq keeps increasing.'},
                 {'name': 'fs_watch.unsubscribe',
                  'workstream': 'W7',
                  'item': 'G2',
                  'surface': 'client_business_v13',
                  'effect': 'control',
                  'admin': False,
                  'idempotency_required': True,
                  'expected_revision_required': False,
                  'switch': None,
                  'params_schema': {'type': 'object',
                                    'properties': {'subscription_id': {'type': 'string',
                                                                       'minLength': 1,
                                                                       'maxLength': 128,
                                                                       'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'}},
                                    'required': ['subscription_id'],
                                    'additionalProperties': False},
                  'result_schema': {'type': 'object',
                                    'properties': {'removed': {'type': 'boolean'}},
                                    'required': ['removed'],
                                    'additionalProperties': False},
                  'errors': [{'code': 'INVALID_SCHEMA',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'fix the request'},
                             {'code': 'BUSINESS_ACCESS_DENIED',
                              'http_status': 403,
                              'retry_safe': False,
                              'meaning': 'caller lacks access'},
                             {'code': 'HOST_NOT_READY',
                              'http_status': 503,
                              'retry_safe': True,
                              'meaning': 'feature switch off or dependency unavailable; retry after enabling'},
                             {'code': 'IDEMPOTENCY_CONFLICT',
                              'http_status': 409,
                              'retry_safe': False,
                              'meaning': 'same idempotency_key with different params'},
                             {'code': 'OUTCOME_UNKNOWN',
                              'http_status': 503,
                              'retry_safe': False,
                              'meaning': 'query state before any retry; never blind-retry'}],
                  'cas': 'none',
                  'owner_isolation': 'owner from authenticated context only; foreign ids behave as absent; '
                                     'storage/registries keyed by owner_id',
                  'notes': 'Idempotent.'},
                 {'name': 'fs_watch.search',
                  'workstream': 'W7',
                  'item': 'G2',
                  'surface': 'client_business_v13',
                  'effect': 'execute',
                  'admin': False,
                  'idempotency_required': True,
                  'expected_revision_required': False,
                  'switch': None,
                  'params_schema': {'type': 'object',
                                    'properties': {'subscription_id': {'type': 'string',
                                                                       'minLength': 1,
                                                                       'maxLength': 128,
                                                                       'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'},
                                                   'query': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                                                   'glob': {'type': 'string', 'minLength': 0, 'maxLength': 256},
                                                   'max_results': {'type': 'integer',
                                                                   'minimum': 1,
                                                                   'maximum': 500}},
                                    'required': ['subscription_id', 'query'],
                                    'additionalProperties': False},
                  'result_schema': {'type': 'object',
                                    'properties': {'search_id': {'type': 'string',
                                                                 'minLength': 1,
                                                                 'maxLength': 128,
                                                                 'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'},
                                                   'state': {'type': 'string',
                                                             'enum': ['running', 'completed', 'cancelled']}},
                                    'required': ['search_id', 'state'],
                                    'additionalProperties': False},
                  'errors': [{'code': 'INVALID_SCHEMA',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'fix the request'},
                             {'code': 'BUSINESS_ACCESS_DENIED',
                              'http_status': 403,
                              'retry_safe': False,
                              'meaning': 'caller lacks access'},
                             {'code': 'HOST_NOT_READY',
                              'http_status': 503,
                              'retry_safe': True,
                              'meaning': 'feature switch off or dependency unavailable; retry after enabling'},
                             {'code': 'IDEMPOTENCY_CONFLICT',
                              'http_status': 409,
                              'retry_safe': False,
                              'meaning': 'same idempotency_key with different params'},
                             {'code': 'OUTCOME_UNKNOWN',
                              'http_status': 503,
                              'retry_safe': False,
                              'meaning': 'query state before any retry; never blind-retry'},
                             {'code': 'RESOURCE_NOT_FOUND',
                              'http_status': 404,
                              'retry_safe': False,
                              'meaning': 'absent or owned by another owner (indistinguishable)'},
                             {'code': 'LIMIT_EXCEEDED',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'a bound from gap158_limits.py or config was hit; details.limit'}],
                  'cas': 'none',
                  'owner_isolation': 'owner from authenticated context only; foreign ids behave as absent; '
                                     'storage/registries keyed by owner_id',
                  'notes': 'Literal substring search (no regular expressions) on a bounded worker; files > '
                           'FS_SEARCH_MAX_FILE_BYTES skipped; matches arrive as search_match events on the '
                           'subscription stream; at most FS_SEARCH_MAX_CONCURRENT per owner.'},
                 {'name': 'fs_watch.search_cancel',
                  'workstream': 'W7',
                  'item': 'G2',
                  'surface': 'client_business_v13',
                  'effect': 'control',
                  'admin': False,
                  'idempotency_required': True,
                  'expected_revision_required': False,
                  'switch': None,
                  'params_schema': {'type': 'object',
                                    'properties': {'search_id': {'type': 'string',
                                                                 'minLength': 1,
                                                                 'maxLength': 128,
                                                                 'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'}},
                                    'required': ['search_id'],
                                    'additionalProperties': False},
                  'result_schema': {'type': 'object',
                                    'properties': {'search_id': {'type': 'string',
                                                                 'minLength': 1,
                                                                 'maxLength': 128,
                                                                 'pattern': '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'},
                                                   'state': {'type': 'string',
                                                             'enum': ['running', 'completed', 'cancelled']}},
                                    'required': ['search_id', 'state'],
                                    'additionalProperties': False},
                  'errors': [{'code': 'INVALID_SCHEMA',
                              'http_status': 400,
                              'retry_safe': False,
                              'meaning': 'fix the request'},
                             {'code': 'BUSINESS_ACCESS_DENIED',
                              'http_status': 403,
                              'retry_safe': False,
                              'meaning': 'caller lacks access'},
                             {'code': 'HOST_NOT_READY',
                              'http_status': 503,
                              'retry_safe': True,
                              'meaning': 'feature switch off or dependency unavailable; retry after enabling'},
                             {'code': 'IDEMPOTENCY_CONFLICT',
                              'http_status': 409,
                              'retry_safe': False,
                              'meaning': 'same idempotency_key with different params'},
                             {'code': 'OUTCOME_UNKNOWN',
                              'http_status': 503,
                              'retry_safe': False,
                              'meaning': 'query state before any retry; never blind-retry'},
                             {'code': 'RESOURCE_NOT_FOUND',
                              'http_status': 404,
                              'retry_safe': False,
                              'meaning': 'absent or owned by another owner (indistinguishable)'}],
                  'cas': 'none',
                  'owner_isolation': 'owner from authenticated context only; foreign ids behave as absent; '
                                     'storage/registries keyed by owner_id',
                  'notes': 'Idempotent.'}],
     '$defs': {'FsEntry': {'type': 'object',
                           'properties': {'path': {'type': 'string',
                                                   'minLength': 1,
                                                   'maxLength': 4096,
                                                   'x-path-rule': 'workspace-relative POSIX path; reject '
                                                                  "absolute, '..' segments, NUL, leading '-', "
                                                                  'and any resolved target outside the confined '
                                                                  'root (symlinks resolved before the check)'},
                                          'kind': {'type': 'string', 'enum': ['file', 'dir', 'symlink', 'other']},
                                          'size': {'type': 'integer', 'minimum': 0},
                                          'mtime_ns': {'type': 'integer', 'minimum': 0}},
                           'required': ['path', 'kind', 'size', 'mtime_ns'],
                           'additionalProperties': False},
               'FsSnapshot': {'type': 'object',
                              'properties': {'entries': {'type': 'array',
                                                         'items': {'$ref': '#/$defs/FsEntry'},
                                                         'maxItems': 5000},
                                             'truncated': {'type': 'boolean'}},
                              'required': ['entries', 'truncated'],
                              'additionalProperties': False},
               'FsChange': {'type': 'object',
                            'properties': {'op': {'type': 'string', 'enum': ['created', 'modified', 'deleted']},
                                           'path': {'type': 'string',
                                                    'minLength': 1,
                                                    'maxLength': 4096,
                                                    'x-path-rule': 'workspace-relative POSIX path; reject '
                                                                   "absolute, '..' segments, NUL, leading '-', "
                                                                   'and any resolved target outside the confined '
                                                                   'root (symlinks resolved before the check)'},
                                           'kind': {'type': 'string',
                                                    'enum': ['file', 'dir', 'symlink', 'other']},
                                           'size': {'type': 'integer', 'minimum': 0},
                                           'mtime_ns': {'type': 'integer', 'minimum': 0}},
                            'required': ['op', 'path', 'kind'],
                            'additionalProperties': False},
               'FsSearchMatch': {'type': 'object',
                                 'properties': {'path': {'type': 'string',
                                                         'minLength': 1,
                                                         'maxLength': 4096,
                                                         'x-path-rule': 'workspace-relative POSIX path; reject '
                                                                        "absolute, '..' segments, NUL, leading "
                                                                        "'-', and any resolved target outside "
                                                                        'the confined root (symlinks resolved '
                                                                        'before the check)'},
                                                'line': {'type': 'integer', 'minimum': 0},
                                                'preview': {'type': 'string', 'minLength': 0, 'maxLength': 512}},
                                 'required': ['path', 'line', 'preview'],
                                 'additionalProperties': False},
               'FsEvent': {'type': 'object',
                           'properties': {'seq': {'type': 'integer', 'minimum': 0},
                                          'kind': {'type': 'string',
                                                   'enum': ['snapshot', 'delta', 'search_match', 'overflow']},
                                          'epoch': {'type': 'integer', 'minimum': 0},
                                          'changes': {'type': 'array',
                                                      'items': {'$ref': '#/$defs/FsChange'},
                                                      'maxItems': 500},
                                          'match': {'$ref': '#/$defs/FsSearchMatch'},
                                          'search_id': {'type': 'string', 'minLength': 0, 'maxLength': 128},
                                          'reason': {'type': 'string', 'minLength': 0, 'maxLength': 64}},
                           'required': ['seq', 'kind', 'epoch'],
                           'additionalProperties': False}},
     'limits': {'module': 'agent_py_agent/agent/business_spaces/gap158_limits.py',
                'constants': [{'name': 'LLM_GATEWAY_TEST_MAX_OUTPUT_TOKENS', 'value': 16, 'used_by': 'W1'},
                              {'name': 'LLM_RECORDS_METADATA_MAX_BYTES', 'value': 4096, 'used_by': 'W1'},
                              {'name': 'LLM_RECORDS_AGGREGATE_DEFAULT_WINDOW_SECONDS',
                               'value': 604800,
                               'used_by': 'W1'},
                              {'name': 'LLM_RECORDS_AGGREGATE_MAX_WINDOW_SECONDS',
                               'value': 2678400,
                               'used_by': 'W1'},
                              {'name': 'LLM_RECORDS_AGGREGATE_MAX_MODELS', 'value': 200, 'used_by': 'W1'},
                              {'name': 'LLM_RECORDS_PRUNE_BATCH_ROWS', 'value': 500, 'used_by': 'W1'},
                              {'name': 'OPENAI_COMPAT_MAX_MESSAGES', 'value': 512, 'used_by': 'W1'},
                              {'name': 'OPENAI_COMPAT_STREAM_CHUNK_CHARS', 'value': 2048, 'used_by': 'W1'},
                              {'name': 'POLICY_RULES_MAX_PER_OWNER', 'value': 500, 'used_by': 'W2'},
                              {'name': 'POLICY_PENDING_MAX_PER_OWNER', 'value': 200, 'used_by': 'W2'},
                              {'name': 'POLICY_HISTORY_SEGMENT_BYTES', 'value': 4194304, 'used_by': 'W2'},
                              {'name': 'POLICY_HISTORY_MAX_SEGMENTS', 'value': 8, 'used_by': 'W2'},
                              {'name': 'POLICY_HISTORY_SCAN_MAX_RECORDS', 'value': 5000, 'used_by': 'W2'},
                              {'name': 'POLICY_TASK_SUMMARY_SCAN_RECORDS', 'value': 2000, 'used_by': 'W2'},
                              {'name': 'SCOPE_RULES_MAX_PER_OWNER', 'value': 500, 'used_by': 'W2'},
                              {'name': 'SCOPE_TASK_RULES_MAX_PER_TASK', 'value': 100, 'used_by': 'W2'},
                              {'name': 'POLICY_JUDGE_WORKERS', 'value': 2, 'used_by': 'W2'},
                              {'name': 'SIDE_QUESTIONS_MAX_PER_CONVERSATION', 'value': 50, 'used_by': 'W3'},
                              {'name': 'SIDE_QUESTIONS_MAX_CONCURRENT_PER_OWNER', 'value': 2, 'used_by': 'W3'},
                              {'name': 'SIDE_QUESTION_WORKERS', 'value': 4, 'used_by': 'W3'},
                              {'name': 'SIDE_QUESTION_EVENT_RING', 'value': 256, 'used_by': 'W3'},
                              {'name': 'SIDE_QUESTION_CONTEXT_MAX_MESSAGES', 'value': 40, 'used_by': 'W3'},
                              {'name': 'SIDE_QUESTION_CONTEXT_MAX_CHARS', 'value': 120000, 'used_by': 'W3'},
                              {'name': 'AGENT_PROMPT_HISTORY_MAX_PER_ROLE', 'value': 20, 'used_by': 'W4'},
                              {'name': 'PROMPT_TRIGGERS_MAX_PER_ROLE', 'value': 32, 'used_by': 'W4'},
                              {'name': 'SKILL_ZIP_MAX_COMPRESSION_RATIO', 'value': 100, 'used_by': 'W5'},
                              {'name': 'SKILL_PACKAGE_FILE_MAX_BYTES', 'value': 1048576, 'used_by': 'W5'},
                              {'name': 'CUSTOM_TOOLS_MAX_PER_OWNER', 'value': 50, 'used_by': 'W5'},
                              {'name': 'CUSTOM_TOOLS_PROBE_TIMEOUT_SECONDS', 'value': 5, 'used_by': 'W5'},
                              {'name': 'NOTIFY_CHANNELS_MAX_PER_OWNER', 'value': 50, 'used_by': 'W6'},
                              {'name': 'NOTIFY_DRAIN_BATCH', 'value': 20, 'used_by': 'W6'},
                              {'name': 'NOTIFY_WORKERS', 'value': 2, 'used_by': 'W6'},
                              {'name': 'OPS_UPDATE_LOG_RING', 'value': 2000, 'used_by': 'W6'},
                              {'name': 'FS_WATCH_MAX_SUBSCRIPTIONS_PER_OWNER', 'value': 8, 'used_by': 'W7'},
                              {'name': 'FS_WATCH_MAX_ENTRIES_PER_SCAN', 'value': 5000, 'used_by': 'W7'},
                              {'name': 'FS_WATCH_MIN_SCAN_INTERVAL_SECONDS', 'value': 1.0, 'used_by': 'W7'},
                              {'name': 'FS_WATCH_EVENT_RING', 'value': 1024, 'used_by': 'W7'},
                              {'name': 'FS_WATCH_IDLE_EXPIRY_SECONDS', 'value': 900, 'used_by': 'W7'},
                              {'name': 'FS_SEARCH_MAX_FILE_BYTES', 'value': 1048576, 'used_by': 'W7'},
                              {'name': 'FS_SEARCH_MAX_CONCURRENT', 'value': 2, 'used_by': 'W7'},
                              {'name': 'SCM_MAX_SUBSCRIPTIONS_PER_OWNER', 'value': 8, 'used_by': 'W7'},
                              {'name': 'SCM_MAX_STATUS_ENTRIES', 'value': 2000, 'used_by': 'W7'},
                              {'name': 'SCM_MAX_LOG_ENTRIES', 'value': 50, 'used_by': 'W7'},
                              {'name': 'SCM_MAX_PATHS_PER_ACTION', 'value': 200, 'used_by': 'W7'},
                              {'name': 'SCM_GIT_TIMEOUT_SECONDS', 'value': 15, 'used_by': 'W7'},
                              {'name': 'SCM_MIN_REFRESH_INTERVAL_SECONDS', 'value': 1.0, 'used_by': 'W7'},
                              {'name': 'ACP_MAX_SESSIONS_PER_OWNER', 'value': 4, 'used_by': 'W8'},
                              {'name': 'ACP_EVENT_RING', 'value': 2048, 'used_by': 'W8'},
                              {'name': 'ACP_PROBE_TIMEOUT_SECONDS', 'value': 15, 'used_by': 'W8'},
                              {'name': 'ACP_TERMINATE_GRACE_SECONDS', 'value': 3.0, 'used_by': 'W8'},
                              {'name': 'WEB_TERMINAL_MAX_SESSIONS_PER_OWNER', 'value': 4, 'used_by': 'W9'},
                              {'name': 'WEB_TERMINAL_GRANT_TTL_SECONDS', 'value': 120, 'used_by': 'W9'},
                              {'name': 'WEB_TERMINAL_READ_MAX_BYTES', 'value': 65536, 'used_by': 'W9'},
                              {'name': 'PRESENCE_TTL_SECONDS', 'value': 30, 'used_by': 'W9'},
                              {'name': 'PRESENCE_MAX_MEMBERS_PER_DOC', 'value': 50, 'used_by': 'W9'},
                              {'name': 'DOC_STATE_MAX_BYTES', 'value': 262144, 'used_by': 'W9'}]}}


@pytest.fixture(scope='module')
# LLM: 直接导入生产模块，不能用内存限额掩盖 W0 缺失时的导入故障。
# 函数用途: 为全部回归取得真实 FS 实现。
def fs(contracts):
    return importlib.import_module('agent_py_agent.agent.business_spaces.gap158_w7_fs_watch')


class _EpochRepo:
    """只替代数据库持有者，不替代原 read_owner_epoch/activate_owner_epoch SQL。"""
    def __init__(self):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(':memory:', check_same_thread=False)
        self.conn.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)')
        self.conn.commit()

    @contextmanager
    def transaction(self):
        with self.lock, self.conn:
            yield self.conn


class _Clock:
    def __init__(self):
        self.now = 10000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds






def _error(code):
    return pytest.raises(HostAPIError, match=code)










































def _load_fs_variant(monkeypatch, limits):
    package = 'agent_py_agent.agent.business_spaces'
    monkeypatch.setitem(sys.modules, package + '.gap158_limits', limits)
    source = Path(__file__).parents[1] / 'agent/business_spaces/gap158_w7_fs_watch.py'
    name = package + '._fs_import_probe'
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def test_w0_limits_loaded_from_shared_module(monkeypatch, contracts):
    limits = types.ModuleType('agent_py_agent.agent.business_spaces.gap158_limits')
    values = {}
    for row in contracts['limits']['constants']:
        if row['name'].startswith(('FS_WATCH_', 'FS_SEARCH_')):
            values[row['name']] = row['value'] + 1
            setattr(limits, row['name'], values[row['name']])
    limits.FS_WATCH_MAX_GENERATION_ENTRIES = 50_000
    limits.FS_WATCH_MAX_OPEN_CURSORS = 64
    module = _load_fs_variant(monkeypatch, limits)
    assert {name: getattr(module, name) for name in values} == values
