# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the opt-in SHACL denial-explanation layer (coa_serve.shacl.explain).

Covers the independent enrichment module and its orchestrator gate:
  - build_explanation_prompt: folds SANITIZED findings only (constraint identity +
    message), NEVER the flagged rows' cell values (privacy).
  - parse_explanation: JSON, fenced JSON, non-JSON fallback, empty.
  - explain_violations: fail-CLOSED gate (no client / no warnings / NO GUARDRAIL /
    LLM error / blank explanation all -> None; success -> parsed dict).
  - Orchestrator._resolve_explain: strictly per-request opt-in, off by default.

No AWS / network: the LLM client is a mock implementing converse().
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_serve.orchestrator import Orchestrator
from coa_serve.shacl.explain import (
    MAX_EXPLAINED_VIOLATIONS,
    build_explanation_prompt,
    explain_violations,
    parse_explanation,
)

pytestmark = pytest.mark.unit

_GR = "gr-test-123"  # a configured guardrail; required now that the gate fails closed


# ── build_explanation_prompt (pure) ──────────────────────────────────────


def test_prompt_includes_findings_but_never_row_values():
    # PRIVACY CONTRACT: the prompt carries the finding
    # (message + de-prefixed shape name) but MUST NOT carry any row cell value.
    warnings = [{"row": 0, "shape": "ns#ClaimsFlatOverLimitShape", "message": "claim exceeds coverage limit"}]
    rows = [{"cf_claim_id": "CLAIM-778812", "cf_claim_amount": 90337}, {"cf_claim_id": "CLAIM-110045"}]
    prompt = build_explanation_prompt(warnings, rows, namespace="demo")
    # finding message + de-prefixed shape name present
    assert "claim exceeds coverage limit" in prompt
    assert "ClaimsFlatOverLimitShape" in prompt
    # NEITHER the flagged row's values NOR the conforming row's values appear
    assert "CLAIM-778812" not in prompt
    assert "CLAIM-110045" not in prompt
    assert "90337" not in prompt
    # scope is expressed as a COUNT, not the data
    assert "1 record(s)" in prompt
    # instructs a JSON response with the two contract keys
    assert "explanation" in prompt and "violation_summary" in prompt


def test_prompt_negative_control_sensitive_value_absent():
    # A distinctive PII-like value placed in every column must not survive into
    # the prompt — proves the sanitization actually strips values (not vacuous).
    warnings = [{"row": 0, "shape": "ns#S", "message": "value out of range"}]
    rows = [{"ssn": "078-05-1120", "email": "jane@example.com", "dob": "1980-01-01"}]
    prompt = build_explanation_prompt(warnings, rows, namespace="demo")
    for secret in ("078-05-1120", "jane@example.com", "1980-01-01"):
        assert secret not in prompt


def test_prompt_caps_violation_volume():
    warnings = [{"row": i, "shape": f"ns#S{i}", "message": f"msg-{i}"} for i in range(MAX_EXPLAINED_VIOLATIONS + 25)]
    rows = [{"id": i} for i in range(MAX_EXPLAINED_VIOLATIONS + 25)]
    prompt = build_explanation_prompt(warnings, rows, namespace="demo")
    # findings beyond the cap are not folded in
    assert "msg-0" in prompt
    assert f"msg-{MAX_EXPLAINED_VIOLATIONS + 24}" not in prompt
    # no row values are ever folded in
    assert '"id":' not in prompt


def test_prompt_handles_missing_message():
    warnings = [{"row": None, "shape": "ns#S"}]
    prompt = build_explanation_prompt(warnings, [], namespace="demo")
    assert "constraint violated" in prompt  # message fallback
    # no flagged rows => generic scope wording, still no values
    assert "one or more records" in prompt


def test_prompt_labels_derived_inference_and_adds_guideline():
    warnings = [
        {"row": 0, "shape": "ns#ClaimsFlatC004Shape", "message": "claim exceeds coverage limit"},
        {
            "row": 0,
            "shape": "ns#ClaimsFlatDerivedIneligibleShape",
            "message": "claim inferred INELIGIBLE",
            "derived": True,
        },
    ]
    rows = [{"cf_claim_id": "CLAIM-778812", "cf_claim_amount": 15022}]
    prompt = build_explanation_prompt(warnings, rows, namespace="demo")
    assert "(system-inferred conclusion)" in prompt
    assert "reach an overall determination" in prompt
    assert "WITHOUT" in prompt and "naming rules" in prompt
    # even with derived findings, no row value leaks
    assert "15022" not in prompt and "CLAIM-778812" not in prompt


def test_prompt_omits_derived_guideline_when_no_inference():
    warnings = [{"row": 0, "shape": "ns#ClaimsFlatC004Shape", "message": "claim exceeds coverage limit"}]
    prompt = build_explanation_prompt(warnings, [{"cf_claim_id": "C004"}], namespace="demo")
    assert "(system-inferred conclusion)" not in prompt
    assert "reach an overall determination" not in prompt


# ── parse_explanation (pure) ─────────────────────────────────────────────


def test_parse_plain_json():
    out = parse_explanation('{"explanation": "Your claim exceeded the limit.", "violation_summary": "over limit"}')
    assert out["explanation"] == "Your claim exceeded the limit."
    assert out["violation_summary"] == "over limit"


def test_parse_fenced_json():
    text = '```json\n{"explanation": "E", "violation_summary": "S"}\n```'
    out = parse_explanation(text)
    assert out["explanation"] == "E"
    assert out["violation_summary"] == "S"


def test_parse_non_json_falls_back_to_raw_text():
    out = parse_explanation("Just a plain sentence, no JSON.")
    assert out["explanation"] == "Just a plain sentence, no JSON."
    assert out["violation_summary"] == ""


def test_parse_empty_returns_blank():
    out = parse_explanation("")
    assert out == {"explanation": "", "violation_summary": ""}


def test_parse_unwraps_double_encoded_explanation():
    # The model sometimes double-encodes — the outer JSON's
    # `explanation` value is ANOTHER {"explanation": ...} object, which rendered
    # as raw JSON in the UI. parse_explanation must unwrap to the inner prose.
    inner = '{"explanation": "Your record was flagged.", "violation_summary": "range + rule checks"}'
    outer = '{"explanation": ' + __import__("json").dumps(inner) + ', "violation_summary": ""}'
    out = parse_explanation(outer)
    assert out["explanation"] == "Your record was flagged."
    assert "{" not in out["explanation"]
    assert '"explanation"' not in out["explanation"]
    # The inner violation_summary is recovered when the outer one is empty.
    assert out["violation_summary"] == "range + rule checks"


def test_parse_unwraps_truncated_double_encoded_explanation():
    # The inner blob is often truncated at the token cap (unterminated JSON). A
    # strict json.loads fails, so the tolerant regex path must still recover the
    # readable prose rather than leaking raw JSON to the customer.
    truncated_inner = (
        '{\n  "explanation": "Your record was reviewed and a few items did not fit '
        'within the allowed limits, so it needs further review.",\n  "violation_su'
    )
    outer = '{"explanation": ' + __import__("json").dumps(truncated_inner) + ', "violation_summary": ""}'
    out = parse_explanation(outer)
    assert out["explanation"].startswith("Your record was reviewed")
    assert "{" not in out["explanation"]
    assert '"explanation"' not in out["explanation"]


def test_parse_unwraps_nested_explanation_truncated_mid_sentence_no_closing_quote():
    # The HARD case seen live (all_requests, Oct 2026): the inner explanation
    # value is cut off mid-sentence with NO closing quote, so the closed-quote
    # regex finds nothing. The open-ended fallback must still recover the prose.
    truncated_inner = (
        '{\n  "explanation": "Thank you for your patience while we reviewed this '
        "record. Our automated check found that the total was higher than allowed "
        "and the age was lower than the minimum"
    )
    outer = '{"explanation": ' + __import__("json").dumps(truncated_inner) + ', "violation_summary": ""}'
    out = parse_explanation(outer)
    assert out["explanation"].startswith("Thank you for your patience")
    assert not out["explanation"].lstrip().startswith("{")
    assert '"explanation"' not in out["explanation"]


def test_parse_unwraps_bare_nested_without_outer_wrapper():
    # When the model returns the nested object directly (no outer wrapper), the
    # non-JSON fallback branch must also unwrap it.
    bare = '{"explanation": "Plain reason only.", "violation_summary": "s"}'
    # Wrap once so the value itself is the nested form but the top parse yields a dict.
    out = parse_explanation(bare)
    assert out["explanation"] == "Plain reason only."
    assert out["violation_summary"] == "s"


# ── explain_violations (async gate, fail-CLOSED) ─────────────────────────


@pytest.mark.asyncio
async def test_explain_no_client_returns_none():
    assert (
        await explain_violations(None, [{"row": 0, "shape": "s", "message": "m"}], [], namespace="d", guardrail_id=_GR)
        is None
    )


@pytest.mark.asyncio
async def test_explain_no_warnings_returns_none():
    client = AsyncMock()
    assert await explain_violations(client, [], [], namespace="d", guardrail_id=_GR) is None
    client.converse.assert_not_awaited()


@pytest.mark.asyncio
async def test_explain_fails_closed_without_guardrail():
    # PRIVACY/SAFETY CONTRACT: with no guardrail configured the explainer must NOT
    # generate — it returns None and never calls the model (no unguarded output).
    client = AsyncMock()
    for gid in (None, ""):
        out = await explain_violations(
            client, [{"row": 0, "shape": "s", "message": "m"}], [{"id": 0}], namespace="d", guardrail_id=gid
        )
        assert out is None
    client.converse.assert_not_awaited()


@pytest.mark.asyncio
async def test_explain_success_returns_parsed():
    client = AsyncMock()
    client.converse.return_value = type("R", (), {"text": '{"explanation": "E", "violation_summary": "S"}'})()
    out = await explain_violations(
        client, [{"row": 0, "shape": "s", "message": "m"}], [{"id": 0}], namespace="d", guardrail_id=_GR
    )
    assert out == {"explanation": "E", "violation_summary": "S"}
    client.converse.assert_awaited_once()


@pytest.mark.asyncio
async def test_explain_forwards_guardrail_id_when_set():
    client = AsyncMock()
    client.converse.return_value = type("R", (), {"text": '{"explanation": "E", "violation_summary": "S"}'})()
    await explain_violations(
        client,
        [{"row": 0, "shape": "s", "message": "m"}],
        [{"id": 0}],
        namespace="d",
        guardrail_id=_GR,
    )
    assert client.converse.await_args.kwargs["guardrail_id"] == _GR


@pytest.mark.asyncio
async def test_explain_llm_error_fails_open_none():
    client = AsyncMock()
    client.converse.side_effect = RuntimeError("bedrock down")
    out = await explain_violations(
        client, [{"row": 0, "shape": "s", "message": "m"}], [{"id": 0}], namespace="d", guardrail_id=_GR
    )
    assert out is None


@pytest.mark.asyncio
async def test_explain_blank_explanation_returns_none():
    client = AsyncMock()
    client.converse.return_value = type("R", (), {"text": '{"explanation": "", "violation_summary": "S"}'})()
    out = await explain_violations(
        client, [{"row": 0, "shape": "s", "message": "m"}], [{"id": 0}], namespace="d", guardrail_id=_GR
    )
    assert out is None


# ── Orchestrator._resolve_explain (per-request opt-in) ───────────────────


def test_resolve_explain_defaults_off():
    assert Orchestrator._resolve_explain({}) is False
    assert Orchestrator._resolve_explain(None) is False


def test_resolve_explain_true_only_when_opted_in():
    assert Orchestrator._resolve_explain({"explainViolations": True}) is True
    assert Orchestrator._resolve_explain({"explainViolations": False}) is False
    assert Orchestrator._resolve_explain({"explainViolations": None}) is False


# ── The explanation states the real flagged-row count ────────────────────


def _warnings_on(rows: list[int]) -> list[dict]:
    return [{"row": r, "shape": "ns#AmountShape", "message": "above the allowed maximum"} for r in rows]


def test_prompt_states_the_exact_count_and_positions_beyond_the_findings_cap():
    rows = list(range(MAX_EXPLAINED_VIOLATIONS + 5))
    prompt = build_explanation_prompt(_warnings_on(rows), [], namespace="ns")
    assert f"exactly {len(rows)} record(s)" in prompt
    assert "result rows 1, 2, 3" in prompt
    assert "A record in dataset" not in prompt


def test_prompt_asks_for_the_namespace_language():
    prompt = build_explanation_prompt(_warnings_on([0]), [], namespace="ns", language="ja")
    assert 'tag "ja"' in prompt
    assert "tag " not in build_explanation_prompt(_warnings_on([0]), [], namespace="ns")


def test_the_explanation_runs_at_temperature_zero():
    from coa_serve.shacl.explain import EXPLANATION_TEMPERATURE

    assert EXPLANATION_TEMPERATURE == 0.0


@pytest.mark.parametrize(
    ("text", "flagged", "ok"),
    [
        ("Three records were flagged; 3 records need a fix.", 3, True),
        ("One record was flagged because its amount is too high.", 3, False),
        ("2 records were flagged.", 3, False),
        ("3件のレコードが検出されました。", 3, True),
        ("1件のレコードが検出されました。", 3, False),
        ("This record was flagged.", 1, True),
    ],
)
def test_count_check(text, flagged, ok):
    from coa_serve.shacl.explain import count_matches

    assert count_matches(text, flagged) is ok


@pytest.mark.asyncio
async def test_an_explanation_with_the_wrong_count_is_retried_then_dropped():
    client = AsyncMock()
    wrong = type("R", (), {"text": '{"explanation": "One record was flagged.", "violation_summary": "S"}'})()
    right = type("R", (), {"text": '{"explanation": "3 records were flagged.", "violation_summary": "S"}'})()
    client.converse.side_effect = [wrong, right]
    out = await explain_violations(client, _warnings_on([0, 1, 2]), [], namespace="d", guardrail_id=_GR)
    assert out == {"explanation": "3 records were flagged.", "violation_summary": "S"}
    assert client.converse.await_args.kwargs["temperature"] == 0.0

    client.converse.side_effect = [wrong, wrong]
    assert await explain_violations(client, _warnings_on([0, 1, 2]), [], namespace="d", guardrail_id=_GR) is None


@pytest.mark.parametrize(
    ("text", "flagged"),
    [
        ("1行目、3行目、5行目のレコードが検出されました。3件です。", 3),
        ("Each of the 3 records was flagged; the record's filing date is missing.", 3),
    ],
)
def test_count_check_accepts_positions_and_ordinary_plural_prose(text, flagged):
    from coa_serve.shacl.explain import count_matches

    assert count_matches(text, flagged) is True


@pytest.mark.asyncio
async def test_the_retry_after_a_wrong_count_asks_for_the_exact_count():
    client = AsyncMock()
    wrong = type("R", (), {"text": '{"explanation": "One record was flagged.", "violation_summary": "S"}'})()
    right = type("R", (), {"text": '{"explanation": "3 records were flagged.", "violation_summary": "S"}'})()
    client.converse.side_effect = [wrong, right]
    await explain_violations(client, _warnings_on([0, 1, 2]), [], namespace="d", guardrail_id=_GR)
    first, second = (call.args[0] for call in client.converse.await_args_list)
    assert first != second
    assert "exactly 3 record(s)" in second
