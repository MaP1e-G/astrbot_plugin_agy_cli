# Intent: AstrBot 工具通用 MCP Bridge（V2）

- **状态**: 已确认（2026-12-08）
- **需求来源**: 维护者访谈（`interview-me`）、`CHANGELOG.md` Roadmap 与底层架构决策收敛。

## Statement of Intent

- **目标（Outcome）**：在 `astrbot_plugin_agy_cli` 内实现全自动托管的本地 MCP Bridge，通过仅监听 `127.0.0.1` 随机空闲端口 + 鉴权凭证的本地回环桥接服务，将 AstrBot 内置及第三方插件的本地 `func_tools`（`@filter.llm_tool()` 等）按显式白名单安全桥接给 `agy` 调用，同时保留既有独立 `stdio` MCP 不变。
- **使用对象（User）**：使用 `agy_cli_chat_completion` 的 AstrBot 管理员（负责按白名单放行与运维排错）及 QQBot 群聊/私聊终端用户。
- **动因（Why now）**：直接复用 AstrBot 生态中已安装的插件工具与内置函数工具（如群历史消息查询等），避免每增加一项能力都需要手动重写一个独立 `stdio` MCP Server。
- **验收标准（Success）**：
  1. **默认安全闸门**：Bridge 默认关闭、工具白名单默认全空（`默认全禁 + 显式工具名白名单`），支持单模型覆盖；无状态调用（图说、压缩、`test()`）强制不连 Bridge；每次 `tools/call` 均按本轮实际发言人的 `event` 实时校验宿主工具权限。
  2. **Layer 1 + Layer 2 全兼容，硬屏蔽 Layer 3**：完整兼容纯文本/JSON、多模态 `CallToolResult`（含图片）以及工具内 `yield event.*_result()` / `event.send()` 主动发送副作用（隔离并清理 `event.clear_result()` 防污染主回复）；硬屏蔽 `HandoffTool`、`is_background_task=True`、外部 `MCPTool` 与 WebChat `ViewResult`，并在中英文文档中清晰写明所有限制。
  3. **上下文捕获与执行器契约**：AstrBot `4.30+` 主路径通过 `@filter.on_agent_begin()` 捕获经人设与会话 `filter_tools()` 过滤后的真实 `ContextWrapper[AstrAgentContext]`（发生在 `modalities` 清空 `func_tool` 前），`4.24–4.29` 条件降级至 `on_llm_request` + `FunctionToolManager`；集中封装复用 `FunctionToolExecutor._execute_local()`，补齐参数 JSON Schema 校验、事件结果隔离与 `OnUsingLLMToolEvent` / `OnLLMToolRespondEvent` 工具前后钩子兼容。
  4. **凭证与轮次授权分离（保护暖池与并发隔离）**：将暖进程生命周期凭证与服务端内存级 Turn 授权注册表 `process_token -> ActiveTurnBinding(event, run_context, tools, deadline, cancel_event)` 拆开；凭证与轮次状态不纳入 `config_sig`，不破坏暖进程复用；每轮结束/超时/取消立即撤权并中止在途工具。
  5. **全自动托管、传输选型与运维可见性**：起草 Spec 前实测 `agy 1.5.25` HTTP MCP `${ENV}` 展开能力以确定直连 Streamable HTTP 还是轻量 `stdio` 转发适配器（Windows 下使用 `pythonw.exe`，关闭/无状态走 `workspace_nomcp` 跳过冷启动），并权衡 `notifications/tools/list_changed` 的必要性；在 AstrBot 控制台日志与 `/agy status` 输出当前 `127.0.0.1:<port>` 地址（绝不泄露 Token 明文）；新增 `/agy tools` 管理员指令列出当前可桥接工具名、来源插件、白名单状态及被硬屏蔽原因；热重载/卸载干净释放端口与会话状态。
- **约束条件（Constraint）**：零新增第三方运行时依赖；不破坏 V1 纵深安全红线（不传 `--dangerously-skip-permissions`、不污染 `workspace_dir` 洁净校验、不破坏暖进程池与 Call Logs Viewer）；Windows + QQBot 优先（代码保持兼容 Linux）；所有能力边界与限制必须同步写入中英文文档。
- **不在本版本范围（Out of scope）**：不桥接 AstrBot WebUI 挂载的外部 MCP（外部 MCP 继续由 `agy` 原生配置直连）；不删除或重构现有 `google_lens` / `memewiki` 独立 `stdio` MCP；不支持 Layer 3（`HandoffTool` 子 Agent 递归、`is_background_task` 异步唤醒、WebChat `ViewResult`）；不向公网/局域网暴露 Bridge 端口；不打开 `modalities` 中的 `tool_use`。

## Confirmed Architectural Directives（纳入下游 Spec 与实现节奏）

1. **上下文捕获分版本策略**：`4.30+` 主路径用 `@filter.on_agent_begin()`；`4.24–4.29` 降级用 `on_llm_request` + `FunctionToolManager`。
2. **双层凭证/授权模型**：暖进程凭证与 Turn 级内存授权解耦，不进入 `config_sig`。
3. **集中封装宿主执行器**：复用 `FunctionToolExecutor._execute_local()`，补齐参数 Schema 校验、`event.clear_result()` 隔离与工具前后钩子兼容。
4. **传输选型以 `agy 1.5.25` 实测为准**：支持 HTTP `${ENV}` 展开则直连 Streamable HTTP，否则使用 `stdio` 转发适配器 + 回环 HTTP Bridge。
5. **垂直切片实现节奏**：Spec 完整覆盖 Layer 1 + Layer 2 并硬屏蔽 Layer 3；实现按切片依次落地同步查询工具 → 发送副作用/图片结果 → 取消/重载/权限边界 → 真机验证。
