"""The house: what Home Assistant knows, read only (ADR 0100).

Home Assistant is reached through its MCP server (the app ``ha-mcp``) as the connection
``homeassistant``, with three tools a person classifies as *read*: ``ha_search``,
``ha_get_state`` and ``ha_get_history``. Jeeves never switches, sets or deletes anything in the
house; no write tool of that server is ever classified, and the server's own read-only URL
(``…/readonly/catalog/full``) keeps write tools out of the catalogue altogether.

Two things are built from it, both by code, no model:

- **House notices** (``collect_problems``, ``collect_updates``; watches ``house`` and
  ``house-updates`` in ``jeeves.orchestration.notices``): a binary sensor of a problem class
  (``problem``, ``safety``, ``smoke``, ``gas``, ``carbon_monoxide``, ``moisture``, ``heat``)
  that is on for a while, and a Home Assistant backup that failed or is too old, count towards
  "Braucht dich", reach the briefing and are pushed as their own kind. Available updates are a
  board watch: briefing and house page only. Only a security update or one offered for more
  than two weeks joins the problems under "Braucht dich" (ADR 0107).
- **The monthly energy report** (``run_energy``, schedule ``jeeves:energy``): energy drawn from
  and fed into the grid in the last month from the recorder's monthly statistics, priced with
  the current values of two price helpers, stored as ``EnergyReport`` and kept in the context
  under the label ``privat``. Built once per month; a failed read is tried again next hour, and
  a month missing between the oldest report and the last one is filled in (ADR 0107).

Which entities count is configuration of the connection (``config``), never a model's choice.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import formats, timezone

from jeeves.audit import service as audit
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.context import service as context_service
from jeeves.core.principal import principal

from .models import EnergyReport, Notice
from .notices import NoticeData

logger = logging.getLogger(__name__)

CONNECTION = "homeassistant"
SEARCH, STATE, HISTORY = "ha_search", "ha_get_state", "ha_get_history"
PROBLEM_SOURCE, UPDATES_SOURCE = "house", "house-updates"

PROBLEM_CLASSES = {
    "problem": "Störung gemeldet",
    "safety": "Unsicher",
    "smoke": "Rauch erkannt",
    "gas": "Gas erkannt",
    "carbon_monoxide": "Kohlenmonoxid erkannt",
    "moisture": "Feuchtigkeit erkannt",
    "heat": "Hitze erkannt",
}
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]{1,200}$")
DEFAULT_MIN_MINUTES = 10
DEFAULT_BACKUP_MAX_HOURS = 48
DEFAULT_UPDATE_MAX_DAYS = 14
# Words in an update's title or release summary that mark it as a security fix. Home Assistant
# has no flag for that; code reads the vendor's own words, no model.
SECURITY_RE = re.compile(r"security|sicherheit|vulnerab|\bcve-\d", re.IGNORECASE)
SEARCH_LIMIT = 200
STATE_BATCH = 100
ENERGY_UNITS = {"wh": Decimal("0.001"), "kwh": Decimal(1), "mwh": Decimal(1000)}
CONTEXT_LABEL = "privat"


# --- connection and calls -----------------------------------------------------------------


def connection() -> Connection | None:
    return Connection.objects.filter(slug=CONNECTION, enabled=True).first()


def _config(conn: Connection) -> dict:
    return conn.config if isinstance(conn.config, dict) else {}


def _entity(value) -> str:
    return value if isinstance(value, str) and ENTITY_RE.match(value) else ""


def _int(value, default: int) -> int:
    return (
        value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default
    )


def ignored(conn: Connection) -> set[str]:
    values = _config(conn).get("ignore")
    return {v for v in values if _entity(v)} if isinstance(values, list) else set()


def _read_ready(conn: Connection, *names: str) -> bool:
    for name in names:
        tool = Tool.objects.filter(connection=conn, name=name).first()
        if tool is None or not tool.is_callable or tool.classification != Tool.Classification.READ:
            return False
    return True


def payload(result: ToolResult) -> dict:
    """The answer as one object: structured content first, else the first JSON text block.
    ``ha-mcp`` wraps some answers in ``data``; that layer is unwrapped."""
    value = result.structured if isinstance(result.structured, dict) else None
    if value is None:
        for text in result.texts:
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                value = parsed
                break
    value = value or {}
    if isinstance(value.get("result"), dict) and len(value) == 1:
        value = value["result"]
    if isinstance(value.get("data"), dict):
        value = {**value["data"], **{k: v for k, v in value.items() if k != "data"}}
    return value


def _call(conn: Connection, tool: str, arguments: dict, user) -> dict | None:
    """One read call. ``None`` when it failed: the caller then changes nothing."""
    try:
        result = call_tool(conn, tool, arguments, on_behalf_of=user)
    except (McpError, ToolRefused) as exc:
        logger.warning("Home Assistant %s failed: %s", tool, type(exc).__name__)
        return None
    if result.is_error:
        return None
    data = payload(result)
    if data.get("success") is False:
        return None
    return data


def search(conn: Connection, user, *, domain: str, state: str) -> tuple[list[dict], bool] | None:
    """Entities of one domain in one state: ``(entities, complete)``."""
    data = _call(
        conn,
        SEARCH,
        {
            "domain_filter": domain,
            "state_filter": state,
            "limit": SEARCH_LIMIT,
            "result_fields": ["entity_id", "friendly_name", "state"],
        },
        user,
    )
    if data is None or not isinstance(data.get("entities"), list):
        return None
    entities = [e for e in data["entities"] if isinstance(e, dict) and _entity(e.get("entity_id"))]
    complete = not (data.get("has_more") or data.get("entity_has_more") or data.get("partial"))
    return entities, complete


def states(conn: Connection, user, entity_ids: list[str]) -> dict[str, dict] | None:
    """Current state and attributes per entity id. Unknown ids are simply missing."""
    found: dict[str, dict] = {}
    ids = sorted({e for e in entity_ids if _entity(e)})
    for start in range(0, len(ids), STATE_BATCH):
        batch = ids[start : start + STATE_BATCH]
        data = _call(
            conn,
            STATE,
            {"entity_id": batch, "fields": ["entity_id", "state", "attributes", "last_changed"]},
            user,
        )
        if data is None:
            return None
        records = data.get("states")
        if isinstance(records, dict):
            found.update({k: v for k, v in records.items() if isinstance(v, dict)})
        elif data.get("entity_id") in batch:  # a single record comes unwrapped
            found[data["entity_id"]] = data
    return found


def _time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if timezone.is_aware(moment) else None


def _name(record: dict, fallback: str) -> str:
    attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    name = attributes.get("friendly_name") or fallback
    return " ".join(str(name).split())[:300]


def _link(conn: Connection, entity_id: str) -> str:
    base = _config(conn).get("ha_url")
    if not isinstance(base, str) or not re.match(r"^https?://[^\s/]+", base) or len(base) > 200:
        return ""
    return f"{base.rstrip('/')}/history?entity_id={entity_id}"


# --- notices ------------------------------------------------------------------------------


def _open_keys(source: str) -> set[str]:
    return set(
        Notice.objects.filter(source=source, resolved_at__isnull=True).values_list("key", flat=True)
    )


def _backup(conn: Connection, record: dict | None, now: datetime) -> NoticeData | None:
    """A failed backup, or none for longer than ``backup_max_hours``."""
    if not record:
        return None
    attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    event = attributes.get("event_type")
    when = _time(record.get("state"))
    entity_id = record.get("entity_id", "")
    url = _link(conn, entity_id) if entity_id else ""
    if event == "failed":
        reason = " ".join(str(attributes.get("failed_reason") or "").split())[:80]
        return NoticeData(
            key="backup:failed",
            title="Home Assistant: Datensicherung fehlgeschlagen",
            reason=reason or "Fehlgeschlagen",
            detail=f"Zuletzt {timezone.localtime(when):%d.%m. %H:%M}" if when else "",
            url=url,
            data={"entity_id": entity_id},
        )
    max_hours = _int(_config(conn).get("backup_max_hours"), DEFAULT_BACKUP_MAX_HOURS)
    if when is None or now - when > timedelta(hours=max_hours):
        return NoticeData(
            key="backup:stale",
            title="Home Assistant: keine aktuelle Datensicherung",
            reason="Veraltet",
            detail=(
                f"Letzte vom {timezone.localtime(when):%d.%m.%Y %H:%M}"
                if when
                else "Keine Sicherung bekannt"
            ),
            url=url,
            data={"entity_id": entity_id},
        )
    return None


def collect_problems(conn: Connection, user) -> tuple[list[NoticeData], bool] | None:
    """What is wrong in the house now (watch ``house``). ``None`` when a read failed.

    A problem sensor must be on for ``problem_min_minutes`` (default 10) before it becomes a
    notice, so a short spike does not wake anyone; a notice that is already open stays while
    the sensor is on, even if a restart of Home Assistant reset its time."""
    config = _config(conn)
    listed = search(conn, user, domain="binary_sensor", state="on")
    if listed is None:
        return None
    entities, complete = listed
    skip = ignored(conn)
    candidates = [e["entity_id"] for e in entities if e["entity_id"] not in skip]
    backup_entity = _entity(config.get("backup_entity"))
    wanted = candidates + ([backup_entity] if backup_entity else [])
    records = states(conn, user, wanted) if wanted else {}
    if records is None:
        return None
    now = timezone.now()
    min_age = timedelta(minutes=_int(config.get("problem_min_minutes"), DEFAULT_MIN_MINUTES))
    already = _open_keys(PROBLEM_SOURCE)
    found = []
    for entity_id in candidates:
        record = records.get(entity_id)
        if not record or record.get("state") != "on":
            continue
        attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
        reason = PROBLEM_CLASSES.get(attributes.get("device_class"))
        if reason is None:
            continue
        key = f"entity:{entity_id}"[:200]
        since = _time(record.get("last_changed"))
        if key not in already and since is not None and now - since < min_age:
            continue
        found.append(
            NoticeData(
                key=key,
                title=_name(record, entity_id),
                reason=reason,
                detail=(
                    f"{entity_id} · seit {timezone.localtime(since):%d.%m. %H:%M}"
                    if since
                    else entity_id
                ),
                url=_link(conn, entity_id),
                data={"entity_id": entity_id, "device_class": attributes.get("device_class")},
            )
        )
    if backup_entity:
        notice = _backup(conn, records.get(backup_entity), now)
        if notice:
            found.append(notice)
    found += waiting_updates(conn, user, now)
    return found, complete


def waiting_updates(conn: Connection, user, now: datetime) -> list[NoticeData]:
    """Updates that need the person after all (ADR 0107): a security fix, or one that has been
    offered for longer than ``update_max_days`` (default 14). Read from the open notices of the
    board watch ``house-updates``, no further call; it resolves here once the update is gone
    from there. Any other update stays on the board and in the briefing."""
    max_days = _int(_config(conn).get("update_max_days"), DEFAULT_UPDATE_MAX_DAYS)
    found = []
    for notice in updates(user).order_by("first_seen_at", "pk"):
        security = bool((notice.data or {}).get("security"))
        days = (now - notice.first_seen_at).days
        if not security and days < max_days:
            continue
        found.append(
            NoticeData(
                key=notice.key,
                title=notice.title,
                reason="Sicherheitsupdate" if security else f"Update wartet seit {days} Tagen",
                detail=notice.detail,
                url=notice.url,
                data={**(notice.data or {}), "kind": "update"},
            )
        )
    return found


def collect_updates(conn: Connection, user) -> tuple[list[NoticeData], bool] | None:
    """Updates Home Assistant offers (watch ``house-updates``, a board watch)."""
    listed = search(conn, user, domain="update", state="on")
    if listed is None:
        return None
    entities, complete = listed
    skip = ignored(conn)
    ids = [e["entity_id"] for e in entities if e["entity_id"] not in skip]
    records = states(conn, user, ids) if ids else {}
    if records is None:
        return None
    found = []
    for entity in entities:
        entity_id = entity["entity_id"]
        if entity_id in skip:
            continue
        record = records.get(entity_id) or entity
        attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
        installed = str(attributes.get("installed_version") or "")[:40]
        latest = str(attributes.get("latest_version") or "")[:40]
        security = any(
            SECURITY_RE.search(str(attributes.get(name) or ""))
            for name in ("title", "release_summary")
        )
        found.append(
            NoticeData(
                key=f"update:{entity_id}:{latest}"[:200],
                title=_name(record, str(entity.get("friendly_name") or entity_id)),
                reason="Sicherheitsupdate" if security else "Update verfügbar",
                detail=f"{installed} → {latest}" if installed and latest else "",
                url=_link(conn, entity_id),
                data={
                    "entity_id": entity_id,
                    "installed": installed,
                    "latest": latest,
                    "security": security,
                },
            )
        )
    return found, complete


def problems(user):
    from .notices import open_notices

    return open_notices(user).filter(source=PROBLEM_SOURCE)


def updates(user):
    return Notice.objects.filter(on_behalf_of=user, source=UPDATES_SOURCE, resolved_at__isnull=True)


# --- energy report ------------------------------------------------------------------------


@dataclass(frozen=True)
class EnergySetup:
    import_entity: str
    export_entity: str
    price_import: str
    price_export: str


def energy_setup(conn: Connection | None) -> EnergySetup | None:
    """The energy entities from ``config.energy``; ``None`` while the import meter is unset."""
    if conn is None:
        return None
    energy = _config(conn).get("energy")
    if not isinstance(energy, dict) or not _entity(energy.get("import")):
        return None
    return EnergySetup(
        import_entity=_entity(energy.get("import")),
        export_entity=_entity(energy.get("export")),
        price_import=_entity(energy.get("price_import")),
        price_export=_entity(energy.get("price_export")),
    )


def month_start(day: date) -> date:
    return day.replace(day=1)


def add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _row_month(row: dict) -> date | None:
    start = row.get("start")
    if isinstance(start, (int, float)) and not isinstance(start, bool):
        moment = datetime.fromtimestamp(start / 1000, tz=UTC)
    else:
        moment = _time(start)
    return timezone.localdate(moment) if moment else None


def monthly_changes(data: dict, entity_id: str) -> dict[date, Decimal] | None:
    """kWh per month of one meter from an ``ha_get_history`` statistics answer."""
    for entity in data.get("entities") or []:
        if not isinstance(entity, dict) or entity.get("entity_id") != entity_id:
            continue
        unit = str(entity.get("unit_of_measurement") or "kWh").lower()
        factor = ENERGY_UNITS.get(unit)
        if factor is None:
            return None
        months = {}
        for row in entity.get("statistics") or []:
            if not isinstance(row, dict):
                continue
            month, change = _row_month(row), _decimal(row.get("change"))
            if month and month.day == 1 and change is not None:
                months[month] = change * factor
        return months
    return {}


def _price(record: dict | None) -> Decimal | None:
    """€/kWh from a price helper; a value in ct/kWh is converted."""
    if not record:
        return None
    value = _decimal(record.get("state"))
    if value is None:
        return None
    attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    if "ct" in str(attributes.get("unit_of_measurement") or "").lower():
        value = value / 100
    return value


def _round(value: Decimal | None, places: str) -> Decimal | None:
    return None if value is None else value.quantize(Decimal(places), rounding=ROUND_HALF_UP)


class EnergyError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def build(month: date, *, user=None, conn: Connection | None = None) -> EnergyReport:
    """Read and store the report of one month (first day). Replaces an existing one."""
    user = user or principal()
    conn = conn or connection()
    setup = energy_setup(conn)
    if setup is None:
        raise EnergyError("not_configured")
    if not _read_ready(conn, HISTORY, STATE):
        raise EnergyError("tools_not_read")
    month = month_start(month)
    if month >= month_start(timezone.localdate()):
        raise EnergyError("month_not_over")
    meters = [e for e in (setup.import_entity, setup.export_entity) if e]
    start = add_months(month, -12)
    data = _call(
        conn,
        HISTORY,
        {
            "source": "statistics",
            "entity_ids": meters,
            "start_time": f"{start.isoformat()}T00:00:00",
            "end_time": f"{add_months(month, 1).isoformat()}T00:00:00",
            "period": "month",
            "statistic_types": ["change"],
            "limit": 20,
        },
        user,
    )
    if data is None:
        raise EnergyError("read_failed")
    drawn = monthly_changes(data, setup.import_entity)
    fed = monthly_changes(data, setup.export_entity) if setup.export_entity else {}
    if drawn is None or fed is None:
        raise EnergyError("unit")
    if month not in drawn:
        raise EnergyError("no_statistics")
    prices = [e for e in (setup.price_import, setup.price_export) if e]
    records = states(conn, user, prices) if prices else {}
    if records is None:
        raise EnergyError("read_failed")
    price_import = _price(records.get(setup.price_import))
    price_export = _price(records.get(setup.price_export))
    import_kwh = drawn[month]
    export_kwh = fed.get(month, Decimal(0)) if setup.export_entity else None
    cost = import_kwh * price_import if price_import is not None else None
    credit = (
        export_kwh * price_export if price_export is not None and export_kwh is not None else None
    )

    def kwh(value):
        return str(_round(value, "0.001")) if value is not None else None

    previous, last_year = add_months(month, -1), add_months(month, -12)
    details = {
        "entities": {
            "import": setup.import_entity,
            "export": setup.export_entity,
            "price_import": setup.price_import,
            "price_export": setup.price_export,
        },
        "previous_month": {"import": kwh(drawn.get(previous)), "export": kwh(fed.get(previous))},
        "last_year": {"import": kwh(drawn.get(last_year)), "export": kwh(fed.get(last_year))},
    }
    with transaction.atomic():
        report, _created = EnergyReport.objects.update_or_create(
            on_behalf_of=user,
            month=month,
            defaults={
                "import_kwh": _round(import_kwh, "0.001"),
                "export_kwh": _round(export_kwh, "0.001"),
                "price_import": _round(price_import, "0.0001"),
                "price_export": _round(price_export, "0.0001"),
                "cost": _round(cost, "0.01"),
                "credit": _round(credit, "0.01"),
                "data": details,
                "created_at": timezone.now(),
            },
        )
    context_service.index_text(
        str(report.urn),
        kind="energy",
        title=report.title,
        text=report_text(report),
        contexts=[CONTEXT_LABEL],
        metadata={"month": month.isoformat()},
        embed=False,
    )
    audit.record(
        action="orchestration.energy_report_built",
        on_behalf_of=user,
        object_urn=report.urn,
        details={"month": month.isoformat()},
    )
    return report


def _num(value, places: int) -> str:
    if value is None:
        return "–"
    return formats.number_format(value, decimal_pos=places, use_l10n=True, force_grouping=True)


def report_text(report: EnergyReport) -> str:
    """The report as plain text for the context (searchable as "Strom November")."""
    lines = [report.title, ""]
    lines.append(f"Netzbezug: {_num(report.import_kwh, 1)} kWh")
    if report.export_kwh is not None:
        lines.append(f"Einspeisung: {_num(report.export_kwh, 1)} kWh")
    if report.cost is not None:
        lines.append(
            f"Kosten Bezug: {_num(report.cost, 2)} € (zu {_num(report.price_import, 4)} €/kWh)"
        )
    if report.credit is not None:
        lines.append(
            f"Einspeisevergütung: {_num(report.credit, 2)} € "
            f"(zu {_num(report.price_export, 4)} €/kWh)"
        )
    if report.balance is not None:
        lines.append(f"Saldo: {_num(report.balance, 2)} €")
    for label, key in (("Vormonat", "previous_month"), ("Vorjahresmonat", "last_year")):
        other = (report.data or {}).get(key) or {}
        if other.get("import") is not None:
            line = f"{label}: Bezug {_num(Decimal(other['import']), 1)} kWh"
            if other.get("export") is not None:
                line += f", Einspeisung {_num(Decimal(other['export']), 1)} kWh"
            lines.append(line)
    lines += [
        "",
        "Werte aus den Monatsstatistiken von Home Assistant; Preise sind die Werte der "
        "Preis-Helfer beim Erstellen, ohne Grundgebühr.",
    ]
    return "\n".join(lines) + "\n"


def due_month(now: datetime | None = None) -> date | None:
    """The month a report is due for: the last one, once its statistics are complete (from
    1 a.m. on the first; Home Assistant compiles each hour shortly after it ends)."""
    local = timezone.localtime(now)
    if local.day == 1 and local.hour < 1:
        return None
    return add_months(month_start(local.date()), -1)


BACKFILL_MONTHS = 12


def missing_months(user, due: date) -> list[date]:
    """Months a report is missing for, newest first: the due month and every gap between it and
    the oldest stored report (at most ``BACKFILL_MONTHS`` back). Months before the first report
    are never chased: Home Assistant may have no statistics for them."""
    stored = set(EnergyReport.objects.filter(on_behalf_of=user).values_list("month", flat=True))
    oldest = max(min(stored, default=due), add_months(due, -BACKFILL_MONTHS + 1))
    months, month = [], due
    while month >= oldest:
        if month not in stored:
            months.append(month)
        month = add_months(month, -1)
    return months


def run_energy() -> list[EnergyReport]:
    """Schedule ``jeeves:energy`` (hourly): build last month's report if it is missing, and any
    month missing between it and the oldest report (e.g. a month whose run failed or that was
    skipped while reports were built by hand). A failed read stops the run; the next hour tries
    again. A month without statistics is skipped this hour."""
    conn = connection()
    if energy_setup(conn) is None:
        return []
    user = principal()
    due = due_month()
    if due is None:
        return []
    built = []
    for month in missing_months(user, due):
        try:
            built.append(build(month, user=user, conn=conn))
        except EnergyError as exc:
            logger.warning("Energy report %s not built: %s", month, exc.reason)
            if exc.reason != "no_statistics":
                break
        except IntegrityError:  # built by a parallel run
            pass
    return built


def latest_report(user, *, within_days: int | None = None) -> EnergyReport | None:
    reports = EnergyReport.objects.filter(on_behalf_of=user)
    if within_days is not None:
        reports = reports.filter(created_at__gte=timezone.now() - timedelta(days=within_days))
    return reports.order_by("-month").first()


def overview(user) -> dict:
    """What the house page and the briefing show. Read only, no call to Home Assistant."""
    conn = Connection.objects.filter(slug=CONNECTION).first()
    return {
        "configured": conn is not None and conn.enabled,
        "energy_configured": energy_setup(conn) is not None if conn else False,
        "backup_configured": bool(conn and _entity(_config(conn).get("backup_entity"))),
        "problems": list(problems(user).order_by("-first_seen_at")),
        "updates": list(updates(user).order_by("title")),
        "reports": list(EnergyReport.objects.filter(on_behalf_of=user).order_by("-month")[:24]),
    }
