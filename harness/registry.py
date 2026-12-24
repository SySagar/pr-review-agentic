"""Registry for harness slot implementations.

Harness YAML names implementations by slot and name; it never contains Python
import paths. The registry maps ``(slot, name)`` to a zero-argument factory so
tests or later phases can swap implementations without editing the loader.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

__all__ = [
    "ComponentRef",
    "ComponentRegistry",
    "UnknownComponentError",
    "build_default_registry",
]


class UnknownComponentError(ValueError):
    """Raised when a slot or implementation name is not registered.

    The error keeps the requested slot/name and includes the known names for
    that slot so a bad YAML entry is easy to fix.
    """

    def __init__(self, slot: str, name: str, known: frozenset[str]) -> None:
        """Build an error listing the known implementations for ``slot``."""

        known_text = ", ".join(sorted(known)) or "(none)"
        self.slot = slot
        self.name = name
        super().__init__(
            f"unknown implementation {name!r} for slot {slot!r}; known: {known_text}"
        )


@dataclass(frozen=True)
class ComponentRef:
    """Placeholder identifying a selected component until a real factory is registered.

    Default registry entries return this lightweight value in early phases; a
    later phase can replace the registry factory with a real constructor and
    tests can inject fakes through ``build_runtime(..., overrides=...)``.
    """

    slot: str
    name: str


class ComponentRegistry:
    """Registry mapping ``(slot, name)`` pairs to implementation factories.

    Each factory takes no arguments and returns the built component. The
    registry is intentionally generic so context providers, tools, agents,
    memory providers, verification, and observability implementations all use
    the same registration and error-reporting path.
    """

    def __init__(self) -> None:
        """Create an empty registry."""

        self._factories: dict[tuple[str, str], Callable[[], Any]] = {}

    def register(self, slot: str, name: str, factory: Callable[[], Any]) -> None:
        """Register a zero-argument factory under ``(slot, name)``.

        Args:
            slot: Harness slot such as ``context`` or ``agents``.
            name: Implementation name referenced from YAML.
            factory: Callable returning the built component.

        Raises:
            ValueError: slot/name is blank or the pair is already registered.
            TypeError: factory is not callable.
        """

        slot = slot.strip()
        name = name.strip()
        if not slot:
            raise ValueError("component slot must not be empty")
        if not name:
            raise ValueError("component name must not be empty")
        if not callable(factory):
            raise TypeError("component factory must be callable")
        key = (slot, name)
        if key in self._factories:
            raise ValueError(f"component already registered: {slot}:{name}")
        self._factories[key] = factory

    def resolve(self, slot: str, name: str) -> Callable[[], Any]:
        """Return the registered factory for ``(slot, name)``.

        Raises:
            UnknownComponentError: no implementation is registered for the pair.
        """

        try:
            return self._factories[(slot, name)]
        except KeyError:
            raise UnknownComponentError(slot, name, self.names(slot)) from None

    def names(self, slot: str) -> frozenset[str]:
        """Return every implementation name registered for ``slot``."""

        return frozenset(
            registered_name
            for registered_slot, registered_name in self._factories
            if registered_slot == slot
        )

    def slots(self) -> frozenset[str]:
        """Return every slot name that has at least one registered implementation."""

        return frozenset(slot for slot, _name in self._factories)

    def has(self, slot: str, name: str) -> bool:
        """Return True when ``(slot, name)`` is registered."""

        return (slot, name) in self._factories

    def __contains__(self, key: object) -> bool:
        """Return True when ``key`` is a registered ``(slot, name)`` tuple."""

        return isinstance(key, tuple) and len(key) == 2 and key in self._factories


_DEFAULT_IMPLEMENTATIONS: dict[str, tuple[str, ...]] = {
    "context": ("diff_only", "repo_tools"),
    "tools": ("read_file", "grep", "find_callers"),
    "agents": ("validation", "security", "performance"),
    "memory": ("none", "ignore_file", "repo_conventions"),
    "verification": ("deterministic",),
    "observability": ("jsonl", "none"),
}


def _placeholder_factory(slot: str, name: str) -> Callable[[], ComponentRef]:
    """Return a factory that builds a ``ComponentRef`` for ``(slot, name)``."""

    return partial(ComponentRef, slot, name)


def build_default_registry() -> ComponentRegistry:
    """Build a fresh registry preloaded with the known v1 component names.

    The returned registry is independent from every other call, so tests can
    register custom implementations without mutating global state.
    """

    registry = ComponentRegistry()
    for slot, names in _DEFAULT_IMPLEMENTATIONS.items():
        for name in names:
            registry.register(slot, name, _placeholder_factory(slot, name))
    return registry
