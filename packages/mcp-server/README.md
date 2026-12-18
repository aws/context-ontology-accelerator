# MCP Server

- **Status**: In Progress

## Overview

Exposes seven core MCP tools and thirteen metric tools via Streamable HTTP on
AgentCore Runtime (`--protocol MCP`, port 8000).

**Architecture**: Thin protocol adapter on a separate AgentCore Runtime.
- Discovery tools (`list_namespaces`, `list_metrics`, and `describe_schema`) invoke backend Lambdas directly via `lambda:InvokeFunction`
- Metric tools (authoring, model import and validation, catalog, segments, evaluation and deletion) invoke the
  metric-service Lambda directly the same way, with the REST operation's own method, path and body
- Execution tools (query, translate_sparql, rag_retrieval, graph_traversal) delegate to the Context Manager via its AgentCore HTTP invocations endpoint
- MCP server handles: MCP protocol framing, JWT extraction, pre-auth (Cedar), audit logging
- Context Manager handles: orchestration, data access (Neptune, Athena, OpenSearch, Bedrock)

The MCP server does NOT run the orchestrator in-process. It has minimal direct data access.
Needs DynamoDB (role resolution), Lambda invoke (discovery), and HTTPS egress (to invoke the CM).

## Tools

| Tool | Category | Description |
|------|----------|-------------|
| `list_namespaces` | Discovery | List namespaces visible to the authenticated direct user, paginated with `maxResults` and `nextToken`; explicit acting-agent assertions are refused |
| `list_metrics` | Discovery | List readable metric definitions of every kind: `models` (every kind, `kind` is `raw`, `fragment` or `aggregate`) and `metrics` (raw SQL); `view="models"` or `view="metrics"` for one member |
| `describe_schema` | Discovery | Describe ontology classes, properties, and data source tables |
| `query` | Execution | End-to-end NL query with tiered resolution |
| `translate_sparql` | Execution | Translate NL to SPARQL using the published ontology |
| `rag_retrieval` | Execution | Retrieve semantically similar document chunks |
| `graph_traversal` | Execution | Traverse the semantic graph for entity relationships |
| `get_metric` | Metrics | Get one metric definition of any kind as `model`, with `metric` (its SQL) beside it for a raw SQL metric |
| `validate_metric` | Metrics | Validate a metric definition without saving it |
| `create_metric` | Metrics (writes, opt-in) | Create a metric definition |
| `update_metric` | Metrics (writes, opt-in) | Replace a metric definition; turns a fragment metric into raw SQL only with `convertToRawSql=true` |
| `compile_metrics` | Metrics | Show the SQL or SPARQL a metric call runs without executing it |
| `get_metric_catalog` | Metrics | Read visible model entities, segments, metrics and schema |
| `evaluate_metrics` | Metrics | Answer a structured SQL or Graph call under current grants |
| `validate_metric_model` | Metrics | Validate inline model documents through `ImportMetrics` with `dryRun=true` |
| `import_metric_model` | Metrics (writes, opt-in) | Atomically import inline model documents through `ImportMetrics` |
| `list_segments` | Metrics | List readable segments with optional paging |
| `get_segment` | Metrics | Read a segment by stable id |
| `delete_segment` | Metrics (writes, opt-in) | Delete a segment subject to grants and reference checks |
| `delete_metric` | Metrics (writes, opt-in) | Delete a metric of any kind by name; `view="metrics"` deletes raw SQL metrics only |

The tools marked opt-in are registered only on a deployment that sets `mcp_metric_write_tools` (CDK context or the
Terraform `mcp` root's variable; `SCL_MCP_METRIC_WRITE_TOOLS=true` for `scripts/deploy.sh`), which puts
`MCP_METRIC_WRITE_TOOLS_ENABLED=true` on the runtime. Without it the server lists the other 15 tools only. For a local
run, export `MCP_METRIC_WRITE_TOOLS_ENABLED=true` before starting the server. See
[Deploying: MCP metric write tools](../../external-docs/content/deploying.md#mcp-metric-write-tools).

See
[Tool results and errors](../../external-docs/content/agent-access.md#tool-results-and-errors) for the core tools'
`OK`/`EMPTY` states and stable semantic error codes. Every metric call requires an authenticated identity.

Each metric tool takes the input keys of its Smithy operation (`GetMetric`, `ValidateMetric`, `CreateMetric`,
`UpdateMetric`, `CompileMetrics`) and returns its output, so the MCP and REST surfaces answer the same input the
same way. An agent authoring a metric reads it with `get_metric`, checks the change with `validate_metric`, then
sends the whole definition to `update_metric` (a replacement, not a patch). For a fragment metric that definition
includes its `fragment`: an `expression` with no `fragment` is refused (`409`, `kind_mismatch`) unless the agent
passes `convertToRawSql=true`, which it should do only when the user asks for the conversion. `compile_metrics` takes the same call
as EvaluateMetrics and returns the statement EvaluateMetrics hands to its query engine, or the refusal it would give.

For model authoring, pass `dataSourceId` and `documents` to `validate_metric_model`, then the same arguments to
`import_metric_model`. Each document is `{kind, key, document}`; supported kinds are dataset, relationship, entity,
segment and metric. SQL models bind datasets to declared source tables. Graph models bind them to imported
ontology classes, use `RDF_IRI` entity identities, and express segments as SPARQL patterns over the source's named graph.
Read actual source schema with `describe_schema` rather than inventing identifiers. The adapters select the
service's inline-document format and preserve its atomic import, dry-run, grant and reference checks.

`get_metric_catalog`, `list_segments` and `get_segment` preserve the caller's independent `viewSource` and
`viewOntology` rights. Model validation, import and deletion require `manageMetric` and an active namespace.

## Running Locally

```bash
# Local startup with auth disabled (needs deployed service backends)
SCL_AUTH_ENABLED=false \
CM_RUNTIME_ARN=arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/your_cm_runtime \
NAMESPACE_API_LAMBDA_ARN=arn:aws:lambda:us-east-1:123456789012:function:coa-dev-namespace-api \
METRIC_SERVICE_LAMBDA_ARN=arn:aws:lambda:us-east-1:123456789012:function:coa-dev-metric-api \
ONTOLOGY_PROXY_LAMBDA_ARN=arn:aws:lambda:us-east-1:123456789012:function:coa-dev-ontology-api-proxy \
  uv run python -m coa_mcp

# Test with MCP Inspector
npx @modelcontextprotocol/inspector uv run python -m coa_mcp
```

The server listens on port 8000 (`SCL_MCP_PORT`), on `127.0.0.1` by default, so it cannot be reached from
another host or from outside a Docker container. Set `SCL_MCP_HOST` to choose the address yourself. The deployed
AgentCore container sets `SCL_MCP_HOST=0.0.0.0`, because AgentCore's ingress and authorizer sit in front of it. If
you run the server from the shared image in Docker locally with authentication on, set `SCL_MCP_MODE=true` and
`SCL_MCP_HOST=0.0.0.0` inside the container and publish the port on loopback only (`-p 127.0.0.1:8000:8000`):
without `SCL_MCP_MODE=true` the image starts Context Manager on 8080 instead. With `SCL_AUTH_ENABLED=false` the
server refuses to start unless `SCL_MCP_HOST` is a loopback address (`127.0.0.1`, `::1` or `localhost`).

Only those three values count: another loopback address, such as `127.0.0.2`, is refused too, so a server without
authentication always runs with FastMCP's `Host` and `Origin` checks (DNS-rebinding protection).

With `SCL_AUTH_ENABLED=false`, there is no authenticated caller. All metric tools,
including `list_metrics`, and `describe_schema` refuse with **403** before contacting a
backend. To exercise them, enable authentication and send a valid bearer token
for a caller with access to the namespace. The `mcp-proxy` bridge described below
authenticates requests as your own identity.

## IDE Integration (Kiro / Claude Desktop)

Connect your IDE to the deployed MCP server using `mcp-proxy` as a stdio-to-streamable-http bridge.

### Prerequisites

- Node.js 18+ (the proxy runs on Node)
- `uvx` installed (`pip install uv`). The proxy spawns `uvx mcp-proxy` internally
- AWS credentials for this account on your default profile (any read-only role that can read SSM)
- Deployed `coa-dev-mcp` stack

### How it works

```
IDE (stdio) --> mcp-proxy (Cognito PKCE + Bearer JWT) --> HTTPS --> AgentCore Runtime --> MCP Server
```

The `packages/mcp-proxy` bridge handles authentication itself, so there is no token
script. On first run it opens a browser for a Cognito PKCE login (no password
stored), caches a refresh token in `~/.scl/tokens.json`, and keeps you signed in
for 30 days. Each request is authenticated as **your own** Cognito identity, so
Cedar grants and the audit log reflect you, not a shared account. It
auto-discovers the runtime ARN, MCP client id, and issuer from SSM under the
deployment's resource prefix (default `/coa`).

### Step 1: Build the proxy

`coa-mcp-proxy` is an in-repo package (not yet published), so build it from a
checkout and use the absolute path to the built entrypoint:

```bash
pnpm install          # from the repo root
cd packages/mcp-proxy
pnpm run build
# use the absolute path printed by:
echo "$PWD/dist/index.js"
```

Without a repo checkout, download the proxy source from the console's MCP Server page instead
(see `packages/mcp-proxy/README.md`).

### Step 2: Configure your IDE

Add to `.kiro/settings/mcp.json` (or Claude Desktop's `claude_desktop_config.json`),
pointing `command` at the `dist/index.js` path from Step 1:

```json
{
  "mcpServers": {
    "coa": {
      "command": "node",
      "args": ["/absolute/path/to/mcp-proxy/dist/index.js"],
      "env": {
        "AWS_REGION": "us-east-1",
        "RESOURCE_PREFIX": "coa"
      },
      "autoApprove": [
        "list_metrics",
        "describe_schema",
        "query",
        "translate_sparql",
        "rag_retrieval",
        "graph_traversal",
        "get_metric",
        "validate_metric",
        "compile_metrics"
      ]
    }
  }
}
```

Claude Code registers the server with one command instead of an edited file:

```bash
claude mcp add coa -- \
  env AWS_REGION=us-east-1 RESOURCE_PREFIX=coa \
  node /absolute/path/to/mcp-proxy/dist/index.js
```

Leave `create_metric`, `update_metric`, `import_metric_model`, `delete_metric` and `delete_segment` out of
`autoApprove`: they change the namespace's definitions, so the IDE should ask before each call. A deployment
registers them only with `mcp_metric_write_tools` on.

Do **not** set `AWS_PROFILE` to a profile you don't have — the proxy uses the
default credential chain, and a bogus profile breaks SSM discovery.

### Step 3: Verify

Reconnect the `coa` server from the IDE's MCP panel (Kiro: Cmd+Shift+P →
"Reconnect MCP Servers"), or just invoke a tool. The first call opens a browser
for the Cognito login; after you sign in, `~/.scl/tokens.json` is written and the
tools become available. Ask the agent to run `list_metrics` for a namespace you
can access. A working setup returns the readable SQL and Graph metrics.

### Token / session lifetime

The PKCE session refreshes silently for 30 days. If it lapses after long
inactivity, the next call reopens the browser login. To force a fresh login,
delete `~/.scl/tokens.json`.

See `packages/mcp-proxy/README.md` for the proxy's full option/override reference.

## Context Manager session affinity

Execution tools invoke the Context Manager with an
`X-Amzn-Bedrock-AgentCore-Runtime-Session-Id` derived from the caller and the
MCP session (`Mcp-Session-Id`), so every tool call of one MCP session reuses one
warm Context Manager microVM instead of cold-starting a new one per call. The id
is a hash: two users never share a Context Manager session, and the MCP session
id is not forwarded verbatim. It only routes the call; the Context Manager's
conversation memory is keyed separately (payload `sessionId`, streaming path
only), so tool calls stay independent requests.

| Variable | Default | Description |
|----------|---------|-------------|
| `SCL_CM_SESSION_SCOPE` | `mcp_session` | `mcp_session`: one Context Manager session per (caller, MCP session). `caller`: one per (caller, namespace), shared across that caller's MCP sessions — use it for clients that open a new MCP session per tool call. The MCP session is read from `Mcp-Session-Id`, else from the inbound `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`; a request with neither uses the `caller` key. |

A Context Manager session keeps answering from the runtime version it started
on until it goes idle (15 minutes by default) or reaches its maximum lifetime,
so after a Context Manager deploy an active MCP session keeps using the previous
version until then. Reconnect the MCP client (a new MCP session) to test a new
version.

A Context Manager session is one microVM, so the parallel tool calls of one MCP
session (or, with `caller`, of every MCP session of that caller on a namespace)
share its CPU and memory instead of each getting a microVM of its own. Warm
calls are much faster than cold ones, but a burst of heavy parallel calls on one
session runs slower than the same calls spread over separate sessions.

Parallel calls on a new MCP session can reach AgentCore while it is still
starting the session's microVM. AgentCore answers those with a
`RetryableConflictException`, which the server retries with backoff (about 4 s in
total) before it fails the tool call with `CM 409`. Retrying the call succeeds
once the session is warm.

## Auth Model

- **Inbound JWT**: Validated by AgentCore Runtime platform, and its signature is verified again here as defense in depth (`coa_mcp/auth/claims.py`).
  Signing keys are cached for 5 minutes; while the IdP's key endpoint is unreachable, an expired key set is
  used for up to an hour more (see "Token Validation" in `packages/control-plane/README.md`). No setting turns this off.
- **Authorization**: Cedar policies evaluated against the **delegating user** (not the agent)
- **Agent identity**: Logged for audit, never used for authorization decisions
- **Profile resolution**: User's grant resolved to `InvokeRequest.profile` before execution
- **Fail closed**: Empty/missing grant = DENY (not unrestricted access)

## Cedar Policy Configuration

Cedar evaluation is wired into the grant resolver. When `ROLES_TABLE_NAME` is set,
the server loads Cedar policies from DynamoDB and evaluates them before tool execution.

### Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `ROLES_TABLE_NAME` | Yes (prod) | DynamoDB table containing Cedar policies per role. When empty, Cedar evaluation is skipped (local dev). |
| `RRM_TABLE_NAME` | Yes (prod) | ResourceRoleMappings table for role resolution. |
| `NAMESPACES_TABLE_NAME` | Yes (prod) | Namespaces table. A metric write tool reads the namespace's status so writes are refused while it is not ACTIVE, as on the REST API. When unset, write tools are refused. |
| `NAMESPACE_API_LAMBDA_ARN` | Yes (`list_namespaces`) | Namespace API Lambda invoked for authoritative direct-user visibility filtering and pagination. The MCP stack sets it from the `/namespace/api-fn-arn` SSM parameter. |
| `AWS_REGION` | Yes | AWS region for DynamoDB access. |

### Tool to Cedar Action Mapping

| MCP Tool | Cedar Action | Required Role |
|----------|-------------|---------------|
| `list_namespaces` | Delegated to the namespace API `ListNamespaces` handler using direct-user identity and resolved global roles; no namespace-scoped MCP Cedar action | Authenticated direct user with an email claim; explicit acting-agent assertions are refused |
| `list_metrics` | `readMetric` (on `Metric`) | data-analyst, data-steward, namespace-owner |
| `describe_schema` | `viewNamespace` | data-analyst, data-steward, namespace-owner |
| `query` | `query` | data-analyst, data-steward, namespace-owner |
| `translate_sparql` | `query` | data-analyst, data-steward, namespace-owner |
| `rag_retrieval` | `searchDocuments` | data-analyst, data-steward, namespace-owner |
| `graph_traversal` | `viewNamespace` | data-analyst, data-steward, namespace-owner |
| `get_metric` | `readMetric` | data-analyst, data-steward, namespace-maintainer, namespace-owner |
| `compile_metrics` | `readMetric` | data-analyst, data-steward, namespace-maintainer, namespace-owner |
| `validate_metric` | `manageMetric` | data-steward, namespace-maintainer, namespace-owner |
| `create_metric` | `manageMetric` | data-steward, namespace-maintainer, namespace-owner |
| `update_metric` | `manageMetric` | data-steward, namespace-maintainer, namespace-owner |
| `get_metric_catalog`, `evaluate_metrics`, `list_segments`, `get_segment` | `readMetric` | data-analyst, data-steward, namespace-maintainer, namespace-owner |
| `validate_metric_model`, `import_metric_model`, `delete_segment`, `delete_metric` | `manageMetric` | data-steward, namespace-maintainer, namespace-owner |

The metric tools use the REST API's action and resource type for the same operation (Cedar resource type
`Metric`). Like the REST API, `manageMetric` tools are refused on a namespace that is not ACTIVE.

The Playground/SSE path (context-manager) does not pass `cedar_action`, so Cedar evaluation does not apply to it. Namespace discovery is also an explicit exception: `list_namespaces` delegates visibility filtering to the namespace API's `ListNamespaces` handler using direct-user identity and persisted global roles. Other MCP tools pass a Cedar action, and if `ROLES_TABLE_NAME` is unset the call is denied (fail closed).

The MCP role invokes the exact namespace API Lambda ARN, following the existing internal service-router pattern. That Lambda serves other namespace routes as well; IAM does not restrict the invocation event to `GET /namespaces`. Normal MCP callers cannot select the Lambda, route, method, or authorizer context.

For Cedar policy syntax and schema, see `libs/common/src/coa_authorization/seed/`.

## Integration Tests

Integration tests validate the MCP server against a live deployed AgentCore Runtime.

### Prerequisites

- Deployed `coa-dev-mcp` stack (CDK)
- AWS credentials that can reach the integ Cognito user (the suite signs it in automatically)
- Network access to the AgentCore endpoint

### Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `MCP_RUNTIME_ARN` | No (resolved from SSM when unset) | Deployed MCP AgentCore Runtime ARN (from `coa-dev-mcp` stack outputs) |
| `INTEG_SECRET_ARN` | No (auto-provisioned when unset) | Secrets Manager secret holding the integ test user's credentials. The suite signs that user in through the MCP/CLI client (`/<prefix>/mcp-client-id`), the only client the MCP runtime accepts, and through the web app client for the rejection test |
| `MCP_NO_ACCESS_TOKEN` | No | ID token from the MCP/CLI client (`/<prefix>/mcp-client-id`) for a user WITHOUT namespace grants (for authz denial tests; skipped if unset) |
| `INTEG_NAMESPACE_ID` | No | Namespace to test against; when unset the shared integ namespace is found or created |
| `AWS_REGION` | No | Defaults to `us-east-1` |

### Running

```bash
export MCP_RUNTIME_ARN="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/..."
export INTEG_SECRET_ARN="arn:aws:secretsmanager:us-east-1:123456789012:secret:..."
export INTEG_NAMESPACE_ID="550e8400-..."  # optional
export MCP_NO_ACCESS_TOKEN="eyJ..."  # optional

uv run pytest packages/mcp-server/tests/integ -m integ -v --tb=short
```
