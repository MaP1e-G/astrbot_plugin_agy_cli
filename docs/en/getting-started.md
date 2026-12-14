<p align="center">
  <a href="../getting-started.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to Home</a>
</p>

# Quick Start

This guide walks you through installing `astrbot_plugin_agy_cli`, configuring the Chat Provider in AstrBot, verifying your first turns, and optionally attaching local MCP servers.

---

## 1. Prerequisites

| Requirement | Minimum | Notes |
|---|---|---|
| **Operating System** | Windows 10 / 11 | **Windows-only for now**; not tested on Linux or macOS |
| **Messaging Platform** | QQBot (`qq_official`) | **QQBot-only for now** (official QQ Bot adapter); other platforms are untested |
| **AstrBot** | `4.24.0` – `4.30+` | Verified on AstrBot Desktop `4.30.3`; `4.30+` additionally enables lossless static original-image restoration from host `temp` |
| **Python** | `3.12+` | Reuses AstrBot's bundled Python runtime with **zero extra third-party runtime dependencies** |
| **Antigravity CLI (`agy`)** | Headless `stream-json` support | Must be installed and signed in on the host |

Verify that `agy` works from your terminal:

```powershell
agy --version
agy models
```

If `agy models` prints available models, your CLI installation and authentication are ready.

---

## 2. Install the Plugin

### Option A: Copy or Clone into AstrBot Plugins Directory

Place this repository under AstrBot's plugin directory:

```text
<ASTRBOT_DATA_DIR>/plugins/astrbot_plugin_agy_cli
```

- On **AstrBot Desktop (Windows)**, the default path is `%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli`.

### Option B — Windows directory junction for local development

> AstrBot 4.30.3 skips dashboard pages that resolve outside the plugins directory. For **Extensions → AGY CLI**, use Option A or install the ZIP archive. If you already use a junction, disable the plugin and remove the junction before installing the ZIP.

Open Command Prompt (cmd.exe) in the root of your checkout and run the following command. The junction path in the plugins directory must not already exist.

```bat
mklink /J "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli" "%CD%"
```

To unmount, disable the plugin in AstrBot WebUI first, then use Command Prompt to run `rmdir "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli"` (removes only the junction, leaving your source repo untouched).

> After installation, **reload plugins** in AstrBot WebUI (or restart AstrBot) and confirm **Antigravity CLI Provider** is enabled.

---

## 3. Configure the Chat Provider

1. In AstrBot WebUI, go to **Model Providers → Chat Completion → Add Provider**.
2. Select **`agy_cli_chat_completion`** (Antigravity CLI).
3. Configure base fields:
   - **API Key**: Leave empty (reuses your local `agy` CLI sign-in).
   - **Proxy**: Optional (e.g. `http://127.0.0.1:7897`); passed to both `agy` subprocesses and the plugin's image downloader.
   - **Timeout**: Defaults to `180` seconds; raise it if you run long multi-tool turns.
4. Add one or more chat models under this provider:
   - Click fetch models (calls `agy models`) or enter a model slug manually (e.g. `gemini-4-hydrogen-high`, `gemini-3.8-flash`).
   - Effort suffixes (`-low` / `-medium` / `-high` / `-xhigh` / `-max`) are detected automatically to prevent conflicts with global `--effort`.
   - Keep `["text", "image"]` in `modalities` if you want vision support (unsupported V1 flags like `audio` / `tool_use` are clamped automatically at runtime without mutating saved config).
5. Save and select the new `agy_cli` model in AstrBot's **Agent / Default Chat Model** settings.

---

## 4. Recommended Optional Settings

Open **Plugins → Antigravity CLI Provider → Configuration**. The WebUI organizes 41 options into 7 collapsible groups. The [Configuration Reference](configuration.md) covers all options. The following settings are commonly adjusted.

- **`executable`**: Defaults to `"auto"` (probes `PATH` and Windows `%LOCALAPPDATA%\agy\bin\agy.exe`); set an absolute path if installed elsewhere.
- **`workspace_dir`**: Leave blank to use `<plugin_data_dir>/workspace`. **Never point this at AstrBot `data/` or a project directory** — startup refuses any workspace root containing entries other than `.media_cache` and `.agents`.
- **`send_pre_tool_progress`**: Defaults to `true`. **Keeping AstrBot streaming (`streaming_response`) turned off is recommended**: non-streaming mode enables immediate pre-tool progress messages with message quoting (turns involving images or attachments automatically buffer and deliver fully sanitized answers even when streaming is enabled).
- **`enabled_mcp_servers`**: Defaults to `[]` (deny all MCP servers). To enable the bundled Google Lens or MemeWiki MCP servers, follow the [MCP Servers Guide](../../mcp_servers/README.md) to configure `.agents/mcp_config.json` and add `google_lens` / `memewiki` to this allowlist.

---

## 5. First Verification

1. **Regular chat**: Send 2 consecutive chat turns and verify the replies.
2. **Admin status check**: From an AstrBot admin account, send:

   ```text
   /agy status
   ```

   Verify managed providers, clamped `modalities`, warm process count (`warm=1` with incrementing `turns` after consecutive messages), circuit breaker state (`CLOSED`), and `enabled_mcp_servers`.
3. **Vision & long-screenshot test**: Send an image, tall screenshot, or QQ forwarded message bundle. If you ever want to reset warm processes, run `/agy reset` as an admin.

---

## 6. Known Limitations and Troubleshooting

- **Support scope**: This release is developed and verified exclusively for **Windows + QQBot**; it has not been tested on Linux or other messaging adapters.
- **Brief console window flash on Windows cold starts (after ≥15 minutes)**:
  - The plugin already applies `CREATE_NO_WINDOW` and `SW_HIDE` to `agy` and `taskkill`, and recommends `pythonw.exe` in `.agents/mcp_config.json` for local MCP servers, so regular warm turns and cold starts within 15 minutes do not open console windows.
  - However, `agy.exe` includes a built-in background auto-updater (`auto_updater`) with a 15-minute cooldown. On the first cold start after ≥15 minutes (such as `/new`, warm-pool eviction, or stateless image captioning), `agy.exe` spawns a detached background update subprocess outside the hidden console, which briefly flashes a console window and may momentarily steal focus on Windows.
  - Official `agy` CLI currently exposes no documented CLI flag, `settings.json` option, or environment variable to disable this background check. Raising `idle_ttl_seconds` reduces how often warm sessions expire and cold-start.
- **Streaming & pre-tool progress**: Keep AstrBot streaming (`streaming_response`) turned off to retain immediate pre-tool progress messages; when streaming is enabled, turns involving images or attachments still buffer automatically and deliver complete sanitized replies.

---

Next: [Configuration Reference →](configuration.md) · [Commands Reference →](commands.md)
