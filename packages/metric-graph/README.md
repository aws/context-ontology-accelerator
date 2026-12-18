# Parameterized SPARQL metric prototype

This standalone Python 3.12 package imports a versioned metric catalog, binds
number/enum/entity parameters, composes one or two positive graph fragments,
queries a local TriG dataset, and exports equivalent definitions. The example
returns distinct members of a synthetic female demographic with separate
soccer and jazz affinity witnesses. It does not infer parenthood or resolve
natural-language questions.

This package is a member of the repository's uv workspace, so its versions come
from the root `uv.lock`, the same ones the metric service's Lambda ships with.
From the repository root:

```sh
uv sync --all-packages --locked
uv run pytest packages/metric-graph/tests/unit -q
uv run pytest packages/metric-graph/tests/integ -q
pnpm nx run metric-graph:lint
```

The lint target applies the package's E/F/I/UP/B/SIM/D rules, C901 with maximum
complexity 10, and mypy in strict mode. These are package checks. They do not
establish a full repository build, service integration, deployment, or customer
accuracy.

## Representation

The complete document is validated against the packaged Apache Ossie schema
from commit `eabe562128c4fe2ca4ec30780fa743317ca8a81e` (schema version
`0.2.0.dev0`), with one change: its `version` const reads `0.2.0`. Its SHA256
is `3524706a740ee3f030eea27803ba7cbcd971d1b12c538fd66b55da0040e1f542`. The schema is pinned to an
immutable revision.

The envelope's `version` must be `0.2.0`: a catalog file that still says
`0.2.0.dev0` is refused (for example by `coa-metric-graph`), so change its
`version` line. The metric service imports any Ossie 0.2.x document.

The one model-level `custom_extensions` item has `vendor_name: COA` and
string-valued `data`, containing JSON with
`profile: coa.parameterized-metrics` and `profileVersion: "0.1.0"`.
Native Ossie metrics have no SPARQL dialect in this schema; graph semantics
live in the separately validated vendor payload. This establishes schema
conformance and COA extension transport, not native cross-tool SPARQL support.

The loader preserves admitted native fields: root version/name/description,
one dataset's name/source/description, and the one COA extension. It refuses
additional datasets, native fields/metrics/relationships, AI metadata, or
extensions. `datasets[].source` is descriptive member-view metadata and is
never executed. The example member query covers both catalog anchor
predicates, gender and affinity. Admission parses the entire descriptive
query as a SELECT DISTINCT, one named GRAPH, one variable member/predicate/object
triple and a FILTER IN of exactly the outgoing member anchor IRIs derived
from every admitted metric. Other structures and incoming member orientation
are refused. Equivalent variable names and whitespace are accepted; coherent
imported source text is retained verbatim on export. Catalog execution depends
on its admitted bodies and a separately trusted source policy.

## Binding and authority

Numbers are finite JSON numeric scalars, excluding booleans and numeric
strings. JSON request loading uses Decimal before any floating-point conversion.
Materialized library requests pass the same nonfinite admission boundary:
NaN and positive/negative infinity refuse `import` / `invalid_type` before
catalog loading, binding, or query execution. Finite Decimal values remain exact.
Enums are exact declared strings. Entities are resolved absolute IRIs, with
no label resolution, CURIE expansion, relative IRIs, blank nodes, or query
text. Binding metadata is fixed: number/xsd:decimal, enum/xsd:string, entity/IRI.
Defaults, bounds, and every preset are validated during import.

Presets and explicit values must normalize equally if they bind the same
parameter. Unequal values refuse `binding_conflict`. Defaults fill only
absent values; explicit null is refused. Decimal rendering is capped at 1024
characters, including sign and decimal suffix. The cap is checked from the
Decimal tuple before expansion and applies to bounds/defaults/presets/caller
values. Overflow refuses `resource_limit`, without rounding or truncation.
Library integers are checked by exact magnitude before conversion, and JSON/body
Decimal construction failures are typed refusals. No Python or Decimal global
conversion, precision, or exponent setting is changed.

Source metadata requests an ID and graph. It cannot grant
authority. The separate JSON policy is:

```json
{"sources":{"local-demo":{
  "dataset_path":"dataset.trig",
  "graph":"https://example.test/graph/primary",
  "max_rows":20,
  "timeout_seconds":10
}}}
```

`max_rows` must be an integer from 1 to 100000; any other value refuses both
reads with `configuration` / `invalid_type`. Dataset paths may be absolute or
relative to the policy file. They must be existing local `.trig` files. No URL
is fetched. Graphs must match exactly. There is no predicate allowlist: a body
may read any predicate of the source's graph, but every predicate is a fixed
absolute IRI (no variable or path predicate).

## Finite grammar and execution

```text
body       := (triple | comparison)+       ; 1 to 16 triples
triple     := subject absoluteIRI object "."
subject    := nonparameterVariable | absoluteIRI
object     := variable | absoluteIRI | doubleQuotedJSONString | number
comparison := FILTER "(" object comparator object ")"
comparator := "=" | "!=" | "<" | "<=" | ">" | ">="
variable   := "?" [A-Za-z_] [A-Za-z0-9_]*
```

FILTER is case-insensitive. A body holds 1 to 16 triples; more refuses
`unsupported_syntax`. Two composed bodies form one run of triples, which the
guard's RDFLib parse handles recursively, and 16 leaves room for a caller
several hundred frames deep. Numeric body constants use the same bounded exact
decimal renderer. String constants and enum values are written in the short
quoted form so the engine reads back exactly the given value: quote, LF and
CR are escaped, a tab becomes `\t` (the parser expands raw tabs), and each
backslash becomes two `\U0000005C` escapes, because SPARQL decodes `\u` and
`\U` escapes before parsing. All witness triples must connect to the member
through nonparameter variables, and a parameter is never a triple subject
(`unsupported_syntax`). Member/filter variables must be bound; every declared
parameter must be consumed.

Prefixes, semicolon/comma shorthand, comments, nested groups, paths, OPTIONAL,
negation, UNION, subqueries, BIND, body VALUES/GRAPH, federation, functions,
arithmetic, writes and administration are refused. The authored example
expands the design's illustrative prefix/semicolon shorthand into this grammar.
Parsed variable nodes are renamed for each occurrence. Literal and IRI text
is never searched or replaced. Only the canonical member variable is shared.

The compiler emits typed VALUES inside one trusted GRAPH group so FILTER
bindings are in scope. A comparison between a data variable and a number
parameter or numeric constant is emitted as `isNumeric(?v) && ?v OP ?p`, so a
literal whose datatype is not numeric (an unknown datatype, a string or a
plain literal) does not qualify. SPARQL 1.1 makes such a comparison a type
error, but RDFLib orders literals of different datatypes by datatype IRI; real
Neptune already excludes them. RDFLib reports an ill-formed numeric literal
such as `"abc"^^xsd:integer` as numeric, so the local adapter parses without
RDFLib's lexical normalization and retypes any numeric literal whose lexical
form is outside its XSD 1.1 lexical space (ASCII patterns for decimal, integer
and floating types) or the value range of a derived integer type, to a private
non-numeric datatype; `isNumeric` is then false, as SPARQL 1.1 section
17.4.2.4 requires. Real Neptune still reports `isNumeric` true for such a
literal but drops it from the comparison, so cohorts agree.

A separate RDFLib-algebra guard inspects the complete SELECT, graph, fixed
predicates, projection, aggregate and limit. It admits a comparison against a
literal of any XSD numeric datatype, or a parameter bound to one, only in the
`isNumeric` form above. It also requires the exact compiled operator chain for
each read, a pattern built only from joins of graph triples and parameter
VALUES (never VALUES or BIND for `?member`), and `?member` bound by a trusted
graph triple with every triple connected to it, so subselects, member bindings
and HAVING are refused. It also holds the query to the authoring profile:
`?member` is a triple subject and never an object, each parameter VALUES has
exactly one row, and no parameter is a triple subject. Import refuses a body
that uses a parameter as a subject, or holds more than 16 triples, so these
shapes are refused at import rather than at the guard. Member
queries use DISTINCT, deterministic ordering
with non-IRI identities first (`ORDER BY ASC(isIRI(?member)) ?member`) and
`bound + 1`: when more members match than the read's bound, the read is
refused `row_limit` (never answered with a first page), and a result past the
engine's own row cap refuses `resource_limit`. Count is `COUNT(DISTINCT ?member)` over
the full matching graph and limits aggregate output to one row. The same
query also projects `SUM(IF(isIRI(?member), 0, 1)) AS ?invalid`. The guard
admits `isIRI(?member)` only in that aggregate and that member ordering. A count helper subquery's projected variables
(other than `?member`) must not name a value the outer query binds with AS; such a query is refused as outside the
profile.

An engine read of AND-ed, included segments (`METRIC_GRAPH_SIMPLE_READS`, on by default) takes the simple form
instead: the segments inline on `?member` (most constants first), the class and a measure's own value triple last,
and only the answer cells (`?count`; `?min` or `?max` with `?bad`; `?sum`, `?n`, `?members` and `?bad`), with no
`?invalid` cell, no `FILTER EXISTS`, no subquery (but the `SELECT DISTINCT ?member ?v` that adds a SUM or AVG value once
per member), no ordering and no Neptune hint but the query timeout. `?bad` counts values outside the declared datatype
and lexical form (`invalid_measure_value`); a SUM or AVG with `?n` different from `?members` has a member with two
values (`fan_out_detected`). A members read is `SELECT DISTINCT ?member ... LIMIT bound + 1` in no guaranteed order.

With the simple form off, an engine read of AND-ed, included segments takes the flat form (`METRIC_GRAPH_FLAT_READS`,
on by default): one group with no subquery and no `FILTER EXISTS`, sent with Neptune's `useDFE` hint. Any engine read
is sent with the query timeout, and with `joinOrder "Ordered"` only when its anchor starts at a constant (a flat read
always keeps its written order).

A grouped engine measure read sends each segment that is not a count threshold as a member set: the count threshold
"at least one match" over the segment's body, one helper per segment joined once on `?member`, instead of a
`FILTER EXISTS` evaluated per fact row. The members are the same. A members read keeps `FILTER EXISTS` for its
grouped segments: it has no fact rows.

Turning `METRIC_GRAPH_SIMPLE_READS` off changes only the query form: path reads, dataset scope and the guard are
the same in every mode.

Known and accepted gaps of the simple form (the setting off restores the flat and `FILTER EXISTS` texts, which close
them):

- A count, sum or measure does not check that every qualifying member is an IRI (a blank-node member is counted); a
  members read refuses one it returns.
- The source's significant-digits bound on values is not checked.
- A MIN or MAX over a member with two values is not refused (its rows are not de-duplicated).
- A members read past its bound is refused `row_limit`; which members it saw (no ordering) is not reported.

Local RDFLib loading assigns xsd:string to plain, untagged source literals
according to RDF 1.1. Queries run with Decimal's invalid-operation trap off, so a
`"NaN"^^xsd:double` value compares false, as SPARQL 1.1 requires, instead of failing
both reads. Basic quoted body constants also emit xsd:string.
Language-tagged literals retain their language. This adapter behavior is
covered by local integration tests.

Execution uses a task-owned multiprocessing child and an actual deadline.
Timeout terminates and joins that child and returns an execution-stage
`timeout`. Cleanup waits at most 0.1 seconds after termination, escalates to kill
if needed, and waits at most another 0.5 seconds to reap the owned process. A
failure to reap remains an unexpected failure rather than a successful timeout.
The trusted operation hook uses Linux `fork`, including for
deterministic observation/delay tests. Platforms without `fork` are outside
this prototype. Input YAML/JSON is bounded to 128 KiB and child result
serialization to 4 MiB.

Inside that child, the selected source is first read once into a task-owned,
read-only snapshot; the check below and the operation both use that snapshot,
so replacing the source file during a request cannot split the reads. Before
the operation runs, the snapshot is parsed and refused with `configuration` /
`invalid_dataset` if any subject, predicate, object or graph-name IRI, in any
graph, is not a valid Unicode string
(for example an unpaired surrogate decoded from an escape such as `\uD800`).
Literal datatype IRIs are not checked. Both reads refuse identically and the
operation is not invoked. The check tests Unicode validity only, not the
stricter input IRI rules. `compile` never reads the dataset.

The check runs under the same deadline, which has three consequences. First,
with the real operation the dataset is parsed twice, so `timeout_seconds` must
cover both parses. Second, a deadline close to the check's own parse time can
time out one read and refuse the other with `invalid_dataset`. Third, an
injected operation also needs a parseable dataset: a parse failure surfaces as
the same untyped operation failure, before the operation runs.

The Python hooks are exported from `coa_metric_graph`:

```python
execute(metrics_path, sources_path, request, *, operation=None)
real_query_operation(dataset_path, query)
```

`execute` returns JSON-compatible structured payloads. The optional trusted
callable returns immutable `QueryRows(columns=..., rows=...)` containing
`QueryCell(kind="iri" | "literal" | "blank", value=...)`. It is not provided
by YAML catalogs. Import/binding/composition/guard refusals invoke it
zero times. RDF IRI member identity is required: if any qualifying member is
not an IRI, the members and count reads both refuse `execution` /
`invalid_member`. A result cell that cannot be serialized as UTF-8 is refused
with `invalid_member` instead of failing untyped, in either read. It protects
member identity only in the members read: the count read cannot see a member's
identity, so an operation that returns such a member can make the two reads
disagree. Any RDF IRI term is a member in both reads, even one that the
stricter input IRI check would refuse (for example `urn:bad%zz`); that check
applies to entity parameters, definitions and the source policy, so such a
member cannot be passed back as an entity parameter.

Neptune, existing service import/export, SQL execution, multi-source joins,
natural-language matching and production Tier 1 are outside this package's
observed local evidence. See [EXTENSIBILITY.md](EXTENSIBILITY.md).

## Measure reads: declared, not detected

Measure reads (SUM, AVG, MIN, MAX and fact counts) rely on preconditions that
the trusted source policy declares and the engine never checks:

- **One identifier per fact.** Each real fact has exactly one IRI, and the
  fact predicate (for example `placed`) is declared `inverseFunctional`, so a
  fact belongs to one member. Without that declaration a measure read refuses
  `fan_out_refused` at composition, with 0 answer executions.
- **The one-IRI-per-fact record.** A source may declare `fact_identity`, the
  fact predicates whose objects are each one real fact with exactly one IRI.
  When it does, a measure read over a fact predicate it does not list refuses
  `missing_declaration` at composition, with 0 answer executions. A source
  that declares no record reads as before, until every client sends one.
- **Not detected.** Two IRIs for one real fact are counted as two facts. An
  ownership violation that adds no solution row (a second owner outside the
  segment, for example) changes no answer and is not reported.

A measure's `fact` is one predicate (`?member <placed> ?f`) or a path of 1 to 8
hops `[{"predicate": P, "inverse": false}, ...]` from the member to the fact.
For example, units over order lines go `?member <placed> ?f1` and then, as an
inverse hop, `?f <line> ?f1`. A forward hop must be declared
`inverseFunctional` and an inverse hop `functional`, so each fact still
belongs to one member, or the read refuses `fan_out_refused`. With
`fact_identity` declared, every hop's predicate must be listed in it, or the
read refuses as pending decision QD-1 (the source records no one IRI per fact).
A malformed path refuses `bad_definition` at the hop's pointer
(`/measures/<name>/fact/<i>`). A measure's optional `dataset` names its fact
dataset. A fact-side dimension or filter of another dataset is not on its path:
grouping by it refuses `unreachable_dimension`, and filtering by it refuses
`undeclared_filter`. A field's dataset is its declared `dataset`, else the
prefix of a dotted name (`orders.amount`); a field with neither is read by
every measure.

A fact-side dimension may declare `path`, 0 to 8 hops from the fact to the
node that holds its predicate (`{"predicate": maker, "subject": "fact",
"path": [{"predicate": product}], "dataset": "orders"}`). Unlike `through`,
which is checked but not rendered, `path` is rendered. Each hop must reach one
node: a forward hop declared `functional`, an inverse hop `inverseFunctional`,
or the read refuses `fan_out_refused`. A hop predicate that isn't a declared
relationship makes the dimension unreachable. A member count refuses a path
dimension `unsupported_feature`.

Joins and entities are declared too. A measure catalog's `relationships` may
list dataset joins `{predicate, from, to}` (many-to-one) as well as plain
predicates; with two declared paths from a metric's dataset to the entity,
every read of it refuses `ambiguous_join_path`. A segment may declare
its `entity`; a segment of another entity than the read's refuses
`incompatible_member`. A refused definition names the rule and the
element: `segment.body.*` rules at `/metrics/<i>/body`, `parameter.*` at the
parameter, `segment.preset`, `segment.source`, `catalog.unique-names` and
`catalog.member-class`.

Two execution-layer rules sit behind the metric guard. A separate firewall
(`query_firewall.py`) refuses any final measure query that is not read-only or
that leaves the source's graph or uses a predicate that is not a constant IRI
(a variable or path predicate), before submission.
A members read `{segments, read: "members", maxMembers}` is admitted at the
measure front door, with `maxMembers` from 1 to the source's `max_rows`,
and compiled by the unchanged members/count compiler; its members
are returned as `{kind: "RDF_IRI", value}`.
