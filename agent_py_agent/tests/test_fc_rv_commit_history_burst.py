"""普通历史连续到达两批：主账确认后，两组已满的可读副本都应发表。"""
import hashlib
import json

import pytest

from agent_py_agent.agent.gateway_parts import gateway_history_index as history
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root


@pytest.mark.parametrize(("count", "expected_pending"), [(64, 0), (65, 1)])
def test_two_full_history_groups_are_published_by_one_writer(tmp_path, count, expected_pending):
    index = history.GatewayHistoryIndex(gateway_paths_from_root(tmp_path))
    ids = [f"hist-{i:02d}" for i in range(count)]
    pending = []
    for ident in ids:
        payload = {"id": ident}
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        data = body.encode("utf-8")
        pending.append(history._Append(ident, payload, body, len(data) + 1, hashlib.sha256(data).hexdigest()))

    groups = iter(pending[i:i + 32] for i in range(0, count, 32))
    acknowledged = []
    with index._writer_connection() as conn:
        index._write_appends(conn, next(groups), lambda: next(groups, []), acknowledged.extend)
        assert [entry.request_id for entry, changed in acknowledged if changed] == ids
        assert [row[0] for row in conn.execute("SELECT request_id FROM history ORDER BY rowid")] == ids
        assert index._waiting_lines(conn) == expected_pending
    assert [json.loads(line)["id"] for line in index.paths.history.read_text().splitlines()] == ids[:64]
