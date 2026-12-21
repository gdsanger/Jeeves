"""Publish a reviewed Jeeves improvement through the existing GitHub issue approval gate."""

from django.conf import settings
from django.db import transaction
from django.utils.translation import gettext as _

from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections import github_issues
from jeeves.connections.github import valid_repo
from jeeves.connections.models import Tool

from .models import ImprovementProposal

SKILL = "improvement-to-github-issue"
TOOL = "create_issue"
READY = "ready"
BLOCKING = ("pending", "sending", "linked", "uncertain")


class HandoffError(ValueError):
    """The proposed publication could not be prepared."""


def owner_of(approval):
    """Resolve the improvement associated with one of our outbound approvals."""
    if approval.skill != SKILL or not approval.run_urn.startswith("jeeves:improvement:"):
        return None
    pk = approval.run_urn.removeprefix("jeeves:improvement:")
    if not pk.isascii() or not pk.isdecimal() or len(pk) > 18:
        return None
    return ImprovementProposal.objects.filter(
        pk=int(pk), on_behalf_of=approval.on_behalf_of
    ).first()


def _issue(approval):
    execution = approval.executions.filter(index=0, status=ActionExecution.Status.OK).first()
    if execution is None or not isinstance(execution.output, dict) or len(approval.actions) != 1:
        return None
    repo = approval.actions[0].get("arguments", {}).get("repo")
    found = execution.output.get("repo")
    number = execution.output.get("number")
    if (
        not valid_repo(repo)
        or not valid_repo(found)
        or repo.lower() != found.lower()
        or type(number) is not int
        or number < 1
    ):
        return None
    return {"ref": f"{repo}#{number}", "url": f"https://github.com/{repo}/issues/{number}"}


def state(improvement):
    """Read the status and verified issue link from the existing execution ledger."""
    approval = (
        Proposal.objects.filter(
            skill=SKILL, run_urn=str(improvement.urn), on_behalf_of_id=improvement.on_behalf_of_id
        )
        .order_by("-pk")
        .first()
    )
    issue = None
    status = READY
    if approval is not None:
        if approval.status == Proposal.Status.EXECUTED:
            issue = _issue(approval)
            status = "linked" if issue else "uncertain"
        elif approval.status in Proposal.OPEN:
            status = "pending"
        elif approval.status == Proposal.Status.APPROVED:
            status = "sending"
        elif approval.status == Proposal.Status.FAILED:
            status = READY if approvals.can_repropose(approval) else "uncertain"
    return {"status": status, "approval": approval, "issue": issue}


def destination():
    return settings.JEEVES_IMPROVEMENT_GITHUB_REPO.strip()


def payload(improvement, repo):
    """Only share the accepted brief and its title. Case material stays in Jeeves."""
    return {"repo": repo, "title": improvement.title, "body": improvement.brief}


@transaction.atomic
def prepare(pk, *, user, expected_revision):
    improvement = (
        ImprovementProposal.objects.select_for_update()
        .filter(pk=pk, on_behalf_of=user, gap__on_behalf_of=user)
        .first()
    )
    if not improvement:
        raise HandoffError("unknown")
    if (
        improvement.status != ImprovementProposal.Status.APPROVED
        or improvement.revision != expected_revision
        or not improvement.brief.strip()
    ):
        raise HandoffError("stale")
    current = state(improvement)
    if current["status"] in ("pending", "sending"):
        return current["approval"]
    if current["status"] != READY:
        raise HandoffError("blocked")

    repo = destination()
    if not valid_repo(repo):
        raise HandoffError("repo")
    connection = github_issues.connection_for(repo)
    if setup_problem(connection):
        raise HandoffError("connection")

    return approvals.create(
        skill=SKILL,
        run_urn=improvement.urn,
        category="C",
        title=_("GitHub-Issue anlegen: %(title)s") % {"title": improvement.title},
        summary=_("Für %(repo)s. GitHub erhält Titel und den freigegebenen Text.") % {"repo": repo},
        on_behalf_of=user,
        actions=[
            {
                "name": TOOL,
                "tool": TOOL,
                "connection": connection.slug,
                "arguments": payload(improvement, repo),
                "target_args": ["repo"],
            }
        ],
    )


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
    connection = github_issues.connection_for(repo)
    return connection, setup_problem(connection)
