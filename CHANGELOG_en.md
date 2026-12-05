<p align="center">
  <a href="CHANGELOG.md">中文</a> · <strong>English</strong> · <a href="README_en.md">Back to Home</a>
</p>

# Changelog

All notable changes to `astrbot_plugin_agy_cli` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Added
- Per-model `custom_extra_body.enabled_mcp_servers` override (e.g. `[]` for a dedicated group image-captioning `agy` model). When the effective allowlist is empty and the primary workspace configures MCP servers, the pool still validates the primary workspace and denies `mcp(*)` while launching `agy` in a clean no-MCP workspace (`workspace_nomcp`) so workspace MCP subprocesses are skipped on cold start; `/agy status` displays per-model overrides.

### Fixed
- Remove Python stdlib `logging` from standalone `stdio` MCP servers (`google_lens_server.py`, `memewiki_server.py`) to comply with AstrBot marketplace logging rules while keeping `stdout` strictly clean for JSON-RPC.
- Apply `CREATE_NO_WINDOW` and hidden `STARTUPINFO` consistently across `kill_process_tree()` (`taskkill`) and `agy` subprocess launches on Windows, and recommend `pythonw.exe` in `mcp_servers/README.md` to suppress console windows from plugin and MCP subprocesses (note: upstream `agy.exe`'s 15-minute background `auto_updater` check can still flash briefly on cold start, documented in Quick Start).
- Sanitize internal `media_sessions` / `.media_cache` local paths on both outbound replies and inbound context sync, instruct stateless image captioning never to echo local paths or Markdown image links, omit `[图片]` placeholders, tighten filename boundary matching (supporting spaces in Windows usernames without swallowing CJK prose), and prevent main-chat `read_file` permission denials.
- Clarify in bilingual docs that this release currently supports QQBot and Windows only (untested on Linux), recommend turning off AstrBot streaming, and document the upstream `agy` 15-minute auto-updater console flash caveat.

### Roadmap
- **In-process AstrBot Tool → MCP Bridge (V2)**: Run a loopback-only (`127.0.0.1`) MCP Bridge with per-session token authentication inside the plugin process to expose allowlisted AstrBot `@filter.llm_tool()` tools dynamically to `agy`, with turn-scoped `AstrMessageEvent` isolation, bounded timeouts, and live tool-list updates.
- Optimize subprocess overhead for high-frequency stateless image captioning (`provider_ltm_settings.image_caption_provider_id`), such as per-model concurrency limits, optional lightweight stateless reuse, or small-sticker throttling.
- Convert QQ forwarded animated GIFs into 3×3 keyframe montages or short MP4 clips for multi-frame comprehension.
- Admin-facing CLI call log viewer and extended observability diagnostics.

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
