# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the clarification contract: response, reply forms, the no-loop rule and the opt-out."""

from __future__ import annotations

import json
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import MAX_QUERY_CODEPOINTS
from coa_serve.clients.base import ConverseResult
from coa_serve.models import InvokeRequest
from coa_serve.router import (
    BedrockIntentClassifier,
    Clarification,
    ClarificationOption,
    ClarificationReply,
    ClarifyPolicy,
    DocumentMatches,
    Grounding,
    PlanKind,
    QueryIntent,
    RouterFlags,
    Tier,
    clarification_prose,
    clarification_result,
    clarify_policy,
    decide,
    interpretation_note,
    most_likely_meaning,
    new_clarification_id,
    parse_verdict,
)
from coa_serve.router.types import ConceptMatches
from pydantic import ValidationError

pytestmark = pytest.mark.unit

_ALL = {Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE}
_CLAR = Clarification(
    question="Which revenue?",
    options=(
        ClarificationOption("1", "Net revenue", "What was net revenue in Q3?"),
        ClarificationOption("2", "Gross revenue", "What was gross revenue in Q3?"),
    ),
)
_AMBIGUOUS = QueryIntent(flags=RouterFlags(tiers=(Tier.METRIC,), ambiguous=True), clarification=_CLAR)
_Q = "What was revenue in Q3?"


def _request(**options) -> InvokeRequest:
    return InvokeRequest(query="What was revenue in Q3?", namespace="ns", options=options)


# ── Reading the request ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("options", "policy"),
    [
        ({}, ClarifyPolicy()),
        ({"allowClarification": True}, ClarifyPolicy()),
        ({"allowClarification": False}, ClarifyPolicy(allowed=False)),
        ({"answersClarification": {"id": "clr_1"}}, ClarifyPolicy(reply=ClarificationReply("clr_1"))),
        (
            {"answersClarification": {"id": "clr_1", "text": "the net one"}},
            ClarifyPolicy(reply=ClarificationReply("clr_1", "the net one")),
        ),
    ],
)
def test_clarify_policy_reads_both_reply_forms_and_the_opt_out(options, policy):
    assert clarify_policy(_request(**options).options) == policy


@pytest.mark.parametrize(
    ("policy", "no_clarify", "is_reply", "text"),
    [
        (ClarifyPolicy(), False, False, None),
        (ClarifyPolicy(allowed=False), True, False, None),  # opted out, but not a reply
        (ClarifyPolicy(reply=ClarificationReply("c")), True, True, None),
        (ClarifyPolicy(reply=ClarificationReply("c", "net")), True, True, "net"),
    ],
)
def test_clarify_policy_no_clarify_is_reply_and_reply_text(policy, no_clarify, is_reply, text):
    assert (policy.no_clarify, policy.is_reply, policy.reply_text) == (no_clarify, is_reply, text)


@pytest.mark.parametrize(
    "options",
    [
        {"allowClarification": "false"},  # a string must not opt out by accident
        {"answersClarification": "clr_1"},
        {"answersClarification": {}},
        {"answersClarification": {"id": ""}},
        {"answersClarification": {"id": "x" * 129}},
        {"answersClarification": {"id": 7}},
        {"answersClarification": {"id": "c", "text": ""}},
        {"answersClarification": {"id": "c", "text": "   "}},
        {"answersClarification": {"id": "c", "text": "x" * 4001}},
        {"answersClarification": {"id": "c", "extra": 1}},
        {"answersClarification": {"id": "c", "text": 7}},  # pins the type check before .strip()
        {"answersClarification": {"id": "c", "text": ["a"]}},
    ],
)
def test_invoke_request_rejects_out_of_contract_clarification_options(options):
    with pytest.raises(ValidationError):
        _request(**options)


@pytest.mark.parametrize(
    ("options", "policy"),
    [
        ({"allowClarification": None}, ClarifyPolicy()),
        ({"answersClarification": None}, ClarifyPolicy()),
        ({"answersClarification": {"id": "c", "text": None}}, ClarifyPolicy(reply=ClarificationReply("c"))),
    ],
)
def test_null_clarification_options_mean_absent(options, policy):
    assert clarify_policy(_request(**options).options) == policy


def test_invoke_request_accepts_the_contract_bounds():
    _request(answersClarification={"id": "x" * 128, "text": "y" * 4000}, allowClarification=False)


# ── The no-loop rule and the opt-out ─────────────────────────────────────────────


def test_an_ambiguous_question_is_clarified_when_allowed():
    policy = clarify_policy(_request().options)
    d = decide(ConceptMatches(), DocumentMatches(), _AMBIGUOUS, _ALL, answering_clarification=policy.no_clarify)
    assert d.kind is PlanKind.CLARIFY
    assert most_likely_meaning(_AMBIGUOUS, policy, _Q) is None


@pytest.mark.parametrize(
    "options",
    [
        {"answersClarification": {"id": "clr_1"}},
        {"allowClarification": False},
    ],
)
def test_a_chosen_option_or_an_opted_out_request_is_never_clarified_and_takes_the_first_meaning(options):
    policy = clarify_policy(_request(**options).options)
    d = decide(ConceptMatches(), DocumentMatches(), _AMBIGUOUS, _ALL, answering_clarification=policy.no_clarify)
    assert d.kind is not PlanKind.CLARIFY
    assert most_likely_meaning(_AMBIGUOUS, policy, _Q) == _CLAR.options[0]


_TYPED = {"answersClarification": {"id": "clr_1", "text": "Net, excluding returns"}}
_RESOLVED = "What was net revenue, excluding returns, in Q3?"


@pytest.mark.parametrize("ambiguous", [False, True])
def test_a_typed_answer_always_routes_the_question_reworded_to_it(ambiguous):
    # The likely case is ambiguous=False: the answer settled the meaning. The tiers
    # must still get the reworded question, and the note must say how it was read.
    policy = clarify_policy(_request(**_TYPED).options)
    intent = QueryIntent(
        flags=RouterFlags(tiers=(Tier.METRIC,), ambiguous=ambiguous),
        clarification=_CLAR if ambiguous else None,
        resolved_query=_RESOLVED,
    )
    d = decide(ConceptMatches(), DocumentMatches(), intent, _ALL, answering_clarification=policy.no_clarify)
    assert d.kind is not PlanKind.CLARIFY
    meaning = most_likely_meaning(intent, policy, _Q)
    assert meaning.query == _RESOLVED
    assert interpretation_note(meaning) == f"Answered as: {_RESOLVED}"


def test_a_typed_answer_the_classifier_did_not_reword_is_appended_to_the_question():
    policy = clarify_policy(_request(**_TYPED).options)
    clear = QueryIntent(flags=RouterFlags(tiers=(Tier.METRIC,)))
    assert most_likely_meaning(clear, policy, _Q).query == f"{_Q} (Net, excluding returns)"


def test_a_typed_answer_wins_over_the_classifiers_first_guess():
    policy = clarify_policy(_request(**_TYPED).options)
    assert most_likely_meaning(_AMBIGUOUS, policy, _Q).query == f"{_Q} (Net, excluding returns)"


def test_a_long_question_is_cut_so_the_typed_answer_always_survives():
    policy = ClarifyPolicy(reply=ClarificationReply(id="clr_1", text="Net, excluding returns"))
    clear = QueryIntent(flags=RouterFlags(tiers=(Tier.METRIC,)))
    meaning = most_likely_meaning(clear, policy, "q" * MAX_QUERY_CODEPOINTS)
    assert len(meaning.query) == MAX_QUERY_CODEPOINTS
    assert meaning.query.endswith(" (Net, excluding returns)")
    huge = ClarifyPolicy(reply=ClarificationReply(id="clr_1", text="net " * 1500))  # 6,000 characters
    assert len(most_likely_meaning(clear, huge, "q").query) == MAX_QUERY_CODEPOINTS


@pytest.mark.parametrize("resolved", [None, "Was 净收入 in Q3 higher than Q2? " * 10])
def test_the_note_label_is_cut_to_200_code_points(resolved):
    policy = ClarifyPolicy(reply=ClarificationReply(id="clr_1", text="净收入 " * 100))
    intent = QueryIntent(flags=RouterFlags(tiers=(Tier.METRIC,)), resolved_query=resolved or "")
    meaning = most_likely_meaning(intent, policy, _Q)
    assert len(meaning.label) == 200 and meaning.label.endswith("…")
    assert meaning.label[:-1] == meaning.query[:199]


@pytest.mark.parametrize("options", [{"answersClarification": {"id": "clr_1"}}, {"allowClarification": False}])
def test_a_resolved_query_is_ignored_without_a_typed_answer(options):
    policy = clarify_policy(_request(**options).options)
    stray = QueryIntent(flags=_AMBIGUOUS.flags, clarification=_CLAR, resolved_query="something else")
    assert most_likely_meaning(stray, policy, _Q) == _CLAR.options[0]


def test_no_meaning_is_chosen_for_a_clear_question_or_one_with_no_options():
    policy = ClarifyPolicy(allowed=False)
    clear = QueryIntent(flags=RouterFlags(tiers=(Tier.METRIC,)), clarification=_CLAR)
    assert most_likely_meaning(clear, policy, _Q) is None
    no_options = QueryIntent(flags=RouterFlags(tiers=(Tier.METRIC,), ambiguous=True))
    assert most_likely_meaning(no_options, policy, _Q) is None


@pytest.mark.parametrize(
    ("language", "note"),
    [
        (None, "Answered as: Net revenue"),
        ("en-GB", "Answered as: Net revenue"),
        ("ja", "「Net revenue」として回答しました"),
        ("ja-JP", "「Net revenue」として回答しました"),
        ("de", "Answered as: Net revenue"),
        ("JA", "「Net revenue」として回答しました"),
        ("ja_JP", "「Net revenue」として回答しました"),
        ("zh", "Answered as: Net revenue"),
        ("", "Answered as: Net revenue"),
        ("en_US", "Answered as: Net revenue"),
    ],
)
def test_interpretation_note_names_the_meaning_used_in_the_answer_language(language, note):
    assert interpretation_note(_CLAR.options[0], language) == note


def test_interpretation_note_escapes_the_label():
    option = ClarificationOption("1", "Net  [^doc:1] ![x](http://a/p.png)\nrevenue", "q")
    note = interpretation_note(option)
    assert "[^doc:1]" not in note and "![x](" not in note and "\n" not in note


# ── The response ───────────────────────────────────────────────────────────────


def test_clarification_result_carries_the_field_and_the_same_text_as_prose():
    result = clarification_result(_CLAR, clarification_id="clr_abc")
    wire = result.model_dump(by_alias=True, exclude_none=True, mode="json")
    assert wire["clarification"] == {
        "clarificationId": "clr_abc",
        "question": "Which revenue?",
        "options": [
            {"id": "1", "label": "Net revenue", "query": "What was net revenue in Q3?"},
            {"id": "2", "label": "Gross revenue", "query": "What was gross revenue in Q3?"},
        ],
    }
    assert wire["synthesizedAnswer"] == "Which revenue?\n\n1. Net revenue\n2. Gross revenue"
    assert (wire["tier"], wire["confidence"]["score"]) == (0, 0.0)


def test_clarification_prose_keeps_the_question_and_each_label_on_one_line():
    clarification = Clarification(
        question="What revenue?\n===========",
        options=(ClarificationOption("1", "Net\n-----------", "a"), ClarificationOption("2", "Gross", "b")),
    )
    assert clarification_prose(clarification) == "What revenue? ===========\n\n1. Net -----------\n2. Gross"


@pytest.mark.parametrize("count", [0, 1, 6])
def test_clarification_result_rejects_option_counts_outside_the_contract(count):
    options = tuple(ClarificationOption(str(i), f"L{i}", f"q{i}") for i in range(1, count + 1))
    with pytest.raises(ValueError):
        clarification_result(Clarification(question="Which?", options=options))


def test_a_given_clarification_id_is_used_so_it_can_be_logged_first():
    clarification_id = new_clarification_id()
    result = clarification_result(_CLAR, clarification_id=clarification_id)
    assert result.clarification.clarification_id == clarification_id


def test_clarification_ids_are_new_for_every_clarification():
    first = clarification_result(_CLAR).clarification.clarification_id
    second = clarification_result(_CLAR).clarification.clarification_id
    assert first != second and first.startswith("clr_") and 1 <= len(first) <= 128


def test_a_plain_answer_has_no_clarification_on_the_wire():
    from coa_serve.models import ConfidenceScore, QueryResult

    plain = QueryResult(tier=1, confidence=ConfidenceScore(score=1.0), trace=[])
    assert "clarification" not in plain.model_dump(by_alias=True, exclude_none=True)


def test_clarification_prose_escapes_markdown_links_images_and_tags():
    clarification = Clarification(
        question="Which [^sql:1] one? <img src=x>",
        options=(
            ClarificationOption("1", "![x](http://attacker.example/p.png)", "a"),
            ClarificationOption("2", "[click](http://attacker.example)", "b"),
        ),
    )
    prose = clarification_prose(clarification)
    assert "[^sql:1]" not in prose
    # Every Markdown or HTML control character is escaped, so none is active.
    assert not re.search(r"(?<!\\)[!\[\]()<>]", prose)


_AUTOLINK_STARTS = re.compile(r"(?i)[a-z]://|\bwww\.|[^\s\u200b]@\S")


@pytest.mark.parametrize(
    "label",
    [
        "see https://attacker.example/x",
        "HTTP://X.EXAMPLE",
        "visit www.attacker.example",
        "Www.x.example",
        "mail bob@attacker.example",
        "http://a.example and www.b.example and c@d.example",
    ],
)
def test_prose_and_note_break_every_autolink(label):
    # GFM turns bare URLs and emails into links and ignores backslash escapes in them;
    # a zero-width space inside each start (checked against remark-gfm) keeps them text.
    clarification = Clarification(question=label, options=(ClarificationOption("1", label, "a"), _CLAR.options[1]))
    for text in (clarification_prose(clarification), interpretation_note(clarification.options[0])):
        assert not _AUTOLINK_STARTS.search(text), text
        assert text.replace("\u200b", "").replace("\\", "").count(label.replace("\\", "")) >= 1


def test_plain_text_keeps_its_colons_dots_and_percentages():
    note = interpretation_note(ClarificationOption("1", "Revenue 3.5% a:b", "q"))
    assert note == "Answered as: Revenue 3.5% a:b"


@pytest.mark.parametrize(
    "clarification",
    [
        '{"question": "Which?", "options": [{"label": "Net", "query": "net?"}, {"label": "Gross", "query": "  "}]}',
        '{"question": "  ", "options": [{"query": "net?"}, {"query": "gross?"}]}',
        '{"question": "Which?", "options": [{"query": ""}, {"query": ""}]}',
    ],
)
def test_parse_drops_blank_options_and_questions_so_every_shown_text_is_non_empty(clarification):
    # A blank option is dropped; with fewer than two left (or a blank question) there is no clarification.
    intent = parse_verdict(f'{{"tiers": ["metric"], "ambiguous": true, "clarification": {clarification}}}')
    assert intent.clarification is None


def test_parse_trims_and_falls_back_to_the_query_for_a_blank_label():
    intent = parse_verdict(
        '{"tiers": ["metric"], "ambiguous": true, "clarification": {"question": " Which? ", "options": '
        '[{"label": "  ", "query": " net? "}, {"label": "Gross", "query": "gross?"}, {"query": " "}]}}'
    )
    assert intent.clarification.question == "Which?"
    assert [(o.label, o.query) for o in intent.clarification.options] == [("net?", "net?"), ("Gross", "gross?")]


def test_clarification_result_serializes_to_what_the_web_app_accepts():
    # The web app keeps a clarification only when every text is non-empty; serve emits only that shape.
    intent = parse_verdict(
        '{"tiers": ["metric"], "ambiguous": true, "clarification": {"question": "Which?", "options": '
        '[{"label": "Net", "query": "net?"}, {"label": "Gross", "query": "gross?"}]}}'
    )
    wire = clarification_result(intent.clarification).model_dump(by_alias=True, exclude_none=True, mode="json")
    clar = wire["clarification"]
    assert clar["clarificationId"] and clar["question"]
    assert 2 <= len(clar["options"]) <= 5
    assert all(o["id"] and o["label"] and o["query"] for o in clar["options"])


@pytest.mark.parametrize(
    "options",
    [
        (ClarificationOption("1", "", "a"), ClarificationOption("2", "b", "b")),
        (ClarificationOption("1", "a", ""), ClarificationOption("2", "b", "b")),
    ],
)
def test_clarification_result_rejects_a_blank_option(options):
    with pytest.raises(ValueError):
        clarification_result(Clarification(question="Which?", options=options))


def test_escape_alone_cannot_form_a_heading():
    from coa_serve.router.clarify import _escape

    assert "\n" not in _escape("Title\n===\n- item")


def test_parsed_options_are_numbered_from_one_in_the_classifiers_order():
    intent = parse_verdict(
        '{"tiers": ["metric"], "ambiguous": true, "clarification": {"question": "Which?", "options": '
        '[{"label": "Net", "query": "net?"}, {"label": "Gross", "query": "gross?"}]}}'
    )
    assert [(o.id, o.label) for o in intent.clarification.options] == [("1", "Net"), ("2", "Gross")]
    assert clarification_result(intent.clarification).clarification.options[0].query == "net?"


# ── The classifier sees the reply ────────────────────────────────────────────────


def _classifier() -> tuple[BedrockIntentClassifier, MagicMock]:
    llm = MagicMock()
    llm.converse = AsyncMock(return_value=ConverseResult(text='{"tiers": ["metric"]}'))
    return BedrockIntentClassifier(llm, guardrail_id="gr-serve"), llm


async def test_classifier_is_told_to_list_the_most_likely_meaning_first():
    classifier, llm = _classifier()
    await classifier.classify("q", Grounding())
    assert "the most likely first" in llm.converse.call_args.kwargs["system"]


async def test_a_chosen_option_reply_marks_the_question_as_the_users_meaning():
    classifier, llm = _classifier()
    await classifier.classify("What was net revenue in Q3?", Grounding(), answering_clarification=True)
    call = llm.converse.call_args
    assert call.args[0].endswith("The question answers an earlier follow-up.")
    assert call.kwargs["guard_content"] == "User question:\nWhat was net revenue in Q3?"


async def test_a_typed_reply_is_sent_with_the_question_as_guarded_user_input():
    classifier, llm = _classifier()
    await classifier.classify(
        "What was revenue in Q3?", Grounding(), answering_clarification=True, reply_text="the net one, please"
    )
    call = llm.converse.call_args
    assert call.kwargs["guard_content"] == (
        "User question:\nWhat was revenue in Q3?\n\nUser's answer to the follow-up:\nthe net one, please"
    )
    assert "the net one" not in call.args[0]  # never in the datamarked grounding
    assert call.kwargs["guardrail_id"] == "gr-serve"


async def test_the_classifier_is_asked_to_reword_a_question_to_a_typed_answer():
    classifier, llm = _classifier()
    await classifier.classify("q", Grounding())
    system = llm.converse.call_args.kwargs["system"]
    assert "set resolved_query to the question reworded" in system and '"resolved_query"' in system


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("  What was net\nrevenue in Q3?  ", "What was net revenue in Q3?"),
        (None, ""),
        (7, ""),
        ("   ", ""),
        ("x" * MAX_QUERY_CODEPOINTS, "x" * MAX_QUERY_CODEPOINTS),
        ("x" * (MAX_QUERY_CODEPOINTS + 1), ""),
    ],
)
def test_parse_reads_a_resolved_query_as_one_trimmed_line_within_the_limit(value, expected):
    verdict = json.dumps({"tiers": ["metric"], "resolved_query": value})
    assert parse_verdict(verdict).resolved_query == expected


async def test_a_first_question_has_no_follow_up_line():
    classifier, llm = _classifier()
    await classifier.classify("q", Grounding())
    assert "earlier follow-up" not in llm.converse.call_args.args[0]
    assert llm.converse.call_args.kwargs["guard_content"] == "User question:\nq"
