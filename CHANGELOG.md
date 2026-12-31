<p align="center">
  <strong>中文</strong> · <a href="CHANGELOG_en.md">English</a> · <a href="README.md">返回主页</a>
</p>

# 更新记录

本文件记录 `astrbot_plugin_agy_cli` 的主要版本变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，并遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

---

## [1.5.1] - 2026-12-31

### 修复

- **长对话摘要超限恢复**：修复 AstrBot 自动压缩长对话时，因历史消息过长触发 `prompt_too_large` 而失败的问题。当插件核实请求来自原生主聊的 AstrBot 内置压缩器，且不加载图片仍超过单次写入硬上限时，会自动用当前配置的同一摘要模型接管处理，无需新增配置或修改 AstrBot Core：整理后的文字与已有图说能一次装下时仅调用 1 次；仍超限时按完整对话轮次拆成两段串行——先总结前半段，再将前段摘要与后半段一并交给模型生成最终摘要。
- **摘要恢复期间的权限与历史保护**：恢复全程在独立无状态进程中运行（不影响主聊暖会话），只使用已有文字与图说，不重新读取历史图片或附件，并强制禁用联网搜索、网页读取、原生 MCP 与 Bridge；**即使原会话允许联网搜索，恢复前仍必须通过禁搜校验**。若无法验证禁搜生效、运行期间权限变更、超过两段仍装不下、超时或任一段失败，插件会直接中止且绝不交付半份摘要，也不会改写宿主保存的聊天记录，后续处理由 AstrBot 决定。

### 改进

- **观测台区分 AstrBot 摘要与 agy 自身压缩**：调用列表新增「**AstrBot 摘要**」标记（超限恢复时标注 `1/1` 或 `1/2`、`2/2`），与 CLI 自身的「**agy 压缩**」区分开来；详情页新增「摘要处理」与「摘要操作 ID」，可用同一操作 ID 对照两段调用的耗时与 Token 用量。出于隐私保护，恢复记录不保存 Prompt、回复正文、思考内容或原始上下文快照。详见[摘要恢复与排查](docs/faq.md#summary-recovery)。
- **插件图标**：新增与 AstrBot 插件市场一致的猫猫图标。

## [1.5.0] - 2026-12-26

### 新增

- **Linux 原生运行与 Docker 同容器部署**：支持 Linux 下的 `agy` 自动探测（`PATH` 与 `~/.local/bin/agy`）、独立进程组安全回收（`pidfd_open` 与轮询双路径，防止子进程树残留或误杀宿主进程组）以及原生 ELF 禁搜校验（实测参考版本 `agy 1.6.4`）。已在 Arch Linux x86_64 桌面版实测 QQ 官方机器人，并在 `soulter/astrbot:v4.30.5` 同容器环境下验证重建免登录、读图、暖会话、权限切换、Bridge 与禁搜。详见 [Linux 桌面版步骤](docs/getting-started.md#linux) 与 [Docker 部署示例](docs/getting-started.md#docker)。
- **OneBot v11 协议支持**：声明支持 `aiocqhttp` 平台适配器，新增 Windows 下的 [OneBot v11 接入说明](docs/getting-started.md#onebot11) 与 [语音及引用图片排查指南](docs/faq.md#onebot-media)（已用 LLBot 在 AstrBot Desktop 4.30.5 上实测群聊、引用图片、文件与语音）。
- **AGY 观测台会话追踪**：本地观测页升级为「调用日志 / 进程监控 / 会话追踪」三视图只读服务，新增暖会话生命周期事件记录（空闲超时、容量驱逐、配置变更、进程退出、主动重置等），调用详情中的「暖会话追踪」支持直达对应会话时间线。升级自动在原 `logs/call_logs.db` 中建表，回退到 `v1.4.1` / `v1.4.2` 仍可读写原调用日志。详见[会话追踪说明](docs/faq.md#session-observatory)。

### 修复

- **OneBot 主动回复引用媒体与有界下载**：群聊主动回复可补取一级引用中经宿主落盘的图片，并计入本轮图片权限、限额和调用日志；修复音视频组件仅在 URL 字段提供下载地址时漏读，以及同类附件被错误去重的问题；远端音视频补取改用直连有界流式下载，校验重定向与非公网跳转并在取消或结束时立即清理临时文件。
- **Linux 工作区快照权限清理**：修复 POSIX 环境下回收只读 Bridge 快照时误改权限的问题，仅在 Windows 保留只读属性重试。
- **观测台自动刷新**　修复了调用日志和进程监控自动刷新时页面跳回顶部的问题。若原先聚焦的调用记录或暖会话展开按钮仍在当前页，刷新后会保留滚动位置与键盘焦点。

### 文档

- 同步更新中英文快速开始、配置参考、按场景配置、架构说明与常见问题，补齐 Linux 桌面版、Docker 同容器部署、OneBot v11 及观测台排查指引，并明确当前已验证与待验证的环境边界。

## [1.4.2] - 2026-12-24

### 修复

- **冷重放超限自动精简**：修复重启或暖会话回收后，长对话因一次性重放历史而反复触发 `prompt_too_large` 的问题。确认主聊天来源与可靠轮次边界后，插件仅在超过写入硬上限时按整轮省略最早的历史对话，完整保留系统提示、本轮输入及追加消息；AstrBot 自身保存的聊天历史保持不变，后续新消息仍可正常暖续聊。
- **超限与精简计数修正**：修正发送消息数与图片数的统计口径，使其准确反映实际写入正文的内容；最终被拦截未写入时，两项统计均为 `0`。

### 改进

- **调用日志「输入大小」明细增强**：新增展示冷重放精简前后的字节数、分段字节（系统 / 历史 / 本轮 / 省略说明）以及省略轮数；若由 JSON 转义膨胀触发超限，还会同步显示原始 NDJSON 大小。详见[长对话设置](docs/usage.md#long-chat)与[超限恢复指南](docs/faq.md#input-limit)。

## [1.4.1] - 2026-12-21

### 新增

- 本地调用日志区分群聊图说、主聊替代图说和引用图说。可用完整的 12 位消息关联码查找同一消息事件触发的多次调用。
- 「进程与耗时」展示消息事件开始到本次调用的时间，群聊图说还可查看开始时的唤醒标记。权限拦截记录不保留关联码、唤醒标记和事件耗时。

### 文档

- 补充[图说与主聊的排查示例](docs/faq.md#caption-calls)。本次更新无需修改 AstrBot Core，不改变图说、插话或排队行为。

## [1.4.0] - 2026-12-19

### 文档

- 2026-12-15　新增[按场景配置](docs/usage.md)和[常见问题](docs/faq.md)，用同一台 Bot 的群聊与私聊示例说明权限绑定、验证和暖会话调优，补充预热预设和会话防抖示例。

### 新增

- 调用日志标记 agy 上下文压缩事件。详情显示收到首次压缩结果的时间、各步骤状态和 CLI 报告的耗时。
- AGY CLI 顶部并列展示「权限策略」「进程管理」「会话调度」，各页独立保存。常规插件配置底部新增入口指引。
- 新增可选的固定消息防抖，默认关闭。支持按 AstrBot 配置文件覆盖全局设置。日志标出等待耗时，等待期间取消不计入冷启动。
- 「运行环境与模型默认」新增「禁止 agy CLI 后台自动更新」，默认开启。仅作用于插件启动的 agy 进程，降低 Windows 冷启动时更新器弹出黑框并抢占焦点的可能。关闭后沿用宿主环境设置。仅通过本插件使用 agy 时，请定期手动更新 CLI。
- 新增「进程管理」和三套可调整的预设，支持指定启动组合、排除 Provider 和按需补充。预热默认关闭，预备进程空闲回收时间 `prewarm_idle_ttl_seconds` 默认为 `0`。因空闲超时回收的预备进程不会自动补充。
- 调用日志单独统计并支持筛选「预热命中」。管理页提供短文字会话的内存实测示例。

### 调整

- 涉及图片、附件或曾接触媒体的暖会话时，允许提前发送通过路径检查的完整工具前短句。保留正文整段脱敏，开启流式输出或回复内容审核时仍停用先发。
- 预备进程通过领取校验后立即在后台安排补位。调用详情新增「进程与耗时」，分别展示续聊判断、预备进程来源与未命中原因、排队等待、首次工具事件和首段正文时间。
- 暖会话默认空闲回收时间从 30 分钟延长至 2 小时。升级保留已保存的值。两项空闲时间可分别设为 `0` 关闭定时回收。

### 修复

- 修复 AstrBot 内置群聊主动回复遗漏文件、音频和视频的问题。支持触发回复的消息直接携带或明确引用的附件，详见[发送示例](docs/faq.md#proactive-attachments)。
- 同一发送人追加消息后，保留经核验的原始附件与过渡句发送能力。修正防抖期间主动中止的日志分类。查询配置覆盖失败时沿用全局等待时间。
- 预热和实际调用采用一致的 Bridge 工具筛选规则。切换预热组合时，先释放各 Provider 的旧预备名额，再启动新组合。
- 存在格式错误的旧启动项时也能关闭预热。会话调度会检测文件变动，配置损坏时需要确认备份后才能替换。
- 防止超长输入在 agy 中静默丢失末尾。正文达到 150,000 B 时预警，超过 180,000 B 或编码后超过 184,000 B 时停止写入。调用详情显示每次输入大小，参见[长对话配置](docs/usage.md#long-chat)与[恢复方法](docs/faq.md#input-limit)。
- 修复 AstrBot 追加消息后，临时提示可能导致下一轮误判历史不匹配、重新加载上下文的问题。
- 修复更换暖进程时可能忽略 AstrBot 取消信号的问题。若等待旧进程退出时收到追加消息，已取消的请求不会再领取预备进程或发送给 CLI。
- 修复多步工具调用后短会话可能反复触发摘要的问题。AstrBot 根据当前消息估算压缩时机，调用日志和 Token 用量统计保持原样。
- AstrBot 追加消息触发重新生成时，保留经核实的会话标识，重新核对 Bridge 发送人。只有图片占位符时提示模型请用户补发。
- 领取预备进程后请求被取消时按需补位，主动重置和空闲回收仍不触发补位。
- 修正工作区路径中的数字导致调用日志误判 HTTP 错误的问题。

### 后续规划（Roadmap）
- 优化高频无状态图说（`provider_ltm_settings.image_caption_provider_id`）的子进程启动开销（如单模型并发上限覆盖、可选轻量无状态复用池或小表情包节流）。
- 为 QQ 合并转发中的动图增加 3×3 关键帧拼贴或短 MP4 封装，改善多帧动态画面理解。

---

## [1.3.0] - 2026-12-14

### 新增

- [会话权限策略](docs/configuration.md#session-permissions)支持按 AstrBot 配置 ID 绑定、兜底、三种模板和草稿预览。管理员可限制网页读取、原生 MCP、Bridge 和多模态输入。
- **原生搜索限制**　禁搜使用内部 Agent 工具白名单、拒绝 Hook 和发送前校验。取消模型白名单。CLI 版本与实测版本不同或无法识别时仅记录告警。仍需满足 [Windows 运行条件](docs/configuration.md#session-permissions)，校验失败时暂停该轮聊天。
- **调用日志**　新增「权限拦截」筛选，涵盖发送前拦截和跳过的群聊图说。详情中的「权限与能力」展示当次策略、工具配置和各来源的图片处理数量。拦截记录不计入成功率、冷暖统计和平均耗时。旧记录保留原有数据。

### 修复

- Bridge 工具已经直发回复后，CLI 报错或返回空结果时不再重复请求或触发备用模型。
- 原生 MCP 在预览和实际请求中统一排除来源冲突或未发现的服务。更换工具来源可在同一草稿中完成，复制策略会提示跳过的工具。
- 管理页能在运行期间发现权限记录损坏并从同修订副本恢复。禁搜工作区校验失败时阻止当轮请求，后续请求可使用重新校验的新目录。
- 修正禁图时普通链接和历史文本被误改、转发图片统计偏多，以及未绑定策略时 Bridge 明确拒绝后空回复触发备用模型的问题。

### 移除

- **不兼容变更**　移除全局 `cli_runtime.agent` 和单模型 `custom_extra_body.agent` 的自定义 Agent 选择功能。如果原 Agent 限制了工具，升级前请核对模型和 AstrBot 的权限。原 Agent 文件与 AstrBot 人格不受影响。详见[升级说明](docs/configuration.md)。

---

## [1.2.0] - 2026-12-12

### 新增功能

- **原生多模态附件读取（Video / Audio / File）**：
  - **独立折叠配置分组**：在 `_conf_schema.json` 新增第 7 个默认折叠分组 `multimodal_attachments`（10 项开关、单文件大小上限、音视频时长上限、30 项默认文件扩展名白名单与单轮总数上限 `max_attachments_per_turn`），默认全开并配备保守限额；所有附件配置不计入 `compute_config_sig()`，运行期内存更新不使暖进程池失效。
  - **来源绑定与纵深安全校验**：新增 `attachment_sources.py`、`attachments.py`、`attachment_notices.py` 与 `attachment_history.py`，仅接受当轮真实消息/引用组件转换的本地 `temp` 文件及显式 `audio_urls` 授权读取（正文与 RAG 通知绝不授权）；执行逐级软链/Junction 与 UNC 防护、原生格式魔数与文本采样校验、独立于时长开关的 WAV 容器完整性校验，以及纯 Python 容器头时长探测（可选 `ffprobe` 5 秒补充，未知时长宽松放行）。
  - **单轮读完即删与并发租约保护**：合规附件按 64 KiB 分块流式复制至 `<session_media_dir>/turn_<token>/att_<n>_<digest><ext>`，复用每会话读取权限；覆盖成功、异常、超时、重试、流式关闭与重复取消全路径，在等待句柄与探测子进程退出后立即删除副本，并通过进程池级实时目录租约防止并发图片缓存清理误删活跃目录。
  - **历史安全降级与全版本兼容**：历史轮次重放与关闭/超限/不支持/未缓存附件一律剥离宿主机路径并输出清晰中文占位，同时保持 Fingerprint View 零扰动不破坏暖会话命中；支持有界内存消息观察边界恢复（兼顾结构化与折叠历史），兼容 AstrBot `4.24.0 ~ 4.30+` 与直传 `audio_urls`。
- **WebUI 折叠分组配置与旧配置自动迁移**：
  - 将插件全部配置收拢为 7 个清晰的折叠对象分组（首个 `cli_runtime` 分组默认展开，其余 6 个专题分组按需展开），大幅改善 WebUI 配置体验。
  - 在插件加载阶段自动原子迁移既有扁平配置文件（防止宿主裁剪未知顶层键），同时在 `PluginRuntimeConfig.from_mapping()` 中保持分组与旧扁平字典双向兼容。

### 架构优化与安全加固

- **统一输出交付契约（流式 / 缓冲切换 / 终态）**：统一 `turn_stream.py` 与 `runner.py` 在含图片或附件上下文下的缓冲与增量交付规则；对先输出普通流式增量、随后因轮中工具返回图片切入缓冲的会话，在终态全量脱敏后先补发未交付的已脱敏后缀增量再提交完整终态，确保 AstrBot 宿主展示层在所有事件顺序下均完整、零泄漏且正文恰好交付一次；非流式工具前进度后的残余文本拼接后整体脱敏，CLI 报错与失败回复在交付边界统一脱敏。
- **结构化分层媒体路径脱敏（`agy_provider/media_sanitizer.py`）**：从 `protocol.py` 抽离独立脱敏模块，按「合法 JSON 双引号字符串字面量解码/脱敏/回写 → Markdown 链接边界保护与剥离 → 已知 `media_sessions` 根目录精确匹配 → 无引号自由文本隐私优先兜底」四层正向管线处理，完整覆盖图片与 `turn_*/att_*` 副本路径、相对路径及含特殊字符目录，并明确结构化外链保真与无引号裸文本隐私优先的裁决边界。
- **MCP Bridge `4.29.4` 兼容与密钥隔离加固**：
  - 适配 AstrBot `4.29.4` 无 `resource_ref` 的 `_PermissionGuardedTool`、两参数 `_check_tool_permission` 与 `sp.global_get` 群聊策略查询；权限拒绝时返回固定文案并隐藏平台发言人 ID。
  - 新增 `mcp_servers/native_stdio_launcher.py`，对含非空 `env` 的本地 stdio MCP 在启动时动态回读原配置并注入环境变量，避免 `SERPAPI_API_KEYS` 等凭据被写入 `workspace_bridges` 快照；插件初始化时自动退休旧版含凭据快照。

### 验证

- 离线自动化测试 `900 passed`（`pytest`，排除 `live_agy`）+ AstrBot `4.30.3` 真实宿主兼容测试 `41 passed`（`unittest`，覆盖附件宿主矩阵、分组配置迁移与真实 `present_turn` 流式交付）+ `ruff check` / `ruff format --check` / Python 3.12 `compileall` 全部通过；已在真实 `agy 1.5.29` + AstrBot `4.30.3` + QQ 群完成视频/文档/语音原生读取、连续暖命中、降级与副本零残留端到端联调。

---

## [1.1.0] - 2026-12-10

### 新增功能

- **AstrBot 宿主工具通用 MCP Bridge（V2，默认关闭）**：
  - **独立私聊/群聊双开关与双白名单**：新增 `bridge_enabled`、`enabled_bridge_tools`、`bridge_allow_group_chat`（配置面板内联展示跨发言人暖复用风险提示）、`enabled_group_bridge_tools` 与 `bridge_tool_timeout_seconds`（`5..300` 秒）；支持按单模型 `custom_extra_body.enabled_bridge_tools` / `enabled_group_bridge_tools` 覆盖（显式 `[]` 清空），全局总开关拥有最高否决权；无状态调用仅关闭 Bridge 保留原生 MCP 路由。
  - **零侵入内容寻址快照工作区**：通过 `<plugin_data_dir>/workspace_bridges/wb_<hash>/` 隔离托管 `astrbot_bridge` 配置及命中的工作区插件 MCP，绝不修改用户主工作区 `.agents/`，并通过弱引用租约防止并发回收误删。
  - **本机回环鉴权与受控执行器**：内置仅监听 `127.0.0.1:0` 的回环 HTTP 服务与零依赖纯标准库 `stdio` 转发适配器（Windows 优先 `pythonw.exe`），支持一次性 `bootstrap_token` 握手换取 `process_token`、永久单向 `tainted` 状态机、终态交付前撤权及流式 `aclose()` 保暖；仅解包已知 `_PermissionGuardedTool`，硬屏蔽外部 `MCPTool`、`HandoffTool`、后台工具、`ViewResult` 与未知代理；完整支持文本/JSON/`structuredContent`/`isError`、会话图片落盘、连续多段 `yield`、回复审核拦截与 `event.result` 外层恢复。
  - **同群跨发言人暖复用与群级策略上限**：同群成员正常交替复用同一暖进程 PID，每次调用先按宿主三级策略（资源键 → 旧 `tool_permissions` → `_default_permission`）执行只读群级上限检查（宿主 `admin` 工具对所有群成员一律拒调），再按当前真实发言人 `event` 校验权限；兼容 AstrBot `4.24–4.30+`。
  - **运维指令扩展**：新增管理员指令 `/agy tools` 分段展示私聊/群聊白名单、群聊开关状态、高风险提醒与拦截原因；`/agy status` 同步展示 `bridge:` 与 `group_bridge:` 状态及单模型覆盖。详见 [配置参考](docs/configuration.md) 与 [权限与信任范围](docs/architecture.md)。
- **本地调用日志与轻量运维观测页（Call Logs Viewer）**：
  - **总开关与精细子开关**：新增 9 项 `call_log_*` 插件配置（总开关 `call_log_enabled` 默认关闭，关闭时不创建数据库、不监听端口且热路径零额外采集；支持分别开关 `stdin` Prompt、模型回复与过渡句、工具/MCP 轨迹与 `stderr`、`thinking` 思考内容以及原始 `contexts` 快照采集）。修改任何 `call_log_*` 配置均不计入 `compute_config_sig()`，不会使现有暖进程池失效。
  - **SQLite WAL 异步持久化与自动清理**：通过非阻塞有界异步队列将每次 CLI 调用（覆盖成功、超时、中止、错误与冷/暖启动原因 `cold_reason`、TTFT、Token 统计）写入 `<plugin_data_dir>/logs/call_logs.db`，支持按 `call_log_max_records`（默认 `2000`）与 `call_log_retention_days`（默认 `14` 天）自动清理旧记录；热重载或卸载时干净释放文件句柄与监听端口。
  - **本机只读 OpenRouter 风格 Web 观测页**：内置零外部依赖单文件 SPA（默认 `http://127.0.0.1:18765/`），硬编码绑定 `127.0.0.1` 并仅允许 `GET`/`HEAD` 只读接口（含 `Host` 防 DNS Rebinding 校验与安全响应头），支持中/英双语切换（按浏览器语言自动识别并持久化）与深浅主题切换，提供汇总指标条、自动刷新（`3s`/`5s`/`10s`/暂停）、运行态只读进程池与熔断器状态、多维筛选搜索及右侧详情抽屉。
  - **`/agy status` 输出联动**：头部状态行新增 `call_log:` 展示当前禁用状态或本机观测页 URL，启动日志同步输出监听地址。

### 修复

- **统一主动回复与 `@` 回复的 `session_id` 规范化**：将 AstrBot 内置主动回复传入的裸 `event.session_id` 自动归并到 `event.unified_msg_origin`，消除同一群聊交替触发主动回复与 `@` 回复时分裂出两个暖进程并引发 `prefix_mismatch` 连续冷启动的问题（不影响无状态调用）。
- **MCP `initialize` 返回 `instructions` 字段**：避免 `agy` 冷启动探测 `astrbot_bridge/instructions.md` 时产生无谓的 `read_file` 报错。
- **空回复重试 Token 统计与插件日志合规**：修复空回复重试丢失首次尝试 Token 统计的问题，并移除调用日志模块的标准库 `logging` 回退以严格遵守 AstrBot 插件日志规范。

### 验证

- 离线自动化测试 `267 passed`（`pytest`，排除 `live_agy`）+ AstrBot `4.30.3` 真实宿主兼容测试 `15 passed`（`unittest`）+ `ruff check` / `ruff format --check` / Python 3.12 `compileall` 全部通过；已在真实 `agy` + AstrBot `4.30.3` + QQ 群完成群历史查询、主动/`@` 回复共用暖进程与 `/agy tools` 真机联调。

---

## [1.0.1] - 2026-12-05

### 新增功能
- **单模型 MCP 白名单覆盖与无 MCP 冷启动加速**：支持通过 `custom_extra_body.enabled_mcp_servers` 覆盖全局白名单（例如将群聊图说专用 `agy` 模型设为 `[]`）。当有效 MCP 白名单为空且主工作区配置了 MCP Server 时，在保持主工作区洁净度校验与 `mcp(*)` 权限拒绝的前提下，自动切换至洁净空 MCP 工作区（`workspace_nomcp`）真正跳过 MCP 子进程冷启动与握手开销，并在 `/agy status` 中展示单模型覆盖状态。
- **插件市场元数据完善**：`metadata.yaml` 补充 `category: provider_adapter` 与 `support_platforms`（`qq_official`、`qq_official_webhook`）。

### 修复
- **内部媒体路径脱敏边界全面加固**：
  - 裸路径脱敏改为以 `media_sessions/(e_|s_)...` 为锚点反向定位路径起点，修复缓存路径前的斜杠指令与正文（如 `/agy status 检查附件`）被整段误删的问题，同时兼容含空格的 Windows / POSIX 路径与反引号包裹。
  - Markdown 链接标签匹配收紧为同层方括号 `!?\[([^\[\]\r\n]*)\]`，修复 QQ 聊天历史中嵌套 `[Image: ... [img_...](file:///...) ...]` 破坏外层括号的问题。
  - 外链判断支持检测紧邻中文的无空格 `http(s)://` 裸链（如 `原图见https://...`），避免截断正常外链。
- **独立 `stdio` MCP 日志规范合规**：移除 `google_lens_server.py` 与 `memewiki_server.py` 中的 Python 内置 `logging` 模块，符合 AstrBot 插件市场日志规范并确保 `stdout` JSON-RPC 零污染。
- **文档与运维指引同步**：更新 `_conf_schema.json`、`mcp_servers/README.md` 与中英文配置文档，明确全局彻底停用 MCP 时需同时清除各单模型非空覆盖及 `/agy reset` 的作用范围；在 `README` 中补充致谢与 Windows / QQBot 适用范围及上游 `agy` 15 分钟自动更新检查说明。

### 验证
- 离线自动化测试 `123 passed`（`pytest`）+ AstrBot 4.30.3 真实宿主兼容测试 `8 passed` + `ruff check` / `ruff format --check` / Python 3.12 `compileall` 全部通过。

---

## [1.0.0] - 2026-12-04

V1 首个完整里程碑版本，涵盖 V1-A 核心 Provider 桥接与纵深安全体系、V1-B 本地 `stdio` MCP 扩展、AstrBot `4.24.0 ~ 4.30+` 全面兼容以及多轮真机与代码审阅加固。

### 新增功能

- **AstrBot 原生 Chat Provider 接入**：注册 `agy_cli_chat_completion` 适配器，支持 `text_chat()`、`text_chat_stream()`、`get_models()`、`test()`、`terminate()` 与配置热重载。
- **暖进程池与双视图增量续聊**：按 `(provider_id, session_id)` 维护常驻 `agy` 子进程，支持 LRU 淘汰、空闲 TTL 回收、单会话最大轮次平滑重建、并发信号量与每会话互斥锁，并在 LivingMemory / RAG / 动态时间戳注入场景下保持暖命中。
- **思考强度（`--effort`）智能适配**：支持全局默认、模型名后缀识别、单模型 `custom_extra_body` 覆盖，以及遇到不支持 `--effort` 模型时的自动回退重试。
- **多模态图片管线与超长图无损还原**：
  - 魔数校验、PNG 块白名单与 JPEG 元数据剥离、手机竖拍 JPEG EXIF Orientation 自动旋正。
  - 每会话独立图片缓存目录隔离（`media_sessions/s_<hash>/`）与按文件数/字节数淘汰。
  - 自动提取 QQ 合并转发记录中的图片与动图（单轮上限 8 张、HTML 实体反转义、`fileid` 去重、单图异常隔离、纯文本 Provider 自动跳过）。
  - 在 AstrBot 4.30+ 下从宿主 `temp` 目录安全还原未压缩静态原图（解决超长截图被 1280 预压缩糊成色块的问题），同时保留动图 3×3 拼贴并剥离不可达宿主机路径。
- **工具前即时过渡句推送**：非流式模式下在模型调用内部工具前即时推送过渡句（单轮最多 2 次、跟随宿主 `reply_with_quote` 引用原消息、自动去重、独立短超时保护不吞最终答复），并在开启流式输出或 AstrBot 回复内容审核时自动避让。
- **本地 `stdio` MCP 扩展（V1-B）**：内置零额外依赖的 `google_lens_server.py`（SerpAPI 识图，多 Key 轮换、自动压缩至 `<= 500 KB`、锁定每会话目录）与 `memewiki_server.py`（只读短连接 SQLite + `cnmeme.wiki` 公开 API 降级）。
- **管理员运维命令**：提供 `/agy status` 与 `/agy reset [all|cb]`（限 AstrBot 管理员）。

### 安全与稳定性加固

- **隔离工作区与最小权限 `--settings`**：脏目录与软链/Junction 拒启、显式拒绝命令执行与文件写入、三来源 MCP 自动发现与默认全拒白名单、全局宽松配置告警、无状态临时配置文件与媒体目录在成功/异常/中途取消路径全量回收。
- **下载路径 SSRF 防护**：直连通过 `_SafeResolver` 强制校验目标 IP 阻断私网与环回地址；显式代理支持国内 DNS 失败/污染回退，云元数据地址始终硬拦截。
- **生命周期与并发安全**：不可逆卸载状态与重置串行化、同群并发事件 `ContextVar` 任务级隔离、`stdin.drain()` 与过渡句发送限时保护、防多图历史缺号错位、防 `parts[0]` 伪造跨会话读 `temp` 与 Windows UNC 路径预拦截。
- **AstrBot 4.30.3 全面兼容**：无 `is_checkpoint_message` 时的 Checkpoint 兼容识别、宿主 `dump_messages` 与嵌套包路径加载兼容。

### 验证

- 离线自动化测试 `116 passed`（`pytest`）+ AstrBot 4.30.3 真实宿主兼容测试 `8 passed` + `ruff check` / `ruff format --check` / Python 3.12 `compileall` 全部通过。
