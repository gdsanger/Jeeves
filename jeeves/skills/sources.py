"""Extra prompt sections a skill declares under ``context_sources`` in ``jeeves.yaml``.

Code gathers the material before the model call; each source becomes its own named section,
never mixed with the inputs or with another source, and all of it counts as data, never as
instructions. Every source is optional at runtime: if a connection is missing, a tool is not
classified *read* or a call fails, the section says so and the run goes on. Nothing here writes.

- ``sentry_issue``: details of the Sentry issue ``inputs.sentry_issue`` from Sentry's
  ``get_issue_details`` (connection ``sentry``), shortened to a readable size.
- ``search``: hits from Jeeves' own context index (Outline, uploads, mail) for the issue's title
  and culprit, or for a todo's text (``inputs.todo_urn``, the todo itself left out), through
  ``jeeves.context`` like every other chunk query.
- ``agira_open_items``: open items of the Agira project the rules choose for this run
  (``targets.agira_project``), from Agira's ``list_open_items`` (connection ``agira``), so the
  model can point out a likely duplicate. The rules are evaluated here only to *read* that
  target; the decision that counts is taken after the model call, as for every run.
- ``agira_projects``: names of the Agira projects from Agira's ``list_projects`` (connection
  ``agira``), so a todo can name the product it is about the way the rules know it.
- ``agira_similar``: Agira items that look like the same case (ADR 0057). Agira has no search
  tool, so code ranks the compact item list (``list_items_overview``: open items and items closed
  in the last 90 days, all projects) by shared words with the source and fetches the best few in
  full (``get_item``: description and solution). The model only reads the result.
- ``agira_item``: the Agira item a person named as the reference of a support case
  (``inputs.agira_item``, ADR 0078), read with ``get_item`` (title, status, description,
  solution). The number is the person's, never a model's.
- ``skill_catalogue``: what a new skill can build on (existing skills, the tool catalogue with
  its classifications, models with a price, the format reference), for the skill that writes
  skills in the Studio (``jeeves.skills.catalogue``, ADR 0068). Read from the database and the
  repository only; no tool call.
- ``web`` and ``web_findings``: one round of a web research and what earlier rounds found
  (``jeeves.skills.web_sources``, ADR 0087). Only these get the run's task, the task's own
  inputs and the run's URN. ``research_background``: the matter, sources and background text
  Christian gave a research, for its report. ``web_article``: the one article of the person's own
  website social posts are about (``article_url`` of the task's own inputs, ADR 0142).
"""

from __future__ import annotations

import json
import logging
import re

from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.context import service as context
from jeeves.core.urn import URN, InvalidURN
from jeeves.rules.engine import Facts, decide

from . import catalogue, web_sources

logger = logging.getLogger(__name__)

SENTRY_CONNECTION = "sentry"
SENTRY_TOOL = "get_issue_details"
AGIRA_CONNECTION = "agira"
AGIRA_TOOL = "list_open_items"
AGIRA_PROJECTS_TOOL = "list_projects"
AGIRA_TYPES_TOOL = "list_item_types"
AGIRA_MAX_TYPES = 100
AGIRA_MAX_PROJECTS = 100
TODO_QUERY_CHARS = 500
SENTRY_MAX_CHARS = 12_000
HIT_MAX_CHARS = 1_200
SEARCH_LIMIT = 6
AGIRA_MAX_ITEMS = 80
AGIRA_OVERVIEW_TOOL = "list_items_overview"
AGIRA_ITEM_TOOL = "get_item"
AGIRA_SIMILAR_LINES = 12
AGIRA_SIMILAR_DETAILS = 3
AGIRA_DETAIL_CHARS = 2_500
AGIRA_ITEM_CHARS = 6_000
SOURCE_QUERY_CHARS = 600
_WORD = re.compile(r"[\wäöüÄÖÜß]{4,}")
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}$")


def _read_tool(slug: str, tool_name: str) -> Connection | None:
    """The connection, only if the tool is callable and a person classified it as read."""
    connection = Connection.objects.filter(slug=slug, enabled=True).first()
    if connection is None:
        return None
    tool = Tool.objects.filter(connection=connection, name=tool_name).first()
    if tool is None or not tool.is_callable or tool.classification != Tool.Classification.READ:
        return None
    return connection


def _call(slug: str, tool_name: str, arguments: dict, on_behalf_of) -> ToolResult | str:
    """Result of a read tool, or a short German reason why there is none."""
    connection = _read_tool(slug, tool_name)
    if connection is None:
        return f"nicht verfügbar ({slug}/{tool_name} fehlt oder ist nicht als lesend eingestuft)"
    try:
        result = call_tool(connection, tool_name, arguments, on_behalf_of=on_behalf_of)
    except (McpError, ToolRefused) as exc:
        logger.warning("Context source %s/%s failed: %s", slug, tool_name, type(exc).__name__)
        return "nicht abrufbar (Aufruf fehlgeschlagen)"
    if result.is_error:
        return "nicht abrufbar (Fehlerantwort)"
    return result


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[…]"


def _result_text(result: ToolResult) -> str:
    if result.structured is not None:
        return json.dumps(result.structured, ensure_ascii=False, indent=1, default=str)
    return "\n\n".join(result.texts)


# The structured ``get_issue_details`` answer of a run, kept only until the runner has checked a
# "nothing to do" claim against it (the same response the prompt was built from).
_SENTRY_EVIDENCE: dict[str, object] = {}

NO_ACTION_SKILL = "sentry-to-agira"
NO_ACTION_REASONS = {
    # reason code -> words each exception of the event must contain (one of them)
    "invalid_credentials": (
        "invalid credentials",
        "invalid_credentials",
        "invalid login",
        "invalid username or password",
        "incorrect password",
        "wrong password",
        "bad credentials",
        "ungültige anmeldedaten",
    ),
}
_EVIDENCE_DEPTH = 8


def _structured_of(result: ToolResult):
    if result.structured is not None:
        return result.structured
    values = []
    for text in result.texts:
        try:
            values.append(json.loads(text))
        except ValueError:
            continue
    return values[0] if len(values) == 1 else None


def take_sentry_evidence(run_urn):
    """The structured issue details read for this run (once), or ``None``."""
    return _SENTRY_EVIDENCE.pop(str(run_urn), None)


def _tag_values(node: dict) -> list[str]:
    """A tag's values: the issue-wide distribution (``topValues``) and/or a single value."""
    values = [v.get("value") for v in node.get("topValues") or [] if isinstance(v, dict)]
    values.append(node.get("value"))
    return [str(v).lower() for v in values if v not in (None, "")]


def _handled_flags(node, flags: list[bool], levels: list[str], depth: int = 0) -> None:
    if depth > _EVIDENCE_DEPTH:
        return
    if isinstance(node, dict):
        if isinstance(node.get("handled"), bool):
            flags.append(node["handled"])
        if node.get("key") == "handled":
            flags.extend(value in ("yes", "true") for value in _tag_values(node))
        if node.get("key") == "level":
            levels.extend(_tag_values(node))
        if isinstance(node.get("level"), str):
            levels.append(node["level"].lower())
        for value in node.values():
            _handled_flags(value, flags, levels, depth + 1)
    elif isinstance(node, list):
        for value in node:
            _handled_flags(value, flags, levels, depth + 1)


def _event_exceptions(evidence) -> list[dict]:
    """The exceptions of the one event in a ``get_issue_details`` answer (``event.exceptions``,
    cause first); empty if there are none or one of them is unreadable."""
    event = evidence.get("event") if isinstance(evidence, dict) else None
    exceptions = event.get("exceptions") if isinstance(event, dict) else None
    if not isinstance(exceptions, list) or not all(isinstance(e, dict) for e in exceptions):
        return []
    return exceptions


def no_action_supported(evidence, reason_code) -> bool:
    """Whether the issue details back a model's "nothing to do" claim (code decides, never the
    model). The handled status and the wording must come from the same exception: every
    exception of the event (a chained cause too) must itself be marked handled and name the
    reason in its type or message. Wording anywhere else (related issues, commits, tags, source
    lines) proves nothing. Nothing in the details may be unhandled or fatal. Anything else
    keeps the case visible."""
    words = NO_ACTION_REASONS.get(reason_code) if isinstance(reason_code, str) else None
    exceptions = _event_exceptions(evidence)
    if not words or not exceptions:
        return False
    for exception in exceptions:
        mechanism = exception.get("mechanism")
        if not isinstance(mechanism, dict) or mechanism.get("handled") is not True:
            return False
        text = f"{exception.get('type') or ''}: {exception.get('value') or ''}".lower()
        if not any(word in text for word in words):
            return False
    flags: list[bool] = []
    levels: list[str] = []
    _handled_flags(evidence, flags, levels)
    return all(flags) and "fatal" not in levels


def sentry_issue(inputs: dict, *, on_behalf_of, contexts=(), skill: str = "", run_urn=None) -> str:
    short_id = inputs.get("sentry_issue")
    if not isinstance(short_id, str) or not short_id:
        return ""
    arguments = {"issueId": short_id}
    connection = Connection.objects.filter(slug=SENTRY_CONNECTION).first()
    organization = ((connection.config or {}) if connection else {}).get("organization")
    if isinstance(organization, str) and organization:
        arguments["organizationSlug"] = organization
    answer = _call(SENTRY_CONNECTION, SENTRY_TOOL, arguments, on_behalf_of)
    if run_urn is not None and not isinstance(answer, str):
        evidence = _structured_of(answer)
        if evidence is not None:
            _SENTRY_EVIDENCE[str(run_urn)] = evidence
    body = (
        _shorten(_result_text(answer), SENTRY_MAX_CHARS)
        if not isinstance(answer, str)
        else (f"(Details {answer}.)")
    )
    return f"<sentry_issue>\n{body}\n</sentry_issue>"


def _todo_urn(inputs: dict) -> str:
    urn = inputs.get("todo_urn")
    return urn if isinstance(urn, str) and urn.startswith("jeeves:todo:") else ""


def _source_urn(inputs: dict) -> str:
    """Any source URN Jeeves knows (``jeeves:…`` or an Outline document ``outline:…``)."""
    urn = inputs.get("source_urn")
    if not isinstance(urn, str) or not urn:
        return ""
    try:
        URN.parse(urn)
    except InvalidURN:
        return ""
    return urn


def _query(inputs: dict) -> str:
    todo = _todo_urn(inputs)
    if todo:
        return " ".join(context.text_for(todo, max_chars=TODO_QUERY_CHARS).split())[:500]
    source = _source_urn(inputs)
    if source:
        title = inputs.get("title") if isinstance(inputs.get("title"), str) else ""
        text = context.text_for(source, max_chars=SOURCE_QUERY_CHARS)
        return " ".join(f"{title} {text}".split())[:500]
    parts = [inputs.get(key) for key in ("title", "sentry_culprit", "request")]
    return " ".join(" ".join(p for p in parts if isinstance(p, str) and p).split())[:500]


def _own_urns(inputs: dict) -> set[str]:
    """The sources the skill already gets in their own section; search leaves them out."""
    keys = ("todo_urn", "mail_urn", "upload_urn", "source_urn")
    own = {v for k in keys if isinstance(v := inputs.get(k), str) and v}
    more = inputs.get("upload_urns")
    if isinstance(more, list):
        own |= {v for v in more if isinstance(v, str) and v}
    return own


def search(inputs: dict, *, on_behalf_of, contexts=(), skill: str = "") -> str:
    query = _query(inputs)
    if not query:
        return ""
    own = _own_urns(inputs)
    hits = context.search(query, limit=SEARCH_LIMIT + len(own))
    hits = [h for h in hits if h.source_urn not in own][:SEARCH_LIMIT]
    if not hits:
        return "<context>\n(Keine passenden Einträge im Kontext.)\n</context>"
    blocks = [
        f'<hit title="{json.dumps(h.title, ensure_ascii=False)[1:-1]}" urn="{h.source_urn}">\n'
        f"{_shorten(h.text, HIT_MAX_CHARS)}\n</hit>"
        for h in hits
    ]
    return "<context>\n" + "\n".join(blocks) + "\n</context>"


def _agira_line(item: dict) -> str:
    item_id, title = item.get("id"), item.get("title")
    if not isinstance(item_id, int) or not isinstance(title, str):
        return ""
    status = item.get("status") if isinstance(item.get("status"), str) else ""
    return f"#{item_id} [{status}] {' '.join(title.split())[:200]}"


def agira_open_items(inputs: dict, *, on_behalf_of, contexts=(), skill: str = "") -> str:
    facts = Facts(
        skill=skill,
        status="ok",
        inputs=inputs,
        result=None,
        confidence=None,
        contexts=tuple(contexts),
    )
    project_id = decide(facts, default_category="C").targets.get("agira_project")
    if not isinstance(project_id, int) or isinstance(project_id, bool):
        return "<agira_items>\n(Kein Agira-Projekt per Regel zugeordnet.)\n</agira_items>"
    answer = _call(AGIRA_CONNECTION, AGIRA_TOOL, {"project_id": project_id}, on_behalf_of)
    if isinstance(answer, str):
        return f"<agira_items>\n(Offene Items {answer}.)\n</agira_items>"
    items = _items(answer)
    lines = [line for line in (_agira_line(i) for i in items if isinstance(i, dict)) if line]
    body = "\n".join(lines[:AGIRA_MAX_ITEMS]) or "(Keine offenen Items.)"
    return f'<agira_items project="{project_id}">\n{body}\n</agira_items>'


def _items(result: ToolResult) -> list:
    structured = result.structured
    if isinstance(structured, dict) and isinstance(structured.get("result"), list):
        return structured["result"]
    items: list = []
    for text in result.texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        items.extend(value if isinstance(value, list) else [value])
    return items


def _project_line(project: dict) -> str:
    project_id, name = project.get("id"), project.get("name") or project.get("title")
    if not isinstance(project_id, int) or not isinstance(name, str):
        return ""
    status = project.get("status") if isinstance(project.get("status"), str) else ""
    return f"#{project_id} {' '.join(name.split())[:120]}" + (f" [{status}]" if status else "")


def agira_project_list(on_behalf_of) -> list[dict] | str:
    """Agira's projects as ``[{"id", "name", "status"}]`` through the *read* tool
    ``list_projects``, or a short German reason why there are none. Used where a person picks a
    project (a matter's Agira project, ADR 0084); the person's pick is checked against it."""
    answer = _call(AGIRA_CONNECTION, AGIRA_PROJECTS_TOOL, {}, on_behalf_of)
    if isinstance(answer, str):
        return answer
    projects = []
    for project in _items(answer):
        if not isinstance(project, dict):
            continue
        project_id, name = project.get("id"), project.get("name") or project.get("title")
        if not isinstance(project_id, int) or isinstance(project_id, bool):
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        status = project.get("status") if isinstance(project.get("status"), str) else ""
        projects.append(
            {
                "id": project_id,
                "name": " ".join(name.split())[:200],
                "status": status,
                "github_repo": _github_repo(project),
            }
        )
    return projects[:AGIRA_MAX_PROJECTS]


def _github_repo(project: dict) -> str:
    """``owner/repo`` as Agira's project names it, or ``""``. Only a shape a repository can
    have; whether it is the right one is the person's call where it is used."""
    owner, repo = project.get("github_owner"), project.get("github_repo")
    if not isinstance(owner, str) or not isinstance(repo, str):
        return ""
    value = f"{owner.strip()}/{repo.strip()}"
    return value if _REPO.match(value) and ".." not in value else ""


def agira_item_type_list(on_behalf_of) -> list[dict] | str:
    """Agira's active item types as ``[{"id", "name", "key"}]`` through the *read* tool
    ``list_item_types``, or a short German reason why there are none. ``id`` is the ``type_id``
    of ``create_item``; used where a person picks the type of a support rule (ADR 0086)."""
    answer = _call(AGIRA_CONNECTION, AGIRA_TYPES_TOOL, {}, on_behalf_of)
    if isinstance(answer, str):
        return answer
    types = []
    for item_type in _items(answer):
        if not isinstance(item_type, dict):
            continue
        type_id, name = item_type.get("id"), item_type.get("name")
        if not isinstance(type_id, int) or isinstance(type_id, bool):
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        key = item_type.get("key") if isinstance(item_type.get("key"), str) else ""
        types.append({"id": type_id, "name": " ".join(name.split())[:100], "key": key[:100]})
    return types[:AGIRA_MAX_TYPES]


def agira_projects(inputs: dict, *, on_behalf_of, contexts=(), skill: str = "") -> str:
    answer = _call(AGIRA_CONNECTION, AGIRA_PROJECTS_TOOL, {}, on_behalf_of)
    if isinstance(answer, str):
        return f"<agira_projects>\n(Projekte {answer}.)\n</agira_projects>"
    projects = _items(answer)
    lines = [line for line in (_project_line(p) for p in projects if isinstance(p, dict)) if line]
    body = "\n".join(lines[:AGIRA_MAX_PROJECTS]) or "(Keine Projekte.)"
    return f"<agira_projects>\n{body}\n</agira_projects>"


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text or "")}


def _overview(on_behalf_of, state: str) -> list[dict] | str:
    arguments = {"state": state, "limit": 500}
    if state == "closed":
        arguments["days"] = 90
    answer = _call(AGIRA_CONNECTION, AGIRA_OVERVIEW_TOOL, arguments, on_behalf_of)
    if isinstance(answer, str):
        return answer
    structured = answer.structured
    if isinstance(structured, dict) and isinstance(structured.get("items"), list):
        return [i for i in structured["items"] if isinstance(i, dict)]
    items = []
    for value in _items(answer):
        if isinstance(value, dict) and isinstance(value.get("items"), list):
            items.extend(i for i in value["items"] if isinstance(i, dict))
        elif isinstance(value, dict):
            items.append(value)
    return items


def rank_items(query: str, items: list[dict]) -> list[tuple[float, dict]]:
    """Items ordered by the share of their title words that occur in the query (code, no model)."""
    wanted = _words(query)
    ranked = []
    for item in items:
        title = item.get("title")
        if not isinstance(item.get("id"), int) or not isinstance(title, str):
            continue
        words = _words(title)
        if not words or not wanted:
            continue
        shared = len(words & wanted)
        if shared:
            ranked.append((shared / len(words) + shared / 100, item))
    ranked.sort(key=lambda pair: (-pair[0], -pair[1]["id"]))
    return ranked


def _similar_line(item: dict) -> str:
    project = item.get("project") if isinstance(item.get("project"), dict) else {}
    status = item.get("status_name") or item.get("status") or ""
    name = project.get("name") if isinstance(project.get("name"), str) else ""
    title = " ".join(str(item.get("title", "")).split())[:200]
    return f"#{item['id']} [{status}] {title}" + (f" ({name})" if name else "")


def _item_detail(item_id: int, on_behalf_of) -> str:
    answer = _call(AGIRA_CONNECTION, AGIRA_ITEM_TOOL, {"item_id": item_id}, on_behalf_of)
    if isinstance(answer, str):
        return ""
    data = answer.structured if isinstance(answer.structured, dict) else None
    if data is None:
        values = [v for v in _items(answer) if isinstance(v, dict)]
        data = values[0] if values else {}
    if isinstance(data.get("result"), dict):
        data = data["result"]
    parts = []
    for key, label in (("description", "Beschreibung"), ("solution_description", "Lösung")):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(f"{label}:\n{_shorten(value.strip(), AGIRA_DETAIL_CHARS)}")
    return "\n".join(parts)


def agira_similar(inputs: dict, *, on_behalf_of, contexts=(), skill: str = "") -> str:
    query = _query(inputs)
    if not query:
        return ""
    items: list[dict] = []
    problems = []
    for state in ("open", "closed"):
        answer = _overview(on_behalf_of, state)
        if isinstance(answer, str):
            problems.append(answer)
        else:
            items.extend(answer)
    if not items and problems:
        return f"<agira_similar>\n(Agira-Items {problems[0]}.)\n</agira_similar>"
    ranked = rank_items(query, items)[:AGIRA_SIMILAR_LINES]
    if not ranked:
        return "<agira_similar>\n(Keine ähnlichen Items gefunden.)\n</agira_similar>"
    blocks = []
    for position, (_score, item) in enumerate(ranked):
        detail = _item_detail(item["id"], on_behalf_of) if position < AGIRA_SIMILAR_DETAILS else ""
        blocks.append(_similar_line(item) + (f"\n{detail}" if detail else ""))
    return "<agira_similar>\n" + "\n\n".join(blocks) + "\n</agira_similar>"


def agira_item(inputs: dict, *, on_behalf_of, contexts=(), skill: str = "") -> str:
    item_id = inputs.get("agira_item")
    if not isinstance(item_id, int) or isinstance(item_id, bool) or item_id < 1:
        return ""
    answer = _call(AGIRA_CONNECTION, AGIRA_ITEM_TOOL, {"item_id": item_id}, on_behalf_of)
    if isinstance(answer, str):
        return f'<agira_item id="{item_id}">\n(Agira-Item {answer}.)\n</agira_item>'
    data = answer.structured if isinstance(answer.structured, dict) else None
    if data is None:
        values = [v for v in _items(answer) if isinstance(v, dict)]
        data = values[0] if values else {}
    if isinstance(data.get("result"), dict):
        data = data["result"]
    if not data:
        text = _shorten(_result_text(answer), AGIRA_DETAIL_CHARS)
        return f'<agira_item id="{item_id}">\n{text}\n</agira_item>'
    parts = [_similar_line({**data, "id": item_id})]
    for key, label in (("description", "Beschreibung"), ("solution_description", "Lösung")):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(f"{label}:\n{_shorten(value.strip(), AGIRA_ITEM_CHARS)}")
    return f'<agira_item id="{item_id}">\n' + "\n".join(parts) + "\n</agira_item>"


def skill_catalogue(inputs: dict, *, on_behalf_of, contexts=(), skill: str = "") -> str:
    return catalogue.section()


BUILDERS = {
    "sentry_issue": sentry_issue,
    "search": search,
    "agira_open_items": agira_open_items,
    "agira_projects": agira_projects,
    "agira_similar": agira_similar,
    "agira_item": agira_item,
    "skill_catalogue": skill_catalogue,
    "web": web_sources.web,
    "web_findings": web_sources.web_findings,
    "research_background": web_sources.research_background,
    "web_article": web_sources.web_article,
}

#: Builders that need the run itself: the task (its web ledger), the task's own inputs (the
#: person's research settings) and the run's URN (search costs are booked on it), ADR 0087.
RUN_BUILDERS = {"web", "web_findings", "research_background", "web_article"}


def sections(
    names,
    inputs: dict,
    *,
    on_behalf_of,
    contexts=(),
    skill: str = "",
    task_urn: str = "",
    trusted_inputs: dict | None = None,
    run_urn=None,
) -> str:
    """All declared sections, in the declared order, separated by blank lines."""
    parts = []
    for name in names:
        if name not in BUILDERS:
            continue
        extra = {}
        if name in RUN_BUILDERS:
            extra = {"task_urn": task_urn, "trusted_inputs": trusted_inputs, "run_urn": run_urn}
        elif name == "sentry_issue":
            extra = {"run_urn": run_urn}
        parts.append(
            BUILDERS[name](
                inputs, on_behalf_of=on_behalf_of, contexts=contexts, skill=skill, **extra
            )
        )
    return "\n\n".join(p for p in parts if p)
