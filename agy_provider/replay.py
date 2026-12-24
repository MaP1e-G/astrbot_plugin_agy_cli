"""Bound a single cold stdin frame without changing AstrBot's conversation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .protocol import encode_user_message

if TYPE_CHECKING:
    from .context_sync import ContextSyncPlan

_HISTORY = "[Conversation History]\n"
_CURRENT = "[Current Message]\n"
_NOTICE = "[较早的历史对话已省略，以下为保留的上下文。]\n\n"
_ENVELOPE = len(encode_user_message(""))


@dataclass(frozen=True, slots=True)
class ReplayRounds:
    """Normalized host indices where one or more closed rounds can be removed."""

    roles: tuple[str, ...]
    cuts: tuple[int, ...]
    current: int
    barrier: str = ""
    tail_rounds: int = 0  # Completed rounds retained beyond the last legal cut.


@dataclass(slots=True)
class ReplayReport:
    """Per-attempt counters only. No user text or paths go into diagnostics."""

    dropped: int = 0
    sent_count: int = 0
    image_count: int = 0
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Block:
    index: int
    role: str
    body: str
    images: int
    loaded: int

    def line(self) -> str:
        return f"{self.role.capitalize()}: {self.body}\n\n"


def _sizes(text: str) -> tuple[int, int]:
    # Escaped JSON string contents are additive. Charge the envelope once.
    return len(text.encode()), len(encode_user_message(text)) - _ENVELOPE


class PromptLayout:
    """Render once, then select among complete suffixes using actual block sizes."""

    def __init__(self, plan: ContextSyncPlan, rounds: ReplayRounds | None = None):
        self.plan = plan
        self.blocks: list[Block] = []
        self.report = ReplayReport()
        self.notice = _NOTICE
        self.rounds = rounds
        if rounds and rounds.roles != tuple(m.role for m in plan.messages_to_send):
            self.rounds = None
        system = plan.system_text.strip()
        self.system = f"[System Instructions]\n{system}\n\n" if system else ""

    def compose(self, drop: int = 0) -> str:
        blocks = [b for b in self.blocks if b.index >= drop]
        report = self.report
        report.dropped = drop
        report.sent_count = len(blocks)
        report.image_count = sum(b.images for b in blocks)
        if self.plan.warm_hit:
            if len(blocks) == 1:
                return blocks[0].body
            return "\n\n".join(f"{b.role.capitalize()}: {b.body}" for b in blocks)
        if not blocks:
            return self.system.removesuffix("\n\n")
        prefix = self.system + (self.notice if drop else "")
        history = _HISTORY + "".join(b.line() for b in blocks[:-1]) if len(blocks) > 1 else ""
        current = (_CURRENT if prefix or history else "") + blocks[-1].body
        return prefix + history + current

    def _sections(self, drop: int) -> dict[str, int]:
        blocks = [b for b in self.blocks if b.index >= drop]
        system = self.system if blocks else self.system.removesuffix("\n\n")
        current = self.rounds.current if self.rounds else (blocks[-1].index if blocks else 0)
        history_bytes = current_bytes = 0
        for b in blocks[:-1]:
            if b.index < current:
                history_bytes += len(b.line().encode())
            else:
                current_bytes += len(b.line().encode())
        if len(blocks) > 1:
            history_bytes += len(_HISTORY)
        if blocks:
            current_bytes += len(blocks[-1].body.encode())
            if system or (drop and self.notice) or len(blocks) > 1:
                current_bytes += len(_CURRENT)
        return dict(
            system_bytes=len(system.encode()),
            history_bytes=history_bytes,
            current_bytes=current_bytes,
            notice_bytes=len(self.notice.encode()) if drop else 0,
        )

    def diagnostics(self, previous_drop: int = 0) -> None:
        report = self.report
        drop = report.dropped
        plan = self.plan
        mode = "warm" if plan.warm_hit else "stateless" if plan.is_stateless else "cold"
        report.details.update(
            mode=mode,
            trimmed=bool(drop),
            dropped_prefix_count=previous_drop or drop,
            messages=dict(
                context=len(plan.incoming_fps),
                planned=len(plan.messages_to_send),
                kept=report.sent_count,
                omitted=drop,
                written=0,
            ),
            images=dict(
                omitted=sum(b.images for b in self.blocks if b.index < drop),
                loaded_omitted=sum(b.loaded for b in self.blocks if b.index < drop),
                kept=report.image_count,
                written=0,
            ),
        )
        if not plan.warm_hit:
            report.details["sections"] = self._sections(drop)
            if drop:
                report.details["original_sections"] = self._sections(0)

    def shorten(self, *, soft: int, hard: int, wire_limit: int) -> str | None:
        """Called only after an exact frame overflow. No media work or repeated joins."""
        info = self.report.details
        rounds = self.rounds
        if self.plan.warm_hit or self.plan.is_stateless or not rounds:
            info["trim_reason"] = (
                "warm_increment"
                if self.plan.warm_hit
                else "stateless"
                if self.plan.is_stateless
                else "unverified_source"
            )
            return None
        if not rounds.cuts or not self.blocks or self.blocks[-1].index < rounds.current:
            info["trim_reason"] = rounds.barrier or "no_complete_round"
            return None

        # From newest to oldest, add each rendered block at most once. The
        # current message keeps its original formatting, even with no history.
        end = len(self.blocks) - 1
        body, wire = _sizes(self.system + _NOTICE + _CURRENT + self.blocks[end].body)
        wire += _ENVELOPE
        best = soft_best = None
        for kept, cut in enumerate(reversed(rounds.cuts), start=rounds.tail_rounds):
            while end and self.blocks[end - 1].index >= cut:
                if end == len(self.blocks) - 1:
                    hb, hw = _sizes(_HISTORY)
                    body += hb
                    wire += hw
                end -= 1
                b, w = _sizes(self.blocks[end].line())
                body += b
                wire += w
            if body > hard or wire > wire_limit:
                break
            best = cut
            if body <= soft:
                soft_best = (cut, kept)

        if best is None:
            # A marker must not turn an otherwise valid current turn into an
            # error. Removing it may also remove the last section header.
            if self.notice:
                self.notice = ""
                candidate = self.compose(rounds.cuts[-1])
                if (
                    len(candidate.encode()) <= hard
                    and len(encode_user_message(candidate)) <= wire_limit
                ):
                    info.update(trim_reason="recent_rounds", omitted_rounds=len(rounds.cuts))
                    return candidate
                self.compose()
            info["trim_reason"] = rounds.barrier or "protected_input_too_large"
            return None
        # If the soft window would keep fewer than four completed rounds,
        # retain as many as both hard limits permit.
        use_soft = soft_best is not None and soft_best[1] >= 4
        cut = soft_best[0] if use_soft else best
        info.update(
            trim_reason="soft_target" if use_soft else "recent_rounds",
            omitted_rounds=rounds.cuts.index(cut) + 1,
        )
        return self.compose(cut)
