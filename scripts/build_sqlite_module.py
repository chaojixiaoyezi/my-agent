# LLM: 用随包解释器自己运行本脚本；只读两份官方源码包并核对摘要，不联网、不改解释器。产物是一个 wheel，装进运行时后每个
#   Python 进程都改用它们。换解释器小版本时重编一次；等随包解释器自带这两处修复后，整个目录可以删掉。
# 模块用途: 把 CPython 自带的 _sqlite3（配“SQLite 3.53.1 + 上游关文件丢锁修复”）和 _json（加上游的编码加锁修复）编成一个 wheel。
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import platform
import shlex
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import zipfile
from pathlib import Path

SOURCES = Path(__file__).resolve().parent / "sqlite_module"
WHEEL_VERSION = "3.53.1.2"
# 与 python-build-standalone 的 downloads.json 相同（SQLite 见 20261026，CPython 见 20261215）；_json 的补丁只适用于登记的版本。
SQLITE_SHA256 = "83e6b2020a034e9a7ad4a72feea59e1ad52f162e09cbd26735a3ffb98359fc4f"
CPYTHON_SHA256 = {
    "3.14.11": "700b6544c39dab58dcde2d9358e77a3408995aa1bf9fa6eb51105432fe4e6335",
}
# 与随包解释器编 SQLite 时相同的开关；编完逐项比对 PRAGMA compile_options，少一项或多一项都不出包。
SQLITE_OPTIONS = tuple(f"-DSQLITE_{name}" for name in (
    "ENABLE_DBSTAT_VTAB", "ENABLE_FTS3", "ENABLE_FTS3_PARENTHESIS", "ENABLE_FTS4", "ENABLE_FTS5", "ENABLE_GEOPOLY",
    "ENABLE_MATH_FUNCTIONS", "ENABLE_PERCENTILE", "ENABLE_RTREE", "THREADSAFE=1"))
LIBRARIES = ("-lm", "-ldl", "-lpthread")
# 一个线程不停改对象，另一个不停 json.dumps：解释器自带的编码器几秒内就段错误。
JSON_RACE = """import json, threading, time
state = {'updated_at': 1.5, 'counts': {'a': 1}, 'events': [{'t': i, 'text': 'event %d' % i} for i in range(20)]}
end = time.monotonic() + 5
def write():
    n = 0
    while time.monotonic() < end:
        n += 1
        state['updated_at'] = time.time()
        state['events'].append({'t': n, 'text': 'event %d' % n})
        state['events'].pop(0)
def read():
    while time.monotonic() < end:
        json.dumps(state)
threads = [threading.Thread(target=work) for work in (write, read, read)]
[thread.start() for thread in threads]
[thread.join() for thread in threads]"""
FACTS = ("import json, sqlite3; db = sqlite3.connect(':memory:'); print(json.dumps([sqlite3.sqlite_version, "
         "db.execute('select sqlite_source_id()').fetchone()[0], "
         "sorted(row[0] for row in db.execute('pragma compile_options') if not row[0].startswith('COMPILER=')), "
         "'gh_116738' in vars(__import__('_json'))]))")


# 函数用途: 核对源码包摘要后只取出需要的文件，去掉压缩包里的顶层目录名。
def extract(archive: Path, digest: str, wanted: str, target: Path) -> None:
    actual = hashlib.sha256(archive.read_bytes()).hexdigest()
    if actual != digest:
        raise SystemExit(f"源码包摘要不符：{archive} 是 {actual}，应为 {digest}。请重新下载官方源码包。")
    with tarfile.open(archive) as stream:
        for member in stream.getmembers():
            relative = member.name.partition("/")[2]
            if member.isfile() and relative.startswith(wanted):
                member.name = relative
                stream.extract(member, target, filter="data")


# LLM: 解释器自己的编译与链接参数，只换编译器；符号一律隐藏，进程里别的 SQLite 与它互不绑定。
# 函数用途: 编译全部源码、链接两个扩展模块，并和启动钩子一起放进包目录；stage 是两遍编译各自的采样参数。
def compile_package(work: Path, compiler: str, stage: str) -> Path:
    include = Path(sysconfig.get_path("include"))
    flags = [*shlex.split(sysconfig.get_config_var("CFLAGS")), "-g0", "-fvisibility=hidden", stage,
             f"-I{include}", f"-I{include}/internal", f"-I{include}/internal/mimalloc", f"-I{work}"]
    link = [part for part in shlex.split(sysconfig.get_config_var("LDSHARED"))[1:] if part != "-pthread"]
    parts = {"_sqlite3": ["sqlite3.c", *sorted(f"Modules/_sqlite/{path.name}" for path in (work / "Modules/_sqlite").glob("*.c"))],
             "_json": ["Modules/_json.c"]}
    package = work / "wheel/my_agent_sqlite"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_bytes((SOURCES / "my_agent_sqlite/__init__.py").read_bytes())
    for name, sources in parts.items():
        for source in sources:
            options = ["-w", *SQLITE_OPTIONS] if source == "sqlite3.c" else []
            subprocess.run([compiler, *flags, *options, "-c", source], cwd=work, check=True)
        library = package / f"{name}{sysconfig.get_config_var('EXT_SUFFIX')}"
        library.unlink(missing_ok=True)  # 不改写已经加载过的文件：macOS 按旧内容缓存签名，会直接杀掉新进程。
        subprocess.run([compiler, *flags, *link, *(f"{Path(source).stem}.o" for source in sources), *LIBRARIES,
                        "-o", str(library)], cwd=work, check=True)
    return package


# LLM: 解释器里的那两份经过按实测数据的优化，只编一遍会慢一到两成；先带计数器编、跑固定工作量，再按数据编第二遍。
# 函数用途: 打补丁、采样、编译出正式模块，再各跑一次竞态测试；修复没生效就不继续。
def compile_modules(work: Path, compiler: str) -> Path:
    for name in ("unix-close-race.patch", "json-dumps-race.patch"):
        with (SOURCES / name).open("rb") as patch:
            subprocess.run(["patch", "-p1"], cwd=work, stdin=patch, check=True, stdout=subprocess.DEVNULL)
    package = compile_package(work, compiler, "-fprofile-generate")
    (work / "train").mkdir()
    run_with_module(package, f"import runpy; sys.argv[1:] = ['train']; runpy.run_path({str(SOURCES / 'train.py')!r})", work)
    if raw := sorted(str(path) for path in work.glob("*.profraw")):  # clang 要先合并计数文件，gcc 直接读 .gcda。
        merge = ["xcrun", "llvm-profdata"] if sys.platform == "darwin" else ["llvm-profdata"]
        subprocess.run([*merge, "merge", "-output=default.profdata", *raw], cwd=work, check=True)
    elif not (work / "sqlite3.gcda").is_file():
        raise SystemExit("采样没有写出性能数据，无法继续编译。")
    package = compile_package(work, compiler, "-fprofile-use")
    subprocess.run([compiler, "-w", f"-I{work}", "test/c/unix-closerace1.c", "sqlite3.o", *LIBRARIES, "-o", "closerace"],
                   cwd=work, check=True)
    subprocess.run(["./closerace"], cwd=work, check=True, timeout=60)
    run_with_module(package, JSON_RACE, work)
    return package


# 函数用途: 用全新的隔离解释器运行一段代码；给出包目录时先装上它的启动钩子，不给就是解释器自带的模块。
def run_with_module(package: Path | None, code: str, folder: Path) -> str:
    load = f"sys.path.insert(0, {str(package.parent)!r}); import {package.name}; " if package else ""
    return subprocess.run([sys.executable, "-I", "-B", "-S", "-c", f"import sys; {load}{code}"], cwd=folder,
                          check=True, stdout=subprocess.PIPE, text=True).stdout


# 函数用途: 版本相同时编译选项必须与自带的一致；两个模块都必须带着补丁写进去的标识。
def verify(package: Path) -> list:
    built, original = (json.loads(run_with_module(choice, FACTS, package)) for choice in (package, None))
    if not built[1].endswith("lock") or not built[3]:
        raise SystemExit(f"新编的模块没有带上修复：SQLite 源码标识是 {built[1]}，_json 带标识：{built[3]}。")
    if built[0] == original[0] and built[2] != original[2]:
        raise SystemExit(f"编译选项与解释器自带的不一致：{sorted(set(built[2]) ^ set(original[2]))}")
    return built


# LLM: glibc 平台标签取编译机的版本，pip 会拒绝装到更旧的系统上；Requires-Python 锁到小版本，因为模块用了解释器内部头文件。
# 函数用途: 把包目录、启动钩子和许可写成 wheel，时间戳固定。
def write_wheel(package: Path, license_file: Path, output: Path) -> Path:
    system = sysconfig.get_platform().replace("-", "_").replace(".", "_")
    if system.startswith("linux_"):
        system = "manylinux_" + platform.libc_ver()[1].replace(".", "_") + system.removeprefix("linux")
    tag = f"cp{sys.version_info[0]}{sys.version_info[1]}"
    tag = f"{tag}-{tag}{sys.abiflags}-{system}"
    info = f"my_agent_sqlite-{WHEEL_VERSION}.dist-info"
    members = {
        "0_my_agent_sqlite.pth": b"import my_agent_sqlite\n",
        **{f"{package.name}/{path.name}": path.read_bytes() for path in sorted(package.iterdir())},
        f"{info}/licenses/LICENSE.cpython": license_file.read_bytes(),
        f"{info}/METADATA": (f"Metadata-Version: 2.4\nName: my-agent-sqlite\nVersion: {WHEEL_VERSION}\n"
                             f"Requires-Python: =={platform.python_version()}\nLicense-File: LICENSE.cpython\n"
                             "Summary: CPython _sqlite3 and _json with two upstream thread-safety repairs\n").encode(),
        f"{info}/WHEEL": f"Wheel-Version: 1.0\nGenerator: build_sqlite_module\nRoot-Is-Purelib: false\nTag: {tag}\n".encode(),
    }
    record = "".join(
        f"{name},sha256={base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b'=').decode()},{len(body)}\n"
        for name, body in members.items())
    members[f"{info}/RECORD"] = f"{record}{info}/RECORD,,\n".encode()
    output.mkdir(parents=True, exist_ok=True)
    wheel = output / f"my_agent_sqlite-{WHEEL_VERSION}-{tag}.whl"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as stream:
        for name, body in members.items():
            entry = zipfile.ZipInfo(name)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = (0o100755 if name.endswith(".so") else 0o100644) << 16
            stream.writestr(entry, body)
    return wheel


# 函数用途: 按“核对源码 → 打补丁编译两遍 → 跑两个竞态测试 → 比对编译选项 → 出 wheel”的顺序执行一次。
def main() -> int:
    parser = argparse.ArgumentParser(description="编译修复过的 _sqlite3 和 _json 模块（用目标运行时的解释器运行）")
    parser.add_argument("--cpython", type=Path, required=True, help="与解释器同版本的官方源码包 Python-<版本>.tar.xz")
    parser.add_argument("--sqlite", type=Path, required=True, help="官方源码包 sqlite-autoconf-3530100.tar.gz")
    parser.add_argument("--output", type=Path, required=True, help="wheel 输出目录")
    parser.add_argument("--cc", default="cc", help="C 编译器，默认 cc")
    args = parser.parse_args()
    version = platform.python_version()
    if version not in CPYTHON_SHA256:
        raise SystemExit(f"没有登记 CPython {version} 源码包的摘要，请核对官方发布后补进 CPYTHON_SHA256。")
    with tempfile.TemporaryDirectory(prefix="sqlite-module-") as folder:
        work = Path(folder)
        for wanted in ("Modules/_sqlite/", "Modules/_json.c", "LICENSE"):
            extract(args.cpython, CPYTHON_SHA256[version], wanted, work)
        extract(args.sqlite, SQLITE_SHA256, "sqlite3", work)
        package = compile_modules(work, args.cc)
        built = verify(package)
        wheel = write_wheel(package, work / "LICENSE", args.output)
    print(json.dumps({"wheel": str(wheel), "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                      "sqlite": built[0], "source_id": built[1]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
