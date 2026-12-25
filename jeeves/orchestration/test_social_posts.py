"""Social posts from the person's own website through Buffer (ADR 0142)."""

import json
from datetime import timedelta
from unittest import mock

import jsonschema
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals import service as approvals
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import jobs, service, social_posts, unclear
from jeeves.orchestration.models import SocialPost, SocialSettings, Task
from jeeves.skills import sources
from jeeves.skills.definition import load
from jeeves.skills.models import SkillRun
from jeeves.skills.runner import reads_web

INDEX = "https://example.org/llms.txt"
NEW = "https://example.org/logbuch/neu.html"
NEW_LI = f"{NEW}?utm_source=linkedin&utm_medium=social&utm_campaign=logbuch-neu"
OLD = "https://example.org/logbuch/alt.html"
PROJECT = "https://example.org/projekte/jeeves.html"
LIST = f"""# example.org
- [Startseite](https://example.org/): Start
- [Jeeves]({PROJECT}): Seit 2030-01-01 geplant
- [Alt]({OLD}) (2025-10-20): Text
- [Neu]({NEW}) (2026-12-16): Text
- [Fremd](https://other.example/a.html): Text
- [Impressum](https://example.org/impressum.html)
"""
LI_TEXT = "Hook.\n\n→ Grund https://evil.example/x\n\nIm Artikel mehr:\n👉 [LINK]"
WIDE = {"url": "https://example.org/a/neu.jpg", "width": 1200, "height": 630, "alt": "Motiv"}
TALL = {"url": "https://example.org/a/neu-4x5.jpg", "width": 1080, "height": 1350, "alt": "Motiv"}
CHANNELS = {
    "linkedin": {"id": "c1", "name": "Christian"},
    "facebook": {"id": "c2", "name": "Seite"},
    "instagram": {"id": "c3", "name": "insta"},
}
LI_MAX = social_posts.NETWORKS["linkedin"].text_max
RESULT = {
    "linkedin": LI_TEXT,
    "facebook": "Für Freunde:",
    "instagram": "Bildtext.",
    "hashtags": ["#KI", "Software Architektur", "KI", "KIGIL"],
}


class FakeClient:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        answer = self.answers[name]
        return answer(arguments) if callable(answer) else answer


def ok(value):
    return ToolResult(is_error=False, structured=value)


class PureTests(SimpleTestCase):
    def test_index_keeps_articles_of_the_same_host_only(self):
        found = social_posts.parse_index(LIST, INDEX)
        self.assertEqual([(a.url, a.day) for a in found][0], (PROJECT, ""))
        self.assertEqual({a.url for a in found}, {PROJECT, OLD, NEW})

    def test_only_the_articles_link_leaves_and_the_limit_holds(self):
        text = social_posts.compose("linkedin", LI_TEXT, RESULT["hashtags"], NEW)
        self.assertNotIn("evil.example", text)
        self.assertNotIn("[LINK]", text)
        self.assertTrue(
            text.endswith(f"Im Artikel mehr:\n👉 {NEW_LI}\n\n#KI #SoftwareArchitektur #KIGIL"), text
        )
        for network, info in social_posts.NETWORKS.items():
            long = social_posts.compose(network, "x" * 9000, ["KI"], NEW)
            self.assertLessEqual(len(long), info.text_max)

    def test_a_link_names_network_and_article_and_keeps_its_own_parameters(self):
        self.assertEqual(social_posts.tracked(NEW, "linkedin"), NEW_LI)
        self.assertEqual(
            social_posts.tracked("https://example.org/a/B_c.html?x=1&utm_source=alt", "facebook"),
            "https://example.org/a/B_c.html"
            "?x=1&utm_source=facebook&utm_medium=social&utm_campaign=a-b-c",
        )

    def test_instagram_names_the_website_without_a_link(self):
        text = social_posts.compose("instagram", "Text", list("abcdefg"), NEW)
        self.assertNotIn("https://", text)
        self.assertTrue(text.endswith("steht auf example.org.\n\n#a #b #c #d #e"), text)

    def test_images_come_from_the_articles_host_and_the_tallest_fitting_one_wins(self):
        other = {"url": "https://other.example/x.jpg", "width": 1080, "height": 1350}
        webp = {"url": "https://example.org/x.webp", "width": 1080, "height": 1350}
        found = social_posts.usable_images([other, webp, WIDE, TALL, "x"], NEW)
        self.assertEqual(found, [WIDE, TALL])
        self.assertEqual(social_posts.feed_image(found), TALL)
        self.assertEqual(social_posts.feed_image([WIDE]), WIDE)
        banner = {**WIDE, "width": 3000}
        unknown = {"url": "https://example.org/y.png"}
        self.assertIsNone(social_posts.feed_image([banner]))
        self.assertEqual(social_posts.feed_image([banner, unknown]), unknown)

    def test_the_skill_writes_nothing_and_gets_no_memory(self):
        skill = load("social-post")
        self.assertEqual(skill.actions, ())
        self.assertTrue(reads_web(skill))


@mock.patch("jeeves.orchestration.service.async_task")
class SocialTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        self.web = Connection.objects.create(name="Web", slug="web", kind="web")
        self.buffer = Connection.objects.create(
            name="Buffer", slug="buffer", kind="mcp", config={"url": "https://mcp.example.com/mcp"}
        )
        sync_tools(self.web, [ToolSpec("fetch_page")], on_behalf_of=self.user)
        sync_tools(
            self.buffer,
            [ToolSpec("get_account"), ToolSpec("list_channels"), ToolSpec("create_post")],
            on_behalf_of=self.user,
        )
        for tool in Tool.objects.all():
            classify_tool(
                tool, "write" if tool.name == "create_post" else "read", by_user=self.user
            )
        self.images = [WIDE, TALL]
        self.fake = FakeClient(
            {
                "fetch_page": lambda a: ok(
                    {"url": a["url"], "title": "T", "text": LIST, "images": self.images}
                ),
                "create_post": ok({"post": {"id": "p1"}}),
                "get_account": ok({"account": {"organizations": [{"id": "org1"}]}}),
                "list_channels": ToolResult(
                    is_error=False,
                    texts=[
                        json.dumps(
                            [
                                {"id": "c1", "service": "linkedin", "displayName": "Christian"},
                                {"id": "c3", "service": "instagram", "name": "insta"},
                                {"id": "c9", "service": "bluesky", "name": "x"},
                            ]
                        )
                    ],
                ),
            }
        )
        patcher = mock.patch("jeeves.connections.tools.client_for", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        social_posts.configure(
            self.user,
            enabled=True,
            index_url=INDEX,
            channels=CHANNELS,
            by_user=self.user,
        )

    def written(self, post, *, status=SkillRun.Status.OK, result=RESULT):
        def fake_run(name, inputs, **kw):
            return SkillRun.objects.create(
                task_urn=kw["task_urn"],
                skill=name,
                status=status,
                inputs=inputs,
                result=result,
                on_behalf_of=self.user,
            )

        with mock.patch.object(jobs, "run_skill", side_effect=fake_run):
            jobs.run_task(post.task_id)
        post.refresh_from_db()
        return post.proposal

    def posts_sent(self):
        return [a for n, a in self.fake.calls if n == "create_post"]

    def form(self, proposal, *leave_out, **texts):
        data = {"fingerprint": proposal.fingerprint}
        for action in proposal.actions:
            network = action["shown"]["network"]
            data[f"text-{network}"] = texts.get(network, action["arguments"]["text"])
            if network not in leave_out:
                data[f"use-{network}"] = "on"
        return data

    def row(self):
        return SocialSettings.objects.get(user=self.user)

    def test_newest_article_becomes_a_fixed_c_proposal_with_targets_from_code(self, _async):
        post = social_posts.suggest(self.user, article_url=NEW)
        proposal = self.written(post)
        self.assertEqual((proposal.category, proposal.status), ("C", "pending"))
        linkedin, facebook, instagram = proposal.actions
        self.assertEqual(
            [a["arguments"]["channelId"] for a in proposal.actions], ["c1", "c2", "c3"]
        )
        link = {"linkAttachment": {"url": NEW_LI}}
        self.assertEqual(linkedin["arguments"]["metadata"], {"linkedin": link})
        self.assertEqual(
            facebook["arguments"]["metadata"],
            {
                "facebook": {
                    "type": "post",
                    "linkAttachment": {"url": social_posts.tracked(NEW, "facebook")},
                }
            },
        )
        self.assertNotIn("assets", facebook["arguments"])
        self.assertEqual(
            instagram["arguments"]["assets"],
            [{"image": {"url": TALL["url"], "metadata": {"altText": "Motiv"}}}],
        )
        self.assertEqual(linkedin["target_args"], ["channelId", "metadata"])
        self.assertEqual(instagram["target_args"], ["channelId", "metadata", "assets"])
        self.assertEqual(self.posts_sent(), [])

    def test_approval_posts_the_edited_text_once_and_plans_the_next(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        url = reverse("web:proposal_social", args=[proposal.pk])
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "Freigeben und einreihen")
        self.assertNotContains(page, reverse("web:proposal_approve", args=[proposal.pk]))
        data = {**self.form(proposal, linkedin="Mein Text"), "post": "1"}
        self.client.post(url, data)
        self.client.post(url, data)
        sent = self.posts_sent()
        self.assertEqual([p["channelId"] for p in sent], ["c1", "c2", "c3"])
        self.assertEqual((sent[0]["text"], sent[0]["mode"]), ("Mein Text", "addToQueue"))
        self.assertNotIn("saveToDraft", sent[0])
        days = (self.row().next_on - timezone.localdate()).days
        self.assertTrue(5 <= days <= 9, days)

    def test_everything_goes_into_the_queue_also_a_proposal_from_before(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        for index in range(3):
            proposal = approvals.correct(
                proposal, by_user=self.user, action_index=index, arguments={"mode": "shareNow"}
            )
        url = reverse("web:proposal_social", args=[proposal.pk])
        page = self.client.post(url, {**self.form(proposal), "post": "1"}, follow=True)
        self.assertContains(page, "Buffer-Warteschlange")
        self.assertEqual([p["mode"] for p in self.posts_sent()], ["addToQueue"] * 3)

    def test_approving_unchanged_is_no_correction(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        before = proposal.fingerprint
        url = reverse("web:proposal_social", args=[proposal.pk])
        self.client.post(url, {**self.form(proposal), "post": "1"})
        proposal.refresh_from_db()
        self.assertEqual((proposal.status, proposal.fingerprint), ("executed", before))

    def test_draft_only_publishes_nothing(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        self.client.post(
            reverse("web:proposal_social", args=[proposal.pk]),
            {**self.form(proposal), "draft": "1"},
        )
        self.assertEqual(len(self.posts_sent()), 3)
        for sent in self.posts_sent():
            self.assertTrue(sent["saveToDraft"])
            self.assertNotEqual(sent["mode"], "shareNow")

    def test_a_network_left_out_gets_nothing(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        url = reverse("web:proposal_social", args=[proposal.pk])
        everything = ("linkedin", "facebook", "instagram")
        self.client.post(url, {**self.form(proposal, *everything), "post": "1"})
        self.assertEqual(self.posts_sent(), [])
        self.client.post(url, {**self.form(proposal, "facebook"), "post": "1"})
        self.assertEqual([p["channelId"] for p in self.posts_sent()], ["c1", "c3"])

    def test_one_refused_network_does_not_stop_the_others(self, _async):
        self.fake.answers["create_post"] = lambda a: (
            ToolResult(is_error=True, texts=["no"]) if a["channelId"] == "c1" else ok({"id": "p"})
        )
        proposal = self.written(social_posts.suggest(self.user))
        url = reverse("web:proposal_social", args=[proposal.pk])
        page = self.client.post(url, {**self.form(proposal), "post": "1"}, follow=True)
        self.assertContains(page, "nicht jeden Post angenommen")
        self.assertEqual(len(self.posts_sent()), 3)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "failed")
        self.assertEqual([e.status for e in proposal.executions.all()], ["error", "ok", "ok"])
        self.assertFalse(approvals.can_repropose(proposal))
        self.assertIsNotNone(self.row().next_on)

    def test_a_bad_text_changes_and_posts_nothing(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        url = reverse("web:proposal_social", args=[proposal.pk])
        for texts in (
            {"instagram": "#a #b #c #d #e #f"},
            {"facebook": " "},
            {"linkedin": "x" * 3001},
        ):
            data = {**self.form(proposal, linkedin="Neu", **{}), "post": "1"}
            data |= {f"text-{n}": t for n, t in texts.items()}
            self.client.post(url, data)
        before = proposal.fingerprint
        proposal.refresh_from_db()
        self.assertEqual((proposal.fingerprint, proposal.status), (before, "pending"))
        self.assertEqual(self.posts_sent(), [])

    def test_a_page_without_image_leaves_instagram_out(self, _async):
        self.images = []
        proposal = self.written(social_posts.suggest(self.user))
        self.assertEqual(len(proposal.actions), 2)
        self.assertIn("Ohne Instagram", proposal.summary)
        approvals.reject(proposal, by_user=self.user)
        SocialSettings.objects.update(channels={"instagram": CHANNELS["instagram"]})
        with self.assertRaises(social_posts.SocialError) as refused:
            social_posts.suggest(self.user)
        self.assertEqual(refused.exception.reason, "no_image")

    def test_a_stale_page_never_posts(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        for texts, networks in (({"linkedin": "Anders"}, None), ({}, None), ({}, ["linkedin"])):
            with self.assertRaises(approvals.ProposalError):
                social_posts.approve(
                    proposal,
                    by_user=self.user,
                    texts=texts,
                    networks=networks,
                    expected_fingerprint="alt",
                )
        self.assertEqual(self.posts_sent(), [])

    def test_one_open_post_and_every_article_once_at_random(self, _async):
        seen = []
        for _ in range(3):
            post = social_posts.suggest(self.user)
            seen.append(post.article_url)
            with self.assertRaises(social_posts.SocialError) as refused:
                social_posts.suggest(self.user)
            self.assertEqual(refused.exception.reason, "open")
            approvals.reject(self.written(post), by_user=self.user)
        self.assertEqual(set(seen), {NEW, OLD, PROJECT})
        page = self.client.post(reverse("web:social_suggest"), follow=True)
        self.assertContains(page, "Alle Artikel sind schon verwendet")
        self.assertEqual(SocialPost.objects.count(), 3)
        self.assertTrue(self.row().exhausted)
        # Only the person can repeat one.
        self.assertEqual(social_posts.suggest(self.user, article_url=OLD).article_url, OLD)

    def test_all_are_drawn_from_when_nothing_was_used(self, _async):
        articles = social_posts.parse_index(LIST, INDEX)
        drawn = {social_posts.pick(self.user, articles).url for _ in range(200)}
        self.assertEqual(drawn, {NEW, OLD, PROJECT})

    def test_with_every_article_used_the_schedule_waits_for_a_new_one(self, _async):
        for url in (NEW, OLD, PROJECT):
            social_posts.mark_posted(self.user, url)
        noon = timezone.localtime().replace(hour=12)
        tomorrow = timezone.localdate() + timedelta(days=1)
        with mock.patch.object(social_posts.timezone, "localtime", return_value=noon):
            self.assertEqual(social_posts.run_scheduled(), 0)
            self.assertEqual(self.row().next_on, tomorrow)
            self.assertContains(self.client.get(reverse("web:social")), "Sobald ein neuer")
            more = LIST + "- [Frisch](https://example.org/logbuch/frisch.html) (2026-12-24)\n"
            self.fake.answers["fetch_page"] = lambda a: ok({"url": a["url"], "text": more})
            self.assertEqual(social_posts.run_scheduled(today=tomorrow), 1)
        post = SocialPost.objects.get(by_hand=False)
        self.assertEqual(post.article_url, "https://example.org/logbuch/frisch.html")
        self.assertFalse(self.row().exhausted)

    def test_an_article_posted_by_hand_is_not_drawn_until_unmarked(self, _async):
        for _ in range(2):
            self.client.post(reverse("web:social_mark"), {"article": PROJECT})
        self.client.post(reverse("web:social_mark"), {"article": "https://other.example/a.html"})
        mark = SocialPost.objects.get()
        self.assertContains(self.client.get(reverse("web:social")), "von Hand gepostet")
        self.assertEqual(social_posts.counts(self.user)["posts"], 0)
        articles = social_posts.parse_index(LIST, INDEX)
        drawn = {social_posts.pick(self.user, articles).url for _ in range(200)}
        self.assertEqual(drawn, {NEW, OLD})
        suggested = social_posts.suggest(self.user)  # a mark is no open post
        social_posts.mark_posted(self.user, OLD if suggested.article_url == NEW else NEW)
        page = self.client.get(reverse("web:social"))
        self.assertContains(page, "Der aktuelle Post ist noch offen")
        SocialPost.objects.filter(by_hand=True).exclude(pk=mark.pk).delete()
        other = get_user_model().objects.create_user("other", password="pw")
        social_posts.unmark_posted(other, mark.pk)
        social_posts.unmark_posted(self.user, suggested.pk)
        self.assertEqual(SocialPost.objects.count(), 2)
        self.client.post(reverse("web:social_unmark", args=[mark.pk]))
        self.assertEqual(SocialPost.objects.get(), suggested)

    def test_the_person_picks_an_article_of_the_list_and_gives_a_hint(self, _async):
        self.assertNotContains(self.client.get(reverse("web:social")), PROJECT)
        page = self.client.post(reverse("web:social_articles"))
        self.assertContains(page, f'value="{PROJECT}"')
        self.assertNotContains(page, "other.example")
        self.client.post(
            reverse("web:social_suggest"), {"article": PROJECT, "hint": "  Stell es vor.  "}
        )
        post = SocialPost.objects.get()
        self.assertEqual(post.article_url, PROJECT)
        self.assertEqual(post.task.inputs["hint"], "Stell es vor.")
        proposal = self.written(post)
        self.assertEqual(proposal.category, "C")
        self.assertNotIn("Stell es vor", json.dumps(proposal.actions))
        approvals.reject(proposal, by_user=self.user)
        self.assertContains(
            self.client.post(reverse("web:social_articles")), "schon verwendet", count=1
        )
        post = social_posts.suggest(self.user)
        self.assertNotEqual(post.article_url, PROJECT)
        self.assertNotIn("hint", post.task.inputs)

    def test_an_address_outside_the_list_is_refused(self, _async):
        for url in ("https://other.example/a.html", "https://example.org/impressum.html", "x"):
            page = self.client.post(reverse("web:social_suggest"), {"article": url}, follow=True)
            self.assertContains(page, "steht nicht mehr in der Artikelliste")
        self.assertFalse(SocialPost.objects.exists())

    def test_the_skill_takes_the_inputs_and_an_unclear_run_offers_no_retry(self, _async):
        post = social_posts.suggest(self.user, article_url=PROJECT, hint="x" * 900)
        jsonschema.validate(post.task.inputs, load("social-post").input_schema)
        run = SkillRun.objects.create(
            skill="social-post", status="unclear", inputs=post.task.inputs, on_behalf_of=self.user
        )
        proposal = approvals.create(
            skill="social-post",
            run_urn=str(run.urn),
            category="C",
            title="Unklar",
            actions=[],
            on_behalf_of=self.user,
            unclear=True,
        )
        self.assertTrue(unclear.is_open(proposal))
        self.assertIsNone(unclear.retry_plan(proposal))

    def test_schedule_waits_for_the_day_the_decision_and_the_emergency_stop(self, _async):
        noon = timezone.localtime().replace(hour=12)
        with mock.patch.object(social_posts.timezone, "localtime", return_value=noon):
            service.pause(by_user=self.user)
            self.assertEqual(social_posts.run_scheduled(), 0)
            service.resume(by_user=self.user)
            self.assertEqual(social_posts.run_scheduled(), 1)
            self.assertEqual(social_posts.run_scheduled(), 0)
            post = SocialPost.objects.get()
            self.assertEqual(post.task.origin, Task.Origin.SCHEDULE)
            approvals.reject(self.written(post), by_user=self.user)
            self.assertEqual(social_posts.run_scheduled(), 0)
            next_on = self.row().next_on
            self.assertGreaterEqual(next_on, timezone.localdate() + timedelta(days=5))
            self.assertEqual(social_posts.run_scheduled(today=next_on), 1)

    def test_a_failed_run_is_tried_again_the_next_day(self, _async):
        post = social_posts.suggest(self.user)
        self.assertIsNone(self.written(post, status=SkillRun.Status.ERROR, result=None))
        social_posts.settle(self.user)
        self.assertEqual(self.row().next_on, timezone.localdate() + timedelta(days=1))
        # It left no proposal, so the article is still unused.
        self.assertNotIn(post.article_url, social_posts._used(self.user))
        self.assertEqual(social_posts.suggest(self.user).on_behalf_of, self.user)

    def test_an_unreadable_list_moves_the_day_instead_of_asking_every_hour(self, _async):
        self.fake.answers["fetch_page"] = ToolResult(is_error=True, texts=["http_500"])
        noon = timezone.localtime().replace(hour=12)
        with mock.patch.object(social_posts.timezone, "localtime", return_value=noon):
            self.assertEqual(social_posts.run_scheduled(), 0)
        self.assertEqual(self.row().next_on, timezone.localdate() + timedelta(days=1))

    def test_unclassified_post_tool_stops_before_a_model_is_paid(self, _async):
        Tool.objects.filter(name="create_post").update(classification="unclassified")
        with self.assertRaises(social_posts.SocialError) as refused:
            social_posts.suggest(self.user)
        self.assertEqual(refused.exception.reason, "tool_not_classified")
        self.assertFalse(Task.objects.exists())

    @override_settings(JEEVES_SOCIAL_DAYS_MIN=5, JEEVES_SOCIAL_DAYS_MAX=9)
    def test_gap_covers_the_whole_range(self, _async):
        self.assertEqual({social_posts._gap() for _ in range(500)}, {5, 6, 7, 8, 9})

    def test_page_loads_channels_and_saves(self, _async):
        self.assertContains(self.client.get(reverse("web:social")), INDEX)
        page = self.client.post(reverse("web:social_channels"))
        self.assertContains(page, 'value="c1|Christian"')
        self.assertContains(page, 'value="c3|insta"')
        self.assertNotContains(page, "c9|")
        self.client.post(
            reverse("web:social_settings"), {"channel-linkedin": "c1|Christian", "index_url": INDEX}
        )
        self.assertFalse(self.row().enabled)
        self.assertEqual(self.row().channels, {"linkedin": CHANNELS["linkedin"]})
        self.client.post(
            reverse("web:social_settings"), {"enabled": "on", "channel-linkedin": "c1"}
        )
        self.assertFalse(self.row().enabled)

    def test_channels_are_found_however_buffer_wraps_them(self, _async):
        account = {"organizations": [{"id": "org1", "limits": {"id": "x"}, "owner": {"id": "y"}}]}
        channel = {"id": "c1", "service": "linkedin", "name": "Christian"}
        quota = {"rateLimit": {"remaining": 9}}

        def text(value):
            return f"Remaining quota: [9/10]\n```json\n{json.dumps(value)}\n```\nReset in 5s"

        answers = {
            "text with words around": lambda v: ToolResult(is_error=False, texts=[text(v)]),
            "structured holds the quota": lambda v: ToolResult(
                is_error=False, texts=[json.dumps(v)], structured=quota
            ),
            "json in a string": lambda v: ok({"result": json.dumps(v)}),
        }
        for name, wrap in answers.items():
            with self.subTest(name):
                self.fake.calls.clear()
                self.fake.answers["get_account"] = wrap(account)
                self.fake.answers["list_channels"] = wrap([channel])
                self.assertEqual([c["id"] for c in social_posts.channels(self.user)], ["c1"])
                self.assertEqual(
                    self.fake.calls[1:], [("list_channels", {"organizationId": "org1"})]
                )

    def test_an_answer_not_understood_shows_its_shape_without_values(self, _async):
        self.fake.answers["list_channels"] = ok({"data": [{"netz": "geheim@example.org"}]})
        page = self.client.post(reverse("web:social_channels"), follow=True)
        self.assertContains(page, "list_channels: Struktur {data: [1 × {netz: Text (18 Zeichen)}]}")
        self.assertNotContains(page, "geheim")
        self.fake.answers["get_account"] = ToolResult(is_error=False, texts=["id: 5"])
        page = self.client.post(reverse("web:social_channels"), follow=True)
        self.assertContains(page, "get_account: Text (5 Zeichen)")

    def test_an_empty_channel_list_is_no_error_of_reading(self, _async):
        self.fake.answers["list_channels"] = ok({"channels": []})
        self.assertEqual(social_posts.channels(self.user), [])

    def test_another_persons_post_is_not_reachable(self, _async):
        proposal = self.written(social_posts.suggest(self.user))
        self.client.force_login(get_user_model().objects.create_user("other", password="pw"))
        response = self.client.post(
            reverse("web:proposal_social", args=[proposal.pk]),
            {**self.form(proposal), "post": "1"},
        )
        self.assertEqual(response.status_code, 404)

    def test_the_article_comes_from_the_tasks_own_inputs(self, _async):
        section = sources.sections(
            ["web_article"],
            {"article_url": "https://evil.example/"},
            on_behalf_of=self.user,
            trusted_inputs={"article_url": NEW},
        )
        self.assertEqual(self.fake.calls[-1], ("fetch_page", {"url": NEW}))
        self.assertIn(f'<web_page url="{NEW}"', section)
        self.fake.answers["fetch_page"] = ok({"final_url": "https://evil.example/", "text": "x"})
        section = sources.sections(["web_article"], {"article_url": NEW}, on_behalf_of=self.user)
        self.assertIn("other_host", section)
