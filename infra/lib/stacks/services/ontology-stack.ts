// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as opensearchserverless from "aws-cdk-lib/aws-opensearchserverless";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as servicediscovery from "aws-cdk-lib/aws-servicediscovery";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import { Construct } from "constructs";

import { SCLStack } from "../../constructs/scl-stack";
import { SclMonitoring } from "../../constructs";
import { fromRoot, Paths } from "../../paths";
import {
  resolveContext,
  guardrailProfileResources,
  resolvePreferIpv4BuildArgs,
} from "../../context";
import { bundlePython } from "../../utils/python-bundling";
import { grantIdempotencyTable } from "../../utils/idempotency";
import { grantGuardDutyAgentPull } from "../../utils/guardduty-agent";
import {
  CLAUDE_HAIKU_4_5_PRICE,
  CLAUDE_SONNET_5_PRICE,
  COHERE_EMBED_V4_INPUT_PRICE,
  type TokenPrice,
  tokenPriceFor,
} from "../../utils/bedrock-prices";
import { NetworkStack } from "../foundation/network-stack";
import {
  DEFAULT_BEDROCK_MODEL_ID,
  DEFAULT_BEDROCK_CHAT_MODEL_ID,
  DEFAULT_BEDROCK_INDUCTION_MODEL_ID,
  DEFAULT_BEDROCK_RULE_MODEL_ID,
} from "../../constants";

/** Name (without the `{prefix}-{env}-` prefix) of the ontology API proxy Lambda. */
export const ONTOLOGY_API_PROXY_FUNCTION_NAME = "ontology-api-proxy";

export interface OntologyStackProps extends cdk.StackProps {
  readonly network: NetworkStack;
  readonly neptuneClusterArn: string;
  readonly neptuneClusterEndpoint: string;
  readonly ontologyArtifactsBucket: s3.IBucket;
  /**
   * Required: scopes the task role's DataZone IAM grants to a single
   * domain. We never deploy without one — running with no domain would
   * either need a wildcard policy (forbidden) or break the catalog reader
   * at runtime, so fail at synth time instead.
   */
  readonly smusDomainId: string;
  /**
   * CORS allowed origin for the API proxy Lambda.
   * Production deployments require an explicit origin (e.g. https://app.example.com).
   */
  readonly allowedOrigin: string;
  /**
   * ResourceRoleMappings: the API proxy reads the caller's `allowedMetrics`
   * grant, so a restricted caller's namespace-wide graph reads leave the
   * governed metrics out. Required: without it those reads would answer 503.
   */
  readonly resourceRoleMappingsTable: dynamodb.ITable;

  readonly cpu?: number;
  readonly memoryLimitMiB?: number;
  readonly containerPort?: number;
  readonly desiredCount?: number;
  /** Shared Cloud Map private DNS namespace for service discovery. */
  readonly serviceNamespace: servicediscovery.IPrivateDnsNamespace;
  /**
   * Bedrock model IDs, resolved from the SSM deploy config. Omitted →
   * the shared defaults apply, so a deployment that configures nothing behaves
   * exactly as before. Set these to deploy outside the US, where the default
   * `us.` inference profiles are not invocable.
   */
  readonly bedrockEmbedModelId?: string;
  readonly bedrockEmbedDimensions?: number;
  readonly bedrockInductionLlmModelId?: string;
  readonly bedrockChatModelId?: string;
  readonly bedrockGroundingLlmModelId?: string;
  readonly bedrockRuleModelId?: string;
  readonly alarmAction?: IAlarmActionStrategy;

  /** Whether the guardrail stack is deployed (default true); false reads no guardrail parameter (deny_bedrock). */
  readonly bedrockGuardrails?: boolean;
}

/**
 * Service stack: Ontology Engine — induction, catalog, validation, and
 * embedding management for the SemanticContext platform.
 *
 * Deploys the ontology-engine FastAPI service on ECS Fargate with access to:
 *   - Neptune DB (shared) — read/write for catalog projection + Turtle load
 *   - OpenSearch Serverless (shared) — read/write for lexical embeddings
 *   - DynamoDB (own table) — jobs, proposals, namespace registry
 *   - Bedrock — LLM (RIGOR induction) + embedding (Cohere Embed v4)
 *   - DataZone/SMUS — read approved catalog metadata
 *
 * Reachable via Cloud Map private DNS (resolvable VPC-wide):
 *   - http://ontology-engine:8001
 */
export class OntologyStack extends SCLStack {
  public readonly cluster: ecs.Cluster;
  public readonly service: ecs.FargateService;
  public readonly table: dynamodb.Table;
  public readonly containerPort: number;

  constructor(scope: Construct, id: string, props: OntologyStackProps) {
    super(scope, id, props);
    const guardrails = props.bedrockGuardrails ?? true;
    this.addComponentTag("ontology-engine");

    if (!props.smusDomainId) {
      throw new Error(
        "OntologyStack requires smusDomainId — DataZone permissions cannot be granted without a domain scope.",
      );
    }
    const { ssmPrefix } = resolveContext(this.node);
    const vpc = props.network.vpc;
    const ecsSecurityGroup = props.network.ecsSecurityGroup;

    // Bedrock model IDs are resolved once so the container environment, the IAM grants,
    // and the dashboard ModelId dimensions share the value: config wins, else shared defaults.
    const embedModelId = props.bedrockEmbedModelId ?? DEFAULT_BEDROCK_MODEL_ID;
    const embedDimensions = String(props.bedrockEmbedDimensions ?? 1024);
    const inductionModelId =
      props.bedrockInductionLlmModelId ?? DEFAULT_BEDROCK_INDUCTION_MODEL_ID;
    const chatModelId =
      props.bedrockChatModelId ?? DEFAULT_BEDROCK_CHAT_MODEL_ID;
    // Grounding rerank defaults to the chat (Haiku-class) model — a cheap
    // reranker — matching the ontology-engine GROUNDING_LLM_MODEL_ID default.
    const groundingModelId = props.bedrockGroundingLlmModelId ?? chatModelId;
    // NL -> rule drafting (translate_rule / draft-rule route). Defaults to
    // Opus 5.5. The `us.` default is US-only, so outside the US app.ts passes
    // the effective chat model (configured, else the chat default) when
    // bedrockRuleModelId is unset (effectiveRuleModelId); the fallback below is
    // then only reached inside the US.
    const ruleModelId =
      props.bedrockRuleModelId ?? DEFAULT_BEDROCK_RULE_MODEL_ID;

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

    // 8 vCPU / 32 GB. Induction + accept (Bedrock embeds) and async ontology
    // teardown (Neptune DROP + AOSS drain) share this single task; 2 vCPU
    // bottlenecked BIRD e2e runs. The 20k-table induction fusion peak (~24-26 GB
    // from 360k column vectors held alongside one transient channel) OOM-killed
    // the task at 16 GB, so bump to 32 GB — 8 vCPU Fargate supports 16-60 GB in
    // 4 GB steps.
    const cpu = props.cpu ?? 8192;
    const memoryLimitMiB = props.memoryLimitMiB ?? 32768;
    this.containerPort = props.containerPort ?? 8001;
    const desiredCount = props.desiredCount ?? 1;

    const namespace = props.serviceNamespace;

    // We avoid direct construct prop refs (which create CloudFormation
    // cross-stack exports) and instead read the table names from SSM
    // parameters published by NamespaceStack and SourcesStack.
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );
    // Unified sources table — source of truth for both DATABASE and DOCUMENTS
    // sources. Published by SourcesStack.
    const sourcesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/sources/sources-table-name`,
    );

    // DataZone project-access role — IAM role registered as a member of
    // the namespace's DataZone project. The ECS task role assumes this role
    // before calling DataZone Search/GetAsset (project membership, not just
    // IAM permission, gates DataZone reads). Same pattern SourcesStack uses.
    const projectAccessRoleArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/smus/dz-project-access-role-arn`,
    );
    const projectAccessRole = iam.Role.fromRoleArn(
      this,
      "ProjectAccessRole",
      projectAccessRoleArn,
    );

    // DynamoDB Table (single-table PK/SK design)
    this.table = new dynamodb.Table(this, "OntologyEngineTable", {
      tableName: this.prefixed("ontology-engine"),
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy:
        this.envName === "prod"
          ? cdk.RemovalPolicy.RETAIN
          : cdk.RemovalPolicy.DESTROY,
    });

    // ECS Cluster
    this.cluster = new ecs.Cluster(this, "OntologyCluster", {
      clusterName: this.prefixed("ontology-cluster"),
      vpc,
    });

    // Task Definition
    const taskDef = new ecs.FargateTaskDefinition(this, "OntologyTaskDef", {
      family: this.prefixed("ontology-engine"),
      cpu,
      memoryLimitMiB,
    });
    grantGuardDutyAgentPull(taskDef);

    const logGroup = new logs.LogGroup(this, "OntologyLogGroup", {
      logGroupName: `/ecs/${this.prefixed("ontology-engine")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const imageUri = this.node.tryGetContext("ontology_engine_image_uri") as
      | string
      | undefined;
    const ecrRepositoryArn = this.node.tryGetContext("ecr_repository_arn") as
      | string
      | undefined;
    const ecrRepositoryName = this.node.tryGetContext("ecr_repository_name") as
      | string
      | undefined;

    // String(): context from cdk.json may be a non-string; CLI values always are.
    const oopsEndpoint = String(
      this.node.tryGetContext("oops_endpoint") ?? "",
    ).trim();
    // The scan POSTs the whole serialised ontology, so never over plaintext.
    // URL schemes are case-insensitive (RFC 3986), so HTTPS:// is accepted too.
    if (oopsEndpoint && !/^https:\/\//i.test(oopsEndpoint)) {
      throw new Error(
        `oops_endpoint must be an https:// URL (got "${oopsEndpoint}"): the OoPS! scan sends the serialised ontology to it.`,
      );
    }

    const preferIpv4BuildArgs = resolvePreferIpv4BuildArgs(
      this,
      imageUri && ecrRepositoryArn && ecrRepositoryName
        ? "ontology_engine_image_uri"
        : undefined,
    );
    let containerImage: ecs.ContainerImage;
    if (imageUri && ecrRepositoryArn && ecrRepositoryName) {
      const ecrRepo = cdk.aws_ecr.Repository.fromRepositoryAttributes(
        this,
        "OntologyEcrRepo",
        { repositoryArn: ecrRepositoryArn, repositoryName: ecrRepositoryName },
      );
      containerImage = ecs.ContainerImage.fromEcrRepository(
        ecrRepo,
        imageUri.split(":").pop() || "latest",
      );
    } else {
      containerImage = ecs.ContainerImage.fromAsset(Paths.root, {
        file: "packages/ontology-engine/Dockerfile",
        platform: cdk.aws_ecr_assets.Platform.LINUX_AMD64,
        buildArgs: preferIpv4BuildArgs,
      });
    }

    taskDef.addContainer("OntologyEngineContainer", {
      containerName: this.prefixed("ontology-engine"),
      image: containerImage,
      environment: {
        WORKBENCH_BACKEND: "opensearch_neptune",
        NDB_ENDPOINT: `https://${props.neptuneClusterEndpoint}:8182`,
        NDB_IAM_AUTH: "true",
        NDB_REGION: cdk.Aws.REGION,
        OSS_ENDPOINT: opensearchEndpoint,
        OSS_REGION: cdk.Aws.REGION,
        OSS_INDEX: opensearchCollectionName,
        OSS_DIMENSIONS: embedDimensions,
        ONTOLOGY_ARTIFACTS_BUCKET: props.ontologyArtifactsBucket.bucketName,
        DYNAMODB_TABLE: this.table.tableName,
        DYNAMODB_REGION: cdk.Aws.REGION,
        BEDROCK_REGION: cdk.Aws.REGION,
        BEDROCK_EMBED_MODEL_ID: embedModelId,
        BEDROCK_EMBED_DIMENSIONS: embedDimensions,
        LLM_MODEL_ID: inductionModelId,
        // Description generation reads its own variable (main.py) — set it from
        // the same resolved value so it cannot silently stay on a `us.` profile.
        DESCRIPTION_LLM_MODEL_ID: inductionModelId,
        // Shared BedrockClient default (source enrichment / ontology->rule
        // constraint inference). NL->rule drafting reads BEDROCK_RULE_MODEL_ID
        // (below) instead.
        BEDROCK_CHAT_MODEL_ID: chatModelId,
        // Grounding reranker model (ontology-engine). Defaults to the chat
        // (Haiku-class) model; override via bedrockGroundingLlmModelId for a
        // region-valid profile on a non-US deploy.
        GROUNDING_LLM_MODEL_ID: groundingModelId,
        // NL -> governance-rule drafting (translate_rule / draft-rule route).
        // Opus 5.5 by default; outside the US an unset bedrockRuleModelId
        // follows the effective chat model (effectiveRuleModelId in app.ts),
        // the same value as BEDROCK_CHAT_MODEL_ID. Absent the
        // var the engine falls back to the same Opus 5.5 literal
        // (coa_common.bedrock.FALLBACK_RULE_MODEL_ID).
        BEDROCK_RULE_MODEL_ID: ruleModelId,
        LLM_REGION: cdk.Aws.REGION,
        // SSM path to the Bedrock guardrail id — the app resolves it at runtime
        // and applies content filtering to LLM calls (constraint inference).
        ...(guardrails && {
          GUARDRAIL_SSM_PARAM: `${ssmPrefix}/bedrock/guardrail-id`,
          // The Ontology designer assistant screens what other people wrote
          // (the steward's message, its reading tools' results) with the
          // retrieval guardrail before the model reads it. Read at deploy time,
          // as the KG build task reads it, so the task role needs no
          // ssm:GetParameter on them; app.ts orders this stack after the
          // guardrail stack.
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
        CATALOG_SOURCE: "smus",
        SMUS_DOMAIN_ID: props.smusDomainId,
        NAMESPACES_TABLE: namespacesTableName,
        DATASOURCES_TABLE: sourcesTableName,
        SOURCES_TABLE: sourcesTableName,
        PROJECT_ACCESS_ROLE_ARN: projectAccessRoleArn,
        SOURCES_API_FN_NAME: `${this.prefixed("sources-api")}`,
        INDUCE_OUTPUT_DIR: "/tmp/induce",
        PORT: String(this.containerPort),
        // Optional OoPS! pitfall scan (Tier-3 validation). It sends the
        // serialised ontology to this endpoint, so it is opt-in: absent context
        // leaves the variable unset and the validator makes no request.
        ...(oopsEndpoint && { OOPS_ENDPOINT: oopsEndpoint }),
      },
      portMappings: [
        {
          containerPort: this.containerPort,
          protocol: ecs.Protocol.TCP,
        },
      ],
      logging: ecs.LogDrivers.awsLogs({
        streamPrefix: "ontology-engine",
        logGroup,
      }),
      healthCheck: {
        command: [
          "CMD-SHELL",
          `curl -sf http://localhost:${this.containerPort}/health || exit 1`,
        ],
        interval: cdk.Duration.seconds(30),
        timeout: cdk.Duration.seconds(10),
        retries: 5,
        // 90s gives FastAPI module-load (Neptune/OSS/Bedrock client construction
        // and AOSS data-access-policy propagation) time to settle before the
        // first probe is counted against the failure budget.
        startPeriod: cdk.Duration.seconds(90),
      },
    });

    // IAM Permissions

    // Neptune DB — read/write/delete for SPARQL queries + Graph Store Protocol
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
          "neptune-db:GetQueryStatus",
          "neptune-db:CancelQuery",
        ],
        // neptuneClusterArn already includes the ``/*`` suffix from
        // storage-stack.ts:formatArn (cluster-id/*). Do NOT append another.
        resources: [props.neptuneClusterArn],
      }),
    );
    // The designer's query console runs user- and assistant-written openCypher on the lexical graph
    // every namespace shares. The engine only reads openCypher, so Neptune refuses an openCypher
    // write from this role whatever gets past the console's guard; SPARQL writes are unaffected.
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "NoOpenCypherWrites",
        effect: iam.Effect.DENY,
        actions: [
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
        ],
        resources: [props.neptuneClusterArn],
        conditions: {
          StringEquals: { "neptune-db:QueryLanguage": "OpenCypher" },
        },
      }),
    );

    // OpenSearch Serverless — API access
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["aoss:APIAccessAll"],
        resources: [opensearchCollectionArn],
      }),
    );

    // AOSS Data Access Policy — full CRUD for embeddings
    const ossDataAccessPolicy = new opensearchserverless.CfnAccessPolicy(
      this,
      "OSSDataAccessPolicy",
      {
        name: this.aossName("ontology-oss"),
        type: "data",
        policy: JSON.stringify([
          {
            Rules: [
              {
                ResourceType: "index",
                Resource: [`index/${opensearchCollectionName}/*`],
                Permission: [
                  "aoss:CreateIndex",
                  "aoss:DescribeIndex",
                  "aoss:UpdateIndex",
                  "aoss:DeleteIndex",
                  "aoss:ReadDocument",
                  "aoss:WriteDocument",
                ],
              },
              {
                ResourceType: "collection",
                Resource: [`collection/${opensearchCollectionName}`],
                Permission: ["aoss:DescribeCollectionItems"],
              },
            ],
            Principal: [taskDef.taskRole.roleArn],
          },
        ]),
      },
    );

    // DynamoDB — full access to own table
    this.table.grantReadWriteData(taskDef.taskRole);

    // S3 — read/write ontology artifacts (Turtle, R2RML) for accepted proposals
    props.ontologyArtifactsBucket.grantReadWrite(taskDef.taskRole);

    // DynamoDB — read access to the namespaces table so the catalog reader
    // can look up ``dataZoneProjectId`` per namespace.
    const nsTable = dynamodb.Table.fromTableName(
      this,
      "NamespacesTable",
      namespacesTableName,
    );
    nsTable.grantReadData(taskDef.taskRole);

    // DynamoDB — read access to the unified sources table so the catalog
    // reader can verify a sourceId is registered before fetching DataZone
    // assets. Replaces the legacy datasourcesTable lookup that only knew
    // about JDBC sources.
    const srcTable = dynamodb.Table.fromTableName(
      this,
      "SourcesTable",
      sourcesTableName,
    );
    srcTable.grantReadData(taskDef.taskRole);

    // Bedrock — LLM (Converse) + Embeddings (InvokeModel)
    const region = cdk.Aws.REGION;
    const account = cdk.Aws.ACCOUNT_ID;
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "bedrock:InvokeModel",
          "bedrock:InvokeModelWithResponseStream",
          "bedrock:Converse",
          ...(guardrails ? ["bedrock:ApplyGuardrail"] : []),
        ],
        resources: [
          `arn:aws:bedrock:*::foundation-model/*`,
          `arn:aws:bedrock:*:${account}:inference-profile/*`,
          ...(guardrails
            ? [
                `arn:aws:bedrock:${region}:${account}:guardrail/*`,
                ...guardrailProfileResources(this),
              ]
            : []),
        ],
      }),
    );

    // AWS Marketplace — required for first-time Bedrock model subscription handshake.
    // When a task invokes a Marketplace-sourced Bedrock model for the first time in an
    // account, Bedrock completes an account-wide subscription automatically. Without
    // these permissions, the first InvokeModel call fails with AccessDeniedException
    // and induction proposals error at the Fetch metadata stage.
    // These actions have no resource-level ARN (IAM limitation, not a design choice).
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "aws-marketplace:ViewSubscriptions",
          "aws-marketplace:Subscribe",
        ],
        resources: ["*"],
      }),
    );

    // SSM — read the Bedrock guardrail id at runtime (content filtering on LLM
    // calls). Resolved lazily by the app; grant read on just that parameter.
    if (guardrails) {
      taskDef.taskRole.addToPrincipalPolicy(
        new iam.PolicyStatement({
          actions: ["ssm:GetParameter"],
          resources: [
            `arn:aws:ssm:${region}:${account}:parameter${ssmPrefix}/bedrock/guardrail-id`,
          ],
        }),
      );
    }

    // DataZone/SMUS — read catalog metadata. Two layers required:
    // 1. IAM permissions on the domain (below).
    // 2. Project membership — granted by assuming ``projectAccessRole``,
    //    which is registered as a DataZone project member in NamespaceStack.
    //    DataZone gates Search/GetAsset on project membership, not IAM alone.
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "datazone:GetAsset",
          "datazone:SearchAssets",
          "datazone:Search",
          "datazone:GetProject",
        ],
        resources: [
          `arn:aws:datazone:${region}:${account}:domain/${props.smusDomainId}`,
          `arn:aws:datazone:${region}:${account}:domain/${props.smusDomainId}/*`,
        ],
      }),
    );
    projectAccessRole.grantAssumeRole(taskDef.taskRole);

    // Sources Lambda — invoke for catalog column fetching during induction
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:aws:lambda:${region}:${account}:function:${this.prefixed("sources-api")}`,
        ],
      }),
    );

    // EventBridge: emit ontology.deployed events for VKG reload
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["events:PutEvents"],
        resources: [`arn:aws:events:${region}:${account}:event-bus/default`],
      }),
    );

    // CloudWatch — publish custom induction metrics (Bedrock rerank latency,
    // token usage, per-job cost) under the COA/Ontology namespace, plus
    // guardrail allow/block decisions under COA/Guardrails.
    // PutMetricData exposes no resource-level ARN, so least-privilege is
    // enforced with the ``cloudwatch:namespace`` condition key instead.
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
        conditions: {
          StringEquals: {
            "cloudwatch:namespace": ["COA/Ontology", "COA/Guardrails"],
          },
        },
      }),
    );

    // Fargate Service with Cloud Map service discovery
    // Uses ``cloudMapOptions`` (not ``serviceConnectConfiguration``) so the
    // task IPs are published as real Route 53 A records under
    // ontology-engine.<namespace>.local. Service Connect's namespace DNS is
    // only resolvable from inside another ECS task (via the Envoy sidecar),
    // which would block the api-proxy Lambda from reaching this service.
    this.service = new ecs.FargateService(this, "OntologyService", {
      serviceName: this.prefixed("ontology-engine"),
      cluster: this.cluster,
      taskDefinition: taskDef,
      desiredCount,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [ecsSecurityGroup],
      assignPublicIp: false,
      cloudMapOptions: {
        cloudMapNamespace: namespace,
        name: "ontology-engine",
        dnsRecordType: servicediscovery.DnsRecordType.A,
        dnsTtl: cdk.Duration.seconds(10),
      },
      circuitBreaker: { rollback: true },
      minHealthyPercent: 100,
      maxHealthyPercent: 200,
    });

    // Ensure the AOSS data access policy exists before tasks start probing
    // OpenSearch — without this, the first /readiness or _ensure_index call
    // races against policy creation and can return 403 long enough to trip
    // the deployment circuit breaker.
    this.service.node.addDependency(ossDataAccessPolicy);

    ecsSecurityGroup.addIngressRule(
      props.network.lambdaSecurityGroup,
      ec2.Port.tcp(this.containerPort),
      "Allow ontology-engine API from api-proxy Lambda",
    );

    // OE monitoring (cdk-monitoring-constructs)
    new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("ontology"),
      alarmAction: props.alarmAction,
    })
      .monitorFargateService(this.service)
      .monitorTable(this.table);

    // Out-of-process OOM observability: a SIGKILL runs neither `except` nor `finally`, so the
    // app's terminal PutMetricData never fires; an EventBridge rule and a memory alarm cover it.

    // (b) Memory alarm at 85% Maximum, 1 period. 85 < the facade's 90% (which
    // sampled 81% and never breached); Maximum (not the facade's Average)
    // catches the ramp. Wired to props.alarmAction like the facade alarms.
    const memoryAlarm = new cloudwatch.Alarm(
      this,
      "MemoryUtilizationHighAlarm",
      {
        alarmName: this.prefixed("ontology-memory-high"),
        alarmDescription:
          "Ontology induction task memory >= 85% — pre-OOM ramp; the 32GB task exit-137'd once at 100%",
        metric: this.service.metricMemoryUtilization({
          period: cdk.Duration.minutes(1),
          statistic: "Maximum",
        }),
        threshold: 85,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    props.alarmAction?.addAlarmActions({
      alarm: memoryAlarm,
      action: props.alarmAction,
    });

    // (a) EventBridge rule on ECS OOM. The exit-137/OutOfMemory label lives only
    // in the ECS Task State Change event, so route it to a durable metric.
    // rule → Logs log group + metric filter emitting COA/Ontology InductionTaskOOMKilled → alarm;
    // the log group also keeps the raw stop events for post-mortems.
    const oomLogGroup = new logs.LogGroup(this, "OomEventLogGroup", {
      logGroupName: `/aws/events/${this.prefixed("ontology-oom")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    new events.Rule(this, "OntologyTaskOomRule", {
      ruleName: this.prefixed("ontology-oom"),
      description:
        "Ontology induction ECS task stopped by OOM (OutOfMemory reason, or an essential container that exited 137)",
      eventPattern: {
        source: ["aws.ecs"],
        detailType: ["ECS Task State Change"],
        detail: {
          clusterArn: [this.cluster.clusterArn],
          lastStatus: ["STOPPED"],
          // Exit 137 alone is any SIGKILL, including ECS killing a task that
          // outlived its stop timeout during a deploy (stopCode
          // ServiceSchedulerInitiated). Count it only when the essential
          // container died on its own; an OOM during a stop still matches on
          // its OutOfMemory reason.
          $or: [
            { stoppedReason: [{ wildcard: "*OutOfMemory*" }] },
            { containers: { reason: [{ wildcard: "*OutOfMemory*" }] } },
            {
              stopCode: ["EssentialContainerExited"],
              containers: { exitCode: [137] },
            },
          ],
        },
      },
      targets: [new targets.CloudWatchLogGroup(oomLogGroup)],
    });

    // Metric filter — every event delivered to the log group is an OOM stop
    // (the rule already filtered), so match all events and emit a count of 1.
    new logs.MetricFilter(this, "OomEventMetricFilter", {
      logGroup: oomLogGroup,
      filterPattern: logs.FilterPattern.allEvents(),
      metricNamespace: "COA/Ontology",
      metricName: "InductionTaskOOMKilled",
      metricValue: "1",
      defaultValue: 0,
    });

    const oomAlarm = new cloudwatch.Alarm(this, "InductionTaskOomKilledAlarm", {
      alarmName: this.prefixed("ontology-oom-killed"),
      alarmDescription:
        "An ontology induction ECS task was OOM-killed (exit 137) — right-size memory or shard the workload",
      metric: new cloudwatch.Metric({
        namespace: "COA/Ontology",
        metricName: "InductionTaskOOMKilled",
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    props.alarmAction?.addAlarmActions({
      alarm: oomAlarm,
      action: props.alarmAction,
    });

    // CloudWatch Dashboard — Induction Performance, Load & Cost. The container emits all
    // custom metrics under COA/Ontology via PutMetricData (EMF is not extracted on this task).
    // NamespaceId is unbounded (ephemeral load-test namespaces), so custom-metric widgets use
    // SEARCH() MathExpressions; `usingMetrics` is intentionally empty for them.
    const inductionNamespace = "COA/Ontology";
    const defaultPeriod = cdk.Duration.minutes(5);
    const metricRegion = cdk.Aws.REGION;

    /** A SEARCH-based series across all NamespaceId dimensions for one metric. */
    const inductionSearch = (
      metricName: string,
      stat: string,
      label: string,
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SEARCH('{${inductionNamespace},NamespaceId} MetricName="${metricName}"', '${stat}', ${defaultPeriod.toSeconds()})`,
        label,
        usingMetrics: {},
        period: defaultPeriod,
        searchRegion: metricRegion,
      });

    /**
     * Same as `inductionSearch` but converts the `*DurationMs` value to MINUTES
     * for readability (a 60-min induce would otherwise read as 3,600,000 ms).
     * CloudWatch metric math broadcasts scalar division over the SEARCH array,
     * so appending `/60000` to the expression is valid. Display-only — emitted
     * metrics stay in milliseconds.
     */
    const inductionSearchMinutes = (
      metricName: string,
      stat: string,
      label: string,
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SEARCH('{${inductionNamespace},NamespaceId} MetricName="${metricName}"', '${stat}', ${defaultPeriod.toSeconds()})/60000`,
        label,
        usingMetrics: {},
        period: defaultPeriod,
        searchRegion: metricRegion,
      });

    /**
     * A SEARCH collapsed to a SINGLE series via SUM(), for use as a scalar
     * operand inside another MathExpression. Raw SEARCH() returns an ARRAY of
     * time series (one per NamespaceId), which cannot be combined with
     * arithmetic operators across two arrays — SUM() collapses each to one
     * series first.
     */
    const inductionSearchSum = (
      metricName: string,
      label: string,
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SUM(SEARCH('{${inductionNamespace},NamespaceId} MetricName="${metricName}"', 'Sum', ${defaultPeriod.toSeconds()}))`,
        label,
        usingMetrics: {},
        period: defaultPeriod,
        searchRegion: metricRegion,
      });

    /** AWS/Bedrock per-model metric (Invocations / InvocationThrottles / tokens). */
    const bedrockModelMetric = (
      metricName: string,
      modelId: string,
    ): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: "AWS/Bedrock",
        metricName,
        dimensionsMap: { ModelId: modelId },
        statistic: "Sum",
        period: defaultPeriod,
        region: metricRegion,
        label: `${modelId} ${metricName}`,
      });

    // Three DISTINCT Bedrock invokers feed these widgets, each priced on its
    // own tier — never overload one slot across two models, or a token series
    // gets double-counted / mispriced (grounding is Haiku-class, induction is
    // Sonnet-class). Grounding defaults to the chat model, so its term/series
    // is only emitted when it actually differs — otherwise the default deploy
    // would plot and charge the same Haiku series twice.
    // shortcut: the dashboard prices the induction invoker as Claude Sonnet 5 and
    // the chat/grounding invokers as Claude Haiku 4.5 whatever model is configured
    // (InductionJobCostUsd prices by the actual model id); pick the price table
    // from the model id if deployments commonly configure other models.
    const sonnetModelId = inductionModelId; // induction + description generation (Sonnet-priced)
    const haikuModelId = chatModelId; // enrichment / doc-ingestion invoker (Haiku-priced)
    const groundingDistinct = groundingModelId !== chatModelId;

    // USD per 1M tokens, copied from the AWS Price List (see bedrock-prices.ts,
    // which cites the usage types and effective dates). Each Claude invoker is
    // priced at the usage type its own profile prefix bills at (Standard for
    // us./jp./..., Standard, Global for global.); Cohere embed has a single rate
    // (the Price List gives it no global usage type).
    const sonnetPrice = tokenPriceFor(CLAUDE_SONNET_5_PRICE, sonnetModelId);
    const haikuPrice = tokenPriceFor(CLAUDE_HAIKU_4_5_PRICE, haikuModelId);
    const groundingPrice = tokenPriceFor(
      CLAUDE_HAIKU_4_5_PRICE,
      groundingModelId,
    );
    // Cost of one input/output series pair; token counts are divided by 1M
    // because the prices are per 1M tokens.
    const tokenCostTerm = (inId: string, outId: string, price: TokenPrice) =>
      `${inId}*${price.input}/1000000 + ${outId}*${price.output}/1000000`;

    const dashboard = new cloudwatch.Dashboard(this, "InductionDashboard", {
      dashboardName: this.prefixed("ontology-induction"),
      defaultInterval: cdk.Duration.days(1),
    });

    dashboard.addWidgets(
      new cloudwatch.TextWidget({
        markdown: [
          "# Ontology Induction — Performance, Load & Cost",
          "",
          `Metrics are emitted per **NamespaceId** under the \`${inductionNamespace}\` namespace via PutMetricData.`,
          "Induction widgets use CloudWatch SEARCH() so ephemeral load-test namespaces appear automatically.",
          "Duration widgets show p50/p90 across jobs (single-value-per-job datums).",
        ].join("\n"),
        width: 24,
        height: 3,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Stage durations (Average, min)",
        left: [
          inductionSearchMinutes(
            "FetchMetadataDurationMs",
            "Average",
            "FetchMetadata",
          ),
          inductionSearchMinutes(
            "GroundingLoadDurationMs",
            "Average",
            "GroundingLoad",
          ),
          inductionSearchMinutes("InduceDurationMs", "Average", "Induce"),
          inductionSearchMinutes("StoreDurationMs", "Average", "Store"),
          inductionSearchMinutes(
            "InductionJobDurationMs",
            "Average",
            "JobWallclock",
          ),
        ],
        leftYAxis: { label: "min", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Stage durations (p90, min)",
        left: [
          inductionSearchMinutes(
            "FetchMetadataDurationMs",
            "p90",
            "FetchMetadata p90",
          ),
          inductionSearchMinutes(
            "GroundingLoadDurationMs",
            "p90",
            "GroundingLoad p90",
          ),
          inductionSearchMinutes("InduceDurationMs", "p90", "Induce p90"),
          inductionSearchMinutes("StoreDurationMs", "p90", "Store p90"),
        ],
        leftYAxis: { label: "min", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Job wallclock (p50 / p90, min)",
        left: [
          inductionSearchMinutes(
            "InductionJobDurationMs",
            "p50",
            "JobWallclock p50",
          ),
          inductionSearchMinutes(
            "InductionJobDurationMs",
            "p90",
            "JobWallclock p90",
          ),
          inductionSearchMinutes("InduceDurationMs", "p50", "Induce p50"),
          inductionSearchMinutes("InduceDurationMs", "p90", "Induce p90"),
        ],
        leftYAxis: { label: "min", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Throughput / volume (Sum)",
        left: [
          inductionSearch("TablesProcessed", "Sum", "Tables"),
          inductionSearch("ColumnsProcessed", "Sum", "Columns"),
          inductionSearch("GroundedClassesMatched", "Sum", "Grounded"),
          inductionSearch("NovelClassesCreated", "Sum", "Novel"),
        ],
        leftYAxis: { label: "count", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Grounding quality",
        left: [
          inductionSearch("GroundedClassesMatched", "Sum", "Grounded"),
          inductionSearch("NovelClassesCreated", "Sum", "Novel"),
        ],
        right: [
          new cloudwatch.MathExpression({
            // novel rate = novel / (grounded + novel)
            expression: "novel / (grounded + novel)",
            label: "Novel rate",
            usingMetrics: {
              grounded: inductionSearchSum(
                "GroundedClassesMatched",
                "grounded",
              ),
              novel: inductionSearchSum("NovelClassesCreated", "novel"),
            },
            period: defaultPeriod,
          }),
        ],
        leftYAxis: { label: "count", showUnits: false },
        rightYAxis: { label: "rate", min: 0, max: 1, showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Bedrock rerank",
        left: [
          // The emitter publishes RerankInvocations (Sum) and RerankLatencyMs as a StatisticSet
          // (Average + Maximum), and no rerank-errors metric, so no errors series here.
          inductionSearch("RerankInvocations", "Sum", "Invocations"),
        ],
        right: [
          inductionSearch("RerankLatencyMs", "Average", "Latency avg (ms)"),
          inductionSearch("RerankLatencyMs", "Maximum", "Latency max (ms)"),
        ],
        leftYAxis: { label: "count", showUnits: false },
        rightYAxis: { label: "ms", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Bedrock cost (USD)",
        left: [inductionSearch("InductionJobCostUsd", "Sum", "Job cost (Sum)")],
        right: [
          new cloudwatch.MathExpression({
            expression: `SEARCH('{${inductionNamespace},NamespaceId,Stage} MetricName="BedrockInputTokens"', 'Sum', ${defaultPeriod.toSeconds()})`,
            label: "BedrockInputTokens by Stage",
            usingMetrics: {},
            period: defaultPeriod,
            searchRegion: metricRegion,
          }),
          new cloudwatch.MathExpression({
            expression: `SEARCH('{${inductionNamespace},NamespaceId,Stage} MetricName="BedrockOutputTokens"', 'Sum', ${defaultPeriod.toSeconds()})`,
            label: "BedrockOutputTokens by Stage",
            usingMetrics: {},
            period: defaultPeriod,
            searchRegion: metricRegion,
          }),
        ],
        leftYAxis: { label: "USD", showUnits: false },
        rightYAxis: { label: "tokens", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "AWS/Bedrock per-model",
        left: [
          bedrockModelMetric("Invocations", sonnetModelId),
          bedrockModelMetric("Invocations", haikuModelId),
          ...(groundingDistinct
            ? [bedrockModelMetric("Invocations", groundingModelId)]
            : []),
          bedrockModelMetric("Invocations", embedModelId),
        ],
        right: [
          bedrockModelMetric("InvocationThrottles", sonnetModelId),
          bedrockModelMetric("InvocationThrottles", haikuModelId),
          ...(groundingDistinct
            ? [bedrockModelMetric("InvocationThrottles", groundingModelId)]
            : []),
          bedrockModelMetric("InvocationThrottles", embedModelId),
        ],
        leftYAxis: { label: "invocations", showUnits: false },
        rightYAxis: { label: "throttles", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.SingleValueWidget({
        // The title names the rates so a reader knows the estimate assumes
        // these models (see the shortcut: comment above).
        title:
          "Estimated run cost from AWS/Bedrock tokens (USD, Sonnet 5 / Haiku 4.5 rates)",
        metrics: [
          new cloudwatch.MathExpression({
            // Total Bedrock spend.
            // si/so = induction (Sonnet), hi/ho = chat/enrichment (Haiku),
            // ei = embed (input-only). gi/go = grounding (Haiku), added only
            // when the grounding model differs from the chat model — otherwise
            // its tokens are already the hi/ho series and would be double-charged.
            // Cohere embed is input-only (no output term).
            expression: [
              tokenCostTerm("si", "so", sonnetPrice),
              tokenCostTerm("hi", "ho", haikuPrice),
              ...(groundingDistinct
                ? [tokenCostTerm("gi", "go", groundingPrice)]
                : []),
              `ei*${COHERE_EMBED_V4_INPUT_PRICE}/1000000`,
            ].join(" + "),
            label: "Est. cost (USD)",
            usingMetrics: {
              si: bedrockModelMetric("InputTokenCount", sonnetModelId),
              so: bedrockModelMetric("OutputTokenCount", sonnetModelId),
              hi: bedrockModelMetric("InputTokenCount", haikuModelId),
              ho: bedrockModelMetric("OutputTokenCount", haikuModelId),
              ...(groundingDistinct
                ? {
                    gi: bedrockModelMetric("InputTokenCount", groundingModelId),
                    go: bedrockModelMetric(
                      "OutputTokenCount",
                      groundingModelId,
                    ),
                  }
                : {}),
              ei: bedrockModelMetric("InputTokenCount", embedModelId),
            },
            period: defaultPeriod,
          }),
        ],
        // Sum spans the whole selected time range, so this reads as the cost of the run in view.
        setPeriodToTimeRange: true,
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "ECS service utilization (%)",
        left: [
          this.service.metricCpuUtilization({
            period: defaultPeriod,
            label: "CPU",
          }),
          this.service.metricMemoryUtilization({
            period: defaultPeriod,
            label: "Memory",
          }),
        ],
        leftYAxis: { label: "%", min: 0, max: 100, showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.SingleValueWidget({
        title: "Errors & throttles (Sum)",
        metrics: [
          inductionSearch("InductionJobErrors", "Sum", "Job errors"),
          bedrockModelMetric("InvocationThrottles", sonnetModelId),
          bedrockModelMetric("InvocationThrottles", haikuModelId),
          ...(groundingDistinct
            ? [bedrockModelMetric("InvocationThrottles", groundingModelId)]
            : []),
          bedrockModelMetric("InvocationThrottles", embedModelId),
        ],
        width: 24,
        height: 6,
      }),
    );

    // SSM Parameters
    new ssm.StringParameter(this, "SsmOntologyClusterArn", {
      parameterName: `${ssmPrefix}/ontology-engine/cluster-arn`,
      stringValue: this.cluster.clusterArn,
    });

    new ssm.StringParameter(this, "SsmOntologyServiceName", {
      parameterName: `${ssmPrefix}/ontology-engine/service-name`,
      stringValue: this.service.serviceName,
    });

    // Republishing the Cloud Map namespace ARN keeps the network-stack export: the deployed
    // ontology stack still imports it, and CFN refuses to drop an imported export.
    new ssm.StringParameter(this, "SsmServiceNamespaceArn", {
      parameterName: `${ssmPrefix}/ontology-engine/service-namespace-arn`,
      stringValue: namespace.namespaceArn,
      description:
        "Cloud Map private DNS namespace ARN (consumed by ontology services)",
    });

    new ssm.StringParameter(this, "SsmOntologyEndpoint", {
      parameterName: `${ssmPrefix}/ontology-engine/endpoint`,
      stringValue: `http://ontology-engine.${namespace.namespaceName}:${this.containerPort}`,
    });

    new ssm.StringParameter(this, "SsmOntologyTableName", {
      parameterName: `${ssmPrefix}/ontology-engine/dynamodb-table`,
      stringValue: this.table.tableName,
    });

    // API Proxy Lambda (forwards API Gateway → ECS via Cloud Map DNS)
    const apiProxyFn = new lambda.Function(this, "ApiProxyFn", {
      functionName: this.prefixed(ONTOLOGY_API_PROXY_FUNCTION_NAME),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "coa_ontology.api_proxy_handler.handler",
      // Merges libs/common/src into the asset root so
      // `coa_common` (used for resolve_region) is importable.
      // Its runtime deps (structlog, pydantic-settings, etc. — see
      // libs/common/pyproject.toml) are listed in the requirements file next
      // to the handler's lock, since the Lambda has no package of its own.
      code: bundlePython({
        srcDirs: [Paths.ontologyEngineSrc, Paths.commonLib],
        requirementsFile: fromRoot(
          "packages/ontology-engine/lambda/api-proxy/requirements.lock.txt",
        ),
      }),
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.network.lambdaSecurityGroup],
      environment: {
        // Use the FQDN under the Cloud Map private DNS namespace. The short
        // name ``ontology-engine`` only resolves from inside ECS tasks
        // (which inject the namespace as a search domain); Lambda's
        // resolver requires the fully-qualified name.
        ONTOLOGY_ENGINE_ENDPOINT: `http://ontology-engine.${namespace.namespaceName}:${this.containerPort}`,
        SOURCES_TABLE: sourcesTableName,
        NEPTUNE_ENDPOINT: props.neptuneClusterEndpoint,
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        ALLOWED_ORIGIN: props.allowedOrigin,
        RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
      },
    });
    // The caller's allowedMetrics grant, read through the PrincipalIndex GSI
    // only, exactly as the metric API reads it.
    apiProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:Query"],
        resources: [
          `${props.resourceRoleMappingsTable.tableArn}/index/PrincipalIndex`,
        ],
      }),
    );
    // A failed grant read answers 503; the proxy's 5xx metrics say nothing about
    // why, so it is counted from the log, as the metric API's is.
    const grantReadFailures = new logs.MetricFilter(
      this,
      "ProxyGrantReadFailedFilter",
      {
        logGroup: apiProxyFn.logGroup,
        filterPattern: logs.FilterPattern.stringValue(
          "$.event",
          "=",
          "metric_grant_read_failed",
        ),
        metricNamespace: "COA/OntologyProxy",
        metricName: "MetricGrantReadFailed",
        metricValue: "1",
      },
    ).metric({ statistic: "Sum", period: cdk.Duration.minutes(5) });
    const grantReadFailedAlarm = new cloudwatch.Alarm(
      this,
      "ProxyGrantReadFailedAlarm",
      {
        alarmName: this.prefixed("ontology-proxy-grant-read-failed"),
        alarmDescription:
          "The ontology API proxy could not read a caller's allowedMetrics grant (ResourceRoleMappings) " +
          "and answered 503. Search the ApiProxyFn log for metric_grant_read_failed.",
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
    // StartInduction is retry-safe with a clientToken; the proxy (not the ECS
    // service) enforces it because only it sees the caller identity.
    grantIdempotencyTable(this, apiProxyFn);
    // System-health check describes only the sources table (SOURCES_TABLE).
    apiProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "HealthCheckDescribeSourcesTable",
        actions: ["dynamodb:DescribeTable"],
        resources: [srcTable.tableArn],
      }),
    );
    apiProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["neptune-db:ReadDataViaQuery", "neptune-db:GetQueryStatus"],
        resources: [props.neptuneClusterArn],
      }),
    );
    // aoss:BatchGetCollection does not support resource-level permissions
    // (AWS limitation — no resource type in the Service Authorization
    // Reference), so it must use "*". It is a read-only control-plane call
    // returning collection metadata (status, endpoints), never index data.
    apiProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "HealthCheckBatchGetCollection",
        actions: ["aoss:BatchGetCollection"],
        resources: ["*"],
      }),
    );

    new ssm.StringParameter(this, "SsmOntologyApiFnArn", {
      parameterName: `${ssmPrefix}/ontology-engine/api-fn-arn`,
      stringValue: apiProxyFn.functionArn,
    });

    // Outputs
    new cdk.CfnOutput(this, "OntologyServiceEndpoint", {
      value: `http://ontology-engine.${namespace.namespaceName}:${this.containerPort}`,
      description: "Ontology Engine internal endpoint via Cloud Map DNS",
    });

    new cdk.CfnOutput(this, "OntologyTableName", {
      value: this.table.tableName,
      description: "Ontology Engine DynamoDB table name",
    });
  }
}
