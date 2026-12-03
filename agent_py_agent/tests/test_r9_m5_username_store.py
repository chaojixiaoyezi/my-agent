"""飞书别名沿原密码库迁移，并与本地账户共享物理命名空间。"""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from agent.common.nofollow_fs import NoFollowPathError
from agent.plugin_host.errors import HostAPIError
from agent.session_lock.store import (
    CredentialSnapshot,
    CredentialUpdateError,
    SessionLockStore,
    normalize_login_username,
)
from agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent.user_space.local_user_store import LocalUserStore


def _db(root):
    return root / "session_lock" / "private_chat_locks.db"


def test_legacy_ro_and_idempotent_migration_keep_old_facts(tmp_path):
    path = _db(tmp_path)
    path.parent.mkdir()
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE private_chat_locks (
                user_id TEXT PRIMARY KEY, password_hash TEXT, last_activity_at REAL,
                updated_at REAL, card_nonce TEXT NOT NULL DEFAULT '', card_status TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute("INSERT INTO private_chat_locks VALUES ('ou_legacy', 'sentinel-secret', 30, 40, 'nonce', 'pending')")

    store = SessionLockStore.open_existing(tmp_path)
    snap = store.credential_snapshot("ou_legacy")
    assert snap == CredentialSnapshot("sentinel-secret", None, 0)
    assert "sentinel-secret" not in repr(snap)
    assert store.credential_snapshot("missing") == CredentialSnapshot(None, None, 0)
    assert store.login_username("ou_legacy") is None
    assert store.unlock_failure_state("ou_legacy", boot_id="host-boot", now=100) == (0, 0)
    assert store.user_id_for_login_username("legacy") is None
    with sqlite3.connect(path) as conn:
        assert "login_username" not in {row[1] for row in conn.execute("PRAGMA table_info(private_chat_locks)")}

    SessionLockStore.open_existing(tmp_path, read_only=False)
    SessionLockStore.open_existing(tmp_path, read_only=False)
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT password_hash,last_activity_at,updated_at,card_nonce,card_status,login_username,username_revision "
            "FROM private_chat_locks"
        ).fetchone() == ("sentinel-secret", 30, 40, "nonce", "pending", None, 0)
        conn.execute("UPDATE private_chat_locks SET login_username = 'Legacy' WHERE user_id = 'ou_legacy'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO private_chat_locks(user_id,login_username) VALUES ('ou_other','LEGACY')")
    assert store.user_id_for_login_username(" lEgAcY ") == "ou_legacy"


@pytest.mark.parametrize("name", ["admin", "main", "root", "system", "local", "feishu", "websoc", "apagent",
                                  "auditor", "ingest"])
def test_reserved_words_are_case_insensitive(name):
    with pytest.raises(CredentialUpdateError) as err:
        normalize_login_username(f"  {name.upper()}  ")
    assert err.value.code == "RESERVED_LOGIN_USERNAME"


@pytest.mark.parametrize("name", ["", "X", "A" * 33, "_user", "-user", ".user", "user/name", "user name",
                                  "Kate", "İdea", "用户", "my\x00name"])
def test_invalid_aliases_and_unicode_lookalikes(name):
    with pytest.raises(CredentialUpdateError) as err:
        normalize_login_username(name)
    assert err.value.code == "INVALID_LOGIN_USERNAME"


@pytest.mark.parametrize(("name", "expected"), [
    (" A.0_1- ", "a.0_1-"), ("1X", "1x"), ("A" * 32, "a" * 32), ("default", "default"), ("owner", "owner"),
])
def test_alias_grammar_accepts_exact_ascii_contract(name, expected):
    assert normalize_login_username(name) == expected


def test_atomic_failure_and_monotonic_alias_revision(tmp_path):
    store = SessionLockStore(_db(tmp_path))
    uid = "ou_first"
    initial = store.write_credentials(uid, login_username="Name", password_hash="hash1", record_activity=True)
    assert initial == CredentialSnapshot("hash1", "name", 1)
    assert store.write_credentials(uid, login_username="NAME") == initial
    assert store.user_id_for_login_username("Name") == uid
    with store._connect() as conn:
        conn.execute("INSERT INTO private_chat_locks(user_id,card_status) VALUES ('ou_other','pending')")

    with pytest.raises(CredentialUpdateError) as err:
        store.write_credentials("ou_other", login_username="NAME", password_hash="hash2", record_activity=True)
    assert err.value.code == "LOGIN_USERNAME_TAKEN"
    assert store.credential_snapshot("ou_other") == CredentialSnapshot(None, None, 0)
    with store._connect() as conn:
        assert tuple(conn.execute(
            "SELECT card_status,last_activity_at,updated_at FROM private_chat_locks WHERE user_id='ou_other'"
        ).fetchone()) == ("pending", 0, 0)

    assert store.write_credentials(uid, login_username="Next").username_revision == 2
    assert store.write_credentials(uid, clear_username=True).username_revision == 3
    assert store.write_credentials(uid, login_username="Name").username_revision == 4
    with pytest.raises(CredentialUpdateError) as err:
        store.write_credentials(uid, expected=initial, password_hash="stale")
    assert err.value.code == "CREDENTIAL_CHANGED"
    assert store.password_hash(uid) == "hash1"


def test_idle_recheck_and_admin_existing_gate(tmp_path):
    store = SessionLockStore(_db(tmp_path))
    store.set_password_hash("ou_idle", "hash", now=1)
    with pytest.raises(CredentialUpdateError) as err:
        store.write_credentials("ou_idle", expected=CredentialSnapshot("hash", None, 0),
                                login_username="name", idle_limit_seconds=60, record_activity=True)
    assert err.value.code == "SESSION_LOCKED"
    assert store.last_activity("ou_idle") == 1
    assert store.login_username("ou_idle") is None
    with pytest.raises(CredentialUpdateError) as err:
        store.write_credentials("ou_absent", login_username="name", require_existing=True)
    assert err.value.code == "PASSWORD_NOT_CONFIGURED"
    assert store.user_id_for_login_username("name") is None


def test_bidirectional_collision_and_no_local_user_created_by_alias(tmp_path):
    lifecycle = LocalUserLifecycle(LocalUserStore(tmp_path))
    lifecycle.create("localalice", idempotency_key="create-local-alice")
    assert not _db(tmp_path).exists()
    store = SessionLockStore(_db(tmp_path))
    with pytest.raises(CredentialUpdateError) as err:
        store.write_credentials("ou_alice", login_username=" LOCALALICE ", password_hash="hash")
    assert err.value.code == "LOGIN_USERNAME_TAKEN"
    assert store.password_hash("ou_alice") is None
    store.write_credentials("ou_bob", login_username="feishubob", password_hash="hash")
    with pytest.raises(HostAPIError) as err:
        lifecycle.create("feishubob", idempotency_key="create-feishu-bob")
    assert (err.value.code, err.value.status) == ("LOGIN_USERNAME_TAKEN", 409)
    assert lifecycle.store.read_record("feishubob") is None


def test_local_record_symlink_and_feishu_db_symlink_fail_closed(tmp_path):
    store = SessionLockStore(_db(tmp_path))
    local = tmp_path / "local_users"
    local.mkdir()
    (local / "linked.json").symlink_to(tmp_path / "missing.json")
    with pytest.raises(CredentialUpdateError) as err:
        store.write_credentials("ou_user", login_username="linked", password_hash="hash")
    assert err.value.code == "LOGIN_USERNAME_TAKEN"

    alternative = _db(tmp_path).rename(_db(tmp_path).with_suffix(".original"))
    _db(tmp_path).symlink_to(alternative)
    with pytest.raises(NoFollowPathError):
        SessionLockStore.open_existing(tmp_path)
    with pytest.raises(HostAPIError) as err:
        LocalUserLifecycle(LocalUserStore(tmp_path)).create("other", idempotency_key="create-other-user")
    assert err.value.code == "STORE_UNAVAILABLE"


def test_symlinked_registry_directory_rejects_both_writers(tmp_path):
    store = SessionLockStore(_db(tmp_path))
    original = store.write_credentials("ou_user", password_hash="hash", record_activity=True)
    activity = store.last_activity("ou_user")
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    (tmp_path / "local_users").symlink_to(redirected, target_is_directory=True)

    with pytest.raises(CredentialUpdateError) as err:
        store.write_credentials("ou_user", login_username="shared", password_hash="next", record_activity=True)
    assert err.value.code == "STORE_UNAVAILABLE"
    assert store.credential_snapshot("ou_user") == original
    assert store.last_activity("ou_user") == activity

    with pytest.raises(HostAPIError) as err:
        LocalUserLifecycle(LocalUserStore(tmp_path)).create("shared", idempotency_key="create-shared-user")
    assert (err.value.code, err.value.status) == ("STORE_UNAVAILABLE", 503)
    assert list(redirected.iterdir()) == []


def test_concurrent_cross_namespace_creators_have_exactly_one_winner(tmp_path):
    store = SessionLockStore(_db(tmp_path))
    lifecycle = LocalUserLifecycle(LocalUserStore(tmp_path))
    start = Barrier(2)

    def bind_im():
        start.wait(timeout=5)
        try:
            store.write_credentials("ou_race", login_username="Race", password_hash="hash")
            return "feishu"
        except CredentialUpdateError as exc:
            assert exc.code == "LOGIN_USERNAME_TAKEN"
            return None

    def create_local():
        start.wait(timeout=5)
        try:
            lifecycle.create("race", idempotency_key="create-local-race")
            return "local"
        except HostAPIError as exc:
            assert exc.code == "LOGIN_USERNAME_TAKEN"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        im, local = pool.submit(bind_im), pool.submit(create_local)
        winners = [winner for winner in (im.result(timeout=10), local.result(timeout=10)) if winner]
    assert len(winners) == 1
    assert (store.login_username("ou_race") == "race") == (winners[0] == "feishu")
    assert (lifecycle.store.read_record("race") is not None) == (winners[0] == "local")


def test_unlock_failures_are_atomic_and_shared_across_store_instances(tmp_path):
    path = _db(tmp_path)
    chat = SessionLockStore(path)
    web = SessionLockStore.open_existing(tmp_path, read_only=False)
    chat.set_password_hash("ou_user", "hash", now=1)
    snapshot = chat.credential_snapshot("ou_user")
    user = {"user_id": "ou_user", "boot_id": "boot-one", "expected": snapshot}

    def deadline(count):
        return 200.0 if count >= 2 else 0.0

    assert chat.update_unlock_failure(**user, now=100, failed=True, next_deadline=deadline)
    assert web.unlock_failure_state("ou_user", boot_id="boot-one", now=101) == (1, 0)
    assert web.update_unlock_failure(**user, now=101, failed=True, next_deadline=deadline)
    assert chat.unlock_failure_state("ou_user", boot_id="boot-one", now=102) == (2, 200)
    assert not chat.update_unlock_failure(**user, now=102, failed=False, next_deadline=deadline)
    assert not chat.update_unlock_failure(**user, now=99, failed=False, next_deadline=deadline)
    assert chat.last_activity("ou_user") == 1
    assert chat.credential_snapshot("ou_user") == snapshot
    assert chat.unlock_failure_state("ou_user", boot_id="boot-two", now=1) == (0, 0)
    assert chat.unlock_failure_state("ou_user", boot_id="boot-one", now=99) == (0, 0)
    assert chat.update_unlock_failure(**user, now=200, failed=False, next_deadline=deadline)
    assert web.unlock_failure_state("ou_user", boot_id="boot-one", now=201) == (0, 0)
    assert web.update_unlock_failure(**user, now=lambda: 5, failed=True, next_deadline=deadline)
    assert chat.unlock_failure_state("ou_user", boot_id="boot-one", now=6) == (1, 0)
    assert not web.update_unlock_failure(
        "missing", boot_id="boot-one", now=201, expected=CredentialSnapshot(None, None, 0),
        failed=True, next_deadline=deadline,
    )


def test_concurrent_throttle_updates_share_a_single_deadline(tmp_path):
    store = SessionLockStore(_db(tmp_path))
    store.set_password_hash("ou_user", "hash", now=1)
    snapshot = store.credential_snapshot("ou_user")
    start = Barrier(2)

    def record():
        start.wait(timeout=5)
        return store.update_unlock_failure(
            "ou_user", boot_id="boot", now=lambda: 100, expected=snapshot, failed=True, next_deadline=lambda count: 200.0,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        chat, web = pool.submit(record), pool.submit(record)
        assert sorted((chat.result(timeout=10), web.result(timeout=10))) == [False, True]
    assert store.unlock_failure_state("ou_user", boot_id="boot", now=100) == (1, 200)


def test_child_process_failure_is_visible_to_parent(tmp_path):
    chat = SessionLockStore(_db(tmp_path))
    chat.set_password_hash("ou_shared", "hash")
    subprocess.run(
        [sys.executable, "-c", """
import sys
from agent.session_lock.store import SessionLockStore

web = SessionLockStore.open_existing(sys.argv[1], read_only=False)
snapshot = web.credential_snapshot("ou_shared")
assert web.update_unlock_failure(
    "ou_shared", boot_id="host-boot", now=10, expected=snapshot,
    failed=True, next_deadline=lambda count: 20.0,
)
""", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=10,
    )
    assert chat.unlock_failure_state("ou_shared", boot_id="host-boot", now=11) == (1, 20)
