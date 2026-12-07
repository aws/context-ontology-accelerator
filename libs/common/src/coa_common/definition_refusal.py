# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A refused definition, located: the typed code, the JSON pointer of the offending element, and the rule.

``DefinitionRefused`` is a ``ValueError`` whose text is the messages as before, so every existing 400 path still
catches it; a write handler that knows it answers ``code``, ``path`` and ``rule`` beside the message.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Located:
    """One refused element: its stable code, RFC 6901 pointer into the request body, rule id and message."""

    code: str
    path: str
    rule: str
    message: str


class DefinitionRefused(ValueError):
    """A definition refusal that carries where and why; its text is the messages joined, as before."""

    def __init__(self, refusals: Sequence[Located]) -> None:
        """Carry ``refusals`` (at least one), first one first."""
        self.refusals = tuple(refusals)
        super().__init__("; ".join(r.message for r in self.refusals))


def pointer(base: str, *tokens: object) -> str:
    """``base`` extended by each token, escaped per RFC 6901 (``~`` as ``~0``, ``/`` as ``~1``)."""
    return base + "".join("/" + str(t).replace("~", "~0").replace("/", "~1") for t in tokens)
