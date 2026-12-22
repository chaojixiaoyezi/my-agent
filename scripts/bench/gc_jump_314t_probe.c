/* 仅供本次独立合成实验。使用被测解释器自己的 CPython 3.14t 头文件编译；
   不读其他线程或任意进程，不枚举对象、内容、帧或栈。 */
#define Py_BUILD_CORE
#include <Python.h>
#include <internal/pycore_tstate.h>
#include <stdint.h>
#include <unistd.h>

#if PY_MAJOR_VERSION != 3 || PY_MINOR_VERSION != 14 || !defined(Py_GIL_DISABLED)
#error "requires matching free-threaded CPython 3.14 headers"
#endif

void lab_current(uint64_t *out) {
    _PyThreadStateImpl *t = (_PyThreadStateImpl *)PyThreadState_Get();
    struct _qsbr_thread_state *q = t->qsbr;
    out[0] = q->deferred_count;
    out[1] = q->deferred_memory;
    out[2] = q->deferred_page_memory;
    out[3] = _Py_atomic_load_uint64_relaxed(&q->shared->wr_seq);
    out[4] = _Py_atomic_load_uint64_relaxed(&q->shared->rd_seq);
    out[5] = !llist_empty(&t->mem_free_queue);
    uint64_t used = 0, capacity = 0, pages = 0;
    /* used 包含尚未由本线程处理的 thread_free；不把它叫作可达字节。 */
    for (int h = 0; h < _Py_MIMALLOC_HEAP_COUNT; ++h) {
        mi_heap_t *heap = &t->mimalloc.heaps[h];
        for (size_t b = 0; b <= MI_BIN_FULL; ++b) {
            for (const mi_page_t *p = heap->pages[b].first; p; p = p->next) {
                used += (uint64_t)p->block_size * p->used;
                capacity += (uint64_t)p->block_size * p->capacity;
                ++pages;
            }
        }
    }
    out[6] = used;
    out[7] = capacity;
    out[8] = pages;
}

/* 阳性对照：每个测试对象多持一份真实引用，把这一份交由真实延迟递减路径。
   Python 随后丢掉原有强引用，用弱引用计数仍活对象，不把制造的队列说成业务证据。 */
void lab_defer(PyObject *boxes) {
    Py_ssize_t n = PyList_Size(boxes);
    for (Py_ssize_t i = 0; i < n; ++i) {
        PyObject *box = PyList_GET_ITEM(boxes, i);
        Py_IncRef(box);
        _PyObject_XDecRefDelayed(box);
    }
}

/* CDLL 调用会先 detach，PyDLL 保持 attached；两种条件的等待是同一个管道。 */
int lab_hold(int ready, int release) {
    char ch = '1';
    if (write(ready, &ch, 1) != 1) return -1;
    return read(release, &ch, 1) == 1 ? 0 : -1;
}
