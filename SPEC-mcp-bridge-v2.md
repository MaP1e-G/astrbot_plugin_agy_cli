# Spec Delta: AstrBot 工具通用 MCP Bridge（V2）

- **Status**: approved (rev5, 2026-12-09 — 独立群聊名单与宿主管理员策略上限)
- **上游意图**: [`docs/intent/mcp-bridge-v2.md`](docs/intent/mcp-bridge-v2.md)
- **基础规格**: [`SPEC.md`](SPEC.md)（继承所有技术栈、零外部运行依赖、Windows 兼容与安全红线约束）
- **关联增量**: [`SPEC-call-logs-viewer.md`](SPEC-call-logs-viewer.md)（零冲突共存，Bridge 工具调用自动进入 `tool_events` 观测链路）
- **建议目标分支**: `feat/mcp-bridge-v2`

---

## 1. Objective

在 `astrbot_plugin_agy_cli` 中新增全自动托管的本地 MCP Bridge（V2），使 `agy` CLI 能够按**默认全禁 + 显式工具名白名单**安全调用 AstrBot 生态中的本地函数工具（包括第三方插件注册的 `@filter.llm_tool()` 以及 AstrBot 内置动态工具如 `get_group_message_history`、`future_task` 等），同时：

1. 完整保留 V1 的纵深安全红线（`modalities` 仍剥离 `tool_use`、绝不传 `--dangerously-skip-permissions`、隔离工作区洁净度校验、暖进程池增量复用）；
2. 完整保留既有独立 `stdio` MCP（`google_lens`、`memewiki`）及用户主工作区 `.agents/mcp_config.json` 与 `.agents/plugins/` 不被篡改；
3. **Layer 1 + Layer 2 全兼容**（纯文本/JSON、`structuredContent`、`isError`、多模态 `CallToolResult` 含图片、`yield event.*_result()` 连续多段发送与 `event.send()` 副作用），**硬屏蔽 Layer 3**（`HandoffTool`、`is_background_task=True`、外部 `MCPTool`、WebChat `ViewResult` 及未知 `_wrapped` 代理），并将全部能力边界与风险说明清晰写入中英文文档。

---

## 2. Verified Technical Facts（实测核验）

以下事实均实测核对自本机 `agy.exe 1.5.25` 与本地 `AstrBot 4.30.3` 源码，作为本 Spec 的硬性依据：

1. **`agy 1.5.25` HTTP MCP 配置与 `${ENV}` 展开实测**：
   - `agy mcp add --type http` 生成的 JSON 字段为 `serverUrl` 与 `headers`；
   - **实测结果**：工作区 `.agents/mcp_config.json` 中使用 `"serverUrl": "http://127.0.0.1:${PORT}/mcp"` 时，`agy 1.5.25` 未发起任何请求（`RECEIVED COUNT: 0`）；改为字面量 `serverUrl` + `"Authorization": "Bearer ${TOKEN}"` 后，请求头收到未展开的字面量 `"Bearer ${TOKEN}"`。
   - **架构拍板**：V2 采用 **轻量纯标准库 `stdio` 转发适配器（`mcp_servers/astrbot_bridge_adapter.py`，Windows 下经 `pythonw.exe` 运行防弹黑框）+ 插件进程内回环 HTTP Bridge（`127.0.0.1:0` 自动空闲端口）**。静态配置不含动态端口和 Token，不污染 `mcp_sources_hash` / `config_sig`。
2. **AstrBot 工具装配、钩子真实时序、权限包装与副作用发生点实测（`4.30.3`）**：
   - `astrbot/core/astr_agent_runtime/main_agent/builder.py:133-185, 234-269`：内置工具（`GetGroupMessageHistoryTool`、`FutureTaskTool`、`SendMessageToUserTool`、`KnowledgeBaseQueryTool` 等）由 `build_main_agent()` 结合人设、`plugins.filter_tools(event, req.func_tool)` 与会话类型动态装配进 `req.func_tool`。**真实触发顺序为：`EventType.OnLLMRequestEvent`（第 235 行） → `create_native_runner()`（第 255 行） → `ToolLoopAgentRunner.reset()` 保存 `self.run_context.tools = request.func_tool`（第 352 行） → `on_agent_begin(self.run_context)`（第 1212 行）**，早于 `_func_tool_for_provider()`（第 923 行）按 `modalities` 清空 `func_tool`。`AstrBot >= 4.29.0` 即已导出 `filter.on_agent_begin` / `filter.on_agent_done`。
   - `astrbot/core/provider/func_tool_manager.py:215-289, 418-475`：`FunctionToolManager` 将插件与 MCP 工具包装为 `_PermissionGuardedTool`（持有 `_wrapped`、`_mgr`、`resource_ref`），**未复制底层的 `is_background_task` 属性**，且其 `call()` 对装饰器异步生成器会消费到最后一项（`last = item; return last`），导致连续多次 `yield` 的前项丢失。
   - `astrbot/core/astr_agent_runtime/tool_executor.py:622-676`：`FunctionToolExecutor._execute_local()` 在向调用方 `yield` 之前就已对 `ViewResult` 调用 `emit_view()`、对 `None` 调用 `event.send()`。
   - `astrbot/core/agent/runners/tool_loop_agent_runner.py:1562-1570`：宿主支持仅含 `structuredContent`（`content` 为空）的 `CallToolResult`，并保留 `isError` 失败标志。

---

## 3. Current Behavior vs. New Behavior

### Current Behavior（`SPEC.md` V1）
- `AgyCliProvider` 运行期钳制 `modalities` 至 `["text", "image"]`，剥离 `tool_use`，不接收也不调用 AstrBot `func_tool`。
- `agy` 仅能调用配置在 `.agents/mcp_config.json`（及全局/CLI 插件目录）并在 `enabled_mcp_servers` 中放行的外部/本地 MCP。

### New Behavior（V2）
- 保持 `modalities` 剥离 `tool_use`（工具循环仍在 `agy` 内部执行，保护暖进程增量续聊），同时在插件进程内新增全自动托管的回环 HTTP Bridge 与轻量 `stdio` 转发适配器 `astrbot_bridge`。
- 管理员开启 `bridge_enabled=true` 并按会话类型启用对应的工具名单（群聊还需开启 `bridge_allow_group_chat`）后，`agy` 即可在有状态对话中调用已放行的 AstrBot 本地函数工具；正常同群切换发言人继续复用暖进程（零换人冷启动），每次调用按宿主收到请求时的活跃发言人身份实时校验白名单、本轮可见工具集与宿主权限。

---

## 4. Configuration Schema（`_conf_schema.json` & `agy_provider/config.py`）

### 4.1 插件级全局配置（新增 5 项，全自动托管，无需手配端口或 Token）

| 字段名 | 类型 | 默认值 | 校验范围 / 回退 | 说明 |
|---|---|---|---|---|
| `bridge_enabled` | `bool` | `false` | boolean | **总开关**：开启后启动本机 `127.0.0.1` 随机空闲端口的回环 MCP Bridge 服务；关闭时不监听端口、不创建 `workspace_bridges`、热路径零额外开销。 |
| `enabled_bridge_tools` | `list[str]` | `[]` | 合法工具名列表（去重去空，支持粘贴 JSON 数组/逗号容错） | **私聊默认显式工具名白名单**：默认全禁；仅列入白名单且未触及 Layer 3 硬屏蔽的 AstrBot 本地工具会暴露给 `agy`。 |
| `bridge_allow_group_chat` | `bool` | `false` | boolean | 群聊独立开关，配置面板直接显示 §5.7 风险提示。 |
| `enabled_group_bridge_tools` | `list[str]` | `[]` | 同私聊名单 | 仅用于群聊的全局工具名单。 |
| `bridge_tool_timeout_seconds` | `int` | `60` | `5..300`（非法回退 `60`） | 单次桥接工具调用的独立超时上限（秒），严格受限于当轮总剩余 deadline（含排队等待时间）。 |

### 4.2 单模型级覆盖与无状态隔离
- `provider_config.custom_extra_body.enabled_bridge_tools`（`list[str]` 或逗号分隔字符串）：覆盖全局 `enabled_bridge_tools`（显式设为 `[]` 可清空此模型的私聊名单）。
- 群聊单独读取 `custom_extra_body.enabled_group_bridge_tools`。缺省继承全局群聊名单，显式空列表清空。私群覆盖互不影响。群聊总开关和独立开关必须同时开启；空有效名单沿用原生 MCP 路由。签名仅反映当前会话实际启用的去重、排序名单及生效状态，换发言人本身不改变签名。
- **最高否决权**：当全局 `bridge_enabled == False` 时，即使单模型配置了非空 `enabled_bridge_tools`，有效桥接白名单恒为空 `()`，绝不启用 Bridge。
- **无状态调用仅关闭 Bridge（保持 V1 原生 MCP 兼容）**：当 `not session_id` 或 `persist is False`（如 `test()`、上下文压缩、群聊图说 `get_image_caption()`、`llm_generate()`）时，**仅强制关闭 AstrBot Bridge**（`effective_bridge_tools = ()`）；原生工作区 MCP 继续严格遵循 `effective_mcp`（非空走主工作区、空走 `workspace_nomcp`），确保既有 V1 真机用例与无状态工作区 MCP 行为零回归。

### 4.3 `compute_config_sig()` 纳入规则
- **纳入**：`bridge_enabled_for_turn: bool` 与 `effective_bridge_tools: tuple[str, ...]`（排序后元组）纳入 `compute_config_sig()`，确保管理员更改总开关、工具白名单或单模型覆盖后，现有暖进程下一轮平滑重建并获取最新工具列表。
- **严禁纳入**：回环监听端口、一次性 `bootstrap_token`、进程 `process_token`、发言人 `sender_id` 以及任何 Turn 级运行时状态均**严禁**进入 `compute_config_sig()`。

---

## 5. Architecture & Detailed Design

```mermaid
flowchart LR
    AB["AstrBot MainAgent / Pipeline"]
    AB -- "1. on_llm_request / 2. on_agent_begin (ContextVar)" --> MAIN["main.py"]
    MAIN --> PROV["provider.py (AgyCliProvider)"]
    PROV --> POOL["runner.py (AgyProcessPool)"]
    POOL -- "bind_turn / close_turn_before_yield / revoke_process" --> SVC["bridge_service.py (BridgeService)"]
    POOL -- "spawn env: AGY_BRIDGE_URL + BOOTSTRAP_TOKEN" --> AGY["agy CLI (cwd=workspace_bridges/wb_hash)"]
    AGY <-- "stdio JSON-RPC" --> ADAPTER["mcp_servers/astrbot_bridge_adapter.py (stdlib, pythonw.exe)"]
    ADAPTER <-- "127.0.0.1:0 HTTP POST + Bearer process_token" --> SVC
    SVC -- "Turn exec_lock 串行 + 绝对 deadline" --> EXEC["bridge_executor.py (三合一约束 + 鉴权 + call_local_llm_tool + 钩子)"]
    EXEC -- "Layer 2: 审核拦截 / 逐项 event.send + 最外层恢复 result" --> U["QQ / 聊天平台"]
    EXEC -- "Layer 1: Text/JSON/isError / MediaCache 落盘读图提示" --> SVC
```

### 5.1 零侵入内容寻址不可变工作区路由（`security.py` & `runner.py`）
为保证绝不修改用户手工维护的 `<workspace_dir>/.agents/`，并消除不同配置并发冷启动覆写同一配置的竞态，同时保持 V1 工作区插件 MCP 兼容：

1. **需要 Bridge（有状态 + `bridge_enabled=True` + `effective_bridge_tools` 非空 + `BridgeService.running`）**：
   - 在内存中组装最终静态 `.agents/mcp_config.json`（仅保留用户主工作区 `.agents/mcp_config.json` 中命中本轮 `effective_mcp` 白名单的条目 + 内置保留条目 `"astrbot_bridge"`）：
     ```json
     {
       "command": "<resolved_pythonw_or_python>",
       "args": ["<resolved_plugin_dir>/mcp_servers/astrbot_bridge_adapter.py"]
     }
     ```
     （Windows 优先使用与当前 `sys.executable` 同目录的 `pythonw.exe` 彻底杜绝黑框，不存在时回退 `sys.executable`；POSIX 使用 `sys.executable`；配置中**严禁出现端口号或 Token**）。若主工作区恰好存在同名 `"astrbot_bridge"`，记录 warning 并由内置保留条目覆盖（文档注明保留名）。
   - **同步继承工作区插件 MCP（带暖路径元数据缓存）**：扫描主工作区 `.agents/plugins/<plugin_dir>/`，对其中包含命中本轮 `effective_mcp` 白名单（`<plugin-name>_<server-name>`）的插件目录，读取其 `mcp_config.json`、清单文件及同目录插件脚本；仅在首次创建或检测到目录文件元数据 `(relpath, size, mtime_ns)` / `mcp_config` 变化时计算完整内容 SHA-256 前 16 位 `cfg_hash` 并刷新快照，暖路径命中缓存时直接复用已算好的 `cfg_hash` 与工作区路径，避免每轮对话重复全量读盘。
   - 定位到**不可变内容寻址工作区**：`<plugin_data_dir>/workspace_bridges/wb_<cfg_hash>/`，由 `ensure_bridge_workspace()` 原子创建 `.media_cache/`、`.agents/mcp_config.json` 及命中的 `.agents/plugins/<plugin_dir>/` 只读副本（内容匹配则跳过），并执行 `validate_clean_workspace()` 顶层洁净度校验。相同配置共享复用，不同配置并发冷启动落入独立目录互不踩踏。
   - `SessionHandle` 记录其 `exec_workspace_dir`，在 `_evict_idle_and_excess()` 与冷启动维护时调用 `prune_bridge_workspaces()` 回收不再被任何 `_warm_pool` / `_active_handles` 引用的陈旧 `wb_*` 目录。
   - `--settings` 自动将 `"astrbot_bridge"` 纳入有效放行列表（`allow: ["mcp(astrbot_bridge/*)"]`，无需用户手填进 `enabled_mcp_servers`），并对 `wb_<cfg_hash>/.agents` 写入绝对路径 `read_file`/`write_file` 拒绝。
2. **不需要 Bridge，但需要用户工作区 MCP（含无状态调用但 `effective_mcp` 非空）**：沿用原主 `<workspace_dir>`（不启动 `astrbot_bridge_adapter.py`）。
3. **不需要 Bridge，且不需要任何工作区 MCP（`effective_mcp` 为空且主工作区存在 MCP）**：沿用现有 `<plugin_data_dir>/workspace_nomcp/`（零 MCP 冷启动）。

### 5.2 双层凭证、永久 `tainted` 状态机与内存级 Turn 注册表（`agy_provider/bridge_service.py`）

#### Layer A：暖进程生命周期凭证（一次性握手换取）与信任边界
- `BridgeService` 内部维护 `_slots: dict[str, ProcessBridgeSession]` 与 `_bootstrap_tokens: dict[str, _BootstrapEntry]`。
- `AgyProcessPool._spawn_session()` 启动需要 Bridge 的进程前，调用 `slot = bridge_service.allocate_process_slot(provider_id, session_id, allowed_tool_names, media_cache_dir)`，获取 `slot.slot_id`（存 `SessionHandle.bridge_slot_id`）与 `slot.bootstrap_token`（`secrets.token_urlsafe(32)`，默认 TTL `30s`，一次性消费）。
- 仅通过子进程 `extra_env` 注入 `AGY_BRIDGE_URL=http://127.0.0.1:<actual_port>` 与 `AGY_BRIDGE_BOOTSTRAP_TOKEN=<bootstrap_token>`。
- `astrbot_bridge_adapter.py` 启动后首件事调用 `POST /bridge/handshake`（Body `{"bootstrap_token": "..."}`）：
  - 校验未过期、未消费且匹配后，原子删除 `bootstrap_token`（重放立返 `401`），签发 `process_token`（`secrets.token_urlsafe(32)`）绑定到同一 `ProcessBridgeSession`；
  - 适配器收到响应后立即从自身 `os.environ` 清除 `AGY_BRIDGE_BOOTSTRAP_TOKEN`；后续所有 `POST /bridge/mcp` 携带 `Authorization: Bearer <process_token>`（服务端使用 `hmac.compare_digest` 校验）。
- **显式信任边界声明**：凭证通过 `agy` 子进程环境传递，同一 `agy` 子进程下经管理员白名单放行的其他本地 `stdio` MCP（如 `google_lens`、`memewiki`，它们同样继承 `AGY_MEDIA_SESSION_DIR`）处于**同一本地受信任域**。一次性握手与进程令牌防护的是外部进程、跨会话访问、令牌重放及浏览器 DNS Rebinding，而非隔离管理员主动放行的恶意本地可执行程序；中英文文档显式说明此边界，验收覆盖与 `google_lens`/`memewiki` 的同进程共存。
- 暖进程销毁/异常退出/重置/插件卸载时，`AgyProcessPool._close_handle()` 立即调用 `await bridge_service.revoke_process_slot(slot_id)`，吊销全部令牌并取消关联在途任务。

#### Layer B：Turn 级内存授权绑定、永久 `tainted` 状态机与终态前撤权
- **正常同群换人策略（零换人冷启动 + 异常未确认安静态必销毁）**：
  - 正常完成的同群跨发言人轮次（A → B）继续复用同一暖进程 PID；每次 `tools/call` 严格使用宿主收到请求时的活跃发言人身份、白名单与本轮可见工具集执行。
  - **永久单向 `tainted` 状态机**：
    - `ProcessBridgeSession` 维护单向标志 `tainted: bool = False` 与 `revoked: bool = False`（一旦置 `True` 永久不可复位）；
    - 对**已鉴权的 `tools/call`**，若到达时该槽位**无活跃 `ActiveTurnBinding`**（例如处于 A 已撤权、B 尚未绑定的窗口），立即拒绝该请求（返回 MCP `isError=True`）并将 **`slot.tainted = True`**；
    - 正常的 `tools/list`、`ping`、`initialize`、`notifications/initialized` **绝不触发** `tainted` 规则；
    - **`bind_turn(slot_id, binding)` 必须原子检查 `if slot.revoked or slot.tainted:`**，拒绝绑定并向上通知调用方该槽位已失效（防止旧进程仍在异步退出期间被下一轮 B 抢先重绑！）。
  - **正常终态交付前撤权检查点（精确时序）**：
    1. 在 `stream_turn()` 收到 `RESULT` 并评估得到 `final_response` 后、**执行 `yield final_response` 之前**，先调用 `reusable = await bridge_service.close_turn(slot_id, turn_id)`：
       - 步骤 a：原子关闭当前 Turn 的调用入口（摘除 `slot.active_turn` 并置位 `binding.cancel_event`，此后任意新到的 `tools/call` 命中“无活跃绑定”规则并永久 `taint` 槽位）；
       - 步骤 b：检查**宿主是否观察到在途调用或异常**（`bool(binding.active_tasks)`、`binding.had_tool_timeout`、`binding.had_tool_cancelled`、`slot.tainted`）；若发现任一项，立即将 `slot.tainted = True`、取消并限时（`<= 1.0s`）回收 `active_tasks`，返回 `reusable = False`；否则返回 `reusable = True`；
    2. 若 `reusable == False`，`runner.py` 立即标记该暖进程不可复用并销毁回收与吊销槽位，绝不留给下一轮复用；
    3. 标记 `turn_completed = True` 并随后执行 `yield final_response`；
    4. **流式正常关闭兼容（`GeneratorExit`）**：AstrBot 4.24–4.30+ 流式消费端在收到 `final_response` 后会主动 `aclose()` 生成器并注入 `GeneratorExit`。因此 `finally` 兜底必须严格以 **`if not turn_completed:`** 为判据——仅在终态交付前中断（超时、`abort_signal`、`CancelledError`、终态前 `GeneratorExit` 或异常）时才执行 `close_turn(..., force_taint=True)` + 销毁进程与 `revoke_process_slot()`；若 `turn_completed == True` 且终态前 `close_turn()` 已返回 `reusable == True`，后续 `GeneratorExit` **必须保留该暖进程不销毁**。
  - 适配器侧记录的入队单调时间戳仅作为可选诊断日志字段（如排查延迟问题），**绝不充当跨轮授权证明**。
- `ActiveTurnBinding` 数据结构：
  ```python
  @dataclass(slots=True)
  class ActiveTurnBinding:
      turn_id: str
      session_id: str
      event: Any
      run_context: Any
      host_tools_by_name: dict[str, Any]  # 本轮宿主装配的原始工具表（未回退全局）
      deadline: float  # time.monotonic() 绝对截止时刻
      cancel_event: asyncio.Event
      media_cache_dir: Path | None
      content_safety_response_enabled: bool
      exec_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
      active_tasks: dict[str, asyncio.Task[Any]] = field(default_factory=dict)  # rpc_id -> task
      had_tool_timeout: bool = False
      had_tool_cancelled: bool = False
  ```

#### 回环 HTTP 安全红线
- 硬编码绑定 `host="127.0.0.1"`、`port=0`（系统分配随机空闲端口）；
- 中间件校验 `Host` 头仅允许 `127.0.0.1:<actual_port>` 与 `localhost:<actual_port>`（拒绝任意其他 Host 返回 `403 Forbidden`，防 DNS Rebinding）；
- 仅允许 `POST /bridge/handshake` 与 `POST /bridge/mcp`，其余方法/路径返回 `405` / `404`；请求体上限 `2 MiB`；
- 响应附加 `X-Content-Type-Options: nosniff`、`Cache-Control: no-store`、`Referrer-Policy: no-referrer`，严禁输出 `Access-Control-Allow-Origin: *`；
- 启动成功在控制台输出 `logger.info("Agy MCP Bridge listening on http://127.0.0.1:%d (whitelist=%d)", port, ...)`，全链路日志、异常与 `/agy status` **严禁出现任何 Token 明文**；端口/绑定异常仅记录 warning，绝不阻断插件启动或正常对话。

### 5.3 轻量纯标准库 `stdio` 转发适配器（`mcp_servers/astrbot_bridge_adapter.py`）
- **零第三方依赖**：仅使用 Python 3.12 标准库（`json`, `os`, `sys`, `time`, `urllib.request`, `urllib.error`, `concurrent.futures`, `threading`），无 `logging` 模块污染 `stdout` JSON-RPC 管道。
- **MCP 生命周期与协议版本协商**（遵循 MCP `2025-11-25` 规范）：
  - 服务端声明有序支持列表 `SUPPORTED_MCP_PROTOCOL_VERSIONS = ("2025-11-25", "2024-11-05")`；
  - `initialize`：首次调用前先完成 `POST /bridge/handshake`，随后透传至 `POST /bridge/mcp`。若客户端 `params.protocolVersion` 在支持列表内则回显该版本，否则返回服务端最新支持版本 `"2025-11-25"`（绝不盲目回显未知版本）；
  - `ping`：返回 `{}`；`tools/list`、`tools/call` 透传至 `POST /bridge/mcp` 并单行写回 `stdout` 且 `flush()`。
- **独立取消转发**：`tools/call` 使用有界工作线程池转发；`notifications/cancelled` 走独立轻量发送（不与 `tools/call` 线程池排队），直接通知服务端取消 `active_tasks` 中对应 `requestId` 的在途任务并标记 `had_tool_cancelled = True`。
- **优雅退出**：`stdin` EOF 时立即退出，零孤儿进程残留；遇到回环 HTTP 不可达/鉴权失败/超时，返回标准 JSON-RPC error 而不向 `stdout` 印出 traceback。

### 5.4 按真实时序与字段能力探测的上下文捕获（`main.py` & `agy_provider/provider.py`）
- **解耦 Bridge 绑定与进度推送绑定 + 默认关闭快路径**：
  - 将 `_ACTIVE_LLM_EVENT_VAR`（进度推送）与 `_ACTIVE_BRIDGE_CTX_VAR`（Bridge 上下文）彻底分离：`on_agy_llm_request` 中因关闭 `send_pre_tool_progress`、处于 `webchat` 或开启 `content_safety.also_use_in_response` 而跳过进度推送时，**绝不阻断** Bridge 上下文记录；
  - **总开关关闭快路径**：当 `not RUNTIME_CONFIG_STORE.get().bridge_enabled` 时，`on_agy_llm_request` 与 `on_agy_agent_begin` 直接清空并跳过 Bridge 上下文捕获，不额外读取审核配置或保存工具集（既有进度推送仍按自身开关独立运行）。
- **遵循 AstrBot 4.24–4.30+ 真实钩子顺序与字段能力探测**：
  1. **`on_agy_llm_request(self, event, req)`（先触发，位于 `builder.py:235` / `4.24 internal.py:224`）**：
     - 当 `bridge_enabled == True` 时创建/更新 `_ACTIVE_BRIDGE_CTX_VAR`，记录：`event`、关联 `session_keys`、`content_safety_response_enabled`（从宿主 `get_config(umo=...)` 读取 `content_safety.also_use_in_response`）、以及 `req_func_tool = getattr(req, "func_tool", None)`（记录 `has_req_toolset = isinstance(req_func_tool, ToolSet)` 或具备 `.tools` 属性）。
  2. **`on_agy_agent_begin(self, event, run_context)`（后触发，通过 `getattr(filter, "on_agent_begin", None)` 条件挂载）**：
     - 当 `bridge_enabled == True` 时，校验与 `_ACTIVE_BRIDGE_CTX_VAR` 中的 `event` 一致（若未先经 `on_llm_request` 则新建条目），始终保存宿主真实 `run_context`，并**按字段能力取工具集**：
       - **若 `hasattr(run_context, "tools")`（如 `4.29+/4.30+`）**：采用 `run_context.tools`（标记 `tools_proven = True`；若为空/`None`，**严格保留空集，绝不回退全局 `FunctionToolManager`**）；
       - **若缺少 `.tools` 属性（如 `4.24–4.28`，实测 `ContextWrapper` 仅有 `context`/`messages`/`tool_call_timeout`）**：沿用同一事件先前在 `on_agy_llm_request` 中捕获的 `req_func_tool`（仅当 `has_req_toolset == True` 时视为工具范围已证明；空集照常保留，绝不回退全局）。
  3. **未触发 `on_agent_begin` 的极旧宿主降级路径**：
     - 仅当 `on_agy_llm_request` 捕获到了显式 `ToolSet`（哪怕为空集）时才视为本轮工具范围已证明；若 `req.func_tool is None` 且无法证明其来源，**该轮安全关闭 Bridge（可用工具集为空），绝不回退全局工具集**；
     - 构造兼容 `run_context`：优先实例化 `astrbot.core.agent.run_context.ContextWrapper(context=AstrAgentContext(context=self.context, event=event), tool_call_timeout=...)`；若旧版模块路径不同则降级为轻量 dataclass 提供 `.context`（含 `.context` 与 `.event`）、`.tool_call_timeout` 属性。
  4. **双重清理与双模式消费**：`on_agy_agent_done`（条件挂载）与 `on_agy_llm_response` 双重清理 `_ACTIVE_BRIDGE_CTX_VAR`；`text_chat()` 与 `text_chat_stream()` 均消费该 Bridge 绑定传给 `AgyProcessPool`。

### 5.5 严格受限解包、Layer 3 硬屏蔽与三合一调用约束（`agy_provider/bridge_tools.py`）
1. **仅解包已知宿主包装器 `unwrap_known_host_tool(tool)`**：
   - **严禁对任意带 `_wrapped` 的第三方代理盲目拆包**（否则会跳过第三方代理在 `call()` 中实现的会话检查、限额或参数转换）。
   - 仅当对象精确匹配 AstrBot 已知的 `_PermissionGuardedTool`（`isinstance(tool, _PermissionGuardedTool)`，即类名为 `_PermissionGuardedTool` 且归属 `astrbot.core.provider.func_tool_manager`）时解包得到 `(raw_tool, perm_mgr, resource_key)`；
   - 若对象非已知宿主包装器，但携带 `_wrapped` 代理属性（或无法确定底层是否为外部 MCP/后台任务），一律判定为未知代理拒绝桥接（`blocked_reason = "unknown_proxy"`）。
2. **统一分类函数 `classify_bridge_tool(tool) -> tuple[bool, str]`**（双层检查包装层与已解包的已知底层 `raw_tool`）：
   - 未知代理（含 `_wrapped` 但非已知 `_PermissionGuardedTool`）→ `(False, "unknown_proxy")`；
   - 任一层为 `MCPTool` → `(False, "external_mcp")`；
   - 任一层为 `HandoffTool` → `(False, "handoff_tool")`；
   - 任一层 `bool(getattr(..., "is_background_task", False))` 为 `True` → `(False, "background_task")`；
   - 任一层 `getattr(..., "active", True) is False` → `(False, "inactive")`；
   - 其余合法 `FunctionTool` → `(True, "")`。
3. **`tools/list` 稳定视图与 `tools/call` 逐次授权**：
   - **不引入 `notifications/tools/list_changed` 推送**（白名单变动走热重载/`config_sig` 重建；运行期第三方插件热装卸用 `/agy reset` 刷新）。
   - `tools/list` 按 `name` 升序返回 Schema：仅包含命中 `slot.allowed_tool_names` 且通过 `classify_bridge_tool()` 的工具（优先取当前活跃 Turn 宿主工具集，再补充当前 `FunctionToolManager` 与已知内置动态工具类 Schema）。
   - **`tools/call` 服务端强制单一约束**（全部满足方可执行，缺一即拒且 handler 调用次数为 `0`）：
     1. `tool_name in slot.allowed_tool_names`（命中 Bridge 显式白名单）；
     2. `tool_name in binding.host_tools_by_name`（本轮宿主实际装配的工具集中存在该实例，已受人设/会话过滤）；
     3. `classify_bridge_tool(tool)` 返回 `(True, "")`（通过已知包装器与 Layer 3 硬屏蔽校验）；
     4. 群聊通过 §5.6 群级上限；
     5. 所有调用均使用本轮原始上下文完成 §5.6 的宿主权限校验。

### 5.6 集中封装宿主工具执行器（`agy_provider/bridge_executor.py`）

采用**绝对 deadline 全链路覆盖 + Turn 串行锁 + 最外层 `event.result` 隔离 + 解包鉴权 + 受控 `call_local_llm_tool()` 逐项拦截**流水线：

1. **同一绝对 `tool_deadline` 覆盖排队与完整执行（零超时透支）**：
   - 计算 `remaining_turn = binding.deadline - clock()`；若 `remaining_turn <= 0` 或 `binding.cancel_event.is_set()` 立即拒绝返回超时/取消错误；
   - 计算 `effective_cap = min(bridge_tool_timeout_seconds, raw_tool.execution_timeout or inf)` 与绝对截止时刻 `tool_deadline = min(binding.deadline, clock() + effective_cap)`；
   - 定义统一助手 `await_bounded(coro, deadline=tool_deadline, cancel_event=binding.cancel_event, rpc_cancel_event=rpc_cancel_event)`（与 `turn_stream.py` 的 `await_io` 同构，使用 `asyncio.wait(..., timeout=remaining, return_when=FIRST_COMPLETED)` 即时唤醒），**包裹整个过程**：
     - 等待获取 `binding.exec_lock`（排队超时或取消立即唤醒放弃，不进锁内）；
     - 权限校验 → `OnUsingLLMToolEvent` 前钩子 → `call_local_llm_tool` 每步 `anext()` → `event.send()` → `OnLLMToolRespondEvent` 后钩子。
   - 同一 Turn 内持有 `binding.exec_lock` 串行化，彻底消除并发工具争用 `AstrMessageEvent._result`；不同会话独立并行。
2. **参数 JSON Schema 校验与签名裁剪**：
   - 使用 `jsonschema`（AstrBot 预装）按 `raw_tool.parameters` 校验 `arguments`，失败立即返回 `isError=True` 可读错误；
   - 对具备 `raw_tool.handler` 的装饰器工具，按 `inspect.signature(raw_tool.handler)` 裁剪非期望参数（含 `**kwargs` 全透传）。
3. **群聊权限上限与真实发言人校验**：
   - 群聊接入相同的 Layer 1/2 本地内置与第三方工具。每次调用在 Turn 串行锁内、前钩子或工具体开始前，按资源键的 `permission`、旧设置 `tool_permissions["_default"][tool_name]`、manager 的 `_default_permission(tool_name)` 依次解析有效策略。覆盖缺省时才沿优先级回退，所需读取失败则拒调。策略为 `admin` 时一律拒绝。旧宿主无资源权限子系统时沿用已验收的能力判断；manager 缺失仍拒绝。
   - 通过群级上限后，使用本轮发言人的原始 event 与 run_context 做正常宿主权限检查，不修改身份、不试执行。上限仅保证宿主策略标为管理员专用的工具被阻止。第三方工具体内的身份分支、个人数据或操作范围无法从名称和宿主策略判定；管理员应在加入群名单前核实实际行为。`[HIGH-RISK]` 为提醒。
   - 群槽位固定于同一平台及同一群会话、provider 和媒体目录，正常交替仅更新当前轮绑定。私聊保留发言人隔离。群历史使用真实群事件，由宿主限定查询当前群。
   - 通过已知包装器解包得到的 `(perm_mgr, resource_key)`（若裸工具且宿主 `FunctionToolManager` 提供 `_check_tool_permission` 则按 `tool_ref(raw_tool).key` 回退）在 `await_bounded` 下执行 `await perm_mgr._check_tool_permission(raw_tool.name, run_context, resource_key)`；拒绝时直接返回 MCP `isError=True`，不触发钩子与工具体。
4. **`event.result` 严格最外层隔离 & 前后钩子时序**：
   - **步骤 1（前钩子之前）**：暂存 `saved_result = event.get_result()` 并执行 `event.clear_result()`；
   - **步骤 2（前钩子）**：在 `await_bounded` 下触发 `EventType.OnUsingLLMToolEvent(tool, valid_params)`（异常仅打日志不中断），随后再次 `event.clear_result()` 防止前钩子写入的结果混入工具产出；
   - **步骤 3（受控执行 `raw_tool` 并逐项拦截）**：解析调用入口（`handler` → `"decorator_handler"` / 重写 `call` → `"call"` / 存在 `run` → `"run"`），套用 `plugin_scope(plugin_id)` 调用 `call_local_llm_tool(run_context, awaitable, method_name, **valid_params)`（旧版无此函数则走等价协程/异步生成器兼容驱动），每步在 `await_bounded` 下 `anext()`：
     - **拦截 `ViewResult`（在 `emit_view()` 之前）**：绝不调用 `emit_view()`，提取 `resp.text` 或降级提示纳入返回文本；
     - **拦截并控制 Layer 2 `yield MessageEventResult`（在 `event.send()` 之前）**：当 `call_local_llm_tool` 产出 `None` 时，立即读取 `res = event.get_result()` 并立刻 `event.clear_result()`：
       - 若 `res` 非空且 `res.chain` 非空：
         - 当 `binding.content_safety_response_enabled == True`：**严禁调用 `event.send()`**（调用次数严格为 `0`）；提取纯文本片段折回给 `agy` 经主回复走 `ResultDecorateStage` 审核，含非文本组件则附明确阻断说明；
         - 当 `binding.content_safety_response_enabled == False`：在 `await_bounded` 下按 `yield` 顺序调用 `await event.send(MessageChain(chain=res.chain, type="tool_direct_result"))`，累计 `sent_direct_count += 1`（连续两次 `yield` 按顺序各发一次，绝不丢失首项）；
     - **处理 Layer 1 `CallToolResult` / `str`**：
       - **保留 `isError`**：若任一 `CallToolResult` 带有 `isError=True`，最终返回给 `agy` 的 MCP 结果必须保留 `isError=True`；
       - **保留 `structuredContent`**：当 `CallToolResult.content` 为空且 `structuredContent is not None` 时，序列化 `json.dumps(result.structuredContent, ensure_ascii=False)` 作为返回文本（避免变成空结果），并在合法体积内按需透传 `structuredContent`；
       - `TextContent` / `str`：拼接并应用字符数上限常量 `MAX_TOOL_RESULT_CHARS = 65536`（超出截断并附明确提示）；
       - `ImageContent`（base64 图片）：复用 `MediaCacheManager`（目录严格锁定为 `binding.media_cache_dir`，即当前会话 `media_sessions/s_<hash>/`）魔数校验 + 清洗 + 原子落盘，并在返回文本附带 `format_media_prompt_hint(...)` 供 `agy` 读图（失败优雅降级）。
   - 若工具仅向用户直接发送了消息而无额外文本返回，返回明确文本：`"工具已执行并直接向用户发送了消息（共 N 条），请勿重复发送相同内容。"`；
   - **步骤 4（后钩子）**：在 `finally` 中先执行 `event.clear_result()`，再直接调用 `call_event_hook(event, EventType.OnLLMToolRespondEvent, tool, valid_params, final_call_tool_result)`（不调用会提前清结果的 `MainAgentHooks.on_tool_end()`，异常仅打日志）；
   - **步骤 5（最外层最终恢复）**：后钩子执行完毕后，在最外层 `finally` 中先 `event.clear_result()`，若 `saved_result is not None` 再恢复 `event.set_result(saved_result)`，确保前/后钩子改写均不会污染原值或泄漏给主回复。

### 5.7 运维指令、日志与管理员风险文档标准文案（`main.py` & `docs/`）
- **控制台日志**：Bridge 启动成功打印 `http://127.0.0.1:<port>`（无 Token）；关闭/重载打印停止日志。
- **`/agy status`**：追加 `bridge:` 行（`bridge: disabled` / `bridge: http://127.0.0.1:<port> (enabled, whitelist=N)` / `bridge: enabled (bind failed: <reason>)`）；单模型有覆盖时追加 `bridge_tools=...`。
- **新增 `/agy tools`（管理员指令）**：`@filter.permission_type(filter.PermissionType.ADMIN)` 直接挂在 `@agy.command("tools")` 上，输出 Bridge 监听地址（无 Token）与分组工具清单：`[ALLOW]`、`[DENY]`、`[BLOCKED: external_mcp | handoff_tool | background_task | inactive | unknown_proxy]`、`[MISSING]`，以及 `[HIGH-RISK]` 提示。
- `/agy tools` 分开展示私聊与群聊名单，群聊需能区分已列入与被宿主 admin 策略阻止。`/agy status` 保留三种 bridge: 行，另显群开关、全局群名单计数与模型级覆盖。
- **文档必含的标准风险说明（写入中英文 `configuration.md` 与 `architecture.md`）**：
  > 同群成员共用暖进程。宿主按收到请求时的活跃发言人校验权限，无法验证请求最初属于哪一轮。上一轮的迟到请求可能以当前成员身份执行，风险尚未量化。建议仅放行当前群共享的只读工具。请勿放行会按个人身份访问数据、归属任务、主动发送、写入文件或执行命令的工具。添加第三方工具前，请核实其实际行为。
  同时明确说明：Layer 3 硬屏蔽范围（外部 `MCPTool`、`HandoffTool`、`is_background_task`、WebChat `ViewResult`、未知 `_wrapped` 代理）、同一 `agy` 下本地白名单 MCP 属同一受信任域，以及第三方工具绕过 `yield` 直接硬调 `await event.send()` 无法被回复审核拦截。

---

## 6. Project Structure（新增/修改文件）

- **新增模块**：
  - `agy_provider/bridge_tools.py` — 仅已知包装器解包、Layer 3 硬屏蔽与未知代理拦截、Schema 转换、`/agy tools` 诊断视图
  - `agy_provider/bridge_executor.py` — 三合一调用约束、绝对 `deadline` 全链路控制、Turn 串行锁、最外层 `event.result` 隔离、鉴权、受控 `call_local_llm_tool` 逐项拦截与钩子
  - `agy_provider/bridge_service.py` — 回环 `aiohttp.web` 服务、一次性 Bootstrap 握手、MCP 版本协商、永久 `tainted` 状态机与终态前 `close_turn` 检查点
  - `mcp_servers/astrbot_bridge_adapter.py` — 纯标准库 `stdio` MCP JSON-RPC 2.0 转发适配器（独立取消转发与 EOF 清理）
- **修改模块**：
  - `_conf_schema.json`、`agy_provider/config.py` — 新增 5 项配置、单模型覆盖解析与 `compute_config_sig` 更新
  - `agy_provider/security.py` — 内容寻址不可变 `ensure_bridge_workspace()`（含工作区命中插件 MCP 目录同步）与 `prune_bridge_workspaces()`
  - `agy_provider/runner.py` — 进程槽位分配/环境变量注入、无状态仅关 Bridge 的工作区路由、终态 `yield` 前 `close_turn()` 检查点、`tainted` / 异常进程销毁与吊销
  - `agy_provider/provider.py`、`main.py` — 解耦的 Bridge `ContextVar`、按 `OnLLMRequestEvent -> on_agent_begin` 真实顺序捕获、兼容降级路径 `run_context` 构造（严禁空集回退全局）、`BridgeService` 启停、`/agy status` 更新与 `/agy tools` 新增
- **新增测试**：
  - `tests/test_bridge_tools.py`
  - `tests/test_bridge_executor.py`
  - `tests/test_bridge_service.py`
  - `tests/test_bridge_adapter.py`
  - `tests/test_bridge_integration.py`
  - `tests/test_host_compat_bridge.py`
- **同步文档**：`README.md` / `README_en.md`、`docs/configuration.md` / `docs/en/configuration.md`、`docs/commands.md` / `docs/en/commands.md`、`docs/architecture.md` / `docs/en/architecture.md`、`CHANGELOG.md` / `CHANGELOG_en.md`。

---

## 7. Commands & Verification

```powershell
# 1. 离线单元测试与集成测试
.\.venv\Scripts\pytest.exe tests/ -v --tb=short -m "not live_agy" --ignore-glob="tests/test_host_compat*.py"

# 2. 基于本机 AstrBot 4.30.3 真实工具管理器、执行器与钩子的宿主兼容测试
$env:PYTHONPATH = "E:\Project\Github\AstrBot"
& "$env:ASTRBOT_DIR\backend\python\python.exe" -m unittest discover -s tests -p "test_host_compat*.py" -v
Remove-Item Env:PYTHONPATH

# 3. 静态检查与格式化校验
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .

# 4. 嵌入式 Python 3.12 字节码编译检查
& "$env:ASTRBOT_DIR\backend\python\python.exe" -m compileall -q .
```

---

## 8. Boundaries（Delta over `SPEC.md`）

- **Always**:
  - 继承 `SPEC.md` 与 `SPEC-call-logs-viewer.md` 全部安全与零依赖红线；
  - 严格实行“默认全禁 + 显式工具名白名单 + 仅已知宿主包装器解包 + Layer 3 与未知代理硬屏蔽 + 严禁空集回退全局”；
  - 正常终态必须在 `yield final_response` 之前执行 `close_turn()` 撤权；`slot.tainted` 为永久单向状态，`bind_turn()` 原子检查；
  - 保持中英文文档同步，原文纳入跨发言人暖复用风险边界说明。
- **Ask first**:
  - 放宽 Layer 3 / 未知代理硬屏蔽列表；
  - 修改用户主工作区 `.agents/mcp_config.json` 或 `.agents/plugins/`；
  - 改变 `modalities` 剥离 `tool_use` 的既有策略。
- **Never**:
  - 监听非 `127.0.0.1` 地址或设置 `Access-Control-Allow-Origin: *`；
  - 将端口号或任何 Token 写入磁盘配置文件、`config_sig` 或打印到日志/`/agy status`；
  - 在无状态调用中启用 Bridge（同时绝不破坏无状态调用对原生工作区 MCP 的支持）；
  - 在 `req.func_tool` / `run_context.tools` 为空时回退全局工具集；
  - 对未知带 `_wrapped` 代理盲目拆包绕过其 `call()`；
  - 桥接 AstrBot WebUI 挂载的外部 `MCPTool`。

---

## 9. Success Criteria

1. **默认关闭与 V1 零回归**：
   - `bridge_enabled=false` 时无监听端口、不创建 `workspace_bridges`、既有 V1 与 Call Logs Viewer 测试 100% 通过；
   - 无状态调用（`session_id=None` 或 `persist=False`）仅关闭 Bridge，原生工作区 MCP（如 `enabled_mcp_servers=["ws_echo"]`）继续正常工作；开启 Bridge 后主工作区 `.agents/plugins/<plugin>/mcp_config.json` 与 `google_lens`/`memewiki` 均正常共存可调用。
2. **同群暖复用、撤权与异常销毁验收**：
   - **同群 A、B 正常交替复用同一暖进程 PID（含流式 `aclose()` 路径）**：A 轮正常完成并在 `yield final_response` 之前完成撤权；流式消费端在收到 `final_response` 后调用 `aclose()` 触发 `GeneratorExit` 时**必须保留暖进程**（绝不因正常流式结束反复冷启动）；B 轮复用同 PID 且按 B 的真实 `event` 重新校验宿主权限；普通成员 A 和管理员 B 均不能调用宿主 admin 工具，轮中策略变化下一次调用即生效。生产 provider 入口验证群历史与普通第三方工具，私群名单隔离、双开关否决及显式空覆盖另测；
   - **未绑定窗口拒调与永久 `tainted`**：A 已撤权、B 尚未绑定时抵达的已鉴权 `tools/call` 必须被拒，并立即将槽位永久置为 `tainted=True`；后续 `bind_turn()` 原子拒绝复用该槽位并触发重建；正常 `tools/list` / `ping` 不触发 `tainted`；
   - **异常/在途未结束强制销毁**：A 轮发生工具超时、`notifications/cancelled`、异常或 `close_turn()` 时仍有在途 `active_tasks` 时，槽位永久失效并销毁旧进程，B 轮分配全新 PID 与新 `process_token`。
3. **按会话名单、可见工具集、硬屏蔽、群级上限与宿主权限授权，解包安全与旧版降级边界验收**：
   - 直接向服务端调用“人设允许、但 Bridge 白名单遗漏”的普通工具 → 拒绝且 handler 调用次数为 `0`；
   - 经真实 `FunctionToolManager.get_full_tool_set()` 包装的外部 `MCPTool` 与 `is_background_task=True` 工具 → 不能列出、不能调用；
   - 带有 `_wrapped` 且 `call()` 自带拒绝逻辑的未知第三方代理 → 拒绝桥接（`unknown_proxy`），底层工具调用次数为 `0`；
   - “工具已注册、已在 Bridge 白名单内、但被当前人设/会话排除” → 主路径与旧版降级路径均严格拒绝（不回退全局工具集）；同时覆盖 `4.24` 形态（`on_agent_begin` 的 `run_context` 无 `.tools` 属性，沿用先前 `on_llm_request` 的 `req.func_tool`）可正常桥接可用工具且保留显式空集。
4. **Layer 1 + Layer 2 执行契约、钩子、超时与并发验收**：
   - 经真实 `FunctionToolManager` 包装的装饰器工具：普通模式下连续两次 `yield` 按顺序各发送一次（`event.send` 2 次，无首项丢失）；开启 `content_safety.also_use_in_response` 后 `event.send` 调用次数严格为 `0`；返回 `ViewResult` 时 `emit_view` 调用次数严格为 `0`；
   - 同时注册 `OnUsingLLMToolEvent` 与 `OnLLMToolRespondEvent` 且两个钩子都改写 `event.set_result(...)` → 最终最外层 `finally` 准确恢复原值，无结果泄漏给主回复；
   - `CallToolResult` 仅含 `structuredContent` 时正确序列化 JSON 非空返回；带错误文本且 `isError=True` 时严格保留 `isError=True`；`ImageContent` 经 `MediaCacheManager` 清洗落盘至当前会话目录；超长文本按 `MAX_TOOL_RESULT_CHARS = 65536` 截断；
   - 同 Turn 内并发抵达两次 `tools/call` 由 `exec_lock` 串行化互不争用 `event.result`；绝对 `tool_deadline` 覆盖排队等锁、慢权限查询、钩子与 `event.send()`（无超时透支）；适配器可在工作线程繁忙时独立转发 `notifications/cancelled` 中止服务端在途任务；
   - 两组不同单模型 MCP 白名单并发冷启动各自命中独立 `workspace_bridges/wb_<cfg_hash>/`，互不踩踏；一次性 `bootstrap_token` 重放返 `401`、非法 `Host` 返 `403`、未知 MCP 协议版本按 `SUPPORTED_MCP_PROTOCOL_VERSIONS` 降级返回。
5. **运维、热重载与文档**：
   - 控制台日志与 `/agy status` 输出当前 `127.0.0.1:<port>`（零 Token 明文）；`/agy tools` 准确列出 `[ALLOW]` / `[DENY]` / `[BLOCKED]` / `[MISSING]` 与 `[HIGH-RISK]`；
   - 热重载干净释放端口与进程槽位；中英文文档纳入标准风险说明与全部限制；`pytest`、宿主兼容测试、`ruff check`、`ruff format --check` 与 Python 3.12 `compileall` 全绿。

---

## 10. Out of Scope (Deferred)

- 桥接 AstrBot WebUI 挂载的外部 `MCPTool`（外部 MCP 继续由 `agy` 原生配置直连）
- Layer 3 工具支持：`HandoffTool` 子 Agent 递归调用、`is_background_task=True` 后台异步唤醒、WebChat `ViewResult` 交互组件、未知 `_wrapped` 第三方代理
- `notifications/tools/list_changed` 反向长连实时推送（白名单变动走热重载/`config_sig` 重建；运行期第三方插件热插拔用 `/agy reset` 刷新）
- 删除或重构现有独立 `stdio` MCP（`google_lens_server.py`、`memewiki_server.py`）
- 局域网/公网暴露 Bridge 端口或接入外部多租户鉴权
- 打开 `modalities` 的 `tool_use` 退回 AstrBot `ToolLoopAgentRunner` 工具循环

---

## 11. Open Questions

rev5 的群聊权限上限、配置与验收范围已确定，验收证据记录在 `tasks/todo-mcp-bridge-v2.md`。
