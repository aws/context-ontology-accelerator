// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { ApiError } from "@components/ApiClientProvider";

/** The 409 `code` the API sends when a rule update was made from an out-of-date copy. */
export const RULE_CHANGED_CODE = "rule_changed";

/**
 * True when an update was refused because someone else changed the rule after
 * it was loaded. A 409 for a name clash is not this.
 */
export function isStaleRuleError(err: Error | null | undefined): boolean {
  return (
    err instanceof ApiError &&
    err.status === 409 &&
    err.code === RULE_CHANGED_CODE
  );
}

/** The 422 `code` the API sends when a publish would leave no rule applied and was not confirmed. */
export const CONFIRM_EMPTY_CODE = "confirm_empty_required";

/** True when a publish was refused because it needed `confirmEmpty` (every Active rule left out, or none Active). */
export function isConfirmEmptyError(err: Error | null | undefined): boolean {
  return (
    err instanceof ApiError &&
    err.status === 422 &&
    err.code === CONFIRM_EMPTY_CODE
  );
}
