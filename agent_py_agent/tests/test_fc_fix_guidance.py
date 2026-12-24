"""普通同用户插话和观察的持久化合同。"""
import pytest

from agent_py_agent.agent.conversation.guidance_pending_index import export_guidance_to_files
from agent_py_agent.agent.conversation.observation_index import export_observations_to_files
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_io import archive_ledger_file
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, put_kept


def test_archive_keeps_both_different_records_then_retires_identical_copy(tmp_path, caplog):
    owner = tmp_path / "home/owners/local/alice"
    src = owner / "conversations/channel_bindings.json"
    archive = src.parent / "archive"
    archive.mkdir(parents=True)
    dest = archive / src.name
    with kept_files.writable_process_scope(True):
        try:
            put_kept(src, b"new")
            dest.write_bytes(b"earlier archive")
            assert not archive_ledger_file(src, archive)
            assert "FileExistsError count=1" in caplog.text
            assert kept_bytes(src) == b"new" and dest.read_bytes() == b"earlier archive"
            dest.unlink()
            assert archive_ledger_file(src, archive)
            assert not kept_exists(src) and dest.read_bytes() == b"new"
            put_kept(src, b"new")
            assert archive_ledger_file(src, archive)
            assert not kept_exists(src) and dest.read_bytes() == b"new"
        finally:
            kept_files.close_connections(owner, scope="user")


def test_observation_mapping_export_owner_path_and_conflicting_copy(tmp_path):
    owner = tmp_path / "home/owners/local/alice"
    conv = owner / "conversations"
    conv.mkdir(parents=True)
    old = conv / "observation_handled.json"
    old.write_bytes(b"{incomplete")
    with kept_files.writable_process_scope():
        try:
            store = ConversationStore(conv)
            store.observations._index.ensure_obs_db_active()
            export_guidance_to_files(owner)
            assert not (conv / "guidance" / old.name).exists()
            old.write_bytes(b"newer standalone")
            with pytest.raises(ExceptionGroup, match="count=1"):
                export_observations_to_files(owner)
            assert old.read_bytes() == b"newer standalone"
            old.unlink()
            assert old in export_observations_to_files(owner)
            assert old.read_bytes() == b"{incomplete"
        finally:
            kept_files.close_connections(owner, scope="user")
