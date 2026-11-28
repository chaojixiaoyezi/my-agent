"""目录事务冷重放后，有限额 owner 仍可沿实际账本继续增长。"""
import errno
import json

import pytest

from agent_py_agent.agent.conversation import business_receipt_rows
from agent_py_agent.tests.test_opus_pro_g2_managed_user_quota import (
    _create,
    _finite_user,
    _ledger,
    _reconcile,
    _service,
)


@pytest.mark.parametrize("recover", [False, True], ids=["normal", "recover"])
def test_catalog_journal_reset_preserves_quota_authority(tmp_path, monkeypatch, recover):
    owner = _finite_user(tmp_path)
    _reconcile(owner)
    service, actor = _service(owner)
    space_id = _create(service, actor, "原空间", "create-original")["space_id"]

    def update():
        return service.update(space_id, {"purpose": "已提交"}, actor=actor, expected_revision=0, idempotency_key="one-update")

    if recover:
        write = business_receipt_rows.write_bytes_atomic_beneath

        def fail_materialization(root, parts, raw):
            if parts == service.state_parts:
                raise OSError(errno.EIO, "目录物化失败")
            return write(root, parts, raw)

        with monkeypatch.context() as patch:
            patch.setattr(business_receipt_rows, "write_bytes_atomic_beneath", fail_materialization)
            with pytest.raises(OSError) as error:
                update()
        assert error.value.errno == errno.EIO
        assert service.get(space_id, actor=actor)["space"]["purpose"] == "已提交"
        service, actor = _service(owner)

    result = update()
    assert result["space"]["purpose"] == "已提交" and result["space"]["revision"] == 1
    assert update() == result and json.loads(service.state_path.read_bytes())["revision"] == 2
    assert owner.joinpath(*business_receipt_rows.ReceiptRows(service).journal).read_bytes() == b'{}\n'
    ledger = _ledger(owner)
    assert ledger["usage_authoritative"] is True and ledger["dirty_since"] is None
    assert _create(service, actor, "下次增长", "next-create")["state"] == "active"
    assert _ledger(owner)["usage_authoritative"] is True
