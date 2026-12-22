# CDK Infrastructure

AWS CDK (TypeScript) infrastructure for the Context Ontology Accelerator.

## Structure

```
infra/
├── bin/app.ts              # CDK app entry point — instantiates all stacks
├── lib/
│   ├── constants.ts        # Shared constants and context key names
│   ├── context.ts          # CDK context helpers (prefix, env)
│   ├── paths.ts            # Portable monorepo path resolution
│   ├── solution.ts         # Stack wiring for the solution
│   ├── types.ts            # Shared TypeScript types
│   ├── constructs/         # Reusable CDK constructs
│   ├── aspects/            # CDK aspects
│   ├── lambdas/            # Inline Lambda handlers (admin user, etc.)
│   ├── utils/
│   │   └── api-utils.ts    # OpenAPI spec enrichment (integrations, auth)
│   └── stacks/
│       ├── foundation/     # Network, auth, storage, authnz
│       └── services/       # API, namespace, sources, ontology, serve, metric, VKG, MCP, data layer
└── test/                   # Jest CDK tests
```

## Adding a New API Route with Lambda Proxy

The API stack uses a **Smithy-generated OpenAPI spec** with Lambda proxy integrations injected at CDK synth time. To add a new API route:

### 1. Define the operation in Smithy

Add your operation to the appropriate `.smithy` file in `models/src/main/smithy/`:

```smithy
@http(method: "POST", uri: "/widgets", code: 201)
operation CreateWidget {
    input := {
        @required
        name: String
    }
    output := {
        @required
        widget: WidgetDetail
    }
    errors: [ValidationError, AccessDeniedError]
}
```

Register it in the service's `operations` list in `control-plane.smithy`:

```smithy
service ControlPlaneService {
    operations: [
        // ... existing operations
        CreateWidget
    ]
}
```

Rebuild the Smithy model to regenerate the OpenAPI spec:

```bash
cd models && ./gradlew clean build
```

### 2. Create the Lambda handler

Create a Python Lambda in the appropriate package (e.g., `packages/control-plane/`). The handler receives API Gateway Lambda proxy events:

```python
def handler(event, context):
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"widget": {...}}),
    }
```

### 3. Define the Lambda in CDK

In the relevant service stack (or create a new one), define the Lambda function:

```typescript
const widgetFn = new lambda.Function(this, "WidgetFn", {
  functionName: this.prefixed("widget-handler"),
  runtime: lambda.Runtime.PYTHON_3_12,
  handler: "my_package.widget.handler",
  code: lambda.Code.fromAsset(Paths.controlPlane),
  vpc: props.vpc,
  vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
});
```

### 4. Wire the Lambda to the API path

In `bin/app.ts`, pass the Lambda to the `ApiStack` via `pathHandlers`:

```typescript
const api = new ApiStack(app, `${stackPrefix}-api`, {
  // ... other props
  pathHandlers: {
    "/widgets": widgetFn,
    "/widgets/{widgetId}": widgetByIdFn,
    // All HTTP methods on a path route to the same Lambda.
    // The Lambda inspects event.httpMethod to dispatch internally.
  },
});
```

Any Smithy-defined path **not** in `pathHandlers` or `ssmPathHandlers`
automatically falls through to a 501 "Not Implemented" stub Lambda. The custom
authorizer protects all routes unless explicitly listed in `unsecuredPaths`.

When handler wiring is supplied, `ApiStack` fails synth if an undeclared path
would reach that stub:

```text
API paths would fall through to the 501 stub: <paths>.
Add an ssmPathHandlers entry in infra/bin/app.ts, or list the path in
INTENTIONALLY_STUBBED if it is deliberately unimplemented.
```

Resolve the error by wiring the path to its Lambda in `pathHandlers` or
`ssmPathHandlers`. Add a path to `INTENTIONALLY_STUBBED` in
`lib/stacks/services/api-stack.ts` only when the Smithy operation intentionally
has no backend yet. The allowlist is temporary: remove its entry in the same
change that lands the backend wiring, so a completed operation cannot continue
returning 501 unnoticed.

### 5. Deploy and verify

```bash
cd infra && npx cdk deploy coa-dev-api
```

## Path Resolution

All file paths use `infra/lib/paths.ts` which resolves from the monorepo root (found by walking up to `pnpm-workspace.yaml`). This works identically on local machines, CI runners, and fresh clones. Never use `__dirname` with relative `../` chains.

```typescript
import { Paths, fromRoot } from "../paths";

// Pre-built paths
Paths.controlPlane; // packages/control-plane
Paths.controlPlaneOpenApiSpec; // models/build/.../ControlPlaneService.openapi.json

// Custom one-off path
fromRoot("packages/my-new-package");
```

## Commands

```bash
make deploy-dev         # Full deploy: preflight → build → synth → deploy all stacks
make destroy-dev         # Teardown; the VPC and two security groups stay until AWS releases the AgentCore ENIs (~8 h), then run it again
make gc-assets           # Print (or with GC_ACTION=full, prune) stale CDK asset images
make preflight           # Run pre-deploy checks only (pip, Docker, Smithy, pending teardown, network quotas)
npx cdk synth            # Synthesize CloudFormation templates
npx cdk deploy <stack>   # Deploy a specific stack
npx cdk diff <stack>     # Preview changes
npx jest                 # Run CDK tests
```

### Deploying to a different region

The default region is `us-east-1`. To deploy to a different region:

1. Bootstrap CDK in the target region: `cdk bootstrap aws://<account>/<region>`
2. Set a unique prefix to avoid name collisions on global resources (S3 buckets, IAM roles):
   ```bash
   AWS_DEFAULT_REGION=us-east-2 SCL_PREFIX=coa-use2 make deploy-dev
   ```

### Pre-deploy preflight

`make deploy-dev` runs `scripts/preflight-deploy.sh` before building. It validates:

- **pip** — detects macOS Xcode stubs that look like pip but fail at runtime
- **Docker** — required for Lambda bundling fallback when local pip is unavailable
- **Smithy artifacts** — ensures `smithy-generated/openapi/` contains valid specs
- **Pending teardown** — blocks when a `make destroy-dev` of the same prefix and environment is still waiting for AgentCore to release its ENIs (the network stack is mid-delete or `DELETE_FAILED`, which CloudFormation cannot deploy over), and says when they go. Deploy under another `SCL_PREFIX` meanwhile.
- **Network quotas** — blocks when the region has no room for the VPC, Internet gateway or Elastic IP a new VPC takes, when the deploy would create a VPC (not on updates or with `SCL_VPC_ID`). Warns instead when a count or quota can't be read

### Tearing down (`make destroy-dev`)

`make destroy-dev` runs `scripts/destroy.sh dev`, which orchestrates the
teardown of resources CFN doesn't fully own before running `cdk destroy`,
rather than relying on CFN's own delete handlers or custom resources for
these:

1. **Delete AgentCore Runtimes** (serve + mcp) directly via
   `bedrock-agentcore-control delete-agent-runtime`, resolving each
   runtime's ID from the `/serve/runtime-arn` and `/mcp/runtime-arn` SSM
   parameters, and its security groups from the runtime
   (`networkConfiguration.networkModeConfig.securityGroups`) and by name.
   The deletion time is tagged onto the groups (`<prefix>:runtime-deleted-at`).
2. **Check the runtimes' ENIs, without waiting for them.** AgentCore
   provisions them outside CFN, shares them per (subnet, security group), and
   releases them up to 8 hours after the runtime is deleted ("the associated
   ENI may persist in your VPC for up to 8 hours", AgentCore VPC docs;
   a little over 8 hours on COA dev deployments). They hold only the
   two runtime security groups, the private subnets and the VPC, so nothing
   waits for them before step 8.
3. **Delete VKG's per-namespace ECS services** and wait for them to
   reach `INACTIVE`. These are created outside CFN by the VKG reload
   Lambda reacting to `ontology.deployed` events (a version deployed, or
   the domain ontology deleted with `version: null`). The Lambda decides
   from the VKG files in the namespace's `latest/`: it reloads the
   service when they are loadable and scales it to zero (desired count
   and autoscaling MinCapacity 0) when they are gone. A service scaled to
   zero still exists, so ECS's `DeleteCluster` fails with
   `ClusterContainsServicesException` while any are active. See
   `packages/vkg/README.md` ("Image Reloads and the Scheduled Sweep").
4. **Delete the Cloud Map services** inside the private DNS namespace. CFN
   owns the namespace (network stack) but not the services the VKG reload
   Lambda registers in it, and `DeleteNamespace` fails while any remain.
5. **Force-delete the DataZone domain** via
   `datazone delete-domain --skip-deletion-check`, resolving the domain
   ID from the `/smus/domain-id` SSM parameter, then wait for it to fully
   delete. CFN's `DeleteProject` cannot clear a shared asset type (e.g.
   `CoaRelationalTable`, owned by the system project) while other projects'
   assets still reference it, which stalls the system project's delete and
   then the domain's. DataZone's own `delete-domain --skip-deletion-check`
   force-deletes at the domain level without that restriction. The domain
   and its `FormType`, `Project`, `PolicyGrant`, `ProjectProfile`, `UserProfile`,
   `ProjectMembership`, and `Owner` child resources are
   `RemovalPolicy.RETAIN` in `namespace-stack.ts` so CFN never attempts
   (and fails) to delete any of them itself — this step is what actually
   tears the whole tree down.
6. **Start deleting the connector stacks**
   (`${SCL_PREFIX:-coa}-dev-*-coa-connector`). They are separate CDK apps under
   `connectors/`, so `cdk destroy` never sees them. Step 8 waits for them. Then
   **delete the federated Glue connections** registered database sources left,
   as the API's source delete (`cleanup_federated_resources`) does: drop the
   federated catalog, deregister the connection from Lake Formation, delete the
   connection. Glue refuses to delete a connection its catalog still uses, and
   Lake Formation gives `DROP` on the catalog only to its creator, the
   provisioner role (which the API's delete assumes, and the operator cannot).
   A data lake admin operator grants itself `DROP` first; anyone else gets the
   `grant-permissions`/`delete-catalog` commands for an admin and exit 1, and
   the connection is left for the next run. The sources service creates these
   at runtime, so CFN has no record of them, and each keeps an ENI in the
   network stack's connector security group. A connection is deleted only when
   its name (`build_catalog_name`'s `<prefix><env>ds_<hash>`, derived in
   `scripts/lib/glue-catalog-name.sh`), its `ROLE_ARN`
   (`<prefix>-<env>-federated-catalog-role`) and its security group (the
   network stack's `ConnectorSG`) are all this deployment's: dropping dashes
   and case makes some prefix/env pairs share names. A connection still being
   created is waited out first, since Glue refuses to delete it.
7. **`cdk destroy` every stack except network**, with the same context
   resolution as `deploy.sh` (`SCL_PREFIX`, `SCL_PROJECT_TAG`, `SCL_VPC_ID`
   and `SCL_AOSS_VPC_ENDPOINT_ID` env vars are honored; the last is required
   whenever `SCL_VPC_ID` is set), synthesized once into a per-run directory so a
   concurrent CDK command in the same checkout cannot block it. CDK stops at
   the first stack that fails to delete, so the script fixes the failures a
   teardown is known to hit and runs it again: a runtime security group
   AgentCore's ENIs still hold (retained: `RemovalPolicy.RETAIN` in
   `lib/utils/agentcore-teardown.ts`, or `--retain-resources` for a deployment
   created before that), a Runtime AgentCore is still deleting (retained), and
   an access-log bucket that refilled after its auto-delete (emptied, every
   version, and only when the stack is in the approved account and the bucket
   is one of that stack's own access-log buckets by full name; never in prod). Getting
   serve deleted matters beyond serve: it imports exports from storage, authnz
   and network, and CFN deletes none of those while serve exists.

   Anything else stops the script. If a stack is still `DELETE_FAILED`, the
   script looks at what fails in it now (not at earlier runs' events) for
   known upstream CDK `autoDeleteObjects` failures: the custom resource's tag
   check failing (`GetBucketTagging` denied, racing bucket-policy propagation,
   or `NoSuchTagSet`, the bucket having no tags when it ran) and "bucket not
   empty" (the race leaving objects undeleted). For "bucket not empty" it prints the
   emptying command only for a bucket the step above confirmed it may empty;
   for any other it prints `NOT EMPTIED` and no command, to be checked by hand.
   For a tag-check failure it prints no command either, only the stack, the
   custom resource and its bucket to check: re-tagging replaces the bucket's
   tags and lets the next delete empty it past those checks. These are a known
   upstream CDK limitation: the script detects them, it doesn't prevent them.
8. **Finish the network stack.** Wait for the connector stacks, delete any
   federated Glue connection created while step 7 ran, and wait up to 30
   minutes for Glue to release the deleted connections' ENIs (about 19 minutes
   after each delete). Glue deletes them itself; one whose connection role step
   7 deleted first is detached but left `available`, and is deleted here. ENIs
   still attached after the wait fail the run (exit 1): an account cannot
   detach an `ela-attach` attachment. Then delete detached Lambda ENIs of this
   deployment whose function is gone and the retained runtime security groups
   whose ENIs are gone, then the stack.
   While AgentCore still holds ENIs, CloudFormation deletes only its NAT
   gateway, Elastic IP and VPC endpoints, and the script exits **3** (only
   while AgentCore's own ENIs hold what is left); a later run deletes the
   rest. What is left, the exit statuses, the in-run wait and redeploying
   meanwhile are in the [deployment guide's Tearing Down section](../external-docs/content/deploying.md#tearing-down).

   Before each delete of the network stack, it looks for the interface endpoint
   (`com.amazonaws.<region>.guardduty-data`) and the security group
   (`GuardDutyManagedSecurityGroup-<vpc-id>`) that GuardDuty Runtime Monitoring
   adds, tagged `GuardDutyManaged: true`, to a VPC running monitored Fargate
   tasks. CloudFormation does not know them, and they hold the subnets and the
   VPC. With `SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1` it deletes them, but only
   in the VPC the network stack created, owned by this account, with no subnet
   shared through RAM and no other workload's ENIs left; without it, the run fails
   (exit 1, never 3) and prints their IDs and the commands. An imported VPC is
   left alone. See [GuardDuty Runtime Monitoring endpoint blocks the VPC](../external-docs/content/deploying.md#guardduty-runtime-monitoring-endpoint-blocks-the-vpc).

Prompts for confirmation before starting, naming the account. To skip the
prompt (e.g. in CI), and in any run without a terminal, set both
`SCL_DESTROY_YES=1` and `SCL_DESTROY_ACCOUNT=<account id>`; the script stops
before deleting anything when that is not the credentials' account. The app's
synth fails, again before anything is deleted, unless the CDK CLI's credentials
are for the approved account too (the common ways the two CLIs part: a
`profile` in `~/.cdk.json` or `cdk.json`, or `CDK_PROFILE`, which the CDK CLI
then uses alone; `AWS_DEFAULT_PROFILE`, which AWS CLI v1 reads before
`AWS_PROFILE`; `AMAZON_ACCESS_KEY_ID`, which only the CDK CLI reads; and the
web identity variables, which the AWS CLI reads before the profile files
except an assume-role profile (`role_arn` with `source_profile` or
`credential_source`), and the CDK CLI only after the profile files), so
`cdk destroy` cannot act in another one, as the credentials stood at synth
time. The script also stops before deleting
anything on an exported variable whose name starts with `CDK` (but
`CDK_DEFAULT_REGION`, `CDK_DOCKER`, `CDK_DISABLE_VERSION_CHECK` and
`CDK_DISABLE_CLI_TELEMETRY`; `CDK_HOME` stops it too, as the CDK CLI takes the
account from the cache under it without asking STS; an exported
`CDK_DEFAULT_ACCOUNT` is not refused but unset), which the CDK CLI
reads as one of its options (the script reads those names with the interpreter
that the `python3` on `PATH` runs, started directly, and goes on only when that
interpreter reports, for this run, that it went through them all, so a shim or
wrapper in front of `python3` hides none of them; this takes the `PATH` it runs
with, your own environment, as trusted), and on a `region` in `cdk.json` or
`~/.cdk.json` other than the region it resolved. `SCL_PREFIX` (default `coa`)
always goes to cdk as `resource_prefix`, ahead of any in the config files, as
a set `SCL_PREFIX` is for the deploy. Without `SCL_PREFIX`, the script stops
before it changes any deployed resource when the `resource_prefix` the CDK CLI
reads from `infra/cdk.json`, `infra/cdk.context.json` or `~/.cdk.json` (the
first that has one, a null counting as the default) is not the default, since
a `make deploy-dev` without `SCL_PREFIX` would name its stacks with it: check
which prefix the deployment was made with. Either way, it stops before it
changes any deployed resource when a synthesized stack is not named
`<prefix>-<env>-*` with the same artifact id, or the network stack is missing
or alone.
Every step
is idempotent: re-running the script picks up from an already-deleted or
in-progress state. The variables are listed in the same section of the
deployment guide.

CDK destroys stacks in reverse of the dependency graph: the `addDependency()`
calls in `bin/app.ts` plus the dependencies cross-stack references create
(storage → network, for example). This script does not hand-roll that
ordering; it only keeps network for step 8.

**Rolling back the versioned access-log buckets.** The access-log buckets are
versioned (`lib/constructs/access-logs-bucket.ts`, and the Terraform roots
alike), and S3 never turns versioning off again: `versioned: false`, or
removing the Terraform resource, at most suspends it, and the bucket keeps its
versions and delete markers. So a revert of the change that turned it on must
keep the rules that expire old versions and delete markers (the
`noncurrentVersionExpiration` and `expiredObjectDeleteMarker` lifecycle rules
there, and the Terraform roots' same rules) and destroy.sh's emptying by version
(`empty_versioned_bucket` and the checks before it in `scripts/destroy.sh`): on
such a bucket `aws s3 rm --recursive` only adds delete markers, and step 7 stops
on `BucketNotEmpty`. A checkout of destroy.sh from before that change stops
there the same way on infrastructure that has it.

### Pruning stale asset images (`make gc-assets`)

`make deploy-dev` pushes every service image to the CDK bootstrap repository
`cdk-hnb659fds-container-assets-<account>-<region>`, tagged by content hash.
Nothing removes them (the bootstrap lifecycle rule only expires untagged
images), so the repository grows with every image change, and ECR scanning
reports CVEs for images no service runs any more.

`make gc-assets` runs `cdk gc --type=ecr` with the CLI version this repo pins.
`cdk gc` deletes only images that no CloudFormation template in the region
references, and only once they have been unreferenced for a buffer of days, so
a rollback can still pull the previous image. Do not put a count or age
lifecycle rule on this repository instead: it is shared by every COA service
and by every other CDK app in the account and region, and such a rule can
expire an image a running service still needs.

```bash
make gc-assets                           # read-only: print how many images a run would tag or delete
GC_ACTION=full make gc-assets            # tag unreferenced images, delete those tagged >= 30 days ago
GC_ACTION=full GC_ROLLBACK_BUFFER_DAYS=0 make gc-assets   # delete unreferenced images now (no rollback buffer)
```

The first `full` run only tags images; a run 30 days later deletes them, so run
it on a schedule (weekly is enough). `GC_YES=1` skips the confirmation prompt.
Other settings: `GC_CREATED_BUFFER_DAYS` (default 1, never touch younger
images) and `GC_TYPE` (`ecr`, `s3` or `all`; default `ecr`).

`cdk gc` cannot see images used outside CloudFormation. The per-namespace VKG
services are one case: the reload Lambda creates them, and one whose rollout
failed keeps running the previous image. Before a deleting run the script
therefore lists the image of every ECS service in the region and refuses if
any of them is an asset image no template references. It also refuses while a
stack is being deployed. It needs credentials that may delete ECR images
(`ecr:BatchDeleteImage`, `ecr:PutImage` to tag); `print` needs read access only.

## Deployment Architecture

Stacks are deployed in dependency order (managed by `addDependency()` in `bin/app.ts`). Use `make deploy-dev` for a full deploy.

| Stack                | Resources                                                                                                                                                                          | Key Outputs                                                 | Dependencies                       | ~Deploy Time |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- | ---------------------------------- | ------------ |
| `coa-dev-network`    | VPC, subnets, VPC endpoints (S3, DynamoDB, Bedrock, AgentCore, ECR, SSM, CloudWatch), Neptune SG, ECS SG, Lambda SG, Authorizer SG, **Connector SG** (Glue Connection / Athena federation egress) | VpcId                                                       | —                                  | 3 min        |
| `coa-dev-eni-warm`   | Never-invoked VPC Lambdas, one per security-group set, that pre-create the Hyperplane ENIs the service stacks' Lambdas share                                                                      | —                                                           | network                            | 4 min        |
| `coa-dev-auth`       | Cognito User Pool, App Client, SSM parameters                                                                                                                                      | Issuer URL, Client ID                                       | —                                  | 2 min        |
| `coa-dev-guardrail`  | Bedrock Guardrail                                                                                                                                                                  | GuardrailId                                                 | —                                  | 1 min        |
| `coa-dev-storage`    | Neptune cluster, OpenSearch Serverless collection, S3 buckets (assets, logs, **athena-results** 7-day retention, **athena-spill** 1-day retention)                                 | Neptune ARN, AOSS ARN                                       | network                            | 15 min       |
| `coa-dev-authnz`     | DynamoDB tables (roles, resource mappings), seed roles                                                                                                                             | Table ARNs                                                  | —                                  | 3 min        |
| `coa-dev-namespace`  | DataZone domain, project, asset types, **per-namespace Athena workgroups** (created/deleted with namespace lifecycle)                                                              | Domain ID                                                   | network, authnz                    | 5 min        |
| `coa-dev-api`        | API Gateway, Lambda authorizer, **cache-invalidation Lambda** (DynamoDB Streams → authorizer role-cache version bump, DLQ `coa-dev-cache-invalidation-dlq`), Lambda handlers                | API URL, REST API ID                                        | network, auth                      | 3 min        |
| `coa-dev-sources`    | Sources API and scan pipeline Lambdas, DynamoDB tables, **per-datasource Glue Connections + Athena federated catalogs** (created during scan)                                                | Table ARNs                                                  | network, namespace                 | 3 min        |
| `coa-dev-serve`      | AgentCore Runtime, private ALB, DNS resolver Lambda, target group                                                                                                                  | `AlbDnsName`, `AgentRuntimeArn`, `AgentRuntimeEndpointName` | network, auth, storage, sources    | 10 min       |
| `coa-dev-web`        | CloudFront distribution, S3 bucket, VPC Origin (`/ws`)                                                                                                                             | Distribution URL                                            | auth, api, serve                   | 5 min        |
| `coa-dev-vkg`        | VKG ECS Fargate service                                                                                                                                                            | —                                                           | network                            | 5 min        |

### Serve Stack (`coa-dev-serve`)

Deploys the Context Manager on Bedrock AgentCore Runtime with WebSocket connectivity.

**Resources:**

- **AgentCore Runtime** — Container-based service hosting the Context Manager orchestrator
- **Private ALB** — Internal Application Load Balancer routing `/ws` to AgentCore
- **DNS Resolver Lambda** — Custom resource that resolves AgentCore VPC endpoint hostname to ENI IPs at deploy time (1 target per AZ)
- **IP Target Group** — Registers VPC endpoint IPs as ALB targets (HTTPS:443)
- **Security Groups** — ALB egress to VPC CIDR on 443; AgentCore egress to VPC + NAT

**WebSocket Connectivity:**

The ALB exposes a `/ws` path that rewrites to the full AgentCore WebSocket path (`/runtimes/<encoded-arn>/ws?qualifier=<endpoint>`). Browser clients access it through CloudFront VPC Origin.

| Access Method               | URL                                                                | Use Case                                                               |
| --------------------------- | ------------------------------------------------------------------ | ---------------------------------------------------------------------- |
| Via CloudFront (production) | `wss://<CloudFrontDomain>/ws`                                      | Browser clients (Playground UI) in public deployment mode              |
| Via ALB (VPC-internal)      | `ws://<AlbDnsName>/ws`                                             | Services within the VPC (e.g., ECS Fargate in private deployment mode) |
| Direct VPC endpoint         | `wss://bedrock-agentcore.<region>.amazonaws.com/runtimes/<arn>/ws` | Backend services (Lambda, ECS) with VPC access + JWT token             |

> **Note:** The ALB is private (not internet-facing). Browser clients access it through CloudFront VPC Origin in public mode, or directly in private deployment mode (ECS Fargate + ALB).

Obtain `AlbDnsName` from CDK outputs:

```bash
npx cdk deploy coa-dev-serve 2>&1 | grep AlbDnsName
```

**Authentication (JWT):**

AgentCore Runtime is configured with a Custom JWT Authorizer that validates tokens from the Cognito User Pool (or external OIDC provider).

| Property    | Source                             | Description                                       |
| ----------- | ---------------------------------- | ------------------------------------------------- |
| `issuerUrl` | `IdpAuthenticationStack.issuerUrl` | OIDC discovery base URL                           |
| `clientId`  | `IdpAuthenticationStack.clientId`  | Allowed audience for JWT `aud` claim validation   |

These are automatically populated from the auth stack. The authorizer validates:

- Token signature (via JWKS from discovery URL)
- `aud` claim matches `clientId`
- Token expiry

Clients pass the **ID Token** as `Authorization: Bearer <token>`.

> **Note:** The authorizer uses `allowedAudience` (validating the `aud` claim). ID tokens carry the user's identity (`email`) and group memberships (`groups` claim) needed for Cedar authorization. The `allowedClients` option is intentionally omitted because `client_id` is an access-token-only claim — setting it would reject ID tokens. This approach is IdP-agnostic and works with any OIDC-compliant provider (Cognito, Okta, Azure AD, etc.).

**IdP mode behavior:**

- **COGNITO** — issuerUrl = `https://cognito-idp.<region>.amazonaws.com/<poolId>`, clientId = User Pool Client ID
- **OIDC** — issuerUrl and clientId from external provider config (stored in SSM)
- **SAML** — Same as COGNITO (SAML federates into Cognito)

**Troubleshooting:**

| Symptom                             | Cause                           | Fix                                                          |
| ----------------------------------- | ------------------------------- | ------------------------------------------------------------ |
| 403 "Authorization method mismatch" | Using SigV4 instead of JWT      | Use `Authorization: Bearer <id_token>` header                |
| 403 "Token audience mismatch"       | Wrong client ID in `aud` claim  | Ensure the ID token's `aud` matches the configured `clientId`|
| 403 "Claim 'client_id' mismatch"    | Wrong App Client ID in config              | Verify `clientId` matches the Cognito App Client used for authentication        |
| ALB targets unhealthy               | VPC endpoint not reachable                 | Check security group egress, verify VPC endpoint exists                         |
| WebSocket connection refused        | ALB security group missing ingress         | Add ingress rule from CloudFront prefix list or VPC CIDR                        |

## Operational Monitoring

Each service stack provisions CloudWatch dashboards and alarms via the shared
`SclMonitoring` construct (`lib/constructs/monitoring.ts`), a thin builder over
[`cdk-monitoring-constructs`](https://github.com/cdklabs/cdk-monitoring-constructs).
A stack instantiates it once and registers the resources it owns
(`monitorLambda`, `monitorApi`, `monitorFargateService`, `monitorQueueWithDlq`,
`monitorStateMachine`, `monitorTable`, `monitorClusterCpuMem`).

### Dashboards

One dashboard per service, named `{prefix}-{service}` (e.g. `coa-dev-sources`).
Find them in the CloudWatch console under **Dashboards**, or:

```bash
aws cloudwatch list-dashboards --query "DashboardEntries[?starts_with(DashboardName,'coa-')].DashboardName"
```

| Dashboard              | Covers                                                              |
| ---------------------- | ------------------------------------------------------------------ |
| `{prefix}-api`         | API Gateway (p99 latency, 5XX)                                     |
| `{prefix}-sources`     | 8 Lambdas, 3 Step Functions, 3 SQS queues + DLQs                   |
| `{prefix}-metric-service` | 2 Lambdas, import queue + DLQ, import-jobs table                |
| `{prefix}-ontology`    | Fargate service + ontology-engine table (+ pre-existing `-induction`) |
| `{prefix}-serve`       | AOSS search-proxy Lambda                                           |
| `{prefix}-vkg`         | ECS cluster CPU/memory                                             |

> Ratio/rate widgets ("Time to drain", "TPS", "Producer vs Consumer") show a
> "data-points dropped (NaN)" note while a resource is **idle** — the expression
> divides by zero traffic. They render normally once the resource takes load;
> this is expected `cdk-monitoring-constructs` behavior, not a misconfiguration.

### Alarm thresholds

Thresholds are centralized as named constants at the top of
`lib/constructs/monitoring.ts` (single source of truth):

| Signal                     | Threshold        |
| -------------------------- | ---------------- |
| Lambda fault count         | > 1              |
| Lambda throttle count      | > 1              |
| API Gateway p99 latency    | > 5 s            |
| API Gateway 5XX count      | > 1              |
| Step Function failures     | > 1              |
| SQS DLQ message count      | > 1              |
| DynamoDB throttled events  | > 1              |
| ECS CPU / memory           | > 90%            |

### ⚠️ Alarms do not send notifications yet

Alarms are created **action-ready** (`actionsEnabled: true`) but with **no
notification destination wired** — they change state in the console but page no
one. Wiring is a single seam: `bin/app.ts` declares
`const alarmAction: IAlarmActionStrategy | undefined = undefined` and forwards it
to every stack. Supplying an `IAlarmActionStrategy` (SNS topic, chatbot) there
propagates to all dashboards/alarms with no per-stack change. Until then,
operators must watch the dashboards directly.

**Not covered:** Bedrock AgentCore Runtime *internal* health (MCP server, serve
context-manager) — `cdk-monitoring-constructs` has no native AgentCore support.

## Athena Federation Architecture

JDBC data sources (PostgreSQL, MySQL, Redshift, Oracle, SQL Server, Snowflake) are queryable via Amazon Athena federated query. Three pieces of infrastructure support this:

### Storage (Storage Stack)

| Bucket                             | Purpose                                                                                   | Retention | Encryption                                            | SSM Parameter                           |
| ---------------------------------- | ----------------------------------------------------------------------------------------- | --------- | ----------------------------------------------------- | --------------------------------------- |
| `{prefix}athena-results-{account}` | Athena query results, one subdirectory per namespace (`s3://.../{namespaceId}/`)          | 7 days    | S3-managed (SSE-S3), enforce SSL, block public access | `/{prefix}/query/athena-results-bucket` |
| `{prefix}athena-spill-{account}`   | Spill data for Athena federated connectors when query results exceed Lambda memory limits | 1 day     | S3-managed (SSE-S3), enforce SSL, block public access | `/{prefix}/query/athena-spill-bucket`   |

Both buckets follow the production retention pattern: `RemovalPolicy.RETAIN` on `prod`, `DESTROY` (with `autoDeleteObjects`) on non-prod.

### Networking (Network Stack)

The **Connector Security Group** (`{prefix}connector-sg`) is attached to every Glue Connection used for federated queries.

- **Direction**: outbound only (`allowAllOutbound: true`); no inbound rules.
- **Purpose**: lets Glue Connections initiate JDBC sessions to source databases (port-agnostic at the SG level since database engines vary).
- **Customer requirement**: source-database security groups (RDS, Redshift, etc.) must allow inbound traffic from this SG on the database port. The SG ID is exported via `/{prefix}/network/connector-sg-id` for cross-account / cross-VPC reference.

> **Single-AZ caveat:** Glue Connections take exactly one `SubnetId`, so each connection lives in a single AZ. The sources stack currently picks the first `PRIVATE_WITH_EGRESS` subnet, meaning all federated queries flow through one AZ. An AZ outage will impact federated queries until the connection is recreated against another subnet. Multi-AZ resilience is not implemented; customers needing HA today should provision a second connection in another subnet and switch the catalog when needed.

### Per-namespace workgroups (Namespace Service)

Each namespace gets its own Athena workgroup, named `{prefix}{namespaceId}`:

- **Lifecycle**: created during namespace creation; deleted (with `RecursiveDeleteOption=true`) during namespace deletion.
- **Configuration**: result location `s3://{athena-results-bucket}/{namespaceId}/`, S3-managed encryption, Athena engine v3, `EnforceWorkGroupConfiguration=true`, CloudWatch metrics enabled.
- **Tagging**: `{tag-prefix}:namespace=<namespaceId>`, `{tag-prefix}:managed=true` for cost allocation and ownership tracking.
- **Failure handling**: if the workgroup cannot be confirmed to exist (e.g., the SSM parameter for the results bucket is missing or Athena returns an unexpected error), the `athenaWorkgroupName` field is **not** stored on the namespace record. We never persist a name for a workgroup we did not create.

### Per-data-source resources (Sources Stack)

For every JDBC data source on first scan:

| Resource                           | Naming                                   |
| ---------------------------------- | ---------------------------------------- |
| Glue Connection                    | `{prefix}ds-{datasourceId}`              |
| Athena DataCatalog (type `LAMBDA`) | `{prefix}ds_{sha256(datasourceId)[:32]}` |

For JDBC sources, the platform creates a **managed AWS Glue Data Catalog federated connector**: a Glue Connection with `AthenaProperties.MANAGED_CONNECTION=true` (AWS runs the connector — no Lambda, no CloudFormation stack), registered with Lake Formation (`register-resource --with-federation`), then a Glue federated catalog (`create-catalog` with a `FederatedCatalog` block). The source is then queryable under Athena's default `AwsDataCatalog` as `AwsDataCatalog.<catalog>.<schema>.<table>`, governed by Lake Formation.

Per-environment shared resources (Sources Stack): a single Glue Data Catalog / Lake Formation role (`{prefix}federated-catalog-role`, trusted by Glue + Lake Formation) set as each connection's `ROLE_ARN`. No connector Lambda or SAR application is deployed.

Provisioning runs in a **dedicated `{prefix}sources-federation-provisioner` Lambda**, invoked as its own JDBC-only step in the scan pipeline (after discovery, before enrichment). It is intentionally separate from the discovery connector so the broad Lake Formation privilege stays isolated to a single-purpose role. The step is **fatal**: if provisioning fails, the pipeline's Catch marks the scan `FAILED` and the source `SCAN_FAILED`, since a source that isn't queryable is not a successful scan.

**LF data-lake admin registration (automatic — no bootstrap step):** creating a federated catalog from a per-source connection requires `DATA_LOCATION_ACCESS` on that connection, which only a Lake Formation **data-lake admin** can grant (a non-admin cannot self-grant, and hybrid-access mode does not bypass it). The federation provisioner role therefore has to be a data-lake admin. The `LakeFormationAdmin` custom resource (`infra/lib/constructs/lakeformation-admin.ts`) registers it non-destructively on every deploy — read `DataLakeAdmins` → append if absent → write back, preserving existing admins and all other settings.

This requires **no operator action on any account**, greenfield or otherwise. `PutDataLakeSettings` is authorized by the IAM permission `lakeformation:PutDataLakeSettings`, which the custom resource's Lambda role carries, *not* by the caller's own membership in `DataLakeAdmins`.

Two roles are involved and they are easy to confuse:

| Role | Purpose | Where it comes from |
| --- | --- | --- |
| Federation provisioner (`{prefix}sources-federation-provisioner`) | The **target** — registered as a data-lake admin, and needs that standing to grant `DATA_LOCATION_ACCESS` at scan time | Created by this stack; ARN published to `/{prefix}/sources/federation-provisioner-role-arn` |
| LF-admin custom resource's onEvent Lambda role | The **caller** — invokes `PutDataLakeSettings`. Needs the IAM permission and nothing more | Auto-created by this stack |

An `AccessDeniedException` from `PutDataLakeSettings` means the IAM action itself is denied — look for an SCP or a permission boundary blocking it, not a missing data-lake admin registration.

**Troubleshooting — `CreateCatalog` fails with `Insufficient Lake Formation permission(s): Required Create Catalog on Catalog`:** the federation provisioner role is not a data-lake admin, i.e. the custom resource did not run or did not succeed. This is a Lake Formation authorization error, **not** IAM — adding `glue:CreateCatalog` / `lakeformation:*` to the role's IAM policy will not fix it. Confirm the provisioner ARN is in the admin list:

```bash
aws lakeformation get-data-lake-settings \
  --query 'DataLakeSettings.DataLakeAdmins[].DataLakePrincipalIdentifier'
aws ssm get-parameter --name "/{prefix}/sources/federation-provisioner-role-arn" \
  --query Parameter.Value --output text
```

If it is missing, re-deploy the sources stack — the custom resource re-registers it — then re-trigger the scan.

**What COA changes about your LF settings:** exactly one principal is added to `DataLakeAdmins` (the federation provisioner role), and `cdk destroy` removes it again. Existing admins and every other setting — including the `IAM_ALLOWED_PRINCIPALS` defaults that make LF defer to IAM — are round-tripped untouched, so COA does not flip an account into strict LF mode. The read-modify-write has no compare-and-swap, so a governance tool reconciling LF settings concurrently could race with it.

The provisioning step is fatal, so a failed run marks the scan `FAILED` and the source `SCAN_FAILED`. After granting admin, re-trigger a scan on the affected source to retry. A failed attempt may leave an orphaned Glue connection (`{prefix}ds_*`); on retry it is reused via the handled `AlreadyExistsException`, or it can be deleted manually once it leaves the in-progress state.

Both per-source resources are deleted when the data source is deleted (the unified sources `_handle_delete` flow in `packages/sources/src/.../api/sources_handler.py`) and are surfaced to API consumers as `glueConnectionName` / `athenaDataCatalogName` on `GetSource` responses. See `packages/sources/README.md#athena-queryability` for end-user query examples.

## Upgrade Notes for Athena Federation

These notes apply to operators upgrading an existing deployment to a release that includes the Athena federation feature.

### What gets created automatically

- **Storage stack** provisions both new S3 buckets (`{prefix}athena-results-{account}` and `{prefix}athena-spill-{account}`) and their SSM parameters on the next `cdk deploy`.
- **Network stack** creates the `{prefix}connector-sg` security group and exports its ID under `/{prefix}/network/connector-sg-id` on the next `cdk deploy`.
- **Sources stack** picks up the connector SG and subnet wiring; no manual action needed.

No downtime is expected for these stack updates — all resources are additive.

### What does NOT change retroactively

- **Existing namespaces will NOT receive Athena workgroups.** The `_create_athena_workgroup` step runs only inside `CreateNamespace`. Namespaces created before the upgrade will have no `athenaWorkgroupName` and Athena queries against their federated catalogs are not yet supported. To enable federation on a legacy namespace, recreate it under a new name (or run a backfill workgroup-creation script — not provided).
- **Existing JDBC data sources will NOT have Glue Connections / Athena catalogs until the next successful scan.** Federation provisioning runs in the scan pipeline's provisioner step, at most once per source (idempotent — it skips if `glueConnectionName` is already populated). Triggering a scan on each source after the upgrade is sufficient; no DDB rewrite is required.
- **S3/Iceberg-backed Glue data sources are intentionally skipped.** Athena queries them natively via `AwsDataCatalog`, so no Glue Connection / federated catalog is created and `glueConnectionName` / `athenaDataCatalogName` remain null on those sources.

### Required customer action

- **Database security-group inbound rules must be updated** to allow traffic from `{prefix}connector-sg` on each database's listening port (e.g., PostgreSQL `5432`, MySQL `3306`, SQL Server `1433`, Oracle `1521`). Without this rule, scans will succeed (Glue Connection creation only validates configuration) but Athena `SELECT` queries will time out at connection time.
- The connector SG ID is published as `/{prefix}/network/connector-sg-id` in SSM Parameter Store for use in cross-account or external IaC.

### Rollback

- Removing the feature requires deleting per-namespace workgroups (`{prefix}{namespaceId}`) and per-source Glue Connections / Athena DataCatalogs (`{sanitizedPrefix}ds_{hash}`) before destroying the storage/network resources, otherwise CDK delete will fail. The namespace `delete_handler` and the unified sources `_handle_delete` flow handle this automatically when those resources are deleted via the API, and `make destroy-dev` deletes the federated Glue Connections still left at teardown (see [Tearing down](#tearing-down-make-destroy-dev)).
