import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_provider.permission_source import PermissionRuntime
from agy_provider.permission_store import PermissionStore
from agy_provider.permissions import decode_profiles
from tests.conftest import FakeAgyProcess
from tests.test_permissions import document
from tests.test_provider import _make_provider
from tests.test_runner import _success_events


def install(tmp_path, factory, rules):
    provider, store = _make_provider(
        tmp_path,
        {
            "id": "test",
            "model": "test",
            "custom_extra_body": {"enabled_mcp_servers": ["one", "two"]},
        },
        process_factory=factory,
    )
    policies = PermissionStore(tmp_path / "data")
    store.permissions = PermissionRuntime(policies, SimpleNamespace())
    update(policies, rules)
    return provider, policies


def update(store, rules):
    data = document(rules)
    data.update(revision=store.state.policies.revision, fallback_id="bound")
    store.save(decode_profiles(json.dumps(data)))


def process(*args):
    return FakeAgyProcess(
        scripted_turns=[_success_events("ok"), _success_events("ok", num_turns=2)]
    )


async def test_decision_reaches_settings_and_reuse(tmp_path, fake_process_factory):
    config = tmp_path / "ws/.agents/mcp_config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"mcpServers":{"two":{"command":"mock"}}}')
    factory, spawned = fake_process_factory
    provider, store = install(tmp_path, factory(process), {"read_url": False, "mcp_servers": []})
    try:
        await provider.text_chat(prompt="hi", session_id="test")
        cmd = spawned[0][0]
        settings = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())
        assert {"read_url(*)", "mcp(*)"} <= set(settings["permissions"]["deny"])
        update(store, {"read_url": False, "mcp_servers": [], "max_file_mb": 2})
        history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
        await provider.text_chat(prompt="next", session_id="test", contexts=history)
        assert len(spawned) == 1
        update(store, {"mcp_servers": ["two"]})
        history.extend(
            [{"role": "user", "content": "next"}, {"role": "assistant", "content": "ok"}]
        )
        chunks = [
            x
            async for x in provider.text_chat_stream(
                prompt="last", session_id="test", contexts=history
            )
        ]
        assert chunks[-1].completion_text == "ok"
        assert len(spawned) == 2
        cmd = spawned[1][0]
        allowed = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())["permissions"][
            "allow"
        ]
        assert "mcp(two/*)" in allowed and "mcp(one/*)" not in allowed
    finally:
        await provider.terminate()


async def test_unverified_search_and_broken_policy_never_spawn(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    provider, store = install(tmp_path, factory(process), {"search_web": False})
    try:
        result = await provider.text_chat(prompt="hi", session_id="test", permissions=None)
        assert "权限" in result.completion_text and not spawned
        await provider.test()
        assert len(spawned) == 1
        store.close()
        with pytest.raises(Exception, match="权限"):
            await provider.test()
        assert len(spawned) == 1
    finally:
        await provider.terminate()


async def test_images_after_policy_change(tmp_path, fake_process_factory, monkeypatch):
    from agy_provider.media import MediaCacheManager

    reads = []

    async def ingest(self, ref, **kwargs):
        reads.append(ref)

    monkeypatch.setattr(MediaCacheManager, "ingest", ingest)
    factory, spawned = fake_process_factory
    provider, store = install(tmp_path, factory(process), {"max_images_per_turn": 1})
    try:
        for rules in [None, {"enable_image_read": False}, {"max_images_per_turn": 1}]:
            if rules:
                update(store, rules)
            await provider.text_chat(prompt="look", image_urls=["a", "b"], session_id="test")
        assert reads == ["a", "a"]
        dirs = [args[args.index("--add-dir") + 1] for args, _, _ in spawned]
        assert len(set(dirs)) == 3
        assert "图片" in spawned[1][2].stdin_lines[0]
    finally:
        await provider.terminate()


@pytest.mark.parametrize("reply", ["", "我看不到这张图片，可以描述一下吗？"])
async def test_disabled_image_one_response_without_retry(tmp_path, fake_process_factory, reply):
    factory, spawned = fake_process_factory

    def answer(*args):
        return FakeAgyProcess(scripted_turns=[_success_events(reply), _success_events("retry")])

    provider, _ = install(tmp_path, factory(answer), {"enable_image_read": False})
    try:
        result = await provider.text_chat(prompt="look", image_urls=["private-ref"], session_id="s")
        assert result.completion_text == (reply or "当前会话未开放此功能，暂时无法完成该请求。")
        assert len(spawned) == len(spawned[0][2].stdin_lines) == 1
        assert "private-ref" not in spawned[0][2].stdin_lines[0]
    finally:
        await provider.terminate()


async def test_explicit_limits_stop_before_content_or_copy(tmp_path, monkeypatch):
    from agy_provider.attachments import TurnAttachmentManager
    from agy_provider.config import MultimodalAttachmentConfig

    async def unknown(*args):
        return None

    manager = TurnAttachmentManager(
        session_media_dir=tmp_path / "session",
        allowed_root=tmp_path,
        config=MultimodalAttachmentConfig(allowed_file_extensions=("md",)),
        duration_probe=unknown,
        strict_durations=frozenset({"video"}),
    )
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"0000ftypisom")
    assert "无法核验" in await manager.render("Video", str(video))
    assert not manager.turn_dir.exists()
    file = tmp_path / "hidden.txt"
    file.write_text("example")
    monkeypatch.setattr(manager, "_inspect", lambda *args: pytest.fail("format was excluded"))
    assert "格式" in await manager.render("File", str(file))
    assert manager.permission_denied and not manager.turn_dir.exists()


async def test_save_during_stream_is_effective_on_next_turn(tmp_path, fake_process_factory):
    import asyncio

    started = asyncio.Event()
    factory, spawned = fake_process_factory

    def pending(*_):
        return FakeAgyProcess(on_stdin_line=lambda *_: started.set())

    provider, store = install(tmp_path, factory(pending), {})

    async def stream():
        return [x async for x in provider.text_chat_stream(prompt="one", session_id="a")]

    task = asyncio.create_task(stream())
    try:
        await asyncio.wait_for(started.wait(), 4)
        update(store, {"search_web": False})
        for event in _success_events("first"):
            spawned[0][2].emit_stdout_event(event)
        chunks = await asyncio.wait_for(task, 4)
        assert chunks[-1].completion_text == "first"
        denied = await provider.text_chat(prompt="two", session_id="a")
        assert "权限" in denied.completion_text
        assert len(spawned) == len(spawned[0][2].stdin_lines) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await provider.terminate()


async def test_mcp_source_change_removes_approval(tmp_path, fake_process_factory):
    factory, spawned = fake_process_factory
    provider, store = install(tmp_path, factory(process), {})
    doc = document({"mcp_servers": ["one"]})
    doc.update(revision=store.state.policies.revision, fallback_id="bound")
    doc["profiles"][0]["sources"] = {"mcp_servers:one": "workspace"}
    store.save(decode_profiles(json.dumps(doc)))
    config = tmp_path / "ws" / ".agents" / "mcp_config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('{"mcpServers":{"one":{"command":"mock"}}}')
    try:
        for idx, allowed in enumerate((True, False)):
            if idx:
                other = tmp_path / "global_cfg" / "mcp_config.json"
                other.parent.mkdir(exist_ok=True)
                config.rename(other)
            await provider.text_chat(prompt=str(idx), session_id="chat")
            cmd = spawned[idx][0]
            settings = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())
            assert ("mcp(one/*)" in settings["permissions"]["allow"]) is allowed
    finally:
        await provider.terminate()
