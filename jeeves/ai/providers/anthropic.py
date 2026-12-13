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
            output_config["format"] = {"type": "json_schema", "schema": request.json_schema}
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
            raise ProviderError(str(exc), error_type=f"http_{exc.status_code}") from exc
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
