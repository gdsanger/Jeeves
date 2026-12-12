from django.db import connection
from django.test import SimpleTestCase, TestCase

from jeeves.core.urn import URN, InvalidURN


class URNTests(SimpleTestCase):
    def test_roundtrip(self):
        urn = URN.parse("agira:item:1475")
        self.assertEqual((urn.system, urn.type, urn.id), ("agira", "item", "1475"))
        self.assertEqual(str(urn), "agira:item:1475")

    def test_id_may_contain_colons(self):
        self.assertEqual(URN.parse("m365:mail:AAMk:abc").id, "AAMk:abc")

    def test_rejects_invalid(self):
        for value in ["agira:item", "Agira:item:1", "agira::1", "agira:item:", "agira:item:a b"]:
            with self.subTest(value=value), self.assertRaises(InvalidURN):
                URN.parse(value)


class PgvectorTests(TestCase):
    def test_extension_installed(self):
        with connection.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            self.assertIsNotNone(cur.fetchone())
