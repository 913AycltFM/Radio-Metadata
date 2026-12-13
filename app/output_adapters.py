"""Runtime adapter registry for specialized output integrations.

Profiles without a specialized adapter continue through the existing generic
transport pipeline in app.outputs. Registering an adapter is explicit so a
selectable profile is never mistaken for a completed vendor integration.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol


DeliveryResult = dict[str, Any]
OutputHandler = Callable[[dict[str, Any], dict[str, Any]], Awaitable[DeliveryResult]]


class OutputAdapter(Protocol):
    """Contract implemented by a specialized metadata output adapter."""

    async def deliver(
        self, destination: dict[str, Any], metadata: dict[str, Any]
    ) -> DeliveryResult: ...


@dataclass(frozen=True, slots=True)
class FunctionOutputAdapter:
    """Adapt an existing async delivery function to the OutputAdapter contract."""

    profile_id: str
    handler: OutputHandler

    async def deliver(
        self, destination: dict[str, Any], metadata: dict[str, Any]
    ) -> DeliveryResult:
        return await self.handler(destination, metadata)


class OutputAdapterRegistry:
    """Explicit, duplicate-safe registry of specialized output adapters."""

    def __init__(self) -> None:
        self._adapters: dict[str, OutputAdapter] = {}

    def register(self, adapter: OutputAdapter) -> None:
        profile_id = adapter.profile_id
        if not profile_id or profile_id in self._adapters:
            raise ValueError(f"Output adapter already registered or invalid: {profile_id!r}")
        self._adapters[profile_id] = adapter

    def get(self, profile_id: str) -> OutputAdapter | None:
        return self._adapters.get(profile_id)

    def profile_ids(self) -> frozenset[str]:
        return frozenset(self._adapters)


__all__ = [
    "DeliveryResult",
    "FunctionOutputAdapter",
    "OutputAdapter",
    "OutputAdapterRegistry",
]
