"""Hermetic unit tests for deterministic advisory input minimization (T139)."""

from __future__ import annotations

import inspect

import pytest
from pydantic import ValidationError

from free_router.advisory import (
    AdvisorySkipReason,
    MinimizedExcerpt,
    MinimizedInputSource,
    build_excerpt,
    extract_minimized_input,
    select_excerpt_source,
)


def test_extracts_latest_user_and_system_only_excluding_tool_and_earlier_turns() -> None:
    messages = [
        {"role": "system", "content": "SYS_KEEP"},
        {"role": "user", "content": "EARLIER_USER_SENTINEL"},
        {
            "role": "assistant",
            "content": "ASSISTANT_SENTINEL",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"path": "TOOL_ARG_SENTINEL"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "TOOL_OUTPUT_SENTINEL"},
        {"role": "user", "content": "LATEST_USER_KEEP"},
    ]

    result = extract_minimized_input(messages, max_input_chars=200, max_system_chars=100)
    assert result.ok is True
    assert result.excerpt is not None
    assert result.excerpt.combined_text == "SYS_KEEP\n\nLATEST_USER_KEEP"

    for sentinel in (
        "EARLIER_USER_SENTINEL",
        "ASSISTANT_SENTINEL",
        "TOOL_ARG_SENTINEL",
        "TOOL_OUTPUT_SENTINEL",
    ):
        assert sentinel not in result.excerpt.combined_text


def test_extracts_text_parts_only_from_system_and_user_and_ignores_non_text_parts() -> None:
    messages = [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": "SYS_PART_1"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,IMG_SYS"}},
                {"type": "text", "text": "   "},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "USER_PART_1"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,IMG_SENTINEL"}},
                {"type": "input_image", "input_image": "INPUT_IMG_SENTINEL"},
                {"type": "file", "file": {"data": "FILE_SENTINEL"}},
                {"type": "attachment", "attachment": "ATTACH_SENTINEL"},
                {"type": "input_audio", "input_audio": "AUDIO_SENTINEL"},
                {"type": "unknown_kind", "text": "UNKNOWN_SENTINEL"},
                "not-a-dict-sentinel",  # type: ignore[list-item]
                {"type": "text", "text": "USER_PART_2"},
            ],
        },
    ]

    result = extract_minimized_input(messages, max_input_chars=200, max_system_chars=100)
    assert result.ok is True
    assert result.excerpt is not None
    assert result.excerpt.combined_text == "SYS_PART_1\n\nUSER_PART_1\nUSER_PART_2"

    for sentinel in (
        "IMG_SYS",
        "IMG_SENTINEL",
        "INPUT_IMG_SENTINEL",
        "FILE_SENTINEL",
        "ATTACH_SENTINEL",
        "AUDIO_SENTINEL",
        "UNKNOWN_SENTINEL",
        "not-a-dict-sentinel",
    ):
        assert sentinel not in result.excerpt.combined_text


def test_latest_user_empty_or_non_text_skips_without_falling_back_to_earlier_user() -> None:
    empty_cases = [
        [],
        [{"role": "system", "content": "Only system"}],
        [
            {"role": "user", "content": "EARLIER_VALID"},
            {"role": "user", "content": "   \n\t  "},
        ],
        [
            {"role": "user", "content": "EARLIER_VALID"},
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,X"}}],
            },
        ],
    ]
    for messages in empty_cases:
        result = extract_minimized_input(messages, max_input_chars=200, max_system_chars=100)
        assert result.ok is False
        assert result.excerpt is None
        assert result.skip_reason is AdvisorySkipReason.NO_USER_TEXT


def test_system_excerpt_is_bounded_and_zero_disables_system_text() -> None:
    messages = [
        {"role": "system", "content": "   "},
        {"role": "system", "content": "ABCDEF"},
        {"role": "system", "content": "GHIJKL"},
        {"role": "user", "content": "hello"},
    ]

    capped = extract_minimized_input(messages, max_input_chars=100, max_system_chars=8)
    assert capped.ok is True
    assert capped.excerpt is not None
    assert capped.excerpt.system_excerpt == "ABCDEF\nG"
    assert capped.excerpt.combined_text == "ABCDEF\nG\n\nhello"

    zero = extract_minimized_input(messages, max_input_chars=100, max_system_chars=0)
    assert zero.ok is True
    assert zero.excerpt is not None
    assert zero.excerpt.system_excerpt == ""
    assert zero.excerpt.combined_text == "hello"


def test_size_cap_exact_boundary_and_separator_counts_toward_cap() -> None:
    # User-only exact boundary passes; +1 skips without truncation.
    user_only = [{"role": "user", "content": "12345"}]
    assert extract_minimized_input(user_only, max_input_chars=5, max_system_chars=0).ok is True
    too_large = extract_minimized_input(user_only, max_input_chars=4, max_system_chars=0)
    assert too_large.ok is False
    assert too_large.skip_reason is AdvisorySkipReason.INPUT_TOO_LARGE
    assert too_large.excerpt is None

    # User turn exactly at max_input_chars with non-empty system excerpt skips
    # because system_excerpt + "\n\n" counts toward max_input_chars.
    with_system = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "12345"},
    ]
    sep_overflow = extract_minimized_input(with_system, max_input_chars=5, max_system_chars=1)
    assert sep_overflow.ok is False
    assert sep_overflow.skip_reason is AdvisorySkipReason.INPUT_TOO_LARGE

    exact_with_sep = extract_minimized_input(with_system, max_input_chars=8, max_system_chars=1)
    assert exact_with_sep.ok is True
    assert exact_with_sep.excerpt is not None
    assert exact_with_sep.excerpt.combined_text == "S\n\n12345"


def test_structural_isolation_and_safe_repr() -> None:
    sig = inspect.signature(select_excerpt_source)
    assert list(sig.parameters.keys()) == ["messages"]

    with pytest.raises(ValidationError):
        MinimizedInputSource.model_validate(
            {
                "system_texts": (),
                "latest_user_texts": ("ok",),
                "tools": [{"type": "function"}],
            }
        )

    source = select_excerpt_source(
        [
            {"role": "system", "content": "SECRET_SYS_REPR"},
            {"role": "user", "content": "SECRET_USER_REPR"},
        ]
    )
    assert "SECRET_SYS_REPR" not in repr(source)
    assert "SECRET_USER_REPR" not in repr(source)
    assert "SECRET_SYS_REPR" not in str(source)
    assert "SECRET_USER_REPR" not in str(source)
    assert "SECRET_SYS_REPR" not in f"{source}"
    assert "SECRET_USER_REPR" not in f"{source}"

    result = build_excerpt(source, max_input_chars=100, max_system_chars=50)
    assert isinstance(result.excerpt, MinimizedExcerpt)
    assert "SECRET_SYS_REPR" not in repr(result.excerpt)
    assert "SECRET_USER_REPR" not in repr(result.excerpt)
    assert "SECRET_SYS_REPR" not in str(result.excerpt)
    assert "SECRET_USER_REPR" not in str(result.excerpt)
    assert "SECRET_SYS_REPR" not in f"{result.excerpt}"
    assert "SECRET_USER_REPR" not in f"{result.excerpt}"
    assert "SECRET_SYS_REPR" not in str(result)
    assert "SECRET_USER_REPR" not in str(result)
