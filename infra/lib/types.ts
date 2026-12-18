// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as cognito from "aws-cdk-lib/aws-cognito";

/** Supported identity provider types — set via cdk.json context `idpType`. */
export enum IdpType {
  /** Standalone Cognito User Pool (default). */
  COGNITO = "COGNITO",
  /** Cognito User Pool federated with a SAML 2.0 enterprise IdP. */
  SAML = "SAML",
  /** Direct integration with an external OIDC IdP — no Cognito. */
  OIDC = "OIDC",
}

/** Configuration for direct OIDC IdP integration (no Cognito). */
export interface OidcSettings {
  /** OIDC issuer URL (e.g. https://dev-123.okta.com/oauth2/default). */
  readonly issuerUrl: string;
  /** OIDC client ID registered with the external IdP. */
  readonly clientId: string;
  /** JWKS URI for token signature verification. */
  readonly jwksUri?: string;
  /** JWT claim name that carries group membership (e.g. "groups"). */
  readonly groupClaim?: string;
  /**
   * Extra OAuth scopes to request on top of the standard `openid email profile`.
   * Some IdPs only emit a claim (e.g. a group claim) when its scope is requested;
   * list those scopes here. Requested by both the web app and the MCP proxy.
   */
  readonly extraScopes?: readonly string[];
}

/** Maps an IdP group claim value to one or more application roles. */
export interface ClaimMapping {
  readonly groupValue: string;
  readonly mappedRoles: string[];
}

/** Initial Cognito user attributes for the admin user. */
export interface InitialCognitoUserAttributes {
  username: string;
  group: string;
  email: string;
}

export interface IdpAuthenticationStackProps extends cdk.StackProps {
  /** Override the IdP type. Defaults to context `idpType` → COGNITO. */
  readonly idpType?: IdpType;
  /** Required when idpType is OIDC. */
  readonly oidcSettings?: OidcSettings;
  /** Seed group→role claim mappings. */
  readonly claimsMappings?: ClaimMapping[];
  /** Initial Cognito admin user details (Cognito/SAML path only). */
  readonly initialUserDetails?: InitialCognitoUserAttributes;
  /** Custom attributes to add to the Cognito User Pool (COGNITO/SAML). */
  readonly cognitoCustomAttributes?: Record<string, cognito.ICustomAttribute>;
  /** Federated IdP attribute → Cognito attribute mappings (COGNITO/SAML). */
  readonly attributeMapping?: Record<string, cognito.ProviderAttribute>;
  /** SAML identity providers to register with the Cognito User Pool. */
  readonly samlProviders?: cognito.UserPoolIdentityProviderSamlProps[];
  /** OIDC identity providers to register with the Cognito User Pool. */
  readonly oidcProviders?: cognito.UserPoolIdentityProviderOidcProps[];
  /** Refresh token validity duration. @default cdk.Duration.hours(12) */
  readonly refreshTokenValidity?: cdk.Duration;
}

/**
 * Custom-domain configuration for the public web surface.
 *
 * This is provided as a whole or not at all (the consuming prop is optional).
 * When provided, **all** fields are required — configure custom domains for the
 * UI and API together, or omit `CustomDomainConfig` entirely to use the default
 * CloudFront `*.cloudfront.net` domain and the API's default `execute-api`
 * endpoint.
 *
 * Validated at synth:
 * - `uiCertificateArn` MUST be in **us-east-1** (CloudFront requirement).
 * - `apiCertificateArn` MUST be in the **API's deployment region**.
 */
export interface CustomDomainConfig {
  /** Web UI (CloudFront) custom domain, e.g. "coa.amazon.com". */
  readonly uiDomainName: string;
  /** ARN of the ACM certificate for {@link uiDomainName} (us-east-1). */
  readonly uiCertificateArn: string;
  /** REST API (API Gateway) custom domain, e.g. "api.coa.amazon.com". */
  readonly apiDomainName: string;
  /** ARN of the ACM certificate for {@link apiDomainName} (API region). */
  readonly apiCertificateArn: string;
  /**
   * Route53 hosted zone id for the domains; alias records are created here.
   * Omit it when the zone is in another account: no records are created and the
   * domains are pointed at CloudFront and API Gateway outside this deployment
   * (the web and API stacks output each domain's DNS target).
   */
  readonly hostedZoneId?: string;
}

/**
 * Deployment configuration loaded from SSM Parameter Store.
 *
 * This is the JSON-serializable counterpart of IdpAuthenticationStackProps.
 * `buildAuthProps()` in app.ts converts these plain values into CDK types.
 */
export interface SsmConfig {
  readonly idpType?: IdpType;
  readonly oidcSettings?: OidcSettings;
  readonly claimsMappings?: ClaimMapping[];
  /** Initial admin email — receives a temporary password on first deploy. */
  readonly initialAdminEmail?: string;
  /** SAML providers — metadataUrl or metadataContent (not both). */
  readonly samlProviders?: Array<{
    readonly name: string;
    readonly metadataUrl?: string;
    readonly metadataContent?: string;
  }>;
  /** OIDC providers to federate through Cognito. */
  readonly oidcProviders?: Array<{
    readonly name: string;
    readonly clientId: string;
    readonly clientSecret: string;
    readonly issuerUrl: string;
    readonly scopes?: string[];
  }>;
  /** Custom Cognito attributes (key = name, value = "string" | "number"). */
  readonly cognitoCustomAttributes?: Record<string, "string" | "number">;
  /** Federated attribute mapping (key = Cognito attr, value = IdP attr name). */
  readonly attributeMapping?: Record<string, string>;
  /** Refresh token validity in hours. @default 12 */
  readonly refreshTokenValidityHours?: number;
  /** Custom domain for the web app. */
  readonly customDomain?: string;

  /** Bedrock LLM model ID for query resolution (NL-to-SPARQL, synthesis).
   *  Defaults to DEFAULT_BEDROCK_LLM_MODEL_ID when omitted. */
  readonly bedrockLlmModelId?: string;

  /** Bedrock model ID for the serve query router (intent
   *  classification), a fast Haiku-class model run on every query. Defaults to
   *  DEFAULT_BEDROCK_ROUTER_MODEL_ID (Claude Haiku 5.5) when omitted. */
  readonly bedrockRouterModelId?: string;

  /** Document-search score (0 to 1) at or above which a document counts as
   *  relevant to a question, so a figure question is answered by deep reasoning
   *  with the document's caveat. One value for the whole deployment, and
   *  specific to the embedding model: the default (0.41) was calibrated for
   *  Cohere Embed v4, so recalibrate it after changing bedrockEmbedModelId.
   *  Feeds serve's DOC_SIGNAL_MIN_SCORE. Defaults to DEFAULT_DOC_SIGNAL_MIN_SCORE. */
  readonly docSignalMinScore?: number;

  /** Document standout margin (0 to 1): how far the top relevant document must
   *  lead the next relevant one before a figure question is answered by deep
   *  reasoning rather than on its own tier. Guards against a cluster of near-equal
   *  topical matches escalating every figure question. One value for the whole
   *  deployment and specific to the embedding model, like docSignalMinScore, so
   *  recalibrate it after changing bedrockEmbedModelId. Feeds serve's
   *  DOC_SIGNAL_STANDOUT_MARGIN. Defaults to DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN. */
  readonly docSignalStandoutMargin?: number;

  /** Bedrock embedding model ID used by every embedding producer and consumer
   *  (induction, doc-kg-build, metric matching, serve retrieval). All must use
   *  the SAME model — vectors from different models are not comparable — so
   *  this single key feeds them all. Changing it after data exists is a data
   *  migration; set it at initial deploy. Accepts geo inference profiles
   *  (us./eu.) and bare in-region IDs. Defaults to us.cohere.embed-v4:0. */
  readonly bedrockEmbedModelId?: string;

  /** How metric reads apply the caller's `allowedMetrics` grant: "strict" (default) hides a denied metric as a
   *  missing one; "report" serves it and logs what strict would hide, for a short window before strict. */
  readonly metricGrantMode?: "strict" | "report";

  /** Embedding vector dimension for the model above. Baked into the OpenSearch
   *  index at creation (not changeable afterwards), so it must be settable at
   *  initial deploy alongside the model ID. Defaults to 1024. */
  readonly bedrockEmbedDimensions?: number;

  /** Bedrock LLM model ID for ontology induction, grounding rerank, and
   *  description generation (ontology-engine LLM_MODEL_ID /
   *  DESCRIPTION_LLM_MODEL_ID). Defaults to us.anthropic.claude-sonnet-5
   *  (DEFAULT_BEDROCK_INDUCTION_MODEL_ID). */
  readonly bedrockInductionLlmModelId?: string;

  /** Bedrock chat/completion model ID for source enrichment, constraint
   *  inference, and document KG extraction (the shared BedrockClient default
   *  and the doc-ingestion inference-profile ARN). Defaults to
   *  us.anthropic.claude-haiku-4-5-20251001-v1:0. */
  readonly bedrockChatModelId?: string;

  /** Bedrock model ID used by the ontology-engine grounding reranker
   *  (GROUNDING_LLM_MODEL_ID). Grounding reranks concept candidates, a cheap
   *  high-volume call, so it defaults to the chat model
   *  (DEFAULT_BEDROCK_CHAT_MODEL_ID, a Haiku-class model) rather than the
   *  heavier induction model. Set a region-valid profile here to override it
   *  on a non-US deploy. Accepts geo inference profiles and bare
   *  in-region IDs. */
  readonly bedrockGroundingLlmModelId?: string;

  /** Vision-capable Bedrock model ID used to read rendered PDF pages.
   *  Defaults to DEFAULT_VISION_MODEL_ID, independent of bedrockLlmModelId. */
  readonly bedrockVisionModelId?: string;

  /** Bedrock model ID used by the ontology-engine NL -> rule drafting path
   *  (BEDROCK_RULE_MODEL_ID: the Checks "Generate" affordance and
   *  document-import body generation). Defaults to Opus 5.5
   *  (DEFAULT_BEDROCK_RULE_MODEL_ID) — comprehension-sensitive, so it uses the
   *  strongest model rather than the cheaper chat default. The default `us.`
   *  profile is US-only, so outside the US an unset value follows the
   *  effective chat model (bedrockChatModelId, else its default); set an Opus
   *  profile the region publishes (a `global.` or geography profile) to keep
   *  Opus there. Accepts geo inference profiles and bare in-region IDs. */
  readonly bedrockRuleModelId?: string;

  /** Model IDs allowed for per-request override via options.modelId.
   *  Omitted or empty allows any well-formed model in dev and only the query model elsewhere. */
  readonly allowedOverrideModels?: string[];
}
