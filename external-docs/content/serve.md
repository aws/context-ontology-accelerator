# Serve

The Serve layer is how users and AI agents query Context Ontology Accelerator. It orchestrates across multiple resolution strategies to answer natural language questions using your semantic context — metrics, ontologies, knowledge graphs, and source data.

!!! tip "Full request/response schemas"
    For the complete request/response schema for every Serve endpoint below,
    see the **[API Reference](#/api-reference)** (Data Layer (Serve) API) —
    it's generated directly from the API contract and always current.

## Query Interfaces

### Playground (Web App)

The built-in Playground provides an interactive chat interface:

1. Navigate to **Playground** in the web app
2. Select a namespace
3. Ask questions in natural language

The Playground streams responses in real-time via SSE (Server-Sent Events), showing:

- **Resolution steps**: which strategy is being tried
- **Generated SQL**: the query produced for your data
- **Results**: tables, summaries, or explanations
- **Conversation history**: multi-turn context within a session

### REST API

`POST /namespaces/{namespaceId}/query` with a natural-language `query` and
optional members alongside it in the same JSON body (top-level fields) — see
**Query** in the [API Reference](#/api-reference) for the full request/response
schema. A member with the wrong type or outside its documented range is
rejected with `400` rather than clamped or ignored.

The body may also carry
an `options` object holding any of the members below. They are merged with the
top-level members, and a top-level member that is set and not `null` wins over
the same member inside `options`. An `options` value that is not an object is
rejected with `400`, and other members inside `options` are ignored.

Options:
- `execute` — set `false` for a preview of a structured metric call or a question
  pinned to Tier 1. A structured call uses CompileMetrics with the caller’s token.
  Previews return no rows and set `metadata.preview` to `"first-generated"`.
  With `includeDebugInfo`, `viewSource` permits the SQL artifact and `viewOntology`
  permits the SPARQL artifact. Other tiers keep their existing execution behavior.
- `tierOverride` — force a specific resolution tier (integer 1–3)
- `mode` — an omitted mode or `standard` lets serve route the request
  automatically; `deep-reasoning` pins the Deep Reasoning loop and bypasses the
  router. Only an explicit mode is a pin: an omitted mode is routed on every
  deployment, also one that sets `TIER3_STRATEGY=deep-reasoning` (see
  [Automatic routing and `mode`](#automatic-routing-and-mode))
- `strategy` — choose which Tier-2 engine answers a structured query (see below)
- `maxResults` — limit result rows (1–10000)
- Sessions are not part of the REST API: `sessionId` and `startSession` are read
  only by the streaming endpoint and the MCP `query` tool, so a REST response's
  `sessionId` is always `null`
- `includeSupporting` — include supporting context in the response
- `includeDebugInfo` — request the generated `queryUsed` (SQL) and
  `sparqlGenerated` fields in the response. ⚠️ Security: these fields expose
  internal schema, so each is gated independently by exactly the schema it
  reveals — the **SQL** (`queryUsed`, table/column names) on `viewSource`, the
  **SPARQL** (`sparqlGenerated`, ontology class/property names) on
  `viewOntology`. A caller holding a right sees that artifact; a schema-blind
  `data-analyst` (holding neither) sees neither. For a caller lacking a right
  the field is omitted — enforcement is fail-closed and per-artifact. See
  [Schema-blind callers](#schema-blind-callers) for everything else such a
  caller sees differently. The Playground always requests them, so every role
  holding the right sees the SQL/SPARQL under **Compiled artifacts** by default
  and a `data-analyst` never does. The MCP `query` tool does the same: its
  `includeDebugInfo` parameter defaults to `true` (a `null` value also means
  the default) and goes through the same serve check. Send `false` to leave
  both fields out. REST and streaming requests default to `false`.
- `includeLlmUsage` — include provider-reported text-LLM token usage in
  `result.llmUsage`. Usage is grouped by exact model ID so an external
  reporting layer can apply its own versioned prices. It contains no prompts,
  answers, credentials, or per-call traces. When enabled, an error response
  may instead include top-level `llmUsage` containing usage recorded before
  the failure. In either response, `complete: false` means at least one known
  LLM call was not fully accounted, so the reported totals may be partial.
  **Off by default.**
- `nameCatalog` — a boolean that turns on broader checks of the names a
  question uses against the labels stored in the graph source, for NL→SPARQL
  (`strategy: "nl_to_sparql"`, below). Without it, a name is checked only for
  an exact stored match. With it, NL→SPARQL also reads the class's stored
  labels, so it can correct a misspelling, an abbreviation or a partial name.
  These checks help write the query; they do not change which rows a valid
  query returns.
  **Off by default.** An explicit `false` turns the checks off even where the
  deployment turns them on by default. The MCP `query` tool takes the same
  `nameCatalog` parameter.
- `dimensions` — dimension filters, a list of up to 100 `{name, value}`
  objects (`name` 1–256 characters and unique case-insensitively, `value` up
  to 4000 characters, `operator` only `=`)
- `timeoutMs` — cap the server-side resolution budget for this request, an
  integer from 1 to 29000. It can only *lower* the budget. Over REST the
  answer must also arrive within the REST deadline (about 28 s from when API
  Gateway passes the authorized request on, see below), so a larger value gives no extra
  time. A value outside that range is rejected with `400`.
- `allowClarification` — whether the response may be a follow-up question
  instead of an answer when the question has more than one meaning (see
  [Follow-up questions](#follow-up-questions)). A boolean, default `true`.
- `answersClarification` — marks the request as a reply to a follow-up:
  `{id}` or `{id, text}` (see [Follow-up questions](#follow-up-questions)).

A deployment whose serve is named the metric API function
(`METRIC_SERVICE_LAMBDA_ARN`, which the CDK and Terraform deploys always set; see
[Deploying](deploying.md#graph-tier-1-and-metric-refresh)) reads `structuredRequest` in a request body: an
EvaluateMetrics call (`entity`, `segments`, `metrics`, `groupBy`, `filters`; see
[Metrics → Evaluating Metrics Directly](metrics.md#evaluating-metrics-directly)) for the request's namespace. Serve
then answers no question: it sends the call unchanged to the metric API function, invoked with the caller's own
identity, and returns the route's answer, or its typed refusal, as a Tier 1 result. A value that is not an object is a
`400` `ValidationError` on `structuredRequest`, and a call with no caller token a `401`. Without the function
configured, the member is not read: the body is answered by the tiers as one without it. The Playground's structured
sample prompts use it.

> **⚠️ REST has a hard 29-second timeout.** The REST endpoint runs behind API
> Gateway, whose integration timeout is a fixed **29 s** (`timeoutInMillis: 29000`)
> that **cannot be raised**. The data layer stops waiting for the Context Manager
> about 1 s before that limit, counted from when the gateway calls the data layer
> after the authorizer has returned (so a data-layer cold start counts against it,
> the authorizer's time does not), so that its own error reaches you instead
> of the gateway's. A query that needs longer does not return over REST — it
> responds with `504`:
>
> ```json
> { "error": "rest_deadline_exceeded", "limitMs": 29000, "requestId": "<API Gateway request id>",
>   "message": "Query exceeded the 29s REST timeout ... use the streaming query endpoint ..." }
> ```
>
> `requestId` is API Gateway's id for the request, which the API access logs and the
> data-layer logs carry; serve's own request id doesn't come back when the call is cut.
>
> This is expected for long-running work — most commonly **Tier 3** knowledge
> synthesis, which routinely takes 20–90 s. The work may still be completing
> server-side; the error means only that it cannot be delivered within the REST
> budget, **not** that the service is down or the query is malformed. For those
> queries, use the **streaming endpoint** (below), which has a much larger budget.
> Fast structured lookups (Tier 1 / Tier 2 single-shot) usually finish well inside
> the REST deadline and are well suited to REST.

#### Follow-up questions

When a question has more than one meaning (for example "revenue" when the
namespace has both `gross_revenue` and `net_revenue`), the response asks which
one was meant instead of guessing. `result.clarification` holds the follow-up,
and `result.synthesizedAnswer` carries the same question and options as plain
text, so a client that ignores the field still shows it:

```json
{
  "tier": 0,
  "synthesizedAnswer": "Which revenue did you mean?\n\n1. Net revenue\n2. Gross revenue",
  "clarification": {
    "clarificationId": "clr_Xb2…",
    "question": "Which revenue did you mean?",
    "options": [
      { "id": "1", "label": "Net revenue", "query": "What was net revenue in Q3?" },
      { "id": "2", "label": "Gross revenue", "query": "What was gross revenue in Q3?" }
    ]
  }
}
```

A follow-up has two to five options; each `query` is the original question
reworded to that meaning. The question, labels and queries are written by a
model, so show them as plain text, not as Markdown or HTML (the prose in
`synthesizedAnswer` is already escaped for Markdown). To reply, send a new request with
`answersClarification`:

- **A chosen option:** `query` is the option's `query`, and
  `answersClarification` is `{ "id": "<clarificationId>" }`.
- **The user's own answer:** `query` is the original question, and
  `answersClarification` is `{ "id": "<clarificationId>", "text": "<answer>" }`
  (`text` 1–4000 characters; `id` 1–128 characters).

A reply is answered and never gets another follow-up. A typed answer is read
with the question: the question is reworded to the meaning the answer gives
(or, when it cannot be reworded, the answer is added to the question), that is
the question answered, and the answer says how it was read ("Answered as: …").
A chosen option that is still ambiguous is answered on its most likely
meaning, and the answer says which meaning it used. Serve keeps no state
between the two requests; the id only lets the client match a reply to its
question.

Callers with no person to answer a follow-up, such as benchmark runs,
scheduled jobs and autonomous agents, send `allowClarification: false`. An
ambiguous question is then answered on its most likely meaning, and the answer
says which meaning it used.

### Streaming (recommended for interactive query)

For interactive use — and for any query that may take more than a few seconds
(Tier 3 synthesis, multi-step retrieval) — use the **streaming** path rather than
the synchronous REST endpoint. It POSTs to the AgentCore Runtime `/invocations`
endpoint with SSE (Server-Sent Events) and carries a much larger resolution budget
(**200 s** by default, `resolve_timeout_s`), so it is not subject to the 29 s API
Gateway ceiling. It also streams resolution steps, generated SQL, and results as
they are produced instead of blocking for a single response. (A schema-blind
caller receives step names and timings only, and the answer arrives once, in the
final `done` event — see below.)

### Schema-blind callers

A caller without `viewSource` or `viewOntology` on the namespace — the built-in
`data-analyst` role — gets results, the synthesized answer and confidence, but no
schema. On REST, streaming and MCP:

- **Debug and context fields are empty.** `queryUsed`, `sparqlGenerated`,
  `sqlSources[].query`, `metadata.retrieved_tables` / `expanded_tables`,
  `graphContext` entities and trace step details are withheld for whichever right
  is missing. Trace steps keep their names and timings. On a compound or task
  answer each `sqlSources[].query` is blanked under the same `viewSource` gate as
  `queryUsed`, but the source's `id`, `kind` and (when present) `dataSourceId` are kept so the
  answer's `citations` still resolve to it.
- **The answer is not streamed token by token.** The redacted final answer arrives
  in the `done` event.
- **Identifiers are redacted from text.** Database-qualified table names from the
  executed SQL and ontology class/property IRIs from the generated SPARQL or the
  graph are replaced with `[redacted]` in the answer, in string values of result
  rows and in supporting content. In a result column built from text in the query
  itself (`SELECT COUNT(*), 'some text' FROM orders`, a `CASE` or `CONCAT` with a
  literal), bare table and column names the model was shown are also redacted, and
  so is any of them the answer repeats. Columns that hold stored data are left as
  they are. This is best-effort for text the model writes in its own words: a bare
  table or column name paraphrased by the model is not detected.
- **Some statements are refused with `403`.** A statement that reads no table
  (`SELECT 'a' UNION ALL SELECT 'b'`, a CTE over constants) or that returns only
  text constants (`SELECT 'customer_id' FROM orders`) can only echo schema names,
  so it is refused. Ask a data question instead.
- **Errors are generic.** An ambiguous-table or firewall refusal says the query was
  refused without naming tables or schemas.
- **Without `viewOntology`, no query console.** **RunSparqlQuery** (the Ontology
  designer's query console) is refused with `403`: it names the ontology's
  classes and properties.
- **Column names still appear** as result-row keys and in `metadata.columns`,
  because they label the data returned. Use a grant's `columnDenylist` to hide a
  column entirely.
- **Session history is re-scrubbed on replay** with the caller's current rights, so
  turns stored before a role change do not reveal schema.

This is the path the [Playground](#playground-web-app) uses, and the recommended
default for building interactive clients. Reserve the synchronous REST endpoint for
short, scriptable calls where a single blocking request is simpler and the work
reliably fits inside the REST deadline (about 28 s).

#### Selecting a Tier-2 engine — `strategy`

Tier 2 can answer a structured question three ways: through the **Ontop/VKG** semantic
path (SPARQL compiled against your R2RML mappings), through **NL→SQL**, or — for a
graph source — through **NL→SPARQL** (SPARQL run on the graph store itself). By default
it tries NL→SQL and falls back to the others. Setting `strategy` pins the choice, which
is how you compare engines or require one path.

Only the engines that fit the namespace's sources run: NL→SQL and Ontop need a SQL
source, NL→SPARQL needs an `RDF_SPARQL` graph source. A pinned value always runs.

| Value | Behaviour |
|---|---|
| `nl_to_sql_first` | NL→SQL, then NL→SPARQL, then Ontop. **The default when `strategy` is omitted.** |
| `ontop_first` | Ontop first, then the others |
| `ontop` | Ontop only — no fallback |
| `nl_to_sql` | NL→SQL only — no fallback |
| `nl_to_sparql` | NL→SPARQL only — no fallback |
| `best` | Run every engine that fits in parallel, return the highest-confidence answer |
| `deep-reasoning` | The bounded tool-use agent only; never reached as a fallback. Does not use `RDF_SPARQL` sources yet |

```json
{ "query": "how many products are there", "options": { "strategy": "ontop" } }
```

Notes:

- **Optional.** Omitting it behaves exactly as before this option existed.
- **Ignored unless the query resolves at Tier 2.** A question answered by a Tier-1
  metric or Tier-3 retrieval is unaffected.
- **An explicit value is never overridden** by automatic tier gating or per-query
  Tier-2 pruning — pinning an engine is treated as intent.
- **Orthogonal to `mode`.** `mode` decides whether serve routes the request
  automatically or the caller pins the Deep Reasoning loop; `strategy` decides
  which engine answers *within* Tier 2 whenever a structured query runs. Both
  were called "agentic" before the rebrand, so they are easy to confuse.
  `deep-reasoning` appears in both because it is the same engine reached two
  ways: `mode="deep-reasoning"` pins the whole request to the loop and returns a
  prose answer, while `strategy="deep-reasoning"` keeps metric routing and
  returns the agent's answer in Tier-2 row shape.
- An unrecognised value returns **400** listing the valid ones, rather than silently
  falling back to the default.
- `ontop` requires the namespace to have a deployed ontology version with table
  mappings that the VKG has loaded; without one the pinned engine fails rather
  than falling back.
- `nl_to_sparql` requires a verified graph source and an uploaded ontology whose
  classes name it. See [Tier 2 — NL-to-SPARQL](#tier-2-structured-query-nl-to-sparql).
- **A result that answers nothing does not end Tier 2 while something can run after
  it.** Ontop answers SPARQL that matches no mapping with a placeholder row
  (`SELECT 1 AS uselessVariable`), and a low-confidence query can return no rows.
  Either way the next engine in the chain runs, then Tier 3. A pinned engine has no
  next one, so the question goes on to Tier 3. With `tierOverride: 2` nothing runs
  after Tier 2. When no engine after Ontop answered, the placeholder row is then the
  answer (its one column is `uselessVariable`), except with `best`, which never
  returns it. The placeholder is the query that reads no table
  (`FROM (SELECT 1) AS tdummy`); serve does not run it, so this holds for a
  schema-blind caller too. An `ASK` (yes or no) question about a mapped class
  also selects `uselessVariable`, but from that class's table, and it is an answer:
  a row means yes, no row means no. When NL→SPARQL is in the chain (a namespace
  with a graph source, or `nl_to_sparql` pinned), an answer that has rows but a
  confidence below the Tier-2 threshold (`TIER2_CONFIDENCE_FLOOR`, default 0.3, see
  [Routing settings](#routing-settings)) does not end the chain either. The best such
  answer is kept, and with `tierOverride: 2` it is the answer when no later engine
  answers, ahead of the placeholder row. Each kept answer is recorded as the trace step
  `t2.sql.failed`, `t2.vkg.failed` or `t2.sparql.failed` with the reason
  `low_confidence` and the status `deferred` (it was `failed` before; the Playground
  labels it "NL→SQL result kept as fallback", for example), and with a plain-language
  `message` such as "NL→SQL returned 42 rows at confidence 0.15 (below 0.3); kept as a
  fallback in case no other Tier-2 engine answers." A low-confidence empty result that
  is set aside keeps the status `failed` and gets a `message` such as "Ontop returned no
  rows at confidence 0.2 (below 0.3), so this result was set aside." Neither message
  says how the request ended. Without `tierOverride: 2`, a kept answer that ends the
  chain is still below the threshold, so it is not used (see
  [Tier-2 fallback fields](#tier-2-fallback-fields)). A question left with no answer
  under `tierOverride: 2` gets no result (404).
- **A question about a term no table holds is declined, not answered with a stand-in.**
  Both engines are told the namespace's terms that no table maps and that hang off its
  mapped classes: the attributes and relationships of mapped classes that no column or
  join maps (such as one added in the Ontology designer), and the classes of its
  induced ontologies that no table maps and that are below a mapped class or at either
  end of such a relationship (such as a class added in the designer). A class found in
  documents is listed only when it has such a link, for example when grounding placed
  it below a mapped class, which an induction that grounds against the namespace's own
  ontology can do; a class with no such link is not listed. Neither is a parent of a
  mapped class, or a class named like one or like one of its columns (a class `Order`
  beside the table `orders`, or `Status` beside the column `orders.status`). A class
  of a graph source has no table, so a name like its own, or like one of its
  attributes, keeps no class off the list. Asked
  about one of them, or about anything else the tables do not hold (an attribute
  deleted in the designer, say), the engine replies that the schema cannot answer it
  instead of writing a query that stands in for it, such as a threshold on another
  column for "premium customers" or the first order date for a sign-up date. A listed
  term is declined even where the question would otherwise get a refusal (see
  "Tier 2" under Resolution Tiers below); anything else that gets one, a measure no
  column holds or a period outside the data, still gets it. That
  engine then gives no result: the next engine runs, then Tier 3, which reads your
  documents, and the trace step `t2.sql.failed` or `t2.vkg.failed` gives the reason
  `cannot_answer`. With `tierOverride: 2` such a question gets no result (404). At most
  50 terms are listed, and a deploy is seen within a minute. A namespace with no such
  term (for example one without designer edits in which grounding placed no class found
  in documents below a mapped class) is answered as before; one from before deploys
  marked mapped classes (`coa:isMapped`) gets no Tier 2 answer at all (see
  [Mapped classes and Tier-2 answerability](ontologies.md#mapped-classes-and-tier-2-answerability)).
  The `deep-reasoning` engine is not told these terms and answers as before.
  Neither is the `nl_to_sparql` engine, which sees only classes bound to a graph source.
- **Ontop does not answer from a VKG that serves another ontology version.** After a
  deploy, until the namespace's VKG has loaded the deployed version (for good, if its
  reload failed), and for up to 30 s after it has, the Ontop engine gives no result
  as above, and its `t2.vkg.compile` trace step names both versions, for example
  "The VKG still serves v1; the ontology is v2." The Playground's execution plan
  shows the same sentence for that step.

#### Automatic routing and `mode`

Serve routes every request automatically: it reads the question and the
namespace's sources and picks the one path that can answer it — a governed
metric, a structured query, document retrieval, a combined Deep Reasoning
answer, a follow-up question, or, for a question with unrelated parts or
dependent steps, several of these joined into one answer. On a namespace with
both database and document sources, a question the database can filter that
also narrows by a condition found only in report text ("fatal helicopter
accidents *where the report cites spatial disorientation*") gets a **hybrid**
plan: see [Hybrid answers](#hybrid-answers). On the default
deployment you do not pick a tier or a mode.

`mode` is kept for callers that want to override that choice:

- **No `mode`** — routed, on every deployment. `TIER3_STRATEGY=deep-reasoning`
  doesn't pin the loop for a request that sends no mode; it decides only what the
  cascade does on a pinned or router-error path (below). To run the loop for every
  request, send `mode: "deep-reasoning"`.
- **`standard`** — routed, the same as no `mode`.
- **`deep-reasoning`** — pins the Deep Reasoning loop for the whole request and
  bypasses the router, for benchmarks, tests and agents that want the loop every
  time. (The pre-rename spelling `agentic` is still accepted.)

`tierOverride` and `startTier` likewise pin the tier cascade and bypass the
router; `strategy` picks the Tier-2 engine whenever a structured query runs and
the router never overrides it. If the router cannot classify a request — its
model call fails, times out, or returns nothing usable — serve answers that one
request through the tier cascade instead.

!!! warning "Graph sources are not supported yet"
    Deep Reasoning does not query `RDF_SPARQL` graph sources. A question about
    graph data is routed to the tiers, which do support them.

`executionMode` on the response reports the path that ran: `deep-reasoning` for
any request the Deep Reasoning loop answered — whether the router chose it, the
caller pinned it, or a tier returned an empty answer that escalated to it — and
`standard` for every other plan. A document answer that says the documents don't
address the question at all (an out-of-domain question), or that hedges because
its context doesn't settle the asked-for fact, also gets one Deep Reasoning
attempt; if that can't answer either, the reply says so at low confidence. A
partial answer ("the filings give only the nine-month figure") is an answer and
is returned as is. By default that Deep Reasoning attempt starts in parallel with
the standard document answer and is cancelled when the standard answer is kept,
so a routed document question can incur Deep Reasoning model calls even when the
standard answer is returned; set `SPECULATIVE_DEEP_REASONING=off` to start it only
after a hedged answer (see [Routing settings](#routing-settings)). Parts of a
compound answer and steps of a task never escalate.

When the Deep Reasoning loop runs, it differs from a single-tier answer like
this:

| | Single-tier answer | Deep Reasoning |
|---|---|---|
| **Evidence** | The tier that answers sees only its own sources — a metric or structured answer never consults documents | The planner can call `metric_lookup` (governed metrics, by name), the NL→SQL and NL→SPARQL structured-query tools (composition-gated), graph traversal, and document retrieval in the same session and synthesize across them |
| **Answer shape** | Rows/tables for a metric or structured answer, prose for a document answer | Prose synthesis with supporting document content. The structured leg's SQL and data sources are **not** returned as provenance fields today |
| **Latency / cost** | Lowest for structured questions — a governed-metric hit is a single SQL execution | An iterative reason-act loop with multiple model calls; comparable to document synthesis (tens of seconds — use the streaming endpoint) |
| **Guarantees** | Deterministic for the question | **Planner-driven**: the loop chooses its tools per sub-question. It is *able* to combine structured and document evidence, but does **not** guarantee both are consulted for every request |

A question that needs both a table figure *and* a document passage reaches the
Deep Reasoning loop on its own now — the router sends it there. Pinning
`mode: "deep-reasoning"` forces the loop even when the router would have chosen a
cheaper path, e.g.:

> *"Was last quarter's total revenue consistent with our revenue-recognition
> policy?"* — the planner can run the revenue query through its structured
> tools, retrieve the policy document, and return one synthesized answer. The
> retrieved policy passages come back as supporting content; the structured
> figures are woven into the prose (their SQL is not itemized in the
> response).

Pinning the loop on each surface:

- **REST** — `{ "query": "…", "mode": "deep-reasoning" }`: REST takes its options as
  top-level body members, or inside an `options` object (see [REST API](#rest-api)).
  When both carry a member, the top-level one wins, so
  `{ "query": "…", "mode": "standard", "options": { "mode": "deep-reasoning" } }`
  runs standard. An `options` that is not an object is `400`.
- **Streaming** — `{ "query": "…", "options": { "mode": "deep-reasoning" } }`
- **MCP** — the `query` tool takes the same `mode` value (`standard` or
  `deep-reasoning`), and the same `allowClarification` and
  `answersClarification` options as REST (see
  [Follow-up questions](#follow-up-questions)). The tool's JSON schema types it as a plain string — the
  valid values are documented in the parameter description, not enforced as a
  schema enum the way `strategy` is.
- **Playground** — no mode, tier or strategy setting; it sends the question and
  lets serve route it.

Behaviour notes:

- **Precedence.** An explicit `mode: "deep-reasoning"` pins the loop; a
  `tierOverride` or non-default `startTier` pins the cascade and wins over
  `mode`. An omitted `mode` is routed, under any `TIER3_STRATEGY`. On any pinned or
  router-error path the deployment's `TIER3_STRATEGY` still selects whether the
  cascade hands Tier 3 to the loop.
- **Validation.** The only accepted values are `standard` and `deep-reasoning`
  (plus the pre-rename spelling `agentic`, kept for compatibility). Any other
  value is rejected with **400** naming the valid ones, rather than silently
  falling back.
- **When Deep Reasoning is not configured** in the deployment (no reasoning
  retriever built), a `mode: "deep-reasoning"` request is served in Standard mode
  instead of failing; the fallback is recorded in the server logs
  (`deep_reasoning_mode_unavailable`).
- **Source-composition gating still applies**: on a document-only namespace the
  loop's structured tools are withheld; on a database-only namespace its document
  retrieval self-skips.
- Deterministic *always-run-both* joint retrieval (structured + document in one
  guaranteed pass, rather than at the planner's discretion) is roadmap work,
  tracked as issue #417.

#### Tier-2 fallback fields

Unless the request pins Tier 2 (`tierOverride: 2`), a Tier-2 result whose confidence
is below the threshold (`TIER2_CONFIDENCE_FLOOR`, default 0.3) is not used, even when
it has rows: the request goes on to Tier 3, Deep Reasoning, or, for a routed
`writer_first` question, the Deep Reasoning SQL agent. A field refusal
(`NOT_ANSWERABLE_FIELD`) that goes on to Tier 3 is not such a drop, whatever its
confidence. When a result is dropped, the response says so with three optional
fields on `result`. All three are absent when nothing was dropped.

| Field | What it is |
|---|---|
| `fallback` | `true` when a Tier-2 result was found but not used, and a later tier or mode produced this answer |
| `fallbackReason` | Why it was not used. Today always `tier2_low_confidence`; clients must tolerate values added later |
| `droppedResult` | The result that was not used: `{ tier, strategy, confidence, threshold, rowCount, truncated, queryUsed?, sparqlGenerated? }`. `strategy` is the engine (`nl_to_sql`, `ontop`, `nl_to_sparql` or `deep-reasoning` for the SQL agent). `rowCount` counts the rows after the `maxResults` cap, and `truncated` is `true` when the cap cut them. `queryUsed` and `sparqlGenerated` follow the same rules as the top-level fields of the same names (`viewSource` and `viewOntology`) |

Reading these fields:

- **The rows are never returned.** `droppedResult` describes the result; its rows are
  not part of the response, and the answer itself is unchanged.
- **The last drop is reported.** When a request drops more than one result, for
  example the SQL writer's and then the SQL agent's, `droppedResult` describes the last
  one. The trace has a step for each.
- **Only the request's own Tier-2 run is reported.** The fields are set on the cascade
  and on a routed structured question, whichever tier or mode then answered, including
  the execution-error fallback. A compound part or a task step never sets them on the
  combined answer, and neither does the structured leg of a hybrid plan or the
  execution-error fallback's own Tier-2 run; those drops appear in the trace only.
- **An error carries none of them.** If the request ends in an error after a drop, the
  error response has no drop fields; the trace step and the log keep the drop.
- **The same fields on every surface.** The REST response, the streaming `done` event
  and the MCP `query` tool all carry them.

Each drop also records the trace step `t2.dropped` (status `skipped`). Its `message`,
which is returned to every caller, including one who cannot see the schema, reads for
example "Tier 2 (NL→SQL) found 42 rows, but its confidence (0.15) is below the 0.3
threshold, so they were not used. The answer came from Tier 3." The second sentence
names what produced the answer: Tier 3, Deep Reasoning, the Tier-2 SQL agent, another
Tier-2 engine, Tier 1, or the combined answer of a hybrid, compound or task plan; a
compound part or task step that got no structured answer says "no structured answer
for this part", and a request that ended in an error says "The request then ended with
an error." instead. A live streaming `step` event carries only the first sentence; the
`done` event carries the completed trace. The step's `detail` (engine, confidence,
threshold, row count, truncation) is withheld from schema-blind callers like any other
step detail.

When the Ontop keyword fallback reaches a class through a synonym (`skos:altLabel`) or a
preferred label (`skos:prefLabel`) instead of its `rdfs:label`, the `t2.vkg.context`
step's `detail` ends with `matched: <variant> -> <class label>` (up to three variants per
class), so a wrong match can be traced to the label that caused it. Like other step
details, it is withheld from schema-blind callers.

Serve logs each case once per Tier-2 run that returns no result on a request that does
not pin Tier 2, as `tier2_fallback_decision` with a `failure_reason`. The first rule
that matches applies:

| Rule | Case | `failure_reason` | Event logged by the Tier-2 run |
|---|---|---|---|
| 1 | A field refusal (`NOT_ANSWERABLE_FIELD`) in a namespace with a document source, which goes on to Tier 3, at any confidence | `tier2_not_answerable_field` | `tier2_not_answerable_field_fallthrough` |
| 2 | A returned result below the threshold, dropped as described above | `tier2_low_confidence` | `tier2_dropped_low_confidence` (strategy, confidence, threshold, row count, truncated) |
| 3 | The engine chain returned nothing, and at least one empty result was set aside as `empty_low_confidence` | `tier2_rejected_low_confidence` | none besides `tier2_fallback_decision` |
| 4 | Anything else: every engine errored or declined, or only the no-mapping placeholder came back | `all_strategies_failed` | none besides `tier2_fallback_decision` |

A routed `writer_first` question can run Tier 2 twice (the writer, then the agent),
and each run logs its own decision.

#### Routed-plan response fields

A routed answer can be a single tier's result, or — for a question with
unrelated parts (a **compound** answer) or dependent steps (a **task** answer) —
several results joined into one. Each step of a task runs on the one tier its
plan names: a relevant document does not send a step to Deep Reasoning, which
would outlast the task's 45-second budget for all its steps. The join carries extra fields on `result` so a
client can read the combined answer and trace each figure to its source. All are
optional; a client that only reads `synthesizedAnswer` still gets prose for every
plan.

| Field | What it is | Set by |
|---|---|---|
| `outcomeCode` | A machine-readable terminal outcome: `NO_ANSWERING_SOURCE` (no source in the namespace can answer) or `TASK_TIMEOUT` (a task plan ran out of time before every step finished). Absent on a normal answer | no-source plan; task plan |
| `structuredRows` | Every row the answer's figures come from, each `{ values, sqlSourceId }`. `sqlSourceId` points at a `sqlSources[].id` | compound, task |
| `sqlSources` | The source queries behind `structuredRows`, each `{ id, kind, query?, dataSourceId? }`. `kind` is `metric`, `nl_to_sql` or `ontop`. `query` carries the SQL/SPARQL and is gated exactly like `queryUsed` (blanked without `viewSource`); `id` and `kind` are always present so citations resolve. `dataSourceId` is present when the query ran against exactly one known source (a governed metric, or a graph-source SPARQL query), and absent for SQL composed across the namespace's sources | compound, task |
| `citations` | One flat list for the whole answer, each `{ sourceType, sourceId }`. `sourceType` is `sql` (`sourceId` is a `sqlSources[].id`), `doc` (the nth `supportingContent` passage, `doc:n`) or `sub` (a `subAnswers[].id`) | compound, task |
| `taskPlan` | The plan a multi-step question was split into: `{ taskId, subQuestions: [{ id, text, dependsOn? }] }` | task |
| `subAnswers` | Each part's or sub-question's answer, `{ id, question, answer?, tier?, executionMode?, citations?, partial? }`. A compound answer's `[^doc:n]`/`[^sql:n]` tags and a task answer's `[^sub:n]` tags are renumbered into the one id space the top-level fields use | compound, task |
| `degradedSources` | A flat string list of the sources that failed or came back empty, present when `partial` is `true` | compound, task |

Reading a compound or task answer:

- **Citations resolve against the top-level lists.** A `[^sql:2]` tag in the
  text, and a `citations` entry `{ "sourceType": "sql", "sourceId": "sql:2" }`,
  both name `sqlSources` where `id == "sql:2"`; a `doc:n` names the nth
  `supportingContent` passage; a `sub:n` names the `subAnswers` entry whose
  `id` is `sqn` (`[^sub:1]` is step `sq1`), as do `citations` entries of type `sub`. Each part numbers its own sources from 1, so the join renumbers them into
  one space — read the ids from these fields, not from the original parts.
- **`partial` and `degradedSources`.** `partial` is `true` when any part, step or
  source was missing, timed out, or returned nothing; `degradedSources` then lists
  them as strings (a failed part is `part:<id>`). This is the flat form of the
  per-source `metadata.degradedSources` dicts a single Tier-3 answer records —
  the same information, reduced to source names.

Example — a compound answer to *"What was Q3 revenue, and what does our
revenue-recognition policy say?"*:

```json
{
  "tier": 0,
  "executionMode": "standard",
  "synthesizedAnswer": "### What was Q3 revenue?\n\n| revenue | Source |\n| --- | --- |\n| 4200000 | [^sql:1] |\n\n### What does our revenue-recognition policy say?\n\nRevenue is recognized when control transfers.[^doc:1]",
  "structuredRows": [
    { "values": { "revenue": 4200000 }, "sqlSourceId": "sql:1" }
  ],
  "sqlSources": [
    { "id": "sql:1", "kind": "metric", "query": "SELECT SUM(amount) …", "dataSourceId": "warehouse" }
  ],
  "supportingContent": [
    { "chunkId": "c1", "text": "Revenue is recognized when control transfers." }
  ],
  "citations": [
    { "sourceType": "sql", "sourceId": "sql:1" },
    { "sourceType": "doc", "sourceId": "doc:1" }
  ],
  "subAnswers": [
    { "id": "sq1", "question": "What was Q3 revenue?", "tier": 1, "citations": [{ "sourceType": "sql", "sourceId": "sql:1" }] },
    { "id": "sq2", "question": "What does our revenue-recognition policy say?", "tier": 3, "citations": [{ "sourceType": "doc", "sourceId": "doc:1" }] }
  ],
  "partial": false
}
```

A task answer has the same shape plus `taskPlan`, and its `subAnswers` carry the
answer to each sub-question in plan order. A `no-source` plan returns
`outcomeCode: "NO_ANSWERING_SOURCE"` with a one-line `synthesizedAnswer` and no
model call.

#### Hybrid answers

A hybrid plan answers a count, a list or a "more than N" grouping over records
that a database filter finds and a report condition narrows. The router picks it
only for a plain count or lookup over the tables and documents; a question about
a governed metric, or one that combines two separate results, goes to Deep
Reasoning instead:

1. One guarded model call splits the question into a column-only SQL question
   and the report condition.
2. The SQL question runs through Tier 2 with the request's own principal (the
   single-shot writer, then the Deep Reasoning SQL agent once if it finds no
   rows; a pinned `strategy` runs as is). Each returned record is a candidate.
3. Each candidate's report is read by its exact record id, screened by the
   retrieval guardrail, and checked against the condition by one bounded model
   call. A report that can't be read, screened or checked counts as unchecked,
   never as a match. So does a "no" on a report that was only partly read (one
   longer than the check reads, or one assembled from indexed passages): the
   unread part may hold the match. Up to 300 candidates are checked, 16 at a time.
4. The answer is computed in code over the confirmed records and screened by the
   output guardrail.

The response differs from the other plans:

| Field | Hybrid answer |
|---|---|
| `executionMode` | `standard` |
| `synthesizedAnswer` | The computed count or list |
| `partial` | `true` when the answer is a lower bound: some candidates were unchecked, or there were more than 300; the text then ends "(at least; some candidates could not be verified)" |
| `citations`, `sqlSources`, `structuredRows`, `supportingContent` | Not returned |
| Trace | A `hybrid.verify` step: `candidates`, `matched` and `lowerBound` on success; on a fallback, `reason` is `no_split`, `no_rows`, `sql_no_result`, `no_report_link`, `report_lookup_error`, `no_answer_column` or `no_time` (too little of the request left to try the plan) |

When the question can't be split, the SQL question returns no candidates, or no
column links the rows to reports, the request falls back to Deep Reasoning. The
split and the SQL question may use only the part of the request's time that
Deep Reasoning doesn't need (its time budget plus 5 s), so a filter that finds
nothing still leaves time for the fallback. An
access denial on the SQL step is returned as an error, never as a fallback.

#### Routing settings

These serve environment variables tune routed requests. They are read and
validated when serve starts and are not CDK context keys. A value that is not
one of the listed choices, or is out of range, is logged as a warning and the
default is used; serve still starts.

| Variable | Default | Effect |
|---|---|---|
| `ROUTED_SQL_MODE` | `writer_first` | `writer_first`: a routed structured question runs the single-shot SQL writer, and the Deep Reasoning SQL agent only when the writer's answer is weak (no rows, a single row whose values are all zero or NULL, or confidence below `ROUTED_SQL_AGENT_BELOW`). The writer's "cannot answer" refusal (see [Tier 2](#tier-2-structured-query-nl-to-sql)) is final and gets no agent run; when the agent fails or returns no rows, the writer's rows are kept. `agent`: the agent runs straight away |
| `ROUTED_SQL_AGENT_BELOW` | `0.6` | The writer confidence, 0 to 1, below which `writer_first` also runs the agent |
| `TIER2_CONFIDENCE_FLOOR` | `0.3` | The Tier-2 confidence, 0.0 to 0.3, below which a Tier-2 result is not used (see [Tier-2 fallback fields](#tier-2-fallback-fields)), an empty result is set aside, and a result is kept only as a fallback inside the engine chain. It applies to the cascade and to routed structured questions on every path, but not to the Tier-2 tool inside Deep Reasoning, which keeps 0.3. The ceiling is 0.3 because the Deep Reasoning SQL agent's answers whose query ran are raised to a confidence of at least 0.3, and an NL→SQL answer that no majority of its candidate queries agreed on gets 0.3; a higher threshold would drop those answers. Lower it to use more low-confidence Tier-2 answers instead of falling through to Tier 3 |
| `SPECULATIVE_DEEP_REASONING` | `on` | Start a document answer's Deep Reasoning attempt in parallel with the standard answer. `off`: start it only after the standard answer hedges |
| `EXHAUSTIVE_SINGLE_TIER` | `on` | Keep an enumeration question over documents ("list every X") on the single document tier, with a wider retrieval. `off`: send it to Deep Reasoning |
| `TIER3_EXHAUSTIVE_TOP_K` | `50` | Passages, 1 to 200, the document tier retrieves for an enumeration question |
| `ROUTED_EXHAUSTIVE_DEEP` | `off` | Pass the router's enumeration flag to a routed Deep Reasoning plan, which turns on its breadth document search |
| `SERVE_DEEP_REASONING_GRAPH_TRAVERSAL` | `on` | Offer the Deep Reasoning SQL agent its foreign-key graph tool (`explore_graph`). A falsy value turns it off for the deployment; `options.deepReasoningGraphTraversal: true` turns it on for one request, and `excludeTools: ["explore_graph"]` turns it off for one request |

#### Errors

A routed request can be rejected before any model call:

- **`400 QueryRejectedError`** — a well-formed but unanswerable question (today,
  gibberish) is rejected with a machine-readable `rejectionCode: "GIBBERISH"`
  and no model call is made.
- **`400 ValidationError`** — an empty query, or an out-of-range
  `tierOverride` / `startTier` / `mode`, is a `ValidationError`, never a wire
  `rejectionCode`. (`GIBBERISH` is the only `QueryRejectedError` code.)
- **`404 NamespaceNotFoundError`** — the namespace does not exist or the caller
  cannot see it. It carries `rejectionCode: "UNKNOWN_NAMESPACE"` on Query,
  TranslateSPARQL, KBSearch, GraphTraverse and DescribeSchema.

#### Deep Reasoning request options

These optional members of the request `options` object tune the Deep Reasoning
loop (`mode: "deep-reasoning"`). They are read on the streaming endpoint; the REST
endpoint forwards only the members listed under [REST API](#rest-api). **A Deep
Reasoning request that leaves an option unset gets the recommended value** below,
the setting these options were measured with. Set an option yourself to change it:
`false` switches a boolean option off, `"planner"` restores the ontology look-up
step, and `prefetchMode: "off"` skips the first pass. An operator can restore the
previous behaviour (every option off unless the request sets it) for the whole
deployment with `DEEP_REASONING_DEFAULT_OPTIONS=off` on the serve runtime (see
[Deep Reasoning default options](deploying.md#deep-reasoning-default-options)). Because the
REST endpoint forwards none of these options, a REST Deep Reasoning request always
gets the recommended set; that deployment setting is its only switch. A value
of the wrong type is rejected with **400**; a number outside its range is clamped
to it. The document options do nothing on a namespace with
no DOCUMENTS source.

| Option | Type | What it does | When to use it | Latency / cost |
|---|---|---|---|---|
| `ontologyLookupMode` | `"planner"` or `"preload"` (recommended default) | `preload` resolves the namespace ontology once at the start, alongside question decomposition and outside the step budget, and stops offering `ontology_lookup` to the planner | Questions where the planner's first step would be the ontology lookup anyway | Saves a planner step; the ontology is loaded even when the answer does not use it |
| `readDocument` | bool | Offers the planner a `read_document` tool that reads a source document's original text in windows, not only its retrieved chunks. `readDocumentMaxChars` (integer, 500–32,000) sets the window size: 32,000 in the recommended set, 12,000 when `readDocument` is on and the size is left unset with the defaults switched off | Answers that sit in the body of a long document (policy, contract, thread) | Each read is a loop step; larger windows make prompts longer |
| `readDocumentAnchor` | bool (with `readDocument`) | Centres each window on a passage the loop already retrieved, or on a phrase the planner names, instead of paging from the start | Long documents where the relevant passage is far from the start | Negligible |
| `entityRouting` | bool | The decomposition call also lists the question's named terms (identifiers, people, subjects, systems). Before the loop they are matched to the documents that mention them (graph entity mentions and an exact-phrase search), and the planner is offered `find_documents` for later names. | Questions that name a specific record, person, product or document | One lookup before the loop; no extra model call |
| `exhaustiveSearch` | bool | Offers the planner a `search_documents` tool that pages the document search deduped by source document and returns one passage from EACH matching document (not just the top few), so an exhaustive "which X have had Y" / "list every Z" answer can enumerate every matching item. Optionally restricted to candidate document keys a prior structured step returned. Needs a DOCUMENTS source | Exhaustive-aggregation questions whose answer is a set gathered across many documents | One or two extra k-NN pages when used; passages are screened at synthesis like any other chunk |
| `prefetchMode` | `"assess"` or `"off"` | Before the loop, runs the SQL writer on the whole question, fetches the governed metric when Tier 1 would answer the whole question with one (not when the request filters with `dimensions`), and reads the top two documents, in parallel, then checks sufficiency once and skips the loop when that evidence already answers the question | Mixed questions whose obvious evidence is what the planner would fetch first | Faster when the check passes; the up-front SQL call and reads are spent even when the loop then runs |
| `tokenCaps` | object of integers: `planner`, `synthesizer`, `nl2sql` (1,024–16,000) | Output-token cap for this request's planner calls, answer writing and SQL writing (`nl2sql`, generation and correction). An unset role gets the recommended cap (planner 4,000, answer writing 12,000, SQL writing 8,000); with the defaults switched off it keeps the deployment default (planner 1,024, answer writing `TIER3_SYNTH_MAX_TOKENS`, 4,096, SQL writing `SERVE_NL2SQL_MAX_TOKENS`, 4,096). A value outside the range is clamped to it | Planner replies, answers or SQL cut off in the trace | Higher caps allow longer, costlier calls |
| `plannerParseRetry` | bool | One repair turn when a planner reply cannot be parsed, instead of losing the step | Planner parse failures in the trace | One extra model call, only on a failure |
| `loopFixes` | bool | Drops unknown fields in a planner tool call instead of rejecting it, makes no planner call and starts no tool once no time is left for a tool to start (the loop stops on the time budget), gives back the step of a document read that added nothing new (at most twice), and drops privacy-mask placeholders from routed names | Any Deep Reasoning request | None |
| `sufficiencyGuards` | bool (with `entityRouting`) | A positive sufficiency check, in the loop or in the `prefetchMode` check, is held back while a top name-matched document has been read only in part; the reason (read on from the offset where the reading stopped) becomes the planner's next action. At most two checks are held back per loop | Long documents whose answer may sit past the first window read | Up to two more loop steps on a held-back question |
| `singleCallSteps` | bool | The planner's next-step call also decides when to stop: it is shown the content gathered so far, and an empty proposal ends the loop (still subject to `sufficiencyGuards`). No separate sufficiency call runs after each step | Any Deep Reasoning request | Faster answers: one model call per loop step instead of two |
| `fastPathSpeculation` | bool (with `prefetchMode`; blocking requests only) | After the prefetch, the answer is written in parallel with the sufficiency check and kept only if the check passes; otherwise it is discarded and the loop runs. When `sufficiencyGuards` already holds the check back, the check is skipped and the loop starts at once. Streamed requests are unchanged | Any request that uses `prefetchMode` | Faster answers when the check passes; one discarded answer-writing call when it fails |
| `keepSlowSql` | bool (with `prefetchMode`) | A prefetch SQL call that outlives its timeout keeps running instead of being cancelled. The loop adds its result when it finishes, a planner `nl_to_sql` request waits for it instead of writing a new query, and with `sufficiencyGuards` a positive check is held back while it runs. It is cancelled before the answer is written | Namespaces with slow SQL queries | Recovers answers whose SQL is slow, without added latency (the call runs within the request's existing time budget) |
| `sqlWithEvidence` | bool | The planner's `nl_to_sql` tool also hands the SQL writer the document evidence gathered so far (windows read with `read_document`, name-matched mention chunks, and the most relevant retrieved chunks), and the planner is told to read the documents that define what to compute before querying. `sqlEvidenceMaxChars` (integer, default 14,000, 2,000–20,000) caps that text. When the deployment has a retrieval guardrail, each piece is screened with it first (as Standard mode screens retrieved chunks before its answer step): a flagged piece, or one whose check runs past the guardrail timeout (2 s), is left out, and a guardrail error lets the piece through. The answer step screens its own retrieved context (document chunks and graph statements) and the planner's working answer the same way — see the retrieval-guardrail screening of supporting content below | Questions whose filter or formula is defined in a document (a status meaning, a business rule, which date field counts) | Longer SQL-writer prompts, up to the cap |
| `sqlOriginalQuestion` | bool | When the planner sends `nl_to_sql` a sub-question, the SQL writer also sees the user's original question, for constraints the sub-question dropped | Decomposed questions whose SQL loses a filter or period from the original wording | Negligible |
| `sqlTimeRules` | bool | Adds SQL-writer rules to compare timestamps directly (not through whole-unit differences, which round small gaps to zero) and to bound months and periods half-open | Questions with time windows, "within N hours" or "before" conditions, or monthly periods | Negligible |
| `sqlComputeMetric` | bool | Lets the planner's `nl_to_sql` tool compute a requested share, rate, ratio, average or difference in SQL, and also select the inputs it is built from. Deep Reasoning only: the extra input columns change a result's shape, which the answer step reads without trouble but a direct Tier-2 answer would not, so a Tier-2 request ignores it | Questions asking for a derived figure rather than raw counts | Negligible |
| `sqlRevision` | bool | The planner's `nl_to_sql` tool also accepts a `revise` reason. Called with one, the SQL writer revises the request's previous query, seeing that query's SQL, the rows it returned and the stated reason. The sufficiency check is also shown the SQL behind the latest rows | Results that look wrong (a negative count, a wrong period, a missing filter) where a fresh query would repeat the mistake | Each revision is one more loop step and one more SQL call |
| `sqlInAnswer` | bool (with `sqlRevision` or `sqlWithEvidence`) | Needs `sqlRevision` or `sqlWithEvidence` (they record the SQL behind the rows; without either it has no effect). The answer step is shown the SQL queries behind the structured rows (the last four, next to the rows) and is told to treat the rows as evidence for what those queries compute: state the numbers, and say how a query differs from the question when it does. Only for a caller who may see generated SQL (`includeDebugInfo` with the `viewSource` right, the same check as `queryUsed`) does the answer also name the table and column each number comes from; for anyone else it describes the numbers in plain terms and never quotes SQL, table or column names | Answers that hedge on numbers the SQL returned, or that need to say where a figure comes from | A longer answer-writing prompt |
| `sqlResultCheck` | bool (with `prefetchMode` and `sqlRevision`) | Needs `sqlRevision` (it records the SQL behind the rows; without it there is nothing to check). When a first-pass (`prefetchMode`) SQL result is about to be accepted as enough, one model call sees the question, the SQL and a preview of its rows, and flags only a defect visible in the result: values that contradict each other or the question's own definition of the quantity, or a requested quantity that is missing. It does not see the schema, so it never judges table or column choice. On a flag the query is rewritten once through the `revise` path, and the new rows replace the old ones | First-pass SQL results that are internally inconsistent (parts that do not add up to their total, a value with an impossible sign) | One extra model call when a first-pass SQL result is about to be accepted, run alongside the sufficiency check; one more SQL call on a flag |
| `sqlWriterEffort` | `"low"`, `"medium"` or `"high"` | The SQL writer's model effort level (how much it reasons before writing) on its generate and correct calls; unset keeps the model's default on a direct Tier-2 request; in Deep Reasoning an unset value gets the recommended `"medium"`. On a model that does not accept an effort level (Bedrock `output_config.effort`) it is ignored and the model's default applies | Slow SQL writing or SQL calls that time out | Faster SQL writing and fewer SQL timeouts; less reasoning per query |

`tokenCaps.nl2sql`, `sqlTimeRules` and `sqlWriterEffort` also apply to a Tier-2
NL→SQL answer outside Deep Reasoning. `sqlWithEvidence` hands its text to the SQL
writer through the Tier-2 `evidence` option (labelled untrusted in the prompt),
with its own larger share of that prompt (set internally, at most 20,000
characters); a caller's own `evidence` keeps its 500-character share, so it cannot
crowd out the documents.

**Recommended setting (the default).** These options were validated together and
are applied as one set to any Deep Reasoning request that leaves them unset:

```json
{
  "ontologyLookupMode": "preload",
  "readDocument": true,
  "readDocumentAnchor": true,
  "readDocumentMaxChars": 32000,
  "entityRouting": true,
  "exhaustiveSearch": true,
  "prefetchMode": "assess",
  "loopFixes": true,
  "plannerParseRetry": true,
  "tokenCaps": {"planner": 4000, "synthesizer": 12000, "nl2sql": 8000},
  "sufficiencyGuards": true,
  "fastPathSpeculation": true,
  "singleCallSteps": true,
  "keepSlowSql": true,
  "sqlOriginalQuestion": true,
  "sqlTimeRules": true,
  "sqlComputeMetric": true,
  "sqlWithEvidence": true,
  "sqlRevision": true,
  "sqlInAnswer": true,
  "sqlResultCheck": true,
  "sqlWriterEffort": "medium"
}
```

Why these values: the planner and answer-writing caps leave a reasoning model room to think before its
reply (at the 1,024 planner default, replies are cut off); 8,000 tokens lets the SQL writer finish a
multi-step query; a 32,000-character window lets one read cover a typical document; and `"medium"` effort
keeps the SQL writer's reasoning short enough to finish within its cap and time limit. None of them is tied
to a particular dataset; raise a cap if the trace shows a cut-off reply.

Document access stays scoped to the namespace: `read_document` and `find_documents`
return only documents under the bucket and `s3Prefixes` of the namespace's
registered DOCUMENTS sources (the same plain prefix match ingestion uses), read
only plain-text originals, and fail closed when the source inventory cannot be
read in full. Documents of an upload source are read from the platform's
sources-data bucket, only under that namespace's own upload folder
(`<namespaceId>/raw/<uploadId>/`). When two DOCUMENTS sources in a namespace hold
the same key on different buckets, each document is read from the source that
ingested it: a bare key that matches both is refused, and the planner re-reads it
by its document id (which binds to its own source) or as `s3://<bucket>/<key>`
naming the intended bucket. `find_documents` lists such documents as separate
entries, each with its own document id and no `s3://` URI on its mention evidence
(the URI can name one bucket only when a single source owns the key).

**Size limits for large namespaces.** These apply to every Deep Reasoning
request, with or without the options above, so that a namespace with many
documents or a densely connected graph cannot push a prompt past the model's input
window. Each one is reported in the request trace when it takes effect, never
silently:

- the answer step's document context is limited to 600,000 characters as the
  prompt carries them (`TIER3_SYNTH_MAX_CONTEXT_CHARS`, 20,000–2,000,000; lower
  it for a model with a smaller input window). Over the limit, document text is
  kept before graph statements, in gathered order, and the response's
  `supportingContent` lists only what the answer was given. The trace step
  `synthesis_context_capped` says how many chunks were left out;
- when a retrieval guardrail is configured, the agentic path screens only the
  first 20 gathered chunks before the answer step
  (`TIER3_AGENTIC_MAX_SCREENED_CHUNKS`, minimum 1; read once at startup, so a
  change needs a serve restart). Screening is one guardrail call per chunk through
  a small shared pool, so an unbounded window would queue calls past their timeout
  and drop evidence fail-closed; chunks past the cap are left unscreened and
  unrendered. With no guardrail configured nothing is screened and the cap does
  not apply. The trace step `synthesis_screen_capped` says how many chunks were
  dropped;
- a planner-supplied chunk-window `limit` is clamped to 100 (a graph traversal
  bounds its own limit and its supporting statements);
- a question is split into at most 6 sub-questions (the `decompose` step names
  any left out).

#### Deep-reasoning stop signals

An operator can give the Deep Reasoning loop two more reasons to stop or keep
going. They are deployment settings on the serve runtime, not request options,
and all are off by default (see
[Deep-reasoning stop signals](deploying.md#deep-reasoning-stop-signals) in the
deployment guide for the variables and how to set them):

- `DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE` (0.0–1.0) — the lowest confidence
  at which a "sufficient" verdict may end retrieval;
- `DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD` (0.0–1.0) and
  `DEEP_REASONING_STABILITY_STEPS` (1–20, default 2) — stop once the working
  answer has stopped changing;
- `DEEP_REASONING_STOP_TELEMETRY` — record the signals without letting them stop
  or hold back the loop. Telemetry still changes the prompt (see below) and
  embeds working answers (see **Answer stability**).

**Confidence.** When either threshold is above 0.0, or telemetry is on, the model
is asked for a confidence (0.0–1.0) along with each verdict. Only a number from 0
to 1 is accepted. A missing, out-of-range or non-numeric confidence counts as
below the threshold, so a bad reply leads to more retrieval, never an early stop.
At a minimum confidence of 0.0 the verdict alone decides, as before.

**Prefetch check.** With `prefetchMode: "assess"`, a "sufficient" prefetch
check whose confidence is below the minimum does not skip the loop. The loop runs
and any `fastPathSpeculation` answer is discarded.

**In the loop.** With `singleCallSteps` (the recommended setting), an empty
proposal with too little confidence is held back up to twice per loop. The trace
step `sufficiency_confidence_hold` gives the reason, which becomes the planner's
next action. After that the loop stops with `sufficiency_satisfied`. Without
`singleCallSteps`, the per-step sufficiency check is gated by the same bar but
has no two-hold limit: each held-back check follows a tool step, so the loop's
step and time budgets bound it. At a minimum confidence near 1.0 such loops end
on `max_steps_reached` or `time_budget_expired`.

**Answer stability.** When the similarity threshold is above 0.0, or telemetry
is on, each working answer is embedded with the request's existing embedding
backend and compared by cosine to the previous compared answer. That is one
extra embed call per compared reply, even with telemetry alone; its time counts
against the loop's time budget, and it is skipped when less than 2 seconds (or
the per-tool timeout, if smaller) is left before the synthesis reserve. An
embed that times out is abandoned, but the Bedrock call keeps its worker in the
shared embed thread pool until Bedrock returns. Which replies are compared:

- with `singleCallSteps`, a reply is compared only when the gathered context
  has grown since the last compared reply. For example, the reply after a
  hold-back, an unknown tool or a tool step that found nothing new is skipped;
- with the separate sufficiency check, every assessed step is compared
  (assessed steps always follow a productive tool step), but only when the check
  did not end the loop. A "sufficient" check that was held back is compared.

An empty answer, or an embedding that fails or runs out of time, is also
skipped. A skipped reply leaves the streak and the previous answer unchanged.
Only when the threshold is above 0.0 does a compared cosine at or above it
extend the streak (anything else resets it). The loop stops once
`STABILITY_STEPS` compared answers in a row reach the threshold, and only on a
reply whose own comparison reached it. A skipped reply never stops the loop, so
a hold-back is not cut short by a streak reached on the reply it held back:

- with `singleCallSteps`, the stop reason is `answer_stable`, and the proposed
  tool does not run. If a `sufficiencyGuards` check would still hold a stop
  back, it vetoes this stop instead and the proposed tool runs. Vetoes have
  their own limit of two per loop, separate from the guard's two hold-backs of
  an empty proposal; after two vetoes the loop stops `answer_stable` even if a
  guard reason is still set;
- with the separate sufficiency check, the stop reason is `no_new_information`.

The trace step `answer_stability` is written only on a stability stop or veto.
The per-reply cosine is in the `stop_signals` step (see **Telemetry**).
This is separate from `DEEP_REASONING_MAX_NO_PROGRESS_STEPS`, which counts only
steps that gather nothing new.

**Telemetry.** When telemetry is on or either threshold is above 0.0, the
replies that carry the signals, and the prefetch decision, each record a
`stop_signals` trace step and one `deep_reasoning_stop_signals` log line with
the same fields and the request's `request_id`. The recorded replies are each
parsed propose reply with `singleCallSteps`, each assess reply without it
(including a failed assess, with `confidence: null` and `reply_chars: 0`), and
the prefetch assess. Assess-loop propose replies and failed or unparseable
`singleCallSteps` propose replies are not recorded. The working answer's text
is never recorded in the trace or the logs, only its SHA-256 and length.

| Field | Meaning |
| --- | --- |
| `phase` | `loop`, or `prefetch` for the prefetch decision |
| `sq`, `loop` | Sub-question index; 0 for the main loop, n for exploration branch n. Both `null` for `prefetch` |
| `step` | Recorded-reply counter within the loop, from 1. Always 0 for `prefetch` |
| `empty` | The reply's own vote to stop (an empty proposal, or a "sufficient" check), before any guard or confidence hold-back |
| `confidence` | The parsed confidence, or `null` |
| `cosine`, `streak`, `compared` | The cosine with the previous compared answer (`null` when not compared or on the first compared reply), the streak after this reply, and whether it was compared. `null`, 0 and `false` for `prefetch` |
| `held_back` | `guard` (a sufficiency guard held a stop vote back), `confidence` (the confidence bar did), `stability_veto` (a guard vetoed a stability stop), or `null` |
| `repaired` | Whether the reply needed the parse-repair turn |
| `reply_chars` | Length of the model reply |
| `propose_ms` | Duration of the call that produced the reply: the propose call with `singleCallSteps`, the assess call without it, `null` for `prefetch` |
| `embed_ms` | Duration of the stability embed, or `null` when none ran |
| `elapsed_ms` | Time since the request's budget started |
| `answer_sha256`, `answer_chars` | SHA-256 (or `null` when empty) and length of the working answer |

Each sub-question loop also records a `subquestion_stop` step with `sq`,
`loop`, the stop `reason` and `steps`, the number of replies recorded for that
loop.

#### Which Tier-3 path consults the published ontology?

`mode` is a **request execution policy** (`standard` or `deep-reasoning`).
`TIER3_STRATEGY` selects **how a document (Tier 3) answer is produced** — both on
the tier-cascade path (a pin, or a router-error fallback) and for a routed
knowledge answer: `lexical-baseline` and `hand-rolled` pick the Tier-3 retriever,
while `deep-reasoning` makes the cascade hand Tier 3 to the reasoning loop. When
`mode` is omitted, `TIER3_STRATEGY` also decides whether the request is routed:
under the default `lexical-baseline` the router picks the path, but under
`deep-reasoning` an omitted `mode` is pinned to the loop and bypasses the router
(send `mode: "standard"` to be routed). These are separate controls: `standard`
is not a valid `TIER3_STRATEGY` value.

| `TIER3_STRATEGY` / path | Routing and evidence | Published RDF/OWL ontology use | Cost / latency shape | How it is selected |
|---|---|---|---|---|
| `lexical-baseline` (**default**) | A document (Tier 3) answer reads the document lexical graph in Neptune and its OpenSearch indexes through graphrag; `LEXICAL_RETRIEVER_STRATEGY` defaults to `topic_beam` | **No formal ontology.** It does not read OWL classes, domain/range, or the namespace's published ontology graph. It does read concept-like nodes in the lexical KG itself — `topic_beam` navigates Source → Chunk → Topic → Statement → Fact → Entity — but those Topic/Entity nodes are extracted from documents at ingestion, not the accepted, formally-typed ontology | One configured lexical retrieval followed by answer synthesis | CDK context `-c tier3_strategy=lexical-baseline` (the default). Under Standard execution, request `retrieverStrategy` selects the graphrag strategy; otherwise `-c lexical_retriever_strategy=...` supplies its deployment default |
| `hand-rolled` | A document (Tier 3) answer runs OpenSearch document-vector retrieval in parallel with `GraphTraverser` over the namespace-scoped published RDF graphs | **Yes.** Traversal is seeded from matched ontology concept URIs when available, then follows the published graph; otherwise it falls back to a label search in that graph | Parallel vector + graph retrieval followed by answer synthesis | CDK context `-c tier3_strategy=hand-rolled`, with no request `retrieverStrategy` |
| `deep-reasoning` | On the cascade path (a pin, or a router-error fallback) a bounded planner/tool loop owns the request instead of the tier cascade and can call structured-query, document, graph-traversal, and ontology-lookup tools; a routed request reaches the loop when the router selects it or a tier's empty answer escalates | **Available and normally resolved first.** The planner is instructed to call ontology lookup before entity traversal, but the request trace remains the authority for whether lookup succeeded | Multiple model/tool calls; highest and most variable latency/cost | CDK context `-c tier3_strategy=deep-reasoning`, or request `mode: "deep-reasoning"` |


### MCP (Model Context Protocol)

For AI agents (Claude, Amazon Q, etc.), Context Ontology Accelerator exposes an MCP server via Streamable HTTP on AgentCore Runtime with tools for:

- Querying namespaces with natural language
- Listing and describing governed metrics
- Describing ontology schema (classes, properties, tables)
- Translating natural language to SPARQL
- Retrieving semantically similar document chunks
- Traversing the semantic graph for entity relationships

The `query` tool accepts the same optional `strategy` values as the REST API, with
identical semantics. They are published in the tool's JSON schema as an enum, so an
agent discovers the valid values without extra prompting, and an invalid one is
rejected by schema validation before the tool runs. This is what lets an agent
deliberately select the Ontop/VKG semantic path rather than reaching it only as a
fallback.

The `query` tool also takes the same `allowClarification` and
`answersClarification` options as REST. On a routed request (the default), an
ambiguous question may return `result.clarification` instead of an answer (a
pinned request, or a deployment with `ROUTER_ENABLED=false`, never returns one); an
agent replies by calling `query` again with `answersClarification` and the
chosen option's `query`, or opts out up front with `allowClarification: false`
when no person can answer. See [Follow-up questions](#follow-up-questions).

See the [Agent Access Guide](agent-access.md) for authentication setup and the MCP server's README (`packages/mcp-server/README.md` in the repository) for MCP client configuration.

## Resolution Tiers

Context Ontology Accelerator uses a tiered resolution strategy, trying the most precise approach first. Each tier falls through to the next on a miss:

```mermaid
sequenceDiagram
    participant User
    participant Orch as Orchestrator
    participant T1 as Tier 1<br/>Metric Resolution
    participant T2 as Tier 2<br/>VKG / NL-to-SQL / NL-to-SPARQL
    participant T3 as Tier 3<br/>Knowledge Retriever
    participant FW as SQL Firewall
    participant DB as Source DB / Athena
    participant KG as Neptune / OpenSearch

    User->>Orch: query (natural language)
    Orch->>T1: match(query, namespace)
    alt Tier 1 reads the question and confirms its reading
        T1->>T1: substitute caller-supplied<br/>dimensions into SQL template
        T1->>FW: evaluate(sql, profile)
        FW->>DB: execute (if allowed)
        DB-->>User: result
    else no match, >1 metric matches (ambiguous),<br/>or Tier 1 cannot confirm its reading
        Orch->>T2: resolve(query, embedding)
        alt VKG: NL→SPARQL→SQL via ontology
            T2->>KG: translate + validate
            T2->>FW: evaluate(sql, profile)
            FW->>DB: execute (if allowed)
        else NL-to-SQL: direct NL→SQL via catalog
            T2->>FW: evaluate(sql, profile)
            FW->>DB: execute (if allowed)
        end
        alt Tier 2 produced a confident result
            DB-->>User: result
        else Tier 2 failed or low confidence
            Orch->>T3: resolve(query, embedding)
            T3->>KG: vector search + graph traversal
            T3->>T3: synthesize answer (Bedrock)
            KG-->>User: synthesized answer
        end
    end
```

The diagram shows Tier 1's SQL steps. Graph Tier 1 runs before them and answers
through the EvaluateMetrics route instead (see [Graph Tier 1](#graph-tier-1)).

`tierOverride` (1, 2, or 3) in the request `options` skips straight to a
specific tier instead of falling through — useful for testing or when you
already know which tier should answer a question. Source-composition gating
also skips tiers automatically: a document-only namespace has no structured
source (neither a database nor an `RDF_SPARQL` graph source), so Tier 1 and Tier 2
are skipped; a graph-only namespace keeps Tier 1 for graph Tier 1 (below) and
Tier 2, and skips only Tier 1's SQL steps; a database-only namespace has no
document index, so Tier 3's vector-search step self-skips (graph traversal
and synthesis still run over the ontology graph).

### Tier 1 — Metric Resolution

**When**: The question is answered by the namespace's governed metrics, and Tier 1 can confirm that its reading covers the question. A fragment metric's question is read into a call (see [Fragment metrics](#fragment-metrics) below); a raw-SQL metric must match on its own. If more than one raw-SQL metric matches, the question is ambiguous for Tier 1 and resolution falls through to Tier 2/3 instead of guessing.

#### Graph Tier 1

On a namespace with an `RDF_SPARQL` graph source, and with graph Tier 1 turned on
(`serve_graph_tier1`, see [Deploying](deploying.md#graph-tier-1-and-metric-refresh)),
Tier 1 first tries to read the question as one EvaluateMetrics call over the
graph's governed segments and metrics. It reads the namespace's evaluate catalog
with the caller's own token, so the caller's grant applies, reads the segments'
values from the graph source, and binds the question deterministically: no model
reads it. A bound call is answered by the
EvaluateMetrics route, and that answer, or the route's typed refusal, is the
response. A question it can't bind declines and falls through to the SQL steps
below (on a namespace that also has a database) and then to Tier 2, which gets the
recognised segments as context. Without a configured EvaluateMetrics route, graph
Tier 1 stays off.

Graph Tier 1 reads English labels only. It is skipped, with the reason in its
`t1.graph_match` trace step, when the request carries no caller token, the
namespace's preferred label language is not English, or the evaluate catalog can't be read.

Every word of the question must be one of the following, or the question declines:

| Shape | Words | Example |
|---|---|---|
| A value | a value one of your segments selects, read from the graph's labels; the words of the entity, class, segment, parameter and metric names | "YouTube app affinity" |
| A threshold | `above`, `over`, `more than`, `greater than`, `higher than`, `at least`, `below`, `under`, `less than`, `lower than`, `at most`, and a number. It binds to a segment whose number parameter declares that comparison, inside its bounds. A count or list question without `or` may leave the threshold out, and then takes the segment's default | "above 0.8" |
| Combining | `and`, `but`, `or`, a comma; `not`, `but not`, `and not`, `without`, `excluding`, `except`. Conditions combine in one AND or one OR; an exclusion only narrows an AND. One level of brackets groups conditions, and "A or B but not C" reads as (A or B) and not C | "A or B but not C" |
| A count or a list | `how many`, `number of`, `count`; `which`, `list` (Graph Tier 1 lists at most 100 members) | "Which housemates ..." |
| Member examples | `give me N examples of` a member set, with a single positive integer. Returns up to `N` qualifying member identities, subject to `maxResults`. On a SQL source, `partial` is true when the sample is full, so more members may match. On a graph source the answer is the first `N` members of the qualifying set in sorted order, with `partial` true when more members qualify. | “Give me 5 examples of YouTube app fans” |
| An aggregate | `average`, `mean`, `highest`, `maximum`, `top`, `lowest`, `minimum`, for a saved metric of that aggregate and one value, with no threshold, exclusion or grouping. The scope may be `of any`, `of all`, `across (all)`, `among (all)`, `over all`, or a trailing `have`/`has` | "What is the average YouTube app affinity score?" |
| A grouping | `by`, `per`, `for each`, and a dimension the entity declares (not on a list) | "... by *dimension*" |
| Filler | `a`, `an`, `the`, `have`, `has`, `with`, `whose`, `who`, `that`, `is`, `are`, `of`, `what`, `having`, `fan`, `fans` | |

Each route has its own member ceiling:

- Graph Tier 1 lists, and reads examples from, at most 100 members.
- A governed fragment metric, answered through EvaluateMetrics, reads up to the Tier 1 member ceiling
  (`SCL_TIER1_MAX_MEMBERS` at deploy, `TIER1_MAX_MEMBERS` at runtime, 10,000 by default; see
  [Deploying](deploying.md#graph-tier-1-and-metric-refresh)). On a graph source the metric service's own
  `METRIC_GRAPH_MAX_MEMBERS` (also 10,000 by default) bounds it too.
- A fragment metric whose SQL serve composes itself pages examples at most 999 at a time.

Graph examples read the whole qualifying set and keep its first `N`; the graph engine reads the whole set even
when `N` is small. A set larger than the route's ceiling is refused `row_limit`, so for a set of 500 members
“give me 1 example” gets one member (`partial`) from a governed fragment metric and `row_limit` from Graph Tier 1.
Tier 1 declines ambiguous or invalid quantities
such as “five or six” and “0”. Examples have no score-based ranking.

A question that declines goes on as described above.

For a raw-SQL metric, the system:
1. Looks for each metric's name and synonyms in the question (exact, case-insensitive)
2. If none appears, falls back to a fuzzy string match (similarity of at least 0.88) that tolerates
   a typo, plural or abbreviation of the name or a synonym of a traditional metric (SQL or SPARQL);
   such a near miss answers with a confidence below 1.0. No embedding is used: a paraphrase without the name or a synonym falls
   through to Tier 2. Governed (fragment) definitions are matched exactly: author a variant
   spelling as a synonym
3. Declines when it cannot confirm that the metric covers the whole question (see below); a decline falls through to Tier 2, then Tier 3
4. Retrieves its SQL expression
5. Executes the SQL against the source database

**Example**: *"What is total revenue?"* → matches `total_revenue` metric → `SUM(orders.total_amount)`

!!! note "A newly saved metric can take a few minutes to be found by name"
    Each query-serving instance keeps a cached copy of a namespace's metrics and reads them again at most once every
    `SERVE_TIER1_LOOKUP_TTL_S` seconds (default `300`). Until then, a question that names a metric created or renamed
    since that read may not be matched by Tier 1 and is answered by Tier 2 or Tier 3 instead; often it appears sooner,
    because a question Tier 1 cannot match also rereads a namespace not read within the interval. To shorten the wait,
    set `SERVE_TIER1_LOOKUP_TTL_S` (a number of seconds from 1 to 3600) in the query-serving runtime's
    environment; a shorter interval means more metric reads against the graph database. See
    [When a metric change reaches queries](metrics.md#when-a-metric-change-reaches-queries) and *Internal Environment
    Variables* in [Deploying](deploying.md).

#### Questions carrying a qualifier fall through to Tier 2

A raw-SQL metric's statement is executed verbatim — Tier 1 does not read a filter,
a grouping, or a time window out of your wording for it. So a question that names a metric
*and* narrows it is only a partial match, and answering it from Tier 1 would return
the **unfiltered** total as though it were the answer to the narrower question.

Tier 1 therefore declines these and lets Tier 2 answer, since Tier 2 generates SQL
and can express the predicate:

| Question | What happens |
|---|---|
| *"What was total revenue?"* | Tier 1 — the metric is the whole question |
| *"What was total revenue for the Gold loyalty tier?"* | Tier 2 — `Gold loyalty tier` is a filter the metric cannot apply |
| *"Compare total revenue to last year, broken down by month"* | Tier 2 — comparison + grouping |
| *"What was total revenue last quarter?"* | Tier 2 — time window |
| *"What was average revenue?"* | Tier 2 — asks for a different aggregate than the metric computes |
| *"How many open claims does AnyCompany have?"* | Tier 2 — your own namespace name is left over too; Tier 1 won't guess whether it filters the data |
| *"Hello. What was total revenue? Thanks!"* | Tier 1 — greetings and sign-offs are padding, not qualifiers |
| *"What was total revenue in yen?"* | Tier 2 — a currency or a percentage asks for a conversion or a ratio the metric does not compute |

The rationale panel names what was left over (*"Matched total_revenue but 'gold
loyalty tier' can't be applied to it; routing to structured query"*), and the trace
records it as a `residual_qualifier_bypass` on the `t1.metric_match` step, so a
re-routed question is never silently indistinguishable from a Tier-1 hit.

##### Tier 2 still gets your governed definition

Declining is not discarding. When Tier 1 steps aside, it hands Tier 2 the metric it
matched — the **formula, its description, its declared dimensions, and the exact part
of your question Tier 1 could not apply** — as authoritative context. Tier 2 then
extends your authored definition rather than composing a replacement for it from the
schema alone.

This matters because the alternative is worse than it looks: without the definition,
Tier 2 re-derives the metric from scratch, so the same business concept can come back
as a different expression on different runs, and the number can drift from the one
your metric defines. Passing the formula forward keeps the governed definition as the
starting point even on questions Tier 1 cannot answer itself.

The `t1.metric_match` trace step reports this as `governedDefinitionForwarded: true`,
so you can confirm the definition was passed on rather than inferring it from the
answer. It is `false` only when the matched metric has no SQL template to forward.

Three consequences worth knowing:

- **Your own company or dataset name is a qualifier like any other.** If your
  namespace is `AnyCompany` and you ask *"How many open claims does AnyCompany
  have?"*, `anycompany` is left over, so Tier 1 declines. Tier 1 deliberately does not
  guess whether that word filters your data or merely names it — it has no schema to
  check against. Tier 2 does, and receives the word alongside the governed formula, so
  it decides. To get the deterministic Tier-1 answer, drop the name (*"How many open
  claims do we have?"*) or pin the tier.
- **A definition-naming phrase is forwarded too.** *"How many active customers do we
  have (using the operational recency-based definition)?"* leaves the parenthetical
  unconsumed, so Tier 1 declines — but Tier 2 gets the `active_customer` formula,
  including the recency rule it encodes, rather than inventing its own notion of
  "active".
- **Deep Reasoning does not run the declined metric either.** If Tier 2 finds no rows
  or fails, and the question falls back to Deep Reasoning, the declined metric is not
  offered to `metric_lookup`, because that tool runs a metric over its whole period.
  If the planner names it anyway, the step returns no rows and points to `nl_to_sql`,
  which can apply the qualifier to the governed definition. Other metrics stay
  available.

Two ways to still get the deterministic Tier-1 answer:

- **Pass the filter as a dimension** — `options.dimensions` is the supported way to
  filter a metric, and a request that carries it is answered at Tier 1 (the values are
  bound into the template as parameters).
- **Pin the tier** — `options.tierOverride: 1` is an explicit instruction to answer
  from the metric path, and is honored as-is. Only the automatic path re-routes.

#### Fragment metrics

!!! note "Governed-metrics API"
    Fragment metrics are part of the governed-metrics API (see
    [Deploying](deploying.md#governed-metrics-api-and-metric-interchange)).

For a fragment metric, Tier 1 reads the question into a call: the values it names, the
conditions on them (*"use the mobile app but not the website"*), numbers and ranges
(*"aged between 18 and 34"*), and a count or a grouping (*"how many … per state"*). A
deterministic matcher reads it, with a closed list of words for each role ("by" groups,
"without" excludes, "at least" bounds a number). The SQL is composed from the metrics'
definitions; no model writes it.

A threshold ("above 0.8") binds to a segment whose number parameter declares that comparison, inside its bounds, or to
a metric whose only parameter is a number ("customers who spent over 50"). The question declines when a noun follows
the number ("more than 6 orders"), because the metric declares no unit, when one number-only metric is given two
different values ("VIP big spenders who spent over 50"), and when it is excluded with two different cutoffs ("not big
spenders and did not spend over 250").

Ask about a fragment metric here, in a question. EvaluateMetrics does not evaluate fragment metrics: a call that
names one is refused `unknown_metric` (see
[Metrics → Evaluating Metrics Directly](metrics.md#evaluating-metrics-directly)).

The matcher fails closed. A word it can't read declines the question, which falls
through to Tier 2, then Tier 3. It doesn't skip the word as filler. These all decline:

- an adverb, auxiliary, adposition, interjection or indefinite pronoun that no list names
  (*"hardly"*, *"might"*, *"about"*, *"nobody"*);
- a verb before a metric's trigger that no list names (*"stopped being interested in
  jazz"*, *"members who signed off in 2020"*), and a trigger that heads another verb
  through "to" (*"housemates that used to use Netflix"*);
- a noun read as a time adverbial that is neither a listed word nor a value (*"every
  year"*, *"every week"*), and *"each year"* where the catalog has a year dimension;
- a stored value that is a negating word (*"housemates where none use Netflix"*).

The LLM matcher (on by default; see
[Deploying → Tier-1 LLM matcher](deploying.md#tier-1-llm-matcher)) reads a question
the deterministic matcher declines, unless the decline is final (a shape Tier 1 refuses
whoever reads it, such as the wording above). The model only proposes an intent: every value,
number and word of it is confirmed against the governed catalog, and anything that is not
confirmed declines to Tier 2.

A request with `options.dimensions` skips the fragment path where the namespace has fragment metrics; the raw-SQL
path and Tier 2 bind the dimensions.

The fragment path reads questions in English only. In a namespace whose preferred
label language is another one, it is skipped, with the value index it reads, and
the question goes on to the single-metric match (serve logs
`tier1_fragment_language_unsupported`).

### Tier 2 — Structured Query (NL-to-SQL)

**When**: No metric matches, but the question can be answered from source tables

Two sub-strategies:

- **VKG (Virtual Knowledge Graph)**: Translates NL → SPARQL via the ontology, then SPARQL → SQL via Ontop mappings
- **NL-to-SQL**: Direct natural language to SQL translation using the catalog schema

The metric definitions Tier 2 is given as context, and metric search, cover the metrics created with CreateMetric or
UpdateMetric, the OSI import or the metric-record import. A metric that exists only in the governed model (written by
ImportMetrics) is answered through EvaluateMetrics and Tier 1, not through Tier 2's metric context.

The SQL Firewall validates all generated SQL before execution (only SELECT allowed, table/column access controls enforced).

The primary guardrail anonymizes personal data in the question before the SQL writer sees it: email addresses, phone numbers, US Social Security numbers and card numbers become `{EMAIL}`, `{PHONE}`, `{US_SOCIAL_SECURITY_NUMBER}` and `{CREDIT_DEBIT_CARD_NUMBER}`. Names are left as written in the question, because a question names the entities it asks about, and are masked in the answer (`{NAME}`). NL-to-SQL never runs SQL whose string literal contains one of these placeholders (a placeholder assembled from pieces, for example by concatenation, is not caught): the attempt counts as a failed generation (trace step `t2.sql.failed`, reason `guardrail_masked_literal`) and the question moves on to the next strategy or tier, which may still not be able to answer it. If an earlier attempt for the same question already returned a clean empty result, that result is the answer. The same refusal is made by the writer-first SQL agent — its shared execution step refuses a masked statement before it runs, so the agent cannot drop the masked filter and return an unfiltered result instead (`t2.sql.failed`) — and, over SPARQL string literals, by the native SPARQL strategy (`t2.sparql.failed`) and the VKG (Ontop) strategy (`t2.vkg.failed`), all with the reason `guardrail_masked_literal`. Deep Reasoning's structured `nl_to_sql`/`nl_to_sparql` tools and the hybrid candidate query reuse these same strategies, so they are covered too. A governed SPARQL metric's own authored query (run as written, with no dimensions) is not gated, because a guardrail placeholder cannot appear in a stored definition. See [PII masking in questions](deploying.md#pii-masking-in-questions).

Two kinds of strategy result are never used as the Tier 2 answer while another strategy or Tier 3 can
still run, on every Tier 2 path: the default `nl_to_sql_first`, `ontop_first`, a pinned strategy, the
parallel `best` mode and Deep Reasoning's structured tool.

- **No mapping (`degenerate_no_mapping`).** When the SPARQL matches no R2RML mapping, Ontop compiles a
  placeholder query (`SELECT 1 AS uselessVariable ...`) that carries no data. Tier 2 rejects it (trace
  step `t2.vkg.failed`, reason `degenerate_no_mapping`) and tries the next strategy, or Tier 3 when none
  is left. A pinned `strategy: "ontop"` whose query matches no mapping now falls through the same way
  instead of returning the placeholder row as an answer. The reasoning panel explains the rejection.
  With `tierOverride: 2` nothing runs after Tier 2, so there the placeholder row is the answer when no
  other strategy answered, except with `best` (see the `strategy` notes above).
- **Empty with low confidence (`empty_low_confidence`).** A query that returns no rows with confidence
  below the Tier-2 threshold (`TIER2_CONFIDENCE_FLOOR`, default 0.3) is more likely wrong than truly
  empty, so it is rejected the same way (trace step `t2.sql.failed`, `t2.sparql.failed` or
  `t2.vkg.failed`, with a plain-language `message`). The parallel `best` mode records the step for
  such a candidate even when another candidate wins. An empty result at or above the threshold is
  kept as a real "no data" answer.

Neither strategy answers a question about a term that no table maps, such as a class or
attribute added in the Ontology designer: it declines, and the question goes on to
Tier 3 (see the `strategy` notes above).

A question the tables cannot answer for another reason gets a refusal instead of a
number read from another entity's column or from the nearest period: a field refusal
(`NOT_ANSWERABLE_FIELD`) when no column of the entity asked about holds the measure, such
as a cost, or a range refusal (`NOT_ANSWERABLE_RANGE`) when the question names a period
outside the data range or snapshot date that a table's description states, which a
steward writes. A range refusal is the answer. A field refusal is the answer only
when the namespace has no document source (one whose sources cannot be read counts as
having one); otherwise the question goes on to Tier 3, where a document may hold the
measure. With `best`, another strategy's real answer beats a refusal, and with
`tierOverride: 2` a refusal is the answer. With the
`nl_to_sparql` engine in the chain, a refusal below 0.3 confidence is kept like any
other low-confidence answer, and a later engine's answer beats it. A term with no table
mapping is declined as above even when it is a measure or the question names a period
outside the data.

Two more NL-to-SQL behaviours are worth knowing:

- **A count of zero from a guessed category gets one correction.** A `COUNT` that comes back `0` (or an
  aggregate row that is all `NULL`) is treated as the aggregate form of "no rows". When a `WHERE` value
  was the model's own guess rather than one of the user's words — a category label the data stores
  differently, such as `'Helicopter'` where the column holds `HELI` — Tier 2 reads that column's stored
  values (through the same firewall and access checks as the question) and runs ONE corrected query with
  those values in the prompt, so the right code is used. A zero whose filters are all the user's own
  words is the correct "no such thing" answer and is returned as-is. A `SUM`/`AVG`/`MIN`/`MAX` of `0` is
  a real figure, not emptiness, and never triggers this.
- **"Cannot answer" is a plain-text refusal.** When a refusal above is the answer, Tier 2 returns a
  Tier-2 result whose answer is a short plain-text explanation, with confidence `0` and no result row —
  not an error and not an empty table.

#### Periods outside the data range a table states

The writer reads a table's data range or snapshot date from the class description in the accepted
ontology. Induction copies it there from the table's catalog comment or your
[steward edit](sources.md#editing-metadata-as-a-steward), so an edit takes effect only after you
re-induce and accept the ontology. Nothing checks that range against the rows, so the description is
the only guide:

- **A period wholly outside the range is refused.** Asked for March 2031 when the description says
  the table covers 2026-01 to 2029-12, Tier 2 does not use the nearest month or answer `0`. It returns
  the plain-text refusal above, for example *"March 2031 is outside the data; plan covers 2026-01 to
  2029-12"*. This refusal is final: it does not fall through to Tier 3, whatever the confidence and
  whether or not the namespace has documents.
- **A period partly inside the range is answered for the covered part by NL-to-SQL.** Asked for
  2026-05 to 2026-08 when the table covers 2026-06 to 2026-12, NL-to-SQL totals 2026-06 to 2026-08 and
  adds a last column, `note`, such as *"2026-05 is outside the data; sales covers 2026-06 to
  2026-12"*. The uncovered part is not counted as `0`. No note is added when the question names no
  period. Ontop still refuses a period that is not wholly inside the range.

If a description states a range that is too narrow or out of date, questions about the missing
periods are still refused. Fix it by editing the table description, then re-induce and accept the
ontology so the class description matches.

### Tier 2 — Structured Query (NL-to-SPARQL)

**When**: No metric matches, and the namespace has a verified `RDF_SPARQL` graph
source (see the [Sources Guide](sources.md#registering-an-rdfsparql-graph-source)).

How it works:

1. **Find classes.** Vector search finds the graph classes that match the
   question. Only classes from an uploaded ontology that names a graph source
   (`coa_import:dataSourceName`) are used.
2. **Write SPARQL.** The LLM writes a SPARQL query from those classes and their
   properties. The prompt also lists the ontology's declared sub-properties and
   subclasses, and says the store does not infer (see step 5).
3. **Pick the source.** The query runs on one graph source: the one you pin with
   `options.dataSourceId`, or the source of the best-matching class, or the only
   graph source in the namespace.
4. **Check.** The SPARQL Firewall checks the query.
5. **Check that its terms hold data.** A graph store does no RDFS/OWL inference: a
   triple stored with a sub-property is not also stored with its parent. So a query
   that names a parent the data doesn't hold would return no rows, and a count of 0
   that reads as a valid answer. Before the query runs, each property or class it
   names that has declared children is checked with an `ASK` on the source, through
   the firewall. Answers are cached per source and term for 10 minutes.
   - A term with no data whose children hold data gets the query rewritten once,
     naming those children. If the rewrite still names such a term, the strategy
     declines (`sparql_unstored_term`, in the `t2.sparql.validate` step) instead of
     answering 0.
   - A term with no data whose children hold none either is left alone: 0 may be the
     true answer.
   - Predicates your grant denies are left out of the hierarchy, so they are never
     checked, hinted or named in the trace.
   - A schema predicate (`rdfs:` or `owl:`, except labels, comments, `rdfs:seeAlso` and
     `owl:sameAs`) matches nothing, because the ontology is not in the queried graph: it
     gets the same rewrite and decline.
   - If a term can't be checked, the query runs as written.
6. **Run.** The query runs directly on the source's endpoint. There is no SQL, no
   Athena and no VKG on this path.

The SPARQL Firewall allows only read queries (`SELECT`, `ASK`, `CONSTRUCT`).
`DESCRIBE` is refused, because a row `LIMIT` bounds the resources it describes, not
the triples it returns. It keeps the query inside the source's named graph, adds a
row `LIMIT`, and rejects `SERVICE` (federated queries to other SPARQL endpoints are
not supported). A `CONSTRUCT` result is also capped at the same number of triples,
since a `LIMIT` bounds solutions, not the triples a template makes from them. A
rejected query is a miss, and the next engine is tried.

If the graph source fails to answer (connectivity, authentication or a SPARQL error),
the strategy is a miss too. The trace step `t2.sparql.execute` then shows the error
type and an `errorRef`; the matching `sparql_strategy_exec_failed` log line carries
the same `error_ref` with the details, which the response itself never includes.

The response names the source that answered in `dataSources`.

### Mixed namespaces (SQL and graph sources)

A namespace can have SQL sources and graph sources at the same time. Each engine
sees only its own classes:

| Engine | Sees |
|---|---|
| NL→SQL, Ontop | Classes mapped to SQL tables (from induction) |
| NL→SPARQL | Classes bound to a graph source (from an uploaded ontology) |

With the default `nl_to_sql_first`, the engines run one after another: **NL→SQL →
NL→SPARQL → Ontop**. The first confident answer wins, and the rest do not run.

Things to know:

- **One engine answers each question.** Results from SQL and from the graph are not
  combined. A question that needs data from both sides at once cannot be answered
  in one query.
- **The order decides the answer.** If both sides hold similar data (for example a
  `Customer` table and a `Customer` class in the graph), NL→SQL usually answers
  first. Pin `strategy: "nl_to_sparql"` to ask the graph.
- **Links between the sides are not used.** A grounding link such as
  `induced:Customer rdfs:subClassOf graph:Customer` is kept in the ontology, but
  neither engine follows it.
- **Use different class IRIs on each side.** Do not reuse an induced class IRI in an
  uploaded graph ontology.

### Structured Query execution paths (Tier 1 & Tier 2)

Once SQL is validated, the serve layer routes it to the cheapest correct engine —
this is automatic and requires no configuration:

- **Direct JDBC** — a **single-source** query against a direct-SQL-capable database
  (PostgreSQL, Redshift, MySQL, SQL Server) executes straight over the engine's native
  async driver. This is the low-latency path (~20–50 ms typical). The Trino SQL is
  transpiled to the engine's own dialect first (e.g. `LIMIT`→`TOP` for SQL Server), and
  a root-level row cap is applied. A bare (schema-less) table on this path is qualified
  to the source's single onboarded schema, or refused when it can't be placed (several
  or no onboarded schemas); MySQL is scoped by its connection database. See the
  [Sources Guide](sources.md#direct-sql-vs-athena-federated).
- **Athena federation** — **cross-source** queries, and any source without a direct
  path (Glue-catalog sources, and the Oracle/Snowflake JDBC engines, which have no
  direct-SQL driver), execute through the Athena federated catalog
  (~500–800 ms typical). This is the fallback whenever the direct path can't serve the
  query, so a request always resolves.

The choice is derived from the source's `queryEngine` (set at onboarding) and the query
shape (single- vs cross-source); see the [Sources Guide](sources.md#direct-sql-vs-athena-federated).

On the federated path, every table in a cross-source query is rewritten to its full
`catalog.schema.table` name before execution. Athena's per-query catalog/database
context supplies defaults for *unqualified* names only, so it can name just one
source at a time; the three-part form is context-independent and is what lets one
statement reach two sources at once.

One case cannot be rewritten: if two of a namespace's sources expose a table with the
**same name** and the query names it bare, there is no way to tell which source is
meant, and the query fails with an explicit error rather than silently reading the
wrong table. Re-inducing the namespace fixes it — the regenerated mappings carry
schema-qualified names (`"public"."customers"`) for any name two sources share, and
queries then resolve normally. Namespaces with no such collision are unaffected and
need no re-induction.

On the NL→SQL strategy, the SQL writer is shown every same-named table, each with
the database it lives in where serve can place it, so it can name the one the question
means (`crm.customers`); such a reference runs against that table. A query that still
names the table bare, or qualifies it with a database or catalog that holds none of the
candidates, is refused, and the error lists the candidates, e.g.
`table reference 'customers' is ambiguous: it could be any of crm.customers,sales.customers`.

Retrieval keeps only a few tables per question, so it can return one copy of a name
that several of the namespace's Glue databases hold (one `ds` table per study, say).
Serve checks which of the namespace's own databases hold each name the writer is
shown. If some of them did not reach the prompt, the writer is told every database
that holds the name, with none singled out, so a question that names one of them
(`sdtm_cs101.ds`) runs against that one. A bare reference is refused, and the error
lists every database that holds the name, not only the retrieved ones. This keeps one copy's rows from being
returned as the answer for all of them. A name held by one database only is
unaffected, and so is a namespace with a single Glue database. Tables in JDBC sources
cannot be listed this way, so only Glue databases are counted.

### Tier 3 — Knowledge Retrieval

**When**: The question requires unstructured knowledge or graph traversal

- **Vector search**: finds relevant context from embedded ontology entities and documents
- **Graph traversal**: walks the Neptune knowledge graph for connected concepts
- **Synthesis**: combines retrieved context into a natural language answer using Bedrock

> **Latency note.** Tier 3 synthesis is an iterative retrieve-and-reason loop and
> routinely runs **20–90 s** end to end — longer than the default 29 s REST ceiling. Query
> Tier 3 over the [streaming endpoint](#streaming-recommended-for-interactive-query),
> not the synchronous REST endpoint, or it will return `rest_deadline_exceeded`.

## Access Control on Queries

Authorization runs at **two** points, so that surfaces which never generate SQL are
covered as well as those that do:

1. **Namespace admission gate (Cedar)** — before anything is dispatched, the caller's
   roles are resolved from the validated token and Cedar decides whether they may
   `query` the requested namespace at all. This applies to **every** namespace-scoped
   surface: the full query path (Tier 1/2/3) and the isolated `translate`, `kbSearch`
   and `graphTraverse` operations. A caller with no grant on the namespace is
   rejected with `403 Access denied` before any retrieval runs.
2. **SQL Firewall (Tier 1/2 only)** — for queries that execute SQL, the firewall
   validates the statement and enforces per-user table allowlists and column
   denylists, then applies the Cedar namespace policy again as a final gate.
   The same table allowlist filters the table names listed in the query trace
   and response metadata, so a caller never sees tables outside their grant.
3. **Metric allowlist** — restricts which metrics a user can resolve (if configured). A metric
   outside the grant answers as one that does not exist, in matching, traces and Tier 3 alike; see
   [Deploying → Metric grants](deploying.md#metric-grants-allowedmetrics) for the exceptions.

The admission gate is what protects the paths that produce no SQL — Tier 3 document
retrieval, graph traversal and synthesis, plus the isolated retrieval operations. It
fails closed: if the caller's grant exists but cannot be read, the request is
rejected with `503` (`GrantUnreadableError`, retryable), and if the grant lookup
itself fails, with `502` (retryable), rather than served, and in production a caller with no resolved
roles is denied.

In the web console's Playground, an error is shown by its error type in the
console's language (for example 「アクセスが拒否されました」 in Japanese), with the
server's own message underneath when it adds detail, such as the table names in
an ambiguous-reference refusal. Outcomes that would fail the same way again — an
access deny, an ambiguous reference, a missing namespace, no result — are shown
without a **Retry** button; timeouts and other transient errors keep it.

> **Note:** `DescribeSchema` and `ListMetrics` do not pass through the Context
> Manager. They are authorized by the API Gateway Cedar authorizer (and, for MCP
> callers, by a per-tool Cedar check) against the same namespace roles.

These restrictions are configured via [Namespace Management Guide](namespaces.md) permissions.

## Sessions and Conversation History

The Playground maintains conversation sessions:

- Sessions persist across page reloads
- Multi-turn context enriches subsequent queries (the system remembers what you asked before)
- Session history is stored in DynamoDB with user ownership validation

A complete question is answered as you typed it, even after earlier turns. Only a follow-up that depends on the previous question is read together with it. For example, after "How many customers bought jazz?", the question "How many customers in Denver?" is answered on its own, while "Bought rap?" or "In Denver?" is answered as "How many customers bought rap?" or "How many customers bought jazz in Denver?".

## Translate and Search APIs

In addition to full query resolution:

- `POST /namespaces/{namespaceId}/translate` — translate NL to SPARQL without executing (**TranslateSPARQL**). A well-formed question the translator cannot turn into SPARQL (for example, when the namespace maps no ontology class the question can reach) returns `200` with an empty `sparqlQuery` and a confidence score of 0; this is a successful result. `QueryTranslationError` is returned only when translation itself fails (timeout or exception).
- `POST /namespaces/{namespaceId}/sparql`: run your own SPARQL `SELECT` or `ASK` over the VKG with your table grants, at most 1,000 rows in 20 seconds (**RunSparqlQuery**; the Ontology designer's query console uses it). A query whose answers need an IRI that is not a class or property of the deployed ontology, a class no table maps, or an attribute or relationship added to a mapped class in the Ontology designer gets 400 `ValidationError` naming each one; any other query that no table mapping matches gets 400 `ValidationError` "No table mapping matches this query, so the VKG cannot answer it." A query that reads a column the source no longer has, because a re-scan removed it while the deployed ontology version still maps it, gets 400 `ValidationError` too: "Column customer.home_state is not in the source, so the query cannot run. The deployed ontology version still maps it: re-scan the source and deploy a version that does not map it." The message names the table and column only to a caller who also holds `viewSource`, and the column alone when serve cannot tell its table from the SQL; any other caller gets "A column this query reads is not in the source, so the query cannot run." with the same remedy. A query that fails at the source for another reason gets 502. It needs `viewOntology` on the namespace, as well as `query`: a caller without it, such as a `data-analyst`, gets 403. The executed SQL comes back only to a caller who also holds `viewSource`, without `includeDebugInfo`; when the rights cannot be evaluated, the query is refused. While the VKG still serves another ontology version than the deployed one (right after a deploy, or after a failed reload), it answers 503 with a message that names both versions
- `POST /namespaces/{namespaceId}/kb/search` — semantic search across the knowledge base (**KBSearch**)
- `POST /namespaces/{namespaceId}/graph/traverse` — traverse the knowledge graph (**GraphTraverse**)
- `GET /namespaces/{namespaceId}/schema` — discover the queryable schema (**DescribeSchema**)

`TranslateSPARQL` answers a question about a term no table maps with 400
`QueryTranslationError` "Could not generate SPARQL for this query": its SPARQL writer
declines such a question, as the `strategy` notes above describe, instead of writing a
query that stands in for the term.

`KBSearch` identifies a document in two different ways. `sourceDocumentId` is
the opaque, unique source identity; use it to correlate chunks from the same
indexed document. `sourceDocumentName` is the human-readable original file
name for display. Names are not unique: two document sources can contain a file
with the same name while returning different `sourceDocumentId` values.

`KBSearch` accepts `topK` (1–100, default 10) and `minScore`. `sourceFilter`
and `entityFilter` are not supported yet: a non-empty value is rejected with
`400` rather than returning unfiltered chunks.

`KBSearch` and the vector search of Tier 3 answers return chunks only from the
committed run of each document source, the run of its last completed ingestion.
An ingestion that is still running, was stopped or failed, or was replaced by a
later completed one is not searched, and neither is a source that is being
deleted. If the namespace's list of document sources cannot be read, or holds
items that contradict each other, `KBSearch` returns `502` instead of unfiltered
chunks. A Tier 3 answer is then returned without those chunks, with `partial`
set to `true` and a `metadata.degradedSources` entry with reason
`source_inventory_unavailable`.

The GraphRAG strategies of Tier 3 follow the same rule for the passages and
statements they return, and report an unusable source list the same way. So do
the Deep Reasoning tools. `read_document` reads the text the committed run was
built from, not the file as it is in S3 now: a file edited after the run shows
its committed text, and a file added after it is not read. It reads `.txt` and
`.md` files, the types ingestion keeps as text; other documents are read
through their chunks. When `read_document` cannot locate or read the committed
text of a document, it does not read it, and the answer carries a
`metadata.degradedSources` entry with reason `committed_text_unavailable` and
`partial` set to `true`.

Entity names and relationships are not filtered yet: they are shared between
runs, so an answer can still name an entity or a relationship that only a
hidden ingestion extracted.

`GraphTraverse` requires `startUri`, an absolute `http(s)` IRI or a `urn:` name
of at most 2048 characters. Traversal follows edges up to `maxDepth` hops from
`startUri` (1–5, default 2) and returns at most `maxResults` entities (1–1000,
default 100), the same results for the same request. Every hop follows
`direction` (`outgoing`, `incoming`, or `both`, default `both`) and, when
`relationshipFilter` is non-empty, only the listed predicates; otherwise every
predicate except `rdf:type`, `rdfs:label` and
`https://ontology-workbench.local/vocab#definedBy` is followed. A
`relationshipFilter` value that is not an absolute `http(s)` IRI or a `urn:`
name matches no predicate. XSD, RDF, RDFS and OWL terms such as `xsd:string` or
`owl:Thing` are never visited, so a shared datatype does not link unrelated
classes. The default skips `definedBy`, the link from every class and property
to its ontology node, so a traversal that starts at the ontology node finds
nothing unless `relationshipFilter` names `definedBy`.

The response lists the discovered entities, not `startUri` itself. Each entity's
`label` is its `rdfs:label` in the namespace language, or `""` when it has none.
Traversal reads the namespace's published ontology graphs (those that declare an
`owl:Ontology`) and its governed-metrics graph.

Two ceilings bound a response. Every entity admitted at one depth is expanded at
the next, but a request returns at most `maxResults` × 20 relationships (at
least 50, at most 5,000); once that many are found, traversal stops, so entities
reachable only beyond them are not returned. The whole traversal shares a
25-second budget, and a traversal that cannot finish within it fails with
`DataSourceUnavailableError` instead of returning a partial result.

Query responses expose graph evidence in `graphContext`, using the existing
Smithy shape:

```json
{
  "graphContext": {
    "entities": [
      {
        "uri": "https://example.com/entities/acme",
        "label": "Acme",
        "type": "https://example.com/classes/Company",
        "properties": {
          "supportingStatements": "[\"Acme acquired Example Corp.\"]"
        }
      }
    ],
    "relationships": [
      {
        "sourceUri": "https://example.com/entities/acme",
        "predicateUri": "https://example.com/predicates/acquired",
        "targetUri": "https://example.com/entities/example-corp",
        "predicateLabel": "acquired"
      }
    ]
  }
}
```

`properties` is a string-valued map. Its reserved `supportingStatements` value
is therefore a JSON-encoded array of graph-only evidence strings; decode it
before use, for example with
`JSON.parse(entity.properties.supportingStatements)`. These statements are
retrieved text, so `includeSupporting: false` omits them along with
`supportingContent`; the entities, their other properties and `relationships`
are still returned. The service retains at
most 100 statements per entity, limits each statement to 1,000 characters and
2,000 UTF-8 bytes, and caps all statements in an assembled graph context at
4,000 characters and 6,000 UTF-8 bytes. Statements that exceed a bound are
truncated without splitting a UTF-8 code point and may end with an ellipsis. The
same bounds are applied when a stored session is restored, so a record written
before they existed is returned bounded too.

An agentic edge-typed traversal reads at most 100 supporting-statement rows per
tool invocation. The graph query returns one statement per row under a hard
limit instead of aggregating an entity's unbounded statement fan-out. Reaching
that limit, or the character/UTF-8 byte budget above, adds a degraded source and
sets the response `partial` flag.

A single `graphContext` carries at most 200 entities and 500 relationships.
Agentic reasoning retains at most 10 relationships per entity in its bounded
working set. Reaching that working-set cap, or discarding graph evidence while
assembling the response (over the 200-entity or 500-relationship bound, an
entity with no `uri`, or a relationship the graph carries with no predicate
identifier), adds a `metadata.degradedSources` entry and sets `partial` to
`true`; response-assembly drops also record a `degraded` processing-trace step.
An empty `relationships` list with no such entry means no relationship was
found.

Session history uses a tighter persistence budget than the live response and
retains at most 200 relationships. If that count cap or envelope-size compaction
discards relationships, the restored turn is marked `partial` and includes a
`session_persistence` entry in `metadata.degradedSources`; it is never presented
as complete.

Tier-3 responses now carry relationships only in the top-level
`graphContext.relationships` list, as the contract defines. The previous runtime
nested them under each entity instead, so a client that read entity-nested
relationships has to read the top-level list.

A property-graph edge may carry only a human-readable predicate string. Such an
edge is still returned, with a stable tenant-scoped synthetic `predicateUri` in
the `urn:coa:graph-predicate:` scheme derived from that string. Use it as an
opaque identity for correlating edges within one namespace; it is not an ontology
predicate IRI, and the readable form remains in `predicateLabel`. The identifier
uses collision-resistant hashes; like any hash-derived identifier, it is not a
mathematical uniqueness guarantee.

### Tier-3 `supportingContent`: renamed fields and deprecated aliases

The documented names are unchanged, but the Tier-3 runtime previously emitted two
fields that were never in the contract. Where it sent `sourceDoc` and `label`, it
now also sends the contract's `sourceDocumentId` and `sourceDocumentName`:

| Previous runtime field | Read this instead |
|---|---|
| `sourceDoc` | `sourceDocumentId` |
| `label` | `sourceDocumentName` |

`sourceDoc` and `label` are still emitted, unchanged, as **deprecated aliases** in
the first release that contains this change, so a client that reads them keeps
rendering citations. Migrate to `sourceDocumentId` / `sourceDocumentName` during
that release; the aliases are removed in the release that follows it, and that
release's notes will say so.

Internal Python names such as `supporting_statements`, `source_doc`, and
`source_doc_name` are not wire fields and never were.

On the standard (non-agentic) Tier-3 paths, `supportingContent` lists exactly the
document chunks the answer was generated from: at most five, in retrieval order.
In Standard mode with the lexical-graph retriever (the default), a document with
chunks left out of the five also gives the model the statements the graph extracted
from it, as evidence: a shown document with chunks cut, and up to two further
documents that got no chunk among the five (so a long top-ranked document cannot
crowd out the one that states the answer). At most five such statements are used per
question, and they are not listed in `supportingContent`.
When a retrieval guardrail is configured, the five chunks are screened and a
chunk it blocks is dropped, not replaced, so a response can carry fewer than five
entries even when more were retrieved. `graphContext` likewise never carries a
supporting statement the retrieval guardrail blocked or did not screen.

Deep Reasoning screens its answer step's retrieved document chunks and graph
statements with the same retrieval guardrail: a blocked piece is left out of the
answer, of `supportingContent`, and of `graphContext`. Its planner reads documents
unscreened to decide what to do next, but the grounded working answer it writes
from them is itself screened with the same guardrail before the answer step uses
it in the prompt or falls back to it on a synthesis timeout; if screening blocks
it or fails, it is dropped. A result whose synthesis timed out or errored carries
no `supportingContent` or `graphContext`, because no screened set was produced.

`DescribeSchema` returns the classes and properties currently loaded into the namespace's ontologies, so a caller can find the entities available before writing a query. Optional query params: `includeProperties` (default `true`) to include class properties, and `maxResults` (1–1000) to cap the class count. Classes that are mapped to tables (queryable through SQL) are listed first, then the rest by label, so foundational ontologies loaded alongside do not crowd them out of the page. The MCP tool's `classFilter` matches an exact class IRI or an IRI namespace ending in `#` or `/`, and is applied before `maxResults`. The same schema is what the MCP `describe_schema` tool exposes — REST and MCP read from one source.

See these operations in the [API Reference](#/api-reference) for their full request/response schemas.

## Troubleshooting

| Symptom | Likely Cause | Fix |
|---------|--------------|-----|
| 403 Access Denied | No role grant for this namespace | Grant the user a role via Permissions |
| Empty results | No metrics/ontology defined | Connect sources, define metrics, or induce ontology first |
| SQL Firewall denied | User's grant restricts access to referenced tables | Update the user's table allowlist |
| `Function '<name>' writes an argument back as SQL when the statement is rendered for an engine` | The query passes a name, a time unit, a digest size or an interval step as text where the engine's renderer writes that text back as SQL — for example `STRUCT_EXTRACT(c, 'col')`, `DATE_TRUNC('<not-a-unit>', ts)`, `SHA2(x, '<not-a-size>')` or `GENERATE_SERIES(1, 1, '<not-an-interval>')`. A name hidden in such a string would reach the database as an identifier. | Write the column, unit, size or interval directly rather than as a string. The unit, digest-size and interval-step checks honour a log-only trial with `SQL_FUNCTION_POLICY=log`; the identifier-building functions (`DYNAMIC_IDENTIFIER`, `XMLELEMENT`, `JSON_TABLE`, `STRUCT_EXTRACT`, `GAP_FILL`) are always refused. |
| `Function not allowed: <name>` | The query calls a function outside the per-dialect allowlist (an unknown/user-defined function, or a schema-qualified or quoted-identifier call) — or a function on the always-on dangerous-function denylist | Rewrite the query to use a recognised built-in. To find such calls before enforcing, run a log-only trial with `SQL_FUNCTION_POLICY=log` (allowlist only; the denylist still rejects dangerous functions). |
| `… is not a column of '<table>' and reads as a whole-row reference …` / `Qualified name '…' is not a column of its source` | A qualified name (`alias.name`) is not a real column of the relation its qualifier names; PostgreSQL/Redshift would run it as a function call on the row. | Use a real column name. For a CTE, derived table, `LATERAL`, `VALUES` or row generator (`UNNEST`/`generate_series`), declare the columns, e.g. `UNNEST(arr) AS t(a, b)`. |
| `NATURAL JOIN is not allowed in a query over '<table>', which has restricted columns` | The query has a `NATURAL JOIN` (anywhere, including a CTE or subquery) and reads a table with a column denylist, so the firewall cannot prove the join columns exclude denied ones. | Write the join with an explicit `ON` condition, or `USING` on columns that are not denied. |
| `the columns of '<table>' are not available …` / `… could not be read …` | Under a column denylist the firewall could not read the table's columns (never scanned, the catalog asset is missing, or the engine catalog lookup failed), so it fails closed. | Rescan the source so the table's columns are recorded; a column added since the last scan is queryable after the scan plus the cache TTL (`SCL_TABLE_COLUMNS_TTL_S`, default 120 s). If this denies legitimate traffic across a tenant during an incident, `SCL_SQL_FIREWALL_STORED_NAME_RULE=off` turns the stored-name rule off — an emergency switch only: it restores the behaviour in which `c.row_to_json` on PostgreSQL and Redshift can read denied columns. |
| `Qualified name '<name>' is a blocked function on this engine` | A qualified name on a stored table spells a function on the always-on dangerous-function denylist (`c.pg_read_file`, `c.query_to_xml`). It is refused without reading the table's columns, so a table whose column is genuinely named that is refused too. | Rename the column, or project it through a view under a different name. |
| `The statement sent to the engine reads references the checked statement did not: …` | The grant, namespace-scope and catalog decisions were taken on the query as written; the text the executor finally sends (dialect transpile, schema/catalog qualification, row limit) reads a table or column the checked text did not — typically because a string argument was written back as SQL. | Not caller-fixable in general: rewrite the query without the function whose string argument is re-rendered (the message names the added reference), or report it. Nothing was sent to the engine. |
| `The statement sent to the engine reads a relation the checked statement did not` | The same check, for a relation the firewall cannot attribute to a stored table (a table function or pass-through query introduced by the render). | Read from named source tables instead. |
| 504 Timeout / `rest_deadline_exceeded` | Query did not finish within the REST deadline (about 28 s, just under the hard 29 s API Gateway ceiling) — common for Tier 3 synthesis (20–90 s) | Use the [streaming endpoint](#streaming-recommended-for-interactive-query) (170 s budget), lower scope via `tierOverride`, or simplify the question. Not a connectivity failure — the query may still be completing server-side. |
| "No tier produced results" | Question doesn't match any resolution strategy | Rephrase, or ensure relevant data is modeled |
