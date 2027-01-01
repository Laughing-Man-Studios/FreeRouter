"""Deterministic, structurally isolated input minimization (M8, spec §5, ADR-0017).

Excluded conversation content — earlier turns, assistant messages, tool calls,
``role = "tool"`` outputs, tool declarations, ``tool_choice``,
``response_format``, and non-text/file/image/audio/unknown parts — can never
enter :func:`build_excerpt` because :class:`MinimizedInputSource` only holds
allowed system text and latest-user text segments.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from free_router.advisory.types import AdvisorySkipReason

__all__ = [
    "MinimizedExcerpt",
    "MinimizedInputSource",
    "MinimizationResult",
    "build_excerpt",
    "extract_minimized_input",
    "select_excerpt_source",
]


class MinimizedInputSource(BaseModel):
    """Narrow structural input accepted by :func:`build_excerpt`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    system_texts: tuple[str, ...] = ()
    latest_user_texts: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return (
            f"MinimizedInputSource(system_segments={len(self.system_texts)}, "
            f"latest_user_segments={len(self.latest_user_texts)})"
        )

    __str__ = __repr__


class MinimizedExcerpt(BaseModel):
    """Bounded, minimized excerpt ready for a single decision-model call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    system_excerpt: str = ""
    user_text: str

    @property
    def combined_text(self) -> str:
        """Exact text sent to the decision model and hashed for cache identity."""
        if not self.system_excerpt:
            return self.user_text
        return f"{self.system_excerpt}\n\n{self.user_text}"

    def canonical_for_cache(self) -> str:
        """Exact combined string hashed into the signal cache key."""
        return self.combined_text

    def __repr__(self) -> str:
        return (
            f"MinimizedExcerpt(system_chars={len(self.system_excerpt)}, "
            f"user_chars={len(self.user_text)})"
        )

    __str__ = __repr__


class MinimizationResult(BaseModel):
    """Outcome of deterministic input minimization (never logs raw text)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    excerpt: MinimizedExcerpt | None = None
    skip_reason: AdvisorySkipReason | None = None


def _extract_text_segments(content: Any) -> tuple[str, ...]:
    """Extract only string content or ``{"type": "text", "text": str}`` parts."""
    if isinstance(content, str):
        return (content,) if content else ()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return tuple(parts)
    return ()


def select_excerpt_source(messages: Sequence[Mapping[str, Any]]) -> MinimizedInputSource:
    """Select only system-role text and the most recent user-role message's text.

    Deliberately accepts ``messages`` only (never ``tools``, ``tool_choice``,
    ``response_format``, or a full ``NormalizedRequest``). If the latest
    ``role = "user"`` message is empty or non-text-only, this does **not** fall
    back to an earlier user turn.
    """
    system_texts: list[str] = []
    latest_user_msg: Mapping[str, Any] | None = None

    for msg in messages:
        role = msg.get("role")
        if role == "system":
            system_texts.extend(_extract_text_segments(msg.get("content")))
        elif role == "user":
            latest_user_msg = msg

    latest_user_texts = (
        _extract_text_segments(latest_user_msg.get("content"))
        if latest_user_msg is not None
        else ()
    )
    return MinimizedInputSource(
        system_texts=tuple(system_texts),
        latest_user_texts=latest_user_texts,
    )


def build_excerpt(
    source: MinimizedInputSource,
    *,
    max_input_chars: int,
    max_system_chars: int,
) -> MinimizationResult:
    """Build a bounded excerpt from :class:`MinimizedInputSource` or skip safely.

    Only system text is bounded via ``max_system_chars``. User text is never
    silently truncated: if the combined excerpt exceeds ``max_input_chars``,
    this returns ``input_too_large``.
    """
    if max_input_chars <= 0:
        raise ValueError("max_input_chars must be > 0.")
    if max_system_chars < 0:
        raise ValueError("max_system_chars must be >= 0.")

    user_parts = [seg for seg in source.latest_user_texts if seg.strip()]
    user_text = "\n".join(user_parts).strip()
    if not user_text:
        return MinimizationResult(ok=False, skip_reason=AdvisorySkipReason.NO_USER_TEXT)

    if max_system_chars == 0:
        system_excerpt = ""
    else:
        system_parts = [seg for seg in source.system_texts if seg.strip()]
        system_excerpt = "\n".join(system_parts)[:max_system_chars].strip()

    excerpt = MinimizedExcerpt(system_excerpt=system_excerpt, user_text=user_text)
    if len(excerpt.combined_text) > max_input_chars:
        return MinimizationResult(ok=False, skip_reason=AdvisorySkipReason.INPUT_TOO_LARGE)

    return MinimizationResult(ok=True, excerpt=excerpt)


def extract_minimized_input(
    messages: Sequence[Mapping[str, Any]],
    *,
    max_input_chars: int,
    max_system_chars: int,
) -> MinimizationResult:
    """Convenience wrapper combining :func:`select_excerpt_source` and :func:`build_excerpt`."""
    source = select_excerpt_source(messages)
    return build_excerpt(
        source,
        max_input_chars=max_input_chars,
        max_system_chars=max_system_chars,
    )
