"""Slots the composition root fills with adapters (D-140).

Application code reaches infrastructure only through ports
(``gotham.application.ports`` and the protocols next to each runtime).
Each pipeline keeps the adapters it needs in a :class:`Slot`; entry points
fill every slot through ``gotham.interface.composition.install_runtime``
before a pipeline runs. A slot nobody filled raises :class:`ConfigError`
naming the missing call, so a forgotten installation fails loudly.
"""

from __future__ import annotations

from typing import Generic, TypeVar

from gotham.domain.errors import ConfigError

T = TypeVar("T")


class Slot(Generic[T]):
    """One installed value, looked up at call time."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._value: T | None = None

    def install(self, value: T) -> None:
        self._value = value

    def get(self) -> T:
        if self._value is None:
            raise ConfigError(
                f"no {self.name} runtime installed: entry points call "
                "gotham.interface.composition.install_runtime() first"
            )
        return self._value

    def clear(self) -> None:
        self._value = None
