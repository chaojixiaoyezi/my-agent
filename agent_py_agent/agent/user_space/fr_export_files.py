"""Publish only exact private regular leaves beneath the verified physical owner, never replace."""
from __future__ import annotations

import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path

from ..common import step_looks
from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath, publish_exclusive
from . import fr_export_state as journal
from . import owner_state as state
from . import storage_export as legacy


@contextmanager
def directory(source, relative, *, expected=None):
    levels, chain, fd = [], (), None
    with step_looks.managed_once(ExitStack) as stack:
        for depth, name in enumerate((source.root, *relative.split('/')[:-1])):
            slot, key = (directory, depth), (source.folders, chain, name)
            child, info = journal.held(stack, slot, key, lambda: os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd), source.folders)
            state._legacy_mode(info)
            levels.append((fd, name, state._identity(info)))
            fd, chain = child, (*chain, state._identity(info))
        if expected is not None and chain != expected:
            raise NoFollowPathError("managed directory identity changed")

        def check():
            for parent, name, identity in levels:
                now = os.stat(name, dir_fd=parent, follow_symlinks=False)
                state._legacy_mode(now)
                if state._identity(now) != identity or not stat.S_ISDIR(now.st_mode):
                    raise NoFollowPathError("managed directory identity changed")

        yield fd, chain, check
        step_looks.once((directory, chain), check)


def run_destinations(source, items, directories, *, publish):
    """只在清单和容量已核定后，从原日目录逐级放回该运行的目录，不复制旧锁。"""
    first, chain = items[0]
    run = '/'.join(first.relative.split('/')[:3])
    with directory(source, run, expected=chain) as (day, _, _check), ExitStack() as stack:
        parents = {str(Path(run).parent): (day, chain)}
        for subdir in sorted(directories, key=lambda d: (len(Path(d).parts), d)):
            path = Path(run) / subdir
            parent, ancestors = parents[str(path.parent)]
            if publish and legacy._stat(parent, path.name) is None:
                publish()
                _check()
                os.mkdir(path.name, 0o700, dir_fd=parent)
                os.fsync(parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            (source.folders or stack).callback(os.close, fd)
            info = os.fstat(fd)
            state._legacy_mode(info)
            if source.folders is not None:
                step_looks.remember_record((directory, len(ancestors)), (source.folders, ancestors, path.name), (fd, info))
            parents[str(path)] = (fd, (*ancestors, state._identity(info)))
        return [(item, parents[str(Path(item.relative).parent)][1]) for item, _ in items]


def _same_leaf(before, observed):
    return (os.path.samestat(before, observed)
            and before.st_mode == observed.st_mode and before.st_uid == observed.st_uid
            and before.st_nlink == observed.st_nlink and before.st_size == observed.st_size
            and before.st_mtime_ns == observed.st_mtime_ns and before.st_ctime_ns == observed.st_ctime_ns)


def _unchanged_digest(fd, leaf, initial):
    """用原父 FD 逐块核见证；读前后文件必须仍是同一份普通原件。"""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    h = hashlib.sha256()
    descriptor = os.open(leaf, flags, dir_fd=fd)
    try:
        if not _same_leaf(initial, os.fstat(descriptor)):
            raise NoFollowPathError("export file changed before reading")
        left = initial.st_size
        while left:
            block = os.read(descriptor, min(left, 1 << 20))
            if not block:
                raise NoFollowPathError("export file ended before its observed size")
            h.update(block)
            left -= len(block)
        final = os.fstat(descriptor)
        now = legacy._stat(fd, leaf)
        if now is None or not _same_leaf(initial, final) or not _same_leaf(initial, now):
            raise NoFollowPathError("export file changed during reading")
    finally:
        os.close(descriptor)
    return h.hexdigest()


def read_loose_output(source, relative):
    """只为本来就在旧位置的散件取大小、摘要与 mtime，不产生写出正文。"""
    if state._legacy_source(source.root, relative, parents_only=True) is False:
        return None
    parts = tuple(relative.split('/'))
    parents = []
    fd = open_directory_beneath(source.root, parts[:-1], require_dir_fd=True, observations=parents)
    try:
        leaf = parts[-1]
        initial = legacy._stat(fd, leaf)
        output = None
        if initial is not None:
            state._private_source(initial)
            if stat.S_IMODE(initial.st_mode) != 0o600:
                raise state.AccessDenied("OWNER_STATE_PERMISSION_DENIED")
            digest = _unchanged_digest(fd, leaf, initial)
            output = journal.Output(relative, initial.st_size, digest, initial.st_mtime_ns)
        state._legacy_source(source.root, relative, parents=tuple(parents), parents_only=True)
        return output
    finally:
        os.close(fd)


def matches(fd, output, previous=None):
    leaf = Path(output.relative).name
    initial = legacy._stat(fd, leaf)
    if initial is None:
        return False
    if (not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1 or initial.st_uid != os.geteuid()
            or stat.S_IMODE(initial.st_mode) != 0o600 or initial.st_size != output.size
            or output.mtime_ns is not None and initial.st_mtime_ns != output.mtime_ns):
        return False
    try:
        if previous is not None and _same_leaf(previous, initial):
            return initial
        return _unchanged_digest(fd, leaf, initial) == output.sha256 and initial
    # keep: EXPORT_DOMAIN_CONFLICT，读中身份变化，调用方记录冲突并保留原件。
    except NoFollowPathError:
        return False


def check_pending_link(db, source, output, body):
    """硬链接发布留下双名时，盘点只认本批已落盘的候选，清掉暂名仍由正式发布步骤负责。"""
    mark, relative = source.watermark, output.relative
    old = journal.read_intent(db, mark, 'file/' + journal.digest(relative))
    plan = journal.read_mark(db, mark)
    journal.need(old and old[0] == 'applied' and plan, 'RUN_SOURCE_UNREADABLE', mark.domain)
    saved = old[1]
    with directory(source, relative) as (fd, chain, verify):
        base = '.export-' + journal.digest([plan, mark.token, relative, chain[-1]])
        attempt = saved['attempt']
        journal.need(saved['binding'] == journal.digest([asdict(output), chain, plan])
                     and type(attempt) is int and 0 <= attempt <= legacy._EXPORT_TEMP_RETRY_COUNT,
                     'WATERMARK_CHANGED', mark.domain)
        item = legacy._File(relative, body, False, None, chain[-1], output.sha256)
        candidate = legacy._Candidate(legacy._attempt_name(base, attempt), tuple(saved['stamp']), False, attempt)
        legacy._verify_link(fd, item, candidate)
        verify()


def install_output(source, output, identity, *, content, check):
    """Ledger writes bracket each material effect; 419 retry policy never claims an unregistered temp."""
    mark = source.watermark
    if content is not None:
        body = content(source, output)
        journal.need(type(body) is bytes and len(body) == output.size and hashlib.sha256(body).hexdigest() == output.sha256,
                     'WATERMARK_CHANGED', mark.domain)
    with directory(source, output.relative, expected=identity) as (fd, chain, verify):
        parent = chain[-1]
        base = '.export-' + journal.digest([source.plan, mark.token, output.relative, parent])
        key = 'file/' + journal.digest(output.relative)
        binding = journal.digest([asdict(output), chain, source.plan])
        old = journal.get_intent(source, key)
        initial = {'binding': binding, 'attempt': 0, 'stamp': None,
                   'destination': [asdict(output), [list(pair) for pair in chain]]}
        if old is None:
            old = 'prepared', initial
        phase, saved = old
        journal.need(type(saved) is dict and saved.get('binding') == binding
                     and type(saved.get('attempt')) is int and 0 <= saved['attempt'] <= legacy._EXPORT_TEMP_RETRY_COUNT
                     and phase in ('prepared', 'applied', 'done'), 'WATERMARK_CHANGED', mark.domain)
        issue_relative = output.relative if content is None or mark.domain == 'run_workspace' else None

        def save(phase: str, fields: dict[str, object]) -> None:
            nonlocal old, saved
            data = {**saved, **fields}
            journal.put_intent(source, key, None if saved is initial else old, (phase, data))
            old, saved = (phase, data), data

        def conflict():
            save('prepared', {'conflict': True, 'reconciled': False})
            raise journal.Refusal('CONFLICT', mark.domain, relative=issue_relative)

        if saved.get('conflict') and not saved.get('reconciled'):
            # Keep the debt unless the authorized old path independently matches exactly.
            if not matches(fd, output):
                raise journal.Refusal('CONFLICT', mark.domain, relative=issue_relative)
            os.fsync(fd)
            verify()
            save('done', {'reconciled': True})
            return saved['attempt']

        if content is None:
            # 恢复后散件只作已有权威的核验；即使在盘点后消失，也不能从旧包补写。
            if not matches(fd, output):
                conflict()
            os.fsync(fd)
            verify()
            if old[0] != 'done':
                save('done', {})
            return saved['attempt']

        placeholder = source.placeholders.get(output.relative)
        item = legacy._File(output.relative, body, False, None, parent, output.sha256)
        while True:
            check()
            verify()
            attempt, stamp = saved['attempt'], saved['stamp']
            temp = legacy._attempt_name(base, attempt)
            candidate = legacy._Candidate(temp, tuple(stamp) if stamp else None, False, attempt)
            scratch = legacy._stat(fd, temp)
            final = legacy._stat(fd, Path(output.relative).name)
            if scratch is not None and scratch.st_nlink == 2 and stamp:
                # The only removable second name is the proven, already-linked candidate.
                legacy._finish_link(fd, item, candidate)
                os.fsync(fd)
                final = legacy._stat(fd, Path(output.relative).name)
            if placeholder is not None:
                if final is None or not _same_leaf(placeholder, final):
                    conflict()
            elif final is not None:
                if not matches(fd, output):
                    conflict()
                os.fsync(fd)
                verify()
                if old[0] != 'done':
                    save('done', {})
                return attempt
            if phase == 'done':
                conflict()
            if scratch is not None and stamp is None:
                # An interrupted write can have made this name, but did not record its identity.
                # Never adopt or remove it. Recompute every deterministic alternative via 419.
                legacy._private(scratch, 1)
                if attempt >= legacy._EXPORT_TEMP_RETRY_COUNT:
                    paths = [str(Path(output.relative).with_name(legacy._attempt_name(base, n)))
                             for n in range(attempt + 1) if legacy._stat(fd, legacy._attempt_name(base, n))]
                    raise legacy.TempAttemptsExhausted(paths)
                save('prepared', {'attempt': attempt + 1})
                continue
            if scratch is None:
                journal.need(stamp is None, 'CONFLICT', mark.domain)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(temp, flags, 0o600, dir_fd=fd), 'wb') as output_file:
                    os.fchmod(output_file.fileno(), 0o600)
                    output_file.write(body)
                    output_file.flush()
                    if output.mtime_ns is not None:
                        os.utime(output_file.fileno(), ns=(output.mtime_ns, output.mtime_ns))
                    os.fsync(output_file.fileno())
                    info = os.fstat(output_file.fileno())
                    legacy._private(info, 1)
                    journal.need(info.st_size == output.size
                                 and (output.mtime_ns is None or info.st_mtime_ns == output.mtime_ns),
                                 'OUTPUT_UNVERIFIED', mark.domain)
                    stamp = list(state._stamp(info, body))
                os.fsync(fd)
                save('applied', {'stamp': stamp})
                del item  # 已落稳的新文件只留身份到批末，重入的旧暂名才要用原文核对。
            break

        def publish(exc_type, _exc, _traceback):
            if exc_type is not None:
                return
            check()
            verify()
            if scratch is not None:
                legacy._check_temp(fd, item, candidate, links=1)
            else:
                legacy._require(_same_leaf(info, os.stat(temp, dir_fd=fd, follow_symlinks=False)), "TEMP_UNVERIFIED")
            from ..common.json_io import locked_json_path

            path = source.root / output.relative
            with locked_json_path(path, blocking=False) if placeholder is not None else nullcontext():
                if placeholder is not None:
                    check()
                    verify()
                    current = legacy._stat(fd, path.name)
                    if current is None or not _same_leaf(placeholder, current):
                        conflict()
                    os.unlink(path.name, dir_fd=fd)
                try:
                    publish_exclusive(temp, path.name, directory=fd)
                except FileExistsError:
                    conflict()
            legacy._sync_directory(fd, verify)
            save('done', {})
        source.folders.push(publish)
        return attempt
