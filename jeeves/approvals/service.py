"""Create, decide and execute proposals.

``approve``, ``reject`` and ``discard`` are called from the app only, never from the MCP server
or a chat (contract test). Category A proposals are approved by rule, on behalf of the principal.
Execution is at most once per action; an execution that has started is never repeated.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections import mail_html
from jeeves.connections.m365 import MAIL_ATTACHMENTS_MAX
from jeeves.connections.m365_tools import ATTACHMENT_TOOLS, MAIL_BODY_ARGS
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Connection
from jeeves.connections.tools import ToolRefused, call_tool, limit_reached
from jeeves.core.urn import URN, InvalidURN
from jeeves.storage.models import Upload

from .models import ActionExecution, Proposal, fingerprint

TITLE_MAX = 160


def short_title(text: str, limit: int = TITLE_MAX) -> str:
    """A title that never ends mid-word: the first sentence if it fits, else cut at the last
    space before ``limit`` with an ellipsis. Model-written titles are often whole paragraphs."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    head = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.!?](?= )", head) if m.end() >= limit // 4]
    if ends:
        return head[: ends[0]]
    cut = head[: limit - 1].rsplit(" ", 1)[0] if " " in head[: limit - 1] else head[: limit - 1]
    return cut.rstrip(" ,;:-–") + "…"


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
        title=short_title(title),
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


def approve(
    proposal: Proposal, *, by_user, expected_fingerprint: str, note: str = "", validate=None
) -> Proposal:
    """A person approves in the app. Executes the actions right away."""
    _expire_if_due(Proposal.objects.get(pk=proposal.pk))
    with transaction.atomic():
        proposal = _lock_open(proposal, expected_fingerprint)
        if validate is not None:
            validate(proposal)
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
    """Reject a pending proposal. An unclear one has nothing to reject: closing it means the
    person took care of it ("Erledigt")."""
    status = (
        Proposal.Status.DISMISSED
        if proposal.status == Proposal.Status.UNCLEAR
        else Proposal.Status.REJECTED
    )
    return _close(proposal, by_user=by_user, note=note, status=status, unclear_only=False)


def discard(proposal: Proposal, *, by_user, note: str = "") -> Proposal:
    """Close an unclear proposal as "nothing to do" ("Verwerfen"): unlike "Erledigt", the
    person says Jeeves' case was not worth handling. Only for unclear proposals; a pending one
    is rejected."""
    return _close(
        proposal, by_user=by_user, note=note, status=Proposal.Status.REJECTED, unclear_only=True
    )


def _close(proposal: Proposal, *, by_user, note: str, status: str, unclear_only: bool):
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status not in Proposal.OPEN:
            raise ProposalError("Proposal is not open.", reason="not_open")
        if unclear_only and proposal.status != Proposal.Status.UNCLEAR:
            raise ProposalError("Proposal is not unclear.", reason="not_unclear")
        proposal.status = status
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
        details={"status": status},
    )
    return proposal


def fold(proposals, *, into: Proposal) -> int:
    """Close unclear proposals whose case another open proposal already carries to the person,
    e.g. a step of an agent that itself ended unclear: one mail, one entry under "Braucht dich".
    Only unclear proposals (they have no actions); a pending one stays a choice of its own."""
    folded = 0
    for candidate in proposals:
        with transaction.atomic():
            proposal = Proposal.objects.select_for_update().get(pk=candidate.pk)
            if proposal.status != Proposal.Status.UNCLEAR or proposal.pk == into.pk:
                continue
            proposal.status = Proposal.Status.FOLDED
            proposal.decided_at = timezone.now()
            proposal.decision_note = f"Zusammengeführt mit {into.urn}"
            proposal.save(update_fields=["status", "decided_at", "decision_note"])
        audit.record(
            action="approvals.folded",
            on_behalf_of=proposal.on_behalf_of,
            object_urn=proposal.urn,
            skill=proposal.skill,
            details={"into": str(into.urn)},
        )
        folded += 1
    return folded


def supersede(proposal: Proposal, *, into: Proposal) -> bool:
    """Close an open proposal that a newer version replaces, at the person's request (ADR 0146).
    Folded, not rejected: the person did not turn it down. ``False`` if it was already decided."""
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status not in Proposal.OPEN or proposal.pk == into.pk:
            return False
        proposal.status = Proposal.Status.FOLDED
        proposal.decided_at = timezone.now()
        proposal.decision_note = f"Ersetzt durch {into.urn}"
        proposal.save(update_fields=["status", "decided_at", "decision_note"])
        audit.record(
            action="approvals.superseded",
            on_behalf_of=proposal.on_behalf_of,
            object_urn=proposal.urn,
            skill=proposal.skill,
            details={"into": str(into.urn)},
        )
    return True


def correct(
    proposal: Proposal,
    *,
    by_user,
    action_index: int,
    arguments: dict,
    expected_fingerprint: str | None = None,
) -> Proposal:
    """A person changes arguments of a pending action. The fingerprint changes with it, so a
    view that still shows the old version can no longer approve. With ``expected_fingerprint``
    the change applies only to the version the person saw."""
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status != Proposal.Status.PENDING:
            raise ProposalError("Proposal is not pending.", reason="not_pending")
        if expected_fingerprint is not None and expected_fingerprint != proposal.fingerprint:
            raise ProposalError("Proposal changed since it was shown.", reason="stale")
        actions = list(proposal.actions)
        action = dict(actions[action_index])
        merged = {**action["arguments"], **arguments}
        key = mail_body_key(action)
        if key and key in arguments and "html" not in arguments:
            # The plain body was corrected by hand: an older edited HTML would win over it.
            merged.pop("html", None)
        action["arguments"] = merged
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


def keep_actions(proposal: Proposal, *, by_user, keep, expected_fingerprint: str) -> Proposal:
    """A person leaves actions out of a pending proposal before approving it: only the indexes
    in ``keep`` stay. Refuses to leave none; that would be a rejection."""
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status != Proposal.Status.PENDING:
            raise ProposalError("Proposal is not pending.", reason="not_pending")
        if expected_fingerprint != proposal.fingerprint:
            raise ProposalError("Proposal changed since it was shown.", reason="stale")
        before = len(proposal.actions)
        actions = [a for i, a in enumerate(proposal.actions) if i in set(keep)]
        if not actions:
            raise ProposalError("No action left.", reason="no_action")
        proposal.actions = actions
        proposal.fingerprint = fingerprint(proposal.category, actions)
        proposal.save(update_fields=["actions", "fingerprint"])
    audit.record(
        action="approvals.actions_removed",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=proposal.urn,
        skill=proposal.skill,
        details={"removed": before - len(actions), "left": len(actions)},
    )
    return proposal


def mail_body_key(action: dict) -> str:
    """The argument that holds the plain body of a mail action of a Microsoft 365 connection
    (reply, reply draft, forward, new draft), or "" for any other action (ADR 0073)."""
    key = MAIL_BODY_ARGS.get(action.get("tool", ""), "")
    if not key or not isinstance(action.get("connection"), str):
        return ""
    kind = (
        Connection.objects.filter(slug=action["connection"]).values_list("kind", flat=True).first()
    )
    return key if kind == Connection.Kind.M365 else ""


def mail_body_html(action: dict) -> str:
    """The body of a mail action as the editor shows it: the person's sanitized HTML, else the
    skill's plain text as HTML."""
    key = mail_body_key(action)
    return mail_html.body(action.get("arguments") or {}, key) if key else ""


def correct_mail_body(
    proposal: Proposal, *, by_user, action_index: int, html: str, expected_fingerprint: str
) -> Proposal:
    """A person edits the body of a pending mail action in the HTML editor (ADR 0073). Code
    sanitizes the HTML and stores it as ``html``, with its plain version as the body argument;
    exactly this is sent once the person approves. Targets (mail, mailbox, recipient) are not
    touched here. The edit applies only to the version the person saw; like ``correct``, the
    fingerprint changes."""
    current = Proposal.objects.get(pk=proposal.pk)
    if current.status != Proposal.Status.PENDING:
        raise ProposalError("Proposal is not pending.", reason="not_pending")
    if expected_fingerprint != current.fingerprint:
        raise ProposalError("Proposal changed since it was shown.", reason="stale")
    actions = current.actions
    action = actions[action_index] if 0 <= action_index < len(actions) else {}
    key = mail_body_key(action)
    if not key:
        raise ProposalError("Action has no mail body.", reason="not_mail")
    cleaned = mail_html.sanitize(html)
    if len(cleaned) > mail_html.HTML_MAX_CHARS:
        raise ProposalError("Mail body too long.", reason="mail_too_long")
    text = mail_html.to_text(cleaned)
    if not text and key != "comment":
        raise ProposalError("Mail body is empty.", reason="mail_empty")
    return correct(
        proposal,
        by_user=by_user,
        action_index=action_index,
        arguments={key: text, "html": cleaned},
        expected_fingerprint=expected_fingerprint,
    )


def can_attach(action: dict) -> bool:
    """Whether a person may attach files to this mail action before approving it (ADR 0098):
    a mail that is sent at once from a Microsoft 365 mailbox."""
    return action.get("tool") in ATTACHMENT_TOOLS and bool(mail_body_key(action))


def _attached_urn(item) -> str:
    marker = item.get("file") if isinstance(item, dict) else None
    urn = marker.get("$file") if isinstance(marker, dict) else None
    return urn if isinstance(urn, str) else ""


def _upload_ids(urns) -> list[int]:
    ids = [urn.removeprefix("jeeves:upload:") for urn in urns if urn.startswith("jeeves:upload:")]
    return [int(i) for i in ids if i.isdigit()]


def mail_attachments(action: dict) -> list[dict]:
    """The files attached to a mail action, as the proposal page lists them."""
    items = (action.get("arguments") or {}).get("attachments") or []
    urns = [_attached_urn(item) for item in items]
    uploads = {str(u.urn): u for u in Upload.objects.filter(pk__in=_upload_ids(urns))}
    return [
        {
            "position": position,
            "name": item.get("name", "") if isinstance(item, dict) else "",
            "upload": uploads.get(urn),
        }
        for position, (item, urn) in enumerate(zip(items, urns, strict=True))
    ]


def _set_attachments(
    proposal: Proposal, *, by_user, action_index: int, change, expected_fingerprint: str, audit_as
) -> Proposal:
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status != Proposal.Status.PENDING:
            raise ProposalError("Proposal is not pending.", reason="not_pending")
        if expected_fingerprint != proposal.fingerprint:
            raise ProposalError("Proposal changed since it was shown.", reason="stale")
        actions = list(proposal.actions)
        if not 0 <= action_index < len(actions) or not can_attach(actions[action_index]):
            raise ProposalError("Files cannot be attached to this action.", reason="not_attachable")
        action = dict(actions[action_index])
        arguments = dict(action["arguments"])
        items = change(list(arguments.get("attachments") or []))
        targets = [t for t in action.get("target_args") or [] if t != "attachments"]
        if items:
            arguments["attachments"] = items
            targets.append("attachments")
        else:
            arguments.pop("attachments", None)
        action["arguments"] = arguments
        action["target_args"] = targets
        actions[action_index] = action
        proposal.actions = actions
        proposal.fingerprint = fingerprint(proposal.category, actions)
        proposal.save(update_fields=["actions", "fingerprint"])
    audit.record(
        action=audit_as,
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=proposal.urn,
        skill=proposal.skill,
        details={"action_index": action_index, "files": len(items)},
    )
    return proposal


def attach_files(
    proposal: Proposal, *, by_user, action_index: int, uploads, expected_fingerprint: str
) -> Proposal:
    """A person attaches stored files to a pending mail action (ADR 0098). Only markers go into
    the proposal; the bytes are read when the action runs. The fingerprint changes, so an older
    view can no longer approve. Together the files must fit into one Graph request."""
    uploads = list(uploads)

    def change(items):
        known = {_attached_urn(item) for item in items}
        for upload in uploads:
            if str(upload.urn) not in known:
                items.append({"name": upload.original_name, "file": {"$file": str(upload.urn)}})
                known.add(str(upload.urn))
        if len(items) > MAIL_ATTACHMENTS_MAX:
            raise ProposalError("Too many files.", reason="too_many_files")
        sizes = Upload.objects.filter(pk__in=_upload_ids(known)).values_list("size", flat=True)
        total = sum(sizes)
        if total > settings.JEEVES_MAIL_ATTACHMENT_MAX_BYTES:
            raise ProposalError("Files too large for one mail.", reason="files_too_large")
        return items

    return _set_attachments(
        proposal,
        by_user=by_user,
        action_index=action_index,
        change=change,
        expected_fingerprint=expected_fingerprint,
        audit_as="approvals.files_attached",
    )


def detach_file(
    proposal: Proposal, *, by_user, action_index: int, position: int, expected_fingerprint: str
) -> Proposal:
    """A person removes one attached file from a pending mail action (ADR 0098). The stored
    file stays; only the mail no longer carries it."""

    def change(items):
        if not 0 <= position < len(items):
            raise ProposalError("No such file.", reason="no_file")
        del items[position]
        return items

    return _set_attachments(
        proposal,
        by_user=by_user,
        action_index=action_index,
        change=change,
        expected_fingerprint=expected_fingerprint,
        audit_as="approvals.file_detached",
    )


# Refusals that stop an action before it leaves Jeeves: nothing was written anywhere, so a new
# proposal with the same actions cannot do anything twice.
NOT_SENT = {
    "daily_write_limit",
    "connection_disabled",
    "unknown_tool",
    "unclassified",
    "blocked",
    "removed",
    "unknown_connection",
    "agent_configuration",
    "write_classification_required",
}


def limits_reached(proposal: Proposal) -> list[str]:
    """Names of the connections whose daily write limit is used up, for a proposal that still
    waits: approving it now would be refused by the tool gate (ADR 0081). Shown before the
    click; the limit itself is never raised by code."""
    if proposal.status not in Proposal.OPEN:
        return []
    slugs = {a.get("connection") for a in proposal.actions if isinstance(a.get("connection"), str)}
    return [
        c.name
        for c in Connection.objects.filter(slug__in=slugs, enabled=True).order_by("name")
        if limit_reached(c)
    ]


def can_repropose(proposal: Proposal) -> bool:
    """A failed proposal whose actions never ran: the first one was refused by the tool gate
    (e.g. the daily write limit), the rest skipped or, if independent, refused as well. Anything
    that may have written rules it out; then the case needs a fresh run."""
    if proposal.status != Proposal.Status.FAILED or not proposal.actions:
        return False
    executions = list(proposal.executions.all())
    if ActionExecution.wrote([proposal.pk]) or not executions:
        return False
    refused = [e for e in executions if e.status == ActionExecution.Status.REFUSED]
    return any(e.index == 0 for e in refused) and all(e.error_type in NOT_SENT for e in refused)


def repropose(proposal: Proposal, *, by_user) -> Proposal:
    """A person asks to try a refused proposal again (ADR 0073). The failed proposal stays as it
    is; a new pending proposal with the same category and actions waits for a new approval.
    Only once per proposal."""
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if not can_repropose(proposal):
            raise ProposalError("Proposal cannot be proposed again.", reason="not_reproposable")
        if Proposal.objects.filter(retry_of=proposal).exists():
            raise ProposalError("Proposal was already proposed again.", reason="already_reproposed")
        fresh = create(
            skill=proposal.skill,
            run_urn=proposal.run_urn,
            category=proposal.category,
            title=proposal.title,
            summary=proposal.summary,
            actions=list(proposal.actions),
            contexts=proposal.contexts,
            on_behalf_of=proposal.on_behalf_of,
        )
        fresh.retry_of = proposal
        fresh.save(update_fields=["retry_of"])
    audit.record(
        action="approvals.reproposed",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=fresh.urn,
        skill=proposal.skill,
        details={"from": str(proposal.urn)},
    )
    return fresh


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
OUTPUT_SCALAR_MAX = 200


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


def _expand(arguments: dict, outputs: dict[int, dict], targets=()) -> dict:
    """Replace file and previous-output markers (set by the skill runner) right before the
    call. File bytes never sit in a proposal; the proposal's fingerprint covers the URN, and
    uploads are content-addressed, so the bytes cannot change behind an approval."""
    expanded = {}
    for key, value in arguments.items():
        if isinstance(value, dict) and set(value) == {"$file"}:
            value = _file_base64(value["$file"])
        elif isinstance(value, dict) and set(value) == {"$previous"}:
            value = _previous(value["$previous"], outputs)
        elif isinstance(value, list) and key in targets:
            # Files a person attached to a mail (ADR 0098): a list of objects whose ``file`` is
            # a marker. Only in a target argument (never model output), one level, file markers.
            value = [
                {
                    k: _file_base64(v["$file"])
                    if isinstance(v, dict) and set(v) == {"$file"}
                    else v
                    for k, v in item.items()
                }
                if isinstance(item, dict)
                else item
                for item in value
            ]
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
    if len(json.dumps(data, default=str)) <= OUTPUT_MAX_CHARS:
        return data
    # Too large (e.g. a created item echoing its long description): keep the short top-level
    # values, which hold the ids later steps and follow-ups read (ADR 0097).
    short = {
        key: value
        for key, value in data.items()
        if isinstance(value, (bool, int, float))
        or value is None
        or (isinstance(value, str) and len(value) <= OUTPUT_SCALAR_MAX)
    }
    return short if len(json.dumps(short, default=str)) <= OUTPUT_MAX_CHARS else {}


def execute(proposal: Proposal, *, client_factory=None) -> Proposal:
    """Run the approved actions in order, each at most once. Stops at the first failure, except
    for actions code marked ``independent`` (the same post on several networks, ADR 0142): they
    run whatever became of the ones before. One failed action makes the proposal failed."""
    if proposal.status != Proposal.Status.APPROVED:
        raise ProposalError("Only approved proposals are executed.", reason="not_approved")
    failed = False
    outputs: dict[int, dict] = {}
    for index, action in enumerate(proposal.actions):
        skip = failed and action.get("independent") is not True
        try:
            with transaction.atomic():
                execution = ActionExecution.objects.create(
                    proposal=proposal,
                    index=index,
                    name=action["name"],
                    status=ActionExecution.Status.SKIPPED
                    if skip
                    else ActionExecution.Status.RUNNING,
                )
        except IntegrityError:
            continue  # already started once: never again
        if skip:
            continue
        error_type = ""
        status = ActionExecution.Status.OK
        output = {}
        try:
            arguments = _expand(action["arguments"], outputs, set(action.get("target_args") or ()))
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
        failed = failed or status != ActionExecution.Status.OK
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
