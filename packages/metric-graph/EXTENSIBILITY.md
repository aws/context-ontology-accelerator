# Versioned extension and migration

Profile `coa.parameterized-metrics` / `"0.1.0"` accepts SPARQL only and the
exact pinned Ossie envelope version. There is no best-effort version match.
Unknown fields, versions, backend names, parameter types, bindings and
request constructs are refused, including definitions that are not selected.
Duplicate YAML/JSON keys, tags, anchors, aliases and nonfinite values are
refused before execution. Export retains every admitted field and complete
governed payload; unsupported data is never dropped to manufacture a round trip.

The common parameter concepts remain number/enum/entity, exact typed values,
defaults, inclusive bounds, enums and preset conflict checks. RDF binding is
an explicit backend encoding, not a new common parameter type.

A future SQL-capable profile requires its own reviewed version and explicit
body/binding mappings. The existing legacy COA SQL 1.0 importer remains a
separate unchanged route. A legacy file is not wrapped as SPARQL or relabeled
with a SQL dialect. This package has no legacy importer dependency.

Migration must be an explicit operation: admit the old definition under its
old schema, reject meaning the new version cannot represent, build a complete
new document, validate both the native envelope and vendor payload, and compare
normalized definitions and observed answers on fixed data. Unsupported fields
must cause refusal, not silent defaulting. Automatic migration is not implemented.

Additional fragments may be authored within the current finite grammar and
configured predicate policy without a version change. Every added fragment
must preserve shared-member semantics, parameter consumption, rooted witness
connectivity and disjoint local variables. Its descriptive member dataset
must cover all declared outgoing member anchor predicates. Admission derives
the exact anchor set across all metric ASTs, including gender and affinity in
the example, and checks the complete bounded SELECT DISTINCT / GRAPH / triple /
FILTER-IN metadata template without execution. Coherent imported metadata is
preserved verbatim. Incoming member orientation and metadata outside this
template are refused; imported metadata is never silently rewritten.

Negative/optional fragments, dimensions, time windows, named measures,
aggregations beyond distinct member count, ratios, label resolution,
multi-source execution and arbitrary SPARQL need separate grammar/semantic
contracts, regression inputs and review. They are refused today.

A remote RDF operation could later be provided behind separately trusted
configuration and the query-operation boundary. It would need its own
authentication, graph/predicate admission, execution limits, result typing,
engine compatibility and precision evidence. A local RDFLib pass supplies none
of those deployment or remote-engine guarantees.
