# coa-workflow-agents

A self-hosted MCP server whose agents drive a deployed COA through its REST API, with the caller's
own token. It exposes one tool, `run_workflow`; today the supervisor answers status questions about
a namespace, onboards data sources through its OnboardingAgent, runs ontology induction through its InductionAgent, reviews and accepts the proposal through its AcceptanceAgent, manages ontologies through its OntologyAgent, manages raw-SQL metrics through its MetricsAgent, manages data rules through its RulesAgent, and administers namespaces and access through its AdminAgent. Running and calling it: the [Workflow Agents guide](../../external-docs/content/workflow-agents/guide.md), a [tutorial](../../external-docs/content/workflow-agents/tutorial.md), the [cookbook](../../external-docs/content/workflow-agents/cookbook.md), the [tool reference](../../external-docs/content/workflow-agents/reference.md) (both generated in part by `external-docs/scripts/workflow_agents_reference.py`; regenerate them after changing a tool or a COA route), the [runbook](../../external-docs/content/workflow-agents/runbook.md) and `coa-ai/skills/workflow-agents/SKILL.md`.

## Layout

| Module | What it does |
|---|---|
| `server.py`, `__main__.py` | The MCP server (`python -m coa_workflow_agents`): verifies each call's token, builds a supervisor per call, runs it on a worker thread with a deadline and progress. |
| `agents/` | The supervisor (`supervisor.py`), the sub-agents it calls as tools (`sub_agents.py`: the Onboarding, Induction, Acceptance, Ontology, Metrics, Rules and Admin agents) and the Bedrock model settings (`model.py`). |
| `intervention.py` | The gate that denies a mutating tool unless `confirm_mutations` names it. |
| `still_running.py` | Turns a poll cut short by the run deadline into a `still_running` tool result. |
| `config.py` | Settings from the environment (see the SKILL's Configuration table). |
| `log_policy.py`, `observability.py` | The fail-closed log policy and the run's log events. |
| `tools/status.py` | The supervisor's read-only `get_namespace_status`. |
| `tools/onboarding.py` | The OnboardingAgent's tools: `create_source` and `create_document_source` (database and documents sources), the reads (`get_source_status`, `list_sources`, `get_scan_job_status`, `list_source_scan_jobs`) and the writes (`approve_source`, `reject_source`, `rescan_source`, `stop_source_ingestion`, `delete_source`, `update_source_metadata`, `keep_rescan_removal`, `set_rescan_schedule`, `set_event_rescan`). Each write that starts asynchronous work waits for its end state. |
| `tools/table_review.py` | The review tools the OnboardingAgent adds for a database source: `list_source_tables`, `get_source_table`, `review_table`, `review_column`, `update_table_keys`, `update_table_metadata`, `update_column_metadata`, and the file pair `dump_source_review`/`apply_source_review`, `dump_table_review`/`apply_table_review`. |
| `tools/source_review.py` | The review file's pure logic: build the document from COA's tables, parse and validate an edited one, plan the writes. No I/O. |
| `tools/acceptance.py` | The AcceptanceAgent's tools: `get_proposal` (with the ontology Turtle, mapping, constraints and grounding candidates on request), `list_proposals`, `validate_proposal`, `accept_proposal` (waits for the acceptance and the version's deployment), `reject_proposals`, `cancel_proposal`, `update_proposal`, `infer_constraints`, `compile_constraints`, `preview_datatype_repair`, `repair_proposal_datatypes`. |
| `tools/ontology.py` | The OntologyAgent's tools: `list_ontologies`, `get_ontology`, `download_ontology`, `list_foundational_ontologies`, `get_ingest_status`, the graph reads (`graph_search`, `get_graph_class`, `get_graph_object_property`, `get_graph_datatype_property`, `get_ontology_overview`, `describe_schema`), and the writes `upload_ontology`, `fetch_ontology`, `load_foundational_ontology` and `delete_ontology` (preview, then apply with a confirmation code). |
| `tools/metrics.py` | The MetricsAgent's tools: `list_metrics`, `get_metric`, `list_segments`, `get_segment`, `validate_metric`, `get_import_job`, `export_metrics_osi`, `export_metrics`, and the writes `create_metric`, `update_metric` (changes only the fields given), `delete_metric`, `delete_segment` (refused while referenced), `delete_metrics` (preview, then apply with a confirmation code), `import_metrics_osi` (waits for the job) and `import_metrics` (the other file formats). |
| `tools/rules.py` | The RulesAgent's tools: the reads `list_rules`, `get_rule`, `get_rule_turtle` and the three job reads, and the gated tools `draft_rule` (a billable model call that stores nothing), `create_rule`, `update_rule`, `approve_rule` and `disable_rule` (status only), `delete_rule`, `publish_rules` (preview, then apply with a confirmation code), `infer_rules`, `import_rules` and `dry_run_rules` (each waits for its job). |
| `tools/admin.py` | The AdminAgent's namespace, health and role tools: `get_namespace`, `list_namespaces`, `get_system_health`, `list_roles`, `get_role`, and the writes `create_namespace`, `update_namespace`, `archive_namespace`, `reactivate_namespace` and `delete_namespace` (preview, then apply with a confirmation code). |
| `tools/grants.py` | The AdminAgent's grant tools: `list_grants`, `list_my_grants`, `list_platform_grants`, and the writes `grant_role`, `revoke_grant`, `change_grant` (revoke and re-create), `grant_platform_role` and `revoke_platform_grant`, each previewed first. |
| `tools/induction.py` | The InductionAgent's tools: `start_induction` (mutating; waits for the job), `get_induction_job`, `list_induction_jobs`, `list_induced_datasources`. |
| `auth/caller.py` | The verified caller, and `CallerTokenProvider`, which forwards their ID token. It refuses the token within 60 s of expiry, since a forwarded token cannot be refreshed. |
| `clients/coa_api_client.py` | `CoaApiClient`: one method per REST operation the agents call, plus presigned S3 upload and download. Raises `CoaApiError` on an HTTP error; transport errors propagate as `requests` exceptions. |
| `clients/routes.py` | The COA routes each `CoaApiClient` method sends, read from the client's source. The server does not import it; the route-list unit test and the docs generator do. |
| `tools/polling.py` | `poll_to_terminal`: polls an async COA job to one outcome, retrying transient poll failures with backoff. |
| `run_context.py` | The per-run deadline and progress sink that `poll_to_terminal` reads. |
| `tools/_shared.py` | Response-shape and paging helpers, a sandbox for model-supplied file paths, and presigned-URL redaction. |

## Rules worth knowing

- **The caller's token, always.** The client holds no credentials; every call carries the token its
  `token_provider` returns, so COA applies the caller's own grants.
- **Retries.** A POST that carries a `clientToken` is retried: a timeout, a connection error or a
  503 is retried with the same token, which COA de-duplicates, and a 409 saying the token's first
  request is still running is waited out. A GET that gets 500, 502, 503 or 504 is re-sent (3 attempts,
  honoring `Retry-After`, waits capped at 30 s). Writes are never re-sent this way. Every other call is sent once.
- **New log events.** Every event the package logs must be declared in `log_policy.EVENT_FIELDS`,
  with its fields; a unit test fails otherwise. Never log caller data.
- **New endpoints.** A new request path's literal words must be added to `_ROUTE_WORDS` (logged routes
  keep only those words), and the route must be added to `tests/routes.py`. Unit tests fail until both are done.
- **Handler field names.** Several handlers read snake_case names that differ from the Smithy model.
  The method docstrings name each one; keep them when you change a body.

## Tests

```bash
uv run pytest coa-ai/workflow-agents/tests/unit -m unit -q
# Against a deployed environment, with AWS credentials (see AGENTS.md for the variables):
uv run pytest coa-ai/workflow-agents/tests/integ -m integ --import-mode=importlib
```

`tests/integ/test_route_drift.py` probes every route in `tests/routes.py` against the deployed API.
`tests/integ/test_client_smoke.py` drives `CoaApiClient` and the induction tools with a forwarded token;
its one `StartInduction` call is one COA refuses (no sources), so it starts no job.
`tests/integ/test_onboarding.py` reads sources through the tools and registers one source over a missing Glue
database in a namespace of its own, so its scan fails and the tools report why.
`tests/integ/test_table_review.py` registers a Glue source over a throwaway two-table database, then lists and edits
its tables, reviews through a review file, approves the source and deletes it. A second source covers the review
file's other paths: a one-table file, a file made stale by a foreign key COA gained after the dump, the `incomplete`
refusal, and a whole-source approve through the file.
`tests/integ/test_acceptance.py` reads proposals on the shared namespace, then reviews, validates and accepts a proposal
made by taking a Glue source over a throwaway database through scan, approval and a small induction run.
`tests/integ/test_ontology.py` reads ontologies on the shared namespace, then accepts a proposal in a namespace of its own
and lists, reads, searches, downloads and deletes the ontology (preview, then the confirmation code).
`tests/integ/test_ontology_ingest.py` uploads a small ontology, loads the Dublin Core foundational ontology and refreshes its
record in a namespace of its own, and deletes the upload.
`tests/integ/test_metrics.py` reads metrics on the shared namespace, then creates, validates, updates, exports and
deletes one on a source approved in a namespace of its own, imports the export back and bulk-deletes the result.
`tests/integ/test_rules.py` reads rules and previews a publish on the shared namespace, then creates a rule, previews a
publish of it, updates, disables, approves, imports from a CSV and deletes it and publishes with `remove_all_rules` in a
namespace of its own, and checks that a dry run is refused there (no ontology). Drafting, inferring, reading a rule's
Turtle, the job reads and a dry run that finishes are not covered.
`tests/integ/test_admin.py` reads the namespace, roles, grants and health on the shared namespace, then grants, changes and
revokes a role, archives and reactivates, and creates and deletes a namespace, in a namespace of its own.
`tests/integ/test_local_server.py` starts the server on loopback against the deployed API and makes
four runs on Bedrock (a status question, an induction and an onboarding request without
`confirm_mutations` that must start no job and register no source, and a request COA refuses for the caller's role), so
it needs AWS credentials that can call Bedrock.
