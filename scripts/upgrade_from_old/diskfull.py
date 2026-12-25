"""仅对自有的小挂载点造真实 ENOSPC。用完先释放占位文件，原盘留给复核。"""

import errno
import json
import os
import signal
import sqlite3
import sys
from hashlib import sha256
from itertools import islice
from pathlib import Path

from agent_py_agent.agent.user_space import kept_files as kept


def trial(volume, family, source):
    f = kept.FAMILIES[family]
    relative = Path("owners/providers/feishu/users/ou_red")
    if f.scope == "gateway":
        relative = Path("owners/local/main/workspace/runtime/services/gateway")
    root = volume / family / relative
    root.mkdir(parents=True)
    with kept.transaction(root, scope=f.scope, durable=True) as db:
        db.execute("SELECT 1")
    mirror = {}
    # 取中断测试逐份验过的旧正文，复制前再次比对旧版清单。
    original = json.loads((source / "enlarged.json").read_bytes())[f.relative_dir[-1]]
    with kept.read_connection(source / "data" / relative, scope=f.scope) as db:
        rows = db.execute("SELECT key,body FROM kept_files WHERE family=? ORDER BY key", (family,))
        # measured: 56 MiB 的试验卷可容下 3000 条答复及其转换事务和下一组引导索引。
        verified = ((key, body) for key, body in rows if Path(key).name in original)
        for key, stored in islice(verified, 3000):
            path = root.joinpath(*f.materialize_relative_path(key))
            body = f.plain(stored)
            assert sha256(body).hexdigest() == original[path.name]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            mirror[path] = sha256(body).digest()
    assert len(mirror) == 3000
    pad = volume / "filler"
    try:
        full = False
        with pad.open("xb", buffering=0) as out:
            try:
                for _ in range(os.statvfs(volume).f_blocks * os.statvfs(volume).f_frsize // 65536 + 1):
                    out.write(bytes(65536))
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                full = True
                print(family, "ENOSPC", out.tell(), os.statvfs(volume).f_bavail, flush=True)
        assert full
        try:
            kept.switch_family(root, f)
        except (sqlite3.Error, OSError) as exc:
            print(family, type(exc).__name__, exc, flush=True)
            if isinstance(exc, sqlite3.Error):
                # WAL 首次映射也可能在已满的卷上返回扩展 IOERR，单独记录，不当作 SQLITE_FULL。
                print(family, exc.sqlite_errorcode, exc.sqlite_errorname, os.statvfs(volume).f_bavail, flush=True)
                assert exc.sqlite_errorcode & 255 in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR)
            else:
                assert exc.errno == errno.ENOSPC
        else:
            raise AssertionError("未触发容量边界")
    finally:
        pad.unlink()
        kept.close_connections(root)
    verify(root, f, mirror)


def verify(root, f, mirror):
    family = f.name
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
    for family in sys.argv[3:]:
        trial(volume, family, Path(sys.argv[2]))
