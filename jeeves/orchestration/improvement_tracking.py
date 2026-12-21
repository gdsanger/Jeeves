"""Read-only development tracking for published Jeeves improvements (ADR 0134)."""

import re
import time
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import CharField, Exists, F, OuterRef, Q, Value
from django.db.models.functions import Cast, Concat
from django.utils import timezone
from django.utils.translation import gettext as _

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.github import GitHubClient, GitHubError
from jeeves.connections.models import Connection
from jeeves.context import github as context_github

from . import improvement_issues
from .models import ImprovementProposal, ImprovementPullRequest, ImprovementTracking

MAX_PULLS = 12
BATCH = 24


class TrackingError(ValueError):
    """The selected pull request cannot be attached."""


def has_open_pull(improvement, number):
    return ImprovementPullRequest.objects.filter(
        tracking__improvement=improvement, number=number, state="open"
    ).exists()


def ensure(improvement):
    """Create tracking from the verified J24 execution result, with no network request."""
    issue = improvement_issues.state(improvement)["issue"]
    if issue is None:
        return None
    repo, number = issue["ref"].rsplit("#", 1)
    return ImprovementTracking.objects.get_or_create(
        improvement=improvement, defaults={"repo": repo, "number": int(number)}
    )[0]


def _number(value, repo):
    text = value.strip()
    prefix = f"https://github.com/{repo}/pull/"
    if text.lower().startswith(prefix.lower()):
        text = text[len(prefix) :]
    if not re.fullmatch(r"[1-9][0-9]{0,9}", text) or int(text) > 2**31 - 1:
        raise TrackingError("invalid_pull")
    return int(text)


@transaction.atomic
def link_pull(improvement, value, *, user):
    improvement = ImprovementProposal.objects.select_for_update().get(
        pk=improvement.pk, on_behalf_of=user, gap__on_behalf_of=user
    )
    tracking = ensure(improvement)
    if tracking is None:
        raise TrackingError("unpublished")
    number = _number(value, tracking.repo)
    if number == tracking.number:
        raise TrackingError("invalid_pull")
    existing = tracking.pull_requests.filter(number=number).first()
    if existing is not None:
        return existing
    if tracking.pull_requests.count() >= MAX_PULLS:
        raise TrackingError("pull_limit")
    pull = tracking.pull_requests.create(number=number)
    _audit(tracking, user, "linked", number)
    return pull


@transaction.atomic
def unlink_pull(improvement, number, *, user):
    improvement = ImprovementProposal.objects.select_for_update().get(
        pk=improvement.pk, on_behalf_of=user, gap__on_behalf_of=user
    )
    row = ImprovementPullRequest.objects.filter(tracking__improvement=improvement, number=number)
    if (pull := row.select_related("tracking").first()) is not None:
        row.delete()
        _audit(pull.tracking, user, "unlinked", number)


def _audit(tracking, user, action, number):
    audit.record(
        action=f"orchestration.improvement_pull_{action}",
        on_behalf_of=user,
        actor_user=user,
        object_urn=tracking.improvement.urn,
        details={"repo": tracking.repo, "pull": number},
    )


def _connection(repo):
    exact, wildcard = [], []
    for connection in Connection.objects.filter(kind=Connection.Kind.GITHUB, enabled=True):
        if not connection.has_secret:
            continue
        configured = context_github.repos(connection)
        named = next((r for r in configured if r.repo.lower() == repo.lower()), None)
        if named is not None:
            if named.issues:
                exact.append(connection)
            continue
        if any(
            r.issues and r.repo.lower() == repo.split("/")[0].lower() + "/*" for r in configured
        ):
            wildcard.append(connection)
    matches = exact or wildcard
    return matches[0] if len(matches) == 1 else None


def _issue_fields(data):
    state = data.get("state")
    if state not in ("open", "closed") or "pull_request" in data:
        raise GitHubError("Expected an issue.", reason="bad_response")
    assignees = data.get("assignees")
    names = (
        [
            r["login"][:100]
            for r in assignees
            if isinstance(r, dict) and isinstance(r.get("login"), str)
        ]
        if isinstance(assignees, list)
        else []
    )
    return {"state": state, "assignees": names[:25]}


def _pull_fields(data, repo):
    state = data.get("state")
    base = data.get("base") or {}
    base_repo = base.get("repo") if isinstance(base, dict) else None
    target = base_repo.get("full_name") if isinstance(base_repo, dict) else None
    if (
        state not in ("open", "closed")
        or not isinstance(target, str)
        or target.lower() != repo.lower()
    ):
        raise GitHubError("Unexpected pull request.", reason="bad_response")
    if data.get("merged") is True or data.get("merged_at"):
        state = "merged"
    elif state == "open" and data.get("draft") is True:
        state = "draft"
    return {"state": state, "title": str(data.get("title") or "")[:256]}


def _read(row, clients, *, factory):
    stamp = timezone.now()
    rows = type(row).objects.filter(pk=row.pk)
    if not rows.filter(attempted_at=row.attempted_at).update(attempted_at=stamp):
        return
    tracking = row.tracking if isinstance(row, ImprovementPullRequest) else row
    repo = tracking.repo
    try:
        if repo.lower() not in clients:
            connection = _connection(repo)
            clients[repo.lower()] = factory(connection) if connection else None
        client = clients[repo.lower()]
        if client is None:
            raise GitHubError("No matching GitHub read connection.", reason="config")
        fields = (
            _pull_fields(client.pull_request(repo, row.number), repo)
            if isinstance(row, ImprovementPullRequest)
            else _issue_fields(client.issue(repo, row.number))
        )
    except GitHubError as exc:
        rows.filter(attempted_at=stamp).update(error=exc.reason[:40])
        return
    rows.filter(attempted_at=stamp).update(**fields, checked_at=timezone.now(), error="")


def sync(*, client_factory=GitHubClient):
    """Read the least recently attempted rows first, within the scheduled time budget."""
    started = time.monotonic()
    candidates = ImprovementProposal.objects.filter(
        tracking__isnull=True, status=ImprovementProposal.Status.APPROVED
    ).annotate(ref=Concat(Value("jeeves:improvement:"), Cast("pk", CharField())))
    executed = Proposal.objects.filter(
        run_urn=OuterRef("ref"),
        on_behalf_of_id=OuterRef("on_behalf_of_id"),
        skill=improvement_issues.SKILL,
        status=Proposal.Status.EXECUTED,
        executions__status="ok",
        executions__output__has_keys=["repo", "number"],
    )
    for improvement in candidates.filter(Exists(executed)).order_by("-pk")[:BATCH]:
        ensure(improvement)

    due = timezone.now() - timedelta(minutes=settings.JEEVES_GITHUB_SYNC_MINUTES)
    query = Q(attempted_at__isnull=True) | Q(attempted_at__lte=due)
    # Settled work is checked less often so active work keeps moving.
    hourly = Q(attempted_at__lte=timezone.now() - timedelta(hours=1))
    order = F("attempted_at").asc(nulls_first=True)
    issues = ImprovementTracking.objects.filter(query & (~Q(state="closed") | hourly)).order_by(
        order, "pk"
    )[:BATCH]
    pulls = (
        ImprovementPullRequest.objects.filter(query & (~Q(state__in=("closed", "merged")) | hourly))
        .select_related("tracking")
        .order_by(order, "pk")[:BATCH]
    )
    clients = {}
    oldest = timezone.now() - timedelta(days=36500)
    for row in sorted([*issues, *pulls], key=lambda item: item.attempted_at or oldest)[:BATCH]:
        if time.monotonic() - started >= settings.JEEVES_GITHUB_SYNC_BUDGET_SECONDS:
            break
        _read(row, clients, factory=client_factory)


def overview(improvement):
    tracking = ImprovementTracking.objects.filter(improvement=improvement).first()
    if tracking is None:
        return None
    issue_labels = {"open": _("Offen"), "closed": _("Geschlossen")}
    stages = {
        "draft": _("Entwurf"),
        "open": _("Offen zur Prüfung"),
        "merged": _("Gemergt"),
        "closed": _("Geschlossen ohne Merge"),
    }
    return {
        "issue": tracking,
        "issue_label": issue_labels.get(tracking.state),
        "pulls": [
            {
                "row": pull,
                "label": stages.get(pull.state),
                "url": f"https://github.com/{tracking.repo}/pull/{pull.number}",
            }
            for pull in tracking.pull_requests.all()
        ],
    }
