# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``ANY_REASON``: stands for the plain-language ``message`` every refusal of EvaluateMetrics carries.

A test that pins a refusal's whole wire body sets ``"message": ANY_REASON``: any sentence satisfies it, none at all
does not.
"""

from __future__ import annotations


class _Reason:
    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and len(other.strip()) > 10

    def __hash__(self) -> int:
        return 0

    def __repr__(self) -> str:
        return "<a plain-language reason>"


ANY_REASON = _Reason()
