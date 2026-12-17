# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The AgentCore runtime session a caller's requests share.

AgentCore runs each runtime session in its own microVM. An invocation that names no session (the
``X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`` header) starts a new one, so every call would pay the Context
Manager's start-up and lose its in-memory caches (governed catalog, value dictionaries, ontology context). A caller
that always names the same session reaches the same microVM while it lives (AgentCore ends an idle session after its
idle timeout).

The id is derived from the caller's user id, the token's ``sub``: the web app's ``deriveRuntimeSessionId``
(``web-app/src/utils/runtime-session-id.ts``) and the MCP server (``coa_mcp.clients.context_manager``) derive the same
id, so one user's REST, MCP and Playground requests reach the same microVM.
"""

from __future__ import annotations

import base64
import json
import re

SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"

# A sub that is a safe session id and header value: UUIDs, Okta ``00u...`` ids and plain usernames. Another IdP's
# ``sub`` (``auth0|abc``, an email, a control character) names no session: AgentCore picks the instance, as it did
# before this existed.
_SAFE_SUB = re.compile(r"[A-Za-z0-9_-]+")

# AgentCore's bounds on a runtime session id (a 400 outside them).
SESSION_ID_MIN_LENGTH = 33
SESSION_ID_MAX_LENGTH = 256


def runtime_session_id(bearer_token: str) -> str | None:
    """The caller's runtime session id: the token's ``sub`` behind a three-digit length prefix, padded with ``0``.

    The prefix keeps it injective (padding alone would put "noah" and "noah0" on one session). None without a ``sub``,
    or with one that cannot be a header or an id (not ASCII, too long): AgentCore then picks the instance. The claim
    is read without verification: it only chooses the instance, and AgentCore's inbound authorizer verifies the token.
    """
    try:
        segment = bearer_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except (IndexError, ValueError, RecursionError):
        return None
    sub = claims.get("sub") if isinstance(claims, dict) else None
    if not isinstance(sub, str) or _SAFE_SUB.fullmatch(sub) is None:
        return None
    session_id = f"{len(sub):03d}-{sub}".ljust(SESSION_ID_MIN_LENGTH, "0")
    return session_id if len(session_id) <= SESSION_ID_MAX_LENGTH else None
