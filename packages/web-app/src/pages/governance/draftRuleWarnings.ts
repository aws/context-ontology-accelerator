// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Maps ontology-engine draft-rule warning CODES to localized, jargon-free copy.
// The engine (nl_generator.WARNING_CODES) returns a stable `code` plus an
// English `message` fallback; the UI renders the localized string for the code
// and never surfaces the engine's internal vocabulary ("rule"/"constraint"/
// "SHACL"/"Turtle"). The English values here ARE the i18n keys (see
// ../../i18n/appMessages), so each must have a matching entry in every
// non-default catalogue (messages.ja.ts) — the i18n parity test enforces that.

import type { AppMessage, AppMessageValues } from "../../i18n/appMessages";
import type {
  DraftRuleWarning,
  DraftRuleWarningCode,
} from "@api-hooks/use-rules";

/** Translate function shape provided by useAppI18n(). */
type TranslateFn = (message: AppMessage, values?: AppMessageValues) => string;

/**
 * Stable code -> English i18n key. Keys are typed `AppMessage`, so a typo or a
 * key missing from the catalogue fails `tsc`. Keep in sync with the Python
 * `WARNING_CODES` catalogue (packages/ontology-engine/.../nl_generator.py).
 */
export const DRAFT_RULE_WARNING_COPY: Record<DraftRuleWarningCode, AppMessage> =
  {
    generation_failed:
      "We couldn't generate this rule right now. Please try again.",
    no_usable_output:
      "We couldn't turn this description into a rule. Try rephrasing it.",
    advisory_unmappable:
      "We couldn't turn this into logic the system can run, so it's recorded as a note only (not checked against your data). Add the rule logic directly to make it runnable.",
    needs_target_class:
      "Pick which record type this rule applies to and we can run it automatically.",
    needs_property:
      "Say which field this rule applies to and we can run it automatically.",
    advisory_no_shacl:
      "We couldn't turn this into logic the system can run, so it's recorded as a note only (not checked against your data).",
  };

/**
 * Localize one structured draft-rule warning. Falls back to the engine's
 * English `message` for an unknown code (forward-compatible if the engine adds
 * a code before the UI does), so the user always sees SOMETHING readable.
 */
export function draftRuleWarningMessage(
  warning: DraftRuleWarning,
  t: TranslateFn,
): string {
  const key = DRAFT_RULE_WARNING_COPY[warning.code];
  return key ? t(key) : warning.message;
}
