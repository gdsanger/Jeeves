"""What a person can do with one source of the context index (ADR 0056).

The context page finds a source; this module shows it and acts on it. Everything is built by
code from the stored source: skill inputs, the options a recommendation may choose from, the
link to the original. Every write to another system goes through a skill and its proposal
(category C) and reaches Outlook only as a draft; nothing is sent.

- **Original**: a mail opens in Outlook on the web (link read from Graph), an Outline document
  at its URL, an upload as the stored file.
- **Reply** to a mail: ``mail-reply-draft``, saved as a draft in the mail's thread.
- **Forward** a mail: ``forward-mail``, the original with its attachments as a draft to one
  recipient the person typed.
- **Share or answer by mail** (uploads, Outline documents): ``source-mail`` or, with the file
  attached, ``source-mail-with-file``; mailbox and recipient are typed by the person.
- **Letter**: ``source-letter`` drafts the text, privately, for Perculasoft or for GDS; nothing
  is written anywhere, the text is shown on the source page and can be downloaded as a Word
  letter in the sender's brand (``jeeves.orchestration.office``, ADR 0090).
- **Structure as Word**: ``structure-document`` gives an upload's or a mail's text headings,
  lists and tables; it writes nothing, code renders the Word file from its stored result.
- **Recommendation**: ``source-advice`` picks up to three of the options code offers for this
  source; the page shows them as links to the actions, nothing runs before a click.
- **Analyse again** (mail): the mail butler runs again for the mail's event, with today's
  context and memory.
- **Context labels**: the person sets the source's labels by hand (``set_contexts``, ADR
  0099); they stay through every re-index and are the labels of a new butler run. A sentence
  built by code, edited by the person, can be kept as a confirmed fact.
- **Remove from the context**: the source (and a mail's attachments) leave Jeeves' index; the
  original stays where it is. ``restore`` takes it back.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections import m365
from jeeves.connections.models import Mailbox, MailMessage
from jeeves.context import service as context
from jeeves.context.models import Source
from jeeves.core.urn import URN, InvalidURN
from jeeves.memory import service as memory
from jeeves.skills.models import SkillRun
from jeeves.storage.models import Upload, is_pdf

from . import mail as mail_intake
from . import noise, service, todos
from .models import Event, Task, Todo

ADVICE_SKILL = "source-advice"
LETTER_SKILL = "source-letter"
STRUCTURE_SKILL = "structure-document"
# A longer text does not fit one model answer as a whole document (max_tokens of the skill).
STRUCTURE_MAX_CHARS = 40_000
MAIL_SKILL = "source-mail"
MAIL_FILE_SKILL = "source-mail-with-file"
FORWARD_SKILL = "forward-mail"
REPLY_SKILL = "mail-reply-draft"
BUTLER_AGENT = "mail-butler"
REMOVABLE = ("mail", "upload", "outline", "github_wiki", "github_issue")
ADVICE_OPTIONS_MAX = 3
HINT_MAX = 1000
PLAIN_WORD_TYPES = (".txt", ".md", ".markdown", ".html", ".htm")
RUNS_SHOWN = 10
ATTACHMENTS_OFFERED_MAX = 5

SENDERS = {"privat": "Privat", "perculasoft": "Perculasoft e.K.", "gds": "GDS mbH"}

# Every option a recommendation may choose from: key -> (label, description). Which of them a
# source offers is decided by ``options``; the model never adds one.
OPTIONS = {
    "reply": ("Antwort per Mail", "Antwort an den Absender als Entwurf im Mailverlauf."),
    "forward": ("Weiterleiten", "Die Mail mit Anhängen als Entwurf an jemanden weiterleiten."),
    "share": ("Teilen per Mail", "Als Mail-Entwurf an jemanden schicken, eine Datei im Anhang."),
    "answer_mail": ("Antwort per Mail", "Auf das Schreiben per Mail-Entwurf antworten."),
    "letter": ("Brief ausarbeiten", "Antwort als Brief (privat, Perculasoft oder GDS) entwerfen."),
    "todo": ("Aufgabe anlegen", "Eine Aufgabe in Jeeves dazu anlegen und qualifizieren lassen."),
    "offers": (
        "Passende Skills vorschlagen",
        "Jeeves sieht sich den Inhalt an und schlägt passende Skills vor (z. B. Beleg nach KiGis).",
    ),
    "reanalyse": (
        "Neu analysieren",
        "Den Mail-Butler mit dem heutigen Kontext erneut laufen lassen.",
    ),
    "remove": ("Aus dem Kontext entfernen", "Nicht mehr finden lassen; das Original bleibt."),
    "nothing": ("Nichts tun", "Nur aufbewahren, z. B. als Nachweis."),
}
KIND_OPTIONS = {
    "mail": ["reply", "forward", "letter", "offers", "todo", "reanalyse", "remove", "nothing"],
    "upload": ["share", "answer_mail", "letter", "offers", "todo", "remove", "nothing"],
    "outline": ["share", "todo", "nothing"],
    "github_wiki": ["share", "todo", "nothing"],
    "github_issue": ["share", "todo", "nothing"],
}
# Sources whose original is a page on the web (Outline, GitHub): a mail about them carries
# the link, and their text is Markdown.
LINKED_KINDS = ("outline", "github_wiki", "github_issue")


class SourceError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Original:
    """Where the original of a source is: an external ``url``, or a stored upload."""

    url: str = ""
    upload: Upload | None = None
    todo: Todo | None = None


def get(urn: str) -> Source | None:
    return Source.objects.filter(urn=str(urn)).first()


def _object_id(source: Source, kind: str) -> int | None:
    try:
        parsed = URN.parse(source.urn)
    except InvalidURN:
        return None
    if (parsed.system, parsed.type) != ("jeeves", kind) or not parsed.id.isdigit():
        return None
    return int(parsed.id)


def mail_of(source: Source) -> MailMessage | None:
    pk = _object_id(source, "mail")
    if pk is None:
        return None
    return MailMessage.objects.select_related("mailbox__connection").filter(pk=pk).first()


def upload_of(source: Source) -> Upload | None:
    pk = _object_id(source, "upload")
    return Upload.objects.filter(pk=pk).first() if pk is not None else None


def todo_of(source: Source) -> Todo | None:
    pk = _object_id(source, "todo")
    return Todo.objects.filter(pk=pk).first() if pk is not None else None


def skill_inputs(source: Source) -> dict:
    """The source as skill inputs, built by code: the text reaches the skill in its own section
    (``<mail>``, ``<file>``, ``<source>``) through the URN, never as an input value."""
    inputs = {"title": source.title[:300], "kind": source.kind[:20]}
    upload = upload_of(source)
    if source.kind == "mail" and mail_of(source) is not None:
        inputs["mail_urn"] = source.urn
    elif upload is not None:
        inputs["upload_urn"] = source.urn
        inputs["filename"] = upload.original_name[:255]
    else:
        inputs["source_urn"] = source.urn
    return inputs


def options(source: Source) -> list[str]:
    """The actions this source offers (keys of ``OPTIONS``)."""
    if source.status == Source.Status.REMOVED:
        return []
    keys = list(KIND_OPTIONS.get(source.kind, []))
    if source.kind == "mail" and mail_of(source) is None:
        keys = [k for k in keys if k not in ("reply", "forward", "offers", "reanalyse")]
    if source.kind == "upload" and upload_of(source) is None:
        keys = [k for k in keys if k not in ("share", "offers")]
    return keys


def _require(source: Source, key: str) -> None:
    if key not in options(source):
        raise SourceError(f"{key!r} is not offered for this source.", reason="not_offered")


def _hint(hint: str) -> dict:
    hint = (hint or "").strip()
    return {"hint": hint[:HINT_MAX]} if hint else {}


def _recipient(to: str, to_name: str) -> dict:
    to = (to or "").strip()
    try:
        validate_email(to)
    except ValidationError as exc:
        raise SourceError("Invalid recipient.", reason="recipient") from exc
    inputs = {"to": to}
    if (to_name or "").strip():
        inputs["to_name"] = " ".join(to_name.split())[:200]
    return inputs


def _submit(source: Source, skill: str, inputs: dict, *, by_user, action: str) -> Task:
    with transaction.atomic():
        if Task.objects.filter(
            kind=Task.Kind.SKILL, name=skill, origin_urn=source.urn, status__in=Task.OPEN
        ).exists():
            raise SourceError("This already runs for the source.", reason="running")
        task = service.submit(
            Task.Kind.SKILL,
            skill,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=source.urn,
        )
        audit.record(
            action="orchestration.source_action_requested",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=source.urn,
            details={"action": action, "task": str(task.urn)},
        )
    return task


# Reading ---------------------------------------------------------------------------------


def original(source: Source) -> Original:
    """Where the original is. For a mail this asks Graph for its Outlook link (a click, never
    a page view). Raises ``SourceError`` if the original cannot be reached."""
    if source.kind == "mail":
        mail = mail_of(source)
        if mail is None:
            raise SourceError("The mail is not known any more.", reason="mail_missing")
        if not (mail.mailbox.connection.enabled and mail.mailbox.enabled):
            raise SourceError("The mailbox is switched off.", reason="mailbox_off")
        try:
            url = m365.web_link(mail.mailbox, mail.graph_id, mail.internet_message_id)
        except m365.GraphError as exc:
            raise SourceError("Graph did not answer.", reason="graph") from exc
        if not url:
            raise SourceError("The mail is not in the mailbox any more.", reason="not_found")
        return Original(url=url)
    upload = upload_of(source)
    if upload is not None:
        return Original(upload=upload)
    todo = todo_of(source)
    if todo is not None:
        return Original(todo=todo)
    url = str((source.metadata or {}).get("url") or "")
    if url.startswith("https://"):
        return Original(url=url)
    raise SourceError("No original known for this source.", reason="no_original")


def runs(source: Source) -> list[dict]:
    """Recent tasks for this source (and, for a mail, the butler's runs for its event), each
    with its skill run and proposal."""
    origins = [source.urn]
    mail = mail_of(source)
    if mail is not None and mail.event_urn:
        origins.append(mail.event_urn)
    tasks = list(Task.objects.filter(origin_urn__in=origins).order_by("-created_at")[:RUNS_SHOWN])
    skill_runs = {
        r.task_urn: r for r in SkillRun.objects.filter(task_urn__in=[str(t.urn) for t in tasks])
    }
    proposal_ids = []
    for run in skill_runs.values():
        if run.proposal_urn:
            parsed = URN.parse(run.proposal_urn)
            if parsed.id.isdigit():
                proposal_ids.append(int(parsed.id))
    proposals = {str(p.urn): p for p in Proposal.objects.filter(pk__in=proposal_ids)}
    rows = []
    for task in tasks:
        run = skill_runs.get(str(task.urn))
        agent_run = service.agent_run_of(task) if task.kind == Task.Kind.AGENT else None
        rows.append(
            {
                "task": task,
                "run": run,
                "proposal": proposals.get(run.proposal_urn) if run else None,
                "summary": (agent_run.summary or "") if agent_run else "",
            }
        )
    return rows


def _latest_result(source: Source, skill: str) -> SkillRun | None:
    task_urns = [
        str(t.urn)
        for t in Task.objects.filter(kind=Task.Kind.SKILL, name=skill, origin_urn=source.urn)
    ]
    return (
        SkillRun.objects.filter(task_urn__in=task_urns, status=SkillRun.Status.OK)
        .order_by("-started_at")
        .first()
    )


def advice(source: Source) -> dict | None:
    """The latest recommendation: summary and up to three options the source still offers."""
    run = _latest_result(source, ADVICE_SKILL)
    if run is None or not isinstance(run.result, dict):
        return None
    offered, chosen = options(source), []
    for entry in run.result.get("options") or []:
        key = entry.get("key") if isinstance(entry, dict) else None
        if key in offered and key not in [c["key"] for c in chosen]:
            chosen.append(
                {
                    "key": key,
                    "label": OPTIONS[key][0],
                    "reason": str(entry.get("reason") or "")[:200],
                }
            )
        if len(chosen) >= ADVICE_OPTIONS_MAX:
            break
    return {
        "summary": str(run.result.get("summary") or ""),
        "options": chosen,
        "at": run.started_at,
    }


def letters(source: Source, limit: int = 3) -> list[dict]:
    """Letters drafted for this source, newest first (text only, nothing was written)."""
    task_urns = [
        str(t.urn)
        for t in Task.objects.filter(kind=Task.Kind.SKILL, name=LETTER_SKILL, origin_urn=source.urn)
    ]
    rows = []
    for run in SkillRun.objects.filter(task_urn__in=task_urns, status=SkillRun.Status.OK).order_by(
        "-started_at"
    )[:limit]:
        result = run.result if isinstance(run.result, dict) else {}
        rows.append(
            {
                "run_id": run.pk,
                "at": run.started_at,
                "label": str((run.inputs or {}).get("sender") or ""),
                "sender": SENDERS.get((run.inputs or {}).get("sender"), ""),
                "recipient": str(result.get("recipient") or ""),
                "subject": str(result.get("subject") or ""),
                "text": str(result.get("text") or ""),
            }
        )
    return rows


def letter_run(source: Source, run_id: int) -> SkillRun:
    """One successful letter draft of this source (for its Word file)."""
    return _run_of(source, LETTER_SKILL, run_id)


def _run_of(source: Source, skill: str, run_id: int) -> SkillRun:
    task_urns = [
        str(t.urn)
        for t in Task.objects.filter(kind=Task.Kind.SKILL, name=skill, origin_urn=source.urn)
    ]
    run = SkillRun.objects.filter(
        pk=run_id, task_urn__in=task_urns, status=SkillRun.Status.OK
    ).first()
    if run is None or not isinstance(run.result, dict):
        raise SourceError("No such result for this source.", reason="no_result")
    return run


def word_offers(source: Source) -> dict:
    """Which Word files this source offers: ``plain`` (an uploaded TXT, Markdown or HTML file,
    turned into Word by code) and ``structure`` (the structuring skill on its text)."""
    if source.status == Source.Status.REMOVED:
        return {"plain": False, "structure": False}
    upload = upload_of(source)
    plain = upload is not None and upload.original_name.lower().endswith(PLAIN_WORD_TYPES)
    text = context.full_text(source.urn) if source.kind in ("upload", "mail") else ""
    structure = bool(text.strip()) and len(text) <= STRUCTURE_MAX_CHARS
    return {"plain": plain, "structure": structure, "too_long": len(text) > STRUCTURE_MAX_CHARS}


def structured(source: Source, limit: int = 3) -> list[dict]:
    """Structured versions of this source, newest first (the skill's stored results)."""
    task_urns = [
        str(t.urn)
        for t in Task.objects.filter(
            kind=Task.Kind.SKILL, name=STRUCTURE_SKILL, origin_urn=source.urn
        )
    ]
    rows = []
    for run in SkillRun.objects.filter(task_urn__in=task_urns, status=SkillRun.Status.OK).order_by(
        "-started_at"
    )[:limit]:
        result = run.result if isinstance(run.result, dict) else {}
        blocks = result.get("blocks") if isinstance(result.get("blocks"), list) else []
        rows.append(
            {
                "run_id": run.pk,
                "at": run.started_at,
                "title": str(result.get("title") or ""),
                "blocks": len(blocks),
                "headings": sum(
                    1 for b in blocks if isinstance(b, dict) and b.get("type") == "heading"
                ),
                "hint": str((run.inputs or {}).get("hint") or ""),
            }
        )
    return rows


def structure_run(source: Source, run_id: int) -> SkillRun:
    return _run_of(source, STRUCTURE_SKILL, run_id)


def attachments(source: Source) -> list[dict]:
    """A mail's attachments as stored uploads (name, upload id, whether it opens inline)."""
    mail = mail_of(source)
    rows = []
    for item in (mail.attachments if mail else None) or []:
        try:
            parsed = URN.parse(str(item.get("urn")))
        except (InvalidURN, AttributeError):
            continue
        if parsed.type == "upload" and parsed.id.isdigit():
            name = item.get("name") or parsed.id
            rows.append(
                {
                    "name": name,
                    "upload_id": int(parsed.id),
                    "pdf": is_pdf(name),
                }
            )
    return rows


def attachment_uploads(source: Source) -> list[Upload]:
    """A mail's stored attachments that are still in the context, at most
    ``ATTACHMENTS_OFFERED_MAX``, in the mail's order."""
    ids = [a["upload_id"] for a in attachments(source)]
    removed = set(
        Source.objects.filter(
            urn__in=[str(URN("jeeves", "upload", str(i))) for i in ids],
            status=Source.Status.REMOVED,
        ).values_list("urn", flat=True)
    )
    found = {u.pk: u for u in Upload.objects.filter(pk__in=ids)}
    rows = [found[i] for i in dict.fromkeys(ids) if i in found and str(found[i].urn) not in removed]
    return rows[:ATTACHMENTS_OFFERED_MAX]


# Acting ----------------------------------------------------------------------------------


def advise(source: Source, *, by_user) -> Task:
    keys = options(source)
    if not keys:
        raise SourceError("No options for this source.", reason="not_offered")
    inputs = {
        **skill_inputs(source),
        "options": [{"key": k, "label": OPTIONS[k][0], "description": OPTIONS[k][1]} for k in keys],
    }
    return _submit(source, ADVICE_SKILL, inputs, by_user=by_user, action="advice")


def structure(source: Source, *, hint: str = "", by_user) -> Task:
    """Let the structuring skill give the source's text a structure for a Word file."""
    offers = word_offers(source)
    if offers.get("too_long"):
        raise SourceError("The text is too long to structure at once.", reason="too_long")
    if not offers["structure"]:
        raise SourceError("Nothing to structure.", reason="not_offered")
    inputs = {**skill_inputs(source), **_hint(hint)}
    return _submit(source, STRUCTURE_SKILL, inputs, by_user=by_user, action="structure")


def draft_letter(source: Source, *, sender: str, hint: str = "", by_user) -> Task:
    _require(source, "letter")
    if sender not in SENDERS:
        raise SourceError("Unknown sender.", reason="sender")
    inputs = {**skill_inputs(source), "sender": sender, **_hint(hint)}
    return _submit(source, LETTER_SKILL, inputs, by_user=by_user, action="letter")


def reply(source: Source, *, hint: str = "", by_user) -> Task:
    _require(source, "reply")
    inputs = {"mail_urn": source.urn, **_hint(hint)}
    return _submit(source, REPLY_SKILL, inputs, by_user=by_user, action="reply")


def forward(source: Source, *, to: str, to_name: str = "", hint: str = "", by_user) -> Task:
    _require(source, "forward")
    inputs = {"mail_urn": source.urn, **_recipient(to, to_name), **_hint(hint)}
    return _submit(source, FORWARD_SKILL, inputs, by_user=by_user, action="forward")


def mail_about(
    source: Source,
    *,
    purpose: str,
    mailbox: Mailbox,
    to: str,
    to_name: str = "",
    hint: str = "",
    attach: bool = False,
    by_user,
) -> Task:
    """A mail draft about an upload or a document to a recipient the person typed: to share it
    (``share``, optionally with the file attached) or to answer it (``answer_mail``)."""
    key = {"share": "share", "answer": "answer_mail"}.get(purpose)
    if key is None:
        raise SourceError("Unknown purpose.", reason="purpose")
    _require(source, key)
    if mailbox not in todos.reminder_mailboxes():
        raise SourceError("Mailbox not available.", reason="mailbox")
    inputs = {
        **skill_inputs(source),
        "mailbox_urn": str(mailbox.urn),
        "purpose": purpose,
        **_recipient(to, to_name),
        **_hint(hint),
    }
    url = str((source.metadata or {}).get("url") or "")
    if source.kind in LINKED_KINDS and url.startswith("https://"):
        inputs["link"] = url[:1000]
    skill = MAIL_SKILL
    if attach:
        upload = upload_of(source)
        if upload is None:
            raise SourceError("Only a stored file can be attached.", reason="no_file")
        if upload.size > settings.JEEVES_MAIL_ATTACHMENT_MAX_BYTES:
            raise SourceError("The file is too large for a mail draft.", reason="too_large")
        skill = MAIL_FILE_SKILL
    return _submit(source, skill, inputs, by_user=by_user, action=f"mail_{purpose}")


def to_todo(source: Source, *, by_user) -> Todo:
    """A todo about this source; the qualification finds the source through the context."""
    _require(source, "todo")
    text = f"{source.title or source.urn}\n\nQuelle: {source.urn}"
    todo = todos.capture(text, by_user=by_user)
    audit.record(
        action="orchestration.source_action_requested",
        on_behalf_of=by_user,
        actor_user=by_user,
        object_urn=source.urn,
        details={"action": "todo", "todo": str(todo.urn)},
    )
    return todo


def offer_skills(source: Source, *, instruction: str = "", by_user) -> list:
    """Offer the skills declared for this kind of source, ranked by the suggestion skill
    (ADR 0067). ``instruction`` is the person's optional hint; nothing runs before a click."""
    _require(source, "offers")
    instruction = (instruction or "").strip()[:HINT_MAX]
    if source.kind == "mail":
        offered = service.offer_for_mail(source.urn, instruction=instruction, by_user=by_user)
        # A mail is often only the envelope of a scan (ADR 0092): its files get the skills
        # offered for uploads, shown on the mail's page.
        for upload in attachment_uploads(source):
            offered += service.offer_for_upload(
                upload, instruction=instruction, by_user=by_user, replace_others=False
            )
        return offered
    return service.offer_for_upload(upload_of(source), instruction=instruction, by_user=by_user)


def start_skill(source: Source, name: str, *, hint: str = "", by_user) -> Task:
    """Run one of the skills declared for a mail or an upload, inputs built here (ADR 0146). Not
    ``chosen``: the person did not pick it for the file by a click (ADR 0144)."""
    _require(source, "offers")
    skill = next((s for s in service.candidates_for(source.kind) if s.name == name), None)
    if skill is None:
        raise SourceError("This skill is not offered here.", reason="not_offered")
    upload = upload_of(source)
    inputs = service.upload_inputs(upload) if upload else {"mail_urn": source.urn}
    properties = (skill.input_schema or {}).get("properties") or {}
    key = next((k for k in ("hint", "instruction") if k in properties), "")
    if key and hint.strip():
        inputs[key] = hint.strip()[:HINT_MAX]
    return _submit(source, name, inputs, by_user=by_user, action="skill")


def reanalyse(source: Source, *, by_user) -> Task:
    """Run the mail butler again for this mail's event, with today's context and memory. Its
    proposals go through approval like the first time."""
    _require(source, "reanalyse")
    mail = mail_of(source)
    if not mail.event_urn:
        raise SourceError("The mail has no event yet.", reason="no_event")
    parsed = URN.parse(mail.event_urn)
    event = Event.objects.filter(pk=int(parsed.id) if parsed.id.isdigit() else 0).first()
    if event is None:
        raise SourceError("The mail's event is gone.", reason="no_event")
    with transaction.atomic():
        if Task.objects.filter(
            kind=Task.Kind.AGENT, origin_urn=mail.event_urn, status__in=Task.OPEN
        ).exists():
            raise SourceError("The mail is being analysed.", reason="running")
        task = service.submit(
            Task.Kind.AGENT,
            BUTLER_AGENT,
            {"event": {"type": event.type, "object_urn": event.object_urn, **event.payload}},
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=mail.event_urn,
            contexts=labels_of(source, mail),
        )
        audit.record(
            action="orchestration.source_action_requested",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=source.urn,
            details={"action": "reanalyse", "task": str(task.urn)},
        )
    return task


def _attachment_urns(source: Source) -> list[str]:
    return [str(URN("jeeves", "upload", str(a["upload_id"]))) for a in attachments(source)]


def remove(source: Source, *, by_user) -> list[str]:
    """Take the source, and a mail's attachments, out of Jeeves' index. The original (mail in
    Outlook, Outline document, stored file) is not touched. Returns the removed URNs."""
    if source.kind not in REMOVABLE or source.status == Source.Status.REMOVED:
        raise SourceError("This source cannot be removed here.", reason="not_offered")
    urns = [source.urn] + [
        u for u in _attachment_urns(source) if Source.objects.filter(urn=u).exists()
    ]
    with transaction.atomic():
        for urn in urns:
            context.remove_from_index(urn)
        service.dismiss_suggestions(source.urn, by_user=by_user)
        audit.record(
            action="context.source_removed",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=source.urn,
            details={"kind": source.kind, "removed": len(urns)},
        )
    return urns


def restore(source: Source, *, by_user) -> None:
    """Index a removed source again: a mail is fetched again from Outlook (without a new
    butler run: its event exists), an upload is read again, an Outline document comes back with
    the next full sync."""
    if source.status != Source.Status.REMOVED:
        raise SourceError("The source is not removed.", reason="not_removed")
    mail, upload = mail_of(source), upload_of(source)
    attachment_urns = _attachment_urns(source)
    with transaction.atomic():
        context.restore(source.urn)
        for urn in attachment_urns:
            context.restore(urn)
        if mail is not None:
            MailMessage.objects.filter(pk=mail.pk).update(status=MailMessage.Status.NEW)
            mail_intake._queue_ingest(mail.pk)
        uploads = [upload] if upload is not None else []
        uploads += list(Upload.objects.filter(pk__in=[a["upload_id"] for a in attachments(source)]))
        for item in uploads:
            service.index_upload(item)
        audit.record(
            action="context.source_restored",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=source.urn,
            details={"kind": source.kind},
        )


def keep(source: Source, *, by_user) -> None:
    """Bring a hidden mail back into the context for good (ADR 0072): code never hides it
    again; the next reindex embeds it."""
    if source.status != Source.Status.EXCLUDED:
        raise SourceError("The source is not hidden.", reason="not_excluded")
    noise.keep(source.urn, by_user=by_user)


FACT_MAX = 300


def labels_of(source: Source, mail: MailMessage | None = None) -> list[str]:
    """The labels work on the source runs under: the person's (ADR 0099), else a mail's
    mailbox labels, else the source's own."""
    if source.contexts_set_at is not None:
        return list(source.contexts or [])
    mail = mail if mail is not None else mail_of(source)
    if mail is not None:
        return list(mail.mailbox.contexts or [])
    return list(source.contexts or [])


def known_labels(source: Source) -> list[str]:
    """Labels to pick from: those in the index and those of the mailboxes."""
    labels = set(context.facets()["contexts"]) | set(source.contexts or [])
    for value in Mailbox.objects.values_list("contexts", flat=True):
        labels.update(v for v in value or [] if isinstance(v, str))
    return sorted(labels)


def set_document_date(source: Source, day, *, by_user) -> None:
    """The person sets the date an uploaded document carries, or clears it (``None``: the
    upload day counts again). No later reading replaces it (ADR 0147)."""
    if source.status == Source.Status.REMOVED:
        raise SourceError("The source is removed.", reason="removed")
    if upload_of(source) is None:
        raise SourceError("Only a file has a document date.", reason="not_offered")
    with transaction.atomic():
        if not context.set_document_date(source.urn, day, by=Source.DateBy.PERSON):
            raise SourceError("The source is removed.", reason="removed")
        audit.record(
            action="context.document_date_set",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=source.urn,
            contexts=list(source.contexts or []),
            details={"cleared": day is None},
        )


LABEL_CHOICE = "[deine Wahl]"


def label_fact(source: Source) -> str:
    """A sentence for the memory, built by code; the person edits it before keeping it.
    ``LABEL_CHOICE`` stands for the labels the person saves.

    Labels on a source are set by code (a mail takes its mailbox's), so the fact does not
    relabel the next mail: it tells skills (butler, letter, recommendation) how such mail is
    meant."""
    mail = mail_of(source)
    if mail is not None:
        what = f"Mails von {mail.sender} an {mail.mailbox.address} wie „{source.title}“"
        return f"{what} gehören zum Kontext {LABEL_CHOICE}."[:FACT_MAX]
    return f"„{source.title or source.urn}“ gehört zum Kontext {LABEL_CHOICE}."[:FACT_MAX]


@dataclass(frozen=True)
class Relabelled:
    source: Source
    before: list[str]
    fact: object | None


def set_contexts(source: Source, labels, *, by_user, remember: str = "") -> Relabelled:
    """The person sets the source's context labels (ADR 0099). Only Jeeves' index changes:
    the mail, the Outlook categories and earlier runs stay as they are. ``remember`` is kept
    as a confirmed fact, labelled with the labels before and after so it reaches runs under
    either."""
    if source.status == Source.Status.REMOVED:
        raise SourceError("The source is removed.", reason="removed")
    with transaction.atomic():
        result = context.set_contexts(source.urn, labels)
        if result is None:
            raise SourceError("The source is removed.", reason="removed")
        updated, before = result
        fact = None
        chosen = ", ".join(f"„{c}“" for c in updated.contexts) or "„ohne Etikett“"
        remember = " ".join((remember or "").split()).replace(LABEL_CHOICE, chosen)[:FACT_MAX]
        if remember:
            fact_labels = context.clean_labels([*before, *updated.contexts])
            fact = memory.add_fact(remember, by_user=by_user, contexts=fact_labels)
        audit.record(
            action="context.source_labels_set",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=source.urn,
            contexts=updated.contexts,
            details={
                "before": before,
                "after": list(updated.contexts),
                "fact": str(fact.urn) if fact else "",
            },
        )
    return Relabelled(updated, before, fact)
