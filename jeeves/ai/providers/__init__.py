"""Provider registry. Only the gateway resolves providers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .base import Provider, ProviderError

_FACTORIES: dict[str, Callable[[], Provider]] = {}
_INSTANCES: dict[str, Provider] = {}


def _register_defaults() -> None:
    from .anthropic import AnthropicProvider
    from .openai_compat import EmbeddingsProvider

    _FACTORIES.setdefault("anthropic", AnthropicProvider)
    _FACTORIES.setdefault("embeddings", EmbeddingsProvider)


def get_provider(name: str) -> Provider:
    if name in _INSTANCES:
        return _INSTANCES[name]
    _register_defaults()
    if name not in _FACTORIES:
        raise ProviderError(f"Unknown provider {name!r}.", error_type="unknown_provider")
    _INSTANCES[name] = _FACTORIES[name]()
    return _INSTANCES[name]


@contextmanager
def override_provider(name: str, provider: Provider) -> Iterator[Provider]:
    """Swap a provider for tests."""
    previous = _INSTANCES.get(name)
    _INSTANCES[name] = provider
    try:
        yield provider
    finally:
        if previous is None:
            _INSTANCES.pop(name, None)
        else:
            _INSTANCES[name] = previous
