"""The provider adapter interface and its selection factory.

This module is the boundary the router core depends on. The core hands an
adapter a :class:`NormalizedRequest` and receives a
:class:`NormalizedResponse`; it has no knowledge of Gemini payloads, auth
headers, or provider error codes. That is the separation the long-term
architecture requires, and it is what lets a second provider be added as an
adapter rather than a rewrite (CONSTITUTION 3, ROADMAP section 11).

Adapters are constructed per request rather than held as singletons because
they are stateless: the only shared resource is the ``httpx.AsyncClient``
singleton from the lifespan, which is passed in.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import httpx

from free_router.core.exceptions import UnsupportedModelError
from free_router.core.normalization import NormalizedChunk, NormalizedRequest, NormalizedResponse
from free_router.keys.manager import KeyRef
from free_router.providers.templates import (
    BUILTIN_CUSTOM_PROVIDERS,
    ProviderTemplate,
    template_digest,
)

if TYPE_CHECKING:
    from free_router.providers.pacing import ProviderPacer

__all__ = [
    "ProviderAdapter",
    "ProviderRegistry",
    "build_adapter",
    "supported_providers",
]


@dataclass(frozen=True, slots=True)
class ProviderRegistry:
    """Immutable per-snapshot registry of built-in and template-registered providers."""

    templates: Mapping[str, ProviderTemplate] = field(default_factory=dict)

    @property
    def providers(self) -> frozenset[str]:
        return BUILTIN_CUSTOM_PROVIDERS | frozenset(self.templates.keys())

    def definition_identity(self, provider: str) -> str:
        """Stable identity string for health-check enablement gating."""
        if provider in BUILTIN_CUSTOM_PROVIDERS:
            return f"custom:{provider}"
        tpl = self.templates.get(provider)
        if tpl is None:
            raise UnsupportedModelError(f"Unknown provider '{provider}'.", param="model")
        return f"template:{template_digest(tpl)}"


@runtime_checkable
class ProviderAdapter(Protocol):
    """The interface every provider adapter implements.

    Streaming is a **sibling method, not a flag** (ADR-0007). The two contracts
    genuinely differ: one returns a complete body, the other returns a sequence
    that can fail partway. A ``stream: bool`` parameter would force every caller
    to handle the union, and would put the decision about where a partial answer
    stops in the wrong layer -- the adapter cannot know whether anything reached
    the client.
    """

    supports_streaming: bool
    """Whether this provider can stream at all.

    Read before dispatch so an unsupported request fails as
    :class:`StreamingUnsupportedError` without sending anything. A false value is
    a capability statement, not a runtime surprise.
    """

    async def chat_completion(
        self, request: NormalizedRequest, provider_model_id: str, key: KeyRef
    ) -> NormalizedResponse:
        """Translate, dispatch, and normalise one chat completion.

        Implementations translate the request into their provider's native
        payload, call the provider through the supplied client, and translate
        the reply back into a :class:`NormalizedResponse`.

        Args:
            request: The provider-agnostic request.
            provider_model_id: The provider-native model id resolved from
                configuration, e.g. ``gemini-3.5-flash-lite``.
            key: The credential to dispatch with. Adapters read the material from
                this rather than from the environment, so the key pool is the
                only thing that decides which credential is used and no variable
                name reaches an adapter.

        Returns:
            The provider-agnostic response.

        Raises:
            ProviderBaseError: If the provider rejects the request, fails, or
                does not respond inside the routing envelope.
        """
        ...

    def stream_chat_completion(
        self, request: NormalizedRequest, provider_model_id: str, key: KeyRef
    ) -> AsyncIterator[NormalizedChunk]:
        """Dispatch one chat completion and yield its chunks as they arrive.

        Returns the iterator rather than awaiting it, so the caller controls
        consumption and can stop early. Implementations must release the HTTP
        connection on every exit path, including abandonment part-way.

        Args:
            request: The provider-agnostic request.
            provider_model_id: The provider-native model id resolved from
                configuration.
            key: The credential to dispatch with.

        Yields:
            One :class:`NormalizedChunk` per provider event that carries content,
            a finish reason, or usage.

        Raises:
            StreamingUnsupportedError: If this adapter cannot stream. An empty
                iterator would be indistinguishable from a provider that returned
                nothing, and the two failures must not share an outcome.
            ProviderBaseError: If the provider rejects the request or fails
                before the first chunk. Failures *after* the first chunk surface
                while iterating, and the route handles them as fail-fast.
        """
        ...


def supported_providers(registry: ProviderRegistry | None = None) -> frozenset[str]:
    """Return the provider names this build/snapshot can dispatch to."""
    if registry is None:
        return BUILTIN_CUSTOM_PROVIDERS
    return registry.providers


def build_adapter(
    provider: str,
    http_client: httpx.AsyncClient,
    *,
    registry: ProviderRegistry | None = None,
    pacer: ProviderPacer | None = None,
) -> ProviderAdapter:
    """Construct the adapter for a configured or registered template provider."""
    match provider:
        case "google":
            from free_router.providers.google.adapter import GoogleAdapter

            return GoogleAdapter(http_client=http_client)
        case "mistral":
            from free_router.providers.mistral.adapter import MistralAdapter

            return MistralAdapter(http_client=http_client)

    if registry is not None and provider in registry.templates:
        from free_router.providers.openai_compat import OpenAICompatibleAdapter

        return OpenAICompatibleAdapter(
            template=registry.templates[provider],
            http_client=http_client,
            pacer=pacer,
        )

    raise UnsupportedModelError(
        f"No adapter is registered for provider '{provider}'. "
        f"Supported providers: {', '.join(sorted(supported_providers(registry)))}.",
        param="model",
    )
