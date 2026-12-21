"""GitHub wiki pages and issues as context sources (ADR 0105)."""

import base64
import hashlib
from urllib.parse import parse_qs

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.audit.models import AuditEntry
from jeeves.connections.github import GitHubClient, GitHubError
from jeeves.connections.models import Connection
from jeeves.context import github, service
from jeeves.context.models import Source, SyncState

KEY = Fernet.generate_key().decode()


def sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


class FakeGitHub:
    """Serves the reading endpoints the sync uses from in-memory repositories."""

    def __init__(self):
        self.files: dict[str, dict[str, str]] = {}  # repo -> path -> text
        self.issues: dict[str, list[dict]] = {}
        self.comments: dict[tuple[str, int], list[dict]] = {}
        self.requests: list[httpx.Request] = []
        self.fail: set[str] = set()
        self.visible: list[dict] = []

    def client(self, connection) -> GitHubClient:
        return GitHubClient(connection, http=httpx.Client(transport=httpx.MockTransport(self)))

    def blobs(self) -> int:
        return sum("/git/blobs/" in r.url.path for r in self.requests)

    def comment_calls(self) -> int:
        return sum(r.url.path.endswith("/comments") for r in self.requests)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        if request.url.path == "/user/repos":
            if getattr(self, "fail_listing", False):
                return httpx.Response(500)
            return httpx.Response(200, json=self.visible)
        parts = request.url.path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if repo in self.fail:
            return httpx.Response(403, json={"message": "no"})
        rest = parts[4:]
        if rest[:1] == ["contents"]:
            folder = "/".join(rest[1:])
            files = self.files.get(repo, {})
            entries, dirs = [], set()
            for path, text in files.items():
                if not path.startswith(folder + "/"):
                    continue
                tail = path[len(folder) + 1 :]
                if "/" in tail:
                    sub = tail.split("/", 1)[0]
                    if sub not in dirs:
                        dirs.add(sub)
                        entries.append({"name": sub, "path": f"{folder}/{sub}", "type": "dir"})
                    continue
                entries.append(
                    {
                        "name": tail,
                        "path": path,
                        "type": "file",
                        "sha": sha(text),
                        "html_url": f"https://github.com/{repo}/blob/main/{path}",
                    }
                )
            if not entries:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=entries)
        if rest[:2] == ["git", "blobs"]:
            for text in self.files.get(repo, {}).values():
                if sha(text) == rest[2]:
                    content = base64.b64encode(text.encode()).decode()
                    return httpx.Response(200, json={"encoding": "base64", "content": content})
            return httpx.Response(404)
        if rest == ["issues"]:
            query = parse_qs(request.url.query.decode())
            assert query["direction"] == ["asc"] and query["state"] == ["all"]
            since = query.get("since", [""])[0]
            rows = sorted(self.issues.get(repo, []), key=lambda i: i["updated_at"])
            rows = [i for i in rows if not since or i["updated_at"] >= since]
            return httpx.Response(200, json=rows)
        if rest[0] == "issues" and rest[-1] == "comments":
            return httpx.Response(200, json=self.comments.get((repo, int(rest[1])), []))
        return httpx.Response(404)


def issue(number, updated, *, title="Fehler", body="Text", state="open", comments=0, pr=False):
    row = {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": "bug"}],
        "user": {"login": "gdsanger"},
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": updated,
        "comments": comments,
        "html_url": f"https://github.com/gdsanger/Kalle/issues/{number}",
    }
    if pr:
        row["pull_request"] = {"url": "x"}
    return row


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class GitHubSyncTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="GitHub",
            slug="github",
            kind="github",
            config={"contexts": ["perculasoft"], "repos": ["gdsanger/Kalle"]},
        )
        self.conn.set_secret("tok")
        self.conn.save()
        self.gh = FakeGitHub()
        self.gh.files["gdsanger/Kalle"] = {
            "docs/wiki/Home.md": "# Kalle\n\nÜberblick über das Projekt Kalle.",
            "docs/wiki/Betrieb/Deployment.md": "Deployment per Docker auf der Box.",
            "docs/wiki/_Sidebar.md": "Navigation",
            "docs/wiki/logo.png": "png",
            "README.md": "nicht im Wiki",
        }

    def sync(self, **kw):
        return github.sync(self.conn, client=self.gh.client(self.conn), **kw)

    def test_wiki_pages_are_indexed_with_their_wiki_link(self):
        state = self.sync()
        home = Source.objects.get(urn="github:wiki:gdsanger:Kalle:Home.md")
        self.assertEqual(home.kind, "github_wiki")
        self.assertEqual(home.title, "Kalle Wiki: Kalle")
        self.assertEqual(home.contexts, ["perculasoft"])
        self.assertEqual(home.metadata["url"], "https://github.com/gdsanger/Kalle/wiki")
        self.assertEqual(home.status, Source.Status.KEYWORDS_ONLY)  # embeddings follow later
        nested = Source.objects.get(urn="github:wiki:gdsanger:Kalle:Betrieb:Deployment.md")
        self.assertEqual(nested.title, "Kalle Wiki: Deployment")
        self.assertEqual(
            nested.metadata["url"], "https://github.com/gdsanger/Kalle/wiki/Deployment"
        )
        self.assertEqual(
            Source.objects.filter(kind="github_wiki").count(), 2
        )  # no _Sidebar, no image, nothing outside docs/wiki
        self.assertEqual(state.error_type, "")
        self.assertIn("Docker", service.text_for(nested.urn))
        self.assertTrue(service.search("Deployment Docker"))

    def test_source_page_opens_for_wiki_pages_and_issues(self):
        from django.urls import reverse

        self.gh.issues["gdsanger/Kalle"] = [issue(1, "2026-12-02T10:00:00Z", body="**fett**")]
        self.sync()
        self.client.force_login(get_user_model().objects.get(username="christian"))
        for urn in (
            "github:wiki:gdsanger:Kalle:Betrieb:Deployment.md",
            "github:issue:gdsanger:Kalle:1",
        ):
            page = self.client.get(reverse("web:source", args=[urn]))
            self.assertEqual(page.status_code, 200, urn)
        self.assertContains(page, "<strong>fett</strong>", html=False)  # Markdown, escaped first
        self.assertContains(page, "GitHub-Issue")

    def test_unchanged_pages_are_not_fetched_again_and_gone_pages_are_removed(self):
        self.sync()
        fetched = self.gh.blobs()
        self.sync()
        self.assertEqual(self.gh.blobs(), fetched)
        del self.gh.files["gdsanger/Kalle"]["docs/wiki/Betrieb/Deployment.md"]
        self.gh.files["gdsanger/Kalle"]["docs/wiki/Home.md"] = "# Kalle\n\nNeu."
        self.sync()
        self.assertEqual(self.gh.blobs(), fetched + 1)
        self.assertFalse(Source.objects.filter(urn__contains="Deployment").exists())
        self.assertIn("Neu.", service.text_for("github:wiki:gdsanger:Kalle:Home.md"))

    def test_a_repository_without_wiki_folder_is_fine(self):
        self.gh.files["gdsanger/Kalle"] = {}
        state = self.sync()
        self.assertEqual(state.error_type, "")
        self.assertFalse(Source.objects.exists())

    def test_issues_with_comments_are_indexed_pull_requests_are_not(self):
        self.gh.issues["gdsanger/Kalle"] = [
            issue(1, "2026-12-02T10:00:00Z", title="Login hängt", comments=1),
            issue(2, "2026-12-03T10:00:00Z", pr=True),
            issue(3, "2026-12-04T10:00:00Z", title="Alt", state="closed"),
        ]
        self.gh.comments[("gdsanger/Kalle", 1)] = [
            {
                "user": {"login": "claude"},
                "created_at": "2026-12-02T11:00:00Z",
                "body": "Ursache: Cache",
            }
        ]
        state = self.sync()
        one = Source.objects.get(urn="github:issue:gdsanger:Kalle:1")
        self.assertEqual(one.kind, "github_issue")
        self.assertEqual(one.title, "Kalle #1: Login hängt")
        self.assertEqual(one.metadata["state"], "open")
        self.assertEqual(one.metadata["labels"], ["bug"])
        text = service.text_for(one.urn)
        self.assertIn("Kommentar von claude", text)
        self.assertIn("Ursache: Cache", text)
        self.assertIn("Offen", text)
        self.assertFalse(Source.objects.filter(urn="github:issue:gdsanger:Kalle:2").exists())
        closed = Source.objects.get(urn="github:issue:gdsanger:Kalle:3")
        self.assertEqual(closed.metadata["state"], "closed")
        self.assertEqual(state.cursors, {"gdsanger/Kalle": "2026-12-04T10:00:00Z"})
        self.assertEqual(state.documents, 4)  # two wiki pages, two issues

    def test_incremental_sync_reads_from_the_cursor_and_skips_unchanged_comments(self):
        self.gh.issues["gdsanger/Kalle"] = [issue(1, "2026-12-02T10:00:00Z", comments=1)]
        self.sync()
        calls = self.gh.comment_calls()
        self.gh.issues["gdsanger/Kalle"].append(issue(4, "2026-12-05T10:00:00Z", title="Neu"))
        self.sync()
        listed = [r for r in self.gh.requests if r.url.path.endswith("/issues")][-1]
        self.assertIn("since=2026-12-02T10", str(listed.url))
        self.assertEqual(self.gh.comment_calls(), calls)  # issue 1 unchanged
        self.assertTrue(Source.objects.filter(urn="github:issue:gdsanger:Kalle:4").exists())

    def test_a_run_out_of_time_continues_where_it_stopped(self):
        self.gh.files["gdsanger/Kalle"] = {}
        self.gh.issues["gdsanger/Kalle"] = [issue(1, "2026-12-02T10:00:00Z")]
        state = self.sync(budget_seconds=0)
        self.assertFalse(Source.objects.exists())
        self.assertIsNone(state.last_full_at)
        self.assertTrue(
            AuditEntry.objects.filter(action="context.github_synced", details__out_of_time=True)
        )
        state = self.sync()
        self.assertTrue(Source.objects.filter(urn="github:issue:gdsanger:Kalle:1").exists())
        self.assertIsNotNone(state.last_full_at)

    def test_full_pass_removes_deleted_issues_and_unconfigured_repositories(self):
        self.gh.issues["gdsanger/Kalle"] = [
            issue(1, "2026-12-02T10:00:00Z"),
            issue(2, "2026-12-03T10:00:00Z"),
        ]
        self.sync()
        self.gh.issues["gdsanger/Kalle"].pop(0)
        self.sync()  # incremental: nothing noticed
        self.assertTrue(Source.objects.filter(urn="github:issue:gdsanger:Kalle:1").exists())
        self.sync(full=True)
        self.assertFalse(Source.objects.filter(urn="github:issue:gdsanger:Kalle:1").exists())
        self.conn.config = {"repos": [{"repo": "gdsanger/Other", "issues": False}]}
        self.conn.save()
        state = self.sync(full=True)
        self.assertFalse(Source.objects.filter(kind__in=github.KINDS).exists())
        self.assertEqual(state.cursors, {})

    def test_a_failed_repository_keeps_its_sources_and_others_sync(self):
        self.conn.config = {"repos": ["gdsanger/Kalle", "gdsanger/Zweit"]}
        self.conn.save()
        self.gh.files["gdsanger/Zweit"] = {"docs/wiki/Home.md": "Zweit"}
        self.sync()
        self.gh.fail.add("gdsanger/Kalle")
        self.gh.files["gdsanger/Zweit"]["docs/wiki/Home.md"] = "Zweit neu"
        state = self.sync(full=True)
        self.assertEqual(state.error_type, "forbidden")
        self.assertTrue(
            Source.objects.filter(urn__startswith="github:wiki:gdsanger:Kalle:").exists()
        )
        self.assertIn("neu", service.text_for("github:wiki:gdsanger:Zweit:Home.md"))
        entry = AuditEntry.objects.filter(action="context.github_synced").first()
        self.assertEqual(entry.outcome, AuditEntry.Outcome.FAILED)
        self.assertEqual(
            entry.details["errors"], [{"repo": "gdsanger/Kalle", "error_type": "forbidden"}]
        )

    def test_a_persons_labels_and_removal_win(self):
        self.sync()
        from django.utils import timezone

        urn = "github:wiki:gdsanger:Kalle:Betrieb:Deployment.md"
        Source.objects.filter(urn=urn).update(contexts=["privat"], contexts_set_at=timezone.now())
        self.gh.files["gdsanger/Kalle"]["docs/wiki/Betrieb/Deployment.md"] = "Neu per Podman."
        self.sync()
        self.assertEqual(Source.objects.get(urn=urn).contexts, ["privat"])
        self.assertIn("Podman", service.text_for(urn))
        urn = "github:wiki:gdsanger:Kalle:Home.md"
        Source.objects.filter(urn=urn).update(status=Source.Status.REMOVED)
        self.gh.files["gdsanger/Kalle"]["docs/wiki/Home.md"] = "geändert"
        fetched = self.gh.blobs()
        self.sync()
        self.assertEqual(self.gh.blobs(), fetched)  # a tombstone is not fetched again
        self.assertEqual(Source.objects.get(urn=urn).status, Source.Status.REMOVED)

    def test_entry_settings_per_repository(self):
        self.conn.config = {
            "contexts": ["perculasoft"],
            "repos": [
                {"repo": "gdsanger/Kalle", "contexts": ["privat"], "issues": False},
                {"repo": "../evil"},
                "kein repo",
            ],
        }
        self.conn.save()
        self.gh.issues["gdsanger/Kalle"] = [issue(1, "2026-12-02T10:00:00Z")]
        self.sync()
        self.assertEqual([r.repo for r in github.repos(self.conn)], ["gdsanger/Kalle"])
        self.assertFalse(Source.objects.filter(kind="github_issue").exists())
        self.assertEqual(
            Source.objects.get(urn="github:wiki:gdsanger:Kalle:Home.md").contexts,
            ["privat"],
        )

    def test_owner_wildcard_reads_every_visible_repository_of_that_owner(self):
        self.conn.config = {
            "contexts": ["perculasoft"],
            "repos": ["gdsanger/*", {"repo": "gdsanger/Zweit", "contexts": ["privat"]}],
        }
        self.conn.save()
        self.gh.visible = [
            {"full_name": "gdsanger/Kalle"},
            {"full_name": "gdsanger/Zweit"},
            {"full_name": "gdsanger/Alt", "archived": True},
            {"full_name": "fremd/Repo"},
        ]
        self.gh.files["gdsanger/Zweit"] = {"docs/wiki/Home.md": "Zweit"}
        self.gh.files["gdsanger/Alt"] = {"docs/wiki/Home.md": "Alt"}
        self.gh.files["fremd/Repo"] = {"docs/wiki/Home.md": "Fremd"}
        state = self.sync()
        self.assertEqual(state.error_type, "")
        repos = set(Source.objects.values_list("metadata__repo", flat=True))
        self.assertEqual(repos, {"gdsanger/Kalle", "gdsanger/Zweit"})
        self.assertEqual(
            Source.objects.get(urn="github:wiki:gdsanger:Kalle:Home.md").contexts, ["perculasoft"]
        )
        self.assertEqual(
            Source.objects.get(urn="github:wiki:gdsanger:Zweit:Home.md").contexts, ["privat"]
        )
        # A repository the token no longer sees leaves with the next full pass.
        self.gh.visible = [{"full_name": "gdsanger/Zweit"}]
        self.sync(full=True)
        repos = set(Source.objects.values_list("metadata__repo", flat=True))
        self.assertEqual(repos, {"gdsanger/Zweit"})
        # A failed listing removes nothing.
        self.gh.visible = None
        self.gh.fail_listing = True
        state = self.sync(full=True)
        self.assertEqual(state.error_type, "http_error")
        self.assertTrue(Source.objects.filter(metadata__repo="gdsanger/Zweit").exists())

    def test_sync_github_leaves_a_connection_without_repos_alone(self):
        self.conn.config = {}
        self.conn.save()
        self.assertEqual(service.sync_github(), 0)
        self.assertFalse(SyncState.objects.exists())


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class GitHubClientTests(TestCase):
    def make(self, handler):
        conn = Connection(name="GitHub", slug="github", kind="github")
        conn.set_secret("tok")
        return GitHubClient(conn, http=httpx.Client(transport=httpx.MockTransport(handler)))

    def test_only_reading_paths_are_sent(self):
        sent = []
        client = self.make(lambda r: sent.append(r) or httpx.Response(200, json={}))
        for path in (
            "/repos/a/b/issues/1/lock",
            # The pull request list is readable since ADR 0139 (GET only, see the next test).
            "/repos/a/b/pulls/1/reviews",
            "/repos/a/b/pulls/1/merge",
            "/user/keys",
            "/repos/a/b/git/refs",
            "/repos/a/b/issues/1/labels",
        ):
            with self.assertRaises(GitHubError) as ctx:
                client.get(path)
            self.assertEqual(ctx.exception.reason, "not_read_only")
        self.assertEqual(sent, [])

    def test_a_single_issue_or_pull_request_is_read(self):
        sent = []
        client = self.make(lambda r: sent.append(r) or httpx.Response(200, json={"number": 7}))
        self.assertEqual(client.issue("a/b", 7)["number"], 7)
        self.assertEqual(client.pull_request("a/b", 7)["number"], 7)
        self.assertEqual([r.url.path for r in sent], ["/repos/a/b/issues/7", "/repos/a/b/pulls/7"])
        self.assertTrue(all(r.method == "GET" for r in sent))

    def test_get_sends_the_token_only_in_the_header(self):
        sent = []
        client = self.make(lambda r: sent.append(r) or httpx.Response(200, json={}))
        client.get("/repos/a/b")
        self.assertEqual(sent[0].method, "GET")
        self.assertEqual(sent[0].headers["Authorization"], "Bearer tok")
        self.assertNotIn("tok", str(sent[0].url))

    def test_a_connection_without_token_or_of_another_kind_is_refused(self):
        with self.assertRaises(GitHubError):
            GitHubClient(Connection(name="x", slug="x", kind="github"))
        with self.assertRaises(GitHubError):
            GitHubClient(Connection(name="x", slug="x", kind="outline"))


class GitHubSyncFitsTheClusterTimeoutContract(SimpleTestCase):
    """The GitHub sync runs with the short cluster timeout; its budget plus one request must end
    before it, or the job is killed and never moves its cursor (ADR 0105)."""

    def test_budget_plus_one_request_fits(self):
        from django.conf import settings

        self.assertLess(
            settings.JEEVES_GITHUB_SYNC_BUDGET_SECONDS + settings.JEEVES_GITHUB_HTTP_TIMEOUT,
            settings.Q_CLUSTER["timeout"],
        )


class GitHubSourcesAreReadOnlyContract(SimpleTestCase):
    """GitHub is read for the context only through ``GitHubClient.get`` (CLAUDE.md, ADR 0105)."""

    def test_client_has_no_writing_verb(self):
        import inspect

        from jeeves.connections import github as module

        source = inspect.getsource(module)
        for verb in (".post(", ".put(", ".patch(", ".delete("):
            self.assertNotIn(verb, source)
