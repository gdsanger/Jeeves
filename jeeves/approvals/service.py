"""Create, decide and execute proposals.

``approve`` and ``reject`` are called from the app only, never from the MCP server or a chat
(contract test). Category A proposals are approved by rule, on behalf of the principal.
Execution is at most once per action; an execution that has started is never repeated.
"""

from __future__ import annotations

import base64
import json
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Connection
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.core.urn import URN, InvalidURN
from jeeves.storage.models import Upload

from .models import ActionExecution, Proposal, fingerprint


class ProposalError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def create(
    *,
    skill: str,
    run_urn: str,
    category: str,
    title: str,
    actions: list[dict],
    on_behalf_of,
    summary: str = "",
    contexts=(),
    unclear: bool = False,
) -> Proposal:
    proposal = Proposal.objects.create(
        skill=skill,
        run_urn=str(run_urn),
        category=category,
        status=Proposal.Status.UNCLEAR if unclear else Proposal.Status.PENDING,
        title=title[:300],
        summary=summary,
        actions=actions,
        fingerprint=fingerprint(category, actions),
        contexts=list(contexts),
        on_behalf_of=on_behalf_of,
        expires_at=timezone.now() + timedelta(days=settings.JEEVES_PROPOSAL_TTL_DAYS),
    )
    audit.record(
        action="approvals.proposal_created",
        on_behalf_of=on_behalf_of,
        object_urn=proposal.urn,
        skill=skill,
        contexts=contexts,
        details={"category": category, "actions": len(actions), "unclear": unclear},
    )
    return proposal


def _expire_if_due(proposal: Proposal) -> None:
    """Outside any transaction, so the EXPIRED state survives the refusal."""
    if (
        proposal.status in Proposal.OPEN
        and proposal.expires_at
        and proposal.expires_at <= timezone.now()
    ):
        Proposal.objects.filter(pk=proposal.pk, status__in=Proposal.OPEN).update(
            status=Proposal.Status.EXPIRED
        )
        raise ProposalError("Proposal has expired.", reason="expired")


def _lock_open(proposal: Proposal, expected_fingerprint: str) -> Proposal:
    proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
    if proposal.status != Proposal.Status.PENDING:
        raise ProposalError("Proposal is not pending.", reason="not_pending")
    current = fingerprint(proposal.category, proposal.actions)
    if expected_fingerprint != proposal.fingerprint or current != proposal.fingerprint:
        raise ProposalError("Proposal changed since it was shown.", reason="stale")
    return proposal


def approve(proposal: Proposal, *, by_user, expected_fingerprint: str, note: str = "") -> Proposal:
    """A person approves in the app. Executes the actions right away."""
    _expire_if_due(Proposal.objects.get(pk=proposal.pk))
    with transaction.atomic():
        proposal = _lock_open(proposal, expected_fingerprint)
        proposal.status = Proposal.Status.APPROVED
        proposal.decided_at = timezone.now()
        proposal.decided_by = by_user
        proposal.decision_note = note
        proposal.save(update_fields=["status", "decided_at", "decided_by", "decision_note"])
    audit.record(
        action="approvals.approved",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=proposal.urn,
        skill=proposal.skill,
        approval_urn=proposal.urn,
    )
    return execute(proposal)


def approve_by_rule(proposal: Proposal) -> Proposal:
    """Category A: approved by rule, on behalf of the principal."""
    if proposal.category != "A":
        raise ProposalError("Only category A is approved by rule.", reason="not_category_a")
    _expire_if_due(Proposal.objects.get(pk=proposal.pk))
    with transaction.atomic():
        proposal = _lock_open(proposal, proposal.fingerprint)
        proposal.status = Proposal.Status.APPROVED
        proposal.decided_at = timezone.now()
        proposal.save(update_fields=["status", "decided_at"])
    audit.record(
        action="approvals.approved_by_rule",
        on_behalf_of=proposal.on_behalf_of,
        object_urn=proposal.urn,
        skill=proposal.skill,
        approval_urn=proposal.urn,
    )
    return execute(proposal)


def reject(proposal: Proposal, *, by_user, note: str = "") -> Proposal:
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status not in Proposal.OPEN:
            raise ProposalError("Proposal is not open.", reason="not_open")
        proposal.status = (
            Proposal.Status.DISMISSED
            if proposal.status == Proposal.Status.UNCLEAR
            else Proposal.Status.REJECTED
        )
        proposal.decided_at = timezone.now()
        proposal.decided_by = by_user
        proposal.decision_note = note
        proposal.save(update_fields=["status", "decided_at", "decided_by", "decision_note"])
    audit.record(
        action="approvals.rejected",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=proposal.urn,
        skill=proposal.skill,
    )
    return proposal


def correct(proposal: Proposal, *, by_user, action_index: int, arguments: dict) -> Proposal:
    """A person changes arguments of a pending action. The fingerprint changes with it, so a
    view that still shows the old version can no longer approve."""
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status != Proposal.Status.PENDING:
            raise ProposalError("Proposal is not pending.", reason="not_pending")
        actions = list(proposal.actions)
        action = dict(actions[action_index])
        action["arguments"] = {**action["arguments"], **arguments}
        actions[action_index] = action
        proposal.actions = actions
        proposal.fingerprint = fingerprint(proposal.category, actions)
        proposal.save(update_fields=["actions", "fingerprint"])
    audit.record(
        action="approvals.corrected",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=proposal.urn,
        skill=proposal.skill,
        details={"action_index": action_index, "arguments": sorted(arguments)},
    )
    return proposal


def expire_due(now=None) -> int:
    """Expire open proposals past their date. Each one is audited, so experience can count it."""
    now = now or timezone.now()
    with transaction.atomic():
        due = list(
            Proposal.objects.select_for_update()
            .filter(status__in=Proposal.OPEN, expires_at__isnull=False, expires_at__lte=now)
            .only("pk", "skill", "on_behalf_of_id")
        )
        Proposal.objects.filter(pk__in=[p.pk for p in due]).update(status=Proposal.Status.EXPIRED)
    for proposal in due:
        audit.record(
            action="approvals.expired",
            on_behalf_of=proposal.on_behalf_of,
            object_urn=proposal.urn,
            skill=proposal.skill,
        )
    return len(due)


OUTPUT_MAX_CHARS = 20_000


class _Unresolvable(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _file_base64(urn: str) -> str:
    try:
        parsed = URN.parse(urn)
    except InvalidURN as exc:
        raise _Unresolvable("file_invalid") from exc
    upload = Upload.objects.filter(pk=int(parsed.id) if parsed.id.isdigit() else 0).first()
    if (parsed.system, parsed.type) != ("jeeves", "upload") or upload is None:
        raise _Unresolvable("file_missing")
    try:
        with upload.file.open("rb") as handle:
            return base64.b64encode(handle.read()).decode()
    except OSError as exc:
        raise _Unresolvable("file_unreadable") from exc


def _previous(path: str, outputs: dict[int, dict]):
    head, _, rest = path.partition(".")
    value = outputs.get(int(head)) if head.isdigit() else None
    for part in rest.split("."):
        if not isinstance(value, dict) or part not in value:
            raise _Unresolvable("previous_missing")
        value = value[part]
    return value


def _expand(arguments: dict, outputs: dict[int, dict]) -> dict:
    """Replace file and previous-output markers (set by the skill runner) right before the
    call. File bytes never sit in a proposal; the proposal's fingerprint covers the URN, and
    uploads are content-addressed, so the bytes cannot change behind an approval."""
    expanded = {}
    for key, value in arguments.items():
        if isinstance(value, dict) and set(value) == {"$file"}:
            value = _file_base64(value["$file"])
        elif isinstance(value, dict) and set(value) == {"$previous"}:
            value = _previous(value["$previous"], outputs)
        expanded[key] = value
    return expanded


def _output(result) -> dict:
    """The structured part of a tool result, or the first text if it is a JSON object."""
    data = result.structured
    if not isinstance(data, dict):
        data = {}
        for text in result.texts:
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                data = parsed
                break
    if isinstance(data, dict) and set(data) == {"result"} and isinstance(data["result"], dict):
        data = data["result"]  # FastMCP wraps non-object return types
    return data if len(json.dumps(data, default=str)) <= OUTPUT_MAX_CHARS else {}


def execute(proposal: Proposal, *, client_factory=None) -> Proposal:
    """Run the approved actions in order, each at most once. Stops at the first failure."""
    if proposal.status != Proposal.Status.APPROVED:
        raise ProposalError("Only approved proposals are executed.", reason="not_approved")
    failed = False
    outputs: dict[int, dict] = {}
    for index, action in enumerate(proposal.actions):
        try:
            with transaction.atomic():
                execution = ActionExecution.objects.create(
                    proposal=proposal,
                    index=index,
                    name=action["name"],
                    status=ActionExecution.Status.SKIPPED
                    if failed
                    else ActionExecution.Status.RUNNING,
                )
        except IntegrityError:
            continue  # already started once: never again
        if failed:
            continue
        error_type = ""
        status = ActionExecution.Status.OK
        output = {}
        try:
            arguments = _expand(action["arguments"], outputs)
            connection = Connection.objects.get(slug=action["connection"])
            client = client_factory(connection) if client_factory else None
            result = call_tool(
                connection,
                action["tool"],
                arguments,
                on_behalf_of=proposal.on_behalf_of,
                client=client,
            )
            if result.is_error:
                status, error_type = ActionExecution.Status.ERROR, "tool_error"
            else:
                output = _output(result)
        except _Unresolvable as exc:
            status, error_type = ActionExecution.Status.REFUSED, exc.reason
        except Connection.DoesNotExist:
            status, error_type = ActionExecution.Status.REFUSED, "unknown_connection"
        except ToolRefused as exc:
            status, error_type = ActionExecution.Status.REFUSED, exc.reason
        except McpError as exc:
            status, error_type = ActionExecution.Status.ERROR, exc.error_type
        execution.status = status
        execution.error_type = error_type
        execution.output = output
        execution.finished_at = timezone.now()
        execution.save(update_fields=["status", "error_type", "output", "finished_at"])
        outputs[index] = output
        failed = status != ActionExecution.Status.OK
    proposal.status = Proposal.Status.FAILED if failed else Proposal.Status.EXECUTED
    proposal.save(update_fields=["status"])
    audit.record(
        action="approvals.executed",
        on_behalf_of=proposal.on_behalf_of,
        outcome=AuditEntry.Outcome.FAILED if failed else AuditEntry.Outcome.OK,
        object_urn=proposal.urn,
        skill=proposal.skill,
        approval_urn=proposal.urn,
        details={"actions": len(proposal.actions), "failed": failed},
    )
    return proposal
