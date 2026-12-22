# Context Manager

Serve layer orchestration service hosted on Bedrock AgentCore Runtime. Receives queries from consumer surfaces (Data Layer API Lambda, Playground WebSocket, MCP) and coordinates downstream services through tiered resolution.

## Endpoints

### POST /invocations

Standard AgentCore entrypoint for synchronous request/response. Its body has the fields of the [request message](#request-message) below.

#### Requests without a token

A request without a token identity (no token, or a token without a `sub` claim, even one with an `email`) whose body parses as JSON is refused before serve initializes anything, so the answer is the same whatever state the service is in: one `Unauthorized` event with `statusCode` 401 (a typed SSE `error` event when `stream` is true), and nothing after it. The HTTP status stays 200: bedrock-agentcore 1.18.1 sends an async-generator entrypoint as an HTTP 200 event stream, and passes an HTTP status through only for a `Response` that a non-generator handler returns. The data-layer REST API turns the event's `statusCode` into its own HTTP status.

A body the SDK cannot parse never reaches serve, token or not: bedrock-agentcore 1.18.1 answers one that `json.loads` rejects with a `JSONDecodeError` (an empty body, one that is not JSON) with HTTP 400 `Invalid JSON`, bytes it cannot decode with HTTP 400 `Invalid encoding`, and one nested too deeply or holding an integer of more than 4,300 digits with a plain-text HTTP 500. Some bodies that are not plain UTF-8 JSON do parse, so they reach serve and get the 401 above: UTF-16 and UTF-32, surrogates written in UTF-8, and `NaN` or `Infinity`. With a token identity, a body that parses but is not a JSON object gets a 400 `ValidationError`.

#### Errors

With a token identity, a body whose `namespace` is not a string, whose `profile` is not an object, or, for `getSessionHistory`, whose `cursor` or `limit` is not a number gets a 400 `ValidationError` naming the field. No exception leaves the entrypoint: one that escapes serve's handling ends the answer with one `InternalError` event, `statusCode` 500 and the message `Request failed` (a typed SSE `error` event when `stream` is true), which names none of it. bedrock-agentcore's own event for an escaped exception would carry the exception's text, which can hold a role or memory ARN, and no `statusCode`; the data-layer REST API and the MCP server still answer that event, should it come, with a 500 that names none of it.

### GET /ping

Health check (provided automatically by AgentCore SDK).

### WebSocket /ws

Bidirectional streaming endpoint for the Playground UI. Maintains a persistent connection for multiple request/response exchanges.

**Connection URLs:**

| Access Method | URL | Use Case |
|---------------|-----|----------|
| CloudFront (browser) | `wss://<CloudFrontDomain>/ws` | Playground UI in public deployment mode |
| ALB (VPC-internal) | `ws://<AlbDnsName>/ws` | Services within VPC or private deployment mode |
| Direct VPC endpoint | `wss://bedrock-agentcore.<region>.amazonaws.com/runtimes/<arn>/ws` | Backend services with VPC access |

> **Note:** Browser clients cannot access the VPC endpoint directly. Use the CloudFront or ALB route. Obtain `AlbDnsName` from the `coa-dev-serve` CDK stack output.

**Authentication:** JWT Access Token via `Authorization: Bearer <token>` header. See [infra/README.md](../../infra/README.md#serve-stack-coa-dev-serve) for auth configuration details. User identity (`sub` claim) scopes sessions — each user gets isolated conversation history per namespace. A request without a token identity (no token, or a token without a `sub` claim) is refused with `Unauthorized` (401), whatever a body that parses as JSON says ([Requests without a token](#requests-without-a-token)), unless a local run sets `ALLOW_BODY_IDENTITY=true`.

#### Request message

```json
{
  "query": "What is total revenue?",
  "namespace": "demo",
  "profile": {},
  "options": {},
  "requestId": "optional-caller-id",
  "sessionId": "optional-session-to-resume"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `query` | string (1–4000 chars) | yes | Natural language query |
| `namespace` | string (1–128 chars, `^[a-zA-Z0-9][a-zA-Z0-9_-]*$`) | yes | Target namespace |
| `profile` | object | no | User/session context |
| `options` | object | no | Resolution options (e.g., `tierOverride`) |
| `requestId` | string (1–128 chars, `^[A-Za-z0-9][A-Za-z0-9._:-]*$`) | no | Caller-provided correlation ID; a server UUID if omitted or of any other form |
| `sessionId` | string | no | Resume an existing session. If omitted, session is scoped to `user_id + namespace` automatically. |

#### Connected event

Sent after the first message when a session is created or resumed (requires `MEMORY_ID` configured):

```json
{
  "type": "connected",
  "sessionId": "user-uuid_namespace-id",
  "resumedTurns": 3
}
```

| Field | Type | Description |
|-------|------|-------------|
| `type` | `"connected"` | Event discriminator |
| `sessionId` | string | Session identifier (stable across reconnects for same user + namespace) |
| `resumedTurns` | integer | Number of prior conversation turns loaded from history (0 for new session) |

#### Success response

```json
{
  "result": {
    "tier": 0,
    "confidence": { "score": 0.95, "rationale": "..." },
    "synthesizedAnswer": "...",
    "trace": [
      { "step": "...", "status": "success", "durationMs": 42, "parallelGroup": "t3.retrieve", "wallMs": 790 }
    ],
    "metadata": { "totalMs": 1250 }
  },
  "requestId": "abc-123",
  "sessionId": "user-uuid_namespace-id"
}
```

#### Error responses

Errors are returned as JSON frames on the same connection (the connection stays open):

| Error | Status Code | Cause |
|-------|-------------|-------|
| `ParseError` | 400 | Message is not valid JSON |
| `ValidationError` | 400 | Missing/invalid fields (details included) |
| `AccessDenied` | 403 | No role grant on the requested namespace (admission gate), or caller not authorized for the referenced table(s)/column(s) by the data-level grant profile (SQL firewall deny). Both are terminal with no Tier-3 fallback; the body is generic and the denial reason is logged server-side only. |
| `TimeoutError` | 504 | Resolution exceeded 30s timeout |
| `InternalError` | 500 | Unexpected failure in orchestrator |

Example error frame:

```json
{
  "error": "ValidationError",
  "message": "Invalid request payload",
  "details": [{ "field": "namespace", "type": "missing" }],
  "requestId": "abc-123",
  "statusCode": 400
}
```

#### Connection lifecycle

- Connection remains open after each response — send multiple queries without reconnecting.
- Server never closes the connection due to errors (error frames are sent instead).
- Client closes the connection when done.
- **Multi-turn sessions:** When `MEMORY_ID` is configured, conversation history is persisted in AgentCore Memory (30-day retention). Reconnecting to the same namespace automatically resumes the session with prior context.

#### Example (Python)

```python
from bedrock_agentcore.runtime import AgentCoreRuntimeClient
import websockets, asyncio, json, os

async def main():
    client = AgentCoreRuntimeClient(region="eu-central-1")
    ws_url, headers = client.generate_ws_connection(
        runtime_arn=os.environ["AGENT_ARN"]
    )

    async with websockets.connect(ws_url, additional_headers=headers) as ws:
        await ws.send(json.dumps({"query": "What is revenue?", "namespace": "demo"}))
        response = json.loads(await ws.recv())
        print(response["result"]["synthesizedAnswer"])

asyncio.run(main())
```

## Query Routing

Inbound queries are dispatched through a tiered resolution system:

| Tier | Strategy | Relative Latency | Trigger |
|------|----------|------------------|---------|
| Tier 1 | Governed metric resolution | Fast | A fragment metric call read from the question by the spaCy matcher, or an exact raw-SQL metric name/synonym match **that accounts for the whole question** |
| Tier 2 | Ontology-guided structured query (NL→SQL by default, with Ontop NL→SPARQL fallback) | Medium | Vector search finds ontology classes/properties |
| Tier 3 | LLM-powered synthesis | Slow | Complex, multi-metric, or ambiguous queries |

Routing is a sequential fall-through: each tier answers or falls through to the next (see `docs/query-routing.md`). A Tier-2 result below `EMPTY_RESULT_CONFIDENCE_FLOOR` (0.3, `tier2/strategy.py`) falls through to Tier 3, unless Tier 2 is pinned or the result is a final NOT_ANSWERABLE refusal. Use `tierOverride` in the request `options` field to force a specific tier (1, 2, or 3).

A raw-SQL metric match that leaves part of the question unconsumed (a filter, grouping, time window — or any other leftover token) is a **partial** match: Tier 1 runs that metric's SQL verbatim, so answering would return the broader aggregate. Tier 1 declines these to Tier 2, but forwards the matched metric's formula, description and dimensions plus the unhandled span as authoritative context, so Tier 2 extends the governed definition instead of re-deriving it. See [Residual-qualifier gate](docs/query-routing.md#residual-qualifier-gate) and [Forwarding a declined definition to Tier 2](docs/query-routing.md#forwarding-a-declined-definition-to-tier-2).

Fragment metrics take a different path: the question is read into a call. A fragment metric is read from its governed envelope (the namespace's envelope graph), in the same load as the raw-SQL metrics. The deterministic matcher reads first, with the closed-class word lists in `tier1/lexicon/en/`, and declines any word it can't read. Then the raw-SQL match runs, and only then the LLM matcher (`TIER1_MATCHER_MODE`: `cascade` by default, spaCy first and the model only for a question spaCy declines; `spacy` turns the model off). The model proposes the intent and the grounder confirms every value, number and word against the catalog, declining on anything it cannot. When all three decline, the question falls through to Tier 2, then Tier 3. See [Tier 1](docs/query-routing.md#tier-1).

### Tier-2 strategy selection (`options.strategy`)

A caller can pin how Tier 2 produces its query via the `strategy` field in request `options`. Setting it disables per-query pruning and honors the caller's intent:

| `options.strategy` | Behavior |
|--------------------|----------|
| `best` | Run all applicable strategies in parallel, return the highest-confidence result |
| `ontop` | Only NL→SPARQL (Ontop / VKG) |
| `nl_to_sql` | Only single-shot NL→SQL |
| `ontop_first` | Sequential: Ontop → NL→SQL fallback |
| `nl_to_sql_first` (**default**) | Sequential: NL→SQL → Ontop fallback |
| `deep-reasoning` | **Opt-in only.** A Strands tool-use agent ([`agents/sql_agent.py`](src/coa_serve/agents/sql_agent.py)) that starts from pre-fetched candidate tables and their schemas, discovers any others it needs (`search_tables` / `get_table_schema`), delegates SQL generation (`generate_sql`), then executes + self-corrects (`execute_sql`). It consumes the reusable Tier-2 tools ([`tier2/tools/`](src/coa_serve/tier2/tools/)) and the shared execute-with-authz primitive ([`sql_execution.py`](src/coa_serve/sql_execution.py)) — it has no raw-SQL execution path of its own: `generate_sql` returns a handle and only a generated statement can be executed. It is **never** part of an automatic or fallback chain — it runs solely when pinned explicitly. The loop is bounded by the request deadline and `SERVE_DEEP_REASONING_EXEC_TIMEOUT_S`, not by a turn count. Tuning knobs: `SERVE_DEEP_REASONING_PREFETCH_SCHEMAS`, `SERVE_DEEP_REASONING_EXEC_TIMEOUT_S`, `SERVE_DEEP_REASONING_GRAPH_TRAVERSAL`, `SERVE_DEEP_REASONING_INTENT_REVIEW` (see [Configuration](#configuration)). |

See [docs/query-routing.md](docs/query-routing.md) for the full architecture, decision flow diagram, and threshold configuration.

### Tier-2 answerability filter (mapped classes only)

Tier 2 generates a structured query (NL→SPARQL via Ontop, or NL→SQL) that only resolves against classes with a backing SQL table — i.e. classes carrying the `coa:isMapped` marker written at ingest for R2RML-mapped (structured) classes. Unstructured-induced and foundational-ontology classes have no SQL backing, so exposing them to the prompt makes the LLM author queries that resolve to nothing (silent empty Tier-2 results). Both Tier-2 retrieval paths filter to mapped classes only:

- **Ontop T-Box context** (`tier2/ontop/tbox_context.py`): every class SELECT requires `?class <coa#isMapped> true` (the `_IS_MAPPED_PATTERN` gate) — count/threshold, full-namespace fetch, and entity fetch. Object properties are kept only when **both** domain and range are mapped, so an edge can't reintroduce an unmapped class into the prompt.
- **Properties with no mapping**: deploy marks `coa:isMapped false` on an attribute or relationship (`owl:DatatypeProperty` or `owl:ObjectProperty`) that no PredicateObjectMap maps although one of its domains is mapped, or, for a relationship, one of its ranges (for example an attribute or relationship added to a mapped class in the Ontology designer, or a relationship added from another class into one; the FK walk follows a relationship from either end). Every T-Box property fetch, the join-path query (`query_utils.object_properties_sparql`, shared with the FK walk in `tier2/tools/graph_tools.py`, which also leaves out such columns) and the SPARQL validator exclude it: a generated query that names one is refused with the feedback an unknown IRI gets (`URI not found in ontology`). The validator reads every IRI from the parsed query, so a prefixed name (the empty prefix, `-`, `.`, `%HH` or an escape in the local name included), a full IRI and one relative to `BASE` are all caught, and it reads the namespace's marked properties at most once a minute rather than on every validation. Only `false` is matched, so a namespace deployed before properties were marked keeps every property. The marker comes from the R2RML, which maps no class of a graph source, so only the SQL-backed reads act on it: for `RDF_SPARQL` the T-Box fetches and the join-path query keep a marked property, and the validator of the native NL-to-SPARQL writer (`tier2/sparql/nl_to_sparql.py`) does not refuse it.
- **NL→SQL retrieval** (`tier2/nl_to_sql/sql_generator.py`) and the **Ontop class retrieval** (`tier2/ontop/strategy.py`): the class k-NN search is filtered server-side to documents with a `data_source_id` (`require_mapped=True`, an `exists` filter inside the k-NN query, so AOSS returns the top mapped classes in one round trip; the index is verified at creation to use a filter-capable engine, see `coa_common.opensearch`), so unmapped classes never reach the prompt. The NL→SQL retrieve trace step reports `kept`.
- **Terms no table maps, named to both writers** (`tier2/unmapped_terms.py`): the gates above keep such a term out of the schema, but a writer asked about a term it never saw answers from the closest table or column. So `sql_generator` and `nl_to_sparql` are also given, after the schema, the properties marked `coa:isMapped false` and the unmapped classes of the namespace's induced ontologies that hang off the mapped schema (below a mapped class, or at either end of a marked property; not a parent or equivalent of a mapped class, nor one named like a mapped class, column or join), at most 50, with the rule to reply `CANNOT_ANSWER` instead of a stand-in query. A class of a graph source (`coa:queryBackend "RDF_SPARQL"`) has no table: a name like its own or like one of its attributes keeps no class off the list, and the line of a marked property leaves it out. A decline ends that strategy with a `StrategyDeclined`, and the chain asks the next strategy, then Tier 3. The writers' system prompts also ask for a refusal row (`tier2/strategy.py:not_answerable_kind`): `NOT_ANSWERABLE_FIELD` for a measure no column holds, which the orchestrator sends on to Tier 3 when the namespace has documents and otherwise returns, and `NOT_ANSWERABLE_RANGE` for a period outside a stated data range, which is final. The rule under the list keeps the two apart: a listed term gets `CANNOT_ANSWER` even where a refusal row would apply, and whatever else a refusal row covers keeps it. A namespace without designer edits and without a document class that grounding placed below a mapped class lists nothing and gets the prompts it got before (one without class markers gets no Tier-2 context at all, see below); the `deep-reasoning` tools are not told the terms. See [docs/query-routing.md](docs/query-routing.md#tier-2-retrieval).

Semantics: **absent marker == unmapped == excluded** (no fail-open per class or per namespace). The marker is produced by the Model layer at ingest (see the ontology-engine "Tier-2 answerability marker" note). A namespace with no mapped class — documents only, or a structured induction proposal not yet accepted — gets no Tier-2 structured context and falls through to Tier 3; serve logs `tbox_context_no_mapped_classes` and NL→SQL returns `no_tables_retrieved`, unless the namespace has an uploaded (`user_created` or `user_uploaded`, R2RML-less) ontology: NL→SQL then retries within that ontology's classes only (`retrieve_uploaded` trace step). A namespace built before v0.1.0 (2026-07-31) is in the same state until a version is deployed (its first accept after the update publishes and, by default, deploys one), a fresh structured induction is accepted, or a new namespace is used.

### Executor dispatch (single-source JDBC vs Athena federation)

SQL produced by Tier 1 (pre-compiled metric templates) and Tier 2 (VKG-generated SQL) executes through a `CompositeQueryExecutor` (`clients/composite_executor.py`) that picks the engine per query:

- **Direct JDBC** (`SourceDBQueryExecutor`, asyncpg, ~20–50ms p50) when ALL of: every table is qualified to exactly one catalog, the query resolves to one explicit data source, and the source's registry entry confirms it is JDBC-capable (`queryEngine == "JDBC"` and `queryable == true` — the `has_jdbc_endpoint` gate).
- **Athena federation** (~500–800ms p50 plus engine spin-up) for everything else: cross-source/multi-catalog queries, Glue-native/S3 sources, bare/unqualified table references, or sources not yet provisioned for direct access.

The gate is conservative by construction: any ambiguity (mixed qualified+bare tables, unresolvable source, registry lookup failure) routes to Athena, so a cross-source query can never be misrouted to a single JDBC database. A federated catalog's Glue managed connection that is still starting fails queries with `HIVE_METASTORE_ERROR: ... Please wait until connection is ready`; the Athena executor submits the same SQL again on that error only (at most three attempts, waiting 2 s then 4 s, within the query's timeout) and logs `athena_connection_not_ready_retry` and, when it gives up, `athena_connection_not_ready`. Set `SCL_DISABLE_JDBC_DISPATCH=true` to force Athena-only dispatch (every query then runs on Athena).

Once a query is on the direct-JDBC route (bare tables with an explicit source take this path — NL-to-SQL retrieval supplies the source), a bare, non-CTE table carries no schema, so the source engine's `search_path` (PostgreSQL/Redshift) or default-schema fallback (SQL Server) would otherwise decide what it reads, possibly outside the onboarded schemas (including the engine's system catalog). Before dispatch each bare non-CTE table is therefore qualified to the source's onboarded schema when the source has exactly one, and the statement is refused with `NamespaceSQLScopeError` when the name cannot be placed (zero or several onboarded schemas) or the SQL cannot be parsed; a reference whose CTE binding differs between engines (`WITH Orders AS (...) SELECT * FROM ORDERS`) is refused rather than rewritten. MySQL is exempt — its connection pins the active database — and already-qualified onboarded tables run unchanged. The SQL Server adapter fails closed as a backstop, rejecting any statement that still names a schema-less, non-CTE table.

### Tier-3 partial-failure handling

Tier-3 retrieval (vector search + graph traversal) runs sources in parallel with per-source timeouts. A source that fails or exceeds its timeout does not block the response: it is recorded as a **degraded source** (`metadata.degradedSources`, each entry naming the source and failure type), synthesis proceeds with whatever arrived, and the response carries `partial: true` so clients know the answer was built from incomplete context. Timeouts are tunable via `TIER3_VECTOR_TIMEOUT` / `TIER3_GRAPH_TIMEOUT` (per-source) or `TIER3_PER_SOURCE_TIMEOUT_S` (single default for both); raise them for slow/large namespaces, lower them to bound tail latency.

### Few-shot SPARQL examples (Tier 2)

NL-to-SPARQL accuracy can be improved per namespace by publishing curated translation examples: when `ONTOLOGY_BUCKET` is set, `tier2/ontop/sparql_example_loader.py` loads `ontologies/{namespace}/latest/examples.json` from S3, caches it in-memory, and injects the namespace's examples into the translation prompt in place of the generic built-ins. Missing/empty file or fetch error falls back gracefully to the generic examples — the loader never blocks translation. The artifact producer is the Model-layer publish pipeline; until it emits `examples.json` for a namespace, the fallback is the runtime behavior.

## Security Controls

### SQL Firewall

Authorization gate that evaluates every SQL statement before execution. Used by both Tier 1 (pre-compiled metric SQL) and Tier 2 (VKG-generated SQL). Located at `src/coa_serve/tier2/sql_firewall.py`.

The firewall enforces two layers, in this order:

1. **Safety validation** (always enforced):
   - Only `SELECT` statements are allowed; DDL/DML (CREATE, DROP, ALTER, INSERT, UPDATE, DELETE, MERGE, etc.) is rejected via sqlglot AST parsing.
   - `SELECT INTO` is rejected.
   - Dangerous functions are blocked (`pg_read_file`, `pg_sleep`, `dblink`, `lo_import`/`lo_export`, `copy`, the query-running and relation-dump family `query_to_xml`/`table_to_xml`/`ts_stat`/`lo_get`, the `pg_ls_*` directory listers, and the `pg_stat_statements`/`pg_stat_get_activity` activity readers, etc.).
   - Table functions are blocked in every dialect. Each relation must be a named table, a subquery, or a row generator (`generate_series`, `UNNEST`). A pass-through query such as `TABLE(pg.system.query(query => 'SELECT ...'))` sends the source database a second statement that no check can see, so it is refused, and so are `TABLE(...)` arguments, `OPENQUERY`, `EXTERNAL_QUERY`, `JSON_TABLE` and user-defined table functions. The table, column and namespace-scope checks also refuse such a relation rather than skip it.
   - Comment-based smuggling is neutralized before statement-type detection.
   - Parse failures fail closed (`UnsafeSQLError`).

2. **Data-level authorization** (enforced when the caller's grant profile carries restrictions):
   - **`tableAllowlist`** (`list[str]`) — every table referenced in the query must appear in the allowlist. Schema-qualified references (`public.orders`) are matched against the bare name (`orders`). A bare reference bound to a CTE in scope is excluded; a schema- or catalog-qualified reference, or a bare one outside the CTE's scope, is checked as a stored table even when a CTE shares its name (`WITH customers AS (...) SELECT * FROM crm.customers` is checked against `customers`). A reference binds to a CTE only when it is spelled the same and either quoted the same or already lower case, so it binds on every engine the SQL can run on (`WITH "Customers" AS (...) SELECT * FROM customers` reads the stored table on Postgres and is checked as one). Under `WITH RECURSIVE` a CTE still sees only itself and earlier CTEs.
   - **`columnDenylist`** (`dict[str, list[str]]`) — keys are table names, values are columns that must not be projected from that table. A column qualifier that names a stored table or its alias counts against that table even when a CTE has the same name.
   - **`SELECT *` / `table.*` over a restricted table is denied** because denied columns cannot be proven excluded. `COUNT(*)` is allowed because it does not project columns.
   - **A whole-row reference to a restricted table is denied** for the same reason: a table name or alias used as a value (`SELECT c FROM customers c`, `to_json(c)`, `CAST(c AS JSON)`, `ssn(c)`, `crm.customers`) reads the whole row on PostgreSQL. A column whose name equals a table or alias is treated the same way unless a table qualifier makes it an ordinary column (`o.customer`). The name is resolved in the column's own scope when an enclosing SELECT declares it (a derived table in FROM does not see the other FROM items beside it), and otherwise matched against every table and alias in the statement, which fails closed. A declaration that matches only case-insensitively (`"C"` for `c`) does not stop the search, because Postgres would bind the name further out; the tables of every such candidate are checked. A parenthesized table (`FROM (customers) c`) is the stored table, and a statement holding an unquoted `TABLE` name (`(TABLE customers)`, which the parser misreads) is refused as unparsable.
   - **A column alias list over a restricted table is denied** (`FROM customers AS c(id, s)`): it renames columns by position, so a denied column could be read under another name.
   - **Comparisons are case-insensitive.** SQL identifiers are case-insensitive for unquoted names; the allowlist/denylist must not be bypassed by casing variations (e.g., `SELECT * FROM ORDERS` against `["orders"]`).
   - **Fail-closed** on parse failures, malformed profile shapes (e.g., `tableAllowlist` is not a list), or unparseable references.
   - **Namespace schema scope (`schema_only`, direct JDBC).** `validate_namespace_sql_scope` authorizes every dot-qualified reference against the selected source's onboarded schemas. Under `schema_only` a bare, non-CTE table also counts toward the check: it is in scope only when the selected source has exactly one onboarded schema (which the executor then qualifies it to), and is refused with `NamespaceSQLScopeError` otherwise. The firewall only sees a statement when it carries at least one qualified reference (`requires_namespace_scope_check`); an all-bare statement skips the firewall and is handled by the executor's qualify-or-refuse step and the SQL Server adapter backstop instead.

**Rejections on the Ontop (VKG) path.** When the firewall rejects SQL that Ontop compiled, serve logs `tier2_vkg_firewall_rejected` with `kind` (`unsafe` for a safety rule, `denied` for the grant or policy), the `rule` (for example `Function not allowed: pg_sleep`), the SQL with its strings, numbers and comments masked (`sql_masked`, at most 2,000 characters; table and column names stay, except that everything is masked from the point where engines would read the quoting differently: the first double quote when they do not pair up, or an `E''` string with a backslash), `sql_len` and `shape_sha256`, the first 16 hex characters of a SHA-256 over the whole masked SQL, which groups statements differing only in their values. The rule and the SQL stay in the log: the `t2.vkg.firewall` trace step, which callers can see, carries only the error type, and a denial's reason stays server-side, including when the firewall denies the retried query (which is a denial, as on the first attempt). Any other exception from the firewall logs `tier2_vkg_firewall_failed` with only its `error_type`: no SQL and no rule. Use it to find which rule rejects legitimate Ontop SQL: `filter event = "tier2_vkg_firewall_rejected" | stats count() by rule, shape_sha256`.

The grant profile is sourced from the caller's `ResourceRoleMapping` record (see [control-plane README](../control-plane/README.md#resourceolemappings-table)) and is passed in via the `profile` field on each query. When the profile carries no `tableAllowlist` or `columnDenylist`, the firewall enforces only safety checks (namespace and action authorization is enforced upstream by the API Gateway authorizer via Cedar policies — see [Two-Layer Authorization](../control-plane/docs/authz-access-matrix.md#data-level-authorization-sql-firewall)).

Profile shape:

```json
{
  "tableAllowlist": ["orders", "customers"],
  "columnDenylist": {
    "customers": ["ssn", "date_of_birth"]
  }
}
```

Example denials:

| Query | Profile | Result |
|---|---|---|
| `SELECT * FROM payroll` | `tableAllowlist: ["orders"]` | Denied — `payroll` not in allowlist |
| `SELECT * FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Denied — `SELECT *` may expose `ssn` |
| `SELECT name FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Allowed — `ssn` not referenced |
| `SELECT SSN FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Denied — case-insensitive match |
| `SELECT COUNT(*) FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Allowed — projects no columns |
| `SELECT to_json(c) FROM customers c` | `columnDenylist: {customers: ["ssn"]}` | Denied — whole-row reference may expose `ssn` |
| `SELECT o.id FROM orders o CROSS JOIN TABLE(system.query(query => 'SELECT ssn FROM hr.salaries')) t` | any | Denied — `Unsafe operation 'TableFunction(TABLE(system.query))'` |

### Cedar Authorization

Cedar policy is evaluated at **two** points, so that namespace authorization covers
surfaces which never generate SQL as well as those that do. The evaluator
(`tier2/cedar_authorizer.py` + the vendored engine under `authz/`) runs the same
`cedarpy`-backed `coa_authorization` engine the control-plane API authorizer uses,
against the role policies stored in the Roles table (`ROLES_TABLE_NAME`), read
through the shared `coa_authorization.policy_loader.load_policies_for_roles` (the
loader the MCP grant resolver uses). The shipped seed policies (`authz/seed/*.cedar`:
global_admin, global_viewer, and the namespace-scoped data-analyst/steward/owner/maintainer
roles) are what deploy seeds into that table; serve evaluates them directly only in a
local/test run with no Roles table and `ALLOW_WITHOUT_ROLES=true`.
A byte-identity guard test keeps the vendored copy in sync with the control-plane source.

1. **Namespace admission gate** (`main.py::_authorize_namespace_access`, via
   `Orchestrator.authorize_namespace` → `SQLFirewall.authorize_namespace`) — runs at
   the top of `invoke()` **before any dispatch**, for every namespace-scoped surface:
   the Tier-1/2/3 query path *and* the isolated `translate` / `kbSearch` /
   `graphTraverse` actions. This is the only namespace check the SQL-free paths reach
   (Tier-3 document retrieval, graph traversal and synthesis), so it is what prevents
   a caller from reading a namespace they hold no grant on.
2. **SQL execution gate** (`SQLFirewall.evaluate` → `_apply_cedar`) — re-applies the
   same namespace decision after the structural table/column checks, for Tier 1/2
   statements only.

Both call one shared evaluator path (`_cedar_gate`), so there is a single policy
source and cache. Session CRUD actions are user-scoped rather than namespace reads
and are intentionally not gated.

How a decision is made:

1. The caller's identity is taken **only from the validated JWT** — any `userId`/`groups`/`globalRoles`/`resourceRoles` keys in the request body are stripped on both consumer surfaces (WebSocket handler and `invoke` entrypoint), so a client cannot self-escalate by claiming roles. The JWT-over-body precedence lives in one place (`identity.resolve_principal`).
2. The caller's **resolved roles** are looked up by the admission gate itself via `role_resolver.resolve_profile` (the `ResourceRoleMappings` `PrincipalIndex` GSI) — the serve path does not depend on an upstream forwarding them, since the Playground calls the runtime directly. The resolved profile is reused by the query path, so the lookup happens once per request. `SCL::Action::"query"` is then evaluated on the target namespace against those roles' Roles-table policies (plus `default`).
3. **Fail-closed**: no roles → deny; evaluator error → deny; no usable role policy → deny (`authorization_policies_unavailable`, see below); deny is terminal (`AccessDeniedError` → HTTP 403, no Tier-3 fall-through, generic client message with the reason logged server-side only). Blocking callers (MCP, data-layer actions) receive the flat `AccessDeniedError` frame with `statusCode` 403; streaming callers (`stream: true`, the Playground) receive a typed `error` event named `AccessDenied`, the same spelling the SQL-firewall deny uses, so clients handle one name. If the grant lookup itself fails, the request is rejected as a retryable `502` rather than a 403, so a transient DynamoDB fault is not reported as an access change.

Role policies are cached per role for `SCL_CEDAR_POLICY_CACHE_TTL_S` (60 s). When a refresh fails, or the table reads back empty (`default` missing, which in a deployed environment means the table itself is missing or broken), each role's last successfully loaded policy is reused, logged as `cedar_policy_last_known_good_used` with its age, until it is `SCL_CEDAR_POLICY_MAX_STALE_S` (900 s) old. Past that, or for a role never loaded by this process, the query is denied (HTTP 403, reason `authorization_policies_unavailable` in the server log). The shipped seed policies are never substituted for a failing table: a tenant that tightened a built-in role keeps the tightened policy during a Roles-table outage. With no `ROLES_TABLE_NAME`, or a Roles table that cannot be used (e.g. no `AWS_REGION`), every query is denied; only with no table configured does `ALLOW_WITHOUT_ROLES=true` (dev/test only, same name as the control-plane authorizer's opt-in) switch serve to the shipped seed policies.

Both blocking steps (the DynamoDB grant lookup and the `cedarpy` evaluation) are dispatched via `asyncio.to_thread`, since the gate runs on every namespace-scoped request and must not block the runtime's event loop.

Operational knobs (see Configuration): `SCL_DISABLE_CEDAR=true` swaps in the allow-all `NullCedarAuthorizer` (the firewall's structural safety + allowlist/denylist checks still run — posture is "Cedar not consulted," never "authz off"); `SCL_CEDAR_FAIL_OPEN_NO_ROLES=true` is a dev/pre-provisioning convenience that lets role-less callers through Cedar (leave UNSET in production so an unconfigured deployment fails closed).

### WebSocket Message Guard

The WebSocket handler enforces layered protection on all incoming messages:

**1. Size validation** (all messages): Messages exceeding `WS_MAX_MESSAGE_BYTES` (default 128 KB, aligned with AWS API Gateway WS limit) immediately close the connection with RFC 6455 code 1009. Multibyte characters are counted as UTF-8 bytes.

**2. Tiered rate limiting** (per-connection, two independent token buckets):

| Bucket | Burst | Sustained Rate | Applies To |
|--------|-------|----------------|------------|
| Query | 10 | ~10/min (1 token / 6s) | Messages without `action` field (expensive orchestrator operations hitting Neptune, OpenSearch, Bedrock) |
| Action | 30 | ~60/min (1 token / 1s) | Messages with `action` field (lightweight session lifecycle: ping/pong, list/create/delete sessions, get history) |

The buckets are independent: exhausting the query bucket does not affect action messages, and vice versa. This prevents normal session lifecycle operations (connect, ping, restore session) from starving query capacity. When a bucket is exhausted, a 429 `RateLimited` error is returned without closing the connection.

**3. Structural validation** (query messages only): Handled downstream by Pydantic's `InvokeRequest` model, which validates required fields, patterns, and lengths with field-level error detail. The guard does not duplicate schema validation.

**Design rationale:** Rate limiting is proportional to cost. Queries trigger the full orchestrator pipeline (multiple backend services, seconds of compute). Actions are O(1) operations (DynamoDB read/write, in-memory pong). Applying the same strict limit to both would degrade UX during reconnect scenarios without meaningful security benefit, since the connection is already authenticated via Bearer token at the CloudFront/ALB layer.

### Row Limit Enforcement

All executed queries are subject to a `max_rows` cap (default: 10,000):

- Queries without `LIMIT` get one appended automatically (on both the JDBC and Athena paths; Athena injection caps only the outer query's LIMIT, never a subquery's)
- Queries with `LIMIT` exceeding `max_rows` are capped to `max_rows`
- Queries with `LIMIT` within `max_rows` pass through unchanged

## Configuration

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GRAPH_URI_TEMPLATE` | No | `urn:coa:{namespace}:published` | Graph URI template for ontology resolution. Must contain a `{namespace}` placeholder. |
| `MEMORY_ID` | No | `""` (disabled) | AgentCore Memory ID for conversation session state. When set, enables multi-turn session management (create/resume, history loading, turn storage). Obtain from CDK output of serve-stack. |
| `SCL_DISABLE_JDBC_DISPATCH` | No | unset (JDBC dispatch on) | `true` forces Athena-only execution — the composite executor never routes to direct JDBC. Operational off-switch. |
| `SCL_DISABLE_CEDAR` | No | unset (Cedar on) | `true` swaps the real Cedar evaluator for the allow-all `NullCedarAuthorizer`. SQL-firewall safety + allowlist/denylist checks still run. Schema is withheld for every caller in this mode, since no policy can show `viewSource`/`viewOntology`: no `queryUsed`/`sparqlGenerated`, no `metadata.retrieved_tables`/`expanded_tables`, no `graphContext`, and no trace step details, and the Ontology designer's query console (`sparqlQuery`) is refused. |
| `SQL_FUNCTION_POLICY` | No | `enforce` | Governs the SQL firewall's **function allowlist** (`coa_common.sql_safety`), the per-dialect list of scalar/aggregate/window/date-time/string/math/conditional/cast functions a `SELECT` may call. `enforce` (default; any unrecognised value also enforces and is logged once as `sql_function_policy_unrecognised`) refuses every call outside the list — an unknown or user-defined function (a sqlglot `Anonymous` node), a schema-qualified call (`schema.fn(...)`), and a quoted case-sensitive function identifier (`"Fn"(...)`). `log` is a **log-only trial**: an unlisted call is allowed through but logged (`sql_firewall_function_not_in_allowlist` / `metric_sql_function_not_in_allowlist`) so operators can collect what a stack would refuse before turning enforcement on. Read live on every request (no restart needed) and shared by `validate`, `evaluate` and the metric write path (`check_select_shape`). Governs the allowlist ONLY — the always-blocked **function denylist** (dangerous built-ins such as `pg_read_file`/`query_to_xml`, refused separately and first) is enforced in both modes, so a dangerous function is refused even under `log`. |
| `ROLES_TABLE_NAME` | Yes | unset (deny all queries) | Roles table the Cedar role policies are read from. Always set by the serve stack. Unset → every query is denied unless `ALLOW_WITHOUT_ROLES=true`. |
| `ALLOW_WITHOUT_ROLES` | No | unset (deny) | **Dev/test only.** `true` makes serve evaluate the shipped seed policies when `ROLES_TABLE_NAME` is unset (local runs, unit tests). No effect when a Roles table is configured. Never set on a deployed runtime. |
| `ALLOW_BODY_IDENTITY` | No | unset (refuse) | **Local runs only.** `true` lets a request without a token identity name its caller in `profile.userId`, `profile.email` and `profile.groups`. Unset, such a request gets 401. Serve refuses to start with it set in the serve image (which sets `COA_SERVE_LISTEN_ALL=1`), and also when `AWS_EXECUTION_ENV` starts with `AWS_BedrockAgentCore`, `AWS_ECS_` or `AWS_Lambda_`, or `ECS_CONTAINER_METADATA_URI`, `ECS_CONTAINER_METADATA_URI_V4` or `AWS_LAMBDA_FUNCTION_NAME` is set. Never set on a deployed runtime. |
| `COA_SERVE_LISTEN_ALL` | No | unset (`127.0.0.1`) | `1` makes `python -m coa_serve.main` listen on every interface (`0.0.0.0`); otherwise it listens on `127.0.0.1`. The serve image's Dockerfile sets it, for AgentCore to reach the server, and it marks the image: `ALLOW_BODY_IDENTITY=true` does not start there. Leave it unset locally: with no AgentCore in front, serve decodes a token without checking its signature. For the same reason, do not expose the serve image's port anywhere a request can reach it without a JWT authorizer that checks the token against this deployment's user pool and app clients, as the deployed AgentCore runtime does. |
| `SCL_CEDAR_POLICY_CACHE_TTL_S` | No | `60` | Seconds a role's Roles-table policy is served from cache before it is re-read. |
| `SCL_CEDAR_POLICY_MAX_STALE_S` | No | `900` | Seconds a role's last successfully loaded policy may still be used while the Roles table cannot be read (or reads back empty). Past this the query is denied with `authorization_policies_unavailable`. A value below `SCL_CEDAR_POLICY_CACHE_TTL_S` is raised to the TTL (logged as `cedar_policy_max_stale_below_ttl`), so with `0` a cached policy is never used past the TTL, and queries are not denied while the table is healthy. |
| `SCL_CEDAR_FAIL_OPEN_NO_ROLES` | No | unset (fail-closed) | `true` lets callers with **no resolved roles** pass Cedar's `query` gate (dev/pre-provisioning E2E convenience). It never grants `viewSource`/`viewOntology`, so such a caller is served schema-blind. Leave unset in production: no roles → deny. |
| `SERVE_GUARDRAILS_DISABLED` | No | unset (both guardrails on) | `1`/`true`/`on`/`yes` makes serve ignore both Bedrock guardrail ids from SSM — the primary generation guardrail and the retrieval one — for the whole deployment. **Benchmark-only**: the primary guardrail anonymizes PII on *input* (NAME/EMAIL/PHONE → `{NAME}`), and in a text-to-SQL question the literals **are** the query, so a generated `WHERE` can match no row. Deployment-scoped on purpose and deliberately **not** a request option: the primary guardrail is the prompt-attack boundary, so dropping it is the account owner's decision, taken where it is reviewable (`-c serve_guardrails_disabled=true`). Setting SSM `<prefix>/bedrock/guardrail-id` to `none` is *not* equivalent — that parameter is also read by the ingestion and ontology tasks, and `cdk deploy` of the guardrail stack writes the real id back over it. A stack that starts with this set logs `guardrails_disabled_by_configuration` at **error** on every cold start; alarm on it, and note that `cdk synth` of the serve stack **refuses** the context key in `prod`. One interaction to know about: with no guardrail id the Tier-3 `Synthesizer` refuses to construct in a non-local environment unless `ALLOW_NO_GUARDRAIL=true` (which serve-stack sets for every env but `prod`), so a Tier-2 benchmark is unaffected but document questions on the same stack would fail. `benchmarks/common/run_guardrail_ab.sh` measures the switch end to end. |
| `GROUP_CLAIM_NAME` | No | `groups` | JWT claim holding the caller's IdP group memberships (list or delimited string). Mirrors the control-plane authorizer's setting. |
| `ONTOLOGY_BUCKET` | No | `""` (disabled) | S3 bucket for namespace-scoped few-shot `examples.json` (`ontologies/{namespace}/latest/examples.json`). Unset = generic built-in prompt examples. The deployed serve stack does not set it. |
| `SHACL_ARTIFACTS_BUCKET` | No | `""` (disabled) | S3 bucket the runtime SHACL validator reads the published `constraints_shacl.ttl`, `rules_shacl.ttl` and `r2rml.ttl` from (`ontologies/{namespace}/latest/`). Unset = no runtime validation. Set by the serve stack. |
| `TIER3_PER_SOURCE_TIMEOUT_S` | No | `10` | Default per-source Tier-3 retrieval timeout (seconds) for both vector search and graph traversal. Timed-out sources are recorded as degraded; synthesis proceeds. |
| `TIER3_VECTOR_TIMEOUT` | No | falls back to `TIER3_PER_SOURCE_TIMEOUT_S` | Per-source override (seconds) for the vector-search retrieval timeout. |
| `TIER3_GRAPH_TIMEOUT` | No | falls back to `TIER3_PER_SOURCE_TIMEOUT_S` | Per-source override (seconds) for the graph-traversal retrieval timeout. |
| `LEXICAL_RETRIEVER_TIMEOUT_S` | No | `45` | Standard-mode (non-deep-reasoning) Tier-3 lexical retriever per-query timeout (seconds). Raise for slow single-shot graphrag traversal strategies (e.g. `topic_beam`) that would otherwise be truncated by the retriever's built-in 15s default. Ignored on the deep-reasoning path, which passes its own per-tool budget. An invalid value logs a warning and keeps the 45s default. |
| `SERVE_DEEP_REASONING_EXEC_TIMEOUT_S` | No | `35` (min 5) | Per-query `execute_sql` execution timeout (seconds) inside the Tier-2 deep-reasoning loop (`options.strategy="deep-reasoning"`). Bounds each tool-driven SQL execution so one slow query can't consume the whole agent budget. Values below 5 are clamped to 5. |
| `SERVE_DEEP_REASONING_PREFETCH_SCHEMAS` | No | `3` (min 0) | Table schemas inlined into the deep-reasoning prompt before the first model turn (`options.strategy="deep-reasoning"`). One k-NN search on the question supplies the candidate list; the top N candidates' full schemas are inlined so the agent does not spend turns re-requesting them. `0` disables the prefetch and restores pure tool-driven discovery. |
| `SERVE_DEEP_REASONING_GRAPH_TRAVERSAL` | No | unset (disabled) | `1`/`true`/`on`/`yes` offers the deep-reasoning loop an extra `explore_graph` tool ([`tier2/tools/graph_tools.py`](src/coa_serve/tier2/tools/graph_tools.py)) that walks the ontology's induced foreign-key edges outward from a seed table, so the agent can find join partners a semantic search never surfaces. Requires a graph client (Neptune) to be wired. The flag changes **tool availability only** — the system prompt is byte-identical either way and never mentions `explore_graph`, so the agent decides whether a walk is worth a turn from the tool's own description. That keeps the flag a clean A/B and the decision AI-driven: an earlier prompt block that both re-described the tool and instructed the agent to call it produced 81 calls across 135 Spider 2.0 questions for +1.1pp EX (p=0.69), because hop-1 FK neighbours are already in `get_table_schema` output. Experimental: a retrieval lever under evaluation, not a measured win, so it ships off. The edges it walks come from the same SPARQL builder the Ontop T-Box context uses (`query_utils.object_properties_sparql`) — traversal only passes a higher `LIMIT`, asks for `rdfs:comment`, and drops the class `coa:isMapped` gate, since it returns graph facts rather than authoring SQL (a relationship deploy marked `coa:isMapped false` is still never walked). It names each table and column it reaches by the `coa:physicalName` deploy wrote from the R2RML (the table or column name), keeping a label that differs as the node's `table_label` or `column_label`, and finds a seed table by that name as well as by its label, so a label edited in the Ontology designer does not rename what the agent writes SQL against. A walk that reaches a table sends one more small query, for those names; a table or column without the marker (deployed before it existed, or a class read from several tables) is named by its label, as before. |
| `SERVE_NL2SQL_GRAPH_EXPAND` | No | unset (**enabled**) | `0`/`false`/`off`/`no` turns OFF, and `1`/`true`/`on`/`yes` pins ON, the appending of the tables one induced foreign-key hop from the *retrieved* classes — with their columns — to the flat (non-deep-reasoning) NL→SQL schema context ([`OntologyGraphTool.expand_from`](src/coa_serve/tier2/tools/graph_tools.py)). Requires a graph client (Neptune) to be wired; a deployment without one skips the walk and generates from retrieval alone rather than erroring. This is the same FK walk `SERVE_DEEP_REASONING_GRAPH_TRAVERSAL` offers the agent as a tool, but here it fires on every generation: the flat path retrieves **once** — its 2-shot `correct()` re-generates on an execution error or an empty result, but never re-retrieves — so a table similarity did not rank has no other route into the prompt. The walked tables are labelled as **not** similarity-matched and annotated with the join key, and are appended after — never in place of — the retrieved block, whose text carries sampled values the ontology cannot supply; the writer decides whether to use them. A walked table and its columns are named like `explore_graph`'s, by `coa:physicalName` where deploy wrote it, with a label that differs as a hint (`Table: customers (label: Client) | Columns: email:string [label: E-mail address]` once the class and the attribute are relabelled in the Ontology designer). The edge query brings each table's name along, so naming the walked tables costs no query of its own. A column or join whose domain or range the designer moved up to a parent is walked where its mapping reads it, on the class deploy recorded (`coa:mappedDomain`, `coa:mappedRange`), because the parent's table does not hold it. Per-request override: `options.flatGraphExpand`, which pins either direction and is what lets on/off run paired against one image — with the walk on by default, an A/B's control arm must pass `flatGraphExpand: false` rather than omit the option. An unrecognised value at either layer defers to the next one instead of meaning "off". **On by default** on the evidence of three repeats each of three cells: retrieval full-hit up in 8 of the 9 repeats, **+6 to +20.8pp**, and execution accuracy up in **6 of 6** Spider 2.0 arm×seed contrasts, **+2.2 to +7.4pp** (810 paired questions, 67 win / 35 loss, exact p=0.002; question-clustered paired bootstrap +3.95pp, CI [+1.11, +7.04] excluding zero), at unchanged latency. The honest caveats: BIRD's execution accuracy is a three-repeat wash (+0.2pp, 322 win / 314 loss, p=0.78) despite +11.9pp full-hit, and collapsing Spider's repeats to a per-question majority leaves 32 win / 21 loss, p=0.17 — so the claim is "a real gain on Spider 2.0, neutral on BIRD", not "a gain everywhere". |
| `SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES` | No | `8` (min 0) | How many walked tables `SERVE_NL2SQL_GRAPH_EXPAND` may append to the flat NL→SQL schema context. A budget, not a tuned optimum: the walk is unconditional and ordered by FK hop then table name (the `coa:physicalName` deploy wrote, else the label) — adjacency, not question similarity — so on a wide schema the hop-1 frontier is dozens of tables and an uncapped appended block would outweigh the retrieved one it is meant to supplement. 8 is both roughly the 7 tables retrieval itself contributes (`DEFAULT_RETRIEVAL_K`) and the value every cell behind the default-on decision was measured at — where it bound on 22.3% of walked questions, so a larger default would put unmeasured behaviour on about a fifth of traffic. Raise it when the missing join table is plausibly further down the FK ordering and the prompt has room; lower it (or set `0`, which appends nothing) to isolate the rest of the flag's behaviour. Non-numeric values fall back to the default and log `nl_to_sql_graph_expand_max_tables_invalid`; the effective cap and whether it bound are on every `nl_to_sql_graph_expand` line (`max_tables`, `capped`). The graph tool's own `MAX_NODE_LIMIT` (200) is the hard ceiling. |
| `SERVE_NL2SQL_VOTE_K` | No | `1` (off; clamped 1–5) | How many SQL candidates the flat NL→SQL path votes across. At `k > 1` it makes `k−1` extra generations from the same schema context in parallel, gates each distinct statement through the firewall, executes it, and returns the result the most candidates agree on (results are compared as row multisets, so column aliases and order do not split a vote). Confidence then comes from agreement: `0.6` when all `k` agree, `0.35` for a strict majority, otherwise the empty-result floor. The vote is skipped — `k` drops to 1 and a `t2.sql.vote` step is recorded as `skipped` with `skippedReason: deadline` — when the request deadline cannot fit another shot. An empty winner, or a vote where no candidate executed, goes on to the usual single correction shot, fed the vote's own result or error rather than re-running the statement; when every candidate is refused (firewall denial or ambiguous reference), the lowest-index candidate's refusal is raised. The `t2.sql.vote` step carries `k`, `votes`, `agreement`, `groupSizes`, `distinctSql`, `executed`, `errored`, `dropped`, `winnerIndex`, `tieBroken`, `selfConfidence` and `confidence`. Cost: up to `k`× Bedrock generations and warehouse executions per question. An unparseable value means `1`. Every candidate is written under the first one's prompt, including the terms no table maps (`tier2/unmapped_terms.py`); an extra candidate that replies `CANNOT_ANSWER` drops out of the vote. Per-request override: `options.flatSqlVoteK`. Not exposed as a CDK context parameter — set it on the Serve runtime environment. |
| `DEEP_REASONING_DEFAULT_OPTIONS` | No | unset (recommended set) | `off` (also `false`, `0`, `no`, any case) puts every Deep Reasoning request option back to off when a request leaves it unset; any other value, or unset, applies the recommended set (`coa_serve.tier3.agentic.defaults.RECOMMENDED_OPTIONS`). Set by the stack from `-c serve_deep_reasoning_default_options`; see [Deploying](../../external-docs/content/deploying.md#deep-reasoning-default-options). The only switch for REST callers, whose `Query` carries no per-request options. |
| `SOURCES_DATA_BUCKET` | No | set by the stack | Platform bucket holding uploaded documents (`<namespaceId>/raw/<uploadId>/`). Deep Reasoning document reads resolve upload sources here, limited to the namespace's own `raw/` folder; unset, upload documents are not readable. |
| `SERVE_DEEP_REASONING_INTENT_REVIEW` | No | unset (disabled) | `1`/`true`/`on`/`yes` enables an extra interpretation-reconciliation turn in the deep-reasoning loop (the agent restates and reconciles query intent before finalizing SQL). Off by default. |
| `SERVE_NL2SQL_MAX_TOKENS` | No | `4096` (512–32768) | Output-token cap for a Tier-2 flat NL→SQL generation (both the first attempt and the on-error correction). Hitting the cap truncates the query mid-statement, which Bedrock reports as a normal 200 response — so the symptom is an execution error, not a generation error; the `nl_to_sql_generation_truncated` warning names it when it happens. A reasoning model spends this same budget on its thinking blocks, so lower it only to bound worst-case latency or cost. Values outside 512–32768 are clamped (logged as `nl_to_sql_max_tokens_clamped`); an unparseable value keeps the default. |
| `RESOLVE_TIMEOUT_S` | No | `170` (clamped 10–300) | Wall clock for one **whole** `/query` request, across every tier and strategy — the outer bound every per-stage timeout sits inside, including `SERVE_VKG_TRANSLATION_TIMEOUT_S`. Set it with `cdk deploy --context resolve_timeout_s=240`; values outside 10–300 are clamped, so a larger number does **not** widen the budget. On the default `nl_to_sql_first` strategy the stages share it in order, so time one stage spends is taken off the ones after it. It does not lift the transport-level ~29s REST ceiling described in the row below. |
| `SERVE_VKG_TRANSLATION_TIMEOUT_S` | No | `60` (clamped 10–600) | Wall clock for one **whole** NL→SPARQL translation on the Tier-2 Ontop route (`options.strategy` = `ontop` / `ontop_first` / `nl_to_sql_first`): T-Box assembly, the LLM call, SPARQL validation, and every validate-and-retry attempt share it. Set it with `cdk deploy --context serve_vkg_translation_timeout_s=120`; unset means the shipped 60s, so no deployment moves on upgrade. **Raise it** when `translation_timed_out` appears in the trace, or when the namespace is wide enough that a complete T-Box makes a long prompt — over 727 BIRD-Interact translations on a 175-class namespace, p50 **29.1s** / p90 **44.7s** / max 59.6s with **6.9%** already timing out. **Bounded by**, and it cannot raise any of them: `RESOLVE_TIMEOUT_S` (170s as deployed); **half** of that (~85s) if the request retries, because `OntopStrategy._retry_vkg` re-enters translation with a fresh budget; **90s** under `strategy="best"`; and **~28s over REST**, where the REST path's own deadline — set in the data-layer handler about 1 s under API Gateway's 29 s limit, counted from when the gateway calls the data layer after the authorizer has returned (so a data-layer cold start counts against it, the authorizer's time does not), not settable from `infra/` — ends the call first, so a *median* translation does not fit there at any value and REST callers should use the streaming endpoint. Values outside 10–600 are clamped (`vkg_translation_timeout_clamped`); an unparseable value keeps the default (`vkg_translation_timeout_invalid`). |
| `SERVE_EVIDENCE_MAX_CHARS` | No | `500` | Caps the number of characters of caller-supplied evidence text injected into Tier-2 prompts (`capped_evidence()`); longer evidence is truncated to bound prompt size. |
| `WS_MAX_MESSAGE_BYTES` | No | `131072` (128 KB) | Maximum WebSocket message size in bytes. Messages exceeding this close the connection with RFC 6455 code 1009. |
| `WS_RATE_LIMIT_BURST` | No | `10` | Query rate limit: maximum burst tokens per connection. Each query consumes one token. |
| `WS_RATE_LIMIT_REFILL_SECONDS` | No | `6.0` | Query rate limit: seconds to refill one token (~10 queries/min sustained). |
| `WS_ACTION_RATE_LIMIT_BURST` | No | `30` | Action rate limit: maximum burst tokens for lightweight session operations (ping, list, create, delete sessions). |
| `WS_ACTION_RATE_LIMIT_REFILL_SECONDS` | No | `1.0` | Action rate limit: seconds to refill one token (~60 actions/min sustained). |

### Deprecated names (still accepted)

Both "agentic" features were rebranded to "deep reasoning". Every old spelling is
still read and logs a warning on use — nothing breaks on upgrade — but they will be
removed once callers are migrated. Prefer the new name.

| Deprecated | Use instead | On use |
|---|---|---|
| `options.mode="agentic"` | `options.mode="deep-reasoning"` | resolves to the Tier-3 loop |
| `options.strategy="agentic"` | `options.strategy="deep-reasoning"` | resolves to the Tier-2 agent |
| `options.agenticGraphTraversal` | `options.deepReasoningGraphTraversal` | enables `explore_graph` |
| `TIER3_STRATEGY=agentic` | `TIER3_STRATEGY=deep-reasoning` | logs `deprecated_tier3_strategy` |
| `AGENTIC_*` (9 vars) | `DEEP_REASONING_*` | logs `deprecated_env_var` |
| `SERVE_AGENTIC_*` (4 vars) | `SERVE_DEEP_REASONING_*` | logs `deprecated_env_var` |

Note `options.mode` and `options.strategy` are different axes that happen to share
the `deep-reasoning` value: `mode` replaces the whole T1→T2→T3 cascade with the
Tier-3 reasoning loop, while `strategy` picks which Tier-2 engine answers a
structured query. Setting `mode=deep-reasoning` bypasses Tier 2 entirely, so
`strategy` is not read on that request.

## Development

```bash
cd packages/context-manager
uv run pytest tests/unit/ -v    # run unit tests
uv run mypy src/                # type check
```

## Local testing

```bash
# No Roles table locally: opt into the shipped seed policies, or every query is denied.
# No AgentCore in front to pass a token: ALLOW_BODY_IDENTITY lets a request name its
# caller in profile.userId / profile.groups. Local runs only: without it a request with
# no token identity gets 401, and the serve image with it set refuses to start. A local
# run listens on 127.0.0.1 only (COA_SERVE_LISTEN_ALL, which the image sets, opens it).
ALLOW_WITHOUT_ROLES=true ALLOW_BODY_IDENTITY=true uv run python -m coa_serve.main
# Server starts on http://localhost:8080
# WebSocket available at ws://localhost:8080/ws
```
