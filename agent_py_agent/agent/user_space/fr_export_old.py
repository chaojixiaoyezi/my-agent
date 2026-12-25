"""Exact-release readback in a source checkout, where the original programs can be taken from Git.

An installed package has no Git history and no sources. There the proof is the byte-for-byte check
that fr_export._verify makes of every returned file; that the original releases read these files is
proven before a release, by the same probes, in the checkout.
"""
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

_CHECKOUT = Path(__file__).resolve().parents[3]


class _FrozenSourceUnavailable(Exception):
    """No local authenticated archive could be obtained; distinct from a reader/data mismatch."""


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

    def check_outputs(self, readers, source, domain):
        for release in journal._RELEASES:
            readers.check_release(source, domain, self, release)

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

    def __exit__(self, _exc_type, _exc_value, _traceback):
        if self.scratch is not None:
            self.scratch.cleanup()

    def _tree(self, release):
        if release in self.trees:
            return self.trees[release]
        if self.scratch is None:
            self.scratch = tempfile.TemporaryDirectory(prefix='fr-export-readback-')
        parent = Path(self.scratch.name)
        tree = parent / release
        home = parent / 'home'
        home.mkdir(mode=0o700, exist_ok=True)
        tmp = parent / 'tmp'
        tmp.mkdir(mode=0o700, exist_ok=True)
        env = {'PATH': os.defpath, 'HOME': str(home), 'TMPDIR': str(tmp), 'MY_AGENT_HOME': str(home / 'data'),
               'PYTHONPATH': str(tree), 'PYTHONNOUSERSITE': '1', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0'}
        with tempfile.TemporaryFile(dir=parent) as stream:
            try:
                subprocess.run(['git', '-c', 'protocol.allow=never', 'archive', '--format=tar', release,
                                'agent_py_agent/__init__.py', 'agent_py_agent/agent', 'agent_py_agent/cli',
                                'agent_py_agent/config', 'agent_py_agent/vendor'], cwd=_CHECKOUT, env=env, check=True,
                               stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.DEVNULL, timeout=90)
            except (FileNotFoundError, subprocess.CalledProcessError) as exc:
                raise _FrozenSourceUnavailable from exc
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode='r:') as archived:
                if archived.pax_headers.get('comment') != release:
                    raise ValueError('unverified release')
                tree.mkdir(mode=0o700)
                archived.extractall(tree, filter='data')
        self.trees[release] = tree, env
        return tree, env

    def check(self, source, domain, old_reader):
        # The publishing path only accepts the mandatory two-release policy, never an optional reader.
        journal.need(type(old_reader) is OldReader, 'REGISTRY', source.watermark.domain)
        # 安装包里没有 Git 历史，取不出旧版程序。以前在这里拒绝，运行记录一打包（约一小时后）就退不回 1208。
        # 走到这里时每个写回的文件都已逐字节核对过；旧版读得懂这些文件，由发版前的测试用真正的旧版证明。
        if (_CHECKOUT / '.git').exists():
            old_reader.check_outputs(self, source, domain)

    def check_release(self, source, domain, old_reader, release):
        name = source.watermark.domain
        journal.need(release in journal._RELEASE_NAMES, 'READBACK', name)
        try:
            probe = old_reader.probe(release)
            journal.need(probe.module in domain.readers_for(journal._RELEASE_NAMES[release]), 'READBACK', name)
            args = old_reader.arguments(source, release)
            journal.need(args is not None, 'READBACK', name)
            tree, env = self._tree(release)
            challenge = secrets.token_hex(32)
            request = json.dumps([probe.module, args, challenge], allow_nan=False).encode()
            child = subprocess.run([sys.executable, '-B', '-X', 'gil=0', '-c', _DRIVER + probe.check + _ATTEST],
                                   cwd=tree, env=env, input=request, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=90, check=False)
            journal.need(child.returncode == 0 and child.stdout == challenge.encode(), 'READBACK', name)
        except _FrozenSourceUnavailable as exc:
            raise journal.Refusal('READBACK_SOURCE_MISSING', name, missing_release=release) from exc
        except Exception as exc:
            raise journal.Refusal('READBACK', name) from exc
