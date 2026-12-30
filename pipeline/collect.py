# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Read-only collectors.

Every network call here is a GET. Nothing writes. Results are normalized
for ``pipeline.tick`` and ``ci_evidence``.

``Api`` wraps the GitHub REST API with the token in ``GH_TOKEN``/
``GITHUB_TOKEN`` (``requests``), handles pagination and refuses anything but
a GET. When the tick names a cache file (``--http-cache``), reads go through
an HTTP cache that is always revalidated (see ``_cached_session``), also by a
run whose token differs from the one that filled it (``_GitHubAdapter``).
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import requests
import requests_cache
from requests.adapters import HTTPAdapter

from pipeline import ci_evidence, commands, intake, issue_links, lifecycle, output_sync
from pipeline.branches import DEV_REF, UPSTREAM_REF
from pipeline.common import CONTROL_REPO

API = "https://api.github.com"
_PATH_RE = re.compile(r"^/[A-Za-z0-9_./%?&=,:+-]*$")


class CollectError(RuntimeError):
    """A failed GitHub read. ``status`` is the HTTP status of a read that
    GitHub answered with an error, else ``None``."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status


class BranchRenamed(CollectError):
    """GitHub answered the read of a branch with the branch it was renamed
    to (``name``): the branch asked for no longer exists under its name."""

    def __init__(self, ref: str, name: str):
        super().__init__(f"GET branch {ref!r}: the response names another branch {name[:100]!r}")
        self.name = name


# Bound of the transport error text that a ``CollectError`` quotes.
_MAX_ERROR_TEXT = 200

# What reading a response can raise besides ``HTTPError``: the HTTP layer
# (``IncompleteRead``, ``RemoteDisconnected``, a bad status line) and the
# transport (``URLError``, TLS errors, socket timeouts, reset connections;
# all ``OSError``).
_TRANSPORT_ERRORS = (http.client.HTTPException, OSError)

# GitHub answers a read it could not serve in time with a gateway error. A
# read that gets one is sent again ``GATEWAY_RETRIES`` more times, waiting
# ``GATEWAY_RETRY_SECONDS`` times the attempt number in between; a list read
# whose pages still fail is read again with pages of ``GATEWAY_PAGE_SIZE``
# items, since a large page of a long list (the jobs of a wide matrix) can
# fail every time while smaller pages are served.
GATEWAY_STATUSES = frozenset({502, 503, 504})
# A connection GitHub drops before it answers (reset, closed without a
# response, refused, a connect timeout) is retried the same way: a read is
# idempotent, and one dropped connection would otherwise fail the whole tick.
_DROPPED_CONNECTIONS = (requests.ConnectionError, ConnectionError, http.client.RemoteDisconnected)
GATEWAY_RETRIES = 2
GATEWAY_RETRY_SECONDS = 3.0
GATEWAY_PAGE_SIZE = 25


def _transport_error(url: str, error: BaseException) -> CollectError:
    """A failed read as a ``CollectError`` with a bounded one-line message."""
    text = " ".join(str(error).split())
    if len(text) > _MAX_ERROR_TEXT:
        text = text[: _MAX_ERROR_TEXT - 3] + "..."
    return CollectError(f"GET {url}: {type(error).__name__}: {text}" if text
                        else f"GET {url}: {type(error).__name__}")


# --------------------------------------------------------------------------
# Transport

# The HTTP cache file of the reads, which the controller names with
# ``python -m pipeline tick --http-cache PATH`` (``configure``). Unset,
# nothing is cached and no file is created.
_HTTP_CACHE_PATH: str | None = None
# Entries that no read asked for in this long are dropped when the cache is
# opened, and a file larger than the size bound is trimmed: the cache is only
# an optimization.
HTTP_CACHE_MAX_AGE = timedelta(days=7)
HTTP_CACHE_MAX_BYTES = 256 * 1024 * 1024
# The share of the bound a cache above it is brought back to, by dropping its
# oldest entries first.
HTTP_CACHE_TRIM = 0.75
# Never part of a cache key and never stored in a cached request.
_SECRET_PARAMETERS = ("Authorization", "Proxy-Authorization", "Cookie", "Set-Cookie",
                      "X-API-Key", "X-Auth-Token", "X-API-Token", "X-Access-Token",
                      "access_token", "api_key", "apikey")


def _checked_redirect(old_url: str, new_url: str, headers) -> None:
    """The rule for a redirect: staying on the origin keeps the request; a
    cross-origin redirect is followed only to blob storage over https, and
    drops ``Authorization``."""
    old = urllib.parse.urlsplit(old_url)
    new = urllib.parse.urlsplit(new_url)
    if (old.scheme, old.netloc) != (new.scheme, new.netloc):
        host = (new.hostname or "").lower()
        if new.scheme != "https" or not (host.endswith(".blob.core.windows.net") or
                                           host.endswith(".githubusercontent.com")):
            raise CollectError("refusing artifact redirect to an unexpected origin")
        headers.pop("Authorization", None)


def _log_answer(response, *args, **kwargs):
    """Log at DEBUG the answer the server sent to a read: its status (a 304
    is a read the HTTP cache revalidated) and the validator the request
    carried, if any. ``requests_cache`` also runs the hook on the response it
    returns, which has ``from_cache``; only the answer from the network,
    which has none, is logged."""
    if getattr(response, "from_cache", None) is None and LOG.isEnabledFor(logging.DEBUG):
        sent = response.request.headers
        validator = "If-None-Match" if "If-None-Match" in sent else \
            "If-Modified-Since" if "If-Modified-Since" in sent else "no validator"
        LOG.debug("%s %s: HTTP %d (%s)", response.request.method,
                  _redacted_url(response.request.url), response.status_code, validator)
    return response


def _redacted_url(url: str) -> str:
    """``url`` without its query values that are credentials (the signed
    query of a blob storage redirect)."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    if parts.netloc == urllib.parse.urlsplit(API).netloc:
        return url
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    return parts._replace(query=urllib.parse.urlencode(
        [(k, "***") for k, _ in query], safe="*")).geturl()


# The threads that read GitHub at once (the tracking issues of a tick). A
# session keeps this many connections to a host, one per thread: a thread
# that finds none opens another, with its TLS handshake, and drops it after.
READ_THREADS = 16


class _ArtifactRedirect:
    """Follow GitHub's artifact redirect without leaking its bearer token.
    ``requests`` calls ``rebuild_auth`` for every redirect it follows; it also
    would re-read ``~/.netrc`` there, which is never wanted. Every answer is
    logged at DEBUG (``_log_answer``)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for scheme in ("https://", "http://"):
            self.mount(scheme, HTTPAdapter(pool_maxsize=READ_THREADS))
        self.hooks["response"].append(_log_answer)

    def rebuild_auth(self, prepared_request, response):
        _checked_redirect(response.request.url, prepared_request.url, prepared_request.headers)


class _Session(_ArtifactRedirect, requests.Session):
    def __init__(self):
        super().__init__()
        # No ``~/.netrc`` credentials: the token is the only credential.
        self.auth = lambda request: request


class _CachedSession(_ArtifactRedirect, requests_cache.CachedSession):
    pass


def github_etag(headers, body: bytes) -> str:
    """The ETag GitHub gives to an answer, from the headers of its request
    and its uncompressed body.

    GitHub documents none of this. Its ETag is the SHA-256 of the ``Accept``
    and ``Authorization`` headers of the request, each followed by a colon,
    and of the body; a compressed answer carries the same value after ``W/``.
    So the ETag of an answer changes with the token, even when the answer
    does not."""
    digest = hashlib.sha256()
    for name in ("Accept", "Authorization"):
        value = headers.get(name)
        if value is not None:
            digest.update(value.encode() + b":")
    digest.update(body)
    return f'"{digest.hexdigest()}"'


def _same_etag(given: str | None, computed: str) -> bool:
    """Whether the ETag of an answer is ``computed``, weak or not."""
    return (given or "").strip().removeprefix("W/") == computed


class _GitHubAdapter(HTTPAdapter):
    """Sends the reads of the cached session to the GitHub API.

    Every run has a token of its own (an App installation token), and the
    ETag of an answer depends on the token (``github_etag``): asked with the
    ETag another token got, GitHub sends the whole answer again every time.
    So a conditional request also carries the ETag the stored answer has
    with the token of this request, computed from the stored body, and
    GitHub replies 304 when either matches. If GitHub computes an ETag
    another way, neither matches and it sends the whole answer: the failure
    is a full read, never a stale one."""

    def __init__(self, cache, **kwargs):
        super().__init__(**kwargs)
        self.cache = cache

    def send(self, request, *args, **kwargs):
        known = request.headers.get("If-None-Match")
        if known:
            stored = self.cache.get_response(self.cache.create_key(request))
            # Only the answer the session revalidates is hashed: the one
            # whose ETag the session put in the request.
            if stored is not None and stored.headers.get("ETag") == known:
                expected = github_etag(request.headers, stored.content)
                if not _same_etag(known, expected):
                    request.headers["If-None-Match"] = f"{known}, {expected}"
        return super().send(request, *args, **kwargs)

    def build_response(self, req, resp):
        """Let a stored answer be offered to a request with another token.

        GitHub says its answer varies with ``Authorization``, a header that
        is never stored, so the session could not tell that a stored answer
        belongs to the request. It need not: no stored answer is used
        before GitHub was asked whether it still holds, with the token of
        the request."""
        response = super().build_response(req, resp)
        names = [name.strip() for name in response.headers.get("Vary", "").split(",")]
        if any(name.lower() == "authorization" for name in names):
            response.headers["Vary"] = ", ".join(
                name for name in names if name and name.lower() != "authorization")
        return response


def http_cache_path() -> str | None:
    """The file of the HTTP cache of the reads (``configure``), or ``None``
    when reads are not cached."""
    return _HTTP_CACHE_PATH


# --------------------------------------------------------------------------
# Writes

LOG = logging.getLogger("porting.github")
# Every write this process asked for, sent or not: ``{"method", "target",
# "summary", "sent"}``, for the report of a controller run.
WRITES: list[dict] = []
_DRY_RUN = False


class DryRun(Exception):
    """A write that a dry run does not send. The caller treats it as an
    effect that was not made: nothing is folded and nothing is charged."""


def configure(*, http_cache: str | None = None, dry_run: bool = False) -> None:
    """Set the HTTP cache file of the reads and whether writes are sent, for
    the rest of the process. Clients made before the call keep the session
    they were made with."""
    global _HTTP_CACHE_PATH, _DRY_RUN
    if http_cache != _HTTP_CACHE_PATH:
        for session in _CACHED_SESSIONS.values():
            try:
                session.close()
            except Exception:
                pass
        _CACHED_SESSIONS.clear()
    _HTTP_CACHE_PATH = str(http_cache) if http_cache else None
    _DRY_RUN = bool(dry_run)


def dry_run() -> bool:
    """Whether writes are only logged (``configure``)."""
    return _DRY_RUN


def _summary(body: Any) -> str:
    if body is None:
        return ""
    text = body if isinstance(body, str) else json.dumps(body, sort_keys=True, default=str)
    text = " ".join(text.split())
    return text if len(text) <= 240 else text[:237] + "..."


def write(method: str, target: str, body: Any = None) -> None:
    """The gate of every write to GitHub, called just before it is sent: a
    REST call that is not a GET, a GraphQL mutation, a workflow dispatch, a
    git push. It is logged and listed in ``WRITES``; in a dry run it raises
    ``DryRun`` instead of letting it be sent."""
    entry = {"method": method, "target": target, "summary": _summary(body), "sent": not _DRY_RUN}
    WRITES.append(entry)
    if _DRY_RUN:
        LOG.warning("DRY-RUN %s %s %s", method, target, entry["summary"])
        raise DryRun(f"dry run: {method} {target} is not sent")
    LOG.info("%s %s", method, target)
    _LAST_PROGRESS[0] = time.monotonic()


def _storable(response) -> bool:
    """Only a response that came straight from its request is stored: one that
    followed a redirect holds the request headers of every hop in its history,
    where a credential is not redacted."""
    return not response.history and not response.is_redirect


def _usable_row(response, now: datetime) -> bool:
    """A stored response is trusted only when it holds a validator and a
    recorded expiry that is already past: such a row is revalidated, never
    served as it is."""
    return bool(response.headers.get("ETag") or response.headers.get("Last-Modified")) \
        and response.expires is not None and response.expires <= now


def _last_asked(response) -> datetime:
    """When the server last answered for a stored response, in full or with
    a 304. Every response expires as it is stored (``expire_after=0``) and a
    304 stores it again, so this is its expiry."""
    return response.expires


def _prune(session: requests.Session) -> None:
    """Drop what no read asked for in ``HTTP_CACHE_MAX_AGE``, what cannot be
    read or revalidated, and the redirect aliases, so that nothing restored
    from a file is ever served without the server being asked."""
    cache = session.cache
    now = datetime.now(timezone.utc)
    for key in list(cache.responses.keys()):
        try:
            response = cache.responses[key]
            keep = _usable_row(response, now) and now - _last_asked(response) <= HTTP_CACHE_MAX_AGE
        except Exception:  # an entry of any other shape is dropped
            keep = False
        if not keep:
            del cache.responses[key]
    cache.redirects.clear()
    cache.responses.vacuum()


def _trim(session: requests.Session, file: Path) -> None:
    """Bring a cache file above ``HTTP_CACHE_MAX_BYTES`` back under
    ``HTTP_CACHE_TRIM`` of it by dropping first the entries that were asked
    for longest ago, so the entries the last runs used are kept: the file is
    never emptied whole."""
    cache = session.cache
    for _ in range(8):
        if not file.exists() or file.stat().st_size <= HTTP_CACHE_MAX_BYTES * HTTP_CACHE_TRIM:
            return
        ages = []
        for key in list(cache.responses.keys()):
            try:
                ages.append((_last_asked(cache.responses[key]), key))
            except Exception:  # an entry that cannot be read is dropped
                del cache.responses[key]
        if not ages:
            return
        ages.sort()
        for _asked, key in ages[:max(1, len(ages) // 4)]:
            del cache.responses[key]
        cache.responses.vacuum()


# What the reads of this process sent: requests, the answers the HTTP cache
# revalidated (a 304, which does not count against the rate limit), and the
# full answers of GitHub whose ETag is not the one computed from them
# (``github_etag``), which a run with another token reads in full again.
HTTP_STATS = {"requests": 0, "revalidated": 0, "other_etag": 0}
# The reads of the thread that sends them, beside the reads of the process
# (``HTTP_STATS``): the tracking issues of a tick are computed in threads
# (``tick._tick``), and the step of one issue counts its own reads.
_STATS_LOCK = threading.Lock()
_THREAD = threading.local()


def _thread_stats() -> dict[str, int]:
    stats = getattr(_THREAD, "stats", None)
    if stats is None:
        stats = _THREAD.stats = dict.fromkeys(HTTP_STATS, 0)
    return stats


def _count(name: str) -> None:
    """Count one read (``requests``), one read revalidated from the cache
    (``revalidated``) or one full answer with an ETag that is not the one
    computed (``other_etag``), for the process and for the thread."""
    with _STATS_LOCK:
        HTTP_STATS[name] += 1
    _thread_stats()[name] += 1
# A read is logged at INFO when this many seconds passed since the last line
# of the progress of the reads (``_heartbeat``), so a long run of reads, which
# log at DEBUG, shows in the log how far it was at what time. Inside a step the
# line is written with the rest of the step, when it ends.
HEARTBEAT_SECONDS = 30.0
_LAST_PROGRESS = [time.monotonic()]


def _heartbeat(url: str) -> None:
    """Log the read of ``url`` at INFO once ``HEARTBEAT_SECONDS`` passed since
    the last progress line, with the number of reads so far."""
    now = time.monotonic()
    if now - _LAST_PROGRESS[0] >= HEARTBEAT_SECONDS:
        _LAST_PROGRESS[0] = now
        LOG.info("GET %s (%d reads so far, %d revalidated)", url,
                 HTTP_STATS["requests"], HTTP_STATS["revalidated"])


@contextmanager
def step(name: str, log: logging.Logger | None = None, *, thread: bool = False):
    """Log the start of one step of a run at INFO, and its end with its
    duration and the reads it made, also when it raises: the reads of the
    process, or with ``thread`` only those of the thread that runs it. What
    the thread writes in the step comes out in one piece when it ends
    (``output_sync.grouped``)."""
    with output_sync.grouped():
        yield from _step(name, log or LOG, thread)


def _step(name: str, log: logging.Logger, thread: bool):
    stats = _thread_stats() if thread else HTTP_STATS
    start, before = time.monotonic(), dict(stats)
    _LAST_PROGRESS[0] = start
    log.info("%s: started", name)
    outcome = "failed"
    try:
        yield
        outcome = "done"
    finally:
        _LAST_PROGRESS[0] = time.monotonic()
        log.info("%s: %s in %.1fs, %d reads (%d revalidated)", name, outcome,
                 _LAST_PROGRESS[0] - start, stats["requests"] - before["requests"],
                 stats["revalidated"] - before["revalidated"])


def http_cache_report() -> dict:
    """The reads of this process and the size of the cache file, for the
    report of a controller run."""
    path = http_cache_path()
    size = Path(path).stat().st_size if path and Path(path).exists() else None
    return {**HTTP_STATS, "enabled": bool(path) and not _CACHE_DISABLED, "bytes": size,
            "max_bytes": HTTP_CACHE_MAX_BYTES}


def http_summary() -> str:
    """One line on the reads of this process, for the end of its log."""
    line = (f"{HTTP_STATS['requests']} reads, {HTTP_STATS['revalidated']} answered "
            "`304 Not Modified`")
    if HTTP_STATS["other_etag"]:
        line += (f"; {HTTP_STATS['other_etag']} answers of GitHub have an ETag that is not the "
                 "one computed from them: a run with another token reads them in full again")
    return line


def _cached_session(path: str) -> requests.Session:
    """A session whose GETs are cached in the SQLite file ``path``.

    Every request is revalidated: nothing is served without asking the
    server. ``expire_after=0`` makes every stored response stale, so a
    request is sent with ``If-None-Match``/``If-Modified-Since`` taken from
    the stored ``ETag``/``Last-Modified`` and a 304 reuses the stored body;
    a response without a validator is not stored and is simply fetched again.
    A read of the GitHub API also carries the ETag its stored answer has with
    the token of the request (``_GitHubAdapter``), so a run revalidates what
    a run with another token stored.
    ``always_revalidate`` states the same for the entries that are stored,
    ``cache_control`` is off so that no ``max-age`` of a response ever keeps
    one fresh, and ``stale_if_error`` is off so that a failed request is never
    answered from the cache. Only successful GETs that followed no redirect
    are stored; credentials are ignored in keys and redacted from what is
    stored; entries are JSON, never pickles. The file comes from the previous
    controller run, so it is checked when it is opened (``_prune``)."""
    file = Path(path)

    def open_session() -> requests.Session:
        session = _CachedSession(
            str(file), backend="sqlite", serializer="json", use_cache_dir=False,
            expire_after=0, always_revalidate=True, cache_control=False, stale_if_error=False,
            allowable_methods=("GET",), allowable_codes=(200,), filter_fn=_storable,
            ignored_parameters=_SECRET_PARAMETERS)
        session.mount(API + "/", _GitHubAdapter(session.cache, pool_maxsize=READ_THREADS))
        return session
    for attempt in (0, 1):
        session = None
        try:
            session = open_session()
            session.auth = lambda request: request
            _prune(session)
            _trim(session, file)
            return session
        except Exception:  # whatever is wrong with the file: it is dropped, once
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            if attempt:
                raise
            for name in (file, Path(f"{file}-journal")):
                name.unlink(missing_ok=True)
    raise AssertionError("unreachable")


_CACHED_SESSIONS: dict[str, requests.Session] = {}
_CACHE_DISABLED = False


def _disable_cache() -> None:
    """Stop caching for the rest of the process after the cache failed."""
    global _CACHE_DISABLED
    _CACHE_DISABLED = True
    for session in _CACHED_SESSIONS.values():
        try:
            session.close()
        except Exception:
            pass
    _CACHED_SESSIONS.clear()


def _read_session(cache: bool | None = None) -> requests.Session:
    """The session of a read: cached when the cache file is configured
    (``configure``), unless ``cache`` is false or the cache failed earlier in
    this process."""
    path = http_cache_path() if cache is not False and not _CACHE_DISABLED else None
    if not path:
        return _Session()
    if path not in _CACHED_SESSIONS:
        try:
            _CACHED_SESSIONS[path] = _cached_session(path)
        except Exception:  # the cache never fails a run
            _disable_cache()
            return _Session()
    return _CACHED_SESSIONS[path]


def _retried(read_once):
    """``read_once()``, sent again ``GATEWAY_RETRIES`` more times when it gets
    a gateway error or a dropped connection. Any other failure, and that of
    the last attempt, is raised."""
    for attempt in range(GATEWAY_RETRIES + 1):
        try:
            return read_once()
        except CollectError as e:
            if e.status not in GATEWAY_STATUSES or attempt == GATEWAY_RETRIES:
                raise
        except _DROPPED_CONNECTIONS:
            if attempt == GATEWAY_RETRIES:
                raise
        time.sleep(GATEWAY_RETRY_SECONDS * (attempt + 1))


def _guarded(session, call):
    """``call(session)``, with the read session when ``session`` is None. A
    failure of the cache itself (``sqlite3.Error``: locked, full, read-only)
    disables it for the rest of the process and repeats the read uncached."""
    used = session or _read_session()
    try:
        return call(used)
    except sqlite3.Error:
        if session is not None or not isinstance(used, _CachedSession):
            raise
        _disable_cache()
        return call(_Session())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The transport of the write clients follows no redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Api:
    """The GitHub REST API. Reads (``get``, ``paginate``, ``get_bytes``) go
    through ``requests``; ``session`` replaces its transport (tests). The
    write clients that subclass it send their writes with ``opener`` (a
    urllib transport that follows no redirect) and read without the HTTP
    cache (``cache=False``)."""

    def __init__(self, token: str | None = None, base: str = API, opener=None, *,
                 session=None, cache: bool | None = None, follow_redirects: bool = True):
        self.token = token if token is not None else (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
        self.base = base
        self._open = opener or urllib.request.build_opener(_NoRedirect).open
        # A response of a cached read is a stored one; downloads are never cached.
        self._session = session or _read_session(cache)
        self._downloads = session or _Session()
        self._follow = follow_redirects

    def _redirected(self, url: str, status: int) -> Exception:
        """What a redirect answer is when the client follows none."""
        return CollectError(f"GET {url}: HTTP {status}", status=status)

    def _headers(self, accept: str, *extra: tuple[str, str]) -> dict:
        return {"Accept": accept, "User-Agent": "riseproject-porting-agent", **dict(extra),
                **({"Authorization": f"Bearer {self.token}"} if self.token else {})}

    def _request(self, url: str, api_version: str = "2022-11-28") -> tuple[Any, dict]:
        headers = self._headers("application/vnd.github+json",
                                ("X-GitHub-Api-Version", api_version))
        # Every failure to read the response, including a body that is cut
        # off or is not JSON, is a ``CollectError``: the collector could not
        # read GitHub. Only the transport and the decoding of the body are
        # converted; what the caller does with a well-formed response is not.
        def read(session):
            _count("requests")
            _heartbeat(url)
            with session.get(url, headers=headers, timeout=30, allow_redirects=self._follow) as r:
                if getattr(r, "from_cache", False):
                    _count("revalidated")
                elif r.status_code == 200 and r.headers.get("ETag") and not r.history \
                        and not _same_etag(r.headers["ETag"], github_etag(headers, r.content)):
                    _count("other_etag")
                    LOG.debug("GET %s: the ETag of the answer is not the one computed from it",
                              url)
                if 300 <= r.status_code < 400 and not self._follow:
                    raise self._redirected(url, r.status_code)
                if not 200 <= r.status_code < 300:
                    raise CollectError(f"GET {url}: HTTP {r.status_code}", status=r.status_code)
                return r.content, dict(r.headers)
        def read_once():
            try:
                return read(self._session)
            except sqlite3.Error:
                if not isinstance(self._session, _CachedSession):
                    raise
                _disable_cache()
                self._session = _Session()
                return read(self._session)
        try:
            body, response_headers = _retried(read_once)
        except CollectError:
            raise
        except _TRANSPORT_ERRORS as e:
            raise _transport_error(url, e) from e
        if not body:
            return None, response_headers
        try:
            return json.loads(body), response_headers
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise CollectError(f"GET {url}: response body is not JSON: {type(e).__name__}") from None

    def get(self, path: str, *, api_version: str = "2022-11-28") -> Any:
        if not _PATH_RE.match(path) or ".." in path:
            raise CollectError(f"refusing unexpected API path {path!r}")
        return self._request(self.base + path, api_version)[0]

    def graphql(self, query: str, variables: dict) -> dict:
        """The ``data`` of a GraphQL query or mutation, never cached: it is a
        POST. An answer that holds an error is a ``CollectError``, with the
        status 404 when what was asked for does not exist."""
        url = f"{self.base}/graphql"
        _count("requests")
        _heartbeat(url)
        try:
            with self._downloads.post(url, headers=self._headers("application/vnd.github+json"),
                                      json={"query": query, "variables": variables},
                                      timeout=30) as r:
                if not 200 <= r.status_code < 300:
                    raise CollectError(f"GraphQL: HTTP {r.status_code}", status=r.status_code)
                result = json.loads(r.content)
        except CollectError:
            raise
        except _TRANSPORT_ERRORS as e:
            raise _transport_error(url, e) from e
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise CollectError("GraphQL: the response body is not JSON") from None
        errors = result.get("errors") if isinstance(result, dict) else None
        if errors or not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            errors = [e for e in errors or [] if isinstance(e, dict)]
            messages = "; ".join(str(e.get("message")) for e in errors)
            raise CollectError(
                f"GraphQL failed: {messages or 'malformed response'}",
                status=404 if any(e.get("type") == "NOT_FOUND" for e in errors) else None)
        return result["data"]

    def get_bytes(self, path: str, *, max_bytes: int = 8 * 1024 * 1024) -> bytes:
        """GET a binary resource (e.g. an artifact zip), never cached. The API
        redirects to blob storage; the redirect is followed only to an
        allowed origin and drops Authorization cross-origin."""
        if not _PATH_RE.match(path) or ".." in path:
            raise CollectError(f"refusing unexpected API path {path!r}")
        headers = self._headers("application/vnd.github+json")
        try:
            with self._downloads.get(self.base + path, headers=headers, timeout=60,
                                     stream=True) as r:
                if not 200 <= r.status_code < 300:
                    raise CollectError(f"GET {path}: HTTP {r.status_code}", status=r.status_code)
                data = b""
                for chunk in r.iter_content(64 * 1024):
                    data += chunk
                    if len(data) > max_bytes:
                        break
        except CollectError:
            raise
        except _TRANSPORT_ERRORS as e:
            raise _transport_error(path, e) from e
        if len(data) > max_bytes:
            raise CollectError("download exceeds size limit")
        return data

    def get_tail(self, path: str, *, tail_bytes: int,
                 max_bytes: int = 32 * 1024 * 1024) -> tuple[bytes, int, bool]:
        """GET a text resource that may be large (the log of a job) and keep
        its end: the last ``tail_bytes`` bytes of what was read, the number
        of bytes read, and whether the whole resource was read (at most
        ``max_bytes`` are; the end of a longer one is not reached). Never
        cached; redirects as ``get_bytes``."""
        if not _PATH_RE.match(path) or ".." in path:
            raise CollectError(f"refusing unexpected API path {path!r}")
        headers = self._headers("application/vnd.github+json")
        tail, read, complete = b"", 0, True
        try:
            with self._downloads.get(self.base + path, headers=headers, timeout=60,
                                     stream=True) as r:
                if not 200 <= r.status_code < 300:
                    raise CollectError(f"GET {path}: HTTP {r.status_code}", status=r.status_code)
                for chunk in r.iter_content(64 * 1024):
                    read += len(chunk)
                    tail = (tail + chunk)[-tail_bytes:]
                    if read > max_bytes:
                        complete = False
                        break
        except CollectError:
            raise
        except _TRANSPORT_ERRORS as e:
            raise _transport_error(path, e) from e
        return tail, read, complete

    def paginate(self, path: str, *, key: str | None = None, max_pages: int = 10,
                 newest: bool = False, report: dict | None = None) -> list:
        """``_paginate``; a list whose pages GitHub keeps answering with a
        gateway error is read once more with pages of ``GATEWAY_PAGE_SIZE``
        items, over as many items as ``max_pages`` pages of the size asked."""
        try:
            return self._paginate(path, key=key, max_pages=max_pages, newest=newest, report=report)
        except CollectError as e:
            size = re.search(r"([?&])per_page=([0-9]+)", path)
            if e.status not in GATEWAY_STATUSES or not size or int(size.group(2)) <= GATEWAY_PAGE_SIZE:
                raise
            asked = int(size.group(2))
            smaller = path[:size.start()] + f"{size.group(1)}per_page={GATEWAY_PAGE_SIZE}" + path[size.end():]
            pages = -(-max_pages * asked // GATEWAY_PAGE_SIZE)
            return self._paginate(smaller, key=key, max_pages=pages, newest=newest, report=report)

    def _paginate(self, path: str, *, key: str | None = None, max_pages: int = 10,
                  newest: bool = False, report: dict | None = None) -> list:
        """Follow Link: rel=next up to ``max_pages``. ``key`` selects the list
        inside an object response (e.g. ``check_runs``). With ``newest``, a
        list longer than ``max_pages`` is read from its last page backwards
        (Link: rel=last, then rel=prev), so the newest items are the ones
        read; a list that names no last page is read forwards, keeping its
        ``max_pages`` newest pages, up to ``NEWEST_SCAN_PAGES`` pages, and a
        longer one raises ``CollectError`` rather than return its oldest
        pages. The result is in the order of the list either way. When
        ``report`` is a dict, ``report["truncated"]`` is set to whether the
        list holds pages that were not read (a rel=next left after the last
        page read, a rel=last past ``max_pages``, or pages dropped from the
        front), whatever the number of items on its last page. A page with an
        empty body raises ``CollectError``: the list could not be read."""
        if report is not None:
            report["truncated"] = False
        if not _PATH_RE.match(path) or ".." in path:
            raise CollectError(f"refusing unexpected API path {path!r}")
        url = self.base + path
        pages: list[list] = []
        limit = max_pages
        for index in range(max(max_pages, NEWEST_SCAN_PAGES)):
            data, headers = self._request(url)
            link = headers.get("Link") or headers.get("link") or ""
            nxt = _link(link, "next")
            if newest and index == 0:
                last = _link(link, "last")
                number = re.search(r"[?&]page=([0-9]+)", last or "")
                if last and number and int(number.group(1)) > max_pages:
                    if report is not None:
                        report["truncated"] = True
                    return self._backwards(last, key=key, max_pages=max_pages)
                if nxt and not last:
                    # No last page is named: the newest pages are found by
                    # reading forwards, within a bound.
                    limit = NEWEST_SCAN_PAGES
            pages.append(list(_page(url, data, key)))
            if len(pages) > max_pages:
                pages.pop(0)
                if report is not None:
                    report["truncated"] = True
            if not nxt:
                break
            if index == limit - 1:
                if limit != max_pages:
                    raise CollectError(f"GET {url}: the list names no last page and is longer "
                                       f"than {NEWEST_SCAN_PAGES} pages")
                if report is not None:
                    report["truncated"] = True
                break
            if not nxt.startswith(self.base + "/"):
                raise CollectError("pagination left the API host")
            url = nxt
        return [item for page in pages for item in page]

    def paginate_all(self, path: str, *, key: str | None = None,
                     report: dict | None = None) -> list:
        """Every item of the list at ``path``, every page, in the order of
        the list: nothing is left unread, whatever its length. GitHub bounds
        its own lists. A page GitHub answers with a gateway error is read
        again with pages of ``GATEWAY_PAGE_SIZE`` items, and a ``next`` link
        that leaves the API host or names a page already read is a failed
        read. When ``report`` is a dict, ``report["pages"]`` is set to the
        number of pages read."""
        try:
            return self._every_page(path, key=key, report=report)
        except CollectError as e:
            size = re.search(r"([?&])per_page=([0-9]+)", path)
            if e.status not in GATEWAY_STATUSES or not size or int(size.group(2)) <= GATEWAY_PAGE_SIZE:
                raise
            smaller = path[:size.start()] + f"{size.group(1)}per_page={GATEWAY_PAGE_SIZE}" + path[size.end():]
            return self._every_page(smaller, key=key, report=report)

    def _every_page(self, path: str, *, key: str | None, report: dict | None) -> list:
        if not _PATH_RE.match(path) or ".." in path:
            raise CollectError(f"refusing unexpected API path {path!r}")
        url = self.base + path
        items: list = []
        seen: set[str] = set()
        while True:
            seen.add(url)
            data, headers = self._request(url)
            items.extend(_page(url, data, key))
            nxt = _link(headers.get("Link") or headers.get("link") or "", "next")
            if not nxt:
                break
            if not nxt.startswith(self.base + "/"):
                raise CollectError("pagination left the API host")
            if nxt in seen:
                raise CollectError(f"GET {url}: the next page names a page already read")
            url = nxt
        if report is not None:
            report["pages"] = len(seen)
        return items

    def _backwards(self, url: str, *, key: str | None, max_pages: int) -> list:
        """``max_pages`` pages read from ``url`` (the last page) backwards,
        in the order of the list."""
        pages: list[list] = []
        for _ in range(max_pages):
            if not url.startswith(self.base + "/"):
                raise CollectError("pagination left the API host")
            data, headers = self._request(url)
            pages.append(list(_page(url, data, key)))
            url = _link(headers.get("Link") or headers.get("link") or "", "prev")
            if not url:
                break
        return [item for page in reversed(pages) for item in page]


class ReadOnce(Api):
    """The reads of one tracking issue in a tick: each is made once, through
    ``live``, and every later step that asks for the same gets the answer
    already read, a failed read included. What decides or confirms a write is
    read through ``live`` instead, and ``forget`` drops the answers once
    something was written. Used by one thread."""

    def __init__(self, live: Api):
        self.token, self.base = live.token, live.base
        self.live = live
        self._answers: dict[tuple, Any] = {}

    def _once(self, key: tuple, read) -> Any:
        if key not in self._answers:
            try:
                self._answers[key] = read()
            except CollectError as error:
                self._answers[key] = error
        answer = self._answers[key]
        if isinstance(answer, CollectError):
            raise answer
        return copy.deepcopy(answer)

    def _request(self, url: str, api_version: str = "2022-11-28") -> tuple[Any, dict]:
        return self._once((url, api_version), lambda: self.live._request(url, api_version))

    def graphql(self, query: str, variables: dict) -> dict:
        return self._once((query, json.dumps(variables, sort_keys=True)),
                          lambda: self.live.graphql(query, variables))

    def pypi(self, distribution: str) -> dict | None:
        return self._once(("pypi", distribution), lambda: pypi_project(distribution))

    def get_bytes(self, path: str, **kwargs: Any) -> bytes:
        return self.live.get_bytes(path, **kwargs)

    def get_tail(self, path: str, **kwargs: Any) -> tuple[bytes, int, bool]:
        return self.live.get_tail(path, **kwargs)

    def forget(self) -> None:
        self._answers.clear()


# How many pages a list read for its newest items is read forwards at most
# when GitHub names no last page (``Api.paginate``).
NEWEST_SCAN_PAGES = 50


def _page(url: str, data: Any, key: str | None) -> list:
    """The items of one page of a list read. A page GitHub answered with an
    empty body is a failed read (the collector could not read the list),
    never an empty list or a crash; a well-formed body of another shape stays
    an error of the caller, as for every other read."""
    if data is None:
        raise CollectError(f"GET {url}: the response body is empty, not a list")
    return data[key] if key else data


def _link(link: str, rel: str) -> str | None:
    for part in link.split(","):
        m = re.match(r'\s*<([^>]+)>;\s*rel="([^"]+)"', part)
        if m and rel in m.group(2).split():
            return m.group(1)
    return None


# --------------------------------------------------------------------------
# Control-repository inputs


def tracking_issue_context(issue: dict, expected: dict) -> dict:
    """Freeze the whole issue description into a task; never truncate it.
    The URL is constructed from the verified control-repository issue identity.
    Comments remain available for the agent to read through that URL/API."""
    from pipeline.common import sha256_text
    if issue.get("id") != expected["id"] or issue.get("number") != expected["number"]:
        raise CollectError("tracking issue identity changed")
    body = issue.get("body") or ""
    if isinstance(body, str):
        body = issue_links.strip(body)
    if not isinstance(body, str) or len(body.encode("utf-8")) > 16384:
        raise CollectError("tracking issue description exceeds the intake limit; not truncated")
    return {"id": issue["id"], "number": issue["number"],
            "url": f"https://github.com/{CONTROL_REPO}/issues/{issue['number']}",
            "description": body, "description_digest": sha256_text(body)}


# The HTTP statuses GitHub answers for an issue that was deleted (410), or
# that it no longer shows (404).
ISSUE_GONE = (404, 410)


def issue_deleted(api: Api, number: int) -> bool:
    """Whether the tracking issue ``number`` is deleted: a direct read of the
    issue answered 404 or 410. Any other failed read raises ``CollectError``,
    so a failure that says nothing about the issue never reads as a deletion."""
    try:
        api.get(f"/repos/{CONTROL_REPO}/issues/{int(number)}")
    except CollectError as error:
        if error.status in ISSUE_GONE:
            return True
        raise
    return False


def tracking_issues(api: Api, contributions: Iterable[dict], intake_issues: list[dict],
                    deleted: set[int] | None = None) -> dict[int, dict]:
    """Fresh descriptions for every live tracked issue (not just labeled intake).

    With ``deleted``, a live tracking issue that GitHub answers 404 or 410 is
    added to it and left out of the result; without it that failure raises."""
    issues = {i["number"]: i for i in intake_issues}
    for rec in contributions:
        n = rec["tracking_issue"]["number"]
        if rec["phase"] not in lifecycle.TERMINAL and n not in issues:
            try:
                issues[n] = api.get(f"/repos/{CONTROL_REPO}/issues/{n}")
            except CollectError as error:
                if deleted is None or error.status not in ISSUE_GONE:
                    raise
                deleted.add(n)
    return issues


_EXPLANATION_WORDS = re.compile(
    r"(?:^|\b)(?:why|what happened|how did|explain|explanation|diagnose|diagnosis)(?:\b|$)", re.IGNORECASE)
_REPAIR_WORDS = re.compile(
    r"(?:^|\b)(?:fix|update|add|remove|revert|disable|enable|implement|rename|delete|replace|set|use)(?:\b|$)",
    re.IGNORECASE)
_NO_CHANGE = re.compile(
    r"(?:do not|don't|dont|please do not|please don't)\s+(?:make\s+(?:any\s+)?)?(?:change|changes|modify|edit|push|commit|fix)\b|"
    r"\bwithout\s+(?:changing|modifying|editing|pushing|committing|fixing)\b|"
    r"\bno\s+(?:code\s+)?changes?\b",
    re.IGNORECASE)


def review_comment_intent(body: str) -> str:
    """Conservatively distinguish an explanation request from repair feedback
    on the upstream PR, where a human answers the reviewers.

    An explicit no-change instruction is authoritative. Otherwise only a clear
    explanatory question with no repair verb is treated as inquiry-only.
    """
    text = " ".join(body.split())
    if _NO_CHANGE.search(text):
        return "inquiry"
    if _EXPLANATION_WORDS.search(text) and not _REPAIR_WORDS.search(text):
        return "inquiry"
    return "repair"


def development_review_feedback(api: Api, record: dict, authority: Iterable[int], *,
                                check_pull: bool = False) -> dict | None:
    """Return new authorized review feedback bound to the current fork head:
    every comment is feedback, a question included, and none is an inquiry.

    With ``check_pull`` the development PR is read first: when it does not
    match the fork, the ref, and the PR the record names
    (``development_pull_problem``), only ``{"pr_mismatch": <why>}`` is
    returned and no feedback is read."""
    fork = record.get("fork") or {}
    number = fork.get("pr_number")
    head = fork.get("head_sha")
    if record.get("phase") not in ("development", "handoff") or not fork.get("name") or not number or not head:
        return None
    mismatch = development_pull_problem(api, record) if check_pull else None
    if mismatch:
        return {"pr_mismatch": mismatch}
    return _review_feedback(api, record, fork["name"], int(number), head, authority,
                            classify=False)


def upstream_review_feedback(api: Api, record: dict, authority: Iterable[int]) -> dict | None:
    """New authorized review feedback or inquiries on the upstream PR, bound
    to its recorded head (``upstream_pr.head_sha``). Authorized means written
    by an account in the command authority, as on the development PR, or by
    an upstream maintainer (``MAINTAINER_ASSOCIATIONS``, not a bot), whose
    items are marked ``untrusted`` (``UNTRUSTED_MAINTAINER``). The text of
    every other account is recorded in the conversation ledger
    (``conversation``) and drives no task."""
    pr = record.get("upstream_pr") or {}
    if record.get("phase") != "upstream_review" or not pr.get("number") or not pr.get("head_sha"):
        return None
    return _review_feedback(api, record, record["upstream"]["full_name"], int(pr["number"]),
                            pr["head_sha"], authority, maintainers=True)


# The trust level of a comment or review, by its author: the command
# authority, an upstream maintainer (``MAINTAINER_ASSOCIATIONS`` on the
# upstream PR), a bot, or anyone else. Only the command authority steers;
# the text of every other level is untrusted.
AUTHORITY = "authority"
UNTRUSTED_MAINTAINER = "untrusted_upstream_maintainer"
UNTRUSTED_PUBLIC = "untrusted_public"
UNTRUSTED_BOT = "untrusted_bot"
TRUST_LEVELS = (AUTHORITY, UNTRUSTED_MAINTAINER, UNTRUSTED_PUBLIC, UNTRUSTED_BOT)

# The author association GitHub gives, in words.
ASSOCIATION_WORDS = {
    "OWNER": "owner of the repository",
    "MEMBER": "member of the organization that owns the repository",
    "COLLABORATOR": "collaborator on the repository",
    "CONTRIBUTOR": "contributor with commits in the repository",
    "FIRST_TIME_CONTRIBUTOR": "first-time contributor to the repository",
    "FIRST_TIMER": "first-time contributor on GitHub",
    "MANNEQUIN": "placeholder for an imported account",
    "NONE": "no association with the repository",
}


def trust_level(raw: dict, allowed: set[int], *, upstream: bool) -> str:
    """The trust level of ``raw`` (a review, comment or issue read from
    GitHub) by its author: ``AUTHORITY`` for an account in the command
    authority, ``UNTRUSTED_BOT`` for a bot, ``UNTRUSTED_MAINTAINER`` on the
    upstream PR (``upstream``) for an association in
    ``MAINTAINER_ASSOCIATIONS``, and ``UNTRUSTED_PUBLIC`` otherwise."""
    user = raw.get("user") or {}
    if user.get("id") in allowed:
        return AUTHORITY
    if user.get("type") == "Bot":
        return UNTRUSTED_BOT
    if upstream and raw.get("author_association") in MAINTAINER_ASSOCIATIONS:
        return UNTRUSTED_MAINTAINER
    return UNTRUSTED_PUBLIC


def author_role(trust: str, association: str | None) -> str:
    """The role of an author on the project, in words, for the agent."""
    words = ASSOCIATION_WORDS.get(str(association), "association unknown")
    if trust == AUTHORITY:
        return "owner of the porting work (command authority)"
    if trust == UNTRUSTED_MAINTAINER:
        return f"upstream maintainer ({words})"
    if trust == UNTRUSTED_BOT:
        return f"bot ({words})"
    return f"public ({words})"


def _review_feedback(api: Api, record: dict, repository: str, number: int, head: str,
                     authority: Iterable[int], *, maintainers: bool = False,
                     classify: bool = True) -> dict | None:
    """The new authorized review feedback and inquiries on the pull request
    ``number`` of ``repository`` bound to ``head``, or ``None``: its
    reviews, inline review comments and conversation comments are read in
    full (``conversation.read_place``) and judged by
    ``conversation.feedback_for_head``, the rules the ledger records them
    by. With ``maintainers`` (the upstream PR) the upstream maintainers are
    authorized too, each of their items marked untrusted (``trust_level``).
    With ``classify`` false (the development PR) no comment is sorted out as
    an inquiry: every one is feedback, and the worker of the task that
    carries it decides whether it asks a question, which it answers, or a
    change, which it makes."""
    from pipeline import conversation

    allowed = {int(value) for value in authority}
    place = "upstream_pr" if maintainers else "development_pr"
    read = conversation.read_place(api, place, repository, number, allowed,
                                   now=datetime.now(timezone.utc).isoformat(),
                                   kinds=("review", "review_comment", "comment"))
    items = list(conversation.latest(read["items"]).values())
    head_at = None
    # The time the head was committed binds a conversation comment, and an
    # inline comment whose commit and review both name an earlier commit.
    head_reviews = {i.get("id") for i in items if i.get("kind") == "review" and i.get("commit_id") == head}
    if any(i.get("kind") == "comment"
           or (i.get("kind") == "review_comment" and i.get("commit_id") != head
               and i.get("review_id") not in head_reviews) for i in items):
        commit = api.get(f"/repos/{repository}/commits/{head}")
        head_at = datetime.fromisoformat(
            ((commit.get("commit") or {}).get("committer") or {})["date"].replace("Z", "+00:00"))
    return conversation.feedback_for_head(
        items, head=head, head_at=head_at,
        seen_reviews=record.get("processed_review_ids") or [],
        seen_comments=record.get("processed_review_comment_ids") or [],
        seen_conversation=record.get("processed_pr_conversation_comment_ids") or [],
        maintainers=maintainers, classify=classify)


def _commands_by_issue(comments: Iterable[dict], policy: dict,
                       consumed: Iterable[int]) -> dict[int, dict[str, commands.Command]]:
    """The commands on each tracking issue the controller can still take, by
    verb: a comment that ``commands.parse`` accepts, by an actor of
    ``command_authority``, whose comment id is not in ``consumed`` (the
    command ledger). The latest comment of a verb wins."""
    out: dict[int, dict[str, commands.Command]] = {}
    for number, command in _posted_commands(comments, policy, consumed):
        out.setdefault(number, {})[command.verb] = command
    return out


def _posted_commands(comments: Iterable[dict], policy: dict, consumed: Iterable[int]):
    """Yield ``(issue number, command)`` for every command the controller
    can still take (``_commands_by_issue``), in the order of the comments."""
    authority = set(policy["command_authority"]["actor_ids"])
    seen = set(consumed)
    for item in comments:
        comment = item.get("comment") or {}
        if comment.get("id") in seen or (comment.get("user") or {}).get("id") not in authority:
            continue
        try:
            command = commands.parse(comment.get("body") or "")
        except commands.CommandError:
            continue
        yield int(item["issue_number"]), command


# The phases in which `/upstreaming track` applies (``lifecycle.TRACK_STATES``).
TRACK_PHASES = frozenset(pattern.split(".")[0] for pattern in lifecycle.TRACK_STATES)


def tracked_pulls(api: Api, contributions: Iterable[dict], policy: dict,
                  comments: Iterable[dict] = (), consumed: Iterable[int] = ()) -> dict[str, dict]:
    """The pull request each posted ``/upstreaming track`` names, as GitHub
    reports it now, by ``tracked_pull_key``: its state, whether it is merged,
    its base, its head and its author. Errors are data: a pull request that
    cannot be used is ``{"error": ...}``, with which the controller refuses
    the command and takes every other command of the tick.

    A command is read as in ``upstream_snapshots``: ``commands.parse``
    accepts it, it is by an actor of ``command_authority``, and its comment
    id is not in ``consumed``; whether its row then applies is decided by the
    controller, and only a contribution in a phase the command applies in
    (``TRACK_PHASES``: upstream review, a tracked pull request, a park) has
    its pull request read. The pull request is read in
    the upstream repository of the contribution the issue tracks; a URL that names another repository is
    refused unread, and so is anything GitHub does not report as a pull
    request of that repository."""
    by_issue = {c["tracking_issue"]["number"]: c for c in contributions
                if c["phase"] in TRACK_PHASES}
    out: dict[str, dict] = {}
    for number, command in _posted_commands(comments, policy, consumed):
        record = by_issue.get(number)
        if command.verb != "track" or record is None:
            continue
        repository, pull = commands.tracked_pull(command)
        key = tracked_pull_key(number, command)
        if key in out:
            continue
        upstream = record["upstream"]["full_name"]
        if repository is not None and repository.lower() != upstream.lower():
            out[key] = {"error": f"`{repository}#{pull}` is not a pull request of the upstream "
                                 f"repository `{upstream}`"}
            continue
        try:
            data = api.get(f"/repos/{upstream}/pulls/{pull}")
        except CollectError as error:
            out[key] = {"error": f"`{upstream}` has no pull request #{pull}"
                        if error.status == 404
                        else f"pull request #{pull} of `{upstream}` could not be read: "
                             f"{str(error)[:200]}"}
            continue
        head, base = (data.get("head") or {}, data.get("base") or {}) \
            if isinstance(data, dict) else ({}, {})
        user = data.get("user") or {} if isinstance(data, dict) else {}
        if not isinstance(data, dict) or not isinstance(data.get("id"), int) \
                or data.get("number") != pull or not isinstance(head.get("sha"), str) \
                or not isinstance(head.get("ref"), str) or not isinstance(base.get("ref"), str):
            out[key] = {"error": f"pull request #{pull} of `{upstream}` could not be read: "
                                 "GitHub did not report a pull request"}
            continue
        merged_at = data.get("merged_at")
        out[key] = {"id": data["id"], "number": pull,
                    "url": f"https://github.com/{upstream}/pull/{pull}",
                    "state": data.get("state"),
                    "merged": bool(data.get("merged") or merged_at), "merged_at": merged_at,
                    "base_ref": base["ref"],
                    "base_repository_id": (base.get("repo") or {}).get("id"),
                    "head_ref": head["ref"], "head_sha": head["sha"],
                    # The fork of a merged pull request may be deleted.
                    "head_repository_id": (head.get("repo") or {}).get("id") or 0,
                    "author": str(user.get("login") or "")[:39]}
    return out


def tracked_pull_key(issue_number: int, command: commands.Command) -> str:
    """The key of ``tracked_pulls`` for a ``track`` command posted on the
    tracking issue ``issue_number``."""
    return f"{int(issue_number)}:{command.args['pr']}"


def _refresh_branch(c: dict, command: commands.Command) -> str | None | bool:
    """The branch a refresh from ``parked.idle`` binds: its ``branch``, else
    the target branch the request asked for at intake, else ``None`` (the
    default branch). ``False`` for a ``branch`` the controller refuses."""
    if "branch" not in command.args:
        return intake.requested_target_branch(c["tracking_issue"])
    try:
        return intake.canonical_branch(command.args["branch"])
    except intake.IntakeError:
        return False


def _renamed_base_in_pr(api: Api, c: dict | None, repo: dict, ref: str, renamed_to: str) -> dict | None:
    """The verified base of the open upstream PR of ``c`` after the upstream
    renamed its base branch ``ref`` to ``renamed_to``: ``None`` when ``c``
    is not in upstream review on that branch, or the PR it names is not open,
    does not target ``renamed_to`` of the same repository, or the new name's
    history does not contain the recorded base commit. A read that fails
    raises ``CollectError``: whether the PR followed the rename is unknown."""
    if c is None or c["phase"] != "upstream_review" or c["upstream"].get("base_ref") != ref \
            or not (c.get("upstream_pr") or {}).get("number") or not c["upstream"].get("base_sha"):
        return None
    pr = upstream_pull(api, c)
    if pr["state"] != "open" or pr["merged"] or pr["base_ref"] != renamed_to \
            or pr["base_repository_id"] != repo["id"]:
        return None
    if not _branch_contains(api, c["upstream"]["full_name"], renamed_to, c["upstream"]["base_sha"]):
        return None
    return {"pr_id": pr["id"], "pr_number": pr["number"], "base_ref": renamed_to,
            "base_sha": c["upstream"]["base_sha"]}


def _branch_contains(api: Api, full_name: str, ref: str, sha: str) -> bool:
    """Whether the history of the branch ``ref`` contains the commit
    ``sha``. A branch that does not exist, or a read that fails, raises
    ``CollectError``: it was just named by GitHub, so its absence is not an
    answer."""
    head = branch_head(api, full_name, ref)
    if head is None:
        raise CollectError(f"GET branch {ref!r}: HTTP 404 after the rename")
    return head["head"] == sha or compare_commits(api, full_name, sha, head["head"]).get(
        "status") == "ahead"


def base_redirect(api: Api, record: dict) -> str | None:
    """The name GitHub now redirects the recorded base branch of ``record``
    to: a read of ``upstream.base_ref`` answers with another branch, the
    one it was renamed to. ``None`` when the recorded base is read as it is
    or is missing; a read that fails raises ``CollectError``. Whether the
    new name still contains the recorded base commit is
    ``base_contained``."""
    upstream = record["upstream"]
    if not upstream.get("base_ref") or not upstream.get("base_sha"):
        return None
    try:
        branch_head(api, upstream["full_name"], upstream["base_ref"])
    except BranchRenamed as e:
        return e.name if e.name != upstream["base_ref"] else None
    return None


def base_contained(api: Api, record: dict, ref: str) -> bool:
    """Whether the history of the branch ``ref`` contains the recorded base
    commit of ``record`` (the same check as ``_renamed_base_in_pr``)."""
    upstream = record["upstream"]
    return _branch_contains(api, upstream["full_name"], ref, upstream["base_sha"])


# The HTTP statuses of a conversation list that no retry will read: the
# repository or pull request is gone, private to the App, or unavailable for
# legal reasons. Such a list is recorded as unreadable instead of holding the
# contribution on every tick.
LIST_GONE = (404, 410, 451)
# The associations with the upstream repository of an upstream maintainer:
# whoever may have write access to it (``CONTRIBUTOR`` included, since an
# organization member whose membership is private shows as one). Their
# review feedback on the upstream PR drives a revision, marked untrusted
# (``trust_level``); it never steers.
MAINTAINER_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR")


def upstream_snapshots(api: Api, contributions: Iterable[dict], issues: list[dict], policy: dict,
                       comments: Iterable[dict] = (), consumed: Iterable[int] = (),
                       owned: Iterable[str] = ()) -> dict[str, dict]:
    """Verify source IDs and initial immutable bases before task admission.
    Errors are data: urgent commands must still run when an upstream is absent.

    A snapshot that could not be read is ``{"error": ..., "ref": ...,
    "scope": ...}``: ``ref`` is the branch asked for (``None`` for the
    default branch), so the controller never applies the answer for one
    branch to a record of another, and ``scope`` is ``repository`` when the
    repository itself could not be read and
    ``branch`` otherwise. A repository GitHub now names otherwise (renamed
    or transferred) is read under its new name, which a snapshot that was
    read carries as ``full_name``. When the upstream answered definitively that the
    base branch is not there (it does not exist, or GitHub redirects it to
    the branch it was renamed to), the snapshot also carries ``base_ref``,
    ``missing: True``, the ``repository_id`` read, and for a rename
    ``renamed_to``; the controller then takes ``require_base_branch`` at
    once. For a rename of the base branch of
    a contribution in upstream review, the upstream PR is read too:
    ``pr_base`` is its verified base when it follows the rename
    (``_renamed_base_in_pr``), and a failed read of it makes the snapshot an
    ordinary failed read, never a definitive answer.

    A contribution waiting for a human because its upstream is unavailable
    (``pending_human_action`` ``base_branch_unavailable`` or
    ``upstream_unavailable``) is not read, unless its tracking issue carries
    a resume in ``comments``, failed reads caused the wait
    (``pending_human_action.counter`` ``github_failures``: the controller ends
    it once the upstream is read again), or it waits in upstream review for a
    base branch renamed while the upstream PR is open (the controller ends
    that wait once the PR follows the rename). A parked contribution is read only
    when its tracking issue carries a refresh: a restart clears the identity
    and base, and the controller binds them again in the tick that restarts
    it. A command is counted only when ``commands.parse`` accepts it, it is
    by an actor of ``command_authority``, and its comment id is not in
    ``consumed`` (the command ledger); whether its row then applies is
    decided by the controller. A parked upstream is read at the ``branch``
    of the refresh, else at the target branch the request asked for at
    intake, else at its default branch. An intake request for an upstream
    that already has a contribution that is not terminal, one of
    ``contributions`` or of the upstreams in ``owned``, reads nothing: the
    controller refuses the duplicate without it."""
    contributions = list(contributions)
    posted = _commands_by_issue(comments, policy, consumed)
    owned = set(owned) | {c["upstream"]["full_name"] for c in contributions
                          if c["phase"] not in lifecycle.TERMINAL}
    refs: dict[str, str | None] = {}
    active: dict[str, dict] = {}
    for c in contributions:
        if c["phase"] in lifecycle.TERMINAL:
            continue
        verbs = posted.get(c["tracking_issue"]["number"], {})
        name = c["upstream"]["full_name"]
        if c["phase"] == "parked":
            if "refresh" in verbs:
                branch = _refresh_branch(c, verbs["refresh"])
                if branch is not False:
                    refs.setdefault(name, branch)
            continue
        pending = c.get("pending_human_action") or {}
        renamed_wait = pending.get("kind") == lifecycle.BASE_BRANCH_UNAVAILABLE \
            and c["phase"] == "upstream_review" and bool(c.get("upstream_pr"))
        # A wait that failed reads caused is read on every tick, so that it
        # ends once the upstream can be read again (`resume_upstream_read`).
        reads_wait = pending.get("counter") == "github_failures" \
            and pending.get("kind") in lifecycle.UPSTREAM_READ_KINDS
        if pending.get("kind") in (lifecycle.BASE_BRANCH_UNAVAILABLE,
                                   lifecycle.UPSTREAM_UNAVAILABLE) \
                and "resume" not in verbs and not renamed_wait and not reads_wait:
            continue
        refs[name] = c["upstream"].get("base_ref")
        active[name] = c
    known = {c["tracking_issue"]["id"] for c in contributions}
    for issue in issues:
        if issue["id"] in known:
            continue
        try:
            req = intake.parse_request(issue, policy)
        except intake.IntakeError:
            continue
        if req.upstream not in owned:
            refs.setdefault(req.upstream, req.target_branch)
    snapshots = {}
    for name, ref in refs.items():
        scope = "repository"
        try:
            repo = repository(api, name)
            # A renamed or transferred repository is read under the name
            # GitHub gives it now; the controller follows that name.
            name_now = repo["full_name"][:200]
            scope = "branch"
            base_ref = ref or repo["default_branch"]
            try:
                base = branch_head(api, name_now, base_ref)
            except BranchRenamed as e:
                snapshot = {"error": f"upstream base branch {base_ref!r} was renamed",
                            "ref": ref, "base_ref": base_ref, "missing": True,
                            "renamed_to": e.name[:255], "repository_id": repo["id"]}
                try:
                    pr_base = _renamed_base_in_pr(api, active.get(name), repo, base_ref,
                                                  e.name[:255])
                except CollectError as error:
                    snapshots[name] = {"error": f"upstream base branch {base_ref!r} was renamed, "
                                                f"and its upstream PR could not be read: {error}",
                                       "ref": ref, "scope": "branch"}
                    continue
                if pr_base:
                    snapshot["pr_base"] = pr_base
                snapshots[name] = snapshot
                continue
            if base is None:
                snapshots[name] = {"error": f"upstream base branch {base_ref!r} does not exist",
                                   "ref": ref, "base_ref": base_ref, "missing": True,
                                   "repository_id": repo["id"]}
                continue
            snapshots[name] = {"repository_id": repo["id"], "full_name": name_now,
                               "base_ref": base_ref, "base_sha": base["head"]}
        except CollectError as e:
            snapshots[name] = {"error": str(e), "ref": ref, "scope": scope}
    # The snapshot of a renamed repository is also found under its new name,
    # which the record carries once the controller followed it.
    for snapshot in list(snapshots.values()):
        snapshots.setdefault(snapshot.get("full_name") or "", snapshot)
    snapshots.pop("", None)
    return snapshots


def label_acceptances(api: Api, issues: Iterable[dict], label: str, authority: Iterable[int]) -> dict[int, int]:
    """issue id -> the authorized actor who added ``label`` (from the issue's
    events). Adding the intake label is how a RISE owner accepts a request
    filed by someone else; anyone else adding it accepts nothing."""
    auth = set(authority)
    out: dict[int, int] = {}
    for i in issues:
        if i["user"]["id"] in auth:
            continue
        for ev in api.paginate(f"/repos/{CONTROL_REPO}/issues/{int(i['number'])}/events?per_page=100", max_pages=3):
            if ev.get("event") == "labeled" and (ev.get("label") or {}).get("name") == label \
                    and (ev.get("actor") or {}).get("id") in auth:
                out[i["id"]] = ev["actor"]["id"]
    return out


# The runs of each agent workflow the controller lists to find the run of a
# task whose run id is not recorded: the newest.
TASK_RUNS_PER_WORKFLOW = 100


def _task_run(run: Any, workflow: str) -> dict | None:
    if not isinstance(run, dict) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(run.get("id"))):
        return None
    return {"id": str(run["id"]), "workflow": workflow,
            "name": run.get("display_title") if isinstance(run.get("display_title"), str) else None,
            **{key: run.get(key) if isinstance(run.get(key), str) else None
               for key in ("status", "conclusion", "created_at", "updated_at",
                           "event", "head_branch")}}


def task_run(api: Api, run_id: str) -> dict | None:
    """The run ``run_id`` of a planner or worker task, in the shape of
    ``task_runs``, or ``None`` when GitHub no longer has it (HTTP 404)."""
    try:
        run = api.get(f"/repos/{CONTROL_REPO}/actions/runs/{int(run_id)}")
    except CollectError as error:
        if error.status == 404:
            return None
        raise
    path = run.get("path") if isinstance(run, dict) else None
    return _task_run(run, str(path or "").rsplit("/", 1)[-1])


def task_runs(api: Api, workflows: tuple[str, ...] = ("planner.lock.yml", "worker.lock.yml")
              ) -> list[dict]:
    """The newest runs of the planner and worker workflows (each named by the
    task id it was launched for, ``tasks.run_name``), newest first, as
    ``{"id", "workflow", "name", "status", "conclusion", "created_at",
    "updated_at", "event", "head_branch"}``. A failed read raises
    ``CollectError``: the caller then decides nothing about a launched task."""
    runs = [run for workflow in workflows for raw in api.paginate(
                f"/repos/{CONTROL_REPO}/actions/workflows/{workflow}/runs"
                f"?per_page={TASK_RUNS_PER_WORKFLOW}", key="workflow_runs", max_pages=1)
            if (run := _task_run(raw, workflow)) is not None]
    return sorted(runs, key=lambda r: r.get("created_at") or "", reverse=True)


# The artifact a worker run's publish job uploads.
PUBLICATION_ARTIFACT = "porting-publication"


def worker_run_result(api: Api, run_id: str) -> dict:
    """Whether the worker run ``run_id`` of the control repository ended,
    and with a publication: ``{"run_id", "status", "conclusion", "ended_at",
    "publication"}``. ``ended_at`` is the run's ``updated_at``.
    ``publication`` is whether an unexpired ``porting-publication`` artifact
    exists on an ended run, ``None`` while the run has not ended. A run
    GitHub no longer has (HTTP 404) is ``{"status": "gone", "publication":
    False}``; any other failed read raises ``CollectError``."""
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(run_id)):
        raise CollectError(f"unexpected worker run id {str(run_id)[:40]!r}")
    try:
        run = api.get(f"/repos/{CONTROL_REPO}/actions/runs/{run_id}")
    except CollectError as error:
        if error.status == 404:
            return {"run_id": str(run_id), "status": "gone", "conclusion": None,
                    "ended_at": None, "publication": False}
        raise
    if not isinstance(run, dict):
        raise CollectError(f"GET worker run {run_id}: the response is not a run")
    status = run.get("status")
    reading = {"run_id": str(run_id), "status": status if isinstance(status, str) else None,
               "created_at": run.get("created_at") if isinstance(run.get("created_at"), str)
               else None,
               "conclusion": run.get("conclusion") if isinstance(run.get("conclusion"), str)
               else None,
               "ended_at": run.get("updated_at") if isinstance(run.get("updated_at"), str)
               else None,
               "publication": None}
    if reading["status"] == "completed":
        artifacts = api.paginate(f"/repos/{CONTROL_REPO}/actions/runs/{run_id}/artifacts?per_page=100",
                                 key="artifacts", max_pages=2)
        reading["publication"] = any(
            isinstance(a, dict) and a.get("name") == PUBLICATION_ARTIFACT and not a.get("expired")
            for a in artifacts)
    return reading


def agent_run_failure(api: Api, run_id: str, *, unstarted_since: str | None = None
                      ) -> dict | None:
    """Whether the agent workflow run ``run_id`` failed before its agent ran
    for a step of the pipeline, failed in its agent step while the model
    provider answered no request (``pipeline_failure.classify_provider`` of
    ``agent_output``), ended without a Result when the provider refused a
    request (``pipeline_failure.classify_provider_cut`` of ``session_end``),
    or never started a job
    (``pipeline_failure.classify``): ``{"pipeline": True, "job", "step",
    "head_sha"}``, else ``None``. A run that has not failed, or that GitHub
    no longer has (HTTP 404), is ``None``; any other failed read raises
    ``CollectError``. With ``unstarted_since`` a run that has not completed
    and has started no job is a failure of the runner queue counted from
    that time."""
    from pipeline import pipeline_failure
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(run_id)):
        raise CollectError(f"unexpected run id {str(run_id)[:40]!r}")
    try:
        run = api.get(f"/repos/{CONTROL_REPO}/actions/runs/{run_id}")
    except CollectError as error:
        if error.status == 404:
            return None
        raise
    if not isinstance(run, dict):
        raise CollectError(f"GET run {run_id}: the response is not a run")
    if run.get("status") != "completed":
        if unstarted_since is None:
            return None
    elif run.get("conclusion") in pipeline_failure.NOT_ENDED_BADLY:
        return None
    attempt = run.get("run_attempt")
    attempt = attempt if isinstance(attempt, int) and not isinstance(attempt, bool) \
        and attempt >= 1 else 1
    jobs = api.paginate(f"/repos/{CONTROL_REPO}/actions/runs/{run_id}/attempts/{attempt}/jobs"
                        "?per_page=100", key="jobs", max_pages=2)
    if run.get("status") != "completed":
        return pipeline_failure.classify_unstarted(run, jobs, unstarted_since)
    found = pipeline_failure.classify(run, jobs)
    if found is not None:
        return found
    # GitHub can list the jobs of a run that just ended with no steps: the
    # agent output and the session log then decide whether the agent ran.
    failed = pipeline_failure.agent_step_failed(run, jobs) \
        or pipeline_failure.agent_steps_unlisted(run, jobs)
    if not failed and not pipeline_failure.agent_succeeded(run, jobs):
        return None
    # The agent was started: the pipeline's only when the model provider
    # answered none of its requests, or refused one and ended the session
    # before a Result.
    output = agent_output(api, run_id)
    if failed:
        found = pipeline_failure.classify_provider(run, jobs, output)
    if found is None and pipeline_failure.no_result(output):
        found = pipeline_failure.classify_provider_cut(run, jobs, output,
                                                       session_end(api, run_id))
    return found


def session_end(api: Api, run_id: str) -> dict | None:
    """The session error the agent of the run ``run_id`` of the control
    repository ended on (``pipeline_failure.last_session_event`` of
    ``pipeline_failure.SESSION_FILE`` in its unexpired artifact
    ``pipeline_failure.SESSION_ARTIFACT``), or ``None`` when the session
    ended on another event, the run has no such artifact, the artifact is
    over ``pipeline_failure.MAX_SESSION_ARTIFACT_BYTES`` or of an unknown
    size, or the file is absent or unreadable. A failed read of the artifact
    raises ``CollectError``."""
    from pipeline import pipeline_failure
    artifacts = api.paginate(f"/repos/{CONTROL_REPO}/actions/runs/{run_id}/artifacts?per_page=100",
                             key="artifacts", max_pages=2)
    found = [a for a in artifacts
             if isinstance(a, dict) and a.get("name") == pipeline_failure.SESSION_ARTIFACT
             and not a.get("expired")]
    if len(found) != 1:
        return None
    ident, size = found[0].get("id"), found[0].get("size_in_bytes")
    if not isinstance(ident, int) or isinstance(ident, bool) or ident < 1 \
            or not isinstance(size, int) or isinstance(size, bool) \
            or not 0 < size <= pipeline_failure.MAX_SESSION_ARTIFACT_BYTES:
        return None
    raw = api.get_bytes(f"/repos/{CONTROL_REPO}/actions/artifacts/{ident}/zip",
                        max_bytes=pipeline_failure.MAX_SESSION_ARTIFACT_BYTES + 1024 * 1024)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()
                       and m.filename == pipeline_failure.SESSION_FILE]
            if len(members) != 1:
                return None
            with archive.open(members[0]) as session:
                return pipeline_failure.last_session_event(
                    io.TextIOWrapper(session, encoding="utf-8", errors="replace"))
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


def agent_output(api: Api, run_id: str) -> Any:
    """The agent output of the run ``run_id`` of the control repository
    (``pipeline_failure.OUTPUT_FILE`` of its unexpired artifact
    ``pipeline_failure.OUTPUT_ARTIFACT``), parsed, or ``None`` when the run
    has no such artifact or the file is absent, too large or not JSON. A
    failed read of the artifact raises ``CollectError``."""
    from pipeline import pipeline_failure
    artifacts = api.paginate(f"/repos/{CONTROL_REPO}/actions/runs/{run_id}/artifacts?per_page=100",
                             key="artifacts", max_pages=2)
    ids = [a.get("id") for a in artifacts
           if isinstance(a, dict) and a.get("name") == pipeline_failure.OUTPUT_ARTIFACT
           and not a.get("expired")]
    if len(ids) != 1 or not isinstance(ids[0], int) or isinstance(ids[0], bool) or ids[0] < 1:
        return None
    raw = api.get_bytes(f"/repos/{CONTROL_REPO}/actions/artifacts/{ids[0]}/zip",
                        max_bytes=4 * pipeline_failure.MAX_OUTPUT_BYTES)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()
                       and m.filename.rsplit("/", 1)[-1] == pipeline_failure.OUTPUT_FILE]
            if len(members) != 1 or members[0].file_size > pipeline_failure.MAX_OUTPUT_BYTES:
                return None
            return json.loads(archive.read(members[0]))
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


_TREE_VERSIONS: dict[str, str | None] = {}


def pipeline_version_at(api: Api, sha: str) -> str | None:
    """The version of the pipeline code at the commit ``sha`` of the control
    repository, as ``tick.pipeline_version`` reads it from a checkout
    (``pipeline_failure.tree_version`` of the top-level tree without
    `.state`), cached per commit. ``None`` for a commit without a tree."""
    from pipeline import pipeline_failure
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise CollectError(f"unexpected commit {str(sha)[:60]!r}")
    if sha not in _TREE_VERSIONS:
        tree = api.get(f"/repos/{CONTROL_REPO}/git/trees/{sha}")
        entries = tree.get("tree") if isinstance(tree, dict) else None
        if not isinstance(entries, list) or tree.get("truncated"):
            raise CollectError(f"GET tree {sha}: the response is not a complete tree")
        _TREE_VERSIONS[sha] = pipeline_failure.tree_version(
            f"{e['mode']} {e['type']} {e['sha']}\t{e['path']}" for e in entries)
    return _TREE_VERSIONS[sha]


def command_comments(api: Api, issue_numbers: Iterable[int], since: str | None,
                     deleted: set[int] | None = None) -> list[dict]:
    """Comments on tracking issues that look like commands, for controller.Inputs.comments.

    An issue in ``deleted`` is not read. With ``deleted``, a comments list
    that answers 404 or 410 is confirmed by a direct read of the issue: when
    that also answers 404 or 410 the issue is added to ``deleted``, and when the
    issue is readable the failure is raised as before."""
    out = []
    for n in issue_numbers:
        if deleted is not None and int(n) in deleted:
            continue
        q = f"?per_page=100&since={urllib.parse.quote(since)}" if since else "?per_page=100"
        try:
            listed = api.paginate(f"/repos/{CONTROL_REPO}/issues/{int(n)}/comments{q}", max_pages=3)
        except CollectError as error:
            if deleted is None or error.status not in ISSUE_GONE or not issue_deleted(api, n):
                raise
            deleted.add(int(n))
            continue
        for c in listed:
            if commands.looks_like_command(c.get("body") or ""):
                out.append({"issue_number": int(n), "comment": {"id": c["id"], "body": c["body"],
                                                                  "user": {"id": c["user"]["id"], "login": c["user"]["login"]}}})
    return out


def pull_request(api: Api, url: str) -> dict:
    """Verified PR resource for ``register-upstream-pr``."""
    parts = url.rstrip("/").split("/")
    if len(parts) != 7 or parts[:3] != ["https:", "", "github.com"] or parts[5] != "pull":
        raise CollectError("not a PR URL")
    pr = api.get(f"/repos/{parts[3]}/{parts[4]}/pulls/{int(parts[6])}")
    return {
        "id": pr["id"], "number": pr["number"], "html_url": pr["html_url"], "state": pr["state"],
        "base_repository": pr["base"]["repo"]["full_name"], "base_ref": pr["base"]["ref"],
        "head_repository": (pr["head"].get("repo") or {}).get("full_name"),
        "head_repository_id": (pr["head"].get("repo") or {}).get("id") or 0,
        "head_ref": pr["head"]["ref"], "head_sha": pr["head"]["sha"],
        "merged": pr.get("merged", False), "merge_commit_sha": pr.get("merge_commit_sha"),
    }


def upstream_pull(api: Api, record: dict) -> dict:
    """The upstream PR the record names, as GitHub reports it now: its state,
    whether it is merged (with the merge commit and time), its base, and its
    head. A pull request whose id is not the recorded one is refused."""
    pr = record.get("upstream_pr") or {}
    if not pr.get("number"):
        raise CollectError("the record names no upstream PR")
    data = api.get(f"/repos/{record['upstream']['full_name']}/pulls/{int(pr['number'])}")
    if not isinstance(data, dict) or data.get("id") != pr.get("id"):
        raise CollectError(f"upstream PR #{pr['number']} is not the recorded pull request")
    head, base = data.get("head") or {}, data.get("base") or {}
    merged_at = data.get("merged_at")
    return {"id": data["id"], "number": data.get("number"), "state": data.get("state"),
            "merged": bool(data.get("merged") or merged_at), "merged_at": merged_at,
            "merge_commit_sha": data.get("merge_commit_sha"),
            "base_ref": base.get("ref"), "base_repository_id": (base.get("repo") or {}).get("id"),
            "head_ref": head.get("ref"), "head_sha": head.get("sha"),
            "head_repository_id": (head.get("repo") or {}).get("id")}


def _tag_contains(api: Api, full_name: str, tag: str, commit: str) -> bool | None:
    """Whether the git tag ``tag`` of ``full_name`` contains ``commit``:
    the tag resolves to a commit that is ``commit`` or ahead of it
    (``GET /compare/{commit}...{tag}`` answers `ahead` or `identical`).
    ``None`` when the tag does not exist."""
    try:
        data = api.get(f"/repos/{full_name}/commits/{urllib.parse.quote('refs/tags/' + tag, safe='')}")
    except CollectError as e:
        if "HTTP 404" in str(e) or "HTTP 422" in str(e):
            return None
        raise
    sha = (data or {}).get("sha") if isinstance(data, dict) else None
    if not isinstance(sha, str) or not _FULL_SHA.match(sha):
        raise CollectError(f"tag {tag!r} resolves to no commit")
    if sha == commit:
        return True
    status = compare_commits(api, full_name, commit, sha).get("status")
    return status in ("ahead", "identical")


def release_contains(api: Api, full_name: str, version: str, commit: str) -> bool | None:
    """Whether the release tag of ``version`` in ``full_name`` (``v<version>``
    or ``<version>``) contains ``commit``: ``True`` or ``False`` for the first
    tag that exists, ``None`` when neither exists."""
    if not _REPO_RE.match(full_name) or not _FULL_SHA.match(commit) \
            or not re.fullmatch(r"[A-Za-z0-9._+!-]{1,64}", version):
        raise CollectError("refusing an unexpected release provenance check")
    for tag in (f"v{version}", version):
        found = _tag_contains(api, full_name, tag, commit)
        if found is not None:
            return found
    return None


_TAG_RE = re.compile(r"[A-Za-z0-9._+!/-]{1,200}")


def tag_contains(api: Api, full_name: str, tag: str, commit: str) -> bool | None:
    """``_tag_contains`` for a tag name a GitHub release names."""
    if not _REPO_RE.match(full_name) or not _FULL_SHA.match(commit) \
            or not _TAG_RE.fullmatch(tag) or ".." in tag:
        raise CollectError("refusing an unexpected release provenance check")
    return _tag_contains(api, full_name, tag, commit)


GITHUB_RELEASE_PAGES = 5


def github_releases(api: Api, full_name: str) -> list[dict]:
    """The published (not draft) GitHub releases of ``full_name``, newest
    first as GitHub lists them, as ``{tag, url, published_at, prerelease,
    assets}`` where ``assets`` are the names of the uploaded assets. Reads at
    most ``GITHUB_RELEASE_PAGES`` pages of 100; a failed read is a
    ``CollectError``."""
    if not _REPO_RE.match(full_name) or ".." in full_name:
        raise CollectError("refusing an unexpected release read")
    out = []
    for r in api.paginate(f"/repos/{full_name}/releases?per_page=100",
                          max_pages=GITHUB_RELEASE_PAGES):
        if not isinstance(r, dict) or r.get("draft") or not r.get("published_at") \
                or not isinstance(r.get("tag_name"), str):
            continue
        out.append({"tag": r["tag_name"], "url": r.get("html_url"),
                    "published_at": r["published_at"], "prerelease": bool(r.get("prerelease")),
                    "assets": [a["name"] for a in r.get("assets") or []
                               if isinstance(a, dict) and isinstance(a.get("name"), str)
                               and a.get("state", "uploaded") == "uploaded"]})
    return out


def repository(api: Api, full_name: str) -> dict:
    r = api.get(f"/repos/{full_name}")
    return {"id": r["id"], "full_name": r["full_name"], "default_branch": r["default_branch"],
            "fork": r.get("fork", False), "archived": r.get("archived", False),
            "parent": (r.get("parent") or {}).get("full_name"),
            "parent_id": (r.get("parent") or {}).get("id")}


def branch_head(api: Api, full_name: str, ref: str) -> dict | None:
    """{"head", "tree", "parents"} for a branch, or None if it does not exist."""
    try:
        b = api.get(f"/repos/{full_name}/branches/{urllib.parse.quote(ref, safe='')}")
    except CollectError as e:
        if "HTTP 404" in str(e):
            return None
        raise
    # GitHub answers the branch of a renamed one with a redirect to the new
    # name: a branch whose name is not the one asked for is another branch.
    if not isinstance(b, dict):
        raise CollectError(f"GET branch {ref!r}: the response is not a branch")
    if b.get("name") != ref:
        if isinstance(b.get("name"), str) and b["name"]:
            raise BranchRenamed(ref, b["name"])
        raise CollectError(f"GET branch {ref!r}: the response names no branch")
    c = b["commit"]
    return {"head": c["sha"], "tree": c["commit"]["tree"]["sha"], "parents": [p["sha"] for p in c["parents"]]}


_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def compare_commits(api: Api, full_name: str, base: str, head: str) -> dict:
    """The comparison of two exact commits of a repository: its commits
    (oldest first), files, and how far ``head`` is ahead of and behind
    ``base``. Only full SHAs are accepted, so the ``...`` of the route is
    the one dot sequence in the path."""
    if not _REPO_RE.match(full_name) or ".." in full_name \
            or not _FULL_SHA.match(base) or not _FULL_SHA.match(head):
        raise CollectError("refusing an unexpected comparison")
    data = api._request(f"{api.base}/repos/{full_name}/compare/{base}...{head}?per_page=100")[0]
    if not isinstance(data, dict):
        raise CollectError("comparison response is malformed")
    return data


# Bounds of a series whose changed paths are read for the series requirements
# of the plan: the compare API lists at most 300 files, and each non-debug
# commit of a series with debug commits is read on its own.
SERIES_MAX_COMMITS = 50
SERIES_MAX_FILES = 300


def _filenames(files: Any) -> set[str] | None:
    if not isinstance(files, list):
        return None
    names = {f.get("filename") for f in files if isinstance(f, dict)}
    if not all(isinstance(n, str) and n for n in names):
        return None
    return names


def series_changed_paths(api: Api, fork_full_name: str, base_sha: str, head: str
                         ) -> set[str] | None:
    """The paths the non-debug commits of the series ``base_sha..head`` of
    the fork change, as a set; ``None`` when the series cannot be read in
    full (more than ``SERIES_MAX_COMMITS`` commits, ``SERIES_MAX_FILES``
    files or more, ``head`` behind ``base_sha``, or a response of another
    shape). A path a later commit reverts is not changed by the series, and
    a path changed only by ``{debug}`` commits does not count: they are
    dropped at submission. A failed read raises ``CollectError``."""
    from pipeline import commit_rules

    cmp = compare_commits(api, fork_full_name, base_sha, head)
    commits = cmp.get("commits")
    ahead, behind = cmp.get("ahead_by"), cmp.get("behind_by")
    names = _filenames(cmp.get("files"))
    if not isinstance(commits, list) or names is None or behind != 0 \
            or not isinstance(ahead, int) or isinstance(ahead, bool) \
            or ahead != len(commits) or ahead > SERIES_MAX_COMMITS \
            or len(names) >= SERIES_MAX_FILES:
        return None
    messages = []
    for commit in commits:
        sha = commit.get("sha") if isinstance(commit, dict) else None
        message = ((commit.get("commit") or {}).get("message")
                   if isinstance(commit, dict) else None)
        if not isinstance(sha, str) or not _FULL_SHA.match(sha) or not isinstance(message, str):
            return None
        messages.append((sha, message))
    if not any(commit_rules.is_debug(m) for _sha, m in messages):
        return names
    changed: set[str] = set()
    for sha, message in messages:
        if commit_rules.is_debug(message):
            continue
        data = api.get(f"/repos/{fork_full_name}/commits/{sha}")
        own = _filenames((data or {}).get("files") if isinstance(data, dict) else None)
        if own is None or (data or {}).get("sha") != sha:
            raise CollectError(f"commit {sha[:12]} of the series is malformed")
        if len(own) >= SERIES_MAX_FILES:
            return None
        changed |= own
    return changed & names


def open_pulls_from(api: Api, repository: str, head_repository_id: int, ref: str, *,
                    base: str | None = None) -> list[dict]:
    """The open pull requests of ``repository`` (into ``base`` when given)
    whose head is the branch ``ref`` of the repository ``head_repository_id``.

    Every open pull request is read and the head is matched here, by
    repository id and branch: the ``head=owner:ref`` filter of GitHub
    resolves the owner to one repository of the fork network, so it misses
    the pull requests of a fork whose owner holds another fork of the same
    network (an upstream that is itself a fork of another upstream)."""
    params: dict = {"state": "open", "per_page": 100}
    if base:
        params["base"] = base
    pulls = api.paginate_all(f"/repos/{repository}/pulls?{urllib.parse.urlencode(params)}")
    if not isinstance(pulls, list) or not all(isinstance(pr, dict) for pr in pulls):
        raise CollectError("pull request inventory is malformed")
    return [pr for pr in pulls
            if (pr.get("head") or {}).get("ref") == ref
            and ((pr.get("head") or {}).get("repo") or {}).get("id") == head_repository_id]


def upstream_pull_requests(api: Api, record: dict, ref: str = UPSTREAM_REF) -> list[dict]:
    """The open pull requests of the upstream repository whose head is the
    branch ``ref`` of the fork: the candidates the submission package can
    lead to. They are filtered by ``handoff.matching_upstream_prs``."""
    from pipeline import handoff

    pulls = open_pulls_from(api, record["upstream"]["full_name"],
                            record["fork"]["repository_id"], ref)
    return [handoff.normalize_pull(pr) for pr in pulls]


# The closed pull requests of an upstream are read in pages of this size, most
# recently updated first.
MERGED_PULLS_PAGE_SIZE = 100


def merged_upstream_pull_requests(api: Api, record: dict, since: str,
                                  ref: str = UPSTREAM_REF) -> list[dict]:
    """The pull requests of the upstream repository whose head is the branch
    ``ref`` of the fork and that were merged at or after ``since``: a pull
    request opened from the submission package and merged before the
    controller verified it. One merged before belongs to an earlier
    submission from the same branch.

    The closed pull requests are read most recently updated first, up to the
    first one last updated before ``since``: a merge updates the pull
    request, so none after it was merged since. The head is matched as in
    ``open_pulls_from``."""
    from pipeline import handoff

    def instant(value: Any) -> datetime:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise CollectError("pull request inventory is malformed") from None

    start, fork_id = instant(since), record["fork"]["repository_id"]
    found: dict[int, dict] = {}
    page = 1
    while True:
        query = urllib.parse.urlencode({"state": "closed", "sort": "updated", "direction": "desc",
                                        "per_page": MERGED_PULLS_PAGE_SIZE, "page": page})
        pulls = api.get(f"/repos/{record['upstream']['full_name']}/pulls?{query}")
        if not isinstance(pulls, list) or not all(isinstance(pr, dict) for pr in pulls):
            raise CollectError("pull request inventory is malformed")
        for pr in pulls:
            head = pr.get("head") or {}
            if pr.get("merged_at") and instant(pr["merged_at"]) >= start \
                    and head.get("ref") == ref and (head.get("repo") or {}).get("id") == fork_id:
                found[pr["id"]] = pr
        if len(pulls) < MERGED_PULLS_PAGE_SIZE or instant(pulls[-1].get("updated_at")) < start:
            return [handoff.normalize_pull(pr) for pr in found.values()]
        page += 1


def fork_pull_requests(api: Api, fork: dict, ref: str) -> list[dict]:
    """The open pull requests of the fork itself whose head is its branch
    ``ref``. ``fork`` is the ``fork`` of the record (``name`` and
    ``repository_id``)."""
    return open_pulls_from(api, fork["name"], fork["repository_id"], ref)


def development_pull_problem(api: Api, record: dict) -> str | None:
    """Why the development PR on GitHub does not match the fork, the ref,
    and the PR the record names, or ``None`` when it matches. A PR that
    GitHub does not have does not match, nor does a closed or merged one."""
    fork = record.get("fork") or {}
    number = fork.get("pr_number")
    try:
        pr = api.get(f"/repos/{fork['name']}/pulls/{int(number)}")
    except CollectError as e:
        if "HTTP 404" in str(e):
            return f"development PR {number} does not exist"
        raise
    head = pr.get("head") or {}
    if pr.get("number") != number:
        return f"development PR {number} reads back as PR {pr.get('number')}"
    if pr.get("state") == "closed":
        return f"development PR {number} is closed"
    if (head.get("repo") or {}).get("id") != fork.get("repository_id"):
        return f"development PR {number} has its head in another repository"
    if head.get("ref") != DEV_REF:
        return f"development PR {number} has the head ref {head.get('ref')!r}"
    base = (record.get("upstream") or {}).get("base_ref")
    if base and (pr.get("base") or {}).get("ref") != base:
        return f"development PR {number} targets {(pr.get('base') or {}).get('ref')!r}, not {base!r}"
    return None


# --------------------------------------------------------------------------
# Live CI


@dataclass
class CiSnapshot:
    repository: dict
    head_sha: str
    runs: list[dict] = field(default_factory=list)
    jobs_by_run: dict[int, list[dict]] = field(default_factory=dict)
    check_runs: list[dict] = field(default_factory=list)
    statuses: list[dict] = field(default_factory=list)
    artifacts_by_run: dict[int, list[dict]] = field(default_factory=dict)


def _norm_run(r: dict) -> dict:
    return {"id": r["id"], "head_sha": r["head_sha"], "run_attempt": r.get("run_attempt", 1),
            "status": r["status"], "conclusion": r.get("conclusion"), "workflow_id": r["workflow_id"],
            "event": r["event"], "path": r.get("path", ""), "name": r.get("name", ""),
            "created_at": r.get("created_at"), "head_branch": r.get("head_branch"),
            "pull_requests": [p["number"] for p in r.get("pull_requests") or []],
            "workflow_sha": None}


def _pull_request_run(r: dict, full_name: str) -> bool:
    """Whether a workflow run of ``full_name`` is a ``pull_request`` run of a
    pull request. GitHub lists the pull requests of a run only when their
    head is in the same repository: a run whose head repository is another
    one (a pull request from a fork) never lists any, and is one."""
    if r.get("event") != "pull_request":
        return False
    if r.get("pull_requests"):
        return True
    head = (r.get("head_repository") or {}).get("full_name")
    return isinstance(head, str) and head.lower() != full_name.lower()


def _norm_job(j: dict) -> dict:
    return {"id": j["id"], "run_id": j["run_id"], "run_attempt": j.get("run_attempt", 1),
            "name": j["name"], "status": j["status"], "conclusion": j.get("conclusion"),
            "started_at": j.get("started_at"), "completed_at": j.get("completed_at"),
            "labels": j.get("labels") or [], "runner_name": j.get("runner_name"),
            "runner_id": j.get("runner_id"), "head_sha": j.get("head_sha")}


# The failed jobs whose annotations one snapshot reads to classify them.
MAX_CLASSIFIED_JOBS = 20


def _dispatch_run(r: dict, full_name: str, ref: str | None) -> bool:
    """Whether a workflow run of ``full_name`` is a ``workflow_dispatch`` run
    on the branch ``ref`` of the same repository."""
    head = (r.get("head_repository") or {}).get("full_name")
    return bool(ref) and r.get("event") == "workflow_dispatch" and r.get("head_branch") == ref \
        and isinstance(head, str) and head.lower() == full_name.lower()


def _same_repository_push_run(r: dict, full_name: str) -> bool:
    """Whether a workflow run of ``full_name`` is a ``push`` run of a branch
    of the same repository."""
    head = (r.get("head_repository") or {}).get("full_name")
    return r.get("event") == "push" and bool(r.get("head_branch")) \
        and isinstance(head, str) and head.lower() == full_name.lower()


def _push_run_in_place_of(run: dict, shown: list[dict], push_runs: list[dict]) -> dict | None:
    """The ``push`` run that stands for the ``pull_request`` run ``run``
    whose shown jobs all skipped, or None.

    A workflow may skip every job of a pull request whose head is in its own
    repository, because the push to that branch already runs them (the
    ``github.event.pull_request.head.repo.full_name !=
    github.event.pull_request.base.repo.full_name`` guard of generated
    templates). The development pull request of a fork is such a pull
    request, so its CI is the push run of the same workflow on the same
    branch and head; every job of that run's latest attempt counts."""
    if not shown or any(j.get("status") != "completed" or j.get("conclusion") != "skipped"
                        for j in shown):
        return None
    same = [p for p in push_runs if p["workflow_id"] == run["workflow_id"]
            and p["head_sha"] == run["head_sha"] and p["head_branch"] == run.get("head_branch")]
    return max(same, key=lambda p: p["id"]) if same else None


def _attempt_jobs(api: Api, full_name: str, run: dict) -> list[dict]:
    """The jobs of the attempt ``run`` names."""
    return api.paginate(f"/repos/{full_name}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100",
                        key="jobs", max_pages=5)


def _push_runs_of_development(api: Api, full_name: str, head_sha: str,
                              push_runs: list[dict]) -> list[dict]:
    """The ``push`` runs that are the CI of a development head with no
    ``pull_request`` run: the newest run of each workflow on
    ``branches.DEV_REF``, when no workflow at the head has a ``pull_request``
    trigger, so no pull request can start one. An empty list otherwise: where
    a workflow has that trigger, its run is late, or the workflow is disabled
    or filtered, and a push run of another workflow does not stand for it;
    the same holds where a workflow that a push of the branch may trigger
    (``provisioning.pipeline_events``) has no run. A workflow that cannot be
    parsed counts as one that has the trigger."""
    import base64

    import yaml

    from pipeline import provisioning

    newest: dict[int, dict] = {}
    for run in push_runs:
        if run.get("head_branch") == DEV_REF and run["head_sha"] == head_sha \
                and run["id"] > newest.get(run["workflow_id"], {"id": 0})["id"]:
            newest[run["workflow_id"]] = run
    if not newest:
        return []
    ran = {run["path"] for run in newest.values()}
    listed = api.get(f"/repos/{full_name}/contents/.github/workflows?ref={head_sha}")
    for entry in listed if isinstance(listed, list) else [{}]:
        path = entry.get("path")
        if isinstance(path, str) and not path.endswith((".yml", ".yaml")):
            continue
        try:
            data = api.get(f"/repos/{full_name}/contents/"
                           f"{urllib.parse.quote(path, safe='/')}?ref={head_sha}")
            workflow = yaml.safe_load(base64.b64decode(data["content"]).decode())
            events = provisioning.triggers(workflow)
        except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError):
            return []
        if not events or "pull_request" in events \
                or ("push" in provisioning.pipeline_events(workflow) and path not in ran):
            return []
    return [newest[workflow] for workflow in sorted(newest)]


def ci_snapshot(api: Api, full_name: str, head_sha: str, *, max_runs: int = 30,
                dispatch_ref: str | None = None) -> CiSnapshot:
    """The latest pull-request checks shown by GitHub for one exact head.

    Only Actions runs triggered by ``pull_request`` and associated with a
    pull request are considered; a run whose head is in another repository
    is one, although GitHub lists no pull request for it. Their jobs are retained only when the
    commit check-runs endpoint with ``filter=latest`` returns the same check
    id, which matches the checks shown on the pull request web UI. Push,
    dispatch and superseded check runs do not participate in the verdict,
    except that with ``dispatch_ref`` the ``workflow_dispatch`` runs on that
    branch of the repository do: a branch with no pull request (the upstream
    branch of the handoff) is tested by a dispatch.
    A run that waits for approval has no job and no check yet: it is kept,
    because the pull request shows it as awaiting approval.
    A ``pull_request`` run whose shown jobs all skipped is replaced by the
    ``push`` run of the same workflow, branch and head in the same
    repository, when there is one (``_push_run_in_place_of``). A development
    head with no ``pull_request`` run, whose workflows have no
    ``pull_request`` trigger, is read from its ``push`` runs
    (``_push_runs_of_development``).
    Jobs that lost their runner, and the causes of cancels, are classified
    separately (``classify_interruptions``).
    """
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise CollectError("head_sha must be a full SHA")
    repo = repository(api, full_name)
    snap = CiSnapshot(repository=repo, head_sha=head_sha)
    checks = api.paginate(
        f"/repos/{full_name}/commits/{head_sha}/check-runs?filter=latest&per_page=100",
        key="check_runs", max_pages=5)
    snap.check_runs = [{"id": c["id"], "name": c["name"], "status": c["status"],
                        "conclusion": c.get("conclusion"),
                        "app": (c.get("app") or {}).get("slug")}
                       for c in checks]
    visible = {c["id"] for c in snap.check_runs}
    runs = api.paginate(f"/repos/{full_name}/actions/runs?head_sha={head_sha}&per_page=50",
                        key="workflow_runs", max_pages=2)
    pull_request_runs = [
        _norm_run(r) for r in runs
        if _pull_request_run(r, full_name) or _dispatch_run(r, full_name, dispatch_ref)
    ][:max_runs]
    push_runs = ci_evidence.latest_attempts(
        _norm_run(r) for r in runs if _same_repository_push_run(r, full_name))
    selected = []
    for r in ci_evidence.latest_attempts(pull_request_runs):
        jobs = _attempt_jobs(api, full_name, r)
        shown = [j for j in jobs if j["id"] in visible]
        if not shown and r.get("conclusion") != "action_required":
            continue
        push = _push_run_in_place_of(r, shown, push_runs)
        selected.append((r, shown) if push is None else (push, _attempt_jobs(api, full_name, push)))
    if not pull_request_runs and dispatch_ref is None:
        selected = [(r, _attempt_jobs(api, full_name, r))
                    for r in _push_runs_of_development(api, full_name, head_sha, push_runs)]
    for r, shown in selected:
        snap.runs.append(r)
        snap.jobs_by_run[r["id"]] = [_norm_job(j) for j in shown]
        if r["status"] == "completed":
            arts = api.paginate(f"/repos/{full_name}/actions/runs/{r['id']}/artifacts?per_page=100",
                                key="artifacts", max_pages=2)
            snap.artifacts_by_run[r["id"]] = [{"id": a["id"], "name": a["name"], "size": a["size_in_bytes"],
                                               "digest": a.get("digest"), "expired": a.get("expired", False)}
                                              for a in arts]
    snap.statuses = [{"context": s["context"], "state": s["state"]}
                     for s in api.paginate(f"/repos/{full_name}/commits/{head_sha}/statuses?per_page=100", max_pages=2)]
    return snap


def classify_interruptions(api: Api, full_name: str, snap: CiSnapshot) -> None:
    """Mark each job of the latest attempts of ``snap`` with ``runner_lost``,
    and each cancelled one with ``cancel_cause``.

    ``runner_lost`` is true for a completed job that failed with a
    failure-level annotation matching ``ci_rerun.RUNNER_LOST``.
    ``cancel_cause`` is the cause of the cancel of a completed cancelled job
    that its annotations name (``ci_evidence.cancel_cause``): the fail-fast
    strategy of its matrix, a concurrency group, a runner GitHub does not
    offer, no runner that took it, else ``unknown``. The annotations of at
    most ``MAX_CLASSIFIED_JOBS`` failed jobs and as many cancelled ones are
    read; a cancelled job beyond them is ``unknown``. The annotation text is
    only matched against those constants, never stored or rendered. A read
    error propagates like any other snapshot read."""
    from scripts import ci_rerun

    def completed(conclusion: str) -> set[int]:
        jobs = [j for jobs in snap.jobs_by_run.values() for j in jobs
                if j.get("status") == "completed" and j.get("conclusion") == conclusion]
        return {j["id"] for j in sorted(jobs, key=lambda j: j["id"])[:MAX_CLASSIFIED_JOBS]}

    def annotations(job: dict) -> list[dict]:
        return [a for a in api.paginate(
            f"/repos/{full_name}/check-runs/{int(job['id'])}/annotations?per_page=100",
            max_pages=1) if isinstance(a, dict)]

    failed, cancelled = completed("failure"), completed("cancelled")
    for jobs in snap.jobs_by_run.values():
        for job in jobs:
            lost = False
            if job["id"] in failed:
                lost = any(ci_rerun.runner_lost(a.get("message")) for a in annotations(job)
                           if a.get("annotation_level") == "failure")
            job["runner_lost"] = lost
            if job.get("status") == "completed" and job.get("conclusion") == "cancelled":
                job["cancel_cause"] = (ci_evidence.cancel_cause(
                    a.get("message") for a in annotations(job))
                    if job["id"] in cancelled else ci_evidence.UNKNOWN_CANCEL)


def wheel_names_from_artifacts(snap: CiSnapshot) -> list[str]:
    """Upload-artifact names are not file names; wheel jobs in this ecosystem
    conventionally name artifacts after the wheel or ``wheels-<tag>``, or
    ``<python>-<platform>-...``. This returns names ending in .whl and the
    names of artifacts that mention riscv64; callers that need exact files
    download the artifact in a sandbox (never in a credentialed job)."""
    return sorted({a["name"] for arts in snap.artifacts_by_run.values() for a in arts
                   if not a["expired"] and (a["name"].endswith(".whl") or "riscv64" in a["name"])
                   and a.get("size", 1) > 0})


def evaluate_snapshot(snap: CiSnapshot, *, required_job_patterns: list[str], expected_wheels: list[str],
                      produced_wheels: list[str] | None = None,
                      required_runner_label: str | None = None) -> ci_evidence.CiVerdict:
    produced = produced_wheels if produced_wheels is not None else wheel_names_from_artifacts(snap)
    return ci_evidence.evaluate(runs=snap.runs, jobs_by_run=snap.jobs_by_run, head_sha=snap.head_sha,
                                required_job_patterns=required_job_patterns,
                                expected_wheels=expected_wheels, produced_wheels=produced,
                                required_runner_label=required_runner_label)


# --------------------------------------------------------------------------
# Other sources


def pypi_release(distribution: str, session=None) -> dict:
    """The PyPI JSON document of ``distribution``. A failed read is a
    ``CollectError`` (with ``status`` for an HTTP error)."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", distribution):
        raise CollectError("invalid distribution name")
    url = f"https://pypi.org/pypi/{distribution}/json"

    def read(used):
        with used.get(url, timeout=30) as r:
            if not 200 <= r.status_code < 300:
                raise CollectError(f"PyPI {distribution}: HTTP {r.status_code}", status=r.status_code)
            return json.loads(r.content)
    try:
        return _retried(lambda: _guarded(session, read))
    except CollectError:
        raise
    except (*_TRANSPORT_ERRORS, ValueError) as e:
        raise CollectError(f"PyPI {distribution}: {e}") from e


def pypi_project(distribution: str, session=None) -> dict | None:
    """The PyPI JSON document of ``distribution``, or ``None`` when PyPI has
    no such project. Any other failure is a collector failure."""
    try:
        return pypi_release(distribution, session=session)
    except CollectError as e:
        if e.status == 404:
            return None
        raise


def ecosystem_report(api: Api, project: str) -> str | None:
    """The sw-ecosystem project report for ``project``, if one exists (plan step 2)."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", project):
        raise CollectError("invalid project name")
    try:
        data = api.get(f"/repos/riseproject-dev/sw-ecosystem/contents/project-reports/{project}.md")
    except CollectError as e:
        if "HTTP 404" in str(e):
            return None
        raise
    import base64
    return base64.b64decode(data["content"]).decode("utf-8", "replace")
