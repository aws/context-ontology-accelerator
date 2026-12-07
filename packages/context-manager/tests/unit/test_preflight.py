# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the deterministic preflight checks (system gate and per-tier gates)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.mode import ACCEPTED_REQUEST_MODES
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import TierGating
from coa_serve.preflight import (
    RejectionCode,
    SystemPreflight,
    Tier1Preflight,
    Tier2Preflight,
    Tier3Preflight,
    TierDecision,
    looks_like_gibberish,
)
from coa_serve.tier2.skip.evaluator import Tier2SkipDecision
from pydantic import ValidationError
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PREFLIGHT_DIR = _REPO_ROOT / "packages" / "context-manager" / "src" / "coa_serve" / "preflight"

_MIXED = SourceComposition(has_structured_source=True, has_unstructured_source=True)
_DB_ONLY = SourceComposition(has_structured_source=True, has_unstructured_source=False)
_DOCS_ONLY = SourceComposition(has_structured_source=False, has_unstructured_source=True)
_UNKNOWN = SourceComposition.unknown_composition()


def _registry(exists: bool | None = True, *, raises: bool = False) -> MagicMock:
    registry = MagicMock()
    if raises:
        registry.namespace_exists = AsyncMock(side_effect=RuntimeError("ddb down"))
    else:
        registry.namespace_exists = AsyncMock(return_value=exists)
    return registry


# ── Gibberish heuristic ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "xq zzv plmk qwrt vbnm",
        "asdfghjkl qwrtpl zxcvbnmkl ffffffff",
        "!!! ??? ### $$$ %%%",
        "1234 5678 9012 3456 7890",
    ],
)
def test_looks_like_gibberish_rejects_unreadable_text(text):
    assert looks_like_gibberish(text, language="en")


@pytest.mark.parametrize(
    "text",
    [
        "How many orders shipped last week?",
        "xq zzv plmk",  # three tokens or fewer is never rejected
        "asdf",
        "What was net revenue in Q3 FY24?",
        "SQL KPI MRR ARR NPS",  # acronyms
        "Show 10-Q filings for 2024 and 2025",
        "去年第三季度的净收入是多少",  # Chinese, written without spaces
        "先月の注文数は何件ですか 東京 大阪 名古屋",  # Japanese
        "ยอดขายเดือนที่แล้ว เท่าไหร่ ครับ ขอบคุณ",  # Thai
        "Какая выручка была в третьем квартале",  # Cyrillic
        "ما هي الإيرادات في الربع الثالث",  # Arabic
    ],
)
def test_looks_like_gibberish_accepts_readable_questions(text):
    assert not looks_like_gibberish(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("aaaaaaaa bbbbbbbb cccccccc dddddddd", True),  # repeated characters
        ("😀 😀 😀 😀 😀", True),  # no letters in any script
        ("strengths rhythms twelfths glimpsed", False),  # long but real consonant runs
        ("Show Москва revenue for this quarter please", False),  # a non-Latin word anywhere
        ("revenue  by   region   last    quarter", False),  # extra whitespace
        ("bcdfghjk qwrtz xvbnm plkjh", True),
    ],
)
def test_looks_like_gibberish_edge_cases(text, expected):
    assert looks_like_gibberish(text, language="en") is expected


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("en", True),
        ("en-US", True),
        ("EN", True),
        ("cs", False),  # Czech: not judged by English word shape
        ("cy", False),  # Welsh
        (None, False),  # language not set: skip the shape check
        ("", False),
    ],
)
def test_looks_like_gibberish_shape_check_is_english_only(language, expected):
    # Vowel-less Latin text reads as mash in English but is a real sentence in
    # Czech ("strc prst skrz krk a vlk"); only an English namespace rejects it.
    assert looks_like_gibberish("strc prst skrz krk a vlk", language=language) is expected


def test_looks_like_gibberish_no_letters_rejected_in_every_language():
    # The no-letters-at-all rule does not depend on the namespace language.
    for language in ("en", "cs", None):
        assert looks_like_gibberish("!!! ??? ### $$$ %%%", language=language)


def test_looks_like_gibberish_never_rejects_a_known_namespace_term():
    assert looks_like_gibberish("zzv qrtx plmk wxyz", language="en")
    assert not looks_like_gibberish("zzv qrtx plmk wxyz", known_terms=["qrtx"], language="en")
    # Metric names use underscores; a question may write them either way.
    assert not looks_like_gibberish("bvx mrr_qtd zzkk pqrst", known_terms=["mrr_qtd"], language="en")
    assert not looks_like_gibberish("bvx mrr qtd zzkk pqrst", known_terms=["mrr_qtd"], language="en")
    assert not looks_like_gibberish("bvx MRR_QTD zzkk pqrst", known_terms=["mrr qtd"], language="en")


def _benchmark_questions() -> list[str]:
    questions: list[str] = []
    for path in sorted(_REPO_ROOT.glob("benchmarks/*/questions/**/*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = data if isinstance(data, list) else data.get("questions") or [data]
        for item in items:
            if isinstance(item, dict):
                text = item.get("question") or item.get("query")
                if isinstance(text, str) and text.strip():
                    questions.append(text.strip())
    return questions


def test_no_benchmark_question_is_rejected_as_gibberish():
    questions = _benchmark_questions()
    if not questions:
        pytest.skip("benchmark question files are not present in this checkout")
    rejected = [q for q in questions if looks_like_gibberish(q, language="en")]
    assert not rejected, f"{len(rejected)} benchmark questions rejected as gibberish, e.g. {rejected[:3]}"


# ── System gate ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("query", ["", "   ", "\t\n "])
async def test_check_request_rejects_empty_query(query):
    verdict = await SystemPreflight(_registry()).check_request(query, "ns")
    assert verdict.rejected
    assert verdict.code is RejectionCode.EMPTY_QUERY


async def test_check_request_rejects_gibberish():
    verdict = await SystemPreflight(_registry()).check_request("xq zzv plmk qwrt vbnm", "ns", language="en")
    assert verdict.code is RejectionCode.GIBBERISH


async def test_check_request_does_not_reject_gibberish_when_language_is_not_english():
    # Same text, non-English namespace: the shape check does not run, so it is not rejected.
    verdict = await SystemPreflight(_registry()).check_request("strc prst skrz krk a vlk", "ns", language="cs")
    assert not verdict.rejected
    unset = await SystemPreflight(_registry()).check_request("strc prst skrz krk a vlk", "ns")
    assert not unset.rejected


async def test_check_request_rejects_unknown_namespace():
    registry = _registry(exists=False)
    verdict = await SystemPreflight(registry).check_request("How many orders shipped?", "missing-ns")
    assert verdict.code is RejectionCode.UNKNOWN_NAMESPACE
    registry.namespace_exists.assert_awaited_once_with("missing-ns")


@pytest.mark.parametrize(
    "options",
    [
        {"tierOverride": 0},
        {"tierOverride": 4},
        {"tierOverride": True},
        {"tierOverride": "2"},
        {"startTier": 5},
        {"mode": "bogus"},
        {"mode": "auto"},  # not a wire value until routing lands
    ],
)
async def test_check_request_rejects_invalid_pin(options):
    verdict = await SystemPreflight(_registry()).check_request("How many orders shipped?", "ns", options)
    assert verdict.code is RejectionCode.INVALID_OPTION


@pytest.mark.parametrize("mode", [["standard"], {"mode": "standard"}, 5])
async def test_check_request_rejects_a_non_string_mode_without_raising(mode):
    verdict = await SystemPreflight(_registry()).check_request("How many orders shipped?", "ns", {"mode": mode})
    assert verdict.code is RejectionCode.INVALID_OPTION


async def test_check_request_accepts_a_question_naming_a_known_term():
    verdict = await SystemPreflight(_registry()).check_request("zzv qrtx plmk wxyz", "ns", known_terms=["qrtx"])
    assert not verdict.rejected


async def test_check_request_logs_each_rejection_without_the_question_text():
    question = "xq zzv plmk qwrt vbnm"
    with capture_logs() as logs:
        verdict = await SystemPreflight(_registry()).check_request(question, "ns-1", language="en")
    assert verdict.code is RejectionCode.GIBBERISH
    rejected = [entry for entry in logs if entry["event"] == "preflight_rejected"]
    assert rejected == [
        {"event": "preflight_rejected", "rejection_code": "GIBBERISH", "namespace": "ns-1", "log_level": "info"}
    ]
    assert all(question not in str(entry) for entry in logs)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"tierOverride": 1},
        {"tierOverride": 3, "startTier": 2},
        {"mode": "standard"},
        {"mode": "deep-reasoning"},
        {"mode": "agentic"},
        {"tierOverride": None, "mode": None},
    ],
)
async def test_check_request_accepts_valid_options(options):
    verdict = await SystemPreflight(_registry()).check_request("How many orders shipped?", "ns", options)
    assert not verdict.rejected
    assert verdict.code is None


@pytest.mark.parametrize("registry", [_registry(exists=None), _registry(raises=True), None])
async def test_check_request_fails_open_when_namespace_existence_is_undetermined(registry):
    verdict = await SystemPreflight(registry).check_request("How many orders shipped?", "ns")
    assert not verdict.rejected


async def test_check_request_skips_the_namespace_lookup_after_a_cheap_rejection():
    registry = _registry()
    await SystemPreflight(registry).check_request("", "ns")
    registry.namespace_exists.assert_not_awaited()


def test_preflight_package_never_imports_an_llm_client():
    """Preflight makes no LLM call: no module in the package imports a model client."""
    forbidden = ("bedrock", "llm", "anthropic", "openai")
    for path in _PREFLIGHT_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(alias.name for alias in node.names)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                assert not any(f in name.lower() for f in forbidden), f"{path.name} imports {name}"


# ── Per-tier gates ────────────────────────────────────────────────────────────


def _resolver(
    *, loaded: bool = True, metrics: list | None = None, raises: bool = False, stale: bool = False
) -> MagicMock:
    resolver = MagicMock()
    resolver.loaded = loaded
    resolver.is_stale.return_value = stale
    if raises:
        resolver.list_all.side_effect = RuntimeError("index broken")
    else:
        resolver.list_all.return_value = [{"name": "net_revenue"}] if metrics is None else metrics
    return resolver


@pytest.mark.parametrize(
    ("composition", "resolver", "expected"),
    [
        (_DOCS_ONLY, _resolver(), TierDecision.SKIP),
        (_MIXED, _resolver(metrics=[]), TierDecision.SKIP),  # empty index, fresh -> proof of no metrics
        (_MIXED, _resolver(metrics=[], stale=True), TierDecision.ABSTAIN),  # empty but stale -> match may answer
        (_MIXED, _resolver(), TierDecision.RUN),
        (_DB_ONLY, _resolver(), TierDecision.RUN),
        (_MIXED, _resolver(loaded=False), TierDecision.ABSTAIN),
        (_UNKNOWN, _resolver(), TierDecision.ABSTAIN),
        (_MIXED, None, TierDecision.ABSTAIN),
        (_MIXED, _resolver(raises=True), TierDecision.ABSTAIN),
    ],
)
def test_tier1_preflight_decide(composition, resolver, expected):
    assert Tier1Preflight(resolver).decide("ns", composition) is expected


def test_tier1_preflight_takes_no_allowed_metrics_argument():
    # Authorization (an empty allowedMetrics is deny-all) stays with the
    # orchestrator's _enforce_allowed_metrics, which runs only if Tier 1 runs.
    # The gate must not be able to SKIP Tier 1 on the caller's grant, so it
    # does not take allowed_metrics at all.
    import inspect

    assert "allowed_metrics" not in inspect.signature(Tier1Preflight.decide).parameters


def test_tier1_preflight_runs_when_metrics_exist_regardless_of_grant():
    # A namespace with a governed metric always RUNs Tier 1, so the metric deny
    # downstream gets its chance to fire for a deny-all (allowedMetrics=[]) caller.
    assert Tier1Preflight(_resolver()).decide("ns", _MIXED) is TierDecision.RUN


def _evaluator(decision: Tier2SkipDecision | None = None, *, raises: bool = False) -> MagicMock:
    evaluator = MagicMock()
    if raises:
        evaluator.should_skip_tier2 = AsyncMock(side_effect=RuntimeError("aoss down"))
    else:
        evaluator.should_skip_tier2 = AsyncMock(return_value=decision)
    return evaluator


@pytest.mark.parametrize(
    ("composition", "evaluator", "expected"),
    [
        (_DOCS_ONLY, _evaluator(Tier2SkipDecision.RUN), TierDecision.SKIP),
        (_MIXED, _evaluator(Tier2SkipDecision.SKIP), TierDecision.SKIP),
        (_MIXED, _evaluator(Tier2SkipDecision.RUN), TierDecision.RUN),
        (_MIXED, _evaluator(Tier2SkipDecision.ABSTAIN), TierDecision.ABSTAIN),
        (_UNKNOWN, _evaluator(Tier2SkipDecision.RUN), TierDecision.RUN),
        (_MIXED, None, TierDecision.ABSTAIN),
        (_MIXED, _evaluator(raises=True), TierDecision.ABSTAIN),
        (_MIXED, _evaluator("unexpected"), TierDecision.ABSTAIN),  # not a known decision
    ],
)
async def test_tier2_preflight_decide(composition, evaluator, expected):
    decision = await Tier2Preflight(evaluator).decide("q", "ns", composition, None, trace=MagicMock())
    assert decision is expected


@pytest.mark.parametrize(
    ("composition", "expected"),
    [
        (_DB_ONLY, TierDecision.SKIP),
        (_DOCS_ONLY, TierDecision.RUN),
        (_MIXED, TierDecision.RUN),
        (_UNKNOWN, TierDecision.ABSTAIN),
    ],
)
def test_tier3_preflight_vector_search(composition, expected):
    assert Tier3Preflight().vector_search(composition) is expected


@pytest.mark.parametrize(
    ("composition", "expected"),
    [
        (_DB_ONLY, TierDecision.RUN),  # no documents: graph traversal and synthesis still run
        (_DOCS_ONLY, TierDecision.RUN),
        (_MIXED, TierDecision.RUN),
        (_UNKNOWN, TierDecision.ABSTAIN),
    ],
)
def test_tier3_preflight_decide_never_skips_the_tier(composition, expected):
    assert Tier3Preflight().decide(composition) is expected


@pytest.mark.parametrize("composition", [_MIXED, _DB_ONLY, _DOCS_ONLY])
async def test_per_tier_composition_rules_match_tier_gating(composition):
    """The gates must skip exactly what ``TierGating.from_composition`` skips, so they never drift."""
    gating = TierGating.from_composition(composition)
    tier1 = Tier1Preflight(_resolver()).decide("ns", composition)
    tier2 = await Tier2Preflight(_evaluator(Tier2SkipDecision.RUN)).decide(
        "q", "ns", composition, None, trace=MagicMock()
    )
    tier3_vector = Tier3Preflight().vector_search(composition)
    assert (tier1 is TierDecision.SKIP) == gating.skip_tier1
    assert (tier2 is TierDecision.SKIP) == gating.skip_tier2
    assert (tier3_vector is TierDecision.SKIP) == gating.skip_tier3_vector_search
    assert Tier3Preflight().decide(composition) is not TierDecision.SKIP  # Tier 3 itself is never skipped


def test_tier3_preflight_logs_the_namespace_when_its_check_fails():
    broken = MagicMock()
    type(broken).unknown = property(lambda self: (_ for _ in ()).throw(RuntimeError("bad composition")))
    with capture_logs() as logs:
        decision = Tier3Preflight().vector_search(broken, namespace="ns-3")
    assert decision is TierDecision.ABSTAIN
    assert any(e["event"] == "preflight_tier3_check_failed" and e["namespace"] == "ns-3" for e in logs)


# ── Mode set: preflight and the request model must accept the same strings ──


@pytest.mark.parametrize("mode", sorted(ACCEPTED_REQUEST_MODES))
async def test_accepted_modes_pass_both_request_model_and_preflight(mode):
    """Every accepted mode validates on the request model AND is not rejected by preflight."""
    # Request model accepts it (no ValidationError raised).
    InvokeRequest(query="How many orders shipped?", namespace="ns", options={"mode": mode})
    # Preflight does not reject it as an invalid pin.
    verdict = await SystemPreflight(_registry()).check_request("How many orders shipped?", "ns", {"mode": mode})
    assert verdict.code is not RejectionCode.INVALID_OPTION


async def test_mode_sets_do_not_drift_on_an_unaccepted_value():
    """A value outside the shared set is rejected by BOTH, so neither can drift open.

    'auto' is parsed by resolve_mode but is not a wire value yet, so today both the
    request model and preflight reject it; when the router wiring adds it to
    ACCEPTED_REQUEST_MODES it becomes accepted in both at once.
    """
    for bogus in ("auto", "no-such-mode"):
        assert bogus not in ACCEPTED_REQUEST_MODES
        with pytest.raises(ValidationError):
            InvokeRequest(query="How many orders shipped?", namespace="ns", options={"mode": bogus})
        verdict = await SystemPreflight(_registry()).check_request("How many orders shipped?", "ns", {"mode": bogus})
        assert verdict.code is RejectionCode.INVALID_OPTION
