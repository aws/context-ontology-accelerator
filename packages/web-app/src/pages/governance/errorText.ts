// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import { ApiError } from "@components/ApiClientProvider";

/**
 * The message to show for a failed Rules request.
 *
 * A 4xx carries a specific, user-readable reason from the API (for example
 * "this namespace has no published ontology"), so show it. A 5xx, a network
 * failure, or an empty message would surface raw text such as "Internal server
 * error", so show the action's friendly fallback instead.
 */
export function errorText(
  err: Error | null | undefined,
  fallback: string,
): string {
  if (!err) return fallback;
  if (err instanceof ApiError && err.status >= 500) return fallback;
  if (!(err instanceof ApiError)) return fallback;
  return err.message.trim() || fallback;
}
