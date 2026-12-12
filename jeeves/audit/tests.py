from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, transaction
from django.test import TestCase

from jeeves.audit import service
from jeeves.audit.models import AuditEntry, AuditLogIsAppendOnly
from jeeves.core.urn import InvalidURN


class AuditServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.christian = get_user_model().objects.create_user("christian", first_name="Christian")

    def test_jeeves_acts_on_behalf_of_user(self):
        entry = service.record(
            action="mail.classify",
            on_behalf_of=self.christian,
            object_urn="m365:mail:AAMk1",
            skill="classify-mail@3",
            contexts=["perculasoft"],
            cost_eur=Decimal("0.0042"),
        )
        self.assertEqual(entry.actor_type, AuditEntry.ActorType.JEEVES)
        self.assertEqual(entry.actor_label, "Jeeves im Auftrag von Christian")
        self.assertEqual(entry.contexts, ["perculasoft"])

    def test_user_acts_himself(self):
        entry = service.record(
            action="approval.grant", on_behalf_of=self.christian, actor_user=self.christian
        )
        self.assertEqual(entry.actor_type, AuditEntry.ActorType.USER)
        self.assertEqual(entry.actor_label, "Christian")

    def test_invalid_urn_writes_nothing(self):
        with self.assertRaises(InvalidURN):
            service.record(action="x", on_behalf_of=self.christian, object_urn="not-a-urn")
        self.assertFalse(AuditEntry.objects.exists())


class AuditAppendOnlyContractTests(TestCase):
    """Contract: the audit log is append-only (CLAUDE.md, 'Audit log')."""

    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user("christian")
        cls.entry = service.record(action="test", on_behalf_of=user)

    def test_model_save_of_existing_entry_is_refused(self):
        self.entry.action = "changed"
        with self.assertRaises(AuditLogIsAppendOnly):
            self.entry.save()

    def test_model_delete_is_refused(self):
        with self.assertRaises(AuditLogIsAppendOnly):
            self.entry.delete()

    def test_queryset_update_and_delete_are_refused(self):
        with self.assertRaises(AuditLogIsAppendOnly):
            AuditEntry.objects.all().update(action="changed")
        with self.assertRaises(AuditLogIsAppendOnly):
            AuditEntry.objects.all().delete()

    def test_database_refuses_raw_update_and_delete(self):
        for sql in (
            "UPDATE jeeves_audit_auditentry SET action = 'changed'",
            "DELETE FROM jeeves_audit_auditentry",
        ):
            with self.subTest(sql=sql):
                with self.assertRaises(DatabaseError):
                    with transaction.atomic(), connection.cursor() as cur:
                        cur.execute(sql)
        self.assertEqual(AuditEntry.objects.get().action, "test")
