"""规范用户档案的私有目录新建与兼容复用。"""
import hashlib


def physical_snapshot(root):
    return {str(path.relative_to(root)): (path.stat().st_mode,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)
            for path in sorted(root.rglob('*'))}


def test_canonical_profile_keeps_original_directory_creation_and_reuse(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space.identity_store import ensure_canonical_user_profile
    home = SimpleNamespace(canonical_users_dir=tmp_path / 'canonical-users')
    profile = ensure_canonical_user_profile(home, 'synthetic')
    assert profile.parent.stat().st_mode & 0o777 == 0o700
    before = profile.read_bytes()
    profile.parent.chmod(0o755)
    assert ensure_canonical_user_profile(home, 'synthetic') == profile
    assert profile.read_bytes() == before and profile.parent.stat().st_mode & 0o777 == 0o755
