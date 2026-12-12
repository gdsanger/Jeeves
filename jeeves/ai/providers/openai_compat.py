"""Embeddings from any OpenAI-compatible ``/embeddings`` endpoint (e.g. a BGE-M3 host).

Used for embeddings only. Claude is always called through the Anthropic SDK.
"""

from __future__ import annotations

import httpx
from django.conf import settings

from .base import Completion, CompletionRequest, Embeddings, ProviderError, Usage


class EmbeddingsProvider:
    name = "embeddings"

    def __init__(self, http: httpx.Client | None = None):
        self._http = http

    @property
    def http(self) -> httpx.Client:
        if self._http is None:
            if not settings.JEEVES_EMBEDDINGS_BASE_URL:
                raise ProviderError(
                    "JEEVES_EMBEDDINGS_BASE_URL is not set.", error_type="not_configured"
                )
            headers = {}
            if settings.JEEVES_EMBEDDINGS_API_KEY:
                headers["Authorization"] = f"Bearer {settings.JEEVES_EMBEDDINGS_API_KEY}"
            self._http = httpx.Client(
                base_url=settings.JEEVES_EMBEDDINGS_BASE_URL.rstrip("/"),
                headers=headers,
                timeout=settings.JEEVES_CONNECTION_HTTP_TIMEOUT,
            )
        return self._http

    def complete(self, request: CompletionRequest) -> Completion:
        raise ProviderError("Embeddings provider does not complete.", error_type="unsupported")

    def embed(self, *, model: str, texts: list[str]) -> Embeddings:
        try:
            response = self.http.post("/embeddings", json={"model": model, "input": texts})
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(str(exc), error_type=f"http_{exc.response.status_code}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(str(exc), error_type="connection") from exc
        data = sorted(body.get("data", []), key=lambda d: d.get("index", 0))
        tokens = int((body.get("usage") or {}).get("prompt_tokens") or 0)
        return Embeddings(
            vectors=[d["embedding"] for d in data],
            usage=Usage(input_tokens=tokens),
            model=body.get("model") or model,
        )
