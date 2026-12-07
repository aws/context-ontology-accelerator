# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep a credential secret on the server it was first registered for, within a namespace.

Once a JDBC source exists, its host, port, engine and secret cannot change (see
``_JDBC_IMMUTABLE_FIELDS`` in ``coa_sources.api.database_routes``). This module applies the
same rule across sources. The first source in a namespace to use a secret binds it to that
source's host, port and engine. Any later source in the namespace that uses the secret must
name the same server.

A binding outlives its source. It is recorded in the sources table under
``PK=SECRETDEST#<namespaceId>`` when a source first uses the secret. It is also recorded
before a source stops holding the secret: when the source is deleted, or when an update
clears or replaces its secret. So a source that predates the rule leaves its binding behind,
and deleting a source does not free its credential for another server.

Every comparison uses stored source fields or binding records; none reads the secret's value.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

BINDING_PK_PREFIX = "SECRETDEST#"

# arn:<partition>:secretsmanager:<region>:<account>:secret:<name>
_SECRET_ARN = re.compile(r"^arn:([^:]+):secretsmanager:[^:]*:(\d{12}):secret:(.+)$")
# Secrets Manager appends a hyphen and six random characters to a secret's name in its
# full ARN, and resolves the ARN without them (the partial ARN) to the same secret.
_RANDOM_SUFFIX = re.compile(r"^-[A-Za-z0-9]{6}$")


@dataclass(frozen=True)
class SecretRef:
    """A secret as named by an ARN.

    The region is not part of it: a replica of a secret in another region has the same
    name and the same value.
    """

    partition: str
    account: str
    name: str

    @classmethod
    def parse(cls, secret_arn: object) -> SecretRef | None:
        """Parse an ARN, or return ``None`` when it is not a Secrets Manager secret ARN (or not a string)."""
        if not isinstance(secret_arn, str):
            return None
        match = _SECRET_ARN.match(secret_arn.strip())
        if match is None:
            return None
        partition, account, name = match.groups()
        return cls(partition=partition, account=account, name=name.lower())

    @property
    def key(self) -> str:
        """Sort key for this spelling's binding record."""
        return f"{self.partition}:{self.account}:{self.name}"

    def same_secret(self, other: SecretRef) -> bool:
        """Whether both ARNs can resolve to one secret: equal, or one is the other plus a random suffix."""
        if (self.partition, self.account) != (other.partition, other.account):
            return False
        if self.name == other.name:
            return True
        shorter, longer = sorted((self.name, other.name), key=len)
        return longer.startswith(shorter) and bool(_RANDOM_SUFFIX.match(longer[len(shorter) :]))


@dataclass(frozen=True)
class JdbcDestination:
    """The server a JDBC source sends its credential to."""

    host: str
    port: str
    engine: str

    @classmethod
    def of(cls, host: Any, port: Any, engine: Any) -> JdbcDestination:
        """Normalise as the server sees them: hostnames are case-insensitive and may end in a dot."""
        return cls(
            host=str(host or "").strip().rstrip(".").lower(),
            port=str(port or "").strip(),
            engine=str(getattr(engine, "value", engine) or "").strip().upper(),
        )


@dataclass(frozen=True)
class SecretBinding:
    """A secret, the server it is bound to, and the source that bound it."""

    secret: SecretRef
    destination: JdbcDestination
    source_id: str
    source_name: str

    def conflicts_with(self, secret: SecretRef, destination: JdbcDestination) -> bool:
        """Whether this binding holds ``secret`` for a server other than ``destination``."""
        return self.secret.same_secret(secret) and self.destination != destination


def stored_configuration(item: dict[str, Any]) -> dict[str, Any]:
    """The source row's ``configuration`` blob, or ``{}`` when it is absent or unreadable."""
    try:
        stored = json.loads(item.get("configuration") or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return stored if isinstance(stored, dict) else {}


def binding_of_source(item: dict[str, Any]) -> SecretBinding | None:
    """The binding a stored source row holds, or ``None`` when it stores no secret.

    A row that stores a secret but no host, port or engine (another sub-type, or a
    malformed row) yields an empty destination, which no JDBC source matches.
    """
    stored = stored_configuration(item)
    secret = SecretRef.parse(stored.get("credentialSecretArn"))
    if secret is None:
        return None
    return SecretBinding(
        secret=secret,
        destination=JdbcDestination.of(stored.get("host"), stored.get("port"), stored.get("engine")),
        source_id=str(item.get("sourceId") or ""),
        source_name=str(item.get("name") or ""),
    )


def binding_record(namespace_id: str, binding: SecretBinding) -> dict[str, Any]:
    """The item that records ``binding`` for ``namespace_id``."""
    return {
        "PK": f"{BINDING_PK_PREFIX}{namespace_id}",
        "SK": binding.secret.key,
        "host": binding.destination.host,
        "port": binding.destination.port,
        "engine": binding.destination.engine,
        "sourceId": binding.source_id,
        "sourceName": binding.source_name,
    }


def binding_from_record(item: dict[str, Any]) -> SecretBinding | None:
    """Read a binding record back; ``None`` for a record whose key does not parse."""
    partition, _, rest = str(item.get("SK") or "").partition(":")
    account, _, name = rest.partition(":")
    if not (partition and account and name):
        return None
    return SecretBinding(
        secret=SecretRef(partition=partition, account=account, name=name),
        destination=JdbcDestination.of(item.get("host"), item.get("port"), item.get("engine")),
        source_id=str(item.get("sourceId") or ""),
        source_name=str(item.get("sourceName") or ""),
    )


def find_conflict(
    bindings: Iterable[SecretBinding],
    secret: SecretRef,
    destination: JdbcDestination,
) -> SecretBinding | None:
    """The first binding of ``secret`` to a server other than ``destination``."""
    return next((binding for binding in bindings if binding.conflicts_with(secret, destination)), None)
