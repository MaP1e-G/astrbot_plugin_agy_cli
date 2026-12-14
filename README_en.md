<p align="center">
  <a href="README.md">中文</a> · <strong>English</strong>
</p>

<h1 align="center">Antigravity CLI Provider for AstrBot</h1>

<p align="center">
  Native AstrBot Chat Provider bridging the official <code>agy</code> CLI headless <code>stream-json</code> protocol
</p>

<p align="center">
  <a href="docs/en/getting-started.md"><strong>Quick Start</strong></a> ·
  <a href="docs/en/configuration.md"><strong>Configuration</strong></a> ·
  <a href="docs/en/commands.md"><strong>Commands</strong></a> ·
  <a href="docs/en/architecture.md"><strong>Architecture</strong></a> ·
  <a href="CHANGELOG_en.md"><strong>Changelog</strong></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776ab?style=flat-square" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/AstrBot-4.24.0%20~%204.30%2B-52675c?style=flat-square" alt="AstrBot 4.24.0 to 4.30+">
  <img src="https://img.shields.io/badge/Platform-Windows%20Only-0078d4?style=flat-square" alt="Windows Only">
  <img src="https://img.shields.io/badge/Adapter-QQBot%20Only-12b7f5?style=flat-square" alt="QQBot Only">
  <img src="https://img.shields.io/badge/Dependencies-Zero%20Extra-2e7d32?style=flat-square" alt="Zero Extra Dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-52675c?style=flat-square" alt="MIT License"></a>
</p>

## Native `agy` CLI Integration for AstrBot

`astrbot_plugin_agy_cli` bridges the official Antigravity CLI (`agy`) headless `stream-json` protocol into a native AstrBot Chat Provider (`agy_cli_chat_completion`). It reuses your locally authenticated `agy` session directly with zero reverse proxies and zero extra third-party runtime dependencies, supporting AstrBot `4.24.0` through `4.30+` (verified on AstrBot `4.30.3`).

> **Current release: v1.2.0**<br>
> Ships with warm-process incremental turns, per-session media isolation, QQ forwarded-image & lossless long-image restoration, native disposable reading for direct/quoted video, audio, and PDF/text attachments, collapsible WebUI settings with automatic legacy migration, pre-tool progress push, a local bilingual Call Logs Viewer, opt-in private & group MCP Bridge for AstrBot host tools, defense-in-depth sandboxing, and hot-attachable local `stdio` MCP servers.<br>
> **Support scope**: Currently **QQBot-only** (official QQ Bot adapter) and **Windows-only** (not tested on Linux).<br>
> [Quick Start](docs/en/getting-started.md) · [Changelog](CHANGELOG_en.md) · [MCP Servers Guide](mcp_servers/README.md)

## Highlights

- **Warm-process incremental chat** — Pools long-lived `agy` subprocesses keyed by `(provider_id, session_id)` with LRU eviction, idle TTL reaping, and turn-cap recycling. A dual-view context sync ("Render View" vs. "Fingerprint View") keeps warm hits reliable even alongside LivingMemory, RAG injections, and dynamic timestamps.
- **Multimodal vision & lossless long screenshots** — Validates magic bytes, strips PNG/JPEG metadata, auto-rotates phone portrait JPEGs via EXIF orientation, and isolates cached images per session. Automatically extracts images/GIFs from QQ forwarded message bundles (up to 8 per turn with `fileid` dedup) and safely restores uncompressed static originals from AstrBot 4.30+'s `temp` directory so tall screenshots stay sharp.
- **Native multimodal attachments (Video / Audio / File)** — Safely stages direct and quoted video, audio/voice, and PDF/plain-text attachments via a dedicated 7th collapsible config group (10 controls for toggles, size/duration caps, and extension allowlists). Authorizes only real current-turn components and explicit `audio_urls`, streams copies in 64 KiB chunks into disposable per-turn folders deleted immediately on exit, degrades historical replays and unsupported files into clear placeholders, and preserves warm-session hits with structured path sanitization.
- **Immediate pre-tool progress messages** — In non-streaming mode, when the model outputs a short lead-in before invoking search, image-reading, or MCP tools (e.g. "Let me check that first"), the plugin pushes it immediately with message quoting via a task-local `ContextVar`, deduplicates it from the final reply, guards the send with a short timeout, and automatically yields when AstrBot reply content safety is enabled.
- **Defense-in-depth security** — Enforces an isolated clean workspace (dirty-root rejection & symlink/junction guard), per-session media directories, explicit `--settings` deny rules for shell commands and file writes, 3-source MCP discovery with default-deny allowlisting, and SSRF protection with private-network blocking on media downloads.
- **Hot-attachable local MCP servers** — Includes two zero-extra-dependency local `stdio` MCP servers ([Google Lens](mcp_servers/README.md) and [MemeWiki](mcp_servers/README.md)), toggleable at runtime through `enabled_mcp_servers`.

## AstrBot tools in private and group chats

With `bridge_enabled` on, stateful private chats use `enabled_bridge_tools`. For group chats, also enable `bridge_allow_group_chat` and set `enabled_group_bridge_tools`. Both lists default to empty. Members of a group reuse one warm process. The bridge checks each call with the active speaker’s permissions and blocks host `admin` tools for everyone in the group. Before adding a tool, confirm it reads only information shared by that group. Administrators can inspect both lists and blocked reasons with `/agy tools`. [Configuration](docs/en/configuration.md) · [Permissions and trust](docs/en/architecture.md)

## Session permissions (in development)

Open **Extensions → AGY CLI** to bind a policy to an AstrBot configuration and preview group and private chats. Unbound configurations and unidentified calls use the fallback. Text and image templates deny native search. Search denial currently supports Windows and accepts new models. **CLI version changes only trigger a warning. Failed runtime checks still pause chat.** See [configuration and recovery](docs/en/configuration.md#session-permissions).

## Quick start

1. **Prepare `agy` CLI**: Ensure the official `agy` CLI is installed and signed in on the host (`agy --version` and `agy models` succeed in your terminal).
2. **Install the plugin**: Place this repository under AstrBot's `data/plugins/astrbot_plugin_agy_cli` (or mount it via `mklink /J` on Windows), then restart or reload plugins in AstrBot WebUI.
3. **Add the Chat Provider**: In AstrBot WebUI go to **Model Providers → Chat Completion → Add Provider**, select **`agy_cli_chat_completion`** (Antigravity CLI), fetch or enter a model slug (effort suffixes like `-high` are parsed automatically), save, and enable it.
4. **Verify**: Send a few chat turns, or run `/agy status` as an admin to inspect managed providers, warm processes, circuit breaker state, and the MCP allowlist.

See [Quick Start](docs/en/getting-started.md) for full setup, effort-tier overrides, and MCP integration instructions.

## Scope & Known Limitations

- **Supported environment**: Currently **QQBot-only** (official QQ Bot adapter) and **Windows-only**; not tested on Linux or other messaging platforms.
- **Disable streaming recommended**: Keep AstrBot streaming (`streaming_response`) turned off so immediate pre-tool progress messages stay active (turns involving images or attachments automatically buffer and sanitize full replies even when streaming is enabled).
- **Occasional console window flash on Windows cold starts (upstream `agy` behavior)**: The plugin hides console windows for its own `agy`, `taskkill`, and `pythonw.exe` MCP subprocesses, but `agy.exe` runs a built-in background auto-updater check every 15 minutes (`auto_updater`). On a cold start after ≥15 minutes, that upstream updater spawns a detached child that briefly flashes a console window (no official disable toggle exists yet). See [Known Limitations and Troubleshooting](docs/en/getting-started.md#6-known-limitations-and-troubleshooting).

## Documentation

[Quick Start](docs/en/getting-started.md) · [Configuration](docs/en/configuration.md) · [Commands](docs/en/commands.md) · [Architecture](docs/en/architecture.md) · [MCP Servers Guide](mcp_servers/README.md) · [Changelog](CHANGELOG_en.md)

## Acknowledgements

- **[tencent-connect/dsh-qqbot](https://github.com/tencent-connect/dsh-qqbot)** — Thanks for the architectural inspiration and reference around QQBot integration.
- **GPT & Gemini** — Thanks to OpenAI GPT and Google Gemini for their assistance throughout architecture design, implementation, debugging, and code review.

---

License: [MIT License](LICENSE)
