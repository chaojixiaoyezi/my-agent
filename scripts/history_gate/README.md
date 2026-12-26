# 历史增长门禁

在仓库根目录用目标树的 CPython 3.14 环境运行。需要 macOS 或 Linux 和系统 C 编译器。

```sh
PYTHON=python3 scripts/history_gate/gate.sh --tree "$PWD" > history.tsv
```

默认从 4,500 和 45,000 个历史会话各测一次。加 `--conversations 225` 可复测 225 和 2,250。其余数量按[规模表](history_sizes.tsv)等比取整，模型调用两边均保留 50,000 条。省略 `--tree` 时使用脚本所在的仓库。

- 首次先用本地 Echo 模型实际问答、执行工具和控制命令，再从成功回执生成过去 40 天的终态历史。主用户承担大部分历史，另有 20 个飞书个人目录。Gateway 端口为 0，HTTP 报文通过进程间套接字传送，不连接外部模型或飞书服务器。
- 归档默认保存在 `/tmp/history-gate-<用户编号>`，可用 `--cache` 指定新的私有目录。每次解包到独占副本，退出后清理副本。引用含绝对路径，同一路径可跨版本复测，勿移动归档或导入外部文件。强制中断留下工作目录时，另选新缓存。
- 计数库只注入被测网关。启动、预热、产品启动保护期和旧资料的首次整理列为 `warm`，仅观察。连续一分钟每秒不到 50 次才算整理完，最多等 30 分钟。之后依次测空闲 60 秒、普通提问、一次读文件、终端流式提问和飞书个人提问。后五个窗口中任一位置合计或单线程组的增量超过 32 次即返回 1，可用 `--max-extra-calls` 设绝对容差。通过返回 0，采集、校验或日志异常返回 2。
- 表按阶段和增量排列。`(全部调用)` 对每次拦截只计一次，函数行包含其子调用，不可相加。线程组去掉池内工位编号。`profile-会话数.json` 保留每个原生线程的编号、名称、调用种类、路径样例、调用栈和次数，`gateway-会话数.log` 保留运行日志。计数范围是 [counter.c](counter.c) 拦截的动态库调用，包括失败调用、目录迭代和 SQLite 页读写，不含工具子进程或绕过动态库的内核调用。

已有两份成功采集的 JSON 时可直接重算。随仓的 `examples` 是离线比较示例，仅含最初四个窗口。

```sh
python3 scripts/history_gate/compare.py scripts/history_gate/examples/one.json scripts/history_gate/examples/ten.json --max-extra-calls 1
```
