// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as cdk from "aws-cdk-lib";
import * as cr from "aws-cdk-lib/custom-resources";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as route53 from "aws-cdk-lib/aws-route53";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { PrivateFrontDoorNetwork } from "../../constructs/private-front-door-network";
import {
  PRIVATE_AGENTCORE_PATH,
  PrivateUIConstruct,
} from "../../constructs/private-ui-construct";
import { PublicUIConstruct } from "../../constructs/public-ui-construct";
import { RuntimeConfig } from "@coa/shared";
import { SCLStack } from "../../constructs/scl-stack";
import { contextFlag, resolveContext } from "../../context";
import { fromRoot } from "../../paths";
import { DeploymentMode, PrivateModeConfig } from "../../utils/private-mode";
import { API_SECURITY_HEADERS } from "../../constants";
import { headerMappings } from "../../utils/api-utils";
import { CustomDomainConfig } from "../../types";

/**
 * Read the monorepo version from the repo-root VERSION file (the single source
 * of truth kept in sync across all manifests by `scripts/sync_version.py`).
 * Surfaced to the frontend via runtime-config.json so the UI shows the deployed
 * version without a rebuild. Returns undefined if the file is missing so a
 * deploy is never blocked on it.
 */
export function readRepoVersion(
  versionFile: string = fromRoot("VERSION"),
): string | undefined {
  try {
    return fs.readFileSync(versionFile, "utf-8").trim() || undefined;
  } catch {
    return undefined;
  }
}

/** Whether `-c evaluate_panel=true` turns the Evaluate panel on (it writes `"evaluatePanel": true` to runtime-config). */
export function evaluatePanelEnabled(scope: Construct): boolean {
  return contextFlag(scope.node, "evaluate_panel", false);
}

/**
 * Assemble the {@link RuntimeConfig} written to `runtime-config.json`. Optional
 * fields are omitted (not emitted as `undefined`) so a missing apiEndpoint,
 * serveRuntimeArn, or version leaves no key behind — the frontend treats an
 * absent key and an absent value identically. Pure and exported so the
 * include/omit behavior is unit-testable without a synth.
 */
export function buildRuntimeConfig(args: {
  region: string;
  stage: string;
  authority: string;
  clientId: string;
  groupClaim?: string;
  scope?: string;
  apiEndpoint?: string;
  serveRuntimeArn?: string;
  mcpRuntimeArn?: string;
  agentcoreBaseUrl?: string;
  version?: string;
  evaluatePanel?: boolean;
}): RuntimeConfig {
  const {
    region,
    stage,
    authority,
    clientId,
    groupClaim,
    scope,
    apiEndpoint,
    serveRuntimeArn,
    mcpRuntimeArn,
    agentcoreBaseUrl,
    version,
    evaluatePanel,
  } = args;
  return {
    region,
    stage,
    authority,
    clientId,
    ...(groupClaim && { groupClaim }),
    ...(scope && { scope }),
    ...(apiEndpoint && { apiEndpoint }),
    ...(serveRuntimeArn && { serveRuntimeArn }),
    ...(mcpRuntimeArn && { mcpRuntimeArn }),
    ...(agentcoreBaseUrl && { agentcoreBaseUrl }),
    ...(version && { version }),
    ...(evaluatePanel === true && { evaluatePanel }),
  };
}

/**
 * URL-encode an ARN that may be a deploy-time token, in CloudFormation:
 * `:` → `%3A`, `/` → `%2F` (what `encodeURIComponent` does to an ARN).
 */
export function uriEncodeArn(arn: string): string {
  if (!cdk.Token.isUnresolved(arn)) return encodeURIComponent(arn);
  return cdk.Fn.join(
    "%2F",
    cdk.Fn.split("/", cdk.Fn.join("%3A", cdk.Fn.split(":", arn))),
  );
}

export interface WebStackProps extends cdk.StackProps {
  /**
   * Whether the auth stack provisioned a Cognito User Pool (COGNITO/SAML
   * idpType) — gates the Cognito-specific callback-URL patch below, which
   * has no equivalent for a direct external-OIDC deployment (no user pool
   * to patch). Read from SSM instead of the {@link WebStackProps}'s
   * userPoolId directly to avoid a cross-stack export on the auth stack's
   * UserPool/UserPoolClient (see idp-authentication-stack.ts).
   */
  readonly isCognitoMode: boolean;
  /**
   * Names of the SAML/OIDC providers the auth stack adds to the web client
   * (`IdpAuthenticationStack.federatedProviderNames`). The callback-URL patch
   * replaces the whole client, so it sends `COGNITO` plus these names; leaving
   * one out removes that provider's sign-in option. Taken from the same config
   * as {@link isCognitoMode}, for the same reason.
   * @default - no federated providers
   */
  readonly federatedIdentityProviderNames?: readonly string[];
  /** Backend API endpoint URL. */
  readonly apiEndpoint?: string;
  /** API Gateway REST API ID (used to update CORS origin after CloudFront creation). */
  readonly apiRestApiId?: string;
  /** API Gateway stage name (used to trigger redeployment after CORS update). */
  readonly apiStageName?: string;
  /** Path to built web-app assets directory. */
  readonly websiteContentPath?: string;
  /** Custom domain configuration for the UI and/or API. */
  readonly customDomain?: CustomDomainConfig;
  /**
   * How entry points are exposed (context `deployment_mode`). `public` (default)
   * is CloudFront + S3. `private` serves the app, the API and AgentCore from one
   * internal ALB (#1769) and needs {@link privateFrontDoor}.
   */
  readonly deploymentMode?: DeploymentMode;
  /** Private mode inputs (required when {@link deploymentMode} is `private`). */
  readonly privateFrontDoor?: {
    readonly config: PrivateModeConfig;
    readonly network: PrivateFrontDoorNetwork;
    readonly vpc: ec2.IVpc;
  };
  /** Optional WAF WebACL ARN (CLOUDFRONT scope). Takes precedence over {@link autoWebAclParam}. */
  readonly webAclId?: string;
  /**
   * Cross-region SSM parameter holding an auto-created CLOUDFRONT WebACL ARN
   * (published by {@link EdgeWafStack} in us-east-1). Read via a custom
   * resource when {@link webAclId} is not provided directly.
   */
  readonly autoWebAclParam?: { readonly name: string; readonly region: string };
  /** AgentCore Runtime ARN for SSE streaming queries. */
  readonly serveRuntimeArn?: string;
  /**
   * Fully custom Content-Security-Policy header value, replacing the derived
   * one. Wired from the `content_security_policy` CDK context key in
   * `bin/app.ts`.
   */
  readonly contentSecurityPolicy?: string;
  /** Writes `"evaluatePanel": true` to runtime-config.json (context `evaluate_panel=true`). */
  readonly evaluatePanel?: boolean;
  /**
   * Whether the MCP stack exists (default true). Without it (coa-dev: playground off)
   * there is no `/mcp/runtime-arn` parameter, so the stack must not read it.
   */
  readonly mcpEnabled?: boolean;
}

/**
 * Web application hosting stack for the Context Ontology Accelerator.
 *
 * Supports two deployment modes:
 * - **Public (default)** — CloudFront + S3 via {@link PublicUIConstruct}.
 *   Static assets are served from S3 through a CloudFront distribution with OAC,
 *   security headers, and SPA routing (404/403 → `index.html`).
 * - **Private** — internal ALB front door via {@link PrivateUIConstruct}, no
 *   CloudFront (#1769). The UI, `/api/*` and `/agentcore/*` share one origin.
 *
 * On first deploy without a custom domain, the CloudFront URL is auto-generated.
 * This stack automatically patches:
 * 1. **Cognito callback URLs** — updates the user pool client with the CloudFront origin.
 * 2. **API Gateway CORS** — updates gateway response headers with the CloudFront origin
 *    and triggers an API redeployment.
 *
 * When `customDomain` is provided, both patches are skipped since the origin is
 * known upfront and passed directly to the auth and API stacks.
 *
 * Runtime configuration (`runtime-config.json`) is injected into S3 at deploy time
 * with the OIDC authority, client ID, and API endpoint so the React app can
 * discover backends without a rebuild.
 */
export class WebStack extends SCLStack {
  constructor(scope: Construct, id: string, props: WebStackProps) {
    // PublicUIConstruct always creates a Lambda@Edge origin-request function,
    // and CDK requires its owning stack to have a concrete region. Preserve a
    // caller-provided environment, otherwise bind only this stack to the
    // deployment region; the remaining SCL stacks can stay environment-agnostic
    // when constructed independently.
    super(scope, id, {
      ...props,
      env: props.env ?? {
        account: process.env.CDK_DEFAULT_ACCOUNT,
        region: process.env.CDK_DEFAULT_REGION ?? "us-east-1",
      },
    });

    const { ssmPrefix } = resolveContext(this.node);

    // IdP issuer/client ID via SSM (avoids a cross-stack export on the auth
    // stack's UserPool/UserPoolClient — see idp-authentication-stack.ts for
    // the writer, populated on both the Cognito/SAML and direct-OIDC paths).
    const authority = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/issuer`,
    );
    const clientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/userpool-client-id`,
    );
    // The configured IdP group claim name (idp-authentication-stack.ts writes
    // oidc.groupClaim ?? DEFAULT_GROUP_CLAIM on both the OIDC and Cognito
    // paths, so the parameter always exists). Surfaced to the frontend so the
    // Profile page reads groups from the same claim the backend authorizers
    // use, rather than a fixed list of well-known claim names.
    const groupClaim = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/authentication-group-token-name`,
    );
    // The OAuth scope string the browser requests (idp-authentication-stack.ts
    // writes the standard scopes plus any oidcSettings.extraScopes on both
    // paths, so the parameter always exists). Surfaced so a deployment whose
    // IdP gates a claim behind a custom scope can request that scope. Named
    // authScope, not scope, to avoid shadowing the constructor's own `scope:
    // Construct` parameter in the same function scope.
    const authScope = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/authentication-scopes`,
    );
    // Only populated on the Cognito/SAML path (idp-authentication-stack.ts's
    // OIDC branch never writes this parameter) — gated by isCognitoMode so a
    // direct-OIDC deployment never attempts to resolve a nonexistent param.
    const userPoolId = props.isCognitoMode
      ? ssm.StringParameter.valueForStringParameter(
          this,
          `${ssmPrefix}/userpool-id`,
        )
      : "";
    // Hosted-UI domain prefix, for the CSP. Same Cognito-only gate as above:
    // the OIDC branch of the auth stack provisions no hosted UI, so there is no
    // parameter to read and nothing to allowlist (a direct-OIDC deployment's
    // token endpoint is on its own authority, already covered).
    const cognitoDomainPrefix = props.isCognitoMode
      ? ssm.StringParameter.valueForStringParameter(
          this,
          `${ssmPrefix}/cognito-domain-prefix`,
        )
      : undefined;

    // MCP Server AgentCore Runtime ARN, published by the MCP stack
    // (mcp-stack.ts's McpRuntimeArnParam). Read via SSM to avoid a cross-stack
    // export/import cycle — the web stack is constructed before the MCP stack
    // in bin/app.ts, but an explicit web.addDependency(mcp) there orders the
    // deploy so this parameter exists when runtime-config.json is written.
    // Surfaced to the frontend so the MCP console page can show the endpoint
    // and a copy-paste client config for this deployment (#1166).
    const mcpRuntimeArn =
      props.mcpEnabled === false
        ? undefined
        : ssm.StringParameter.valueForStringParameter(
            this,
            `${ssmPrefix}/mcp/runtime-arn`,
          );

    const uiDomainName = props.customDomain?.uiDomainName;
    const uiCertificateArn = props.customDomain?.uiCertificateArn;
    const apiDomainName = props.customDomain?.apiDomainName;

    const isPrivate = props.deploymentMode === "private";
    if (isPrivate && !props.privateFrontDoor) {
      throw new Error(
        "deployment_mode=private requires privateFrontDoor (the network stack's private front door).",
      );
    }
    // Prefer the custom API domain when configured; otherwise the direct
    // API endpoint. Undefined when neither is set — buildRuntimeConfig omits it.
    // Private mode: the API sits behind the ALB at /api/ on the UI origin.
    const apiEndpoint =
      props.privateFrontDoor && isPrivate
        ? `https://${props.privateFrontDoor.config.uiDomainName}/api/`
        : apiDomainName
          ? `https://${apiDomainName}`
          : props.apiEndpoint;

    const runtimeConfig = buildRuntimeConfig({
      region: this.region,
      stage: this.envName,
      authority,
      clientId,
      groupClaim,
      scope: authScope,
      apiEndpoint,
      serveRuntimeArn: props.serveRuntimeArn,
      mcpRuntimeArn,
      // Private mode: the ALB forwards /agentcore/* to AgentCore (#1769).
      ...(isPrivate && { agentcoreBaseUrl: PRIVATE_AGENTCORE_PATH }),
      version: readRepoVersion(),
      evaluatePanel: props.evaluatePanel,
    });

    // The origin the browser is served from. Cognito callbacks (and, in public
    // mode, the API's CORS origin) are patched to match.
    const siteUrl =
      isPrivate && props.privateFrontDoor
        ? this.addPrivateUI(props, props.privateFrontDoor, runtimeConfig, {
            cognitoDomainPrefix,
          })
        : this.addPublicUI(props, runtimeConfig, {
            cognitoDomainPrefix,
            uiDomainName,
            uiCertificateArn,
          });

    this.patchCallbacksAndCors(props, siteUrl, {
      userPoolId,
      clientId,
      isPrivate,
    });
  }

  private addPrivateUI(
    props: WebStackProps,
    frontDoor: NonNullable<WebStackProps["privateFrontDoor"]>,
    runtimeConfig: RuntimeConfig,
    opts: { cognitoDomainPrefix?: string },
  ): string {
    if (!props.apiRestApiId || !props.apiStageName) {
      throw new Error(
        "deployment_mode=private requires apiRestApiId and apiStageName for the /api/* rule.",
      );
    }
    const { config } = frontDoor;
    const privateUI = new PrivateUIConstruct(this, "PrivateUI", {
      network: frontDoor.network,
      vpc: frontDoor.vpc,
      uiDomainName: config.uiDomainName,
      uiCertificateArn: config.uiCertificateArn,
      ...(config.privateZoneId && { privateZoneId: config.privateZoneId }),
      wafEnabled: config.wafEnabled,
      restApiId: props.apiRestApiId,
      apiStageName: props.apiStageName,
      ...(props.websiteContentPath && {
        websiteContentPath: props.websiteContentPath,
      }),
      runtimeConfig,
      ...(props.contentSecurityPolicy && {
        contentSecurityPolicy: props.contentSecurityPolicy,
      }),
      ...(opts.cognitoDomainPrefix && {
        cognitoDomainPrefix: opts.cognitoDomainPrefix,
      }),
      // The outside probe checks the Context Manager's public URL stays closed.
      ...(props.serveRuntimeArn && {
        publicAgentCoreUrl: `https://bedrock-agentcore.${this.region}.amazonaws.com/runtimes/${uriEncodeArn(props.serveRuntimeArn)}/invocations?qualifier=DEFAULT`,
      }),
    });
    return privateUI.siteUrl;
  }

  private addPublicUI(
    props: WebStackProps,
    runtimeConfig: RuntimeConfig,
    opts: {
      cognitoDomainPrefix?: string;
      uiDomainName?: string;
      uiCertificateArn?: string;
    },
  ): string {
    const { cognitoDomainPrefix, uiDomainName, uiCertificateArn } = opts;
    // ── Resolve the CloudFront WebACL ARN ──────────────────────────
    // Prefer a caller-provided ARN. Otherwise, on the auto-create path, read
    // the ARN published by the us-east-1 EdgeWafStack from its SSM parameter.
    // The read is cross-region (CLOUDFRONT WebACLs live in us-east-1) so it
    // goes through a custom resource with an explicit region rather than a
    // CFN dynamic reference (which cannot cross regions).
    let resolvedWebAclId = props.webAclId;
    if (!resolvedWebAclId && props.autoWebAclParam) {
      const { name, region } = props.autoWebAclParam;
      const webAclReader = new cr.AwsCustomResource(
        this,
        "ReadCloudFrontWebAcl",
        {
          installLatestAwsSdk: false,
          onUpdate: {
            service: "SSM",
            action: "getParameter",
            parameters: { Name: name },
            region,
            physicalResourceId: cr.PhysicalResourceId.of(`cf-web-acl-${name}`),
          },
          policy: cr.AwsCustomResourcePolicy.fromStatements([
            new iam.PolicyStatement({
              actions: ["ssm:GetParameter"],
              resources: [
                `arn:aws:ssm:${region}:${this.account}:parameter${name}`,
              ],
            }),
          ]),
        },
      );
      resolvedWebAclId = webAclReader.getResponseField("Parameter.Value");
    }

    const publicUI = new PublicUIConstruct(this, "PublicUI", {
      websiteContentPath: props.websiteContentPath,
      runtimeConfig,
      webAclId: resolvedWebAclId,
      ...(cognitoDomainPrefix && { cognitoDomainPrefix }),
      ...(props.contentSecurityPolicy && {
        contentSecurityPolicy: props.contentSecurityPolicy,
      }),
      ...(uiDomainName &&
        uiCertificateArn && { uiDomainName, uiCertificateArn }),
      // Optional Lambda@Edge viewer-request authorizer, from context
      // `edge_auth_version_arn` (the versioned ARN output by the
      // cloudfront-oidc-auth stack). Omitted → distribution stays ungated.
      ...(() => {
        const arn = this.node.tryGetContext("edge_auth_version_arn") as
          | string
          | undefined;
        return arn ? { edgeAuthVersionArn: arn } : {};
      })(),
    });

    // The origin the browser is actually served from — the custom UI domain
    // when configured, otherwise the generated CloudFront domain (only known
    // at deploy time). Cognito callbacks are patched to match.
    const siteUrl = uiDomainName
      ? `https://${uiDomainName}`
      : `https://${publicUI.distribution.distributionDomainName}`;

    // Optional: create Route53 alias records (A + AAAA) → CloudFront when a
    // hosted zone is provided. Uses L1 CfnRecordSet so only the zone id is
    // needed (no zone-name lookup). Z2FDTNDATAQYW2 is CloudFront's fixed alias
    // hosted-zone id. When omitted, DNS is managed externally.
    const hostedZoneId = props.customDomain?.hostedZoneId;
    if (hostedZoneId && uiDomainName) {
      for (const recordType of ["A", "AAAA"] as const) {
        new route53.CfnRecordSet(this, `UiAlias${recordType}`, {
          hostedZoneId,
          name: `${uiDomainName}.`,
          type: recordType,
          aliasTarget: {
            dnsName: publicUI.distribution.distributionDomainName,
            hostedZoneId: "Z2FDTNDATAQYW2",
            evaluateTargetHealth: false,
          },
        });
      }
    } else if (uiDomainName) {
      // No zone here: whoever owns the domain's DNS points it at this name.
      new cdk.CfnOutput(this, "UiDomainDnsTarget", {
        value: publicUI.distribution.distributionDomainName,
        description: `CNAME target for ${uiDomainName}`,
      });
    }
    return siteUrl;
  }

  /** Point Cognito callbacks and (public mode) the API's CORS origin at the site. */
  private patchCallbacksAndCors(
    props: WebStackProps,
    siteUrl: string,
    opts: { userPoolId: string; clientId: string; isPrivate: boolean },
  ): void {
    const { userPoolId, clientId } = opts;

    // ── Patch Cognito callback URLs ────────────────────────────────
    // Uses raw AWS API values (not CDK enums) because AwsCustomResource
    // calls the Cognito API directly. updateUserPoolClient is a full
    // replacement — all parameters must match the auth stack's addClient()
    // config or they will be reset to defaults.
    // Mapping: authFlows.userSrp → ALLOW_USER_SRP_AUTH,
    //          (implicit)        → ALLOW_REFRESH_TOKEN_AUTH,
    //          OAuthScope.OPENID → "openid", etc.
    if (props.isCognitoMode) {
      new cr.AwsCustomResource(this, "UpdateCognitoCallbacks", {
        installLatestAwsSdk: false,
        onUpdate: {
          service: "CognitoIdentityServiceProvider",
          action: "updateUserPoolClient",
          parameters: {
            UserPoolId: userPoolId,
            ClientId: clientId,
            CallbackURLs: [
              `${siteUrl}/authenticate/`,
              ...(this.envName === "dev"
                ? ["http://localhost:5173/authenticate/"]
                : []),
            ],
            LogoutURLs: [`${siteUrl}/`],
            ExplicitAuthFlows: [
              "ALLOW_USER_SRP_AUTH",
              "ALLOW_REFRESH_TOKEN_AUTH",
              // Must mirror idp-authentication-stack.ts addClient() authFlows.
              // updateUserPoolClient is a full replacement, so omitting this
              // in dev silently strips ALLOW_USER_PASSWORD_AUTH (added there
              // for integ-test/CLI sign-in) after this custom resource runs.
              ...(this.envName === "dev" ? ["ALLOW_USER_PASSWORD_AUTH"] : []),
            ],
            AllowedOAuthFlows: ["code"],
            AllowedOAuthScopes: ["email", "openid", "profile"],
            // Must mirror idp-authentication-stack.ts addClient()
            // supportedIdentityProviders. A hardcoded ["COGNITO"] here removed
            // every SAML/OIDC provider from the web client. The names are also
            // what makes this patch run again when a provider is added.
            SupportedIdentityProviders: [
              "COGNITO",
              ...(props.federatedIdentityProviderNames ?? []),
            ],
            AllowedOAuthFlowsUserPoolClient: true,
            // Must mirror idp-authentication-stack.ts addClient(). This is a
            // full replacement, so omitting it would reset the client to the
            // API default (LEGACY), re-enabling user-existence error leakage.
            PreventUserExistenceErrors: "ENABLED",
          },
          physicalResourceId: cr.PhysicalResourceId.of(
            `cognito-callbacks-${clientId}`,
          ),
        },
        policy: cr.AwsCustomResourcePolicy.fromStatements([
          new iam.PolicyStatement({
            actions: ["cognito-idp:UpdateUserPoolClient"],
            resources: [
              `arn:aws:cognito-idp:${this.region}:${this.account}:userpool/${userPoolId}`,
            ],
          }),
        ]),
      });
    }

    // ── Patch API Gateway CORS origin ──────────────────────────────
    // Private mode: the UI and the API share the ALB origin, which the API
    // stack already allows, so there is nothing to patch.
    if (props.apiRestApiId && props.apiStageName && !opts.isPrivate) {
      // putGatewayResponse replaces a response's parameters whole, so the
      // patch carries the security headers the API stack gives them too.
      const corsHeaders = {
        "gatewayresponse.header.Access-Control-Allow-Origin": `'${siteUrl}'`,
        "gatewayresponse.header.Access-Control-Expose-Headers":
          "'x-amzn-ErrorType'",
        ...headerMappings("gatewayresponse.header.", API_SECURITY_HEADERS),
      };

      const apiArn = `arn:aws:apigateway:${this.region}::/restapis/${props.apiRestApiId}`;

      // Update 4XX gateway response
      new cr.AwsCustomResource(this, "UpdateApiCors4XX", {
        installLatestAwsSdk: false,
        onUpdate: {
          service: "APIGateway",
          action: "putGatewayResponse",
          parameters: {
            restApiId: props.apiRestApiId,
            responseType: "DEFAULT_4XX",
            responseParameters: corsHeaders,
          },
          physicalResourceId: cr.PhysicalResourceId.of(
            `api-cors-4xx-${props.apiRestApiId}`,
          ),
        },
        policy: cr.AwsCustomResourcePolicy.fromStatements([
          new iam.PolicyStatement({
            actions: ["apigateway:PUT", "apigateway:PATCH", "apigateway:POST"],
            resources: [`${apiArn}/*`],
          }),
        ]),
      });

      // Update 5XX gateway response
      new cr.AwsCustomResource(this, "UpdateApiCors5XX", {
        installLatestAwsSdk: false,
        onUpdate: {
          service: "APIGateway",
          action: "putGatewayResponse",
          parameters: {
            restApiId: props.apiRestApiId,
            responseType: "DEFAULT_5XX",
            responseParameters: corsHeaders,
          },
          physicalResourceId: cr.PhysicalResourceId.of(
            `api-cors-5xx-${props.apiRestApiId}`,
          ),
        },
        policy: cr.AwsCustomResourcePolicy.fromStatements([
          new iam.PolicyStatement({
            actions: ["apigateway:PUT", "apigateway:PATCH", "apigateway:POST"],
            resources: [`${apiArn}/*`],
          }),
        ]),
      });

      // Trigger API redeployment so the CORS changes take effect
      new cr.AwsCustomResource(this, "RedeployApi", {
        installLatestAwsSdk: false,
        onUpdate: {
          service: "APIGateway",
          action: "createDeployment",
          parameters: {
            restApiId: props.apiRestApiId,
            stageName: props.apiStageName,
            description: "Auto-redeploy after CORS origin update",
          },
          physicalResourceId: cr.PhysicalResourceId.of(
            `api-redeploy-${Date.now()}`,
          ),
        },
        policy: cr.AwsCustomResourcePolicy.fromStatements([
          new iam.PolicyStatement({
            actions: ["apigateway:POST"],
            resources: [`${apiArn}/*`],
          }),
        ]),
      });
    }
  }
}
