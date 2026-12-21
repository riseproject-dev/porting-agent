# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The tokens of the fork organization's App, which the controller mints
itself, each just before the call that needs it and restricted to the one
fork (``app_token.mint``).

The App's client ID and private key leave the environment when the minter is
made, before anything else of the tick runs. A mint is a write like any
other (``collect.write``): it is logged, and a dry run stops the effect that
needs the token there (``collect.DryRun``), before anything is sent.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from pipeline import app_token, collect
from pipeline.common import FORK_ORG

CLIENT_ID_ENV = "RISEPROJECT_UPSTREAMING_APP_CLIENT_ID"
PRIVATE_KEY_ENV = "RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY"


def fork_minter() -> Callable[[dict, list[str] | None], str]:
    """``mint(permissions, repositories)`` for the tokens of the fork
    organization's App. Each call mints once; a failure raises
    ``app_token.MintError`` and no other token is ever taken in its place."""
    client_id = os.environ.pop(CLIENT_ID_ENV, "")
    private_key = os.environ.pop(PRIVATE_KEY_ENV, "")

    def mint(permissions: dict, repositories: list[str] | None) -> str:
        scope = ",".join(repositories) if repositories else "(no repository)"
        collect.write("MINT", f"{FORK_ORG} {scope}", permissions)
        return app_token.mint(client_id, private_key, FORK_ORG, permissions=permissions,
                              repositories=repositories)

    return mint
