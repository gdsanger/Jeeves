"""GitHub wiki pages and issues as context sources (ADR 0105).

Projects are documented in their repository under ``docs/wiki`` (a GitHub Action mirrors that
folder into the repository's wiki), and what Claude should know later is kept as GitHub
issues. Jeeves reads both, never writes, and indexes them like Outline documents through
``service.index_text``. Called only by ``service.sync_github``.

- Only repositories named in the connection's ``config["repos"]`` are read. An entry is
  ``"owner/repo"`` or ``{"repo": …, "contexts": […], "wiki": "docs/wiki", "issues": true}``;
  ``wiki: ""`` or ``issues: false`` switches one part off. ``"owner/*"`` stands for every
  repository of that owner the token can see (archived ones left out), read again on every
  run, so a new project is picked up by itself; an entry naming one repository wins over the
  wildcard for it, e.g. for its own labels. Labels come from the entry, else from
  ``config["contexts"]``; a person's labels on a source win (ADR 0099).
- Wiki: the folder is listed on every run (one request per folder); a page is fetched only
  when its blob ``sha`` changed. A page whose file is gone is removed at once.
- Issues (never pull requests) are read oldest change first from a cursor per repository, so a
  run cut short by its time budget continues where it stopped. Comments are fetched only for
  an issue whose ``updated_at`` changed. A full pass (first run, then every
  ``JEEVES_GITHUB_FULL_SYNC_HOURS``) lists every issue and removes those that are gone, and the
  sources of repositories no longer configured.
- A run stops starting new requests once ``JEEVES_GITHUB_SYNC_BUDGET_SECONDS`` are spent; it
  runs with the short cluster timeout (contract test). A failed repository leaves its sources
  as they are; the others are synced.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections.github import (
    OWNER_WILDCARD,
    GitHubClient,
    GitHubError,
    valid_path,
    valid_repo,
)
from jeeves.connections.models import Connection
from jeeves.core.principal import principal

from . import service
from .models import Source, SyncState

WIKI_KIND = "github_wiki"
ISSUE_KIND = "github_issue"
KINDS = (WIKI_KIND, ISSUE_KIND)
DEFAULT_WIKI_PATH = "docs/wiki"
WIKI_SUFFIXES = (".md", ".markdown")
WIKI_MAX_DEPTH = 3
_HEADING = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Repo:
    repo: str
    contexts: tuple[str, ...]
    wiki: str
    issues: bool

    @property
    def name(self) -> str:
        return self.repo.split("/", 1)[1]

    @property
    def owner_wildcard(self) -> str:
        match = OWNER_WILDCARD.match(self.repo)
        return match.group(1) if match else ""


class _OutOfTime(Exception):
    pass


def repos(connection: Connection) -> list[Repo]:
    """The repositories of the connection's config; invalid entries are skipped."""
    config = connection.config or {}
    default_contexts = tuple(str(c) for c in config.get("contexts", []) if str(c))
    found: dict[str, Repo] = {}
    for entry in config.get("repos") or []:
        if isinstance(entry, str):
            entry = {"repo": entry}
        if not isinstance(entry, dict) or not (
            valid_repo(entry.get("repo")) or OWNER_WILDCARD.match(str(entry.get("repo")))
        ):
            continue
        wiki = entry.get("wiki", DEFAULT_WIKI_PATH)
        wiki = str(wiki).strip("/") if wiki else ""
        if wiki and not valid_path(wiki):
            wiki = ""
        contexts = entry.get("contexts")
        contexts = (
            tuple(str(c) for c in contexts if str(c))
            if isinstance(contexts, list)
            else default_contexts
        )
        repo = str(entry["repo"])
        found[repo.lower()] = Repo(repo, contexts, wiki, entry.get("issues", True) is not False)
    return list(found.values())


# URN ids hold no "/": the app's source route takes the URN as one path segment.
def expand(configured: list[Repo], client: GitHubClient) -> list[Repo]:
    """Replace ``owner/*`` entries by that owner's repositories the token can see. A
    repository named on its own keeps its own entry."""
    explicit = [r for r in configured if not r.owner_wildcard]
    wildcards = {r.owner_wildcard.lower(): r for r in configured if r.owner_wildcard}
    if not wildcards:
        return explicit
    named = {r.repo.lower() for r in explicit}
    found = []
    for row in client.repositories():
        name = str(row.get("full_name") or "")
        owner = name.split("/", 1)[0].lower()
        if (
            owner not in wildcards
            or row.get("archived")
            or not valid_repo(name)
            or name.lower() in named
        ):
            continue
        entry = wildcards[owner]
        named.add(name.lower())
        found.append(Repo(name, entry.contexts, entry.wiki, entry.issues))
    return explicit + sorted(found, key=lambda r: r.repo.lower())


def wiki_urn(repo: str, path: str, folder: str = DEFAULT_WIKI_PATH) -> str:
    """``github:wiki:<owner>:<repo>:<path below the wiki folder, "/" as ":">``."""
    rel = path[len(folder) + 1 :] if folder and path.startswith(folder + "/") else path
    return f"github:wiki:{repo.replace('/', ':')}:{quote(rel, safe='/').replace('/', ':')}"


def issue_urn(repo: str, number: int) -> str:
    """``github:issue:<owner>:<repo>:<number>``."""
    return f"github:issue:{repo.replace('/', ':')}:{int(number)}"


def wiki_url(repo: str, path: str) -> str:
    """The page in the repository's wiki: the action mirrors files by name, folders flatten."""
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if stem.lower() == "home":
        return f"https://github.com/{repo}/wiki"
    return f"https://github.com/{repo}/wiki/{quote(stem)}"


def page_title(path: str, text: str) -> str:
    match = _HEADING.search(text or "")
    if match:
        return match.group(1).strip()
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return stem.replace("-", " ").replace("_", " ").strip() or stem


def issue_text(repo: str, issue: dict, comments: list[dict]) -> str:
    state = "Geschlossen" if issue.get("state") == "closed" else "Offen"
    labels = ", ".join(_labels(issue))
    head = [f"{repo}#{issue.get('number')}", state]
    if labels:
        head.append(f"Labels: {labels}")
    author = (issue.get("user") or {}).get("login")
    if author:
        head.append(f"von {author}")
    if issue.get("created_at"):
        head.append(f"erstellt {str(issue['created_at'])[:10]}")
    parts = [f"# {issue.get('title') or ''}", " · ".join(head), str(issue.get("body") or "")]
    for comment in comments[: settings.JEEVES_GITHUB_COMMENTS_MAX]:
        who = (comment.get("user") or {}).get("login") or "?"
        when = str(comment.get("created_at") or "")[:10]
        parts.append(f"## Kommentar von {who} ({when})\n\n{comment.get('body') or ''}")
    return "\n\n".join(p for p in parts if p.strip())


def _labels(issue: dict) -> list[str]:
    out = []
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name:
            out.append(name)
    return out


def _contexts(repo: Repo, source: Source | None) -> list[str]:
    if source is not None and source.contexts_set_at is not None:
        return list(source.contexts)
    return list(repo.contexts)


class _Run:
    def __init__(self, connection, client, budget_seconds):
        self.connection = connection
        self.client = client
        self.deadline = time.monotonic() + budget_seconds
        self.indexed = 0
        self.removed = 0
        self.out_of_time = False

    def tick(self) -> None:
        if time.monotonic() >= self.deadline:
            self.out_of_time = True
            raise _OutOfTime

    def sources(self, repo: Repo, kind: str):
        return Source.objects.filter(
            kind=kind, metadata__connection=self.connection.slug, metadata__repo=repo.repo
        )

    # Wiki

    def wiki_files(self, repo: Repo, path: str, depth: int = 0) -> list[dict]:
        self.tick()
        files = []
        for entry in self.client.folder(repo.repo, path):
            name = str(entry.get("name") or "")
            if not name or name.startswith((".", "_")):
                continue  # hidden files, _Sidebar/_Footer of the wiki
            if entry.get("type") == "dir" and depth < WIKI_MAX_DEPTH:
                files += self.wiki_files(repo, str(entry.get("path") or ""), depth + 1)
            elif entry.get("type") == "file" and name.lower().endswith(WIKI_SUFFIXES):
                files.append(entry)
        return files

    def sync_wiki(self, repo: Repo) -> None:
        files = self.wiki_files(repo, repo.wiki)
        seen = set()
        for entry in files:
            path, sha = str(entry["path"]), str(entry.get("sha") or "")
            urn = wiki_urn(repo.repo, path, repo.wiki)
            seen.add(urn)
            source = Source.objects.filter(urn=urn).first()
            contexts = _contexts(repo, source)
            if source is not None and (
                source.status == Source.Status.REMOVED
                or ((source.metadata or {}).get("sha") == sha and source.contexts == contexts)
            ):
                continue  # unchanged, or a person removed it (ADR 0056)
            self.tick()
            text = self.client.blob_text(repo.repo, sha)
            service.index_text(
                urn,
                kind=WIKI_KIND,
                title=f"{repo.name} Wiki: {page_title(path, text)}",
                text=text,
                contexts=contexts,
                metadata={
                    "connection": self.connection.slug,
                    "repo": repo.repo,
                    "path": path,
                    "sha": sha,
                    "url": wiki_url(repo.repo, path),
                    "file_url": str(entry.get("html_url") or ""),
                },
                embed=False,
            )
            self.indexed += 1
        # The listing is complete, so a page not in it is gone from the repository.
        removed, _ = self.sources(repo, WIKI_KIND).exclude(urn__in=seen).delete()
        self.removed += removed

    # Issues

    def sync_issues(self, repo: Repo, cursors: dict, *, full: bool) -> None:
        since = "" if full else str(cursors.get(repo.repo) or "")
        seen = set()
        for issue in self.client.issues(repo.repo, since=since):
            number = int(issue["number"])
            urn = issue_urn(repo.repo, number)
            seen.add(urn)
            updated = str(issue.get("updated_at") or "")
            source = Source.objects.filter(urn=urn).first()
            contexts = _contexts(repo, source)
            if not (
                source is not None
                and (
                    source.status == Source.Status.REMOVED
                    or (
                        (source.metadata or {}).get("updated_at") == updated
                        and source.contexts == contexts
                    )
                )
            ):
                self.tick()
                comments = self.client.comments(repo.repo, number) if issue.get("comments") else []
                service.index_text(
                    urn,
                    kind=ISSUE_KIND,
                    title=f"{repo.name} #{number}: {issue.get('title') or ''}",
                    text=issue_text(repo.repo, issue, comments),
                    contexts=contexts,
                    metadata={
                        "connection": self.connection.slug,
                        "repo": repo.repo,
                        "number": number,
                        "state": "closed" if issue.get("state") == "closed" else "open",
                        "labels": _labels(issue),
                        "url": str(issue.get("html_url") or ""),
                        "updated_at": updated,
                    },
                    embed=False,
                )
                self.indexed += 1
            if updated:
                cursors[repo.repo] = updated
        if full:
            removed, _ = self.sources(repo, ISSUE_KIND).exclude(urn__in=seen).delete()
            self.removed += removed


def sync(
    connection: Connection,
    *,
    full: bool = False,
    client: GitHubClient | None = None,
    budget_seconds: float | None = None,
) -> SyncState:
    state, _ = SyncState.objects.get_or_create(connection=connection)
    now = timezone.now()
    full = (
        full
        or state.last_full_at is None
        or state.last_full_at < now - timedelta(hours=settings.JEEVES_GITHUB_FULL_SYNC_HOURS)
    )
    budget = (
        settings.JEEVES_GITHUB_SYNC_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    )
    configured = repos(connection)
    cursors = dict(state.cursors or {})
    errors: list[tuple[str, str]] = []
    run = None
    try:
        client = client or GitHubClient(connection)
        configured = expand(configured, client)
    except GitHubError as exc:
        errors.append(("", exc.reason))
    if client is not None and not errors:
        run = _Run(connection, client, budget)
        for repo in configured:
            try:
                if repo.wiki:
                    run.sync_wiki(repo)
                if repo.issues:
                    run.sync_issues(repo, cursors, full=full)
            except GitHubError as exc:
                errors.append((repo.repo, exc.reason))
            except _OutOfTime:
                break
    complete = run is not None and not run.out_of_time and not errors
    removed = run.removed if run else 0
    if full and complete:
        names = [r.repo for r in configured]
        gone = Source.objects.filter(kind__in=KINDS, metadata__connection=connection.slug).exclude(
            metadata__repo__in=names
        )
        dropped, _ = gone.delete()
        removed += dropped
        state.last_full_at = now
        for repo in list(cursors):
            if repo not in names:
                cursors.pop(repo)
    state.cursors = cursors
    state.cursor = now
    state.last_sync_at = now
    state.error_type = errors[0][1] if errors else ""
    state.documents = Source.objects.filter(
        kind__in=KINDS, metadata__connection=connection.slug
    ).count()
    state.save()
    audit.record(
        action="context.github_synced",
        on_behalf_of=principal(),
        outcome=AuditEntry.Outcome.FAILED if errors else AuditEntry.Outcome.OK,
        object_urn=connection.urn,
        details={
            "full": full,
            "repos": len(configured),
            "indexed": run.indexed if run else 0,
            "removed": removed,
            "out_of_time": bool(run and run.out_of_time),
            "errors": [{"repo": r, "error_type": e} for r, e in errors],
        },
    )
    return state
