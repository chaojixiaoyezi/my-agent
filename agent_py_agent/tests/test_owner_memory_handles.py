"""用同一人的双名文件验证受管内容必须来自普通单链接文件。"""
import os

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.memory_routing._context_paths import _ReadTarget
from agent_py_agent.agent.memory_routing._context_reading import _read_authority_file
from agent_py_agent.agent.memory_routing.loader import load_memory_routes
from agent_py_agent.agent.memory_store import lessons
from agent_py_agent.agent.retrieval.text_vector_cache import TextVectorCache
from agent_py_agent.agent.retrieval.vector_store import VectorStore


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/u"])
def memory(tmp_path, request):
    folder = tmp_path / request.param / "memory"
    folder.mkdir(parents=True)
    return folder


def second_name(path, text):
    path.write_text(text, encoding="utf-8")
    os.link(path, path.with_suffix(".copy"))
    return path


def test_route_index_does_not_consume_shared_inode(memory):
    index = second_name(memory / "index.json", "[]")
    with pytest.raises(ValueError, match="链接"):
        load_memory_routes(index)
    index.with_suffix(".copy").unlink()
    assert load_memory_routes(index) == []


def test_authority_revalidates_selected_file(memory):
    item = second_name(memory / "detail.md", "正文")  # 用户文件可以有第二个名字
    target = _ReadTarget("id", item.name, item)
    section, receipt = _read_authority_file(target, max_chars_per_file=1024)
    assert "正文" in section and receipt["status"] == "read"
    item.unlink()
    item.symlink_to(item.with_suffix(".copy"))
    section, receipt = _read_authority_file(target, max_chars_per_file=1024)
    assert not section and receipt["status"] == "error"


def test_hot_reader_rejects_multiple_names(memory):
    with pytest.raises(NoFollowPathError):
        lessons._read_hot_records(second_name(memory / "memory-hot.md", "导航"))


def test_lesson_listing_skips_untrusted_record(memory):
    repository = lessons.LessonRepository(memory / "lessons", memory / "routing/INDEX.md")
    (memory / "migration.json").touch()
    second_name(memory / "lessons/note-12345678.md", "不参与解析")
    assert repository.list() == []


def test_projection_read_failure_is_local_and_recoverable(memory):
    path = second_name(memory / "memory_vectors.json", '{"x":{"vector":[1.0]}}')
    store = VectorStore(path)
    assert not store.ids()
    path.with_suffix(".copy").unlink()
    assert store.ids() == ["x"]


def test_text_cache_reports_unsafe_entry_then_recovers(memory):
    path = second_name(memory / "memory_text_vectors.json", '{"x":[1.0]}')
    cache = TextVectorCache(path)
    assert isinstance(cache.last_read_error, NoFollowPathError) and not cache.get(["x"])
    path.with_suffix(".copy").unlink()
    assert cache.get(["x"]) == {"x": [1.0]}


@pytest.mark.parametrize("operation", ["directory", "append"])
@pytest.mark.parametrize("scope", ["owners/local/main", "owners/providers/feishu/users/u"])
def test_first_owner_under_linked_data_root(tmp_path, scope, operation):
    from agent_py_agent.agent.common.nofollow_fs import ensure_private_dir
    from agent_py_agent.agent.memory_archive.storage import _append_verified_jsonl_records

    data = tmp_path / "disk"
    data.mkdir()
    entry = tmp_path / "store"
    entry.symlink_to(data, target_is_directory=True)
    home = entry / scope
    if operation == "directory":
        ensure_private_dir(home / "logs")
        assert (data / scope / "logs").is_dir()
    else:
        path = home / "memory_archive/audit/2026-12-01.jsonl"
        _append_verified_jsonl_records(path, [{"event_id": "ok"}], key="event_id")
        assert (data / path.relative_to(entry)).read_text() == '{"event_id": "ok"}\n'


@pytest.mark.parametrize("source", ["config", "project", "plugin"])
def test_load_at_authorized_directory_alias(tmp_path, memory, source):
    directory = tmp_path / "settings" if source == "config" else memory / "new"
    directory.mkdir()
    entry = directory.with_name("old")
    entry.symlink_to(directory, target_is_directory=True)
    if source == "plugin":
        from agent_py_agent.agent.plugin_package import read_plugin_package
        from agent_py_agent.tests.test_plugin_package import _bundle

        content = _bundle()
        (directory / "package.zip").write_bytes(content)
        assert read_plugin_package(entry / "package.zip").archive_bytes == content
    else:
        (directory / "index.json").write_text("[]")
        assert load_memory_routes(entry / "index.json") == []


def test_missing_route_index_names_the_file_once(memory):
    index = memory / "missing.md"
    with pytest.raises(ValueError, match="cannot read memory route index") as exc:
        load_memory_routes(index)
    assert str(exc.value).count(str(index)) == 1 and "不存在" in str(exc.value)
