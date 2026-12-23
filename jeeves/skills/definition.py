"""Skill definitions on disk: loader and linter (ADR 0009).

The linter is the single check for skills, used by the loader, the management command, CI and
(later) the MCP tools that write skills. It checks files only; whether a tool argument is a
target is known from the tool catalogue and enforced when actions are resolved.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from django.conf import settings
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
CATEGORIES = ("A", "B", "C")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
ARG_SOURCES = ("input", "result", "rule", "file", "previous")
PREVIOUS_RE = re.compile(r"^(\d+)\.[A-Za-z0-9_.]+$")
YAML_KEYS = {
    "category",
    "model",
    "max_tokens",
    "cost_limit_eur",
    "input_schema",
    "result_schema",
    "actions",
    "label",
    "suggest_for",
    "quick_action",
    "context_sources",
    "vision",
}
# Prompt sections code gathers before the model call (``jeeves.skills.sources``).
CONTEXT_SOURCES = (
    "sentry_issue",
    "search",
    "agira_open_items",
    "agira_projects",
    "agira_similar",
    "agira_item",
    "skill_catalogue",
    "web",
    "web_findings",
    "research_background",
    "web_article",
)
#: Sources that put internet text into the prompt (ADR 0087). A skill that declares one of them
#: may not declare actions, may not be offered on an element (``suggest_for``) and gets no memory.
WEB_SOURCES = ("web", "web_findings", "web_article")
SUGGEST_FOR = ("upload", "todo", "mail", "matter")
# Inputs code can build for a skill offered on a matter (ADR 0065): the matter itself, a mail of
# the matter the person picks, and the options a recommendation may choose from.
MATTER_INPUTS = ("matter_urn", "mail_urn", "upload_urn", "options")
LABEL_MAX = 80
REQUIRED_YAML_KEYS = {"category", "model", "input_schema", "result_schema"}


class SkillInvalid(Exception):
    def __init__(self, name: str, problems: list[str]):
        super().__init__(f"Skill {name!r} is invalid: " + "; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class ArgumentSource:
    source: str  # "input" | "result" | "rule" | "file" | "previous" | "value"
    path: str = ""
    value: object = None


@dataclass(frozen=True)
class ActionSpec:
    """One declared write.

    ``connection`` is a fixed connection slug. ``connection_from`` instead names the input path
    of a mail URN or a mailbox URN: the action then goes to the connection of the mailbox that
    mail came from (or of that mailbox), so the same skill serves every Microsoft 365 tenant
    (``connection: {from: mailbox, path: mail_urn}``). The path is read like a target argument:
    never from model output. ``{from: repo_owner, path: <rule target>}`` (ADR 0106) instead
    takes the GitHub repository a rule gives and goes to the ``gh_issues`` connection that
    serves its owner.
    """

    name: str
    connection: str
    tool: str
    arguments: dict[str, ArgumentSource]
    connection_from: str = ""
    connection_by: str = "mailbox"  # "mailbox" or "repo_owner"


CONNECTION_SOURCES = ("mailbox", "repo_owner")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    instructions: str
    category: str
    provider: str
    model: str
    effort: str | None
    max_tokens: int
    cost_limit_eur: float | None
    input_schema: dict
    result_schema: dict
    actions: tuple[ActionSpec, ...] = field(default_factory=tuple)
    label: str = ""  # short German label for buttons and suggestions
    suggest_for: tuple[str, ...] = field(default_factory=tuple)
    quick_action: bool = False
    context_sources: tuple[str, ...] = field(default_factory=tuple)
    # Always attach the uploaded image or PDF, not only when it has no text yet (ADR 0047).
    vision: bool = False
    version: str = ""  # hash over both files


def skills_dir() -> Path:
    """Skills shipped with the repository (reviewed through git)."""
    return Path(settings.JEEVES_SKILLS_DIR)


def local_skills_dir() -> Path | None:
    """Skills accepted in the app from drafts (ADR 0033); ``None`` if not configured."""
    value = getattr(settings, "JEEVES_LOCAL_SKILLS_DIR", "")
    return Path(value) if value else None


def disabled_skills() -> frozenset[str]:
    """Skills switched off in this instance (``JEEVES_SKILLS_DISABLED``, ADR 0063).

    One repository serves several instances; an instance without, say, a KiGis connection
    switches the KiGis skills off instead of offering actions that can only fail. A disabled
    skill still passes the linter (CI checks the repository, not an instance), but ``load``
    refuses it, so it is never offered, run or chosen by an agent.
    """
    return frozenset(
        name.strip() for name in getattr(settings, "JEEVES_SKILLS_DISABLED", []) if name.strip()
    )


def is_disabled(name: str) -> bool:
    return name in disabled_skills()


def skill_folder(name: str) -> Path | None:
    """Folder of a skill. A repository skill always wins; local skills never shadow it."""
    if not NAME_RE.match(name):
        return None
    for root in (skills_dir(), local_skills_dir()):
        if root is not None and (root / name).is_dir():
            return root / name
    return None


def _split_frontmatter(text: str) -> tuple[dict | None, str]:
    if not text.startswith("---"):
        return None, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None, text
    data = yaml.safe_load(parts[1]) or {}
    return (data if isinstance(data, dict) else None), parts[2].strip()


def _check_schema(label: str, schema, problems: list[str]) -> None:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        problems.append(f"{label} must be a JSON schema with type 'object'.")
        return
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        problems.append(f"{label} is not a valid JSON schema: {exc.message}")


def lint_offer(meta: dict, problems: list[str], *, allow_suggest: bool = True) -> None:
    """Check ``label``, ``suggest_for`` and ``quick_action`` (shared with agents)."""
    label = meta.get("label")
    if label is not None and (not isinstance(label, str) or not 0 < len(label) <= LABEL_MAX):
        problems.append(f"label must be a text of at most {LABEL_MAX} characters.")
    suggest_for = meta.get("suggest_for", [])
    if not allow_suggest and "suggest_for" in meta:
        problems.append("suggest_for is not supported here.")
    elif not isinstance(suggest_for, list) or not all(s in SUGGEST_FOR for s in suggest_for):
        problems.append(f"suggest_for must be a list of {SUGGEST_FOR}.")
    elif "todo" in suggest_for:
        properties = (meta.get("input_schema") or {}).get("properties") or {}
        if "todo_urn" not in properties:
            problems.append("a skill offered for todos must accept the input todo_urn.")
    if isinstance(suggest_for, list) and "mail" in suggest_for:
        properties = (meta.get("input_schema") or {}).get("properties") or {}
        required = (meta.get("input_schema") or {}).get("required") or []
        if "mail_urn" not in properties or set(required) - {"mail_urn"}:
            problems.append(
                "a skill offered for mails must accept mail_urn and require nothing else."
            )
    if isinstance(suggest_for, list) and "matter" in suggest_for:
        properties = (meta.get("input_schema") or {}).get("properties") or {}
        required = (meta.get("input_schema") or {}).get("required") or []
        if "matter_urn" not in properties or set(required) - set(MATTER_INPUTS):
            problems.append(
                "a skill offered for matters must accept matter_urn and require nothing but "
                f"{', '.join(MATTER_INPUTS)}."
            )
    quick = meta.get("quick_action", False)
    if not isinstance(quick, bool):
        problems.append("quick_action must be true or false.")
    if (quick or suggest_for) and not label:
        problems.append("label is required for quick actions and suggestions.")
    schema = meta.get("input_schema")
    if quick and isinstance(schema, dict) and schema.get("required"):
        problems.append("a quick action runs without inputs; input_schema must not require any.")


def _lint_actions(actions, problems: list[str]) -> None:
    if not isinstance(actions, list):
        problems.append("actions must be a list.")
        return
    names = set()
    for i, action in enumerate(actions):
        where = f"actions[{i}]"
        if not isinstance(action, dict):
            problems.append(f"{where} must be a mapping.")
            continue
        unknown = set(action) - {"name", "connection", "tool", "arguments"}
        if unknown:
            problems.append(f"{where} has unknown keys: {sorted(unknown)}.")
        for key in ("name", "tool"):
            if not isinstance(action.get(key), str) or not action.get(key):
                problems.append(f"{where}.{key} is required.")
        connection = action.get("connection")
        if isinstance(connection, dict):
            if (
                set(connection) != {"from", "path"}
                or connection.get("from") not in CONNECTION_SOURCES
                or not isinstance(connection.get("path"), str)
                or not connection.get("path")
            ):
                problems.append(
                    f"{where}.connection must be a slug or {{from: mailbox | repo_owner, path: …}}."
                )
        elif not isinstance(connection, str) or not connection:
            problems.append(f"{where}.connection is required.")
        if action.get("name") in names:
            problems.append(f"{where}.name {action.get('name')!r} is not unique.")
        names.add(action.get("name"))
        arguments = action.get("arguments", {})
        if not isinstance(arguments, dict):
            problems.append(f"{where}.arguments must be a mapping.")
            continue
        for arg, spec in arguments.items():
            label = f"{where}.arguments.{arg}"
            if not isinstance(spec, dict):
                problems.append(f"{label} must be a mapping.")
            elif "value" in spec:
                if set(spec) != {"value"}:
                    problems.append(f"{label}: 'value' cannot be combined with other keys.")
            elif spec.get("from") not in ARG_SOURCES:
                problems.append(f"{label}.from must be one of {ARG_SOURCES} (or use 'value').")
            elif not isinstance(spec.get("path"), str) or not spec.get("path"):
                problems.append(f"{label}.path is required.")
            elif set(spec) - {"from", "path"}:
                problems.append(f"{label} has unknown keys.")
            elif spec["from"] == "previous":
                match = PREVIOUS_RE.match(spec["path"])
                if not match or int(match.group(1)) >= i:
                    problems.append(
                        f"{label}: 'previous' needs a path '<index>.<key>' of an earlier action."
                    )


def lint(folder: Path) -> list[str]:
    """Return a list of problems; empty means the skill is valid."""
    problems: list[str] = []
    skill_md, meta_yaml = folder / "SKILL.md", folder / "jeeves.yaml"
    if not skill_md.is_file():
        problems.append("SKILL.md is missing.")
    if not meta_yaml.is_file():
        problems.append("jeeves.yaml is missing.")
    if problems:
        return problems

    try:
        front, body = _split_frontmatter(skill_md.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [f"SKILL.md frontmatter is not valid YAML: {exc}"]
    if front is None:
        return ["SKILL.md needs YAML frontmatter between '---' lines."]
    name = front.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name) or len(name) > 64:
        problems.append("name must be lower-case letters, digits and hyphens, max 64 chars.")
    elif name != folder.name:
        problems.append(f"name {name!r} must match the folder name {folder.name!r}.")
    description = front.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        problems.append("description is required (max 1024 chars).")
    if not body:
        problems.append("SKILL.md has no instructions.")

    try:
        meta = yaml.safe_load(meta_yaml.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [*problems, f"jeeves.yaml is not valid YAML: {exc}"]
    if not isinstance(meta, dict):
        return [*problems, "jeeves.yaml must be a mapping."]
    missing = REQUIRED_YAML_KEYS - set(meta)
    if missing:
        problems.append(f"jeeves.yaml misses keys: {sorted(missing)}.")
    unknown = set(meta) - YAML_KEYS
    if unknown:
        problems.append(f"jeeves.yaml has unknown keys: {sorted(unknown)}.")
    if "category" in meta and meta["category"] not in CATEGORIES:
        problems.append(f"category must be one of {CATEGORIES}.")
    model = meta.get("model")
    if "model" in meta:
        if not isinstance(model, dict) or not model.get("provider") or not model.get("model"):
            problems.append("model needs 'provider' and 'model'.")
        elif model.get("effort") is not None and model["effort"] not in EFFORTS:
            problems.append(f"model.effort must be one of {EFFORTS}.")
    max_tokens = meta.get("max_tokens", 4096)
    if not isinstance(max_tokens, int) or not 1 <= max_tokens <= 128_000:
        problems.append("max_tokens must be an integer between 1 and 128000.")
    limit = meta.get("cost_limit_eur")
    if limit is not None and (not isinstance(limit, int | float) or limit <= 0):
        problems.append("cost_limit_eur must be a positive number.")
    for key in ("input_schema", "result_schema"):
        if key in meta:
            _check_schema(key, meta[key], problems)
    _lint_actions(meta.get("actions", []), problems)
    lint_offer(meta, problems)
    sources = meta.get("context_sources", [])
    if (
        not isinstance(sources, list)
        or not all(s in CONTEXT_SOURCES for s in sources)
        or len(set(sources)) != len(sources)
    ):
        problems.append(f"context_sources must be a list of distinct {CONTEXT_SOURCES}.")
    elif set(sources) & set(WEB_SOURCES):
        if meta.get("actions"):
            problems.append("A skill that reads the web (context_sources) may not declare actions.")
        if meta.get("suggest_for"):
            problems.append("A skill that reads the web may not be offered (suggest_for).")
        if "web" in sources and "research_background" in sources:
            problems.append("Raw web pages and Christian's background never share a prompt.")
    if not isinstance(meta.get("vision", False), bool):
        problems.append("vision must be true or false.")
    return problems


def _version(folder: Path) -> str:
    digest = hashlib.sha256()
    for file in ("SKILL.md", "jeeves.yaml"):
        digest.update((folder / file).read_bytes())
    return digest.hexdigest()[:16]


def load(name: str) -> Skill:
    if not NAME_RE.match(name):
        raise SkillInvalid(name, ["invalid skill name"])
    if is_disabled(name):
        raise SkillInvalid(name, ["skill is disabled in this instance (JEEVES_SKILLS_DISABLED)"])
    folder = skill_folder(name)
    if folder is None:
        raise SkillInvalid(name, ["skill not found"])
    problems = lint(folder)
    if problems:
        raise SkillInvalid(name, problems)
    front, body = _split_frontmatter((folder / "SKILL.md").read_text(encoding="utf-8"))
    meta = yaml.safe_load((folder / "jeeves.yaml").read_text(encoding="utf-8"))
    actions = tuple(
        ActionSpec(
            name=a["name"],
            connection=a["connection"] if isinstance(a["connection"], str) else "",
            connection_from=a["connection"]["path"] if isinstance(a["connection"], dict) else "",
            connection_by=(
                a["connection"]["from"] if isinstance(a["connection"], dict) else "mailbox"
            ),
            tool=a["tool"],
            arguments={
                arg: ArgumentSource("value", value=spec["value"])
                if "value" in spec
                else ArgumentSource(spec["from"], path=spec["path"])
                for arg, spec in (a.get("arguments") or {}).items()
            },
        )
        for a in meta.get("actions", [])
    )
    model = meta["model"]
    return Skill(
        name=name,
        description=front["description"],
        instructions=body,
        category=meta["category"],
        provider=model["provider"],
        model=model["model"],
        effort=model.get("effort"),
        max_tokens=meta.get("max_tokens", 4096),
        cost_limit_eur=meta.get("cost_limit_eur"),
        input_schema=meta["input_schema"],
        result_schema=meta["result_schema"],
        actions=actions,
        label=meta.get("label", ""),
        suggest_for=tuple(meta.get("suggest_for", [])),
        quick_action=meta.get("quick_action", False),
        context_sources=tuple(meta.get("context_sources", [])),
        vision=meta.get("vision", False),
        version=_version(folder),
    )


def valid_skills() -> list[Skill]:
    """All enabled skills that pass the linter; invalid and disabled ones are skipped."""
    skills = []
    for folder in all_skill_folders():
        try:
            skills.append(load(folder.name))
        except SkillInvalid:
            continue
    return skills


def all_skill_folders() -> list[Path]:
    folders: dict[str, Path] = {}
    for root in (skills_dir(), local_skills_dir()):
        if root is None or not root.is_dir():
            continue
        for p in root.iterdir():
            if p.is_dir() and not p.name.startswith(".") and p.name not in folders:
                folders[p.name] = p
    return [folders[name] for name in sorted(folders)]
