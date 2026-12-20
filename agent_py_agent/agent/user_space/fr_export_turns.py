"""只从已发表的运行清单和晋升任务对导回旧路径。容量盘点与导回共用同一份月段选择规则。"""
from __future__ import annotations

from . import fr_export_state as journal
from . import run_dir_pack as runs
from . import task_record_pack as tasks
from .fr_domain_registry import DOMAINS
from .fr_export_old import OldReader, Probe
from .fr_export_state import RUN_DOMAINS, TASK_DOMAINS, Output, Page


def _run_stage(member):
    if runs._tool_output_leaf(member):
        return 'run_tool_output', int(member == runs._TOOL_INDEX_MEMBER)
    if member == 'work/state.json':
        return 'run_workspace', 2
    return 'run_workspace', int(member == 'work/run_workspace.json')


def _output(store, key, revision):
    payload, mtime, digest = journal.read_segment(store, key, revision)
    return Output(key, len(payload), digest, mtime)


def page(source, stage, cursor):
    mark = source.watermark
    name = mark.domain
    step = DOMAINS[name].export_order.index(stage)
    after = '' if cursor == 0 else cursor
    with journal.session(source) as db:
        if name in RUN_DOMAINS:
            for key, _, unit, store in journal.run_units(db, source.root, mark.owner, after):
                outputs = tuple(_output(store, unit['root'] + '/' + member, rev)
                                for member, rev in unit['files'].items() if _run_stage(member) == (name, step))
                if outputs:
                    return Page(outputs, key, tuple(unit['dirs']))
        elif (name, step) in (('run_task', 1), ('run_history', 0)):
            for record, member in journal.task_pairs(db, source.root, mark.owner, after):
                key, revision, store = record if name == 'run_task' else member
                return Page((_output(store, key, revision),), record[0])
    return Page((), None)


def body(source, output):
    path = source.root / output.relative
    if source.watermark.domain in RUN_DOMAINS:
        return runs.read_packed_run_file(path)
    return tasks.read_packed_task_files((path,))[path].data


def _arguments(source, release):
    # 从同一份已发表清单取旧读口的入口，绝不把日志里的任意路径交给子进程。
    mark = source.watermark
    with journal.session(source) as db:
        if mark.domain == 'run_tool_output':
            return [(str(source.root / unit['root'] / 'work'), runs._TOOL_INDEX_MEMBER in unit['files'])
                    for _, _, unit, _ in journal.run_units(db, source.root, mark.owner, '')]
        if mark.domain == 'run_workspace':
            return [str(source.root / unit['root'] / 'work')
                    for _, _, unit, _ in journal.run_units(db, source.root, mark.owner, '')]
        index = TASK_DOMAINS.index(mark.domain)
        return [str(source.root / pair[index][0]) for pair in journal.task_pairs(db, source.root, mark.owner, '')]


_RUN = Probe('agent/user_space/home_runtime_query.py', """
def verify(old, paths):
    for work in map(Path, paths):
        row = old._task_workspace_payload(work / 'state.json')
        if row['state_load_error'] or row['workspace_load_error'] or row['workspace']['task_root'] != str(work.parent):
            return False
    return True
""")
_TOOL = Probe('agent/memory_archive/compact_tool_output_refs.py', """
def verify(old, paths):
    import hashlib
    from agent_py_agent.agent.memory_archive.artifact import reader
    for folder, indexed in paths:
        work = Path(folder)
        path = old.tool_output_root(work) / 'index.jsonl'
        if path != work / 'blobs/tool_outputs/index.jsonl':
            return False
        if not indexed:
            continue
        actual = old._scoped_tool_index_rows(work, {}, index_paths=(path,))
        with path.open('rb') as handle:
            for row, line in zip(actual, (raw for raw in handle if raw.strip()), strict=True):
                if row != json.loads(line):
                    return False
                if row.get('kind') == 'tool_output':
                    result = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(
                        root=work, artifact_ref=row['scoped_call_id'], max_chars=0, task_id=row['task_id'],
                        run_id=row['run_id'], request_id=row['request_id']))
                    if not result['ok'] or hashlib.sha256(result['content'].encode()).hexdigest() != row['sha256']:
                        return False
    return True
""")
_TASK = Probe('agent/conversation/store_tasks.py', """
def verify(old, paths):
    for path in map(Path, paths):
        row, error = old._read_task_link(path, path.stem)
        if error or row is None or row.thread_id != json.loads(path.read_bytes())['thread_id']:
            return False
    return True
""")
_HISTORY = Probe('agent/conversation/task_history.py', """
def verify(old, paths):
    for path in map(Path, paths):
        root = path.parents[2]
        row = json.loads(path.read_bytes())
        if not old._contains_member(root, old._read(root, ('index.json',)), row['task_id'], position=row['position']):
            return False
    return True
""")


def exporters(exporter):
    for name, probe in (('run_tool_output', _TOOL), ('run_workspace', _RUN),
                        ('run_task', _TASK), ('run_history', _HISTORY)):
        yield name, exporter('turn-segments-v1', page, body, OldReader(probe, probe, _arguments))
