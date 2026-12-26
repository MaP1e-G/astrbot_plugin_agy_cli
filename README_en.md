<p align="center">
  <a href="README.md">中文</a> · <strong>English</strong>
</p>

<h1 align="center">Antigravity CLI Provider for AstrBot</h1>

<p align="center">
  Native AstrBot Chat Provider bridging the official <code>agy</code> CLI headless <code>stream-json</code> protocol
</p>

<p align="center">
  <a href="docs/en/getting-started.md"><strong>Quick Start</strong></a> ·
  <a href="docs/en/usage.md"><strong>Setup examples</strong></a> ·
  <a href="docs/en/faq.md"><strong>FAQ</strong></a> ·
  <a href="docs/en/configuration.md"><strong>Configuration</strong></a> ·
  <a href="docs/en/commands.md"><strong>Commands</strong></a> ·
  <a href="docs/en/architecture.md"><strong>Architecture</strong></a> ·
  <a href="CHANGELOG_en.md"><strong>Changelog</strong></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776ab?style=flat-square" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/AstrBot-4.24.0%20~%204.30%2B-52675c?style=flat-square" alt="AstrBot 4.24.0 to 4.30+">
  <img src="https://img.shields.io/badge/Platform-Windows%20%2B%20Linux-0078d4?style=flat-square" alt="Windows + Linux">
  <img src="https://img.shields.io/badge/Adapter-QQBot%20%2B%20OneBot%20v11-12b7f5?style=flat-square" alt="QQBot + OneBot v11">
  <img src="https://img.shields.io/badge/Dependencies-Zero%20Extra-2e7d32?style=flat-square" alt="Zero Extra Dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-52675c?style=flat-square" alt="MIT License"></a>
</p>

## Native `agy` CLI Integration for AstrBot

`astrbot_plugin_agy_cli` bridges the official Antigravity CLI (`agy`) headless `stream-json` protocol into a native AstrBot Chat Provider (`agy_cli_chat_completion`). It reuses your locally authenticated `agy` session directly with zero reverse proxies and zero extra third-party runtime dependencies, supporting AstrBot `4.24.0` through `4.30+` (verified on AstrBot Desktop `4.30.3`, `4.30.5`, and Docker).

> **Current release v1.5.0**<br>
> - **Native Linux & Docker single-container deployment**: Verified on [Arch Linux Desktop](docs/en/getting-started.md#linux) (official QQ Bot) and in [Docker](docs/en/getting-started.md#docker) (sign-in persistence across recreation, vision, warm sessions, policy changes, Bridge, and search restrictions), backed by isolated Linux process-group cleanup and native ELF search-denial checks.<br>
> - **OneBot v11 & proactive quoted media**: Declares `aiocqhttp` support (group chats, quoted images, files, and voice verified with LLBot on Windows), restores first-level quoted images in proactive group replies, and bounds direct remote audio/video downloads.<br>
> - **AGY Observatory & long-chat protection** — Trace warm session retirements in the read-only Observatory (**Calls** / **Processes** / **Sessions**). Calls and Processes preserve scroll position and focus on refresh. The [automatic cold-replay trimming](docs/en/usage.md#long-chat) introduced in `v1.4.2` reduces the risk of long conversations repeatedly exceeding the input limit after a restart.<br>
> **Upgrade notes**: Standby prewarming, chat debounce, and AGY Observatory are off by default. New installs keep idle warm sessions for 2 hours (upgrades preserve your saved timeout). Background CLI auto-updates stay disabled by default — run `agy update` manually from time to time.<br>
> [Quick Start](docs/en/getting-started.md) · [Changelog](CHANGELOG_en.md) · [MCP Servers Guide](mcp_servers/README.md)

## Where to start

| What you want to do | Start here |
| --- | --- |
| Install the plugin and run your first chat | [Quick start](docs/en/getting-started.md) |
| Keep public groups text-only, allow images in a friends group, and use a fallback for private chats | [Map, bind, and preview policies](docs/en/usage.md#bind) |
| Allow both vision and search, or expose only specific tools | [Choose and customize a template](docs/en/usage.md#choose) |
| Reduce cold-start latency or limit memory usage | [Tune warm sessions](docs/en/usage.md#warm) |
| Find out why a conversation switched processes | [Trace warm session retirements in AGY Observatory](docs/en/faq.md#session-observatory) |
| Trace multiple calls from one image message and see where the time went | [Match captions to chat calls by event reference](docs/en/faq.md#caption-calls) |
| Fix a missing dashboard page, blocked chats after disabling search, or unreadable logs | [Troubleshooting and FAQ](docs/en/faq.md) |

**AGY Observatory** is off by default. Review the content recording options under **Local Call Logs & Viewer** in the plugin settings before enabling it. Open the [local viewer](http://127.0.0.1:18765/) on the computer running AstrBot. Use **Calls** for latency and token usage, **Processes** for a snapshot of warm sessions and standby capacity, and **Sessions** to see when and why a warm session ended. All three tabs share one read-only service.

## Highlights

- **Warm-process incremental chat** — Pools long-lived `agy` subprocesses keyed by `(provider_id, session_id)` with LRU eviction, idle TTL reaping, and turn-cap recycling. A dual-view context sync ("Render View" vs. "Fingerprint View") keeps warm hits reliable even alongside LivingMemory, RAG injections, and dynamic timestamps.
- **Multimodal vision & lossless long screenshots** — Validates magic bytes, strips PNG/JPEG metadata, auto-rotates phone portrait JPEGs via EXIF orientation, and isolates cached images per session. Automatically extracts images/GIFs from QQ forwarded message bundles (up to 8 per turn with `fileid` dedup) and safely restores uncompressed static originals from AstrBot 4.30+'s `temp` directory so tall screenshots stay sharp.
- **Native multimodal attachments (Video / Audio / File)** — Safely stages direct and quoted video, audio/voice, and PDF/plain-text attachments with settings for attachment types, size and duration limits, and allowed file extensions. Authorizes only real current-turn components and explicit `audio_urls`, streams copies in 64 KiB chunks into disposable per-turn folders deleted immediately on exit, degrades historical replays and unsupported files into clear placeholders, and preserves warm-session hits with structured path sanitization.
- **Pre-tool progress messages** — With streaming and reply moderation off, sends the model's lead-in text before tool calls complete and deduplicates it from the final reply; on media turns, only complete short sentences that pass path checks are pushed early.
- **Defense-in-depth security** — Enforces an isolated clean workspace (dirty-root rejection & symlink/junction guard), per-session media directories, explicit `--settings` deny rules for shell commands and file writes, 3-source MCP discovery with default-deny allowlisting, and link-local/multicast filtering on media downloads while keeping loopback and private networks reachable for local image services.
- **Hot-attachable local MCP servers** — Includes two zero-extra-dependency local `stdio` MCP servers ([Google Lens](mcp_servers/README.md) and [MemeWiki](mcp_servers/README.md)), toggleable at runtime through `enabled_mcp_servers`.

## AstrBot tools in private and group chats

To let `agy` sessions invoke tools registered in AstrBot, enable the Bridge (both allowlists default to empty):

- **Private chats**: Turn on `bridge_enabled` and list the tools you want to expose in `enabled_bridge_tools` (applies to stateful private chats).
- **Group chats**: Also enable `bridge_allow_group_chat` and configure a separate `enabled_group_bridge_tools` allowlist. Group members share one warm process across turns, but every tool call is re-authorized against the active speaker's permissions, and host tools marked `admin` are always blocked in groups. Before adding any tool to the group list, confirm it only accesses data shared by that group.

Administrators can run `/agy tools` to inspect both allowlists and see why any tool is blocked. See [Configuration](docs/en/configuration.md#bridge) · [Permissions and trust](docs/en/architecture.md).

## Session permissions

Open **Extensions → AGY CLI** to create permission policies, bind them to AstrBot configuration profiles, and preview how they behave in group chats versus private chats before saving. Unbound profiles and calls whose origin cannot be identified automatically fall back to the fallback policy.

The built-in text-only and text+image templates disable native `agy` web search by default. Search denial has been tested on Windows and Arch Linux. New models need no allowlist updates. **A change in your local `agy` CLI version only logs a warning, whereas a failed runtime verification check still pauses chat to prevent bypasses.** Please read [configuration and recovery](docs/en/configuration.md#session-permissions) first.

## Quick start

1. **Prepare the `agy` CLI**. Sign in under the account and environment running AstrBot. Check that `agy --version` and `agy models` succeed. On Linux, follow the [desktop steps](docs/en/getting-started.md#linux) or the [Docker example](docs/en/getting-started.md#docker).
2. **Install the plugin**: Install the plugin ZIP through AstrBot, or copy the files into a regular `data/plugins/astrbot_plugin_agy_cli` directory. Reload the plugin and refresh the WebUI.
3. **Add the Chat Provider**: In AstrBot WebUI go to **Model Providers → Chat Completion → Add Provider**, select **`agy_cli_chat_completion`** (Antigravity CLI), fetch or enter a model slug (effort suffixes like `-high` are parsed automatically), save, and enable it.
4. **Verify**: Send a few chat turns, or run `/agy status` as an admin to inspect managed providers, warm processes, circuit breaker state, and the MCP allowlist.

See [Quick Start](docs/en/getting-started.md) for full setup, effort-tier overrides, and MCP integration instructions.

## Scope & Known Limitations

- **Platform coverage**: OneBot v11 uses AstrBot's `aiocqhttp` adapter and has been tested with LLBot on Windows for group chats and quoted media; OneBot v11 delivery on Linux and NapCat remain untested. [Docker tests](docs/en/getting-started.md#docker) verified sign-in persistence, image reading, warm sessions, policy changes, Bridge, and search restrictions across container recreation; non-root accounts, dashboard interactions, and real messaging platform delivery in Docker still need testing. See [media troubleshooting](docs/en/faq.md#onebot-media) for quoted images and voice messages.
- **Disable streaming recommended**: Keep AstrBot streaming (`streaming_response`) turned off so immediate pre-tool progress messages stay active (turns involving images or attachments automatically buffer and sanitize full replies even when streaming is enabled).
- **Windows console flashes**: Allowing `agy` CLI background auto-updates can briefly pop up a console window and steal focus during cold starts. By default, the plugin disables background auto-updates for plugin-managed `agy` processes. See [update settings and troubleshooting](docs/en/getting-started.md#6-known-limitations-and-troubleshooting).

## Documentation

[Quick Start](docs/en/getting-started.md) · [Setup examples](docs/en/usage.md) · [FAQ](docs/en/faq.md) · [Configuration](docs/en/configuration.md) · [Commands](docs/en/commands.md) · [Architecture](docs/en/architecture.md) · [MCP Servers Guide](mcp_servers/README.md) · [Changelog](CHANGELOG_en.md)

## Acknowledgements

- **[tencent-connect/dsh-qqbot](https://github.com/tencent-connect/dsh-qqbot)** — Thanks for the architectural inspiration and reference around QQBot integration.
- **GPT & Gemini** — Thanks to OpenAI GPT and Google Gemini for their assistance throughout architecture design, implementation, debugging, and code review.

---

License: [MIT License](LICENSE)
