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

### `/agy tools` (administrators)

`/agy tools` shows the global private and group allowlists. The group heading shows `bridge_allow_group_chat=true/false`. `[ALLOW]` marks a listed tool that passes the catalog checks, `[DENY]` means unlisted, and `[MISSING]` marks a configured name absent from the catalog. Blocked entries begin with `[BLOCKED: reason]`. A blocked tool on the group list also carries `[LISTED]`. For example, `[BLOCKED: admin] restricted (...) [LISTED]` means the host restricts that listed tool to administrators. The reason `policy_unavailable` indicates a failed policy check. `[HIGH-RISK]` prompts administrators to verify what the tool does. Each call also checks the model list, current turn’s visible tools, and sender permissions. After changing installed tools, `/agy reset` refreshes warm processes.

## 1. `/agy status`

A listening service reports `bridge: http://127.0.0.1:<port> (enabled, whitelist=N)`, where N counts the global private list. A disabled service reports `bridge: disabled`. A listener that failed to start reports `bridge: enabled (bind failed: <reason>)`. The separate `group_bridge:` line shows the group switch and global group list count. Models with overrides show `bridge_tools=` or `group_bridge_tools=`. An explicitly empty list shows `(none)`.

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
- **`enabled_mcp_servers`**: Active MCP allowlist (`(none)` when empty).
- **`call_log`**: Local Call Logs Viewer status and URL. Shows `call_log: disabled` when off (default), `call_log: http://127.0.0.1:<port>/ (enabled)` when active, or `call_log: enabled (web failed: <reason>)` / `call_log: enabled (store failed: <reason>)` if the Web server or SQLite store could not initialize (chat turns continue unaffected).
- **`modalities`**: Clamped runtime modalities (`['text', 'image']` or `['text']`).
- **`warm`**: Count of active warm processes for that provider, followed by one line per warm session showing `session_tail`, subprocess `pid`, `agy` conversation ID prefix (`cid`), completed `turns`, and `idle` seconds.
- **`cb`**: Circuit breaker state — `CLOSED` when healthy, or `OPEN (<remaining>s, <reason>)` during cooldown.

---

## 2. `/agy reset [all|cb]`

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
