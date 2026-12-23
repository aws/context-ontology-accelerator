# Terraform

The CDK app in `infra/` is the source of truth. The Terraform here is maintained by hand next to
it, one root per CDK stack: a change to a stack is made in both. `make tf-sync-check`, and the
`terraform-sync-mr` job on a merge request, name each changed stack file whose root did not change,
and shared CDK code (constructs, utils, `bin/`) when no root changed at all.
Roots exist for the network,
eni-warm, auth, storage, authnz, edge-waf, guardrail, vkg, namespace, serve, sources, ontology,
mcp, api, metric-service, data-layer and web stacks.

`make tf-drift-check` compares the Terraform the cdk-tf converter derives from the CDK app with these
roots, resource by resource and attribute by attribute, offline. Deliberate differences go in the
root's `drift-allow.json` with a reason; see `internal-docs/design/terraform-drift-check.md`, and
[Running the drift check locally](#running-the-drift-check-locally) for its prerequisites and flags.

Private deployment mode (`deployment_mode = "private"`, #1769) is in the network, api, web, serve
and mcp roots; the Terraform network root creates its own VPC, so it supports option B of
`external-docs/content/deploying-private.md` only. The private front door's alarms, probes and
dashboard are CDK-only for now.

## Layout

```
terraform/
  envs/dev.tfvars        deployment config of the dev environment, shared by every root
  envs/tf-dev.tfvars     the CI-deployed Terraform environment (ci/terraform-dev.yml), scltf in us-west-2
  network/               <prefix>-<env>-network (infra/lib/stacks/foundation/network-stack.ts)
    providers.tf         provider pins, the partial s3 backend, default tags
    variables.tf         deployment config
    main.tf              VPC, subnets, routing, NAT, Cloud Map namespace, SSM parameters
    endpoints.tf         gateway and interface VPC endpoints and their security groups
    security-groups.tf   workload security groups and their rules
    outputs.tf           outputs of the root
    .terraform.lock.hcl  provider versions, committed
  eni-warm/              <prefix>-<env>-eni-warm (eni-warm-stack.ts): never-invoked VPC Lambdas
                         that pre-create the Hyperplane ENIs
  auth/                  <prefix>-<env>-auth (idp-authentication-stack.ts): Cognito user pool,
                         clients, domain, federated IdPs, initial admin user
  storage/               <prefix>-<env>-storage (storage-stack.ts): Neptune, AOSS, buckets
  authnz/                <prefix>-<env>-authnz (authnz-stack.ts): RBAC tables and their seed items
  edge-waf/              <prefix>-<env>-edge-waf (edge-waf-stack.ts): CloudFront WAF, us-east-1
  guardrail/             <prefix>-<env>-guardrail (guardrail-stack.ts): the Bedrock guardrails
  vkg/                   <prefix>-<env>-vkg (vkg-stack.ts): VKG ECS cluster, task definition,
                         reload Lambda
  namespace/             <prefix>-<env>-namespace (namespace-stack.ts): namespaces table, SMUS
                         DataZone domain, SMUS roles, namespace/roles/grants APIs, deletion
                         pipeline
  serve/                 <prefix>-<env>-serve (serve-stack.ts): Context Manager AgentCore Runtime
                         and Memory, session table, AOSS search proxy function
  mcp/                   <prefix>-<env>-mcp (mcp-stack.ts): MCP server AgentCore Runtime, its
                         security group and role
  sources/               <prefix>-<env>-sources (sources-stack.ts): sources tables and bucket,
                         queues, functions, database federation, enrichment, preprocessing and
                         KG build tasks, the four state machines, monitoring, graph-source
                         verify; split by concern into main, queues, functions, documents, api,
                         federation, ecs, pipelines, monitoring, graph, parameters,
                         deny-bedrock and outputs.tf
  ontology/              <prefix>-<env>-ontology (ontology-stack.ts): ontology-engine table, ECS
                         service with its Cloud Map name, API proxy function, alarms, OOM rule,
                         dashboards; split into main, function, monitoring, parameters, outputs.tf
  api/                   <prefix>-<env>-api (api-stack.ts): REST API from the generated OpenAPI
                         specs, authorizer, cache-invalidation stream handler, WAF, custom domain;
                         split into main, api, monitoring, parameters, outputs.tf
  metric-service/        <prefix>-<env>-metric-service (metric-service-stack.ts): metric API, import
                         worker and DLQ recovery functions, OSI buckets, import-jobs table and
                         queues, import-drain guard, AOSS data access policy, alarms, dashboard;
                         split into main, functions, monitoring, parameters, outputs.tf
  data-layer/            <prefix>-<env>-data-layer (data-layer-stack.ts): the query and retrieval
                         API function in front of the Context Manager runtime
  web/                   <prefix>-<env>-web (web-stack.ts): UI and log buckets, CloudFront
                         distribution, the frontend and runtime-config.json uploads, the Cognito
                         callback and API CORS patches; split into main, deployment, patches,
                         outputs.tf
  scripts/               build-lambda-assets.mjs: builds a stack's Lambda zips with the CDK
  build/                 the CDK-built zips and cdk.out (not committed)
```

Every root has `providers.tf`, `variables.tf`, `main.tf` and the lock file; most have
`outputs.tf` (the stack's CfnOutputs), and some split `main.tf` into more files where it helps.

## Conventions across roots

- **Values one stack takes from another** are published as SSM parameters, the pattern HashiCorp
  recommends over reading another root's state. The producer writes
  `/<resource_prefix>/<env>/<stack>/<name>` with `aws_ssm_parameter`; the consumer reads it with
  `data "aws_ssm_parameter"`. The CDK passes these values as CloudFormation exports, so each such
  parameter is marked `Terraform-only` in a comment. SSM parameters the CDK itself writes
  (`/<resource_prefix>/...`, no env segment, as `ssmPrefix` in `infra/lib/context.ts` builds them)
  are reproduced at their exact CDK names. Apply a producer before its consumers: network, then
  eni-warm and storage, then vkg (network, storage), then namespace (network, storage, authnz,
  vkg), then serve (network, storage, authnz, auth, vkg, namespace) and sources (network,
  storage, authnz, namespace, guardrail), then ontology (network, storage, authnz, namespace,
  sources, guardrail) and mcp (network, authnz, auth, namespace, serve), then api (network,
  authnz, auth, namespace, sources, ontology), then metric-service (network, storage, authnz,
  namespace, sources, api, and mcp with the playground on) and data-layer (network, serve,
  ontology, api, and mcp with the playground on), then web (auth, api, serve, mcp, edge-waf); eni-warm goes
  before every
  root with a VPC Lambda, as the `addDependency` loop in `infra/bin/app.ts` orders it. sources,
  ontology, metric-service and data-layer publish no Terraform-only parameter: the stacks after
  them read their CDK parameters (`/<resource_prefix>/sources/...`,
  `/<resource_prefix>/ontology-engine/...`) or name their functions. auth, authnz, edge-waf and guardrail read nothing; auth's
  `initial_claims_mappings` output is the value for authnz's `claims_mappings`.
- **CDK framework scaffolding** is replaced by the native Terraform feature, with a comment naming
  the CDK construct: `autoDeleteObjects` by `force_destroy`, `AwsCustomResource` DynamoDB
  `putItem` seeds by `aws_dynamodb_table_item`, the `UserPoolUser` custom resource by
  `aws_cognito_user` with its group, `Custom::LogRetention` by `aws_cloudwatch_log_group`, the
  namespace asset type's `cr.Provider` by an `aws_lambda_invocation` of the app's handler, the
  web stack's `BucketDeployment` by `aws_s3_object` uploads, and `AWS::CDK::Metadata` is dropped.
- **Deletion is never easier than in the CDK.** Data the CDK retains in prod has
  `prevent_destroy = true` in every environment, see below.

### Retained data and tearing down a non-prod environment

Where the CDK retains data in prod (`RemovalPolicy.RETAIN`: the 4 storage buckets, the 4
authnz tables, the namespaces table, the session metadata table, the 2 sources tables and 2 sources buckets, the ontology-engine table, and the metric-service
access-logs bucket), Terraform
cannot make `prevent_destroy` depend on `env`, so those resources have it in every environment,
and a plan that would destroy one of them fails. To tear down a dev or test environment on purpose, add a local override file to each affected root, run the destroy,
and delete the file. Terraform merges `lifecycle` arguments from `*_override.tf` files one by one, so
the override only lifts `prevent_destroy`. Never commit such a file, and never use it in prod.

```
# terraform/storage/teardown_override.tf (local only)
resource "aws_s3_bucket" "access_logs" {
  lifecycle {
    prevent_destroy = false
  }
}
resource "aws_s3_bucket" "data" {
  lifecycle {
    prevent_destroy = false
  }
}
```

In `terraform/authnz/`, the same file lists `aws_dynamodb_table` `roles`,
`resource_role_mappings`, `cache_invalidation` and `idempotency`; in `terraform/namespace/`,
`aws_dynamodb_table.namespaces`; in `terraform/serve/`, `aws_dynamodb_table.session_metadata`; in
`terraform/sources/`, `aws_dynamodb_table` `sources` and
`source_scan_jobs` and `aws_s3_bucket` `access_logs` and `data`; in `terraform/ontology/`,
`aws_dynamodb_table.ontology_engine`; in `terraform/metric-service/`, `aws_s3_bucket.access_logs`; in `terraform/web/`, `aws_s3_bucket.access_logs` (the UI
and CloudFront log buckets, which the CDK retains in prod).

The namespace root's DataZone resources also have `prevent_destroy`, in every environment, because
the CDK retains them on every stack delete (`RemovalPolicy.RETAIN`: DataZone refuses to delete a
domain that has projects, or an enabled form type). Tear them down the way `scripts/destroy.sh`
does: remove them from the state, destroy the rest, then force-delete the domain, which deletes
everything in it.

```
cd terraform/namespace
DOMAIN_ID=$(terraform output -raw domain_id)
terraform state list | grep '^awscc_datazone_' | while read -r a; do terraform state rm "$a"; done
# with the teardown_override.tf for the namespaces table in place
terraform destroy -var-file=../envs/<env>.tfvars
aws datazone delete-domain --identifier "$DOMAIN_ID" --skip-deletion-check --region <region>
```

An environment is a tfvars file: `envs/dev.tfvars` reproduces the CDK's dev defaults
(`resource_prefix = "coa"` from `DEFAULT_RESOURCE_PREFIX`, `env = "dev"` from `infra/cdk.json`,
`us-east-1`). Another environment, for example one deployed with
`cdk deploy -c env=beta -c resource_prefix=scl`, gets its own `envs/<env>.tfvars` with the same
values.

### Network root scope

The root covers the created-VPC mode, with or without the JDBC VPC peering the dev deployment
uses (`jdbc.tf`, the peering part of `JdbcConnectivity` in
`infra/lib/constructs/jdbc-connectivity.ts`). The peering variables carry the context keys' names:
`jdbc_peer_vpc_id`, `jdbc_peer_cidrs` (a list here, comma-separated there), `jdbc_peer_owner_id`
and `jdbc_peer_region`; empty, the root plans as without them. Set, they add:

- the peering connection from the VPC to `jdbc_peer_vpc_id`, with the stack tags;
- a route to each peer CIDR through it in each private route table;
- egress on 5432, 3306, 1433 and 5439 to each peer CIDR on the Lambda and connector groups (a rule
  the connector group already has from `connector_egress_cidrs` is not repeated, as in the CDK).

The SPARQL source egress group also gets 8182 to each `jdbc_peer_cidrs`
entry, with or without `jdbc_peer_vpc_id`, as in the CDK. The variables check what the stack
checks: `jdbc_peer_vpc_id` needs `jdbc_peer_cidrs`, and a peer CIDR must be an IPv4 network
address that does not overlap `vpc_cidr` (the CDK checks the overlap only with `vpc_cidr` set; its
default VPC would fail at deploy). A repeated CIDR gets one route here, where the CDK emits two and
the deploy fails. The stack writes no output or parameter for the peering, and sets no peering DNS
options. The peer side (accepting a cross-account or cross-region request, return routes, the
database security group) is outside the stack, as in the CDK; for tf-dev,
`tf-dev-fixtures-peering` does it (`ci/README.md`).

Not modelled yet:

- importing an existing VPC (`vpc_id`, `aoss_vpc_endpoint_id`);
- the Transit Gateway and PrivateLink modes (`jdbc_tgw_*`, `jdbc_privatelink_*`), including the
  SPARQL egress to `jdbc_tgw_cidrs`.

Resource names follow `prefixed()` in `infra/lib/context.ts`: `${resource_prefix}-${env}-<name>`.
The CDK reads `connector_egress_cidrs` as a comma-separated list, treats `connector_ocsp_egress`
as off only for the string `false`.

The AZs are resolved at plan time as a credentialed CDK synth resolves them
(`resolveAgentCoreAzNames` and `resolveEndpointServiceAzNames` in
`infra/lib/utils/agentcore-az.ts`, called from `infra/bin/app.ts`). In a region listed in
`agentcore_az_ids` (default: `us-east-1`, mirroring `AGENTCORE_RESTRICTED_AZ_IDS`), the VPC gets
the AZs whose zone ID AgentCore supports and that offer the `com.amazonaws.<region>.aoss`
endpoint, sorted by name, first two; the plan fails if fewer than two qualify. In any other
region it gets the first two AZs. A non-empty `availability_zones` overrides both. Zone names
map to physical zones per account, so two accounts can get different names for the same rule.
The AZs are looked up on every plan, as the CDK looks them up on every synth. If the AWS AZ list
changes, the AZ of a subnet by index can shift and force its replacement, so after the first apply
pin `availability_zones` in `envs/<env>.tfvars` to the resolved names.

### Storage, authnz, edge-waf and guardrail root scope

Each variable defaults to the CDK's value, so `envs/<env>.tfvars` sets only what the environment
changes.

- **storage:** `neptune_instance_class` (CDK context `neptune_instance_class`, default
  `db.r8g.large`), `aoss_min_ocu` and `aoss_max_ocu` (default 2 and 96, with the CDK's checks), and
  `ui_domain`, which prod requires, as the CDK does.
- **authnz:** `claims_mappings`, the IdP group to role grants seeded as GLOBAL mappings. The CDK
  builds them from the deploy config's `claimsMappings` and, on the COGNITO and SAML IdP types,
  adds the initial admin group (`Admin` → `platform-admin`); the default is that list for a deploy
  config without `claimsMappings`. **Set it to match the deploy config**: with an OIDC IdP or
  custom mappings, the default would seed a platform-admin grant the CDK does not create.

  ```
  # envs/<env>.tfvars, OIDC IdP with no initial admin group
  claims_mappings = []

  # envs/<env>.tfvars, custom mappings
  claims_mappings = [
    { group_value = "Admin", mapped_roles = ["platform-admin"] },
    { group_value = "data-team", mapped_roles = ["data-analyst"] },
  ]
  ```

- **guardrail:** `guardrail_tier` (default `classic`) and `guardrail_profile`, with the checks of
  `resolveGuardrailTier`.
- **edge-waf:** only the shared variables. The stack exists only when no existing CloudFront WebACL
  is given (`cloudfront_web_acl_id`); with one, this root is not applied.

Intentional differences from the CDK:

- **`ui_domain` alone sets the ontology-artifacts CORS origin** (`https://<ui_domain>`, otherwise
  `*`). The CDK uses the UI domain only when all five custom-domain keys are set.
- **Seed items:** removing a mapping from `claims_mappings` deletes its item; the CDK's custom
  resources have no delete handler and leave the item. The seed timestamps (`createdAt`,
  `updatedAt`, `grantedAt`) change only when that item's content changes (`time_static`); the CDK
  rewrites them on every deploy. `aws_dynamodb_table_item` creates an item with a conditional
  put, where the CDK overwrites it, so applying over a table that already holds a seed item (one
  the CDK seeded, for example) fails on that item: `terraform import` each existing item first,
  with the ID `<table name>,<PK value>,<SK value>` (the key values `authnz/seed.tf` builds, for
  example `coa-dev-roles,GLOBAL,ROLE#platform-admin`).
- **CDK scaffolding replaced natively**, so its traces are absent: no `autoDeleteObjects` Lambda,
  no bucket-policy statement granting it, and no `aws-cdk:auto-delete-objects` tag on the buckets.

### eni-warm, auth and vkg root scope

- **eni-warm:** the Lambda plus SPARQL-egress function, and the variables `graph_base_uri` and
  `event_source_prefix` (the `BrandEnvAspect` env vars).
- **auth:** the deploy config's IdP fields as variables (`idp_type`, `oidc_settings`,
  `saml_providers`, `oidc_providers`, `claims_mappings`, `initial_admin_email`,
  `cognito_custom_attributes`, `attribute_mapping`, `refresh_token_validity_hours`) and the
  context keys `callback_urls` and `logout_urls`, with the stack's checks. The federated OIDC
  client secrets are the sensitive `oidc_provider_client_secrets` map, keyed by provider name;
  pass it as `TF_VAR_oidc_provider_client_secrets`, never in a tfvars file. The secrets still
  end up in the state (and the CDK template holds them in plain text), so the state bucket must
  be secured as below.
- **vkg:** only the prebuilt-image mode: `vkg_image_uri`, `ecr_repository_arn` and
  `ecr_repository_name` are required (CDK context of the same names), and the image is built
  from them as `ContainerImage.fromEcrRepository` does. The `DockerImageAsset` mode, which
  builds `packages/vkg` during the deploy, is not modelled: Terraform builds no images. Other
  inputs: `lambda_reserved_concurrency` (default 5, 0 omits the reservation), `graph_base_uri`,
  `event_source_prefix`, and the `VkgStackProps` defaults `vkg_cpu`, `vkg_memory_mib`,
  `vkg_container_port`, `ontop_java_args`. A digest URI (`repo@sha256:<hex>`) becomes the tag
  `<hex>` here as in the CDK, so only a tag URI works on either side.

Intentional differences from the CDK:

- **Generated names:** the IAM roles and the VKG container log group get a Terraform-generated
  suffix after a recognizable prefix, where CloudFormation generates the whole name.
- **Admin user:** the CDK's custom resource adopts an existing user or group; Terraform fails on
  create and needs an `import`. Changing `initial_admin_email` replaces only the user; the CDK's
  delete of the old resource also deletes the shared `Admin` group. Terraform also corrects
  later drift of the user's attributes. `idp_type` must be COGNITO, SAML or OIDC; the CDK takes
  any other string as the Cognito path without the admin claims mapping.
- **VKG image rollout:** the custom resource that invokes the reload Lambda after a deploy is a
  `terraform_data` running `aws lambda invoke --invocation-type Event`, so the AWS CLI must be on
  the apply host with the same credentials. It reruns when the image URI or, for a reusable tag,
  the tag's digest changes (read from ECR at plan time, so the tag must exist); the CDK reruns on
  every deploy of a reusable tag, and those extra runs change nothing.
- **VKG log groups** are kept on destroy (`skip_destroy`), as the CDK keeps them; delete them by
  hand after tearing down a test environment. The VKG dashboard has no tags
  (`aws_cloudwatch_dashboard` takes none).

### Namespace root scope

The root covers what `infra/bin/app.ts` passes the stack: every optional `NamespaceStackProps`
value is set there, so their unset arms (no VKG cluster, Cloud Map namespace, ontology bucket or
ontology-engine endpoint) are not modelled. Inputs: `ui_domain` (the functions' `ALLOWED_ORIGIN`,
as in storage; prod requires it, as `allowedOrigin` does), `smus_admin_principal_arns` (the
principals the SMUS login role trusts, default the account's `Admin` role, with the stack's ARN
check) and `smus_require_mfa`, plus `graph_base_uri` and `event_source_prefix` as in vkg. The
ontology-engine endpoint is built as `infra/bin/app.ts` builds it.

Intentional differences from the CDK:

- **DataZone in awscc**, the CloudFormation types the CDK uses; the aws provider lacks the project
  profile, membership and owner resources and the project's profile id.
- **The CoaRelationalTable asset type** keeps the app's handler (`AssetTypeCrFn`,
  `infra/lib/lambdas/asset-type-handler.ts`). `aws_datazone_asset_type` replaces the asset type
  when the form-type revision changes, and DataZone refuses to delete a type in use, where the
  handler records a new revision in place and checks the pin. `aws_lambda_invocation` replaces the
  provider framework and its function; as `lifecycle_scope = "CRUD"` cannot set the
  CloudFormation `RequestType` the handler switches on, it sends the `Update` event (create or
  update) on every change of the form revision, and never the best-effort `Delete`: the asset type
  is deleted with the domain. An existing asset type of that name is adopted, as the handler's
  `Create` adopts it, and re-pinned if it pins another form revision.
- **Generated names:** the function roles get a Terraform-generated suffix after a recognizable
  prefix, as in vkg.
- **Teardown** needs the steps above; the CDK leaves the DataZone resources behind on its own.

### Serve root scope

The CDK app builds the serve stack only when the playground is on (the default) or, with
`-c playground=false`, when `-c serve=true` is set (`withServe` in `infra/bin/app.ts`). Apply this
root only in those deployments; `playground` (default `true`) is set to match, as it decides
whether the runtime role is published as `/<prefix>/<env>/serve/runtime-role-arn`.

The root covers the pre-built image mode only: `context_manager_image_uri` is required (CDK
context of the same name, with the checks of `parseEcrImageUri`), the runtime pulls that URI as
is, and the pull grant is on the repository parsed from it. The `DockerImageAsset` mode, which
builds `packages/context-manager` during the deploy, is not modelled. Other inputs:

- the deploy config's `bedrockLlmModelId`, `bedrockRouterModelId`, `bedrockEmbedModelId`,
  `allowedOverrideModels`, `docSignalMinScore` and `docSignalStandoutMargin` as
  `bedrock_llm_model_id`, `bedrock_router_model_id`, `bedrock_embed_model_id`,
  `allowed_override_models`, `doc_signal_min_score` and `doc_signal_standout_margin`, defaulting
  to the CDK defaults for a deploy config without them; set them to match the config. An unset
  router model follows `bedrock_chat_model_id` (the config's `bedrockChatModelId`, read only for
  this) outside the US, as `effectiveRouterModelId` does;
- `guardrail_tier` and `guardrail_profile` as in guardrail, and
  `graph_base_uri` and `event_source_prefix` as in vkg;
- the stack's context keys under their context names, with the stack's checks: the JDBC egress
  CIDRs (`jdbc_peer_cidrs`, `jdbc_tgw_cidrs`, lists here), the graph-source keys
  (`graph_source_neptune_clusters`, cluster resource ids only, and `serve_graph_tier1`), the
  governed-metric keys (`serve_tier1_route_seconds`,
  `serve_tier1_refresh_interval_s`, `serve_tier1_llm_matcher`), and the runtime settings it passes
  through as environment variables (timeouts, strategies, `cedar_fail_open_no_roles`,
  `serve_guardrails_disabled`, `router_enabled`, and the four SHACL switches
  `shacl_validation_enabled`, `shacl_blocking`, `shacl_graph_validation_enabled` and
  `shacl_dr_validation_enabled`, with the stack's true/1/yes, false/0/no check). A setting that is
  absent in the CDK unless given defaults to `null` here and is then absent from the runtime's
  environment too. As in the CDK, the apply fails when the runtime would get more than 50
  environment variables.

Not modelled: `-c deny_bedrock=true` (the `DenyBedrock` aspect, which no root models), the
`export:<name>` form of `graph_source_neptune_clusters`, the app's check that the model ids can be
invoked from the deploy region (`assertModelIdsInvocableFromRegion`), and `prefer_ipv4`, which
reaches only the Docker build. The runtime's subnets are the network root's private subnets: that
root pins the VPC to the AgentCore-supported AZs, so the stack's `agentCoreSupportedSubnets`
filter keeps every one of them.

Intentional differences from the CDK:

- **AgentCore in aws**: `aws_bedrockagentcore_agent_runtime` and `aws_bedrockagentcore_memory`
  carry every property the template sets. The runtime role keeps the CDK's split into an inline
  policy and an overflow managed policy, statement for statement.
- **ApplyGuardrail** on the Bedrock role lists its resources; the CDK writes a single resource as
  a string. IAM reads both the same.
- **The AgentCore security group** has `prevent_destroy`: the CDK retains it, replacement
  included, because the runtime's ENIs hold it for hours after the runtime is deleted. Tear the
  root down the way `scripts/destroy.sh` does: remove the group from the state, destroy the rest
  (with a `teardown_override.tf` lifting `prevent_destroy` on the session table, as above), and
  delete the group, tagged `<prefix>:teardown = delete-after-eni-release`, once AgentCore has
  released its ENIs.

  ```
  cd terraform/serve
  SG_ID=$(terraform state show -no-color aws_security_group.agentcore | awk '$1 == "id" {print $3}' | tr -d '"')
  terraform state rm aws_security_group.agentcore
  terraform destroy -var-file=../envs/<env>.tfvars
  # hours later, once the ENIs are gone
  aws ec2 delete-security-group --group-id "$SG_ID" --region <region>
  ```

- **Generated names:** the runtime, memory and function roles, the overflow policy and the security
  group get a Terraform-generated suffix after a recognizable prefix, as in vkg. The dashboard has
  no tags (`aws_cloudwatch_dashboard` takes none).
- **The Athena results bucket and the VKG endpoint** are read from the storage and vkg roots'
  CDK-named parameters (`/<prefix>/query/athena-results-bucket`, `/<prefix>/vkg/endpoint`), which
  hold the values `infra/bin/app.ts` passes as props; the ontology bucket name of
  `SHACL_ARTIFACTS_BUCKET` from the storage root's
  `/<prefix>/<env>/storage/ontology-artifacts-bucket-name`.

### MCP root scope

The CDK app builds the mcp stack only when both the serve stack and the playground are on
(`serve && playground` in `infra/bin/app.ts`): with `-c playground=false` there is no mcp stack,
even with `-c serve=true`. Apply this root only with the playground on (the default), after serve.
The web stack then reads `/<prefix>/mcp/runtime-arn` (its `mcpEnabled`); metric-service and
data-layer depend on the stack for ordering only. No other stack takes a prop or export from it,
so the root publishes only the CDK's two parameters, `/<prefix>/mcp/runtime-arn` and
`/<prefix>/mcp/runtime-role-arn`.

The root covers the pre-built image mode only: `context_manager_image_uri` is required (the CDK
context key serve reads too, with the checks of `parseEcrImageUri`), the runtime pulls that URI as
is, and the pull grant is on the repository parsed from it. The `DockerImageAsset` mode, which
builds `packages/context-manager` during the deploy, is not modelled, nor is `prefer_ipv4`, which
reaches only that build. The stack has no Lambda function, so there are no zips to build. The root
always deploys the namespaces-table read and grant and the metric tools' environment, as serve
does. Other inputs: `mcp_metric_write_tools` (default `false`; `true` sets
`MCP_METRIC_WRITE_TOOLS_ENABLED=true` on the runtime, which registers the metric tools that write or delete, as
CDK context `mcp_metric_write_tools=true` does), `deny_bedrock` (the DenyBedrock aspect's two Deny statements,
appended to the runtime role's policy as in the CDK; the app's embedding-model check is in the sources root), and
`graph_base_uri` and `event_source_prefix` as in vkg. The runtime's subnets are the network
root's private subnets, as in serve.

Intentional differences from the CDK:

- **AgentCore in aws**: `aws_bedrockagentcore_agent_runtime` carries every property the template
  sets; the runtime role's statements are the template's, in order.
- **The MCP security group** has `prevent_destroy`, as serve's AgentCore group, for the same
  reason. Tear the root down the same way:

  ```
  cd terraform/mcp
  SG_ID=$(terraform state show -no-color aws_security_group.mcp | awk '$1 == "id" {print $3}' | tr -d '"')
  terraform state rm aws_security_group.mcp
  terraform destroy -var-file=../envs/<env>.tfvars
  # hours later, once the ENIs are gone
  aws ec2 delete-security-group --group-id "$SG_ID" --region <region>
  ```

- **Generated names:** the runtime role and the security group get a Terraform-generated suffix
  after a recognizable prefix.

The rendered documents were compared with the synthesized template, in the default and
deny_bedrock modes, by a `terraform test` with a mocked provider (not committed): the role's
policy and trust policy, the runtime's environment and JWT authorizer, and the security group's
egress. All match.

### Sources root scope

The root covers what `infra/bin/app.ts` passes the stack, with each config branch of the stack as
a variable at its CDK default:

- **Pre-built images only:** `ecr_repository_arn`, `ecr_repository_name` and the three image URIs
  `sources_db_enrichment_image_uri`, `sources_kg_build_image_uri` and
  `sources_preprocessing_image_uri` are required (CDK context of the same names), and each image
  is built from them as `ContainerImage.fromEcrRepository` does (the repository's account and
  region, the part of the URI after its last `:` as the tag). The DockerImageAsset mode, which
  builds the three Dockerfiles during the deploy, is not modelled. The enrichment, preprocessing
  and KG build tasks run on x86_64, so the images must be linux/amd64.
- **Deploy config:** `bedrock_chat_model_id`, `bedrock_vision_model_id`, `bedrock_embed_model_id`,
  `bedrock_embed_dimensions` (`SourcesStackProps` from the SSM deploy config) and `ui_domain`
  (`allowedOrigin`, as in storage).
- **Context switches:** `deny_bedrock` (no guardrail reads or grants, and the DenyBedrock
  statements on every role), `guardrail_profile` with `guardrail_tier` (set as in the guardrail
  root), `graph_source_neptune_clusters` (cluster resource ids; the
  `export:<name>` form is not modelled), the preprocessing task's `vision_concurrency`,
  `vision_max_tokens`, `vision_page_limit` and `vision_max_output_mb_per_pdf`, the KG build's
  `extraction_num_threads_per_worker`, the ingestion admission limit
  `doc_ingestion_max_concurrency`, `db_scan_enrichment_timeout_minutes`,
  `doc_run_cleanup_quiescence_seconds`, `cdk_cfn_exec_role_name`, plus `graph_base_uri` and
  `event_source_prefix` as in vkg.

Intentional differences from the CDK:

- **CDK scaffolding replaced natively:** `autoDeleteObjects` by `force_destroy` as in storage; the
  two `Custom::CloudwatchLogResourcePolicy` custom resources (EventBridge writing the Databricks
  parameter audit log group) by `aws_cloudwatch_log_resource_policy`, under the CDK's policy
  names; the `Custom::LogRetention` groups (the ingestion trigger's, and the graph mode's) by
  `aws_cloudwatch_log_group` with `skip_destroy`.
- **Lake Formation admin:** the LakeFormationAdmin handler is kept (it appends the provisioner role
  to the data-lake admins without dropping the others), invoked by `aws_lambda_invocation` with the
  `Create` event, once per role ARN. Its `Delete` (removing the role from the admins) runs on
  destroy, or when the role ARN changes, as a destroy-time `local-exec` of `aws lambda invoke`
  with the physical id the handler returns, so the AWS CLI must be on the apply host with the same
  credentials; it is best effort, as in the handler.
- **DenyBedrock** is one managed policy attached to every role, where the CDK appends the same two
  statements to each role's policy.
- **ApplyGuardrail** grants list their resources (the guardrail and, when set, the guardrail
  profile); the CDK writes a single resource as a string. IAM reads both the same.
- **Generated names:** the IAM roles and the three reaper rules get a Terraform-generated suffix
  after a recognizable prefix, where CloudFormation generates the whole name; the Lake Formation
  admin function is `<prefix>-<env>-sources-lf-admin`, the metric filters
  `<prefix>-<env>-sources-<construct id>`, and the extracted-files lifecycle rule
  `expire-extracted` (the CDK's has no id).
- **Metric filters** have `unit = "None"`: the aws provider always sends a unit, and CloudWatch
  treats `None` as no unit, which the CDK leaves unset.
- **Queues** set `max_message_size` to 1 MiB, the SQS default the CDK gets by leaving it unset;
  the aws provider would otherwise send 256 KiB.
- **Claim-release log groups on an existing deployment:** the claim-release metric filters need
  the log groups of the graph verify, sources API and delete worker functions, which Lambda has
  usually created already for the last two; `terraform import` those before the first apply
  (`aws_cloudwatch_log_group.claim_release["SourcesApi"]`,
  `["SourceDeleteWorker"]`, ID the group name `/aws/lambda/<function name>`). The CDK's custom
  resource adopts an existing group. The same holds for the ingestion trigger's log group, which
  the slot-reconciliation metric filter needs in every mode: on a deployment whose trigger has
  already run, import `aws_cloudwatch_log_group.doc_ingestion_trigger`
  (`/aws/lambda/<prefix>-<env>-sources-doc-ingestion-trigger`) before the apply.
- **Log groups:** the three task log groups and the parameter audit group are kept on destroy in
  prod (`skip_destroy`), where the CDK retains them. The dashboards have no tags.

The rendered documents were compared with the synthesized template, in the default, graph and
deny_bedrock modes and in prod with every preprocessing and admission key set, by a `terraform
test` with a mocked provider (not committed): every IAM policy
and trust policy, the four state machine definitions, both dashboard bodies, every function's and
container's environment and settings, the images, the queue policies, the event patterns, the
event source mappings, the SSM parameters, the metric filters and every alarm. All match, apart
from the ApplyGuardrail list above.

### Ontology root scope

The root covers what `infra/bin/app.ts` passes the stack, with each config branch as a variable at
its CDK default:

- **Pre-built image only:** `ontology_engine_image_uri`, `ecr_repository_arn` and
  `ecr_repository_name` are required (CDK context of the same names), and the image is built from
  them as `ContainerImage.fromEcrRepository` does (the repository's account and region, the part
  of the URI after its last `:` as the tag, `latest` if empty). The task runs on x86_64, so the
  image must be linux/amd64. The `fromAsset` mode, which builds
  `packages/ontology-engine/Dockerfile` during the deploy (and the `prefer_ipv4` build args that
  reach only it), is not modelled.
- **Deploy config:** `bedrock_embed_model_id`, `bedrock_embed_dimensions`,
  `bedrock_induction_llm_model_id`, `bedrock_chat_model_id`, `bedrock_grounding_llm_model_id`
  (null follows the chat model, as in the stack) and `bedrock_rule_model_id` (null keeps the CDK default inside
  the US and follows the chat model elsewhere, as `effectiveRuleModelId` does), and `ui_domain` (`allowedOrigin`, as in
  storage). Set them to match the deploy config. The app's check that the models can be invoked
  from the region (`assertModelIdsInvocableFromRegion`) is not modelled.
- **Context switches:** `deny_bedrock` (no guardrail grants, parameter or `GUARDRAIL_SSM_PARAM`,
  and the DenyBedrock statements on the three roles), `guardrail_profile` with `guardrail_tier`
  (set as in the guardrail root), `oops_endpoint` (https only, as the stack checks
  it), plus `graph_base_uri` and `event_source_prefix` as in vkg.
- **`OntologyStackProps` defaults:** `ontology_cpu` (8192), `ontology_memory_mib` (32768),
  `ontology_container_port` (8001) and `ontology_desired_count` (1). The network root's ingress
  rule on the ECS group, which this stack adds in the CDK, stays in the network root on port
  8001, as does the namespace root's ontology-engine endpoint.

The api and data-layer stacks read `/<resource_prefix>/ontology-engine/api-fn-arn`, which this
root writes at its CDK name; the mcp stack builds the proxy's ARN from its name
(`<prefix>-<env>-ontology-api-proxy`).

Intentional differences from the CDK:

- **CDK scaffolding replaced natively:** the OOM rule's `Custom::CloudwatchLogResourcePolicy` (an
  AwsCustomResource with its provider function and role) by `aws_cloudwatch_log_resource_policy`
  under the CDK's policy name, and the API proxy's `Custom::LogRetention` (no retention, the group
  left on delete) by `aws_cloudwatch_log_group` with `skip_destroy`. Lambda creates that group on
  the function's first run, so on an existing deployment `terraform import` it first
  (`aws_cloudwatch_log_group.api_proxy`, ID `/aws/lambda/<prefix>-<env>-ontology-api-proxy`).
- **DenyBedrock** is one managed policy attached to the three roles, as in sources.
- **The service apply waits for a steady state** (`wait_for_steady_state`), as CloudFormation
  waits for the service to stabilize; the circuit breaker's rollback fails the apply.
- **Generated names:** the three IAM roles and the DenyBedrock policy get a Terraform-generated
  suffix after a recognizable prefix; the metric filters are `<prefix>-<env>-ontology-<construct
  id>`, with `unit = "None"` as in sources. The dashboards have no tags.

The rendered documents were compared with the synthesized template, in the default (also with
`oops_endpoint` and `guardrail_profile`) and deny_bedrock modes, by a `terraform test` with
a mocked provider (not committed): the three role policies and the DenyBedrock statements, the
container environment, image, health check and task size, the proxy's environment, the AOSS
policy, the OOM event pattern, target and log resource policy, both dashboard bodies, the alarm
names and the SSM parameters. All match. The grounding-distinct arm of the dashboards (a
grounding model other than the chat model) was checked against the stack source only.

### Api root scope

The root covers every arm of the stack as a variable at its CDK default: the custom domain
(`ui_domain`, `ui_cert_arn`, `api_domain`, `api_cert_arn`, `hosted_zone_id`, all five or none, with
the app's certificate-region checks; set, a REGIONAL TLS 1.2 domain, its base path mapping and an
alias A record, and the execute-api endpoint disabled), `api_web_acl_id` (an existing REGIONAL
WebACL; empty, the stack's own), `api_gateway_cloudwatch_role`, the route switches `playground` and
`serve` (the data-layer routes), `deny_bedrock`, plus `graph_base_uri` and `event_source_prefix` as in
vkg. Data tracing on the stage is on only for `env = "dev"`, as in the stack. The stack has no
container image.

Set `query_integration_timeout_s` in the shared environment tfvars to configure the evaluate-metrics and compile POST integration budgets and their handlers. The default is 29 seconds. Values above 29 and up to 120 seconds require `api_endpoint_type = "REGIONAL"` and a sufficient API Gateway integration timeout quota in the deployment Region. Apply the api, data-layer, metric-service and serve roots with the same tfvars.

**Before `plan`**, generate the OpenAPI specs and build the zips: the REST API is defined from
`smithy-generated/openapi/openapi/ControlPlaneService.openapi.json` and
`DataLayerService.openapi.json`, which are generated and not committed. From the repository root:

```
scripts/smithy-generate.sh
node terraform/scripts/build-lambda-assets.mjs api -c env=<env> -c resource_prefix=<prefix>
```

The root builds the API definition from the two specs as the stack does at synth time
(`infra/lib/utils/api-utils.ts`): the `${CorsOrigin}` substitution, the per-method path merge, one
Lambda proxy integration per route (which declares no response headers: its Lambda's go out), the
GET /health mock with the security response headers it maps, and the authorizer parameters, and it
fails `plan` on the stack's wiring checks (a spec path left on the
501 stub, a route the spec lacks). The route table (`route_parameters` in `api/api.tf`) mirrors
`apiSsmPathHandlers` in `infra/lib/api-routes.ts`: change both together. The routes read their
Lambda ARNs at the CDK's parameter names (`/<prefix>/namespace/*-fn-arn`,
`/<prefix>/sources/api-fn-arn`, `/<prefix>/ontology-engine/api-fn-arn`), as the CDK's deploy-time
SSM references do. The metric and data-layer routes need nothing from those later stacks: as in the
CDK, their ARNs are built from the function names (`<prefix>-<env>-metric-api`,
`<prefix>-<env>-data-layer-api`) and invoked through an integration role, which API Gateway accepts
before the functions exist. A changed definition gets a new deployment (a trigger on the
definition's hash, as the CDK names the deployment by it); an unchanged one plans nothing. The
stage moves to a new deployment through a `terraform_data` running `aws apigateway update-stage`
(the stage itself ignores its deployment, which the web root's redeploy changes), so the AWS CLI must
be on the apply host with the same credentials.

The web stack takes the API's URL, id and stage name (props, CloudFormation exports in the CDK); the
root publishes them as `/<prefix>/<env>/api/url`, `rest-api-id` and `stage-name`, plus
`deployment-id`, which changes with the definition and which the web root reads to re-apply its
CORS patch. metric-service
and data-layer depend on the stack for ordering only.

Intentional differences from the CDK:

- **CDK scaffolding replaced natively:** the cache-invalidation function's `Custom::LogRetention`
  (30 days, the group left on delete) by `aws_cloudwatch_log_group` with `skip_destroy`. On an
  existing deployment `terraform import` it first (`aws_cloudwatch_log_group.cache_invalidation_fn`,
  ID `/aws/lambda/<prefix>-<env>-cache-invalidation`).
- **The WAF rules** are passed as `rule_json`, the template's rules as JSON, because the aws
  provider's rule blocks no longer take `ExcludedRules`; the provider does not detect drift in
  them. The WebACL gets a generated name after `<prefix>-<env>-api-waf-`, where CloudFormation
  generates the whole name.
- **Gateway responses** are not recreated when the definition changes: putting the definition
  resets them to the definition's own, which carry the same CORS origin, security headers and
  template (`definition_gateway_responses`, as `addGatewayResponseParameters` in the CDK), and a
  replacement would be create-before-destroy, as the deployment that depends on them is, so
  deleting the deposed response would reset its successor to API Gateway's defaults.
- **DenyBedrock** is one managed policy attached to every role, as in sources.
- **The CloudWatch role and API Gateway account setting** are retained by the CDK. Before a
  destroy, `terraform state rm aws_iam_role.cloudwatch aws_iam_role_policy_attachment.cloudwatch
  aws_api_gateway_account.this` to keep them, or the region's other REST APIs lose their logging
  role.
- **Generated names:** the function roles, the integration role and the CloudWatch role get a
  Terraform-generated suffix after a recognizable prefix. The dashboard has no tags.

The rendered values were compared with the synthesized template, in the default mode, the
custom-domain mode (prod, an existing WebACL, no CloudWatch role), the
no-playground mode and `deny_bedrock`, by a
`terraform test` with a mocked provider (not committed): the API definition (equal as JSON, all
85 paths), the method settings, the WAF rules, the dashboard body, both function policies,
environments and VPC settings, the DLQ policy, the access-log format, the gateway responses, the
invoke permissions, the integration role and the DenyBedrock attachments. All match. The
per-operation throttles key their method path with every `/` escaped as `~1`, as the stage stores
the CDK's, and are created before the wildcard setting, which API Gateway copies into a new
override (both checked against a deployed CDK stage).

### Metric-service root scope

The root covers what `infra/bin/app.ts` passes the stack, with each config branch as a variable at
its CDK default. The stack has no container image.

- **Deploy config:** `bedrock_embed_model_id` (`bedrockEmbedModelId`) and `metric_grant_mode`
  (`metricGrantMode`, `strict` or `report`), plus `metric_grant_report_until` (CDK context of the
  same name), which report mode requires, with the stack's date check. Set them to match the
  deploy config. Report mode adds `METRIC_GRANT_REPORT_UNTIL` and the two report-mode alarms.
- **EvaluateMetrics SQL route:** its Athena, Glue, S3 and Lake Formation grants and the
  120-second timeout are always deployed.
- **Context switches:** `metric_api_data_buckets` and `metric_api_glue_databases` (lists here,
  with the stack's name checks), `graph_source_neptune_clusters` and `metric_api_graph_neptune_endpoint`
  (with the app's checks; the `export:<name>` forms are not modelled), `deny_bedrock`,
  `playground` (off, the metric API role is published as `/<prefix>/<env>/serve/runtime-role-arn`,
  the query consumer the sources pipeline grants, which the serve root writes otherwise),
  `ui_domain` (`allowedOrigin`, as in storage), plus `graph_base_uri` and `event_source_prefix`
  as in vkg.

The AOSS endpoint group's ingress rule from the Lambda group, which the stack adds, stays in the
network root, as CloudFormation puts it in the network stack. The stack writes
`/<prefix>/metric/api-fn-arn` at its CDK name; no stack reads it. Its consumers name the function
instead (`<prefix>-<env>-metric-api`): the api root's metric routes, through the integration role
whose grant names that unqualified ARN, the mcp root's direct invoke and the namespace root's
deletion pipeline. The web stack takes nothing from it.

Intentional differences from the CDK:

- **CDK scaffolding replaced natively:** `autoDeleteObjects` by `force_destroy` as in storage (the
  OSI bucket in every environment, the access-logs bucket outside prod, which the CDK retains in
  prod and which has `prevent_destroy` here); the two `Custom::LogRetention` log groups the metric
  filters read (no retention, left on delete) by `aws_cloudwatch_log_group` with `skip_destroy`.
  Lambda creates those groups on a function's first run, so on an existing deployment `terraform
  import` them first (`aws_cloudwatch_log_group.fn["MetricApiFn"]` and `["ImportWorkerFn"]`, ID
  `/aws/lambda/<prefix>-<env>-metric-api` and `-metric-import-worker`).
- **The import-drain guard** (`Custom::MetricImportOwnerFormat`, `importDrainGuard` in
  `infra/lib/utils/metric-grant-upgrade.ts`) keeps the app's handler, invoked by
  `aws_lambda_invocation` with the `Create` event in place of the provider framework and its
  function. It runs once, as the CDK's never-changing properties run it once, and fails the apply
  while an import is still `IN_PROGRESS`. Its `Delete` does nothing, so none is sent. The three
  function roles wait for it; the CDK orders the metric API and worker after it.
- **DenyBedrock** is one managed policy attached to the four roles, as in sources. The CDK also
  appends it to its scaffolding roles, which do not exist here.
- **Generated names:** the four roles get a Terraform-generated suffix after a recognizable prefix;
  the import-drain function is `<prefix>-<env>-metric-import-drain-check`, the metric filters
  `<prefix>-<env>-metric-service-<construct id>` (with `unit = "None"` as in sources) and the OSI
  lifecycle rule `expire-osi` (the CDK's has no id). The queues set `max_message_size` to 1 MiB as
  in sources. The dashboard has no tags.

The rendered values were compared with the synthesized template, in the default, with
both extra-name lists, with clusters and the graph endpoint, playground-off,
deny_bedrock, prod (with `ui_domain`) and report modes (report with a non-default embedding model),
by a `terraform test` with a mocked provider (not committed): every role policy, managed policy
and DenyBedrock attachment, every function's environment and settings, the event source mappings,
the queues and their policies, the buckets' CORS, lifecycle, logging, versioning and policies,
the table, every alarm, the metric filters, the dashboard body, the AOSS policy, the SSM
parameters, the drain guard's properties and the output. All match.

### Data-layer root scope

The CDK app builds the data-layer stack only with the serve stack (`withServe` in
`infra/bin/app.ts`: the playground on, the default, or `-c serve=true`); apply this root only in
those deployments, after serve and ontology, whose CDK parameters it reads
(`/<prefix>/serve/runtime-arn`, `/<prefix>/ontology-engine/api-fn-arn`), and after api and, with
the playground on, mcp, which the CDK orders before it. Inputs: `ui_domain` (`allowedOrigin`, as in
storage), `deny_bedrock` (one managed policy, as in
sources) and `graph_base_uri` and `event_source_prefix` as in vkg. The stack has no container
image.

The stack writes `/<prefix>/data-layer/api-fn-arn` at its CDK name; no stack reads it. The api
root's data-layer routes name the function (`<prefix>-<env>-data-layer-api`) through the same
integration role as the metric routes; no other stack takes anything from it. The role gets a
Terraform-generated suffix after a recognizable prefix.

The rendered values were compared with the synthesized template, in the default,
serve-only (`-c playground=false -c serve=true`), deny_bedrock and prod modes, by a `terraform
test` with a mocked provider (not committed): the role policy and managed policies, the function's
environment and settings, the DenyBedrock statements, the SSM parameter and the output. All match.

### Web root scope

The root covers every arm of the stack as a variable at its CDK default: the custom domain (the
five keys as in api; the web stack uses them only when all five are set: the distribution then
serves `ui_domain` with `ui_cert_arn` under TLS 1.2, alias A and AAAA records are created, and
`apiEndpoint` is `https://<api_domain>`), `cloudfront_web_acl_id` (an existing CLOUDFRONT WebACL;
empty, the one edge-waf publishes at `/<prefix>/edge/cloudfront-web-acl-arn`, read in us-east-1
through a provider alias), `content_security_policy`, `edge_auth_version_arn` (the Lambda@Edge
viewer-request authorizer on every behavior, plus the uncached `/__auth/*` behavior),
`playground` and `serve` (which runtime ARNs reach runtime-config.json), and the runtime-config
flag `evaluate_panel`. The IdP arm
(Cognito or direct OIDC) and the federated provider names come from the auth root
(`/<prefix>/<env>/auth/idp-type`, `federated-provider-names`); the API URL, id and stage from the
api root, the Context Manager runtime ARN from serve (`/<prefix>/<env>/serve/runtime-arn`), and the
issuer, client id, user pool id, hosted-UI prefix and MCP runtime ARN from the CDK's parameters.
The stack has no Lambda function and no container image.

**Before `plan`**, build the frontend, as `cdk deploy` does: from the repository root, with the
dependencies installed, `pnpm nx run coa-web-app:build` writes `packages/web-app/dist`. Every file
there is uploaded under its own key (a content type guessed as the deployment's `aws s3 sync`
guesses it), and `runtime-config.json` is written from the root's inputs, so no hand staging is
needed. The repo-root `VERSION` file is the config's `version`.

`runtime-config.json` has the keys of `buildRuntimeConfig` (`web-stack.ts`) in its order: always
`region`, `stage`, `authority`, `clientId`, `groupClaim`, `scope` and `apiEndpoint`; `serveRuntimeArn` with the serve
stack, `mcpRuntimeArn` with the mcp stack, `version` when the file is not empty; and
`evaluatePanel` only when on. A file
change or a config change invalidates `/*` on the distribution and waits for it.

Intentional differences from the CDK:

- **CDK scaffolding replaced natively:** the `BucketDeployment` (its handler, AWS CLI layer and
  role) by one `aws_s3_object` per file plus the config object; a file removed from `dist` is
  deleted, as the deployment prunes. The invalidation and the three patches below are
  `terraform_data` running the AWS CLI, so the CLI must be on the apply host with the same
  credentials (`cloudfront:CreateInvalidation`, `cognito-idp:UpdateUserPoolClient`, and
  `apigateway` PUT and POST on the REST API). `ReadCloudFrontWebAcl` (a cross-region
  `AwsCustomResource`) is a `data "aws_ssm_parameter"` on the us-east-1 provider, so edge-waf
  must be applied first. `autoDeleteObjects` is `force_destroy`.
- **A missing build fails the plan**: the CDK uploads only runtime-config.json when
  `packages/web-app/dist` is missing, which leaves an empty site.
- **The Cognito callback patch** (`UpdateCognitoCallbacks`, Cognito and SAML only) sends the
  same `updateUserPoolClient` call. It is a full replacement, so as in the CDK it resets what it
  leaves out (the refresh-token validity among them) to the API defaults. The auth root ignores
  changes to the patched attributes (`callback_urls`, `logout_urls` and the refresh-token
  validity), so applying it again keeps the patch; as in the CDK, the web client's refresh-token
  validity is the API default once web has run, whatever `refresh_token_validity_hours` says.
- **The API CORS patch** (`UpdateApiCors4XX`, `UpdateApiCors5XX`, `RedeployApi`) puts the two
  gateway responses with the site origin, then deploys the stage, in that order (the CDK's three
  resources run unordered). It runs when the call changes; the CDK redeploys on every deploy, as
  its physical id is a timestamp. The api root ignores changes to the responses' parameters and to
  the stage's deployment, so applying it again keeps the patch and the stage on the redeployment.
  A definition change resets the responses to the definition's own, the api root's keys, and
  makes a new deployment, without recreating the responses: deleting a replaced one would reset
  its successor to API Gateway's defaults. Web reads the published deployment id
  (`/<prefix>/<env>/api/deployment-id`) and patches them again on its next apply, so apply web
  after api.
- **Generated names:** the origin access control and the origin id are
  `<prefix>-<env>-web-ui-bucket`, where the CDK derives them from the construct path.

The rendered values were compared with the synthesized templates, in the default mode (dev,
Cognito, serve and mcp, the edge-waf WebACL), a direct-OIDC mode (no serve or mcp, all four flags,
an existing WebACL), a prod custom-domain mode (SAML with two federated providers, serve without
mcp, the edge authorizer) and a custom-CSP mode, by a `terraform test` with a mocked provider and a
stubbed AWS CLI (not committed): the CSP, runtime-config.json (byte for byte), the uploaded keys, the three
patch calls, the WebACL, aliases, certificate, behaviors and edge associations, the bucket names
and UI bucket policy, and the alias records. All match.

### Security-group rule shape

The workload groups keep every rule as a separate resource (the reason is in the
`security-groups.tf` header); the endpoint groups in `endpoints.tf` keep inline rules. The aws
provider strips a new group's default allow-all egress, so the group the CDK leaves open
(`allowAllOutbound`) gets it back as an explicit rule (`authorizer/all`).

Renaming a deployed resource needs a `moved` block, or Terraform destroys it and creates it again
(for a security-group rule: a duplicate-rule error or an egress gap). `network/moved.tf` carries
the egress rules that moved into `awscc_ec2_security_group_egress.cidr`.

The roots mix `aws_*` and `awscc_*` resource types to stay close to the CloudFormation types in
the CDK template. Changing the type of a deployed resource needs a `removed` block (keeping the
resource) plus an `import`, or Terraform recreates it.

The awscc provider compares what the API reads back against the configuration positionally and as
plain strings, so a list or JSON string the API normalizes shows a change on every plan. Where
that happens the root either uses the `aws_*` resource, which compares the JSON semantically (the
two OpenSearch Serverless security policies in storage), or, where the `aws_*` resource lacks a
feature in use, writes the value in the order the API returns it (the guardrail filters and topic
examples, see `guardrail/main.tf`).

## Deploying a stack

Needs Terraform 1.10 or later (S3-native state locking).

```
cd terraform/network
terraform init \
  -backend-config="bucket=<state bucket>" \
  -backend-config="key=<resource_prefix>/<env>/<region>/network.tfstate" \
  -backend-config="region=<region>" \
  -backend-config="encrypt=true" \
  -backend-config="use_lockfile=true"
terraform plan -var-file=../envs/<env>.tfvars -out=network.tfplan
terraform apply network.tfplan
```

A root whose stack has bundled Lambda code (`bundlePython`, `NodejsFunction`) needs its zips
built before `plan`, as `cdk deploy` bundles them before it deploys. The CDK builds them: from
the repository root, with the dependencies installed and the packages built as `scripts/deploy.sh`
does (`pnpm install --frozen-lockfile`, `pnpm nx run-many -t build`), AWS credentials for the
synth's lookups, and the context flags the deploy passes:

```
node terraform/scripts/build-lambda-assets.mjs namespace -c env=<env> -c resource_prefix=<prefix>
```

It runs `cdk synth <prefix>-<env>-namespace --exclusively` into `terraform/build/cdk.out` and
writes `terraform/build/namespace/<construct id>.zip` for every function of the stack, which the
root reads with `filebase64sha256`. The zips are deterministic, so a rebuild of unchanged code
plans no change. namespace, serve, sources and ontology need it (serve: `build-lambda-assets.mjs
serve`, with `-c context_manager_image_uri=<uri>` as in its deploy; sources: `node
terraform/scripts/build-lambda-assets.mjs sources` with the deploy's `-c` context) and
ontology (`build-lambda-assets.mjs ontology`, with the deploy's `-c ontology_engine_image_uri`,
`-c ecr_repository_arn` and `-c ecr_repository_name`, so the synth stages no image) and api
(`build-lambda-assets.mjs api`, which also needs the generated OpenAPI specs, see the api scope),
metric-service (`build-lambda-assets.mjs metric-service`, with the deploy's `-c` context) and
data-layer (`build-lambda-assets.mjs data-layer`); eni-warm's inline handler, vkg's
`infra/lambda/vkg-reload` directory, sources' two plain directories and metric-service's
import-drain handler are zipped by `data "archive_file"` at plan time. A function with a pre-built image
has no zip. web has no function but needs the built frontend (see the web scope).

### Upgrading an existing deployment

- **Primary guardrail.** Cloud Control cannot update `awscc_bedrock_guardrail.primary` in place (it fails with
  `RegexesConfig: expected minimum item count: 1`), so the guardrail root now replaces it whenever its arguments change.
  The first apply after this change only creates the trigger, so if that plan updates the guardrail in place, apply
  once with `-replace=awscc_bedrock_guardrail.primary`. The replacement gets a new guardrail id, which the roots that
  read it pick up from SSM when they are next applied.
- **Removed variables.** `evaluate_api`, `metric_interchange` and `graph_sources` are gone from every root: the
  governed-metrics API, metric interchange and graph sources are always deployed. In the serve root,
  `serve_evaluate_api_url` is gone too: serve invokes the metric API function directly and always gets its ARN and
  the invoke grant. Passing one with `-var` is an error (in a tfvars file, a warning), so remove them.
- **CDK-only settings.** These CDK context keys have no Terraform variable, so Terraform deployments keep serve's and
  the metric API's code defaults for them: `governed_refusal_policy`, `tier1_max_members`,
  `tier1_llm_match_confidence`, `tier1_matcher_guardrail`, and the graph metric planner keys `metric_graph_max_members`,
  `metric_graph_anchor_segments`, `metric_graph_join_order`, `metric_graph_flat_reads` and `metric_graph_simple_reads`.
  The timeout keys that do have variables are `resolve_timeout_s`, `serve_tier1_route_seconds` and
  `serve_tier1_llm_matcher` (serve root), `metric_api_timeout_s`, `metric_api_memory_mb`, `metric_mcp_budget_s` and
  `metric_graph_source_timeout_s` (metric-service root) and `mcp_cm_invoke_timeout_s` (mcp root).
- **Network root.** The SPARQL source egress rule (8182) is always present, where `graph_sources = false` gave the
  group the CDK's no-egress placeholder rule; the first apply replaces that rule. The VKG ingress on 8080 from the
  VPC CIDR, which earlier network roots had, is no longer modelled, so the apply removes it, as the CDK does.
- **Sources root.** Lambda already created some of this root's log groups, so import each one that exists once,
  before the first apply (`<prefix>` is `<resource_prefix>-<env>`; see [Sources root scope](#sources-root-scope)).
  The dev pipeline does this itself — `scripts/ci/tf-dev-deploy.sh` imports whichever of these groups is
  not yet in state before it applies the sources root — so the commands below are for applying by hand or
  from another pipeline:

  ```bash
  terraform import 'aws_cloudwatch_log_group.claim_release["SourcesApi"]' /aws/lambda/<prefix>-sources-api
  terraform import 'aws_cloudwatch_log_group.claim_release["SourceDeleteWorker"]' /aws/lambda/<prefix>-sources-delete-worker
  terraform import 'aws_cloudwatch_log_group.claim_release["GraphVerify"]' /aws/lambda/<prefix>-sources-graph-verify
  terraform import aws_cloudwatch_log_group.doc_ingestion_trigger /aws/lambda/<prefix>-sources-doc-ingestion-trigger
  ```
- **Network state key.** A network root still on `<env>/network.tfstate` needs `terraform init -migrate-state`
  first (see [State backend](#state-backend)).

### State backend

One S3 bucket per account holds the state of every environment and stack, with S3-native
locking (`use_lockfile = true`, no DynamoDB table). Each root's state has its own key,
`<resource_prefix>/<env>/<aws_region>/<stack>.tfstate`, so two prefixes or regions in one account
never share a state. A network root initialized under the earlier key, `<env>/network.tfstate`,
keeps its state there: re-initialize it with the new `-backend-config="key=..."` and
`terraform init -migrate-state`, which copies the state to the new key. Initializing the new key
without `-migrate-state` starts from an empty state, and the next plan would create a second
VPC. The bucket is created once per account by a bootstrap step, as
`cdk bootstrap` creates the CDK assets bucket: `scripts/ci/tf-state-bootstrap.sh` (the
`tf-state-bootstrap` CI job, which runs before every `deploy-tf-dev`) creates it, or completes an existing one. The bucket needs:

- versioning, to recover an overwritten or corrupted state;
- default encryption, SSE-KMS (at least SSE-S3), as the state holds resource attributes in plain
  text;
- Block Public Access on all four settings;
- a bucket policy that denies requests without TLS (`aws:SecureTransport` false);
- access to the state keys only for the principals that plan and apply the roots.

## Verification against the CDK

The network, storage, authnz, edge-waf and guardrail roots were deployed next to their CDK
stacks, both with the dev defaults in us-east-1 and in
separate accounts, and the two deployments were compared resource by resource with read-only
calls, normalizing account ids, generated ids and deploy timestamps. A `terraform plan` straight
after the apply showed no changes for every root.

- **network:** the VPC, subnets, route tables, NAT and internet gateway, VPC endpoints, security
  groups (including the VPC default group) with their rules, and the Cloud Map namespace.
- **storage:** the Neptune cluster and instance, the OpenSearch Serverless collection, collection
  group and security policies, and the buckets (encryption, public access block, versioning,
  lifecycle, logging, CORS, ownership, ACL and the TLS-only policy).
- **authnz:** the DynamoDB tables and their seed items, timestamps excluded.
- **edge-waf** and **guardrail:** the CloudFront WAF and the Bedrock guardrails.
- **SSM:** the parameters the CDK writes; the Terraform-only cross-stack parameters are extra by
  design.

The expected differences: the generated names of the endpoint security groups (neither side sets
a name), the AZ names (zone names map to physical zones per account, for the same zone selection),
and the `autoDeleteObjects` traces on the CDK buckets listed above. Prod, the retained-data
`prevent_destroy`, upgrades and the stacks that consume these values were not part of the
comparison.

The eni-warm, auth and vkg roots were then deployed and compared the same way, together with the
five roots above, with one prebuilt VKG image pushed to both accounts:

- **eni-warm:** the functions (configuration, code hash, VPC, environment) and their roles.
- **auth:** the user pool (schema, policies, MFA, recovery), domain, both clients (flows, scopes,
  URLs, token lifetimes) and the admin user with its group membership, for the COGNITO IdP type.
  The SAML and OIDC arms were checked against the synthesized templates only.
- **vkg:** the ECS cluster, the task definition with its roles and policies, the reload function,
  the EventBridge rules and targets, the alarms, the dashboard and the log groups.

Further expected differences: the CDK's scaffolding functions and their log groups (absent in
Terraform), the default tags on the reload function's log group (the CDK's `LogRetention` creates
it untagged), an ECS placement attribute CloudFormation's empty container fields add, and the
order of the guardrail topic examples (see `guardrail/main.tf`).

### Running the drift check locally

`make tf-drift-check` (narrowed with `CASE=dev` and `ROOTS=sources`) needs:

- **cdk-tf**: the CLI on `PATH`, or named by `CDK_TF`. Install it from the cdk-tf project's package
  registry at the version CI pins, or point `CDK_TF` at a local cdk-tf build, for example
  `CDK_TF="node /path/to/cdk-tf/packages/cli/dist/index.js"`.
- **Terraform** new enough for `terraform test` mock providers; the check is proven on 1.17.1.
- **The synth inputs**: `pnpm install` and `make generate`, as for `cdk synth`. The target does not
  run them.
- **Providers** for `terraform init`: registry access, or a plugin cache at
  `TF_PLUGIN_CACHE_DIR` (default `~/.terraform.d/plugin-cache`) that already holds every provider
  the roots pin.
- **Scratch disk and time**: a few GB of scratch disk (a temporary directory, removed when the run
  ends), and roughly five to eight minutes per case, an estimate.

`make tf-drift-check` runs `PYTHONPATH=scripts/terraform python3 -m drift`, which takes:

| Flag | Meaning |
|---|---|
| `--case NAME` | Run only this case of `terraform/drift/cases.json`; repeatable. Still reports generated stacks without a hand root; does not report stale allowlist entries or map pairs on its own (see `--reconcile-stale`). |
| `--root NAME` | Run only this root; repeatable. A `--root`-narrowed run does not report stale allowlist entries, stale map pairs, or generated stacks without a hand root. |
| `--cdk-tf CMD` | The cdk-tf command, split like a shell word list; default `$CDK_TF`, else `cdk-tf`. |
| `--terraform PATH` | The terraform binary; default the one on `PATH`. |
| `--work DIR` | Use and keep this scratch directory (each case's `cdk.out`, the generated roots, the copied hand roots and their mock state) for inspection; it is printed on stderr. Without it a temporary directory is used and removed. |
| `--report FILE` | Also write the result as JSON: `drift` (each difference), `stale` (each stale entry), and `used` (each entry a plain run matched against a difference — not written by `--reconcile-stale`'s own report, which has nothing further to reconcile against). |
| `--reconcile-stale FILE` | Repeatable; takes no `--case`, `--root` or `--work`. Replaces the run entirely: reads the `used` field from each given `--report` output and reports which allowlist entries or map pairs stayed unused across all of them combined. For a case split across jobs (CI's `terraform-drift-mr-1`/`-2`/`-reconcile`), where no single job's own `used` set is complete enough to call anything stale on its own. |

It prints one line per finding:

- `DRIFT [case/root] KIND GENERATED -> HAND`, with the attribute and both values for an attribute or
  type difference. `KIND` is `only-generated`, `only-hand`, `attribute`, `type` or `no-hand-root`.
- `STALE allowlist entry in FILE: SIDE MATCH (REASON)`, an entry no difference used in a full run,
  or `STALE map pair in FILE: map GENERATED -> HAND (...)`, a `drift-map.json` pair applied in no case.
- `DRIFT CONFIG: ...`, an invalid allowlist entry or `drift-map.json` pair.
- `COULD NOT RUN: ...`, a failed synth, convert, `terraform init` or mock apply, naming the case and root.

| Exit | Meaning |
|---|---|
| 0 | No drift. |
| 1 | Drift: an unexplained difference, a stale allowlist entry, or an invalid allowlist or map entry. |
| 2 | The check could not run. |
