"""MCP tools for matters ("Vorgänge", ADR 0065)."""

from __future__ import annotations

from jeeves.context.models import MatterItem
from jeeves.mcp_server import tools as mcp_tools
from jeeves.orchestration.test_matters import Base


class McpTests(Base):
    def call(self, name, **arguments):
        definition = next(d for d in mcp_tools.REGISTRY if d.name == name)
        result, error = mcp_tools.run(definition, self.user, arguments)
        if error is not None:
            raise AssertionError(error.as_text())
        return result

    def test_create_add_read_and_search(self):
        created = self.call("create_matter", title="Verrechnung Gotschall", contexts=["privat"])
        added = self.call(
            "add_to_matter", matter_id=created["matter_id"], urns=[str(self.first.urn)]
        )
        self.assertEqual(added["added"], [str(self.first.urn)])
        self.assertEqual(MatterItem.objects.get(urn=str(self.first.urn)).via, "mcp")
        (listed,) = self.call("list_matters")
        self.assertEqual((listed["items"], listed["suggested"]), (2, 1))
        matter = self.call("get_matter", matter_id=created["matter_id"])
        self.assertEqual(
            {i["urn"] for i in matter["items"]}, {str(self.first.urn), str(self.reply.urn)}
        )
        hits = self.call("search_context", query="Verrechnung", matter_id=created["matter_id"])
        self.assertTrue(hits)
        self.assertTrue(
            all(h["source_urn"] in (str(self.first.urn), str(self.reply.urn)) for h in hits)
        )

    def test_unknown_matter_and_reference_without_title(self):
        definition = next(d for d in mcp_tools.REGISTRY if d.name == "get_matter")
        _result, error = mcp_tools.run(definition, self.user, {"matter_id": 999})
        self.assertIn("Vorgang unbekannt", error.as_text())
        created = self.call("create_matter", title="X")
        definition = next(d for d in mcp_tools.REGISTRY if d.name == "add_to_matter")
        _result, error = mcp_tools.run(
            definition,
            self.user,
            {"matter_id": created["matter_id"], "urns": ["kigis:beleg:1"]},
        )
        self.assertIn("nicht zugeordnet", error.as_text())


class SearchEverythingTests(Base):
    """``search_everything`` (ADR 0095): the global search for the Claude chat."""

    def test_groups_hits_by_area(self):
        from jeeves.orchestration.models import Todo

        Todo.objects.create(text="Verrechnung prüfen", title="Verrechnung", on_behalf_of=self.user)
        definition = next(d for d in mcp_tools.REGISTRY if d.name == "search_everything")
        result, error = mcp_tools.run(
            definition, self.user, {"query": "Was ist mit der Verrechnung?"}
        )
        self.assertIsNone(error)
        self.assertEqual(result["terms"], ["verrechnung"])
        self.assertTrue(result["sources"])
        self.assertEqual([t["title"] for t in result["todos"]], ["Verrechnung"])
        self.assertIn("/suche/?q=", result["url"])
        _result, error = mcp_tools.run(definition, self.user, {"query": " "})
        self.assertIn("Leere Suche", error.as_text())
