"""Publish only exact private regular leaves beneath the verified physical owner, never replace."""
from __future__ import annotations

import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath
from . import fr_export_state as journal
from . import owner_state as state
from . import storage_export as legacy


@contextmanager
def directory(source, relative, *, expected=None):
    parts = tuple(relative.split('/')[:-1])
    observed = []
    state._legacy_source(source.root, relative, parents_only=True)
    fd = open_directory_beneath(source.root, parts, require_dir_fd=True, observations=observed,
                                expected_identities=expected)
    try:
        def check():
            os.close(open_directory_beneath(source.root, parts, require_dir_fd=True,
                                           expected_identities=tuple(observed)))
            state._legacy_source(source.root, relative, parents=tuple(observed), parents_only=True)
        check()
        yield fd, tuple(observed), check
        check()
    finally:
        os.close(fd)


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
                os.mkdir(path.name, 0o700, dir_fd=parent)
                os.fsync(parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            state._legacy_mode(info)
            parents[str(path)] = (fd, (*ancestors, state._identity(info)))
        return [(item, parents[str(Path(item.relative).parent)][1]) for item, _ in items]


def matches(fd, output):
    leaf = Path(output.relative).name
    initial = legacy._stat(fd, leaf)
    if initial is None:
        return False
    if (not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1 or initial.st_uid != os.geteuid()
            or stat.S_IMODE(initial.st_mode) != 0o600 or initial.st_size != output.size
            or output.mtime_ns is not None and initial.st_mtime_ns != output.mtime_ns):
        return False
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    h = hashlib.sha256()
    with os.fdopen(os.open(leaf, flags, dir_fd=fd), 'rb') as file:
        if not os.path.samestat(initial, os.fstat(file.fileno())):
            return False
        left = initial.st_size
        while left:
            block = file.read(min(left, 1 << 20))
            if not block:
                return False
            h.update(block)
            left -= len(block)
        final = os.fstat(file.fileno())
    now = legacy._stat(fd, leaf)
    return (now is not None and os.path.samestat(initial, now) and os.path.samestat(initial, final)
            and initial.st_ctime_ns == now.st_ctime_ns == final.st_ctime_ns and h.hexdigest() == output.sha256)


def install_output(source, output, identity, *, content, check):
    """Ledger writes bracket each material effect; 419 retry policy never claims an unregistered temp."""
    mark = source.watermark
    check()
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
            journal.put_intent(source, key, None, old)
        phase, saved = old
        journal.need(type(saved) is dict and saved.get('binding') == binding
                     and type(saved.get('attempt')) is int and 0 <= saved['attempt'] <= legacy._EXPORT_TEMP_RETRY_COUNT
                     and phase in ('prepared', 'applied', 'done'), 'WATERMARK_CHANGED', mark.domain)
        issue_relative = output.relative if content is None or mark.domain == 'run_workspace' else None

        def save(phase: str, fields: dict[str, object]) -> None:
            nonlocal old, saved
            data = {**saved, **fields}
            journal.put_intent(source, key, old, (phase, data))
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
            if final is not None:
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
                candidate = legacy._Candidate(temp, tuple(stamp), False, attempt)
            check()
            verify()
            legacy._check_temp(fd, item, candidate, links=1)
            try:
                legacy._publish_new(fd, item, candidate)
            except state.OwnerStateError as exc:
                if exc.code == 'OWNER_STATE_EXPORT_TARGET_REAPPEARED':
                    conflict()
                raise
            legacy._sync_directory(fd, verify)
            if not matches(fd, output):
                conflict()
            save('done', {})
            return attempt
