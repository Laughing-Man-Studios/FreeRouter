"""Key identity and the key pool.

ADR-0003 defines how key material reaches the router: ``config.yaml`` names
*slots*, the environment holds the material, and a derived variable name
addresses each slot. This module holds the runtime side of that — the credential
reference and the selection policy over a pool.

Three decisions here are load-bearing.

**A key is a credential, not capacity.** Issue #51 established that Google applies
limits per *project*, so two keys in one project draw on one bucket. The pool
therefore provides **credential redundancy** — a revoked key must not stop the
router — and nothing else. Adding a second Google key does not add capacity, and
nothing here may be written or documented as though it did.

**Cooldown and quota are not this module's business.** They belong to
``quota.cooldown`` and ``quota.tracker``, both keyed on ``(provider, model)``
because the capacity is shared. Per-key cooldown would be actively wrong: a rate
limit on one Google key applies to its sibling too, so cooling only one would
send the next request straight into the same exhausted bucket. What *is* per
credential is suspension — the credential itself is no longer usable, because its
authentication was rejected or it was revoked. That is the only per-key state
here, and it is the only state a key carries.

**Selection is least-recently-used, never round-robin.** Concentration on one key
is correct; the goal is to use a key until it cannot be used. Spreading requests
evenly would rotate onto a credential that may be broken and would make LRU
meaningless. Selection does not mark a key used: a request that then fails must
not leave a working credential looking cold. :meth:`KeyManager.mark_used` is
called after a dispatch succeeds.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr

from free_router.core.timestamps import to_iso
from free_router.keys.errors import ManagedKeyDisabledError, ManagedKeyNotFoundError

if TYPE_CHECKING:
    from free_router.keys.store import SecretStore

__all__ = [
    "KeyDescriptor",
    "KeyManager",
    "KeyRef",
    "KeySelection",
    "SelectionReason",
]


class SelectionReason(StrEnum):
    """Why a key was chosen, for the ``selection_reason`` log field.

    Stable machine-readable codes. Never provider text, which can echo prompt
    content (CONSTITUTION §9.1).
    """

    ONLY_KEY = "only_key"
    """One eligible key, so least-recently-used had nothing to choose between."""

    LEAST_RECENTLY_USED = "least_recently_used"

    NONE_AVAILABLE = "none_available"
    """The pool is empty or every key in it is suspended."""


@dataclass(frozen=True, slots=True)
class KeyRef:
    """A single credential slot.

    Carries ``model_id`` in addition to the plan's ``(alias, provider, secret)``.
    A key is pooled per ``(provider, model)``, and without the model on the
    reference, ``mark_used`` would have to search every pool to find which one
    this key belonged to. The field is non-secret, so nothing is lost by it.

    Attributes:
        alias: The slot name. The **only** key identifier permitted in a log line
            or the database (CONSTITUTION §9.1).
        provider: Owning provider.
        model_id: The provider-native model id this credential is pooled under.
        secret: Key material. Never logged, never serialised, never compared.
    """

    alias: str
    provider: str
    model_id: str
    secret: SecretStr

    @property
    def pool_key(self) -> tuple[str, str]:
        """The ``(provider, model_id)`` pool this key belongs to."""
        return (self.provider, self.model_id)

    def describe(self) -> str:
        """Render for a log line. Never includes the secret."""
        return f"key_alias={self.alias}"

    def __repr__(self) -> str:
        """Redact the secret in any accidental repr.

        The dataclass repr would render ``SecretStr('**********')``, which pydantic
        masks today. That is one library default change away from leaking, and a
        credential reference is exactly the kind of object that ends up in an
        exception message. Stated rather than assumed.
        """
        return (
            f"KeyRef(alias={self.alias!r}, provider={self.provider!r}, "
            f"model_id={self.model_id!r}, secret=<redacted>)"
        )


@dataclass(frozen=True, slots=True)
class KeyDescriptor:
    """Secret-free credential slot returned by :meth:`KeyManager.select`."""

    alias: str
    provider: str
    model_id: str
    managed: bool = False
    enabled: bool = True

    @property
    def pool_key(self) -> tuple[str, str]:
        """The ``(provider, model_id)`` pool this key belongs to."""
        return (self.provider, self.model_id)

    def describe(self) -> str:
        """Render for a log line. Never includes secret material."""
        return f"key_alias={self.alias}"

    def __repr__(self) -> str:
        return (
            f"KeyDescriptor(alias={self.alias!r}, provider={self.provider!r}, "
            f"model_id={self.model_id!r}, managed={self.managed!r}, enabled={self.enabled!r})"
        )


@dataclass(frozen=True, slots=True)
class KeySelection:
    """A selection result, carrying the reason for the log field."""

    key: KeyDescriptor | KeyRef | None
    reason: SelectionReason

    def describe(self) -> str:
        """Render for a log line."""
        alias = self.key.alias if self.key is not None else "none"
        return f"key_alias={alias} selection_reason={self.reason.value}"


@dataclass(slots=True)
class _Slot:
    """Internal per-pool slot metadata (never stores managed plaintext)."""

    alias: str
    provider: str
    model_id: str
    managed: bool = False
    enabled: bool = True

    @property
    def pool_key(self) -> tuple[str, str]:
        """The ``(provider, model_id)`` pool this slot belongs to."""
        return (self.provider, self.model_id)

    def to_descriptor(self) -> KeyDescriptor:
        return KeyDescriptor(
            alias=self.alias,
            provider=self.provider,
            model_id=self.model_id,
            managed=self.managed,
            enabled=self.enabled,
        )


@dataclass(slots=True)
class _Pool:
    """Per-``(provider, model)`` credential state."""

    keys: list[_Slot]
    last_used: dict[str, int] = field(default_factory=dict)
    """Ordinal of each key's most recent use.

    **An ordinal, not a timestamp.** Ordering LRU by timestamp silently degrades
    to alphabetical whenever two marks land in the same clock tick, which a coarse
    timer makes routine rather than exotic. The failure is quiet: it looks like
    working LRU while pinning traffic onto whichever alias sorts first. A counter
    is exact and immune to clock resolution.
    """
    last_used_at: dict[str, float] = field(default_factory=dict)
    """Position of each use in the injected clock. Diagnostics only, never ordering."""
    suspended: set[str] = field(default_factory=set)


class KeyManager:
    """Selects credentials from the pools declared in configuration.

    **State is in memory and does not survive a restart** (ADR-0004 records the
    same gap for quota state). A suspension is forgotten on restart, so a revoked
    key is tried once more and re-suspended when the provider refuses it. That is
    the right failure mode: an operator's remedy is a restart.
    """

    def __init__(
        self,
        material: Mapping[tuple[str, str], Mapping[str, SecretStr | str]],
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        secret_store: SecretStore | None = None,
        managed_overrides: Mapping[tuple[str, str], bool] | None = None,
    ) -> None:
        """Build a manager from resolved key material and optional managed overrides.

        Environment material is captured once at construction and retained per
        ``(provider, alias)`` so deleting a managed record can restore its
        environment bootstrap key without re-reading process state or files.
        """
        self._secret_store = secret_store
        overrides = dict(managed_overrides or {})
        self._managed_overrides: dict[tuple[str, str], bool] = overrides
        self._env_secrets: dict[tuple[str, str], SecretStr] = {}
        self._pools: dict[tuple[str, str], _Pool] = {}

        for (provider, model_id), slots in material.items():
            pool_slots: list[_Slot] = []
            for alias, raw_secret in slots.items():
                pair = (provider, alias)
                secret_val = (
                    raw_secret if isinstance(raw_secret, SecretStr) else SecretStr(str(raw_secret))
                )
                if pair in overrides:
                    if secret_val.get_secret_value():
                        self._env_secrets[pair] = secret_val
                    pool_slots.append(
                        _Slot(
                            alias=alias,
                            provider=provider,
                            model_id=model_id,
                            managed=True,
                            enabled=overrides[pair],
                        )
                    )
                else:
                    self._env_secrets[pair] = secret_val
                    pool_slots.append(
                        _Slot(
                            alias=alias,
                            provider=provider,
                            model_id=model_id,
                            managed=False,
                            enabled=True,
                        )
                    )
            self._pools[(provider, model_id)] = _Pool(keys=pool_slots)
        self._clock = clock
        self._wall_clock = wall_clock
        self._sequence = 0
        """Monotonic ordinal for LRU ordering. Independent of the clock."""
        self._lock = asyncio.Lock()
        """Guards selection and state mutation against each other.

        Held **only** across in-memory updates, never across an await of provider
        I/O -- the same event-loop discipline CONSTITUTION §8.3 requires of the
        database. A lock held across a network call would serialise every
        dispatch behind the slowest provider response.
        """

    def pool_size(self, provider: str, model_id: str) -> int:
        """Number of keys configured for a model, suspended ones included."""
        pool = self._pools.get((provider, model_id))
        return 0 if pool is None else len(pool.keys)

    def aliases(self, provider: str, model_id: str) -> tuple[str, ...]:
        """Configured aliases for a model, in declaration order."""
        pool = self._pools.get((provider, model_id))
        if pool is None:
            return ()
        return tuple(key.alias for key in pool.keys)

    def lookup_key(self, provider: str, model_id: str, alias: str) -> KeyDescriptor | None:
        """Return the :class:`KeyDescriptor` for ``(provider, model_id, alias)`` if present."""
        pool = self._pools.get((provider, model_id))
        if pool is None:
            return None
        for key in pool.keys:
            if key.alias == alias:
                return key.to_descriptor()
        return None

    async def resolve_provider_key(self, provider: str, alias: str) -> KeyRef | None:
        """Resolve a provider-level credential by alias across pools or managed store.

        Used by provider health checks when ``model_id`` is omitted (e.g. a newly
        registered template provider with no models configured yet). Managed
        overrides take precedence over environment keys and never fall back to
        environment material when disabled or undecryptable.
        """
        for (prov, _model_id), pool in self._pools.items():
            if prov == provider:
                for slot in pool.keys:
                    if slot.alias == alias:
                        return await self.resolve_key(slot.to_descriptor())

        pair = (provider, alias)
        if pair in self._managed_overrides:
            if not self._managed_overrides[pair]:
                raise ManagedKeyDisabledError(provider, alias)
            if self._secret_store is None:
                raise ManagedKeyNotFoundError(provider, alias)
            secret = await self._secret_store.resolve_plaintext(provider, alias)
            return KeyRef(alias=alias, provider=provider, model_id="", secret=secret)

        env_secret = self._env_secrets.get(pair)
        if env_secret is not None:
            return KeyRef(alias=alias, provider=provider, model_id="", secret=env_secret)
        return None

    def is_suspended(self, provider: str, model_id: str, alias: str) -> bool:
        """True when a credential has been taken out of rotation."""
        pool = self._pools.get((provider, model_id))
        return pool is not None and alias in pool.suspended

    async def select(self, provider: str, model_id: str) -> KeySelection:
        """Choose the least recently used eligible key.

        Eligibility here is **suspension only**. Cooldown and quota are model-level
        and belong to :mod:`free_router.quota.cooldown` and
        :mod:`free_router.quota.tracker`; the dispatch path composes them before
        calling this, so a model with no capacity never reaches selection.

        Returns:
            A :class:`KeySelection`. ``key`` is ``None`` when nothing is
            eligible, with reason ``none_available``. The caller turns that into a
            normalized capacity error; it must not substitute a different key.
        """
        async with self._lock:
            pool = self._pools.get((provider, model_id))
            if pool is None or not pool.keys:
                return KeySelection(None, SelectionReason.NONE_AVAILABLE)

            eligible = [
                slot for slot in pool.keys if slot.enabled and slot.alias not in pool.suspended
            ]
            if not eligible:
                return KeySelection(None, SelectionReason.NONE_AVAILABLE)

            if len(eligible) == 1:
                return KeySelection(eligible[0].to_descriptor(), SelectionReason.ONLY_KEY)

            # An unused key sorts least-recently-used first, which is the correct
            # bootstrap: a fresh process tries each key once before settling on
            # any of them. The alias breaks ties, which can now only happen if two
            # keys have genuinely never been used, so selection is deterministic.
            chosen = min(
                eligible,
                key=lambda slot: (pool.last_used.get(slot.alias, -1), slot.alias),
            )
            return KeySelection(chosen.to_descriptor(), SelectionReason.LEAST_RECENTLY_USED)

    async def resolve_key(self, selected: KeyDescriptor | KeyRef) -> KeyRef:
        """Resolve a selected credential slot to an ephemeral :class:`KeyRef` for dispatch.

        Managed slots are decrypted on demand via :class:`SecretStore` with no
        cross-request plaintext cache and no fallback to environment keys when
        disabled or undecryptable. Environment-backed slots never touch the
        secret store. Deleting a managed record restores any environment key
        captured for ``(provider, alias)`` at startup.
        """
        if isinstance(selected, KeyRef):
            return selected

        pair = (selected.provider, selected.alias)
        env_secret = self._env_secrets.get(pair)

        if selected.managed:
            if self._secret_store is None:
                raise ManagedKeyNotFoundError(selected.provider, selected.alias)
            try:
                secret = await self._secret_store.resolve_plaintext(
                    selected.provider, selected.alias
                )
            except ManagedKeyNotFoundError:
                if env_secret is None:
                    raise
                return KeyRef(
                    alias=selected.alias,
                    provider=selected.provider,
                    model_id=selected.model_id,
                    secret=env_secret,
                )
            return KeyRef(
                alias=selected.alias,
                provider=selected.provider,
                model_id=selected.model_id,
                secret=secret,
            )

        if not selected.enabled:
            raise ManagedKeyDisabledError(selected.provider, selected.alias)
        if env_secret is None:
            raise ManagedKeyNotFoundError(selected.provider, selected.alias)
        return KeyRef(
            alias=selected.alias,
            provider=selected.provider,
            model_id=selected.model_id,
            secret=env_secret,
        )

    async def sync_managed_state(
        self,
        provider: str,
        alias: str,
        *,
        enabled: bool | None,
    ) -> None:
        """Update in-memory slot eligibility after a managed key lifecycle change.

        ``enabled=None`` indicates the managed record was deleted, restoring
        eligibility for any environment key for ``(provider, alias)``.
        """
        async with self._lock:
            for (pool_provider, _model_id), pool in self._pools.items():
                if pool_provider != provider:
                    continue
                for slot in pool.keys:
                    if slot.alias != alias:
                        continue
                    if enabled is None:
                        slot.managed = False
                        slot.enabled = True
                        pool.suspended.discard(alias)
                    else:
                        slot.managed = True
                        slot.enabled = enabled
                        if enabled:
                            pool.suspended.discard(alias)

    async def mark_used(self, key: KeyDescriptor | KeyRef) -> None:
        """Record a successful dispatch, making this key most recently used."""
        async with self._lock:
            pool = self._pools.get(key.pool_key)
            if pool is not None:
                self._sequence += 1
                pool.last_used[key.alias] = self._sequence
                pool.last_used_at[key.alias] = self._clock()

    def export_key_state(self) -> list[dict[str, Any]]:
        """Serialise per-credential selection state for persistence.

        The credential is identified by its **alias**. No key material is
        exported, and no column could hold any: the material comes from the
        environment at every start, so a state dump cannot leak a secret.

        Rows are keyed by ``(provider, alias)``, which is how the table is
        keyed -- and it is the right key, because the same alias under two
        models of one provider names the *same* credential. The environment
        variable is derived from the provider and the alias alone
        (``<PROVIDER>_KEY_<ALIAS>``), so two models declaring ``primary`` share
        one secret and must share one row.

        The ordinal exported is therefore the **highest** across the pools that
        hold the credential, and the suspension is the union. A credential used
        through one model has still been used.
        """
        ordinals: dict[tuple[str, str], int] = {}
        suspended: dict[tuple[str, str], bool] = {}
        seen: set[tuple[str, str]] = set()

        for (provider, _model_id), pool in self._pools.items():
            for key in pool.keys:
                identity = (provider, key.alias)
                seen.add(identity)
                ordinal = pool.last_used.get(key.alias, -1)
                if ordinal > ordinals.get(identity, -1):
                    ordinals[identity] = ordinal
                if key.alias in pool.suspended:
                    suspended[identity] = True

        return [
            {
                "provider": provider,
                "alias": alias,
                "last_used_ordinal": ordinals.get((provider, alias), -1),
                "suspended": suspended.get((provider, alias), False),
                "updated_at": to_iso(self._wall_clock()),
            }
            for provider, alias in sorted(seen)
        ]

    async def import_key_state(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """Restore selection order from persisted rows.

        **The ordinal counter must be seeded above the highest restored
        ordinal.** A fresh process starts its counter at zero, so a restored
        ordinal of 500 and a freshly assigned ordinal of 1 would invert the LRU
        order *and* collide with it. The counter is the durable part of the
        ordering, and restoring it without the counter is worse than not
        restoring it at all.

        The suspension is **not** restored. A cooldown is time-bounded and
        safely restorable; a suspension is event-shaped and resolved by events
        the router cannot observe, and a credential revoked an hour ago may
        have been fixed since. Resurrecting the suspension would refuse a
        working key and surface a confusing 503 instead of the 401 that would
        diagnose it.
        """
        restored = 0
        highest = -1
        for row in rows:
            provider = row.get("provider")
            alias = row.get("alias")
            if not provider or not alias:
                continue
            ordinal = row.get("last_used_ordinal")
            ordinal_value = -1 if ordinal is None else int(ordinal)
            for (pool_provider, _model_id), pool in self._pools.items():
                if pool_provider != provider:
                    continue
                if not any(key.alias == alias for key in pool.keys):
                    continue
                if ordinal_value >= 0:
                    pool.last_used[alias] = ordinal_value
                    highest = max(highest, ordinal_value)
                restored += 1
        if highest >= 0:
            self._sequence = max(self._sequence, highest + 1)
        return restored

    async def suspend(self, provider: str, model_id: str, alias: str) -> None:
        """Take a credential out of rotation.

        For when the credential itself is unusable — rejected authentication, or
        revoked. This is the only per-key failure state, because a rate limit
        belongs to the shared bucket rather than to the key.
        """
        async with self._lock:
            pool = self._pools.get((provider, model_id))
            if pool is not None:
                pool.suspended.add(alias)

    async def restore(self, provider: str, model_id: str, alias: str) -> None:
        """Return a suspended credential to rotation."""
        async with self._lock:
            pool = self._pools.get((provider, model_id))
            if pool is not None:
                pool.suspended.discard(alias)

    def snapshot_lru_state(self) -> tuple[int, dict[tuple[str, str], dict[str, int]]]:
        """Copy current LRU ordinals and sequence counter for snapshot carry-over."""
        return self._sequence, {key: dict(pool.last_used) for key, pool in self._pools.items()}

    def restore_lru_state(
        self,
        sequence: int,
        ordinals: Mapping[tuple[str, str], Mapping[str, int]],
    ) -> None:
        """Seed LRU ordinals from a prior snapshot's ``KeyManager``."""
        self._sequence = max(self._sequence, sequence)
        for pool_key, alias_map in ordinals.items():
            pool = self._pools.get(pool_key)
            if pool is None:
                continue
            valid_aliases = {slot.alias for slot in pool.keys}
            for alias, ordinal in alias_map.items():
                if alias in valid_aliases:
                    pool.last_used[alias] = ordinal
