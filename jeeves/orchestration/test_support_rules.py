"""Support rules maintained in the app (ADR 0086)."""

from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jeeves.audit.models import AuditEntry
from jeeves.connections.mcp_client import ToolResult
from jeeves.orchestration import support, support_rules
from jeeves.orchestration.models import SupportCase
from jeeves.rules.engine import Facts, decide
from jeeves.rules.models import Rule
from jeeves.skills import sources

PROJECTS = [
    {"id": 25, "name": "Jeeves", "status": "New", "github_repo": "gdsanger/Jeeves"},
    {"id": 7, "name": "KiGis", "status": "", "github_repo": ""},
]
TYPES = [{"id": 1, "name": "Bug", "key": "bug"}, {"id": 2, "name": "Feature", "key": "feature"}]
LISTS = {"projects": PROJECTS, "types": TYPES}


def _facts(product: str) -> Facts:
    return Facts(
        skill=support.skill_name(),
        status="ok",
        inputs={},
        result={"product": product},
        confidence=None,
    )


class SupportRuleServiceTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="x")

    def save(self, **kwargs):
        values = {"product": "Jeeves", "agira_project": 25, "agira_type": 1}
        values.update(kwargs)
        return support_rules.save(by_user=self.user, lists=LISTS, **values)

    def test_saves_an_ordinary_rule_the_engine_reads(self):
        item = self.save(github_ref="main")
        rule = Rule.objects.get(pk=item.pk)
        self.assertEqual(rule.skill, support.skill_name())
        self.assertEqual(rule.name, "Support: Jeeves")
        self.assertEqual(
            rule.conditions, [{"field": "result.product", "op": "eq", "value": "Jeeves"}]
        )
        targets = decide(_facts("Jeeves"), default_category="C").targets
        self.assertEqual(
            targets,
            {
                "agira_project": 25,
                "agira_type": 1,
                "github_repo": "gdsanger/Jeeves",
                "github_ref": "main",
            },
        )
        self.assertEqual(decide(_facts("KiGis"), default_category="C").targets, {})
        self.assertTrue(item.managed)

    def test_empty_repo_comes_from_the_agira_project_and_stays_empty_without_one(self):
        self.assertEqual(self.save().github_repo, "gdsanger/Jeeves")
        kigis = self.save(product="KiGis", agira_project=7)
        self.assertEqual(kigis.github_repo, "")
        self.assertNotIn("github_repo", Rule.objects.get(pk=kigis.pk).effect["targets"])
        typed = self.save(product="Findus", github_repo=" gdsanger/Findus ")
        self.assertEqual(typed.github_repo, "gdsanger/Findus")

    def test_refuses_what_is_not_in_agiras_lists(self):
        cases = [
            ({"agira_project": 99}, "agira_project"),
            ({"agira_type": 99}, "agira_type"),
            ({"product": "  "}, "product"),
            ({"github_repo": "nicht ein repo"}, "github_repo"),
            ({"github_ref": "-x"}, "github_ref"),
        ]
        for kwargs, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(support_rules.SupportRuleError) as caught:
                    self.save(**kwargs)
                self.assertEqual(caught.exception.reason, reason)
        self.assertFalse(Rule.objects.exists())

    def test_without_project_list_nothing_is_saved(self):
        with self.assertRaises(support_rules.SupportRuleError) as caught:
            support_rules.save(
                by_user=self.user,
                lists={"projects": "nicht verfügbar", "types": TYPES},
                product="Jeeves",
                agira_project=25,
                agira_type=1,
            )
        self.assertEqual(caught.exception.reason, "agira_unavailable")

    def test_without_type_list_a_number_is_accepted(self):
        item = support_rules.save(
            by_user=self.user,
            lists={"projects": PROJECTS, "types": "nicht verfügbar"},
            product="Jeeves",
            agira_project=25,
            agira_type=12,
        )
        self.assertEqual(item.agira_type, 12)

    def test_github_target_needs_the_repository_but_no_agira_project(self):
        with self.assertRaises(support_rules.SupportRuleError) as ctx:
            self.save(product="Kalle", agira_project=None, agira_type=None, issue_target="github")
        self.assertEqual(ctx.exception.reason, "github_repo")
        item = self.save(
            product="Kalle",
            agira_project=None,
            agira_type=None,
            issue_target="github",
            github_repo="gdsanger/Kalle",
        )
        self.assertTrue(item.managed)
        self.assertEqual(item.issue_target, "github")
        self.assertEqual(
            decide(_facts("Kalle"), default_category="C").targets,
            {"issue_target": "github", "github_repo": "gdsanger/Kalle"},
        )
        # Agira values picked anyway are still checked and kept.
        item = self.save(product="Jeeves", issue_target="github", github_repo="", agira_type=1)
        self.assertEqual(
            (item.issue_target, item.agira_project, item.github_repo),
            ("github", 25, "gdsanger/Jeeves"),
        )
        with self.assertRaises(support_rules.SupportRuleError) as ctx:
            self.save(product="X", issue_target="jira")
        self.assertEqual(ctx.exception.reason, "issue_target")

    def test_one_rule_per_product_case_insensitive(self):
        first = self.save()
        with self.assertRaises(support_rules.SupportRuleError) as caught:
            self.save(product="jeeves")
        self.assertEqual(caught.exception.reason, "duplicate")
        changed = self.save(rule=first, agira_type=2)  # editing itself is no duplicate
        self.assertEqual(changed.agira_type, 2)
        self.assertEqual(Rule.objects.count(), 1)

    def test_other_rules_are_shown_but_never_rewritten(self):
        other = Rule.objects.create(
            name="Support streng",
            skill=support.skill_name(),
            conditions=[{"field": "result.product", "op": "eq", "value": "Jeeves"}],
            effect={"category": "C", "targets": {"agira_project": 25}},
        )
        item = support_rules.get(other.pk)
        self.assertFalse(item.managed)
        for call in (
            lambda: self.save(rule=item),
            lambda: support_rules.set_enabled(item, False, by_user=self.user),
            lambda: support_rules.delete(item, by_user=self.user),
        ):
            with self.assertRaises(support_rules.SupportRuleError):
                call()
        other.refresh_from_db()
        self.assertTrue(other.enabled)
        self.assertIsNone(support_rules.for_product("Jeeves"))
        Rule.objects.create(name="Andere", skill="sentry-to-agira", effect={})
        self.assertEqual([r.pk for r in support_rules.rules()], [other.pk])

    def test_pause_and_delete_are_audited(self):
        item = self.save()
        paused = support_rules.set_enabled(item, False, by_user=self.user)
        self.assertFalse(paused.enabled)
        self.assertEqual(decide(_facts("Jeeves"), default_category="C").targets, {})
        support_rules.delete(paused, by_user=self.user)
        self.assertFalse(Rule.objects.exists())
        actions = list(
            AuditEntry.objects.filter(action__startswith="orchestration.support_rule")
            .order_by("id")
            .values_list("action", flat=True)
        )
        self.assertEqual(
            actions,
            [
                "orchestration.support_rule_created",
                "orchestration.support_rule_disabled",
                "orchestration.support_rule_deleted",
            ],
        )

    def test_type_list_reads_only_valid_entries(self):
        result = ToolResult(
            texts=[],
            structured={"result": [{"id": 1, "name": " Bug ", "key": "bug"}, {"id": "x"}]},
            is_error=False,
        )
        with mock.patch.object(sources, "_call", return_value=result) as call:
            self.assertEqual(
                sources.agira_item_type_list(self.user), [{"id": 1, "name": "Bug", "key": "bug"}]
            )
        self.assertEqual(call.call_args.args[:2], ("agira", "list_item_types"))

    def test_project_list_carries_a_valid_repo_only(self):
        result = ToolResult(
            texts=[],
            structured={
                "result": [
                    {
                        "id": 25,
                        "name": "Jeeves",
                        "github_owner": "gdsanger",
                        "github_repo": "Jeeves",
                    },
                    {"id": 3, "name": "Kaputt", "github_owner": "x y", "github_repo": "z"},
                    {"id": 4, "name": "Ohne", "github_owner": None, "github_repo": None},
                ]
            },
            is_error=False,
        )
        with mock.patch.object(sources, "_call", return_value=result):
            repos = [p["github_repo"] for p in sources.agira_project_list(self.user)]
        self.assertEqual(repos, ["gdsanger/Jeeves", "", ""])


@mock.patch.object(support_rules, "choices", return_value=LISTS)
class SupportRulePageTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="x")
        self.client.force_login(self.user)

    def test_page_lists_rules_with_agira_names(self, _choices):
        support_rules.save(
            by_user=self.user, lists=LISTS, product="Jeeves", agira_project=25, agira_type=2
        )
        page = self.client.get(reverse("web:support_rules"))
        self.assertContains(page, "#25 Jeeves")
        self.assertContains(page, "Feature")
        self.assertContains(page, "gdsanger/Jeeves")
        self.assertContains(page, '<option value="gdsanger/Jeeves">', html=False)

    def test_create_edit_pause_delete(self, _choices):
        url = reverse("web:support_rules")
        response = self.client.post(
            url,
            {"product": "KiGis", "agira_project": "7", "agira_type": "1", "enabled": "on"},
        )
        self.assertRedirects(response, url)
        item = support_rules.for_product("KiGis")
        self.assertEqual((item.agira_project, item.agira_type, item.github_repo), (7, 1, ""))

        edit = reverse("web:support_rule", args=[item.pk])
        self.assertContains(self.client.get(edit), "KiGis")
        self.client.post(
            edit,
            {
                "product": "KiGis",
                "agira_project": "7",
                "agira_type": "2",
                "github_repo": "gdsanger/KiGis",
                "enabled": "on",
            },
        )
        item = support_rules.get(item.pk)
        self.assertEqual((item.agira_type, item.github_repo), (2, "gdsanger/KiGis"))

        self.client.post(reverse("web:support_rule_action", args=[item.pk, "pausieren"]))
        self.assertFalse(support_rules.get(item.pk).enabled)
        delete = reverse("web:support_rule_action", args=[item.pk, "loeschen"])
        self.client.post(delete)  # without confirmation nothing happens
        self.assertIsNotNone(support_rules.get(item.pk))
        self.client.post(delete, {"confirm": "1"})
        self.assertIsNone(support_rules.get(item.pk))

    def test_refusal_shows_on_the_form(self, _choices):
        support_rules.save(
            by_user=self.user, lists=LISTS, product="Jeeves", agira_project=25, agira_type=1
        )
        page = self.client.post(
            reverse("web:support_rules"),
            {"product": "jeeves", "agira_project": "25", "agira_type": "1"},
        )
        self.assertContains(page, "Für dieses Produkt gibt es schon eine Regel.")
        self.assertEqual(Rule.objects.count(), 1)

    def test_prefilled_from_the_case(self, _choices):
        page = self.client.get(reverse("web:support_rules") + "?produkt=Findus")
        self.assertContains(page, 'value="Findus"')

    def test_type_number_when_agira_has_no_type_list(self, choices):
        choices.return_value = {"projects": PROJECTS, "types": "nicht verfügbar"}
        page = self.client.get(reverse("web:support_rules"))
        self.assertContains(page, "Issue-Typ (Nr.)")

    def test_without_project_list_only_github_rules_are_saved(self, choices):
        choices.return_value = {"projects": "nicht verfügbar", "types": TYPES}
        url = reverse("web:support_rules")
        page = self.client.get(url)
        self.assertContains(page, "Ohne die Projektliste lassen sich nur Regeln mit Ziel GitHub")
        page = self.client.post(url, {"product": "Kalle", "issue_target": "agira"})
        self.assertContains(page, "Die Agira-Projekte sind gerade nicht abrufbar.")
        response = self.client.post(
            url,
            {
                "product": "Kalle",
                "issue_target": "github",
                "github_repo": "gdsanger/Kalle",
                "enabled": "on",
            },
        )
        self.assertRedirects(response, url)
        item = support_rules.for_product("Kalle")
        self.assertEqual((item.issue_target, item.github_repo), ("github", "gdsanger/Kalle"))
        self.assertContains(self.client.get(url), "GitHub")

    def test_rule_missing_card_links_here(self, _choices):
        case = SupportCase.objects.create(
            on_behalf_of=self.user,
            source_urn="jeeves:support:1",
            source_title="Frage",
            product="Findus",
            status=SupportCase.Status.READY,
        )
        page = self.client.get(reverse("web:support_case", args=[case.pk]))
        self.assertContains(page, reverse("web:support_rules") + "?produkt=Findus#neu")
        item = support_rules.save(
            by_user=self.user, lists=LISTS, product="Findus", agira_project=7, agira_type=1
        )
        page = self.client.get(reverse("web:support_case", args=[case.pk]))
        self.assertContains(page, reverse("web:support_rule", args=[item.pk]))
