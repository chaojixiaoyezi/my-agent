# /model：用户模型配置

## 解决问题与状态

用户无需改 YAML，即可在 TUI 新增和选择模型，同时设置接口、模型名、地址、密钥和上下文窗口。
菜单与运行配置已实现；R214 真实 TUI 已验证本地 Qwen 短对话和欢迎区随模型选择更新。
本地模型仅做基础验证，不追加大型任务或子代理任务。跨模型 child 的真实 TUI 验收仍未完成，
不能用配置定向测试代替；BUG-146/147 和原底座封板矩阵继续保留。

## 未配置状态

软件不预填模型、协议或 API 地址；dataclass 与发布 YAML 均留空。未配置仍可启动 Gateway、
打开 TUI、查看历史及使用 `/model`，生成或能力探针返回 `MODEL_NOT_CONFIGURED`，不发网络请求，
也不回退到离线模拟或其他模型。`echo` 仅在显式配置时用于离线开发。

模型菜单只列真实保存或显式部署的连接，空部署项不显示。用户保存的新会话偏好、会话独立选择、
子代理继承和显式部署配置保留；这里取消的是软件自带的默认值，不是用户自己的选择。
`gateway_status` 不再返回启动模型；`caller_model` 只表示本次执行快照的请求模型，不能鉴定厂商内部路由。
后台记忆策展同样遵守显式选择：选定配置损坏时保留未配置状态与诊断，不回退到另一个启动模型。

## 约定

- 菜单顶层固定五项（2026-09-30 改版，见下节「菜单结构」）：新增模型、选择模型、管理已有模型、连接测试、默认模型与共享；
  模型接口为 Chat、Messages 或 Responses，登录账号支持 ChatGPT 订阅（浏览器登录，设备码备用）和通用 OAuth 设备码登录，
  见 [账号登录](MODEL_OAUTH.md)。表单有保存、返回，退出不保存草稿。
- 模型记录按 owner 隔离，存于宿主 config/model-profiles/<owner 身份摘要>.json；这是唯一配置源，
  不放入业务 workspace、聊天记录、模型 prompt 或日志。目录 0700，配置原子落盘为 0600。
- 已有显式部署配置仍可选择，不复制密钥给客户端。新增密钥输入掩码显示，读取列表不返回密钥。
- 保存只新增，不覆盖同名记录；使用稳定配置 ID 区分同名、不同接口/地址的模型。选择另行确认。
- 「选择模型 → 对话模型」只改变当前 canonical 会话；同一用户其他 TUI/IM 会话不受影响。
  「默认模型与共享 → 我的新会话默认模型」只初始化未来新会话；显式切当前会话模型在当前响应和已开始工具结束后、下一请求装配前采用，已有 child 保持自己的选择。
  会话固定编号及恢复语义见 [会话模型选择](SESSION_MODEL_SELECTION.md)。
- `model_execution` 分开显示 selected、bound、pending、实际 last_request；保存不等于请求发出。
  待采用阶段只读原活动投影的 thinking/responding/tool/compacting 等字段，缺失保持未知。
  provider 未报告的缓存计数为 null；绑定时间是 Unix，调用时钟是 monotonic，不能混减。
  定时 fixed 模型不等待原会话选模，inherit 读取来源会话；实际调用仍归执行线程。
- 聊天文字形式 `/model`、`/model <编号>`、`/model default <编号>` 供 IM 与 TUI 使用（TUI 单独 `/model` 仍开菜单）：
  经 Gateway 控制面按已认证 scope 解析 owner/会话，与菜单共用同一轻量宿主和 `execute_model_profile_operation` 写入口；
  只做查看、会话选择和新会话默认，编号取同一次列表的可选行，不按模型名模糊匹配；不新增、不收发密钥、不显示接口地址。
- 管理员可逐个显式发布或撤销共享模型；私有配置不会自动共享。共享目录只保存引用，
  普通用户调用由 Gateway 解析管理员原私有配置，不复制或返回密钥。见 [共享模型目录](SHARED_MODEL_CATALOG.md)。
- 上下文窗口是用户显式配置的总容量（tokens），不是输出长度；用于真实压力/Compact 计算。
  切模型保留 canonical 历史，但不同供应商的缓存不保证复用，较小窗口按原 Compact 流程处理。
- 打开、保存、选择菜单不向 provider 发探针或 LLM 请求；格式校验不冒充连接成功。
  Gateway 只解析可信owner并访问canonical配置，不构建冷owner Agent/工具/Memory服务。
- 选中快照须继承到HTTP保护线程；线程内外的config/backend/prompts一致，不能只切换父线程展示。
  真实切换验收同时核对provider侧请求；日志里的调用前标签与TUI窗口不能单独作为模型证据。
- 模型名、后端、地址、密钥、窗口与输出上限采用同一显式选择优先级；旧 task/run 配置不能拆开覆盖。
  无关运行配置叠加必须保留宿主 profile ID，孙代理创建/重启继续引用同一配置，不能默默恢复部署默认。

## 菜单结构（2026-09-30 改版，已实现）

用户反馈原菜单九项、每项下面又一堆，容易绕晕。改为顶层五项，每项最多再一层：

| 顶层 | 下一层 | 说明 |
| --- | --- | --- |
| 新增模型 | 五类：OpenAI Chat、Anthropic、OpenAI Responses、登录账号、Jev 决策 | 见下 |
| 选择模型 | 对话模型（本会话）/ 决策模型（开关与绑定）/ 向量模型（语义记忆，全局，管理员） | 决策模型进原决策设置，不切换对话模型；向量模型见下方“向量模型（语义记忆）” |
| 管理已有模型 | 选一个连接或登录账号 → 编辑/删除其下模型、从这个连接再勾选添加、改地址/密钥/请求头、删除；账号另有登录/退出 | 连接和账号在同一个列表 |
| 连接测试 | 选模型 | 对话模型发短问候；决策模型转限时决策测试 |
| 默认模型与共享 | 我的新会话默认、共享给其他用户（管理员）、其他用户的初始模型（管理员） | 初始模型见 [共享模型目录](SHARED_MODEL_CATALOG.md) |

- **新增模型**：填接口地址和密钥（请求头 JSON、会话头名称在「高级」；「OpenCode Go 模板」一键填公开地址和会话头名称）→
  「拉取模型列表」经 `discover` 带未保存的 `connection` 读一次目录（不落盘，报错按这个连接的密钥脱敏）→ 勾选（可多选；
  目录没写上下文的模型用勾选框里填的统一值，不按模型名猜）→ `add_models` 一次保存。非空目录的勾选框末尾可选“手动填写模型名”，允许只手填或和已勾选模型一起保存；列表为空或读取失败仍直接进入原手动表单。
  该入口只由「新增模型」调用时显式启用；订阅账号与已有连接的共享勾选器未传回调，行为不变。非空目录补填的表单说明列表缺型号，不误报目录获取失败；空列表/失败继续显示原失败说明。
  在非空目录里先勾模型、再打开手动表单后按 Esc 或“返回修改”，只取消手动补填，已勾模型仍会沿同一 `add_models` 请求保存。
  OpenAI Chat 在填连接前多一步「用途」选择：`agentic`（对话，默认）或 `embedding`；默认项保持原流程的 payload 与存储语义，Embedding 把结构化 `capability` 随 `add_models` 一起送入同一配置服务。
  `model_connections.add_connection_models` 将这个用途同时写入模型档案和服务商能力，保存仍走 `execute_model_profile_operation` 的锁内原子入口；服务商复用时合并能力，取消不写。其它接口类型及登录账号流程不展示此选项。
  登录账号直接走登录流程，ChatGPT 订阅不再让用户填编号和地址，登录成功后同一个勾选框。
- **`add_models`**（`agent/settings/model_connections.py`）：锁内一次落盘，全成或全不写，一次最多 200 个。来源二选一：
  `connection`（地址、密钥、自定义头、会话头四项逐字相同的 API Key 服务商直接复用，不再逐模型复制凭据；否则新建
  `provider-<uuid4>`，展示名缺省取地址主机名）或 `provider_id` + `model_backend`（已有服务商/登录账号）。同一服务商下同名
  同接口的模型跳过，回执 `added_models` 只列实际新增的；模型编号由客户端生成，重试幂等；编号被占且内容不同明确报错。
  默认用途由接口推出：决策接口配 decision，其余配 agentic；TUI 可显式传 `capability=embedding`，模型档案与服务商能力同次保存为 embedding。
- **模型表单**：常用的名称、上下文、启用在表单上，接口类型、用途、温度、top_p、排队预算、用途标签、输入模态、思考控制、
  结构化输出进「高级」页（控件一次建好，不打开高级也整组提交原值）；原记录已有接口类型时不再先弹接口选择。
  连接表单同样把会话头、自定义头、清空选项和用途放进「高级」。
- 删掉的旧入口：「新增模型（快捷）」「新增服务商」「管理服务商」「登录认证」「决策模型设置」「管理员共享模型」，
  以及决策设置里的「管理服务商 / 新增服务商」。决策设置里的「主动测试决策连接」保留。
- 弹窗按钮宽度按文字显示宽度加宽（原固定 12 列会截断「拉取模型列表」这类长按钮）。
- 管理员的列表里自己共享出去的模型还有一行 `shared:` 别名；「管理已有模型」的计数和可编辑列表只算原记录，别名不能编辑。
- 「管理已有模型」列表最后一行是"删除模型（勾选一个或多个）"：只列自己的原记录，确认一次后逐个走 `delete_model`；新会话默认模型
  由宿主拒绝删除，单个失败不影响其它并在结果里说明原因（09-30 用户要求加删除入口）。
- 模型编辑「高级」页新增"服务商支持的思考档位"（`reasoning_levels`），Responses 接口据此把 /effort 档位对应到服务商真实取值，
  见 [智能程度](REASONING_EFFORT.md) 第 3 节。
- 连接测试不列「默认」行：部署配置没有已保存连接可测（原来选了只会报错）；管理员初始模型另有 `shared:` 行可测。
- 目录不给上下文时（如 OpenCode Go），勾选框多一栏统一上下文（默认 128000），不按模型名猜，之后可逐个改。
- 回归：`test_tui_model_add.py`、`test_tui_manage_models.py`、`test_model_connections.py`、`test_tui_model_menu.py`、
  `test_tui_pick_models_keys.py`、`test_tui_decision_menu.py`。

## 代理自助管理（`manage_models` 工具）

- 用户不必自己进 `/model` 填表：主会话代理可用 `manage_models` 工具执行同一套结构化操作——`list`、`add`（服务商+模型一步保存）、
  `save_provider`/`save_model`（新建或 `editing=true` 编辑）、`select`（只改当前 canonical 会话）、`set_default`（只改新会话默认）、
  `delete_model`/`delete_provider`、`probe`、`discover`（可带未保存的 `connection`），以及 09-30 起的 `add_models`（按连接或已有服务商
  一次加多个模型）、`set_shared`、`set_initial`（后两项只有管理员能用，由宿主校验）。唯一写入口仍是 `execute_model_profile_operation`，菜单与工具共用同一份
  owner 目录、同一把文件锁和同一套校验；新建时 profile_id 由工具生成 UUID，模型不自造编号。
- 权限按结构化 effect 裁决：`list/probe/discover` 只读；`delete_provider` 为 dangerous，经统一危险动作审批门（密钥不可恢复）；
  其余为 mutating，由当前 owner 的审批模式决定是否逐次确认。不解析用户自然语言判定授权。
- 会话身份只读当前回合的结构化 `conversation_thread_id`；没有会话的上下文调用 `select` 返回 `MODEL_PROFILE_NO_THREAD`，
  要求改用 `set_default`。子代理运行里该工具不可用，子代理仍只能继承或按 `create_subagents.model` 指定模型。
- 密钥边界：用户把密钥告诉代理时，它会经过一次模型上下文和工具参数；工具回执只含 `has_key`，工具账本归档按字段名脱敏 `api_key`，
  错误文案不回显参数值。校验失败（`MODEL_PROFILE_INVALID`）都发生在落盘前，标记 `not_started`；探针失败是服务商侧事实，
  以 `MODEL_PROBE_FAILED`/`MODEL_DISCOVER_FAILED` 返回，不冒充配置错误。
- 开关：主配置 `enable_model_profile_tool`（默认开启）；关闭后不注册该工具，仍可用 `/model` 手动维护。
  回归：`test_model_profile_tool.py`。

## 向量模型（语义记忆，2026-10-02，已实现，待集成）

- 唯一入口 `agent/settings/embedding_selection.py`。`embedding_model_profile` 与 `memory_semantic_recall` 是全局配置（owner 作用域
  agent 只换 owner 三字段、其余原样继承 Gateway 配置），所以只有身份完整的本机管理员（local/main）能改，普通 owner 一律
  `PARAMETER_BOUNDARY`、不写文件。
- 入口：TUI「选择模型 → 向量模型」（本人目录里用途为 embedding 的档案 + 「关闭」，本地与 Gateway 同走 `embedding_list/select/off`）；
  IM `/model vector`、`/model vector <编号|档案编号>`、`/model vector off|关闭`（TUI 键入同一命令时原样保留 vector 子命令）。
- 写入：参数中心 `set_parameter`，包在 `user_settings_write_scope` 里（与管理员 `/settings` 同一边界授权，只写这两项），每项记一笔账。
  选中先写档案再开召回；关闭先关召回再清档案（显式写 `""`/`false`），任一步失败都停在不外发记忆的一侧。保存后重启 Gateway 才生效
  （嵌入客户端在组合根构建），列表同时给出保存值、运行值和 `restart_pending`。`tool_vector_search_enabled` 不跟着变。
- my-agent 自配（`manage_models` 的 `set_embedding` / `disable_embedding`，用户 10-02 拍板）：本机管理员 + 目标在本人目录里（共享引用、
  外部编号按 `TOOL_PERMISSION_DENIED`）+ 嵌入用途可用 + 端点主机（scheme+主机+端口，去掉账号口令、补齐默认端口）与默认对话模型相同
  → 直接写；主机不同或默认对话模型解析不出 → 不写，回 `needs_user_choice` / `EMBEDDING_HOST_DIFFERS`（恢复动作 request_user_input），
  请用户在菜单里自己选。参数中心写入失败按 `TOOL_EXECUTION_FAILED`、原码进 `reported_error_code`，副作用未知交给对账。
- be 复审两条必须修（2026-10-02）：
  - “默认对话模型”只认组合根启动时记下的快照（`core._wire_memory_authorities` → `remember_startup_chat_host`，写在
    `agent.embedding_chat_host_snapshot`），同一次运行里先 `set_default` 换别家、再 `set_embedding`、再换回来，第二步就被拦；没有快照按需要用户选。
  - manage_models 的目录写入都在 `model_profile_write_check(catalog_write_check(agent))` 里做：`execute_model_profile_operation` 在同一把
    目录锁里、落盘前比较写前写后快照；当前向量档案（保存值、运行值都算）解析出的端点主机只要变了（改地址、挪服务商、删掉、从无到有）
    就不落盘，回 `needs_user_choice` / `EMBEDDING_HOST_DIFFERS`。TUI/IM 里管理员亲手改不进这个检查。
- `list` 回执附带 `semantic_memory`（只给本机管理员，`embedding_selection.semantic_memory_view`）：运行值、保存值、`restart_pending`、
  可选嵌入档案（编号+模型名）和按这些事实选出的下一步提示。工具说明写明“用户要求开/关语义记忆就是授权，直接调用”，只有回执
  `needs_user_choice` 才请用户去菜单。由来：真实核对第 1 次（f95a38b40，变基后 214465417）模型只 list 不设，加视图后第 2 次（8eb9f8771，变基后 5236901ea）一次设好。
- 后续项：普通用户各自开语义记忆（需要 owner 级配置与各自的嵌入档案），见 DESIGN_LEDGER 同名条目。
- 回归：`test_embedding_selection.py`、`test_embedding_model_profile.py`、`test_semantic_memory_storage.py`。

## 子代理单独指定模型

- `create_subagents` v2 在每个 `items[]` 中填写 `model` 和 `effort`。`model` 可用本 owner 有权使用的模型精确名称或配置编号；省略、空字符串或 JSON `null` 都继承直接父级派工时的模型配置。
- v1 旧协议接受顶层批次默认值。单项模型省略、为空字符串或为 JSON `null` 时，先使用批次模型；批次模型也为空时才继承父级。单项省略 `effort` 时采用批次 `effort`。
- **权限（09-30 用户要求）**：管理员（local/main）可点名自己目录里的任意模型；普通用户只能点名自己添加的模型——
  管理员共享的引用（`shared:`）和按名匹配共享模型都拒绝，并提示省略 model 继承当前会话（父级会话本来就能用，含管理员指定的初始模型）。
  普通用户可以通过 `manage_models`（在聊天里让代理添加）或 TUI 添加自己的模型。
- 用户可正常说“你继续用模型 A，把这部分交给用模型 B 的子代理”。由模型填写结构化工具参数，
  运行时不扫描用户正文来猜模型，也不把这句话变成自动派工命令。
- 父会话显式选模后，普通派工和自动推荐都只可使用其原档案。需要子代理使用其他档案时，在 `/model` 的决策设置中把已启用的生成模型编号加入「子代理执行模型候选」(`points.subagent_model.candidate_profile_ids`)。长期和会话层的非空范围取交集，递归派工继承上级约束。模型使用 `user_config` 只能保留或收紧已有授权，新授权或移除限制由用户在决策设置中完成。空列表只恢复本层默认；保持未选定且无范围限制的父会话仍可指定本 owner 有权使用的档案。
- 明确指定且获准的子档案在新线程上记作 `explicit`；未指定记作 `inherited`。用户后续修改父选型或重开已有子运行时，已物化子线程保留自身记录。
- 子代理引用独立配置，不改变主代理已选模型；孙代理默认继承该 child，恢复继续读取原配置编号。
  不存在、重名未消歧或跨 owner 的配置在整批创建前报错，不静默改用模型 A。
- 端点和密钥先在 `/model` 私密保存，不通过派工参数、聊天或公开回执传递。

## 采样参数

- `temperature` 在 Chat、Messages、Responses 中含义一致，默认留空：留空不发送，由提供方选择默认采样，
  避免兼容模型被隐式压到某个软件温度；填数字才发送（2026-09-27 起 `model_temperature_explicit` 已并入，不再需要第二个开关）。
  `/model` 填写的单模型温度优先，填 0 也算显式值；没填时沿用部署的 `temperature`。
  显式摘要请求自己的温度覆盖仍保留；不删除用户保存的温度，不改变已冻结工作片。
  这是修复跨接口配置语义不一致，不承诺采样调整能消除模型退化、循环或任务质量问题。

- 模型编辑可填写 `model_queue_wait_seconds`（额外排队预算，0 至 86400 秒），留空继承部署值，默认 0。
  只加到动态首事件预算，适合单槽推理服务器排队；不延长流静默或取消响应，不是承诺上游一定成功。
  该配置不能修复 schema 编译错误或输出长度耗尽；不得因此无界重试或替换模型。

- 模型编辑的“思考控制”存为可选字段 `reasoning_control`（auto/effort/budget/chat_template/none；chat_template 只支持开/关，发 `chat_template_kwargs.enable_thinking`，用于 vLLM/SGLang 上的 Qwen3 等），决定 `/effort` 与子代理 `effort`的档位怎样发送；只有显式声明且不是 auto 才写键。auto 只对实测确认的 DeepSeek 官方接口给默认，其余不发参数，详见 [智能程度](REASONING_EFFORT.md)。智能程度检测确认支持时也会把这个字段写成 effort（记账、可 `/effort revert` 撤销，见该文第 8 节）。
- 模型编辑的“结构化输出”存为可选字段 `structured_output`（auto/native/json_object），决定记忆整理、自动总结 Skill 等后台结构化调用用哪种输出格式；只有显式声明且不是 auto 才写键。native 用接口自带的严格方式（OpenAI 兼容发 `json_schema`，Anthropic 兼容用强制工具信封）；json_object 只适用于 OpenAI 兼容接口，发 JSON 对象模式并把 schema 写进提示，结果由程序严格校验。auto 只对实测确认不接受 `json_schema` 的 DeepSeek 官方 OpenAI 兼容接口改用 json_object，其余用 native。

- `top_p` 是可选核采样概率，YAML 默认 `null`；`/model` 每模型可填写 0 至 1 的有限数值。
  模型表单留空表示继承部署值；部署同样留空时由适配器决定是否发送。布尔/NaN/无穷大/越界值无效。
- 普通 Chat、Responses、Anthropic 未配置时不新增 top_p；显式填写时透传，供应商支持性由其协议决定。
- 仅 HTTPS 默认端口的 `api.deepseek.com`（空路径或 `/v1`）、`工具运行时.ai`（`/zen/v1` 或 `/zen/go/v1`）
  且精确 V4 Flash/0731 型号采用 0.95 默认。不通过子域、端口、任意私有路径或模型名含 deepseek 猜方言。
- 已知 Flash 思考模式遵守 0.95 下限；显式更小值保留在配置、出站按下限提升，显式非思考请求使用 1。
  已知 Flash 的非显式部署温度不发送，显式温度保留；其思考模式上游可能按协议忽略温度。
- top_p 与模型/连接整组进入工作片快照及 backend 缓存键；编辑不会热改进行中工作片，后续工作片读取新值。
  main/child/Compact 共用后端，不修改会话、重试或历史。该改动不证明旧 400 或复读已修复。
- 对照在线最新 工具运行时 transform.ts
  的 `topP/temperature`，以及 [DeepSeek 思考参数](https://api-docs.deepseek.com/guides/thinking_mode/)。
  本地 工具运行时 检出较旧，未用它代替在线最新版的采样规则；公开源码也不能证明线上部署具体路由版本。

## 对照

- 终端交互 src/commands/model/model.tsx：菜单选择与取消独立，配置命令不成为模型聊天请求。
- 会话运行时 会话运行时-rs/core/src/config/edit.rs：结构化模型配置编辑、明确选择、原子写入。
- 会话运行时 会话运行时-rs/config/src/config_layer_source.rs 与 core/src/config/config_loader_tests.rs：按真实配置层保留来源和优先级；
  本项目在既有来源记录保留宿主 profile ID，不另建一份模型身份。
- 本项目复用 owner scope、现有两种后端、前台/后台工作片和子代理配置继承，不另造模型执行链。

## 验证要求

定向验证无效 URL/窗口、密钥脱敏、原子写入、跨 owner、两窗口并发选择、作用域清理及 child 继承。
随后在单 Gateway 的真实 TUI 中走新增/取消/Auth/选择/重开，再用 MiniMax-M2.7 执行普通任务，
检查模型账本与真实 context，不能仅凭菜单显示“保存成功”宣布通过。
