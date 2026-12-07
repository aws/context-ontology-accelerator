# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Envelope storage: one JSON record per object, plus a permanent revision-digest history.

An envelope is ``{formatVersion, kind, revision, document}`` plus service facts
(``definedBy``, ``updatedBy``). Reading never rewrites a record. A record this
reader cannot parse is reported as ``corrupt_record``; one with a newer ``formatVersion``
than this reader supports is refused with ``schema_validation`` and never read partially.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from coa_common.governed_model.refusals import CORRUPT_RECORD, SCHEMA_VALIDATION, UNKNOWN_REFERENCE, ModelError

FORMAT_VERSION = 1
"""The lowest (and only) version that represents every current object kind."""

Key = tuple[str, str, str]


@dataclass(frozen=True)
class Stored:
    """One decoded envelope."""

    revision: int
    document: dict[str, Any]
    facts: dict[str, Any] = field(default_factory=dict)
    format_version: int = FORMAT_VERSION


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _parse(raw: str, kind: str) -> Stored:
    try:
        envelope = json.loads(raw, parse_float=Decimal)
        version, revision, document = envelope["formatVersion"], envelope["revision"], envelope["document"]
    except (ValueError, TypeError, KeyError) as exc:
        raise ModelError(CORRUPT_RECORD, f"stored {kind} record cannot be parsed: {exc}") from exc
    if not isinstance(version, int) or isinstance(version, bool) or version > FORMAT_VERSION:
        raise ModelError(SCHEMA_VALIDATION, f"stored {kind} has formatVersion {version!r}; this reader supports 1")
    if envelope.get("kind") != kind or not isinstance(revision, int) or not isinstance(document, dict):
        raise ModelError(CORRUPT_RECORD, f"stored {kind} record has an inconsistent envelope")
    facts = {k: v for k, v in envelope.items() if k not in ("formatVersion", "kind", "revision", "document")}
    return Stored(revision, document, facts, version)


class EnvelopeStore:
    """In-memory records keyed by (namespace, kind, key), with revision history."""

    def __init__(self) -> None:
        """Start empty."""
        self._records: dict[Key, str] = {}
        self._history: dict[tuple[str, str, str, int], str] = {}

    def put(self, key: Key, document: dict[str, Any], revision: int, facts: dict[str, Any] | None = None) -> None:
        """Write one envelope and bind ``(key, revision)`` to its digest."""
        envelope = {"formatVersion": FORMAT_VERSION, "kind": key[1], "revision": revision, "document": document}
        raw = json.dumps({**envelope, **(facts or {})}, sort_keys=True)
        self._records[key] = raw
        self._history[(*key, revision)] = _digest(raw)

    def get(self, key: Key) -> Stored:
        """Parse one stored envelope."""
        raw = self._records.get(key)
        if raw is None:
            raise ModelError(UNKNOWN_REFERENCE, f"no {key[1]} {key[2]!r} in namespace {key[0]!r}")
        return _parse(raw, key[1])

    def exists(self, key: Key) -> bool:
        """Whether a record is stored under ``key``."""
        return key in self._records

    def delete(self, key: Key) -> None:
        """Remove the current record; its revision history stays bound."""
        self._records.pop(key, None)

    def next_revision(self, key: Key) -> int:
        """The revision a newly created record under ``key`` starts at (never reuses a bound one)."""
        return 1 + max((r for (*k, r) in self._history if tuple(k) == key), default=0)

    def keys(self, namespace: str, kind: str) -> list[str]:
        """Every key of ``kind`` stored in ``namespace``."""
        return sorted(k for ns, kd, k in self._records if ns == namespace and kd == kind)

    def raw(self, key: Key) -> str:
        """The stored bytes of one record."""
        return self._records[key]

    def load_raw(self, key: Key, raw: str) -> None:
        """Load one record as found in a backing store (an import seam; nothing is validated)."""
        self._records[key] = raw

    def revision_digest(self, key: Key, revision: int) -> str:
        """The digest permanently bound to ``(key, revision)``."""
        digest = self._history.get((*key, revision))
        if digest is None:
            raise ModelError(UNKNOWN_REFERENCE, f"{key[1]} {key[2]!r} has no revision {revision}")
        return digest

    def digest(self) -> str:
        """A digest over every current record."""
        return _digest(json.dumps(sorted(self._records.items())))

    def snapshot(self) -> tuple[dict[Key, str], dict[tuple[str, str, str, int], str]]:
        """Copy the state, so a refused change can be undone completely."""
        return dict(self._records), dict(self._history)

    def restore(self, state: tuple[dict[Key, str], dict[tuple[str, str, str, int], str]]) -> None:
        """Return to a snapshot."""
        self._records, self._history = dict(state[0]), dict(state[1])
