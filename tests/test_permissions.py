"""Offline policy contract. No CLI, network, or AstrBot installation required."""

import json
from dataclasses import asdict, replace

import pytest

from agy_provider.config import PluginRuntimeConfig
from agy_provider.permissions import (
    PermissionSet,
    decode_profiles,
    resolve_permissions,
    template_rules,
)


def document(rules=None):
    return {
        "schema_version": 1,
        "revision": 7,
        "profiles": [
            {"id": "bound", "name": "Community", "rules": rules or {}},
            {"id": "other", "name": "Fallback", "rules": {"read_url": False}},
        ],
        "bindings": {"default": "bound", "club": "bound"},
        "fallback_id": "other",
    }


def parse(doc):
    return decode_profiles(json.dumps(doc))


def decide(rules, runtime=None, provider=None, group=False):
    return resolve_permissions(
        provider or {},
        runtime or PluginRuntimeConfig(),
        parse(document(rules)),
        config_id="club",
        is_group=group,
    )


def test_selection_is_by_id_and_does_not_stack():
    policies = parse(document({"search_web": False}))
    assert policies.select("default") is policies.select("club")
    assert policies.select("default").id == "bound"
    assert policies.select("Community").id == "other"
    assert policies.select(None).id == "other"
    assert PermissionSet().select("default") is None
    assert decide({"search_web": False}).options.enable_url_read
    assert not decide({"search_web": False}).search_web
    assert parse(policies.to_dict()) == policies


def test_all_rules_only_restrict_base_and_do_not_mutate():
    runtime = PluginRuntimeConfig(
        bridge_enabled=True,
        bridge_allow_group_chat=True,
        enabled_bridge_tools=("foo", "bar"),
        enabled_group_bridge_tools=("bar",),
        enabled_mcp_servers=("a", "b"),
        allowed_file_extensions=("txt", "md"),
        max_video_seconds=0,
    )
    rules = {
        **template_rules("text"),
        "mcp_servers": ["b", "x"],
        "bridge_tools": ["foo", "x"],
        "max_video_mb": 25,
        "max_video_seconds": 45,
        "max_audio_mb": 4,
        "max_audio_seconds": 0,
        "max_file_mb": 1,
        "allowed_file_extensions": [".MD", "pdf"],
        "max_attachments_per_turn": 2,
        "max_images_per_turn": 3,
    }
    assert len(rules) == 16
    decision = decide(rules, runtime)
    assert not decision.options.enable_url_read and not decision.search_web
    assert not decision.image_read and decision.max_images_per_turn == 3
    assert decision.options.enabled_mcp_servers == ("b",)
    assert decision.bridge_tools == ("foo",)
    assert decide(rules, runtime, group=True).bridge_tools == ()
    assert decision.attachments == replace(
        runtime.attachment_config(),
        enable_video_read=False,
        enable_audio_read=False,
        enable_file_read=False,
        max_video_seconds=45,
        max_audio_mb=4,
        max_file_mb=1,
        allowed_file_extensions=("md",),
        max_attachments_per_turn=2,
    )
    assert runtime.enabled_bridge_tools == ("foo", "bar")
    assert rules["allowed_file_extensions"] == [".MD", "pdf"]


def test_provider_overrides_empty_and_switches():
    runtime = PluginRuntimeConfig(
        bridge_enabled=True, enabled_mcp_servers=("foo",), enabled_bridge_tools=("bar",)
    )
    provider = {
        "modalities": ["text"],
        "custom_extra_body": {
            "enabled_mcp_servers": ["b", "a"],
            "enabled_bridge_tools": [],
            "enabled_group_bridge_tools": ["bar"],
            "enable_url_read": False,
        },
    }
    d = decide({}, runtime, provider)
    assert not d.image_read and not d.options.enable_url_read
    assert not d.bridge_tools and not decide({}, runtime, provider, True).bridge_tools
    assert d.options.enabled_mcp_servers == ("b", "a")
    assert not decide({"mcp_servers": []}, runtime, provider).options.enabled_mcp_servers
    assert not decide({"bridge_tools": []}, runtime).bridge_tools
    assert not decide({"allowed_file_extensions": []}).attachments.enable_file_read
    assert decide({"mcp_servers": ["a", "b"]}, runtime, provider) == decide(
        {"mcp_servers": ["b", "a"]}, runtime, provider
    )


@pytest.mark.parametrize(
    ("base", "cap", "expected"), [(0, 0, 0), (0, 60, 60), (120, 0, 120), (120, 60, 60)]
)
def test_duration(base, cap, expected):
    d = decide({"max_video_seconds": cap}, PluginRuntimeConfig(max_video_seconds=base))
    assert d.attachments.max_video_seconds == expected


def test_templates_are_independent_and_match_spec():
    assert template_rules("blank") == {}
    assert len(template_rules("text")) == 8
    assert decide(template_rules("image")).image_read
    assert not decide(template_rules("image")).search_web
    assert decide(template_rules("web")).search_web
    assert not decide(template_rules("web")).image_read
    template_rules("web").clear()
    assert len(template_rules("web")) == 6
    with pytest.raises(ValueError):
        template_rules("unknown")


@pytest.mark.parametrize(
    "rules",
    [
        {"read_url": True},
        {"read_url": 0},
        {"enable_audio_read": None},
        {"unknown": False},
        {"bridge_tools": ["foo bar"]},
        {"mcp_servers": ["astrbot_bridge"]},
        {"mcp_servers": ["*"]},
        {"max_file_mb": True},
        {"max_file_mb": 51},
        {"max_audio_mb": 0},
        {"max_video_mb": 201},
        {"max_attachments_per_turn": 21},
        {"max_images_per_turn": 0},
        {"max_images_per_turn": 1.5},
        {"max_audio_seconds": 3601},
        {"max_video_seconds": -1},
        {"allowed_file_extensions": ["../txt"]},
        {"mcp_servers": "foo"},
        {"bridge_tools": ["foo", "foo"]},
    ],
)
def test_invalid_policy(rules):
    with pytest.raises(ValueError):
        parse(document(rules))


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", 2),
        ("revision", True),
        ("profiles", []),
        ("bindings", {"g": "oops"}),
        ("fallback_id", "oops"),
        ("bindings", {"": "bound"}),
        ("extra", 1),
    ],
)
def test_reject_bad_document(field, value):
    with pytest.raises(ValueError):
        parse({**document(), field: value})


def test_duplicate_keys_and_identity_are_not_silently_merged():
    with pytest.raises(ValueError):
        decode_profiles('{"revision":4,' + json.dumps(document())[1:])
    for field in ["id", "name"]:
        doc = document()
        doc["profiles"][1][field] = doc["profiles"][0][field]
        with pytest.raises(ValueError):
            parse(doc)


def test_default_keeps_original_limits():
    runtime = PluginRuntimeConfig()
    d = resolve_permissions({}, runtime, PermissionSet(), config_id=None, is_group=None)
    assert asdict(d.attachments) == asdict(runtime.attachment_config())
    assert d.max_images_per_turn is None and d.search_web
    assert d.bridge_tools == ()


def test_effective_changes_and_absent_chat_evidence():
    runtime = PluginRuntimeConfig(
        enable_url_read=False,
        bridge_enabled=True,
        enabled_bridge_tools=("ask",),
        enabled_mcp_servers=("one",),
        enable_video_read=False,
    )
    rules = {
        "enable_video_read": False,
        "read_url": False,
        "max_audio_seconds": 100,
        "mcp_servers": ["one", "two"],
        "bridge_tools": [],
        "search_web": False,
    }
    assert set(decide(rules, runtime).restricted_fields) == {
        "max_audio_seconds",
        "bridge_tools",
        "search_web",
    }
    assert decide({}, runtime, group=None).bridge_tools == ()


def test_zero_limits_and_empty_selections_survive_json_round_trip():
    rules = {"max_audio_seconds": 0, "mcp_servers": [], "bridge_tools": []}
    original = parse(document(rules))
    data = original.to_dict()
    assert data["profiles"][0]["rules"] == rules
    data["profiles"][0]["rules"]["bridge_tools"].append("foo")
    assert original.to_dict()["profiles"][0]["rules"] == rules
    assert parse(PermissionSet().to_dict()) == PermissionSet()


@pytest.mark.parametrize("config_id", ["default", "club", "renamed", "unknown", None])
def test_every_decision_respects_model_denials(config_id):
    runtime = PluginRuntimeConfig(
        enable_url_read=False,
        enable_file_read=False,
        enable_video_read=False,
        enable_audio_read=False,
        bridge_enabled=False,
        enabled_bridge_tools=("ask",),
        enabled_mcp_servers=(),
        max_attachments_per_turn=1,
        max_video_seconds=30,
    )
    policies = parse(
        document(
            {
                "bridge_tools": ["ask"],
                "mcp_servers": ["example"],
                "max_attachments_per_turn": 10,
                "max_video_seconds": 0,
            }
        )
    )
    d = resolve_permissions(
        {"modalities": ["text"]}, runtime, policies, config_id=config_id, is_group=False
    )
    assert not d.options.enable_url_read and not d.image_read and not d.bridge_tools
    assert not d.options.enabled_mcp_servers
    assert d.attachments == runtime.attachment_config()
