<p align="center">
  <strong>中文</strong> · <a href="en/getting-started.md">English</a> · <a href="../README.md">返回主页</a>
</p>

# 快速开始

本指南带你从零完成 `astrbot_plugin_agy_cli` 的安装、服务商配置、首次对话验证以及可选的本地 MCP 扩展接入。

---

## 1. 环境前置条件

| 依赖项 | 最低要求 | 说明 |
|---|---|---|
| **操作系统** | Windows 10 / 11 | **目前仅支持 Windows 环境**，尚未在 Linux / macOS 上测试 |
| **消息平台** | QQ 官方机器人或 [OneBot v11](#onebot11) | 支持 `qq_official`、`qq_official_webhook` 与 `aiocqhttp`。OneBot 群聊实测使用 LLBot |
| **AstrBot** | `4.24.0` ～ `4.30+` | 已在 AstrBot Desktop `4.30.3` 和 `4.30.5` 上实测。OneBot v11 群聊使用 `4.30.5` 和 LLBot 验证。`4.30+` 支持从宿主 `temp` 还原超长静态原图 |
| **Python** | `3.12+` | 直接复用 AstrBot 内置 Python 环境，**无需安装任何额外第三方运行时依赖** |
| **Antigravity CLI (`agy`)** | 支持 headless `stream-json` | 需已在宿主机完成登录（建议验证 `agy --version` 与 `agy models`） |

在终端验证 `agy` CLI 已就绪：

```powershell
agy --version
agy models
```

如果 `agy models` 能正常列出可用模型列表，说明 CLI 路径与登录态已准备完毕。

---

<a id="onebot11"></a>
### 使用 OneBot v11 接入 QQ

1. 在 AstrBot 的「机器人」里添加或启用 OneBot v11（`aiocqhttp`）。在 LLBot 设置反向 WebSocket，填入该实例的连接地址，按需配置一致的令牌。消息上报格式选择数组。若已能在 AstrBot 收到消息，可直接进入下一步。
2. 确认要测试的群聊或私聊映射到了使用 AGY 模型的配置文件。切换平台实例后请重新核对会话映射和「AGY CLI → 权限策略 → 配置绑定」。默认共享会话时，同群成员共享暖会话，工具权限按当前发送者重新核验。
3. 在测试群 @ 机器人问一道算术题，再引用自己发的图片并 @ 提问。需要测试主动回复时，参照[引用图片和语音排查](faq.md#onebot-media)。

插件沿用宿主连接，无需再填一份 OneBot 地址或令牌。我们在 Windows 的 AstrBot Desktop 4.30.5 上用 LLBot 验证了群聊、引用图片、文件与语音。其他实现提供的媒体字段可能不同。部分语音格式需要 AstrBot 后端能从 PATH 启动 FFmpeg。

## 2. 安装插件

**推荐安装方式**：在 AstrBot 的「插件」页面从插件市场安装，或点击「从文件安装」上传插件 ZIP 包。启用插件后刷新 WebUI，确认左侧出现了「扩展功能 → AGY CLI」，就可以直接跳到[配置对话模型](#provider)。下面两种方式适用于手动部署或本地开发。

### 方式 A：直接放入插件目录

将本仓库克隆或复制到 AstrBot 的插件目录：

```text
<ASTRBOT_DATA_DIR>/plugins/astrbot_plugin_agy_cli
```

- **AstrBot Desktop (Windows)** 默认数据目录通常为 `%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli`。

### 方式 B：Windows 本地开发目录联接

> **注意**：AstrBot 4.30.3 会忽略真实路径落在插件目录之外的管理页面。如果你需要使用「扩展功能 → AGY CLI」页面，请改用方式 A，或直接上传 ZIP 包安装。如果你之前已经建过目录联接，请先在 WebUI 禁用插件并删除联接，再安装 ZIP 包。

在本仓库根目录打开命令提示符（`cmd.exe`），运行以下命令创建目录联接（确保插件目录下尚不存在同名文件夹）：

```bat
mklink /J "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli" "%CD%"
```

卸载时在 AstrBot WebUI 先禁用插件，再在命令提示符中执行 `rmdir "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli"`（仅移除联接，不删源码）。

> 安装完成后，在 AstrBot WebUI 中**重载插件**或重启 AstrBot，并确认「Antigravity CLI Provider」处于启用状态。

---

<a id="provider"></a>
## 3. 配置 Chat Provider

1. 打开 AstrBot WebUI，进入 **「模型提供商 → 对话模型 → 新增服务商」**。
2. 在服务商类型中选择 **`agy_cli_chat_completion`**（Antigravity CLI）。
3. 填写基础字段：
   - **API Key**：可留空（直接复用本地 `agy` CLI 登录态）。
   - **代理（Proxy）**：按需填写（如 `http://127.0.0.1:7897`）；会同步传递给 `agy` 子进程环境与插件图片下载器。
   - **超时（Timeout）**：默认 `180` 秒，工具调用或长上下文场景可适当调大。
4. 在该服务商下添加对话模型：
   - 可点击拉取模型（内部调用 `agy models` 解析可用模型），或手动填入模型名（例如 `gemini-4-hydrogen-high`、`gemini-3.8-flash`）。
   - 模型名自带 `-low` / `-medium` / `-high` / `-xhigh` / `-max` 思考挡位后缀时，插件会自动识别并避免与全局 `--effort` 冲突。
   - 若模型支持看图，保持 `modalities` 包含 `["text", "image"]`（插件会自动裁剪掉当前 V1 不支持的 `audio` / `tool_use` 标记，不会影响上游配置保存）。
5. 保存服务商后，打开目标 **配置文件 → AI → 模型 → 对话模型**，选中刚添加的 AGY 模型并保存（旧版 AstrBot 可在默认对话模型设置中选择）。

> **准备开放给群聊或其他人使用？** 安装插件后不会自动创建或绑定任何权限策略。正式开放前，建议先参考[公共群、朋友群和开放私聊的配置示例](usage.md#bind)把权限配好。

---

## 4. 可选插件设置建议

进入 **「插件 → Antigravity CLI Provider → 配置」**。插件在 WebUI 中把设置项按功能分成了 7 组，底部另有 1 个只读指引（完整列表见[配置参考](configuration.md)），初次上手重点关注以下几项即可：

- **`executable`**：默认 `"auto"`，自动探测 `PATH` 与 `%LOCALAPPDATA%\agy\bin\agy.exe`；若安装在非默认路径可填绝对路径。
- **`workspace_dir`**：留空时默认使用 `<plugin_data_dir>/workspace` 作为隔离工作区。**切勿指向 AstrBot `data/` 或业务代码目录**（插件会校验工作区根目录仅允许 `.media_cache` 和 `.agents`，脏目录会拒绝启动）。
- **`send_pre_tool_progress`**：默认开启（`true`）。**建议在 AstrBot 中保持关闭「流式输出（`streaming_response`）」使用本插件**：关闭流式输出可完整启用模型调用工具前的即时过渡句引用回复（涉及图片或附件的轮次即使开启流式也会自动缓冲并做整段路径脱敏后交付）。
- **`enabled_mcp_servers`**：默认 `[]`（最小权限，禁用全部 MCP）。如需启用内置的 Google Lens 识图或 MemeWiki 热梗词典，请按 [MCP 扩展指南](../mcp_servers/README.md) 配置 `.agents/mcp_config.json` 后在此白名单中添加 `google_lens`、`memewiki`。

---

## 5. 首次验证

1. **普通对话**：向机器人发送 2 轮连续对话，确认回复正常。
2. **管理员自检**：使用 AstrBot 管理员账号发送：

   ```text
   /agy status
   ```

   核对目标 Provider 已加载、运行期 `modalities` 符合预期，且熔断器状态正常（`CLOSED`）。输出中的 `warm` 表示当前实例的暖会话总数；如果想进一步确认同一会话是否复用了同一个 `pid`，也可以直接查看[本地调用日志](faq.md#logs)。
3. **可选读图测试**：确认当前模型和权限策略都允许看图后，发送一张不含敏感信息的测试图，再按[验证步骤](usage.md#verify)核对生效策略和图片统计。

---

## 6. 已知限制与排错说明

- **支持范围**　Windows 下已验证 QQ 官方机器人及 OneBot v11 的 LLBot 群聊。NapCat、Linux 和其他平台尚未实测。
- **Windows 冷启动弹出黑框或抢占焦点**：
  - 允许 `agy` CLI 后台自动更新时，冷启动可能会触发更新器，导致短暂弹出黑框并抢占焦点。「运行环境与模型默认」中的「禁止 agy CLI 后台自动更新」默认开启。
  - 该开关只影响插件启动的 `agy` 进程，不影响你在终端里手动运行 `agy`；如果你平时只通过插件使用，请记得定期在终端执行一次 `agy update`。
  - 如果关闭自动更新后仍然偶发黑框，请排查本地 MCP 服务的启动命令（Python 编写的服务可尝试改用 `pythonw.exe`），详见[配置参考](configuration.md)。
- **流式输出与工具前过渡句**：建议在 AstrBot 中关闭「流式输出（`streaming_response`）」，以保留非流式模式下的工具前过渡句即时推送；若开启流式，涉及图片或附件的轮次仍会自动缓冲并在终态完成完整路径脱敏后交付。

---

下一步可继续阅读：[按场景配置](usage.md) · [常见问题](faq.md) · [配置参考](configuration.md) · [命令说明](commands.md)
