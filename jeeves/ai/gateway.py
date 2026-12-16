"""The single path to language models (ADR 0016).

Order for every call: resolve price, check monthly budget, call the provider, book the call.
Calls without a price entry are refused, so every cost is known. Prompts and outputs are never
stored or logged here; ``AiCall`` holds metadata only.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from jeeves.core.urn import URN

from .models import AiCall, ModelPrice
from .providers import get_provider
from .providers.base import (
    ATTACHMENT_TYPES,
    Attachment,
    Completion,
    CompletionRequest,
    Embeddings,
    Message,
    ProviderError,
    ProviderRefusal,
    Usage,
)

__all__ = [
    "Attachment",
    "BudgetExceeded",
    "GatewayError",
    "Message",
    "ModelChoice",
    "NoPrice",
    "StructuredResult",
    "complete",
    "complete_structured",
    "embed",
    "AgentTicket",
    "Usage",
    "begin_agent_session",
    "settle_agent_session",
    "begin_service_call",
    "settle_service_call",
    "month_to_date_eur",
    "today_eur",
    "health",
]


@dataclass(frozen=True)
class ModelChoice:
    """Provider, model and effort as configured in a skill (ADR 0013)."""

    provider: str
    model: str
    effort: str | None = None


class GatewayError(Exception):
    def __init__(self, message: str, *, error_type: str = ""):
        super().__init__(message)
        self.error_type = error_type or type(self).__name__


class NoPrice(GatewayError):
    pass


class BudgetExceeded(GatewayError):
    pass


@dataclass(frozen=True)
class StructuredResult:
    """``data`` is None when the answer could not be parsed. Never raises on bad output."""

    data: dict | None
    completion: Completion
    parse_error: str = ""


def _price_for(provider: str, model: str) -> ModelPrice | None:
    return (
        ModelPrice.objects.filter(
            provider=provider, model=model, valid_from__lte=timezone.localdate()
        )
        .order_by("-valid_from")
        .first()
    )


def _to_eur(price: ModelPrice, usage: Usage) -> Decimal:
    amount = price.cost(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read=usage.cache_read_tokens,
        cache_write=usage.cache_write_tokens,
    )
    if price.currency == ModelPrice.Currency.USD:
        amount *= Decimal(settings.JEEVES_USD_EUR_RATE)
    return amount.quantize(Decimal("0.000001"))


def month_to_date_eur() -> Decimal:
    """Booked costs of the current month in Europe/Berlin."""
    today = timezone.localdate()
    start = timezone.make_aware(
        timezone.datetime(today.year, today.month, 1), timezone.get_current_timezone()
    )
    total = AiCall.objects.filter(created_at__gte=start).aggregate(s=Sum("cost_eur"))["s"]
    return total or Decimal(0)


def today_eur() -> Decimal:
    """Booked costs of today in Europe/Berlin."""
    today = timezone.localdate()
    start = timezone.make_aware(
        timezone.datetime(today.year, today.month, today.day), timezone.get_current_timezone()
    )
    total = AiCall.objects.filter(created_at__gte=start).aggregate(s=Sum("cost_eur"))["s"]
    return total or Decimal(0)


def health(hours: int = 24) -> str:
    """``ok``, ``warn`` (last call in the window failed) or ``idle`` (no call in the window)."""
    since = timezone.now() - timedelta(hours=hours)
    last = AiCall.objects.filter(created_at__gte=since).order_by("-created_at").first()
    if last is None:
        return "idle"
    return "ok" if last.status in (AiCall.Status.OK, AiCall.Status.REFUSED) else "warn"


def _book(
    choice,
    kind,
    status,
    *,
    skill,
    run_urn,
    served_model="",
    usage=None,
    cost=0,
    duration_ms=0,
    error_type="",
):
    usage = usage or Usage()
    return AiCall.objects.create(
        provider=choice.provider,
        model=served_model or choice.model,
        requested_model=choice.model,
        kind=kind,
        status=status,
        skill=skill,
        run_urn=str(run_urn) if run_urn else "",
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        cost_eur=cost,
        duration_ms=duration_ms,
        error_type=error_type,
    )


def _guard(choice: ModelChoice, kind: str, skill: str, run_urn) -> ModelPrice:
    if run_urn is not None and not isinstance(run_urn, URN):
        URN.parse(run_urn)
    price = _price_for(choice.provider, choice.model)
    if price is None:
        _book(choice, kind, AiCall.Status.NO_PRICE, skill=skill, run_urn=run_urn)
        raise NoPrice(f"No price for {choice.provider}/{choice.model}.", error_type="no_price")
    budget = Decimal(settings.JEEVES_AI_MONTHLY_BUDGET_EUR)
    if month_to_date_eur() >= budget:
        _book(choice, kind, AiCall.Status.BUDGET_EXCEEDED, skill=skill, run_urn=run_urn)
        raise BudgetExceeded("Monthly AI budget is used up.", error_type="budget_exceeded")
    return price


def _settle(
    choice, kind, price, *, skill, run_urn, started, served_model, usage, status, error_type=""
):
    if served_model and served_model != choice.model:
        price = _price_for(choice.provider, served_model) or price
    return _book(
        choice,
        kind,
        status,
        skill=skill,
        run_urn=run_urn,
        served_model=served_model,
        usage=usage,
        cost=_to_eur(price, usage),
        duration_ms=int((time.monotonic() - started) * 1000),
        error_type=error_type,
    )


def _check_attachments(messages: list[Message]) -> None:
    """Only images and PDFs of known types reach a model (ADR 0047). Checked before anything is
    booked: a wrong type is a programming error, not a model call."""
    for message in messages:
        for attachment in message.attachments:
            if attachment.media_type not in ATTACHMENT_TYPES or not attachment.data:
                raise GatewayError(
                    f"Attachment type {attachment.media_type!r} is not supported.",
                    error_type="unsupported_attachment",
                )


def _call(choice: ModelChoice, kind: str, request: CompletionRequest, *, skill, run_urn):
    _check_attachments(request.messages)
    price = _guard(choice, kind, skill, run_urn)
    started = time.monotonic()
    try:
        completion = get_provider(choice.provider).complete(request)
    except ProviderRefusal as exc:
        _settle(
            choice,
            kind,
            price,
            skill=skill,
            run_urn=run_urn,
            started=started,
            served_model="",
            usage=exc.usage,
            status=AiCall.Status.REFUSED,
            error_type=exc.error_type,
        )
        raise GatewayError("Model declined the request.", error_type="refusal") from exc
    except ProviderError as exc:
        _settle(
            choice,
            kind,
            price,
            skill=skill,
            run_urn=run_urn,
            started=started,
            served_model="",
            usage=exc.usage,
            status=AiCall.Status.ERROR,
            error_type=exc.error_type,
        )
        raise GatewayError(str(exc), error_type=exc.error_type) from exc
    _settle(
        choice,
        kind,
        price,
        skill=skill,
        run_urn=run_urn,
        started=started,
        served_model=completion.model,
        usage=completion.usage,
        status=AiCall.Status.OK,
    )
    return completion


def complete(
    choice: ModelChoice,
    *,
    system: str,
    messages: list[Message],
    max_tokens: int = 4096,
    skill: str = "",
    run_urn: URN | str | None = None,
) -> Completion:
    request = CompletionRequest(
        model=choice.model,
        system=system,
        messages=list(messages),
        max_tokens=max_tokens,
        effort=choice.effort,
    )
    return _call(choice, AiCall.Kind.COMPLETE, request, skill=skill, run_urn=run_urn)


def complete_structured(
    choice: ModelChoice,
    *,
    system: str,
    messages: list[Message],
    schema: dict,
    max_tokens: int = 4096,
    skill: str = "",
    run_urn: URN | str | None = None,
) -> StructuredResult:
    """Answer constrained to ``schema``. Unparseable output yields ``data=None``."""
    request = CompletionRequest(
        model=choice.model,
        system=system,
        messages=list(messages),
        max_tokens=max_tokens,
        effort=choice.effort,
        json_schema=schema,
    )
    completion = _call(choice, AiCall.Kind.STRUCTURED, request, skill=skill, run_urn=run_urn)
    if completion.stop_reason == "max_tokens":
        return StructuredResult(None, completion, "output truncated (max_tokens)")
    try:
        data = json.loads(completion.text)
    except ValueError as exc:
        return StructuredResult(None, completion, f"invalid JSON: {exc.__class__.__name__}")
    if not isinstance(data, dict):
        return StructuredResult(None, completion, "JSON is not an object")
    return StructuredResult(data, completion)


def embed(
    choice: ModelChoice,
    texts: list[str],
    *,
    skill: str = "",
    run_urn: URN | str | None = None,
) -> Embeddings:
    kind = AiCall.Kind.EMBED
    price = _guard(choice, kind, skill, run_urn)
    started = time.monotonic()
    try:
        result = get_provider(choice.provider).embed(model=choice.model, texts=list(texts))
    except ProviderError as exc:
        _settle(
            choice,
            kind,
            price,
            skill=skill,
            run_urn=run_urn,
            started=started,
            served_model="",
            usage=exc.usage,
            status=AiCall.Status.ERROR,
            error_type=exc.error_type,
        )
        raise GatewayError(str(exc), error_type=exc.error_type) from exc
    _settle(
        choice,
        kind,
        price,
        skill=skill,
        run_urn=run_urn,
        started=started,
        served_model=result.model,
        usage=result.usage,
        status=AiCall.Status.OK,
    )
    return result


# Agent SDK sessions (ADR 0057). The Claude Agent SDK runs its own loop with many model calls, so
# it cannot go through ``_call``. The same order still holds: price and budget are checked before
# the session starts, and the whole session is booked at its end, priced from *our* table with the
# token usage the SDK reports (its own cost figure is never booked).


@dataclass(frozen=True)
class AgentTicket:
    """Proof that price and budget were checked before an Agent SDK session started."""

    choice: ModelChoice
    price: ModelPrice
    skill: str
    run_urn: object
    started: float


def begin_agent_session(choice: ModelChoice, *, skill: str = "", run_urn=None) -> AgentTicket:
    """Check price and monthly budget before a session. Raises ``NoPrice``/``BudgetExceeded``."""
    price = _guard(choice, AiCall.Kind.AGENT, skill, run_urn)
    return AgentTicket(choice, price, skill, run_urn, time.monotonic())


def budget_left_eur() -> Decimal:
    return max(Decimal(settings.JEEVES_AI_MONTHLY_BUDGET_EUR) - month_to_date_eur(), Decimal(0))


def eur_to_usd(amount: Decimal) -> Decimal:
    return amount / Decimal(settings.JEEVES_USD_EUR_RATE)


def settle_agent_session(
    ticket: AgentTicket,
    usage_by_model: dict[str, Usage],
    *,
    ok: bool,
    error_type: str = "",
    fallback_cost_eur: Decimal | None = None,
) -> list[AiCall]:
    """Book a finished (or failed) session: one ``AiCall`` per model it used.

    A model the SDK used without a price of its own (e.g. a helper model) is priced like the
    session's model and marked ``unpriced_model``, so no cost goes unbooked. Without any usage
    (a session that timed out or crashed) one entry books ``fallback_cost_eur``, the session's
    cap, because the tokens it spent are unknown.
    """
    calls = []
    duration_ms = int((time.monotonic() - ticket.started) * 1000)
    status = AiCall.Status.OK if ok else AiCall.Status.ERROR
    if not usage_by_model:
        cost = Decimal(fallback_cost_eur or 0).quantize(Decimal("0.000001"))
        marker = "cost_estimated" if fallback_cost_eur else ""
        return [
            _book(
                ticket.choice,
                AiCall.Kind.AGENT,
                status,
                skill=ticket.skill,
                run_urn=ticket.run_urn,
                cost=cost,
                duration_ms=duration_ms,
                error_type=(error_type or marker)[:100],
            )
        ]
    for served_model, usage in usage_by_model.items():
        price = _price_for(ticket.choice.provider, served_model)
        marker = "" if price is not None else "unpriced_model"
        calls.append(
            _book(
                ticket.choice,
                AiCall.Kind.AGENT,
                status,
                skill=ticket.skill,
                run_urn=ticket.run_urn,
                served_model=served_model,
                usage=usage,
                cost=_to_eur(price or ticket.price, usage),
                duration_ms=duration_ms,
                error_type=(error_type or marker)[:100],
            )
        )
    return calls


def begin_service_call(choice: ModelChoice, *, skill: str = "", run_urn=None) -> ModelPrice:
    """Check price and monthly budget before a paid service call that is not a model, such as a
    web search (ADR 0087). Raises ``NoPrice``/``BudgetExceeded`` like a model call."""
    return _guard(choice, AiCall.Kind.SERVICE, skill, run_urn)


def settle_service_call(
    choice: ModelChoice,
    price: ModelPrice,
    *,
    requests: int = 1,
    ok: bool = True,
    error_type: str = "",
    skill: str = "",
    run_urn=None,
    duration_ms: int = 0,
) -> AiCall:
    """Book a service call at the price per request; a failed call is booked without cost."""
    cost = Decimal(0)
    if ok:
        cost = price.per_request * requests
        if price.currency == ModelPrice.Currency.USD:
            cost *= Decimal(settings.JEEVES_USD_EUR_RATE)
    return _book(
        choice,
        AiCall.Kind.SERVICE,
        AiCall.Status.OK if ok else AiCall.Status.ERROR,
        skill=skill,
        run_urn=run_urn,
        cost=cost.quantize(Decimal("0.000001")),
        duration_ms=duration_ms,
        error_type=error_type[:100],
    )
