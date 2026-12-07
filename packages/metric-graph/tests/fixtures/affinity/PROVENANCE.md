# Affinity fixture dataset

Synthetic test data: 40 households with a DMA and app, brand, genre and network affinity scores in [0, 1]. All names
are illustrative. `build.py` regenerates `data.json`, `graph.nt`, `prototype/`, `demo_catalog.json` and
`EXPECTED.json` byte for byte (seed 20261020; `tests/unit/test_affinity_demo_rebuild.py` checks it).
`deployed_flow_expected.py` computes `DEPLOYED_FLOW_EXPECTED.json` from `data.json`
(`tests/unit/test_deployed_route.py` checks it).

These files were `packages/metric-graph/demo/affinity/`. The demo app around them (`run_demo.py`, `DEMO.md`,
`check_catalog.py`, `neptune_load.py`, the `neptune/` load files and the graph load runner) is not part of this
repository.
