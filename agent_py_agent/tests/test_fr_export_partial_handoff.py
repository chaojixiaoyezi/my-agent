"""An interrupted two-owner handoff must re-prove already read-back old files, never replace them."""
from __future__ import annotations

import pytest

from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as legacy
from agent_py_agent.tests import test_fr_export_all_domains as fixtures
from agent_py_agent.tests.test_fr_export_all_domains import toy as toy


@pytest.mark.parametrize('drift', (False, True))
def test_completed_owner_is_checked_when_another_owners_handoff_is_pending(toy, monkeypatch, capsys, drift):
    original = legacy._process
    lowered = []

    def pause(spec, fence, *, restore, **kw):
        result = original(spec, fence, restore=restore, **kw)
        if restore and not lowered:
            lowered.append(spec.root)
            raise InterruptedError('synthetic boundary after one generation was restored')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(legacy, '_process', pause)
        rc, _ = fixtures._run(capsys)
    assert rc == 1 and len(lowered) == 1 and control.pending(toy.home)
    root, = lowered
    assert fixtures.wiring.markers(root)[0] != '3'
    assert any(fixtures.wiring.markers(r)[0] == '3' for r in toy.roots)
    prior = {p: (p.stat().st_ino, p.read_bytes()) for r in toy.roots for p in fixtures._targets(r)}
    leaf = fixtures._targets(root)[0]
    if drift:
        leaf.write_bytes(b'changed synthetic file')
    rc, rows = fixtures._run(capsys)
    if drift:
        assert (rc, rows[-1].get('code'), rows[-1].get('domain')) == (1, 'EXPORT_DOMAIN_CONFLICT', fixtures.NAME)
        assert control.pending(toy.home) and leaf.read_bytes() == b'changed synthetic file'
        assert leaf.stat().st_ino == prior[leaf][0]
    else:
        assert (rc, rows[-1]['step']) == (0, 'handoff'), rows[-1]
        assert not control.pending(toy.home)
        assert all((p.stat().st_ino, p.read_bytes()) == before for p, before in prior.items())


def test_ordinary_but_undeclared_destination_is_not_a_catalog_grant(toy, monkeypatch, capsys):
    from dataclasses import replace
    from hashlib import sha256

    def unknown(source, stage, cursor):
        return toy.api.Page((toy.api.Output('unlisted-toy.json', 0, sha256(b'').hexdigest()),), None)

    adapter = replace(toy.adapter, page=unknown)
    monkeypatch.setattr(toy.api, 'EXPORTERS', toy.api.registry(((fixtures.NAME, adapter),)))
    rc, rows = fixtures._run(capsys)
    assert (rc, rows[-1].get('code'), rows[-1].get('domain')) == (
        1, 'EXPORT_DOMAIN_TARGET_UNSUPPORTED', fixtures.NAME)
    assert not toy.events and not control.pending(toy.home)
    assert not any((r / 'unlisted-toy.json').exists() for r in toy.roots)
