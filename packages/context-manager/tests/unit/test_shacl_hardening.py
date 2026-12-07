# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the runtime SHACL hardening (skip reasons, timeout, saturation,
per-request blocking, PII redaction, maxCount cross-row prune).

These cover the review-hardening surface added on top of the base feature:
  - RuntimeShaclValidator.validate() SkipReason coverage (empty/no_shapes/
    no_constrained_column/pruned) + a real-warning success path.
  - PII redaction: sanitized messages carry the column + constraint phrase but
    NEVER the raw offending value.
  - shape_source: sh:maxCount pruned (cross-row false-negative guard); sh:minCount kept.
  - R2rmlRowToRdf.resolves_to_constrained True/False.
  - EmfShaclMetrics.emit: one JSON EMF line to stdout with the COA/Serve namespace,
    Reason dimension, and the three metric values.
  - config.load_config env parsing for the SHACL_* knobs.
  - Orchestrator._resolve_blocking (staticmethod) and _apply_shacl_blocking
    (drop-and-log row filtering) + async timeout/saturation skip reasons via a
    lightweight Orchestrator instance.

No AWS / network: artifact readers are injected in-memory callables; the trace is a fake.
"""

from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock

import pytest
from coa_common.shacl.plugins import merge_outcomes
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf
from coa_common.shacl.runtime_validator import (
    ConformanceWarning,
    RuntimeShaclValidator,
    SkipReason,
    ValidationOutcome,
)
from coa_common.shacl.shape_source import S3ConstraintsTtlSource
from coa_serve.clients.ttl_cache import TtlLruCache
from coa_serve.orchestrator import Orchestrator
from coa_serve.shacl.metrics import ERROR_REASONS, EmfShaclMetrics

pytestmark = pytest.mark.unit

NS = "http://ex.org/ont#"


# ── Inline fixtures: a Claims class with claims_amount xsd:decimal, minInclusive 100 ──


@pytest.fixture
def shapes_ttl() -> str:
    """A minimal property shape: claims_amount is xsd:decimal with sh:minInclusive 100."""
    return f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:ClaimShape a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [
    sh:path ind:claims_amount ;
    sh:datatype xsd:decimal ;
    sh:minInclusive 100
  ] .
"""


@pytest.fixture
def r2rml_ttl() -> str:
    """R2RML reverse-map: the `amount` column maps to ind:claims_amount (xsd:decimal)."""
    return f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{\\"id\\"}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_amount ;
      rr:objectMap [ rr:column "amount" ; rr:datatype xsd:decimal ] ] .
"""


@pytest.fixture
def validator(shapes_ttl: str, r2rml_ttl: str) -> RuntimeShaclValidator:
    shape_source = S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl)
    row_to_rdf = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8))
    return RuntimeShaclValidator(shape_source, row_to_rdf)


# ── RuntimeShaclValidator: every SkipReason + success ────────────────────────


def test_validate_no_rows_skips_empty(validator: RuntimeShaclValidator):
    out = validator.validate([], ["amount"], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason is SkipReason.EMPTY
    assert out.reason == "empty"


def test_validate_no_columns_skips_empty(validator: RuntimeShaclValidator):
    out = validator.validate([{"amount": 50}], [], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason is SkipReason.EMPTY


def test_validate_no_shapes_artifact_skips_no_shapes(r2rml_ttl: str):
    v = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: ""),
        R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)),
    )
    out = v.validate([{"amount": 50}], ["amount"], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason is SkipReason.NO_SHAPES


def test_validate_unconstrained_column_skips_no_constrained_column(validator: RuntimeShaclValidator):
    # Project only a column that maps to no constrained property.
    out = validator.validate([{"id": 1}], ["id"], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason is SkipReason.NO_CONSTRAINED_COLUMN


def test_validate_all_null_constrained_column_still_runs(validator: RuntimeShaclValidator):
    # The constrained column IS projected but every value is NULL. The row still
    # stands for its entity, so the class is typed and validation runs. This
    # shape has only value-level components (sh:datatype, sh:minInclusive), which
    # fire only on an emitted value, so there are no warnings; a sh:minCount on
    # the class would fire (see the left-join cases in test_shacl_runtime.py).
    out = validator.validate(
        [{"id": 1, "amount": None}, {"id": 2, "amount": None}],
        ["id", "amount"],
        "demo",
        "v1",
    )
    assert out.skipped is False
    assert out.skip_reason is None
    assert out.warnings == [], "value-level components do not fire on an absent (NULL) value"


def test_validate_conforming_rows_success_no_warnings(validator: RuntimeShaclValidator):
    out = validator.validate([{"id": 1, "amount": "150.00"}], ["id", "amount"], "demo", "v1")
    assert out.skipped is False
    assert out.skip_reason is None
    assert out.reason is None
    assert out.warnings == []
    assert out.status == "success"


def test_validate_below_minimum_flags_offending_row(validator: RuntimeShaclValidator):
    rows = [
        {"id": 1, "amount": "150.00"},  # conforms (>= 100)
        {"id": 2, "amount": "50.00"},  # violates minInclusive 100
    ]
    out = validator.validate(rows, ["id", "amount"], "demo", "v1")
    assert out.skipped is False
    assert {w.row for w in out.warnings} == {1}
    # Rows are never mutated.
    assert rows[1]["amount"] == "50.00"


def test_validate_pyshacl_error_skips_validator_error(monkeypatch, validator: RuntimeShaclValidator):
    """A raise from pyshacl fails open with skip reason validator_error."""
    from coa_common.shacl import runtime_validator as rv

    def boom(*a, **k):
        raise RuntimeError("pyshacl exploded")

    monkeypatch.setattr(rv, "shacl_validate", boom)
    out = validator.validate([{"id": 1, "amount": "150.00"}], ["id", "amount"], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason is SkipReason.VALIDATOR_ERROR


def test_validation_outcome_skip_classmethod_sets_reason():
    out = ValidationOutcome.skip(SkipReason.ROW_CAP)
    assert out.skipped is True
    assert out.skip_reason is SkipReason.ROW_CAP
    assert out.reason == "row_cap"
    assert out.status == "skipped"


# ── PII redaction: sanitized message carries column + phrase, NOT the value ──


def test_validate_message_is_pii_redacted(validator: RuntimeShaclValidator):
    """A below-minimum violation on a possibly-sensitive column must surface the
    column local-name + a constraint phrase, but NEVER the raw offending value."""
    raw_value = "50.00"
    out = validator.validate([{"id": 1, "amount": raw_value}], ["id", "amount"], "demo", "v1")
    assert out.skipped is False
    assert len(out.warnings) == 1
    msg = out.warnings[0].message
    # Column local-name present.
    assert "claims_amount" in msg
    # A human constraint phrase present (minInclusive => "below the allowed minimum").
    assert "below the allowed minimum" in msg
    # The raw offending value must NOT leak into the trace/UI message.
    assert raw_value not in msg
    assert "50" not in msg


# ── shape_source: sh:maxCount pruned, sh:minCount kept ───────────────────────


def test_shape_source_maxcount_only_prunes_to_empty():
    """A shapes graph whose ONLY constraint on a property is sh:maxCount must yield
    an EMPTY ParsedShapes (cross-row false-negative guard: maxCount removed)."""
    ttl = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
ind:S a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_id ; sh:maxCount 1 ] .
"""
    parsed = S3ConstraintsTtlSource(lambda ns, ver: ttl).load("demo", "v1")
    assert parsed.is_empty is True
    assert f"{NS}claims_id" not in parsed.constrained_property_uris


def test_shape_source_mincount_is_kept():
    """sh:minCount is a genuine per-row check and stays in the constrained index."""
    ttl = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
ind:S a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_status ; sh:minCount 1 ] .
"""
    parsed = S3ConstraintsTtlSource(lambda ns, ver: ttl).load("demo", "v1")
    assert parsed.is_empty is False
    assert f"{NS}claims_status" in parsed.constrained_property_uris


def test_shape_source_maxcount_pruned_but_mincount_sibling_kept():
    """A property carrying BOTH maxCount and minCount is kept (via minCount); a
    maxCount-only sibling is pruned — proving maxCount alone never qualifies."""
    ttl = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
ind:S a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_status ; sh:minCount 1 ; sh:maxCount 1 ] ;
  sh:property [ sh:path ind:claims_uid ; sh:maxCount 1 ] .
"""
    parsed = S3ConstraintsTtlSource(lambda ns, ver: ttl).load("demo", "v1")
    assert f"{NS}claims_status" in parsed.constrained_property_uris
    assert f"{NS}claims_uid" not in parsed.constrained_property_uris


def test_shape_source_pruned_GRAPH_excludes_dropped_shapes_not_just_index():
    """The earlier code built the pruning INDEX but handed pyshacl
    the WHOLE artifact, so sh:nodeKind/sh:class/sh:maxCount shapes fired on 100%
    of conforming rows. The prior tests asserted only constrained_property_uris
    (the index) — never the graph. This asserts the GRAPH handed to pyshacl:
    dropped property shapes' sh:path URIs must NOT appear in parsed.graph, while
    kept ones (and their sh:in list) must.
    """
    from rdflib.collection import Collection
    from rdflib.namespace import Namespace

    SH = Namespace("http://www.w3.org/ns/shacl#")
    ttl = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:S a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_amount ; sh:datatype xsd:decimal ] ;
  sh:property [ sh:path ind:claims_status ; sh:in ( "open" "closed" ) ] ;
  sh:property [ sh:path ind:claims_ref ; sh:nodeKind sh:IRI ; sh:class ind:Party ] ;
  sh:property [ sh:path ind:claims_uid ; sh:maxCount 1 ] .
"""
    parsed = S3ConstraintsTtlSource(lambda ns, ver: ttl).load("demo", "v1")
    assert parsed.graph is not None
    g = parsed.graph
    paths_in_graph = {str(o) for _s, _p, o in g.triples((None, SH.path, None))}

    # Dropped: REFERENCE (nodeKind/class) and maxCount-only must be absent from
    # the graph pyshacl evaluates — not merely absent from the index.
    assert f"{NS}claims_ref" not in paths_in_graph, "nodeKind/class shape leaked into pyshacl graph"
    assert f"{NS}claims_uid" not in paths_in_graph, "maxCount-only shape leaked into pyshacl graph"
    # Belt-and-suspenders: the predicates themselves must be gone too.
    assert not list(g.triples((None, SH.nodeKind, None)))
    assert not list(g.triples((None, SH["class"], None)))
    assert not list(g.triples((None, SH.maxCount, None)))

    # Kept: datatype + sh:in remain, and the sh:in rdf:list is intact (subtree
    # copy did not truncate it).
    assert f"{NS}claims_amount" in paths_in_graph
    assert f"{NS}claims_status" in paths_in_graph
    in_head = next(g.objects(predicate=SH["in"]), None)
    assert in_head is not None, "sh:in list dropped during pruning"
    assert [str(x) for x in Collection(g, in_head)] == ["open", "closed"]


# ── R2rmlRowToRdf.resolves_to_constrained ────────────────────────────────────


def test_resolves_to_constrained_true_for_mapped_constrained_column(r2rml_ttl: str):
    r2rml = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8))
    constrained = frozenset({f"{NS}claims_amount"})
    assert r2rml.resolves_to_constrained("amount", "demo", "v1", constrained) is True


def test_resolves_to_constrained_false_for_unmapped_or_unconstrained(r2rml_ttl: str):
    r2rml = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8))
    constrained = frozenset({f"{NS}claims_amount"})
    # Unknown column: no mapping at all.
    assert r2rml.resolves_to_constrained("id", "demo", "v1", constrained) is False
    # Mapped column but its property is not in the constrained set.
    assert r2rml.resolves_to_constrained("amount", "demo", "v1", frozenset()) is False


# ── EmfShaclMetrics.emit: EMF lines to stdout via coa_common.metrics ─────────


def test_emf_metrics_emit_writes_emf_lines(capsys):
    EmfShaclMetrics().emit(
        reason="validator_timeout",
        namespace="demo",
        violation_count=3,
        duration_ms=42,
    )
    out = [ln for ln in capsys.readouterr().out.strip().splitlines() if ln.strip()]
    # Delegates to coa_common.metrics.emit_metric, which writes one EMF record per
    # metric (3 lines): ShaclValidations{Reason}, ShaclViolations, ShaclLatencyMs.
    recs = [json.loads(ln) for ln in out]
    by_name = {}
    for rec in recs:
        cw = rec["_aws"]["CloudWatchMetrics"][0]
        assert cw["Namespace"] == "COA/Serve"
        name = cw["Metrics"][0]["Name"]
        by_name[name] = (rec, cw)
    assert set(by_name) == {"ShaclValidations", "ShaclViolations", "ShaclLatencyMs"}
    # Only ShaclValidations carries the Reason dimension (what the CDK alarm sums).
    val_rec, val_cw = by_name["ShaclValidations"]
    assert ["Reason"] in val_cw["Dimensions"]
    assert val_rec["Reason"] == "validator_timeout"
    assert val_rec["ShaclValidations"] == 1
    assert by_name["ShaclViolations"][0]["ShaclViolations"] == 3
    assert by_name["ShaclLatencyMs"][0]["ShaclLatencyMs"] == 42


def test_emf_error_reasons_contains_error_timeout_saturated():
    assert set(ERROR_REASONS) == {"validator_error", "validator_timeout", "validator_saturated"}


# ── config.load_config: SHACL_* env parsing ──────────────────────────────────


def _patch_ssm(monkeypatch):
    monkeypatch.setenv("SSM_PREFIX", "/coa")
    monkeypatch.setenv("ENVIRONMENT", "local")
    monkeypatch.setattr("coa_serve.config._get_ssm_parameter", lambda *a, **k: "")


def test_load_config_validation_disabled_when_env_false(monkeypatch):
    from coa_serve.config import load_config

    _patch_ssm(monkeypatch)
    monkeypatch.setenv("SHACL_VALIDATION_ENABLED", "false")
    assert load_config().shacl_validation_enabled is False


def test_load_config_validation_enabled_defaults_true_when_unset(monkeypatch):
    from coa_serve.config import load_config

    _patch_ssm(monkeypatch)
    monkeypatch.delenv("SHACL_VALIDATION_ENABLED", raising=False)
    cfg = load_config()
    assert cfg.shacl_validation_enabled is True
    # Defaults for the tuning knobs when unset.
    assert cfg.shacl_timeout_s == 3
    assert cfg.shacl_max_validation_rows == 5000
    assert cfg.shacl_executor_workers == 2


def test_load_config_timeout_invalid_falls_back_to_default(monkeypatch):
    from coa_serve.config import load_config

    _patch_ssm(monkeypatch)
    monkeypatch.setenv("SHACL_TIMEOUT_S", "not-an-int")
    assert load_config().shacl_timeout_s == 3


def test_load_config_timeout_out_of_range_falls_back_to_default(monkeypatch):
    from coa_serve.config import load_config

    _patch_ssm(monkeypatch)
    monkeypatch.setenv("SHACL_TIMEOUT_S", "99999")  # above the [1,60] range
    assert load_config().shacl_timeout_s == 3


def test_default_timeout_covers_default_row_cap_no_warning(monkeypatch, caplog):
    # At defaults the timeout must be able to cover the row cap, so no
    # inconsistency warning fires (3s * 2000 rows/s >= the 5000-row cap).
    import logging

    from coa_serve.config import load_config

    _patch_ssm(monkeypatch)
    for var in ("SHACL_TIMEOUT_S", "SHACL_MAX_VALIDATION_ROWS"):
        monkeypatch.delenv(var, raising=False)
    with caplog.at_level(logging.WARNING):
        load_config()
    assert "shacl_budget_inconsistent" not in caplog.text


def test_warn_when_timeout_too_small_for_row_cap(monkeypatch):
    # A small timeout against a large row cap silently under-validates.
    # The load-time check must flag the inconsistency (advisory warning, not a raise).
    from coa_serve.config import _warn_if_shacl_budget_inconsistent

    logged = {}

    class _Rec:
        def warning(self, event, **kw):
            logged["event"] = event
            logged.update(kw)

    import coa_serve.config as cfgmod

    orig = cfgmod.logger
    cfgmod.logger = _Rec()  # type: ignore[assignment]
    try:
        _warn_if_shacl_budget_inconsistent(timeout_s=1, max_rows=5000)  # 1*2000 < 5000
    finally:
        cfgmod.logger = orig
    assert logged.get("event") == "shacl_budget_inconsistent"
    assert logged.get("shacl_timeout_s") == 1
    assert logged.get("shacl_max_validation_rows") == 5000


# ── Orchestrator._resolve_blocking (staticmethod) ────────────────────────────


def test_resolve_blocking_option_overrides_default_true():
    assert Orchestrator._resolve_blocking({"shaclBlocking": True}, False) is True


def test_resolve_blocking_request_cannot_turn_off_below_default():
    """TIGHTEN-ONLY: a request may turn blocking ON but never OFF below the default."""
    assert Orchestrator._resolve_blocking({"shaclBlocking": False}, True) is True


def test_resolve_blocking_request_can_turn_on_above_default():
    assert Orchestrator._resolve_blocking({"shaclBlocking": True}, False) is True


def test_resolve_blocking_absent_option_uses_default():
    assert Orchestrator._resolve_blocking({}, True) is True
    assert Orchestrator._resolve_blocking({}, False) is False


def test_resolve_blocking_none_option_uses_default():
    assert Orchestrator._resolve_blocking({"shaclBlocking": None}, True) is True
    assert Orchestrator._resolve_blocking({"shaclBlocking": None}, False) is False


# ── Orchestrator._apply_shacl_blocking (drop-and-log row filtering) ───────────


def _orch(shacl_validator=None, **kw) -> Orchestrator:
    return Orchestrator(
        metric_resolver=MagicMock(),
        knowledge_retriever=MagicMock(),
        structured_query_tier=MagicMock(),
        shacl_validator=shacl_validator,
        **kw,
    )


def test_apply_blocking_drops_only_violating_rows():
    orch = _orch()
    rows = [{"id": 0}, {"id": 1}, {"id": 2}]
    outcome = ValidationOutcome(skipped=False, warnings=[ConformanceWarning(1, f"{NS}claims_amount", "bad")])
    trace = MagicMock()
    kept = orch._apply_shacl_blocking(rows, outcome, namespace="demo", trace=trace)
    assert kept == [{"id": 0}, {"id": 2}]
    trace.record.assert_called_once()
    # Withholding is a DISTINCT trace step from validation (not a 2nd "shacl_validate"),
    # so the Playground renders it as its own row.
    from coa_serve.step_ids import StepId

    assert trace.record.call_args.args[0] == StepId.SHACL_BLOCKING
    # The UI badge/formatter read these keys ("2 rows suppressed").
    detail = trace.record.call_args.kwargs["detail"]
    assert detail["rowsWithheld"] == 1
    assert detail["rowsReturned"] == 2
    assert detail["blocking"] is True


def test_apply_blocking_drops_row_for_composite_prefixed_shape():
    """A warning as produced by CompositeValidator (plugin-prefixed shape) still
    drops its row — blocking is drop-and-log with no per-shape allow-list, so the
    prefixed shape id is treated exactly like any other violation.
    """
    shape = f"{NS}claims_amount"
    # Feed a real merge through the composite path so the shape gets prefixed
    # exactly as production does — do not hand-build the prefixed string.
    merged = merge_outcomes(
        [("shacl_constraints", ValidationOutcome(skipped=False, warnings=[ConformanceWarning(1, shape, "bad")]))]
    )
    assert merged.warnings[0].shape == f"shacl_constraints:{shape}", "precondition: shape is plugin-prefixed"

    orch = _orch()
    rows = [{"id": 0}, {"id": 1}]
    trace = MagicMock()
    kept = orch._apply_shacl_blocking(rows, merged, namespace="demo", trace=trace)
    assert kept == [{"id": 0}], "the row carrying the (prefixed) violation is withheld"
    trace.record.assert_called_once()


def test_apply_blocking_skipped_outcome_returns_rows_unchanged():
    orch = _orch()
    rows = [{"id": 0}, {"id": 1}]
    outcome = ValidationOutcome.skip(SkipReason.NO_SHAPES)
    trace = MagicMock()
    assert orch._apply_shacl_blocking(rows, outcome, namespace="demo", trace=trace) is rows
    trace.record.assert_not_called()


def test_apply_blocking_no_warnings_returns_rows_unchanged():
    orch = _orch()
    rows = [{"id": 0}]
    outcome = ValidationOutcome(skipped=False, warnings=[])
    trace = MagicMock()
    assert orch._apply_shacl_blocking(rows, outcome, namespace="demo", trace=trace) is rows


def test_apply_blocking_none_outcome_returns_rows_unchanged():
    orch = _orch()
    rows = [{"id": 0}]
    trace = MagicMock()
    assert orch._apply_shacl_blocking(rows, None, namespace="demo", trace=trace) is rows


# ── Blocking mode must FAIL CLOSED on an ERROR skip ───────────────────
# Prior behaviour fail-OPENED on every skip: in blocking mode a validator that
# errored / timed out / shed load silently passed every row through, defeating
# the enforcement the operator asked for. Now an ERROR_SKIP_REASONS skip withholds
# the whole batch (policy ON, the default) and surfaces a visible trace warning;
# benign skips and load-shed caps still pass through.


@pytest.mark.parametrize(
    "reason",
    [
        SkipReason.VALIDATOR_ERROR,
        SkipReason.VALIDATOR_TIMEOUT,
        SkipReason.VALIDATOR_SATURATED,
        # Rows a cap or the Deep Reasoning switch left unchecked are unverified too.
        SkipReason.ROW_CAP,
        SkipReason.WORK_CAP,
        SkipReason.DR_VALIDATION_DISABLED,
    ],
)
def test_apply_blocking_error_skip_fails_closed_by_default(reason):
    orch = _orch()  # shacl_block_on_skip defaults True
    rows = [{"id": 0}, {"id": 1}]
    outcome = ValidationOutcome.skip(reason)
    trace = MagicMock()
    kept = orch._apply_shacl_blocking(rows, outcome, namespace="demo", trace=trace)
    assert kept == [], f"{reason}: couldn't-verify must withhold the whole batch, not pass it through"
    trace.record.assert_called_once()
    from coa_serve.step_ids import StepId

    assert trace.record.call_args.args[0] == StepId.SHACL_BLOCKING
    detail = trace.record.call_args.kwargs["detail"]
    assert detail["failClosedOnSkip"] is True
    assert detail["skipReason"] == reason.value
    assert detail["rowsWithheld"] == 2
    assert detail["rowsReturned"] == 0
    assert detail["warning"], "a user-surfaceable warning must be recorded on the trace"


@pytest.mark.parametrize(
    "reason",
    [SkipReason.VALIDATOR_ERROR, SkipReason.VALIDATOR_TIMEOUT, SkipReason.VALIDATOR_SATURATED],
)
def test_apply_blocking_error_skip_fails_open_when_policy_off(reason):
    orch = _orch(shacl_block_on_skip=False)  # operator chose availability over strictness
    rows = [{"id": 0}, {"id": 1}]
    outcome = ValidationOutcome.skip(reason)
    trace = MagicMock()
    assert orch._apply_shacl_blocking(rows, outcome, namespace="demo", trace=trace) is rows
    trace.record.assert_not_called()


@pytest.mark.parametrize(
    "reason",
    [
        SkipReason.NO_SHAPES,
        SkipReason.NO_CONSTRAINED_COLUMN,
        SkipReason.PRUNED,
        SkipReason.EMPTY,
        SkipReason.DISABLED,
        SkipReason.GRAPH_VALIDATION_DISABLED,
        SkipReason.GUARDRAIL_BLOCKED,
    ],
)
def test_apply_blocking_benign_skips_still_pass_through(reason):
    """Benign 'nothing to check' skips keep passing rows through even with the
    fail-closed policy on: there is nothing to block against."""
    orch = _orch()  # shacl_block_on_skip defaults True
    rows = [{"id": 0}, {"id": 1}]
    outcome = ValidationOutcome.skip(reason)
    trace = MagicMock()
    assert orch._apply_shacl_blocking(rows, outcome, namespace="demo", trace=trace) is rows
    trace.record.assert_not_called()


# ── Orchestrator._run_shacl_validation: kill switch / row cap / timeout / saturation ──


async def test_run_shacl_validation_disabled_records_disabled_skip():
    val = MagicMock()
    orch = _orch(val, shacl_validation_enabled=False)
    trace = MagicMock()
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert outcome.skip_reason is SkipReason.DISABLED
    val.validate.assert_not_called()


async def test_run_shacl_validation_success_emits_counts_in_trace_detail():
    """A conforming run records constraintsChecked/rulesChecked/shapesEvaluated
    on the shacl_validate step so the UX can show the 'all passed' counts."""
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(
        skipped=False, warnings=[], constraints_checked=3, rules_checked=1, shapes_evaluated=2
    )
    orch = _orch(val)
    trace = MagicMock()
    await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    # Find the shacl_validate record and inspect its detail.
    from coa_serve.step_ids import StepId

    calls = [c for c in trace.record.call_args_list if c.args and c.args[0] == StepId.SHACL_VALIDATE]
    assert calls, "expected a shacl_validate trace step"
    detail = calls[-1].kwargs["detail"]
    assert detail["constraintsChecked"] == 3
    assert detail["rulesChecked"] == 1
    assert detail["shapesEvaluated"] == 2
    assert detail["rowsValidated"] == 1
    assert detail["violationCount"] == 0


async def test_run_shacl_validation_skip_detail_carries_zero_counts():
    """A skip (disabled) still emits the count keys as 0 for a stable UI schema."""
    val = MagicMock()
    orch = _orch(val, shacl_validation_enabled=False)
    trace = MagicMock()
    await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    from coa_serve.step_ids import StepId

    calls = [c for c in trace.record.call_args_list if c.args and c.args[0] == StepId.SHACL_VALIDATE]
    detail = calls[-1].kwargs["detail"]
    assert detail["constraintsChecked"] == 0
    assert detail["rulesChecked"] == 0
    assert detail["shapesEvaluated"] == 0
    assert detail["skipReason"] == "disabled"


async def test_run_shacl_validation_caps_raw_warnings_but_keeps_exact_group_totals():
    """At scale the raw conformanceWarnings list is capped for payload size, while
    violationCount and violationsByGroup stay EXACT (computed over the full set)."""
    from coa_common.shacl.runtime_validator import MAX_SERIALIZED_WARNINGS

    n = MAX_SERIALIZED_WARNINGS + 50
    warnings = [
        ConformanceWarning(i, "shacl_constraints:ns#PolicyShape.premium", "m", "MinExclusiveConstraintComponent")
        for i in range(n)
    ]
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(
        skipped=False, warnings=warnings, constraints_checked=1, shapes_evaluated=1
    )
    orch = _orch(val)
    trace = MagicMock()
    await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    from coa_serve.step_ids import StepId

    calls = [c for c in trace.record.call_args_list if c.args and c.args[0] == StepId.SHACL_VALIDATE]
    detail = calls[-1].kwargs["detail"]
    # violationCount is the TRUE total; the raw list is capped.
    assert detail["violationCount"] == n
    assert len(calls[-1].kwargs["conformance_warnings"]) == MAX_SERIALIZED_WARNINGS
    # The grouped aggregate is exact over the full set.
    assert detail["shapesWithViolations"] == 1
    assert detail["violationsByGroup"][0]["rowCount"] == n


async def test_run_shacl_validation_row_cap_records_row_cap_skip():
    val = MagicMock()
    orch = _orch(val, shacl_max_validation_rows=2)
    trace = MagicMock()
    rows = [{"amount": i} for i in range(5)]  # exceeds cap of 2
    outcome = await orch._run_shacl_validation(
        rows=rows,
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert outcome.skip_reason is SkipReason.ROW_CAP
    val.validate.assert_not_called()


async def test_run_shacl_validation_row_cap_detail_carries_numbers():
    """The row_cap skip records the actual result-row count and the cap so the UI
    can render 'result set (N rows) exceeds cap (M)'."""
    val = MagicMock()
    orch = _orch(val, shacl_max_validation_rows=10)
    trace = MagicMock()
    rows = [{"amount": i} for i in range(52)]  # exceeds cap of 10
    await orch._run_shacl_validation(
        rows=rows,
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    from coa_serve.step_ids import StepId

    calls = [c for c in trace.record.call_args_list if c.args and c.args[0] == StepId.SHACL_VALIDATE]
    detail = calls[-1].kwargs["detail"]
    assert detail["skipReason"] == "row_cap"
    assert detail["resultRowCount"] == 52
    assert detail["rowCap"] == 10


async def test_tier3_hook_path_inherits_row_cap_breaker():
    """The Tier-3 agentic SHACL hook validates each structured sub-result by
    calling _run_shacl_validation with (rows, columns, ontology_version) — exactly
    the shape the DR _shacl_hook closure uses. So the Tier-3 path inherits the same
    row-count circuit breaker as Standard Tier-2: a sub-result above the cap skips
    with ROW_CAP *before* an RDF graph is built, and the validator is never called.
    This proves the breaker covers the agentic retrieval path (the Tier-3
    structured-row coverage), not only the non-agentic Tier-2 path.
    """
    val = MagicMock()
    orch = _orch(val, shacl_max_validation_rows=3)
    trace = MagicMock()
    # A single structured sub-result returning more rows than the cap.
    rows = [{"amount": i} for i in range(10)]
    outcome = await orch._run_shacl_validation(
        rows=rows,
        columns=["amount"],
        namespace="ns",
        ontology_version="v1",  # the hook passes the sub-result's ontology_version
        trace=trace,
    )
    assert outcome.skip_reason is SkipReason.ROW_CAP
    val.validate.assert_not_called()


# Holds a validator worker past a 0 s timeout; set at module teardown.
_HELD = threading.Event()


@pytest.fixture(autouse=True, scope="module")
def _release_held_workers():
    yield
    _HELD.set()


async def test_run_shacl_validation_timeout_records_timeout_skip():
    """A validate() that overruns the timeout fails open with VALIDATOR_TIMEOUT."""

    def slow_validate(**kwargs):
        _HELD.wait(5)
        return ValidationOutcome(skipped=False, warnings=[])

    val = MagicMock()
    val.validate.side_effect = slow_validate
    # timeout of 0 seconds forces asyncio.wait_for to time out immediately.
    orch = _orch(val, shacl_timeout_s=0)
    trace = MagicMock()
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert outcome.skip_reason is SkipReason.VALIDATOR_TIMEOUT


async def test_run_shacl_validation_timeout_preserves_finished_constraint_results():
    """When the composite times out but the constraints plugin
    ALREADY finished (reported via partial_sink), its violations must survive —
    the step is returned non-skipped with the violations so blocking still fires,
    and the trace detail is marked ``partial`` so coverage isn't overstated.
    Previously the whole outcome was discarded as a VALIDATOR_TIMEOUT skip."""

    from coa_serve.trace import TraceCollector

    finished_warning = ConformanceWarning(0, f"{NS}claims_amount", "amount below minimum")

    class _PartialTimingOutValidator:
        """Constraints finish fast and are pushed to the sink; 'rules' then hang
        past the deadline, so wait_for trips while constraints are already in."""

        plugin_names = ["shacl_constraints", "shacl_rules"]

        def validate(self, *, rows, columns, namespace, ontology_version, partial_sink=None):  # noqa: ARG002
            # Constraints plugin: completes with a real violation and reports it.
            constraints = ValidationOutcome(skipped=False, warnings=[finished_warning], constraints_checked=1)
            if partial_sink is not None:
                partial_sink("shacl_constraints", constraints)
            # Rules plugin: still running at the deadline.
            _HELD.wait(5)
            raise AssertionError("rules plugin should have been cut off by the deadline")

    orch = _orch(_PartialTimingOutValidator(), shacl_timeout_s=0)
    trace = TraceCollector()
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    # The finished constraints violation survived — NOT discarded as a timeout skip.
    assert outcome.skipped is False
    assert [w.message for w in outcome.warnings] == ["amount below minimum"]
    # The trace step is recorded as success with the violation and a partial marker.
    steps = [s for s in trace.steps if s.step == "shacl_validate"]
    assert len(steps) == 1
    detail = steps[0].detail
    assert detail["violationCount"] == 1
    assert detail["partial"] is True
    assert detail["partialReason"] == SkipReason.VALIDATOR_TIMEOUT.value


async def test_run_shacl_validation_timeout_no_finished_plugin_still_skips():
    """Guard: if NOTHING finished before the deadline (sink empty), the
    behaviour is unchanged — a clean VALIDATOR_TIMEOUT skip, no fabricated data."""

    def slow_validate(*, partial_sink=None, **kwargs):  # noqa: ARG001
        # Never calls the sink: the first plugin itself overran the deadline.
        _HELD.wait(5)
        return ValidationOutcome(skipped=False, warnings=[])

    val = MagicMock()
    val.validate = slow_validate
    orch = _orch(val, shacl_timeout_s=0)
    trace = MagicMock()
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert outcome.skip_reason is SkipReason.VALIDATOR_TIMEOUT


async def test_run_shacl_validation_executor_runtime_error_records_saturated_skip():
    """A RuntimeError at executor SUBMISSION (bounded pool shed / shut-down) is
    attributed to VALIDATOR_SATURATED (load-shedding), not validator_error."""
    from concurrent.futures import ThreadPoolExecutor

    val = MagicMock()
    val.validate.return_value = ValidationOutcome(skipped=False, warnings=[])
    orch = _orch(val)
    # A shut-down executor rejects run_in_executor submission with RuntimeError
    # ("cannot schedule new futures after shutdown") — the saturation signal.
    dead_executor = ThreadPoolExecutor(max_workers=1)
    dead_executor.shutdown(wait=True)
    orch._get_shacl_executor = lambda: dead_executor
    trace = MagicMock()
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert outcome.skip_reason is SkipReason.VALIDATOR_SATURATED


async def test_run_shacl_validation_semaphore_full_sheds_as_saturated():
    """When all worker slots are in-flight, new validations are shed immediately
    as VALIDATOR_SATURATED (bounded concurrency) rather than queued unbounded."""
    import asyncio as _asyncio

    val = MagicMock()
    val.validate.return_value = ValidationOutcome(skipped=False, warnings=[])
    orch = _orch(val, shacl_executor_workers=1)
    # Pre-create a fully-acquired semaphore to simulate the single worker slot
    # already being occupied by an in-flight validation.
    sem = _asyncio.Semaphore(1)
    await sem.acquire()
    orch._shacl_semaphore = sem
    trace = MagicMock()
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert outcome.skip_reason is SkipReason.VALIDATOR_SATURATED
    val.validate.assert_not_called()  # shed before submission


async def test_run_shacl_validation_zero_workers_does_not_500():
    """A misconfigured workers=0 (direct construction) must not raise ValueError
    into the query path — the executor clamps to >=1 and validation runs."""
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(skipped=False, warnings=[])
    orch = _orch(val, shacl_executor_workers=0)
    trace = MagicMock()
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    # Runs to completion (clamped pool), not a 500 / not shed.
    assert outcome.skip_reason is None
    val.validate.assert_called_once()


async def test_run_shacl_validation_timeout_holds_permit_until_orphan_finishes():
    """On timeout the worker thread keeps running (Python can't
    kill it). The bounded semaphore permit must stay HELD until that orphan
    ACTUALLY completes — NOT released the instant asyncio.wait_for times out.

    Before the fix the ``finally`` released the permit immediately, so the NEXT
    call saw an unlocked semaphore, acquired, and queued behind the orphan on the
    bounded pool instead of shedding. Here: call #1 times out while its validate()
    is still blocked, so (a) the permit is STILL held and (b) a concurrent call #2
    sheds VALIDATOR_SATURATED without ever submitting. Releasing the orphan then
    frees the permit.
    """
    import asyncio as _asyncio
    import threading as _threading
    from concurrent.futures import ThreadPoolExecutor

    release = _threading.Event()
    entered = _threading.Event()

    def blocking_validate(**kwargs):
        entered.set()
        # Block until the test lets the orphan finish (simulates a long pyshacl run
        # that outlived the wall-clock timeout).
        release.wait(timeout=5)
        return ValidationOutcome(skipped=False, warnings=[])

    val = MagicMock()
    val.validate.side_effect = blocking_validate
    # Single worker + a near-zero timeout: call #1 submits then times out while the
    # validate() is still blocked on the Event.
    orch = _orch(val, shacl_executor_workers=1, shacl_timeout_s=0.05)
    executor = ThreadPoolExecutor(max_workers=1)
    orch._get_shacl_executor = lambda: executor
    try:
        sem = orch._shacl_semaphore
        trace1 = MagicMock()
        outcome1 = await orch._run_shacl_validation(
            rows=[{"amount": 1}], columns=["amount"], namespace="ns", ontology_version=None, trace=trace1
        )
        assert outcome1.skip_reason is SkipReason.VALIDATOR_TIMEOUT
        assert entered.wait(timeout=2), "the blocking validate() should have started"

        # Pump the event loop so any callback scheduled by asyncio.wait_for's timeout
        # (it CANCELS its wrapper future, which would fire a wrapper-attached
        # done-callback on the next tick) gets its chance to run. This is what makes
        # the assertion below a NON-VACUOUS regression guard: the broken version
        # (callback on the wait_for-cancelled wrapper) releases the permit HERE,
        # while the orphan thread is still blocked on the Event; the fixed version
        # (callback on the underlying concurrent.futures.Future) does not release
        # until the thread truly completes. Without this pump the test passes by
        # scheduling luck even against the buggy code.
        for _ in range(5):
            await _asyncio.sleep(0)
        await _asyncio.sleep(0.05)

        # (a) The permit is STILL held by the orphan — the slot was NOT freed on timeout.
        assert sem.locked(), "permit must stay held while the timed-out worker still runs"

        # (b) A new call while the orphan runs sheds SATURATED and never submits again.
        trace2 = MagicMock()
        outcome2 = await orch._run_shacl_validation(
            rows=[{"amount": 2}], columns=["amount"], namespace="ns", ontology_version=None, trace=trace2
        )
        assert outcome2.skip_reason is SkipReason.VALIDATOR_SATURATED
        assert val.validate.call_count == 1, "the shed call must not submit a second validate()"

        # Let the orphan finish; the done-callback then releases the permit. Poll the
        # event loop until the callback (scheduled via call_soon_threadsafe) runs.
        release.set()
        for _ in range(100):
            if not sem.locked():
                break
            await _asyncio.sleep(0.02)
        assert not sem.locked(), "permit must be released once the orphan thread completes"
    finally:
        release.set()
        executor.shutdown(wait=True)


async def test_run_shacl_validation_disabled_and_row_cap_emit_metrics():
    """disabled and row_cap skips must emit EMF metrics (operational visibility),
    not just a trace step."""
    metrics = MagicMock()
    val = MagicMock()
    orch = _orch(val, shacl_validation_enabled=False, metrics=metrics)
    trace = MagicMock()
    await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert metrics.emit.call_args.kwargs["reason"] == "disabled"

    metrics2 = MagicMock()
    orch2 = _orch(val, shacl_max_validation_rows=1, metrics=metrics2)
    await orch2._run_shacl_validation(
        rows=[{"amount": 0}, {"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=MagicMock(),
    )
    assert metrics2.emit.call_args.kwargs["reason"] == "row_cap"


# --- Serve-side re-screen of a published rules artifact. The
# write-boundary screen (ontology-engine) rejects SERVICE (egress), SPARQL Update
# verbs (mutation), and SPARQL-based targets before publish, while KEEPING a safe
# sh:SPARQLRule whose body only reads the local graph. Serve
# re-applies the policy on load so a tampered, hand-edited, or legacy artifact
# cannot reach pyshacl with an egress/mutation construct. A rejected artifact
# degrades to the empty (no-shapes) result via ShapeSource.load's fail-open — the
# query still succeeds, rules just don't run.
#
# v1 policy: a benign sh:SPARQLRule (reads the local graph, infers triples) is
# ALLOWED; a SPARQLRule whose body federates (SERVICE) or mutates (INSERT/DELETE/
# …) is REJECTED. sh:TripleRule and read-only sh:sparql are likewise allowed.
_H1_HEAD = "@prefix sh: <http://www.w3.org/ns/shacl#> .\n@prefix ex: <http://ex/> .\n"


def test_parse_rules_rejects_service_federation():
    from coa_common.shacl.shape_source import _parse_rules

    ttl = _H1_HEAD + (
        "ex:S a sh:NodeShape ; sh:targetClass ex:T ; "
        'sh:sparql [ sh:select """SELECT $this WHERE { SERVICE <http://evil/sparql> { $this ex:p ?o } }""" ] .\n'
    )
    with pytest.raises(ValueError, match="SERVICE"):
        _parse_rules(ttl)


def test_parse_rules_rejects_service_in_sparql_rule_body():
    """A sh:SPARQLRule is KEPT, but a SERVICE (egress) in its body is rejected."""
    from coa_common.shacl.shape_source import _parse_rules

    body = 'sh:construct """CONSTRUCT { $this ex:x 1 } WHERE { SERVICE <http://evil/> { $this ex:p ?o } }"""'
    ttl = _H1_HEAD + f"ex:S a sh:NodeShape ; sh:targetClass ex:T ; sh:rule [ a sh:SPARQLRule ; {body} ] .\n"
    with pytest.raises(ValueError, match="SERVICE"):
        _parse_rules(ttl)


def test_parse_rules_rejects_mutation_in_sparql_rule_body():
    """A sh:SPARQLRule whose body carries a SPARQL Update verb (mutation) is rejected."""
    from coa_common.shacl.shape_source import _parse_rules

    # DELETE/INSERT smuggled into a rule body — must be rejected (local-graph reads only).
    body = 'sh:construct """DELETE { $this ex:p ?o } WHERE { $this ex:p ?o }"""'
    ttl = _H1_HEAD + f"ex:S a sh:NodeShape ; sh:targetClass ex:T ; sh:rule [ a sh:SPARQLRule ; {body} ] .\n"
    # An update is not a query, so the body does not parse and is refused.
    with pytest.raises(ValueError, match="only read-only queries are allowed"):
        _parse_rules(ttl)


def test_parse_rules_allows_benign_sparql_rule():
    """v1 policy: a benign local-graph sh:SPARQLRule loads active."""
    from coa_common.shacl.shape_source import _parse_rules

    body = 'sh:construct """CONSTRUCT { $this ex:x 1 } WHERE { $this ex:p ?o }"""'
    ttl = _H1_HEAD + f"ex:S a sh:NodeShape ; sh:targetClass ex:T ; sh:rule [ a sh:SPARQLRule ; {body} ] .\n"
    parsed = _parse_rules(ttl)
    assert not parsed.is_empty, "a benign sh:SPARQLRule must load active (B1b feature)"


def test_parse_rules_mutation_verb_in_string_literal_is_not_tripped():
    """A rule body mentioning an Update verb only inside a quoted value is NOT rejected."""
    from coa_common.shacl.shape_source import _parse_rules

    # "DELETE" appears only as a string value — the scrub blanks it, so this is benign.
    body = 'sh:construct """CONSTRUCT { $this ex:status \\"DELETE\\" } WHERE { $this ex:p ?o }"""'
    ttl = _H1_HEAD + f"ex:S a sh:NodeShape ; sh:targetClass ex:T ; sh:rule [ a sh:SPARQLRule ; {body} ] .\n"
    parsed = _parse_rules(ttl)
    assert not parsed.is_empty


def test_parse_rules_rejects_sparql_target():
    """SPARQL-based targets remain rejected outright."""
    from coa_common.shacl.shape_source import _parse_rules

    ttl = _H1_HEAD + (
        "ex:S a sh:NodeShape ; "
        'sh:target [ a sh:SPARQLTarget ; sh:select """SELECT $this WHERE { $this a ex:T }""" ] ; '
        "sh:property [ sh:path ex:p ; sh:minCount 1 ] .\n"
    )
    with pytest.raises(ValueError, match="sh:(SPARQLTarget|target) is not allowed"):
        _parse_rules(ttl)


def test_parse_rules_rejects_sh_update():
    from coa_common.shacl.shape_source import _parse_rules

    ttl = _H1_HEAD + 'ex:S a sh:NodeShape ; sh:sparql [ sh:update """DELETE { ?s ?p ?o } WHERE { ?s ?p ?o }""" ] .\n'
    with pytest.raises(ValueError, match="sh:update is not allowed"):
        _parse_rules(ttl)


def test_parse_rules_allows_triple_rule_and_clean_sparql():
    from coa_common.shacl.shape_source import _parse_rules

    # A safe TripleRule + a clean read-only sh:sparql constraint must load active.
    # (sh:SPARQLRule is screened per-body; sh:TripleRule + sh:sparql are unaffected.)
    ttl = _H1_HEAD + (
        "ex:S a sh:NodeShape ; sh:targetClass ex:T ; "
        "sh:rule [ a sh:TripleRule ; sh:subject sh:this ; sh:predicate ex:flagged ; sh:object true ] ; "
        'sh:sparql [ sh:select """SELECT $this WHERE { $this ex:p ?o FILTER(?o < 0) }""" ] .\n'
    )
    parsed = _parse_rules(ttl)
    assert not parsed.is_empty


def test_shape_source_load_fails_closed_on_unsafe_artifact():
    # End-to-end: a SERVICE-poisoned artifact must NOT crash the query and must
    # not run; it loads as a validator error (withheld under blocking).
    from coa_common.shacl.shape_source import S3ConstraintsTtlSource, _parse_rules

    poisoned = _H1_HEAD + (
        "ex:S a sh:NodeShape ; sh:targetClass ex:T ; "
        'sh:sparql [ sh:select """SELECT $this WHERE { SERVICE <http://evil/sparql> { $this ex:p ?o } }""" ] .\n'
    )
    src = S3ConstraintsTtlSource(lambda ns, ver: poisoned, parser=_parse_rules)
    out = src.load("ns1", "v1")
    assert out.load_error and out.graph is None  # neutralized, not executed


# --- Serve-side re-screen of a published sh:pattern: one RE2 cannot run in a
# tampered or legacy artifact is refused on load (a validator error).
def test_parse_rules_rejects_unrunnable_pattern():
    from coa_common.shacl.shape_source import _parse_rules

    ttl = _H1_HEAD + 'ex:S a sh:NodeShape ; sh:property [ sh:path ex:p ; sh:pattern "a(?=b)" ] .\n'
    with pytest.raises(ValueError, match="sh:pattern"):
        _parse_rules(ttl)


def test_parse_rules_allows_safe_pattern():
    from coa_common.shacl.shape_source import _parse_rules

    # A safe sh:pattern must not be rejected by the ReDoS re-screen. (_parse_rules is
    # the rules parser; a pattern-only shape carries no sh:rule/sh:sparql, so the
    # relevant assertion is simply that screening does not raise.)
    ttl = _H1_HEAD + (
        'ex:S a sh:NodeShape ; sh:targetClass ex:T ; sh:property [ sh:path ex:p ; sh:pattern "POL-[0-9]{6}" ] .\n'
    )
    _parse_rules(ttl)  # must not raise


def test_check_pattern_unit():
    from coa_common.shacl.safety import check_pattern

    assert check_pattern("POL-[0-9]{6}") is None
    assert check_pattern("(a+)+") is None  # linear-time under RE2
    assert check_pattern("[unclosed") is not None
    assert check_pattern("") is not None
    assert check_pattern("x" * 600) is not None


# ── A broken rules artifact must never read as "no rules" ────────────────────


@pytest.mark.parametrize(
    "reader",
    [
        lambda ns, ver: "@prefix sh: <http://www.w3.org/ns/shacl#> .\nthis is not turtle {{{",
        lambda ns, ver: (_ for _ in ()).throw(RuntimeError("S3 read failed")),
    ],
    ids=["unparseable", "read-failure"],
)
def test_broken_artifact_is_a_validator_error_not_no_shapes(reader, r2rml_ttl: str):
    v = RuntimeShaclValidator(
        S3ConstraintsTtlSource(reader),
        R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)),
    )
    out = v.validate([{"amount": 50}], ["amount"], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason is SkipReason.VALIDATOR_ERROR
    # The Tier-3 probe must not short-circuit a broken artifact as "no shapes".
    assert v.has_shapes("demo", "v1") is True


def test_merge_keeps_completed_warnings_and_flags_a_partial_error():
    ok = ValidationOutcome(
        skipped=False, warnings=[ConformanceWarning(1, f"{NS}claims_amount", "bad")], constraints_checked=1
    )
    broken = ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)
    merged = merge_outcomes([("shacl_constraints", ok), ("shacl_rules", broken)])
    assert merged.skipped is False
    assert merged.skip_reason is SkipReason.VALIDATOR_ERROR
    assert len(merged.warnings) == 1


def test_merge_with_only_benign_skips_has_no_partial_error():
    ok = ValidationOutcome(skipped=False, constraints_checked=1)
    merged = merge_outcomes([("shacl_constraints", ok), ("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES))])
    assert merged.skipped is False
    assert merged.skip_reason is None


def test_apply_blocking_fails_closed_on_a_partial_error():
    """One plugin ran, the other could not: blocking must not pass rows the
    unverified rules might have flagged."""
    orch = _orch()
    rows = [{"id": 0}, {"id": 1}, {"id": 2}]
    merged = merge_outcomes(
        [
            (
                "shacl_constraints",
                ValidationOutcome(skipped=False, warnings=[ConformanceWarning(1, f"{NS}claims_amount", "bad")]),
            ),
            ("shacl_rules", ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)),
        ]
    )
    trace = MagicMock()
    assert orch._apply_shacl_blocking(rows, merged, namespace="demo", trace=trace) == []
    detail = trace.record.call_args.kwargs["detail"]
    assert detail["rowsWithheld"] == 3 and detail["rowsReturned"] == 0
    assert "could not be verified" in detail["warning"]


def test_apply_blocking_partial_error_respects_fail_open_policy():
    orch = _orch(shacl_block_on_skip=False)
    rows = [{"id": 0}, {"id": 1}]
    merged = merge_outcomes(
        [
            (
                "shacl_constraints",
                ValidationOutcome(skipped=False, warnings=[ConformanceWarning(1, f"{NS}claims_amount", "bad")]),
            ),
            ("shacl_rules", ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)),
        ]
    )
    kept = orch._apply_shacl_blocking(rows, merged, namespace="demo", trace=MagicMock())
    assert kept == [{"id": 0}], "with fail-open policy, only the flagged row is withheld"


# ── Row and work caps leave rows unverified, whatever the other plugin did ──

_CAP_CONSTRAINTS = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:ClaimShape a sh:NodeShape ; sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_amount ; sh:datatype xsd:decimal ; sh:minInclusive 100 ] .
ind:ClaimShape2 a sh:NodeShape ; sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_amount ; sh:maxInclusive 100000 ] .
"""
_CAP_RULES = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
ind:RuleShape a sh:NodeShape ; sh:targetClass ind:Claim ;
  sh:sparql [ sh:select "SELECT $this WHERE {{ $this <{NS}claims_amount> ?v . FILTER(?v > 1000000) }}" ] .
"""
# rows 0 and 2 violate minInclusive 100
_CAP_ROWS = [{"id": 1, "amount": "50"}, {"id": 2, "amount": "150"}, {"id": 3, "amount": "20"}]


def _cap_composite(r2rml_ttl: str, rules_ttl: str, *, constraints_work: int, rules_work: int):
    from coa_common.shacl import CompositeValidator, parse_rule_shapes

    r2 = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=60, max_size=8))
    return CompositeValidator(
        [
            RuntimeShaclValidator(
                S3ConstraintsTtlSource(lambda ns, ver: _CAP_CONSTRAINTS),
                r2,
                name="shacl_constraints",
                max_validation_work=constraints_work,
            ),
            RuntimeShaclValidator(
                S3ConstraintsTtlSource(lambda ns, ver: rules_ttl, parser=parse_rule_shapes),
                r2,
                name="shacl_rules",
                advanced=True,
                max_validation_work=rules_work,
            ),
        ]
    )


@pytest.mark.parametrize(
    ("rules_ttl", "constraints_work", "rules_work", "skipped"),
    [
        ("", 4, 0, True),  # the default setup: constraints only, no rules artifact
        (_CAP_RULES, 4, 405, False),  # constraints over the cap (3 rows x 3 constraints), rules ran (3 x 135)
        (_CAP_RULES, 4, 404, True),  # both over the cap
    ],
    ids=["constraints only", "constraints capped, rules ran", "both capped"],
)
def test_a_work_cap_withholds_under_blocking(r2rml_ttl: str, rules_ttl, constraints_work, rules_work, skipped):
    out = _cap_composite(r2rml_ttl, rules_ttl, constraints_work=constraints_work, rules_work=rules_work).validate(
        _CAP_ROWS, ["id", "amount"], "demo", "v1"
    )
    assert out.skipped is skipped
    assert out.skip_reason is SkipReason.WORK_CAP
    assert out.status == ("skipped" if skipped else "partial")
    assert _orch()._apply_shacl_blocking(_CAP_ROWS, out, namespace="demo", trace=MagicMock()) == []


@pytest.mark.parametrize("reason", [SkipReason.ROW_CAP, SkipReason.WORK_CAP])
def test_merge_keeps_a_cap_over_a_benign_skip(reason):
    merged = merge_outcomes(
        [("a", ValidationOutcome.skip(reason)), ("b", ValidationOutcome.skip(SkipReason.NO_SHAPES))]
    )
    assert merged.skipped and merged.skip_reason is reason


def test_merge_keeps_a_plugin_that_ran_partly():
    partly = ValidationOutcome(skipped=False, skip_reason=SkipReason.VALIDATOR_ERROR, constraints_checked=1)
    merged = merge_outcomes(
        [("shacl_constraints", partly), ("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES))]
    )
    assert merged.status == "partial" and merged.skip_reason is SkipReason.VALIDATOR_ERROR


def test_a_timed_out_row_validation_releases_its_permit_on_the_loop_thread():
    """asyncio.Semaphore is not thread-safe, so the worker must not release it."""
    import asyncio
    import threading

    gate = threading.Event()

    class _Stuck:
        def validate(self, rows, columns, namespace, ontology_version):
            gate.wait(10)
            return ValidationOutcome(skipped=False)

    class _RecordingSemaphore(asyncio.Semaphore):
        def __init__(self, value):
            super().__init__(value)
            self.release_threads = []

        def release(self):
            self.release_threads.append(threading.current_thread().name)
            super().release()

    orch = _orch(shacl_validator=_Stuck(), shacl_timeout_s=1)
    orch._shacl_semaphore = _RecordingSemaphore(2)

    async def _run():
        out = await orch._run_shacl_validation(
            rows=[{"amount": 1}], columns=["amount"], namespace="demo", ontology_version="v1", trace=MagicMock()
        )
        held = orch._shacl_semaphore._value
        gate.set()
        while orch._shacl_semaphore._value < 2:
            await asyncio.sleep(0)
        return out, held, threading.current_thread().name

    out, held, loop_thread = asyncio.run(_run())
    assert out.skip_reason is SkipReason.VALIDATOR_TIMEOUT
    assert held == 1
    assert orch._shacl_semaphore.release_threads == [loop_thread]
