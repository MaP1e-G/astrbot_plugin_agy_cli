<p align="center">
  <a href="../commands.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to Home</a>
</p>

# Commands Reference

The plugin exposes the `/agy` admin command group for inspecting pool status, diagnosing issues, and resetting warm processes or circuit breakers. All subcommands require AstrBot **Admin** permission (`@filter.permission_type(filter.PermissionType.ADMIN)`).

---

## Quick Reference

| Command | Permission | Description |
|---|---|---|
| `/agy status` | Admin | Display all managed `agy_cli_chat_completion` providers, effective modalities, warm process pool details, circuit breaker state, MCP allowlist, and local Call Logs Viewer status. |
| `/agy tools` | Admin | Inspect the bridge tool catalog, allowlist, and reasons for hard exclusions. |
| `/agy reset` (alias for `/agy reset all`) | Admin | Terminate all warm processes across managed providers and clear circuit breaker state (next turn cold-starts and resyncs context). |
| `/agy reset cb` | Admin | Clear circuit breaker cooldown only, **keeping** existing warm processes alive. |

---

## 1. `/agy status`

Returns a concise runtime snapshot. Example output:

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

Field breakdown:

- **Managed instances**: Number of enabled `agy_cli_chat_completion` providers managed by this plugin.
- **`enabled_mcp_servers`**: Global default native MCP allowlist (`(none)` when empty); providers with a per-model override also show `mcp=` on their instance line (`mcp=(none)` when explicitly cleared).
- **`call_log`**: Local Call Logs Viewer status and URL. Shows `call_log: disabled` when off (default), `call_log: http://127.0.0.1:<port>/ (enabled)` when active, or `call_log: enabled (web failed: <reason>)` / `call_log: enabled (store failed: <reason>)` if the Web server or SQLite store could not initialize (chat turns continue unaffected).
- **`bridge` / `group_bridge`**: AstrBot Tool MCP Bridge status:
  - Reports `bridge: http://127.0.0.1:<port> (enabled, whitelist=N)` when listening (`N` is the global private allowlist count), `bridge: disabled` when off, or `bridge: enabled (bind failed: <reason>)` if binding failed.
  - The separate `group_bridge:` line shows the group switch and global group allowlist count.
  - Providers with per-model overrides show `bridge_tools=` or `group_bridge_tools=` (an explicitly cleared list prints `(none)`).
- **`modalities`**: Clamped runtime modalities (`['text', 'image']` or `['text']`).
- **`warm`**: Count of active warm processes for that provider, followed by one line per warm session showing `session_tail`, subprocess `pid`, `agy` conversation ID prefix (`cid`), completed `turns`, and `idle` seconds.
- **`cb`**: Circuit breaker state — `CLOSED` when healthy, or `OPEN (<remaining>s, <reason>)` during cooldown.

---

## 2. `/agy tools`

Displays the global private and group Bridge allowlists and catalog status (the group section heading shows `bridge_allow_group_chat=true/false`). Tag meanings:

- **`[ALLOW]`**: Listed in the allowlist and passed catalog checks.
- **`[DENY]`**: Not listed in the allowlist.
- **`[MISSING]`**: Configured in the allowlist, but absent from the current host tool catalog.
- **`[BLOCKED: reason]`**: Hard-excluded (for example, `[BLOCKED: admin]` means restricted by host admin policy, and `policy_unavailable` means the host policy check failed). If a tool on the group allowlist is also blocked, `[LISTED]` is appended — e.g. `[BLOCKED: admin] restricted (...) [LISTED]`.
- **`[HIGH-RISK]`**: Reminder for administrators to verify the tool's actual behavior before exposing it.

> **Note**: Even when a tool shows `[ALLOW]` here, each call still passes per-model allowlists, current-turn visible host tools, and active-speaker permissions. Run `/agy reset` to refresh warm processes after hot-updating host tools.

---

## 3. `/agy reset [all|cb]`

### `/agy reset` or `/agy reset all`

- Closes every warm subprocess across all managed providers and resets all circuit breakers.
- **Typical uses**:
  - Apply edits to `.agents/mcp_config.json` or external proxy configuration immediately to active chats;
  - Force a clean cold rebuild if a warm session's context appears stale;
  - Recover cleanly after resolving rate-limit or authentication errors.

### `/agy reset cb`

- Resets only the circuit breaker (`OPEN` → `CLOSED`) without closing warm processes.
- **Typical uses**:
  - Resume immediately after a transient `429` rate limit or network/auth hiccup recovers, while keeping warm conversation caches intact.

---

See also: [Quick Start](getting-started.md) · [Configuration Reference](configuration.md) · [Architecture](architecture.md)
