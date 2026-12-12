// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Runtime configuration delivered to the frontend at deploy time.
 *
 * - **CloudFront mode**: written as `runtime-config.json` to S3.
 * - **ECS mode**: passed as the `RUNTIME_CONFIG_JSON` environment variable.
 *
 * The web-app fetches this at startup; CDK writes it during deployment.
 */
export interface RuntimeConfig {
  readonly region: string;
  readonly stage: string;
  /** OIDC / Cognito authority URL. */
  readonly authority: string;
  /** OIDC / Cognito client ID. */
  readonly clientId: string;
  /**
   * IdP group claim name (the configured `oidcSettings.groupClaim`, mirrored from the deploy).
   * The UI reads the caller's groups from this token claim; absent means the UI falls back to the
   * well-known claim names (`cognito:groups`, `groups`, ...).
   */
  readonly groupClaim?: string;
  /**
   * OAuth scope string the web app requests (the standard `openid email profile`
   * plus any `oidcSettings.extraScopes`, mirrored from the deploy). Absent means
   * the app requests the standard scopes only.
   */
  readonly scope?: string;
  /** Backend API endpoint (set once API stack is wired). */
  readonly apiEndpoint?: string;
  /** AgentCore Runtime ARN for SSE streaming queries. Frontend constructs the invocations URL. */
  readonly serveRuntimeArn?: string;
  /** AgentCore Runtime ARN for the MCP Server. Frontend derives the MCP endpoint URL from this + region. */
  readonly mcpRuntimeArn?: string;
  /**
   * Same-origin path that fronts AgentCore (private deployment mode, #1769),
   * e.g. `/agentcore`. When set, invocation URLs use it instead of the public
   * `bedrock-agentcore.<region>.amazonaws.com` host. Absent in public mode.
   */
  readonly agentcoreBaseUrl?: string;
  /** Monorepo version (repo-root VERSION file) surfaced in the UI. E.g. "0.2.2". */
  readonly version?: string;
  /** Shows the Evaluate page (EvaluateMetrics); the web-app requires exactly `true`. */
  readonly evaluatePanel?: boolean;
}
