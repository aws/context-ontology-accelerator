// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlPlaneServiceServiceException } from "@coa/control-plane-client";

/**
 * Extract a human-readable message from a thrown API error.
 *
 * The Smithy REST-JSON client sets `message === "UnknownError"` for unmodeled
 * errors and copies unknown response-body fields onto the exception. Our API
 * returns `{ "error": "..." }`, so prefer that field before falling back to
 * the raw `$response.body`.
 */
export function extractErrorMessage(
  err: unknown,
  fallback = "An unexpected error occurred.",
): string {
  if (err instanceof ControlPlaneServiceServiceException) {
    if (err.message && err.message !== "UnknownError") return err.message;

    const anyErr = err as unknown as Record<string, unknown>;
    if (typeof anyErr["error"] === "string") return anyErr["error"];

    const body = (err as unknown as { $response?: { body?: unknown } })
      .$response?.body;
    if (typeof body === "string") {
      try {
        const parsed = JSON.parse(body) as Record<string, unknown>;
        if (typeof parsed.error === "string") return parsed.error;
        if (typeof parsed.message === "string") return parsed.message;
      } catch {
        // body wasn't JSON — ignore
      }
    }
    return fallback;
  }
  if (err instanceof Error && err.message) return err.message;
  return fallback;
}

/**
 * Whether a thrown API error is an HTTP 403 (authorization denied).
 *
 * Covers both client families: the fetch-based `ApiError` (`status`) and the
 * Smithy service exceptions (`$metadata.httpStatusCode`). Used to render a
 * neutral "your role doesn't include this" state instead of an error panel,
 * e.g. for a schema-blind `data-analyst`, who is denied source and ontology
 * reads by design.
 */
export function isForbiddenError(err: unknown): boolean {
  return hasHttpStatus(err, 403);
}

/** Whether a thrown API error is an HTTP 404, read as {@link isForbiddenError} reads a 403. */
export function isNotFoundError(err: unknown): boolean {
  return hasHttpStatus(err, 404);
}

/** A delete refused because other definitions use the object: 409 `in_use`, which never names them. */
export function isInUseError(err: unknown): boolean {
  return (
    hasHttpStatus(err, 409) && (err as { code?: unknown }).code === "in_use"
  );
}

function hasHttpStatus(err: unknown, status: number): boolean {
  if (!err || typeof err !== "object") return false;
  const e = err as {
    status?: unknown;
    statusCode?: unknown;
    $metadata?: { httpStatusCode?: unknown };
  };
  return (
    e.status === status ||
    e.statusCode === status ||
    e.$metadata?.httpStatusCode === status
  );
}

/**
 * Read the machine-readable `code` an API error body carries, if any.
 *
 * For an error the operation does not model (for example the 409s of
 * StopSourceIngestion, whose body is `{ "error": "...", "code": "RUN_CHANGED" }`),
 * the Smithy REST-JSON client names the exception after the body's `code` and
 * copies every body field onto it, so `code` is read off the exception first.
 * The raw `$response.body` is parsed as a fallback, like extractErrorMessage.
 */
export function extractErrorCode(err: unknown): string | undefined {
  if (typeof err !== "object" || err === null) return undefined;
  if ("code" in err && typeof err.code === "string") return err.code;

  const response = "$response" in err ? err.$response : undefined;
  const body =
    typeof response === "object" && response !== null && "body" in response
      ? response.body
      : undefined;
  if (typeof body === "string") {
    try {
      const parsed: unknown = JSON.parse(body);
      if (
        typeof parsed === "object" &&
        parsed !== null &&
        "code" in parsed &&
        typeof parsed.code === "string"
      ) {
        return parsed.code;
      }
    } catch {
      // body wasn't JSON — ignore
    }
  }
  return undefined;
}
