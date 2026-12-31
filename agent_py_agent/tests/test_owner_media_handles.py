"""附件只用受控文件句柄。拒绝用例不需要任何目录外的文件。"""
import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.inbound_images import InboundImagePreparation
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.conversation import input_media


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/u"])
def home(tmp_path, request):
    root = tmp_path / "data"
    root.mkdir()
    (tmp_path / "entry").symlink_to(root, target_is_directory=True)
    person = tmp_path / "entry" / request.param
    person.mkdir(parents=True)
    return person


@pytest.mark.parametrize("operation", ["download", "image", "bytes", "import"])
def test_private_media_reopens_at_owner(home, tmp_path, operation, monkeypatch):
    dest = input_media.owner_input_media_root(home)
    source = home / "sample.png"
    source.write_bytes(b"media")
    monkeypatch.setattr(feishu, "_fetch_feishu_resource", lambda *args: b"media")
    (home / "media").symlink_to(tmp_path / "absent", target_is_directory=True)
    actions = {
        "download": lambda: feishu._fetch_media_to_dir("m", {"file_key": "f"}, dest, ""),
        "image": lambda: InboundImagePreparation(64, 2, 100).import_download(dest / "sample.png"),
        "bytes": lambda: input_media.import_input_media_bytes(b"media", dest),
        "import": lambda: input_media.import_input_media(source, dest),
    }
    with pytest.raises(NoFollowPathError) as refused:
        actions[operation]()
    assert not (tmp_path / "absent").exists()
    assert source.read_bytes() == b"media" and (home / "media").is_symlink()
    assert "链接" in str(refused.value)


def test_upload_allows_local_alias_and_rejects_unbound_parent(home, tmp_path, monkeypatch):
    project = home / "project"
    project.mkdir()
    (project / "note.txt").write_bytes(b"text")
    alias = home / "link"
    alias.symlink_to(project, target_is_directory=True)
    received = []
    monkeypatch.setattr(feishu, "_upload_feishu_bytes", lambda data, *args: received.append(data))
    feishu._upload_feishu(alias / "note.txt", "file", {}, "")
    alias.unlink()
    alias.symlink_to(tmp_path / "absent", target_is_directory=True)
    if home.parts[-2:] == ("local", "main"):  # 管理员的链接可以指到别处的项目；那里没有这个文件，就没有东西可发
        assert feishu._upload_feishu(alias / "note.txt", "file", {}, "") is None
    else:
        with pytest.raises(NoFollowPathError, match="链接"):
            feishu._upload_feishu(alias / "note.txt", "file", {}, "")
    assert received == [b"text"]


@pytest.mark.parametrize("operation", ["bytes", "import", "validate"])
def test_history_media_survives_removal_of_data_alias(home, tmp_path, operation):
    folder = input_media.owner_input_media_root(home)
    original = home / "image.png"
    original.write_bytes(b"test-media")
    if operation == "import":
        ref = input_media.import_input_media(original, folder)
    else:
        ref = input_media.import_input_media_bytes(b"test-media", folder, name=original.name)
    expected = folder.resolve() / ref["sha256"]
    if operation == "validate":
        saved = {**ref, "path": str(folder / ref["sha256"])}
        ref, = input_media.validate_input_media([saved], root=folder)
    messages = [{"role": "user", "content": input_media.input_media_blocks([ref])},
                {"role": "assistant", "content": "收到"}]
    assert input_media.project_input_media(messages, 1024) == messages
    (tmp_path / "entry").unlink()
    assert expected.read_bytes() == b"test-media"
    assert input_media.project_input_media(messages, 1024) == messages
    assert ref["path"] == str(expected)
    assert input_media.validate_input_media([ref], root=expected.parent) == (ref,)
