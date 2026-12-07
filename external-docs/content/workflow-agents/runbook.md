# Workflow Agents Runbook

How to run the [Workflow Agents](guide.md) server, for yourself or for a team,
and how to recover when a run leaves a change half applied. Each procedure
names the setting or log event it uses. Log events are described in
[What the server logs](guide.md#what-the-server-logs), and every tool and result
key in the [tool reference](reference.md).

The server keeps no state that outlives a run except files on its own disk:
the review files in `SCL_REVIEW_DIR`, and the ontology downloads and metric
exports callers asked for. Everything else (sources, proposals, ontologies,
metrics, rules, grants) lives in COA, so restarting or replacing the server
loses only the runs in flight and any of those files you do not keep.

## Run it locally

You need a checkout of the repository, `uv`, a role in the namespace you want
to work in, and AWS credentials that can call Bedrock.

1. Read the deployment's settings (`<prefix>` and `<env>` are the deployment's
   `resource_prefix` and environment name):

    ```bash
    export AWS_REGION=<the deployment's region>
    export SCL_API_ENDPOINT=$(aws cloudformation describe-stacks --stack-name <prefix>-<env>-api --query "Stacks[0].Outputs[?OutputKey=='ApiEndpoint'].OutputValue" --output text)
    POOL=$(aws ssm get-parameter --name /<prefix>/userpool-id --query Parameter.Value --output text)
    export JWT_ISSUER_URL="https://cognito-idp.${AWS_REGION}.amazonaws.com/${POOL}"
    export JWT_CLIENT_ID=$(aws ssm get-parameter --name /<prefix>/userpool-client-id --query Parameter.Value --output text)
    ```

    On a deployment that serves the API under a custom domain, set
    `SCL_API_ENDPOINT` to that domain's URL instead. On a deployment that signs
    in through your own identity provider, set `JWT_ISSUER_URL` to its issuer
    and `JWT_CLIENT_ID` to its single client.

2. Start the server. It serves `http://127.0.0.1:8000/mcp`:

    ```bash
    uv sync --all-packages
    uv run python -m coa_workflow_agents
    ```

3. Get a web-client ID token and connect a client (see
   [Connecting a client](guide.md#connecting-a-client)). The token script needs
   `COA_DOMAIN` and `COA_WEB_CLIENT_ID` set and a sign-in; the
   "Quick Start" of `coa-ai/skills/control-plane/SKILL.md` sets both. The
   web client's local sign-in redirect is registered only on `dev`
   deployments, so add it to the web client first on any other (see
   [Authentication Setup](../authentication-setup.md)).

    ```bash
    python3 coa-ai/skills/control-plane/scripts/coa_login.py login --client web   # first time, then every 12 hours
    TOKEN=$(python3 coa-ai/skills/control-plane/scripts/coa_login.py token --client web)
    ```

## Run it in a container

The repository has a container build for the server:

```bash
docker build -f coa-ai/workflow-agents/Dockerfile -t coa-workflow-agents .
mkdir -p coa-reviews
docker run --env-file workflow-agents.env --user "$(id -u):$(id -g)" \
  -v "$PWD/coa-reviews:/work/coa-reviews" -p 127.0.0.1:8000:8000 coa-workflow-agents
```

The image is built for `linux/arm64`. Its working directory is `/work`, which
only the image's own user can write. Ask for ontology downloads and metric
exports under the mounted `coa-reviews/`: elsewhere a run with `--user` cannot
write them, and one without `--user` leaves them in the container. Mount a
directory of documents to upload beneath `/work`, read-only (for example
`-v "$PWD/docs:/work/docs:ro"`).

Inside the container the server listens on every interface, so the published
port is the boundary: publish it to `127.0.0.1`, or put a TLS proxy in front of
it as in [Run it behind a TLS proxy](#run-it-behind-a-tls-proxy).

### Settings

The server reads these from the environment at start-up. A missing required
setting stops it, and the `server_config_missing` log event names the variables.

| Variable | Purpose | Default |
|---|---|---|
| `SCL_API_ENDPOINT` | Base URL of the COA REST API | required |
| `JWT_ISSUER_URL` | Issuer every caller token must carry | required |
| `JWT_CLIENT_ID` | The only accepted token audience: the web app client | required |
| `AWS_REGION` | Region for Bedrock | `AWS_DEFAULT_REGION`, else `us-east-1` |
| `GROUP_CLAIM_NAME` | Group claim on a non-Cognito identity provider | `groups` |
| `SCL_MCP_HOST`, `SCL_MCP_PORT` | Listen address and port | `127.0.0.1`, `8000` |
| `SCL_MCP_ALLOWED_HOSTS` | Extra `Host` values to accept (`name`, `name:port` or `name:*`) | empty: loopback only |
| `SCL_ALLOW_CORS_ORIGINS` | Exact loopback browser origins allowed cross-origin, for a local browser client | empty: no CORS |
| `SCL_RUN_DEADLINE_S` | Run deadline in seconds; a hung call fails 120 s later | `3300` |
| `SCL_REVIEW_DIR` | Where the review tools write and read review files (the last directory is created with mode 0700, each file with 0600) | `coa-reviews` |
| `SCL_BEDROCK_MODEL_ID` | Bedrock model or inference profile | the Strands default model |
| `SCL_BEDROCK_TEMPERATURE` | Model temperature | not sent |
| `SCL_GUARDRAIL_ID`, `SCL_GUARDRAIL_VERSION` | A Bedrock guardrail of your own on every model call | none; version defaults to `DRAFT` |
| `LOG_LEVEL` | `DEBUG` to `CRITICAL` | `INFO` |

### AWS permissions

The server's AWS identity needs Bedrock access in `AWS_REGION` for the model
(and the inference profile, if you set one): `bedrock:InvokeModel` and
`bedrock:InvokeModelWithResponseStream`, plus `bedrock:ApplyGuardrail` when you
set a guardrail. Pass the credentials with `-e AWS_ACCESS_KEY_ID ...`, or run
the container where an instance or task role provides them. Do not put them in
the env file you share. The server needs no other AWS permission: it reaches
COA only through its REST API, with the caller's token.

## Start and check the server

1. Set the required settings (`SCL_API_ENDPOINT`, `JWT_ISSUER_URL`,
   `JWT_CLIENT_ID`) and AWS credentials that can call Bedrock in `AWS_REGION`
   (see [Run it locally](#run-it-locally) and
   [AWS permissions](#aws-permissions)).
2. Start the server, or the container.
3. Read the first log line. `coa_workflow_agents_server_starting` lists the
   host, port, allowed hosts, CORS origins and the mutating tool names this
   build knows. `server_config_missing` instead names the missing variables,
   and the process exits.
4. Check that it answers. An MCP `initialize` request needs no token and
   reaches no other service:

    ```bash
    curl -s -X POST http://127.0.0.1:8000/mcp \
      -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
      -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
    ```

    A healthy server answers HTTP 200 with `"serverInfo":{"name":"coa-workflow-agents",...}`.
    This proves the server is up, not that COA or Bedrock is reachable: a first
    real call (for example "Is COA healthy?") checks both.

## Upgrade the server

1. Pull the new release and rebuild (`uv sync --all-packages`, or
   `docker build -f coa-ai/workflow-agents/Dockerfile ...`).
2. Wait for the runs in flight to end, or accept that they stop. A call's reply
   ends by `SCL_RUN_DEADLINE_S` (default 3300 seconds) plus 120 seconds, but the
   run's thread can still be writing a change the call authorized after that.
   Before you restart, wait until each run has logged `run_workflow_completed`,
   `run_workflow_failed` or `run_workflow_timed_out`, or read the state it was
   changing. A restart ends every run in flight and every client session;
   clients reconnect.
   Nothing in COA is cancelled: a job a stopped run started keeps running, and
   a later read-only call can find it (see
   [A run was cut off](#a-run-was-cut-off)).
3. Start the new server and check it as above. Compare the
   `mutating_tools` list in `coa_workflow_agents_server_starting` with the
   previous one: a client configuration or saved prompt that names a tool the
   new build does not have now fails with
   `confirm_mutations names unknown mutating tool(s)`.

## Refresh a caller's token

The server never refreshes a token. Each call carries the caller's web-client
ID token, and the run's deadline is cut to a minute before it expires.

1. A call refused with `expires within a minute`, or a run that ends early with
   `still_running`, needs a fresh token.
2. The caller runs
   `python3 coa-ai/skills/control-plane/scripts/coa_login.py token --client web`.
   The cached refresh token is good for 12 hours by default (the web client's
   refresh-token lifetime), after which the caller signs in again with
   `coa_login.py login --client web`.
3. Update the token in the client's `Authorization` header and reconnect.

## Read a run's logs

Every log line is one JSON object. Every event except the start-up and
rejected-call events carries the run's `run_id`, which the client sees in the
first progress message (`run <run_id>`).

1. Find the run: filter on `run_id`, or on `run_workflow_started` with the
   caller's `namespace_id`.
2. Read its outcome: `run_workflow_completed` (with `outcome` and
   `duration_s`), `run_workflow_failed` (the error type only),
   `run_workflow_timed_out`, or nothing yet if it is still running.
3. Read what it did: one `sub_agent_call_completed` per sub-agent hand-off, one
   `tool_call_completed` per tool call (`agent`, `tool`, `outcome`), and
   `coa_api_error` for each failed COA call (method, route, status).
4. Look for the events an operator acts on:
   - `mutating_tool_denied`: a tool was refused because the call did not name
     it. Expected when a caller asked for a preview only.
   - `tool_still_running` or `run_deadline_reached`: a wait was cut short. The
     event names only the tool or operation; the job id is in the reply. See
     [A run was cut off](#a-run-was-cut-off).
   - `grant_write_busy`: a grant change answered `busy`; see
     [`busy`](#busy).
   - `review_apply_partial`: a review file was applied only in part; see
     [A review file applied in part](#a-review-file-applied-in-part).
   - `JWT validation failed`, `Failed to fetch JWKS`: a token check failed, or
     the issuer's keys could not be fetched (check `JWT_ISSUER_URL` and the
     network path to it).

The logs never carry tokens, instructions, replies, tool arguments or COA's
response bodies, so a run's content cannot be read back from them.

## Track cost

1. Read `run_token_usage` for each run: input, output and total tokens, the
   cache reads and writes, and the agents that ran. Multiply by the Bedrock
   price of the model in `SCL_BEDROCK_MODEL_ID`.
2. Expect each turn of each agent to be one model call, so a run that goes
   through several sub-agents makes many.
3. Some tools also start billable work in COA, outside these token counts:
   `start_induction`, `infer_constraints`, `draft_rule`, `infer_rules`,
   `import_rules` for a document, `create_document_source` (the ingestion), and
   `create_source` and `rescan_source` while AI metadata enrichment is on (the
   default). An induction can run for tens of minutes.

## Bedrock quota and throttling

1. A run that runs much slower than usual, or fails with
   `Workflow failed (ModelThrottledException)`, has hit the Bedrock quota of the
   server's identity for the model in `AWS_REGION`. The model client retries a
   throttled call with a back-off before it gives up, which is why it slows
   first.
2. Check the quotas for that model (tokens and requests per minute) in Service
   Quotas, and how many runs were in flight (`run_workflow_started` without an
   outcome yet).
3. Wait and send the call again, run fewer calls at once, ask for a higher
   quota, or set `SCL_BEDROCK_MODEL_ID` to a cross-Region inference profile.
   The failed run's COA changes stand: read the state before repeating a step.

## A run was cut off

A wait ends at the run's deadline (`SCL_RUN_DEADLINE_S`, or the token's expiry
less a minute), when the client gives up, or on `Workflow timed out`. The COA
job keeps running. How a caller resumes is in
[Long runs, progress and resume](guide.md#long-runs-progress-and-resume); what
an operator adds:

1. The reply names the operation and the job or resource id. The
   `tool_still_running` log event names only the tool, never the id, so ask the
   caller for the reply.
2. Do not start the same operation again. An induction is refused while the
   first one runs, and a repeated import or publish does the work twice.
3. After a client timeout or `Workflow timed out`, only the reply ended: the
   run's thread can still make the changes the call authorized. Wait for its
   outcome event (see [Read a run's logs](#read-a-runs-logs)) before anyone
   re-issues a change.

## Back up and clear the review directory

The review tools write one JSON file per source or table to `SCL_REVIEW_DIR`
(default `coa-reviews` under the working directory; see
[What stays on disk?](guide.md#before-you-run-this-in-your-organization)
for its permissions). A file holds the
source's table, column and key metadata as last dumped, and the caller's edits.

1. Back up the directory before an upgrade if callers have edits they have not
   applied yet.
2. A file is no longer needed once its source is approved or deleted. Remove it
   then: it can hold column descriptions and other catalog text.
3. Keep the directory on storage only the server's user can read, and in the
   container on the mounted `coa-reviews/` volume, so the files survive a
   container replacement.

## Rotate the guardrail

The server reads `SCL_GUARDRAIL_ID` and `SCL_GUARDRAIL_VERSION` at start-up and
applies the guardrail to every model call.

1. Publish the new guardrail version in Bedrock (`DRAFT` is the default when no
   version is set; pin a numbered version in production).
2. Set `SCL_GUARDRAIL_VERSION` (and `SCL_GUARDRAIL_ID`, for a new guardrail).
3. Restart the server as in [Upgrade the server](#upgrade-the-server). The
   server's identity needs `bedrock:ApplyGuardrail` on the new guardrail.

## Run it behind a TLS proxy

The server speaks plain HTTP. It checks the caller's token on every
`run_workflow` call, but opening an MCP session and listing the tools need no
token, so the proxy is what decides who can reach it.

1. Put a TLS-terminating proxy that authenticates every request in front of
   it, and publish the server's port to the proxy only (in the container,
   publish it to `127.0.0.1`).
2. Forward each caller's COA ID token unchanged in the `Authorization`
   header: `run_workflow` checks it and sends it to COA, so a proxy that strips
   the header, or uses it for its own credentials, breaks every run.
   Authenticate callers to the proxy some other way, for example with mutual
   TLS or a separate header.
3. Add the hostname the proxy serves under to `SCL_MCP_ALLOWED_HOSTS` (`name`,
   `name:port` or `name:*`). Any other `Host` header is refused.
4. Do not expect a browser page served from the proxy's hostname to work:
   `Origin` stays loopback-only, and `SCL_ALLOW_CORS_ORIGINS` accepts loopback
   origins only.
5. Raise the proxy's request timeout to at least an hour, as for a client.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `Missing Authorization header` | The client sent no bearer token | Add the `Authorization` header |
| `audience mismatch`, or `only an ID token` | A token from the MCP app client, or an access token | Fetch an ID token with `--client web` |
| `expires within a minute` | The token is about to expire | Fetch a fresh token and reconnect |
| `namespace_id must be a COA namespace id` | Not a lowercase UUID v4 | Copy the id from the namespace's page |
| Reply says an operation "was not authorized by this call" | The mutating tool is missing from `confirm_mutations` (a preview counts, and so does `dry_run_rules`) | Call again with that exact name |
| A step is denied for your role | Your grants in the namespace do not allow it | Ask a namespace owner for a suitable role |
| A delete, grant or publish answers `confirmation` | The code is missing, or the target changed since the preview | Preview again and use the new code |
| A publish answers `remove_all_rules` | No active rule has a definition, so it would remove every applied rule | Ask to remove all rules only if you mean to |
| An edit answers `rule_changed` | Someone changed the rule after the agent read it; nothing was saved | Ask again: the agent reads the rule and repeats the change |
| A grant revoke or change answers `busy` | Another grant change in this server held the lock for a minute | Read the namespace's grants, then send it again |
| A grant change, namespace delete or bulk metric delete answers `partial` | The change stopped half way | Follow [Recovering from a partial outcome](#recovering-from-a-partial-outcome) |
| Induction refuses to start | An induction is running, or a proposal of the same kind (database or documents) is still open | Wait for the job, or accept, reject or cancel the proposal |
| Source is `SCAN_FAILED` | Discovery failed, often network reachability | Ask why, fix the cause, then re-scan the same source |
| The server stops at start-up | A required setting is missing | Read the `server_config_missing` event and set the variables |
| The browser page cannot reach the server | The page's origin is not in `SCL_ALLOW_CORS_ORIGINS` | Set it to the exact `http://127.0.0.1:<port>` origin |
| The client times out mid-run | Client timeout shorter than the run | Only the reply ended. Check status read-only, then raise the timeout |
| Reply is `Workflow failed (<ErrorType>)` | A step raised an error; only its type is returned | Check state read-only, read the server log by `run_id`, retry the step |
| The client ran `run_workflow` without asking | It is on an auto-approve list | Remove it from the list |
## Recovering from a partial outcome

Some tools report a change that stopped half way. Each result says what it
could read afterwards. Act on what COA holds now, never on what the call
intended. Each step below is a request to `run_workflow`; a read needs no
`confirm_mutations`.

### `change_grant` answers `partial`

`change_grant` revokes the grant and creates it again with the new
restrictions. `partial` means the revoke happened (or may have) and the create
did not finish.

1. Read `restored` and `current` in the result.
   - `restored: true`: the grant was re-created with its old restrictions;
     the change did not happen. Preview the change again.
   - `restored: false` with `current: null`: COA refused every create, so the
     principal has no grant of that role now. Re-create `previous` with
     `grant_role` (preview, then apply).
   - `restored: false` with `current` set: someone granted the role again
     meanwhile, with other restrictions. Compare `current` with `previous`, and
     if the grant should differ, preview the change again.
   - `restored: null`: the outcome is unknown. Go to step 2.
2. Ask "list the grants for `<principal>`" and compare with `previous`.
3. If the grant is missing, re-create it with `grant_role`. If it is present,
   preview the change again. A caller who was the last owner of the namespace
   and lost the grant needs a platform admin to grant it back.

### `delete_namespace` answers `partial`, or `confirmed: false`

- `partial` means this call archived the namespace and the delete call then
  failed (COA may still have accepted it). The result's `status` and `note` say
  what COA reported afterwards. If it is `ARCHIVED` or `DELETE_FAILED`, preview
  and apply the delete again; if it is `DELETING`, preview and apply again to
  follow it to the end; if it is `null` (the status could not be read), ask
  "show this namespace" before retrying, and a platform admin if that is
  refused.
- `confirmed: false` (with `deleted: null`) means COA refused the read
  afterwards with 403, most likely because the delete removed the caller's own
  access. A platform admin can confirm whether it is gone, still deleting or
  `DELETE_FAILED`.

### `delete_metrics` answers `partial`

The bulk delete failed part way. `unconfirmed` lists names that may or may not
be deleted. For a delete by name, `deleted` counts the earlier chunks, which
are gone; a filter or all-metrics delete has no `deleted` count, and every
selected name is `unconfirmed`.

1. Run a fresh `delete_metrics` preview with the same selection: it lists what
   remains.
2. Apply that preview with its new code to delete the rest.

### An import or a long wait was cut short

`import_metrics_osi`, `infer_rules`, `import_rules`, `dry_run_rules`,
`start_induction` and the source and ontology waits can end with a still-running
result while COA carries on.

1. Ask for the job's status read-only, by the job id in the reply
   ("get the status of import job `<jobId>`").
2. Repeat until it completes or fails. A completed metrics import can still
   list errors for metrics it skipped; a completed rules import leaves its rules
   `pending_review`.
3. Repeat the import only after the first one has failed: an OSI import
   overwrites metrics with the same name.

### `busy`

A grant revoke or `change_grant` waited a minute for another grant change in
the same server (`grant_write_busy` in the log) and changed nothing.

1. Ask "list the grants" to see the other change's effect.
2. Preview again and apply with the new code.

### A review file applied in part

`apply_source_review` or `apply_table_review` validates the whole file first,
then writes to COA. The writes are not one transaction: a COA failure part way
answers `partial` with the `applied` edits, leaves those written, and logs
`review_apply_partial` with `applied_count`.

1. Dump the review again (`dump_source_review` or `dump_table_review`): the new
   file shows what COA holds now.
2. Make the remaining edits in it and apply it again.
