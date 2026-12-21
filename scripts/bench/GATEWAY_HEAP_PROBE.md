# 私有网关物理内存实验（macOS，Python 3.14t）

这里有两种实验：真实 CLI 走正常鉴权、会话、工具、可选子代理和存储；独立组件只测网关 HTTP、模型/工具线程池及真实 Chat SSE 解码。后者不代表完整业务链。实现都只构造合成工作单，使用本机回环假模型，无需供应商账户。

## 真实 CLI：50 个固定会话，15 分钟负载 + 10 分钟冷却

从仓库根目录执行。使用从未启动网关的全新私有目录，不指向已有配置。实际主机需有运行席：先执行 `/bin/ps -ww -axo pid=,command=` 并核对正在运行的实质任务；别停止其它工作。以下的 Python 用本机 3.14t 虚拟环境替换。网关进程只占一个 PID（生成器和假 SSE 也在该 PID）；另一个进程只读取它的内核占用、footprint 和 vmmap。

```sh
WT=$PWD
PY=/private/tmp/venv-next-r5-314t/bin/python
LAB=$(mktemp -d /private/tmp/gateway-heap.XXXXXX)
mkdir "$LAB/home" "$LAB/app" "$LAB/tmp" "$LAB/external"
# 保留产品正常鉴权。网关自己在这个全新 app 目录发本地凭据，实验不打印它。
isolated() {
    /usr/bin/env -i HOME="$LAB/home" MY_AGENT_HOME="$LAB/app" TMPDIR="$LAB/tmp" HEAP_LAB="$LAB" \
        PYTHONPATH="$WT" PATH=/usr/bin:/bin:/usr/sbin:/sbin NO_PROXY=127.0.0.1,localhost LC_ALL=en_US.UTF-8 "$@"
}
# 使用 exec 保证 $! 是真实网关 PID；启动命令即返回，网关跨段保持存活。
( exec /usr/bin/env -i HOME="$LAB/home" MY_AGENT_HOME="$LAB/app" TMPDIR="$LAB/tmp" HEAP_LAB="$LAB" \
  PYTHONPATH="$WT" PATH=/usr/bin:/bin:/usr/sbin:/sbin NO_PROXY=127.0.0.1,localhost LC_ALL=en_US.UTF-8 \
  /usr/bin/nice -n 10 "$PY" -X gil=0 -m scripts.bench.live_gateway_heap_soak ) >"$LAB/gateway.log" 2>&1 &
printf '%s\n' "$!" >"$LAB/pid"
```

检查 `facts.jsonl` 出现 `ready` 后，**每行是一条独立的五分钟命令**；确认前段成功再运行下条。`stop` 指挥该私有网关自行正常 SIGTERM 收尾，绝不操作其它 PID。

```sh
isolated "$PY" -m scripts.bench.sample_live_gateway_stage "$LAB" load load1
isolated "$PY" -m scripts.bench.sample_live_gateway_stage "$LAB" load load2
isolated "$PY" -m scripts.bench.sample_live_gateway_stage "$LAB" load load3
isolated "$PY" -m scripts.bench.sample_live_gateway_stage "$LAB" idle idle1
isolated "$PY" -m scripts.bench.sample_live_gateway_stage "$LAB" idle idle2
isolated "$PY" -m scripts.bench.sample_live_gateway_stage "$LAB" stop close
```

CLI 的 `gateway_port=0` 实际不启动 HTTP。实验先用 `bind(127.0.0.1,0)` 向系统取端口，再用这个明确端口按原 CLI 启动；发出首个请求前用 `lsof` 确认此端口唯一的监听者就是此 PID、地址就是 127.0.0.1。若不同即记录失败，不会把请求发给其它服务。假模型自己一直持有另一只随机回环监听套接字。

每 30 秒至多向 50 个窗口各派一份新工作单，前单未完成的窗口本轮跳过，售罄/限流保持原样、不重试。每单有两个独立文件，模拟供应商须在对应的真实工具响应看到两项标记才会发可核验的最终答复；request 状态 done 另计。默认材料是 85,000 份四字节合成词块，不把它称作任何真实供应商分词器的 85K token。少数预先指定的工作单可由产品正常创建本地子任务。已验证的父结果与子代理的权威运行记录分别计算。冷却仍保留正常后台维护，采样不向网关发业务流量。

真实 CLI 也有一个独立短分配对照：换全新目录，启动时改用 `-X gil=1 -m scripts.bench.live_gateway_heap_soak --one-wave-trace`，运行依次 `load load1`（25 秒，仅一波）、`idle idle1`（15 秒）和 `stop close`。核对实际处于 done 且两份工具结果吻合的数量，不能按 50 全过先算。普通 GIL=0 基线不启用 tracemalloc。

## 独立组件和分配对照

同样使用上面的 isolated 环境，但每次把输出指向尚不存在的子目录。独立组件需要两个实际席：一个生成器兼本地 SSE、一个被测目标。单席时用 `--inline`，明确内存含生成器。每 10 秒及阶段边界读取内核 phys、RSS 和线程数；`footprint -f bytes -p PID`、`vmmap -summary -pages PID` 原样保存。

```sh
isolated "$PY" -X gil=0 -m scripts.bench.measure_gateway_http_heap "$LAB/g0" --windows 50 --waves 3 --period 3 --payload 85000 --idle 35
isolated "$PY" -X gil=1 -m scripts.bench.measure_gateway_http_heap "$LAB/g1" --windows 50 --waves 3 --period 3 --payload 85000 --idle 35 --trace
isolated "$PY" -X gil=1 -m scripts.bench.trace_gateway_http_allocations
isolated "$PY" -X gil=1 -m scripts.bench.trace_gateway_http_allocations --bare-threads
isolated "$PY" -X gil=0 -m scripts.bench.trace_gateway_http_allocations --bare-footprint
isolated "$PY" -X gil=0 -m scripts.bench.trace_gateway_http_allocations --bare-waves
```

`tracemalloc` 只用于 GIL=1 辅助对照，不是所有物理页，也不能给每个线程分摊内存；`GC` 回调量到的是 collection 首尾墙钟时间，不是独立测得的全进程停顿。`vmmap` 的虚拟保留地址与 RSS 的可回收页都不能当作物理泄漏。
