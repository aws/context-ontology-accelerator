# ossie-0.2.pinned.json: provenance

- Upstream: the Apache Ossie (incubating) repository, `https://github.com/apache/ossie`, file
  `core-spec/ossie-schema.json`, schema version `0.2.0.dev0`.
- Commit: `eabe562128c4fe2ca4ec30780fa743317ca8a81e` (2026-10-14). The file is byte-identical at
  `f098821eb16c05c49ca5631178e454f4367da452`, the Ossie submodule of the converters' commit the compat test fixtures
  come from (`tests/unit/fixtures/compat/PROVENANCE.md`).
- Copied byte for byte (upstream sha256 `e1a1d9ad1cf2b33bc6b05a0d0d3a91b213e7ca034828a0bb76766bdb2e0b5ce1`) with one
  change: the `version` const reads `0.2.0` instead of `0.2.0.dev0`, the version COA writes. The packaged file's sha256
  is `3524706a740ee3f030eea27803ba7cbcd971d1b12c538fd66b55da0040e1f542`, the hash `ossie.py` checks before it reads the file
  (`SCHEMA_SHA256`). `packages/metric-graph/src/coa_metric_graph/
  schemas/ossie-schema.pinned.json` is the same file.
- License: Apache License 2.0. Upstream's NOTICE reads:

  > Apache Ossie (incubating)
  > Copyright 2026 The Apache Software Foundation
  >
  > This product includes software developed at
  > The Apache Software Foundation (http://www.apache.org/).
