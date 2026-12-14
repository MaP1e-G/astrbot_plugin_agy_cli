<p align="center">
  <strong>中文</strong> · <a href="README_en.md">English</a>
</p>

<h1 align="center">Antigravity CLI Provider for AstrBot</h1>

<p align="center">
  通过官方 <code>agy</code> CLI headless <code>stream-json</code> 协议接入 AstrBot 原生 Chat Provider
</p>

<p align="center">
  <a href="docs/getting-started.md"><strong>快速开始</strong></a> ·
  <a href="docs/configuration.md"><strong>配置参考</strong></a> ·
  <a href="docs/commands.md"><strong>命令说明</strong></a> ·
  <a href="docs/architecture.md"><strong>架构说明</strong></a> ·
  <a href="CHANGELOG.md"><strong>更新记录</strong></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776ab?style=flat-square" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/AstrBot-4.24.0%20~%204.30%2B-52675c?style=flat-square" alt="AstrBot 4.24.0 to 4.30+">
  <img src="https://img.shields.io/badge/Platform-Windows%20Only-0078d4?style=flat-square" alt="Windows Only">
  <img src="https://img.shields.io/badge/Adapter-QQBot%20Only-12b7f5?style=flat-square" alt="QQBot Only">
  <img src="https://img.shields.io/badge/Dependencies-Zero%20Extra-2e7d32?style=flat-square" alt="Zero Extra Dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-52675c?style=flat-square" alt="MIT License"></a>
</p>

## 将官方 `agy` CLI 原生接入 AstrBot

`astrbot_plugin_agy_cli` 将官方 Antigravity CLI（`agy`）的 headless `stream-json` 协议桥接为 AstrBot 原生 Chat Provider（`agy_cli_chat_completion`）。它复用本地已登录的 `agy` 身份与多模型能力，无需中转反代，零额外第三方运行时依赖，兼容 AstrBot `4.24.0` 至 `4.30+`（含 AstrBot 4.30.3 实测验证）。

> **当前版本：v1.2.0**<br>
> 完整实现暖进程增量续聊、每会话媒体隔离、QQ 合并转发与超长图无损还原、直发与引用视频/音频/PDF 及文本附件原生安全读取（本轮读完即删）、WebUI 折叠分组配置与旧配置自动迁移、调用工具前即时过渡句推送、本地调用日志与双语观测页（Call Logs Viewer）、私聊与群聊按白名单可控桥接 AstrBot 宿主工具（MCP Bridge V2）、纵深安全边界与本地 `stdio` MCP 热挂扩展。<br>
> **支持范围**：当前**仅支援 QQBot（官方 QQ 机器人适配器）**，且**目前仅支持 Windows 环境**（尚未在 Linux 上测试）。<br>
> [快速开始](docs/getting-started.md) · [更新记录](CHANGELOG.md) · [MCP 扩展指南](mcp_servers/README.md)

## 核心亮点

- **暖进程增量续聊** — 按 `(provider_id, session_id)` 维护常驻 `agy` 子进程池（LRU 淘汰、空闲 TTL 回收、单会话最大轮次平滑重建），结合「渲染视图 / 指纹视图」双视图同步机制，在配合 LivingMemory、RAG 与动态时间戳注入时仍可稳定命中暖会话，仅增量发送新轮次消息。
- **多模态读图与长图无损还原** — 拦截并清洗入站图片（魔数校验、剥离 PNG/JPEG 元数据、手机竖拍 EXIF 方向自动旋正），支持按会话隔离缓存；自动提取 QQ 合并转发记录中的图片与动图（单轮上限 8 张、`fileid` 去重），并在 AstrBot 4.30+ 下安全还原 `temp` 中的未压缩静态原图，避免超长截图被预压缩糊成色块。
- **原生多模态附件读取（视频 / 音频 / 文件）** — 安全接管直发与引用的视频、音频/语音与 PDF/纯文本附件（WebUI 第 7 个折叠分组提供 10 项独立开关、大小/时长上限与后缀白名单）；仅允许当轮真实组件落盘文件与显式 `audio_urls` 授权读取，按 64 KiB 分块复制到单轮目录、结束后立即删除，历史重放与超限/不支持格式平滑降级为中文占位，兼顾暖会话命中与分层路径脱敏。
- **工具前即时过渡句推送** — 非流式模式下，当模型在调用联网搜索、读图或 MCP 工具前先输出过渡句（如“我先查查看”）时，插件通过任务级 `ContextVar` 立即引用原消息先发给用户，工具完成后自动去重再发出最终答复；支持独立发送短超时保护，且在开启 AstrBot 回复内容审核时自动避让。
- **纵深安全边界** — 固定独立隔离工作区（脏目录拒启与软链/Junction 防护）、每会话独立图片读写目录、`--settings` 显式封禁命令执行与文件写入、按三来源（工作区 / 全局 / 内置插件）自动发现并实行最小权限 MCP 白名单、下载路径内置 SSRF 防护与私有网段拦截。
- **即插即用的本地 MCP 扩展** — 内置两个零额外依赖的本地 `stdio` MCP Server（[Google Lens 识图](mcp_servers/README.md) 与 [MemeWiki 热梗词典](mcp_servers/README.md)），通过 `enabled_mcp_servers` 白名单热切换，无需修改核心代码。

## 在私聊和群聊中使用 AstrBot 工具

开启 `bridge_enabled` 后，有状态私聊使用 `enabled_bridge_tools`。群聊需另行开启 `bridge_allow_group_chat` 并配置 `enabled_group_bridge_tools`，两份名单默认均为空。同群成员正常交替时复用暖进程，每次调用按当前发言人重新鉴权，宿主标为 `admin` 的工具在群聊中一律拒绝。加入群名单前，请确认工具仅读取当前群共享的数据。管理员可用 `/agy tools` 核对名单与屏蔽原因。[配置参考](docs/configuration.md) · [权限与信任范围](docs/architecture.md)

## 按会话限制能力（开发中）

在「扩展功能 → AGY CLI」创建权限策略，绑定 AstrBot 配置文件，分别预览群聊和私聊的生效结果。未绑定的配置和来源不明的调用使用兜底策略。纯文字、图文模板默认禁止原生搜索。禁搜目前支持 Windows，允许使用新模型。**CLI 版本变化仅告警，运行时校验失败仍会暂停聊天。**请先阅读[配置与恢复说明](docs/configuration.md#session-permissions)。

## 开始使用

1. **准备 `agy` CLI**：确认宿主机已安装官方 `agy` CLI 并完成登录（终端运行 `agy --version` 与 `agy models` 可正常返回）。
2. **安装插件**：将本仓库放入 AstrBot 插件目录 `data/plugins/astrbot_plugin_agy_cli`（Windows 可使用 `mklink /J` 目录联接挂载），重启或在 WebUI 中重载启用插件。
3. **添加模型服务商**：打开 AstrBot WebUI「模型提供商 → 对话模型 → 新增服务商」，选择 **`agy_cli_chat_completion`**（Antigravity CLI），点击拉取或填写模型名（支持自动剥离 `--effort` 思考挡位后缀，如 `-high`），保存并启用。
4. **验证运行状态**：在聊天窗口发送几轮对话，或由管理员发送 `/agy status` 查看受管 Provider、暖进程池、熔断器与 MCP 白名单状态。

完整安装、多模型思考挡位配置与 MCP 接入步骤请见 [快速开始](docs/getting-started.md)。

## 使用须知与已知限制

- **平台与环境范围**：目前**仅支援 QQBot**（官方 QQ 机器人适配器），且**仅支持 Windows 环境**，尚未在 Linux 等其他系统上测试验证。
- **建议关闭流式输出**：建议在 AstrBot 中关闭「流式输出（`streaming_response`）」使用，以完整启用工具前过渡句推送（涉及图片或附件的轮次即使开启流式也会自动缓冲并完成整段内部路径脱敏后再交付）。
- **Windows 冷启动偶发黑框（上游 `agy` 行为）**：插件已对自身拉起的 `agy`、`taskkill` 及 `pythonw.exe` MCP 子进程隐藏控制台窗口；但 `agy.exe` 内置了每 15 分钟检查一次的后台自动更新器（`auto_updater`），距上次检查满 15 分钟后的冷启动仍可能瞬间闪出一次黑框，属上游 CLI 行为（目前无官方关闭开关）。详见 [已知限制与排错说明](docs/getting-started.md#6-已知限制与排错说明)。

## 文档导航

[快速开始](docs/getting-started.md) · [配置参考](docs/configuration.md) · [命令说明](docs/commands.md) · [架构说明](docs/architecture.md) · [MCP 扩展指南](mcp_servers/README.md) · [更新记录](CHANGELOG.md)

## 致谢

- **[tencent-connect/dsh-qqbot](https://github.com/tencent-connect/dsh-qqbot)**：感谢该项目在 QQBot 接入思路与工程架构上提供的启发与参考。
- **GPT & Gemini**：感谢 OpenAI GPT 与 Google Gemini 两位大仙在本项目的方案设计、编码实现、联调排错与代码审阅过程中提供的全程协助。

---

开源许可证：[MIT License](LICENSE)
