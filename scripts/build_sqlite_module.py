# LLM: 用随包解释器自己运行本脚本；只读两份官方源码包并核对摘要，不联网、不改解释器。产物是一个 wheel，装进运行时后每个
#   Python 进程都改用它。换解释器小版本时重编一次；等随包解释器自带的 SQLite 含上游修复后，整个目录可以删掉。
# 模块用途: 把 CPython 自带的 _sqlite3 源码与“SQLite 3.53.1 + 上游关文件丢锁修复”编成独立扩展模块并打成 wheel。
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
WHEEL_VERSION = "3.53.1.1"
# 与 python-build-standalone 的 downloads.json 相同（随包解释器用的 20261026；3.14.11 见 20261215，测试机用）。
SQLITE_SHA256 = "83e6b2020a034e9a7ad4a72feea59e1ad52f162e09cbd26735a3ffb98359fc4f"
CPYTHON_SHA256 = {
    "3.14.10": "de414a57119abef52784d8993e341d53aed635fc2b05c2607d9f98a2c5b72032",
    "3.14.11": "700b6544c39dab58dcde2d9358e77a3408995aa1bf9fa6eb51105432fe4e6335",
}
# 与随包解释器编 SQLite 时相同的开关；编完逐项比对 PRAGMA compile_options，少一项或多一项都不出包。
SQLITE_OPTIONS = tuple(f"-DSQLITE_{name}" for name in (
    "ENABLE_DBSTAT_VTAB", "ENABLE_FTS3", "ENABLE_FTS3_PARENTHESIS", "ENABLE_FTS4", "ENABLE_FTS5", "ENABLE_GEOPOLY",
    "ENABLE_MATH_FUNCTIONS", "ENABLE_PERCENTILE", "ENABLE_RTREE", "THREADSAFE=1"))
LIBRARIES = ("-lm", "-ldl", "-lpthread")
FACTS = ("import json, sqlite3; db = sqlite3.connect(':memory:'); print(json.dumps([sqlite3.sqlite_version, "
         "db.execute('select sqlite_source_id()').fetchone()[0], "
         "sorted(row[0] for row in db.execute('pragma compile_options') if not row[0].startswith('COMPILER='))]))")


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
# 函数用途: 编译全部源码、链接扩展模块，并和启动钩子一起放进包目录；stage 是两遍编译各自的采样参数。
def compile_package(work: Path, compiler: str, stage: str) -> Path:
    include = Path(sysconfig.get_path("include"))
    flags = [*shlex.split(sysconfig.get_config_var("CFLAGS")), "-g0", "-fvisibility=hidden", stage,
             f"-I{include}", f"-I{include}/internal", f"-I{include}/internal/mimalloc", f"-I{work}"]
    link = [part for part in shlex.split(sysconfig.get_config_var("LDSHARED"))[1:] if part != "-pthread"]
    modules = sorted((work / "Modules/_sqlite").glob("*.c"))
    subprocess.run([compiler, *flags, "-w", *SQLITE_OPTIONS, "-c", "sqlite3.c"], cwd=work, check=True)
    for source in modules:
        subprocess.run([compiler, *flags, "-c", str(source)], cwd=work, check=True)
    package = work / "wheel/my_agent_sqlite"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_bytes((SOURCES / "my_agent_sqlite/__init__.py").read_bytes())
    library = package / f"_sqlite3{sysconfig.get_config_var('EXT_SUFFIX')}"
    library.unlink(missing_ok=True)  # 不改写已经加载过的文件：macOS 按旧内容缓存签名，会直接杀掉新进程。
    subprocess.run([compiler, *flags, *link, "sqlite3.o", *(f"{source.stem}.o" for source in modules), *LIBRARIES,
                    "-o", str(library)], cwd=work, check=True)
    return package


# LLM: 解释器里的那份 SQLite 经过按实测数据的优化，只编一遍会慢一到两成；先带计数器编、跑固定工作量，再按数据编第二遍。
# 函数用途: 打补丁、采样、编译出正式模块，再用同一份目标文件跑上游的竞态测试；修复没生效就不继续。
def compile_module(work: Path, compiler: str) -> Path:
    with (SOURCES / "unix-close-race.patch").open("rb") as patch:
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
    return package


# 函数用途: 用全新的隔离解释器运行一段代码；给出包目录时先装上它的启动钩子，不给就是解释器自带的 SQLite。
def run_with_module(package: Path | None, code: str, folder: Path) -> str:
    load = f"sys.path.insert(0, {str(package.parent)!r}); import {package.name}; " if package else ""
    return subprocess.run([sys.executable, "-I", "-B", "-S", "-c", f"import sys; {load}{code}"], cwd=folder,
                          check=True, stdout=subprocess.PIPE, text=True).stdout


# 函数用途: 版本相同时编译选项必须与自带的一致；源码标识必须是补丁写进去的那一个。
def verify(package: Path) -> list:
    built, original = (json.loads(run_with_module(choice, FACTS, package)) for choice in (package, None))
    if not built[1].endswith("lock"):
        raise SystemExit(f"新编的模块没有带上修复：源码标识是 {built[1]}。")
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
                             "Summary: CPython _sqlite3 with SQLite 3.53.1 and the upstream unixClose race repair\n").encode(),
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


# 函数用途: 按“核对源码 → 打补丁编译两遍 → 跑竞态测试 → 比对编译选项 → 出 wheel”的顺序执行一次。
def main() -> int:
    parser = argparse.ArgumentParser(description="编译带关文件丢锁修复的 _sqlite3 模块（用目标运行时的解释器运行）")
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
        extract(args.cpython, CPYTHON_SHA256[version], "Modules/_sqlite/", work)
        extract(args.cpython, CPYTHON_SHA256[version], "LICENSE", work)
        extract(args.sqlite, SQLITE_SHA256, "sqlite3", work)
        package = compile_module(work, args.cc)
        built = verify(package)
        wheel = write_wheel(package, work / "LICENSE", args.output)
    print(json.dumps({"wheel": str(wheel), "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                      "sqlite": built[0], "source_id": built[1]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
