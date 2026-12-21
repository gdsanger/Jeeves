"""Provider-neutral types of the AI gateway."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class Completion:
    text: str
    usage: Usage
    stop_reason: str
    model: str  # the model that actually answered (may differ after a fallback)


@dataclass(frozen=True)
class Embeddings:
    vectors: list[list[float]]
    usage: Usage
    model: str


# Media types a model may receive as an attachment (ADR 0047). Images are prepared by
# ``jeeves.context.visual`` (oriented, scaled down, JPEG); PDFs go as they are.
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
ATTACHMENT_TYPES = IMAGE_TYPES | {"application/pdf"}


@dataclass(frozen=True)
class Attachment:
    """An image or PDF for the model to look at. Never stored or logged by the gateway."""

    media_type: str
    data: bytes


@dataclass(frozen=True)
class Message:
    role: str  # "user" | "assistant"
    content: str
    attachments: tuple[Attachment, ...] = ()


ERROR_DETAIL_MAX = 500


class ProviderError(Exception):
    """A provider call failed. ``error_type`` is safe to log (no content).

    ``detail`` is the provider's own explanation of a refused request (its error type, message
    and request id), cut to ``ERROR_DETAIL_MAX``: what a person needs to see why a call was
    refused (e.g. which part of the schema the API rejects). It is built from the provider's
    error answer only, never from our request."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str = "",
        usage: Usage | None = None,
        detail: str = "",
    ):
        super().__init__(message)
        self.error_type = error_type or type(self).__name__
        self.usage = usage or Usage()
        self.detail = (detail or "")[:ERROR_DETAIL_MAX]


class ProviderRefusal(ProviderError):
    """The model declined to answer (stop_reason ``refusal``)."""


@dataclass
class CompletionRequest:
    model: str
    system: str
    messages: list[Message]
    max_tokens: int = 4096
    effort: str | None = None
    json_schema: dict | None = None
    extra: dict = field(default_factory=dict)


class Provider(Protocol):
    name: str

    def complete(self, request: CompletionRequest) -> Completion: ...

    def embed(self, *, model: str, texts: list[str]) -> Embeddings: ...
