# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A partial SQL value catalog cannot disambiguate a bare label across fragment classes."""

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.exceptions import NoResultError
from coa_serve.models import InvokeRequest
from coa_serve.tier1.metric_types import Filter, MetricParameter, Op, ParamType
from coa_serve.tier1.value_index import SqlValueIndex
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_orchestrator_fragment import _DEF, _fragment_orch

pytestmark = pytest.mark.unit


def _service(brand):
    definitions = []
    for cls, allowed in (("app", ("Orange",)), ("brand", ())):
        fragment = replace(
            _DEF.fragment,
            name=f"{cls}_affinity",
            parameters={
                "target": MetricParameter("target", ParamType.ENTITY, entity_class=cls, allowed_values=allowed)
            },
            filters=(Filter(f"p.{cls}", Op.EQ, param="target"),),
        )
        definitions.append(
            replace(
                _DEF,
                metric_id=f"demo:{cls}",
                name=fragment.name,
                fragment=fragment,
                synonyms=[f"{cls} affinity", "preferring"],
            )
        )
    service = _fragment_orch(definitions)
    authorizer = MagicMock(wraps=NullCedarAuthorizer())
    authorizer.can_view_source.return_value = True
    service._firewall = SQLFirewall(cedar_authorizer=authorizer)

    async def rows(sql, *args):
        if "DISTINCT brand" in sql:
            if isinstance(brand, Exception):
                raise brand
            return brand
        return [{"v": "Orange"}] if "DISTINCT app" in sql else []

    reader = AsyncMock(side_effect=rows)
    service._value_provider = SqlValueIndex(reader, max_values=2)
    return service, reader


async def _ask(service, phrase, *, execute):
    request = InvokeRequest(
        query=f"how many members {phrase}?",
        namespace="demo",
        options={"tierOverride": 1, "execute": execute, "includeDebugInfo": True},
    )
    return (await service.resolve(request)).result.query_used


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "brand",
    [TimeoutError(), None, [{"v": "A"}, {"v": "B"}], [{"v": "Orange"}]],
    ids=["timeout", "denied", "capped", "actual-collision"],
)
async def test_unread_or_colliding_class_cannot_make_a_bare_label_unique(brand):
    service, reader = _service(brand)
    assert await _ask(service, "have Orange", execute=False) is None
    assert ".app = 'Orange'" in await _ask(service, "have app affinity Orange", execute=False)
    reader.assert_not_awaited()
    for phrase in ("have Orange", "preferring Orange"):
        with pytest.raises(NoResultError):
            await _ask(service, phrase, execute=True)
        assert await _ask(service, phrase, execute=False) is None
    service._query_executor.execute.assert_not_awaited()
    await _ask(service, "have app affinity Orange", execute=True)
    assert ".app = 'Orange'" in service._query_executor.execute.call_args.args[0]
    assert reader.await_count == 3


@pytest.mark.asyncio
async def test_fully_read_empty_competing_class_allows_bare_lookup():
    service, reader = _service([])
    await _ask(service, "have Orange", execute=True)
    assert ".app = 'Orange'" in service._query_executor.execute.call_args.args[0]
    assert ".app = 'Orange'" in await _ask(service, "have Orange", execute=False)
    assert reader.await_count == 3


@pytest.mark.asyncio
async def test_model_cannot_supply_a_missing_class_on_partial_evidence():
    from coa_serve.tier1.matcher.llm import LLMMatcher

    service, _ = _service(None)
    extractor = AsyncMock()
    service._fragment_matcher = LLMMatcher(extractor)
    with pytest.raises(NoResultError):
        await _ask(service, "have Orange", execute=True)
    await _ask(service, "have app affinity Orange", execute=True)
    assert ".app = 'Orange'" in service._query_executor.execute.call_args.args[0]
    extractor.extract.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "cap", "phrase", "matches"),
    [
        (["Orange (O1)"], 1, "Orange", False),
        (["Orange (O1)", "Orange (O2)"], 8, "Orange", False),
        (["Amazon Prime Video Originals"], 1, "Prime Video", False),
        (["Orange"], 1, "orange", False),
        (["Orange (O1)"], 8, "Orange", False),  # "Orange" covers under 80% of the letters of the whole name
        (["Orange"], 8, "Orange", True),
    ],
)
async def test_a_partial_class_cannot_establish_an_alias_is_unique(stored, cap, phrase, matches):
    service, _ = _service([])

    async def rows(sql, *args):
        return [{"v": value} for value in stored] if "DISTINCT app" in sql else []

    service._value_provider = SqlValueIndex(rows, max_values=cap)
    question = f"have app affinity {phrase}"
    if matches:
        await _ask(service, question, execute=True)
        assert stored[0] in service._query_executor.execute.call_args.args[0]
    else:
        with pytest.raises(NoResultError):
            await _ask(service, question, execute=True)
        assert await _ask(service, question, execute=False) is None
        service._query_executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_cold_preview_cannot_take_a_derived_name_from_an_open_class():
    service, reader = _service([])
    definitions = service._metric_resolver.fragment_definitions.return_value
    app = definitions[0]
    parameter = replace(app.fragment.parameters["target"], allowed_values=("Orange (O1)",))
    definitions[0] = replace(app, fragment=replace(app.fragment, parameters={"target": parameter}))
    assert await _ask(service, "have app affinity Orange", execute=False) is None
    reader.assert_not_awaited()
    service._query_executor.execute.assert_not_awaited()
