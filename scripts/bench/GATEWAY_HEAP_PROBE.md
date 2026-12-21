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

## 负载形状阶梯（743）

各档换全新目录，沿用上面的网关启动及控制命令，只增加诊断脚本参数。`--shape` 从短订单对照起，依次是 `control`、`history`（正常持久会话 16 条，provider 计实际看到的历史）、`children`（每第 3 波普通派 4–8 个子代理，每个两次工具+第三轮）、`output`（20–199 KB 文件和一个普通只读 shell）、`large-db`（前项加原生 schema 的 2 GiB 合成本户库）。分档结果只比较相近注入节拍下的实际物理，不把收到 202 或模型调用数当成工具结果/子代理终态。

- 启动例：`isolated "$PY" -X gil=0 -m scripts.bench.live_gateway_heap_soak --shape history --stage-seconds 95 --idle-stage-seconds 35`。保留同样的控制文件与 PID 记录方式；`--windows` 只用于校准，正式阶梯默认 50。核实 80–90K 用产品保守估算器，只数已经发到假模型的真实历史，非供应商分词器计费。
- `large-db` 跑前，先让 `isolated "$PY" -m scripts.bench.seed_gateway_heap_runtime "$LAB"` 退出（同席串行）。它使用原 schema 写关联的合成已结束任务/attempt/事件/工具/模型记录，写入 `$LAB/seed-runtime.db`，由新专属网关接入。没有大 BLOB 伪占盘，也不称作任何真实库的拷贝。重跑再构造或从专属不变种子克隆，在新 app 目录内采用。
- `-X gil=1 --shaped-trace` 另做独立对象观察。在离散的高占用采样和冷却末各保存前20分配点；不把追踪带来的 RSS 或捕获瞬间说成真实 GIL=0 峰值。缓存预算字节、去重可达 Python 字节、进程 SQLite C 分配器的全局 current/highwater、内核 phys 各自独立。
- 冷却段没有新业务，保留产品正常后台动作。应用 SIGTERM 退出码/未确认结果必须如实记录。没有跑两对同时 A/B 和交换端口，不写修后结论。

可另外用诊断参数 `--wide-file-reads` 在新隔离配置使用已支持的 `tool_read_max_chars=200000`，不要和默认输出档合表成修后。它不改原 32K 工具归档/预览、调用授权和任何产品默认。handler 长度从合成 owner 的原生工具索引 `size_bytes` 聚合，另数模型实际收到了多少。
