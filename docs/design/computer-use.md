# Computer Use 开源执行器接入

## 怎么装（管理员）

Computer Use 是可选能力，headless Gateway 默认不装。按你要用的部分选一个 extra：

- **只做屏幕观察**（看窗口、截图、读控件树、跑 OCR）：装 `computer-use-observe`。
  ```bash
  pip install -e ".[computer-use-observe]"
  ```
  它按平台只钉观察链路真正用到的 Python 库（macOS：pyobjc 的 Quartz / ScreenCaptureKit / ApplicationServices / Vision、mss、pillow；Linux：python-xlib、mss、pillow），
  版本见 `pyproject.toml`。**它不带自动执行的点击**，也不需要上游执行器。
  Linux X11 的离线 OCR 需要宿主提供 Tesseract。Debian/Ubuntu 安装 `tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim tesseract-ocr-chi-tra`。截图仅经标准输入交给引擎。
- **完整执行档**（上游那 16 个鼠标、键盘、拖拽工具）自 #172 起不随包提供。
  上游 0.3.13–0.3.16 仍钉死 Pillow 11.3.0 和 MCP 1.13.0，与底座 `pillow>=13.0.0` 冲突，不能在同一环境中安装。
  原执行器标识与延迟导入保持不变，但不再提供 `computer-use` extra，也不在锁文件中保留上游执行器。
  待上游放开版本约束后重新评估；不要把独立安装上游执行器视为当前底座的受支持安装方式。
  **只看档 `computer-use-observe` 不受影响**，执行开关保持默认关闭。

装完还要在系统里给权限，否则 macOS 上的截图和点击会被系统悄悄丢掉：

1. **屏幕录制**：系统设置 → 隐私与安全性 → 屏幕录制，把**启动 Gateway 的那个终端程序**（Terminal / iTerm，或你用的启动器）打勾。
   没授权时 `observe_window` 返回 `screen_recording_not_permitted`，适配器不会弹授权窗。
2. **辅助功能**：系统设置 → 隐私与安全性 → 辅助功能，同样把**启动 Gateway 的那个终端程序**打勾。读 macOS 控件树（`ui_tree`）和点击
   `click_candidate` / `type_into_candidate` 都靠它；没授权时 `click_candidate` 返回 `accessibility_not_permitted`，观察照常成功、只是结果里带 `ui_tree{status, reason}`。

权限是给进程的，所以认的是**拉起 Gateway 的那个程序**，不是 my-agent 自己；换终端或换启动方式后要重新授权。

## J16 观察候选状态（2026-10-02：设计已记录，实施阻塞）

固定 `computer-control-mcp==0.3.13` 公开工具尚不具备稳定窗口 ID、截图代次和坐标变换的结构化输出；OCR 返回 tuple 文本，
按窗采样还会激活/恢复窗口。不能把原工具改成只读或把文字外框猜成全局点击坐标来接 `action_candidate`。
本轮仅记录[接入设计、固定 wheel 证据及恢复条件](PLUGIN_OBSERVATION_CANDIDATES.md#7-j16computer-use--ocr-接入设计与上游合同阻塞2026-10-02)，
不修改上游、不绕公开 MCP 组合边界。现有 computer_use 开关、effect 与执行行为保持；OCR 观察候选尚未接通。
`image-text` 没有动作工具，保持原图片 OCR 数据工具。新增链路的假 MCP 功能/变异、真实桌面及真实模型均未验证。

**2026-10-02 更新**：用户放宽边界为“别等上游”。新设计 [J16_SCREEN_OBSERVATION](J16_SCREEN_OBSERVATION.md) 已由 3a 确认：
- 在本适配器里新增 `observe_window`、`click_candidate`，以及随片 G 注册的 `type_into_candidate`；
- 只用操作系统和库的公开接口，不新增依赖；
- 可用条件和本节的 Computer Use 完全相同（结构化 local/main + Full Access + `computer_use_enabled`），另加新开关 `computer_use_observation_enabled`。

上游原有工具保持不变。

**片 B 实施（2026-10-02，Linux X11）**：
- 主配置 `computer_use_observation_enabled`（默认 false，管理员边界）为 true 且 Computer Use 已装配时，`computer_use_profile.with_computer_use_observation`
  给该服务加环境标记 `MY_AGENT_COMPUTER_USE_OBSERVATION=1`，并并入两行声明：`observe_window`（`read_only`，审批 `always`，
  `observation{window, 64}`）与 `click_candidate`（`dangerous`，`observation_ref{window, candidate_id}`）。开关关着目录字节不变；开关不能绕过属主范围。
- 适配器 `computer_use_server.py` 改成单一运行路径：底层 `mcp.server.lowlevel.Server` 收发 stdio，`tools/list` 与普通 `tools/call`
  绑 FastMCP 的公开协程；只有观察两个工具由 `computer_use_observation_tools` 的接管层处理（读 `_meta` 的宿主观察上下文、自己编码
  `isError` + `structuredContent`），因为固定的 MCP 1.13 不能把 `CallToolResult` 原样返回。不碰 FastMCP 私有属性。
- 观察核心 `screen_observation.py`（来源无关）+ `screen_observation_store.py`（实例登记、每窗 4 代快照）+ `screen_region_digest.py`
  （区域像素摘要）+ `computer_use_x11.py`（python-xlib / mss / Tesseract / pyautogui 的公开接口）。动作前五项复核与已知限制见设计稿 3.2 节。
- `type_into_candidate` 随片 G。
- 片 C：观察处理器把采样 + OCR 放到工作线程并加锁，宿主 `/stop` 的取消通知能被底层 Server 处理：宿主马上拿到 `CANCELLED`（车道用例 0.16 s），被丢弃的 OCR 在线程里跑完，取消后的下一次观察要排在它之后；不被堵的是取消通知和其他工具。已取消的调用拿到锁后不碰观察核心，点击在复核完、真正点之前再看一次取消标记，不会多点一下。
  Linux 车道的桌面层镜像定义 `Dockerfile.desktop` 与运行脚本 `xvfb_lane.sh` 在证据目录 harness/（正式位置由 3a 定），只在显式指定时构建；
  集成用例 `test_computer_use_xvfb_lane.py` / `test_computer_use_xvfb_cases.py` 只在 `MY_AGENT_XVFB_LANE=1` 时跑。闪动光标误判率 0.15–0.20（20 次循环），只记录不调容差。
- 片 D：`action_candidate` 决策材料带几何派生的归一化粗位置；能力开关 `action_candidate_auto_execute_enabled`（默认关，管理员边界）打开且决策模式为 apply 时，
  宿主可按 Jev 的选择以 `actor=decision` 自动调用一次只凭候选编号的动作（这里就是 `click_candidate`），走和模型调用完全一样的审批、两层复核、归档；
  `type_into_candidate` 这类要文字的动作永远不自动执行。规则与账目见设计稿第 7 节“片 D 实施定稿”。

**只看档怎么打开、什么时候生效（obsset，2026-10-04）**：
- **谁能改**：`computer_use_observation_enabled` 在 `parameter_registry._BOUNDARY_NAMES` 里（登记表 `writable=False`、默认 `false`），
  所以模型改不了；它同时进了 `settings/user_config_capability.USER_SETTINGS_BOUNDARY_KEYS`，已认证管理员的 `/settings` 写作用域可以开、可以关
  （`parameter_changes._writable_spec` 的 `user_allowed` 分支：`_USER_SETTINGS_WRITE` 作用域 + 键在白名单）。上线清单与验收手册 A4 的“用 /settings 设”就指这条。
  **正式档 `computer_use_enabled` 刻意不在白名单**：它会交出上游的鼠标、键盘、截图全套执行面，继续只能手改配置文件（`/settings set computer_use_enabled true` 仍返回 `PARAMETER_BOUNDARY`）。
  模型来源的 `set` / `reset` / `revert` 三条路径即使键在白名单里也一律按边界拒绝，由 `_USER_SETTINGS_WRITE` 上下文变量区分调用方。
- **写在哪**：这个键的来源是 `agent`（不是 capability），写入目标是用户配置文件（`WritePaths.user_path`，即 `MY_AGENT_CONFIG` 指向的那份），不是 owner 的 `config/capability_config.yaml`；文件不存在时以 0600 新建。
- **什么时候生效**：`restart_gateway`。读点在 `core.py:_build_tool_registry`（`observation_enabled = config.computer_use_observation_enabled`，随后交给 `with_computer_use_observation` 决定是否并入观察工具），
  调用点在同一模块 `SimpleAgent.__init__`（`self.tools = _build_tool_registry(self, config)`）——**每建一个 agent 都会重新装配一次**，但 `config` 是进程启动时加载的那份 `AgentConfig`，
  写盘不会热加载进正在跑的 Gateway 进程。所以：改完发 `/restart`（或让 my-agent 安全重启 Gateway）后新进程才按新值装配；不重启时当前进程仍按启动值走。
  这个时机不用新加机制——回执里已经带结构化说明：`parameter_changes.set_parameter` 返回的 `effect_when="restart_gateway"`、`effect_text` 里就有“保存后需要重启 Gateway 才生效……发 /restart”，
  `/settings show` 也会在用户配置值与运行值不同时标注“已改成 X，发 /restart 后生效”。
- **入口只有一个**：TUI 与飞书等 IM 的 `/settings` 都走 Gateway 控制通道的同一个入口——TUI 侧 `cli/chat_parts/control_runtime.py` 把 `/settings …` 原样发到 Gateway，
  宿主侧 `gateway_parts/control_service.py` 调 `gateway_parts/settings_control_service.execute_settings_control`，身份授权（完整可信身份 + 本机 local/main）与写作用域都在那里判定，行为一致。
  用例：`agent_py_agent/tests/test_computer_use_observe_only.py` 的 `test_observe_only_key_is_boundary_but_full_tier_is_not_in_the_whitelist`、
  `test_observe_only_switch_is_admin_settings_writable`、`test_model_writes_are_refused_and_full_tier_stays_boundary`。

**待观察项（片 D 记，片 F 真实验收时复核）**：
- 闪动光标误判过期：片 C 三次 20 轮“观察 → 点击”分别 3 / 20、4 / 20、8 / 20（0.15 / 0.20 / 0.40），方差不小，正式桌面层镜像那次最高。按 ae 定的只记录，
  暂不调区域摘要容差（`DIGEST_*` 常数）；片 F 真实验收再跑三次，若仍有 ≥ 0.4 的轮次，再议把输入框光标所在格排除或放宽容差。
- 自动执行碰到适配器复核拒绝（`OBSERVATION_STALE`，含光标误判）时只记账不重试：光标误判率直接决定自动点击的“白跑”比例，真实验收要把这个比例记进证据。

**片 F 真实验收（2026-10-02，Linux 车道容器，M3 + 真 Jev）**：四档各一次 prompt 全部跑通（第二轮），M3 15 次调用、Jev 6 次，复核拒绝 0 次（输入框没被聚焦，光标误判没出现）；
auto 档宿主以 actor=decision 自动点击、审批与两本账都带 decision_ref。发现模型按提示重新观察后，Jev 对新观察又选同一按钮，宿主按观察编号幂等再点一次（重复提交）；
已按 ae 裁定收紧为“同一 run 最多自动执行一次”（`AUTO_EXECUTIONS_PER_RUN_MAX_COUNT = 1`，跳过记 `run_limit_reached`），见 J16 设计稿第 7 节。另外 `observe_window` 的 `window` 参数只接受上一次观察的别名或留空，第一轮 prompt 写了窗口标题，模型把标题传进去
连续 not_found，这是 prompt 写法问题，两轮证据都在 `~/.my-agent/decision-evidence/j16-slice-f-<sha>/`。`/plugins list` 末尾现在有 MCP 服务段（运行/发布状态与工具数）。
按 3a/ae 的要求，`window` 参数现在也接受与展示标题完全相同的唯一匹配（多个同名报 `window_ambiguous`，绝不模糊），`window_not_found` / `window_ambiguous` 都带可见窗口清单
`windows: [{alias, title}]`（最多 16 条，标题清洗并截到 64 字）；规则见 J16 设计稿第 3 节。

**片 E 实施（2026-10-02，macOS）**：
- 后端按平台选：`tooling/computer_use_backends.select_backend()`，darwin → `computer_use_macos.MacBackend`，其余 → `X11Backend`；
  `computer_use_server._screen_observer()` 只调它。OCR 两个后端共用 `tooling/screen_ocr.RapidOcrReader`。
- macOS 后端只用 pyobjc（Quartz、ScreenCaptureKit，由 pywinctl 带入，按需导入）、mss、pyautogui 的公开接口：列窗口
  `CGWindowListCopyWindowInfo`、遮挡 `kCGWindowListOptionOnScreenAboveWindow`、截图 ScreenCaptureKit 单窗口（macOS 14+），
  拿不到退回 mss 区域截图并在结果顶层带 `capture_fallback{reason}`。
- 需要在“系统设置 → 隐私与安全性 → 屏幕录制”里允许运行适配器的程序；没授权时 `observe_window` 返回 `screen_recording_not_permitted`，
  适配器不会弹授权窗。点击还要“辅助功能”权限：`click_candidate` 在复核之前先查（`AXIsProcessTrusted`，只查不弹窗），
  没授权返回 `accessibility_not_permitted`，不会出现系统丢掉点击、工具却报已点击的情况。
- 截图返回值统一为 `ScreenCapture(buffer, kind, fallback_reason)`；`frame.capture` 由后端如实报（X11 是 `screen_region`），
  `frame.scale` 取截图自己的像素/点比。细节与已知限制见设计稿 3.2 第 5 条。
- 测试全程不碰真实屏幕：假 Quartz / 假 ScreenCaptureKit 单测，conftest 会话级防线让 macOS 与 X11 两个真实库入口一被调用就失败
  （X11 的只在 Linux 车道容器里放行）；真机只读核对另行安排。

**片 G 实施（2026-10-02，macOS 无障碍候选 + 输入）**：
- `observe_window` 在 macOS 上除了 OCR 文字，还读窗口的无障碍（AX）控件树，给出按钮、输入框这类控件候选：role 是系统角色
  （如 `AXButton`、`AXTextField`），key 是 `ax:<n>`；OCR 文字落在控件里就并进控件，剩下的是 `ocr:<n>`。读 AX 需要
  “系统设置 → 隐私与安全性 → 辅助功能”授权；没授权、读不到或读到上限时观察照常成功，只是结果顶层带 `ui_tree{status, reason}`。
- 新工具 `type_into_candidate(text, candidate_id, clear_existing)`（`dangerous`）：只接受观察时带输入动作的控件（可编辑、不是密码框）。
  先点一下让控件拿到焦点，确认有焦点才输入；`clear_existing=true` 用 AX 全选原有内容再由键盘输入替换（text 为空就是清空）。
  文字最多 500 字，不能有换行、Tab 等控制字符。点击之后才失败时，错误里带 `clicked: true`（已点击、未输入）。
- 只在后端能给控件候选时注册（macOS 有，Linux X11 没有）；`text` 必填，所以不会被决策点的自动执行选中，自动执行仍只点击。
- 控件的值（`AXValue`）不进结果、快照、日志，密码框连读都不读；输入后也不读回核对，内容是否真的进去要靠下一次观察。
- 动作前复核：控件候选不比像素（输入框光标会闪），改比角色、可用、外框、名称、可编辑这些结构化事实，变了就 `stale`、不点。
  细节、上限常数与已知限制见设计稿第 6 节“片 G 实施定稿”。

## 解决问题

my-agent 需要操作终端之外的系统界面：查看窗口、读取屏幕文字、点击、键入、按键和等待状态变化。但鼠标、
键盘、截图、OCR、跨平台窗口 API 都是成熟基础设施，底座不应再造一套难以维护且难以审计的实现。

本设计把 my-agent 保持为控制面：模型选择工具，Tool Gateway 负责身份、审批、取消、超时、幂等和审计；真正
的桌面动作交给独立开源 MCP 执行器。

## 对照与选型

| 候选 | 许可证/发布 | 结论 |
|---|---|---|
| 会话运行时 Computer Use plugin | 独立 `computer-use@openai-bundled` / `@oai/sky` 执行器 | 证明“执行器独立、Agent 只做控制面”方向；不是本项目可直接发布的公共 Python 依赖 |
| 终端交互 | 使用外部 Ant Computer Use 包 | 公开快照没有可独立审计和打包的完整执行器，不选 |
| Agent-S | Apache-2.0，完整 GUI Agent | 约一整套智能体且以模型生成 PyAutoGUI 代码执行，过重且与 my-agent 控制面重复 |
| UI-TARS Desktop | Apache-2.0，Electron/VLM 完整桌面应用 | 适合独立桌面产品，不适合 Python Gateway 的轻薄执行器 |
| OpenACI / open-computer-use | Apache/MIT 声明，实验或缺独立许可证/稳定发布 | 发布与失败语义不够稳，不作为底座依赖 |
| zavora-ai/computer-use-mcp | MIT，Node/Rust MCP | 工具完整，但 Linux 的 AT-SPI2 无障碍树明确尚未实现，文本模型只能收到不可读图片；同时引入第二套 Node+Rust 运行时，当前不选 |
| `computer-control-mcp` | MIT，PyPI `0.3.13`，Python MCP | 选用；提供窗口、截图、OCR、鼠标和键盘，能直接走现有 stdio MCP |

审计基线：`computer-control-mcp` commit `e74cbb14b16ba616f0dc251a39c9f7732fca8a25`，PyPI 版本
`0.3.13`。本项目不复制其源文件，只在 `pyproject.toml` 的 `computer-use` extra 固定版本。
适配入口通过 MCP 公开注册接口组合上游工具，仅补滚轮与可靠文本输入；不改 SDK 私有注册表。
真实 macOS TUI 暴露即时键入丢字符和中文静默忽略，因此同名 `type_text` 使用已有依赖的公开接口：
macOS 走 Quartz Unicode 键盘事件，其他平台用带间隔的 PyAutoGUI；不支持的字符在输入前报错。
`clear_existing` 是显式参数，按平台发送全选/删除，不解析普通自然语言触发清空。
该修复沿用既有 Computer Use 开关、Full Access 与危险工具审批，不新增依赖或剪贴板状态。
返回值只证明提交了字符，必须另行读取目标应用确认；部分应用可能不接受 Unicode 事件。

接口依据：[PyAutoGUI 键盘文档](https://pyautogui.readthedocs.io/en/latest/keyboard.html)、
[Apple Unicode 键盘事件](https://developer.apple.com/documentation/coregraphics/cgevent/keyboardsetunicodestring(stringlength:unicodestring:))。

## 唯一装配路径

```text
computer_use_enabled
  + structured local/main
  + effective access_mode=full-access
             |
             v
computer_use_profile.py
  (+ with_computer_use_observation：computer_use_observation_enabled 时并入观察声明与环境标记)
             |
             v
existing MCP stdio client -> ToolRegistry -> Tool Gateway
             |
             v
computer_use_server.py (底层 Server 单一运行路径：上游工具、滚轮、文本输入交 FastMCP；观察两个工具走接管层)
             |
             v
computer-control-mcp (PyAutoGUI / RapidOCR / ONNX)
```

- `computer_use_enabled=false` 时不启动子进程，也不承担 OCR/ONNX 运行开销。
- `computer_use` 是保留 MCP server 名。关闭或身份不符时会从合并后的 server 配置移除，不能靠同名手写配置
  绕过开关。
- 只有结构化 `local/main` 且最终裁决为 `full-access` 时注入。远程 owner 即使继承全局开关或自行写
  `full-access`，最终权限仍会被 owner wall 降级，Computer Use 不注册。
- 当前 Gateway 的 local/main Agent 只创建一份执行器；多个 TUI 会话复用同一个 ToolRegistry，不各起一套
  OCR 进程。其他 owner 的 scoped Agent 因身份门不启动它。
- 普通第三方 MCP 默认归入 `catalog_category=mcp` 并由 `tool_search` 渐进披露；官方 Computer Use 明确归入
  `computer_use`，其 16 个稳定工具 Schema 在第一轮直接可见。原因不是权限特例，而是当前 MiniMax-M2.7
  不支持 会话运行时/终端交互 的原生 Tool Search 引用协议。分类只改变 provider 工具目录，不能改变 owner、
  Full Access、effect、审批或执行快照；同一会话中这组稳定 Schema 保持顺序不变，便于前缀缓存复用。
- 子进程使用当前 Python 的 `-m agent_py_agent.agent.tooling.computer_use_server`；公开目录中的上游函数
  注册到唯一 FastMCP server，文本输入由本地实现接管并补充滚轮，不依赖 PATH 中其他 Python。
- Linux 只显式透传当前 `DISPLAY`、`WAYLAND_DISPLAY`、`XAUTHORITY`、`DBUS_SESSION_BUS_ADDRESS`；MCP 安全环境
  仍不继承 API Key、Token 或 Cookie。适配器固定上游 `ENV=development`，只为把其诊断输出送到 stderr，
  防止日志混入 stdout 的 JSON-RPC 数据流。

## 工具风险

| 工具 | effect | 原因 |
|---|---|---|
| `get_screen_size`、`list_windows`、`wait_milliseconds` | `read_only` | 只读显示事实或计时 |
| `move_mouse`、`activate_window`、`scroll_screen` | `mutating` | 改变指针、焦点或当前可见区域，但不直接输入内容 |
| 截图、OCR、点击、键入、按键、拖拽、mouse/key down/up | `dangerous` | 读取敏感屏幕或产生真实外部界面副作用 |
| `observe_window`（片 B，开关开时） | `read_only`，审批 `always` | 只读采样不改桌面，但读屏涉及隐私，每次都问本人 |
| `click_candidate`（片 B，开关开时） | `dangerous` | 真实点击；点前按当时快照五项复核，变了就不点 |

所有工具继续生成 `mcp__computer_use__*` typed 调用，并进入现有 operation、审批绑定、取消和工具输出归档。
上游返回的自然语言成功/失败文本只按 `external_data` 给模型参考，不能反向成为宿主完成或授权事实；真实测试
必须用第二次 OCR、窗口状态或目标应用状态做后置验证。

## 当前边界

- 当前上游固定 `onnxruntime==1.22.0`，实测没有 Python 3.14 wheel；官方 extra 目前支持项目部署所用的
  Python 3.10--3.13，Python 3.14 安装会明确失败，不能静默伪装可用。
- MiniMax-M2.7 是文本工具模型，当前主链不把 MCP image block 直接送进 provider。应调用
  `take_screenshot_with_ocr` 获得文字与绝对坐标，再用第二次 OCR 验证动作；原始 screenshot 工具的 image
  只说明外部执行器确实支持，不能宣称模型已视觉理解。
- macOS 的 Unicode 适配已通过真实 TUI 的英文和中文替换、保存及读回复验；其他平台的 Unicode
  输入尚未覆盖。Quartz 提交成功也不证明每个应用都接受文字，必须保留应用侧读回。
- 纯 OCR 对空白控件和窗口定位仍可能失败；本次空白输入框曾被错点成标签，加占位文字的夹具才完成定位。
  输入修复不等于解决视觉理解、任意控件定位或全部应用兼容性。
- 浏览器内页面优先现有 Browser 工具。Computer Use 只处理浏览器能力覆盖不到的系统 UI、原生应用和桌面。
- 现有 `type_text` 的 `clear_existing` 用 `pyautogui.hotkey("command","a")` 全选，pyautogui 按美式（ANSI）键位发 `a`。
  疑似风险（未核实）：在 AZERTY 等布局上，这个物理键位打出来是 Q，等于按了 ⌘Q，会把目标应用退出。复现思路：
  macOS 切到法语 AZERTY 布局，打开一个可以随便关的文本编辑窗口，让 `type_text(text="x", clear_existing=true)` 作用在它上面，
  看窗口是全选后被替换还是整个应用退出。已列入 V-H 核对清单并另立后续项；片 G 的 `type_into_candidate` 不走这条，改用 AX 全选。
- 片 G 的输入用“键码 0 + Unicode 字符串”的 Quartz 键盘事件；中文输入法开着时会不会被输入法截走当成拼音，没有在真机上测过（V-H 核对）。
- 多行文字填不了：`type_into_candidate` 拒绝换行与 Tab（单行框里换行等于提交，Tab 会挪走焦点）；以后要提交另加结构化参数。
- **Linux AT-SPI（只评估，不进默认依赖）**：Linux 上要拿到“这是输入框、可编辑”这类事实，需要 AT-SPI。它依赖系统包
  （Debian/Ubuntu：`python3-gi gir1.2-atspi-2.0 at-spi2-core`；RPM 系：`python3-gobject at-spi2-core`）、会话 D-Bus，
  以及开启了无障碍支持的应用（GTK/Qt；车道里的 Tk 测试窗口不暴露 AT-SPI）。这些都不是 pip 依赖，装起来和桌面环境强相关，
  所以本期不接：X11 后端不读控件树、不注册 `type_into_candidate`，Linux 只有 OCR 候选与点击。以后要接，按后端声明能力
  （`ui_candidates_supported`）的同一条路径加一个 AT-SPI 读取实现即可，适配器和核心不用改。
- Linux 头less 验收需要 Xvfb 之外再运行窗口管理器；没有窗口管理器时窗口枚举、激活和按窗口 OCR 不能作为
  可用证据。RPM 系测试环境还需 `xorg-x11-server-Xvfb`、`xterm`、`xorg-x11-xauth`、
  `xorg-x11-server-utils`、`openbox` 和 `python3-tkinter`。
- Debian 系（Docker 车道镜像）对应 `xvfb openbox python3-tk x11-utils x11-xserver-utils xterm xauth fonts-dejavu-core libgl1 libglib2.0-0`。
  其中 `x11-xserver-utils`（xrandr / xset）是硬性要求：上游依赖链里的 pymonctl 在导入时检查 xrandr，缺了直接 `sys.exit(1)`，
  适配器连启动都到不了，宿主只看到 `MCP_CONNECTION_CLOSED`（J16 片 B 的 Xvfb 冒烟排查记录）。

## 工具披露对照

- 会话运行时 `会话运行时-rs/core/src/mcp_tool_exposure.rs` 只在真实 search tool 可用时把 MCP 标成 Deferred，否则是
  Direct；当前 `ToolSearch` feature 也已标为 Removed/default false。
- 终端交互 `src/services/api/模型助手.ts` 先按具体 model/provider 判定 `isToolSearchEnabled`；不支持时删除
  ToolSearch 自身，并把普通工具直接放入请求，不会把能力藏在模型无法消费的引用协议后面。
- my-agent 当前尚无 provider-native Tool Search 能力协商，不能仅因本地存在一个文本 `tool_search` 就假定
  所有模型都会先调用它。因此采用逐 server 的结构化目录分类，不按用户 prompt 或工具名称做机器判断。

## 真 TUI 验收

测试必须通过目标机器上的唯一 Gateway，模型使用官方 MiniMax-M2.7，并核对实际 provider 与端点。
远端图形环境用独立 Xvfb/xterm；本机按用户授权使用专用测试窗口。普通中文 prompt 只描述用户目标：识别指定窗口文字、激活窗口、输入一段
ASCII、按 Enter，再读取结果文字。通过条件同时包括：

1. TUI 能发现 `mcp__computer_use__*`，且危险动作经过 exact approval；
2. 窗口枚举和 OCR 返回真实 Xvfb 内容；
3. 输入/按键后的目标应用状态改变，并由后置 OCR 或应用输出确认；
4. `/stop` 能中断慢 OCR，Gateway 和 MCP 子进程不遗留失控调用；
5. 同时连接多个 TUI 时仍只有一个 Gateway、local/main 只保留一个 Computer Use MCP 子进程；
6. 一个普通 owner 在相同全局配置下看不到 Computer Use 工具。

## 2026-09-19 本机增量验收

本机 Python 3.12、固定执行器版本，经真实 TUI 和官方 MiniMax-M2.7 完成观察、点击、输入、保存、读回。
最初出现英文丢字符、中文静默忽略，已保留失败记录；修复后新会话连续读回 `DESKTOP-OK-2026`
与 `中文输入验收`，观察者另用只读无障碍树核对最终输入框和保存状态。测试者未代执行点击或填写。
慢 OCR 期间的 TUI 停止已返回工具中断；旧版本的远端隔离验收不计入本轮本机通过数。
四项文本事件回归和现有接入/认证相关定向共 103 项通过；替身不计入真实桌面次数。
截图、原始 OCR、窗口坐标和本机目录只保存在仓库外，脱敏场景见 [本轮矩阵](MAINTAINABILITY_AND_JEV_REVIEW.md#本轮真实-tui-验收矩阵)。

## 2026-09-01 最终验收记录

| 项目 | 结果 |
|---|---|
| 发布物 | commit `8eab29c`；wheel SHA-256 `c6b1fa3d3d4c302984d2c4a5cd333bd0768f22c8becc64995b787ebacf20822e`；Python 3.11；`computer-control-mcp 0.3.13` |
| 单实例 | Gateway `ma-gateway-8eab29c-cu-110` / PID `133160`；Computer Use PID `133203`；验收后均为 1 个 |
| 完整闭环 | `ma-r123-110-u376-computer-use`：activate → screenshot/OCR → scroll → OCR 读出 `SCROLL-R122-927` → click → type → Enter → OCR 读出 `COMPUTER_USE_PASS R122` |
| 工具审批 | screenshot、OCR、click、type、press 均出现 exact TUI approval；activate/scroll 按配置为 mutating，继续进入统一 operation 账 |
| 取消 | `ma-r123-110-u377-computer-stop` 的 120 秒 `wait_milliseconds` 在 Running 时收到 `/stop`，工具立即显示“已中断”；这是与慢 OCR 共用的 MCP client cancellation 通道 |
| owner 隔离 | `ma-r123-110-u378-computer-isolation` 使用普通 owner，模型明确没有桌面操作能力，未出现任何 `mcp__computer_use__*` |
| 启动 | fresh runtime 的唯一 Gateway 从启动到 `/status` 为 `3203ms`；当前已低于 3--4 秒目标，首次冷加载仍受 RapidOCR/ONNX 缓存影响 |

上游 `take_screenshot_with_ocr` 首次按窗口读取曾返回失败文本但没有设置 MCP `isError=true`；MiniMax 随后改用
全屏 OCR 并通过后置读取完成。这个样本再次确认：上游成功文案和 `isError` 只作外部数据，不能代替目标应用
状态验证。原始 screenshot 的 image block 在文本 MiniMax 请求里也没有被冒充成视觉理解。
