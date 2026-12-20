"""People, organizations and projects (ADR 0125)."""

import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.audit.models import AuditEntry
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Mailbox, MailMessage, Tool
from jeeves.context import entities as read
from jeeves.context.models import Entity, EntityIdentifier, EntityRelation
from jeeves.orchestration import commitments, entities, notices
from jeeves.orchestration import search as global_search
from jeeves.orchestration.models import Notice

PARTNER = "fc0fda3f-8660-49f0-a34e-f4d9cae1b34a"


def partner_answer(
    contacts=None, projects=None, name="Müller GmbH", partner=PARTNER, email="info@mueller.example"
):
    return ToolResult(
        is_error=False,
        texts=[
            json.dumps(
                {
                    "partner": {
                        "id": partner,
                        "name": name,
                        "email": email,
                        "rechnungs_email": "",
                    },
                    "kontakte": contacts
                    if contacts is not None
                    else [
                        {
                            "id": "k1",
                            "vorname": "Anna",
                            "nachname": "Maier",
                            "email": "anna@mueller.example",
                            "aktiv": True,
                        },
                        {
                            "id": "k2",
                            "vorname": "Anna",
                            "nachname": "Maier",
                            "email": "a.maier@mueller.example",
                            "aktiv": True,
                        },
                        {"id": "k3", "vorname": "Alt", "nachname": "Weg", "aktiv": False},
                    ],
                    "aktive_projekte": projects
                    if projects is not None
                    else [{"id": "p1", "nummer": "P-1", "name": "Relaunch"}],
                }
            )
        ],
    )


class FakeClient:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


class ToolClient:
    """Answers each tool with its own result."""

    def __init__(self, results):
        self.results, self.calls = results, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.results[name]


def search_answer(*rows):
    entries = [{"id": i, "nummer": n, "name": name} for i, n, name in rows]
    return ToolResult(
        is_error=False,
        texts=[json.dumps({"eintraege": entries})],
    )


class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")

    def kigis(self, classify=True):
        conn = Connection.objects.create(
            name="KiGis", slug="kigis", kind="mcp", config={"url": "https://kigis.example/mcp/"}
        )
        sync_tools(
            conn, [ToolSpec("partner_abrufen"), ToolSpec("partner_suchen")], on_behalf_of=self.user
        )
        if classify:
            for tool in Tool.objects.filter(connection=conn):
                classify_tool(tool, "read", by_user=self.user)
        return conn

    def run_import(self, result=None, context="perculasoft"):
        client = FakeClient(result or partner_answer())
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = entities.import_kigis_partner(PARTNER, context=context, by_user=self.user)
        return outcome, client

    def entity(self, name, kind=Entity.Kind.PERSON, context="perculasoft", emails=()):
        return entities.create(
            by_user=self.user, kind=kind, name=name, context=context, emails=emails
        )


class ImportTests(Base):
    def test_unclassified_tool_is_never_called(self):
        self.kigis(classify=False)
        client = FakeClient(partner_answer())
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            with self.assertRaises(entities.EntityError) as ctx:
                entities.import_kigis_partner(PARTNER, context="perculasoft", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "tool")
        self.assertEqual(client.calls, [])

    def test_import_proposes_organization_contacts_and_projects(self):
        self.kigis()
        result, client = self.run_import()
        self.assertEqual(
            client.calls[0], ("partner_abrufen", {"partner_id": PARTNER, "umfang": "standard"})
        )
        org = result.entity
        self.assertEqual(org.kind, Entity.Kind.ORGANIZATION)
        self.assertEqual(org.state, Entity.State.CANDIDATE)
        self.assertEqual(read.external_ids(org, "kigis:partner"), [PARTNER])
        self.assertEqual(read.emails(org), ["info@mueller.example"])
        # Org, two active contacts (the inactive one is left out), one project.
        self.assertEqual(result.created, 4)
        self.assertEqual(result.relations, 3)
        works = EntityRelation.objects.filter(relation="works_at", target_urn=str(org.urn))
        self.assertEqual(works.count(), 2)
        self.assertTrue(all(r.state == "candidate" and r.origin == "kigis" for r in works))

    def test_two_people_with_the_same_name_stay_distinct(self):
        self.kigis()
        self.run_import()
        annas = Entity.objects.filter(name="Anna Maier")
        self.assertEqual(annas.count(), 2)
        self.assertTrue(all(a.merged_into_id is None for a in annas))
        # Only a suggestion to merge, never a merge.
        same = EntityRelation.objects.filter(relation="same_as")
        self.assertEqual(same.count(), 1)
        self.assertEqual(same.get().state, "candidate")

    def test_repeated_import_creates_no_duplicates(self):
        self.kigis()
        self.run_import()
        counts = (
            Entity.objects.count(),
            EntityRelation.objects.count(),
            EntityIdentifier.objects.count(),
        )
        again, _ = self.run_import(partner_answer(name="Müller GmbH & Co. KG"))
        self.assertEqual(again.created, 0)
        self.assertEqual(again.relations, 0)
        self.assertEqual(again.suggestions, 0)
        self.assertEqual(
            (
                Entity.objects.count(),
                EntityRelation.objects.count(),
                EntityIdentifier.objects.count(),
            ),
            counts,
        )

    def test_dismissed_relation_is_not_brought_back(self):
        self.kigis()
        result, _ = self.run_import()
        works = EntityRelation.objects.filter(relation="works_at").first()
        entities.decide(works.pk, confirm=False, by_user=self.user)
        self.run_import()
        works.refresh_from_db()
        self.assertEqual(works.state, "dismissed")

    def test_stable_id_before_name_and_mail(self):
        self.kigis()
        # A person typed earlier with the same name: never reused by name.
        typed = self.entity("Anna Maier")
        self.run_import()
        self.assertEqual(Entity.objects.filter(name="Anna Maier").count(), 3)
        self.assertEqual(read.find(self.user, "kigis:kontakt", "k1").name, "Anna Maier")
        self.assertNotEqual(read.find(self.user, "kigis:kontakt", "k1").pk, typed.pk)
        # A mail address the person already gave an entity is a stable match.
        other = self.entity("Bernd Bauer", emails=["bernd@mueller.example"])
        contacts = [
            {
                "id": "k9",
                "vorname": "B.",
                "nachname": "Bauer",
                "email": "Bernd@Mueller.example",
                "aktiv": True,
            }
        ]
        self.run_import(partner_answer(contacts=contacts, projects=[]))
        self.assertEqual(read.find(self.user, "kigis:kontakt", "k9").pk, other.pk)

    def test_import_under_another_context_adds_the_label_to_the_same_entity(self):
        self.kigis()
        self.run_import(context="perculasoft")
        count = Entity.objects.count()
        self.run_import(context="gds")
        self.assertEqual(Entity.objects.count(), count)
        org = Entity.objects.get(kind="organization")
        self.assertEqual(org.contexts, ["perculasoft", "gds"])
        self.assertEqual(
            [e.pk for e in entities.listing(self.user, context="gds", kind="organization")],
            [org.pk],
        )

    def test_import_is_audited_with_counts_only(self):
        self.kigis()
        result, _ = self.run_import()
        entry = AuditEntry.objects.get(action="orchestration.entity_import")
        self.assertEqual(entry.details["created"], 4)
        self.assertNotIn("Anna", json.dumps(entry.details))


class MergeTests(Base):
    def setUp(self):
        super().setUp()
        self.a = self.entity("Anna Maier", emails=["anna@a.example"])
        self.b = self.entity("Anna Maier", emails=["anna@b.example"])
        self.org1 = self.entity("Firma Eins", kind=Entity.Kind.ORGANIZATION)
        self.org2 = self.entity("Firma Zwei", kind=Entity.Kind.ORGANIZATION)
        entities.relate(self.a, "works_at", self.org1, by_user=self.user)
        entities.relate(self.b, "works_at", self.org2, by_user=self.user)

    def orgs(self, entity):
        view = entities.overview(entity, self.user)
        return sorted(row["entity"].name for row in view["organizations"])

    def test_creating_a_same_name_entity_suggests_but_does_not_merge(self):
        suggestion = entities.suggestions(self.b)
        self.assertEqual([s["entity"].pk for s in suggestion], [self.a.pk])
        self.assertIsNone(self.b.merged_into_id)

    def test_merge_shows_both_histories_and_undo_restores_them(self):
        suggestion = entities.suggestions(self.b)[0]["relation"]
        entities.decide(suggestion.pk, confirm=True, by_user=self.user)
        self.b.refresh_from_db()
        self.a.refresh_from_db()
        shown = read.root(self.b)
        self.assertIn(shown.pk, (self.a.pk, self.b.pk))
        self.assertEqual(read.emails(shown), ["anna@a.example", "anna@b.example"])
        self.assertEqual(self.orgs(shown), ["Firma Eins", "Firma Zwei"])
        merged = Entity.objects.get(merged_into__isnull=False)
        entities.unmerge(merged, by_user=self.user)
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual(read.emails(self.a), ["anna@a.example"])
        self.assertEqual(read.emails(self.b), ["anna@b.example"])
        self.assertEqual(self.orgs(self.a), ["Firma Eins"])
        self.assertEqual(self.orgs(self.b), ["Firma Zwei"])
        # Kept apart: not suggested again.
        self.assertEqual(entities.suggestions(self.a), [])

    def test_lookup_by_identifier_follows_the_merge(self):
        entities.merge(self.b, self.a, by_user=self.user)
        self.assertEqual(read.find(self.user, "email", "anna@b.example").pk, self.a.pk)

    def test_merge_and_relation_across_contexts(self):
        # A project ordered through Perculasoft whose end customer belongs to GDS.
        project = self.entity("GDS Crypto", kind=Entity.Kind.PROJECT, context="perculasoft")
        customer = self.entity("Endkunde AG", kind=Entity.Kind.ORGANIZATION, context="gds")
        entities.relate(project, "project_of", customer, by_user=self.user)
        self.assertEqual(
            EntityRelation.objects.filter(entity=project, state="confirmed").count(), 1
        )
        other = self.entity("Anna Maier", context="gds")
        entities.merge(other, self.a, by_user=self.user)
        self.assertEqual(read.labels(self.a), ["gds", "perculasoft"])
        self.assertEqual(
            [e.pk for e in entities.listing(self.user, context="gds", kind="person")],
            [self.a.pk],
        )

    def test_labels_are_edited_by_the_person(self):
        entities.edit(
            self.a, by_user=self.user, name="Anna Maier", notes="", contexts="Perculasoft, gds"
        )
        self.a.refresh_from_db()
        self.assertEqual(self.a.contexts, ["perculasoft", "gds"])
        with self.assertRaises(entities.EntityError) as ctx:
            entities.edit(self.a, by_user=self.user, name="Anna Maier", notes="", contexts=" , ")
        self.assertEqual(ctx.exception.reason, "context")
        entities.edit(self.a, by_user=self.user, name="Anna M.", notes="")
        self.a.refresh_from_db()
        self.assertEqual(self.a.contexts, ["perculasoft", "gds"])

    def test_split_moves_picked_rows_to_a_new_entity(self):
        mail_b = EntityIdentifier.objects.get(value="anna@b.example")
        entities.merge(self.b, self.a, by_user=self.user)
        entities.unmerge(self.b, by_user=self.user)
        entities.add_email(self.a, "anna.privat@a.example", by_user=self.user)
        moved = EntityIdentifier.objects.get(value="anna.privat@a.example")
        relation = EntityRelation.objects.get(entity=self.a, relation="works_at")
        new = entities.split(
            self.a,
            name="Anna Maier (2)",
            identifier_ids=[moved.pk],
            relation_ids=[relation.pk],
            by_user=self.user,
        )
        self.assertEqual(read.emails(new), ["anna.privat@a.example"])
        self.assertEqual(read.emails(self.a), ["anna@a.example"])
        self.assertEqual(self.orgs(new), ["Firma Eins"])
        self.assertEqual(self.orgs(self.a), [])
        # Rows of another entity cannot be split off.
        with self.assertRaises(entities.EntityError):
            entities.split(self.a, name="X", identifier_ids=[mail_b.pk], by_user=self.user)

    def test_taken_mail_address_is_refused(self):
        with self.assertRaises(entities.EntityError) as ctx:
            entities.add_email(self.b, "anna@a.example", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "identifier_taken")


class OverviewTests(Base):
    def setUp(self):
        super().setUp()
        self.org = self.entity(
            "Müller GmbH", kind=Entity.Kind.ORGANIZATION, emails=["info@mueller.example"]
        )
        EntityIdentifier.objects.create(
            entity=self.org,
            on_behalf_of=self.user,
            scheme="kigis:partner",
            value=PARTNER,
        )
        self.anna = self.entity("Anna Maier", emails=["anna@mueller.example"])
        entities.relate(self.anna, "works_at", self.org, by_user=self.user)
        conn = Connection.objects.create(
            name="M365", slug="m365", kind=Connection.Kind.M365, config={}
        )
        self.business = Mailbox.objects.create(
            connection=conn, address="ca@perculasoft.example", contexts=["perculasoft"]
        )
        self.private = Mailbox.objects.create(
            connection=conn, address="privat@privat.example", contexts=["privat"]
        )

    def notice(self, source, key, **data):
        return Notice.objects.create(
            source=source,
            key=key,
            title=f"{source} {key}",
            data=data,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )

    def test_invoices_by_partner_id_per_currency(self):
        self.notice(
            "kigis-invoices",
            "r1",
            partner_id=PARTNER,
            open_amount="100.00",
            currency="EUR",
            due="2020-01-01",
        )
        self.notice("kigis-invoices", "r2", partner_id=PARTNER, open_amount="50.00", currency="CHF")
        self.notice("kigis-invoices", "r3", partner_id="other", open_amount="7.00", currency="EUR")
        view = entities.overview(self.org, self.user)
        totals = {t["currency"]: (t["sum"], t["overdue_count"]) for t in view["invoices"]["totals"]}
        self.assertEqual(set(totals), {"EUR", "CHF"})
        self.assertEqual(str(totals["EUR"][0]), "100.00")
        self.assertEqual(totals["EUR"][1], 1)

    def test_communication_from_mailboxes_of_any_label(self):
        MailMessage.objects.create(
            mailbox=self.private,
            graph_id="g3",
            subject="Grillfest",
            sender="anna@mueller.example",
            received_at=timezone.now() - timedelta(days=1),
        )
        self.org.contexts = ["perculasoft", "privat"]
        self.org.save()
        view = entities.overview(self.org, self.user)
        self.assertEqual([c["title"] for c in view["communication"]], ["Grillfest"])

    def test_communication_only_from_mailboxes_of_the_context(self):
        now = timezone.now()
        MailMessage.objects.create(
            mailbox=self.business,
            graph_id="g1",
            subject="Angebot",
            sender="anna@mueller.example",
            received_at=now - timedelta(days=1),
        )
        MailMessage.objects.create(
            mailbox=self.private,
            graph_id="g2",
            subject="Grillfest",
            sender="anna@mueller.example",
            received_at=now - timedelta(days=1),
        )
        view = entities.overview(self.org, self.user)
        self.assertEqual([c["title"] for c in view["communication"]], ["Angebot"])
        self.assertIn("anna@mueller.example", view["communication"][0]["origin"])

    def test_candidate_contacts_do_not_widen_the_facts(self):
        bernd = self.entity("Bernd", emails=["bernd@mueller.example"])
        EntityRelation.objects.create(
            entity=bernd,
            relation="works_at",
            target_urn=str(self.org.urn),
            state="candidate",
            origin="kigis",
        )
        MailMessage.objects.create(
            mailbox=self.business,
            graph_id="g3",
            subject="Von Bernd",
            sender="bernd@mueller.example",
            received_at=timezone.now(),
        )
        view = entities.overview(self.org, self.user)
        self.assertEqual(len(view["contacts"]), 2)
        self.assertEqual(view["communication"], [])

    def test_promises_linked_or_matched_by_name(self):
        linked = commitments.create(
            by_user=self.user, direction="mine", what="Angebot schicken", counterparty="Herr X"
        )
        named = commitments.create(
            by_user=self.user, direction="theirs", what="Texte liefern", counterparty="Anna Maier"
        )
        commitments.create(
            by_user=self.user, direction="mine", what="Anderes", counterparty="Jemand"
        )
        entities.link_item(self.org, str(linked.urn), by_user=self.user)
        rows = {
            r["commitment"].pk: r["suggested"]
            for r in entities.overview(self.org, self.user)["promises"]
        }
        self.assertEqual(rows, {linked.pk: False, named.pk: True})

    def test_open_issues_from_board_snapshots(self):
        project = self.entity("Relaunch", kind=Entity.Kind.PROJECT)
        entities.relate(project, "project_of", self.org, by_user=self.user)
        EntityIdentifier.objects.create(
            entity=project,
            on_behalf_of=self.user,
            scheme="agira:project",
            value="25",
        )
        self.notice("agira-items", "1", project_id="25")
        self.notice("agira-items", "2", project_id="26")
        self.notice("kigis-tasks", "t1", partner_id=PARTNER)
        titles = sorted(f["title"] for f in entities.overview(self.org, self.user)["issues"])
        self.assertEqual(titles, ["agira-items 1", "kigis-tasks t1"])


class SearchTests(Base):
    def test_entities_are_found_and_context_filter_keeps_others_out(self):
        self.entity("Anna Maier", context="perculasoft", emails=["anna@mueller.example"])
        self.entity("Anna Maier", context="privat")
        result = global_search.search("Maier", user=self.user)
        self.assertEqual(
            sorted(h.obj.contexts[0] for h in result.entities), ["perculasoft", "privat"]
        )
        result = global_search.search("Maier", user=self.user, context_label="privat")
        self.assertEqual([h.obj.contexts for h in result.entities], [["privat"]])
        result = global_search.search("mueller.example", user=self.user)
        self.assertEqual(len(result.entities), 1)

    def test_merged_entities_are_not_listed_twice(self):
        a = self.entity("Anna Maier")
        b = self.entity("Anna Maier")
        entities.merge(b, a, by_user=self.user)
        result = global_search.search("Maier", user=self.user)
        self.assertEqual([h.obj.pk for h in result.entities], [a.pk])


class NoticeIdTests(TestCase):
    def test_invoice_task_and_agira_notices_keep_the_reference_ids(self):
        invoice = notices.parse_kigis_invoice(
            {
                "id": PARTNER,
                "typ": "rechnung",
                "nummer": "R1",
                "partner": {"id": "abc-1", "name": "M"},
            }
        )
        self.assertEqual(invoice.data["partner_id"], "abc-1")
        item = notices.parse_agira_item(
            {"id": 5, "title": "T", "status": "Backlog", "project": {"id": 25, "name": "J"}}
        )
        self.assertEqual(item.data["project_id"], "25")
        bad = notices.parse_kigis_invoice(
            {
                "id": PARTNER,
                "typ": "rechnung",
                "nummer": "R1",
                "partner": {"id": "../x", "name": "M"},
            }
        )
        self.assertEqual(bad.data["partner_id"], "")


class ViewTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_pages_render_and_merged_entity_redirects(self):
        org = self.entity("Müller GmbH", kind=Entity.Kind.ORGANIZATION)
        a = self.entity("Anna Maier")
        b = self.entity("Anna Maier")
        self.assertContains(self.client.get(reverse("web:entities")), "Müller GmbH")
        page = self.client.get(reverse("web:entity", args=[b.pk]))
        self.assertContains(page, "Vielleicht dieselbe")
        self.assertContains(
            self.client.get(reverse("web:entity", args=[org.pk])), "Offene Rechnungen"
        )
        entities.merge(b, a, by_user=self.user)
        self.assertRedirects(
            self.client.get(reverse("web:entity", args=[b.pk])), reverse("web:entity", args=[a.pk])
        )
        self.assertContains(self.client.get(reverse("web:entity", args=[a.pk])), "Rückgängig")

    def test_create_and_import_through_the_app(self):
        response = self.client.post(
            reverse("web:entity_create"),
            {
                "kind": "person",
                "name": "Anna",
                "context": "Perculasoft",
                "emails": "anna@x.example",
            },
        )
        anna = Entity.objects.get(name="Anna")
        self.assertRedirects(response, reverse("web:entity", args=[anna.pk]))
        self.assertEqual(anna.contexts, ["perculasoft"])
        self.kigis()
        client = FakeClient(partner_answer())
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            response = self.client.post(
                reverse("web:entity_import"), {"partner_id": PARTNER, "context": "perculasoft"}
            )
        org = Entity.objects.get(kind="organization")
        self.assertRedirects(response, reverse("web:entity", args=[org.pk]))

    def test_other_users_entities_are_not_found(self):
        other = get_user_model().objects.create_user("x", password="pw")
        foreign = entities.create(by_user=other, kind="person", name="Z", context="privat")
        self.assertEqual(self.client.get(reverse("web:entity", args=[foreign.pk])).status_code, 404)


class FindPartnerTests(Base):
    OTHER = "0b9e3c1a-1111-4222-8333-444455556666"

    def find(self, reference, search):
        client = ToolClient({"partner_suchen": search})
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            return entities.find_kigis_partners(reference, by_user=self.user), client

    def test_an_id_is_used_without_a_search(self):
        self.kigis()
        hits, client = self.find(PARTNER.upper(), search_answer())
        self.assertEqual(hits, [entities.PartnerHit(id=PARTNER)])
        self.assertEqual(client.calls, [])

    def test_an_exact_partner_number_names_one_partner(self):
        self.kigis()
        hits, client = self.find(
            "10002",
            search_answer((PARTNER, "10002", "Ebner GmbH"), (self.OTHER, "100021", "Andere")),
        )
        self.assertEqual([h.id for h in hits], [PARTNER])
        self.assertEqual(client.calls, [("partner_suchen", {"text": "10002", "limit": 10})])

    def test_a_name_with_several_hits_returns_them_all(self):
        self.kigis()
        hits, _ = self.find(
            "Ebner",
            search_answer((PARTNER, "10002", "Ebner GmbH"), (self.OTHER, "10007", "Ebner KG")),
        )
        self.assertEqual([h.number for h in hits], ["10002", "10007"])

    def test_unclassified_search_tool_is_never_called(self):
        conn = self.kigis(classify=False)
        classify_tool(
            Tool.objects.get(connection=conn, name="partner_abrufen"), "read", by_user=self.user
        )
        client = ToolClient({})
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            with self.assertRaises(entities.EntityError) as ctx:
                entities.find_kigis_partners("10002", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "search_tool")
        self.assertEqual(client.calls, [])


class ImportByNumberViewTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.kigis()

    def post(self, reference, search):
        tools = ToolClient({"partner_suchen": search, "partner_abrufen": partner_answer()})
        with mock.patch("jeeves.connections.tools.client_for", return_value=tools):
            response = self.client.post(
                reverse("web:entity_import"), {"partner_id": reference, "context": "gds"}
            )
        return response, tools

    def test_partner_number_imports_that_partner(self):
        response, tools = self.post("10002", search_answer((PARTNER, "10002", "Ebner GmbH")))
        org = Entity.objects.get(kind="organization")
        self.assertRedirects(response, reverse("web:entity", args=[org.pk]))
        self.assertEqual(
            tools.calls[1], ("partner_abrufen", {"partner_id": PARTNER, "umfang": "standard"})
        )

    def test_several_hits_are_offered_and_nothing_is_imported(self):
        other = FindPartnerTests.OTHER
        response, tools = self.post(
            "Ebner", search_answer((PARTNER, "10002", "Ebner GmbH"), (other, "10007", "Ebner KG"))
        )
        self.assertContains(response, "Welchen meinst du?")
        self.assertContains(response, other)
        self.assertEqual([c[0] for c in tools.calls], ["partner_suchen"])
        self.assertFalse(Entity.objects.exists())

    def test_no_hit_says_so(self):
        response, _ = self.post("Niemand", search_answer())
        self.assertRedirects(response, reverse("web:entities"), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("web:entities")), "findet keinen Partner")


class SharedAddressTests(Base):
    """One owner's companies share a mail address; one person is a contact of several."""

    SECOND = "c2279e63-83d4-4a7a-8076-0603857f775c"

    def ebner(self, number):
        return {
            "id": f"k-{number}",
            "vorname": "Karl",
            "nachname": "Ebner",
            "email": "ebner@gdsinfo.example",
            "aktiv": True,
        }

    def import_partner(self, partner, name, contact):
        client = FakeClient(
            partner_answer(
                contacts=[contact],
                projects=[],
                name=name,
                partner=partner,
                email="ebner@gdsinfo.example",
            )
        )
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            return entities.import_kigis_partner(partner, context="gds", by_user=self.user)

    def test_companies_sharing_an_address_stay_apart_and_share_their_contact(self):
        self.kigis()
        first = self.import_partner(PARTNER, "GDS Crypto Services GmbH", self.ebner(1)).entity
        second = self.import_partner(self.SECOND, "Ebner Vermietung GmbH", self.ebner(2)).entity
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(read.external_ids(first, "kigis:partner"), [PARTNER])
        self.assertEqual(read.external_ids(second, "kigis:partner"), [self.SECOND])
        # Both companies keep the shared address.
        self.assertEqual(read.emails(first), ["ebner@gdsinfo.example"])
        self.assertEqual(read.emails(second), ["ebner@gdsinfo.example"])
        # One person, a contact of both companies, with both KiGis contact ids.
        karl = Entity.objects.get(kind="person")
        self.assertEqual(read.external_ids(karl, "kigis:kontakt"), ["k-1", "k-2"])
        self.assertEqual(read.emails(karl), ["ebner@gdsinfo.example"])
        works = EntityRelation.objects.filter(entity=karl, relation="works_at")
        self.assertEqual(
            sorted(works.values_list("target_urn", flat=True)),
            sorted([str(first.urn), str(second.urn)]),
        )

    def test_an_address_two_people_share_matches_neither(self):
        self.kigis()
        anna = self.entity("Anna", context="gds")
        bernd = self.entity("Bernd", context="gds")
        for person in (anna, bernd):
            EntityIdentifier.objects.create(
                entity=person,
                on_behalf_of=self.user,
                scheme="email",
                value="ebner@gdsinfo.example",
            )
        self.import_partner(PARTNER, "GDS Crypto Services GmbH", self.ebner(1))
        karl = read.find(self.user, "kigis:kontakt", "k-1")
        self.assertNotIn(karl.pk, (anna.pk, bernd.pk))

    def test_organizations_may_share_an_address_people_may_not(self):
        one = self.entity("Eins GmbH", kind=Entity.Kind.ORGANIZATION, emails=["info@x.example"])
        two = self.entity("Zwei GmbH", kind=Entity.Kind.ORGANIZATION, emails=["info@x.example"])
        self.assertEqual(read.emails(two), ["info@x.example"])
        person = self.entity("Karl", emails=["info@x.example"])
        self.assertEqual(read.emails(person), ["info@x.example"])
        with self.assertRaises(entities.EntityError):
            self.entity("Karla", emails=["info@x.example"])
        self.assertNotEqual(one.pk, two.pk)


class CleanupTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.org = self.entity("Eins GmbH", kind=Entity.Kind.ORGANIZATION, emails=["i@e.example"])
        self.anna = self.entity("Anna", emails=["anna@e.example"])
        self.rel = entities.relate(self.anna, "works_at", self.org, by_user=self.user)

    def test_a_confirmed_relation_can_be_taken_back_and_stays_back(self):
        self.assertEqual(self.rel.state, "confirmed")
        page = self.client.get(reverse("web:entity", args=[self.org.pk]))
        self.assertContains(page, "Zurücknehmen")
        self.client.post(
            reverse("web:entity_relation", args=[self.org.pk, self.rel.pk, "verwerfen"])
        )
        self.rel.refresh_from_db()
        self.assertEqual(self.rel.state, "dismissed")
        self.assertNotContains(self.client.get(reverse("web:entity", args=[self.org.pk])), "Anna")

    def test_a_linked_item_can_be_unlinked(self):
        urn = "jeeves:matter:42"
        entities.link_item(self.org, urn, by_user=self.user)
        self.client.post(reverse("web:entity_action", args=[self.org.pk, "loesen"]), {"item": urn})
        row = EntityRelation.objects.get(relation="concerns")
        self.assertEqual(row.state, "dismissed")

    def test_delete_needs_the_tick_and_removes_the_group(self):
        twin = self.entity("Eins GmbH", kind=Entity.Kind.ORGANIZATION)
        entities.merge(twin, self.org, by_user=self.user)
        url = reverse("web:entity_action", args=[self.org.pk, "loeschen"])
        self.client.post(url)
        self.assertTrue(Entity.objects.filter(pk=self.org.pk).exists())
        response = self.client.post(url, {"sure": "on"})
        self.assertRedirects(response, reverse("web:entities"), fetch_redirect_response=False)
        self.assertFalse(Entity.objects.filter(pk__in=[self.org.pk, twin.pk]).exists())
        self.assertFalse(EntityIdentifier.objects.filter(value="i@e.example").exists())
        # Anna stays; her relation to the deleted company is gone.
        self.assertTrue(Entity.objects.filter(pk=self.anna.pk).exists())
        self.assertFalse(EntityRelation.objects.filter(pk=self.rel.pk).exists())
        entry = AuditEntry.objects.get(action="orchestration.entity_deleted")
        self.assertEqual(entry.details["entities"], 2)
        self.assertNotIn("Eins", json.dumps(entry.details))

    def test_a_deleted_partner_can_be_imported_again(self):
        self.kigis()
        result, _ = self.run_import()
        entities.delete(result.entity, by_user=self.user)
        again, _ = self.run_import()
        self.assertEqual(read.external_ids(again.entity, "kigis:partner"), [PARTNER])
