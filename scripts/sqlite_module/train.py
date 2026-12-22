# 编译采样用的固定工作量，只在编译时跑，不进 wheel：把产品里常见的 SQL 和 JSON 写法各跑一些，编译器据此安排代码。
# 没跑到的函数会按体积而不是速度编译，产品用上新的 SQL 能力时在这里补一句。
# 模块用途: 在临时目录里用自建数据走一遍常用语句和编解码，为第二遍编译提供性能数据。
import json
import sqlite3
import sys
from pathlib import Path

WORDS = ("alpha", "beta", "gamma", "delta", "omega", "sigma", "监控", "回执")
SCHEMA = """
PRAGMA auto_vacuum=INCREMENTAL; PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;
CREATE TABLE t(id INTEGER PRIMARY KEY, k INTEGER NOT NULL, state TEXT, x TEXT, y REAL, doc TEXT, raw BLOB);
CREATE INDEX t_k ON t(k, id); CREATE INDEX t_open ON t(state, y) WHERE state<>'done';
CREATE TABLE w(a TEXT PRIMARY KEY, b INTEGER, c TEXT) WITHOUT ROWID;
CREATE TABLE child(id INTEGER PRIMARY KEY, parent INTEGER REFERENCES t(id) ON DELETE CASCADE, note TEXT);
CREATE VIRTUAL TABLE f USING fts5(body); CREATE VIRTUAL TABLE g USING fts5(body, tokenize='trigram');
CREATE TRIGGER t_add AFTER INSERT ON t BEGIN INSERT INTO w VALUES(new.x, 1, new.state) ON CONFLICT(a) DO UPDATE SET b=b+1; END;
"""
READS = (
    ("SELECT * FROM t WHERE id=?", lambda i: (i,), 6000),
    ("SELECT id, state, y FROM t WHERE k=? ORDER BY id DESC LIMIT 5", lambda i: (i % 97,), 2000),
    ("SELECT id FROM t WHERE state=? AND y>? ORDER BY y LIMIT 20", lambda i: ("open", i), 1000),
    ("SELECT b, c FROM w WHERE a=?", lambda i: (f"{WORDS[i % 8]}-{i % 500}",), 2000),
    ("SELECT id, x FROM t WHERE id IN (?,?,?,?)", lambda i: (i, i + 7, i + 70, i + 700), 1000),
    ("SELECT t.id, child.note FROM t LEFT JOIN child ON child.parent=t.id WHERE t.k=? AND EXISTS (SELECT 1 FROM w WHERE a=t.x)",
     lambda i: (i % 97,), 200),
    ("SELECT json_extract(doc,'$.n'), json_extract(doc,'$.who.name') FROM t WHERE id>? LIMIT 20", lambda i: (i,), 300),
    ("SELECT count(*) FROM t, json_each(t.doc,'$.tags') AS tag WHERE t.id<? AND tag.value=?", lambda i: (200, "beta"), 10),
    ("SELECT rowid FROM f WHERE f MATCH ? ORDER BY rank LIMIT 10", lambda i: (f"{WORDS[i % 6]} n{i % 50}",), 300),
    ("SELECT rowid FROM g WHERE g MATCH ? LIMIT 20", lambda i: (f'"{WORDS[i % 6][:4]}"',), 200),
    ("SELECT id FROM t WHERE x LIKE ? LIMIT 50", lambda i: (f"%{i % 90}",), 20),
    ("SELECT k%7, count(*), sum(y), min(x), max(length(raw)) FROM t GROUP BY 1 ORDER BY 2 DESC", lambda i: (), 6),
    ("SELECT id, k, y FROM t ORDER BY y DESC, x LIMIT 4000", lambda i: (), 10),
    ("SELECT id, row_number() OVER (PARTITION BY k ORDER BY y DESC) FROM t WHERE k<9", lambda i: (), 10),
    ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<3000) SELECT sum(i) FROM n", lambda i: (), 5),
    ("SELECT DISTINCT substr(x,1,5), coalesce(state,''), lower(x), replace(x,'-','_'), instr(x,'-') FROM t WHERE id<?",
     lambda i: (3000,), 6),
    ("SELECT CASE WHEN y>9 THEN 1 ELSE 0 END, CAST(y AS INTEGER), typeof(raw), abs(y), round(y,1), hex(raw), strftime('%s',id,"
     "'unixepoch'), json_valid(doc), json_type(doc,'$.tags'), json_object('id',id) FROM t WHERE id<?", lambda i: (1500,), 6),
    ("SELECT id FROM t WHERE (k,id)>(?,?) AND x GLOB 'a*' AND NOT EXISTS (SELECT 1 FROM child WHERE parent=t.id) LIMIT 30",
     lambda i: (i % 97, i), 300),
    ("PRAGMA data_version", lambda i: (), 200),
)


def rows(count):
    for i in range(count):
        doc = json.dumps({"n": i, "who": {"name": WORDS[i % 8]}, "tags": [WORDS[i % 8], WORDS[i % 5]]}, ensure_ascii=False)
        yield i % 97, ("open", "done", "wait")[i % 3], f"{WORDS[i % 8]}-{i % 500}", i * 0.5, doc, bytes(i % 300)


def json_work():
    text = 'line one\nline "two" with a longer tail, 监控任务已经完成\t'
    turn = {"role": "user", "id": 7, "final": True, "parent": None, "cost": 0.125, "usage": {"input": 1200, "output": 88},
            "content": [{"type": "text", "text": text * 6}, {"type": "tool", "name": "run_command", "input": {"command": "ls"}}]}
    body = {"model": "m", "stream": False, "messages": [dict(turn, id=i, cost=i / 7) for i in range(40)], 5: 1.5, None: []}
    for options in ({}, {"ensure_ascii": False}, {"ensure_ascii": False, "separators": (",", ":")}, {"indent": 2}):
        for i in range(150):
            json.loads(json.dumps(body, **options))
    plain = {str(key): value for key, value in body.items()}
    for i in range(150):
        json.dumps(plain, ensure_ascii=False, sort_keys=True)
    for i in range(6000):
        json.loads(json.dumps(turn["usage"]))
        json.dumps({"rows": [{"id": i, "ok": True, "v": [1, 2, 3], "m": {}}]}, ensure_ascii=False)


def main(folder):
    json_work()
    path = str(folder / "train.db")
    db = sqlite3.connect(path, isolation_level=None)
    db.executescript(SCHEMA)
    db.set_progress_handler(lambda: 0, 5000)
    db.execute("BEGIN IMMEDIATE")
    db.executemany("INSERT INTO t(k,state,x,y,doc,raw) VALUES(?,?,?,?,?,?)", rows(8000))
    for i in range(2000):
        body = " ".join(f"{WORDS[i * j % 8]} n{i * j % 50}" for j in range(16))
        db.execute("INSERT INTO f VALUES(?)", (body,))
        db.execute("INSERT INTO g VALUES(?)", (body[:90],))
        db.execute("INSERT INTO child(parent,note) VALUES(?,?)", (i + 1, body[:40]))
    db.execute("COMMIT")
    for sql, values, repeat in READS:
        for i in range(repeat):
            db.execute(sql, values(i)).fetchall()
    for i, row in enumerate(rows(1200)):  # 一条一提交，和网关写回执的方式相同。
        db.execute("INSERT INTO t(k,state,x,y,doc,raw) VALUES(?,?,?,?,?,?) RETURNING id", row).fetchone()
        db.execute("UPDATE t SET state='done', y=y+1 WHERE id=? AND state<>'done'", (i + 1,))
    for i in range(300):
        db.execute("BEGIN IMMEDIATE")
        db.execute("SAVEPOINT s")
        db.execute("DELETE FROM t WHERE id BETWEEN ? AND ?", (i * 10 + 1, i * 10 + 5))
        db.execute("INSERT OR REPLACE INTO w VALUES(?,?,?)", (f"key-{i % 40}", i, "x" * i))
        db.execute("RELEASE s" if i % 4 else "ROLLBACK TO s")
        db.execute("COMMIT")
    for i in range(1500):  # 短连接：打开、读结构、读一行、关闭。
        other = sqlite3.connect(path, timeout=5, isolation_level=None)
        other.execute("PRAGMA query_only=ON")
        other.execute("SELECT x FROM t WHERE id=?", (i + 3000,)).fetchone()
        other.close()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.execute("PRAGMA incremental_vacuum(200)").fetchall()
    with sqlite3.connect(":memory:") as copy:
        db.backup(copy)
        copy.execute("VACUUM")
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise SystemExit("采样用的数据库没有通过完整性检查")
    db.close()


main(Path(sys.argv[1]))
