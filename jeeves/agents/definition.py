"""Agent definitions on disk: loader and linter (ADR 0025).

Same idea as skills: one folder per agent with ``AGENT.md`` (frontmatter ``name`` and
``description``, body = goal and instructions) plus ``agent.yaml`` with the Jeeves metadata.
An agent may only use skills listed in ``skills``; each must itself pass the skill linter.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from croniter import croniter
from django.conf import settings
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from jeeves.skills.definition import (
    EFFORTS,
    NAME_RE,
    _split_frontmatter,
    lint_offer,
    skill_folder,
)
from jeeves.skills.definition import lint as lint_skill

RUNTIMES = ("jeeves",)
YAML_KEYS = {
    "runtime",
    "model",
    "max_tokens",
    "skills",
    "triggers",
    "limits",
    "input_schema",
    "label",
    "quick_action",
    "case_file",
}
REQUIRED_YAML_KEYS = {"model", "skills"}
LIMIT_KEYS = {"max_steps", "cost_limit_eur"}
TRIGGER_KEYS = {"events", "schedule"}
DEFAULT_MAX_STEPS = 8
MAX_STEPS_CEILING = 30
EVENT_TYPE_LEN = 100


class AgentInvalid(Exception):
    def __init__(self, name: str, problems: list[str]):
        super().__init__(f"Agent {name!r} is invalid: " + "; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Agent:
    name: str
    description: str
    instructions: str
    runtime: str
    provider: str
    model: str
    effort: str | None
    max_tokens: int
    skills: tuple[str, ...]
    events: tuple[str, ...] = field(default_factory=tuple)
    schedule: str = ""
    max_steps: int = DEFAULT_MAX_STEPS
    cost_limit_eur: float | None = None
    input_schema: dict = field(default_factory=lambda: {"type": "object"})
    label: str = ""
    quick_action: bool = False
    # Works a case to its end with hypotheses and a case file, and may read the context
    # itself (ADR 0101).
    case_file: bool = False
    version: str = ""


def agents_dir() -> Path:
    return Path(settings.JEEVES_AGENTS_DIR)


def _lint_meta(meta: dict, problems: list[str]) -> None:
    missing = REQUIRED_YAML_KEYS - set(meta)
    if missing:
        problems.append(f"agent.yaml misses keys: {sorted(missing)}.")
    unknown = set(meta) - YAML_KEYS
    if unknown:
        problems.append(f"agent.yaml has unknown keys: {sorted(unknown)}.")
    if meta.get("runtime", "jeeves") not in RUNTIMES:
        problems.append(f"runtime must be one of {RUNTIMES}.")
    model = meta.get("model")
    if "model" in meta:
        if not isinstance(model, dict) or not model.get("provider") or not model.get("model"):
            problems.append("model needs 'provider' and 'model'.")
        elif model.get("effort") is not None and model["effort"] not in EFFORTS:
            problems.append(f"model.effort must be one of {EFFORTS}.")
    max_tokens = meta.get("max_tokens", 4096)
    if not isinstance(max_tokens, int) or not 1 <= max_tokens <= 128_000:
        problems.append("max_tokens must be an integer between 1 and 128000.")

    skills = meta.get("skills")
    if "skills" in meta:
        if not isinstance(skills, list) or not skills:
            problems.append("skills must be a non-empty list of skill names.")
        else:
            for name in skills:
                if not isinstance(name, str) or not NAME_RE.match(name):
                    problems.append(f"skills: {name!r} is not a skill name.")
                elif skill_folder(name) is None:
                    problems.append(f"skills: {name!r} does not exist.")
                elif lint_skill(skill_folder(name)):
                    problems.append(f"skills: {name!r} does not pass the skill linter.")
            if len(set(map(str, skills))) != len(skills):
                problems.append("skills must not repeat.")

    triggers = meta.get("triggers", {})
    if not isinstance(triggers, dict):
        problems.append("triggers must be a mapping.")
    else:
        if set(triggers) - TRIGGER_KEYS:
            problems.append(f"triggers has unknown keys: {sorted(set(triggers) - TRIGGER_KEYS)}.")
        events = triggers.get("events", [])
        if not isinstance(events, list) or not all(
            isinstance(e, str) and e and len(e) <= EVENT_TYPE_LEN for e in events
        ):
            problems.append("triggers.events must be a list of event types.")
        schedule = triggers.get("schedule")
        if schedule is not None and (
            not isinstance(schedule, str) or not croniter.is_valid(schedule)
        ):
            problems.append("triggers.schedule must be a cron expression (Europe/Berlin).")

    limits = meta.get("limits", {})
    if not isinstance(limits, dict):
        problems.append("limits must be a mapping.")
    else:
        if set(limits) - LIMIT_KEYS:
            problems.append(f"limits has unknown keys: {sorted(set(limits) - LIMIT_KEYS)}.")
        steps = limits.get("max_steps", DEFAULT_MAX_STEPS)
        if not isinstance(steps, int) or not 1 <= steps <= MAX_STEPS_CEILING:
            problems.append(f"limits.max_steps must be between 1 and {MAX_STEPS_CEILING}.")
        cost = limits.get("cost_limit_eur")
        if cost is not None and (not isinstance(cost, int | float) or cost <= 0):
            problems.append("limits.cost_limit_eur must be a positive number.")

    if not isinstance(meta.get("case_file", False), bool):
        problems.append("case_file must be true or false.")

    if "input_schema" in meta:
        schema = meta["input_schema"]
        if not isinstance(schema, dict) or schema.get("type") != "object":
            problems.append("input_schema must be a JSON schema with type 'object'.")
        else:
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as exc:
                problems.append(f"input_schema is not a valid JSON schema: {exc.message}")


def lint(folder: Path) -> list[str]:
    """Return a list of problems; empty means the agent is valid."""
    problems: list[str] = []
    agent_md, meta_yaml = folder / "AGENT.md", folder / "agent.yaml"
    if not agent_md.is_file():
        problems.append("AGENT.md is missing.")
    if not meta_yaml.is_file():
        problems.append("agent.yaml is missing.")
    if problems:
        return problems
    try:
        front, body = _split_frontmatter(agent_md.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [f"AGENT.md frontmatter is not valid YAML: {exc}"]
    if front is None:
        return ["AGENT.md needs YAML frontmatter between '---' lines."]
    name = front.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name) or len(name) > 64:
        problems.append("name must be lower-case letters, digits and hyphens, max 64 chars.")
    elif name != folder.name:
        problems.append(f"name {name!r} must match the folder name {folder.name!r}.")
    description = front.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        problems.append("description is required (max 1024 chars).")
    if not body:
        problems.append("AGENT.md has no instructions.")
    try:
        meta = yaml.safe_load(meta_yaml.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [*problems, f"agent.yaml is not valid YAML: {exc}"]
    if not isinstance(meta, dict):
        return [*problems, "agent.yaml must be a mapping."]
    _lint_meta(meta, problems)
    lint_offer(meta, problems, allow_suggest=False)
    return problems


def _version(folder: Path) -> str:
    digest = hashlib.sha256()
    for file in ("AGENT.md", "agent.yaml"):
        digest.update((folder / file).read_bytes())
    return digest.hexdigest()[:16]


def load(name: str) -> Agent:
    if not NAME_RE.match(name):
        raise AgentInvalid(name, ["invalid agent name"])
    folder = agents_dir() / name
    if not folder.is_dir():
        raise AgentInvalid(name, ["agent not found"])
    problems = lint(folder)
    if problems:
        raise AgentInvalid(name, problems)
    front, body = _split_frontmatter((folder / "AGENT.md").read_text(encoding="utf-8"))
    meta = yaml.safe_load((folder / "agent.yaml").read_text(encoding="utf-8"))
    model, triggers, limits = meta["model"], meta.get("triggers") or {}, meta.get("limits") or {}
    return Agent(
        name=name,
        description=front["description"],
        instructions=body,
        runtime=meta.get("runtime", "jeeves"),
        provider=model["provider"],
        model=model["model"],
        effort=model.get("effort"),
        max_tokens=meta.get("max_tokens", 4096),
        skills=tuple(meta["skills"]),
        events=tuple(triggers.get("events", [])),
        schedule=triggers.get("schedule") or "",
        max_steps=limits.get("max_steps", DEFAULT_MAX_STEPS),
        cost_limit_eur=limits.get("cost_limit_eur"),
        input_schema=meta.get("input_schema", {"type": "object"}),
        label=meta.get("label", ""),
        quick_action=meta.get("quick_action", False),
        case_file=meta.get("case_file", False),
        version=_version(folder),
    )


def all_agent_folders() -> list[Path]:
    root = agents_dir()
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))


def valid_agents() -> list[Agent]:
    """All agents that pass the linter; invalid ones are skipped (the linter reports them)."""
    agents = []
    for folder in all_agent_folders():
        try:
            agents.append(load(folder.name))
        except AgentInvalid:
            continue
    return agents
