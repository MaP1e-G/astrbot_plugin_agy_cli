<p align="center">
  <strong>中文</strong> · <a href="en/architecture.md">English</a> · <a href="../README.md">返回主页</a>
</p>

# 架构说明

本页介绍 `astrbot_plugin_agy_cli` 的模块划分、请求处理链路、双视图上下文同步、纵深安全边界以及 V1 阶段的设计取舍。

---

## 1. 整体架构

```mermaid
flowchart LR
    U["QQ / 聊天平台消息"] --> AB["AstrBot 4.24~4.30+ 管线"]
    AB -- "on_llm_request (ContextVar 绑定)" --> MAIN["main.py (Star 插件入口)"]
    AB -- "text_chat / text_chat_stream" --> PROV["provider.py (AgyCliProvider)"]
    PROV --> POOL["runner.py (AgyProcessPool)"]
    POOL --> SYNC["context_sync.py (双视图同步与原图/转发图渲染)"]
    SYNC --> MEDIA["media.py (清洗、EXIF 旋正、SSRF 防护、每会话缓存)"]
    POOL --> SEC["security.py (工作区校验、三来源 MCP 发现、--settings)"]
    POOL --> STREAM["turn_stream.py (NDJSON 流式解析、过渡句限时先发、去重)"]
    STREAM --> EXEC["cli_exec.py (CLI 探测、环境变量、熔断器、进程树清理)"]
    EXEC -- "stdin/stdout stream-json" --> AGY["官方 agy CLI 子进程"]
    AGY -. "stdio (白名单放行)" .-> MCP["mcp_servers/ (google_lens, memewiki)"]
    STREAM -- "工具前过渡句 (event.send)" --> U
    PROV -- "最终 LLMResponse" --> AB
```

---

## 2. 模块职责

| 模块 | 核心职责 |
|---|---|
| [`main.py`](../main.py) | AstrBot `Star` 入口：注册/注销 `agy_cli_chat_completion` 适配器、配置热重载（跨重载清池并保留非受管 Provider）、`on_waiting_llm_request` / `on_llm_request` / `on_llm_response` 事件与附件来源绑定、`/agy` 管理员指令。 |
| [`agy_provider/provider.py`](../agy_provider/provider.py) | `AgyCliProvider` 适配器：实现 `text_chat()`、`text_chat_stream()`、`get_models()`、`test()`、`terminate()`，任务级 `ContextVar` 事件与附件来源绑定，以及 Provider 出口统一错误脱敏。 |
| [`agy_provider/prewarm.py`](../agy_provider/prewarm.py) | 所有 Provider 共用预备容量。空进程按启动参数匹配，每次领取只转交给一个请求，领取时才登记 Bridge 会话。 |
| [`agy_provider/process_settings.py`](../agy_provider/process_settings.py) | 进程管理页的配置校验、版本冲突检查、持久化和进程池刷新。 |
| [`agy_provider/native_turn.py`](../agy_provider/native_turn.py) | 核验宿主轮次、追加消息和发送人，按权限恢复附件来源与 Bridge 授权。 |
| [`agy_provider/scheduling.py`](../agy_provider/scheduling.py) | 管理防抖窗口、配置文件覆盖、版本冲突和损坏文件备份。 |
| [`views/dashboard/processes.js`](../views/dashboard/processes.js) | 进程预设、预热组合和容量检查。 |
| [`views/dashboard/scheduling.js`](../views/dashboard/scheduling.js) | 编辑会话调度并确认修复损坏的配置。 |
| [`agy_provider/runner.py`](../agy_provider/runner.py) | `AgyProcessPool`：进程池生命周期（LRU 淘汰、空闲 TTL 清理、轮次上限回收、并发信号量与每会话互斥锁、不可逆卸载与重置串行化、无状态临时配置与媒体回收、单轮附件清理及实时目录租约）。 |
| [`agy_provider/turn_stream.py`](../agy_provider/turn_stream.py) | 单轮 NDJSON I/O 编排：带 `deadline` / `abort_signal` / `shutdown_event` 的 `await_io()`、按步骤分段缓存与限时先发过渡句、媒体上下文缓冲切换与补发未交付增量、无正文空回复单层追问、权限拒绝双通道识别。 |
| [`agy_provider/protocol.py`](../agy_provider/protocol.py) | NDJSON 协议解析：事件归一化（`init` / `tool_call` / `tool_error` / `thinking` / `text_delta` / `text_full` / `checkpoint` / `result`）、累计 Token 用量增量计算、错误分类、过渡句去重裁剪，并重导出路径脱敏接口。 |
| [`agy_provider/media_sanitizer.py`](../agy_provider/media_sanitizer.py) | 结构化分层媒体路径脱敏：按合法 JSON 字符串字面量 → Markdown 链接边界 → 已知 `media_sessions` 根目录 → 无引号自由文本四层正向管线剥离图片与附件缓存路径，兼顾外链保真与隐私优先。 |
| [`agy_provider/context_sync.py`](../agy_provider/context_sync.py) | 双视图上下文同步（Render View / Fingerprint View）、Checkpoint 过滤（兼容 AstrBot 4.24–4.30+）、QQ 合并转发图片提取（去重与单轮上限 8 张）、AstrBot 4.30+ 原图安全还原与多模态附件通知渲染/降级。 |
| [`agy_provider/media.py`](../agy_provider/media.py) | 媒体入库管线：5 种来源读取（本地路径 / `file://` / `data:` / `base64://` / HTTP）、魔数校验、PNG 块白名单与 JPEG 元数据剥离、手机竖拍 EXIF 旋正、`_SafeResolver` SSRF 防护、每会话 LRU 淘汰与活跃附件目录实时租约协同。 |
| [`agy_provider/attachments.py`](../agy_provider/attachments.py) | 多模态附件核心管线：宿主机 `temp` 路径逐级软链/Junction 与 UNC 防护、视频/音频/文件原生格式魔数与文本采样、独立 WAV 容器完整性校验、纯 Python + 可选 `ffprobe` 时长探测、`TurnAttachmentManager` 单轮 64 KiB 流式复制与抗取消清理。 |
| [`agy_provider/attachment_sources.py`](../agy_provider/attachment_sources.py) | 附件来源授权观察器：在 `on_waiting_llm_request` / `on_llm_request` 阶段按真实消息与引用组件实例绑定原始宿主请求身份（支持回退候选与无正文首段），阻断纯文本/RAG 通知伪造授权。 |
| [`agy_provider/attachment_notices.py`](../agy_provider/attachment_notices.py) | 附件通知精确边界解析与有界内存脱敏索引（单池上限 256 条 / 262144 字符），在单次渲染内用字面量匹配器精确移除七类直发/引用通知并保留紧邻正文。 |
| [`agy_provider/attachment_history.py`](../agy_provider/attachment_history.py) | 多模态历史消息观察边界恢复：同时记录渲染视图与持久化视图，支持结构化与折叠历史按唯一观察顺序恢复精确边界，不保存普通正文、不授予历史文件读取权限。 |
| [`agy_provider/security.py`](../agy_provider/security.py) | 纵深安全边界：洁净工作区校验（仅允许 `.media_cache` / `.agents`，拦截软链/Junction）、三来源 MCP 发现、最小权限 `--settings` 原子写入与旧配置回收、每会话隔离目录分配。 |
| [`agy_provider/cli_exec.py`](../agy_provider/cli_exec.py) | `agy` 可执行文件自动探测（Windows / Linux）、命令行参数组装、代理环境变量构建、`CircuitBreaker` 熔断器、跨平台进程启动与进程树回收入口。 |
| [`agy_provider/linux_process.py`](../agy_provider/linux_process.py) | Linux 独立进程组生命周期管理：通过 `start_new_session=True` 隔离进程组，`waitid(WNOWAIT)` 保留组长可等待状态直至整组 `SIGTERM → SIGKILL` 清理完毕再回收，支持 `pidfd_open` 与轮询双路径并防止误杀宿主进程组。 |
| [`agy_provider/config.py`](../agy_provider/config.py) | 运行期配置模型与校验、`RuntimeConfigStore` 原子快照、`modalities` 裁剪、`--effort` 后缀解析与有效配置签名计算。 |
| [`mcp_servers/`](../mcp_servers/README.md) | V1-B 本地 `stdio` MCP Server：`google_lens_server.py`（SerpAPI 识图，严格锁定会话媒体目录）与 `memewiki_server.py`（只读短连接 SQLite + 公开 API 降级）。 |

---

## 3. 关键设计解析

### 3.1 双视图上下文同步与暖进程复用

AstrBot 在每次对话时可能向 `contexts` 注入动态时间戳、LivingMemory / RAG 临时块或历史摘要。如果直接对比原始文本，几乎每轮都会破坏暖缓存。

本插件在 `context_sync.py` 中维护两种视图：
- **Fingerprint View（指纹视图）**：剥离临时块（`_no_save`）、`<RAG-Faiss-Memory>` 与 `Current datetime:` 行，按稳定前缀计算每轮哈希，用于判断是否命中暖会话。
- **Render View（渲染视图）**：保留完整注入内容，仅对「本次需发送的轮次」执行图片入库与提示词渲染。
  - **暖命中**（进程存活、配置签名一致、系统提示一致、未超轮次上限且历史前缀匹配）：仅通过 `stdin` 发送当前新轮次。
  - **冷启动 / 重建**（切换模型、重置对话、系统提示变更或超过轮次上限）：重建新进程并发送完整历史上下文。
- **无状态调用隔离**（如 `persist=False` 的图说、压缩或连通性测试）：每次走独立临时会话，结束后立即回收专属 `settings` JSON 与临时媒体目录，绝不污染或挤出正常聊天暖池。

### 3.2 六层纵深安全边界

1. **隔离工作区（Workspace Guard）**：启动前校验 `workspace_dir` 根目录仅含 `.media_cache` 与 `.agents`，且禁止为软链或 Windows Junction。
2. **每会话媒体隔离**：每个 `(session_id, conversation_id)` 分配独立的 `<plugin_data_dir>/media_sessions/s_<hash>/`（无状态请求为 `e_<token>/`），同时作为 `--add-dir` 与 `AGY_MEDIA_SESSION_DIR` 传入，不同群聊/私聊之间无法互相读取图片。
3. **显式 `--settings` 权限红线**：默认 `deny` 所有 `command(*)`、`write_file(*)`、`execute_url(*)` 及未放行的 `read_file` / `read_url`；仅 `allow` 所属会话媒体目录读取，并在检测到全局 `settings.json` 存在宽泛放行规则时打印安全告警。
4. **三来源 MCP 最小权限白名单**：自动扫描工作区 `.agents/mcp_config.json`、全局配置目录与内置插件目录发现全部 MCP Server ID；白名单留空时写入 `mcp(*)` 全拒，非空时仅放行白名单项并显式拒绝其余已发现服务器。
5. **媒体下载地址检查**：插件校验请求与重定向目标，阻断识别到的链路本地及组播地址；为兼容本机 OneBot 服务，图片允许环回和私网地址，显式图片代理可能负责 DNS 解析。主动回复补取的远端音视频采用直连，仅允许适配器指定的本地端点，拒绝重定向至其他非公网地址或从 HTTPS 降级为 HTTP；下载按类型上限逐块计数，音频转换后再次校验大小，临时输入与转换产物在当次操作结束时立即清理（AstrBot 在插件运行前自行执行的预处理不受此下载限制）。
6. **原图还原防伪造边界**：解析 AstrBot 4.30+ 的 `[Image N: original path ...]` 时，跳过用户正文 `parts[0]`，预拦截 Windows UNC / 设备命名空间路径（防 SMB/NTLM 探测），校验真实路径严格位于 `get_astrbot_temp_path()` 内且编号与剩余图片连续对应，最后剥离所有不可达宿主机路径提示。

### 3.3 工具前即时过渡句推送

- **同群并发隔离**：在 `on_agy_llm_request` 中将当前请求的 `AstrMessageEvent` 存入 `contextvars.ContextVar`（AstrBot 4.30+ 在同一 `asyncio.Task` 内串联钩子与 `text_chat()`），同群多名成员同时提问时各自引用自己的原消息，互不串台。
- **分段缓存与去重**：收到 `TOOL_CALL` 或 `TOOL_ERROR` 时检查已缓存的文字，每轮最多先发 2 次，最终答复通过 `strip_sent_progress_prefix()` 去掉已成功发出的过渡句。
- **媒体场景路径检查**：对涉及媒体（含之前接触过媒体的暖会话）的轮次启用 `_safe_media_progress()`：要求候选片段合计不超过 240 字符、路径脱敏前后一致，且每段都是完整短句。只要任一项未通过，本次尝试余下的过渡句都并回最终正文统一处理，防止敏感路径跨片段泄露。
- **不拖垮最终答复**：推送调用通过 `await_io()` 施加独立短超时（上限 `5.0s`，且为后续读取 CLI 结果预留至少 `min(5.0s, remaining * 0.5)`）。若平台发送卡住超时，自动取消该次推送并保留文字在最终答复中发出。
- **安全与流式避让**：开启 AstrBot 流式输出（`text_chat_stream()`）或开启回复内容审核（`content_safety.also_use_in_response`）时自动停用提前推送，保证原生流式分片与宿主审核链路完整。

### 3.4 多模态附件生命周期、统一输出交付与分层脱敏

- **可信来源绑定与精确边界恢复**：`attachment_sources.py` 在 `on_waiting_llm_request` 中观察真实消息与引用组件的宿主机落盘结果，并在 `on_llm_request` 中将来源与原始额外内容块序号绑定到原始宿主请求（兼容 AstrBot 4.24 省略 Provider 对话 ID、无正文附件首段、以及回退候选的模态转换）；辅助调用无法抢先消费，普通正文与 RAG 中的文本通知绝不授予文件读取权限。`attachment_notices.py` 与 `attachment_history.py` 按会话/对话维护纯内存、有界（最多 256 条通知 / 262144 字符 / 256 条消息观察）的脱敏索引，按渲染视图与持久化视图唯一顺序恢复结构化或折叠历史中的精确通知边界；索引不参与指纹、不保存额外正文，且在关联通知淘汰或 Provider 关闭时立即失效清理。
- **群聊主动回复附件补全**：插件核对内置请求来源、原生轮次、发送人和会话，仅在渲染原消息时补齐直发与一级引用的附件；补充内容不写入宿主历史，也不计入暖会话指纹。引用图片须已由 AstrBot 预处理并保存在宿主临时目录内，与本轮其他图片共用读取权限与数量上限。若音视频组件仅有远程地址，插件先校验权限再按第 3.2 节规则直连下载（音频由 AstrBot 的 `ensure_wav` 转换），在给出读取提示前核验本地文件的大小、格式与适用时长上限。
- **纵深校验、单轮副本与并发租约**：`attachments.py` 通过 `get_astrbot_temp_path()`（与 4.30 原图模块解耦，支持 `4.24–4.30+`）校验宿主 `temp` 根目录及逐级路径的软链/Junction 与 UNC 属性，在工作线程执行元数据、魔数/文本采样与独立于时长上限的 WAV 容器完整性校验（并在副本上复检），采用纯 Python 容器头优先 + 可选 `ffprobe`（5 秒超时、受单轮时间预算与 `max_attachments_per_turn` 探测次数上限约束）探测时长。合规附件由 `TurnAttachmentManager` 按 64 KiB 分块懒复制到 `media_sessions/<scope>/turn_<token>/att_<n>_<digest><ext>`，复用会话读权限；进程池持有线程安全的实时目录租约，`MediaCacheManager` 原子协同避让活跃轮次并回收超龄孤儿目录；`runner.py` 在成功、异常、重试、流式关闭与重复取消全路径中等待句柄和探测进程退出后再删除副本。
- **媒体正文交付**：当本轮含附件、暖会话之前接触过媒体，或 Bridge 在中途返回图片时，插件会缓冲后续正文并整段脱敏；如果切换前已经流式发出部分文字，终态会先补发尚未交付的脱敏后缀（`is_chunk=True`），再提交完整答复（`is_chunk=False`）。非流式过渡句按上节规则检查，CLI 错误文案在交付前也会经过脱敏。
- **结构化分层脱敏（`media_sanitizer.py`）**：按「① 合法 JSON 双引号字符串字面量（`json.loads` 解码 → 脱敏 → `json.dumps` 写回） → ② Markdown 链接边界（保护完整外链、剥离本地媒体链接） → ③ 已知 `media_sessions` 根目录精确匹配 → ④ 无引号自由文本兜底」四层正向处理，遵循**结构化语法优先保真、无引号裸文本隐私优先**的契约，统一覆盖图片与 `turn_*/att_*` 副本路径、相对路径及含特殊字符的本地目录。

---

## 会话权限策略

- **存储与管理页**：`main.py` 为当前插件实例加载 `PermissionStore`，并将不可变快照共享给运行配置。管理页的状态读取、目录、预览和保存由 `permission_web.py` 承接，并沿用宿主传入的 Dashboard 身份。写入操作串行执行：先比对修订号，再依次校验新副本与主文件，最后原子替换 `permissions.commit`；插件卸载后旧回调会拒绝写入。该存储机制假定同一插件数据目录只有一个写入进程。
- **来源解析与图说短路**：`permission_source.py` 从活动消息作用域或可信事件获取会话来源，再反查 AstrBot 基础配置 ID，裸 `session_id` 不用于授权。图说和压缩可以继承会话来源，但仍按无状态请求处理；由于 AstrBot 4.30.3 缺少图说任务标签，插件会对宿主直接调用的 `GroupChatContext.get_image_caption` 做禁图短路——这种调用栈识别只用于提前跳过被禁任务，绝不能用来增加权限。
- **预览与运行时执行**：`permissions.py` 同时支撑预览和运行时。每次请求在等待会话锁之前捕获一次策略快照，从模型和插件的能力上限中扣除受限项；真正执行时仍会检查工具来源与宿主授权。进程复用兼容判断基于实际生效的 settings、媒体目录和工具集（关闭再开启图片会切换媒体目录，但既有文字历史仍可重放）。图片在接收时计数，Bridge 回图与本轮输入共用额度；明确权限拒绝时优先保留模型自然回答，仅在普通对话空回复时返回短提示。
- **禁搜校验机制**：禁搜不设模型白名单，按可执行文件身份缓存版本探测结果，版本差异仅打印告警。`search_guard.py` 生成内部主 Agent 白名单和拒绝 Hook：冷启动先核对 `init.agent` / `init.model` / `init.cwd`，每次写入前复核定义文件，任一步失败都会拦截而不发送聊天内容。由于 `init.tools` 包含全局工具，不能拿它独立核实最终工具名单。详见[禁搜限制与恢复说明](configuration.md#session-permissions)。

## Bridge 的会话与权限

### 原生轮次追踪与插话（Steering）校验

在 AstrBot 4.30.3 中，追加消息进入 Runner 后只保留文字。[`native_turn.py`](../agy_provider/native_turn.py) 会在 AGY 主轮次开始时记录当前 Runner 与会话，并在不改动宿主类和磁盘文件的前提下，临时包装这一轮实例的 `steer` 方法来核对被接受的追加输入（即使未开启 Bridge 也会执行，轮次结束即恢复）。同一发送人追加文字时，核验通过即可继续沿用首条消息的附件来源。

每次重入或重新生成都会校验 Provider、会话、对话 ID 和本轮中止信号：只有已消费的追加票据与观察到的同一发送人回执逐项匹配（每组票据仅可领取一次），才会重新绑定原授权范围内仍可用的工具；一旦缺少证据或出现混合发送人，插件会保留已核实的会话标识，但关闭本轮 Bridge。缺少原生轮次信息的旧版宿主则继续沿用一次性绑定。

### 进程凭据与槽位隔离

`agy` 在托管工作区内启动 `astrbot_bridge` stdio 适配器，用一次性凭据向 `127.0.0.1` 回环服务换取进程凭据。每轮调用绑定原始事件、宿主工具集和截止时间，交付终态前即撤权；正常交付后的流式 `aclose()` 会保留暖进程。同群换人发言时会更新轮次绑定；若空窗期内收到已鉴权的工具调用，该槽位会被永久标记污染，下一轮强制更换进程与凭据（空窗期的 `tools/list` 与 `ping` 不影响复用）。

### 工具筛选、回复审核与群聊策略

- **通用过滤与审核**：每次调用依次检查 Bridge 白名单、本轮宿主可见工具和工具类别，再按当前发言人校验宿主权限。支持文本、JSON、会话图片及工具逐次 `yield` 的消息；开启回复审核时，受控发送路径会把文本交回主回复（第三方工具若在自身代码里直接调 `event.send()` 会绕过审核）。外部 `MCPTool`、`HandoffTool`、后台工具、停用工具及未知 `_wrapped` 代理一律屏蔽，WebChat `ViewResult` 不在桥内渲染。
- **群聊策略与执行上下文**：群聊每次调用会按优先级读取宿主策略——依次为资源键的 `permission`、旧配置 `tool_permissions["_default"][tool_name]` 和 manager 默认策略（AstrBot 4.29.4 使用 `sp.global_get` 与两参数权限检查，4.30.3 保留资源权限检查）。宿主 `admin` 工具即使发言人是管理员也一律拒绝；读取策略失败直接拒调；早于工具权限机制的宿主沿用本轮工具集检查。通过校验后，工具以真实发言人的原始事件和运行上下文执行；权限拒绝统一返回固定文案，不透传宿主错误里的发言人 ID。`get_group_message_history` 与第三方本地工具走同一路径，但工具内部是否自行判断身份、读取个人数据或扩大操作范围，无法仅凭宿主策略识别。

### 托管工作区凭据隔离与旧快照迁移

- **按需使用启动器（`native_stdio_launcher.py`）**：托管工作区中，仅含非空 `env` 字典的本地 stdio MCP 会走启动器——快照只存原配置路径、服务器名、启动配置摘要及 CLI 行为字段，启动时再从原配置读取 `command` / `args` / `env` 并只注入对应服务器；`disabled`、工具筛选、超时、`cwd` 及插件变量占位符仍交由 CLI 处理，脚本与插件资源按原快照方式复制。原配置变动会生成新摘要并重建暖进程，旧引用遇到配置变更会拒绝启动。无 `env`、空或 `null` `env` 的本地 stdio 及远程 MCP 仍由 CLI 原生启动，其配置（含写在 `command`/`args` 中的凭据、远程 Authorization 或 OAuth 密钥）依然会写入快照。
- **旧快照即时迁移**：插件初始化时（即使 Bridge 关闭）会在任何对话前执行一次旧快照迁移：若托管目录 `workspace_bridges/wb_[0-9a-f]{16}` 的 `.agents/mcp_config.json` 含 `astrbot_bridge` 且存在未使用启动器的非空 `env` 本地 stdio，会立即退休（识别不依赖旧 Python 或插件绝对路径；活跃或待启动引用在释放后重试）。普通清理直接按目录修改时间与原有 TTL 回收，无需核对内容摘要或媒体目录。符号链接/Junction 目录不回收；即时迁移也跳过含链接的配置树。原工作区与原始密钥配置保持不变。

### 同进程信任域与群聊安全边界

同一 `agy` 进程下放行的本地 stdio MCP 可能继承子进程环境，属于同一信任域，因此只应放行可信程序。

> **群聊安全边界**：同一群聊里的成员共用同一个暖进程。宿主收到请求时只能按当前活跃发言人校验权限，无法验证这笔调用最初源自哪一轮——上一轮延迟到达的请求有可能以当前成员的身份执行（该风险尚未量化）。建议仅放行读取当前群共享数据的只读工具，切勿放行会按个人身份访问数据、归属任务、主动发消息、写入文件或执行命令的工具；添加第三方工具前请先核实其实际行为。

## 4. 已知限制与设计取舍

- **宿主工具入口**：Provider 会剥离原生 `tool_use` 模态，仅保留文本和可选的图像输入。要让 `agy` 调用 AstrBot 工具，请开启 MCP Bridge，并将工具加入对应的私聊或群聊白名单。
- **动图处理差异**：直接发送的动图沿用 AstrBot 4.30+ 的 3×3 关键帧拼贴（多帧语义更完整）；QQ 合并转发中的动图当前按原 `.gif` 传入，`agy` 仅渲染首帧（多帧拼贴或转短 MP4 已列入后续规划）。
- **无状态调用不进暖池**：图说、上下文压缩与连通性测试始终按一次性无状态进程运行，保证低内存占用与零状态污染。

---

相关文档：[快速开始](getting-started.md) · [按场景配置](usage.md) · [常见问题](faq.md) · [配置参考](configuration.md) · [更新记录](../CHANGELOG.md)
