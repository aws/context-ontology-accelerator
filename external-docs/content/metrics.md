# Metrics

Metrics define reusable business calculations with SQL expressions. Once defined, metrics are resolved by the query engine when users ask business questions — ensuring consistent, validated answers across all consumers.

!!! tip "Full request/response schemas"
    For the complete request/response schema for every Metrics endpoint, see
    the **[API Reference](#/api-reference)** (Control Plane API → Metric
    service) — it's generated directly from the API contract and always
    current.

## What is a Metric?

A metric is a named business calculation that includes:

- **Name**: human-readable identifier (e.g. `total_revenue`, `monthly_active_users`)
- **Description**: what the metric measures and any business context
- **Expression**: SQL formula in one or more SQL dialects, or one SPARQL query for a graph source (`queryBackend`)
- **Data Source**: which database source provides the underlying data
- **Source Table**: the primary table the metric aggregates

## Metric, Ontology, or Source Document?

The three layers are **complementary, not alternatives** — the same business
concept often appears in more than one. A concrete example: should a fixed
calculation such as *sales amount − order amount* be registered as a Tier-1
metric? The answer depends on governance and execution needs, not on whether
the expression contains arithmetic:

| Register as | Use when | Example |
|---|---|---|
| **Metric (Tier 1)** | The calculation is reusable, governed, deterministic, named, and should execute identically for every consumer | `net_sales = SUM(sales_amount) - SUM(order_amount)` as a canonical business definition |
| **Ontology (Tier-2 semantics)** | The information defines concepts, vocabulary, relationships, constraints, or how data fields map to business meaning | `Sale`, `Order`, `hasAmount`, and the relationship between an order and a sale |
| **Source document (Tier-3 evidence)** | The information is prose: policy, rationale, procedure, exception handling, or supporting evidence | The revenue-recognition policy explaining *when* an order counts as a sale |
| **Ad-hoc Tier-2 query** | The calculation is one-off, or should be generated from the structured schema rather than governed as a reusable KPI | A temporary comparison requested for a single analysis |

So for *sales amount − order amount*: register it as a **metric** when it is a
canonical, reusable definition with a stable SQL expression. Model `Sale` and
`Order` in the **ontology** so Tier 2 can answer ad-hoc variations of the same
question. Ingest the policy that explains the business rule as a **document**
so answers can cite the *why*. Each layer strengthens the others.

Current constraints to factor into the decision:

- A metric binds to a **single `dataSourceId` and `sourceTable`**. A calculation
  spanning sources is not a Tier-1 capability today — model it in the ontology
  and let Tier 2 generate the cross-source query.
- Natural-language qualifiers (a time window, a filter, a grouping) make a
  question about a raw-SQL metric fall through to Tier 2 unless supplied via
  `options.dimensions` or an explicit `options.tierOverride: 1` (a fragment
  metric's conditions can be read from the question; see
  [Fragment metrics](serve.md#fragment-metrics) in the Serve guide) — see
  [How Metrics Are Used in Queries](#how-metrics-are-used-in-queries). Your
  definition is still forwarded to Tier 2 in that case, so the fall-through
  builds on it rather than replacing it.
- Registering the ontology or the document does **not** replace the metric: the
  ontology provides shared vocabulary, documents provide explanation and
  evidence; only the metric gives the calculation a governed, named, always-
  identical execution.

## Creating Metrics

### Via the Web App

The Metrics page separates SQL calculations, graph (SPARQL) member
counts and **Aggregate metrics** such as SUM or AVG. Aggregates can use
relational or graph datasets. The aggregate section describes the
calculation and its optional segment filter. The namespace's Metrics tab
uses the same labels.
Each metric appears once: raw and parameterized SQL metrics stay in the
SQL section, while the Aggregate metrics section holds aggregate
calculations over either relational or graph datasets.
Stored raw graph queries also remain visible and are marked **SPARQL query**.

1. Navigate to your namespace → **Metrics** → **Create metric**.
2. Fill in:
   - **Name**: unique within the namespace
   - **Display label (optional)**: a display-only name shown in place of the
     name in the console's metric lists and on the metric's page; leave it
     empty for none (see [label rules](#label-rules))
   - **Description**: explain what this metric measures
   - **Data Source**: select an approved source
   - **Source Table**: the table containing the data
3. Define the metric, in one of two modes:
   - **Aggregation** (the default): an aggregate (SUM, COUNT, AVG, MIN, MAX or
     COUNT DISTINCT) of one column, over the rows that match the filters, for
     the **Dialect** you choose. The form shows the SELECT it composes, and that
     SELECT is what is saved. See
     [How the Aggregation builder writes SQL](#how-the-aggregation-builder-writes-sql).
   - **Raw SQL**: a complete read-only SELECT that returns one value
     (e.g. `SELECT SUM(total_amount) FROM orders`), for each dialect you write
     it in.

   Or fill the form from an existing definition with **Import or paste a
   definition**: a metric record (alone, or the one record of a metric-record
   file), an Ossie metric, or a COA-native segment, as JSON or YAML. A
   parameterized metric in a COA Ossie export (see
   [Fragment Metrics in Ossie](ossie-fragment-metrics.md)) fills the form
   whole, with its filters, parameters and presets. You then pick its data
   source, because the export names the exporting namespace's. A plain Ossie
   metric keeps its data source only when it is one of this namespace's. For an
   Ossie metric the form reads the source column the measure's field points at,
   including a double-quoted one (`SUM(sales."order")`); if that field does not
   read a single source column the paste is refused rather than guessed at. If
   the console can't read the metric's COA entry, it asks you to use **Import**
   instead. Nothing is saved until you create the metric.
4. Click **Create metric**. The metric service validates the definition as it
   saves it. To check a definition without saving it, see
   [Validate Without Saving](#validate-without-saving).

When the data source is a graph (SPARQL) source, the form defines a graph
metric instead. In **Aggregation**, it takes the member class, conditions on
the members' properties, and a measure: COUNT of the members, or SUM, AVG, MIN
or MAX of a numeric property. AVG answers to 2 decimal places; SUM, MIN and MAX
answer with the digits the values have, or at the scale the member dataset
declares for the property. **Raw SPARQL**
takes a full SELECT.

Graph segment creation, update and import validate the stored graph body.
A body that cannot be compiled is refused with `UNSUPPORTED_SYNTAX`.

- Connect every triple pattern to the member through variables, up to 16 triples.
  Anchor each edge involving the member at its subject, as in `?member <p> ?value`.
  Helper variables can be the objects of edges.
- Use each declared parameter in a triple or filter. A parameter can supply an
  object or comparison value. Triple subjects must be variables or IRIs.
- Use a parameter for a typed or language-tagged literal. For example, declare
  a numeric `minScore` parameter and compare `?score > ?minScore`.

Existing stored definitions stay readable. An older definition with an incoming
member edge needs an outgoing-member pattern before it can be saved again.

Saving a graph metric rewrites its member dataset as a whole, so when two people
edit the same namespace's graph definitions at once, a field one of them saved
can be lost. This release has no guard against that: have one person edit a
namespace's graph metrics at a time.

#### How the Aggregation builder writes SQL

- A filter's value is written by its column's type. A number for a numeric
  column is written as a number. Any other value is quoted, and so is every
  value for a column whose type the source doesn't give: a quoted value on a
  numeric column is converted or refused, while an unquoted one on a text
  column can match the wrong rows.
- Quoted values are written as each dialect reads them. MySQL, Databricks,
  Snowflake and Redshift read a backslash as an escape, so the builder doubles
  it (`\\`). Databricks writes a quote as `\'`; the other dialects double it
  (`''`). Tier 1 reads the expression it runs as Trino, where a backslash is no
  escape, so a value with a backslash in a metric saved only in one of those
  dialects matches two backslashes there. Add a `TRINO` entry for such a metric
  (see the dialect list below).
- A table or column name other than lower-case letters, digits and underscores
  is quoted (backticks for MySQL and Databricks, double quotes for the others),
  so its case is kept.
- Editing a metric opens it in **Aggregation** only when the builder writes
  exactly the stored SELECT; any other SELECT opens in **Raw SQL**, as stored.
  A filter value that an earlier version of the console saved unquoted stays as
  stored until you edit that value; it is then written by its column's type.

### Via the API

`POST /namespaces/{namespaceId}/metrics` with `name`, `description`,
`expression.dialects` (or `fragment`, see [Fragment metrics](#fragment-metrics-and-expression)), `dataSourceId`,
and `sourceTable` — see **CreateMetric**
in the [API Reference](#/api-reference) for the full request/response schema.
Create calls are retry-safe with an optional `clientToken` — see [Retrying Creates Safely](namespaces.md#retrying-creates-safely).

An optional `label` gives the metric a display name in any script, such as
`売上合計` next to `revenue_total`. It is display-only: nothing matches on it, so
put the terms questions use in `aiContext.synonyms`. The rules are a string of
1-256 code points after Unicode NFC normalization, with at least one visible
character and no control characters, bidi embeddings, overrides or isolates,
invisible format characters, `<` or `>` (the full list is under
[label rules](#label-rules)). `PUT` on a
metric is a full replace, so an update that leaves `label` out, or sends `null`,
clears it. A read-modify-write must send the label it read back unchanged.

In the console, set it in the **Display label (optional)** field of the metric
form, or through the API or an [OSI import](#bulk-import-osi-format). The field
counts code points after NFC normalization, as the service does. Leaving it
empty, or with only whitespace, removes the label when you save. The metric
lists (the **Metrics** page and the namespace page's **Metrics** tab) show the
label in place of the name, with the name beneath it. The **Metrics** page sorts
by what it shows and can be filtered by display label. The metric's page shows
the label as its heading and lists the name. Breadcrumbs, the edit page, the
delete confirmation and the message after a delete keep the name, which is what
the metric is addressed by.

#### Label rules

The server stores a label in Unicode NFC and counts the 256 limit in code points
after that normalization. A few characters get longer in NFC: Devanagari क़
(U+0958), for example, becomes two code points, so a label of 200 such
characters counts as 400 and is rejected. A label is also rejected when it
contains any of these:

- `<` or `>`
- control characters (including a trailing newline), line or paragraph
  separators, unpaired surrogates and noncharacters
- these format characters, which renderers hide: U+00AD (soft hyphen), U+180E,
  U+200B (zero width space), U+202A-202E (bidi embeddings and overrides),
  U+2060-206F (word joiner, invisible operators, bidi isolates), U+FEFF (BOM),
  U+FFF9-FFFB, U+1BCA0-1BCA3, U+1D173-1D17A and U+E0000-E007F (tags)

ZWJ, ZWNJ, LRM, RLM and ALM are allowed, since some scripts need them. A label
must also contain at least one visible character, so a label made only of
spaces, combining marks, allowed format characters or unassigned code points is
rejected. The error names the first rejected code point, such as `U+200B`, but
never repeats the label.

### Fragment metrics and `expression`

!!! note "Governed-metrics API"
    Fragment metrics are part of the governed-metrics API (see
    [Deploying](deploying.md#governed-metrics-api-and-metric-interchange)).

A fragment metric is defined by `fragment`, a parameterized member body, and has no SQL of its own. No `expression`
is compiled from it, stored or answered.

- **Reading.** A fragment metric reads as `Metric` (see [Views and kinds](#views-and-kinds)): `kind` is `fragment`
  and the body is in `fragment` (`spec`, `dataSourceId`, `sourceTable`). For example,
  `GET /namespaces/{ns}/metrics/paid_with` answers `{"model": {...}}`. It has no `MetricDefinition` form, so it is
  never in `metrics`, and `?view=metrics` does not find it. Without the `viewSource` permission
  ([Cedar policies](cedar-policy-authoring.md)), `spec` and `sourceTable` are withheld.
- **Writing.** `POST` and `PUT` take the fragment in `fragment`. A create or update of a fragment metric answers
  `model`, the same `Metric` that a read answers, instead of `metric`. A raw SQL metric's answer is `metric`, as
  before.
- **The fragment wins.** When a body carries a `fragment`, any `expression` sent beside it is ignored. This applies
  to a create, an update, a validation, a metric-record import and an OSI 1.0 import. The answer's `warnings` name
  it as `expression_ignored`; an OSI 1.0 import's warnings name the metric instead ("the expression beside its
  fragment was ignored"). Carrying both is never a refusal in itself, but the ignored `expression` is still checked
  as one: a dialect outside the list (`trino` in lower case, say) is refused (`not_in_enum`).
- **Turning a fragment metric into raw SQL.** An update of a fragment metric that sends an `expression` and no
  `fragment` would make it a raw SQL metric, dropping its fragment, parameters and presets. Without an opt-in it is
  refused `409` with `code` `kind_mismatch`, and nothing changes, so a client written for v0.3.11 (which knows only
  raw SQL metrics) never converts a metric by a read-then-replace. To convert on purpose, send the update with
  `?view=models`: the metric becomes raw SQL and the update's `warnings` carry `raw_sql_conversion`. The answer is the
  same with or without the view. To keep a fragment metric, send its `fragment` on every update, as the console does.

  ```http
  PUT /namespaces/{ns}/metrics/paid_with
  {"description": "...", "dataSourceId": "S1", "sourceTable": "orders", "expression": {"dialects": [...]}}

  HTTP/1.1 409 Conflict
  X-Amzn-ErrorType: ConflictError

  {"code": "kind_mismatch", "message": "Metric 'paid_with' is stored as a fragment metric, and this body sends no
  fragment, so it would become a raw SQL metric. Send its fragment to keep it a fragment metric, or send the request
  with ?view=models to convert it to raw SQL."}
  ```

- A body with neither `expression` nor `fragment` is refused (`schema_validation`, field `metric.body-shape`).
- A name is held once per namespace, whatever the metric's kind: creating a name another metric holds is refused
  `409`.

## Metric Validation

Before saving, metrics are validated through multiple checks. Validation is
split into **hard** checks (reject the request with `400`) and **soft** checks
(publish the metric and return a warning). The guiding rule: a check is hard
only when the metric would be provably broken or unsafe; anything that the
query engine can independently guard at serve time stays soft so onboarding a
metric is never blocked by a false positive.

| Check | What it Verifies | Outcome |
|-------|-----------------|---------|
| Data source exists | `dataSourceId` resolves to a source in the namespace, in an `APPROVED`/`COMPLETED` status | **Hard — `400`** |
| Table existence | `sourceTable` is present in the source's catalog | **Hard — `400`** when absence is provable (see below) |
| SQL safety | Expression contains data-modifying/administrative SQL, locking reads, filesystem/network functions, or delay/lock functions | **Hard — `400`** (security) |
| SQL syntax and shape | Every dialect parses as a complete `SELECT`; the expression Tier 1 selects is also executable as Trino SQL | **Hard — `400`** |
| SPARQL query | A `queryBackend: SPARQL` metric holds one query with no `dialect`, names a graph source, and the query is a SPARQL 1.1 read query (`SELECT` or `ASK`) the SPARQL firewall admits | **Hard — `400`** |
| Column existence | Referenced columns exist in the table | **Soft — INFO** |

### SQL Expression Requirements

The SQL expression is checked for **safety, syntax, and executable shape**.
All three are hard gates because persisting a metric that Tier 1 cannot execute
causes a silent fallback instead of a working metric:

- **DML/DDL is hard-blocked (`400`).** Any data-modifying or administrative
  statement is rejected and never persisted, whether it is standalone, stacked
  (`SELECT 1; TRUNCATE x`), CTE-nested, or an unrecognized verb. Metrics are
  read-only by definition.
- **Side-effecting reads are hard-blocked (`400`).** This includes locking
  clauses such as `FOR UPDATE`, filesystem/network access, sequence mutation,
  advisory locks, and resource-delay functions such as `pg_sleep`,
  `SLEEP`, and `BENCHMARK`.
- **Bare SQL expressions and parse errors are hard-blocked (`400`).** `COUNT(*)` must be
  written as a complete query such as `SELECT COUNT(*) FROM orders`. (This is about
  raw SQL text; a fragment metric, described above, is defined by `fragment` and
  has no `expression`.)
- **Tier 1 compatibility is hard-blocked (`400`).** Each entry is validated in
  its declared dialect. Tier 1 prefers the `TRINO` entry and otherwise uses the
  first entry, so that selected expression must also parse as complete Trino
  SQL. Add an explicit `TRINO` entry when another dialect uses engine-specific
  syntax.

#### Migrating Existing Bare SQL Expressions

Bare SQL expressions accepted by earlier releases are not grandfathered for
execution. They remain stored after an upgrade, but the serve-time SQL Firewall
applies the same complete-query rule and will not execute them. Update each
legacy definition before relying on it for Tier 1:

| Legacy bare expression | Complete query |
|-----------------|----------------|
| `COUNT(*)` | `SELECT COUNT(*) FROM orders` |
| `SUM(orders.total_amount)` | `SELECT SUM(orders.total_amount) FROM orders` |
| `SUM(total_amount) / COUNT(*)` | `SELECT SUM(total_amount) / COUNT(*) FROM orders` |

Use `POST /namespaces/{namespaceId}/metrics/validate` on the replacement
definition first, then update the metric with
`PUT /namespaces/{namespaceId}/metrics/{name}`. Create, update, validate, and
OSI import all enforce the complete-query rule, so an import containing a
legacy bare expression records an error for that metric instead of persisting it.

A metric stored by an earlier release that reads through a table function or
pass-through query (see the table below), or that calls one of the
query-running or relation-dumping functions listed there, is no longer executed
either. Rewrite it to read the named source tables, check the rewrite with
`POST /namespaces/{namespaceId}/metrics/validate`, then update the metric.

#### SQL Safety Reference

Metric SQL is read-only. The onboarding checks and serve-time SQL Firewall
share the same policy and reject side effects even when they are nested in a
CTE, stacked after a semicolon, or exposed through a function:

| Category | Examples that are rejected |
|----------|----------------------------|
| Data and schema changes | `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `DROP`, `TRUNCATE`, `GRANT`, `COPY`, `CALL` |
| Locking reads and table hints | `FOR UPDATE`, `FOR SHARE`, `WITH (UPDLOCK)`, `WITH (TABLOCKX)` |
| Filesystem, network, and external execution | `pg_read_file`, `pg_ls_dir`, `pg_ls_logdir`, `dblink_exec`, `dblink_send_query`, `LOAD_FILE`, `OPENROWSET`, `xp_cmdshell` |
| Functions that run a query or dump a relation named in an argument | `query_to_xml`, `table_to_xml`, `database_to_xml`, `ts_stat`, `lo_get`, `pg_stat_statements` |
| Table functions and pass-through queries | `TABLE(pg.system.query(query => '...'))`, `OPENQUERY`, `EXTERNAL_QUERY`, `JSON_TABLE`, a user-defined function in `FROM` or `LATERAL` (`generate_series` and `UNNEST` are allowed) |
| Sequence and session mutation | `nextval`, `setval`, `set_config`, `pg_notify`, `LAST_INSERT_ID` |
| Advisory locks and resource delays | `pg_advisory_lock`, `GET_LOCK`, `pg_sleep`, `SLEEP`, `BENCHMARK`, `SYSTEM$WAIT` |
| Administrative control functions | `pg_terminate_backend`, `pg_reload_conf`, `SYSTEM$ABORT_SESSION`, `SYSTEM$CANCEL_QUERY` |

This list explains the always-blocked categories and common examples: a
**function denylist** that is enforced in every mode. On top of it, metric SQL
may call **only functions on the per-dialect allowlist** — the common scalar,
aggregate, window, date/time, string, math, conditional and cast built-ins.
An unknown or user-defined function, and a schema-qualified or quoted-identifier
call that names a function outside the built-ins, is rejected with
`Expression uses function '<name>' which is not in the SQL function allowlist`.
Unknown statement types and dangerous functions from an unrecognized dialect
are still rejected conservatively. See
[Access Control on Queries](serve.md#access-control-on-queries) for
the query-time enforcement layers.

In Trino, a named field may follow a single-index subscript (`items[1].quantity`)
or the built-in `ELEMENT_AT` (`ELEMENT_AT(items, 1).quantity`). Array indexes and
map keys use the same rule. Parentheses are allowed around either lookup and
around a `ROW` constructor cast to a type declaring the requested field.
Other computed field bases, slices, and comma-separated indexes are rejected.
The referenced expressions still go through the usual SQL checks, and Trino
checks the result type and field name. PostgreSQL and unspecified dialects
retain the conservative computed field access policy.

> **Upgrade note.** A metric stored by an earlier release that calls a function
> outside the allowlist (an unknown or user-defined function, or a
> schema-qualified/quoted-identifier call) is refused at validate, evaluate and
> serve time, and must be rewritten to use the built-ins above. To find such
> metrics before enforcing, set `SQL_FUNCTION_POLICY=log` on the metric Lambdas
> (this covers the function allowlist and the unit, digest-size and interval-step
> checks; the identifier-building functions `DYNAMIC_IDENTIFIER`, `XMLELEMENT`,
> `JSON_TABLE`, `STRUCT_EXTRACT` and `GAP_FILL` are always refused, because a name
> inside their text argument reaches the database as an identifier)
> and the serve runtime: the call is allowed through but logged
> (`metric_sql_function_not_in_allowlist` / `sql_firewall_function_not_in_allowlist`)
> so operators can collect what a stack would refuse. The denylist above is a
> separate control and stays enforced even under `log`.

### Source Table Existence: Provable Absence Only

`sourceTable` is hard-validated, but only when its absence can be **proven**:

- **`400` (provable absence)** — the source's catalog was read successfully,
  it enumerates at least one table for the source, and the declared
  `sourceTable` is not among them. The web app only offers catalog tables, so
  the API enforces the same constraint for direct/bulk callers.
- **`503` (catalog unavailable)** — the catalog lookup was configured but its
  read failed. Enforcement is impossible on a source that should be readable,
  so the request fails closed rather than silently accepting.
- **Soft warning (unprovable absence)** — the namespace has no provisioned
  catalog lookup, or the catalog is readable but empty for the source (e.g. a
  `COMPLETED` source whose assets are not yet steward-approved). Absence
  cannot be proven, so the metric publishes with an `INFO` warning
  (pre-existing behavior).

### Validate Without Saving

`POST /namespaces/{namespaceId}/metrics/validate` accepts the same body as
**CreateMetric** without persisting anything — see **ValidateMetric** in the
[API Reference](#/api-reference).

Response:
```json
{
  "warnings": [
    {"field": "column_reference", "message": "Column 'total_amount' not found", "severity": "INFO"}
  ]
}
```

## Multi-Dialect Expressions

Metrics support multiple SQL dialects so the same business metric works across different engines:

```json
{
  "expression": {
    "dialects": [
      {"dialect": "TRINO", "expression": "SELECT SUM(total_amount) FROM orders"},
      {"dialect": "POSTGRESQL", "expression": "SELECT SUM(total_amount) FROM orders"},
      {"dialect": "REDSHIFT", "expression": "SELECT SUM(total_amount::DECIMAL) FROM orders"}
    ]
  }
}
```

Tier 1 treats the dialect list as follows:

1. If a `TRINO` entry exists, Tier 1 selects it regardless of list order.
2. If no `TRINO` entry exists, Tier 1 selects the first entry. That expression
   must be valid both in its declared dialect and as executable Trino SQL.
3. Every other entry is still validated in its declared dialect even though
   Tier 1 does not select it.

The selected Trino expression is executed directly for Athena-backed sources
and transpiled to the source engine for direct JDBC sources. Add an explicit
`TRINO` entry whenever a PostgreSQL, Redshift, MySQL, SQL Server, or Snowflake
variant uses engine-specific syntax. For example, keep a portable Trino
expression alongside a PostgreSQL expression that uses `::numeric` casts,
rather than putting the PostgreSQL expression first and relying on fallback.

## SPARQL Expressions

A metric's `queryBackend` names the language of its expression: `SQL` (the
default when absent) or `SPARQL`. `dialect` stays the SQL flavour of a SQL
statement. A SPARQL metric holds one SPARQL 1.1 query, with no `dialect`, and
names a graph (`RDF_SPARQL`) data source as its `dataSourceId`:

```json
{
  "name": "order_count",
  "description": "Number of orders in the order graph",
  "queryBackend": "SPARQL",
  "dataSourceId": "order-graph",
  "expression": {
    "dialects": [
      {
        "expression": "PREFIX ex: <http://example.org/shop#> SELECT (COUNT(?o) AS ?total) WHERE { ?o a ex:Order }"
      }
    ]
  },
  "aiContext": {"synonyms": ["number of orders"]}
}
```

The query is a read query, `SELECT` or `ASK`, over the source's own data:
updates, `SERVICE`, `FROM` and `GRAPH` clauses are refused when the metric is
saved. `sourceTable` is optional for a SPARQL metric; when given, it is a label
for what the query reads (for example the class `ex:Order`) and is not looked
up in a table catalog. A SQL metric names a SQL source and its `sourceTable`, as
before.

A SPARQL metric is exported as a metric-record file (export-metric-records).
OSI 1.0 carries SQL only: an OSI export leaves a SPARQL metric out and names it
in `losses` (reason `sparql_metric`), and an OSI import refuses a `SPARQL`
dialect.

## Bulk Import (OSI Format)

For teams with many metrics, import in bulk using the OSI v1.0 format — the
schema originally published as **Open Semantic Interchange (OSI)**, now
developed at the Apache Software Foundation as
[**Apache Ossie (incubating)**](https://github.com/apache/ossie). The OSI 1.0
importer and exporter below (`import-osi`, `export-osi`) are unchanged. To move
a namespace's SQL definitions as Apache Ossie 0.2, use `ExportMetrics` with `documentFormat=ossie` and
`ImportMetrics` with `documentFormat: "ossie"` (see [Ossie 0.2 Files](#ossie-02-files) and
[COA-Native Files](coa-native.md)):

1. Navigate to **Metrics** → **Import**
2. Choose a `.json`, `.yaml` or `.yml` file. The console reads its format from the file: OSI 1.0, Ossie 0.2 or
   COA-native. For an Ossie file from another tool you can pick the target data source for its datasets.
3. Context Ontology Accelerator validates and creates all metrics in batch. An OSI 1.0 file runs as a background
   import job; an Ossie or COA-native file is imported all or nothing, unless you choose **Import the rest** after the
   console lists what it can't store.

**Metrics** → **Export** offers two formats: **OSI 1.0 (YAML)** for the metrics you choose (all, selected or
filtered), and **All metric definitions (JSON)**: the whole namespace, the SQL
definitions as an Ossie 0.2 file when it has any and, when it has graph definitions, a COA-native file.

A fragment in an OSI 1.0 file is imported as written even where `CreateMetric` would refuse it (more than 50
filters, say, or a bound that is not a number, which then sets no bound), and the import's warnings name each such
point.

A queued import creates each new metric only while its name is free: if another writer creates a metric of that
name after the import planned it, the import leaves it alone, names it in the job's errors ("created or changed by
another writer since this import planned it") and counts it nowhere. A metric the import planned to update is
written only while it is still as the plan read it. If another writer changed or deleted it after planning, the
import leaves it as it is, names it in the job's errors ("changed or deleted by another writer since this import
planned it") and counts it nowhere. A chunk that is applied again after a crash counts its own earlier writes once,
and does not overwrite an edit made after its first apply. A metric a CREATE of the file wrote, that another writer
deleted in between, is created again. Two limits remain: a metric name that appears more than once in one chunk is
not checked, and an edit that lands in the few milliseconds between the check and the write is still overwritten.

An OSI file may use YAML anchors and aliases, as `yaml.dump` writes them when a generator reuses one block across
many metrics. Such a file is refused as invalid YAML only when its aliases would write out more than 5,000,000 values
or 50,000,000 characters beyond what the file holds itself, or when an alias names an object that contains it: a
generator sharing one block across 9,000 metrics adds about 1.2 million characters. A file over 50,000,000
characters, or an upload over 200,000,000 bytes, is refused before it is parsed; an upload is refused from its size,
before it is read.

Each imported metric must reference a data source in the same namespace whose
status is `APPROVED` or `COMPLETED`. When `source_table` is present and the
approved catalog can enumerate tables, the table must also exist in that data
source. Metrics with missing, unapproved, or provably invalid source references
are recorded as import errors and are not persisted.

### Binding a metric to a data source (`custom_extensions`)

OSI describes *what* a metric is; it does not say which onboarded data source
or table it runs against, or which ontology classes it governs. That
accelerator-specific metadata travels in the OSI-standard `custom_extensions`
list on each metric, under `vendor_name: COA`:

```yaml
osi_spec_version: "1.0"

datasets:
  - name: public.orders
    data_source_id: ds-warehouse-prod

metrics:
  - name: total_revenue
    description: "Total revenue from completed orders"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT SUM(CASE WHEN status = 'completed' THEN amount ELSE 0 END) FROM public.orders"
    ai_context:
      synonyms: ["total sales", "gross revenue"]
      instructions: "Use for questions about revenue or sales totals."
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-warehouse-prod   # required
          source_table: public.orders          # required
          unit: USD
          return_type: decimal
          time_dimension: month
          ontology_concepts:
            - Revenue
            - FinancialMetric
```

| Field               | Required | What it controls                                                                                                   |
| ------------------- | -------- | ------------------------------------------------------------------------------------------------------------------ |
| `data_source_id`    | yes*     | The onboarded data source the metric is bound to. Must be `APPROVED` or `COMPLETED`.                               |
| `source_table`      | yes*     | The table the expression is evaluated against. Checked against the source's catalog when it can enumerate tables.  |
| `unit`              | no       | Display unit shown alongside results (e.g. `USD`, `count`, `percent`).                                             |
| `return_type`       | no       | Scalar type of the result (e.g. `decimal`, `integer`).                                                             |
| `time_dimension`    | no       | Default time grain: one of `day`, `week`, `month`, `quarter`, `year`.                                              |
| `ontology_concepts` | no       | Ontology classes this metric governs (`:governedMetricFor`). A name that is not an IRI is matched by text, ignoring language tags, against a class's `rdfs:label`, `skos:prefLabel` or `skos:altLabel` in the namespace; if several classes match, `rdfs:label` wins, then `skos:prefLabel`, then `skos:altLabel`, then the lowest class URI. A name that matches nothing is dropped with a warning. Validated against the published ontology by Check 6.  |
| `label`             | no       | Display-only label for the console's metric lists and the metric page's heading. Put matching terms in `synonyms`. |

\* If the document has exactly one `datasets` entry, `data_source_id` is
inferred from it, and a missing `source_table` defaults to the metric name. Both
fallbacks are reported as warnings in the import response; declare them
explicitly.

`label` follows the same rules as the API's `label` field (see
[label rules](#label-rules)). A `label` that breaks a
rule (including a non-string such as `label: yes`) fails that metric only.
`null` or a missing key means no label. Import replaces existing metrics, so
re-importing a file without `label` clears the label, and the overwrite warning
says so. A `label` at the top level of a metric, outside `custom_extensions`, is
ignored with a warning. COA versions before labels existed ignore the key, so
importing a newer export there drops labels without a warning.

Vendor-prefixed top-level keys such as `x_coa:` are **not** part of OSI and are
ignored. The importer emits a warning naming the key when it sees one, and the
metric lands without its COA metadata (in particular, without an ontology
binding, so Check 6 has nothing to validate). If you have OSI files written in
that older shape, move the block under `custom_extensions` as shown above;
`GET /namespaces/{ns}/export-osi` always writes the `custom_extensions` form
and is a convenient way to see the expected layout for existing metrics.

The OSI export holds only what the caller may read. The route needs
`viewSource` (without it, it answers `403`). Without `viewOntology`, each
metric's `ontology_concepts` is left out of the file, so re-importing that file
drops the metrics' ontology binding.

## Metric document import and export

`ImportMetrics` (`POST /namespaces/{namespaceId}/import-metrics`) and `ExportMetrics`
(`GET /namespaces/{namespaceId}/export-metrics`) require `documentFormat`: `coa-native`, `ossie`,
`metric-records`, `governed-documents` or `osi`. The service never guesses an encoding from the file.
On import it is a JSON body member; on export it is a query parameter. `format=inline|s3` remains delivery.

Every import accepts exactly one of `content` or `s3Key`; `governed-documents` also accepts an inline
`documents` array. Use the existing `POST .../import-osi/upload-url` to upload every encoding, then send
the `s3Key` it returned. This avoids the API WAF’s 8 KB request-body limit. The existing bounded
UTF-8 reader still checks the uploaded file. An `s3Key` belongs to the caller who requested it and to that
namespace: send it unchanged, from the same caller. Any other key, including another caller's upload, is
refused with `400`.

For example, an uploaded record file is imported with:

```json
{"documentFormat": "metric-records", "s3Key": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d/imports/u-64c5aa6554b57c4c9399936bbf728ca7/3f2c9e1a-7b4d-4e8f-9a6b-1c2d3e4f5a6b/metrics.yaml"}
```

A synchronous import writes every admitted object or none and publishes searchable metric records only
after the outer store commit succeeds. Set `dryRun: true` to run the same admission against caller-readable
state without persistence or publication. Codec refusals become `result.validation` with `valid: false`;
source/grant failures retain their HTTP status. OSI refuses true `dryRun` with `400 unsupported_feature`.

Successful imports return `documentFormat` and exactly one typed member of `result`:
`coaNative`, `ossie`, `metricRecords`, `governedDocuments`, `osi`, or `validation`. For example:

```json
{"documentFormat": "governed-documents", "result": {"validation": {"valid": true}}}
```

Exports return `documentFormat`, inline `content` or an S3 `downloadUrl`, and the codec’s omission report.
A known `withheld` count is an integer; an unknown count is omitted and the loss report says the store was
unavailable. Native/record `as=json|yaml`, native `kind`/`key`, record `name`, Ossie `fragmentMetrics`,
governed `dataSourceId`, and OSI repeated `names` apply only to their encoding. Unsupported controls
are refused. Ossie imports retain `dataSourceId` and `acceptLosses`; governed imports retain a single
`dataSourceId`, `replace` and their loss contract.

The existing OSI import/export, upload URL and job routes remain available with their existing contracts.

Governed-document export requires one approved `dataSourceId`. It exports readable raw datasets,
relationships, entities, segments and metrics as JSON; a visible model needing another source is refused
with `400 multiple_data_sources` instead of rebinding it. Carried foreign extensions are reported as
losses; use their interchange encoding to retain them.

The eight experimental format-specific operations are removed; callers must use these two operations.

## Metric-Record Files

A metric-record file holds metrics exactly as `CreateMetric` takes them, so a set of metrics can move between
namespaces or environments, or be kept in version control:

```json
{
  "format": "coa-metric-records",
  "metrics": [
    {
      "name": "order_count",
      "description": "Orders placed",
      "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(order_id) FROM orders"}]},
      "dataSourceId": "ds-1",
      "sourceTable": "orders"
    }
  ]
}
```

The same file can be written in YAML. Each record has `expression`, `fragment`, or both, as in `CreateMetric`: when
both are present the fragment wins. A record exported from a fragment metric carries its `fragment` and no
`expression`.

The metric-record export and import, like the Ossie ones below, are part of metric interchange (see
[Deploying](deploying.md#governed-metrics-api-and-metric-interchange)).

- **Export:** `GET /namespaces/{namespaceId}/export-metrics?documentFormat=metric-records` answers the file in `content`, or with
  `&format=s3` a download URL for a large file. It holds only the metrics you may read. Beside the file, `losses` names
  each other object of the namespace the file can't hold (a segment, a dataset, a governed metric) with the export that
  carries it, and `withheld` counts the objects your grant hides without naming them. Every export answers both.
  `&name=order_count` answers a file with that one metric (`withheld` is 0), or 404 when no metric of that name is
  yours to read. `&as=yaml` writes the same file in YAML instead of JSON.
- **Import:** `POST /namespaces/{namespaceId}/import-metrics` with `documentFormat: "metric-records"` and the file in `content`, or with the `s3Key`
  of a file uploaded through `POST /namespaces/{namespaceId}/import-osi/upload-url` (name it `.yaml` or `.yml`: a JSON file is valid YAML). Deployments behind the API's WAF
  refuse request bodies over 8 KB, so send anything larger by `s3Key`. A file holds at most 200 records.

An import creates every record or none. Each record is checked exactly as `CreateMetric` checks a body, and its name
against the file's other records and the namespace's metrics. When anything fails, nothing is written, and the
answer lists every error with the record and field it is about, for example
`metrics[1].fragment.filters[0].param: ...`.

- When a check can't run (a source or the catalog is unavailable), the import answers 503 and writes nothing; retry
  later.
- YAML is read with YAML 1.1 rules, so `1:30` is the number 90 and `yes` is true; quote a value meant as text. A
  YAML number that is not a finite decimal (`.inf`, `.nan`) is no number a record can hold: the file is refused as
  unreadable (`unreadable_file`).
- The metrics are written in one write, so the file is stored whole or not at all. A name another writer took since
  the checks is refused `already_exists` on its record (400). If another writer changed the namespace's metrics
  meanwhile, the import answers 409 `revision_conflict`; import the file again. A write that fails answers 503. None
  of these stores anything.

## Ossie 0.2 Files

COA renders segment predicates and member counts in `ANSI_SQL`. Exported segment predicates use source column names.
When a predicate's fields carry a column name different from the field name (a renamed or quoted column), the export
also records the field names in a `predicateFields` list, one per comparison, so the predicate imports back to the
same fields. An import refuses a `predicateFields` list that does not line up with the predicate — a different number
of entries than the predicate has comparisons, a field the dataset does not have, or a field whose source column is
not the one the comparison reads — rather than guessing which field each comparison meant.
In field expressions, segment predicates and aggregate measures, COA double-quotes a column name that any SQL engine
it exports for reserves — Trino, Athena, Redshift, Snowflake, Spark or DuckDB — or that ANSI SQL reserves. A quoted
name keeps the exact case the catalog records for the column, which is its physical name: Trino, Athena and Redshift
fold an unquoted name to lower case, and a catalog on those engines records it lower-case, so `"date"` names that
column; a Snowflake catalog records the upper-case physical name, so it exports `"DATE"`. The quoted form therefore
names the same column the unquoted name resolved to — unless a catalog records a name in a case different from the
physical column, which is a catalog error.
For example, a measure on the `order` field of `sales` exports as `SUM(sales."order")`. Apache Ossie defines `OSSIE_SQL_2026`,
so other tools may interpret COA's expressions differently or ignore them.

An Ossie export (`GET /namespaces/{namespaceId}/export-metrics?documentFormat=ossie`, or with `&format=s3` a download URL for a large file)
writes the namespace's SQL definitions as one Apache Ossie 0.2 document: datasets, relationships, segments and
metrics, raw SQL metrics included. COA's own fields travel in each object's COA extension
(`vendor_name: COA`), and the file's COA extension lists the sources it references by name.

- **What the file can't hold.** Beside the document, `losses` names each object the file does not hold, with its
  reason: a graph object (`graph_source`, it is in the [COA-native](coa-native.md) export), a raw SQL metric
  stored before this release and not edited since (`legacy_metric`, exported in OSI 1.0; its next edit brings it into
  the file), or by default a fragment metric (`fragment_metric`, exported as a metric-record file and in OSI 1.0). With
  `&fragmentMetrics=true` the file holds each fragment metric instead, and the import rebuilds it; see
  [Fragment Metrics in Ossie](ossie-fragment-metrics.md). `withheld` counts the objects your grant hides, without
  naming them.
- **Fragment member fields.** The count reuses the governed field that reads the member column. If another field
  already uses the column's name, the export declares a field with a free name such as `order_id_2` and reports
  `fragment_member_field_conflict` with that name. The file retains the complete fragment record for re-import.
- **A graph-only namespace** has no relational dataset Ossie can hold: the export is refused with
  `graph_only_namespace` and points to the COA-native export.
- **Import** (`POST /namespaces/{namespaceId}/import-metrics`, `documentFormat: "ossie"`, the file in `content` or by `s3Key`) is all or nothing.
  It reads any Ossie 0.2.x version: `0.2.0`, `0.2.5`, or a pre-release such as `0.2.0.dev0` or `0.2.3rc1`. A file
  of another version (`0.1.9`, `0.3.0`, `1.0.0`) is refused with `unsupported_version` before anything is written.
  The export writes version `0.2.0`.
  Every source the file references must be registered in the target namespace. Into another namespace, each source is
  found by the name the file lists for it, and the file's objects are written on that source. A source with no single
  match there is refused before anything is written.
- **Another tool's file** (no COA extension) gets fail-closed defaults: an entity only from a primary key, no declared
  dimensions and no segments. Send `dataSourceId` for its datasets. An item COA can't store refuses the whole file,
  with that item's refusal and every loss listed. With `acceptLosses: true` the rest is stored, and the losses are on
  the report.
- A name or key already taken refuses the import (`duplicate_name`), also when the metric or segment holding it is
  one your grant hides. A fragment-metric record whose name a raw SQL metric holds is refused `already_exists`.

## How Metrics Are Used in Queries

When a user asks a question that names a raw-SQL metric, the query engine:

1. **Tier 1 (Metric Resolution)**: matches the question to the metric by
   name or synonym: first an exact, case-insensitive match, then a fuzzy string
   match (similarity of at least 0.88) that tolerates a typo, plural or
   abbreviation of a traditional metric's name or synonym, SQL or SPARQL; a
   near miss answers with a confidence below 1.0. Governed (fragment)
   definitions are matched exactly, with variants authored as
   synonyms. Tier 1 does not use embeddings, so a question that paraphrases a
   metric without its name or a synonym falls through to Tier 2. Add the
   phrasings your users use as synonyms
2. Declines when it cannot confirm the metric covers the whole question; a
   decline falls through to Tier 2, then Tier 3
3. Retrieves the metric's SQL expression and executes it **verbatim** through
   the SQL Firewall (enforcing table/column access controls)

Tier 1 does **not** rewrite the metric's SQL from your wording. A question that
names a metric *and* narrows it — *"What was total revenue **last quarter**?"*
— is a partial match: executing the stored expression would return the
unfiltered total as though it answered the narrower question. Tier 1 therefore
declines it and lets **Tier 2 generate the SQL**, which can express the time
filter. The two supported ways to keep such a question on the deterministic
metric path are `options.dimensions` (bind the filter as a parameter) and
`options.tierOverride: 1` (explicit instruction). See
[Questions carrying a qualifier fall through to Tier 2](serve.md#questions-carrying-a-qualifier-fall-through-to-tier-2)
in the Serve guide for the full routing rules. A question about fragment metrics
is read into a call instead, and its SQL is composed from their definitions; see
[Fragment metrics](serve.md#fragment-metrics).

**Declining is not discarding.** When Tier 1 steps aside, Tier 2 receives your
metric's expression, description and declared dimensions as authoritative
context, along with the part of the question Tier 1 could not apply. Tier 2
extends your definition instead of re-deriving the calculation from the schema,
so a question that falls through still starts from the governed formula — the
point of authoring it centrally. The `t1.metric_match` trace step reports
`governedDefinitionForwarded: true` when this happened.

This is also why the **description** field is worth writing properly: it is the
only place the *meaning* of the metric travels, and Tier 2 reads it alongside the
SQL when extending your definition. An expression alone does not say that
`active_customer` means operational recency rather than account status.

### Graph sources: what a count, sum or members read checks

On a graph source, a member count, a SUM, AVG, MIN or MAX of a member's own value, and a members read over segments that
are all combined with AND run as one plain pattern: each member is counted or summed once however many ways it matches a
segment. A members read checks that each member it lists is an IRI. A measure read checks that every value has the
declared datatype and form, and a SUM or AVG refuses a member that has more than one value. A members read returns
every member of the set, up to `maxMembers`, or is refused `row_limit`; it is never cut to a first page. A
`maxMembers` above the deployment's `METRIC_GRAPH_MAX_MEMBERS` (10,000 by default; see
[Deploying](deploying.md#graph-tier-1-and-metric-refresh)) is refused `out_of_bounds`. A read with OR, an exclusion, a grouping, a filter or a time
range is checked more broadly. The metric service's `METRIC_GRAPH_SIMPLE_READS` environment variable (`false`, `0` or `no`) turns
the plain pattern off.

A graph read also answers these as a SQL source does on the same rows:

- A grouped read whose fact has no value for the grouping dimension puts that fact in a group with no key, listed
  after the others, as SQL's `NULLS LAST` does. That group counts toward the group limit.
- A number parameter may state its own comparison, `{"operator": "gte", "value": 5}` (`eq`, `gt`, `gte`, `lt`,
  `lte`, or `between` with `[low, high]`), instead of the one the segment declares. A preset cannot also set that
  parameter (`binding_conflict`), and an operator the parameter does not take is refused `not_in_enum`.
- A filter may compare a date field, or a field the fact reaches through its relationships. A field reached through
  relationships must declare the measure's fact dataset.
- A segment whose body counts something per member (`GROUP BY ?member HAVING (COUNT(DISTINCT ?x) >= ?min)`) is
  stored and served. A member with nothing to count has a count of zero, so a threshold of `0`, or `lt 1`, includes
  it. The threshold must be a number parameter. A SQL source has no count-threshold form: COA refuses such a body
  on a SQL dataset when it is written, and a SQL call that names one is refused `unknown_metric`.

### When a metric change reaches queries

Each query-serving instance caches a namespace's metrics and reads them again at most once every **5 minutes**, on the next question for that namespace after the interval. A created, updated or deleted metric therefore reaches an instance within 5 minutes of that instance's last read of the namespace. A question that misses Tier 1 also reads the namespace at once unless it was read within the interval, so a new metric often appears sooner. If the graph database is slow, the question is answered from the cache while the read finishes in the background (except on a newly started instance, whose first full load the question waits for); if the read fails, the cached metrics stay in use and the next read is tried after another interval. The interval is the serve runtime's `SERVE_TIER1_LOOKUP_TTL_S` (see *Internal Environment Variables* in [Deploying](deploying.md)); a shorter interval means more metric reads against the graph database.

When a Tier 1 miss discovers a new parameterized metric, composition tries those freshly read definitions in the same question. You do not need to repeat the question to use that lookup. The cache interval and the limits on graph-database reads still apply.

## Evaluating Metrics Directly

`POST /namespaces/{ns}/evaluate-metrics` (EvaluateMetrics) evaluates governed metrics over one entity's members in a
single structured call, without a natural-language question. It is Tier 1's own route: the call names only declared
objects, anything else is refused with a typed code, and a refused call never falls back to another tier.

It evaluates metrics that aggregate one field (a `measure` with `agg` and `field`), on a SQL source or a graph
source, and it counts or lists an entity's members. It does not evaluate metrics defined by SQL: a raw SQL metric
(`expression`) or a fragment metric (`fragment`), such as one saved through `POST /namespaces/{ns}/metrics`, is not
in its catalog, and a call that names one is refused `unknown_metric`. Ask about such a metric through Serve instead.
Tier 1 answers a question about a fragment metric on its fragment path (see
[Fragment metrics](serve.md#fragment-metrics)), and a question that matches a raw SQL metric by running that metric
(see [How Metrics Are Used in Queries](#how-metrics-are-used-in-queries)).

These routes, and the segment and governed-model routes below, are part of the governed-metrics API (see
[Deploying](deploying.md#governed-metrics-api-and-metric-interchange)).

Read the catalog first. `GET /namespaces/{ns}/evaluate-metrics/catalog` (GetEvaluateCatalog) returns the namespace's
entities, with the dimensions a member count may group by, and its stored segments and metrics. A call may name only
what it lists, and your metric grant applies to both routes, so a metric outside your grant is absent from the catalog
and refused by EvaluateMetrics as if it did not exist (in strict grant mode, the default; if the grant can't be
read, both routes answer `503`).

```json
POST /namespaces/{ns}/evaluate-metrics
{ "entity": "customer", "segments": [{ "segment": "real" }], "metrics": ["revenue"] }

200
{ "status": "ok", "value": "180.00", "answerExecutions": 1 }
```

- **The request** names one `entity` and selects its members with `segments` (each with its bound `params`), combined
  by `segmentLogic` (`AND`, the default, or `OR`). It reads one metric, named in `metrics`, or a member `count` or the `members`
  themselves with `read`, optionally grouped (`groupBy`), filtered on fields the metric declares filterable
  (`filters`) and limited to a `timeRange`.
- **Values are exact.** Decimals are strings (`"180.00"`), counts are integers (strings beyond 2^53 - 1), and an
  average is `{avg, sum, count}`. A grouped answer lists `groups`, with `overlap: true` when a member falls in more
  than one group. Facts or members with no value for the grouping dimension come back as one group with key `null`,
  listed last, on SQL and graph sources alike. That group counts toward the group limit, so it can make a read
  refuse with `row_limit`. This holds for a dimension that is not a time grain or a bucket: a read grouped by a time
  grain (or, on graph, by buckets) refuses `incomplete_dimension` when a fact has no time value.
- **A number parameter can state its own comparison.** In place of a value, a segment's `params` entry can be
  `{"operator": "<op>", "value": ...}`: `eq`, `gt`, `gte`, `lt` or `lte` with one value, or `between` with
  `[low, high]` (both inclusive, low first). The stated comparison replaces the one the segment declares, and each
  value stays within the parameter's bounds. A stated operator on a parameter that is not a number is refused
  `not_in_enum`, a wrong number of values `invalid_shape`, and a stated operator on a parameter the segment's preset
  sets `binding_conflict`. A call on a SQL or a graph source serves this form.
- **A refusal is an answer, not an error.** It is a `200` with `status: "refused"`, a `code` (for example
  `undeclared_field`, `unsupported_composition` or `revision_mismatch`), sometimes a plain-English `message`, and
  `answerExecutions` (0 when nothing ran). A malformed body is a `400`, a request without a caller identity a `403`, an
  unknown namespace a `404`, and an unreadable metric catalog or grant a `503` you can retry.
- **Limits.** A call names at most 8 segments, counting every segment in `segments` and in `segmentGroups`, unless the
  deployment sets another limit (`COA_MAX_SEGMENTS`; beyond it, `unsupported_composition`). `timeoutMs` requests a
  whole-call budget with a 1,000 ms floor, capped by the remaining channel time. When omitted, a REST call uses the
  remaining integration time after a one-second return margin (at most 28 seconds under the 29-second default).
  Time already spent at the gateway or a shorter Lambda time limit can reduce that further. If an identified caller’s
  budget expires before the service can resolve the grant, the service returns HTTP 503. Allow time for the grant
  lookup when retrying. Once the grant is resolved, a budget spent before query submission yields `deadline_exhausted`.
  A `members` read returns at most
  `maxMembers` members and refuses rather than truncating. `expectedMetricRevisions` pins the revision you read, and a
  newer one refuses `revision_mismatch`.

The console's members option shows a count when the selected members exceed its listing bound, marked “too many to list”. If the requested bound exceeds the source's row limit, the count is marked “member list unavailable”. The count uses the same entity, conditions and parameter values. A refused count stays refused; no partial list is shown. The execution total includes the queries that actually ran across both calls.

The console shows metric definition warnings near the catalog choices and beside an answer, including a refused answer. A warning about a shared metric name identifies the definition selected by Evaluate. Other diagnostics retain the metric name, code and message as plain text. Identical warnings appear once in each context.

### On graph sources

A call whose entity is a graph class is answered on the namespace's registered graph (`RDF_SPARQL`) source, as SPARQL.

- **The source must be usable.** Otherwise the call is refused `graph_source_unusable`, with a `message` that names
  the source and the fix, before the source is read: for example, the source is not `APPROVED` or not queryable
  yet, declares no named graph, or is not on this deployment's graph cluster.
- **A metric filtered by a segment** (a graph SUM, AVG, MIN or MAX with a segment filter) is evaluated with that
  segment ANDed with the call's segments:
  - the filter's segment must be on the call's entity, or the call is refused `incompatible_member`;
  - name a filtered metric alone: beside a metric with another filter or none, or with segments or segment groups
    the call ORs, it is refused `unsupported_capability`;
  - each of the metric's filter segments counts toward the 8-segment limit.
- **Filter fields.** For each graph metric, the catalog's `metricFilterFields` lists the entity it aggregates over
  and each of its filterable fields that declares the class of its values. Filter one with
  `{"dimension": <field>, "operator": "equals"}`.
- **Date fields.** A source policy that declares one date field as both `xsd:date` and `xsd:dateTime` is refused
  `bad_definition`, naming the field, predicate and source. A registered source's policy is checked whole when
  the source is registered. Otherwise only the fields the call reads are checked.

### Seeing the query without running it

`POST /namespaces/{ns}/evaluate-metrics/compile` (CompileMetrics) takes the same call as EvaluateMetrics, without
`timeoutMs` (one sent is refused `undeclared_field`), and returns the statement EvaluateMetrics would run, without
running it: SQL on a SQL source, SPARQL on a graph source. It is checked exactly as EvaluateMetrics checks it, so a
call EvaluateMetrics refuses before running is refused here with the same code. Agents get the same operation as
the MCP tool `compile_metrics` (see [Agent Access](agent-access.md)).

```json
POST /namespaces/{ns}/evaluate-metrics/compile
{ "entity": "customer", "segments": [{ "segment": "real" }], "metrics": ["revenue"] }

200
{ "status": "ok", "language": "SQL", "dialect": "POSTGRESQL", "dataSourceId": "warehouse-pg-01",
  "query": "SELECT SUM(f.amount) AS sum_value, ... FROM orders f WHERE EXISTS (...)" }
```

- **The answer** has `status`, and when `ok` the `language` (`SQL` or `SPARQL`) and the `query`; on a SQL source
  also the `dialect` and `dataSourceId`. A refusal has `code`, sometimes a `message` (`graph_source_unusable`)
  or a `profileVersion`, and never a `query`.
- **Who sees the query.** It needs the same `readMetric` permission as EvaluateMetrics, and the `query` is shown
  only to a caller who may read its schema: SQL needs `viewSource`, SPARQL `viewOntology`. A data-analyst gets the
  `status` and the other fields without the `query`.
- **Grants apply.** A metric outside your metric grant is refused as an unknown one. A call over a table or column
  your table grant hides, or over a graph source your grant restricts (`guard_denied`), is refused.

## One Phrase, One Meaning

A phrase in a question must name one thing. When a definition would let a phrase name two, validation and import
refuse it, naming both objects, the phrase and what to change. The checks run on a governed-model
import (`ImportMetrics`, and its `dryRun: true` validation) and the create and update routes alike, against what the namespace already holds and against the
other documents of the same import, and they compare phrases ignoring case, spacing and `_` or `-`. A catalog stored
earlier is never re-checked; only a write is.

Three words below name parts of a segment. A **preset** is a named set of parameter values the segment declares
under `presets` (a `vip` preset that sets `min_total` to `500`); a question uses it by its name. A **trigger** is a
phrase under `matching.triggers` that introduces the segment's value ("bought", "fans of"). A **fixed condition** is
a segment with no value to bind: at most a threshold.

| Code | Refused when |
|------|--------------|
| `ambiguous_term` | Two metrics answer to the same name or `aiContext` synonym with different definitions. Two segments of one entity share a synonym (or one's synonym is the other's name). Two segments of one entity take values of the same class and define the same preset phrase at different levels (for example `love` as 0.95 on one and 0.8 on the other), unless each declares triggers and they share none. Two fixed conditions share a trigger or synonym. |
| `duplicate_definition` | A metric repeats the measure and filters of a stored metric and the two share a name or synonym. |

A preset phrase shared by segments over different value classes is the intended design (the value says which segment
is meant), and so is a trigger shared across classes; both stay accepted. A `replace` import never collides with the
object it replaces.

A fixed condition is picked only by its name, a synonym or a trigger, never by a preset alone. With a `big_spenders`
segment that has a `vip` preset, "how many VIP big spenders" applies the preset, while "how many VIP customers" names
no segment and is declined. A segment that takes a value is picked by that value, so a preset beside the value is
enough ("customers who love reality").

Two ways to say what several segments share without a shared synonym:

- **Name a fact dataset by its business noun.** Segments that filter one fact dataset (bought a genre, bought an
  artist, bought a media type, all over one dataset of purchased tracks) all answer to the noun of that dataset.
  Name the dataset `purchased_tracks` rather than `purchase_lines`, and "customers who bought Jazz **tracks**"
  matches, because a noun after a value that restates the dataset's name is understood as part of the condition.
  Giving each segment the synonym `tracks` instead is refused as `ambiguous_term`.
- **Declare a verb on every segment it introduces.** Tier 1 binds a value to a segment that declares the phrase
  before it. When `bought` is a trigger of the genre and media type segments only, "customers who bought AC/DC" (an
  artist) is declined rather than moved to the artist segment by the value's class. Declare `bought` on the artist
  segment too; a trigger shared across value classes is accepted.

Every refusal of `EvaluateMetrics` and `CompileMetrics` carries a `message` that says why and, where it can, what to
change, next to its `code`. For example, a count or members read that names no segment on an entity with no universe
segment is refused `unsupported_composition` with: *entity 'customer' declares no universe segment, which a call that
names only metrics needs; add a parameterless segment over every member, or name a segment in the call.*

### The source and the table must exist

A governed-model import (`ImportMetrics`, and its `dryRun: true` validation) runs the checks the metric create and
update routes run. The source the
request names must exist in the namespace, be `APPROVED` or `COMPLETED`, and be the kind the objects run on (refused
`invalid_dataset`). Each dataset's `source.table` is then checked against the source's steward-approved catalog, as a
metric's `sourceTable` is. The import is refused `invalid_dataset`, naming the dataset and the tables the catalog does know, when the absence is **proven**: the
catalog was read, lists at least one table for the source, and no unambiguous approved table resolves for the name
(the table is missing, is listed but not yet approved, or a bare name matches several). The import goes ahead when
nothing can be proven: the namespace has no catalog provisioned, or the catalog lists no table for the source yet. A
catalog that is configured but cannot be read answers 503, as on create (each catalog read gives up after a few seconds;
retry). A table is never accepted without being checked. Tables a SQL measure joins, and graph
datasets, are not checked.

## Managing Metrics

| Operation | API | Description |
|-----------|-----|-------------|
| List | `GET /namespaces/{ns}/metrics` | Every kind as `Metric` in `models`, sorted by name, and the raw SQL metrics among them as `MetricDefinition` in `metrics` (see [Views and kinds](#views-and-kinds)) |
| Get | `GET /namespaces/{ns}/metrics/{name}` | A metric of any kind as `{"model": Metric}`; a raw SQL metric also as `metric` |
| Update | `PUT /namespaces/{ns}/metrics/{name}` | Replace the whole definition: optional fields left out, including `label`, are cleared. A body with no `fragment` over a fragment metric is refused `409` (`kind_mismatch`) unless the request sends `?view=models` (see [Turning a fragment metric into raw SQL](#fragment-metrics-and-expression)) |
| Delete | `DELETE /namespaces/{ns}/metrics/{name}` | Remove a metric of any kind. With `?view=metrics`, only a raw SQL metric: a metric of another kind is `404` and is not deleted. Refused `409` (`in_use`) while another governed object references it |
| Validate | `POST /namespaces/{ns}/metrics/validate` | Check without saving |
| Bulk delete | `POST /namespaces/{ns}/bulk-delete-metrics` | Delete metrics of every kind by a list of names, by filter or all; with `?view=metrics`, raw SQL metrics only |
| List segments | `GET /namespaces/{ns}/segments` | Governed segments, each with its entity, typed parameters and presets |
| Get segment | `GET /namespaces/{ns}/segments/{segmentId}` | One governed segment |
| Delete segment | `DELETE /namespaces/{ns}/segments/{segmentId}` | Refused `409` (`in_use`) while another governed object references it |
| Import governed model | `POST /namespaces/{ns}/import-metrics` | `documentFormat: "governed-documents"`: datasets, relationships, entities, segments and metrics, all or nothing |
| Validate governed model | `POST /namespaces/{ns}/import-metrics` | The same format with `dryRun: true`; writes nothing |

### Views and kinds

Every metric has a `kind`:

- `raw`: SQL dialect statements, or one SPARQL query, run as written;
- `fragment`: a parameterized member body over one table (see [Fragment metrics](#fragment-metrics-and-expression));
- `aggregate`: one aggregate (`agg`, `field`) over a governed dataset, with segment filters.

The list, get and delete routes take an optional `view`:

| `view` | List and get answer | Get and delete reach |
|--------|---------------------|----------------------|
| none | `models` (every kind, as `Metric`) and `metrics` (the raw SQL metrics among them, as `MetricDefinition`); a get answers `model`, and `metric` too for raw SQL | every kind |
| `metrics` | `metrics` (or `metric`) only, exactly as COA v0.3.11 answered | raw SQL metrics only: another kind is `404`, and a delete leaves it |
| `models` | `models` (or `model`) only | every kind |

`model` is a deprecated alias of `models`. Any other value is `400`. Without a view, the
`metrics` member is the one a v0.3.11 client already reads, unchanged: `models` is added beside it. For example, a
namespace with the raw SQL metric `orders_total` and the fragment metric `paid_with` lists:

```json
{
  "metrics": [{"name": "orders_total", "description": "...", "expression": {"dialects": [...]}, "dataSourceId": "S1", "sourceTable": "orders"}],
  "models": [
    {"metricId": "...", "name": "orders_total", "kind": "raw", "revision": 1, "sql": {...}},
    {"metricId": "...", "name": "paid_with", "kind": "fragment", "revision": 1, "fragment": {...}}
  ]
}
```

A metric-store record with no SQL body appears only with
`?view=metrics`: it has no body a `Metric` can carry, so `models` leaves it out, and it is never in a default
`metrics` member either.

A delete of any kind keeps its checks: it is refused `409` (`in_use`) while another governed object references the
metric, and a metric outside your metric grant answers `404`, as a missing one.

**Paging.** Without a view, one `nextToken` pages over every kind: a page holds `maxResults` metrics in `models`, and
its `metrics` holds the raw SQL ones among them. A client that reads only `metrics` and follows `nextToken` still
receives every raw SQL metric, but a page can hold fewer than `maxResults` of them, or none. `?view=metrics` pages
raw SQL metrics alone, as v0.3.11 did. A `nextToken` works only under the view that issued it: sent with another
view, it is `400`. The one exception keeps a v0.3.11 client working across an upgrade: an offset token from
`?view=metrics` (or from v0.3.11 itself) sent without a view pages on as `?view=metrics`.

The Smithy model's paginator for ListMetrics names `models` as its items, so a client generated from the 0.4.0 model
pages over every kind. A client generated from v0.3.11 keeps its own paginator, which reads `metrics`.

### Error answers

Every error answer the metric service itself gives names its error shape in the `X-Amzn-ErrorType` header: `ValidationError`
(`400`), `AccessDeniedError` (`403`), `NotFoundError` (`404`), `ConflictError` (`409`), `InternalServerError`
(`500`) or `ServiceUnavailableError` (`503`). The reason, when there is one, stays in the body's `code` member. For
example, a delete of a metric another governed object references answers:

```http
HTTP/1.1 409 Conflict
X-Amzn-ErrorType: ConflictError
Access-Control-Expose-Headers: x-amzn-ErrorType

{"code": "in_use", "message": "Other objects depend on this one; remove those references first.", ...}
```

A client generated from the Smithy model reads the header before the body's `code`, so it raises `ConflictError` with
`code` `in_use`. Without the header it would raise an error named `in_use`. The header is exposed to browsers on
cross-origin answers. Errors API Gateway answers itself (an authorizer `401` or `403`, a throttled `429`, a `504`
timeout) carry API Gateway's own `x-amzn-ErrorType` values instead.

### Importing a governed model

An ImportMetrics body selects `documentFormat: "governed-documents"`, names the registered source the datasets read from (`dataSourceId`) and lists the
`documents`, each `{kind, key, document}`. The import is all or nothing: any refused document refuses the whole
import, with a typed code, and nothing is written. An existing record (by kind and key) is refused as a duplicate
unless `replace` is `true`, which replaces the existing records in the same write, for example to point a
namespace's catalog at another registered source. A body that carries an export's `loss` report with any loss is
refused. ImportMetrics with `dryRun: true` takes the same body and answers whether the import would be admitted, and why not,
without writing.

A metric that exists only in the governed model, written by this import, is answered through EvaluateMetrics and
Tier 1. It is not part of Tier 2's metric context or of metric search: only CreateMetric, UpdateMetric, the OSI
import and the metric-record import index a metric for search.

A metric or segment outside your metric grant answers as one that does not exist (`404` on a get or delete), with
the exceptions listed in [Deploying → Metric grants](deploying.md#metric-grants-allowedmetrics).

The list returns 50 metrics per page by default and at most 200. A `maxResults`
above 200 is reduced to 200 rather than rejected, for compatibility with
existing callers; page with `nextToken` for the rest, under the same `view` (see
[Views and kinds](#views-and-kinds)). A value below 1, or one that is not an
integer, returns `400`.

## Best Practices

- **Descriptive names**: use `snake_case` names that clearly state what's measured
- **Rich descriptions**: include units, time granularity, and business context — these help the AI match questions to metrics
- **Validate first**: always validate before creating to catch schema issues early
- **One metric per calculation**: avoid combining multiple business concepts in a single metric expression
