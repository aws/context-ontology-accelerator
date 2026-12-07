# Compatibility fixtures: provenance

Every file COA accepts today, frozen, and what the previous releases' own imports make of their exports.

## inputs/
| File | Format | Where it comes from |
|---|---|---|
| `osi-1.0-fragments.yaml` | OSI 1.0 with the fragment extension | ExportOsi's output of two metrics: the fragment metric `paid_with` of `test_osi_fragment_roundtrip`, and a plain SQL metric. Generated once at cd7134a2 |
| `coa-native-1-t1a-seed.json` | COA-native v1 | today's export-coa-native output of the graph demo plus the T1A seed (`tests/unit/fixtures/t1a-catalog-and-calls.json`). Generated once at cd7134a2 |
| `ossie-0.2-upstream-thoughtspot-minimal.yaml` | Ossie 0.2, upstream converter output | `apache/ossie-converters` `thoughtspot/tests/fixtures/minimal/expected.ossie.yaml` |
| `ossie-0.2-upstream-thoughtspot-tpcds.yaml` | Ossie 0.2, upstream converter output | `apache/ossie-converters` `thoughtspot/tests/fixtures/tpcds/expected.ossie.yaml` |
| `ossie-0.2-upstream-cube-fixtureA.yaml` | Ossie 0.2, upstream converter output (F1 §5.7) | `apache/ossie-converters` `cube/tests/fixtures/fixtureA_ossie.yaml`, byte copy |
| `ossie-0.2-upstream-dbt-derived-metric-nested.yaml` | Ossie 0.2, upstream converter output (F1 §5.7) | `apache/ossie-converters` `dbt/tests/__snapshots__/test_msi_to_ossie.ambr`, the syrupy snapshot `TestMetricConversion.test_derived_metric_nested` (file lines 20-67): the text between its `'''` delimiters, with the snapshot's 2-space indent removed. Read as data, nothing run |
| `ossie-0.2-upstream-holistics-ecommerce.yaml` | Ossie 0.2, upstream converter output | `apache/ossie-converters` `holistics/tests/fixtures/ecommerce/expected.ossie.yaml` |
| `osi-1.0-v0.3.6-export.yaml` | OSI 1.0, the previous release's export (B2) | release v0.3.6's own ExportOsi code (`_build_osi_document` + `serialize_osi_yaml` at tag `v0.3.6`, 81bc32a8), run offline over two SQL metrics: `monthly_revenue` with two dialects and every optional field, and a minimal `order_count`. v0.3.6 exports OSI 1.0 only |
| `osi-1.0-384982ba-fragments-export.yaml` | OSI 1.0 with the fragment extension, the previous release's export (B2) | the frozen fragments branch's own ExportOsi code at 384982ba, run offline over the same two metrics and the fragment metric `paid_with` of `test_osi_fragment_roundtrip`. It writes an absent default as `default: null`. 384982ba exports OSI 1.0 only |

## The upstream files
- Repository: `https://github.com/apache/ossie-converters`, commit `62a3066b6cff8b3f94b2cf7e65bfb9a6127c4bfc` (2026-10-23). Its `ossie` submodule is `f098821eb16c05c49ca5631178e454f4367da452`, our Ossie pin.
- License: Apache License 2.0. Each file keeps its ASF license header.
- They were copied, byte for byte and unmodified, from a read-only research clone of the converters' repository. Nothing was run from that clone. Each file is the converter's own committed expected output.
- sha256 of each:
  - `cube/tests/fixtures/fixtureA_ossie.yaml`: `dbceae25217e70f9fd35f5569a9ada5fe3479a2ec1a5668e1853aa51e160b764`
  - `dbt/tests/__snapshots__/test_msi_to_ossie.ambr` (the whole snapshot file): `8584fb447c918e391f4d079759515fe3b718913a8d977b2b709b4d951cfaf526`; the extracted document: `6196bde48048e959c18f421862bf52abc79376b0e18fafa706a3d8d4db43f7af`
  - `thoughtspot/tests/fixtures/minimal/expected.ossie.yaml`: `8a9820b10e3ca98ca4c00f1c9ed1bd4e25fa815c85d4a5393970b4ad1c65cb8b`
  - `thoughtspot/tests/fixtures/tpcds/expected.ossie.yaml`: `696d264092574179d40e80e1a5b645bf2cc1733c76b15690b44f11776fc1749d`
  - `holistics/tests/fixtures/ecommerce/expected.ossie.yaml`: `e0be104f867d665b00f48dfe452bb750f97cd93a180c4efea68750b2e272d7f0`

## previous_release_imports/
- `<input>.json` is what that release's own import makes of its own export: its `parse_osi_yaml` and `_osi_metric_to_definition`, run offline in a checkout of that release, with each stored definition as plain JSON by name and the fields an import sets (authorship, dates) left out.
- `test_previous_release_exports.py` imports each file into this release through ImportOsi and compares. The only difference allowed is a field this release added, holding its empty value (`fragment: null` on v0.3.6's SQL metrics).
- Neither previous release has another export route (ExportOsi is v0.3.6's and 384982ba's only one), so Ossie 0.2, COA-native and the metric-record file have no previous-release file.
