<p align="center">
  <strong>中文</strong> · <a href="en/commands.md">English</a> · <a href="../README.md">返回主页</a>
</p>

# 命令说明

插件提供 `/agy` 管理员运维指令组，用于查看运行状态、排查异常以及手动重置暖进程池与熔断器。所有子命令均带有 `@filter.permission_type(filter.PermissionType.ADMIN)` 权限校验，仅 AstrBot 管理员可执行。

---

## 命令速查

| 命令 | 权限 | 说明 |
|---|---|---|
| `/agy status` | 管理员 | 查看所有受管 `agy_cli_chat_completion` 实例的模型、有效模态、暖进程池详情、熔断器状态、MCP 白名单与本地调用日志观测页状态。 |
| `/agy tools` | 管理员 | 查看 Bridge 工具目录、白名单和硬屏蔽原因。 |
| `/agy reset`（等价于 `/agy reset all`） | 管理员 | 关闭所有受管实例的常驻暖进程并清空熔断器状态（下轮对话自动冷启动重建上下文）。 |
| `/agy reset cb` | 管理员 | 仅清空熔断器冷却状态，**保留**现有常驻暖进程不断开。 |

---

### `/agy tools`（管理员）

`/agy tools` 分别显示私聊和群聊全局名单，群聊标题显示 `bridge_allow_group_chat=true/false`。`[ALLOW]` 表示已列入名单并通过目录检查，`[DENY]` 表示未列入，`[MISSING]` 表示已列入但未发现。被屏蔽的工具以 `[BLOCKED: 原因]` 开头；群聊中已列入名单的屏蔽项另带 `[LISTED]`。例如 `[BLOCKED: admin] restricted (...) [LISTED]` 表示该工具虽在群名单内，仍受宿主管理员策略限制。`policy_unavailable` 表示无法核验策略。`[HIGH-RISK]` 提醒管理员核实工具实际行为。每次调用还须通过模型名单、本轮宿主可见工具集及发言人权限检查。宿主工具热更新后可用 `/agy reset` 刷新暖进程。

## 1. `/agy status`

监听成功时显示 `bridge: http://127.0.0.1:<port> (enabled, whitelist=N)`，N 是全局私聊名单条目数。关闭时显示 `bridge: disabled`，绑定失败时显示 `bridge: enabled (bind failed: <reason>)`。独立的 `group_bridge:` 行显示群开关与全局群名单计数。模型覆盖显示 `bridge_tools=` 或 `group_bridge_tools=`，显式空名单显示 `(none)`。

展示当前插件运行态摘要，典型输出如下：

```text
Agy CLI Provider 状态 (受管实例: 1)
enabled_mcp_servers: google_lens, memewiki
call_log: http://127.0.0.1:18765/ (enabled)
bridge: disabled
group_bridge: bridge_allow_group_chat=false whitelist=0
- [agy_cli/gemini-4-hydrogen-high] model=gemini-4-hydrogen-high modalities=['text', 'image'] warm=2 cb=CLOSED
  • USER_SESSION_EXAMPLE_0001 pid=18420 cid=9a7b3c12 turns=6 idle=42s
  • GROUP_SESSION_EXAMPLE_0002 pid=19104 cid=4f0e88d1 turns=3 idle=115s
```

字段含义：

- **受管实例**：当前已在 AstrBot 中启用并由本插件托管的 `agy_cli_chat_completion` Provider 数量。
- **`enabled_mcp_servers`**：当前放行的 MCP 服务器白名单（空时显示 `(none)`）。
- **`call_log`**：本地调用日志与只读 Web 观测页状态。默认关闭时显示 `call_log: disabled`；开启且监听成功时显示 `call_log: http://127.0.0.1:<port>/ (enabled)`；若端口冲突或存储初始化失败则显示 `call_log: enabled (web failed: <原因>)` 或 `call_log: enabled (store failed: <原因>)`（不影响正常对话）。
- **`modalities`**：裁剪后的运行期有效模态列表（仅 `text` 或 `text` + `image`）。
- **`warm`**：该实例下当前活跃的暖进程数量；下方逐行列出各会话尾号（`session_tail`）、子进程 `pid`、`agy` 会话 ID 前缀（`cid`）、已累计轮次（`turns`）及空闲秒数（`idle`）。
- **`cb`**：熔断器状态，正常为 `CLOSED`；冷却中显示 `OPEN (<剩余秒数>s, <触发原因>)`。

---

## 2. `/agy reset [all|cb]`

### `/agy reset` 或 `/agy reset all`

- 立即关闭全部受管实例中的常驻暖进程并重置熔断器。
- **常见使用场景**：
  - 修改了 `.agents/mcp_config.json` 或外部代理配置，希望已有会话立即生效；
  - 某个会话暖进程上下文异常，希望强制下轮冷启动重新同步历史；
  - 排查并解除限流/认证故障后希望全量恢复。

### `/agy reset cb`

- 仅复位熔断器（将 `OPEN` 恢复为 `CLOSED`），保留现有暖进程池。
- **常见使用场景**：
  - 触发 429 限流或临时网络认证报错后已确认恢复，不想等待剩余冷却倒计时，同时希望保留其他会话的暖缓存。

---

相关文档：[快速开始](getting-started.md) · [配置参考](configuration.md) · [架构说明](architecture.md)
