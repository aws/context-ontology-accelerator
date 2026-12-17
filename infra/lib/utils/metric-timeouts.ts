// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { IConstruct } from "constructs";

/**
 * The timeout chain of a governed Tier 1 call that reaches the metric service without API Gateway: serve's governed
 * Tier 1 invokes the metric API function directly, and so do the MCP server's tools. Each layer must end before the
 * layer that called it, so the caller gets the inner layer's typed answer instead of a bare timeout:
 *
 *   MCP invoke 210 > serve resolve 200 > route 130 > metric budget 140 (route <= budget) < metric Lambda 150
 *
 * REST calls through API Gateway keep its 29 s whatever these are. Every value is a CDK context key, validated here.
 */
export const METRIC_API_TIMEOUT_DEFAULT_S = 150;
/**
 * The metric API Lambda's memory in MB. The graph route is CPU-bound and Lambda CPU scales with memory: one vCPU at
 * 1769 MB (a count measured 35-48 s at 512 MB, 4-5 s at 1769 MB or more).
 */
export const METRIC_API_MEMORY_DEFAULT_MB = 1769;
const LAMBDA_MIN_MEMORY_MB = 128;
const LAMBDA_MAX_MEMORY_MB = 10240;
export const METRIC_DIRECT_BUDGET_DEFAULT_S = 140;
export const SERVE_ROUTE_DEFAULT_S = 130;
export const SERVE_RESOLVE_DEFAULT_S = 200;
export const MCP_CM_INVOKE_DEFAULT_S = 210;
/** The Lambda platform's own ceiling for one invocation. */
const LAMBDA_MAX_S = 900;
/** What the metric Lambda keeps, of its timeout, to return an answer after its budget. */
const MIN_RETURN_MARGIN_S = 5;
/** The MCP server waits this much past the function's own timeout. */
export const MCP_LAMBDA_READ_GRACE_S = 5;
/** Serve's code caps `RESOLVE_TIMEOUT_S` here (main.py), so a longer context value would be clamped silently. */
export const SERVE_RESOLVE_MAX_S = 300;

/** A whole number of seconds from context, or `fallback`; anything else (or outside min..max) fails the synth. */
export function secondsContext(
  node: IConstruct["node"],
  key: string,
  fallback: number,
  min: number,
  max: number,
): number {
  const raw: unknown = node.tryGetContext(key);
  if (raw === undefined) return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new Error(
      `${key}=${String(raw)}: must be a whole number of seconds from ${min} to ${max}`,
    );
  }
  return value;
}

/** The metric API Lambda's timeout (`metric_api_timeout_s`, default 150, at most the Lambda ceiling of 900). */
export function metricApiTimeoutSeconds(node: IConstruct["node"]): number {
  return secondsContext(
    node,
    "metric_api_timeout_s",
    METRIC_API_TIMEOUT_DEFAULT_S,
    30,
    LAMBDA_MAX_S,
  );
}

/** The metric API Lambda's memory (`metric_api_memory_mb`, default 1769, 128 to the Lambda ceiling of 10240). */
export function metricApiMemoryMb(node: IConstruct["node"]): number {
  const raw: unknown = node.tryGetContext("metric_api_memory_mb");
  if (raw === undefined) return METRIC_API_MEMORY_DEFAULT_MB;
  const value = Number(raw);
  if (
    !Number.isInteger(value) ||
    value < LAMBDA_MIN_MEMORY_MB ||
    value > LAMBDA_MAX_MEMORY_MB
  ) {
    throw new Error(
      `metric_api_memory_mb=${String(raw)}: must be a whole number of MB from ${LAMBDA_MIN_MEMORY_MB} to ${LAMBDA_MAX_MEMORY_MB}`,
    );
  }
  return value;
}

/**
 * The budget of a direct invocation (`metric_mcp_budget_s`, `METRIC_MCP_BUDGET_S`): default 140, and always at least
 * 5 s under the Lambda's timeout, which the function needs to return its typed answer.
 */
export function metricDirectBudgetSeconds(node: IConstruct["node"]): number {
  const timeout = metricApiTimeoutSeconds(node);
  const fallback = Math.min(
    METRIC_DIRECT_BUDGET_DEFAULT_S,
    timeout - MIN_RETURN_MARGIN_S,
  );
  const budget = secondsContext(
    node,
    "metric_mcp_budget_s",
    fallback,
    1,
    timeout,
  );
  if (budget > timeout - MIN_RETURN_MARGIN_S) {
    throw new Error(
      `metric_mcp_budget_s=${budget}: must be at least ${MIN_RETURN_MARGIN_S} s under metric_api_timeout_s (${timeout})`,
    );
  }
  return budget;
}

/**
 * Serve's request cap (`resolve_timeout_s`, `RESOLVE_TIMEOUT_S`, default 200): above the route cap, which in turn is
 * within the metric function's direct budget. At most 300, the cap serve itself applies.
 */
export function serveResolveSeconds(node: IConstruct["node"]): number {
  return secondsContext(
    node,
    "resolve_timeout_s",
    SERVE_RESOLVE_DEFAULT_S,
    10,
    SERVE_RESOLVE_MAX_S,
  );
}

/**
 * The most one governed Tier 1 call may take (`serve_tier1_route_seconds`, `SERVE_TIER1_ROUTE_SECONDS`, default 130,
 * or the metric function's direct budget when that is lower): under the request's resolve timeout, and within the
 * metric function's direct budget, so serve never waits past the budget the function works to. Serve's code default
 * is 130 too, so the stack emits the variable only for another value.
 */
export function serveRouteSeconds(node: IConstruct["node"]): number {
  const budget = metricDirectBudgetSeconds(node);
  const route = secondsContext(
    node,
    "serve_tier1_route_seconds",
    Math.min(SERVE_ROUTE_DEFAULT_S, budget),
    1,
    LAMBDA_MAX_S,
  );
  const resolve = serveResolveSeconds(node);
  if (route >= resolve) {
    throw new Error(
      `serve_tier1_route_seconds=${route} must be below resolve_timeout_s (${resolve})`,
    );
  }
  if (route > budget) {
    throw new Error(
      `serve_tier1_route_seconds=${route} must not exceed the metric function's direct budget (metric_mcp_budget_s=${budget})`,
    );
  }
  return route;
}
