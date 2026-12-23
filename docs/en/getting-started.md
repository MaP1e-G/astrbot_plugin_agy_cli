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
| **Messaging platform** | Official QQ Bot or [OneBot v11](#onebot11) | Supports `qq_official`, `qq_official_webhook` and `aiocqhttp`. OneBot group chats were tested with LLBot |
| **AstrBot** | `4.24.0` – `4.30+` | Tested on AstrBot Desktop `4.30.3` and `4.30.5`. OneBot v11 group chats were tested with LLBot on `4.30.5`. Version `4.30+` supports restoring original tall static images from the host `temp` directory. |
| **Python** | `3.12+` | Reuses AstrBot's bundled Python runtime with **zero extra third-party runtime dependencies** |
| **Antigravity CLI (`agy`)** | Headless `stream-json` support | Must be installed and signed in on the host |

Verify that `agy` works from your terminal:

```powershell
agy --version
agy models
```

If `agy models` prints available models, your CLI installation and authentication are ready.

---

<a id="onebot11"></a>
### Connect QQ through OneBot v11

1. In AstrBot, add or enable a OneBot v11 bot (`aiocqhttp`). Point the reverse WebSocket connection in LLBot at the address for that instance. Match the tokens if configured and select array messages. Skip this step if AstrBot already receives events.
2. Check that the target group or private chat maps to an AstrBot profile using an AGY model. After switching bot instances, check both the session mapping and the policy binding under AGY CLI. In shared group sessions, members share a warm process and tool authorization is checked for the current sender.
3. Mention the bot in a test group and ask a simple question. Then quote an image you sent and mention the bot again. See [quoted images and voice messages](faq.md#onebot-media) to test proactive replies.

The plugin uses the host connection. Enter the OneBot address and token only in the platform settings. We tested LLBot group chats, quoted images, files and voice messages on AstrBot Desktop 4.30.5 for Windows. Other implementations may supply different media fields. Some voice formats require FFmpeg on the AstrBot backend’s PATH.

## 2. Install the Plugin

**Recommended**: Install from AstrBot's plugin marketplace, or choose **Install from file** and upload the plugin ZIP. After enabling the plugin, refresh the WebUI and confirm **Extensions → AGY CLI** appears in the menu — then jump straight to [model setup](#provider). The two manual options below are for custom deployments or local development.

### Option A: Copy or Clone into AstrBot Plugins Directory

Place this repository under AstrBot's plugin directory:

```text
<ASTRBOT_DATA_DIR>/plugins/astrbot_plugin_agy_cli
```

- On **AstrBot Desktop (Windows)**, the default path is `%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli`.

### Option B: Windows Directory Junction for Local Development

> **Note**: AstrBot 4.30.3 skips dashboard pages whose resolved path lies outside the plugins directory. If you need the **Extensions → AGY CLI** page, use Option A or install from the ZIP archive instead. If you already have a junction in place, disable the plugin and remove the junction before installing the ZIP.

Open Command Prompt (`cmd.exe`) in the root of your repository checkout and run the command below (make sure no directory with that name already exists in the plugins folder):

```bat
mklink /J "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli" "%CD%"
```

To unmount, disable the plugin in AstrBot WebUI first, then use Command Prompt to run `rmdir "%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli"` (removes only the junction, leaving your source repo untouched).

> After installation, **reload plugins** in AstrBot WebUI (or restart AstrBot) and confirm **Antigravity CLI Provider** is enabled.

---

<a id="provider"></a>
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
5. Save the provider, then open your target configuration profile, select the AGY model under **AI → Model → Chat model**, and save (older AstrBot versions place the default chat model under Agent settings).

> **Planning to share the bot in groups or with other users?** Installing the plugin does not create or bind permission policies automatically. Before opening access, follow the [group and private chat example](usage.md#bind).

---

## 4. Recommended Optional Settings

Open **Plugins → Antigravity CLI Provider → Configuration**. Settings are organized into 7 groups with a separate read-only guide in the WebUI (see the [Configuration Reference](configuration.md) for every option). For initial setup, focus on these commonly adjusted fields:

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

   Confirm your target provider is loaded, effective `modalities` look right, and the circuit breaker state is healthy (`CLOSED`). The `warm` number shows the total warm sessions across this instance; to verify whether consecutive turns in the same chat reuse the same `pid`, check the [local call logs](faq.md#logs).
3. **Optional vision test**: Once both your model and active policy allow images, send a non-sensitive test image and follow the [verification steps](usage.md#verify) to check the active policy and image counts.

---

## 6. Known Limitations and Troubleshooting

- **Platform coverage** — Windows testing covers the official QQ Bot adapter and OneBot v11 group chats with LLBot. NapCat, Linux and other platforms remain untested.
- **Windows console flashes or steals focus on cold starts**:
  - Allowing `agy` CLI background auto-updates can trigger its updater on cold starts, briefly flashing a console window and stealing focus. The plugin enables `disable_auto_update` under **Runtime & Model Defaults** by default.
  - This toggle only applies to `agy` subprocesses launched by the plugin and does not affect running `agy` in your own terminal. If you only use `agy` through this plugin, run `agy update` manually in a terminal from time to time.
  - If a console window still flashes, inspect the launch commands of your local MCP servers (for Python servers, try switching to `pythonw.exe`). See the [Configuration Reference](configuration.md).
- **Streaming & pre-tool progress**: Keep AstrBot streaming (`streaming_response`) turned off to retain immediate pre-tool progress messages; when streaming is enabled, turns involving images or attachments still buffer automatically and deliver complete sanitized replies.

---

Next steps: [Setup examples](usage.md) · [FAQ](faq.md) · [Configuration](configuration.md) · [Commands](commands.md)
