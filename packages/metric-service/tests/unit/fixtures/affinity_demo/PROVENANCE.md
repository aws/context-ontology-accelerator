# affinity_demo fixture: provenance

This is a byte copy of the graph prototype's affinity demo (`demo/affinity/`), taken 2026-10-20 for the declared-comparison boundary tests and the second demo namespace. The tests then run without reading the prototype's checkout.

| File | Source | sha256 at the source |
|---|---|---|
| graph.trig | demo/affinity/prototype/graph.trig | e72da53877f237d2… |
| measures.json | demo/affinity/prototype/measures.json | a123fba0cd67ee0c… |
| segments.yaml | demo/affinity/prototype/segments.yaml | 875e31d1c1cd4e88… |
| sources.json | demo/affinity/prototype/sources.json | 352b8e289365f898… |
| EXPECTED.json | demo/affinity/EXPECTED.json | a59655e88241c65c… |
| demo_catalog.json | demo/affinity/demo_catalog.json (governed-model documents, legacy.import_namespace form) | 2f8825348efbc7db… |

The generator's input, `data.json` (40 households, scores as decimal strings), is not copied here: the tests read
`packages/metric-graph/tests/fixtures/affinity/data.json`.

**One change:** in `sources.json`, `dataset_path` is the relative `graph.trig`, not the original absolute path into the prototype's checkout. `SHA256SUMS` lists the copies as they are here.

**Second change:** `demo_catalog.json` declares each segment's comparison and absence semantics on its four segments: `absence: no_row_or_edge`, and `minScore` declares `operator: ">"` (the template's strict comparison). The service paths now require these declarations; The prototype's own demo folder should declare them too.

**Third change:** `demo_catalog.json` declares `households.dma` `filterable: true`, so a filter on the
household's own dimension passes the filter check order's field check (an undeclared or non-filterable field is `undeclared_filter`).

**Fourth change (allowed entity values):** `demo_catalog.json` declares `allowedValues` on each
segment's entity parameter (app, brand, genre, network): the member IRIs `https://example.test/affinity/id/<kind>/<t>`
for every target `<t>` that `data.json` scores for that kind, sorted. Discovery then lists them, so a caller can build
every call from ListSegments alone. The prototype's own demo folder should declare them too.

**Fifth change:** `measures.json` declares `memberClass: https://example.test/affinity/schema/Household`,
the entity's class, so the graph runtime's member universe is the declared class (every household here is typed with
it, so no answer changes). Once graph fails closed without it, a read without memberClass refuses.

**Refresh (2026-10-21):** `sources.json` and `segments.yaml` are now byte
copies of `packages/metric-graph/demo/affinity/prototype/` (sha256 `51bdac4e8d9ef76d…` and `c953501c4ad2618d…`).
Neptune's files now allow `rdf:type` (the measure route types the member with the declared `memberClass`) and record
`significant_digits: 15`; the merged execution firewall refuses an rdf:type pattern otherwise
(`predicate_scope`). Their `dataset_path` is already the relative `graph.trig`, so the first change above is no longer
a local change. `graph.trig` and `measures.json` (its memberClass, the fifth change, is now neptune's own)
equal the prototype's. `demo_catalog.json` and `EXPECTED.json` keep the local copies (the second to fourth changes); neptune's
catalog additionally declares `appAffinityAtLeast`, which these tests do not use. `SHA256SUMS` lists the files as they are here.
