"""Claude via the official Anthropic SDK."""

from __future__ import annotations

import base64

import anthropic
from django.conf import settings

from .base import (
    IMAGE_TYPES,
    Completion,
    CompletionRequest,
    Embeddings,
    Message,
    ProviderError,
    ProviderRefusal,
    Usage,
)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that accept server-side refusal fallbacks with ``fallbacks="default"``.
FALLBACK_MODELS = frozenset({"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"})


# JSON Schema keywords the structured-output API rejects with HTTP 400. They are dropped from the
# schema sent to the API only; the caller still validates the answer against the full schema
# (``jeeves.skills.runner.parse_envelope``), so the constraint is kept, just checked by code.
UNSUPPORTED_SCHEMA_KEYWORDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "uniqueItems",
    }
)


# Keywords whose value maps names to subschemas: the names are data, never keywords.
_NAMED_SUBSCHEMAS = frozenset({"properties", "patternProperties", "$defs", "definitions"})

# Combinators the structured-output API accepts only with branches that are schemas of their own
# (a type, an enum, a reference ...). A branch that only constrains the surrounding object, such as
# ``{"required": [...]}`` ("either these fields or those"), makes every call a HTTP 400. Such a
# combinator is dropped from the schema sent to the API, like the keywords above; code still
# validates the answer against it.
_COMBINATORS = frozenset({"anyOf", "oneOf", "allOf"})
_SCHEMA_KEYWORDS = frozenset(
    {"type", "enum", "const", "$ref", "properties", "items", "anyOf", "oneOf", "allOf"}
)


def _constraint_only(branches) -> bool:
    """Whether every branch of a combinator only constrains the object it sits in."""
    return isinstance(branches, list) and all(
        isinstance(branch, dict) and not (_SCHEMA_KEYWORDS & branch.keys()) for branch in branches
    )


def api_schema(schema):
    """The schema without keywords the API does not support, recursively."""
    if isinstance(schema, list):
        return [api_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    cleaned = {}
    for key, value in schema.items():
        if key in UNSUPPORTED_SCHEMA_KEYWORDS:
            continue
        if key in _COMBINATORS and _constraint_only(value):
            continue
        if key in _NAMED_SUBSCHEMAS and isinstance(value, dict):
            cleaned[key] = {name: api_schema(sub) for name, sub in value.items()}
        else:
            cleaned[key] = api_schema(value)
    return cleaned


def error_detail(exc: anthropic.APIStatusError) -> str:
    """The API's own explanation of a refused request: error type, message and request id."""
    body = exc.body if isinstance(exc.body, dict) else {}
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    kind = error.get("type") if isinstance(error.get("type"), str) else ""
    message = error.get("message") if isinstance(error.get("message"), str) else ""
    message = " ".join((message or str(exc.message or "")).split())
    parts = [f"{kind}: {message}" if kind else message]
    request_id = getattr(exc, "request_id", None)
    if isinstance(request_id, str) and request_id:
        parts.append(f"(request {request_id})")
    return " ".join(p for p in parts if p)


def _message(message: Message) -> dict:
    """Plain text, or content blocks with the attachments first (images and PDFs)."""
    if not message.attachments:
        return {"role": message.role, "content": message.content}
    blocks = []
    for attachment in message.attachments:
        source = {
            "type": "base64",
            "media_type": attachment.media_type,
            "data": base64.standard_b64encode(attachment.data).decode("ascii"),
        }
        kind = "image" if attachment.media_type in IMAGE_TYPES else "document"
        blocks.append({"type": kind, "source": source})
    blocks.append({"type": "text", "text": message.content})
    return {"role": message.role, "content": blocks}


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, client: anthropic.Anthropic | None = None):
        self._client = client

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            if not settings.ANTHROPIC_API_KEY:
                raise ProviderError("ANTHROPIC_API_KEY is not set.", error_type="not_configured")
            self._client = anthropic.Anthropic(
                api_key=settings.ANTHROPIC_API_KEY,
                timeout=settings.JEEVES_AI_HTTP_TIMEOUT,
                max_retries=settings.JEEVES_AI_MAX_RETRIES,
            )
        return self._client

    def build_params(self, request: CompletionRequest) -> dict:
        """Request parameters. Thinking is left at the model default (adaptive)."""
        params: dict = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": [_message(m) for m in request.messages],
        }
        if request.system:
            params["system"] = request.system
        output_config: dict = {}
        if request.effort:
            output_config["effort"] = request.effort
        if request.json_schema is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": api_schema(request.json_schema),
            }
        if output_config:
            params["output_config"] = output_config
        if request.model in FALLBACK_MODELS:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    def complete(self, request: CompletionRequest) -> Completion:
        params = self.build_params(request)
        try:
            # Streaming avoids request timeouts on long outputs.
            with self.client.beta.messages.stream(**params) as stream:
                message = stream.get_final_message()
        except anthropic.APIStatusError as exc:
            raise ProviderError(
                str(exc), error_type=f"http_{exc.status_code}", detail=error_detail(exc)
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(str(exc), error_type="connection") from exc
        u = message.usage
        usage = Usage(
            input_tokens=u.input_tokens or 0,
            output_tokens=u.output_tokens or 0,
            cache_read_tokens=getattr(u, "cache_read_input_tokens", None) or 0,
            cache_write_tokens=getattr(u, "cache_creation_input_tokens", None) or 0,
        )
        if message.stop_reason == "refusal":
            raise ProviderRefusal("Model declined the request.", error_type="refusal", usage=usage)
        text = "".join(b.text for b in message.content if b.type == "text")
        return Completion(
            text=text, usage=usage, stop_reason=message.stop_reason or "", model=message.model
        )

    def embed(self, *, model: str, texts: list[str]) -> Embeddings:
        raise ProviderError("Anthropic offers no embeddings.", error_type="unsupported")
