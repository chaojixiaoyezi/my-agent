"""通过真实业务 HTTP 和实际 nofollow 写入验证注册表发表的失败边界。"""
from __future__ import annotations

import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.directory_lock import locked_private_directory
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_quota_payload
from agent_py_agent.tests.test_mega_business_api_actions import native_http as native_http
from agent_py_agent.tests.test_mega_business_api_actions import native_request


def _upload(http, space_id, key, data, *, filename='original.txt'):
    boundary = 'r2-media-boundary'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="space_id"\r\n\r\n{space_id}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="idempotency_key"\r\n\r\n{key}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    status, _, raw = native_request(http, 'POST', '/client/business/artifacts', raw=body,
        headers={'Content-Type': 'multipart/form-data; boundary=' + boundary})
    return status, json.loads(raw)


def _download(http, artifact):
    path = ('/client/business/artifacts/' + artifact['artifact_id']
        + '/content?version_ref=' + artifact['version_ref'])
    return native_request(http, 'GET', path)












@pytest.mark.parametrize('caller', ['artifact', 'group', 'observed'])
def test_default_callers_still_append_even_with_business_labels(tmp_path, monkeypatch, caller):
    root = tmp_path / 'business_upload'
    root.mkdir()
    path = root / 'business_upload.blob'
    path.write_bytes(b'ordinary')
    real_append = registry.append_text_beneath
    appended = []

    def observe_append(*args, **kwargs):
        appended.append(args[2])
        return real_append(*args, **kwargs)

    monkeypatch.setattr(registry, 'append_text_beneath', observe_append)
    request = registry.ArtifactRegistration(root, path, artifact_id='original-identity',
        status='ready', source='business_upload')

    def register_default():
        if caller == 'observed':
            return registry.register_observed_artifact(request, observed_sha256='trusted', observed_size_bytes=8)
        if caller == 'group':
            return registry.register_artifact_group(registry.ArtifactGroupRegistration(root, [path],
                artifact_id=request.artifact_id, source=request.source))
        return registry.register_artifact(request)

    first = register_default()
    ledger = registry.registry_path(root)
    before, identity = ledger.read_bytes(), ledger.stat().st_ino
    second = register_default()
    assert isinstance(first, registry.ArtifactRegistryRecord)
    assert isinstance(second, registry.ArtifactRegistryRecord)
    assert first.artifact_id == second.artifact_id == request.artifact_id
    assert len(appended) == 2
    assert ledger.stat().st_ino == identity
    assert before == appended[0].encode('utf-8')
    assert ledger.read_bytes() == before + appended[1].encode('utf-8')


def test_atomic_observed_publication_preserves_exact_old_bytes_and_row_encoding(tmp_path):
    root = tmp_path / 'workspace'
    root.mkdir()
    path = root / 'original.txt'
    path.write_bytes(b'original')
    registry.register_artifact(registry.ArtifactRegistration(root, path, artifact_id='original'))
    ledger = registry.registry_path(root)
    before = b' \n' + ledger.read_bytes() + b'\n'
    ledger.write_bytes(before)
    request = registry.ArtifactRegistration(root, root / 'unopened.txt', artifact_id='observed',
        status='ready', metadata={'中文': '原样保留'})
    with locked_private_directory(root, lock_name='.business-artifacts.lock'):
        record = registry.register_observed_artifact(request, observed_sha256='trusted-observation',
            observed_size_bytes=42, atomic_publish=True)
    line = (json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    assert ledger.read_bytes() == before + line
    assert record.sha256 == 'trusted-observation' and record.size_bytes == 42
    assert not Path(record.path).exists()
