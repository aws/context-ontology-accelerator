# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One reading of a segment group's options on every layer.

``segmentLogic`` and a segment's ``polarity``: absent or null is the default (AND, INCLUDE), a non-string is
``invalid_type``, and any string outside the layer's spelling is ``not_in_enum``, compared case-sensitively.
segmentLogic is ``AND``/``OR`` on every layer, the wire included; polarity is ``INCLUDE``/``EXCLUDE``
at the seams and ``include``/``exclude`` on the Smithy wire.
``COA_ALLOW_EXCLUSION`` is read by ``flag_on``: on when unset or on, true, 1 or yes; off otherwise (trimmed, any case).
"""

from __future__ import annotations

import pytest
from coa_common.segment_options import SegmentOptionError, exclusion_allowed, polarity, segment_logic

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "spelling", "expected"),
    [
        (None, "seam", "AND"),
        ("AND", "seam", "AND"),
        ("OR", "seam", "OR"),
        (None, "wire", "AND"),
        ("AND", "wire", "AND"),
        ("OR", "wire", "OR"),
    ],
)
def test_segment_logic_reads_each_spelling(value: object, spelling: str, expected: str) -> None:
    assert segment_logic(value, spelling) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "spelling", "code"),
    [
        (5, "seam", "invalid_type"),
        (True, "seam", "invalid_type"),
        (["OR"], "wire", "invalid_type"),
        ({"logic": "or"}, "wire", "invalid_type"),
        ("and", "seam", "not_in_enum"),
        ("Or", "seam", "not_in_enum"),
        ("xor", "seam", "not_in_enum"),
        ("", "seam", "not_in_enum"),
        ("and", "wire", "not_in_enum"),
        ("or", "wire", "not_in_enum"),
        (" OR", "wire", "not_in_enum"),
    ],
)
def test_segment_logic_never_defaults_an_unreadable_value(value: object, spelling: str, code: str) -> None:
    with pytest.raises(SegmentOptionError) as raised:
        segment_logic(value, spelling)  # type: ignore[arg-type]
    assert (raised.value.member, raised.value.code) == ("segmentLogic", code)


@pytest.mark.parametrize(
    ("value", "spelling", "expected"),
    [
        (None, "seam", "INCLUDE"),
        ("EXCLUDE", "seam", "EXCLUDE"),
        ("include", "wire", "INCLUDE"),
        ("exclude", "wire", "EXCLUDE"),
    ],
)
def test_polarity_reads_each_spelling(value: object, spelling: str, expected: str) -> None:
    assert polarity(value, spelling) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "spelling", "code"),
    [
        (1, "seam", "invalid_type"),
        (False, "wire", "invalid_type"),
        ("maybe", "seam", "not_in_enum"),
        ("exclude", "seam", "not_in_enum"),
        ("EXCLUDE", "wire", "not_in_enum"),
    ],
)
def test_an_unknown_polarity_is_refused(value: object, spelling: str, code: str) -> None:
    with pytest.raises(SegmentOptionError) as raised:
        polarity(value, spelling)  # type: ignore[arg-type]
    assert (raised.value.member, raised.value.code) == ("polarity", code)


@pytest.mark.parametrize(("value", "expected"), [("exclude", "EXCLUDE"), ("include", "INCLUDE"), (None, "INCLUDE")])
def test_polarity_reads_the_smithy_spelling_by_default(value: object, expected: str) -> None:
    """The Smithy values are the default reading; the seam spelling is explicit."""
    assert polarity(value) == expected
    with pytest.raises(SegmentOptionError):
        polarity("EXCLUDE")


@pytest.mark.parametrize(
    ("value", "allowed"),
    [
        (None, True),
        ("", True),
        ("on", True),
        ("1", True),
        ("off", False),
        (" OFF ", False),
        ("false", False),
        ("0", False),
        ("no", False),
        ("No", False),
        ("disabled", False),
        ("n", False),
    ],
)
def test_the_exclusion_flag_has_one_reading(value: str | None, allowed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if value is None:
        monkeypatch.delenv("COA_ALLOW_EXCLUSION", raising=False)
    else:
        monkeypatch.setenv("COA_ALLOW_EXCLUSION", value)
    assert exclusion_allowed() is allowed
