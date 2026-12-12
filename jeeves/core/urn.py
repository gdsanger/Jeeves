"""System-wide identifiers: ``<system>:<type>:<id>`` (ADR 0004).

Examples: ``jeeves:run:812``, ``agira:item:1475``, ``kigis:beleg:R-2026-0042``.
``system`` and ``type`` are lower-case slugs; ``id`` is any non-empty string
without whitespace and may itself contain colons.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_SLUG = re.compile(r"^[a-z][a-z0-9_-]*$")
_ID = re.compile(r"^\S+$")


class InvalidURN(ValueError):
    """Raised when a string is not a valid Jeeves URN."""


@dataclass(frozen=True, slots=True)
class URN:
    system: str
    type: str
    id: str

    def __post_init__(self) -> None:
        if not _SLUG.match(self.system):
            raise InvalidURN(f"invalid system: {self.system!r}")
        if not _SLUG.match(self.type):
            raise InvalidURN(f"invalid type: {self.type!r}")
        if not self.id or not _ID.match(self.id):
            raise InvalidURN(f"invalid id: {self.id!r}")

    @classmethod
    def parse(cls, value: str) -> URN:
        parts = value.split(":", 2)
        if len(parts) != 3:
            raise InvalidURN(f"expected <system>:<type>:<id>, got {value!r}")
        return cls(*parts)

    def __str__(self) -> str:
        return f"{self.system}:{self.type}:{self.id}"
