"""Skill drafts (ADR 0033): AI writes, a person accepts.

The Jeeves MCP server can lint and save drafts; only the app accepts them. Accepting writes the
two files into ``JEEVES_LOCAL_SKILLS_DIR``. Repository skills are changed through git, never
through a draft, so a draft can never replace a reviewed skill.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from jeeves.audit import service as audit

from .definition import NAME_RE, lint, local_skills_dir, skills_dir
from .models import SkillDraft

MAX_FILE_CHARS = 50_000


class DraftError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def lint_files(name: str, skill_md: str, jeeves_yaml: str) -> list[str]:
    """Lint two files without saving anything, with the same linter as everywhere else."""
    if not NAME_RE.match(name or ""):
        return ["invalid skill name"]
    if len(skill_md) > MAX_FILE_CHARS or len(jeeves_yaml) > MAX_FILE_CHARS:
        return ["file too large"]
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(skill_md, encoding="utf-8")
        (folder / "jeeves.yaml").write_text(jeeves_yaml, encoding="utf-8")
        return lint(folder)


def _is_repo_skill(name: str) -> bool:
    return (skills_dir() / name).is_dir()


def save(name: str, skill_md: str, jeeves_yaml: str, *, on_behalf_of, note: str = ""):
    """Store a draft (also with lint problems, so they can be fixed). Never activates it."""
    if not NAME_RE.match(name or ""):
        raise DraftError("Invalid skill name.", reason="invalid_name")
    if _is_repo_skill(name):
        raise DraftError(
            "Repository skills are changed through git, not through drafts.", reason="repo_skill"
        )
    problems = lint_files(name, skill_md, jeeves_yaml)
    SkillDraft.objects.filter(name=name, status=SkillDraft.Status.DRAFT).update(
        status=SkillDraft.Status.DISCARDED, decided_at=timezone.now()
    )
    draft = SkillDraft.objects.create(
        name=name,
        skill_md=skill_md,
        jeeves_yaml=jeeves_yaml,
        problems=problems,
        note=note[:500],
        on_behalf_of=on_behalf_of,
    )
    audit.record(
        action="skills.draft_saved",
        on_behalf_of=on_behalf_of,
        object_urn=draft.urn,
        skill=name,
        details={"problems": len(problems)},
    )
    return draft


def _write_atomically(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


def accept(draft: SkillDraft, *, by_user) -> SkillDraft:
    """A person accepts a draft in the app; the skill becomes active."""
    root = local_skills_dir()
    if root is None:
        raise DraftError("JEEVES_LOCAL_SKILLS_DIR is not set.", reason="not_configured")
    with transaction.atomic():
        draft = SkillDraft.objects.select_for_update().get(pk=draft.pk)
        if draft.status != SkillDraft.Status.DRAFT:
            raise DraftError("Draft is not open.", reason="not_open")
        if _is_repo_skill(draft.name):
            raise DraftError("A repository skill has this name.", reason="repo_skill")
        problems = lint_files(draft.name, draft.skill_md, draft.jeeves_yaml)
        if problems:
            draft.problems = problems
            draft.save(update_fields=["problems"])
            raise DraftError("Draft has lint problems.", reason="lint_problems")
        folder = root / draft.name
        folder.mkdir(parents=True, exist_ok=True)
        _write_atomically(folder / "jeeves.yaml", draft.jeeves_yaml)
        _write_atomically(folder / "SKILL.md", draft.skill_md)
        draft.status, draft.decided_at, draft.decided_by = (
            SkillDraft.Status.ACCEPTED,
            timezone.now(),
            by_user,
        )
        draft.save(update_fields=["status", "decided_at", "decided_by"])
    audit.record(
        action="skills.draft_accepted",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=draft.urn,
        skill=draft.name,
    )
    return draft


def supersede(draft: SkillDraft) -> None:
    """A newer draft of the same Studio conversation replaces this one (ADR 0068).

    Same as saving a draft under the same name does: the old draft is closed as discarded, by
    code, not by a person.
    """
    SkillDraft.objects.filter(pk=draft.pk, status=SkillDraft.Status.DRAFT).update(
        status=SkillDraft.Status.DISCARDED, decided_at=timezone.now()
    )


def discard(draft: SkillDraft, *, by_user) -> SkillDraft:
    with transaction.atomic():
        draft = SkillDraft.objects.select_for_update().get(pk=draft.pk)
        if draft.status != SkillDraft.Status.DRAFT:
            raise DraftError("Draft is not open.", reason="not_open")
        draft.status, draft.decided_at, draft.decided_by = (
            SkillDraft.Status.DISCARDED,
            timezone.now(),
            by_user,
        )
        draft.save(update_fields=["status", "decided_at", "decided_by"])
    audit.record(
        action="skills.draft_discarded",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=draft.urn,
        skill=draft.name,
    )
    return draft
