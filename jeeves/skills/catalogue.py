"""What a new skill can build on, read by code (ADR 0068).

Two users: the context source ``skill_catalogue`` (the prompt section of the skill that writes
skills in the Studio) and ``review``, the code check of a draft beside the linter. Both read the
same facts, so the hints a person sees and the material the model got cannot drift apart:

- the skills that exist (name, label, category, ``suggest_for``, description, the tools their
  actions call),
- the tool catalogue: tools of enabled connections that are not removed, with the person's
  classification and the target arguments (a tool a person has not classified yet cannot be
  called; ADR 0018),
- the models that have a price today (a call without a price is refused; ADR 0016),
- the format reference ``skills/README.md``.

Nothing here writes and nothing calls a model or a tool.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import yaml
from django.utils import timezone

from jeeves.ai.models import ModelPrice
from jeeves.connections.models import Connection, Tool

from .definition import SkillInvalid, is_disabled, load, skill_folder, skills_dir, valid_skills

DESCRIPTION_CHARS = 300
TOOL_DESCRIPTION_CHARS = 160
README_CHARS = 8_000


@dataclass(frozen=True)
class ToolEntry:
    connection: str
    name: str
    classification: str
    target_args: tuple[str, ...]
    description: str


@dataclass(frozen=True)
class Catalogue:
    skills: list = field(default_factory=list)
    tools: dict[tuple[str, str], ToolEntry] = field(default_factory=dict)
    connections: dict[str, str] = field(default_factory=dict)  # slug -> kind
    models: set[tuple[str, str]] = field(default_factory=set)


def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build() -> Catalogue:
    connections = {c.slug: c.kind for c in Connection.objects.filter(enabled=True)}
    tools = {}
    for tool in (
        Tool.objects.filter(connection__enabled=True, removed_at__isnull=True)
        .select_related("connection")
        .order_by("connection__slug", "name")
    ):
        tools[(tool.connection.slug, tool.name)] = ToolEntry(
            connection=tool.connection.slug,
            name=tool.name,
            classification=tool.classification,
            target_args=tuple(tool.target_args or ()),
            description=_short(tool.description, TOOL_DESCRIPTION_CHARS),
        )
    today = timezone.localdate()
    models = set(ModelPrice.objects.filter(valid_from__lte=today).values_list("provider", "model"))
    return Catalogue(skills=valid_skills(), tools=tools, connections=connections, models=models)


def _readme() -> str:
    path = skills_dir() / "README.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "(Keine Formatbeschreibung gefunden.)"
    return text if len(text) <= README_CHARS else text[:README_CHARS] + "\n[…]"


def _skill_line(skill) -> str:
    tools = sorted(
        {f"{a.connection or '{' + a.connection_by + '}'}/{a.tool}" for a in skill.actions}
    )
    parts = [
        f"- {skill.name}",
        f"label={skill.label!r}" if skill.label else "",
        f"category={skill.category}",
        f"suggest_for={list(skill.suggest_for)}" if skill.suggest_for else "",
        "quick_action" if skill.quick_action else "",
        f"actions={tools}" if tools else "writes nothing",
    ]
    head = " · ".join(p for p in parts if p)
    return f"{head}\n  {_short(skill.description, DESCRIPTION_CHARS)}"


def section() -> str:
    """The prompt section ``<skill_catalogue>``: data for the skill that writes skills."""
    catalogue = build()
    skills = "\n".join(_skill_line(s) for s in catalogue.skills) or "(keine)"
    by_connection: dict[str, list[str]] = {}
    for entry in catalogue.tools.values():
        targets = f" targets={list(entry.target_args)}" if entry.target_args else ""
        by_connection.setdefault(entry.connection, []).append(
            f"  - {entry.name} [{entry.classification}]{targets}: {entry.description}"
        )
    tools = (
        "\n".join(
            f"{slug} (kind={catalogue.connections.get(slug, '?')}):\n" + "\n".join(lines)
            for slug, lines in sorted(by_connection.items())
        )
        or "(keine Werkzeuge)"
    )
    connections = ", ".join(
        f"{slug} ({kind})" for slug, kind in sorted(catalogue.connections.items())
    )
    models = "\n".join(f"- {p}/{m}" for p, m in sorted(catalogue.models)) or "(keine)"
    return (
        "<skill_catalogue>\n"
        f"<format>\n{_readme()}\n</format>\n\n"
        f"<existing_skills>\n{skills}\n</existing_skills>\n\n"
        f"<connections>\n{connections or '(keine)'}\n</connections>\n\n"
        f"<tools>\n{tools}\n</tools>\n\n"
        f"<models_with_price>\n{models}\n</models_with_price>\n"
        "</skill_catalogue>"
    )


def review(name: str, jeeves_yaml: str, *, catalogue: Catalogue | None = None) -> list[str]:
    """Hints on a draft beyond the linter, in German, built by code.

    The linter checks the files; this checks them against this instance: does every action's
    tool exist and may it write, has the model a price, does a category A skill write without
    asking, does the draft replace an accepted skill. A hint does not block accepting (the
    linter does); it tells the person what else is needed, e.g. a missing tool, which means code
    or a connection, i.e. a pull request (ADR 0068).
    """
    try:
        meta = yaml.safe_load(jeeves_yaml or "")
    except yaml.YAMLError:
        return []
    if not isinstance(meta, dict):
        return []
    catalogue = catalogue or build()
    hints: list[str] = []
    model = meta.get("model") if isinstance(meta.get("model"), dict) else {}
    pair = (model.get("provider"), model.get("model"))
    if all(isinstance(v, str) and v for v in pair) and pair not in catalogue.models:
        hints.append(
            f"Für das Modell {pair[0]}/{pair[1]} gibt es keinen Preis: jeder Lauf würde "
            "abgelehnt. Preis in der Verwaltung anlegen oder ein anderes Modell wählen."
        )
    actions = meta.get("actions") if isinstance(meta.get("actions"), list) else []
    for action in actions:
        if not isinstance(action, dict):
            continue
        tool_name = action.get("tool")
        connection = action.get("connection")
        if not isinstance(tool_name, str):
            continue
        if isinstance(connection, dict):
            # ``{from: mailbox, ...}``: one of the Microsoft 365 connections, chosen per mail;
            # ``{from: repo_owner, ...}``: one of the GitHub issue connections, per owner.
            by_owner = connection.get("from") == "repo_owner"
            kind = Connection.Kind.GITHUB_ISSUES if by_owner else Connection.Kind.M365
            slugs = [s for s, k in catalogue.connections.items() if k == kind]
            entries = [catalogue.tools.get((s, tool_name)) for s in slugs]
            entries = [e for e in entries if e is not None]
            label = f"{'GitHub-Issue' if by_owner else 'Postfach'}-Verbindung/{tool_name}"
        elif isinstance(connection, str):
            entries = [e for e in [catalogue.tools.get((connection, tool_name))] if e]
            label = f"{connection}/{tool_name}"
            if connection not in catalogue.connections:
                hints.append(
                    f"Die Verbindung „{connection}“ gibt es (aktiv) nicht. Ohne sie kann "
                    f"„{tool_name}“ nicht laufen: Verbindung anlegen oder, wenn es die "
                    "Anbindung noch gar nicht gibt, als Code über einen Pull Request."
                )
                continue
        else:
            continue
        if not entries:
            hints.append(
                f"Das Werkzeug {label} gibt es nicht im Katalog. Ein neues Werkzeug ist Code "
                "(oder eine neue Anbindung) und kommt über einen Pull Request, nicht über "
                "den Entwurf."
            )
        elif any(e.classification == Tool.Classification.UNCLASSIFIED for e in entries):
            hints.append(
                f"{label} ist noch nicht eingestuft und bleibt gesperrt, bis du es unter "
                "Verbindungen einstufst."
            )
        elif any(e.classification == Tool.Classification.BLOCKED for e in entries):
            hints.append(f"{label} ist gesperrt; die Aktion würde abgelehnt.")
        elif any(e.classification == Tool.Classification.READ for e in entries):
            hints.append(
                f"{label} ist als lesend eingestuft, wird hier aber als schreibende Aktion "
                "genutzt. Prüfe die Einstufung."
            )
    if meta.get("category") == "A" and actions:
        hints.append(
            "Kategorie A: die Aktionen laufen per Regel ohne deine Freigabe. Bewusst prüfen; "
            "im Zweifel C."
        )
    folder = skill_folder(name) if name else None
    if folder is not None and folder.parent != skills_dir():
        hints.append(f"Ersetzt den bereits übernommenen Skill „{name}“.")
    return hints


def offered_where(name: str) -> list[str]:
    """Where an active skill shows up in the app, in German (for the Studio after accepting)."""
    if is_disabled(name):
        return ["In dieser Instanz abgeschaltet (JEEVES_SKILLS_DISABLED)."]
    try:
        skill = load(name)
    except SkillInvalid:
        return []
    places = []
    if skill.quick_action:
        places.append("Als Schnellaktion auf der Startseite.")
    if "upload" in skill.suggest_for:
        places.append("Nach einem Upload unter den Vorschlägen und in der Skill-Auswahl.")
    if "mail" in skill.suggest_for:
        places.append("An Mail-Vorschlägen unter „Falsch eingeordnet?“.")
    if "todo" in skill.suggest_for:
        places.append("An Aufgaben als Übergabe.")
    if not places:
        places.append(
            "Nicht automatisch angeboten: starten über den Upload mit Skill-Auswahl, über "
            "MCP (start_task) oder als Schritt eines Agenten."
        )
    return places
