<p align="center">
  <a href="../configuration.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to Home</a>
</p>

# Configuration Reference

`astrbot_plugin_agy_cli` has two configuration layers: **plugin-level global settings** (edited in AstrBot WebUI plugin settings, defined in `_conf_schema.json`) and **provider / per-model settings** (edited in AstrBot's Model Providers panel). Saving plugin settings triggers hot reload automatically without restarting AstrBot.

---

## 1. Plugin-Level Global Settings (All 18 Keys)

### Runtime & Model Defaults

| Key | Type | Default | Description |
|---|---|---|---|
| `executable` | `string` | `"auto"` | Path to the `agy` binary. `"auto"` probes `PATH` and Windows `%LOCALAPPDATA%\agy\bin\agy.exe`, or specify an absolute path. |
| `workspace_dir` | `string` | `""` | Fixed working directory (`cwd`) for `agy` subprocesses. Blank defaults to `<plugin_data_dir>/workspace`. Only `.media_cache` and `.agents` are allowed in the root; never point at AstrBot `data/` or business folders. |
| `default_effort` | `string` | `""` | Global default `--effort` tier: `""` (model default), `low`, `medium`, `high`, `xhigh`, or `max`. Automatically avoids conflicts with model-name suffixes and falls back if unsupported. |
| `agent` | `string` | `""` | Optional global `--agent` name passed to `agy`; overridable per model via `custom_extra_body.agent`. |

### Process Pool & Concurrency

| Key | Type | Default | Description |
|---|---|---|---|
| `max_warm_processes` | `int` | `6` | Max warm processes cached by `(provider_id, session_id)` (minimum `1`). Evicts least-recently-used idle sessions when exceeded. |
| `max_turns_per_session` | `int` | `80` | Max completed turns per warm process (minimum `1`) before smoothly recycling into a fresh process on the next turn. |
| `idle_ttl_seconds` | `int` | `1800` | Seconds of inactivity before an idle warm process is reaped (30 minutes default; `0` disables idle TTL eviction). |
| `max_concurrent_requests` | `int` | `3` | Max concurrent `agy` CLI requests across the pool (minimum `1`) to protect host resources and reduce rate-limit spikes. |

### Security Boundaries & MCP Permissions

| Key | Type | Default | Description |
|---|---|---|---|
| `enable_url_read` | `bool` | `true` | Allows `read_url(*)` in `--settings` when `true`; explicitly denies `read_url(*)` when `false`. Overridable per model via `custom_extra_body.enable_url_read`. |
| `sandbox` | `bool` | `false` | Passes `--sandbox` to `agy` CLI. Confirm your host supports `agy` native sandboxing before enabling. |
| `disable_slash_commands` | `bool` | `true` | Passes `--disable-slash-commands` to prevent user input or the model from triggering built-in CLI slash commands. |
| `enabled_mcp_servers` | `list[string]` | `[]` | Global default least-privilege MCP allowlist. Empty denies all MCP servers via `mcp(*)` for models without a per-model override; non-empty entries must be bare server IDs (e.g. `memewiki`, `google_lens`, or `<plugin-name>_<server-name>` for builtin plugin MCPs) with **no brackets or quotes**. Overridable per model via `custom_extra_body.enabled_mcp_servers`; to disable all MCP servers globally, also clear any non-empty per-model overrides. See [MCP Servers Guide](../../mcp_servers/README.md). |

### Circuit Breaker & Reliability

| Key | Type | Default | Description |
|---|---|---|---|
| `rate_limit_cooldown_seconds` | `int` | `60` | Cooldown seconds after `429` / `quota` / `rate_limit` errors (minimum `0`). Requests fail fast without invoking CLI during cooldown. |
| `fatal_error_pause_seconds` | `int` | `600` | Pause seconds after fatal `403` / auth / account-suspended errors (minimum `0`). |
| `empty_reply_retry` | `bool` | `true` | Performs at most 1 follow-up prompt when a stateful warm session returns an empty success body (never retries stateless calls, after streamed chunks, or on permission denials). |

### Media Cache & Interactive UX

| Key | Type | Default | Description |
|---|---|---|---|
| `media_cache_max_files` | `int` | `400` | Max cached image files retained per cache scope (minimum `1`), evicted oldest-`mtime`-first. |
| `media_cache_max_bytes_mb` | `int` | `300` | Max disk budget in MiB for cached media (minimum `1`), evicted oldest-`mtime`-first. |
| `send_pre_tool_progress` | `bool` | `true` | **Immediate pre-tool progress push**. Active only when AstrBot streaming is **off** and AstrBot reply content safety (`content_safety.also_use_in_response`) is **off**. Pushes up to 2 pre-tool lead-ins per turn, honors host `reply_with_quote`, and deduplicates them from the final answer. |

---

## 2. Provider & Per-Model Settings in AstrBot

| Field | Scope | Description |
|---|---|---|
| `model` | Per-model | Model slug passed to `agy --model`. Supports effort suffixes (`-low` / `-medium` / `-high` / `-xhigh` / `-max`). |
| `modalities` | Per-model | Clamped at runtime to V1-supported modalities (`["text", "image"]` or `["text"]`). Setting `["text"]` disables QQ forwarded-image downloads and original-image restoration while keeping text intact. |
| `proxy` | Provider | HTTP/HTTPS proxy URL (e.g. `http://127.0.0.1:7897`) injected into both `agy` subprocesses and the media downloader. |
| `timeout` | Provider | Total per-turn timeout in seconds (default `180`). |
| `custom_extra_body.effort` (or `reasoning_effort`) | Per-model | Overrides global `default_effort`. If the model slug also carries an effort suffix, the suffix is stripped cleanly before passing `--effort`. |
| `custom_extra_body.agent` | Per-model | Overrides global `agent`. |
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
| `provider_settings.streaming_response` | **Recommended: keep off (`false`)**. When enabled, AstrBot calls `text_chat_stream()`, which disables `send_pre_tool_progress` and streams raw chunks before full-reply path sanitization can run. |
| `content_safety.also_use_in_response` | When `true`, pre-tool progress push yields automatically so the full reply goes through AstrBot's `ResultDecorateStage` safety check. Input-only keyword filtering (`internal_keywords.enable`) does **not** disable pre-tool progress. |
| `platform_settings.reply_with_quote` | Pre-tool progress messages follow the host's quote-reply setting (fallback default `false`). |
| `provider_settings.image_compress_options.max_size` | AstrBot 4.30+ pre-compresses images to longest edge `1280` by default. This plugin safely restores uncompressed static originals from AstrBot `temp` (while keeping 3×3 animation montages), so tall screenshots remain crisp without raising the global cap. |

---

See also: [Quick Start](getting-started.md) · [Commands Reference](commands.md) · [MCP Servers Guide](../../mcp_servers/README.md)
