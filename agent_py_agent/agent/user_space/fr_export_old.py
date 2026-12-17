"""Exact-release readback; absence of an authenticated offline tree never authorizes handoff."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import fr_export_state as journal

_NAMES = dict(zip(journal._RELEASES, ('20261208.1', '20261217.1'), strict=True))


@dataclass(frozen=True)
class Probe:
    # Registered source code only, never built from a DB row, request, or CLI text. The module must
    # also be in this domain's reader list for this release. check defines verify(old, arguments).
    module: str       # e.g. agent/user_space/context_bundle_artifacts.py
    check: str


@dataclass(frozen=True)
class OldReader:
    intranet: Probe
    previous: Probe
    arguments: Callable  # (Source, exact release) -> JSON values; None is an explicit refusal.

    def probe(self, release):
        return self.intranet if release == journal._RELEASES[0] else self.previous


_DRIVER = """
import importlib, json, sys
from pathlib import Path
module, arguments, challenge = json.load(sys.stdin)
old = importlib.import_module('agent_py_agent.' + module[:-3].replace('/', '.'))
if Path(old.__file__).resolve() != Path.cwd() / 'agent_py_agent' / module:
    raise SystemExit(3)
"""
_ATTEST = """
if verify(old, arguments) is not True:
    raise SystemExit(4)
sys.stdout.write(challenge)
"""


class FrozenReaders:
    def __init__(self):
        self.scratch = None
        self.trees = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.scratch is not None:
            self.scratch.cleanup()

    def _tree(self, release):
        if release in self.trees:
            return self.trees[release]
        if self.scratch is None:
            self.scratch = tempfile.TemporaryDirectory(prefix='fr-export-readback-')
        parent = Path(self.scratch.name)
        tree = parent / release
        tree.mkdir(mode=0o700)
        home = parent / 'home'
        home.mkdir(mode=0o700, exist_ok=True)
        tmp = parent / 'tmp'
        tmp.mkdir(mode=0o700, exist_ok=True)
        env = {'PATH': os.defpath, 'HOME': str(home), 'TMPDIR': str(tmp), 'MY_AGENT_HOME': str(home / 'data'),
               'PYTHONPATH': str(tree), 'PYTHONNOUSERSITE': '1', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0'}
        repo = Path(__file__).resolve().parents[3]
        if not (repo / '.git').exists():
            raise ValueError('no local frozen release source')
        bundle = parent / (release + '.tar')
        with bundle.open('xb') as stream:
            subprocess.run(['git', '-c', 'protocol.allow=never', 'archive', '--format=tar', release,
                            'agent_py_agent/__init__.py', 'agent_py_agent/agent', 'agent_py_agent/cli',
                            'agent_py_agent/config', 'agent_py_agent/vendor'], cwd=repo, env=env, check=True,
                           stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.DEVNULL, timeout=90)
        with tarfile.open(bundle, mode='r:') as archived:
            if archived.pax_headers.get('comment') != release:
                raise ValueError('unverified release')
            archived.extractall(tree, filter='data')
        bundle.unlink()
        self.trees[release] = tree, env
        return tree, env

    def check(self, source, domain, old_reader):
        for release in journal._RELEASES:
            self.check_release(source, domain, old_reader, release)

    def check_release(self, source, domain, old_reader, release):
        name = source.watermark.domain
        journal.need(release in _NAMES, 'READBACK', name)
        try:
            probe = old_reader.probe(release)
            journal.need(probe.module in domain.readers_for(_NAMES[release]), 'READBACK', name)
            args = old_reader.arguments(source, release)
            journal.need(args is not None, 'READBACK', name)
            tree, env = self._tree(release)
            challenge = secrets.token_hex(32)
            request = json.dumps([probe.module, args, challenge], allow_nan=False).encode()
            child = subprocess.run([sys.executable, '-B', '-X', 'gil=0', '-c', _DRIVER + probe.check + _ATTEST],
                                   cwd=tree, env=env, input=request, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=90, check=False)
            journal.need(child.returncode == 0 and child.stdout == challenge.encode(), 'READBACK', name)
        except Exception as exc:
            raise journal.Refusal('READBACK', name) from exc
