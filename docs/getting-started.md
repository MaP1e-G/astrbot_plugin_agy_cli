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
| **消息平台** | QQBot（`qq_official`） | **目前仅支援 QQBot**（官方 QQ 机器人适配器），其他消息平台未做适配与验证 |
| **AstrBot** | `4.24.0` ～ `4.30+` | 已在 AstrBot Desktop `4.30.3` 实测通过；`4.30+` 额外支持从宿主 `temp` 还原超长静态原图 |
| **Python** | `3.12+` | 直接复用 AstrBot 内置 Python 环境，**无需安装任何额外第三方运行时依赖** |
| **Antigravity CLI (`agy`)** | 支持 headless `stream-json` | 需已在宿主机完成登录（建议验证 `agy --version` 与 `agy models`） |

在终端验证 `agy` CLI 已就绪：

```powershell
agy --version
agy models
```

如果 `agy models` 能正常列出可用模型列表，说明 CLI 路径与登录态已准备完毕。

---

## 2. 安装插件

### 方式 A：直接放入插件目录

将本仓库克隆或复制到 AstrBot 的插件目录：

```text
<ASTRBOT_DATA_DIR>/plugins/astrbot_plugin_agy_cli
```

- **AstrBot Desktop (Windows)** 默认数据目录通常为 `%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli`。

### 方式 B　Windows 本地开发目录联接

> AstrBot 4.30.3 会忽略实际路径位于插件目录外的管理页面。需要使用「扩展功能 → AGY CLI」时，请使用方式 A 或安装 ZIP 包。已有目录联接时，请先禁用插件并移除联接，再安装 ZIP 包。

在本仓库根目录打开命令提示符（cmd.exe），运行以下命令创建目录联接。插件目录下的同名路径必须尚未存在。

```bat
mklink /J "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli" "%CD%"
```

卸载时在 AstrBot WebUI 先禁用插件，再在命令提示符中执行 `rmdir "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli"`（仅移除联接，不删源码）。

> 安装完成后，在 AstrBot WebUI 中**重载插件**或重启 AstrBot，并确认「Antigravity CLI Provider」处于启用状态。

---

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
5. 保存并在 **「Agent / 默认对话模型」** 中切换到刚创建的 `agy_cli` 模型。

---

## 4. 可选插件设置建议

进入 **「插件 → Antigravity CLI Provider → 配置」**。WebUI 将 41 项配置分为 7 组，详见[配置参考](configuration.md)。常用选项如下。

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

   核对返回结果中受管 Provider 列表、运行期 `modalities`、`warm` 暖进程数（连续对话后应为 `1` 且 `turns` 递增）、熔断器状态（`CLOSED`）以及 `enabled_mcp_servers` 白名单。
3. **读图与长图测试**：发送一张普通图片、超长截图或 QQ 合并转发记录，确认模型可直接阅读内容；如需清空暖会话重来，管理员发送 `/agy reset` 即可。

---

## 6. 已知限制与排错说明

- **支持范围**：当前版本仅针对 **Windows + QQBot** 环境开发并实测验证，未在 Linux 或其他消息平台上测试。
- **Windows 冷启动每隔 15 分钟以上偶发闪出黑框**：
  - 插件已对自身启动的 `agy`、`taskkill` 统一附加 `CREATE_NO_WINDOW` + `SW_HIDE`，并建议在 `.agents/mcp_config.json` 中改用 `pythonw.exe` 运行本地 MCP，常规对话与 15 分钟内的连续冷启动不会弹出窗口。
  - 官方 `agy.exe` 内置了 15 分钟冷却周期的后台自动更新检查器（`auto_updater`）。当距上次检查超过 15 分钟后再次冷启动 `agy.exe`（例如 `/new` 开新会话、暖进程空闲回收后重建、或触发无状态图片转述）时，`agy.exe` 会脱离当前隐藏控制台拉起独立后台更新子进程，导致 Windows 下瞬间闪出一个命令行黑框并可能短暂抢占焦点。
  - 目前官方 `agy` CLI 未提供关闭该后台自动更新检查的命令行参数、`settings.json` 配置项或公开环境变量；适当调大插件配置中的 `idle_ttl_seconds` 可减少日常暖会话重建带来的冷启动频率。
- **流式输出与工具前过渡句**：建议在 AstrBot 中关闭「流式输出（`streaming_response`）」，以保留非流式模式下的工具前过渡句即时推送；若开启流式，涉及图片或附件的轮次仍会自动缓冲并在终态完成完整路径脱敏后交付。

---

下一步：[配置参考 →](configuration.md) · [命令说明 →](commands.md)
