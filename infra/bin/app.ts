#!/usr/bin/env node
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { SSMClient, GetParameterCommand } from "@aws-sdk/client-ssm";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import {
  DEFAULT_BEDROCK_LLM_MODEL_ID,
  DEFAULT_BEDROCK_ROUTER_MODEL_ID,
} from "../lib/constants";
import {
  assertDestroyAccount,
  assertNoRetiredContextKeys,
  contextFlag,
  resolveAgentAccessEnabled,
  resolveContext,
  warnOnHyphenatedEnv,
  warnOnHyphenatedPrefix,
} from "../lib/context";
import { apiSsmPathHandlers, DATA_LAYER_PATHS } from "../lib/api-routes";
import { Paths } from "../lib/paths";
import { SsmConfig, CustomDomainConfig, IdpType } from "../lib/types";
import {
  resolveAgentCoreAzNames,
  resolveEndpointServiceAzNames,
} from "../lib/utils/agentcore-az";
import {
  DenyBedrock,
  assertEmbeddingModelOpen,
} from "../lib/aspects/deny-bedrock";
import { BrandEnvAspect } from "../lib/utils/brand-env";
import {
  PrivateModeAspect,
  PRIVATE_MODE_RULES,
} from "../lib/aspects/private-mode";
import {
  resolveDeploymentMode,
  resolvePrivateModeConfig,
} from "../lib/utils/private-mode";
import { metricApiGraphNeptuneEndpoint } from "../lib/utils/metric-graph-endpoint";
import {
  assertModelIdsInvocableFromRegion,
  effectiveRouterModelId,
  effectiveRuleModelId,
  parseDeploymentConfig,
  resolveConfiguredModelIds,
} from "../lib/utils/model-region";

// Foundation stacks
import {
  AuthnzStack,
  EdgeWafStack,
  EniWarmStack,
  GuardrailStack,
  IdpAuthenticationStack,
  NetworkStack,
  StorageStack,
  WebStack,
  evaluatePanelEnabled,
} from "../lib/stacks/foundation";

// Service stacks
import {
  ApiStack,
  DataLayerStack,
  McpStack,
  MetricServiceStack,
  NamespaceStack,
  OntologyStack,
  ServeStack,
  SourcesStack,
  VkgStack,
} from "../lib/stacks/services";

const app = new cdk.App();
// First, before anything reads AWS: scripts/destroy.sh's synth must be for the account its operator approved.
assertDestroyAccount(app.node, process.env.CDK_DEFAULT_ACCOUNT);
assertNoRetiredContextKeys(app.node);
// Lambda@Edge needs a concrete region at synthesis, and every stack that
// exchanges references with WebStack must use the same environment. Keep this
// application-level so independently constructed SCLStack instances remain
// environment-agnostic for library consumers and unit tests.
app.node.setContext(
  "@coa/deploymentRegion",
  process.env.CDK_DEFAULT_REGION ?? "us-east-1",
);
metricApiGraphNeptuneEndpoint(app);

const { prefix, envName } = resolveContext(app.node);
const stackPrefix = `${prefix}-${envName}`;
/** `-c playground=false` leaves out the serve, data-layer, mcp and vkg stacks. */
const playground = contextFlag(app.node, "playground", true);
/**
 * `-c serve=true` with playground off: the serve, data-layer and vkg stacks
 * without mcp, and the metric Lambda stays the Athena query consumer.
 */
const serveOnly = !playground && contextFlag(app.node, "serve", false);
const withServe = playground || serveOnly;
/** `-c deny_bedrock=true`: no Bedrock in the account: a Deny on every role and no guardrail stack. */
const denyBedrock = contextFlag(app.node, "deny_bedrock", false);

// I01 establishes the fail-closed deployment gate before any agent resource
// exists. Later increments may mark only their completed, verified boundary
// ready; until every prerequisite is present, explicit enablement fails synth.
resolveAgentAccessEnabled(app.node, {
  authorizationFoundation: false,
  registrationLifecycle: false,
  machineContextManager: false,
  edgeValidation: false,
  propagationProfile: false,
  securityObservability: false,
  technicalVerification: false,
  userAcceptanceReview: false,
});

/** SSM parameter holding the deploy config; named in synth-time error messages. */
const configParameterName =
  (app.node.tryGetContext("configParameterName") as string | undefined) ??
  `/${prefix}/config`;

/**
 * Read deployment configuration from SSM Parameter Store.
 * Falls back to empty config (all defaults) if the parameter doesn't exist.
 */
async function getConfigFromSSM(): Promise<SsmConfig> {
  const region = process.env.CDK_DEFAULT_REGION ?? "us-east-1";
  let raw: string;

  try {
    const ssm = new SSMClient({ region });
    const res = await ssm.send(
      new GetParameterCommand({
        Name: configParameterName,
        WithDecryption: true,
      }),
    );
    if (res.Parameter?.Value == null) {
      throw new Error("GetParameter returned no Parameter.Value");
    }
    raw = res.Parameter.Value;
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err);
    if (err instanceof Error && err.name === "ParameterNotFound") {
      console.warn(`SSM ${configParameterName} not found, using defaults`);
      return {};
    }
    // Credentialless CI synths deliberately compile with defaults. During a
    // real account-bound deploy, however, ignoring AccessDenied/network errors
    // would silently replace the operator's config with US defaults.
    if (!process.env.CDK_DEFAULT_ACCOUNT) {
      console.warn(
        `Could not read SSM ${configParameterName} during credentialless synth (${msg}), using defaults`,
      );
      return {};
    }
    throw new Error(`Could not read SSM ${configParameterName} (${msg})`);
  }
  return parseDeploymentConfig(raw, configParameterName);
}

async function deploy(): Promise<void> {
  const config = await getConfigFromSSM();

  // Resolve AgentCore-supported AZ names for the deploying account. Only us-east-1 has
  // restricted AZs; other AgentCore regions support every AZ and use the default
  // maxAzs: 2. Skipped when CDK_DEFAULT_ACCOUNT is not set (credentialless CI synth).
  const deployRegion = process.env.CDK_DEFAULT_REGION ?? "us-east-1";
  const hasCredentials = !!process.env.CDK_DEFAULT_ACCOUNT;

  // Private deployment mode (#1769): unset = public, nothing changes. In private
  // mode, validate its settings up front so a misconfigured deploy fails before
  // any stack is built.
  const deploymentMode = resolveDeploymentMode(app.node);
  const privateMode =
    deploymentMode === "private"
      ? resolvePrivateModeConfig(app.node, deployRegion)
      : undefined;

  // Fail fast at synth when a model id (configured or the built-in `us.` default) is a
  // geographic inference profile the deploy region does not publish. Otherwise a non-US
  // deploy with no config reaches CREATE_COMPLETE and every Bedrock call fails.
  assertModelIdsInvocableFromRegion(
    resolveConfiguredModelIds(config, deployRegion),
    deployRegion,
    configParameterName,
  );
  const importingVpc = !!(app.node.tryGetContext("vpc_id") as
    | string
    | undefined);
  let agentCoreAzNames: string[] | undefined;
  if (!importingVpc && hasCredentials) {
    // The OpenSearch Serverless control-plane VPC endpoint
    // (com.amazonaws.<region>.aoss) is offered in only a subset of AZs. Pin
    // the VPC to AgentCore AZs that ALSO support it so both the AgentCore
    // Runtime ENIs and the AOSS endpoint land on valid zones (e.g. in
    // us-east-1, AgentCore allows {1a,1b,1c} but AOSS only {1b,1c,1d} — the
    // intersection {1b,1c} avoids the 1a endpoint-create failure).
    const aossAzNames = await resolveEndpointServiceAzNames(
      deployRegion,
      `com.amazonaws.${deployRegion}.aoss`,
    );
    agentCoreAzNames = await resolveAgentCoreAzNames(
      deployRegion,
      2,
      undefined,
      aossAzNames,
    );
  }
  const authProps = IdpAuthenticationStack.fromSsmConfig(config);
  // Custom domains are all-or-nothing: both domains and both certificates, or none.
  // hosted_zone_id is optional with them; without it no DNS records are created.
  const cdFields = {
    uiDomainName: app.node.tryGetContext("ui_domain") as string | undefined,
    uiCertificateArn: app.node.tryGetContext("ui_cert_arn") as
      | string
      | undefined,
    apiDomainName: app.node.tryGetContext("api_domain") as string | undefined,
    apiCertificateArn: app.node.tryGetContext("api_cert_arn") as
      | string
      | undefined,
    hostedZoneId: app.node.tryGetContext("hosted_zone_id") as
      | string
      | undefined,
  };
  const cdComplete = [
    cdFields.uiDomainName,
    cdFields.uiCertificateArn,
    cdFields.apiDomainName,
    cdFields.apiCertificateArn,
  ].every(Boolean);
  // In private mode `ui_domain` / `ui_cert_arn` name the internal ALB's domain
  // and certificate (validated in resolvePrivateModeConfig); the public
  // CloudFront + API custom domain below does not apply.
  if (!privateMode && Object.values(cdFields).some(Boolean) && !cdComplete) {
    throw new Error(
      "Custom domain requires ALL of: ui_domain, ui_cert_arn, api_domain, " +
        "api_cert_arn — or none of them. hosted_zone_id is optional with them.",
    );
  }
  const customDomain: CustomDomainConfig | undefined =
    !privateMode && cdComplete ? (cdFields as CustomDomainConfig) : undefined;

  // Certificate region checks (fail fast at synth).
  const certRegion = (arn: string): string | undefined => arn.split(":")[3];
  if (customDomain) {
    if (certRegion(customDomain.uiCertificateArn) !== "us-east-1") {
      throw new Error(
        `Custom domain: uiCertificateArn must be an ACM certificate in us-east-1 (CloudFront requirement); got region ${certRegion(customDomain.uiCertificateArn)}.`,
      );
    }
    if (certRegion(customDomain.apiCertificateArn) !== deployRegion) {
      throw new Error(
        `Custom domain: apiCertificateArn must be in the API region ${deployRegion}; got ${certRegion(customDomain.apiCertificateArn)}.`,
      );
    }
  }

  const allowedOrigin = privateMode
    ? `https://${privateMode.uiDomainName}`
    : customDomain
      ? `https://${customDomain.uiDomainName}`
      : envName === "prod"
        ? (() => {
            throw new Error(
              "Production deployments require a UI custom domain for CORS. Set the custom-domain context (ui_domain, ...) or SSM config.",
            );
          })()
        : "*";

  // ── WAF WebACL inputs ──────────────────────────────────────────────
  // Optionally bring your own WebACL ARN per surface. API Gateway needs a
  // REGIONAL-scope ARN (this region); CloudFront needs a CLOUDFRONT-scope ARN
  // (us-east-1). When a surface's ARN is omitted, a WebACL with
  // AWSManagedRulesCommonRuleSet is auto-created for it.
  const apiWebAclId = app.node.tryGetContext("api_web_acl_id") as
    | string
    | undefined;
  const cloudfrontWebAclId = app.node.tryGetContext("cloudfront_web_acl_id") as
    | string
    | undefined;
  // CloudFront auto-create: a CLOUDFRONT WebACL must live in us-east-1, so it
  // is provisioned by a dedicated EdgeWafStack and its ARN is read by the
  // WebStack from SSM. Skipped without credentials (CI synth) since the
  // us-east-1 stack needs a concrete account.
  const deployAccount = process.env.CDK_DEFAULT_ACCOUNT;
  const cfWebAclParamName = `/${prefix}/edge/cloudfront-web-acl-arn`;

  // Monitoring alarm action seam. Undefined: alarms are action-ready but route nowhere
  // until a strategy (SNS/chatbot) is wired here; it propagates to every stack.
  const alarmAction: IAlarmActionStrategy | undefined = undefined;

  // ── Foundation stacks ──────────────────────────────────────────────
  const network = new NetworkStack(app, `${stackPrefix}-network`, {
    agentCoreAzNames,
    ...(privateMode && { privateMode }),
  });
  warnOnHyphenatedEnv(network);
  warnOnHyphenatedPrefix(network);
  // Pre-warms the Lambda Hyperplane ENIs off the critical path (see EniWarmStack).
  const eniWarm = new EniWarmStack(app, `${stackPrefix}-eni-warm`, {
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    discoveryOcspSecurityGroup: network.discoveryOcspSecurityGroup,
    ecsSecurityGroup: network.ecsSecurityGroup,
    authorizerSecurityGroup: network.authorizerSecurityGroup,
    sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
  });
  const auth = new IdpAuthenticationStack(
    app,
    `${stackPrefix}-auth`,
    authProps,
  );
  const guardrail = denyBedrock
    ? undefined
    : new GuardrailStack(app, `${stackPrefix}-guardrail`);
  const storage = new StorageStack(app, `${stackPrefix}-storage`, {
    network,
    allowedOrigin,
  });
  const authnz = new AuthnzStack(app, `${stackPrefix}-authnz`, {
    claimsMappings: auth.initialClaimsMappings,
  });
  const vkg = withServe
    ? new VkgStack(app, `${stackPrefix}-vkg`, {
        network,
        serviceNamespace: network.serviceNamespace,
        ontologyBucket: storage.ontologyArtifactsBucket,
        alarmAction,
      })
    : undefined;

  const smusDomain = new NamespaceStack(app, `${stackPrefix}-namespace`, {
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    rolesTable: authnz.rolesTable,
    resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
    allowedOrigin,
    ...(vkg && { vkgClusterArn: vkg.cluster.clusterArn }),
    cloudMapNamespaceId: network.serviceNamespace.namespaceId,
    ontologyBucketName: storage.ontologyArtifactsBucket.bucketName,
    ontologyEngineEndpoint: `http://ontology-engine.${prefix}-${envName}-services.local:8001`,
  });
  // The deletion pipeline reads /opensearch/{endpoint,collection-name} to drop
  // the namespace's GraphRAG doc-KG indexes on teardown. CDK cannot infer this
  // from valueForStringParameter, so the dependency must be explicit or a fresh
  // account deploys the namespace stack before those params exist.
  smusDomain.addDependency(storage); // needs /opensearch/endpoint + /opensearch/collection-name
  smusDomain.addDependency(authnz); // /authnz/idempotency-table-name (namespace + grants APIs)

  // ── Service stacks ─────────────────────────────────────────────────
  const metricService = new MetricServiceStack(
    app,
    `${stackPrefix}-metric-service`,
    {
      vpc: network.vpc,
      lambdaSecurityGroup: network.lambdaSecurityGroup,
      // With graph sources on, EvaluateMetrics reaches a graph source's own cluster through it.
      sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
      aossSecurityGroup: network.aossSecurityGroup,
      neptuneEndpoint: storage.neptuneClusterEndpoint,
      neptuneClusterArn: storage.neptuneClusterArn,
      allowedOrigin,
      bedrockModelId: config.bedrockEmbedModelId,
      alarmAction,
      athenaResultsBucketName: storage.athenaResultsBucket.bucketName,
      // Without the serve stack the metric Lambda is the query consumer the sources pipeline grants.
      publishQueryConsumerRole: !playground,
      rolesTable: authnz.rolesTable,
      resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
      metricGrantMode: config.metricGrantMode,
    },
  );
  // Metric validation reads SMUS catalog via SSM-resolved params.
  metricService.addDependency(smusDomain); // /namespace/namespaces-table-name, /smus/domain-id, /smus/dz-project-access-role-arn
  metricService.addDependency(authnz); // /authnz/idempotency-table-name

  const api = new ApiStack(app, `${stackPrefix}-api`, {
    allowedOrigin,
    ...(customDomain && { customDomain }),
    ...(network.privateFrontDoor && {
      privateApi: {
        executeApiEndpoint: network.privateFrontDoor.executeApiEndpoint,
      },
    }),
    ...(apiWebAclId && { webAclId: apiWebAclId }),
    alarmAction,
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    authorizerSecurityGroup: network.authorizerSecurityGroup,
    rolesTable: authnz.rolesTable,
    resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
    cacheInvalidationTable: authnz.cacheInvalidationTable,
    ssmPathHandlers: apiSsmPathHandlers(prefix, { playground: withServe }),
    extraStubbedPaths: !withServe ? DATA_LAYER_PATHS : [],
  });

  const webAppDist = Paths.webAppDist;

  const serve = vkg
    ? new ServeStack(app, `${stackPrefix}-serve`, {
        vpc: network.vpc,
        rolesTable: authnz.rolesTable,
        resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
        ...(network.privateFrontDoor && {
          agentCoreVpcEndpointId: network.privateFrontDoor.agentCoreEndpointId,
        }),
        aossSecurityGroup: network.aossSecurityGroup,
        neptuneSecurityGroup: network.neptuneSecurityGroup,
        vkgSecurityGroup: network.ecsSecurityGroup,
        lambdaSecurityGroup: network.lambdaSecurityGroup,
        neptuneClusterArn: storage.neptuneClusterArn,
        neptuneEndpoint: storage.neptuneClusterEndpoint,
        ontologyBucketArn: storage.ontologyArtifactsBucket.bucketArn,
        ontologyBucketName: storage.ontologyArtifactsBucket.bucketName,
        athenaResultsBucketName: storage.athenaResultsBucket.bucketName,
        vkgEndpoint: `http://vkg.${prefix}-${envName}-services.local:${vkg.containerPort}`,
        agentCoreAzNames,
        bedrockLlmModelId: config.bedrockLlmModelId,
        routerModelId: effectiveRouterModelId(config, deployRegion),
        docSignalMinScore: config.docSignalMinScore,
        docSignalStandoutMargin: config.docSignalStandoutMargin,
        bedrockEmbedModelId: config.bedrockEmbedModelId,
        allowedOverrideModels: config.allowedOverrideModels,
        alarmAction,
        // Serve-only keeps the metric Lambda as the query consumer.
        publishQueryConsumerRole: playground,
        deployRegion,
      })
    : undefined;
  if (serve) {
    serve.addDependency(smusDomain); // needs /namespace/namespaces-table-name, /smus/domain-id, /smus/dz-project-access-role-arn SSM params
    serve.addDependency(auth); // needs /issuer, /userpool-client-id, /mcp-client-id SSM params
  }

  const sources = new SourcesStack(app, `${stackPrefix}-sources`, {
    network,
    storage,
    allowedOrigin,
    bedrockChatModelId: config.bedrockChatModelId,
    visionModelId: config.bedrockVisionModelId,
    bedrockEmbedModelId: config.bedrockEmbedModelId,
    bedrockEmbedDimensions: config.bedrockEmbedDimensions,
    alarmAction,
    bedrockGuardrails: !denyBedrock,
  });
  sources.addDependency(smusDomain); // needs SSM params from namespace stack
  sources.addDependency(storage); // needs Neptune/OpenSearch endpoints
  // No dependency on serve: DbConnectorFn reads the serve runtime role ARN from SSM at runtime.
  if (guardrail) sources.addDependency(guardrail); // reads /bedrock/retrieval-guardrail-{id,version} at deploy time
  sources.addDependency(authnz); // /authnz/idempotency-table-name

  api.addDependency(sources);
  // The lossless authorizer must be serving before a handler starts requiring groupsJson.
  metricService.addDependency(api);
  api.addDependency(auth); // needs /issuer, /userpool-client-id SSM params
  api.addDependency(smusDomain); // needs /namespace/namespaces-table-name SSM param (authorizer)

  metricService.addDependency(sources); // /sources/sources-table-name SSM param

  const dataLayer = serve
    ? new DataLayerStack(app, `${stackPrefix}-data-layer`, {
        vpc: network.vpc,
        lambdaSecurityGroup: network.lambdaSecurityGroup,
        allowedOrigin,
      })
    : undefined;
  if (serve && dataLayer) {
    dataLayer.addDependency(serve); // needs /{prefix}/serve/runtime-arn SSM param
    dataLayer.addDependency(api);
  }

  // CloudFront WebACL: use a caller-provided ARN, else auto-create in
  // us-east-1 via EdgeWafStack and have WebStack read the ARN from SSM.
  let edgeWaf: EdgeWafStack | undefined;
  let cfAutoWebAclParam: { name: string; region: string } | undefined;
  // Private mode has no CloudFront, so no CLOUDFRONT-scope WebACL either.
  if (!privateMode && !cloudfrontWebAclId && deployAccount) {
    edgeWaf = new EdgeWafStack(app, `${stackPrefix}-edge-waf`, {
      env: { account: deployAccount, region: "us-east-1" },
      webAclArnParameterName: cfWebAclParamName,
    });
    cfAutoWebAclParam = { name: cfWebAclParamName, region: "us-east-1" };
  }

  const web = new WebStack(app, `${stackPrefix}-web`, {
    // Cognito User Pool (and its callback-URL patch) only exists on the COGNITO/SAML
    // idpType path, see idp-authentication-stack.ts. Derived from the same SSM config `auth`
    // was built from, so this stack has no direct reference into the auth stack's resources.
    isCognitoMode: config.idpType !== IdpType.OIDC,
    // The MCP stack is created only with serve and the playground (below); without it
    // the web stack reads no /mcp/runtime-arn parameter.
    mcpEnabled: Boolean(serve) && playground,
    federatedIdentityProviderNames:
      IdpAuthenticationStack.federatedProviderNames(authProps),
    apiEndpoint: api.api.url,
    apiRestApiId: api.api.restApiId,
    apiStageName: api.api.deploymentStage.stageName,
    ...(cloudfrontWebAclId
      ? { webAclId: cloudfrontWebAclId }
      : cfAutoWebAclParam
        ? { autoWebAclParam: cfAutoWebAclParam }
        : {}),
    ...(serve && { serveRuntimeArn: serve.queryEndpoint }),
    ...(app.node.tryGetContext("content_security_policy") && {
      contentSecurityPolicy: String(
        app.node.tryGetContext("content_security_policy"),
      ),
    }),
    ...(customDomain && { customDomain }),
    ...(fs.existsSync(webAppDist) && { websiteContentPath: webAppDist }),
    evaluatePanel: evaluatePanelEnabled(app),
    ...(deploymentMode === "private" && { deploymentMode }),
    ...(privateMode &&
      network.privateFrontDoor && {
        privateFrontDoor: {
          config: privateMode,
          network: network.privateFrontDoor,
          vpc: network.vpc,
        },
      }),
  });
  web.addDependency(auth);
  web.addDependency(api);
  if (serve) web.addDependency(serve);
  if (edgeWaf) web.addDependency(edgeWaf);

  // ── Ontology Engine ────────────────────────────────────────────────
  // SSM params are read via valueForStringParameter (CFN dynamic refs);
  // CDK can't infer dependencies from those, so declare them here so a
  // fresh-account `cdk deploy --all` synthesizes parents first.
  const ontology = new OntologyStack(app, `${stackPrefix}-ontology`, {
    network,
    serviceNamespace: network.serviceNamespace,
    neptuneClusterArn: storage.neptuneClusterArn,
    neptuneClusterEndpoint: storage.neptuneClusterEndpoint,
    ontologyArtifactsBucket: storage.ontologyArtifactsBucket,
    smusDomainId: smusDomain.domainId,
    allowedOrigin,
    resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
    bedrockEmbedModelId: config.bedrockEmbedModelId,
    bedrockEmbedDimensions: config.bedrockEmbedDimensions,
    bedrockInductionLlmModelId: config.bedrockInductionLlmModelId,
    bedrockChatModelId: config.bedrockChatModelId,
    bedrockGroundingLlmModelId: config.bedrockGroundingLlmModelId,
    bedrockRuleModelId: effectiveRuleModelId(config, deployRegion),
    alarmAction,
    bedrockGuardrails: !denyBedrock,
  });
  ontology.addDependency(smusDomain); // /namespace/namespaces-table-name, /smus/dz-project-access-role-arn
  ontology.addDependency(sources); // /sources/sources-table-name
  ontology.addDependency(authnz); // /authnz/idempotency-table-name (api-proxy StartInduction)
  if (guardrail) ontology.addDependency(guardrail); // reads /bedrock/retrieval-guardrail-{id,version} at deploy time

  // ApiStack reads /ontology-engine/api-fn-arn via SSM (CFN dynamic ref).
  api.addDependency(ontology);

  // DataLayerStack reads /{prefix}/ontology-engine/api-fn-arn via SSM (CFN
  // dynamic refs) for its direct-invoke DescribeSchema handler — the same
  // source MCP's discovery tools read. CDK cannot infer dependency ordering
  // from ``valueForStringParameter``, so declare it explicitly. Without this,
  // a fresh-account ``cdk deploy --all`` can resolve dataLayer before the
  // parent stack publishes its ARN, silently baking a dummy value into
  // the Lambda env and 502ing schema calls until a redeploy.
  dataLayer?.addDependency(ontology);

  // TODO: Re-enable other service stacks as they are implemented
  // const controlPlane = new ControlPlaneStack(app, `${stackPrefix}-control-plane`);
  // const structured = new StructuredStack(app, `${stackPrefix}-structured`);

  if (serve && playground) {
    const mcp = new McpStack(app, `${stackPrefix}-mcp`, {
      vpc: network.vpc,
      rolesTable: authnz.rolesTable,
      resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
      agentCoreAzNames,
      ...(network.privateFrontDoor && {
        agentCoreVpcEndpointId: network.privateFrontDoor.agentCoreEndpointId,
      }),
    });
    // MCP also constructs authorizer context when it invokes handlers directly.
    metricService.addDependency(mcp);
    dataLayer?.addDependency(mcp);
    mcp.addDependency(serve); // needs CM runtime-arn SSM param
    mcp.addDependency(auth); // needs /issuer, /mcp-client-id, /authentication-group-token-name SSM params
    mcp.addDependency(smusDomain); // needs namespace API ARN and namespaces-table-name SSM params
    // web reads ${ssmPrefix}/mcp/runtime-arn (published by mcp) to surface the MCP
    // endpoint in runtime-config.json for the console's MCP page (#1166). CDK can't
    // infer the ordering from valueForStringParameter, so declare it explicitly —
    // otherwise a fresh-account deploy can write runtime-config.json before the
    // parameter exists. Without the MCP stack (playground off) web reads nothing.
    web.addDependency(mcp);
  }

  // Every stack with a VPC Lambda waits for EniWarmStack, so its functions reuse
  // the pre-warmed Hyperplane ENIs instead of each paying a ~4 min create.
  // Derived rather than listed, so a new stack with a VPC Lambda is covered too.
  for (const stack of app.node.children) {
    if (
      !(stack instanceof cdk.Stack) ||
      stack === eniWarm ||
      stack === network
    ) {
      continue;
    }
    const hasVpcLambda = stack.node
      .findAll()
      .some((c) => c instanceof lambda.Function && c.isBoundToVpc);
    if (hasVpcLambda) {
      stack.addDependency(eniWarm);
    }
  }

  // Inject the resolved brand tokens (BRAND_PREFIX / GRAPH_BASE_URI /
  // EVENT_SOURCE_PREFIX) into every Lambda and ECS container. Applied as an
  // aspect so a new function cannot fall back to the compiled-in default brand.
  // AgentCore runtimes are not constructs the aspect can reach, so serve-stack
  // and mcp-stack spread `brandEnv()` into their environmentVariables directly.
  cdk.Aspects.of(app).add(new BrandEnvAspect());
  // Fail-closed private-mode rules (#1769). Public mode never registers them.
  if (deploymentMode === "private") {
    cdk.Aspects.of(app).add(new PrivateModeAspect(PRIVATE_MODE_RULES));
  }
  if (denyBedrock) {
    assertEmbeddingModelOpen(
      resolveConfiguredModelIds(config).find(
        (m) => m.key === "bedrockEmbedModelId",
      )!.modelId,
    );
    cdk.Aspects.of(app).add(
      new DenyBedrock(
        serve?.runtimeRole && serve.bedrockRole && serve.memoryArn
          ? {
              bedrockRole: {
                role: serve.bedrockRole,
                memoryArn: serve.memoryArn,
                // The query model and the router's model.
                modelIds: [
                  config.bedrockLlmModelId ?? DEFAULT_BEDROCK_LLM_MODEL_ID,
                  effectiveRouterModelId(config, deployRegion) ??
                    DEFAULT_BEDROCK_ROUTER_MODEL_ID,
                ],
              },
              serveRuntime: { role: serve.runtimeRole },
            }
          : {},
      ),
    );
  }

  app.synth();
}

void deploy();
