# The previous release's readers

Byte copies of four modules of release v0.3.6 (tag `v0.3.6`, commit 81bc32a8), kept as `.py.txt` so that neither
ruff nor pytest treats them as this tree's code. `previous_release.py` loads them under private module names, so
tests can run what that release does with a file or a plan this release writes.

| File | Copied from | git blob | sha256 |
|---|---|---|---|
| `osi_parser.py.txt` | `packages/metric-service/src/coa_metrics/osi_parser.py` | `785400826dda549fef3a5fd7406043fdea490f68` | `2baba0f054df442ea30f20a97248030ab85b1f75e3f68747d8577bd5f6810255` |
| `import_plan_payload.py.txt` | `packages/metric-service/src/coa_metrics/api/import_plan_payload.py` | `076cdf91a8a8ff7212e6a1f83fe5d6ef36127ad4` | `6ec6c8ef83c045f9a7f0f3ba9ac32394b1535dbfe139dbbdc925ba93d9765822` |
| `import_job_store.py.txt` | `packages/metric-service/src/coa_metrics/api/import_job_store.py` | `3613c37210b4892e01c459eec329d4307633a6c2` | `0a341af15b750ff4eb50dd0da7ada37f60c9add8aba4b6c72cebc6e49a1bd5ea` |
| `get_import_job.py.txt` | `packages/metric-service/src/coa_metrics/api/get_import_job.py` | `39b249a65b574b1064ab13eaf5571b0ce1e6b193` | `88d66ac29cf500a936c262e02431f2c34b56f310ecbb7322ce994e772ea887a5` |

`main` at 905f592a has the same blobs for the first three, so those tests cover it too; its `get_import_job.py` is
blob `d0724abd49366994103601332d15fb50771c7061`.

How v0.3.6 uses them:
- ImportOsi parses the whole document first and answers 400 with every parse error when there is any
  (`api/import_osi.py:265-268`). Nothing is read or written before that, on the synchronous and the async path.
- The async worker reads each offset's plan through `parse_plan_payload` (`api/import_worker.py:408-438`). A plan it
  cannot read raises, and the message is retried and then dead-lettered; that offset is not applied.
- GetImportJob answers the named job fields only (`api/get_import_job.py:39-51`), and the worker reads job items by
  key, so a job item carrying `metricGrant` and `jobSchema` reads as before and answers neither.
