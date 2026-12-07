# Tutorial: Build an Ontology with the Workflow Agents

This tutorial walks through one complete pass with the **coa-workflow** MCP
server, from an empty namespace to a live ontology with raw-SQL metrics:
connect an MCP client to your own server, onboard a data source, review what discovery found,
induce an ontology, review and accept the proposal, add metrics and give a
colleague access. Every step is a `run_workflow` call made from your MCP
client, in plain language.

The [Workflow Agents](workflow-agents.md) guide covers running the server,
the safety model, long runs and troubleshooting. The tool-by-tool reference is
`coa-ai/skills/workflow-agents/SKILL.md`. This page shows
how the pieces fit together in order.

!!! warning "Review every call"
    `run_workflow` can create, approve, delete and grant. Never add it to your
    client's `autoApprove` (or "always allow") list, and check the
    `confirm_mutations` argument of each call before you let it run.

## Before you start

You need:

- **A running coa-workflow server.** You run it yourself; see
  [Run it locally](workflow-agents.md#run-it-locally). It needs AWS
  credentials that can call Bedrock.
- **A role in the namespace you will work in.** The server acts with your own
  permissions, so a step your role does not allow is denied, exactly as in the
  web app. `data-steward` covers onboarding, induction, acceptance,
  metrics and rules; granting access needs `namespace-owner` or
  `namespace-maintainer` (see
  [Role & Permission Management](role-permission-management.md)).
- **The namespace ID.** It is shown as **Namespace ID** on the namespace's
  page in the web app (a lowercase UUID). Every call takes it as
  `namespace_id`, and the run cannot leave that namespace.
- **A data source that meets its prerequisites.** These are the same as in
  the web app (see [Sources](sources.md)): a namespace tag on the Glue
  database, or on the JDBC credential secret when it is in this account,
  network reachability for JDBC, a same-region connector for custom
  connectors, and both a credential secret and a cross-account role for
  Databricks.

In the examples, `ns` stands for your namespace ID, and IDs the agent reports
back are written `<sourceId>`, `<jobId>`, `<proposalId>` and so on. Copy the
real values from the previous reply.

## Step 1: Connect an MCP client

Start the server and get a web-client ID token as in
[Run it locally](workflow-agents.md#run-it-locally), then add the server to
your client with that token and a request timeout of **60 minutes**, as in
[Connecting a client](workflow-agents.md#connecting-a-client). Check the
connection with a read-only call:

```python
run_workflow("What's the overall status of this namespace?",
             namespace_id="abcdef01-2345-4678-89ab-cdef01234567")
```

The reply names the namespace it worked in and summarizes its sources,
induction jobs and proposals. In a new namespace all three are empty. If the
call fails instead, see [Troubleshooting](workflow-agents.md#troubleshooting).

## Step 2: Onboard a data source

Describe the source and authorize the one operation that registers it,
`create_source`:

```python
run_workflow(
    "Onboard a SQL Server source on RDS at host mydb.cluster-xyz.us-east-1.rds.amazonaws.com "
    "port 1433, database orders, credentials in secret "
    "arn:aws:secretsmanager:us-east-1:123456789012:secret:db-creds. Call it 'orders-db'.",
    namespace_id=ns,
    confirm_mutations=["create_source"],
)
```

The Onboarding agent registers the source and reports its `sourceId`. The
same call works for a Glue database, a custom connector or a Databricks SQL
Warehouse: describe the source, and the agent picks the matching
configuration. Discovery and enrichment then run in the platform and can take
several minutes.

If you register a source with the same name and configuration again within
24 hours, it returns the existing source instead of registering a second one.
A changed configuration is a new request, so fix a wrong source with a rescan
or a delete rather than another create.

!!! note "Documents instead of tables"
    To build a knowledge graph from documents, register an S3 bucket instead,
    with `confirm_mutations=["create_document_source"]`: for example *"Register
    a documents source called 'policies' from bucket arn:aws:s3:::my-docs,
    prefix handbook/"*. The bucket must be tagged for the namespace. The agent can also take local
    files from the server's working directory. A documents source has no table review
    and no approval: the call waits for ingestion to finish, and the source
    ends `COMPLETED`. Skip to [Step 4](#step-4-induce-an-ontology), and name
    the `unstructured_lexical_graph` strategy there.

## Step 3: Check discovery and review the tables

Follow discovery with read-only calls (no `confirm_mutations`):

```python
run_workflow("What's the status of source <sourceId>?", namespace_id=ns)
run_workflow("List the tables discovered for source <sourceId>", namespace_id=ns)
```

When the status reaches `PENDING_REVIEW`, review what was found. Each kind of
change needs its own operation name:

```python
# Leave a table out of the ontology
run_workflow("Reject the 'temp_staging' table on source <sourceId>",
             namespace_id=ns, confirm_mutations=["review_table"])

# Correct a key discovery missed
run_workflow("On source <sourceId>, the primary key of table orders is order_id",
             namespace_id=ns, confirm_mutations=["update_table_keys"])

# Approve everything that is left (the common case)
run_workflow("Approve source <sourceId>", namespace_id=ns,
             confirm_mutations=["approve_source"])
```

Other review operations, per-column decisions (`review_column`) and table or
column descriptions (`update_table_metadata`, `update_column_metadata`), work
the same way. For a source with many tables, the web app's review screen is
often quicker; you can mix the two, because every call reads the current
state.

### If the scan fails

A `SCAN_FAILED` status has a reason. Ask for it:

```python
run_workflow("Why did source <sourceId>'s scan fail?", namespace_id=ns)
```

The agent reports the scan job's error as the platform gave it. For JDBC the
usual cause is network reachability: the database must accept connections
from the platform's VPC on its port (see
[Cross-Network Connectivity](cross-network-connectivity.md)). Fix the cause,
then rescan the **same** source instead of registering it again:

```python
run_workflow("Rescan source <sourceId>", namespace_id=ns,
             confirm_mutations=["rescan_source"])
```

## Step 4: Induce an ontology

Induction over database sources reads only `APPROVED` sources, and within
them only approved tables (a documents source is ready once it is
`COMPLETED`):

```python
run_workflow("Start induction over source <sourceId>", namespace_id=ns,
             confirm_mutations=["start_induction"])
```

You do not need to give a strategy or an ontology URI prefix: both default as
in the web app, and the default strategy, `table_to_ontology`, is the one for
database sources. To use another, name it: *"…using the
unstructured_lexical_graph strategy"* for a documents source, or
`rigor_ontology` (still accepted but not offered in the console, and English namespaces only; see
[Ontologies](ontologies.md)).

The call waits for the job to finish, which can take tens of minutes. While
it runs, clients that show MCP progress display `calling InductionAgent`, the
job status each time it is checked, and a "still working" heartbeat every 30
seconds.

### If the run stops before the work finishes

Every call has a deadline, about 55 minutes by default, or a minute before
your token expires if that comes first. When it arrives first, the reply says
the operation is **still running** and names it with its id, for example the
induction job and its `jobId`. Nothing was cancelled: the job keeps running
in the platform, and only the call's wait ended. The same holds if your
client times out.

Resume with a **read-only** follow-up, without `confirm_mutations`:

```python
run_workflow("What's the status of induction job <jobId>?", namespace_id=ns)
```

Repeat it until the job has finished, then continue with the next step. Do
not start the induction again: it is refused while the first job is running,
and then while a proposal of the same kind (database or documents) has not
been accepted, rejected or cancelled. If the reply mentions your token
instead, fetch a fresh token and reconnect your client (see
[Long runs, progress and resume](workflow-agents.md#long-runs-progress-and-resume)).

## Step 5: Review and accept the proposal

Look at what induction proposed before accepting it:

```python
run_workflow("Show me the proposal from induction job <jobId>", namespace_id=ns)
```

The agent summarizes the proposed classes, properties and grounding. It reads
the first 100 KB of the proposal's Turtle and says so when there is more; ask
it to read on, or open the proposal in the web app. Ask for "the mapping too"
to see the R2RML.

Optional checks before accepting, each authorized by its own name:

```python
# SHACL constraints: the database-derived ones plus proposed ones, then validation.
# One call: the proposed constraints are not saved, so a later call cannot see them.
run_workflow("Propose constraints for proposal <proposalId>, compile them with the "
             "database-derived ones, and validate the proposal against them",
             namespace_id=ns, confirm_mutations=["infer_constraints", "validate_proposal"])

# Malformed XSD datatypes: the preview is read-only, the repair is not
run_workflow("Which datatypes would a repair fix in proposal <proposalId>?", namespace_id=ns)
run_workflow("Apply the datatype repair to proposal <proposalId>", namespace_id=ns,
             confirm_mutations=["repair_proposal_datatypes"])
```

Then accept it:

```python
run_workflow("Accept proposal <proposalId>", namespace_id=ns,
             confirm_mutations=["accept_proposal"])
```

Accepting publishes the proposal as the namespace's next ontology version
(v1, v2, and so on), and the deployment that the accept starts makes it live.
The call waits for that deployment too. Once it reads `DEPLOYED`, usually
about 30 seconds after the accept for a small ontology, the namespace can be
queried through the query MCP server, the Playground or the REST API (see
[Serve](serve.md)), and the text-to-SQL service (VKG) loads the version's
mappings a few minutes later. If the reply says the deployment failed or was
held (for example by governed metrics the version would break), the version
is published but not fully served: deploy it from the Versions tab in the web
app (see [Ontology versions](ontologies.md#ontology-versions)). If you decide
against the proposal, discard it instead,
with *"Cancel proposal &lt;proposalId&gt;"* and
`confirm_mutations=["cancel_proposal"]`.

### Changing an accepted ontology

A plain accept merges the proposal onto the newest version: it adds new
classes and properties and replaces descriptions and synonyms on overlapping
classes, but never removes or renames anything (see
[Ontologies](ontologies.md)). To remove, rename or merge a class, open a
proposal that is in review in the
[Ontology designer](ontologies.md#editing-a-proposal-in-the-ontology-designer)
in the web app, change its draft and accept it there (`accept_proposal`
refuses a proposal that is open in the designer). Deleting the induced
ontology and inducing again also starts over, but it retires every version
and discards the designer edits. Deleting is
a destructive operation, so it is a preview and then an apply with the
preview's `confirmationCode`, each as a call of its own with the same
operation name. Two calls is a convention the agents are instructed to
follow, not a code control: the code only refuses an apply when the target
changed since the preview. It is not tied to you, the run or a time limit,
and a call that names `delete_ontology` can preview and apply in one go. So
ask for the preview only, read it, and send the apply separately.

Download a copy first if you want one: ask the agent to download the ontology,
and it saves a new file in the server's working directory (in the container,
ask for it under `coa-reviews/`; see
[Run it in your own infrastructure](workflow-agents.md#run-it-in-your-own-infrastructure)).

```python
run_workflow("Which ontologies are in this namespace?", namespace_id=ns)
run_workflow("Preview deleting ontology <ontologyId>; do not apply it yet",
             namespace_id=ns, confirm_mutations=["delete_ontology"])
# Read the preview: it shows the ontology, its class and property counts, and the
# proposals deleted with it.
run_workflow("Yes, delete ontology <ontologyId> with confirmation code <code>",
             namespace_id=ns, confirm_mutations=["delete_ontology"])
```

If the proposals deleted with it changed between the two calls, the code no
longer matches and nothing is deleted; run the preview again. Then repeat
Steps 4 and 5.

## Step 6: Add metrics

Metrics are named raw-SQL calculations over an approved source (see [Metrics](metrics.md)).
Listing and validating are read-only; changes need their names:

```python
run_workflow("List the metrics in this namespace", namespace_id=ns)
run_workflow("Create a metric total_revenue on source <sourceId>, table orders: "
             "SELECT SUM(amount) FROM orders",
             namespace_id=ns, confirm_mutations=["create_metric"])
run_workflow("Change total_revenue's unit to USD",
             namespace_id=ns, confirm_mutations=["update_metric"])
```

To import metrics, authorize `import_metrics_osi` and either paste OSI YAML
into the instruction or name a `.yaml` file under the server's working
directory. An import overwrites a metric of the same name in full and keeps no
copy, so ask the agent to export the existing metrics to a new file first.

Deleting several metrics is destructive, so it is a preview and then an apply
that repeats the same selection with the code:

```python
run_workflow("Preview deleting every metric starting with old_; do not apply it yet",
             namespace_id=ns, confirm_mutations=["delete_metrics"])
run_workflow("Delete every metric starting with old_, with confirmation code <code>",
             namespace_id=ns, confirm_mutations=["delete_metrics"])
```

## Step 7: Give a colleague access

Granting a role changes who can read your data, so it is also a preview and
an apply. This needs `namespace-owner` or `namespace-maintainer`:

```python
run_workflow("Who has access to this namespace?", namespace_id=ns)
run_workflow("Preview giving analyst@example.com data-analyst here, only table "
             "sales.orders; do not apply it yet",
             namespace_id=ns, confirm_mutations=["grant_role"])
run_workflow("Yes, give analyst@example.com data-analyst here, only table sales.orders, "
             "with confirmation code <code>",
             namespace_id=ns, confirm_mutations=["grant_role"])
```

The preview shows the exact grant and flags full-control roles. The apply
repeats the whole grant, because the code matches only that exact grant. Your
colleague can then query the namespace with the query MCP server (see the
[Agent Access Guide](agent-access.md)).

## The whole pass in one call

Running each step as its own call, as in Steps 2 to 7, is the recommended
pattern. Once you know what to expect, the steps can also run as one call.
`["*"]` authorizes every mutating operation, and the run does not stop to
ask, so use it only when you have already decided you want the whole run:

```python
run_workflow(
    "Onboard the orders-db SQL Server source (host, port, database and secret as above), "
    "approve it once it is ready, induce an ontology from it, and accept the resulting proposal.",
    namespace_id=ns,
    confirm_mutations=["*"],
)
```

Listing the names instead,
`["create_source", "approve_source", "start_induction", "accept_proposal"]`,
gives the same run with nothing else allowed, and is the better choice.
`["*"]` also lets one run preview and apply a delete, a grant or a publish of
rules, and text in COA data can steer the run, so use it only on data you control (see
[Safety model](workflow-agents.md#safety-model)). If the call times out, the
run can keep making the changes it authorized (see
[Long runs, progress and resume](workflow-agents.md#long-runs-progress-and-resume)).

A run like this can reach its deadline before the induction finishes. Resume
it as in [If the run stops before the work finishes](#if-the-run-stops-before-the-work-finishes),
then accept the proposal in a separate call.

## Tips

- **Say what you want, not how.** Describe the outcome in plain words and let
  the orchestrator choose its steps. Wording that tries to steer the agent,
  such as telling it which internal tool to use or not to ask questions, can
  be read as a prompt attack by a guardrail, if you set one, and the reply is
  then that guardrail's blocked-input message.

## Next steps

- [Workflow Agents](workflow-agents.md): running the server, the safety model,
  long runs and troubleshooting.
- [Serve](serve.md): querying the ontology you built.
- [Ontologies](ontologies.md), [Metrics](metrics.md) and [Rules](rules.md):
  what induction, acceptance, metrics and rules do in the platform. Ask the
  agents to draft, create, check, approve and publish rules; each of those
  tools is named in `confirm_mutations`. A publish previews first and needs the
  preview's code, but naming `publish_rules` lets one run do both, so ask for the
  preview in one call and send the apply as a separate call.
