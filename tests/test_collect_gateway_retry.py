# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A read GitHub answers with a gateway error, or whose connection it drops,
is sent again, and a list whose
large pages keep failing is read with smaller pages.

GitHub can answer the jobs of a run with a wide matrix with HTTP 502 on every
page of 100 items while serving pages of 25. Without the smaller pages, the
controller skipped that contribution on every tick and never read its CI.
"""

import json
import unittest

import requests

from pipeline import collect
from tests.test_collect_read_errors import Response, Session

PATH = "/repos/o/r/actions/runs/1/attempts/2/jobs?per_page=100"


class GatewayRetry(unittest.TestCase):
    def setUp(self):
        self.saved = collect.GATEWAY_RETRY_SECONDS
        collect.GATEWAY_RETRY_SECONDS = 0
        self.urls = []

    def tearDown(self):
        collect.GATEWAY_RETRY_SECONDS = self.saved

    def api(self, respond):
        def record(url, **_kwargs):
            self.urls.append(url)
            return respond(url)
        return collect.Api(token="", session=Session(record))

    def test_a_transient_gateway_error_is_retried(self):
        answers = iter([502, 504, 200])

        def respond(_url):
            status = next(answers)
            return Response(body=b'{"v": 1}' if status == 200 else b"", status=status)
        self.assertEqual(self.api(respond).get("/repos/o/r"), {"v": 1})
        self.assertEqual(len(self.urls), 3)

    def test_a_persistent_gateway_error_is_a_collect_error(self):
        api = self.api(lambda _url: Response(status=502))
        with self.assertRaises(collect.CollectError) as raised:
            api.get("/repos/o/r")
        self.assertEqual(raised.exception.status, 502)
        self.assertEqual(len(self.urls), collect.GATEWAY_RETRIES + 1)

    def test_a_dropped_connection_is_retried(self):
        answers = iter([requests.ConnectionError("Connection aborted."), None])

        def respond(_url):
            error = next(answers)
            if error is not None:
                raise error
            return Response(body=b'{"v": 1}')
        self.assertEqual(self.api(respond).get("/repos/o/r"), {"v": 1})
        self.assertEqual(len(self.urls), 2)

    def test_a_connection_dropped_every_time_is_a_collect_error(self):
        def respond(_url):
            raise requests.ConnectionError("Remote end closed connection without response")
        with self.assertRaises(collect.CollectError):
            self.api(respond).paginate("/repos/o/r/issues/1/comments?per_page=100")
        self.assertEqual(len(self.urls), collect.GATEWAY_RETRIES + 1)

    def test_other_errors_are_not_retried(self):
        with self.assertRaises(collect.CollectError):
            self.api(lambda _url: Response(status=404)).get("/repos/o/r")
        self.assertEqual(len(self.urls), 1)

    def test_a_list_whose_large_pages_fail_is_read_with_small_pages(self):
        jobs = [{"id": i} for i in range(60)]

        def respond(url):
            if "per_page=100" in url:
                return Response(status=502)
            page = int(url.rsplit("page=", 1)[1]) if "&page=" in url else 1
            items = jobs[(page - 1) * 25:page * 25]
            headers = {}
            if page * 25 < len(jobs):
                headers["Link"] = f'<{collect.API}/repos/o/r/actions/runs/1/attempts/2/jobs?per_page=25&page={page + 1}>; rel="next"'
            return Response(body=json.dumps({"jobs": items}).encode(), headers=headers)
        got = self.api(respond).paginate(PATH, key="jobs", max_pages=5)
        self.assertEqual(got, jobs)
        self.assertTrue(any("per_page=25" in u for u in self.urls))

    def test_a_small_page_list_is_not_read_again(self):
        with self.assertRaises(collect.CollectError):
            self.api(lambda _url: Response(status=502)).paginate("/repos/o/r/x?per_page=25")
        self.assertEqual(len(self.urls), collect.GATEWAY_RETRIES + 1)


if __name__ == "__main__":
    unittest.main()
