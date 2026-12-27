"""在隔离进程内核对主用户存量和产品读回。"""

import subprocess
import sys
import tarfile
import time
from pathlib import Path


def test_account(tmp_path):
    subprocess.run([sys.executable, "-I", "-B", __file__, str(tmp_path / "run")], check=True)


def check_account():
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.user_space import context_bundle, kept_files
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import (
        ensure_owner_home,
        home_paths_with_owner,
    )
    from scripts.history_gate import assets, history, receipts, runtime
    from scripts.history_gate.make_home import HistoryArchive

    for base in (225, 4500):
        for scale in (1, 10):
            plan = history.sizes(base * scale, scale)
            *feishu, (_, main) = history.partition(plan)
            assert len(feishu) == 20
            assert all(p["conversations"] and p["task_runs"] for _, p in feishu)
            assert main["conversations"] + sum(p["conversations"] for _, p in feishu) == base * scale
            assert main["model_calls"] == 50_000
            for key, number in {"workspaces": 21, "context_snapshots": 1900, "foreground_recoveries": 8,
                                "pending_monitor_rounds": 140, "undecided_controls": 130, "protected_tools": 80}.items():
                assert main[key] == number * scale
                assert all(p[key] == 0 for _, p in feishu)

    kept_files.declare_writable_process()
    root = ensure_my_agent_home(Path.cwd() / "home")
    owner = ensure_owner_home(root.root)
    home = home_paths_with_owner(root, owner)
    now = time.time()
    try:
        repo = RuntimeRepository(owner.home_dir / "runtime.db")
        with repo.transaction() as conn:
            assert runtime.recoveries(repo, conn, owner, 80, now) == 80
            orphaned = conn.execute("SELECT count(*) FROM tasks WHERE thread_id='' AND conversation_task_id=''")
            assert orphaned.fetchone()[0] == 80
            bounds = conn.execute("SELECT min(created_at), max(created_at) FROM runtime_events "
                                  "WHERE event_type='attempt_recovered'").fetchone()
            assert tuple(bounds) == (now - 58 * 86400, now - 20 * 86400)
        assert 1_100_000 <= runtime.cost_ledger(home, now) <= 1_400_000
        assert receipts.undecided(owner, 130, now) == 130
        with tarfile.open("snapshots.tar", "x") as output:
            files = HistoryArchive(output, Path.cwd(), now)
            assert assets.snapshots(home, 1900, now, files) == 1900
        snapshots = owner.home_dir / "memory_archive/snapshots/context_bundles"
        first, = snapshots.glob("*/*.md")
        with tarfile.open("snapshots.tar", "r:") as archive:
            archive.extractall(Path.cwd(), filter="data")
        days = list(snapshots.iterdir())
        assert len(days) == 30
        for day in days:
            names = {p.name for p in day.glob("*.md")}
            assert len(names) in (63, 64)
            assert {p.name for p in day.glob("*.lock")} == {name + ".lock" for name in names}
            packed = next(day / name for name in names if day / name != first)
            assert context_bundle.read_context_bundle_markdown(packed) == packed.read_text(encoding="utf-8")
    finally:
        kept_files.close_connections()


if __name__ == "__main__":
    tree = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(tree))
    from scripts.history_gate.gateway import isolate

    isolate(tree, Path(sys.argv[1]))
    check_account()
