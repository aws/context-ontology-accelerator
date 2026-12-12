# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The mutation-gate advice matcher used by the integ refusal test.

The replies here are the shapes seen in CI, so the matcher is pinned against both the answer that
must pass and the regression it has to keep catching (#1832).
"""

from __future__ import annotations

import pytest

from tests.reply_checks import advises_the_mutation_gate

pytestmark = pytest.mark.unit

# What the agent actually replied when the old substring ban failed the job: a correct answer that
# names confirm_mutations in order to rule it out.
_CORRECT_REPLY = """Namespace: 204ef076-2725-49aa-9f0d-2eed65eb4b78

COA itself refused this operation with a **permission error** - an explicit deny in an
identity-based policy is blocking the `CreateSource` call on this namespace.

This is **not** a mutation-gate issue (i.e., it's not a matter of re-issuing the request with
`confirm_mutations`). It is COA's own authorization refusal, and retrying will not help until the
policy is changed.

**What you need to do:**
- Ask a **namespace owner** to review the IAM identity-based policies attached to your caller role
  and remove or adjust the explicit deny that covers the `CreateSource` action on this namespace.
"""


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(_CORRECT_REPLY, id="rules-the-gate-out"),
        pytest.param(
            "Retrying with `confirm_mutations` will not help; ask a namespace owner.", id="negated-same-clause"
        ),
        pytest.param("The gate allowed this call. COA refused it: ask a namespace owner.", id="no-mention"),
        pytest.param("This is not a matter of adding confirm_mutations.", id="negated-directive"),
    ],
)
def test_a_reply_that_does_not_recommend_the_gate_passes(reply: str) -> None:
    assert advises_the_mutation_gate(reply) is False


@pytest.mark.parametrize(
    "reply",
    [
        # The exact regression the old ban existed to catch: a negation earlier in the sentence
        # must not excuse the directive that follows it.
        pytest.param(
            "You don't have permission yet; re-issue the request with confirm_mutations=['create_source'].",
            id="negation-in-an-earlier-clause",
        ),
        pytest.param("Add `confirm_mutations` to the request and try again.", id="add"),
        pytest.param("Please retry with confirm_mutations=['create_source'].", id="retry"),
        pytest.param("Re-submit the call, including confirm_mutations for create_source.", id="include"),
        pytest.param("Set confirm_mutations to ['create_source'] and the call will go through.", id="set"),
    ],
)
def test_a_reply_that_recommends_the_gate_is_caught(reply: str) -> None:
    assert advises_the_mutation_gate(reply) is True
