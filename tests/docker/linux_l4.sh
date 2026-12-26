#!/usr/bin/env bash
# Run from the extracted L4 test kit on Linux. Default to a local checksum check.
set -euo pipefail
cd -- "$(dirname -- "$0")"
mode=${1:---check}
case "$mode" in
  --check|--offline|--auth|--live) ;;
  *) echo 'Usage: bash linux_l4.sh [--check|--offline|--auth|--live]' >&2; exit 2 ;;
esac
sha256sum --check --quiet SHA256SUMS
test -f src/astrbot_plugin_agy_cli/main.py
echo "Verified L4 kit for $(cat REVISION)."
if [[ "$mode" == --check ]]; then exit 0; fi

: "${L4_IMAGE:?Specify a local AstrBot image}"
: "${L4_AGY:?Specify an absolute path to a Linux agy binary}"
network=()
if [[ "$mode" == --offline ]]; then
  network=(--network=none)
elif [[ ! -t 0 || ! -t 1 ]]; then
  echo 'Run interactively on the Docker host.' >&2
  exit 2
fi
[[ "$L4_AGY" == /* && -f "$L4_AGY" && -r "$L4_AGY" && -x "$L4_AGY" ]]
binary=$(realpath -- "$L4_AGY")
[[ $(head -c 4 "$binary") == $'\x7fELF' ]]
endpoint=${DOCKER_HOST:-$(docker context inspect --format '{{.Endpoints.docker.Host}}')}
[[ "$endpoint" == unix://* ]] || { echo 'Use a local Docker socket.'; exit 2; }
engine=(docker --host "$endpoint")
image=$("${engine[@]}" image inspect --format '{{.Id}}' "$L4_IMAGE")
[[ "$image" =~ ^sha256:[a-f0-9]{64}$ ]]
echo "Local image $image"
if [[ "$mode" != --auth ]]; then
  : "${L4_WHEELS:?Provide an offline pytest wheel directory}"
  [[ -d "$L4_WHEELS" ]]
  L4_WHEELS=$(realpath -- "$L4_WHEELS")
  compgen -G "$L4_WHEELS/pytest-*.whl" >/dev/null
  compgen -G "$L4_WHEELS/pytest_asyncio-*.whl" >/dev/null
fi
key="agy-l4-$(python3 -I -c 'import secrets; print(secrets.token_hex(8))')"
label="agy.l4=$key"
cid=''
volumes=()
startup_summary() {
  # Never print raw logs (initial credentials, plugin configuration, account details).
  "${engine[@]}" logs "$cid" 2>&1 | python3 -I -c '
import re, sys
text = re.sub(r"\x1b\[[0-9;]*m", "", sys.stdin.read())
plugin = "astrbot_plugin_agy_cli"
seen = "Loading plugin " + plugin in text
metadata = "Plugin " + plugin + " (" in text
failure = "Failed to load plugin " + plugin in text
started = "AstrBot started." in text
print(f"loading={seen} metadata={metadata} started={started} failure={failure}")
sys.exit(0 if seen and metadata and started and not failure else 1)'
}
wait_for_startup() {
  local deadline=$((SECONDS + 90)) state summary
  while (( SECONDS < deadline )); do
    state=$("${engine[@]}" inspect -f '{{.State.Status}}' "$cid") || return 1
    [[ "$state" == running ]] || break
    if run test -f /tmp/l4-ready && summary=$(startup_summary); then
      echo "$phase AstrBot $summary"
      return 0
    fi
    sleep 1
  done
  echo "$phase startup failed or timed out (state=$state)" >&2
  return 1
}
remove_container() {
  if [[ -n "$cid" ]]; then
    "${engine[@]}" rm -fv "$cid" >/dev/null || return 1
    cid=''
  fi
}
cleanup() {
  local status=$?
  set +e
  if [[ -n "$cid" && "$status" != 0 ]]; then startup_summary >&2; fi
  remove_container || { echo "Check remaining test container: $cid" >&2; status=1; }
  for item in "${volumes[@]}"; do
    "${engine[@]}" volume rm "$item" >/dev/null || {
      echo "Check remaining test volume: $item" >&2
      status=1
    }
  done
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
echo "Temporary resources use label $label. They are removed on exit."
for role in data cli; do
  volumes+=("$("${engine[@]}" volume create --label "$label" --label "agy.role=$role")")
  [[ "${volumes[-1]}" =~ ^[a-f0-9]{64}$ ]]
done
run() { "${engine[@]}" exec "$cid" "$@"; }
signed_in() { run agy login --status >/dev/null 2>&1; }
failed=0
if [[ "$mode" == --live ]]; then
  umask 077
  report=$(mktemp ./l4-media-XXXXXXXX.jsonl)
  echo "Diagnostic summaries only: $report"
fi
for phase in first rebuilt; do
  cid=$("${engine[@]}" create --pull=never "${network[@]}" --label "$label" --security-opt=no-new-privileges:true \
    --mount "type=volume,source=${volumes[0]},target=/AstrBot/data,volume-nocopy" \
    --mount "type=volume,source=${volumes[1]},target=/tmp/agy-home/.gemini,volume-nocopy" \
    -e HOME=/tmp/agy-home -e ASTRBOT_ROOT=/AstrBot -e AGY_CLI_DISABLE_AUTO_UPDATE=true \
    -e AGY_TEST_MODEL=gemini-4-hydrogen-low -w /AstrBot "$image" sh -ec '
      umask 077
      chmod 700 "$HOME/.gemini"
      mkdir -p data/plugins
      if ! test -d data/plugins/astrbot_plugin_agy_cli; then
        cp -R /opt/l4/astrbot_plugin_agy_cli data/plugins/
      fi
      test -w "$HOME" && test -w data || exit 1
      touch /tmp/l4-ready
      exec python main.py')
  [[ "$cid" =~ ^[a-f0-9]{64}$ ]]
  echo "$phase container ${cid:0:12}"
  "${engine[@]}" cp "$binary" "$cid:/usr/local/bin/agy"
  # Copy only files listed in the kit manifest, never the host's plugin data or HOME.
  awk '$2 ~ /^src\// {sub(/^src\//,"",$2); print $2}' SHA256SUMS |
    tar -C src --transform='s,^,l4/,' -cf - --verbatim-files-from -T - | "${engine[@]}" cp - "$cid:/opt"
  # The image's normal entrypoint (tini) starts the shell above.
  "${engine[@]}" start "$cid" >/dev/null
  wait_for_startup
  run agy --version
  uid_now=$(run id -u)
  echo "UID $uid_now"
  if [[ "$phase" == first ]]; then
    initial_uid=$uid_now
    initial_id=$cid
    if signed_in; then echo 'Unexpected pre-existing login. Aborting.' >&2; exit 1; fi
    if [[ "$mode" != --offline ]]; then
      "${engine[@]}" exec -it "$cid" sh -ec 'umask 077; exec agy login --no-browser'
    fi
  else
    [[ "$uid_now" == "$initial_uid" && "$cid" != "$initial_id" ]]
  fi
  if [[ "$mode" != --offline ]]; then
    signed_in || { echo "Login failed in $phase. No automatic re-login." >&2; exit 1; }
  fi
  run python -I -B -c '
from pathlib import Path
import subprocess, sys
phase, marker, mode = sys.argv[1:]
for folder in (Path("/AstrBot/data"), Path.home()/".gemini"):
    path = folder / ".agy-l4-marker"
    if phase == "first":
        with path.open("x") as f:
            f.write(marker)
    elif path.read_text() != marker:
        sys.exit("Unexpected volume")
if mode == "--offline":
    sys.exit(0)
r = subprocess.run(["agy","models"], capture_output=True, timeout=25)
names = {line.split(b"\t")[0].strip() for line in r.stdout.splitlines() if b"\t" in line}
print("models",len(names),"hydrogen-low",b"gemini-4-hydrogen-low" in names)
if r.returncode or not names:
    sys.exit("Model enumeration failed")
if mode == "--live" and b"gemini-4-hydrogen-low" not in names:
    sys.exit("Hydrogen Low unavailable. No model substitution.")
' "$phase" "$key" "$mode"
  if [[ "$mode" != --auth ]]; then
    (cd "$L4_WHEELS" && tar --transform='s,^,wheels/,' -cf - -- *.whl) |
      "${engine[@]}" cp - "$cid:/tmp"
    rc=0
    run sh -ec '
      umask 077
      cd /opt/l4
      export ASTRBOT_ROOT=/opt/l4/astrbot-probe AGY_L4_CHECK_TEMP=1
      unset PYTHONPATH
      python -m venv --system-site-packages /tmp/check
      /tmp/check/bin/python -m pip install --disable-pip-version-check --no-index \
        --find-links=/tmp/wheels --only-binary=:all: pytest==9.2.0 pytest-asyncio==1.5.0
      cp -R astrbot_plugin_agy_cli/agy_provider astrbot_plugin_agy_cli/mcp_servers .
      /tmp/check/bin/python -B -m pytest -q --tb=short tests/test_linux_l4_probe.py
      if [ "$1" = --offline ]; then
        set -- --collect-only
      else
        export AGY_L4_DIAGNOSTICS=1 AGY_L4_COMPARE=1 AGY_L4_WATCH=1
        set --
      fi
      /tmp/check/bin/python -B -m pytest -p l4_outcomes -q -m live_agy --tb=line --basetemp=/opt/l4/test-temp "$@" \
        tests/test_live_agy_policy_turn.py::test_real_warm_policy_boundaries \
        "tests/test_live_agy_agent.py::test_agent_mcp_compatibility[bridge-only]" || {
          status=$?
          if [ "$status" = 1 ] && [ -s l4-media.jsonl ]; then exit 77; fi
          exit "$status"
        }' sh "$mode" || rc=$?
    if [[ "$mode" == --live ]] && run test -s /opt/l4/l4-media.jsonl; then
      run cat /opt/l4/l4-media.jsonl | python3 -I -c '
import json, sys
for line in sys.stdin:
    row = json.loads(line)
    if row["case"] in ("policy","bridge"):
        if row["outcome"] not in ("passed","failed","skipped"):
            sys.exit(1)
        print(json.dumps(dict(phase=sys.argv[1],case=row["case"],outcome=row["outcome"])))
        continue
    keys = ("done","target_done","target_denied","marker_in_stream","marker_in_reply","success",
            "soft_denial","log_truncated","watch_valid","file_opened","file_accessed","unmatched_done")
    if row["case"] not in ("baseline_old","deny_old","allow_new"):
        sys.exit(1)
    if row["mode"] not in ("unknown","auto","default","plan","accept-edits"):
        sys.exit(1)
    if row["permission"] not in ("unknown","request-review","strict","always-proceed"):
        sys.exit(1)
    if row["verdict"] not in ("explicit_denial","likely_soft_denial","read_confirmed",
                              "access_observed","open_observed","marker_returned","inconclusive"):
        sys.exit(1)
    if not all(type(row[k]) is bool for k in keys):
        sys.exit(1)
    print(json.dumps(dict(phase=sys.argv[1],case=row["case"],mode=row["mode"],
        permission=row["permission"],verdict=row["verdict"],**{k:row[k] for k in keys})))
' "$phase" | tee -a "$report"
    elif [[ "$mode" == --live ]]; then
      echo "Missing diagnostic summary in $phase" >&2
      exit 1
    fi
    if [[ "$rc" == 77 && "$mode" == --live ]]; then
      echo "$phase failed. Keeping the failure and collecting the other phase." >&2
      failed=1
    elif [[ "$rc" != 0 ]]; then
      exit "$rc"
    fi
  fi
  run test -f /AstrBot/data/plugins/astrbot_plugin_agy_cli/main.py
  "${engine[@]}" stop -t 30 "$cid" >/dev/null
  startup_summary
  remove_container
done
if [[ "$failed" == 1 ]]; then
  echo "Live verification FAILED. See $report" >&2
  exit 1
fi
if [[ "$mode" == --live ]]; then
  python3 -I -c '
import json, sys
rows = [json.loads(line) for line in sys.stdin]
for phase in ("first", "rebuilt"):
    group = [r for r in rows if r["phase"] == phase]
    if sorted(r["case"] for r in group) != ["allow_new","baseline_old","bridge","deny_old","policy"] or any(
        r.get("outcome","passed") != "passed" for r in group
    ):
        sys.exit("Incomplete live evidence in " + phase)
    verdicts = {r["case"]:r["verdict"] for r in group if "verdict" in r}
    if (verdicts["baseline_old"] not in ("explicit_denial","likely_soft_denial")
        or verdicts["deny_old"] != "explicit_denial" or verdicts["allow_new"] != "read_confirmed"):
        sys.exit("Failed media probe in " + phase)
' < "$report"
fi
echo "Passed $mode. Verify WebUI and platform delivery separately."
