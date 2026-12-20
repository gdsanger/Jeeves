"""Office documents in the brand of a context (ADR 0089, ADR 0090).

Only here: which brand applies (code from the context labels, or the person), brands being
saved, the one-off reading of a brand from KiGis and the Word files: a research report, a
matter's summary, a letter draft, an uploaded TXT/Markdown/HTML file and a source's text as the
skill ``structure-document`` structured it. Only that last one had a model; it delivered
structure, which is stored as its run's result, and code renders the file from it on each click.
"""

from __future__ import annotations

import json
import logging

from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from jeeves.audit import service as audit
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.documents import html as document_html
from jeeves.documents import markdown as document_markdown
from jeeves.documents import word
from jeeves.documents.model import DocumentInvalid
from jeeves.documents.models import Brand
from jeeves.storage import service as storage

from . import matter_writing, sources, web_research
from . import matters as matter_service
from .models import WebResearch
from .service import OfferError

logger = logging.getLogger(__name__)

NEUTRAL = "neutral"
LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_MAX_PIXELS = 6000
KIGIS_CONNECTION = "kigis"
KIGIS_CI_TOOL = "mandant_ci_abrufen"
BRAND_FIELDS = (
    "label",
    "name",
    "primary_color",
    "secondary_color",
    "accent_color",
    "text_color",
    "light_color",
    "heading_font",
    "body_font",
    "sender",
    "footer",
    "signature",
)

SAMPLE = """# Probedokument

So sehen Berichte in diesem Erscheinungsbild aus. **Fett**, *kursiv*, `Code` und ein
[Link](https://example.org) stehen im Fließtext.

## Abschnitt

Ein Absatz mit etwas mehr Text, damit Zeilenabstand und Schrift zu sehen sind. Die Farben,
Schriften, das Logo und die Fußzeile kommen aus dem Erscheinungsbild, nicht vom Inhalt.

1. Erster Punkt
2. Zweiter Punkt
   - Unterpunkt
3. Dritter Punkt

| Position | Menge | Betrag |
|---|---|---|
| Beratung | 2 | 240,00 € |
| Umsetzung | 6 | 720,00 € |
| Summe | | 960,00 € |

> Ein hervorgehobener Hinweis oder ein Zitat.

### Unterabschnitt

- Aufzählung A
- Aufzählung B
"""


def brands() -> list[Brand]:
    return list(Brand.objects.all())


def _labels(labels) -> list[str]:
    return [str(label).strip().lower() for label in labels or [] if str(label).strip()]


def suggested(labels) -> str:
    """The brand code picks for these context labels: the one brand among them, else ``""``
    (none or several fit, so the person chooses)."""
    wanted = set(_labels(labels))
    found = [b.label for b in Brand.objects.filter(label__in=wanted)]
    return found[0] if len(found) == 1 else ""


def resolve(choice: str) -> Brand:
    """The brand the person picked (or confirmed); ``neutral`` is the built-in look."""
    choice = (choice or "").strip().lower()
    if not choice:
        raise OfferError("Bitte ein Erscheinungsbild wählen.", reason="pick_brand")
    if choice == NEUTRAL:
        return Brand.neutral()
    brand = Brand.objects.filter(label=choice).first()
    if brand is None:
        raise OfferError("Dieses Erscheinungsbild gibt es nicht.", reason="unknown_brand")
    return brand


# Saving -----------------------------------------------------------------------------------


def check_logo(uploaded) -> None:
    """A logo is a PNG or JPEG of sensible size; SVG cannot go into a Word file."""
    from PIL import Image, UnidentifiedImageError

    if uploaded.size > LOGO_MAX_BYTES:
        raise OfferError("Das Logo ist größer als 2 MB.", reason="logo_too_large")
    try:
        uploaded.seek(0)
        with Image.open(uploaded) as image:
            kind, size = image.format, image.size
    except (UnidentifiedImageError, OSError, ValueError):
        raise OfferError("Das Logo ist kein lesbares Bild.", reason="logo_unreadable") from None
    finally:
        uploaded.seek(0)
    if kind not in word.LOGO_TYPES:
        raise OfferError("Das Logo muss PNG oder JPEG sein.", reason="logo_type")
    if max(size) > LOGO_MAX_PIXELS:
        raise OfferError("Das Logo ist zu groß (Pixel).", reason="logo_too_large")


def save_brand(
    *, brand: Brand | None, fields: dict, by_user, logo=None, remove_logo: bool = False
) -> Brand:
    """Create or change a brand. Fields come from the validated form."""
    if logo is not None:
        check_logo(logo)
    created = brand is None
    brand = brand or Brand()
    for name in BRAND_FIELDS:
        if name in fields:
            setattr(brand, name, fields[name])
    brand.label = brand.label.strip().lower()
    if brand.label == NEUTRAL:
        raise OfferError("„neutral“ ist das eingebaute Erscheinungsbild.", reason="reserved")
    with transaction.atomic():
        if logo is not None:
            upload, _ = storage.store(logo, uploaded_by=by_user)
            brand.logo = upload
        elif remove_logo:
            brand.logo = None
        brand.full_clean()
        brand.save()
    audit.record(
        action="documents.brand_created" if created else "documents.brand_changed",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=f"jeeves:brand:{brand.pk}",
        details={"label": brand.label, "logo": bool(brand.logo_id)},
    )
    return brand


# KiGis ---------------------------------------------------------------------------------------


def _hex6(value) -> str:
    value = str(value or "").strip()
    if len(value) == 4 and value.startswith("#"):
        value = "#" + "".join(c * 2 for c in value[1:])
    return value.upper() if len(value) == 7 and value.startswith("#") else ""


def _answer(result) -> dict:
    if isinstance(result.structured, dict):
        inner = result.structured.get("result")
        return inner if isinstance(inner, dict) else result.structured
    for text in result.texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _join(*parts, sep=" · ") -> str:
    return sep.join(str(p).strip() for p in parts if p and str(p).strip())


def values_from_kigis_ci(ci: dict) -> dict:
    """Form values from KiGis' tenant CI (``mandant_ci_abrufen``); empty fields stay out."""
    address = [line.strip() for line in str(ci.get("anschrift") or "").splitlines() if line.strip()]
    address = [line for line in address if line.lower() != "deutschland"]
    name = str(ci.get("firmenname") or "").strip()
    values = {
        "name": name[:100],
        "primary_color": _hex6(ci.get("primaerfarbe")),
        "secondary_color": _hex6(ci.get("sekundaerfarbe")),
        "accent_color": _hex6(ci.get("akzentfarbe")),
        "text_color": _hex6(ci.get("textfarbe")),
        "heading_font": str(ci.get("schrift_ueberschrift") or "").strip()[:60],
        "body_font": str(ci.get("schrift_text") or "").strip()[:60],
        "sender": "\n".join(
            [name, *address]
            + [
                _join(
                    f"Tel. {ci['telefon']}" if ci.get("telefon") else "",
                    ci.get("email"),
                    ci.get("web"),
                )
            ]
        ).strip(),
    }
    footer = str(ci.get("fusszeile") or "").strip()
    if not footer:
        register = _join(ci.get("handelsregister"), ci.get("registergericht"), sep=", ")
        lines = [
            _join(
                name,
                f"Inhaber: {ci['inhaber_geschaeftsfuehrer']}"
                if ci.get("inhaber_geschaeftsfuehrer")
                else "",
                ", ".join(address),
            ),
            _join(
                f"Tel. {ci['telefon']}" if ci.get("telefon") else "", ci.get("email"), ci.get("web")
            ),
            _join(
                register,
                f"USt-IdNr. {ci['ust_id']}" if ci.get("ust_id") else "",
                f"St.-Nr. {ci['steuernummer']}" if ci.get("steuernummer") else "",
            ),
            _join(
                ci.get("bank"),
                f"IBAN {ci['iban']}" if ci.get("iban") else "",
                f"BIC {ci['bic']}" if ci.get("bic") else "",
            ),
        ]
        footer = "\n".join(line for line in lines if line)
    values["footer"] = footer[:600]
    values["sender"] = values["sender"][:600]
    return {key: value for key, value in values.items() if value}


def kigis_values(*, by_user) -> dict:
    """Read the active tenant's CI from KiGis once, on the person's click (read tool).

    The result only fills the form; nothing is saved until the person saves. The logo is not
    taken over (KiGis offers it as a link; Jeeves fetches nothing from links), it is uploaded.
    """
    connection = Connection.objects.filter(slug=KIGIS_CONNECTION, enabled=True).first()
    if connection is None:
        raise OfferError("Die KiGis-Verbindung ist nicht aktiv.", reason="no_connection")
    tool = Tool.objects.filter(connection=connection, name=KIGIS_CI_TOOL).first()
    if not (tool and tool.is_callable and tool.classification == Tool.Classification.READ):
        raise OfferError(
            f"Das KiGis-Werkzeug {KIGIS_CI_TOOL} ist nicht als lesend eingestuft.",
            reason="tool_not_classified",
        )
    try:
        result = call_tool(connection, KIGIS_CI_TOOL, {}, on_behalf_of=by_user)
    except (McpError, ToolRefused) as exc:
        logger.warning("KiGis %s failed: %s", KIGIS_CI_TOOL, type(exc).__name__)
        raise OfferError("KiGis hat nicht geantwortet.", reason="kigis_failed") from None
    answer = _answer(result) if not result.is_error else {}
    ci = answer.get("ci") if isinstance(answer.get("ci"), dict) else answer
    values = values_from_kigis_ci(ci if isinstance(ci, dict) else {})
    if not values:
        raise OfferError("KiGis hat kein CI-Profil geliefert.", reason="kigis_empty")
    return values


# Documents -----------------------------------------------------------------------------------


def _today() -> str:
    return timezone.localdate().strftime("%d.%m.%Y")


def _filename(title: str) -> str:
    return f"{slugify(title)[:60] or 'dokument'}.docx"


def _render(markdown: str, *, title: str, subtitle: str, date: str, brand: Brand):
    document = document_markdown.document(markdown, title=title, subtitle=subtitle, date=date)
    return _filename(title), word.render(document, brand)


def research_word(research: WebResearch, brand: Brand) -> tuple[str, bytes]:
    if research.status != WebResearch.Status.READY:
        raise OfferError("Die Recherche hat noch keinen Bericht.", reason="not_ready")
    stamp = timezone.localtime(research.finished_at or research.created_at)
    return _render(
        web_research.markdown(research),
        title=research.display_title,
        subtitle="Web-Recherche",
        date=stamp.strftime("%d.%m.%Y"),
        brand=brand,
    )


def matter_word(matter, brand: Brand) -> tuple[str, bytes]:
    """The matter's current "Stand" (summary and open points) as a Word file."""
    stand = matter_service.latest_summary(matter, matter_service.results(matter))
    if stand is None:
        raise OfferError("Der Vorgang hat noch keine Zusammenfassung.", reason="no_summary")
    parts = [stand["summary"].strip(), ""]
    if stand["open_points"]:
        parts += ["## Offen", ""] + [f"- {p}" for p in stand["open_points"]] + [""]
    at = timezone.localtime(stand["at"]).strftime("%d.%m.%Y %H:%M")
    return _render(
        "\n".join(parts),
        title=matter.title,
        subtitle=f"Stand vom {at}",
        date=_today(),
        brand=brand,
    )


def sample_word(brand: Brand) -> tuple[str, bytes]:
    _, content = _render(
        SAMPLE, title="Probedokument", subtitle=brand.name, date=_today(), brand=brand
    )
    return f"probe-{brand.label or NEUTRAL}.docx", content


# Letters and sources (ADR 0090) ----------------------------------------------------------

MONTHS = (
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
)
UPLOAD_MAX_BYTES = 2 * 1024 * 1024


def long_date(day=None) -> str:
    day = day or timezone.localdate()
    return f"{day.day}. {MONTHS[day.month - 1]} {day.year}"


def _source_error(exc: sources.SourceError) -> OfferError:
    return OfferError(str(exc), reason=exc.reason)


def letter_brand(label: str) -> Brand:
    """The sender of a letter is a context label: its brand, else the neutral look under the
    sender's name."""
    brand = Brand.objects.filter(label=label).first()
    if brand is None:
        brand = Brand.neutral()
        brand.name = sources.SENDERS.get(label, brand.name)
    return brand


def letter_word(source, run_id: int) -> tuple[str, bytes]:
    """A letter draft of this source as a Word letter (DIN 5008) in the sender's brand."""
    try:
        run = sources.letter_run(source, run_id)
    except sources.SourceError as exc:
        raise _source_error(exc) from None
    return _letter(run)


def matter_letter_word(matter, run_id: int) -> tuple[str, bytes]:
    """A letter written on a matter (ADR 0108) as a Word letter, the same way as on a source."""
    try:
        run = matter_writing.letter_run(matter, run_id)
    except matter_writing.WritingError as exc:
        raise OfferError(str(exc), reason=exc.reason) from None
    return _letter(run)


def _letter(run) -> tuple[str, bytes]:
    """A letter draft (``recipient``, ``subject``, ``text``) as Word in its sender's brand."""
    result = run.result
    subject = str(result.get("subject") or "").strip() or "Brief"
    recipient = [
        line.strip() for line in str(result.get("recipient") or "").splitlines() if line.strip()
    ][:10]
    document = document_markdown.assemble(
        document_markdown.plain_blocks(str(result.get("text") or "")),
        title=subject,
        date=long_date(timezone.localtime(run.started_at).date()),
        kind="brief",
    )
    document["recipient"] = [line[:200] for line in recipient]
    brand = letter_brand(str((run.inputs or {}).get("sender") or ""))
    return f"brief-{_filename(subject)}", word.render(document, brand)


def _decode(content: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def upload_word(source, brand: Brand) -> tuple[str, bytes]:
    """An uploaded TXT, Markdown or HTML file as Word, by code and without a model."""
    upload = sources.upload_of(source)
    if upload is None or not sources.word_offers(source)["plain"]:
        raise OfferError("Diese Datei lässt sich nicht direkt umwandeln.", reason="not_offered")
    if upload.size > UPLOAD_MAX_BYTES:
        raise OfferError("Die Datei ist zu groß.", reason="too_large")
    with upload.file.open("rb") as handle:
        text = _decode(handle.read())
    name = upload.original_name.lower()
    title = source.title or upload.original_name.rsplit(".", 1)[0]
    if name.endswith((".html", ".htm")):
        content, html_title = document_html.blocks(text)
        title = html_title or title
    elif name.endswith((".md", ".markdown")):
        content = document_markdown.blocks(text)
    else:
        content = document_markdown.plain_blocks(text)
    return _checked(content, title=title, brand=brand)


def _checked(content: list[dict], *, title: str, subtitle: str = "", brand: Brand):
    try:
        document = document_markdown.assemble(
            content, title=title, subtitle=subtitle, date=_today()
        )
    except DocumentInvalid:
        raise OfferError("Der Text ist zu groß für ein Dokument.", reason="too_large") from None
    return _filename(document["title"]), word.render(document, brand)


def blocks_from_skill(result: dict) -> list[dict]:
    """The structuring skill's blocks as document blocks. Its text is inline Markdown, read by
    code; anything that does not fit is skipped, nothing raises."""
    inline = document_markdown.inline
    out = []
    for block in result.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        kind, text = block.get("type"), str(block.get("text") or "")
        if kind == "heading" and text.strip():
            level = block.get("level") if block.get("level") in (1, 2, 3) else 1
            out.append({"type": "heading", "level": level, "text": inline(text)})
        elif kind in ("paragraph", "quote") and text.strip():
            out.append({"type": kind, "text": inline(text)})
        elif kind == "code" and text.strip():
            out.append({"type": "code", "code": text})
        elif kind == "list":
            items = [
                {"level": 1 if i.get("level") == 1 else 0, "text": inline(str(i.get("text") or ""))}
                for i in block.get("items") or []
                if isinstance(i, dict) and str(i.get("text") or "").strip()
            ]
            if items:
                out.append({"type": "list", "ordered": bool(block.get("ordered")), "items": items})
        elif kind == "table":
            header = [inline(str(c)) for c in block.get("header") or []][:12]
            width = len(header) or max(
                (len(r) for r in block.get("rows") or [] if isinstance(r, list)), default=0
            )
            rows = [
                [inline(str(c)) for c in (r + [""] * width)[:width]]
                for r in block.get("rows") or []
                if isinstance(r, list)
            ]
            if width and (header or rows):
                out.append(
                    {"type": "table", "header": header or [[] for _ in range(width)], "rows": rows}
                )
    return out


def structured_word(source, run_id: int, brand: Brand) -> tuple[str, bytes]:
    """The source's text as the structuring skill structured it, rendered by code."""
    try:
        run = sources.structure_run(source, run_id)
    except sources.SourceError as exc:
        raise _source_error(exc) from None
    result = run.result
    return _checked(
        blocks_from_skill(result),
        title=str(result.get("title") or source.title or "Dokument"),
        subtitle=str(result.get("subtitle") or ""),
        brand=brand,
    )
