from __future__ import annotations

import copy
import inspect
import json
from dataclasses import fields
from pathlib import Path

import pytest
from astrbot.core.exceptions import EmptyModelOutputError

from agy_provider.config import (
    CONFIG_GROUPS,
    DEFAULT_CONFIG_TMPL,
    EFFORT_LEVELS,
    PROVIDER_TYPE_NAME,
    SUPPORTED_MODALITIES,
    AgyProviderError,
    PluginRuntimeConfig,
    RuntimeConfigStore,
    clamp_modalities,
    compute_config_sig,
    flatten_plugin_config,
    migrate_legacy_flat_config,
    migrate_legacy_plugin_config_file,
    prepare_provider_config,
    resolve_cli_model_and_effort,
    resolve_effective_provider_options,
    strip_model_effort_suffix,
)


def test_constants_and_error_hierarchy() -> None:
    assert PROVIDER_TYPE_NAME == "agy_cli_chat_completion"
    assert SUPPORTED_MODALITIES == ("text", "image")
    assert EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")

    assert DEFAULT_CONFIG_TMPL["type"] == "agy_cli_chat_completion"
    assert DEFAULT_CONFIG_TMPL["provider_type"] == "chat_completion"
    assert DEFAULT_CONFIG_TMPL["model"] == ""
    assert DEFAULT_CONFIG_TMPL["modalities"] == ["text", "image"]
    assert DEFAULT_CONFIG_TMPL["enable"] is True
    assert DEFAULT_CONFIG_TMPL["timeout"] == 180
    assert DEFAULT_CONFIG_TMPL["proxy"] == ""
    assert DEFAULT_CONFIG_TMPL["custom_extra_body"] == {}

    err = AgyProviderError("boom")
    assert isinstance(err, RuntimeError)
    assert not isinstance(err, EmptyModelOutputError)


def test_plugin_runtime_config_matches_schema_defaults() -> None:
    schema_path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    guide = schema.pop("dashboard_guide")
    assert len(guide["items"]) == 3
    for entry in guide["items"].values():
        assert entry["readonly"] and entry["options"] == [entry["default"]]
    assert list(schema) == list(CONFIG_GROUPS)
    assert "agent" not in schema["cli_runtime"]["items"]
    assert schema["cli_runtime"]["items"]["disable_auto_update"]["default"] is True

    flattened_specs: dict[str, dict[str, object]] = {}
    nested_defaults: dict[str, dict[str, object]] = {}
    for group_name, group_spec in schema.items():
        assert group_spec["type"] == "object"
        assert isinstance(group_spec.get("description"), str) and group_spec["description"].strip()
        assert isinstance(group_spec.get("hint"), str) and group_spec["hint"].strip()
        items = group_spec.get("items")
        assert isinstance(items, dict)
        assert tuple(items) == CONFIG_GROUPS[group_name]
        nested_defaults[group_name] = {}
        for key, spec in items.items():
            assert key not in flattened_specs, f"Duplicate schema key across groups: {key}"
            flattened_specs[key] = spec
            nested_defaults[group_name][key] = copy.deepcopy(spec["default"])

    cfg = PluginRuntimeConfig.from_mapping(None)
    assert set(flattened_specs) == {field.name for field in fields(cfg)}
    for key, spec in flattened_specs.items():
        actual = getattr(cfg, key)
        if isinstance(spec["default"], list):
            assert list(actual) == spec["default"]
        else:
            assert actual == spec["default"]

    assert PluginRuntimeConfig.from_mapping(nested_defaults) == cfg


@pytest.mark.parametrize(
    ("values", "warm", "prewarm"),
    [
        ({}, 7200, 0),
        ({"idle_ttl_seconds": 1800}, 1800, 0),
        ({"prewarm_idle_ttl_seconds": 7200}, 7200, 7200),
        ({"idle_ttl_seconds": 0, "prewarm_idle_ttl_seconds": 600}, 0, 600),
        ({"idle_ttl_seconds": 60, "prewarm_idle_ttl_seconds": "0"}, 60, 0),
        ({"idle_ttl_seconds": 0, "prewarm_idle_ttl_seconds": 0}, 0, 0),
        ({"idle_ttl_seconds": -1, "prewarm_idle_ttl_seconds": -1}, 7200, 0),
    ],
)
def test_independent_process_idle_deadlines(values, warm, prewarm) -> None:
    cfg = PluginRuntimeConfig.from_mapping({"pool_and_reliability": values})
    assert cfg == PluginRuntimeConfig.from_mapping(values)
    assert cfg.idle_ttl_seconds == warm
    assert cfg.prewarm_idle_ttl_seconds == prewarm
    assert cfg.idle_deadline(42.5) == (42.5 + warm if warm else None)
    assert cfg.idle_deadline(42.5, prewarm=True) == (42.5 + prewarm if prewarm else None)


def test_plugin_runtime_config_grouped_and_mixed_mappings(tmp_path: Path) -> None:
    grouped = {
        "cli_runtime": {
            "executable": "  /opt/agy/bin/agy  ",
            "workspace_dir": f" {tmp_path} ",
            "default_effort": "xhigh",
            "disable_auto_update": False,
            "agent": "planner",
        },
        "security_and_mcp": {
            "enable_url_read": False,
            "enabled_mcp_servers": ["memewiki", "google_lens"],
            "disable_slash_commands": False,
            "sandbox": True,
        },
        "mcp_bridge": {
            "bridge_enabled": True,
            "enabled_bridge_tools": ["get_weather"],
            "bridge_allow_group_chat": True,
            "enabled_group_bridge_tools": ["get_group_message_history"],
            "bridge_tool_timeout_seconds": 90,
        },
        "interaction_and_media": {
            "send_pre_tool_progress": False,
            "media_cache_max_files": 120,
            "media_cache_max_bytes_mb": 64,
        },
        "pool_and_reliability": {
            "max_warm_processes": 4,
            "max_turns_per_session": 30,
            "idle_ttl_seconds": 600,
            "max_concurrent_requests": 2,
            "empty_reply_retry": False,
            "rate_limit_cooldown_seconds": 30,
            "fatal_error_pause_seconds": 300,
        },
        "call_log": {
            "call_log_enabled": True,
            "call_log_port": 19001,
            "call_log_record_prompt": False,
            "call_log_record_response": False,
            "call_log_record_tools": False,
            "call_log_record_thinking": False,
            "call_log_record_raw_contexts": True,
            "call_log_max_records": 500,
            "call_log_retention_days": 7,
        },
    }
    cfg = PluginRuntimeConfig.from_mapping(grouped)
    assert cfg.executable == "/opt/agy/bin/agy"
    assert cfg.workspace_dir == str(tmp_path)
    assert cfg.default_effort == "xhigh"
    assert not hasattr(cfg, "agent")
    assert cfg.enable_url_read is False
    assert cfg.enabled_mcp_servers == ("memewiki", "google_lens")
    assert cfg.disable_slash_commands is False
    assert cfg.disable_auto_update is False
    assert cfg.sandbox is True
    assert cfg.bridge_enabled is True
    assert cfg.enabled_bridge_tools == ("get_weather",)
    assert cfg.bridge_allow_group_chat is True
    assert cfg.enabled_group_bridge_tools == ("get_group_message_history",)
    assert cfg.bridge_tool_timeout_seconds == 90
    assert cfg.send_pre_tool_progress is False
    assert cfg.media_cache_max_files == 120
    assert cfg.media_cache_max_bytes_mb == 64
    assert cfg.max_warm_processes == 4
    assert cfg.max_turns_per_session == 30
    assert cfg.idle_ttl_seconds == 600
    assert cfg.max_concurrent_requests == 2
    assert cfg.empty_reply_retry is False
    assert cfg.rate_limit_cooldown_seconds == 30
    assert cfg.fatal_error_pause_seconds == 300
    assert cfg.call_log_enabled is True
    assert cfg.call_log_port == 19001
    assert cfg.call_log_record_prompt is False
    assert cfg.call_log_record_response is False
    assert cfg.call_log_record_tools is False
    assert cfg.call_log_record_thinking is False
    assert cfg.call_log_record_raw_contexts is True
    assert cfg.call_log_max_records == 500
    assert cfg.call_log_retention_days == 7

    # Grouped keys win over legacy flat keys; absent grouped keys fall back to flat keys.
    mixed = {
        "default_effort": "low",
        "sandbox": True,
        "cli_runtime": {"default_effort": "high"},
    }
    flat = flatten_plugin_config(mixed)
    assert flat["default_effort"] == "high"
    assert flat["sandbox"] is True


def test_migrate_legacy_flat_config_and_file_roundtrip(tmp_path: Path) -> None:
    legacy = {
        "executable": "C:/agy/agy.exe",
        "enabled_mcp_servers": ["memewiki"],
        "bridge_enabled": True,
        "enabled_bridge_tools": ["web_search"],
        "send_pre_tool_progress": False,
        "max_warm_processes": 8,
        "call_log_enabled": True,
        "call_log_port": 18888,
        "custom_unmanaged_key": "keep_me",
    }

    migrated, changed = migrate_legacy_flat_config(legacy)
    assert changed is True
    assert migrated["cli_runtime"] == {"executable": "C:/agy/agy.exe"}
    assert migrated["security_and_mcp"] == {"enabled_mcp_servers": ["memewiki"]}
    assert migrated["mcp_bridge"] == {
        "bridge_enabled": True,
        "enabled_bridge_tools": ["web_search"],
    }
    assert migrated["interaction_and_media"] == {"send_pre_tool_progress": False}
    assert migrated["pool_and_reliability"] == {"max_warm_processes": 8}
    assert migrated["call_log"] == {"call_log_enabled": True, "call_log_port": 18888}
    assert migrated["custom_unmanaged_key"] == "keep_me"
    for flat_key in (
        "executable",
        "enabled_mcp_servers",
        "bridge_enabled",
        "send_pre_tool_progress",
        "max_warm_processes",
        "call_log_enabled",
    ):
        assert flat_key not in migrated

    # Idempotent on already-grouped data
    migrated_again, changed_again = migrate_legacy_flat_config(migrated)
    assert changed_again is False
    assert migrated_again == migrated

    # Preserve explicit grouped value over conflicting legacy top-level key
    partial = {
        "call_log_port": 19999,
        "call_log": {"call_log_port": 18777},
    }
    merged, partial_changed = migrate_legacy_flat_config(partial)
    assert partial_changed is True
    assert merged == {"call_log": {"call_log_port": 18777}}

    # On-disk atomic migration roundtrip and safety on missing/corrupt files
    missing = tmp_path / "missing.json"
    assert migrate_legacy_plugin_config_file(missing) is False
    assert not missing.exists()

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    assert migrate_legacy_plugin_config_file(corrupt) is False

    cfg_file = tmp_path / "astrbot_plugin_agy_cli_config.json"
    cfg_file.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8-sig")
    assert migrate_legacy_plugin_config_file(cfg_file) is True
    assert migrate_legacy_plugin_config_file(cfg_file) is False

    disk_data = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert PluginRuntimeConfig.from_mapping(disk_data) == PluginRuntimeConfig.from_mapping(legacy)


@pytest.mark.parametrize(
    "legacy",
    [
        {"agent": "old-name"},
        {"cli_runtime": {"agent": "old-name"}},
        {"agent": "old-name", "cli_runtime": {"agent": "other-name"}},
    ],
)
def test_remove_old_global_agent_before_host_load(tmp_path, caplog, legacy):
    path = tmp_path / "config.json"
    original = {**legacy, "default_effort": "high", "other": {"agent": "unrelated"}}
    path.write_text(json.dumps(original), encoding="utf8")
    assert migrate_legacy_plugin_config_file(path)
    assert not migrate_legacy_plugin_config_file(path)
    data = json.loads(path.read_text(encoding="utf8"))
    assert data == {"cli_runtime": {"default_effort": "high"}, "other": {"agent": "unrelated"}}
    assert caplog.text.count("cli_runtime.agent") == 1
    assert "old-name" not in caplog.text and "other-name" not in caplog.text


def test_removed_agent_blank_values_are_quiet(tmp_path, caplog):
    path = tmp_path / "config.json"
    path.write_text('{"cli_runtime":{"agent":""}}', encoding="utf8")
    assert migrate_legacy_plugin_config_file(path)
    assert json.loads(path.read_text(encoding="utf8")) == {"cli_runtime": {}}
    assert not migrate_legacy_plugin_config_file(path)
    prepare_provider_config({"custom_extra_body": {"agent": "  "}})
    assert "cli_runtime.agent" not in caplog.text
    assert "custom_extra_body.agent" not in caplog.text


def test_plugin_runtime_config_coercion_and_validation(tmp_path: Path) -> None:
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "executable": "  /usr/local/bin/agy  ",
            "workspace_dir": f"  {tmp_path}  ",
            "default_effort": "HIGH",
            "agent": "  helper  ",
            "max_warm_processes": "10",
            "max_turns_per_session": 0,  # invalid (<1) -> default
            "idle_ttl_seconds": -5,  # invalid (<0) -> default
            "max_concurrent_requests": True,  # bool must not coerce as int 1
            "enable_url_read": "false",
            "sandbox": "true",
            "disable_slash_commands": "0",
            "enabled_mcp_servers": [" google_lens ", "", "memewiki", "google_lens"],
            "rate_limit_cooldown_seconds": "45",
            "fatal_error_pause_seconds": "900",
            "media_cache_max_files": "200",
            "media_cache_max_bytes_mb": "150",
            "empty_reply_retry": "no",
        }
    )

    assert cfg.executable == "/usr/local/bin/agy"
    assert cfg.workspace_dir == str(tmp_path)
    assert cfg.default_effort == "high"
    assert not hasattr(cfg, "agent")
    assert cfg.max_warm_processes == 10
    assert cfg.max_turns_per_session == 80
    assert cfg.idle_ttl_seconds == 7200
    assert cfg.max_concurrent_requests == 3
    assert cfg.enable_url_read is False
    assert cfg.sandbox is True
    assert cfg.disable_slash_commands is False
    assert cfg.enabled_mcp_servers == ("google_lens", "memewiki")
    assert cfg.rate_limit_cooldown_seconds == 45
    assert cfg.fatal_error_pause_seconds == 900
    assert cfg.media_cache_max_files == 200
    assert cfg.media_cache_max_bytes_mb == 150
    assert cfg.empty_reply_retry is False

    bad_effort = PluginRuntimeConfig.from_mapping({"default_effort": "ultra", "executable": "  "})
    assert bad_effort.default_effort == ""
    assert bad_effort.executable == "auto"


def test_runtime_config_store_atomic_updates() -> None:
    store = RuntimeConfigStore()
    initial, gen0 = store.snapshot()
    assert gen0 == 0
    assert initial == PluginRuntimeConfig()

    updated = store.update({"sandbox": True, "max_warm_processes": 4})
    assert updated.sandbox is True
    assert updated.max_warm_processes == 4

    current, gen1 = store.snapshot()
    assert gen1 == 1
    assert current == updated
    assert store.get() == updated
    assert store.generation == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ["text", "image"]),
        ([], ["text", "image"]),
        ("text", ["text", "image"]),
        (["text", "image", "audio", "tool_use"], ["text", "image"]),
        (["image", "audio", "tool_use"], ["text", "image"]),
        (["text"], ["text"]),
        (["text", "text", "image"], ["text", "image"]),
        (["audio", "tool_use"], ["text"]),
    ],
)
def test_clamp_modalities(raw: object, expected: list[str]) -> None:
    assert clamp_modalities(raw) == expected


def test_prepare_provider_config_does_not_mutate_caller_dict() -> None:
    live_source = {
        "id": "agy_cli",
        "type": "agy_cli_chat_completion",
        "model": "unknown-slug",
        "modalities": ["text", "image", "audio", "tool_use"],
        "custom_extra_body": {"effort": "low"},
    }
    snapshot = copy.deepcopy(live_source)

    prepared = prepare_provider_config(live_source)
    assert prepared["modalities"] == ["text", "image"]
    assert live_source == snapshot

    prepared["custom_extra_body"]["effort"] = "max"
    assert live_source["custom_extra_body"]["effort"] == "low"


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("", ("", "")),
        ("   ", ("", "")),
        ("gemini-pro-orchestrator", ("gemini-pro-orchestrator", "")),
        ("gemini-4-neon-high", ("gemini-4-neon", "high")),
        ("gemini-4-neon-xhigh", ("gemini-4-neon", "xhigh")),
        ("gemini-3.8-flash-medium", ("gemini-3.8-flash", "medium")),
        ("claude-sonnet-low", ("claude-sonnet", "low")),
        ("model-max", ("model", "max")),
        ("-high", ("-high", "")),
    ],
)
def test_strip_model_effort_suffix(model: str, expected: tuple[str, str]) -> None:
    assert strip_model_effort_suffix(model) == expected


def test_resolve_cli_model_and_effort_explicit_override_and_empty_model() -> None:
    # Explicit custom_extra_body.effort strips suffix from model
    res1 = resolve_cli_model_and_effort(
        "gemini-4-neon-high",
        default_effort="medium",
        custom_extra_body={"effort": "low"},
    )
    assert res1.cli_model == "gemini-4-neon"
    assert res1.cli_effort == "low"
    assert res1.from_global_default is False

    # Supports reasoning_effort alias
    res2 = resolve_cli_model_and_effort(
        "gemini-4-neon-xhigh",
        default_effort="",
        custom_extra_body={"reasoning_effort": "MEDIUM"},
    )
    assert res2.cli_model == "gemini-4-neon"
    assert res2.cli_effort == "medium"
    assert res2.from_global_default is False

    # Empty model with explicit effort must keep cli_model="" (never pass --model "")
    res3 = resolve_cli_model_and_effort(
        "",
        default_effort="",
        custom_extra_body={"effort": "low"},
    )
    assert res3.cli_model == ""
    assert res3.cli_effort == "low"
    assert res3.from_global_default is False


def test_resolve_cli_model_and_effort_global_default_and_fallback_cache() -> None:
    # Suffixed slug + global default_effort -> omit --effort to avoid CLI conflict
    res1 = resolve_cli_model_and_effort("gemini-4-neon-high", default_effort="medium")
    assert res1.cli_model == "gemini-4-neon-high"
    assert res1.cli_effort == ""
    assert res1.from_global_default is False

    # Plain model + global default_effort -> attach --effort and mark from_global_default=True
    res2 = resolve_cli_model_and_effort("gemini-pro-orchestrator", default_effort="high")
    assert res2.cli_model == "gemini-pro-orchestrator"
    assert res2.cli_effort == "high"
    assert res2.from_global_default is True

    # Cached unsupported model -> omit --effort
    res3 = resolve_cli_model_and_effort(
        "gemini-pro-orchestrator",
        default_effort="high",
        models_without_effort=frozenset({"gemini-pro-orchestrator"}),
    )
    assert res3.cli_model == "gemini-pro-orchestrator"
    assert res3.cli_effort == ""
    assert res3.from_global_default is False

    # Empty default model cached via sentinel -> omit --effort on subsequent turns
    from agy_provider.config import DEFAULT_MODEL_EFFORT_SENTINEL

    res4 = resolve_cli_model_and_effort(
        "",
        default_effort="medium",
        models_without_effort=frozenset({DEFAULT_MODEL_EFFORT_SENTINEL}),
    )
    assert res4.cli_model == ""
    assert res4.cli_effort == ""
    assert res4.from_global_default is False


def test_enabled_mcp_servers_unwraps_brackets_and_rejects_rule_metacharacters() -> None:
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "enabled_mcp_servers": [
                '["memewiki"]',
                "[google_lens, custom_tool]",
                "bad/*",
                "wild*",
                "has(paren)",
                "has space",
            ]
        }
    )
    assert cfg.enabled_mcp_servers == ("memewiki", "google_lens", "custom_tool")


def test_resolve_effective_provider_options_and_config_sig() -> None:
    runtime = PluginRuntimeConfig.from_mapping(
        {
            "default_effort": "medium",
            "agent": "default-agent",
            "enable_url_read": True,
        }
    )
    provider_cfg = {
        "proxy": " http://127.0.0.1:7890 ",
        "timeout": 90,
        "custom_extra_body": {
            "reasoning_effort": "high",
            "agent": "custom-agent",
            "enable_url_read": False,
        },
    }

    opts = resolve_effective_provider_options(provider_cfg, runtime)
    assert opts.effort == "high"
    assert opts.agent == ""
    assert opts == resolve_effective_provider_options(
        {
            **provider_cfg,
            "custom_extra_body": {"reasoning_effort": "high", "enable_url_read": False},
        },
        PluginRuntimeConfig(default_effort="medium"),
    )
    assert opts.enable_url_read is False
    assert opts.proxy == "http://127.0.0.1:7890"
    assert opts.timeout == 90.0

    sig_a = compute_config_sig(
        effective_model="gemini-4-neon-high",
        cli_model="gemini-4-neon",
        cli_effort="high",
        proxy=opts.proxy,
        agent=opts.agent,
        sandbox=False,
        disable_slash_commands=True,
        settings_hash="set1",
        mcp_sources_hash="mcp1",
    )
    sig_same = compute_config_sig(
        effective_model="gemini-4-neon-high",
        cli_model="gemini-4-neon",
        cli_effort="high",
        proxy=opts.proxy,
        agent=opts.agent,
        sandbox=False,
        disable_slash_commands=True,
        settings_hash="set1",
        mcp_sources_hash="mcp1",
    )
    assert sig_a == sig_same
    assert len(sig_a) == 64

    # Non-finite timeout ("inf" / "nan") must fall back to default 180.0
    for bad_timeout in ("inf", "-inf", "nan", float("inf"), float("nan")):
        bad_opts = resolve_effective_provider_options({"timeout": bad_timeout}, runtime)
        assert bad_opts.timeout == 180.0

    # Changing any key alters signature
    for field_name, new_val in [
        ("effective_model", "other-model"),
        ("cli_model", "other-model"),
        ("cli_effort", "low"),
        ("proxy", "http://127.0.0.1:7891"),
        ("agent", "other-agent"),
        ("sandbox", True),
        ("disable_slash_commands", False),
        ("disable_auto_update", False),
        ("settings_hash", "set2"),
        ("mcp_sources_hash", "mcp2"),
    ]:
        kwargs = {
            "effective_model": "gemini-4-neon-high",
            "cli_model": "gemini-4-neon",
            "cli_effort": "high",
            "proxy": opts.proxy,
            "agent": opts.agent,
            "sandbox": False,
            "disable_slash_commands": True,
            "settings_hash": "set1",
            "mcp_sources_hash": "mcp1",
        }
        kwargs[field_name] = new_val
        assert compute_config_sig(**kwargs) != sig_a


def test_resolve_effective_provider_options_per_model_enabled_mcp_servers_override() -> None:
    runtime = PluginRuntimeConfig.from_mapping(
        {
            "enabled_mcp_servers": ["memewiki", "google_lens"],
        }
    )

    # 1. Absent or None -> inherits global enabled_mcp_servers
    inherited = resolve_effective_provider_options({}, runtime)
    assert inherited.enabled_mcp_servers == ("memewiki", "google_lens")
    assert inherited.mcp_servers_overridden is False

    inherited_none = resolve_effective_provider_options(
        {"custom_extra_body": {"enabled_mcp_servers": None}},
        runtime,
    )
    assert inherited_none.enabled_mcp_servers == ("memewiki", "google_lens")
    assert inherited_none.mcp_servers_overridden is False

    # 2. Explicit empty list or empty/bracketed string -> disables all MCP for this model
    for empty_val in ([], "", "[]"):
        disabled = resolve_effective_provider_options(
            {"custom_extra_body": {"enabled_mcp_servers": empty_val}},
            runtime,
        )
        assert disabled.enabled_mcp_servers == ()
        assert disabled.mcp_servers_overridden is True

    # 3. Subset / custom list / comma string -> overrides global and filters unsafe IDs
    subset = resolve_effective_provider_options(
        {"custom_extra_body": {"enabled_mcp_servers": ["memewiki", "bad/*", "has space"]}},
        runtime,
    )
    assert subset.enabled_mcp_servers == ("memewiki",)
    assert subset.mcp_servers_overridden is True

    csv_override = resolve_effective_provider_options(
        {"custom_extra_body": {"enabled_mcp_servers": "google_lens, custom_tool"}},
        runtime,
    )
    assert csv_override.enabled_mcp_servers == ("google_lens", "custom_tool")
    assert csv_override.mcp_servers_overridden is True

    # 4. Malformed non-collection types -> safely fall back to global config
    for bad_val in (True, False, 123, {"memewiki": True}):
        fallback = resolve_effective_provider_options(
            {"custom_extra_body": {"enabled_mcp_servers": bad_val}},
            runtime,
        )
        assert fallback.enabled_mcp_servers == ("memewiki", "google_lens")
        assert fallback.mcp_servers_overridden is False


def test_call_log_runtime_config_defaults_and_validation() -> None:
    defaults = PluginRuntimeConfig.from_mapping(None)
    assert defaults.call_log_enabled is False
    assert defaults.call_log_port == 18765
    assert defaults.call_log_record_prompt is True
    assert defaults.call_log_record_response is True
    assert defaults.call_log_record_tools is True
    assert defaults.call_log_record_thinking is True
    assert defaults.call_log_record_raw_contexts is False
    assert defaults.call_log_max_records == 2000
    assert defaults.call_log_retention_days == 14

    valid = PluginRuntimeConfig.from_mapping(
        {
            "call_log_enabled": "true",
            "call_log_port": "1024",
            "call_log_record_prompt": "0",
            "call_log_record_response": "false",
            "call_log_record_tools": "no",
            "call_log_record_thinking": "off",
            "call_log_record_raw_contexts": "yes",
            "call_log_max_records": "50",
            "call_log_retention_days": "0",
        }
    )
    assert valid.call_log_enabled is True
    assert valid.call_log_port == 1024
    assert valid.call_log_record_prompt is False
    assert valid.call_log_record_response is False
    assert valid.call_log_record_tools is False
    assert valid.call_log_record_thinking is False
    assert valid.call_log_record_raw_contexts is True
    assert valid.call_log_max_records == 50
    assert valid.call_log_retention_days == 0

    upper_port = PluginRuntimeConfig.from_mapping({"call_log_port": 65535})
    assert upper_port.call_log_port == 65535

    for bad_port in (0, -1, 80, 1023, 65536, 99999, "abc", True, False):
        cfg = PluginRuntimeConfig.from_mapping({"call_log_port": bad_port})
        assert cfg.call_log_port == 18765

    for bad_max in (-1, 0, 49, "bad", True, False):
        cfg = PluginRuntimeConfig.from_mapping({"call_log_max_records": bad_max})
        assert cfg.call_log_max_records == 2000

    for bad_days in (-1, -100, "bad", True, False):
        cfg = PluginRuntimeConfig.from_mapping({"call_log_retention_days": bad_days})
        assert cfg.call_log_retention_days == 14


def test_compute_config_sig_excludes_all_call_log_fields() -> None:
    sig_params = inspect.signature(compute_config_sig).parameters
    assert not any(name.startswith("call_log_") for name in sig_params)

    rt_a = PluginRuntimeConfig.from_mapping({"call_log_enabled": False, "call_log_port": 18765})
    rt_b = PluginRuntimeConfig.from_mapping(
        {
            "call_log_enabled": True,
            "call_log_port": 28765,
            "call_log_record_prompt": False,
            "call_log_record_response": False,
            "call_log_record_tools": False,
            "call_log_record_thinking": False,
            "call_log_record_raw_contexts": True,
            "call_log_max_records": 500,
            "call_log_retention_days": 7,
        }
    )
    opts_a = resolve_effective_provider_options({}, rt_a)
    opts_b = resolve_effective_provider_options({}, rt_b)

    sig_a = compute_config_sig(
        effective_model="gemini-4-neon",
        cli_model="gemini-4-neon",
        cli_effort=opts_a.effort,
        proxy=opts_a.proxy,
        agent=opts_a.agent,
        sandbox=rt_a.sandbox,
        disable_slash_commands=rt_a.disable_slash_commands,
        settings_hash="s1",
        mcp_sources_hash="m1",
    )
    sig_b = compute_config_sig(
        effective_model="gemini-4-neon",
        cli_model="gemini-4-neon",
        cli_effort=opts_b.effort,
        proxy=opts_b.proxy,
        agent=opts_b.agent,
        sandbox=rt_b.sandbox,
        disable_slash_commands=rt_b.disable_slash_commands,
        settings_hash="s1",
        mcp_sources_hash="m1",
    )
    assert sig_a == sig_b


def test_bridge_options_are_explicit_and_global_switch_has_veto() -> None:
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "bridge_enabled": True,
            "enabled_bridge_tools": '["search","bad/*","search"]',
            "bridge_tool_timeout_seconds": 301,
        }
    )
    assert cfg.enabled_bridge_tools == ("search",)
    assert cfg.bridge_tool_timeout_seconds == 60
    assert resolve_effective_provider_options({}, cfg).enabled_bridge_tools == ("search",)
    override = {"custom_extra_body": {"enabled_bridge_tools": "lookup, echo"}}
    assert resolve_effective_provider_options(override, cfg).enabled_bridge_tools == (
        "lookup",
        "echo",
    )
    assert (
        resolve_effective_provider_options(override, PluginRuntimeConfig()).enabled_bridge_tools
        == ()
    )
    for value in ([], {}, None):
        opts = resolve_effective_provider_options(
            {"custom_extra_body": {"enabled_bridge_tools": value}}, cfg
        )
        assert opts.enabled_bridge_tools == () and opts.bridge_tools_overridden
    args = dict(
        effective_model="x",
        cli_model="x",
        cli_effort="",
        proxy="",
        agent="",
        sandbox=False,
        disable_slash_commands=True,
        settings_hash="a",
        mcp_sources_hash="b",
    )
    off = compute_config_sig(**args)

    def enabled(*names):
        return compute_config_sig(
            **args, bridge_enabled_for_turn=True, effective_bridge_tools=names
        )

    assert enabled("a", "b", "a") == enabled("b", "a")
    assert off != enabled("a") != enabled("b")


@pytest.mark.parametrize(
    ("bridge_on", "group_on"), [(False, False), (False, True), (True, False), (True, True)]
)
def test_group_bridge_configuration_is_independent(bridge_on, group_on):
    assert not PluginRuntimeConfig().bridge_allow_group_chat
    assert not PluginRuntimeConfig().enabled_group_bridge_tools
    cfg = PluginRuntimeConfig.from_mapping(
        {
            "bridge_enabled": bridge_on,
            "bridge_allow_group_chat": group_on,
            "enabled_bridge_tools": ["private_only"],
            "enabled_group_bridge_tools": ["shared", "shared"],
        }
    )

    def options(**overrides):
        return resolve_effective_provider_options({"custom_extra_body": overrides}, cfg)

    assert options().enabled_group_bridge_tools == (("shared",) if bridge_on and group_on else ())
    assert (
        options(enabled_bridge_tools=[]).enabled_group_bridge_tools
        == options().enabled_group_bridge_tools
    )
    assert not options().group_bridge_tools_overridden
    override = options(enabled_group_bridge_tools=["third_party"])
    assert override.group_bridge_tools_overridden
    assert override.enabled_group_bridge_tools == (
        ("third_party",) if bridge_on and group_on else ()
    )
    cleared = options(enabled_group_bridge_tools=[])
    assert cleared.group_bridge_tools_overridden and cleared.enabled_group_bridge_tools == ()
    assert (
        cleared.enabled_bridge_tools
        == override.enabled_bridge_tools
        == (("private_only",) if bridge_on else ())
    )
