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
根缺失(ENOENT)是有效空清单；已存在的根无法完整枚举时整次发布失败，保留上一代索引、镜像、指纹与代次。
发布按 Home 跨进程单写者(指纹旁 .lock 的 flock)串行；指纹文件记录"来源指纹+索引正文"的同一代次摘要，
旧索引配新指纹(交错、中断或外部改写)必然不匹配，下一次普通同步即重建。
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
import time
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from ..common.bounded_read import read_at_most
from ..common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from ..common.json_io import jsonl_lines, locked_json_path
from ..common.nofollow_fs import NoFollowPathError, ensure_private_dir, write_text_atomic_beneath

# capability/builtin_seed.py -> parents[2] = agent_py_agent
_BUILTIN_SRC = Path(__file__).resolve().parents[2] / "skills" / "builtin"
# 同进程串行重建镜像、索引与指纹，启动同步与管理员刷新不能交错删除复制或互相覆盖。
_SYNC_LOCK = threading.Lock()
_LOGGER = logging.getLogger(__name__)


# LLM: 只标记"已存在的受管根本身无法完整枚举"(保留原 errno)；管理员刷新照常按 OSError 走结构化失败，
#   构造期同步据此保留上一代并记告警，不与规范父根缺失、写入失败等其它 OSError 混同。
# 类用途: 表示一个已存在的技能根无法完整枚举，发布方须保留上一代索引、镜像、指纹与代次。
class SkillRootUnreadableError(OSError):
    pass


# LLM: 根缺失(ENOENT/ENOTDIR)返回 None，是有效空清单；其它根级错误转为 SkillRootUnreadableError，中断原样上抛。
# 函数用途: 以 lstat 语义读取技能根类型，区分缺失与不可读。
def _root_mode(root: Path) -> int | None:
    try:
        return os.lstat(root).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    except InterruptedError:
        raise
    except OSError as exc:
        raise SkillRootUnreadableError(exc.errno, f"skill root cannot be read ({type(exc).__name__})", str(root)) from exc


# 函数用途: 构造一条结构化跳过记录（路径、来源、错误码与说明），供回执与告警日志共用。
def _skip(path: Path, source: str, code: str, message: str) -> dict[str, str]:
    from .skill_service import _DESCRIPTION_MAX_CHARS

    return {"path": str(path), "source": source, "code": code, "message": message[:_DESCRIPTION_MAX_CHARS]}


# LLM: 全程 lstat 语义：链接目录不下探、链接文件不读，均以 SKILL_PATH_ESCAPE 记入 skipped；隐藏目录与超过
#   _MAX_SCAN_DEPTH 的层级不进入（与 SkillsService 可见性一致）。每根访问路径数与 Skill 目录数都有上限，
#   超限记 SKILL_ROOT_LIMIT 并截断：按名升序先序遍历、边列边计，单目录最多取剩余路径额度加一项，Skill 目录
#   到上限加一即停（先序升序下已见目录正是排序后的前缀），不先物化整目录或整棵树再过滤。
#   根缺失(ENOENT/ENOTDIR)或不是真实目录时按缺失处理，链接根另记一条；已存在的根本身 lstat/列目录失败(EACCES/EIO等)
#   原样上抛，不能当作空清单发布；根以下单个目录失败只记 SKILL_READ_FAILED，不挡其它条目。
# 函数用途: 有界列出一个根下的 Skill 目录与普通文件，供索引、指纹、内置镜像与运行时公开根发现共用同一扫描规则。
def _scan_tree(root: Path, source: str = "", skipped: list[dict] | None = None) -> tuple[list[Path], list[Path]]:
    from .skill_service import (
        _MAX_SCAN_DEPTH,
        _MAX_SKILLS_PER_ROOT_COUNT,
        _PROCESS_ROOT_CACHE_MAX_PATHS,
    )

    notes = skipped if skipped is not None else []
    mode = _root_mode(root)
    if mode is None:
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
                entries = sorted(islice(iterator, _PROCESS_ROOT_CACHE_MAX_PATHS - seen + 1), key=lambda entry: entry.name)
        except OSError as exc:
            if directory == root:
                if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                    return [], []
                if isinstance(exc, InterruptedError):
                    raise
                raise SkillRootUnreadableError(
                    exc.errno, f"skill root cannot be listed ({type(exc).__name__})", str(root)) from exc
            notes.append(_skip(directory, source, "SKILL_READ_FAILED", type(exc).__name__))
            continue
        children: list[tuple[Path, int]] = []
        for entry in entries:
            seen += 1
            if seen > _PROCESS_ROOT_CACHE_MAX_PATHS:
                notes.append(_skip(root, source, "SKILL_ROOT_LIMIT", f"path count exceeds {_PROCESS_ROOT_CACHE_MAX_PATHS}"))
                pending = children = []
                break
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    if not entry.name.startswith("."):
                        notes.append(_skip(path, source, "SKILL_PATH_ESCAPE", "symlink rejected"))
                elif entry.is_dir(follow_symlinks=False):
                    if not entry.name.startswith(".") and depth < _MAX_SCAN_DEPTH:
                        children.append((path, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    files.append(path)
                    if entry.name == "SKILL.md":
                        skill_dirs.append(directory)
            except OSError as exc:
                notes.append(_skip(path, source, "SKILL_READ_FAILED", type(exc).__name__))
        if len(skill_dirs) > _MAX_SKILLS_PER_ROOT_COUNT:
            break
        pending.extend(reversed(children))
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
            return read_at_most(stream, MAX_SKILL_BYTES + 1)
    except OSError as exc:
        return f"<unreadable:{type(exc).__name__}>".encode()


def _fingerprint(roots: list[Path]) -> str:
    """多个 skill 根的内容指纹:相对路径 + 文件字节,任一 skill 增删改即变(有界扫描,不跟随链接)。"""
    digest = hashlib.sha256()
    for root in roots:
        mode = _root_mode(root)
        if mode is None or not stat.S_ISDIR(mode):
            digest.update(b"<absent>\0")
            continue
        for file in _scan_tree(root)[1]:
            digest.update(str(file.relative_to(root)).encode("utf-8"))
            digest.update(b"\0")
            digest.update(_bounded_bytes(file))
            digest.update(b"\0")
    return digest.hexdigest()


# LLM: 单条 SKILL.md 读取、头部或侧开关解析失败只进 skipped，不阻断同根其它条目；与运行时一致要求有头部与描述。
#   正文经运行时同一已核验读口（受管根逐段 no-follow + fstat 同一 inode）读取，并用运行时同一份文本建卡，
#   链接、非普通文件或多硬链接与运行时一样记 SKILL_PATH_ESCAPE。
# 函数用途: 把一个根下的 Skill 目录逐条转成索引记录，坏条目隔离为结构化跳过项。
def _index_records(root: Path, source: str, skipped: list[dict]) -> list[dict[str, object]]:
    from .skill_service import (
        SkillManifestItem,
        SkillRoot,
        _card_from_manifest_text,
        _read_managed_skill_text,
    )
    from .skills import skill_enabled, split_skill_frontmatter

    managed_root = SkillRoot(root, "builtin" if source == "builtin" else "shared")
    records: list[dict[str, object]] = []
    for skill_dir in _scan_tree(root, source, skipped)[0]:
        skill_md = skill_dir / "SKILL.md"
        try:
            text = _read_managed_skill_text(root, skill_md)
            card = _card_from_manifest_text(SkillManifestItem(managed_root, skill_md, text, ""))
            skill_enabled(skill_md, split_skill_frontmatter(text)[0])
        except NoFollowPathError as exc:
            skipped.append(_skip(skill_md, source, "SKILL_PATH_ESCAPE", f"{type(exc).__name__}: {exc}"))
            continue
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


# LLM: 指纹文件不只记来源：同时承诺与之配对的索引正文；任何一边被另一发布者、中断或外部改写替换都不再匹配。
# 函数用途: 计算"来源指纹 + 索引正文"这一代已发布结果的可验证指纹。
def _generation_fingerprint(fingerprint: str, index_bytes: bytes) -> str:
    return hashlib.sha256(fingerprint.encode("utf-8") + b"\0" + index_bytes).hexdigest()


# LLM: 快路径只读两份小文件、不取锁：指纹须同时配上当前来源与当前索引正文；缺失、不配或旧格式都返回 None 走重建。
#   JSONL 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法正文字符处切开记录。
# 函数用途: 已发布代次与本次来源指纹一致时返回索引条数，否则返回 None。
def _published_count(skills_index_jsonl: Path, fingerprint_file: Path, fingerprint: str) -> int | None:
    if not fingerprint_file.is_file() or not skills_index_jsonl.is_file():
        return None
    index_bytes = skills_index_jsonl.read_bytes()
    if fingerprint_file.read_text(encoding="utf-8").strip() != _generation_fingerprint(fingerprint, index_bytes):
        return None
    return sum(1 for line in jsonl_lines(index_bytes.decode("utf-8")) if line.strip())


# LLM: 先核共享父根 no-follow（失败即抛、不建 cache 也不写任何文件），再取进程内锁与同一 Home 的跨进程写者锁
#   （指纹旁 .lock 的 flock，沿 locked_json_path）：启动同步、CLI 与 Gateway 刷新按 Home 串行，镜像删除复制不交错。
#   两层锁共用一个截止点，最多等既有可信窗 CACHE_TRUST_AGE_SECONDS（运行时本就容忍这段陈旧），超时抛 BlockingIOError。
# 函数用途: 进入共享技能索引与内置镜像的单写者发布区。
@contextmanager
def _publisher(shared_builtin_dir: Path, fingerprint_file: Path):
    deadline = time.monotonic() + CACHE_TRUST_AGE_SECONDS
    if not _SYNC_LOCK.acquire(timeout=CACHE_TRUST_AGE_SECONDS):
        raise BlockingIOError("shared skill index publisher is busy")
    try:
        ensure_private_dir(shared_builtin_dir, canonical_root=shared_builtin_dir.parent)
        with locked_json_path(fingerprint_file, deadline_s=deadline):
            yield
    finally:
        _SYNC_LOCK.release()


# LLM: 构造期同步不能因共享根暂不可读或另一发布者久占写者锁而失败或久等：保留上一代索引、指纹与代次，
#   记一条告警后返回现有索引条数（缺失为 0）；管理员刷新不走这里，仍如实失败。
# 函数用途: 构造期同步放弃本次发布时，返回上一代已发布索引的条数。
def _keep_published(skills_index_jsonl: Path, exc: OSError) -> int:
    _LOGGER.warning("shared skill index kept at the last published generation: %s: %s", type(exc).__name__, exc)
    try:
        text = skills_index_jsonl.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0
    return sum(1 for line in jsonl_lines(text) if line.strip())


# LLM: 父目录沿用原 mkdir 语义；叶子经 nofollow_fs 同目录临时文件、fsync 后 os.replace，读者只见完整旧版或新版。
# 函数用途: 原子替换一个派生文本文件（索引或指纹）。
def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic_beneath(path.parent, (path.name,), text)


# LLM: 调用方在 _publisher 内。先核共享父根 no-follow（失败即抛、不写任何文件）；先完整枚举 shared/skills，
#   整根不可读即在任何写入前失败。镜像只在内容与源不一致时重建，shared/skills 变化不再整树删除重拷 shared/builtin。
#   指纹最后写且承诺本次索引正文：中途失败不留新指纹，下次仍会重建。
# 函数用途: 重扫 shared/builtin 与 shared/skills，原子写入索引与代次指纹并返回结构化回执。
def _rebuild_locked(
    shared_builtin_dir: Path,
    shared_skills_dir: Path,
    skills_index_jsonl: Path,
    fingerprint_file: Path,
    fingerprint: str,
) -> dict[str, object]:
    ensure_private_dir(shared_builtin_dir, canonical_root=shared_builtin_dir.parent)
    custom_skipped: list[dict] = []
    shared = _index_records(shared_skills_dir, "custom", custom_skipped)
    if _fingerprint([_BUILTIN_SRC]) != _fingerprint([shared_builtin_dir]):
        _mirror_builtin(_BUILTIN_SRC, shared_builtin_dir)
    skipped: list[dict] = []
    records = _index_records(shared_builtin_dir, "builtin", skipped) + shared
    skipped += custom_skipped
    index_text = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    generation_fingerprint = _generation_fingerprint(fingerprint, index_text.encode("utf-8"))
    _write_atomic(skills_index_jsonl, index_text)
    _write_atomic(fingerprint_file, generation_fingerprint)
    for entry in skipped:
        _LOGGER.warning("skill index entry skipped: %s", json.dumps(entry, ensure_ascii=False, sort_keys=True))
    return {"total_skills": len(records), "shared_skills": len(shared), "skipped_invalid": skipped,
            "fingerprint": generation_fingerprint}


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
    # 未变时（每次 Agent 构造的常态）不取锁；只有需要重建时按 Home 跨进程串行（有界等待），并在锁内重读来源指纹，
    # 复核是否刚被别的线程或进程按同一来源发布完成。根不可读或等锁超时保留上一代、不报错。
    try:
        fingerprint = _fingerprint([_BUILTIN_SRC, shared_skills_dir])
        published = _published_count(skills_index_jsonl, fingerprint_file, fingerprint)
        if published is not None:
            return published
        with _publisher(shared_builtin_dir, fingerprint_file):
            fingerprint = _fingerprint([_BUILTIN_SRC, shared_skills_dir])
            published = _published_count(skills_index_jsonl, fingerprint_file, fingerprint)
            if published is not None:
                return published
            receipt = _rebuild_locked(
                shared_builtin_dir, shared_skills_dir, skills_index_jsonl, fingerprint_file, fingerprint)
    except (SkillRootUnreadableError, BlockingIOError) as exc:
        return _keep_published(skills_index_jsonl, exc)
    from .skill_service import bump_public_skill_generation

    bump_public_skill_generation()
    return int(receipt["total_skills"])


# LLM: 管理员显式刷新不看旧指纹，在同一 Home 写者锁内重读来源并原子重写；完成后才递增进程公开技能代次，
#   活跃服务下一轮复核共享/内置根。整根不可枚举时异常原样上抛，上一代索引、镜像、指纹与代次均不变。
# 函数用途: 执行一次共享技能刷新，返回 {ok,total_skills,shared_skills,generation,fingerprint,skipped_invalid}。
def refresh_skill_index(
    shared_builtin_dir: Path,
    shared_skills_dir: Path,
    skills_index_jsonl: Path,
    fingerprint_file: Path,
) -> dict[str, object]:
    from .skill_service import bump_public_skill_generation

    with _publisher(shared_builtin_dir, fingerprint_file):
        fingerprint = _fingerprint([_BUILTIN_SRC, shared_skills_dir])
        receipt = _rebuild_locked(shared_builtin_dir, shared_skills_dir, skills_index_jsonl, fingerprint_file, fingerprint)
    return {
        "ok": True,
        "total_skills": receipt["total_skills"],
        "shared_skills": receipt["shared_skills"],
        "generation": bump_public_skill_generation(),
        "fingerprint": receipt["fingerprint"],
        "skipped_invalid": receipt["skipped_invalid"],
    }
