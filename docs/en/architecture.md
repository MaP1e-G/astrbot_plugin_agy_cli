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
| [`main.py`](../../main.py) | AstrBot `Star` entrypoint: registers/unregisters `agy_cli_chat_completion`, handles hot reload (cross-purge while preserving non-managed active providers), binds `on_waiting_llm_request` / `on_llm_request` / `on_llm_response` event & attachment provenance hooks, and exposes `/agy` admin commands. |
| [`agy_provider/provider.py`](../../agy_provider/provider.py) | `AgyCliProvider` adapter implementing `text_chat()`, `text_chat_stream()`, `get_models()`, `test()`, `terminate()`, task-scoped `contextvars.ContextVar` event & attachment provenance binding, and uniform provider-boundary error sanitization. |
| [`agy_provider/prewarm.py`](../../agy_provider/prewarm.py) | Global standby capacity, launch compatibility and single-use transfers. Bridge sessions are registered on claim. |
| [`agy_provider/process_settings.py`](../../agy_provider/process_settings.py) | Dashboard settings validation, conflict detection, persistence and pool refresh. |
| [`agy_provider/native_turn.py`](../../agy_provider/native_turn.py) | Validates native turns, steering receipts and senders before restoring attachment sources and Bridge access. |
| [`agy_provider/scheduling.py`](../../agy_provider/scheduling.py) | Manages debounce windows, per-profile overrides, conflicts and backups of damaged settings. |
| [`views/dashboard/processes.js`](../../views/dashboard/processes.js) | Process presets, startup combinations and capacity checks. |
| [`views/dashboard/scheduling.js`](../../views/dashboard/scheduling.js) | Edits scheduling rules and confirms repairs to damaged settings. |
| [`agy_provider/runner.py`](../../agy_provider/runner.py) | `AgyProcessPool`: warm pool lifecycle (LRU eviction, idle TTL reaper, turn-cap recycling, concurrency semaphore & per-session lock, irreversible shutdown serialized with reset, ephemeral stateless settings & media cleanup, per-turn attachment cleanup, and live directory leases). |
| [`agy_provider/turn_stream.py`](../../agy_provider/turn_stream.py) | Single-turn NDJSON I/O loop: `await_io()` bounded by `deadline` / `abort_signal` / `shutdown_event`, per-step buffered pre-tool progress push with bounded timeout, media-context stream→buffer switching with sanitized catch-up delivery, single empty-reply follow-up, and dual-channel permission-denial detection. |
| [`agy_provider/protocol.py`](../../agy_provider/protocol.py) | NDJSON stream parser (`init`, `tool_call`, `tool_error`, `thinking`, `text_delta`, `text_full`, `checkpoint`, `result`), cumulative token usage delta tracking, error classification, progress prefix/line deduplication, and sanitizer re-exports. |
| [`agy_provider/media_sanitizer.py`](../../agy_provider/media_sanitizer.py) | Structured 4-layer media path sanitizer (valid JSON double-quoted string literals → Markdown link boundaries → known `media_sessions` roots → privacy-first bare-text fallback) covering both images and disposable attachment copies. |
| [`agy_provider/context_sync.py`](../../agy_provider/context_sync.py) | Dual-view context sync (Render View / Fingerprint View), AstrBot 4.24–4.30+ checkpoint filtering, QQ forwarded-image extraction (dedup + cap 8/turn), AstrBot 4.30+ safe original-image restoration, and multimodal attachment rendering/degradation. |
| [`agy_provider/media.py`](../../agy_provider/media.py) | Media ingestion across 5 source types (local path, `file://`, `data:`, `base64://`, HTTP), magic-byte validation, PNG chunk allowlisting & JPEG metadata stripping, EXIF Orientation transposition, `_SafeResolver` SSRF protection, per-session eviction, and live attachment-lease coordination. |
| [`agy_provider/attachments.py`](../../agy_provider/attachments.py) | Native multimodal attachment pipeline: host `temp` symlink/junction and UNC guards, native video/audio/file magic & text validation, independent WAV integrity checks, pure-Python + optional `ffprobe` duration probing, and `TurnAttachmentManager` 64 KiB chunked staging & shielded cleanup. |
| [`agy_provider/attachment_sources.py`](../../agy_provider/attachment_sources.py) | Request-scoped attachment provenance observer: tracks real message/quoted component materializations across `on_waiting_llm_request` / `on_llm_request` (supporting fallback candidates and captionless requests) so plain text or RAG notices can never authorize files. |
| [`agy_provider/attachment_notices.py`](../../agy_provider/attachment_notices.py) | Exact notice boundary matcher and bounded in-memory redaction index (max 256 notices / 262144 chars) using render-owned literal matchers to strip all seven direct/quoted notice forms while preserving adjacent prose. |
| [`agy_provider/attachment_history.py`](../../agy_provider/attachment_history.py) | Per-message observation boundary recovery across both render and persisted views, aligning structured and collapsed histories by unique observation order without storing ordinary prose or re-granting historical file access. |
| [`agy_provider/security.py`](../../agy_provider/security.py) | Defense-in-depth workspace guard (`.media_cache` & `.agents` only; blocks symlinks/junctions), 3-source MCP discovery, atomic least-privilege `--settings` generation & pruning, and per-session media scope allocation. |
| [`agy_provider/cli_exec.py`](../../agy_provider/cli_exec.py) | `agy` executable resolution (Windows / Linux), CLI arg/env assembly, `CircuitBreaker`, and cross-platform managed process spawn & tree-termination entrypoints. |
| [`agy_provider/linux_process.py`](../../agy_provider/linux_process.py) | Isolated Linux process-group ownership: launches each CLI in its own session (`start_new_session=True`), keeps the leader waitable via `waitid(WNOWAIT)` until full `SIGTERM → SIGKILL` group teardown finishes, supports both `pidfd_open` and polling fallback, and guards against signaling the host process group. |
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
5. **Media download checks**: Validates request and redirect targets against link-local and multicast ranges. Images allow loopback and private networks for local OneBot services (an explicit image proxy may perform DNS resolution). Remote audio and video restored during proactive replies connect directly, permitting only the adapter's supplied local endpoint while rejecting redirects to other non-public addresses or HTTPS-to-HTTP downgrades; downloads enforce per-type byte budgets chunk-by-chunk, re-verify converted audio size, and clean up temporary files when each operation finishes (earlier AstrBot preprocessing is outside this downloader).
6. **Spoof-Resistant Original-Image Restoration**: Parses AstrBot 4.30+ `[Image N: original path ...]` notices only from trailing parts (`part_idx > 0`), rejects Windows UNC and device namespaces (`\\`, `//`, `\\?\`, `\\.\`) in memory before any filesystem syscall, enforces `get_astrbot_temp_path()` containment and contiguous `1..N` image numbering, and strips unreachable host paths from the final prompt.

### 3.3 Pre-Tool Progress Messages

- **Per-task concurrency isolation**: `on_agy_llm_request` stores the active `AstrMessageEvent` in a `contextvars.ContextVar` (AstrBot 4.30+ awaits request hooks and `text_chat()` in the same `asyncio.Task`), ensuring concurrent users in the same group never cross-quote each other.
- **Buffered lead-ins & deduplication**: Checks buffered text on `TOOL_CALL` or `TOOL_ERROR`, pushing up to 2 lead-ins per turn; `strip_sent_progress_prefix()` strips successfully delivered lead-ins from the final answer.
- **Media-context safety checks**: Applies to media turns and warm sessions that previously touched media. `_safe_media_progress()` requires candidate text to be at most 240 characters in total, unchanged under path sanitization, and composed of complete short sentences; if any check fails, all remaining lead-ins in that attempt are held for full-response sanitization so paths split across chunks cannot leak.
- **Bounded send timeout**: Wraps `on_progress_text()` with `await_io()` under a short timeout (`min(5.0s, remaining - min(5.0s, remaining * 0.5))`) so a stalled platform send never swallows the final answer.
- **Streaming & moderation yield**: Automatically disabled in `text_chat_stream()` and whenever AstrBot's `content_safety.also_use_in_response` is `true`.

### 3.4 Multimodal Attachment Lifecycle, Output Delivery & Structured Sanitization

- **Provenance binding & exact boundary recovery**: `attachment_sources.py` observes actual message and quoted component materializations during `on_waiting_llm_request` and binds them (along with original extra-part positions) to the original host request in `on_llm_request`, handling AstrBot 4.24 omitted conversation fields, captionless attachment turns, and fallback-model modality conversions while preventing auxiliary calls, plain text, or RAG snippets from authorizing files. `attachment_notices.py` and `attachment_history.py` maintain a bounded, memory-only, session/conversation-scoped redaction index (at most 256 notices, 262144 chars, and 256 message observations across render and persisted views) so both structured and collapsed histories recover exact boundaries without affecting fingerprints or re-granting historical file access; dependent records invalidate on eviction or Provider shutdown.
- **Proactive group replies**: Verifies the built-in request, live native turn, sender, and session before restoring direct and first-level quoted attachments for the original message; restored items stay out of host history and warm fingerprints. Quoted images must already be preprocessed by AstrBot inside its temp directory and share the current turn's image permissions and budget. Remote audio/video URLs are checked against policy and downloaded directly under Section 3.2 (with audio converted via AstrBot's `ensure_wav`), then validated for size, format, and duration before emitting a read hint.
- **Validation, disposable staging & live directory leases**: `attachments.py` resolves `get_astrbot_temp_path()` independently of AstrBot 4.30's image helper (supporting `4.24–4.30+`), checks every path component for symlinks/junctions and UNC prefixes, runs metadata, magic/text sampling, and duration-independent WAV RIFF/fmt/data integrity checks in worker threads (re-verified on staged copies), and probes duration via pure-Python container parsers with optional 5-second `ffprobe` fallback bounded by the shared turn deadline and `max_attachments_per_turn`. `TurnAttachmentManager` lazily streams compliant copies in 64 KiB chunks to `media_sessions/<scope>/turn_<token>/att_<n>_<digest><ext>` under existing session read permissions; pool-level thread-safe live leases coordinate atomically with `MediaCacheManager` to protect active turn folders during image pruning and reclaim stale orphans; `runner.py` shields cleanup across success, error, retry, stream close, and repeated cancellation, waiting for open handles and probe subprocesses to exit before deleting copies.
- **Media response delivery**: Whenever a turn carries attachments, a warm session has previously touched media, or Bridge returns images mid-turn, the plugin buffers and sanitizes the remaining reply as a whole. If streaming already emitted partial text before switching to buffering, the terminal step emits the unsent sanitized suffix (`is_chunk=True`) before submitting the full reply (`is_chunk=False`). Non-streaming lead-ins follow the checks above, and CLI error text is sanitized before delivery.
- **Structured layered sanitizer (`media_sanitizer.py`)**: Processes outbound text forward through four layers — (1) valid JSON double-quoted string literals (`json.loads` → sanitize → `json.dumps`), (2) Markdown link boundaries (preserving complete external links while stripping local media links), (3) exact known `media_sessions` roots, and (4) privacy-first unquoted bare-text fallback — following the contract that structured syntax preserves fidelity while unquoted bare text prioritizes privacy across both images and `turn_*/att_*` paths, relative paths, and special directory names.

---

## Session Permissions

- **Storage & dashboard handlers**: `main.py` loads a `PermissionStore` per plugin instance and exposes immutable snapshots via shared runtime config. `permission_web.py` serves state, catalog, preview, and save endpoints using the host-supplied Dashboard identity. A serialized writer verifies the revision, validates the new backup and main file in order, and atomically swaps `permissions.commit`; stale callbacks reject writes after plugin unload. Storage assumes a single writer process per data directory.
- **Origin resolution & caption short-circuit**: `permission_source.py` resolves the AstrBot base configuration ID from the active message scope or a trusted event (a bare `session_id` grants no permissions). Captioning and compression can inherit an origin while remaining stateless. Because AstrBot 4.30.3 lacks a caption task tag, direct calls from `GroupChatContext.get_image_caption` are short-circuited when images are denied — caller detection is used strictly to skip disallowed work and can never grant access.
- **Preview & runtime enforcement**: `permissions.py` backs both preview and execution. Each request captures its policy before waiting on the session lock, subtracting restricted capabilities from model and plugin upper bounds; runtime still checks tool origins and host authorization. Warm compatibility compares effective settings, media scope, and tools (toggling images off and on rotates media directories while keeping prior text available). Images count on receipt, and Bridge-returned images share the current turn's budget. Natural model replies take priority; an explicit denial followed by an empty regular chat reply yields a short fallback.
- **Search-denial guard**: Search denial imposes no model allowlist and caches executable version probes by binary identity (version differences log a warning only). `search_guard.py` generates an internal agent allowlist and deny hook, verifying `init.agent` / `init.model` / `init.cwd` on cold start and re-verifying both files before every write (blocking input on failure). Because `init.tools` includes global tools, it cannot independently confirm the final effective tool list. See [limits and recovery](configuration.md#session-permissions).

## Bridge Sessions and Permissions

### Native Turn Tracking and Steering Verification

AstrBot 4.30.3 converts steering follow-ups into plain text. [`native_turn.py`](../../agy_provider/native_turn.py) binds the active runner and conversation at the start of an AGY main turn and temporarily wraps `steer` on that turn instance (even with Bridge disabled, leaving host classes and files untouched) to verify accepted inputs, restoring it on completion. Verified same-sender text follow-ups retain attachment sources from the original message.

Every restart must match the provider, session, conversation ID, and cancellation signal. The plugin matches consumed tickets item-by-item against observed same-sender receipts (each ticket sequence is single-use) before rebinding tools still active within the original scope; missing proof or mixed senders keep the verified session origin while disabling Bridge for that run. Older hosts without native turn metadata keep one-shot binding.

### Process Credentials and Slot Isolation

In the managed workspace, `agy` starts the `astrbot_bridge` stdio adapter and exchanges a single-use token over `127.0.0.1` for a process credential. Each turn binds its original event, host tools, and deadline, revoking access before final delivery; normal streaming `aclose()` after final delivery preserves the warm process. Switching speakers within the same group updates the turn binding, whereas an authenticated tool call arriving between turns permanently taints the slot and forces a fresh process and credential on the next turn (idle `tools/list` and `ping` leave the slot reusable).

### Tool Filtering, Moderation, and Group Policies

- **General checks & moderation**: Every call checks the Bridge allowlist, current-turn visible host tools, and tool category before authorizing against the active speaker. Bridge supports text, JSON, session-scoped images, and messages yielded by tools; when response moderation is on, controlled sends route text back through the main reply (a third-party tool calling `event.send()` directly bypasses this layer). External `MCPTool`, `HandoffTool`, background tools, inactive tools, and unknown `_wrapped` proxies are excluded, and WebChat `ViewResult` stays disabled.
- **Group policy precedence & execution context**: Each group call evaluates host policy in order: resource-key `permission` → legacy `tool_permissions["_default"][tool_name]` → manager default (`4.29.4` uses `sp.global_get` and two-argument checks; `4.30.3` keeps resource permissions). Tools marked `admin` are always blocked in groups even for admin speakers, policy read failures block the call, and hosts predating tool permissions fall back to current-turn tool checks. Authorized calls run with the speaker's original event and run context; denials return a fixed string without forwarding sender IDs from host errors. `get_group_message_history` and third-party local tools follow this same path, though host policy alone cannot inspect internal identity checks, personal-data reads, or extra side effects inside a tool.

### Managed Workspace Secret Isolation and Legacy Migration

- **On-demand launcher (`native_stdio_launcher.py`)**: Only managed local stdio MCP entries with a nonempty `env` dict use `native_stdio_launcher.py`. Snapshots store only the original config path, server name, startup hash, and CLI behavior fields, while the launcher reads `command`, `args`, and `env` from the original file at startup for that server alone. The CLI continues handling `disabled`, tool filters, timeouts, `cwd`, and placeholder-only env fields for plugin variables; scripts and plugin resources copy as before. Config edits produce a new hash and rebuild warm processes, and stale references refuse to launch. Local stdio entries with missing/empty/null `env` and remote MCP entries retain native CLI startup, meaning their config (including credentials embedded in `command`/`args` or remote Authorization/OAuth secrets) is still copied into snapshots.
- **Immediate legacy migration**: Plugin initialization runs one legacy snapshot migration before any chat (even when Bridge is disabled), immediately retiring any `workspace_bridges/wb_[0-9a-f]{16}` directory whose `.agents/mcp_config.json` includes `astrbot_bridge` and any non-launcher local stdio entry with nonempty `env` — independent of old Python or plugin paths (active/pending references retry on release). Ordinary TTL cleanup uses directory mtime without checking content hashes or media contents. Symlink and Junction directories are excluded; immediate migration also skips configuration trees containing links. The original workspace and secret configs remain untouched.

### Shared Trust Domain and Group Security Boundary

Allowed local stdio MCP programs under the same `agy` process may inherit the child environment and share one trust domain — allow trusted programs only.

> **Group-chat security boundary**: Members of the same group share one warm process. When the host receives a tool request, it authorizes against the currently active speaker and cannot verify which turn issued it — a delayed call from an earlier turn may execute under the next member's identity (this risk has not been quantified). Allow only read-only tools accessing data shared by the current group, and keep tools that read personal data by caller identity, assign tasks, proactively send messages, write files, or run commands off the group list. Always verify what a third-party tool actually does before adding it.

## 4. Scope and Design Choices

- **Host tool access**: The provider strips the native `tool_use` modality and keeps text and optional image input. To let `agy` call an AstrBot tool, enable the MCP bridge and add the tool to the private or group allowlist.
- **Animated GIF handling**: Direct chat GIFs retain AstrBot 4.30+'s 3×3 keyframe montage for multi-frame comprehension; QQ forwarded GIFs are passed as raw `.gif` (rendered as frame 0 by `agy`; montage/MP4 conversion is on the post-V1 roadmap).
- **Stateless calls bypass the warm pool**: Captioning, compression, and `/test` probes never evict active chat sessions.

---

See also: [Quick Start](getting-started.md) · [Setup examples](usage.md) · [FAQ](faq.md) · [Configuration Reference](configuration.md) · [Changelog](../../CHANGELOG_en.md)
