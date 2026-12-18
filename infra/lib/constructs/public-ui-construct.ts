// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as s3deploy from "aws-cdk-lib/aws-s3-deployment";
import * as acm from "aws-cdk-lib/aws-certificatemanager";
import * as path from "path";
import { Construct } from "constructs";
import { SCLConstruct } from "./scl-construct";
import { AccessLogsBucket } from "./access-logs-bucket";
import { RuntimeConfig, RUNTIME_CONFIG_FILENAME } from "@coa/shared";
import { excludeFromBrandEnv } from "../utils/brand-env";

/**
 * Build the Content-Security-Policy for the SPA.
 *
 * The primary control is `script-src 'self'`, which blocks inline and
 * cross-origin script execution (the main XSS vector). `index.html` ships only
 * an external module script and Vite bundles its module-preload polyfill into
 * that chunk, so no inline scripts are needed.
 *
 * `connect-src`/`frame-src` are scoped to the app's real endpoints — API
 * and OIDC authority. The API URL is usually a cross-stack token at synth; its
 * origin is derived in CloudFormation so it is still allowlisted explicitly.
 * Only when no API endpoint is configured at all do we fall back to a
 * scheme-level `https:` so the app still functions. `frame-src`
 * includes the OIDC authority for silent-token-renew iframes.
 *
 * `style-src` retains `'unsafe-inline'` because Cloudscape/emotion inject
 * styles at runtime; this does not weaken script protection. Deployers can
 * supply a fully custom policy via `PublicUIConstructProps.contentSecurityPolicy`.
 *
 * @param cognitoDomainPrefix Cognito hosted-UI domain prefix, when the
 *   deployment provisions a user pool. Required for sign-in: see `cognitoHostedUiOrigin`.
 * @param sameOriginBackends Private mode (#1769): the API and AgentCore are
 *   served from the page's own origin, so `'self'` covers them and neither
 *   their origins nor the `https:` fallback are added.
 */
export function buildContentSecurityPolicy(
  runtimeConfig: RuntimeConfig,
  override?: string,
  cognitoDomainPrefix?: string,
  sameOriginBackends = false,
): string {
  if (override) return override;

  const originOf = (url?: string): string | undefined => {
    if (!url) return undefined;
    // A cross-stack value (e.g. the API Gateway URL from the api stack) is unresolved
    // at synth, so `new URL()` throws on it. Build the origin in CloudFormation
    // instead: `https://<host>/<stage>/` split on "/" puts the host at index 2.
    if (cdk.Token.isUnresolved(url)) {
      return `https://${cdk.Fn.select(2, cdk.Fn.split("/", url))}`;
    }
    try {
      return new URL(url).origin;
    } catch {
      return undefined;
    }
  };

  const apiOrigin = sameOriginBackends
    ? undefined
    : originOf(runtimeConfig.apiEndpoint);
  const authOrigin = originOf(runtimeConfig.authority);

  // AgentCore origin for SSE streaming (Playground fetches directly)
  const agentCoreOrigin =
    runtimeConfig.serveRuntimeArn && !sameOriginBackends
      ? `https://bedrock-agentcore.${runtimeConfig.region}.amazonaws.com`
      : undefined;

  // Cognito user-pool IdP endpoint. The browser OIDC flow always calls this
  // directly (discovery `/.well-known/openid-configuration`, JWKS, token), so
  // it MUST be in the allowlist. Derive it from `region` (always resolved)
  // rather than relying on `authority` — `authority` can be empty/unresolved
  // at synth, which silently drops the origin and blocks sign-in.
  const cognitoOrigin = runtimeConfig.region
    ? `https://cognito-idp.${runtimeConfig.region}.amazonaws.com`
    : undefined;

  // Cognito HOSTED-UI origin: a different host from `cognitoOrigin` above, and the one the
  // browser exchanges the authorization code at (`<prefix>.auth.<region>.amazoncognito.com`;
  // the issuer and JWKS stay on `cognito-idp`). Needed in connect-src (code exchange,
  // refresh revocation) and frame-src (`automaticSilentRenew` iframe). Interpolated
  // rather than parsed: the prefix is a CFN dynamic reference, so `new URL()` would throw.
  const cognitoHostedUiOrigin =
    cognitoDomainPrefix && runtimeConfig.region
      ? `https://${cognitoDomainPrefix}.auth.${runtimeConfig.region}.amazoncognito.com`
      : undefined;

  // S3 origins for the browser to S3 presigned PUT/GET used by OSI import/export. The OSI
  // bucket lives in a later service stack, so scope to the region's S3: both the
  // virtual-hosted host (boto3's default) and the path-style host.
  const s3Origins = runtimeConfig.region
    ? [
        `https://*.s3.${runtimeConfig.region}.amazonaws.com`,
        `https://s3.${runtimeConfig.region}.amazonaws.com`,
        // us-east-1 (and some boto3/botocore versions) presign S3 URLs against the legacy
        // global host `<bucket>.s3.amazonaws.com`, which matches neither regional form above.
        `https://*.s3.amazonaws.com`,
        `https://s3.amazonaws.com`,
      ]
    : [];

  const connect = new Set<string>(["'self'"]);
  const frame = new Set<string>(["'self'"]);
  for (const o of [
    apiOrigin,
    authOrigin,
    agentCoreOrigin,
    cognitoOrigin,
    cognitoHostedUiOrigin,
    ...s3Origins,
  ]) {
    if (o) connect.add(o);
  }
  if (authOrigin) frame.add(authOrigin); // OIDC silent-renew iframe
  if (cognitoOrigin) frame.add(cognitoOrigin); // OIDC iframe against the IdP
  if (cognitoHostedUiOrigin) frame.add(cognitoHostedUiOrigin); // silent-renew iframe

  // No API endpoint configured at all → permit scheme-level so the app still
  // works. A cross-stack (token) endpoint is resolved above and never lands here.
  if (!apiOrigin && !sameOriginBackends) {
    connect.add("https:");
  }

  // `default-src 'none'`: every fetch directive the SPA uses is declared
  // explicitly below, so the fallback only catches types it never loads
  // (media, manifest, …). `form-action 'none'`: the SPA never performs a
  // native form submission — forms are handled in JS and OIDC uses redirects,
  // not form_post. `base-uri 'none'`: index.html has no <base> element.
  return [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self' data:",
    `connect-src ${[...connect].join(" ")}`,
    `frame-src ${[...frame].join(" ")}`,
    "object-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
    "form-action 'none'",
    "upgrade-insecure-requests",
  ].join("; ");
}

export interface PublicUIConstructProps {
  /** Path to the built web-app assets directory */
  readonly websiteContentPath?: string;
  /** Runtime config to write as JSON to S3 */
  readonly runtimeConfig: RuntimeConfig;
  /** Optional WAF WebACL ARN to associate with the distribution */
  readonly webAclId?: string;
  /**
   * Optional override for the Content-Security-Policy header value. When
   * omitted, a policy is derived from `runtimeConfig` (script-src 'self' plus
   * connect/frame-src scoped to the API and OIDC authority origins).
   *
   * Wired from the `content_security_policy` CDK context key in `bin/app.ts`, so
   * an operator can extend the policy without patching this source.
   */
  readonly contentSecurityPolicy?: string;
  /**
   * Cognito hosted-UI domain prefix (`<prefix>.auth.<region>.amazoncognito.com`),
   * when the deployment provisions a user pool. Omitted for a direct-OIDC
   * deployment, which has no Cognito hosted UI. Feeds the CSP — without it the
   * browser blocks the OAuth token exchange and every sign-in fails.
   */
  readonly cognitoDomainPrefix?: string;
  /**
   * Custom domain alias for the distribution. When set with
   * {@link uiCertificateArn}, the distribution serves this domain and the
   * `TLS_V1_2_2021` minimum-protocol policy takes effect (the default
   * `*.cloudfront.net` certificate otherwise forces the policy to TLSv1).
   */
  readonly uiDomainName?: string;
  /** ACM certificate ARN for {@link uiDomainName}. MUST be in us-east-1. */
  readonly uiCertificateArn?: string;
  /**
   * Versioned ARN of a Lambda@Edge viewer-request authorizer to gate the
   * distribution (e.g. the cloudfront-oidc-auth function). When set, the
   * authorizer is associated with EVERY cache behavior as VIEWER_REQUEST so no
   * path reaches the origin unauthenticated, plus a caching-disabled `/__auth/*`
   * behavior for the authorizer's own login/callback/logout routes. Omit to
   * leave the distribution ungated. MUST be a function in us-east-1.
   */
  readonly edgeAuthVersionArn?: string;
}

export class PublicUIConstruct extends SCLConstruct {
  public readonly uiBucket: s3.Bucket;
  public readonly distribution: cloudfront.Distribution;

  constructor(scope: Construct, id: string, props: PublicUIConstructProps) {
    super(scope, id);

    // S3 bucket for static website assets — fully private, accessed only via CloudFront OAC
    const uiAccessLogs = new AccessLogsBucket(this, "UIAccessLogs", {
      nameSuffix: "ui-logs",
    });
    this.uiBucket = new s3.Bucket(this, "UIBucket", {
      bucketName: `${this.prefixed("ui-assets")}-${cdk.Stack.of(this).account}-${cdk.Stack.of(this).region}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      serverAccessLogsBucket: uiAccessLogs.bucket,
      serverAccessLogsPrefix: "ui-assets/",
      enforceSSL: true,
      versioned: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    const responseHeadersPolicy = new cloudfront.ResponseHeadersPolicy(
      this,
      "SecurityHeaders",
      {
        responseHeadersPolicyName: this.prefixed("security-headers"),
        securityHeadersBehavior: {
          strictTransportSecurity: {
            accessControlMaxAge: cdk.Duration.seconds(63072000), // 2 years
            includeSubdomains: true,
            preload: true,
            override: true,
          },
          contentTypeOptions: { override: true },
          frameOptions: {
            frameOption: cloudfront.HeadersFrameOption.DENY,
            override: true,
          },
          referrerPolicy: {
            referrerPolicy:
              cloudfront.HeadersReferrerPolicy.STRICT_ORIGIN_WHEN_CROSS_ORIGIN,
            override: true,
          },
          contentSecurityPolicy: {
            contentSecurityPolicy: buildContentSecurityPolicy(
              props.runtimeConfig,
              props.contentSecurityPolicy,
              props.cognitoDomainPrefix,
            ),
            override: true,
          },
        },
        customHeadersBehavior: {
          customHeaders: [
            {
              header: "Cache-Control",
              value: "no-store, max-age=0",
              override: false,
            },
          ],
        },
      },
    );

    const s3Origin = origins.S3BucketOrigin.withOriginAccessControl(
      this.uiBucket,
    );

    // Optional Lambda@Edge viewer-request authorizer (cloudfront-oidc-auth).
    // Attached to EVERY behavior below so no path reaches the origin without a
    // valid session — a behavior left ungated is an open door to the same
    // origin. Imported by versioned ARN (an edge association must reference a
    // specific version, never $LATEST). us-east-1 only, which this stack is.
    const edgeLambdas = props.edgeAuthVersionArn
      ? [
          {
            functionVersion: lambda.Version.fromVersionArn(
              this,
              "EdgeAuthorizer",
              props.edgeAuthVersionArn,
            ),
            eventType: cloudfront.LambdaEdgeEventType.VIEWER_REQUEST,
          },
        ]
      : undefined;

    const spaOriginRequest = new cloudfront.experimental.EdgeFunction(
      this,
      "SpaOriginRequest",
      {
        runtime: lambda.Runtime.NODEJS_24_X,
        handler: "index.handler",
        code: lambda.Code.fromAsset(
          path.join(__dirname, "../../lambda/spa-origin-request"),
        ),
        description: this.prefixed("spa-origin-request"),
      },
    );
    excludeFromBrandEnv(spaOriginRequest.lambda);
    const defaultEdgeLambdas = [
      ...(edgeLambdas ?? []),
      {
        functionVersion: spaOriginRequest.currentVersion,
        eventType: cloudfront.LambdaEdgeEventType.ORIGIN_REQUEST,
      },
    ];

    // Dedicated CloudFront access-log bucket. Legacy standard logging delivers
    // via a bucket ACL grant, so this bucket enables ACLs
    // (BUCKET_OWNER_PREFERRED) while still blocking all public access.
    const cfAccessLogs = new AccessLogsBucket(this, "CfAccessLogs", {
      nameSuffix: "cf-logs",
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_PREFERRED,
    });

    this.distribution = new cloudfront.Distribution(this, "Distribution", {
      comment: this.prefixed("web-distribution"),
      enableLogging: true,
      logBucket: cfAccessLogs.bucket,
      logFilePrefix: "cloudfront/",
      defaultBehavior: {
        origin: s3Origin,
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        cachePolicy: cloudfront.CachePolicy.CACHING_OPTIMIZED,
        responseHeadersPolicy,
        edgeLambdas: defaultEdgeLambdas,
      },
      additionalBehaviors: {
        // runtime-config.json must never be cached — it contains per-environment
        // API endpoints and auth settings that change between deploys.
        [RUNTIME_CONFIG_FILENAME]: {
          origin: s3Origin,
          viewerProtocolPolicy:
            cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
          cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
          responseHeadersPolicy,
          ...(edgeLambdas && { edgeLambdas }),
        },
        // The authorizer's own routes (login / callback / logout). Caching MUST
        // be disabled: each response carries a unique OAuth `state`, so a cached
        // one would hand a viewer someone else's login attempt. The function
        // answers these itself; the S3 origin behind them is never reached.
        ...(edgeLambdas && {
          "/__auth/*": {
            origin: s3Origin,
            viewerProtocolPolicy:
              cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
            responseHeadersPolicy,
            edgeLambdas,
          },
        }),
      },
      defaultRootObject: "index.html",
      minimumProtocolVersion: cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
      ...(props.webAclId && { webAclId: props.webAclId }),
      // Custom domain + ACM cert (us-east-1). Attaching a cert is what makes
      // minimumProtocolVersion (TLS_V1_2_2021) take effect — the default
      // CloudFront certificate forces the policy to TLSv1.
      ...(props.uiDomainName &&
        props.uiCertificateArn && {
          domainNames: [props.uiDomainName],
          certificate: acm.Certificate.fromCertificateArn(
            this,
            "UiCertificate",
            props.uiCertificateArn,
          ),
        }),
    });

    const sources: s3deploy.ISource[] = [
      s3deploy.Source.jsonData(RUNTIME_CONFIG_FILENAME, props.runtimeConfig),
    ];
    if (props.websiteContentPath) {
      sources.unshift(s3deploy.Source.asset(props.websiteContentPath));
    }

    new s3deploy.BucketDeployment(this, "DeployWebsite", {
      sources,
      destinationBucket: this.uiBucket,
      distribution: this.distribution,
      distributionPaths: ["/*"],
    });

    new cdk.CfnOutput(this, "DistributionDomainName", {
      value: this.distribution.distributionDomainName,
      description: "CloudFront distribution domain name",
    });

    new cdk.CfnOutput(this, "DistributionId", {
      value: this.distribution.distributionId,
      description: "CloudFront distribution ID",
    });

    new cdk.CfnOutput(this, "WebsiteURL", {
      value: `https://${this.distribution.distributionDomainName}`,
      description: "Website URL",
    });
  }
}
