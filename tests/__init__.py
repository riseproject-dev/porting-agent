# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT

# A read answered with a gateway error is sent again after a wait
# (``collect.GATEWAY_RETRY_SECONDS``); the tests never wait.
from pipeline import collect  # noqa: E402

collect.GATEWAY_RETRY_SECONDS = 0
