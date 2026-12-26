<p align="center">
  <a href="../configuration.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to Home</a>
</p>

# Configuration Reference

The tables below show **v1.4.2** defaults (upgrades preserve your saved settings). If you are looking for recommended setups or troubleshooting steps first, start with [setup examples](usage.md) and the [FAQ](faq.md).

Plugin-level settings combined with per-model overrides set the **upper bound** of available capabilities (saving plugin settings triggers a hot reload). On top of that, independent [session permissions](#session-permissions) let you tighten capabilities per AstrBot configuration profile, taking effect from the next request after saving.

<a id="session-permissions"></a>

## Session Permissions

**Where to open it**: Go to **Extensions → AGY CLI** in the sidebar (the plugin gear popup holds global settings only).

If the plugin is enabled but that sidebar entry is missing, check how the plugin was installed: AstrBot 4.30.3 skips dashboard pages whose resolved path lies outside the plugins directory, including Windows junctions pointing to an external checkout. For local testing, preserve the original junction by moving it outside the plugins directory first (never install a ZIP on top of a junction), copy the plugin runtime files into a regular `data/plugins/astrbot_plugin_agy_cli/` directory, reload the plugin, and refresh the dashboard.

### Requirements and Boundaries for Denying Native Search

> **Read these conditions and caveats before using Text chat or Image chat**:
>
> - **Prerequisites** Both templates disable native search. Select a model, deny **Web page access**, leave CLI sandbox mode off, and use a workspace without a custom `.agents/hooks.json`. If your deployment requires a sandbox or existing hooks, keep them. These combinations do not support search denial yet.
> - **Executable** Use `agy.exe` on Windows. On Linux, the account running AstrBot must be able to read and execute the native agy ELF binary. Symlinks to it are supported. Shell wrappers are unsupported. The Python interpreter running AstrBot must also be executable so the denial hook can run.
> - **Versions** The reference versions are `1.5.30` on Windows and `1.6.4` on Arch Linux. New models need no allowlist updates. A different or unreadable CLI version triggers a warning. Runtime checks still apply before sending.
> - **Runtime verification**: **Preview** validates static settings only. On a cold start, before sending any chat text, the plugin verifies the internal agent, exact requested model name, and working directory reported by the CLI, and it re-verifies the agent definition and hook file before every send. Any failed check pauses that turn. Note that if a future CLI release keeps the same startup protocol while changing tool filtering or hook behavior, these checks may not detect it — retest search denial in a test chat after upgrading `agy`.
> - **Known implementation boundaries**: The plugin allows only required native reading tools in the internal agent allowlist and uses a hook to deny `search_web`. Because the CLI does not expose an independently verifiable final tool list, tests on `agy 1.5.30` with `gemini-4-hydrogen-high` showed the model still listing `manage_task` even with an empty allowlist (the plugin does not separately restrict that tool, and its execution capability remains unverified).
> - **Other network paths**: If the hook process crashes unexpectedly, search may still go through; choosing **Inherit** explicitly allows native search. Denying **Web page access** only blocks direct URL reads, and neither setting stops authorized third-party tools from making their own network requests.

### Workflow

1. **Create policies**: First map your group or private chats to base profiles in AstrBot, then open **Extensions → AGY CLI** to create policies. Built-in templates only initialize a draft and can be freely customized afterward:
   - **Blank**: Inherits every capability by default.
   - **Text chat**: Disables web access, both tool lists, and all media (triggers the search-denial prerequisites above).
   - **Image chat**: Same as Text chat, except **Images** is set to **Inherit** (also triggers search-denial prerequisites).
   - **Web Q&A**: Inherits page access and web search only, keeping media and external tools off.
2. **Bind profiles and fallback**: In **Bindings**, assign a policy to each AstrBot profile and pick a global fallback. Bindings match by profile ID, so duplicated or recreated profiles start unbound. Unbound profiles, expired origins, and unidentified direct calls use the fallback (leaving it blank inherits effective model and plugin settings). A bound policy applies on its own; duplicating a policy does not copy its bindings, and you must resolve every reference before deleting a policy.
3. **Preview and save**: Open **Preview** to simulate any combination of model, profile, and group/private chat type (or simulate an unbound policy) without calling the model. Review affected profiles before clicking **Save all**. If concurrent edits cause a save conflict, your stale editor keeps its draft in place — note your changes before reloading.

### Control Behavior

| Control | How it takes effect |
| --- | --- |
| Web page access & web search | Independently set to inherit or deny, subject to the search-denial prerequisites above. |
| Native MCP servers & AstrBot Bridge tools | Each allowlist intersects with the model's effective list; an empty list denies all. Group and private chats share one policy list while keeping their separate model lists and host permission checks. Even under **Inherit**, native MCP only permits servers with a single discovered origin; if an origin changes, the saved entry stays inactive until you remove it, select the new origin in the same draft, and save once. The copy dialog reports any unavailable entries it skipped. |
| Images & images per turn | Current-turn inputs and Bridge-returned images share one budget, while forwarded images also have a separate sub-cap. History is counted per original turn, and separate host caption calls get their own budgets. Turning image input off leaves existing text descriptions in chat history untouched. |
| Video & audio reading, sizes, and durations | Category switches are independent. Blank inherits, sizes use MiB, and `0` adds no duration cap at this layer. When a finite duration limit is set, media whose duration cannot be verified is skipped. |
| File reading, file size, extensions, and non-image attachment count | Allowed extensions are intersected (an empty set disables file reading). Whenever multiple limits apply, the smallest size, count, and nonzero duration cap wins. |

### Compatibility Scope and Data Recovery

- **Host compatibility**: AstrBot `4.30.3` has been verified for host dispatch adapters and image captioning; `4.29.4` was verified for plugin loading and dashboard SDK interactions; `4.24.0` lacks the authentication API needed by the management page — it still loads the provider and enforces saved policies, while the dashboard shows an upgrade notice.
- **Enforcement boundaries**: Requests without reliable session provenance use the fallback; stateless calls never attach Bridge; model connectivity tests skip session bindings (but still stop if policy storage is unrecoverable). Policies govern this provider only — other providers, host fallback models, and actions inside external tools are outside its control.
- **Backup and verification**: Always back up `permissions/` and `permissions.commit` **together** from the plugin data directory. The plugin validates disk records on startup, when loading editor state, and on save, while live chat turns read from the in-memory snapshot. If the main file is damaged, only a backup matching the committed revision and digest is accepted; when the editor reports a backup recovery, review it and click **Save** to repair the main file. On save conflicts, review your draft before reloading.
- **Unrecoverable failure protection**: If no verifiable backup can be found, the plugin **stops sending new requests to AGY CLI** rather than running unprotected. Preserve the damaged files first, then either restore both paths from the same earlier backup and reload, or explicitly rebuild policies in the editor. Deleting all files and restarting looks like a fresh install, and downgrading to a release without policies removes these restrictions.

---

## 1. Plugin-Level Global Settings

Plugin settings in the AstrBot WebUI are organized into **7 collapsible groups plus 1 read-only guide** (use **Extensions → AGY CLI** in the sidebar for Permissions, Processes, and Scheduling). Supported legacy settings are migrated automatically on load.

> **Upgrading from v1.2.0 or earlier**: Custom `agy` Agent selection has been removed, so any prompt instructions or tool restrictions previously provided by that Agent no longer apply. If you relied on them, review your model and AstrBot tool permissions before upgrading (AstrBot personas and your custom Agent files on disk remain untouched).
>
> Migration automatically cleans up the old global `agent` and `cli_runtime.agent` keys. Per-model `custom_extra_body.agent` entries are ignored without rewriting AstrBot's saved model config, though nonblank values log a reminder — remove that obsolete field from the model's extra request body to silence warnings on future loads.

### Runtime & Model Defaults (`cli_runtime`, expanded by default)

| Key | Type | Default | Description |
|---|---|---|---|
| `executable` | `string` | `"auto"` | Set an absolute path or use `"auto"` to search `PATH` first. The fallback is `%LOCALAPPDATA%\agy\bin\agy.exe` on Windows and `~/.local/bin/agy` on Linux. |
| `disable_auto_update` | `bool` | `true` | Prevents plugin-launched `agy` processes from auto-updating in the background by setting [`AGY_CLI_DISABLE_AUTO_UPDATE=true`](https://antigravity.google/docs/cli/troubleshooting/) on chat, model-listing, and version-check subprocesses without altering host or system environment variables. Turning it off inherits the host environment. Allowing background updates can briefly pop up a console window and steal focus on Windows cold starts; if you only use `agy` through this plugin, run `agy update` manually from time to time. |
| `workspace_dir` | `string` | `""` | Fixed working directory (`cwd`) for `agy` subprocesses. Blank defaults to `<plugin_data_dir>/workspace`. Only `.media_cache` and `.agents` are allowed in the root; never point at AstrBot `data/` or business folders. |
| `default_effort` | `string` | `""` | Global default `--effort` tier: `""` (model default), `low`, `medium`, `high`, `xhigh`, or `max`. Automatically avoids conflicts with model-name suffixes and falls back if unsupported. |

### Security Boundaries & Native MCP (`security_and_mcp`)

| Key | Type | Default | Description |
|---|---|---|---|
| `enable_url_read` | `bool` | `true` | Allows `read_url(*)` in `--settings` when `true`; explicitly denies `read_url(*)` when `false`. Overridable per model via `custom_extra_body.enable_url_read`. |
| `enabled_mcp_servers` | `list[string]` | `[]` | Global default least-privilege MCP allowlist. Empty denies all MCP servers via `mcp(*)` for models without a per-model override; non-empty entries must be bare server IDs (e.g. `memewiki`, `google_lens`, or `<plugin-name>_<server-name>` for builtin plugin MCPs) with **no brackets or quotes**. Overridable per model via `custom_extra_body.enabled_mcp_servers`; to disable all MCP servers globally, also clear any non-empty per-model overrides. See [MCP Servers Guide](../../mcp_servers/README.md). |
| `disable_slash_commands` | `bool` | `true` | Passes `--disable-slash-commands` to prevent user input or the model from triggering built-in CLI slash commands. |
| `sandbox` | `bool` | `false` | Passes `--sandbox` to `agy` CLI. Confirm your host supports `agy` native sandboxing before enabling. |

<a id="bridge"></a>
### AstrBot Tool MCP Bridge (`mcp_bridge`)

| Plugin option | Default | Behavior |
|---|---|---|
| `bridge_enabled` | `false` | Master switch. Disabling it turns off bridging for every model. |
| `enabled_bridge_tools` | `[]` | Host tool names allowed in stateful private chats. |
| `bridge_allow_group_chat` | `false` | Group-chat switch. Group chats also require `bridge_enabled`. |
| `enabled_group_bridge_tools` | `[]` | Host tool names allowed in stateful group chats, including built-in tools such as `get_group_message_history` and third-party group tools. |
| `bridge_tool_timeout_seconds` | `60` | Tool deadline in seconds, clamped to `5..300`. Queue time counts toward the limit. The turn deadline and the tool's own timeout also apply. |

Per-model overrides in `custom_extra_body` use `enabled_bridge_tools` for private chats and `enabled_group_bridge_tools` for group chats: omitting a field inherits the global list for that chat type, while setting `[]` clears that list for the model. The sorted, deduplicated effective list feeds into the warm-process config signature; stateless calls such as captions and compression never attach Bridge and keep their native MCP config. Note that `astrbot_bridge` is a reserved internal name managed by the plugin — configure native MCP servers in `enabled_mcp_servers` instead.

Host tools with the `admin` policy are blocked for every member in group chats. If a tool internally reads personal data or widens its scope based on caller identity, administrators must audit its implementation themselves. Run `/agy tools` to inspect allowlists, active policy state, and high-risk indicators. See [Permissions and trust](architecture.md).

> **Group-chat security boundary**: Members of the same group share one warm process. When the host receives a tool request, it authorizes against the **currently active speaker** and cannot verify which turn originally issued the call — a delayed call from an earlier turn could execute under the next member's identity (this risk has not been quantified). Allow only read-only tools that access data shared by the current group, and keep tools that read personal data by caller identity, assign tasks, proactively send messages, write files, or run commands off the group list. Always verify what a third-party tool actually does before adding it.

### Interaction & Media Cache (`interaction_and_media`)

| Key | Type | Default | Description |
|---|---|---|---|
| `send_pre_tool_progress` | `bool` | `true` | **Immediate pre-tool progress push**. Active only when AstrBot streaming is **off** and AstrBot reply content safety (`content_safety.also_use_in_response`) is **off**. Pushes up to 2 pre-tool lead-ins per turn, honors host `reply_with_quote`, and deduplicates them from the final answer. Media turns allow only complete short sentences that pass path checks. |
| `media_cache_max_files` | `int` | `400` | Max cached image files retained per cache scope (minimum `1`), evicted oldest-`mtime`-first. |
| `media_cache_max_bytes_mb` | `int` | `300` | Max disk budget in MiB for cached media (minimum `1`), evicted oldest-`mtime`-first. |

### Process Pool, Concurrency & Circuit Breaker (`pool_and_reliability`)

| Key | Type | Default | Description |
|---|---|---|---|
| `max_warm_processes` | `int` | `6` | Maximum warm sessions retained per provider instance (minimum `1`). The least recently used idle session is evicted when capacity is needed. |
| `max_turns_per_session` | `int` | `80` | Max completed turns per warm process (minimum `1`) before smoothly recycling into a fresh process on the next turn. |
| `idle_ttl_seconds` | `int` | `7200` | Seconds of inactivity after the last completed reply before a warm session is reaped (default 2 hours; upgrades preserve saved values, including the old `1800` default). Set to `0` to disable idle eviction — capacity and turn limits still apply. |
| `prewarm_enabled` | `bool` | `false` | Enable the global standby pool. Starting from a [process preset](usage.md#standby) is recommended. |
| `prewarm_capacity` | `int` | `6` | Global standby cap shared across all providers, counting both starting and ready processes (minimum `1`). |
| `prewarm_idle_ttl_seconds` | `int` | `0` | Idle eviction timeout in seconds counted from when a standby process becomes ready (`0` disables idle expiry). **Standby processes evicted for inactivity are not automatically replaced.** |
| `prewarm_startup` | `list` | `[]` | Startup prewarm combinations formatted as `chat_type\|profile_id\|provider_id` separated by vertical bars (`chat_type` is `group` or `private`; leave `profile_id` blank to use the fallback). |
| `prewarm_excluded` | `list` | `[]` | Provider IDs excluded from prewarming (takes precedence over `prewarm_startup`, while normal warm session reuse stays unaffected). |
| `max_concurrent_requests` | `int` | `3` | Maximum concurrent requests per provider instance (minimum `1`). Chat, image captions, and compression share the instance's slots, while background prewarming is bounded separately by `prewarm_capacity`. |
| `empty_reply_retry` | `bool` | `true` | Performs at most 1 follow-up prompt when a stateful warm session returns an empty success body (never retries stateless calls, after streamed chunks, or on permission denials). |
| `rate_limit_cooldown_seconds` | `int` | `60` | Cooldown seconds after `429` / `quota` / `rate_limit` errors (minimum `0`). Requests fail fast without invoking CLI during cooldown. |
| `fatal_error_pause_seconds` | `int` | `600` | Pause seconds after fatal `403` / auth / account-suspended errors (minimum `0`). |

### Local Call Logs & Viewer (`call_log`)

After enabling logging, open [AGY Observatory](http://127.0.0.1:18765/) on the machine running AstrBot. Run `/agy status` to find a custom port. **Calls**, **Processes**, and **Sessions** share this address. You can [trace retirements](faq.md#session-observatory) with every content recording option turned off.

Open any new call entry and check **Permissions & capabilities** to see its policy name, source, revision, and effective media/web/search/attachment permissions; search-restricted calls also display startup verification or warm-process recheck results. The native MCP allowlist, Bridge candidates, and Agent allowlist show what the plugin configured for that turn (the CLI itself does not expose final tool definitions) — check **Tool events** below to confirm which tools actually ran and what they returned.

- **Event references and caption sources** follow the call log master switch. When AstrBot supplies a valid message trace ID, the plugin uses the first 12 hex characters of its SHA-256 hash as the event reference. You can [find calls from the same event](faq.md#caption-calls) even with content recording off. Blocked calls can show the caption source but omit the event reference, wake flag, and elapsed time before the call.
- **Image counts**: Covers direct and quoted images, replayed history images, deduplicated QQ forwards, and Bridge-returned images, with `received = allowed + blocked`. Here **allowed** means the plugin permitted loading — failed loads are still counted as allowed (and listed separately as failures), and counts alone cannot prove the model read an image. Group captions and main replies are separate requests and counted independently.
- **Tool-name redaction & limits**: Local logs always keep the policy name. Turning `call_log_record_tools` off — or blocking a request before input — omits tool names from the snapshot. Each list stores up to 64 names of up to 128 characters each.
- **Older records**: Pre-upgrade entries retain their original pre-render image-part count; the viewer never backfills past permission decisions from your current policy.

| Key | Type | Default | Valid Range / Fallback | Description |
|---|---|---|---|---|
| `call_log_enabled` | `bool` | `false` | boolean | Starts the local read-only viewer and writes calls and warm session events asynchronously to `<plugin_data_dir>/logs/call_logs.db` (SQLite WAL). Disabling it stops recording and closes the listener while keeping the database. |
| `call_log_port` | `int` | `18765` | `1024..65535` (invalid falls back to `18765`) | Listening port for the local Web viewer. Bind address is hardcoded to `127.0.0.1` and never exposed on `0.0.0.0`. |
| `call_log_record_prompt` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records the exact full `agy stdin` prompt (unredacted) and a single-line preview. When `false`, prompt text is not stored (`stdin_prompt=None`, empty preview), keeping only character counts. |
| `call_log_record_response` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records the final response text, pre-tool progress segments, and a preview. When `false`, response text is not stored, keeping only character counts. |
| `call_log_record_tools` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records internal tool/MCP call traces (tool name, MCP server, state, argument/error detail, elapsed time) and `stderr` lines. When `false`, trace details and `stderr` are omitted while lightweight counters (`tool_call_count` / `tool_error_count`) are still kept. |
| `call_log_record_thinking` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records `thinking` / `reasoning` text emitted in the model stream. When `false`, thinking text is not persisted. |
| `call_log_record_raw_contexts` | `bool` | `false` | boolean | Sub-toggle (effective when `call_log_enabled=true`): additionally stores the normalized AstrBot `system_prompt` and full `messages` snapshot (images stored as metadata/truncated URL summaries without multi-MB base64 blobs). After successful cold-replay trimming, this snapshot still retains the full host input including omitted history; rejected oversized requests are never saved. Disabled by default to save disk space. |
| `call_log_max_records` | `int` | `2000` | `>= 50` (invalid falls back to `2000`) | Maximum number of calls. Warm session events have a separate limit of twice this value (4,000 by default). Each table drops its oldest records first. |
| `call_log_retention_days` | `int` | `14` | `>= 0` (invalid falls back to `14`) | Age limit in days for calls and events. Set to `0` to disable age-based expiry. Both count limits still apply. |

Filter by **Blocked** in the viewer to inspect requests stopped before sending and group captions skipped by policy. Search `search_init` to locate search-guard startup failures, or `revision=3` to filter by policy revision. Even with raw context logging enabled, blocked entries keep only diagnostic metadata (model, provider, reason, policy revision, and timing) while omitting session IDs, chat content, and CLI output. Blocked calls count toward total requests but are excluded from success rates, warm/cold ratios, and average latency; requests that reach the model and return a normal reply follow regular logging rules.

> **Behavior, Privacy & Warm-Pool Notes**:
> - **Master switch & sub-toggles**: When `call_log_enabled` is `false`, none of the sub-toggles collect or persist data. When `call_log_enabled` is `true`, each sub-toggle lets you selectively exclude sensitive or bulky payloads while keeping lightweight telemetry counters.
> - **Loopback-only (`127.0.0.1`) & privacy**: The Web viewer binds strictly to `127.0.0.1`, accepts read-only `GET`/`HEAD` requests only, enforces `Host` header validation against DNS rebinding, and omits wildcard CORS (`Access-Control-Allow-Origin: *`). Because prompts and responses are stored unredacted for local debugging when enabled, never expose this port to untrusted networks via reverse proxies.
> - **Fault isolation & hot reload**: Port conflicts log a warning and report `web failed` in `/agy status` without blocking plugin initialization or chat turns; plugin reload/unload cleanly releases both the TCP port and SQLite file handles.
> - **Config signature isolation & plugin reload**: `call_log_*` settings are excluded from `compute_config_sig()` (so in-process config updates do not invalidate warm-session fingerprints); however, saving plugin settings in the AstrBot WebUI triggers a full plugin reload (`Main.terminate()` -> `Main.initialize()`), which recreates managed Provider instances and their warm process pools.

---

### Native Multimodal Attachments (`multimodal_attachments`)

| Key | Type | Default | Valid Range / Fallback | Description |
|---|---|---|---|---|
| `enable_video_read` | `bool` | `true` | boolean | Enable reading direct and quoted video attachments on the current turn. |
| `max_video_mb` | `int` | `20` | `1..200` (invalid falls back to `20`) | Maximum size per video file (MiB). |
| `max_video_seconds` | `int` | `120` | `0..3600` (invalid falls back to `120`; `0` disables duration check) | Maximum video duration in seconds. |
| `enable_audio_read` | `bool` | `true` | boolean | Enable reading direct and quoted audio / voice attachments on the current turn. |
| `max_audio_mb` | `int` | `10` | `1..100` (invalid falls back to `10`) | Maximum size per audio file (MiB). |
| `max_audio_seconds` | `int` | `180` | `0..3600` (invalid falls back to `180`; `0` disables duration check) | Maximum audio duration in seconds. |
| `enable_file_read` | `bool` | `true` | boolean | Enable reading direct and quoted PDF and plain-text / source files on the current turn. |
| `max_file_mb` | `int` | `5` | `1..50` (invalid falls back to `5`) | Maximum size per file (MiB). |
| `allowed_file_extensions` | `list[string]` | see below (30 items) | Lowercased, leading `.` stripped, deduplicated; empty disables file reading | File extension allowlist; accepts WebUI list entries, comma-separated strings, and pasted JSON arrays. |
| `max_attachments_per_turn` | `int` | `4` | `1..20` (invalid falls back to `4`) | Max non-image attachments staged per turn (deduplicated by canonical source path); also caps per-turn duration-probe attempts. |

Default file extensions (30 items):

`txt, md, json, jsonl, yaml, yml, toml, csv, tsv, log, xml, html, css, js, ts, py, java, c, cpp, h, go, rs, sql, sh, ps1, ini, cfg, diff, patch, pdf`

> **Behavior, Security & Compatibility Notes**:
> - **Provenance & historical degradation**: Only local `temp` files materialized from actual current-turn message/quoted components or explicit `audio_urls` are authorized (captionless attachments are supported); text notices in user prose or RAG output are redacted only and never grant file access. A symlinked/junctioned host `data/temp` root safely disables attachment staging. Historical replays render safe placeholders; quoting an attachment again stages a fresh copy for that turn.
> - **Supported formats, integrity & duration probing**: Supports `MP4 / MOV / WEBM / MPEG / MPG / AVI / WMV / FLV / 3GP / MKV` video, `WAV / MP3 / M4A / OGG / OPUS / FLAC / AAC / AIFF / AIF / WEBM / AMR` audio, and `PDF` plus allowlisted text/source files; raw QQ `SILK` and Office containers require upstream conversion. Duration probing uses pure-Python container parsers first with optional 5-second `ffprobe` fallback (sharing the provider timeout and honoring aborts), passing unknown durations leniently when size and format checks succeed; WAV container integrity validation always runs even when `max_audio_seconds` is `0`.
> - **Disposable copies, live leases & complete redaction**: Valid attachments stream in 64 KiB chunks into a session-scoped per-turn folder and are deleted immediately across success, error, timeout, retry, stream close, and cancellation after open handles and probe subprocesses exit, protected from concurrent image-cache pruning by live directory leases. Turns or warm sessions touching images or attachments automatically buffer until the terminal result and deliver fully sanitized text (covering streaming mode and CLI error replies) while preserving normal HTTP(S) links.
> - **Compatibility & config signature**: Works on AstrBot `4.24.0 – 4.30+` and text-only provider configs (`modalities` does not suppress attachment toggles). All 10 keys are excluded from `compute_config_sig()` so in-memory policy updates preserve warm processes; saving settings in WebUI triggers the host's normal full plugin reload.

---

## 2. Provider & Per-Model Settings in AstrBot

| Field | Scope | Description |
|---|---|---|
| `model` | Per-model | Model slug passed to `agy --model`. Supports effort suffixes (`-low` / `-medium` / `-high` / `-xhigh` / `-max`). |
| `modalities` | Per-model | Clamped at runtime to V1-supported modalities (`["text", "image"]` or `["text"]`). Setting `["text"]` disables QQ forwarded-image downloads and original-image restoration while keeping text intact. |
| `proxy` | Provider | HTTP/HTTPS proxy URL (e.g. `http://127.0.0.1:7897`) injected into both `agy` subprocesses and the media downloader. |
| `timeout` | Provider | Total per-turn timeout in seconds (default `180`). |
| `custom_extra_body.effort` (or `reasoning_effort`) | Per-model | Overrides global `default_effort`. If the model slug also carries an effort suffix, the suffix is stripped cleanly before passing `--effort`. |
| `custom_extra_body.enable_url_read` | Per-model | Boolean override for global `enable_url_read`. |
| `custom_extra_body.enabled_mcp_servers` | Per-model | String array (or comma-separated string) overriding global `enabled_mcp_servers`. Setting `[]` both denies `mcp(*)` in `--settings` and switches `agy` to a clean no-MCP workspace (`workspace_nomcp`) so workspace MCP subprocesses are never spawned on cold start — ideal for a dedicated group image-captioning model (`provider_ltm_settings.image_caption_provider_id`). |

Example `custom_extra_body` JSON on a model card (e.g. a dedicated image-captioning model disabling MCP for faster cold starts):

```json
{
  "effort": "low",
  "enable_url_read": false,
  "enabled_mcp_servers": []
}
```

---

## 3. `--effort` Resolution & Fallback Rules

1. **Per-model override wins**: `custom_extra_body.effort` / `reasoning_effort` overrides `default_effort`.
2. **Model suffix beats global default**: If `model` already ends with e.g. `-high` and no per-model override is set, global `default_effort` is not appended again.
3. **Automatic unsupported-model fallback**: If `agy` rejects `--effort` for a model when using global `default_effort`, the provider caches that model as no-effort and retries seamlessly without `--effort`.

---

## 4. Interactions with AstrBot Host Settings

| AstrBot Host Setting | Behavior |
|---|---|
| `provider_settings.streaming_response` | **Recommended: keep off (`false`)**. When enabled, AstrBot calls `text_chat_stream()`, which disables `send_pre_tool_progress`; turns or warm sessions that touch images or attachments automatically buffer until the terminal result and deliver the complete, fully sanitized answer. |
| `content_safety.also_use_in_response` | When `true`, pre-tool progress push yields automatically so the full reply goes through AstrBot's `ResultDecorateStage` safety check. Input-only keyword filtering (`internal_keywords.enable`) does **not** disable pre-tool progress. |
| `platform_settings.reply_with_quote` | Pre-tool progress messages follow the host's quote-reply setting (fallback default `false`). |
| `provider_settings.image_compress_options.max_size` | AstrBot 4.30+ pre-compresses images to longest edge `1280` by default. This plugin safely restores uncompressed static originals from AstrBot `temp` (while keeping 3×3 animation montages), so tall screenshots remain crisp without raising the global cap. |

---

See also: [Quick Start](getting-started.md) · [Setup examples](usage.md) · [FAQ](faq.md) · [Commands Reference](commands.md) · [MCP Servers Guide](../../mcp_servers/README.md)
