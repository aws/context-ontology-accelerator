# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A question reads the same whether it counts members or lists them.

Each condition (a level word and a value, an ambiguity, a typo, an unsupported shape) is asked in every form people use
to count ("how many members ...") and to list ("give me / list / show me / which / what are the / display / get / find
members ..."), over the catalog's subjects. The kind of outcome (answered, ambiguous, declined) must not depend on the
form, and an answer must use the same conditions and differ only in what it reads (a count, or the members).
"""

from __future__ import annotations

import pytest

from .test_tier1_resolution_matrix import Outcome, resolve

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

COUNT_FORMS = ["how many {n} {c}", "how many {n} {c}?", "What is the number of {n} that {c}?"]
LIST_FORMS = [
    "give me {n} that {c}",
    "Give me {n} that {c}",
    "list {n} that {c}",
    "List {n} that {c}",
    "List the {n} that {c}",
    "show me {n} that {c}",
    "Show {n} that {c}",
    "which {n} {c}",
    "Which {n} {c}?",
    "what are the {n} that {c}",
    "display {n} that {c}",
    "Display {n} that {c}",
    "get {n} that {c}",
    "Get me {n} that {c}",
    "find {n} that {c}",
    "Find {n} that {c}",
    "can you list {n} that {c}?",
    "Fetch {n} that {c}",
    "Pull {n} that {c}",
    "Tell me which {n} {c}",
    "Show me all {n} that {c}",
    "Give me all the {n} that {c}",
    "show {n} that {c}",
]
# the entity noun for each subject in the matrix catalog: members and tenants (the same entity: its genre, topic
# and hobby segments; "tenants" is also a verb, which a parser reads in "List tenants ..."), subscribers
SUBJECTS = ["members", "tenants", "subscribers"]
# (what the condition says, the kind of outcome every form must give); a subscriber has only a genre and a hobby segment
CONDITIONS = [
    ("love Mystery", "answer"),
    ("like Mystery", "answer"),
    ("are obsessed with Mystery", "answer"),
    ("love the genre Mystery", "answer"),
    ("love the topic Gardening", "answer"),
    ("love Chess", "answer"),
    ("love Mystery and love Chess", "answer"),
    ("love Harbor", "ambiguous"),
    ("love Mystery and Chess", "ambiguous"),
    ("love Mysery", "decline"),
    ("love Mystery or Chess", "decline"),
    ("love Mystery last month", "decline"),
    ("love Mystery above 0.9", "decline"),
]


def kind(out: Outcome) -> str:
    if out.call is not None:
        return "answer"
    return "ambiguous" if out.status == "ambiguous" else "decline"


def strip_read(call: dict) -> dict:
    return {k: v for k, v in call.items() if k not in ("read", "maxMembers")}


async def ask(template: str, subject: str, condition: str) -> Outcome:
    return await resolve(template.format(n=subject, c=condition), subscriber=True)


def applies(subject: str, condition: str) -> bool:
    return not (subject == "subscribers" and "topic" in condition)


def expected_for(subject: str, condition: str, expected: str) -> str:
    # "Harbor" is a genre and a topic for a member, a genre only for a subscriber
    return "answer" if subject == "subscribers" and condition == "love Harbor" else expected


CASES = [(s, c, expected_for(s, c, e)) for s in SUBJECTS for c, e in CONDITIONS if applies(s, c)]
ANSWERS = [(s, c) for s, c, e in CASES if e == "answer"]


@pytest.mark.parametrize(("subject", "condition", "expected"), CASES)
async def test_every_form_gives_the_same_kind_of_outcome(subject: str, condition: str, expected: str) -> None:
    wrong = []
    for template in [*COUNT_FORMS, *LIST_FORMS]:
        out = await ask(template, subject, condition)
        got = kind(out)
        if got != expected and not (expected == "decline" and got == "ambiguous"):
            wrong.append((template.format(n=subject, c=condition), got, (out.reason or str(out.call))[:110]))
    assert not wrong, wrong


@pytest.mark.parametrize(("subject", "condition"), ANSWERS)
async def test_a_list_answer_uses_the_conditions_of_the_count_answer_and_reads_members(
    subject: str, condition: str
) -> None:
    counted = await ask("how many {n} {c}", subject, condition)
    assert counted.call is not None and counted.call["read"] == "count", counted
    for template in LIST_FORMS:
        listed = await ask(template, subject, condition)
        assert listed.call is not None, (template, listed.reason)
        assert listed.call["read"] == "members", (template, listed.call)
        assert strip_read(listed.call) == strip_read(counted.call), (template, listed.call, counted.call)


@pytest.mark.parametrize(
    "question", ["love Harbor", "who loves Harbor?", "Give me fans who love Harbor", "love Harbor and love Chess"]
)
async def test_a_subject_that_reads_the_question_two_ways_is_not_answered_for_by_another(question: str) -> None:
    """Harbor is a genre and a topic for a member, a genre only for a subscriber. Nothing names either subject, so the
    subscriber's answer would settle, in its own favour, what the member reads two ways."""
    out = await resolve(question, subscriber=True)
    assert out.call is None, (question, out.call)
    assert out.status in ("ambiguous", "declined"), out


async def test_naming_the_subject_that_shaped_it_still_answers() -> None:
    out = await resolve("how many subscribers love Harbor", subscriber=True)
    assert out.call is not None and out.call["entity"] == "subscriber", out


@pytest.mark.parametrize("template", ["I want {n} that {c}", "Return {n} that {c}", "Name the {n} that {c}"])
async def test_a_request_verb_the_vocabulary_does_not_hold_declines_instead_of_being_guessed(template: str) -> None:
    """The rule-based matcher reads the request verbs its language data lists (give, list, show, display, get, find,
    fetch, pull ...). Another verb is an unknown word, so it declines rather than guesses; in production the model
    matcher then reads the question, and a decline of both goes on to Tier 2."""
    out = await resolve(template.format(n="members", c="love Mystery"), subscriber=True)
    assert out.call is None and "unrecognised" in out.reason, out


@pytest.mark.parametrize("verb", ["Show", "show", "Please show", "Show me"])
@pytest.mark.parametrize("subject", SUBJECTS)
async def test_a_request_word_that_is_also_a_value_is_the_request_when_it_opens_the_question(
    verb: str, subject: str
) -> None:
    """ "Show" is a genre. Opening the question it asks for the subject; it adds no genre condition to the answer."""
    plain = await resolve(f"how many {subject} love Mystery", subscriber=True)
    out = await resolve(f"{verb} {subject} that love Mystery", subscriber=True)
    assert out.call is not None and plain.call is not None, (out.reason, plain.reason)
    assert strip_read(out.call) == strip_read(plain.call), out.call


async def test_a_value_spelled_like_a_request_word_still_binds_where_a_value_is_asked_for() -> None:
    out = await resolve("how many members love Show", subscriber=True)
    assert out.call is not None and len(out.call["segments"]) == 1, out


@pytest.mark.parametrize(
    "question",
    [
        "who loves Harbor and is a longtime member",
        "who loves Harbor and recruited members",
        "how many love Harbor by tier",
        "who loves Harbor broken down by tier",
    ],
)
async def test_a_question_only_one_subject_can_read_is_answered_for_it_whatever_the_other_reads(question: str) -> None:
    """The member reads Harbor two ways but has no longtime flag, recruiters or tier: only the subscriber answers."""
    out = await resolve(question, subscriber=True)
    assert out.call is not None and out.call["entity"] == "subscriber", out


class _ReadsSubject:
    """A matcher that shapes the question as the rule-based one does and says, as the model matcher does, which
    subject the question counts or lists."""

    def __init__(self, subject: str) -> None:
        from coa_serve.tier1.matcher.spacy import SpacyMatcher

        self._inner, self._subject = SpacyMatcher(), subject

    async def match(self, *args: object) -> object:
        from dataclasses import replace

        shaped = await self._inner.match(*args)  # type: ignore[arg-type]
        return replace(shaped, subjects=(self._subject,))  # type: ignore[type-var]


@pytest.mark.parametrize(("subject", "condition", "expected"), CASES)
async def test_a_model_read_subject_gives_the_same_outcome_in_every_form_without_parsing_the_question(
    subject: str, condition: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the model's reading of the subject, the entity guard never tags the question: the same forms give the
    same kinds of outcome with the parser made unavailable to it."""

    def no_parse(*_: object, **__: object) -> object:
        raise AssertionError("the question was parsed to find its subject")

    monkeypatch.setattr("coa_serve.tier1.governed_route.listed_nouns", no_parse)
    wrong = []
    for template in [*COUNT_FORMS, *LIST_FORMS]:
        out = await resolve(template.format(n=subject, c=condition), subscriber=True, matcher=_ReadsSubject(subject))
        got = kind(out)
        if got != expected and not (expected == "decline" and got == "ambiguous"):
            wrong.append((template.format(n=subject, c=condition), got, (out.reason or str(out.call))[:110]))
    assert not wrong, wrong


class _FirstViewReadsNone(_ReadsSubject):
    """The first entity's model call names no subject; the others name it."""

    def __init__(self, subject: str) -> None:
        super().__init__(subject)
        self._calls = 0

    async def match(self, *args: object) -> object:
        from dataclasses import replace

        self._calls += 1
        shaped = await super().match(*args)
        return replace(shaped, subjects=()) if self._calls == 1 else shaped  # type: ignore[type-var]


@pytest.mark.parametrize("subject", ["members", "subscribers"])
async def test_one_entitys_empty_reading_does_not_hide_the_subject_another_read(
    subject: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_parse(*_: object, **__: object) -> object:
        raise AssertionError("the question was parsed to find its subject")

    monkeypatch.setattr("coa_serve.tier1.governed_route.listed_nouns", no_parse)
    out = await resolve(f"how many {subject} love Mystery", subscriber=True, matcher=_FirstViewReadsNone(subject))
    assert out.call is not None and out.call["entity"] == subject.rstrip("s"), out


class _Replies:
    """A model client that always declines, as a stub (the matcher declines some questions before asking it)."""

    async def converse(self, prompt: str, **kw: object) -> object:
        from coa_serve.clients.base import ConverseResult

        return ConverseResult(
            text='{"decline": "stub", "subjects": []}', guardrail_blocked=False, stop_reason="end_turn"
        )


@pytest.mark.parametrize(
    "question", ["how many members love Zorkblat", "love Zorkblat", "List members that love Mystery"]
)
async def test_llm_mode_never_parses_the_question_even_when_the_model_was_not_asked(
    question: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coa_serve.tier1.matcher import get_matcher

    def no_parse(*_: object, **__: object) -> object:
        raise AssertionError("the question was parsed to find its subject")

    monkeypatch.setattr("coa_serve.tier1.governed_route.listed_nouns", no_parse)
    out = await resolve(question, subscriber=True, matcher=get_matcher("llm", llm=_Replies()))  # type: ignore[arg-type]
    assert out.call is None, out  # declined, without reading the subject from a parse


async def test_cascade_mode_names_the_subject_by_the_parse_not_by_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_serve.tier1 import governed_route
    from coa_serve.tier1.matcher import get_matcher

    seen: list[str] = []
    real = governed_route.listed_nouns
    monkeypatch.setattr(governed_route, "listed_nouns", lambda q, lang: (seen.append(q), real(q, lang))[1])
    await resolve("how many members love Zorkblat", subscriber=True, matcher=get_matcher("cascade", llm=_Replies()))  # type: ignore[arg-type]
    assert seen, "cascade mode must read the subject from the parse"


class _Says:
    """A model client that always replies with one canned intent."""

    def __init__(self, reply: dict[str, object]) -> None:
        self.reply = reply

    async def converse(self, prompt: str, **kw: object) -> object:
        import json

        from coa_serve.clients.base import ConverseResult

        return ConverseResult(text=json.dumps(self.reply), guardrail_blocked=False, stop_reason="end_turn")


@pytest.mark.parametrize("question", ["how many members love Harbor", "Show members that love Harbor"])
async def test_a_value_of_two_classes_is_typed_ambiguity_even_when_the_model_declines_in_its_own_words(
    question: str,
) -> None:
    from coa_serve.tier1.matcher import get_matcher

    llm = _Says({"decline": "Harbor is both a genre and a topic, so it is unclear which", "subjects": ["members"]})
    out = await resolve(question, matcher=get_matcher("llm", llm=llm))  # type: ignore[arg-type]
    assert out.call is None and out.status == "ambiguous", out


@pytest.mark.parametrize(
    ("opening", "asking"), [("Show", "Show"), ("show me", "show me"), ("List", "List"), ("Please show", "Please show")]
)
async def test_a_value_spelled_like_a_word_the_model_marks_as_the_request_is_not_a_second_condition(
    opening: str, asking: str
) -> None:
    from coa_serve.tier1.matcher import get_matcher

    genre = {"metric": "genreInterest", "preset": "love", "params": {"genre": "Mystery"}}
    reply = {
        "decline": None,
        "conditions": [genre],
        "read": "members",
        "subjects": ["members"],
        "request_words": [asking],
    }
    out = await resolve(f"{opening} members that love Mystery", matcher=get_matcher("llm", llm=_Says(reply)))  # type: ignore[arg-type]
    assert out.call is not None, out
    assert [s["segment"] for s in out.call["segments"]] == ["genreInterest"], out.call


async def test_a_value_spelled_like_a_request_word_declines_when_the_model_does_not_mark_it_as_one() -> None:
    """The value is the catalog's and the model did not call it a request word: nothing here guesses it is one."""
    from coa_serve.tier1.matcher import get_matcher

    genre = {"metric": "genreInterest", "preset": "love", "params": {"genre": "Mystery"}}
    reply = {"decline": None, "conditions": [genre], "read": "members", "subjects": ["members"], "request_words": []}
    out = await resolve("Show members that love Mystery", matcher=get_matcher("llm", llm=_Says(reply)))  # type: ignore[arg-type]
    assert out.call is None and "'show'" in out.reason, out


async def test_a_value_spelled_like_a_request_word_is_still_used_where_the_question_asks_for_it_in_llm_mode() -> None:
    from coa_serve.tier1.matcher import get_matcher

    genre = {"metric": "genreInterest", "preset": "love", "params": {"genre": "Show"}}
    llm = _Says({"decline": None, "conditions": [genre], "read": "count", "subjects": ["members"]})
    out = await resolve("how many members love Show", matcher=get_matcher("llm", llm=llm))  # type: ignore[arg-type]
    assert out.call is not None and len(out.call["segments"]) == 1, out


@pytest.mark.parametrize(
    ("question", "asking"),
    [
        ("how many members love Mystery and Chess", "Chess"),
        ("how many members love Mystery and love Show", "Show"),
        ("how many members love Show and Mystery", "Show"),
    ],
)
async def test_a_request_word_the_model_marks_past_the_opening_excuses_no_value(question: str, asking: str) -> None:
    """Only the words that open the question can only ask for the answer: a value the reading dropped elsewhere still
    declines, whatever the model calls it."""
    from coa_serve.tier1.matcher import get_matcher

    genre = {"metric": "genreInterest", "preset": "love", "params": {"genre": "Mystery"}}
    reply = {
        "decline": None,
        "conditions": [genre],
        "read": "count",
        "subjects": ["members"],
        "request_words": [asking],
    }
    out = await resolve(question, matcher=get_matcher("llm", llm=_Says(reply)))  # type: ignore[arg-type]
    assert out.call is None, out.call


@pytest.mark.parametrize("subjects", [[], ["members"]])
async def test_a_model_that_leaves_out_the_subject_does_not_answer_for_another_entity(subjects: list[str]) -> None:
    from coa_serve.tier1.matcher import get_matcher

    genre = {"metric": "genreInterest", "preset": "love", "params": {"genre": "Mystery"}}
    reply = {"decline": None, "conditions": [genre], "read": "count", "subjects": subjects}
    out = await resolve(
        "how many subscribers love Mystery", subscriber=True, matcher=get_matcher("llm", llm=_Says(reply))
    )  # type: ignore[arg-type]
    assert out.call is None or out.call["entity"] == "subscriber", out.call


async def test_a_model_decline_for_another_reason_is_not_typed_as_the_values_ambiguity() -> None:
    from coa_serve.tier1.matcher import get_matcher

    reply = {"decline": "'last month' is a time the catalog cannot express", "subjects": ["members"]}
    out = await resolve("how many members love Harbor last month", matcher=get_matcher("llm", llm=_Says(reply)))  # type: ignore[arg-type]
    assert out.call is None and out.status != "ambiguous", out
