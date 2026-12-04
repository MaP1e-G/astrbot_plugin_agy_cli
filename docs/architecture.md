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
| [`main.py`](../main.py) | AstrBot `Star` 入口：注册/注销 `agy_cli_chat_completion` 适配器、配置热重载（跨重载清池并保留非受管 Provider）、`on_llm_request` / `on_llm_response` 事件绑定、`/agy` 管理员指令。 |
| [`agy_provider/provider.py`](../agy_provider/provider.py) | `AgyCliProvider` 适配器：实现 `text_chat()`、`text_chat_stream()`、`get_models()`、`test()`、`terminate()`，以及基于 `contextvars.ContextVar` 的任务级事件绑定（杜绝同群并发串台）。 |
| [`agy_provider/runner.py`](../agy_provider/runner.py) | `AgyProcessPool`：进程池生命周期（LRU 淘汰、空闲 TTL 清理、轮次上限回收、并发信号量与每会话互斥锁、不可逆卸载与重置串行化、无状态临时配置与媒体回收）。 |
| [`agy_provider/turn_stream.py`](../agy_provider/turn_stream.py) | 单轮 NDJSON I/O 编排：带 `deadline` / `abort_signal` / `shutdown_event` 的 `await_io()`、按步骤分段缓存与限时先发过渡句、无正文空回复单层追问、权限拒绝双通道识别。 |
| [`agy_provider/protocol.py`](../agy_provider/protocol.py) | NDJSON 协议解析：事件归一化（`init` / `tool_call` / `tool_error` / `thinking` / `text_delta` / `text_full` / `result`）、累计 Token 用量增量计算、错误分类、过渡句去重裁剪。 |
| [`agy_provider/context_sync.py`](../agy_provider/context_sync.py) | 双视图上下文同步（Render View / Fingerprint View）、Checkpoint 过滤（兼容 AstrBot 4.24–4.30+）、QQ 合并转发图片提取（去重与单轮上限 8 张）、AstrBot 4.30+ 原图安全还原与不可达路径剥离。 |
| [`agy_provider/media.py`](../agy_provider/media.py) | 媒体入库管线：5 种来源读取（本地路径 / `file://` / `data:` / `base64://` / HTTP）、魔数校验、PNG 块白名单与 JPEG 元数据剥离、手机竖拍 EXIF 旋正、`_SafeResolver` SSRF 防护与每会话 LRU 淘汰。 |
| [`agy_provider/security.py`](../agy_provider/security.py) | 纵深安全边界：洁净工作区校验（仅允许 `.media_cache` / `.agents`，拦截软链/Junction）、三来源 MCP 发现、最小权限 `--settings` 原子写入与旧配置回收、每会话隔离目录分配。 |
| [`agy_provider/cli_exec.py`](../agy_provider/cli_exec.py) | `agy` 可执行文件自动探测、命令行参数组装、代理环境变量构建、`CircuitBreaker` 熔断器、跨平台进程树强杀。 |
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
5. **媒体下载 SSRF 防护**：直连通过 `_SafeResolver` 拦截环回/私网/链路本地/云元数据地址；配置显式代理时，本地 DNS 污染（如 `0.0.0.0`）或解析失败可安全回退到代理，但已确认为云元数据（`169.254.169.254` 等）的目标始终硬拦截。
6. **原图还原防伪造边界**：解析 AstrBot 4.30+ 的 `[Image N: original path ...]` 时，跳过用户正文 `parts[0]`，预拦截 Windows UNC / 设备命名空间路径（防 SMB/NTLM 探测），校验真实路径严格位于 `get_astrbot_temp_path()` 内且编号与剩余图片连续对应，最后剥离所有不可达宿主机路径提示。

### 3.3 工具前即时过渡句推送

- **同群并发隔离**：在 `on_agy_llm_request` 中将当前请求的 `AstrMessageEvent` 存入 `contextvars.ContextVar`（AstrBot 4.30+ 在同一 `asyncio.Task` 内串联钩子与 `text_chat()`），同群多名成员同时提问时各自引用自己的原消息，互不串台。
- **分段缓存与去重**：按步骤分段缓存文本，收到 `TOOL_CALL` / `TOOL_ERROR` 时立即推送（单轮最多 2 次）；最终答复通过 `strip_sent_progress_prefix()` 剥离已推送片段，避免重复输出。
- **不拖垮最终答复**：推送调用通过 `await_io()` 施加独立短超时（上限 `5.0s`，且为后续读取 CLI 结果预留至少 `min(5.0s, remaining * 0.5)`）。若平台发送卡住超时，自动取消该次推送并保留文字在最终答复中发出。
- **安全与流式避让**：开启 AstrBot 流式输出（`text_chat_stream()`）或开启回复内容审核（`content_safety.also_use_in_response`）时自动停用提前推送，保证原生流式分片与宿主审核链路完整。

---

## 4. 已知限制与设计取舍（V1）

- **不支持向 `agy` 透传 AstrBot `func_tool`**：V1 定位为发挥 `agy` 原生模型与 MCP 生态能力，`modalities` 运行期固定裁剪至 `["text", "image"]`（或纯 `["text"]`），不会将 AstrBot 插件工具转发给 `agy`。
- **动图处理差异**：直接发送的动图沿用 AstrBot 4.30+ 的 3×3 关键帧拼贴（多帧语义更完整）；QQ 合并转发中的动图当前按原 `.gif` 传入，`agy` 仅渲染首帧（多帧拼贴或转短 MP4 已列入后续规划）。
- **无状态调用不进暖池**：图说、上下文压缩与连通性测试始终按一次性无状态进程运行，保证低内存占用与零状态污染。

---

相关文档：[快速开始](getting-started.md) · [配置参考](configuration.md) · [更新记录](../CHANGELOG.md)
