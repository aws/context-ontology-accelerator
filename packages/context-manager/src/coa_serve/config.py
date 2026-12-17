# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Service configuration loaded from environment and SSM."""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import boto3
import structlog
from botocore.exceptions import ClientError
from coa_common import resolve_region, sync_boto_config

logger = structlog.get_logger(__name__)


def _valid_lexical_retriever_strategies() -> set[str]:
    """Return the valid ``RetrieverStrategy`` values for config validation.

    The enum is loaded directly from the ``strategies.py`` file (by path) rather
    than via a normal ``import``: importing ``coa_serve.lexical.strategies`` runs
    the ``lexical`` package ``__init__``, which eagerly imports
    ``baseline_retriever`` and pulls in ``graphrag_toolkit`` at config-load time.
    On a broken install, falls back to a set holding only the documented default.
    """
    fallback: set[str] = {"chunk_based_semantic"}

    strategies_path = Path(__file__).parent / "lexical" / "strategies.py"
    if not strategies_path.exists():
        logger.warning("lexical_strategies_module_missing", path=str(strategies_path))
        return fallback

    spec = importlib.util.spec_from_file_location("_lexical_strategies_for_config", strategies_path)
    if spec is None or spec.loader is None:
        logger.warning("lexical_strategies_spec_unavailable", path=str(strategies_path))
        return fallback

    module = importlib.util.module_from_spec(spec)
    # Register before exec: the strategies module uses `from __future__ import
    # annotations`, so dataclass field-type resolution looks the module up in
    # sys.modules by name while executing. Without this, exec_module raises
    # AttributeError on the frozen StrategySpec dataclass.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        return {strategy.value for strategy in module.RetrieverStrategy}
    except Exception as e:
        logger.warning("lexical_strategies_load_failed", error=str(e), error_type=type(e).__name__)
        return fallback
    finally:
        sys.modules.pop(spec.name, None)


@dataclass(frozen=True)
class ServiceConfig:
    """Immutable runtime configuration for the serve component (endpoints, tables, model ids)."""

    guardrail_id: str
    vkg_endpoint: str
    neptune_endpoint: str
    opensearch_endpoint: str
    bedrock_model_id: str
    router_model_id: str
    bedrock_region: str
    data_sources_table: str
    metric_definitions_table: str
    memory_id: str
    session_metadata_table: str
    retrieval_guardrail_id: str = ""
    retrieval_guardrail_version: str = "DRAFT"
    # Tier-1 curated metric SQL budget. Explicitly threaded to the executor so
    # this request path never inherits the protocol's 10-second method default.
    tier1_metric_timeout_s: int = 35
    # Fragment-path matcher mode: "spacy" (deterministic), "llm" (a model proposes the intent; a
    # deterministic grounder validates it), or "cascade" (spacy first, llm only when it declines).
    # All produce the same ResolvedCall.
    tier1_matcher_mode: Literal["spacy", "llm", "cascade"] = "cascade"
    # Whether the matcher's model call carries the input guardrail. Off by default: the model only proposes an
    # intent that a deterministic grounder checks against the catalog (it never writes a query), and the
    # guardrail blocked ordinary questions that the rule-based matcher answers.
    tier1_matcher_guardrail: bool = False
    # Model the LLM matcher calls (Bedrock model / inference-profile id); a deployment passes its
    # own (TIER1_MATCHER_MODEL_ID). Sonnet 5: the most correct answers on the cohort benchmark.
    tier1_matcher_model_id: str = "us.anthropic.claude-sonnet-5"
    # Guardrail applied to the opt-in SHACL denial-explanation generation. SEPARATE
    # from the retrieval/answer guardrail on purpose: the retrieval guardrail is
    # tuned to block certain answer content and OVER-BLOCKS a legitimate denial
    # explanation (it flags claim-denial phrasing as filtered content). Empty =
    # no guardrail on the explanation (default), leaving a clean seam for a
    # purpose-tuned guardrail without coupling to the retrieval policy.
    explain_guardrail_id: str = ""
    # Document search: a hit at or above this k-NN score counts as relevant, which
    # sends a figure question to deep reasoning so its caveat is included. 0.41 was
    # chosen from a calibration run: on a mixed aviation namespace it caught every
    # question that needed a document (min top score 0.416) and sent 2% of unrelated
    # figure questions to deep reasoning (max 0.414). The negatives were out-of-domain,
    # so re-check in-domain figure questions in the benchmark comparison (design
    # Appendix E). One value for the whole deployment (deploy-config key
    # docSignalMinScore), and specific to the embedding model: calibrated for Cohere
    # Embed v4, so recalibrate from document_search_scored.top_score after changing
    # bedrockEmbedModelId.
    doc_signal_min_score: float = 0.41
    # Document standout margin: a figure question escalates to deep reasoning only
    # when the top relevant document leads the second relevant one by at least this
    # much (not merely clears doc_signal_min_score). Guards against a cluster of
    # near-equal topical matches escalating every figure question. Like
    # doc_signal_min_score it is one value for the whole deployment (deploy-config
    # key docSignalStandoutMargin) and specific to the embedding model, so
    # recalibrate from document_search_scored after changing bedrockEmbedModelId.
    doc_signal_standout_margin: float = 0.02
    # Standard-mode Tier-3 engine. "lexical-baseline" + topic_beam is the default
    # because topic_beam is the strongest single-shot strategy on the SEC-10-Q
    # benchmark (45.13% strict vs 34.36% for hand-rolled, 195 questions).
    tier3_strategy: Literal["hand-rolled", "lexical-baseline", "deep-reasoning"] = "lexical-baseline"
    lexical_retriever_strategy: str = "topic_beam"
    # Deep-reasoning Tier-3 budgets (used only when tier3_strategy == "deep-reasoning"
    # or a per-request options.mode=deep-reasoning). Range-validated at load; see
    # load_config.
    deep_reasoning_time_budget_s: int = 30
    deep_reasoning_max_steps: int = 5
    deep_reasoning_per_tool_timeout_s: int = 30
    deep_reasoning_max_fanout: int = 5
    # Wall-clock seconds reserved at session end for the final synthesis call, so
    # a late tool invocation cannot push synthesis past the time budget.
    deep_reasoning_synthesis_reserve_s: int = 8
    # Consecutive no-progress steps a sub-question loop tolerates before stopping
    # with no_new_information. Higher = more escalation attempts (switch tool,
    # reframe, switch modality) before giving up. 1 restores stop-on-first. Kept
    # low (2) so a wandering loop stops quickly instead of burning serial planner
    # round-trips for marginal gain — a longer streak rarely recovered accuracy in
    # the coa100 runs but did inflate latency.
    deep_reasoning_max_no_progress_steps: int = 2
    # Deep-reasoning early-stop signals, all off by default (prompts, model calls
    # and stop decisions then match a build without them). Read once at startup,
    # from their DEEP_REASONING_* names only (no AGENTIC_* alias).
    # Sufficiency confidence (0.0-1.0): a "that is enough" stop needs the planner's
    # reported confidence to be at least this. 0.0 disables the bar.
    deep_reasoning_sufficiency_min_confidence: float = 0.0
    # Answer-stability threshold (0.0-1.0): consecutive working answers whose
    # embedding cosine is at least this count as stable; enough stable steps in a
    # row stop the loop. 0.0 disables the signal.
    deep_reasoning_progress_similarity_threshold: float = 0.0
    # Stable steps in a row that stop the loop (1-20). Separate from
    # deep_reasoning_max_no_progress_steps, which only counts steps that retrieved
    # nothing new.
    deep_reasoning_stability_steps: int = 2
    # Record the per-reply stop signals (confidence, cosine, streak) in the trace
    # and logs even when both thresholds are 0, for offline threshold tuning.
    deep_reasoning_stop_telemetry: bool = False
    # ROUTER_ENABLED: off runs every request through the tier cascade, as before
    # routing existed, without a code change (the rollback switch). On by default.
    router_enabled: bool = True
    # Routed-serve switches. Each is read and validated here at startup; a bad value
    # logs a warning and keeps the default.
    # ROUTED_SQL_MODE: a routed SQL question asks the SQL writer first and runs the
    # deep-reasoning SQL agent only when the writer's answer is weak ("writer_first"),
    # or runs the agent straight away ("agent").
    routed_sql_mode: str = "writer_first"
    # ROUTED_SQL_AGENT_BELOW: writer confidence under which its answer counts as weak.
    routed_sql_agent_below: float = 0.6
    # TIER2_CONFIDENCE_FLOOR: Tier-2 confidence below which a result is not used
    # (the request goes on to a later tier or mode) and, in the strategy chain run for
    # it, an empty result is set aside and a result with rows is deferred. 0.0-0.3:
    # it can only be lowered, so operators can keep more Tier-2 answers but never
    # discard ones kept today.
    tier2_confidence_floor: float = 0.3
    # SPECULATIVE_DEEP_REASONING: a top-level document answer that may escalate starts
    # deep reasoning alongside it, cancelled when the standard answer is kept.
    speculative_deep_reasoning: bool = True
    # EXHAUSTIVE_SINGLE_TIER: a "list every X" document question is answered on the
    # single knowledge tier with the breadth search (on), or by deep reasoning (off).
    exhaustive_single_tier: bool = True
    # ROUTED_EXHAUSTIVE_DEEP: pass the enumeration flag to a routed deep-reasoning plan.
    routed_exhaustive_deep: bool = False
    # TIER3_EXHAUSTIVE_TOP_K: passages an enumeration reads on the standard path.
    tier3_exhaustive_top_k: int = 50
    # Where the deep-reasoning Ontology_Lookup_Tool reads the per-namespace ontology.
    # "graph" (default) queries the live published RDF graph in Neptune via the
    # serve graph client — correct for document-induced namespaces, which have no
    # standalone .ttl file. "file" reads a serialized .ttl at
    # deep_reasoning_ontology_file (dev/test convenience); it requires a non-empty,
    # readable path.
    deep_reasoning_ontology_source: Literal["graph", "file"] = "graph"
    deep_reasoning_ontology_file: str = ""
    # How the ontology constrains edge-typed graph traversal. "soft_prior"
    # (default) treats the ontology's edge types as a PREFERENCE — ontology edges
    # are ordered first, but edge types the planner proposes beyond the ontology
    # are still traversed (the induced ontology is a heavily-pruned subset of the
    # graph's predicate vocabulary, so a hard allowlist starves traversal and drops
    # the majority of real edges). "strict" restores the allowlist (ontology edges
    # only), guarded so it never strips the request down to nothing.
    deep_reasoning_ontology_edge_mode: Literal["soft_prior", "strict"] = "soft_prior"
    # SHACL runtime validation.
    #
    # shacl_validation_enabled — global kill switch. Default
    # True. Flip to False (env SHACL_VALIDATION_ENABLED=false) to disable the whole
    # feature at runtime without a redeploy; validation then early-exits with skip
    # reason ``disabled`` (~0ms). Distinct from the bucket being unset (which makes
    # the validator absent entirely).
    shacl_validation_enabled: bool = True
    # shacl_blocking — DEFAULT for the per-request blocking mode. The
    # effective mode is per-request: InvokeRequest.options["shaclBlocking"] overrides
    # this default. False = informational (rows never dropped). When True/overridden
    # True, rows carrying a violation are WITHHELD from the response.
    shacl_blocking: bool = False
    # shacl_block_on_skip — enforcement policy when blocking is IN EFFECT but
    # validation could not verify the rows: an error (validator_error /
    # validator_timeout / validator_saturated), the row or work cap (row_cap /
    # work_cap), the Deep Reasoning check switched off (dr_validation_disabled),
    # or a partial run where some rules did not run. When True (default) the
    # whole result batch is WITHHELD and a warning is surfaced on the trace, so
    # "could not verify" never becomes "allowed". Set False for availability over
    # strict enforcement (rows pass through on such a skip). Only affects
    # blocking mode; informational mode always passes rows through. Benign skips
    # (no_shapes / no_constrained_column / pruned / empty / disabled /
    # graph_validation_disabled / guardrail_blocked) always pass rows through:
    # there is nothing to block against. Env: SHACL_BLOCK_ON_SKIP; only an
    # explicit false/0/no/off turns it off.
    shacl_block_on_skip: bool = True
    # shacl_timeout_s — per-call wall-clock bound on the pyshacl invocation (review
    # #1). On timeout the query returns normally with skip reason ``validator_timeout``
    # (withheld under blocking). Default 3s keeps validation from making an answer
    # noticeably slower; a full-cap result validates inside it (see
    # _SHACL_MIN_ROWS_PER_SECOND), checked at load time by
    # _warn_if_shacl_budget_inconsistent.
    shacl_timeout_s: int = 3
    # shacl_max_validation_rows — circuit breaker. Above this row count
    # validation is skipped with reason ``row_cap`` rather than building a large
    # graph. Independent of the display/result cap.
    shacl_max_validation_rows: int = 5000
    # shacl_max_graph_triples — how many triples the Tier-3 namespace-graph check
    # fetches from Neptune (whole instances only). Its own limit, since a graph
    # instance carries several triples and the row cap would cut a 1000-instance
    # store short. Env: SHACL_MAX_GRAPH_TRIPLES (code default, no CDK setting).
    shacl_max_graph_triples: int = 20_000
    # shacl_max_validation_work cumulative-work breaker, sized to fit inside
    # shacl_timeout_s. pyshacl cost scales with rows × rules, not rows alone, and
    # a cross-field (SPARQL) rule costs far more per row than a value constraint.
    # Work = rows (or Tier-3 instances) × (value constraints + 135 × rules), in
    # units of about 0.045 ms (coa_common.shacl.runtime_validator.validation_work).
    # When >0 and the work exceeds this, validation skips with reason
    # ``work_cap`` BEFORE running pyshacl, on the row path and the Tier-3 graph
    # path; like the row cap, blocking mode withholds the rows. 0 disables the
    # breaker (the row cap still applies). Env: SHACL_MAX_VALIDATION_WORK.
    # Default 40_000, about 1.8 s: one cross-field rule over up to 296 rows, or
    # 8 value constraints over 5000 rows.
    shacl_max_validation_work: int = 40_000
    # shacl_executor_workers — size of the DEDICATED bounded thread pool for the
    # GIL-bound pyshacl/rdflib work. Bounds concurrent validations so
    # they neither starve the shared default executor nor queue unboundedly; when no
    # slot is free within shacl_timeout_s the validation is shed with reason
    # ``validator_saturated``.
    shacl_executor_workers: int = 2
    # Per-check switches below the global kill switch (shacl_validation_enabled).
    # Each gates ONE kind of validation, so an operator can turn off the one that
    # misbehaves without losing the other. Neither affects Tier-1/Tier-2 row-path
    # validation, and neither stops Deep Reasoning itself — only its validation.
    #
    # shacl_graph_validation_enabled — the namespace-GRAPH check: validates typed
    # instances fetched from Neptune against the published shapes. Runs on every
    # Tier-3 answer (standard lexical / hand-rolled AND Deep Reasoning). When False
    # it records a benign ``graph_validation_disabled`` skip and spends no Neptune
    # fetch / pyshacl budget. Env: SHACL_GRAPH_VALIDATION_ENABLED (default true;
    # CDK context shacl_graph_validation_enabled).
    shacl_graph_validation_enabled: bool = True
    # shacl_dr_validation_enabled — the Deep-Reasoning ROW check: validates the
    # rows DR's structured tools (NL→SQL / NL→SPARQL) return, the same check the
    # Tier-2 row path runs. When False the DR SHACL hook is not wired (no
    # conformanceWarnings, no row withholding) and a benign
    # ``dr_validation_disabled`` skip is recorded. Env: SHACL_DR_VALIDATION_ENABLED
    # (default true; CDK context shacl_dr_validation_enabled).
    shacl_dr_validation_enabled: bool = True


def env_with_legacy_name(name: str, default: str = "") -> str:
    """Read env var ``name``, honoring its pre-rename ``AGENTIC`` spelling.

    Both "agentic" features were rebranded to "deep reasoning", renaming two env
    families by substring:

    * Tier-3 execution mode — ``AGENTIC_*`` → ``DEEP_REASONING_*``
    * Tier-2 NL→SQL agent   — ``SERVE_AGENTIC_*`` → ``SERVE_DEEP_REASONING_*``

    Substituting ``DEEP_REASONING`` → ``AGENTIC`` covers both, since the ``SERVE_``
    prefix is untouched. A deployment that still sets an old name keeps working (with
    a warning) rather than silently reverting to the default — a silent revert would
    quietly change budgets and timeouts a tuned deployment depends on. Shared with
    :mod:`coa_serve.agents.sql_agent` so the deprecation policy lives in one place.
    Remove this fallback once no deployment sets the old names.
    """
    raw = os.environ.get(name, "")
    if raw:
        return raw
    legacy = name.replace("DEEP_REASONING", "AGENTIC", 1)
    if legacy != name:
        raw = os.environ.get(legacy, "")
        if raw:
            logger.warning("deprecated_env_var", deprecated=legacy, use=name)
            return raw
    return default


def _read_env(name: str, *, legacy_alias: bool) -> str:
    """Read env var ``name``; with ``legacy_alias`` also its pre-rename ``AGENTIC`` spelling.

    Settings added after the rename pass ``legacy_alias=False``: no deployment
    ever set an ``AGENTIC_*`` name for them, so there is nothing to keep working.
    """
    return env_with_legacy_name(name) if legacy_alias else os.environ.get(name, "")


def _parse_int_in_range(name: str, default: int, low: int, high: int, *, legacy_alias: bool = True) -> int:
    """Parse an int env var, falling back to ``default`` when absent/invalid/out-of-range.

    A malformed or out-of-range value logs a warning and returns ``default`` rather
    than raising, so a bad env var can never crash service startup.
    """
    raw = _read_env(name, legacy_alias=legacy_alias)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("invalid_int_config", name=name, value=raw, fallback=default)
        return default
    if not (low <= value <= high):
        logger.warning("int_config_out_of_range", name=name, value=value, low=low, high=high, fallback=default)
        return default
    return value


def _parse_float_in_range(name: str, default: float, low: float, high: float, *, legacy_alias: bool = True) -> float:
    """Parse a float env var, falling back to ``default`` when absent/invalid/out-of-range.

    A malformed or out-of-range value logs a warning and returns ``default`` rather
    than raising, so a bad env var can never crash service startup.
    """
    raw = _read_env(name, legacy_alias=legacy_alias)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("invalid_float_config", name=name, value=raw, fallback=default)
        return default
    if not (low <= value <= high):
        logger.warning("float_config_out_of_range", name=name, value=value, low=low, high=high, fallback=default)
        return default
    return value


_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


def _parse_bool(name: str, default: bool, *, legacy_alias: bool = True) -> bool:
    """Parse a boolean env var (``true/1/yes/on`` or ``false/0/no/off``, any case).

    Absent or empty gives ``default``. Any other value logs a warning and gives
    ``default`` rather than raising, so a bad env var can never crash startup.
    """
    raw = _read_env(name, legacy_alias=legacy_alias).strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    logger.warning("invalid_bool_config", name=name, value=raw, fallback=default)
    return default


# Heuristic pyshacl throughput on this class of graph: a full-cap validation needs
# roughly this many rows/second to finish inside the wall-clock budget. Below this
# the row cap and the timeout are mutually inconsistent — a near-cap result set
# would reliably time out, so validation silently degrades (rows never flagged /
# blocking silently stops blocking). A 5,000-row result against three property
# constraints validates in about 1 s on a current x86 host (about 5,000 rows/s);
# 2,000 leaves room for a slower host. The warning is advisory, not a hard failure.
_SHACL_MIN_ROWS_PER_SECOND = 2000


def _warn_if_shacl_budget_inconsistent(timeout_s: int, max_rows: int) -> None:
    """Warn at load time when the SHACL timeout cannot cover the row cap.

    ``shacl_timeout_s`` and ``shacl_max_validation_rows`` are independent knobs; if
    the timeout is too small to validate a graph near the cap, a large-but-allowed
    result set validates partially then times out — the feature silently stops
    flagging. This logs the inconsistency so an operator tuning one knob sees the
    other needs adjusting, rather than discovering it as silent under-validation.
    """
    if timeout_s <= 0 or max_rows <= 0:
        return
    coverable = timeout_s * _SHACL_MIN_ROWS_PER_SECOND
    if max_rows > coverable:
        logger.warning(
            "shacl_budget_inconsistent",
            shacl_timeout_s=timeout_s,
            shacl_max_validation_rows=max_rows,
            est_coverable_rows=coverable,
            hint="raise SHACL_TIMEOUT_S or lower SHACL_MAX_VALIDATION_ROWS so a "
            "near-cap result validates within the timeout instead of silently timing out",
        )


def _parse_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    """Parse an env var that must be one of ``choices`` (any case).

    Absent or empty gives ``default``. Any other value logs a warning and gives
    ``default`` rather than raising, so a bad env var can never crash startup.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in choices:
        return raw
    logger.warning("invalid_choice_config", name=name, value=raw, choices=list(choices), fallback=default)
    return default


_GUARDRAILS_DISABLED_ENV = "SERVE_GUARDRAILS_DISABLED"


def _guardrails_disabled() -> bool:
    """Whether this deployment has opted out of both serve-side Bedrock guardrails.

    Exists for benchmarking: the primary guardrail anonymizes PII on INPUT
    (NAME/EMAIL/PHONE → ``{NAME}``), and in a text-to-SQL question the literals ARE
    the query, so a generated ``WHERE`` clause can match no row.

    Deployment-scoped on purpose, and deliberately NOT a request option: the primary
    guardrail is the prompt-attack boundary, and a per-request bypass would let any
    caller drop it. Turning it off is a decision for whoever owns the account, taken
    at deploy time (``-c serve_guardrails_disabled=true``) where it is reviewable.

    Setting the SSM parameter ``<prefix>/bedrock/guardrail-id`` to ``none`` has a
    similar effect, but it is not the same thing: that parameter is also read by the
    ingestion and ontology tasks, and ``cdk deploy`` of the guardrail stack writes
    the real id back over it. This flag is serve-only and survives a deploy.
    """
    return os.environ.get(_GUARDRAILS_DISABLED_ENV, "").strip().lower() in _TRUE_VALUES


GRAPH_TIER1_ENV = "SERVE_GRAPH_TIER1"


def graph_tier1_enabled() -> bool:
    """Whether graph Tier 1 runs ahead of the SQL Tier-1 steps on graph namespaces.

    Ships dark: off unless ``SERVE_GRAPH_TIER1`` is ``1``/``true``/``on``/``yes``. With it off no graph
    route is built and the tiers are called exactly as before. Turning it off again is the no-deploy kill
    switch (an environment change).
    """
    return os.environ.get(GRAPH_TIER1_ENV, "").strip().lower() in ("1", "true", "on", "yes")


def _tier1_matcher_mode() -> Literal["spacy", "llm", "cascade"]:
    """TIER1_MATCHER_MODE; an unknown value falls back to the default ``cascade`` rather than disabling Tier 1."""
    mode = os.environ.get("TIER1_MATCHER_MODE", "cascade")
    if mode in ("spacy", "llm", "cascade"):
        return mode  # type: ignore[return-value]  # narrowed by the membership test
    logger.warning("invalid_tier1_matcher_mode", value=mode, fallback="cascade")
    return "cascade"


def load_config() -> ServiceConfig:
    """Load config from env vars and SSM. Called once at startup."""
    environment = os.environ.get("ENVIRONMENT", "local")
    ssm_prefix = os.environ.get("SSM_PREFIX", "/coa")
    guardrail_id = _get_ssm_parameter(f"{ssm_prefix}/bedrock/guardrail-id")
    if guardrail_id == "none":
        guardrail_id = ""
    retrieval_guardrail_id = _get_ssm_parameter(f"{ssm_prefix}/bedrock/retrieval-guardrail-id")
    retrieval_guardrail_version = _get_ssm_parameter(f"{ssm_prefix}/bedrock/retrieval-guardrail-version") or "DRAFT"
    guardrails_disabled = _guardrails_disabled()
    if guardrails_disabled:
        # ERROR, not warning: a stack serving unguarded traffic must not be
        # something you have to go looking for, and this is the one line that says
        # so. Both ids are cleared rather than one, so there is a single answer to
        # "was the guardrail on?" for any given request.
        logger.error(
            "guardrails_disabled_by_configuration",
            reason=f"{_GUARDRAILS_DISABLED_ENV} is set",
            guardrail_id_ignored=bool(guardrail_id),
            retrieval_guardrail_id_ignored=bool(retrieval_guardrail_id),
            environment=environment,
        )
        guardrail_id = ""
        retrieval_guardrail_id = ""
    tier1_metric_timeout_s = _parse_int_in_range("TIER1_METRIC_TIMEOUT_S", 35, 1, 300)
    # Dedicated, opt-in guardrail for the denial-explanation call. Not defaulted to
    # the retrieval guardrail (which over-blocks denial phrasing). Empty unless an
    # operator provisions a purpose-tuned guardrail at this param.
    explain_guardrail_id = _get_ssm_parameter(f"{ssm_prefix}/bedrock/explain-guardrail-id", required=False)
    if explain_guardrail_id == "none":
        explain_guardrail_id = ""
    doc_signal_min_score = _parse_float_in_range("DOC_SIGNAL_MIN_SCORE", 0.41, 0.0, 1.0)
    doc_signal_standout_margin = _parse_float_in_range("DOC_SIGNAL_STANDOUT_MARGIN", 0.02, 0.0, 1.0)
    logger.info(
        "config_loaded",
        guardrail_configured=bool(guardrail_id),
        retrieval_guardrail_configured=bool(retrieval_guardrail_id),
        guardrails_disabled=guardrails_disabled,
        tier1_metric_timeout_s=tier1_metric_timeout_s,
        doc_signal_min_score=doc_signal_min_score,
        doc_signal_standout_margin=doc_signal_standout_margin,
        environment=environment,
    )

    tier1_matcher_guardrail = os.environ.get("TIER1_MATCHER_GUARDRAIL", "off").strip().lower() in ("on", "true", "1")
    tier1_matcher_mode = _tier1_matcher_mode()

    tier3_strategy = os.environ.get("TIER3_STRATEGY", "lexical-baseline")
    if tier3_strategy == "agentic":
        # Pre-rename spelling of "deep-reasoning". Accepted so an existing deployment
        # that opted into the loop deployment-wide does not silently fall back to the
        # single-shot default on upgrade.
        logger.warning("deprecated_tier3_strategy", deprecated="agentic", use="deep-reasoning")
        tier3_strategy = "deep-reasoning"
    if tier3_strategy not in ("hand-rolled", "lexical-baseline", "deep-reasoning"):
        logger.warning("invalid_tier3_strategy", value=tier3_strategy, fallback="lexical-baseline")
        tier3_strategy = "lexical-baseline"

    # Deep-reasoning Tier-3 budgets: validate-or-fallback within the documented ranges.
    deep_reasoning_time_budget_s = _parse_int_in_range("DEEP_REASONING_TIME_BUDGET_S", 30, 1, 300)
    deep_reasoning_max_steps = _parse_int_in_range("DEEP_REASONING_MAX_STEPS", 5, 1, 50)
    deep_reasoning_per_tool_timeout_s = _parse_int_in_range("DEEP_REASONING_PER_TOOL_TIMEOUT_S", 30, 1, 120)
    deep_reasoning_max_fanout = _parse_int_in_range("DEEP_REASONING_MAX_FANOUT", 5, 1, 20)
    deep_reasoning_synthesis_reserve_s = _parse_int_in_range("DEEP_REASONING_SYNTHESIS_RESERVE_S", 8, 0, 120)
    deep_reasoning_max_no_progress_steps = _parse_int_in_range("DEEP_REASONING_MAX_NO_PROGRESS_STEPS", 2, 1, 20)
    deep_reasoning_sufficiency_min_confidence = _parse_float_in_range(
        "DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE", 0.0, 0.0, 1.0, legacy_alias=False
    )
    deep_reasoning_progress_similarity_threshold = _parse_float_in_range(
        "DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD", 0.0, 0.0, 1.0, legacy_alias=False
    )
    deep_reasoning_stability_steps = _parse_int_in_range("DEEP_REASONING_STABILITY_STEPS", 2, 1, 20, legacy_alias=False)
    deep_reasoning_stop_telemetry = _parse_bool("DEEP_REASONING_STOP_TELEMETRY", False, legacy_alias=False)
    router_enabled = _parse_bool("ROUTER_ENABLED", True, legacy_alias=False)
    routed_sql_mode = _parse_choice("ROUTED_SQL_MODE", "writer_first", ("writer_first", "agent"))
    routed_sql_agent_below = _parse_float_in_range("ROUTED_SQL_AGENT_BELOW", 0.6, 0.0, 1.0, legacy_alias=False)
    tier2_confidence_floor = _parse_float_in_range("TIER2_CONFIDENCE_FLOOR", 0.3, 0.0, 0.3, legacy_alias=False)
    logger.info("tier2_confidence_floor_configured", value=tier2_confidence_floor)
    speculative_deep_reasoning = _parse_bool("SPECULATIVE_DEEP_REASONING", True, legacy_alias=False)
    exhaustive_single_tier = _parse_bool("EXHAUSTIVE_SINGLE_TIER", True, legacy_alias=False)
    routed_exhaustive_deep = _parse_bool("ROUTED_EXHAUSTIVE_DEEP", False, legacy_alias=False)
    tier3_exhaustive_top_k = _parse_int_in_range("TIER3_EXHAUSTIVE_TOP_K", 50, 1, 200, legacy_alias=False)
    deep_reasoning_ontology_source = env_with_legacy_name("DEEP_REASONING_ONTOLOGY_SOURCE", "graph")
    if deep_reasoning_ontology_source not in ("graph", "file"):
        logger.warning(
            "invalid_deep_reasoning_ontology_source",
            value=deep_reasoning_ontology_source,
            fallback="graph",
        )
        deep_reasoning_ontology_source = "graph"
    deep_reasoning_ontology_file = env_with_legacy_name("DEEP_REASONING_ONTOLOGY_FILE", "")
    # A "file" source with no readable path is a misconfiguration (an empty path
    # makes rdflib parse the CWD → IsADirectoryError at invoke time). Fall back to
    # the graph source rather than ship a source that fails every lookup.
    if deep_reasoning_ontology_source == "file" and (
        not deep_reasoning_ontology_file or not Path(deep_reasoning_ontology_file).is_file()
    ):
        logger.warning(
            "deep_reasoning_ontology_file_invalid_falling_back_to_graph",
            path=deep_reasoning_ontology_file or "(unset)",
        )
        deep_reasoning_ontology_source = "graph"
    deep_reasoning_ontology_edge_mode = env_with_legacy_name("DEEP_REASONING_ONTOLOGY_EDGE_MODE", "soft_prior")
    if deep_reasoning_ontology_edge_mode not in ("soft_prior", "strict"):
        logger.warning(
            "invalid_deep_reasoning_ontology_edge_mode",
            value=deep_reasoning_ontology_edge_mode,
            fallback="soft_prior",
        )
        deep_reasoning_ontology_edge_mode = "soft_prior"

    # The FALLBACK is deliberately chunk_based_semantic, not topic_beam: the guard
    # fires when the value is absent from the registry's valid set, and that set
    # collapses to {"chunk_based_semantic"} when the registry itself cannot be
    # loaded (see _valid_lexical_retriever_strategies). Falling back to topic_beam
    # would "recover" to the value just rejected. chunk_based_semantic is the
    # registry's own DEFAULT_STRATEGY and its broken-install sentinel, so it is the
    # one value guaranteed to be resolvable.
    lexical_retriever_strategy = os.environ.get("LEXICAL_RETRIEVER_STRATEGY", "topic_beam")
    if lexical_retriever_strategy not in _valid_lexical_retriever_strategies():
        logger.warning(
            "invalid_lexical_retriever_strategy",
            value=lexical_retriever_strategy,
            fallback="chunk_based_semantic",
        )
        lexical_retriever_strategy = "chunk_based_semantic"

    # SHACL runtime validation tuning.
    shacl_validation_enabled = os.environ.get("SHACL_VALIDATION_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    shacl_timeout_s = _parse_int_in_range("SHACL_TIMEOUT_S", 3, 1, 60)
    shacl_max_validation_rows = _parse_int_in_range("SHACL_MAX_VALIDATION_ROWS", 5000, 1, 1_000_000)
    shacl_max_graph_triples = _parse_int_in_range("SHACL_MAX_GRAPH_TRIPLES", 20_000, 1, 1_000_000)
    # Work breaker: min 0 (0 disables), generous max. Default 2.5M.
    shacl_max_validation_work = _parse_int_in_range("SHACL_MAX_VALIDATION_WORK", 40_000, 0, 1_000_000_000)
    shacl_executor_workers = _parse_int_in_range("SHACL_EXECUTOR_WORKERS", 2, 1, 32)
    # Per-check switches: same default-on, flip-to-false parsing as
    # SHACL_VALIDATION_ENABLED.
    shacl_graph_validation_enabled = os.environ.get("SHACL_GRAPH_VALIDATION_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    shacl_dr_validation_enabled = os.environ.get("SHACL_DR_VALIDATION_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    _warn_if_shacl_budget_inconsistent(shacl_timeout_s, shacl_max_validation_rows)

    return ServiceConfig(
        guardrail_id=guardrail_id,
        retrieval_guardrail_id=retrieval_guardrail_id,
        explain_guardrail_id=explain_guardrail_id,
        retrieval_guardrail_version=retrieval_guardrail_version,
        vkg_endpoint=os.environ.get("VKG_ENDPOINT", "http://vkg.local:8080"),
        neptune_endpoint=os.environ.get("NEPTUNE_ENDPOINT", ""),
        opensearch_endpoint=os.environ.get("OPENSEARCH_ENDPOINT", ""),
        bedrock_model_id=os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-5"),
        # The router's intent classifier uses a fast model; defaults to Haiku 5.5, with
        # Haiku 4.5 set for regions without 5.5.
        router_model_id=os.environ.get("ROUTER_MODEL_ID", "us.anthropic.claude-haiku-5-5"),
        bedrock_region=os.environ.get("BEDROCK_REGION", resolve_region()),
        data_sources_table=os.environ.get("DATA_SOURCES_TABLE", ""),
        metric_definitions_table=os.environ.get("METRIC_DEFINITIONS_TABLE", ""),
        memory_id=os.environ.get("MEMORY_ID", ""),
        session_metadata_table=os.environ.get("SESSION_METADATA_TABLE", ""),
        tier1_metric_timeout_s=tier1_metric_timeout_s,
        tier1_matcher_mode=tier1_matcher_mode,
        tier1_matcher_guardrail=tier1_matcher_guardrail,
        # Unset, the matcher follows the query model, which the deployment sets to a profile its region can invoke.
        tier1_matcher_model_id=os.environ.get("TIER1_MATCHER_MODEL_ID", "").strip()
        or os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-5"),
        doc_signal_min_score=doc_signal_min_score,
        doc_signal_standout_margin=doc_signal_standout_margin,
        tier3_strategy=tier3_strategy,
        lexical_retriever_strategy=lexical_retriever_strategy,
        deep_reasoning_time_budget_s=deep_reasoning_time_budget_s,
        deep_reasoning_max_steps=deep_reasoning_max_steps,
        deep_reasoning_per_tool_timeout_s=deep_reasoning_per_tool_timeout_s,
        deep_reasoning_max_fanout=deep_reasoning_max_fanout,
        deep_reasoning_synthesis_reserve_s=deep_reasoning_synthesis_reserve_s,
        deep_reasoning_max_no_progress_steps=deep_reasoning_max_no_progress_steps,
        deep_reasoning_sufficiency_min_confidence=deep_reasoning_sufficiency_min_confidence,
        deep_reasoning_progress_similarity_threshold=deep_reasoning_progress_similarity_threshold,
        deep_reasoning_stability_steps=deep_reasoning_stability_steps,
        deep_reasoning_stop_telemetry=deep_reasoning_stop_telemetry,
        router_enabled=router_enabled,
        routed_sql_mode=routed_sql_mode,
        routed_sql_agent_below=routed_sql_agent_below,
        tier2_confidence_floor=tier2_confidence_floor,
        speculative_deep_reasoning=speculative_deep_reasoning,
        exhaustive_single_tier=exhaustive_single_tier,
        routed_exhaustive_deep=routed_exhaustive_deep,
        tier3_exhaustive_top_k=tier3_exhaustive_top_k,
        deep_reasoning_ontology_source=deep_reasoning_ontology_source,
        deep_reasoning_ontology_file=deep_reasoning_ontology_file,
        deep_reasoning_ontology_edge_mode=deep_reasoning_ontology_edge_mode,
        shacl_blocking=os.environ.get("SHACL_BLOCKING", "false").strip().lower() in ("1", "true", "yes"),
        # fail closed: only an explicit "off" value turns the policy off
        shacl_block_on_skip=os.environ.get("SHACL_BLOCK_ON_SKIP", "true").strip().lower()
        not in ("0", "false", "no", "off"),
        shacl_validation_enabled=shacl_validation_enabled,
        shacl_timeout_s=shacl_timeout_s,
        shacl_max_validation_rows=shacl_max_validation_rows,
        shacl_max_graph_triples=shacl_max_graph_triples,
        shacl_max_validation_work=shacl_max_validation_work,
        shacl_executor_workers=shacl_executor_workers,
        shacl_graph_validation_enabled=shacl_graph_validation_enabled,
        shacl_dr_validation_enabled=shacl_dr_validation_enabled,
    )


class ConfigurationError(Exception):
    """Raised when required configuration cannot be loaded."""


def _get_ssm_parameter(name: str, *, required: bool = False) -> str:
    """Fetch a parameter from SSM Parameter Store.

    Args:
        name: The SSM parameter path.
        required: If True, raises ConfigurationError on failure instead of
                  returning a placeholder. Set to True in non-local environments.
    """
    try:
        region = resolve_region()
        ssm = boto3.client("ssm", region_name=region, config=sync_boto_config())
        return ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except ClientError as e:
        error_code = e.response["Error"]["Code"]
        if error_code == "ParameterNotFound":
            if required:
                raise ConfigurationError(f"Required SSM parameter not found: {name}") from e
            logger.warning("ssm_parameter_not_found", name=name)
            return ""
        if required:
            raise ConfigurationError(f"Failed to load SSM parameter {name}: {error_code}") from e
        logger.error("ssm_parameter_error", name=name, error_code=error_code)
        return ""
    except Exception as e:
        if required:
            raise ConfigurationError(f"Failed to load SSM parameter {name}: {e}") from e
        logger.error("ssm_parameter_unexpected_error", name=name, error=str(e))
        return ""


def _read_ssm_parameter_strict(name: str, *, required: bool = False) -> str:
    """Fetch an SSM parameter, raising on any error except a missing parameter.

    Unlike :func:`_get_ssm_parameter` (which swallows every failure to ``""``),
    this maps only ``ParameterNotFound`` to ``""`` (the parameter is legitimately
    unset) and re-raises everything else — throttling, IAM/permission, network.

    The distinction matters for the live guardrail provider: it must be able to
    tell "the operator unset this" (adopt ``""`` → guardrail off) apart from "the
    read failed" (retain last-known-good, never silently flip the guardrail off).
    The SDK's own transient-retry (``sync_boto_config`` ``max_attempts``) still
    runs first, so only errors that survive retry propagate here.

    The ``required`` keyword is accepted for the guardrail provider's call
    signature; it does not change behavior — a missing parameter always maps to
    ``""`` here.
    """
    region = resolve_region()
    ssm = boto3.client("ssm", region_name=region, config=sync_boto_config())
    try:
        return ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "ParameterNotFound":
            logger.warning("ssm_parameter_not_found", name=name)
            return ""
        raise
