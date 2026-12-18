// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import Badge from "@cloudscape-design/components/badge";
import StatusIndicator, {
  type StatusIndicatorProps,
} from "@cloudscape-design/components/status-indicator";
import { ProposalStatus } from "@coa/control-plane-client";
import { ApiError } from "@components/ApiClientProvider";
import type { AppMessage } from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";

/**
 * Whether ProposalDetail.refresh() may rehydrate the SHACL paste boxes from the
 * persisted constraint artifact. Returns false when the steward has an UNSAVED
 * in-progress edit, so a mount re-run / manual re-fetch / accept-poll never
 * silently discards their typing by overwriting it with the persisted value
 *. Once the paste is saved
 * the edit flag clears and rehydration resumes.
 */
export function shouldRehydratePaste(pasteEdited: boolean): boolean {
  return !pasteEdited;
}

/**
 * The retry message to show when a validation request was refused with HTTP
 * 429, or ``null`` for any other error. The ontology engine runs a bounded
 * number of validations at once and sheds the rest with 429 + Retry-After;
 * API Gateway throttling uses 429 too. Neither means the validation failed, so
 * callers show this instead of a failure.
 */
export function validationBusyMessage(
  e: unknown,
  t?: AppTranslate,
): string | null {
  if (e instanceof ApiError && e.status === 429) {
    return (
      t?.(
        "The validation service is busy right now. Wait a moment and run Validate again.",
      ) ??
      "The validation service is busy right now. Wait a moment and run Validate again."
    );
  }
  return null;
}

/**
 * What Validate shows when starting or polling a validation fails. A start the
 * service refused (429 before the job started) is "busy, retry"; anything else
 * is an error, shown as its message, or as text when the thrown value is not an
 * Error.
 */
export type ValidationFailure =
  | { busy: string; error: null }
  | { busy: null; error: string };

export function validationStartFailure(
  e: unknown,
  started: boolean,
  t?: AppTranslate,
): ValidationFailure {
  const busy = started ? null : validationBusyMessage(e, t);
  if (busy !== null) return { busy, error: null };
  return { busy: null, error: e instanceof Error ? e.message : String(e) };
}

/**
 * Human-readable source-type label for a proposal. ``source_type`` is a
 * first-class field on the proposal (not inside ``metadata``); pre-schema-delta
 * rows lack it and are treated as structured, matching the backend's
 * asymmetric backfill in ``dynamo_store.list_proposals``.
 */
export function proposalSourceTypeLabel(
  sourceType: string | undefined,
  t?: AppTranslate,
): string {
  return sourceType === "UNSTRUCTURED"
    ? (t?.("Unstructured") ?? "Unstructured")
    : (t?.("Structured") ?? "Structured");
}

/**
 * A per-run size label the proposals list can show as a real disambiguator
 * that a single (often generic) ``label`` cannot provide:
 *
 *   - structured runs → tables processed (``metadata.tables_processed``,
 *     written by the catalog induction path)
 *   - unstructured runs → classes induced (``metadata.class_count``,
 *     written by the unstructured induction path; tables are not processed).
 *
 * ``null`` when nothing meaningful is recorded (e.g. an in-flight
 * ``inducing`` stub row that has no metadata yet). ``source_type`` handling is as in
 * ``proposalSourceTypeLabel``.
 */
export function proposalScope(
  metadata: Record<string, unknown> | undefined,
  sourceType: string | undefined,
  t?: AppTranslate,
): string | null {
  const isUnstructured = sourceType === "UNSTRUCTURED";
  const key = isUnstructured ? "class_count" : "tables_processed";
  const value = metadata?.[key];
  // Reject NaN/Infinity AND negatives — a negative count is corrupted data,
  // never a real "N tables"/"N classes". Treated as "no metric" ("—").
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0)
    return null;
  const message = isUnstructured
    ? value === 1
      ? "{count} class"
      : "{count} classes"
    : value === 1
      ? "{count} table"
      : "{count} tables";
  return (
    t?.(message, { count: value }) ?? message.replace("{count}", `${value}`)
  );
}

/**
 * Numeric sort key for the scope column. Returns the raw
 * ``tables_processed`` (structured) or ``class_count`` (unstructured), or
 * ``-1`` for rows with nothing to show (sink-to-bottom on ascending sort).
 */
export function proposalScopeSortKey(
  metadata: Record<string, unknown> | undefined,
  sourceType: string | undefined,
): number {
  const key =
    sourceType === "UNSTRUCTURED" ? "class_count" : "tables_processed";
  const value = metadata?.[key];
  // Mirror proposalScope: negatives are corrupted data → treat as "no metric"
  // (-1) so they sink to the bottom on ascending sort rather than sorting below
  // a legitimate 0.
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : -1;
}

/**
 * Proposal statuses that mean an accept is in flight: a worker is (or was)
 * running, so Accept must stay disabled and the detail page should keep polling.
 * Mirrors the backend's ``_ACCEPT_IN_PROGRESS_STATUSES`` (proposals.py).
 *
 * Values come from the Smithy-generated ``ProposalStatus`` — the API contract is
 * the single source of truth, so a wire value can't drift from what the UI
 * compares against. Single definition on purpose: missing the Accept-button
 * check would re-enable Accept during a live accept.
 */
export const PROPOSAL_IN_PROGRESS_STATUSES: ReadonlySet<string> = new Set([
  ProposalStatus.ACCEPTING,
  ProposalStatus.EMBEDDINGS_SYNC,
]);

export function isProposalAcceptInProgress(status: string): boolean {
  return PROPOSAL_IN_PROGRESS_STATUSES.has(status);
}

/**
 * Has an in-flight accept reached a terminal FAILURE the poll loop should stop
 * on?
 *
 *   - ``accept_failed`` — the worker's terminal failure state: a pipeline step
 *     exhausted its retries. Always carries ``accept_error`` naming the step.
 *   - ``pending`` + ``accept_error`` — the LEGACY failure shape (the worker used
 *     to roll back to ``pending``). Still honoured so a proposal that failed
 *     under an older deployment is reported rather than polled to timeout.
 *   - bare ``pending`` (no error) is NOT a failure: it's the initial state of
 *     every fresh proposal, seen while the ``accepting`` flip propagates.
 */
export function isAcceptTerminalFailure(proposal: {
  status: string;
  accept_error?: string;
}): boolean {
  if (proposal.status === ProposalStatus.ACCEPT_FAILED) return true;
  return (
    proposal.status === ProposalStatus.PENDING && Boolean(proposal.accept_error)
  );
}

/**
 * Which copy of a proposal's SHACL constraint config to use.
 *
 * ``GET /proposals/{id}`` serves the config out-of-band via a presigned
 * ``constraints_url`` once it has been offloaded to S3, because a wide schema's
 * config (one entry per class, one per constrained property) can exceed the
 * 6 MB API Gateway / Lambda response cap on its own. The inline
 * ``metadata.constraint_config`` is still present for legacy proposals that
 * never offloaded, and it wins when present — same inline-else-URL order the
 * Turtle and grounding-match artifacts use.
 *
 * ``undefined`` means "no config to show", which covers both a proposal with no
 * constraints and a failed S3 fetch. A fetch failure must NOT reject: this is
 * awaited alongside the ontology Turtle, so throwing would blank the whole page
 * over secondary review content. Retrying refresh re-presigns and recovers.
 */
export async function resolveConstraintConfig(
  proposal: {
    metadata?: Record<string, unknown>;
    constraints_url?: string | null;
  },
  fetchJson: (url: string) => Promise<unknown>,
): Promise<unknown> {
  const inline = proposal.metadata?.constraint_config;
  if (inline !== undefined) return inline;
  if (!proposal.constraints_url) return undefined;
  try {
    return await fetchJson(proposal.constraints_url);
  } catch (e) {
    console.warn("Failed to load constraint config:", e);
    return undefined;
  }
}

/**
 * Proposal statuses awaiting review: ready to review, edited, or after a failed
 * accept. Accepting or cancelling such a proposal lets a new induction start.
 */
export const PROPOSAL_AWAITING_REVIEW_STATUSES: ReadonlySet<string> = new Set([
  ProposalStatus.PENDING,
  ProposalStatus.UPDATED,
  ProposalStatus.ACCEPT_FAILED,
]);

/**
 * Does this proposal block starting a NEW induction for its ontology?
 *
 * Must match the backend guard (``PROPOSAL_STATUSES_BLOCKING_NEW_INDUCTION`` in
 * proposals.py) or the button stays enabled and the request 409s. Two kinds of
 * "not finished with this one":
 *
 *   - unreviewed work: ``inducing`` (still being produced), ``pending`` /
 *     ``updated`` / ``accept_failed`` (awaiting review). ``accept_failed`` counts
 *     because before that state existed a failed accept rolled back to
 *     ``pending``, which blocked.
 *   - an accept actively merging: ``accepting`` / ``embeddings_sync``. The
 *     backend's induction lock only spans an INDUCTION, so without these a new
 *     induction can start mid-merge and leave two competing proposals.
 */
export const PROPOSAL_BLOCKS_NEW_INDUCTION_STATUSES: ReadonlySet<string> =
  new Set([
    ProposalStatus.INDUCING,
    ...PROPOSAL_AWAITING_REVIEW_STATUSES,
    ...PROPOSAL_IN_PROGRESS_STATUSES,
  ]);

export function proposalBlocksNewInduction(status: string): boolean {
  return PROPOSAL_BLOCKS_NEW_INDUCTION_STATUSES.has(status);
}

/** A proposal's status as its page and the Proposals list show it. */
const PROPOSAL_STATUS: Readonly<
  Record<string, { type: StatusIndicatorProps.Type; label: AppMessage }>
> = {
  inducing: { type: "in-progress", label: "Inducing…" },
  pending: { type: "pending", label: "Pending" },
  // Edited since it was induced, and waiting for review as a pending one is.
  updated: { type: "pending", label: "Proposal updated" },
  accepting: { type: "in-progress", label: "Accepting…" },
  embeddings_sync: { type: "in-progress", label: "Syncing embeddings…" },
  accepted: { type: "success", label: "Accepted" },
  // An accept whose pipeline step exhausted its retries. The proposal is
  // still re-acceptable; ``accept_error`` names the failing step.
  accept_failed: { type: "error", label: "Accept failed" },
  rejected: { type: "error", label: "Rejected" },
  failed: { type: "error", label: "Failed" },
  cancelled: { type: "stopped", label: "Cancelled" },
};

function knownStatus(status: string) {
  return Object.prototype.hasOwnProperty.call(PROPOSAL_STATUS, status)
    ? PROPOSAL_STATUS[status]
    : undefined;
}

/** The words of a proposal's status, as `proposalStatusIndicator` shows it; an unknown one as it is. */
export function proposalStatusLabel(status: string, t?: AppTranslate): string {
  const known = knownStatus(status);
  if (!known) return status;
  return t ? t(known.label) : known.label;
}

export function proposalStatusIndicator(status: string, t?: AppTranslate) {
  const known = knownStatus(status);
  return known ? (
    <StatusIndicator type={known.type}>
      {proposalStatusLabel(status, t)}
    </StatusIndicator>
  ) : (
    <Badge>{status}</Badge>
  );
}
