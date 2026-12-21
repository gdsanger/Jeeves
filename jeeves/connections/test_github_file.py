import base64
from unittest.mock import Mock

import httpx
from django.test import SimpleTestCase

from jeeves.connections.github import GitHubClient, GitHubError
from jeeves.connections.models import Connection

REPO = "gdsanger/Jeeves"


def envelope(raw=b"# Roadmap\n", **changes):
    data = {
        "type": "file",
        "encoding": "base64",
        "path": "docs/roadmap.md",
        "size": len(raw),
        "content": base64.encodebytes(raw).decode(),
    }
    return {**data, **changes}


class FileTextTests(SimpleTestCase):
    def github_client(self, handler):
        connection = Mock(kind=Connection.Kind.GITHUB, has_secret=True)
        connection.get_secret.return_value = "token"
        http = httpx.Client(transport=httpx.MockTransport(handler))
        return GitHubClient(connection, http)

    def read(self, response, **kwargs):
        seen = []

        def handler(request):
            seen.append(request)
            return response if isinstance(response, httpx.Response) else response(request)

        client = self.github_client(handler)
        try:
            return client.file_text(REPO, "docs/roadmap.md", ref="main", **kwargs), seen
        finally:
            client.http.close()

    def error(self, response, **kwargs):
        with self.assertRaises(GitHubError) as ctx:
            self.read(response, **kwargs)
        return ctx.exception.reason

    def test_fixed_get_path_and_ref(self):
        text, seen = self.read(httpx.Response(200, json=envelope("Grüße\n".encode())))
        self.assertEqual(text, "Grüße\n")
        (request,) = seen
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, f"/repos/{REPO}/contents/docs/roadmap.md")
        self.assertEqual(dict(request.url.params), {"ref": "main"})
        self.assertEqual(request.headers["authorization"], "Bearer token")

    def test_missing_and_refused_files(self):
        self.assertEqual(self.error(httpx.Response(404, json={})), "not_found")
        self.assertEqual(self.error(httpx.Response(403, json={})), "forbidden")
        self.assertEqual(self.error(httpx.Response(500, json={})), "http_error")

    def test_unreachable(self):
        def refuse(request):
            raise httpx.ConnectError("down")

        self.assertEqual(self.error(refuse), "unreachable")

    def test_malformed_answers(self):
        for body in (
            [],
            envelope(type="dir"),
            envelope(encoding="none", content=""),
            envelope(path="docs/other.md"),
            envelope(content="@@@not base64@@@"),
            envelope(content=None),
            envelope(size="10"),
            envelope(b"\xff\xfe"),
        ):
            with self.subTest(body=str(body)[:60]):
                self.assertEqual(self.error(httpx.Response(200, json=body)), "bad_response")
        self.assertEqual(self.error(httpx.Response(200, content=b"not json")), "bad_response")

    def test_decoded_size_is_bounded(self):
        raw = b"x" * 100
        self.assertEqual(
            self.error(httpx.Response(200, json=envelope(raw)), max_bytes=99), "too_large"
        )
        # A lying size field does not help: the decoded bytes are counted too.
        lying = envelope(raw, size=1)
        self.assertEqual(self.error(httpx.Response(200, json=lying), max_bytes=99), "too_large")
        self.assertEqual(
            self.read(httpx.Response(200, json=envelope(raw)), max_bytes=100)[0], "x" * 100
        )

    def test_response_is_cut_off_while_streaming(self):
        chunks = []

        def body():
            for _ in range(100):
                chunks.append(1)
                yield b"x" * 1024

        self.assertEqual(
            self.error(httpx.Response(200, content=body()), max_bytes=1024), "too_large"
        )
        self.assertLess(len(chunks), 100)

    def test_other_inputs_never_leave(self):
        client = self.github_client(lambda request: httpx.Response(200, json=envelope()))
        for repo, path, ref in (
            ("nonsense", "docs/roadmap.md", "main"),
            (REPO, "../secret", "main"),
            (REPO, "docs/roadmap.md", "main&x=1"),
        ):
            with self.subTest(repo=repo, path=path, ref=ref), self.assertRaises(GitHubError) as ctx:
                client.file_text(repo, path, ref=ref)
            self.assertEqual(ctx.exception.reason, "bad_target")

    def test_repository_visibility(self):
        client = self.github_client(
            lambda request: httpx.Response(200, json={"full_name": REPO, "private": False})
        )
        self.assertIs(client.repository(REPO)["private"], False)
        other = self.github_client(
            lambda request: httpx.Response(200, json={"full_name": "x/y", "private": False})
        )
        with self.assertRaises(GitHubError):
            other.repository(REPO)
