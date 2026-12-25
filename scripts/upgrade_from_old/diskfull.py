"""仅对自有的小挂载点造真实 ENOSPC。用完先释放占位文件，原盘留给复核。"""

import errno
import json
import os
import signal
import sqlite3
import sys
from hashlib import sha256
from pathlib import Path

from agent_py_agent.agent.user_space import kept_files as kept


def trial(volume, family):
    f = kept.FAMILIES[family]
    root = volume / family / "owners/local/main"
    if f.scope == "gateway":
        root = root / "workspace/runtime/services/gateway"
    root.mkdir(parents=True)
    with kept.transaction(root, scope=f.scope, durable=True) as db:
        db.execute("SELECT 1")
    mirror = {}
    for i in range(600):
        name = f"disk{i}.json"
        path = root.joinpath(*f.materialize_relative_path(name))
        body = json.dumps({"id": i, "text": os.urandom(2048).hex()}).encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        mirror[path] = sha256(body).digest()
    pad = volume / "filler"
    try:
        with pad.open("xb", buffering=0) as out:
            try:
                for _ in range(800):
                    out.write(bytes(65536))
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                print(family, "ENOSPC", out.tell(), flush=True)
        try:
            kept.switch_family(root, f)
        except (sqlite3.Error, OSError) as exc:
            print(family, type(exc).__name__, exc, flush=True)
            if isinstance(exc, sqlite3.Error):
                assert exc.sqlite_errorcode & 255 == sqlite3.SQLITE_FULL
            else:
                assert exc.errno == errno.ENOSPC
        else:
            raise AssertionError("未触发容量边界")
    finally:
        pad.unlink()
        kept.close_connections(root)
    assert not kept.is_family_marked(root, f)
    assert all(sha256(p.read_bytes()).digest() == h for p, h in mirror.items())
    print(family, "rollback_ok", len(mirror), kept.switch_family(root, f), flush=True)
    with kept.read_connection(root, scope=f.scope) as db:
        rows = {root.joinpath(*f.materialize_relative_path(k)): sha256(f.plain(v)).digest()
                for k, v in db.execute("SELECT key,body FROM kept_files WHERE family=?", (family,))}
    assert mirror == rows
    print(family, "recovered", len(rows))
    kept.close_connections(root)


if __name__ == "__main__":
    signal.alarm(300)
    volume = Path(sys.argv[1]).resolve()
    assert volume.is_mount() and volume.stat().st_dev != volume.parent.stat().st_dev
    stats = os.statvfs(volume)
    assert stats.f_frsize * stats.f_blocks < 64 * 1024 * 1024 and volume.name == "volume"
    kept.declare_writable_process()
    for family in sys.argv[2:]:
        trial(volume, family)
