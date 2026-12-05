<p align="center">
  <strong>中文</strong> · <a href="en/configuration.md">English</a> · <a href="../README.md">返回主页</a>
</p>

# 配置参考

`astrbot_plugin_agy_cli` 的配置分为两部分：**插件级全局配置**（位于 AstrBot WebUI 插件配置面板，对应 `_conf_schema.json`）和 **Provider / 单模型级配置**（位于 AstrBot 服务商与模型卡片中）。保存插件配置后会自动触发热重载，无需重启 AstrBot。

---

## 1. 插件级全局配置（全部 18 项）

### 运行环境与模型参数

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `executable` | `string` | `"auto"` | `agy` 可执行文件路径。填 `"auto"` 时自动搜索 `PATH` 与 Windows 默认安装路径 `%LOCALAPPDATA%\agy\bin\agy.exe`；也可填绝对路径。 |
| `workspace_dir` | `string` | `""` | `agy` 子进程固定工作目录（`cwd`）。留空时默认使用 `<plugin_data_dir>/workspace`。根目录仅允许 `.media_cache` 与 `.agents`，不得指向 AstrBot `data/` 或其他业务目录。 |
| `default_effort` | `string` | `""` | 全局默认思考强度（`--effort`），可选 `""`（跟随模型默认）、`low`、`medium`、`high`、`xhigh`、`max`。模型名自带后缀或模型不支持 `--effort` 时会自动兼容与回退。 |
| `agent` | `string` | `""` | 全局默认 `--agent` 名称，留空不传递；单模型可通过 `custom_extra_body.agent` 覆盖。 |

### 进程池与并发控制

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `max_warm_processes` | `int` | `6` | 按 `(provider_id, session_id)` 缓存的最大常驻暖进程数（最小 `1`），超出后按 LRU 淘汰最久未使用的空闲会话。 |
| `max_turns_per_session` | `int` | `80` | 单个暖进程累计最大续聊轮次（最小 `1`），达到上限后下一轮自动平滑重建新进程。 |
| `idle_ttl_seconds` | `int` | `1800` | 暖进程空闲回收秒数（默认 30 分钟，`0` 表示不按空闲时间自动回收）。 |
| `max_concurrent_requests` | `int` | `3` | 同时执行的 `agy` CLI 请求最大并发数（最小 `1`），用于保护本机资源与降低上游限流风险。 |

### 安全红线与 MCP 权限

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enable_url_read` | `bool` | `true` | 开启时在 `--settings` 中放行 `read_url(*)`；关闭时显式拒绝 `read_url(*)`。单模型可通过 `custom_extra_body.enable_url_read` 覆盖。 |
| `sandbox` | `bool` | `false` | 开启后向 `agy` CLI 传递 `--sandbox`。启用前请确认宿主机环境支持 `agy` 原生沙箱。 |
| `disable_slash_commands` | `bool` | `true` | 开启时向 `agy` 传递 `--disable-slash-commands`，防止用户输入或模型触发 CLI 内置斜杠指令。 |
| `enabled_mcp_servers` | `list[string]` | `[]` | 全局默认最小权限 MCP 白名单。留空时对未设置单模型覆盖的模型通过 `mcp(*)` 拒绝全部来源的 MCP；非空时逐项填写纯服务器名（如 `memewiki`、`google_lens`，内置插件来源格式为 `<plugin-name>_<server-name>`），**无需中括号或引号**。单模型可通过 `custom_extra_body.enabled_mcp_servers` 覆盖；若需全局彻底停用全部 MCP，须同时清除各单模型的非空覆盖。详情见 [MCP 扩展指南](../mcp_servers/README.md)。 |

### 熔断与可靠性

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `rate_limit_cooldown_seconds` | `int` | `60` | 触发 `429` / `quota` / `rate_limit` 错误后的熔断冷却秒数（最小 `0`）。冷却期内新请求快速失败，不向 CLI 写入。 |
| `fatal_error_pause_seconds` | `int` | `600` | 触发 `403` / 认证失效 / 账号封禁等致命错误后的熔断暂停秒数（最小 `0`）。 |
| `empty_reply_retry` | `bool` | `true` | 开启后，仅在「有状态暖会话 + 真无正文空回复 + 未发过流式分片 + 未触发权限拒绝」时自动执行最多 1 次追问。无状态直调绝不追问。 |

### 媒体缓存与交互体验

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `media_cache_max_files` | `int` | `400` | 媒体缓存目录最多保留的图片文件数量（最小 `1`），超出后按 `mtime` 淘汰旧文件。 |
| `media_cache_max_bytes_mb` | `int` | `300` | 媒体缓存目录最大磁盘占用上限（MiB，最小 `1`），超出后按 `mtime` 淘汰旧文件。 |
| `send_pre_tool_progress` | `bool` | `true` | **工具前即时先发过渡句**。仅在**关闭 AstrBot 流式输出**且**未开启 AstrBot 回复内容审核（`content_safety.also_use_in_response`）**时生效；单轮最多先发 2 次，自动按宿主 `reply_with_quote` 决定是否引用原消息，并从最终答复中自动去重。 |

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
| `custom_extra_body.agent` | 单模型 | 覆盖全局 `agent`。 |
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
| `provider_settings.streaming_response` | **推荐保持关闭（`false`）**。开启时走 `text_chat_stream()` 原生分片输出，会自动停用 `send_pre_tool_progress` 过渡句先发，且已实时发出的中间分片无法事后做整段路径脱敏。 |
| `content_safety.also_use_in_response` | 开启（`true`）时自动暂停提前推送过渡句，确保完整回复进入 AstrBot `ResultDecorateStage` 审核；仅开启输入关键词审核（`internal_keywords.enable`）不影响过渡句。 |
| `platform_settings.reply_with_quote` | 过渡句先发时自动跟随宿主当前的引用回复开关（默认兜底 `false`）。 |
| `provider_settings.image_compress_options.max_size` | AstrBot 4.30+ 默认按最长边 `1280` 预压缩图片；本插件会自动从宿主 `temp` 安全还原未压缩静态原图（保留动图 3×3 拼贴），无需强行调大宿主上限即可看清超长截图。 |

---

相关文档：[快速开始](getting-started.md) · [命令说明](commands.md) · [MCP 扩展指南](../mcp_servers/README.md)
