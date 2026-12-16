// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { DockerImageAsset, Platform } from "aws-cdk-lib/aws-ecr-assets";
import { Construct } from "constructs";
import { addVpceOnlyRuntimePolicies } from "../../utils/agentcore-policy";
import {
  contextFlag,
  prefixedLambdaArn,
  resolveContext,
  resolvePreferIpv4BuildArgs,
} from "../../context";
import { agentCoreSupportedSubnets } from "../../utils/agentcore-az";
import { retainAgentCoreSecurityGroup } from "../../utils/agentcore-teardown";
import { brandEnv } from "../../utils/brand-env";
import { parseEcrImageUri } from "../../utils/ecr-utils";
import { Paths } from "../../paths";
import { METRIC_API_FUNCTION_NAME } from "./metric-service-stack";
import {
  MCP_CM_INVOKE_DEFAULT_S,
  MCP_LAMBDA_READ_GRACE_S,
  metricApiTimeoutSeconds,
  secondsContext,
} from "../../utils/metric-timeouts";
import { ONTOLOGY_API_PROXY_FUNCTION_NAME } from "./ontology-stack";
import { SCLStack } from "../../constructs";

export interface McpStackProps extends cdk.StackProps {
  /** VPC for AgentCore Runtime network interfaces. */
  readonly vpc: ec2.IVpc;
  /** Roles DDB table for Cedar auth in MCP grant resolver. */
  readonly rolesTable: dynamodb.ITable;
  /** Resource-role-mappings DDB table for role resolution. */
  readonly resourceRoleMappingsTable: dynamodb.ITable;
  /** AgentCore-supported AZ names for subnet filtering. */
  readonly agentCoreAzNames?: string[];
  /**
   * Private mode (#1769): the AgentCore VPC endpoint the runtime may be invoked
   * through. When set, the runtime and its DEFAULT endpoint get resource
   * policies that deny every other source.
   */
  readonly agentCoreVpcEndpointId?: string;
}

/**
 * MCP Server: thin protocol adapter on AgentCore Runtime.
 *
 * - Discovery tools (list_metrics, describe_schema) invoke backend Lambdas directly
 * - Execution tools (query, translate, rag, graph) forward to Context Manager
 *   via AgentCore invocations API (HTTP POST with JWT forwarding)
 * - MCP server does NOT run the orchestrator in-process
 * - Metric tools (get/create/update/validate_metric, compile_metrics) invoke the
 *   metric-service Lambda directly, as the discovery tools do. The ones that write
 *   or delete (create/update/delete_metric, import_metric_model, delete_segment)
 *   are registered only with `-c mcp_metric_write_tools=true`
 * - Minimal IAM: Lambda invoke (discovery, metrics), InvokeAgentRuntime (execution),
 *   DynamoDB read (roles/RRM; namespace status GetItem), SSM
 *
 */
export class McpStack extends SCLStack {
  public readonly agentRuntimeArn: string;

  constructor(scope: Construct, id: string, props: McpStackProps) {
    super(scope, id, props);
    this.addComponentTag("mcp");

    const region = cdk.Stack.of(this).region;
    const account = cdk.Stack.of(this).account;
    const { ssmPrefix } = resolveContext(this.node);

    const runtimeName = this.prefixed("mcp-server").replace(/-/g, "_");

    // Off by default, as the v0.3.11 MCP server served read tools only: a client that
    // auto-approves every COA tool must not gain metric writes and deletes on upgrade.
    const metricWriteTools = contextFlag(
      this.node,
      "mcp_metric_write_tools",
      false,
    );

    // Namespaces table (published by the namespace stack): the grant resolver reads a namespace's status for a
    // mutating tool (create_metric/update_metric/validate_metric), so default.cedar's non-ACTIVE guard applies on
    // MCP exactly as on the REST authorizer.
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );

    // ── Resolve Context Manager Runtime ARN from SSM ──────────────────
    const cmRuntimeArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/serve/runtime-arn`,
    );
    const namespaceApiLambdaArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/api-fn-arn`,
    );

    // IdP issuer and MCP client ID via SSM (avoids a cross-stack export on the
    // auth stack's UserPool/McpClient — see idp-authentication-stack.ts for the
    // writer).
    const issuerUrl = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/issuer`,
    );
    const mcpClientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/mcp-client-id`,
    );
    // JWT group claim name: read from SSM because "cognito:groups" is wrong on
    // the direct-OIDC path.
    const groupClaimName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/authentication-group-token-name`,
    );

    // ── Backend Lambda ARNs (discovery tools) ─────────────────────────
    // Built from the functions' fixed names so this stack needs no dependency on
    // the metric-service and ontology stacks. Keep it that way: serve and mcp
    // share one image asset, and CDK makes that publish wait for all of mcp's
    // dependencies, so an edge here would delay ServeStack too.
    const metricServiceLambdaArn = prefixedLambdaArn(
      this,
      METRIC_API_FUNCTION_NAME,
    );
    const ontologyProxyLambdaArn = prefixedLambdaArn(
      this,
      ONTOLOGY_API_PROXY_FUNCTION_NAME,
    );

    // ── Security Group (minimal: HTTPS only) ──────────────────────────
    const mcpSg = new ec2.SecurityGroup(this, "McpSG", {
      vpc: props.vpc,
      description: "AgentCore Runtime - MCP Server (thin proxy)",
      allowAllOutbound: false,
    });
    // Its ENIs outlive the runtime by hours; destroy.sh deletes it afterwards.
    retainAgentCoreSecurityGroup(mcpSg);

    // HTTPS to VPC endpoints and the AgentCore invocations API (via NAT)
    mcpSg.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      "HTTPS to VPC endpoints and AgentCore invocations API",
    );

    // ── Container Image ───────────────────────────────────────────────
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
      dockerAsset = new DockerImageAsset(this, "McpImage", {
        directory: Paths.root,
        file: "packages/context-manager/Dockerfile",
        platform: Platform.LINUX_ARM64,
        buildArgs: preferIpv4BuildArgs,
      });
      imageUri = dockerAsset.imageUri;
    }

    // ── AgentCore Runtime (MCP protocol) ──────────────────────────────
    const runtime = new bedrockagentcore.Runtime(this, "McpRuntime", {
      runtimeName,
      agentRuntimeArtifact:
        bedrockagentcore.AgentRuntimeArtifact.fromImageUri(imageUri),
      protocolConfiguration: bedrockagentcore.ProtocolType.MCP,
      authorizerConfiguration:
        bedrockagentcore.RuntimeAuthorizerConfiguration.usingJWT(
          `${issuerUrl}/.well-known/openid-configuration`,
          // allowedClients omitted: AgentCore uses AND semantics, and ID tokens
          // don't carry client_id. We use allowedAudience (aud claim) instead.
          // Only the MCP client: this must match JWT_CLIENT_ID below, because
          // the server's own JWT check rejects any other audience. Admitting
          // more here would let initialize succeed and every tool call fail.
          // (The serve runtime, which MCP forwards to, accepts both clients.)
          undefined,
          [mcpClientId],
        ),
      networkConfiguration:
        bedrockagentcore.RuntimeNetworkConfiguration.usingVpc(this, {
          vpc: props.vpc,
          vpcSubnets: {
            subnets: agentCoreSupportedSubnets(
              props.vpc,
              props.agentCoreAzNames,
            ),
          },
          securityGroups: [mcpSg],
        }),
      requestHeaderConfiguration: {
        allowlistedHeaders: ["Authorization"],
      },
      tracingEnabled: false,
      environmentVariables: {
        ...brandEnv(this.node),
        ENVIRONMENT: (this.node.tryGetContext("env") as string) ?? "dev",
        SSM_PREFIX: ssmPrefix,
        LOG_LEVEL: "INFO",
        AWS_REGION: region,
        // Grant resolver needs roles/RRM tables
        ROLES_TABLE_NAME: props.rolesTable.tableName,
        RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
        NAMESPACES_TABLE_NAME: namespacesTableName,
        GROUP_CLAIM_NAME: groupClaimName,
        // Execution tools forward to Context Manager via HTTP
        CM_RUNTIME_ARN: cmRuntimeArn,
        // Discovery tools invoke backend Lambdas directly
        NAMESPACE_API_LAMBDA_ARN: namespaceApiLambdaArn,
        METRIC_SERVICE_LAMBDA_ARN: metricServiceLambdaArn,
        // Past the function's own timeout (metric_api_timeout_s, 150 s), so its answer or its typed refusal
        // arrives before this client gives up.
        METRIC_LAMBDA_INVOKE_TIMEOUT_S: String(
          metricApiTimeoutSeconds(this.node) + MCP_LAMBDA_READ_GRACE_S,
        ),
        // How long the MCP server waits for Context Manager: over serve's request cap (resolve_timeout_s, 200 s),
        // so serve's own typed answer arrives first.
        CM_INVOKE_TIMEOUT_S: String(
          secondsContext(
            this.node,
            "mcp_cm_invoke_timeout_s",
            MCP_CM_INVOKE_DEFAULT_S,
            10,
            900,
          ),
        ),
        ONTOLOGY_PROXY_LAMBDA_ARN: ontologyProxyLambdaArn,
        // Registers the metric tools that write or delete (coa_mcp/config.py).
        ...(metricWriteTools && { MCP_METRIC_WRITE_TOOLS_ENABLED: "true" }),
        // Override entrypoint to run MCP server instead of Context Manager
        SCL_MCP_MODE: "true",
        // AgentCore's ingress reaches the container listener; all local runs default to loopback.
        SCL_MCP_HOST: "0.0.0.0",
        // The default, stated so the template shows it. "false" is a local-dev
        // switch that the server refuses to start with under SCL_MCP_MODE.
        SCL_AUTH_ENABLED: "true",
        // Independent JWT verification (defense in depth behind the AgentCore
        // authorizer); callers are the MCP/CLI client, so use mcpClientId.
        JWT_ISSUER_URL: issuerUrl,
        JWT_CLIENT_ID: mcpClientId,
      },
      description:
        "MCP Server - protocol adapter with PKCE auth, forwards execution to Context Manager",
    });

    // ── IAM Policies (minimal) ────────────────────────────────────────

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

    // SSM read (resolve CM runtime ARN, other config)
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [`arn:aws:ssm:${region}:${account}:parameter${ssmPrefix}/*`],
      }),
    );

    // Invoke Context Manager via AgentCore invocations API
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "bedrock-agentcore:InvokeAgentRuntime",
          "bedrock-agentcore:InvokeAgentRuntimeForUser",
        ],
        resources: [`arn:aws:bedrock-agentcore:${region}:${account}:runtime/*`],
      }),
    );

    // Invoke backend Lambdas directly (discovery tools)
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [
          namespaceApiLambdaArn,
          metricServiceLambdaArn,
          ontologyProxyLambdaArn,
        ],
      }),
    );

    // Namespace status for the non-ACTIVE mutation guard: one item read, as the REST authorizer's.
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem"],
        resources: [
          `arn:aws:dynamodb:${region}:${account}:table/${namespacesTableName}`,
        ],
      }),
    );

    // DynamoDB read (grant resolver needs roles + resource-role-mappings)
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "dynamodb:GetItem",
          "dynamodb:Query",
          "dynamodb:BatchGetItem",
        ],
        resources: [
          props.rolesTable.tableArn,
          props.resourceRoleMappingsTable.tableArn,
          props.resourceRoleMappingsTable.tableArn + "/index/*",
        ],
      }),
    );

    // ── SSM Parameters ────────────────────────────────────────────────
    new ssm.StringParameter(this, "McpRuntimeArnParam", {
      parameterName: `${ssmPrefix}/mcp/runtime-arn`,
      stringValue: runtime.agentRuntimeArn,
      description: "AgentCore Runtime ARN for the MCP Server",
    });

    new ssm.StringParameter(this, "McpRuntimeRoleArnParam", {
      parameterName: `${ssmPrefix}/mcp/runtime-role-arn`,
      stringValue: runtime.role!.roleArn,
      description: "MCP Runtime IAM role ARN",
    });

    this.agentRuntimeArn = runtime.agentRuntimeArn;
    if (props.agentCoreVpcEndpointId) {
      addVpceOnlyRuntimePolicies(
        this,
        "McpRuntime",
        runtime.agentRuntimeArn,
        props.agentCoreVpcEndpointId,
      );
    }

    // ── Outputs ───────────────────────────────────────────────────────
    new cdk.CfnOutput(this, "McpRuntimeArn", {
      value: runtime.agentRuntimeArn,
      description: "MCP AgentCore Runtime ARN",
    });

    new cdk.CfnOutput(this, "McpRuntimeId", {
      value: runtime.agentRuntimeId,
      description: "MCP AgentCore Runtime ID",
    });

    new cdk.CfnOutput(this, "McpRuntimeName", {
      value: runtimeName,
      description: "MCP AgentCore Runtime name",
    });
  }
}
