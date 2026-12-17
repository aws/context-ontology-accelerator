// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { Template, Match } from "aws-cdk-lib/assertions";
import { IdpAuthenticationStack, WebStack } from "../../lib/stacks/foundation";
import {
  readRepoVersion,
  buildRuntimeConfig,
  evaluatePanelEnabled,
} from "../../lib/stacks/foundation/web-stack";
import {
  API_SECURITY_HEADERS,
  DEFAULT_RESOURCE_PREFIX,
} from "../../lib/constants";
import { IdpType, IdpAuthenticationStackProps } from "../../lib/types";

const BASE_PROPS = {
  isCognitoMode: true,
};

/**
 * updateUserPoolClient fully replaces the client's auth flows, so the UpdateCognitoCallbacks
 * list must mirror idp-authentication-stack.ts's addClient() config.
 */
describe("WebStack (Cognito ExplicitAuthFlows parity)", () => {
  /**
   * The custom resource's `parameters` are serialized as either:
   * - a plain JSON **string** — when `siteUrl` has no runtime token (e.g. a
   *   static custom domain), CDK can fully resolve the value at synth time; or
   * - an `Fn::Join` of string literals + intrinsics (e.g. `Fn::GetAtt` for the
   *   generated CloudFront domain) — when `siteUrl` depends on a token only
   *   known at deploy time.
   * Neither is safe to `JSON.parse` unconditionally (the Fn::Join form isn't
   * JSON), so normalize both into a searchable string: pass the plain string
   * through as-is, or concatenate only the literal parts of an Fn::Join
   * (skipping intrinsic objects like Fn::GetAtt).
   */
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  function joinedCallLiterals(customResource: any): string {
    const call = (customResource.Properties.Update ??
      customResource.Properties.Create) as
      | string
      | { "Fn::Join"?: [string, unknown[]] };
    if (typeof call === "string") return call;
    const parts = call["Fn::Join"]?.[1] ?? [];
    return parts.filter((p): p is string => typeof p === "string").join("");
  }

  test("the API CORS patch lets a browser read x-amzn-ErrorType on DEFAULT_4XX and DEFAULT_5XX", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebCors", {
        ...BASE_PROPS,
        apiRestApiId: "abc123",
        apiStageName: "prod",
      }),
    );
    const patches = Object.values(template.findResources("Custom::AWS"))
      .map(joinedCallLiterals)
      .filter((call) => call.includes("putGatewayResponse"));
    expect(patches).toHaveLength(2);
    for (const call of patches)
      expect(call).toContain(
        '"gatewayresponse.header.Access-Control-Expose-Headers":"\'x-amzn-ErrorType\'"',
      );
  });

  test("dev: UpdateCognitoCallbacks includes ALLOW_USER_PASSWORD_AUTH", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebDev", BASE_PROPS),
    );

    const customResource = Object.values(
      template.findResources("Custom::AWS"),
    )[0];
    const literals = joinedCallLiterals(customResource);
    expect(literals).toContain(
      '"ExplicitAuthFlows":["ALLOW_USER_SRP_AUTH","ALLOW_REFRESH_TOKEN_AUTH","ALLOW_USER_PASSWORD_AUTH"]',
    );
  });

  test("prod: UpdateCognitoCallbacks does NOT include ALLOW_USER_PASSWORD_AUTH", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "prod" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebProd", BASE_PROPS),
    );

    const customResource = Object.values(
      template.findResources("Custom::AWS"),
    )[0];
    const literals = joinedCallLiterals(customResource);
    expect(literals).toContain(
      '"ExplicitAuthFlows":["ALLOW_USER_SRP_AUTH","ALLOW_REFRESH_TOKEN_AUTH"]',
    );
    expect(literals).not.toContain("ALLOW_USER_PASSWORD_AUTH");
  });

  test("customDomain still patches Cognito callbacks with the custom UI domain (auth flows unaffected)", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebCustomDomain", {
        ...BASE_PROPS,
        customDomain: {
          uiDomainName: "app.example.com",
          uiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/ui-cert",
          apiDomainName: "api.example.com",
          apiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/api-cert",
          hostedZoneId: "Z123456ABCDEFG",
        },
      }),
    );

    const customResource = Object.values(
      template.findResources("Custom::AWS"),
    )[0];
    const literals = joinedCallLiterals(customResource);
    expect(literals).toContain("https://app.example.com/authenticate/");
    expect(literals).toContain(
      '"ExplicitAuthFlows":["ALLOW_USER_SRP_AUTH","ALLOW_REFRESH_TOKEN_AUTH","ALLOW_USER_PASSWORD_AUTH"]',
    );
  });

  test("customDomain without a hosted zone serves the domain and creates no DNS records", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "prod" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebExternalDns", {
        ...BASE_PROPS,
        customDomain: {
          uiDomainName: "app.example.com",
          uiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/ui-cert",
          apiDomainName: "api.example.com",
          apiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/api-cert",
        },
      }),
    );
    template.resourceCountIs("AWS::Route53::RecordSet", 0);
    template.hasOutput("UiDomainDnsTarget", {
      Value: {
        "Fn::GetAtt": [Match.anyValue(), "DomainName"],
      },
    });
    template.hasResourceProperties("AWS::CloudFront::Distribution", {
      DistributionConfig: Match.objectLike({
        Aliases: ["app.example.com"],
        ViewerCertificate: Match.objectLike({
          AcmCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/ui-cert",
        }),
      }),
    });
  });
  test("customDomain with a hosted zone creates the A and AAAA aliases in it", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "prod" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebZoneDns", {
        ...BASE_PROPS,
        customDomain: {
          uiDomainName: "app.example.com",
          uiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/ui-cert",
          apiDomainName: "api.example.com",
          apiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/api-cert",
          hostedZoneId: "Z123456ABCDEFG",
        },
      }),
    );
    template.resourceCountIs("AWS::Route53::RecordSet", 2);
    expect(Object.keys(template.findOutputs("UiDomainDnsTarget"))).toHaveLength(
      0,
    );
    for (const type of ["A", "AAAA"]) {
      template.hasResourceProperties("AWS::Route53::RecordSet", {
        HostedZoneId: "Z123456ABCDEFG",
        Name: "app.example.com.",
        Type: type,
      });
    }
  });

  // The same full-replacement problem, for SupportedIdentityProviders: a
  // hardcoded ["COGNITO"] removed the SAML/OIDC providers the auth stack adds,
  // so the hosted login page lost its "sign in with your company" button.
  test("Cognito-only: UpdateCognitoCallbacks sends just COGNITO", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebCognitoOnly", BASE_PROPS),
    );

    const literals = joinedCallLiterals(
      Object.values(template.findResources("Custom::AWS"))[0],
    );
    expect(literals).toContain('"SupportedIdentityProviders":["COGNITO"]');
  });

  test("federated: UpdateCognitoCallbacks keeps the SAML and OIDC providers", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebFederated", {
        ...BASE_PROPS,
        federatedIdentityProviderNames: ["EnterpriseIdP", "PartnerOidc"],
      }),
    );

    const literals = joinedCallLiterals(
      Object.values(template.findResources("Custom::AWS"))[0],
    );
    expect(literals).toContain(
      '"SupportedIdentityProviders":["COGNITO","EnterpriseIdP","PartnerOidc"]',
    );
  });

  test("the patch sends the same providers the auth stack gives the web client", () => {
    const authProps: IdpAuthenticationStackProps = {
      idpType: IdpType.SAML,
      samlProviders: [
        {
          name: "EnterpriseIdP",
          metadata: cognito.UserPoolIdentityProviderSamlMetadata.url(
            "https://idp.example.com/saml/metadata",
          ),
          userPool: undefined as any, // filled by the auth stack
        },
      ],
      oidcProviders: [
        {
          name: "PartnerOidc",
          clientId: "partner-client",
          clientSecret: "partner-secret",
          issuerUrl: "https://partner.example.com",
          userPool: undefined as any, // filled by the auth stack
        },
      ],
    };
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const authStack = new IdpAuthenticationStack(
      app,
      "TestAuthParity",
      authProps,
    );
    // Wired exactly as bin/app.ts does it.
    const webStack = new WebStack(app, "TestWebParity", {
      ...BASE_PROPS,
      federatedIdentityProviderNames:
        IdpAuthenticationStack.federatedProviderNames(authProps),
    });
    const auth = Template.fromStack(authStack);
    const web = Template.fromStack(webStack);

    const webClient = Object.values(
      auth.findResources("AWS::Cognito::UserPoolClient", {
        Properties: { ClientName: `${DEFAULT_RESOURCE_PREFIX}-dev-client` },
      }),
    )[0];
    const declared: string[] = webClient.Properties.SupportedIdentityProviders;
    expect(declared).toEqual(["COGNITO", "EnterpriseIdP", "PartnerOidc"]);

    const literals = joinedCallLiterals(
      Object.values(web.findResources("Custom::AWS"))[0],
    );
    expect(literals).toContain(
      `"SupportedIdentityProviders":${JSON.stringify(declared)}`,
    );
  });
});

describe("WebStack CloudFront WAF WebACL", () => {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  function crCall(cr: any): string {
    const call = cr.Properties.Update ?? cr.Properties.Create;
    return typeof call === "string" ? call : "";
  }

  test("uses a provided CloudFront WebACL ARN directly (no SSM reader)", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const arn = "arn:aws:wafv2:us-east-1:123456789012:global/webacl/byo-cf/def";
    const template = Template.fromStack(
      new WebStack(app, "TestWebByoWaf", { ...BASE_PROPS, webAclId: arn }),
    );

    template.hasResourceProperties("AWS::CloudFront::Distribution", {
      DistributionConfig: Match.objectLike({ WebACLId: arn }),
    });
    // No custom resource performs an SSM getParameter on the BYO path.
    const readers = Object.values(template.findResources("Custom::AWS")).filter(
      (cr) => crCall(cr).includes("getParameter"),
    );
    expect(readers).toHaveLength(0);
  });

  test("auto-create path reads the WebACL ARN from us-east-1 SSM via a custom resource", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebAutoWaf", {
        ...BASE_PROPS,
        autoWebAclParam: {
          name: "/coa/edge/cloudfront-web-acl-arn",
          region: "us-east-1",
        },
      }),
    );

    const readers = Object.values(template.findResources("Custom::AWS")).filter(
      (cr) => {
        const call = crCall(cr);
        return (
          call.includes("getParameter") &&
          call.includes("/coa/edge/cloudfront-web-acl-arn") &&
          call.includes("us-east-1")
        );
      },
    );
    expect(readers).toHaveLength(1);
  });
});

describe("WebStack API gateway-response patch", () => {
  test("carries every security header of the API's 4XX and 5XX, which putGatewayResponse would otherwise drop", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebApiPatch", {
        ...BASE_PROPS,
        apiRestApiId: "abc123",
        apiStageName: "prod",
      }),
    );
    const patches = Object.entries(template.findResources("Custom::AWS"))
      .filter(([id]) => /UpdateApiCors[45]XX/.test(id))
      .map(([, resource]) => JSON.stringify(resource.Properties));
    expect(patches).toHaveLength(2);
    for (const patch of patches)
      for (const [name, value] of Object.entries(API_SECURITY_HEADERS))
        expect(patch).toContain(
          `gatewayresponse.header.${name}\\":\\"'${value}'`,
        );
  });
});

describe("readRepoVersion (VERSION → runtime-config)", () => {
  test("returns the trimmed, bare-semver contents of the repo-root VERSION file", () => {
    // Independently resolve the monorepo root (dir containing pnpm-workspace.yaml)
    // so the test does not hardcode a version that VERSION bumps will break.
    let dir = __dirname;
    while (!fs.existsSync(path.join(dir, "pnpm-workspace.yaml"))) {
      const parent = path.dirname(dir);
      if (parent === dir) throw new Error("monorepo root not found");
      dir = parent;
    }
    const expected = fs.readFileSync(path.join(dir, "VERSION"), "utf-8").trim();

    const version = readRepoVersion();
    expect(version).toBe(expected);
    // The value is interpolated into the UI badge as `v{version}`, so it must
    // be a bare semver (no leading "v", no stray whitespace).
    expect(version).toMatch(/^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/);
  });

  test("returns undefined when the VERSION file is missing (deploy is never blocked)", () => {
    const missing = path.join(
      fs.mkdtempSync(path.join(os.tmpdir(), "ver-")),
      "VERSION",
    );
    expect(readRepoVersion(missing)).toBeUndefined();
  });

  test("returns undefined for an empty or whitespace-only VERSION file", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ver-"));
    const empty = path.join(dir, "VERSION");
    fs.writeFileSync(empty, "   \n\t ");
    expect(readRepoVersion(empty)).toBeUndefined();
  });
});

describe("buildRuntimeConfig (version include/omit)", () => {
  const base = {
    region: "us-east-1",
    stage: "dev",
    authority: "https://issuer",
    clientId: "abc",
  };

  test("includes version when provided", () => {
    expect(buildRuntimeConfig({ ...base, version: "0.2.3" })).toMatchObject({
      version: "0.2.3",
    });
  });

  test("omits the version key entirely when undefined", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("version");
  });

  test("omits the version key when empty", () => {
    expect(buildRuntimeConfig({ ...base, version: "" })).not.toHaveProperty(
      "version",
    );
  });

  test("omits apiEndpoint and serveRuntimeArn when not provided", () => {
    const cfg = buildRuntimeConfig(base);
    expect(cfg).not.toHaveProperty("apiEndpoint");
    expect(cfg).not.toHaveProperty("serveRuntimeArn");
  });

  test("includes groupClaim when provided", () => {
    expect(
      buildRuntimeConfig({ ...base, groupClaim: "okta_groups" }),
    ).toMatchObject({ groupClaim: "okta_groups" });
  });

  test("omits the groupClaim key when not provided or empty", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("groupClaim");
    expect(buildRuntimeConfig({ ...base, groupClaim: "" })).not.toHaveProperty(
      "groupClaim",
    );
  });

  test("includes scope when provided", () => {
    expect(
      buildRuntimeConfig({ ...base, scope: "openid email profile groups" }),
    ).toMatchObject({ scope: "openid email profile groups" });
  });

  test("omits the scope key when not provided or empty", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("scope");
    expect(buildRuntimeConfig({ ...base, scope: "" })).not.toHaveProperty(
      "scope",
    );
  });

  test("includes mcpRuntimeArn when provided", () => {
    expect(
      buildRuntimeConfig({ ...base, mcpRuntimeArn: "arn:aws:x:runtime/mcp" }),
    ).toMatchObject({ mcpRuntimeArn: "arn:aws:x:runtime/mcp" });
  });

  test("omits the mcpRuntimeArn key entirely when undefined", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("mcpRuntimeArn");
  });

  test("omits mcpRuntimeArn when empty", () => {
    expect(
      buildRuntimeConfig({ ...base, mcpRuntimeArn: "" }),
    ).not.toHaveProperty("mcpRuntimeArn");
  });
});

describe("WebStack runtime-config.json artifact (end-to-end)", () => {
  test("ships runtime-config.json carrying the repo VERSION", () => {
    // Resolve the repo VERSION independently (no hardcoded value).
    let dir = __dirname;
    while (!fs.existsSync(path.join(dir, "pnpm-workspace.yaml"))) {
      dir = path.dirname(dir);
    }
    const expected = fs.readFileSync(path.join(dir, "VERSION"), "utf-8").trim();

    // Synth to a temp outdir and read the actual deploy artifact the
    // BucketDeployment ships — the version lands in this asset, not the
    // CloudFormation template, so this is the only place to assert the full
    // WebStack → runtime-config.json path.
    const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "synth-"));
    const app = new cdk.App({
      outdir,
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    new WebStack(app, "TestWebArtifact", { isCognitoMode: true });
    app.synth();

    const configs: string[] = [];
    const walk = (d: string) => {
      for (const e of fs.readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name === "runtime-config.json")
          configs.push(fs.readFileSync(p, "utf-8"));
      }
    };
    walk(outdir);

    expect(configs.length).toBeGreaterThan(0);
    expect(configs.some((c) => c.includes(`"version":"${expected}"`))).toBe(
      true,
    );
  });

  test("reads the IdP group-claim name from the auth stack's parameter", () => {
    // groupClaim arrives via valueForStringParameter, which renders as a CFN
    // template Parameter whose Default is the SSM path — the resolved value is
    // a token at synth, so the wiring is asserted here. A rename on either side
    // fails here rather than silently dropping groups on the Profile page.
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebGroupClaimParam", { isCognitoMode: true }),
    );
    const defaults = Object.values(template.toJSON().Parameters ?? {}).map(
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      (p: any) => p.Default,
    );
    expect(defaults).toContain(
      `/${DEFAULT_RESOURCE_PREFIX}/authentication-group-token-name`,
    );
  });

  test("reads the OAuth scope string from the auth stack's parameter", () => {
    // scope arrives via valueForStringParameter, rendered as a CFN template
    // Parameter whose Default is the SSM path. A rename on either side fails
    // here rather than silently requesting the wrong scopes at sign-in.
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebScopeParam", { isCognitoMode: true }),
    );
    const defaults = Object.values(template.toJSON().Parameters ?? {}).map(
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      (p: any) => p.Default,
    );
    expect(defaults).toContain(
      `/${DEFAULT_RESOURCE_PREFIX}/authentication-scopes`,
    );
  });
});

describe("WebStack (CSP hosted-UI origin)", () => {
  /** The synthesized CSP header value from the Response Headers Policy. */
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  function cspOf(template: Template): any {
    const policy = Object.values(
      template.findResources("AWS::CloudFront::ResponseHeadersPolicy"),
    )[0];
    return policy.Properties.ResponseHeadersPolicyConfig.SecurityHeadersConfig
      .ContentSecurityPolicy.ContentSecurityPolicy;
  }

  test("the CSP is an Fn::Join carrying the hosted-UI host, resolved from SSM", () => {
    // End-to-end for the fix: the prefix arrives as a CFN dynamic reference, so
    // the header cannot be a plain string — it must be a Join whose literal parts
    // include the hosted-UI suffix around the resolved prefix. A plain string here
    // would mean the origin was dropped at synth, which is the bug.
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "prod" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebCsp", { isCognitoMode: true }),
    );

    const csp = cspOf(template);
    expect(typeof csp).not.toBe("string");
    const literals: string[] = (csp["Fn::Join"][1] as unknown[]).filter(
      (p): p is string => typeof p === "string",
    );
    const joined = literals.join("");
    expect(joined).toContain(`.auth.`);
    expect(joined).toContain(`.amazoncognito.com`);
    // Both directives, not just connect-src: silent renew uses an iframe.
    expect(joined).toContain("connect-src");
    expect(joined).toContain("frame-src");
    // The exact prefix, never a wildcard host.
    expect(joined).not.toContain("*.auth.");
  });

  test("reads the hosted-UI prefix from the auth stack's parameter", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "prod" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebCspParam", { isCognitoMode: true }),
    );

    // `valueForStringParameter` renders as a CFN template Parameter of type
    // AWS::SSM::Parameter::Value<String> whose Default is the path, with the CSP
    // holding only a Ref to it — so the path is asserted here, not in the header.
    // A rename on either side fails here rather than at sign-in time.
    const parameters = template.toJSON().Parameters ?? {};
    const defaults = Object.values(parameters).map(
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      (p: any) => p.Default,
    );
    expect(defaults).toContain(
      `/${DEFAULT_RESOURCE_PREFIX}/cognito-domain-prefix`,
    );

    // And the CSP really does Ref that parameter, rather than inlining a literal.
    const referenced = Object.entries(parameters)
      .filter(
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        ([, p]: [string, any]) =>
          p.Default === `/${DEFAULT_RESOURCE_PREFIX}/cognito-domain-prefix`,
      )
      .map(([logicalId]) => logicalId);
    expect(referenced.length).toBe(1);
    expect(JSON.stringify(cspOf(template))).toContain(referenced[0]);
  });

  test("direct-OIDC mode neither reads the parameter nor widens the CSP", () => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "prod" },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebCspOidc", { isCognitoMode: false }),
    );

    const csp = JSON.stringify(cspOf(template));
    expect(csp).not.toContain("cognito-domain-prefix");
    expect(csp).not.toContain("amazoncognito.com");
  });

  test("the content_security_policy context key replaces the derived policy", () => {
    const custom = "default-src 'none'; script-src 'self'";
    const app = new cdk.App({
      context: {
        resource_prefix: DEFAULT_RESOURCE_PREFIX,
        env: "prod",
      },
    });
    const template = Template.fromStack(
      new WebStack(app, "TestWebCspOverride", {
        isCognitoMode: true,
        contentSecurityPolicy: custom,
      }),
    );

    expect(cspOf(template)).toBe(custom);
  });
});

/** The Evaluate tab is gone from coa-dev in this update. */
describe("the committed example context", () => {
  test("writes no evaluatePanel into the web runtime-config", () => {
    const context = JSON.parse(
      fs.readFileSync(
        path.join(__dirname, "..", "..", "contexts", "example.json"),
        "utf8",
      ),
    );
    const app = new cdk.App({ context });
    expect(
      buildRuntimeConfig({
        region: "us-west-2",
        stage: "dev",
        authority: "https://issuer",
        clientId: "abc",
        evaluatePanel: evaluatePanelEnabled(app),
      }),
    ).not.toHaveProperty("evaluatePanel");
  });
});

describe("buildRuntimeConfig (evaluatePanel include/omit)", () => {
  const base = {
    region: "us-east-1",
    stage: "dev",
    authority: "https://issuer",
    clientId: "abc",
  };
  type Args = Parameters<typeof buildRuntimeConfig>[0];

  test("writes evaluatePanel true when enabled", () => {
    expect(
      buildRuntimeConfig({ ...base, evaluatePanel: true } as Args),
    ).toMatchObject({ evaluatePanel: true });
  });

  test("omits the evaluatePanel key when not enabled", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("evaluatePanel");
    expect(
      buildRuntimeConfig({ ...base, evaluatePanel: false } as Args),
    ).not.toHaveProperty("evaluatePanel");
  });
});

// coa-dev runs without the MCP stack (playground off), so /mcp/runtime-arn never
// exists there. The web stack must not reference it then, or its deploy fails on the
// missing SSM parameter; with MCP (the default) it still reads it, as main reads it.
describe("WebStack and the MCP runtime ARN parameter", () => {
  const mcpParameterDefaults = (template: Template): string[] =>
    Object.values(template.toJSON().Parameters ?? {})
      .map((p) => String((p as { Default?: unknown }).Default ?? ""))
      .filter((d) => d.endsWith("/mcp/runtime-arn"));
  const synth = (id: string, mcpEnabled?: boolean): Template => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    const props: ConstructorParameters<typeof WebStack>[2] & {
      mcpEnabled?: boolean;
    } = {
      isCognitoMode: true,
      ...(mcpEnabled !== undefined && { mcpEnabled }),
    };
    return Template.fromStack(new WebStack(app, id, props));
  };

  test("reads /mcp/runtime-arn by default (the MCP stack exists)", () => {
    expect(mcpParameterDefaults(synth("TestWebMcpDefault"))).toHaveLength(1);
  });

  test("reads no /mcp/runtime-arn parameter when the MCP stack is off", () => {
    expect(mcpParameterDefaults(synth("TestWebMcpOff", false))).toEqual([]);
  });
});

describe("buildRuntimeConfig agentcoreBaseUrl (#1769)", () => {
  const base = {
    region: "us-east-1",
    stage: "dev",
    authority: "a",
    clientId: "c",
  };
  test("omits agentcoreBaseUrl unless set", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("agentcoreBaseUrl");
    expect(
      buildRuntimeConfig({ ...base, agentcoreBaseUrl: "/agentcore" }),
    ).toHaveProperty("agentcoreBaseUrl", "/agentcore");
  });
});

// Public mode is what every existing deployment runs. These pin the parts the
// private-mode change moved (addPublicUI / patchCallbacksAndCors) so a change
// to the public output fails here, not only in a manual diff against main.
describe("WebStack public mode shape (#1769 regression guard)", () => {
  const SERVE_ARN =
    "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/cm-abc";
  let template: Template;
  let json: string;
  let runtimeConfig: string;
  beforeAll(() => {
    const app = new cdk.App();
    new WebStack(app, "TestWebPublicShape", {
      ...BASE_PROPS,
      env: { account: "123456789012", region: "us-east-1" },
      apiEndpoint: "https://abc123.execute-api.us-east-1.amazonaws.com/prod/",
      apiRestApiId: "abc123",
      apiStageName: "prod",
      serveRuntimeArn: SERVE_ARN,
    });
    const dir = app.synth().directory;
    template = Template.fromJSON(
      JSON.parse(
        fs.readFileSync(
          path.join(dir, "TestWebPublicShape.template.json"),
          "utf8",
        ),
      ),
    );
    json = JSON.stringify(template.toJSON());
    runtimeConfig = fs
      .readdirSync(dir)
      .map((d) => path.join(dir, d, "runtime-config.json"))
      .filter((f) => fs.existsSync(f))
      .map((f) => fs.readFileSync(f, "utf8"))
      .join("");
  });

  it("serves the app from CloudFront and S3, with no load balancer", () => {
    template.resourceCountIs("AWS::CloudFront::Distribution", 1);
    template.resourceCountIs("AWS::ElasticLoadBalancingV2::LoadBalancer", 0);
    template.resourceCountIs("AWS::ElasticLoadBalancingV2::ListenerRule", 0);
    template.resourceCountIs("AWS::WAFv2::WebACL", 0);
  });

  it("patches the API's CORS origin and redeploys the stage", () => {
    for (const id of ["UpdateApiCors4XX", "UpdateApiCors5XX", "RedeployApi"]) {
      expect(json).toContain(id);
    }
  });

  it("points the Cognito callbacks at the CloudFront domain", () => {
    expect(json).toContain("UpdateCognitoCallbacks");
    expect(json).toMatch(/authenticate\//);
    expect(json).toMatch(/DomainName/);
  });

  it("allows the API and the public AgentCore host in the CSP", () => {
    // The policy holds tokens, so it renders as an Fn::Join; read its text.
    const policies = JSON.stringify(
      template.findResources("AWS::CloudFront::ResponseHeadersPolicy"),
    );
    expect(policies).toContain("connect-src 'self' https://");
    expect(policies).toContain(
      "https://bedrock-agentcore.us-east-1.amazonaws.com",
    );
    expect(policies).toContain("execute-api");
  });

  it("writes runtime-config with the API URL and no agentcoreBaseUrl", () => {
    expect(runtimeConfig).toContain(
      '"apiEndpoint":"https://abc123.execute-api.us-east-1.amazonaws.com/prod/"',
    );
    expect(runtimeConfig).toContain(`"serveRuntimeArn":"${SERVE_ARN}"`);
    expect(runtimeConfig).not.toContain("agentcoreBaseUrl");
  });
});

describe("WebStack deploymentMode (#1769)", () => {
  it("builds the public web app when deploymentMode is unset or public", () => {
    for (const deploymentMode of [undefined, "public" as const]) {
      const app = new cdk.App();
      const template = Template.fromStack(
        new WebStack(app, "TestWebPublic", { ...BASE_PROPS, deploymentMode }),
      );
      template.resourceCountIs("AWS::CloudFront::Distribution", 1);
    }
  });

  it("refuses private mode without the private front door inputs", () => {
    const app = new cdk.App();
    expect(
      () =>
        new WebStack(app, "TestWebPrivate", {
          ...BASE_PROPS,
          deploymentMode: "private",
        }),
    ).toThrow(/deployment_mode=private requires privateFrontDoor/);
  });
});
