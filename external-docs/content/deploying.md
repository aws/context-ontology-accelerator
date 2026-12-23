# Deploying Context Ontology Accelerator

This guide walks you through deploying Context Ontology Accelerator into your AWS account.

## Prerequisites

| Requirement | Version | Purpose |
|-------------|---------|---------|
| AWS Account | — | Target deployment account |
| AWS CLI v2 | 2.x | Credential management, stack operations |
| Node.js | 24.24.0+ | CDK CLI, web-app build |
| Python | 3.12 | Backend services |
| pnpm | 10+ | TypeScript package management |
| uv | 0.13.4+ | Python package management |
| Java | 17–24 (21 recommended) | Smithy code generation, Databricks connector build |
| Maven | 3.6.3+ (`.mise.toml` pins 3.9.16) | Databricks connector build (`make deploy-dev` deploys the connector) |
| Docker or Finch | — | Container image builds (required) |

The preflight check (`scripts/preflight-deploy.sh`) stops the deploy when the
Node.js or uv on your `PATH` is older than the minimum above, or when Java is
outside 17–24. Maven is only needed to build a connector: `make deploy-dev` checks
it before it starts, and `make deploy-databricks-connector` and
`make deploy-example-connector` before they build. They stop when Maven is missing, older
than 3.6.3, or runs on a JDK outside 17–24; `make preflight` and a platform-only
`./scripts/deploy.sh` don't need Maven. JDK 25+ is not supported yet: the Athena
Federation SDK the connector bundles fails on it.
Maven runs on `JAVA_HOME`, which can differ from the `java` on your `PATH`, and
`brew install maven` runs it on the newest OpenJDK: check `mvn -v`, and if it
shows Java 25+, point `JAVA_HOME` at JDK 21. `mise install` provides a supported
JDK and Maven from `.mise.toml`; if another `mvn` comes first on your `PATH`, run
the deploy through mise, as `mise exec -- make deploy-dev`.

A running container engine is required: the MCP, Ontology, Serve, Sources and
VKG stacks build container images, and there is no fallback without one. The
preflight check stops the deploy when it finds no running engine. It uses
`CDK_DOCKER` when set, otherwise a running Finch, otherwise Docker.

If you know no container image changed since the last deploy, CDK reuses the
images already in ECR and needs no engine. Set `SCL_ALLOW_NO_CONTAINER_ENGINE=1`
to deploy without one; any changed image still fails the deploy at build time.

### Cross-architecture container builds

The CDK assets are built for two architectures, so every build host needs
emulation for one of them:

| Built for | Images |
|---|---|
| `linux/arm64` | Context Manager (Serve), MCP, VKG |
| `linux/amd64` | Ontology engine, DB enrichment, document KG build |

An x86_64 host needs ARM64 emulation; an ARM64 host (Apple Silicon, Graviton)
needs amd64 emulation. Docker can only run a build's `RUN` steps for another
architecture once binfmt/QEMU is registered for it; otherwise the build
commonly stops with `exec format error`.
The preflight check (`scripts/preflight-deploy.sh`) fails on an x86_64 Linux
host where it finds no ARM64 emulation, before CDK starts building.

Docker Desktop includes multi-platform emulation on supported installations.
Verify the active Docker builder before deploying:

```bash
docker buildx inspect --bootstrap
docker run --rm --platform linux/arm64 alpine uname -m   # x86_64 host: should print aarch64
docker run --rm --platform linux/amd64 alpine uname -m   # ARM64 host: should print x86_64
```

The builder's platform list should include both `linux/arm64` and
`linux/amd64`. If Docker Engine on Linux is missing the emulator for the other
architecture, follow [Docker's QEMU setup guidance](https://docs.docker.com/build/building/multi-platform/#qemu).
The [tonistiigi/binfmt installer](https://github.com/tonistiigi/binfmt#installing-emulators)
accepts an architecture-specific install so the host only registers the
emulator it needs:

```bash
# x86_64 host
docker run --privileged --rm tonistiigi/binfmt --install arm64
# ARM64 host
docker run --privileged --rm tonistiigi/binfmt --install amd64

# Verify again before make deploy-dev
docker run --rm --platform linux/arm64 alpine uname -m   # x86_64 host
docker run --rm --platform linux/amd64 alpine uname -m   # ARM64 host
```

!!! warning "binfmt installation is privileged"
    Registering binfmt modifies the host kernel configuration and the command
    above runs a privileged container. Follow your organization's host-security
    policy. Where privileged setup is not allowed, supply prebuilt ECR images
    for the other architecture instead of building those assets locally.
    ARM64: `context_manager_image_uri` supplies the shared Context Manager
    image used by the Serve and MCP stacks; VKG requires `vkg_image_uri`
    together with `ecr_repository_arn` and `ecr_repository_name`. amd64:
    `ontology_engine_image_uri`, `sources_db_enrichment_image_uri` and
    `sources_kg_build_image_uri`, each also with `ecr_repository_arn` and
    `ecr_repository_name`.

If a build still fails:

1. Check whether `CDK_DOCKER` selects Docker, Finch, or another engine. Register
   emulation in the same engine that CDK will use.
2. When Docker is active, re-run `docker buildx inspect --bootstrap` and confirm
   the other architecture (`linux/arm64` or `linux/amd64`) is listed.
3. Run the Docker Alpine verification command above for that platform. An
   `exec format error` there is a host/emulation problem, before CDK or
   application code is involved.
4. On a remote or custom builder, inspect the selected builder with
   `docker buildx ls`; registration on the local default engine does not
   configure a different builder automatically.

## AWS Account Setup

Context Ontology Accelerator deploys into a single AWS account and region. Ensure the deploying principal has `AdministratorAccess` or equivalent permissions for the initial deployment.

### Service Quotas

Four account service quotas can block a deploy. The preflight check
(`scripts/preflight-deploy.sh`) validates all four before CDK runs, but on a fresh
or sandbox account it is worth confirming them up front:

| Quota | Code | Requirement | If too low |
|-------|------|-------------|------------|
| **VPC** (VPCs per Region) | `L-F678F1CE` | Room for one more VPC in the target region. Only checked when the deploy creates a VPC: not on an update of an existing deployment, and not with `SCL_VPC_ID` | Delete an unused VPC or request an increase |
| **Internet gateways** (per Region) | `L-A4707A72` | Room for one more, for the new VPC's public subnets. Detached gateways count too. Checked when the VPC quota is | Delete an unused Internet gateway or request an increase |
| **Elastic IPs** (EC2-VPC Elastic IPs) | `L-0263D0A3` | Room for one more, for the new VPC's NAT gateway. Shared with every other Elastic IP in the region, so it can run out before VPCs do. Checked when the VPC quota is | Release an unused Elastic IP or request an increase |
| **Lambda** (Concurrent executions) | `L-B99A9384` | Enough unreserved headroom to reserve the VKG reload Lambda's concurrency (default 5) above Lambda's account-wide minimum of 10 | Request an increase, **or** deploy with `SCL_LAMBDA_RESERVED_CONCURRENCY=0` (see [Lambda reserved concurrency](#lambda-reserved-concurrency)) |

Check them with:

```bash
aws ec2 describe-vpcs --query 'length(Vpcs)' --output text
aws ec2 describe-internet-gateways --query 'length(InternetGateways)' --output text
aws ec2 describe-addresses --query 'length(Addresses)' --output text
aws lambda get-account-settings \
  --query 'AccountLimit.[ConcurrentExecutions,UnreservedConcurrentExecutions]'
```

New accounts sometimes have the Lambda concurrent-executions quota at the
reduced default of `10`, on which reserving *any* concurrency is rejected.
Raising it (`L-B99A9384`) opens an AWS Support case rather than being granted
immediately, so if you are on a reduced-quota account and want to deploy now,
disable the reservations with `SCL_LAMBDA_RESERVED_CONCURRENCY=0`.

These four are the only quotas the preflight check validates. Several others —
OpenSearch Serverless OCUs, Bedrock per-model invocation limits, Fargate vCPU,
ENIs, S3 buckets — can still block a deploy on a new or sandbox account. See
[Appendix A: Quotas to check](#a3-quotas-to-check-before-deploying) for the
fuller list and why each one matters here.

### Region Selection

If no region is set in the environment, Context Ontology Accelerator deploys to the region of your active AWS CLI profile (`aws configure get region`, which honors `AWS_PROFILE`), and to `us-east-1` if the profile has none. The CDK CLI and the deploy, preflight and destroy scripts resolve it the same way. To deploy to a different region, export `AWS_DEFAULT_REGION` (used by the AWS CLI and preflight checks) **and** `CDK_DEFAULT_REGION` (used by CDK/`bin/app.ts` for AZ resolution and region-specific config) before running any deploy command:

```bash
export AWS_DEFAULT_REGION=us-west-2
export CDK_DEFAULT_REGION=us-west-2
```

Both must be set consistently — if only one is set, CDK and the AWS CLI can silently target different regions.

### Region Prerequisites

Context Ontology Accelerator **cannot be deployed to every AWS region**. It depends on several
services that are not available everywhere, so the deployable set is the intersection of the regions
where all of them exist.

Regional availability changes continuously as AWS launches services in new regions, so this guide
does not list specific regions — **check each dependency below in your target region before you
deploy**. The fastest way to check all of them at once is the
[AWS Regional Services List](https://aws.amazon.com/about-aws/global-infrastructure/regional-product-services/),
filtered to your region.

#### Services to verify

Every service in this table must be available in your target region. The first two are the narrowest
constraints in practice — if either is missing, the region is not usable.

| Service | Used for | Check |
|---------|----------|-------|
| **Amazon Bedrock AgentCore Runtime** | Hosts the Serve (query) and MCP server runtimes | [Supported regions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-regions.html) — note this page lists availability per AgentCore *feature*; you need **AgentCore Runtime microVMs**, the default compute type. COA does not use **AgentCore Runtime Instances** (EC2 capacity providers), so a region without Instances is still usable |
| **Amazon DataZone** / SageMaker Unified Studio | Namespace domain, data-asset catalog | [Endpoints and quotas](https://docs.aws.amazon.com/general/latest/gr/datazone.html) |
| **Amazon Neptune** | Knowledge-graph store | [Endpoints and quotas](https://docs.aws.amazon.com/general/latest/gr/neptune.html) |
| **Amazon OpenSearch Serverless** | Vector search for retrieval | [Endpoints and quotas](https://docs.aws.amazon.com/general/latest/gr/opensearch-service.html) — Serverless is available in fewer regions than managed OpenSearch |
| **Amazon Bedrock** + Guardrails | All LLM and embedding calls; content filtering | [Endpoints and quotas](https://docs.aws.amazon.com/general/latest/gr/bedrock.html) — also check the models themselves (see below) |
| **Amazon Athena** (incl. federated query) | SQL over mapped data sources | [Endpoints and quotas](https://docs.aws.amazon.com/general/latest/gr/athena.html) |

The remaining services the solution uses — Lambda, API Gateway, ECS on Fargate, S3, DynamoDB,
Cognito, CloudFront, WAF, Glue, Step Functions, SSM, CloudWatch — are available in effectively all
commercial regions and are not usually the limiting factor. That list is not exhaustive; for the
complete inventory, including the services that are only called at run time rather than provisioned
by the deploy, see [Appendix A: AWS Service Inventory](#appendix-a-aws-service-inventory-quotas-and-considerations).

!!! warning "GovCloud and China regions are not supported"
    These partitions lack several required dependencies, and the stacks assume the `aws` partition in
    ARN construction. Deploying there would need code changes beyond region configuration.

#### Bedrock model availability

Availability of the *service* is not enough — the specific **foundation models must also be
enabled in your region**, and the solution's default model IDs are **US cross-region inference
profiles** (`us.anthropic.…`, `us.cohere.embed-v4:0`) that cannot be invoked from a non-US source
region.

If you deploy outside the US, look each model up in
[Regional availability by models](https://docs.aws.amazon.com/bedrock/latest/userguide/models-region-compatibility.html)
(it shows In-Region / Geo / Global support per region), then replace the default IDs with a profile
that is invocable from your region — a geographic profile (`eu.`, `jp.`, `au.`), a `global.` profile,
or the bare in-region model ID. The models to check:

| Model | Used for |
|-------|----------|
| Claude Sonnet 4.6 | Induction |
| Claude Haiku 4.5 | Grounding rerank, enrichment, document ingestion |
| Claude Sonnet 5 | Serve query resolution (NL-to-SPARQL, synthesis) |
| Cohere Embed v4 | All embeddings |
| Claude Sonnet 5.5 | Rendered PDF page reading (`pdfTextExtraction: vision_llm`); its default is a `global.` profile |

Not every model offers every profile type in every region — Cohere Embed v4, for example, publishes
only `us.` and `eu.` geographic profiles. Also
[request model access](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html) for
each model in the deploy region, and note that `global.` profiles require
[additional IAM/SCP permissions](https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html)
beyond what the stacks grant by default.

##### Where the model IDs live

Every model ID is configurable from the SSM deploy config (`/{prefix}/config`) — no source edits are
required to deploy outside the US. Set the keys you need before deploying; each falls back to the
built-in default when omitted. Inside the US a deployment that configures none of them behaves
exactly as it does today; outside the US the defaults are unusable (see the warning below), and
`cdk synth` refuses to proceed until the keys are set.

| Config key | Sets the model for | Default |
|------------|--------------------|---------|
| `bedrockLlmModelId` | Serve query LLM (NL-to-SPARQL, synthesis, GraphRAG lexical retrieval, the Tier-1 LLM matcher) | `us.anthropic.claude-sonnet-5` |
| `bedrockEmbedModelId` | **All** embeddings — induction, doc-KG-build, metric matching, serve retrieval | `us.cohere.embed-v4:0` |
| `bedrockEmbedDimensions` | Vector dimension for the embedding model above | `1024` |
| `bedrockInductionLlmModelId` | Ontology induction, description generation | `us.anthropic.claude-sonnet-5` |
| `bedrockChatModelId` | Source enrichment, constraint inference, document-ingestion extraction | `us.anthropic.claude-haiku-4-5-20251001-v1:0` |
| `bedrockGroundingLlmModelId` | Ontology-engine grounding reranker | *follows `bedrockChatModelId`* |
| `bedrockRouterModelId` | Serve query router (picks the answer path for each question) | `us.anthropic.claude-haiku-5-5` in the US; *follows `bedrockChatModelId`* elsewhere |
| `bedrockRuleModelId` | Governance rule drafting (Describe & generate, Import rules from a document) | `us.anthropic.claude-opus-5-5` in the US; *follows `bedrockChatModelId`* elsewhere (set a `global.` or geography profile of Opus, e.g. `global.anthropic.claude-opus-5-5`, to keep Opus) |
| `allowedOverrideModels` | Model IDs accepted in `options.modelId` | Configured query model outside `dev`, any well-formed model ID in `dev` |
| `bedrockVisionModelId` | Rendered PDF page reading (`pdfTextExtraction: vision_llm`) | `global.anthropic.claude-sonnet-5-5` |

With an omitted or empty `allowedOverrideModels`, deployments outside `dev` accept only the effective
`bedrockLlmModelId` in `options.modelId`. The `dev` default permits any well-formed model ID. Set a
nonempty list in any environment to accept only the listed overrides. A request without an override
always uses the configured query model. Serve's Bedrock role grants the query model and the selected
overrides, with separate permissions for embeddings.

The router also reads two non-model keys, `docSignalMinScore` and `docSignalStandoutMargin`, described below.

Grounding rerank is a cheap, high-volume call, so `bedrockGroundingLlmModelId` defaults to
whatever `bedrockChatModelId` resolves to (a Haiku-class model) rather than the heavier
induction model. Set it to a region-valid profile id (e.g. a `jp.`/`global.` Haiku) when
deploying outside the US so the rerank call does not reject the default `us.` profile.
It feeds the ontology-engine `GROUNDING_LLM_MODEL_ID` environment variable; the
grounding region follows `LLM_REGION` (the deploy region). Like the other model keys it is
geography-validated at `cdk synth`.

The query router runs one short call on every question that is not answered by the governed-metric
fast path, so it uses a fast Haiku-class model. In the US its default is the `us.` Claude Haiku 5.5
profile. Outside the US that profile cannot be invoked, so when the key is unset the router uses
`bedrockChatModelId`, which a non-US deployment already sets to a region-valid Haiku-class model; set
`bedrockRouterModelId` to use a different model, such as a Haiku 5.5 profile your region publishes. It
feeds serve's `ROUTER_MODEL_ID` and is geography-validated at `cdk synth` like the other model keys.

`docSignalMinScore` (default `0.41`, range `0` to `1`) is the document-search score at or above which a
document counts as relevant to a question. In a namespace with both database and document sources, a
figure question answered on a single tier is sent to deep reasoning instead — so the answer includes
what the document says — only when a relevant document also *stands out*: its score leads the next
relevant document's by at least the standout margin below. A lone relevant document (nothing else near
it) always stands out; a cluster of near-equal topical matches does not, and the figure is answered on
its own tier. This applies to a whole question only: the parts of a compound question and the steps of a
task plan are exempt, because they run within one shared budget a deep-reasoning run would outlast. A
higher threshold sends fewer questions to deep reasoning. It feeds serve's `DOC_SIGNAL_MIN_SCORE` and is
checked at `cdk synth`.

- **One value for the whole deployment.** Every namespace uses the same threshold, so choose it for the
  documents your namespaces hold.
- **Specific to the embedding model.** Scores come from `bedrockEmbedModelId`. The default was
  calibrated for Cohere Embed v4 on a mixed document-and-table namespace; after changing the embedding
  model, recalibrate it.
- **How to tune it.** Each routed question logs a `document_search_scored` event with `top_score`,
  `second_score`, `hits_above_min`, `docs_above_min` and `embed_model` (no document text). Pick a value
  between the scores of questions that need a document and those that do not, set `docSignalMinScore`,
  and redeploy the serve stack.

`docSignalStandoutMargin` (default `0.02`, range `0` to `1`) is the standout margin named above: how far
the top relevant document's score must lead the next relevant document's before a figure question
escalates to deep reasoning. It guards against a dense namespace (for example one narrative report per
accident) where every figure question retrieves several near-equal documents that all clear
`docSignalMinScore`; without the margin each such question would escalate. Like `docSignalMinScore` it is
one value for the whole deployment and specific to the embedding model — recalibrate it from the
`second_score` in `document_search_scored` after changing `bedrockEmbedModelId`. It feeds serve's
`DOC_SIGNAL_STANDOUT_MARGIN` and is checked at `cdk synth`.

To turn query routing off without a code change, deploy the serve stack with `-c router_enabled=false`:
serve then answers every request through the tier cascade, as before routing. Routing is on when the key is
not passed.

GraphRAG lexical retrieval calls the model through llama-index's `BedrockConverse`, which accepts only
the models in its own table (in the 0.15.x releases serve installs: the Claude 4.5, 4.6, 4.7, 4.8, 5 and
5.5 models, among others). If `bedrockLlmModelId`
names another model, the Tier 3 lexical retrieval strategies fail when they start, while the rest of serve
keeps working.

Both **geographic inference profiles** (`us.`, `eu.`, `apac.`, `jp.`, `global.`) and **bare in-region model
IDs** (e.g. `cohere.embed-v4:0`) are accepted — bare IDs matter because some models publish geo
profiles for only a subset of regions. The same resolved values also drive the Bedrock IAM grants and
the CloudWatch dashboards' `ModelId` dimensions, so permissions and cost widgets follow your
configuration automatically.

The ontology dashboard's estimated-cost widget reads those series but prices them from AWS Price List
rates copied into the code: Claude Sonnet 5 for induction and Claude Haiku 4.5 for chat and grounding,
whatever model you configure. The profile prefix only picks the usage type, the Standard rate for
geographic profiles and bare IDs and the Standard, Global rate for `global.` profiles. The
`InductionJobCostUsd` metric prices each call by the model ID it actually used. When AWS changes Bedrock
prices, update every copy:

- `infra/lib/utils/bedrock-prices.ts`, which the CDK ontology dashboard uses;
- `bedrock_prices` in `terraform/ontology/monitoring.tf`, its Terraform mirror;
- `_PRICING` in `libs/common/src/coa_common/bedrock_metrics.py`, for `InductionJobCostUsd` and the enrichment cost metric.

The structured scan dashboard's vision-model estimate has its own per-1K table, `visionPricesPer1K` in
`infra/lib/stacks/services/sources-stack.ts`, mirrored in `terraform/sources/monitoring.tf`.

`bedrockVisionModelId` defaults to Claude Sonnet 5.5 through its `global.` profile, which Bedrock
publishes in every commercial region, and does not follow `bedrockLlmModelId`. A `global.` profile
may process a page image in any commercial region. If page images must stay in one geography, set
a geographic profile instead, for example `jp.anthropic.claude-sonnet-4-6` in `ap-northeast-1`. The
model must accept image input. A page that needs a long answer is read again at up to 128,000 output
tokens, and Bedrock rejects a larger value than the model allows, so for a model with a lower limit
also set the CDK context `vision_max_tokens` to that limit (`--context vision_max_tokens=64000` for
Claude Sonnet 4.6, or the same key in the `context` block of `infra/cdk.json`). A model that accepts a shorter long edge than 2,576 px (Claude Sonnet
4.6 accepts 1,568 px) reads pages after Bedrock downscales them, so small figures in drawings can
become illegible.

Example `/{prefix}/config` for an `ap-northeast-1` deployment (a bare in-region ID for the embedding
model because Cohere Embed v4 publishes no `jp.` profile):

```json
{
  "initialAdminEmail": "admin@example.com",
  "bedrockLlmModelId": "global.anthropic.claude-sonnet-5",
  "bedrockEmbedModelId": "cohere.embed-v4:0",
  "bedrockEmbedDimensions": 1024,
  "bedrockInductionLlmModelId": "global.anthropic.claude-sonnet-5",
  "bedrockChatModelId": "jp.anthropic.claude-haiku-4-5-20251001-v1:0"
}
```

Not every model publishes a profile for every geography, so check what your region offers before
setting these: `aws bedrock list-inference-profiles` and `aws bedrock list-foundation-models`.

!!! warning "`us.` profiles cannot be invoked outside the US"
    Bedrock rejects a cross-geography inference profile with
    `ValidationException: The provided model identifier is invalid.` The defaults in the table above are
    all `us.` profiles, so **a non-US deployment must set every model key** — a deploy that configures
    none of them only "behaves as it does today" inside the US.

    Two checks catch this before the first invocation:

    - **`cdk synth` fails** when any effective model ID (configured, or the built-in default when the
      key is absent) is a geographic profile the deploy region's geography does not publish — for
      example `us.` in `ap-northeast-1`. The error lists each offending key, whether the value came
      from `/{prefix}/config` or the default, and the profiles the region does publish. The deploy
      region is taken from `CDK_DEFAULT_REGION` (default `us-east-1`).
    - **`make preflight`** runs the same geography check (as an error) and additionally warns when a
      model is not listed by `aws bedrock list-inference-profiles` / `list-foundation-models` in the
      region — a warning, not an error, because availability is account-scoped.

    Neither check judges bare in-region IDs or `global.` profiles beyond listing them, and neither can
    tell whether your account has been granted access to a model: check that in the Bedrock console.

!!! warning "Changing the embedding model is a data migration"
    All embeddings must use the same model — existing indexes were written with the previous one and
    must be re-ingested, or retrieval degrades silently. `bedrockEmbedDimensions` is baked into the
    OpenSearch index at creation and cannot be changed afterwards. Set both at **initial** deploy.

!!! warning "Only `us-east-1` has been tested"
    `us-east-1` is the default and the only region this solution has been deployed and validated in.
    Other regions that pass the checks above are expected to work, but are unverified — budget time
    for troubleshooting on a first deploy elsewhere.

#### Cross-region and AZ constraints

These apply **no matter which region you deploy to**:

- **`us-east-1` is always involved.** CloudFront-scope WAF WebACLs and CloudFront ACM certificates
  exist only in `us-east-1`, so the `*-edge-waf` stack always deploys there and `uiCertificateArn`
  must be a `us-east-1` certificate. Amazon ECR Public is likewise `us-east-1`-only (build-time).
- **Availability Zones can be restricted within a region.** A service being present in a region does
  not mean it is present in every AZ of that region. In `us-east-1`, AgentCore Runtime supports only
  3 of 6 AZs and the OpenSearch Serverless VPC endpoint is offered in a different subset, so
  `bin/app.ts` resolves the intersection at synth time (`infra/lib/utils/agentcore-az.ts`) and pins
  the VPC to it. If your region turns out to have similar AZ restrictions, add it to
  `AGENTCORE_RESTRICTED_AZ_IDS` in that file — otherwise the AgentCore Runtime or the AOSS endpoint
  can fail to create on an unsupported zone.
- **One region per `SCL_PREFIX`.** See the multi-region warning under Environment Variables below.

### Bootstrap CDK

If this is the first CDK deployment to the account/region:

```bash
npx cdk bootstrap aws://<ACCOUNT_ID>/<REGION>
```

!!! warning "Deploying outside `us-east-1` needs TWO bootstraps"
    The `*-edge-waf` stack always deploys to `us-east-1` (CloudFront-scope WAF WebACLs and CloudFront
    ACM certificates exist only there — see "Cross-region and AZ constraints" above), so that region
    must be bootstrapped as well or the deploy fails partway through on that stack:

    ```bash
    npx cdk bootstrap aws://<ACCOUNT_ID>/<REGION>       # your deploy region
    npx cdk bootstrap aws://<ACCOUNT_ID>/us-east-1      # always required — edge-waf stack
    ```

    Preflight checks both and fails fast if either is missing.


## Installation

```bash
git clone <repo-url> && cd ontology-accelerator

# Install pinned tool versions (Python 3.12, Java 17, Maven, Node.js, pnpm)
curl https://mise.run | sh
mise install

# make setup installs the pinned pnpm if it is missing, then runs smithy-generate.sh + setup-dev.sh
# (uv sync --all-packages, pnpm install --frozen-lockfile, pre-commit hooks)
make setup
```

`make deploy-dev` re-checks required toolchain versions and re-runs Smithy codegen (`make generate`) automatically if `smithy-generated/` is missing or stale — stale meaning a Smithy model or the codegen configuration changed since it was last generated, as after a `git pull` that changes an API — so a manual re-run is only needed if you want generated artifacts refreshed without doing a full deploy.

## Deploy

```bash
make deploy-dev
```

This checks Maven, which the connector build below needs, and runs `scripts/deploy.sh` which:

1. **Preflight checks** — verifies toolchain versions (Node.js, uv, Java, pnpm), Docker (including ARM64 emulation on x86_64 hosts), regenerates Smithy artifacts if missing/stale, authenticates to ECR Public, checks that no teardown of the same prefix is still finishing, checks the VPC, Internet gateway and Elastic IP quotas
2. **Builds all packages** — compiles TypeScript, bundles Lambdas
3. **Synthesizes CloudFormation** — generates templates from CDK
4. **Deploys all stacks** — CDK handles ordering via the dependency graph, deploying up to three independent stacks at once

`make deploy-dev` then deploys the [Databricks SQL Warehouse connector](#the-databricks-sql-warehouse-connector). On a first deploy it starts as soon as the stacks it reads from exist, alongside the remaining platform stacks.

!!! note "Existing namespaces move to a new VKG image after the deploy"
    When a deploy changes the VKG container image (for example after `git pull` to a new release), the VKG stack starts a rollout of every existing namespace's VKG service to the new image as its last step. The rollout runs in the background: the deploy does not wait for it, and a namespace whose VKG cannot start (for example because of bad ontology artifacts) does not fail the deploy. Each service is replaced with zero downtime and rolls back on its own if the new task never becomes healthy. A service whose running tasks already have the image the deploy points at, were started after the namespace's files in `ontologies/<namespace>/latest/` were last written, and run as the namespace's own task role (see [VKG per-namespace task roles](#vkg-per-namespace-task-roles)) is not restarted. The image is checked by digest, so an image tag that is reused for a new build (for example `-latest`) still rolls out; if the digest cannot be read, the service is restarted to be safe. The weekly VKG sweep works the same way.

!!! note "ECR Public authentication is automatic"
    `make deploy-dev` authenticates to ECR Public (`us-east-1`) as part of its preflight checks. No manual `docker login` step is needed.
    The `us-east-1` region here is intentional and unrelated to your deploy region (see "Region Selection" above) — Amazon ECR Public is a single-region service; its registry and control-plane API exist only in `us-east-1` regardless of which region you deploy Context Ontology Accelerator into.


### Deploying a reviewed assembly

`infra/scripts/deploy-env.sh` deploys an assembly someone has already reviewed, and nothing else. You synthesize
once, review the change set, and deploy exactly that assembly, named by its normalized digest:

```bash
export COA_DEPLOY_PROFILE=my-profile COA_DEPLOY_REGION=us-west-2 COA_DEPLOY_ACCOUNT=111122223333
export COA_DEPLOY_CONTEXT=infra/contexts/local/coa-dev.json   # the CDK context keys for this environment
infra/scripts/deploy-env.sh synth /tmp/cdkout-review
infra/scripts/deploy-env.sh digest /tmp/cdkout-review      # prints the normalized digest you review against
infra/scripts/deploy-env.sh deploy /tmp/cdkout-review <normalized digest> --concurrency 2
```

`synth` takes the environment's CDK context keys from a JSON file, never from the command line. The file is
`COA_DEPLOY_CONTEXT`, by default `infra/contexts/local/<COA_DEPLOY_ENV>.json` (`COA_DEPLOY_ENV` defaults to
`coa-dev`). `infra/contexts/local/` is git-ignored, so copy `infra/contexts/example.json`, which shows the switches with
every feature that is not yet supported off, and set your own values. Each key becomes `-c key=value`; a value must be a string, number or boolean, and `synth` stops if
the file is missing. When the file sets no `vpc_id` and the platform's network stack is already
deployed, `synth` first checks that the file's `vpc_cidr` (default `10.0.0.0/16`) is that VPC's, because a different
one would replace the VPC. Unlike `deploy.sh`, it does not adopt the deployed CIDR when the file sets none: it refuses.

Before any AWS call, `deploy` checks that the assembly still has the reviewed digest and that no public SSM parameter
replaces a resource, then runs `cdk deploy --app <assembly> --all`. It passes on only the arguments that change how
the assembly is deployed, not what is deployed or with what:

| Argument | Meaning |
|---|---|
| `--exclusively`, `-e` | deploy only the selected stacks, without their dependencies |
| `--concurrency <n>` | deploy up to `n` independent stacks at once (a positive whole number) |
| `--progress bar` or `--progress events` | how cdk reports progress |
| `--verbose`, `-v`, `--debug`, `--ci`, `--no-color` | how much cdk prints, and how |

It refuses any other argument: a second `--app`, `--build`, `-p`/`--plugin`, `--parameters`, `-c`/`--context`,
`--role-arn`, `--hotswap`, `--force` or a stack name. Each would deploy something other than what was reviewed, or
deploy it with other credentials.

cdk also reads each of its options from an environment variable whose name starts with `CDK` (`CDK_ROLE_ARN`,
`CDK_BUILD`, `CDK_TAGS`, `CDKPARAMETERS`, ...), so `deploy` refuses every such variable except `CDK_DEFAULT_ACCOUNT`, `CDK_DEFAULT_REGION`,
`CDK_DOCKER`, `CDK_DISABLE_VERSION_CHECK` and `CDK_DISABLE_CLI_TELEMETRY`; `CDK_HOME` is refused too, as cdk takes the account from the cache under it without asking STS. It also refuses to run while a user `~/.cdk.json` exists, because cdk
merges that file's plugins, tags and toolkit stack name into the deploy. Unset the variable (with `env -u <name>` for
a name that is not a shell identifier, such as one with a hyphen) or move the file, then run `deploy` again; the
reviewed assembly is unchanged. `deploy` reads those names with the interpreter that the `python3` on `PATH` runs,
started directly, and goes on only when that interpreter reports, for this run, that it went through them all: then
a shim or wrapper in front of `python3` hides none of them. This takes the `PATH` it runs with, your own
environment, as trusted, and it does not see a variable that a launcher adds only when it runs cdk.

### Stacks Deployed

Each stack is named `<prefix>-<env>-<name>`, where `<prefix>` is `SCL_PREFIX` (default `coa`)
and `<env>` is the environment (`make deploy-dev` uses `dev`). With the defaults, the auth stack is
`coa-dev-auth`.

| Stack | Purpose |
|-------|---------|
| `<prefix>-<env>-network` | VPC, subnets, security groups |
| `<prefix>-<env>-eni-warm` | Never-invoked Lambda functions that pre-create the VPC network interfaces the service stacks' Lambdas share (see below) |
| `<prefix>-<env>-auth` | Cognito User Pool, OIDC configuration |
| `<prefix>-<env>-guardrail` | Bedrock guardrails |
| `<prefix>-<env>-storage` | Neptune (graph DB), OpenSearch Serverless |
| `<prefix>-<env>-authnz` | DynamoDB tables for roles, grants, Cedar policies, and `clientToken` retry records (on-demand billing, 24-hour TTL; if the retry table is unreachable, creates that carry a `clientToken` return `503`) |
| `<prefix>-<env>-vkg` | Virtual Knowledge Graph (Ontop) |
| `<prefix>-<env>-namespace` | Namespace service (SMUS domain) |
| `<prefix>-<env>-metric-service` | Metric authoring and validation |
| `<prefix>-<env>-api` | API Gateway (routes, authorizer) |
| `<prefix>-<env>-serve` | Context Manager (query orchestration) |
| `<prefix>-<env>-sources` | Data source ingestion (Glue, JDBC) |
| `<prefix>-<env>-data-layer` | REST API for queries |
| `<prefix>-<env>-edge-waf` | CloudFront WAF WebACL (us-east-1, auto-created unless an existing ARN is supplied) |
| `<prefix>-<env>-web` | CloudFront + S3 (React frontend) |
| `<prefix>-<env>-ontology` | Ontology engine (induction, reasoning) |
| `<prefix>-<env>-mcp` | MCP Server on AgentCore Runtime |

Total fresh deploy: **about 40 minutes** for `make deploy-dev` to provision all 17 stacks and the connector, once dependencies are installed and Smithy artifacts are generated (measured from a laptop deploying to `us-east-1`; image build and push time depend on your machine and uplink). Running `cdk deploy --all` directly, without `--concurrency`, deploys one stack at a time and takes about 1.5 hours. Most of the time is spent along one chain of dependent stacks — network → storage (Neptune) → vkg → namespace (DataZone) → serve (AgentCore Runtime) → data-layer → api → web (CloudFront) — while the other stacks deploy alongside it. If a deploy appears stuck, check `aws cloudformation list-stacks` before intervening: it is usually waiting on the Neptune instance, the AgentCore Runtime or the CloudFront distribution.

**Why `<prefix>-<env>-eni-warm` exists.** A Lambda function in a VPC reaches it through a [Hyperplane ENI](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc.html#configuration-vpc-enis), which Lambda shares between all functions with the same subnets and security groups. The first function to use a new combination waits about four minutes for that interface to be created; later ones take seconds. The platform's VPC Lambdas therefore share a small set of security groups, and `<prefix>-<env>-eni-warm` creates one never-invoked function per combination early in the deploy. That only saves time because the warm-up runs while the storage stack is still creating Neptune, which the service stacks wait for anyway. CDK resolves the deploy order automatically from the dependency graph declared in `bin/app.ts` — you don't need to deploy stacks individually or in this order by hand.

!!! warning "First-time setup adds significant time"
    The deploy time above is CDK/CloudFormation provisioning time only. On a fresh machine or first-time deploy, budget additional time on top of that for: installing `mise`-managed toolchains, `uv sync`/`pnpm install`, Smithy/Gradle codegen (`make generate` — first run downloads Gradle wrappers, openapi-generator, and builds TypeScript clients from scratch), Docker image builds, and CDK bootstrap. Subsequent deploys after initial setup are faster since dependencies and generated artifacts are cached, though CloudFormation provisioning time for a fresh set of stacks remains similar.

### The Databricks SQL Warehouse connector

`DATABRICKS_SQL_WAREHOUSE` sources are served by **one connector Lambda that Context Ontology Accelerator operates**, deployed from its own CDK app rather than as one of the 17 stacks above. It is not optional and it is not per source: **a `DATABRICKS_SQL_WAREHOUSE` source cannot be registered at all until it exists.** Source creation resolves the connector's function ARN from an SSM parameter the connector's own stack publishes, and fails the create with a `400` naming the missing connector if that parameter is absent — so a deployment that skips this step advertises a source sub-type nothing can serve, and the first person to hit it is whoever tries to onboard a warehouse.

`make deploy-dev` deploys it for you. On a first deploy it starts once the platform stacks it reads from (network, serve and sources) are complete, and runs alongside the rest of the platform deploy. When the platform is already deployed, it runs after the platform update, as a second step:

```bash
make deploy-dev          # platform stacks and the connector
```

To deploy or redeploy just the connector against an already-deployed environment:

```bash
make deploy-databricks-connector
```

Both run `scripts/deploy-managed-databricks-connector.sh`, which checks Maven, installs the `connectors/` workspace, builds the connector's fat JAR with Maven, and deploys its stack.

!!! important "The connector needs the platform's network, serve and sources stacks first — and the order cannot be reversed"
    The two deployments each read something the other publishes, in one direction only:

    - The connector's stack **reads Context Ontology Accelerator's serve and discovery role ARNs from SSM** (`/<prefix>/<env>/serve/runtime-role-arn` and `/<prefix>/<env>/sources/db-connector-role-arn`) to grant them `lambda:InvokeFunction`, spill-bucket reads and `kms:Decrypt` on its spill key. Those parameters are written by the platform stacks, so the connector cannot synthesize before they exist.
    - It also **reads the platform's VPC and private subnets** (`/<prefix>/<env>/network/vpc-id` and `/<prefix>/<env>/network/private-subnet-ids`) and runs the connector function there, with a security group of its own that allows HTTPS out and nothing else. It reaches the Databricks workspace through the VPC's NAT gateway.
    - The connector then **publishes its own function ARN and execution-role ARN back into the platform's parameter tree**, under `/<prefix>/<env>/connectors/databricks/deployment/`. The sources API reads the function ARN on every source create.

    Run the connector first and the script exits with `COA does not appear to be deployed in this account/<region> under prefix '<prefix>'`, naming the missing parameters. It does not guess.

    Pass the same `SCL_PREFIX` and region you deployed the platform with. The script defaults to `coa` to match the CDK app; a mismatch reads a different deployment's parameters and reports the platform as absent.

The function's name carries a reserved `-managed-` segment (`<prefix>-<env>-managed-…`) and **can never change**: `athena:CreateDataCatalog` stores the handler ARN and never re-resolves it, so every Athena data catalog created for a Databricks source embeds this function's ARN. Renaming it orphans every catalog already created, with no in-place repair. The connector's managed CDK app derives that prefix from the resource prefix and the environment name and **ignores `FUNCTION_NAME_PREFIX` entirely**, so there is no value an operator can set that moves the name. A customer-deployed Databricks connector must not use a `-managed-` prefix either, and its own app refuses one at synth.

The script prints the connector's **execution-role ARN** at the end. That is the one value a human has to carry out of the deploy: each Databricks source's credential owner must name it in their IAM role's trust policy before their role can be assumed, and the platform cannot supply it on their behalf. It is also durable in SSM at `/<prefix>/<env>/connectors/databricks/deployment/role-arn`, which is what to re-read months later. See [Databricks SQL Warehouse Sources](databricks-sources.md).

In CI, `ci/mainline.yml` models the same ordering with a **blocking** `deploy-managed-databricks-connector` job that depends on the platform deploy and that the integration-test jobs depend on in turn — so a half-applied release is red in the pipeline rather than latent until someone registers a source.

#### Before the parameter-integrity alarm counts as coverage

Each source's connection facts live in an SSM parameter the connector reads at query time, and repointing one silently points a source at another source's credential. The detection for that is the `UnexpectedConnectorParameterWrite` metric and the `<prefix>-<env>-databricks-unexpected-parameter-write` alarm, described in full under [Connector Parameter Integrity](#connector-parameter-integrity-cloudtrail-prerequisite) below. **Two things have to be true before it is worth relying on, and only one of them is a deployment step:**

1. **Confirm the account has a CloudTrail trail logging management events.** `ssm:PutParameter` is a management event, and EventBridge only delivers it where such a trail exists. This deployment creates none, so it inherits whatever the account already has — and most enterprise accounts already qualify. See [The prerequisite: a CloudTrail trail logging management events](#the-prerequisite-a-cloudtrail-trail-logging-management-events) for the three commands that check it. Without a qualifying trail the rules match nothing and the alarm is **blind rather than quiet**.
2. **The alarm notifies nobody.** Alarm actions are unwired across this deployment: the alarm-action strategy in `infra/bin/app.ts` is left undefined, so every alarm the stacks create — this one included — evaluates and changes state without sending anything to SNS, chat or a ticket. It is also on no dashboard. So the alarm is discoverable only by someone opening the CloudWatch alarms console and looking, which nobody does unprompted.

Until an alarm action is wired, treat the audit log group `/aws/events/<prefix>-<env>-databricks-parameter-writes` (retained one year, and it records **every** write under the path, legitimate ones included) as the actual detection surface, and put a periodic review of it on someone's list. The narrow SSM write scope on the sources-API role remains the primary control either way.

With a trail in place the rest of the chain needs nothing from you: a write under the per-source path by a non-allowlisted role reaches the audit log group within seconds, and the alarm goes to `ALARM` about a minute later.

### Configuration Options

#### Deployment shapes

These switches are CDK context keys. Set them with `cdk deploy -c key=value`
from `infra/`, or in the `context` object of `infra/cdk.json`; the deploy scripts
do not provide `SCL_*` environment-variable equivalents for them.

| Context key | Default | Effect |
|---|---|---|
| `playground` | `true` | Includes Serve, Data Layer, VKG and MCP. Set `-c playground=false` to omit these stacks and keep the metric Lambda as the query consumer. Switching an existing deployment moves the `/{prefix}/{env}/serve/runtime-role-arn` parameter between two stacks, and a deploy of both at once fails on the copy the other still holds. To turn it off, first destroy `<prefix>-<env>-serve`, or deploy only that stack with `-c playground=false -c serve=true` (it drops its copy), then deploy the rest. To turn it back on, first deploy only `<prefix>-<env>-metric-service` with `playground=true` (it drops its copy), then deploy the rest. |
| `serve` | Off when `playground=false` | With `-c playground=false -c serve=true`, includes Serve, Data Layer and VKG, with MCP omitted. The metric Lambda remains the query consumer. It has no effect when playground is on. |
| `deny_bedrock` | `false` | With `-c deny_bedrock=true`, omits the guardrail stack and adds explicit Bedrock and AgentCore Deny policies to the app's roles, with the exceptions described below. |
| `evaluate_panel` | `false` | With `-c evaluate_panel=true`, writes `evaluatePanel: true` to the web app's runtime configuration, for the namespace Evaluate page. The page reads the EvaluateMetrics and catalog routes; the switch deploys nothing itself. |
| `agent_access_enabled` | `false` | Reserved for standalone agent registration and access, which is not available yet. Setting `-c agent_access_enabled=true` fails synth until every agent-access prerequisite has shipped. Leave this key unset or set it to `false`. |

With `deny_bedrock=true`, the Deny policies leave `bedrock:InvokeModel` open for
`us.cohere.embed-v4:0` and `amazon.titan-embed-text-v2:0`; each role still needs an
Allow permission to invoke them. Other Bedrock and AgentCore calls are denied, so model-based
features outside the Serve exceptions cannot run. When the Serve runtime, its
model role and its session memory exist, the model role retains query-model
invocation and memory actions on that memory; the runtime execution role retains
workload-token actions. The configured embedding model must be one of the allowed
models or CDK rejects the deployment. These Deny exceptions retain existing
Allow permissions; they do not grant access or restore the
guardrail stack.

Override defaults via environment variables:

```bash
# Custom resource prefix (default: coa)
SCL_PREFIX=myproject make deploy-dev

# Use an existing VPC and its OpenSearch Serverless aoss-data endpoint (see below)
SCL_VPC_ID=vpc-abc123 SCL_AOSS_VPC_ENDPOINT_ID=vpce-0123456789abcdef0 make deploy-dev

# Stacks CloudFormation deploys in parallel (default: 3); 1 deploys one stack at a time
SCL_CDK_CONCURRENCY=1 make deploy-dev
# Create the VPC on a different CIDR (default 10.0.0.0/16) — e.g. to avoid
# overlapping a network you peer with. Must be /16–/22 (two /24 subnets per AZ)
# and must not overlap jdbc_peer_cidrs / jdbc_tgw_cidrs. Not combinable with
# SCL_VPC_ID.
SCL_VPC_CIDR=10.40.0.0/16 make deploy-dev

# Let the metric API read S3-backed Glue tables in buckets outside
# {prefix}-{env}-* (comma-separated bucket names, none by default). It reads
# this deployment's own buckets without this. Pass it on every deploy: a deploy
# without it removes the extra read grant. For a direct CDK deployment, pass
# --context metric_api_data_buckets=my-glue-data-bucket.
# Upgrading: earlier releases let the metric API read any {prefix}-* bucket. If
# EvaluateMetrics reads Glue tables in a bucket outside {prefix}-{env}-*, list it
# here, or those reads fail with AccessDenied after the upgrade.
SCL_METRIC_API_DATA_BUCKETS=my-glue-data-bucket make deploy-dev

# Let the metric API read Glue databases outside {prefix}_{env}_* (a '-' in the
# prefix or env reads as '_'; comma-separated database names, none by default).
# It reads this deployment's own databases, and its federated catalogs, without
# this. Pass it on every deploy. For a direct CDK deployment, pass
# --context metric_api_glue_databases=sales_db.
# Upgrading: earlier releases let the metric API read every Glue database and
# table in the account. If EvaluateMetrics reads a table in a database outside
# {prefix}_{env}_*, list that database here, or those reads fail with
# AccessDenied after the upgrade.
SCL_METRIC_API_GLUE_DATABASES=sales_db make deploy-dev

# Neptune clusters outside this deployment that graph sources live on
# (comma-separated cluster resource ids, cluster-..., none by default; `aws
# neptune describe-db-clusters` shows each one's DbClusterResourceId). Serve
# reads a graph source's data, and the sources verify probes it, only on this
# deployment's own clusters (the platform cluster and the demo graph's) and
# these. Pass it on every deploy; scripts/deploy-serve.sh forwards it too.
# Upgrading: earlier releases let serve read every Neptune cluster in the
# account and region. A graph source on another cluster fails its verify and
# its queries with AccessDenied until that cluster is listed here.
SCL_GRAPH_SOURCE_NEPTUNE_CLUSTERS=cluster-ABCDEFGHIJKLMNOPQRSTUVWXYZ make deploy-dev

# Attempts at each image login and push in the main CDK app's deploy (default: 5;
# 1 means no retries). Each retry is logged as cdk-docker-retry. The Databricks
# connector's deploy, which is a separate CDK app, does not retry.
SCL_CDK_DOCKER_ATTEMPTS=8 make deploy-dev

# Container images built in parallel (default: 1). Each parallel build needs its
# own memory; raise it only if the container engine has memory to spare (on
# macOS that is the Docker Desktop or Finch VM limit, not the Mac's own memory)
# With Finch on macOS, parallel builds can race on docker login in the keychain
# credential helper (error -25299). Those logins are retried (SCL_CDK_DOCKER_ATTEMPTS);
# if one still fails after the last attempt, set this back to 1
SCL_ASSET_BUILD_CONCURRENCY=2 make deploy-dev

# SMUS admin principal(s) — override the account's `Admin` role fallback.
# Comma-separated IAM role/user ARN(s) that human admins federate into to
# access the SageMaker Unified Studio console. Required on any account that
# doesn't have a role literally named `Admin` (e.g. IAM Identity Center
# accounts) — `make deploy-dev` checks for that role first and fails fast
# with a clear message if it's missing and this isn't set. For an IAM
# Identity Center account, use your permission set's federated role:
SCL_SMUS_ADMIN_ARNS=arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/us-east-1/AWSReservedSSO_AdministratorAccess_abc123 \
make deploy-dev

# Custom domain for the web app and API — both domains and both certificates are
# required together (all-or-nothing; CDK fails synth if only some are set).
# SCL_HOSTED_ZONE_ID is optional: with it the deploy creates the alias records in
# that zone; without it (for example, the zone is in another account) it creates
# none and outputs each domain's DNS target (UiDomainDnsTarget on the web stack,
# ApiDomainDnsTarget on the API stack) for you to point the domain at
SCL_UI_DOMAIN=ontology.example.com \
SCL_UI_CERT_ARN=arn:aws:acm:us-east-1:123456789012:certificate/ui-cert-id \
SCL_API_DOMAIN=api.ontology.example.com \
SCL_API_CERT_ARN=arn:aws:acm:us-west-2:123456789012:certificate/api-cert-id \
SCL_HOSTED_ZONE_ID=Z0123456789ABCDEFGHIJ \
make deploy-dev

# Private deployment mode: no public entry point (see "Private deployment mode" below).
# SCL_UI_DOMAIN and SCL_UI_CERT_ARN are then the internal load balancer's name and
# certificate (in the deploy region); the API custom-domain keys are not used.
SCL_DEPLOYMENT_MODE=private \
SCL_UI_DOMAIN=coa.corp.example.com \
SCL_UI_CERT_ARN=arn:aws:acm:us-west-2:123456789012:certificate/alb-cert-id \
SCL_INGRESS_CIDRS=10.0.0.0/8 \
make deploy-dev

# OpenSearch Serverless capacity floor and ceiling in OCU (default 2 / 96; 0 scales
# to zero when idle). Not stored: set it on every deploy. See
# "OpenSearch Serverless (OCU) capacity configuration" below
SCL_AOSS_MIN_OCU=0 make deploy-dev
SCL_AOSS_MAX_OCU=32 make deploy-dev

# Optional OoPS! ontology pitfall scan (off by default) — see the note below
SCL_OOPS_ENDPOINT=https://oops.example.internal/rest make deploy-dev
```

!!! warning "The OoPS! pitfall scan sends your ontology to the endpoint you configure"
    Tier-3 ontology validation can run the OoPS! (OntOlogy Pitfall Scanner)
    pitfall scanner. To do so it POSTs the whole serialised ontology to the configured endpoint:
    class and property names, labels, comments, and other literal values such as
    sampled distinct values. It is therefore **off by default** — with no endpoint
    configured, validation makes no outbound request and reports one `info` finding,
    `OOPS_NOT_CONFIGURED`, while the rest of Tier 3 runs as usual.

    To enable it, set `SCL_OOPS_ENDPOINT` (or pass `-c oops_endpoint=<url>` to
    `cdk deploy`); the deploy sets `OOPS_ENDPOINT` on the ontology-engine container.
    The value must be an `https://` URL (synth fails otherwise). Point it at a
    self-hosted OoPS! instance unless you are content for your schema to leave your
    network. Releases before this one defaulted to the public OoPS! service;
    deployments that relied on that must now set the endpoint explicitly.

!!! note "Custom domain certificate regions"
    `SCL_UI_CERT_ARN` must be an ACM certificate in `us-east-1` (CloudFront requirement) regardless of your deploy region. In private deployment mode there is no CloudFront: `SCL_UI_CERT_ARN` is the internal load balancer's certificate and must be in the deploy region. `SCL_API_CERT_ARN` must be in the same region you're deploying to (API Gateway requirement). CDK validates both at synth time and fails fast with a clear error if either is in the wrong region.

!!! warning "Set `SCL_VPC_CIDR` only on a new deployment"
    Changing (or adding) it on an existing deployment makes CloudFormation **replace the VPC** and everything in it — Neptune, the OpenSearch endpoints, Lambdas and the AgentCore runtime — which is a full rebuild with data loss. Leave it unset to keep the default `10.0.0.0/16`. The integration-test and demo database stacks (`tests/cdk`) admit `10.0.0.0/16` by default; deploy them with `peer_cidrs=<your CIDR>` to match.

!!! warning "Multi-region deployments"
    S3 buckets and IAM roles are globally scoped, not region-isolated. Deploying the same `SCL_PREFIX` + `env` to a second region **will collide** with an existing deployment. Use a distinct `SCL_PREFIX` per region (e.g., `coaw2` for `us-west-2`) — do not rely on region alone to disambiguate.

!!! warning "Prefer no hyphen in `env` or the prefix"
    Grants match a deployment's resources by name (`{prefix}-{env}-*`). With a `-` in the `env` name another environment's grants in the same account can match this one's resources: `dev`'s grants also match an environment named `dev-x`. Synth accepts such a name and warns (`coa:envNameHyphen`), so an existing deployment keeps working. Choose an `env` name without `-` for a new deployment. A prefix may contain `-` too, and synth warns (`coa:resourcePrefixHyphen`): prefix `coa` with env `dev` also matches prefix `coa-dev` with env `x`. Prefer a prefix without hyphens.

#### Private deployment mode

To deploy with no public entry point (an internal load balancer on your own
domain, a private API, and AgentCore reachable only through VPC endpoints), set
`SCL_DEPLOYMENT_MODE=private`. See [Private Deployment Mode](deploying-private.md)
and the step-by-step [Private Mode Setup Guide](private-mode-setup-guide.md).

| Variable (CDK context key) | Default | Values and when it is needed |
|---|---|---|
| `SCL_DEPLOYMENT_MODE` (`deployment_mode`) | `public` | `public` or `private`; any other value fails synth. Unset keeps the deployment exactly as before |
| `SCL_UI_DOMAIN` (`ui_domain`) | (none) | Required in private mode: the name users type, served by the internal load balancer |
| `SCL_UI_CERT_ARN` (`ui_cert_arn`) | (none) | Required in private mode: ACM certificate for `SCL_UI_DOMAIN`, in the deploy region |
| `SCL_INGRESS_CIDRS` (`ingress_cidrs`) | (none) | Required in private mode: comma-separated CIDRs allowed to reach the load balancer on 443. `0.0.0.0/0` and `::/0` fail synth |
| `SCL_PRIVATE_ZONE_ID` (`private_zone_id`) | (none) | Optional: Route 53 private hosted zone where COA adds an alias record for `SCL_UI_DOMAIN`. Without it, point the name at the `AlbDnsName` output yourself |
| `SCL_PRIVATE_WAF` (`private_waf`) | `on` | `on` or `off`: a REGIONAL WAF on the load balancer |
| `SCL_AGENTCORE_VPC_ENDPOINT_ID` (`agentcore_vpc_endpoint_id`) | (none) | Required in private mode with `SCL_VPC_ID`: see [Deploying into an existing VPC](#deploying-into-an-existing-vpc) |

In private mode the API custom-domain keys (`SCL_API_DOMAIN`, `SCL_API_CERT_ARN`,
`SCL_HOSTED_ZONE_ID`) are not used: the load balancer is the only entry point.
Pass the same variables to `make destroy-dev`.

#### Deploying into an existing VPC

With `SCL_VPC_ID`, COA looks up your VPC and creates no VPC endpoints, NAT gateway or routes in it. The VPC must already provide them.

- **OpenSearch Serverless endpoint (required).** Pass the ID of the VPC's `com.amazonaws.<region>.aoss-data` interface endpoint as `SCL_AOSS_VPC_ENDPOINT_ID` (CDK context `aoss_vpc_endpoint_id`). The collection's network policy allows only this endpoint, so the deploy stops at synth if it is missing, and the preflight stops the deploy unless the endpoint is an available `aoss-data` endpoint in `SCL_VPC_ID` with private DNS enabled. The endpoint needs:
    - private DNS enabled;
    - a security group that allows HTTPS (TCP 443) from the CIDRs of the private subnets COA uses. If those subnets are on a secondary VPC CIDR, allowing only the primary CIDR is not enough. COA's own security groups don't exist until the first deploy, so they can't be referenced beforehand.
- **Other AWS services.** ECS tasks, Lambda functions and the AgentCore Runtimes call S3, DynamoDB, Bedrock, Bedrock AgentCore, ECR, CloudWatch Logs, STS, SSM, Secrets Manager, SQS, Step Functions, EventBridge, Glue, Athena, Lambda, ECS, DataZone, Neptune Analytics and the OpenSearch Serverless control plane (`aoss`). Provide a NAT route from the private subnets, or a VPC endpoint for each of them.
- **Availability Zones.** In a VPC COA creates, it pins subnets to Availability Zones that AgentCore Runtime supports. An imported VPC is not checked: put its private subnets in supported zones, or the AgentCore Runtime deploy fails with "subnets in unsupported availability zones".
- **Subnets (optional).** By default COA spreads its workloads over every private subnet of the VPC. To place every Lambda function, ECS service, the Neptune subnet group and the AgentCore Runtimes in chosen subnets instead (for example, larger subnets from a secondary CIDR block when the primary ones are too small), set the CDK context key `vpc_subnet_ids` to a comma-separated list of private subnet IDs of the VPC. Synth fails if an ID is not a private subnet of the VPC. The Availability Zones note above applies to these subnets too.
- **Database connectivity.** COA provisions no peering, Transit Gateway or PrivateLink in an imported VPC; see [Cross-network connectivity](cross-network-connectivity.md). The query runtime reaches databases in the VPC's primary CIDR block. For databases in a secondary block, or in a network you route yourself, list their ranges in the CDK context key `jdbc_peer_cidrs`. Without `jdbc_peer_vpc_id` this creates no peering; it only opens the runtime's database ports to those ranges.

- **AgentCore endpoint (private deployment mode only).** Pass the ID of the VPC's `com.amazonaws.<region>.bedrock-agentcore` interface endpoint as `SCL_AGENTCORE_VPC_ENDPOINT_ID` (CDK context `agentcore_vpc_endpoint_id`); synth fails without it. The internal load balancer forwards `/agentcore/*` to it, and COA's AgentCore runtimes accept calls only through it. It needs private DNS on, one subnet in each Availability Zone COA's private subnets use, and a security group that allows HTTPS (TCP 443) from the VPC CIDR. See [Private Deployment Mode](deploying-private.md#option-a-coa-in-your-vpc).

Pass the same variables to `make destroy-dev`.

#### Tier-1 metric execution timeout

Tier 1 executes the curated SQL attached to a matched metric. Each statement has
an explicit **35-second** timeout by default, rather than inheriting a database
client's shorter method default. Increase it when valid metric queries over a
large warehouse consistently time out:

```bash
# Allow a Tier-1 metric statement up to 75 seconds (default is 35)
SCL_TIER1_METRIC_TIMEOUT_SECONDS=75 make deploy-dev
```

The value must be an integer from **1 through 300 seconds**. Invalid values fall
back to 35 seconds and emit a configuration warning. The effective timeout can
still be lower: COA clamps it to the remaining outer request deadline and skips
the SQL call when less than one second remains, so this setting cannot keep a
query alive after its request expires.

`scripts/deploy.sh` maps the variable above to the CDK context parameter
`tier1_metric_timeout_s`. For a direct CDK deployment, pass
`--context tier1_metric_timeout_s=75` or set that key in `infra/cdk.json`. The
Serve runtime receives the resulting value as `TIER1_METRIC_TIMEOUT_S`; this
runtime variable is normally managed by the stack rather than set manually.

#### Tier-1 LLM matcher

Tier 1 reads a question with a deterministic spaCy matcher first. A question spaCy
declines goes to the LLM matcher: the model proposes a reading and a deterministic
grounder confirms every value, number and word against the governed catalog, declining
on anything it cannot confirm.

The LLM matcher is **on by default** (matcher mode `cascade`). Turn it off per
deployment to make Tier 1 deterministic only, with no model call:

```bash
SCL_TIER1_LLM_MATCHER=false make deploy-dev
```

`scripts/deploy.sh` maps the variable to the CDK context parameter
`serve_tier1_llm_matcher` (`true` or `false`; any other value fails the synth).
For a direct CDK deployment, pass `--context serve_tier1_llm_matcher=false`. Pass
it on every deploy: a deploy without it turns the matcher on again.

#### Database scan enrichment timeout

A database source scan runs an enrichment step (an ECS Fargate task that calls Bedrock once per discovered table). It is bounded by a deadline; when the deadline is hit the scan fails cleanly to `SCAN_FAILED` so the source can be deleted or re-scanned, rather than being stranded mid-scan. The default deadline is **120 minutes**, sized to comfortably cover a large source (roughly 2,000 tables at ~30–35 s per table with ten tables enriched in parallel).

Raise it only if you are onboarding a source large enough to exceed that — a scan that fails on the deadline reports `SCAN_FAILED`, and this is the knob to give it more time:

```bash
# Allow up to 180 minutes for enrichment (default is 120)
SCL_DB_SCAN_ENRICHMENT_TIMEOUT_MINUTES=180 make deploy-dev
```

The value is minutes and must be a positive number; CDK fails synth otherwise. On a direct `cdk deploy` (rather than the `make`/`deploy.sh` path) pass it as CDK context instead — `--context dbScanEnrichmentTimeoutMinutes=180`, or set it in the `context` block of `infra/cdk.json`. The Step Functions state-machine ceiling is derived automatically as this value plus two minutes, so the per-task deadline always trips first and routes the source to `SCAN_FAILED`.

#### Document preprocessing

**Behaviour change for existing document sources.** Document preprocessing now runs as an ECS Fargate task (4 vCPU / 8 GB) for **every** `DOCUMENTS` source, including sources on the default `pdfTextExtraction: embedded_text`, where it used to run in a Lambda function. Every ingestion and rescan therefore waits for a Fargate task to start before preprocessing begins, pays Fargate vCPU and memory charges for the task's run time, and counts against the account's Fargate vCPU quota (see [A.3](#a3-quotas-to-check-before-deploying)). A source that never uses `vision_llm` pays this too. In exchange, preprocessing is no longer bound by Lambda's 15-minute limit: it may run for up to 8 hours, inside the ingestion's 24-hour limit.

**Cross-account document sources need a trust policy update.** The preprocessing task assumes a cross-account source's `roleArn` with its own role, not the Lambda role those roles trusted before. After the upgrade deploys, add the ARN published at `/{prefix}/sources/doc-preprocessing-role-arn` to each such role's trust policy, or the source's next ingestion fails on `sts:AssumeRole`. See [S3 Bucket Source (Cross-Account)](sources.md#s3-bucket-source-cross-account).

**Document ingestions share a deployment-wide cap.** At most `doc_ingestion_max_concurrency` (CDK context, default **2**) document ingestions run at once, across every namespace and every document source. An ingestion over the cap is not rejected: the source stays `REGISTERED`, and the trigger logs `ingestion_capacity_full` and tries again every 60 seconds until a running ingestion finishes. While it waits, the source cannot be deleted or rescanned (both return `409`, as they do during any ingestion), and there is no execution to stop yet. Waiting ingestions are not started in the order they arrived, and two long `vision_llm` ingestions can hold both slots for hours. Raise the cap with `--context doc_ingestion_max_concurrency=4` on a direct `cdk deploy`, or in the `context` block of `infra/cdk.json`. Each extra ingestion can add a 4 vCPU preprocessing task and a 4 vCPU KG build task, so check the Fargate vCPU quota first, and under `vision_llm` the Bedrock tokens-per-minute quota too.


A document source with `pdfTextExtraction: vision_llm` sends every PDF page to the vision model (`bedrockVisionModelId`). Each preprocessing task keeps up to `vision_concurrency` page reads in flight (CDK context, default **25**). Page reads spend most of their time waiting on the model, so this value sets the throughput, and the model's **tokens-per-minute quota** is what limits it. Bedrock reserves a request's input tokens plus its output-token cap against that quota when the request starts, and when it ends charges its input tokens plus its output tokens times the model's output burndown rate. One ingestion at 60 page reads can exceed the default quota of a Claude Sonnet profile by itself, and `doc_ingestion_max_concurrency` (default **2**) lets two ingestions read pages at once. **Raise `vision_concurrency` only together with the Bedrock tokens-per-minute quota** of the inference profile you invoke (Service Quotas). The client retries a throttled request with backoff; a page still throttled after that is reported as a preprocessing issue, so lower `vision_concurrency` or raise the quota if pages fail with `ThrottlingException`. Set it with `--context vision_concurrency=40` on a direct `cdk deploy`, or in the `context` block of `infra/cdk.json`.

The `{prefix}-{env}-sources-structured-scan` CloudWatch dashboard (for example `coa-dev-sources-structured-scan`) has a vision model section. It charts the model's invocations, throttles, client and server errors and input and output tokens from `AWS/Bedrock`, which are account-wide for that model ID, and the `VisionInputTokens`, `VisionOutputTokens` and `VisionInvocations` metrics the preprocessing task publishes to `COA/Sources` per `NamespaceId` and `SourceId`. It estimates cost only for a model whose list price the stack records, which today is the default `global.anthropic.claude-sonnet-5-5`; any other `bedrockVisionModelId` gets the same charts and no cost estimate.

#### Neptune instance class

The knowledge-graph store is a single provisioned Neptune instance. It defaults to **`db.r8g.large`** (2 vCPU / 16 GiB) — the smaller Graviton class that keeps a first-time or single-tenant deploy's cost down. Neptune sizing is driven by **query concurrency × per-query cost, not graph size**: it allocates two query threads per vCPU, so `large` serves four concurrent SPARQL queries. A `db.r8g.large` runs about **$200/month** on-demand in us-east-1; each step up (`xlarge`, `2xlarge`) doubles both the instance and the price.

```bash
# Deploy dev Neptune on the larger class (default is db.r8g.large)
SCL_NEPTUNE_INSTANCE_CLASS=db.r8g.xlarge make deploy-dev
```

Raise it when SPARQL queries fail with `MemoryLimitExceededException` while CPU sits near 100% — Neptune runs its own memory manager, so query out-of-memory alongside a healthy-looking `FreeableMemory` is AWS's documented signal to add capacity, not a sign the graph is too big. This typically shows up under heavy concurrent load (e.g. a parallel benchmark run), not single-user traffic — a cache-resident graph that OOMs under concurrency often points at a pathological query shape worth fixing before paying for a permanently larger instance.

Valid values are any Graviton (`db.r8g.*`) Neptune instance class offered in your region and AZ. On a direct `cdk deploy` pass it as context instead — `--context neptune_instance_class=db.r8g.xlarge`. Changing the class on a later deploy is an **in-place modify with a short reboot** of that instance (no data loss, since storage is separate), so dev can resize up or down freely; for a non-`dev` environment, do it in a maintenance window or behind a multi-AZ failover.

#### Whole-request budget

Every `/query` request shares one wall clock across all tiers and strategies, defaulting to **200 seconds**. It is the outer bound that each per-stage timeout — including the translation budget below — sits inside, so raising a stage above it buys nothing.

```bash
# Allow up to 240 seconds per request (default is 200)
cdk deploy --context resolve_timeout_s=240
```

The value is seconds and is clamped to 10–300, so passing a larger number does not widen the budget. It is one setting on one runtime: REST, MCP and streaming callers all get the same figure, and it does not lift the transport-level 29-second REST ceiling described below. Raise it when questions on wide namespaces are cut off mid-answer rather than answered wrongly — and note that on the default `nl_to_sql_first` strategy the stages share this budget in order, so time an earlier stage spends is taken off the ones after it.

#### Metric integration timeout

`POST /evaluate-metrics` and `POST /evaluate-metrics/compile` under a namespace default to **29 seconds**. An edge-optimized API supports up to 29 seconds. For a Regional REST API, check the applied **Maximum integration timeout in milliseconds** quota for API Gateway in the deployment account and Region. AWS may require a lower regional throttle quota to approve an increase. [API Gateway integration timeout limits](https://aws.amazon.com/about-aws/whats-new/2024/06/amazon-api-gateway-integration-timeout-limit-29-seconds/)

Read the applied quota in the deployment Region, then configure a Regional API within that allowance. This example requires an applied quota of at least 60,000 ms.

```bash
aws service-quotas get-service-quota --service-code apigateway --quota-code L-E5AE38E3 --query Quota.Value
SCL_API_ENDPOINT_TYPE=REGIONAL SCL_QUERY_INTEGRATION_TIMEOUT_S=60 make deploy-dev
```

The equivalent CDK context keys are `api_endpoint_type` and `query_integration_timeout_s`. COA accepts whole seconds from 29 through 120. Plan an endpoint-type migration separately for an existing edge-optimized deployment. The setting applies to those metric integrations and their handler budget. Synchronous `/query` keeps its 29-second integration timeout. A shorter caller, source, or runtime deadline still applies. MCP `query` and the streaming Playground reach Serve directly. When Serve evaluates a governed metric, and when the MCP `evaluate_metrics` tool runs, they invoke the metric Lambda directly: the setting does not bound them, the metric function's own budget does (140 seconds by default, `metric_mcp_budget_s`), on either endpoint type.

#### Deep-reasoning gather budget

Tier-3 **deep reasoning** runs an agentic tool-use loop (graph traversal, vector search, NL→SQL, and the strategy retrievers) before it synthesizes an answer. The time it may spend *gathering* — before it must stop and synthesize from what it has — is bounded by a budget defaulting to **110 seconds**, sized to sit inside the whole-request budget above (`budget + a synthesis reserve < resolve_timeout_s`).

Unlike the whole-request budget, hitting this one is **not** an error: the agent gracefully stops gathering and synthesizes from whatever context it collected, so an exhausted budget surfaces as a **wrong or incomplete answer**, not a timeout. The effective gather budget is the smaller of this setting and the request's remaining time less 5 seconds: when Tier 1 and Tier 2 have already used part of the request, including on a fallback to deep reasoning, it stops sooner and answers with what it gathered instead of the request timing out. Serve logs `agentic_budget_cut_to_deadline` when that happens, so raising this setting alone does not lengthen gathering then. Raise it when deep-reasoning answers degrade in quality because the agent is being cut off mid-gather — typically under concurrency, where each request's wall-clock stretches and the loop runs out of budget before its retrieval tools finish (observed symptom: retrieval tools handed a near-zero deadline and returning nothing).

```bash
# Allow up to 145 seconds of gathering before synthesis (default is 110)
SCL_DEEP_REASONING_TIME_BUDGET_SECONDS=145 make deploy-dev
```

The value is seconds. It must stay below `resolve_timeout_s` minus the synthesis reserve (25 s), so when you raise it, raise `resolve_timeout_s` in step — the deploy wiring keeps the two together:

```bash
# Raise both so budget 145 + reserve 25 (=170) stays inside the 175 s request wall
SCL_DEEP_REASONING_TIME_BUDGET_SECONDS=145 SCL_RESOLVE_TIMEOUT_SECONDS=175 make deploy-dev
```

`scripts/deploy.sh` maps these variables to the CDK context parameters
`deep_reasoning_time_budget_s` and `resolve_timeout_s`. For a direct CDK
deployment, pass `--context deep_reasoning_time_budget_s=145 --context resolve_timeout_s=175`
or set those keys in `infra/cdk.json`. The Serve runtime receives them as
`DEEP_REASONING_TIME_BUDGET_S` and `RESOLVE_TIMEOUT_S`; these runtime variables
are normally managed by the stack rather than set manually.

#### Deep-reasoning step caps and ontology-lookup fast-fail

The gather loop is also bounded by **step** caps, not just the time budget, and those are the cheaper lever when answers are slow but not improving:

- `DEEP_REASONING_MAX_STEPS` (default **5**) — the maximum reasoning steps per sub-question. Each step is a serial planner LLM round-trip plus one tool call, so fewer steps means proportionally less latency. Lowered from 10: in the COA-100 runs the back half of a 10-step loop rarely improved accuracy but did inflate latency (serial round-trips), and a longer context tended to dilute rather than help.
- `DEEP_REASONING_MAX_NO_PROGRESS_STEPS` (default **2**) — consecutive no-progress steps tolerated before the loop stops with `no_new_information`. Lowered from 3 so a wandering loop stops quickly. `1` restores stop-on-first-miss.
- `DEEP_REASONING_ONTOLOGY_TIMEOUT_S` (default **6**, floored at 1) — a fast-fail cap on a single graph-backed ontology lookup. The lookup is one preparatory step, so it must not swallow a large slice of the gather budget when Neptune is slow: the underlying graph client's own read-timeout × retry can otherwise stack to ~16 s per lookup. On timeout the ontology degrades to empty (the soft-prior traversal still runs) rather than starving the step budget. Raise it only if ontology lookups legitimately need longer on a very large namespace; it cannot be disabled.

A namespace with many published ontologies (tens of ontologies, over a thousand classes) can exceed both this cap and the graph client's own read timeout, `NEPTUNE_TIMEOUT` (default **8** s). The trace then shows `ontology_lookup failed: TimeoutError`, or `RetryError` once only the cap is raised. Raise both, keeping the lookup cap below `DEEP_REASONING_PER_TOOL_TIMEOUT_S` (45 s). Synth fails if it isn't, or if either value is not a positive number:

```bash
SCL_DEEP_REASONING_ONTOLOGY_TIMEOUT_SECONDS=20 SCL_NEPTUNE_TIMEOUT_SECONDS=25 make deploy-dev
```

`scripts/deploy.sh` maps these to the CDK context keys `deep_reasoning_ontology_timeout_s` and `neptune_timeout_s`. `NEPTUNE_TIMEOUT` applies to every query through serve's Neptune client, not only this lookup.

`MAX_NO_PROGRESS_STEPS` counts only steps that gather nothing new. It is separate from the answer-stability signal described in [Deep-reasoning stop signals](#deep-reasoning-stop-signals) below.

Raise `MAX_STEPS` back toward 10 only if deep-reasoning accuracy demonstrably climbs with more steps on your workload — otherwise fewer steps is both faster and no less accurate.

#### Deep-reasoning stop signals

Four optional settings let the gather loop stop on two extra signals: how sure
the model is that it has enough, and whether its working answer has stopped
changing. All four are off by default, so a deploy that leaves them unset
behaves as before. [Deep-reasoning stop signals](serve.md#deep-reasoning-stop-signals)
in the Serve guide describes what each one does to the loop.

| Runtime variable | CDK context key | `make deploy-dev` variable | Default | Range |
| --- | --- | --- | --- | --- |
| `DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE` | `deep_reasoning_sufficiency_min_confidence` | `SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE` | `0.0` (off) | float 0.0–1.0 |
| `DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD` | `deep_reasoning_progress_similarity_threshold` | `SCL_DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD` | `0.0` (off) | float 0.0–1.0 |
| `DEEP_REASONING_STABILITY_STEPS` | `deep_reasoning_stability_steps` | `SCL_DEEP_REASONING_STABILITY_STEPS` | `2` | int 1–20 |
| `DEEP_REASONING_STOP_TELEMETRY` | `deep_reasoning_stop_telemetry` | `SCL_DEEP_REASONING_STOP_TELEMETRY` | `false` | `true/1/yes/on` or `false/0/no/off` |

- **Minimum confidence.** The loop accepts a "sufficient" verdict only when the
  model's confidence (0.0–1.0) is at least this value. A missing or malformed
  confidence counts as below the threshold, so the fail-safe is more retrieval,
  never an early stop. At `0.0` the verdict alone decides.
- **Similarity threshold and stability steps.** When the threshold is above
  `0.0`, each working answer is embedded with the request's existing embedding
  backend and compared by cosine to the previous compared one. The loop stops
  once `STABILITY_STEPS` compared answers in a row reach the threshold. With
  `singleCallSteps`, an answer is compared only when the gathered context has
  grown since the last comparison. Typical thresholds are 0.9–0.97.
- **Telemetry.** Records a `stop_signals` trace step (and a
  `deep_reasoning_stop_signals` log line) for each model reply that carries the
  signals and for the prefetch decision, so you can pick thresholds from real
  traffic before turning them on. It is also recorded whenever either threshold
  is above `0.0`. Telemetry never stops or holds back the loop, but it does
  embed working answers so it can record their cosine: one extra Bedrock embed
  call per compared reply, whose time counts against the loop's time budget.

Setting either threshold above `0.0`, or turning telemetry on, also asks the
model for a confidence with each reply, which changes the prompt. Compare
accuracy and latency before and after.

Set them with `make deploy-dev`:

```bash
# Require >=0.7 confidence before the loop may stop early
SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE=0.7 make deploy-dev

# Record stop-signal telemetry only, with both thresholds still off
SCL_DEEP_REASONING_STOP_TELEMETRY=true make deploy-dev
```

For a direct CDK deployment, pass the context key, for example
`--context deep_reasoning_sufficiency_min_confidence=0.7`, or set it in
`infra/cdk.json`. The serve stack passes each key to the runtime as the
variable in the table. These four are read only under their `DEEP_REASONING_*`
names; there is no `AGENTIC_*` alias for them.

Serve reads the values once, when the runtime starts. A malformed or
out-of-range value logs a warning and falls back to the default. Changing a
value is an AgentCore runtime update: redeploy the serve stack, after which new
sessions start with the new values. An MCP client keeps its Context Manager
session for as long as its MCP session is active, so reconnect it to pick them up.

#### NL→SPARQL translation budget

The Tier-2 **Ontop route** (`strategy` = `ontop`, `ontop_first`, or the second half of the default `nl_to_sql_first`) answers a question by translating it to SPARQL over the namespace's ontology and letting Ontop compile that to SQL. One wall clock covers the whole translation — T-Box assembly, the LLM call, SPARQL validation, and every validate-and-retry attempt — and it defaults to **60 seconds**.

Raise it when a trace shows `translation_timed_out`, which happens on wide namespaces where a complete T-Box makes a long prompt. Measured over 727 translations on a 175-class namespace: p50 **29.1 s**, p90 **44.7 s**, and **6.9%** already hitting the 60 s limit.

```bash
# Allow up to 120 seconds per translation (default is 60)
cdk deploy --context serve_vkg_translation_timeout_s=120
```

The value is seconds, clamped to 10–600; out-of-range values are clamped and logged, and an unparseable one keeps the default. Unset leaves the shipped 60 s, so upgrading moves nothing. It can also go in the `context` block of `infra/cdk.json`.

!!! warning "This route does not fit inside the 29-second REST timeout"
    A *median* translation already exceeds the whole REST budget, so raising this value does not make the Ontop route work over `POST /query` — the REST path's own deadline in the data-layer handler, about 28 s from when API Gateway calls the data layer after the authorizer (1 s under its fixed 29 s integration timeout), is not settable from `infra/` and ends the call first, which surfaces as the `504` in [Serve → Troubleshooting](serve.md#troubleshooting). Reach this route over the SSE-streaming Playground or the MCP server instead — neither sits behind API Gateway. See [Serve → Query Interfaces](serve.md#query-interfaces).

Three further ceilings sit above this knob and it cannot raise any of them: `resolve_timeout_s` (the whole-request budget above); roughly **half** of that if the request retries, because a rejected first SPARQL re-enters translation with a fresh budget; and **90 s** under `strategy="best"`, where each Tier-2 strategy is wrapped in its own timeout. On the default `nl_to_sql_first` strategy this route runs *second*, so whatever it spends is taken off Tier 3 within the same request. Raise it well past 60 s only for callers that pin `options.strategy` to `ontop` or `ontop_first`, or raise `resolve_timeout_s` in step.

#### Lambda reserved concurrency

The VKG reloader Lambda reserves concurrent executions (default **5**) to bound its blast radius. Document preprocessing runs on ECS Fargate and does not consume Lambda reserved concurrency. On an account whose **Lambda concurrent-executions quota** (`L-B99A9384`) is at the reduced default of **10** — which AWS applies to some new accounts — reserving any concurrency can be rejected because it would drop unreserved capacity below Lambda's account-wide minimum of 10. The deploy then fails and rolls back on `<prefix>-<env>-vkg` with:

```
Specified ReservedConcurrentExecutions for function decreases account's
UnreservedConcurrentExecution below its minimum value of [10].
```

The preflight check (`scripts/preflight-deploy.sh`) catches this before CDK runs. Raising the quota via `request-service-quota-increase` on `L-B99A9384` opens an AWS Support case rather than being granted immediately, so the fast unblock is to deploy without the reservations:

```bash
# Deploy without reserving Lambda concurrency (default is 5)
SCL_LAMBDA_RESERVED_CONCURRENCY=0 make deploy-dev
```

The value must be a non-negative integer; CDK fails synth otherwise. `0` (or unset via context) omits the reservation entirely — the functions then draw from the shared unreserved pool with no dedicated guarantee or cap, which is fine for a single-tenant evaluation. On a direct `cdk deploy`, pass it as context instead — `--context lambda_reserved_concurrency=0`, or set it in the `context` block of `infra/cdk.json`.

#### Guardrail safeguard tier

Both Bedrock guardrails (`<prefix>-<env>-guardrail` for user queries and `<prefix>-<env>-retrieval-guardrail` for ingested documents and retrieved chunks) run on the **Classic** tier by default. Classic content filters support English, French and Spanish only, so prompt injection written in another language, Japanese for example, is not detected. The same limit applies to the denied topics. The "System internals disclosure" topic, which blocks requests for the assistant's system prompt, screens requests only, and on Classic neither it nor the prompt-attack filter supports Japanese, so a request for the prompt written in Japanese is not reliably blocked. If your users or documents are in another language, switch both guardrails to the **Standard** tier, which has [broader language support](https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails-tiers.html). For a deployment whose namespaces are in Japanese, we recommend Standard. The retrieval guardrail also screens what the Ontology designer's assistant reads, a steward's message included (see [Asking the assistant](ontologies.md#asking-the-assistant)), so on Classic a prompt attack written to the assistant in Japanese is not detected either.

The Standard tier requires cross-Region inference through a system-defined guardrail profile, so the text a guardrail screens can be processed in any destination Region of that profile, not only the deployment Region. Pick the profile for your geography (for example `us.guardrail.v1:0`, `eu.guardrail.v1:0`, `apac.guardrail.v1:0`) and check its [destination Regions](https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails-cross-region-support.html) against your data-residency requirements before you enable it. From `ap-northeast-1`, for example, `apac.guardrail.v1:0` can route to `ap-northeast-2`, `ap-northeast-3`, `ap-south-1`, `ap-southeast-1` and `ap-southeast-2`.

On an existing deployment, switch in two deploys. The guardrail stack deploys before the stacks whose roles call it, so going straight to Standard leaves those roles without permission on the profile until their stacks update, and every guarded call in between fails with `AccessDeniedException`:

```bash
# 1. Grant the callers' IAM on the profile; the guardrails stay Classic
SCL_GUARDRAIL_PROFILE=apac.guardrail.v1:0 make deploy-dev
# 2. Switch both guardrails to Standard
SCL_GUARDRAIL_TIER=standard SCL_GUARDRAIL_PROFILE=apac.guardrail.v1:0 make deploy-dev
```

A new deployment can go straight to step 2. CDK fails synth on `guardrail_tier=standard` without a profile and on a value that is not a profile id. On a direct `cdk deploy`, pass `--context guardrail_tier=standard --context guardrail_profile=<profile id>`. To go back to Classic, deploy without `SCL_GUARDRAIL_TIER`; keep `SCL_GUARDRAIL_PROFILE` for that deploy so the roles keep the permission until the guardrails have changed.

Changing the tier updates the existing guardrails in place, and their IDs stay the same. The filter strengths are the same on both tiers, but they were tuned on Classic; the Standard tier can block text that Classic allowed, so watch the [block rate](#guardrail-observability) after you switch.

#### PII masking in questions

The user-query guardrail (`coa-dev-guardrail`) anonymizes email addresses, phone numbers, US Social Security numbers and card numbers on both the question and the answer, so that personal data is masked in what the model reads and returns. Names are masked in the answer only: a question names the entities it asks about (shows, artists, brands, customers), and a name masked on the way in would reach the model as `{NAME}` instead. The question is not shown to anyone else, and data is read under the caller's own grants. The retrieval guardrail masks nothing, because named entities are what ingested documents are about. The Ontology designer's assistant is screened with the retrieval guardrail, so a name in a steward's message, in the draft or in the documents reaches the assistant as it is written.

Every structured strategy refuses to run a query that filters on a masked placeholder (see [Tier 2](serve.md#tier-2--structured-query-nl-to-sql)): the flat NL-to-SQL strategy, the writer-first SQL agent, the native SPARQL strategy and the VKG (Ontop) strategy, and through them Deep Reasoning's structured tools and the hybrid candidate query. So a question whose value the guardrail masked does not return a confident wrong number. A governed SPARQL metric's stored query is exempt — it runs as written with no dimensions, so a placeholder cannot appear in it.

For benchmarking only, a non-production deployment can make serve ignore both guardrails with `npx cdk deploy <prefix>-dev-serve --exclusively -c serve_guardrails_disabled=true`. This also removes the prompt-attack and denied-topic filters from serve, so it is refused in `env=prod`, and serve logs `guardrails_disabled_by_configuration` at ERROR on every cold start. There is no per-request or per-entity switch.

#### Contextual grounding check (provisioned, not active)

The user-query guardrail is created with contextual grounding filters (GROUNDING and RELEVANCE, threshold 0.7), but they do not score any answer today. Bedrock runs this check only when a request marks a grounding source and a query, and no COA call marks them, so Tier 3 answers are not checked for grounding or relevance. The guardrail's other policies (content filters, denied topics, PII masking) are unaffected.

The check is not turned on yet because of these constraints:

- **A Bedrock limit:** the check accepts at most 100,000 characters of grounding source, 1,000 of query and 5,000 of response (see [contextual grounding check](https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails-contextual-grounding-check.html)). A Tier 3 synthesis context can be several times the source limit.
- **How COA configures it:** the Bedrock API has a tier setting for the grounding filters, but the CloudFormation guardrail resource this stack uses does not expose it, so the filters run on the Classic tier even when `guardrail_tier=standard` moves the content filters and denied topics to Standard. Classic grounding supports English, French and Spanish only.
- **How COA builds the prompt:** the grounding source would be the text the model reads, and Tier 3 marks retrieved document text against prompt injection. As sent, it is not the plain text the check needs to compare the answer with.

#### Tier-2 NL→SQL ontology foreign-key expansion

When Tier 2 answers a question with flat NL→SQL, it first retrieves the tables that best match the question. It then follows the ontology's foreign keys one step out from those tables and adds the tables it reaches, with their columns and join keys, to the prompt. This lets the model write a join to a table the search did not rank. It is **on by default** and needs the ontology graph (Neptune); a deployment without one skips it and uses the retrieved tables alone. If the graph query fails, the question is still answered from the retrieved tables.

Two settings control it:

```bash
# Turn the expansion off for the whole deployment (default: on)
SCL_NL2SQL_GRAPH_EXPAND=false make deploy-dev

# Let it append up to 12 walked tables (default is 8)
SCL_NL2SQL_GRAPH_EXPAND_MAX_TABLES=12 make deploy-dev
```

- **`serve_nl2sql_graph_expand`** — `false`/`0`/`off`/`no` turns it off; `true`/`1`/`on`/`yes` turns it on explicitly. Any other value is ignored and the default (on) applies.
- **`serve_nl2sql_graph_expand_max_tables`** — how many walked tables may be added. `0` adds none. A value that is not a whole number falls back to 8, and a negative one is treated as `0`; both log a warning. The graph tool caps the walk at 200 tables whatever you set. Raise it when the table a join needs is often missing from the prompt and the prompt has room.

Leaving either setting unset leaves the runtime's default in charge; the stack only sets the Serve runtime variable (`SERVE_NL2SQL_GRAPH_EXPAND` / `SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES`) when you pass a value. Changing either one is a stack update, not an image rebuild. A single request can also override the deployment setting with `options.flatGraphExpand` (`true` or `false`). An A/B test that compares the expansion on and off must pass `flatGraphExpand: false` for the "off" arm; leaving the option out now means on.

`scripts/deploy.sh` maps the variables above to the CDK context parameters `serve_nl2sql_graph_expand` and `serve_nl2sql_graph_expand_max_tables`. On a direct `cdk deploy`, pass them as context instead — `--context serve_nl2sql_graph_expand=false` — or set them in the `context` block of `infra/cdk.json`.

A separate, off-by-default lever votes across several SQL candidates: a request with `options.flatSqlVoteK` set to 2–5 (or a Serve runtime with `SERVE_NL2SQL_VOTE_K` set) generates that many statements from the same schema context, runs each distinct one, and returns the result most of them agree on, at up to that many times the model and warehouse cost. It has no CDK context parameter; the vote is skipped when the request deadline cannot fit it. See the `SERVE_NL2SQL_VOTE_K` row in `packages/context-manager/README.md`.

#### Deep Reasoning default options

A Deep Reasoning request that leaves an option unset gets the recommended value
(see [Deep Reasoning request options](serve.md#deep-reasoning-request-options)).
A request on the streaming endpoint can turn any option off itself; a REST
`Query` carries no per-request options, so for REST callers the deployment
setting is the only switch. To put every option back to off for the whole
deployment:

```bash
SCL_DEEP_REASONING_DEFAULT_OPTIONS=off make deploy-dev
```

`make deploy-serve` takes the same variable and updates only the serve stack.
The deploy scripts (`scripts/lib/deploy-context.sh`) map it to the CDK context
parameter `serve_deep_reasoning_default_options`, and the stack then sets
`DEEP_REASONING_DEFAULT_OPTIONS` on the Serve runtime; `off`, `false`, `0` and
`no` all switch the defaults off. It is not stored: a deploy without it turns
the recommended options back on. Changing it is a stack update, not an image
rebuild.

#### Graph sources

Every deployment supports graph sources (`RDF_SPARQL`, an Amazon Neptune cluster registered as a source; see the [Sources Guide](sources.md#registering-an-rdfsparql-graph-source)). For them, COA deploys:

- the graph-verify pipeline (a queue, its dead-letter queue, a Lambda and their alarms);
- the claim-release alarm, which fires when deleting a graph source fails to release its cluster claim;
- the SPARQL egress rules;
- the Neptune read grants for source clusters;
- the native NL→SPARQL Tier-2 strategy;
- the "Graph database (SPARQL)" option in Connect Source.

A deployment that turned graph sources off gets every graph resource above at its next deploy; see the upgrade note under [Governed metrics API and metric interchange](#governed-metrics-api-and-metric-interchange).

- **External Neptune graph sources.** `graph_source_neptune_clusters` grants the metric API and serve role `ReadDataViaQuery`, and the sources verify role `GetEngineStatus`, on a comma-separated list of cluster resource IDs (`cluster-...`) in the deployment's account and region. It grants no writes. Each entry may instead be `export:<CloudFormation-export-name>` when another stack exports its cluster resource ID. Cluster names, ARNs, wildcards and malformed export references are refused.
- **The metric API graph route.** Each approved, verified source supplies its own Neptune endpoint. `graph_source_neptune_clusters` supplies the same cluster resource IDs to the API's runtime allowlist and its `ReadDataViaQuery` grant, so sources on several listed clusters can evaluate concurrently. The API resolves each source's namespace claim to a cluster and checks its host against Neptune's endpoints before constructing an executor. Its additional `rds:DescribeDBClusters` and `rds:DescribeDBClusterEndpoints` grants are read-only and scoped to cluster and cluster-endpoint ARNs in this account and region. Resolution is cached for at most one minute; namespace claims and the current allowlist are checked on every request. An unlisted cluster, spoofed host or lookup failure returns `graph_source_unusable` with zero query executions. Graph sources cannot read the platform catalog cluster.
- **Existing graph endpoint settings.** `metric_api_graph_neptune_endpoint` remains an optional Neptune writer host (without scheme, port or path), or `export:<CloudFormation-export-name>`. It requires a non-empty `graph_source_neptune_clusters` grant list; synth refuses an endpoint without one. It preserves the `COA_GRAPH_NEPTUNE_ENDPOINT` environment setting and existing export imports. Newly deployed APIs select each registered source's endpoint instead; older APIs without the runtime cluster allowlist retain single-endpoint confinement. New deployments do not need this setting. Neither context key has an `SCL_*` pass-through: use CDK context or the context file for `infra/scripts/deploy-env.sh`.
- **The affinity demo.** Its optional Neptune stack is a separate CDK app in `examples/affinity-graph`; the product app and `infra/contexts/example.json` do not provision it. The example preserves the existing stack name, resource logical IDs, both exports, deletion protection and retention policies. When moving an existing deployment, use the `export:` forms to preserve its existing CloudFormation imports. See the example's README for the context values and read-only synth/diff commands.

Running AgentCore sessions keep the previous runtime version until they go idle (about 15 minutes), so test from a new session after deploying. Through MCP, a new session means a new MCP session: reconnect the MCP client.

#### IPv4 preference in the service images

The Python images that run in the VPC (Serve, MCP, ontology engine, database scan enrichment, document preprocessing and document KG build) prefer IPv4 when an endpoint resolves to both IPv4 and IPv6 addresses. It is **on by default** because it changes nothing where IPv4 works, and it fixes dual-stack subnets without IPv6 egress to AWS, where each IPv6 connect stalls for minutes and signed OpenSearch Serverless requests expire with `403 Forbidden`. Turn it off only if your subnets route IPv6 to AWS and you want IPv6 tried first.

```bash
# Keep glibc's IPv6-first address order (default: prefer IPv4)
SCL_PREFER_IPV4=false make deploy-dev
```

The value must be `true` or `false`; CDK fails synth otherwise. `scripts/deploy.sh` maps it to the CDK context parameter `prefer_ipv4`, so on a direct `cdk deploy` pass `--context prefer_ipv4=false` instead. It is a Docker build argument, so changing it rebuilds the images that CDK builds.

Images passed in pre-built through the `*_image_uri` context keys (`context_manager_image_uri`, `ontology_engine_image_uri`, `sources_db_enrichment_image_uri`, `sources_preprocessing_image_uri`, `sources_kg_build_image_uri`), as CI and `scripts/deploy-serve.sh` do, were built without this argument and keep the Dockerfile default, so they prefer IPv4. `prefer_ipv4=false` cannot change them: synth still checks the value and prints a warning naming each such image. To opt out there, build the image with `--build-arg PREFER_IPV4=false`.

A serve image built from anything but `packages/context-manager/Dockerfile` must also set `COA_SERVE_LISTEN_ALL=1`, as that Dockerfile does. Without it, `python -m coa_serve.main` listens on `127.0.0.1` only, and AgentCore cannot reach the server. Do not expose a serve image's port anywhere a request can reach it without a JWT authorizer that checks the token against this deployment's user pool and app clients, as the AgentCore runtime this repository deploys does: serve takes the caller from that token.

#### Governed metrics API and metric interchange

Every deployment includes the governed-metrics API and metric interchange:

| Surface | What COA deploys |
|---|---|
| Governed-metrics API | EvaluateMetrics (`POST .../evaluate-metrics`), its catalog (`GET .../evaluate-metrics/catalog`), CompileMetrics (`POST .../evaluate-metrics/compile`), the segment routes, and unified governed-document import, validation and export; and the metric API's Athena and Glue reads for EvaluateMetrics on SQL sources. The metric API's own metric routes read `fragment` bodies, answer every kind as `Metric` (`models`, or `?view=models` alone) and write governed records ([Metrics](metrics.md#fragment-metrics-and-expression)). The MCP server registers the metric tools that read or check, `get_metric`, `validate_metric`, `get_metric_catalog`, `compile_metrics`, `evaluate_metrics`, `validate_metric_model`, `list_segments` and `get_segment`, and, only with the opt-in `mcp_metric_write_tools` ([MCP metric write tools](#mcp-metric-write-tools)), the ones that write or delete: `create_metric`, `update_metric`, `import_metric_model`, `delete_metric` and `delete_segment`. The `list_metrics` tool asks `readMetric` instead of `viewNamespace` ([Agent access](agent-access.md#schema-visibility)), and the MCP runtime may read the namespaces table. Serve runs Tier 1's fragment path, its value index and the spaCy model ([Serve](serve.md#fragment-metrics)). The console uses these routes and `?view=models`. |
| Metric interchange | The unified ImportMetrics/ExportMetrics encodings `ossie`, `coa-native`, `metric-records` and `osi`, and the console's file choices for them. The legacy OSI upload and job routes keep their behavior. |

**Upgrading.** A deployment that turned the governed-metrics API, metric interchange or graph sources off gets them
at its next deploy. Setting `SCL_EVALUATE_API`, `SCL_GRAPH_SOURCES` or `SCL_METRIC_INTERCHANGE` to an on value now
only prints a warning; setting one to an off value (`off`, `false`, `0` or `no`) stops `scripts/deploy.sh` and
`scripts/deploy-serve.sh` before they synthesize any stack (`deploy-serve.sh` may already have built and pushed
its image by then), and setting the CDK context keys `evaluate_api`, `graph_sources`
or `metric_interchange` to any value fails synth. Remove them from your deploy configuration, `infra/cdk.json` and
any context file.

What else changes for an existing deployment and its clients:

- **IAM.** Besides the Athena and Glue reads, the 8182 egress and the Neptune grants, every metric API function
  gains `lakeformation:GetDataAccess` on `*` (the action takes no resource; Serve already holds it).
- **MCP roles.** The `list_metrics` tool asks `readMetric`. A custom role that has only `viewNamespace` must add
  `readMetric`, or `list_metrics` answers `403`.
- **MCP metric tools.** The MCP server gains the metric tools that read or check. The ones that write or delete are
  not registered unless the deploy sets `mcp_metric_write_tools` ([MCP metric write tools](#mcp-metric-write-tools)),
  so an upgraded deployment keeps v0.3.11's read-only MCP posture.
- **UpdateMetric over a fragment metric.** A `PUT` with an `expression` and no `fragment` over a fragment metric is
  refused `409` (`kind_mismatch`) and changes nothing; send `?view=models` to convert it to raw SQL on purpose
  ([Metrics](metrics.md#fragment-metrics-and-expression)). A `PUT` with a `view` other than `metrics`, `models` or
  `model` is now `400`; the route ignored the query string before.
- **Error type header.** Metric error answers carry `X-Amzn-ErrorType` naming their Smithy error shape, so a
  generated client raises `ConflictError` for a `409` `in_use`, not an error named `in_use`
  ([Metrics](metrics.md#error-answers)).
- **REST `POST /query`.** The handler now reads the known members inside an `options` object as well as at the top
  level, and a top-level member wins. An `options` that is not an object is `400`, where it was ignored before.
- **Listing metrics.** Without a view, one `nextToken` pages over every kind, so a page's `metrics` can hold fewer
  than `maxResults` raw SQL metrics, or none, while `nextToken` is still present. A v0.3.11 client must follow
  `nextToken` until it is absent, not stop at a short or empty page; one that cannot should send `?view=metrics`.
- **Bulk delete.** A `deleteAll` (or filter) with no view deletes metrics of every kind, including the fragment,
  aggregate and SPARQL metrics a v0.3.11 client cannot list. A "delete all, then re-import" job therefore also
  deletes console-authored governed metrics on every run, and can stop with `409` (`in_use`) after earlier batches
  were deleted. Send `?view=metrics` to delete raw SQL metrics only.
- **Rolling back to v0.3.11.** v0.3.11 still has the graph-source switch, off by default: deploy it with
  `-c graph_sources=on` (or `SCL_GRAPH_SOURCES=on`) when any namespace has a graph source, or those sources stop
  answering. See also [Rolling back to an earlier release](#rolling-back-to-an-earlier-release).
- **Terraform.** The `evaluate_api`, `metric_interchange` and `graph_sources` variables are gone from every root, so
  passing one with `-var` is an error; on an existing sources root, import the Lambda-created log groups once
  with `terraform import` before the first apply, as `terraform/README.md` describes.

#### MCP metric write tools

The MCP server's metric tools that write or delete, `create_metric`, `update_metric`, `import_metric_model`,
`delete_metric` and `delete_segment`, are registered only when the deployment opts in. Off by default, the server
lists the read tools only, as the v0.3.11 MCP server did, so an MCP client that auto-approves every COA tool (a
Claude Code allowlist entry `mcp__coa__*`, a Kiro `autoApprove` list, "always allow" in Cursor or Claude Desktop) or
an unattended agent cannot write or delete metrics after an upgrade.

```bash
SCL_MCP_METRIC_WRITE_TOOLS=true make deploy-dev
```

| Deploy path | Setting | Default |
|---|---|---|
| `scripts/deploy.sh` (a full deploy; `deploy-serve.sh` deploys only the serve stack, not the MCP runtime) | `SCL_MCP_METRIC_WRITE_TOOLS=true` | unset: off |
| CDK | `-c mcp_metric_write_tools=true` (`true` or `false`; any other value fails synth) | `false` |
| Terraform | `mcp_metric_write_tools = true` in the `mcp` root | `false` |

On, the MCP runtime gets `MCP_METRIC_WRITE_TOOLS_ENABLED=true` and registers the five tools, which keep the
REST API's permissions (`manageMetric`). Leave them out of every client's auto-approve list. The setting is not
persisted: pass it on every deploy, or the next deploy turns the tools off again. The REST metric routes and the
console are not affected. Reconnect MCP clients after the deploy so that they list the tools again.

#### Graph Tier 1 and metric refresh

These are CDK context keys. `scripts/deploy.sh` and `scripts/deploy-serve.sh` pass a key through from the `SCL_*`
variable its row names ("Deploy script: …"). A key with none (`serve_graph_tier1`, `serve_tier1_refresh_interval_s`)
is set with `cdk deploy -c key=value` from `infra/`. Any key can also be persisted in the `context` object of
`infra/cdk.json`, so a later Serve-only deployment uses the same values.

| Context key | Default | Values and effect |
|---|---|---|
| `serve_graph_tier1` | Off | Sets `SERVE_GRAPH_TIER1`. The runtime enables graph Tier 1 ahead of the SQL Tier-1 steps for `1`, `true`, `on` or `yes` (case-insensitive, with surrounding whitespace ignored). Other values keep it off. For example, `-c serve_graph_tier1=true`. |
| `resolve_timeout_s` | `200` | Deploy script: `SCL_RESOLVE_TIMEOUT_SECONDS`. Sets `RESOLVE_TIMEOUT_S`, serve's whole-request budget, from `10` to `300`. It sits above `serve_tier1_route_seconds`: the timeout chain of a governed Tier 1 call is MCP invoke `210` > serve request `200` > one governed call `130` <= metric API budget `140` < metric API Lambda `150` (seconds). |
| `serve_tier1_route_seconds` | `130` (or the metric API budget when lower) | Deploy script: `SCL_SERVE_TIER1_ROUTE_SECONDS`. Sets `SERVE_TIER1_ROUTE_SECONDS`, the most one governed Tier 1 call may take; serve's own default is `130` too, so the variable is set only for another value. Must be below `resolve_timeout_s` and within `metric_mcp_budget_s`. |
| `metric_api_timeout_s` | `150` | Deploy script: `SCL_METRIC_API_TIMEOUT_SECONDS`. The metric API Lambda's timeout in seconds, `30` to `900`. A direct invocation (serve's governed Tier 1, the MCP server) is not bounded by API Gateway's 29 s, only by this and the budget below. |
| `metric_mcp_budget_s` | `140` (or 5 s under `metric_api_timeout_s` when lower) | Deploy script: `SCL_METRIC_MCP_BUDGET_SECONDS`. Sets `METRIC_MCP_BUDGET_S`: the longest a direct invocation of the metric API may work. The caller's `timeoutMs` can only narrow it. Must be at least 5 s under `metric_api_timeout_s`, which the function needs to return its typed answer, so raising it past `140` means raising `metric_api_timeout_s` first (the MCP server's read timeout follows that timeout plus 5 s). The function takes the value as set and still stops early when the Lambda has less than the budget left. |
| `metric_graph_source_timeout_s` | `metric_mcp_budget_s` + `5` | Deploy script: `SCL_METRIC_GRAPH_SOURCE_TIMEOUT_SECONDS`. Sets `METRIC_GRAPH_SOURCE_TIMEOUT_S`, a registered graph source's own query ceiling, above the budget so the call's deadline ends a long count. At most `metric_api_timeout_s`. |
| `metric_api_memory_mb` | `1769` | Deploy script: `SCL_METRIC_API_MEMORY_MB`. The metric API Lambda's memory, `128` to `10240`. The graph route is CPU-bound and Lambda CPU scales with memory: one vCPU at `1769` MB (a count that took 35 to 48 s at `512` MB took 4 to 5 s at `1769`). |
| `mcp_cm_invoke_timeout_s` | `210` | Deploy script: `SCL_MCP_CM_INVOKE_TIMEOUT_SECONDS`. Sets `CM_INVOKE_TIMEOUT_S` on the MCP server: how long it waits for serve, over serve's request cap. |
| `serve_tier1_refresh_interval_s` | `3600` seconds (one hour) | Sets `SERVE_TIER1_REFRESH_INTERVAL_S`, the periodic metric refresh interval. CDK accepts whole seconds from `60` through `86400` and rejects other values. For example, `-c serve_tier1_refresh_interval_s=60`. |
| `tier1_max_members` | `10000` | Deploy script: `SCL_TIER1_MAX_MEMBERS`. Sets `TIER1_MAX_MEMBERS`, the most members a governed Tier 1 members or examples answer reads (a positive whole number). A larger member set is refused `row_limit`. Keep it at or below `metric_graph_max_members`: a governed graph read that asks for more members than the graph source allows is refused `out_of_bounds`. |
| `metric_graph_max_members` | `10000` | Deploy script: `SCL_METRIC_GRAPH_MAX_MEMBERS`. Sets `METRIC_GRAPH_MAX_MEMBERS` on the metric API: the most members one graph members read returns, kept at least one below the graph executor's row cap. A larger member set is refused `row_limit`. |

Serve reaches EvaluateMetrics, its catalog and CompileMetrics by invoking the metric API function directly (the
`METRIC_SERVICE_LAMBDA_ARN` the MCP server reads too), not through API Gateway, so a long count is not cut off at 29 s.
Serve's runtime is always named the function and holds `lambda:InvokeFunction` on that one function and no other; serve
builds the caller's identity from the validated token, checks `readMetric` and the schema-visibility rights itself, and
the function applies the caller's own metric grant. Where the setting is absent (a local run, say), `structuredRequest`
is not read (the body is answered by the tiers as a question) and governed and graph Tier 1 stay off. REST
EvaluateMetrics through API Gateway is unchanged for other callers. `serve_evaluate_api_url` and
`serve_metric_transport` are removed: synth fails if either is set.

!!! note "Graph Tier 1 and metric-only grants"
    Graph Tier 1 reads a graph metric's filter values from the segments of the metric's value class that the catalog lists for the caller. Under a strict grant, the catalog lists only the segments `allowedMetrics` names, so a caller whose grant names a graph metric but none of those segments can't filter that metric by a value: Graph Tier 1 declines and the question falls through to SQL Tier 1 and Tier 2. Granting one of the class's segments as well restores it. While the metric grant runs in report mode, the catalog lists every segment, so with Graph Tier 1 on, a segment the grant would hide can lend its values to a question about a permitted metric of the same value class. Report mode serves unrestricted answers by design.

#### Metric grants (`allowedMetrics`)

**Upgrading an existing deployment.** Before deploying the upgrade, pause new asynchronous OSI import submissions from all clients and leave the existing import worker running. Pause direct MCP metric calls and disconnect old MCP sessions. If `context_manager_image_uri` supplies the MCP image, use an image built from the upgraded code. Let queued, running and recoverable imports finish, including any outstanding retries. Keep admissions paused until both the API and metric-service stacks complete. The old writer flattened group membership into a comma-separated string. No worker can distinguish a comma inside a group name from a group separator in that record. If a historical job needs replay after cutover, the owner must resubmit it under a fresh authenticated request and check the results of any entries already applied.

Deploy with the existing prefix and environment. The CDK stack dependencies put the API authorizer and, when enabled, the MCP runtime ahead of the data-layer and metric-service handlers. API Gateway invokes those two handlers through a role scoped to their named Lambda ARNs, which also supports new installations. On the first deployment of the new owner format, the metric-service stack checks every page of its jobs table for active imports before updating either the metric API or its worker. An active job stops this stack update; let it finish and retry the deployment. Keep import admissions paused through the entire update. For selective CDK deployments, include dependencies (omit `--exclusively`). After cutover, reconnect MCP clients with fresh AgentCore runtime session IDs, resume submissions and verify a multi-group user can submit and poll an import.

A namespace grant restricts its principal's metric access with `allowedMetrics`, by name or existing metric ID. The restriction applies to the metric API, console, MCP, CompileMetrics, EvaluateMetrics, interchange imports and exports, structured Serve requests and all three Serve tiers. Existing IDs authorize their current metric names on both name and model routes. A segment can be granted by its own ID or declared name; a name resolved from a metric ID does not authorize a same-named segment. A declared empty list denies all metric reads and writes. Omitting the list leaves access unrestricted, subject to Cedar permissions. When several grants on the same namespace apply to a caller (for example a user grant and a group grant), the declared lists are combined: the caller may use any metric that any declaring grant lists, and grants that omit the list add no restriction and remove none. So an empty list on a user does not revoke metrics a group grant lists; to deny everything, every grant that applies must declare an empty list, or the other grants must be revoked.

Hidden metrics answer as absent and are omitted from lists, exports, counts and diagnostics. Create, update, validate and import require permission for every target before looking up that target or a name conflict, including dry runs and idempotent retries. A forbidden existing or absent target returns the same generic 403. Pre-grant a new name before creating or importing it. An import supplying an explicit ID and name requires permission for both; an ID cannot authorize renaming an object to an ungranted name. Conflicts between permitted objects retain their normal errors. A delete or write blocked by a hidden dependent may return `in_use`, but its diagnostic contains no dependent names or counts.

The grant cannot widen when its backend is unavailable: a request without a caller identity receives 403, and an unreadable grant receives retryable 503. Local MCP metric and schema tools refuse without authenticated caller context before contacting a backend. Deploy the updated metric-service stack with the code: the import worker needs `RRM_TABLE_NAME` and `dynamodb:Query` on the grant table's `PrincipalIndex`; Serve also needs its grant-table configuration. Current ID resolution failures likewise fail closed.

Queued imports re-read their trusted owner's current grant before every applied target in new or restored plans and before each mutation-token cleanup. A Cedar policy change takes effect for jobs started after it; `allowedMetrics` changes also apply to jobs already running. Old jobs without an established owner refuse writes and must be submitted again under current authority. Restricted callers can poll jobs owned by their authenticated principal, queued under a strict nonempty metric grant, while that entire admission grant remains permitted. Revoking any admitted permission hides the job, even if that permission was unused. Status and progress counts remain readable; free-text errors and warnings are withheld because they lack per-metric provenance. Legacy jobs and jobs without this ownership and admission proof read as absent. Cached create/import responses cannot replay under changed authority. For a restricted current grant, prior assistant turns are withheld from session replay and resumed model context; user turns remain. New responses still apply the current grant.

Tier 2's ontology strategy keeps only permitted metrics among the 50 most similar candidates; it does not backfill a permitted metric ranked below that window. Deep reasoning's ontology lookup never returns the governed-metrics graph. The ontology version detail, the deploy refusal, the proposal's held auto-deploy (also in the proposal list), the Ontology designer's Checks and Accept preview, and the checks the designer assistant runs in a turn the caller begins (a message or a competency question check) list the governed metrics a change would break; for a caller whose grant declares `allowedMetrics` they name none and give no count, and say only that some would break. Such a caller also reads none of the text that an Ontology designer assistant turn which showed the governed metrics wrote, or a turn from before turns recorded it: the chat events' text, a change set's reason (also in the draft history) and a competency question check's query, explanation and sample rows are withheld. A change set's changes stay, with their lines in the change set, the chat and its preview, also while it waits to be applied: they are what applying it writes into the draft, so a label or comment in them can still name a governed metric. Sending a designer message again with the same `clientToken` after the caller's metric visibility changed returns a 409 instead of the earlier turn. Acknowledging a breaking metric needs its ID, so such a caller cannot deploy past them. Namespace deletion and private operator publication, indexing and logs remain controlled by their infrastructure permissions, rather than a viewer's metric grant.

This is **strict by default**. To watch its effect first, set `metricGrantMode` in the SSM deploy config (`/{prefix}/config`):

```json
{
  "metricGrantMode": "report"
}
```

In `report` mode the metric API answers as it would for an unrestricted caller. It logs each request where strict mode would hide metrics (`metric_grant_would_hide`, with their count and a 12-character digest of each, never their names). Requests without a caller identity receive 403; unreadable grants or current ID resolution receive 503 in both modes. Remove the key, or set `"strict"`, to enforce. Any other value fails `cdk synth`. Changing it is a stack update.

Report mode is a window with an end. `report` needs the CDK context `metric_grant_report_until` (`deploy.sh` sets it from `SCL_METRIC_GRANT_REPORT_UNTIL`): a date, `2026-11-30`, read as 00:00 UTC, or a time, `2026-11-30T12:00:00Z`. `cdk synth` refuses report mode without it, or in any other form. The stack passes it unchanged to the metric API as `METRIC_GRANT_REPORT_UNTIL`. From that time on, the API enforces the grant as in strict mode, and it does so too if the time is unset or can't be read, logging `metric_grant_report_mode_expired` or `metric_grant_report_mode_misconfigured` once per cold start. Queued imports resolve the owner's current grant and the deployment's current report window before each applied target and token cleanup; once that window ends, they enforce it strictly. While report mode is in effect, each request emits `MetricGrantReportMode` (1) and `MetricGrantWouldHide` (the hidden count) in the CloudWatch namespace `COA/MetricService`, both by `Surface` and with no dimensions, which is what the alarm watches. While report mode is on, two alarms fire: on any request it serves (`MetricGrantReportMode`) and on any metric it would have hidden (`MetricGrantWouldHide`).

### VKG per-namespace task roles

Each namespace's VKG task runs under its **own** IAM role, `<prefix>-<env>-vkg-task-<namespace>`, created by the reload Lambda at runtime (not by CloudFormation) and scoped so a task can read only its own `ontologies/<namespace>/latest/*` prefix. The shared task-definition role carries no ontology access.

**Prerequisite — the reload Lambda must be allowed to create these roles.** On the first reload or provision of each namespace, the Lambda calls `iam:CreateRole`, `iam:TagRole` and `iam:PutRolePolicy`. Its `iam:CreateRole` grant requires exactly the `<prefix>-<env>-vkg-task-boundary` permissions boundary (an `iam:PermissionsBoundary` condition), and its `iam:TagRole` grant, a statement of its own because a tag request carries no boundary key, allows only the `component` and `namespace` tags. In accounts whose SCPs restrict runtime IAM role creation, allow `iam:CreateRole`/`iam:TagRole`/`iam:PutRolePolicy` on `arn:aws:iam::<account>:role/<prefix>-<env>-vkg-task-*`; otherwise every reload fails and VKG tasks never start. These roles are removed on namespace deletion, not by `make destroy-dev` (see [Tearing Down](#tearing-down)).

**Upgrade behaviour.** Before this change every namespace's VKG task shared one role. On upgrade, each existing namespace is moved onto its own role the next time the reload Lambda touches it — the next ontology reload, image deploy, or the deploy-time sweep. That re-registers the task definition with the new role and restarts the namespace's VKG task **once**, even when the image has not changed (logged as `task_role_migrated`). No action is required; expect a single rolling restart per namespace as the fleet migrates.

### VKG Task Sizing

Each namespace's Virtual Knowledge Graph runs as a Fargate task hosting Ontop.
The task's CPU, memory, and JVM heap are configurable on `VkgStack`, and the
**same values are propagated to the per-namespace reload Lambda** so a task
created at deploy time and one re-created by a later reload are provisioned
identically (a mismatch here is what caused permanently-`UNHEALTHY` VKGs — a
reloaded task ran under-provisioned and the OWL2QL translation pass never
finished).

| `VkgStack` prop | Default | Controls |
|-----------------|---------|----------|
| `cpu` | `1024` (1 vCPU) | Fargate task CPU units. |
| `memoryLimitMiB` | `2048` (2 GB) | Fargate task memory. |
| `ontopJavaArgs` | `-Xmx1536m -Xms512m` | JVM args passed to the Ontop launcher via `ONTOP_JAVA_ARGS`. A blank value counts as unset. The stack appends `-Dserver.address=127.0.0.1` after this value, so Ontop listens only on loopback inside the task, and a `-Dserver.address` in the override is superseded. Other Spring property sources (for example `-Dspring.application.json`) can still change the address. |

A change to these props reaches a running namespace only when the reload Lambda registers a new task
definition for it: when the namespace is first provisioned, or when the namespace's VKG image URI
changes.

- A CI deploy from `ci/mainline.yml` tags the VKG image `vkg-<short commit SHA>`, so each deploy of a
  new commit changes the URI and its deploy-time sweep re-registers every namespace.
- A deploy that builds the VKG image itself, such as `make deploy-dev` (`scripts/deploy.sh`), names
  the image by a hash of the `packages/vkg` content. A sizing change alone leaves that URI unchanged
  and starts no rollout, so existing namespaces keep their old settings until the `packages/vkg`
  content changes.
- A deploy that passes the same `vkg_image_uri` again, such as a reused tag like `vkg-latest`, leaves
  the existing task definition and its old settings in place. Its rollout restarts the service on
  that task definition unless every running task already has the image's digest.
- An ontology reload with an unchanged image likewise restarts the existing task definition.

**Auto-scaling.** Each namespace's VKG service scales between 1 and 3 tasks to hold average CPU
near 70% (scale-out cooldown 60 s, scale-in 300 s). The reload Lambda configures this when it
provisions a namespace, and adds it on a later reload or sweep where it is missing. The Lambda
leaves an existing scalable target as it is, so it keeps a minimum or maximum that an operator
changed. The one exception is a service at zero tasks: a reload registers its scaling again (see
[Considerations](#a4-considerations)). If the target exists but its CPU policy is missing, the next
reload or sweep creates the policy again. A namespace whose `latest/` has no ontology or mapping
file is held at zero tasks with a minimum of zero, and the deploy that gives it files scales it
back to one.

The first registration in an account creates the
`AWSServiceRoleForApplicationAutoScaling_ECSService` service-linked role, which stays in the
account after a teardown. If scaling cannot be configured, the service stays at one task and the
`<prefix>-<env>-vkg-autoscaling-failed` alarm fires.

**When to override the defaults:** increase CPU/memory (and heap in step) when a
namespace's VKG reports `DEGRADED` health, when large-ontology reformulation
times out, or for ontologies with many classes/properties where OWL2QL rewriting
is expensive. As a rule of thumb for sizing by ontology complexity (measured by
the class + property count of the induced ontology, which is what drives OWL2QL
rewriting cost):

| Ontology size | Classes + properties | Suggested `cpu` / `memoryLimitMiB` |
|---------------|----------------------|------------------------------------|
| Small         | up to ~200           | `1024` / `2048` (the default)      |
| Medium        | ~200–1000            | `2048` / `4096`                    |
| Large         | ~1000–5000           | `4096` / `8192`                    |
| Very large    | more than ~5000      | `8192` / `16384` (and profile)     |

The `1024` / `2048` default (heap `-Xmx1536m`) is sized for small-to-medium
ontologies (up to ~1000 classes + properties). Treat these as starting points —
if a namespace still reports `DEGRADED` after a reload, step up to the next row.
When `ontopJavaArgs` is left unset the heap is derived automatically from
`memoryLimitMiB` (max heap ~= 75%, initial ~= 25%), so bumping memory alone
scales the heap in step.

**Heap sizing guidance:** set the Ontop max heap (`-Xmx`) to roughly **60–75% of
the task memory**, leaving headroom for the JVM's own overhead and the OS. For
example, a `memoryLimitMiB: 4096` task pairs with `ontopJavaArgs:
"-Xmx3072m -Xms1024m"`. The heap **must** be passed via `ONTOP_JAVA_ARGS` — the
Ontop launcher does not read `JAVA_OPTS`, so a heap set there is silently ignored
and the container falls back to its small built-in default.

Configure these where you instantiate `VkgStack` in `bin/app.ts` (or your
equivalent CDK app entry point):

```typescript
new VkgStack(app, `${stackPrefix}-vkg`, {
  // ...existing props...
  cpu: 2048,
  memoryLimitMiB: 4096,
  ontopJavaArgs: "-Xmx3072m -Xms1024m",
});
```

After changing these, redeploy the VKG stack. Existing namespaces pick up the
new values only when their task definition is re-registered, as described above.

### Internal Environment Variables

These are wired by the infrastructure stacks or carry in-code defaults. They are
not part of the normal deployment interface — most deployments never touch them —
but the ones marked as a *default* below can be overridden on the relevant Lambda
when tuning a large or pathological source.

| Variable | Set By | Purpose |
|----------|--------|---------|
| `METRIC_PUBLISH_BUDGET_S` | `publication.py` default | Seconds (default `3`, accepted range 0.1–10) a metric write (create, update, delete, bulk delete or import) spends, once the metric is saved, sending its `coa.metric.published` events and then updating the search index, so a slow search index cannot turn a saved metric into a gateway timeout. The time is cut to the Lambda's remaining time less 3 seconds when that is shorter. The events go first, up to ten per call; the index update is batched embedding requests (up to 96 metrics each), one bulk write, then one search and one bulk delete for the documents it replaces, the new document written before the old one is deleted. Each call is tried once, and no step starts once the time is spent; an event call can take up to 3 seconds once started, and the first use of an index in a container (checking or creating it) allows each of its calls the whole budget. What is missed is logged, never failing the write: a metric whose index update failed (`opensearch_embed_failed`) is found by search once it is next saved, and an OSI import lists it with a *search indexing delayed* warning; events not sent are logged as `eventbridge_emit_failed`. Removing a deleted or replaced metric's embedding is best-effort (`opensearch_delete_failed`, `opensearch_retire_failed`): a document written moments before can be missed, because the search index is not read-your-writes, and it then stays in the index. Not set by the stack; a malformed or out-of-range value logs `publish_budget_ignored` once and falls back to the default. |
| `RETRIEVAL_GUARDRAIL_ID`, `RETRIEVAL_GUARDRAIL_VERSION` | `ontology-stack.ts`, from the `/<prefix>/bedrock/retrieval-guardrail-id` and `/<prefix>/bedrock/retrieval-guardrail-version` parameters | The retrieval guardrail that the Ontology designer's assistant screens with (see [Guardrail Observability](#guardrail-observability)). The stack reads them when it deploys, as the document KG build's task does, so a guardrail replaced under a new id reaches the assistant once the ontology stack deploys again. Absent with `deny_bedrock=true`, which has no guardrail. |
| `OOPS_ENDPOINT` | `ontology-stack.ts`, from the `oops_endpoint` context | REST endpoint of the OoPS! pitfall scanner used by Tier-3 ontology validation. **Unset by default**, which turns the scan off (no outbound request). When set, the serialised ontology is sent to it — see *Configuration Options*. |
| `OOPS_TIMEOUT_SECONDS` | Not set by the stack (`tier3.py` default). To change it, add it to the ontology-engine container's environment in `ontology-stack.ts` and redeploy | Timeout for one OoPS! call, in seconds (default `120`). Each network operation (connecting, sending, each socket read) gets this timeout, and once the headers have arrived the response is abandoned at the first read that ends after the call has run this long, counted from when the request was sent. There is no overall limit before the headers arrive: a server that sends them slowly, each read just inside the timeout, can hold the call much longer. Point `OOPS_ENDPOINT` only at a service you trust. A slow response is reported as `OOPS_UNAVAILABLE`, a response over 2 MiB as `OOPS_RESPONSE_TOO_LARGE`, and a compressed response (the request asks for `identity`) as `OOPS_ERROR`. A value that is not a number from `1` to `300` is logged and falls back to `120`. Only used when `OOPS_ENDPOINT` is set. |
| `REASONER_TIMEOUT_SECONDS` | Not set by the stack (`tier1.py` default). To change it, add it to the ontology-engine container's environment in `ontology-stack.ts` and redeploy | Seconds the HermiT reasoner may run in one Tier-1 consistency check before it is stopped and reported as `REASONER_ERROR` (default `300`). Applies to proposal validation, the standalone `POST /validate` route and an ontology upload with `validate_tier1`. A value that is not a whole number from `1` to `3600` is logged and falls back to `300`. See *Validation concurrency*. |
| `MAX_CONCURRENT_PROPOSAL_VALIDATIONS` | Not set by the stack (`proposals.py` default). To change it, add it to the ontology-engine container's environment in `ontology-stack.ts` and redeploy | Proposal validations one ontology-engine task runs at once (default `4`); a request over the limit gets HTTP 429. Read when the task starts. A value that is not a whole number from `1` to `16` is logged and falls back to `4`. See *Validation concurrency*. |
| `MAX_CONCURRENT_VALIDATION_JOBS` | Not set by the stack (`validate.py` default). To change it, add it to the ontology-engine container's environment in `ontology-stack.ts` and redeploy | The same limit for the engine's standalone `POST /validate` route (default `4`), counted separately. Read when the task starts. A value that is not a whole number from `1` to `16` is logged and falls back to `4`. |
| `SCL_CM_SESSION_SCOPE` | MCP server `config.py` default | How MCP tool calls map onto Context Manager runtime sessions. `mcp_session` (default): one per (caller, MCP session). `caller`: one per (caller, namespace), shared across that caller's MCP sessions, for clients that open a new MCP session per tool call. Not set by `mcp-stack.ts`; to change it, add it to the MCP runtime's environment there. |
| `MCP_METRIC_WRITE_TOOLS_ENABLED` | `mcp-stack.ts`, only with the `mcp_metric_write_tools` context (Terraform: the `mcp` root's variable of that name) | `"true"` registers the MCP metric tools that write or delete. Absent by default. See [MCP metric write tools](#mcp-metric-write-tools). |
| `SCL_MCP_MODE` | `mcp-stack.ts` | Switches the container entrypoint between Context Manager (default) and MCP Server. When set to `"true"`, the container starts in MCP mode. |
| `SCL_MCP_HOST` | `mcp-stack.ts` | Address the MCP server listens on. The code default is `127.0.0.1`, so a local run can't be reached from another host or from outside its Docker container. The stack sets `"0.0.0.0"`, because AgentCore's ingress and authorizer sit in front of the container. With `SCL_AUTH_ENABLED=false` the server refuses to start unless this is exactly `127.0.0.1`, `localhost` or `::1`. To run the MCP server from the shared image in Docker locally with authentication on, set `SCL_MCP_MODE=true` and `SCL_MCP_HOST=0.0.0.0` inside the container and publish the port on loopback only (`-p 127.0.0.1:8000:8000`): without `SCL_MCP_MODE=true` the image starts Context Manager on 8080 instead (`packages/context-manager/Dockerfile`). |
| `SERVE_TIER1_LOOKUP_TTL_S` | `metric_resolver.py` default | Seconds (default `300`, accepted range 1–3600) a query-serving instance uses a namespace's cached metrics before reading them again, so a created, updated or deleted metric reaches queries within this time of the instance's last read of that namespace. Besides the hourly full refresh, each instance reads a namespace on its own at most once per interval, including after a failed read (so a metric created during a failed read can take up to two intervals to appear); concurrent questions share one read, and a question waits at most 2 seconds for a namespace read. That limit doesn't cover the first full load on a newly started instance, which a question waits for in full. Each namespace read is scoped to that namespace's metric graph. Not set by the stack; a malformed or out-of-range value logs `tier1_setting_ignored` and falls back to the default. |
| `SERVE_TIER1_MAX_CONCURRENT_READS` | `metric_resolver.py` default | Namespace metric reads a query-serving instance runs at once (default `2`, a whole number from 1 to 16); further reads wait for a slot, within the same 2-second limit per question, so while slow reads hold every slot a question on another stale namespace waits the full 2 seconds. Not set by the stack; a malformed or out-of-range value logs `tier1_setting_ignored` and falls back to the default. |
| `SERVE_GRAPH_VALUE_TIMEOUT_S` | `20` | Seconds one Tier 1 value read from a graph source may take. The graph store is given the same limit, so it stops a read serve has given up on. A request whose deadline leaves less than this reads no values, so keep it under the request budget: on the REST path (API Gateway ends a call at 29 s) leave it at the default; raise it (for example to `60`) only where requests get more time, as under the direct Lambda transport, for a class too large to read in 20 s |
| `SERVE_GRAPH_VALUE_LIMIT` | `50000` | The most distinct values one read takes (below `SERVE_GRAPH_VALUE_ROW_LIMIT`). A read with more recognises none of its values, logs `governed_tier1_value_read_capped`, and a question that names one declines with "values for <parameter> exceed SERVE_GRAPH_VALUE_LIMIT"; raise it when a class has more members |
| `SERVE_GRAPH_VALUE_ROW_LIMIT` | `100000` | The most rows one value read takes, one per label of a value (never below 10,000, the cap on a model-written query). The answer must also fit `SERVE_GRAPH_RESPONSE_MAX_BYTES` |
| `SERVE_GRAPH_RESPONSE_MAX_BYTES` | `67108864` | The largest answer one graph-source query may return, in bytes; a larger one fails the read (a value read then backs off and retries). 64 MiB holds the default row limit at up to about 600 bytes a row |
| `SERVE_GRAPH_VALUE_MAX_CONCURRENT` | `2` | Value reads in flight at once; the others wait their turn (a read's time starts when it does). One full read holds tens of MiB and several times that parsed |
| `BULK_REVIEW_PAGE_BUDGET` | `worker.py` default | Per-invocation table budget for the bulk-review worker (default `1000`); when a source has more tables, the worker processes one page, re-enqueues a continuation, and resumes across chained invocations rather than silently capping. |
| `BULK_REVIEW_WALL_CLOCK_BUDGET_S` | `worker.py` default | Per-invocation wall-clock budget in seconds (default `240`), a second guard under the 5-minute Lambda timeout that stops the worker after the current search page and continues in a fresh invocation when neared. |
| `REVIEW_QUEUE_URL` | `sources-stack.ts` | SQS review-queue URL the bulk-review worker re-enqueues page continuations to, wiring its own self-continuation. |
| `DATAZONE_CLEANUP_BUDGET_S` | `sources_handler.py` default; `sources-stack.ts` on the delete worker | **Upper clamp** (not an absolute deadline) on DataZone asset cleanup during source delete, in seconds (default `240`; the `sources-delete-worker` sets `840`). The effective deadline is `min(this value, remaining Lambda time − 2s safety margin)`, so it can shorten the window but never extend past the real timeout. On expiry the source row is kept and the delete is retried (worker redrive, or a repeat `DELETE` on a `DELETE_FAILED` source) instead of being dropped with assets left behind. A malformed value falls back to `240`. |
| `SOURCE_DELETE_QUEUE_URL` | `sources-stack.ts` | SQS queue the `sources-api` hands database-source deletes to. When set, `DELETE` of a database source returns `202` + `DELETING` and `sources-delete-worker` (15-min timeout) finishes the teardown; when unset, the delete runs inline and returns `200`. |
| `COA_MAX_SEGMENTS` | `evaluate_metrics.py` default | Most segments one `EvaluateMetrics` call may carry on the metric API (default `8`; at least `1`). Above it the call is refused before anything runs. A value that is not a whole number keeps the default and logs `max_segments_unreadable`. |
| `PROBE_MAX_ROWS` | `dialects.py` default | Maximum rows the column-cardinality probe reads per column (default `100000`), on every engine including the Glue/Athena sampler. Complements `PROBE_TIMEOUT_MS`: that bounds how long a probe runs, this bounds how much it reads. Past the cap, counts describe a prefix of the table in scan order, so a rare value beyond it is missed. Must be a positive integer; a malformed value falls back to the default. |
| `PROBE_TIMEOUT_MS` | `dialects.py` default | Session-level `statement_timeout` (milliseconds, default `30000`) applied on Postgres/Redshift connections before the column-cardinality probe used for enum detection. Bounds the `COUNT(*) / COUNT(DISTINCT …)` probe and the sampling query that follows it, so one wide or high-cardinality column cannot consume the whole 15-minute `sources-db-connector` budget. Must be a positive integer; a malformed or non-positive value logs a warning and falls back to the default rather than removing the bound. Set it **lower** to fail faster on pathological columns, **higher** only if legitimately large tables are being skipped — too high defeats the protection, and a timed-out column is simply treated as "not an enum" (logged as `distinct_probe_timeout`). |
| `RESOURCE_PREFIX` | `sources-stack.ts`, `namespace-stack.ts` | The deployment's full `{prefix}-{env}-` resource prefix, e.g. `coa-dev-`. **Mandatory, with no default.** Three customer-visible values are derived from it: each namespace's `sts:ExternalId`, the reserved `{prefix}-{env}-datasource-access-` role-name prefix a cross-account role must sit inside, and the per-source Athena data-catalog name a query resolves. A Lambda missing it now **raises**, so a source create returns `500` and `GET /namespaces/{namespaceId}` (which returns `datasourceExternalId` for the connect form) fails rather than answering with a value derived from an invented `coa-dev-` prefix. That default was the worse outcome: the source registered normally and the mismatch surfaced at the first query, after the customer had already written the wrong ExternalId into their trust policy. CDK sets it on every Lambda that needs it, so an unset value means a misdeployed component rather than a tuning choice. |
| `DATABRICKS_CONFIG_SSM_PREFIX` | `sources-stack.ts` | Parameter-path prefix the sources API writes one SSM parameter per `DATABRICKS_SQL_WAREHOUSE` source under, named after that source's derived Athena catalog name, e.g. `/coa/dev/connectors/databricks/sources`. The connector reads the same path per request for the catalog it was invoked under. Carries the environment segment, because a dev registration writing under a path a prod connector reads would point a prod catalog at a dev source. |
| `DATABRICKS_CONNECTOR_ARN_SSM_PARAM` | `sources-stack.ts` | The parameter **name** the sources API resolves the managed connector's function ARN from, e.g. `/coa/dev/connectors/databricks/deployment/function-arn`. A name rather than a value, because the connector is deployed from its own CDK app and its function ARN does not exist when this stack synthesizes. The API reads it per source create and fails the create with a `400` when it is absent, which is what makes a half-applied release loud at submit rather than latent until the first query. |

**Migration note for `DATAZONE_CLEANUP_BUDGET_S`.** Before the GH-137 fix this was
an absolute wall-clock deadline that bounded only the delete loop, and its `240`
default was 8× the `sources-api` Lambda's real 30-second timeout — so the
graceful early-exit could never fire and deleting a several-hundred-table source
always timed out. It is now derived from the Lambda's actual remaining time and
bounds the DataZone search/pagination phase as well. **No action is required:**
the new behaviour is self-correcting and strictly safer, and it stays correct if
the Lambda timeout is ever changed. If you previously raised this value to work
around delete timeouts, that override is now redundant and can be removed — it
cannot extend the deadline past the real remaining time.


### API Request Limits and Rate Limiting

Context Ontology Accelerator throttles inbound API traffic at three layers. All limits are **soft** —
they ship with conservative defaults and can be tuned per deployment. Defaults
are defined in `infra/lib/constants.ts`.

| Layer | Default | Applies to |
|-------|---------|------------|
| WAF per-IP rate limit | **2000 requests / 5 min per source IP** (block) | Every request, at the edge (CloudFront) and API (before auth) |
| API Gateway stage-wide throttle | **50 rps / 100 burst** | All API methods |
| API Gateway per-operation throttle | **5 rps / 10 burst** | Expensive operations only (listed below) |

**Expensive operations** (the routes that receive the tighter 5 rps / 10 burst
throttle, because each request launches a long-running job, a heavy graph
write, a whole-file import, the Ossie export, an assistant turn of model calls,
a query on the graph or the source databases, or warehouse SQL within the
request):

- `POST /namespaces/{namespaceId}/induce` — ontology induction
- `POST /namespaces/{namespaceId}/sources/{sourceId}/rescan` — source rescan
- `POST /namespaces/{namespaceId}/sources/{sourceId}/stop` — document ingestion stop
- `POST /namespaces/{namespaceId}/import-osi` — metric OSI import
- `POST /namespaces/{namespaceId}/import-metrics` — one expensive tier for every file import and dry run
- `GET /namespaces/{namespaceId}/export-metrics` — one expensive tier for every namespace export
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints`
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/validate`
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints`
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/accept`
- `POST /namespaces/{namespaceId}/ontology/versions/{version}/deploy`: ontology version deploy or rollback
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/studio/messages`: Ontology designer assistant message, a turn of up to 25 model tool calls
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check`: Ontology designer competency question check, an assistant turn like a message
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions`: Ontology designer competency question suggestions, an assistant turn like a message
- `POST /namespaces/{namespaceId}/proposals/{proposalId}/studio/queries`: Ontology designer query, SPARQL on the draft and the documents' instances or Cypher on the lexical graph, up to 20 s of graph work
- `POST /namespaces/{namespaceId}/sparql`: SPARQL over the VKG (the Ontology designer's query console), which runs SQL on the source databases
- `POST /namespaces/{namespaceId}/evaluate-metrics` — metric evaluation (runs SQL on the source's engine)

Each per-operation limit is one budget for the deployment, shared by every
caller of that operation.

**Overriding the limits.** The values are construct props with defaults in
`infra/lib/constants.ts`, not environment variables.

- The **API Gateway throttles** are `ApiStackProps` fields — pass them where
  `ApiStack` is instantiated in `infra/bin/app.ts`:
    - `throttleRateLimit` / `throttleBurstLimit` — stage-wide throttle
    - `expensiveThrottleRateLimit` / `expensiveThrottleBurstLimit` — per-operation throttle
- The **WAF per-IP limit** (`WafWebAclProps.rateLimit`) is not currently plumbed
  through to `bin/app.ts`. The `WafWebAcl` construct is created inside `ApiStack`
  and `EdgeWafStack`, so to change it either edit the
  `DEFAULT_WAF_RATE_LIMIT_PER_5MIN` default in `constants.ts` or add a
  pass-through prop on those two stacks. Setting `rateLimit: 0` on the construct
  disables the rate rule (used when bringing your own WebACL — see below).

To bring an entirely pre-built WebACL instead of the auto-created one, set the
`api_web_acl_id` (REGIONAL, API stage) or `cloudfront_web_acl_id` (CloudFront
edge) CDK context value; the `WafWebAcl` construct — and its rate rule — is then
skipped entirely for that surface.

**When to tune for production.** The defaults suit a modest authenticated-user
population. Raise the stage-wide and per-operation throttles if legitimate
concurrent usage triggers 429s; raise the WAF limit if a shared-egress client
(corporate NAT, VPN) legitimately exceeds 2000 req/5min from one IP.

**Monitoring.** Throttling is visible in CloudWatch:

- API Gateway `4XXError` metric — includes HTTP **429 Too Many Requests**
  returned when a caller exceeds a throttle (the burst bucket is empty).
- WAF `BlockedRequests` metric, rule `{prefix}-{env}-{api|cloudfront}-waf-rate-limit-per-ip`
  — counts IPs blocked by the rate-based rule (the API stage WebACL uses the
  `api` prefix, the CloudFront edge WebACL uses `cloudfront`).

A client receiving **HTTP 429** should back off and retry with jitter; the limit
is per-second steady-state with a short burst allowance, so a brief pause clears
it.

**Validation concurrency.** Separately from the throttles above, each
ontology-engine task runs at most 4 proposal validations
(`POST /namespaces/{namespaceId}/proposals/{proposalId}/validate`) at once by
default (`MAX_CONCURRENT_PROPOSAL_VALIDATIONS`, 1 to 16). The engine's
standalone `POST /validate` route has its own limit, 4 by default
(`MAX_CONCURRENT_VALIDATION_JOBS`, 1 to 16). That route is not in the API
model, so API Gateway does not route it, and only callers that reach the
ontology engine directly can use it. The two limits are counted separately, so
one task can run up to 8 validation jobs at once with the defaults. Size the
task for the sum of the two limits.

A request that arrives while all slots are busy is not started: it gets **HTTP
429** with a `Retry-After: 30` header and creates no job. Each slot is freed
when its job finishes, whether it completes or fails. The HermiT reasoner is
stopped after `REASONER_TIMEOUT_SECONDS` (default 300) and reported as a
`REASONER_ERROR` finding. Two steps have no overall time limit, so a job stuck
in either keeps its slot until the task restarts: SHACL validation against
caller-supplied shapes (`shacl_shapes_turtle`, which may contain SHACL-SPARQL
constraints), and an OoPS! call to an endpoint that sends its response headers
slowly (see `OOPS_TIMEOUT_SECONDS`). Each refused request logs
`proposal_validation_rejected` or `validation_job_rejected` with
`oldest_job_age_s`, the time the oldest running job has held its slot. A value
far above a normal validation's duration means the slots are held by jobs that
are not finishing, and the task should be replaced. The limits and the
reasoner timeout are environment variables of the ontology-engine container
that the stack does not set; see *Internal Environment Variables*.

An ontology upload with `validate_tier1` set runs the same HermiT reasoner, so
it is also stopped after `REASONER_TIMEOUT_SECONDS`. An upload whose reasoning
takes longer is refused with a `REASONER_ERROR` finding instead of finishing
slowly. Uploads run outside the two slot limits above: concurrent uploads add
HermiT JVMs beyond the ones the limits allow, so size the task for that.

## Environments and production hardening

The deployment's `env` (set via `--context env=...`; `dev` by default) does more than
name resources — several safeguards switch on automatically for a **production**
deployment (`env=prod`). You do not toggle these individually; selecting the prod
environment enables them together.

| Area | Non-production (`dev`, etc.) | Production (`env=prod`) |
|------|------------------------------|--------------------------|
| Custom domain / TLS | Optional; falls back to a permissive CORS origin if no UI domain is set | **Required** — a UI custom domain must be configured or synth fails (CORS is locked to that origin) |
| Guardrail & authorization | Enforced | **Always enforced** — cannot be disabled or run in a fail-open mode |
| Data stores (S3, DynamoDB) | Removed on stack deletion for easy teardown | **Retained** on stack deletion to prevent accidental data loss |
| Graph database (Neptune) | Removed on stack deletion | **Deletion protection enabled** — a stack deletion is blocked until protection is manually disabled |
| Web-app authentication | Development sign-in conveniences enabled | Standard secure remote-password flow only |
| API request logging | Full request/response tracing | Reduced (no payload tracing) |

The OpenSearch Serverless (search) collection is **VPC-only in every
environment**, `dev` included: its network policy admits only the deployment's
own VPC endpoint, so a request from outside the VPC is refused, even with valid
credentials (HTTP 401 with `x-aoss-response-hint: X01:network-policy-deny`). To query it directly, connect from inside the VPC (for example
through an SSM port-forward to a host in it), and add your IAM role to a data
access policy of the collection: COA's policies name only its own service roles,
so any other role gets HTTP 403 even from inside the VPC. With an existing VPC
(`SCL_VPC_ID`), the collection admits that VPC's `aoss-data` endpoint, which you
pass as `SCL_AOSS_VPC_ENDPOINT_ID` (see
[Deploying into an existing VPC](#deploying-into-an-existing-vpc)).

!!! note "Custom domain is a hard requirement in production"
    A production deployment with no UI custom domain fails at synth
    (`Production deployments require a UI custom domain for CORS`). Provision the
    domain and certificates before deploying — the required variables and their
    certificate regions are described under "Configuration Options" above.

!!! warning "Data retention on production stacks"
    In production, S3 and DynamoDB data stores are retained on stack deletion, and
    Neptune has deletion protection enabled — a stack deletion is blocked until that
    protection is manually removed. Removing production data is therefore a deliberate,
    separate action. Plan teardown of a production environment accordingly.

## Post-Deployment

### 1. Create Your First User

By default (`idpType: COGNITO`, no `oidcSettings` configured), the deployment
creates a Cognito User Pool with an `Admin` group whose members are granted the
`platform-admin` role automatically. It also creates an initial admin user; to
receive its temporary password, set `initialAdminEmail` before the first deploy
(see [Authentication Setup](authentication-setup.md#whats-already-set-up)).

To add your own user, create it and add it to the `Admin` group. A new user
holds no roles, so it cannot use the Permissions page or the API to grant
itself one; membership of `Admin` is what makes it a platform admin:

```bash
aws cognito-idp admin-create-user \
  --user-pool-id <POOL_ID> \
  --username user@example.com \
  --user-attributes Name=email,Value=user@example.com Name=email_verified,Value=true

aws cognito-idp admin-add-user-to-group \
  --user-pool-id <POOL_ID> \
  --username user@example.com \
  --group-name Admin
```

The User Pool ID is in the `<prefix>-<env>-auth` stack outputs or SSM at `/<prefix>/userpool-id`.
See [Authentication Setup](authentication-setup.md) for additional users and role-mapped groups.

!!! note "Using your own identity provider instead"
    Context Ontology Accelerator can use an external OIDC-compliant IdP (Okta, Azure AD,
    Auth0, Keycloak, etc.) instead of Cognito — set `idpType: "OIDC"` with
    `oidcSettings` in the SSM config at `/<prefix>/config` **before** running
    `make deploy-dev` (this must be configured pre-deploy; switching IdP types
    afterward requires a redeploy of the `<prefix>-<env>-auth` stack). See the
    [Authentication Setup Guide](authentication-setup.md) for the full config
    reference and a step-by-step Okta walkthrough. In OIDC mode, the
    `<prefix>-<env>-auth` stack does **not** create a Cognito User Pool at all — the
    commands above won't apply. Instead, create/manage users directly in your
    IdP; access is controlled entirely by [grants](role-permission-management.md)
    against the user's email or IdP group.

### 2. Access the Web App

The web app URL is in the `<prefix>-<env>-web` stack's CloudFormation output (`WebAppUrl`). Sign in with the Cognito user you created (or your external IdP's credentials, if using OIDC mode).

### 3. Grant Platform Admin

Members of the Cognito `Admin` group already hold `platform-admin` (see step 1). A platform admin can
grant `platform-admin`, or a narrower role, to other users and groups through the API or the web app's
Permissions page; see [Role & Permission Management](role-permission-management.md). In OIDC mode, no
group is pre-wired: map your IdP's admin group to `platform-admin` with a `claimsMappings` entry
before deploying (see [Authentication Setup](authentication-setup.md#step-5-deploy-context-ontology-accelerator)).

## Guardrail Observability

Every Bedrock call routed through a guardrail — the kg-build content screener,
the enrichment and ontology-shape inference tasks, and the serve NL→SPARQL and
retrieval paths — emits a CloudWatch metric and a structured log line on **both**
the allow and the block outcome, and so do the Ontology designer assistant's
screens. This lets operators watch the block rate and
the latency the guardrail adds without any content or PII leaving the request.

### CloudWatch Metrics

All three metrics live in the **`COA/Guardrails`** namespace:

| Metric | Unit | Dimensions | Meaning |
|--------|------|------------|---------|
| `GuardrailInvocations` | Count | `Component`, `Decision` | One per guarded call. `Decision` is the outcome, such as `ALLOW` or `BLOCK`; an Ontology designer screen that could not call the guardrail counts `ERROR`. |
| `GuardrailBlocked` | Count | `Component` | Emitted (value `1`) only when the guardrail intervened with a block. |
| `GuardrailLatency` | Milliseconds | `Component` | Wall-clock time the guarded Bedrock call took. |

`Component` is one of `kg-build`, `enrichment`, `ontology-shapes`,
`nl-to-sparql`, `serve-retrieval`, `designer-message` or `designer-tools`.

`designer-message` and `designer-tools` are the two screens of the Ontology
designer's assistant, both with the retrieval guardrail: `designer-message`
screens what a steward sends, the message with the labels and IRIs of the
selected terms (in a check, the competency question's id, text and expected
answer), before the model reads it, and `designer-tools` screens the rest of
what other people wrote that the assistant reads: the lines of the newest
change sets that go with each message, what its lookups return (the draft's
terms, the checks and query results), the lines and warnings of a change set it
proposes, and the reason a tool refused a request. A text is screened in
windows of 10,000 characters that overlap by 1,000, and each window is one
decision. A text of more than 10 windows (over 91,000 characters) is withheld
without a call and counts nothing. A blocked message ends the turn unanswered,
and a blocked result is withheld from the assistant. When the guardrail cannot
be called, the text goes to the assistant unscreened: the ontology engine logs
a warning that names the component and the error code, never the text, and
counts the window in `GuardrailInvocations` with `Decision` `ERROR`.

The `enrichment` guardrail screens only source-derived content: table and
column names, types, comments, existing metadata and external evidence. COA's
own headings and instructions are sent outside the guardrail's content,
prompt-attack, denied-topic and PII filters, so COA's wording cannot block a
small table.
Word-filter policies are the exception and still check the whole message,
including COA's instructions.

**Block rate is not a stored metric** — compute it in a CloudWatch math
expression so there is a single source of truth:

```
100 * (GuardrailBlocked / GuardrailInvocations)
```

(Sum `GuardrailInvocations` across its `Decision` values before dividing, but
leave out `ERROR`: no guardrail decided on those texts.)

### Viewing the metrics

List the metrics and read the last hour of a component's invocations:

```bash
# What's being published
aws cloudwatch list-metrics --namespace COA/Guardrails

# ALLOW+BLOCK invocations for the NL→SPARQL path, 5-min buckets
aws cloudwatch get-metric-statistics \
  --namespace COA/Guardrails --metric-name GuardrailInvocations \
  --dimensions Name=Component,Value=nl-to-sparql \
  --start-time "$(date -u -d '1 hour ago' +%FT%TZ)" \
  --end-time "$(date -u +%FT%TZ)" \
  --period 300 --statistics Sum
```

### Dashboard block-rate widget

A metric-math widget that graphs the per-component block-rate percentage:

```json
{
  "type": "metric",
  "properties": {
    "title": "Guardrail block rate (%)",
    "region": "us-west-2",
    "metrics": [
      [ "COA/Guardrails", "GuardrailBlocked", "Component", "nl-to-sparql", { "id": "b", "visible": false } ],
      [ "COA/Guardrails", "GuardrailInvocations", "Component", "nl-to-sparql", { "id": "i", "visible": false } ],
      [ { "expression": "100 * b / i", "label": "nl-to-sparql", "id": "rate" } ]
    ],
    "stat": "Sum",
    "period": 300
  }
}
```

### Recommended alarm

Guardrails are a security control, so a sustained spike in the block rate is
worth paging on — it signals either an attack (prompt injection, PII probing) or
a misconfigured upstream. Alarm on the block-rate math expression:

```bash
aws cloudwatch put-metric-alarm \
  --alarm-name coa-guardrail-block-rate-high \
  --alarm-description "Guardrail block rate exceeded 20% for 15 minutes" \
  --comparison-operator GreaterThanThreshold --threshold 20 \
  --evaluation-periods 3 --datapoints-to-alarm 3 \
  --metrics '[
    {"Id":"rate","Expression":"100 * b / i","Label":"block-rate","ReturnData":true},
    {"Id":"b","MetricStat":{"Metric":{"Namespace":"COA/Guardrails","MetricName":"GuardrailBlocked"},"Period":300,"Stat":"Sum"},"ReturnData":false},
    {"Id":"i","MetricStat":{"Metric":{"Namespace":"COA/Guardrails","MetricName":"GuardrailInvocations"},"Period":300,"Stat":"Sum"},"ReturnData":false}
  ]'
```

A high `GuardrailLatency` p90/p99 (e.g. above a few hundred ms) is also worth an
alarm — it surfaces guardrail evaluation slowing down the request path.

The stacks set up no alarm on `Decision` `ERROR`. A count there means that the
Ontology designer's assistant read text its content filter could not screen,
for example because the task role may not call the guardrail
(`AccessDeniedException`), or because the guardrail was replaced under a new id
and the ontology stack has not been deployed since (`ResourceNotFoundException`);
the warning in the ontology engine's log names the error code. To be told,
alarm on each designer component:

```bash
for component in designer-message designer-tools; do
  aws cloudwatch put-metric-alarm \
    --alarm-name "coa-guardrail-errors-$component" \
    --alarm-description "The Ontology designer's $component screen let text through unscreened" \
    --namespace COA/Guardrails --metric-name GuardrailInvocations \
    --dimensions Name=Component,Value="$component" Name=Decision,Value=ERROR \
    --statistic Sum --period 300 --evaluation-periods 1 \
    --comparison-operator GreaterThanOrEqualToThreshold --threshold 1 \
    --treat-missing-data notBreaching
done
```

### Structured decision logs

Alongside the metrics, each decision writes one JSON log line
(`event: "guardrail_decision"`) to the component's CloudWatch Logs group:

| Field | Example | Meaning |
|-------|---------|---------|
| `component` | `nl-to-sparql` | Which decision site emitted the line. |
| `decision` | `ALLOW` / `BLOCK` | The guardrail outcome. |
| `filter_type` | `CONTENT` / `TOPIC` / `GROUNDING` / `PII` / `NONE` | Which policy family fired (most-severe first, in that order; `NONE` on an allow). Reported by Converse and ApplyGuardrail (screener) calls; streamed (ConverseStream) calls always report `NONE`. |
| `latency_ms` | `142.3` | Wall-clock of the guarded call. |

The log **never** carries the matched content or the PII value — only the
policy *category* — so these lines are safe to retain and query. Find recent
blocks across a log group with CloudWatch Logs Insights:

```
fields @timestamp, component, filter_type, latency_ms
| filter event = "guardrail_decision" and decision = "BLOCK"
| sort @timestamp desc
```

> **Note on the region.** Metrics are published in the deployed region (the ECS
> tasks resolve it from `BEDROCK_REGION`/`LLM_REGION`, not `AWS_REGION`). If a
> dashboard is empty, confirm you are looking at the region the stack deployed
> to, not `us-east-1`.

## Document Visibility Metrics

Serve returns document text only from the committed run of each document
source. These metrics in the **`COA/Serve`** namespace show when that costs
answers or speed:

| Metric | Unit | Meaning | Log event |
|--------|------|---------|-----------|
| `SourceInventoryUnavailable` | Count | A request's document readers returned nothing because the namespace's list of document sources could not be read, or held items that contradict each other. | `source_inventory_unavailable`, and `run_visibility_unavailable` with the namespace ID and the reason |
| `ChunkFilterFallback` | Count | A chunk search ran as an exact k-NN query because the index refused a filtered one (an index on the NMSLIB engine). Its cost grows with the number of matching chunks. Serve tries the filtered query on that index again every 15 minutes. | `knn_filter_refused_exact_search`, once per index and process, and again each time the retry is refused |
| `ChunkFilterFallbackLatency` | Milliseconds | How long each exact k-NN query took, including one that failed or whose caller stopped waiting. | — |
| `StatementSourceFilterFailed` | Count | A GraphRAG strategy could not narrow its final statement query to the committed runs, so other runs' copies of a file could take its source slots. Their text is still removed before the answer, which can then hold fewer documents. | `statement_source_filter_failed` |

A sustained `SourceInventoryUnavailable` count means answers are leaving out
documents; the reason in the log names the DynamoDB error or the items. The
serve stack alarms on either count metric (`<prefix>-<env>-serve-source-inventory-unavailable`
and `<prefix>-<env>-serve-statement-source-filter-failed`, 1 or more in 5 minutes).

## Document Ingestion Stop Alarms

The sources stack alarms on stopping a document ingestion
([Stopping an Ingestion](sources.md#stopping-an-ingestion)). Each alarm is
named `<prefix>-<env>-sources-<name>`. The metrics are in **`COA/Sources`** unless the
table says otherwise. To stop a run again (**Retry stop** in the console), send
`StopSourceIngestion` with the source's current `currentRunId` and
`ingestionGeneration` and a new token. A stop that is still running is not
started twice.

| Alarm `<name>` | Fires when | What to do |
|----------------|------------|------------|
| `run-cleanup-failed`, `stop-failed` | 1 or more in 5 minutes. A source went to `STOP_FAILED`: the stopped run's data could not be removed. Answers keep using the committed run. | Read `errorMessage` on the source and the cleanup execution's history, then stop the run again, or delete the source. |
| `run-cleanup-start-failed` | 1 or more in 5 minutes. A stop was accepted, but its cleanup workflow did not start. The source stays `STOPPING`. | Stop the run again. |
| `stop-finalize-failed` | 1 or more in 5 minutes. A stop was recorded, but the ingestion workflow could not be stopped or the source could not be moved to `STOPPING`. Logged as `sfn_stop_failed` or `ddb_stop_finalize_failed` with the source ID. | Stop the run again. |
| `run-cleanup-timed-out-or-aborted` | 1 or more in 5 minutes (the cleanup state machine's `ExecutionsTimedOut` and `ExecutionsAborted`). | If the source is still `STOPPING`, stop the run again. |
| `run-cleanup-reaper-dlq` | A message is in `<prefix>-<env>-sources-doc-run-cleanup-reaper-dlq` (SQS). | See [A document source stays in `STOPPING`](#a-document-source-stays-in-stopping). |
| `stop-to-quiescent-seconds` | The hourly p95 from an accepted stop to verified cleanup is over 30 minutes. A stop during preprocessing is no slower than any other: Step Functions stops the preprocessing task when it stops the execution, and the task has its 30-second ECS stop timeout to exit, well inside the cleanup's quiescence wait (`docRunCleanupQuiescenceSeconds`, 5 minutes by default). The staging step retries, for up to 31 minutes, only when a staging write lands after its delete. | Look for sources that stay `STOPPING`, and stop them again. |
| `fenced-write-rejected` | More than 5 in an hour, summed over the `Writer` dimension (`StopApi`, `RunCleanup`, and `kg_build` through a filter on the KG build log group). A few are expected during a stop. | Search the logs for `fenced_write_rejected`, `stop_finalize_superseded` and `run_cleanup_finalize_superseded`. A steady count means writers keep acting on runs that were replaced. |

## Query Routing Metrics

Serve emits routing metrics as Embedded Metric Format lines on stdout, the same way as its guardrail
metrics, so CloudWatch extracts them with no extra permission. They are in the **`COA/Serve`**
namespace, and every dimension is low-cardinality: no namespace, question text or error message is
ever a dimension.

| Metric | Unit | Dimensions | Meaning |
|--------|------|------------|---------|
| `RoutedRequests` | Count | `PlanType`, `Outcome`, `Scope` | One per routed request, and one per compound part or task step. Also published with no dimensions. |
| `RouteLatency` | Milliseconds | `PlanType`, `Scope` | Time spent choosing the plan (searches and the classifier). Recorded also when the plan raises, and when a request or part ends before it has a plan (0 if routing had not started). Also published with no dimensions. |
| `RoutedRequestLatency` | Milliseconds | `PlanType`, `Scope` | Routing plus running the plan. Recorded also when the plan raises, and when a request or part ends before it has a plan. Also published with no dimensions. |
| `ClassifierLatency` | Milliseconds | `Scope` | One intent-classifier call, for the request or for a compound part or task step the parent's classification did not already settle. |
| `ClassifierFailures` | Count | `Scope` | A classifier call that raised or returned an unusable reply; that request, part or step runs the tier cascade. |
| `FastPathRequests` | Count | `Scope` | A request or part planned on one governed metric without the classifier. |
| `PinnedRequests` | Count | none | A request that pinned a tier or deep reasoning, so the router was bypassed. |
| `DeepReasoningEscalations` | Count | `Scope` | A single-tier plan whose answer was empty and that deep reasoning answered instead. |
| `ExecutionErrorFallbacks` | Count | `Scope` | A plan whose tier raised, answered by the fallback tiers. |
| `PlanSize` | Count | `PlanType` | Parts in a compound plan, or steps in a task plan. |

`PlanType` is the plan the router chose (`single_tier`, `agentic`, `compound`, `task`, `hybrid`, `clarify`,
`no_source`, or `none` after a router error, or for a request or part that ended before a plan was chosen: cancelled, rejected by the preflight (`client-error`) or failed in the namespace lookup (`exception`)). `Outcome` is how the plan ended, for example the tier that
answered, `hybrid`, `confident-empty`, `empty-answer-fallback`, `execution-error-fallback`, `router-error`,
`clarify`, `no_source`, or, when the plan did not finish, `client-error` (a client outcome such as
an access denial, invalid input or no result: a serve error below 500), `exception` (any other error)
or `cancelled` (a part cut off at the deadline, or a client that disconnected); any other value is
reported as `other`. The error class is written to the `routing_select` log record as `error_kind`,
never to the metric.
`Scope` is `request` for a caller's request and `part` for a compound part or task step.

## Connector Parameter Integrity — CloudTrail Prerequisite

Each `DATABRICKS_SQL_WAREHOUSE` source's connection facts — its warehouse, its
Unity Catalog catalog and schema, its credential secret ARN and the role that
reads it — are held in an SSM parameter that the connector reads at query time,
under `/<prefix>/<env>/connectors/databricks/sources/`. **Repointing one of those
parameters points a source at another source's credential with its Athena catalog
name unchanged.**

That is why this deployment ships a detection for writes under that path, and why
the detection has a prerequisite you must confirm yourself.

### Why no other signal can see a repoint

A repointed parameter **resolves successfully**: the connector reads it, assumes
the role named in it, opens a session to the warehouse named in it, and returns
rows. Nothing errors, so no failure metric moves —
`ConnectorConfigResolutionFailures` is silent by construction. The primary control
is the narrow write scope on the sources-API role, which is the only platform
principal that writes there; `UnexpectedConnectorParameterWrite` is the secondary
control, and it is the **only** detection.

### The prerequisite: a CloudTrail trail logging management events

`ssm:PutParameter` is a **management event**. EventBridge only delivers it as
`AWS API Call via CloudTrail` in an account and region where a trail is logging
management events. **This deployment creates no trail** — a trail is account-wide
and needs its own bucket, encryption and retention decisions, so it belongs to the
account's own baseline rather than to a service stack.

So **check whether the account already has one** rather than assuming it does not.
Most enterprise accounts do: organization trails are common and typically log
management events in every region, which is exactly what this needs. For those readers the commands below are
verification rather than work. Where no qualifying trail exists the EventBridge
rules match nothing: the alarm stays silent not because nothing happened but
because **nothing is being observed**, and the write scope is then the only
control.

```bash
# Is there a trail at all, and is it on?
aws cloudtrail describe-trails \
  --query 'trailList[].{Name:Name,Home:HomeRegion,Multi:IsMultiRegionTrail,Org:IsOrganizationTrail}'

aws cloudtrail get-trail-status --name <trail-name-or-arn> \
  --query 'IsLogging'

# Does it log MANAGEMENT events? Data-events-only trails do not help here.
aws cloudtrail get-event-selectors --trail-name <trail-name-or-arn>
```

Look for `IsLogging: true` and `IncludeManagementEvents: true` (in
`EventSelectors`, or `AdvancedEventSelectors` with no `readOnly`/`eventCategory`
exclusion that would drop `Write` management events) on a trail covering this
deployment's region.

The alarm carries this caveat in its own description, so someone paging on it can
tell **quiet** from **blind** without reading this page.

### What the deployment creates

Names carry both the prefix and the environment, as every platform resource does — on a
default `dev` deployment `<prefix>-<env>-` reads `coa-dev-`.

| Resource | Name | Purpose |
|---|---|---|
| EventBridge rule | `<prefix>-<env>-databricks-parameter-writes` | `PutParameter` / `DeleteParameter` under the per-source path |
| EventBridge rule | `<prefix>-<env>-databricks-parameter-batch-deletes` | `DeleteParameters` (plural), a distinct event name carrying a list |
| Log group | `/aws/events/<prefix>-<env>-databricks-parameter-writes` | The audit record, retained **one year** |
| Metric filter → metric | `UnexpectedConnectorParameterWrite` in `COA/Sources` | Fires for a writer outside the allowlist |
| Alarm | `<prefix>-<env>-databricks-unexpected-parameter-write` | Threshold 1, missing data treated as not breaching |

**Every write under the path is logged, legitimate ones included** — the allowlist
is applied at the metric filter, not at the rule. That is deliberate: the log group
is then the complete audit record, which is what makes the comparison below
possible. (It also closes a gap: an event-pattern allowlist cannot exclude a
principal whose `sessionContext` is *absent* — an IAM user or a root call — which
is the most suspicious caller of the set. CloudWatch Logs filter syntax can express
`NOT EXISTS`, so the allowlist lives there.)

### When the alarm fires

A legitimate write and a repoint are identical apart from two fields. Before
dismissing it:

1. Read the parameter named in the log event.
2. Compare its `credentialSecretArn` and `namespaceId` against the source record
   (`GET /namespaces/{namespaceId}/sources/{sourceId}`).
3. If either differs from what the source was registered with, treat it as a
   credential repoint: the source is answering questions using another source's
   credential. Delete the source rather than trying to correct the parameter — its
   connection facts cannot be edited in place.

CloudWatch Logs Insights over the audit group, to see who wrote what:

```
fields @timestamp, detail.userIdentity.sessionContext.sessionIssuer.userName as writer,
       detail.eventName as event, detail.requestParameters.name as parameter
| sort @timestamp desc
```

## OpenSearch Serverless (OCU) capacity configuration

The vector store is a NEXTGEN OpenSearch Serverless collection group whose
indexing/search capacity floor and ceiling are set from two CDK context values,
`aoss_min_ocu` and `aoss_max_ocu` (both in OCUs). `make deploy-dev` passes
them from `SCL_AOSS_MIN_OCU` and `SCL_AOSS_MAX_OCU`; unset or empty leaves the
default. The storage stack
(`infra/lib/stacks/foundation/storage-stack.ts`) **validates these at synth
time** rather than passing an arbitrary `-c` value straight through to
CloudFormation — an out-of-range value would otherwise only be rejected later
by CloudFormation with an opaque error after a slow stack update.

| Context value  | Default | Validation rule |
| -------------- | ------- | --------------- |
| `aoss_min_ocu` | `2`     | Must be an integer that is `0`, `2`, `4`, `8`, `16`, or a multiple of `16`, up to `1696`. |
| `aoss_max_ocu` | `96`    | Must be an integer that is `2`, `4`, `8`, `16`, or a multiple of `16`, up to `1696`. |
| (relationship) | —       | `aoss_min_ocu` must not exceed `aoss_max_ocu`. |

If a value fails validation, `cdk synth`/`deploy` **fails immediately** with one
of these errors (the offending value is echoed back):

```
aoss_min_ocu=<v> is invalid. NEXTGEN min OCU must be 0, 2, 4, 8, 16, or a multiple of 16, up to 1696.
aoss_max_ocu=<v> is invalid. NEXTGEN max OCU must be 2, 4, 8, 16, or a multiple of 16, up to 1696.
aoss_min_ocu (<min>) cannot exceed aoss_max_ocu (<max>).
```

`aoss_min_ocu=0` is a **valid** value (NEXTGEN scale-to-zero) but has a
correctness consequence, so it is permitted with a loud synth-time **warning**
rather than an error:

```
AOSS min OCU is 0: indexing capacity can scale to zero, so under load the
NEXTGEN circuit breaker sheds bulk writes with HTTP 429. Ingest re-submits and
now fails LOUD on unrecoverable partial writes (see #173), but 0 makes throttling
far more likely. Use a non-zero floor (e.g. 2) for ingest-heavy environments.
```

The `#173` reference is the silent partial-index failure this guard exists to
prevent: at a zero OCU floor the circuit breaker sheds bulk-write load with
429s, which is exactly the throttling that could drop embedding documents. The
runtime ingest path now fails loud (`PartialIndexError`) rather than silently on
an unrecoverable partial write, but a zero floor makes throttling fire far more
often, so keep a non-zero floor for ingest-heavy environments.

Standby replicas are fixed at `ENABLED` and must not be changed — AWS rejects
`standbyReplicas: DISABLED` for NEXTGEN, which manages replicas internally.

Example — opt a dev collection into scale-to-zero:

```bash
SCL_AOSS_MIN_OCU=0 make deploy-dev
```

On a direct `cdk deploy`, pass `--context aoss_min_ocu=0` along with the rest of
your deployment's context. The value is not stored: a later deploy without it
puts the floor back to `2`. `make deploy-serve` updates only the serve stack
(`--exclusively`), so it leaves the storage stack, and the limits, as they are.
It passes the same `SCL_*` settings as `make deploy-dev`, so set the ones you
used there. Changing the floor updates the collection group in place; the
collection and its data are kept.

For the operator-facing scale-to-zero cost/latency tradeoff (cold-start return
time and how it interacts with ingest), see the `aoss_min_ocu` section in
[Getting Started](getting-started.md#opensearch-serverless-capacity-and-scale-to-zero).

## Updating

To deploy updates after pulling new code:

```bash
git pull
make deploy-dev
```

CDK performs incremental updates — only changed stacks are redeployed.

An execution that was already running when you deploy keeps the definition it started with. A document ingestion started before the release that moved document preprocessing to a Fargate task still calls the preprocessing Lambda that release removes, and fails. Rescan any document source that ends in `SCAN_FAILED` during the upgrade.

### Upgrading to ontology versions

From the release that adds [ontology versions](ontologies.md#ontology-versions),
an accept publishes a version and a deploy serves it. The update migrates no
data: a namespace that already serves an ontology records it as version 1 on
its first accept (see below). Some namespaces need you to act, as the list below
says, and scripts that accept proposals through the API or an SDK have to wait
for the deployment that follows the accept (see
[API behaviour changes](#api-behaviour-changes)). Note the following when you
update a deployment from an earlier release:

- **Do not accept, delete or deploy an ontology while the update rolls out.**
  One that is running when the ontology service restarts stops part-way and
  blocks the namespace's next accept, delete or deploy, and after a delete its
  uploads too, until it times out, up to 30 minutes later. A deployment that stopped after it switched what is served
  reads failed and partial; deploy that version again.
- **A namespace's first accept captures what it serves as v1.** A namespace that
  already serves an accepted ontology has no versions after the update. Its
  first accept, or the first time one of its proposals is opened in the
  Ontology designer, records the ontology and mapping it serves as version 1,
  without redeploying anything, and the accept publishes v2 on top of it. The
  Versions tab lists v1, published by `system`, and the **Version source** on
  its page reads **Existing ontology**; it stays the active version until a
  newer one is deployed. Until that first accept, the Versions tab lists no
  version: **Active** reads "The ontology accepted before versions (recorded as
  v1 by the next accept)", and the table says "No versions yet. This namespace
  serves an ontology accepted before versions. The next accept, or opening a
  proposal in the Ontology designer, records it as v1." ListOntologyVersions
  then answers `servesUnversionedOntology` `true`.
- **A namespace from before v0.1.0 (2026-07-31) gets no Tier 2 answer until a
  version is deployed.** Its classes carry no `coa:isMapped` marker, and serve no
  longer treats every class of a namespace without markers as mapped. A deploy
  writes the markers from the version's mapping, so the namespace's first accept
  after the update, which publishes v2 on top of the v1 it captures and by default
  deploys it, marks its mapped classes again. A fresh structured induction or a new
  namespace does too (see
  [Mapped classes and Tier-2 answerability](ontologies.md#mapped-classes-and-tier-2-answerability)).
- **An ontology that does not match its mapping cannot be captured.** When the
  served ontology and its mapping are inconsistent (for example, the mapping
  names a class the ontology does not have), that first accept fails with an
  error that names the inconsistency and says to delete the ontology and
  re-induce it, and opening one of the namespace's proposals in the Ontology
  designer fails too. Do that: delete the induced ontology, then induce again
  and accept. The namespace's versions start with that accept.
- **A mapping that reads a deleted source fails every accept.** Deleting a
  database source does not remove its table mappings from the namespace's
  ontology, in this release or before it, and v1 captures them. Each version
  declares in `schema.sql` the tables of every source its mapping reads, and a
  source that is deleted, or whose delete has started, has no tables to
  declare, so every accept in such a namespace fails with an error that names
  the source: "Data source(s) ... are deleted or being deleted from this
  namespace, but the mapping still reads their tables." To find these
  namespaces before you update, list the source ids a namespace's mapping reads
  and compare them with the `sourceId`s that ListSources
  (`GET /namespaces/{namespaceId}/sources`) returns for it, ignoring a `DS#` or
  `SRC#` prefix. An id that ListSources does not return, or returns with the
  `status` `DELETING` or `DELETE_FAILED`, is a deleted source.

  ```bash
  aws s3 cp s3://<prefix>-<env>-ontology-artifacts-<account>/ontologies/<namespaceId>/latest/mappings.r2rml - \
    | grep -oE 'datasourceId>? "[^"]+"' | sort -u
  ```

  The error says what to do: open the proposal in the Ontology designer, delete
  the classes mapped from that source's tables, and accept the draft. Deleting a
  class drops all its mappings, so a class that also maps a table of a source
  you keep loses that mapping too; induce that source again and accept to map
  it back. Or delete the induced ontology, which drops all its mappings, then
  induce again from the remaining sources and accept; that also works before
  the update.
- **An accept fails while a source its mapping reads is not approved.** The
  source catalog that `schema.sql` is built from holds only sources that read
  `APPROVED`, so while a source that the namespace's mapping reads is
  re-scanned, waits for its review in `RESCAN_REVIEW` or ended its re-scan in
  `SCAN_FAILED`, an accept in the namespace fails with an error that begins
  "Mapped table(s) ... are not available in the source catalog". Automatic
  re-scans, on a schedule or on Glue catalog changes, do this too (see
  [Triggering Re-scans](sources.md#triggering-re-scans)). Wait for the re-scan
  to finish. If it ends in `RESCAN_REVIEW`, approve or reject it, either of
  which returns the source to `APPROVED`; if it ends in `SCAN_FAILED`, fix the
  cause and re-scan again. Then accept again.
  This is new: before this release, an accept that could not build
  `schema.sql` logged the failure and kept the previous one.
- **An accept fails while its mapping reads a column the approved catalog does
  not have.** Each version's `schema.sql` declares the columns its mapping
  reads, so a column that a re-scan removed (once that re-scan is approved), or
  that a steward rejected in review, while the namespace's mapping still reads
  it, fails every accept in the namespace with "Mapped column(s) ... are not in
  the approved source catalog (removed by a re-scan, or not approved).
  Re-induce the source and accept its proposal, or delete the attribute or class
  that reads them in the Ontology designer, then accept again." The message
  names up to 10 columns as `table.column`. When mapped tables are missing too,
  the accept fails with the "Mapped table(s) ..." error alone. Columns are
  compared without their SQL quotes and regardless of case. This is new: before
  this release, an accept did not compare the columns a mapping reads with the
  catalog.
- **An ontology deleted before the update is still served by the VKG.** Before
  this release, deleting an induced ontology left the files the VKG loads in
  place, so the namespace's VKG went on answering SPARQL from the deleted
  ontology, and the update does not remove them. Such a namespace has no
  induced ontology, yet GetNamespace reports a running VKG for it (see
  [VKG Health Monitoring](namespaces.md#vkg-health-monitoring)). Accepting and
  deploying a new ontology there replaces what the VKG serves. To stop serving
  without one, an operator deletes those files, `ontology.ttl`,
  `mappings.r2rml` and `schema.sql` under `ontologies/<namespaceId>/latest/` in
  the `<prefix>-<env>-ontology-artifacts-<account>` bucket; the weekly VKG
  reconcile then scales the namespace's VKG to zero.

#### API behaviour changes

Calls that worked before this release, through the API or an SDK generated from
it, now behave as follows:

- **`accepted` means published, not served.** AcceptProposal still answers 202,
  and the proposal still goes from `accepting` to `accepted`, but `accepted` now
  says that the accept published the version in `publishedVersion`. Publishing
  changes nothing that is served, so a query sent as soon as the proposal reads
  `accepted` is answered from the previous ontology, without an error. The
  accept then starts a deployment of that version, unless the request sets
  `deploy` to `false`. It runs on its own, and when it is held it does not start
  at all. A deployment replaces what is served step by step: the knowledge graph
  first, then the search embeddings, the ontology list and the files the VKG
  loads, and it asks the VKG to reload last. Wait for it to read `DEPLOYED`, as
  below, before you read the new version.
- **Wait for the deployment, not only for the accept.** Once the proposal reads
  `accepted`:
  1. Keep polling GetProposal until it also has `autoDeployId` or
     `autoDeployHeld`: the accept records one of them once its deployment has
     started or been refused. With `deploy` set to `false` it records neither,
     and nothing is served until you deploy the version. Bound this wait, to a
     few minutes for example, since an accept that stopped, or could not record
     the outcome, after it published also records neither. If neither appears
     in time, read ListOntologyVersions
     (`GET /namespaces/{namespaceId}/ontology/versions`). When its
     `latestDeployment` is absent or for a version older than the proposal's
     `publishedVersion`, deploy the `publishedVersion` with
     DeployOntologyVersion and poll GetOntologyDeployment with the
     `deploymentId` it answers with, as in step 3. Otherwise poll it with the
     `deploymentId` of `latestDeployment`. A proposal accepted before the
     update never gets either field, nor a `publishedVersion`: the previous
     release served it when it was accepted, so there is nothing to wait for.
  2. If `autoDeployHeld` is set, no deployment started. Its `reason` says why
     (table below). Deploy the version with DeployOntologyVersion
     (`POST /namespaces/{namespaceId}/ontology/versions/{version}/deploy`) once
     the cause is resolved.
  3. Otherwise poll GetOntologyDeployment
     (`GET /namespaces/{namespaceId}/ontology/deployments/{deploymentId}`) with
     the proposal's `autoDeployId`, or poll GetProposal, whose
     `autoDeployStatus` gives that deployment's status, until it reads
     `DEPLOYED`. On `DEPLOY_FAILED`, GetOntologyDeployment's `error` says why,
     and `partial` true means the deployment changed part of what is served:
     deploy the version again.
  4. `DEPLOYED` means the knowledge graph, the search embeddings and
     ListOntologies have the version. Database queries use this version within
     a few minutes: the VKG serves the previous mappings until it has loaded the
     version's, and in that time RunSparqlQuery answers 503 with a message that
     names both versions.

  | `autoDeployHeld.reason` | Cause |
  |---|---|
  | `BREAKING_METRICS` | The version removes classes that governed metrics link to. `metrics` lists them, each with `metricId`, `name` and `missingClassIri`. |
  | `DEPLOY_IN_PROGRESS` | Another deployment, or a delete of one of the namespace's ontologies, was running. |
  | `DEPLOY_FAILED_TO_START` | Any other refusal, for example the ontology was being deleted or the knowledge graph could not be read. `error` gives the reason. |

- **Removing a class that a governed metric links to needs an
  acknowledgement.** Nothing of such a version is served until a caller deploys
  it with DeployOntologyVersion and names the `metricId` of every affected
  metric in the request's `acknowledgedBreakingMetrics`. GetOntologyVersion
  lists those metrics in `breakingMetrics`, and a deploy that leaves one out
  answers 409 with them in `detail.breakingMetrics`.
- **Existing operations answer new 409s.** A `ConflictError` comes as
  `{"detail": "<message>"}`, and a refusal for a proposal open in the Ontology
  designer as a `StudioConflictError`, `{"detail": {"code", "message", ...}}`.

  | Operation | Refused when | Error |
  |---|---|---|
  | DeleteOntology | A deployment or another delete is running in the namespace. A repeat of a delete that still runs answers 202. | `ConflictError`, for example "Deployment <deploymentId> is in progress in this namespace; retry once it finishes." |
  | DeleteOntology | A version publish is running that snapshots this ontology, or that would land while the delete stops serving it. | `ConflictError` "A version publish is in progress; retry after it finishes." |
  | DeleteOntology | An upload of this ontology is running or may still start. | `ConflictError` "An upload of this ontology is in progress; retry the delete once it finishes." |
  | IngestOntologyFromS3 | An ontology delete is running in the namespace, a delete of this ontology did not finish, or another upload of it is running or may still start (an upload that stopped is reported failed after 6 hours; delete the ontology, then upload it again). Nothing is started. | `ConflictError` "An ontology delete is in progress in this namespace; retry shortly.", "A delete of this ontology did not finish; delete it again, then upload.", "A delete of this ontology did not finish; it runs again now. Upload the ontology once it has finished." (when the delete left the ontology unlisted, the upload runs it again), "A delete of this ontology did not finish and cannot run again now (...); retry the upload.", "Another upload of this ontology is in progress; retry once it finishes." or "Another upload of this ontology is starting; retry shortly." |
  | AcceptProposal | The target ontology is being deleted. | `ConflictError` "Ontology '<ontologyId>' is being deleted; retry after the delete finishes." |
  | AcceptProposal | The target is a foundational, uploaded or user-created ontology, or the governed metrics graph. | `ConflictError` that ends "accept into the namespace's induced ontology instead." |
  | AcceptProposal | The target is not the ontology whose versions the namespace publishes. | `ConflictError` "Namespace '<namespaceId>' publishes versions of ontology '<ontologyId>'; accept into that ontology id instead of '<ontologyId>'." |
  | AcceptProposal | The proposal is open in the Ontology designer, and a newer version was published after its draft was built. | `StudioConflictError` with `detail.code` `RebaseRequired`, `baseVersion` and `headVersion` |
  | AcceptProposal | The proposal is open in the Ontology designer, and `expectedRevision` is not the draft's revision. | `StudioConflictError` with `detail.code` `DraftConflict` and `revision` |
  | AcceptProposal | The proposal is open in the Ontology designer, and another accept, a reject or a cancel changed its status while this request ran, so this accept did not run. With `status` `accepting`, GetProposal shows the other accept's result once it ends. | `StudioConflictError` with `detail.code` `ProposalNotEditable` and `status` |
  | UpdateProposal, GetProposalUploadUrls | The proposal is open in the Ontology designer. | `StudioConflictError` with `detail.code` `StudioDraftOpen` |
  | RepairProposalDatatypes without `dryRun` | The proposal is open in the Ontology designer, and `expectedRevision` is not the draft's revision, or the proposal is in a status such as `accepting` or `cancelled`. | `StudioConflictError` with `detail.code` `DraftConflict` and `revision`, or `ProposalNotEditable` and `status` |
  | UpdateProposal, GetProposalUploadUrls, RepairProposalDatatypes without `dryRun` | The proposal is not `pending`, `updated` or `accept_failed`, for example `accepting` or `cancelled`, or it has no status. Before this release only an `accepted` or `rejected` proposal was refused. A repair of a proposal open in the Ontology designer in such a status, other than `accepted` or `rejected`, is refused as in the row above instead. | `ConflictError`, for example "Cannot update an accepting proposal", "Cannot repair a cancelled proposal" or "Cannot update a proposal without a status" |

  An accept, or a RepairProposalDatatypes without `dryRun`, of a proposal open
  in the Ontology designer without `expectedRevision` answers 422
  `ExpectedRevisionRequired`. When a newer version is published while such an
  accept runs, the accept fails instead: the proposal reads `accept_failed`,
  with `acceptProgress.code` `RebaseRequired`.

#### Reverting this release

Deploying the previous release's code over this one deletes no data: the
versions stay in the `<prefix>-<env>-ontology-engine` table and their snapshots
in the `<prefix>-<env>-ontology-artifacts-<account>` bucket, and the graphs and
files each namespace serves stay as they are until its next accept or delete.
As for the update, do not accept, delete or deploy an ontology while the revert
rolls out: the previous code cannot deploy again a version whose deployment the
rollout stopped part-way. Two things need you to act:

- **After a revert to a release without the fix below, VKG services that this
  release scaled to zero stay at zero.** This release
  sets a namespace's VKG service to zero tasks, with an auto scaling minimum of
  zero, while the namespace's `latest/` lacks the ontology file or the mapping
  file the VKG loads: a documents-only namespace (the VKG sweep, which runs
  weekly and after a deploy that may have changed the VKG image, scales those
  down after the update), a namespace whose induced ontology was deleted, and
  one whose deployed version has no table mappings. The reload Lambda of a
  release without the fix sets one task, and a minimum of one, only when it
  creates a service; for a service that exists it starts a new deployment at
  the service's current count. So when an accept under the previous code gives
  such a namespace files to load, its VKG stays at zero, GetNamespace reports
  `vkgHealth` `UNAVAILABLE`, and Tier 2 gets no VKG answer there. Auto scaling
  does not bring it back either: its CPU target cannot scale out from zero
  tasks. A revert to a release that includes the fix, one whose
  `infra/lambda/vkg-reload/index.py` logs `scaled_up_from_zero`, brings these
  services back at the next sweep: its reload Lambda sets one task, and a
  minimum of one, whenever a sweep or the reload after an accept finds a
  service at zero, whatever its `latest/` holds. So a namespace without both
  files, such as a documents-only one, gets a task too, which starts degraded
  and answers no query, and that release's sweep scales it up again if you
  scale it down. If that release's `infra/lib/stacks/services/vkg-stack.ts`
  does not grant the reload function `cloudwatch:PutMetricAlarm`, its CPU
  policy call fails, since a target tracking policy requires the caller to
  manage the policy's CloudWatch alarms. Then for each service that release
  brings back, its reload Lambda also logs `autoscaling_failed` and
  `"min_capacity_restored": false` and emits `ReloadFailed`, and
  `<prefix>-<env>-vkg-reload-failed` fires. The service is back all the same,
  with MinCapacity 1, as
  `aws application-autoscaling describe-scalable-targets --service-namespace ecs`
  shows. So the steps below are only needed when you revert to an older
  release. After the revert, and after each accept in a namespace whose service
  is at zero, list the services at zero and the files in their namespace's
  `latest/`. Each service is named `<prefix>-<env>-vkg-<namespaceId>`.

  ```bash
  cluster=<prefix>-<env>-vkg-cluster
  for svc in $(aws ecs list-services --cluster "$cluster" --query 'serviceArns[]' --output text); do
    aws ecs describe-services --cluster "$cluster" --services "$svc" \
      --query 'services[?desiredCount==`0`].serviceName' --output text
  done
  aws s3 ls s3://<prefix>-<env>-ontology-artifacts-<account>/ontologies/<namespaceId>/latest/
  ```

  Scale a service to one task when its `latest/` holds an ontology file (`.ttl`
  or `.owl`) and a mapping file (`.r2rml` or `.obda`). Restore the minimum of
  one first, as the previous release sets it when it creates a service, then
  the task count:

  ```bash
  aws application-autoscaling register-scalable-target --service-namespace ecs \
    --scalable-dimension ecs:service:DesiredCount \
    --resource-id service/<prefix>-<env>-vkg-cluster/<prefix>-<env>-vkg-<namespaceId> \
    --min-capacity 1 --max-capacity 3
  aws ecs update-service --cluster <prefix>-<env>-vkg-cluster \
    --service <prefix>-<env>-vkg-<namespaceId> --desired-count 1
  ```

  Without both files its task starts degraded and answers no query, so leave a
  documents-only namespace at zero.
- **The first accept after the revert rebuilds the mapping from every accepted
  proposal.** The previous code merges the proposal into the served graph, then
  writes `latest/mappings.r2rml` from the R2RML stored on every proposal of the
  ontology that reads `accepted`. Under this release a proposal reads
  `accepted` once its version is published, deployed or not, and a proposal
  accepted from the Ontology designer keeps its own R2RML: the draft's edits are
  in the version, not on the proposal. So in a namespace with a version that
  was published and never deployed, or rolled back from, or with an accept from
  the designer, that first accept can write a mapping that does not match what
  Neptune serves. It maps the terms of versions that are not served, and the
  IRIs that a designer rename, merge or delete removed, and none of the IRIs a
  rename introduced. Find these namespaces before the revert, since the
  previous code has no ListOntologyVersions: the newest `PUBLISHED` version is
  not the `activeVersion`, or GetProposal returns `studio` for one of the
  accepted proposals. After the revert, delete the induced ontology of each and
  induce again instead of accepting into it: the delete also deletes the
  ontology's proposals, so the next accept writes a mapping from the new
  proposals only. The previous code has no designer, so designer edits do not
  survive the revert either way. Where the only cause is a newer version that
  was not deployed, deploying the newest version before the revert also avoids
  the mismatch, if you want that version served.

**Upgrading again after a revert.** A namespace with a published version from
before the revert captures no new v1 when you update to this release again: its
next accept builds on the newest of those versions that was not retired, as if
there had been no revert, or on none if its induced ontology was deleted before
the revert. None of them holds what accepts under the previous code changed, so
the deployment of the version that accept publishes (the accept starts one by
default) drops those changes, and it serves again an ontology that the previous
code deleted, if the version builds on that ontology's versions. Accepting again
a proposal that the previous code accepted publishes nothing: the proposal reads
`accepted`, and AcceptProposal answers `accepted` for it without publishing. So
after the update, delete the induced ontology of each namespace that accepted or
deleted an ontology under the previous code, then induce again and accept. This
release's delete retires the namespace's versions (see [Ontology
versions](ontologies.md#ontology-versions)), so that accept starts a new version
history without a parent. Where the previous code deleted the induced ontology
and nothing was accepted there since, there is no ontology to delete: deploy one
of the namespace's versions from **Ontology › Induction › Versions** first,
which serves that ontology again until you delete it.

### Upgrading to a release with ingestion runs

The release that adds ingestion runs ([Ingestion Runs](sources.md#ingestion-runs))
cannot finish a document ingestion that an earlier release started. Upgrade to
it with nothing in flight:

- No document source reads `REGISTERED`, `SCANNING`,
  `SCANNING_ENTITY_EXTRACTION`, `SCANNING_KG_BUILD` or `DELETING`.
- `<prefix>-<env>-sources-doc-ingestion-queue` is empty, and no source create,
  re-scan or delete runs until the deploy finishes.
- No ingestion execution that started before the upgrade is redriven.

One exception: a `REGISTERED` source whose only pending message is in
`<prefix>-<env>-sources-doc-ingestion-dlq` may stay. You do not need to redrive
that queue. The release consumes it itself: it sends each message back to the
ingestion queue once, after 60 seconds, and the trigger adopts it as the
source's first run. If the message is dead-lettered again, the source is set to
`SCAN_FAILED` and you can re-scan it. Do not redrive the queue by hand, because
a manual redrive races the automatic one.

An upgrade with an ingestion in flight can leave a source in `DELETING`, or in
`REGISTERED` with no message in either queue. Re-scan and delete both refuse
those states. To recover, set the source item's `status` in the sources table to
`SCAN_FAILED` (then re-scan it) or to `DELETE_FAILED` (then delete it again).

### Rolling back to an earlier release

An earlier release that has no graph sources or governed metrics cannot read some of the data this release writes. Check these before you redeploy one:

- **v0.3.11 and its graph-source switch.** v0.3.11 knows graph sources but deploys them only with `-c graph_sources=on` (or `SCL_GRAPH_SOURCES=on`), off by default. Roll back to it with that setting when any namespace has a graph source; without it, questions are no longer answered from those sources.
- **Graph sources (`RDF_SPARQL`).** An earlier release does not know this source type. In a namespace that has a graph source, `ListSources` fails, and so does `GetSource` on the graph source. Delete the namespace's graph sources before you roll back, or expect those calls to fail until you upgrade again.
- **Vision PDF extraction.** An earlier release ignores a source's `pdfTextExtraction`, so a rescan of a `vision_llm` source there reads its PDFs from their text layer (or OCR) without saying so. Rescan those sources after you upgrade again.
- **Graph sources read as SQL sources.** An earlier release treats every database source as a SQL source, so in a namespace whose only database source is a graph source it still runs its SQL tiers, which have no tables to query.
- **Governed metrics.** Segments, entities and composed metrics are stored only in their governed form, which an earlier release does not read, so its API does not list or serve them. A SQL-statement metric is also stored in the earlier form, so it keeps being served. Writing governed objects cannot be undone: nothing converts them back into the earlier form.
- **Ossie, COA-native and metric-record files.** An earlier release has no `ImportMetrics` with `documentFormat: "ossie"`, `ImportMetrics` with `documentFormat: "coa-native"` or `ImportMetrics` with `documentFormat: "metric-records"` route, so it imports none of these files. A release that imports Ossie files but not fragment metrics refuses the whole of a file exported with `fragmentMetrics=true` (`400`, `undeclared_field`), because the metrics' COA entry `fragmentMetric` is a field it does not declare. The default export leaves each fragment metric out as a `fragment_metric` loss, and such a release imports that file.
- **Ingestion runs and stopped ingestions.** Roll the sources and serve stacks back together, with no document ingestion or stop in flight. An earlier release has no `STOPPING`, `SCAN_STOPPED` or `STOP_FAILED` status, so in a namespace with such a source `ListSources` fails, and so does `GetSource` on that source. Before you roll back, wait for `STOPPING` to end, then re-scan each `SCAN_STOPPED` source until it completes and delete each `STOP_FAILED` one (or stop it again first). Its knowledge graph build reads every file under `{namespaceId}/staging/{sourceId}/`, including each run's staging that this release keeps, so its next re-scan builds every kept copy again. Its serve has no run filter, so answers can hold more than one run's copy of a file. A sources stack rolled back without serve leaves serve answering from each source's last committed run, without what the earlier release builds afterwards.
- **Graph metrics filtered by a segment.** A release that imports COA-native files but not graph metrics filtered by a segment refuses the whole of a COA-native file that holds one (`400`, `unreachable_dimension`); the same file without that metric imports. A filtered graph metric already stored answers `unknown_metric` there when evaluated, never a wrong value.
- **Queued metric imports that update metrics.** An earlier release cannot read the offset plans (schema version 5) that this release writes for an import that overwrites an existing metric. It refuses such an offset, SQS retries it, the dead-letter handler redrives it once, and the import job is then marked failed. Let in-flight metric imports finish before you roll back, or run those imports again afterwards. When you deploy, update the metric service before you start an import, for the same reason.

## Tearing Down

```bash
make destroy-dev
```

This runs `scripts/destroy.sh dev`, which orchestrates teardown of resources CFN can't cleanly delete on its own around `cdk destroy`:

1. **Deletes AgentCore Runtimes** (serve + mcp) directly via the Bedrock AgentCore API.
2. **Checks the runtimes' ENIs without waiting for them.** AWS releases them up to 8 hours after the runtimes are deleted, and they hold only the runtime security groups, the private subnets and the VPC — see [AgentCore ENIs outlive the runtimes](#agentcore-enis-outlive-the-runtimes).
3. **Deletes VKG's per-namespace ECS services** (created outside CloudFormation by the ontology-reload Lambda) and waits for them to reach `INACTIVE`, then deregisters their task definitions.
4. **Deletes the Cloud Map services** the VKG reload Lambda registered in the private DNS namespace, which CloudFormation cannot delete while they exist.
5. **Force-deletes the DataZone domain** via `delete-domain --skip-deletion-check`, which cascades through every project, asset, and asset type under it — CloudFormation's own delete can't do this (see [FAQ](#why-does-namespace-stack-fail-to-delete-with-domain-not-empty)).
6. **Starts deleting the connector stacks** (`<PREFIX>-dev-*-coa-connector`), which are separate CDK apps; step 8 waits for them. Then **deletes the federated Glue connections of registered database sources**, with their federated catalogs and Lake Formation registrations, the way deleting a source through the API does: the sources service creates them at runtime, so no stack deletes them, and each keeps an ENI in the network stack's connector security group. Glue deletes no connection its federated catalog still uses, and only a Lake Formation data lake administrator can drop those catalogs: run the teardown as one, or delete your database sources through the API first. See [A database source's Glue connection keeps the network stack](#a-database-sources-glue-connection-keeps-the-network-stack).
7. **Runs `cdk destroy` on every stack except network**, re-running it past the failures teardown is known to hit: a runtime security group AWS still holds and a runtime AgentCore is still deleting (the stack is deleted again with either kept out), and an access-log bucket that refilled after it was emptied. It empties a bucket, every version of it, only when the name is one of that stack's own access-log buckets in the approved account, and never in `prod`, which retains them.
8. **Finishes the network stack**: waits for the connector stacks, deletes any federated Glue connection created meanwhile and waits up to 30 minutes for Glue to release those connections' ENIs, deletes detached Lambda ENIs and the kept runtime security groups once AWS has released their ENIs, then the stack. If GuardDuty Runtime Monitoring added its endpoint and security group to the VPC, it deletes them first, but only with `SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1`; without it the run fails (exit 1) and prints their IDs and how to remove them. See [GuardDuty Runtime Monitoring endpoint blocks the VPC](#guardduty-runtime-monitoring-endpoint-blocks-the-vpc).

**Per-namespace VKG task roles are not removed by `make destroy-dev`.** The reload Lambda creates one global IAM role per namespace, `<prefix>-<env>-vkg-task-<namespace>`, outside CloudFormation (see [VKG per-namespace task roles](#vkg-per-namespace-task-roles)). Deleting a namespace removes that namespace's own role — its inline policy, then the role — but `destroy.sh` does not, so a role for any namespace that still existed at teardown survives `make destroy-dev`. A leftover role also blocks deletion of the `<prefix>-<env>-vkg-task-boundary` managed policy it carries as its permissions boundary. Delete the namespaces first (so the deletion pipeline removes their roles), or remove any leftovers by hand — inline policies first, then the role:

```bash
for role in $(aws iam list-roles \
  --query "Roles[?starts_with(RoleName, '<prefix>-<env>-vkg-task-')].RoleName" --output text); do
  for pol in $(aws iam list-role-policies --role-name "$role" --query PolicyNames --output text); do
    aws iam delete-role-policy --role-name "$role" --policy-name "$pol"
  done
  aws iam delete-role --role-name "$role"
done
```

One run deletes everything that runs continuously: Neptune, OpenSearch Serverless, the Fargate services, the NAT gateway and the interface endpoints. If AWS still holds the runtimes' ENIs, what remains until the next run is the VPC, its subnets and two security groups, which AWS does not charge for ([Amazon VPC pricing](https://docs.aws.amazon.com/vpc/latest/userguide/what-is-amazon-vpc.html#pricing)); with an imported VPC (`SCL_VPC_ID`), only the two security groups. The script then **exits 3** and prints what is left, when the runtimes were deleted, and the commands to delete the rest by hand. Run `make destroy-dev` again after that (AWS releases the ENIs up to 8 hours after the runtimes were deleted), or set `SCL_ENI_WAIT_MAX_SECONDS` to wait in one run. It defers only while AgentCore's own ENIs hold what is left: anything else that keeps the network stack or a runtime security group is a failure (exit 1), and the script lists it.

**The example demo graph cluster outlives its stack.** In the separate `examples/affinity-graph` app, the `<prefix>-<env>-demo-graph` cluster and instance are retained, with deletion protection on, and their identifiers are fixed, so the same prefix and env cannot create them again while they exist. To remove them, turn deletion protection off on the cluster, then delete the instance and the cluster.

To deploy again before that, use another `SCL_PREFIX`. With a VPC COA created, the same prefix cannot be deployed until the teardown has finished: its network stack is still being deleted or in `DELETE_FAILED`, which CloudFormation cannot deploy over, so `make deploy-dev` stops in preflight and says when AWS releases the ENIs.

Until a deferred teardown finishes, the VPC COA created still counts toward the VPCs-per-Region quota (default 5, see [Service Quotas](#service-quotas)). Each deploy under another prefix needs a VPC of its own, so a few deferred teardowns in a row, or one that is never run again, can make the preflight's network quota check stop the next deploy. The runtime security groups, AgentCore's ENIs (for up to 8 hours) and the `DELETE_FAILED` network stack count toward their quotas too (security groups, network interfaces and CloudFormation stacks per Region). Running the teardown again once AWS has released the ENIs, or the cleanup commands its summary prints, frees all of them. The first run already deletes the Elastic IP, the NAT gateway and the Internet gateway: a deferred teardown does not count toward the Elastic IP or Internet gateway quota.

Same environment-variable overrides as `make deploy-dev` — pass the same `SCL_PREFIX` and region you deployed with:

```bash
SCL_PREFIX=myproject AWS_DEFAULT_REGION=us-west-2 make destroy-dev
```

Additional destroy-specific variables:

| Variable | Default | Purpose |
|----------|---------|---------|
| `SCL_DESTROY_YES` | unset | Set to `1`, together with `SCL_DESTROY_ACCOUNT`, to skip the interactive confirmation prompt (e.g. in CI). A run without a terminal needs both, or it stops before deleting anything. |
| `SCL_DESTROY_ACCOUNT` | unset | The AWS account ID the teardown may delete in. Required with `SCL_DESTROY_YES=1` and without a terminal; when it is not the account of the credentials, the script stops before deleting anything. The CDK CLI's account is checked too: when its credentials are for another account, the synth fails and nothing is deleted. The common ways the two CLIs part: a `profile` in `~/.cdk.json` or `infra/cdk.json`, or `CDK_PROFILE`, which the CDK CLI then uses alone; `AWS_DEFAULT_PROFILE`, which AWS CLI v1 reads before `AWS_PROFILE`; `AMAZON_ACCESS_KEY_ID`, which only the CDK CLI reads; and the web identity variables (`AWS_WEB_IDENTITY_TOKEN_FILE`, `AWS_ROLE_ARN`), which the AWS CLI reads before the profile files except an assume-role profile (`role_arn` with `source_profile` or `credential_source`), and the CDK CLI only after the profile files. |
| `SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT` | unset | Set to `1` to let step 8 delete the endpoint and security group GuardDuty Runtime Monitoring added to the VPC COA created. See [GuardDuty Runtime Monitoring endpoint blocks the VPC](#guardduty-runtime-monitoring-endpoint-blocks-the-vpc). |
| `SCL_ENI_WAIT_MAX_SECONDS` | `0` | Step 8: how long to wait for AWS to release the runtimes' ENIs before exiting 3. The wait starts once the NAT gateway and endpoints are deleted; `32400` (9 h) finishes in one run. |
| `SCL_DESTROY_CONCURRENCY` | `4` | Stacks `cdk destroy` deletes in parallel, dependencies permitting. |
| `SCL_ECS_WAIT_MAX_SECONDS` | `300` | Max wait for VKG ECS services to reach `INACTIVE`. |
| `SCL_CLOUDMAP_WAIT_MAX_SECONDS` | `180` | Max wait for Cloud Map instances to deregister. |
| `SCL_DOMAIN_WAIT_MAX_SECONDS` | `300` | Max wait for the DataZone domain to finish deleting. |
| `SCL_CONNECTOR_DELETE_WAIT_MAX_SECONDS` | `1800` | Max wait for each connector stack to delete. |

`make destroy-dev` also stops before deleting anything on an exported variable whose name starts with `CDK` (but `CDK_DEFAULT_REGION`, `CDK_DOCKER`, `CDK_DISABLE_VERSION_CHECK` and `CDK_DISABLE_CLI_TELEMETRY`; `CDK_HOME` stops it too, as the CDK CLI takes the account from the cache under it without asking STS; an exported `CDK_DEFAULT_ACCOUNT` is not refused but unset), which the CDK CLI reads as one of its options (`make destroy-dev` reads those names with the interpreter that the `python3` on `PATH` runs, started directly, and goes on only when that interpreter reports, for this run, that it went through them all, so a shim or wrapper in front of `python3` hides none of them; this takes the `PATH` it runs with, your own environment, as trusted), and on a `region` in `infra/cdk.json` or `~/.cdk.json` other than the region it resolved. `SCL_PREFIX` (default `coa`) always goes to cdk as `resource_prefix`, ahead of any in the config files, as a set `SCL_PREFIX` is for the deploy. Without `SCL_PREFIX`, `make destroy-dev` stops before it changes any deployed resource when the `resource_prefix` the CDK CLI reads from `infra/cdk.json`, `infra/cdk.context.json` or `~/.cdk.json` (the first that has one, a null counting as the default) is not the default, since a `make deploy-dev` without `SCL_PREFIX` would name its stacks with it: check which prefix the deployment was made with. Either way, it stops before it changes any deployed resource when a synthesized stack is not named `<prefix>-<env>-*` with the same artifact id, or the network stack is missing or alone.

Exit status of `scripts/destroy.sh`: `0` everything deleted, `3` only the network resources above left for a re-run, anything else a failure to inspect. `make destroy-dev` reports any non-zero status as make's own exit `2` (its message says `Error 3`), so call the script directly to tell a deferred teardown from a failed one.

Every step is idempotent — if the script exits early or a step warns and continues, re-running it later picks up from an already-deleted/in-progress state.

!!! warning
    This deletes all resources including databases and stored data. Neptune and OpenSearch data is not recoverable after deletion.

If `make destroy-dev` reports stacks that didn't fully delete, it also checks what still fails in each of them (not earlier runs' events) for two known failure signatures and prints the exact fix where it can — see [Troubleshooting](#troubleshooting) below. For anything else, inspect the specific failure with:

```bash
aws cloudformation describe-stack-events --stack-name <PREFIX>-dev-<stack> --region <REGION>
```

#### The region's API Gateway CloudWatch role is left behind

API Gateway has one CloudWatch Logs role per account and Region, used by every REST API there. By default the API stack creates a role and sets it as that account-wide role, replacing whatever was set before, including another COA deployment's role. CloudFormation keeps both the role (`<PREFIX>-<env>-api-RestApiCloudWatchRole…`) and the setting when the stack is deleted. Don't delete that role while `aws apigateway get-account --query cloudwatchRoleArn` still names it: every REST API in the Region would stop writing execution and access logs.

If the account and Region already have a role set, deploy with `SCL_API_GATEWAY_CLOUDWATCH_ROLE=false` (CDK context `api_gateway_cloudwatch_role=false`) to keep it. The stage has logging enabled, so a Region with no role set needs the default.

### Manual destroy (advanced / non-`dev` environments)

`make destroy-dev` always targets `env=dev`. For any other environment, or if you need to run the underlying steps individually, call the script directly with the environment name:

```bash
cd <repo-root>
AWS_DEFAULT_REGION=<REGION> SCL_PREFIX=<PREFIX> ./scripts/destroy.sh <env>
```

Or fall back to a plain `cdk destroy`. It skips all the steps above, and CDK stops at the first stack that fails to delete — expect the failures documented in Troubleshooting. It also leaves the retained AgentCore Runtime security groups behind: in a VPC COA created, the network stack then fails to delete the VPC; with an imported VPC (`SCL_VPC_ID`), the command succeeds and the groups stay in that VPC. Either way, `make destroy-dev` deletes them once AWS has released their ENIs:

```bash
cd infra
AWS_DEFAULT_REGION=<REGION> npx cdk destroy --all \
  --context env=dev \
  --context resource_prefix=<PREFIX>
```

With an imported VPC, add `--context vpc_id=<VPC_ID> --context aoss_vpc_endpoint_id=<VPCE_ID>`, the values used at deploy.

## Troubleshooting

### `make deploy-dev` fails preflight with "no IAM role named 'Admin'"

**Symptom:** deploy stops immediately with `ERROR: No SMUS admin principal configured, and this account has no IAM role named 'Admin' to fall back to.`

**Cause:** the `*-namespace` stack's `DomainLoginRole` needs at least one IAM role/user ARN to trust — the specific principal(s) human admins federate into to access the SMUS console. It defaults to the account's `Admin` role, which is an Amazon-internal account convention, not something AWS or this project creates. `make deploy-dev` checks whether that role actually exists before running CDK, so accounts without it fail here instead of several stacks deep into a CloudFormation rollback.

**Fix:** set `SCL_SMUS_ADMIN_ARNS` to the ARN(s) of the role(s) your admins assume — comma-separated for more than one. For an IAM Identity Center account, this is your permission set's federated role:

```bash
SCL_SMUS_ADMIN_ARNS=arn:aws:iam::<account>:role/aws-reserved/sso.amazonaws.com/<region>/AWSReservedSSO_AdministratorAccess_<suffix> \
make deploy-dev
```

**If you hit the underlying CloudFormation failure directly** (e.g. running `cdk deploy` by hand, bypassing the preflight): `<prefix>-<env>-namespace` reaches `CREATE_FAILED` → `ROLLBACK_COMPLETE` on `DomainLoginRole` with `Invalid principal in policy`. If you retry with `SCL_SMUS_ADMIN_ARNS` now set and the stack fails again — this time on `SMUSDomain` with `Domain name already exists under this account (Service: DataZone, Status Code: 409)` — the first rollback left an orphaned DataZone domain behind (CloudFormation's stack rollback deletes the stack's other resources, but not this one). Force-delete the leftover domain, then retry:

```bash
DOMAIN_ID=$(aws datazone list-domains --query "items[?name=='<PREFIX>-<ENV>-smus-catalog'].id" --output text)
aws datazone delete-domain --identifier "$DOMAIN_ID" --skip-deletion-check
# wait for status DELETED, then delete the ROLLBACK_COMPLETE stack and redeploy
```

### A database source is stuck in `DELETING`

**Cause:** the `sources-delete-worker` message ran out of attempts (`maxReceiveCount=3`) and moved to `sources-delete-dlq`, which raises the DLQ alarm. Repeated cleanup failures cause this, and so does account-level Lambda throttling: throttled deliveries still count as attempts. While a source reads `DELETING`, a repeat `DELETE` returns `409`.

**Fix:** check the worker's logs for `source_delete_worker_failed` / `source_delete_incomplete`. If throttling caused it, raise the account's Lambda concurrency quota. Then redrive the DLQ; every deletion step is idempotent:

```bash
aws sqs start-message-move-task --source-arn <sources-delete-dlq ARN>
```

A source that reads `DELETE_FAILED` can instead be retried with another `DELETE`.

### A document source stays in `STOPPING`

**Cause:** the run cleanup for a stop ended without recording its outcome on the
source. Either its execution timed out or was aborted, or the
`sources-doc-run-cleanup` Lambda could not process the execution's status event,
which then moved to `sources-doc-run-cleanup-reaper-dlq` and raised the
`run-cleanup-reaper-dlq` alarm. Re-scan and delete return `409` while the source
reads `STOPPING`.

**Fix:** read the message to find the source. Its body is the Step Functions
status event, and `detail.input` holds `namespace_id`, `doc_source_id` and
`run_id`:

```bash
aws sqs receive-message --queue-url <sources-doc-run-cleanup-reaper-dlq URL> \
  --attribute-names All --message-attribute-names All
```

Then stop the source's run again (`StopSourceIngestion` with its current
`currentRunId` and `ingestionGeneration`, or **Retry stop** in the console). The
stop sees the closed cleanup and starts the next attempt. There is nothing to
redrive: the queue is the Lambda's asynchronous-invocation dead-letter queue,
not an SQS source, so the message can only be read and deleted. Delete it once
the source reads `SCAN_STOPPED` or `STOP_FAILED`.

### AgentCore ENIs outlive the runtimes

**Symptom:** `make destroy-dev` ends with "Teardown deferred: AWS still holds the AgentCore Runtimes' ENIs" and `Error 3` (`scripts/destroy.sh` exits 3, make itself 2). Or, with a plain `cdk destroy`, the network stack fails to delete its subnets and VPC (`has dependencies`); with an imported VPC (`SCL_VPC_ID`), it succeeds and leaves the runtime security groups in that VPC. On a deployment from before the runtime security groups were retained, the `*-mcp` or `*-serve` stack fails on its security group instead (`has a dependent object`) and CDK stops there.

**Cause:** AgentCore Runtime provisions VPC network interfaces (ENIs) itself, outside CloudFormation, and shares them across runtimes that use the same subnets and security group. Deleting a runtime doesn't release them: "the associated ENI may persist in your VPC for up to 8 hours before it is automatically removed" (AgentCore VPC documentation); about 8 hours was measured on COA dev deployments. Until then they hold the runtime's security group, the private subnets and the VPC.

**Fix:** nothing to do now. `make destroy-dev` keeps the two runtime security groups out of their stacks' delete and deletes everything else, leaving the VPC, its subnets and the two security groups, which AWS does not charge for. Re-run it after the time the summary prints (up to 8 hours after the runtimes were deleted) to delete them, or run the commands it prints:

```bash
make destroy-dev   # same SCL_PREFIX and region as the first run
```

To deploy again in the meantime, use another `SCL_PREFIX`; with a VPC COA created, `make deploy-dev` refuses the same prefix until the teardown has finished.

Do not try to detach or delete the `agentic_ai` ENIs yourself: AWS owns them and releases them on its own schedule. Detached Lambda ENIs (status `available`, description `AWS Lambda VPC ENI-<PREFIX>-dev-*`) are different; `make destroy-dev` deletes those itself.

### A database source's Glue connection keeps the network stack

**Symptom:** `make destroy-dev` exits 1 with "Could not drop federated catalog …, so its connection cannot be deleted either", "Glue is still releasing the ENIs of deleted federated connections on sg-…", or "Could not deregister …" / "Could not delete Glue connection …", and prints the commands that finish the job. Or, with a plain `cdk destroy` or an older `make destroy-dev`, `<PREFIX>-dev-network` ends `DELETE_FAILED` on `ConnectorSG…` (`has a dependent object`) and a private subnet, and the VPC stays. The ENI left in the VPC looks like an orphaned Lambda ENI, but is not: `InterfaceType` `lambda`, an `ela-attach-…` attachment owned by `amazon-aws`, and a description of 12 hex characters and the database engine, such as `d1c612eeec23-POSTGRESQL`.

**Cause:** every registered database (JDBC) source has a federated Glue connection, `<prefix><env>ds_<hash>` (lowercased, dashes dropped, e.g. `coadevds_9b2a…`), with a Lake Formation registration and a federated catalog of the same name. The sources service creates them when it scans the source, in the connector security group and a private subnet; CloudFormation has no record of them. Connections that share the subnet, group and role share one ENI. Three things hold the teardown up:

- Glue refuses to delete a connection while its federated catalog exists (`Failed to delete since there are federated resources associated with connection`), and dropping the catalog takes `DROP` on it (`Insufficient Lake Formation permission(s): Required Drop on Catalog`). Lake Formation gives that only to the catalog's creator, COA's federation provisioner role, which the operator cannot assume. A data lake administrator can grant it to themselves; anyone else cannot. COA makes only its provisioner role an administrator, and only while the sources stack exists.
- Glue deletes the ENI about 19 minutes after the connection is deleted, and nothing the account does releases it sooner: an `ela-attach` attachment cannot be detached by the account.
- When the connection's role (`<PREFIX>-dev-federated-catalog-role`, in the sources stack) is deleted before that, Glue detaches the ENI but leaves it `available`.

**Fix:** `make destroy-dev` deletes these itself: in step 6 it drops each catalog (as a data lake administrator, after granting itself `DROP` on it), deregisters the connection from Lake Formation and deletes it, and in step 8 it waits up to 30 minutes for the ENIs and deletes one Glue detached and left (never an attached one). What it cannot do is drop a catalog without Lake Formation permission. So do one of these:

- Run `make destroy-dev` as a Lake Formation data lake administrator.
- Before the teardown, delete your database sources through the API (`DELETE /namespaces/{namespaceId}/sources/{sourceId}`), which drops the catalogs with COA's own administrator role. Their ENIs then take about 19 minutes to go, which step 8 waits out.
- After a run that stopped on the catalogs, have a data lake administrator run the commands it printed, then run `make destroy-dev` again with the same `SCL_PREFIX` and region. Per catalog, as that administrator:

```bash
aws lakeformation grant-permissions --region <REGION> --permissions DROP \
  --principal DataLakePrincipalIdentifier=<your-principal-arn> \
  --resource '{"Catalog":{"Id":"<ACCOUNT>:<prefix><env>ds_<hash>"}}'
aws glue delete-catalog --region <REGION> --catalog-id <prefix><env>ds_<hash>
```

To check what holds the group:

```bash
aws ec2 describe-network-interfaces --region <REGION> \
  --filters "Name=group-id,Values=<connector-security-group-id>" \
  --query "NetworkInterfaces[].{Id:NetworkInterfaceId,Type:InterfaceType,Status:Status,Description:Description}"
aws glue get-connections --region <REGION> --query "ConnectionList[?starts_with(Name, '<prefix><env>ds_')].Name"
```

`make destroy-dev` deletes a connection only when its name, its role and the connector security group are all this deployment's, because prefixes alias once dashes are dropped (`coa`/`dev-1` and `coa`/`dev1` both give `coadev1ds_…`); it reports the others and leaves them. With an `SCL_PREFIX` that starts with a digit it does not look for them, and says so. Besides the catalog drop (`glue:DeleteCatalog`, and `lakeformation:GrantPermissions` and `lakeformation:RevokePermissions` for the administrator's grant), the run needs `sts:GetCallerIdentity`, `cloudformation:ListStackResources`, `glue:GetConnections`, `glue:DeleteConnection`, `lakeformation:ListResources`, `lakeformation:DeregisterResource`, `ec2:DescribeNetworkInterfaces` and `ec2:DeleteNetworkInterface`; any of them denied fails the run, with the commands to run as someone allowed to. It also uses `glue:GetConnection` and `glue:GetCatalogs`, but does without them: denied `glue:GetConnection`, it does not wait for a connection still being created before deleting it, and leaves alone a Lake Formation registration whose connection may be gone; denied `glue:GetCatalogs`, it does not report leftover catalogs. A catalog left after its connection is gone holds nothing up and is reported as a warning ("Federated catalogs left whose connection is gone"), with the commands to drop it: do, since a catalog binds to whichever connection is next created under its name. Catalogs are matched by name alone, though, so one may belong to another deployment whose prefix and env sanitise to the same name: check before running the commands.

### GuardDuty Runtime Monitoring endpoint blocks the VPC

**Symptom:** `make destroy-dev` fails in step 8 (`scripts/destroy.sh` exits 1) with "GuardDuty Runtime Monitoring left endpoint vpce-… and security group sg-… in vpc-…, outside CloudFormation". Everything that runs continuously is already deleted; the network stack is `DELETE_FAILED` on its subnets and VPC. A plain `cdk destroy` fails the same way: `The subnet 'subnet-…' has dependencies and cannot be deleted`.

**Cause:** with Runtime Monitoring's automated agent configuration on (for ECS Fargate, EC2 or EKS), GuardDuty adds an interface VPC endpoint for `com.amazonaws.<region>.guardduty-data` and a security group named `GuardDutyManagedSecurityGroup-<vpc-id>` to each VPC that runs a monitored workload, both tagged `GuardDutyManaged: true`. COA's ontology service and VKG tasks run on Fargate in the VPC COA created. CloudFormation does not know either resource, and the endpoint's network interfaces hold the subnets. GuardDuty deletes them only when Runtime Monitoring itself is disabled; disabling only the automated agent configuration leaves the endpoint ([Disabling, uninstalling, and cleaning up resources in Runtime Monitoring](https://docs.aws.amazon.com/guardduty/latest/ug/runtime-monitoring-agent-resource-clean-up.html)). AWS documents this failure for CDK and Terraform ([Using Infrastructure as Code with GuardDuty automated security agents](https://docs.aws.amazon.com/guardduty/latest/ug/using-iac-with-gdu-automated-agents-runtime-monitoring.html)). AWS does not charge for the endpoint's hours or traffic: "You will not be charged for associated networking bandwidth or hourly costs for event delivery whether GuardDuty manages the VPC endpoints or you choose to manage them yourself" ([Amazon GuardDuty pricing](https://aws.amazon.com/guardduty/pricing/)).

**Fix:** let the teardown delete them:

```bash
SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1 make destroy-dev   # same SCL_PREFIX and region as the first run
```

Step 8 then deletes the endpoint, waits until it is gone (about 2 minutes), deletes the security group, and then the network stack. It is opt-in because both belong to GuardDuty, which your security team may run. The script deletes them only when all of these hold, and otherwise says which one failed:

- the VPC is the one the network stack created, and this account owns it;
- none of its subnets is shared through AWS RAM;
- no network interfaces are left in it other than this deployment's AgentCore ones (on its runtime security groups) and Lambda ones, the network stack's own and the endpoint's;
- the endpoint's service is exactly `com.amazonaws.<region>.guardduty-data` and it carries `GuardDutyManaged=true`; the security group is named `GuardDutyManagedSecurityGroup-<vpc-id>` and carries the same tag.

It looks again before every attempt to delete the network stack, so one that appears between runs (a deferred teardown's re-run can come hours later) is deleted too. If AgentCore still holds its ENIs once GuardDuty's resources are gone, the run defers as usual (exit 3); GuardDuty's resources on their own never defer a run.

Or by hand: the script prints these commands with the IDs filled in, in this order. The security group can be deleted only once the endpoint is gone (about 2 minutes), which the loop waits for; EC2 has no waiter for endpoints.

```bash
aws ec2 delete-vpc-endpoints --region <REGION> --vpc-endpoint-ids <vpce-id>
while aws ec2 describe-vpc-endpoints --region <REGION> --vpc-endpoint-ids <vpce-id> --query 'VpcEndpoints[].State' --output text 2>/dev/null | grep -qv deleted; do sleep 15; done
aws ec2 delete-security-group --region <REGION> --group-id <sg-id>
SCL_PREFIX=<PREFIX> AWS_REGION=<REGION> ./scripts/destroy.sh dev   # or make destroy-dev; no flag needed now
```

Disabling Runtime Monitoring also removes them, but it is an account-wide setting: leave that call to whoever owns GuardDuty in the account.

**Permissions:** the deletes need `ec2:DeleteVpcEndpoints` and `ec2:DeleteSecurityGroup`; the checks `ec2:DescribeVpcEndpoints`, `ec2:DescribeSecurityGroups`, `ec2:DescribeVpcs`, `ec2:DescribeSubnets`, `ec2:DescribeNetworkInterfaces` and `ram:ListResources`. To let the teardown delete only GuardDuty's resources:

```json
{
  "Effect": "Allow",
  "Action": ["ec2:DeleteVpcEndpoints", "ec2:DeleteSecurityGroup"],
  "Resource": "*",
  "Condition": {"StringEquals": {"aws:ResourceTag/GuardDutyManaged": "true"}}
}
```

If an IAM policy or a service control policy denies the delete, the run fails at once and says so; ask for the permissions above, or have someone allowed to delete them run the commands.

With an imported VPC (`SCL_VPC_ID`), the script leaves GuardDuty's resources alone: COA does not delete that VPC, so they cannot block the teardown.

GuardDuty has a second way to connect its agent, link-local (`guardduty-data-v2`), and may set up only that one ([How the security agent connects to GuardDuty](https://docs.aws.amazon.com/guardduty/latest/ug/runtime-monitoring-agent-connectivity.html)). There it adds no endpoint or security group: it associates the VPC with a VPC Lattice service network of its own and adds routes for `169.254.170.248/29` and `fd00:ec2:6d00::/64`, with target `GuardDuty`, to the VPC's route tables. That does not block the teardown (a VPC with both deletes normally), so the script leaves them to GuardDuty.

### Why does namespace stack fail to delete with "domain not empty"?

**Symptom:** the `*-namespace` stack fails to delete with `Domain cannot be deleted because there are existing projects under this domain`, or the `SystemProject`/`DefaultProjectProfile` resources fail with `failed to stabilize due to internal failure` or `deletion prevented by project ...`.

**Cause:** every namespace creates its own DataZone project, and CloudFormation's native `DeleteDomain`/`DeleteProject` calls can't force past a shared asset type (`CoaRelationalTable`) that's still referenced by other projects' assets — which is always true while more than one namespace exists. `make destroy-dev` handles this automatically (step 5: `delete-domain --skip-deletion-check`, a true force-delete at the domain level). If you're running a bare `cdk destroy` instead of `make destroy-dev`, you'll hit this.

**Fix:** use `make destroy-dev` instead of a raw `cdk destroy`. If you're already stuck on a bare `cdk destroy`, resolve the SMUS domain ID from SSM and force-delete it directly, then retry:

```bash
DOMAIN_ID=$(aws ssm get-parameter --name /<PREFIX>/smus/domain-id --region <REGION> --query Parameter.Value --output text)
aws datazone delete-domain --identifier "$DOMAIN_ID" --skip-deletion-check --region <REGION>
# wait for it to finish deleting, then retry:
make destroy-dev
```

### Why does the VKG stack fail to delete the ECS cluster?

**Symptom:** the `*-vkg` stack fails with `The Cluster cannot be deleted while Services are active` (`ClusterContainsServicesException`).

**Cause:** per-namespace VKG services are created outside CloudFormation by the ontology-reload Lambda, so CloudFormation has no record of them and can't clean them up itself. `make destroy-dev` deletes these directly (step 3) before `cdk destroy` reaches the cluster.

**Fix:** use `make destroy-dev` instead of a raw `cdk destroy`. If already stuck, delete the services manually then retry:

```bash
CLUSTER=<PREFIX>-dev-vkg-cluster
for SVC in $(aws ecs list-services --cluster "$CLUSTER" --region <REGION> --query 'serviceArns[]' --output text); do
  aws ecs update-service --cluster "$CLUSTER" --service "$SVC" --desired-count 0 --region <REGION>
  aws ecs delete-service --cluster "$CLUSTER" --service "$SVC" --force --region <REGION>
done
make destroy-dev
```

### `GetBucketTagging: AccessDenied` or `NoSuchTagSet` on a bucket cleanup custom resource

**Symptom:** a stack fails to delete with something like:

```
User: arn:...assumed-role/<prefix>-storage-CustomS3AutoDeleteObjectsCustomReso-XXXXX
is not authorized to perform: s3:GetBucketTagging on resource: "arn:aws:s3:::<bucket>"
```

or

```
Received response status [FAILED] from custom resource.
Message returned: NoSuchTagSet: The TagSet does not exist
```

**Cause:** CDK's `Custom::S3AutoDeleteObjects` custom resource reads the bucket's `aws-cdk:auto-delete-objects` tag before it empties the bucket. `GetBucketTagging` denied is a known, currently-open timing issue: that read can race the bucket policy that grants it access. This isn't caused by a missing IAM grant in Context Ontology Accelerator's own code (the grant is present and correctly ordered in the template) — it's an upstream CDK library limitation. `NoSuchTagSet` is no race: the read was allowed, and the bucket had no tags at all when the custom resource ran.

**Fix:** check the bucket by hand before changing anything. `make destroy-dev` names the stack, the custom resource and, when the stack's resources show it, the bucket the custom resource is for (the custom resource's own ID is a request ID, not the bucket; its `BucketName` in the stack's template is a `Ref` to the bucket's logical ID, and `aws cloudformation describe-stack-resource` with that ID gives the bucket's name). It prints no command, because putting the tag back writes: it replaces the bucket's whole tag set, and once the tag is back, the next delete empties the bucket, every version, for good, staging and `prod` buckets with `autoDeleteObjects` included.

- `GetBucketTagging` denied: the tag is most likely still on the bucket, so re-tagging is no fix. Find out why the read was denied (a bucket policy, an SCP, a permissions boundary).
- `NoSuchTagSet`: the custom resource found no tags on the bucket when it ran. That shows neither the bucket's tags now nor that it may be emptied, and `make destroy-dev` checks neither: before changing anything, read the bucket's owner account and its tags now. While the bucket has no tags, `make destroy-dev` fails the same way on every run.

### A bucket fails to delete because it's "not empty"

**Symptom:** a bucket resource (commonly an access-logs bucket, e.g. `AccessLogsBucketCD784A59`) fails to delete with `The bucket you tried to delete is not empty`.

**Cause:** same upstream `Custom::S3AutoDeleteObjects` race as above, just surfacing as leftover objects instead of a tag-check failure.

**Fix:** delete every object version and delete marker, 1,000 a page (the most one `delete-objects` call takes), with each batch on stdin rather than as one command-line argument, which the operating system limits (128 KiB for one argument on Linux); then retry. `--expected-bucket-owner` makes both calls fail unless the bucket is in your account. If the script printed "NOT EMPTIED" for the bucket, it could not confirm that the bucket is one of the stack's own access-log buckets in your account, outside prod: find out who owns it and what it holds before deleting anything.

```bash
(b=<bucket-name> r=<REGION> a=<ACCOUNT_ID> prev= tries=0
while batch=$(aws s3api list-object-versions --bucket "$b" --region "$r" --expected-bucket-owner "$a" \
    --max-keys 1000 --no-paginate --output json \
    --query '{Objects: [Versions || `[]`, DeleteMarkers || `[]`][].{Key: Key, VersionId: VersionId}, Quiet: `true`}'); do
  case "$batch" in *'"Key"'*) ;; *) echo "Emptied $b."; exit 0 ;; esac
  if [ "$batch" = "$prev" ]; then
    tries=$((tries + 1))
    [ "$tries" -lt 3 ] || { echo "Could not delete every version in $b: see the errors above."; exit 1; }
    sleep 5
  else tries=0; fi
  prev=$batch
  printf '%s' "$batch" | AWS_PAGER= aws s3api delete-objects --bucket "$b" --region "$r" --expected-bucket-owner "$a" \
    --delete file:///dev/stdin --output json || exit 1
done; exit 1) && make destroy-dev
```

**Permissions:** emptying a versioned bucket, by this command or by `make destroy-dev` itself, needs `s3:ListBucketVersions` on the bucket, and `s3:DeleteObjectVersion` and `s3:DeleteObject` on its objects (a `DeleteObjects` request can be checked against `s3:DeleteObject` too). `aws s3 rm` uses only `s3:ListBucket` and `s3:DeleteObject`, which is not enough. Deleting a version takes `s3:DeleteObjectVersion` even when its version ID is `null`.

`make destroy-dev` detects this failure signature automatically and prints the exact command with the specific bucket name filled in, for a bucket that fails now and that it confirmed as the stack's own; for any other it prints "NOT EMPTIED" and no command.

After a `DELETE_FAILED` stack is resolved (via any of the fixes above), verify no orphaned resources remain:

```bash
aws cloudformation list-stacks --region <REGION> \
  --stack-status-filter DELETE_FAILED | grep <PREFIX>-dev
```

This should return nothing.

## Appendix A — AWS Service Inventory, Quotas, and Considerations

This appendix consolidates every AWS service the solution touches, the account
quotas worth checking before a deploy, and the non-obvious considerations behind
specific resource choices. It is scoped to the **single-account, single-region
evaluation deployment** this guide describes.

It complements rather than repeats the sections above — see
[Service Quotas](#service-quotas) for the four quotas the preflight check
validates, [Region Prerequisites](#region-prerequisites) for regional
availability, and [API Request Limits](#api-request-limits-and-rate-limiting)
for inbound throttling.

### A.1 Services provisioned by CDK

Every service below is created by `make deploy-dev`. "Owning stacks" uses the
default `coa-dev-` prefix; substitute your own `SCL_PREFIX`. Derived from the
CDK module imports under `infra/lib/stacks/` — grep there for the current
mapping if a stack has since been refactored.

| Service | Used for | Owning stack(s) |
|---------|----------|-----------------|
| **Amazon VPC** (EC2) | Private networking for all compute; Lambdas and tasks are VPC-bound | `network`, and every service stack |
| **AWS Lambda** | API handlers, workers, custom resources, ontology reload | `api`, `data-layer`, `sources`, `ontology`, `vkg`, `namespace`, `metric-service`, `serve` |
| **Amazon ECS on Fargate** | Long-running containers: enrichment, document preprocessing/KG build, Ontop VKG | `sources`, `ontology`, `vkg` |
| **Amazon Neptune** | Knowledge-graph store (RDF/SPARQL) | `storage` |
| **Amazon OpenSearch Serverless** | Vector search for retrieval and grounding | `storage` (collection); `sources`, `ontology`, `serve`, `metric-service` (access policies) |
| **Amazon DynamoDB** | Job/proposal state, roles, grants, Cedar policies, sessions | `authnz`, `api`, `sources`, `ontology`, `namespace`, `metric-service`, `serve`, `mcp` |
| **Amazon S3** | Ontology artifacts, staged documents, web assets, access logs | `storage`, `sources`, `ontology`, `vkg`, `metric-service`, `web` |
| **Amazon Bedrock** | All LLM and embedding inference | Called by `ontology`, `sources`, `serve`, `mcp` |
| **Bedrock Guardrails** | Content/PII filtering on guarded calls | `guardrail` |
| **Bedrock AgentCore Runtime** | Hosts the Serve and MCP runtimes | `serve`, `mcp` |
| **Amazon DataZone** / SageMaker Unified Studio | Namespace domain, projects, data-asset catalog | `namespace` |
| **Amazon API Gateway** | REST API surface, authorizer, per-route throttles | `api` |
| **Amazon Cognito** | Default identity provider (skipped in OIDC mode) | `auth` |
| **AWS WAF** (WAFv2) | Per-IP rate limiting at the edge and API stage | `api`, `edge-waf` |
| **Amazon CloudFront** | Web-app CDN and TLS termination | `web` |
| **AWS Step Functions** | Source-scan orchestration, namespace-deletion pipeline | `sources`, `namespace` |
| **Amazon SQS** | Review queue, bulk-review worker continuations, async work | `api`, `sources`, `metric-service` |
| **Amazon EventBridge** | Scan/ingest event routing and scheduled rules | `sources`, `ontology`, `vkg` |
| **AWS Cloud Map** (servicediscovery) | Per-namespace VKG service discovery | `network`, `ontology`, `vkg` |
| **Amazon ECR** | Container images for Fargate tasks and AgentCore | `sources`; image assets in `serve`, `mcp` |
| **AWS Systems Manager** (SSM) | Cross-stack parameters and deploy config | Every stack |
| **Amazon CloudWatch** + Logs | Metrics, log groups, dashboards | `api`, `ontology`, `vkg`, `sources` |
| **AWS IAM** | Task/function roles, least-privilege grants | Every stack |
| **AWS Certificate Manager** | TLS certs for custom API/UI domains (optional) | `api`, `web` |
| **Amazon Route 53** | DNS records for custom domains (optional) | `api`, `web` |

### A.2 Services called at runtime but not provisioned

These are invoked by application code via the AWS SDK. They are **not created by
the deploy**, so they either already exist in your account, are created
per-source when you onboard data, or must be provisioned separately. This is the
group most easily missed when scoping IAM permissions or regional availability.

| Service | Used for | Called from |
|---------|----------|-------------|
| **Amazon Athena** | SQL over mapped data sources; table sampling; namespace cleanup | `packages/context-manager/.../clients/athena.py`, `packages/sources/.../database/connectors/athena_sampler.py`, `packages/control-plane/.../namespace/` |
| **AWS Glue** | Data Catalog reads; JDBC connection provisioning for scans | `packages/sources/.../database/connectors/glue_catalog.py`, `glue_connection_provisioner.py` |
| **AWS Lake Formation** | Permission grants when provisioning Glue connections | `packages/sources/.../database/connectors/glue_connection_provisioner.py` |
| **Amazon Textract** | OCR for scanned/PDF documents during preprocessing | `packages/sources/.../documents/preprocessing/handler.py` |
| **Amazon Redshift Data API** | Querying Redshift-backed sources | `packages/context-manager/.../clients/redshift_data.py` |
| **AWS Secrets Manager** | Data-source credentials (e.g. JDBC) | `packages/sources`, `packages/context-manager` |
| **AWS STS** | Role assumption and caller identity across services | Widely used (~10 modules) |
| **OoPS! (third party, optional)** | Ontology pitfall scan in Tier-3 validation. Off unless `OOPS_ENDPOINT` is configured; when on, receives the serialised ontology | `packages/ontology-engine/.../validation/validators/tier3.py` |


### A.3 Quotas to check before deploying

The preflight check (`scripts/preflight-deploy.sh`) validates only the first four.
The rest are listed because they are plausible blockers on a **new or sandbox
account**, where reduced default quotas are common. Confirm the ones relevant to
your usage rather than requesting increases for all of them.

Quota codes and the AWS defaults below were read from
`service-quotas list-aws-default-service-quotas`. Defaults change over time and
your account may already differ — treat them as a starting point and check your
own applied values with the commands that follow.

| Service | Quota (code) | AWS default | Why it matters here |
|---------|--------------|-------------|---------------------|
| **VPC** | VPCs per Region (`L-F678F1CE`) | 5 | A first deploy creates one VPC unless `SCL_VPC_ID` is set; updates reuse it. Preflight-checked — see [Service Quotas](#service-quotas) |
| **VPC** | Internet gateways per Region (`L-A4707A72`) | 5 | The new VPC gets one for its public subnets; same conditions as the VPC. Preflight-checked |
| **EC2** | EC2-VPC Elastic IPs (`L-0263D0A3`) | 5 | The NAT gateway takes one. Shared region-wide with EC2 instances, other NAT gateways and internet-facing Network Load Balancers that use Elastic IPs (Application Load Balancers don't), so it can be full while VPCs are not. Preflight-checked |
| **Lambda** | Concurrent executions (`L-B99A9384`) | 1,000 (10 on some new accounts) | The VKG reload function reserves concurrency (default 5). Preflight-checked — see [Lambda reserved concurrency](#lambda-reserved-concurrency) |
| **ECS / Fargate** | Fargate On-Demand vCPU resource count (`L-3032A538`) | **6** | **The tightest fit here.** Document preprocessing is 4 vCPU / 8 GB, KG build is 4 vCPU / 16 GB, and VKG runs one service **per namespace**, of up to 3 tasks under load — one ingestion can consume most or all of a reduced default quota. Up to `doc_ingestion_max_concurrency` (CDK context, default **2**) document ingestions run at once, so two 4 vCPU tasks can need 8 vCPU: on a 6 vCPU quota, set it to `1` or raise the quota |
| **OpenSearch Serverless** | Indexing max OCU (`L-50FA809B`), search max OCU (`L-4E98D4EB`) | 10 each | Shared by every deployment in the account, and below the default `aoss_max_ocu` of 96, so they cap the collection group's ceiling — see [OpenSearch Serverless (OCU) capacity configuration](#opensearch-serverless-ocu-capacity-configuration) |
| **Amazon Bedrock** | Per-model invocation TPM / RPM — one quota per model **per inference profile** (e.g. `L-CCA5DF70`, cross-region RPM for Claude Haiku 4.5) | Varies widely by model (hundreds of thousands to hundreds of millions of tokens/min) | Induction throughput is bounded by model tokens-per-minute far more often than by compute; a large scan can hit it. Look up the five models in [Bedrock model availability](#bedrock-model-availability) for the profile you actually invoke |
| **Amazon Athena** | Active DML queries (`L-FC5F6546`) | 200 | Concurrent structured queries at serve time share this pool |
| **Amazon Neptune** | DB instances (`L-368A3E00`) | 40 | Deploy creates one instance. The more likely constraint is not the count but whether the `db.r8g.large` Graviton class is offered in your region and AZ |
| **Amazon Textract** | `DetectDocumentText` TPS (`L-75788A8B`) | 25 | Only relevant if ingesting scanned documents at volume |
| **VPC** | NAT gateways per Availability Zone (`L-FE5A380F`) | 5 | The new VPC's single NAT gateway lands in one of its AZs. Per AZ rather than per Region, so only an AZ already holding five blocks it; not preflight-checked |

Quotas that are **not** worth checking, having confirmed the headroom: the deploy
creates 17 CloudFormation stacks plus the connector's against a default of 2,000 (`L-0485CB21`), about
11 S3 buckets against a far higher bucket limit, and consumes ENIs against a
default of 5,000 per Region (`L-DF5E4CA3`). AgentCore's slow ENI
release after teardown is a real problem, but it is a *timing* issue rather than a
quota one — see [AgentCore ENIs outlive the runtimes](#agentcore-enis-outlive-the-runtimes).

Check a specific quota's default and your account's applied value with:

```bash
# Find the code for a quota (search by name within a service)
aws service-quotas list-aws-default-service-quotas --service-code fargate \
  --query "Quotas[?contains(QuotaName, 'vCPU')].[QuotaCode,QuotaName,Value]" --output table

# Your account's applied value, which includes any increases already granted
aws service-quotas get-service-quota --service-code fargate --quota-code L-3032A538 \
  --query 'Quota.[QuotaName,Value]' --output text
```

!!! warning "Quota increases are not always immediate"
    Some increases are auto-approved; others (notably Lambda concurrent
    executions, `L-B99A9384`) open an AWS Support case. If you are on a
    reduced-quota account and need to deploy today, prefer the documented
    workarounds — e.g. `SCL_LAMBDA_RESERVED_CONCURRENCY=0` — over waiting on an
    increase.

### A.4 Considerations

Non-obvious choices and consequences worth knowing before you deploy. Ordered
roughly by how likely each is to surprise you.

**Bedrock model quotas are the real throughput ceiling.** Induction and
enrichment are LLM-bound, not CPU-bound. A database scan calls Bedrock once per
discovered table, which is why the enrichment step has a 120-minute deadline
(see [Database scan enrichment timeout](#database-scan-enrichment-timeout)). If
scans fail on that deadline against a large source, check per-model TPM
throttling before raising the timeout — more time does not help if you are being
throttled.

**OpenSearch Serverless has a cost and OCU floor.** The collection is
`VECTORSEARCH` type inside a `NEXTGEN` collection group, which requires
`standbyReplicas: ENABLED` (see `infra/lib/stacks/foundation/storage-stack.ts`).
Standby replicas are a requirement of the collection group type, not a tunable
knob. Serverless bills the collection group's minimum OCU
(`aoss_min_ocu`, default 2 for indexing plus 2 for search) whether or not you are
querying, so an idle evaluation deployment still accrues cost here, about
$700/month in us-east-1. `SCL_AOSS_MIN_OCU=0 make deploy-dev` removes that floor
(see [OpenSearch Serverless (OCU) capacity configuration](#opensearch-serverless-ocu-capacity-configuration)).

**Neptune runs a single provisioned instance, not Serverless.** One
`db.r8g.large` primary with no read replica, IAM (SigV4) auth, encryption at
rest, and 7-day backups. Deletion protection is enabled **only** when
`envName === "prod"`. Two consequences for a `dev` deploy: there is no
availability guarantee from a second instance, and the cluster is deletable — so
`make destroy-dev` will remove the graph and its data irreversibly.

**Teardown is not symmetric with deploy.** AgentCore Runtime provisions ENIs
outside CloudFormation and holds them for up to 8 hours after runtime
deletion, blocking deletion of the VPC that contains them. VKG creates ECS services outside
CloudFormation (one per namespace), and DataZone domains need a force-delete.
`make destroy-dev` handles all three; a bare `cdk destroy` does not. Budget for
teardown taking longer than deploy, and see [Tearing Down](#tearing-down).

**Per-namespace resources scale with tenant count.** VKG runs one ECS service
per namespace, created by the ontology-reload Lambda rather than CloudFormation.
Fargate task count, ENIs, and Cloud Map registrations therefore grow as
namespaces are added, by up to 3 VKG tasks per namespace under load (see
[VKG Task Sizing](#vkg-task-sizing)). That is relevant to the Fargate vCPU and ENI quotas in
[A.3](#a3-quotas-to-check-before-deploying), and the reason those quotas are
worth checking against your expected namespace count rather than against a
single-namespace evaluation.

Each of those services also has its own task-definition family,
`<prefix>-<env>-vkg-<namespaceId>`, registered by the reload Lambda. When it
starts an update or a provision, or scales a service down to zero, the Lambda
deregisters the family's older revisions, but keeps every revision a PRIMARY or
ACTIVE deployment still uses (the ECS circuit breaker rolls back to the last
completed one) and any newer revision a concurrent reload registered. So during
a rollout a family can have more than one ACTIVE revision. When the invocation
runs low on time, the Lambda stops the cleanup and leaves the rest for the next
reload (log event `task_defs_deregister_deferred`). A scale-down skips a
service that is already at zero, cleanup included, so the older revisions such
a service still has are deregistered at its next scale-up or when the namespace
is deleted: a cleanup deferred for lack of time is not resumed while the
service stays at zero.
Deleting a namespace deletes its service, its revisions and its log groups. If
the service delete fails, the revisions and log groups are kept: the namespace
delete ends in `DELETE_FAILED` and deletes them when you retry it.
`make destroy-dev` deregisters the revisions for the whole deployment.

**VKG log groups.** Each service logs to `/ecs/<prefix>-<env>-vkg-<namespaceId>`.
The reload Lambda creates the group with 30-day retention before it registers a
revision, and ECS recreates it if it is missing when a task starts. A recreated
group has no retention until the next revision is registered. A service still on a
revision registered before log groups carried the deployment prefix logs to
`/ecs/vkg-<namespaceId>`, with no retention, until a reload with a new VKG image
registers a new revision. That reload also sets 30-day retention on the old
group, so its history, including logs older than 30 days, then expires.
Deleting a namespace deletes both groups, and their logs
are gone for good. `make destroy-dev` deletes neither: the prefixed groups expire,
and you delete legacy groups that never got retention by hand.

A service at zero tasks stays there until something sets its desired count
again: a forced deployment keeps the count, and the CPU target-tracking policy
cannot scale out from zero. So when a reload or a sweep finds a service at zero
while the namespace's `latest/` holds the ontology file and the mapping file the
VKG loads, the Lambda registers the service's auto scaling again with the
settings it gets at provision time (MinCapacity 1, MaxCapacity 3 and the CPU
target-tracking policy), which replaces any change made to them by hand, and
then sets the desired count to 1. Without those files it leaves the service at
zero. That brings back a service someone scaled to zero by hand, and one the
Lambda scaled to zero while its namespace had nothing to load, once a deploy
gives the namespace files again. The `reload_triggered` log event then has
`"scaled_up_from_zero": true` and `"min_capacity_restored"`. If either auto
scaling call fails (the scalable target or its CPU policy), the service still
gets its task, `"min_capacity_restored"` is `false` and the Lambda also emits
`ReloadFailed`, which fires the reload alarm; the `autoscaling_failed` log event
has the error and, for an AWS API error, its error code. MinCapacity stays 0
only when the scalable target call failed.

**Runtime-only services expand the IAM and regional surface.** The services in
[A.2](#a2-services-called-at-runtime-but-not-provisioned) — Athena, Glue, Lake
Formation, Textract, Redshift Data API, Secrets Manager — are not created by the
deploy but are called by it. Athena and Glue are exercised by any structured
source; Textract only by scanned-document ingestion; Redshift Data API only by
Redshift-backed sources. If you deploy to a region missing one of the services
you actually use, the failure appears at feature-use time rather than at deploy
time.

**`us-east-1` is always in the picture.** Even for a non-`us-east-1` deployment:
the CloudFront-scope WAF WebACL and the UI ACM certificate must live in
`us-east-1`, and ECR Public (build-time image pulls) is `us-east-1`-only. See
[Cross-region and AZ constraints](#cross-region-and-az-constraints).

**Availability Zones matter, not just regions.** AgentCore Runtime and the
OpenSearch Serverless VPC endpoint support different AZ subsets within
`us-east-1`, so `bin/app.ts` pins the VPC to their intersection via
`infra/lib/utils/agentcore-az.ts`. A service being listed as available in your
region does not mean it is available in every AZ of it.
