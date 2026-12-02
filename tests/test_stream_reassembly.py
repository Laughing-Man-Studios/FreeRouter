"""Tests for multi-chunk streaming tool-call reassembly in StreamRenderer."""

from __future__ import annotations

import pytest

from free_router.api.streaming import StreamRenderer
from free_router.core.normalization import NormalizedChunk, ToolCallDelta


class TestStreamReassembly:
    @pytest.mark.asyncio
    async def test_reassemble_text_and_tool_call(self) -> None:
        renderer = StreamRenderer(model="google/gemini-3.5-flash-lite")

        async def chunk_generator():
            # Chunk 1: Role delta
            yield NormalizedChunk()
            # Chunk 2: Tool call id and function name
            yield NormalizedChunk(
                tool_call_deltas=[
                    ToolCallDelta(
                        index=0,
                        id="call_123",
                        function={"name": "get_weather", "arguments": ""},
                    )
                ]
            )
            # Chunk 3: Tool call arguments fragment 1
            yield NormalizedChunk(
                tool_call_deltas=[
                    ToolCallDelta(
                        index=0,
                        function={"name": "", "arguments": '{"location":'},
                    )
                ]
            )
            # Chunk 4: Tool call arguments fragment 2
            yield NormalizedChunk(
                tool_call_deltas=[
                    ToolCallDelta(
                        index=0,
                        function={"name": "", "arguments": ' "Paris"}'},
                    )
                ]
            )
            # Chunk 5: Finish reason
            yield NormalizedChunk(finish_reason="tool_calls")

        # Consume the stream
        events = [event async for event in renderer.events(chunk_generator())]
        assert len(events) > 0

        # Now reassemble
        resp = renderer.reassembled_response("gemini-3.5-flash-lite")
        assert resp is not None
        assert resp.finish_reason == "tool_calls"
        assert resp.tool_calls is not None
        assert len(resp.tool_calls) == 1
        assert resp.tool_calls[0].id == "call_123"
        assert resp.tool_calls[0].function["name"] == "get_weather"
        assert resp.tool_calls[0].function["arguments"] == '{"location": "Paris"}'
