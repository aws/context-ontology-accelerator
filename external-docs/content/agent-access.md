# Agent Access Guide

Context Ontology Accelerator supports programmatic access from AI agents and
automation tools. Agents **always act on behalf of a user** using the same
OIDC three-legged (3LO) auth flow as the web app — there are no separate
machine-to-machine credentials. An agent carries the user's delegated token,
and every request is authorized against that user's grants.

## Overview

There are two ways agents connect, both under the same delegated-auth model:

- **MCP (Model Context Protocol)** — the primary path for AI agents (Claude,
  Amazon Q, IDE integrations like Kiro/Claude Desktop/Cursor). Ontology
  Accelerator runs an MCP server on AgentCore Runtime exposing 15 tools by
  default: 7 core tools — `list_namespaces`, `list_metrics`, and `describe_schema`
  for discovery; `query`, `translate_sparql`, `rag_retrieval`, and `graph_traversal`
  for execution — and 8 metric tools that read or check: `get_metric`,
  `validate_metric`, `compile_metrics`, `get_metric_catalog`, `evaluate_metrics`,
  `validate_metric_model`, `list_segments` and `get_segment`. The 5 metric tools
  that write or delete, `create_metric`, `update_metric`, `import_metric_model`,
  `delete_metric` and `delete_segment`, are registered only when the deployment
  opts in with `mcp_metric_write_tools` ([Deploying: MCP metric write tools](deploying.md#mcp-metric-write-tools));
  without it the server is read-only, as in COA v0.3.11. With them an agent can
  author a metric (read it, validate a change, then create or update it), and
  import and delete governed metrics and segments; without them it can still see
  the SQL or SPARQL a governed metric call runs without running it, and read,
  validate and evaluate governed metrics and segments. The model tools are
  described in [Metric model tools](#metric-model-tools).
  Creating and updating need the same permission as on the REST API
  (`manageMetric`: data-steward, namespace-maintainer or namespace-owner);
  reading and compiling need `readMetric`. `update_metric` keeps a fragment
  metric's kind: an `expression` with no `fragment` over a fragment metric is
  refused `409` (`kind_mismatch`), and nothing changes, unless the agent passes
  `convertToRawSql=true` (REST: `PUT ...?view=models`), which it should do only
  when the user asks for the conversion. `list_metrics` needs
  `readMetric`, as REST's ListMetrics does. `list_metrics`, `get_metric` and
  `delete_metric` follow `GET` and `DELETE /metrics` (see
  [Views and kinds](metrics.md#views-and-kinds)): without `view` they reach every kind
  (`kind` is `raw`, `fragment` or `aggregate`). `list_metrics` answers every metric in
  `models` and the raw SQL ones among them in `metrics`; `get_metric` answers `model`,
  and `metric` too for a raw SQL metric. `view="models"` answers the new member alone;
  `view="metrics"` reads and deletes raw SQL metrics only, as COA v0.3.11 did (`model`
  is accepted as `models`). Pass a `nextToken` back with the same `view`; a page can
  hold fewer raw SQL metrics than `maxResults`. See "MCP Server Setup" below.
- **Direct REST API** — for scripts, notebooks, or custom automation that
  isn't going through an MCP client. Uses the same endpoints the web app
  calls; see "Making API Calls" below.

Either way, an agent needs:

1. A valid OIDC token obtained on behalf of a user via the 3LO Authorization
   Code flow (with PKCE)
2. The acting user to have the necessary grants in the system (User- or
   Group-based, same as any human user)

The agent never has its own standalone identity or permissions — it inherits
exactly what the user it represents is allowed to do.

!!! tip "Full request/response schemas"
    For MCP tool schemas, connect an MCP client and let it introspect the
    server. For the direct REST API, see the
    **[API Reference](#/api-reference)** — Control Plane API for grants,
    metrics, sources, etc., and Data Layer (Serve) API for `Query` and the
    other runtime operations. This guide covers authentication and grant
    setup specific to agents; those references are the source of truth for
    schemas.

## MCP Server Setup

The MCP server runs on AgentCore Runtime, reachable over **Streamable HTTP**.
Configure your MCP client (Claude Desktop, Kiro, Cursor, etc.) with:

- The MCP server's AgentCore Runtime endpoint (from the `<prefix>-<env>-mcp` stack outputs)
- The user's Bearer token: an **ID token issued to the MCP/CLI app client**
  (`McpClientId`), obtained via the same OIDC 3LO + PKCE flow described below

For the MCP/CLI flow specifically, the platform provisions a dedicated public
client with a `localhost:9876/oauth/callback` redirect URI (see the
[Authentication Setup Guide](authentication-setup.md)) so IDE integrations can
complete the PKCE login without a server-side secret.

The tool calls of one MCP session share one warm Context Manager session, so
only the first call pays the start-up cost. That session keeps the runtime
version it started on, so after deploying the serve stack, reconnect the MCP
client (start a new MCP session) to test the new version.

### Which token to send

| You call | Send | Read the client ID from |
|---|---|---|
| The MCP server | ID token from the MCP/CLI client | `McpClientId` (auth stack output), or SSM `/<prefix>/mcp-client-id` |
| The REST API | ID token from the web app client | `UserPoolClientId`, or SSM `/<prefix>/userpool-client-id` |
| The self-hosted workflow MCP server | ID token from the web app client | `UserPoolClientId`, or SSM `/<prefix>/userpool-client-id` |

The MCP server rejects any other token with HTTP 401, starting with the
first request a client sends. That includes an ID token from the web app
client, and a Cognito access token from either client, because Cognito access
tokens carry no `aud` claim. On a deployment that uses an external OIDC
provider, both interfaces use the same client ID.

The server extracts the Bearer token from each request, and the acting user's
grants determine what the tool can do. Namespace discovery is the exception to
the namespace-scoped MCP Cedar path: `list_namespaces` delegates filtering to
the authoritative namespace-list handler using the direct user's email, groups,
and persisted global roles. Other tools apply their operation-specific
authorization before invoking their backend. A `data-analyst`
grant restricted to certain tables via `tableAllowlist` restricts `query` tool
calls the same way it would restrict a direct API call.

The `query` tool also takes `nameCatalog`, which turns on broader checks of
the names in a question against the labels stored in a graph source; see
[Serve → REST API](serve.md#rest-api).

### Tool results and errors

The seven core MCP tools return matching JSON text and structured content. Successful results include `state: OK` when the backend returned a populated result and `state: EMPTY` when the authorized result is terminally empty. A `query` pinned with `tierOverride` whose tier finds nothing returns `state: EMPTY` with no rows, not an error. For `graph_traversal`, `state` remains `OK` when entities and relationships were found but are withheld because the caller lacks schema-view permissions; `EMPTY` means that nothing was found.

The `query`, `translate_sparql`, `rag_retrieval`, and `graph_traversal` tools each send a started progress notification and client information log before invoking the Context Manager, followed by a finished progress notification and client debug log when the invocation completes, including expected errors. They do not send intermediate progress. Notifications are best effort: a client notification failure does not fail or change the tool result. The request ID shown in each notification is also passed to the Context Manager and recorded in MCP audit logs, so you can use it to correlate client activity with server logs.

### Discovering namespaces

`list_namespaces` is available only to an authenticated direct user with an email claim. A token that explicitly asserts an acting-agent identity is refused with `AUTHENTICATION_REQUIRED`. The result contains only namespaces visible to that user and returns `namespaceId`, `name`, `displayName`, `status`, `language`, `sourceCount`, `createdAt`, and `updatedAt`, paginated with `maxResults` and `nextToken`.

A terminal page with no visible namespaces returns `state: EMPTY`. An empty page with a continuation token is nonterminal. When one or more namespaces are returned, the caller explicitly chooses a `namespaceId` and supplies it to namespace-scoped tools; the server does not rank, select, or switch namespaces automatically. A typical bootstrap sequence is `list_namespaces`, followed by `describe_schema` and then `query` using the chosen namespace ID.

Expected failures set `isError: true` and return a stable code without backend error details:

| Code | Meaning |
|------|---------|
| `AUTHENTICATION_REQUIRED` | The caller's authentication is missing, invalid, or rejected by the Context Manager |
| `NAMESPACE_UNAVAILABLE` | The namespace is missing, forbidden, or returned 403/404 |
| `INVALID_REQUEST` | Caller input is invalid or the Context Manager returned 400 |
| `SERVICE_UNAVAILABLE` | Grant resolution or the Context Manager is temporarily unavailable |
| `INTERNAL_ERROR` | The result is malformed or an unexpected internal failure occurred |

### Metric model tools

Each of these tools calls the same
metric-service operation as the REST route named in
[Metrics](metrics.md#managing-metrics), with the same grants, checks and
refusals, and every one takes the `namespaceId` to act on.

| Tool | What it does | Key parameters | Action required |
|------|--------------|----------------|-----------------|
| `get_metric_catalog` | Lists the entities, segments and metrics the caller may evaluate (GetEvaluateCatalog). Read it before `evaluate_metrics`: a call may name only what it lists. | — | `readMetric` |
| `evaluate_metrics` | Answers a structured metric call (EvaluateMetrics) on a SQL or graph source, or returns the typed refusal without running it. An MCP call may run for up to the metric function's budget (140 seconds by default). | `entity`; `metrics` or `read` (`count` or `members`); optional `segments`, `segmentLogic`, `segmentGroups`, `groupBy`, `filters`, `timeRange`, `maxMembers`, `orderBy`, `limit`, `expectedMetricRevisions`, `timeoutMs` | `readMetric` |
| `validate_metric_model` | Checks governed model documents as an import would, and writes nothing (ImportMetrics with `dryRun: true`). | `dataSourceId`, `documents` (each `{kind, key, document}`); optional `loss`, `replace` | `manageMetric` |
| `import_metric_model` | Imports governed model documents, all or nothing (ImportMetrics). Validate them with `validate_metric_model` first. | Same as `validate_metric_model` | `manageMetric` |
| `list_segments` | Lists the segments the caller may read, with paging. | Optional `maxResults`, `nextToken` | `readMetric` |
| `get_segment` | Reads one segment by its id. | `segmentId` | `readMetric` |
| `delete_segment` | Deletes a segment. Refused while another definition uses it. | `segmentId` | `manageMetric` |
| `delete_metric` | Deletes a metric of any kind by name (DeleteMetric). Refused while another definition uses it. With `view="metrics"`, deletes raw SQL metrics only. | `name`; optional `view` | `manageMetric` |

A model document's `kind` is `dataset`, `relationship`, `entity`, `segment` or
`metric`. Use the source's real table, column, class and property names, as
`describe_schema` reports them. The `manageMetric` tools are refused on a
namespace that is not active, as on the REST API.

### Self-hosted workflow MCP server

The workflow MCP server (`coa-ai/workflow-agents`) is a second MCP server that you run
yourself, on your machine or in your own infrastructure; the deployment does not host it. It
exposes one tool, `run_workflow`: you describe what you want in plain language, and an agent
works it out against the REST API. Today it reports a namespace's status (its sources,
induction jobs and proposals), onboards data sources (register, scan, review tables and keys, approve,
re-scan, delete), runs ontology induction over approved sources, reviews and accepts the resulting
proposal, manages the namespace's ontologies, manages its raw-SQL metrics, manages its rules (draft, review, check against a sample and
publish), and administers namespaces and access (grants and roles).

- It accepts only an **ID token from the web app client**, because it forwards that token on
  every REST call and the REST API accepts only that client. An MCP-client token or an access
  token is refused.
- It holds no credentials: every call runs with the signed-in user's own grants. Mutating
  operations run only when the call names them in `confirm_mutations`, and naming one does not
  grant a permission the user's role lacks.
- It listens on `127.0.0.1` by default. In a container, publish its port to `127.0.0.1` only.
  It accepts only loopback `Host` and `Origin` headers, so a web page cannot reach it through
  DNS rebinding; `SCL_MCP_ALLOWED_HOSTS` adds your own hostname when you serve it under one.

Its safety model is in the [Workflow Agents guide](workflow-agents/guide.md),
running it and troubleshooting in the [runbook](workflow-agents/runbook.md), a
first run in the [tutorial](workflow-agents/tutorial.md), and every tool in the
[tool reference](workflow-agents/reference.md).

## Obtaining a Token (3LO, on behalf of a user)

Agents obtain tokens through the standard Authorization Code flow with PKCE,
the same flow the web app uses. The user authenticates once (interactively),
and the agent uses the resulting tokens to call the API on their behalf.

1. The user completes the OIDC Authorization Code + PKCE login, authorizing the
   agent.
2. The agent exchanges the authorization code for an ID token, access token,
   and refresh token.
3. The agent calls the API with the user's bearer token, refreshing it with the
   refresh token as needed.

In the examples below, `CLIENT_ID` is the MCP/CLI client ID for a token you
send to the MCP server, or the web app client ID for the REST API (see
[Which token to send](#which-token-to-send)), and `id_token` is the token to
send.

```bash
# Example: exchange an authorization code obtained via the 3LO flow
TOKEN=$(curl -s -X POST "https://your-domain.auth.us-east-1.amazoncognito.com/oauth2/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=authorization_code&client_id=CLIENT_ID&code=AUTH_CODE&redirect_uri=REDIRECT_URI&code_verifier=PKCE_VERIFIER" \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['id_token'])")
```

When the token nears expiry, refresh it instead of re-prompting the user:

```bash
TOKEN=$(curl -s -X POST "https://your-domain.auth.us-east-1.amazoncognito.com/oauth2/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=refresh_token&client_id=CLIENT_ID&refresh_token=REFRESH_TOKEN" \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['id_token'])")
```

## Granting Access

Because an agent acts on behalf of a user, you do **not** grant access to the
agent itself — you grant access to the user (or an IdP group the user belongs
to), via `POST /namespaces/{namespaceId}/grants` — see **CreateGrant** in the
[API Reference](#/api-reference) and the
[Role & Permission Management Guide](role-permission-management.md) for
assigning roles.

For restricted access (the user — and therefore the agent — can only query
specific tables), add `tableAllowlist` / `allowedMetrics` to the same grant
request.

### Schema visibility

Most MCP tools need an operation-specific Cedar action, and several return less to a caller
without schema rights, exactly as the REST API does. `list_namespaces` instead delegates visibility filtering to the authoritative namespace-list handler:

| Tool | Action required | Without `viewSource` / `viewOntology` |
|------|-----------------|----------------------------------------|
| `list_namespaces` | Authoritative namespace-list filtering for the authenticated direct user; no namespace-scoped MCP Cedar action | Not applicable; results contain namespace summaries rather than source or ontology schema |
| `list_metrics` | `readMetric` (as `GET /namespaces/{id}/metrics`) | Metrics are listed, but each metric's SQL `expression` and `sourceTable` are empty and `ontologyConcepts` is omitted |
| `get_metric` | `readMetric` | As `list_metrics`: `expression` and `sourceTable` empty without `viewSource`, `ontologyConcepts` omitted without `viewOntology` |
| `create_metric` | `manageMetric` | Unchanged: it returns the definition you sent |
| `update_metric` | `manageMetric` | The updated metric is returned as `get_metric` would return it, so stored fields you did not send stay withheld |
| `validate_metric` | `manageMetric` | Unchanged: it returns only warnings |
| `compile_metrics` | `readMetric` | Succeeds, but `query` is left out: SQL needs `viewSource`, SPARQL `viewOntology` |
| `get_metric_catalog` | `readMetric` | Ids, names, parameters, presets, entities and filter fields stay; SQL statements, datasets and table columns are withheld without `viewSource`, SPARQL statements, graph fields and ontology concepts without `viewOntology` |
| `evaluate_metrics` | `readMetric` | The answer is returned, but `query` is left out: SQL needs `viewSource`, SPARQL `viewOntology` |
| `list_segments`, `get_segment` | `readMetric` | Unchanged: a segment is described by its id, name, entity, parameters and presets, never its SQL or SPARQL |
| `validate_metric_model`, `import_metric_model`, `delete_segment`, `delete_metric` | `manageMetric` | Unchanged |
| `describe_schema` | `viewOntology` | Denied (`isError: true`) |
| `query` | `query` | Results only: no compiled SQL or generated SPARQL, no table lists, no graph context, no trace step details. A caller who holds the rights gets the SQL (with `viewSource`) and SPARQL (with `viewOntology`) by default; `includeDebugInfo: false` leaves both out |
| `translate_sparql` | `query` | Succeeds, but `sparqlQuery` is an empty string |
| `rag_retrieval` | `searchDocuments` | Unchanged |
| `graph_traversal` | `traverseGraph` | Succeeds with `state: OK`, but `entities` and `relationships` are empty lists |

A `data-analyst` holds neither schema right, so an agent acting for one gets
results without schema.

The `query` tool's `includeDebugInfo` parameter defaults to `true`, as in the
Playground, so an agent acting for a user who holds `viewSource` or
`viewOntology` receives the generated SQL and SPARQL without asking. Those
include table, column and ontology names, and they enter the agent's context
and can be repeated to anyone the agent talks to. If that is not wanted, have
the agent send `includeDebugInfo: false`, or grant the user a role without
those rights. The REST API defaults the same parameter to `false`. An empty field therefore does not always mean "nothing
found"; it can mean the field was withheld. `translate_sparql` also returns an
empty `sparqlQuery` (with confidence 0 and `state: OK`) when the question could
not be translated into SPARQL against the namespace's ontology, whatever the
caller's rights. If the server cannot evaluate
authorization (for example, its roles table is not configured), tool calls fail
with `SERVICE_UNAVAILABLE` rather than running.

## Making API Calls (Direct REST, without MCP)

For agents or scripts not using an MCP client, call the REST API directly
with the user's bearer token — see the [API Reference](#/api-reference) for
every available endpoint (metrics, sources, ontologies, grants under the
Control Plane API; `Query` and the other runtime operations under the Data
Layer API).

## Auditing Agent Actions

All agent calls — MCP tool invocations and direct REST calls alike — pass
through the same authorizer as direct human access. Because the agent acts
on behalf of a user, the audited `principalId` is the acting user's identity.
The authorizer logs every decision with:

- `principalId` — the acting user's identity
- `effect` — Allow/Deny
- `globalRoles` / resource roles

Query CloudWatch Logs Insights:

```
fields @timestamp, principalId, effect, resource
| filter principalId = "alice@company.com"
| sort @timestamp desc
| limit 50
```

For data-level access auditing (which tables/columns were queried), check the
context-manager logs which record SQL Firewall decisions.

## Best Practices

| Practice | Rationale |
|----------|-----------|
| Scope grants to the acting user | The agent inherits exactly the user's permissions — keep them least-privilege |
| Apply `tableAllowlist` on grants | Agents rarely need every table the user can otherwise reach |
| Refresh tokens instead of re-prompting | Use the refresh token for long-running workflows |
| Monitor DLQs and error rates | Agent failures are silent without monitoring |
| Grant to Groups when possible | Manage access via IdP group membership |
| Send `allowClarification: false` when no person can answer | A routed request (the default) may answer an ambiguous question with a follow-up (`result.clarification`) instead of an answer; a pinned request (`mode: "deep-reasoning"`, `tierOverride` or `startTier`) never does. An agent that can choose a meaning itself replies with `answersClarification`; one that cannot opts out and gets the most likely meaning. See [Follow-up questions](serve.md#follow-up-questions) |
| Phrase questions the way Tier 1 reads them | A question that names a saved segment or metric the way the catalog does is answered exactly (`tier: 1`); others go to model-written tiers. See [Asking Questions](asking-questions.md) for the forms that work, the ones to avoid, and how to read the answer |
| Start a session, then pass back `sessionId` to continue it | A `query` call is stateless by default: nothing of it is stored and its `sessionId` is null. Set `startSession: true` on the first question of a conversation you will follow up on; its result carries a `sessionId`. Send that value as the `sessionId` argument on each follow-up and the server resolves it ("What about Fresno County?") against the earlier turns. A follow-up sent without it is answered as a standalone question. A session belongs to the user the token represents |

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `401` on API call | Token expired or malformed | Refresh the user's token; verify the issuer/`authority` |
| `403` on API call | The acting user has no grant | Create a grant for the user's principal ID |
| Token expires mid-workflow | No refresh handling | Use the refresh token to renew the user's token |
| Agent can authenticate but queries return empty | Data-level restrictions too narrow | Check `tableAllowlist` and `allowedMetrics` on the user's grant |
| MCP tool returns `CM 409` (session operation in progress) | Many parallel tool calls on a new MCP session while its Context Manager session is still starting; the server's retries (about 4 s) ran out | Retry the call; it succeeds once the session is warm |
