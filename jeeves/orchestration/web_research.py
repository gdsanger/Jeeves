"""Web researches (ADR 0087): start one, take over its report, and what a person does with it.

- ``start`` stores the person's question and limits as a ``WebResearch`` and submits the agent
  ``web-research`` (``JEEVES_WEB_RESEARCH_AGENT``) with exactly those settings as the task's
  inputs. The web context source reads them from the task, never from a model.
- ``apply`` copies the report of the task's last ``research-report`` run into the research when
  the task ends (field by field, by code). ``refresh`` does the same for a research whose task
  ended without the job getting there (a timeout, a cancelled task).
- Follow-ups start only by a click: ``archive`` indexes the report as a source of kind
  ``research`` in the context, ``to_todo`` captures a todo, ``propose_issue`` a category C
  proposal for Agira's ``create_item`` with project and type the person picked from Agira's
  lists, and ``mail_initial`` prefills "Neue Mail" (the mail is the usual proposal there).

The report's text is model output: it is shown escaped (``jeeves_text``) and leaves Jeeves only
in a proposal the person approves.
"""

from __future__ import annotations

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.models import Tool
from jeeves.connections.web import Refused, normalize
from jeeves.context import service as context_service
from jeeves.context.models import Matter, Source
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills import web_sources
from jeeves.skills.models import SkillRun, WebQuery, WebSource
from jeeves.skills.sources import agira_item_type_list, agira_project_list

from . import todos
from .models import Task, WebResearch
from .service import OfferError, submit

QUESTION_MAX = 4000
GUIDING_MAX = 10
GUIDING_ITEM_MAX = 500
INSTRUCTIONS_MAX = 2000
AGIRA_CONNECTION = "agira"
AGIRA_TOOL = "create_item"
ISSUE_SKILL = "web-research-issue"
TITLE_MAX = 200
TASK_ENDED = (Task.Status.DONE, Task.Status.FAILED, Task.Status.CANCELLED)


def agent_name() -> str:
    return settings.JEEVES_WEB_RESEARCH_AGENT


def _lines(text: str, *, limit: int, length: int) -> list[str]:
    items = []
    for line in (text or "").splitlines():
        line = " ".join(line.split()).lstrip("-•* ").strip()
        if line:
            items.append(line[:length])
    return items[:limit]


def task_inputs(research: WebResearch) -> dict:
    """The agent's inputs: the person's settings, nothing else (the web source trusts them)."""
    inputs = {
        "question": research.question,
        "max_rounds": research.max_rounds,
        "pages_per_round": research.pages_per_round,
    }
    for key in ("guiding_questions", "urls", "allowed_domains", "blocked_domains"):
        if getattr(research, key):
            inputs[key] = list(getattr(research, key))
    if research.instructions:
        inputs["instructions"] = research.instructions
    if research.background:
        inputs["background"] = research.background
    if research.matter_urn:
        inputs["matter_urn"] = research.matter_urn
    if research.source_urns:
        inputs["source_urns"] = list(research.source_urns)
    return inputs


BACKGROUND_MAX = 4000
SOURCES_MAX = 5


def background_choices(by_user, source_urns=()) -> tuple[list[Matter], list[Source]]:
    """What the start form offers as background: the person's open matters, and the sources
    named (from a source page or the posted form) that are still in the context."""
    open_matters = list(
        Matter.objects.filter(on_behalf_of=by_user, status__in=Matter.OPEN).order_by("title")
    )
    wanted = [str(u) for u in source_urns if u][: SOURCES_MAX + 1]
    sources = {
        s.urn: s
        for s in Source.objects.filter(urn__in=wanted).exclude(status=Source.Status.REMOVED)
    }
    return open_matters, [sources[u] for u in dict.fromkeys(wanted) if u in sources]


def matter_of(research: WebResearch) -> Matter | None:
    pk = research.matter_urn.removeprefix("jeeves:matter:")
    if not pk.isdigit():
        return None
    return Matter.objects.filter(pk=int(pk), on_behalf_of=research.on_behalf_of).first()


def _matter_urn(matter, by_user) -> str:
    """A matter the person owns, as URN; accepts a Matter, its pk or URN, or nothing."""
    if matter in (None, ""):
        return ""
    if isinstance(matter, Matter):
        pk = matter.pk
    else:
        text = str(matter).removeprefix("jeeves:matter:")
        pk = int(text) if text.isdigit() else None
    found = Matter.objects.filter(pk=pk, on_behalf_of=by_user).first() if pk else None
    if found is None:
        raise OfferError("Diesen Vorgang gibt es nicht.", reason="matter")
    return str(found.urn)


def _source_urns(urns) -> list[str]:
    """Sources from the context, as the person picked them; removed ones are refused."""
    found = []
    for urn in urns or []:
        urn = str(urn).strip()
        if not urn or urn in found:
            continue
        source = Source.objects.filter(urn=urn).first()
        if source is None or source.status == Source.Status.REMOVED:
            raise OfferError("Diese Quelle gibt es im Kontext nicht.", reason="source")
        found.append(urn)
    if len(found) > SOURCES_MAX:
        raise OfferError("Höchstens fünf Quellen.", reason="too_many_sources")
    return found


def start(
    question: str,
    *,
    by_user,
    guiding_questions: str = "",
    instructions: str = "",
    urls: str = "",
    allowed_domains: str = "",
    blocked_domains: str = "",
    max_rounds: int = 4,
    pages_per_round: int | None = None,
    contexts=(),
    background: str = "",
    matter=None,
    source_urns=(),
) -> WebResearch:
    """Store the research and submit the agent. Raises ``OfferError`` on bad input."""
    if not agent_name():
        raise OfferError("Web-Recherchen sind ausgeschaltet.", reason="disabled")
    question = (question or "").strip()
    if not question:
        raise OfferError("Die Recherche braucht eine Frage.", reason="empty")
    if len(question) > QUESTION_MAX:
        raise OfferError("Die Frage ist zu lang.", reason="too_long")
    url_list = []
    for raw in _lines(urls, limit=web_sources.URLS_MAX + 1, length=2000):
        try:
            url_list.append(normalize(raw))
        except Refused as exc:
            raise OfferError(f"Adresse {raw!r} geht nicht.", reason="bad_url") from exc
    if len(url_list) > web_sources.URLS_MAX:
        raise OfferError("Höchstens zehn Adressen.", reason="too_many_urls")
    rounds_max = settings.JEEVES_WEB_ROUNDS_MAX
    pages_max = settings.JEEVES_WEB_PAGES_PER_ROUND_MAX
    pages = pages_per_round or settings.JEEVES_WEB_PAGES_PER_ROUND
    background = (background or "").strip()
    if len(background) > BACKGROUND_MAX:
        raise OfferError("Der Hintergrund ist zu lang.", reason="too_long")
    matter_urn = _matter_urn(matter, by_user)
    sources = _source_urns(source_urns)
    if not 1 <= int(max_rounds) <= rounds_max or not 1 <= int(pages) <= pages_max:
        raise OfferError("Runden oder Seiten außerhalb der Grenzen.", reason="limits")
    with transaction.atomic():
        research = WebResearch.objects.create(
            question=question,
            guiding_questions=_lines(guiding_questions, limit=GUIDING_MAX, length=GUIDING_ITEM_MAX),
            instructions=(instructions or "").strip()[:INSTRUCTIONS_MAX],
            urls=url_list,
            allowed_domains=web_sources._domains(_lines(allowed_domains, limit=20, length=253)),
            blocked_domains=web_sources._domains(_lines(blocked_domains, limit=20, length=253)),
            background=background,
            matter_urn=matter_urn,
            source_urns=sources,
            max_rounds=int(max_rounds),
            pages_per_round=int(pages),
            contexts=list(contexts),
            on_behalf_of=by_user,
        )
        task = submit(
            Task.Kind.AGENT,
            agent_name(),
            task_inputs(research),
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(research.urn),
            contexts=research.contexts,
            followup=Task.Followup.WEB_RESEARCH,
        )
        research.task_urn = str(task.urn)
        research.save(update_fields=["task_urn", "updated_at"])
        audit.record(
            action="orchestration.web_research_started",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=research.urn,
            details={
                "task": str(task.urn),
                "max_rounds": research.max_rounds,
                "urls": len(url_list),
                "background": bool(background),
                "matter": bool(matter_urn),
                "sources": len(sources),
            },
        )
    return research


def again(research: WebResearch, *, by_user) -> WebResearch:
    """A new research with the same settings (the old one and its report stay)."""
    return start(
        research.question,
        by_user=by_user,
        guiding_questions="\n".join(research.guiding_questions),
        instructions=research.instructions,
        urls="\n".join(research.urls),
        allowed_domains="\n".join(research.allowed_domains),
        blocked_domains="\n".join(research.blocked_domains),
        max_rounds=research.max_rounds,
        pages_per_round=research.pages_per_round,
        contexts=research.contexts,
        background=research.background,
        matter=research.matter_urn,
        source_urns=research.source_urns,
    )


def _task(research: WebResearch) -> Task | None:
    try:
        task_id = URN.parse(research.task_urn).id
    except InvalidURN:
        return None
    return Task.objects.filter(pk=int(task_id)).first() if task_id.isdigit() else None


def _text(value, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def apply(task: Task) -> WebResearch | None:
    """Take the report of an ended task into its research. Never over a finished research."""
    with transaction.atomic():
        research = WebResearch.objects.select_for_update().filter(task_urn=str(task.urn)).first()
        if research is None or research.status != WebResearch.Status.RUNNING:
            return research
        agent_run = AgentRun.objects.filter(task_urn=str(task.urn)).order_by("-pk").first()
        report_run = (
            SkillRun.objects.filter(
                task_urn=str(task.urn),
                skill=settings.JEEVES_WEB_RESEARCH_REPORT_SKILL,
                status__in=(SkillRun.Status.OK, SkillRun.Status.UNCLEAR),
            )
            .order_by("-started_at", "-pk")
            .first()
        )
        result = report_run.result if report_run is not None else None
        if isinstance(result, dict) and _text(result.get("report"), 60_000):
            research.status = WebResearch.Status.READY
            research.unclear = report_run.status != SkillRun.Status.OK
            research.title = _text(result.get("title"), TITLE_MAX)
            research.answer = _text(result.get("answer"), 3000)
            research.report = _text(result.get("report"), 60_000)
            questions = result.get("open_questions")
            research.open_questions = [
                q.strip()[:500] for q in questions or [] if isinstance(q, str) and q.strip()
            ][:10]
            research.error_type = ""
        else:
            research.status = WebResearch.Status.FAILED
            research.error_type = (
                (agent_run.error_type if agent_run else "") or task.error_type or "no_report"
            )[:100]
        research.cost_eur = agent_run.cost_eur if agent_run is not None else 0
        research.finished_at = timezone.now()
        research.save()
        audit.record(
            action="orchestration.web_research_finished",
            on_behalf_of=research.on_behalf_of,
            object_urn=research.urn,
            cost_eur=research.cost_eur,
            details={
                "status": research.status,
                "error_type": research.error_type,
                "pages": WebSource.objects.filter(
                    task_urn=research.task_urn, status=WebSource.Status.READ
                ).count(),
                "queries": WebQuery.objects.filter(task_urn=research.task_urn)
                .exclude(query="")
                .count(),
            },
        )
    return research


def refresh(research: WebResearch) -> WebResearch:
    """A running research whose task already ended (timeout, cancelled) takes its end now."""
    if research.status != WebResearch.Status.RUNNING:
        return research
    task = _task(research)
    if task is None:
        return research
    if task.status in TASK_ENDED:
        return apply(task) or research
    return research


def pages(research: WebResearch) -> list[WebSource]:
    return web_sources.read_pages(research.task_urn) if research.task_urn else []


def queries(research: WebResearch) -> list[WebQuery]:
    if not research.task_urn:
        return []
    return list(WebQuery.objects.filter(task_urn=research.task_urn).exclude(query=""))


def refused(research: WebResearch) -> list[WebSource]:
    if not research.task_urn:
        return []
    return list(
        WebSource.objects.filter(task_urn=research.task_urn, status=WebSource.Status.REFUSED)
    )


def rounds(research: WebResearch) -> list[SkillRun]:
    if not research.task_urn:
        return []
    return list(
        SkillRun.objects.filter(
            task_urn=research.task_urn, skill=settings.JEEVES_WEB_RESEARCH_ROUND_SKILL
        ).order_by("started_at", "pk")
    )


def markdown(research: WebResearch) -> str:
    """The whole report as Markdown: what is exported, archived and handed on."""
    parts = [f"# {research.display_title}", ""]
    parts += [f"**Frage:** {research.question}", ""]
    if research.guiding_questions:
        parts.append("**Leitfragen:**")
        parts += [f"- {q}" for q in research.guiding_questions]
        parts.append("")
    if research.answer:
        parts += ["## Kurzantwort", "", research.answer, ""]
    if research.report:
        parts += [research.report.strip(), ""]
    if research.open_questions:
        parts += ["## Offene Fragen", ""] + [f"- {q}" for q in research.open_questions] + [""]
    read = pages(research)
    if read and "## Quellen" not in research.report:
        parts += ["## Gelesene Seiten", ""]
        parts += [f"- {p.title or p.url}: {p.url}" for p in read]
        parts.append("")
    stamp = timezone.localtime(research.finished_at or research.created_at)
    parts.append(f"Web-Recherche von Jeeves, {stamp:%d.%m.%Y %H:%M}.")
    return "\n".join(parts).strip() + "\n"


def _ready(research: WebResearch) -> None:
    if research.status != WebResearch.Status.READY:
        raise OfferError("Die Recherche hat noch keinen Bericht.", reason="not_ready")


def archive(research: WebResearch, *, by_user) -> WebResearch:
    """Keep the report in Jeeves' context (kind ``research``) so the search finds it again."""
    _ready(research)
    context_service.index_text(
        str(research.urn),
        kind="research",
        title=research.display_title[:300],
        text=markdown(research),
        contexts=research.contexts,
        metadata={"question": research.question[:300]},
        embed=False,
    )
    research.archived_at = timezone.now()
    research.save(update_fields=["archived_at", "updated_at"])
    audit.record(
        action="orchestration.web_research_archived",
        on_behalf_of=by_user,
        actor_user=by_user,
        object_urn=research.urn,
    )
    return research


def todo_text(research: WebResearch) -> str:
    text = f"{research.display_title}\n\n{research.answer}".strip()
    link = f"\n\nAus der Web-Recherche {research.urn}"
    return text[: todos.TEXT_MAX - len(link)] + link


def to_todo(research: WebResearch, *, by_user):
    _ready(research)
    if research.todo_urn:
        raise OfferError("Daraus ist schon eine Aufgabe entstanden.", reason="already")
    todo = todos.capture(todo_text(research), by_user=by_user)
    research.todo_urn = str(todo.urn)
    research.save(update_fields=["todo_urn", "updated_at"])
    return todo


def mail_initial(research: WebResearch) -> dict:
    """Prefill for "Neue Mail": subject and text from the report; sender and recipient stay
    the person's."""
    _ready(research)
    text = f"{research.answer}\n\n{research.report}".strip()
    return {"subject": research.display_title[:255], "text": text[:20_000]}


def issue_choices(by_user) -> dict:
    """Agira's projects and item types for the picker, each a list or a reason why not."""
    return {"projects": agira_project_list(by_user), "types": agira_item_type_list(by_user)}


def _proposal_of(urn: str) -> Proposal | None:
    try:
        proposal_id = URN.parse(urn).id
    except InvalidURN:
        return None
    return Proposal.objects.filter(pk=int(proposal_id)).first() if proposal_id.isdigit() else None


def issue_proposal(research: WebResearch) -> Proposal | None:
    return _proposal_of(research.issue_proposal_urn) if research.issue_proposal_urn else None


def propose_issue(
    research: WebResearch, *, by_user, project, item_type, title: str = ""
) -> Proposal:
    """Propose an Agira issue from the report. Project and type are the person's picks,
    checked against Agira's own lists; title and text come from the research."""
    _ready(research)
    lists = issue_choices(by_user)
    projects, types = lists["projects"], lists["types"]
    if isinstance(projects, str):
        raise OfferError(f"Agira-Projekte {projects}.", reason="agira_unavailable")
    try:
        project_id, type_id = int(project), int(item_type)
    except (TypeError, ValueError) as exc:
        raise OfferError("Projekt und Typ wählen.", reason="pick") from exc
    if not any(p["id"] == project_id for p in projects):
        raise OfferError("Unbekanntes Agira-Projekt.", reason="agira_project")
    if isinstance(types, str) or not any(t["id"] == type_id for t in types):
        raise OfferError("Unbekannter Agira-Typ.", reason="agira_type")
    tool = Tool.objects.filter(connection__slug=AGIRA_CONNECTION, name=AGIRA_TOOL).first()
    if tool is None:
        raise OfferError("Agira create_item ist nicht im Katalog.", reason="unknown_tool")
    with transaction.atomic():
        research = WebResearch.objects.select_for_update().get(pk=research.pk)
        existing = issue_proposal(research)
        if existing is not None and existing.status in Proposal.OPEN:
            raise OfferError("Das Issue ist schon vorgeschlagen.", reason="already_proposed")
        arguments = {
            "project_id": project_id,
            "type_id": type_id,
            "title": ((title or "").strip() or research.display_title)[:TITLE_MAX],
            "description": markdown(research),
        }
        proposal = approvals.create(
            skill=ISSUE_SKILL,
            run_urn=str(research.urn),
            category="C",
            title=f"Issue anlegen: {arguments['title']}",
            actions=[
                {
                    "name": "create_issue",
                    "connection": AGIRA_CONNECTION,
                    "tool": AGIRA_TOOL,
                    "arguments": arguments,
                    "target_args": sorted(set(tool.target_args or []) & set(arguments)),
                }
            ],
            on_behalf_of=research.on_behalf_of,
            summary=(
                f"Aus der Web-Recherche „{research.display_title}“ (Agira-Projekt {project_id})."
            ),
        )
        research.issue_proposal_urn = str(proposal.urn)
        research.save(update_fields=["issue_proposal_urn", "updated_at"])
    return proposal
