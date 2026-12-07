// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as cognito from "aws-cdk-lib/aws-cognito";
import { Template, Match } from "aws-cdk-lib/assertions";
import { IdpAuthenticationStack } from "../../lib/stacks/foundation";
import { resolveOauthScopes } from "../../lib/stacks/foundation/idp-authentication-stack";
import { IdpType, IdpAuthenticationStackProps } from "../../lib/types";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
};

describe("resolveOauthScopes", () => {
  test("returns the standard scopes when no extras given", () => {
    expect(resolveOauthScopes()).toBe("openid email profile");
    expect(resolveOauthScopes([])).toBe("openid email profile");
  });

  test("appends extra scopes after the standard ones", () => {
    expect(resolveOauthScopes(["groups"])).toBe("openid email profile groups");
  });

  test("de-duplicates so a repeated standard scope is requested once", () => {
    expect(resolveOauthScopes(["openid", "groups"])).toBe(
      "openid email profile groups",
    );
  });

  test("trims whitespace and drops empty entries", () => {
    expect(resolveOauthScopes([" groups ", "", "  "])).toBe(
      "openid email profile groups",
    );
  });

  // extraScopes comes from the `${prefix}/config` SSM JSON, not a typed
  // caller, so a malformed value must fail synth with a clear message
  // instead of spreading into characters, throwing a bare TypeError, or
  // writing an untrusted string into the SSM parameter every sign-in sends
  // to the IdP (RFC 6749 scope-token: no spaces or quotes inside an entry).
  test("rejects a string instead of an array (would otherwise spread into characters)", () => {
    expect(() => resolveOauthScopes("groups")).toThrow(/must be an array of strings/);
  });

  test("rejects a number", () => {
    expect(() => resolveOauthScopes(42)).toThrow(/must be an array of strings/);
  });

  test("rejects a plain object", () => {
    expect(() => resolveOauthScopes({ groups: true })).toThrow(/must be an array of strings/);
  });

  test("rejects an array containing a non-string entry", () => {
    expect(() => resolveOauthScopes(["groups", 1])).toThrow(/must be an array of strings/);
  });

  test("rejects an entry with inner whitespace", () => {
    expect(() => resolveOauthScopes(["groups admin"])).toThrow(/not a valid OAuth scope token/);
  });

  test("rejects an entry containing a quote", () => {
    expect(() => resolveOauthScopes(['groups"'])).toThrow(/not a valid OAuth scope token/);
  });

  test("accepts scope-token characters RFC 6749 allows outside letters/digits", () => {
    expect(resolveOauthScopes(["custom.scope-1:read"])).toBe(
      "openid email profile custom.scope-1:read",
    );
  });
});

describe("IdpAuthenticationStack (Cognito)", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    template = Template.fromStack(new IdpAuthenticationStack(app, "TestAuth"));
  });

  test("creates Cognito User Pool", () => {
    template.hasResourceProperties("AWS::Cognito::UserPool", {
      UserPoolName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-user-pool`,
      AdminCreateUserConfig: { AllowAdminCreateUserOnly: true },
      Policies: { PasswordPolicy: { MinimumLength: 12 } },
    });
  });

  test("creates User Pool Client with OAuth and default refresh token", () => {
    template.hasResourceProperties("AWS::Cognito::UserPoolClient", {
      AllowedOAuthFlows: ["code"],
      AllowedOAuthScopes: ["openid", "email", "profile"],
      RefreshTokenValidity: 720,
      TokenValidityUnits: Match.objectLike({ RefreshToken: "minutes" }),
    });
  });

  test("creates SSM params including userpool-id", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/userpool-id`,
    });
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/userpool-client-id`,
    });
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/issuer`,
    });
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/authentication-group-token-name`,
    });
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/authentication-scopes`,
      Value: "openid email profile",
    });
  });

  test("does not create Secrets Manager secret", () => {
    template.resourceCountIs("AWS::SecretsManager::Secret", 0);
  });

  test("an email change waits for verification before it takes effect", () => {
    // Grants are looked up by the token's email claim, so a user must not be
    // able to move their email to an address they have not verified.
    template.hasResourceProperties("AWS::Cognito::UserPool", {
      UserAttributeUpdateSettings: {
        AttributesRequireVerificationBeforeUpdate: ["email"],
      },
      // Keeping the original value requires Cognito to send the
      // verification message for the new one.
      AutoVerifiedAttributes: ["email"],
    });
  });

  test("keeps the sign-in settings that would replace an existing pool", () => {
    // UsernameAttributes cannot change on a live pool; the hardening above
    // must be an in-place update that keeps every existing user.
    template.hasResourceProperties("AWS::Cognito::UserPool", {
      UsernameAttributes: ["email"],
    });
  });

  test("app clients keep default write access so federated sign-in can update mapped email", () => {
    const clients = template.findResources("AWS::Cognito::UserPoolClient");
    expect(Object.keys(clients)).toHaveLength(2);
    for (const client of Object.values(clients)) {
      expect(client.Properties.WriteAttributes).toBeUndefined();
    }
  });
});

describe("IdpAuthenticationStack (OIDC)", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    template = Template.fromStack(
      new IdpAuthenticationStack(app, "TestAuthOidc", {
        idpType: IdpType.OIDC,
        oidcSettings: {
          issuerUrl: "https://dev-123.okta.com/oauth2/default",
          clientId: "0oa1bcdef",
          groupClaim: "groups",
        },
      }),
    );
  });

  test("does NOT create Cognito User Pool", () => {
    template.resourceCountIs("AWS::Cognito::UserPool", 0);
    template.resourceCountIs("AWS::Cognito::UserPoolClient", 0);
  });

  test("stores external issuer in SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/issuer`,
      Value: "https://dev-123.okta.com/oauth2/default",
    });
  });

  test("stores external clientId in SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/userpool-client-id`,
      Value: "0oa1bcdef",
    });
  });

  test("stores external clientId as the MCP client ID in SSM", () => {
    // External OIDC reuses one client ID for both web and MCP flows (see
    // idp-authentication-stack.ts). serve-stack.ts and mcp-stack.ts both
    // read /mcp-client-id unconditionally, regardless of idpType — this
    // parameter must exist on every path or their SSM lookup 404s at
    // deploy time (`Unable to fetch parameters [/mcp-client-id] ...`).
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/mcp-client-id`,
      Value: "0oa1bcdef",
    });
  });

  test("stores group claim in SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/authentication-group-token-name`,
      Value: "groups",
    });
  });

  test("stores the standard OAuth scopes in SSM when no extras configured", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/authentication-scopes`,
      Value: "openid email profile",
    });
  });
});

describe("IdpAuthenticationStack (OIDC with extraScopes)", () => {
  test("appends extraScopes to the standard scopes in SSM", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "OidcExtraScopes", {
        idpType: IdpType.OIDC,
        oidcSettings: {
          issuerUrl: "https://dev-123.okta.com/oauth2/default",
          clientId: "0oa1bcdef",
          extraScopes: ["groups"],
        },
      }),
    );

    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/authentication-scopes`,
      Value: "openid email profile groups",
    });
  });

  test("fails synth, not a bare TypeError, when the SSM config JSON's extraScopes is malformed", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    expect(
      () =>
        new IdpAuthenticationStack(app, "OidcBadExtraScopes", {
          idpType: IdpType.OIDC,
          oidcSettings: {
            issuerUrl: "https://dev-123.okta.com/oauth2/default",
            clientId: "0oa1bcdef",
            // Cast through `unknown` — this models what an unvalidated SSM
            // config JSON can actually hand the stack, not a value the
            // typed OidcSettings interface would ever allow a caller to pass.
            extraScopes: "groups" as unknown as string[],
          },
        }),
    ).toThrow(/oidcSettings\.extraScopes/);
  });
});

describe("IdpAuthenticationStack (OIDC with jwksUri)", () => {
  test("stores jwksUri in SSM when provided", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "OidcJwks", {
        idpType: IdpType.OIDC,
        oidcSettings: {
          issuerUrl: "https://idp.example.com",
          clientId: "abc123",
          jwksUri: "https://idp.example.com/.well-known/jwks.json",
        },
      }),
    );

    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/jwks-uri`,
      Value: "https://idp.example.com/.well-known/jwks.json",
    });
  });

  test("does NOT create jwks-uri SSM param when jwksUri not provided", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "OidcNoJwks", {
        idpType: IdpType.OIDC,
        oidcSettings: {
          issuerUrl: "https://idp.example.com",
          clientId: "abc123",
        },
      }),
    );

    // Should have 5 SSM params (client-id, mcp-client-id, issuer,
    // group-token-name, authentication-scopes) but NOT jwks-uri
    template.resourceCountIs("AWS::SSM::Parameter", 5);
  });
});

describe("IdpAuthenticationStack (OIDC missing settings)", () => {
  test("throws when oidcSettings not provided", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    expect(
      () => new IdpAuthenticationStack(app, "Bad", { idpType: IdpType.OIDC }),
    ).toThrow("oidcSettings is required when idpType is OIDC");
  });

  test("throws when OIDC clientId is empty", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    expect(
      () =>
        new IdpAuthenticationStack(app, "EmptyClient", {
          idpType: IdpType.OIDC,
          oidcSettings: {
            clientId: "  ",
            issuerUrl: "https://idp.example.com",
          },
        }),
    ).toThrow("OIDC clientId and issuerUrl must be non-empty strings");
  });

  test("throws when OIDC issuerUrl is empty", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    expect(
      () =>
        new IdpAuthenticationStack(app, "EmptyIssuer", {
          idpType: IdpType.OIDC,
          oidcSettings: { clientId: "abc123", issuerUrl: "" },
        }),
    ).toThrow("OIDC clientId and issuerUrl must be non-empty strings");
  });
});

describe("IdpAuthenticationStack (URL validation)", () => {
  test("throws when callbackUrls contains non-HTTPS URL", () => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, callbackUrls: ["http://example.com"] },
    });
    expect(() => new IdpAuthenticationStack(app, "BadCb")).toThrow(
      "callbackUrls must be a non-empty array of HTTPS URLs",
    );
  });

  test("throws when callbackUrls is empty array", () => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, callbackUrls: [] },
    });
    expect(() => new IdpAuthenticationStack(app, "EmptyCb")).toThrow(
      "callbackUrls must be a non-empty array of HTTPS URLs",
    );
  });

  test("throws when logoutUrls contains non-HTTPS URL", () => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, logoutUrls: ["http://example.com"] },
    });
    expect(() => new IdpAuthenticationStack(app, "BadLogout")).toThrow(
      "logoutUrls must be a non-empty array of HTTPS URLs",
    );
  });

  test("throws when logoutUrls is empty array", () => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, logoutUrls: [] },
    });
    expect(() => new IdpAuthenticationStack(app, "EmptyLogout")).toThrow(
      "logoutUrls must be a non-empty array of HTTPS URLs",
    );
  });
});

describe("IdpAuthenticationStack (SAML federation)", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    template = Template.fromStack(
      new IdpAuthenticationStack(app, "SamlAuth", {
        idpType: IdpType.SAML,
        samlProviders: [
          {
            name: "EnterpriseIdP",
            metadata: cognito.UserPoolIdentityProviderSamlMetadata.url(
              "https://idp.example.com/saml/metadata",
            ),
            userPool: undefined as any, // filled by stack
          },
        ],
        cognitoCustomAttributes: {
          groupids: new cognito.StringAttribute({ mutable: true }),
        },
        attributeMapping: {
          "custom:groupids": cognito.ProviderAttribute.other("groups"),
        },
      }),
    );
  });

  test("creates SAML identity provider", () => {
    template.hasResourceProperties("AWS::Cognito::UserPoolIdentityProvider", {
      ProviderName: "EnterpriseIdP",
      ProviderType: "SAML",
    });
  });

  test("creates User Pool with custom attributes", () => {
    template.hasResourceProperties("AWS::Cognito::UserPool", {
      Schema: Match.arrayWith([
        Match.objectLike({
          Name: "groupids",
          AttributeDataType: "String",
          Mutable: true,
        }),
      ]),
    });
  });

  test("client supports both Cognito and SAML provider", () => {
    template.hasResourceProperties("AWS::Cognito::UserPoolClient", {
      SupportedIdentityProviders: Match.arrayWith(["COGNITO", "EnterpriseIdP"]),
    });
  });

  test("an email change waits for verification in SAML mode too", () => {
    template.hasResourceProperties("AWS::Cognito::UserPool", {
      UserAttributeUpdateSettings: {
        AttributesRequireVerificationBeforeUpdate: ["email"],
      },
    });
  });

  // The clients name the provider as a string, so without an explicit
  // dependency CloudFormation creates them in parallel and a first deploy
  // fails with "The provider EnterpriseIdP does not exist".
  test("both clients wait for the SAML provider", () => {
    const providerIds = Object.keys(
      template.findResources("AWS::Cognito::UserPoolIdentityProvider"),
    );
    expect(providerIds).toHaveLength(1);
    const clients = Object.values(
      template.findResources("AWS::Cognito::UserPoolClient"),
    );
    expect(clients).toHaveLength(2);
    for (const client of clients) {
      expect(client.DependsOn).toEqual(expect.arrayContaining(providerIds));
    }
  });
});

describe("IdpAuthenticationStack (SAML + OIDC federation)", () => {
  const props: IdpAuthenticationStackProps = {
    idpType: IdpType.SAML,
    samlProviders: [
      {
        name: "EnterpriseIdP",
        metadata: cognito.UserPoolIdentityProviderSamlMetadata.url(
          "https://idp.example.com/saml/metadata",
        ),
        userPool: undefined as any, // filled by stack
      },
    ],
    oidcProviders: [
      {
        name: "PartnerOidc",
        clientId: "partner-client",
        clientSecret: "partner-secret",
        issuerUrl: "https://partner.example.com",
        userPool: undefined as any, // filled by stack
      },
    ],
  };

  test("both clients wait for every federated provider", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "FederatedAuth", props),
    );
    const providerIds = Object.keys(
      template.findResources("AWS::Cognito::UserPoolIdentityProvider"),
    );
    expect(providerIds).toHaveLength(2);
    for (const client of Object.values(
      template.findResources("AWS::Cognito::UserPoolClient"),
    )) {
      expect(client.DependsOn).toEqual(expect.arrayContaining(providerIds));
    }
  });

  test("federatedProviderNames lists SAML then OIDC, as the clients do", () => {
    expect(IdpAuthenticationStack.federatedProviderNames(props)).toEqual([
      "EnterpriseIdP",
      "PartnerOidc",
    ]);
    expect(IdpAuthenticationStack.federatedProviderNames(undefined)).toEqual(
      [],
    );
    expect(
      IdpAuthenticationStack.federatedProviderNames({
        idpType: IdpType.COGNITO,
      }),
    ).toEqual([]);
  });
});

describe("IdpAuthenticationStack (auth flows)", () => {
  test("enables USER_PASSWORD_AUTH in dev environment", () => {
    const app = new cdk.App({ context: { ...TEST_CONTEXT, env: "dev" } });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "DevAuth"),
    );

    // Match.arrayWith enforces relative order, so use direct inspection
    // (mirrors the "does NOT enable" sibling test below) for an
    // order-independent containment check.
    const clients = template.findResources("AWS::Cognito::UserPoolClient");
    const flows = Object.values(clients)[0].Properties?.ExplicitAuthFlows ?? [];
    expect(flows).toContain("ALLOW_USER_SRP_AUTH");
    expect(flows).toContain("ALLOW_USER_PASSWORD_AUTH");
  });

  test("does NOT enable USER_PASSWORD_AUTH in non-dev environments", () => {
    const app = new cdk.App({ context: { ...TEST_CONTEXT, env: "prod" } });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "ProdAuth"),
    );

    const clients = template.findResources("AWS::Cognito::UserPoolClient");
    const flows = Object.values(clients)[0].Properties?.ExplicitAuthFlows ?? [];
    expect(flows).toContain("ALLOW_USER_SRP_AUTH");
    expect(flows).not.toContain("ALLOW_USER_PASSWORD_AUTH");
  });
});

describe("IdpAuthenticationStack (custom refresh token)", () => {
  test("uses custom refresh token validity", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "CustomRefresh", {
        refreshTokenValidity: cdk.Duration.days(30),
      }),
    );

    template.hasResourceProperties("AWS::Cognito::UserPoolClient", {
      RefreshTokenValidity: 43200,
      TokenValidityUnits: Match.objectLike({ RefreshToken: "minutes" }),
    });
  });
});

describe("IdpAuthenticationStack (hosted-UI domain prefix)", () => {
  test("publishes the hosted-UI domain prefix to SSM", () => {
    // The web stack's Content-Security-Policy needs this origin or the browser
    // blocks the OAuth token exchange and every sign-in fails. Published rather
    // than re-derived so the naming rule has one owner — a drifting copy would
    // not fail a deploy, it would silently block login.
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "TestAuthDomainPrefix"),
    );

    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/cognito-domain-prefix`,
    });
  });

  test("the published prefix is the one the user-pool domain actually uses", () => {
    // Pins the two together: the parameter is only useful if it names the domain
    // that exists. Reading them out of the same template catches a rename of
    // either side.
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "TestAuthDomainParity"),
    );

    const domain = Object.values(
      template.findResources("AWS::Cognito::UserPoolDomain"),
    )[0];
    const param = Object.values(
      template.findResources("AWS::SSM::Parameter"),
    ).find(
      (r) =>
        r.Properties.Name ===
        `/${DEFAULT_RESOURCE_PREFIX}/cognito-domain-prefix`,
    );

    expect(param).toBeDefined();
    expect(param!.Properties.Value).toEqual(domain.Properties.Domain);
  });
});
