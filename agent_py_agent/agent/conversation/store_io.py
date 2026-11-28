# LLM: 会话存储通用 IO 原语，不依赖 Store 或执行器；保留记录边界、错误、路径及归档文件移动顺序。
# 模块用途: 为各领域共用账本读取、路径、时间和显式文件归档，避免领域对象反向依赖组装入口。
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO

from ..common.json_io import jsonl_lines, read_jsonl_text_lines
from ..runtime_errors import DataCorruptionError, runtime_error_report

_UTIME_NOFOLLOW_BY_DIR_FD = os.utime in os.supports_dir_fd and os.utime in os.supports_follow_symlinks


# LLM: 会话 JSONL 读取同时返回成功行和损坏事实；调用方不能把 load_errors 当成空账本。
# 类用途: 将账本数据与带路径、行号的读取错误一起交给领域存储。
@dataclass(frozen=True)
class JsonlReadReport:
    rows: list[dict[str, Any]]
    load_errors: list[dict[str, Any]]


# LLM: 仅按物理 LF 读取 canonical JSONL；不修复、不丢弃损坏事实，修改须联测用量与 transcript。
# 函数用途: 读取完整会话账本，返回可解析记录及逐行错误，不写文件。
def read_jsonl_report(path: Path, *, context: str) -> JsonlReadReport:
    # 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法 JSON 字符串字符处
    # 切开一条完整记录，制造假 JSON 错误并把可读账本判成损坏（真实事故见 jsonl_lines 注释）。
    try:
        lines = read_jsonl_text_lines(path)
    except OSError as exc:
        return JsonlReadReport([], [jsonl_error(exc, context, path=path)])
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        row, error = json_row(line, context=context, path=path, line_number=line_number)
        if error is not None:
            errors.append(error)
            continue
        if row is not None:
            rows.append(row)
    return JsonlReadReport(rows, errors)


# 读取 JSONL 尾部每块 64 KiB：控制读尾的 IO 粒度。
_TAIL_BLOCK_BYTES = 64 * 1024


# LLM: 尾读只按字节定位边界；上层负责舍弃不完整首行并解释 JSON，不改变文件。
# 函数用途: 分块从文件末尾读取足够行，避免分页时加载整个账本。
def _read_tail_bytes(path: Path, limit: int) -> tuple[bytes, int]:
    """按 64KB 块从文件尾部倒读，直到覆盖 limit+1 个换行或到达文件头。"""
    with path.open("rb") as handle:
        handle.seek(0, 2)
        pos = handle.tell()
        block = _TAIL_BLOCK_BYTES
        data = b""
        while pos > 0 and data.count(b"\n") <= limit:
            step = min(block, pos)
            pos -= step
            handle.seek(pos)
            data = handle.read(step) + data
    return data, pos


# LLM: 与 read_jsonl_tail_report 同窗：同样按 64KiB 块从文件尾对齐倒读，同样在"已读换行数超过 limit 或到文件头"时停，
# 窗口首个可能不完整的行同样丢弃（到文件头时保留）；只按 LF 字节切行，逐行 UTF-8 replace 解码并去掉一个行尾 CR，空白行不计。
# 修改须与 read_jsonl_tail_report 的等价测试同步；read_jsonl_tail_report 本身不经此实现，child/后台路径不受影响。
# 函数用途: 从新到旧逐行产出尾部最多 limit 条非空记录，内存只占一个块加一行，不物化整个尾部；凑够即停止读块。
def iter_jsonl_tail_lines(path: Path, *, limit: int) -> Iterator[str]:
    if limit <= 0:
        raise ValueError("tail line iteration needs a positive limit")
    texts = (_tail_line_text(raw) for raw in _tail_raw_lines(path, limit))
    return islice((text for text in texts if text.strip()), limit)


# LLM: 窗口规则的唯一实现：读块条件与原 _read_tail_bytes 相同；关窗时首段只在到达文件头时才是完整行。
# 函数用途: 从新到旧产出窗口内的完整原始行（含空行），由上层过滤与截断。
def _tail_raw_lines(path: Path, limit: int) -> Iterator[bytes]:
    with path.open("rb") as handle:
        position = handle.seek(0, 2)
        newlines = 0
        carry: deque[bytes] = deque()
        while position > 0 and newlines <= limit:
            step = min(_TAIL_BLOCK_BYTES, position)
            position -= step
            handle.seek(position)
            block = handle.read(step)
            newlines += block.count(b"\n")
            yield from _split_tail_block(block, carry)
        if position == 0 and carry:
            yield b"".join(carry)


# LLM: carry 按文件顺序保存较新块里尚未遇到行首的片段；块内第一条（最新）完整行接上它，之后清空，块首残段成为新的 carry。
# 函数用途: 从新到旧切出一个块里的完整行，跨块的行在找到其行首时一次拼接。
def _split_tail_block(block: bytes, carry: deque[bytes]) -> Iterator[bytes]:
    end = len(block)
    index = block.rfind(b"\n", 0, end)
    while index >= 0:
        yield block[index + 1:end] + b"".join(carry)
        carry.clear()
        end = index
        index = block.rfind(b"\n", 0, end)
    carry.appendleft(block[:end])


# LLM: 与整块解码后按 LF 切分等价：LF 不会出现在 UTF-8 多字节序列中，坏字节同样以 replace 处理；只去一个行尾 CR。
# 函数用途: 把倒读得到的一行原始字节变成记录文本。
def _tail_line_text(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    return text[:-1] if text.endswith("\r") else text


# LLM: 在调用方已打开的canonical描述符上以固定物理大小倒扫LF；64KiB空间、短读拒绝，不识别业务行或覆盖。
# 函数用途: 共用历史倒读与前向快照的完整尾界，半行不推进游标，追加留给下一次读取。
def complete_jsonl_end(handle: BinaryIO, size: int) -> int:
    position = size
    while position:
        step = min(position, 65536)
        position -= step
        handle.seek(position)
        block = handle.read(step)
        if len(block) != step:
            raise OSError("canonical transcript truncated during snapshot")
        index = block.rfind(b"\n")
        if index >= 0:
            return position + index + 1
    return 0


# LLM: 有界读取保持与全量读取相同的坏行和 Unicode 规则；limit 非正时读取全量，不修改账本。
# 函数用途: 给 transcript 和消息窗口提供末尾记录及读取错误。
def read_jsonl_tail_report(path: Path, *, context: str, limit: int) -> JsonlReadReport:
    """从文件尾部按块倒读最后 limit 条记录，避免大账本全量加载。

    跨块边界可能截断的首行会被丢弃（它属于更早的记录）；limit<=0 退回全量读取。"""
    if limit <= 0:
        return read_jsonl_report(path, context=context)
    try:
        data, pos = _read_tail_bytes(path, limit)
    except OSError as exc:
        return JsonlReadReport([], [jsonl_error(exc, context, path=path)])
    # 尾部倒读同样只按 LF 切记录；跨块截断的首行仍按下面的既有规则丢弃。
    lines = list(jsonl_lines(data.decode("utf-8", errors="replace")))
    if pos > 0 and lines:
        lines = lines[1:]
    selected = [line for line in lines if line.strip()][-limit:]
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line in selected:
        row, error = json_row(line, context=context, path=path, line_number=0)
        if error is not None:
            errors.append(error)
            continue
        if row is not None:
            rows.append(row)
    return JsonlReadReport(rows, errors)


# LLM: 显式时间原样归一，否则读取墙钟；不作为 Goal 单调计时或运行身份的替代。
# 函数用途: 为会话持久记录生成时间戳，允许调用方提供确定性时间。
def now(value: float | None = None) -> float:
    return float(time.time() if value is None else value)


# LLM: 保持既有会话文件名映射，不能随组件拆分改变持久路径；调用方仍须验证身份。
# 函数用途: 将显式标识转换成原账本采用的文件名片段。
def safe_file_stem(value: str) -> str:
    text = str(value or "").strip()
    return "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in text) or "unknown"


# LLM: 单行必须是 JSON 对象；语法错误与非对象都返回结构化错误，不把它们当作空记录。
# 函数用途: 解析一行会话账本并保留出错路径与行号。
def json_row(
    line: str,
    *,
    context: str,
    path: Path,
    line_number: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        row = json.loads(line)
    except json.JSONDecodeError as exc:
        return None, jsonl_error(exc, context, path=path, line_number=line_number)
    if not isinstance(row, dict):
        return None, jsonl_error(
            ValueError(f"JSONL row is {type(row).__name__}, expected object"),
            context,
            path=path,
            line_number=line_number,
        )
    return row, None


# LLM: 复用运行时错误分类并附加 canonical 路径和可用行号；不读取或修改原文件。
# 函数用途: 给领域存储生成可追踪的 JSONL 损坏报告。
def jsonl_error(
    exc: BaseException,
    context: str,
    *,
    path: Path,
    line_number: int | None = None,
) -> dict[str, Any]:
    report = runtime_error_report(exc, context=context)
    report["path"] = str(path)
    if line_number is not None:
        report["line_number"] = line_number
    return report


LEDGER_ARCHIVE_DIR = ".ledger_archive"


# LLM: 调用方先确认可归档；锁迁移失败回滚数据文件，回滚失败保留两个errno与路径供人工恢复。
# 函数用途: 将已确认可归档的单个账本文件及锁移入归档目录，返回是否成功。
def archive_ledger_file(src: Path, archive_dir: Path) -> bool:
    """把单个账本文件(及其 .lock)移入归档目录;文件已被并发清走则视为成功(幂等)。"""
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        src.rename(archive_dir / src.name)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    lock = Path(f"{src}.lock")
    try:
        lock.rename(archive_dir / lock.name)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger = logging.getLogger(__name__)
        try:
            (archive_dir / src.name).rename(src)
        except OSError as rollback_exc:
            logger.error(
                "LEDGER_ARCHIVE_LOCK_MOVE_FAILED rolled_back=False errno=%s rollback_errno=%s source=%s archived=%s",
                errno.errorcode.get(exc.errno, str(exc.errno)),
                errno.errorcode.get(rollback_exc.errno, str(rollback_exc.errno)), src, archive_dir / src.name,
            )
        else:
            logger.warning(
                "LEDGER_ARCHIVE_LOCK_MOVE_FAILED rolled_back=True errno=%s source=%s archived=%s",
                errno.errorcode.get(exc.errno, str(exc.errno)), src, archive_dir / src.name,
            )
        return False
    return True


# LLM: 原 JSON 对象读取与坏账报告统一入口，缺失文件仍为空，损坏不能被当作不存在。
# 函数用途: 只读线程或目标 JSON，返回原上下文和路径错误，不初始化目录。
def read_json_object_report(
    path: Path, *, context: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise DataCorruptionError(f"{path.name} is {type(payload).__name__}, expected object")
        return payload, None
    except FileNotFoundError:
        return {}, None
    except Exception as exc:
        report = runtime_error_report(exc, context=context)
        report["path"] = str(path)
        return {}, report


# LLM: 沿用唤醒和插话索引清理的尽力删除语义，只忽略 OSError；不用于判断业务完成或成功投递。
# 函数用途: 删除已经交接的队列文件或过期索引，保留调用方原先的失败处理边界。
def unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:  # best-effort: queue/index cleanup ignores missing or raced files
        pass


# LLM: 只刷新已验证相同字节的单链接对象；父链不跟随链接，消失时沿原原子写者恢复完整字节。
# 函数用途: 让重新采用的不可变节点、载荷及检查点副本获得新的清扫宽限期。
def _touch_node(root, parts, raw):
    import stat

    from ..common import nofollow_fs as fs

    fs._validate_relative_parts(parts)
    try:
        if fs._supports_dir_fd() and _UTIME_NOFOLLOW_BY_DIR_FD:
            parent = fs.open_directory_beneath(root, parts[:-1])
            try:
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise fs.NoFollowPathError('reused immutable object is not regular single-link')
                os.utime(parts[-1], dir_fd=parent, follow_symlinks=False)
            finally:
                os.close(parent)
        else:
            path = fs._portable_path(root, parts, create=False)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise fs.NoFollowPathError('reused immutable object is not regular single-link')
            os.utime(path)
    except FileNotFoundError:
        fs.write_bytes_atomic_beneath(root, parts, raw)


# LLM: 只区分已确认缺失的节点；不将digest、长度、形状或危险路径错误重新归类为空索引。
# 类用途: 让有限恢复入口辨识数据丢失，其余OSError调用者仍按原错误处理。
class ImmutableIndexNodeMissing(FileNotFoundError):
    reason = "immutable_index_corrupt"


def _invalid_immutable_index(message):
    # 保留现有 OSError 对外类型，给调用方区分已核实的损坏及底层存储 I/O 异常。
    error = OSError(message)
    error.reason = "immutable_index_corrupt"
    return error


def immutable_node_path(directory: Path, ref_name: str) -> Path:
    """将已验证的不可变引用名映射到哈希前缀目录，引用本身保持原样。"""
    return directory / ref_name[:2] / ref_name


# LLM: 内容寻址索引只存储调用领域给出的不可变投影，根引用必须由原CAS封印；不创建业务提交权威。
# 类用途: 为有界热清单提供共享历史节点的固定深度键索引。
class ImmutableJsonIndex:
    # LLM: 固定根和命名空间由领域代码提供，不能把任意输入路径解释成授权。
    # 函数用途: 绑定不可变节点的所有者目录。
    def __init__(self, root: Path, parts: tuple[str, ...], *, ordered: bool = False, durable_nodes: bool = False):
        self.root, self.parts, self.ordered = root, parts, ordered
        self.durable_nodes = durable_nodes

    @contextmanager
    def write_batch(self):
        """同一逻辑根构造只提交一次；嵌套访问不能提前提交外层事务。"""
        if self.durable_nodes:
            from .immutable_node_store import ImmutableNodeStore

            with ImmutableNodeStore(self.root, self.parts).batch():
                yield
        else:
            yield

    # LLM: SHA256路由固定64层，每叶最多8个键；有序索引的键必须已是64位十六进制字串。
    # 函数用途: 生成固定宽度路由，避免索引深度随历史代次无界增长。
    def _route(self, key):
        if not isinstance(key, str):
            raise ValueError('immutable index requires a string key')
        if self.ordered:
            if len(key) != 64 or any(ch not in '0123456789abcdef' for ch in key):
                raise ValueError('ordered index requires a 64 digit hexadecimal key')
            return key
        return hashlib.sha256(key.encode('utf-8', 'surrogatepass')).hexdigest()

    # LLM: 最大代次只来自节点原值或已封印子引用；空值不参与范围最大值选择。
    # 函数用途: 汇总时间子树的最高代次，不枚举子树历史。
    @staticmethod
    def _maximum(values):
        candidates = [value for value in values if isinstance(value, dict) and type(value.get('generation')) is int]
        return max(candidates, key=lambda value: value['generation'], default=None)

    # LLM: 根及子引用原封印不变；缺字节用专用FileNotFoundError区分，路径、长度及hash错误仍拒绝。
    # 函数用途: 从私有no-follow目录读取一个有界不可变节点。
    def _load(self, reference, *, read_budget=None):
        from ..common.nofollow_fs import read_bytes_beneath

        if type(reference) is not dict or set(reference) != {'ref', 'maximum'}:
            raise _invalid_immutable_index('immutable index root is invalid')
        ref = reference['ref']
        if type(ref) is not dict or set(ref) != {'sha256', 'byte_length', 'ref'}:
            raise _invalid_immutable_index('immutable index reference is invalid')
        digest, size = ref['sha256'], ref['byte_length']
        if (type(digest) is not str or len(digest) != 64 or any(ch not in '0123456789abcdef' for ch in digest)
                or type(size) is not int or not 0 < size <= 1024 * 1024 or ref['ref'] != f'{digest}.json'):
            raise _invalid_immutable_index('immutable index reference is invalid')
        from .immutable_node_store import ImmutableNodeStore

        if read_budget is not None:
            from .message_scan import MessageReadDeferred
            if size > read_budget.max_bytes - read_budget.size:
                raise MessageReadDeferred('message index read budget exhausted')
            read_budget.charge(size=size)
        name = ref['ref']
        nodes = ImmutableNodeStore(self.root, self.parts)
        raw = nodes.read(name) if read_budget is None else nodes.read(name, max_bytes=size)
        if raw is None:
            if read_budget is not None:
                if read_budget.exhausted():
                    raise MessageReadDeferred('message index sentinel exceeds read budget')
                read_budget.charge(size=1)
            shard = immutable_node_path(Path(*self.parts), name).parts
            raw = read_bytes_beneath(self.root, shard, max_bytes=size)
            if raw is None:
                raw = read_bytes_beneath(self.root, (*self.parts, name), max_bytes=size)
                if raw is None:
                    # 旧叶可以在两次探测之间改名，此时只复查目标分片一次。
                    raw = read_bytes_beneath(self.root, shard, max_bytes=size)
        if raw is None:
            # 保留准确缺失节点，调用方才能定位坏引用；不得把缺源降级为空索引。
            raise ImmutableIndexNodeMissing(
                errno.ENOENT, 'immutable index node is missing',
                str(self.root.joinpath(*self.parts, name)),
            )
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise _invalid_immutable_index('immutable index node digest or length mismatches')
        try:
            node = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise _invalid_immutable_index('immutable index node is unreadable') from exc
        if (type(node) is not dict or set(node) not in ({'entries'}, {'children'})
                or type(next(iter(node.values()))) is not dict):
            raise _invalid_immutable_index('immutable index node shape is invalid')
        if ('entries' in node and len(node['entries']) > 8) or ('children' in node and (
            len(node['children']) > 16 or any(key not in '0123456789abcdef' or len(key) != 1 for key in node['children'])
        )):
            raise _invalid_immutable_index('immutable index node exceeds its fanout')
        return node

    # LLM: 节点出生即0600，逐段no-follow且先刷盘再返回；相同字节复用时刷新引用寿命，不覆盖损坏对象。
    # 函数用途: 保存一个不可变小节点并携带有序范围查询需要的子树最大代次。
    def _save(self, node):
        from ..common.nofollow_fs import read_bytes_beneath, write_bytes_atomic_beneath

        raw = (json.dumps(node, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
        if len(raw) > 1024 * 1024:
            raise ValueError('immutable index node exceeds byte budget')
        digest = hashlib.sha256(raw).hexdigest()
        parts = (*self.parts, f'{digest}.json')
        if self.durable_nodes:
            from .immutable_node_store import ImmutableNodeStore, node_children

            ImmutableNodeStore(self.root, self.parts).save(parts[-1], raw, node_children(raw))
        else:
            previous = read_bytes_beneath(self.root, parts, max_bytes=len(raw))
            if previous is not None and previous != raw:
                raise _invalid_immutable_index('immutable index node digest mismatches')
            if previous is None:
                self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
                write_bytes_atomic_beneath(self.root, parts, raw)
            else:
                _touch_node(self.root, parts, raw)
        values = node.get('entries', {}).values() if 'entries' in node else (
            child.get('maximum') for child in node['children'].values()
        )
        return {'ref': {'sha256': digest, 'byte_length': len(raw), 'ref': parts[-1]},
                'maximum': self._maximum(values)}

    # LLM: 更新只复制命中路径，其它子树保留原引用；分裂有固定扇出，64层碰撞拒绝而非无限递归。
    # 函数用途: 向不可变树插入一个键值，返回新根，旧根永远不变。
    def _put(self, reference, key, value, route, depth):
        node = self._load(reference) if reference is not None else {'entries': {}}
        if 'entries' in node:
            entries = {**node['entries'], key: value}
            if len(entries) <= 8:
                return self._save({'entries': entries})
            if depth >= 64:
                raise OSError('immutable index hash collision budget exceeded')
            children = {}
            for item, item_value in entries.items():
                item_route = self._route(item)
                digit = item_route[depth]
                children[digit] = self._put(children.get(digit), item, item_value, item_route, depth + 1)
        else:
            if depth >= 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            children = dict(node['children'])
            digit = route[depth]
            children[digit] = self._put(children.get(digit), key, value, route, depth + 1)
        return self._save({'children': children})

    # LLM: 根是纯结果，调用方必须等原业务CAS确认后才可采用；写孤儿节点不产生业务提交。
    # 函数用途: 添加或替换一个准确键并返回新根引用。
    def put(self, reference, key: str, value):
        return self._put(reference, key, value, self._route(key), 0)

    # LLM: 树形只由键集合决定（叶超8键才分裂且永不合并），整批合并与逐键get/put得到同一根；
    #   只保存最终节点，不为每个键复制整条路径。已有键与批内重复键保留首值，不覆盖原地址。
    # 函数用途: 一次插入一批尚不存在的键并返回新根引用。
    def put_absent(self, reference, items):
        batch = {}
        for key, value in items:
            if key not in batch:
                batch[key] = (value, self._route(key))
        return self._merge(reference, batch, 0) if batch else reference

    # LLM: 只复制本批命中的路径；叶分裂与深度上限沿原_put规则，未变子树保留原引用。
    # 函数用途: 将已路由的一批键并入一个子树。
    def _merge(self, reference, batch, depth):
        node = self._load(reference) if reference is not None else {'entries': {}}
        if 'entries' in node:
            entries = dict(node['entries'])
            for key, (value, _route) in batch.items():
                entries.setdefault(key, value)
            if reference is not None and len(entries) == len(node['entries']):
                return reference
            if len(entries) <= 8:
                return self._save({'entries': entries})
            if depth >= 64:
                raise OSError('immutable index hash collision budget exceeded')
            groups, children = {}, {}
            for key, value in entries.items():
                route = batch[key][1] if key in batch else self._route(key)
                groups.setdefault(route[depth], {})[key] = (value, route)
        else:
            if depth >= 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            groups, children = {}, dict(node['children'])
            for key, item in batch.items():
                groups.setdefault(item[1][depth], {})[key] = item
        for digit, group in groups.items():
            children[digit] = self._merge(children.get(digit), group, depth + 1)
        if 'children' in node and children == node['children']:
            return reference
        return self._save({'children': children})

    # LLM: 每次至多访问64个分支加一叶，缺键返回None；坏节点不能当作缺键。
    # 函数用途: 不枚举历史地查询一个准确键。
    def get(self, reference, key: str, *, read_budget=None):
        route = self._route(key)
        for depth in range(65):
            if reference is None:
                return None
            node = self._load(reference) if read_budget is None else self._load(reference, read_budget=read_budget)
            if 'entries' in node:
                return node['entries'].get(key)
            if depth == 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            reference = node['children'].get(route[depth])
        return None

    def get_many(self, reference, keys, *, check_cancelled=None):
        """按共享前缀批量点查，只读取请求键经过的分支。"""
        routes = {key: self._route(key) for key in dict.fromkeys(keys)}
        values = dict.fromkeys(routes)

        def visit(current, group, depth):
            if current is None:
                return
            if check_cancelled is not None:
                check_cancelled()
            node = self._load(current)
            if "entries" in node:
                for key in group:
                    values[key] = node["entries"].get(key)
                return
            if depth == 64:
                raise _invalid_immutable_index("immutable index depth exceeds hash width")
            branches = {}
            for key in group:
                branches.setdefault(routes[key][depth], []).append(key)
            for digit, matching in branches.items():
                visit(node["children"].get(digit), matching, depth + 1)

        if routes:
            visit(reference, routes, 0)
        return values

    # LLM: 显式全量遍历按实际历史量收费，不用于热摘要恢复或每轮选源；堆栈始终受64层限制。
    # 函数用途: 逐节点产出全部键值，供显式核验与旧库一次性迁移。
    def items(self, reference):
        pending = [(reference, 0)]
        while pending:
            current, depth = pending.pop()
            if current is None:
                continue
            if depth > 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            node = self._load(current)
            if 'entries' in node:
                yield from node['entries'].items()
            else:
                pending.extend((child, depth + 1) for child in node['children'].values())

    # LLM: 小于边界的整个子树直接用父节点封印的最大值，只有相等分支继续下钻；不假设时钟单调。
    # 函数用途: 在有序索引里求不晚于边界的最高代次，最多64层且每层最多16项。
    def range_max(self, reference, boundary: str):
        if not self.ordered:
            raise ValueError('range query requires an ordered index')
        self._route(boundary)
        candidates = []
        for depth in range(65):
            if reference is None:
                break
            node = self._load(reference)
            if 'entries' in node:
                candidates.extend(value for key, value in node['entries'].items() if key <= boundary)
                break
            if depth == 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            candidates.extend(child['maximum'] for digit, child in node['children'].items() if digit < boundary[depth])
            reference = node['children'].get(boundary[depth])
        return self._maximum(candidates)
