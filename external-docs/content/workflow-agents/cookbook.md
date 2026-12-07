# Workflow Agents Cookbook

How to get work done with the [Workflow Agents](guide.md): what you
can ask, what you need to be allowed to do it, and step-by-step recipes for
common flows. Every recipe on this page was run against a deployed COA with
these instructions; put your own names, ids and paths in place of the
placeholders and examples.

Start with the path that fits you:

- **You set the server up for a team** (a platform admin or a namespace
  owner): read [For admins: set up a team](#for-admins-set-up-a-team), then
  [Authorization](#authorization).
- **You use it in a namespace** (a data steward or a data analyst): read
  [For users: get started](#for-users-get-started), then
  [What you can ask](#what-you-can-ask) and the [Recipes](#recipes).

Paths in an instruction are relative to the server's working directory, and a
download or an export writes a new file into a directory that already exists
(in the container, see [Run it in a container](runbook.md#run-it-in-a-container)).

Every example calls the server's one tool, `run_workflow`, from an MCP client.
In a chat client you type the instruction and the client fills in the call; the
examples show the call so the arguments are explicit:

```python
run_workflow(
    instruction="What is the status of this namespace?",
    namespace_id="abcdef01-2345-4678-89ab-cdef01234567",
    confirm_mutations=["create_source"],   # only when the request changes something
)
```

## For admins: set up a team

1. **Run the server.** Follow the [runbook](runbook.md): run it locally for one
   person, or in a container behind a TLS proxy for a team. The server needs
   AWS credentials that can call Bedrock; it holds no COA credential.
2. **Create the namespace and its owner** (needs `platform-admin`). In the web
   app, or through the agents:

    ```python
    run_workflow(
        instruction="Create a namespace named claims-analytics, owned by owner@example.com.",
        namespace_id="<any namespace you can see>",
        confirm_mutations=["create_namespace"],
    )
    ```

    The reply names the new namespace's id. Later calls pass that id as
    `namespace_id`; a call acts on its own namespace only.
3. **Grant roles** (needs `namespace-owner` or `namespace-maintainer` in that
   namespace). Each grant is previewed first and applied with the preview's
   code, in two calls (see [Recipe 6](#recipe-6-set-up-a-team-in-a-new-namespace)):
    - `data-steward` for the people who onboard sources and curate the ontology,
      metrics and rules;
    - `data-analyst` for the people who only query, optionally limited to some
      tables, columns or metrics;
    - a second `namespace-owner` or `namespace-maintainer`, so the namespace is
      never left without one. The two roles are the same: a maintainer can also
      grant any role, `namespace-owner` included, and delete the namespace.

    COA accepts a grant to a user or group that has not signed in yet. A group
    grant applies to every member of that identity-provider group.
4. **Decide what each request may change.** Tell your users to name only the
   tools a request needs in `confirm_mutations` (see
   [Authorizing changes](guide.md#authorizing-changes)), and to keep
   `run_workflow` off every client's auto-approve list.
5. **Hand over the sign-in.** Each user signs in with the web app client
   (`coa_login.py login --client web`, once every 12 hours) and connects their
   MCP client as in [Connecting a client](guide.md#connecting-a-client).

## For users: get started

1. **Connect.** Your admin gives you the server's URL; sign in and connect your
   client as in [Connecting a client](guide.md#connecting-a-client).
2. **Find your namespace id** on the namespace's page in the web app.
3. **Check your access.** A read-only call needs no `confirm_mutations`:

    ```python
    run_workflow(instruction="Which roles do I hold, in which namespaces?", namespace_id=ns)
    ```

4. **See what is there**, also read-only:

    ```python
    run_workflow(instruction="What is the status of this namespace?", namespace_id=ns)
    ```

    The reply lists the sources, induction jobs and proposals.
5. **Ask for what you need.** The next section lists what each agent does and
   what to name for it. When a reply says COA refused a step for your role, ask
   a namespace owner for a role that allows it ([Authorization](#authorization)
   says which).

## What you can ask

The supervisor sends each request to the agent that handles it. Write what you
want in plain words; you do not need to name agents or tools. The tool names
below are the ones to put in `confirm_mutations`. The minimum role is the
lowest namespace role that can do it (owners and maintainers can do
everything a steward can, and platform admins everything).

| Agent | Ask, for example | Name in `confirm_mutations` | Minimum role |
|---|---|---|---|
| Supervisor | "What is the status of this namespace?" | none (reads `get_namespace_status`) | `data-steward` (or `platform-viewer`) |
| Onboarding | "Register the Glue database sales in us-east-1 (catalog 123456789012) as 'Sales'." | `create_source` | `data-steward` |
| Onboarding | "Register the documents in docs/ as a documents source named 'Policies'." | `create_document_source` | `data-steward` |
| Onboarding | "List the tables of source `<id>`", "show table sales.orders" | none (reads `list_source_tables`, `get_source_table`) | `data-steward` |
| Onboarding | "Set the primary key of sales.orders to order_id." | `update_table_keys` | `data-steward` |
| Onboarding | "Bulk-approve source `<id>`: approve the whole source, everything still pending, in one step." | `approve_source` | `data-steward` |
| Onboarding | "Re-scan source `<id>`", "delete source `<id>`" | `rescan_source`, `delete_source` | `data-steward` |
| Induction | "Induce an ontology from source `<id>`." | `start_induction` | `data-steward` |
| Induction | "What's the status of induction job `<jobId>`?" | none (reads `get_induction_job`) | `data-steward` |
| Acceptance | "Review proposal `<id>` and run the quick pre-accept validation." | `validate_proposal` | `data-steward` |
| Acceptance | "I have reviewed proposal `<id>` and confirm: accept it as it is", "reject proposal `<id>` because ..." | `accept_proposal`, `reject_proposals` | `data-steward` |
| Ontology | "List the ontologies", "find classes about customers", "show class `<IRI>`" | none (reads `list_ontologies`, `graph_search`, `get_graph_class`) | `data-steward` (or `platform-viewer`) |
| Ontology | "Load the Dublin Core foundational ontology", "upload ontology.ttl" | `load_foundational_ontology`, `upload_ontology` | `data-steward` |
| Ontology | "Download ontology `<id>` to coa-reviews/onto.ttl" | none (reads `download_ontology`) | `data-steward` (or `platform-viewer`) |
| Metrics | "List the metrics", "show metric order_count" | none (reads `list_metrics`, `get_metric`) | `data-analyst` |
| Metrics | "Create a metric named order_count ..." | `create_metric` | `data-steward` |
| Metrics | "Export the metrics as OSI YAML to coa-reviews/metrics.yaml" | none (reads `export_metrics_osi`) | `data-steward` |
| Rules | "List the rules", "show rule `<id>`" | none (reads `list_rules`, `get_rule`) | `data-steward` (or `platform-viewer`) |
| Rules | "Draft a rule that an amount is never negative and create it." | `draft_rule`, `create_rule` | `data-steward` |
| Rules | "Check rule `<id>` against the data", "publish the rules" | `dry_run_rules`, `publish_rules` | `data-steward` |
| Admin | "Show this namespace", "who has access here?", "is COA healthy?" | none (reads `get_namespace`, `list_grants`, `get_system_health`) | `data-analyst` |
| Admin | "Give steward@example.com the data-steward role." | `grant_role` | `namespace-owner` |
| Admin | "Create a namespace named ...", "give ... the platform-viewer role" | `create_namespace`, `grant_platform_role` | `platform-admin` |
| Admin | "Archive this namespace", "delete this namespace" | `archive_namespace`, `delete_namespace` | `namespace-owner` |

Every tool, with its arguments and what it returns, is in the
[tool reference](reference.md). To see the list from your
client, ask: "What can you do in this namespace?"

## Authorization

A request has to pass three checks, in this order:

1. **Your sign-in.** The server accepts only an ID token from COA's web app
   client and forwards it to COA (see [How it works](guide.md#how-it-works)).
2. **`confirm_mutations`.** Every mutating tool must be named in the call (see
   [Authorizing changes](guide.md#authorizing-changes)).
3. **Your COA role.** COA decides whether your role allows the REST calls the
   tool makes; the table below shows which roles do.

A namespace that is archived, deleting or failed to delete refuses every
change, whatever your role, except reactivating an archived namespace and
deleting an archived one or retrying a failed delete (see
[Namespaces](../namespaces.md#namespace-lifecycle)). A grant's data restrictions
(allowed tables, denied columns, allowed metrics) limit what the reads return
(see [Role & Permission Management](../role-permission-management.md)).

### Who can run each tool

The table below is generated from COA's code: for each tool, the Cedar actions
COA checks on the REST calls the tool makes, and the roles whose policies allow
every one of them. It reflects the built-in role policies of this release, for
an ACTIVE namespace, and covers COA's authorizer checks only: a deployment whose
role policies were edited, or a namespace that is not ACTIVE, can answer
differently. "COA checks" can list a read the tool makes only to prepare
a preview (for example the grant tools read the namespace's sources); a role
must hold all of them. `namespace-owner` and `namespace-maintainer` hold the
same permissions. Three tools that change nothing still need a steward's
permission, because COA serves them on a route it treats as a change:
`validate_metric`, `compile_constraints` and `preview_datatype_repair`.

<!-- BEGIN GENERATED: permissions (external-docs/scripts/workflow_agents_reference.py) -->

### CoaWorkflowSupervisor

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `get_namespace_status` | no | `viewOntology`, `viewSource` | yes | yes | yes |  | yes | yes |

### OnboardingAgent

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `create_source` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `create_document_source` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `get_source_status` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `list_sources` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `get_scan_job_status` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `approve_source` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `reject_source` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `rescan_source` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `update_source_metadata` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `list_source_scan_jobs` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `keep_rescan_removal` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `set_rescan_schedule` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `set_event_rescan` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `stop_source_ingestion` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `delete_source` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `list_source_tables` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `get_source_table` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `review_table` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `review_column` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `update_table_keys` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `update_table_metadata` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `update_column_metadata` | yes | `manageSource` | yes | yes | yes |  | yes |  |
| `dump_source_review` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `apply_source_review` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |
| `dump_table_review` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `apply_table_review` | yes | `manageSource`, `viewSource` | yes | yes | yes |  | yes |  |

### InductionAgent

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `start_induction` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `get_induction_job` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `list_induction_jobs` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `list_induced_datasources` | no | `viewOntology` | yes | yes | yes |  | yes | yes |

### AcceptanceAgent

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `get_proposal` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `list_proposals` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `validate_proposal` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `accept_proposal` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `reject_proposals` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `cancel_proposal` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `update_proposal` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `infer_constraints` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `compile_constraints` | no | `manageOntology` | yes | yes | yes |  | yes |  |
| `preview_datatype_repair` | no | `manageOntology` | yes | yes | yes |  | yes |  |
| `repair_proposal_datatypes` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |

### OntologyAgent

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `list_ontologies` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_ontology` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `download_ontology` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `list_foundational_ontologies` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_ingest_status` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `graph_search` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_graph_class` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_graph_object_property` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_graph_datatype_property` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_ontology_overview` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `describe_schema` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `upload_ontology` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `fetch_ontology` | yes | `manageOntology` | yes | yes | yes |  | yes |  |
| `load_foundational_ontology` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `delete_ontology` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |

### MetricsAgent

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `list_metrics` | no | `readMetric` | yes | yes | yes | yes | yes | yes |
| `get_metric` | no | `readMetric` | yes | yes | yes | yes | yes | yes |
| `list_segments` | no | `readMetric` | yes | yes | yes | yes | yes | yes |
| `get_segment` | no | `readMetric` | yes | yes | yes | yes | yes | yes |
| `delete_segment` | yes | `manageMetric`, `readMetric` | yes | yes | yes |  | yes |  |
| `validate_metric` | no | `manageMetric` | yes | yes | yes |  | yes |  |
| `create_metric` | yes | `manageMetric` | yes | yes | yes |  | yes |  |
| `update_metric` | yes | `manageMetric`, `readMetric` | yes | yes | yes |  | yes |  |
| `delete_metric` | yes | `manageMetric`, `readMetric` | yes | yes | yes |  | yes |  |
| `delete_metrics` | yes | `manageMetric`, `readMetric` | yes | yes | yes |  | yes |  |
| `get_import_job` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `import_metrics_osi` | yes | `manageMetric`, `viewSource` | yes | yes | yes |  | yes |  |
| `export_metrics_osi` | no | `viewSource` | yes | yes | yes |  | yes | yes |
| `import_metrics` | yes | `manageMetric` | yes | yes | yes |  | yes |  |
| `export_metrics` | no | `viewSource` | yes | yes | yes |  | yes | yes |

### RulesAgent

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `list_rules` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_rule` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_rule_turtle` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_infer_rules_job` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_rule_import_job` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `get_dry_run_rules_job` | no | `viewOntology` | yes | yes | yes |  | yes | yes |
| `draft_rule` | yes | `manageOntology` | yes | yes | yes |  | yes |  |
| `create_rule` | yes | `manageOntology` | yes | yes | yes |  | yes |  |
| `update_rule` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `approve_rule` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `disable_rule` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `delete_rule` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `publish_rules` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `infer_rules` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `import_rules` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |
| `dry_run_rules` | yes | `manageOntology`, `viewOntology` | yes | yes | yes |  | yes |  |

### AdminAgent

| Tool | Name it in `confirm_mutations` | COA checks | `namespace-owner` | `namespace-maintainer` | `data-steward` | `data-analyst` | `platform-admin` | `platform-viewer` |
|---|---|---|---|---|---|---|---|---|
| `get_namespace` | no | `viewNamespace` | yes | yes | yes | yes | yes | yes |
| `list_namespaces` | no | `list` | yes | yes | yes | yes | yes | yes |
| `create_namespace` | yes | `manageNamespace` |  |  |  |  | yes |  |
| `update_namespace` | yes | `manageNamespace`, `viewNamespace` | yes | yes |  |  | yes |  |
| `archive_namespace` | yes | `setNamespaceStatus`, `viewNamespace` | yes | yes |  |  | yes |  |
| `reactivate_namespace` | yes | `setNamespaceStatus`, `viewNamespace` | yes | yes |  |  | yes |  |
| `delete_namespace` | yes | `deleteNamespace`, `readMetric`, `setNamespaceStatus`, `viewNamespace`, `viewOntology`, `viewSource` | yes | yes |  |  | yes |  |
| `get_system_health` | no | `list` | yes | yes | yes | yes | yes | yes |
| `list_roles` | no | `list`, `viewNamespace` | yes | yes | yes | yes | yes | yes |
| `get_role` | no | `viewNamespace` | yes | yes | yes | yes | yes | yes |
| `list_grants` | no | `viewNamespace` | yes | yes | yes | yes | yes | yes |
| `list_my_grants` | no | `list` | yes | yes | yes | yes | yes | yes |
| `grant_role` | yes | `grantPermissions`, `viewNamespace`, `viewSource` | yes | yes |  |  | yes |  |
| `revoke_grant` | yes | `grantPermissions`, `viewNamespace`, `viewSource` | yes | yes |  |  | yes |  |
| `change_grant` | yes | `grantPermissions`, `list`, `viewNamespace`, `viewSource` | yes | yes |  |  | yes |  |
| `list_platform_grants` | no | `viewNamespace` |  |  |  |  | yes | yes |
| `grant_platform_role` | yes | `grantPermissions`, `list`, `viewNamespace` |  |  |  |  | yes |  |
| `revoke_platform_grant` | yes | `grantPermissions`, `viewNamespace` |  |  |  |  | yes |  |

<!-- END GENERATED: permissions -->

## Recipes

Each recipe is a sequence of separate `run_workflow` calls, in one namespace
(`ns`) unless it says otherwise. A call that changes something names exactly
the tools it needs, and its wording follows
[Say what you confirm](guide.md#say-what-you-confirm). For a database source
from registration to an accepted ontology, follow the
[tutorial](tutorial.md). How to resume a call cut off by its deadline is in
[Long runs, progress and resume](guide.md#long-runs-progress-and-resume), and
what to do after a change stopped half way in
[Recovering from a partial outcome](runbook.md#recovering-from-a-partial-outcome).

### Recipe 1: documents source

Needs `data-steward`. The files must be under the server's working directory
(in the container, under a mounted directory such as `docs/`).

```python
run_workflow(
    instruction="Register the document docs/refund-policy.md as a documents source named 'Policies', "
                "and wait for its ingestion.",
    namespace_id=ns,
    confirm_mutations=["create_document_source"],
)
```

The call waits for ingestion (up to an hour, or the run deadline) and reports
any file it skipped. A documents source has no approval step. Ingestion is
billable. For an S3 bucket instead, name the bucket ARN and optional prefixes.

### Recipe 2: write, check and publish a rule

Needs `data-steward` and an accepted ontology. Get the class and property IRIs
first ("show the classes and properties of the induced ontology").

```python
# 1. Ask COA's model for a draft (billable; stores nothing).
run_workflow(
    instruction="Draft a rule that an order's amount is never negative: class <classIri>, "
                "property <amountPropertyIri>. Show me the draft; do not create it.",
    namespace_id=ns,
    confirm_mutations=["draft_rule"],
)

# 2. Create the rule, from the draft's spec or Turtle, or from SHACL you write.
run_workflow(
    instruction="Create a rule named order-id-required, described as 'Every order has an order id', "
                "for class <classIri>, from this SHACL Turtle:\n"
                "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
                "<classIriShape> a sh:NodeShape ; sh:targetClass <classIri> ;\n"
                "  sh:property [ sh:path <orderIdPropertyIri> ; sh:minCount 1 ; "
                "sh:message \"Every order has an order id.\" ] .",
    namespace_id=ns,
    confirm_mutations=["create_rule"],
)

# 3. Check it against a sample of the data (no model call; nothing is stored).
run_workflow(instruction="Check rule <ruleId> against a sample of the data.", namespace_id=ns,
             confirm_mutations=["dry_run_rules"])

# 4. Preview the publish, then publish with the preview's code, in a second call.
run_workflow(instruction="Preview publishing the rules and give me the confirmationCode.",
             namespace_id=ns, confirm_mutations=["publish_rules"])
run_workflow(instruction="I reviewed the preview: publish the rules with confirmationCode <code>.",
             namespace_id=ns, confirm_mutations=["publish_rules"])
```

A draft says whether it is `enforceable`; one that is not comes back without
Turtle, so write the SHACL yourself as in step 2. A publish replaces every rule
applied before, including rules an accepted ontology proposal applied (see
[Rules](../rules.md#publishing-rules)). The apply reports `constraintsPublished`
(value rules) and `rulesPublished` (cross-field rules).

### Recipe 3: work with ontologies

Needs `data-steward`. Run in a namespace where you may add ontologies; the
recipe ran in a fresh one.

```python
# Load a foundational ontology to ground induction against.
run_workflow(instruction="List the foundational ontologies, then load Dublin Core.", namespace_id=ns,
             confirm_mutations=["load_foundational_ontology"])

# Upload one of your own (.ttl, .owl/.rdf/.xml or .jsonld under the working directory).
run_workflow(
    instruction="Upload ontologies/products.ttl as an ontology with the id https://example.com/products "
                "and the title 'Products'.",
    namespace_id=ns,
    confirm_mutations=["upload_ontology"],
)

# Search and download (read-only; the download writes a new local file).
run_workflow(instruction="Find classes about products.", namespace_id=ns)
run_workflow(instruction="Download the ontology https://example.com/products to coa-reviews/products-copy.ttl.",
             namespace_id=ns)

# Delete it: preview, then apply with the preview's code in a second call.
run_workflow(instruction="Preview deleting the ontology https://example.com/products.", namespace_id=ns,
             confirm_mutations=["delete_ontology"])
run_workflow(
    instruction="I reviewed the preview and confirm: delete the ontology https://example.com/products "
                "with confirmationCode <code>.",
    namespace_id=ns,
    confirm_mutations=["delete_ontology"],
)
```

A foundational ontology cannot be deleted, and an uploaded one cannot be
deleted while the namespace has an induced ontology.

### Recipe 4: define and back up metrics

Needs `data-steward` and an approved source. A metric is a complete read-only
`SELECT`; use the table names the source shows.

```python
# Check the definition first (nothing is saved).
run_workflow(
    instruction="Check a metric named order_count, described as 'Number of orders', with the TRINO SQL "
                "'SELECT COUNT(*) AS order_count FROM sales.orders', on source <sourceId>, table orders, "
                "without saving it.",
    namespace_id=ns,
)

# Create it.
run_workflow(
    instruction="Create a metric named order_count, described as 'Number of orders', with the TRINO SQL "
                "'SELECT COUNT(*) AS order_count FROM sales.orders', on source <sourceId>, table orders.",
    namespace_id=ns,
    confirm_mutations=["create_metric"],
)

# Back them up as OSI YAML (read-only; writes a new local file).
run_workflow(instruction="Export all the metrics as OSI YAML and save them to coa-reviews/metrics-backup.yaml.",
             namespace_id=ns)

# Segments (reusable filters) are read here.
run_workflow(instruction="List the governed segments.", namespace_id=ns)
```

Re-import the backup with `import_metrics_osi`; it overwrites metrics with the
same name. The other formats (metric records, Ossie, COA-native, governed
documents) use `import_metrics` and `export_metrics`.

### Recipe 5: review a source with a review file

Needs `data-steward`. For a source with many tables, edit one file instead of
sending one call per table.

```python
# 1. Write the source's review file (read-only for COA; the reply names the file).
run_workflow(instruction="Dump source <sourceId> to its review file, so I can edit it.", namespace_id=ns)

# 2. Edit coa-reviews/<sourceId>.json: set each tableDecision to APPROVE or REJECT,
#    edit the metadata you want to change, and set sourceDecision to APPROVE to approve the
#    whole source at the end (or leave it KEEP).

# 3. Dry-run it: the reply lists the planned writes and writes nothing.
run_workflow(
    instruction="I edited the review file of source <sourceId>. Dry-run applying it (do not write it again) "
                "and show me the plan.",
    namespace_id=ns,
    confirm_mutations=["apply_source_review"],
)

# 4. Apply it.
run_workflow(
    instruction="I reviewed the dry-run plan for the review file of source <sourceId>. Apply that file now, "
                "including its approval of the whole source.",
    namespace_id=ns,
    confirm_mutations=["apply_source_review"],
)
```

Asking to "check" or "write" the file again in step 3 makes the agent dump it
anew, which replaces your edits. A file whose source changed since the dump is
refused as `stale`: dump it again. For one table, use `dump_table_review` and
`apply_table_review`.

### Recipe 6: set up a team in a new namespace

Needs `platform-admin` to create the namespace, then `namespace-owner` to
grant.

```python
# Create the namespace (any namespace you can see works as namespace_id here).
run_workflow(instruction="Create a namespace named claims-analytics, owned by owner@example.com.",
             namespace_id=ns, confirm_mutations=["create_namespace"])

# From here on, pass the new namespace's id.
run_workflow(instruction="Show this namespace and the roles I can grant here.", namespace_id=team)

# A steward: preview, then grant with the preview's code.
run_workflow(instruction="Preview giving steward@example.com the data-steward role.", namespace_id=team,
             confirm_mutations=["grant_role"])
run_workflow(
    instruction="I reviewed the preview and confirm: give steward@example.com the data-steward role "
                "with confirmationCode <code>.",
    namespace_id=team,
    confirm_mutations=["grant_role"],
)

# A group of analysts limited to one table: preview, then grant.
run_workflow(
    instruction="Preview giving the group claims-analysts the data-analyst role, limited to the table orders.",
    namespace_id=team,
    confirm_mutations=["grant_role"],
)
run_workflow(
    instruction="I reviewed the preview and confirm: give the group claims-analysts the data-analyst role, "
                "limited to the table orders, with confirmationCode <code>.",
    namespace_id=team,
    confirm_mutations=["grant_role"],
)

# Check the result (read-only).
run_workflow(instruction="Who has access to this namespace?", namespace_id=team)
```

The preview says `widensAccess` when the grant would let the principal read
more than its other grants allow. A platform role works the same way with
`grant_platform_role` ("give auditor@example.com the platform-viewer role").

### Recipe 7: clean up

Each delete is permanent. The bulk metric delete and the namespace delete are
previewed first.

```python
# Metrics by name prefix: preview, then delete with the preview's code and the same selection.
run_workflow(instruction="Preview deleting the metrics whose names start with order_ (name prefix order_).",
             namespace_id=ns, confirm_mutations=["delete_metrics"])
run_workflow(
    instruction="I reviewed the preview and confirm: delete the metrics whose names start with order_ "
                "(name prefix order_), with confirmationCode <code>.",
    namespace_id=ns,
    confirm_mutations=["delete_metrics"],
)

# A rule (it stays enforced until the next publish).
run_workflow(instruction="Delete rule <ruleId>.", namespace_id=ns, confirm_mutations=["delete_rule"])

# A source. For a database source, ask first whether an accepted ontology maps its tables
# ("Does an accepted ontology map tables of source <sourceId>?"): deleting one that is mapped
# blocks every later accept in the namespace until you delete the classes mapped from its
# tables and accept the draft, or delete the ontology.
run_workflow(
    instruction="I confirm: permanently delete the documents source <sourceId>. I understand it cannot be "
                "undone.",
    namespace_id=ns,
    confirm_mutations=["delete_source"],
)

# The whole namespace (needs namespace-owner): preview, then delete.
run_workflow(instruction="Preview deleting this namespace.", namespace_id=team,
             confirm_mutations=["delete_namespace"])
run_workflow(
    instruction="I reviewed the preview and confirm: permanently delete this namespace and everything in it, "
                "with confirmationCode <code>. I understand it cannot be undone.",
    namespace_id=team,
    confirm_mutations=["delete_namespace"],
)
```

Repeat the selection exactly in the second metrics call: the code covers the
selection, and a different one is refused.
