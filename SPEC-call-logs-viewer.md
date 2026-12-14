# Spec Delta: 面向管理员的本地调用日志与轻量运维观测页（Call Logs Viewer）

- **Status**: approved (based on confirmed Intent `2026-12-07`)
- **上游意图**: [`docs/intent/call-logs-viewer.md`](docs/intent/call-logs-viewer.md)
- **基础规格**: [`SPEC.md`](SPEC.md)（继承所有技术栈、零外部运行依赖、Windows 兼容与安全红线约束）
- **目标分支**: `feat/call-logs-viewer`

---

## 1. Objective

在 `astrbot_plugin_agy_cli` 中新增面向管理员的本地调用日志持久化采集与本机只读 Web 检视服务，解决日常调试排障时无法直观查看每次 `agy` CLI 调用详情（实际 `stdin` Prompt、冷/暖会话命中及冷启动原因、Token/缓存、耗时与 TTFT、工具/MCP 调用与报错轨迹、思考内容、最终回复与运行时池状态）的痛点。

---

## 2. Configuration Schema（`_conf_schema.json` & `agy_provider/config.py`）

在现有扁平顶层插件配置中新增 9 个字段，遵循“**总开关默认关闭 + 精细子开关**”原则：

| 字段名 | 类型 | 默认值 | 校验范围 | 说明 |
|---|---|---|---|---|
| `call_log_enabled` | `bool` | `false` | boolean | **总开关**：开启后落盘记录 CLI 调用并启动本机只读 Web 观测服务；关闭时不创建/写入数据库，不监听任何端口。 |
| `call_log_port` | `int` | `18765` | `1024..65535`（非法回退 `18765`） | 本机 Web 检视页监听端口（绑定地址硬编码为 `127.0.0.1`，绝不开放 `0.0.0.0`）。 |
| `call_log_record_prompt` | `bool` | `true` | boolean | 子开关：记录实际发送给 `agy stdin` 的完整 Prompt 原文（不打码）及其摘要预览。关闭时 `stdin_prompt=None` 且 `prompt_preview=""`。 |
| `call_log_record_response` | `bool` | `true` | boolean | 子开关：记录模型最终回复正文、工具前过渡句及其摘要预览。关闭时 `final_response=None`、`progress_segments=None` 且 `response_preview=""`。 |
| `call_log_record_tools` | `bool` | `true` | boolean | 子开关：记录内部工具/MCP 调用轨迹（名称、MCP server、状态、参数/报错摘要、耗时）与本轮 `stderr` 行。关闭时 `tool_events=None`、`stderr_lines=None`（但轻量计数 `tool_call_count` / `tool_error_count` 仍保留）。 |
| `call_log_record_thinking` | `bool` | `true` | boolean | 子开关：记录模型输出流中的 `thinking`/`reasoning` 文本。关闭时 `thinking_text=None`。 |
| `call_log_record_raw_contexts` | `bool` | `false` | boolean | 子开关：额外记录 AstrBot 传入的规范化原始 `system_prompt` 与完整 `messages` 快照（含图像 URL/摘要与 role）。默认关闭以节省磁盘。 |
| `call_log_max_records` | `int` | `2000` | `>= 50`（非法回退 `2000`） | 最大保留条数上限，超出后按时间/序号自动清理最旧记录。 |
| `call_log_retention_days` | `int` | `14` | `>= 0`（非法回退 `14`；`0` 表示不按天数过期，仅按条数） | 最大保留天数，超出后自动清理过期记录。 |

### 关键不变量
1. **`compute_config_sig()` 严禁纳入任何 `call_log_*` 字段**：修改日志开关或端口绝不导致已有 `agy` 暖进程池失效重建。
2. **`PluginRuntimeConfig`**（`frozen=True, slots=True`）新增上述 9 个同名属性，并在 `from_mapping()` 中使用 `_coerce_bool` / `_coerce_int`（带范围上限钳制，如端口 `1024 <= p <= 65535`）安全解析。

---

## 3. Storage Format & Retention（`agy_provider/call_log_store.py`）

### 3.1 存储选型与路径
- 使用 Python 3.12 标准库 **`sqlite3`**（零额外依赖），数据库路径：`<plugin_data_dir>/logs/call_logs.db`（通过 `StarTools.get_data_dir("astrbot_plugin_agy_cli")` 统一解析，测试可注入任意 `Path`）。
- 仅在开启记录并初始化 `CallLogStore` 时创建 `logs/` 目录与 DB 文件；总开关关闭时**绝不创建 DB 文件**。
- SQLite 连接配置：`journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=3000`、`check_same_thread=False`（配合单一 `threading.RLock` 串行化访问，保证 Windows 下无文件锁冲突，且 `close()` 立即释放句柄支持热重载）。

### 3.2 数据表结构（`call_logs`）

```sql
CREATE TABLE IF NOT EXISTS call_logs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    created_at_iso TEXT NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    cli_model TEXT NOT NULL DEFAULT '',
    cli_effort TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    agy_conversation_id TEXT NOT NULL DEFAULT '',
    pid INTEGER NOT NULL DEFAULT 0,
    is_stream INTEGER NOT NULL DEFAULT 0,
    is_stateless INTEGER NOT NULL DEFAULT 0,
    warm_hit INTEGER NOT NULL DEFAULT 0,
    cold_reason TEXT NOT NULL DEFAULT '',
    num_turns INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'success',
    error_kind TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    ttft_ms INTEGER,
    empty_retry_used INTEGER NOT NULL DEFAULT 0,
    effort_retried INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    context_message_count INTEGER NOT NULL DEFAULT 0,
    sent_message_count INTEGER NOT NULL DEFAULT 0,
    image_count INTEGER NOT NULL DEFAULT 0,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    response_chars INTEGER NOT NULL DEFAULT 0,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    tool_error_count INTEGER NOT NULL DEFAULT 0,
    prompt_preview TEXT NOT NULL DEFAULT '',
    response_preview TEXT NOT NULL DEFAULT '',
    stdin_prompt TEXT,
    final_response TEXT,
    progress_segments_json TEXT,
    thinking_text TEXT,
    tool_events_json TEXT,
    stderr_lines_json TEXT,
    raw_contexts_json TEXT,
    recorded_flags_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_call_logs_created_at ON call_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_call_logs_status ON call_logs(status);
CREATE INDEX IF NOT EXISTS idx_call_logs_model ON call_logs(model);
CREATE INDEX IF NOT EXISTS idx_call_logs_provider ON call_logs(provider_id);
CREATE INDEX IF NOT EXISTS idx_call_logs_session ON call_logs(session_id);
```

### 3.3 核心实体与接口契约

```python
@dataclass(frozen=True, slots=True)
class CallLogRecord:
    id: str
    created_at: float
    created_at_iso: str
    provider_id: str = ""
    model: str = ""
    cli_model: str = ""
    cli_effort: str = ""
    session_id: str = ""
    conversation_id: str = ""
    agy_conversation_id: str = ""
    pid: int = 0
    is_stream: bool = False
    is_stateless: bool = False
    warm_hit: bool = False
    cold_reason: str = ""
    num_turns: int = 0
    status: str = "success"  # "success" | "error" | "timeout" | "aborted" | "blocked"
    error_kind: str = ""
    error_message: str = ""
    latency_ms: int = 0
    ttft_ms: int | None = None
    empty_retry_used: int = 0
    effort_retried: bool = False
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    context_message_count: int = 0
    sent_message_count: int = 0
    image_count: int = 0
    prompt_chars: int = 0
    response_chars: int = 0
    tool_call_count: int = 0
    tool_error_count: int = 0
    prompt_preview: str = ""
    response_preview: str = ""
    stdin_prompt: str | None = None
    final_response: str | None = None
    progress_segments: tuple[str, ...] | None = None
    thinking_text: str | None = None
    tool_events: tuple[dict[str, Any], ...] | None = None
    stderr_lines: tuple[str, ...] | None = None
    raw_contexts: dict[str, Any] | None = None
    recorded_flags: dict[str, bool] = field(default_factory=dict)
```

`CallLogStore` 公共方法（线程安全，均可在 `asyncio.to_thread` 中调用）：
- `__init__(self, db_path: Path, *, max_records: int = 2000, retention_days: int = 14, prune_every: int = 20)`
- `update_retention(self, *, max_records: int, retention_days: int) -> None`
- `append(self, record: CallLogRecord) -> int`: 插入单条记录返回 `seq`；每满 `prune_every` 次写入触发一次自动清理；单条超长文本安全防呆（不截断正常排障文本，仅对异常超大 `raw_contexts_json` / `stderr` 等保持 UTF-8 合法 JSON）。
- `prune(self, *, now: float | None = None) -> int`: 按 `retention_days`（若 `> 0`）删过期行，再按 `max_records` 仅保留最新 `max_records` 行；返回删除总条数。
- `list_calls(self, *, limit: int = 50, offset: int = 0, status: str | None = None, provider_id: str | None = None, model: str | None = None, warm_hit: bool | None = None, session_id: str | None = None, q: str | None = None) -> dict[str, Any]`:
  - **绝不查询重文本列**（`stdin_prompt`, `final_response`, `thinking_text`, `tool_events_json`, `stderr_lines_json`, `raw_contexts_json`）。
  - 返回 `{"items": [...], "total": int, "limit": int, "offset": int, "latest_seq": int, "filters": {"models": [...], "providers": [...]}}`。
- `get_call(self, call_id: str) -> dict[str, Any] | None`: 返回单条完整详情 dict（已反序列化 `progress_segments`, `tool_events`, `stderr_lines`, `raw_contexts`, `recorded_flags`），未找到返回 `None`。
- `get_summary(self, *, window: str = "24h", now: float | None = None) -> dict[str, Any]`:
  - `window` 支持 `"24h"`, `"7d"`, `"all"`（默认 `"24h"`）。
  - 返回 `{window, total_calls, all_time_calls, success_count, error_count, timeout_count, aborted_count, warm_hit_count, cold_start_count, warm_hit_rate, total_input_tokens, total_cached_tokens, total_output_tokens, total_tokens, avg_latency_ms, avg_ttft_ms, latest_seq}`。
- `close(self) -> None`: 幂等关闭 SQLite 连接并释放句柄（若曾以 WAL 模式运行，安全收尾）。

### 3.4 故障隔离要求
- 写入采用异步非阻塞派发（或 `asyncio.to_thread` 受控任务），并在最外层捕获所有 `Exception` 记录 `logger.warning`，**严禁向聊天主链路抛出存储异常**。

---

## 4. Telemetry Instrumentation（`context_sync.py`, `protocol.py`, `turn_stream.py`, `runner.py`, `provider.py`）

### 4.1 `agy_provider/context_sync.py`
- `ContextSyncPlan` 增加向后兼容默认字段 `cold_reason: str = ""`。
- `plan_context_sync()` 在 `warm_hit == False` 时按优先级判定精确 `cold_reason`：
  1. `is_stateless` → `"stateless"`
  2. `warm_session is None` → `"no_warm_session"`
  3. `not warm_session.alive` → `"process_dead"`
  4. `warm_session.num_turns >= max_turns_per_session` → `"max_turns_reached"`
  5. `warm_session.config_sig != current_config_sig` → `"config_changed"`
  6. `not conv_ok` → `"conversation_changed"`
  7. `warm_session.system_hash != payload.system_hash` → `"system_prompt_changed"`
  8. `not prefix_ok` → `"prefix_mismatch"`
- 当 `warm_hit == True` 时，`cold_reason == ""`。

### 4.2 `agy_provider/protocol.py`
- `ParsedStreamEvent` 增加向后兼容默认字段：
  - `thinking_text: str = ""`
  - `tool_name: str = ""`
  - `mcp_server: str = ""`
  - `tool_state: str = ""`
  - `tool_detail: str = ""`
- 在 `parse_stream_event()` 中：
  - `THINKING` 事件提取 `thinking_delta` / `thought_delta` / `reasoning_delta` / `thinking` / `thought` / `reasoning` / `text` / `content` 文本到 `thinking_text`（兼容顶层和 `step_update`）。
  - `TOOL_CALL` / `TOOL_ERROR` 事件提取 `tool_name`（`tool_name` / `name` / `step_type`）、`mcp_server`（`mcp_server` / `server_name`）、`tool_state`（标准化 `state`）与紧凑 `tool_detail`（工具参数/输出/错误摘要，单条截断至 2000 字符防止巨型二进制/base64 撑爆日志）。
- **不得改变任何现有 `StreamEventKind` 判定逻辑和现有字段值**。

### 4.3 `agy_provider/turn_stream.py`
- `PromptAttemptState` 增加：
  - `first_text_at: float | None = None`
  - `thinking_chunks: list[str] = field(default_factory=list)`
  - `tool_events: list[dict[str, Any]] = field(default_factory=list)`
  - `tool_call_count: int = 0`
  - `tool_error_count: int = 0`
- `stream_single_prompt()` 新增可选关键字参数（带安全默认值以保持向后兼容）：
  - `turn_started_at: float | None = None`
  - `capture_thinking: bool = False`
  - `capture_tools: bool = False`
- 行为要求：
  - 首次收到非空 `TEXT_DELTA` 或 `TEXT_FULL` 增量时，若 `state.first_text_at is None`，记录 `clock()`。
  - `TOOL_CALL` / `TOOL_ERROR` 计数始终累加；仅当 `capture_tools=True` 时向 `state.tool_events` 追加结构化记录 `{step_id, kind, tool_name, mcp_server, state, detail, elapsed_ms}`（按 `step_id`+`kind` 做合理去重/合并或保留状态跃迁，单轮上限 200 条）。
  - `THINKING` 事件仅当 `capture_thinking=True` 且 `ev.thinking_text` 非空时追加到 `state.thinking_chunks`（对非 delta 重复全量文本做前缀去重）。

### 4.4 `agy_provider/runner.py` & `agy_provider/provider.py`

调用详情的 `capabilities` 固定为请求当时的快照。内部存入 `recorded_flags_json` 的保留键 `_capabilities`，读取时分离。列表省略快照，对外 `recorded_flags` 保持布尔值，旧详情的 `capabilities` 为 null。原 `image_count` 仍指渲染前的图片项。新详情展示 `capabilities.images` 中的 received、allowed、blocked、failed，满足 received = allowed + blocked，failed 是 allowed 的子集。按重放历史、本轮图片、去重转发、Bridge 回图分组，重试时重新渲染同一输入不叠加。白名单及校验状态表示插件设置和可观测的检查，不能据此推导模型端工具定义。

- 定义轻量 `CallLogRecorder` 协议（`Callable[[CallLogRecord], None]` 或对象具备 `record_call(record: CallLogRecord) -> None`），`AgyProcessPool.__init__` 与 `AgyCliProvider.__init__` 接受可选参数 `call_log_recorder: Callable[[CallLogRecord], None] | None = None`；未显式传入时，自动读取模块级注册的共享 recorder（由 `main.py` 随总开关动态绑定/解绑）。
- `stream_turn()` 与 `run_turn()` 新增可选参数 `is_stream: bool = False`（`AgyCliProvider.text_chat_stream` 传 `is_stream=True`，`text_chat` 经 `run_turn` 传 `is_stream=False`）。
- 仅当 `runtime_cfg.call_log_enabled` 为 `True` 且存在有效 recorder 时构造并提交 `CallLogRecord`；总开关为 `False` 时跳过所有大文本收集和序列化，**热路径零额外分配**。
- 覆盖全部终态路径（均只记录 1 条完整记录，不重复记录）：
  - 原生禁搜校验失败且本轮尚未写入 stdin、权限存储不可用、被策略跳过的被动图说使用 `status="blocked"`。在返回、抛出异常或交出最后一个流式结果前提交一次。仅保存基础诊断信息，`error_kind` 为固定原因码，`error_message` 含原因码和策略修订号。始终省略会话标识、消息、工具明细、stderr 和原始上下文。模型已接收本轮内容的请求仍按实际终态记录。
  - `status="success"`：正常返回终态 `LLMResponse`（含 `usage`、`final_text`、`progress_segments`、`num_turns`）。
  - `status="timeout"`：捕获 `TimeoutError`。
  - `status="aborted"`：捕获 `RequestAbortedError` 或 `asyncio.CancelledError` / `GeneratorExit`。
  - `status="error"`：熔断器预检拒绝、CLI 报错、工作区校验失败、流式中断 `role="err"`、空回复耗尽等所有 `AgyProviderError` / `Exception`。
- `effort_retried == True` 时若原本为冷启动，保留冷启动标记并在 `effort_retried=True` 字段体现；`prompt_preview` / `response_preview` 仅在对应子开关为 `True` 时生成（最长 160 字符单行化），关闭对应子开关时必须为空字符串 `""`。
- `raw_contexts` 仅在 `call_log_record_raw_contexts == True` 时构建，结构为 `{"system_prompt": payload.system_text, "messages": [{"role": m.role, "parts": [...]}]}`（图片部分仅记录 `kind="image"`, `image_id`, 以及截断/摘要后的 `image_url`，避免将数 MB base64 写进数据库！）。

---

## 5. Local Read-Only HTTP API & Security（`agy_provider/call_log_web.py`）

### 5.1 服务架构与安全红线
- 使用 AstrBot 已预装的 **`aiohttp.web`**（`AppRunner` + `TCPSite`），**硬编码绑定 `host="127.0.0.1"`**。
- **只读原则**：仅允许 `GET` 与 `HEAD`，其余 HTTP 方法一律返回 `405 Method Not Allowed` JSON。
- **反 DNS Rebinding 与反跨站窃取**：
  - 中间件校验 `Host` 请求头仅允许 `127.0.0.1:<port>`、`localhost:<port>`、`127.0.0.1`、`localhost`（不区分大小写，拒绝任意其他 Host 返回 `403 Forbidden`）。
  - 所有响应附加安全头：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`、`X-Frame-Options: DENY`。
  - **严禁**输出 `Access-Control-Allow-Origin: *`（防止恶意网页跨源读取本机调用日志）。
- **端口冲突与启动容错**：
  - `start()` 若遇 `OSError`（如端口被占用），捕获异常并记录 `logger.warning`，设置 `last_error` 状态属性并保持 `running=False`，**绝不阻断插件 `initialize()` 或聊天服务**。
  - `stop()` 幂等执行 `await runner.cleanup()`，确保 Windows 下端口立即可重用（热重载无缝切换）。

### 5.2 API 契约

1. **`GET /`**
   - 返回 `agy_provider/call_log_ui.html`（`200 OK`，`text/html; charset=utf-8`）。
2. **`GET /api/health`**
   - 返回 `200 OK` JSON：`{"ok": true, "host": "127.0.0.1", "port": <actual_port>, "started_at": <iso_str>}`。
3. **`GET /api/status?window=24h`**
   - `window` 可选 `24h`（默认）、`7d`、`all`。
   - `summary.blocked_count` 为窗口内的拦截数，计入 `total_calls`。成功率和暖命中率的分母为 `total_calls - blocked_count`，分母为零时前端显示破折号。冷暖筛选、冷暖计数、平均耗时和 TTFT 均排除拦截记录。通过 `GET /api/calls?status=blocked` 单独检索拦截记录。
   - 返回 `200 OK` JSON：
     ```json
     {
       "ok": true,
       "url": "http://127.0.0.1:18765/",
       "started_at": "2026-12-07T06:00:00Z",
       "config": {
         "call_log_enabled": true,
         "call_log_port": 18765,
         "call_log_record_prompt": true,
         "call_log_record_response": true,
         "call_log_record_tools": true,
         "call_log_record_thinking": true,
         "call_log_record_raw_contexts": false,
         "call_log_max_records": 2000,
         "call_log_retention_days": 14
       },
       "summary": { "...来自 CallLogStore.get_summary()..." },
       "providers": [ "...来自受管 AgyCliProvider.get_status()..." ]
     }
     ```
4. **`GET /api/calls`**
   - Query 参数：`limit`（默认 `50`，钳制 `1..200`）、`offset`（默认 `0`，`>=0`）、`status`、`provider_id`、`model`、`warm_hit`（`1`/`true`/`warm` 或 `0`/`false`/`cold`）、`session_id`、`q`。
   - 返回 `200 OK` JSON：`CallLogStore.list_calls(...)` 的输出。
5. **`GET /api/calls/{call_id}`**
   - 返回 `200 OK` JSON：`{"item": <CallLogStore.get_call(call_id)>}`；不存在返回 `404 Not Found` `{"error": "not_found"}`。

---

## 6. Frontend Single-Page UI（`agy_provider/call_log_ui.html`）

- **零外部依赖 / 零构建链**：纯单文件 HTML + 内联 CSS + 原生 ES2022 JS，无外部字体/CDN 请求（离线完全可用）。
- **OpenRouter Activity 风格布局**：
  1. **顶栏（Header）**：标题、时间窗口切换（`24h` / `7d` / `All`）、自动刷新控制（`3s` / `5s` / `10s` / `暂停`，默认 `3s`，当页面不可见 `document.hidden` 时自动降频/暂停以省资源）、手动刷新按钮、暗色/亮色主题切换（默认现代深色 Slate 主题，持久化至 `localStorage`）。
  2. **极简汇总指标行（Summary Strip）**：总调用数、成功率 / 错误数、暖会话命中率、总 Token（输入 / 缓存命中 / 输出）、平均耗时 & 平均 TTFT（所有数字采用 `font-variant-numeric: tabular-nums`）。
  3. **运行态只读池与熔断器条（Runtime Pool Bar）**：展示每个受管 Provider 的 `id`、`model`、暖进程数、熔断器状态（`CLOSED` 绿色 / `OPEN` 红色含剩余秒数与原因），可展开查看当前暖会话明细（`session_tail`, `pid`, `cid`, `turns`, `idle`）。**严禁出现任何 reset/删除/修改按钮**。
  4. **筛选工具栏（Filter Bar）**：关键字搜索（防抖 250ms）、状态下拉、模型下拉、Provider 下拉、冷/暖下拉、重置筛选按钮。
  5. **调用列表主表（Activity Table）**：列包含时间（相对时间 + 精确时间 tooltip）、模型 / 挡位（含 Provider badge）、状态徽章、冷/暖标记与冷启动原因、流式/同步标记、Token（`in (+cached) / out`）、耗时（总耗时 + TTFT）、工具数（含报错红点）、Prompt / 错误预览；分页控制（上一页 / 下一页 / 总条数）。
  6. **右侧详情抽屉（Detail Drawer）**：点击任意行展开（支持 `Esc` 关闭、`↑`/`↓` 切换上下条）：
     - 元数据网格（Call ID 可一键复制、时间、Provider、Model/Effort、Session ID、AstrBot CID、`agy_cid`、PID、轮次、冷暖及冷启动原因、重试标记、上下文/发送消息数/图片数）。
     - 报错与 `stderr` 区块（失败时自动置顶高亮展开）。
     - 实际 `stdin` Prompt 区块（含字数统计 + 一键复制；若 `recorded_flags.prompt === false` 显示“未开启该项记录”灰标）。
     - 最终回复 + 工具前过渡句区块（一键复制；遵循 `recorded_flags.response`）。
     - 内部工具 / MCP 调用轨迹时间线（`step_id`, `tool_name`, `mcp_server`, `state`, `elapsed_ms`, `detail`；遵循 `recorded_flags.tools`）。
     - Thinking / Reasoning 折叠区块（遵循 `recorded_flags.thinking`）。
     - 原始 AstrBot `contexts` 折叠区块（遵循 `recorded_flags.raw_contexts`）。
- **XSS 安全**：所有来自日志的文本一律通过 `textContent` 或严格的 HTML 转义函数渲染，绝不对用户输入/模型输出使用未转义的 `innerHTML`。

---

## 7. Plugin Lifecycle & Hot-Reload Wiring（`agy_provider/call_log_service.py` & `main.py`）

- 新增轻量协调类 `CallLogService`（位于 `agy_provider/call_log_service.py`）统一托管 `CallLogStore`、`CallLogWebServer` 与后台异步写入队列（有界 `asyncio.Queue`，防背压）：
  - `async start(config: PluginRuntimeConfig, *, data_dir: Path, providers_getter: Callable[[], list[dict[str, Any]]]) -> None`:
    - 若 `not config.call_log_enabled`：确保 `stop()` 并解绑全局 recorder，不创建 DB、不监听端口。
    - 若 `config.call_log_enabled`：打开 `CallLogStore(<data_dir>/logs/call_logs.db, ...)`、启动有界异步写入 worker、绑定全局 recorder、启动 `CallLogWebServer(host="127.0.0.1", port=config.call_log_port)`。
  - `enqueue(record: CallLogRecord) -> None`: 非阻塞入队（队满时丢弃最旧或当前并打 debug 日志，永不阻塞聊天协程）。
  - `async stop() -> None`: 幂等解绑全局 recorder → drain/关闭写入 worker（短超时 1.5s）→ 关闭 Web 服务释放端口 → 关闭 SQLite 连接释放文件句柄。
  - `get_status_line() -> str`: 供 `/agy status` 展示，如 `call_log: http://127.0.0.1:18765/ (enabled)`、`call_log: enabled (web failed: <reason>)` 或 `call_log: disabled`。
- `main.py` 集成：
  - `Main.initialize()`：更新 `RUNTIME_CONFIG_STORE` 后，调用 `await self._call_log_service.start(...)`（支持冷启动与热重载）。
  - `Main.terminate()`：在 `finally` 中必须 `await self._call_log_service.stop()`，确保热重载或插件卸载时端口与 SQLite 文件句柄彻底释放。
  - `/agy status`：在输出头部追加一行 `call_log` 状态/本机地址。

---

## 8. Commands & Verification

```powershell
# 离线全量单测 + 集成测试
.\.venv\Scripts\pytest.exe tests/ -v --tb=short -m "not live_agy" --ignore-glob="tests/test_host_compat*.py"

# 静态检查与格式校验
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
```

## 9. Boundaries

- **Always**: 保持零新增第三方运行时依赖；所有新模块带完整类型标注与 Google/concise docstrings；所有新增/修改逻辑均附带离线自动化测试；遵循原子化 Git 提交与分支开发。
- **Ask first**: 修改现有核心安全红线（`security.py`）、更改现有 `Provider` 对外行为或新增任何写操作 HTTP 端点。
- **Never**: 监听非 `127.0.0.1` 地址；设置 `Access-Control-Allow-Origin: *`；让日志/Web 异常抛出到聊天回复主链路；在 `call_log_enabled=false` 时创建 DB 文件或占用端口；把 `call_log_*` 纳入 `compute_config_sig`。

## 10. Success Criteria

1. `call_log_enabled=false`（默认）时：无端口监听、无 `call_logs.db` 创建、既有全部单测通过且零行为回归。
2. `call_log_enabled=true` 时：
   - 非流式/流式/无状态/暖命中/冷启动/工具调用/思考输出/超时/报错/中止各类场景均能正确落盘 1 条记录，字段准确（含 `cold_reason`、`ttft_ms`、`latency_ms`、token 差分、tool events）。
   - 各子开关关闭时对应字段为 `None`（且 preview 为空），`recorded_flags` 准确记录当次开关状态。
   - 超出 `call_log_max_records` 或 `call_log_retention_days` 时自动清理旧记录。
   - 本机 HTTP 服务严格绑定 `127.0.0.1`，全部只读 API 与防 DNS Rebinding / 防 405 / 无通配 CORS 校验通过；端口冲突时不阻断插件启动。
   - 浏览器打开本机页面可正常渲染汇总条、只读池/熔断器状态、筛选/搜索、自动刷新与详情抽屉，且无控制台报错与 XSS 漏洞。
   - 插件热重载（`terminate()` → `initialize()`）与配置切换后端口、DB 句柄干净释放并按新配置生效，`/agy status` 正确显示本地 URL。
3. `pytest` 全绿、`ruff check .` 与 `ruff format --check .` 零错误。

## 11. Out of Scope (Deferred)

- 趋势折线图/多维统计报表与计费估算
- 远程/局域网访问与账号鉴权
- Web 端写操作（reset、修改配置、清空日志、请求重放）
- QQ 聊天内 `/agy logs` 指令
- Prometheus / OpenTelemetry 导出
