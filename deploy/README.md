# Tier 5 部署:K8s 零停机 + 队列深度自动扩缩

面向 10k–100k 并发的容器化部署。两层架构(异步入站 + 持久化队列 + 无状态 worker)落到 K8s 上的形态。

## 拓扑

```
飞书/IM ──▶ Service(my-agent-ingress) ──▶ [入站 Pod ×N] ──enqueue──▶ PostgreSQL(队列+数据)
                                          (ASGI,按 CPU/HPA 扩缩)         ▲
                                                                         │ SKIP-LOCKED 领取
                                          [worker Pod ×M] ◀──────────────┘
                                          (按 release channel/KEDA 扩缩)
                                                   │ restore/commit
                              PostgreSQL owner manifest(RLS) + versioned S3 objects
```

- **入站层**(`ingress.yaml`):`asgi_entry`,只 verify→decrypt→enqueue→立即 ack,**不内联跑 LLM**。按 CPU HPA 扩缩(HTTP 校验是 CPU-bound)。
- **worker 层**(`worker.yaml`):`worker_entry`,消费 stable 队列，恢复 PG/RLS + S3 owner 快照到 emptyDir，运行真实 Agent，快照提交后才回复飞书。按 stable 积压用 KEDA 扩缩；启动和 readiness 必须通过 bwrap 与 S3 versioning 硬门。
- **灰度层**(`canary.yaml`/`canary-route.yaml`):canary ingress 只写 canary 通道，canary worker 只领 canary；Gateway API 权重从 0 起，避免只灰度 HTTP 壳。
- **迁移层**(`migration.yaml`):独立 migration role 先跑 expand migrations；应用 Pod 只读验版本，待迁移即不启动。
- **长守层**(`monitor.yaml`):恢复正式 owner watch，并按真实 wall-clock 追加连续 proof；不调用 `scripts/watch_harness`。
- 两层**分开扩缩**:入站随连接/RPS,worker 随积压——互不绑架。

## 为什么 my-agent 能做到三家都没做的

研究核验 参考实现 / 长期助手 / 通道运行时 后,以下都落在我们 Tier 0/1 地基(PG、Redis、分布式锁、持久化队列、ASGI、worker 池)的延长线上:

| 能力 | 参考实现 | 长期助手 | 通道运行时 | my-agent |
|---|---|---|---|---|
| 真 RollingUpdate 多副本零停机 | 无 K8s | 无 K8s | Recreate+单副本 | ✅ worker 无状态(状态在 PG)→ 可放心多副本滚动 |
| `maxUnavailable:0` + readyz 就绪门 + preStop | — | — | 无 readyz 门/preStop | ✅ 新就绪前不减旧、退出先摘流量 |
| 队列深度自动扩缩(KEDA) | 无 | 无 | 无 | ✅ 直读队列表积压,IO/LLM 负载的正确弹性 |
| PodDisruptionBudget | 无 | 无 | 无 | ✅ 防节点维护一次干掉全副本 |
| tini PID 1 + 优雅退出 drain | 应用直作 PID1(漏收僵尸) | tini✅ | tini✅ | ✅ tini + SIGTERM→停领新活→在途跑完 |

## 零停机滚动的机制(应用侧 + 编排侧两道闸)

1. K8s 滚动:`maxUnavailable:0` 保证旧 Pod 在新 Pod `/readyz` 就绪前不下线 → 容量不掉。
2. 优雅退出:Pod 收 SIGTERM → `graceful.install_sigterm_drain` 翻 draining → `/readyz` 转 503 → Service 摘 endpoint → 新流量停。
3. `preStop: sleep 5` 等 endpoint 摘除传播;`terminationGracePeriodSeconds`(入站 60s / worker 120s)给在途请求/LLM turn 跑完。
4. worker 的在途消息靠**心跳续租**(`queue_worker._Heartbeat`)不被 `recover_stale` 误回收。

## 构建与部署

生产执行节点要求：

- Linux 容器；镜像通过系统包内置 bubblewrap，wheel 里的 vendor binary 仅作同架构离线兜底。
- 镜像默认使用标准 Python 3.14。构建时传入 `--build-arg PYTHON_FREE_THREADED=1` 可选用 3.14t，构建阶段会用 C 编译器安装 PyCryptodome。
- 默认固定的 Watchman 发行资产适用于 Linux amd64。其它架构须提供匹配的官方资产 URL 和 SHA256。
- 两种 ABI 都使用纯 Python psycopg 和系统 `libpq5`。直接安装 Linux 离线发行包时需预装 `libpq5`；使用桌面 OCR 时还需 `tesseract-ocr`、`tesseract-ocr-eng`、`tesseract-ocr-chi-sim` 和 `tesseract-ocr-chi-tra`。容器镜像已内置上述系统依赖。
- Kubernetes 1.36+，节点/文件系统/CRI 支持 Pod user namespace；worker 使用 `hostUsers:false`。
- bwrap probe 必须真实验证 namespace、owner 写入和隔离外文件不可见。失败 Pod 不 ready，worker 自身也在领取消息前退出。
- 不允许为通过 probe 打开 `privileged` 或宿主级 `SYS_ADMIN`；不能满足时应更换支持的节点/runtime。
- Docker 单机入口使用 `deploy/seccomp-bwrap.json`：它固定自 Moby 官方默认 profile，只额外放行 bwrap 创建内层 user/mount/PID namespace 所需调用；没有使用 `seccomp=unconfined`。
- K8s worker 使用 `Localhost` seccomp；节点供应链必须先把同一文件安装到 `/var/lib/kubelet/seccomp/my-agent/seccomp-bwrap.json`（可由节点镜像或 Security Profiles Operator 分发）。文件缺失时 Pod 应 `CreateContainerError`，不允许退回 RuntimeDefault。

```bash
# .dockerignore 只把生产源码和依赖清单送入 builder，本地 data/memory/logs 不进入 context。
docker build --platform linux/amd64 -f deploy/Dockerfile \
  --build-arg MY_AGENT_GIT_SHA="$(git rev-parse --verify HEAD)" -t my-agent:latest .
# 在最终 runtime/security context 中验 bwrap；必须退出 0。
docker run --rm --read-only --tmpfs /tmp:rw,nosuid,nodev,size=256m \
  --cap-drop=ALL --security-opt=no-new-privileges \
  --security-opt "seccomp=$(pwd)/deploy/seccomp-bwrap.json" my-agent:latest \
  python -m agent_py_agent.agent.tooling.sandbox --quiet
# 需先建 Secret（仓库不提供默认生产密码）：
# my-agent-db: url=受限 app role SQLAlchemy URL, migration_url=DDL/migration SQLAlchemy URL,
# backup_url=生产 libpq URL（供 pg_dump/restore guard，必须是 postgresql://，不能带 +psycopg）
# my-agent-redis: url；my-agent-tenant: id
# my-agent-feishu: encrypt_key, app_id, app_secret
# my-agent-owner-store: 环境变量同名键，至少 MY_AGENT_OWNER_S3_BUCKET；自建 endpoint 还应给
# MY_AGENT_OWNER_S3_ENDPOINT。凭据优先用 workload identity，也可用 AWS SDK 标准环境变量。
# IAM 至少允许 bucket versioning/head/list 与目标 prefix 的 Put/Get/Head；内容寻址对象不要求 Delete。
# 还需先把 deploy/seccomp-bwrap.json 分发到每个 execution node 的
# /var/lib/kubelet/seccomp/my-agent/seccomp-bwrap.json。
kubectl apply -f deploy/k8s/config.yaml -f deploy/k8s/storage.yaml
kubectl delete job my-agent-migrate --ignore-not-found
kubectl apply -f deploy/k8s/migration.yaml
kubectl wait --for=condition=complete job/my-agent-migrate --timeout=10m
kubectl apply -f deploy/k8s/ingress.yaml -f deploy/k8s/worker.yaml -f deploy/k8s/monitor.yaml
# worker KEDA ScaledObject 需集群已装 KEDA。
```

正式 scale 配置把 `WORKER_HANDLER` 固定为统一准入门、`WORKER_DOWNSTREAM` 固定为内置真实 Agent；
两者任一缺失都会阻断启动。LLM 配额经 env(`LLM_TENANT_RPS` / `LLM_TENANT_TOKEN_BUDGET` /
`LLM_TENANT_USD_BUDGET` / `LLM_MAX_INFLIGHT`)并由 Redis 跨副本共享。

## 灰度与回滚

目标集群需先安装 Gateway API 和 KEDA，并把 `canary-route.yaml` 的 `parentRefs.name` 与
`my-agent.invalid` 改成真实 Gateway/专用 webhook hostname。

1. 发布不可变 digest 的 canary 镜像，应用 `canary.yaml`，等待 ingress/worker ready。
2. 创建 `my-agent-canary-window` ConfigMap，`started_at_ms` 为本轮 UTC epoch ms。
3. 应用 `canary-route.yaml`，按 `1 -> 5 -> 10 -> 25 -> 50` 修改两个 backend weight。
4. 每次升权前删除并重建 `canary-analysis.yaml`；Job 失败不升权。
5. 回滚先把 canary weight 置 0，等 canary pending/claimed 为 0 后再缩 worker；禁止留下无人消费队列。

## 灾备

- 生产 PostgreSQL 必须启用托管 PITR/WAL 归档；`dr-backup.yaml` 的小时逻辑备份只是第二恢复面。
- owner bucket 必须启用 versioning、服务端加密、生命周期与跨区复制；worker 启动检查 versioning。
- `dr-restore.yaml` 只准使用隔离 restore URL，拒绝其等于生产 backup URL，并要求实际数据库名等于
  `DR_EXPECTED_DATABASE` 且以 `my_agent_dr_` 开头。恢复后还要真跑 schema/RLS/owner object 重放，
  不能只看 Job Complete。

worker owner 主体不再使用 RWX：PostgreSQL/RLS manifest + S3 是事实源，emptyDir 是可丢缓存。
monitor 的 watch/proof 当前仍使用单副本 RWO 卷，后续应迁独立 watch ledger。目标 10 万用户仍需验证
对象数/带宽、热点 owner 锁等待、multipart、GC、跨区恢复与成本。

单机用户不需要手工执行上述命令；根目录 `install.sh` 默认完成 build、probe 和透明 CLI 包装。

## Cell 部署（Stage 1）

该拓扑独立于上面的队列 worker 部署：个人 HTTP/飞书 webhook → 单副本 Go cell-router →
组织闭包所属 Cell（每个 Cell 单副本 StatefulSet + 独占 home PVC）。目录按组织放置，
新增 Cell 不移动已有组织；未知 owner 保留在 OWNER_UNKNOWN 死信，不选默认 Cell。

每个 Cell 只服务一个飞书应用。`single_cell` 应用在 Cell 内保持长连接、不经路由器；
`by_owner` 应用使用 webhook，路由器持久保存回执后才 ACK，卡片和 challenge 保持同步。
HTTP 个人凭据只以摘要存目录，Cell 凭据经 Secret 文件/runtime 层提供；不能提交明文凭据。

清单为 `k8s/cell-statefulset.yaml`、`k8s/cell-router.yaml`、`k8s/cell-networkpolicy.yaml`，
模板为 `cell-template/agent_config.cell.yaml`。准备 Secret、存储和节点 Localhost seccomp profile 后，
先应用 NetworkPolicy 再启动工作负载；管理口保持 ClusterIP，不暴露到公网。
Cell 前台运行 gateway supervisor，postStart 显式登记飞书适配器供原监护逻辑恢复，避免空 home 无 webhook 监听器。

目录 seed 是已提交 JSON；修改后先校验挂载内容，再发 SIGHUP 原子重载，非法快照保留旧版。
应用 Encrypt Key/Verification Token 的热变更被拒绝；需先暂停入口、以旧凭据处理全部待投递和死信，
经过平台重投窗口后再协调换 Secret 并重启，不能在旧密文尚需重放时直接轮换。

手工移动组织必须逐步留证：

1. **冻结**：把源 Cell 标为 frozen，重载目录，使新 HTTP 请求明确 503、飞书事件可靠积压。
2. **排空**：确认源 Cell 所有在途请求和外部副作用结束；停源 Cell，取得退出证明，不只看 TCP 或 Pod 状态。
3. **拷贝 home 与卷**：保留旧卷只读备份，再将整个组织闭包及其相关状态复制到目标卷；涉及 SQLite 时
   必须停写后复制或使用一致性备份，不能在运行时只复制主文件。比较清单和摘要，不迁单个在途请求。
4. **切换目录**：目标为相同应用和凭据的 Cell；更新该组织的 cell_id，完整校验后 SIGHUP。
5. **解冻**：先确认目标身份与数据、单写者和本地业务入口，再恢复 serving，重放积压；旧写者不得复活。

死信由受限管理口查询 `/dlq?reason=OWNER_UNKNOWN&limit=10`；完成接入并成功重载目录后，
向 `/dlq/replay` POST `{"app_id":"app-example","event_id":"event-example"}`。
`/receipts` 查询投递状态；`/configz` 查看有效运维参数。ACK 只证明账本已接收，不证明 Cell 已执行。

上线顺序固定为 **S1-W5 合入 → S1-INT 配置注册与联调 → Cells**。
真实飞书时序与 k8s 应用尚须目标环境验收；本机路由器测试不代替该验收。
构建、参数默认值、凭据准备及完整运行手册见 [`cell-router/README.md`](cell-router/README.md)。
