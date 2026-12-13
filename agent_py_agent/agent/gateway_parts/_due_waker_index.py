"""到期目录索引与进程内唤醒登记。锁与记录解析规则由各车道持有。"""

from pathlib import Path

from ..io.verified_read_cache import registry_directory_key


def root_key(paths) -> str:
    return str(registry_directory_key(Path(paths.root)))


def register_waker(lock, registry, key, callback):
    with lock:
        registry.setdefault(key, set()).add(callback)

    def unregister():
        with lock:
            callbacks = registry.get(key)
            if callbacks is not None:
                callbacks.discard(callback)
                if not callbacks:
                    registry.pop(key, None)

    return unregister


def register_ordered_waker(lock, registry, key, callback):
    # 变更通知的读端无锁读取元组，按登记顺序调用，注销按对象身份。
    with lock:
        registry[key] = (*registry.get(key, ()), callback)

    def unregister():
        with lock:
            remaining = tuple(item for item in registry.get(key, ()) if item is not callback)
            if remaining:
                registry[key] = remaining
            else:
                registry.pop(key, None)

    return unregister


def wake(lock, registry, paths, logger, warning):
    with lock:
        callbacks = tuple(registry.get(root_key(paths), ()))
    for callback in callbacks:
        try:
            callback()
        except Exception:
            logger.warning(warning, exc_info=True)


def next_wait(records, now, field):
    nearest = min((float(record[field]) for record in records), default=None)
    return None if nearest is None else max(0.0, nearest - now)


def cached_wait(lock, indexes, paths, now, clock, field):
    with lock:
        index = indexes.get(root_key(paths))
        if index is None:
            return None
        records = list(index.records.values())
    return next_wait(records, clock() if now is None else now, field)


class DueIndex:
    def __init__(self):
        self.records: dict[str, dict] = {}
        self.stamp: int | None = None
        self.dirty = True

    def merge(self, fresh):
        self.records.update(fresh)

    def discard(self, key):
        self.records.pop(key, None)

    def page(self, lock, directory, *, names, read, field, limit, clock, now, suffix="", due_on_discovery=False):
        try:
            stamp = directory.stat().st_mtime_ns
        except FileNotFoundError:
            stamp = None
        # 停止义务首次发现时立即到期，收尾记录按磁盘时间在扫描后判断。
        current = clock() if now is None and due_on_discovery else now
        with lock:
            rescan = self.dirty or stamp != self.stamp
            if rescan:
                # 先清标记，列目录期间的新登记会重新置位。文件操作不持车道锁。
                self.dirty = False
                self.stamp = stamp
                known = set(self.records)
        if rescan:
            keys = {name.removesuffix(suffix) for name in names(directory)} if stamp is not None else set()
            fresh = {}
            for key in sorted(keys - known):
                path = directory / (key + suffix)
                record = read(path, key, current)
                if record is None:
                    path.unlink(missing_ok=True)
                else:
                    fresh[key] = record
            with lock:
                for key in known - keys:
                    self.discard(key)
                self.merge(fresh)
        if current is None:
            current = clock()
        with lock:
            if not self.records:
                return [], None
            nearest = None
            due = []
            for key, row in self.records.items():
                ts = float(row[field])
                if nearest is None or ts < nearest:
                    nearest = ts
                if ts <= current:
                    due.append((ts, key, row))
        # 首次发现按扫描开始时刻到期；空页等待从扫描完成算，不能再等一次扫描耗时。
        wait_from = clock() if due_on_discovery and now is None and not due else current
        wait = None if nearest is None else max(0.0, nearest - wait_from)
        if not due:
            return [], wait
        due.sort(key=lambda item: (item[0], item[1]))
        return [(key, row) for _, key, row in due[:limit]], wait
