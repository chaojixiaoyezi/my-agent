"""创建一个可复用的离线合成历史归档。归档内的工作区引用绑定到此缓存目录。"""

import argparse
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
def multiply(root, prototype, count, now):
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home
    from scripts.history_gate import assets, history, receipts, runtime
    from scripts.prod_scale_fixture.databases import checkpoint

    source = history.Template.read(prototype)
    kept_files.declare_writable_process()
    base = ensure_my_agent_home(root / "home")
    target = history.sizes(count)
    owners = {}
    totals = Counter()
    for identity, plan in history.partition(target):
        owner = ensure_owner_home(base.root, identity)
        tasks = list(history.task_plan(owner, plan, now, source))
        store, actual = history.conversations(owner, tasks, source)
        actual.update(runtime.populate(owner, tasks, plan))
        if plan["finished_monitor_rounds"]:
            actual["finished_monitor_rounds"] = assets.monitors(
                base, owner, tasks, prototype, plan["finished_monitor_rounds"], now)
        if plan["control_receipts"]:
            actual.update(receipts.controls(prototype, owner, tasks, plan))
            actual["finished_background_commands"] = receipts.background(
                prototype, owner, store, tasks, plan["finished_background_commands"])
            actual["memory_candidates"] = assets.memory(prototype, owner.home_dir, tasks, plan["memory_candidates"])
            actual.update(assets.assets(owner, tasks, plan))
        history.finish_curator(owner, tasks, plan["memory_candidates"])
        if actual != Counter(plan):
            raise ValueError(f"{owner.owner_id} 合成数量不符，期望 {plan}，实际 {actual}")
        owners[owner.owner_id] = dict(actual)
        totals.update(actual)
        kept_files.close_connections()
        checkpoint(owner.home_dir / "runtime.db")
    if totals != Counter(target):
        raise ValueError(f"合计数量异常，期望 {target}，实际 {totals}")
    return {"format": "history-gate.v3", "root": str(root), "as_of": now, "sizes": dict(totals), "owners": owners}


# 函数用途: 归档里只允许普通文件和目录，拒绝设备、链接、绝对路径和向上跳转。
def check_member(item):
    path = Path(item.name)
    if not (item.isfile() or item.isdir()) or ".." in path.parts or (
        item.name != "history.json" and path.parts[:1] != ("home",)
    ):
        raise ValueError(f"历史包包含非预期成员 {item.name}")
    return item


# 函数用途: 打包前所有写入已结束，原子发布前不会出现一个可被复用的半包。
def pack(root, output, manifest):
    scratch = root.parent / "building.tar"
    record = root / "history.json"
    record.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 函数用途: 派生文件和目录也统一放到历史时间，保留更早的原始记录时间。
    def old(item):
        item.mtime = min(int(item.mtime), int(manifest["as_of"]) - 3 * 3600)
        return check_member(item)

    with tarfile.open(scratch, "x", format=tarfile.GNU_FORMAT, stream=True) as archive:
        archive.add(record, "history.json", filter=old)
        archive.add(root / "home", "home", filter=old)
    os.link(scratch, output)


# 函数用途: 先核对归档身份及路径，再以数据模式解包到全新的目录，保留产品生成的绝对引用。
def unpack(root, archive_path, count):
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
        if (manifest["format"] != "history-gate.v3" or manifest["root"] != str(root)
                or manifest["sizes"] != sizes(count) or len(manifest["owners"]) != 21):
            raise ValueError(f"{archive_path} 的路径、用户或规模不匹配，请改用新缓存目录")
        archive.extractall(root, filter=regular)
    return manifest


# 函数用途: 每个规模只建一次。种子与放大库是两个独立根，确保后者不继承种子运行状态。
def main():
    args = options(__doc__).parse_args()
    tree, cache = locations(args)
    count = args.conversations
    archive = cache / f"history-{count}.tar"
    if archive.exists():
        print(f"复用 {archive}", file=sys.stderr)
        return
    print(f"建库 {count} 个会话，先运行离线问答", file=sys.stderr)
    with workspace(cache, count) as work:
        origin = work / "seed"
        isolate(tree, origin)
        try:
            seed(origin)
        finally:
            if (origin / "gateway.log").is_file():
                shutil.copyfile(origin / "gateway.log", cache / f"seed-{count}.log")
        root = work / "run"
        isolate(tree, root)
        now = time.time()
        manifest = multiply(root, origin / "home/owners/local/main", count, now)
        print(f"实有 {manifest['sizes']}，写入 {archive}", file=sys.stderr)
        pack(root, archive, manifest)


if __name__ == "__main__":
    main()
