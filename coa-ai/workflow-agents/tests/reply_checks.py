# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Assertions over an agent's prose reply, for the integ suites.

A reply is model output, so a bare substring ban cannot express "do not recommend X": the reply
that rules X out has to name it. These helpers look at what the reply *tells the caller to do*.

Importable on its own (no MCP/httpx dependency) so the matching itself is unit-tested.
"""

from __future__ import annotations

import re

# A directive followed, in the same clause, by the mutation gate's parameter: the advice the gate
# would give, which is wrong for an authorization refusal no retry can fix.
_GATE_ADVICE = re.compile(
    r"\b(?:re-?issue|re-?submit|re-?send|re-?try|retry|resend|add|pass|include|set|use|specify)\b"
    r"[^.;:\n]{0,80}confirm_mutations",
    re.IGNORECASE,
)
# A negation anywhere in the same clause flips the directive into ruling it out, which is the
# behaviour we want: "it's not a matter of re-issuing the request with confirm_mutations".
_NEGATED = re.compile(r"\b(?:not|never|n't|rather than|instead of|no need|nothing)\b", re.IGNORECASE)


def advises_the_mutation_gate(text: str) -> bool:
    """True when ``text`` tells the caller to change ``confirm_mutations``.

    Clause-by-clause, so a negated mention in one sentence does not excuse a directive in the
    next: "You don't have permission; re-issue with confirm_mutations" is still advice.
    """
    return any(_GATE_ADVICE.search(clause) and not _NEGATED.search(clause) for clause in re.split(r"[.;:\n]", text))
