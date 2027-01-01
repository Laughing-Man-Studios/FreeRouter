"""Hermetic unit tests for the bounded FIFO monotonic-TTL signal cache (T140)."""

from __future__ import annotations

from datetime import UTC, datetime

from free_router.advisory import (
    AdvisorySignalCache,
    DecisionQuestion,
    DecisionResponse,
    MinimizedExcerpt,
    QuestionAnswer,
    compute_cache_key,
)
from free_router.core.snapshot import RuntimeSnapshot


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _questions(*, prompt: str = "Classify.") -> tuple[DecisionQuestion, ...]:
    return (
        DecisionQuestion(
            id="task_type",
            prompt=prompt,
            options=("coding", "other"),
        ),
    )


def _response(model: str = "gemini-decision-2") -> DecisionResponse:
    return DecisionResponse(
        model_version=model,
        answers=(
            QuestionAnswer(
                question_id="task_type",
                option_probabilities={"coding": 0.9, "other": 0.1},
                confidence=0.9,
            ),
        ),
    )


def test_cache_key_sensitivity_to_excerpt_question_set_provider_and_model_chain() -> None:
    excerpt = MinimizedExcerpt(system_excerpt="SYS", user_text="USER")
    base = compute_cache_key(
        excerpt=excerpt,
        question_set_version="v1",
        questions=_questions(),
        provider="google",
        model_chain=("gemini-decision-2", "gemini-decision-1"),
    )

    assert base == compute_cache_key(
        excerpt=MinimizedExcerpt(system_excerpt="SYS", user_text="USER"),
        question_set_version="v1",
        questions=_questions(),
        provider="google",
        model_chain=("gemini-decision-2", "gemini-decision-1"),
    )
    assert base != compute_cache_key(
        excerpt=MinimizedExcerpt(system_excerpt="SYS2", user_text="USER"),
        question_set_version="v1",
        questions=_questions(),
        provider="google",
        model_chain=("gemini-decision-2", "gemini-decision-1"),
    )
    assert base != compute_cache_key(
        excerpt=excerpt,
        question_set_version="v2",
        questions=_questions(),
        provider="google",
        model_chain=("gemini-decision-2", "gemini-decision-1"),
    )
    assert base != compute_cache_key(
        excerpt=excerpt,
        question_set_version="v1",
        questions=_questions(prompt="Different prompt."),
        provider="google",
        model_chain=("gemini-decision-2", "gemini-decision-1"),
    )
    assert base != compute_cache_key(
        excerpt=excerpt,
        question_set_version="v1",
        questions=_questions(),
        provider="other_provider",
        model_chain=("gemini-decision-2", "gemini-decision-1"),
    )
    assert base != compute_cache_key(
        excerpt=excerpt,
        question_set_version="v1",
        questions=_questions(),
        provider="google",
        model_chain=("gemini-decision-2",),
    )


def test_cache_ttl_uses_monotonic_clock_and_hit_does_not_refresh_ttl() -> None:
    mono = _FakeClock(100.0)
    wall = _FakeClock(1_700_000_000.0)
    cache = AdvisorySignalCache(ttl_seconds=10.0, max_entries=4, clock=mono, wall_clock=wall)

    cache.put("k1", response=_response(), model_used="gemini-decision-1", quota_fallback_used=True)

    # Moving wall clock far backward or forward must not extend or break TTL.
    wall.now = 1_000.0
    mono.now = 109.9
    hit = cache.get("k1")
    assert hit is not None
    assert hit.model_used == "gemini-decision-1"
    assert hit.quota_fallback_used is True

    # Hit did not refresh expires_monotonic.
    mono.now = 110.0
    assert cache.get("k1") is None
    assert len(cache) == 0


def test_cache_expires_on_backward_monotonic_jump() -> None:
    mono = _FakeClock(200.0)
    cache = AdvisorySignalCache(ttl_seconds=30.0, max_entries=4, clock=mono)
    cache.put("k1", response=_response(), model_used="gemini-decision-2", quota_fallback_used=False)

    mono.now = 199.0
    assert cache.get("k1") is None
    assert len(cache) == 0


def test_fifo_eviction_purges_expired_before_oldest_live_and_hit_preserves_order() -> None:
    mono = _FakeClock(0.0)
    cache = AdvisorySignalCache(ttl_seconds=10.0, max_entries=2, clock=mono)

    cache.put("k1", response=_response(), model_used="gemini-decision-2", quota_fallback_used=False)
    mono.now = 5.0
    cache.put("k2", response=_response(), model_used="gemini-decision-2", quota_fallback_used=False)

    # Reading k1 must NOT move it behind k2.
    assert cache.get("k1") is not None

    # Insert k3 before k1 expires -> oldest live entry (k1) is evicted, k2 stays.
    mono.now = 6.0
    cache.put("k3", response=_response(), model_used="gemini-decision-2", quota_fallback_used=False)
    assert cache.get("k1") is None
    assert cache.get("k2") is not None
    assert cache.get("k3") is not None

    # Advance so k2 expires (inserted at 5.0, expires at 15.0) while k3 is still live (16.0).
    mono.now = 15.0
    cache.put("k4", response=_response(), model_used="gemini-decision-2", quota_fallback_used=False)
    assert cache.get("k2") is None
    assert cache.get("k3") is not None
    assert cache.get("k4") is not None


def test_cache_stores_no_raw_excerpt_and_survives_snapshot_swap() -> None:
    cache = AdvisorySignalCache(ttl_seconds=60.0, max_entries=8)
    sentinel = "RAW_EXCERPT_MUST_NOT_BE_STORED"
    key = compute_cache_key(
        excerpt=MinimizedExcerpt(user_text=sentinel),
        question_set_version="v1",
        questions=_questions(),
        provider="google",
        model_chain=("gemini-decision-2",),
    )
    entry = cache.put(
        key, response=_response(), model_used="gemini-decision-2", quota_fallback_used=False
    )

    assert sentinel not in key
    assert sentinel not in repr(cache)
    assert sentinel not in str(entry.model_dump())

    # Swapping a RuntimeSnapshot does not touch the process-local cache.
    _ = RuntimeSnapshot(
        revision=1,
        config=None,  # type: ignore[arg-type]
        providers={},
        managed_keys={},
        dispatcher=None,  # type: ignore[arg-type]
        published_at=datetime.now(UTC),
    )
    _ = RuntimeSnapshot(
        revision=2,
        config=None,  # type: ignore[arg-type]
        providers={},
        managed_keys={},
        dispatcher=None,  # type: ignore[arg-type]
        published_at=datetime.now(UTC),
    )
    assert len(cache) == 1
    assert cache.get(key) is not None
