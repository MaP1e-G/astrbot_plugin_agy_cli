<p align="center">
  <strong>中文</strong> · <a href="README_en.md">English</a>
</p>

<h1 align="center">Antigravity CLI Provider for AstrBot</h1>

<p align="center">
  通过官方 <code>agy</code> CLI headless <code>stream-json</code> 协议接入 AstrBot 原生 Chat Provider
</p>

<p align="center">
  <a href="docs/getting-started.md"><strong>快速开始</strong></a> ·
  <a href="docs/usage.md"><strong>按场景配置</strong></a> ·
  <a href="docs/faq.md"><strong>常见问题</strong></a> ·
  <a href="docs/configuration.md"><strong>配置参考</strong></a> ·
  <a href="docs/commands.md"><strong>命令说明</strong></a> ·
  <a href="docs/architecture.md"><strong>架构说明</strong></a> ·
  <a href="CHANGELOG.md"><strong>更新记录</strong></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776ab?style=flat-square" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/AstrBot-4.24.0%20~%204.30%2B-52675c?style=flat-square" alt="AstrBot 4.24.0 to 4.30+">
  <img src="https://img.shields.io/badge/Platform-Windows%20%2B%20Linux-0078d4?style=flat-square" alt="Windows + Linux">
  <img src="https://img.shields.io/badge/Adapter-QQBot%20%2B%20OneBot%20v11-12b7f5?style=flat-square" alt="QQBot + OneBot v11">
  <img src="https://img.shields.io/badge/Dependencies-Zero%20Extra-2e7d32?style=flat-square" alt="Zero Extra Dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-52675c?style=flat-square" alt="MIT License"></a>
</p>

## 将官方 `agy` CLI 原生接入 AstrBot

`astrbot_plugin_agy_cli` 将官方 Antigravity CLI（`agy`）的 headless `stream-json` 协议桥接为 AstrBot 原生 Chat Provider（`agy_cli_chat_completion`）。它复用本地已登录的 `agy` 身份与多模型能力，无需中转反代，零额外第三方运行时依赖，兼容 AstrBot `4.24.0` 至 `4.30+`（已在 AstrBot Desktop `4.30.3`、`4.30.5` 及 Docker 容器实测验证）。

> **当前版本 v1.5.0**<br>
> - **Linux 原生支持与 Docker 同容器部署**：现已支持 [Arch Linux 桌面版](docs/getting-started.md#linux)（QQ 官方机器人实测）与 [Docker 同容器部署](docs/getting-started.md#docker)（验证重建免登录、读图、暖会话、权限切换、Bridge 与禁搜），带来 Linux 独立进程组安全回收与原生 ELF 禁搜校验。<br>
> - **OneBot v11 适配与主动回复媒体补全**：声明支持 `aiocqhttp`（已在 Windows 使用 LLBot 实测群聊、引用图片、文件与语音），补齐群聊主动回复的一级引用图片与远端音视频有界直连下载。<br>
> - **AGY 观测台与长对话保护**　观测台分为调用日志、进程监控和会话追踪三个只读视图，可追溯暖会话回收时间与原因。调用日志和进程监控自动刷新时会保留滚动位置与焦点。延续 `v1.4.2` 的[冷重放自动精简](docs/usage.md#long-chat)，降低长对话在重启后反复触发单次输入超限的概率。<br>
> **升级提醒**：进程预热、会话防抖与 AGY 观测台默认关闭；新装暖会话空闲超时默认为 2 小时（升级会保留你已保存的值）。插件默认禁用 `agy` CLI 后台自动更新，请记得定期在终端执行 `agy update`。<br>
> [快速开始](docs/getting-started.md) · [更新记录](CHANGELOG.md) · [MCP 扩展指南](mcp_servers/README.md)

## 我该怎么配？

| 你想做什么 | 从这里开始 |
| --- | --- |
| 第一次安装插件并跑通对话 | [安装与首次验证](docs/getting-started.md) |
| 让公共群只聊文字、朋友群能看图、私聊走兜底策略 | [跟着示例完成映射、绑定和预览](docs/usage.md#bind) |
| 需要同时看图和联网，或只放开指定的几个工具 | [选择模板并微调权限](docs/usage.md#choose) |
| 减少冷启动等待，或控制常驻进程的内存占用 | [按使用频率调整暖会话](docs/usage.md#warm) |
| 刚才还能续聊，为什么这次换了进程？ | [在 AGY 观测台查看暖会话回收原因](docs/faq.md#session-observatory) |
| 发一张图却出现多次调用，想知道时间花在哪里 | [用消息关联码核对图说和主聊](docs/faq.md#caption-calls) |
| 找不到管理页面、禁搜后不回复，或看不懂调用日志 | [常见问题与排查步骤](docs/faq.md) |

**AGY 观测台**默认关闭。在插件设置的「本地调用日志与观测页」中检查原文记录选项后开启，在运行 AstrBot 的电脑上打开 [本机观测台](http://127.0.0.1:18765/)。用「调用日志」看本轮耗时和 Token，用「进程监控」看当前暖会话与预备池，用「会话追踪」查上一次回收的时间和原因。三个页面共用同一个只读服务。

## 核心亮点

- **暖进程增量续聊** — 按 `(provider_id, session_id)` 维护常驻 `agy` 子进程池（LRU 淘汰、空闲 TTL 回收、单会话最大轮次平滑重建），结合「渲染视图 / 指纹视图」双视图同步机制，在配合 LivingMemory、RAG 与动态时间戳注入时仍可稳定命中暖会话，仅增量发送新轮次消息。
- **多模态读图与长图无损还原** — 拦截并清洗入站图片（魔数校验、剥离 PNG/JPEG 元数据、手机竖拍 EXIF 方向自动旋正），支持按会话隔离缓存；自动提取 QQ 合并转发记录中的图片与动图（单轮上限 8 张、`fileid` 去重），并在 AstrBot 4.30+ 下安全还原 `temp` 中的未压缩静态原图，避免超长截图被预压缩糊成色块。
- **原生多模态附件读取（视频 / 音频 / 文件）** — 安全接管直发与引用的视频、音频/语音与 PDF/纯文本附件（在「多模态附件读取」中调整开关、大小、时长与后缀白名单）；仅允许当轮真实组件落盘文件与显式 `audio_urls` 授权读取，按 64 KiB 分块复制到单轮目录、结束后立即删除，历史重放与超限/不支持格式平滑降级为中文占位，兼顾暖会话命中与分层路径脱敏。
- **工具前即时过渡句** — 在非流式且未开启回复内容审核时，可将模型调用工具前写出的过渡句提前发给用户，并在最终答复中自动去重；涉及媒体时仅先发通过路径脱敏检查的完整短句。
- **纵深安全边界** — 固定独立隔离工作区（脏目录拒启与软链/Junction 防护）、每会话独立图片读写目录、`--settings` 显式封禁命令执行与文件写入、按三来源（工作区 / 全局 / 内置插件）自动发现并实行最小权限 MCP 白名单；媒体下载拦截识别到的链路本地与组播地址，同时保留环回和私网访问以兼容本机图片服务。
- **即插即用的本地 MCP 扩展** — 内置两个零额外依赖的本地 `stdio` MCP Server（[Google Lens 识图](mcp_servers/README.md) 与 [MemeWiki 热梗词典](mcp_servers/README.md)），通过 `enabled_mcp_servers` 白名单热切换，无需修改核心代码。

## 在私聊和群聊中使用 AstrBot 工具

如果你希望 `agy` 会话调用 AstrBot 宿主中已注册的插件工具，可以开启 Bridge 功能（私聊和群聊的工具白名单默认均为空）：

- **私聊**：开启 `bridge_enabled` 后，有状态私聊可调用 `enabled_bridge_tools` 白名单中的工具。
- **群聊**：需要额外开启 `bridge_allow_group_chat`，并在 `enabled_group_bridge_tools` 中单独放行。同一群聊里成员交替发言时会复用同一个暖进程，但每次调用都会按当前发言人重新鉴权，且宿主标记为 `admin` 的工具在群聊中一律拒绝。把工具加入群聊白名单前，请先确认它只读取当前群共享的数据。

管理员可发送 `/agy tools` 核对当前白名单及被屏蔽工具的原因。详见 [配置参考](docs/configuration.md#bridge) · [权限与信任范围](docs/architecture.md)。

## 按会话限制能力

在 **「扩展功能 → AGY CLI」** 中，你可以为不同的 AstrBot 配置文件创建并绑定权限策略，保存前也可以分别预览它在群聊和私聊里的实际生效结果。没有绑定策略的配置文件，以及无法识别来源的调用，都会自动使用兜底策略。

内置的「纯文字」和「图文」模板默认会禁止 `agy` 原生联网搜索。禁搜已在 Windows 和 Arch Linux 上单独验证，新模型无需添加白名单。**如果本机 `agy` CLI 版本发生变化，插件只会记录告警；但一旦运行时安全校验失败，仍会暂停聊天以防绕过。** 启用前请先阅读[配置与恢复说明](docs/configuration.md#session-permissions)。

## 开始使用

1. **准备 `agy` CLI**。在运行 AstrBot 的账户和环境中登录，确认 `agy --version` 和 `agy models` 正常返回。Linux 用户可直接查看[桌面版步骤](docs/getting-started.md#linux)或 [Docker 部署示例](docs/getting-started.md#docker)。
2. **安装插件**：通过 AstrBot 安装插件 ZIP 包，或将文件直接放入实体目录 `data/plugins/astrbot_plugin_agy_cli`；完成后重载插件并刷新 WebUI。
3. **添加模型服务商**：打开 AstrBot WebUI「模型提供商 → 对话模型 → 新增服务商」，选择 **`agy_cli_chat_completion`**（Antigravity CLI），点击拉取或填写模型名（支持自动剥离 `--effort` 思考挡位后缀，如 `-high`），保存并启用。
4. **验证运行状态**：在聊天窗口发送几轮对话，或由管理员发送 `/agy status` 查看受管 Provider、暖进程池、熔断器与 MCP 白名单状态。

完整安装、多模型思考挡位配置与 MCP 接入步骤请见 [快速开始](docs/getting-started.md)。

## 使用须知与已知限制

- **平台与环境**：OneBot v11 沿用 AstrBot 的 `aiocqhttp` 适配器，已在 Windows 使用 LLBot 实测群聊与引用媒体；Linux 下的 OneBot v11 消息投递与 NapCat 尚未实测。[Docker 同容器测试](docs/getting-started.md#docker)已验证重建后免登录、读图、暖会话、权限切换、Bridge 与禁搜，非 root 账户、容器内管理页交互及真实平台投递仍待验证。引用图片或语音排查见[媒体排查指南](docs/faq.md#onebot-media)。
- **建议关闭流式输出**：建议在 AstrBot 中关闭「流式输出（`streaming_response`）」使用，以完整启用工具前过渡句推送（涉及图片或附件的轮次即使开启流式也会自动缓冲并完成整段内部路径脱敏后再交付）。
- **Windows 冷启动黑框**：允许 `agy` CLI 后台自动更新时，冷启动可能会弹出黑色命令行窗口并抢占焦点。插件默认开启「禁止 agy CLI 后台自动更新」开关，详见[更新设置与排错说明](docs/getting-started.md#6-已知限制与排错说明)。

## 文档导航

[快速开始](docs/getting-started.md) · [按场景配置](docs/usage.md) · [常见问题](docs/faq.md) · [配置参考](docs/configuration.md) · [命令说明](docs/commands.md) · [架构说明](docs/architecture.md) · [MCP 扩展指南](mcp_servers/README.md) · [更新记录](CHANGELOG.md)

## 致谢

- **[tencent-connect/dsh-qqbot](https://github.com/tencent-connect/dsh-qqbot)**：感谢该项目在 QQBot 接入思路与工程架构上提供的启发与参考。
- **GPT & Gemini**：感谢 OpenAI GPT 与 Google Gemini 两位大仙在本项目的方案设计、编码实现、联调排错与代码审阅过程中提供的全程协助。

---

开源许可证：[MIT License](LICENSE)
