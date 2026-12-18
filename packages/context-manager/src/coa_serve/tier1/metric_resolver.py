# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1 Metric Resolver — in-memory metric definition cache.

Builds in-memory indexes (by_id, by_name, by_synonym) for exact
name/synonym matching during query routing, with a fuzzy near-miss
fallback (typos/plurals; confidence < 1.0) when exact matching misses.

Loads metric definitions from Neptune at startup. Freshness comes from
per-namespace reads: a namespace whose cache is older than LOOKUP_TTL_S is read
again on its next question, and a miss reads it unless it was read within the
TTL. The full refresh (REFRESH_INTERVAL_S) re-reads every namespace and
replaces its cached metrics, except a namespace whose newer read has already landed.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import math
import os
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import sqlglot
import structlog
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, governed_envelope_graph
from coa_common.constants import URN_PREFIX as _URN_PREFIX
from coa_common.governed_model.metrics import FragmentMeasure, decode_metric
from coa_common.governed_model.store import EnvelopeStore
from coa_common.sql_safety import select_tier1_sql_expression

from coa_serve.query_utils import get_graph_uri_template, is_unspaced_script_letter, iter_word_tokens
from coa_serve.tier1._legacy_placeholders import PLACEHOLDER_RE, live_placeholder_matches, replace_placeholder_matches
from coa_serve.tier1.metric_types import QUERY_LANGUAGE_SPARQL, QUERY_LANGUAGE_SQL
from coa_serve.tier1.metric_types import (
    DeclinedMetricContext as DeclinedMetricContext,
)
from coa_serve.tier1.metric_types import (
    MetricDefinition as MetricDefinition,
)
from coa_serve.tier1.metric_types import (
    MetricMatch as MetricMatch,
)
from coa_serve.tier1.metric_types import (
    MetricSeedItem as MetricSeedItem,
)
from coa_serve.tier1.metric_types import (
    fragment_from_json as fragment_from_json,
)
from coa_serve.tier1.stopwords import RESIDUAL_STOP_WORDS, SAFE_PARTICLE_RUNS

from ..timeouts import METRIC_INLINE_READ_TIMEOUT_S

if TYPE_CHECKING:
    from collections.abc import Mapping

    from coa_serve.clients.neptune import NeptuneGraphClient


logger = structlog.get_logger(__name__)

# Which definitions a caller may read (V1): a match leaves out every other one, as if it did not exist.
Permitted = Callable[[MetricDefinition], bool]


def _permitted_patterns(entries: list[tuple[Any, MetricDefinition]], permitted: Permitted | None) -> list:
    """The (pattern, definition) entries whose definition ``permitted`` accepts (all of them without one)."""
    return entries if permitted is None else [(p, d) for p, d in entries if permitted(d)]


def _permitted_definitions(definitions: list[MetricDefinition], permitted: Permitted | None) -> list[MetricDefinition]:
    """The definitions ``permitted`` accepts (all of them without one)."""
    return definitions if permitted is None else [d for d in definitions if permitted(d)]


@dataclass
class _IndexSnapshot:
    """Immutable snapshot of all in-memory indexes for atomic swap."""

    by_id: dict[str, MetricDefinition]
    by_name: dict[str, list[MetricDefinition]]
    by_synonym: dict[str, list[MetricDefinition]]
    by_namespace: dict[str, list[MetricDefinition]]
    name_patterns: dict[str, list[tuple[re.Pattern, MetricDefinition]]] = field(default_factory=dict)
    synonym_patterns: dict[str, list[tuple[re.Pattern, MetricDefinition]]] = field(default_factory=dict)


_LOOKUP_TTL_ENV = "SERVE_TIER1_LOOKUP_TTL_S"
# Five minutes keeps the per-instance cost of namespace reads low. A namespace read
# names its one metric graph; only full refreshes, and namespace reads under a
# graph-URI template with text after `{namespace}`, filter graphs by IRI prefix,
# which Neptune evaluates across the whole store.
_DEFAULT_LOOKUP_TTL_S = 300.0
_LOOKUP_TTL_RANGE_S = (1.0, 3600.0)
# A request waits at most this long for a namespace read; a slower read finishes in
# the background and the request is answered from the cache.
_INLINE_READ_TIMEOUT_S = METRIC_INLINE_READ_TIMEOUT_S


def _ignored_setting(name: str, raw: str, default: float) -> float:
    logger.warning("tier1_setting_ignored", name=name, value=raw, default=default)
    return default


def _env_number_in_range(name: str, default: float, low: float, high: float) -> float:
    """The env var as a number in [low, high]; unset gives ``default``, anything else logs and gives it."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return _ignored_setting(name, raw, default)
    if not (math.isfinite(value) and low <= value <= high):
        return _ignored_setting(name, raw, default)
    return value


def lookup_ttl_s() -> float:
    """``SERVE_TIER1_LOOKUP_TTL_S`` when it is a number of seconds in [1, 3600], else 300."""
    return _env_number_in_range(_LOOKUP_TTL_ENV, _DEFAULT_LOOKUP_TTL_S, *_LOOKUP_TTL_RANGE_S)


_MAX_CONCURRENT_READS_ENV = "SERVE_TIER1_MAX_CONCURRENT_READS"


def max_concurrent_reads() -> int:
    """``SERVE_TIER1_MAX_CONCURRENT_READS`` (a whole number 1-16): namespace reads in flight at once, else 2."""
    value = _env_number_in_range(_MAX_CONCURRENT_READS_ENV, 2, 1, 16)
    if not value.is_integer():
        return int(_ignored_setting(_MAX_CONCURRENT_READS_ENV, str(value), 2))
    return int(value)


LOOKUP_TTL_S = lookup_ttl_s()
"""Longest a warm instance serves a namespace's metrics without re-reading Neptune.

Bounds how long a created, updated or deleted metric takes to reach an instance
that already cached the namespace (documented in ``metrics.md``).
"""

DEFAULT_REFRESH_INTERVAL_S = 3600
"""Seconds between Neptune metric refresh polls.

One hour, not seconds: freshness comes from per-namespace reads scoped to the
namespace's metric graph (see ``LOOKUP_TTL_S`` and ``_lazy_namespace_lookup``), so
the store-wide periodic refresh mostly matters for namespaces nobody asks about. It
still replaces every namespace's cached metrics, except a namespace whose newer read
has already landed (``_keep_newer_namespace_reads``). Polling every 30s across every
serve worker was the dominant source of Neptune ``MemoryLimitExceededException`` load
under concurrency."""

_REFRESH_INTERVAL_ENV = "SERVE_TIER1_REFRESH_INTERVAL_S"
_REFRESH_INTERVAL_RANGE_S = (60, 86400)


def refresh_interval_s(environ: Mapping[str, str] = os.environ) -> int:
    """``SERVE_TIER1_REFRESH_INTERVAL_S`` when it is whole seconds in [60, 86400], else the default.

    A deployment that wants new metrics routable sooner than the hourly backstop sets it (coa-dev: 60, one worker).
    A malformed or out-of-range value keeps the default rather than polling Neptune in a tight loop.
    """
    raw = environ.get(_REFRESH_INTERVAL_ENV)
    if raw is None:
        return DEFAULT_REFRESH_INTERVAL_S
    low, high = _REFRESH_INTERVAL_RANGE_S
    value = raw.strip()
    if value.isascii() and value.isdigit() and low <= int(value) <= high:
        return int(value)
    logger.warning("metric_resolver_refresh_interval_ignored", value=raw, default=DEFAULT_REFRESH_INTERVAL_S)
    return DEFAULT_REFRESH_INTERVAL_S


REFRESH_INTERVAL_S = refresh_interval_s()
"""Seconds between Neptune metric refresh polls, read once at import."""


_METRIC_QUERY_MAX_RESULTS = 5000
"""Max metrics fetched per Neptune refresh (MVP volume assumption)."""

# Preserve the existing ASCII grammar import used by callers and its regression tests.
_PLACEHOLDER_RE = PLACEHOLDER_RE


def _fold(text: str) -> str:
    """NFKC-normalize and lowercase ``text`` for metric-index matching.

    Japanese input routinely mixes full- and half-width forms (``ＫＰＩ``,
    ``ｋＷｈ``, full-width digits); NFKC folds these onto the code points the
    stored names use. Unlike ``normalize_label_match_text`` — which must stay
    NFKC-free because it is compared against RDF labels persisted verbatim —
    both sides here (the in-memory index at build time, the query at match
    time) pass through this same function, so compatibility normalization is
    symmetric and cannot un-match a stored spelling.

    ``lower()`` (not ``casefold()``) deliberately, to stay consistent with the
    dimension path's lower/casefold invariant (see ``substitute_dimensions``).
    """
    return unicodedata.normalize("NFKC", text).lower()


def _name_pattern(name: str) -> re.Pattern:
    """Compile the existing metric alias boundary pattern."""
    escaped = re.escape(name).replace("_", r"[\s_]")
    # Unspaced-script neighbours remain valid boundaries for Latin-edged aliases.
    left = "" if is_unspaced_script_letter(name[:1]) else r"(?<![a-z0-9_])"
    right = "" if is_unspaced_script_letter(name[-1:]) else r"(?![a-z0-9_])"
    return re.compile(rf"{left}{escaped}{right}")


def _matching_spans(
    pattern: re.Pattern, defn: MetricDefinition, query_lower: str, ns_lower: str
) -> list[tuple[int, int]]:
    """Find alias spans only in the requested or namespace-agnostic metric."""
    if defn.namespace and defn.namespace.lower() != ns_lower:
        return []
    return [match.span() for match in pattern.finditer(query_lower)]


def _sparql_expression(dialects: Any) -> str:
    """A SPARQL metric's query: its one stored entry's text (the write path keeps exactly one), or ``""``."""
    if not isinstance(dialects, list) or not dialects or not isinstance(dialects[0], dict):
        return ""
    return str(dialects[0].get("expression") or "")


def _nonempty_metric_targets(defn: MetricDefinition) -> tuple[str, ...]:
    """Keep the existing name/synonym order while skipping empty targets."""
    return tuple(target for target in (defn.name, *defn.synonyms) if target)


def declared_dimensions(sql_template: str, declared: list[str] | None = None) -> list[str]:
    """Return a metric's declared dimensions, derived from its template placeholders.

    ``substitute_dimensions`` only binds a placeholder whose name is in the
    metric's declared ``dimensions`` — but nothing in the product populates that
    list: the CreateMetric/UpdateMetric contract has no dimensions field, the
    Neptune publisher writes none, and ``_bindings_to_seed`` never reads any. So
    every API-authored parameterized template (``WHERE region = {region}``)
    resolved with ``allowed == []`` and failed closed on BOTH branches — with no
    value ("requires dimensions with no values") and with one ("not a declared
    dimension") — making parameterized Tier-1 metrics unreachable, while the
    orchestrator fell through to Tier-2/3 and answered the caller's filtered
    question with the UNFILTERED figure.

    The placeholders ARE the declaration: a metric author who writes ``{region}``
    in the template has declared a ``region`` dimension. Derive the list from the
    template (first-appearance order, case-insensitive dedup consistent with the
    lower() lookup in ``substitute_dimensions``) and union it with anything a
    seed explicitly declared, so an explicit declaration is never dropped and a
    template placeholder is never undeclared.
    """
    out: list[str] = []
    seen: set[str] = set()
    from_template = [(m.group(1) or m.group(2)) for m in live_placeholder_matches(sql_template or "")]
    for dim in list(declared or []) + from_template:
        key = dim.lower()
        if key not in seen:
            seen.add(key)
            out.append(dim)
    return out


def _admit_metric_definition(item: MetricSeedItem) -> MetricDefinition | None:
    """Reject one lexically incompatible template without aborting catalog publication."""
    metric_id = item.get("metric_id", "")
    name = item.get("name", "")
    if not metric_id or not name:
        return None

    sql_template = item.get("sql_template", "")
    try:
        dimensions = declared_dimensions(sql_template, item.get("dimensions", []))
    except ValueError as error:
        logger.warning(
            "metric_template_rejected",
            metric_id=metric_id,
            namespace=item.get("namespace", ""),
            reason="sql_lexical_failure",
            error=str(error),
        )
        return None

    return MetricDefinition(
        metric_id=metric_id,
        name=name,
        display_name=item.get("display_name", ""),
        description=item.get("description", ""),
        sql_template=sql_template,
        dimensions=dimensions,
        synonyms=item.get("synonyms", []),
        namespace=item.get("namespace", ""),
        data_source_id=item.get("data_source_id", ""),
        columns=item.get("columns", []),
        source_table=item.get("source_table", ""),
        fragment=item.get("fragment"),
        member_space=item.get("member_space"),
        query_language=item.get("query_language", QUERY_LANGUAGE_SQL),
        sparql_query=item.get("sparql_query", ""),
    )


# ── Residual-qualifier detection ─────────────────────────────────────────────
#
# A Tier-1 match is a whole-question substring search: a metric whose synonym is
# a common noun ("revenue") matches ANY question containing that word, and the
# metric's UNFILTERED SQL is then executed verbatim — nothing in Tier-1 parses a
# filter, group-by, or time window out of the natural language. Without this
# gate, "what is revenue?" and "what is revenue for the Gold tier?" returned
# byte-identical rows at confidence 1.0, with no signal that the qualifier was
# dropped.
#
# The gate: after a name/synonym hit, strip the matched span and a closed list of
# question scaffolding. Anything LEFT OVER is a qualifier Tier-1 cannot honour, so
# Tier-1 declines the question and the cascade falls through to Tier 2, which can
# express predicates. Tier-1 keeps its deterministic-1.0 guarantee precisely
# because it now only claims questions it fully consumes.
#
# Deliberately a CLOSED stop-word list, not an LLM or POS tagger: Tier-1's whole
# value is being deterministic and sub-millisecond. The failure mode of an
# unlisted-but-harmless word is a fall-through to Tier 2 (a slower, still-correct
# answer), which is strictly safer than the silent wrong answer it replaces.
# The word lists themselves live in per-language modules — see
# coa_serve.tier1.stopwords for the curation policy (what must NEVER be
# listed) and the guide for adding a language.
_RESIDUAL_STOP_WORDS = RESIDUAL_STOP_WORDS

# Tokenization for the residual gate is the shared script-run segmentation
# (``iter_word_tokens``): Latin/digit runs keep hyphenated/possessive qualifiers
# intact, and unsegmented scripts yield one run per script stretch, so a Japanese
# particle (hiragana) separates from the content word (kanji/katakana) it
# follows. Tokenizing on ``[a-z0-9_]`` alone made every non-ASCII qualifier
# invisible: the gate saw an empty residual and Tier-1 answered the UNFILTERED
# question at confidence 1.0 — the exact silent-wrong-answer this gate exists to
# prevent, reintroduced for every non-English question (GitHub issue #95; the
# Hangul-range widening that first fixed Korean is subsumed by the script runs).

# The hiragana block (U+3041–U+309F). NOT the katakana prolonged-sound mark:
# katakana runs are content words and must never enter the decomposition below.
_HIRAGANA_RUN_RE = re.compile(r"[\u3041-\u309f]+")

# Ceiling on the hiragana run the decomposition below will attempt. The DP is
# O(n²) over a token the caller controls (`serve.smithy` puts no @length on the
# query), so an unbounded run is a CPU sink on one serve worker. A constant, not
# a tuned bound: no polite-form scaffolding run comes anywhere near it
# (「についてはどのくらいになっていますでしょうか」 is 22). Raise it if a real
# scaffolding run ever exceeds it; an over-long run survives as residual and
# trips the gate — the safe direction.
_MAX_SCAFFOLDING_RUN = 64


def _is_stop_scaffolding(token: str) -> bool:
    """Return whether a residual ``token`` is question scaffolding.

    Exact stop-word membership first. A HIRAGANA-ONLY token additionally passes
    when it can be segmented entirely into stop-word pieces: contiguous hiragana
    fuses into ONE word run under script-run tokenization (「はいくらですか」 is
    a single token = は+いくら+ですか), so exact membership alone would demote
    every politely-phrased Japanese question to Tier 2.

    Restricted to hiragana-only tokens on purpose. Hiragana carries Japanese
    grammar; the qualifier classes this gate exists to catch — dimension values,
    entity names, time windows, aggregate modifiers — are written with kanji,
    katakana, Latin, or digits, which this decomposition never touches.
    Two one-scalar particles in a row are ambiguous: the same shape spells
    content words such as ごご, もも and かが, anywhere in the run (ごごの,
    はごごですか). The decomposition therefore never takes two consecutive
    one-scalar steps. A grammatical pair such as では or には passes only as a
    whole entry of ``SAFE_PARTICLE_RUNS``, which the decomposition treats as a
    multi-scalar fragment. Other hiragana content words fail decomposition and
    trip the gate — the safe direction.
    """
    if token in _RESIDUAL_STOP_WORDS or token in SAFE_PARTICLE_RUNS:
        return True
    if not _HIRAGANA_RUN_RE.fullmatch(token):
        return False
    if len(token) > _MAX_SCAFFOLDING_RUN:
        return False
    # DP over prefix positions with the length of the last step as state:
    # after_multi[i] — token[:i] decomposes and its last fragment is longer than
    # one scalar (or i == 0); after_single[i] — it decomposes and its last
    # fragment is one scalar. A one-scalar step may only follow after_multi, so
    # one multi-scalar fragment elsewhere in the run cannot vouch for an
    # adjacent pair of one-scalar steps.
    n = len(token)
    after_multi = [True] + [False] * n
    after_single = [False] * (n + 1)
    for i in range(n):
        if not (after_multi[i] or after_single[i]):
            continue
        for j in range(i + 1, n + 1):
            piece = token[i:j]
            if j - i == 1:
                if after_multi[i] and piece in _RESIDUAL_STOP_WORDS:
                    after_single[j] = True
            elif piece in _RESIDUAL_STOP_WORDS or piece in SAFE_PARTICLE_RUNS:
                after_multi[j] = True
    return after_multi[n] or after_single[n]


_FUZZY_MATCH_THRESHOLD = 0.88
"""Minimum SequenceMatcher ratio for a fuzzy metric near-miss to be accepted.

High by design: fuzzy matching is a typo/plural/abbreviation safety net, NOT a
semantic search (that's the downstream tiers' vector job). A fuzzy hit returns
confidence < 1.0 so the deterministic confidence=1.0 guarantee is reserved for
exact matches.

Why 0.88: SequenceMatcher ratio = 2*matches/total_chars. On typical
metric-name tokens (>=8 chars) a single-character edit scores ~0.92-0.96
("total_revenu" vs "total_revenue" = 0.96) and plural/abbreviation variants land
~0.90-0.95 — all admitted. Semantically different lookalikes fall below it
("total_revenue" vs "total_reserve" = 0.77) — rejected. 0.88 is the conservative
midpoint: it admits one-edit near-misses on realistic name lengths while
rejecting cross-metric confusion; on very short names (<8 chars) a single edit
scores lower and is intentionally NOT matched (too ambiguous). Not eval-tuned.
"""

# Default graph-URI scheme — mirrors the metric-service writer
# (metric-service `neptune_client._resolve_graph_base` default) and the serve
# `GRAPH_URI_TEMPLATE` env var. Metrics are written to
# `{base}/{namespace}/{ontology_id}` — one path segment deeper than the
# namespace graph — so the namespace is the FIRST path segment after the prefix.
_DEFAULT_GRAPH_URI_TEMPLATE = "https://ontology-workbench.local/{namespace}"

# `@@PREFIX@@` = the static graph-URI prefix (everything before `{namespace}`).
# The query returns the raw graph URI (?g) and the namespace is derived
# client-side in `_namespace_from_graph_uri` — a prior `BIND(REPLACE(STR(?g),
# <regex>, "$1"))` ran an XPath regex over every matched graph on EVERY row and
# was the dominant memory sink behind Neptune `MemoryLimitExceededException`
# under concurrent refreshes. Single-brace, valid SPARQL — placeholders are
# substituted via str.replace (NOT str.format), so the SPARQL braces stay literal.

_METRIC_PATTERNS = """
    ?s a <http://www.w3.org/2002/07/owl#Class> .
    ?s <http://www.w3.org/2000/01/rdf-schema#subClassOf> <urn:coa:vocab#GovernedMetric> .
    ?s <http://www.w3.org/2000/01/rdf-schema#label> ?name .
    OPTIONAL { ?s <http://www.w3.org/2000/01/rdf-schema#comment> ?description }
    OPTIONAL { ?s <urn:coa:vocab#aiContext> ?aiContext }
    OPTIONAL { ?s <urn:coa:vocab#expressionDialects> ?expressionDialects }
    OPTIONAL { ?s <urn:coa:vocab#dataSourceId> ?dataSourceId }
    OPTIONAL { ?s <urn:coa:vocab#sourceTable> ?sourceTable }
    OPTIONAL { ?s <urn:coa:vocab#fragmentSpec> ?fragmentSpec }
    OPTIONAL { ?s <urn:coa:vocab#queryBackend> ?queryBackend }
""".replace("urn:coa:", f"urn:{_URN_PREFIX}:")
_METRIC_SELECT = (
    "SELECT ?name ?description ?aiContext ?expressionDialects ?dataSourceId ?sourceTable ?fragmentSpec "
    "?queryBackend ?envelope ?g WHERE {"
)
# Only the governed-metrics graph ({prefix}{namespace}/{GovernedMetrics id}, metric-service's _named_graph) holds
# governed metrics; any other graph under the namespace is an imported ontology, which may not add or shadow one.
_GOVERNED_GRAPH_SEGMENT = quote(GOVERNED_METRICS_ONTOLOGY_ID, safe="")
_LISTED_METRICS = (
    f"  GRAPH ?g {{{_METRIC_PATTERNS}  }}\n"
    f'  FILTER(STRSTARTS(STR(?g), "@@PREFIX@@") && STRENDS(STR(?g), "/{_GOVERNED_GRAPH_SEGMENT}"))\n'
)
# One namespace's metrics live in one graph, named the way metric-service writes it
# (``neptune_client._named_graph``); a constant GRAPH is answered from that graph's
# index instead of a filter Neptune evaluates over every graph in the store.
_NAMESPACE_METRICS = f"  GRAPH <@@GRAPH@@> {{{_METRIC_PATTERNS}  }}\n  BIND(<@@GRAPH@@> AS ?g)\n"
# A fragment metric is its governed envelope, in the namespace's envelope graph (``governed_envelope_graph``),
# which only metric-service writes. With the governed metric features on, the same read, as a UNION, also returns
# those envelopes: a raw SQL metric's is skipped by the CONTAINS filter, or after decoding, as Tier 1 serves it from
# its metric-store projection above.
_ENVELOPE_PATTERNS = """
    ?s a <urn:coa:vocab#GovernedObject> .
    ?s <urn:coa:vocab#governedKind> "metric" .
    ?s <urn:coa:vocab#governedEnvelope> ?envelope .
    FILTER(CONTAINS(?envelope, '"fragment"'))
""".replace("urn:coa:", f"urn:{_URN_PREFIX}:")
_ENVELOPE_GRAPH_PREFIX, _ENVELOPE_GRAPH_SUFFIX = governed_envelope_graph("\n").split("\n")
_LISTED_ENVELOPES = (
    f"  {{ GRAPH ?g {{{_ENVELOPE_PATTERNS}  }}\n"
    f'  FILTER(STRSTARTS(STR(?g), "{_ENVELOPE_GRAPH_PREFIX}"))\n'
    f'  FILTER(STRENDS(STR(?g), "{_ENVELOPE_GRAPH_SUFFIX}")) }}\n'
)
_NAMESPACE_ENVELOPES = f"  {{ VALUES ?g {{ <@@GRAPH@@> }}\n  GRAPH ?g {{{_ENVELOPE_PATTERNS}  }} }}\n"
_SAFE_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\Z")


def merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Collapse overlapping/adjacent ``(start, end)`` spans into disjoint ones.

    A question can hit the same metric through several aliases whose spans
    OVERLAP ("total revenue" as a synonym and "revenue" as the name both match
    "what is total revenue"). Rendering those spans individually would repeat the
    shared text ("total revenue revenue"), so they are merged before display.
    """
    if not spans:
        return []
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _strictly_contained_metric_ids(matched_spans: dict[str, list[tuple[int, int]]]) -> set[str]:
    """Return candidates whose matched text is wholly subsumed by another metric.

    The rule is script-independent: longest match wins. It matters most for
    unspaced-script aliases, which use substring matching, so a shorter alias
    (設備台数) matches inside a longer, more specific one (老朽設備台数) and
    counting both would turn a single-metric question into an ambiguous
    multi-metric one. Latin aliases can nest too even with word boundaries:
    ``revenue`` inside ``total revenue`` in "what is total revenue" now resolves
    to the ``total revenue`` metric instead of bypassing Tier 1.

    A candidate is removed only when ONE other metric covers every span it
    matched and at least one covering span is strictly larger. Coverage is
    checked against that metric's spans after :func:`merge_spans`, which also
    joins adjacent spans, so two touching aliases of the other metric count as
    one covering span. Equal spans stay ambiguous, partial overlaps stay two
    metrics, and a metric that also matches a disjoint part of the question
    stays independent.
    """
    merged_by_metric = {metric_id: merge_spans(spans) for metric_id, spans in matched_spans.items()}
    contained: set[str] = set()

    for metric_id, spans in merged_by_metric.items():
        for other_id, other_spans in merged_by_metric.items():
            if metric_id == other_id:
                continue

            strictly_covered = False
            for start, end in spans:
                covering_span = next(
                    (
                        (other_start, other_end)
                        for other_start, other_end in other_spans
                        if other_start <= start and end <= other_end
                    ),
                    None,
                )
                if covering_span is None:
                    break
                if covering_span != (start, end):
                    strictly_covered = True
            else:
                if strictly_covered:
                    contained.add(metric_id)
                    break

    return contained


def residual_tokens(folded_query: str, matched_spans: list[tuple[int, int]]) -> list[str]:
    """Return the query tokens left unconsumed by the metric match.

    Removes the character ranges the metric name/synonym matched on, then drops
    every token in :data:`_RESIDUAL_STOP_WORDS`. What remains is content the
    caller asked about that Tier-1's unfiltered SQL cannot express — a filter
    ("for the Gold tier"), a grouping ("by region"), a time window ("last
    quarter"), or an entity that may not exist at all.

    Args:
        folded_query: The natural-language question, already passed through
            :func:`_fold` (NFKC + lowercase). Folding must happen exactly once,
            by the caller: NFKC can change string length, so the spans and the
            text they index must come from the same folded string.
        matched_spans: ``(start, end)`` character offsets, into ``folded_query``,
            of each name/synonym span that matched.

    Returns:
        The unconsumed, non-stop-word tokens in query order. Empty means the
        match consumed the whole question and Tier-1 can answer it in full.
    """
    # Blank the matched spans rather than slicing them out, so the surviving
    # tokens keep their original boundaries (a span removal by concatenation
    # could fuse two neighbouring words into a spurious token).
    chars = list(folded_query)
    for start, end in matched_spans:
        for i in range(max(0, start), min(len(chars), end)):
            chars[i] = " "
    remainder = "".join(chars)
    return [t for t in iter_word_tokens(remainder) if not _is_stop_scaffolding(t)]


def _metric_list_sparql(graph_uri_template: str = "", namespace: str = "") -> str:
    """Build the metric-list SPARQL for the configured graph-URI scheme.

    metric-service publishes GovernedMetrics into `{base}/{namespace}/{ontology_id}`
    (see metric-service `neptune_client._named_graph`); the `{base}/{namespace}`
    prefix is exactly the deployed `GRAPH_URI_TEMPLATE`. The resolver matches any
    graph under the template's static prefix; the namespace is the first path
    segment after that prefix and is extracted client-side (see
    `_namespace_from_graph_uri`) rather than with a per-row SPARQL `REPLACE()`
    regex, which was the memory sink behind Neptune OOMs under concurrent
    refreshes.

    When ``namespace`` is given, the query names that namespace's one metric graph,
    `{prefix}{namespace}/{ontology_id}`, as a constant `GRAPH <iri>` (with `?g`
    bound to it), so Neptune reads only that graph. A template with text after
    `{namespace}` doesn't fit that scheme and keeps the `STRSTARTS` filter on
    `{prefix}{namespace}/`. The full periodic refresh passes no namespace and
    filters every governed-metrics graph under the prefix, which Neptune evaluates store-wide.

    This replaces the legacy hardcoded `urn:coa:{ns}:published` scheme, which no
    writer uses — so the resolver previously loaded 0 metrics and Tier-1 never
    matched API-published metrics.
    """
    if not graph_uri_template:
        # Review (Kun): the env-unset fallback hits a hostname no real deployment
        # uses, so Neptune returns 0 bindings and the empty cache looks identical
        # to "no metrics published yet". Warn so a misconfiguration is distinguishable.
        logger.warning("metric_resolver_graph_uri_template_unset_fallback", fallback=_DEFAULT_GRAPH_URI_TEMPLATE)
    template = graph_uri_template or _DEFAULT_GRAPH_URI_TEMPLATE
    prefix = template.split("{namespace}", 1)[0]
    if namespace and template.endswith("{namespace}"):
        metrics = _NAMESPACE_METRICS.replace("@@GRAPH@@", f"{prefix}{namespace}/{_GOVERNED_GRAPH_SEGMENT}")
    else:
        metrics = _LISTED_METRICS.replace("@@PREFIX@@", f"{prefix}{namespace}/" if namespace else prefix)
    envelopes = (
        _NAMESPACE_ENVELOPES.replace("@@GRAPH@@", governed_envelope_graph(namespace))
        if namespace
        else _LISTED_ENVELOPES
    )
    return f"{_METRIC_SELECT}\n  {{\n{metrics}  }}\n  UNION\n{envelopes}}}\n"


def _fragment_envelope_item(row: Mapping[str, str]) -> MetricSeedItem | None:
    """The fragment metric one governed envelope row holds, or None: another measure, or skipped and logged."""
    graph = row.get("g", "")
    namespace = graph.removeprefix(_ENVELOPE_GRAPH_PREFIX).removesuffix(_ENVELOPE_GRAPH_SUFFIX)
    if graph != governed_envelope_graph(namespace) or not _SAFE_NAMESPACE_RE.match(namespace):
        return None
    store, key = EnvelopeStore(), (namespace, "metric", "")
    store.load_raw(key, row.get("envelope", ""))
    try:
        metric = decode_metric(store.get(key).document, "")
    except ValueError as exc:
        logger.warning("governed_metric_envelope_skipped", namespace=namespace, error=type(exc).__name__)
        return None
    measure = metric.measure
    if not isinstance(measure, FragmentMeasure):
        return None
    parsed = fragment_from_json(metric.name, measure.source_table, measure.spec)
    if parsed is None:
        return None
    member_space, fragment = parsed
    return {
        "metric_id": f"{namespace}:{metric.name}",
        "name": metric.name,
        "description": metric.description or "",
        "sql_template": "",
        "data_source_id": measure.data_source_id,
        "source_table": measure.source_table,
        "fragment": fragment,
        "member_space": member_space,
        "namespace": namespace,
        "synonyms": list(metric.ai_context.synonyms) if metric.ai_context else [],
    }


def _namespace_from_graph_uri(graph_uri: str, prefix: str) -> str:
    """Namespace = first path segment of ``graph_uri`` after the static ``prefix``.

    Mirrors the semantics of the old SPARQL ``REPLACE(STR(?g), "^<prefix>([^/]+).*$",
    "$1")`` without running an XPath regex on Neptune for every result row. The
    metric graph is ``{prefix}{namespace}/{ontology_id}``, so after stripping the
    prefix the namespace is everything up to the next ``/``. Returns "" when the
    URI does not carry the prefix (the FILTER should prevent this, but be safe).
    """
    if not graph_uri.startswith(prefix):
        return ""
    remainder = graph_uri[len(prefix) :]
    return remainder.split("/", 1)[0]


def _best_fuzzy_target(
    candidates: list[MetricDefinition], score: Callable[[str], tuple[float, tuple[int, int]]], namespace: str
) -> tuple[float, MetricDefinition | None, str, tuple[int, int], int]:
    """The best fuzzy target among the legacy (stored-statement) definitions, and how many tie for it.

    A governed fragment definition is matched exactly only, never by a near miss: it is no target here, so a
    misspelt fragment name or synonym is a miss and the governed route (and its model fallback) decides it. A
    composable namespace fragment still makes a tie between legacy definitions count (the caller declines it).
    """
    best_ratio = 0.0
    best_defn = None
    best_target = ""
    best_range = (0, 0)
    winners: set[str] = set()
    has_fragment = False
    for defn in candidates:
        if defn.fragment is not None and defn.member_space is not None and defn.namespace.lower() == namespace:
            has_fragment = True
        if defn.fragment is not None:
            continue
        for target in _nonempty_metric_targets(defn):
            ratio, token_range = score(_fold(target))
            if ratio < _FUZZY_MATCH_THRESHOLD:
                continue
            if ratio > best_ratio:
                best_ratio, best_defn, best_target, best_range = ratio, defn, target, token_range
                winners.clear()
            if ratio == best_ratio:
                winners.add(defn.metric_id)
    return best_ratio, best_defn, best_target, best_range, len(winners) if has_fragment else 1


class MetricResolver:
    """Matches queries to pre-defined metrics via in-memory indexes.

    Builds indexes for fast lookup:
    - by_id: metric_id -> MetricDefinition
    - by_name: lowercase name -> list[MetricDefinition] (same name in different namespaces coexist)
    - by_synonym: lowercase synonym -> list[MetricDefinition]
    - by_namespace: namespace -> list[MetricDefinition]
    """

    def __init__(
        self,
        seed: list[MetricSeedItem] | None = None,
        neptune_client: NeptuneGraphClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Build initial metric indexes from a seed and/or a Neptune source.

        Args:
            seed: Optional metric definitions to index immediately.
            neptune_client: Optional client used to load and periodically refresh
                metrics from Neptune. With neither seed nor client, the resolver
                is marked loaded (empty).
            clock: Monotonic seconds, for the per-namespace lookup TTL.
        """
        self._clock = clock
        self._snapshot = _IndexSnapshot({}, {}, {}, {})
        self._loaded = False
        self._neptune = neptune_client
        self._refresh_task: asyncio.Task | None = None
        # Master seed items by metric_id, retained so a lazy per-namespace lookup
        # can MERGE into the index (rebuild from the union) rather than replace it.
        self._seed_by_id: dict[str, MetricSeedItem] = {}
        # When each namespace was last read from Neptune on its own (clock time),
        # and when the last full refresh succeeded. A namespace is re-read at most
        # once per LOOKUP_TTL_S, so a created, edited or deleted metric reaches a
        # warm instance within the TTL without a Neptune read per request.
        self._namespace_read_at: dict[str, float] = {}
        # Issue time of each namespace's last read that LANDED (applied its result);
        # a full refresh issued earlier keeps that namespace's newer data.
        self._namespace_landed_at: dict[str, float] = {}
        self._full_refresh_at = -math.inf
        # In-flight namespace reads: concurrent requests for a namespace await the
        # same read. Reads for different namespaces share the slots below, and a
        # question gives up waiting after _INLINE_READ_TIMEOUT_S.
        self._lazy_reads: dict[str, asyncio.Task[bool]] = {}
        # Caps namespace reads in flight across namespaces, so a burst of stale
        # namespaces can't stack up Neptune queries.
        self._read_slots = asyncio.Semaphore(max_concurrent_reads())
        # Built once from the configured GRAPH_URI_TEMPLATE.
        self._graph_uri_template = get_graph_uri_template()
        _template = self._graph_uri_template or _DEFAULT_GRAPH_URI_TEMPLATE
        self._graph_uri_prefix = _template.split("{namespace}", 1)[0]
        self._metric_list_sparql = _metric_list_sparql(self._graph_uri_template)
        if seed:
            self._build_indexes(seed)
        elif not neptune_client:
            # No seed and no Neptune — mark as loaded (empty)
            self._loaded = True

    @property
    def loaded(self) -> bool:
        """Return whether the metric indexes have been populated."""
        return self._loaded

    async def start(self) -> None:
        """Load metrics from Neptune and start background refresh."""
        if self._neptune:
            await self._refresh_from_neptune()
            self._refresh_task = asyncio.create_task(self._periodic_refresh())

    async def stop(self) -> None:
        """Cancel background refresh."""
        if self._refresh_task:
            self._refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refresh_task

    async def _refresh_from_neptune(self) -> None:
        """Query Neptune for all metrics and rebuild indexes."""
        if self._neptune is None:
            return
        issued_at = self._clock()
        try:
            bindings = await self._neptune.query(self._metric_list_sparql, max_results=_METRIC_QUERY_MAX_RESULTS)
            items, newer_reads = self._keep_newer_namespace_reads(self._bindings_to_seed(bindings), issued_at)
            # Always rebuild with replace=True — even on empty bindings — so a
            # full refresh reconciles deletes and clears the lazy-lookup guard
            # (a namespace emptied since last cycle must be able to refill).
            self._build_indexes(items, replace=True)
            self._namespace_read_at.update(newer_reads)
            self._namespace_landed_at.update(newer_reads)
            # Issue time, not completion time: data read before a concurrent
            # namespace read must not count as fresher than it.
            self._full_refresh_at = issued_at
            if items:
                logger.info("metric_resolver_refreshed_from_neptune", metric_count=len(self._snapshot.by_id))
            else:
                logger.info("metric_resolver_neptune_empty")
        except Exception as exc:
            logger.warning("metric_resolver_refresh_failed", error=str(exc))

    def _keep_newer_namespace_reads(
        self, items: list[MetricSeedItem], issued_at: float
    ) -> tuple[list[MetricSeedItem], dict[str, float]]:
        """Swap in the cached items of namespaces whose read, issued after this refresh, landed.

        Those reads saw newer data than the refresh, so a slow refresh landing late
        must not replace them. A read still running or one that failed doesn't count:
        the refresh's data stands, and a read that lands later still wins.
        """
        newer = {ns: read_at for ns, read_at in self._namespace_landed_at.items() if read_at > issued_at}
        if not newer:
            return items, {}
        kept = [item for item in self._seed_by_id.values() if item.get("namespace", "") in newer]
        return [item for item in items if item.get("namespace", "") not in newer] + kept, newer

    async def _periodic_refresh(self) -> None:
        """Background loop that refreshes metrics from Neptune."""
        while True:
            await asyncio.sleep(REFRESH_INTERVAL_S)
            await self._refresh_from_neptune()

    @staticmethod
    def _select_expression(dialects: list[dict[str, Any]]) -> str:
        """Pick the SQL expression to execute from a metric's dialect list (#809).

        The direct-JDBC path re-transpiles metric SQL with sqlglot ``read="trino"``,
        so a TRINO-authored expression round-trips correctly regardless of the
        target engine. Prefer it when present; otherwise fall back to the first
        listed expression (the pre-#809 behavior) so metrics with no TRINO variant
        still resolve. ``dialect`` labels are compared case-insensitively.

        Always returns ``str``: an empty ``dialects`` list yields ``""`` (never an
        IndexError), and a JSON-``null`` ``expression`` (Neptune stores these as
        JSON, so ``{"dialect": "TRINO", "expression": null}`` parses to ``None``)
        is coerced to ``""`` — ``dict.get(k, "")`` only supplies the default when
        the key is ABSENT, not when it is present with value ``None``.
        """
        return select_tier1_sql_expression(dialects)

    def _bindings_to_seed(self, bindings: list[dict[str, Any]]) -> list[MetricSeedItem]:
        """Convert SPARQL bindings into MetricSeedItem list (group by (namespace, name)).

        The NeptuneGraphClient.query() pre-extracts binding values, so each row
        is a flat dict of {variable: value_string}. The namespace is derived here
        from the raw graph URI (?g) rather than by a per-row SPARQL regex.
        """
        import json as _json

        grouped: dict[tuple[str, str], MetricSeedItem] = {}
        for row in [row for row in bindings if "envelope" not in row]:
            name = row.get("name", "")
            # Real Neptune path returns the raw graph URI (?g); derive the
            # namespace client-side. An explicit "namespace" key is accepted as a
            # fallback for callers/fixtures that still provide it pre-derived.
            graph = row.get("g", "")
            if graph and not graph.endswith(f"/{_GOVERNED_GRAPH_SEGMENT}"):
                continue
            namespace = _namespace_from_graph_uri(graph, self._graph_uri_prefix) or row.get("namespace", "")
            if not name:
                continue
            key = (namespace, name)
            if key not in grouped:
                # Parse aiContext JSON for synonyms
                synonyms: list[str] = []
                ai_context_raw = row.get("aiContext", "")
                if ai_context_raw:
                    try:
                        ai_ctx = _json.loads(ai_context_raw)
                        raw_synonyms = ai_ctx.get("synonyms", []) if isinstance(ai_ctx, dict) else []
                        synonyms = (
                            [s for s in raw_synonyms if isinstance(s, str)] if isinstance(raw_synonyms, list) else []
                        )
                    except (ValueError, TypeError) as exc:
                        logger.warning("metric_json_parse_failed", field="aiContext", name=name, error=str(exc))

                # Parse expressionDialects JSON for SQL. Select the TRINO
                # expression when present rather than blindly taking index 0:
                # the shared CompositeQueryExecutor re-transpiles every metric
                # from Trino (``read="trino"``) before direct-JDBC execution, so
                # a non-Trino ``dialects[0]`` (metrics may be authored in
                # POSTGRESQL/REDSHIFT/SNOWFLAKE/… and the list is neither
                # TRINO-required nor reordered at ingest) would be mis-parsed —
                # silently wrong results or a spurious firewall reject (#809).
                # Fall back to the first expression when no TRINO variant exists
                # (preserves prior behavior for legacy/non-Trino-authored metrics).
                # A SPARQL metric (queryBackend SPARQL; absent is SQL) carries its query in sparql_query, never
                # in sql_template: nothing on the SQL path may read it as SQL.
                sql_template = ""
                sparql_backend = str(row.get("queryBackend") or "").strip().upper() == "SPARQL"
                query_language = QUERY_LANGUAGE_SPARQL if sparql_backend else QUERY_LANGUAGE_SQL
                sparql_query = ""
                dialects_raw = row.get("expressionDialects", "")
                if dialects_raw:
                    try:
                        dialects = _json.loads(dialects_raw)
                        if sparql_backend:
                            sparql_query = _sparql_expression(dialects)
                        elif dialects:
                            sql_template = MetricResolver._select_expression(dialects)
                    except (ValueError, TypeError) as exc:
                        logger.warning(
                            "metric_json_parse_failed", field="expressionDialects", name=name, error=str(exc)
                        )

                metric_id = f"{namespace}:{name}" if namespace else name

                # Parse the typed fragment body (parameterized metrics). Legacy
                # full-statement metrics carry no fragmentSpec and parse to None.
                # The member space (table/key/dimensions) is assembled from storage
                # alongside the slim fragment — see member-space-design.md.
                source_table = row.get("sourceTable", "")
                parsed = fragment_from_json(name, source_table, row.get("fragmentSpec", ""))
                member_space, fragment = parsed if parsed else (None, None)

                grouped[key] = {
                    "metric_id": metric_id,
                    "name": name,
                    "description": row.get("description", ""),
                    "sql_template": sql_template,
                    "data_source_id": row.get("dataSourceId", ""),
                    "source_table": source_table,
                    "fragment": fragment,
                    "member_space": member_space,
                    "namespace": namespace,
                    "synonyms": synonyms,
                    "query_language": query_language,
                    "sparql_query": sparql_query,
                }
        # A fragment metric's envelope never shares a name with a metric-store metric (one writer); were it to, the
        # metric store's would win.
        fragments = filter(None, (_fragment_envelope_item(row) for row in bindings if "envelope" in row))
        return list({**{(item["namespace"], item["name"]): item for item in fragments}, **grouped}.values())

    def _build_indexes(self, items: list[MetricSeedItem], *, replace: bool = True) -> None:
        """Build in-memory indexes from seed data.

        Records items in ``self._seed_by_id`` (keyed by metric_id) and rebuilds
        the index from the UNION, so a lazy per-namespace lookup
        (``replace=False``) adds a namespace without clobbering others. The
        periodic full refresh passes ``replace=True`` to first clear the master
        set, so deleted/edited metrics are reconciled rather than lingering.
        """
        if replace:
            self._seed_by_id = {}
            self._namespace_read_at = {}
            self._namespace_landed_at = {}
        for item in items:
            mid = item.get("metric_id", "")
            if mid:
                self._seed_by_id[mid] = item
        union_items = list(self._seed_by_id.values())
        by_id: dict[str, MetricDefinition] = {}
        by_name: dict[str, list[MetricDefinition]] = {}
        by_synonym: dict[str, list[MetricDefinition]] = {}
        by_namespace: dict[str, list[MetricDefinition]] = {}

        for item in union_items:
            defn = _admit_metric_definition(item)
            if defn is None:
                continue

            by_id[defn.metric_id] = defn
            by_name.setdefault(_fold(defn.name), []).append(defn)
            for syn in defn.synonyms:
                # An empty synonym would compile to a bare `\b\b` pattern, which
                # matches at every word boundary — i.e. EVERY query resolves to
                # this metric. Skip it at index time.
                if not syn:
                    continue
                by_synonym.setdefault(_fold(syn), []).append(defn)

            ns_key = defn.namespace.lower()
            by_namespace.setdefault(ns_key, []).append(defn)

        # Build patterns for all metrics with each name/synonym
        name_patterns: dict[str, list[tuple[re.Pattern, MetricDefinition]]] = {}
        for name_lower, defns in by_name.items():
            name_patterns[name_lower] = [(_name_pattern(name_lower), defn) for defn in defns]

        synonym_patterns: dict[str, list[tuple[re.Pattern, MetricDefinition]]] = {}
        for syn_lower, defns in by_synonym.items():
            synonym_patterns[syn_lower] = [(_name_pattern(syn_lower), defn) for defn in defns]

        self._snapshot = _IndexSnapshot(by_id, by_name, by_synonym, by_namespace, name_patterns, synonym_patterns)
        self._loaded = True
        logger.info("metric_resolver_loaded", metric_count=len(by_id), namespace_count=len(by_namespace))

    def exact_name_synonym_match(self, query: str, namespace: str, permitted: Permitted | None = None) -> MetricMatch:
        """Check if the query contains an exact metric name or synonym.

        Returns MetricMatch with match_count indicating how many distinct
        metrics were matched. match_count > 1 means multi-metric query.
        """
        query_lower = _fold(query)
        ns_lower = namespace.lower()

        matched_metrics: dict[str, tuple[MetricDefinition, str]] = {}
        # Every matched span per metric, for the residual computation. A
        # question may hit the same metric through several aliases ("total sales
        # revenue"); all of their spans count as consumed.
        matched_spans: dict[str, list[tuple[int, int]]] = {}
        snapshot = self._snapshot

        # Iterate over all pattern lists (each name may have metrics from multiple namespaces)
        for _name_lower, pattern_defn_list in snapshot.name_patterns.items():
            for pattern, defn in _permitted_patterns(pattern_defn_list, permitted):
                spans = _matching_spans(pattern, defn, query_lower, ns_lower)
                if spans:
                    matched_metrics[defn.metric_id] = (defn, "name")
                    matched_spans.setdefault(defn.metric_id, []).extend(spans)

        for _syn_lower, pattern_defn_list in snapshot.synonym_patterns.items():
            for pattern, defn in _permitted_patterns(pattern_defn_list, permitted):
                spans = _matching_spans(pattern, defn, query_lower, ns_lower)
                if not spans:
                    continue
                # A metric already matched by NAME keeps match_source="name", but
                # its synonym spans are still consumed text for residual purposes.
                matched_spans.setdefault(defn.metric_id, []).extend(spans)
                if defn.metric_id not in matched_metrics:
                    matched_metrics[defn.metric_id] = (defn, "synonym")

        if not matched_metrics:
            return MetricMatch(found=False, match_count=0)

        # Prefer a candidate that consumes the complete phrase over metrics whose
        # matches are strictly contained within that same phrase (any script;
        # unspaced aliases nest most often because they match as substrings).
        # Do this only after all name and synonym spans have been collected so
        # genuine matches elsewhere in the query keep the multi-metric signal.
        for metric_id in _strictly_contained_metric_ids(matched_spans):
            matched_metrics.pop(metric_id, None)
            matched_spans.pop(metric_id, None)

        first_id = next(iter(matched_metrics))
        defn, source = matched_metrics[first_id]

        spans = matched_spans.get(first_id, [])
        residual = residual_tokens(query_lower, spans)
        # Merged, so overlapping aliases don't repeat their shared text.
        matched_text = " ".join(query_lower[s:e] for s, e in merge_spans(spans))

        return MetricMatch(
            found=True,
            metric_id=defn.metric_id,
            metric_name=defn.name,
            sql_template=defn.sql_template,
            dimensions=defn.dimensions,
            data_source_id=defn.data_source_id,
            columns=defn.columns,
            description=defn.description,
            match_source=source,
            match_count=len(matched_metrics),
            matched_text=matched_text,
            residual=" ".join(residual),
            query_language=defn.query_language,
            sparql_query=defn.sparql_query,
        )

    def fuzzy_match(
        self, query: str, namespace: str, permitted: Permitted | None = None, *, compose_fragments: bool = False
    ) -> MetricMatch:
        """Fuzzy near-miss match for typos/plurals/abbreviations.

        Runs ONLY after an exact name/synonym match misses. Scores the query's
        token windows against each legacy (stored-statement, SQL or SPARQL) metric's
        name + synonyms via
        difflib.SequenceMatcher and returns the single best candidate whose
        ratio ≥ _FUZZY_MATCH_THRESHOLD, with ``match_confidence`` = that ratio
        (always < 1.0 — exact matches keep the deterministic 1.0). Returns
        found=False if nothing clears the bar (→ Tier-2 fallthrough). A governed
        fragment definition is never a fuzzy target: it is matched exactly only.

        This is a deterministic, LLM-free safety net; it deliberately does NOT
        attempt semantic matching (the downstream tiers' vector search owns that).
        """
        ns_lower = namespace.lower()
        snapshot = self._snapshot
        q_tokens = list(iter_word_tokens(_fold(query)))
        if not q_tokens:
            return MetricMatch(found=False, match_count=0)

        whole_query = " ".join(q_tokens)

        # Reuse one SequenceMatcher per target (set_seq2 once) and gate the
        # expensive ratio() behind quick_ratio()/real_quick_ratio() upper bounds —
        # the standard difflib fast-path. Fuzzy runs on every Tier-1 miss, so this
        # keeps the hot path cheap even with many metrics.
        matcher = difflib.SequenceMatcher(autojunk=False)

        def _score(target_lc: str) -> tuple[float, tuple[int, int]]:
            """Best ratio for ``target_lc`` and the winning window's token range.

            The range is ``(start, end)`` indices into ``q_tokens``; the
            whole-query window spans every token. Returned so the caller can
            compute the residual — the question tokens the fuzzy hit did NOT
            account for.
            """
            matcher.set_seq2(target_lc)
            t_len = max(1, len(target_lc.split()))
            # (window_text, token_range) pairs — the sliding windows first, then
            # the whole query as a final catch-all.
            windows = [(" ".join(q_tokens[i : i + t_len]), (i, i + t_len)) for i in range(len(q_tokens) - t_len + 1)]
            windows.append((whole_query, (0, len(q_tokens))))
            best = 0.0
            best_range = (0, 0)
            for window, token_range in windows:
                matcher.set_seq1(window)
                # Cheap upper bounds first; skip ratio() when it can't beat best/threshold.
                bar = max(best, _FUZZY_MATCH_THRESHOLD)
                if matcher.real_quick_ratio() < bar or matcher.quick_ratio() < bar:
                    continue
                ratio = matcher.ratio()
                if ratio > best:
                    best, best_range = ratio, token_range
            return best, best_range

        # Use the per-namespace index (+ namespace-agnostic metrics under "") so
        # scoring cost scales with the TARGET namespace's metric count, not the
        # whole catalog.
        candidates = snapshot.by_namespace.get(ns_lower, []) + snapshot.by_namespace.get("", [])
        candidates = _permitted_definitions(candidates, permitted)
        best_ratio, best_defn, best_target, best_range, count = _best_fuzzy_target(candidates, _score, ns_lower)
        if best_defn is None:
            return MetricMatch(found=False, match_count=0)
        if compose_fragments and count > 1:
            return MetricMatch(found=True, match_count=count, match_source="fuzzy")

        # Same residual gate as the exact path: a fuzzy hit also returns the metric's
        # UNFILTERED SQL, so an unconsumed qualifier is just as wrong here. Token
        # ranges (not char spans) because fuzzy matches windows, not literals.
        consumed = set(range(*best_range))
        residual = [t for i, t in enumerate(q_tokens) if i not in consumed and not _is_stop_scaffolding(t)]

        logger.info(
            "metric_resolver_fuzzy_match",
            metric=best_defn.metric_id,
            matched_against=best_target,
            ratio=round(best_ratio, 3),
            residual_token_count=len(residual),
        )
        return MetricMatch(
            found=True,
            metric_id=best_defn.metric_id,
            metric_name=best_defn.name,
            sql_template=best_defn.sql_template,
            dimensions=best_defn.dimensions,
            data_source_id=best_defn.data_source_id,
            columns=best_defn.columns,
            description=best_defn.description,
            match_source="fuzzy",
            match_count=1,
            match_confidence=round(best_ratio, 3),
            matched_text=" ".join(q_tokens[best_range[0] : best_range[1]]),
            residual=" ".join(residual),
            query_language=best_defn.query_language,
            sparql_query=best_defn.sparql_query,
        )

    def lookup(self, metric_id: str) -> MetricDefinition | None:
        """Look up a metric definition by ID."""
        return self._snapshot.by_id.get(metric_id)

    @staticmethod
    def substitute_dimensions(sql_template: str, dimensions: dict[str, Any], allowed: list[str]) -> str:
        """Substitute dimension values into a metric SQL template.

        Replaces named placeholders of the form ``:dimension`` (or ``{dimension}``)
        in the pre-compiled template with the caller's dimension values, using
        sqlglot to render each value as a properly-typed, quoted SQL LITERAL — NOT
        naive string interpolation. Building literals through sqlglot's AST means
        the value is escaped/quoted by the SQL engine's own rules (a string can't
        break out into SQL), which is the parameterized-binding guarantee the WI
        requires on a path (Athena) that has no native bind-parameter mechanism.

        Only dimensions in ``allowed`` (the metric's declared dimensions) are
        substituted. A template with no placeholders and no supplied values is
        returned unchanged. Raises ValueError if a declared placeholder has no
        provided value (fail-closed: never execute a half-substituted template).

        Also raises ValueError if a SUPPLIED dimension matches no placeholder in the
        template. Ignoring it would execute the UNFILTERED metric and return the
        global figure at confidence 1.0 — a wrong answer the caller cannot detect,
        which is worse than bypassing Tier-1. The orchestrator catches this and
        falls through to Tier-2/3, which can still answer the filtered question.
        """
        matches = live_placeholder_matches(sql_template)
        if not dimensions:
            # No values supplied — only valid if the template has no placeholders.
            if matches:
                missing = sorted({(m.group(1) or m.group(2)) for m in matches})
                raise ValueError(f"Metric template requires dimensions with no values: {missing}")
            return sql_template

        allowed_set = {a.lower() for a in allowed}

        def _literal(value: Any) -> str:
            # Render value as a SQL literal via sqlglot (engine-correct quoting/escaping).
            if isinstance(value, bool):
                return "TRUE" if value else "FALSE"
            if isinstance(value, (int, float)):
                return sqlglot.exp.Literal.number(value).sql()
            return sqlglot.exp.Literal.string(str(value)).sql()

        # Case-insensitive value lookup, consistent with the allowed-set check
        # (a caller passing {"Region": ...} must satisfy placeholder :region).
        #
        # lower() is sufficient here — and agrees with the casefold() dedup in
        # ``InvokeRequest._normalize_dimensions`` — only because _PLACEHOLDER_RE
        # admits ASCII names exclusively, and no ASCII character has
        # lower() != casefold(). Widening that pattern to accept non-ASCII would
        # split the two paths: names distinct under lower() but equal under
        # casefold() would clear dedup and then collapse here, dropping a filter.
        # Both halves of that invariant are pinned by
        # test_metric_resolver.py::TestDimensionSubstitution (the ASCII-only and
        # lower-equals-casefold tests).
        dimensions_ci = {str(k).lower(): v for k, v in dimensions.items()}

        bound: set[str] = set()

        def _replace(match: re.Match) -> str:
            name = match.group(1) or match.group(2)
            if name.lower() not in allowed_set:
                raise ValueError(f"Dimension '{name}' is not a declared dimension of this metric")
            if name.lower() not in dimensions_ci:
                raise ValueError(f"No value supplied for dimension placeholder '{name}'")
            bound.add(name.lower())
            return _literal(dimensions_ci[name.lower()])

        substituted = replace_placeholder_matches(sql_template, matches, _replace)

        # Fail closed on any supplied filter the template cannot apply, rather than
        # silently answering the unfiltered question (see docstring).
        unapplied = sorted(set(dimensions_ci) - bound)
        if unapplied:
            raise ValueError(f"Metric template has no placeholder for supplied dimensions: {unapplied}")

        return substituted

    def list_all(self, namespace: str) -> list[dict[str, Any]]:
        """Return compact summaries of all metrics for a namespace (for Tier 3 context)."""
        ns_lower = namespace.lower()
        definitions = self._snapshot.by_namespace.get(ns_lower, [])
        # Include namespace-agnostic metrics (empty namespace matches all)
        definitions = definitions + self._snapshot.by_namespace.get("", [])
        return [d.compact_summary for d in definitions]

    async def list_loaded(self, namespace: str) -> list[dict[str, Any]]:
        """:meth:`list_all` after the same loading a :meth:`match` does first.

        On a fresh instance, or once the namespace's read is older than
        ``LOOKUP_TTL_S``, the namespace is read before listing, so a caller never
        sees an empty list only because the cache had not read it yet.
        """
        await self.ensure_namespace_loaded(namespace)
        return self.list_all(namespace)

    def fragment_definitions(self, namespace: str) -> list[MetricDefinition]:
        """The namespace's parameterized (fragment) metrics — those the composer can build.

        Legacy full-statement metrics (no fragment) are excluded. The fragment path uses
        these to assemble a MetricRegistry; an empty list means "no fragment metrics here",
        so the orchestrator falls back to the legacy single-metric match.
        """
        # Namespace-owned only: a namespace-agnostic ("") fragment would otherwise be merged
        # into every namespace's registry and could even supply its member space.
        defs = self._snapshot.by_namespace.get(namespace.lower(), [])
        return [d for d in defs if d.fragment is not None and d.member_space is not None]

    async def current_definitions(self, names: set[str], namespace: str) -> dict[str, MetricDefinition]:
        """The current definitions of vector candidates, read from the store without consulting the lookup TTL.

        For the Tier 2 prompt: search supplies ranked names, and only a current definition of the namespace (a deleted
        or just-published metric included) may supply prompt text. A namespace-agnostic definition never stands in
        for one the namespace does not have, and a read that fails raises, so the caller leaves the metrics out.
        """
        if not names or not _SAFE_NAMESPACE_RE.fullmatch(namespace):
            return {}
        if self._neptune is None:  # A seeded resolver has no external store.
            owned = self._snapshot.by_namespace.get(namespace.lower(), [])
            return {d.name: d for d in owned if d.name in names}
        values = "VALUES ?name { " + " ".join(json.dumps(n, ensure_ascii=False) for n in sorted(names)) + " }"
        graph = f"{self._graph_uri_prefix}{namespace}/{_GOVERNED_GRAPH_SEGMENT}"
        raw = f"{{ GRAPH <{graph}> {{ {values} {_METRIC_PATTERNS} }} BIND(<{graph}> AS ?g) }}"
        envelopes = governed_envelope_graph(namespace)
        raw += (
            f" UNION {{ GRAPH <{envelopes}> {{ {values} ?s <urn:{_URN_PREFIX}:vocab#governedName> ?name . "
            f"{_ENVELOPE_PATTERNS} }} BIND(<{envelopes}> AS ?g) }}"
        )
        async with asyncio.timeout(_INLINE_READ_TIMEOUT_S), self._read_slots:
            rows = await self._neptune.query(f"{_METRIC_SELECT} {raw} }}", max_results=_METRIC_QUERY_MAX_RESULTS)
        definitions = map(_admit_metric_definition, self._bindings_to_seed(rows))
        return {d.name: d for d in definitions if d is not None and d.namespace == namespace and d.name in names}

    async def definitions_named(self, name: str, namespace: str) -> list[MetricDefinition] | None:
        """``namespace``'s definitions named ``name`` (case-insensitively), from data read within LOOKUP_TTL_S.

        Like :meth:`match`, a stale namespace is read first and a miss reads it unless it was read within the
        TTL. None when no read within the TTL has landed (the read failed or is still running), so a caller
        never confirms a metric from older data.
        """
        if self.is_stale(namespace) or not self._named(name, namespace):
            await self._lazy_namespace_lookup(namespace)
        if self._neptune is not None and namespace and not self._landed_recently(namespace):
            return None
        return self._named(name, namespace)

    def _named(self, name: str, namespace: str) -> list[MetricDefinition]:
        return [d for d in self._snapshot.by_name.get(_fold(name), []) if d.namespace == namespace]

    def _landed_recently(self, namespace: str) -> bool:
        landed_at = max(self._full_refresh_at, self._namespace_landed_at.get(namespace, -math.inf))
        return self._clock() - landed_at < LOOKUP_TTL_S

    def is_fragment(self, metric_id: str) -> bool:
        """Whether a loaded metric is a parameterized (fragment) metric."""
        d = self._snapshot.by_id.get(metric_id)
        return d is not None and d.fragment is not None

    async def match(
        self, query: str, namespace: str, permitted: Permitted | None = None, *, compose_fragments: bool = False
    ) -> MetricMatch:
        """Resolve a query to a metric: exact name/synonym first, then fuzzy.

        Exact/synonym matches (confidence 1.0) take precedence and short-circuit.
        Only on an exact miss do we attempt a fuzzy near-miss (confidence < 1.0).
        A multi-metric exact match (match_count > 1) is returned as-is so the
        orchestrator can bypass Tier-1 — fuzzy is not attempted in that case.
        ``permitted`` (V1) leaves out every definition it rejects, as if it did not exist.
        """
        # Lazy-load guard: start() is kicked off fire-and-forget at init, so the
        # first request(s) on a fresh instance can race ahead of the initial
        # Neptune refresh and match against an EMPTY snapshot (Tier-1 false miss).
        # Block on a one-shot refresh before matching when we haven't loaded yet.
        # Keying on ``_loaded`` (not the index contents) is important: a namespace
        # with legitimately ZERO metrics leaves the index empty but sets
        # ``_loaded`` (see _refresh_from_neptune), so this no-ops thereafter
        # instead of hitting Neptune on every request. A FAILED refresh leaves
        # ``_loaded`` False, so it retries next time, until a full refresh or a
        # namespace read has succeeded (``_read_namespace`` sets it). This first
        # load is not bounded by ``_INLINE_READ_TIMEOUT_S``.
        if self._neptune is not None and not self._loaded:
            await self._refresh_from_neptune()
        read_before_match = self.is_stale(namespace)
        if read_before_match:
            await self._lazy_namespace_lookup(namespace)

        exact = self.exact_name_synonym_match(query, namespace, permitted)
        if exact.found:
            # Covers multi-metric too: match_count > 1 always has found=True.
            # Returned as-is so the orchestrator can bypass Tier-1; fuzzy is
            # not attempted.
            return exact
        fuzzy = self.fuzzy_match(query, namespace, permitted, compose_fragments=compose_fragments)
        if fuzzy.found:
            return fuzzy

        # Lazy on-miss fill: a miss can mean "metric published since the last
        # refresh". Read this namespace from Neptune, persist it into the cache,
        # and retry once. A genuine "no such metric" miss reads Neptune at most
        # once per namespace per LOOKUP_TTL_S, not on every request. A namespace
        # already read (or waited on) above is not waited on twice.
        if not read_before_match and await self._lazy_namespace_lookup(namespace):
            exact = self.exact_name_synonym_match(query, namespace, permitted)
            if exact.found:
                return exact
            return self.fuzzy_match(query, namespace, permitted, compose_fragments=compose_fragments)
        return fuzzy

    async def ensure_namespace_loaded(self, namespace: str) -> None:
        """Read ``namespace``'s metrics from Neptune when its cache is stale, before they are read.

        The fragment path reads the snapshot directly (no name match to miss on), so without
        this it composed against a stale snapshot until the legacy match's miss happened to
        fill it — the first question after metrics were created declined. A no-op while the
        namespace was read within LOOKUP_TTL_S (the same guard the lazy miss path uses).
        """
        if self._neptune is not None and not self._loaded:
            await self._refresh_from_neptune()
        if self.is_stale(namespace):
            await self._lazy_namespace_lookup(namespace)

    def known_without_sparql_metrics(self, namespace: str) -> bool:
        """Whether ``namespace`` is known, from a read within ``LOOKUP_TTL_S``, to hold no SPARQL metric.

        In-memory only, never a read: True only when ``match`` would itself read nothing for the namespace (it was
        read recently) and that read found no SPARQL metric, so a SPARQL-only match can be skipped unchanged.
        """
        if self._neptune is not None and not (
            self._loaded and self._read_recently(namespace) and namespace not in self._lazy_reads
        ):
            return False  # match would read it (or a read is in flight): it may find a SPARQL metric
        defns = self._snapshot.by_namespace.get(namespace.lower(), [])
        return not any(d.query_language == QUERY_LANGUAGE_SPARQL for d in defns)

    def is_stale(self, namespace: str) -> bool:
        """True when neither a full refresh nor a namespace read is within LOOKUP_TTL_S.

        Public so the Tier 1 preflight gate can tell an empty index that is fresh (the namespace has no governed
        metrics: SKIP) from one that is stale (``match`` would re-read the store and could still answer: ABSTAIN).
        """
        if self._neptune is None or not namespace:
            return False
        read_at = max(self._full_refresh_at, self._namespace_read_at.get(namespace, -math.inf))
        return self._clock() - read_at >= LOOKUP_TTL_S

    def _read_recently(self, namespace: str) -> bool:
        return self._clock() - self._namespace_read_at.get(namespace, -math.inf) < LOOKUP_TTL_S

    async def _lazy_namespace_lookup(self, namespace: str) -> bool:
        """Re-read ``namespace``'s metrics from Neptune and replace them in the cache.

        Returns True when a read finished in time and found metrics (so the caller
        should retry the match), and False when it was skipped (no client, or this
        namespace was read within LOOKUP_TTL_S), found none, failed, or is still
        running after ``_INLINE_READ_TIMEOUT_S``. Concurrent requests for a namespace
        await the same in-flight read. Keyed by the namespace exactly as spelled,
        because the read's graph is named by the exact spelling. A namespace that
        isn't safe to put in a graph IRI is never read.

        The read is stamped when it starts, on purpose: a failed or slow read keeps
        serving the cache and is retried only after another TTL, so a struggling
        Neptune isn't queried on every request. A metric created during a failed
        read can therefore take up to two TTLs to appear.
        """
        if self._neptune is None or not _SAFE_NAMESPACE_RE.match(namespace):
            return False
        read = self._lazy_reads.get(namespace)
        if read is None:
            if self._read_recently(namespace):
                return False
            issued_at = self._clock()
            self._namespace_read_at[namespace] = issued_at
            read = asyncio.create_task(self._read_namespace(namespace, issued_at))
            self._lazy_reads[namespace] = read
            read.add_done_callback(lambda done: self._lazy_read_done(namespace, done))
        try:
            return await asyncio.wait_for(asyncio.shield(read), timeout=_INLINE_READ_TIMEOUT_S)
        except TimeoutError:
            logger.warning("metric_resolver_lazy_lookup_slow", namespace=namespace, timeout_s=_INLINE_READ_TIMEOUT_S)
            return False

    def _lazy_read_done(self, namespace: str, read: asyncio.Task[bool]) -> None:
        if self._lazy_reads.get(namespace) is read:
            del self._lazy_reads[namespace]

    async def _read_namespace(self, namespace: str, issued_at: float) -> bool:
        try:
            async with self._read_slots:
                bindings = await self._neptune.query(
                    _metric_list_sparql(self._graph_uri_template, namespace=namespace),
                    max_results=_METRIC_QUERY_MAX_RESULTS,
                )
        except Exception as exc:
            logger.warning(
                "metric_resolver_lazy_lookup_failed",
                namespace=namespace,
                error=str(exc),
                error_type=type(exc).__name__,
                exc_info=True,
            )
            return False
        if self._full_refresh_at > issued_at:
            # A full refresh issued after this read already holds newer data.
            logger.info("metric_resolver_lazy_lookup_superseded", namespace=namespace)
            return False
        try:
            items = [i for i in self._bindings_to_seed(bindings) if i.get("namespace", "") == namespace]
            self._replace_namespace_items(namespace, items)
        except Exception:
            logger.exception("metric_resolver_lazy_index_rebuild_failed", namespace=namespace)
            return False
        self._namespace_landed_at[namespace] = issued_at
        self._loaded = True
        logger.info("metric_resolver_lazy_namespace_filled", namespace=namespace, metric_count=len(items))
        return bool(items)

    def _replace_namespace_items(self, namespace: str, items: list[MetricSeedItem]) -> None:
        """Swap in one namespace's metrics; rebuild the index only when they changed.

        Only items under exactly ``namespace`` are replaced: the read is scoped to
        that spelling, so a cached item under another casing is not dropped.
        """
        current = {mid: item for mid, item in self._seed_by_id.items() if item.get("namespace", "") == namespace}
        if current == {item.get("metric_id", ""): item for item in items}:
            return
        previous = self._seed_by_id
        self._seed_by_id = {mid: item for mid, item in previous.items() if mid not in current}
        try:
            self._build_indexes(items, replace=False)
        except Exception:
            # Keep the cache and its index in step: a bad read changes neither.
            self._seed_by_id = previous
            raise
