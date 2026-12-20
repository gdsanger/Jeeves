"""Read-only catalogue of product capabilities and their declared prerequisites (ADR 0128)."""

import re
from pathlib import Path

import yaml
from django.conf import settings

from jeeves.agents.definition import valid_agents
from jeeves.connections.models import Connection, Tool
from jeeves.skills.definition import valid_skills

_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
_PATH = re.compile(r"jeeves/(?:[a-z_][a-z_0-9]*/)*[a-z_][a-z_0-9]*\.py")
_FIELDS = {"id", "label", "description", "implementation", "skills", "agents", "tools"}
_REQUIRED = {"id", "label", "description", "implementation"}


class InvalidCatalogue(ValueError):
    """The shipped capability manifest needs correction."""


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _identifier(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _refs(row, field, predicate):
    values = row.get(field, [])
    if not isinstance(values, list) or not all(predicate(value) for value in values):
        raise InvalidCatalogue(f"{row['id']}: invalid {field} list")
    if len(set(values)) != len(values):
        raise InvalidCatalogue(f"{row['id']}: duplicate {field} references")
    return values


def _tool_group(group):
    if not isinstance(group, dict) or set(group) != {"connection", "requires"}:
        return False
    selector, requires = group["connection"], group["requires"]
    if not isinstance(selector, dict):
        return False
    if set(selector) == {"slug"}:
        valid_selector = _identifier(selector["slug"])
    elif set(selector) == {"kind"}:
        valid_selector = selector["kind"] in Connection.Kind.values
    else:
        valid_selector = selector == {"kind": "web", "slug_setting": "JEEVES_WEB_CONNECTION"}
    return (
        valid_selector
        and isinstance(requires, dict)
        and bool(requires)
        and all(
            _text(name) and mode in (Tool.Classification.READ, Tool.Classification.WRITE)
            for name, mode in requires.items()
        )
    )


def load(root: Path | None = None) -> list[dict]:
    """Validate shipped definitions without consulting tenant configuration."""
    root = root if root is not None else settings.BASE_DIR
    try:
        manifest = yaml.safe_load((root / "config/capabilities.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise InvalidCatalogue(f"Cannot read the capability catalogue: {exc}") from exc
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema_version", "capabilities"}
        or type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != 1
        or not isinstance(manifest["capabilities"], list)
        or not manifest["capabilities"]
    ):
        raise InvalidCatalogue("Expected schema_version 1 and a non-empty capabilities list")

    seen = set()
    for row in manifest["capabilities"]:
        if not isinstance(row, dict) or not _REQUIRED <= set(row) <= _FIELDS:
            raise InvalidCatalogue("Invalid capability fields")
        key = row["id"]
        if not _identifier(key) or key in seen:
            raise InvalidCatalogue(f"Invalid or duplicate capability id: {key!r}")
        seen.add(key)
        if not (_text(row["label"]) and _text(row["description"])):
            raise InvalidCatalogue(f"{key}: label and description are required")
        paths = _refs(row, "implementation", lambda s: _text(s) and _PATH.fullmatch(s))
        if not paths or any(not (root / path).is_file() for path in paths):
            raise InvalidCatalogue(f"{key}: implementation must reference existing modules")
        for field, filename in (("skills", "jeeves.yaml"), ("agents", "agent.yaml")):
            for name in _refs(row, field, _identifier):
                if not (root / field / name / filename).is_file():
                    raise InvalidCatalogue(f"{key}: unknown {field} reference {name!r}")
        tools = row.get("tools", [])
        if not isinstance(tools, list) or not all(_tool_group(group) for group in tools):
            raise InvalidCatalogue(f"{key}: invalid tool requirements")
    return sorted(manifest["capabilities"], key=lambda row: row["id"])


def snapshot() -> dict:
    """Describe capabilities and local prerequisite status. Never call tools or models."""
    definitions = load()
    skills = {skill.name for skill in valid_skills()}
    agents = {agent.name for agent in valid_agents()}
    tool_sets = {}
    tools = Tool.objects.filter(
        connection__enabled=True,
        removed_at__isnull=True,
        classification__in=(Tool.Classification.READ, Tool.Classification.WRITE),
    ).values_list("connection__slug", "connection__kind", "name", "classification")
    for slug, kind, name, classification in tools:
        tool_sets.setdefault((slug, kind), {})[name] = classification

    capabilities = []
    for row in definitions:
        unmet = [
            {"type": kind, "id": name}
            for kind, field, enabled in (("skill", "skills", skills), ("agent", "agents", agents))
            for name in row.get(field, [])
            if name not in enabled
        ]
        for group in row.get("tools", []):
            selector, requires = group["connection"], group["requires"]
            match = dict(selector)
            if setting := match.pop("slug_setting", None):
                match["slug"] = getattr(settings, setting)
            if not any(
                all({"slug": slug, "kind": kind}[key] == value for key, value in match.items())
                and all(toolset.get(name) == mode for name, mode in requires.items())
                for (slug, kind), toolset in tool_sets.items()
            ):
                unmet.append({"type": "tools", **group})
        capabilities.append({**row, "prerequisites_met": not unmet, "unmet": unmet})
    return {"schema_version": 1, "capabilities": capabilities}
