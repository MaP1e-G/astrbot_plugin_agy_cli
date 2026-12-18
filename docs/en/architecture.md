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
5. **Media download checks** block detected link-local addresses (including `169.254.169.254`) and multicast addresses. Loopback and private addresses remain accessible for local OneBot/NapCat image servers. With an explicit proxy, failed DNS lookups or unspecified addresses may fall back to proxy resolution.
6. **Spoof-Resistant Original-Image Restoration**: Parses AstrBot 4.30+ `[Image N: original path ...]` notices only from trailing parts (`part_idx > 0`), rejects Windows UNC and device namespaces (`\\`, `//`, `\\?\`, `\\.\`) in memory before any filesystem syscall, enforces `get_astrbot_temp_path()` containment and contiguous `1..N` image numbering, and strips unreachable host paths from the final prompt.

### 3.3 Pre-Tool Progress Messages

- **Per-task concurrency isolation**: `on_agy_llm_request` stores the active `AstrMessageEvent` in a `contextvars.ContextVar` (AstrBot 4.30+ awaits request hooks and `text_chat()` in the same `asyncio.Task`), ensuring concurrent users in the same group never cross-quote each other.
- **Progress delivery** checks buffered text on `TOOL_CALL` or `TOOL_ERROR` and sends up to two lead-ins per turn. `strip_sent_progress_prefix()` removes successfully delivered segments from the final reply.
- **Media checks** also apply to warm sessions with prior media. `_safe_media_progress()` requires at most 240 characters in total, no changes under path redaction and complete short sentences. A failed check holds all further lead-ins in that attempt for full-response processing, protecting paths split across segments.
- **Bounded send timeout**: Wraps `on_progress_text()` with `await_io()` under a short timeout (`min(5.0s, remaining - min(5.0s, remaining * 0.5))`) so a stalled platform send never swallows the final answer.
- **Streaming & moderation yield**: Automatically disabled in `text_chat_stream()` and whenever AstrBot's `content_safety.also_use_in_response` is `true`.

### 3.4 Multimodal Attachment Lifecycle, Output Delivery & Structured Sanitization

- **Provenance binding & exact boundary recovery**: `attachment_sources.py` observes actual message and quoted component materializations during `on_waiting_llm_request` and binds them (along with original extra-part positions) to the original host request in `on_llm_request`, handling AstrBot 4.24 omitted conversation fields, captionless attachment turns, and fallback-model modality conversions while preventing auxiliary calls, plain text, or RAG snippets from authorizing files. `attachment_notices.py` and `attachment_history.py` maintain a bounded, memory-only, session/conversation-scoped redaction index (at most 256 notices, 262144 chars, and 256 message observations across render and persisted views) so both structured and collapsed histories recover exact boundaries without affecting fingerprints or re-granting historical file access; dependent records invalidate on eviction or Provider shutdown.
- **Proactive group replies** use the built-in request identity and live native turn to verify the sender, session and attachment source. Missing direct and explicitly quoted attachments are rendered only for the owning user message. The supplemental data stays out of host history and warm fingerprints. For audio and video URLs supplied by real components, the plugin checks read permissions before invoking AstrBot’s media resolver. Size, format and duration checks apply to the local file before staging. The size limit does not cap the host’s download.
- **Validation, disposable staging & live directory leases**: `attachments.py` resolves `get_astrbot_temp_path()` independently of AstrBot 4.30's image helper (supporting `4.24–4.30+`), checks every path component for symlinks/junctions and UNC prefixes, runs metadata, magic/text sampling, and duration-independent WAV RIFF/fmt/data integrity checks in worker threads (re-verified on staged copies), and probes duration via pure-Python container parsers with optional 5-second `ffprobe` fallback bounded by the shared turn deadline and `max_attachments_per_turn`. `TurnAttachmentManager` lazily streams compliant copies in 64 KiB chunks to `media_sessions/<scope>/turn_<token>/att_<n>_<digest><ext>` under existing session read permissions; pool-level thread-safe live leases coordinate atomically with `MediaCacheManager` to protect active turn folders during image pruning and reclaim stale orphans; `runner.py` shields cleanup across success, error, retry, stream close, and repeated cancellation, waiting for open handles and probe subprocesses to exit before deleting copies.
- **Media response delivery** buffers and sanitizes the remaining reply for attachments, warm sessions with prior media and images returned by Bridge mid-turn. If streaming already delivered some text, the plugin emits the unsent sanitized suffix (`is_chunk=True`) before the full final response (`is_chunk=False`). Non-streaming lead-ins follow the checks above. CLI errors are sanitized before delivery.
- **Structured layered sanitizer (`media_sanitizer.py`)**: Processes outbound text forward through four layers — (1) valid JSON double-quoted string literals (`json.loads` → sanitize → `json.dumps`), (2) Markdown link boundaries (preserving complete external links while stripping local media links), (3) exact known `media_sessions` roots, and (4) privacy-first unquoted bare-text fallback — following the contract that structured syntax preserves fidelity while unquoted bare text prioritizes privacy across both images and `turn_*/att_*` paths, relative paths, and special directory names.

---

## Session permissions

`main.py` loads a `PermissionStore` per plugin instance. Providers share immutable snapshots. The state, catalog, preview and save handlers in `permission_web.py` use the Dashboard identity supplied by the host. A serialized writer checks the revision, verifies the backup and main document, then replaces `permissions.commit`. Stale callbacks reject writes after unload. Storage assumes one writer process per data directory.

`permission_source.py` resolves the AstrBot base configuration ID from the active message scope or a trusted event. A bare `session_id` grants no permissions. Captioning and compression can inherit an origin while remaining stateless. AstrBot 4.30.3 lacks a caption task tag. The provider recognizes direct calls from `GroupChatContext.get_image_caption` only to skip disabled caption work. Caller detection cannot grant access.

Preview and execution share `permissions.py`. Each request captures its policy before waiting on the session lock. Model and plugin limits apply first. Execution checks tool origins and host authorization. Warm reuse depends on effective settings, media scope and tools. Toggling images off and on rotates directories and keeps previous text available. Bridge images share the current input budget. Natural answers take priority. An explicit denial followed by an empty regular chat response can produce a short fallback. `search_guard.py` generates an internal agent allowlist and a deny hook. The version probe is cached by executable identity and only issues warnings. Cold starts check `init.agent/model/cwd` against the request, with no model allowlist. Each write rechecks both files. Failed checks block chat input. `init.tools` includes global tools and cannot independently confirm the effective list. See [limits and recovery](configuration.md#session-permissions).

## Bridge sessions and permissions

AstrBot 4.30.3 converts steering input to text. [native_turn.py](../../agy_provider/native_turn.py) binds the active runner and conversation at the start of the AGY main turn. Even with Bridge off, it temporarily wraps `steer` on that turn instance to verify accepted inputs and restores it on completion. The host class and files remain unchanged. Verified same-sender follow-ups can retain attachment sources from the original message.

Each restart must match the provider, session, conversation ID and cancellation signal. The plugin checks consumed tickets against observed same-sender receipts and restricts tools to the original set still active in the run. Each ticket sequence can be claimed once. Missing proof or mixed senders disable Bridge while preserving the verified session origin. Older hosts without native turn metadata keep the one-shot binding.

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
