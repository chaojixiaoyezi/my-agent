"""导回已发表的运行和晋升任务对；已合法恢复的运行保留当前散件。"""
from __future__ import annotations

import hashlib
import stat
from pathlib import Path

from ..common import step_looks
from ..common.nofollow_fs import read_bytes_snapshot_beneath
from ..common.strict_json import load_strict_json
from ..contracts.state_machine import REGISTERED_STATES
from . import fr_export_state as journal
from . import owner_state as state
from . import run_dir_pack as runs
from .fr_domain_registry import DOMAINS
from .fr_export_files import check_pending_link, read_loose_output
from .fr_export_old import OldReader, Probe
from .fr_export_state import RUN_DOMAINS, TASK_DOMAINS, Output, Page

_IDENTITY, _STATE, _TIMELINE = 'work/run_workspace.json', 'work/state.json', 'work/timeline.jsonl'
_SAME_RUN = ('schema_version', 'owner_id', 'owner_home', 'task_id', 'task_root', 'work_dir', 'output_dir',
             runs.RUN_PACK_ORIGIN_KEY)


def _loose(source, relative):
    try:
        # 同户 1208 导回实测：纯打包运行的中间目录本就不在；只确认初始缺席，不吞读中的路径变化。
        if state._legacy_source(source.root, relative, parents_only=True) is False:
            return None
        result = read_bytes_snapshot_beneath(source.root, tuple(relative.split('/')),
                                             max_bytes=state._OWNER_STATE_MAX_BYTES, require_dir_fd=True)
        if result is not None:
            state._legacy_source(source.root, relative, parents=result.parents, parents_only=True)
            state._private_source(result.stat)
    except (OSError, ValueError, state.OwnerStateError) as exc:
        raise journal.Refusal('RUN_SOURCE_UNREADABLE', source.watermark.domain, relative=relative) from exc
    if result is not None and stat.S_IMODE(result.stat.st_mode) != 0o600:
        raise journal.Refusal('RUN_SOURCE_UNREADABLE', source.watermark.domain, relative=relative)
    return result


def _object(source, relative, data):
    try:
        result = load_strict_json(data)
    except ValueError as exc:
        raise journal.Refusal('RUN_SOURCE_UNREADABLE', source.watermark.domain, relative=relative) from exc
    if not isinstance(result, dict):
        raise journal.Refusal('RUN_SOURCE_UNREADABLE', source.watermark.domain, relative=relative)
    return result


def _resumed_outputs(source, unit, store, step):
    name = source.watermark.domain
    run, files = unit['root'], unit['files']
    if step_looks.entry(source.root / run) is None:
        return None
    outputs = {}

    def path(member):
        return f'{run}/{member}'

    def observe(member):
        relative = path(member)
        row = _loose(source, relative)
        if row is not None:
            outputs[member] = Output(relative, row.stat.st_size, hashlib.sha256(row.content).hexdigest(),
                                     row.stat.st_mtime_ns)
        return row

    def present(member, row):
        if row is None:
            raise journal.Refusal('RUN_SOURCE_INCOMPLETE', name, relative=path(member))
        return row.content

    def packed(member):
        return journal.read_segment(store, path(member), files[member])[0]

    # 导回自己写出的部分散件仍和包同字节，不可把这类重入误判为恢复后的新权威。
    probes = {member: observe(member) for member in (_IDENTITY, _STATE, runs._TOOL_INDEX_MEMBER) if member in files}
    changed = False
    for member, row in probes.items():
        if row is not None:
            revision = journal.parse_revision(files[member])
            journal.need(revision, 'SOURCE_UNKNOWN', name)
            changed |= outputs[member].sha256 != revision[2]
    if not changed:
        return None

    original = _object(source, path(_IDENTITY), packed(_IDENTITY))
    current = _object(source, path(_IDENTITY), present(_IDENTITY, probes[_IDENTITY]))
    if any(not current.get(key) or current[key] != original.get(key) for key in _SAME_RUN):
        raise journal.Refusal('CONFLICT', name, relative=path(_IDENTITY))
    current_state = _object(source, path(_STATE), present(_STATE, probes[_STATE]))
    active = current.get('run_id'), current.get('request_id')
    status = current_state.get('status')
    if (not all(isinstance(value, str) and value for value in active)
            or current_state.get('task_id') != current['task_id']
            or current_state.get('primary_run_id') != active[0]
            or current_state.get('version') != 1
            or not isinstance(status, str) or status not in REGISTERED_STATES):
        raise journal.Refusal('CONFLICT', name, relative=path(_STATE))

    # 首次运行可只有身份和状态。原包有时间线时必须完整保留；换代仍须有宿主激活事件。
    changed_run = active != (original.get('run_id'), original.get('request_id'))
    if _TIMELINE in files or changed_run:
        before = packed(_TIMELINE) if _TIMELINE in files else b''
        timeline = present(_TIMELINE, observe(_TIMELINE))
        if not timeline.startswith(before):
            raise journal.Refusal('CONFLICT', name, relative=path(_TIMELINE))
    if changed_run:
        activation = dict(zip(('run_id', 'request_id'), active, strict=True), event_type='run_workspace_saved',
                          task_id=current['task_id'], owner_id=current['owner_id'], owner_home=current['owner_home'])
        events = (_object(source, path(_TIMELINE), line) for line in timeline[len(before):].splitlines())
        if not any(all(event.get(k) == v for k, v in activation.items()) for event in events):
            raise journal.Refusal('CONFLICT', name, relative=path(_TIMELINE))

    # 全域盘点先于写入；各阶段只读取本阶段成员，工具域另取当前索引登记的新包装和正文。
    members = set(files)
    index = runs._TOOL_INDEX_MEMBER
    if name == 'run_tool_output' and index in files:
        old_index = packed(index)
        current_index = present(index, probes[index])
        if not current_index.startswith(old_index):
            raise journal.Refusal('CONFLICT', name, relative=path(index))
        for line in current_index[len(old_index):].splitlines():
            entry = _object(source, path(index), line)
            if entry.get('kind') != 'tool_output':
                continue
            registered = entry.get('path')
            if not isinstance(registered, str):
                raise journal.Refusal('CONFLICT', name, relative=path(index))
            member = f'{runs._TOOL_OUTPUT_DIR}/{Path(registered).name}'
            if not (member.endswith('.json') and runs._tool_output_leaf(member) == 'file'
                    and registered == str(source.root / path(member))):
                raise journal.Refusal('CONFLICT', name, relative=path(index))
            wrapper = _object(source, path(member), present(member, observe(member)))
            members.add(member)
            if wrapper.get('artifact_format') == 'blob_v1':
                blob = str(Path(member).with_suffix('.blob'))
                if wrapper.get('content_blob') != Path(blob).name:
                    raise journal.Refusal('CONFLICT', name, relative=path(member))
                members.add(blob)
    selected = sorted(member for member in members if _run_stage(member) == (name, step))
    for member in selected:
        if member.endswith('.blob'):
            relative = path(member)
            # 合法续跑已实证会留下独立超过 8MiB 的正文；此页只核见证，不读入整个散件或补写旧包。
            try:
                existing = read_loose_output(source, relative)
            except (OSError, ValueError, state.OwnerStateError) as exc:
                raise journal.Refusal('RUN_SOURCE_UNREADABLE', name, relative=relative) from exc
            if existing is None:
                raise journal.Refusal('RUN_SOURCE_INCOMPLETE', name, relative=relative)
            outputs[member] = existing
        elif member not in outputs:
            present(member, observe(member))
    return tuple(outputs[member] for member in selected)


def _run_stage(member):
    if runs._tool_output_leaf(member):
        return 'run_tool_output', int(member == runs._TOOL_INDEX_MEMBER)
    if member == 'work/state.json':
        return 'run_workspace', 2
    return 'run_workspace', int(member == 'work/run_workspace.json')


def _output(source, store, key, revision):
    size, mtime, digest = journal.read_segment(store, key, revision, plan=source)
    source.locations[key] = store.stream, revision
    return Output(key, size, digest, mtime)


def page(source, stage, cursor):
    mark = source.watermark
    name = mark.domain
    step = DOMAINS[name].export_order.index(stage)
    after = '' if cursor == 0 else cursor
    with journal.session(source) as db:
        if name in RUN_DOMAINS:
            for key, _, unit, store, _ in journal.run_units(
                db, source.root, mark.owner, after, tools_only=name == 'run_tool_output',
                count_run=source.count_run if (name, step) == _run_stage(_IDENTITY) else None,
            ):
                resumed = _resumed_outputs(source, unit, store, step)
                if resumed is not None:
                    if resumed:
                        return Page(resumed, key, already_present=True)
                    continue
                outputs = tuple(_output(source, store, unit['root'] + '/' + member, rev)
                                for member, rev in unit['files'].items() if _run_stage(member) == (name, step))
                if outputs:
                    return Page(outputs, key, tuple(unit['dirs']))
        elif (name, step) in (('run_task', 1), ('run_history', 0)):
            for record, member in journal.task_pairs(db, source.root, mark.owner, after):
                key, revision, store = record[:3] if name == 'run_task' else member
                output = _output(source, store, key, revision)
                if name == 'run_task' and (info := step_looks.entry(source.root / key)) is not None:
                    if info.st_nlink == 2:
                        check_pending_link(db, source, output, journal.read_segment(store, key, revision)[0])
                        return Page((output,), key)
                    # 迟到写只放回任务，历史成员仍在包里。导回中断留下的原样副本沿用原计划。
                    row = _loose(source, key)
                    journal.need(row is not None, 'RUN_SOURCE_INCOMPLETE', name)
                    if not row.content:
                        source.placeholders[key] = row.stat
                        return Page((output,), key)
                    current = Output(key, row.stat.st_size, hashlib.sha256(row.content).hexdigest(), row.stat.st_mtime_ns)
                    if current != output:
                        before = record[3]
                        from ..conversation.models import ThreadTaskLink

                        after_link = _object(source, key, row.content)
                        try:
                            ThreadTaskLink.from_dict(after_link)
                        except (ValueError, TypeError, OverflowError) as exc:
                            raise journal.Refusal('RUN_SOURCE_UNREADABLE', name, relative=key) from exc
                        # 1208 改状态会丢弃它不认识的打包标记，晋升绑定的路径则必须相同。
                        if (any(after_link.get(k) != before.get(k) for k in ('task_id', 'thread_id', 'created_at'))
                                or after_link.get('task_path', '') != before.get('task_path', '')
                                or 'pack_origin' in after_link and after_link['pack_origin'] != before.get('pack_origin')):
                            raise journal.Refusal('CONFLICT', name, relative=key)
                        return Page((current,), key, already_present=True)
                return Page((output,), record[0])
    return Page((), None)


def body(source, output):
    stream, revision = source.locations[output.relative]
    store = journal.SegmentStore(source.root / journal.ARCHIVE, source.db, scope=source.watermark.owner, stream=stream)
    try:
        return journal.read_segment(store, output.relative, revision)[0]
    except (OSError, ValueError, TypeError, KeyError, journal.SegmentError) as exc:
        raise journal.Refusal('SOURCE_UNKNOWN', source.watermark.domain) from exc


def _arguments(source, release):
    # 从同一份已发表清单取旧读口的入口，绝不把日志里的任意路径交给子进程。
    mark = source.watermark
    with journal.session(source) as db:
        if mark.domain == 'run_tool_output':
            return [(str(source.root / unit['root'] / 'work'), runs._TOOL_INDEX_MEMBER in unit['files'])
                    for _, _, unit, _, _ in journal.run_units(db, source.root, mark.owner, '', tools_only=True)]
        if mark.domain == 'run_workspace':
            return [(str(source.root / unit['root'] / 'work'), unit['recorded_root'])
                    for _, _, unit, _, _ in journal.run_units(db, source.root, mark.owner, '')]
        index = TASK_DOMAINS.index(mark.domain)
        return [str(source.root / pair[index][0]) for pair in journal.task_pairs(db, source.root, mark.owner, '')]


_RUN = Probe('agent/user_space/home_runtime_query.py', """
def verify(old, paths):
    for work, recorded_root in paths:
        row = old._task_workspace_payload(Path(work) / 'state.json')
        if row['state_load_error'] or row['workspace_load_error'] or row['workspace']['task_root'] != recorded_root:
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
