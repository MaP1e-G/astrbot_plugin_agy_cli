<p align="center">
  <a href="../architecture.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to Home</a>
</p>

# Architecture

This document outlines the module layout, request lifecycle, dual-view context synchronization, six-layer security model, and V1 design trade-offs of `astrbot_plugin_agy_cli`.

---

## 1. System Overview

```mermaid
flowchart LR
    U["QQ / Chat Platform"] --> AB["AstrBot 4.24~4.30+ Pipeline"]
    AB -- "on_llm_request (ContextVar binding)" --> MAIN["main.py (Star Entrypoint)"]
    AB -- "text_chat / text_chat_stream" --> PROV["provider.py (AgyCliProvider)"]
    PROV --> POOL["runner.py (AgyProcessPool)"]
    POOL --> SYNC["context_sync.py (Dual-View Sync & Media Rendering)"]
    SYNC --> MEDIA["media.py (Sanitize, EXIF Rotate, SSRF Guard, Cache)"]
    POOL --> SEC["security.py (Workspace Guard, 3-Source MCP, --settings)"]
    POOL --> STREAM["turn_stream.py (NDJSON Stream, Timed Progress Push, Dedup)"]
    STREAM --> EXEC["cli_exec.py (CLI Probe, Env, CircuitBreaker, Tree Kill)"]
    EXEC -- "stdin/stdout stream-json" --> AGY["Official agy CLI Subprocess"]
    AGY -. "stdio (Allowlisted)" .-> MCP["mcp_servers/ (google_lens, memewiki)"]
    STREAM -- "Pre-tool progress (event.send)" --> U
    PROV -- "Final LLMResponse" --> AB
```

---

## 2. Module Responsibilities

| Module | Responsibilities |
|---|---|
| [`main.py`](../../main.py) | AstrBot `Star` entrypoint: registers/unregisters `agy_cli_chat_completion`, handles hot reload (cross-purge while preserving non-managed active providers), binds `on_llm_request` / `on_llm_response`, and exposes `/agy` admin commands. |
| [`agy_provider/provider.py`](../../agy_provider/provider.py) | `AgyCliProvider` adapter implementing `text_chat()`, `text_chat_stream()`, `get_models()`, `test()`, `terminate()`, plus task-scoped `contextvars.ContextVar` event binding (eliminating same-group concurrent crosstalk). |
| [`agy_provider/runner.py`](../../agy_provider/runner.py) | `AgyProcessPool`: warm pool lifecycle (LRU eviction, idle TTL reaper, turn-cap recycling, concurrency semaphore & per-session lock, irreversible shutdown serialized with reset, ephemeral stateless settings & media cleanup). |
| [`agy_provider/turn_stream.py`](../../agy_provider/turn_stream.py) | Single-turn NDJSON I/O loop: `await_io()` bounded by `deadline` / `abort_signal` / `shutdown_event`, per-step buffered pre-tool progress push with bounded timeout, single empty-reply follow-up, and dual-channel permission-denial detection. |
| [`agy_provider/protocol.py`](../../agy_provider/protocol.py) | NDJSON stream parser (`init`, `tool_call`, `tool_error`, `thinking`, `text_delta`, `text_full`, `result`), cumulative token usage delta tracking, error classification, and progress prefix/line deduplication. |
| [`agy_provider/context_sync.py`](../../agy_provider/context_sync.py) | Dual-view context sync (Render View / Fingerprint View), AstrBot 4.24–4.30+ checkpoint filtering, QQ forwarded-image extraction (dedup + cap 8/turn), and AstrBot 4.30+ safe original-image restoration & host-path notice stripping. |
| [`agy_provider/media.py`](../../agy_provider/media.py) | Media ingestion across 5 source types (local path, `file://`, `data:`, `base64://`, HTTP), magic-byte validation, PNG chunk allowlisting & JPEG metadata stripping, EXIF Orientation transposition, `_SafeResolver` SSRF protection, and per-session eviction. |
| [`agy_provider/security.py`](../../agy_provider/security.py) | Defense-in-depth workspace guard (`.media_cache` & `.agents` only; blocks symlinks/junctions), 3-source MCP discovery, atomic least-privilege `--settings` generation & pruning, and per-session media scope allocation. |
| [`agy_provider/cli_exec.py`](../../agy_provider/cli_exec.py) | `agy` executable resolution, CLI arg/env assembly, `CircuitBreaker`, and cross-platform process-tree termination. |
| [`agy_provider/config.py`](../../agy_provider/config.py) | Typed runtime config coercion, `RuntimeConfigStore` atomic snapshots, `modalities` clamping, `--effort` resolution, and config signature hashing. |
| [`mcp_servers/`](../../mcp_servers/README.md) | V1-B local `stdio` MCP servers: `google_lens_server.py` (SerpAPI reverse image search scoped to session media dir) and `memewiki_server.py` (short-lived read-only SQLite + `cnmeme.wiki` public API fallback). |

---

## 3. Core Design Decisions

### 3.1 Dual-View Context Sync & Warm Process Reuse

AstrBot injects ephemeral blocks (`_no_save`), LivingMemory / RAG excerpts, and dynamic timestamps (`Current datetime:`) on every turn. Comparing raw prompt strings directly would constantly bust warm caches.

`context_sync.py` separates two views:
- **Fingerprint View**: Strips `_no_save` parts, `<RAG-Faiss-Memory>` blocks, and `Current datetime:` lines to compute deterministic per-turn prefix hashes for warm-hit matching.
- **Render View**: Retains full injected content and ingests images only for the turns actually sent.
  - **Warm hit** (alive handle, matching config signature & system prompt hash, under turn cap, matching history prefix): sends only the new turn over `stdin`.
  - **Cold start / rebuild** (model switch, `/new`, system prompt change, or turn cap reached): spawns a fresh process and replays full context.
- **Stateless isolation** (`persist=False`, e.g., image captioning, context compression, connectivity test): runs in an ephemeral scope whose settings JSON and temporary media directory are always cleaned up on success, error, or mid-setup cancellation.

### 3.2 Six-Layer Security Model

1. **Isolated Clean Workspace**: Rejects startup if `workspace_dir` is a symlink/junction or contains root entries outside `{".media_cache", ".agents"}`.
2. **Per-Session Media Isolation**: Each `(session_id, conversation_id)` receives a dedicated `<plugin_data_dir>/media_sessions/s_<hash>/` directory (or `e_<token>/` for stateless calls), passed as both `--add-dir` and `AGY_MEDIA_SESSION_DIR`, preventing cross-chat image access.
3. **Explicit `--settings` Deny Rules**: Denies `command(*)`, `write_file(*)`, `execute_url(*)`, and unauthorized `read_file` / `read_url`; allows reading only the session's media directory and logs a warning if global `settings.json` has overly broad allow rules.
4. **3-Source MCP Allowlisting**: Discovers MCP server IDs across workspace `.agents/mcp_config.json`, global config, and builtin plugins; empty `enabled_mcp_servers` writes `mcp(*)` deny-all, while non-empty allowlists explicitly deny all non-whitelisted discovered servers.
5. **SSRF Protection on Downloads**: Direct fetches bind `_SafeResolver` to block loopback, private, link-local, and cloud metadata IPs. When an explicit proxy is configured, local DNS failures or pollution (`0.0.0.0`) can fall back to the proxy, while confirmed cloud metadata targets (`169.254.169.254`, etc.) remain hard-blocked.
6. **Spoof-Resistant Original-Image Restoration**: Parses AstrBot 4.30+ `[Image N: original path ...]` notices only from trailing parts (`part_idx > 0`), rejects Windows UNC and device namespaces (`\\`, `//`, `\\?\`, `\\.\`) in memory before any filesystem syscall, enforces `get_astrbot_temp_path()` containment and contiguous `1..N` image numbering, and strips unreachable host paths from the final prompt.

### 3.3 Pre-Tool Progress Messages

- **Per-task concurrency isolation**: `on_agy_llm_request` stores the active `AstrMessageEvent` in a `contextvars.ContextVar` (AstrBot 4.30+ awaits request hooks and `text_chat()` in the same `asyncio.Task`), ensuring concurrent users in the same group never cross-quote each other.
- **Per-step buffering & deduplication**: Accumulates text per step, flushes on `TOOL_CALL` / `TOOL_ERROR` (max 2 pushes/turn), and strips sent segments from the final response via `strip_sent_progress_prefix()`.
- **Bounded send timeout**: Wraps `on_progress_text()` with `await_io()` under a short timeout (`min(5.0s, remaining - min(5.0s, remaining * 0.5))`) so a stalled platform send never swallows the final answer.
- **Streaming & moderation yield**: Automatically disabled in `text_chat_stream()` and whenever AstrBot's `content_safety.also_use_in_response` is `true`.

---

## Bridge sessions and permissions

In the managed workspace, `agy` starts the `astrbot_bridge` stdio adapter and exchanges a single-use credential for a process credential over `127.0.0.1`. Each turn binds its original event, host tools, and deadline. Access is revoked before the final response. Streaming `aclose()` after final delivery preserves the warm process. The next speaker in the same group gets a new turn binding. An authenticated tool call between turns permanently taints the slot and forces a fresh process and credential on the next turn. An idle `tools/list` or `ping` leaves the slot reusable.

The bridge checks the allowlist, the tools visible in the current turn, and the tool category before checking host permissions for the sender. It supports text, JSON, session-scoped images, and messages yielded by tools. With response moderation enabled, text on the controlled send path returns through the main reply. A third-party tool calling `event.send()` directly bypasses this moderation step. The bridge excludes external `MCPTool`, `HandoffTool`, background tools, inactive tools, and unknown `_wrapped` proxies. WebChat `ViewResult` rendering stays disabled on this path.

Each group call also reads the host policy in order of precedence: the resource key’s `permission`, the legacy `tool_permissions["_default"][tool_name]` setting, then the manager’s default. AstrBot 4.29.4 uses the host's `sp.global_get` and two-argument permission check; 4.30.3 retains resource permissions. An `admin` policy blocks the call even when the current speaker is an administrator. Failure to read a required policy blocks the call. Hosts predating tool permissions retain their current-turn tool checks. After the group check, host authorization and execution use the speaker’s original event and run context. Permission denials return a fixed message without forwarding sender IDs from host errors. `get_group_message_history` uses that event to scope its query to the current group. Third-party local tools follow the same path. The policy cannot reveal identity checks, access to personal data, or additional actions implemented inside a tool.

Only managed local stdio MCP entries with a nonempty `env` dictionary use `native_stdio_launcher.py`. Their snapshots contain the original configuration path, server name, startup hash, and CLI behavior fields. The launcher reads `command`, `args`, and `env` from the original configuration and applies them only to that server. The CLI still handles `disabled`, tool filters, timeouts, and `cwd`. Placeholder-only environment fields let the CLI expand plugin variables using its own variable store. Plugin scripts and resources retain their existing snapshot behavior. Configuration changes produce a new hash and rebuild the warm process; an old reference refuses to launch if its startup configuration has changed. Local stdio entries with missing, empty, or null `env`, and remote MCP entries, retain native CLI startup. Their configuration, including credentials embedded in `command` / `args` or remote Authorization and OAuth client secrets, is still copied into snapshots.

Plugin initialization performs one legacy snapshot migration, including when Bridge is disabled, before any conversation. A managed `workspace_bridges/wb_[0-9a-f]{16}` directory is retired immediately if `.agents/mcp_config.json` contains `astrbot_bridge` and any MCP configuration still has a local stdio entry with nonempty `env` that does not use the launcher. Detection does not depend on the old Python or plugin absolute path. Active or pending references remain protected and are retried after release. Ordinary cleanup uses directory modification time and the existing TTL without validating content hashes or media contents. Symlink and Junction directories are excluded; immediate migration also skips configuration trees containing links. The original workspace and credential configuration remain unchanged.

Allowed local stdio MCP programs in the same `agy` process may inherit the child environment and share a trust domain. Only allow trusted programs.

> Group members share a warm process. The host checks the active speaker’s permissions when it receives a request and cannot verify which turn issued it. A delayed request from a previous turn may execute as the current member. This risk has not been quantified. Allow only read-only tools shared by the current group. Keep tools that access personal data using the caller’s identity, assign tasks, proactively send messages, write files, or run commands off the group list. Verify what a third-party tool actually does before adding it.

## 4. Scope and design choices

- **Host tool access.** The provider strips the native `tool_use` modality and keeps text and optional image input. To let `agy` call an AstrBot tool, enable the MCP bridge and add the tool to the private or group allowlist.
- **Animated GIF handling**: Direct chat GIFs retain AstrBot 4.30+'s 3×3 keyframe montage for multi-frame comprehension; QQ forwarded GIFs are passed as raw `.gif` (rendered as frame 0 by `agy`; montage/MP4 conversion is on the post-V1 roadmap).
- **Stateless calls bypass the warm pool**: Captioning, compression, and `/test` probes never evict active chat sessions.

---

See also: [Quick Start](getting-started.md) · [Configuration Reference](configuration.md) · [Changelog](../../CHANGELOG_en.md)
