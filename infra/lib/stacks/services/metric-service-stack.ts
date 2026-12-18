// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Metric Service Stack — Lambda handlers for metric CRUD operations.
 *
 * Provisions:
 * - Metric API Lambda (combined handler for create/get/list/update/delete)
 * - IAM permissions for Neptune, OpenSearch, EventBridge, Bedrock
 * - SSM parameter publishing the Lambda ARN for the API stack
 */
import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as lambdaEventSources from "aws-cdk-lib/aws-lambda-event-sources";
import * as logs from "aws-cdk-lib/aws-logs";
import * as opensearchserverless from "aws-cdk-lib/aws-opensearchserverless";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as sqs from "aws-cdk-lib/aws-sqs";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { importDrainGuard } from "../../utils/metric-grant-upgrade";
import { Construct } from "constructs";
import { metricApiGraphNeptuneEndpoint } from "../../utils/metric-graph-endpoint";
import { graphSourceNeptuneClusters } from "../../utils/graph-source-clusters";
import { optionalContextEnv } from "../../utils/context-env";
import { SCLStack } from "../../constructs/scl-stack";
import { AccessLogsBucket, SclMonitoring } from "../../constructs";
import { Paths, fromRoot } from "../../paths";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import {
  contextFlag,
  resolveContext,
  resolveQueryIntegration,
} from "../../context";
import {
  DEFAULT_EVENT_BUS_NAME,
  DEFAULT_BEDROCK_MODEL_ID,
  DEFAULT_GRAPH_URI_BASE,
} from "../../constants";
import {
  bundlePython,
  PythonBundlingOptions,
} from "../../utils/python-bundling";
import { grantIdempotencyTable } from "../../utils/idempotency";
import {
  metricApiMemoryMb,
  metricApiTimeoutSeconds,
  metricDirectBudgetSeconds,
  secondsContext,
} from "../../utils/metric-timeouts";
import { bedrockModelArn } from "../../utils/bedrock-utils";

/**
 * How metric reads apply the caller's `allowedMetrics` grant. `strict` (the default) answers a denied metric as a
 * missing one; `report` serves as for an unrestricted caller and logs what strict would hide, for a short window.
 */
export type MetricGrantMode = "strict" | "report";

/** A plain S3 bucket name: 3 to 63 lower-case letters, digits, dots and hyphens, starting and ending alphanumeric. */
const BUCKET_NAME = /^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/;

/**
 * The `metric_api_data_buckets` context value: buckets outside `{prefix}-{env}-*` whose S3-backed Glue tables the
 * metric API reads (comma-separated names, none by default). Each must be a plain bucket name; synth refuses a
 * pattern such as `coa-*`.
 */
export function metricApiDataBuckets(scope: Construct): string[] {
  const value = scope.node.tryGetContext("metric_api_data_buckets");
  if (value === undefined || value === null) return [];
  const names = String(value)
    .split(",")
    .map((name) => name.trim())
    .filter((name) => name !== "");
  const invalid = names.filter((name) => !BUCKET_NAME.test(name));
  if (invalid.length > 0) {
    throw new Error(
      `metric_api_data_buckets must be comma-separated S3 bucket names, not patterns: ${invalid.join(", ")}`,
    );
  }
  return names;
}

const GLUE_DATABASE_NAME = /^[a-z0-9_]+$/;

/**
 * The `metric_grant_report_until` context value: when report mode ends, as YYYY-MM-DD (read as 00:00Z) or
 * YYYY-MM-DDTHH:MM:SSZ, passed to the metric API unchanged as METRIC_GRANT_REPORT_UNTIL. Report mode requires it;
 * synth refuses report mode without a valid one, so the window is always stated, never derived from the synth clock.
 */
export function metricGrantReportUntil(scope: Construct): string {
  const value = scope.node.tryGetContext("metric_grant_report_until");
  const until = typeof value === "string" ? value : "";
  const instant = /^\d{4}-\d{2}-\d{2}$/.test(until)
    ? `${until}T00:00:00Z`
    : /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(until)
      ? until
      : undefined;
  const parsed = instant ? new Date(instant) : undefined;
  if (
    !parsed ||
    Number.isNaN(parsed.getTime()) ||
    parsed.toISOString().replace(".000Z", "Z") !== instant
  ) {
    throw new Error(
      `metricGrantMode "report" needs metric_grant_report_until, when report mode ends ` +
        `(YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ), got ` +
        `${JSON.stringify(value ?? null)}; see the 'Metric grants' section of external-docs/content/deploying.md`,
    );
  }
  return until;
}

/**
 * The `metric_api_glue_databases` context value: Glue databases outside `{prefix}_{env}_*` (a `-` in the prefix or
 * env reads as `_`) whose tables the metric API reads (comma-separated names, none by default). Each must be a plain
 * database name; synth refuses a pattern such as `coa_*`.
 */
export function metricApiGlueDatabases(scope: Construct): string[] {
  const value = scope.node.tryGetContext("metric_api_glue_databases");
  if (value === undefined || value === null) return [];
  const names = String(value)
    .split(",")
    .map((name) => name.trim())
    .filter((name) => name !== "");
  const invalid = names.filter((name) => !GLUE_DATABASE_NAME.test(name));
  if (invalid.length > 0) {
    throw new Error(
      `metric_api_glue_databases must be comma-separated Glue database names, not patterns: ${invalid.join(", ")}`,
    );
  }
  return names;
}

/** Name (without the `{prefix}-{env}-` prefix) of the metric API Lambda. */
export const METRIC_API_FUNCTION_NAME = "metric-api";

/** The metric Lambdas' code: the sources and requirements bundled into one asset. */
export const METRIC_LAMBDA_BUNDLE: PythonBundlingOptions = {
  srcDirs: [
    fromRoot("packages/metric-service/src"),
    Paths.commonLib,
    Paths.smithyGeneratedControlPlanePythonServer,
    // coa_serve: EvaluateMetrics runs through its tier1 seam and executors.
    fromRoot("packages/context-manager/src"),
    // coa_metric_graph: neptune's deployed graph entry point, as it is.
    fromRoot("packages/metric-graph/src"),
  ],
  requirementsFile: fromRoot("packages/metric-service/requirements.lock.txt"),
};

export interface MetricServiceStackProps extends cdk.StackProps {
  /** VPC for Lambda placement. */
  readonly vpc: ec2.IVpc;

  /** Shared Lambda security group (from network stack). */
  readonly lambdaSecurityGroup: ec2.ISecurityGroup;

  /**
   * Graph source SPARQL egress group (from network stack). The metric API reaches a graph source's own cluster, in
   * this VPC or a peered network, through it.
   */
  readonly sparqlSourceEgressSecurityGroup: ec2.ISecurityGroup;

  /** AOSS VPC endpoint security group — needs ingress rule for Lambda access. */
  readonly aossSecurityGroup: ec2.ISecurityGroup;

  /** Neptune cluster writer endpoint (host only, no protocol/port). */
  readonly neptuneEndpoint: string;

  /** Neptune cluster ARN for IAM scoping. */
  readonly neptuneClusterArn: string;

  /** EventBridge bus name for metric lifecycle events. */
  readonly eventBusName?: string;

  /** Bedrock model ID for embeddings. */
  readonly bedrockModelId?: string;

  /** Allowed CORS origin (e.g. "https://app.example.com"). Defaults to "*". */
  readonly allowedOrigin?: string;

  /** OE alarm action strategy (optional, for monitoring alarms). */
  readonly alarmAction?: IAlarmActionStrategy;

  /** S3 bucket for Athena query results (EvaluateMetrics' SQL route). */
  readonly athenaResultsBucketName?: string;

  /**
   * Publish the metric API role as the consumer query role the sources pipeline grants on Glue sources
   * (`/{prefix}/{env}/serve/runtime-role-arn`). For an app without the serve stack, which otherwise writes it.
   */
  readonly publishQueryConsumerRole?: boolean;

  /** ResourceRoleMappings — metric reads look up the caller's `allowedMetrics` grant. */
  readonly resourceRoleMappingsTable: dynamodb.ITable;
  readonly rolesTable: dynamodb.ITable;

  /** @default "strict" */
  readonly metricGrantMode?: MetricGrantMode;
}

export class MetricServiceStack extends SCLStack {
  public readonly metricApiFn: lambda.Function;

  constructor(scope: Construct, id: string, props: MetricServiceStackProps) {
    super(scope, id, props);
    const graphEndpoint = metricApiGraphNeptuneEndpoint(this);
    const graphClusters = graphSourceNeptuneClusters(this);
    const graphClusterArns = graphClusters.map(
      (id) =>
        `arn:${cdk.Aws.PARTITION}:neptune-db:${this.region}:${this.account}:${id}/*`,
    );

    const metricApiSecurityGroups: ec2.ISecurityGroup[] = [
      props.lambdaSecurityGroup,
      props.sparqlSourceEgressSecurityGroup,
    ];

    const { ssmPrefix } = resolveContext(this.node);
    const { timeoutSeconds } = resolveQueryIntegration(this.node);
    const eventBusName = props.eventBusName ?? DEFAULT_EVENT_BUS_NAME;
    const bedrockModelId = props.bedrockModelId ?? DEFAULT_BEDROCK_MODEL_ID;
    const metricGrantMode = props.metricGrantMode ?? "strict";
    if (metricGrantMode !== "strict" && metricGrantMode !== "report") {
      throw new Error(
        `metricGrantMode must be "strict" or "report", got ${JSON.stringify(metricGrantMode)}`,
      );
    }
    const reportUntil =
      metricGrantMode === "report" ? metricGrantReportUntil(this) : undefined;

    // ── OpenSearch config via SSM ──────────────────────────────────────
    const opensearchEndpoint = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/endpoint`,
    );
    const opensearchCollectionName =
      ssm.StringParameter.valueForStringParameter(
        this,
        `${ssmPrefix}/opensearch/collection-name`,
      );
    const opensearchCollectionArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/collection-arn`,
    );

    // ── SMUS catalog access (metric validation Checks 2-5) ─────────
    // Resolved via SSM dynamic refs to avoid direct stack dependencies.
    // Same pattern as OntologyStack (ontology-stack.ts).
    const sourcesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/sources/sources-table-name`,
    );
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );
    const smusDomainId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/smus/domain-id`,
    );
    const projectAccessRoleArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/smus/dz-project-access-role-arn`,
    );

    // ── Lambda code bundle ─────────────────────────────────────────
    const lambdaCode = bundlePython(METRIC_LAMBDA_BUNDLE);

    // ── S3 Bucket — OSI import/export staging ────────────────────────
    const osiAccessLogs = new AccessLogsBucket(this, "OsiAccessLogs", {
      nameSuffix: "metric-logs",
    });
    const osiBucket = new s3.Bucket(this, "OsiBucket", {
      bucketName: cdk.Lazy.string({
        produce: () => `${this.prefixed("metric-osi")}-${this.account}`,
      }),
      versioned: true,
      encryption: s3.BucketEncryption.S3_MANAGED,
      serverAccessLogsBucket: osiAccessLogs.bucket,
      serverAccessLogsPrefix: "metric-osi/",
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      cors: [
        {
          allowedOrigins: [props.allowedOrigin ?? "*"],
          allowedMethods: [s3.HttpMethods.PUT, s3.HttpMethods.GET],
          allowedHeaders: ["Content-Type"],
          maxAge: 3600,
        },
      ],
      lifecycleRules: [
        {
          // Keep pinned sources and checkpoints beyond the 4-day source queue
          // and 14-day DLQ recovery windows.
          expiration: cdk.Duration.days(30),
          noncurrentVersionExpiration: cdk.Duration.days(30),
        },
      ],
    });

    // ── Metric API Lambda ──────────────────────────────────────────
    const metricApiTimeoutS = metricApiTimeoutSeconds(this.node);
    const metricDirectBudgetS = metricDirectBudgetSeconds(this.node);
    if (metricApiTimeoutS < timeoutSeconds + 1) {
      throw new Error(
        `metric_api_timeout_s=${metricApiTimeoutS} must leave a second after the REST integration (query_integration_timeout_s=${timeoutSeconds}) to return`,
      );
    }
    this.metricApiFn = new lambda.Function(this, "MetricApiFn", {
      functionName: this.prefixed(METRIC_API_FUNCTION_NAME),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "coa_metrics.api.metric_api_handler.handler",
      code: lambdaCode,
      // REST calls stay bounded by API Gateway's 29 s. A direct invocation (serve's governed Tier 1, or the MCP
      // server) may take up to METRIC_MCP_BUDGET_S, which this timeout leaves room to return in: timeout 150 s
      // (metric_api_timeout_s), budget 140 s (metric_mcp_budget_s), graph source ceiling budget + 5 s.
      timeout: cdk.Duration.seconds(metricApiTimeoutS),
      memorySize: metricApiMemoryMb(this.node), // CPU-bound graph route: Lambda CPU scales with memory
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: metricApiSecurityGroups,
      environment: {
        QUERY_INTEGRATION_TIMEOUT_S: String(timeoutSeconds),
        // The longest a direct invocation may take (the caller's timeoutMs can only narrow it), and the graph
        // source's own ceiling above it, so the call's deadline, not the ceiling, ends a long count.
        METRIC_MCP_BUDGET_S: String(metricDirectBudgetS),
        METRIC_GRAPH_SOURCE_TIMEOUT_S: String(
          secondsContext(
            this.node,
            "metric_graph_source_timeout_s",
            metricDirectBudgetS + 5,
            1,
            metricApiTimeoutS,
          ),
        ),
        NEPTUNE_ENDPOINT: `https://${props.neptuneEndpoint}:8182`,
        NDB_GRAPH_URI_BASE: DEFAULT_GRAPH_URI_BASE,
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        OSS_INDEX_PREFIX: opensearchCollectionName,
        EVENTBRIDGE_BUS_NAME: eventBusName,
        BEDROCK_MODEL_ID: bedrockModelId,
        BEDROCK_REGION: this.region,
        ALLOWED_ORIGIN: props.allowedOrigin ?? "*",
        OSI_BUCKET_NAME: osiBucket.bucketName,
        // SMUS catalog access — metric validation Checks 2-5
        DATA_SOURCES_TABLE: sourcesTableName,
        NAMESPACES_TABLE: namespacesTableName,
        SMUS_DOMAIN_ID: smusDomainId,
        PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
        ...(props.athenaResultsBucketName && {
          ATHENA_OUTPUT_S3: `s3://${props.athenaResultsBucketName}/`,
        }),
        ...(graphEndpoint && {
          COA_GRAPH_NEPTUNE_ENDPOINT: `https://${graphEndpoint}:8182`,
        }),
        COA_GRAPH_NEPTUNE_CLUSTERS: graphClusters.join(","),
        RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
        METRIC_GRANT_MODE: metricGrantMode,
        ...(reportUntil && { METRIC_GRANT_REPORT_UNTIL: reportUntil }),
        // A namespace with no recorded workgroup queries in `{prefix}-{env}-{namespace}`, as namespace creation names it.
        ATHENA_WORKGROUP_PREFIX: this.prefixed(""),
        // The graph metric planner's settings, each set only when its context key is, so the code's defaults stay
        // the source of truth: the members bound (a larger read is refused) and the plan shapes it may choose.
        ...optionalContextEnv(this.node, {
          metric_graph_max_members: "METRIC_GRAPH_MAX_MEMBERS",
          metric_graph_anchor_segments: "METRIC_GRAPH_ANCHOR_SEGMENTS",
          metric_graph_join_order: "METRIC_GRAPH_JOIN_ORDER",
          metric_graph_flat_reads: "METRIC_GRAPH_FLAT_READS",
          metric_graph_simple_reads: "METRIC_GRAPH_SIMPLE_READS",
        }),
      },
    });

    // CreateMetric / ImportOsi are retry-safe with a caller-supplied clientToken.
    grantIdempotencyTable(this, this.metricApiFn);

    // ── IAM: S3 (OSI import/export) ──────────────────────────────
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
        resources: [`${osiBucket.bucketArn}/*`],
      }),
    );

    // ── IAM: ResourceRoleMappings (the caller's allowedMetrics grant) ──
    // The grant is read through the PrincipalIndex GSI only.
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:Query"],
        resources: [
          `${props.resourceRoleMappingsTable.tableArn}/index/PrincipalIndex`,
        ],
      }),
    );

    // ── IAM: Neptune (SPARQL read/write/delete) ──────────────────
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
        ],
        resources: [props.neptuneClusterArn],
      }),
    );
    if (graphClusterArns.length > 0) {
      this.metricApiFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["neptune-db:ReadDataViaQuery"],
          resources: graphClusterArns,
          conditions: {
            StringEquals: { "neptune-db:QueryLanguage": "Sparql" },
          },
        }),
      );
      // Resolve a registered source's host to its actual resource id before selecting a graph executor.
      // These describe actions authorize cluster/endpoint ARNs, not Neptune data-access resource ids.
      this.metricApiFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["rds:DescribeDBClusters", "rds:DescribeDBClusterEndpoints"],
          resources: [
            `arn:${cdk.Aws.PARTITION}:rds:${this.region}:${this.account}:cluster:*`,
            `arn:${cdk.Aws.PARTITION}:rds:${this.region}:${this.account}:cluster-endpoint:*`,
          ],
        }),
      );
    }

    // ── IAM: OpenSearch Serverless ─────────────────────────────────
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["aoss:APIAccessAll"],
        resources: [opensearchCollectionArn],
      }),
    );

    // ── IAM: Bedrock (embedding generation) ────────────────────────
    // The embed model is an inference profile (e.g. us.cohere.embed-v4:0) — grant
    // the profile ARN AND the underlying cross-region foundation-model ARNs it
    // fans out to (on-demand is unsupported, so a bare foundation-model ARN is
    // insufficient).
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["bedrock:InvokeModel"],
        resources: [
          bedrockModelArn(bedrockModelId, "*", this.account),
          // Invoking an inference profile also requires permission on the
          // underlying foundation model it routes to, hence the wildcard.
          `arn:aws:bedrock:*::foundation-model/*`,
        ],
      }),
    );

    // ── IAM: EventBridge (lifecycle events) ────────────────────────
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["events:PutEvents"],
        resources: [
          `arn:aws:events:${this.region}:${this.account}:event-bus/${eventBusName}`,
        ],
      }),
    );

    // ── IAM: EvaluateMetrics SQL route on Athena (as the serve runtime) ──
    const athenaResultsBucket =
      props.athenaResultsBucketName ?? this.prefixed("athena-results");
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "s3:GetObject",
          "s3:ListBucket",
          "s3:PutObject",
          "s3:GetBucketLocation",
          "s3:AbortMultipartUpload",
          "s3:ListMultipartUploadParts",
          "s3:DeleteObject",
        ],
        resources: [
          `arn:aws:s3:::${athenaResultsBucket}`,
          `arn:aws:s3:::${athenaResultsBucket}/*`,
        ],
      }),
    );
    // Non-Lake-Formation Glue tables need direct S3 reads on their data buckets: this environment's, and the
    // ones the deployment names in metric_api_data_buckets.
    const dataBuckets = [this.prefixed("*"), ...metricApiDataBuckets(this)];
    const federatedCatalogs =
      this.prefixed("")
        .toLowerCase()
        .replace(/[^a-z0-9]/g, "") + "ds_*";
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
        resources: dataBuckets.flatMap((bucket) => [
          `arn:aws:s3:::${bucket}`,
          `arn:aws:s3:::${bucket}/*`,
        ]),
      }),
    );
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "athena:StartQueryExecution",
          "athena:StopQueryExecution",
          "athena:GetQueryExecution",
          "athena:GetQueryResults",
          "athena:GetWorkGroup",
          "athena:GetDataCatalog",
        ],
        resources: [
          `arn:aws:athena:${this.region}:${this.account}:workgroup/${this.prefixed("*")}`,
          `arn:aws:athena:${this.region}:${this.account}:datacatalog/*`,
        ],
      }),
    );
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "glue:GetCatalog",
          "glue:GetDatabase",
          "glue:GetTable",
          "glue:GetTables",
          "glue:GetPartitions",
          "glue:GetUnfilteredTableMetadata",
          "glue:GetUnfilteredPartitionMetadata",
        ],
        // This environment's databases ({prefix}_{env}_*), the ones metric_api_glue_databases names, `default`,
        // which Athena may resolve (the database only, none of its tables), and this deployment's federated
        // catalogs, which the federation provisioner names {prefix}{env}ds_* (serve's grant reads them the same way).
        resources: [
          `arn:aws:glue:${this.region}:${this.account}:catalog`,
          `arn:aws:glue:${this.region}:${this.account}:database/default`,
          `arn:aws:glue:${this.region}:${this.account}:catalog/${federatedCatalogs}`,
          `arn:aws:glue:${this.region}:${this.account}:database/${federatedCatalogs}/*`,
          `arn:aws:glue:${this.region}:${this.account}:table/${federatedCatalogs}/*/*`,
          ...[
            this.prefixed("*").replace(/-/g, "_"),
            ...metricApiGlueDatabases(this),
          ].flatMap((db) => [
            `arn:aws:glue:${this.region}:${this.account}:database/${db}`,
            `arn:aws:glue:${this.region}:${this.account}:table/${db}/*`,
          ]),
        ],
      }),
    );
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["lakeformation:GetDataAccess"],
        resources: ["*"],
      }),
    );

    // ── IAM: SMUS catalog access (metric validation Checks 2-5) ───
    const sourcesTable = dynamodb.Table.fromTableName(
      this,
      "SourcesTable",
      sourcesTableName,
    );
    sourcesTable.grantReadData(this.metricApiFn);

    const namespacesTable = dynamodb.Table.fromTableName(
      this,
      "NamespacesTable",
      namespacesTableName,
    );
    namespacesTable.grantReadData(this.metricApiFn);

    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sts:AssumeRole"],
        resources: [projectAccessRoleArn],
      }),
    );

    // ── AOSS VPC endpoint access ──────────────────────────────────
    // Allow the Lambda security group to reach the AOSS VPC endpoint
    props.aossSecurityGroup.addIngressRule(
      props.lambdaSecurityGroup as ec2.SecurityGroup,
      ec2.Port.tcp(443),
      "Allow HTTPS from metric Lambda to AOSS VPC endpoint",
    );

    if (props.publishQueryConsumerRole) {
      const { envName } = resolveContext(this.node);
      new ssm.StringParameter(this, "SsmQueryConsumerRoleArn", {
        parameterName: `${ssmPrefix}/${envName}/serve/runtime-role-arn`,
        stringValue: this.metricApiFn.role!.roleArn,
      });
    }
    // ── Publish Lambda ARN to SSM ──────────────────────────────────
    new ssm.StringParameter(this, "SsmMetricApiFnArn", {
      parameterName: `${ssmPrefix}/metric/api-fn-arn`,
      stringValue: this.metricApiFn.functionArn,
    });

    // ── DynamoDB: Import Jobs table ────────────────────────────────
    const importJobsTable = new dynamodb.Table(this, "ImportJobsTable", {
      tableName: this.prefixed("metric-import-jobs"),
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      timeToLiveAttribute: "ttl",
    });

    // ── SQS: Import queue + DLQ ────────────────────────────────────
    const importDlq = new sqs.Queue(this, "ImportDLQ", {
      queueName: this.prefixed("metric-import-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      // Lambda's SQS guidance requires at least 6x the 30-second
      // recovery timeout to avoid concurrent delivery while throttled.
      visibilityTimeout: cdk.Duration.minutes(3),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });

    const importQueue = new sqs.Queue(this, "ImportQueue", {
      queueName: this.prefixed("metric-import-queue"),
      visibilityTimeout: cdk.Duration.minutes(15),
      retentionPeriod: cdk.Duration.days(4),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      deadLetterQueue: {
        queue: importDlq,
        maxReceiveCount: 6,
      },
    });

    // ── Import Worker Lambda ───────────────────────────────────────
    const importWorkerFn = new lambda.Function(this, "ImportWorkerFn", {
      functionName: this.prefixed("metric-import-worker"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "coa_metrics.api.import_worker.handler",
      code: lambdaCode,
      timeout: cdk.Duration.minutes(15),
      memorySize: 512,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        NEPTUNE_ENDPOINT: `https://${props.neptuneEndpoint}:8182`,
        NDB_GRAPH_URI_BASE: DEFAULT_GRAPH_URI_BASE,
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        OSS_INDEX_PREFIX: opensearchCollectionName,
        BEDROCK_MODEL_ID: bedrockModelId,
        BEDROCK_REGION: this.region,
        OSI_BUCKET_NAME: osiBucket.bucketName,
        IMPORT_QUEUE_URL: importQueue.queueUrl,
        IMPORT_JOBS_TABLE: importJobsTable.tableName,
        ROLES_TABLE_NAME: props.rolesTable.tableName,
        RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
        // Longer than the 15-minute worker timeout, so a timed-out owner
        // cannot overlap Neptune writes with a retrying delivery.
        IMPORT_OFFSET_LEASE_SECONDS: "960",
        // SMUS catalog access — dataset resolution during async import.
        // Without these the worker's data source lookup cannot initialize and
        // the job fails closed.
        DATA_SOURCES_TABLE: sourcesTableName,
        NAMESPACES_TABLE: namespacesTableName,
        SMUS_DOMAIN_ID: smusDomainId,
        PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
        // The job's grant is enforced as the metric API enforces it, report window included.
        METRIC_GRANT_MODE: metricGrantMode,
        ...(reportUntil && { METRIC_GRANT_REPORT_UNTIL: reportUntil }),
      },
    });

    const drain = importDrainGuard(this, importJobsTable);
    this.metricApiFn.node.addDependency(drain);
    importWorkerFn.node.addDependency(drain);

    // Worker triggered by SQS (batch size 1 — each message is one chunk)
    importWorkerFn.addEventSource(
      new lambdaEventSources.SqsEventSource(importQueue, {
        batchSize: 1,
      }),
    );

    // DLQ recovery deliberately stays outside the VPC: it only accesses SQS
    // and DynamoDB, and must not share the worker's ENI cold-start failure mode.
    const importDlqRecoveryFn = new lambda.Function(
      this,
      "ImportDlqRecoveryFn",
      {
        functionName: this.prefixed("metric-import-dlq-recovery"),
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: "coa_metrics.api.import_dlq_handler.handler",
        code: lambdaCode,
        timeout: cdk.Duration.seconds(30),
        memorySize: 256,
        environment: {
          IMPORT_QUEUE_URL: importQueue.queueUrl,
          IMPORT_JOBS_TABLE: importJobsTable.tableName,
          IMPORT_REDRIVE_DELAY_SECONDS: "60",
        },
      },
    );
    importDlqRecoveryFn.addEventSource(
      new lambdaEventSources.SqsEventSource(importDlq, {
        batchSize: 1,
      }),
    );

    // ── IAM: Worker permissions ────────────────────────────────────
    importJobsTable.grantReadWriteData(importWorkerFn);
    props.rolesTable.grant(importWorkerFn, "dynamodb:GetItem");
    importQueue.grantSendMessages(importWorkerFn);
    // Re-read the trusted job owner's grant through the PrincipalIndex only.
    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:Query"],
        resources: [
          `${props.resourceRoleMappingsTable.tableArn}/index/PrincipalIndex`,
        ],
      }),
    );
    // Read only namespace-scoped import sources and checkpoints. The broader
    // imports prefix is retained for in-flight legacy jobs whose source keys
    // predate the dedicated imports/jobs sub-prefix.
    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:GetObject", "s3:GetObjectVersion"],
        resources: [`${osiBucket.bucketArn}/*/imports/*`],
      }),
    );
    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:PutObject"],
        resources: [`${osiBucket.bucketArn}/*/imports/checkpoints/*`],
      }),
    );
    importDlqRecoveryFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem", "dynamodb:UpdateItem"],
        resources: [importJobsTable.tableArn],
      }),
    );
    importQueue.grantSendMessages(importDlqRecoveryFn);

    // SMUS catalog access — same grants as the API Lambda
    sourcesTable.grantReadData(importWorkerFn);
    namespacesTable.grantReadData(importWorkerFn);
    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["sts:AssumeRole"],
        resources: [projectAccessRoleArn],
      }),
    );

    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
          "neptune-db:connect",
        ],
        resources: [props.neptuneClusterArn],
      }),
    );

    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["aoss:APIAccessAll"],
        resources: [opensearchCollectionArn],
      }),
    );

    // ── AOSS Data Access Policy ───────────────────────────────────
    // OpenSearch Serverless requires a data access policy in addition
    // to IAM permissions. Without this, the role cannot read/write documents.
    new opensearchserverless.CfnAccessPolicy(this, "OSSDataAccessPolicy", {
      name: this.aossName("metric-data-access"),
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
          // Every role granted aoss:APIAccessAll in this stack.
          Principal: [
            this.metricApiFn.role!.roleArn,
            importWorkerFn.role!.roleArn,
          ],
        },
      ]),
    });

    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["bedrock:InvokeModel"],
        resources: [
          bedrockModelArn(bedrockModelId, "*", this.account),
          // See the metric-api grant above: a profile also needs invoke on the
          // underlying foundation model.
          `arn:aws:bedrock:*::foundation-model/*`,
        ],
      }),
    );

    // ── IAM: API Lambda needs DynamoDB + SQS for async imports ─────
    importJobsTable.grantReadWriteData(this.metricApiFn);
    importQueue.grantSendMessages(this.metricApiFn);

    // Add env vars to API Lambda for async import
    this.metricApiFn.addEnvironment("IMPORT_QUEUE_URL", importQueue.queueUrl);
    this.metricApiFn.addEnvironment(
      "IMPORT_JOBS_TABLE",
      importJobsTable.tableName,
    );

    // ================================================================
    // OE monitoring (cdk-monitoring-constructs)
    // ================================================================
    new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("metric-service"),
      alarmAction: props.alarmAction,
    })
      .monitorLambda(this.metricApiFn)
      .monitorLambda(importWorkerFn)
      .monitorLambda(importDlqRecoveryFn)
      .monitorQueueWithDlq(importQueue, importDlq)
      .monitorTable(importJobsTable);

    // A failed grant read answers 503 in every mode; report mode relaxes only
    // enforcement of a grant that was read. The API's 5xx metrics do not say why,
    // so it is counted from the log.
    const grantReadFailures = new logs.MetricFilter(
      this,
      "MetricGrantReadFailedFilter",
      {
        logGroup: this.metricApiFn.logGroup,
        filterPattern: logs.FilterPattern.stringValue(
          "$.event",
          "=",
          "metric_grant_read_failed",
        ),
        metricNamespace: "COA/MetricService",
        metricName: "MetricGrantReadFailed",
        metricValue: "1",
      },
    ).metric({ statistic: "Sum", period: cdk.Duration.minutes(5) });
    // Both transports log the same event and contribute to this dimensionless metric.
    new logs.MetricFilter(this, "ImportWorkerMetricGrantReadFailedFilter", {
      logGroup: importWorkerFn.logGroup,
      filterPattern: logs.FilterPattern.stringValue(
        "$.event",
        "=",
        "metric_grant_read_failed",
      ),
      metricNamespace: "COA/MetricService",
      metricName: "MetricGrantReadFailed",
      metricValue: "1",
    });
    const grantReadFailedAlarm = new cloudwatch.Alarm(
      this,
      "MetricGrantReadFailedAlarm",
      {
        alarmName: this.prefixed("metric-service-grant-read-failed"),
        alarmDescription:
          "The metric API or import worker could not read a caller's allowedMetrics grant (ResourceRoleMappings). " +
          "A failed grant read answers 503 in every mode; report mode relaxes only enforcement of a grant that was read. " +
          "Counts metric_grant_read_failed in the MetricApiFn and ImportWorkerFn logs. " +
          "serve logs the same event and emits this metric as an EMF line on its AgentCore runtime log; that " +
          "reaches this alarm only if CloudWatch extracts EMF from that log group, which is not shown, so also " +
          "search serve's runtime log: it counts a failed grant read in three places, logged as metric_grant_read_failed " +
          "(the grant could not be read), as namespace_authz_resolve_failed (the grant lookup failed), and in " +
          "_resolve_unscoped_profile (no namespace gate ran; the error is raised to its caller). " +
          "The MCP server also emits this metric as an EMF line when it refuses a caller whose grant it could not " +
          "read, logged as grant_resolution_failed, with the same caveat.",
        metric: grantReadFailures,
        threshold: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 1,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    props.alarmAction?.addAlarmActions({
      alarm: grantReadFailedAlarm,
      action: props.alarmAction,
    });

    // Report mode serves every metric and only counts what strict mode would hide; it is meant to end. While it
    // is on, any request it serves (MetricGrantReportMode) and any metric it would have hidden alarm.
    if (reportUntil) {
      for (const [metricName, what] of [
        ["MetricGrantReportMode", "served a request in report mode"],
        ["MetricGrantWouldHide", "served a metric strict mode would hide"],
      ]) {
        const alarm = new cloudwatch.Alarm(this, `${metricName}Alarm`, {
          alarmName: this.prefixed(
            `metric-service-${metricName.replace(/([a-z])([A-Z])/g, "$1-$2").toLowerCase()}`,
          ),
          alarmDescription:
            `The metric API ${what} (report mode, until ${reportUntil}). Switch metricGrantMode to strict, ` +
            "or end report mode by the date it names.",
          metric: new cloudwatch.Metric({
            namespace: "COA/MetricService",
            metricName,
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
          threshold: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          evaluationPeriods: 1,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        });
        props.alarmAction?.addAlarmActions({
          alarm,
          action: props.alarmAction,
        });
      }
    }

    // ── Outputs ────────────────────────────────────────────────────
    new cdk.CfnOutput(this, "MetricApiFnArn", {
      value: this.metricApiFn.functionArn,
      description: "Metric API Lambda function ARN",
    });
  }
}
