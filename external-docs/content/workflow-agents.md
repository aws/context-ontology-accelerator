# Workflow Agents

The **coa-workflow** server is an [MCP](https://modelcontextprotocol.io) server
that you run yourself, on your machine or in your own infrastructure. It
exposes one tool, `run_workflow`. You describe what you want in plain language,
a supervisor agent works it out against a deployed Context Ontology
Accelerator (COA) through its REST API, and the reply
summarizes the result. COA does not host it: nothing about it is deployed with
the platform.

For a guided first run, see
[Tutorial: Build an Ontology with the Workflow Agents](workflow-agents-tutorial.md).
The tool-by-tool reference, including every mutating tool name and every error
the server returns, is the skill file `coa-ai/skills/workflow-agents/SKILL.md`
in the repository.

## What it does

The supervisor delegates to seven sub-agents:

| Sub-agent | What it covers |
|---|---|
| Onboarding | Register a database or documents source, follow its scan, review its tables, columns and keys, approve or reject it, re-scan, stop a documents ingestion, schedule, update or delete it. |
| Induction | Start an ontology induction over approved sources and wait for the job. |
| Acceptance | Review, validate, fix, accept, reject or cancel an induced proposal. |
| Ontology | List, read, search, download, upload, load and delete the namespace's ontologies. |
| Metrics | List, read, validate, create, update and delete raw-SQL metrics, list, read and delete segments, and import or export metrics as OSI YAML or as metric-record, Ossie, COA-native and governed-document files. |
| Rules | List, read and draft rules, create, edit, approve, disable and delete them, infer them from the ontology or import them from a file, check them against a sample of data, and publish the active ones. Nothing is enforced until a publish; see [Rules](rules.md). |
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
   [Connecting a client](#connecting-a-client)). The token script needs
   `COA_DOMAIN` and `COA_WEB_CLIENT_ID` set and a sign-in; the
   "Quick Start" of `coa-ai/skills/control-plane/SKILL.md` sets both. The
   web client's local sign-in redirect is registered only on `dev`
   deployments, so add it to the web client first on any other (see
   [Authentication Setup](authentication-setup.md)).

    ```bash
    python3 coa-ai/skills/control-plane/scripts/coa_login.py login --client web   # first time, then every 12 hours
    TOKEN=$(python3 coa-ai/skills/control-plane/scripts/coa_login.py token --client web)
    ```

## Run it in your own infrastructure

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
port is the boundary: publish it to `127.0.0.1`, or put your own
authenticating, TLS-terminating proxy in front of it and list the hostname it
serves under in `SCL_MCP_ALLOWED_HOSTS`. The server checks every caller's token
itself, but it speaks plain HTTP. It accepts only loopback `Host` headers plus
the names in `SCL_MCP_ALLOWED_HOSTS`, and only loopback `Origin` headers, so a
web page cannot reach it through DNS rebinding. `SCL_MCP_ALLOWED_HOSTS` does
not extend `Origin`, so a page served from the proxy's own hostname is
refused.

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
| `SCL_REVIEW_DIR` | Where the review tools write and read review files (created with mode 0700) | `coa-reviews` |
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

## Safety model

- **Names authorize, prose does not.** A run changes nothing in COA unless the
  call lists the mutating tools it may use in `confirm_mutations` (or `["*"]`
  for all). "Yes, do it" in the instruction authorizes nothing, and an unknown
  name fails the call before anything runs. Naming a tool does not grant a
  permission your COA role lacks. `["*"]` includes granting roles (namespace and
  platform), deleting the namespace and publishing rules (which replaces every
  rule COA checks answers against), so a run that reads untrusted content
  should name the tools it needs instead.
- **Destructive operations preview first.** Deleting an ontology, metrics or a
  namespace, publishing rules, and granting or revoking access, answer a first
  call with a preview and a `confirmationCode`; the change needs that code. The code makes
  the apply fail when the target changed after the preview. It is not tied to
  you, the run or a time limit, and "wait for the user's go-ahead between the
  two steps" is an instruction to the agent, not a code check. A run that names
  such a tool can therefore preview and apply in one go. Ask for the preview
  only, read it, and send the apply as a separate call.
- **Never auto-approve `run_workflow`.** Keep it off your client's `autoApprove`
  or "always allow" list, and read each call's `confirm_mutations` before it
  runs.
- **Tool results are not screened.** A guardrail, when you set one, screens the
  messages sent to the model, not what COA's tools return. Text in table and
  column comments, documents, fetched ontologies, metric definitions, and rule
  names, descriptions, Turtle, imported files and dry-run examples reaches
  the agents and can steer a run within whatever `confirm_mutations` allows.
  Use `["*"]` only on data you control.
- **Files stay on the server's disk.** The review tools write review files to
  `SCL_REVIEW_DIR`, readable by their owner only. `download_ontology`,
  `export_metrics_osi` and `export_metrics` write a new file under the working
  directory and never replace one. File paths the model supplies are confined
  to the working directory.
- **Logs carry no caller data.** A fail-closed policy keeps only declared,
  identifier-shaped fields (see [What the server logs](#what-the-server-logs)).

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
| `coa_api_error` | A COA REST call failed: method, route, status. |
| `run_token_usage` | The run's model token counts, for cost tracking. |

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
| Induction refuses to start | An induction is running, or a proposal of the same kind (database or documents) is still open | Wait for the job, or accept, reject or cancel the proposal |
| Source is `SCAN_FAILED` | Discovery failed, often network reachability | Ask why, fix the cause, then re-scan the same source |
| The server stops at start-up | A required setting is missing | Read the `server_config_missing` event and set the variables |
| The browser page cannot reach the server | The page's origin is not in `SCL_ALLOW_CORS_ORIGINS` | Set it to the exact `http://127.0.0.1:<port>` origin |
| The client times out mid-run | Client timeout shorter than the run | Only the reply ended. Check status read-only, then raise the timeout |
| Reply is `Workflow failed (<ErrorType>)` | A step raised an error; only its type is returned | Check state read-only, read the server log by `run_id`, retry the step |
| The client ran `run_workflow` without asking | It is on an auto-approve list | Remove it from the list |
