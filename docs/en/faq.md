<p align="center">
  <a href="../faq.md">中文</a> · <strong>English</strong> · <a href="../../README_en.md">Back to home</a>
</p>

# Frequently Asked Questions

[Setup](#setup) · [Blocked text messages](#search) · [Images and tools](#media) · [Cold starts](#cold) · [Logs and recovery](#logs)

If this is your first time configuring permissions for shared groups or open private chats, start with the [worked example](usage.md#bind). Menu labels below match AstrBot 4.30.3, and all `/agy` commands require an AstrBot administrator account.

<a id="setup"></a>
## Setup and bindings

### Why can my terminal list models while AstrBot cannot find `agy`?

First, make sure you run `agy --version` and `agy models` under the **same Windows account that runs AstrBot**. If your terminal lists models there, open the plugin settings (gear icon) under **Runtime & Model Defaults**, set `executable` to the absolute path of `agy.exe`, and save. After reload, run `/agy status` to confirm your target model loaded, then send a test text message.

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
| Missing model or unverified executable | Confirm an explicit model is configured and that you are running Windows `agy.exe` |
| Page access conflict | Under **Web & tools**, deny both **Web search** and **Web page access** |
| Sandbox or custom hook conflict | Search denial is not supported in this combination. Keep every protection your deployment requires and evaluate compatibility in an isolated test environment |
| `search_init` or startup verification timeout | Record the CLI version, requested model, and error reason; verify the actual startup model and workspace, then retry in a test chat |
| `cb=OPEN` | The circuit breaker tripped — investigate auth or rate-limit errors first, then wait for cooldown or run `/agy reset cb` |

Switching **Web search** back to **Inherit** re-enables native search, so only do that where web access is acceptable. Remember that disabling native search does not prevent already-approved third-party tools from making their own network requests. See [search restrictions](configuration.md#session-permissions).

<a id="media"></a>
## Images and tools

### Why did captioning work while the bot said it received no image?

When you send another image during generation, AstrBot 4.30.3 may append only a text marker such as `[图片]` to the main chat. The separate caption request can still receive the original. If the main call shows zero images received and zero blocked, resend the image after the bot finishes. The plugin asks the model to explain the missing image and avoid guessing file paths.

<a id="proactive-attachments"></a>
### How can I ask about a file without mentioning the bot?

When AstrBot chooses to reply proactively, the plugin can read a file, video or audio clip attached to that message or its direct quote, subject to the current policy.

- **Send together** if your app supports it. Include the attachment and the question in one message.
- **Send separately** by uploading the file first, then using Reply on that file to ask your question. This also works when the file alone did not start a conversation.

A separate question without a quote cannot select an earlier upload. If your platform provides only a filename, try quoting the file and mentioning the bot. The plugin leaves AstrBot’s wake rules unchanged.

### Should I resend a file after adding a follow-up?

If AstrBot accepts a text follow-up from the same sender, the plugin can keep the original attachments after verifying the conversation, sender and permissions. If the sender changes or the source cannot be verified, resend the file and question together after the reply.

### Why was there no progress message before a tool call?

Check that `send_pre_tool_progress` is enabled and both streaming and reply moderation are off. The model must write a lead-in before the tool call. For media and warm sessions with prior media, only complete short sentences that pass path checks can go out early. If a check fails or delivery times out, the text stays in the final reply.

### Why did Bridge tools disappear after someone joined the conversation?

The plugin checks the active conversation, sender and tool authorization for follow-ups. If a different sender joins the same generation or the sender cannot be verified, Bridge stays unavailable for the rest of that run. Send a new request after the reply to authorize tools for the current sender.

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

Yes. Try sending “Suggest a city” and adding “Somewhere by the sea” during the debounce window. Once the bot replies, ask “How cold is winter there?” If AstrBot combined the first two messages in one turn and the session, settings and history still match, the third message can reuse the process. Check the third call for a warm hit.

AstrBot includes temporary instructions with follow-ups. The plugin verifies the original messages before excluding temporary text from history comparisons. A discarded reply, an edit or a summary that changes the history still requires reloading the context.

<a id="input-limit"></a>
### How do I recover from oversized input and preserve my chat?

For `prompt_too_large`, check whether one long paste, forwarded thread or injected block caused the problem. Shorten that input first. If short replies also fail repeatedly, check for a history replay, including after a standby hit.

- **The session still works while warm.** Before reducing the window, ask for a brief handover with speaker names, key agreements, corrections and open questions. Save and review it, switch with `/new`, then provide the handover in the new chat.
- **The process is gone and the old conversation matters.** Switch with `/new` and bring over the essentials manually. Avoid `/reset` on the old chat. Check who shares a group session before switching.
- **You can give up the oldest rounds.** Try a [smaller context window](usage.md#long-chat). When summarization fails and usage remains too high, AstrBot 4.30.3 may remove older rounds without a new summary. If the latest round alone is too large, shorten it or start a new chat.

### Does a high token total in the call log trigger compression on the next turn?

Not necessarily. During a single reply, agy can read the same input across several tool calls. The log counts each read. When the plugin returns `context_token_usage = 0`, AstrBot 4.30.3 estimates context length from the messages it retains. This estimate excludes some internal CLI state. Compression still runs when the estimate reaches the threshold.

An existing chat may still trigger compression on the first turn after upgrading because AstrBot saved the previous total. Once AGY replies successfully and AstrBot saves the conversation, compare the call log with `Compress completed` entries in AstrBot to check for repeated summaries of short chats. You can keep your history and settings.

### Why reload context after compression?

AstrBot replaces part of the history with a summary. The old process still remembers the original text, which could influence later answers. The plugin checks the history prefix and can load the compressed context into a compatible blank process. Summary generation can also claim a compatible standby and releases it after use.

### How do I read Processes & timing?

An **agy checkpoint** badge means the CLI reported a terminal checkpoint state. Open the call to check the result. For example, “First checkpoint result 8.29s” means the plugin received the result about 8.29 seconds after the request started. `DONE / 8.13s` means the CLI reported a successful step lasting about 8.13 seconds. Do not add these times. A dash means no duration was reported. Check the step state for failures or cancellations.

This records only state and timing, even with tool traces disabled. Checkpoints do not increase tool counts. Token usage comes from the final CLI result. An AstrBot summary prompt or a change in history alone does not trigger the badge. Older calls and events without a terminal state have no checkpoint record.

Each bar shows elapsed time since the provider received this request, including session and concurrency waits. Do not add the bars together. TTFT marks the first response text. Thinking and tool events do not count as text. Tool duration covers only matched start and end events, counting overlap once. It is unavailable when tool traces are disabled.

Warm session explains whether history can be reused. Standby pool explains whether a compatible blank process was claimed. A prefix mismatch can therefore appear alongside a successful standby claim. Refill status describes scheduling. Check Processes for readiness. Older logs do not contain these fields.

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

This limit is a ceiling. Enable standby, save settings and check the startup list. With an empty list, the first successful real request triggers a refill. Connectivity tests and blocked requests do not count. Reopen Processes to refresh the snapshot.

If a request still starts cold, check the provider, profile, chat type, Bridge tools and effective permissions. A mismatch requires a fresh start. Another group may also have claimed the only matching process while its replacement is starting.

### Why does Task Manager show more than 6 processes when my limit is 6?

`max_warm_processes` caps cached warm sessions **per provider instance**. Multiple AGY provider instances, in-flight stateless requests, and MCP child processes all add to the OS process count. The plugin also counts the [global standby pool](usage.md#standby) separately.

### How can I reduce Windows console flashes?

The plugin enables `disable_auto_update` by default. Check that setting as well as the launch commands of any local MCP servers (for Python servers, try `pythonw.exe`). If you only use `agy` through this plugin, remember to run `agy update` in a terminal periodically.

See [troubleshooting details](getting-started.md#6-known-limitations-and-troubleshooting).

<a id="logs"></a>
## Logs and recovery

### How can I verify effective permissions while recording as little chat content as possible?

Follow this order so only permission metadata and counts are saved:

1. On the machine running AstrBot, open the plugin settings (gear icon) under **Local Call Log & Viewer**. **Turn off** prompt, response & pre-tool progress, tool & stderr, model thinking, and raw context snapshot recording **first**, then enable the master switch and save (the master switch defaults to off, but several content checkboxes start checked).
2. Run `/agy status` to see the `call_log` address and open [127.0.0.1:18765](http://127.0.0.1:18765/) locally if using the default port. If it reports `web failed`, check for port conflicts; if it reports `store failed`, check plugin data directory permissions and storage errors.
3. Send a non-sensitive test message and inspect **Permissions & capabilities** on the latest entry to verify the policy, revision, and image counts. With tool recording off, only counts are kept — turn it on temporarily only when debugging a specific tool call, then turn it back off.

> **Privacy note**: Logs can still contain policy names and diagnostics. Never expose the viewer to the public internet. When reporting issues, share versions, timestamps, error reasons, and redacted settings instead of full databases or raw chat logs.

### How do I recover damaged permission records?

1. **Preserve the current state first**: Back up both `permissions/` and `permissions.commit` together from the plugin data directory.
2. **If the UI reports it recovered from a verified backup**: Review the restored policies and bindings carefully, then click **Save** to commit them.
3. **If no verified backup was accepted**: Restore both `permissions/` and `permissions.commit` from the same earlier backup, then reload the plugin.

> **Warning**: Deleting all permission files and restarting looks like a fresh install and removes all restrictions. See [recovery details](configuration.md#session-permissions).

---

[Setup examples](usage.md) · [Configuration](configuration.md) · [Commands](commands.md)
