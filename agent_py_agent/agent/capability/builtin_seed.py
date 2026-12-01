# LLM: 本模块消费原globalguard及调用者已建立的准确共享父根；正式Home初始化负责rooted创建，禁止镜像器猜祖先或放宽no-follow。
# 模块用途: 在已有规范共享根内重建内置Skill及管理员派生索引；不负责初始化Home，不替代运行时SkillsService。
"""把 skill 同步进 home,让内置和用户自定义 skill 都自动可见、可被检索。

两类 skill:
- 内置(随仓库发布,源码 skills/builtin/):全量镜像到 home/shared/builtin/。
- 用户自定义(用户自己丢进 home/shared/skills/):原地不动,只扫描索引。

每次 ensure_my_agent_home 时:① 镜像内容与源码内置 skill 不一致时重建 shared/builtin(覆盖同名、删源码
已移除的);② 扫描 shared/builtin + shared/skills 下所有 SKILL.md,合并写进
shared/indexes/skills.jsonl 作为管理员可读的派生清单。运行时发现只走唯一 SkillsService，
不读取这个索引。fingerprint 幂等:内置源码或用户 skill 任一改动才重建,否则跳过。
管理员显式刷新(refresh_skill_index)不看旧指纹强制重扫，并递增进程公开技能代次让活跃服务下一轮复核。
扫描不跟随符号链接、深度/数量/文件大小有界；单条坏 SKILL.md 只进 skipped_invalid。索引与指纹原子替换。
fingerprint 标记写 cache、不进 skill 目录,保证 shared/builtin 零中间态文件。
tools/workflows/role_templates 暂无统一文件格式,不在此自动索引。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import threading
from pathlib import Path

from ..common.json_io import jsonl_lines
from ..common.nofollow_fs import ensure_private_dir, write_text_atomic_beneath

# capability/builtin_seed.py -> parents[2] = agent_py_agent
_BUILTIN_SRC = Path(__file__).resolve().parents[2] / "skills" / "builtin"
# 同进程串行重建镜像、索引与指纹，启动同步与管理员刷新不能交错删除复制或互相覆盖。
_SYNC_LOCK = threading.Lock()
_LOGGER = logging.getLogger(__name__)


# 函数用途: 构造一条结构化跳过记录（路径、来源、错误码与说明），供回执与告警日志共用。
def _skip(path: Path, source: str, code: str, message: str) -> dict[str, str]:
    from .skill_service import _DESCRIPTION_MAX_CHARS

    return {"path": str(path), "source": source, "code": code, "message": message[:_DESCRIPTION_MAX_CHARS]}


# LLM: 全程 lstat 语义：链接目录不下探、链接文件不读，均以 SKILL_PATH_ESCAPE 记入 skipped；隐藏目录与超过
#   _MAX_SCAN_DEPTH 的层级不进入（与 SkillsService 可见性一致）。每根访问路径数与 Skill 目录数都有上限，
#   超限记 SKILL_ROOT_LIMIT 并截断；根本身不是真实目录时按缺失处理，链接根另记一条。
# 函数用途: 有界列出一个根下的 Skill 目录与普通文件，供索引、指纹与内置镜像共用同一扫描规则。
def _scan_tree(root: Path, source: str = "", skipped: list[dict] | None = None) -> tuple[list[Path], list[Path]]:
    from .skill_service import (
        _MAX_SCAN_DEPTH,
        _MAX_SKILLS_PER_ROOT_COUNT,
        _PROCESS_ROOT_CACHE_MAX_PATHS,
    )

    notes = skipped if skipped is not None else []
    try:
        mode = os.lstat(root).st_mode
    except OSError:
        return [], []
    if stat.S_ISLNK(mode):
        notes.append(_skip(root, source, "SKILL_PATH_ESCAPE", "skill root is a symlink"))
    if not stat.S_ISDIR(mode):
        return [], []
    skill_dirs: list[Path] = []
    files: list[Path] = []
    pending, seen = [(root, 0)], 0
    while pending:
        directory, depth = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            notes.append(_skip(directory, source, "SKILL_READ_FAILED", type(exc).__name__))
            continue
        for entry in entries:
            seen += 1
            if seen > _PROCESS_ROOT_CACHE_MAX_PATHS:
                notes.append(_skip(root, source, "SKILL_ROOT_LIMIT", f"path count exceeds {_PROCESS_ROOT_CACHE_MAX_PATHS}"))
                pending = []
                break
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    if not entry.name.startswith("."):
                        notes.append(_skip(path, source, "SKILL_PATH_ESCAPE", "symlink rejected"))
                elif entry.is_dir(follow_symlinks=False):
                    if not entry.name.startswith(".") and depth < _MAX_SCAN_DEPTH:
                        pending.append((path, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    files.append(path)
                    if entry.name == "SKILL.md":
                        skill_dirs.append(directory)
            except OSError as exc:
                notes.append(_skip(path, source, "SKILL_READ_FAILED", type(exc).__name__))
    skill_dirs.sort()
    if len(skill_dirs) > _MAX_SKILLS_PER_ROOT_COUNT:
        notes.append(_skip(root, source, "SKILL_ROOT_LIMIT", f"skill count exceeds {_MAX_SKILLS_PER_ROOT_COUNT}"))
        del skill_dirs[_MAX_SKILLS_PER_ROOT_COUNT:]
    return skill_dirs, sorted(files)


def _skill_dirs(root: Path) -> list[Path]:
    """root 下所有含 SKILL.md 的目录(有界层级与数量,不跟随符号链接)。"""
    return _scan_tree(root)[0]


# LLM: O_NOFOLLOW|O_NONBLOCK 打开，扫描后被换成链接或特殊文件的叶子不读正文；超过 MAX_SKILL_BYTES 只记大小与时刻。
# 函数用途: 为指纹取一个文件的有界内容输入，读失败返回错误标记而不中断整次指纹。
def _bounded_bytes(path: Path) -> bytes:
    from .skills import MAX_SKILL_BYTES

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with open(path, "rb", opener=lambda name, _flags: os.open(name, flags)) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SKILL_BYTES:
                return repr(("<unhashed>", info.st_mode, info.st_size, info.st_mtime_ns)).encode()
            return stream.read(MAX_SKILL_BYTES + 1)
    except OSError as exc:
        return f"<unreadable:{type(exc).__name__}>".encode()


def _fingerprint(roots: list[Path]) -> str:
    """多个 skill 根的内容指纹:相对路径 + 文件字节,任一 skill 增删改即变(有界扫描,不跟随链接)。"""
    digest = hashlib.sha256()
    for root in roots:
        try:
            present = stat.S_ISDIR(os.lstat(root).st_mode)
        except OSError:
            present = False
        if not present:
            digest.update(b"<absent>\0")
            continue
        for file in _scan_tree(root)[1]:
            digest.update(str(file.relative_to(root)).encode("utf-8"))
            digest.update(b"\0")
            digest.update(_bounded_bytes(file))
            digest.update(b"\0")
    return digest.hexdigest()


# LLM: 单条 SKILL.md 读取、头部或侧开关解析失败只进 skipped，不阻断同根其它条目；与运行时一致要求有头部与描述。
# 函数用途: 把一个根下的 Skill 目录逐条转成索引记录，坏条目隔离为结构化跳过项。
def _index_records(root: Path, source: str, skipped: list[dict]) -> list[dict[str, object]]:
    from .skills import parse_skill_file

    records: list[dict[str, object]] = []
    for skill_dir in _scan_tree(root, source, skipped)[0]:
        skill_md = skill_dir / "SKILL.md"
        try:
            card = parse_skill_file(skill_md, source=source, require_frontmatter=True)
        except OSError as exc:
            skipped.append(_skip(skill_md, source, "SKILL_READ_FAILED", f"{type(exc).__name__}: {exc}"))
            continue
        except (ValueError, TypeError) as exc:
            skipped.append(_skip(skill_md, source, "SKILL_PARSE_FAILED", f"{type(exc).__name__}: {exc}"))
            continue
        records.append({
            "id": card.name,
            "name": card.name,
            "kind": "skill",
            "source": source,
            "path": str(skill_md),
            "description": card.description,
        })
    return records


# LLM: 调用者须先建立shared_builtin_dir.parent准确规范根；原globalguard后核root/父目录no-follow，再原删除/完整复制，不上探祖先补根。
# 函数用途: 在已有共享父根内重建私有Skill镜像；新目录0700、copy2源权限及既有权限不变，受管链接与W写入仍拒绝。
def _mirror_builtin(src: Path, shared_builtin_dir: Path) -> None:
    """全量镜像源码内置 skill 到 shared/builtin(清旧重建)。只动 shared/builtin。"""
    ensure_private_dir(shared_builtin_dir, canonical_root=shared_builtin_dir.parent)
    if shared_builtin_dir.exists():
        shutil.rmtree(shared_builtin_dir, ignore_errors=True)
    ensure_private_dir(shared_builtin_dir, canonical_root=shared_builtin_dir.parent)
    for skill_dir in _skill_dirs(src):
        target = shared_builtin_dir / skill_dir.relative_to(src)
        ensure_private_dir(target.parent, canonical_root=shared_builtin_dir)
        shutil.copytree(skill_dir, target)


def _count_index_lines(skills_index_jsonl: Path) -> int:
    if not skills_index_jsonl.is_file():
        return 0
    # JSONL 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法正文字符处切开记录。
    return sum(1 for line in jsonl_lines(skills_index_jsonl.read_text(encoding="utf-8")) if line.strip())


# 函数用途: 判断已落盘指纹是否与本次计算一致（缺失或不同即需重建）。
def _fingerprint_matches(fingerprint_file: Path, fingerprint: str) -> bool:
    return fingerprint_file.is_file() and fingerprint_file.read_text(encoding="utf-8").strip() == fingerprint


# LLM: 父目录沿用原 mkdir 语义；叶子经 nofollow_fs 同目录临时文件、fsync 后 os.replace，读者只见完整旧版或新版。
# 函数用途: 原子替换一个派生文本文件（索引或指纹）。
def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic_beneath(path.parent, (path.name,), text)


# LLM: 调用方持 _SYNC_LOCK。先核共享父根 no-follow（失败即抛、不写任何文件）；镜像只在内容与源不一致时重建，
#   shared/skills 变化不再整树删除重拷 shared/builtin。指纹最后写：中途失败不留新指纹，下次仍会重建。
# 函数用途: 重扫 shared/builtin 与 shared/skills，原子写入索引与指纹并返回结构化回执。
def _rebuild_locked(
    shared_builtin_dir: Path,
    shared_skills_dir: Path,
    skills_index_jsonl: Path,
    fingerprint_file: Path,
    fingerprint: str,
) -> dict[str, object]:
    ensure_private_dir(shared_builtin_dir, canonical_root=shared_builtin_dir.parent)
    if _fingerprint([_BUILTIN_SRC]) != _fingerprint([shared_builtin_dir]):
        _mirror_builtin(_BUILTIN_SRC, shared_builtin_dir)
    skipped: list[dict] = []
    records = _index_records(shared_builtin_dir, "builtin", skipped)
    shared = _index_records(shared_skills_dir, "custom", skipped)
    records += shared
    _write_atomic(skills_index_jsonl, "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records))
    _write_atomic(fingerprint_file, fingerprint)
    for entry in skipped:
        _LOGGER.warning("skill index entry skipped: %s", json.dumps(entry, ensure_ascii=False, sort_keys=True))
    return {"total_skills": len(records), "shared_skills": len(shared), "skipped_invalid": skipped}


# 调用方先建立共享父目录，镜像与派生索引按同一指纹幂等更新。
def sync_skill_index(
    shared_builtin_dir: Path,
    shared_skills_dir: Path,
    skills_index_jsonl: Path,
    fingerprint_file: Path,
) -> int:
    """镜像内置 skill 到 shared/builtin + 扫描 builtin/custom 合并写 skills.jsonl 索引。

    返回索引里的 skill 总数(内置 + 用户自定义)。fingerprint 幂等:源码内置或用户自定义
    任一改动才重建,fingerprint 写 fingerprint_file(cache,不进 skill 目录)。半成品(中途
    被打断)不写 fingerprint,下次启动自动重建。重建后递增进程公开技能代次。
    """
    # 未变时（每次 Agent 构造的常态）不取锁；只有需要重建时串行，并在锁内复核是否刚被别的线程按同一指纹重建。
    fingerprint = _fingerprint([_BUILTIN_SRC, shared_skills_dir])
    if _fingerprint_matches(fingerprint_file, fingerprint):
        return _count_index_lines(skills_index_jsonl)
    with _SYNC_LOCK:
        if _fingerprint_matches(fingerprint_file, fingerprint):
            return _count_index_lines(skills_index_jsonl)
        receipt = _rebuild_locked(shared_builtin_dir, shared_skills_dir, skills_index_jsonl, fingerprint_file, fingerprint)
    from .skill_service import bump_public_skill_generation

    bump_public_skill_generation()
    return int(receipt["total_skills"])


# LLM: 管理员显式刷新不看旧指纹，强制重扫并原子重写；完成后递增进程公开技能代次，活跃服务下一轮复核共享/内置根。
# 函数用途: 执行一次共享技能刷新，返回 {ok,total_skills,shared_skills,generation,fingerprint,skipped_invalid}。
def refresh_skill_index(
    shared_builtin_dir: Path,
    shared_skills_dir: Path,
    skills_index_jsonl: Path,
    fingerprint_file: Path,
) -> dict[str, object]:
    from .skill_service import bump_public_skill_generation

    with _SYNC_LOCK:
        fingerprint = _fingerprint([_BUILTIN_SRC, shared_skills_dir])
        receipt = _rebuild_locked(shared_builtin_dir, shared_skills_dir, skills_index_jsonl, fingerprint_file, fingerprint)
    return {
        "ok": True,
        "total_skills": receipt["total_skills"],
        "shared_skills": receipt["shared_skills"],
        "generation": bump_public_skill_generation(),
        "fingerprint": fingerprint,
        "skipped_invalid": receipt["skipped_invalid"],
    }
