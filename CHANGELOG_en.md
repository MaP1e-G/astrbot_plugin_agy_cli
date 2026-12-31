<p align="center">
  <a href="CHANGELOG.md">中文</a> · <strong>English</strong> · <a href="README_en.md">Back to Home</a>
</p>

# Changelog

All notable changes to `astrbot_plugin_agy_cli` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.5.1] - 2026-12-31

### Fixed

- **Oversized summary recovery in long chats**: Fixed `prompt_too_large` failures when AstrBot's built-in compressor tries to summarize a long conversation. Once the plugin verifies the request comes from AstrBot's built-in compressor for a native main chat and would exceed the hard write limit even without images, it automatically recovers using the same summary model — no new settings or AstrBot Core changes required. If the cleaned text and existing captions fit in one write, it finishes in a single call; otherwise, it splits at a complete turn boundary and runs two sequential calls (summarizing the first half, then combining that handover summary with the second half for the final result).
- **Strict permissions and fail-closed history protection**: Recovery runs in an isolated stateless process (leaving the main warm session untouched), uses only existing text and captions without reopening historical images or attachments, and disables web search, URL reading, native MCP, and Bridge — **verified search denial is mandatory even when the chat normally allows search**. If search denial cannot be verified, permissions change mid-run, two parts cannot cover the input, the budget times out, or either step fails, the plugin stops cleanly without returning a partial summary and never alters AstrBot's stored history; AstrBot decides how to proceed.

### Improved

- **Distinguish AstrBot summaries from agy checkpoints in the Observatory**: Added an **AstrBot summary** badge in the call list (showing `1/1`, or `1/2` and `2/2` during recovery) to separate host summaries from **agy checkpoint** events, along with **Summary handling** and **Summary operation ID** fields in call details so you can compare latency and token usage across both steps. For privacy, recovery logs omit prompts, responses, reasoning, and raw context snapshots. See [summary recovery and troubleshooting](docs/en/faq.md#summary-recovery).
- **Plugin icon**: Added the same cat icon used in the AstrBot plugin marketplace.

## [1.5.0] - 2026-12-26

### Added

- **Native Linux runtime & Docker single-container deployment**: Added Linux `agy` discovery (`PATH` and `~/.local/bin/agy`), isolated process-group reclamation (`pidfd_open` with polling fallback so child trees never leak or signal the host group), and native ELF search-denial verification (tested reference `agy 1.6.4`). Verified official QQ Bot on Arch Linux x86_64 Desktop and automated single-container recreation checks (sign-in persistence, vision, warm sessions, policy changes, Bridge, and search restrictions) on `soulter/astrbot:v4.30.5`. See [Linux desktop setup](docs/en/getting-started.md#linux) and the [Docker example](docs/en/getting-started.md#docker).
- **OneBot v11 support**: Declared support for the `aiocqhttp` adapter and added [OneBot v11 setup instructions](docs/en/getting-started.md#onebot11) plus [quoted image and voice troubleshooting](docs/en/faq.md#onebot-media) (verified with LLBot on Windows AstrBot Desktop 4.30.5 for group chats, quoted images, files, and voice messages).
- **AGY Observatory session tracing**: Expanded the local viewer into a three-tab read-only Observatory (**Calls** / **Processes** / **Sessions**) backed by a warm-session lifecycle event table (tracking idle expiry, eviction, config changes, unexpected exits, and resets), with direct jumps from call details to the session timeline. Upgrades add the event table inside the existing `logs/call_logs.db` while staying readable if rolled back to `v1.4.1` / `v1.4.2`. See [Observatory FAQ](docs/en/faq.md#session-observatory).

### Fixed

- **Proactive OneBot quoted media & bounded remote downloads**: Proactive group replies now restore first-level quoted images prepared in AstrBot's temp directory under the current turn's image permissions, budget, and logs; fixed missing audio/video when only the URL field holds a download link and incorrect deduplication of same-type attachments; bounded direct downloads with redirect/non-public target checks and immediate temporary-file cleanup on completion or cancellation.
- **Linux workspace snapshot cleanup**: Restricted read-only retry `chmod` handling during bridge-workspace pruning to Windows so POSIX directory permissions are never altered unexpectedly.
- **Observatory auto-refresh** — Fixed a jump to the top of Calls and Processes during refresh. The page preserves scroll position and keyboard focus when the focused call row or warm session toggle remains on the page.

### Documentation

- Updated bilingual Quick Start, Configuration, Setup Examples, Architecture, and FAQ guides for Linux Desktop, single-container Docker deployment, OneBot v11, and AGY Observatory, with explicit verified vs. untested environment boundaries.

## [1.4.2] - 2026-12-24

### Fixed

- **Automatic cold-replay trimming**: Fixed long conversations repeatedly hitting `prompt_too_large` after a restart or warm-session eviction. Once main-chat provenance and round boundaries are verified, the plugin trims only complete older rounds when a cold replay exceeds the hard write limits — preserving system instructions, the current request, and follow-ups. AstrBot's stored history stays untouched, and subsequent messages can continue reusing the warm session.
- **Accurate message and image counts**: Fixed sent message and image counts after trimming or rejection so they reflect what was actually written (`0` for both when a write is blocked).

### Improved

- **Detailed Input size diagnostics**: Call log details now show original vs. retained byte sizes, section breakdowns (system, history, current turn, and omission note), and omitted round counts — plus the original NDJSON size when JSON escaping caused the overflow. See [long chats](docs/en/usage.md#long-chat) and [oversized-input recovery](docs/en/faq.md#input-limit).

## [1.4.1] - 2026-12-21

### Added

- The local viewer labels group, chat fallback and quote captions. Search for a full 12-character event reference to find calls triggered by the same message.
- Processes & timing shows elapsed time from the start of the message event to provider entry and the wake flag at the start of group captioning. Blocked calls omit the reference, wake flag and event timing.

### Documentation

- Added [examples for tracing captions and chat calls](docs/en/faq.md#caption-calls). No AstrBot Core patch is required. Captioning, steering and queue behavior stay unchanged.

## [1.4.0] - 2026-12-19

### Documentation

- 2026-12-15 • Added [setup examples](docs/en/usage.md) and an [FAQ](docs/en/faq.md) covering policy bindings, verification and session tuning on a shared bot. The guides include standby presets and chat debounce examples.

### Added

- Call logs flag agy checkpoints and show when the first result arrived, each step's state and its CLI-reported duration.
- Added separate Permissions, Processes and Scheduling pages with independent saves and a guide in the regular plugin settings.
- Added optional fixed chat debounce with per-configuration overrides. It defaults to off. Call logs show wait time and exclude cancellations during the wait from cold starts.
- The new `disable_auto_update` setting defaults to `true` for agy processes started by the plugin. This helps prevent the updater from briefly taking focus on Windows cold starts. Turn it off to inherit the host environment. Update the CLI manually if you only use it through the plugin.
- Added Processes with three editable presets, startup selections, provider exclusions and on-demand replenishment. Standby is off by default. The default `prewarm_idle_ttl_seconds` of `0` disables idle eviction. Expiry alone never triggers a refill.
- Added separate counts and filters for prewarmed calls and a short text chat memory sample in Processes.

### Changed

- Allow short, complete pre-tool messages that pass path checks in media turns and warm sessions with previous media. Keep full-response sanitization and respect AstrBot streaming and reply moderation settings.
- Schedule a replacement immediately after validating a standby claim. Call details now show warm session decisions, standby sources and misses, queue waits, first tool event and first text.
- Increased the default warm session idle timeout from 30 minutes to 2 hours. Upgrades preserve existing values. Set either timeout to `0` to disable its idle timer independently.

### Fixed

- Restore missing file, audio and video attachments for AstrBot’s built-in proactive group replies. The triggering message must include or explicitly quote the attachment. See the [FAQ](docs/en/faq.md#proactive-attachments).
- Retain verified original attachments and progress delivery when the same sender adds a follow-up. Log explicit aborts during debounce correctly and use the global delay if profile lookup fails.
- Apply the same Bridge filters during prewarming and live requests. Release old standby slots across providers before starting new combinations.
- Allow disabling standby with malformed legacy entries. Detect scheduling file conflicts and require confirmation to back up and replace damaged settings.
- Guard against silent loss of the end of long prompts. Warn at 150,000 UTF-8 bytes and reject bodies over 180,000 bytes or NDJSON over 184,000 bytes. Call details show each write. See [long chats](docs/en/usage.md#long-chat) and [recovery](docs/en/faq.md#input-limit).
- Prevent temporary instructions on AstrBot follow-ups from causing an unnecessary history reload on the next turn.
- Preserve AstrBot cancellation while replacing a warm process. If a follow-up cancels the request during shutdown, the cancelled request no longer claims a standby or sends its prompt to the CLI.
- Prevent repeated summaries of short conversations after multi-step tool calls. AstrBot estimates context length from current messages. Token usage and call logs stay unchanged.
- Preserve verified chat identity on AstrBot steering restarts and recheck the Bridge sender. Ask the model to request a resend when only an image marker arrives.
- Replenish a claimed standby process after request cancellation. Manual resets and idle expiry still skip replenishment.
- Avoid mistaking numbers in workspace validation paths for HTTP errors in call logs.

### Roadmap
- Optimize subprocess overhead for high-frequency stateless image captioning (`provider_ltm_settings.image_caption_provider_id`), such as per-model concurrency limits, optional lightweight stateless reuse, or small-sticker throttling.
- Convert QQ forwarded animated GIFs into 3×3 keyframe montages or short MP4 clips for multi-frame comprehension.

---

## [1.3.0] - 2026-12-14

### Added

- [Session permissions](docs/en/configuration.md#session-permissions) support AstrBot configuration IDs, a fallback, three templates and draft previews. Administrators can restrict URL reads, native MCP, Bridge and multimodal inputs.
- **Native search restriction** — Search denial combines an internal tool allowlist, a deny hook and pre-send checks. New models require no allowlist update. A different or unknown CLI version only triggers a log warning. Failed runtime checks still block the turn. See [Windows requirements](docs/en/configuration.md#session-permissions).
- **Call logs** — Filter requests blocked before sending, including skipped group image captions. New records show the policy, configured tools and image counts by source. Blocked requests are excluded from success rates, warm and cold start metrics, and average latency. Older records retain their original data.

### Fixed

- After a Bridge tool sends a reply directly, a CLI error or empty result no longer triggers a retry or a fallback provider.
- Native MCP previews and requests both exclude missing or ambiguous servers. Administrators can change tool origins in one draft and see which tools a copy will skip.
- The editor detects damaged policy files at runtime and can recover from a matching backup. A failed search guard blocks the affected turn. A later request can use a fresh, verified workspace.
- Fixed unintended changes to links and historical text, inflated forwarded-image counts, and fallback calls after an explicit Bridge refusal with no bound policy and an empty reply.

### Removed

- **Breaking change** — Removed custom agy Agent selection via `cli_runtime.agent` and `custom_extra_body.agent`. Review model and AstrBot tool permissions before upgrading if the previous Agent restricted tools. Agent files and AstrBot personas remain intact. See the [upgrade notes](docs/en/configuration.md).

---

## [1.2.0] - 2026-12-12

### Added

- **Native Multimodal Attachment Reading (Video / Audio / File)**:
  - **Dedicated collapsible configuration group**: Added `multimodal_attachments` (7th group) to `_conf_schema.json` with 10 controls (per-kind toggles, size caps, audio/video duration limits, a 30-extension default file allowlist, and `max_attachments_per_turn`), enabled by default with conservative caps; all attachment settings are excluded from `compute_config_sig()` so in-memory updates never invalidate warm processes.
  - **Provenance-bound authorization & defense-in-depth validation**: Added `attachment_sources.py`, `attachments.py`, `attachment_notices.py`, and `attachment_history.py`. Only local `temp` files produced by actual current-turn message/quoted components or explicit `audio_urls` are authorized (plain text and RAG notices never grant file access). Enforces component-by-component symlink/junction and UNC guards, native container magic/text sampling, WAV container integrity validation independent of duration limits, and pure-Python container duration probing (with optional 5-second `ffprobe` fallback and lenient pass-through when duration is unknown).
  - **Disposable per-turn staging & live lease protection**: Valid attachments stream in 64 KiB chunks into `<session_media_dir>/turn_<token>/att_<n>_<digest><ext>`, inheriting per-session read permissions. Shielded cleanup awaits open handles and probe subprocess exits before deleting copies across success, error, timeout, retry, stream close, and repeated cancellation, while pool-level live directory leases protect active turn folders from concurrent image-cache pruning.
  - **Safe historical degradation & full host compatibility**: Historical replays and disabled/oversized/unsupported/uncached attachments strip host paths into clear placeholders without disturbing Fingerprint View warm hits. Includes a bounded in-memory message-observation index for exact boundary recovery across structured and collapsed histories, and supports AstrBot `4.24.0 – 4.30+` including direct `audio_urls`.
- **Collapsible WebUI Configuration Groups & Legacy Auto-Migration**:
  - Reorganized all plugin settings in `_conf_schema.json` into 7 collapsible object groups (`cli_runtime` expanded by default; 6 specialized groups collapsed by default) for cleaner WebUI navigation.
  - Atomically migrates legacy flat on-disk config files during plugin load before `AstrBotConfig` prunes unknown top-level keys, while `PluginRuntimeConfig.from_mapping()` accepts both grouped and flat mappings transparently.

### Changed & Hardened

- **Unified output delivery contract (streaming, mid-turn buffering, and terminal delivery)**: Unified `turn_stream.py` and `runner.py` delivery semantics whenever a turn or warm session touches images or attachments. When a stream emits opening text deltas and switches to buffering mid-turn (e.g., after a bridged tool returns an image), the terminal phase computes and emits the unsent sanitized catch-up `is_chunk=True` suffix before yielding the complete `is_chunk=False` response, ensuring AstrBot's `present_turn` delivers complete, zero-leak answers exactly once across all event orderings. Non-streaming post-progress chunks are joined before sanitization, and CLI failure replies are uniformly sanitized at provider delivery boundaries.
- **Structured layered media path sanitizer (`agy_provider/media_sanitizer.py`)**: Extracted media path sanitization out of `protocol.py` into a dedicated 4-layer forward pipeline (valid JSON double-quoted string literal decode/sanitize/re-encode → Markdown link boundary protection/stripping → known `media_sessions` root matching → privacy-first unquoted bare-text fallback), covering image and `turn_*/att_*` paths, relative paths, and special directory characters under a clear structured-fidelity / unquoted-privacy precedence contract.
- **MCP Bridge `4.29.4` compatibility & secret isolation**:
  - Supported AstrBot `4.29.4` `_PermissionGuardedTool` without `resource_ref`, 2-argument `_check_tool_permission`, and `sp.global_get` group policy checks; redacted sender IDs from permission-denial messages returned to `agy`.
  - Added `mcp_servers/native_stdio_launcher.py` so env-bearing local stdio MCP servers read their `env` secrets from the original config at launch rather than persisting secrets such as `SERPAPI_API_KEYS` into `workspace_bridges` snapshots, with automatic legacy snapshot retirement on startup.

### Verification

- Offline automated suite: `900 passed` (`pytest`, excluding `live_agy`) + real AstrBot `4.30.3` host-compat suite: `41 passed` (`unittest`, covering the attachment host matrix, grouped config migration, and real `present_turn` streaming delivery) + `ruff check` / `ruff format --check` / Python 3.12 `compileall` all green; end-to-end verified on live `agy 1.5.29` + AstrBot `4.30.3` + QQ group chat (video/text/audio native reading, consecutive warm hits, unsupported-file degradation, historical cold replay, and zero `turn_*` remnants).

---

## [1.1.0] - 2026-12-10

### Added

- **General AstrBot Host Tools MCP Bridge (V2, opt-in)**:
  - **Separate private/group switches and allowlists**: Added `bridge_enabled`, `enabled_bridge_tools`, `bridge_allow_group_chat` (with inline cross-speaker warm-reuse risk guidance in the config UI), `enabled_group_bridge_tools`, and `bridge_tool_timeout_seconds` (`5..300` s); supports per-model `custom_extra_body.enabled_bridge_tools` / `enabled_group_bridge_tools` overrides (`[]` clears), with global switches retaining veto power; stateless calls disable only the bridge while preserving native MCP routing.
  - **Non-invasive content-addressed snapshot workspaces**: Stages `astrbot_bridge` and matching workspace plugin MCP configs under `<plugin_data_dir>/workspace_bridges/wb_<hash>/` without mutating the user's primary `.agents/` directory, guarded by weak-reference leases against concurrent pruning.
  - **Loopback auth service & pure-stdlib `stdio` adapter**: Listens strictly on `127.0.0.1:0` with `Host` validation, one-shot `bootstrap_token` handshake for `process_token`, permanent one-way `tainted` latch, pre-terminal `close_turn()` revocation, and warm-process preservation across streaming `aclose()`; unwraps only known `_PermissionGuardedTool` wrappers, hard-blocks external `MCPTool`, `HandoffTool`, background tasks, `ViewResult`, and unknown proxies; supports text/JSON/`structuredContent`/`isError`, session image caching, multi-yield direct sends, response-safety interception, and outer-`finally` `event.result` restoration.
  - **Same-group warm reuse & read-only group ceiling**: Group members share one warm process PID across normal turns; every `tools/call` evaluates the host's three-tier policy (resource key → legacy `tool_permissions` → `_default_permission`) to block host `admin` tools for all group members, then enforces real-speaker host permissions using the original `event`; compatible with AstrBot `4.24–4.30+`.
  - **Admin commands**: Added `/agy tools` showing separate private/group catalogs, group toggle status, `[HIGH-RISK]` hints, and block reasons; extended `/agy status` with `bridge:`, `group_bridge:`, and per-model overrides. See [Configuration](docs/en/configuration.md) and [Permissions and trust](docs/en/architecture.md).
- **Local Call Logs Viewer & Lightweight Admin Observability**:
  - **Master switch & fine-grained sub-toggles**: Added 9 `call_log_*` plugin configuration keys (`call_log_enabled` defaults to `false`, creating no database, binding no port, and adding zero hot-path overhead when disabled; sub-toggles independently control recording of `stdin` prompts, final responses/progress segments, tool/MCP traces & `stderr`, `thinking` text, and raw `contexts` snapshots). Changing any `call_log_*` setting never invalidates warm processes (`compute_config_sig()` excludes them).
  - **SQLite WAL persistence & automatic retention pruning**: Records every CLI turn (success, timeout, aborted, error, `cold_reason`, TTFT, and token usage) via a non-blocking bounded async queue into `<plugin_data_dir>/logs/call_logs.db`, automatically pruning old records by `call_log_max_records` (default `2000`) and `call_log_retention_days` (default `14`), and releasing DB handles and TCP ports cleanly on hot reload or unload.
  - **`127.0.0.1` read-only OpenRouter-style Web UI**: Zero-dependency single-page viewer (default `http://127.0.0.1:18765/`) hardcoded to loopback `127.0.0.1` with `GET`/`HEAD`-only APIs, anti-DNS-rebinding `Host` checks, and security headers; supports ZH/EN bilingual switching (browser auto-detection with `localStorage` persistence) and dark/light themes, and includes a summary strip, configurable auto-refresh (`3s`/`5s`/`10s`/pause), read-only runtime pool & circuit-breaker status, filtering/search, and a detail drawer.
  - **`/agy status` & startup URL output**: Displays the `call_log:` status line (`disabled` or `http://127.0.0.1:<port>/ (enabled)`) and logs the viewer URL on startup.

### Fixed

- **Canonicalized proactive reply `session_id` to `event.unified_msg_origin`**: Prevents AstrBot's built-in proactive reply (which passes bare `event.session_id`) and `@`-mention replies (which pass `event.unified_msg_origin`) from splitting one group into two warm pool slots and causing repeated `prefix_mismatch` cold starts (leaving stateless calls untouched).
- **Returned MCP `instructions` on `initialize`**: Eliminates speculative `read_file` errors for `astrbot_bridge/instructions.md` on cold start.
- **Telemetry & logging compliance**: Preserved attempt-1 token usage across empty-reply retries and removed stdlib `logging` fallback in `call_log_service` to comply with AstrBot's plugin logger rule.

### Verification

- Offline automated suite: `267 passed` (`pytest`, excluding `live_agy`) + real AstrBot `4.30.3` host-compat suite: `15 passed` (`unittest`) + `ruff check` / `ruff format --check` / Python 3.12 `compileall` all green; end-to-end verified on live `agy` + AstrBot `4.30.3` + QQ group chat (`get_group_message_history`, `/agy tools`, and unified warm PID across `@` and proactive replies).

---

## [1.0.1] - 2026-12-05

### Added
- **Per-model MCP allowlist override & no-MCP fast workspace**: Support `custom_extra_body.enabled_mcp_servers` overrides per model (e.g. `[]` for a dedicated group image-captioning `agy` model). When the effective allowlist is empty and the primary workspace configures MCP servers, the pool still validates the primary workspace and denies `mcp(*)` while launching `agy` in a clean no-MCP workspace (`workspace_nomcp`) so workspace MCP subprocesses are skipped on cold start; `/agy status` surfaces per-model overrides.
- **Marketplace metadata**: Added `category: provider_adapter` and `support_platforms` (`qq_official`, `qq_official_webhook`) to `metadata.yaml`.

### Fixed
- **Hardened internal media path sanitization**:
  - Anchored bare-path sanitization backward from `media_sessions/(e_|s_)...` so preceding slash commands and prose (e.g. `/agy status ...`) are never swallowed, while handling Windows/POSIX paths with spaces and backtick wrappers.
  - Restricted Markdown link label matching to same-level brackets `!?\[([^\[\]\r\n]*)\]` so nested `[Image: ... [img_...](file:///...) ...]` captions keep their outer brackets intact.
  - Preserved CJK-adjacent bare HTTP(S) URLs (e.g. `原图见https://...`) containing `media_sessions` without truncation.
- **Marketplace logging compliance**: Removed Python stdlib `logging` from standalone `stdio` MCP servers (`google_lens_server.py`, `memewiki_server.py`) to comply with AstrBot marketplace rules while keeping `stdout` strictly clean for JSON-RPC.
- **Documentation & rollback guidance**: Clarified across `_conf_schema.json`, `mcp_servers/README.md`, and bilingual configuration docs that globally disabling all MCP servers also requires clearing non-empty per-model overrides (and that `/agy reset` only recycles warm processes); added acknowledgements and Windows/QQBot scope & upstream 15-minute `agy` auto-updater notes to `README`.

### Verification
- Offline automated suite: `123 passed` (`pytest`) + real AstrBot 4.30.3 host-compat suite: `8 passed` + `ruff check` / `ruff format --check` / Python 3.12 `compileall` all green.

---

## [1.0.0] - 2026-12-04

First complete V1 milestone covering the V1-A native Chat Provider & security hardening, V1-B local `stdio` MCP servers, full AstrBot `4.24.0 – 4.30+` compatibility, and real-world group-chat verification.

### Added

- **Native AstrBot Chat Provider**: Registers `agy_cli_chat_completion` implementing `text_chat()`, `text_chat_stream()`, `get_models()`, `test()`, `terminate()`, and hot configuration reload.
- **Warm Process Pool & Dual-View Context Sync**: Caches `agy` subprocesses by `(provider_id, session_id)` with LRU eviction, idle TTL reaping, turn-cap recycling, concurrency semaphore, and per-session serialization, keeping warm hits stable alongside LivingMemory, RAG, and dynamic timestamps.
- **Smart `--effort` Resolution**: Supports global default, model-name suffix detection, per-model `custom_extra_body` overrides, and automatic fallback retry when a model does not support `--effort`.
- **Multimodal Vision & Lossless Long Screenshots**:
  - Magic-byte verification, PNG chunk allowlisting, JPEG metadata stripping, and automatic EXIF Orientation transposition for portrait phone JPEGs.
  - Per-session isolated media directories (`media_sessions/s_<hash>/`) with file-count and MiB eviction.
  - QQ forwarded-message image/GIF extraction (cap 8 per turn, HTML entity unescaping, `fileid` dedup, per-image error isolation, skipped automatically on text-only providers).
  - Safe uncompressed static original-image restoration from AstrBot 4.30+'s `temp` directory (fixing blurred 1280px-capped tall screenshots) while keeping 3×3 animation montages and stripping unreachable host paths.
- **Immediate Pre-Tool Progress Messages**: Pushes pre-tool lead-in text immediately in non-streaming mode (max 2/turn, honors host `reply_with_quote`, auto-deduplicates final reply, short bounded send timeout), automatically yielding when streaming or AstrBot reply content safety is enabled.
- **Local `stdio` MCP Servers (V1-B)**: Bundles zero-extra-dependency `google_lens_server.py` (SerpAPI reverse image search with multi-key rotation, auto-compression to `<= 500 KB`, and session-dir locking) and `memewiki_server.py` (short-lived read-only SQLite + `cnmeme.wiki` API fallback).
- **Admin Commands**: Adds `/agy status` and `/agy reset [all|cb]` (AstrBot Admin only).

### Security & Reliability Hardening

- **Isolated Workspace & Least-Privilege `--settings`**: Rejects dirty workspaces and symlinks/junctions, explicitly denies shell commands and file writes, discovers MCP servers across 3 sources with default-deny allowlisting, audits broad global allow rules, and cleans up ephemeral stateless settings & media across success, error, and mid-setup cancellation.
- **Download SSRF Protection**: Direct fetches enforce IP checks via `_SafeResolver`; explicit proxies allow fallback on local DNS failure/pollution (`0.0.0.0`) while cloud metadata endpoints stay hard-blocked.
- **Lifecycle & Concurrency Safety**: Irreversible shutdown serialized with reset, task-scoped `ContextVar` event isolation for same-group concurrency, bounded `stdin.drain()` and progress send timeouts, contiguous-index guard against gapped multi-image history mismatches, `parts[0]` spoofing protection, and in-memory Windows UNC/device path pre-rejection.
- **AstrBot 4.30.3 Compatibility**: Fallback checkpoint detection without `is_checkpoint_message`, `dump_messages` compatibility, and nested plugin package import support.

### Verification

- Offline automated suite: `116 passed` (`pytest`) + real AstrBot 4.30.3 host-compat suite: `8 passed` + `ruff check` / `ruff format --check` / Python 3.12 `compileall` all green.
