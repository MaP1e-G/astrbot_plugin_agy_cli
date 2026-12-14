<p align="center">
  <strong>中文</strong> · <a href="en/configuration.md">English</a> · <a href="../README.md">返回主页</a>
</p>

# 配置参考

插件面板的全局配置和模型卡片中的单模型配置决定能力上限。保存插件配置会触发热重载。独立的[会话权限策略](#session-permissions)可按 AstrBot 配置文件进一步收紧上限，保存后从下一次请求生效。

<a id="session-permissions"></a>

## 会话权限策略

**入口**　打开左侧「扩展功能 → AGY CLI」。插件齿轮弹窗只显示全局配置。若插件已启用但侧栏没有入口，请检查安装路径。AstrBot 4.30.3 会忽略解析后位于插件目录之外的页面，包括指向外部仓库的 Windows 目录联接（Junction）。联调时可将插件运行文件复制到 `data/plugins/astrbot_plugin_agy_cli/` 实体目录，重载插件并刷新控制台。请先保留原联接，移至插件目录之外，避免在联接上直接覆盖安装 ZIP。

> **禁搜的适用条件**　纯文字、图文模板默认禁止 agy 原生搜索。当前需使用 Windows 的 `agy.exe`、明确指定模型、禁止网页读取、未启用 CLI 沙箱且工作区没有自定义 `.agents/hooks.json`。请保留部署所需的沙箱与自定义 Hook。新模型无需加入白名单。已实测 agy 1.5.30，版本不同或无法读取版本号时仅在 AstrBot 日志告警。
>
> 「生效预览」只检查静态配置。冷启动时，插件会在发送聊天内容前核对 CLI 报告的内部 Agent、模型和工作目录。实际模型必须与请求指定的型号一致。每次发送前还会核验 Agent 定义及 Hook 文件。校验失败会暂停该轮聊天。若未来 CLI 保持启动协议却改变工具筛选或 Hook 行为，这些检查可能无法发现。升级后建议用测试会话复核禁搜效果。
>
> 插件只将所需的原生读取工具加入内部 Agent 白名单，并用 Hook 拒绝 `search_web`。CLI 不提供可独立核实的最终工具清单。实测 agy 1.5.30 搭配 `gemini-4-hydrogen-high` 时，即使白名单为空，模型仍列出 `manage_task`。插件未单独限制该工具，实际执行能力未经验证。
>
> 单独的 Hook 异常退出也可能放行搜索。选择「继承」会允许原生搜索。禁止网页读取只限制直接读取链接。两项都无法禁止获准的第三方工具自行联网。

1. 在 AstrBot 中将群聊或私聊映射到基础配置文件。在「扩展功能 → AGY CLI」新建策略。空白策略全部继承。**纯文字聊天**关闭联网、两类工具和全部媒体，**图文聊天**在此基础上继承图片理解，**联网问答**只继承网页读取与搜索。前两项默认触发上述禁搜限制。模板只用于初始化。
2. 在「配置绑定」中选择各配置的策略和全局兜底。绑定按 ID 匹配，复制或同名重建的配置默认未绑定。未绑定、来源失效和无法识别来源的直调使用兜底。兜底留空则沿用模型与插件设置。已绑定的策略单独生效。复制策略不会复制绑定，删除时需明确处理所有引用。
3. 打开「生效预览」，选择模型、配置文件、群聊或私聊。可模拟未绑定策略，预览不会调用模型。点击「保存全部」前核对受影响的配置。多个页面同时编辑时，旧草稿会被保留在当前页，请先记下改动再重新载入。

| 控制项 | 生效方式 |
| --- | --- |
| 网页读取、联网搜索 | 分别继承或禁止。禁搜的当前限制见上文 |
| 原生 MCP 服务、AstrBot Bridge 工具 | 分别与模型可用名单取交集，空名单全部禁止。群聊与私聊共用策略名单，仍受各自的模型名单和宿主权限限制。原生 MCP 即使继承也只放行已发现且来源唯一的服务。来源变更后，旧记录保留但不生效。可在同一草稿中移除旧记录并重新选择，再统一保存。复制策略时会提示跳过的不可用项 |
| 图片理解、每轮图片数量 | 当前输入和 Bridge 回图共用额度，转发图片另有子上限。历史按原轮单独计算。宿主拆成多次独立请求的图说分别计数。关闭后保留既有文字描述 |
| 视频及音频读取、各自大小与时长 | 分类开关独立。数值留空继承，大小单位 MiB，秒数 0 表示本层不加限制。指定有限时长但无法核验时跳过该附件 |
| 文件读取、单文件大小、扩展名、每轮非图片附件数量 | 格式取交集，空集合不读取文件。各类大小、数量和非零时长取较小上限 |

**边界与恢复**　AstrBot 4.30.3 已测试宿主分发适配器与图说。4.29.4 验证了基础加载与页面 SDK 交互。4.24.0 缺少管理所需的鉴权接口，可加载 Provider 并执行已有策略，页面仅提示升级。无可靠会话来源时使用兜底，无状态调用不接入 Bridge。连接测试跳过会话绑定，但配置无法恢复时仍会停止。策略只约束此 Provider，其他 Provider、宿主回退和第三方工具的内部行为不在范围内。

备份时一起保留插件数据目录下的 `permissions/` 和 `permissions.commit`。插件在启动、读取管理页状态和保存时核对磁盘记录，聊天沿用内存快照。主文件损坏时只接受与提交标记修订号和摘要一致的副本。页面提示副本恢复时，核对后保存即可修复。发生保存冲突时先核对草稿，再重新载入。

如果找不到可验证的副本，插件会暂停向 AGY CLI 发送新请求。请先保留故障文件，再恢复同一次备份并重载，或在管理页明确重建。全部记录被删除后重启会被视为首次安装，降级到旧版也会失去策略保护。

---

## 1. 插件级全局配置

插件配置在 AstrBot WebUI 中按 **7 个折叠分组**组织（首个基础分组默认展开，其余 6 个专题分组默认收起，按需展开）。插件加载时会将仍受支持的旧版扁平配置自动迁移至分组结构。

> **从 v1.2.0 或更早版本升级**　插件已移除自定义 agy Agent 选择。原先由该 Agent 提供的提示词和工具限制将失效。如果依赖这些限制，请在升级前核对模型和 AstrBot 的工具权限。AstrBot 人格与自定义 Agent 文件均保持原样。
>
> 插件迁移时会清理旧的全局 `agent` 和 `cli_runtime.agent`。单模型 `custom_extra_body.agent` 会被忽略，插件不会改写宿主保存的模型配置。非空旧值会触发日志提醒，移除模型额外请求体中的该字段可避免下次加载时重复提醒。

### 运行环境与模型默认（`cli_runtime`，默认展开）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `executable` | `string` | `"auto"` | `agy` 可执行文件路径。填 `"auto"` 时自动搜索 `PATH` 与 Windows 默认安装路径 `%LOCALAPPDATA%\agy\bin\agy.exe`；也可填绝对路径。 |
| `workspace_dir` | `string` | `""` | `agy` 子进程固定工作目录（`cwd`）。留空时默认使用 `<plugin_data_dir>/workspace`。根目录仅允许 `.media_cache` 与 `.agents`，不得指向 AstrBot `data/` 或其他业务目录。 |
| `default_effort` | `string` | `""` | 全局默认思考强度（`--effort`），可选 `""`（跟随模型默认）、`low`、`medium`、`high`、`xhigh`、`max`。模型名自带后缀或模型不支持 `--effort` 时会自动兼容与回退。 |

### 安全权限与原生 MCP（`security_and_mcp`）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enable_url_read` | `bool` | `true` | 开启时在 `--settings` 中放行 `read_url(*)`；关闭时显式拒绝 `read_url(*)`。单模型可通过 `custom_extra_body.enable_url_read` 覆盖。 |
| `enabled_mcp_servers` | `list[string]` | `[]` | 全局默认最小权限 MCP 白名单。留空时对未设置单模型覆盖的模型通过 `mcp(*)` 拒绝全部来源的 MCP；非空时逐项填写纯服务器名（如 `memewiki`、`google_lens`，内置插件来源格式为 `<plugin-name>_<server-name>`），**无需中括号或引号**。单模型可通过 `custom_extra_body.enabled_mcp_servers` 覆盖；若需全局彻底停用全部 MCP，须同时清除各单模型的非空覆盖。详情见 [MCP 扩展指南](../mcp_servers/README.md)。 |
| `disable_slash_commands` | `bool` | `true` | 开启时向 `agy` 传递 `--disable-slash-commands`，防止用户输入或模型触发 CLI 内置斜杠指令。 |
| `sandbox` | `bool` | `false` | 开启后向 `agy` CLI 传递 `--sandbox`。启用前请确认宿主机环境支持 `agy` 原生沙箱。 |

### AstrBot 工具 MCP Bridge（`mcp_bridge`）

| 插件选项 | 默认值 | 行为 |
|---|---|---|
| `bridge_enabled` | `false` | 总开关。关闭时所有模型均停用 Bridge。 |
| `enabled_bridge_tools` | `[]` | 有状态私聊允许的宿主工具名。 |
| `bridge_allow_group_chat` | `false` | 群聊独立开关，须同时开启 `bridge_enabled`。 |
| `enabled_group_bridge_tools` | `[]` | 有状态群聊允许的宿主工具名，可填写内置或第三方群工具，例如 `get_group_message_history`。 |
| `bridge_tool_timeout_seconds` | `60` | 单次工具调用的秒数上限，范围 `5..300`。排队时间计入上限，也受本轮剩余时间和工具自身超时约束。 |

模型在 `custom_extra_body` 中分别用 `enabled_bridge_tools` 与 `enabled_group_bridge_tools` 覆盖对应名单。省略字段时继承该类会话的全局名单，显式 `[]` 清空该模型对应的名单。工具名去重与排序后用于暖进程配置签名。图说、压缩和无状态请求沿用原生 MCP 配置。`astrbot_bridge` 是插件托管的保留名，原生 MCP 使用 `enabled_mcp_servers`。

宿主标为 `admin` 的工具对所有群成员均被阻止。工具内部若根据身份读取个人数据或扩大操作范围，管理员需自行核实其行为。用 `/agy tools` 查看名单、当前策略与高风险提示。[权限与信任范围](architecture.md)

> 同群成员共用暖进程。宿主按收到请求时的活跃发言人校验权限，无法验证请求最初属于哪一轮。上一轮的迟到请求可能以当前成员身份执行，风险尚未量化。建议仅放行当前群共享的只读工具。请勿放行会按个人身份访问数据、归属任务、主动发送、写入文件或执行命令的工具。添加第三方工具前，请核实其实际行为。

### 交互体验与媒体缓存（`interaction_and_media`）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `send_pre_tool_progress` | `bool` | `true` | **工具前即时先发过渡句**。仅在**关闭 AstrBot 流式输出**且**未开启 AstrBot 回复内容审核（`content_safety.also_use_in_response`）**时生效；单轮最多先发 2 次，自动按宿主 `reply_with_quote` 决定是否引用原消息，并从最终答复中自动去重。 |
| `media_cache_max_files` | `int` | `400` | 媒体缓存目录最多保留的图片文件数量（最小 `1`），超出后按 `mtime` 淘汰旧文件。 |
| `media_cache_max_bytes_mb` | `int` | `300` | 媒体缓存目录最大磁盘占用上限（MiB，最小 `1`），超出后按 `mtime` 淘汰旧文件。 |

### 进程池、并发与熔断（`pool_and_reliability`）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `max_warm_processes` | `int` | `6` | 按 `(provider_id, session_id)` 缓存的最大常驻暖进程数（最小 `1`），超出后按 LRU 淘汰最久未使用的空闲会话。 |
| `max_turns_per_session` | `int` | `80` | 单个暖进程累计最大续聊轮次（最小 `1`），达到上限后下一轮自动平滑重建新进程。 |
| `idle_ttl_seconds` | `int` | `1800` | 暖进程空闲回收秒数（默认 30 分钟，`0` 表示不按空闲时间自动回收）。 |
| `max_concurrent_requests` | `int` | `3` | 同时执行的 `agy` CLI 请求最大并发数（最小 `1`），用于保护本机资源与降低上游限流风险。 |
| `empty_reply_retry` | `bool` | `true` | 开启后，仅在「有状态暖会话 + 真无正文空回复 + 未发过流式分片 + 未触发权限拒绝」时自动执行最多 1 次追问。无状态直调绝不追问。 |
| `rate_limit_cooldown_seconds` | `int` | `60` | 触发 `429` / `quota` / `rate_limit` 错误后的熔断冷却秒数（最小 `0`）。冷却期内新请求快速失败，不向 CLI 写入。 |
| `fatal_error_pause_seconds` | `int` | `600` | 触发 `403` / 认证失效 / 账号封禁等致命错误后的熔断暂停秒数（最小 `0`）。 |

### 本地调用日志与观测页（`call_log`）

打开一条新调用的详情，在 **权限与能力** 中查看该请求使用的策略名称、来源和修订号，以及图片、网页、搜索和附件的权限。禁搜请求会显示启动校验或暖进程复核结果。原生 MCP 白名单、Bridge 候选工具和 Agent 工具白名单反映插件为本轮配置的能力。CLI 没有提供最终工具定义清单。要确认调用是否发生及其结果，请看下方的工具轨迹。

- **图片统计**覆盖本次渲染的直传与引用图片、重放的历史图片、去重后的 QQ 转发图片和 Bridge 回图。收到数等于放行数加拦截数。放行表示插件允许加载，加载失败的图片计入放行数，另列失败数。计数无法证明模型已读图。群聊图说和主对话是独立请求，分别计数。
- **本机日志**会保存策略名称。关闭 `call_log_record_tools` 后，快照只显示工具数量。发送前拦截的记录也省略工具名称。每类名单最多记录 64 项，每个名称最多 128 个字符。
- **旧记录**保留渲染前的原始图片项数量。页面不会用当前策略补填旧请求的权限或放行结果。

| 配置项 | 类型 | 默认值 | 校验范围 / 回退 | 说明 |
|---|---|---|---|---|
| `call_log_enabled` | `bool` | `false` | boolean | **总开关**：开启后异步落盘记录每次 `agy` CLI 调用详情（`<plugin_data_dir>/logs/call_logs.db`，SQLite WAL）并启动本机只读 Web 观测服务；关闭时**不创建/写入数据库，不监听任何端口**，热路径零额外采集开销。 |
| `call_log_port` | `int` | `18765` | `1024..65535`（非法回退 `18765`） | 本机 Web 观测页监听端口。绑定地址硬编码为 `127.0.0.1`，绝不监听 `0.0.0.0`。 |
| `call_log_record_prompt` | `bool` | `true` | boolean | 子开关（仅总开关开启时生效）：记录实际发送给 `agy stdin` 的完整 Prompt 原文（不打码）及单行摘要预览。关闭时不落盘 Prompt 原文（`stdin_prompt=None`、预览为空），仅保留字数统计。 |
| `call_log_record_response` | `bool` | `true` | boolean | 子开关（仅总开关开启时生效）：记录模型最终回复正文、工具前过渡句及摘要预览。关闭时不落盘回复文本，仅保留字数统计。 |
| `call_log_record_tools` | `bool` | `true` | boolean | 子开关（仅总开关开启时生效）：记录内部工具/MCP 调用轨迹（工具名、MCP server、状态、参数/报错摘要、耗时）与本轮 `stderr` 日志行。关闭时不落盘轨迹详情与 `stderr`，但仍保留轻量计数（工具调用次数与错误数）。 |
| `call_log_record_thinking` | `bool` | `true` | boolean | 子开关（仅总开关开启时生效）：记录模型输出流中的 `thinking` / `reasoning` 文本。关闭时不落盘思考内容。 |
| `call_log_record_raw_contexts` | `bool` | `false` | boolean | 子开关（仅总开关开启时生效）：额外记录 AstrBot 传入的规范化 `system_prompt` 与完整 `messages` 快照（图片仅存摘要与截断 URL，不存 base64 大对象）。默认关闭以节省磁盘空间。 |
| `call_log_max_records` | `int` | `2000` | `>= 50`（非法回退 `2000`） | SQLite 日志库最多保留的记录条数，超出后按最新优先自动清理最旧记录。 |
| `call_log_retention_days` | `int` | `14` | `>= 0`（非法回退 `14`；`0` 表示不按天数过期） | 日志最大保留天数，超出后自动清理过期记录；设为 `0` 时仅按 `call_log_max_records` 条数上限清理。 |

在观测页选择 **权限拦截**，可查看发送前被拦截的请求和因策略跳过的群聊图说。输入 `search_init` 可查禁搜启动校验失败，输入 `revision=3` 可查该修订号相关记录。即使开启原始上下文记录，拦截条目也只保留模型、服务商、原因、策略修订号和时间等诊断信息，省略会话标识、消息内容和 CLI 输出。拦截计入总请求数，计算成功率、冷暖统计和平均耗时时排除。已经发送给模型并得到正常回答的请求仍按原有规则记录。

> **运行行为、隐私与安全说明**：
> - **总开关与子开关联动**：`call_log_enabled` 为 `false` 时，所有子开关均不触发数据采集或落盘；开启总开关后，可通过各子开关精细控制是否保存 Prompt/回复/工具/思考/原始上下文等敏感或大体积字段。
> - **仅限本机只读访问（`127.0.0.1`）**：观测页与接口硬编码绑定 `127.0.0.1`，仅允许 `GET`/`HEAD` 只读请求，校验 `Host` 请求头防 DNS Rebinding，并禁用通配 CORS；由于开启后可能原样保存用户 Prompt 与模型回复（不打码），请勿将其通过反向代理直接暴露至公网或不可信局域网。
> - **端口冲突与故障隔离**：若指定端口被占用，插件仅记录警告并在 `/agy status` 中提示 `web failed`，不会阻断插件启动或正常对话；热重载或关闭插件时会自动释放端口与 SQLite 文件句柄。
> - **配置签名隔离与插件重载行为**：`call_log_*` 字段**不**计入 `compute_config_sig()`（因此运行期内存配置更新不会使暖会话的配置指纹失效）；但请注意，在 AstrBot WebUI 中保存插件配置会触发宿主执行完整插件重载（`Main.terminate()` → `Main.initialize()`），该过程会重建托管的 Provider 实例及其暖进程池。

---

### 多模态附件读取（`multimodal_attachments`）

| 配置项 | 类型 | 默认值 | 校验范围 / 回退 | 说明 |
|---|---|---|---|---|
| `enable_video_read` | `bool` | `true` | boolean | 启用当轮直发/引用视频附件读取。 |
| `max_video_mb` | `int` | `20` | `1..200`（非法回退 `20`） | 单个视频大小上限（MiB）。 |
| `max_video_seconds` | `int` | `120` | `0..3600`（非法回退 `120`；`0` 关闭时长校验） | 单个视频时长上限（秒）。 |
| `enable_audio_read` | `bool` | `true` | boolean | 启用当轮直发/引用音频与语音附件读取。 |
| `max_audio_mb` | `int` | `10` | `1..100`（非法回退 `10`） | 单个音频大小上限（MiB）。 |
| `max_audio_seconds` | `int` | `180` | `0..3600`（非法回退 `180`；`0` 关闭时长校验） | 单个音频时长上限（秒）。 |
| `enable_file_read` | `bool` | `true` | boolean | 启用当轮直发/引用 PDF 与纯文本/源码文件读取。 |
| `max_file_mb` | `int` | `5` | `1..50`（非法回退 `5`） | 单个文件大小上限（MiB）。 |
| `allowed_file_extensions` | `list[string]` | 见下（30 项） | 自动小写、去前导 `.`、去重；空列表禁用文件读取 | 允许读取的文件后缀白名单；同时支持 WebUI 列表项、逗号分隔字符串与粘贴 JSON 数组。 |
| `max_attachments_per_turn` | `int` | `4` | `1..20`（非法回退 `4`） | 单轮允许移交读取的非图片附件总数上限（同规范源路径去重），同时限制单轮时长探测次数。 |

默认文件扩展名（30 项）：

`txt, md, json, jsonl, yaml, yml, toml, csv, tsv, log, xml, html, css, js, ts, py, java, c, cpp, h, go, rs, sql, sh, ps1, ini, cfg, diff, patch, pdf`

> **运行行为、安全与兼容性说明**：
> - **来源授权与历史降级**：仅当轮真实消息/引用组件落盘的本地 `temp` 文件及显式 `audio_urls` 可授权读取（无正文附件同样支持）；正文与 RAG 中的文本通知仅脱敏降级，绝不授予文件访问权。宿主 `data/temp` 根目录若为符号链接或 Junction，附件读取会自动安全降级。历史重放始终渲染为安全中文占位，用户再次引用时作为当轮附件重新拷贝读取。
> - **原生格式、完整性与时长探测**：视频支持 `MP4 / MOV / WEBM / MPEG / MPG / AVI / WMV / FLV / 3GP / MKV`，音频支持 `WAV / MP3 / M4A / OGG / OPUS / FLAC / AAC / AIFF / AIF / WEBM / AMR`，文件支持 `PDF` 及白名单内纯文本/源码；原始 QQ `SILK` 与 Office 容器需上游转换。时长优先用纯 Python 解析容器头，缺失时可选调用 `ffprobe`（5 秒超时，共用服务商超时预算并响应中止），未知时长在大小与格式合规前提下宽松放行；WAV 容器完整性校验独立于时长上限，将 `max_audio_seconds` 设为 `0` 仍会拦截截断的 WAV。
> - **单轮即删、并发保护与整段脱敏**：合规附件按 64 KiB 分块流式复制到会话媒体目录下的单轮临时子目录，成功、异常、超时、重试、流式关闭与取消均会等待文件句柄与探测进程退出后立即删除，并通过实时目录租约防止并发图片缓存清理误删。涉及图片或附件上下文的轮次会自动缓冲正文至终态并做完整路径脱敏（覆盖流式输出与失败回复文案），同时保留正常的 HTTP(S) 外链。
> - **兼容性与配置签名**：兼容 AstrBot `4.24.0 ~ 4.30+` 与纯文本 Provider（附件读取完全由本组开关控制，不受 `modalities` 缺少 `"image"` 影响）。全部 10 项配置均**不**计入 `compute_config_sig()`，运行期内存更新不会使暖进程失效；在 WebUI 中保存插件配置会触发宿主常规完整插件重载。

---

## 2. AstrBot 服务商与单模型级配置

在 AstrBot 的 `agy_cli_chat_completion` 服务商或具体模型卡片中，可单独配置以下参数：

| 字段 | 作用范围 | 说明 |
|---|---|---|
| `model` | 单模型 | 传给 `agy --model` 的模型标识。支持自带思考挡位后缀（`-low` / `-medium` / `-high` / `-xhigh` / `-max`）。 |
| `modalities` | 单模型 | 运行期自动裁剪到 V1 支持范围（`["text", "image"]` 或子集，至少保留 `"text"`）。若手动设为纯 `["text"]`，插件会自动跳过 QQ 合并转发图片下载与原图还原，保留原始文本。 |
| `proxy` | 服务商 | HTTP/HTTPS 代理地址（如 `http://127.0.0.1:7897`），同时注入 `agy` 子进程环境与插件图片下载器。 |
| `timeout` | 服务商 | 单轮请求总超时秒数（默认 `180` 秒）。 |
| `custom_extra_body.effort`（或 `reasoning_effort`） | 单模型 | 覆盖全局 `default_effort`。当显式设置了覆盖项且模型名带后缀时，插件会自动剥离后缀再传 `--effort`，避免冲突。 |
| `custom_extra_body.enable_url_read` | 单模型 | 布尔值，覆盖全局 `enable_url_read`。 |
| `custom_extra_body.enabled_mcp_servers` | 单模型 | 字符串数组（或逗号分隔字符串），覆盖全局 `enabled_mcp_servers`。设为 `[]` 时不仅在 `--settings` 中写入 `mcp(*)` 拒绝规则，还会自动切到洁净的空 MCP 工作区（`workspace_nomcp`），彻底跳过工作区 MCP 子进程冷启动与握手开销——非常适合专门给群聊上下文图说（`provider_ltm_settings.image_caption_provider_id`）配置的轻量 `agy` 模型。 |

示例（AstrBot 单模型「自定义额外请求体 `custom_extra_body`」，例如群聊图说专用模型关闭 MCP 加速冷启动）：

```json
{
  "effort": "low",
  "enable_url_read": false,
  "enabled_mcp_servers": []
}
```

---

## 3. `--effort` 思考强度解析与回退规则

1. **单模型覆盖优先**：`custom_extra_body.effort` / `reasoning_effort` 优先于全局 `default_effort`。
2. **模型名后缀优先于全局默认值**：例如模型名为 `gemini-4-hydrogen-high` 且未设置单模型覆盖时，不再重复附加全局 `--effort`。
3. **自动兼容不支持的模型**：若使用全局 `default_effort` 时 `agy` 返回不支持 `--effort` 的错误，插件会在该模型上自动记录并回退重试（不带 `--effort`），不影响正常对话。

---

## 4. 与 AstrBot 宿主配置的联动行为

| AstrBot 宿主配置项 | 联动表现 |
|---|---|
| `provider_settings.streaming_response` | **推荐保持关闭（`false`）**。开启时走 `text_chat_stream()` 原生分片输出，会自动停用 `send_pre_tool_progress` 过渡句先发；当轮或所在暖会话涉及图片或附件时会自动切换为缓冲模式，在终态完成整段内部路径脱敏后再完整交付。 |
| `content_safety.also_use_in_response` | 开启（`true`）时自动暂停提前推送过渡句，确保完整回复进入 AstrBot `ResultDecorateStage` 审核；仅开启输入关键词审核（`internal_keywords.enable`）不影响过渡句。 |
| `platform_settings.reply_with_quote` | 过渡句先发时自动跟随宿主当前的引用回复开关（默认兜底 `false`）。 |
| `provider_settings.image_compress_options.max_size` | AstrBot 4.30+ 默认按最长边 `1280` 预压缩图片；本插件会自动从宿主 `temp` 安全还原未压缩静态原图（保留动图 3×3 拼贴），无需强行调大宿主上限即可看清超长截图。 |

---

相关文档：[快速开始](getting-started.md) · [命令说明](commands.md) · [MCP 扩展指南](../mcp_servers/README.md)
