from __future__ import annotations

import abc
import asyncio
import importlib.util
import json
import logging
import sys
import types
from collections.abc import AsyncGenerator, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def _ensure_astrbot_stubs() -> None:
    """Install lightweight offline AstrBot 4.29.4 stubs only when astrbot is not importable."""
    if "astrbot" in sys.modules or importlib.util.find_spec("astrbot") is not None:
        return

    # Root package
    astrbot_pkg = types.ModuleType("astrbot")
    astrbot_pkg.__path__ = []  # type: ignore[attr-defined]
    astrbot_pkg.logger = logging.getLogger("astrbot")  # type: ignore[attr-defined]

    core_pkg = types.ModuleType("astrbot.core")
    core_pkg.__path__ = []  # type: ignore[attr-defined]
    core_pkg.logger = astrbot_pkg.logger  # type: ignore[attr-defined]

    # astrbot.core.exceptions
    exceptions_mod = types.ModuleType("astrbot.core.exceptions")

    class AstrBotError(Exception):
        pass

    class EmptyModelOutputError(AstrBotError):
        pass

    exceptions_mod.AstrBotError = AstrBotError  # type: ignore[attr-defined]
    exceptions_mod.EmptyModelOutputError = EmptyModelOutputError  # type: ignore[attr-defined]

    # astrbot.core.message.components & astrbot.api.message_components
    msg_pkg = types.ModuleType("astrbot.core.message")
    msg_pkg.__path__ = []  # type: ignore[attr-defined]
    components_mod = types.ModuleType("astrbot.core.message.components")

    class BaseMessageComponent:
        pass

    @dataclass
    class Plain(BaseMessageComponent):
        text: str
        convert: bool = True

    @dataclass
    class Image(BaseMessageComponent):
        file: str = ""
        url: str = ""

    @dataclass
    class Reply(BaseMessageComponent):
        id: str = ""

    components_mod.BaseMessageComponent = BaseMessageComponent  # type: ignore[attr-defined]
    components_mod.Plain = Plain  # type: ignore[attr-defined]
    components_mod.Image = Image  # type: ignore[attr-defined]
    components_mod.Reply = Reply  # type: ignore[attr-defined]

    api_comp_mod = types.ModuleType("astrbot.api.message_components")
    api_comp_mod.BaseMessageComponent = BaseMessageComponent  # type: ignore[attr-defined]
    api_comp_mod.Plain = Plain  # type: ignore[attr-defined]
    api_comp_mod.Image = Image  # type: ignore[attr-defined]
    api_comp_mod.Reply = Reply  # type: ignore[attr-defined]

    # astrbot.core.message.message_event_result
    mer_mod = types.ModuleType("astrbot.core.message.message_event_result")

    @dataclass
    class MessageChain:
        chain: list[Any] = field(default_factory=list)
        use_t2i_: bool | None = None
        use_markdown_: bool | None = None
        type: str | None = None

        def message(self, message: str) -> MessageChain:
            self.chain.append(Plain(message))
            return self

        def get_plain_text(self) -> str:
            return "".join(comp.text for comp in self.chain if isinstance(comp, Plain))

    mer_mod.MessageChain = MessageChain  # type: ignore[attr-defined]

    # astrbot.core.agent.message
    agent_pkg = types.ModuleType("astrbot.core.agent")
    agent_pkg.__path__ = []  # type: ignore[attr-defined]
    agent_msg_mod = types.ModuleType("astrbot.core.agent.message")

    @dataclass
    class ContentPart:
        type: str = "text"
        _no_save: bool = False

    @dataclass
    class TextPart(ContentPart):
        text: str = ""
        type: str = "text"

    @dataclass
    class ImageURLPart(ContentPart):
        image_url: dict[str, Any] = field(default_factory=dict)
        type: str = "image_url"

    @dataclass
    class ThinkPart(ContentPart):
        think: str = ""
        type: str = "think"

    @dataclass
    class Message:
        role: str
        content: Any = ""

    def is_checkpoint_message(msg: Any) -> bool:
        if isinstance(msg, dict):
            return msg.get("role") == "_checkpoint" or bool(msg.get("_checkpoint"))
        return getattr(msg, "role", None) == "_checkpoint" or bool(
            getattr(msg, "_checkpoint", False)
        )

    agent_msg_mod.ContentPart = ContentPart  # type: ignore[attr-defined]
    agent_msg_mod.TextPart = TextPart  # type: ignore[attr-defined]
    agent_msg_mod.ImageURLPart = ImageURLPart  # type: ignore[attr-defined]
    agent_msg_mod.ThinkPart = ThinkPart  # type: ignore[attr-defined]
    agent_msg_mod.Message = Message  # type: ignore[attr-defined]
    agent_msg_mod.is_checkpoint_message = is_checkpoint_message  # type: ignore[attr-defined]

    # astrbot.core.provider.entities
    provider_pkg = types.ModuleType("astrbot.core.provider")
    provider_pkg.__path__ = []  # type: ignore[attr-defined]
    entities_mod = types.ModuleType("astrbot.core.provider.entities")

    import enum

    class ProviderType(enum.Enum):
        CHAT_COMPLETION = "chat_completion"
        SPEECH_TO_TEXT = "speech_to_text"
        TEXT_TO_SPEECH = "text_to_speech"
        EMBEDDING = "embedding"
        RERANK = "rerank"
        DECISION = "decision"

    @dataclass
    class ProviderMeta:
        id: str
        model: str | None
        type: str
        provider_type: ProviderType = ProviderType.CHAT_COMPLETION

    @dataclass
    class ProviderMetaData(ProviderMeta):
        desc: str = ""
        cls_type: Any = None
        default_config_tmpl: dict | None = None
        provider_display_name: str | None = None

    @dataclass
    class TokenUsage:
        input_other: int = 0
        input_cached: int = 0
        output: int = 0

        @property
        def total(self) -> int:
            return self.input_other + self.input_cached + self.output

        @property
        def input(self) -> int:
            return self.input_other + self.input_cached

    class LLMResponse:
        context_token_usage: int | None = None

        def __init__(
            self,
            role: str,
            completion_text: str | None = None,
            result_chain: MessageChain | None = None,
            tools_call_args: list[dict[str, Any]] | None = None,
            tools_call_name: list[str] | None = None,
            tools_call_ids: list[str] | None = None,
            tools_call_extra_content: dict[str, dict[str, Any]] | None = None,
            reasoning_content: str | None = None,
            reasoning_signature: str | None = None,
            raw_completion: Any = None,
            is_chunk: bool = False,
            id: str | None = None,
            usage: TokenUsage | None = None,
        ) -> None:
            self.role = role
            self._completion_text = completion_text or ""
            self.result_chain = result_chain
            self.tools_call_args = tools_call_args or []
            self.tools_call_name = tools_call_name or []
            self.tools_call_ids = tools_call_ids or []
            self.tools_call_extra_content = tools_call_extra_content or {}
            self.reasoning_content = reasoning_content
            self.reasoning_signature = reasoning_signature
            self.raw_completion = raw_completion
            self.is_chunk = is_chunk
            self.id = id
            self.usage = usage
            if completion_text is not None:
                self.completion_text = completion_text

        @property
        def completion_text(self) -> str:
            if self.result_chain:
                return self.result_chain.get_plain_text()
            return self._completion_text

        @completion_text.setter
        def completion_text(self, value: str | None) -> None:
            if self.result_chain:
                self.result_chain.chain = [
                    c for c in self.result_chain.chain if not isinstance(c, Plain)
                ]
                self.result_chain.chain.insert(0, Plain(value or ""))
            else:
                self._completion_text = value or ""

    @dataclass
    class ProviderRequest:
        prompt: str | None = None
        session_id: str | None = ""
        image_urls: list[str] = field(default_factory=list)
        audio_urls: list[str] = field(default_factory=list)
        extra_user_content_parts: list[Any] = field(default_factory=list)
        func_tool: Any = None
        contexts: list[dict] = field(default_factory=list)
        system_prompt: str = ""
        conversation: Any = None
        tool_calls_result: Any = None
        model: str | None = None

    entities_mod.ProviderType = ProviderType  # type: ignore[attr-defined]
    entities_mod.ProviderMeta = ProviderMeta  # type: ignore[attr-defined]
    entities_mod.ProviderMetaData = ProviderMetaData  # type: ignore[attr-defined]
    entities_mod.TokenUsage = TokenUsage  # type: ignore[attr-defined]
    entities_mod.LLMResponse = LLMResponse  # type: ignore[attr-defined]
    entities_mod.ProviderRequest = ProviderRequest  # type: ignore[attr-defined]

    # astrbot.core.provider.register
    register_mod = types.ModuleType("astrbot.core.provider.register")
    provider_registry: list[ProviderMetaData] = []
    provider_cls_map: dict[str, ProviderMetaData] = {}

    def register_provider_adapter(
        provider_type_name: str,
        desc: str,
        provider_type: ProviderType = ProviderType.CHAT_COMPLETION,
        default_config_tmpl: dict | None = None,
        provider_display_name: str | None = None,
    ):
        def decorator(cls):
            if provider_type_name in provider_cls_map:
                raise ValueError(f"Duplicate provider adapter: {provider_type_name}")
            if default_config_tmpl is not None:
                default_config_tmpl.setdefault("type", provider_type_name)
                default_config_tmpl.setdefault("enable", False)
                default_config_tmpl.setdefault("id", provider_type_name)
            pm = ProviderMetaData(
                id="default",
                model=None,
                type=provider_type_name,
                desc=desc,
                provider_type=provider_type,
                cls_type=cls,
                default_config_tmpl=default_config_tmpl,
                provider_display_name=provider_display_name,
            )
            provider_registry.append(pm)
            provider_cls_map[provider_type_name] = pm
            return cls

        return decorator

    register_mod.provider_registry = provider_registry  # type: ignore[attr-defined]
    register_mod.provider_cls_map = provider_cls_map  # type: ignore[attr-defined]
    register_mod.register_provider_adapter = register_provider_adapter  # type: ignore[attr-defined]

    # astrbot.core.provider.provider
    provider_mod = types.ModuleType("astrbot.core.provider.provider")

    class AbstractProvider:
        def __init__(self, provider_config: dict) -> None:
            super().__init__()
            self.model_name = ""
            self.provider_config = provider_config

        def set_model(self, model_name: str) -> None:
            self.model_name = model_name

        def get_model(self) -> str:
            return self.model_name

        def meta(self) -> ProviderMeta:
            provider_type_name = self.provider_config["type"]
            meta_data = provider_cls_map.get(provider_type_name)
            if not meta_data:
                raise ValueError(f"Provider type {provider_type_name} not registered")
            return ProviderMeta(
                id=self.provider_config.get("id", "default"),
                model=self.get_model(),
                type=provider_type_name,
                provider_type=meta_data.provider_type,
            )

        async def test(self) -> None:
            return None

    class Provider(AbstractProvider, abc.ABC):
        def __init__(self, provider_config: dict, provider_settings: dict) -> None:
            super().__init__(provider_config)
            self.provider_settings = provider_settings

        @abc.abstractmethod
        def get_current_key(self) -> str:
            raise NotImplementedError

        def get_keys(self) -> list[str]:
            keys = self.provider_config.get("key", [""])
            return keys or [""]

        @abc.abstractmethod
        def set_key(self, key: str) -> None:
            raise NotImplementedError

        @abc.abstractmethod
        async def get_models(self) -> list[str]:
            raise NotImplementedError

        @abc.abstractmethod
        async def text_chat(
            self,
            prompt: str | None = None,
            session_id: str | None = None,
            image_urls: list[str] | None = None,
            audio_urls: list[str] | None = None,
            func_tool: Any = None,
            contexts: list[Any] | None = None,
            system_prompt: str | None = None,
            tool_calls_result: Any = None,
            model: str | None = None,
            extra_user_content_parts: list[Any] | None = None,
            tool_choice: str = "auto",
            request_max_retries: int | None = None,
            **kwargs: Any,
        ) -> LLMResponse:
            raise NotImplementedError

        async def text_chat_stream(
            self,
            prompt: str | None = None,
            session_id: str | None = None,
            image_urls: list[str] | None = None,
            audio_urls: list[str] | None = None,
            func_tool: Any = None,
            contexts: list[Any] | None = None,
            system_prompt: str | None = None,
            tool_calls_result: Any = None,
            model: str | None = None,
            extra_user_content_parts: list[Any] | None = None,
            tool_choice: str = "auto",
            request_max_retries: int | None = None,
            **kwargs: Any,
        ) -> AsyncGenerator[LLMResponse, None]:
            if False:
                yield LLMResponse(role="assistant")
            raise NotImplementedError

    provider_mod.AbstractProvider = AbstractProvider  # type: ignore[attr-defined]
    provider_mod.Provider = Provider  # type: ignore[attr-defined]

    # astrbot.api
    api_pkg = types.ModuleType("astrbot.api")
    api_pkg.__path__ = []  # type: ignore[attr-defined]
    api_pkg.logger = astrbot_pkg.logger  # type: ignore[attr-defined]
    api_pkg.AstrBotConfig = dict  # type: ignore[attr-defined]

    api_provider_mod = types.ModuleType("astrbot.api.provider")
    api_provider_mod.LLMResponse = LLMResponse  # type: ignore[attr-defined]
    api_provider_mod.Provider = Provider  # type: ignore[attr-defined]
    api_provider_mod.ProviderMetaData = ProviderMetaData  # type: ignore[attr-defined]
    api_provider_mod.ProviderRequest = ProviderRequest  # type: ignore[attr-defined]
    api_provider_mod.ProviderType = ProviderType  # type: ignore[attr-defined]
    api_provider_mod.register_provider_adapter = register_provider_adapter  # type: ignore[attr-defined]

    # astrbot.api.event & astrbot.api.star
    api_event_mod = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        def __init__(self, *, is_admin_flag: bool = True, message_str: str = "") -> None:
            self._is_admin = is_admin_flag
            self.message_str = message_str

        def is_admin(self) -> bool:
            return self._is_admin

        def plain_result(self, text: str) -> MessageChain:
            return MessageChain([Plain(text)])

    class _RegisteringGroupStub:
        def __init__(self, group_name: str, func: Any) -> None:
            self.group_name = group_name
            self.func = func
            self.subcommands: list[tuple[str, Any]] = []

        def command(self, sub_name: str):
            def deco(fn):
                self.subcommands.append((sub_name, fn))
                fn._agy_test_command = f"{self.group_name} {sub_name}"
                return fn

            return deco

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            return self.func(*args, **kwargs)

    class _FilterStub:
        @staticmethod
        def command_group(name: str):
            def deco(fn):
                return _RegisteringGroupStub(name, fn)

            return deco

        @staticmethod
        def command(name: str):
            def deco(fn):
                fn._agy_test_command = name
                return fn

            return deco

        @staticmethod
        def on_llm_request(*_args: Any, **_kwargs: Any):
            def deco(fn):
                return fn

            return deco

        on_agent_begin = on_llm_request
        event_message_type = on_llm_request
        on_waiting_llm_request = on_llm_request

        class EventMessageType:
            ALL = "all"

        @staticmethod
        def on_llm_response(*_args: Any, **_kwargs: Any):
            def deco(fn):
                return fn

            return deco

        @staticmethod
        def permission_type(perm: Any, raise_error: bool = True):
            del raise_error

            def deco(fn):
                perms = list(getattr(fn, "_agy_test_permissions", ()))
                perms.append(perm)
                fn._agy_test_permissions = tuple(perms)
                return fn

            return deco

        class PermissionType:
            ADMIN = "admin"
            MEMBER = "member"

    api_event_mod.AstrMessageEvent = AstrMessageEvent  # type: ignore[attr-defined]
    api_event_mod.filter = _FilterStub  # type: ignore[attr-defined]

    api_star_mod = types.ModuleType("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context: Any, config: dict | None = None) -> None:
            self.context = context
            self.config = config if config is not None else {}

    class StarTools:
        @staticmethod
        def get_data_dir(plugin_name: str = "astrbot_plugin_agy_cli") -> Path:
            return Path.cwd() / ".tmp_plugin_data" / plugin_name

    api_star_mod.Context = Context  # type: ignore[attr-defined]
    api_star_mod.Star = Star  # type: ignore[attr-defined]
    api_star_mod.StarTools = StarTools  # type: ignore[attr-defined]

    modules = {
        "astrbot": astrbot_pkg,
        "astrbot.core": core_pkg,
        "astrbot.core.exceptions": exceptions_mod,
        "astrbot.core.message": msg_pkg,
        "astrbot.core.message.components": components_mod,
        "astrbot.core.message.message_event_result": mer_mod,
        "astrbot.core.agent": agent_pkg,
        "astrbot.core.agent.message": agent_msg_mod,
        "astrbot.core.provider": provider_pkg,
        "astrbot.core.provider.entities": entities_mod,
        "astrbot.core.provider.register": register_mod,
        "astrbot.core.provider.provider": provider_mod,
        "astrbot.api": api_pkg,
        "astrbot.api.message_components": api_comp_mod,
        "astrbot.api.provider": api_provider_mod,
        "astrbot.api.event": api_event_mod,
        "astrbot.api.star": api_star_mod,
    }
    sys.modules.update(modules)


_ensure_astrbot_stubs()


class _FakeStreamReader:
    """Async line-oriented stream reader compatible with asyncio.StreamReader."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    def feed_line(self, line: str | bytes) -> None:
        data = line.encode("utf-8") if isinstance(line, str) else line
        if not data.endswith(b"\n"):
            data += b"\n"
        self._queue.put_nowait(data)

    def feed_json(self, obj: dict[str, Any]) -> None:
        self.feed_line(json.dumps(obj, ensure_ascii=False))

    def feed_eof(self) -> None:
        self._queue.put_nowait(None)

    async def readline(self) -> bytes:
        item = await self._queue.get()
        if item is None:
            return b""
        return item


class _FakeStreamWriter:
    """Async stdin writer recording written payloads."""

    def __init__(
        self,
        on_write: Callable[[bytes], None] | None = None,
    ) -> None:
        self.writes: list[bytes] = []
        self.closed = False
        self._on_write = on_write

    def write(self, data: bytes) -> None:
        if self.closed:
            raise BrokenPipeError("stdin is closed")
        self.writes.append(data)
        if self._on_write is not None:
            self._on_write(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


class FakeAgyProcess:
    """Programmable fake subprocess mimicking agy CLI stream-json I/O."""

    _next_pid = 90000

    def __init__(
        self,
        *,
        pid: int | None = None,
        on_stdin_line: Callable[[FakeAgyProcess, str], None] | None = None,
        scripted_turns: Iterable[Iterable[dict[str, Any] | str]] | None = None,
        stderr_lines: Iterable[str] = (),
        exit_code_on_close: int = 0,
    ) -> None:
        if pid is None:
            FakeAgyProcess._next_pid += 1
            pid = FakeAgyProcess._next_pid
        self.pid = pid
        self.returncode: int | None = None
        self.stdout = _FakeStreamReader()
        self.stderr = _FakeStreamReader()
        self._scripted_turns = list(scripted_turns or [])
        self._turn_idx = 0
        self._on_stdin_line = on_stdin_line
        self._exit_code_on_close = exit_code_on_close
        self._terminated_event = asyncio.Event()
        self.terminated = False
        self.killed = False
        self.stdin_lines: list[str] = []
        self.stdin = _FakeStreamWriter(on_write=self._handle_write)

        for line in stderr_lines:
            self.stderr.feed_line(line)

    def _handle_write(self, data: bytes) -> None:
        text = data.decode("utf-8", errors="replace")
        for line in text.splitlines():
            if not line.strip():
                continue
            self.stdin_lines.append(line)
            if self._on_stdin_line is not None:
                self._on_stdin_line(self, line)
            elif self._turn_idx < len(self._scripted_turns):
                events = self._scripted_turns[self._turn_idx]
                self._turn_idx += 1
                for ev in events:
                    if isinstance(ev, dict):
                        self.stdout.feed_json(ev)
                    else:
                        self.stdout.feed_line(ev)

    def emit_stdout_event(self, event: dict[str, Any] | str) -> None:
        if isinstance(event, dict):
            self.stdout.feed_json(event)
        else:
            self.stdout.feed_line(event)

    def emit_stderr_line(self, line: str) -> None:
        self.stderr.feed_line(line)

    def finish(self, returncode: int = 0) -> None:
        if self.returncode is None:
            self.returncode = returncode
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._terminated_event.set()

    def terminate(self) -> None:
        self.terminated = True
        self.finish(self._exit_code_on_close)

    def kill(self) -> None:
        self.killed = True
        self.finish(-9 if self._exit_code_on_close == 0 else self._exit_code_on_close)

    async def wait(self) -> int:
        await self._terminated_event.wait()
        return self.returncode if self.returncode is not None else 0


@pytest.fixture
def fake_process_factory():
    """Return a factory recording spawned commands and creating FakeAgyProcess instances."""
    spawned: list[tuple[list[str], dict[str, Any], FakeAgyProcess]] = []

    def _make(
        builder: Callable[[list[str], dict[str, Any]], FakeAgyProcess] | None = None,
    ):
        async def _factory(*cmd: str, **kwargs: Any) -> FakeAgyProcess:
            cmd_list = list(cmd)
            proc = builder(cmd_list, kwargs) if builder is not None else FakeAgyProcess()
            spawned.append((cmd_list, kwargs, proc))
            return proc

        return _factory

    return _make, spawned
