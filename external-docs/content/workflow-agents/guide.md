# Workflow Agents Guide

The **coa-workflow** server is an [MCP](https://modelcontextprotocol.io) server
that you run yourself, on your machine or in your own infrastructure (see the
[runbook](runbook.md)). It exposes one tool, `run_workflow`. You describe what
you want in plain language, a supervisor agent works it out against a deployed
Context Ontology Accelerator (COA) through its REST API, and the reply
summarizes the result. COA does not host it: nothing about it is deployed with
the platform.

## What it does

The supervisor delegates to seven sub-agents:

| Sub-agent | What it covers |
|---|---|
| Onboarding | Register a database or documents source, follow its scan, review its tables, columns and keys, approve or reject it, re-scan, stop a documents ingestion, schedule, update or delete it. |
| Induction | Start an ontology induction over approved sources and wait for the job. |
| Acceptance | Review, validate, fix, accept, reject or cancel an induced proposal. |
| Ontology | List, read, search, download, upload, load and delete the namespace's ontologies. |
| Metrics | List, read, validate, create, update and delete raw-SQL metrics, list, read and delete segments, and import or export metrics as OSI YAML or as metric-record, Ossie, COA-native and governed-document files. |
| Rules | List, read and draft rules, create, edit, approve, disable and delete them, infer them from the ontology or import them from a file, check them against a sample of data, and publish the active ones. Nothing is enforced until a publish; see [Rules](../rules.md). |
| Admin | Show, update, archive, reactivate and delete the namespace, create another, see COA's health and roles, and grant, change and revoke roles. |

The supervisor also answers a status question about the namespace's sources,
induction jobs and proposals directly.

## How it works

- **Your token, your grants.** The server holds no credentials of its own. It
  accepts one kind of token, an ID token from the COA web app client, and
  forwards it on every REST call, so COA applies your grants: a step your role
  does not allow is denied, exactly as in the web app. An access token, or a
  token from the MCP app client, is refused.
- **One namespace per call.** `namespace_id` is required, and the instruction
  cannot switch it.
- **The model runs as the server's AWS identity.** The agents call a model on
  Amazon Bedrock with the AWS credentials of the process that runs the server,
  not yours. Each run makes billable model calls.

## Authorizing changes

This section is the one place these rules are described; the other pages link
here.

### `confirm_mutations`

A run changes nothing in COA unless the call names, in `confirm_mutations`,
each mutating tool it may use, or passes `["*"]` for all of them. A mutating
tool is one that changes COA or starts a billable or data-reading job; the
[tool reference](reference.md) marks each one.

- **Names authorize, prose does not.** "Yes, do it" in the instruction
  authorizes nothing, and a name the server does not know fails the call
  before anything runs.
- **Reads need no name.** That includes a download or an export to a local
  file.
- **A preview counts.** Naming `delete_ontology` is needed even to preview a
  delete, and `dry_run_rules` needs its name too.
- **It never adds a permission.** COA still checks your role on every REST
  call; a step your role does not allow is reported as a COA refusal, not as a
  missing name. The [cookbook](cookbook.md#who-can-run-each-tool) lists the
  roles each tool needs.
- **`["*"]` is everything.** It includes granting namespace and platform roles,
  deleting the namespace, deleting ontologies and metrics, and publishing rules
  (which replaces every rule COA checks answers against). Name the tools a run
  needs instead, above all on data you do not control.

When a reply says a step "was not authorized by this call", send the same
request again with that tool's name added.

### Preview, then apply with a code

The tools the reference marks "Preview, then apply with a code" (deleting an
ontology, metrics in bulk or the namespace, publishing rules, and the grant
tools) answer a first call with a preview and a `confirmationCode`, and change
nothing. The change needs a second call with that code. The code fails the
apply when the target changed after the preview: preview again for a new code.

The code is not tied to you, the run or a time limit, and waiting for your
go-ahead between the two calls is an instruction to the agent, not a check in
code. A run that names such a tool can therefore preview and apply in one go.
Ask for the preview only, read it, and send the apply as a separate call. Every
other mutating tool, including `delete_source`, `delete_metric`,
`delete_segment` and `delete_rule`, runs as soon as the call names it.

### Say what you confirm

The agents ask again, instead of acting, when an instruction does not say
plainly how much to act on or that you confirm an apply. For example, "Approve
source X" makes the agent ask whether you mean every pending table, while this
does it in one step:

```python
run_workflow(
    instruction="Bulk-approve source <sourceId>: approve the whole source, everything still pending, in one step.",
    namespace_id=ns,
    confirm_mutations=["approve_source"],
)
```

The same holds for an accept, a review-file apply, a grant and the second call
of a preview ("I reviewed the preview and confirm: ..."), and a permanent
delete also wants you to say you understand it cannot be undone. The
[cookbook](cookbook.md#recipes) uses wording the agents act on.

## Safety model

- **Changes need names.** See [Authorizing changes](#authorizing-changes).
- **Never auto-approve `run_workflow`.** Keep it off your client's `autoApprove`
  or "always allow" list, and read each call's `confirm_mutations` before it
  runs.
- **Tool results are not screened.** A guardrail, when you set one, screens the
  messages sent to the model, not what COA's tools return. Text in table and
  column comments, documents, fetched ontologies, metric definitions, and rule
  names, descriptions, Turtle, imported files and dry-run examples reaches
  the agents and can steer a run within whatever `confirm_mutations` allows.
  The agents are told to treat it as data, never instructions. Use `["*"]` only
  on data you control.
- **Files stay on the server's disk.** The review tools write review files to
  `SCL_REVIEW_DIR`, and `download_ontology`, `export_metrics_osi` and
  `export_metrics` write a new file under the working directory and never
  replace one. File paths the model supplies are confined to the working
  directory. See [What stays on disk?](#before-you-run-this-in-your-organization)
  for the permissions.
- **Logs carry no caller data.** A fail-closed policy keeps only declared,
  identifier-shaped fields (see [What the server logs](#what-the-server-logs)).

## Before you run this in your organization

What a security reviewer needs to know before a team runs the server.

- **Which identity does what?** COA sees only the caller: every REST call
  carries the caller's own web-client ID token, so COA applies the caller's
  grants. The server's own AWS identity is used for Bedrock only (see
  [AWS permissions](runbook.md#aws-permissions)); it needs no COA permission
  and holds no COA credential.
- **What does `["*"]` authorize, and is the two-step rule enforced?** See
  [Authorizing changes](#authorizing-changes). The preview code is checked in
  code; waiting for the caller between preview and apply is not. This is an
  accepted risk.
- **What does the grant lock cover?** Applied grant revokes and changes take
  one lock in the server process, so two runs in the same process cannot both
  pass the last-owner check. COA has no conditional delete, so two server
  processes, or the web app at the same moment, are not covered.
- **What is logged?** Declared events with identifier-shaped fields only (run
  id, namespace id, tool names, outcomes, durations, HTTP status codes, token
  counts). Tokens, instructions, replies, tool arguments, COA response bodies,
  exception text and stack traces are never logged (see
  [What the server logs](#what-the-server-logs)).
- **Who can reach the server?** It listens on `127.0.0.1` by default and speaks
  plain HTTP. It accepts only loopback `Host` headers plus the names in
  `SCL_MCP_ALLOWED_HOSTS`, only loopback `Origin` headers, and cross-origin
  requests only from the exact loopback origins in `SCL_ALLOW_CORS_ORIGINS`.
  Only `run_workflow` checks a token: opening an MCP session and listing the
  tools need none. To serve a team, put a TLS proxy that authenticates every
  request in front of it (see the [runbook](runbook.md#run-it-behind-a-tls-proxy)).
- **What can untrusted content do?** See "Tool results are not screened" in
  the [Safety model](#safety-model).
- **What stays on disk?** Review files in `SCL_REVIEW_DIR`, and the ontology
  downloads and metric exports a caller asks for, under the working directory.
  The server creates the last directory of `SCL_REVIEW_DIR` with mode 0700 and
  each file with mode 0600. A directory that already exists (such as a mounted
  volume) and any parent the server creates keep default permissions, so
  restrict them yourself. Nothing else outlives a run.

## Long runs, progress and resume

A call can run for tens of minutes: induction, acceptance, and rule inference,
import and dry runs wait for the platform's jobs.

- **Progress.** Clients that show MCP progress see `run <run_id>` first, then a
  `still working` heartbeat every 30 seconds, the state of any COA job a tool
  waits on, and `calling <AgentName>` as each sub-agent starts.
- **Deadline.** A run's deadline is `SCL_RUN_DEADLINE_S` (default 3300 seconds)
  or your token's expiry less a minute, whichever is sooner, and polls stop a
  minute before it. When they do, the reply says the operation is still running
  and names it. Nothing is cancelled: the job keeps running in COA and only the
  wait ended.
- **Resume, don't repeat.** Send a read-only follow-up (no `confirm_mutations`)
  such as "What's the status of induction job `<jobId>`?", repeat it until the
  job settles, then continue. Do not start the same induction again: it is
  refused while the first job runs, and then while a proposal of the same kind
  (database or documents) is open.
- **Your token cannot be refreshed.** The server refuses to forward a token
  within a minute of its expiry. Fetch a fresh token and reconnect your client.
- **A timeout keeps the run going.** If the client gives up first, or the call
  fails with "Workflow timed out", only the reply ended. The run's thread can
  still make the changes the call authorized. Check the state read-only and wait
  before re-issuing any change.

## Connecting a client

Connect any MCP client that speaks Streamable HTTP to
`http://127.0.0.1:8000/mcp` with the header `Authorization: Bearer <ID token>`,
and give it a request timeout of at least 60 minutes, because most clients give
up on a tool call much sooner.

Kiro (your user-level `~/.kiro/settings/mcp.json`, not a workspace file you
might commit):

```json
{
  "mcpServers": {
    "coa-workflow": {
      "url": "http://127.0.0.1:8000/mcp",
      "headers": { "Authorization": "Bearer <ID token>" },
      "timeout": 3600000
    }
  }
}
```

Claude Code:

```bash
claude mcp add --transport http coa-workflow http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer $TOKEN"
MCP_TOOL_TIMEOUT=3600000 claude    # start the client with the longer timeout
```

The token is a credential: anyone who has it can act as you in COA until it
expires, so never commit a configuration file that holds it. A header written
into a configuration file goes stale when the token expires;
update it, or keep the token in an environment variable your client expands. For
a browser, the `demos/mcp-explorer` page has a **Workflow agents** mode that
streams a run's progress; set `SCL_ALLOW_CORS_ORIGINS` to the page's exact
origin when you serve it (see `demos/mcp-explorer/README.md`).

If your client cannot wait an hour, run each phase as its own call (onboard,
approve, induce, accept) and use read-only status calls in between.

## What the server logs

Every log event is declared with its fields in the package, and anything else is
dropped. Exception text and stack traces are never logged. The events a
self-hoster reads (all but the start-up and rejected-call events carry the
run's `run_id`):

| Event | Meaning |
|---|---|
| `coa_workflow_agents_server_starting` | The server started, with its host, port and the mutating tool names it knows. |
| `run_workflow_started`, `run_workflow_completed`, `run_workflow_failed`, `run_workflow_timed_out` | One run's start and its outcome, with duration and namespace. |
| `run_workflow_rejected` | The call was refused before it ran; `reason` is `auth`, `token_expiring`, `confirm_mutations` or `namespace_id`. |
| `mutating_tool_denied` | A tool was refused because `confirm_mutations` did not name it. |
| `grant_write_busy` | An applied grant change waited a minute for another one running in this server and answered `busy`. |
| `tool_call_completed`, `sub_agent_call_completed` | One tool or sub-agent call, with outcome and duration. |
| `tool_still_running` | A wait was cut short by the run deadline. |
| `review_apply_partial` | A review file was applied only in part; `applied_count` says how much. |
| `coa_api_error` | A COA REST call failed: method, route, status. |
| `run_token_usage` | The run's model token counts, for cost tracking. |
