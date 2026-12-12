"""Deterministic provider for tests. Never registered in production."""

from __future__ import annotations

from .base import Completion, CompletionRequest, Embeddings, ProviderError, Usage


class FakeProvider:
    def __init__(
        self,
        name: str = "fake",
        *,
        text: str = "ok",
        usage: Usage | None = None,
        error: ProviderError | None = None,
        served_model: str | None = None,
    ):
        self.name = name
        self.text = text
        self.usage = usage or Usage(input_tokens=1000, output_tokens=500)
        self.error = error
        self.served_model = served_model
        self.requests: list[CompletionRequest] = []

    def complete(self, request: CompletionRequest) -> Completion:
        self.requests.append(request)
        if self.error:
            raise self.error
        return Completion(
            text=self.text,
            usage=self.usage,
            stop_reason="end_turn",
            model=self.served_model or request.model,
        )

    def embed(self, *, model: str, texts: list[str]) -> Embeddings:
        if self.error:
            raise self.error
        return Embeddings(
            vectors=[[float(len(t)), 0.0, 1.0] for t in texts], usage=self.usage, model=model
        )
