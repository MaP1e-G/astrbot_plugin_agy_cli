<p align="center">
  <a href="../faq.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to home</a>
</p>

# Frequently Asked Questions

[Setup](#setup) · [Blocked text messages](#search) · [Images and tools](#media) · [Cold starts](#cold) · [Logs and recovery](#logs)

If this is your first time configuring permissions for shared groups or open private chats, start with the [worked example](usage.md#bind). Menu labels below match AstrBot 4.30.3, and all `/agy` commands require an AstrBot administrator account.

<a id="setup"></a>
## Setup and bindings

### Why can my terminal list models while AstrBot cannot find `agy`?

First, make sure you run `agy --version` and `agy models` under the **same account and runtime environment that start AstrBot**. If that terminal lists models, open the plugin settings (gear icon) under **Runtime & Model Defaults**, set `executable` to the binary's absolute path (use `(Get-Command agy.exe).Source` in Windows PowerShell or `command -v agy` on Linux), save, reload the plugin, and refresh the model list.

### The Linux desktop can chat, but SSH reports that I am signed out. Should I sign in again?

**No — keep your desktop session signed in and do not sign out to fix an SSH prompt.** In testing, SSH and desktop sessions for the same user can observe different sign-in states. Run `agy login --status` in a desktop terminal, then refresh models and send a test message in AstrBot; as long as the desktop session works, no re-authentication is needed (note that setting an absolute path only resolves executable discovery). See the [Linux desktop checks](getting-started.md#linux).

<a id="docker"></a>
### Why are models or sign-in missing after recreating the Docker container?

Run these checks on the Docker host for the [single-container example](getting-started.md#docker) (substitute your own container name if different):

```bash
docker exec astrbot-agy sh -c 'id -u && echo "$HOME" && command -v agy'
docker exec astrbot-agy agy login --status
docker exec astrbot-agy agy models
```

- **Executable not found**: Check the host binary path, execute permissions, and read-only mount, and make sure plugin settings use the container path (`/usr/local/bin/agy` or `auto`). A binary placed only with `docker cp` must be copied again after recreation or switched to a read-only bind mount.
- **Sign-in lost**: Compare the UID, `HOME`, and sign-in volume target before and after recreation. If plugin settings also disappeared, verify that `/AstrBot/data` still mounts the original data volume, and keep old volumes intact while troubleshooting.
- **Only the Observatory is unreachable**: Separate AstrBot WebUI (`6185`) from AGY Observatory (`18765`) — the Observatory listens only on container loopback by default. Administrators can run `/agy status` in chat to inspect service health, and should never expose conversation logs publicly.

### Why aren't permission policies in the plugin settings gear?

Permission policies live in the sidebar under **Extensions → AGY CLI**, not under the plugin gear. If you don't see that page:
1. Confirm the plugin is enabled, reload it, and refresh the WebUI.
2. If you installed via a Windows directory junction (`mklink /J`), note that **AstrBot 4.30.3 skips dashboard pages whose resolved path lies outside the plugins directory**. Disable the plugin, remove or move the junction out of the plugins folder (never install a ZIP on top of a junction), and install the ZIP into a regular directory instead.
3. On older AstrBot hosts showing a missing management API notice, see the [compatibility notes](configuration.md#session-permissions).

### Why is a capability blocked when Preview shows it as allowed?

Work through these three checks in order:
1. **Preview simulates your current draft**: Make sure **Policy** is set to **By binding** (picking a specific policy manually only simulates that policy) and verify the profile, actual model, and group vs. private chat type match reality.
2. **Unsaved changes or a new profile ID**: Confirm you clicked **Save all → Save** and reload the page to check bindings. Duplicating a profile or deleting and recreating it with the same name creates a new AstrBot profile ID, which must be bound again.
3. **Different mapping or model in practice**: Check **Manage session mappings**, then inspect the [actual call log](#logs). Image captioning, main chat, and fallback may use different providers, and model connectivity tests bypass session bindings altogether.

### Why can friends still send images when the fallback is text-only?

Because **direct bindings take priority over the fallback**, and each request uses only **one** policy — policies are not merged or stacked.

The fallback applies only to unbound profiles and requests whose origin cannot be identified (which can include direct calls from third-party plugins). To tighten every chat, review all direct bindings as well as the fallback. Also note that duplicating a policy does not copy its bindings, and you must remove every reference to a policy before deleting it.

<a id="search"></a>
## Why does even arithmetic fail with Text chat or Image chat?

Both templates disable native `agy` web search. Before sending your prompt, the plugin verifies that search denial can actually be enforced; if verification fails, it pauses that turn rather than silently allowing web search — even for a plain text math question.

Check AstrBot logs or filter the local call logs by **Blocked**, then match the reason below:

| Symptom or block reason | Check first |
| --- | --- |
| Missing model or unverified executable | Select an explicit model; use `agy.exe` on Windows, or on Linux point to the native ELF binary (or a symlink to it) and confirm the AstrBot account can **read and execute** the binary and execute Python |
| Page access conflict | Under **Web & tools**, deny both **Web search** and **Web page access** |
| Sandbox or custom hook conflict | Search denial is not supported in this combination. Keep every protection your deployment requires and evaluate compatibility in an isolated test environment |
| `search_init` or startup verification timeout | Record the CLI version, requested model, and error reason; verify the actual startup model and workspace, then retry in a test chat |
| `cb=OPEN` | The circuit breaker tripped — investigate auth or rate-limit errors first, then wait for cooldown or run `/agy reset cb` |

Switching **Web search** back to **Inherit** re-enables native search, so only do that where web access is acceptable. Remember that disabling native search does not prevent already-approved third-party tools from making their own network requests. See [search restrictions](configuration.md#session-permissions).

<a id="media"></a>
## Images and tools

### Why did captioning work while the bot said it received no image?

In AstrBot 4.30.3, if you send another image while the bot is still generating a reply, the main chat may receive only a text placeholder like `[图片]`, while the separate group caption request still gets the original image. Check **Permissions & capabilities** on the main chat call — if it shows 0 received and 0 blocked, simply wait for the bot to finish and resend the image (the plugin also instructs the model to explain the missing image rather than guess file paths).

<a id="onebot-media"></a>
### How do I test quoted images and voice messages in proactive OneBot v11 group replies?

Mention the bot once in a test group to establish an active conversation. With proactive replies enabled, send a picture or voice message containing a short code. **Quote your own message and add a plain question** such as “What was the code?” Leave out mentions and wake words. Quoting the bot itself may wake it directly.

| Symptom | What to check |
| --- | --- |
| No main chat call | AstrBot 4.30.5 checks proactive eligibility only for messages containing a top-level text, image or JSON segment. A voice clip, video or bare quote alone will not trigger this check. Check the probability, allowlist and the sender’s active conversation. |
| Only `[Image]` in the main chat | Compare current and historical image counts in Permissions & capabilities. Look for a `read_file` event for the current file. The plugin can restore a first-level quoted image only if the host prepared it in its temporary directory. Try quoting a new picture and mentioning the bot for comparison. |
| `Voice unavailable` | Check the AstrBot backend log. If it reports `ffmpeg not found`, run `ffmpeg -version` in a fresh terminal. After installing FFmpeg or updating PATH, exit AstrBot Desktop from the system tray and reopen it. Restarting only the backend can preserve the old PATH. |
| No attachment copy | Check whether the platform supplied a usable file or download URL. Expired links, bare filenames and audio conversion failures can all cause this. Keep the QQ data directory outside the bot’s read permissions. |

Restored images count toward the current turn’s image limit and follow its permissions. The plugin adds them only to the current AGY input. Quote the original again if a new session needs it.

<a id="proactive-attachments"></a>
### How can I ask about a file without mentioning the bot?

Whenever AstrBot triggers a built-in proactive group reply, the plugin handles files, videos, and audio **directly attached to** or **explicitly quoted by** that message according to your active policy:

- **When your client allows sending them together**: Attach the file and write your question in the same message (for example, “What is the short code in this file?”).
- **When QQ sends files as standalone messages**: Upload the file first, then use **Reply** on that file message to ask your question. You can ask this way even if uploading the file did not start a conversation; as long as the platform provides a valid attachment and file source that satisfy your permission, format, and size limits, the plugin will restore it.

Sending a separate question without quoting the file will not guess from recent uploads. If your platform exposes only a filename, try quoting the file and `@`-mentioning the bot. Whether proactive reply fires at all still follows AstrBot's own wake rules.

### Should I resend a file after adding a follow-up?

If the **same sender** adds a text follow-up and AstrBot merges it into the turn, the plugin keeps the original message's attachments after verifying the conversation, sender, and permissions — no need to resend. If a different person joins or provenance cannot be verified, wait for the turn to finish and resend the file and question together.

### Why was there no progress message before a tool call?

Check these three things:
1. Confirm `send_pre_tool_progress` is on and both AstrBot streaming and reply moderation are off.
2. Confirm the model actually wrote lead-in text before invoking the tool.
3. On media turns — or warm sessions that previously touched media — only **complete short sentences that pass path sanitization checks** are pushed early; if a check fails or sending times out, the text stays intact in the final reply.

### Why did Bridge tools disappear after someone else joined the conversation?

For follow-ups from the same sender, the plugin verifies the active conversation, sender, and turn authorization before keeping Bridge enabled. If a **different member** joins the same generation, or the follow-up sender cannot be verified, the plugin pauses Bridge for the rest of that run for safety. Once the reply finishes, send a fresh message to authorize tools for the current speaker.

### Why did the bot reply even though the log shows a blocked call?

AstrBot often sends a separate request to caption images for group chat context. If that caption request goes through AGY and the active policy denies images, the log can show a `caption_disabled` blocked entry — while the main chat request still answers the text message normally.

Compare the timestamps, models, and active policies of the two log entries. Also note that denying images in AGY only stops AGY from reading them; it does not remove captions already produced by another provider or descriptions already present in chat history.

### Why does one sent image show up as “4 received” in the log?

The **received** count includes **every image carried in that request, including historical images replayed with the conversation** — for example, 1 quoted image plus 3 earlier images in history totals 4.

Likewise, **allowed** only means the policy permitted the plugin to try loading those images — **images that fail to load are still counted as allowed**. Open **Image processing** to inspect sources and failure counts, and check the tool trace to see actual tool executions.

### Why can't Image chat or Web Q&A see my picture?

Run through these four checks:
1. Confirm the model supports vision and includes `image` in `modalities`.
2. Check that **Media & files → Images** is set to **Inherit** (note that **Web Q&A** denies images by default).
3. Check the per-turn image limit (leaving it blank inherits the global limit; to turn images off completely, select **Deny**).
4. Check the call log to see whether the image failed to download or load.

### Why is an allowlisted tool still unavailable?

First separate **native MCP servers** from **AstrBot Bridge tools**: for native MCP, check [server names and sources](../../mcp_servers/README.md); for AstrBot Bridge, check these three items:

1. Run `/agy tools` as an admin to inspect the catalog and block reasons. Remember that group chats require the main Bridge switch, the group switch, and the group allowlist; private chats use their own separate allowlist.
2. Check the model's `custom_extra_body`: omitting a list field inherits the global list, whereas an explicit `[]` clears it. On top of that, **Allow selected** in a policy intersects with that effective list.
3. **Stateless calls never attach the Bridge**; even on stateful calls, the host must still expose the tool and authorize the current speaker at call time.

> **Note**: What a model claims it can call in chat, what Preview lists as candidates, and what actually executes at runtime are three different things — rely on actual call logs to confirm execution.

<a id="cold"></a>
## Cold starts and Windows console flashes

### Can the next turn reuse a warm process after several quick messages?

Yes. For example, send “Suggest a city”, add “Somewhere by the sea” during the debounce window, and once the bot replies, ask “How cold is winter there?” As long as AstrBot merged the first two messages into one turn and the session, settings, and history didn't change, the third message can reuse the same process (shown as a warm hit in the call log).

AstrBot attaches temporary instructions to follow-up messages for that turn only; after verifying the original messages, the plugin strips those temporary hints when comparing history. However, if a generated reply was discarded or history was edited or summarized, the plugin still reloads context.

<a id="input-limit"></a>
### How do I recover from oversized input and preserve my chat?

Starting with **v1.4.2**, check **Input size** in call details first:

- **Recovered automatically**: If it shows omitted rounds and a successful write, [automatic cold-replay trimming](usage.md#long-chat) already handled the overflow — you can keep chatting without clearing history (AstrBot still holds the omitted turns; only the current `agy` process didn't receive them).
- **Still blocked (`prompt_too_large`)**: Check the block reason and section sizes shown there. Warm increments, captions, and ordinary summaries are never shortened automatically (oversized AstrBot built-in long-chat summaries use the separate [summary recovery flow](#summary-recovery) below); the plugin also stops if an older host lacks native main-chat metadata, round boundaries cannot be verified, or the protected system and current-turn content alone exceeds the limit.

When manual recovery is needed, compare the current-turn size against the history breakdown: shorten any oversized paste, forwarded thread, or injected block first. If short messages still fail repeatedly, check for a long history replay (including after a standby claim) and oversized persona, group context, or knowledge-base injections, then pick the path that fits:

- **The session still works while warm**: Before shrinking the context window, ask the bot for a short handover memo (keeping speaker names, key agreements, corrections, and open questions). Save and review it, switch with `/new`, and paste the handover into the new chat.
- **The warm process is gone, and you want to keep the old chat**: Switch with `/new` and bring over the essentials manually — avoid running `/reset` on the old chat. In a group chat, confirm who shares that session before switching.
- **You can drop the oldest rounds**: Follow [smaller context window settings](usage.md#long-chat) and retry. Note that if summarization fails and usage is still too high, AstrBot 4.30.3 may discard full older rounds without creating a new summary. If the latest round alone is too large, shorten it or start a new chat.

<a id="summary-recovery"></a>
### What does “AstrBot summary 1/2” mean?

This badge means AstrBot triggered long-chat history compression and the selected older messages were too large for a single ordinary write, so the plugin's **summary overflow recovery** stepped in. Once the plugin verifies the request comes from AstrBot's built-in compressor for a native main chat and would exceed the hard write limit (`180,000 B` UTF-8 body or `184,000 B` encoded NDJSON) even without images, it automatically handles the entire selected history using the **same summary model** — no new settings or AstrBot Core changes required. Normal chats, captions, third-party direct calls, and summaries that already fit keep their usual behavior.

- **1-call vs. 2-call flow, quota, and timeout**: Recovery uses only the text and existing captions delivered by AstrBot and **never reopens historical images or attachments** (so visual details from original images may be lost). If the cleaned text fits in one frame, recovery completes in 1 call (shown as `1/1`). Otherwise, the plugin splits at a complete turn boundary and runs two sequential calls: `1/2` writes a handover summary for the first half, and `2/2` combines that handover summary with the second half to produce the final summary. Each call consumes model quota independently, and both share a single total budget of up to **180 seconds** (or the model's own timeout, if shorter).
- **Why search, tools, and media are strictly disabled (and `search_*` blocks)**: To keep text inside old chat messages from triggering unintended lookups or tool calls, recovery runs in an isolated stateless process (leaving the main warm session untouched) with **web search, URL reading, native MCP, Bridge, and media access all disabled**. **Verified search denial is required even if the conversation normally allows search.** Running in CLI sandbox mode, using a custom workspace `.agents/hooks.json`, invoking `agy` through an unverifiable wrapper script, or running on an unsupported platform can therefore trigger a `search_*` refusal. To resolve this, use a directly verifiable official `agy` binary or pick another suitable summary model in AstrBot that is authorized to process those messages.
- **When recovery stops and what happens to chat history**: The plugin is fail-closed and **never returns a partial summary or edits AstrBot's stored history**. If more than two parts are needed, a single turn cannot fit, round boundaries cannot be verified, permissions change mid-run, the budget times out, or either request fails or returns empty, recovery stops cleanly without handing back an incomplete summary (and any immediate host text-only retry stops instead of rerunning recovery). AstrBot decides what happens next — whether to drop the oldest rounds and proceed, or report an error. You should still lower the [context window](usage.md#long-chat) while a long chat is healthy, and back up important history beforehand.
- **How to inspect recovery in the AGY Observatory**: The call list uses **AstrBot summary** (with `1/1`, or `1/2` and `2/2` during recovery) to separate host compression from **agy checkpoint** events. Inside call details, **Summary handling** shows whether the entry was `Standard summary`, `Host text-only retry`, `Overflow recovery · text only · tools disabled`, or `Summary recovery stopped`; for two-part recovery, match the **Summary operation ID** to compare latency and token usage between `1/2` and `2/2`. For privacy, recovery logs **omit prompts, responses, reasoning, and raw context snapshots**. Ordinary summaries still follow your existing logging toggles, and blocked calls keep only the source label and refusal details.

### Does a high token total in the call log mean compression runs next turn?

Not necessarily. Within one reply, `agy` can re-read the same input across multiple tool calls, and the call log totals every read.

Actual compression depends on AstrBot's estimate: when the plugin returns `context_token_usage = 0`, AstrBot 4.30.3 estimates context length from the messages it retains (excluding internal CLI state) and still compresses normally once the threshold is reached.

Conversations created before upgrading may still hold an older saved total and trigger compression on their first turn. Once AGY replies and AstrBot saves the session, compare the call log with `Compress completed` entries in AstrBot logs to verify short chats stop re-summarizing — no need to wipe history or change settings.

### Why reload context after compression?

Because AstrBot replaces part of the history with a summary while the old warm process still remembers the raw text, which could continue influencing later replies. When the plugin detects a history prefix mismatch, it loads the compressed context into a compatible blank process instead (summary generation itself can also claim a compatible standby process and release it afterward).

### How do I read Processes & timing?

Use **Processes & timing** to separate time spent in AstrBot from time spent on an individual provider call.

- **Event start to this call** shows how long AstrBot had been processing the message when it called AGY. This interval can include earlier plugin work, captioning and time in AstrBot's queue. If one message triggered several calls, [match them by event reference](#caption-calls).
- **agy checkpoint badge**: Shown in the call list when the CLI reports a terminal checkpoint state. Inside the details, “First checkpoint result 8.29s” means the plugin received that result ~8.29s after the request started, while `DONE / 8.13s` means the CLI reported the step succeeded in ~8.13s — **do not add these numbers** (`—` means no duration was reported; check the step state on failure or cancellation). This records only state and timing (available even with tool traces off), does not add to tool counts, and uses the final CLI token usage. An AstrBot summary prompt or history change alone does not add this badge, and older logs or events without a terminal state are not backfilled.
- **Timeline bars, TTFT, and tool duration**: Measured from when the plugin received the provider request, including session-lock and concurrency waits. Each bar shows **cumulative elapsed time from the start — do not add them together**. TTFT marks the first response text (thinking and tool events do not count). Tool duration covers only paired start/end events, counting overlaps once, and is omitted when tool traces are off.
- **Warm session, standby pool, and refill**: **Warm session** explains whether the previous process could continue, while **Standby pool** shows whether a compatible blank process was claimed — so a prefix mismatch and a standby claim can appear together. Refill status reflects scheduling only; check **Processes** for live readiness. Older logs do not backfill these fields.

### Why do cold starts still happen with an idle timeout of `0`?

`0` only disables timed idle eviction; other triggers still cause fresh process launches. Before adding RAM or raising pool limits, check the call type and cold-start reason in the call log:

| Log reason | What to check next |
| --- | --- |
| `stateless` | Independent calls such as image captioning never keep a warm session; a larger warm pool won't help |
| `no_warm_session` | Check whether it is the first turn, right after a reload, already evicted, or displaced by capacity pressure while switching chats |
| `max_turns_reached`, `process_dead` | Check the per-session turn cap or why the process exited; a longer idle timeout won't help |
| `config_changed`, `conversation_changed` | Check for recent model, policy, or conversation switches |
| `system_prompt_changed`, `prefix_mismatch` | Check for persona changes, rewritten history, or context compression — the CLI process's history diverged from AstrBot's |

Also keep in mind that `/agy reset` resets every managed instance and forces cold starts on the next turn; use `/agy status` when you only want to inspect state. See [suggested warm-session settings](usage.md#warm).

### Why are zero processes ready when my standby limit is 3?

That limit is only a ceiling — it doesn't automatically fill up on save:
- Make sure standby is enabled and saved, then check your startup list. When the startup list is empty, the pool waits until the **first successful real request** arrives before refilling on demand (connectivity tests and blocked requests do not trigger prewarming).
- The ready count is a snapshot captured when you opened the page — reopen **Processes** after a moment to refresh.

If a standby is ready yet a chat still starts cold, check the provider, profile, group/private chat type, Bridge tools, and effective permissions: any mismatch causes a normal cold start, or another group may have just claimed the only matching process while its replacement is still starting up.

### Why does Task Manager show more than 6 processes when my limit is 6?

`max_warm_processes` caps cached warm sessions **per provider instance**. Multiple AGY provider instances, in-flight stateless requests, and MCP child processes all add to the OS process count. The plugin also counts the [global standby pool](usage.md#standby) separately.

### How can I reduce Windows console flashes?

The plugin enables `disable_auto_update` by default. Check that setting as well as the launch commands of any local MCP servers (for Python servers, try `pythonw.exe`). If you only use `agy` through this plugin, remember to run `agy update` in a terminal periodically.

See [troubleshooting details](getting-started.md#6-known-limitations-and-troubleshooting).

<a id="logs"></a>
## Logs and recovery

### How can I verify effective permissions while recording as little chat content as possible?

Follow these steps to turn off chat content recording while keeping permissions, counts and diagnostics.

1. On the machine running AstrBot, open the plugin settings (gear icon) under **Local Call Log & Viewer**. **Turn off** prompt, response & pre-tool progress, tool & stderr, model thinking, and raw context snapshot recording **first**, then enable the master switch and save (the master switch defaults to off, but several content checkboxes start checked).
2. Run `/agy status` to see the `call_log` address and open [127.0.0.1:18765](http://127.0.0.1:18765/) locally if using the default port. If it reports `web failed`, check for port conflicts; if it reports `store failed`, check plugin data directory permissions and storage errors.
3. Send a non-sensitive test message and inspect **Permissions & capabilities** on the latest entry to verify the policy, revision, and image counts. With tool recording off, only counts are kept — turn it on temporarily only when debugging a specific tool call, then turn it back off.

> **Privacy note**: Logs can still contain policy names and diagnostics. Never expose the viewer to the public internet. When reporting issues, share versions, timestamps, error reasons, and redacted settings instead of full databases or raw chat logs.

<a id="session-observatory"></a>
### Why did my conversation switch processes?

Enable **Local Call Logs & Viewer** in the plugin settings and open [AGY Observatory](http://127.0.0.1:18765/) on the AstrBot host. You can turn off every content recording option before enabling logging to investigate retirements. If logging is already on, go straight to the viewer. Saving plugin settings reloads the plugin and rebuilds the warm pool.

| Question | Where to look |
| --- | --- |
| Why did this call need another process? | In **Calls**, open the call and find **Warm Session Trace**. Check the previous retirement, the reuse decision for this turn, and the standby result separately. Choose **View Session** to locate the event. |
| Which processes are available now? | **Processes** shows the latest snapshot of warm sessions, standby capacity, and circuit breakers. A dash means the value is unknown. To change prewarming settings, use **Extensions → AGY CLI → Process Management** in AstrBot. |
| When did the previous process leave the pool? | In **Sessions**, filter by provider and search by session suffix or reference. Events appear newest first. Choose **Back to latest** to resume tracking after reading history. An event links to a call only while that call is available. |

Suppose a warm process handled a call at noon, timed out at 2 pm, and a new standby process handled the next call at 4 pm. **The retirement is visible at 2 pm**, even before the next request. The timeline shows three events and the log counts two calls. A retirement adds no calls or tokens. For an unexpected exit, the timestamp shows when the plugin detected it.

### Why is a call or a previous retirement missing?

- **Check the session.** A conversation stays on one timeline across process changes within a provider. Different providers have separate timelines. Session suffixes can overlap and PIDs can be reused, so follow the link from the call when possible. Stateless captions and requests blocked by policy before sending create no warm session events.
- **Check for gaps.** A call may still be running. Refresh after it finishes. Older calls are never backfilled. Disabled logging, unexpected shutdowns, write failures, queue overload, and pruning can all leave gaps. “No verifiable retirement record” means there is too little evidence to identify a previous retirement. The session may still have been used before.
- **Check retention.** The defaults are 14 days, 2,000 calls, and 4,000 events. Each table is pruned independently by age and count. Setting retention days to `0` leaves both count limits in place. See [log settings](configuration.md).

**Redact screenshots before sharing.** The event table uses a stable session reference and a masked suffix of up to six characters. IDs of six characters or fewer are fully masked. The reference can link multiple requests. Call logs can still contain full session IDs, policy names, and any chat content you chose to record. Keep the database private and the viewer off the public internet.

**Upgrades and rollback**: The plugin adds an event table inside the existing `logs/call_logs.db`. Disabling logging stops writes and closes the listener while preserving existing data. Rolling back to `v1.4.1` or `v1.4.2` still reads and writes calls normally (older versions ignore the extra table, and events during a rollback are never backfilled) — no need to delete the database. For a backup, disable the plugin first and copy the entire `logs/` folder from the plugin data directory.

<a id="caption-calls"></a>
### How many calls did one image trigger, and where did the time go?

With v1.4.1 or later, [enable the local viewer](#logs) and send a test message.

**Do I need to patch AstrBot Core?** No. The plugin uses the active AstrBot message event and known captioning entry points to label calls that reach AGY. AstrBot controls when to generate captions, wait for earlier ones, skip duplicates or queue image messages. This update adds no Core settings. Some labels or references may be missing if your host version or another plugin changes how calls reach AGY.

Open the main chat call. Under **Processes & timing → Event reference (searchable)**, copy all 12 characters, for example `a1b2c3d4e5f6`. Clear any model, provider or status filters and paste the reference into the search box. Search ignores case and also matches ordinary text. Check the reference in each result to confirm which AGY calls came from the same AstrBot message event.

| List badge | What AstrBot uses the description for |
| --- | --- |
| Group caption | Adds an image description to group history. An ordinary group image can trigger this even without a direct question. |
| Chat fallback caption | Converts images in the current request to text for the chat model. |
| Quote caption | Describes an image in a quoted message. |

Suppose a group caption took 10 seconds, **Event start to this call** on the main chat call shows 12 seconds, and its TTFT is 4 seconds. The first response text appeared about **12 + 4 = 16 seconds** after the event started. If the caption finished within the first 12 seconds, adding its duration again would double-count it. Delivery to the chat app takes additional time.

- **Unset** describes the wake flag when group captioning started. AstrBot may still decide to reply proactively later.
- A shared reference identifies the event. To check whether both calls read the same image, use a non-sensitive test image and enable tool recording. Compare the `read_file` filenames and completion states under **Tools & MCP Trace** for both calls.
- If a call is missing, check that both requests went through this plugin. Blocked calls omit the reference. Older entries and calls without a valid AstrBot event may also lack it. Only recognized caption sources get badges. Older entries are never backfilled.

### How do I recover damaged permission records?

1. **Preserve the current state first**: Back up both `permissions/` and `permissions.commit` together from the plugin data directory.
2. **If the UI reports it recovered from a verified backup**: Review the restored policies and bindings carefully, then click **Save** to commit them.
3. **If no verified backup was accepted**: Restore both `permissions/` and `permissions.commit` from the same earlier backup, then reload the plugin.

> **Warning**: Deleting all permission files and restarting looks like a fresh install and removes all restrictions. See [recovery details](configuration.md#session-permissions).

---

[Setup examples](usage.md) · [Configuration](configuration.md) · [Commands](commands.md)
