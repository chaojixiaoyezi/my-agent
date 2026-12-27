"""创建一个可复用的离线合成历史归档。归档内的工作区引用绑定到此缓存目录。"""

import argparse
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.history_gate.gateway import isolate
from scripts.history_gate.seed import seed


# 函数用途: 两个入口共用目标树、历史规模及归档位置。
def options(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[2], help="被测仓库根目录")
    parser.add_argument("--cache", type=Path, default=Path(f"/tmp/history-gate-{os.getuid()}"),
                        help="当前用户专用的归档目录")
    parser.add_argument("--conversations", type=int, default=4500, help="基准会话数，至少 200")
    return parser


# 函数用途: 只使用当前用户私有的归档目录，绝不合并已有的工作副本。
def locations(args):
    os.umask(0o077)
    if args.conversations < 200:
        raise ValueError("每个飞书用户至少需要一个完整会话，请将 --conversations 设为 200 或更大")
    args.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = args.cache.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"--cache 必须是本人独占的私有目录，请另选新目录，收到 {args.cache}")
    return args.tree.resolve(strict=True), args.cache.resolve(strict=True)


# 函数用途: 仅清理本次排他创建的目录。中断残留或另一份工作中的目录不复用、不覆盖。
@contextmanager
def workspace(cache, count):
    work = cache / f"work-{count}"
    try:
        work.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise FileExistsError(f"工作目录已存在 {work}，请等待同规模测试结束或另选 --cache") from exc
    try:
        yield work
    finally:
        os.chdir(cache)
        shutil.rmtree(work)


# 函数用途: 只复制合成模板的必要事实，拒绝把种子网关的凭据、活动进程或未完成请求打包。
def multiply(root, prototype, layout, count, scale, now, files):
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import (
        ensure_owner_home,
        home_paths_with_owner,
        resolve_owner_home,
    )
    from scripts.history_gate import assets, history, receipts, runtime
    from scripts.prod_scale_fixture.databases import checkpoint

    source = history.Template.read(prototype)
    kept_files.declare_writable_process()
    base = ensure_my_agent_home(root / "home")
    base = home_paths_with_owner(base, resolve_owner_home(base.root))
    target = history.sizes(count, scale)
    plans = [(ensure_owner_home(base.root, identity), plan) for identity, plan in history.partition(target)]
    manifest = {"format": "history-gate.v4", "root": str(root), "as_of": now, "sizes": target,
                "owners": {owner.owner_id: plan for owner, plan in plans}, "cost_wal_bytes": runtime.cost_ledger(base, now)}
    files.json(root / "history.json", manifest, now)
    totals = Counter()
    for owner, plan in plans:
        tasks = list(history.task_plan(owner, plan, now, source))
        store, actual = history.conversations(owner, tasks, source, files)
        actual.update(runtime.populate(owner, tasks, plan, now))
        if plan["finished_monitor_rounds"]:
            actual.update(assets.monitors(base, owner, tasks, prototype, plan, now))
        if plan["control_receipts"]:
            actual.update(receipts.controls(prototype, owner, tasks, plan, files))
            actual["undecided_controls"] = receipts.undecided(owner, plan["undecided_controls"], now)
            actual["workspaces"] = assets.workspaces(base, layout, plan["workspaces"])
            actual["context_snapshots"] = assets.snapshots(base, plan["context_snapshots"], now, files)
            actual["finished_background_commands"] = receipts.background(
                prototype, owner, store, tasks, plan["finished_background_commands"])
            actual["memory_candidates"] = assets.memory(prototype, owner.home_dir, tasks, plan["memory_candidates"], files)
            actual.update(assets.assets(owner, tasks, plan))
        history.finish_curator(owner, tasks, plan["memory_candidates"])
        if actual != Counter(plan):
            raise ValueError(f"{owner.owner_id} 合成数量不符，期望 {plan}，实际 {actual}")
        totals.update(actual)
        kept_files.close_connections()
        checkpoint(owner.home_dir / "runtime.db")
    if totals != Counter(target):
        raise ValueError(f"合计数量异常，期望 {target}，实际 {totals}")
    return manifest


# 函数用途: 归档里只允许普通文件和目录，拒绝设备、链接、绝对路径和向上跳转。
def check_member(item):
    path = Path(item.name)
    if not (item.isfile() or item.isdir()) or ".." in path.parts or (
        item.name != "history.json" and path.parts[:1] != ("home",)
    ):
        raise ValueError(f"历史包包含非预期成员 {item.name}")
    return item


class HistoryArchive:
    """不参与建库读回的小文件直接入包，省去数十万次落盘、重读和删除。"""

    def __init__(self, archive, root, now):
        self.archive = archive
        self.root = root
        self.latest = int(now) - 3 * 3600
        self.size = 0

    def old(self, item):
        item.mtime = min(int(item.mtime), self.latest)
        self.size += item.size
        # tarfile 在写入模式下仍会逐个保留成员，单向生成无需回看。
        self.archive.members.clear()
        return check_member(item)

    def directory(self, path):
        item = tarfile.TarInfo(str(path.relative_to(self.root)))
        item.type = tarfile.DIRTYPE
        item.mode = 0o700
        item.mtime = self.latest
        self.archive.addfile(self.old(item))

    def text(self, path, text, stamp):
        item = tarfile.TarInfo(str(path.relative_to(self.root)))
        data = text.encode("utf-8")
        item.mode = 0o600
        item.mtime = stamp
        item.size = len(data)
        self.archive.addfile(self.old(item), io.BytesIO(data))

    def json(self, path, value, stamp):
        self.text(path, json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n", stamp)


# 函数用途: 先核对归档身份及路径，再以数据模式解包到全新的目录，保留产品生成的绝对引用。
def unpack(root, archive_path, count, scale):
    from agent_py_agent.agent.memory_store import candidates
    from agent_py_agent.agent.memory_store.candidate_ledger import iter_candidate_rows
    from scripts.history_gate.history import sizes

    # 函数用途: 禁止任何成员跨越本次试验目录。
    def regular(item, destination):
        return tarfile.data_filter(check_member(item), destination)

    with tarfile.open(archive_path, "r:", stream=True) as archive:
        first = check_member(archive.next())
        if first.name != "history.json":
            raise ValueError(f"{archive_path} 缺少合成历史清单，请改用新缓存目录")
        with archive.extractfile(first) as record:
            manifest = json.load(record)
        if (manifest["format"] != "history-gate.v4" or manifest["root"] != str(root)
                or manifest["sizes"] != sizes(count, scale) or len(manifest["owners"]) != 21):
            raise ValueError(f"{archive_path} 的路径、用户或规模不匹配，请改用新缓存目录")
        archive.extractall(root, filter=regular)
    path = root / "home/owners/local/main/memory/candidates.jsonl"
    head = candidates.read_manifest(path)
    if head["count"] != manifest["sizes"]["memory_candidates"] or next(iter_candidate_rows(path, head)).status != "rejected":
        raise ValueError(f"{archive_path} 解包后产品读回的候选数量或审核状态不符 {path}")
    return manifest


# 函数用途: 每个规模只建一次。种子与放大库是两个独立根，确保后者不继承种子运行状态。
def main():
    parser = options(__doc__)
    parser.add_argument("--tenfold", action="store_true", help="建十倍档，会话数仍填基准值")
    args = parser.parse_args()
    tree, cache = locations(args)
    scale = 10 if args.tenfold else 1
    count = args.conversations * scale
    archive = cache / f"history-{count}.tar"
    if archive.exists():
        print(f"复用 {archive}", file=sys.stderr)
        return
    start = time.monotonic()
    print(f"建库 {count} 个会话，先运行离线问答", file=sys.stderr)
    with workspace(cache, count) as work:
        origin = work / "seed"
        isolate(tree, origin)
        try:
            layout = seed(origin)
        finally:
            if (origin / "gateway.log").is_file():
                shutil.copyfile(origin / "gateway.log", cache / f"seed-{count}.log")
        root = work / "run"
        isolate(tree, root)
        now = time.time()
        scratch = work / "building.tar"
        with tarfile.open(scratch, "x", format=tarfile.GNU_FORMAT, stream=True) as output:
            files = HistoryArchive(output, root, now)
            manifest = multiply(root, origin / "home/owners/local/main", layout, count, scale, now, files)
            print(f"实有 {manifest['sizes']}，写入 {archive}", file=sys.stderr)
            output.add(root / "home", "home", filter=files.old)
        os.link(scratch, archive)
    print(f"{count} 会话建库耗时 {time.monotonic() - start:.2f} 秒，账户文件内容 {files.size} 字节，"
          f"归档 {archive.stat().st_size} 字节，成本 WAL {manifest['cost_wal_bytes']} 字节", file=sys.stderr)


if __name__ == "__main__":
    main()
