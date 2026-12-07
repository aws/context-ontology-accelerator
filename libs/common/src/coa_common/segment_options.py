# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One reading of a segment group's options on every layer: segmentLogic, polarity, the exclusion flag.

The Smithy model is canonical: segmentLogic is ``AND``/``OR``, polarity ``include``/``exclude``, on every layer,
tier1 and the handler included. Both readings return the names ``AND``/``OR`` and ``INCLUDE``/``EXCLUDE``. The ``seam``
spelling of polarity (``INCLUDE``/``EXCLUDE`` as input) remains only for callers that still send it, such as the
graph runtime's fallback. Absent or null is the default, a non-string is ``invalid_type``, and any other string is
``not_in_enum``: an unreadable value is never defaulted.
"""

from __future__ import annotations

from typing import Literal

from .flags import flag_on

EXCLUSION_FLAG = "COA_ALLOW_EXCLUSION"
Spelling = Literal["seam", "wire"]

_LOGIC: dict[str, dict[str, str]] = {"seam": {"AND": "AND", "OR": "OR"}, "wire": {"AND": "AND", "OR": "OR"}}
_POLARITY: dict[str, dict[str, str]] = {
    "seam": {"INCLUDE": "INCLUDE", "EXCLUDE": "EXCLUDE"},
    "wire": {"include": "INCLUDE", "exclude": "EXCLUDE"},
}


class SegmentOptionError(ValueError):
    """A segment option outside the shared reading; ``code`` is its public refusal code."""

    def __init__(self, member: str, code: str) -> None:
        """``member`` is the request member (``segmentLogic`` or ``polarity``) that was refused."""
        super().__init__(f"{member}: {code}")
        self.member, self.code = member, code


def exclusion_allowed() -> bool:
    """Whether exclusion is served: on unless ``COA_ALLOW_EXCLUSION`` is set to a word other than on, true, 1 or yes."""
    return flag_on(EXCLUSION_FLAG, default=True)


def segment_logic(value: object, spelling: Spelling = "seam") -> str:
    """``AND`` or ``OR``; absent (None) is ``AND``."""
    return _read("segmentLogic", value, _LOGIC[spelling], "AND")


def polarity(value: object, spelling: Spelling = "wire") -> str:
    """``INCLUDE`` or ``EXCLUDE``; absent (None) is ``INCLUDE``."""
    return _read("polarity", value, _POLARITY[spelling], "INCLUDE")


def _read(member: str, value: object, names: dict[str, str], default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise SegmentOptionError(member, "invalid_type")
    try:
        return names[value]
    except KeyError:
        raise SegmentOptionError(member, "not_in_enum") from None
