// 只在单独启动的合成网关中装载。按调用点累计，避免数百万次读取写出数 GB 日志。
#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <sys/statvfs.h>
#include <unistd.h>

// 与 counter.py 共用的原生端序格式，文件大小决定槽数。
typedef struct {
    _Atomic uint64_t tag, calls;
    uint64_t tid, phase;
    char name[64], op[24], path[168], stack[736];
} Place;
typedef struct {
    _Atomic uint64_t phase, pid, lost, seen;
    Place places[];
} Counts;
_Static_assert(sizeof(Place) == 1024 && sizeof(Counts) == 32, "计数布局不一致");
static Counts * volatile counts;
static size_t capacity;
static _Thread_local int busy;

// 只使用运行时导出的 CPython 接口，避免 Python.h 在 Linux 上重定向文件符号。
typedef struct _object Obj;
typedef struct _ts State;
extern State *PyGILState_GetThisThreadState(void);
extern int PyGILState_Ensure(void);
extern void PyGILState_Release(int);
extern int Py_IsInitialized(void);
extern int Py_IsFinalizing(void);
extern Obj *PyThreadState_GetFrame(State *);
extern Obj *PyFrame_GetBack(Obj *);
extern Obj *PyFrame_GetCode(Obj *);
extern Obj *PyObject_GetAttrString(Obj *, const char *);
extern const char *PyUnicode_AsUTF8(Obj *);
extern void Py_DecRef(Obj *);
extern Obj *PyErr_GetRaisedException(void);
extern void PyErr_SetRaisedException(Obj *);

// 函数用途: 只接入父进程准备的私有共享文件，不把装载设置传给工具进程。
__attribute__((constructor)) static void attach(void) {
    const char *path = getenv("HISTORY_GATE_COUNTER");
    if (!path) return;
    int fd = open(path, O_RDWR | O_NOFOLLOW | O_CLOEXEC);
    unsetenv("HISTORY_GATE_COUNTER");
#ifdef __APPLE__
    unsetenv("DYLD_INSERT_LIBRARIES");
#else
    unsetenv("LD_PRELOAD");
#endif
    if (fd < 0) return;
    struct stat st;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_size >= (off_t)(sizeof(Counts) + sizeof(Place))) {
        void *data = mmap(NULL, st.st_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (data != MAP_FAILED) {
            capacity = (st.st_size - sizeof(Counts)) / sizeof(Place);
            counts = data;
            atomic_store(&counts->pid, getpid());
        }
    }
    close(fd);
}

extern Obj *PyThreadState_GetDict(void);
extern Obj *PyDict_GetItemString(Obj *, const char *);
extern int PyDict_SetItemString(Obj *, const char *, Obj *);
extern Obj *PyCapsule_New(void *, const char *, void (*)(Obj *));
extern void *PyCapsule_GetPointer(Obj *, const char *);

// 每个线程只保留固定数量的不可变代码对象，逐次读真实帧，不缓存调用栈或跳采样。
typedef struct { Obj *code; size_t length; char label[192]; } Symbol;
typedef struct { Symbol items[256]; } Symbols;

// 函数用途: 随 CPython 线程状态释放最后一批代码引用，不让退出的池线程留下缓存。
static void release_symbols(Obj *owner) {
    Symbols *table = PyCapsule_GetPointer(owner, "history.symbols");
    for (size_t i = 0; i < 256; ++i)
        if (table->items[i].code) Py_DecRef(table->items[i].code);
    free(table);
}

// 函数用途: 线程字典持有缓存，计数时只访问当前线程，不向其他线程取帧。
static Symbols *thread_symbols(void) {
    Obj *local = PyThreadState_GetDict();
    if (!local) return NULL;
    Obj *owner = PyDict_GetItemString(local, "history.symbols");
    if (owner) return PyCapsule_GetPointer(owner, "history.symbols");
    Symbols *table = calloc(1, sizeof(*table));
    if (!table) return NULL;
    owner = PyCapsule_New(table, "history.symbols", release_symbols);
    if (!owner) { free(table); return NULL; }
    int result = PyDict_SetItemString(local, "history.symbols", owner);
    Py_DecRef(owner);
    return result == 0 ? table : NULL;
}

// 函数用途: 用代码对象身份而非路径哈希判等。相同地址不会在引用释放前被下一段代码复用。
static Symbol *symbol(Symbols *table, Obj *frame) {
    Obj *code = PyFrame_GetCode(frame);
    const uintptr_t address = (uintptr_t)code;
    Symbol *entry = &table->items[((address >> 4) ^ (address >> 12)) % 256];
    if (entry->code == code) {
        Py_DecRef(code);
        return entry;
    }
    if (entry->code) Py_DecRef(entry->code);
    entry->code = code;
    entry->length = 0;
    Obj *file = PyObject_GetAttrString(code, "co_filename");
    const char *path = file ? PyUnicode_AsUTF8(file) : NULL;
    if (path && strstr(path, "/agent_py_agent/")) {
        Obj *name = PyObject_GetAttrString(code, "co_name");
        const char *fn = name ? PyUnicode_AsUTF8(name) : NULL;
        if (fn) {
            int size = snprintf(entry->label, sizeof(entry->label), "%s:%s", strrchr(path, '/') + 1, fn);
            if (size > 0 && (size_t)size < sizeof(entry->label)) entry->length = (size_t)size;
            else atomic_fetch_add(&counts->lost, 1);
        }
        if (name) Py_DecRef(name);
    }
    if (file) Py_DecRef(file);
    return entry;
}

// 函数用途: 文件调用常在 Python 脱离线程状态后发生，仅重新附着本线程并保留原异常。
static void frames(char *out, size_t room) {
    if (!Py_IsInitialized() || Py_IsFinalizing()) return;
    State *state = PyGILState_GetThisThreadState();
    if (!state) return;
    int gil = PyGILState_Ensure();
    Obj *error = PyErr_GetRaisedException(), *frame = PyThreadState_GetFrame(state);
    Symbols *table = thread_symbols();
    if (!table) atomic_fetch_add(&counts->lost, 1);
    size_t used = 0;
    while (frame && table) {
        Symbol *entry = symbol(table, frame);
        if (entry->length) {
            if (used + (used != 0) + entry->length >= room) break;
            if (used) out[used++] = '\n';
            memcpy(out + used, entry->label, entry->length);
            used += entry->length;
        }
        Obj *back = PyFrame_GetBack(frame);
        Py_DecRef(frame);
        frame = back;
    }
    if (frame) Py_DecRef(frame);
    PyErr_SetRaisedException(error);
    PyGILState_Release(gil);
}

// 函数用途: 在共享表中定位线程和调用栈；路径只留样例，动态文件名不拆散同一处调用。
__attribute__((noinline)) static void record_call(const char *op, int fd, const char *path) {
    if (!counts || busy) return;
    uint64_t phase = atomic_load(&counts->phase);
    if (!phase || atomic_load(&counts->lost) || atomic_load(&counts->pid) != (uint64_t)getpid()) return;
    busy = 1;
    int saved = errno;
    Place item = {.phase = phase};
#ifdef __APPLE__
    pthread_threadid_np(NULL, &item.tid);
#else
    item.tid = (uint64_t)gettid();
#endif
    pthread_getname_np(pthread_self(), item.name, sizeof(item.name));
    snprintf(item.op, sizeof(item.op), "%s", op);
    frames(item.stack, sizeof(item.stack));
    uint64_t h = item.tid * 1099511628211ULL + phase;
    const char *fields[] = {item.name, item.op, item.stack};
    for (size_t i = 0; i < 3; ++i)
        for (const unsigned char *p = (const unsigned char *)fields[i]; *p; ++p)
            h = (h ^ *p) * 1099511628211ULL;
    if (!h) h = 1;
    atomic_fetch_add(&counts->seen, 1);
    for (size_t n = 0; n < capacity; n++) {
        Place *slot = &counts->places[(h + n) % capacity];
        uint64_t empty = 0;
        if (atomic_compare_exchange_strong(&slot->tag, &empty, h)) {
            if (!path && fd >= 0) {
#ifdef __APPLE__
                char buf[1024];
                if (fcntl(fd, F_GETPATH, buf) == 0) path = buf;
#else
                char proc[64], buf[4096];
                snprintf(proc, sizeof(proc), "/proc/self/fd/%d", fd);
                ssize_t len = readlink(proc, buf, sizeof(buf) - 1);
                if (len >= 0) { buf[len] = 0; path = buf; }
#endif
                if (path) snprintf(item.path, sizeof(item.path), "%s", path);
            } else if (path) {
                size_t len = strlen(path);
                snprintf(item.path, sizeof(item.path), "%s", path + (len < sizeof(item.path) ? 0 : len - sizeof(item.path) + 1));
            }
            memcpy(&slot->tid, &item.tid, sizeof(item) - 2 * sizeof(uint64_t));
            atomic_store(&slot->calls, 1);
            goto done;
        }
        if (empty == h && atomic_load(&slot->calls) && slot->tid == item.tid && slot->phase == phase &&
            !strcmp(item.name, slot->name) && !strcmp(item.op, slot->op) && !strcmp(item.stack, slot->stack)) {
            atomic_fetch_add(&slot->calls, 1);
            goto done;
        }
    }
    atomic_fetch_add(&counts->lost, 1);
done:
    errno = saved;
    busy = 0;
}

#ifdef __APPLE__
#define LOCAL static
#define NAME(fn) tap_##fn
#define REAL(fn) fn
#define BIND(fn) __attribute__((used, section("__DATA,__interpose"))) \
    static const struct { const void *new_fn, *original; } hook_##fn = { (const void *)&tap_##fn, (const void *)&fn };
#define MODE_NEEDED(f) ((f) & O_CREAT)
#else
#define LOCAL
#define NAME(fn) fn
#define REAL(fn) ((__typeof__(&fn))dlsym(RTLD_NEXT, #fn))
#define BIND(fn)
#define MODE_NEEDED(f) (((f) & O_CREAT) || ((f) & O_TMPFILE) == O_TMPFILE)
#endif

// 函数用途: 计入失败和 EOF，保留被调用函数的返回值和 errno。
#define WRAP(type,fn,args,params,fd,path) \
    LOCAL type NAME(fn) args { if (counts) record_call(#fn, fd, path); return REAL(fn) params; } BIND(fn)

// 函数用途: 按 open 系列的 ABI 只在创建文件时取可选参数。
#define OPEN(fn,args,params) \
    LOCAL int NAME(fn) args { \
        int mode = 0; \
        if (MODE_NEEDED(f)) { va_list ap; va_start(ap, f); mode = va_arg(ap, int); va_end(ap); } \
        if (counts) { record_call(#fn, -1, p); } return REAL(fn) params; \
    } BIND(fn)
OPEN(open, (const char *p, int f, ...), (p,f,mode))
OPEN(openat, (int d, const char *p, int f, ...), (d,p,f,mode))
WRAP(int, stat, (const char *p, struct stat *s), (p,s), -1,p)
WRAP(int, lstat, (const char *p, struct stat *s), (p,s), -1,p)
WRAP(int, fstat, (int d, struct stat *s), (d,s), d,NULL)
WRAP(int, fstatat, (int d, const char *p, struct stat *s, int f), (d,p,s,f), d,p)
WRAP(int, access, (const char *p, int m), (p,m), -1,p)
WRAP(int, faccessat, (int d, const char *p, int m, int f), (d,p,m,f), d,p)
WRAP(ssize_t, read, (int d, void *b, size_t n), (d,b,n), d,NULL)
WRAP(ssize_t, write, (int d, const void *b, size_t n), (d,b,n), d,NULL)
WRAP(ssize_t, pread, (int d, void *b, size_t n, off_t o), (d,b,n,o), d,NULL)
WRAP(ssize_t, pwrite, (int d, const void *b, size_t n, off_t o), (d,b,n,o), d,NULL)
WRAP(ssize_t, readv, (int d, const struct iovec *v, int n), (d,v,n), d,NULL)
WRAP(ssize_t, writev, (int d, const struct iovec *v, int n), (d,v,n), d,NULL)
WRAP(ssize_t, preadv, (int d, const struct iovec *v, int n, off_t o), (d,v,n,o), d,NULL)
WRAP(ssize_t, pwritev, (int d, const struct iovec *v, int n, off_t o), (d,v,n,o), d,NULL)
WRAP(off_t, lseek, (int d, off_t o, int w), (d,o,w), d,NULL)
WRAP(int, fsync, (int d), (d), d,NULL)
WRAP(int, flock, (int d, int m), (d,m), d,NULL)
WRAP(int, close, (int d), (d), d,NULL)
WRAP(int, dup, (int d), (d), d,NULL)
WRAP(int, dup2, (int d, int e), (d,e), d,NULL)
WRAP(int, ftruncate, (int d, off_t o), (d,o), d,NULL)
WRAP(int, truncate, (const char *p, off_t o), (p,o), -1,p)
WRAP(char *, getcwd, (char *p, size_t n), (p,n), -1,NULL)
WRAP(int, chdir, (const char *p), (p), -1,p)
WRAP(int, fchdir, (int d), (d), d,NULL)
WRAP(int, statvfs, (const char *p, struct statvfs *s), (p,s), -1,p)
WRAP(int, fstatvfs, (int d, struct statvfs *s), (d,s), d,NULL)
WRAP(int, chown, (const char *p, uid_t u, gid_t g), (p,u,g), -1,p)
WRAP(int, fchown, (int d, uid_t u, gid_t g), (d,u,g), d,NULL)
WRAP(int, lchown, (const char *p, uid_t u, gid_t g), (p,u,g), -1,p)
WRAP(int, fchownat, (int d, const char *p, uid_t u, gid_t g, int f), (d,p,u,g,f), d,p)
WRAP(int, utimes, (const char *p, const struct timeval t[2]), (p,t), -1,p)
WRAP(int, futimes, (int d, const struct timeval t[2]), (d,t), d,NULL)
WRAP(int, utimensat, (int d, const char *p, const struct timespec t[2], int f), (d,p,t,f), d,p)
WRAP(int, futimens, (int d, const struct timespec t[2]), (d,t), d,NULL)
WRAP(int, chmod, (const char *p, mode_t m), (p,m), -1,p)
WRAP(int, fchmod, (int d, mode_t m), (d,m), d,NULL)
WRAP(int, fchmodat, (int d, const char *p, mode_t m, int f), (d,p,m,f), d,p)
WRAP(int, mkdir, (const char *p, mode_t m), (p,m), -1,p)
WRAP(int, mkdirat, (int d, const char *p, mode_t m), (d,p,m), d,p)
WRAP(int, rmdir, (const char *p), (p), -1,p)
WRAP(int, unlink, (const char *p), (p), -1,p)
WRAP(int, unlinkat, (int d, const char *p, int f), (d,p,f), d,p)
WRAP(int, rename, (const char *p, const char *q), (p,q), -1,p)
WRAP(int, renameat, (int d, const char *p, int e, const char *q), (d,p,e,q), d,p)
WRAP(int, link, (const char *p, const char *q), (p,q), -1,p)
WRAP(int, linkat, (int d, const char *p, int e, const char *q, int f), (d,p,e,q,f), d,p)
WRAP(int, symlinkat, (const char *p, int d, const char *q), (p,d,q), d,q)
WRAP(int, symlink, (const char *p, const char *q), (p,q), -1,q)
WRAP(ssize_t, readlink, (const char *p, char *b, size_t n), (p,b,n), -1,p)
WRAP(ssize_t, readlinkat, (int d, const char *p, char *b, size_t n), (d,p,b,n), d,p)
WRAP(DIR *, opendir, (const char *p), (p), -1,p)
WRAP(DIR *, fdopendir, (int d), (d), d,NULL)
WRAP(struct dirent *, readdir, (DIR *dir), (dir), dirfd(dir),NULL)
WRAP(int, closedir, (DIR *dir), (dir), dirfd(dir),NULL)

#ifndef __APPLE__
OPEN(open64, (const char *p, int f, ...), (p,f,mode))
OPEN(openat64, (int d, const char *p, int f, ...), (d,p,f,mode))
WRAP(int, stat64, (const char *p, struct stat64 *s), (p,s), -1,p)
WRAP(int, lstat64, (const char *p, struct stat64 *s), (p,s), -1,p)
WRAP(int, fstat64, (int d, struct stat64 *s), (d,s), d,NULL)
WRAP(int, fstatat64, (int d, const char *p, struct stat64 *s, int f), (d,p,s,f), d,p)
WRAP(int, statx, (int d, const char *p, int f, unsigned m, struct statx *s), (d,p,f,m,s), d,p)
WRAP(ssize_t, pread64, (int d, void *b, size_t n, off64_t o), (d,b,n,o), d,NULL)
WRAP(ssize_t, pwrite64, (int d, const void *b, size_t n, off64_t o), (d,b,n,o), d,NULL)
WRAP(struct dirent64 *, readdir64, (DIR *dir), (dir), dirfd(dir),NULL)
WRAP(ssize_t, getdents64, (int d, void *b, size_t n), (d,b,n), d,NULL)
WRAP(ssize_t, preadv64, (int d, const struct iovec *v, int n, off64_t o), (d,v,n,o), d,NULL)
WRAP(ssize_t, pwritev64, (int d, const struct iovec *v, int n, off64_t o), (d,v,n,o), d,NULL)
WRAP(int, truncate64, (const char *p, off64_t o), (p,o), -1,p)
WRAP(int, statvfs64, (const char *p, struct statvfs64 *s), (p,s), -1,p)
WRAP(int, fstatvfs64, (int d, struct statvfs64 *s), (d,s), d,NULL)
WRAP(int, dup3, (int d, int e, int f), (d,e,f), d,NULL)
WRAP(int, renameat2, (int d, const char *p, int e, const char *q, unsigned f), (d,p,e,q,f), d,p)
WRAP(int, fdatasync, (int d), (d), d,NULL)
WRAP(off64_t, lseek64, (int d, off64_t o, int w), (d,o,w), d,NULL)
WRAP(int, ftruncate64, (int d, off64_t o), (d,o), d,NULL)
WRAP(int, __open_2, (const char *p, int f), (p,f), -1,p)
WRAP(int, __open64_2, (const char *p, int f), (p,f), -1,p)
WRAP(int, __openat_2, (int d, const char *p, int f), (d,p,f), d,p)
WRAP(int, __openat64_2, (int d, const char *p, int f), (d,p,f), d,p)
#define XSTAT(suffix,record) \
    WRAP(int, __xstat##suffix, (int v, const char *p, struct record *s), (v,p,s), -1,p) \
    WRAP(int, __lxstat##suffix, (int v, const char *p, struct record *s), (v,p,s), -1,p) \
    WRAP(int, __fxstat##suffix, (int v, int d, struct record *s), (v,d,s), d,NULL) \
    WRAP(int, __fxstatat##suffix, (int v, int d, const char *p, struct record *s, int f), (v,d,p,s,f), d,p)
XSTAT(,stat)
XSTAT(64,stat64)
#endif
