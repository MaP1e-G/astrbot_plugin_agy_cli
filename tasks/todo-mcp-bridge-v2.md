# Todo: AstrBot 工具通用 MCP Bridge（V2）

- **Source spec**: [`SPEC-mcp-bridge-v2.md`](../SPEC-mcp-bridge-v2.md)（approved rev5）
- **Plan**: [`plan-mcp-bridge-v2.md`](plan-mcp-bridge-v2.md)

## rev5 验收（2026-12-09）

分支 `feat/mcp-bridge-v2`。首轮验收基线为 `e288161`。

- [x] 默认关闭、双开关否决、私群名单与模型覆盖隔离、显式清空和有效签名。见 `tests/test_config.py`、`tests/test_bridge_integration.py`；群名单不会继承私聊名单。
- [x] 每次群聊调用只读解析资源、旧设置、默认策略。测试区分读取失败与覆盖缺省，覆盖 admin、旧版能力、原始宿主权限拒绝与轮中策略更新。见 `tests/test_bridge_executor.py`、`tests/test_host_compat_bridge_group.py`。
- [x] 生产 `AgyCliProvider.text_chat_stream` 使用两个真实 AstrBot 4.30.3 群事件、同一 OS 子进程 PID 和进程凭证。验证 A 的工具可见范围、B 的群历史和第三方工具、两人的宿主鉴权上下文，以及 B 的 admin 工具拒绝。宿主群历史查询限定在当前群。见 `tests/test_host_compat_bridge_group.py`。
- [x] 独立群聊空窗用例验证 list/ping 不污染、已鉴权 call 被拒且永久 taint、旧凭证返回 401、新 PID 与新凭证。另测工具超时、取消通知、终态时仍有在途任务，以及终态前关闭流时销毁进程。真实宿主 ToolLoopAgentRunner 验证终态后关闭流保暖。见 `tests/test_runner.py`、`tests/test_bridge_service.py`、`tests/test_host_compat_bridge.py`。
- [x] 管理命令区分私群名单、管理员策略屏蔽与策略不可读，保留三种监听状态，独立报告群开关、计数和模型覆盖（包括关闭时与显式空名单）。测试验证命令及日志凭证脱敏。面板、中文配置与架构采用同一风险提示，中英文 README、CHANGELOG、配置、命令与架构同步。见 `tests/test_bridge_admin.py` 与 `_conf_schema.json`。
- [x] 完整离线 pytest **230 passed, 5 deselected**（排除 `live_agy`）；AstrBot **4.30.3** 真实宿主 unittest **15 passed**；`ruff check .`、`ruff format --check .`（65 个文件）、Python 3.12 `compileall`、`git diff --check` 全部通过。

### 合并前修补复验

- [x] 离线 pytest **266 passed, 5 deselected**。新增覆盖工具返回值、三种调用入口的签名裁剪、发现阶段的空 Schema、旧权限配置回退、群工具目录标记，以及关闭 Bridge 后的历史工作区清理。
- [x] AstrBot **4.30.3** 真实宿主 **15 passed**。Ruff lint、65 个文件的格式检查、Python 3.12 编译与 Git 差异检查通过。
- [x] 真实 **agy 1.5.27** 与 AstrBot 4.30.3 使用隔离工作区，仅启用群名单。`/agy tools` 显示群开关和已列入的群历史工具。模型经 Bridge 调用宿主 `get_group_message_history`，查询限定在测试群，回复匹配合成历史中的随机标记。

真实 QQ 平台收发尚未联调。AstrBot 4.24–4.28 使用能力模拟覆盖。

---

## Phase 1 — Foundation, Core Bridge Stack & Vertical Slices

### Task 1: Bridge 配置契约与内容寻址不可变工作区
**Description:** 在 `_conf_schema.json` 与 `agy_provider/config.py` 新增 5 项 Bridge 全局配置、私聊和群聊各自的单模型工具名单覆盖及 `compute_config_sig()` 扩展；在 `agy_provider/security.py` 实现内容寻址不可变工作区 `ensure_bridge_workspace()`（含工作区命中 `.agents/plugins/<plugin>/` 目录同步与元数据缓存支持）和 `prune_bridge_workspaces()`。
- **Acceptance criteria:**
  - [x] `_conf_schema.json` 与 `PluginRuntimeConfig` 新增 `bridge_enabled=False`、`enabled_bridge_tools=()`、`bridge_allow_group_chat=False`、`enabled_group_bridge_tools=()`、`bridge_tool_timeout_seconds=60`（钳制 `5..300`）；全局 `bridge_enabled=False` 拥有最高否决权；`compute_config_sig()` 纳入 `bridge_enabled_for_turn` 与 `effective_bridge_tools`（严禁纳入端口/Token）。
  - [x] `ensure_bridge_workspace()` 生成 `<data_dir>/workspace_bridges/wb_<cfg_hash>/`，绝不修改用户主 `<workspace_dir>/.agents/`，仅复制命中 `effective_mcp` 的主工作区 MCP 条目与 `.agents/plugins/<plugin>/`，注入静态 `"astrbot_bridge"` 条目（Windows 优先 `pythonw.exe`，零端口/零 Token），支持元数据签名快路径缓存。
  - [x] `prune_bridge_workspaces()` 仅回收不在受保护集合内的陈旧 `wb_*` 目录；两组不同 MCP 白名单并发调用互不踩踏。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/test_config.py tests/test_security.py -v`
  - [x] `.\.venv\Scripts\ruff.exe check agy_provider/config.py agy_provider/security.py tests/test_config.py tests/test_security.py`
- **Dependencies:** None
- **Files likely touched:** `_conf_schema.json`, `agy_provider/config.py`, `agy_provider/security.py`, `tests/test_config.py`, `tests/test_security.py`
- **Estimated scope:** Medium (5 files)

---

### Task 2: 严格受限包装器解包、Layer 3 硬屏蔽与 `/agy tools` 诊断目录
**Description:** 新建 `agy_provider/bridge_tools.py`，实现仅针对已知 AstrBot `_PermissionGuardedTool` 的受限解包、Layer 3 与未知 `_wrapped` 代理硬屏蔽分类、MCP Tool Schema 转换、已知内置动态工具目录发现及 `/agy tools` 格式化输出。
- **Acceptance criteria:**
  - [x] `unwrap_known_host_tool()` 仅解包精确匹配 `astrbot.core.provider.func_tool_manager._PermissionGuardedTool` 的包装器并提取 `(raw_tool, perm_mgr, resource_key)`；未知带 `_wrapped` 代理一律返回 `blocked_reason="unknown_proxy"`。
  - [x] `classify_bridge_tool()` 双层检查外层与已知底层对象，硬屏蔽 `external_mcp`（`MCPTool`）、`handoff_tool`、`background_task`（含被包装后未复制属性的底层 `is_background_task=True`）、`inactive` 与 `unknown_proxy`。
  - [x] 实现稳定排序的 `build_mcp_tool_schemas()` 与 `/agy tools` 视图（准确归类 `[ALLOW]` / `[DENY]` / `[BLOCKED: <reason>]` / `[MISSING]` 及 `[HIGH-RISK]` 提示）。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/test_bridge_tools.py -v`
  - [x] `.\.venv\Scripts\ruff.exe check agy_provider/bridge_tools.py tests/test_bridge_tools.py`
- **Dependencies:** Task 1
- **Files likely touched:** `agy_provider/bridge_tools.py`, `tests/test_bridge_tools.py`
- **Estimated scope:** Small (2 files)

---

### Task 3: 受控工具执行器 — Slice A（三合一鉴权、Schema 校验、Turn 串行锁、绝对 deadline 与 Layer 1 文本/JSON）
**Description:** 新建 `agy_provider/bridge_executor.py`，实现 `tools/call` 服务端三合一单一约束、JSON Schema 参数校验与签名裁剪、显式宿主权限校验（`_check_tool_permission`）、Turn 级 `exec_lock` 串行化、全链路绝对 `tool_deadline` + 取消竞争，以及 Layer 1 文本/`structuredContent`/`isError` 与 `MAX_TOOL_RESULT_CHARS = 65536` 截断。
- **Acceptance criteria:**
  - [x] 三合一约束缺一即拒且 handler 调用次数为 `0`（含“人设允许、Bridge 白名单遗漏”与未知 `_wrapped` 代理）。
  - [x] 绝对 `tool_deadline`（`remaining <= 0` 立即拒调，严禁透支）覆盖排队等 `exec_lock`、慢权限查询与执行全流程；同 Turn 并发调用严格串行不冲突。
  - [x] 正确保留 `isError=True`、序列化仅含 `structuredContent` 的 `CallToolResult`、对超长输出按 `MAX_TOOL_RESULT_CHARS = 65536` 字符截断；JSON Schema 不合规参数返回可读错误。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/test_bridge_executor.py -v`
  - [x] `.\.venv\Scripts\ruff.exe check agy_provider/bridge_executor.py tests/test_bridge_executor.py`
- **Dependencies:** Task 2
- **Files likely touched:** `agy_provider/bridge_executor.py`, `tests/test_bridge_executor.py`
- **Estimated scope:** Small (2 files)

---

### Task 4: 受控工具执行器 — Slice B（Layer 2 连续 `yield`、审核拦截、`ViewResult`、`ImageContent` 与前后钩子隔离）
**Description:** 完善 `agy_provider/bridge_executor.py`，接入受控 `call_local_llm_tool()` 逐项消费循环，在宿主发送/渲染前完成 `ViewResult` 拦截与回复审核阻断，支持连续多段 `yield` 按序发送、`ImageContent` 经会话 `MediaCacheManager` 清洗落盘，以及前钩子前保存/后钩子后最外层恢复 `event.result`。
- **Acceptance criteria:**
  - [x] 普通模式下装饰器工具连续两次 `yield` 按顺序各调用一次 `event.send()`（无首项丢失）；开启 `content_safety.also_use_in_response` 后 `event.send` 调用次数严格为 `0`（纯文本折回模型）；返回 `ViewResult` 时 `emit_view` 调用次数严格为 `0`。
  - [x] 前钩子 `OnUsingLLMToolEvent` 与后钩子 `OnLLMToolRespondEvent` 均改写 `event.set_result(...)` 时，最外层 `finally` 准确恢复原值、零结果泄漏给主回复。
  - [x] `ImageContent` 经 `MediaCacheManager` 落盘到当前会话目录并注入 `format_media_prompt_hint(...)`。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/test_bridge_executor.py -v`
  - [x] `.\.venv\Scripts\ruff.exe check agy_provider/bridge_executor.py tests/test_bridge_executor.py`
- **Dependencies:** Task 3
- **Files likely touched:** `agy_provider/bridge_executor.py`, `tests/test_bridge_executor.py`
- **Estimated scope:** Small (2 files)

---

### Task 5: 回环 `BridgeService` 与纯标准库 `stdio` 转发适配器
**Description:** 实现 `agy_provider/bridge_service.py`（`127.0.0.1:0` `aiohttp.web` 服务、Host 防 DNS Rebinding、一次性 `bootstrap_token` 握手、永久单向 `tainted` 状态机、`bind_turn()` 原子检查、终态前 `close_turn()` 检查点、MCP `SUPPORTED_MCP_PROTOCOL_VERSIONS` 协商）与 `mcp_servers/astrbot_bridge_adapter.py`（零第三方依赖纯标准库 `stdio` JSON-RPC 2.0 转发、独立取消转发与 EOF 清理）。
- **Acceptance criteria:**
  - [x] `BridgeService` 硬编码绑定 `127.0.0.1:0`、校验 `Host`（403）、拒绝非 POST（405）、无通配 CORS、日志零 Token 明文；一次性 `bootstrap_token` 重放返回 `401`；未知 MCP 版本降级返回 `"2025-11-25"`。
  - [x] 已鉴权 `tools/call` 在无活跃绑定时被拒并永久置 `slot.tainted = True`（`tools/list` / `ping` 不触发）；`bind_turn()` 原子拒绝 `revoked | tainted` 槽位；`close_turn()` 先关闭调用入口再检查在途任务/超时/取消决定可否复用。
  - [x] `astrbot_bridge_adapter.py` 零第三方依赖且无 `logging` 污染 `stdout`，握手后清除自身 `AGY_BRIDGE_BOOTSTRAP_TOKEN` 环境变量，工作线程繁忙时仍可独立转发 `notifications/cancelled`，`stdin` EOF 干净退出。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/test_bridge_service.py tests/test_bridge_adapter.py -v`
  - [x] `.\.venv\Scripts\ruff.exe check agy_provider/bridge_service.py mcp_servers/astrbot_bridge_adapter.py tests/test_bridge_service.py tests/test_bridge_adapter.py`
- **Dependencies:** Task 1, Task 2 (可与 Task 3–4 并行，按 `BridgeExecutorFn` 契约衔接)
- **Files likely touched:** `agy_provider/bridge_service.py`, `mcp_servers/astrbot_bridge_adapter.py`, `tests/test_bridge_service.py`, `tests/test_bridge_adapter.py`
- **Estimated scope:** Medium (4 files)

---

### Checkpoint 1: After Tasks 1–5
- [x] `.\.venv\Scripts\pytest.exe tests/test_config.py tests/test_security.py tests/test_bridge_tools.py tests/test_bridge_executor.py tests/test_bridge_service.py tests/test_bridge_adapter.py -v` 全绿
- [x] `.\.venv\Scripts\ruff.exe check .` 零告警
- [x] 核对 `BridgeService`、`bridge_executor.py` 与 `astrbot_bridge_adapter.py` 之间契约无缝衔接

---

## Phase 2 — Process Pool, Provider & Plugin Lifecycle Wiring

### Task 6: `AgyProcessPool` 与 `AgyCliProvider` 集成（槽位生命周期、终态前撤权、`GeneratorExit` 保留与 ContextVar 解耦）
**Description:** 更新 `agy_provider/runner.py` 与 `agy_provider/provider.py`：引入独立的 `_ACTIVE_BRIDGE_CTX_VAR`（与进度推送完全解耦）、支持 `BridgeService` 槽位分配/环境变量注入/不可变 `workspace_bridges/wb_<cfg_hash>` 路由、在 `yield final_response` 前执行 `close_turn()` 并遵循 `if not turn_completed:` 保留正常流式 `GeneratorExit` 暖进程、关闭句柄同步吊销槽位、无状态调用仅关 Bridge 保留原生 MCP。
- **Acceptance criteria:**
  - [x] `runner.py` 正常终态在 `yield final_response` 前调用 `close_turn()`；`turn_completed == True` 且 `reusable == True` 时，流式消费端 `aclose()` 注入 `GeneratorExit` **保留暖进程**；`not turn_completed` 或 `reusable == False` 时销毁进程并吊销槽位。
  - [x] 无状态调用仅关闭 Bridge，原生 `enabled_mcp_servers` 继续遵循主工作区/`workspace_nomcp` 路由；`_evict_idle_and_excess()` 同步回收陈旧 `wb_*` 工作区。
  - [x] `provider.py` 将 Bridge 上下文绑定与 `_ACTIVE_LLM_EVENT_VAR` 彻底解耦，流式与非流式均正常消费 Bridge 上下文。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/test_runner.py tests/test_provider.py -v`
  - [x] `.\.venv\Scripts\ruff.exe check agy_provider/runner.py agy_provider/provider.py tests/test_runner.py tests/test_provider.py`
- **Dependencies:** Tasks 1–5
- **Files likely touched:** `agy_provider/runner.py`, `agy_provider/provider.py`, `tests/test_runner.py`, `tests/test_provider.py`
- **Estimated scope:** Medium (4 files)

---

### Task 7: `main.py` 生命周期、真实钩子时序（含 4.24 兼容与关闭快路径）、`/agy tools` 与端到端集成测试
**Description:** 更新 `main.py` 托管 `BridgeService` 启停（含启动日志打印 `127.0.0.1:<port>`、热重载释放端口/槽位）、按真实顺序 `on_agy_llm_request -> on_agy_agent_begin` 捕获上下文（含 `bridge_enabled=False` 零开销快路径与 `hasattr(run_context, "tools")` 4.24 兼容）、更新 `/agy status` 并新增管理员指令 `/agy tools`；编写完整端到端集成测试 `tests/test_bridge_integration.py`。
- **Acceptance criteria:**
  - [x] `bridge_enabled=False` 时 `on_agy_llm_request` / `on_agy_agent_begin` 直跳快路径零额外开销；开启时先由 `on_agy_llm_request` 存元数据与 `req.func_tool`，再由条件挂载的 `on_agy_agent_begin` 存 `run_context` 并按 `hasattr(run_context, "tools")` 兼容 4.24–4.30+，全路径严禁空集回退全局。
  - [x] `/agy status` 输出 `bridge:` 状态/地址（无 Token）与单模型 `bridge_tools` 覆盖；`/agy tools` 绑定 `PermissionType.ADMIN` 并按 `[ALLOW]`/`[DENY]`/`[BLOCKED]`/`[MISSING]` 输出。
  - [x] `tests/test_host_compat_bridge_group.py`、`tests/test_runner.py`、`tests/test_bridge_integration.py` 和 `tests/test_bridge_admin.py` 合计覆盖：同群 A/B 复用同 PID（含流式 `aclose()` 保留）+ B 权限重校验、未绑定窗口拒调永久 `tainted`、异常/取消强制重建新 PID、人设排除工具仍被拒、并发不同白名单冷启动、与 `google_lens`/`memewiki`/工作区插件 MCP 共存、热重载干净释放端口。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/test_bridge_integration.py tests/test_provider.py -v`
  - [x] `.\.venv\Scripts\pytest.exe tests/ -v --tb=short -m "not live_agy" --ignore-glob="tests/test_host_compat*.py"`
- **Dependencies:** Task 6
- **Files likely touched:** `main.py`, `agy_provider/__init__.py`, `tests/test_bridge_integration.py`
- **Estimated scope:** Medium (3 files)

---

### Checkpoint 2: After Tasks 6–7
- [x] 离线全量 `pytest`（含所有既有 V1、Call Logs Viewer 与新增 Bridge 单元/集成测试）100% 通过
- [x] `.\.venv\Scripts\ruff.exe check .` 与 `.\.venv\Scripts\ruff.exe format --check .` 零告警

---

## Phase 3 — Host Compatibility, Documentation & Final Verification

### Task 8: AstrBot `4.30.3` 真实宿主兼容测试与 `4.24` 形态回归
**Description:** 新建 `tests/test_host_compat_bridge.py`，直接导入本地 `E:\Project\Github\AstrBot`（`4.30.3`）真实 `FunctionToolManager`（真实 `_PermissionGuardedTool`）、`GetGroupMessageHistoryTool`、`MainAgentHooks`、`ContextWrapper` 与 `ToolLoopAgentRunner` 验证全部宿主契约，并模拟 `4.24` 无 `.tools` 字段的 `ContextWrapper` 形态。
- **Acceptance criteria:**
  - [x] 经真实 `FunctionToolManager.get_full_tool_set()` 包装的外部 `MCPTool` 与 `is_background_task=True` 工具无法列出、无法调用；真实包装的装饰器工具连续两次 `yield` 按顺序各发一次、开启回复审核后 `event.send == 0`、`ViewResult` 时 `emit_view == 0`。
  - [x] 真实 `GetGroupMessageHistoryTool` 通过 Bridge 端到端调用返回群历史结果；真实 `ToolLoopAgentRunner` 流式消费 `final_response` 后 `aclose()` 触发 `GeneratorExit` 时暖进程保留不销毁。
  - [x] 模拟 AstrBot `4.24`（`on_agent_begin` 传入无 `.tools` 的 `ContextWrapper`）正确沿用 `on_llm_request` 的 `req.func_tool` 且保留显式空集。
- **Verification:**
  - [x] `$env:PYTHONPATH = "E:\Project\Github\AstrBot"; & "$env:ASTRBOT_DIR\backend\python\python.exe" -m unittest discover -s tests -p "test_host_compat*.py" -v`（或本机对应 Python 3.12 环境）
- **Dependencies:** Task 7
- **Files likely touched:** `tests/test_host_compat_bridge.py`
- **Estimated scope:** Small (1 file)

---

### Task 9: 中英文文档同步、管理员标准风险说明与终态全量验收
**Description:** 同步更新中英文 README、配置参考、命令说明、架构说明与更新记录，纳入 SPEC §5.7 的标准跨发言人暖复用风险说明、Layer 1/2 能力与 Layer 3/未知代理硬屏蔽限制、本地同信任域边界及 `astrbot_bridge` 保留名；运行全量自动化检查与字节码编译校验。
- **Acceptance criteria:**
  - [x] 中英文 `configuration.md`、`commands.md`、`architecture.md`、`README*.md`、`CHANGELOG*.md` 完整记录 5 项新增全局配置、私聊及群聊的单模型名单覆盖、`/agy tools`、Layer 1/2/3 边界与标准管理员风险说明原文。
  - [x] 全量离线 `pytest`、真实宿主兼容测试、`ruff check .`、`ruff format --check .` 与 Python 3.12 `compileall` 全部零错误通过。
- **Verification:**
  - [x] `.\.venv\Scripts\pytest.exe tests/ -v --tb=short -m "not live_agy" --ignore-glob="tests/test_host_compat*.py"`
  - [x] `.\.venv\Scripts\ruff.exe check .`
  - [x] `.\.venv\Scripts\ruff.exe format --check .`
- **Dependencies:** Task 8
- **Files likely touched:** `README.md`, `README_en.md`, `docs/configuration.md`, `docs/en/configuration.md`, `docs/commands.md`, `docs/en/commands.md`, `docs/architecture.md`, `docs/en/architecture.md`, `CHANGELOG.md`, `CHANGELOG_en.md`
- **Estimated scope:** Medium (docs only)

---

### Checkpoint 3: Complete & Ready for Review
- [x] 所有 Tasks 1–9 勾选完成
- [x] `SPEC-mcp-bridge-v2.md` §9 全部 Success Criteria 逐条核对有自动化测试证据
- [x] 准备进入 `code-review-and-quality` 审阅与真机冒烟联调
