<p align="center">
  <strong>中文</strong> · <a href="CHANGELOG_en.md">English</a> · <a href="README.md">返回主页</a>
</p>

# 更新记录

本文件记录 `astrbot_plugin_agy_cli` 的主要版本变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，并遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

---

## [Unreleased]

### 后续规划（Roadmap）
- 优化高频无状态图说（`provider_ltm_settings.image_caption_provider_id`）的子进程启动开销（如单模型并发上限覆盖、可选轻量无状态复用池或小表情包节流）。
- 为 QQ 合并转发中的动图增加 3×3 关键帧拼贴或短 MP4 封装，改善多帧动态画面理解。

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
