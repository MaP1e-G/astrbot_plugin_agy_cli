"""The updater policy applies to the plugin's child processes only."""

import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agy_provider import search_guard
from agy_provider.cli_exec import build_subprocess_env
from tests.conftest import FakeAgyProcess
from tests.test_provider import _make_provider
from tests.test_runner import _success_events

FLAG = "AGY_CLI_DISABLE_AUTO_UPDATE"


@pytest.mark.parametrize("inherited", [None, "false", "true"])
def test_update_preference_keeps_host_environment(monkeypatch, inherited):
    if inherited is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, inherited)
    assert build_subprocess_env().get(FLAG) == "true"
    assert build_subprocess_env(disable_auto_update=False).get(FLAG) == inherited
    assert os.environ.get(FLAG) == inherited


async def test_update_preference_applies_to_models_chat_and_stateless(
    tmp_path, fake_process_factory, monkeypatch
):
    monkeypatch.delenv(FLAG, raising=False)
    models_env = []

    async def models(cmd, env, timeout):
        models_env.append(env.get(FLAG))
        return 0, "demo\tTest model", ""

    factory, spawned = fake_process_factory
    provider, store = _make_provider(
        tmp_path,
        {"id": "test", "model": "demo"},
        models_runner=models,
        process_factory=factory(lambda *_: FakeAgyProcess(scripted_turns=[_success_events("ok")])),
    )
    try:
        assert await provider.get_models() == ["demo"]
        await provider.text_chat(prompt="one", session_id="session")
        await provider.text_chat(prompt="caption", persist=False)
        store.update(replace(store.get(), disable_auto_update=False))
        assert await provider.get_models() == ["demo"]
        history = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "ok"}]
        await provider.text_chat(prompt="two", session_id="session", contexts=history)
        assert models_env == ["true", None]
        assert [kw["env"].get(FLAG) for _, kw, _ in spawned] == ["true", "true", None]
        assert FLAG not in os.environ
    finally:
        await provider.terminate()


def test_version_probe_uses_same_updater_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(search_guard, "WINDOWS", True)
    binary = tmp_path / "agy.exe"
    binary.write_bytes(b"stub")
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setattr(search_guard.shutil, "which", lambda _: str(binary))
    probes = []

    def version(cmd, **kwargs):
        probes.append(kwargs["env"].get(FLAG))
        return SimpleNamespace(returncode=0, stdout=b"1.5.30")

    monkeypatch.setattr(search_guard.subprocess, "run", version)
    for disabled in (True, True, False):
        search_guard.verified_executable(str(binary), disable_auto_update=disabled)
    assert probes == ["true", None]
