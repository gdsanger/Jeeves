"""The single path to language models (ADR 0016).

Order for every call: resolve price, check monthly budget, call the provider, book the call.
Calls without a price entry are refused, so every cost is known. Prompts and outputs are never
stored or logged here; ``AiCall`` holds metadata only.

Budget modes (ADR 0114, ``jeeves.ai.budget``): ``observe`` (default) checks the booked month
as before. ``strict`` reserves a conservative upper bound of the call before the provider is
reached (one reservation per call, atomic across workers) and settles the real cost once.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from jeeves.core.urn import URN

from . import budget
from .models import MTOK, AiCall, BudgetReservation, ModelPrice
from .providers import get_provider
from .providers.base import (
    ATTACHMENT_TYPES,
    ERROR_DETAIL_MAX,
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
    "ServiceTicket",
    "budget_left_eur",
    "background",
    "reconcile_reservation",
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
    """Booked costs of the current month in Europe/Berlin (reservations not included)."""
    return budget.booked_month()


def today_eur() -> Decimal:
    """Booked costs of today in Europe/Berlin."""
    return budget.booked_day()


# Interactive work (a click) and background work (schedules, autonomous tasks) can be given
# separate shares of the month in strict mode (ADR 0114). Unmarked work is interactive.
_priority: ContextVar[str] = ContextVar("jeeves_ai_priority", default="interactive")


@contextmanager
def background():
    """Mark the model calls made inside as background work."""
    token = _priority.set(BudgetReservation.Priority.BACKGROUND)
    try:
        yield
    finally:
        _priority.reset(token)


def health(hours: int = 24) -> str:
    """``ok``, ``warn`` (last call in the window failed) or ``idle`` (no call in the window)."""
    since = timezone.now() - timedelta(hours=hours)
    last = AiCall.objects.filter(created_at__gte=since).order_by("-created_at").first()
    if last is None:
        return "idle"
    return "ok" if last.status in (AiCall.Status.OK, AiCall.Status.REFUSED) else "warn"


@dataclass(frozen=True)
class Observation:
    """Start period and predicted cost. No hold or provider limits in observation mode."""

    month: date
    day: date
    estimate: Decimal | None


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
    error_detail="",
    reservation=None,
    observation=None,
):
    usage = usage or Usage()
    if reservation is not None:
        month, day = reservation.period_month, reservation.period_day
    elif observation:
        month, day = observation.month, observation.day
    else:
        month, day = budget.periods()
    call = AiCall.objects.create(
        estimate_eur=observation.estimate if observation else None,
        period_month=month,
        period_day=day,
        reservation=reservation,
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
        error_detail=error_detail[:ERROR_DETAIL_MAX],
    )
    if call.cost_eur > 0:
        budget.check_alerts(month)
    return call


# Quotes include output limits, retry exposure and the highest applicable price.
# Attachment sizes and prompt bytes are estimates. Paid external model calls in strict
# mode additionally require a verified ceiling covering the entire operation (ADR 0114).


def _strict_bound(choice, kind, bound):
    """Fixed-price searches and free local embeddings need no additional provider cap."""
    if kind == AiCall.Kind.SERVICE or (kind == AiCall.Kind.EMBED and bound == 0):
        return bound
    if choice.provider in ("anthropic", "embeddings"):
        key = f"{choice.provider}/{choice.model}/{kind}"
        cap = Decimal(str(settings.JEEVES_AI_VERIFIED_CAPS_EUR.get(key, 0)))
        if not cap.is_finite() or cap <= 0:
            raise budget.Refusal("unknown_bound")
        return max(bound, cap)
    return bound


def _to_eur_amount(price: ModelPrice, amount: Decimal) -> Decimal:
    if price.currency == ModelPrice.Currency.USD:
        amount *= Decimal(settings.JEEVES_USD_EUR_RATE)
    return amount


def _worst_eur(prices: list[ModelPrice], input_tokens: int, output_tokens: int) -> Decimal:
    worst = Decimal(0)
    for price in prices:
        rate = max(price.input_per_mtok, price.cache_read_per_mtok, price.cache_write_per_mtok)
        amount = Decimal(input_tokens) * rate + Decimal(output_tokens) * price.output_per_mtok
        worst = max(worst, _to_eur_amount(price, amount / MTOK))
    return worst


def _candidate_prices(choice: ModelChoice, price: ModelPrice) -> list[ModelPrice] | None:
    """Prices of every model that may answer; ``None`` if one of them has no price."""
    prices = [price]
    if choice.provider == "anthropic":
        from .providers.anthropic import FALLBACK_MODELS  # lazy: needs the SDK package

        if choice.model in FALLBACK_MODELS:
            for model in sorted(FALLBACK_MODELS - {choice.model}):
                other = _price_for(choice.provider, model)
                if other is None:
                    return None
                prices.append(other)
    return prices


def _attachment_tokens(attachment: Attachment) -> int:
    if attachment.media_type == "application/pdf":
        return min(len(attachment.data), int(settings.JEEVES_AI_PDF_TOKENS_MAX))
    return int(settings.JEEVES_AI_IMAGE_TOKENS)


def _text_bytes(request: CompletionRequest) -> int:
    size = len(request.system.encode())
    for message in request.messages:
        size += len(message.content.encode())
    if request.json_schema:
        size += len(json.dumps(request.json_schema).encode())
    return size


def _model_quote(request: CompletionRequest):
    """Bound and estimate of a text/structured call, as a function of the resolved price."""

    def quote(choice: ModelChoice, price: ModelPrice):
        prices = _candidate_prices(choice, price) if budget.is_strict() else [price]
        if prices is None:
            return None
        attachments = sum(_attachment_tokens(a) for m in request.messages for a in m.attachments)
        attempts = 1 + int(settings.JEEVES_AI_MAX_RETRIES)
        bound = _worst_eur(prices, _text_bytes(request) + attachments, request.max_tokens)
        estimate = _worst_eur(
            [price], _text_bytes(request) // 4 + attachments, request.max_tokens // 2
        )
        return bound * attempts, estimate

    return quote


def _embed_quote(texts: list[str]):
    def quote(choice: ModelChoice, price: ModelPrice):
        size = sum(len(t.encode()) for t in texts)
        attempts = 1 + int(settings.JEEVES_AI_MAX_RETRIES)
        return _worst_eur([price], size, 0) * attempts, _worst_eur([price], size // 4, 0)

    return quote


def _fixed_quote(amount: Decimal | None):
    def quote(choice: ModelChoice, price: ModelPrice):
        if amount is None:
            return None
        return Decimal(amount), Decimal(amount)

    return quote


def _guard(
    choice: ModelChoice, kind: str, skill: str, run_urn, *, quote=None
) -> tuple[ModelPrice, BudgetReservation | None, Observation | None]:
    """Price and budget check. Returns the price and, in strict mode, the reservation that holds
    the call's upper bound (``None`` in observation mode)."""
    if run_urn is not None and not isinstance(run_urn, URN):
        URN.parse(run_urn)
    price = _price_for(choice.provider, choice.model)
    if price is None:
        _book(choice, kind, AiCall.Status.NO_PRICE, skill=skill, run_urn=run_urn)
        raise NoPrice(f"No price for {choice.provider}/{choice.model}.", error_type="no_price")
    if not budget.is_strict():
        if month_to_date_eur() >= budget.monthly_budget():
            _book(choice, kind, AiCall.Status.BUDGET_EXCEEDED, skill=skill, run_urn=run_urn)
            raise BudgetExceeded("Monthly AI budget is used up.", error_type="budget_exceeded")
        quoted = quote(choice, price) if quote else None
        return price, None, Observation(*budget.periods(), quoted[1] if quoted else None)
    try:
        quoted = quote(choice, price) if quote else None
        if quoted is None:
            raise budget.Refusal("unknown_bound")
        reservation = budget.reserve(
            choice=choice,
            kind=kind,
            skill=skill,
            run_urn=run_urn,
            bound=_strict_bound(choice, kind, quoted[0]),
            estimate=quoted[1],
            priority=_priority.get(),
        )
    except budget.Refusal as refusal:
        _book(
            choice,
            kind,
            AiCall.Status.BUDGET_EXCEEDED,
            skill=skill,
            run_urn=run_urn,
            error_type=refusal.error_type,
        )
        raise BudgetExceeded(
            f"AI budget refused the call ({refusal.error_type}).", error_type=refusal.error_type
        ) from refusal
    return price, reservation, None


def _settle(
    choice,
    kind,
    price,
    *,
    skill,
    run_urn,
    started,
    served_model,
    usage,
    status,
    error_type="",
    error_detail="",
    reservation=None,
    observation=None,
    outcome="settle",
):
    """Book one call. With a reservation this is the single, idempotent settlement of it.

    ``outcome``: ``settle`` (cost known), ``release`` (provider provably not billed) or
    ``uncertain`` (it may have been billed: history row at zero, the upper bound stays held)."""
    if served_model and served_model != choice.model:
        price = _price_for(choice.provider, served_model) or price

    def book(res, cost=None):
        return _book(
            choice,
            kind,
            status,
            skill=skill,
            run_urn=run_urn,
            served_model=served_model,
            usage=usage,
            cost=_to_eur(price, usage) if cost is None else cost,
            duration_ms=int((time.monotonic() - started) * 1000),
            error_type=error_type,
            error_detail=error_detail,
            reservation=res,
            observation=observation,
        )

    if reservation is None:
        return book(None)
    if outcome == "uncertain":
        return budget.uncertain_call(
            reservation, error_type or "uncertain", lambda res: book(res, cost=0)
        )
    finish = budget.release if outcome == "release" else budget.settle
    calls = finish(reservation, lambda res: [book(res)], error_type=error_type)
    return calls[0] if calls else None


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
    price, reservation, observation = _guard(
        choice, kind, skill, run_urn, quote=_model_quote(request)
    )
    started = time.monotonic()
    common = dict(
        skill=skill,
        run_urn=run_urn,
        started=started,
        price=price,
        reservation=reservation,
        observation=observation,
    )
    try:
        completion = get_provider(choice.provider).complete(request)
    except ProviderRefusal as exc:
        _settle(
            choice,
            kind,
            served_model="",
            usage=exc.usage,
            status=AiCall.Status.REFUSED,
            error_type=exc.error_type,
            **common,
        )
        raise GatewayError("Model declined the request.", error_type="refusal") from exc
    except ProviderError as exc:
        _settle(
            choice,
            kind,
            served_model="",
            usage=exc.usage,
            status=AiCall.Status.ERROR,
            error_type=exc.error_type,
            error_detail=exc.detail,
            outcome=_failure_outcome(exc),
            **common,
        )
        raise GatewayError(str(exc), error_type=exc.error_type) from exc
    except BaseException:
        # A timeout of the worker (django-q raises a SystemExit subclass) or a crash: the call
        # may have been billed, so its upper bound stays counted until reconciled (ADR 0114).
        if reservation is not None:
            budget.mark_uncertain(reservation, "interrupted")
        raise
    _settle(
        choice,
        kind,
        served_model=completion.model,
        usage=completion.usage,
        status=AiCall.Status.OK,
        **common,
    )
    return completion


def error_details(run_urns) -> dict[str, str]:
    """The provider's explanation of the latest refused call of each run, by run URN."""
    urns = [str(urn) for urn in run_urns if urn]
    details: dict[str, str] = {}
    for urn, detail in (
        AiCall.objects.filter(run_urn__in=urns)
        .exclude(error_detail="")
        .order_by("created_at")
        .values_list("run_urn", "error_detail")
    ):
        details[urn] = detail
    return details


def _failure_outcome(exc: ProviderError) -> str:
    """How a failed provider call settles: free when the provider cannot have billed it,
    ``uncertain`` when it may have (timeout, connection loss, server error)."""
    usage = exc.usage
    if (
        usage.input_tokens
        or usage.output_tokens
        or usage.cache_read_tokens
        or usage.cache_write_tokens
    ):
        return "settle"
    return "release" if budget.is_definite_failure(exc.error_type) else "uncertain"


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
    texts = list(texts)
    price, reservation, observation = _guard(
        choice, kind, skill, run_urn, quote=_embed_quote(texts)
    )
    started = time.monotonic()
    common = dict(
        skill=skill,
        run_urn=run_urn,
        started=started,
        price=price,
        reservation=reservation,
        observation=observation,
    )
    try:
        result = get_provider(choice.provider).embed(model=choice.model, texts=texts)
    except ProviderError as exc:
        _settle(
            choice,
            kind,
            served_model="",
            usage=exc.usage,
            status=AiCall.Status.ERROR,
            error_type=exc.error_type,
            error_detail=exc.detail,
            outcome=_failure_outcome(exc),
            **common,
        )
        raise GatewayError(str(exc), error_type=exc.error_type) from exc
    except BaseException:
        if reservation is not None:
            budget.mark_uncertain(reservation, "interrupted")
        raise
    _settle(
        choice,
        kind,
        served_model=result.model,
        usage=result.usage,
        status=AiCall.Status.OK,
        **common,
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
    reservation: BudgetReservation | None = None
    observation: Observation | None = None


def begin_agent_session(
    choice: ModelChoice, *, skill: str = "", run_urn=None, cap_eur: Decimal | None = None
) -> AgentTicket:
    """Check price and monthly budget before a session. Raises ``NoPrice``/``BudgetExceeded``.

    ``cap_eur`` is the most the session may spend. In strict mode it is the reserved upper bound;
    without it the bound is unknown and the session is refused (ADR 0114)."""
    price, reservation, observation = _guard(
        choice, AiCall.Kind.AGENT, skill, run_urn, quote=_fixed_quote(cap_eur)
    )
    return AgentTicket(choice, price, skill, run_urn, time.monotonic(), reservation, observation)


def budget_left_eur(ticket: AgentTicket | None = None) -> Decimal:
    """What a new spend may still use this month. In strict mode held reservations count as
    spent, except the ticket's own."""
    spent = month_to_date_eur()
    if budget.is_strict():
        month = budget.periods()[0]
        spent += budget.reserved_total(month=month)
        if ticket is not None and ticket.reservation is not None:
            held = BudgetReservation.objects.filter(
                pk=ticket.reservation.pk, period_month=month, state__in=budget.HELD
            ).first()
            spent -= held.reserved_eur if held else Decimal(0)
    return max(budget.monthly_budget() - spent, Decimal(0))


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
    duration_ms = int((time.monotonic() - ticket.started) * 1000)
    status = AiCall.Status.OK if ok else AiCall.Status.ERROR
    reservation = ticket.reservation

    def book_all(res) -> list[AiCall]:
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
                    reservation=res,
                    observation=ticket.observation,
                )
            ]
        calls = []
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
                    reservation=res,
                    observation=(
                        Observation(ticket.observation.month, ticket.observation.day, Decimal(0))
                        if calls and ticket.observation
                        else ticket.observation
                    ),
                )
            )
        return calls

    if reservation is None:
        return book_all(None)
    # One reservation, one settlement, however many models the session used (ADR 0114).
    if not usage_by_model:
        if fallback_cost_eur or ok:
            # Timeout or crash: what it spent is unknown. History row at zero; the cap stays held
            # until an operator reconciles it.
            call = budget.uncertain_call(
                reservation,
                error_type or "cost_unknown",
                lambda res: _book(
                    ticket.choice,
                    AiCall.Kind.AGENT,
                    status,
                    skill=ticket.skill,
                    run_urn=ticket.run_urn,
                    duration_ms=duration_ms,
                    error_type=(error_type or "cost_unknown")[:100],
                    reservation=res,
                ),
            )
            return [call] if call else []
        # Never started (e.g. the clone failed): nothing was spent.
        return budget.release(reservation, book_all, error_type=error_type)
    return budget.settle(reservation, book_all, error_type=error_type)


@dataclass(frozen=True)
class ServiceTicket:
    """What ``begin_service_call`` hands to ``settle_service_call``: the price and, in strict
    mode, the reservation that holds the call's cost."""

    price: ModelPrice
    reservation: BudgetReservation | None = None
    observation: Observation | None = None


def begin_service_call(
    choice: ModelChoice, *, skill: str = "", run_urn=None, requests: int = 1
) -> ServiceTicket:
    """Check price and monthly budget before a paid service call that is not a model, such as a
    web search (ADR 0087). Raises ``NoPrice``/``BudgetExceeded`` like a model call. The upper
    bound a strict budget reserves is ``requests`` times the price per request."""

    if requests < 1:
        raise ValueError("A service ticket must cover at least one request")

    def quote(choice, price):
        amount = _to_eur_amount(price, price.per_request * requests)
        return amount, amount

    price, reservation, observation = _guard(
        choice, AiCall.Kind.SERVICE, skill, run_urn, quote=quote
    )
    return ServiceTicket(price, reservation, observation)


def settle_service_call(
    choice: ModelChoice,
    ticket: ServiceTicket | ModelPrice,
    *,
    requests: int = 1,
    ok: bool = True,
    error_type: str = "",
    skill: str = "",
    run_urn=None,
    duration_ms: int = 0,
) -> AiCall:
    """Book a service call at the price per request; a failed call is booked without cost."""
    if isinstance(ticket, ModelPrice):
        ticket = ServiceTicket(ticket)
    price, reservation = ticket.price, ticket.reservation
    cost = Decimal(0)
    if ok:
        cost = _to_eur_amount(price, price.per_request * requests)

    def book(res):
        return _book(
            choice,
            AiCall.Kind.SERVICE,
            AiCall.Status.OK if ok else AiCall.Status.ERROR,
            skill=skill,
            run_urn=run_urn,
            cost=cost.quantize(Decimal("0.000001")),
            duration_ms=duration_ms,
            error_type=error_type[:100],
            reservation=res,
            observation=ticket.observation,
        )

    if reservation is None:
        return book(None)
    if not ok and not budget.is_definite_failure(error_type):
        return budget.uncertain_call(reservation, error_type or "service_failure", book)
    finish = budget.settle if ok else budget.release
    calls = finish(reservation, lambda res: [book(res)], error_type=error_type)
    return calls[0]


def reconcile_reservation(reservation_id: int, actual_eur: Decimal) -> list[AiCall]:
    """Operator path for an uncertain reservation: close it with the cost the provider billed
    (zero frees the money). The cost is booked as one ``AiCall`` of the reservation's period."""
    reservation = BudgetReservation.objects.get(pk=reservation_id)

    def book(res, actual):
        return [
            _book(
                ModelChoice(res.provider, res.model),
                res.kind,
                AiCall.Status.ERROR,
                skill=res.skill,
                run_urn=res.run_urn,
                cost=actual,
                error_type="reconciled",
                reservation=res,
            )
        ]

    return budget.reconcile(reservation, Decimal(actual_eur), book=book)
