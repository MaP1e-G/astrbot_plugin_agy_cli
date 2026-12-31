"""Read-only policy intersection for the lab's dedicated pool. Never patch a shared store."""

from dataclasses import replace

from agy_provider.permission_source import PermissionRuntime, config_id
from agy_provider.permissions import PermissionSet, Profile
from tests.summary_lab.recovery import Stop

_DENY = {
    "read_url": False,
    "search_web": False,
    "enable_image_read": False,
    "enable_video_read": False,
    "enable_audio_read": False,
    "enable_file_read": False,
    "mcp_servers": (),
    "bridge_tools": (),
}


class SummaryPermissions(PermissionRuntime):
    """Resolve the host profile, then restrict it even on a permissive fallback."""

    def capture(self):
        policies, cid, blocked = super().capture()
        if blocked or self.store.state.status not in ("new", "ok", "backup"):
            return policies, cid, True
        profile = policies.select(cid) or Profile("summary", "Summary", ())
        restricted = replace(profile, rules=tuple((dict(profile.rules) | _DENY).items()))
        return (
            PermissionSet(
                revision=policies.revision,
                profiles=(restricted,),
                bindings=((cid, restricted.id),) if cid is not None else (),
                fallback_id=restricted.id,
            ),
            cid,
            False,
        )


def revision(config):
    runtime = config.permissions
    if not isinstance(runtime, SummaryPermissions):
        raise Stop("unrestricted_pool")
    store = runtime.store
    state = store.state
    if store.closed or state.status not in ("new", "ok", "backup"):
        raise Stop("permission_changed")
    return (
        config.generation,
        id(runtime),
        store.closed,
        state.status,
        state.generation,
        state.policies.revision,
        config_id(runtime.host),
    )


async def send_summary(provider, frame, abort):
    config = provider._config_store
    if provider.pool._config_store is not config:
        raise Stop("unrestricted_pool")
    before = revision(config)
    response = await provider.pool.run_turn(
        provider_id=provider.provider_config["id"],
        provider_config=provider.provider_config,
        prompt=frame,
        model=provider.provider_config["model"],
        request_max_retries=1,
        persist=False,
        bridge_context=None,
        on_progress_text=None,
        abort_signal=abort,
    )
    if before != revision(config):
        raise Stop("permission_changed")
    if response.role != "assistant":
        raise Stop("unexpected_child_role")
    return response.completion_text
