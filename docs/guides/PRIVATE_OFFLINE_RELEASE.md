# 临时离线发行包

状态：2026-10-13，R01–R21 的 `.20261013.4` 为上一版；用户已授权本轮 M01–M09/C01–C04/L01 修复推送 main 并打包。`.20261013.5` 是 14 项修复的隔离验收候选，随后追加模型等待刷新，交付版本改为 `0.3.0-tui-preview.20261013.6`。每次发布使用 main 的准确提交冻结源码，安装包 `release.json` 的 `base_commit` 和 `source_sha256` 是对应关系。本轮见 [核查与实施](../design/IM_CLOUD_SCHEDULE_LATENCY_REVIEW.md)，上一轮见 [本期交接](../tasks/IM_MONITOR_PERMISSIONS_IMPLEMENTATION.md)。各历史包验收不能冒充本次包的验收。

## 适用范围与内容

- 目标为无桌面的 Ubuntu 20.04、22.04、24.04，x86_64；实际机器信息为 Ubuntu 22.04.5 / appuser。
- 自包含 CPython 3.11、项目默认依赖及原 `scale,secrets` extra；不要求目标机安装 Python、pip、Docker、Node.js 或编译器。
- 业务模块转换成无源码 CPython 字节码，保留 `python -m`、子进程及原模块导入语义；不会随包交付业务 `.py` 源码。
  字节码可以被逆向，本格式不是加密或不可逆保护。配置、提示词、开放插件模板、第三方源码与许可证保持可读。
- 宿主源码不随包；用户账号、密钥、已有会话、开发记录和测试凭据不进入载荷。
- 原 bubblewrap 0.8.0 与原 openEuler 补丁在 Ubuntu 20.04 重新链接，带局部 libcap、对应源码和许可；
  系统 bubblewrap 优先，没有系统版本时使用随包版本。沙箱判定仍沿原合同，不绕过 namespace / AppArmor。
- 安装完全离线。模型请求仍需能访问用户配置的模型服务；额外安装插件或任务要求的软件，可能需要内网软件源。

## 目录与首次安装

账户的 Linux HOME 保持原样。安装位置通过 `--prefix` 显式指定，后续更新必须使用同一路径。

```text
/app/.my-agent/
|-- releases/          # 不可变程序版本；保留旧版本
|-- current            # 原子切换的当前版本链接
|-- bin/my-agent-preview  # 固定启动入口，不依赖登录 HOME
`-- data/              # 配置、密钥、会话、缓存、临时文件和工作文件
    `-- owners/local/main/  # 原 owner resolver 返回的默认工作目录；tasks 等业务文件在这里
        `-- workspace/     # 原运行时工作布局，Gateway 服务状态在这里
```

如果 appuser 无权在 /app 建目录，管理员只需准备一次：

```bash
sudo install -d -o appuser -g "$(id -gn appuser)" -m 750 /app/.my-agent
```

把 `.run` 上传到当前登录目录（例如 `~/`），首次安装目录 `/app/.my-agent` 保持为空；
随后以 appuser 安装。Ubuntu 标准安装自带所需 bash、tar、gzip 和 coreutils，无须另装运行时：

```bash
bash my-agent-版本-linux-x86_64.run --prefix /app/.my-agent
/app/.my-agent/bin/my-agent-preview --version
/app/.my-agent/bin/my-agent-preview --configure-model
/app/.my-agent/bin/my-agent-preview gateway start --ready-timeout 30
/app/.my-agent/bin/my-agent-preview
```

安装和更新都不会替你启用守望服务：没有启用时，网关崩溃或机器重启后不会自己启动，安装程序会在最后提示这一点。
有 systemd 的 Linux 上，用运行网关的账号执行一次下面两条命令即可，之后的更新会自动沿用：

```bash
loginctl enable-linger appuser
/app/.my-agent/bin/my-agent-preview gateway supervisor install-service
```

第一条让这个账号的服务在没有人登录时也运行，并随机器启动，系统要求授权时由管理员执行；第二条写入并启用当前用户的
`my-agent-gw-supervisor.service`。没有 systemd 的机器（例如 macOS）不能安装这个服务：可以手动执行
`gateway supervisor start`，网关崩溃后会自动拉起；机器重启后这条命令要再执行一次。

如需直接输入 `my-agent`，可为当前用户创建固定入口（不复制程序，后续更新仍跟随 current）：

```bash
mkdir -p ~/.local/bin
ln -sfn /app/.my-agent/bin/my-agent-preview ~/.local/bin/my-agent
export PATH="$HOME/.local/bin:$PATH"
```

将 PATH 那一行放入自己的 shell 启动文件即可永久生效。已有命令或别名能正常使用时无需重复设置。

首装配置使用独立 Gateway 端口 18420，与普通安装的 8420 分开；用户可以在自己的配置里修改。
程序始终使用原配置解析器和 Gateway 启动链，没有第二个调度入口。`workspace_root` 保持默认空值，
由原 owner resolver 在 data 下确定用户目录；不创建 owner home 外的工作区，不默认开启 Full Access。

## 百炼与中文

交互配置会询问 Base URL、模型 ID 和不回显的 API Key。当前用户提供的接口为：

- Base URL：`https://dashscope.aliyuncs.com/compatible-mode/v1`
- 模型：`qwen3.7-max`
- Key：只在服务器本地输入，不在命令行或分发包里保存。

配置入口写原 `model_backend=openai_compatible`、`api_base`、`model_name` 和 `api_key`；
`/chat/completions` 和 Bearer 请求头由原后端处理。以实际账号开通的模型和允许访问的地址为准。
接口格式参考[阿里云官方说明](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions/)。

启动器显式启用 UTF-8，原 CLI 也对标准流设置 UTF-8。SSH 客户端须选择 UTF-8 和有中文字形的字体；
服务器 locale 是 UTF-8 但中文呈方框时，应检查客户端字体。客户端设置不会通过安装包修改。

## 同一路径更新

1. 等当前任务结束，退出本安装的所有 TUI；上传新版 `.run` 和配套 `SHA256SUMS`。
2. 执行 `sha256sum -c SHA256SUMS`，然后 `bash 新包.run --update --prefix /app/.my-agent`。
3. 用同一固定入口查看 `--version` 并进入 TUI。更新器自动停下并重新启动 Gateway 和 adapter，不必提前手工停止它们。更新成功后 Gateway 一定会启动；配置好的飞书适配器和已启用的 Supervisor 用户服务即使更新前是关着的，也会一起启动，不需要的请在更新后停掉。

更新前请确认旧数据来源可信、数据目录内没有挂载的其他目录，并暂停本安装之外仍可写入数据目录的程序。更新器确认停服、候选包校验通过后，会在 `<prefix>/data` 内移除当前账户所属目录和单链接普通文件的同组/他人写权限；不跟随链接、不改文件内容，并打印处理和跳过的条目数。未展开目录只计一次，不代表已检查其后代；原有完整性盘点仍会拒绝不能读取的必需目录。收紧模式位不证明旧内容的历史来源；对来源存疑的数据，先隔离并与可信备份核对。新启动器使用 `umask 077` 防止再生成这类文件。

若切换状态为 `OWNER_STATE_PERMISSION_DENIED`，该户维护也会暂停。请按状态所示针对实际数据目录核对归属并停服处理，不要仅为改权限再发起一次包更新。修复后启动网关，控制器会立即安排权限拒绝户复查；未修复仍保留原件并沿既有退避排期复查，未更改其他错误的排期。

新版也可执行 `/app/.my-agent/bin/my-agent-preview update --package 新包.run`。
省略 `--prefix` 时自动识别当前账户的原安装；存在多个安装时要求明确选原路径，填成新的路径会拒绝建立第二套 Gateway。
深层自定义安装目录用显式 `--prefix` 更新，仍校验同一账户、路径与原安装标记，不要求登录 HOME 或环境变量保持不变。
从 `.20261012.8` 更新须使用新包的 `bash … --update` 入口；旧 CLI 不具备新版的离线 update 子命令。
更新器不等正在进行的任务：它马上执行 `gateway stop --timeout 3 --kill`，没说完的那一轮在新版启动后续上或给出说明。不想打断谁，就先等任务结束再更新。
更新器复用 canonical owner/runtime 服务目录，不用当前工作目录或安装器的 HOME 猜 PID 地址。
旧版心跳丢失启动通道时，更新器明确从原 registry 的 `channels[].name` 快照迁移；空、非法或冲突记录会在停服务前拒绝更新。

从 `20261222.2` 或更早的版本升上来时，第一次启动要先把旧的小文件接进数据库：普通机器几秒，几十万个旧文件的机器一两分钟。更新器最多等 10 分钟，就绪了马上往下走。每个人第一次说话时还会接一次自己的旧文件，普通用户不到一秒，只有他自己等。手工启动时用 `gateway start --ready-timeout 600`。

`gateway stop` 不等于 `adapter stop`；通道是独立进程，停止 Gateway 后可能继续占用旧版运行时。自动更新分别控制两者。若已手工停止服务，更新后按需执行 `gateway start --ready-timeout 30`、`adapter start --channel feishu --daemon`。更新期间连接暂时中断，停止不删除飞书配置/凭据或记忆，恢复后须实测收发。

安装器先核对包 SHA256 与逐文件清单，再复制到新的版本目录，最后原子切换 current。
停服务前发现本安装仍有交互 TUI 时拒绝更新；原服务控制完成后仍有活动旧进程则列出 PID 并拒绝切换，不按进程名称批量杀任务。
同版本不同内容拒绝覆盖；传输损坏不切换当前版本。更新保留 data 内的配置、历史和工作文件原字节。
不自动变更 Linux HOME、不迁移其它 my-agent 安装；安装服务器只切换该 prefix 的发行版本，不操作开发仓库。
保留旧程序不等于数据库降级方案；本临时更新流程不承诺跨任意未来数据 schema 的自动回退。

### 更新时自动换掉的旧出厂值

配置文件里明写着旧版出厂值的几项，更新时换成新版的出厂值，注释和用户自己改过的值都不动，换了哪些会打印出来。
1117 出厂关着的事件中心（`gateway_event_hub_ring_events`、`gateway_event_fallback_poll_seconds`）换成 `auto`，
维护分片 `retention_scan_slice_ms` 从 25 换成 75；1208 让空闲线程留 30 秒的 `gateway_worker_idle_retire_seconds` 换成 1 秒，空闲时少占内存。
下面这些旧值照旧保留，功能和容量与更新前一样，想要新出厂值的自己改：

| 配置项 | 1117 写在文件里的值 | 新版出厂值 |
|---|---|---|
| `enable_memory_search_tool` | false | true |
| `enable_file_syntax_diagnostics` | false | true |
| `tool_discovery_cache_pin_enabled` | false | true |
| `compact_landmark_max_tokens` | 20000 | 4000 |
| `gateway_stop_timeout` | 20 | 5 |
| 并发和排队的上限（`gateway_*_inflight_limit`、`gateway_http_*`、`gateway_native_stream_max`、`owner_agent_pool_max_agents`） | 固定数字 | auto（按机器算，不会比旧数字小） |

### 从 1117 或 1203 更新时核对审批开关

旧版从工作区的 `config/capability_config.yaml` 读取 `command_approval_filter_enabled` 和
`target_scope_policy_enabled`。新版从共享数据目录的 `<MY_AGENT_HOME>/config/capability_config.yaml`
读取这两项。更新前由部署者逐项核对，把需要延续的布尔值写入共享文件。请保留共享文件中已有的其他配置，
并在回滚窗口保留旧位置的同值设置。启动日志的 `APPROVAL_SWITCH_CONFIG_MOVED` 指出旧值和应检查的共享文件。
更新后用隔离会话验证已配置的审批与目标范围约束，再恢复流量。

### 已安装的 systemd 服务补一行 `OOMPolicy=continue`

用户的命令和 Gateway 在同一个 systemd 服务里运行。内存耗尽时内核先杀掉占内存的那条命令，但 systemd 默认的
`OOMPolicy=stop` 随后会停掉整个服务，所有用户都会中断。新版写出的服务文件已带 `OOMPolicy=continue`：只有那条命令失败，
服务继续运行。更新不改写已经安装的服务文件，用 systemd 运行的旧安装请补一个附加文件：

```bash
unit=my-agent-gw-supervisor.service   # 或 my-agent-gateway.service，以实际安装的服务名为准
mkdir -p ~/.config/systemd/user/"$unit".d
printf '[Service]\nOOMPolicy=continue\n' > ~/.config/systemd/user/"$unit".d/oom.conf
systemctl --user daemon-reload
systemctl --user show "$unit" -p OOMPolicy   # 应显示 OOMPolicy=continue
```

系统级服务去掉 `--user`，目录换成 `/etc/systemd/system/`。243 之前的 systemd 没有这个设置，也不会因此停掉服务，无需处理。
以上依据 systemd.service(5) 手册，尚未在真实 systemd 上复现内存耗尽的过程。

### 安装升代与版本激活的状态分离（`.runtime-db-generation-adoption.json`）

离线更新严格区分**数据代际接管完成**（`data_adoption`）与**新程序激活完成**（`activation`），并在变更首个 owner 运行库前先将原 `current` 身份（`previous_release`）与待发布候选身份（`candidate_release`）写入 `<prefix>/.runtime-db-generation-adoption.json`：

- **预检或根目录核验失败（零写盘）**：若配置的数据根或其父目录不可访问（如 `EACCES`）、存在符号链接或有 owner 处于活跃写/未来代际，回执记录 `state: "refused"` 与注册错误码（如 `OWNER_SCOPE_UNAVAILABLE`、`RUNTIME_DB_RECOVERY_DEFERRED`、`STORE_SCHEMA_NEWER`），不会切换 `current`，未改写前可按原流程恢复旧服务。
- **数据接管完成但程序激活尚未完成（`awaiting_activation`）**：若部分或全部冷 owner 已提交 `schema_generation=2`（`data_adoption.state: "completed"`、`effect_outcome: "committed"`），而随后写入启动器（`bin/`）或替换 `current` 失败，回执保持 `state: "awaiting_activation"` 与 `activation.state: "pending"`，并保留停服维护锁且**严禁自动拉起不兼容旧版本**。后续即使以“零新升代”重跑更新或遭遇发现失败，该未决激活义务仍会保留，不会被误覆盖为 `completed / not_started`。
- **两类运维恢复路径**：
  1. **修复阻断并继续激活新版本（推荐）**：检查目录权限（如 `<prefix>/bin`、`<prefix>/current` 及配置的数据根）或磁盘 I/O 问题并修复后，直接重跑同一 `bash 新包.run --update --prefix <prefix>`（或 `installer.main()`）。更新器将幂等跳过已升代 owner，完成 `current` 原子切换并核验其 `release.json` 与候选身份一致，随后将回执结清为 `state: "completed"`、`activation.state: "completed"`（并将该版本登记进 `compatible_releases`），最后再恢复启动新版服务。若此前已发生 `current` 切换但最终回执落盘被中断，重试或 `reconcile_activation_state` 也会核验实际 `current` 并幂等结清。
  2. **确认需退回不兼容旧版本**：严禁直接取消维护锁并启动旧版 Gateway；必须先对受影响 owner 副本执行下方 **(a) 随包 `prepare_runtime_db_rollback`** 完成全量还原至 `"state": "ready"` 且 `"remaining": 0`（或按 **(b)** 恢复停写前匹配快照），确认全部 owner 就绪后再行切回旧程序。
- **空库、纯内联库或已兼容高代际 `current`**：若升级未提交任何 `schema_generation=2` 改写（`effect_outcome: "not_started"`、`activation.state: "not_required"`），或当前 `current` 本身已登记为兼容代际 2 的版本（见 `compatible_releases`），发布失败时仍可安全恢复原服务。

## 离线版本回退与数据降级边界

当线上需要从新版本（如含外置大结果 `tool_result_blob.v1` 的 Wave 2 发行）回退到旧版（如 `3db9d1300` 基线）时，必须先停止该安装的全部写端（Gateway、adapter、定时/后台任务及全部 TUI），并完整留存当前升级盘与对应程序目录（保留 `runtime.db`、`-wal`/`-shm`、回执引用及 `data/tool_operation_results/` 正文目录）作为恢复与对账依据。正式离线升级（`--update`）会在宣布切换前覆盖既有冷 owner：凡 `runtime.db` 存在 `tool_result_blob.v1` 外置引用的 owner（含从未写入新数据的冷 owner），均会按 R1 事务记录 `tool_result_blob_prior_schema_generation`、`tool_result_blob_generation_owner='tool_result_blob.v1'` 并将 `schema_generation` 置为 `2`；空库或仅含内联结果的 owner 保持原代际（`absent`/`0`/`1`）。数据代际保护由 `runtime.db` 的 `schema_generation`（`2`）独立执行：即使跳过更新器直接启动旧程序包，旧运行时也会在读/写入口返回 `STORE_SCHEMA_NEWER` 拒绝误读。若待回退副本来自早期未设代际门的快照，也必须通过下方离线转换工具检查；仅当转换工具返回 `"state": "ready"` 且 `"remaining": 0` 时，才可确认该 owner 不含外置引用或已完整还原。

**严禁操作（红线）：**

- 严禁整目录删除 owner 目录或清空整个 `cache/` 目录。
- 严禁通过随意调大 owner 磁盘配额来掩盖可重建投影占用。
- 严禁在旧版看到空结果或不确定终态后重新执行原业务副作用。
- 严禁手工直接修改 `runtime.db` 的 `metadata.schema_generation` 等 schema 头字段。
- 严禁删除 owner 下的 `archive/segments/` 与 `owner_state.sqlite3`：更新后的新回合在结算一小时后打包进去，回退到 1208 或 1117 时旧版看不到这些新回合（只显示找不到，不报错、不重跑、不重发），更新前的旧回合照常可见；重新升级后新版全部读回。

根据是否需要保留升级后产生的新写入，运维人员应严格按以下三条路径之一操作：

### (a) 保留升级后写入的受控回退（离线副本转换）

1. 在全部写端停止后，对需要回退的受影响 owner 制作独立的离线副本（保留原升级安装目录作为恢复点，禁止在共享或运行中的安装盘上直接转换；`--owner-home` 必须指向真实普通目录而非符号链接）。
2. 无源码私有发行包已将转换 CLI 打入随包 `agent_py_agent` 字节码中。使用已安装运行时的随包解释器（例如 `<prefix>` 为 `/app/.my-agent` 时使用 `/app/.my-agent/current/runtime/bin/python3`），传入 `-I -B`（隔离环境且不向不可变版本目录写 `__pycache__`），先对离线副本执行只读预览，确认待还原引用数及正文完整性（不改盘；源码开发仓内 `python3 scripts/prepare_runtime_db_rollback.py ...` 调用同一入口）：

```bash
<prefix>/current/runtime/bin/python3 -I -B -m agent_py_agent.cli.prepare_runtime_db_rollback --owner-home <离线副本owner目录>
```

3. 预览通过且确认无缺失/损坏 blob 后，执行页级受控转换（按 `tool_operation_result_blobs.operation_id` 主键分页、逐页提交；支持可选预算参数 `--page-size N`、`--max-pages N`、`--max-bytes N`）：

```bash
<prefix>/current/runtime/bin/python3 -I -B -m agent_py_agent.cli.prepare_runtime_db_rollback --owner-home <离线副本owner目录> --apply
```

   如需分批控制单轮变更页数或字节数，可附带预算参数（例如 `--page-size 64 --max-pages 10 --max-bytes 16777216`），中断或达到预算后直接重跑同一 `--apply` 命令即可从剩余引用续传。

4. **回执状态处置（`preview` / `partial` / `refused` / `ready`）**：命令以单行 JSON 输出回执（含 `state`、`owner`、`prior_generation`、`checked`、`converted`、`remaining`、`cursor`、`error_code`、`effect_outcome`、`next_action`）：
   - `preview`（退出码 `0`）：只读预览完成，未改写数据库；若 `remaining > 0` 或仍处于代际 `2`，须继续执行 `--apply`。
   - `partial`（退出码 `0`）：已按预算或页间中断提交部分页，`remaining > 0`，`runtime.db` 仍保持 `schema_generation=2` 代际门保护以阻止旧版误读。**严禁在 `partial` 状态下启动旧程序**；直接重跑 `--apply` 命令续传，直到全部外置引用清零。
   - `refused`（退出码 `2`）：存在阻断条件（如 `ACTIVE_WRITER_PRESENT` 活跃写端/文件锁、`RECOVERY_PENDING` 未结恢复意图、`BLOB_REHYDRATE_FAILED` / `BLOB_REF_MISMATCH` / `ORPHAN_EXTERNALIZED_ENVELOPE` 正文缺失或损坏、`STORE_SCHEMA_NEWER` 未知高代际、`UNSAFE_PATH_SYMLINK` / `OWNER_HOME_INVALID` / `RUNTIME_DB_MISSING` 路径异常或 `INVALID_BUDGET` 参数错误）。**严禁切换旧程序**；须保留原升级盘，按 `error_code`、`effect_outcome` 与 `next_action` 排查修复（例如确认停尽写端、从留存升级盘补齐缺失文件或改走路径 (b)）后再重新预览并 `--apply`。
   - `ready`（退出码 `0` 且 `remaining == 0`）：全部外置引用已在同事务内还原为原 `output`、`result_envelope`、`redacted_input`，全表流式扫描确认零残留 `externalized` 信封，且仅在持有独占离线锁并确认 `tool_result_blob_generation_owner == 'tool_result_blob.v1'` 时恢复原记录的 `schema_generation`（对本就无外置引用的低代际 owner 则直接确认就绪）。仅此状态允许交由旧程序读取。
   - 有监控设了“每轮最长时间”（`policy.run_timeout_seconds`）时返回 `refused` / `SCHEDULER_RUN_LIMIT_UNSUPPORTED`，并在 `monitors_with_run_limit` 逐条列出：1208 和 1117 不认识这个设置，会把这些监控整条停用。加上 `--drop-run-limits` 再执行，时限去掉，监控照常按时跑，只是每轮不再限时。把清单留好，告诉监控的主人。
5. **放行条件与多 owner 逐一核验**：若存在多个受影响 owner（如 `data/owners/<provider>/<user_id>` 下的多个目录），须为每个 owner 制作离线副本并**逐一**执行上述预览与 `--apply` 流程。只要任意一个 owner 处于 `partial` 或 `refused`，整套安装**严禁**放行切换，必须将全部 `partial` owner 续传至 `ready` 并妥善处置每个 `refused` owner（或对个别不可恢复 owner 保留原升级盘并改按路径 (b) 切回升级前快照）。当且仅当**全部**待迁移 owner 均返回 `"state": "ready"` 且 `"remaining": 0` 后，方可切回旧程序读取对应副本。切换后必须使用真实旧程序按受影响 owner 逐个执行只读操作重放与历史读抽验（核验 `output`、`result_envelope`、`redacted_input`、`effect_source_ref` 四字段完整一致且 `handler_executed` / handler 执行次数为 `0`），不能只凭 Gateway `/status` 返回 HTTP 200 判断回退成功。原路径下如有随文件身份绑定的派生投影，需保持原安装路径/owner 绑定，或在切换后按路径 (b)/(c) 重建已确认的可丢弃派生索引。

### 目标是 1117：保留新写入的附加门槛（未全面验收，不是启动许可）

1. 先比对两个版本的审批开关、逐户逐工作区的归属、调度定义、在途任务与投递义务。保留相应权限、原始清单和只读参照。**不要**手工删策略字段来使旧版读过；非零 `policy.run_timeout_seconds` 会让整个监控报 `SCHEDULER_JOB_INVALID`，只用 (a) 里的 `--drop-run-limits` 去掉；前置脚本、通知策略等即使未报错也不代表旧版会遵守。若有无法证明等价的定义、凭据绑定、任务/回执或独占归档，停在新版；不能承诺无损回退。
2. 在真实更新窗口排空所有写端，停 Gateway、各 adapter、定时/后台进程和 TUI。封存同一时点的**全部** owner、共享 Gateway、配置、程序与 SQLite 伴随文件。在已核验的新版安装执行 `<prefix>/bin/my-agent-preview storage export-back --all --json`，保留全部回执；只在退出 0 且最后一步为 `handoff`（`ok`、`handed_off` 或有证据的 `nothing_to_export`）时继续。拒绝、未确认停写、未知域、容量不足或旧版读回缺失均不切换。这个命令本身不是 1117 全域验收；导回后仍保持停写。
3. 使用**导回后**的冻结映像制作转换副本；按上方 (a)，用新版随包解释器对每个 owner 执行 `-I -B -m agent_py_agent.cli.prepare_runtime_db_rollback --owner-home <副本owner> --gateway-root <对应冻结共享队列的转换副本>`，先预览，再加 `--apply`，必要时续页。所有 owner 均须 `state=ready, remaining=0`，共享队列也要核对；`--skip-gateway` 仅证明单户。不要手改代际、复活删除项或清理规范原件。
4. 1117 读取平铺正文。逐库用隔离且无写者的**副本**核对全文、搜索和存在位；凡需 1117 专用 FTS 转换，保留完整正文目录，先在离线工作副本完成 WAL checkpoint（`PRAGMA wal_checkpoint(TRUNCATE)` 的 busy=0、无未归并 WAL），再制作互不包含的源与目标副本。两份必须来自同一未完成 FTS 任务。配置应指向目标副本所在的正确物理 owner、工作区；执行：
   ```bash
   <prefix>/bin/my-agent-preview --config <该owner的副本配置> local-rebuild --workspace-root <目标工作区> --prepare-fts-downgrade 1117 --source-fts-db <另一份冻结工作区的local.db> --target-fts-source <干净的1117-Git工作树> --target-fts-python <1117实际解释器>
   ```
   核对提交为 `3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c`。仅 `retry`（退出 75）时，带同一 `--expected-fts-job <job_id>` 在同一对副本续跑，直到 `ready=true`。缺任务、不同任务、无准确源码/解释器、仍有写者或只知道索引有行均不能证明正文可读；不要造任务、强制改库或用 `--reset`。
5. 不启服务，先在转换副本用**独立的该提交 1117 原生读者**逐户比对聊天、任务、全部监控及历史、脚本、记忆、全文、授权与原终态凭据；所有 ID、顺序、状态、应有内容和数量要对上。额外核对旧版不会把已结算项重新入队/漏掉待办，再验证 1117 在隔离副本中新写的样本仍能被新版读回。任一未覆、读错或少项就不要启动 1117；保留原新版盘。只接受丢弃升级后新写入时，才另选 (b) 的完整一致快照。

### (b) 恢复升级前停写快照备份

1. 若不需要在旧程序中保留升级后新写入，可先完整保存当前故障升级盘用于后续对账，再恢复停写时留存的匹配旧程序、旧配置与升级前全盘快照。
2. **明确数据范围**：升级前快照保存时间点之后新产生的会话、工具操作、记忆与产物**不包含在该快照中**，需从已留存的升级盘副本另行提取对账，不可将两个时间点的目录盲目混拼。
3. 若恢复工具执行文件级复制导致文件 inode 身份变化，旧程序可能会因身份校验拒绝派生投影（如 `cache_binding_mismatch` 或 `observation ack journal was replaced`）。应在停写状态下仅将确认为**派生缓存/投影**的 `cache/owner_read_index.sqlite3`、`cache/owner_read_index/` 与对应 `.<store>-observations.sqlite3`（及伴随 SQLite 侧文件）隔离/清理以由旧版重建，同时完整保留规范 JSONL、独立 ack 日志、`runtime.db` 与所有业务权威文件。

### (c) 有限 owner 配额与文件级复制回退处理

1. 当部署显式启用了有限磁盘配额（如 `quota.v2.max_disk_mb > 0`，例如 1 GiB 场景；出厂默认 `0` 表示不限制），而旧版本未排除新版按来源生成的派生分片目录、将其计入用量并触发 `OwnerQuotaExceeded` 时，先停止写端，仅将确认为派生格式的 `cache/owner_read_index/` 分片目录（及已确认的派生 `cache/owner_read_index.sqlite3*`）隔离移出配额根目录或清理重建。
2. 原始遥测 JSONL 与全部权威数据须全程完整保留；不得借“解决配额不足”随意调大配额或删除整个 owner 目录。

## 构建与验收

构建使用冻结生产源码，经原 setuptools wheel 过滤开发专用模块；依赖只在构建机下载。
`scripts/private_release/prepare_runtime.sh` 准备运行时，`prepare_bwrap.sh` 重建同源沙箱，
`build.py` 生成参数展示快照、转换字节码、生成逐文件清单及自解压头。`installer.py` 和 `configure.py`
也编译进包。自解压头仅需 Ubuntu 自带 bash/tar/gzip/coreutils。
`prepare_runtime.sh` 最后一步打印运行时清单（Python 版本、SQLite 版本与 `sqlite_source_id()`）。
内嵌 SQLite 落在 WAL-reset 损坏缺陷范围（3.7.0–3.51.2，3.44.6+/3.50.7+ 回移植除外）时，脚本以非零退出，拒绝产出运行时。
基座解释器须换成内嵌 SQLite ≥3.51.3 的构建。Gateway 启动日志与 `/status` 的 `runtime_manifest` 报出同一组事实。

### 修复模块 my_agent_sqlite（SQLite 与 JSON）

随包解释器自带的两个 C 模块各有一处多线程缺陷，上游已修，但能用的发行版都还没带上。我们把它们连同修复另编成一个 wheel，随运行时安装：

- `_sqlite3`：SQLite 3.25.0 到 3.55.0 关闭数据库文件时，会抹掉同一进程里另一个线程刚加上的文件锁，别的进程随后就能写坏这个库
  （Windows 除外）。上游 2026-12-09 修复（cb28ed859d）。模块里的 SQLite 固定为 3.53.1。
- `_json`：自由线程的 3.14 里，一个线程 `json.dumps` 时别的线程改同一个 dict 或 list，整个进程段错误。上游只在 3.15 修了（gh-116738）。

1. 编译：用目标运行时的解释器执行，Linux 在 Ubuntu 20.04 构建机上，Mac 在本机。只读两份官方源码包，不联网。
   脚本核对源码摘要、打 `scripts/sqlite_module/` 下的两个补丁，编译两遍（第二遍按 `train.py` 的实测数据优化，速度才不低于自带的），
   再跑两个竞态测试并逐项比对 SQLite 的编译选项，全部通过才产出 wheel。

   ```bash
   <runtime>/bin/python3 -I -B scripts/build_sqlite_module.py --cpython Python-3.14.11.tar.xz \
     --sqlite sqlite-autoconf-3530100.tar.gz --output <输出目录>
   ```

2. 安装：`<runtime>/bin/python3 -I -m pip install --no-index --no-deps --no-compile <wheel>`。`prepare_runtime.sh` 从构建目录的
   `wheels/` 里装；复用旧载荷和 Mac 本机候选要各装一次，`sync_local_runtime.sh` 不收没装它的候选。
   wheel 里的 `.pth` 让这份运行时的每个 Python 进程（含 `-I` 子进程）都改用它们。
3. 重编：换解释器小版本时必须重编，并把新版 CPython 源码包的摘要登记进脚本。解释器自带这两处修复后，删掉这个模块，
   并更新 `agent/common/native_repairs.py`。

`prepare_runtime.sh` 和 `build.py` 检查随包解释器实际加载的两个模块，缺任何一处修复就拒绝出包（`RELEASE_NATIVE_REPAIR_REQUIRED`）。
运行时装了模块却没用上（库文件坏了、`.pth` 没执行）时，`my-agent` 命令以 `NATIVE_REPAIR_NOT_LOADED` 说明原因并退出，只有停网关、看门狗和适配器的命令照常执行。
重装当前版本（`bash 同一个包.run --update`）会补回坏掉的文件，更新到新版本也可以。
正常时 `/status` 的 `runtime_manifest` 里 `sqlite.close_race_fixed` 和 `python.json_dumps_race_fixed` 都为 `true`、`sqlite.source_id` 以 `lock` 结尾；
没装模块的开发环境照常运行，告警码是 `sqlite_close_race_affected` 和 `json_dumps_race_affected`。

不加载它的只有两类进程：用 `-S` 启动的（沙箱启动器、出网转发器、能力包核验脚本），以及插件自己的虚拟环境。产品代码不在这些进程里打开业务库。

发行运行时只有自由线程 CPython 3.14t 一种，GIL 版 3.14 不再出包。`prepare_runtime.sh` 拒绝编译标志
`Py_GIL_DISABLED` 不为 1 或 `-I` 启动时 GIL 已开启的基座；装完依赖后在 `-I` 下导入生产入口与原生依赖，
任一导入重新打开 GIL 即拒绝并报出模块，须改装对应的 cp314t wheel。`build.py` 默认用包内解释器做同样检查，
不合格以 `RELEASE_FREE_THREADING_REQUIRED` 拒绝出包；`--require-free-threaded` 仅保留为兼容参数，传入与否行为相同。
`release.json` 的 `python_layout` 必须是 `python3.14t`，安装器拒绝安装其它布局的载荷。旧版安装包自带旧安装器，
紧急回滚到旧的 GIL 版不受影响。部署后核对 `gateway_state.json` 与 `/status`：`free_threaded_build=true`、
`gil_enabled=false`；运行中若有扩展重新打开 GIL，启动日志与 `/status` 的 `runtime_manifest` 出现告警
`python_gil_enabled`（只告警，不拒绝启动），须排查并替换对应扩展。

纯 Python 修复且依赖未变时，可从已校验上一版载荷复用 Ubuntu 20.04 同源 runtime/native，前提是该载荷
`release.json` 的 `python_layout` 为 `python3.14t`；GIL 版载荷（`python3.14`）的运行时不得复用，须用 3.14t 基座重新准备。业务必须重新从准确 Git 提交构建 wheel，清理发行副本中的旧业务目录及旧 dist-info 后安装，不沿用旧业务 pyc。重生成清单前删除旧 release.json，防止它被纳入自身文件哈希。最终包继续执行 verify-only、原位置更新/数据字节保留、版本/新模块导入及 TUI smoke；复用运行时不等于跳过新包验证，也不把上一版三系统结果当本次重新验证。

普通 wheel 从构建源码的 Git HEAD 生成 `my-agent-release.json`，安装时随 wheel 更新运行时前缀，
同时保留一份在该 wheel 的分发元数据里。冻结源码导出不含 Git 时，请在构建 wheel 时传入
`MY_AGENT_GIT_SHA`，或通过离线打包器 `build.py --commit` 指定冻结源码的完整提交。
离线打包器核对已知 wheel 提交后重写发行身份，再生成逐文件清单。不具备提交证据时身份保持未知。

相对源码发行，只有三个产品适配点：Landlock 启动器读取真实模块 origin；包工作区识别 `.pyc` 入口；
参数读取方的展示元数据使用同源构建快照。Landlock 启动与断网探测显式传入 `-B`，避免 `-I` 忽略环境变量后向发行运行时写标准库缓存。快照不决定配置权限或运行路由。

校验分两层：源码继续走原 clean-package；有意编译的私有发行按 `release.json` 枚举的文件检查，
禁止 `__pycache__`、额外成员、外链、运行数据和业务 `.py`。不要将本格式的有意字节码误称为源码缓存，
也不要把普通源码包中的 pyc 当作允许项。

验收至少包括：断网首次安装、路径含空格、原位置升级、配置/历史字节不变、坏包不切换、活动进程阻止切换，
Ubuntu 三版 CLI 启动、UTF-8、真实 Gateway + TUI，以及原输入/停止修复回归。未完成项必须留在交接记录。


## 20261014.6 依赖安全与锁图同步

本期22项及全卡取消的发行候选从 `.20261014.5` 改为 `0.3.0-tui-preview.20261014.6`。`.5`已冻结身份只作为被替代的候选证据，不把其源码hash或旧wheel身份标成`.6`；根完成本地严格gate并推送后，重新以准确干净main冻结源码、wheel与各平台清单。

GitHub实际23条开放Dependabot告警中，4条来自uv.lock：urllib3 2.7.0的3条（2 high、1 medium，修复2.8.0），cryptography 49.0.0的1条（high，修复50.0.0）。本次用原uv机制准确锁urllib3 2.8.0、cryptography 50.0.2及原依赖元数据/hash，不手填下载hash、不放宽pyproject范围。旧锁只有70包，其根metadata没有源码早已声明的computer-use/computer-use-observe extras，dev图也缺少后续已有声明。原uv解析补全为301包，只有上述两个既有包升级；其它新增节点是已声明可选/开发依赖的锁图同步，**不是新增默认依赖或把桌面执行器装入发行包**。发行仍选择原默认依赖与scale/secrets，不使用`--all-extras`。

`uv lock --check`必须对最终完整锁通过，不能交仅替换两个stanza却仍与pyproject漂移的半锁。uv0.11.2定点命令为：

```bash
uv lock --upgrade-package 'urllib3==2.8.0' --upgrade-package 'cryptography==50.0.2'
uv lock --check
uv export --locked --no-dev --extra scale --extra secrets --no-emit-project --format requirements.txt --output-file /tmp/my-agent-release-requirements.txt
```

完整锁已用 `uv lock --check` 核验且检查前后hash相同；原发行选择导出63个包要求，不包含computer-control-mcp、pyautogui、pyobjc、pytest或hypothesis。63是跨平台带marker的导出要求数，不是对每个平台实际安装数量或payload大小的断言。

根升级新候选后可运行以下兼容focused（本锁文件切片只做解析/导出检查，不运行服务或大套件）：

```bash
python -m pytest agent_py_agent/tests/test_task_credential_storage.py agent_py_agent/tests/test_feishu_crypto.py agent_py_agent/tests/test_feishu_transport_security.py agent_py_agent/tests/test_feishu_cli_backend.py -q --tb=short
```

本轮不改运行中的旧runtime。Linux准备目录已读到urllib3 2.8.0、cryptography50.0.2；Mac旧基座仍urllib32.7.0，不能仅克隆后`pip --no-deps`安装业务wheel就声称漏洞已修。根负责在新Mac候选和隔离验证venv同步到准确依赖版本，保留原旧实例，然后记录新payload实际METADATA和完整性清单、运行既定focused/字节码/native验收。锁文件更新本身不证明现有环境已升级。

剩余19条告警位于frontend/package-lock.json（14开发范围、5前端运行范围），本次wheel和离线包不包含frontend；它们仍影响前端开发或单独前端部署，等待另一个明确范围的修复，不改npm锁、不冒称全仓无漏洞。所列23条没有CLI Go清单项；这不能替代CLI二进制完整漏洞审查。真实供应商、代理配置和客户端渲染等原未验边界不因锁同步而改变。

建议下一步：根先核隔离验证venv/新Mac候选实际依赖，跑原凭据、加密事件和Feishu运输相关focused，再严格gate并重新冻结`.6`；可并行只读比对平台依赖版本与原发行清单，不自动扩大到前端升级或新专项测试。


## 20261014.7 观察依赖安全追加

最新 open Dependabot 从23条变为40条：前端仍19条（14开发、5前端运行），新增21条为MCP/Pillow。它们属于已声明的观察extra，但退役Mac `.6`实际装有MCP1.13.0/Pillow11.3.0，不能声称未入包；Linux stage未安装这两包。本机原配置保持 `computer_use_enabled=false`、`computer_use_observation_enabled=true`，保留观察能力。

观察extra的darwin/linux准确pins升级为MCP1.28.1（MIT、Python>=3.10）与Pillow12.3.0（MIT-CMU、Python>=3.10），官方元数据为 [MCP PyPI](https://pypi.org/pypi/mcp/1.28.1/json) 与 [Pillow PyPI](https://pypi.org/pypi/pillow/12.3.0/json)。原uv机制重新生成304包完整锁；其中新旧MCP/Pillow按互斥extra分支分别保存，新增PyJWT2.15.1，不用override篡改上游要求。

上游 computer-control-mcp 0.3.13–0.3.16 仍精确要求旧 MCP 1.13.0/Pillow 11.3.0。#172 已移除 `computer-use` extra 和 `tool.uv.conflicts`；锁文件只保留 Pillow 13.0.0 和 MCP 1.30.0，完整执行档待上游放开版本约束后重新验收。默认依赖集合与自动执行开关均不变（核心 Pillow 下限已升至 13.0.0），仍不使用 `--all-extras`；只看档 `computer-use-observe` 的 pins 保持不变，不能沿用本期观察验收结论证明完整执行可用。

隔离验证venv只更新MCP/Pillow和必要PyJWT，并卸除该验证克隆中未启用的旧自动执行器，`pip check`通过；原共享venv、实际旧runtime不动。退役Mac `.6`的实际METADATA没有computer-control-mcp。真实SDK测试经原computer_use_server完成stdio initialize/list_tools（仅observe_window，tools/call=0），替换桌面后端构造避免真实屏幕，合成PixelBuffer经原PNG编码、Pillow解码/重编码通过。SDK构造出现pydantic-settings的lifespan前向引用警告，未导致元数据协议失败，不把这次元数据验证等同真实屏幕/OCR或完整自动执行验收。

Mac ARM/Python3.12离线安装材料放本期artifact `dependency-wheels/observe-security`，`observe-security-manifest.json`逐wheel记录filename/name/version/SHA256，不覆盖urllib3清单。最终候选须离线安装该组并检查实际METADATA及pip check，再做准确新包字节码验收，不能复用旧候选身份或仅用锁证明已安装修复。前端19条和旧自动执行extra告警仍待修，不宣称全仓无漏洞。


构建工具安全基线追加：项目构建后端与dev依赖下限同步为 `setuptools>=83`，uv定点锁83.0.0；发行实际环境的pip需26.2.0、setuptools需83.0.0。pip不是项目运行依赖，不加进pyproject，升级由根在新候选/构建隔离环境执行并记录实际METADATA与wheel SHA；旧runtime与共享venv保持。该基线不改变默认业务依赖、不开启自动执行extra，旧上游执行器和前端仍有未修告警，不声称全仓无漏洞。
