# Implementation Plan: AstrBot 工具通用 MCP Bridge（V2）

- **Source spec**: [`SPEC-mcp-bridge-v2.md`](../SPEC-mcp-bridge-v2.md)（approved rev5）
- **Confirmed intent**: [`docs/intent/mcp-bridge-v2.md`](../docs/intent/mcp-bridge-v2.md)
- **Suggested feature branch**: `feat/mcp-bridge-v2`（进入 Phase 4 前先与维护者确认基准分支）

---

## rev5 实施与验收顺序

1. 新增默认关闭的独立群聊开关和群名单。按会话类型解析覆盖，以生效名单生成进程签名；保留无状态快路径。
2. 按 4.30.3 宿主源码实现只读权限策略解析。群聊在每次调用前拒绝 admin 策略及读取失败，随后用原始事件执行宿主校验。覆盖资源、旧设置、默认值、轮中更新及旧宿主。
3. Provider、runner 和服务按群会话绑定暖进程，Turn 持有实际发言人。生产入口分开验证 A/B 正常复用与空窗拒调换凭证。复用现有协议、终态前撤权、取消与在途清理。
4. 更新工具目录与状态命令、配置提示与中英文文档；执行离线、真实宿主、格式与编译验收。

## 1. Overview

在 `astrbot_plugin_agy_cli` 内交付全自动托管的本地 MCP Bridge（V2），通过「`agy` → 纯标准库 `stdio` 转发适配器（`mcp_servers/astrbot_bridge_adapter.py`，Windows 走 `pythonw.exe`）→ 插件进程内 `127.0.0.1:0` 回环 HTTP 服务（`BridgeService`）→ 宿主受控执行器（`bridge_executor.py`）」链路，以**默认全禁 + 显式工具名白名单 + 仅已知宿主包装器解包 + Layer 3/未知代理硬屏蔽**将 AstrBot 本地函数工具安全桥接给 `agy`，同时零破坏 V1 原生 MCP、暖进程池增量续聊与 Call Logs Viewer。

---

## 2. Dependency Graph & Vertical Slice Map

按底层依赖自底向上拆分，同时遵循“先跑通同步查询工具 → 再补齐 Layer 2 副作用/图片/钩子 → 再接入进程池/生命周期/运维 → 最后宿主兼容测试与文档收口”的垂直切片节奏：

```text
[Task 1: Config & Immutable Bridge Workspaces]
  (_conf_schema.json, config.py, security.py)
       │
       ├──▶ [Task 2: Tool Unwrapping, Layer-3 Blocking & /agy tools Catalog]
       │      (bridge_tools.py, test_bridge_tools.py)
       │             │
       │             ▼
       │    [Task 3: Controlled Executor — Slice A (Sync Text/JSON/isError/Auth/Lock/Deadline)]
       │      (bridge_executor.py, test_bridge_executor.py)
       │             │
       │             ▼
       │    [Task 4: Executor — Slice B (Layer 2 yield/Audit/ViewResult/ImageContent/Hooks)]
       │      (bridge_executor.py, test_bridge_executor.py)
       │             │
       ├──▶ [Task 5: Loopback BridgeService & Stdlib stdio Adapter] ◄── (可与 Task 4 并行开发契约后联调)
       │      (bridge_service.py, mcp_servers/astrbot_bridge_adapter.py,
       │       test_bridge_service.py, test_bridge_adapter.py)
       │             │
       ▼             ▼
[Checkpoint 1: Core Bridge Stack Green (Tasks 1–5)]
       │
       ▼
[Task 6: Runner & Provider Integration (Slots, Turn Close Before Yield, GeneratorExit, 4.24/4.30 ContextVar)]
  (runner.py, provider.py, test_runner.py, test_provider.py)
       │
       ▼
[Task 7: Main Lifecycle, /agy tools & /agy status Wiring + E2E Integration Tests]
  (main.py, tests/test_bridge_integration.py)
       │
       ▼
[Checkpoint 2: Full Offline E2E Green (Tasks 6–7)]
       │
       ▼
[Task 8: Host-Compat Tests (AstrBot 4.30.3 Real Manager/Tools/Hooks + 4.24 Fallback)]
  (tests/test_host_compat_bridge.py)
       │
       ▼
[Task 9: Bilingual Docs, Risk Disclosures & Final Verification]
  (README*.md, docs/*, CHANGELOG*.md, full pytest / ruff / compileall)
```

---

## 3. Architecture Decisions & Guardrails

1. **零侵入不可变工作区（Task 1）**：绝不修改用户主 `<workspace_dir>/.agents/`；按最终静态 `mcp_config.json` + 命中 `.agents/plugins/<plugin>/` 目录内容摘要落入 `<plugin_data_dir>/workspace_bridges/wb_<cfg_hash>/`，并基于 `(relpath, size, mtime_ns)` 做暖路径元数据缓存避免每轮整目录读盘；无状态调用仅关闭 Bridge，原生 MCP 继续按 `effective_mcp` 路由。
2. **严格受限解包与三合一调用约束（Task 2–3）**：仅解包精确匹配 `astrbot.core.provider.func_tool_manager._PermissionGuardedTool` 的宿主包装器，未知带 `_wrapped` 代理一律判定 `unknown_proxy` 拒接；`tools/call` 强制同时校验 `slot.allowed_tool_names` + `binding.host_tools_by_name` + `classify_bridge_tool(tool)`。
3. **在宿主副作用发生之前拦截（Task 4）**：不盲调会在外部无法拦截前就执行 `emit_view()`/`event.send()` 的 `FunctionToolExecutor._execute_local()`，改为显式调用 `_mgr._check_tool_permission()` + 受控 `call_local_llm_tool()` 逐项拦截，确保 `ViewResult`（`emit_view == 0`）、回复审核（`event.send == 0`）与连续多段 `yield`（按序全发）均精确可控，且最外层 `finally` 在后钩子完成后恢复 `event.result`。
4. **永久单向 `tainted` 状态机与流式 `GeneratorExit` 保留（Task 5–6）**：仅已鉴权 `tools/call` 无活跃绑定时永久置 `slot.tainted = True`（`tools/list`/`ping` 不触发）；`bind_turn()` 原子检查 `revoked | tainted`；正常终态在 `yield final_response` 前调用 `close_turn()` 撤权，随后因宿主 `aclose()` 注入的 `GeneratorExit` 按 `turn_completed == True and reusable == True` 保留暖进程不销毁。
5. **4.24–4.30+ 字段能力探测与默认关闭快路径（Task 6–7）**：`bridge_enabled == False` 时请求钩子零额外开销直跳；开启时遵循真实顺序 `on_agy_llm_request`（先）→ `on_agy_agent_begin`（后），按 `hasattr(run_context, "tools")` 兼容 4.24 无 `.tools` 字段的 `ContextWrapper`，全路径严禁空集回退全局工具表。

---

## 4. Parallelization Opportunities

- **可并行**：Task 1 完成后，**Task 2+3+4（工具分类与执行器）** 与 **Task 5（回环 HTTP 服务与纯标准库 `stdio` 适配器，基于 `BridgeExecutorFn` 协议解耦）** 零文件重叠，可并行推进。
- **必须串行**：Task 6（`runner.py`/`provider.py` 集成）依赖 Task 1–5；Task 7（`main.py` 与端到端集成）依赖 Task 6；Task 8（宿主兼容）与 Task 9（文档与全量验收）在集成稳定后执行。

---

## 5. Risks & Mitigations

| 风险 | 影响 | 缓解策略 |
|---|---|---|
| Windows 下 `pythonw.exe` 或 `stdio` 缓冲导致适配器卡顿/黑框 | 高 | 优先解析同目录 `pythonw.exe`；适配器 `stdout` 逐行 `flush()` 且不导入 `logging`；独立轻量线程处理 `notifications/cancelled` 避免被慢工具阻塞。 |
| AstrBot `4.24` 与 `4.30.3` 内部模块/字段差异引发运行期报错 | 高 | 所有 `4.30+` 符号均按能力探测（`getattr`/`hasattr`）与 `try/except ImportError` 保护；Task 8 实跑本地 `AstrBot 4.30.3` 兼容测试并在单测中模拟 `4.24` 无 `.tools` 形态。 |
| 并发冷启动踩踏工作区或无状态调用破坏既有 V1 测试 | 中 | 内容寻址 `workspace_bridges/wb_<cfg_hash>/` 隔离不同白名单；无状态调用仅清零 Bridge 白名单，保留原有 `effective_mcp` 路由；运行既有 `test_security.py` / `test_runner.py` 回归守护。 |
| 流式 `aclose()` 触发 `GeneratorExit` 误杀暖进程 | 高 | `runner.py` 沿用 `turn_completed` 判据，在 `yield final_response` 前完成 `close_turn()` 并保存 `bridge_reusable`，专门编写流式 `aclose()` 暖复用回归测试。 |
| Token 或敏感信息意外写入磁盘/日志 | 高 | 配置与工作区仅存静态命令路径；日志、`/agy status`、`/agy tools` 与异常文案严禁输出 `bootstrap_token` / `process_token`，单测显式断言零明文泄漏。 |

---

## 6. Verification Checkpoints

- **Checkpoint 1（Tasks 1–5 完成后）**：配置、不可变工作区、工具分类/解包、Layer 1+2 执行器、回环 HTTP 服务与 `stdio` 适配器全部单元测试通过，`ruff check` 零告警。
- **Checkpoint 2（Tasks 6–7 完成后）**：`runner.py` / `provider.py` / `main.py` 全链路打通，所有离线单元与端到端集成测试（含同群 A/B 暖复用、流式 `GeneratorExit` 保留、未绑定窗口永久 `tainted`、并发冷启动、热重载端口释放、`/agy tools`）全部通过。
- **Checkpoint 3（Tasks 8–9 完成后）**：本地 `AstrBot 4.30.3` 真实宿主兼容测试通过，中英文文档与标准风险说明更新完毕，全量 `pytest`、`ruff check`、`ruff format --check` 与 Python 3.12 `compileall` 全绿。
