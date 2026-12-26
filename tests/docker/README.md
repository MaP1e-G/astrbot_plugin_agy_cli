# Linux Docker integration checks

For deployment, use the [setup guide](../../docs/en/getting-started.md#docker) or [中文手册](../../docs/getting-started.md#docker). This developer test creates two disposable containers in sequence with fresh data and sign-in volumes shared across recreation. It does not mount a user's AstrBot instance, publish ports or pull images.

## Build and run

Run `python -B tests/docker/build.py` in a Git checkout. The kit is built from **committed HEAD** including the test code. Uncommitted changes are excluded. Transfer the printed archive to the Linux Docker host, compare its SHA-256, extract into a fresh directory and enter the extracted folder. Use a trusted local Docker socket, GNU tar, Bash, Python 3, the local AstrBot image and a native Linux agy binary. Tested on x86_64 with agy 1.6.4 and the image's default UID 0.

For the offline and live modes, prepare a dedicated wheel directory for the image's Python 3.12 with `pytest==9.2.0`, `pytest-asyncio==1.5.0` and their dependencies. The containers use the image's existing runtime packages and install the test dependencies from local wheels only.

```bash
bash linux_l4.sh --check
export L4_IMAGE=soulter/astrbot:v4.30.5
export L4_AGY="$HOME/.local/bin/agy"
export L4_WHEELS="$(realpath ../l4-wheels)"
bash linux_l4.sh --offline
```

- `--check` verifies the local manifest only. This is the default.
- `--offline` disables container networking, verifies plugin loading and volume persistence, runs synthetic probes and collects the two live tests without executing them.
- `--auth` requires a terminal and network access. It checks sign-in and model discovery across recreation without the model tests. It does not need wheels.
- `--live` includes the sign-in checks and plans 18 Hydrogen Low requests across both phases. It consumes account quota. Run `bash linux_l4.sh --live` only when ready to authorize a test account. Each invocation starts with new volumes. Complete the first login privately. The rebuilt container must already be signed in.

## Reading the results

Check the final exit status and the ten sanitized rows in `l4-media-*.jsonl` for a complete live run. Both phases must pass the four-turn policy test and Bridge test. The CLI runs against synthetic media and a simulated host. Check dashboard interactions and delivery to real platforms separately.

| Probe | Required evidence |
| --- | --- |
| Original settings, old file | Explicit denial or a likely soft denial supported by both controls |
| Explicit deny rule, old file | A permission error associated with the target |
| Current file | A matching completed read, observed open and access, and the new marker in the reply |

The old file belongs to the first turn in the same container. A likely soft denial requires a successful response, a matching DONE, a fresh soft-denial log hint, a valid watch, no open or access and no old marker in the stream or reply. CLI logs are shared and inotify does not identify the process. These observations apply only to this test.

The probe scans up to 8 MiB of new CLI log data in 64 KiB chunks. If the snapshot exceeds this limit or ends early, `log_truncated` is true and the probe discards all log hints. A DONE event alone cannot establish a soft denial.

The script attempts cleanup even on failure. After an interruption, use the unique printed label with `docker ps -a --filter label=agy.l4=VALUE` and `docker volume ls --filter label=agy.l4=VALUE`. Remove only confirmed leftovers from your run. Keep sign-in volumes, authorization links, codes and raw logs private.
