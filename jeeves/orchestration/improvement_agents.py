"""Start one agent stage of a published improvement through the approval gate (ADR 0135).

One click starts a stage (ADR 0139): ``start`` prepares its category C approval and approves it
with the same click in the app. The implementation is the main stage: the workflow plans,
implements, opens one draft pull request, posts the plan on the issue and the review on the pull
request. ``plan`` is no longer offered on its own (old plan approvals stay visible); a ``review``
of a later state of a linked open pull request can still be started.

Three stages, each its own category C approval and its own lineage in the approvals ledger (no
new schema): ``plan``, ``implement`` and ``review``. The stage skills are labels of the
approval (``improvement-agent-<role>``), not skills that run. ``plan`` and ``implement`` belong
to the improvement (``jeeves:improvement:<pk>``); a ``review`` belongs to one pull request of it
(``jeeves:improvement:<pk>:pull:<n>``), so every open pull request can be reviewed once.

Only ``dispatch_agent`` of the ``gh_actions`` connection is called, behind the tool gate. The
repository comes from the verified GitHub issue of the J24 publication (it must equal
``JEEVES_IMPROVEMENT_GITHUB_REPO`` and the connection's ``config.repo``), the issue number from
that same ledger, the pull request from the J25 tracking (open only). Nothing else about the
improvement, its case or its brief leaves Jeeves: the workflow loads the issue itself.

A stage is dispatched once. While its approval is pending or sending, or after GitHub confirmed
a run, or after an ambiguous end (the request may have left), it cannot be prepared again; only
a refusal before anything was sent (``approvals.can_repropose``) allows a fresh approval.
"""

import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections import github_actions
from jeeves.connections.github import valid_repo
from jeeves.connections.models import Tool

from . import improvement_issues, improvement_tracking
from .models import ImprovementProposal

TOOL = github_actions.TOOL
ROLES = github_actions.ROLES
SKILLS = {role: f"improvement-agent-{role}" for role in ROLES}
READY = "ready"
DISPATCHED = "dispatched"
BLOCKING = ("pending", "sending", DISPATCHED, "uncertain")
_URN = re.compile(r"^jeeves:improvement:([0-9]{1,18})(?::pull:([1-9][0-9]{0,9}))?$")
SEND_TIMEOUT = timedelta(minutes=5)


class AgentError(ValueError):
    """The agent stage could not be prepared."""


def is_agent_skill(skill: str) -> bool:
    return skill in SKILLS.values()


def run_urn(improvement, role, pull=0):
    base = str(improvement.urn)
    return f"{base}:pull:{pull}" if role == "review" else base


def owner_of(approval):
    """Resolve the improvement of one of our stage approvals (or ``None``)."""
    role = next((r for r, skill in SKILLS.items() if skill == approval.skill), None)
    found = _URN.match(approval.run_urn)
    if role is None or found is None or (role == "review") != (found.group(2) is not None):
        return None
    return ImprovementProposal.objects.filter(
        pk=int(found.group(1)), on_behalf_of=approval.on_behalf_of
    ).first()


def _run(approval, role):
    """The verified workflow run of an executed approval, or ``None``."""
    execution = approval.executions.filter(index=0, status=ActionExecution.Status.OK).first()
    if execution is None or not isinstance(execution.output, dict) or len(approval.actions) != 1:
        return None
    sent = approval.actions[0].get("arguments", {})
    out = execution.output
    run_id = out.get("run_id")
    repo = sent.get("repo")
    if (
        not valid_repo(repo)
        or sent.get("role") != role
        or not github_actions.valid_run_id(run_id)
        or str(out.get("repo", "")).lower() != repo.lower()
        or out.get("role") != role
        or out.get("issue") != sent.get("issue")
        or out.get("pull") != sent.get("pull")
    ):
        return None
    return {"id": run_id, "url": github_actions.run_url(repo, run_id)}


def state(improvement, role, pull=0):
    """Status of one stage, read from the approvals and execution ledger."""
    approval = (
        Proposal.objects.filter(
            skill=SKILLS[role],
            run_urn=run_urn(improvement, role, pull),
            on_behalf_of_id=improvement.on_behalf_of_id,
        )
        .order_by("-pk")
        .first()
    )
    status, run = READY, None
    if approval is not None:
        if approval.status == Proposal.Status.EXECUTED:
            run = _run(approval, role)
            status = DISPATCHED if run else "uncertain"
        elif approval.status in Proposal.OPEN:
            status = "pending"
        elif approval.status == Proposal.Status.APPROVED:
            expired = (
                approval.decided_at is None or timezone.now() - approval.decided_at > SEND_TIMEOUT
            )
            status = "uncertain" if expired else "sending"
        elif approval.status == Proposal.Status.FAILED:
            status = READY if approvals.can_repropose(approval) else "uncertain"
    return {"role": role, "pull": pull, "status": status, "approval": approval, "run": run}


def overview(improvement):
    """Every stage with its status; one review per open pull request. Local reads only."""
    if improvement_issues.state(improvement)["issue"] is None:
        return None
    labels = {"plan": _("Plan (einzeln)"), "implement": _("Umsetzen lassen")}
    stages = [{**state(improvement, "implement"), "label": labels["implement"]}]
    plan = state(improvement, "plan")
    if plan["approval"] is not None:  # an earlier separate plan stays visible, never offered
        stages.insert(0, {**plan, "label": labels["plan"]})
    tracking = improvement_tracking.overview(improvement)
    reviews = [
        {**state(improvement, "review", pull["row"].number), "url": pull["url"], "row": pull["row"]}
        for pull in (tracking["pulls"] if tracking else [])
        if pull["row"].state == "open"
    ]
    return {"stages": stages, "reviews": reviews}


def validate_approval(approval):
    """Recheck a reviewed PR's association while committing the approval decision."""
    if approval.skill != SKILLS["review"]:
        return
    owner = owner_of(approval)
    if owner is not None:
        owner = ImprovementProposal.objects.select_for_update().get(pk=owner.pk)
        args = approval.actions[0]["arguments"]
        if improvement_tracking.has_open_pull(owner, args["pull"]):
            return
    raise approvals.ProposalError("The PR is no longer linked and open.", reason="agent_pull_stale")


@transaction.atomic
def prepare(pk, *, user, role, expected_revision, pull=None):
    if role not in ROLES:
        raise AgentError("role")
    improvement = (
        ImprovementProposal.objects.select_for_update()
        .filter(pk=pk, on_behalf_of=user, gap__on_behalf_of=user)
        .first()
    )
    if not improvement:
        raise AgentError("unknown")
    if (
        improvement.status != ImprovementProposal.Status.APPROVED
        or improvement.revision != expected_revision
    ):
        raise AgentError("stale")
    issue = improvement_issues.state(improvement)["issue"]
    if issue is None:
        raise AgentError("unpublished")
    repo, number = issue["ref"].rsplit("#", 1)
    if not valid_repo(repo) or repo.lower() != improvement_issues.destination().lower():
        raise AgentError("repo")
    if role == "review":
        if type(pull) is not int or not improvement_tracking.has_open_pull(improvement, pull):
            raise AgentError("pull")
    else:
        pull = 0
    current = state(improvement, role, pull)
    if current["status"] in ("pending", "sending"):
        return current["approval"]
    if current["status"] != READY:
        raise AgentError("blocked")
    connection = github_actions.connection_for(repo)
    if setup_problem(connection):
        raise AgentError("connection")
    titles = {
        "plan": _("Agent starten (Plan): %(title)s"),
        "implement": _("Agent starten (Umsetzung): %(title)s"),
        "review": _("Agent starten (Review PR #%(pull)s): %(title)s"),
    }
    return approvals.create(
        skill=SKILLS[role],
        run_urn=run_urn(improvement, role, pull),
        category="C",
        title=titles[role] % {"title": improvement.title, "pull": pull},
        summary=_(
            "GitHub Actions in %(repo)s startet den Agenten. Er lädt das Issue #%(issue)s "
            "selbst; Jeeves übergibt nur Rolle, Issue- und PR-Nummer. Eine Umsetzung öffnet "
            "einen Draft-PR, den du prüfst und mergst."
        )
        % {"repo": repo, "issue": number},
        on_behalf_of=user,
        actions=[
            {
                "name": TOOL,
                "tool": TOOL,
                "connection": connection.slug,
                "arguments": {"repo": repo, "role": role, "issue": int(number), "pull": pull},
                "target_args": list(github_actions.TARGET_ARGS[TOOL]),
            }
        ],
    )


def start(pk, *, user, role, expected_revision, pull=None):
    """Prepare a stage and approve it with the same click (ADR 0139).

    The click is the person's approval in the app: the prepared proposal is approved with its own
    fingerprint and dispatched once. A stage that is already sending or decided is returned as it
    is; nothing is approved twice.
    """
    approval = prepare(pk, user=user, role=role, expected_revision=expected_revision, pull=pull)
    if approval.status not in Proposal.OPEN:
        return approval
    try:
        return approvals.approve(
            approval,
            by_user=user,
            expected_fingerprint=approval.fingerprint,
            note=_("Mit dem Klick auf der Verbesserung freigegeben."),
            validate=validate_approval,
        )
    except approvals.ProposalError as exc:
        raise AgentError("pull" if exc.reason == "agent_pull_stale" else "blocked") from exc


def setup_problem(connection) -> str:
    """What is missing before the write tool can run: ``missing`` (no connection serves the
    repository), ``secret`` (no token), ``tool`` (``{TOOL}`` not classified as write), or ""."""
    if connection is None:
        return "missing"
    if not connection.has_secret:
        return "secret"
    if not Tool.objects.filter(
        connection=connection,
        name=TOOL,
        removed_at__isnull=True,
        classification=Tool.Classification.WRITE,
    ).exists():
        return "tool"
    return ""


def setup_state(repo):
    """The connection for ``repo`` (if any) and what it still lacks; for the person's hint."""
    connection = github_actions.connection_for(repo)
    return connection, setup_problem(connection)
