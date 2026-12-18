// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as athena from "aws-cdk-lib/aws-athena";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecr from "aws-cdk-lib/aws-ecr";
import { Platform } from "aws-cdk-lib/aws-ecr-assets";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as lambdaDestinations from "aws-cdk-lib/aws-lambda-destinations";
import * as lambdaEventSources from "aws-cdk-lib/aws-lambda-event-sources";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as scheduler from "aws-cdk-lib/aws-scheduler";
import * as sfn from "aws-cdk-lib/aws-stepfunctions";
import * as tasks from "aws-cdk-lib/aws-stepfunctions-tasks";
import * as sqs from "aws-cdk-lib/aws-sqs";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as opensearchserverless from "aws-cdk-lib/aws-opensearchserverless";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import { Construct } from "constructs";
import { graphSourceNeptuneClusterArns } from "../../utils/graph-source-clusters";

import { RESERVED_DATASOURCE_ROLE_SEGMENT } from "../../aspects/reserved-role-prefix";
import { SCLStack } from "../../constructs/scl-stack";
import { AccessLogsBucket } from "../../constructs";
import { DynamoDBTable } from "../../constructs/dynamodb-table";
import { LakeFormationAdmin } from "../../constructs/lakeformation-admin";
import { SclMonitoring } from "../../constructs";
import {
  namespaceTagKey,
  resolveContext,
  guardrailProfileResources,
  resolvePreferIpv4BuildArgs,
} from "../../context";
import { Paths, fromRoot } from "../../paths";
import { bundlePython } from "../../utils/python-bundling";
import { grantIdempotencyTable } from "../../utils/idempotency";
import {
  bedrockInvokeModelResources,
  bedrockModelArn,
} from "../../utils/bedrock-utils";
import { grantGuardDutyAgentPull } from "../../utils/guardduty-agent";
import { NetworkStack } from "../foundation/network-stack";
import { StorageStack } from "../foundation/storage-stack";
import { TABLE_NAMES } from "@coa/shared";
import {
  SourceStatus,
  CONNECTOR_TAG_KEY,
  CONNECTOR_TAG_VALUE,
  DEFAULT_MAX_FILE_SIZE_MB,
  DEFAULT_BEDROCK_CHAT_MODEL_ID,
  DEFAULT_BEDROCK_MODEL_ID,
  DEFAULT_VISION_MODEL_ID,
} from "../../constants";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";

// Partition key of the document-ingestion admission semaphore item. Must equal
// DOC_INGESTION_SEMAPHORE_PK in libs/common/src/coa_common/constants.py; the
// stack test reads that file and fails if they differ.
const DOC_INGESTION_SEMAPHORE_PK = "SYSTEM#DOC_INGESTION";

export interface SourcesStackProps extends cdk.StackProps {
  readonly network: NetworkStack;
  readonly storage: StorageStack;
  readonly allowedOrigin?: string;
  /**
   * Bedrock model IDs, resolved from the SSM deploy config. Omitted →
   * shared defaults, so a deployment configuring nothing is unchanged. Set for
   * non-US deploys, where the default `us.` inference profiles are not
   * invocable.
   */
  readonly bedrockChatModelId?: string;
  readonly bedrockEmbedModelId?: string;
  readonly bedrockEmbedDimensions?: number;
  /** Optional OE alarm action strategy. */
  readonly alarmAction?: IAlarmActionStrategy;

  /**
   * Whether the guardrail stack is deployed (default true). False (deny_bedrock) reads no guardrail SSM
   * parameter and grants no guardrail path; every Bedrock call is then denied by the DenyBedrock aspect.
   */
  readonly bedrockGuardrails?: boolean;
  /**
   * Vision model for `pdfTextExtraction: VISION_LLM`, set per deployment so a
   * source cannot pick its own model. Defaults to {@link DEFAULT_VISION_MODEL_ID}.
   */
  readonly visionModelId?: string;
}

/** Service stack: unified source registry for database and document sources. */
export class SourcesStack extends SCLStack {
  /** Unified sources DynamoDB table. */
  public readonly sourcesTable: dynamodb.Table;

  /** Source scan jobs DynamoDB table. */
  public readonly sourceScanJobsTable: dynamodb.Table;

  constructor(scope: Construct, id: string, props: SourcesStackProps) {
    super(scope, id, props);
    const guardrails = props.bedrockGuardrails ?? true;
    this.addComponentTag("sources");

    const { ssmPrefix, envName } = resolveContext(this.node);
    // Parameter-Store home for the Databricks sub-type, split into two subtrees with
    // a different writer each: `sources/` (one parameter per source, written here) and
    // `deployment/` (the connector ARN, written by the connector's own CDK app). Do not
    // widen to `…/connectors/databricks/*`, or this API could overwrite the ARN it reads.
    // `${envName}` is explicit because `ssmPrefix` has no environment segment while
    // environments share an account; without it a dev registration would resolve
    // prod's connector ARN.
    // CloudWatch namespace for this service's custom metrics. Declared here rather
    // than beside the dashboard because the parameter-write detection below emits into
    // it too, and both must name the same namespace.
    const sourcesNamespace = "COA/Sources";
    const databricksSsmRoot = `${ssmPrefix}/${envName}/connectors/databricks`;
    const databricksSourcesConfigPrefix = `${databricksSsmRoot}/sources`;
    const databricksConnectorArnParamName = `${databricksSsmRoot}/deployment/function-arn`;
    // The consumer query role's ARN (serve's runtime role with the Playground, the metric
    // Lambda's otherwise), written by the metric-service stack. Env-scoped for the reason
    // given at the writer: its value becomes a resource policy in a connector stack
    // deployed from a separate CDK app, so a sibling environment overwriting it grants
    // that environment's serve role a read on this one's spilled query results.
    //
    // Spelled once because three sites below consume it and they must agree: a runtime
    // read in the federation provisioner's environment, the policy naming the parameter
    // ARN literally, and a deploy-time dynamic reference into the connector Lambda.
    const serveRuntimeRoleArnParam = `${ssmPrefix}/${envName}/serve/runtime-role-arn`;
    // Tag key binding a credential secret to the namespaces entitled to it.
    // Derived once here so every IAM condition below and the runtime env var
    // (RESOURCE_TAG_PREFIX) cannot drift from each other.
    const nsTagKey = namespaceTagKey(this.node);
    const allowedOrigin = props.allowedOrigin ?? "*";

    // ── Bedrock model IDs ────────────────────────────────────────
    // Resolved once so the doc-ingestion inference-profile ARN, the KG-build
    // container env, and the scan dashboard's ModelId dimension all derive from
    // the same value. Config wins; shared defaults otherwise.
    const chatModelId =
      props.bedrockChatModelId ?? DEFAULT_BEDROCK_CHAT_MODEL_ID;
    const embedModelId = props.bedrockEmbedModelId ?? DEFAULT_BEDROCK_MODEL_ID;
    const embedDimensions = String(props.bedrockEmbedDimensions ?? 1024);
    const visionModelId = props.visionModelId ?? DEFAULT_VISION_MODEL_ID;

    const vpc = props.network.vpc;
    const lambdaSecurityGroup = props.network.lambdaSecurityGroup;
    const ecsSecurityGroup = props.network.ecsSecurityGroup;
    const neptuneEndpoint = props.storage.neptuneClusterEndpoint;
    const neptuneClusterArn = props.storage.neptuneClusterArn;
    const opensearchEndpoint = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/endpoint`,
    );
    const opensearchCollectionArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/collection-arn`,
    );
    const opensearchCollectionName =
      ssm.StringParameter.valueForStringParameter(
        this,
        `${ssmPrefix}/opensearch/collection-name`,
      );

    // ── Resolve namespace resources via SSM ──────────────────────────
    const domainId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/smus/domain-id`,
    );
    const projectAccessRoleArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/smus/dz-project-access-role-arn`,
    );
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );
    const projectAccessRole = iam.Role.fromRoleArn(
      this,
      "ProjectAccessRole",
      projectAccessRoleArn,
    );
    const namespacesTable = dynamodb.Table.fromTableName(
      this,
      "NamespacesTable",
      namespacesTableName,
    );

    // DynamoDB Tables

    // ── sources-table ────────────────────────────────────────────────
    // PK = NS#{namespaceId}, SK = SRC#{sourceId}
    const sourcesConstruct = new DynamoDBTable(this, "SourcesTable", {
      tableName: TABLE_NAMES.SOURCES,
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
    });
    sourcesConstruct.addGlobalSecondaryIndex({
      indexName: "ByNamespace",
      partitionKey: {
        name: "namespaceId",
        type: dynamodb.AttributeType.STRING,
      },
      sortKey: { name: "createdAt", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    sourcesConstruct.addGlobalSecondaryIndex({
      indexName: "BySourceType",
      partitionKey: {
        name: "namespaceId",
        type: dynamodb.AttributeType.STRING,
      },
      sortKey: {
        name: "sourceTypeCreatedAt",
        type: dynamodb.AttributeType.STRING,
      },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    sourcesConstruct.addGlobalSecondaryIndex({
      // Used for O(1) name-uniqueness checks on source creation.
      indexName: "ByName",
      partitionKey: {
        name: "namespaceId",
        type: dynamodb.AttributeType.STRING,
      },
      sortKey: { name: "name", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.KEYS_ONLY,
    });
    this.sourcesTable = sourcesConstruct.table;

    // ── source-scan-jobs ─────────────────────────────────────────────
    // PK = SRC#{sourceId}, SK = createdAt (ISO timestamp)
    const sourceScanJobsConstruct = new DynamoDBTable(
      this,
      "SourceScanJobsTable",
      {
        tableName: TABLE_NAMES.SOURCE_SCAN_JOBS,
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
        sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
      },
    );
    sourceScanJobsConstruct.addGlobalSecondaryIndex({
      indexName: "ByNamespace",
      partitionKey: {
        name: "namespaceId",
        type: dynamodb.AttributeType.STRING,
      },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    this.sourceScanJobsTable = sourceScanJobsConstruct.table;

    // S3 Bucket — raw uploads + pre-processed staging (documents)
    const sourcesAccessLogs = new AccessLogsBucket(this, "SourcesAccessLogs", {
      nameSuffix: "sources-logs",
    });
    const sourcesBucket = new s3.Bucket(this, "SourcesDataBucket", {
      bucketName: cdk.Lazy.string({
        produce: () => `${this.prefixed("sources-data")}-${this.account}`,
      }),
      versioned: true,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      serverAccessLogsBucket: sourcesAccessLogs.bucket,
      serverAccessLogsPrefix: "sources-data/",
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      removalPolicy:
        this.envName === "prod"
          ? cdk.RemovalPolicy.RETAIN
          : cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: this.envName !== "prod",
      cors: [
        {
          allowedOrigins: [allowedOrigin],
          allowedMethods: [s3.HttpMethods.PUT],
          allowedHeaders: ["Content-Type"],
          maxAge: 3600,
        },
      ],
      lifecycleRules: [
        {
          prefix: "extracted/",
          expiration: cdk.Duration.days(30),
        },
      ],
    });

    // ECR repo context (shared between database enrichment + documents)
    const ecrRepositoryArn = this.node.tryGetContext("ecr_repository_arn") as
      | string
      | undefined;
    const ecrRepositoryName = this.node.tryGetContext("ecr_repository_name") as
      | string
      | undefined;
    const ecrRepo =
      ecrRepositoryArn && ecrRepositoryName
        ? ecr.Repository.fromRepositoryAttributes(this, "SourcesEcrRepo", {
            repositoryArn: ecrRepositoryArn,
            repositoryName: ecrRepositoryName,
          })
        : undefined;

    // Database Pipeline — Connector Lambda + Enrichment ECS + SFN

    // ── Connector Service Lambda ─────────────────────────────────────
    const dbConnectorDlq = new sqs.Queue(this, "DbConnectorDLQ", {
      queueName: this.prefixed("sources-db-connector-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });

    // Federated connections/catalogs are named `{sanitizedPrefix}ds_{hash}` by
    // the provisioner (prefix lowercased, non-alphanumerics stripped), so scope
    // IAM to that exact pattern — `this.prefixed("*")` (e.g. `coa-dev-*`) would
    // NOT match `scldevds_*`.
    //
    // Sanitised exactly as `glue_connection_provisioner.build_catalog_name`
    // does — `[^a-z0-9]` removed after `.lower()` — so the IAM scope below and
    // the length assertion that follows are computed from one value that cannot
    // disagree with the runtime's.
    const safeResourcePrefix = this.prefixed("")
      .toLowerCase()
      .replace(/[^a-z0-9]/g, "");
    const fedResourcePrefix = `${safeResourcePrefix}ds_`;

    // The catalog name selects the warehouse and credential secret in the shared
    // Databricks connector, so two sources aliasing to one name alias to one credential.
    // `build_catalog_name` builds `{safe_prefix}ds_{16-hex}` and truncates to
    // `_CATALOG_NAME_MAX` = 41 after concatenation, so the digest is what gets cut; a
    // second `ds_` is prepended when the prefix starts with a digit. Keep CATALOG_NAME_MAX
    // in step with `_CATALOG_NAME_MAX` in the Python provisioner. This is a synth-time
    // warning only: `scripts/deploy.sh` pipes synth to /dev/null, so it reaches CI.
    const CATALOG_NAME_MAX = 41;
    const DIGEST_LEN = 16;
    // 3 for `build_catalog_name`'s own `ds_`, plus 3 more for the second one it
    // prepends when the name would not start with a letter.
    const prefixOverhead = /^[0-9]/.test(safeResourcePrefix) ? 6 : 3;
    const digestCharsKept = Math.min(
      DIGEST_LEN,
      Math.max(
        0,
        CATALOG_NAME_MAX - prefixOverhead - safeResourcePrefix.length,
      ),
    );
    if (digestCharsKept < DIGEST_LEN) {
      cdk.Annotations.of(this).addWarningV2(
        "coa:SourcesStack.catalogNameDigestTruncated",
        `Sanitised resource prefix "${safeResourcePrefix}" is ` +
          `${safeResourcePrefix.length} characters and starts with a ` +
          `${prefixOverhead === 6 ? 'digit, so build_catalog_name prepends a second "ds_"' : "letter"}` +
          `; at most ${CATALOG_NAME_MAX - prefixOverhead - DIGEST_LEN} keep the whole ` +
          `${DIGEST_LEN}-character digest for this deployment. Athena ` +
          `data-catalog names are truncated to ${CATALOG_NAME_MAX} characters AFTER ` +
          `concatenation, so the digest is what gets cut: ${digestCharsKept} of ` +
          `${DIGEST_LEN} characters survive here. The catalog name is what the shared ` +
          `Databricks connector resolves a warehouse and a credential secret from, so ` +
          `two sources aliasing to one name alias to one credential — a security ` +
          `invariant, not a cosmetic limit. Registration still refuses an aliased name ` +
          `rather than mis-resolving it (require_absent + Overwrite=False), and ` +
          `existing sources are unaffected because the derivation has not changed; ` +
          `this deployment simply has less collision margin than the design intends. ` +
          `RESOURCE_PREFIX is "${this.prefixed("")}" — shorten resource_prefix or env ` +
          `to restore it.`,
      );
    }

    // Glue Data Catalog / Lake Formation role for managed federated catalogs.
    // Set as ROLE_ARN on each federated Glue connection and used by Lake
    // Formation to vend credentials for the managed (no-Lambda) connector.
    // Must be assumable by Glue and Lake Formation.
    const federatedCatalogRole = new iam.Role(this, "FederatedCatalogRole", {
      roleName: this.prefixed("federated-catalog-role"),
      assumedBy: new iam.CompositePrincipal(
        new iam.ServicePrincipal("glue.amazonaws.com"),
        new iam.ServicePrincipal("lakeformation.amazonaws.com"),
      ),
    });
    props.storage.athenaSpillBucket.grantReadWrite(federatedCatalogRole);
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["glue:GetConnection"],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:connection/${fedResourcePrefix}*`,
        ],
      }),
    );
    // glue:ManagedConnector does not support resource-level restrictions.
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "GlueManagedConnectorExecution",
        actions: ["glue:ManagedConnector"],
        resources: ["*"],
      }),
    );
    // The AWS-managed federated connector reads the credential secret AS this
    // role. Two statements, because the tag condition only applies in-account:
    //
    // (1) In-account secrets must carry a `{prefix}:namespace` tag — same
    //     onboarded-only reduction as the discovery role. ponytail: tag-EXISTS,
    //     not an exact match (shared role); exact binding is at registration and
    //     on the serve resource policy.
    // (2) Cross-account secrets (a customer's secret in their own account) can't
    //     carry a tag we control, so they stay unconditioned here — access is
    //     gated by the secret's own resource policy, which the customer grants to
    //     this role (see cross-account docs).
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadCredentialSecretInAccount",
        actions: ["secretsmanager:GetSecretValue"],
        resources: ["arn:aws:secretsmanager:*:*:secret:*"],
        conditions: {
          StringEquals: { "aws:ResourceAccount": this.account },
          Null: { [`secretsmanager:ResourceTag/${nsTagKey}`]: "false" },
        },
      }),
    );
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadCredentialSecretCrossAccount",
        actions: ["secretsmanager:GetSecretValue"],
        resources: ["arn:aws:secretsmanager:*:*:secret:*"],
        conditions: {
          StringNotEquals: { "aws:ResourceAccount": this.account },
          // A negated condition evaluates TRUE when its key is absent, so
          // StringNotEquals alone would make this statement unconditioned in any
          // request context that does not populate aws:ResourceAccount. Require
          // the key to be present, so "not my account" can only be satisfied by
          // an account that was actually resolved.
          Null: { "aws:ResourceAccount": "false" },
        },
      }),
    );
    // Decrypt CMK-encrypted secrets, restricted to Secrets Manager (not
    // arbitrary KMS use). resources:['*'] is intentional — the customer's CMK
    // key id isn't known at synth time, and cross-account CMKs require an
    // explicit key-policy grant from the customer regardless. The
    // kms:ViaService condition confines this to Secrets-Manager-mediated
    // decrypts, so the role can't use it for any other KMS operation.
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "DecryptCredentialSecret",
        actions: ["kms:Decrypt"],
        resources: ["*"],
        conditions: {
          StringLike: { "kms:ViaService": "secretsmanager.*.amazonaws.com" },
        },
      }),
    );
    // EC2 ENI permissions — the managed connector validates and runs inside the
    // connection's VPC; without these, connection creation fails with
    // "Unable to access VPC provided in the connection".
    const connectorSgId = props.network.connectorSecurityGroup.securityGroupId;
    // ec2:Describe* actions do not support resource-level permissions and must
    // use "*" (AWS limitation); they are read-only and low risk.
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "Ec2NetworkDescribe",
        actions: [
          "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeSubnets",
          "ec2:DescribeSecurityGroups",
          "ec2:DescribeVpcs",
          "ec2:DescribeRouteTables",
          "ec2:DescribeAvailabilityZones",
        ],
        resources: ["*"],
      }),
    );
    // Mutating ENI actions must be `*`: Glue's managed connector pre-flight dry-runs
    // CreateNetworkInterface, DescribeNetworkInterfaces and DeleteNetworkInterface and
    // authorizes against `arn:aws:ec2:<region>:<account>:*/*`, which no resource-scoped
    // statement satisfies (AWSGlueServiceRole grants the same). Glue caches the validation,
    // so a narrowing looks safe in a warm account and breaks the next fresh one. Test any
    // change here in a fresh VPC.
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "Ec2NetworkInterfaceManagement",
        actions: [
          "ec2:CreateNetworkInterface",
          "ec2:DeleteNetworkInterface",
          "ec2:CreateTags",
        ],
        resources: ["*"],
      }),
    );

    // ec2:CreateNetworkInterfacePermission is required for Glue managed/VPC connections:
    // after creating the ENI, Glue grants its managed service account permission to attach
    // it. The grantee is not expressible via the resource ARN, so the statement is
    // confined to Glue with an `ec2:AuthorizedService` condition.
    federatedCatalogRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "Ec2CreateNetworkInterfacePermissionForGlue",
        actions: ["ec2:CreateNetworkInterfacePermission"],
        resources: [
          `arn:aws:ec2:${this.region}:${this.account}:network-interface/*`,
        ],
        conditions: {
          StringEquals: { "ec2:AuthorizedService": "glue.amazonaws.com" },
        },
      }),
    );

    // ── Discovery Athena workgroup ───────────────────────────────────
    // Discovery runs `SHOW DATABASES` / `SHOW TABLES` / `DESCRIBE` and enum
    // sampling through Athena. Both clients omit `WorkGroup` when
    // `ATHENA_WORKGROUP` is empty, which lands every statement in the account's
    // `primary` workgroup — shared with anything else in the account, and so
    // neither attributable nor independently limitable.
    //
    // ONE workgroup for the deployment, not one per namespace: discovery runs under a
    // single shared execution role serving every namespace, so there is no
    // per-namespace workgroup it could pin, which is why the Athena clients omit the
    // key rather than guess a name.
    //
    // Worth having now because the Databricks sub-type makes discovery a per-table
    // fan-out against a COA-operated connector Lambda: the cost and the concurrency
    // both become COA's, and a workgroup is where they become visible.
    // `BytesScannedCutoffPerQuery` is deliberately NOT set — enum sampling issues
    // `SELECT DISTINCT`, so a cutoff sized for `DESCRIBE` would fail sampling that is
    // non-fatal today.
    const discoveryWorkgroupName = this.prefixed("sources-discovery");
    const discoveryWorkgroup = new athena.CfnWorkGroup(
      this,
      "SourcesDiscoveryWorkGroup",
      {
        name: discoveryWorkgroupName,
        description:
          "Metadata discovery and enum sampling for COA data sources (SHOW/DESCRIBE/SELECT DISTINCT)",
        // A workgroup holds no data, only query history and settings, so a
        // recursive delete costs nothing and keeps a stack teardown from failing
        // on history the deployment itself created.
        recursiveDeleteOption: true,
        workGroupConfiguration: {
          publishCloudWatchMetricsEnabled: true,
          // Not enforced: both Athena clients pass `ResultConfiguration`
          // explicitly (derived from ATHENA_SPILL_BUCKET), and enforcing here
          // would override a location the caller chose per statement. This is the
          // fallback for a caller that passes none.
          enforceWorkGroupConfiguration: false,
          resultConfiguration: {
            outputLocation: `s3://${props.storage.athenaSpillBucket.bucketName}/discovery/`,
            // The fallback encrypts with SSE-S3, the spill bucket's own default.
            encryptionConfiguration: { encryptionOption: "SSE_S3" },
          },
        },
      },
    );

    const dbConnectorFn = new lambda.Function(this, "DbConnectorFn", {
      functionName: this.prefixed("sources-db-connector"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "coa_sources.database.pipeline.discovery_handler.handler",
      code: bundlePython({
        srcDirs: [
          // Full src/ tree needed: handler is in database/pipeline/, not api/
          fromRoot("packages/sources/src"),
          Paths.commonLib,
          Paths.smithyGeneratedControlPlanePythonServer,
        ],
        requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
        architecture: "arm64",
      }),
      timeout: cdk.Duration.minutes(15),
      memorySize: 1024,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [
        lambdaSecurityGroup,
        props.network.discoveryOcspSecurityGroup,
      ],
      deadLetterQueue: dbConnectorDlq,
      environment: {
        SOURCES_TABLE: this.sourcesTable.tableName,
        SOURCE_SCAN_JOBS_TABLE: this.sourceScanJobsTable.tableName,
        NAMESPACES_TABLE: namespacesTableName,
        SMUS_DOMAIN_ID: domainId,
        PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
        // BARE prefix — keys the namespace tag this handler re-verifies against the
        // STORED row: the credential secret before the connector reads it, and the
        // Glue database's ownership before it reads the catalog or samples rows.
        // Must equal the prefix in `nsTagKey`, which the IAM conditions are written
        // against: derive the key from a different prefix here and discovery would
        // read a tag nobody writes.
        RESOURCE_TAG_PREFIX: resolveContext(this.node).prefix,
        // Parallel DataZone asset writes per discovery invocation. The scan
        // queue runs one discovery per source at a time, so this is the only
        // concurrency hitting DataZone from discovery.
        DATAZONE_WRITE_PARALLELISM: "10",
        // Guardrail: fail fast above this table count with an actionable
        // message (use schema/table filters) instead of timing out. Sized to
        // what the parallel writer clears within the 15-min Lambda timeout.
        MAX_TABLES_PER_SOURCE: "10000",
        // Enables Athena-based enum-value sampling for Glue-catalog sources
        // (SELECT DISTINCT via Athena → coa:distinctValues). When unset the
        // sampler is a no-op; the JDBC sampling path is unaffected.
        ATHENA_SPILL_BUCKET: props.storage.athenaSpillBucket.bucketName,
        // Pin both Athena clients (athena_statement, athena_sampler) to the
        // deployment's discovery workgroup instead of letting them fall through to
        // `primary`. See the workgroup above for why one deployment-scoped
        // workgroup rather than per namespace.
        ATHENA_WORKGROUP: discoveryWorkgroupName,
        // Two consumers, both needing the `{prefix}-{env}-` form:
        //  - the ExternalId this deployment presents when assuming a customer
        //    datasource-access role (discovery_handler._external_id);
        //  - the Glue namespace-ownership check, which recognises this deployment's
        //    own federated catalogs by the `{sanitizedPrefix}ds_` shape derived from
        //    it. Left unset, the runtime default (`coa-dev-`) would disagree with
        //    `fedResourcePrefix` and our own catalogs would read as third-party.
        RESOURCE_PREFIX: this.prefixed(""),
        // Re-scan backup blob (pre-rescan asset forms + change-set) is written
        // here before a merge overwrites live assets, and read back by the
        // bulk-review worker on approve/reject. Same bucket as the API/worker.
        BUCKET_NAME: sourcesBucket.bucketName,
      },
    });

    // ATHENA_WORKGROUP above is the workgroup's NAME, not a CloudFormation
    // reference, so nothing orders the two. Explicit, or a first scan racing a
    // fresh deploy gets `WorkGroup ... is not found`.
    dbConnectorFn.node.addDependency(discoveryWorkgroup);

    this.sourcesTable.grantReadWriteData(dbConnectorFn);
    this.sourceScanJobsTable.grantReadWriteData(dbConnectorFn);
    // Read-only: the db-connector (discovery/scan pipeline) only reads
    // dataZoneProjectId from namespace records. The sourceCount counter is
    // maintained exclusively by the sources API Lambda, which is granted
    // read-write separately.
    namespacesTable.grantReadData(dbConnectorFn);
    projectAccessRole.grantAssumeRole(dbConnectorFn.role!);

    // Glue catalog access: same-account, deployment region only.
    // Glue resources are region-scoped; cross-region access is not required
    // for federated catalogs and would broaden the blast radius unnecessarily.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "GlueCatalogAccess",
        actions: [
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:GetTable",
          "glue:GetTables",
          "glue:GetPartitions",
          "glue:GetConnection",
          // Nested/federated Glue catalogs (catalogId "account:catalogName")
          // authorize GetDatabase/GetTables against the nested-catalog resource
          // itself, not just its children — without these a federated source
          // fails discovery with AccessDenied on `catalog/<name>`.
          "glue:GetCatalog",
          "glue:GetCatalogs",
          // Reads the `coa:namespace` tag by which a database owner declares
          // which namespaces may catalog it — the authorization this role's
          // otherwise account-wide `database/*` read is checked against before
          // discovery runs. Without it the check fails closed and every native
          // Glue source is refused.
          "glue:GetTags",
        ],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          // The nested-catalog resource federated reads authorize against.
          // Account-wide because catalog names arrive per-source at runtime and
          // are not knowable at synth; mirrors the federation-provisioner and
          // serve grants. Actions stay read-only.
          `arn:aws:glue:${this.region}:${this.account}:catalog/*`,
          `arn:aws:glue:${this.region}:${this.account}:database/*`,
          `arn:aws:glue:${this.region}:${this.account}:table/*/*`,
          `arn:aws:glue:${this.region}:${this.account}:connection/*`,
        ],
      }),
    );
    // Athena enum-value sampling for Glue sources (SELECT DISTINCT → distinctValues).
    // Non-fatal in code, so a denial degrades to "no sample values", not a failure.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "AthenaEnumSampling",
        actions: [
          "athena:StartQueryExecution",
          "athena:GetQueryExecution",
          "athena:GetQueryResults",
          "athena:StopQueryExecution",
          "athena:GetWorkGroup",
        ],
        resources: [
          `arn:aws:athena:${this.region}:${this.account}:workgroup/*`,
        ],
      }),
    );
    // Athena data-catalog resolution for CUSTOM_CONNECTOR (custom connector)
    // sources. Discovery runs `SHOW DATABASES` / `SHOW TABLES` / `DESCRIBE`
    // against the Lambda-backed catalog the sources API registered at source
    // create, and Athena resolves the catalog name → connector ARN through
    // GetDataCatalog. Scoped to the same `{sanitizedPrefix}ds_*` names the
    // registrar derives, so this reaches only catalogs this deployment created.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "CustomConnectorCatalogRead",
        actions: ["athena:GetDataCatalog"],
        resources: [
          `arn:aws:athena:${this.region}:${this.account}:datacatalog/${fedResourcePrefix}*`,
        ],
      }),
    );
    // Invoke a customer-authored Athena federation connector, only when Athena is the
    // caller. The connector lives in the customer's account, so its ARN cannot be
    // enumerated; containment is the condition key plus the customer's own Lambda resource
    // policy. `aws:CalledVia` is populated only on forward access sessions and is
    // multi-valued, hence ForAnyValue; an absent key does not match, so it fails closed.
    // Region-pinned: cross-region connectors are unsupported and rejected at source-create.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "AthenaFederationConnectorInvoke",
        actions: ["lambda:InvokeFunction"],
        // The account MUST stay a wildcard — the connector lives in the customer's
        // — so the ARN cannot scope this. A resource TAG does: Lambda evaluates
        // aws:ResourceTag natively for InvokeFunction, with no per-resource opt-in,
        // so an untagged function is simply unreachable. Preferred over a name
        // convention because a tag cannot be matched by accident.
        resources: [`arn:aws:lambda:${this.region}:*:function:*`],
        conditions: {
          "ForAnyValue:StringEquals": {
            "aws:CalledVia": "athena.amazonaws.com",
          },
          StringEquals: {
            [`aws:ResourceTag/${CONNECTOR_TAG_KEY}`]: CONNECTOR_TAG_VALUE,
          },
        },
      }),
    );
    // Closes the escalation the Allow above would open: `aws:CalledVia` is also satisfied
    // by an Athena UDF (`USING EXTERNAL FUNCTION ... LAMBDA '<arn>'`), which needs only
    // StartQueryExecution plus lambda:InvokeFunction. Without this Deny the Allow reaches
    // every in-region Lambda in this account, including the federation provisioner that
    // holds Lake Formation admin. A same-account Deny (not an `aws:ResourceAccount`
    // exclusion on the Allow) keeps a connector deployed alongside this stack working.
    // Conditioned on `aws:CalledVia` so direct invokes are unaffected.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "DenyAthenaInvokeOfUntaggedFunctions",
        effect: iam.Effect.DENY,
        actions: ["lambda:InvokeFunction"],
        resources: [`arn:aws:lambda:*:${this.account}:function:*`],
        conditions: {
          "ForAnyValue:StringEquals": {
            "aws:CalledVia": "athena.amazonaws.com",
          },
          // StringNotEquals matches an ABSENT key, so an untagged function stays
          // denied — fail-closed, the direction a Deny needs. Same constants as the
          // Allow above, so the two agree by construction.
          //
          // Not a no-op against that Allow: what this still catches is an Athena UDF
          // (`USING EXTERNAL FUNCTION ... LAMBDA '<arn>'`) pointed at any
          // same-account function lacking the tag, the federation provisioner that
          // holds Lake Formation admin included.
          //
          // The residual is one of our own functions ACQUIRING the tag, which CDK's
          // `Tags.of(scope)` propagation makes the realistic path. Closed at build
          // time by infra/test/app-connector-tag.test.ts, which asserts no
          // synthesised resource in this app carries it.
          StringNotEquals: {
            [`aws:ResourceTag/${CONNECTOR_TAG_KEY}`]: CONNECTOR_TAG_VALUE,
          },
        },
      }),
    );
    // Read the custom connector's `<prefix>:namespace` binding tag at scan time.
    // Discovery re-checks that the connector Lambda is tagged for the source's
    // namespace before invoking it (see
    // coa_sources.database.connector_binding). The account MUST stay a wildcard —
    // the connector lives in the customer's — so this is scoped exactly like the
    // invoke grant above; a cross-account connector's owner also allows
    // lambda:ListTags to this role in the function's resource policy. ListTags is
    // read-only and carries no `aws:CalledVia` condition: this role reads the tag
    // directly, not through Athena.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "CustomConnectorBindingTagRead",
        actions: ["lambda:ListTags"],
        resources: [`arn:aws:lambda:${this.region}:*:function:*`],
      }),
    );
    // Lake Formation data access for governed Glue tables (ignored in
    // IAM_ALLOWED_PRINCIPALS accounts).
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "LakeFormationSelectForSampling",
        actions: ["lakeformation:GetDataAccess"],
        resources: ["*"],
      }),
    );
    // Athena writes query results to the shared spill bucket.
    props.storage.athenaSpillBucket.grantReadWrite(dbConnectorFn);
    // Read: Athena reads table data during enum sampling for Glue sources
    // backed by the sources-data bucket. Write: a re-scan writes its pre-rescan
    // backup blob here before merging onto live assets (approve/reject reads it).
    sourcesBucket.grantReadWrite(dbConnectorFn);
    // ── Federation provisioner (JDBC-only, dedicated role) ───────────
    // Isolated from discovery so the Lake Formation data-lake-admin privilege
    // required to create managed federated catalogs lives only on this
    // single-purpose role. Invoked as its own scan-pipeline step; the handler
    // self-gates to JDBC sources and is fully non-fatal.
    const federationProvisionerFn = new lambda.Function(
      this,
      "FederationProvisionerFn",
      {
        functionName: this.prefixed("sources-federation-provisioner"),
        runtime: lambda.Runtime.PYTHON_3_12,
        architecture: lambda.Architecture.ARM_64,
        handler: "coa_sources.database.pipeline.federation_handler.handler",
        code: bundlePython({
          srcDirs: [
            fromRoot("packages/sources/src"),
            Paths.commonLib,
            Paths.smithyGeneratedControlPlanePythonServer,
          ],
          requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
          architecture: "arm64",
        }),
        timeout: cdk.Duration.minutes(5),
        memorySize: 512,
        vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [lambdaSecurityGroup],
        environment: {
          SOURCES_TABLE: this.sourcesTable.tableName,
          // Glue Connections accept one SubnetId, so each federated query lives
          // in a single AZ (multi-AZ resilience is future work).
          CONNECTOR_SECURITY_GROUP_ID:
            props.network.connectorSecurityGroup.securityGroupId,
          CONNECTOR_SUBNET_ID: vpc.selectSubnets({
            subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
          }).subnetIds[0],
          RESOURCE_PREFIX: this.prefixed(""),
          ATHENA_SPILL_BUCKET: props.storage.athenaSpillBucket.bucketName,
          FEDERATED_CATALOG_ROLE_ARN: federatedCatalogRole.roleArn,
          // SSM param holding the consumer query principal (serve runtime role)
          // ARN; resolved at RUNTIME, per request, to grant LF SELECT on the federated
          // catalog. Env-scoped, so it moves together with the deploy-time resolution
          // below and with the policy naming the parameter ARN.
          CONSUMER_QUERY_ROLE_SSM_PARAM: serveRuntimeRoleArnParam,
          // BARE prefix — keys the namespace tag this handler conditions the
          // serve-side secret resource policy on. Same value as `nsTagKey`.
          RESOURCE_TAG_PREFIX: resolveContext(this.node).prefix,
        },
      },
    );
    const fedFnRole = federationProvisionerFn.role!;
    this.sourcesTable.grantReadWriteData(federationProvisionerFn);
    // create_connection validation checks the caller can access the spill bucket.
    props.storage.athenaSpillBucket.grantReadWrite(federationProvisionerFn);

    // Before provisioning, the handler assumes the federated-catalog role and
    // tries to read the credential secret — verifying the managed connector can
    // actually read it (rather than creating a connection that fails silently at
    // query time, e.g. a cross-account secret whose resource policy doesn't yet
    // grant the connector role). Read-only precheck; the catalog role grants no
    // mutating access.
    federatedCatalogRole.grantAssumeRole(fedFnRole);
    federatedCatalogRole.assumeRolePolicy?.addStatements(
      new iam.PolicyStatement({
        actions: ["sts:AssumeRole"],
        principals: [fedFnRole],
      }),
    );

    // Read the custom connector's `<prefix>:namespace` binding tag. The
    // federation step re-checks it before marking a CUSTOM_CONNECTOR source
    // queryable (see coa_sources.database.connector_binding), so this role needs
    // the same read as discovery and the sources API. Account-wildcard and
    // region-pinned, like the discovery invoke/ListTags grants; a cross-account
    // connector's owner allows lambda:ListTags to this role in the function's
    // resource policy.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "CustomConnectorBindingTagRead",
        actions: ["lambda:ListTags"],
        resources: [`arn:aws:lambda:${this.region}:*:function:*`],
      }),
    );
    // Glue Connections — created per source (named {prefix}ds_*).
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "GlueConnectionManagement",
        actions: [
          "glue:CreateConnection",
          "glue:DeleteConnection",
          "glue:GetConnection",
          "glue:UpdateConnection",
          "glue:PassConnection",
        ],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:connection/${fedResourcePrefix}*`,
        ],
      }),
    );
    // Glue federated catalog management — one managed catalog per data source.
    // GetDatabase on nested catalog databases is required for
    // lakeformation:GrantPermissions on provisioned schemas.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "GlueFederatedCatalogManagement",
        actions: [
          "glue:CreateCatalog",
          "glue:DeleteCatalog",
          "glue:GetCatalog",
          "glue:GetDatabase",
        ],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:catalog/${fedResourcePrefix}*`,
          `arn:aws:glue:${this.region}:${this.account}:database/${fedResourcePrefix}*/*`,
        ],
      }),
    );
    // lakeformation:GrantPermissions validates that the GRANTOR can access the
    // Glue resource it's granting — so granting SELECT/DESCRIBE requires
    // glue:GetDatabase/GetTable(s) on the target resource.
    //
    // Two grant paths exist:
    //  1. Federated catalogs (JDBC): catalog name carries the prefix, so the
    //     prefix pattern scopes these reads to our own federated catalogs.
    //  2. Native Glue databases (GLUE_DATABASE): targets AwsDataCatalog, so
    //     the database/* resource pattern must cover all native databases.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "GlueFederatedCatalogRead",
        actions: [
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:GetTable",
          "glue:GetTables",
        ],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:catalog/${fedResourcePrefix}*`,
          `arn:aws:glue:${this.region}:${this.account}:database/${fedResourcePrefix}*`,
          `arn:aws:glue:${this.region}:${this.account}:table/${fedResourcePrefix}*`,
        ],
      }),
    );
    // Native Glue database read — required for lakeformation:GrantPermissions
    // on GLUE_DATABASE (S3/Iceberg) sources in strict-LF accounts. The LF
    // grant API validates that the grantor can read the target database/tables.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "GlueNativeDatabaseRead",
        actions: [
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:GetTable",
          "glue:GetTables",
          // The namespace-ownership tag this role re-checks before granting the
          // SHARED serve runtime role SELECT on a native Glue database. It holds
          // Lake Formation admin, so it verifies rather than assumes.
          "glue:GetTags",
        ],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:database/*`,
          `arn:aws:glue:${this.region}:${this.account}:table/*/*`,
        ],
      }),
    );
    // Lake Formation: register/deregister the connection as a federated
    // resource and grant IAM_ALLOWED_PRINCIPALS on provisioned databases.
    // These do not support resource-level scoping.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "LakeFormationFederation",
        actions: [
          "lakeformation:RegisterResource",
          "lakeformation:DeregisterResource",
          "lakeformation:DescribeResource",
          // Grant the consumer query principal SELECT/DESCRIBE on the federated
          // catalog at provision time. LF grant APIs don't support resource scoping.
          "lakeformation:GrantPermissions",
          // And revoke it when the last source referencing the database is
          // deleted. Revoking needs a Lake Formation data-lake admin, which this
          // role is; the sources API assumes it rather than being one.
          "lakeformation:RevokePermissions",
        ],
        resources: ["*"],
      }),
    );
    // Read the consumer query role ARN (serve runtime role) at provision time
    // to scope the Lake Formation grant to that principal.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "ReadConsumerQueryRoleParam",
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:${this.region}:${this.account}:parameter${serveRuntimeRoleArnParam}`,
        ],
      }),
    );
    // Grant the consumer query principal (runtime role) read access to JDBC
    // source credential secrets via resource-based policy at provision time.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "SecretResourcePolicyForConsumer",
        actions: [
          "secretsmanager:GetResourcePolicy",
          "secretsmanager:PutResourcePolicy",
        ],
        resources: ["arn:aws:secretsmanager:*:*:secret:*"],
        conditions: {
          StringEquals: {
            "aws:ResourceAccount": this.account,
          },
          // The provisioner attaches a resource policy to the customer's
          // credential secret. Without this, that PutResourcePolicy is a write
          // primitive over EVERY in-account secret (a caller could get the
          // provisioner to mutate the policy of a secret it has no business
          // touching). Restrict it to secrets already onboarded to a namespace
          // (carrying a `{prefix}:namespace` tag). ponytail: tag-EXISTS, not an exact
          // match — the provisioner role is shared across namespaces; the exact
          // namespace is enforced by the registration check that gates whether
          // provisioning runs at all, and by the condition the provisioner
          // writes INTO the resource policy (federation_handler).
          Null: {
            [`secretsmanager:ResourceTag/${nsTagKey}`]: "false",
          },
        },
      }),
    );
    // Read the credential secret's TAGS to re-verify the namespace binding on the
    // stored row before the provisioner touches the secret. Metadata only — this
    // role deliberately has no GetSecretValue of its own; the readability precheck
    // reads the secret as the federated-catalog role instead.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "DescribeSecretForNamespaceBinding",
        actions: ["secretsmanager:DescribeSecret"],
        resources: [`arn:aws:secretsmanager:*:${this.account}:secret:*`],
      }),
    );
    // Pass + read the federated-catalog role (Glue connection ROLE_ARN and LF
    // register-resource RoleArn). GetRole is a separate statement — it can't
    // carry the PassedToService condition.
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "PassFederatedCatalogRole",
        actions: ["iam:PassRole"],
        resources: [federatedCatalogRole.roleArn],
        conditions: {
          StringEquals: {
            "iam:PassedToService": [
              "glue.amazonaws.com",
              "lakeformation.amazonaws.com",
            ],
          },
        },
      }),
    );
    fedFnRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "GetFederatedCatalogRole",
        actions: ["iam:GetRole"],
        resources: [federatedCatalogRole.roleArn],
      }),
    );
    // Lake Formation admin requirement: creating a federated catalog from a
    // per-source connection requires DATA_LOCATION_ACCESS on that connection,
    // which only an LF data-lake admin can grant (verified — non-admin
    // self-grant and hybrid-access mode both fail). This dedicated role must be
    // registered as an LF data-lake admin. That is an account-global setting,
    // so it is managed centrally (foundation / LF bootstrap) rather than
    // clobbered from this service stack: add the role ARN below to the Lake
    // Formation DataLakeAdmins.
    const fedRoleArnParam = new ssm.StringParameter(
      this,
      "SsmFederationProvisionerRoleArn",
      {
        parameterName: `${ssmPrefix}/sources/federation-provisioner-role-arn`,
        stringValue: fedFnRole.roleArn,
        description:
          "Role that must be a Lake Formation data-lake admin to provision federated catalogs",
      },
    );
    // Register the federation provisioner role as an LF data-lake admin
    // non-destructively (read current admins → append → write), instead of the
    // declarative CfnDataLakeSettings which would overwrite existing admins.
    // No bootstrap step on any account: PutDataLakeSettings is authorized by the
    // IAM action, which the custom resource's Lambda role is granted, not by that
    // role's own DataLakeAdmins membership. See LakeFormationAdmin.
    const lfAdmin = new LakeFormationAdmin(
      this,
      "FederationProvisionerLfAdmin",
      {
        roleArnSsmParameterName: `${ssmPrefix}/sources/federation-provisioner-role-arn`,
        roleArn: fedFnRole.roleArn,
      },
    );
    lfAdmin.node.addDependency(fedRoleArnParam);

    // ── Strict-LF self-heal for the discovery connector ──────────────
    // The discovery connector is intentionally NOT a Lake Formation admin
    // (least privilege). In strict-LF accounts its Glue reads are denied until
    // it holds an LF DESCRIBE grant. To self-heal without a separate pipeline
    // step, the connector transiently assumes the LF-admin *grantor* (the
    // federation provisioner role) and grants itself DESCRIBE on the target DB,
    // then retries. The assume is scoped to this single role; the connector
    // gains no standing LF-admin privilege. Cross-account catalogs (where the
    // grantor isn't an admin) fall back to an actionable onboarding error.
    dbConnectorFn.addEnvironment("LF_GRANTOR_ROLE_ARN", fedFnRole.roleArn);

    // Serve runtime role ARN — the consumer query principal that needs SELECT
    // grants on LF-governed tables. Resolved at RUNTIME from SSM (written by
    // ServeStack), like the federation provisioner does, so this stack does not
    // have to wait for ServeStack at deploy time.
    dbConnectorFn.addEnvironment(
      "CONSUMER_QUERY_ROLE_SSM_PARAM",
      serveRuntimeRoleArnParam,
    );
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ReadConsumerQueryRoleArn",
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:${this.region}:${this.account}:parameter${serveRuntimeRoleArnParam}`,
        ],
      }),
    );
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "AssumeLfGrantorForSelfHeal",
        actions: ["sts:AssumeRole"],
        resources: [fedFnRole.roleArn],
      }),
    );
    const fedRoleForTrust = fedFnRole as iam.Role;
    fedRoleForTrust.assumeRolePolicy?.addStatements(
      new iam.PolicyStatement({
        actions: ["sts:AssumeRole"],
        principals: [dbConnectorFn.role!],
      }),
    );
    // Secrets Manager: credential secrets provided at source creation time. The tag
    // condition below governs every in-account secret, including `{prefix}datasource-*`.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "SecretsManagerCustomerProvided",
        actions: ["secretsmanager:GetSecretValue"],
        resources: [`arn:aws:secretsmanager:*:*:secret:*`],
        conditions: {
          StringEquals: {
            "aws:ResourceAccount": this.account,
          },
          // An in-account credential secret must carry a `{prefix}:namespace`
          // tag. This shrinks the discovery role's reach from every in-account
          // secret to only those onboarded to a namespace, so a code path that
          // bypasses the registration check still can't read an arbitrary
          // account secret (e.g. another service's DB master secret).
          // ponytail: this is tag-EXISTS, not an exact namespace match — the
          // discovery Lambda uses one shared execution role with no per-request
          // namespace identity. The exact match is enforced at registration
          // (database_routes) and on the serve-side resource policy. Upgrade
          // path: session-tag the execution identity per scan and switch to
          // `secretsmanager:ResourceTag/{prefix}:namespace == ${aws:PrincipalTag/{prefix}:namespace}`.
          Null: {
            [`secretsmanager:ResourceTag/${nsTagKey}`]: "false",
          },
        },
      }),
    );
    // Read the credential secret's TAGS to re-verify the namespace binding at
    // scan time, before the connector fetches the secret VALUE. Metadata only —
    // deliberately not GetSecretValue, which the statement above governs.
    dbConnectorFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "DescribeSecretForNamespaceBinding",
        actions: ["secretsmanager:DescribeSecret"],
        resources: [`arn:aws:secretsmanager:*:${this.account}:secret:*`],
      }),
    );
    // STS: assume Context Ontology Accelerator-managed roles + customer-provided
    // cross-account roles. Shape (and the reasons for it) in
    // `assumeDatasourceAccessRoleStatement`; the enrichment task and the sources
    // API hold the identical grant.
    dbConnectorFn.addToRolePolicy(
      this.assumeDatasourceAccessRoleStatement("AssumeRoleCoaManaged"),
    );

    // ── Enrichment Agent ECS Task ────────────────────────────────────
    const dbEnrichmentCluster = new ecs.Cluster(this, "DbEnrichmentCluster", {
      clusterName: this.prefixed("sources-db-enrichment-cluster"),
      vpc,
    });

    const dbEnrichmentLogGroup = new logs.LogGroup(
      this,
      "DbEnrichmentLogGroup",
      {
        logGroupName: `/ecs/${this.prefixed("sources-db-enrichment-agent")}`,
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy:
          this.envName === "prod"
            ? cdk.RemovalPolicy.RETAIN
            : cdk.RemovalPolicy.DESTROY,
      },
    );

    const dbEnrichmentTaskDef = new ecs.FargateTaskDefinition(
      this,
      "DbEnrichmentTaskDef",
      {
        family: this.prefixed("sources-db-enrichment-agent"),
        cpu: 2048,
        memoryLimitMiB: 8192,
      },
    );
    grantGuardDutyAgentPull(dbEnrichmentTaskDef);

    const dbEnrichmentImageUri = this.node.tryGetContext(
      "sources_db_enrichment_image_uri",
    ) as string | undefined;
    const dbEnrichmentBuildArgs = resolvePreferIpv4BuildArgs(
      this,
      dbEnrichmentImageUri && ecrRepo
        ? "sources_db_enrichment_image_uri"
        : undefined,
    );
    const dbEnrichmentImage =
      dbEnrichmentImageUri && ecrRepo
        ? ecs.ContainerImage.fromEcrRepository(
            ecrRepo,
            dbEnrichmentImageUri.split(":").pop() || "latest",
          )
        : ecs.ContainerImage.fromAsset(Paths.root, {
            file: "packages/sources/database/enrichment/Dockerfile",
            // Pin to amd64: the task def is x86_64, and an arm64 build host would otherwise
            // produce an image that fails with "exec format error".
            platform: Platform.LINUX_AMD64,
            buildArgs: dbEnrichmentBuildArgs,
          });

    dbEnrichmentTaskDef.addContainer("DbEnrichmentContainer", {
      containerName: this.prefixed("sources-db-enrichment-agent"),
      image: dbEnrichmentImage,
      environment: {
        SOURCES_TABLE: this.sourcesTable.tableName,
        SOURCE_SCAN_JOBS_TABLE: this.sourceScanJobsTable.tableName,
        NAMESPACES_TABLE: namespacesTableName,
        SMUS_DOMAIN_ID: domainId,
        PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
        // ECS does not inject a region into task containers, so without this
        // resolve_region() falls back to us-east-1 and every Bedrock call —
        // including ApplyGuardrail — targets the wrong region. In a non-us-east-1
        // deployment ApplyGuardrail is then DENIED by the region-scoped IAM
        // policy below and screening fails open. Guardrail metrics would also
        // land in the wrong region's namespace.
        AWS_DEFAULT_REGION: cdk.Aws.REGION,
        BEDROCK_REGION: cdk.Aws.REGION,
        // Without this the enrichment task's Bedrock calls run UNGUARDED —
        // table_enricher._resolve_guardrail_id() reads this param name to look
        // up the guardrail id. Same param the ontology task reads (#111 AC5).
        ...(guardrails && {
          GUARDRAIL_SSM_PARAM: `${ssmPrefix}/bedrock/retrieval-guardrail-id`,
        }),
        // Model for table enrichment. The container previously set NO model id,
        // so the shared BedrockClient default (a `us.` profile) always won and
        // enrichment was unreachable from a non-US deploy (#94).
        BEDROCK_CHAT_MODEL_ID: chatModelId,
      },
      logging: ecs.LogDrivers.awsLogs({
        streamPrefix: "sources-db-enrichment",
        logGroup: dbEnrichmentLogGroup,
      }),
    });

    this.sourcesTable.grantReadWriteData(dbEnrichmentTaskDef.taskRole);
    this.sourceScanJobsTable.grantReadWriteData(dbEnrichmentTaskDef.taskRole);
    namespacesTable.grantReadData(dbEnrichmentTaskDef.taskRole);
    projectAccessRole.grantAssumeRole(dbEnrichmentTaskDef.taskRole);

    dbEnrichmentTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["bedrock:InvokeModel"],
        resources: [
          `arn:aws:bedrock:*::foundation-model/*`,
          `arn:aws:bedrock:*:${this.account}:inference-profile/*`,
        ],
      }),
    );
    // Guardrail enforcement on enrichment prompts, plus the SSM read that
    // resolves the guardrail id from GUARDRAIL_SSM_PARAM above (#111 AC6).
    if (guardrails) {
      dbEnrichmentTaskDef.taskRole.addToPrincipalPolicy(
        new iam.PolicyStatement({
          actions: ["bedrock:ApplyGuardrail"],
          resources: [
            `arn:aws:bedrock:${this.region}:${this.account}:guardrail/*`,
            ...guardrailProfileResources(this),
          ],
        }),
      );
      dbEnrichmentTaskDef.taskRole.addToPrincipalPolicy(
        new iam.PolicyStatement({
          actions: ["ssm:GetParameter"],
          resources: [
            `arn:aws:ssm:${this.region}:${this.account}:parameter${ssmPrefix}/bedrock/retrieval-guardrail-id`,
          ],
        }),
      );
    }
    // Guardrail decision metrics (#111 AC10) go out via PutMetricData, matching
    // how this task publishes its other custom metrics, so it needs the grant.
    dbEnrichmentTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
        conditions: {
          StringEquals: { "cloudwatch:namespace": "COA/Guardrails" },
        },
      }),
    );
    // Same namespace-tag requirement as the discovery role: an in-account
    // credential secret is only readable once it has been onboarded to a
    // namespace. This role reaches source credentials through the same JDBC
    // connector code, so leaving it unconditioned would have kept an untagged
    // read path open on a role that is easy to overlook.
    dbEnrichmentTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "ReadNamespaceBoundCredentialSecret",
        actions: ["secretsmanager:GetSecretValue"],
        resources: [
          `arn:aws:secretsmanager:${this.region}:${this.account}:secret:${this.prefixed("datasource-")}*`,
        ],
        conditions: {
          Null: { [`secretsmanager:ResourceTag/${nsTagKey}`]: "false" },
        },
      }),
    );
    // Same grant as the discovery role — the enrichment task reaches source
    // credentials through the same connector code.
    dbEnrichmentTaskDef.taskRole.addToPrincipalPolicy(
      this.assumeDatasourceAccessRoleStatement("AssumeRoleCustomerProvided"),
    );
    dbEnrichmentTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "EnrichmentGlueCatalogAccess",
        actions: [
          "glue:GetTable",
          "glue:GetTables",
          "glue:GetDatabase",
          "glue:GetConnection",
          // Nested/federated catalogs authorize against the catalog resource
          // itself — same gap as discovery.
          "glue:GetCatalog",
          "glue:GetCatalogs",
        ],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:catalog/*`,
          `arn:aws:glue:${this.region}:${this.account}:database/*`,
          `arn:aws:glue:${this.region}:${this.account}:table/*/*`,
          `arn:aws:glue:${this.region}:${this.account}:connection/*`,
        ],
      }),
    );

    // ── Database Scan Pipeline Step Functions ────────────────────────
    // Scan job status updates go to source-scan-jobs table
    // PK = SRC#{sourceId}  (passed as scanJobPK from the trigger Lambda)
    // SK = scanJobSK       (ISO timestamp, passed from the trigger Lambda)
    const makeDbStatusUpdate = (
      stepId: string,
      status: string,
    ): tasks.DynamoUpdateItem =>
      new tasks.DynamoUpdateItem(this, stepId, {
        table: this.sourceScanJobsTable,
        key: {
          PK: tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$.scanJobPK"),
          ),
          SK: tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$.scanJobSK"),
          ),
        },
        updateExpression: "SET #s = :s, #u = :u",
        expressionAttributeNames: { "#s": "status", "#u": "updatedAt" },
        expressionAttributeValues: {
          ":s": tasks.DynamoAttributeValue.fromString(status),
          ":u": tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$$.State.EnteredTime"),
          ),
        },
        resultPath: sfn.JsonPath.DISCARD,
      });

    // Source record status update goes to sources table
    // PK = NS#{namespaceId}, SK = SRC#{sourceId}
    // datasourceId arrives as "DS#<uuid>" — strip the prefix to get the bare sourceId.
    //
    // Only while the row exists (a deleted source is not recreated) and no newer
    // run has recorded itself in currentScanJobId; same expression as SCAN_RUN_FENCE
    // in coa_sources/database/scan_run.py. A failed condition is caught below, so the
    // execution still ends in DbScanFailed without writing the source.
    const dbUpdateSourceScanFailed = new tasks.DynamoUpdateItem(
      this,
      "DbUpdateSourceStatusScanFailed",
      {
        table: this.sourcesTable,
        key: {
          PK: tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.format(
              "NS#{}",
              sfn.JsonPath.stringAt("$.namespaceId"),
            ),
          ),
          SK: tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.format("SRC#{}", sfn.JsonPath.stringAt("$.sourceId")),
          ),
        },
        updateExpression: "SET #s = :s, #u = :u, #l = :l",
        conditionExpression:
          "attribute_exists(PK) AND (attribute_not_exists(#run) OR #run <= :run)",
        expressionAttributeNames: {
          "#s": "status",
          "#u": "updatedAt",
          "#l": "lastScanJobId",
          "#run": "currentScanJobId",
        },
        expressionAttributeValues: {
          ":s": tasks.DynamoAttributeValue.fromString("SCAN_FAILED"),
          ":u": tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$$.State.EnteredTime"),
          ),
          ":l": tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$.scanJobSK"),
          ),
          ":run": tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$.scanJobSK"),
          ),
        },
        resultPath: sfn.JsonPath.DISCARD,
      },
    );

    const dbUpdateDiscovering = makeDbStatusUpdate(
      "DbUpdateStatusDiscovering",
      "DISCOVERING",
    );
    const dbUpdateEnriching = makeDbStatusUpdate(
      "DbUpdateStatusEnriching",
      "ENRICHING",
    );
    const dbUpdateCompleted = makeDbStatusUpdate(
      "DbUpdateStatusCompleted",
      "COMPLETED",
    );
    const dbUpdateFailed = makeDbStatusUpdate("DbUpdateStatusFailed", "FAILED");
    const dbFailState = new sfn.Fail(this, "DbScanFailed", {
      cause: "Scan pipeline failed",
      error: "ScanError",
    });
    // Error chain: mark scan job FAILED + mark source SCAN_FAILED, then enter terminal Fail state.
    // This ensures the source status is always updated even when the ECS task is killed externally
    // (OOM, Fargate preemption, timeout) and the Python exception handler never runs.
    dbUpdateSourceScanFailed.addCatch(dbFailState, {
      errors: ["DynamoDB.ConditionalCheckFailedException"],
      resultPath: "$.sourceStatusSkipped",
    });
    const dbErrorChain = dbUpdateFailed
      .next(dbUpdateSourceScanFailed)
      .next(dbFailState);

    const dbDiscoveryTask = new tasks.LambdaInvoke(this, "DbDiscovery", {
      lambdaFunction: dbConnectorFn,
      resultPath: "$.discoveryResult",
      retryOnServiceExceptions: false,
    });
    dbDiscoveryTask.addRetry({
      // Retry only failures a re-run can fix: our transient classification plus
      // Lambda infra faults. PermanentScanError (bad config, denied auth, missing
      // source, unsupported type) is absent, so it falls straight through to the
      // SCAN_FAILED catch instead of burning 3 retries (~15s). AWS Lambda reports
      // the raised exception's class name as the Step Functions error name.
      errors: [
        "TransientScanError",
        "Lambda.ServiceException",
        "Lambda.AWSLambdaException",
        "Lambda.SdkClientException",
        "Lambda.TooManyRequestsException",
      ],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(5),
    });
    dbDiscoveryTask.addCatch(dbErrorChain, { resultPath: "$.error" });

    // Federation provisioning (JDBC-only, self-gating). A failure marks the
    // scan FAILED and the source SCAN_FAILED via the shared error chain — a
    // source that isn't queryable is not a successful scan, so we fail loudly
    // rather than silently completing. Legitimate no-ops (non-JDBC / incomplete
    // config) return success from the handler and are not treated as failures.
    const dbFederationTask = new tasks.LambdaInvoke(this, "DbFederation", {
      lambdaFunction: federationProvisionerFn,
      resultPath: "$.federationResult",
    });
    dbFederationTask.addRetry({
      maxAttempts: 2,
      backoffRate: 2,
      interval: cdk.Duration.seconds(5),
    });
    dbFederationTask.addCatch(dbErrorChain, { resultPath: "$.error" });

    // Enrichment deadline, configurable via CDK context so a genuinely
    // large source can be given more headroom at deploy time without a code
    // change. `dbScanEnrichmentTimeoutMinutes` sets the CATCHABLE per-task
    // timeout; the state-machine timeout (below) is this + 2 min so the
    // catchable States.Timeout always fires first and routes to SCAN_FAILED.
    // Default 120 min ≈ the measured ~35s/table × ceil(tables/10) throughput
    // (MAX_WORKERS=10) for a ~2,000-table source; NOT sized to any one dataset.
    const enrichmentTimeoutMinutesRaw: unknown = this.node.tryGetContext(
      "dbScanEnrichmentTimeoutMinutes",
    );
    const enrichmentTimeoutMinutes = Number(enrichmentTimeoutMinutesRaw ?? 120);
    if (
      !Number.isFinite(enrichmentTimeoutMinutes) ||
      enrichmentTimeoutMinutes <= 0
    ) {
      throw new Error(
        `dbScanEnrichmentTimeoutMinutes must be a positive number, got: ${String(enrichmentTimeoutMinutesRaw)}`,
      );
    }

    const dbEnrichmentTask = new tasks.EcsRunTask(this, "DbEnrichment", {
      integrationPattern: sfn.IntegrationPattern.RUN_JOB,
      cluster: dbEnrichmentCluster,
      taskDefinition: dbEnrichmentTaskDef,
      launchTarget: new tasks.EcsFargateLaunchTarget({
        platformVersion: ecs.FargatePlatformVersion.LATEST,
      }),
      subnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [ecsSecurityGroup],
      containerOverrides: [
        {
          containerDefinition: dbEnrichmentTaskDef.defaultContainer!,
          environment: [
            {
              name: "DATASOURCE_ID",
              value: sfn.JsonPath.stringAt("$.datasourceId"),
            },
            {
              name: "SCAN_JOB_ID",
              value: sfn.JsonPath.stringAt("$.scanJobId"),
            },
            {
              name: "SCAN_JOB_SK",
              value: sfn.JsonPath.stringAt("$.scanJobSK"),
            },
            {
              name: "NAMESPACE_ID",
              value: sfn.JsonPath.stringAt("$.namespaceId"),
            },
            // Namespace-language snapshot resolved by the Sources API when the
            // scan was triggered (always present via the trigger). Enrichment
            // uses it as-is and never re-reads the namespace, so a retried task
            // keeps the language its job started with.
            {
              name: "NAMESPACE_LANGUAGE",
              value: sfn.JsonPath.stringAt("$.namespaceLanguage"),
            },
            { name: "SCAN_TYPE", value: sfn.JsonPath.stringAt("$.scanType") },
            // Re-scan marker (string "true"/"false", always present in the
            // execution input via the trigger). Routes the terminal source
            // status to RESCAN_REVIEW when a re-scan of an approved source
            // completes, instead of PENDING_REVIEW.
            { name: "IS_RESCAN", value: sfn.JsonPath.stringAt("$.isRescan") },
            // No-drift signal from discovery (string "true"/"false", always
            // present in its result). When a re-scan reports "false" — no drift
            // and no carried-forward orphaned tables — enrichment returns the
            // source straight to APPROVED instead of parking it in RESCAN_REVIEW.
            {
              name: "RESCAN_REVIEW_NEEDED",
              // DbDiscovery is a LambdaInvoke without payloadResponseOnly, so its
              // result at $.discoveryResult is the full Lambda envelope
              // ({Payload, ExecutedVersion, SdkHttpMetadata, ...}). reviewNeeded
              // lives under .Payload — reading it directly off $.discoveryResult
              // raises a runtime "JSONPath could not be found" and fails the scan.
              value: sfn.JsonPath.stringAt(
                "$.discoveryResult.Payload.reviewNeeded",
              ),
            },
          ],
        },
      ],
      resultPath: "$.enrichmentResult",
      // CATCHABLE per-task deadline. The state-machine `timeout` (below) fires
      // as `ExecutionTimedOut`, which no state can `.addCatch()` — so an
      // enrichment run that outlives it strands the source in ENRICHING with
      // no terminal-status write, leaving it undeletable/un-rescannable.
      // A `taskTimeout` instead raises a catchable
      // `States.Timeout` that the `addCatch(dbErrorChain)` below routes to
      // SCAN_FAILED, and Step Functions stops the ECS task. Kept below the
      // state-machine timeout so this catchable path always fires first.
      taskTimeout: sfn.Timeout.duration(
        cdk.Duration.minutes(enrichmentTimeoutMinutes),
      ),
    });
    dbEnrichmentTask.addRetry({
      errors: ["ECS.ServiceException", "ECS.AmazonECSException"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(30),
    });
    dbEnrichmentTask.addCatch(dbErrorChain, { resultPath: "$.error" });

    const dbScanStateMachine = new sfn.StateMachine(
      this,
      "DbScanStateMachine",
      {
        stateMachineName: this.prefixed("sources-db-scan-pipeline"),
        definitionBody: sfn.DefinitionBody.fromChainable(
          dbUpdateDiscovering
            // Discovery runs first and validates the connection (fail-fast on a
            // bad source before any federated resource is provisioned). Federation
            // then provisions the catalog + grants LF.
            .next(dbDiscoveryTask)
            .next(dbFederationTask)
            .next(dbUpdateEnriching)
            .next(dbEnrichmentTask)
            .next(dbUpdateCompleted),
        ),
        // 2 min above the enrichment taskTimeout so the catchable
        // States.Timeout on DbEnrichment fires first (→ SCAN_FAILED via
        // dbErrorChain). This outer ceiling only backstops paths the reaper
        // covers (execution-level abort/timeout with no catchable error).
        timeout: cdk.Duration.minutes(enrichmentTimeoutMinutes + 2),
      },
    );

    // ── Db-scan reaper (terminal-status safety net) ────────────
    //
    // The in-machine dbErrorChain → SCAN_FAILED only fires on CATCHABLE task
    // errors. An execution-level abort — the state-machine `timeout` above
    // firing as `ExecutionTimedOut`, an operator `StopExecution` (ABORTED), or
    // a `FAILED` execution no state caught — is NOT catchable in-machine, so it
    // strands the source in an active status (SCANNING/ENRICHING) with no
    // terminal-status write, leaving it undeletable/un-rescannable.
    //
    // This EventBridge rule fires the reaper on those terminal execution
    // statuses and guarantees the terminal-status write. The reaper is
    // idempotent: it no-ops unless the source is still in an active status, so
    // it is safe if the in-machine write already ran (both fired) or on
    // redelivery.
    const dbScanReaperFn = new lambda.Function(this, "DbScanReaperFn", {
      functionName: this.prefixed("sources-db-scan-reaper"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "coa_sources.database.pipeline.reaper_handler.handler",
      code: bundlePython({
        srcDirs: [
          // Full src/ tree needed: handler is in database/pipeline/, not api/
          fromRoot("packages/sources/src"),
          Paths.commonLib,
          Paths.smithyGeneratedControlPlanePythonServer,
        ],
        requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
        architecture: "arm64",
      }),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSecurityGroup],
      environment: {
        SOURCES_TABLE: this.sourcesTable.tableName,
      },
    });
    this.sourcesTable.grantReadWriteData(dbScanReaperFn);

    // A reaper event that is lost leaves a source stuck in an active status
    // and, for a document ingestion, leaks its admission slot. EventBridge
    // invokes the reaper asynchronously, so an event can be lost in two places,
    // and both end in this queue:
    // - Once Lambda accepts the event, an error the reaper raises is retried by
    //   Lambda and then sent to the function's on-failure destination.
    // - A failure to invoke the reaper at all is retried by EventBridge (up to
    //   24 hours by default) and then sent to the rule target's dead-letter
    //   queue.
    const reaperFailureQueue = new sqs.Queue(this, "ReaperFailureQueue", {
      queueName: this.prefixed("sources-reaper-failures"),
      retentionPeriod: cdk.Duration.days(14),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });
    dbScanReaperFn.configureAsyncInvoke({
      onFailure: new lambdaDestinations.SqsDestination(reaperFailureQueue),
      retryAttempts: 2,
      maxEventAge: cdk.Duration.hours(6),
    });

    new events.Rule(this, "DbScanReaperRule", {
      eventPattern: {
        source: ["aws.states"],
        detailType: ["Step Functions Execution Status Change"],
        detail: {
          stateMachineArn: [dbScanStateMachine.stateMachineArn],
          status: ["TIMED_OUT", "ABORTED", "FAILED"],
        },
      },
      targets: [
        new targets.LambdaFunction(dbScanReaperFn, {
          deadLetterQueue: reaperFailureQueue,
        }),
      ],
    });

    // ── Database Scan Queue + Trigger Lambda ─────────────────────────
    const dbScanDlq = new sqs.Queue(this, "DbScanDLQ", {
      queueName: this.prefixed("sources-db-scan-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });
    const dbScanQueue = new sqs.Queue(this, "DbScanQueue", {
      queueName: this.prefixed("sources-db-scan-queue"),
      visibilityTimeout: cdk.Duration.seconds(90),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      deadLetterQueue: { maxReceiveCount: 3, queue: dbScanDlq },
    });

    const dbTriggerFn = new lambda.Function(this, "DbScanTriggerFn", {
      functionName: this.prefixed("sources-db-scan-trigger"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(Paths.sourcesDatabaseTrigger),
      environment: { STATE_MACHINE_ARN: dbScanStateMachine.stateMachineArn },
      timeout: cdk.Duration.seconds(30),
      memorySize: 128,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSecurityGroup],
    });
    dbScanStateMachine.grantStartExecution(dbTriggerFn);
    dbTriggerFn.addEventSource(
      new lambdaEventSources.SqsEventSource(dbScanQueue, {
        batchSize: 1,
        maxConcurrency: 5,
      }),
    );

    // ── Graph-verify Queue + Lambda (RDF_SPARQL reachability) ────────
    //
    // A graph source has no schema to scan. Create and re-scan enqueue here
    // instead of on the db-scan queue, and this Lambda runs the reachability
    // probe chosen by the source's configuration.store (Neptune:
    // neptunedata GetEngineStatus over SigV4), then flips the source to
    // APPROVED/queryable or SCAN_FAILED. One queue and one Lambda serve every
    // SPARQL engine — a new engine is a new probe in the handler.
    const sparqlSourceEgressSecurityGroup =
      props.network.sparqlSourceEgressSecurityGroup;
    const graphVerifyDlq = new sqs.Queue(this, "GraphVerifyDLQ", {
      queueName: this.prefixed("sources-graph-verify-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });
    // Verify records its last attempt rather than raising, so a source is never left REGISTERED by the DLQ.
    const graphVerifyMaxReceives = 3;
    const graphVerifyQueue = new sqs.Queue(this, "GraphVerifyQueue", {
      queueName: this.prefixed("sources-graph-verify-queue"),
      // Above the Lambda timeout, so a message stays invisible until the verify
      // has either recorded its result or failed.
      visibilityTimeout: cdk.Duration.seconds(90),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      deadLetterQueue: {
        maxReceiveCount: graphVerifyMaxReceives,
        queue: graphVerifyDlq,
      },
    });
    const graphVerifyFn = new lambda.Function(this, "GraphVerifyFn", {
      functionName: this.prefixed("sources-graph-verify"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "coa_sources.database.graph_verify.handler.handler",
      code: bundlePython({
        srcDirs: [fromRoot("packages/sources/src"), Paths.commonLib],
        requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
        architecture: "arm64",
      }),
      // The probe itself is capped at GRAPH_VERIFY_TIMEOUT_S (8s default).
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSecurityGroup, sparqlSourceEgressSecurityGroup],
      environment: {
        SOURCES_TABLE: this.sourcesTable.tableName,
        SOURCE_SCAN_JOBS_TABLE: this.sourceScanJobsTable.tableName,
        // The platform catalog cluster: it holds every namespace's ontology, so
        // verify refuses its endpoints (and approves nothing without it).
        // The storage stack's fixed `dbClusterIdentifier`: a name, not an import.
        PLATFORM_NEPTUNE_CLUSTER_ID: this.prefixed("neptune"),
        GRAPH_VERIFY_MAX_RECEIVES: String(graphVerifyMaxReceives),
      },
    });
    // Reads the source record; writes its status/queryable/errorMessage.
    this.sourcesTable.grantReadWriteData(graphVerifyFn);
    // Closes the Scan History row the API opened.
    this.sourceScanJobsTable.grantReadWriteData(graphVerifyFn);
    // GetEngineStatus is the whole probe: no data read, write or delete. It reaches
    // each cluster graph_source_neptune_clusters names, in this
    // account and region: the verify refuses a source that signs for another region
    // before it sends anything. Not the platform cluster, whose endpoints the verify
    // always refuses before probing. Cross-account Neptune is out of scope.
    const probedClusterArns = [
      ...graphSourceNeptuneClusterArns(
        this,
        cdk.Aws.REGION,
        cdk.Aws.ACCOUNT_ID,
      ),
    ];
    if (probedClusterArns.length > 0) {
      graphVerifyFn.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "GraphVerifyNeptuneEngineStatus",
          actions: ["neptune-db:GetEngineStatus"],
          resources: probedClusterArns,
        }),
      );
    }
    // Before it probes, the verify lists this account's Neptune clusters in its
    // region and probes only one of their endpoints. Custom endpoints are listed
    // only by DescribeDBClusterEndpoints.
    graphVerifyFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "GraphVerifyListAccountNeptuneClusters",
        actions: ["rds:DescribeDBClusterEndpoints", "rds:DescribeDBClusters"],
        resources: [
          `arn:${cdk.Aws.PARTITION}:rds:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:cluster:*`,
          `arn:${cdk.Aws.PARTITION}:rds:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:cluster-endpoint:*`,
        ],
      }),
    );
    graphVerifyFn.addEventSource(
      new lambdaEventSources.SqsEventSource(graphVerifyQueue, {
        batchSize: 1,
        maxConcurrency: 5,
      }),
    );
    const graphVerify = {
      fn: graphVerifyFn,
      queue: graphVerifyQueue,
      dlq: graphVerifyDlq,
    };

    // ── Bulk Review Queue + Worker Lambda ────────────────────────────
    //
    // Async pipeline for ApproveSource / RejectSource. The API Lambda
    // does the conditional status transition + SQS enqueue and returns
    // 202; this worker performs the actual DataZone asset revisions for
    // every PENDING table/column on the source.
    //
    // Visibility timeout = 6 minutes — slightly above the worker
    // Lambda's 5-minute timeout to ensure the message is invisible
    // until the worker has either succeeded or failed.
    //
    // DLQ after 3 receives — repeated worker failures land here for
    // operator inspection. The CloudWatch alarm below pages on any
    // message reaching the DLQ.
    const bulkReviewDlq = new sqs.Queue(this, "BulkReviewDLQ", {
      queueName: this.prefixed("sources-bulk-review-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });
    // The worker gets this count too, so its last delivery marks the source failed before SQS dead-letters it.
    const bulkReviewMaxReceives = 3;
    const bulkReviewQueue = new sqs.Queue(this, "BulkReviewQueue", {
      queueName: this.prefixed("sources-bulk-review-queue"),
      visibilityTimeout: cdk.Duration.minutes(6),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      deadLetterQueue: {
        maxReceiveCount: bulkReviewMaxReceives,
        queue: bulkReviewDlq,
      },
    });

    const bulkReviewWorkerFn = new lambda.Function(this, "BulkReviewWorkerFn", {
      functionName: this.prefixed("sources-bulk-review-worker"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "index.handler",
      // The shim lives in packages/sources/database/bulk_review_worker
      // and delegates to the testable logic module under
      // packages/sources/src/coa_sources/database/bulk_review/worker.py.
      // We bundle the full src/ tree + common + smithy generated server
      // because the worker imports both review_logic (common) and the
      // domain models (smithy generated).
      code: bundlePython({
        srcDirs: [
          fromRoot("packages/sources/database/bulk_review_worker"),
          fromRoot("packages/sources/src"),
          Paths.commonLib,
          Paths.smithyGeneratedControlPlanePythonServer,
        ],
        requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
        architecture: "arm64",
      }),
      timeout: cdk.Duration.minutes(5),
      memorySize: 512,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSecurityGroup],
      environment: {
        SOURCES_TABLE: this.sourcesTable.tableName,
        // Scan-history store — the worker appends a REVIEW audit row here on
        // each terminal approve/reject so the console shows real history.
        SOURCE_SCAN_JOBS_TABLE: this.sourceScanJobsTable.tableName,
        NAMESPACES_TABLE: namespacesTableName,
        SMUS_DOMAIN_ID: domainId,
        PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
        // Parallel revision writes per worker invocation. Tunable per env.
        BULK_REVIEW_PARALLELISM: "10",
        BULK_REVIEW_MAX_RECEIVE_COUNT: String(bulkReviewMaxReceives),
        // Self-continuation: a source larger than one invocation can process
        // is paged by re-enqueuing to this same queue with a nextToken. Every
        // table is eventually approved with no silent drop.
        REVIEW_QUEUE_URL: bulkReviewQueue.queueUrl,
        // Re-scan finalize: the worker reads the pre-rescan backup blob to
        // delete removed items (approve) or restore the pre-rescan state
        // (reject). Same bucket discovery wrote the backup to.
        BUCKET_NAME: sourcesBucket.bucketName,
      },
    });

    // SQS event source — one message per invocation. The worker is
    // idempotent (verifies source is still in the matching transient
    // state before doing anything) so SQS redelivery is safe.
    bulkReviewWorkerFn.addEventSource(
      new lambdaEventSources.SqsEventSource(bulkReviewQueue, {
        batchSize: 1,
        // Cap concurrent bulk reviews per environment. Each invocation
        // can fan out to many parallel DataZone calls; capping concurrency
        // here protects DataZone account-wide rate limits.
        maxConcurrency: 5,
      }),
    );

    this.sourcesTable.grantReadWriteData(bulkReviewWorkerFn);
    // Append a REVIEW audit row to the scan-jobs table on each terminal
    // approve/reject so the console's Scan History tab shows real events.
    this.sourceScanJobsTable.grantReadWriteData(bulkReviewWorkerFn);
    namespacesTable.grantReadData(bulkReviewWorkerFn);
    projectAccessRole.grantAssumeRole(bulkReviewWorkerFn.role!);
    // Self-continuation: the worker re-enqueues to its own queue to page a
    // large source across invocations.
    bulkReviewQueue.grantSendMessages(bulkReviewWorkerFn);
    // Re-scan finalize reads/writes the pre-rescan backup blob (delete removed
    // on approve; restore modified + delete added on reject).
    sourcesBucket.grantReadWrite(bulkReviewWorkerFn);

    // The API Lambda needs to push to the bulk review queue.
    // (Granted later, after sourcesApiFn is constructed.)

    // Source Deletion Worker — unbounded teardown off the request path
    // A database source's teardown includes one DataZone delete_asset per
    // discovered table, so it scales with source size and cannot fit the
    // 30-second sources-api timeout. The API does the bounded part (catalog /
    // federation deregistration, whose only handle is the row), flips the source
    // to DELETING and enqueues here; this worker deletes the row LAST so an
    // incomplete cleanup stays retryable instead of orphaning assets.
    const sourceDeleteDlq = new sqs.Queue(this, "SourceDeleteDLQ", {
      queueName: this.prefixed("sources-delete-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });
    const sourceDeleteQueue = new sqs.Queue(this, "SourceDeleteQueue", {
      queueName: this.prefixed("sources-delete-queue"),
      // Must exceed the worker timeout or SQS redelivers a message that is still
      // being processed, duplicating cleanup mid-flight.
      visibilityTimeout: cdk.Duration.minutes(16),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      deadLetterQueue: { maxReceiveCount: 3, queue: sourceDeleteDlq },
    });

    const sourceDeleteWorkerFn = new lambda.Function(
      this,
      "SourceDeleteWorkerFn",
      {
        functionName: this.prefixed("sources-delete-worker"),
        runtime: lambda.Runtime.PYTHON_3_12,
        architecture: lambda.Architecture.ARM_64,
        // Points straight at the module — the cleanup logic is imported from
        // sources_handler, so there is nothing for a shim to add.
        handler: "coa_sources.api.source_deletion_worker.handler",
        code: bundlePython({
          srcDirs: [
            fromRoot("packages/sources/src"),
            Paths.commonLib,
            Paths.smithyGeneratedControlPlanePythonServer,
          ],
          requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
          architecture: "arm64",
        }),
        // The whole point: 15 minutes instead of the API's 30 seconds.
        timeout: cdk.Duration.minutes(15),
        memorySize: 512,
        vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [lambdaSecurityGroup],
        environment: {
          SOURCES_TABLE: this.sourcesTable.tableName,
          NAMESPACES_TABLE: namespacesTableName,
          SOURCE_SCAN_JOBS_TABLE: this.sourceScanJobsTable.tableName,
          SMUS_DOMAIN_ID: domainId,
          PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
          // The worker derives the source's catalog name from its id rather than
          // trusting the queue message, the same derivation the API uses, and that
          // derivation needs the same prefix the API is given.
          RESOURCE_PREFIX: this.prefixed(""),
          // The DataZone cleanup budget defaults to 240s (tuned for the 30s
          // sources-api). Without raising it here the worker would cap cleanup at
          // 240s despite its 15-min timeout — leaving a large source's assets
          // half-deleted and, since the row is only dropped on a COMPLETE
          // cleanup, the source stuck retrying. Give the budget almost the whole
          // envelope (840s, ~60s margin under the 900s timeout) so the worker can
          // actually finish an 860-table teardown.
          DATAZONE_CLEANUP_BUDGET_S: "840",
        },
      },
    );

    sourceDeleteWorkerFn.addEventSource(
      new lambdaEventSources.SqsEventSource(sourceDeleteQueue, {
        batchSize: 1,
        // Deletes fan out to many DataZone calls; cap concurrency to protect
        // account-wide DataZone rate limits, as the bulk-review worker does.
        maxConcurrency: 5,
        // The handler returns batchItemFailures so one source's failure redrives
        // only its own message.
        reportBatchItemFailures: true,
      }),
    );

    // - Assume the shared project access role for DataZone delete_asset
    this.sourcesTable.grantReadWriteData(sourceDeleteWorkerFn);
    namespacesTable.grantReadData(sourceDeleteWorkerFn);
    this.sourceScanJobsTable.grantReadWriteData(sourceDeleteWorkerFn);
    projectAccessRole.grantAssumeRole(sourceDeleteWorkerFn.role!);

    // Documents Pipeline — Preprocessing ECS + KgBuild ECS + SFN

    // ── Pre-Processing ECS Task ──────────────────────────────────────
    const preprocessingCluster = new ecs.Cluster(
      this,
      "SourcesPreProcessingCluster",
      {
        clusterName: this.prefixed("sources-doc-preprocessing-cluster"),
        vpc,
        // Task metrics are what tell an OOM kill from a hung model call.
        containerInsightsV2: ecs.ContainerInsights.ENABLED,
      },
    );
    // `maximum` mirrors the bound the preprocessing task enforces when it
    // imports; a value past it would fail every run before any error is recorded.
    const positiveIntegerContext = (
      key: string,
      defaultValue?: number,
      maximum?: number,
    ): string | undefined => {
      const raw: unknown = this.node.tryGetContext(key);
      if (raw === undefined || raw === null || raw === "") {
        return defaultValue === undefined ? undefined : String(defaultValue);
      }
      const value = Number(raw);
      if (!Number.isInteger(value) || value <= 0) {
        throw new Error(
          `${key} must be a positive integer, got: ${String(raw)}`,
        );
      }
      if (maximum !== undefined && value > maximum) {
        throw new Error(`${key} must be at most ${maximum}, got: ${value}`);
      }
      return String(value);
    };
    const visionConcurrency = positiveIntegerContext(
      "vision_concurrency",
      25,
      256,
    )!;
    const visionMaxTokens = positiveIntegerContext(
      "vision_max_tokens",
      undefined,
      128000,
    );
    const visionPageLimit = positiveIntegerContext("vision_page_limit");
    const visionMaxOutputMb = positiveIntegerContext(
      "vision_max_output_mb_per_pdf",
      128,
    )!;
    const extractionThreadsPerWorker = positiveIntegerContext(
      "extraction_num_threads_per_worker",
      16,
    )!;
    const docIngestionMaxConcurrency = positiveIntegerContext(
      "doc_ingestion_max_concurrency",
      2,
    )!;
    const preprocessingLogGroup = new logs.LogGroup(
      this,
      "SourcesPreProcessingLogGroup",
      {
        logGroupName: `/ecs/${this.prefixed("sources-doc-preprocessing")}`,
        retention: logs.RetentionDays.ONE_MONTH,
        // Retained in prod: the only per-page record of what the vision model read.
        removalPolicy:
          this.envName === "prod"
            ? cdk.RemovalPolicy.RETAIN
            : cdk.RemovalPolicy.DESTROY,
      },
    );
    const preprocessingTaskDef = new ecs.FargateTaskDefinition(
      this,
      "SourcesPreProcessingTaskDef",
      {
        family: this.prefixed("sources-doc-preprocessing"),
        cpu: 4096,
        memoryLimitMiB: 8192,
      },
    );
    grantGuardDutyAgentPull(preprocessingTaskDef);
    const preprocessingImageUri = this.node.tryGetContext(
      "sources_preprocessing_image_uri",
    ) as string | undefined;
    const preprocessingBuildArgs = resolvePreferIpv4BuildArgs(
      this,
      preprocessingImageUri && ecrRepo
        ? "sources_preprocessing_image_uri"
        : undefined,
    );
    const preprocessingImage =
      preprocessingImageUri && ecrRepo
        ? ecs.ContainerImage.fromEcrRepository(
            ecrRepo,
            preprocessingImageUri.split(":").pop() || "latest",
          )
        : ecs.ContainerImage.fromAsset(Paths.root, {
            file: "packages/sources/documents/preprocessing/Dockerfile",
            // The task is x86_64; an arm64 build host would otherwise build arm64.
            platform: Platform.LINUX_AMD64,
            buildArgs: preprocessingBuildArgs,
          });
    preprocessingTaskDef.addContainer("SourcesPreProcessingContainer", {
      containerName: "preprocessing",
      image: preprocessingImage,
      environment: {
        BUCKET_NAME: sourcesBucket.bucketName,
        DOC_SOURCES_TABLE: this.sourcesTable.tableName,
        MAX_FILE_SIZE_MB: DEFAULT_MAX_FILE_SIZE_MB.toString(),
        // ECS injects no region; without this the clients target us-east-1.
        AWS_DEFAULT_REGION: cdk.Aws.REGION,
        BEDROCK_REGION: cdk.Aws.REGION,
        CROSS_ACCOUNT_ROLE_PREFIX: resolveContext(this.node).prefix,
        // BARE prefix — feeds `bucket_namespace_tag_key()`, the tag a bucket
        // owner sets to authorize namespaces to read it. Without it the handler
        // falls back to the bare `coa` default and looks for a tag no customer
        // was told to set. Same variable the secret-binding check uses; a second
        // one for the same value could drift from it.
        RESOURCE_TAG_PREFIX: resolveContext(this.node).prefix,
        // Never from the execution input: a caller must not choose the model.
        VISION_MODEL_ID: visionModelId,
        // The Bedrock client sizes its connection pool from this same variable.
        // Raise it only together with the model's tokens-per-minute quota; see
        // "Document preprocessing" in deploying.md.
        VISION_CONCURRENCY: visionConcurrency,
        // Unset, the task uses its own ceiling (_VISION_MAX_TOKENS). Set it only
        // lower, for a model with a smaller output limit: Bedrock rejects a
        // maxTokens above the model's limit.
        ...(visionMaxTokens ? { VISION_MAX_TOKENS: visionMaxTokens } : {}),
        ...(visionPageLimit ? { VISION_PAGE_LIMIT: visionPageLimit } : {}),
        VISION_MAX_OUTPUT_BYTES_PER_PDF: String(
          Number(visionMaxOutputMb) * 1024 * 1024,
        ),
      },
      logging: ecs.LogDrivers.awsLogs({
        streamPrefix: "preprocessing",
        logGroup: preprocessingLogGroup,
      }),
    });
    sourcesBucket.grantReadWrite(preprocessingTaskDef.taskRole);
    this.sourcesTable.grantReadWriteData(preprocessingTaskDef.taskRole);
    preprocessingTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "ReadCustomerSourceBuckets",
        actions: [
          "s3:GetObject",
          "s3:GetObjectTagging",
          "s3:ListBucket",
          // Reads the `{prefix}:namespace` tag that authorizes a bucket for a
          // namespace. Must be on the wildcard too: whether we may read a bucket
          // is exactly what this call answers, so it cannot be scoped by the
          // answer. It returns tag metadata, never object data.
          "s3:GetBucketTagging",
        ],
        // Wildcard required: customers provide their own bucket names, which are
        // not knowable at synth time. Authorization for these buckets is the
        // owner-set `{prefix}:namespace` tag, verified at source registration and
        // again in the preprocessing handler before any object is read. The tag
        // is the owner's consent: setting it needs s3:PutBucketTagging on that
        // bucket, which this role does not hold. Platform-owned buckets are
        // additionally hard-denied below, and a cross-account bucket is only
        // readable if its owner's bucket policy (or a role they let us assume)
        // allows it.
        resources: ["*"],
      }),
    );
    // The platform's own buckets ARE knowable at synth time, so they are carved
    // out here rather than left to the tag check. An explicit Deny cannot be
    // defeated by a bug in that check, and these buckets hold other namespaces'
    // data: Athena results and spill carry sampled query output, and the ontology
    // bucket carries generated artifacts. The sources data bucket is deliberately
    // absent — uploads and staging depend on the grantReadWrite above, which a
    // Deny would override.
    preprocessingTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "DenyPlatformOwnedBuckets",
        effect: iam.Effect.DENY,
        // Mirrors the Allow above action-for-action, GetBucketTagging included.
        // Reading a platform bucket's tags discloses nothing (they never carry the
        // namespace tag), but a Deny that covers less than the Allow it guards
        // invites the question of why — and the next action added to the Allow
        // would silently escape it.
        actions: [
          "s3:GetObject",
          "s3:GetObjectTagging",
          "s3:ListBucket",
          "s3:GetBucketTagging",
        ],
        resources: [
          props.storage.athenaResultsBucket.bucketArn,
          `${props.storage.athenaResultsBucket.bucketArn}/*`,
          props.storage.athenaSpillBucket.bucketArn,
          `${props.storage.athenaSpillBucket.bucketArn}/*`,
          props.storage.ontologyArtifactsBucket.bucketArn,
          `${props.storage.ontologyArtifactsBucket.bucketArn}/*`,
        ],
      }),
    );
    preprocessingTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["sts:AssumeRole"],
        // Scoped to roles following the platform prefix naming convention.
        resources: [
          `arn:aws:iam::*:role/${resolveContext(this.node).prefix}-*`,
        ],
      }),
    );
    preprocessingTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        // DetectDocumentText: scanned-PDF OCR path (is_scanned_pdf -> process_pdf_textract).
        // AnalyzeDocument: table-extraction path (enable_table_extraction ->
        //   process_pdf_textract_tables calls AnalyzeDocument with FeatureTypes=[TABLES]).
        //   Without this action the tables path fails at runtime with AccessDeniedException.
        actions: ["textract:DetectDocumentText", "textract:AnalyzeDocument"],
        resources: ["*"],
      }),
    );
    // Vision page reading (extractionConfig.pdfTextExtraction = vision_llm).
    preprocessingTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["bedrock:InvokeModel"],
        resources: bedrockInvokeModelResources(
          visionModelId,
          this.region,
          this.account,
        ),
      }),
    );
    // Per-source vision token and invocation counts. PutMetricData has no
    // resource-level permission, so the namespace condition is the scope.
    preprocessingTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
        conditions: {
          StringEquals: { "cloudwatch:namespace": sourcesNamespace },
        },
      }),
    );

    // ── KgBuild ECS Task ─────────────────────────────────────────────
    // Container Insights on: kg-build tasks have died with no exit code and no
    // memory data, leaving OOM impossible to confirm or rule out. Task-level
    // memory/CPU metrics are the only way to tell an OOM kill apart from a hang.
    const kgBuildCluster = new ecs.Cluster(this, "SourcesKgBuildCluster", {
      clusterName: this.prefixed("sources-doc-kg-build-cluster"),
      vpc,
      containerInsightsV2: ecs.ContainerInsights.ENABLED,
    });
    const kgBuildLogGroup = new logs.LogGroup(this, "SourcesKgBuildLogGroup", {
      logGroupName: `/ecs/${this.prefixed("sources-doc-kg-build")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy:
        this.envName === "prod"
          ? cdk.RemovalPolicy.RETAIN
          : cdk.RemovalPolicy.DESTROY,
    });
    const kgBuildTaskDef = new ecs.FargateTaskDefinition(
      this,
      "SourcesKgBuildTaskDef",
      {
        family: this.prefixed("sources-doc-kg-build"),
        cpu: 4096,
        memoryLimitMiB: 16384,
      },
    );
    grantGuardDutyAgentPull(kgBuildTaskDef);

    const kgBuildImageUri = this.node.tryGetContext(
      "sources_kg_build_image_uri",
    ) as string | undefined;
    const kgBuildBuildArgs = resolvePreferIpv4BuildArgs(
      this,
      kgBuildImageUri && ecrRepo ? "sources_kg_build_image_uri" : undefined,
    );
    const kgBuildImage =
      kgBuildImageUri && ecrRepo
        ? ecs.ContainerImage.fromEcrRepository(
            ecrRepo,
            kgBuildImageUri.split(":").pop() || "latest",
          )
        : ecs.ContainerImage.fromAsset(Paths.root, {
            file: "packages/sources/documents/kg-build/Dockerfile",
            // Pin to amd64: see the DbEnrichment image.
            platform: Platform.LINUX_AMD64,
            buildArgs: kgBuildBuildArgs,
          });

    const batchInferenceRole = new iam.Role(this, "SourcesBatchInferenceRole", {
      roleName: this.prefixed("sources-doc-bedrock-batch-inference"),
      assumedBy: new iam.ServicePrincipal("bedrock.amazonaws.com", {
        conditions: {
          StringEquals: { "aws:SourceAccount": this.account },
          ArnLike: {
            "aws:SourceArn": `arn:aws:bedrock:${this.region}:${this.account}:model-invocation-job/*`,
          },
        },
      }),
    });
    sourcesBucket.grantReadWrite(batchInferenceRole);
    batchInferenceRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["bedrock:InvokeModel"],
        resources: [
          `arn:aws:bedrock:*::foundation-model/*`,
          `arn:aws:bedrock:*:${this.account}:inference-profile/*`,
        ],
      }),
    );

    kgBuildTaskDef.addContainer("SourcesKgBuildContainer", {
      containerName: this.prefixed("sources-doc-kg-build"),
      image: kgBuildImage,
      environment: {
        BUCKET_NAME: sourcesBucket.bucketName,
        DOC_SOURCES_TABLE: this.sourcesTable.tableName,
        NEPTUNE_ENDPOINT: neptuneEndpoint,
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        BATCH_INFERENCE_ROLE_ARN: batchInferenceRole.roleArn,
        // ECS does not inject a region into task containers, so without this
        // resolve_region() falls back to us-east-1 and the ingestion-time
        // ApplyGuardrail call below targets the wrong region — DENIED by the
        // region-scoped IAM policy, and graph_build screening fails OPEN
        // (screens nothing). Guardrail metrics would also land in us-east-1.
        AWS_DEFAULT_REGION: cdk.Aws.REGION,
        BEDROCK_REGION: cdk.Aws.REGION,
        // Doc-KG-build embeds chunks. Without these the container fell back to
        // the PYTHON constants (coa_common.constants.DEFAULT_EMBED_MODEL_ID /
        // coa_common.bedrock.DEFAULT_MODEL_ID), so editing only the TypeScript
        // side left this path on the US models. Embedding model MUST match
        // what serve queries with, hence the single resolved value.
        BEDROCK_EMBED_MODEL_ID: embedModelId,
        BEDROCK_EMBED_DIMENSIONS: embedDimensions,
        BEDROCK_CHAT_MODEL_ID: chatModelId,
        // Content screening: retrieval guardrail for ingestion-time ApplyGuardrail
        // (SDO-188). Empty string disables screening gracefully.
        ...(guardrails && {
          RETRIEVAL_GUARDRAIL_ID: ssm.StringParameter.valueForStringParameter(
            this,
            `${ssmPrefix}/bedrock/retrieval-guardrail-id`,
          ),
          RETRIEVAL_GUARDRAIL_VERSION:
            ssm.StringParameter.valueForStringParameter(
              this,
              `${ssmPrefix}/bedrock/retrieval-guardrail-version`,
            ),
        }),
        // Smaller bulk embedding writes so each AOSS _bulk request reserves less
        // JVM heap — avoids tripping the NEXTGEN parent circuit breaker
        // (429 circuit_breaking_exception) on large doc corpora at low OCU.
        // graphrag default is 25; read via os.environ["BUILD_BATCH_WRITE_SIZE"].
        BUILD_BATCH_WRITE_SIZE: "5",
        // GraphRAG toolkit parallelism tuning (read by GraphRAGConfig from env).
        // Extraction concurrency is workers x threads-per-worker. Raise threads
        // before workers (workers are processes and cost CPU), and watch for AOSS
        // 429 circuit_breaking_exception on the writes when raising either.
        EXTRACTION_NUM_WORKERS: "4",
        EXTRACTION_NUM_THREADS_PER_WORKER: extractionThreadsPerWorker,
        BUILD_NUM_WORKERS: "4",
        // graphrag-toolkit logs via stdlib logging. INFO surfaces the per-batch
        // "Running build pipeline [num_workers, job_sizes, batch_write_size]"
        // line — the only report of effective write parallelism. DEBUG adds the
        // batch-write retry ladder but is very verbose; raise it temporarily when
        // diagnosing write contention, don't leave it on.
        DEPENDENCY_LOG_LEVEL: "INFO",
      },
      logging: ecs.LogDrivers.awsLogs({
        streamPrefix: "sources-doc-kg-build",
        logGroup: kgBuildLogGroup,
      }),
    });

    sourcesBucket.grantReadWrite(kgBuildTaskDef.taskRole);
    this.sourcesTable.grantReadWriteData(kgBuildTaskDef.taskRole);
    kgBuildTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
          "neptune-db:GetQueryStatus",
          "neptune-db:CancelQuery",
        ],
        resources: [neptuneClusterArn],
      }),
    );
    kgBuildTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["aoss:APIAccessAll"],
        resources: [opensearchCollectionArn],
      }),
    );
    kgBuildTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["bedrock:InvokeModel"],
        resources: [
          `arn:aws:bedrock:*::foundation-model/*`,
          `arn:aws:bedrock:*:${this.account}:inference-profile/*`,
        ],
      }),
    );
    // ApplyGuardrail for ingestion-time content screening (SDO-188).
    if (guardrails) {
      kgBuildTaskDef.taskRole.addToPrincipalPolicy(
        new iam.PolicyStatement({
          actions: ["bedrock:ApplyGuardrail"],
          resources: [
            `arn:aws:bedrock:${this.region}:${this.account}:guardrail/*`,
            ...guardrailProfileResources(this),
          ],
        }),
      );
    }
    // Guardrail decision metrics (#111 AC10) go out via PutMetricData, matching
    // how this task publishes its other custom metrics, so it needs the grant.
    kgBuildTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
        conditions: {
          StringEquals: { "cloudwatch:namespace": "COA/Guardrails" },
        },
      }),
    );
    // Bedrock batch job actions. CreateModelInvocationJob authorizes against BOTH the
    // model it runs (foundation-model / inference-profile — same patterns as InvokeModel
    // above) AND the model-invocation-job resource it creates; Get/List/Stop act on the
    // job resource. All three ARN patterns are required — omitting model-invocation-job
    // fails every batch submit with AccessDenied on CreateModelInvocationJob.
    kgBuildTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "bedrock:CreateModelInvocationJob",
          "bedrock:GetModelInvocationJob",
          "bedrock:ListModelInvocationJobs",
          "bedrock:StopModelInvocationJob",
        ],
        resources: [
          `arn:aws:bedrock:*::foundation-model/*`,
          `arn:aws:bedrock:*:${this.account}:inference-profile/*`,
          `arn:aws:bedrock:*:${this.account}:model-invocation-job/*`,
        ],
      }),
    );
    kgBuildTaskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["iam:PassRole"],
        resources: [batchInferenceRole.roleArn],
        conditions: {
          StringEquals: { "iam:PassedToService": "bedrock.amazonaws.com" },
        },
      }),
    );

    // ── AOSS Data Access Policy ──────────────────────────────────────
    new opensearchserverless.CfnAccessPolicy(
      this,
      "SourcesOSSDataAccessPolicy",
      {
        name: this.aossName("src-ingestion-access"),
        type: "data",
        policy: JSON.stringify([
          {
            Rules: [
              {
                ResourceType: "index",
                Resource: [`index/${opensearchCollectionName}/*`],
                Permission: [
                  "aoss:CreateIndex",
                  "aoss:UpdateIndex",
                  "aoss:DescribeIndex",
                  "aoss:DeleteIndex",
                  "aoss:ReadDocument",
                  "aoss:WriteDocument",
                ],
              },
              {
                ResourceType: "collection",
                Resource: [`collection/${opensearchCollectionName}`],
                Permission: [
                  "aoss:CreateCollectionItems",
                  "aoss:DescribeCollectionItems",
                  "aoss:UpdateCollectionItems",
                ],
              },
            ],
            // Named roles only: an account-root principal would admit every
            // in-account role with aoss:APIAccessAll.
            Principal: [kgBuildTaskDef.taskRole.roleArn],
          },
        ]),
      },
    );

    // ── Documents Ingestion Step Functions ───────────────────────────
    // Run fence: every write
    // the ingestion workflow makes to the source item is conditional on the
    // source still owning the execution's run, uncancelled. A superseded,
    // cancelled or deleted run's write fails its condition and changes nothing.
    const runFenceNames: Record<string, string> = {
      "#r": "currentRunId",
      "#g": "ingestionGeneration",
      "#c": "cancellationState",
    };
    const runFenceValues = (): Record<string, tasks.DynamoAttributeValue> => ({
      ":r": tasks.DynamoAttributeValue.fromString(
        sfn.JsonPath.stringAt("$.run_id"),
      ),
      ":g": tasks.DynamoAttributeValue.numberFromString(
        // The generation is a JSON number; DynamoDB's N wants a string.
        sfn.JsonPath.stringAt("States.Format('{}', $.ingestion_generation)"),
      ),
      ":none": tasks.DynamoAttributeValue.fromString("NONE"),
    });
    const runFenceCondition = "#r = :r AND #g = :g AND #c = :none";

    const makeDocStatusUpdate = (
      id: string,
      status: string,
      opts?: {
        includeError?: boolean;
        expectedStatus?: string;
        excludeCommittedRun?: boolean;
        conditionExpression?: string;
      },
    ): tasks.DynamoUpdateItem => {
      const exprNames: Record<string, string> = {
        "#s": "status",
        "#u": "updatedAt",
        ...runFenceNames,
      };
      const exprValues: Record<string, tasks.DynamoAttributeValue> = {
        ":s": tasks.DynamoAttributeValue.fromString(status),
        ":u": tasks.DynamoAttributeValue.fromString(
          sfn.JsonPath.stringAt("$$.State.EnteredTime"),
        ),
        ...runFenceValues(),
      };
      let updateExpr = "SET #s = :s, #u = :u";
      if (opts?.includeError) {
        exprNames["#e"] = "errorMessage";
        exprValues[":e"] = tasks.DynamoAttributeValue.fromString(
          sfn.JsonPath.stringAt("$.error.Cause"),
        );
        updateExpr += ", #e = :e";
      }
      let condition = runFenceCondition;
      if (opts?.expectedStatus) {
        exprValues[":expected"] = tasks.DynamoAttributeValue.fromString(
          opts.expectedStatus,
        );
        condition += " AND #s = :expected";
      }
      if (opts?.excludeCommittedRun) {
        exprNames["#committed"] = "committedRunId";
        condition +=
          " AND (attribute_not_exists(#committed) OR #committed <> :r)";
      }
      if (opts?.conditionExpression) {
        condition += ` AND (${opts.conditionExpression})`;
      }
      return new tasks.DynamoUpdateItem(this, id, {
        table: this.sourcesTable,
        key: {
          PK: tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.format(
              "NS#{}",
              sfn.JsonPath.stringAt("$.namespace_id"),
            ),
          ),
          SK: tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.format(
              "SRC#{}",
              sfn.JsonPath.stringAt("$.doc_source_id"),
            ),
          ),
        },
        updateExpression: updateExpr,
        conditionExpression: condition,
        expressionAttributeNames: exprNames,
        expressionAttributeValues: exprValues,
        resultPath: sfn.JsonPath.DISCARD,
      });
    };

    const docUpdateIngesting = makeDocStatusUpdate(
      "DocUpdateStatusIngesting",
      SourceStatus.SCANNING,
      // Only a run that has not started yet may enter SCANNING.
      { expectedStatus: SourceStatus.REGISTERED },
    );
    // There is no COMPLETED write here. The KG build task commits the run
    // itself: one update, under the run fence, sets
    // COMPLETED together with committedRunId / committedGeneration, which
    // this workflow cannot do because it cannot read the previous committed
    // run. The task's exit ends the workflow.
    //
    // The KG-build task records its own reason before it exits non-zero: it
    // writes SCAN_FAILED with an errorMessage such as "All documents
    // quarantined" or a SCAN_FAILED_LOAD / SCAN_FAILED_CONFIG message. This
    // generic write would replace that reason with the ECS task description, so
    // it runs only while the source is not SCAN_FAILED yet. DocUpdateStatusIngesting
    // sets SCANNING at the start of every run, so a SCAN_FAILED seen here was
    // written during this run. attribute_exists(PK) stops the write from
    // re-creating a source deleted mid-run as a stub row, since `<>` is also
    // true for a missing item.
    const docUpdateFailed = makeDocStatusUpdate(
      "DocUpdateStatusFailed",
      SourceStatus.SCAN_FAILED,
      {
        includeError: true,
        excludeCommittedRun: true,
        conditionExpression: "attribute_exists(PK) AND #s <> :s",
      },
    );
    const docFailState = new sfn.Fail(this, "DocIngestionFailed", {
      cause: "Ingestion pipeline failed",
      error: "IngestionError",
    });
    // Nothing else moves a document source out of SCANNING, so any other
    // UpdateItem error (throttling, a service fault) is retried. A refused
    // condition is the expected outcome and is never retried. The condition
    // also makes a retry safe: if an attempt wrote and still returned an error,
    // the retry finds SCAN_FAILED and is refused.
    docUpdateFailed.addRetry({
      errors: ["DynamoDB.ConditionalCheckFailedException"],
      maxAttempts: 0,
    });
    docUpdateFailed.addRetry({
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(2),
    });
    docUpdateFailed.addCatch(docFailState, {
      errors: ["DynamoDB.ConditionalCheckFailedException"],
      resultPath: "$.failureReasonKept",
    });
    const docErrorChain = docUpdateFailed.next(docFailState);

    // The task writes its own summary (status, file counts, issues) to DynamoDB
    // and returns nothing to the state.
    const preprocessTask = new tasks.EcsRunTask(this, "SourcesPreProcessing", {
      integrationPattern: sfn.IntegrationPattern.RUN_JOB,
      cluster: preprocessingCluster,
      taskDefinition: preprocessingTaskDef,
      launchTarget: new tasks.EcsFargateLaunchTarget({
        platformVersion: ecs.FargatePlatformVersion.LATEST,
      }),
      subnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [ecsSecurityGroup],
      containerOverrides: [
        {
          containerDefinition: preprocessingTaskDef.defaultContainer!,
          environment: [
            {
              name: "DOC_SOURCE_ID",
              value: sfn.JsonPath.stringAt("$.doc_source_id"),
            },
            {
              name: "NAMESPACE_ID",
              value: sfn.JsonPath.stringAt("$.namespace_id"),
            },
            // Joined by the trigger: container env values must be strings. Empty
            // is valid only for a named customer bucket, never the shared one.
            {
              name: "S3_PREFIXES",
              value: sfn.JsonPath.stringAt("$.s3_prefixes_csv"),
            },
            {
              name: "PDF_TEXT_EXTRACTION",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.pdf_text_extraction",
              ),
            },
            // The trigger always sets it, as "true" or "false".
            {
              name: "ENABLE_TABLE_EXTRACTION",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.enable_table_extraction",
              ),
            },
            // MUST be passed: without them the task lists the whole platform
            // bucket, every namespace's staging output, as the customer's
            // documents. The trigger always sets both (empty for same-account).
            {
              name: "SOURCE_BUCKET_ARN",
              value: sfn.JsonPath.stringAt("$.source_bucket_arn_str"),
            },
            {
              name: "ROLE_ARN",
              value: sfn.JsonPath.stringAt("$.role_arn_str"),
            },
            // Run identity: the task stages under the run's prefix, tags every
            // sidecar with the run, and writes its summary only while the
            // source still owns this run.
            { name: "RUN_ID", value: sfn.JsonPath.stringAt("$.run_id") },
            {
              name: "INGESTION_GENERATION",
              value: sfn.JsonPath.stringAt(
                "States.Format('{}', $.ingestion_generation)",
              ),
            },
          ],
        },
      ],
      // On the Task state, where States.Timeout is catchable.
      taskTimeout: sfn.Timeout.duration(cdk.Duration.hours(8)),
      // The task's own summary is authoritative; discard the ECS API response so
      // it cannot overwrite state the later states read.
      resultPath: sfn.JsonPath.DISCARD,
    });
    preprocessTask.addRetry({
      // Launch and monitoring failures only: retrying an application failure
      // would bill every vision page again.
      errors: ["ECS.ServiceException", "ECS.AmazonECSException"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(30),
    });
    preprocessTask.addCatch(docErrorChain, { resultPath: "$.error" });

    const kgBuildTask = new tasks.EcsRunTask(this, "SourcesKGBuild", {
      integrationPattern: sfn.IntegrationPattern.RUN_JOB,
      cluster: kgBuildCluster,
      taskDefinition: kgBuildTaskDef,
      launchTarget: new tasks.EcsFargateLaunchTarget({
        platformVersion: ecs.FargatePlatformVersion.LATEST,
      }),
      subnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [ecsSecurityGroup],
      containerOverrides: [
        {
          containerDefinition: kgBuildTaskDef.defaultContainer!,
          environment: [
            {
              name: "DOC_SOURCE_ID",
              value: sfn.JsonPath.stringAt("$.doc_source_id"),
            },
            {
              name: "NAMESPACE_ID",
              value: sfn.JsonPath.stringAt("$.namespace_id"),
            },
            // Namespace-language snapshot resolved by the Sources API when the
            // ingestion was triggered (always present via the trigger Lambda).
            {
              name: "NAMESPACE_LANGUAGE",
              value: sfn.JsonPath.stringAt("$.namespace_language"),
            },
            { name: "TENANT_ID", value: sfn.JsonPath.stringAt("$.tenant_id") },
            // Run identity: the task writes the source only while it owns
            // this run, and exits at start-up if it no longer does.
            { name: "RUN_ID", value: sfn.JsonPath.stringAt("$.run_id") },
            {
              name: "INGESTION_GENERATION",
              value: sfn.JsonPath.stringAt(
                "States.Format('{}', $.ingestion_generation)",
              ),
            },
            {
              name: "STAGING_PREFIX",
              value: sfn.JsonPath.stringAt("$.preprocessResult.staging_prefix"),
            },
            {
              name: "EXTRACTION_MODE",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.extraction_mode",
              ),
            },
            {
              name: "USE_BATCH_INFERENCE",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.use_batch_inference",
              ),
            },
            {
              name: "ENABLE_VERSIONING",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.enable_versioning",
              ),
            },
            {
              name: "ENABLE_PROPOSITION_EXTRACTION",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.enable_proposition_extraction",
              ),
            },
            {
              // Whether to derive the entity-class vocabulary from the corpus
              // itself instead of inheriting graphrag's hardcoded news/finance
              // defaults. See graph_build.py:_build_indexing_config.
              name: "INFER_ENTITY_CLASSIFICATIONS",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.infer_entity_classifications",
              ),
            },
            {
              // JSON-encoded list of explicit entity-class labels. Trigger
              // Lambda json.dumps()es it so the state-machine input carries
              // a string. Empty JSON array "[]" is the default.
              name: "PREFERRED_ENTITY_CLASSIFICATIONS",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.preferred_entity_classifications",
              ),
            },
            {
              // Preferred TOPIC vocabulary — the thematic groupings chunks are
              // assigned to (__Topic__ nodes), as distinct from the entity-class
              // list above. Same JSON-string transport for the same reason: a
              // container-override JsonPath cannot carry an array. Empty JSON
              // array "[]" is the default and means "let the model name topics",
              // which is the behaviour of every ingest before this field existed.
              // There is no INFER_TOPICS counterpart — graphrag-toolkit has no
              // topic equivalent of the classification inference pass.
              //
              // stringAt() fails the execution if the field is missing, so the
              // trigger Lambda re-merges EXTRACTION_DEFAULTS into every message
              // before StartExecution — that is what keeps sources created before
              // this field shipped working. Both live in this stack, so a change
              // set that lands the state-machine definition before the Lambda code
              // leaves a brief window where an old-format input would fail here;
              // the same is already true of PREFERRED_ENTITY_CLASSIFICATIONS above.
              name: "PREFERRED_TOPICS",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.preferred_topics",
              ),
            },
            {
              // Route PDFs through Textract AnalyzeDocument(TABLES) instead of
              // unstructured strategy="fast" — preserves table structure at
              // materially higher per-page cost.
              name: "ENABLE_TABLE_EXTRACTION",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.enable_table_extraction",
              ),
            },
            {
              // "0" means "use the graphrag-toolkit default (256)".
              name: "CHUNK_SIZE",
              value: sfn.JsonPath.stringAt("$.extraction_config.chunk_size"),
            },
            {
              // "0" means "use the graphrag-toolkit default (25)".
              name: "CHUNK_OVERLAP",
              value: sfn.JsonPath.stringAt("$.extraction_config.chunk_overlap"),
            },
            {
              name: "BEDROCK_MODEL_ARN",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.bedrock_model_arn",
              ),
            },
            {
              name: "DELETE_PREV_VERSIONS",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.delete_prev_versions",
              ),
            },
            // Ontology-guided extraction. The trigger Lambda flattens the nested
            // ontologyGuide into these two always-present scalar keys (empty
            // ONTOLOGY_S3_URI = no ontology), so the JsonPath never resolves a
            // missing path and breaks the task launch. The .ttl is a key within
            // the caller's own namespace in the sources bucket (validated by
            // validate_namespace_scoped_key — a full s3:// URI is rejected);
            // kg-build reads the sources bucket already (grantReadWrite below).
            {
              name: "ONTOLOGY_S3_URI",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.ontology_s3_uri",
              ),
            },
            {
              name: "ONTOLOGY_AUTHORITY",
              value: sfn.JsonPath.stringAt(
                "$.extraction_config.ontology_authority",
              ),
            },
          ],
        },
      ],
      resultPath: "$.kgBuildResult",
    });
    kgBuildTask.addRetry({
      errors: ["ECS.ServiceException", "ECS.AmazonECSException"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(30),
    });
    kgBuildTask.addCatch(docErrorChain, { resultPath: "$.error" });

    // Must equal the prefix the preprocessing task builds from the same ids. A
    // run where every file failed exits non-zero and takes the catch above.
    const buildStagingPrefix = new sfn.Pass(this, "SourcesStagingPrefix", {
      parameters: {
        // No ".$" suffix on the key: JsonPath.format already emits an intrinsic,
        // and adding the suffix as well produces the invalid "staging_prefix.$.$".
        staging_prefix: sfn.JsonPath.format(
          "{}/staging/{}/{}/",
          sfn.JsonPath.stringAt("$.namespace_id"),
          sfn.JsonPath.stringAt("$.doc_source_id"),
          sfn.JsonPath.stringAt("$.run_id"),
        ),
      },
      resultPath: "$.preprocessResult",
    });

    const docIngestionStateMachine = new sfn.StateMachine(
      this,
      "SourcesDocIngestionStateMachine",
      {
        stateMachineName: this.prefixed("sources-doc-ingestion-pipeline"),
        definitionBody: sfn.DefinitionBody.fromChainable(
          docUpdateIngesting
            .next(preprocessTask)
            .next(buildStagingPrefix)
            .next(kgBuildTask),
        ),
        timeout: cdk.Duration.hours(24),
      },
    );
    dbScanReaperFn.addEnvironment(
      "DOC_INGESTION_STATE_MACHINE_ARN",
      docIngestionStateMachine.stateMachineArn,
    );

    // Every terminal status releases the workflow admission slot. Failure
    // statuses also mark a source still in SCANNING as failed.
    new events.Rule(this, "DocIngestionReaperRule", {
      eventPattern: {
        source: ["aws.states"],
        detailType: ["Step Functions Execution Status Change"],
        detail: {
          stateMachineArn: [docIngestionStateMachine.stateMachineArn],
          status: ["SUCCEEDED", "TIMED_OUT", "ABORTED", "FAILED"],
        },
      },
      targets: [
        new targets.LambdaFunction(dbScanReaperFn, {
          deadLetterQueue: reaperFailureQueue,
        }),
      ],
    });
    const reaperFailureAlarm = new cloudwatch.Alarm(
      this,
      "ReaperFailureAlarm",
      {
        alarmName: this.prefixed("sources-reaper-failures"),
        alarmDescription:
          "A scan or ingestion terminal event was not handled by the reaper: the " +
          "reaper failed after Lambda's retries, or EventBridge could not invoke it. " +
          "The source may still read SCANNING or ENRICHING, and a document " +
          "ingestion's admission slot may still be held. A message from Lambda " +
          "carries the original event in requestPayload; a message from EventBridge " +
          "is the event itself, with ERROR_CODE and ERROR_MESSAGE as message " +
          "attributes. Invoke the reaper with the event, or check the source and the " +
          "semaphore item (PK SYSTEM#DOC_INGESTION) by hand. Delete each message once " +
          "handled: the alarm stays in ALARM while any message remains.",
        metric: reaperFailureQueue.metricApproximateNumberOfMessagesVisible({
          period: cdk.Duration.minutes(5),
          statistic: "Maximum",
        }),
        threshold: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 1,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    if (props.alarmAction) {
      props.alarmAction.addAlarmActions({
        alarm: reaperFailureAlarm,
        action: props.alarmAction,
      });
    }

    // ── Documents Deletion Pipeline ──────────────────────────────────
    const docCleanupFn = new lambda.Function(
      this,
      "SourcesDocDeletionCleanupFn",
      {
        functionName: this.prefixed("sources-doc-deletion-cleanup"),
        runtime: lambda.Runtime.PYTHON_3_12,
        architecture: lambda.Architecture.ARM_64,
        handler: "cleanup_handler.handler",
        code: bundlePython({
          srcDirs: [Paths.sourcesDocumentsDeletion, Paths.commonLib],
          requirementsFile: fromRoot(
            "packages/sources/documents/deletion/requirements.lock.txt",
          ),
          architecture: "arm64",
        }),
        environment: { DOC_SOURCES_TABLE: this.sourcesTable.tableName },
        timeout: cdk.Duration.minutes(5),
        memorySize: 256,
        vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [lambdaSecurityGroup],
      },
    );
    this.sourcesTable.grantReadWriteData(docCleanupFn);
    sourcesBucket.grantDelete(docCleanupFn);
    sourcesBucket.grantRead(docCleanupFn);

    const docGraphCleanupTask = new tasks.EcsRunTask(
      this,
      "SourcesDocGraphCleanup",
      {
        integrationPattern: sfn.IntegrationPattern.RUN_JOB,
        cluster: kgBuildCluster,
        taskDefinition: kgBuildTaskDef,
        launchTarget: new tasks.EcsFargateLaunchTarget({
          platformVersion: ecs.FargatePlatformVersion.LATEST,
        }),
        subnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [ecsSecurityGroup],
        containerOverrides: [
          {
            containerDefinition: kgBuildTaskDef.defaultContainer!,
            command: [
              "python",
              "-m",
              "coa_sources.documents.kg_build.graph_cleanup",
            ],
            environment: [
              {
                name: "DOC_SOURCE_ID",
                value: sfn.JsonPath.stringAt("$.doc_source_id"),
              },
              {
                name: "NAMESPACE_ID",
                value: sfn.JsonPath.stringAt("$.namespace_id"),
              },
              {
                name: "TENANT_ID",
                value: sfn.JsonPath.stringAt("$.tenant_id"),
              },
              { name: "NEPTUNE_ENDPOINT", value: neptuneEndpoint },
              { name: "OPENSEARCH_ENDPOINT", value: opensearchEndpoint },
            ],
          },
        ],
        resultPath: "$.graphCleanupResult",
      },
    );
    docGraphCleanupTask.addRetry({
      errors: ["ECS.ServiceException", "ECS.AmazonECSException"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(30),
    });

    // Deletion writes carry their own fence: the API's DELETING
    // transition sets a fresh deletionRunId and removes currentRunId, and both
    // writes below require DELETING with that same deletionRunId, so a late
    // failure of an earlier attempt cannot overwrite or remove a retried one.
    const deletionFenceNames: Record<string, string> = {
      "#s": "status",
      "#dr": "deletionRunId",
    };
    const deletionFenceValues = (): Record<
      string,
      tasks.DynamoAttributeValue
    > => ({
      ":deleting": tasks.DynamoAttributeValue.fromString(SourceStatus.DELETING),
      ":delete_run": tasks.DynamoAttributeValue.fromString(
        sfn.JsonPath.stringAt("$.deletion_run_id"),
      ),
    });
    const deletionFenceCondition = "#s = :deleting AND #dr = :delete_run";
    const docSourceKey = {
      PK: tasks.DynamoAttributeValue.fromString(
        sfn.JsonPath.format("NS#{}", sfn.JsonPath.stringAt("$.namespace_id")),
      ),
      SK: tasks.DynamoAttributeValue.fromString(
        sfn.JsonPath.format("SRC#{}", sfn.JsonPath.stringAt("$.doc_source_id")),
      ),
    };

    const docUpdateDeleteFailed = new tasks.DynamoUpdateItem(
      this,
      "DocUpdateStatusDeleteFailed",
      {
        table: this.sourcesTable,
        key: docSourceKey,
        updateExpression: "SET #s = :failed, #u = :u, #e = :e",
        conditionExpression: deletionFenceCondition,
        expressionAttributeNames: {
          ...deletionFenceNames,
          "#u": "updatedAt",
          "#e": "errorMessage",
        },
        expressionAttributeValues: {
          ...deletionFenceValues(),
          ":failed": tasks.DynamoAttributeValue.fromString(
            SourceStatus.DELETE_FAILED,
          ),
          ":u": tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$$.State.EnteredTime"),
          ),
          ":e": tasks.DynamoAttributeValue.fromString(
            sfn.JsonPath.stringAt("$.error.Cause"),
          ),
        },
        resultPath: sfn.JsonPath.DISCARD,
      },
    );
    const docDeletionFailState = new sfn.Fail(this, "DocDeletionFailed", {
      cause: "Deletion pipeline failed",
      error: "DeletionError",
    });
    const docDeletionErrorChain =
      docUpdateDeleteFailed.next(docDeletionFailState);

    const docCleanupTask = new tasks.LambdaInvoke(this, "SourcesDocCleanupS3", {
      lambdaFunction: docCleanupFn,
      resultPath: "$.cleanupResult",
      resultSelector: {
        "namespace_id.$": "$.Payload.namespace_id",
        "doc_source_id.$": "$.Payload.doc_source_id",
        "tenant_id.$": "$.Payload.tenant_id",
      },
    });
    docCleanupTask.addRetry({
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(2),
    });
    docCleanupTask.addCatch(docDeletionErrorChain, { resultPath: "$.error" });
    docGraphCleanupTask.addCatch(docDeletionErrorChain, {
      resultPath: "$.error",
    });

    const docDeleteDdbRecord = new tasks.DynamoDeleteItem(
      this,
      "SourcesDocDeleteDdbRecord",
      {
        table: this.sourcesTable,
        key: docSourceKey,
        conditionExpression: deletionFenceCondition,
        expressionAttributeNames: deletionFenceNames,
        expressionAttributeValues: deletionFenceValues(),
        resultPath: sfn.JsonPath.DISCARD,
      },
    );
    docDeleteDdbRecord.addCatch(docDeletionErrorChain, {
      resultPath: "$.error",
    });

    const docDeletionStateMachine = new sfn.StateMachine(
      this,
      "SourcesDocDeletionStateMachine",
      {
        stateMachineName: this.prefixed("sources-doc-deletion-pipeline"),
        definitionBody: sfn.DefinitionBody.fromChainable(
          docCleanupTask.next(docGraphCleanupTask).next(docDeleteDdbRecord),
        ),
        timeout: cdk.Duration.hours(2),
      },
    );

    // ── Documents Run Cleanup Workflow ──
    // Removes one stopped run: wait out the stopped KG task, delete the run's
    // graph rows and verify none remain (the graph-cleanup task in run scope),
    // delete the run's staging prefix, then SCAN_STOPPED. Any failure records
    // STOP_FAILED; the reaper below does the same for TIMED_OUT and ABORTED,
    // which never reach a catch. Every source write is fenced on the source still
    // STOPPING this run under this cleanup attempt (run_cleanup/handler.py).
    const runCleanupQuiescenceRaw: unknown = this.node.tryGetContext(
      "docRunCleanupQuiescenceSeconds",
    );
    const runCleanupQuiescenceSeconds = Number(runCleanupQuiescenceRaw ?? 300);
    // The wait must outlast the KG task's 60 s heartbeat self-fence plus the ECS
    // stop timeout (30 s), so the stopped task has exited before rows are read.
    if (
      !Number.isInteger(runCleanupQuiescenceSeconds) ||
      runCleanupQuiescenceSeconds <= 90
    ) {
      throw new Error(
        `docRunCleanupQuiescenceSeconds must be an integer above 90 (the 60 s KG heartbeat plus the 30 s ECS stop timeout), got: ${String(runCleanupQuiescenceRaw)}`,
      );
    }

    // Every run-cleanup state's timeout and retries, so the state machine's own
    // timeout below can be derived from them.
    const runCleanupFnTimeout = cdk.Duration.minutes(5);
    const runGraphCleanupTaskTimeout = cdk.Duration.minutes(90);
    const runCleanupCatchAllRetry: sfn.RetryProps = {
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(2),
    };
    // What LambdaInvoke adds for the invoke's own service errors
    // (retryOnServiceExceptions).
    const lambdaServiceRetry: sfn.RetryProps = {
      maxAttempts: 6,
      backoffRate: 2,
      interval: cdk.Duration.seconds(2),
    };
    const ecsStartRetry: sfn.RetryProps = {
      errors: ["ECS.ServiceException", "ECS.AmazonECSException"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(30),
    };
    // The task already verifies with its own retries; one more run of it covers a
    // transient Neptune or AOSS failure before the stop is reported failed.
    const graphTaskFailedRetry: sfn.RetryProps = {
      errors: ["States.TaskFailed"],
      maxAttempts: 1,
      interval: cdk.Duration.seconds(60),
    };
    // A run stopped during preprocessing can keep writing staging until its
    // preprocessing task exits (Step Functions stops the ECS task when the
    // execution is stopped, within the task's stop timeout). The step deletes
    // the prefix and lists it once; it fails when a write landed in between,
    // and these retries (1 + 2 + 4 + 8 + 16 minutes) repeat that while the
    // task keeps writing. A write that lands only after the step passed is not
    // caught and stays until the source is deleted.
    const stagingNotEmptyRetry: sfn.RetryProps = {
      errors: ["StagingNotEmptyError"],
      interval: cdk.Duration.minutes(1),
      backoffRate: 2,
      maxAttempts: 5,
    };
    /**
     * The longest a state can run: every attempt at its timeout plus every
     * retry's wait. A retrier for the service errors of the call that starts
     * the work (`startOnly`) adds only its waits.
     */
    const worstCaseSeconds = (
      attempt: cdk.Duration,
      retries: sfn.RetryProps[],
      startOnly: sfn.RetryProps[],
    ): number => {
      const total = (r: sfn.RetryProps, perAttempt: number): number => {
        let wait = r.interval?.toSeconds() ?? 1;
        let sum = 0;
        for (let i = 0; i < (r.maxAttempts ?? 3); i++) {
          sum += wait + perAttempt;
          wait *= r.backoffRate ?? 2;
        }
        return sum;
      };
      return (
        attempt.toSeconds() +
        retries.reduce((sum, r) => sum + total(r, attempt.toSeconds()), 0) +
        startOnly.reduce((sum, r) => sum + total(r, 0), 0)
      );
    };

    // Reaper events the Lambda could not take or process. A message here is a
    // cleanup whose failure never reached its source, which stays STOPPING until
    // the next stop of the run notices the closed attempt and starts another.
    const runCleanupReaperDlq = new sqs.Queue(
      this,
      "SourcesDocRunCleanupReaperDLQ",
      {
        queueName: this.prefixed("sources-doc-run-cleanup-reaper-dlq"),
        retentionPeriod: cdk.Duration.days(14),
        encryption: sqs.QueueEncryption.SQS_MANAGED,
        enforceSSL: true,
      },
    );
    const runCleanupFn = new lambda.Function(this, "SourcesDocRunCleanupFn", {
      functionName: this.prefixed("sources-doc-run-cleanup"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "coa_sources.documents.run_cleanup.handler.handler",
      code: bundlePython({
        // The handler reuses the deletion package's prefix delete, so it needs
        // the package tree; its imports need only the deletion requirements.
        srcDirs: [fromRoot("packages/sources/src"), Paths.commonLib],
        requirementsFile: fromRoot(
          "packages/sources/documents/deletion/requirements.lock.txt",
        ),
        architecture: "arm64",
      }),
      environment: { SOURCES_TABLE: this.sourcesTable.tableName },
      timeout: runCleanupFnTimeout,
      memorySize: 256,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSecurityGroup],
      // Applies to the asynchronous (EventBridge) invocations only; the
      // workflow's synchronous calls fail into its own catch.
      deadLetterQueue: runCleanupReaperDlq,
    });
    // The source item only (no indexes), and staging objects only.
    runCleanupFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem", "dynamodb:UpdateItem"],
        resources: [this.sourcesTable.tableArn],
      }),
    );
    // Listing is needed to delete a prefix and to check it is empty; it is
    // limited to staging prefixes, and no object read is granted. Staging keys
    // are <namespace UUID>/staging/..., so the first segment is pinned to that
    // shape rather than matching any key with a "staging" segment.
    // ListBucketVersions as well as ListBucket: the sources-data bucket is
    // versioned and the cleanup enumerates object versions and delete markers
    // (list_object_versions) to remove them, which is a ListBucketVersions call.
    const runStagingKeys = "????????-????-????-????-????????????/staging/*";
    runCleanupFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:ListBucket", "s3:ListBucketVersions"],
        resources: [sourcesBucket.bucketArn],
        conditions: { StringLike: { "s3:prefix": [runStagingKeys] } },
      }),
    );
    // Deletes every object version and delete marker under a run-shaped segment
    // (<namespace>/staging/<source>/<run UUID>/...). The bucket is versioned, so
    // the cleanup deletes specific versions by id; that is DeleteObjectVersion,
    // and DeleteObject covers deleting a current version with no id given.
    //
    // Scope note (accepted): in IAM resource ARNs "*" matches across "/", so
    // this pattern also covers any key with a UUID-shaped segment at any depth
    // under any namespace's staging/ -- it is NOT limited in IAM to a single
    // run. The run is pinned in code instead: the Lambda's _parse_target
    // validates namespace_id and matches run_id against a strict UUID regex, and
    // the prefix ends in <run>/. We accept the wider IAM boundary because staging
    // objects are regenerable derived data (preprocessing rebuilds them from the
    // raw uploads), so the worst case of a bug or misused invocation is extra
    // regeneration, not unrecoverable loss. DeleteObjectVersion does make such a
    // delete permanent rather than a recoverable delete marker; tighten here
    // (e.g. a session/tag condition) if defense-in-depth against that matters.
    const uuidSegment = "????????-????-????-????-????????????";
    runCleanupFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:DeleteObject", "s3:DeleteObjectVersion"],
        resources: [
          sourcesBucket.arnForObjects(
            `${uuidSegment}/staging/*/${uuidSegment}/*`,
          ),
        ],
      }),
    );

    const runCleanupField = (path: string) => sfn.JsonPath.stringAt(path);
    const runCleanupTarget = {
      namespace_id: runCleanupField("$.namespace_id"),
      doc_source_id: runCleanupField("$.doc_source_id"),
      run_id: runCleanupField("$.run_id"),
      ingestion_generation: sfn.JsonPath.numberAt("$.ingestion_generation"),
      cleanup_attempt: sfn.JsonPath.numberAt("$.cleanup_attempt"),
    };
    const runCleanupStep = (
      id: string,
      payload: Record<string, unknown>,
      retries: sfn.RetryProps[] = [],
    ): tasks.LambdaInvoke => {
      const step = new tasks.LambdaInvoke(this, id, {
        lambdaFunction: runCleanupFn,
        payload: sfn.TaskInput.fromObject({ ...runCleanupTarget, ...payload }),
        resultPath: sfn.JsonPath.DISCARD,
      });
      // Specific retriers first: Step Functions uses the first that matches,
      // and the catch-all below must be the last one.
      for (const retry of retries) {
        step.addRetry(retry);
      }
      step.addRetry(runCleanupCatchAllRetry);
      return step;
    };

    const runCleanupWait = new sfn.Wait(this, "DocRunCleanupQuiescence", {
      time: sfn.WaitTime.duration(
        cdk.Duration.seconds(runCleanupQuiescenceSeconds),
      ),
    });
    const runGraphCleanupTask = new tasks.EcsRunTask(
      this,
      "SourcesDocRunGraphCleanup",
      {
        integrationPattern: sfn.IntegrationPattern.RUN_JOB,
        cluster: kgBuildCluster,
        taskDefinition: kgBuildTaskDef,
        launchTarget: new tasks.EcsFargateLaunchTarget({
          platformVersion: ecs.FargatePlatformVersion.LATEST,
        }),
        subnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [ecsSecurityGroup],
        containerOverrides: [
          {
            containerDefinition: kgBuildTaskDef.defaultContainer!,
            // Its own module, so a KG-build image older than run cleanup fails
            // here instead of running the source-wide deletion for a stop.
            command: [
              "python",
              "-m",
              "coa_sources.documents.kg_build.run_graph_cleanup",
            ],
            environment: [
              {
                name: "DOC_SOURCE_ID",
                value: runCleanupField("$.doc_source_id"),
              },
              {
                name: "NAMESPACE_ID",
                value: runCleanupField("$.namespace_id"),
              },
              { name: "TENANT_ID", value: runCleanupField("$.tenant_id") },
              { name: "CLEANUP_RUN_ID", value: runCleanupField("$.run_id") },
              { name: "NEPTUNE_ENDPOINT", value: neptuneEndpoint },
              { name: "OPENSEARCH_ENDPOINT", value: opensearchEndpoint },
            ],
          },
        ],
        resultPath: sfn.JsonPath.DISCARD,
        // A hung task fails this state (Step Functions stops the task) and the
        // catch records STOP_FAILED; the state machine's timeout is derived to
        // come later, so the execution never times out with the task still
        // deleting while a restarted attempt starts a second one.
        taskTimeout: sfn.Timeout.duration(runGraphCleanupTaskTimeout),
      },
    );
    runGraphCleanupTask.addRetry(ecsStartRetry);
    runGraphCleanupTask.addRetry(graphTaskFailedRetry);
    const runDeleteStaging = runCleanupStep(
      "SourcesDocRunDeleteStaging",
      {
        action: "delete_staging",
        bucket_name: runCleanupField("$.bucket_name"),
      },
      [stagingNotEmptyRetry],
    );
    const runFinalizeStop = runCleanupStep("SourcesDocRunFinalizeStop", {
      action: "finalize_stop",
      stop_requested_at: runCleanupField("$.stop_requested_at"),
    });
    const runRecordStopFailed = runCleanupStep(
      "SourcesDocRunRecordStopFailed",
      {
        action: "fail_stop",
        error: sfn.JsonPath.objectAt("$.error"),
      },
    );
    const runCleanupFailState = new sfn.Fail(this, "DocRunCleanupFailed", {
      error: "RunCleanupFailed",
      cause:
        "The stopped run's data could not be removed; the source is STOP_FAILED",
    });
    const runCleanupErrorChain = runRecordStopFailed.next(runCleanupFailState);
    for (const step of [
      runGraphCleanupTask,
      runDeleteStaging,
      runFinalizeStop,
    ]) {
      step.addCatch(runCleanupErrorChain, { resultPath: "$.error" });
    }

    const docRunCleanupStateMachine = new sfn.StateMachine(
      this,
      "SourcesDocRunCleanupStateMachine",
      {
        stateMachineName: this.prefixed("sources-doc-run-cleanup"),
        definitionBody: sfn.DefinitionBody.fromChainable(
          runCleanupWait
            .next(runGraphCleanupTask)
            .next(runDeleteStaging)
            .next(runFinalizeStop),
        ),
        // Longer than the states' combined worst case, so a state always
        // times out first: the quiescence wait, the graph task, the staging
        // delete, then finalize or, on the error path, fail_stop, plus margin.
        timeout: cdk.Duration.seconds(
          runCleanupQuiescenceSeconds +
            worstCaseSeconds(
              runGraphCleanupTaskTimeout,
              [graphTaskFailedRetry],
              [ecsStartRetry],
            ) +
            worstCaseSeconds(
              runCleanupFnTimeout,
              [stagingNotEmptyRetry, runCleanupCatchAllRetry],
              [lambdaServiceRetry],
            ) +
            2 *
              worstCaseSeconds(
                runCleanupFnTimeout,
                [runCleanupCatchAllRetry],
                [lambdaServiceRetry],
              ) +
            cdk.Duration.minutes(10).toSeconds(),
        ),
      },
    );

    // Reaper: every cleanup that closes without SUCCEEDED ends the
    // source STOP_FAILED, so STOPPING always ends.
    new events.Rule(this, "DocRunCleanupReaperRule", {
      eventPattern: {
        source: ["aws.states"],
        detailType: ["Step Functions Execution Status Change"],
        detail: {
          stateMachineArn: [docRunCleanupStateMachine.stateMachineArn],
          status: ["TIMED_OUT", "ABORTED", "FAILED"],
        },
      },
      targets: [
        new targets.LambdaFunction(runCleanupFn, {
          deadLetterQueue: runCleanupReaperDlq,
          retryAttempts: 4,
          maxEventAge: cdk.Duration.hours(2),
        }),
      ],
    });

    // ── Documents Ingestion Queue + Trigger Lambda ───────────────────
    const docIngestionDlq = new sqs.Queue(this, "SourcesDocIngestionDLQ", {
      queueName: this.prefixed("sources-doc-ingestion-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });
    // Every receive counts toward maxReceiveCount, including one the Lambda
    // poller takes and never hands to the trigger, and each such miss hides the
    // message for the whole visibility timeout. So the timeout is 6x the
    // trigger's 30s rather than 15 minutes, and the budget absorbs several
    // misses: a redelivery is harmless, because the execution is named after
    // the run and cannot start twice.
    const docIngestionQueue = new sqs.Queue(this, "SourcesDocIngestionQueue", {
      queueName: this.prefixed("sources-doc-ingestion-queue"),
      visibilityTimeout: cdk.Duration.seconds(180),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      deadLetterQueue: { maxReceiveCount: 10, queue: docIngestionDlq },
    });

    const docTriggerFn = new lambda.Function(
      this,
      "SourcesDocIngestionTriggerFn",
      {
        functionName: this.prefixed("sources-doc-ingestion-trigger"),
        runtime: lambda.Runtime.PYTHON_3_12,
        architecture: lambda.Architecture.ARM_64,
        handler: "index.handler",
        code: bundlePython({
          srcDirs: [Paths.sourcesDocumentsTrigger, Paths.commonLib],
          requirementsFile: fromRoot(
            "packages/sources/documents/trigger/requirements.lock.txt",
          ),
          architecture: "arm64",
        }),
        environment: {
          STATE_MACHINE_ARN: docIngestionStateMachine.stateMachineArn,
          // The trigger registers each run's exact execution ARN on the source
          // item, under the run fence.
          SOURCES_TABLE: this.sourcesTable.tableName,
          INGESTION_QUEUE_URL: docIngestionQueue.queueUrl,
          MAX_ACTIVE_EXECUTIONS: docIngestionMaxConcurrency,
          // A deferred message is re-sent fresh, so a deferral does not count
          // toward the queue's maxReceiveCount (a poller miss still does).
          ADMISSION_RETRY_DELAY_SECONDS: "60",
          // Built from the resolved chat model ID — an inlined `us.`
          // profile assembled an ARN that does not exist outside the US, and the
          // trigger hands this string to the KG-build container via Step
          // Functions state, so the whole ingestion path inherited it. The helper
          // picks the right ARN shape: a bare in-region model id is a
          // foundation-model ARN, not an inference-profile one.
          BEDROCK_MODEL_ARN: bedrockModelArn(
            chatModelId,
            this.region,
            this.account,
          ),
          // Read only to resolve the namespace language for a message that
          // predates the API-side snapshot (queued before deploy or redriven
          // from the DLQ). Current messages carry it and need no read.
          NAMESPACES_TABLE: namespacesTableName,
        },
        timeout: cdk.Duration.seconds(30),
        memorySize: 128,
        vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [lambdaSecurityGroup],
      },
    );
    docIngestionStateMachine.grantStartExecution(docTriggerFn);
    // Minimal read of the namespace metadata item for pre-snapshot messages;
    // deliberately GetItem only, not grantReadData (Query/Scan/Batch).
    docTriggerFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ReadNamespaceLanguage",
        actions: ["dynamodb:GetItem"],
        resources: [namespacesTable.tableArn],
      }),
    );
    // Least privilege for the run fence: the
    // trigger only updates the source item (execution ARN, legacy-message run
    // adoption), so the grant names the table and not its indexes, which
    // table.grant() would add. It only stops executions of this state machine,
    // which it does when a run was superseded before its ARN was registered.
    // Scoped to the namespace partitions the source items live in, so the
    // admission semaphore below stays the only system item it can touch.
    docTriggerFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "IngestionRunSourceItems",
        actions: ["dynamodb:UpdateItem"],
        resources: [this.sourcesTable.tableArn],
        conditions: {
          "ForAllValues:StringLike": {
            "dynamodb:LeadingKeys": ["NS#*"],
          },
        },
      }),
    );
    docIngestionStateMachine.grantExecution(
      docTriggerFn,
      "states:StopExecution",
    );
    docIngestionStateMachine.grantExecution(
      docTriggerFn,
      "states:DescribeExecution",
    );
    // Only the admission semaphore item, never every tenant's source rows.
    docTriggerFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "DocIngestionAdmissionSemaphore",
        actions: ["dynamodb:GetItem", "dynamodb:UpdateItem"],
        resources: [this.sourcesTable.tableArn],
        conditions: {
          "ForAllValues:StringEquals": {
            "dynamodb:LeadingKeys": [DOC_INGESTION_SEMAPHORE_PK],
          },
        },
      }),
    );
    docIngestionQueue.grantSendMessages(docTriggerFn);
    docTriggerFn.addEventSource(
      new lambdaEventSources.SqsEventSource(docIngestionQueue, {
        batchSize: 1,
        maxConcurrency: 5,
      }),
    );

    // A dead-lettered message is a source left REGISTERED with no execution,
    // which the API can neither stop nor delete. This redrives it once, then
    // fails the source. Outside the VPC: it only reaches SQS and DynamoDB, and
    // must not share the trigger's ENI cold-start failure mode. The 25s timeout
    // stays under the DLQ's default 30s visibility timeout.
    const docIngestionDlqRecoveryFn = new lambda.Function(
      this,
      "DocIngestionDlqRecoveryFn",
      {
        functionName: this.prefixed("sources-doc-ingestion-dlq-recovery"),
        runtime: lambda.Runtime.PYTHON_3_12,
        architecture: lambda.Architecture.ARM_64,
        handler: "index.handler",
        code: bundlePython({
          srcDirs: [Paths.sourcesDocumentsIngestionDlq, Paths.commonLib],
          requirementsFile: fromRoot(
            "packages/sources/documents/trigger/requirements.lock.txt",
          ),
          architecture: "arm64",
        }),
        environment: {
          DOC_INGESTION_QUEUE_URL: docIngestionQueue.queueUrl,
          SOURCES_TABLE: this.sourcesTable.tableName,
        },
        timeout: cdk.Duration.seconds(25),
        memorySize: 128,
      },
    );
    docIngestionDlqRecoveryFn.addEventSource(
      new lambdaEventSources.SqsEventSource(docIngestionDlq, { batchSize: 1 }),
    );
    docIngestionQueue.grantSendMessages(docIngestionDlqRecoveryFn);
    docIngestionDlqRecoveryFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "FailNotAdmittedSourceItems",
        actions: ["dynamodb:UpdateItem"],
        resources: [this.sourcesTable.tableArn],
        conditions: {
          "ForAllValues:StringLike": {
            "dynamodb:LeadingKeys": ["NS#*"],
          },
        },
      }),
    );

    // A deferral re-sends a fresh message, so queue age and the DLQ never show
    // ingestion stalled behind slots the trigger cannot check. A waiting message
    // retries every minute, so 15 minutes of failures is not a passing blip.
    new logs.MetricFilter(this, "DocIngestionSlotReconciliationFailedFilter", {
      logGroup: docTriggerFn.logGroup,
      filterPattern: logs.FilterPattern.stringValue(
        "$.event",
        "=",
        "ingestion_slot_reconciliation_failed",
      ),
      metricNamespace: sourcesNamespace,
      metricName: "DocIngestionSlotReconciliationFailed",
      metricValue: "1",
    });
    const slotReconciliationAlarm = new cloudwatch.Alarm(
      this,
      "DocIngestionSlotReconciliationFailedAlarm",
      {
        alarmName: this.prefixed("doc-ingestion-slot-reconciliation-failed"),
        alarmDescription:
          "The document-ingestion trigger could not check whether the executions holding " +
          "its admission slots are still running (DescribeExecution failed), so waiting " +
          "ingestions may never start. Search the sources-doc-ingestion-trigger logs for " +
          "ingestion_slot_reconciliation_failed for the error code, and check the " +
          "semaphore item (PK SYSTEM#DOC_INGESTION) against the running executions.",
        metric: new cloudwatch.Metric({
          namespace: sourcesNamespace,
          metricName: "DocIngestionSlotReconciliationFailed",
          statistic: "Sum",
          period: cdk.Duration.minutes(5),
        }),
        threshold: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 3,
        datapointsToAlarm: 3,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    if (props.alarmAction) {
      props.alarmAction.addAlarmActions({
        alarm: slotReconciliationAlarm,
        action: props.alarmAction,
      });
    }

    // Sources API Lambda — unified CRUD for all source types
    const sourcesApiFn = new lambda.Function(this, "SourcesApiFn", {
      functionName: this.prefixed("sources-api"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "coa_sources.api.sources_handler.handler",
      code: bundlePython({
        srcDirs: [
          // Full src/ tree needed: handler delegates to database/ and documents/ submodules
          fromRoot("packages/sources/src"),
          Paths.commonLib,
          Paths.smithyGeneratedControlPlanePythonServer,
        ],
        requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
        architecture: "arm64",
      }),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSecurityGroup],
      environment: {
        SOURCES_TABLE: this.sourcesTable.tableName,
        SOURCE_SCAN_JOBS_TABLE: this.sourceScanJobsTable.tableName,
        NAMESPACES_TABLE: namespacesTableName,
        SCAN_QUEUE_URL: dbScanQueue.queueUrl,
        GRAPH_VERIFY_QUEUE_URL: graphVerify.queue.queueUrl,
        INGESTION_QUEUE_URL: docIngestionQueue.queueUrl,
        REVIEW_QUEUE_URL: bulkReviewQueue.queueUrl,
        // Database-source deletes hand their unbounded DataZone teardown here.
        // Unset would make the API finish inline instead (its old behaviour).
        SOURCE_DELETE_QUEUE_URL: sourceDeleteQueue.queueUrl,
        BUCKET_NAME: sourcesBucket.bucketName,
        DELETION_STATE_MACHINE_ARN: docDeletionStateMachine.stateMachineArn,
        RUN_CLEANUP_STATE_MACHINE_ARN:
          docRunCleanupStateMachine.stateMachineArn,
        ALLOWED_ORIGIN: allowedOrigin,
        SMUS_DOMAIN_ID: domainId,
        PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
        FEDERATION_PROVISIONER_ROLE_ARN: federationProvisionerFn.role!.roleArn,
        // Names the principal whose Lake Formation grant a GLUE_DATABASE delete
        // revokes. The API has no `ssm:GetParameter` on this path of its own and
        // does not need one: it reads the parameter through the federation
        // provisioner session it already assumes for teardown, which is the
        // principal allowed to read it and the only one able to revoke.
        CONSUMER_QUERY_ROLE_SSM_PARAM: serveRuntimeRoleArnParam,
        // Feeds `_build_catalog_name`, which derives the per-source Athena
        // data-catalog name registered at source create. Without it the handler
        // falls back to its hard-coded `coa-dev-` default in every environment.
        RESOURCE_PREFIX: this.prefixed(""),
        // BARE prefix (not `{prefix}-{env}-`) — keys the `{prefix}:namespace` tag on
        // every resource this role checks at registration: a JDBC credential secret,
        // a document source bucket, and a Glue database's ownership. Checking at
        // create time is what tells a customer then, rather than by a failed scan.
        // Must equal the prefix in `nsTagKey` above, which the IAM conditions are
        // written against. Inferring it from RESOURCE_PREFIX would put the
        // environment in the key (`coa-prod:namespace`), hiding a dev-tagged
        // resource from prod.
        RESOURCE_TAG_PREFIX: resolveContext(this.node).prefix,
        // Parameter-path PREFIX the API writes one parameter per Databricks
        // source under, named after the derived Athena catalog name. The shared
        // connector resolves the same name from the catalog it was invoked under.
        // Carries the environment for the reason above the constant.
        DATABRICKS_CONFIG_SSM_PREFIX: databricksSourcesConfigPrefix,
        // The parameter NAME, not its value. The Databricks connector is deployed
        // from its own CDK app, so its function ARN does not exist at this stack's
        // synth; the API resolves it per source-create and fails the create when it
        // is absent, which is what makes a half-applied release loud at submit
        // rather than latent until first query.
        //
        // No environment-name variable alongside these two: the API derives its
        // `deploymentId` from RESOURCE_PREFIX above by stripping the trailing
        // hyphen, and both parameter paths arrive whole.
        DATABRICKS_CONNECTOR_ARN_SSM_PARAM: databricksConnectorArnParamName,
      },
    });

    this.sourcesTable.grantReadWriteData(sourcesApiFn);
    // CreateSource is retry-safe with a caller-supplied clientToken.
    grantIdempotencyTable(this, sourcesApiFn);
    // Registration verifies that a caller-named bucket carries the
    // `{prefix}:namespace` tag authorizing this namespace, so the customer is told
    // at create time instead of discovering it as a failed scan. Tag metadata
    // only here, and sources-api reads no customer object data (nothing under
    // `raw/*`). Its one s3:GetObject is the narrowly-scoped re-scan backup
    // metadata read granted below (`rescan-backup/*`), which the tables API needs
    // to render the old-vs-new diff panel.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ReadSourceBucketTags",
        actions: ["s3:GetBucketTagging"],
        resources: ["*"],
      }),
    );
    // On delete, sources-api assumes the federation provisioner's role (a Lake
    // Formation admin able to DROP the federated catalog) to run teardown.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "AssumeFederationProvisionerRole",
        actions: ["sts:AssumeRole"],
        resources: [federationProvisionerFn.role!.roleArn],
      }),
    );
    (federationProvisionerFn.role as iam.Role).assumeRolePolicy?.addStatements(
      new iam.PolicyStatement({
        actions: ["sts:AssumeRole"],
        principals: [sourcesApiFn.grantPrincipal],
      }),
    );
    this.sourceScanJobsTable.grantReadWriteData(sourcesApiFn);
    namespacesTable.grantReadWriteData(sourcesApiFn);
    dbScanQueue.grantSendMessages(sourcesApiFn);
    graphVerify.queue.grantSendMessages(sourcesApiFn);
    docIngestionQueue.grantSendMessages(sourcesApiFn);
    bulkReviewQueue.grantSendMessages(sourcesApiFn);
    sourceDeleteQueue.grantSendMessages(sourcesApiFn);
    docDeletionStateMachine.grantStartExecution(sourcesApiFn);
    // StopSourceIngestion: stop the run's own ingestion execution, whose
    // ARN the trigger stored, and start the run cleanup. Neither ListExecutions
    // nor a cleanup stop is granted.
    docIngestionStateMachine.grantExecution(
      sourcesApiFn,
      "states:StopExecution",
    );
    docRunCleanupStateMachine.grantStartExecution(sourcesApiFn);
    // A restart that finds its attempt's name taken reads whether that execution
    // is still running before it moves the source to the next attempt.
    docRunCleanupStateMachine.grantExecution(
      sourcesApiFn,
      "states:DescribeExecution",
    );
    projectAccessRole.grantAssumeRole(sourcesApiFn.role!);

    // DataZone Search/Get/Delete for tables tab and source deletion
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "datazone:Search",
          "datazone:GetAsset",
          "datazone:DeleteAsset",
        ],
        resources: [
          `arn:aws:datazone:${this.region}:${this.account}:domain/${domainId}`,
          `arn:aws:datazone:${this.region}:${this.account}:domain/${domainId}/*`,
        ],
      }),
    );

    // Read-only tag lookup for the Glue namespace-ownership check at
    // source-create. `catalogId`/`databaseName` arrive from the caller and decide
    // what discovery will read, so create refuses a database whose owner has not
    // tagged it for the caller's namespace (see
    // coa_sources.database.glue_ownership).
    //
    // `glue:GetDatabase` is NOT optional here, however much this would prefer to be
    // a tag read alone: Glue authorizes `GetTags` on a database ARN against
    // `glue:GetDatabase` on the CATALOG as well, so GetTags by itself yields
    //   "not authorized to perform: glue:GetDatabase on resource: ...:catalog"
    // and the check — which fails closed — then refuses every legitimate source.
    // Verified end-to-end in a live account; the narrower policy this originally
    // shipped with made every Glue-source create return 403.
    //
    // The residual is that the control plane can read database metadata (name,
    // description, location URI) account-wide. That is strictly more than reading
    // the authorization, and it is the minimum AWS permits for reading it. It is
    // still metadata only: no table schemas, no Lake Formation grant, no data.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "GlueOwnershipTagRead",
        actions: ["glue:GetTags", "glue:GetDatabase"],
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:database/*`,
        ],
      }),
    );

    // Athena data-catalog lifecycle for custom-connector (CUSTOM_CONNECTOR)
    // sources: sources-api registers a `LAMBDA`-type catalog at source-create
    // time and deletes it at teardown, so create and delete stay co-located on
    // the control-plane role. `GetDataCatalog` is required because registration
    // is made idempotent by a get-then-create check — `CreateDataCatalog`
    // declares no `AlreadyExistsException`, so a duplicate name is a 400
    // indistinguishable from a malformed request.
    //
    // The registrar derives the catalog name with
    // `glue_connection_provisioner.build_catalog_name`
    // (`{sanitizedPrefix}ds_{sha256(sourceId)[:16]}`) — the same derivation the
    // federated-JDBC path uses — which is what lets `fedResourcePrefix` scope
    // this to catalogs this deployment created rather than every catalog in the
    // account. The coupling fails closed in both directions: any other
    // derivation, or a `RESOURCE_PREFIX` that disagrees with `prefixed("")`,
    // turns every `CreateDataCatalog` into an AccessDenied that reads as a
    // policy defect rather than a naming one.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "AthenaDataCatalogLifecycle",
        actions: [
          "athena:CreateDataCatalog",
          "athena:DeleteDataCatalog",
          "athena:GetDataCatalog",
        ],
        resources: [
          `arn:aws:athena:${this.region}:${this.account}:datacatalog/${fedResourcePrefix}*`,
        ],
      }),
    );

    // Tag the data catalog with `coa:sourceId` at create, and read the tags back at
    // delete. Not decoration — it is the ownership check for this catalog class.
    //
    // `register_lambda_catalog` establishes ownership by comparing catalog type plus
    // the SET OF HANDLER ARNS, which discriminated correctly while every source had
    // its own connector Lambda. The Databricks sub-type shares ONE handler ARN across
    // every source, so that comparison is trivially true for any Databricks catalog,
    // and `delete_lambda_catalog` deletes by name with no ownership check at all — so
    // one source's teardown could remove another's catalog. The tag is the only thing
    // left that distinguishes them, and `GetDataCatalog` does not return tags, hence
    // `ListTagsForResource` as a separate call.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "AthenaDataCatalogTagging",
        actions: ["athena:TagResource", "athena:ListTagsForResource"],
        resources: [
          `arn:aws:athena:${this.region}:${this.account}:datacatalog/${fedResourcePrefix}*`,
        ],
      }),
    );

    // Read the custom connector's `<prefix>:namespace` binding tag at
    // source-create. Create refuses a connector whose function is not tagged for
    // the caller's namespace before storing the source row or registering the
    // Athena data catalog (see coa_sources.database.connector_binding). The
    // account stays a wildcard because the connector lives in the customer's
    // account; a cross-account connector's owner also allows lambda:ListTags to
    // this role in the function's resource policy. Read-only, no `aws:CalledVia`.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "CustomConnectorBindingTagRead",
        actions: ["lambda:ListTags"],
        resources: [`arn:aws:lambda:${this.region}:*:function:*`],
      }),
    );

    // Per-source Databricks configuration: the only write scope on this subtree in the
    // deployment. Integrity matters here: the parameter tells the shared connector which
    // secret and warehouse to use, so repointing it repoints a source at another source's
    // credential. Only PutParameter and DeleteParameter are granted (not the plural
    // `DeleteParameters`, not tagging): nothing calls them, and the name is a pure function
    // of the source id with `Overwrite=False`, so the sole writer is the sole deleter.
    // The scope is `sources/*`, not `databricks/*`: the connector ARN lives under
    // `deployment/`. SSM parameter ARNs have no slash after `parameter`. The
    // UnexpectedConnectorParameterWrite alarm detects the write but needs a CloudTrail
    // trail logging management events in this account and region; this repo creates none.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "DatabricksSourceConfigWrite",
        actions: ["ssm:PutParameter", "ssm:DeleteParameter"],
        resources: [
          `arn:aws:ssm:${this.region}:${this.account}:parameter${databricksSourcesConfigPrefix}/*`,
        ],
      }),
    );

    // Resolve the Databricks connector's function ARN at source-create, so
    // `athena:CreateDataCatalog` can point the catalog at it. One parameter, read
    // only — the connector's own CloudFormation stack is the sole writer under
    // `deployment/`, and this role must not reach it, per the split above.
    // Symmetrically, this statement must not reach `sources/`: it is the read half
    // of a pair whose whole point is that neither half covers the other's subtree.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ReadDatabricksConnectorArnParam",
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:${this.region}:${this.account}:parameter${databricksConnectorArnParamName}`,
        ],
      }),
    );

    // Validate the customer's credential-access role at source-create by assuming it,
    // so a misconfigured trust policy fails at submit with a specific message instead
    // of arriving as an opaque AccessDenied at first scan. See
    // `assumeDatasourceAccessRoleStatement` for why there is no account restriction.
    sourcesApiFn.addToRolePolicy(
      this.assumeDatasourceAccessRoleStatement(
        "AssumeRoleDatasourceAccessValidation",
      ),
    );

    // Narrowed once, here, because two things downstream need the ROLE rather than the
    // function: the parameter published for a customer's trust policy, and the
    // write-audit allowlist below. Both are security-relevant enough that failing the
    // synth beats carrying a placeholder.
    const sourcesApiRole = sourcesApiFn.role;
    if (!sourcesApiRole) {
      throw new Error(
        "SourcesApiFn has no execution role, so neither the principal a customer's " +
          "datasource-access role must trust nor the parameter-write allowlist can be " +
          "derived.",
      );
    }

    // PINNED, because a Databricks source's credential-access role names this ARN by hand in its
    // trust policy. CloudFormation replaces a role on a RoleName or Path change — so a construct-id
    // rename or a stack delete/recreate would hand every customer in the fleet a stale principal at
    // once, and the only symptom is `AccessDenied` at the next source create.
    //
    // L1 rather than a role of our own passed to `lambda.Function`: the L2 attaches
    // AWSLambdaBasicExecutionRole and AWSLambdaVPCAccessExecutionRole only to the role it creates
    // itself, so supplying one would silently drop both from a VPC-bound function.
    const cfnSourcesApiRole = sourcesApiRole.node.defaultChild;
    if (!(cfnSourcesApiRole instanceof iam.CfnRole)) {
      throw new Error(
        "SourcesApiFn's execution role was not created by this stack, so its name cannot be " +
          "pinned — and a customer's trust policy names it. Pin it where the role is created.",
      );
    }
    cfnSourcesApiRole.roleName = this.prefixed("sources-api-role");

    // UnexpectedConnectorParameterWrite — the only detection for a repoint
    //
    // The sole detection for its threat: a repointed parameter resolves successfully, so
    // `ConnectorConfigResolutionFailures` stays silent. Requires a CloudTrail trail logging
    // management events in this account and region (EventBridge only sees
    // `ssm:PutParameter` via CloudTrail); this repo creates none, and without one the rule
    // matches nothing, as the alarm description says.
    // Two rules, because `DeleteParameters` (plural) is a distinct event name whose
    // request carries `names`, a list, where the singular forms carry `name`; one pattern
    // naming both keys would match nothing.
    const parameterAuditLogGroup = new logs.LogGroup(
      this,
      "DatabricksParameterAuditLogGroup",
      {
        // `/aws/events/` prefix: the conventional home for EventBridge log targets,
        // and what keeps the delivery resource policy narrow.
        logGroupName: `/aws/events/${this.prefixed("databricks-parameter-writes")}`,
        // A year, not a month: this is the audit record an investigation reads to
        // decide whether a write was a repoint, so it has to outlive the incident.
        retention: logs.RetentionDays.ONE_YEAR,
        removalPolicy:
          this.envName === "prod"
            ? cdk.RemovalPolicy.RETAIN
            : cdk.RemovalPolicy.DESTROY,
      },
    );

    // EVERY write under the path is logged, legitimate ones included: the allowlist is
    // applied by the metric filter below, not by the rule. `anything-but` in an event
    // pattern does NOT match an ABSENT key, so a writer with no `sessionContext` (an
    // IAM user, or a root call) — the most suspicious principal of the set — would be
    // silently exempted by a pattern-level allowlist. CloudWatch Logs filter syntax can
    // say `NOT EXISTS`, so the allowlist goes where absence is expressible.
    const parameterWritePathPrefix = `${databricksSourcesConfigPrefix}/`;
    const parameterAuditTarget = new targets.CloudWatchLogGroup(
      parameterAuditLogGroup,
    );
    const parameterWriteRuleDescription =
      "Records every write under the Databricks per-source config path for " +
      "UnexpectedConnectorParameterWrite. Requires a CloudTrail trail logging " +
      "management events in this account and region; this stack creates none.";

    new events.Rule(this, "DatabricksParameterWriteRule", {
      ruleName: this.prefixed("databricks-parameter-writes"),
      description: parameterWriteRuleDescription,
      eventPattern: {
        source: ["aws.ssm"],
        detailType: ["AWS API Call via CloudTrail"],
        detail: {
          eventSource: ["ssm.amazonaws.com"],
          eventName: ["PutParameter", "DeleteParameter"],
          requestParameters: {
            name: events.Match.prefix(parameterWritePathPrefix),
          },
        },
      },
      targets: [parameterAuditTarget],
    });

    // The batch form, which would otherwise escape the rule entirely: a different
    // event name and `names` as a list. EventBridge content filters match if ANY
    // element of a list matches, so one prefix matcher covers a batch that mixes
    // paths — the interesting case, since a batch delete touching one parameter
    // under this path is exactly what a repoint's cleanup would look like.
    new events.Rule(this, "DatabricksParameterBatchDeleteRule", {
      ruleName: this.prefixed("databricks-parameter-batch-deletes"),
      description: parameterWriteRuleDescription,
      eventPattern: {
        source: ["aws.ssm"],
        detailType: ["AWS API Call via CloudTrail"],
        detail: {
          eventSource: ["ssm.amazonaws.com"],
          eventName: ["DeleteParameters"],
          requestParameters: {
            names: events.Match.prefix(parameterWritePathPrefix),
          },
        },
      },
      targets: [parameterAuditTarget],
    });

    // An allowlist rather than a single expected principal: the sources-API role, which
    // writes here in normal operation, plus the CDK CloudFormation execution role so a
    // future stack-managed parameter under this path does not alarm on every deploy.
    // The qualifier is overridable, since it is not guaranteed to be the default.
    //
    // `NOT EXISTS` first, and it is the load-bearing clause: a principal with no
    // `sessionContext` — an IAM user, a root call — is NOT covered by the `!=` terms,
    // because a comparison against an absent field is false. Without it the filter
    // would exempt exactly the callers least likely to be legitimate.
    const cfnExecRoleName =
      (this.node.tryGetContext("cdk_cfn_exec_role_name") as
        | string
        | undefined) ??
      `cdk-${cdk.DefaultStackSynthesizer.DEFAULT_QUALIFIER}-cfn-exec-role-${this.account}-${this.region}`;
    const issuerField =
      "$.detail.userIdentity.sessionContext.sessionIssuer.userName";
    const unexpectedWriteMetric = new logs.MetricFilter(
      this,
      "DatabricksUnexpectedParameterWriteFilter",
      {
        logGroup: parameterAuditLogGroup,
        metricNamespace: sourcesNamespace,
        metricName: "UnexpectedConnectorParameterWrite",
        metricValue: "1",
        filterPattern: logs.FilterPattern.literal(
          `{ (${issuerField} NOT EXISTS) ` +
            `|| ((${issuerField} != "${sourcesApiRole.roleName}") ` +
            `&& (${issuerField} != "${cfnExecRoleName}")) }`,
        ),
      },
    ).metric({ statistic: "Sum", period: cdk.Duration.minutes(5) });

    const unexpectedWriteAlarm = new cloudwatch.Alarm(
      this,
      "DatabricksUnexpectedParameterWriteAlarm",
      {
        alarmName: this.prefixed("databricks-unexpected-parameter-write"),
        alarmDescription:
          "A principal outside the allowlist wrote or deleted a Databricks per-source " +
          "config parameter. Treat as a potential cross-source credential repoint: " +
          "compare the parameter's credentialSecretArn and namespaceId " +
          "against the source record before dismissing. A repoint resolves " +
          "SUCCESSFULLY, so no other metric can see it. NOTE: this alarm depends on a " +
          "CloudTrail trail logging management events in this account and region, " +
          "which this stack does not create — in an account without one it never " +
          "fires and the parameter write scope on the sources-API role is the only " +
          "control.",
        metric: unexpectedWriteMetric,
        threshold: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 1,
        // A write is a discrete event, so "no data" is the normal state and must not
        // read as a breach.
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    // Records and alarms today; notifies the moment a deployment supplies an action.
    // `alarmAction` is undefined in `bin/app.ts`, and blocking a detection
    // on a notification channel that does not exist yet would leave the gap open.
    if (props.alarmAction) {
      props.alarmAction.addAlarmActions({
        alarm: unexpectedWriteAlarm,
        action: props.alarmAction,
      });
    }
    // A cluster claim whose release failed locks the cluster for every other namespace and nothing reaps it,
    // so verify's and the delete path's release failures are counted from their logs, as one metric.
    for (const [id, fn] of [
      ["GraphVerify", graphVerify.fn],
      ["SourcesApi", sourcesApiFn],
      ["SourceDeleteWorker", sourceDeleteWorkerFn],
    ] as const) {
      new logs.MetricFilter(this, `${id}ClaimReleaseFailedFilter`, {
        logGroup: fn.logGroup,
        filterPattern: logs.FilterPattern.stringValue(
          "$.event",
          "=",
          "graph_cluster_claim_release_failed",
        ),
        metricNamespace: sourcesNamespace,
        metricName: "GraphClusterClaimReleaseFailed",
        metricValue: "1",
      });
    }
    const claimReleaseFailures = new cloudwatch.Metric({
      namespace: sourcesNamespace,
      metricName: "GraphClusterClaimReleaseFailed",
      statistic: "Sum",
      period: cdk.Duration.minutes(5),
    });
    const claimReleaseAlarm = new cloudwatch.Alarm(
      this,
      "GraphClusterClaimReleaseFailedAlarm",
      {
        alarmName: this.prefixed("graph-cluster-claim-release-failed"),
        alarmDescription:
          "A Neptune cluster claim could not be released after a failed verify or a source delete, so the " +
          "cluster stays registered to that namespace. Search the graph-verify, sources-api and " +
          "sources-delete-worker logs for " +
          "graph_cluster_claim_release_failed and delete the GRAPHCLUSTER# claim row if no source uses it.",
        metric: claimReleaseFailures,
        threshold: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 1,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    if (props.alarmAction) {
      props.alarmAction.addAlarmActions({
        alarm: claimReleaseAlarm,
        action: props.alarmAction,
      });
    }
    // Explicit TransactWriteItems grant (grantReadWriteData covers it but be explicit for audit)
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:TransactWriteItems"],
        resources: [
          this.sourcesTable.tableArn,
          this.sourceScanJobsTable.tableArn,
        ],
      }),
    );

    // Pre-signed PUT URLs for document uploads
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:PutObject"],
        resources: [`${sourcesBucket.bucketArn}/*/raw/*`],
      }),
    );

    // Namespace-binding check for JDBC credential secrets. At source
    // registration the API reads the secret's TAGS (DescribeSecret — metadata
    // only, never GetSecretValue) to require a `{prefix}:namespace` tag LISTING the
    // registering namespace, so a source can only be registered against a
    // credential secret bound to its own namespace. Scoped to in-account
    // secrets: cross-account credential secrets are gated by the customer's own
    // resource policy + assume-role, not by tags this deployment cannot set.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "DescribeSecretForNamespaceBinding",
        actions: ["secretsmanager:DescribeSecret"],
        // Region-wildcard, in-account: matches the region-wildcard read grants
        // on the discovery/federated roles, so a same-account secret in another
        // region can still be verified at registration (the binding check calls
        // DescribeSecret in the secret's own region).
        resources: [`arn:aws:secretsmanager:*:${this.account}:secret:*`],
      }),
    );

    // Re-scan backup blob: the tables API reads the pre-rescan pre-image to
    // render the old-vs-new diff panel and the removed-item sets under
    // RESCAN_REVIEW, and rewrites it when a steward keeps a flagged removal.
    // Without GetObject here the diff read fails closed (rescan_diff_backup_read_failed)
    // and the diff panel never renders.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:GetObject", "s3:PutObject"],
        resources: [`${sourcesBucket.bucketArn}/*/rescan-backup/*`],
      }),
    );

    // Without ListBucket, GetObject on an absent key returns AccessDenied instead of
    // NoSuchKey. An absent backup blob is a normal state (a no-drift re-scan writes none),
    // so the read helper's absent-key branch must be able to fire. No `s3:prefix`
    // condition: it governs ListObjects, and the 403-vs-404 choice for GetObject is not
    // guaranteed to honour it.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:ListBucket"],
        resources: [sourcesBucket.bucketArn],
      }),
    );

    // ── Recurring rescan schedules (EventBridge Scheduler) ───────────
    // Each scheduled source gets a schedule in this group that fires a
    // SCHEDULED rescan by invoking this same Sources API Lambda with a
    // synthetic {"scheduledRescan": true, ...} payload (no separate invoker
    // function). A scoped execution role lets the scheduler invoke the Lambda;
    // the API Lambda itself manages the per-source schedules at runtime.
    const rescanScheduleGroupName = this.prefixed("sources-rescan");
    const rescanScheduleArnPattern = this.formatArn({
      service: "scheduler",
      resource: "schedule",
      resourceName: `${rescanScheduleGroupName}/*`,
      arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
    });
    new scheduler.CfnScheduleGroup(this, "RescanScheduleGroup", {
      name: rescanScheduleGroupName,
    });

    const rescanSchedulerRole = new iam.Role(this, "RescanSchedulerRole", {
      roleName: this.prefixed("sources-rescan-scheduler"),
      assumedBy: new iam.ServicePrincipal("scheduler.amazonaws.com"),
      description:
        "Assumed by EventBridge Scheduler to invoke the Sources API Lambda for recurring rescans.",
    });
    sourcesApiFn.grantInvoke(rescanSchedulerRole);

    // The API Lambda creates/updates/deletes the per-source schedules within
    // the group and passes the scheduler role to them (least privilege: scoped
    // to this group's schedules and to passing only the scheduler role).
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ManageRescanSchedules",
        actions: [
          "scheduler:CreateSchedule",
          "scheduler:UpdateSchedule",
          "scheduler:DeleteSchedule",
          "scheduler:GetSchedule",
        ],
        resources: [rescanScheduleArnPattern],
      }),
    );
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "PassRescanSchedulerRole",
        actions: ["iam:PassRole"],
        resources: [rescanSchedulerRole.roleArn],
        conditions: {
          StringEquals: { "iam:PassedToService": "scheduler.amazonaws.com" },
        },
      }),
    );

    sourcesApiFn.addEnvironment(
      "RESCAN_SCHEDULE_GROUP",
      rescanScheduleGroupName,
    );
    // Construct the target ARN from the known function name rather than
    // sourcesApiFn.functionArn — a Lambda cannot reference its own ARN in its
    // own environment (CloudFormation circular dependency).
    sourcesApiFn.addEnvironment(
      "RESCAN_TARGET_ARN",
      this.formatArn({
        service: "lambda",
        resource: "function",
        resourceName: this.prefixed("sources-api"),
        arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
      }),
    );
    sourcesApiFn.addEnvironment(
      "RESCAN_SCHEDULE_ROLE_ARN",
      rescanSchedulerRole.roleArn,
    );

    // ── Event-driven rescans (Glue Data Catalog changes) ─────────────
    // Per-source EventBridge rules (created at runtime by the API Lambda) match
    // a source's Glue catalog changes and route them to this SQS queue; a
    // consumer Lambda drains it into EVENT rescans. SQS-as-target avoids
    // per-rule Lambda permission churn — the queue policy grants EventBridge.
    const glueEventDlq = new sqs.Queue(this, "GlueEventDlq", {
      queueName: this.prefixed("sources-glue-event-dlq"),
      enforceSSL: true,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      retentionPeriod: cdk.Duration.days(14),
    });
    const glueEventQueue = new sqs.Queue(this, "GlueEventQueue", {
      queueName: this.prefixed("sources-glue-event-queue"),
      enforceSSL: true,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      // 6x the consumer's 30s timeout, per AWS guidance: leaves retry headroom
      // so a redrive cannot race a still-running invocation.
      visibilityTimeout: cdk.Duration.seconds(180),
      deadLetterQueue: { queue: glueEventDlq, maxReceiveCount: 5 },
    });
    // The API Lambda names every per-source rule `<prefix>-<sourceId>` and puts
    // it on the default event bus (no EventBusName), whose rule ARNs are
    // `rule/<name>`. One ARN pattern serves both the queue policy and the API
    // Lambda's rule-management grant below, so the two cannot drift: a rule the
    // Lambda may create is exactly a rule the queue accepts.
    const glueEventRulePrefix = this.prefixed("glue-rescan");
    const glueEventRuleArnPattern = this.formatArn({
      service: "events",
      resource: "rule",
      resourceName: `${glueEventRulePrefix}-*`,
      arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
    });
    // Allow only this deployment's Glue re-scan rules to deliver to the queue.
    // The account check alone admitted any rule anyone in the account created.
    glueEventQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: "AllowEventBridgeSend",
        effect: iam.Effect.ALLOW,
        principals: [new iam.ServicePrincipal("events.amazonaws.com")],
        actions: ["sqs:SendMessage"],
        resources: [glueEventQueue.queueArn],
        conditions: {
          StringEquals: { "aws:SourceAccount": this.account },
          ArnLike: { "aws:SourceArn": glueEventRuleArnPattern },
        },
      }),
    );

    const glueEventRescanFn = new lambda.Function(this, "GlueEventRescanFn", {
      functionName: this.prefixed("sources-glue-event-rescan"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "coa_sources.database.glue_event_rescan_handler.handler",
      code: bundlePython({
        srcDirs: [
          fromRoot("packages/sources/src"),
          Paths.commonLib,
          Paths.smithyGeneratedControlPlanePythonServer,
        ],
        requirementsFile: fromRoot("packages/sources/requirements.lock.txt"),
        architecture: "arm64",
      }),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSecurityGroup],
      environment: {
        SOURCES_TABLE: this.sourcesTable.tableName,
        SOURCE_SCAN_JOBS_TABLE: this.sourceScanJobsTable.tableName,
        SCAN_QUEUE_URL: dbScanQueue.queueUrl,
        // The re-scan entry point returns an API-shaped response, and
        // api_response raises without this. No HTTP caller here.
        ALLOWED_ORIGIN: allowedOrigin,
        // The shared re-scan path snapshots the namespace language from the
        // namespace item before it takes the lock, as manual and scheduled
        // re-scans do. Without it every EVENT re-scan fails.
        NAMESPACES_TABLE: namespacesTableName,
      },
    });
    this.sourcesTable.grantReadWriteData(glueEventRescanFn);
    this.sourceScanJobsTable.grantReadWriteData(glueEventRescanFn);
    // Reads only the namespace metadata item for the language snapshot;
    // deliberately GetItem only, not grantReadData (Query/Scan/Batch).
    glueEventRescanFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ReadNamespaceLanguage",
        actions: ["dynamodb:GetItem"],
        resources: [namespacesTable.tableArn],
      }),
    );
    dbScanQueue.grantSendMessages(glueEventRescanFn);
    glueEventRescanFn.addEventSource(
      new lambdaEventSources.SqsEventSource(glueEventQueue, {
        batchSize: 10,
        // The handler reports per-message failures. Without this, one bad
        // message in a batch of ten is deleted along with the nine good ones
        // and the DLQ never sees it.
        reportBatchItemFailures: true,
        // Matches the other scan-triggering queues. Each message can start a
        // scan, so unbounded fan-out here races the rescan status lock.
        maxConcurrency: 5,
      }),
    );

    // The API Lambda manages per-source Glue-event rules (scoped to the rule
    // name prefix). SQS delivery is authorized by the queue policy above, so no
    // target role / PassRole is needed.
    sourcesApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ManageGlueEventRules",
        actions: [
          "events:PutRule",
          "events:PutTargets",
          "events:DeleteRule",
          "events:RemoveTargets",
          "events:DescribeRule",
        ],
        resources: [glueEventRuleArnPattern],
      }),
    );
    sourcesApiFn.addEnvironment(
      "GLUE_EVENT_QUEUE_ARN",
      glueEventQueue.queueArn,
    );
    sourcesApiFn.addEnvironment("GLUE_EVENT_RULE_PREFIX", glueEventRulePrefix);

    // A trigger that outlives its source is removed by whichever Lambda finds
    // it: the consumer on a Glue event, the delete worker before the row goes.
    const removeGlueEventRules = new iam.PolicyStatement({
      sid: "RemoveGlueEventRules",
      actions: ["events:DeleteRule", "events:RemoveTargets"],
      resources: [glueEventRuleArnPattern],
    });
    for (const fn of [glueEventRescanFn, sourceDeleteWorkerFn]) {
      fn.addToRolePolicy(removeGlueEventRules);
      fn.addEnvironment("GLUE_EVENT_RULE_PREFIX", glueEventRulePrefix);
    }
    sourceDeleteWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "DeleteRescanSchedules",
        actions: ["scheduler:DeleteSchedule"],
        resources: [rescanScheduleArnPattern],
      }),
    );
    sourceDeleteWorkerFn.addEnvironment(
      "RESCAN_SCHEDULE_GROUP",
      rescanScheduleGroupName,
    );

    // ── Stop and run cleanup alarms ──
    // The metrics are EMF from the sources API and run cleanup Lambdas. Each is a
    // discrete event, so missing data is the normal state.
    // FencedWriteRejected carries a Writer dimension, and
    // an alarm on the bare name would match none of it, so it sums the writers:
    // the sources API and run cleanup Lambdas (EMF), and the KG build task,
    // whose awslogs output is not EMF-extracted, through a filter on its
    // `fenced_write_rejected` log line (it carries writer="kg_build").
    new logs.MetricFilter(this, "DocKgBuildFencedWriteRejectedFilter", {
      logGroup: kgBuildLogGroup,
      metricNamespace: sourcesNamespace,
      metricName: "FencedWriteRejected",
      filterPattern: logs.FilterPattern.stringValue(
        "$.event",
        "=",
        "fenced_write_rejected",
      ),
      metricValue: "1",
      dimensions: { Writer: "$.writer" },
    });
    const fencedWriteRejected = (writer: string): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: sourcesNamespace,
        metricName: "FencedWriteRejected",
        dimensionsMap: { Writer: writer },
        statistic: "Sum",
        period: cdk.Duration.hours(1),
      });
    const stopAlarmSpecs: {
      id: string;
      metricName: string;
      metric: cloudwatch.IMetric;
      threshold: number;
      description: string;
      title: string;
    }[] = [
      {
        id: "DocRunCleanupFailedAlarm",
        metricName: "RunCleanupFailed",
        metric: new cloudwatch.Metric({
          namespace: sourcesNamespace,
          metricName: "RunCleanupFailed",
          statistic: "Sum",
          period: cdk.Duration.minutes(5),
        }),
        threshold: 1,
        description:
          "A run cleanup failed. The source is STOP_FAILED, and the rows the stopped run wrote stay in the graph until a stop is retried or the source is deleted. Answers keep coming from the last committed run and do not use the stopped run's passages.",
        title: "Run cleanups failed",
      },
      {
        id: "DocStopFailedAlarm",
        metricName: "StopFailed",
        metric: new cloudwatch.Metric({
          namespace: sourcesNamespace,
          metricName: "StopFailed",
          statistic: "Sum",
          period: cdk.Duration.minutes(5),
        }),
        threshold: 1,
        description:
          "A document source entered STOP_FAILED: its stopped run's data could not be removed.",
        title: "Sources entering STOP_FAILED",
      },
      {
        id: "DocStopToQuiescentAlarm",
        metricName: "StopToQuiescentSeconds",
        metric: new cloudwatch.Metric({
          namespace: sourcesNamespace,
          metricName: "StopToQuiescentSeconds",
          statistic: "p95",
          period: cdk.Duration.hours(1),
        }),
        threshold: 1800,
        description:
          "p95 time from an accepted stop to verified cleanup is above 30 minutes. A stopped preprocessing task exits within its 30 s ECS stop timeout, inside the cleanup's quiescence wait; the staging step retries, for up to 31 minutes, only when a staging write lands after its delete.",
        title: "Stop to verified cleanup (p95 seconds)",
      },
      {
        id: "DocFencedWriteRejectedAlarm",
        metricName: "FencedWriteRejected",
        metric: new cloudwatch.MathExpression({
          expression: "FILL(api, 0) + FILL(cleanup, 0) + FILL(kg, 0)",
          usingMetrics: {
            api: fencedWriteRejected("StopApi"),
            cleanup: fencedWriteRejected("RunCleanup"),
            kg: fencedWriteRejected("kg_build"),
          },
          period: cdk.Duration.hours(1),
          label: "FencedWriteRejected",
        }),
        threshold: 5,
        description:
          "Run-fenced writes from the sources API, run cleanup or KG build task were rejected more than 5 times in an hour. A few are expected during a stop. The trigger and the workflow's own DynamoDB writes are not counted.",
        title: "Fenced writes rejected (API, run cleanup, KG build)",
      },
    ];
    stopAlarmSpecs.push(
      {
        id: "DocRunCleanupStartFailedAlarm",
        metricName: "RunCleanupStartFailed",
        metric: new cloudwatch.Metric({
          namespace: sourcesNamespace,
          metricName: "RunCleanupStartFailed",
          statistic: "Sum",
          period: cdk.Duration.minutes(5),
        }),
        threshold: 1,
        description:
          "A stop was accepted but its run cleanup could not be started. The source stays STOPPING, blocking rescan and delete, until the run is stopped again (Retry stop).",
        title: "Run cleanups that could not start",
      },
      {
        id: "DocStopFinalizeFailedAlarm",
        metricName: "StopFinalizeFailed",
        metric: new cloudwatch.Metric({
          namespace: sourcesNamespace,
          metricName: "StopFinalizeFailed",
          statistic: "Sum",
          period: cdk.Duration.minutes(5),
        }),
        threshold: 1,
        description:
          "A stop was recorded but its workflow could not be stopped or the source could not be moved to STOPPING. The source stays in its scanning status, blocking rescan and delete, until the run is stopped again.",
        title: "Stops that could not be completed",
      },
      {
        // Executions that end this way never reach the workflow's own catch,
        // and their status event is delivered best effort.
        id: "DocRunCleanupTimedOutOrAbortedAlarm",
        metricName: "RunCleanupTimedOutOrAborted",
        metric: new cloudwatch.MathExpression({
          expression: "FILL(timedOut, 0) + FILL(aborted, 0)",
          usingMetrics: {
            timedOut: docRunCleanupStateMachine.metricTimedOut({
              period: cdk.Duration.minutes(5),
            }),
            aborted: docRunCleanupStateMachine.metricAborted({
              period: cdk.Duration.minutes(5),
            }),
          },
          period: cdk.Duration.minutes(5),
          label: "RunCleanupTimedOutOrAborted",
        }),
        threshold: 1,
        description:
          "A run cleanup execution timed out or was aborted. If its source is still STOPPING, stop the run again (Retry stop).",
        title: "Run cleanups timed out or aborted",
      },
    );
    stopAlarmSpecs.push({
      id: "DocRunCleanupReaperDlqAlarm",
      metricName: "RunCleanupReaperDlq",
      metric: runCleanupReaperDlq.metricApproximateNumberOfMessagesVisible({
        statistic: "Maximum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      description:
        "A run cleanup failure event could not be recorded on its source, which stays STOPPING until the run is stopped again. Inspect the message, then stop the source's run again.",
      title: "Run cleanup reaper events not processed",
    });
    const stopAlarms: [cloudwatch.Alarm, string][] = stopAlarmSpecs.map(
      (spec) => {
        const alarm = new cloudwatch.Alarm(this, spec.id, {
          alarmName: this.prefixed(
            `sources-${spec.metricName.replace(/([a-z])([A-Z])/g, "$1-$2").toLowerCase()}`,
          ),
          alarmDescription: spec.description,
          metric: spec.metric,
          threshold: spec.threshold,
          comparisonOperator:
            spec.threshold === 1
              ? cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
              : cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
          evaluationPeriods: 1,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        });
        if (props.alarmAction) {
          props.alarmAction.addAlarmActions({
            alarm,
            action: props.alarmAction,
          });
        }
        return [alarm, spec.title];
      },
    );

    // OE monitoring (cdk-monitoring-constructs)
    const monitoring = new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("sources"),
      alarmAction: props.alarmAction,
    });
    monitoring
      .monitorLambda(sourcesApiFn)
      .monitorLambda(dbConnectorFn)
      .monitorLambda(bulkReviewWorkerFn)
      .monitorLambda(dbTriggerFn)
      .monitorLambda(docCleanupFn)
      .monitorLambda(runCleanupFn)
      .monitorLambda(docTriggerFn)
      .monitorLambda(federationProvisionerFn)
      .monitorLambda(sourceDeleteWorkerFn)
      .monitorStateMachine(dbScanStateMachine)
      .monitorStateMachine(docIngestionStateMachine)
      .monitorStateMachine(docDeletionStateMachine)
      .monitorStateMachine(docRunCleanupStateMachine)
      .monitorLambda(glueEventRescanFn);
    monitoring.monitorLambda(graphVerify.fn);
    // Last, so the dashboard rows of the functions above keep their places.
    monitoring.monitorLambda(docIngestionDlqRecoveryFn);
    monitoring.monitorQueueWithDlq(dbScanQueue, dbScanDlq);
    // A DLQ'd verify is a graph source stuck REGISTERED (delete and re-scan
    // both refuse an active status) — page on it.
    monitoring.monitorQueueWithDlq(graphVerify.queue, graphVerify.dlq);
    monitoring
      .monitorQueueWithDlq(bulkReviewQueue, bulkReviewDlq)
      .monitorQueueWithDlq(docIngestionQueue, docIngestionDlq)
      .monitorQueueWithDlq(glueEventQueue, glueEventDlq)
      // A message on the delete DLQ is an orphaned source teardown (assets left
      // behind, source stuck DELETING/DELETE_FAILED) — page on it like the others.
      .monitorQueueWithDlq(sourceDeleteQueue, sourceDeleteDlq)
      // The repoint detection is built from a log metric filter rather than a facade
      // shape, so without this it appears on no dashboard — and it is the one alarm
      // whose threat resolves SUCCESSFULLY and has no other signal.
      .showAlarm(
        unexpectedWriteAlarm,
        "Databricks per-source config writes outside the allowlist (needs a CloudTrail trail)",
      )
      // Built by hand like the one above, so it is on no dashboard otherwise.
      .showAlarm(
        reaperFailureAlarm,
        "Scan and ingestion terminal events the reaper did not handle",
      );
    for (const [alarm, title] of stopAlarms) {
      monitoring.showAlarm(alarm, title);
    }

    // CloudWatch Dashboard — Structured Scan & Enrichment Pipeline
    // Custom metrics come from the sources Lambdas via EMF-stdout (see
    // packages/sources/.../database/metrics.py), which the Lambda log pipeline
    // auto-extracts into `COA/Sources`. The enrichment ECS task
    // uses a plain awsLogs driver with no PutMetricData grant, so EMF is NOT
    // extracted there — LLM-side visibility therefore comes from the
    // account-wide AWS/Bedrock namespace rather than per-task custom metrics.
    // SourceType is a fixed low-cardinality dimension (GLUE_DATABASE /
    // JDBC_DATABASE...), but new subtypes appear without a stack change, so
    // every custom-metric widget uses a SEARCH() MathExpression that
    // auto-discovers the live dimensions. `usingMetrics` is intentionally
    // empty for SEARCH exprs.
    const sourcesPeriod = cdk.Duration.minutes(5);
    const sourcesRegion = cdk.Aws.REGION;

    /** A SEARCH-based series across all values of `dimensions` for one metric. */
    const sourcesSearch = (
      metricName: string,
      stat: string,
      label: string,
      dimensions = "SourceType",
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SEARCH('{${sourcesNamespace},${dimensions}} MetricName="${metricName}"', '${stat}', ${sourcesPeriod.toSeconds()})`,
        label,
        usingMetrics: {},
        period: sourcesPeriod,
        searchRegion: sourcesRegion,
      });

    /** AWS/Bedrock per-model metric — account-wide, NOT pipeline-scoped. */
    const bedrockMetric = (
      metricName: string,
      modelId: string,
      stat = "Sum",
      label = `${modelId} ${metricName}`,
    ): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: "AWS/Bedrock",
        metricName,
        dimensionsMap: { ModelId: modelId },
        statistic: stat,
        period: sourcesPeriod,
        region: sourcesRegion,
        label,
      });

    // The model the enrichment task calls. Derived from the SAME resolved chat
    // model ID the stack configures elsewhere, so the widgets cannot drift
    // from the configured model.
    // Chat, not embed: enrichment never calls the embedding model.
    const enrichmentModelId = chatModelId;

    const scanDashboard = new cloudwatch.Dashboard(this, "ScanDashboard", {
      dashboardName: this.prefixed("sources-structured-scan"),
      defaultInterval: cdk.Duration.days(1),
    });

    scanDashboard.addWidgets(
      new cloudwatch.TextWidget({
        markdown: [
          "# Structured Scan & Enrichment Pipeline",
          "",
          `Custom metrics publish to \`${sourcesNamespace}\` from the sources **Lambdas** via EMF-stdout, dimensioned by \`SourceType\`.`,
          "Widgets use CloudWatch SEARCH() so a new source subtype appears without a stack change.",
          "The enrichment **ECS task** has no PutMetricData grant and a plain awsLogs driver, so it emits no custom metrics —",
          "LLM latency/token/error visibility below comes from the AWS/Bedrock namespace instead.",
        ].join("\n"),
        width: 24,
        height: 4,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Scan duration by SourceType (p50 / p90 / p99, ms)",
        left: [
          sourcesSearch("ScanDuration", "p50", "ScanDuration p50"),
          sourcesSearch("ScanDuration", "p90", "ScanDuration p90"),
          sourcesSearch("ScanDuration", "p99", "ScanDuration p99"),
        ],
        leftYAxis: { label: "ms", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Scan stage durations (Average, ms)",
        left: [
          sourcesSearch("ValidationLatency", "Average", "Validation"),
          sourcesSearch("DiscoveryDuration", "Average", "Discovery"),
          sourcesSearch("ScanDuration", "Average", "Scan wallclock"),
        ],
        leftYAxis: { label: "ms", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Tables discovered by SourceType (Sum)",
        left: [sourcesSearch("TablesDiscovered", "Sum", "TablesDiscovered")],
        leftYAxis: { label: "tables", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Catalog asset writes — Create / Update (Sum)",
        // No delete path exists in the metadata writer, so this is Create/Update
        // only, NOT full CRUD.
        left: [
          sourcesSearch(
            "CatalogAssetWrites",
            "Sum",
            "Asset writes by Operation",
            "Operation",
          ),
        ],
        leftYAxis: { label: "assets", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Connection validation — Success / Failure (Sum)",
        left: [
          sourcesSearch(
            "ConnectionValidation",
            "Sum",
            "Validation by SourceType/Result",
            "SourceType,Result",
          ),
        ],
        leftYAxis: { label: "count", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Enrichment review — approved / rejected + acceptance rate",
        left: [
          sourcesSearch(
            "TablesApprovedByReview",
            "Sum",
            "Approved",
            "ReviewScope",
          ),
          sourcesSearch(
            "TablesRejectedByReview",
            "Sum",
            "Rejected",
            "ReviewScope",
          ),
        ],
        right: [
          new cloudwatch.MathExpression({
            // acceptance rate = approved / (approved + rejected). SUM() collapses
            // each SEARCH array to a single series so the division is valid.
            expression: "approved / (approved + rejected)",
            label: "Acceptance rate",
            usingMetrics: {
              approved: new cloudwatch.MathExpression({
                expression: `SUM(SEARCH('{${sourcesNamespace},ReviewScope} MetricName="TablesApprovedByReview"', 'Sum', ${sourcesPeriod.toSeconds()}))`,
                label: "approved",
                usingMetrics: {},
                period: sourcesPeriod,
                searchRegion: sourcesRegion,
              }),
              rejected: new cloudwatch.MathExpression({
                expression: `SUM(SEARCH('{${sourcesNamespace},ReviewScope} MetricName="TablesRejectedByReview"', 'Sum', ${sourcesPeriod.toSeconds()}))`,
                label: "rejected",
                usingMetrics: {},
                period: sourcesPeriod,
                searchRegion: sourcesRegion,
              }),
            },
            period: sourcesPeriod,
          }),
        ],
        leftYAxis: { label: "tables", showUnits: false },
        rightYAxis: { label: "rate", min: 0, max: 1, showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.TextWidget({
        markdown: [
          "## Bedrock (enrichment LLM) — account-wide, not pipeline-isolated",
          "",
          `\`AWS/Bedrock\` metrics are per **ModelId** across the whole account. Sources enrichment and ontology induction`,
          `both invoke \`${enrichmentModelId}\`, so these series are a **sum of both pipelines**, not sources alone.`,
          "Per-pipeline LLM attribution would require PutMetricData from the enrichment ECS task (an IAM grant it does not have).",
        ].join("\n"),
        width: 24,
        height: 3,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Bedrock latency + errors (account-wide)",
        left: [
          bedrockMetric(
            "InvocationLatency",
            enrichmentModelId,
            "Average",
            "InvocationLatency avg",
          ),
          bedrockMetric(
            "InvocationLatency",
            enrichmentModelId,
            "p90",
            "InvocationLatency p90",
          ),
        ],
        right: [
          bedrockMetric("InvocationClientErrors", enrichmentModelId),
          bedrockMetric("InvocationServerErrors", enrichmentModelId),
          bedrockMetric("InvocationThrottles", enrichmentModelId),
        ],
        leftYAxis: { label: "ms", showUnits: false },
        rightYAxis: { label: "errors", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Bedrock token usage (account-wide)",
        left: [
          bedrockMetric("InputTokenCount", enrichmentModelId),
          bedrockMetric("OutputTokenCount", enrichmentModelId),
        ],
        leftYAxis: { label: "tokens", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    // On-demand list prices in USD per 1K tokens, from the AWS Price List API
    // (AmazonBedrockFoundationModels, "Standard, Global" input and output
    // tokens, effective 2026-10-01). CloudWatch math cannot look prices up, so
    // update these by hand when Bedrock pricing changes. A model with no entry
    // gets no cost estimate.
    const visionPricesPer1K: Readonly<
      Partial<
        Record<string, { readonly input: number; readonly output: number }>
      >
    > = {
      "global.anthropic.claude-sonnet-5-5": { input: 0.002, output: 0.01 },
    };
    const visionPrice = visionPricesPer1K[visionModelId];
    const perMillion = (per1K: number): string => (per1K * 1000).toFixed(2);

    /** One vision metric the preprocessing task publishes, summed over sources. */
    const visionSourcesSum = (
      metricName: string,
      label: string,
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SUM(SEARCH('{${sourcesNamespace},NamespaceId,SourceId} MetricName="${metricName}"', 'Sum', ${sourcesPeriod.toSeconds()}))`,
        label,
        usingMetrics: {},
        period: sourcesPeriod,
        searchRegion: sourcesRegion,
      });

    scanDashboard.addWidgets(
      new cloudwatch.TextWidget({
        markdown: [
          "## Vision model (PDF page reading)",
          "",
          `\`AWS/Bedrock\` series for \`${visionModelId}\` are account-wide: they include any other workload that invokes this model.`,
          `The \`${sourcesNamespace}\` vision series come from the preprocessing task alone and are summed over \`NamespaceId\` and \`SourceId\`.`,
          visionPrice
            ? `The cost estimate uses on-demand list prices of $${perMillion(visionPrice.input)} per 1M input and $${perMillion(visionPrice.output)} per 1M output tokens.`
            : `No list price is recorded for \`${visionModelId}\`, so this dashboard estimates no vision cost.`,
        ].join("\n"),
        width: 24,
        height: 3,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Vision model invocations + errors (account-wide)",
        left: [bedrockMetric("Invocations", visionModelId)],
        right: [
          bedrockMetric("InvocationThrottles", visionModelId),
          bedrockMetric("InvocationClientErrors", visionModelId),
          bedrockMetric("InvocationServerErrors", visionModelId),
        ],
        leftYAxis: { label: "invocations", showUnits: false },
        rightYAxis: { label: "errors", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Vision model tokens (account-wide)",
        left: [
          bedrockMetric("InputTokenCount", visionModelId),
          bedrockMetric("OutputTokenCount", visionModelId),
        ],
        leftYAxis: { label: "tokens", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Vision page reads by the preprocessing task (Sum, all sources)",
        left: [
          visionSourcesSum("VisionInputTokens", "Input tokens"),
          visionSourcesSum("VisionOutputTokens", "Output tokens"),
        ],
        right: [visionSourcesSum("VisionInvocations", "Invocations")],
        leftYAxis: { label: "tokens", showUnits: false },
        rightYAxis: { label: "invocations", showUnits: false },
        width: 12,
        height: 6,
      }),
      visionPrice
        ? new cloudwatch.SingleValueWidget({
            title: "Estimated vision model cost from AWS/Bedrock tokens (USD)",
            metrics: [
              new cloudwatch.MathExpression({
                expression: `vi*${visionPrice.input}/1000 + vo*${visionPrice.output}/1000`,
                label: "Est. cost (USD)",
                usingMetrics: {
                  vi: bedrockMetric("InputTokenCount", visionModelId),
                  vo: bedrockMetric("OutputTokenCount", visionModelId),
                },
                period: sourcesPeriod,
              }),
            ],
            setPeriodToTimeRange: true,
            width: 12,
            height: 6,
          })
        : new cloudwatch.TextWidget({
            markdown: [
              "### Estimated vision model cost",
              "",
              `No list price is recorded for \`${visionModelId}\` in the Sources stack, so no cost is estimated.`,
            ].join("\n"),
            width: 12,
            height: 6,
          }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Scan state machine — execution outcomes (Sum)",
        left: [
          dbScanStateMachine.metricSucceeded({
            period: sourcesPeriod,
            label: "Succeeded",
          }),
          dbScanStateMachine.metricFailed({
            period: sourcesPeriod,
            label: "Failed",
          }),
          dbScanStateMachine.metricTimedOut({
            period: sourcesPeriod,
            label: "TimedOut",
          }),
          dbScanStateMachine.metricAborted({
            period: sourcesPeriod,
            label: "Aborted",
          }),
        ],
        leftYAxis: { label: "executions", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Scan state machine — execution time (ms)",
        left: [
          dbScanStateMachine.metricTime({
            period: sourcesPeriod,
            statistic: "Average",
            label: "ExecutionTime avg",
          }),
          dbScanStateMachine.metricTime({
            period: sourcesPeriod,
            statistic: "p90",
            label: "ExecutionTime p90",
          }),
        ],
        leftYAxis: { label: "ms", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    scanDashboard.addWidgets(
      new cloudwatch.SingleValueWidget({
        title: "Failed executions (drill down via the console link)",
        metrics: [
          dbScanStateMachine.metricFailed({
            period: sourcesPeriod,
            label: "Failed",
          }),
          dbScanStateMachine.metricTimedOut({
            period: sourcesPeriod,
            label: "TimedOut",
          }),
          // botocore's standard retry mode swallows retried throttles; only the
          // terminal ClientError is counted (see glue_connection_provisioner).
          sourcesSearch("GlueApiThrottles", "Sum", "Glue throttles", "Api"),
        ],
        setPeriodToTimeRange: true,
        width: 12,
        height: 6,
      }),
      new cloudwatch.TextWidget({
        markdown: [
          "## Drill-downs",
          "",
          `**Failed scan executions** — [Step Functions console](https://${sourcesRegion}.console.aws.amazon.com/states/home?region=${sourcesRegion}#/statemachines/view/${dbScanStateMachine.stateMachineArn})`,
          "(filter Executions by status = Failed, then open the failing state's input/output).",
          "",
          "**Overlay match rate** — pending #114 (SageMaker Catalog Overlay, M2).",
          "No overlay code exists yet, so there is no metric to chart; this widget is a placeholder, not a broken query.",
        ].join("\n"),
        width: 12,
        height: 6,
      }),
    );

    // SSM Parameters
    new ssm.StringParameter(this, "SsmSourcesApiFnArn", {
      parameterName: `${ssmPrefix}/sources/api-fn-arn`,
      stringValue: sourcesApiFn.functionArn,
      description: "Sources API Lambda ARN",
    });
    new ssm.StringParameter(this, "SsmSourcesTableName", {
      parameterName: `${ssmPrefix}/sources/sources-table-name`,
      stringValue: this.sourcesTable.tableName,
      description: "Sources DynamoDB table name",
    });
    new ssm.StringParameter(this, "SsmSourceScanJobsTableName", {
      parameterName: `${ssmPrefix}/sources/source-scan-jobs-table-name`,
      stringValue: this.sourceScanJobsTable.tableName,
      description: "Source scan jobs DynamoDB table name",
    });
    new ssm.StringParameter(this, "SsmSourcesDocIngestionQueueUrl", {
      parameterName: `${ssmPrefix}/sources/doc-ingestion-queue-url`,
      stringValue: docIngestionQueue.queueUrl,
      description: "Sources document ingestion SQS queue URL",
    });
    new ssm.StringParameter(this, "SsmSourcesDbScanQueueUrl", {
      parameterName: `${ssmPrefix}/sources/db-scan-queue-url`,
      stringValue: dbScanQueue.queueUrl,
      description: "Sources database scan SQS queue URL",
    });
    new ssm.StringParameter(this, "SsmSourcesDbScanStateMachineArn", {
      parameterName: `${ssmPrefix}/sources/db-scan-state-machine-arn`,
      stringValue: dbScanStateMachine.stateMachineArn,
      description: "Sources database scan Step Functions state machine ARN",
    });
    new ssm.StringParameter(this, "SsmSourcesDocIngestionStateMachineArn", {
      parameterName: `${ssmPrefix}/sources/doc-ingestion-state-machine-arn`,
      stringValue: docIngestionStateMachine.stateMachineArn,
      description:
        "Sources document ingestion Step Functions state machine ARN",
    });
    // The second platform principal a Databricks source's credential-access role must
    // trust: the connector's execution role (every request, published by the connector's
    // own stack under `deployment/role-arn`) and this role (once at registration, to
    // `DescribeSecret`). The parameter name is env-less, like the enrichment role below, so
    // two environments in one account share it and the last deploy wins.
    new ssm.StringParameter(this, "SsmSourcesApiRoleArn", {
      parameterName: `${ssmPrefix}/sources/api-role-arn`,
      stringValue: sourcesApiRole.roleArn,
      description:
        "Sources API Lambda execution role ARN — the registration-time principal a datasource-access role must trust",
    });
    // ENV-SCOPED, for the same reason as serve's runtime role: the pair is read by a
    // connector stack deployed from a separate CDK app, where both ARNs become a
    // lambda:InvokeFunction resource policy plus spill-bucket read and spill-key decrypt
    // grants. A sibling environment overwriting this one leaves THIS environment's
    // discovery role unable to run a single DESCRIBE, which presents as a source that
    // scans tables and discovers no declared keys.
    new ssm.StringParameter(this, "SsmSourcesDbConnectorRoleArn", {
      parameterName: `${ssmPrefix}/${envName}/sources/db-connector-role-arn`,
      stringValue: dbConnectorFn.role!.roleArn,
      description: "Sources database connector Lambda execution role ARN",
    });
    new ssm.StringParameter(this, "SsmSourcesDbEnrichmentRoleArn", {
      parameterName: `${ssmPrefix}/sources/db-enrichment-role-arn`,
      stringValue: dbEnrichmentTaskDef.taskRole.roleArn,
      description: "Sources database enrichment ECS task role ARN",
    });
    new ssm.StringParameter(this, "SsmSourcesDocPreprocessingRoleArn", {
      parameterName: `${ssmPrefix}/sources/doc-preprocessing-role-arn`,
      stringValue: preprocessingTaskDef.taskRole.roleArn,
      description: "Sources document preprocessing ECS task role ARN",
    });

    // CfnOutputs
    new cdk.CfnOutput(this, "SourcesTableName", {
      value: this.sourcesTable.tableName,
    });
    new cdk.CfnOutput(this, "SourceScanJobsTableName", {
      value: this.sourceScanJobsTable.tableName,
    });
    new cdk.CfnOutput(this, "SourcesApiFnArn", {
      value: sourcesApiFn.functionArn,
    });
    new cdk.CfnOutput(this, "SourcesDataBucketName", {
      value: sourcesBucket.bucketName,
    });
    new cdk.CfnOutput(this, "SourcesDocIngestionStateMachineArn", {
      value: docIngestionStateMachine.stateMachineArn,
    });
    new cdk.CfnOutput(this, "SourcesDbScanStateMachineArn", {
      value: dbScanStateMachine.stateMachineArn,
    });
  }

  /**
   * The `sts:AssumeRole` grant shape for a customer-owned credential-access role. No
   * account restriction: the role may live in any account, bounded by the reserved name
   * prefix (`ReservedRoleNamePrefix`) and the role's own trust policy. `Null:
   * {"sts:ExternalId": "false"}` denies an assume that presents no ExternalId, which is
   * derived server-side from the requesting namespace.
   *
   * @param sid kept per call site so deployed policies keep their Sids.
   */
  private assumeDatasourceAccessRoleStatement(
    sid: string,
  ): iam.PolicyStatement {
    return new iam.PolicyStatement({
      sid,
      actions: ["sts:AssumeRole"],
      resources: [
        `arn:aws:iam::*:role/${this.prefixed(RESERVED_DATASOURCE_ROLE_SEGMENT)}*`,
      ],
      conditions: {
        Null: { "sts:ExternalId": "false" },
      },
    });
  }
}
