<p align="center">
  <strong>中文</strong> · <a href="en/getting-started.md">English</a> · <a href="../README.md">返回主页</a>
</p>

# 快速开始

本指南带你从零完成 `astrbot_plugin_agy_cli` 的安装、服务商配置、首次对话验证以及可选的本地 MCP 扩展接入。

---

## 1. 环境前置条件

| 依赖项 | 最低要求 | 说明 |
|---|---|---|
| **操作系统** | Windows 10 / 11 或 Linux | 已测试 [Arch Linux x86_64 桌面版](#linux)和 [Docker 同容器部署](#docker)，macOS 尚未验证 |
| **消息平台** | QQ 官方机器人或 [OneBot v11](#onebot11) | 支持 `qq_official`、`qq_official_webhook` 与 `aiocqhttp`。OneBot 群聊实测使用 LLBot |
| **AstrBot** | `4.24.0` ～ `4.30+` | 已在 AstrBot Desktop `4.30.3` 和 `4.30.5` 上实测。OneBot v11 群聊使用 `4.30.5` 和 LLBot 验证。`4.30+` 支持从宿主 `temp` 还原超长静态原图 |
| **Python** | `3.12+` | 直接复用 AstrBot 内置 Python 环境，**无需安装任何额外第三方运行时依赖** |
| **Antigravity CLI (`agy`)** | 支持 headless `stream-json` | 使用运行 AstrBot 的账户登录。Docker 用户请在容器内登录并验证 |

在终端验证 `agy` CLI 已就绪：

```powershell
agy --version
agy models
```

命令成功只说明当前终端可用 `agy`。安装插件后，还需要在 AstrBot 的 **模型提供商** 页面刷新模型列表，确认能拉取到多款模型——如果列表里只显示你手动填写的那一个模型，往往说明后台查询失败并回退到了配置值。

<a id="linux"></a>
### Linux 桌面版验证步骤

实测组合为 **Arch Linux x86_64 + AstrBot Desktop 4.30.5（内置 Python 3.12.12）+ `agy 1.6.4`**。

> **版本要求**：Linux 桌面版与 Docker 同容器支持从 **`v1.5.0`** 起提供（更早版本如 `v1.4.2` 不含此能力）。

1. **在桌面账户下验证 CLI**：使用启动 AstrBot 的**同一个桌面账户**打开终端。若 `agy` 安装在默认用户目录，运行以下命令（路径不同请自行替换）：

   ```bash
   "$HOME/.local/bin/agy" --version
   "$HOME/.local/bin/agy" login --status
   "$HOME/.local/bin/agy" models
   ```

2. **如未登录则先完成授权**：若上一步提示未登录，就在当前桌面终端执行 `"$HOME/.local/bin/agy" login`，完成授权后重新列出模型。实测同一账户在 SSH 与桌面会话中可能看到不同的登录状态，请始终以启动 AstrBot 的环境为准。
3. **安装插件并核对路径**：按下方步骤安装插件，默认保持 `executable=auto` 即可。如未自动发现程序，可用 `command -v agy` 或 `realpath "$HOME/.local/bin/agy"` 查出展开后的绝对路径并填入插件设置。使用禁搜策略时，运行账户需能读取并执行原生 ELF，详见[禁搜条件](configuration.md#session-permissions)。
4. **验证对话与重启保活**：选定模型后先问「13 × 7 等于多少」，收到 `91` 后再问「把上次的结果加 6」，预期得到 `97`。最后完全退出并重新打开 AstrBot Desktop，再次刷新模型列表，确认登录态仍然有效。

> 桌面测试覆盖用户登录后的运行环境。无人登录的系统服务仍待验证。

<a id="docker"></a>
### Docker 同容器部署

在 **Linux x86_64、Docker 29.10.2、`soulter/astrbot:v4.30.5` 默认账户（UID 0）和 `agy 1.6.4`** 环境下，首次启动与重建后的自动化测试均已通过，覆盖插件加载、登录保持、模型枚举、读图、暖会话、权限切换、Bridge 和禁搜。非 root 运行、容器内管理页交互与真实平台消息投递仍待验证。

- **已有 AstrBot 容器**：请先备份，并保留原有的数据挂载、账户与端口，只需把下面的 CLI 挂载和登录卷合并到原配置中（登录卷挂载目标为容器内的 `$HOME/.gemini`）。切勿直接改用示例里的新数据卷，否则会启动出一套空白配置。
- **新建实例**：先准备好本地镜像（若尚未拉取，先运行 `docker pull soulter/astrbot:v4.30.5`）、与容器架构匹配的 Linux 原生 `agy` 二进制，以及 `v1.5.0+` 插件 ZIP 包，并确认容器名、卷名与端口均未被占用。下方示例将 AstrBot 管理端口仅绑定到宿主机回环地址，并以只读方式挂载 CLI（自动化测试在相同容器路径下使用的是 CLI 副本）。参考：[Docker 绑定挂载](https://docs.docker.com/engine/storage/bind-mounts/) · [端口发布说明](https://docs.docker.com/engine/network/port-publishing/)

```bash
AGY_BIN="$(realpath "$HOME/.local/bin/agy")"
docker run -d --name astrbot-agy --pull=never \
  --security-opt=no-new-privileges:true \
  -p 127.0.0.1:6185:6185 \
  -e ASTRBOT_ROOT=/AstrBot -e HOME=/tmp/agy-home \
  -e AGY_CLI_DISABLE_AUTO_UPDATE=true \
  --mount "type=bind,src=$AGY_BIN,dst=/usr/local/bin/agy,readonly" \
  --mount type=volume,src=astrbot-agy-data,dst=/AstrBot/data,volume-nocopy \
  --mount type=volume,src=astrbot-agy-login,dst=/tmp/agy-home/.gemini,volume-nocopy \
  soulter/astrbot:v4.30.5
```

首次登录请在自己的私有终端中完成，并确保容器可访问登录与模型服务。登录卷保存账号凭据，请为每个实例单独保留，不要挂载整个宿主机主目录，也不要泄露授权链接或授权码：

```bash
docker exec astrbot-agy agy --version
docker exec astrbot-agy sh -c 'chmod 700 "$HOME/.gemini"'
docker exec -it astrbot-agy sh -c 'umask 077; exec agy login --no-browser'
docker exec astrbot-agy agy login --status
docker exec astrbot-agy agy models
```

1. 在 Docker 宿主机打开 [AstrBot WebUI](http://127.0.0.1:6185/)，按下文安装插件并[配置对话模型](#provider)。`executable` 保持 `auto` 或填写容器内路径 `/usr/local/bin/agy` 均可；先刷新模型列表，再测试两轮连续对话。
2. 重建容器时沿用两个[命名卷](https://docs.docker.com/engine/storage/volumes/)、同一账户和 `HOME`（数据卷保存 AstrBot 配置与插件，登录卷保存 `agy` 登录态）。重建后只需再执行上面最后两条命令确认登录态与模型列表；升级 `agy` CLI 时，先在宿主机更新二进制，再重建容器使其挂载到新文件。
3. 容器内的 AGY 观测台默认仅监听容器自身的 `127.0.0.1`。在普通桥接网络下，仅映射 `18765` 端口无法从宿主机打开观测台。排查步骤见 [Docker 常见问题](faq.md#docker)。

---

<a id="onebot11"></a>
### 使用 OneBot v11 接入 QQ

1. 在 AstrBot 的「机器人」页面添加或启用 OneBot v11（`aiocqhttp`），在 LLBot 中配置指向该实例的反向 WebSocket 地址与一致的令牌，消息上报格式选择 **数组**（若 AstrBot 已能正常收到消息，可直接跳至下一步）。
2. 确认目标群聊或私聊已映射到使用 AGY 模型的配置文件。切换机器人实例后，请重新核对会话映射与「AGY CLI → 权限策略 → 配置绑定」。在默认共享会话的群聊中，同群成员共用暖进程，但工具权限仍按当前发言人重新核验。
3. 在测试群 @ 机器人问一道算术题，再引用自己发送的图片并 @ 提问；如需验证群聊主动回复下的引用图片与语音，详见[媒体排查指南](faq.md#onebot-media)。

插件直接复用宿主连接，无需重复填写 OneBot 地址或令牌。已在 Windows 的 AstrBot Desktop 4.30.5 上用 LLBot 实测群聊、引用图片、文件与语音；其他 OneBot 实现提供的媒体字段可能略有差异，部分语音格式需要 AstrBot 后端能从 `PATH` 调用 FFmpeg。

## 2. 安装插件

**推荐安装方式**：在 AstrBot 的「插件」页面从插件市场安装，或点击「从文件安装」上传插件 ZIP 包。启用插件后刷新 WebUI，确认左侧出现了「扩展功能 → AGY CLI」，就可以直接跳到[配置对话模型](#provider)。下面两种方式适用于手动部署或本地开发。

### 方式 A：直接放入插件目录

将本仓库克隆或复制到 AstrBot 的插件目录：

```text
<ASTRBOT_DATA_DIR>/plugins/astrbot_plugin_agy_cli
```

- **AstrBot Desktop (Windows)** 默认数据目录通常为 `%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli`。
- **AstrBot Desktop (Linux)** 实测目录为 `~/.astrbot/data/plugins/astrbot_plugin_agy_cli`。自定义数据目录时请使用实际路径。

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

- **`executable`**：默认为 `"auto"`，优先探测 `PATH`，未命中时 Windows 回退检查 `%LOCALAPPDATA%\agy\bin\agy.exe`、Linux 回退检查 `~/.local/bin/agy`；也可直接填写绝对路径。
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

| 实测环境 | 已验证 | 待验证 |
| --- | --- | --- |
| Windows · AstrBot Desktop | QQ 官方机器人、OneBot v11 的 LLBot 群聊与引用媒体 | NapCat |
| Arch Linux x86_64 · AstrBot Desktop | QQ 官方机器人私聊、群聊、主动回复、权限切换、引用图片及附件 | OneBot v11 消息投递、其他发行版 |
| Docker · AstrBot 与 agy 同容器 | 重建后免登录、读图、暖会话、权限收紧与恢复、Bridge 和禁搜 | 非 root 账户、管理页交互、真实平台消息投递 |

- **升级前备份与回退**：升级前建议先备份当前可用的插件 ZIP、插件配置与插件数据。如新版无法启动，先停用插件，重装上一份在本机验证过的 ZIP（必要时一并恢复对应配置和数据），重载后重新检查模型列表即可。Linux 首次试用尚无旧包时，直接切回原对话服务商并停用插件，**切勿通过删除 CLI 登录目录来排障**。

- **Windows 冷启动弹出黑框或抢占焦点**：
  - 允许 `agy` CLI 后台自动更新时，冷启动可能会触发更新器，导致短暂弹出黑框并抢占焦点。「运行环境与模型默认」中的「禁止 agy CLI 后台自动更新」默认开启。
  - 该开关只影响插件启动的 `agy` 进程，不影响你在终端里手动运行 `agy`；如果你平时只通过插件使用，请记得定期在终端执行一次 `agy update`。
  - 如果关闭自动更新后仍然偶发黑框，请排查本地 MCP 服务的启动命令（Python 编写的服务可尝试改用 `pythonw.exe`），详见[配置参考](configuration.md)。
- **流式输出与工具前过渡句**：建议在 AstrBot 中关闭「流式输出（`streaming_response`）」，以保留非流式模式下的工具前过渡句即时推送；若开启流式，涉及图片或附件的轮次仍会自动缓冲并在终态完成完整路径脱敏后交付。

---

下一步可继续阅读：[按场景配置](usage.md) · [常见问题](faq.md) · [配置参考](configuration.md) · [命令说明](commands.md)
