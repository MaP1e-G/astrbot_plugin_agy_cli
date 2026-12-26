<p align="center">
  <a href="../getting-started.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to Home</a>
</p>

# Quick Start

This guide walks you through installing `astrbot_plugin_agy_cli`, configuring the Chat Provider in AstrBot, verifying your first turns, and optionally attaching local MCP servers.

---

## 1. Prerequisites

| Requirement | Minimum | Notes |
|---|---|---|
| **Operating System** | Windows 10 / 11 or Linux | Tested on [Arch Linux x86_64 Desktop](#linux) and in [Docker](#docker). macOS remains unverified |
| **Messaging platform** | Official QQ Bot or [OneBot v11](#onebot11) | Supports `qq_official`, `qq_official_webhook` and `aiocqhttp`. OneBot group chats were tested with LLBot |
| **AstrBot** | `4.24.0` – `4.30+` | Tested on AstrBot Desktop `4.30.3` and `4.30.5`. OneBot v11 group chats were tested with LLBot on `4.30.5`. Version `4.30+` supports restoring original tall static images from the host `temp` directory. |
| **Python** | `3.12+` | Reuses AstrBot's bundled Python runtime with **zero extra third-party runtime dependencies** |
| **Antigravity CLI (`agy`)** | Headless `stream-json` support | Sign in as the account running AstrBot. In Docker, sign in and verify the CLI inside the container |

Verify that `agy` works from your terminal:

```powershell
agy --version
agy models
```

This only confirms that `agy` works in your current terminal. After installing the plugin, refresh the model list under **Model Providers** in AstrBot and make sure multiple models appear — if only your configured model name is shown, the plugin may have fallen back to that value after a failed lookup.

<a id="linux"></a>
### Linux desktop setup

Verified on **Arch Linux x86_64 + AstrBot Desktop 4.30.5 (bundled Python 3.12.12) + `agy 1.6.4`**.

> **Version requirement**: Linux desktop and single-container Docker support starts in **`v1.5.0`** (earlier releases such as `v1.4.2` predate it).

1. **Verify the CLI in the desktop account**: Open a terminal under the **same desktop account** that runs AstrBot. For a default user install, run the commands below (adjust the path if installed elsewhere):

   ```bash
   "$HOME/.local/bin/agy" --version
   "$HOME/.local/bin/agy" login --status
   "$HOME/.local/bin/agy" models
   ```

2. **Sign in here if needed**: If the check shows signed out, run `"$HOME/.local/bin/agy" login` in this same desktop terminal, complete authorization, and list models again. SSH and desktop sessions for the same user can observe different sign-in states — always verify in the environment that starts AstrBot.
3. **Install and verify discovery**: Install the plugin as described below and keep `executable=auto`. If discovery fails, run `command -v agy` or `realpath "$HOME/.local/bin/agy"` and enter the expanded absolute path in plugin settings. [Search restrictions](configuration.md#session-permissions) require read and execute access to the native ELF binary.
4. **Verify chat and restart persistence**: Pick a model and ask “What is 13 × 7?”, then ask “Add 6 to your previous answer” (expect `91` and `97`). Quit AstrBot Desktop completely, reopen it, and refresh the model list to confirm your sign-in persists.

> Desktop tests covered a signed-in session. Unattended system services still need testing.

<a id="docker"></a>
### Run AstrBot and `agy` in one Docker container

Automated tests passed on first start and after container recreation on **Linux x86_64, Docker 29.10.2, `soulter/astrbot:v4.30.5` under its default account (UID 0), and `agy 1.6.4`**, covering plugin loading, sign-in persistence, model discovery, image reading, warm sessions, policy changes, Bridge, and search restrictions. Non-root operation, dashboard interactions, and delivery through a real messaging platform still need testing in Docker.

- **Existing deployment**: Back up your data first and keep your original AstrBot data mount, account, and ports. Merge only the CLI bind mount and sign-in volume into your existing setup, mounting the sign-in volume at `$HOME/.gemini` inside the container. Switching to the fresh data volume in the example below will start a blank AstrBot configuration.
- **New instance**: Prepare the local image (run `docker pull soulter/astrbot:v4.30.5` first if it is not pulled yet), a native Linux `agy` binary matching the container architecture, and a `v1.5.0+` plugin ZIP, using unused container/volume names and a free port. The example binds AstrBot's dashboard to host loopback only and mounts the CLI read-only (automated tests used a copy of the binary at the same container path). Reference: [Docker bind mounts](https://docs.docker.com/engine/storage/bind-mounts/) · [Port publishing](https://docs.docker.com/engine/network/port-publishing/)

```bash
AGY_BIN="$(realpath "$HOME/.local/bin/agy")"
docker run -d --name astrbot-agy --pull=never \
  --security-opt=no-new-privileges:true \
  -p 127.0.0.1:6185:6185 \
  -e ASTRBOT_ROOT=/AstrBot -e HOME=/tmp/agy-home \
  -e AGY_CLI_DISABLE_AUTO_UPDATE=true \
  --mount "type=bind,src=$AGY_BIN,dst=/usr/local/bin/agy,readonly" \
  --mount type=volume,src=astrbot-agy-data,dst=/AstrBot/data,volume-nocopy \
  --mount type=volume,src=astrbot-agy-login,dst=/tmp/agy-home/.gemini,volume-nocopy \
  soulter/astrbot:v4.30.5
```

Complete the first sign-in in your own private terminal, ensuring the container can reach the sign-in and model endpoints. Keep the credentials volume dedicated to this instance, do not mount the entire host home directory, and keep authorization links and codes private:

```bash
docker exec astrbot-agy agy --version
docker exec astrbot-agy sh -c 'chmod 700 "$HOME/.gemini"'
docker exec -it astrbot-agy sh -c 'umask 077; exec agy login --no-browser'
docker exec astrbot-agy agy login --status
docker exec astrbot-agy agy models
```

1. On the Docker host, open the [AstrBot dashboard](http://127.0.0.1:6185/), install the plugin as described below, and [configure a chat model](#provider). Leave `executable` as `auto` or set it to `/usr/local/bin/agy`, refresh the model list, and run a two-turn chat test.
2. When recreating the container, reuse both [named volumes](https://docs.docker.com/engine/storage/volumes/), the same account, and `HOME` (the data volume holds AstrBot settings and plugins; the sign-in volume holds `agy` credentials). After recreation, run just the last two commands above to verify sign-in and model discovery. To upgrade `agy`, update the host binary and recreate the container so the bind mount points to the new binary.
3. The AGY Observatory listens on `127.0.0.1` inside the container by default. Publishing port `18765` alone will not make it reachable from the host on a standard bridge network. See the [Docker FAQ](faq.md#docker).

---

<a id="onebot11"></a>
### Connect QQ through OneBot v11

1. In AstrBot, add or enable a OneBot v11 bot (`aiocqhttp`), point LLBot's reverse WebSocket to that instance's address with a matching token if configured, and choose **array** message reporting (skip this step if AstrBot already receives events).
2. Confirm that the target group or private chat maps to an AstrBot profile using an AGY model. After switching bot instances, recheck both session mappings and policy bindings under **AGY CLI**. In shared group sessions, members share a warm process while tool permissions are re-verified for each active speaker.
3. Mention the bot in a test group with a quick arithmetic question, then quote an image you sent and mention the bot again. For proactive group replies with quoted images or voice messages, see [media troubleshooting](faq.md#onebot-media).

The plugin reuses the host connection — enter the OneBot address and token only in AstrBot's platform settings. Group chats, quoted images, files, and voice messages were verified with LLBot on Windows AstrBot Desktop 4.30.5; other OneBot implementations may expose different media fields, and some voice formats require FFmpeg on the AstrBot backend's `PATH`.

## 2. Install the Plugin

**Recommended**: Install from AstrBot's plugin marketplace, or choose **Install from file** and upload the plugin ZIP. After enabling the plugin, refresh the WebUI and confirm **Extensions → AGY CLI** appears in the menu — then jump straight to [model setup](#provider). The two manual options below are for custom deployments or local development.

### Option A: Copy or Clone into AstrBot Plugins Directory

Place this repository under AstrBot's plugin directory:

```text
<ASTRBOT_DATA_DIR>/plugins/astrbot_plugin_agy_cli
```

- On **AstrBot Desktop (Windows)**, the default path is `%USERPROFILE%\.astrbot\data\plugins\astrbot_plugin_agy_cli`.
- On **AstrBot Desktop (Linux)**, we used `~/.astrbot/data/plugins/astrbot_plugin_agy_cli`. Adjust this path if you changed the data directory.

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

- **`executable`**: Defaults to `"auto"`, probing `PATH` first and falling back to `%LOCALAPPDATA%\agy\bin\agy.exe` on Windows or `~/.local/bin/agy` on Linux; you can also specify an absolute path.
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

| Environment | Verified | Still to test |
| --- | --- | --- |
| Windows · AstrBot Desktop | Official QQ Bot, OneBot v11 group chats with LLBot and quoted media | NapCat |
| Arch Linux x86_64 · AstrBot Desktop | Official QQ Bot private and group chats, proactive replies, policy changes, quoted images and attachments | OneBot v11 message delivery, other distributions |
| Docker · AstrBot and agy in one container | Sign-in across recreation, image reading, warm sessions, applying and restoring permissions, Bridge and search restrictions | Non-root accounts, dashboard interactions and real platform delivery |

- **Backup and rollback**: Before upgrading, back up your current working plugin ZIP, settings, and plugin data. If startup fails after an upgrade, disable the plugin, reinstall the last ZIP verified on this machine (restoring matching settings and data if needed), reload, and recheck the model list. On a first Linux trial with no previous package, switch back to your previous provider and disable the plugin — **do not delete your CLI sign-in directory to troubleshoot**.

- **Windows console flashes or steals focus on cold starts**:
  - Allowing `agy` CLI background auto-updates can trigger its updater on cold starts, briefly flashing a console window and stealing focus. The plugin enables `disable_auto_update` under **Runtime & Model Defaults** by default.
  - This toggle only applies to `agy` subprocesses launched by the plugin and does not affect running `agy` in your own terminal. If you only use `agy` through this plugin, run `agy update` manually in a terminal from time to time.
  - If a console window still flashes, inspect the launch commands of your local MCP servers (for Python servers, try switching to `pythonw.exe`). See the [Configuration Reference](configuration.md).
- **Streaming & pre-tool progress**: Keep AstrBot streaming (`streaming_response`) turned off to retain immediate pre-tool progress messages; when streaming is enabled, turns involving images or attachments still buffer automatically and deliver complete sanitized replies.

---

Next steps: [Setup examples](usage.md) · [FAQ](faq.md) · [Configuration](configuration.md) · [Commands](commands.md)
