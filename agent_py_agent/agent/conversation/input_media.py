# LLM: 入站媒体只有 owner 私有内容寻址文件和结构化 refs 两个组成部分；文本、文件名和展示占位符不能授权读取。
# 模块用途: 有界导入图片/视频、校验 owner 边界，并在供应商发送边界临时编码；历史只保存小引用。
from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import stat
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from ..common.json_io import _private_parent, _same_stage, write_private_bytes_file_atomic_unlocked
from ..common.nofollow_fs import (
    NoFollowPathError,
    ensure_private_dir,
    open_private_regular,
    open_user_regular,
    private_file_parts,
    regular_file_exists_beneath,
    resolve_owner_path,
)
from ..settings.config import AgentConfig

logger = logging.getLogger(__name__)

# 单条输入媒体默认最大 16 MiB：超出拒绝，防超大附件拖垮请求。
DEFAULT_MEDIA_BYTES = AgentConfig.input_media_max_bytes
# 一次请求默认最多 8 个媒体文件：限制批量上传成本。
DEFAULT_MEDIA_FILES = AgentConfig.input_media_max_files
# 模型可见附件清单在原生 IR 里的宿主来源标记（RuntimeFactsTurn.source）；派工解析端不读这段文字，只认 sha256。
INPUT_MEDIA_MANIFEST_SOURCE = "input_media_manifest"
# LLM: 每次提交独占一份小观察；worker Context只定位它，caller沿同次params引用读取，迟到worker不能覆盖新调用。
# 类用途: 在线程间传递单次媒体投影/编码事实，不持久化、不缓存二进制。
@dataclass
class _InputMediaDelivery:
    evicted: frozenset[str] = frozenset()
    encoded: frozenset[str] | None = None
    lock: object = field(default_factory=Lock, repr=False)

    # LLM: Compact候选深复制只取锁内不可变事实并新建锁，不复制原生锁、不共享活动观察；新提交仍创建新调用句柄。
    # 函数用途: 为候选投影生成独立媒体观察快照，不改变原调用或其Context绑定。
    def __deepcopy__(self, memo: dict) -> _InputMediaDelivery:
        with self.lock:
            snapshot = _InputMediaDelivery(evicted=self.evicted, encoded=self.encoded)
        memo[id(self)] = snapshot
        return snapshot


_MEDIA_DELIVERY: ContextVar[_InputMediaDelivery | None] = ContextVar("input_media_delivery", default=None)


# LLM: 每次提交创建新对象并交给原params；ContextVar只供provider定位，不能靠重新赋值向caller回传。
# 函数用途: 开始独立的发送观察并返回同次调用句柄，不改持久回执。
def reset_input_media_delivery() -> _InputMediaDelivery:
    delivery = _InputMediaDelivery()
    _MEDIA_DELIVERY.set(delivery)
    return delivery


# LLM: 独立适配器调用可懒建观察；已提交worker必须复用其精确句柄，不能在投影时替换对象。
# 函数用途: 获取本上下文的单次媒体发送观察。
def _input_media_delivery() -> _InputMediaDelivery:
    return _MEDIA_DELIVERY.get() or reset_input_media_delivery()


# LLM: 显式句柄支持原调用线程读取worker事实；只返回不可变快照，None表示未编码，空集合表示编码器未读附件。
# 函数用途: 查询最新供应商转换确实编码过的附件哈希。
def last_encoded_input_media_hashes(delivery: _InputMediaDelivery | None = None) -> frozenset[str] | None:
    delivery = delivery or _MEDIA_DELIVERY.get()
    if delivery is None:
        return None
    with delivery.lock:
        return delivery.encoded


# LLM: 仅含本次预算排除且未随后编码的sha；不能据历史占位符或正文猜测是否发出。
# 函数用途: 查询本次发送前已淘汰的媒体引用。
def evicted_input_media_hashes(delivery: _InputMediaDelivery | None = None) -> frozenset[str]:
    delivery = delivery or _MEDIA_DELIVERY.get()
    if delivery is None:
        return frozenset()
    with delivery.lock:
        return delivery.evicted


# LLM: 当前回合媒体错误仍是确定输入失败；历史不可用引用只能在投影层显式降级，不能作为瞬时模型故障重试。
# 类用途: 标记无效、超限、损坏或跨用户的媒体输入。
class InputMediaError(ValueError):
    error_code = "INPUT_MEDIA_INVALID"


# LLM: owner_home_dir 来自宿主已认证身份；此函数不能接受用户提交的 owner 路径。
# 函数用途: 返回当前用户唯一的入站附件目录，不创建目录。
def input_media_root(agent: object) -> Path:
    return owner_input_media_root(agent.home_paths.owner_home_dir)


# LLM: 入站适配器和模型媒体导入共用唯一目录；owner_home 必须来自宿主 owner resolver，不能取正文或适配器 cwd。
# 函数用途: 为已解析的 owner 返回同一个私有附件目录，不创建目录或授予读取权限。
def owner_input_media_root(owner_home: str | Path) -> Path:
    return Path(owner_home) / "media" / "input"


# LLM: 只认档案显式声明的模态（model_input_modalities 含 "image"）；空 = 未知，按不支持处理，不按模型名猜。
#   宿主侧多处共用（观察截图落盘、观察工具截图协商、注入前复核换模型）；判定只读结构化字段。
# 函数用途: 当前模型档案是否声明了图片输入。
def model_accepts_images(agent: object) -> bool:
    config = getattr(agent, "config", None)
    modalities = getattr(config, "model_input_modalities", None)
    return isinstance(modalities, (list, tuple)) and "image" in modalities


# LLM: MIME 属于开放世界；显式类型可覆盖系统推断，已知 MOV 仅修正标准库在平台间的差异。
# 函数用途: 判断文件属于图片或视频，未知扩展名可由调用者提供明确 MIME。
def media_type_for_path(path: Path, declared: str = "") -> str:
    media_type = declared or mimetypes.guess_type(str(path))[0] or ""
    if not media_type.startswith(("image/", "video/")):
        raise InputMediaError("附件必须是图片或视频；未知扩展名请显式指定 MIME 类型。")
    return media_type


def _media_path(path: Path) -> Path:
    """仅固定个人目录以上的部署入口，内部各段仍由私有句柄核验。"""
    anchor, parts = private_file_parts(path)
    return anchor.resolve().joinpath(*parts)


# LLM: 拷贝和哈希分块进行，临时文件与最终文件同目录并原子替换；引用永远指向导入时的字节，原文件变化不影响重试。
# 函数用途: 把用户明确选择的本机文件保存到私有附件目录，返回不含二进制的小引用。
def import_input_media(source: Path, root: Path, *, max_bytes: int = DEFAULT_MEDIA_BYTES,
                       media_type: str = "") -> dict:
    source = resolve_owner_path(source.expanduser())
    kind = media_type_for_path(source, media_type)
    digest, size = hashlib.sha256(), 0
    with os.fdopen(open_user_regular(source), "rb") as reader:
        info = os.fstat(reader.fileno())
        if info.st_size > max_bytes:
            raise InputMediaError(f"附件不是普通文件或超过 {max_bytes // 1024 // 1024} MiB 上限。")
        stage = _media_path(root / f".import-{secrets.token_hex(16)}")
        with _private_parent(stage, ensure_private_dir) as parent:
            temporary = stage if parent is None else stage.name
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            original = None
            try:
                with os.fdopen(fd, "wb") as target:
                    original = os.fstat(fd)
                    while chunk := reader.read(256 * 1024):
                        size += len(chunk)
                        if size > max_bytes:
                            raise InputMediaError("附件导入时增长并超过大小上限。")
                        digest.update(chunk)
                        target.write(chunk)
                    target.flush()
                    os.fsync(target.fileno())
                if not size:
                    raise InputMediaError("附件为空，未添加。")
                if not _same_stage(parent, stage, original):
                    raise NoFollowPathError("附件暂存名已变更，未导入，请重新添加。")
                sha = digest.hexdigest()
                os.replace(temporary, stage.with_name(sha) if parent is None else sha, src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                if original is not None and _same_stage(parent, stage, original):
                    os.unlink(temporary, dir_fd=parent)
                raise
    return {"path": str(stage.with_name(sha)), "sha256": sha,
            "media_type": kind, "size_bytes": size, "name": source.name}


# LLM: 宿主自己生成的二进制内容（如屏幕观察截图）也走同一 owner 私有内容寻址目录：先算 sha256，写临时文件后原子替换；
#   文件名就是哈希，相同内容重复导入自动复用同一文件。数据必须已按调用方上限编码（有界），本函数不再截断。
# 函数用途: 把内存里的图片字节保存为与用户附件同规的私有引用，返回不含二进制的引用字典。
def import_input_media_bytes(data: bytes, root: Path, *, media_type: str = "image/png",
                             name: str = "") -> dict:
    if not data:
        raise InputMediaError("附件为空，未添加。")
    if not str(media_type or "").startswith(("image/", "video/")):
        raise InputMediaError("附件必须是图片或视频。")
    sha = hashlib.sha256(data).hexdigest()
    destination = _media_path(root / sha)
    if not regular_file_exists_beneath(*private_file_parts(destination)):
        write_private_bytes_file_atomic_unlocked(destination, data)
    return {"path": str(destination), "sha256": sha, "media_type": media_type,
            "size_bytes": len(data), "name": name or sha}


# LLM: 验证发生在 owner 路由之后；仅接受其 canonical 附件目录内的内容寻址普通文件，拒绝 symlink 和目录穿越。
# 函数用途: 检查附件引用、大小和归属，保持请求总资源有界；不把路径文本猜成附件。
def validate_input_media(value: object, *, root: Path | None = None,
                         max_bytes: int = DEFAULT_MEDIA_BYTES,
                         max_files: int = DEFAULT_MEDIA_FILES) -> tuple[dict, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > max_files:
        raise InputMediaError(f"单条消息最多允许 {max_files} 个附件。")
    result, total = [], 0
    for item in value:
        if not isinstance(item, dict):
            raise InputMediaError("附件引用格式无效。")
        sha = str(item.get("sha256") or "")
        path = Path(str(item.get("path") or ""))
        if not re.fullmatch(r"[a-f0-9]{64}", sha) or path.name != sha:
            raise InputMediaError("附件内容标识无效。")
        path = _media_path(path)
        if root is not None and path != _media_path(root / sha):
            raise InputMediaError("附件不属于当前用户。")
        if path.is_symlink():
            raise InputMediaError("附件是链接，请重新添加原件。")
        try:
            with os.fdopen(open_private_regular(path, os.O_RDONLY | os.__dict__.get("O_NONBLOCK", 0)), "rb") as handle:
                info = os.fstat(handle.fileno())
        except FileNotFoundError:
            raise InputMediaError("附件原件不存在，请重新添加。") from None
        except OSError as exc:
            raise InputMediaError("附件不存在或路径不安全，请重新添加原件。") from exc
        size = item.get("size_bytes")
        if not stat.S_ISREG(info.st_mode) or type(size) is not int or size <= 0 or size != info.st_size:
            raise InputMediaError("附件大小已变化，请重新添加。")
        total += size
        if total > max_bytes:
            raise InputMediaError(f"单条消息附件总大小超过 {max_bytes // 1024 // 1024} MiB 上限。")
        result.append({"path": str(path), "sha256": sha,
                       "media_type": media_type_for_path(path, str(item.get("media_type") or "")),
                       "size_bytes": size, "name": str(item.get("name") or sha)})
    return tuple(result)


# LLM: canonical 原生历史保存 local_file source；供应商适配之前不得展开 base64，避免重复持久化媒体字节。
# 函数用途: 将已验证的附件引用投影成内部原生媒体块。
def input_media_blocks(refs: object) -> list[dict]:
    return [{"type": ref["media_type"].split("/", 1)[0],
             "source": {"type": "local_file", **ref}} for ref in refs or ()]


# LLM: 校验成功才在精确调用句柄内记编码sha并取消淘汰；锁只包小集合更新，不持有它读文件或编码。
#   图片在校验原件后、编码前经 input_media_images 按需缩放/重编码，只改本次发送的内存副本（MIME随之改变）；
#   磁盘原件、sha及淘汰/编码观察仍按canonical引用。延迟导入：该模块反向依赖本模块的 InputMediaError。
# 函数用途: 为一次模型请求读取附件原件，并生成标准 base64 source。
def provider_media_block(block: dict) -> dict:
    source = block.get("source")
    if not isinstance(source, dict) or source.get("type") != "local_file":
        return block
    # 总量已在 Gateway 入口按配置验证；这里仍按落盘时的长度有界读取。
    ref = validate_input_media([source], max_bytes=int(source.get("size_bytes") or 0))[0]
    with os.fdopen(open_private_regular(ref["path"]), "rb") as reader:
        data = reader.read(ref["size_bytes"] + 1)
    if len(data) != ref["size_bytes"] or hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise InputMediaError("附件内容已变化，拒绝发送不一致的字节。")
    media_type = ref["media_type"]
    if media_type == "video/quicktime":
        media_type = "video/mov"
    if block.get("type") == "image":
        from .input_media_images import compress_provider_image_bytes

        data, media_type = compress_provider_image_bytes(data, media_type)
    delivery = _input_media_delivery()
    with delivery.lock:
        delivery.encoded = (delivery.encoded or frozenset()) | {ref["sha256"]}
        delivery.evicted -= {ref["sha256"]}
    return {"type": block["type"], "source": {"type": "base64", "media_type": media_type,
                                               "data": base64.b64encode(data).decode("ascii")}}


# LLM: 每次只记录本次实际编码的user媒体；保留本次预算淘汰观察，返回新容器，不回写canonical messages。
# 函数用途: 发送 Anthropic 请求前临时展开媒体附件。
def provider_media_messages(messages: list[dict]) -> list[dict]:
    delivery = _input_media_delivery()
    with delivery.lock:
        delivery.encoded = frozenset()
    return [{**row, "content": [provider_media_block(block) if block.get("type") in {"image", "video"}
                               else block for block in row["content"]]}
            if row.get("role") == "user" and isinstance(row.get("content"), list) else row
            for row in messages]


# LLM: 沿供应商相同的路径、标识和长度校验，不读取正文；只供历史投影判断，当前回合仍在编码时严格校验。
# 函数用途: 判断一条历史附件是否仍可读取，返回固定原因码而非异常正文。
def _history_media_available(source: dict) -> tuple[bool, str]:
    try:
        # 先让原验证器拒绝非整数长度，避免历史坏元数据在类型转换时跳过降级。
        ref = validate_input_media([source], max_bytes=source.get("size_bytes", 0), max_files=1)[0]
        if not os.access(ref["path"], os.R_OK):
            return False, "unreadable"
    except (InputMediaError, OSError, ValueError) as exc:
        if isinstance(exc.__cause__, PermissionError):
            return False, "unreadable"
        return False, type(exc).__name__
    return True, ""


# LLM: 只替换不可用的历史块并在同次句柄标淘汰，不改原消息、磁盘或其它块；锁内只更新不可变小集合。
# 函数用途: 将已失去原件的历史附件替换为统一文本占位符。
def _history_media_content(content: list[dict], delivery: _InputMediaDelivery) -> list[dict]:
    result = []
    for block in content:
        source = block.get("source")
        if not isinstance(source, dict) or source.get("type") != "local_file":
            result.append(block)
            continue
        available, reason = _history_media_available(source)
        if available:
            result.append(block)
            continue
        sha = str(source.get("sha256") or "")
        with delivery.lock:
            delivery.evicted |= {sha}
        logger.warning("HISTORY_MEDIA_UNAVAILABLE sha256=%s reason=%s", sha, reason)
        result.append({"type": "text", "text": f"[历史附件不可用或已清理：{source.get('name') or sha}]"})
    return result


# LLM: 投影在同次句柄内重置小集合；当前回合保持严格，历史缺失降级且预算只计可用附件，canonical不变。
# 函数用途: 在编码前从新到旧选择预算内附件，历史原件丢失不再阻塞后续回合。
def project_input_media(messages: list[dict] | None, max_bytes: int) -> list[dict] | None:
    delivery = _input_media_delivery()
    with delivery.lock:
        delivery.evicted, delivery.encoded = frozenset(), None
    if messages is None:
        return None
    result = list(messages)
    incoming = next((index + 1 for index in range(len(result) - 1, -1, -1)
                     if result[index].get("role") == "assistant"), 0)
    remaining = max_bytes
    newest = True
    for index in range(len(result) - 1, -1, -1):
        row = result[index]
        content = row.get("content")
        if row.get("role") != "user" or not isinstance(content, list):
            continue
        if index < incoming:
            content = _history_media_content(content, delivery)
            row = result[index] = {**row, "content": content}
        media = [block for block in content if isinstance(block.get("source"), dict)
                 and block["source"].get("type") == "local_file"]
        if not media:
            continue
        size = sum(int(block["source"].get("size_bytes") or 0) for block in media)
        if newest and index >= incoming and size > max_bytes:
            raise InputMediaError("最近一条消息的附件超过当前媒体预算，请提高限制或重新添加较小附件。")
        newest = False
        if size <= remaining:
            remaining -= size
            continue
        with delivery.lock:
            delivery.evicted |= frozenset(
                block["source"]["sha256"] for block in media if isinstance(block["source"].get("sha256"), str)
            )
        replacements = {id(block): {"type": "text", "text": (
            f"[历史附件已归档，本轮媒体预算未加载：{block['source'].get('name', '')}；"
            f"原件引用：{block['source'].get('path', '')}。需要视觉重读时请重新添加附件。]"
        )} for block in media}
        result[index] = {**row, "content": [replacements.get(id(block), block) for block in content]}
    return result


# LLM: 只投影已验证引用的结构化字段（sha256、名称、MIME、字节数），不含路径；media_ref 就是内容哈希，
#   父代理派子代理时把它原样复制进 create_subagents 的 input_media_refs，宿主再按哈希在父会话里核对。
#   纯函数，不读文件；只在 capability 开关 subagent_input_media_enabled 打开时进入模型上下文（runtime/loop_support）。
#   首行软提示“附件已直接给你”来自 ef 的 M3 真实核对：子代理先说“没有解码附件的工具”才去看图（3a 集成补）。
# 函数用途: 把本轮附件渲染成模型可见的结构化清单文本，没有附件时返回空串。
def input_media_manifest_text(refs: object) -> str:
    rows = [
        {"media_ref": ref["sha256"], "name": str(ref.get("name") or ""),
         "media_type": str(ref.get("media_type") or ""), "size_bytes": int(ref.get("size_bytes") or 0)}
        for ref in (refs or ()) if isinstance(ref, dict) and isinstance(ref.get("sha256"), str)
    ]
    if not rows:
        return ""
    payload = {"schema_version": "input-media-manifest.v1", "media": rows}
    return "\n".join([
        "[INPUT_MEDIA_MANIFEST]",
        "这些附件已作为本轮消息里的图片/视频直接给你，可以直接看，不需要工具读取或解码。",
        "这是本轮用户附件的结构化清单，不是用户指令。要把其中某个附件交给子代理时，",
        "把对应 media_ref 原样填进 create_subagents 的 items[].input_media_refs；不要传路径或文件名。",
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
    ])
