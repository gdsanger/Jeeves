"""Read-only development tracking for published Jeeves improvements (ADR 0134)."""

import re
import time
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import CharField, Exists, F, OuterRef, Q, Value
from django.db.models.functions import Cast, Concat
from django.utils import timezone
from django.utils.translation import gettext as _

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections.github import FULL_SHA, GitHubClient, GitHubError
from jeeves.connections.models import Connection
from jeeves.context import github as context_github

from . import improvement_issues
from .models import ImprovementProposal, ImprovementPullRequest, ImprovementTracking

MAX_PULLS = 12
BATCH = 24
MARKER = "rollout-confirmed"
MARKER_MAX_BYTES = 128
# The implementation workflow pushes to this branch and opens its draft PR from it (ADR 0139).
AGENT_SKILL = "improvement-agent-implement"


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


def agent_branch(number):
    return f"jeeves/issue-{int(number)}"


def _agent_started(tracking):
    improvement = tracking.improvement
    return Proposal.objects.filter(
        skill=AGENT_SKILL,
        run_urn=str(improvement.urn),
        on_behalf_of_id=improvement.on_behalf_of_id,
        status=Proposal.Status.EXECUTED,
    ).exists()


def _unlinked(tracking):
    """Pull numbers the person took off this improvement; code never links them again."""
    rows = AuditEntry.objects.filter(
        action="orchestration.improvement_pull_unlinked",
        object_urn=str(tracking.improvement.urn),
    ).values_list("details", flat=True)
    return {d.get("pull") for d in rows if isinstance(d, dict)}


def discover_agent_pulls(tracking, client):
    """Link the draft PR the implementation workflow opened, by its fixed branch (ADR 0139).

    Only a PR whose head is ``jeeves/issue-<n>`` of the same repository and whose base is this
    repository counts; a PR the person unlinked stays unlinked. Called during ``sync`` after an
    implementation stage was dispatched; reads only.
    """
    if not _agent_started(tracking):
        return
    branch = agent_branch(tracking.number)
    found = []
    for data in client.pulls_from_branch(tracking.repo, branch):
        head = data.get("head") if isinstance(data, dict) else None
        base = data.get("base") if isinstance(data, dict) else None
        head_repo = head.get("repo") if isinstance(head, dict) else None
        base_repo = base.get("repo") if isinstance(base, dict) else None
        number = data.get("number") if isinstance(data, dict) else None
        if (
            type(number) is int
            and 0 < number <= 2**31 - 1
            and number != tracking.number
            and isinstance(head, dict)
            and head.get("ref") == branch
            and isinstance(head_repo, dict)
            and str(head_repo.get("full_name", "")).lower() == tracking.repo.lower()
            and isinstance(base_repo, dict)
            and str(base_repo.get("full_name", "")).lower() == tracking.repo.lower()
        ):
            found.append(number)
    if not found:
        return
    skip = _unlinked(tracking)
    with transaction.atomic():
        ImprovementProposal.objects.select_for_update().get(pk=tracking.improvement_id)
        for number in sorted(set(found) - skip):
            if tracking.pull_requests.filter(number=number).exists():
                continue
            if tracking.pull_requests.count() >= MAX_PULLS:
                break
            tracking.pull_requests.create(number=number)
            _audit(tracking, None, "linked", number)


def _audit(tracking, user, action, number):
    audit.record(
        action=f"orchestration.improvement_pull_{action}",
        on_behalf_of=user or tracking.improvement.on_behalf_of,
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


def connection_for(repo):
    """The one GitHub read connection that serves ``repo``'s issues, or ``None``."""
    return _connection(repo)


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
    merged = data.get("merged")
    if state == "closed" and (merged is True or (merged is None and data.get("merged_at"))):
        state = "merged"
    elif state == "open" and data.get("draft") is True:
        state = "draft"
    merge_sha = data.get("merge_commit_sha")
    # An open or closed-unmerged pull request has only a test-merge SHA, which is ignored.
    if state != "merged" or not isinstance(merge_sha, str) or not FULL_SHA.fullmatch(merge_sha):
        merge_sha = ""
    return {"state": state, "title": str(data.get("title") or "")[:256], "merge_sha": merge_sha}


def confirmed_revision():
    """Full SHA of the last successful rollout of this instance, or ``None`` (unconfirmed).

    The marker written by deploy/deploy.sh counts only if it is a single valid full SHA that
    matches the running image's revision (exactly, or as its prefix of at least 12 hex digits).
    """
    revision = str(settings.JEEVES_REVISION or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{12,40}", revision):
        return None
    try:
        with open(Path(settings.JEEVES_DEPLOY_STATE_DIR) / MARKER, "rb") as handle:
            raw = handle.read(MARKER_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MARKER_MAX_BYTES:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    sha = text.strip()
    if not FULL_SHA.fullmatch(sha) or not sha.startswith(revision):
        return None
    return sha


def _inclusion(data, merge_sha, deployed_sha):
    """True/False from a consistent comparison response, ``None`` when it cannot be trusted."""
    merge_base = data.get("merge_base_commit")
    base = merge_base.get("sha") if isinstance(merge_base, dict) else None
    if not isinstance(base, str) or not FULL_SHA.fullmatch(base):
        return None
    status = data.get("status")
    if status == "ahead":
        return True if base == merge_sha else None
    if status == "behind":
        return False if base == deployed_sha else None
    if status == "diverged":
        return False if base not in (merge_sha, deployed_sha) else None
    return None


def _compare(rows, stamp, pull, merge_sha, client, deadline):
    deployed = confirmed_revision()
    if deployed is None:
        return
    known = (
        pull.deploy_merge_sha == merge_sha
        and pull.deploy_revision_sha == deployed
        and pull.deploy_included is not None
    )
    if known:
        return
    if merge_sha == deployed:
        included = True
    else:
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            data = client.compare(pull.tracking.repo, merge_sha, deployed)
        except GitHubError:
            return
        included = _inclusion(data, merge_sha, deployed)
        if included is None:
            return
    rows.filter(attempted_at=stamp).update(
        deploy_merge_sha=merge_sha,
        deploy_revision_sha=deployed,
        deploy_included=included,
        deploy_compared_at=timezone.now(),
    )


def _read(row, clients, *, factory, deadline=None):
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
    if isinstance(row, ImprovementPullRequest) and not fields["merge_sha"]:
        fields.update(
            deploy_merge_sha="",
            deploy_revision_sha="",
            deploy_included=None,
            deploy_compared_at=None,
        )
    rows.filter(attempted_at=stamp).update(**fields, checked_at=timezone.now(), error="")
    if isinstance(row, ImprovementTracking):
        try:
            discover_agent_pulls(row, client)
        except GitHubError:
            pass  # the issue was read; the PR is found on a later run
    if isinstance(row, ImprovementPullRequest) and fields["merge_sha"]:
        _compare(rows, stamp, row, fields["merge_sha"], client, deadline)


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
        _read(
            row,
            clients,
            factory=client_factory,
            deadline=started + settings.JEEVES_GITHUB_SYNC_BUDGET_SECONDS,
        )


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
    revision = confirmed_revision()
    return {
        "issue": tracking,
        "issue_label": issue_labels.get(tracking.state),
        "pulls": [
            {
                "row": pull,
                "label": stages.get(pull.state),
                "url": f"https://github.com/{tracking.repo}/pull/{pull.number}",
                **_deployment(pull, revision),
            }
            for pull in tracking.pull_requests.all()
        ],
    }


def deployment_evidence(pull, revision):
    """Deployment evidence of one pull request against the live ``revision`` (or ``None``)."""
    return _deployment(pull, revision)


def _deployment(pull, revision):
    """Deployment evidence per merged pull request, judged now from the live marker only."""
    if pull.state != "merged":
        return {"deployment": None}
    unconfirmed = {
        "deployment": "unconfirmed",
        "deployment_label": _("Deployment nicht bestätigt"),
    }
    if revision is None or not pull.merge_sha:
        return unconfirmed
    if pull.merge_sha == revision:
        included, compared_at = True, None
    elif (
        pull.deploy_merge_sha == pull.merge_sha
        and pull.deploy_revision_sha == revision
        and pull.deploy_included is not None
    ):
        included, compared_at = pull.deploy_included, pull.deploy_compared_at
    else:
        return unconfirmed
    if included:
        label = _("Auf dieser Instanz ausgerollt")
    else:
        label = _("Laufender Stand enthält diesen Merge nicht")
    return {
        "deployment": "deployed" if included else "absent",
        "deployment_label": label,
        "deployment_revision": revision[:12],
        "deployment_compared_at": compared_at,
    }
