# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Mint an installation token of a GitHub App from its client ID and private
key: the JWT of the App, the installation of the owner, and one token with
exactly the permissions and repositories asked for.

A mint is tried once. A failure raises ``MintError``: the caller uses this
token or fails, and never takes another token in its place.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

import jwt

API = "https://api.github.com"


class MintError(RuntimeError):
    """The App token could not be minted."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MintError("App token API redirect refused")


def _call(method: str, path: str, bearer: str, body: dict | None = None, *, opener=None) -> dict:
    request = urllib.request.Request(
        API + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Accept": "application/vnd.github+json", "Content-Type": "application/json",
                 "X-GitHub-Api-Version": "2022-11-28", "Authorization": f"Bearer {bearer}"})
    opener = opener or urllib.request.build_opener(_NoRedirect).open
    try:
        with opener(request, timeout=30) as response:
            return json.loads(response.read(1024 * 1024))
    except urllib.error.HTTPError as error:
        raise MintError(f"App token API {method} {path}: HTTP {error.code}") from None
    except (OSError, ValueError) as error:
        raise MintError(f"App token API {method} {path}: {type(error).__name__}") from None


def mint(client_id: str, private_key: str, owner: str, *, permissions: dict[str, str],
         repositories: list[str] | None = None, opener=None, now=time.time) -> str:
    """An installation token of the App on ``owner`` with ``permissions``,
    for ``repositories`` only when they are named."""
    if not client_id or not private_key:
        raise MintError("the App client ID or private key is not set")
    issued = int(now())
    try:
        bearer = jwt.encode({"iss": client_id, "iat": issued - 60, "exp": issued + 540},
                            private_key, algorithm="RS256")
    except Exception as error:  # a key that cannot sign is a failed mint
        raise MintError(f"the App private key cannot sign: {type(error).__name__}") from None
    installation = _call("GET", f"/orgs/{owner}/installation", bearer, opener=opener).get("id")
    if not isinstance(installation, int):
        raise MintError(f"the App has no installation on {owner}")
    body: dict = {"permissions": permissions}
    if repositories:
        body["repositories"] = repositories
    token = _call("POST", f"/app/installations/{installation}/access_tokens", bearer, body,
                  opener=opener).get("token")
    if not isinstance(token, str) or not token:
        raise MintError("the App token answer names no token")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{token}")
    return token
