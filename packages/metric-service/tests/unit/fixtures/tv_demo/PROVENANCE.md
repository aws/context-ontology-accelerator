# tv_demo fixture: provenance

This is a byte copy of the graph prototype's demo inputs (`demo/`, status `demo_ready`, prototype head `72d81a7e`), taken 2026-10-19 for E3 tests of the EvaluateMetrics demo-only graph seam. The test then runs without reading the prototype's checkout.

| File | Source | sha256 at the source |
|---|---|---|
| graph.trig | demo/prototype/graph.trig | ecdf0433665ce96e… |
| measures.json | demo/prototype/measures.json | 7a8dbe215047d051… |
| segments.yaml | demo/prototype/segments.yaml | edb1194d1a0a68ea… |
| sources.json | demo/prototype/sources.json | bc3b08dc4103c39b… |
| EXPECTED.json | demo/EXPECTED.json | c78ba0f20f5b5186… |
| demo_catalog.json | demo/demo_catalog.json (governed-model documents, legacy.import_namespace form) | 09e41c24a0e826a8… |

**One change:** in `sources.json`, `dataset_path` is the relative `graph.trig`, not the original absolute path into the prototype's checkout. The prototype resolves it against this file's directory. `SHA256SUMS` lists the copies as they are here.

**Second change:** `demo_catalog.json` declares its segment's comparison and absence semantics: `absence: no_row_or_edge`, and `minMinutes` (compared with `>=` in the body) declares `operator: ">="` with `operatorOverride: true`. The service paths now require these declarations; The prototype's own demo folder should declare them too.

**Third change (allowed entity values):** `demo_catalog.json` declares `allowedValues` on watched_genre's entity
parameter `genre`: the genre IRIs the graph holds (cooking, drama, sports), sorted, so ListSegments lets a caller
build every call, and its preset's, from discovery alone. The prototype's own demo folder should declare the same.

**Fourth change:** `measures.json` declares `memberClass: https://example.test/tv/schema/Household`, the
entity's class, so the member universe is the declared class (no answer changes); a read without it now refuses.

**Fifth change (2026-10-21):** `sources.json` (`allowed_predicates`) and
the source policy in `segments.yaml` (`allowedPredicates`) also allow `http://www.w3.org/1999/02/22-rdf-syntax-ns#type`.
It is the companion of the fourth change: with `memberClass` declared, the measure route types the member with it, and the
merged execution firewall refuses that pattern as `predicate_scope` unless the source allows rdf:type
(neptune's affinity demo allows it for the same reason; neptune's TV demo declares no memberClass). No answer changes:
every household in `graph.trig` is typed. `SHA256SUMS` lists the files as they are here.

**Sixth change (2026-10-22):** `measures.json` declares on `total_minutes` and
`avg_minutes` the `allowedDimensions` their governed metrics declare in `demo_catalog.json` (`households.dma`,
`events.started_at`). The graph route now answers a governed metric from a bundled measure only when every
answer-affecting field the metric declares equals the measure's; without this the bundled measures allowed every
catalog dimension (also `viewers.age_band`) while the governed metrics allow two. No EXPECTED.json answer changes
(its calls group by DMA or read a time window). `SHA256SUMS` lists the files as they are here.
