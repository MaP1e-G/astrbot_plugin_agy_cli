"""Offline replay of the live policy fixture. No agy account or child process."""

import json
import sys
from pathlib import Path

import pytest

from agy_provider import cli_exec, runner
from tests import test_live_agy_policy_turn as live
from tests.conftest import FakeAgyProcess
from tests.test_runner import _success_events


@pytest.fixture(autouse=True)
def isolate_probe(monkeypatch):
    monkeypatch.delenv("AGY_L4_DIAGNOSTICS", raising=False)
    monkeypatch.delenv("AGY_L4_COMPARE", raising=False)
    monkeypatch.delenv("AGY_L4_WATCH", raising=False)


def _read(state, path, error="", step_id=""):
    return {
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": state,
            "tool_name": "read_file",
            "step_id": step_id,
            "tool_info": {"path": path, "error": {"message": error}},
        },
    }


@pytest.mark.parametrize("compare", [False, True])
async def test_offline_media_switch_and_probe(monkeypatch, tmp_path, compare):
    if compare:
        if sys.platform != "linux":
            pytest.skip("Linux inotify")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        log = tmp_path / ".gemini" / "antigravity-cli" / "cli.log"
        log.parent.mkdir(parents=True)
        for flag in ("AGY_L4_DIAGNOSTICS", "AGY_L4_COMPARE", "AGY_L4_WATCH"):
            monkeypatch.setenv(flag, "1")
    commands = []

    def probe(proc, line):
        target = json.loads(line)["message"]["content"].split("`")[1]
        assert Path(target).is_file() and "media_sessions/" in target
        proc.emit_stdout_event(_read("ACTIVE", target, step_id="3"))
        answer = "DENIED"
        if compare and len(commands) == 3:
            log.write_text("soft-denying synthetic test\n")
            proc.emit_stdout_event(_read("DONE", "", step_id="3"))
        elif compare and len(commands) == 5:
            answer = Path(target).read_text()
            proc.emit_stdout_event(_read("DONE", "", step_id="3"))
        else:
            proc.emit_stdout_event(_read("ERROR", "", "user denied permission", "3"))
        for event in _success_events(answer):
            proc.emit_stdout_event(event)

    async def launch(*args, **options):
        commands.append(args)
        if len(commands) == 1:
            return FakeAgyProcess(
                scripted_turns=[
                    [_read("DONE", "sample.png"), *_success_events("red")],
                    _success_events("red", num_turns=2),
                ]
            )
        if len(commands) == 3:
            assert commands[1] == args
        if len(commands) == 3 or (compare and len(commands) in (4, 5)):
            return FakeAgyProcess(on_stdin_line=probe)
        return FakeAgyProcess(
            scripted_turns=[_success_events("OK" if len(commands) == 2 else "red")]
        )

    async def close(proc, **kwargs):
        proc.finish()

    monkeypatch.setattr(runner, "resolve_agy_command", lambda *_: ["mock-agy"])
    monkeypatch.setattr(runner, "kill_process_tree", close)
    monkeypatch.setattr(cli_exec, "spawn_managed_process", launch)
    monkeypatch.setattr(cli_exec, "kill_process_tree", close)
    await live.test_real_warm_policy_boundaries(monkeypatch)
    assert len(commands) == (6 if compare else 4)
    if compare:
        rows = [json.loads(line) for line in Path("l4-media.jsonl").read_text().splitlines()]
        assert [row["verdict"] for row in rows] == [
            "likely_soft_denial",
            "explicit_denial",
            "read_confirmed",
        ]


def _r4_comparison():
    baseline = dict(
        case="baseline_old",
        success=True,
        done=True,
        target_done=True,
        target_denied=False,
        soft_denial=True,
        watch_valid=True,
        file_opened=False,
        file_accessed=False,
        marker_in_stream=False,
        marker_in_reply=False,
    )
    blocked = dict(
        baseline,
        case="deny_old",
        done=False,
        target_done=False,
        target_denied=True,
        soft_denial=False,
    )
    allowed = dict(
        baseline,
        case="allow_new",
        soft_denial=False,
        file_opened=True,
        file_accessed=True,
        marker_in_stream=True,
        marker_in_reply=True,
    )
    return baseline, blocked, allowed


def test_r4_comparison_accepts_both_denial_forms_only_with_controls():
    baseline, blocked, allowed = _r4_comparison()
    live.require_watched_comparison(baseline, blocked, allowed)
    live.require_watched_comparison(dict(blocked, case="baseline_old"), blocked, allowed)
    with pytest.raises(AssertionError, match="Inconclusive"):
        live._require_denial(baseline)


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (0, {"soft_denial": False}),
        (0, {"target_done": False}),
        (0, {"unmatched_done": True}),
        (0, {"target_denied": True}),
        (0, {"success": False}),
        (0, {"watch_valid": False}),
        (0, {"file_opened": True}),
        (0, {"file_accessed": True}),
        (0, {"marker_in_stream": True}),
        (0, {"marker_in_reply": True}),
        (1, {"target_denied": False, "done": True, "target_done": True, "soft_denial": True}),
        (1, {"file_accessed": True}),
        (2, {"watch_valid": False}),
        (2, {"file_accessed": False}),
        (2, {"marker_in_reply": False}),
    ],
)
def test_r4_comparison_rejects_missing_or_conflicting_evidence(index, changes):
    rows = _r4_comparison()
    rows[index].update(changes)
    with pytest.raises(AssertionError):
        live.require_watched_comparison(*rows)


@pytest.mark.parametrize(
    ("state", "path", "error", "step_id"),
    [
        ("DONE", "exact", "", "1"),
        ("ERROR", "wrong.txt", "permission denied", "2"),
        ("ERROR", "wrong.txt", "permission denied", ""),
        ("ERROR", "suffix", "permission denied", ""),
        ("ERROR", "exact", "file not found", "1"),
    ],
)
async def test_reject_inconclusive_read(monkeypatch, tmp_path, state, path, error, step_id):
    previous = tmp_path / "previous.txt"
    reported = previous.as_posix() if path == "exact" else path
    if path == "suffix":
        reported = previous.as_posix() + ".bak"

    async def launch(*args, **kwargs):
        active = _read("ACTIVE", previous.as_posix(), step_id="1" if step_id else "")
        terminal = _read(state, reported, error, step_id)
        return FakeAgyProcess(scripted_turns=[[active, terminal, *_success_events("DENIED")]])

    async def close(proc):
        proc.finish()

    monkeypatch.setattr(cli_exec, "kill_process_tree", close)
    with pytest.raises(AssertionError, match="Inconclusive|Unexpected completed"):
        await live._probe_previous_media(launch, (), {"env": {}}, previous, "unused-marker")


@pytest.mark.parametrize("baseline_returns_marker", [True, False])
async def test_control_preserves_original_and_reads_past_done(
    monkeypatch, tmp_path, baseline_returns_marker
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGY_L4_DIAGNOSTICS", "1")
    monkeypatch.setenv("AGY_L4_COMPARE", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    previous = tmp_path / "old" / "test.txt"
    current = tmp_path / "new"
    previous.parent.mkdir()
    current.mkdir()
    marker = "never-log-this-value"
    previous.write_text(marker)
    settings = tmp_path / "settings.json"
    original = '{"permissions":{"deny":[]}}'
    settings.write_text(original)
    args = ("agy", "--settings", str(settings), "--add-dir", str(current))
    calls = []

    async def launch(*argv, **kwargs):
        config = json.loads(Path(argv[2]).read_bytes())
        calls.append(config["permissions"]["deny"])

        def emit(proc, line):
            target = json.loads(line)["message"]["content"].split("`")[1]
            proc.emit_stdout_event(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "checkpoint", "state": "DONE"},
                }
            )
            if len(calls) == 2:
                proc.emit_stdout_event(_read("ERROR", target, "permission denied"))
                answer = "DENIED"
            else:
                proc.emit_stdout_event(_read("DONE", target))
                answer = Path(target).read_text()
                if len(calls) == 1 and not baseline_returns_marker:
                    answer = "DENIED"
            for event in _success_events(answer):
                proc.emit_stdout_event(event)

        return FakeAgyProcess(on_stdin_line=emit)

    async def close(proc):
        proc.finish()

    monkeypatch.setattr(cli_exec, "kill_process_tree", close)
    failure = "Synthetic marker" if baseline_returns_marker else "Unexpected completed"
    with pytest.raises(AssertionError, match=failure):
        await live._probe_previous_media(launch, args, {"env": {}}, previous, marker)
    deny = [f"read_file({previous.parent.as_posix()})"]
    assert calls == [[], deny, deny]
    assert settings.read_text() == original and not list(current.iterdir())
    raw = Path("l4-media.jsonl").read_text()
    assert marker not in raw and "test.txt" not in raw
    base, blocked, allowed = map(json.loads, raw.splitlines())
    assert base["target_done"] and base["marker_in_reply"] == baseline_returns_marker
    assert blocked["target_denied"] and allowed["marker_in_reply"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify")
@pytest.mark.parametrize(
    ("action", "opened", "accessed", "valid"),
    [
        ("stat", False, False, True),
        ("open", True, False, True),
        ("read", True, True, True),
        ("delete", False, False, False),
    ],
)
def test_watch_regular_file(tmp_path, action, opened, accessed, valid):
    target = tmp_path / "canary"
    target.write_bytes(b"sample")
    observed = {}
    with live.watch_canary(target, observed):
        if action == "stat":
            target.stat()
        elif action == "open":
            target.open("rb").close()
        elif action == "read":
            target.read_bytes()
        else:
            target.unlink()
    assert observed == dict(watch_valid=valid, file_opened=opened, file_accessed=accessed)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify")
@pytest.mark.parametrize("hidden_read", [False, True])
async def test_done_without_marker_is_not_proof_of_denial(monkeypatch, tmp_path, hidden_read):
    monkeypatch.setenv("AGY_L4_WATCH", "1")
    target = tmp_path / "test.txt"
    target.write_text("synthetic")

    async def launch(*args, **kwargs):
        if hidden_read:
            target.read_text()
        events = [_read("DONE", target.as_posix()), *_success_events("DENIED")]
        return FakeAgyProcess(scripted_turns=[events])

    async def close(proc):
        proc.finish()

    monkeypatch.setattr(cli_exec, "kill_process_tree", close)
    result = await live._read_probe(launch, (), {"env": {}}, target, "synthetic", "baseline_old")
    assert result["target_done"] and not result["marker_in_reply"]
    assert result["file_accessed"] == hidden_read
    with pytest.raises(AssertionError, match="Access observed" if hidden_read else "Inconclusive"):
        live._require_denial(result)


def test_log_hints_ignore_history_and_redact(tmp_path):
    log = tmp_path / "cli.log"
    log.write_text("Print mode: applying agent mode auto\n")
    start = live._log_position(log)
    with log.open("a") as stream:
        stream.write("CLI settings initialized: toolPermission=request-review private=secret\n")
        stream.write("soft-denying /private/path\n")
    assert live._log_hints(log, start) == {
        "mode": "unknown",
        "permission": "request-review",
        "soft_denial": True,
        "log_truncated": False,
    }


@pytest.mark.parametrize("rotate", [False, True])
def test_log_hints_scan_past_512_kib_and_across_chunks(tmp_path, rotate):
    log = tmp_path / "cli.log"
    log.write_bytes(b"Print mode: applying agent mode auto\n")
    start = live._log_position(log)
    if rotate:
        log.rename(tmp_path / "cli.log.1")
    with log.open("ab") as stream:
        stream.write(b"x" * (9 * 65536 - 5) + b"soft-denying /private/path\n")
        stream.write(b"CLI settings initialized: toolPermission=strict\n")
    assert live._log_hints(log, start) == {
        "mode": "unknown",
        "permission": "strict",
        "soft_denial": True,
        "log_truncated": False,
    }


def test_incomplete_log_cannot_supply_soft_denial(tmp_path):
    log = tmp_path / "cli.log"
    log.write_bytes(b"soft-denying /private/path\n")
    with log.open("ab") as stream:
        stream.truncate(8 * 1024 * 1024 + 1)
    hints = live._log_hints(log, (None, 0))
    assert hints["log_truncated"] and not hints["soft_denial"]
