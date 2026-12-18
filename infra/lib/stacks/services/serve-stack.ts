// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as opensearchserverless from "aws-cdk-lib/aws-opensearchserverless";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { DockerImageAsset, Platform } from "aws-cdk-lib/aws-ecr-assets";
import { Construct, Node } from "constructs";
import { addVpceOnlyRuntimePolicies } from "../../utils/agentcore-policy";
import { graphSourceNeptuneClusterArns } from "../../utils/graph-source-clusters";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import {
  contextFlag,
  resolveContext,
  DEFAULT_QUERY_INTEGRATION_TIMEOUT_S,
  resolveQueryIntegration,
  guardrailProfileResources,
  prefixedLambdaArn,
  resolvePreferIpv4BuildArgs,
} from "../../context";
import { METRIC_API_FUNCTION_NAME } from "./metric-service-stack";
import {
  SERVE_ROUTE_DEFAULT_S,
  serveResolveSeconds,
  serveRouteSeconds,
} from "../../utils/metric-timeouts";
import {
  SERVE_MEMORY_ACTIONS,
  SERVE_MODEL_ACTIONS,
  embeddingArns,
  modelArns,
} from "../../aspects/deny-bedrock";
import { agentCoreSupportedSubnets } from "../../utils/agentcore-az";
import { retainAgentCoreSecurityGroup } from "../../utils/agentcore-teardown";
import { brandEnv } from "../../utils/brand-env";
import {
  GOVERNED_REFUSAL_POLICIES,
  optionalContextEnv,
} from "../../utils/context-env";
import { parseEcrImageUri } from "../../utils/ecr-utils";
import { bundlePython } from "../../utils/python-bundling";
import { fromRoot, Paths } from "../../paths";
import { DynamoDBTable, SCLStack, SclMonitoring } from "../../constructs";
import {
  CONNECTOR_SPILL_KEY_GLOB,
  CONNECTOR_SPILL_KMS_TAG_KEY,
  CONNECTOR_SPILL_KMS_TAG_VALUE,
  CONNECTOR_TAG_KEY,
  CONNECTOR_TAG_VALUE,
  DEFAULT_BEDROCK_LLM_MODEL_ID,
  DEFAULT_BEDROCK_ROUTER_MODEL_ID,
  DEFAULT_DOC_SIGNAL_MIN_SCORE,
  DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN,
  DEFAULT_BEDROCK_MODEL_ID,
  DEFAULT_GRAPH_URI_BASE,
} from "../../constants";
import { TABLE_NAMES } from "@coa/shared";

/** The deploy-config threshold, checked at synth so a bad value fails the deploy, not the runtime. */
export function docSignalMinScore(value: number | undefined): number {
  if (value === undefined) return DEFAULT_DOC_SIGNAL_MIN_SCORE;
  if (
    typeof value !== "number" ||
    !Number.isFinite(value) ||
    value < 0 ||
    value > 1
  ) {
    throw new Error(
      `docSignalMinScore must be a number from 0 to 1, got ${JSON.stringify(value)}`,
    );
  }
  return value;
}

/** The deploy-config standout margin, checked at synth so a bad value fails the deploy, not the runtime. */
export function docSignalStandoutMargin(value: number | undefined): number {
  if (value === undefined) return DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN;
  if (
    typeof value !== "number" ||
    !Number.isFinite(value) ||
    value < 0 ||
    value > 1
  ) {
    throw new Error(
      `docSignalStandoutMargin must be a number from 0 to 1, got ${JSON.stringify(value)}`,
    );
  }
  return value;
}

export interface ServeStackProps extends cdk.StackProps {
  /** VPC for AgentCore Runtime network interfaces. */
  readonly vpc: ec2.IVpc;
  /** Security group attached to the AOSS VPC endpoint — AgentCore SG needs ingress here. */
  readonly aossSecurityGroup: ec2.ISecurityGroup;
  /** Neptune cluster security group — AgentCore SG needs ingress here (Gremlin/SPARQL). */
  readonly neptuneSecurityGroup: ec2.ISecurityGroup;
  /** Security group of the VKG ECS services — AgentCore SG needs ingress here (SPARQL translation). */
  readonly vkgSecurityGroup: ec2.ISecurityGroup;
  /** Lambda security group (allowAllOutbound) for AOSS proxy. TODO(aoss-proxy): remove */
  readonly lambdaSecurityGroup: ec2.ISecurityGroup;
  /** Neptune cluster ARN — graph store for ontology traversal. */
  readonly neptuneClusterArn: string;
  /** Neptune cluster writer endpoint (host for SigV4 Gremlin/SPARQL). */
  readonly neptuneEndpoint: string;

  /** S3 bucket ARN — compiled ontology artifacts (OWL, R2RML). */
  readonly ontologyBucketArn: string;
  /** S3 bucket NAME — compiled ontology artifacts. Exposed to the serve runtime
   * as SHACL_ARTIFACTS_BUCKET so runtime SHACL validation can read the published
   * constraints_shacl.ttl / r2rml.ttl (the IAM read grant is on ontologyBucketArn). */
  readonly ontologyBucketName: string;
  /** VKG translation service endpoint (e.g. http://vkg.coa-dev-services.local:8080). */
  readonly vkgEndpoint: string;
  /** S3 bucket name for Athena query results. */
  readonly athenaResultsBucketName?: string;
  /**
   * Roles DDB table (authnz stack) — the serve-path Cedar authorizer loads
   * role policies from DDB (control-plane parity, enables namespace-custom
   * policies on the data path). Required, matching {@link ApiStack}; the authnz
   * stack always provides it. Seed-only operation is selected at the runtime
   * layer (the `ROLES_TABLE_NAME` env var being unset), not by omitting it here.
   */
  readonly rolesTable: dynamodb.ITable;
  /** Resource-role-mappings DDB table (authnz stack) — resolves principal
   *  (user/group) grants to globalRoles/resourceRoles for Cedar evaluation. */
  readonly resourceRoleMappingsTable: dynamodb.ITable;
  /**
   * AgentCore-supported AZ **names** for the deploying account (resolved
   * in the app entrypoint). Used to defensively filter the subnets handed
   * to AgentCore Runtime. Omit to pass all subnets through.
   */
  readonly agentCoreAzNames?: string[];
  /**
   * Private mode (#1769): the AgentCore VPC endpoint the runtime may be invoked
   * through. When set, the runtime and its DEFAULT endpoint get resource
   * policies that deny every other source.
   */
  readonly agentCoreVpcEndpointId?: string;

  /** Bedrock LLM model ID for query resolution (NL-to-SPARQL, synthesis).
   *  Defaults to DEFAULT_BEDROCK_LLM_MODEL_ID when omitted. */
  readonly bedrockLlmModelId?: string;

  /** Bedrock model ID for the query router's intent classifier. A fast Haiku-class
   *  model run before any tier. Defaults to DEFAULT_BEDROCK_ROUTER_MODEL_ID. */
  readonly routerModelId?: string;

  /** Document-search relevance threshold (deploy-config key docSignalMinScore),
   *  0 to 1. Defaults to DEFAULT_DOC_SIGNAL_MIN_SCORE. */
  readonly docSignalMinScore?: number;

  /** Document standout margin (deploy-config key docSignalStandoutMargin), 0 to 1:
   *  how far the top relevant document must lead the next for a figure question to
   *  escalate to deep reasoning. Defaults to DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN. */
  readonly docSignalStandoutMargin?: number;

  /** Bedrock embedding model ID for query embedding + the graphrag lexical
   *  retriever. MUST match what doc-kg-build ingested with; resolved from the
   *  SSM deploy config so a non-US deploy can set a region-appropriate model
   *  Falls back to the shared default when omitted. */
  readonly bedrockEmbedModelId?: string;

  /** Explicit per-request model overrides. Without a list, dev allows any model and other environments allow the query model. */
  readonly allowedOverrideModels?: string[];

  /** OE alarm action strategy (SNS/chatbot routing). */
  readonly alarmAction?: IAlarmActionStrategy;
  /**
   * Publish the runtime role as `/{prefix}/{env}/serve/runtime-role-arn`, the query
   * consumer the sources pipeline grants. False when the metric Lambda keeps it.
   * @default true
   */
  readonly publishQueryConsumerRole?: boolean;
  /**
   * The region the app deploys to (CDK_DEFAULT_REGION). The coa-dev stacks are environment-agnostic, so
   * their own region is a token at synth; checks that need a concrete region use this one.
   */
  readonly deployRegion?: string;
}

/**
 * Serve layer: Context Manager on Bedrock AgentCore Runtime.
 *
 * Uses the L2 alpha construct (@aws-cdk/aws-bedrock-agentcore-alpha) which
 * handles role trust policy, workload identity, and runtime lifecycle
 * automatically — matching the proven Fusion pattern.
 *
 * The runtime is created only when `context_manager_image_uri` CDK context
 * is provided. When omitted (local dev), only the AOSS data access policy
 * and SG ingress rule are created.
 */
/** Context key → serve env var for the runtime SHACL switches. */
const SHACL_SWITCHES: ReadonlyArray<readonly [string, string]> = [
  ["shacl_validation_enabled", "SHACL_VALIDATION_ENABLED"],
  ["shacl_blocking", "SHACL_BLOCKING"],
  ["shacl_graph_validation_enabled", "SHACL_GRAPH_VALIDATION_ENABLED"],
  ["shacl_dr_validation_enabled", "SHACL_DR_VALIDATION_ENABLED"],
];

const TRUE_FLAG_VALUES = new Set(["true", "1", "yes"]);
const FALSE_FLAG_VALUES = new Set(["false", "0", "no"]);

/**
 * The SHACL switch env vars whose context key is set, normalised to "true"/"false".
 * Accepts true/1/yes and false/0/no; any other value fails synth, so a typo
 * cannot silently turn a switch the wrong way.
 */
export function shaclSwitchEnv(node: Node): Record<string, string> {
  const env: Record<string, string> = {};
  for (const [key, name] of SHACL_SWITCHES) {
    const raw: unknown = node.tryGetContext(key);
    if (raw === undefined) continue;
    const value = String(raw).trim().toLowerCase();
    if (TRUE_FLAG_VALUES.has(value)) {
      env[name] = "true";
    } else if (FALSE_FLAG_VALUES.has(value)) {
      env[name] = "false";
    } else {
      throw new Error(
        `CDK context ${key}=${String(raw)} is not a boolean; use true/1/yes or false/0/no.`,
      );
    }
  }
  return env;
}

export class ServeStack extends SCLStack {
  public readonly agentRuntimeName: string;
  /** AOSS search proxy Lambda ARN — shared with MCP stack. */
  public readonly aossProxyLambdaArn: string;
  /** AgentCore Runtime public invocations endpoint for SSE streaming. */
  public readonly queryEndpoint?: string;
  /** The runtime's execution role (DenyBedrock leaves it only the workload tokens). */
  public readonly runtimeRole?: iam.IRole;
  /** coa-dev-serve-bedrock, the one role serve calls models and memory with. */
  public readonly bedrockRole?: iam.IRole;
  /** The runtime's SessionMemory ARN (the exception's AgentCore cap). */
  public readonly memoryArn?: string;

  constructor(scope: Construct, id: string, props: ServeStackProps) {
    super(scope, id, props);
    this.addComponentTag("serve");

    // Removed knob: throwing beats ignoring, which would be the same silent
    // misconfiguration moved to synth time.
    if (this.node.tryGetContext("graph_uri_template") !== undefined) {
      throw new Error(
        "The `graph_uri_template` CDK context parameter was removed: it moved " +
          "serve (the graph reader) without the writers, so the prefix matched " +
          "no named graphs. Change DEFAULT_GRAPH_URI_BASE in " +
          "infra/lib/constants.ts instead — it feeds serve and metric-service " +
          "both, and ontology-engine's fallback must match it.",
      );
    }

    this.agentRuntimeName = this.prefixed("context-manager");

    const region = cdk.Stack.of(this).region;
    const account = cdk.Stack.of(this).account;
    const { prefix, ssmPrefix } = resolveContext(this.node);

    // ── Resolve OpenSearch config via SSM (decoupled from storage stack exports) ──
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

    // ── Construct sources table name deterministically ─────────────────
    // Avoids an SSM cross-stack read from SourcesStack (which would create a
    // circular dependency when SourcesStack needs this stack's runtime role ARN).
    const dataSourcesTableName = this.prefixed(TABLE_NAMES.SOURCES);
    const dataSourcesTableArn = `arn:aws:dynamodb:${region}:${account}:table/${dataSourcesTableName}`;

    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );

    // IdP issuer/client IDs via SSM (avoids a cross-stack export on the auth
    // stack's UserPool/UserPoolClient/McpClient — see idp-authentication-stack.ts
    // for the writer). The MCP client ID is included in the allowed audience so
    // ID tokens minted for the MCP/CLI client are also accepted.
    const issuerUrl = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/issuer`,
    );
    const clientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/userpool-client-id`,
    );
    const mcpClientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/mcp-client-id`,
    );
    // The JWT claim name carrying group membership — "cognito:groups" for
    // Cognito, or the customer's configured claim (oidcSettings.groupClaim,
    // default "groups") for direct OIDC. Read from SSM instead of hardcoding
    // DEFAULT_GROUP_CLAIM ("cognito:groups"): that constant is wrong on the
    // OIDC path and silently breaks all group-based role resolution.
    const groupClaimName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/authentication-group-token-name`,
    );
    const namespacesTableArn = `arn:aws:dynamodb:${region}:${account}:table/${namespacesTableName}`;

    // DataZone (read-only): the SQL firewall reads the physical columns the source
    // scan records for a table under a caller's columnDenylist. DataZone gates
    // Search/GetAsset on project membership, so serve assumes the shared
    // project-access role (a project member) with a session policy limited to
    // datazone:Search and datazone:GetAsset; the runtime role itself gets only
    // sts:AssumeRole on that one role. Serve reads the domain id and the role ARN
    // from SSM_PREFIX at run time (the runtime is at its environment-variable limit).
    const projectAccessRoleArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/smus/dz-project-access-role-arn`,
    );

    const runtimeName = this.agentRuntimeName.replace(/-/g, "_");
    // Structured requests and governed Tier 1 call EvaluateMetrics by invoking the metric API function directly, the
    // one way serve reaches it (API Gateway's 29 s integration limit would cut a long count off). The function's ARN
    // is built from its fixed name, as the MCP stack does, so serve takes no dependency on the metric-service stack
    // (serve and mcp share one image asset). The setting and the grant below are unconditional. The retired context
    // keys serve_evaluate_api_url and serve_metric_transport fail the synth (assertNoRetiredContextKeys).
    const metricApiLambdaArn = prefixedLambdaArn(
      this,
      METRIC_API_FUNCTION_NAME,
    );
    // The timeout chain (utils/metric-timeouts.ts): serve's request cap (200 s) over the one governed call (130 s),
    // which the metric function's direct budget (140 s) bounds in turn.
    const resolveTimeoutS = serveResolveSeconds(this.node);
    const tier1RouteS = serveRouteSeconds(this.node);
    const tier1RefreshIntervalS = refreshInterval(
      this.node.tryGetContext("serve_tier1_refresh_interval_s"),
    );
    if (this.node.tryGetContext("tier1_matcher_mode") !== undefined) {
      throw new Error(
        "tier1_matcher_mode is replaced by serve_tier1_llm_matcher: leave it unset (on, cascade) where you used " +
          "cascade, and use -c serve_tier1_llm_matcher=false for spaCy only",
      );
    }
    // On (the default), the Tier 1 LLM matcher runs after spaCy declines ("cascade"); off, spaCy only, no model call.
    const tier1MatcherMode = contextFlag(
      this.node,
      "serve_tier1_llm_matcher",
      true,
    )
      ? "cascade"
      : "spacy";
    // Governed Tier 1 settings, each passed only when its context key is set, so serve's defaults stay the source of
    // truth: the refusal policy, the members bound (a larger read is refused) and the LLM-matcher confidence.
    const governedEnv = optionalContextEnv(this.node, {
      governed_refusal_policy: "COA_GOVERNED_REFUSAL_POLICY",
      tier1_max_members: "TIER1_MAX_MEMBERS",
      tier1_llm_match_confidence: "TIER1_LLM_MATCH_CONFIDENCE",
    });
    const refusalPolicy = governedEnv.COA_GOVERNED_REFUSAL_POLICY;
    if (
      refusalPolicy !== undefined &&
      !GOVERNED_REFUSAL_POLICIES.includes(refusalPolicy.trim().toLowerCase())
    ) {
      throw new Error(
        `governed_refusal_policy must be one of ${GOVERNED_REFUSAL_POLICIES.join(", ")} (got "${refusalPolicy}")`,
      );
    }

    // ── Security Group ──────────────────────────────────────────────────

    const agentCoreSg = new ec2.SecurityGroup(this, "AgentCoreSG", {
      vpc: props.vpc,
      description: "AgentCore Runtime - Context Manager",
      allowAllOutbound: false,
    });
    // Its ENIs outlive the runtime by hours; destroy.sh deletes it afterwards.
    retainAgentCoreSecurityGroup(agentCoreSg);

    // COA-owned peers (Neptune, VKG) are addressed by security group, not by
    // VPC CIDR: an imported VPC can pin workloads to secondary-CIDR subnets
    // that the primary CIDR does not cover. HTTPS to VPC endpoints is covered
    // by the 0.0.0.0/0 rule.
    const vkgPort = 8080;
    agentCoreSg.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      "HTTPS to VPC endpoints and external services via NAT",
    );
    agentCoreSg.addEgressRule(
      props.neptuneSecurityGroup,
      ec2.Port.tcp(8182),
      "Neptune Gremlin/SPARQL",
    );
    // A graph source is a customer Neptune cluster, not COA-owned, so like JDBC
    // its in-VPC egress stays CIDR-based (primary CIDR; peer ranges below).
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(8182),
      "SPARQL (graph source) within VPC",
    );
    agentCoreSg.addEgressRule(
      props.vkgSecurityGroup,
      ec2.Port.tcp(vkgPort),
      "VKG SPARQL translation",
    );
    // Customer databases are not COA-owned, so JDBC egress stays CIDR-based.
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(5432),
      "PostgreSQL to JDBC sources within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(3306),
      "MySQL to JDBC sources within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(1433),
      "MSSQL to JDBC sources within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(5439),
      "Redshift to JDBC sources within VPC",
    );

    // ── Cross-VPC JDBC egress (peering / TGW destination CIDRs) ──────
    // When jdbc_peer_cidrs or jdbc_tgw_cidrs are configured, the serve
    // runtime must reach databases in those remote networks. Without these
    // rules, connections hang at 60s (TCP SYN silently dropped by SG).
    // Standard DB ports: PostgreSQL(5432), MySQL(3306), MSSQL(1433), Redshift(5439).
    const jdbcDbPorts = [5432, 3306, 1433, 5439];
    const parseCidrs = (key: string): string[] => {
      const raw = this.node.tryGetContext(key);
      if (typeof raw !== "string" || !raw.trim()) {
        return [];
      }
      return raw
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
    };
    const remoteCidrs = [
      ...parseCidrs("jdbc_peer_cidrs"),
      ...parseCidrs("jdbc_tgw_cidrs"),
    ];
    for (const cidr of remoteCidrs) {
      for (const port of jdbcDbPorts) {
        agentCoreSg.addEgressRule(
          ec2.Peer.ipv4(cidr),
          ec2.Port.tcp(port),
          `JDBC port ${port} to peer network ${cidr}`,
        );
      }
      // An RDF_SPARQL graph source can be a Neptune cluster in a peered / TGW
      // network; the in-VPC graph-source 8182 rule above does not reach it. The remote
      // cluster's own SG must also admit 8182 from this VPC (owned by that cluster).
      agentCoreSg.addEgressRule(
        ec2.Peer.ipv4(cidr),
        ec2.Port.tcp(8182),
        `SPARQL (graph source) to peer network ${cidr}`,
      );
    }

    // Allow AgentCore → AOSS VPC endpoint (L1 to avoid cross-stack cycle)
    new ec2.CfnSecurityGroupIngress(this, "AossVpceIngress", {
      groupId: props.aossSecurityGroup.securityGroupId,
      ipProtocol: "tcp",
      fromPort: 443,
      toPort: 443,
      sourceSecurityGroupId: agentCoreSg.securityGroupId,
      description: "Allow HTTPS from AgentCore to AOSS VPC endpoint",
    });

    // Allow AgentCore → Neptune (L1 to avoid cross-stack cycle). Without this,
    // agentCoreSg's egress rule on 8182 is necessary but not sufficient —
    // Neptune's own SG only allowed ingress from the ECS and Lambda SGs, so
    // every Gremlin/SPARQL call from the AgentCore runtime hung until
    // ConnectTimeout (~30s) and Tier-1/Tier-2 resolution never completed.
    new ec2.CfnSecurityGroupIngress(this, "NeptuneIngress", {
      groupId: props.neptuneSecurityGroup.securityGroupId,
      ipProtocol: "tcp",
      fromPort: 8182,
      toPort: 8182,
      sourceSecurityGroupId: agentCoreSg.securityGroupId,
      description: "Allow Neptune Gremlin/SPARQL from AgentCore runtime",
    });

    // Allow AgentCore → VKG services (L1 to avoid cross-stack cycle). The serve
    // runtime is the only VKG client, so this replaces a VPC-CIDR-wide ingress.
    new ec2.CfnSecurityGroupIngress(this, "VkgIngress", {
      groupId: props.vkgSecurityGroup.securityGroupId,
      ipProtocol: "tcp",
      fromPort: vkgPort,
      toPort: vkgPort,
      sourceSecurityGroupId: agentCoreSg.securityGroupId,
      description: "Allow VKG SPARQL translation from AgentCore runtime",
    });

    // ── AOSS Search Proxy Lambda ──────────────────────────────────────
    // AgentCore containers cannot access AOSS data plane directly (service
    // principal not recognized). Route vector search through a Lambda proxy
    // whose role IS recognized by AOSS. Remove when AWS fixes this.

    const proxyCode = bundlePython({
      srcDirs: [
        fromRoot("packages/context-manager/lambda/aoss-search-proxy"),
        // index.py imports coa_common (resolve_region); include
        // libs/common/src + its runtime deps or the Lambda fails at import
        // with Runtime.ImportModuleError: No module named
        // 'coa_common'.
        fromRoot("libs/common/src"),
      ],
      requirementsFile: fromRoot(
        "packages/context-manager/lambda/aoss-search-proxy/requirements.lock.txt",
      ),
      architecture: "arm64",
    });

    const aossProxyFn = new lambda.Function(this, "AossSearchProxyFn", {
      functionName: this.prefixed("aoss-search-proxy"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "index.handler",
      code: proxyCode,
      timeout: cdk.Duration.seconds(30),
      memorySize: 512,
      environment: {
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
      },
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
    });

    // Expose for MCP stack to share the same proxy
    this.aossProxyLambdaArn = aossProxyFn.functionArn;

    // Write to SSM so other stacks can read without cross-stack exports
    new ssm.StringParameter(this, "AossProxyArnParam", {
      parameterName: `${ssmPrefix}/serve/aoss-proxy-lambda-arn`,
      stringValue: aossProxyFn.functionArn,
      description: "AOSS search proxy Lambda ARN (shared with MCP stack)",
    });

    aossProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["aoss:APIAccessAll"],
        resources: [opensearchCollectionArn],
      }),
    );

    new opensearchserverless.CfnAccessPolicy(this, "OSSProxyDataAccess", {
      name: this.aossName("proxy-read-only"),
      type: "data",
      // NOTE: keep this description in sync with the deployed policy. AOSS's
      // UpdateAccessPolicy API rejects an update that only removes the
      // description (InvalidRequest), which would fail the whole stack update,
      // so it must be preserved rather than dropped.
      description: "Read-only data access for AOSS search proxy Lambda",
      policy: JSON.stringify([
        {
          Rules: [
            {
              ResourceType: "index",
              Resource: [`index/${opensearchCollectionName}/*`],
              Permission: ["aoss:DescribeIndex", "aoss:ReadDocument"],
            },
            {
              ResourceType: "collection",
              Resource: [`collection/${opensearchCollectionName}`],
              Permission: ["aoss:DescribeCollectionItems"],
            },
          ],
          Principal: [aossProxyFn.role!.roleArn],
        },
      ]),
    });

    // OE monitoring (cdk-monitoring-constructs). Covers the AOSS search
    // proxy Lambda; AgentCore Runtime internal health is not monitored (no native facade support).
    const monitoring = new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("serve"),
      alarmAction: props.alarmAction,
    });
    monitoring.monitorLambda(aossProxyFn);
    // SHACL runtime-validation error alarm (COA/Serve EMF metrics). Fires when
    // validator_error + validator_timeout + validator_saturated sum >= 5 over a
    // single 5-minute window. Routed to props.alarmAction via the facade.
    monitoring.monitorShaclValidationErrors();

    // Committed-run visibility. Either metric means answers left documents out;
    // each is a discrete EMF event, so missing data is the normal state.
    for (const [metricName, description] of [
      [
        "SourceInventoryUnavailable",
        "Document readers returned nothing because the namespace's document sources could not be read. The source_inventory_unavailable log line names the reason.",
      ],
      [
        "StatementSourceFilterFailed",
        "A GraphRAG statement query could not be narrowed to the committed runs, so answers can hold fewer documents. See the statement_source_filter_failed log line.",
      ],
    ]) {
      const alarm = new cloudwatch.Alarm(this, `${metricName}Alarm`, {
        alarmName: this.prefixed(
          `serve-${metricName.replace(/([a-z])([A-Z])/g, "$1-$2").toLowerCase()}`,
        ),
        alarmDescription: description,
        metric: new cloudwatch.Metric({
          namespace: "COA/Serve",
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
      if (props.alarmAction) {
        props.alarmAction.addAlarmActions({
          alarm,
          action: props.alarmAction,
        });
      }
    }

    // ── Session Metadata Table (DynamoDB) ────────────────────────────────
    // Lightweight index for session discovery (most-recent lookup).
    // Message content stays in AgentCore Memory; this stores only metadata.
    const sessionMetadata = new DynamoDBTable(this, "SessionMetadata", {
      tableName: "session-metadata",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sessionId", type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: "ttl",
    });
    sessionMetadata.addGlobalSecondaryIndex({
      indexName: "userId-lastActiveAt-index",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "lastActiveAt", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    // GSI for namespace-scoped session queries (most recent per user+namespace)
    sessionMetadata.addGlobalSecondaryIndex({
      indexName: "userId-nsLastActiveAt-index",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: {
        name: "nsLastActiveAt",
        type: dynamodb.AttributeType.STRING,
      },
      projectionType: dynamodb.ProjectionType.ALL,
    });

    const sessionMetadataTableArn = sessionMetadata.table.tableArn;

    const explicitImageUri = this.node.tryGetContext(
      "context_manager_image_uri",
    ) as string | undefined;

    const preferIpv4BuildArgs = resolvePreferIpv4BuildArgs(
      this,
      explicitImageUri ? "context_manager_image_uri" : undefined,
    );
    let imageUri: string;
    let dockerAsset: DockerImageAsset | undefined;
    if (explicitImageUri) {
      imageUri = explicitImageUri;
    } else {
      dockerAsset = new DockerImageAsset(this, "ContextManagerImage", {
        directory: Paths.root,
        file: "packages/context-manager/Dockerfile",
        platform: Platform.LINUX_ARM64,
        buildArgs: preferIpv4BuildArgs,
      });
      imageUri = dockerAsset.imageUri;
    }

    {
      // ── AgentCore Memory — conversation session state ───────────────
      const memory = new bedrockagentcore.Memory(this, "SessionMemory", {
        memoryName: runtimeName + "_memory",
        description: "Conversation history for Playground multi-turn sessions",
        expirationDuration: cdk.Duration.days(30),
      });

      // serve reads NEPTUNE_TIMEOUT with a bare float() on every Neptune query,
      // so a bad value must fail synth, not the first request. The ontology
      // lookup must time out before the tool step does, or it never degrades
      // to empty. Defaults match the code defaults.
      const secondsContext = (key: string, fallback: number): number => {
        const raw: unknown = this.node.tryGetContext(key) ?? fallback;
        const value = Number(raw);
        if (!Number.isFinite(value) || value <= 0) {
          throw new Error(
            `${key} must be a positive number of seconds, got "${String(raw)}"`,
          );
        }
        return value;
      };
      const ontologyTimeoutS = secondsContext(
        "deep_reasoning_ontology_timeout_s",
        6,
      );
      const neptuneTimeoutS = secondsContext("neptune_timeout_s", 8);
      const perToolTimeoutS = secondsContext(
        "deep_reasoning_per_tool_timeout_s",
        45,
      );
      if (ontologyTimeoutS >= perToolTimeoutS) {
        throw new Error(
          `deep_reasoning_ontology_timeout_s (${ontologyTimeoutS}) must be below ` +
            `deep_reasoning_per_tool_timeout_s (${perToolTimeoutS})`,
        );
      }

      const queryModel =
        props.bedrockLlmModelId ?? DEFAULT_BEDROCK_LLM_MODEL_ID;
      const routerModel =
        props.routerModelId ?? DEFAULT_BEDROCK_ROUTER_MODEL_ID;
      const overrideModels = props.allowedOverrideModels?.length
        ? props.allowedOverrideModels
        : this.envName === "dev"
          ? undefined
          : [queryModel];

      const { timeoutSeconds: metricTimeoutSeconds } = resolveQueryIntegration(
        this.node,
      );
      // Serve's optional tuning settings: request and route budgets, timeouts, retrieval strategies, the SHACL and
      // stop-signal switches and the governed Tier 1 settings. The runtime gets them as one SERVE_SETTINGS JSON object
      // of strings, which coa_serve/settings_env.py expands into the environment before any serve module reads it (an
      // explicit variable wins): AgentCore allows at most 50 environment variables. Identity, endpoints, tables,
      // models and the feature and security switches stay plain variables. The "50 environment variables" tests in
      // serve-stack.test.ts guard the count at synth with every optional setting on.
      const serveSettings: Record<string, string> = {
        // Serve reads the REST integration timeout only where it is extended past the default.
        ...(metricTimeoutSeconds > DEFAULT_QUERY_INTEGRATION_TIMEOUT_S && {
          QUERY_INTEGRATION_TIMEOUT_S: String(metricTimeoutSeconds),
        }),
        // Redshift Data API `Database` used for awsdatacatalog queries.
        // Redshift Serverless namespaces default their DB to "dev"; override
        // via the redshift_serve_database context if a namespace differs.
        REDSHIFT_SERVE_DATABASE:
          (this.node.tryGetContext("redshift_serve_database") as string) ??
          "dev",
        // Default engine for a request that does not set `options.mode`. Standard
        // (not deep reasoning), because deep reasoning runs ~90s at p50 and the
        // REST/MCP callers time out at 15-30s. This does NOT gate construction —
        // the deep-reasoning retriever is always built, so an explicit
        // `options.mode: "deep-reasoning"` still engages the loop.
        //
        // Within standard, the engine is "lexical-baseline" running topic_beam
        // (LEXICAL_RETRIEVER_STRATEGY below). Override with TIER3_STRATEGY context to get
        // back to "hand-rolled" (or "deep-reasoning") deployment-wide.
        TIER3_STRATEGY:
          (this.node.tryGetContext("tier3_strategy") as string) ??
          "lexical-baseline",
        // The graphrag strategy standard mode runs under lexical-baseline. Only
        // consulted when TIER3_STRATEGY == "lexical-baseline"; a per-request
        // options.retrieverStrategy still overrides it.
        LEXICAL_RETRIEVER_STRATEGY:
          (this.node.tryGetContext("lexical_retriever_strategy") as string) ??
          "topic_beam",
        // Query routing's rollback switch: `-c router_enabled=false` makes serve
        // answer every request through the tier cascade, as before routing.
        // Absent unless passed, so routing stays on by default.
        ...(this.node.tryGetContext("router_enabled") !== undefined && {
          ROUTER_ENABLED: String(this.node.tryGetContext("router_enabled")),
        }),
        // Tier-2 flat NL→SQL: append the tables one induced FK hop out from the
        // retrieved ones. On in the code default, so this key exists to turn it
        // OFF (`-c serve_nl2sql_graph_expand=false`) or to pin it explicitly —
        // an operator should not need an image rebuild to disable a retrieval
        // lever that misbehaves on their schema. Left absent, the runtime's own
        // default applies and the variable is not set at all, so the code stays
        // the single source of truth for what "default" means.
        ...(this.node.tryGetContext("serve_nl2sql_graph_expand") !==
          undefined && {
          SERVE_NL2SQL_GRAPH_EXPAND: String(
            this.node.tryGetContext("serve_nl2sql_graph_expand"),
          ),
        }),
        // Deployment-wide switch for the recommended Deep Reasoning options that a
        // request leaves unset. "off" puts every option back to off, for callers
        // that cannot send per-request options (the REST Query contract carries
        // none). Absent: the variable is not set and the recommended set applies.
        ...(this.node.tryGetContext("serve_deep_reasoning_default_options") !==
          undefined && {
          DEEP_REASONING_DEFAULT_OPTIONS: String(
            this.node.tryGetContext("serve_deep_reasoning_default_options"),
          ),
        }),
        // Companion budget: how many walked tables may be appended (default 8 in
        // code — the value the walk was benchmarked at). Raise when the missing
        // join table is plausibly further down the FK ordering.
        ...(this.node.tryGetContext("serve_nl2sql_graph_expand_max_tables") !==
          undefined && {
          SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES: String(
            this.node.tryGetContext("serve_nl2sql_graph_expand_max_tables"),
          ),
        }),
        // Deep-reasoning Tier-3 budgets. The 30s code default squeezes later tools
        // below their runtime (graphrag strategy calls take 10-40s); much above this
        // the AgentCore endpoint returns an empty envelope. MUST stay under
        // RESOLVE_TIMEOUT_S below (default 200 s, at most 300 s: utils/metric-timeouts.ts).
        // Note the synthesis floor (retriever.py _MIN_SYNTHESIS_TIMEOUT_S) is 60s, so
        // worst case is budget + 60, not budget + reserve.
        DEEP_REASONING_TIME_BUDGET_S:
          (this.node.tryGetContext("deep_reasoning_time_budget_s") as string) ??
          "110",
        DEEP_REASONING_PER_TOOL_TIMEOUT_S:
          (this.node.tryGetContext(
            "deep_reasoning_per_tool_timeout_s",
          ) as string) ?? "45",
        DEEP_REASONING_SYNTHESIS_RESERVE_S:
          (this.node.tryGetContext(
            "deep_reasoning_synthesis_reserve_s",
          ) as string) ?? "25",
        DEEP_REASONING_ONTOLOGY_TIMEOUT_S: String(ontologyTimeoutS),
        NEPTUNE_TIMEOUT: String(neptuneTimeoutS),
        // Deep-reasoning stop signals. serve parses all four once, in config.py
        // load_config() at startup: a malformed or out-of-range value logs a
        // warning and falls back to the code default (it is not clamped). Each is
        // emitted only when its context key is set: the code defaults (0, 0, 2,
        // false) are what an unset key means, and the runtime allows 50 variables.
        // SUFFICIENCY_MIN_CONFIDENCE (float 0..1)
        // holds back a "sufficient" stop whose confidence is below it;
        // PROGRESS_SIMILARITY_THRESHOLD (float 0..1) stops once the working
        // answer stays at or above this cosine similarity for STABILITY_STEPS
        // (int 1..20) compared replies; STOP_TELEMETRY (bool) records per-reply
        // stop_signals traces even when both thresholds are 0. String() keeps a
        // JSON-number context value (e.g. from cdk.json) a string env var.
        ...stopSignalEnv(this.node, {
          DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE:
            "deep_reasoning_sufficiency_min_confidence",
          DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD:
            "deep_reasoning_progress_similarity_threshold",
          DEEP_REASONING_STABILITY_STEPS: "deep_reasoning_stability_steps",
          DEEP_REASONING_STOP_TELEMETRY: "deep_reasoning_stop_telemetry",
        }),
        // Hard per-request cap inside serve (main.py RESOLVE_TIMEOUT_S, clamped
        // 10..300). Must exceed DEEP_REASONING_TIME_BUDGET_S + SYNTHESIS_RESERVE_S
        // or serve aborts a session the deep-reasoning budget still considers live.
        RESOLVE_TIMEOUT_S: String(resolveTimeoutS),
        // Tier-1 curated metrics execute synchronously. Keep their SQL budget
        // explicit and operator-configurable instead of inheriting the
        // CompositeQueryExecutor's 10-second method default.
        TIER1_METRIC_TIMEOUT_S:
          (this.node.tryGetContext("tier1_metric_timeout_s") as string) ?? "35",
        // Whole-translation budget for the NL->SPARQL->SQL route (T-Box build, LLM
        // call, validation and every validate-and-retry attempt), clamped 10..600 in
        // nl_to_sparql. Unset => the shipped 60s, so no deployment moves. Raising it
        // matters on wide namespaces, where 60s was the binding constraint rather than a backstop.
        //
        // Outer budgets bound this one and it cannot raise them: RESOLVE_TIMEOUT_S
        // above, half of it if the request retries translation, 90s under
        // strategy="best", and ~29s over REST. See
        // nl_to_sparql._resolve_translation_timeout_s.
        //
        ...(this.node.tryGetContext("serve_vkg_translation_timeout_s") !==
          undefined && {
          SERVE_VKG_TRANSLATION_TIMEOUT_S: String(
            this.node.tryGetContext("serve_vkg_translation_timeout_s"),
          ),
        }),
        // The most one governed call may take, within the function's direct budget (METRIC_MCP_BUDGET_S). Serve's
        // code default is the stack's (130 s), so a slot of the runtime's 50 variables is spent only to change it.
        ...(tier1RouteS !== SERVE_ROUTE_DEFAULT_S && {
          SERVE_TIER1_ROUTE_SECONDS: String(tier1RouteS),
        }),
        // The runtime refreshes Tier 1 metrics hourly unless told otherwise; coa-dev passes 60 so a
        // console-created metric answers within a minute.
        ...(tier1RefreshIntervalS && {
          SERVE_TIER1_REFRESH_INTERVAL_S: tier1RefreshIntervalS,
        }),
        // The one Tier 1 LLM switch (`serve_tier1_llm_matcher`, on by default): "spacy" makes no model
        // call; "cascade" runs spaCy first and the LLM matcher only when it declines.
        TIER1_MATCHER_MODE: tier1MatcherMode,
        ...(tier1MatcherMode === "cascade" && {
          TIER1_MATCHER_MODEL_ID: queryModel,
        }),
        // Runtime SHACL switches. Each is emitted only when its context key is
        // set, so a default deploy relies on the code defaults (validation,
        // graph check and Deep Reasoning check on; blocking off) and stays
        // inside the AgentCore runtime's 50-variable limit.
        //   -c shacl_validation_enabled=false        kill switch (skip reason `disabled`)
        //   -c shacl_blocking=true                   withhold rows that fail a rule
        //   -c shacl_graph_validation_enabled=false  no namespace-graph check on Tier-3 answers
        //   -c shacl_dr_validation_enabled=false     no row check on Deep Reasoning tool results
        ...shaclSwitchEnv(this.node),
        // Document-search relevance threshold. Always emitted so the
        // effective value is visible in the template.
        DOC_SIGNAL_MIN_SCORE: String(
          docSignalMinScore(props.docSignalMinScore),
        ),
        // Document standout margin. Always emitted so the effective value is
        // visible in the template.
        DOC_SIGNAL_STANDOUT_MARGIN: String(
          docSignalStandoutMargin(props.docSignalStandoutMargin),
        ),
        // Governed Tier 1 settings, each set only when its context key is: the refusal policy (fallthrough,
        // answer), the members bound a read is refused above, and the confidence an LLM-matcher shaping needs to
        // answer (0..1).
        ...governedEnv,
        // The Bedrock guardrail on the Tier 1 LLM matcher's call, off unless `-c tier1_matcher_guardrail=on`: the
        // primary guardrail anonymizes names, and a name is what the matcher must read.
        ...optionalContextEnv(this.node, {
          tier1_matcher_guardrail: "TIER1_MATCHER_GUARDRAIL",
        }),
      };
      const runtime = new bedrockagentcore.Runtime(this, "AgentCoreRuntime", {
        runtimeName,
        agentRuntimeArtifact:
          bedrockagentcore.AgentRuntimeArtifact.fromImageUri(imageUri),
        authorizerConfiguration:
          bedrockagentcore.RuntimeAuthorizerConfiguration.usingJWT(
            `${issuerUrl}/.well-known/openid-configuration`,
            // allowedClients is intentionally omitted. AgentCore verifies ALL
            // configured fields (AND semantics), and `client_id` is an
            // access-token-only claim — setting it would reject ID tokens.
            // We validate the standard OIDC `aud` claim instead, which is
            // IdP-agnostic and present on ID tokens from any compliant IdP.
            // The web-app sends the ID token (carries email + groups) on the REST (via data-layer) path.
            undefined,
            // allowedAudience: accept ID tokens from web app AND MCP proxy
            [clientId, mcpClientId], // allowedAudience — ID token `aud` == app client id
          ),
        // Defense-in-depth: even though NetworkStack pins the VPC's
        // AZs to AgentCore-supported ones, filter again here so an
        // imported VPC (or a future regression) can't sneak an
        // unsupported subnet through. ``agentCoreSupportedSubnets``
        // throws at synth time if the result would be empty.
        networkConfiguration:
          bedrockagentcore.RuntimeNetworkConfiguration.usingVpc(this, {
            vpc: props.vpc,
            vpcSubnets: {
              subnets: agentCoreSupportedSubnets(
                props.vpc,
                props.agentCoreAzNames,
              ),
            },
            securityGroups: [agentCoreSg],
          }),
        requestHeaderConfiguration: {
          allowlistedHeaders: ["Authorization"],
        },
        environmentVariables: {
          ...brandEnv(this.node),
          ENVIRONMENT: (this.node.tryGetContext("env") as string) ?? "dev",
          SSM_PREFIX: ssmPrefix,
          AWS_REGION: region,
          NEPTUNE_ENDPOINT: props.neptuneEndpoint,
          VKG_ENDPOINT: props.vkgEndpoint,
          OPENSEARCH_ENDPOINT: opensearchEndpoint,
          // TODO(aoss-proxy): Remove when AgentCore supports AOSS directly
          OPENSEARCH_PROXY_LAMBDA_ARN: aossProxyFn.functionArn,
          ATHENA_OUTPUT_S3: `s3://${props.athenaResultsBucketName ?? this.prefixed("athena-results")}/`,
          // Platform bucket that holds UPLOADED documents (<namespaceId>/raw/<uploadId>/...).
          // Upload sources carry no bucket of their own, so Deep Reasoning's document
          // reads resolve them here. Same name the sources stack gives the bucket; the
          // prefix-scoped S3 read grant below already covers it.
          SOURCES_DATA_BUCKET: `${this.prefixed("sources-data")}-${account}`,
          ATHENA_WORKGROUP_PREFIX: `${this.prefixed("")}`,
          OSS_ONTOLOGY_INDEX: opensearchCollectionName,
          // Benchmark-only: `-c serve_guardrails_disabled=true` makes serve ignore
          // BOTH Bedrock guardrail ids from SSM. Needed because the primary
          // guardrail anonymizes PII on input, and a text-to-SQL question's
          // literals are the query — a question naming a person or place reaches
          // the model as "{NAME}" and the generated WHERE clause matches nothing. Absent unless passed, so a
          // normal deployment sets no variable and is guarded; when it IS passed,
          // serve logs `guardrails_disabled_by_configuration` at ERROR on every
          // cold start. Refused outright in prod, like
          // SCL_CEDAR_FAIL_OPEN_NO_ROLES below: the primary guardrail is the
          // prompt-attack boundary, so this is a lab switch and synth is the last
          // place it can be stopped by review rather than by an alarm.
          ...(this.node.tryGetContext("serve_guardrails_disabled") !==
            undefined && {
            SERVE_GUARDRAILS_DISABLED: (() => {
              const raw = String(
                this.node.tryGetContext("serve_guardrails_disabled"),
              );
              // Same truthy set serve's config._guardrails_disabled() accepts, so
              // the guard cannot be sidestepped with a spelling it honours.
              const optIn = ["1", "true", "on", "yes"].includes(
                raw.trim().toLowerCase(),
              );
              if (optIn && this.envName === "prod") {
                throw new Error(
                  "SERVE_GUARDRAILS_DISABLED cannot be enabled in prod",
                );
              }
              return raw;
            })(),
          }),
          ALLOW_NO_GUARDRAIL: this.envName !== "prod" ? "true" : "false",
          // Graph Tier 1 ships dark: set only when `-c serve_graph_tier1=<v>` is
          // given (the runtime treats absent as off).
          ...(this.node.tryGetContext("serve_graph_tier1") !== undefined && {
            SERVE_GRAPH_TIER1: String(
              this.node.tryGetContext("serve_graph_tier1"),
            ),
          }),
          // The metric API function structured requests and governed Tier 1 invoke with the caller's own identity
          // (the setting the MCP server reads too). Without it structuredRequest is not read and governed Tier 1
          // stays off. The role holds lambda:InvokeFunction on this one function, below.
          METRIC_SERVICE_LAMBDA_ARN: metricApiLambdaArn,
          // Same base as the writers (metric-service NDB_GRAPH_URI_BASE,
          // ontology-engine neptune_db_graph). Serve reads these graphs, so a
          // reader-only override matches nothing — hence the guard above.
          GRAPH_URI_TEMPLATE: `${DEFAULT_GRAPH_URI_BASE}/{namespace}`,
          DATA_SOURCES_TABLE: dataSourcesTableName,
          NAMESPACES_TABLE: namespacesTableName,
          // Serve-path Cedar: DDB role-policy loading (control-plane parity).
          ROLES_TABLE_NAME: props.rolesTable.tableName,
          // Role resolution: maps principal (user/group) to globalRoles/resourceRoles.
          RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
          // IdP group claim name, resolved via SSM above.
          GROUP_CLAIM_NAME: groupClaimName,
          MEMORY_ID: memory.memoryId,
          SESSION_METADATA_TABLE: sessionMetadata.table.tableName,
          // Ontology-artifacts bucket for runtime SHACL validation. When
          // set, the serve runtime loads published constraints_shacl.ttl / r2rml.ttl
          // per namespace and validates result rows (always-on, non-blocking).
          // Not ONTOLOGY_BUCKET: on serve that name also turns on the Tier-2
          // few-shot example loader.
          SHACL_ARTIFACTS_BUCKET: props.ontologyBucketName,
          SCL_CEDAR_FAIL_OPEN_NO_ROLES: (() => {
            const optIn =
              this.node.tryGetContext("cedar_fail_open_no_roles") === "true";
            if (optIn && this.envName === "prod") {
              throw new Error(
                "SCL_CEDAR_FAIL_OPEN_NO_ROLES cannot be enabled in prod",
              );
            }
            return optIn ? "true" : "false";
          })(),
          // Always emitted so the effective query model is visible in the template.
          BEDROCK_MODEL_ID: queryModel,
          // The router's intent-classifier model, run before any tier. Always emitted
          // so the effective router model is visible in the template.
          ROUTER_MODEL_ID: routerModel,
          // Query embedding + graphrag lexical retriever MUST use the same model
          // doc-kg-build ingested with. Config-resolved so a non-US deploy
          // can set a region-appropriate model; shared ts-shared constant is the
          // fallback, keeping producers and consumers on one value.
          BEDROCK_EMBED_MODEL_ID:
            props.bedrockEmbedModelId ?? DEFAULT_BEDROCK_MODEL_ID,
          ...(overrideModels && {
            ALLOWED_OVERRIDE_MODELS: overrideModels.join(","),
          }),
          // Serve's optional tuning settings, packed into one JSON object (serveSettings above).
          SERVE_SETTINGS: packServeSettings(serveSettings),
        },
        description: "Context Manager orchestration service",
      });

      // Serve's only Bedrock role. The runtime role assumes it for every model, embedding and
      // memory call; the runtime role itself keeps no Bedrock grant (the workload tokens stay on it, DenyBedrock).
      const bedrockRole = new iam.Role(this, "BedrockRole", {
        roleName: this.prefixed("serve-bedrock"),
        description:
          "Serve's query model, embeddings and SessionMemory; assumed by the serve runtime role only",
        assumedBy: new iam.ArnPrincipal(runtime.role.roleArn).withConditions({
          StringEquals: { "aws:PrincipalAccount": account },
        }),
        maxSessionDuration: cdk.Duration.hours(1),
      });
      bedrockRole.addToPolicy(
        new iam.PolicyStatement({
          actions: [...SERVE_MODEL_ACTIONS],
          // A per-request override (options.modelId) is invoked on this role too, and so is the
          // router's model. Without an override list (dev) any well-formed model id is accepted.
          resources: overrideModels
            ? modelArns(this, [
                ...new Set([queryModel, routerModel, ...overrideModels]),
              ])
            : [
                `arn:aws:bedrock:*:${account}:inference-profile/*`,
                `arn:aws:bedrock:*::foundation-model/*`,
              ],
        }),
      );
      bedrockRole.addToPolicy(
        new iam.PolicyStatement({
          actions: ["bedrock:InvokeModel"],
          // The configured embedding model (BEDROCK_EMBED_MODEL_ID) besides the default ones.
          resources: [
            ...new Set([
              ...embeddingArns(this),
              ...modelArns(this, [
                props.bedrockEmbedModelId ?? DEFAULT_BEDROCK_MODEL_ID,
              ]),
            ]),
          ],
        }),
      );
      bedrockRole.addToPolicy(
        new iam.PolicyStatement({
          actions: [...SERVE_MEMORY_ACTIONS],
          resources: [memory.memoryArn],
        }),
      );
      // The retrieval chunk screener's ApplyGuardrail, and Converse calls that carry a guardrailConfig, are both
      // authorized against the guardrail. Without this every screen is denied and the screener lets the chunk through.
      bedrockRole.addToPolicy(
        new iam.PolicyStatement({
          actions: ["bedrock:ApplyGuardrail"],
          // With a guardrail profile (the Standard tier), the profile in every destination Region too.
          resources: [
            `arn:aws:bedrock:${region}:${account}:guardrail/*`,
            ...guardrailProfileResources(this),
          ],
        }),
      );
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["sts:AssumeRole"],
          resources: [bedrockRole.roleArn],
        }),
      );
      // The L2 takes its environment only at construction, before this role exists.
      (runtime.node.defaultChild as cdk.CfnResource).addPropertyOverride(
        "EnvironmentVariables.COA_BEDROCK_ROLE_ARN",
        bedrockRole.roleArn,
      );
      this.bedrockRole = bedrockRole;

      // ── AgentCore public endpoint for SSE streaming ──────────────────
      // Write the runtime ARN to the config. The frontend constructs the
      // full InvokeAgentRuntime URL at runtime using the ARN + region.
      this.queryEndpoint = runtime.agentRuntimeArn;
      this.runtimeRole = runtime.role;
      if (props.agentCoreVpcEndpointId) {
        addVpceOnlyRuntimePolicies(
          this,
          "AgentCoreRuntime",
          runtime.agentRuntimeArn,
          props.agentCoreVpcEndpointId,
        );
      }
      this.memoryArn = memory.memoryArn;

      // ── Add service-specific IAM policies to the L2's auto-created role ──

      // Governed Tier 1 and structured requests invoke the metric API function, and only it. The caller's identity
      // travels in the event serve builds from the validated token (never the request body), and the function
      // applies the caller's own metric grant; this statement is the trust boundary for who may send such an event,
      // so it names the function and nothing wider (no wildcard, no qualifier or alias beyond the ARN).
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "InvokeMetricApiDirect",
          actions: ["lambda:InvokeFunction"],
          resources: [metricApiLambdaArn],
        }),
      );

      // ECR image pull
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["ecr:GetAuthorizationToken"],
          resources: ["*"],
        }),
      );
      if (explicitImageUri) {
        const ecr = parseEcrImageUri(explicitImageUri);
        runtime.addToRolePolicy(
          new iam.PolicyStatement({
            actions: [
              "ecr:GetDownloadUrlForLayer",
              "ecr:BatchGetImage",
              "ecr:BatchCheckLayerAvailability",
            ],
            resources: [ecr.repositoryArn],
          }),
        );
      } else if (dockerAsset) {
        dockerAsset.repository.grantPull(runtime.role!);
      }

      // SSM read access
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["ssm:GetParameter"],
          resources: [
            `arn:aws:ssm:${region}:${account}:parameter${ssmPrefix}/*`,
          ],
        }),
      );

      // Neptune — graph store (read-only). Two read surfaces, two statements:
      //   1. the SHARED ontology endpoint (T-Box) — always the platform cluster;
      //   2. a graph source's DATA endpoint (A-Box) — this deployment's own clusters (the platform one and the
      //      demo graph's), and each cluster graph_source_neptune_clusters names, all in this account and region
      //      (registration accepts only a cluster of the deployment's region). Cross-account Neptune is out of
      //      scope. The SPARQL firewall keeps every such query read-only.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "ServeNeptuneOntologyRead",
          actions: ["neptune-db:ReadDataViaQuery"],
          resources: [props.neptuneClusterArn],
        }),
      );
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "ServeNeptuneSourceDataRead",
          actions: ["neptune-db:ReadDataViaQuery"],
          resources: [
            props.neptuneClusterArn,
            ...graphSourceNeptuneClusterArns(this, region, account),
          ],
          conditions: {
            StringEquals: { "neptune-db:QueryLanguage": "Sparql" },
          },
        }),
      );

      // DataZone scan columns (read-only): assume the project-access role only.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "ServeDataZoneProjectAccessAssume",
          actions: ["sts:AssumeRole"],
          resources: [projectAccessRoleArn],
        }),
      );

      // DynamoDB — data sources registry (read-only)
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "dynamodb:GetItem",
            "dynamodb:Query",
            "dynamodb:BatchGetItem",
          ],
          resources: [
            dataSourcesTableArn,
            dataSourcesTableArn + "/index/*",
            namespacesTableArn,
            // Roles table (Cedar role policies) — read-only.
            props.rolesTable.tableArn,
            // RRM table (role resolution via PrincipalIndex GSI) — read-only.
            props.resourceRoleMappingsTable.tableArn,
            props.resourceRoleMappingsTable.tableArn + "/index/*",
          ],
        }),
      );

      // DynamoDB — session metadata (read-write for session lifecycle)
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "dynamodb:PutItem",
            "dynamodb:GetItem",
            "dynamodb:Query",
            "dynamodb:DeleteItem",
            "dynamodb:UpdateItem",
          ],
          resources: [
            sessionMetadataTableArn,
            sessionMetadataTableArn + "/index/*",
          ],
        }),
      );

      // S3 — ontology bucket + Athena results + data buckets
      const athenaResultsBucket =
        props.athenaResultsBucketName ?? this.prefixed("athena-results");
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "s3:GetObject",
            "s3:ListBucket",
            "s3:PutObject",
            "s3:GetBucketLocation",
            // Required for Athena to write query results reliably
            "s3:AbortMultipartUpload",
            "s3:ListMultipartUploadParts",
            "s3:DeleteObject",
          ],
          resources: [
            props.ontologyBucketArn,
            props.ontologyBucketArn + "/*",
            `arn:aws:s3:::${athenaResultsBucket}`,
            `arn:aws:s3:::${athenaResultsBucket}/*`,
            `arn:aws:s3:::${this.prefixed("demo-data")}`,
            `arn:aws:s3:::${this.prefixed("demo-data")}/*`,
          ],
        }),
      );

      // S3 — data source buckets that Athena reads from (Glue tables backed by S3).
      // Lake Formation GetDataAccess handles LF-governed tables, but non-LF tables
      // require direct IAM S3 access. Scoped to prefix-matching buckets.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
          resources: [`arn:aws:s3:::${prefix}-*`, `arn:aws:s3:::${prefix}-*/*`],
        }),
      );

      // Athena — query execution + federated catalog resolution. Stopping a query
      // its wait gave up on is granted below, in this deployment's workgroups only.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "athena:StartQueryExecution",
            "athena:GetQueryExecution",
            "athena:GetQueryResults",
            "athena:GetWorkGroup",
            "athena:GetDataCatalog",
          ],
          resources: [
            `arn:aws:athena:${region}:${account}:workgroup/*`,
            `arn:aws:athena:${region}:${account}:datacatalog/*`,
          ],
        }),
      );
      // Athena stop: ends a query whose caller gave up waiting, so it does not keep
      // holding the account-wide active-query quota. Stopping is disruptive, so
      // only in this deployment's workgroups: each namespace's own, which the
      // namespace API names `{prefix}-{env}-{namespaceId}`, and the
      // ATHENA_WORKGROUP_PREFIX fallback above, which uses the same prefix.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "ServeAthenaStopOwnQueries",
          actions: ["athena:StopQueryExecution"],
          resources: [
            `arn:aws:athena:${region}:${account}:workgroup/${this.prefixed("*")}`,
          ],
        }),
      );

      // Redshift Data API — execute Glue/Iceberg queries via Redshift
      // Serverless (`awsdatacatalog` auto-mount) as an alternative to Athena for
      // Glue sources that opt in (GlueConfiguration.executionEngine=REDSHIFT).
      // The workgroup itself is provisioned/owned by the customer and named at
      // onboarding; this grants the serve runtime the Data API + Serverless
      // credential-vend actions to run statements against those workgroups. The
      // Glue/Lake Formation/S3 grants below are shared with the Athena path and
      // already cover the auto-mount's catalog + underlying-data reads.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "redshift-data:ExecuteStatement",
            "redshift-data:DescribeStatement",
            "redshift-data:GetStatementResult",
            "redshift-data:ListStatements",
          ],
          // redshift-data actions do not support resource-level scoping to a
          // specific workgroup/statement (statement ids are created at call time,
          // and the Data API treats the role that ran one as its owner); AWS
          // models these as account-wide.
          resources: ["*"],
        }),
      );
      // Redshift Data API cancel: ends a statement whose caller gave up waiting. A
      // statement has no ARN, so the cancel is scoped by its owner instead: only
      // statements this role session ran, which is the serve process that cancels
      // them (AWS's documented statement-owner condition).
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "ServeRedshiftCancelOwnStatements",
          actions: ["redshift-data:CancelStatement"],
          resources: ["*"],
          conditions: {
            StringEquals: {
              "redshift-data:statement-owner-iam-userid": "${aws:userid}",
            },
          },
        }),
      );
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["redshift-serverless:GetCredentials"],
          resources: [
            `arn:aws:redshift-serverless:${region}:${account}:workgroup/*`,
          ],
        }),
      );

      // Federated (nested) Glue catalogs are named `{sanitizedPrefix}ds_*` by the
      // federation provisioner; their database/table ARNs carry the catalog segment.
      const fedCatalogPrefix =
        this.prefixed("")
          .toLowerCase()
          .replace(/[^a-z0-9]/g, "") + "ds_";

      // Glue — read table/database/catalog metadata for Athena queries.
      // Nested Glue federated catalogs require actions on arn:...:catalog/*
      // in addition to standard database/table resources.
      // GetUnfiltered* required when Lake Formation enforces fine-grained access.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "glue:GetCatalog",
            "glue:GetDatabase",
            "glue:GetTable",
            "glue:GetTables",
            "glue:GetPartitions",
            "glue:GetConnection",
            "glue:GetUnfilteredTableMetadata",
            "glue:GetUnfilteredPartitionMetadata",
          ],
          resources: [
            `arn:aws:glue:${region}:${account}:catalog`,
            `arn:aws:glue:${region}:${account}:catalog/*`,
            `arn:aws:glue:${region}:${account}:database/*`,
            `arn:aws:glue:${region}:${account}:table/*/*`,
            `arn:aws:glue:${region}:${account}:connection/${fedCatalogPrefix}*`,
            `arn:aws:glue:${region}:${account}:catalog/${fedCatalogPrefix}*`,
            `arn:aws:glue:${region}:${account}:database/${fedCatalogPrefix}*/*`,
            `arn:aws:glue:${region}:${account}:table/${fedCatalogPrefix}*/*/*`,
          ],
        }),
      );

      // Lake Formation — credential vending for LF-governed (federated) tables.
      // Data permissions (SELECT/DESCRIBE) are granted to this role at federation
      // provision time; this allows the query engine to obtain access.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["lakeformation:GetDataAccess"],
          resources: ["*"],
        }),
      );

      // S3 — Athena federated connector spill bucket. The managed connector
      // writes spill data here; the query engine reads it to assemble results.
      const athenaSpillBucket = this.prefixed(`athena-spill-${this.account}`);
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "s3:GetObject",
            "s3:PutObject",
            "s3:ListBucket",
            "s3:GetBucketLocation",
            "s3:AbortMultipartUpload",
            "s3:ListMultipartUploadParts",
            "s3:DeleteObject",
          ],
          resources: [
            `arn:aws:s3:::${athenaSpillBucket}`,
            `arn:aws:s3:::${athenaSpillBucket}/*`,
          ],
        }),
      );

      // ── Custom Athena federation connectors (CUSTOM_CONNECTOR sources) ──
      //
      // Invoke a customer-authored connector Lambda, and read what it spills.
      // Both resources live in the CUSTOMER's account and are unknown at deploy
      // time, so neither can be resource-enumerated. Containment is by condition
      // key plus the customer's own resource policies, which must independently
      // name this role.
      //
      // `aws:CalledVia` is populated on forward access sessions, so these Allows
      // match only while Athena is executing a statement for this role, never a
      // direct call from serve code. The key is multi-valued and its order
      // cannot be constrained, hence ForAnyValue: AWS documents "somewhere in
      // the chain" as the intended semantics. Evaluation fails CLOSED — an
      // absent key does not match — so an error here denies rather than widens.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "AthenaFederationConnectorInvoke",
          actions: ["lambda:InvokeFunction"],
          // The account MUST stay a wildcard — the connector lives in the
          // customer's — so the ARN cannot scope this. A resource TAG does:
          // Lambda evaluates aws:ResourceTag natively for InvokeFunction, with no
          // per-resource opt-in, so an untagged function is simply unreachable.
          // Preferred over a name convention because a tag cannot be matched by
          // accident: a function that merely happens to be named a certain way
          // does not inherit the grant. Athena exposes no condition key naming the
          // catalog a forward-access-session invoke serves, so the tag is the
          // tightest mechanism available.
          //
          // Region-pinned by choice, not by necessity: Athena CAN invoke a
          // connector in another region when given its full ARN, but we do not
          // support that topology, and the control-plane rejects a connector ARN
          // outside this region at source-create.
          resources: [`arn:aws:lambda:${region}:*:function:*`],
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
      // The escalation this Allow would otherwise open, closed explicitly.
      //
      // `aws:CalledVia` is satisfied by an Athena UDF
      // (`USING EXTERNAL FUNCTION ... LAMBDA '<arn>'`), which needs nothing but
      // StartQueryExecution — already held above — plus lambda:InvokeFunction. A
      // same-account invoke also needs no resource policy, so without this Deny
      // the Allow reaches every in-region Lambda in THIS account, including the
      // federation provisioner that holds Lake Formation admin.
      //
      // A same-account Deny rather than an `aws:ResourceAccount` exclusion on the
      // Allow, because excluding the account would also rule out a connector
      // deployed alongside this stack — which is how the reference connector and
      // its integration test are deployed. Spill works for such a connector too:
      // the spill read below spans every account including this one, bounded by
      // the key prefix rather than by an account exclusion.
      //
      // Conditioned on `aws:CalledVia` so it cannot touch the direct invokes this
      // role makes legitimately (the AOSS proxy Lambda, granted an unconditioned
      // grantInvoke); Athena has no reason to invoke one of our own functions.
      //
      // NOT scoped to our name prefix: account-wide and region-wide, exempting tagged connector functions.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "DenyAthenaInvokeOfUntaggedFunctions",
          effect: iam.Effect.DENY,
          actions: ["lambda:InvokeFunction"],
          resources: [`arn:aws:lambda:*:${account}:function:*`],
          conditions: {
            "ForAnyValue:StringEquals": {
              "aws:CalledVia": "athena.amazonaws.com",
            },
            // StringNotEquals matches an ABSENT key, so an untagged function stays
            // denied — fail-closed, the direction a Deny needs. Same constants as
            // the Allow above, so the two agree by construction.
            //
            // This does not make the Deny a no-op against the Allow. The Allow is
            // what the escalation borrows: an Athena UDF
            // (`USING EXTERNAL FUNCTION ... LAMBDA '<arn>'`) needs only
            // StartQueryExecution — held for every user question — plus
            // lambda:InvokeFunction, and serve's SQL is LLM-generated, so the
            // vector is plausibly reachable by prompt injection. What this Deny
            // still catches is that UDF pointed at any same-account function
            // lacking the tag, the AOSS proxy included.
            //
            // The residual is one of our own functions ACQUIRING the tag — CDK's
            // `Tags.of(scope)` propagates to every taggable child, so this is the
            // realistic path. It is closed at build time instead of with a second
            // runtime tag: infra/test/app-connector-tag.test.ts asserts that no
            // synthesised resource in this app carries it. A second exemption tag
            // would only move the same propagation risk onto the second tag.
            StringNotEquals: {
              [`aws:ResourceTag/${CONNECTOR_TAG_KEY}`]: CONNECTOR_TAG_VALUE,
            },
          },
        }),
      );
      // Spill reads. Above 6 MB a connector's response is written to its own spill bucket
      // and Athena, acting for this role, fetches it to assemble results; withholding this
      // fails ordinary queries (a connector with no limit pushdown can spill even on
      // `SELECT ... LIMIT 1000`).
      // The bucket belongs to the customer and cannot be pinned, so the key prefix bounds the
      // grant: every connector must spill under CONNECTOR_SPILL_KEY_GLOB
      // (`connectors/{connectorId}/spills/...`). `*` spans `/` in an S3 relative id, so the
      // glob is spill-shaped but not a containment boundary on its own. `aws:RequestedRegion`
      // is used because S3 ARNs carry no region. Only the serve role gets this; discovery
      // issues metadata queries that never spill.
      //
      // The bucket-level half of this grant lives in the two statements below.
      // Cross-account S3 authorizes on both sides, and a spill read fails without
      // them even when the customer's bucket policy grants all three actions:
      // simulating the role showed GetObject `allowed` while ListBucket and
      // GetBucketLocation were `implicitDeny`.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "AthenaFederationSpillRead",
          actions: ["s3:GetObject"],
          resources: [`arn:aws:s3:::*/${CONNECTOR_SPILL_KEY_GLOB}`],
          conditions: {
            "ForAnyValue:StringEquals": {
              "aws:CalledVia": "athena.amazonaws.com",
            },
            StringEquals: { "aws:RequestedRegion": region },
          },
        }),
      );
      // Bucket-level companions to the read above, as separate statements: they take the
      // bucket ARN rather than an object ARN, and `s3:prefix` applies to ListBucket only.
      // Folded into one statement it would also gate GetBucketLocation, where the key is
      // absent, and `StringLike` against an absent key is false.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "AthenaFederationSpillBucketLocation",
          actions: ["s3:GetBucketLocation"],
          resources: ["arn:aws:s3:::*"],
          conditions: {
            "ForAnyValue:StringEquals": {
              "aws:CalledVia": "athena.amazonaws.com",
            },
            StringEquals: { "aws:RequestedRegion": region },
          },
        }),
      );
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "AthenaFederationSpillList",
          actions: ["s3:ListBucket"],
          resources: ["arn:aws:s3:::*"],
          conditions: {
            "ForAnyValue:StringEquals": {
              "aws:CalledVia": "athena.amazonaws.com",
            },
            StringEquals: { "aws:RequestedRegion": region },
            StringLike: { "s3:prefix": CONNECTOR_SPILL_KEY_GLOB },
          },
        }),
      );
      // Decrypt for a spill bucket under SSE-KMS. Note this is NOT the
      // connector's own `kms_key_id` spill encryption: there the SDK's
      // KmsKeyFactory calls GenerateDataKey and ships the PLAINTEXT key to
      // Athena on the Split, so the reader never calls KMS at all. Bucket-level
      // SSE-KMS is the case that needs a grant, and there S3 — not Athena — is
      // the immediate KMS caller, so the condition is `kms:ViaService`.
      // `aws:CalledVia` is deliberately absent: conditions within a statement
      // are ANDed, and adding it would make the grant depend on whether S3
      // appends itself to the chain, which AWS does not document.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "AthenaFederationSpillDecryptViaS3",
          actions: ["kms:Decrypt"],
          resources: [`arn:aws:kms:${region}:*:key/*`],
          conditions: {
            // Both keys live in ONE StringEquals object: a second `StringEquals` property would
            // overwrite the first, dropping kms:ViaService and widening this grant to any KMS caller.
            // Scoped by a resource tag on the key: S3 Bucket Keys put the bucket ARN, not the
            // object ARN, in kms:EncryptionContext, so the spill key prefix is not expressible here.
            // The managed-JDBC path is unaffected: its spill bucket is S3_MANAGED and never calls KMS.
            StringEquals: {
              "kms:ViaService": `s3.${region}.amazonaws.com`,
              [`aws:ResourceTag/${CONNECTOR_SPILL_KMS_TAG_KEY}`]:
                CONNECTOR_SPILL_KMS_TAG_VALUE,
            },
          },
        }),
      );

      // Secrets Manager — the serve runtime holds NO identity GetSecretValue grant.
      //
      // At run time the runtime reads exactly one kind of secret: a JDBC source's
      // credential secret (coa_serve.clients.source_db, the credentialSecretArn from
      // the source's DynamoDB config). It reads no platform secret by identity — this
      // deployment creates no Secrets Manager secret of its own, and nothing in
      // coa_serve calls GetSecretValue outside source_db — so there is no platform
      // secret for an identity statement to name.
      //
      // A credential secret is reached ONLY through that secret's own resource policy,
      // written per secret by the federation handler with a StringLike condition
      // matching this namespace as a whole entry in the secret's `<prefix>:namespace`
      // tag. Same-account access is the UNION of the identity and resource policies, so
      // a broad identity grant on `${prefix}-*` would make that tag condition
      // unenforceable: `${prefix}-*` also matches the platform's own
      // `${prefix}-${env}-datasource-*` credential-secret naming, and a credential
      // secret whose tag is removed ENTIRELY would then be identity-readable for any
      // namespace (its tag-conditioned resource policy no longer applies either).
      // Granting no identity GetSecretValue closes that residual path: an untagged
      // `${prefix}-` secret is readable through neither policy, for every namespace.
      //
      // A future platform secret the runtime genuinely needs by identity must get its
      // OWN statement naming it by exact ARN, and that name must never fall under the
      // `${prefix}-${env}-datasource-*` credential-secret prefix.

      // Read an in-account credential secret's TAGS (metadata only) so the serve
      // runtime can re-check the `<prefix>:namespace` binding on the direct-JDBC
      // path BEFORE GetSecretValue (coa_common.secret_binding) — the one
      // per-request check on that path. Deliberately NOT GetSecretValue: with no
      // identity GetSecretValue grant (see above), a credential secret's VALUE
      // stays reachable only through that secret's own tag-conditioned resource
      // policy, so this grant cannot read any namespace's credentials. Mirrors the
      // discovery/federation roles' DescribeSecretForNamespaceBinding.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "DescribeSecretForNamespaceBinding",
          actions: ["secretsmanager:DescribeSecret"],
          resources: [`arn:aws:secretsmanager:*:${account}:secret:*`],
        }),
      );

      // Grant AgentCore → Lambda proxy invoke
      // TODO(aoss-proxy): Remove when AgentCore supports AOSS directly
      aossProxyFn.grantInvoke(runtime.grantPrincipal);

      // ── Direct AOSS access for the graphrag lexical-baseline retriever ──
      // The hand-rolled vector_search path reaches AOSS through the proxy Lambda
      // above, but the graphrag retrievers (the `traversal` and
      // `topic-beam-chunk_only` strategies selected via options.retrieverStrategy)
      // open their own SigV4 connection straight to the AOSS collection. That
      // requires BOTH an IAM grant (aoss:APIAccessAll) and an AOSS data-access
      // policy naming the runtime role as a principal — without the data-access
      // policy the collection returns AuthorizationException(403). The network
      // path already exists (AgentCore SG → AOSS VPC endpoint, see AossVpceIngress).
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["aoss:APIAccessAll"],
          resources: [opensearchCollectionArn],
        }),
      );

      new opensearchserverless.CfnAccessPolicy(this, "OSSServeDataAccess", {
        name: this.aossName("serve-read-only"),
        type: "data",
        // Keep in sync with the deployed policy — AOSS rejects a description-only
        // removal on update (see OSSProxyDataAccess note above).
        description: "Read-only data access for AgentCore runtime task",
        policy: JSON.stringify([
          {
            Rules: [
              {
                ResourceType: "index",
                Resource: [`index/${opensearchCollectionName}/*`],
                Permission: ["aoss:DescribeIndex", "aoss:ReadDocument"],
              },
              {
                ResourceType: "collection",
                Resource: [`collection/${opensearchCollectionName}`],
                Permission: ["aoss:DescribeCollectionItems"],
              },
            ],
            Principal: [runtime.role!.roleArn],
          },
        ]),
      });

      // ── SSM Parameter for auto-discovery ─────────────────────────────
      new ssm.StringParameter(this, "AgentRuntimeArnParam", {
        parameterName: `${ssmPrefix}/serve/runtime-arn`,
        stringValue: runtime.agentRuntimeArn,
        description: "AgentCore Runtime ARN for the Context Manager",
      });
      // The runtime's IAM role ARN — the consumer query principal that the
      // federation provisioner grants Lake Formation SELECT to.
      //
      // ENV-SCOPED, unlike this platform's other role parameters. `ssmPrefix` is
      // `/${prefix}` alone and environments share an account, so an env-less name lets a
      // sibling environment's deploy overwrite this value and the last one wins. This one
      // fails OPEN: it is read by a connector stack deployed from a separate CDK app,
      // where it becomes a lambda:InvokeFunction resource policy plus s3:GetObject on the
      // connector's spill prefix and kms:Decrypt on its spill key. The wrong value hands a
      // sibling environment's serve role a read on this environment's spilled query
      // results. Every reader is listed in connectors/cdk-toolkit/src/coa-contract.ts.
      if (props.publishQueryConsumerRole ?? true) {
        new ssm.StringParameter(this, "AgentRuntimeRoleArnParam", {
          parameterName: `${ssmPrefix}/${this.envName}/serve/runtime-role-arn`,
          stringValue: runtime.role!.roleArn,
          description:
            "AgentCore Runtime IAM role ARN (consumer query principal)",
        });
      }

      // ── Outputs ──────────────────────────────────────────────────────
      new cdk.CfnOutput(this, "AgentRuntimeArn", {
        value: runtime.agentRuntimeArn,
        description: "AgentCore Runtime ARN",
      });

      new cdk.CfnOutput(this, "AgentRuntimeId", {
        value: runtime.agentRuntimeId,
        description: "AgentCore Runtime ID",
      });
    }

    new cdk.CfnOutput(this, "AgentRuntimeName", {
      value: runtimeName,
      description: "AgentCore Runtime name for the Context Manager",
    });
  }
}

/** The environment variables whose context key is set, as strings: a JSON-number context value stays a string. */
function stopSignalEnv(
  node: Node,
  keys: Record<string, string>,
): Record<string, string> {
  const env: Record<string, string> = {};
  for (const [variable, key] of Object.entries(keys)) {
    const value: unknown = node.tryGetContext(key);
    if (value !== undefined) env[variable] = String(value);
  }
  return env;
}

/**
 * The `serve_tier1_refresh_interval_s` context value, checked at synth: whole seconds in
 * [60, 86400], the range the runtime accepts (it ignores anything else). Absent means the runtime default.
 */
function refreshInterval(value: unknown): string | undefined {
  if (value === undefined) return undefined;
  const seconds = String(value);
  if (
    !/^\d+$/.test(seconds) ||
    Number(seconds) < 60 ||
    Number(seconds) > 86400
  ) {
    throw new Error(
      `serve_tier1_refresh_interval_s must be whole seconds in [60, 86400]; got ${JSON.stringify(value)}`,
    );
  }
  return seconds;
}

/**
 * Serve's packed tuning settings as the one SERVE_SETTINGS value: a JSON object of strings. Every value must be a
 * literal at synth (a token would leave the object unparseable until deploy), so a token fails the synth here.
 */
export function packServeSettings(settings: Record<string, string>): string {
  const unresolved = Object.entries(settings)
    .filter(([, value]) => cdk.Token.isUnresolved(value))
    .map(([name]) => name);
  if (unresolved.length > 0) {
    throw new Error(
      `SERVE_SETTINGS values must be known at synth; these are deploy-time tokens: ${unresolved.join(", ")}`,
    );
  }
  // A context value may arrive as a number (cdk.json, cdk.context.json); serve requires strings.
  return JSON.stringify(
    Object.fromEntries(
      Object.entries(settings).map(([name, value]) => [name, String(value)]),
    ),
  );
}
