"""Write a skill in the Studio, in a conversation with Jeeves (ADR 0068).

1. **Start** (``start``): the person describes what a skill should do. A ``SkillChat`` is created
   and one round of the skill ``author-skill`` is queued. Its prompt gets the conversation as
   input and the catalogue (existing skills, tools with their classification, models with a
   price, the format reference) as its own section, built by code.
2. **Apply** (``apply_round``): the skill writes nothing. Code reads its result: either up to five
   questions, stored on the conversation, or two files, stored as a ``SkillDraft`` through
   ``jeeves.skills.drafts.save`` (the same drafts the MCP server saves, linted the same way) and
   checked against this instance by ``jeeves.skills.catalogue.review`` (missing or unclassified
   tools, a model without price, category A that writes). A draft the linter refuses gets **one**
   automatic repair round with the problems; after that the person sees them.
3. **Reply** (``reply``): the person answers the questions or asks for changes; the next round
   gets the conversation and the current draft.
4. **Accept** (``accept``): only the person's click in the app, through ``drafts.accept``: the
   files land in ``JEEVES_LOCAL_SKILLS_DIR`` and the skill can be used at once. Repository skills
   are never written here; a missing tool, connection or context source is code and is named as
   such (a pull request), never improvised in a draft.

Rounds per conversation are capped (``MAX_ROUNDS``); costs are visible per conversation.
"""

from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from jeeves.ai.models import AiCall
from jeeves.audit import service as audit
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills import catalogue
from jeeves.skills import drafts as skill_drafts
from jeeves.skills.definition import NAME_RE, skills_dir
from jeeves.skills.models import SkillDraft, SkillRun

from .models import SkillChat, Task
from .service import OfferError, submit

TEXT_MAX = 8_000
TITLE_MAX = 120
QUESTIONS_MAX = 5
QUESTION_CHARS = 500
SUMMARY_CHARS = 2_000
CONVERSATION_MAX = 30_000
MAX_ROUNDS = 12
MAX_REPAIRS = 1
# ``check`` turns are written by code (linter, name check), never by the model or the person.
PERSON, JEEVES, CHECK = "person", "jeeves", "check"


def skill_name() -> str:
    return settings.JEEVES_SKILL_AUTHOR_SKILL


def _chat_of(urn: str) -> SkillChat | None:
    try:
        parsed = URN.parse(str(urn))
    except InvalidURN:
        return None
    if parsed.system != "jeeves" or parsed.type != "skillchat" or not parsed.id.isdigit():
        return None
    return SkillChat.objects.filter(pk=int(parsed.id)).first()


def _turn(role: str, text: str) -> dict:
    return {"role": role, "text": text, "at": timezone.now().isoformat()}


def _clean_text(text) -> str:
    text = (text or "").strip() if isinstance(text, str) else ""
    if not text:
        raise OfferError("Bitte beschreibe, was der Skill tun soll.", reason="empty")
    if len(text) > TEXT_MAX:
        raise OfferError("Die Beschreibung ist zu lang.", reason="too_long")
    return text


def _title(text: str) -> str:
    first = " ".join(text.splitlines()[0].split()) if text else ""
    return first if len(first) <= TITLE_MAX else first[: TITLE_MAX - 1] + "…"


def start(text: str, *, by_user) -> SkillChat:
    """Start a conversation with the person's description and queue the first round."""
    if not skill_name():
        raise OfferError("Skills im Studio zu erstellen ist ausgeschaltet.", reason="disabled")
    text = _clean_text(text)
    with transaction.atomic():
        chat = SkillChat.objects.create(
            title=_title(text), turns=[_turn(PERSON, text)], on_behalf_of=by_user
        )
        audit.record(
            action="orchestration.skill_chat_started",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=chat.urn,
        )
        _round(chat)
    return chat


def reply(chat: SkillChat, text: str, *, by_user) -> SkillChat:
    """The person's answer or change request; queues the next round."""
    text = _clean_text(text)
    with transaction.atomic():
        chat = SkillChat.objects.select_for_update().get(pk=chat.pk)
        if chat.status == SkillChat.Status.THINKING:
            raise OfferError("Jeeves arbeitet gerade an der letzten Antwort.", reason="busy")
        chat.turns = [*chat.turns, _turn(PERSON, text)]
        chat.repairs = 0
        chat.save(update_fields=["turns", "repairs", "updated_at"])
        _round(chat)
    return chat


def _transcript(chat: SkillChat) -> str:
    names = {PERSON: "Christian", JEEVES: "Jeeves", CHECK: "Prüfung (Code)"}
    lines = [f"{names.get(t.get('role'), '?')}: {t.get('text', '')}" for t in chat.turns]
    text = "\n\n".join(lines)
    # The newest turns matter most; cut from the front if the conversation grows long.
    return text if len(text) <= CONVERSATION_MAX else "[…]\n" + text[-(CONVERSATION_MAX - 4) :]


def _inputs(chat: SkillChat) -> dict:
    inputs: dict = {"conversation": _transcript(chat)}
    draft = chat.draft
    if draft is not None:
        inputs["previous_draft"] = {
            "name": draft.name,
            "skill_md": draft.skill_md,
            "jeeves_yaml": draft.jeeves_yaml,
            "problems": list(draft.problems or []),
            "hints": list(chat.hints or []),
        }
    return inputs


def _round(chat: SkillChat) -> Task:
    """Queue one round (one model call). Called inside a transaction holding the chat."""
    if chat.rounds >= MAX_ROUNDS:
        raise OfferError(
            "Dieses Gespräch hat die Höchstzahl an Runden erreicht. Starte ein neues.",
            reason="too_many_rounds",
        )
    task = submit(
        Task.Kind.SKILL,
        skill_name(),
        _inputs(chat),
        on_behalf_of=chat.on_behalf_of,
        origin=Task.Origin.USER,
        origin_urn=str(chat.urn),
        followup=Task.Followup.AUTHOR_SKILL,
    )
    SkillChat.objects.filter(pk=chat.pk).update(
        status=SkillChat.Status.THINKING,
        error_type="",
        task_urn=str(task.urn),
        rounds=chat.rounds + 1,
        updated_at=timezone.now(),
    )
    chat.rounds += 1
    chat.task_urn = str(task.urn)
    chat.status = SkillChat.Status.THINKING
    return task


def _failure(run: SkillRun | None) -> str:
    if run is None:
        return "timeout"
    if run.status == SkillRun.Status.UNCLEAR:
        return "unclear"
    return (run.error_type or run.status or "error")[:100]


def _questions(result: dict) -> list[str]:
    raw = result.get("questions")
    if not isinstance(raw, list):
        return []
    items = [q.strip()[:QUESTION_CHARS] for q in raw if isinstance(q, str) and q.strip()]
    return items[:QUESTIONS_MAX]


def _text(value, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def apply_round(task: Task, run: SkillRun | None) -> bool:
    """Apply one round's result to its conversation (code writes, not the model)."""
    with transaction.atomic():
        chat = _chat_of(task.origin_urn)
        if chat is None:
            return False
        chat = SkillChat.objects.select_for_update().get(pk=chat.pk)
        if chat.task_urn != str(task.urn):
            return False  # a newer round has been queued; this one is stale
        result = run.result if run is not None else None
        if run is None or run.status != SkillRun.Status.OK or not isinstance(result, dict):
            return _fail(chat, _failure(run))
        if result.get("kind") == "questions":
            questions = _questions(result)
            if not questions:
                return _fail(chat, "no_questions")
            chat.questions = questions
            chat.turns = [*chat.turns, _turn(JEEVES, "\n".join(f"- {q}" for q in questions))]
            chat.status = SkillChat.Status.QUESTIONS
            chat.error_type = ""
            chat.save()
            _audit(chat, run, "questions")
            return True
        if result.get("kind") != "draft":
            return _fail(chat, "result_invalid")
        return _apply_draft(chat, run, result)


def _fail(chat: SkillChat, error_type: str) -> bool:
    chat.status = SkillChat.Status.FAILED
    chat.error_type = error_type
    chat.save(update_fields=["status", "error_type", "updated_at"])
    return False


def _apply_draft(chat: SkillChat, run: SkillRun, result: dict) -> bool:
    name = _text(result.get("name"), 64)
    skill_md = result.get("skill_md") if isinstance(result.get("skill_md"), str) else ""
    jeeves_yaml = result.get("jeeves_yaml") if isinstance(result.get("jeeves_yaml"), str) else ""
    summary = _text(result.get("summary"), SUMMARY_CHARS) or "Entwurf erstellt."
    if not NAME_RE.match(name) or not skill_md.strip() or not jeeves_yaml.strip():
        return _fail(chat, "result_invalid")
    if (skills_dir() / name).is_dir():
        # A repository skill changes through git only. Ask the model once for another name.
        chat.turns = [*chat.turns, _turn(JEEVES, summary)]
        if not _can_repair(chat):
            chat.save(update_fields=["turns", "updated_at"])
            return _fail(chat, "repo_skill")
        chat.repairs += 1
        chat.turns.append(
            _turn(
                CHECK,
                f"„{name}“ ist ein Skill aus dem Repository und kann nicht über einen Entwurf "
                "geändert werden. Bitte einen neuen Namen wählen.",
            )
        )
        chat.save()
        _round(chat)
        return True
    previous = chat.draft
    draft = skill_drafts.save(
        name, skill_md, jeeves_yaml, on_behalf_of=chat.on_behalf_of, note=f"Studio: {chat.title}"
    )
    if (
        previous is not None
        and previous.pk != draft.pk
        and previous.status == SkillDraft.Status.DRAFT
        and previous.name != draft.name
    ):
        skill_drafts.supersede(previous)
    chat.draft = draft
    chat.questions = []
    chat.hints = catalogue.review(name, jeeves_yaml)
    chat.needs_code = result.get("needs_code") is True
    chat.code_needs = _text(result.get("code_needs"), 4000) if chat.needs_code else ""
    chat.turns = [*chat.turns, _turn(JEEVES, summary)]
    chat.error_type = ""
    if draft.problems and _can_repair(chat):
        # One automatic repair: the next round sees the linter's problems in previous_draft.
        chat.repairs += 1
        chat.turns.append(
            _turn(
                CHECK, "Der Linter meldet Probleme:\n" + "\n".join(f"- {p}" for p in draft.problems)
            )
        )
        chat.save()
        _round(chat)
        _audit(chat, run, "repair")
        return True
    chat.status = SkillChat.Status.DRAFTED
    chat.save()
    _audit(chat, run, "draft")
    return True


def _can_repair(chat: SkillChat) -> bool:
    return chat.repairs < MAX_REPAIRS and chat.rounds < MAX_ROUNDS


def _audit(chat: SkillChat, run: SkillRun, outcome: str) -> None:
    audit.record(
        action="orchestration.skill_chat_round",
        on_behalf_of=chat.on_behalf_of,
        object_urn=chat.urn,
        skill=f"skill:{run.skill}",
        details={"run": str(run.urn), "outcome": outcome, "round": chat.rounds},
    )


def accept(chat: SkillChat, *, by_user) -> SkillChat:
    """The person accepts the conversation's draft in the app; the skill is active at once."""
    if chat.draft is None:
        raise OfferError("Es gibt noch keinen Entwurf.", reason="no_draft")
    if chat.status == SkillChat.Status.THINKING:
        raise OfferError("Jeeves arbeitet gerade an einer neuen Fassung.", reason="busy")
    try:
        skill_drafts.accept(chat.draft, by_user=by_user)
    except skill_drafts.DraftError as exc:
        raise OfferError(str(exc), reason=exc.reason) from exc
    SkillChat.objects.filter(pk=chat.pk).update(
        status=SkillChat.Status.CLOSED, updated_at=timezone.now()
    )
    chat.refresh_from_db()
    return chat


def close(chat: SkillChat, *, by_user) -> SkillChat:
    """End the conversation; an open draft of it is discarded."""
    with transaction.atomic():
        chat = SkillChat.objects.select_for_update().get(pk=chat.pk)
        draft = chat.draft
        if draft is not None and draft.status == SkillDraft.Status.DRAFT:
            skill_drafts.discard(draft, by_user=by_user)
        chat.status = SkillChat.Status.CLOSED
        chat.save(update_fields=["status", "updated_at"])
        audit.record(
            action="orchestration.skill_chat_closed",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=chat.urn,
        )
    return chat


def open_chats(user):
    return SkillChat.objects.filter(on_behalf_of=user, status__in=SkillChat.OPEN)


def costs(chat: SkillChat) -> Decimal:
    """Booked model costs of all rounds of the conversation."""
    task_urns = [
        f"jeeves:task:{pk}"
        for pk in Task.objects.filter(origin_urn=str(chat.urn)).values_list("pk", flat=True)
    ]
    run_urns = [
        f"jeeves:run:{pk}"
        for pk in SkillRun.objects.filter(task_urn__in=task_urns).values_list("pk", flat=True)
    ]
    total = AiCall.objects.filter(run_urn__in=run_urns).aggregate(s=Sum("cost_eur"))["s"]
    return total or Decimal(0)


def draft_hints(draft: SkillDraft) -> list[str]:
    """Code checks of any open draft against this instance (also for drafts saved over MCP)."""
    return catalogue.review(draft.name, draft.jeeves_yaml)


def offered_where(name: str) -> list[str]:
    return catalogue.offered_where(name)
