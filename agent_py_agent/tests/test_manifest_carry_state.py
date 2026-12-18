"""The manifest reader’s private, per-thread carry starts empty without a file or a database."""

from agent_py_agent.agent.memory_store.migration_backup_pack import _manifest_local


def test_fresh_manifest_reader_has_no_carry():
    reader = type(_manifest_local)()
    assert reader.tail is None


def test_setting_and_clearing_carry_does_not_change_the_cold_default():
    reader = type(_manifest_local)()
    other = type(_manifest_local)()
    carry = (("fixture", "run", (1, 2), 7), b"part")
    reader.tail = carry
    assert reader.tail is carry
    assert other.tail is None
    reader.tail = None
    assert reader.tail is None
