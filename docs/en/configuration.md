<p align="center">
  <a href="../configuration.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to Home</a>
</p>

# Configuration Reference

Plugin settings and per-model overrides define the available capabilities. Editing plugin settings triggers a hot reload. [Session permissions](#session-permissions) can further restrict each AstrBot configuration. Saving a policy affects subsequent requests.

<a id="session-permissions"></a>

## Session permissions

Open **Extensions → AGY CLI** in the sidebar. The plugin gear opens global settings. If the plugin is enabled but the entry is missing, check its installation path. AstrBot 4.30.3 ignores pages resolving outside the plugins directory, including Windows junctions pointing to external checkouts. For local testing, move the junction outside the plugins directory for safekeeping, copy the runtime files into a regular `data/plugins/astrbot_plugin_agy_cli/` directory, reload the plugin and refresh the dashboard. Avoid installing a ZIP over a junction.

> **Requirements for denying native search** — Text and image templates deny native search by default. This currently requires Windows `agy.exe`, an explicit model, page access disabled, no CLI sandbox and no existing workspace `.agents/hooks.json`. Keep any sandbox or custom hooks your deployment requires. New models need no allowlist update. The tested agy version is 1.5.30. A different or unreadable version only triggers an AstrBot log warning.
>
> Preview checks static settings only. Before sending chat content on a cold start, the plugin checks the internal agent, exact requested model and working directory reported by the CLI. It verifies the agent definition and hook file before each send. Failed checks block the turn. A future CLI might change tool filtering or hook behavior while keeping the same startup protocol. These checks may miss that change. Retest search denial in a test chat after upgrading.
>
> The plugin adds only the required native reading tool to the internal agent’s allowlist and uses a hook to deny `search_web`. The CLI does not expose an independently verifiable effective tool list. In tests with agy 1.5.30 and `gemini-4-hydrogen-high`, the model still listed `manage_task` with an empty allowlist. The plugin places no separate restriction on this tool. Its ability to execute tasks remains unverified.
>
> A hook that crashes can allow search on its own. Choosing **Inherit** permits native search. Denying page access only limits direct URL reads. Neither setting controls network access by authorized third-party tools.

1. Map chats to base configurations in AstrBot. In **Extensions → AGY CLI**, create a policy. **Blank** inherits everything. **Text chat** disables web access, both tool lists and all media. **Image chat** additionally inherits image support. **Web Q&A** inherits page access and search only. Text and image templates trigger the search limitation above. Templates only initialize a draft.
2. Open **Bindings**. Choose one policy per configuration and a fallback. Bindings use IDs. Copied or recreated configurations start unbound. Unbound, expired or unidentified calls use the fallback. Leave it empty to inherit model and plugin settings. A bound policy applies on its own. Copies start without bindings. Resolve every reference before deleting a policy.
3. Use **Preview** to choose a model, configuration and chat type or simulate an unbound policy without calling a model. Review affected configurations before saving. A stale editor retains its draft on conflict. Record your changes before reloading.

| Controls | Behavior |
| --- | --- |
| Page access and web search | Inherit or deny independently, subject to the search limitation above |
| Native MCP servers and AstrBot Bridge tools | Each list intersects with model permissions. Empty lists deny all. Group and private chats share the policy list but keep separate model and host checks. Native MCP requires a single discovered origin even when inherited. A changed origin leaves the saved entry inactive. Remove the entry and select the new origin in the same draft, then save once. The copy dialog reports any unavailable entries it skips |
| Images and images per turn | Current input and Bridge images share a budget. Forwarded images also have a separate cap. History is counted per original turn. Independent caption calls have separate budgets. Existing descriptions remain available |
| Video and audio, individual sizes and durations | Separate switches. Blank inherits. Sizes use MiB. Zero adds no duration limit. An explicit finite duration skips media of unknown length |
| Files, file size, extensions and non-image attachment count | Extensions are intersected. An empty set blocks files. Smaller size, count and nonzero duration limits win |

**Scope and recovery**. Host dispatch and caption tests used AstrBot 4.30.3. 4.29.4 was tested for plugin loading and page SDK interactions. 4.24.0 lacks the required dashboard authentication API. It loads the provider and applies saved policies, with an upgrade notice in the dashboard. Requests without reliable session evidence use the fallback. Stateless calls cannot use Bridge. Connectivity checks skip session bindings but still stop on unrecoverable policy data. Other providers, host fallback and actions inside external tools are outside this provider's control.

Back up `permissions/` and `permissions.commit` together in the plugin data directory. The plugin checks disk records at startup, when loading editor state and when saving. Chat requests use the in-memory snapshot. If the main file is damaged, only a backup matching the committed revision and digest is accepted. Review and save a recovered backup to repair the main file. If saving returns a conflict, review the draft before reloading.

When recovery fails, the plugin stops sending new requests to AGY CLI. Preserve the damaged records, restore a consistent backup and reload, or explicitly rebuild policies in the editor. Restarting after removing every record looks like a fresh installation. Downgrading to a release without policies removes these restrictions.

---

## 1. Plugin-Level Global Settings

Plugin settings are organized into **7 collapsible groups** in the AstrBot WebUI. The first group expands by default. The plugin automatically migrates supported legacy settings into these groups on load.

> **Upgrading from v1.2.0 or earlier** — The plugin no longer selects a custom agy Agent. Its instructions and tool restrictions will no longer apply. If you relied on those restrictions, review model and AstrBot tool permissions before upgrading. AstrBot personas and custom Agent files stay intact.
>
> Migration removes the old global `agent` and `cli_runtime.agent` keys. The plugin ignores `custom_extra_body.agent` without rewriting saved model settings. Nonblank values trigger a log warning. Remove the obsolete field from the model's extra request body to prevent warnings on subsequent loads.

### Runtime & Model Defaults (`cli_runtime`, expanded by default)

| Key | Type | Default | Description |
|---|---|---|---|
| `executable` | `string` | `"auto"` | Path to the `agy` binary. `"auto"` probes `PATH` and Windows `%LOCALAPPDATA%\agy\bin\agy.exe`, or specify an absolute path. |
| `workspace_dir` | `string` | `""` | Fixed working directory (`cwd`) for `agy` subprocesses. Blank defaults to `<plugin_data_dir>/workspace`. Only `.media_cache` and `.agents` are allowed in the root; never point at AstrBot `data/` or business folders. |
| `default_effort` | `string` | `""` | Global default `--effort` tier: `""` (model default), `low`, `medium`, `high`, `xhigh`, or `max`. Automatically avoids conflicts with model-name suffixes and falls back if unsupported. |

### Security Boundaries & Native MCP (`security_and_mcp`)

| Key | Type | Default | Description |
|---|---|---|---|
| `enable_url_read` | `bool` | `true` | Allows `read_url(*)` in `--settings` when `true`; explicitly denies `read_url(*)` when `false`. Overridable per model via `custom_extra_body.enable_url_read`. |
| `enabled_mcp_servers` | `list[string]` | `[]` | Global default least-privilege MCP allowlist. Empty denies all MCP servers via `mcp(*)` for models without a per-model override; non-empty entries must be bare server IDs (e.g. `memewiki`, `google_lens`, or `<plugin-name>_<server-name>` for builtin plugin MCPs) with **no brackets or quotes**. Overridable per model via `custom_extra_body.enabled_mcp_servers`; to disable all MCP servers globally, also clear any non-empty per-model overrides. See [MCP Servers Guide](../../mcp_servers/README.md). |
| `disable_slash_commands` | `bool` | `true` | Passes `--disable-slash-commands` to prevent user input or the model from triggering built-in CLI slash commands. |
| `sandbox` | `bool` | `false` | Passes `--sandbox` to `agy` CLI. Confirm your host supports `agy` native sandboxing before enabling. |

### AstrBot Tool MCP Bridge (`mcp_bridge`)

| Plugin option | Default | Behavior |
|---|---|---|
| `bridge_enabled` | `false` | Master switch. Disabling it turns off bridging for every model. |
| `enabled_bridge_tools` | `[]` | Host tool names allowed in stateful private chats. |
| `bridge_allow_group_chat` | `false` | Group-chat switch. Group chats also require `bridge_enabled`. |
| `enabled_group_bridge_tools` | `[]` | Host tool names allowed in stateful group chats, including built-in tools such as `get_group_message_history` and third-party group tools. |
| `bridge_tool_timeout_seconds` | `60` | Tool deadline in seconds, clamped to `5..300`. Queue time counts toward the limit. The turn deadline and the tool's own timeout also apply. |

In `custom_extra_body`, `enabled_bridge_tools` overrides the private list and `enabled_group_bridge_tools` overrides the group list. Omit a field to inherit its global list or set `[]` to clear that list for the model. The warm-process configuration signature uses the sorted, deduplicated effective list for the current chat. Captions, compression, and other stateless requests keep their native MCP configuration. The plugin manages the reserved `astrbot_bridge` name. Native servers use `enabled_mcp_servers`.

Host tools with the `admin` policy are blocked for every group member. Administrators must check whether a tool reads personal data or expands its actions based on identity. Use `/agy tools` to inspect membership, current policy, and high-risk indicators. [Permissions and trust](architecture.md)

> Group members share a warm process. The host checks the active speaker’s permissions when it receives a request and cannot verify which turn issued it. A delayed request from a previous turn may execute as the current member. This risk has not been quantified. Allow only read-only tools shared by the current group. Keep tools that access personal data using the caller’s identity, assign tasks, proactively send messages, write files, or run commands off the group list. Verify what a third-party tool actually does before adding it.

### Interaction & Media Cache (`interaction_and_media`)

| Key | Type | Default | Description |
|---|---|---|---|
| `send_pre_tool_progress` | `bool` | `true` | **Immediate pre-tool progress push**. Active only when AstrBot streaming is **off** and AstrBot reply content safety (`content_safety.also_use_in_response`) is **off**. Pushes up to 2 pre-tool lead-ins per turn, honors host `reply_with_quote`, and deduplicates them from the final answer. |
| `media_cache_max_files` | `int` | `400` | Max cached image files retained per cache scope (minimum `1`), evicted oldest-`mtime`-first. |
| `media_cache_max_bytes_mb` | `int` | `300` | Max disk budget in MiB for cached media (minimum `1`), evicted oldest-`mtime`-first. |

### Process Pool, Concurrency & Circuit Breaker (`pool_and_reliability`)

| Key | Type | Default | Description |
|---|---|---|---|
| `max_warm_processes` | `int` | `6` | Max warm processes cached by `(provider_id, session_id)` (minimum `1`). Evicts least-recently-used idle sessions when exceeded. |
| `max_turns_per_session` | `int` | `80` | Max completed turns per warm process (minimum `1`) before smoothly recycling into a fresh process on the next turn. |
| `idle_ttl_seconds` | `int` | `1800` | Seconds of inactivity before an idle warm process is reaped (30 minutes default; `0` disables idle TTL eviction). |
| `max_concurrent_requests` | `int` | `3` | Max concurrent `agy` CLI requests across the pool (minimum `1`) to protect host resources and reduce rate-limit spikes. |
| `empty_reply_retry` | `bool` | `true` | Performs at most 1 follow-up prompt when a stateful warm session returns an empty success body (never retries stateless calls, after streamed chunks, or on permission denials). |
| `rate_limit_cooldown_seconds` | `int` | `60` | Cooldown seconds after `429` / `quota` / `rate_limit` errors (minimum `0`). Requests fail fast without invoking CLI during cooldown. |
| `fatal_error_pause_seconds` | `int` | `600` | Pause seconds after fatal `403` / auth / account-suspended errors (minimum `0`). |

### Local Call Logs & Viewer (`call_log`)

Open **Permissions & capabilities** in a new call's details to see its policy name, source, revision and media and web permissions. Search restrictions show startup verification or a warm process recheck. Native MCP servers, Bridge candidates and the Agent allowlist reflect plugin configuration. The CLI does not expose the final tool definitions. Check the tool events below for observed calls and results.

- **Image counts** include direct and quoted images, history replayed in this request, deduplicated QQ forwards and images returned by Bridge tools. Received equals allowed plus blocked. Allowed counts include failed loads, which are also shown separately. These counts cannot confirm that the model read an image. Group captions and main replies are counted as separate requests.
- **Local logs** retain the policy name. When `call_log_record_tools` is off or a request is blocked before input, the snapshot omits tool names. Each list stores up to 64 names of up to 128 characters each.
- **Older records** retain their original count of image parts before rendering. The viewer never infers past decisions from the current policy.

| Key | Type | Default | Valid Range / Fallback | Description |
|---|---|---|---|---|
| `call_log_enabled` | `bool` | `false` | boolean | **Master switch**: when enabled, asynchronously persists `agy` CLI call details to `<plugin_data_dir>/logs/call_logs.db` (SQLite WAL) and starts the local read-only Web viewer. When disabled, **no database file is created/written and no port is bound**, with zero hot-path overhead. |
| `call_log_port` | `int` | `18765` | `1024..65535` (invalid falls back to `18765`) | Listening port for the local Web viewer. Bind address is hardcoded to `127.0.0.1` and never exposed on `0.0.0.0`. |
| `call_log_record_prompt` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records the exact full `agy stdin` prompt (unredacted) and a single-line preview. When `false`, prompt text is not stored (`stdin_prompt=None`, empty preview), keeping only character counts. |
| `call_log_record_response` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records the final response text, pre-tool progress segments, and a preview. When `false`, response text is not stored, keeping only character counts. |
| `call_log_record_tools` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records internal tool/MCP call traces (tool name, MCP server, state, argument/error detail, elapsed time) and `stderr` lines. When `false`, trace details and `stderr` are omitted while lightweight counters (`tool_call_count` / `tool_error_count`) are still kept. |
| `call_log_record_thinking` | `bool` | `true` | boolean | Sub-toggle (effective when `call_log_enabled=true`): records `thinking` / `reasoning` text emitted in the model stream. When `false`, thinking text is not persisted. |
| `call_log_record_raw_contexts` | `bool` | `false` | boolean | Sub-toggle (effective when `call_log_enabled=true`): additionally stores the normalized AstrBot `system_prompt` and full `messages` snapshot (images stored as metadata/truncated URL summaries without multi-MB base64 blobs). Disabled by default to save disk space. |
| `call_log_max_records` | `int` | `2000` | `>= 50` (invalid falls back to `2000`) | Maximum number of call log records retained in SQLite; oldest records are pruned automatically once exceeded. |
| `call_log_retention_days` | `int` | `14` | `>= 0` (invalid falls back to `14`; `0` disables age-based expiry) | Maximum retention age in days before old records are pruned automatically; `0` prunes strictly by `call_log_max_records`. |

Select **Blocked** in the viewer to find requests stopped before sending and group captions skipped by policy. Search for `search_init` to find search guard startup failures or `revision=3` to find records mentioning that revision. Blocked entries retain diagnostic metadata such as model, provider, reason, policy revision and timing. They omit session identifiers, chat content and CLI output even when raw context logging is enabled. They count toward total requests and are excluded from success rates, warm/cold metrics and average latency. Requests sent to the model that receive a normal reply keep their usual logging behavior.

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

See also: [Quick Start](getting-started.md) · [Commands Reference](commands.md) · [MCP Servers Guide](../../mcp_servers/README.md)
