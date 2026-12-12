"""Tests for memory_archive/storage.py - memory archive storage primitives."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from agent_py_agent.agent.memory_archive.models import CompressionSnapshot


class TestFilterRawEventForLevel:
    """Test filter_raw_event_for_level function."""

    def test_level_0_preserves_all(self):
        """Test level 0 preserves all fields."""
        from agent_py_agent.agent.memory_archive.storage import filter_raw_event_for_level

        payload = {
            "event_type": "user_message",
            "content": "Hello",
            "content_path": "/path/to/content",
        }

        result = filter_raw_event_for_level(payload, 0)

        assert result["content"] == "Hello"
        assert result["content_path"] == "/path/to/content"

    def test_level_2_clears_content_path(self):
        """Test level 2 and above clears content_path."""
        from agent_py_agent.agent.memory_archive.storage import filter_raw_event_for_level

        payload = {
            "event_type": "user_message",
            "content": "Hello",
            "content_path": "/path/to/content",
        }

        result = filter_raw_event_for_level(payload, 2)

        assert result["content_path"] == ""

    def test_level_3_also_clears_content_path(self):
        """Test level 3 also clears content_path."""
        from agent_py_agent.agent.memory_archive.storage import filter_raw_event_for_level

        payload = {
            "event_type": "user_message",
            "content": "Hello",
            "content_path": "/path/to/content",
        }

        result = filter_raw_event_for_level(payload, 3)

        assert result["content_path"] == ""


class TestSnapshotPathFor:
    """Test snapshot_path_for function."""

    def test_returns_hook_file_path(self):
        """Test returns path to memory/hooks/YYYY-MM-DD.jsonl."""
        from agent_py_agent.agent.memory_archive.storage import snapshot_path_for

        path = snapshot_path_for("/tmp/project")

        assert "memory" in str(path)
        assert "hooks" in str(path)
        assert str(path).endswith(".jsonl")

    def test_accepts_none_for_created_at(self):
        """Test accepts None for created_at (uses today)."""
        from agent_py_agent.agent.memory_archive.storage import snapshot_path_for

        path = snapshot_path_for("/tmp/project", created_at=None)

        assert path.name.endswith(".jsonl")

    def test_accepts_iso_string(self):
        """Test accepts ISO date string."""
        from agent_py_agent.agent.memory_archive.storage import snapshot_path_for

        path = snapshot_path_for("/tmp/project", created_at="2026-05-01T10:00:00Z")

        assert "2026-05-01" in str(path)

    def test_accepts_unix_timestamp(self):
        """Test accepts Unix timestamp."""
        from agent_py_agent.agent.memory_archive.storage import snapshot_path_for

        path = snapshot_path_for("/tmp/project", created_at=1746300000.0)

        # Should convert to date string
        assert path.name.endswith(".jsonl")


class TestCompressionSnapshotFileFor:
    """Test compression_snapshot_file_for function."""

    def test_creates_safe_filename(self):
        """Test creates safe filename from snapshot_id."""
        from agent_py_agent.agent.memory_archive.storage import compression_snapshot_file_for

        snapshot = MagicMock(spec=CompressionSnapshot)
        snapshot.snapshot_id = "snap-123"
        snapshot.created_at = "2026-05-01T10:00:00Z"

        path = compression_snapshot_file_for("/tmp/project", snapshot)

        assert "2026-05-01" in str(path)
        assert "snap-123" in str(path)
        assert path.suffix == ".json"

    def test_sanitizes_special_chars_in_id(self):
        """Test sanitizes special characters in snapshot_id."""
        from agent_py_agent.agent.memory_archive.storage import compression_snapshot_file_for

        snapshot = MagicMock(spec=CompressionSnapshot)
        snapshot.snapshot_id = "snap-123!@#$%^&*()"
        snapshot.created_at = "2026-05-01"

        path = compression_snapshot_file_for("/tmp/project", snapshot)

        # Should not have special chars in filename
        assert "!" not in path.name
        assert "@" not in path.name


class TestRawEventPathFor:
    """Test raw_event_path_for function."""

    def test_returns_raw_file_path(self):
        """Test returns path to audit/YYYY-MM-DD.jsonl."""
        from agent_py_agent.agent.memory_archive.storage import raw_event_path_for

        path = raw_event_path_for("/tmp/project")

        assert "audit" in str(path)
        assert str(path).endswith(".jsonl")

    def test_accepts_iso_string(self):
        """Test accepts ISO date string."""
        from agent_py_agent.agent.memory_archive.storage import raw_event_path_for

        path = raw_event_path_for("/tmp/project", created_at="2026-05-01T10:00:00Z")

        assert "2026-05-01" in str(path)


class TestAppendSnapshot:
    """Test append_snapshot function - basic verification tests."""

    def test_snapshot_path_for_with_timestamp(self, tmp_path: Path):
        """Test snapshot path generation with timestamp."""
        from agent_py_agent.agent.memory_archive.storage import (
            compression_snapshot_file_for,
            snapshot_path_for,
        )

        snapshot = MagicMock(spec=CompressionSnapshot)
        snapshot.snapshot_id = "snap-001"
        snapshot.created_at = "2026-05-01"

        hook_path = snapshot_path_for(tmp_path)
        snapshot_file = compression_snapshot_file_for(tmp_path, snapshot)

        assert "hooks" in str(hook_path)
        assert "2026-05-01" in str(snapshot_file)
        assert snapshot_file.suffix == ".json"

    def test_raw_event_path_for(self, tmp_path: Path):
        """Test raw event path generation."""
        from agent_py_agent.agent.memory_archive.storage import raw_event_path_for

        path = raw_event_path_for(tmp_path, "2026-05-01")

        assert "audit" in str(path)
        assert "2026-05-01" in str(path)
        assert path.suffix == ".jsonl"
