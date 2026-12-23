"""文件归并兼容目录。纯数据，不是 storage_control.ENABLED，也不授权遍历、迁移或导回。

路径模板只描述已知旧位置，不是删除 glob。owner 是已经核实的物理目录，workspace 是其运行工作区，
store 是已经核实的原 local.db 所在目录，gateway 是原共享队列根（不在执行用户的工作区内）。
花括号是旧布局的变体；<...> 是原记录确定的分量，不是调用方给的路径。各域旧 JSON 等对应的普通
.lock 只在已排空并可重建时处理，不能复制活锁、PID 或活动 WAL。存在位、确切字节、原顺序、
旧读者使用的 mtime、撤销和未结义务均属于导回合同。业务行归原 K0 owner_state.sqlite3，
正文归原 local.db，追加流归已有帧格式；本注册表不创建这些存储，也不安装读者或写者。
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

from . import fr_reader_catalog as refs


@dataclass(frozen=True)
class KeyForm:
    name: str
    fields: tuple[str, ...]
    scope: str
    # 仅旧协议可显式为空的分量；未提供字段与提供原空值不同。
    allow_empty: tuple[str, ...] = ()


@dataclass(frozen=True)
class Domain:
    name: str
    scope: str
    key_fields: tuple[str, ...]
    sources: tuple[str, ...]
    readers: refs.Readers
    export_target: str
    export_order: tuple[str, ...]
    # 跨域先决项；同域的先叶后头次序见 export_order。
    export_after: tuple[str, ...] = ()
    # 集合头与其中成员不是同一对象；独立存在的 owner 清单尤其不能挂到任意工作区。
    forms: tuple[KeyForm, ...] = ()

    def __post_init__(self):
        if (not self.name or self.scope not in ('owner', 'workspace', 'store')
                or not isinstance(self.readers, refs.Readers) or not self.export_target
                or any(not seq or not all(isinstance(v, str) and v for v in seq)
                       for seq in (self.key_fields, self.sources, self.export_order))
                or len(set(self.key_fields)) != len(self.key_fields)):
            raise ValueError('FR_INCOMPLETE_DOMAIN_CONTRACT')
        names = {'object'}
        for form in self.forms:
            if (not form.name or form.name in names or form.scope not in ('owner', 'workspace', 'store')
                    or len(set(form.fields)) != len(form.fields)
                    or not all(isinstance(f, str) and f for f in form.fields)
                    or not set(form.allow_empty).issubset(form.fields)):
                raise ValueError('FR_INVALID_KEY_FORM')
            names.add(form.name)

    def key_form(self, kind: str) -> KeyForm:
        if kind == 'object':
            return KeyForm(kind, self.key_fields, self.scope)
        for form in self.forms:
            if form.name == kind:
                return form
        raise ValueError('FR_UNKNOWN_KEY_FORM')

    def readers_for(self, release: str) -> tuple[str, ...]:
        return self.readers.for_release(release)


def _paths(prefix: str, leaves: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(f'{prefix}/{leaf}' for leaf in leaves)


_BODIES = _paths('store', ('files/<rid>.txt', 'files/<bucket>/<rid>.txt',
                 'local.db:records.content_path', 'files/.dir-routing.json', '.files.dir-routing.json.lock'))
_CONV = 'workspace/conversations'
_HIST = f'{_CONV}/threads/task_history/<thread>'
_OWNER_CONV = ('owner/conversations', 'owner/workspace/runtime/workspaces/<scope>/conversations')
_ARCHIVE = 'owner/memory_archive'
_RUN = 'owner/runs/<day>/<run>/work'
_OLD_TASK = 'owner/tasks/<day>/<slug>/work'
_AUDIT = 'owner/audits/<audit_id>/work'
_RUN_LEAVES = ('state.json', 'run_workspace.json', 'task.yaml', 'timeline.jsonl', 'collab/blackboard.md',
               'collab/messages.jsonl', 'collab/findings.jsonl', 'refs/artifacts/manifest.json')
_BLOB_LEAVES = ('blobs/tool_outputs/index.jsonl', 'blobs/tool_outputs/<physical_leaf>')
# 这些域的键来自各族首次可信路由/业务索引。目录名或相同的 request_id 都不能替代这份归属。
ROOT_LOCK_DOMAIN = 'w_root_lock'
_DOMAINS = (
    Domain('w_short_body', 'store', ('record_id',), _BODIES, refs.SHORT_BODY, 'original_content_path',
           ('verified record + complete preview/hash', 'exact old content_path and bytes', 'old FTS/read coverage')),
    Domain('w_long_body', 'store', ('record_id',), _BODIES, refs.LONG_BODY, 'original_content_path',
           ('verified record + ordered body chunks', 'full bytes at original content_path', 'old FTS/read coverage')),
    Domain(ROOT_LOCK_DOMAIN, 'workspace', ('guard_kind', 'root_anchor'),
           _paths('workspace/subagents', ('.creation-roots/<bucket>/<digest>', '.creation-roots/<bucket>/<digest>.lock',
                  '.create-subagents.guard', '.create-subagents.guard.lock', '.creation-exclusive-generation.lock')),
           refs.ROOT_LOCK, 'original_subagent_workspace',
           ('quiesced root identity and pending obligations', 'per-root epoch and semantic presence',
            'workspace aggregate/exclusive epoch'), forms=(KeyForm('workspace_epoch', (), 'workspace'),)),
    Domain('d_bundle', 'workspace', ('business_day', 'stem'),
           _paths(f'{_ARCHIVE}/snapshots', ('tool_manifests/<sha>.json', 'context_bundles/<day>/<stem>.json',
                  'context_bundles/<day>/<stem>.md', 'context_bundles/<day>/latest_context_bundle.json',
                  'context_bundles/<day>/latest_context_bundle.md')), refs.BUNDLE, 'original_owner_snapshot_day',
           ('exact referenced tool manifests', 'same-revision JSON and Markdown pairs', 'same-day latest pair'),
           forms=(KeyForm('tool_manifest', ('sha256',), 'owner'), KeyForm('latest', ('business_day',), 'owner'))),
    Domain('f_fact', 'workspace', ('fact_directory',),
           _paths(_ARCHIVE, ('runtime_facts/<fact_directory>/task.json', '.runtime_facts.lifecycle.lock',
                  '.runtime_facts.latest-run-intent.json')), refs.FACT, 'original_owner_runtime_facts',
           ('all retained task.json bodies with original mtime', 'bounded latest-run-intent locator'),
           forms=(KeyForm('latest_locator', (), 'owner'), KeyForm('lifecycle_fence', (), 'owner'))),
    Domain('g_receipt', 'workspace', ('request_id', 'attempt', 'lease_epoch'),
           _paths('gateway', ('requests/{pending,processing,terminal,done,failed}/<request>.json',
                  'responses/<request>.json', 'requests/{processing,done,failed}/<request>.chunks.jsonl',
                  'turn_transitions/<digest>.transition.lock', 'projection_state/terminal_complete/<request>.json',
                  'projection_state/recovery_pending.sqlite3', 'gateway_requests.jsonl', 'history_index.sqlite3',
                  'history_transitions/history.transition.lock', 'terminal_closeout_intents/<bucket>/<hash>.json',
                  'input_receipts/<id>.json', 'input_receipts/by_turn/<turn_hash>/<request_hash>.json',
                  'archive/receipts-seg-<seq>.jsonl', 'archive/receipts-by-month/<month>/receipts-seg-<seq>.jsonl',
                  'archive/receipts-index.sqlite3', 'archive/segments/<segment>.jsonl', 'archive/terminal-segments.sqlite3')),
           refs.RECEIPT, 'shared_gateway',
           ('frozen route, attempts and unsettled obligations', 'canonical terminal bytes',
            'response plus original done OR failed projection', 'ordered chunks and offsets',
            'validated completion marker and pending/history coverage'),
           forms=(KeyForm('chunk', ('request_id', 'attempt', 'lease_epoch', 'offset'), 'workspace'),)),
    Domain('c_thread', 'workspace', ('thread_id',),
           _paths(_CONV, ('threads/<thread>.json', 'threads/.channel-<hash>.lock', 'threads/.<thread>.execution.lock',
                  'background_claims/<thread>.json', '.ledger_archive/claims/<name>', 'channel_bindings.json',
                  'user_latest_threads.json', '.threads-thread-list.sqlite3')), refs.THREAD, 'original_conversations',
           ('thread canonical bytes', 'claim/cancellation including archive', 'channel bindings and user latest heads'),
           ('c_message', 'c_usage', 'c_persona', 'run_history'),
           forms=(KeyForm('binding', ('channel', 'channel_conversation_id', 'channel_user_id'), 'workspace',
                          ('channel', 'channel_conversation_id', 'channel_user_id')),
                  KeyForm('user_latest', ('user_id',), 'workspace'), KeyForm('claim', ('thread_id',), 'workspace'))),
    Domain('c_message', 'workspace', ('thread_id', 'message_id'),
           _paths(f'{_CONV}/messages', ('<thread>.jsonl', '<thread>.manifest.json', 'archive/<thread>/seg-<seq>.jsonl',
                  'archive/<thread>/index/<leaf>', '.<thread>.jsonl.dedupe.sqlite3', '.<thread>.jsonl.positions.v1')),
           refs.MESSAGE, 'original_conversations',
           ('exact ordered segmented and hot bytes', 'manifest/coverage and history-repair debt', 'positions and dedupe'),
           forms=(KeyForm('transcript', ('thread_id',), 'workspace'),
                  KeyForm('segment', ('thread_id', 'sequence'), 'workspace'))),
    Domain('c_usage', 'workspace', ('thread_id', 'event_id'),
           _paths(_CONV, ('model_usage/<thread>.jsonl', 'model_usage/archive/<thread>/<leaf>',
                  'model_usage/.<thread>.jsonl.append-once.lock', 'model_usage/.<thread>-usage.sqlite3',
                  'model_usage/.owner-usage-index.sqlite3', '.model_usage_sources/sources.sqlite3')),
           refs.USAGE, 'original_conversations',
           ('exact ordered original usage events and archive', 'windows and once-only charge keys', 'owner/source indexes'),
           forms=(KeyForm('thread_ledger', ('thread_id',), 'workspace'), KeyForm('owner_coverage', (), 'workspace'))),
    Domain('c_persona', 'workspace', ('thread_id', 'persona_epoch'),
           _paths('owner/persona', ('thread_prefix/<thread>.json', 'thread_prefix_epoch.json', 'thread_prefix.lock', 'thread_prefix.lock.lock')),
           refs.PERSONA, 'original_owner_persona',
           ('frozen version, revocation and invalidation barrier', 'only still-visible thread prefix bytes'),
           forms=(KeyForm('revocation_barrier', (), 'owner'),)),
    # 422: 运行事实仅用上面的 f_fact 一域，不能出现第二个权威写源。
    Domain('run_workspace', 'workspace', ('run_key', 'incarnation_id', 'activation_id'),
           _paths(_RUN, _RUN_LEAVES) + _paths(_OLD_TASK, _RUN_LEAVES) + _paths(_AUDIT, _RUN_LEAVES),
           refs.RUN_WORKSPACE, 'original_run_work',
           ('original YAML, ordered timeline, collaboration and artifact manifest', 'original workspace identity',
            'original work/state.json and discovery visibility'), ('run_tool_output',)),
    Domain('run_tool_output', 'workspace', ('run_key', 'incarnation_id', 'blob_id'),
           _paths(_RUN, _BLOB_LEAVES) + _paths(_OLD_TASK, _BLOB_LEAVES) + _paths(_AUDIT, _BLOB_LEAVES),
           refs.RUN_TOOL_OUTPUT, 'original_run_work',
           ('exact still-referenced bodies and chunk boundaries', 'original index, offsets and generation')),
    Domain('run_wake', 'workspace', ('thread_id', 'wake_signal_id'),
           _paths('owner', ('runtime.db:kept_files', 'runtime.db:wake_locators',
                            'runtime.db:wake_root_locators', 'runtime.db:wake_meta'))
           + tuple(f'{root}/wake_queue/{{urgent,normal,handled,attempts,dedupe}}/<key>.json'
                   for root in (_CONV, *_OWNER_CONV))
           + _paths(f'{_CONV}/wake_queue', (
                  'quarantine/<leaf>', 'quarantine/{ledger,unreadable,replayed,archive}/<leaf>',
                  'task_responsibility.sqlite3', 'task_responsibility.guard', 'task_locks/<leaf>')),
           refs.RUN_WAKE,
           'original_conversations', ('frozen envelope, dedupe, attempts and obligations',
                                      'handled/quarantine and responsibility coverage', 'single installed pending location'),
           forms=(KeyForm('publication', ('thread_id', 'dedupe_key'), 'workspace'),
                  KeyForm('responsibility', ('thread_id', 'task_id'), 'workspace'))),
    Domain('run_task', 'workspace', ('task_id',),
           _paths(f'{_CONV}/tasks', ('<task>.json', '.<task>.transition.lock'))
           + tuple(f'{root}/tasks/<task>.json' for root in _OWNER_CONV), refs.RUN_TASK, 'original_conversations',
           ('original task link, owner and lifecycle evidence', 'task bytes and quiesced transition presence'),
           ('run_workspace',)),
    Domain('run_history', 'workspace', ('thread_id', 'task_id'),
           _paths(_HIST, ('members/<bucket>/<member_hash>.json', 'pages/<page>.json', 'index.json'))
           + tuple(f'{root}/threads/task_history/<thread>/members/<bucket>/<member_hash>.json'
                   for root in _OWNER_CONV),
           refs.RUN_HISTORY, 'original_conversations',
           ('members/positions including removed entries', 'ordered pages', 'committed history head'), ('run_task',),
           forms=(KeyForm('history_page', ('thread_id', 'page'), 'workspace'), KeyForm('head', ('thread_id',), 'workspace'))),
    Domain('run_scheduler', 'owner', ('schedule_id', 'occurrence'),
           _paths('owner/data/scheduler', ('archive/raw/{day,week}/<period>/history-<source-range>.jsonl',
                  'archive/<month>/history-<source-range>.jsonl', 'history.jsonl', 'history.index.v2.sqlite3',
                  'claim_clock.sqlite3', 'store.preimage.json', 'store.json')), refs.RUN_SCHEDULER, 'original_owner_scheduler',
           ('original archive and ordered history', 'history index and outstanding claims', 'schedule preimage and store'),
           ('run_history', 'run_wake'), forms=(KeyForm('schedule', ('schedule_id',), 'owner'),)),
    Domain('run_telemetry', 'owner', ('task_id', 'call_id'),
           _paths('owner/data/telemetry', ('task_calls/<task>.json', 'task_calls/<task>.rounds.jsonl', 'task_calls.sqlite3',
                  'task_calls_segments/day-<day>-<suffix>.jsonl', '.telemetry.lock')), refs.RUN_TELEMETRY,
           'original_owner_telemetry', ('legacy call/round bodies or existing sealed segments', 'verified owner call index')),
    # 主线与 1217.1 保留产物路径，已无旧执行引擎；1208 的步骤、发布账和准入标记仍是有效数据。
    Domain('run_legacy_workflow', 'owner', ('workflow_run_id',),
           _paths('owner/data/workflow_runs/<run>', ('artifacts/<leaf>', 'attempts/<step>.<attempt>.admitted',
                  'attempts/<step>.<reservation>.dispatch-admitted', 'steps/<step>.json', 'publication.sqlite3', 'run.json')),
           refs.RUN_LEGACY_WORKFLOW, 'original_owner_workflow_run',
           ('retained artifact bytes, admitted attempts and step records', 'consistent publication state', 'original run.json')),
    Domain('run_outbound', 'owner', ('channel', 'chat_id', 'channel_message_id'),
           _paths('owner/data/outbound_messages', ('<bucket>.json',)), refs.RUN_OUTBOUND, 'original_owner_outbound_bucket',
           ('original composite message key and first sent-at', 'matching owner bucket, without synthesizing a send')),
)

KEPT_FILES_DOMAIN = Domain(
    'kept_files', 'workspace', ('family', 'key'),
    _paths('gateway', (
        'gateway_state.sqlite3:kept_files',
        'input_receipts/<request>.json',
        'projection_state/terminal_complete/<request>.json',
        'responses/<request>.json',
        'requests/pending/<request>.json',
        'requests/processing/<request>.json',
        'requests/terminal/<request>.json',
        'requests/done/<request>.json',
        'requests/failed/<request>.json',
        'requests/done/<request>.chunks.jsonl',
        'requests/failed/<request>.chunks.jsonl',
    ))
    + _paths('owner', ('runtime.db:kept_files', 'runtime.db:tok_turns', 'runtime.db:tok_summary',
                       'data/context/calibration.json', 'memory_archive/tokens/<session>.json')),
    refs.RECEIPT, 'original_kept_files',
    ('exact kept file bytes and mtime_ns at original relative paths',),
)


def _registry(domains):
    entries = {d.name: d for d in domains}
    if len(entries) != len(domains):
        raise ValueError('FR_DUPLICATE_DOMAIN')
    ordered = set()
    while len(ordered) < len(entries):
        ready = {d.name for d in domains if d.name not in ordered and ordered.issuperset(d.export_after)}
        if not ready:
            raise ValueError('FR_UNRESOLVABLE_EXPORT_ORDER')
        ordered.update(ready)
    return MappingProxyType(entries)


DOMAINS = _registry(_DOMAINS)
