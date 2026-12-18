# Query Routing Architecture

The serve layer uses a three-tier resolution system. The live path is a
**sequential fall-through** in `Orchestrator.resolve()`: each tier attempts to
answer and, if it produces no usable result, control falls through to the next.
Two deterministic, fail-open **capability pruners** run ahead of the tiers to skip
work that provably cannot contribute (see *Tier pruning* below); they never change
an answer, only which tiers run. Similarity score is not used to pick a tier.

## Tier Overview

| Tier | Strategy | Relative Latency | When Used |
|------|----------|------------------|-----------|
| Tier 1 | Governed metric resolution: a fragment metric call, or one raw-SQL metric | Fast | A fragment call the checks confirm, or an exact raw-SQL metric name/synonym match |
| Tier 2 | Ontology-guided NL-to-SPARQL / NL-to-SQL | Medium | Query resolvable over **R2RML-mapped** ontology classes (unmapped classes are excluded — see note below) |
| Tier 3 | LLM-powered synthesis (RAG over documents + graph) | Slow | Fallback when Tier 1/2 produce nothing |

> **Mapped-only constraint (Tier 2):** the structured-query context is filtered
> to **R2RML-mapped** classes — those backed by a real SQL table (marked
> `coa:isMapped` from the R2RML at deploy, and at ingest). Unmapped classes
> (document/unstructured-induced, foundational) are excluded so the translator
> never authors a query over a class with no backing table. A property that no
> mapping maps although one of its domains, or for a relationship one of its
> ranges, is mapped (for example one added in the Ontology designer) is marked
> `coa:isMapped false` and left out the same way. Both writers are still told the
> marked properties and the unmapped classes of the namespace's induced ontologies
> that hang off the mapped schema (never those of a foundational one; *Tier 2
> retrieval* says which), as terms the schema does not hold, and decline a question
> about one instead of answering it with a stand-in, so it goes on to Tier 3. A
> namespace with zero mapped classes routes to Tier 2 on a class vector hit but
> resolves no context, so it silently falls back to Tier 3 (surfaced via the
> `tbox_context_no_mapped_classes` log). The `coa:isMapped false` property marker
> comes from the R2RML, which maps no class of a graph source, so the native
> `nl_to_sparql` writer still gets such a property on a graph source's classes, and
> its validation does not refuse a query that names it.

## Routing Decision Flow

```
                        ┌─────────────────┐
                        │  Inbound Query   │
                        └────────┬────────┘
                                 │
                        ┌────────▼─────────┐
                        │ tierOverride /    │──set──► Honor caller intent
                        │ explicit strategy │        (no pruning)
                        └────────┬─────────┘
                                 │ automatic path
                        ┌────────▼─────────┐
                        │ Source-composition │  skip Tier 1+2 if no structured
                        │ gating (per-ns)    │  source (DATABASE or RDF_SPARQL); skip Tier 3 vector
                        └────────┬─────────┘  search if no DOCUMENTS source
                                 │
                        ┌────────▼─────────┐
                        │ Unmapped-classes  │  mixed namespaces only: skip Tier 2
                        │ pruning (per-query)│  if this query's top-k classes are
                        └────────┬─────────┘  all unmapped
                                 │
                    Tier 1  ──►  Tier 2  ──►  Tier 3   (sequential fall-through)
```

## Tier 1

Graph Tier 1 (`_run_graph_tier1`, `tier1/graph/`) runs first, on a namespace with an `RDF_SPARQL` source and only
when `SERVE_GRAPH_TIER1` is on and `METRIC_SERVICE_LAMBDA_ARN` names the metric API function that answers EvaluateMetrics: it binds the question to one EvaluateMetrics call over the graph catalog, with the caller's
token and grant, and only an answer from the route claims the question. A decline falls through to the SQL steps (a
graph-only namespace has none) and to Tier 2. It reads English labels only (`tier1/graph/lexicon_en.py`), and is
skipped, with the reason in `t1.graph_match`, when the request carries no caller token, the namespace's preferred label
language is not English, or the evaluate catalog can't be read (`GraphTier1.resolve`).

`Orchestrator._run_tier1` then tries, in order:

1. **The fragment path, deterministic** (`_run_tier1_fragment`). Over the namespace's fragment metrics the caller's grant permits, the spaCy matcher (`tier1/matcher/spacy/`) reads the question into a `ResolvedCall` (values, conditions, negation, numbers and ranges, a count or grouping), and the composer (`tier1/fragment_serve.py`, `tier1/composer/`) turns it into SQL. A fragment metric is read from its governed envelope, in the namespace's envelope graph (`urn:coa:{ns}:governed`), by the same `MetricResolver` read that loads the raw-SQL metrics. The matcher reads only the closed-class word lists in `tier1/lexicon/en/`, and declines a word it can't read rather than skipping it: an adverb, auxiliary, adposition, interjection or indefinite pronoun no list names ("hardly", "might", "nobody"). Two lists are read only to decline: `negating_words` (28 words, such as "none": a stored value that is one of them declines) and `unread_wording` (92 entries that change a fact in a way no condition expresses, such as "hardly"). It is skipped when the request carries `options.dimensions`, or when the question exactly names a raw-SQL metric.
2. **The raw-SQL path** (`_run_tier1_metric`): the single-metric match below.
3. **The fragment path, LLM matcher** (`CascadeMatcher.fallback`), only when both missed and every deterministic stage declined non-finally (`_CoreDeclines`). The model proposes an intent and the grounder (`tier1/matcher/llm/grounder.py`) confirms it against the catalog and the value index; anything it cannot confirm declines.

The fragment path (steps 1 and 3), and with it the value index it reads, is skipped when the namespace's preferred label
language has no lexicon (only English has one): it logs `tier1_fragment_language_unsupported`, and the question goes
on to the single-metric match.

When graph Tier 1 declined but recognised segments, the deterministic declines are closed (`core.close`), so step 3,
the LLM matcher, does not run, even in `cascade` mode.

A decline at every step falls through to Tier 2, then Tier 3. The matcher mode is `TIER1_MATCHER_MODE`: `cascade` by default (spaCy, then the LLM matcher for what spaCy declines), or `spacy`, a Tier 1 with no model call. The serve stack sets it from the `serve_tier1_llm_matcher` context value (on by default).

## Metric Resolver (Tier 1, raw-SQL path)

The `MetricResolver` maintains in-memory indexes built from the ontology definition store:

- **by_id** — metric ID to definition
- **by_name** — normalized metric name to ID (case-insensitive)
- **by_synonym** — normalized synonym to ID (case-insensitive)

Matching is exact (after normalization). The resolver returns a `MetricMatch` with the matched metric definition and a `match_count` indicating how many distinct metrics were referenced in the query. A `match_count > 1` (multi-metric) query bypasses Tier 1's deterministic single-metric path and falls through.

### Residual-qualifier gate

The raw-SQL path executes a matched metric's SQL **verbatim** — it parses no filter, grouping, or time window out of the natural language. A match is therefore only usable if it consumed the whole question. After a name/synonym hit the resolver strips the matched spans plus a closed stop-word list (`tier1/stopwords/`, per-language) and returns whatever is left as `MetricMatch.residual`. A non-empty residual means Tier 1 would answer a *broader* question than the one asked, at confidence 1.0, with nothing marking the drop — so the orchestrator declines and falls through to Tier 2, which can express predicates.

The gate is a deliberately closed stop-word list rather than an LLM or POS tagger: the raw-SQL path's value is being deterministic and sub-millisecond. An unlisted-but-harmless word costs a fall-through to Tier 2 (slower, still correct), which is strictly safer than a silent wrong answer.

Two request-level exemptions skip the gate (`Orchestrator._unhandled_qualifier`): `options.dimensions` (the supported out-of-band filter channel, so the qualifier was already expressed) and `options.tierOverride == 1` (an explicit instruction to answer from the metric path).

### Forwarding a declined definition to Tier 2

Declining is **not** discarding. When the gate fires, the orchestrator builds a `DeclinedMetricContext` (`tier1/metric_resolver.py`) from the match and threads it into Tier 2 via `StrategyContext.declined_metric`. It carries the metric's `sql_template`, `description`, `dimensions`, and the `unhandled_qualifier` that tripped the gate. `NLtoSQLStrategy` renders it through `DeclinedMetricContext.prompt_block` and passes it to `SQLGenerator.generate(governed_metric=...)`, which emits it as a dedicated **first-party** prompt section instructing the writer to extend the governed formula rather than compose a replacement.

Design notes that are easy to get wrong when touching this path:

- **Not routed through `evidence`.** That parameter is labelled `<user_context>` "treat as untrusted" and truncated to 500 chars by default (the deep-reasoning `sqlWithEvidence` option raises it internally to at most 20,000 for the document evidence it adds). A governed metric is first-party and must be neither discounted by the label nor clipped by the cap, so it gets its own block, placed ahead of the untrusted one.
- **Only a residual decline forwards a definition.** A miss, a multi-metric bypass, and a Tier-1 *execution* failure all forward `None`. `_run_tier1` returns `tuple[InvokeResponse | None, DeclinedMetricContext | None]` to make that explicit at every exit.
- **`StrategyContext` is rebuilt field-by-field in `_resolve_parallel`.** Any new field must be copied there or the parallel path silently loses what the sequential path gets. `declined_metric` is a frozen dataclass, so sharing the reference is race-free.
- **No namespace-name special case.** The namespace's own name survives as residual like any other token (e.g. `"How many open claims does AnyCompany have?"` leaves `anycompany`). Consuming it would assume the token names the whole dataset rather than filtering it, which the gate cannot verify — it has no schema. Tier 2 does, and receives the token alongside the formula, so the decision is made where the information is.

The `t1.metric_match` trace step reports `governedDefinitionForwarded` (bool) alongside `unhandledQualifier` and `matchedText`, so whether the definition reached Tier 2 is answerable from the trace without reading Tier-2's prompt.

Graph Tier 1 records its own step, `t1.graph_match` (`tier1/graph/route.py`), with one of three statuses:

| Status | Detail |
|---|---|
| `success` | `call` (the EvaluateMetrics call it bound), `spans` (the question's spans it read), `segments` (the segment names in the call) |
| `declined` | `reason`, `recognised` (the segment names it recognised), `governedDefinitionForwarded`, and `code` for a named grouping decline |
| `skipped` | `reason`: no caller token, the namespace language, or the catalog unavailable |

Here `governedDefinitionForwarded` is true when the decline recognised segments: their definitions (parameters,
presets and SPARQL pattern) become a `DeclinedMetricContext`, which Tier 2 gets unless a SQL step's own decline takes
its place.

## Tier 2 retrieval

Tier 2 embeds the query (via Bedrock Cohere Embed v4) and does a k-NN search over the
`semantic_entities_{namespace_short_id}` OpenSearch index to select the relevant
ontology classes/properties for the NL→SQL/SPARQL prompt. The generated SQL/SPARQL
is then translated (Ontop VKG) and executed. Tier 2 produces a result only over
**R2RML-mapped** classes (those carrying a `data_source_id`); a query whose
retrieved classes are all unmapped cannot yield SQL and falls through to Tier 3.

A strategy result does not end Tier 2 when it cannot be an answer: a zero-row
result below confidence 0.3, or Ontop's no-mapping placeholder (`SELECT 1 AS
uselessVariable`, one dummy row at a confident score). Each records a
`t2.sql.failed` / `t2.vkg.failed` / `t2.sparql.failed` step (`reason` `empty_low_confidence` or
`degenerate_no_mapping`) and the chain moves on to the next strategy, then Tier 3.
The Ontop strategy tells the placeholder from its VKG translation, which reads no
table (`reads_no_table`), not from the SQL text: an `ASK` over a mapped class also
selects `uselessVariable`, from that class's table, and is an answer (a row for
yes, no row for no) on every option, `best` included. The strategy does not run the
placeholder: it returns the placeholder's one dummy row itself, before the SQL
firewall, which refuses a statement that reads no table to a caller without
`viewSource` and would otherwise end that caller's request with 403.
A pinned strategy (`ontop` or `nl_to_sql`) has no next strategy: the question goes
on to Tier 3. When Tier 3 does not run either (`tierOverride` 2, or 1 with an
explicit `strategy`), a sequential option (`nl_to_sql_first`, the default,
`ontop_first` or `ontop`) returns the placeholder as the Tier 2 answer if no later
strategy answered, as before this check, so a caller pinned to `ontop` still finds
`uselessVariable` in `queryUsed`; from the last strategy it records no failed step.
When the chain includes `nl_to_sparql` (a namespace with an `RDF_SPARQL` source, or
the strategy pinned), an answer with rows below 0.3 does
not end it either: it records the same failed step with `reason` `low_confidence`, and
the best such answer is returned when no later strategy answers, before the
placeholder, which then records its `degenerate_no_mapping` step. Unless Tier 2 is
pinned (`tierOverride` 2), the orchestrator's 0.3 floor then drops it; a refusal row is
kept as described below.
Under `tierOverride` 1 the placeholder must still clear the 0.3 confidence floor the
orchestrator applies to every Tier 2 answer there. `best` never returns the
placeholder. A question left with no answer gets no result (404).
A refusal row does end the chain, except one below 0.3 in a chain that includes
`nl_to_sparql`: that one is kept like any other answer with rows, and a later strategy's
answer beats it. The writers' system rules ask for one instead of a number
read from another entity's column or from the nearest period: a bare
`SELECT 'NOT_ANSWERABLE_FIELD: ...' AS answer` for a measure no column holds, or
`'NOT_ANSWERABLE_RANGE: ...'` for a period outside the data range a table's description
states (the Ontop strategy turns the SPARQL writer's `BIND` refusal into the same row
without running the VKG). `tier2/strategy.py:not_answerable_kind` reads it (one row,
one `answer` cell, that bare statement). Under `best` another strategy's real answer
beats it. The orchestrator's Tier-2 gate keeps a RANGE row whatever its confidence,
and a FIELD row only when the namespace has no unstructured source (an unknown source
composition counts as having one); otherwise the FIELD row falls through to Tier 3.
The Ontop strategy also stops, without a retry, when the VKG translated against
another ontology version than the one Neptune serves (`owl:versionInfo`, read at
most once a minute per namespace and read again before a mismatch is reported,
because the VKG can finish reloading within that minute): while the VKG reloads
after a deploy, or after a failed reload, its `t2.vkg.compile` step reports
`vkg_version_skew` with both versions and no SQL runs. A confirmed skew is kept
30 s per namespace: in that time the strategy records the same step and gives no
result before its vector search and LLM call, so Ontop answers again within 30 s
of the VKG loading the deployed version. Both sides must name a `vN`, so a
namespace from before versions is unaffected.

A question about a term the namespace has but no table maps is declined rather than
answered with a stand-in. Without this, the writers, which never saw such a term,
answered with whatever looked closest: every client for "the gold loyalty tier" (an
attribute added in the Ontology designer), a `lifetime_value > 10000` threshold for
"premium customers" (a designer subclass), the first order date for a sign-up date the
designer deleted. Both writers are now told the namespace's terms that no table maps
(`tier2/unmapped_terms.py`: one `UnmappedTermsReader` per process, a read kept for 60 s
per namespace and a failed one for 30 s, at most 3 s, at most 50 terms, classes under a
mapped parent and marked properties first): every attribute or relationship marked
`coa:isMapped false`, and every class of the namespace's induced ontologies
(`ontology_type` `induced`, so not a foundational or uploaded one) without
`coa:isMapped true` that hangs off the mapped schema (below a mapped class, at any
depth, or at either end of a marked property), is no parent or equivalent of a mapped
class, at any depth (structured queries answer it through the mapped class), and is not
named like a mapped class or like one of their attributes or relationships (a label, a
synonym, a table or column, or a mapped class's IRI local name split into words, ignoring
case, separators and English plurals: a class `Order` beside the table `orders`, or
`Status` beside the column `orders.status`, is the same thing). A class of a graph
source (`coa:queryBackend "RDF_SPARQL"`) has no table: a name like its own or like one
of its attributes or relationships keeps no class off the list, and the line of a marked
property leaves it out. A class found only in
documents, or one the designer added with no link to a mapped class, is not listed; a
class found in documents that grounding placed below a mapped class (an induction can
ground against the namespace's own ontology) is listed like a designer subclass. The
class and property reads run first; the names of the mapped classes and of their
columns and joins are read (up to 20,000 rows each, against 2,000 for the other reads)
only when there is a class to check. When the class read or a name read comes back at
its cap, no class is listed, since a row it left out could be the name that keeps a
class off the list; the marked properties are listed still. NL-to-SQL names their
classes by table, NL-to-SPARQL by label. The rule under the list: a question about one of
these terms, or about anything else the schema does not hold, gets `CANNOT_ANSWER` on the
reply's first line and no query, never a different table, column or filter that stands
in for it; a question the schema does answer is answered as usual. The rule also keeps
the decline apart from the refusal rows above, so that no question is offered both: a
listed term gets `CANNOT_ANSWER` even where a refusal row would apply (a listed measure,
or a period outside the data), and anything else a refusal row covers keeps its row, a
measure no column holds or a period outside a stated data range. A reply declines when
it starts with `CANNOT_ANSWER`, when its first code block does, or when it has no code
block and says it. A decline (on NL-to-SQL's first shot or its correction, which is told
the same terms; on NL-to-SPARQL before validation, so no validation retry runs) ends that
strategy with a `StrategyDeclined`: its `t2.sql.generate` step is `skipped` with the
detail `cannot_answer` (`{correction_shot, error: cannot_answer}` on a correction), or its
`t2.vkg.translate` step is, and the chain records `t2.sql.failed` / `t2.vkg.failed` with
`reason` `cannot_answer` and moves on to the next strategy, then Tier 3, as for no result
(`best` records it when no strategy answered). Two declines end otherwise: a correction
asked for because a clean first shot returned zero rows keeps that empty result (a
zero-row result is never downgraded to a miss), and a decline on Ontop's VKG retry is a
plain no result that only its `t2.vkg.retry` step records (`reason` `cannot_answer`).
Pinned with `tierOverride` 2, a declined question gets no result (404). A namespace
without class markers lists nothing, and neither does one without designer edits in
which grounding placed no document class below a mapped class (its read is two queries
that come back empty); with nothing to list both prompts are byte-identical to before,
and a reply is read as a decline only when its prompt listed terms. A deleted term is
not in the graph, so it is not listed; the rule's "anything else the schema does not
hold" is what covers it, when something else is listed, and a deleted measure gets the
`NOT_ANSWERABLE_FIELD` row whether or not anything is listed. The `deep-reasoning` strategy is
not told these terms: its `generate_sql` tool writes SQL as before. TranslateSPARQL uses
the same NL-to-SPARQL writer, so a question it declines gets 400 `QueryTranslationError`
("Could not generate SPARQL for this query").

This is decided in the prompts, not by the unmapped-classes pruning below, for three
reasons: the pruner runs only on the automatic path (a question pinned to Tier 2 or to a
strategy never reaches it), it sees classes only (AOSS stamps provenance on class
documents, not on attributes or relationships, and a deleted term has no document), and
skipping Tier 2 when an unmapped class merely ranks first by some margin would rest on a
similarity threshold rather than on proof, which its fail-open contract rules out.

## Tier pruning (deterministic, fail-open)

Two pruners run on the automatic path (skipped when a `tierOverride` or explicit
`options.strategy` is set) to avoid running a tier that provably cannot contribute.
Both fail **open** — any uncertainty runs the tier.

- **Source-composition gating (per-namespace):** from the namespace's registered
  source types — no structured source (neither DATABASE nor RDF_SPARQL) → skip
  Tier 1 + Tier 2; a graph-only namespace keeps Tier 1 only where graph Tier 1 is
  configured, for graph Tier 1 alone, and otherwise skips it; no DOCUMENTS source → skip Tier 3's vector sub-step. Emits a `routing.select` trace step with
  `gating: "source_composition"`.
- **Unmapped-classes pruning (per-query, MIXED namespaces only):** for a mixed
  namespace (which per-namespace gating cannot rule out), if the query's top-k
  retrieved ontology classes are **all unmapped** (no `data_source_id`) — and the
  namespace does stamp provenance somewhere (positive-evidence guard) — Tier 2 is
  skipped. Emits `routing.select` with `gating: "unmapped_classes"`. Off via
  `SERVE_TIER2_SKIP_MODE=off`.

## Configuration

| Option | Source | Description |
|--------|--------|-------------|
| `tierOverride` | Request `options` field | Force routing to a specific tier (1, 2, or 3); disables pruning |
| `strategy` | Request `options` field | Pin a Tier-2 strategy (`best`/`ontop`/`nl_to_sql`/`ontop_first`/`nl_to_sql_first` default/`deep-reasoning`); disables per-query pruning. `deep-reasoning` is opt-in only — a Strands tool-use agent, never part of an automatic or fallback chain; `agentic` is the deprecated pre-rename spelling and is still accepted. Distinct from `options.mode="deep-reasoning"`, which replaces the whole tier cascade with the Tier-3 loop. See the strategy table in [../README.md](../README.md#query-routing). |
| `SERVE_GRAPH_TIER1` | Environment variable | Graph Tier 1: on for `1`, `true`, `on` or `yes` (case-insensitive); anything else, or unset, keeps it off. Set from the `serve_graph_tier1` context value |
| `METRIC_SERVICE_LAMBDA_ARN` | Environment variable | The metric API function serve invokes directly, with the caller's own identity, for structured requests and governed and graph Tier 1 (its EvaluateMetrics, CompileMetrics and catalog routes). Unset: structured requests are not read and graph Tier 1 stays off (it logs `graph_tier1_unavailable`). Serve builds the call's authorizer context from the validated token and checks `readMetric` itself; with `SCL_DISABLE_CEDAR` the client is not built. Set by the CDK and Terraform deploys |
| `SERVE_TIER1_ROUTE_SECONDS` | Environment variable | The most one governed Tier 1 call may take (default `130`, within the function's `METRIC_MCP_BUDGET_S`); the request's remaining time shortens it |
| `SERVE_TIER2_SKIP_MODE` | Environment variable | `aoss` (default, on for mixed namespaces) or `off` to disable unmapped-classes pruning |
| `TIER3_STRATEGY` | Environment variable | Tier 3 retrieval strategy: `lexical-baseline` (**default**), `hand-rolled`, or `deep-reasoning` (the multi-step reasoning loop as the deployment default). `agentic` is the deprecated spelling of `deep-reasoning` and is still accepted with a warning. |
| `LEXICAL_RETRIEVER_STRATEGY` | Environment variable | Deployment-default graphrag retriever strategy, applied only under `TIER3_STRATEGY=lexical-baseline`: `topic_beam` (**default**), `chunk_based_semantic`, or `traversal`. Invalid values log `invalid_lexical_retriever_strategy` and fall back to `chunk_based_semantic`. |
| `retrieverStrategy` | Request `options` field | Per-request graphrag strategy; engages graphrag on-demand on any deployment (wins over `LEXICAL_RETRIEVER_STRATEGY`). An unknown value is rejected with a 400 `ValidationError`. |

## Tier 3 Retrieval Strategies

Tier 3 supports two retrieval strategies, selected via the `TIER3_STRATEGY` environment variable:

- **`lexical-baseline`** (default): Uses the graphrag-toolkit's built-in retrievers against the lexical knowledge graph that `kg-build` produces — the same graph the unstructured document ingestion pipeline writes to. The deployment-default sub-strategy is `topic_beam` (strongest single-shot on the SEC-10-Q benchmark: 45.13% strict vs 34.36% for hand-rolled, 195 questions). The published ontology graph (`urn:coa:{namespace}:published`) is not consulted.

- **`hand-rolled`**: Uses VectorRetriever (OpenSearch k-NN on `chunk_{ns}` index) + GraphTraverser (Neptune SPARQL 1-2 hop traversal).

### Selectable graphrag retriever strategy

The graphrag retrieval approach is selectable from a named set (single source of truth: `lexical/strategies.py`):

| Strategy | Engine family | Notes |
|----------|---------------|-------|
| `topic_beam` | `for_semantic_guided_search` | **The `lexical-baseline` deployment default** (`LEXICAL_RETRIEVER_STRATEGY`). Strongest single-shot on the SEC-10-Q benchmark. |
| `chunk_based_semantic` | `for_traversal_based_search` | Fast traversal-based search; the safety fallback when an invalid strategy is configured. |
| `traversal` | `for_traversal_based_search` | A weighted set (ChunkBasedSearch@1.0 + EntityNetworkSearch@1.0 + TopicBasedSearch@0.5). |

The lexical retriever is built on every deployment (when the Neptune + OpenSearch endpoints are set), so a request can engage graphrag **on-demand** by passing `options.retrieverStrategy`, regardless of `TIER3_STRATEGY`. The strategy is resolved once per request with precedence **request > deployment default**:

- **Per-request override** — `options.retrieverStrategy`, validated at the model layer so an unknown value returns a **400**. When present it engages graphrag with that strategy on any deployment. Absence is valid.
- **Deployment default** — `LEXICAL_RETRIEVER_STRATEGY` env var (`ServiceConfig.lexical_retriever_strategy`, default `topic_beam`), applied **only when `TIER3_STRATEGY=lexical-baseline`**. An invalid value warns (`invalid_lexical_retriever_strategy`) and falls back to `chunk_based_semantic`. Under `hand-rolled` there is no deployment default, so a request with no `retrieverStrategy` runs the hand-rolled path.

Resolution by deployment:

| `TIER3_STRATEGY` | no `retrieverStrategy` | `retrieverStrategy` passed |
|------------------|------------------------|----------------------------|
| `lexical-baseline` (default) | graphrag with `LEXICAL_RETRIEVER_STRATEGY` (`topic_beam`) | graphrag with that strategy |
| `hand-rolled` | hand-rolled (vector + graph) | graphrag with that strategy |

The resolved strategy name is recorded in the trace / response metadata. When graphrag is engaged with no explicit strategy (the `lexical-baseline` default), it is `topic_beam`.

### Backend-aware store URIs

The lexical retriever derives its graph-store URI from the `NEPTUNE_ENDPOINT` shape: a Neptune Database (NDB) endpoint yields `neptune-db://{host}:8182`, while a Neptune Analytics (NA) endpoint (`g-…`, `neptune-graph://…`, or an NA host) yields `neptune-graph://g-{id}`. The vector store is `aoss://{opensearch_endpoint}`.

### Namespace → tenant contract

`BaselineLexicalRetriever` derives `tenant_id = to_graphrag_tenant_id(namespace)` and passes it to the toolkit factory — the same function `kg-build` uses at ingestion. The derived tenant **must match the value kg-build wrote**, or retrieval targets a non-existent partition and returns zero documents. This namespace→tenant derivation is the production default and is unchanged.

An eval-only `tenant_id_override` constructor seam (sentinel `DEFAULT_TENANT_OVERRIDE`) can force reads under the graphrag-toolkit default tenant; it is used only by the eval/integ harness (which reads a toolkit-built graph) and is **not** wired into `build_lexical_retriever` or the request path — it cannot be reached from an invoke request.
