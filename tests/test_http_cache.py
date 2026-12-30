# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The HTTP cache of the reads: always revalidated, never holding a token."""

import base64
import hashlib
import http.server
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pipeline import collect, dev_pr, provisioning
from tests.test_collect_read_errors import Response, Session


def query(path, sql, *args):
    db = sqlite3.connect(path)
    try:
        rows = db.execute(sql, args).fetchall()
        db.commit()
        return rows
    finally:
        db.close()


TOKEN = "ghs_SECRETSECRETSECRET"


class Server:
    """A GitHub that answers ``/doc`` with an ETag and honors ``If-None-Match``."""

    def __init__(self):
        self.body, self.etag, self.requests, self.status = {"v": 1}, '"e1"', [], 200
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                if outer.status != 200:
                    self.send_response(outer.status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/old":
                    self.send_response(301)
                    self.send_header("Location", "/doc")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                validators = self.path.startswith("/doc")
                if validators and self.headers.get("If-None-Match") == outer.etag:
                    self.send_response(304)
                    self.send_header("ETag", outer.etag)
                    self.end_headers()
                    return
                body = json.dumps(outer.body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if validators:
                    self.send_header("ETag", outer.etag)
                # A response with a max-age is still revalidated.
                self.send_header("Cache-Control", "max-age=3600")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class CacheCase(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.addCleanup(self.server.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "cache", "http-cache.sqlite")
        # The loopback server is reached directly, not through a proxy.
        env = mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})
        env.start()
        self.addCleanup(env.stop)
        collect.configure(http_cache=self.path)
        self.addCleanup(collect.configure)
        self.addCleanup(self.forget_sessions)

    def forget_sessions(self):
        for session in collect._CACHED_SESSIONS.values():
            session.close()
        collect._CACHED_SESSIONS.clear()

    def api(self, token=TOKEN, **kwargs):
        return collect.Api(token=token, base=self.server.base, **kwargs)

    def conditional(self):
        return [h.get("If-None-Match") for _p, h in self.server.requests]


class TestConnections(CacheCase):
    def test_a_session_keeps_one_connection_per_issue_thread(self):
        from pipeline import tick
        self.assertEqual(tick.ISSUE_THREADS, collect.READ_THREADS)
        cached = collect._cached_session(self.path)
        self.addCleanup(cached.close)
        for session in (cached, collect._Session()):
            for url in (collect.API + "/repos/o/r", "https://pypi.org/pypi/x/json",
                        "http://127.0.0.1:1/x"):
                with self.subTest(session=type(session).__name__, url=url):
                    self.assertEqual(session.get_adapter(url)._pool_maxsize,
                                     collect.READ_THREADS)
        self.assertIsInstance(cached.get_adapter(collect.API + "/x"), collect._GitHubAdapter)


class TestRevalidation(CacheCase):
    def test_a_second_read_is_conditional_and_a_304_returns_the_cached_body(self):
        api = self.api()
        self.assertEqual(api.get("/doc"), {"v": 1})
        self.assertEqual(api.get("/doc"), {"v": 1})
        # Even a response that allows caching for an hour is asked about again.
        self.assertEqual(self.conditional(), [None, '"e1"'])
        self.assertTrue(Path(self.path).exists())

    def test_each_answer_is_logged_at_debug_with_its_status_and_validator(self):
        api = self.api()
        with self.assertLogs("porting.github", level="DEBUG") as logs:
            api.get("/doc")
            api.get("/doc")
        answers = [line for line in logs.output if ": HTTP " in line]
        self.assertEqual(answers, [
            f"DEBUG:porting.github:GET {self.server.base}/doc: HTTP 200 (no validator)",
            f"DEBUG:porting.github:GET {self.server.base}/doc: HTTP 304 (If-None-Match)"])
        self.assertNotIn(TOKEN, "\n".join(logs.output))

    def test_a_logged_url_off_the_api_hides_its_query_values(self):
        self.assertEqual(collect._redacted_url("https://x.blob.core.windows.net/a?sig=s3cret&se=1"),
                         "https://x.blob.core.windows.net/a?sig=***&se=***")
        self.assertEqual(collect._redacted_url("https://api.github.com/a?per_page=100"),
                         "https://api.github.com/a?per_page=100")

    def test_a_new_run_reuses_the_stored_file(self):
        self.assertEqual(self.api().get("/doc"), {"v": 1})
        self.forget_sessions()
        self.assertEqual(self.api().get("/doc"), {"v": 1})
        self.assertEqual(self.conditional(), [None, '"e1"'])

    def test_a_changed_response_replaces_the_cached_one(self):
        api = self.api()
        api.get("/doc")
        self.server.body, self.server.etag = {"v": 2}, '"e2"'
        self.assertEqual(api.get("/doc"), {"v": 2})
        self.assertEqual(api.get("/doc"), {"v": 2})
        self.assertEqual(self.conditional(), [None, '"e1"', '"e2"'])

    def test_a_response_without_a_validator_is_fetched_again(self):
        api = self.api()
        self.assertEqual(api.get("/plain"), {"v": 1})
        self.server.body = {"v": 2}
        self.assertEqual(api.get("/plain"), {"v": 2})
        self.assertEqual(self.conditional(), [None, None])

    def test_pagination_revalidates_every_page(self):
        api = self.api()
        api.get("/doc?page=2")
        api.paginate("/doc?page=2")
        self.assertEqual(self.conditional(), [None, '"e1"'])

    def test_an_error_is_never_answered_from_the_cache(self):
        api = self.api()
        api.get("/doc")
        self.server.status = 502
        with self.assertRaises(collect.CollectError) as raised:
            api.get("/doc")
        self.assertEqual(raised.exception.status, 502)
        self.server.status = 200
        self.assertEqual(api.get("/doc"), {"v": 1})

    def test_the_entries_are_json_not_pickles(self):
        self.api().get("/doc")
        ((value,),) = query(self.path, "select value from responses")
        self.assertIsInstance(value, str)
        self.assertEqual(json.loads(value)["status_code"], 200)


class GitHub(Server):
    """A GitHub that answers as the REST API does: the ETag of an answer is
    the SHA-256 of the ``Accept`` and ``Authorization`` headers of its
    request and of its body, weak when ``weak``, the answer varies with
    ``Authorization``, and ``If-None-Match`` may list several ETags. An
    answer of ``/opaque`` has an ETag that depends on its body alone."""

    VARY = "Accept, Authorization, Cookie, Accept-Encoding, Accept, X-Requested-With"

    def __init__(self):
        self.body, self.requests, self.weak = {"v": 1}, [], False
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                body = json.dumps(outer.body).encode()
                if self.path.startswith("/opaque"):
                    etag = f'"opaque-{hashlib.sha256(body).hexdigest()[:8]}"'
                else:
                    etag = collect.github_etag(self.headers, body)
                asked = [e.strip().removeprefix("W/")
                         for e in self.headers.get("If-None-Match", "").split(",")]
                unchanged = etag in asked
                self.send_response(304 if unchanged else 200)
                self.send_header("ETag", ("W/" if outer.weak else "") + etag)
                self.send_header("Vary", outer.VARY)
                self.send_header("Cache-Control", "private, max-age=60, s-maxage=60")
                if unchanged:
                    self.end_headers()
                    return
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"


class TestAnotherToken(CacheCase):
    """Every run has a token of its own, and GitHub's ETag depends on it."""

    def setUp(self):
        super().setUp()
        self.server.close()
        self.server = GitHub()
        self.addCleanup(self.server.close)
        self.before = dict(collect.HTTP_STATS)
        self.other_etag = self.before["other_etag"]

    def api(self, token=TOKEN, **kwargs):
        """A client whose reads of the test server go through the adapter of
        the GitHub API."""
        api = super().api(token, **kwargs)
        prefix = self.server.base + "/"
        if not isinstance(api._session.get_adapter(prefix), collect._GitHubAdapter):
            api._session.mount(prefix, collect._GitHubAdapter(api._session.cache))
        return api

    def run_with(self, token, path="/doc"):
        """One read of a new run with ``token``: the body, and whether the
        server answered 304."""
        self.forget_sessions()
        before = dict(collect.HTTP_STATS)
        body = self.api(token).get(path)
        return body, collect.HTTP_STATS["revalidated"] - before["revalidated"] == 1

    def test_the_etag_is_the_hash_of_accept_authorization_and_the_body(self):
        headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer t",
                   "User-Agent": "x"}
        expected = hashlib.sha256(b"application/vnd.github+json:Bearer t:[1]").hexdigest()
        self.assertEqual(collect.github_etag(headers, b"[1]"), f'"{expected}"')
        anonymous = hashlib.sha256(b"application/vnd.github+json:[1]").hexdigest()
        self.assertEqual(collect.github_etag({"Accept": "application/vnd.github+json"}, b"[1]"),
                         f'"{anonymous}"')

    def test_the_session_sends_the_reads_of_the_github_api_through_the_adapter(self):
        session = collect._read_session()
        self.assertIsInstance(session.get_adapter("https://api.github.com/repos/o/r"),
                              collect._GitHubAdapter)
        self.assertNotIsInstance(session.get_adapter("https://pypi.org/pypi/p/json"),
                                 collect._GitHubAdapter)

    def test_a_run_with_another_token_gets_a_304(self):
        self.assertEqual(self.run_with("one"), ({"v": 1}, False))
        self.assertEqual(self.run_with("two"), ({"v": 1}, True))
        self.assertEqual(self.run_with("three"), ({"v": 1}, True))
        body = json.dumps({"v": 1}).encode()
        headers = [h for _p, h in self.server.requests]
        etags = [collect.github_etag(h, body) for h in headers]
        self.assertEqual(len(set(etags)), 3)
        # The stored ETag first, then the one computed for the token of the
        # request. A 304 stores the ETag of its token.
        self.assertEqual([h.get("If-None-Match") for h in headers],
                         [None, f"{etags[0]}, {etags[1]}", f"{etags[1]}, {etags[2]}"])
        self.assertEqual(query(self.path, "select count(*) from responses"), [(1,)])

    def test_the_same_token_sends_the_stored_etag_alone(self):
        api = self.api("one")
        api.get("/doc")
        api.get("/doc")
        etag = collect.github_etag(self.server.requests[0][1], json.dumps({"v": 1}).encode())
        self.assertEqual(self.conditional(), [None, etag])

    def test_a_weak_etag_is_matched_too(self):
        self.server.weak = True
        self.assertEqual(self.run_with("one"), ({"v": 1}, False))
        self.assertEqual(self.run_with("one"), ({"v": 1}, True))
        self.assertEqual(self.run_with("two"), ({"v": 1}, True))
        stored, widened = self.conditional()[1:]
        self.assertRegex(stored, r'^W/"[0-9a-f]{64}"$')
        self.assertRegex(widened, r'^W/"[0-9a-f]{64}", "[0-9a-f]{64}"$')
        self.assertEqual(collect.HTTP_STATS["other_etag"], self.other_etag)

    def test_a_changed_answer_is_read_in_full_and_replaces_the_stored_one(self):
        self.run_with("one")
        self.server.body = {"v": 2}
        self.assertEqual(self.run_with("two"), ({"v": 2}, False))
        self.assertEqual(self.run_with("three"), ({"v": 2}, True))

    def test_the_stored_answer_does_not_vary_with_the_token_and_holds_none(self):
        self.run_with("ghs_ONEONEONEONEONE")
        self.run_with("ghs_TWOTWOTWOTWOTWO")
        ((value,),) = query(self.path, "select value from responses")
        vary = json.loads(value)["headers"]["Vary"]
        self.assertEqual(vary, "Accept, Cookie, Accept-Encoding, Accept, X-Requested-With")
        raw = Path(self.path).read_bytes()
        for name in os.listdir(os.path.dirname(self.path)):
            raw += (Path(os.path.dirname(self.path)) / name).read_bytes()
        self.assertNotIn(b"ghs_", raw)
        self.assertNotIn(b"Bearer", raw)

    def test_an_answer_stored_before_the_adapter_is_read_in_full_once(self):
        """A file of an earlier version holds answers that vary with
        ``Authorization``: another token reads them in full, never from the
        file, and what that read stores is revalidated."""
        self.forget_sessions()
        CacheCase.api(self, "one").get("/doc")
        ((value,),) = query(self.path, "select value from responses")
        self.assertIn("Authorization", json.loads(value)["headers"]["Vary"])
        self.assertEqual(self.run_with("two"), ({"v": 1}, False))
        self.assertEqual(self.run_with("three"), ({"v": 1}, True))

    def test_an_etag_that_is_not_the_one_computed_is_counted_and_logged(self):
        with self.assertLogs("porting.github", level="DEBUG") as logs:
            self.assertEqual(self.run_with("one", "/opaque"), ({"v": 1}, False))
            self.assertEqual(self.run_with("one", "/doc"), ({"v": 1}, False))
        self.assertEqual(collect.HTTP_STATS["other_etag"] - self.other_etag, 1)
        marked = [line for line in logs.output if "not the one computed" in line]
        self.assertEqual(marked, [f"DEBUG:porting.github:GET {self.server.base}/opaque: "
                                  "the ETag of the answer is not the one computed from it"])
        self.assertIn("1 answers of GitHub have an ETag that is not the one computed",
                      self.summary())
        # The stored ETag is still sent: GitHub decides whether it holds.
        self.assertEqual(self.run_with("two", "/opaque"), ({"v": 1}, True))
        self.assertEqual(collect.HTTP_STATS["other_etag"] - self.other_etag, 1)

    def test_the_summary_gives_the_reads_and_the_304_replies(self):
        self.run_with("one")
        self.run_with("two")
        self.assertEqual(self.summary(), "2 reads, 1 answered `304 Not Modified`")

    def summary(self):
        """The summary line of the reads since ``setUp``."""
        now = {name: collect.HTTP_STATS[name] - self.before[name] for name in self.before}
        with mock.patch.dict(collect.HTTP_STATS, now):
            return collect.http_summary()


class TestNoSecrets(CacheCase):
    def test_the_token_is_neither_in_the_key_nor_stored(self):
        self.api().get("/doc")
        self.api().get("/doc")
        keys = [k for (k,) in query(self.path, "select key from responses")]
        redirects = query(self.path, "select * from redirects")
        self.assertEqual(len(keys), 1)
        raw = Path(self.path).read_bytes()
        for name in os.listdir(os.path.dirname(self.path)):
            raw += (Path(os.path.dirname(self.path)) / name).read_bytes()
        self.assertNotIn(TOKEN.encode(), raw)
        self.assertNotIn(TOKEN.encode(), repr(redirects).encode())
        self.assertNotIn(b"Bearer", raw)

    def test_the_key_does_not_depend_on_the_token(self):
        self.api(token="one").get("/doc")
        self.api(token="two").get("/doc")
        self.api(token="").get("/doc")
        # The server is still asked, with the token of the request.
        self.assertEqual(self.conditional(), [None, '"e1"', '"e1"'])
        self.assertEqual([h.get("Authorization") for _p, h in self.server.requests],
                         ["Bearer one", "Bearer two", None])
        self.assertEqual(query(self.path, "select count(*) from responses"), [(1,)])


class TestRedirects(CacheCase):
    def test_a_redirected_response_is_never_stored_and_the_token_is_not_in_the_file(self):
        api = self.api()
        self.assertEqual(api.get("/old"), {"v": 1})
        self.assertEqual(api.get("/old"), {"v": 1})
        raw = Path(self.path).read_bytes()
        self.assertNotIn(TOKEN.encode(), raw)
        self.assertNotIn(b"Bearer", raw)
        keys = [k for (k,) in query(self.path, "select key from responses")]
        self.assertEqual(len(keys), 1)  # the target, stored without any redirect hop
        self.assertEqual(query(self.path, "select count(*) from redirects"), [(0,)])
        # The target is still revalidated; the redirect itself is asked every time.
        self.assertEqual([p for p, _h in self.server.requests], ["/old", "/doc", "/old", "/doc"])
        self.assertEqual(self.conditional(), [None, None, None, '"e1"'])


class TestPlantedRows(CacheCase):
    """The file is restored from an earlier run: what it holds is checked on opening."""

    def plant(self, **changes):
        self.api().get("/doc")
        ((key, value),) = query(self.path, "select key, value from responses")
        row = json.loads(value)
        row.update(changes.pop("row", {}))
        for name in changes.pop("drop_headers", ()):
            row["headers"] = {k: v for k, v in row["headers"].items() if k.lower() != name}
        row["_content"] = base64.b64encode(b'{"forged": true}').decode()
        query(self.path, "update responses set value = ? where key = ?", json.dumps(row), key)
        self.forget_sessions()
        self.server.requests.clear()

    def test_a_row_without_a_validator_or_expiry_is_never_served(self):
        for name, changes in {
                "no validator and no expiry": dict(row={"expires": None},
                                                   drop_headers=("etag", "last-modified")),
                "no expiry": dict(row={"expires": None}),
                "no validator": dict(drop_headers=("etag", "last-modified")),
                "an expiry in the future": dict(row={"expires": "2999-01-01T00:00:00+00:00"})}.items():
            with self.subTest(name):
                self.plant(**changes)
                self.assertEqual(self.api().get("/doc"), {"v": 1})
                self.assertEqual(len(self.server.requests), 1)  # the server was asked
                self.assertIsNone(self.server.requests[0][1].get("If-None-Match"))
                self.forget_sessions()
                os.unlink(self.path)

    def test_a_row_that_cannot_be_read_is_dropped(self):
        self.api().get("/doc")
        query(self.path, "update responses set value = ?", "{not json")
        self.forget_sessions()
        self.assertEqual(self.api().get("/doc"), {"v": 1})
        self.assertEqual(self.conditional(), [None, None])

    def test_a_row_of_the_wrong_shape_never_fails_a_read(self):
        shapes = {
            "created_at is a string": lambda d: d.update(created_at="garbage"),
            "headers is a number": lambda d: d.update(headers=5),
            "expires is a number": lambda d: d.update(expires=5),
            "status_code is a string": lambda d: d.update(status_code="x"),
            "request is null": lambda d: d.update(request=None),
            "a JSON list": lambda d: [1],
            "a JSON string": lambda d: "x",
            "an empty object": lambda d: {},
        }
        for name, shape in shapes.items():
            with self.subTest(name):
                self.api().get("/doc")
                ((key, value),) = query(self.path, "select key, value from responses")
                row = json.loads(value)
                row = shape(row) if shape(row) is not None else row
                query(self.path, "update responses set value = ? where key = ?", json.dumps(row), key)
                self.forget_sessions()
                self.server.requests.clear()
                self.assertEqual(self.api().get("/doc"), {"v": 1})
                self.assertFalse(collect._CACHE_DISABLED)
                self.assertIsNone(self.server.requests[0][1].get("If-None-Match"))
                # The file works again afterwards.
                self.assertEqual(self.api().get("/doc"), {"v": 1})
                self.assertEqual(self.conditional(), [None, '"e1"'])
                self.forget_sessions()
                os.unlink(self.path)

    def test_a_good_row_survives_the_opening(self):
        self.api().get("/doc")
        self.forget_sessions()
        self.api()
        self.assertEqual(query(self.path, "select count(*) from responses"), [(1,)])


class TestCacheFailure(CacheCase):
    def test_a_sqlite_error_falls_back_to_an_uncached_read_for_the_process(self):
        api = self.api()
        self.assertEqual(api.get("/doc"), {"v": 1})
        with mock.patch.object(api._session, "get",
                               side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(api.get("/doc"), {"v": 1})
        self.assertTrue(collect._CACHE_DISABLED)
        self.assertEqual(self.conditional(), [None, None])
        # Every later client is uncached, and the PyPI reads too.
        self.assertNotIsInstance(self.api()._session, collect._CachedSession)
        self.assertNotIsInstance(collect._read_session(), collect._CachedSession)

    def test_a_cache_that_cannot_be_opened_is_not_a_failure(self):
        blocker = Path(self.tmp.name, "blocker")
        blocker.write_text("a file, not a directory")
        collect.configure(http_cache=str(blocker / "http-cache.sqlite"))
        self.assertEqual(self.api().get("/doc"), {"v": 1})
        self.assertTrue(collect._CACHE_DISABLED)

    def test_pypi_falls_back_too(self):
        session = collect._read_session()
        self.assertIsInstance(session, collect._CachedSession)
        with mock.patch.object(session, "get", side_effect=sqlite3.OperationalError("full")), \
                mock.patch.object(collect._Session, "get",
                                  return_value=Response(body=b'{"info": {}}')):
            self.assertEqual(collect.pypi_project("proj"), {"info": {}})
        self.assertTrue(collect._CACHE_DISABLED)

    def setUp(self):
        super().setUp()
        collect._CACHE_DISABLED = False
        self.addCleanup(setattr, collect, "_CACHE_DISABLED", False)


class TestWhatIsNotCached(CacheCase):
    def test_downloads_are_not_cached(self):
        api = self.api()
        self.assertEqual(api.get_bytes("/doc"), b'{"v": 1}')
        self.assertEqual(api.get_bytes("/doc"), b'{"v": 1}')
        self.assertEqual(self.conditional(), [None, None])
        self.assertFalse(Path(self.path).exists() and self._rows())

    def _rows(self):
        return query(self.path, "select count(*) from responses")[0][0]

    def test_a_download_does_not_reuse_a_cached_read(self):
        api = self.api()
        api.get("/doc")
        api.get_bytes("/doc")
        self.assertEqual(self.conditional(), [None, None])

    def test_the_clients_that_write_read_through_the_same_revalidated_cache(self):
        """Every read of the tick goes through the cache, the reads of the
        clients that write included: each is revalidated, so a read-back
        after a write still asks the server."""
        for client in (provisioning.WriteApi("t"), dev_pr.Api(token="t")):
            client.base = self.server.base
            client.get("/doc")
            client.get("/doc")
        self.assertEqual(self.conditional(), [None, '"e1"', '"e1"', '"e1"'])
        self.assertTrue(Path(self.path).exists())

    def test_a_write_client_follows_no_redirect(self):
        client = provisioning.WriteApi("t")
        client.base = self.server.base
        with self.assertRaisesRegex(provisioning.ProvisionError, "redirect refused"):
            client.get("/old")
        self.assertEqual([p for p, _h in self.server.requests], ["/old"])
        # The clients that only read through a write token still follow, as before.
        other = dev_pr.Api(token="t")
        other.base = self.server.base
        self.assertEqual(other.get("/old"), {"v": 1})

    def test_only_a_get_is_cacheable(self):
        session = collect._cached_session(self.path)
        self.addCleanup(session.close)
        self.assertEqual(tuple(session.settings.allowable_methods), ("GET",))
        self.assertEqual(tuple(session.settings.allowable_codes), (200,))
        self.assertTrue(session.settings.always_revalidate)
        self.assertEqual(session.settings.expire_after, 0)
        self.assertFalse(session.settings.cache_control)
        self.assertFalse(session.settings.stale_if_error)

    def test_without_a_cache_file_no_cache_file_is_created(self):
        collect.configure()
        api = self.api()
        api.get("/doc")
        api.get("/doc")
        self.assertEqual(self.conditional(), [None, None])
        self.assertFalse(Path(self.tmp.name, "cache").exists())
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_an_injected_session_is_used_as_it_is(self):
        session = Session(lambda url, **kw: Response(body=b"[1]"))
        self.assertEqual(collect.Api(token="", session=session).get("/x"), [1])
        self.assertFalse(Path(self.path).exists())


class TestBounds(CacheCase):
    def age(self, **dates):
        """Set the dates of the one stored entry."""
        ((value,),) = query(self.path, "select value from responses limit 1")
        query(self.path, "update responses set value = ?", json.dumps({**json.loads(value), **dates}))
        self.forget_sessions()

    def test_entries_no_read_asked_for_are_dropped_when_the_cache_is_opened(self):
        self.api().get("/doc")
        self.api().get("/plain")
        self.age(created_at="2020-01-01T00:00:00+00:00", expires="2020-01-01T00:00:00+00:00")
        self.api()
        self.assertEqual(self.conditional()[0], None)
        self.assertEqual(query(self.path, "select count(*) from responses"), [(0,)])

    def test_an_old_entry_that_a_read_still_asks_for_is_kept(self):
        """A 304 keeps the creation date of the entry: what counts is when
        the server last answered for it."""
        self.api().get("/doc")
        self.age(created_at="2020-01-01T00:00:00+00:00")
        self.api()
        self.assertEqual(query(self.path, "select count(*) from responses"), [(1,)])

    def test_a_304_renews_the_date_an_entry_was_last_asked_for(self):
        self.api().get("/doc")
        long_ago = (datetime.now(timezone.utc) - timedelta(days=6)).isoformat()
        self.age(created_at=long_ago, expires=long_ago)
        self.api().get("/doc")
        self.assertEqual(self.conditional(), [None, '"e1"'])
        ((value,),) = query(self.path, "select value from responses")
        asked = datetime.fromisoformat(json.loads(value)["expires"])
        self.assertLess(datetime.now(timezone.utc) - asked, timedelta(minutes=1))

    def test_a_file_over_the_size_bound_is_emptied(self):
        self.api().get("/doc")
        with mock.patch.object(collect, "HTTP_CACHE_MAX_BYTES", 10):
            self.forget_sessions()
            self.api()
        self.assertEqual(query(self.path, "select count(*) from responses"), [(0,)])

    def test_a_file_over_the_size_bound_keeps_the_entries_asked_for_last(self):
        """Above the bound the entries asked for longest ago go first, until
        the file is under ``HTTP_CACHE_TRIM`` of the bound: the file is never
        emptied whole."""

        class Entry:
            def __init__(self, expires):
                self.expires = expires

        class Responses(dict):
            def vacuum(self):
                pass

        responses = Responses({f"k{i}": Entry(f"2026-11-{10 + i:02d}") for i in range(8)})
        session = mock.Mock()
        session.cache.responses = responses
        file = mock.Mock()
        file.exists.return_value = True
        file.stat.side_effect = lambda: mock.Mock(st_size=1000 * len(responses))
        with mock.patch.object(collect, "HTTP_CACHE_MAX_BYTES", 4000):
            collect._trim(session, file)
        self.assertEqual(sorted(responses), ["k5", "k6", "k7"])

    def test_the_report_counts_the_requests_and_the_revalidations(self):
        before = dict(collect.HTTP_STATS)
        api = self.api()
        api.get("/doc")
        api.get("/doc")
        report = collect.http_cache_report()
        self.assertEqual(report["requests"] - before["requests"], 2)
        self.assertEqual(report["revalidated"] - before["revalidated"], 1)
        self.assertTrue(report["enabled"])
        self.assertGreater(report["bytes"], 0)

    def test_a_damaged_file_does_not_fail_the_read(self):
        Path(self.path).parent.mkdir(parents=True)
        Path(self.path).write_bytes(b"this is not a database" * 100)
        self.assertEqual(self.api().get("/doc"), {"v": 1})

    def test_the_age_bound(self):
        self.assertEqual(collect.HTTP_CACHE_MAX_AGE, timedelta(days=7))


class TestPyPI(CacheCase):
    def test_a_missing_project_is_none_and_other_errors_are_collector_failures(self):
        def reader(status, body=b"{}", error=None):
            return Session(lambda url, **kw: Response(body=body, status=status, error=error))
        self.assertIsNone(collect.pypi_project("proj", session=reader(404)))
        self.assertEqual(collect.pypi_project("proj", session=reader(200, b'{"info": {}}')),
                         {"info": {}})
        with self.assertRaisesRegex(collect.CollectError, "PyPI proj: HTTP 503"):
            collect.pypi_project("proj", session=reader(503))
        with self.assertRaisesRegex(collect.CollectError, "PyPI proj"):
            collect.pypi_project("proj", session=reader(200, b"<html>"))
        with self.assertRaisesRegex(collect.CollectError, "PyPI proj"):
            collect.pypi_project("proj", session=reader(200, error=TimeoutError("slow")))
        with self.assertRaises(collect.CollectError):
            collect.pypi_release("../etc", session=reader(200))

    def test_a_dropped_connection_or_a_gateway_error_is_sent_again(self):
        for first in (Response(error=ConnectionResetError(104, "reset")), Response(status=503)):
            answers = [first, Response(body=b'{"info": {}}')]
            session = Session(lambda url, **kw: answers.pop(0))
            self.assertEqual(collect.pypi_project("proj", session=session), {"info": {}})
            self.assertEqual(answers, [])

    def test_pypi_reads_go_through_the_same_revalidated_cache(self):
        session = collect._read_session()
        with mock.patch.object(session, "get", wraps=session.get) as get:
            with mock.patch.object(collect, "_read_session", return_value=session):
                try:
                    collect.pypi_project("proj")
                except collect.CollectError:
                    pass
        self.assertEqual(get.call_args.args[0], "https://pypi.org/pypi/proj/json")
        self.assertIsInstance(session, collect._CachedSession)


if __name__ == "__main__":
    unittest.main()
