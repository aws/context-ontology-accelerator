# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The stored-term check never names, asks about or hints at a predicate the caller's grant denies.

A denied predicate stays out of the T-Box, so it stays out of the hierarchy the prompt shows and the strategy checks:
no ASK is sent for it, and neither the rewrite hint nor the trace names it, whatever another caller's check found.
"""

from __future__ import annotations

import pytest
from coa_serve.tier2.ontop.nl_to_sparql import _without_properties
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector

from .sparql_fakes import platform_neptune  # noqa: F401 - pytest fixture
from .test_sparql_stored_terms import (
    _CHILD_QUERY,
    _GENRE,
    _HAS,
    _HIERARCHY,
    _NETWORK,
    _O,
    _PARENT_QUERY,
    _strategy,
    _translation,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("platform_neptune")]

DENIES_NETWORK = {"columnDenylist": {"src-g1": [_NETWORK]}}


def test_the_t_box_hierarchy_leaves_out_a_denied_child_and_a_denied_parent() -> None:
    tbox = TBoxContext(classes=[{"uri": _O + "Household"}], properties=[], hierarchy=dict(_HIERARCHY))
    assert _without_properties(tbox, frozenset({_NETWORK})).hierarchy[_HAS] == (_GENRE,)
    assert _HAS not in _without_properties(tbox, frozenset({_HAS})).hierarchy


async def test_a_denied_child_is_never_hinted_or_traced_even_after_another_caller_checked_it() -> None:
    """An unrestricted caller's check caches that the child holds data; the restricted caller still never sees it."""
    strategy, translator, client = _strategy(
        [_translation(_PARENT_QUERY), _translation(_CHILD_QUERY)] * 2, {_HAS: False, _GENRE: True, _NETWORK: True}
    )
    unrestricted = StrategyContext(embedding=None, options={}, trace=TraceCollector(), deadline=None, profile={})
    await strategy.resolve("households with a comedy affinity", "ns", unrestricted)
    asked_before = client.ask.await_count
    trace = TraceCollector()
    restricted = StrategyContext(embedding=None, options={}, trace=trace, deadline=None, profile=DENIES_NETWORK)
    await strategy.resolve("households with a comedy affinity", "ns", restricted)
    later = [call.args[0] for call in client.ask.await_args_list[asked_before:]]
    assert not any(f"<{_NETWORK}>" in sparql for sparql in later)
    hint = translator.translate.await_args_list[3].kwargs["vkg_error_hint"]
    assert _GENRE in hint and _NETWORK not in hint
    assert all(_NETWORK not in repr(step.detail) for step in trace.steps)
