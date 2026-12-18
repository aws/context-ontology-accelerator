# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1 reads a question once over the whole catalog: one model call for every entity, not one per entity.

The rule-based matcher still reads each entity (milliseconds); the entities it cannot read go to the model together,
and each reading the model gives is grounded against its own entity. So the route chooses between entities exactly as
before, with one model call per question.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import structlog.testing
from coa_serve.clients.base import ConverseResult
from coa_serve.tier1.governed_route import GovernedCatalogReader, GovernedTier1
from coa_serve.tier1.matcher.base import EntityQuestion, MatchDecline, match_entities
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.llm import LLMMatcher, MetricCatalog, ProposedIntent
from coa_serve.tier1.matcher.llm.extractor import MAX_BATCH_TOKENS, LLMIntentExtractor
from coa_serve.tier1.matcher.llm.intent import ProposedReadings
from coa_serve.tier1.matcher.llm.parser import parse_readings
from coa_serve.tier1.matcher.llm.prompt import ENTITIES_SYSTEM_PROMPT, SYSTEM_PROMPT, PromptBuilder
from coa_serve.tier1.matcher.timing import MatchTiming, measuring_each, note_model_call
from coa_serve.tier1.metric_types import ResolvedCall
from coa_serve.trace import TraceCollector

from .metric_route_stub import route_client
from .test_governed_route import API, _ask, _Route, _two_entities
from .test_llm_matcher import _defs, _values

pytestmark = pytest.mark.unit

_NETFLIX = {"metric": "appAffinity", "params": {"value": "Netflix"}}


def _reading(entity: str, **kw: object) -> dict:
    return {"entity": entity, "decline": None, "conditions": [_NETFLIX], "member_filters": [], **kw}


def _entities(*names: str) -> list[EntityQuestion]:
    return [EntityQuestion(n, _defs(), _values()) for n in names]


class _Readings:
    """A model stand-in for several entities at once, counting its calls."""

    def __init__(self, reply: dict | Exception) -> None:
        self.reply = reply
        self.many: list[list[str]] = []  # the entities of each several-entity call
        self.single = 0

    async def extract(self, question: str, catalog: object, values: object, language: str) -> ProposedIntent:
        self.single += 1
        return ProposedIntent.model_validate({"conditions": [_NETFLIX]})

    async def extract_entities(self, question: str, entities: list, language: str) -> ProposedReadings:
        self.many.append([name for name, _, _ in entities])
        if isinstance(self.reply, Exception):
            raise self.reply
        return ProposedReadings.model_validate(self.reply)


async def _read(extractor: _Readings, names: tuple[str, ...], question: str = "housemates who use Netflix"):
    timings = [MatchTiming() for _ in names]
    results = await match_entities(LLMMatcher(extractor), question, _entities(*names), "en", timings)  # type: ignore[arg-type]
    return results, timings


async def test_several_entities_are_read_in_one_model_call_and_each_reading_is_grounded() -> None:
    extractor = _Readings({"entities": [_reading("a"), _reading("b")], "subjects": ["housemates"]})
    (a, b), timings = await _read(extractor, ("a", "b"))
    assert extractor.many == [["a", "b"]] and extractor.single == 0
    for result in (a, b):
        assert isinstance(result, ResolvedCall) and result.matched_by == "llm"
        assert result.subjects == ("housemates",)  # the question-wide reading reaches every entity
    assert [t.model_entities for t in timings] == [2, 2] and all(t.model_called for t in timings)


async def test_an_entity_the_model_leaves_out_declines_and_the_others_stand() -> None:
    extractor = _Readings({"entities": [_reading("a")], "subjects": ["housemates"]})
    (a, b), _ = await _read(extractor, ("a", "b"))
    assert isinstance(a, ResolvedCall)
    assert isinstance(b, MatchDecline) and "no reading" in b.reason and b.subjects == ("housemates",)


async def test_a_reading_that_declines_keeps_its_own_reason() -> None:
    # The prompt asks for a reading of every entity: one the question is not about declines with its own reason,
    # as it did when it was read alone (an ambiguity reason included).
    said = "'Harbor' names a genre and a topic; the question does not say which"
    extractor = _Readings({"entities": [_reading("a"), _reading("b", decline=said, conditions=[])]})
    (a, b), _ = await _read(extractor, ("a", "b"))
    assert isinstance(a, ResolvedCall) and isinstance(b, MatchDecline) and b.reason.endswith(said)


async def test_one_malformed_reading_declines_only_its_entity() -> None:
    extractor = _Readings({"entities": [_reading("a"), {"entity": "b", "nonsense": 1}]})
    (a, b), _ = await _read(extractor, ("a", "b"))
    assert isinstance(a, ResolvedCall)
    assert isinstance(b, MatchDecline) and "nonsense" in b.reason


async def test_an_entity_named_in_another_case_is_that_entity() -> None:
    extractor = _Readings({"entities": [_reading("Member"), _reading("partnerMember")]})
    results, _ = await _read(extractor, ("member", "partnerMember"))
    assert all(isinstance(r, ResolvedCall) for r in results)


async def test_a_reply_declining_the_whole_question_declines_every_entity_and_keeps_its_subjects() -> None:
    extractor = _Readings({"decline": "OR between values", "entities": [], "subjects": ["housemates"]})
    results, _ = await _read(extractor, ("a", "b"))
    for r in results:
        assert isinstance(r, MatchDecline) and r.reason == "OR between values" and r.subjects == ("housemates",)


async def test_a_grounding_error_declines_only_its_entity(monkeypatch: pytest.MonkeyPatch) -> None:
    real = LLMMatcher._ground

    def ground(question, catalog, values, language, proposed):  # type: ignore[no-untyped-def]
        if values is broken:
            raise ValueError("boom")
        return real(question, catalog, values, language, proposed)

    broken = _values()
    monkeypatch.setattr(LLMMatcher, "_ground", staticmethod(ground))
    entities = [EntityQuestion("a", _defs(), _values()), EntityQuestion("b", _defs(), broken)]
    timings = [MatchTiming(), MatchTiming()]
    extractor = _Readings({"entities": [_reading("a"), _reading("b")]})
    a, b = await match_entities(LLMMatcher(extractor), "housemates who use Netflix", entities, "en", timings)  # type: ignore[arg-type]
    assert isinstance(a, ResolvedCall) and isinstance(b, MatchDecline) and "grounding failed" in b.reason


async def test_an_entity_read_twice_declines_and_the_others_stand() -> None:
    other = _reading("a", conditions=[{"metric": "appAffinity", "params": {"value": "Amazon Prime Video"}}])
    extractor = _Readings({"entities": [_reading("a"), other, _reading("b")]})
    (a, b), _ = await _read(extractor, ("a", "b"))
    assert isinstance(a, MatchDecline) and isinstance(b, ResolvedCall)


async def test_a_reading_naming_an_entity_not_asked_about_is_ignored() -> None:
    extractor = _Readings({"entities": [_reading("a"), _reading("zz"), _reading("b")]})
    results, _ = await _read(extractor, ("a", "b"))
    assert len(results) == 2 and all(isinstance(r, ResolvedCall) for r in results)


async def test_a_failed_model_call_declines_every_entity_it_read() -> None:
    extractor = _Readings(TimeoutError())
    results, timings = await _read(extractor, ("a", "b"))
    assert all(isinstance(r, MatchDecline) and "model call failed" in r.reason for r in results)
    assert all(t.model_called for t in timings)  # the call was made, and its time is recorded


async def test_a_reading_that_does_not_ground_declines_only_its_entity() -> None:
    unknown = _reading("b", conditions=[{"metric": "noSuchMetric", "params": {}}])
    extractor = _Readings({"entities": [_reading("a"), unknown]})
    (a, b), _ = await _read(extractor, ("a", "b"))
    assert isinstance(a, ResolvedCall) and isinstance(b, MatchDecline)


async def test_one_entity_left_to_ask_uses_the_single_entity_prompt() -> None:
    # Two entities, but only one names anything its catalog knows: the other declines before the model, and the one
    # left is asked with the single-entity prompt (its behaviour unchanged by this path).
    extractor = _Readings({"entities": []})
    entities = [EntityQuestion("a", _defs(), _values()), EntityQuestion("b", [], _values())]
    timings = [MatchTiming(), MatchTiming()]
    a, b = await match_entities(LLMMatcher(extractor), "housemates who use Netflix", entities, "en", timings)  # type: ignore[arg-type]
    assert extractor.single == 1 and extractor.many == []
    assert isinstance(a, ResolvedCall) and isinstance(b, MatchDecline)
    assert timings[0].model_entities == 1 and not timings[1].model_called


async def test_an_extractor_without_a_several_entity_read_is_asked_once_per_entity() -> None:
    class _OneAtATime:
        calls = 0

        async def extract(self, *_: object) -> ProposedIntent:
            _OneAtATime.calls += 1
            return ProposedIntent.model_validate({"conditions": [_NETFLIX]})

    timings = [MatchTiming(), MatchTiming()]
    results = await match_entities(
        LLMMatcher(_OneAtATime()), "housemates who use Netflix", _entities("a", "b"), "en", timings
    )  # type: ignore[arg-type]
    assert _OneAtATime.calls == 2 and all(isinstance(r, ResolvedCall) for r in results)


async def test_the_cascade_sends_only_the_entities_spacy_declined_to_one_model_call() -> None:
    declines = {"a": MatchDecline("unrecognised term"), "b": MatchDecline("OR", final=True)}

    class _Spacy:
        async def match(self, question, definitions, values, language):  # type: ignore[no-untyped-def]
            return declines[definitions[0].metric_id]

    def entity(name: str) -> EntityQuestion:
        (d,) = _defs()
        return EntityQuestion(name, [replace(d, metric_id=name)], _values())

    extractor = _Readings({"entities": [_reading("a")]})
    cascade = CascadeMatcher(_Spacy(), LLMMatcher(extractor))  # type: ignore[arg-type]
    timings = [MatchTiming(), MatchTiming()]
    a, b = await match_entities(cascade, "housemates who use Netflix", [entity("a"), entity("b")], "en", timings)
    # "b" was declined finally: it never reaches the model; "a" alone does, through the single-entity prompt.
    assert extractor.single == 1 and extractor.many == []
    assert isinstance(a, ResolvedCall) and b is declines["b"]


async def test_the_cascade_reads_every_declined_entity_in_one_call() -> None:
    class _Spacy:
        async def match(self, *_: object):  # type: ignore[no-untyped-def]
            return MatchDecline("unrecognised term")

    extractor = _Readings({"entities": [_reading("a"), _reading("b"), _reading("c")]})
    timings = [MatchTiming() for _ in range(3)]
    results = await match_entities(
        CascadeMatcher(_Spacy(), LLMMatcher(extractor)),
        "housemates who use Netflix",
        _entities("a", "b", "c"),
        "en",
        timings,  # type: ignore[arg-type]
    )
    assert extractor.many == [["a", "b", "c"]]
    assert all(isinstance(r, ResolvedCall) and r.subjects is None for r in results)  # cascade: spaCy names subjects


def test_the_single_entity_prompt_is_unchanged_and_the_several_entity_prompt_keeps_its_rules() -> None:
    rules = SYSTEM_PROMPT[SYSTEM_PROMPT.index("Always give every key") :]
    assert ENTITIES_SYSTEM_PROMPT.endswith(rules)
    assert '"entities"' in ENTITIES_SYSTEM_PROMPT and '"entities"' not in SYSTEM_PROMPT
    # A reading has no question-wide keys: those are read once, at the top of the reply.
    reading = ENTITIES_SYSTEM_PROMPT[
        ENTITIES_SYSTEM_PROMPT.index("A READING") : ENTITIES_SYSTEM_PROMPT.index("Give exactly one reading")
    ]
    assert '"unmapped"' in reading and '"subjects"' not in reading and '"request_words"' not in reading


def test_the_several_entity_catalog_describes_each_entity_as_it_is_described_alone() -> None:
    catalog = MetricCatalog.from_definitions(_defs())
    assert catalog is not None
    builder = PromptBuilder()
    text = builder.build_entities([("a", catalog, _values()), ("b", catalog, _values())], "en", "q")
    described = json.loads(text.split("\n", 1)[1].split("\n\nThe QUESTION")[0])
    alone = catalog.describe(_values(), builder.sample_limit, "q")
    assert described == {"entities": [{"entity": "a", **alone}, {"entity": "b", **alone}]}


class _StubLLM:
    def __init__(self, reply: str, *, stop_reason: str = "end_turn") -> None:
        self.reply, self.stop_reason, self.calls = reply, stop_reason, []

    async def converse(self, prompt: str, **kw: object) -> ConverseResult:
        self.calls.append({"prompt": prompt, **kw})
        return ConverseResult(text=self.reply, guardrail_blocked=False, stop_reason=self.stop_reason)


async def test_the_extractor_sends_one_call_with_the_entities_prompt_and_a_budget_per_reading() -> None:
    catalog = MetricCatalog.from_definitions(_defs())
    assert catalog is not None
    reply = {"entities": [_reading("a")], "subjects": "housemates", "request_words": []}
    llm = _StubLLM(json.dumps(reply))
    extractor = LLMIntentExtractor(llm, max_tokens=1000)  # type: ignore[arg-type]
    read = await extractor.extract_entities("q", [("a", catalog, _values()), ("b", catalog, _values())], "en")
    (call,) = llm.calls
    assert call["system"] == ENTITIES_SYSTEM_PROMPT and call["max_tokens"] == 2000 and call["guard_content"] == "q"
    assert isinstance(read, ProposedReadings) and read.subjects == ("housemates",)
    a, b = read.readings(["a", "b"]).values()
    assert isinstance(a, ProposedIntent) and a.subjects == ("housemates",) and isinstance(b, str)


async def test_a_truncated_several_entity_reply_declines() -> None:
    catalog = MetricCatalog.from_definitions(_defs())
    assert catalog is not None
    extractor = LLMIntentExtractor(_StubLLM("{", stop_reason="max_tokens"))  # type: ignore[arg-type]
    read = await extractor.extract_entities("q", [("a", catalog, _values()), ("b", catalog, _values())], "en")
    assert isinstance(read, MatchDecline)


def test_a_malformed_several_entity_reply_declines_and_names_the_keys() -> None:
    assert isinstance(parse_readings("no json"), MatchDecline)
    bad = parse_readings(json.dumps({"entities": 5}))
    assert isinstance(bad, MatchDecline) and "entities" in bad.reason


def test_a_stray_key_or_a_bad_item_declines_no_entity_but_its_own() -> None:
    """A key the intent has no field for, or an ``entities`` item that is not an object, declines no other entity."""
    reply = {"entities": [_reading("a"), "oops", 7, None], "verdict": "x", "note": "y"}
    read = parse_readings(json.dumps(reply))
    assert isinstance(read, ProposedReadings)
    a, b = read.readings(["a", "b"]).values()
    assert isinstance(a, ProposedIntent) and isinstance(b, str)  # "b" was never read; "a" stands


@pytest.mark.parametrize("key", ["read", "unmapped", "conditions", "group_by", "member_filters", "measure"])
def test_an_intent_field_misplaced_at_the_top_level_still_declines_the_reply(key: str) -> None:
    """Dropping it would change what the question asks: a count read as a list, a leftover phrase forgotten."""
    bad = parse_readings(json.dumps({"entities": [_reading("a")], key: "count" if key == "read" else []}))
    assert isinstance(bad, MatchDecline) and key in bad.reason


def test_a_model_call_shared_by_entities_is_counted_on_each() -> None:
    a, b = MatchTiming(), MatchTiming()
    with measuring_each((a, b)):
        note_model_call(0.0)
    assert a.model_entities == b.model_entities == 2 and a.llm_ms == b.llm_ms


async def test_the_route_reads_two_entities_with_one_model_call_and_chooses_as_before() -> None:
    # customer (subject "buyers") and listener (subject "listeners") both fit; the question names "listeners".
    jazz = {"metric": "boughtGenre", "params": {"genre": "jazz"}}
    reply = {
        "entities": [
            {"entity": "customer", "decline": None, "conditions": [jazz], "read": "count"},
            {"entity": "listener", "decline": None, "conditions": [jazz], "read": "count"},
        ],
        "subjects": ["listeners"],
        "request_words": ["how many"],
    }
    llm = _StubLLM(json.dumps(reply))
    route, trace = _Route(_two_entities()), TraceCollector()
    client = route_client(route, API)
    tier1 = GovernedTier1(client, GovernedCatalogReader(client), LLMMatcher(LLMIntentExtractor(llm)))  # type: ignore[arg-type]
    outcome = await _ask(tier1, "how many listeners bought jazz", trace=trace)
    assert len(llm.calls) == 1 and llm.calls[0]["system"] == ENTITIES_SYSTEM_PROMPT
    assert outcome.response is not None and [c["entity"] for c in route.calls] == ["listener"]
    matches = [s for s in trace.steps if s.step == "t1.match"]
    assert len(matches) == 2 and all(s.detail["modelCallEntities"] == 2 for s in matches)


_JAZZ = {"metric": "boughtGenre", "params": {"genre": "jazz"}}
_AMBIGUOUS = "'jazz' names a genre (boughtGenre) and a mood (mood); the question does not say which"


class _PerEntity:
    """The old path: one model call per entity, each answered with that entity's reading (told by its subject)."""

    def __init__(self, by_subject: dict[str, dict], subjects: list[str]) -> None:
        self.by_subject, self.subjects = by_subject, subjects

    async def extract(self, question: str, catalog: MetricCatalog, values: object, language: str) -> ProposedIntent:
        reading = self.by_subject[catalog.space.subject[0]]
        return ProposedIntent.model_validate({**reading, "subjects": self.subjects})


@pytest.mark.parametrize(
    ("customer", "listener", "subjects", "question"),
    [
        ({"conditions": [_JAZZ], "read": "count"}, {"conditions": [_JAZZ], "read": "count"}, ["listeners"],
         "how many listeners bought jazz"),
        ({"conditions": [_JAZZ], "read": "count"}, {"conditions": [_JAZZ], "read": "count"}, ["people"],
         "how many people bought jazz"),
        ({"conditions": [_JAZZ], "read": "count"}, {"decline": _AMBIGUOUS}, ["buyers"], "how many buyers bought jazz"),
        ({"conditions": [_JAZZ], "read": "count"}, {"decline": "the question is about buyers"}, ["buyers"],
         "how many buyers bought jazz"),
        ({"decline": "OR"}, {"decline": "OR"}, ["buyers"], "how many buyers bought jazz or rock"),
    ],
    ids=["named-listeners", "names-neither", "other-ambiguous", "other-declines", "both-decline"],
)  # fmt: skip
async def test_the_route_answers_as_the_per_entity_path_did(
    customer: dict, listener: dict, subjects: list[str], question: str
) -> None:
    # The same readings, given per entity (old path) and in one reply (new path), give the same outcome and call.
    async def outcome(matcher: LLMMatcher) -> tuple[object, ...]:
        route, trace = _Route(_two_entities()), TraceCollector()
        client = route_client(route, API)
        got = await _ask(GovernedTier1(client, GovernedCatalogReader(client), matcher), question, trace=trace)
        (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
        return (got.response is not None, got.recognised, got.ambiguity, route.calls, step.status)

    old = await outcome(LLMMatcher(_PerEntity({"buyers": customer, "listeners": listener}, subjects)))  # type: ignore[arg-type]
    reply = {
        "entities": [{"entity": "customer", **customer}, {"entity": "listener", **listener}],
        "subjects": subjects,
        "request_words": [],
    }
    llm = _StubLLM(json.dumps(reply))
    new = await outcome(LLMMatcher(LLMIntentExtractor(llm)))  # type: ignore[arg-type]
    assert len(llm.calls) == 1
    assert new == old


def test_the_several_entity_prompt_asks_for_short_readings() -> None:
    # Readings are most of the reply's tokens: a declining one is its entity and reason, a fitting one leaves out
    # what is null or empty (it always states "read", whose default is "members").
    assert '{"entity": ..., "decline": "<reason>"}' in ENTITIES_SYSTEM_PROMPT
    assert 'gives\n"read" and leaves out every other key whose value is null or an empty list' in ENTITIES_SYSTEM_PROMPT


async def test_short_readings_are_read_as_the_full_ones() -> None:
    short = {
        "entities": [
            {"entity": "a", "conditions": [_NETFLIX], "read": "count"},
            {"entity": "b", "decline": "the question is about another kind of member"},
        ],
        "subjects": ["housemates"],
        "request_words": ["how many"],
    }
    (a, b), _ = await _read(_Readings(short), ("a", "b"), "how many housemates use Netflix")
    assert isinstance(a, ResolvedCall) and a.read.value == "count"
    assert isinstance(b, MatchDecline) and b.reason.endswith("the question is about another kind of member")


# -- an entity whose value columns were not all read is read by spaCy, never by the model ---------------------------


class _SpacyStub:
    """Stands in for ``SpacyMatcher``: records what it was asked and declines."""

    asked: list[str] = []

    async def match(self, question, definitions, values, language):  # type: ignore[no-untyped-def]
        type(self).asked.append(definitions[0].metric_id)
        return MatchDecline("read by spacy")


def _incomplete_values():  # type: ignore[no-untyped-def]
    return replace(_values(), incomplete_classes=frozenset({"streaming_app"}))


async def test_an_entity_with_unread_columns_never_reaches_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import coa_serve.tier1.matcher.spacy as spacy

    _SpacyStub.asked = []
    monkeypatch.setattr(spacy, "SpacyMatcher", _SpacyStub)
    (d,) = _defs()
    entities = [
        EntityQuestion("complete", [replace(d, metric_id="complete")], _values()),
        EntityQuestion("unread", [replace(d, metric_id="unread")], _incomplete_values()),
    ]
    extractor = _Readings({"entities": [_reading("complete"), _reading("unread")]})
    timings = [MatchTiming(), MatchTiming()]
    complete, unread = await match_entities(
        LLMMatcher(extractor), "housemates who use Netflix", entities, "en", timings
    )  # type: ignore[arg-type]
    assert _SpacyStub.asked == ["unread"]
    assert extractor.many == [] and extractor.single == 1  # only "complete" was asked, through the single prompt
    assert isinstance(complete, ResolvedCall) and isinstance(unread, MatchDecline) and unread.reason == "read by spacy"


async def test_match_and_match_many_route_an_entity_with_unread_columns_the_same_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import coa_serve.tier1.matcher.spacy as spacy

    _SpacyStub.asked = []
    monkeypatch.setattr(spacy, "SpacyMatcher", _SpacyStub)
    extractor = _Readings({"entities": [_reading("a")]})
    alone = await LLMMatcher(extractor).match("housemates who use Netflix", _defs(), _incomplete_values(), "en")  # type: ignore[arg-type]
    (many,) = await LLMMatcher(extractor).match_many(  # type: ignore[arg-type]
        "housemates who use Netflix", [EntityQuestion("a", _defs(), _incomplete_values())], "en", [MatchTiming()]
    )
    assert alone.reason == many.reason == "read by spacy"  # type: ignore[union-attr]
    assert extractor.single == 0 and extractor.many == []


async def test_the_route_never_asks_the_model_about_an_entity_with_unread_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The governed route reads every entity through ``match_entities``: the guard must hold there."""
    from coa_serve.tier1 import matcher_catalog

    real = matcher_catalog._with_derived_surfaces
    monkeypatch.setattr(
        matcher_catalog,
        "_with_derived_surfaces",
        lambda *a, **k: replace(real(*a, **k), incomplete_classes=frozenset({"genre"})),
    )
    llm = _StubLLM(json.dumps({"entities": [], "subjects": ["listeners"], "request_words": ["how many"]}))
    route = _Route(_two_entities())
    client = route_client(route, API)
    tier1 = GovernedTier1(client, GovernedCatalogReader(client), LLMMatcher(LLMIntentExtractor(llm)))  # type: ignore[arg-type]
    await _ask(tier1, "how many listeners bought jazz")
    assert llm.calls == []


# -- a failure of the shared model read -------------------------------------------------------------------------------


async def test_the_cascade_keeps_spacys_declines_when_the_shared_model_read_raises() -> None:
    class _Spacy:
        async def match(self, *_: object):  # type: ignore[no-untyped-def]
            return MatchDecline("unrecognised term")

    class _Breaks:
        async def match_many(self, *_: object):  # type: ignore[no-untyped-def]
            raise RuntimeError("fallback broke its contract")

    timings = [MatchTiming(), MatchTiming()]
    results = await match_entities(
        CascadeMatcher(_Spacy(), _Breaks()),  # type: ignore[arg-type]
        "housemates who use Netflix",
        _entities("a", "b"),
        "en",
        timings,
    )
    assert [r.reason for r in results] == ["unrecognised term", "unrecognised term"]  # type: ignore[union-attr]


async def test_a_guardrail_block_declines_every_entity_that_was_asked() -> None:
    class _Blocked(_StubLLM):
        async def converse(self, prompt: str, **kw: object) -> ConverseResult:
            self.calls.append({"prompt": prompt, **kw})
            return ConverseResult(text="", guardrail_blocked=True, stop_reason="guardrail_intervened")

    llm = _Blocked("")
    results = await match_entities(
        LLMMatcher(LLMIntentExtractor(llm)),  # type: ignore[arg-type]
        "housemates who use Netflix",
        _entities("a", "b"),
        "en",
        [MatchTiming(), MatchTiming()],
    )
    assert len(llm.calls) == 1
    assert all(isinstance(r, MatchDecline) and r.reason == "guardrail blocked the question" for r in results)


async def test_a_grounding_error_declines_the_one_entity_read_alone_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """As in the shared read: one asked entity whose grounding fails declines, it does not raise."""

    def ground(*_: object):  # type: ignore[no-untyped-def]
        raise ValueError("boom")

    monkeypatch.setattr(LLMMatcher, "_ground", staticmethod(ground))
    (result,) = (await _read(_Readings({"entities": [_reading("a")]}), ("a",)))[0]
    assert isinstance(result, MatchDecline) and "grounding failed" in result.reason


# -- the batched token budget has a ceiling ---------------------------------------------------------------------------


async def test_the_batched_token_budget_stops_at_the_ceiling() -> None:
    catalog = MetricCatalog.from_definitions(_defs())
    assert catalog is not None
    llm = _StubLLM(json.dumps({"entities": [_reading("a")]}))
    extractor = LLMIntentExtractor(llm, max_tokens=2048, max_batch_tokens=8192)  # type: ignore[arg-type]
    await extractor.extract_entities("q", [(n, catalog, _values()) for n in "abcdefgh"], "en")  # 8 x 2048 = 16384
    assert llm.calls[0]["max_tokens"] == 8192
    # One reading is never given less than its own budget, even when the ceiling is set below it.
    low = _StubLLM(json.dumps({"entities": [_reading("a")]}))
    await LLMIntentExtractor(low, max_tokens=4000, max_batch_tokens=100).extract_entities(  # type: ignore[arg-type]
        "q", [("a", catalog, _values()), ("b", catalog, _values())], "en"
    )
    assert low.calls[0]["max_tokens"] == 4000


# -- a grounding failure is logged with where it was raised; a slot left unfilled raises ---------------------------


@pytest.mark.parametrize("names", [("a",), ("a", "b")], ids=["read-alone", "shared-read"])
async def test_a_grounding_error_is_logged_with_where_it_was_raised_and_not_its_message(
    monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]
) -> None:
    """Both branches of ``match_many`` log ``tier1_llm_matcher_ground_error`` with where it was raised, one per entity.

    The message is left out of the log: an error raised while grounding can quote the question or a data value.
    """

    def ground(*_: object):  # type: ignore[no-untyped-def]
        raise ValueError("boom")

    monkeypatch.setattr(LLMMatcher, "_ground", staticmethod(ground))
    reply = {"entities": [_reading(n) for n in names]}
    with structlog.testing.capture_logs() as logs:
        results, _ = await _read(_Readings(reply), names)
    events = [e for e in logs if e["event"] == "tier1_llm_matcher_ground_error"]
    assert [e["entity"] for e in events] == list(names)
    assert all(e["error"] == "ValueError" and e["raised_at"] and "exc_info" not in e for e in events)
    assert "boom" not in repr(events)
    assert all(isinstance(r, MatchDecline) and "grounding failed (ValueError)" in r.reason for r in results)


async def test_a_result_slot_left_unfilled_raises_instead_of_shortening_the_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that returns nothing for an entity must not drop it: the caller zips results with entities."""
    import coa_serve.tier1.matcher.llm as llm_module

    async def returns_nothing(*_: object) -> None:
        return None

    monkeypatch.setattr(llm_module, "_read_by_trigger", returns_nothing)
    entities = [
        EntityQuestion("complete", _defs(), _values()),
        EntityQuestion("unread", _defs(), _incomplete_values()),
    ]
    with pytest.raises(RuntimeError, match=r"no result for entities \['unread'\]"):
        await LLMMatcher(_Readings({"entities": []})).match_many(  # type: ignore[arg-type]
            "housemates who use Netflix", entities, "en", [MatchTiming(), MatchTiming()]
        )


def test_the_default_batch_ceiling_is_8192_output_tokens_and_leaves_one_reading_its_own_budget() -> None:
    """Up to four readings at the default per-reading budget fit under the ceiling; one reading is never cut."""
    extractor = LLMIntentExtractor(llm=object())  # type: ignore[arg-type]
    assert MAX_BATCH_TOKENS == 8192
    assert extractor._max_batch_tokens == 8192
    assert extractor._max_tokens * 4 <= extractor._max_batch_tokens
