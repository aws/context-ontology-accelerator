// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// React Query hooks for Governance → Rules (standalone SHACL constraint/rule
// CRUD + publish + infer + file-import), mirroring use-metrics.ts. The backend
// routes live under /namespaces/{namespaceId}/rules (see rules.smithy).

import React from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { RuleKind, RuleSource, RuleStatus } from "@coa/control-plane-client";
import type { UpdateRuleInput } from "@coa/control-plane-client";
import { ApiError, useApiClient } from "@components/ApiClientProvider";
import { collectAllPages } from "../utils/pagination";
import { isStaleRuleError } from "./rule-errors";

// The rule enums are the Smithy-generated ones (rules.smithy). value = a
// single-field rule (constraints_shacl.ttl); cross_field = a rule spanning
// fields (rules_shacl.ttl).
export { RuleKind, RuleSource, RuleStatus };

export interface Rule {
  ruleId: string;
  name: string;
  kind: RuleKind;
  source: RuleSource;
  status: RuleStatus;
  classUri?: string;
  property?: string;
  description?: string;
  spec?: Record<string, unknown>;
  turtle?: string;
  createdAt?: string;
  updatedAt?: string;
}

export interface RuleWarning {
  field?: string;
  message: string;
}

/**
 * Draft-rule warning codes emitted by the ontology engine
 * (nl_generator.WARNING_CODES). The engine returns a stable `code` plus an
 * English `message` fallback; the UI localizes the code via `t()` and NEVER
 * shows the engine's internal vocabulary. Keep this union in sync with the
 * Python catalogue and `DRAFT_RULE_WARNING_COPY` below.
 */
export type DraftRuleWarningCode =
  | "generation_failed"
  | "no_usable_output"
  | "advisory_unmappable"
  | "needs_target_class"
  | "needs_property"
  | "advisory_no_shacl";

/** A single structured draft-rule warning: stable code + English fallback. */
export interface DraftRuleWarning {
  code: DraftRuleWarningCode;
  message: string;
}

/** Response of POST /rules/draft — a draft only; never persisted. */
export interface DraftRuleOutput {
  spec?: Record<string, unknown> | null;
  turtle?: string | null;
  enforceable: boolean;
  warnings: DraftRuleWarning[];
  modelId?: string;
}

export interface ListRulesOutput {
  rules: Rule[];
  nextToken?: string;
  /** First page: the published rule files hold rules this store did not publish. */
  publishedOutsideRules?: boolean;
  /** First page: the published rule files were emptied when the last ontology was deleted. */
  ontologyRemoved?: boolean;
}

export interface MutateRuleOutput {
  rule: Rule;
  warnings?: string[];
}

/** Body for POST /rules/draft — a one-sentence NL description + hints. */
export interface DraftRuleInput {
  description: string;
  kind?: RuleKind;
  classUri?: string;
  property?: string;
  modelId?: string;
}

/** Input for create/update — namespaceId + ruleId travel in the URL. */
export interface RuleInput {
  name?: string;
  kind?: RuleKind;
  status?: RuleStatus;
  classUri?: string;
  property?: string;
  description?: string;
  /** Pass `null` to clear a stored spec (e.g. when edited Turtle supersedes it). */
  spec?: Record<string, unknown> | null;
  turtle?: string;
}

/**
 * Input for update. `expectedUpdatedAt` is the `updatedAt` the caller rendered:
 * the API answers 409 when the rule has changed since.
 */
export type UpdateRuleBody = RuleInput &
  Pick<UpdateRuleInput, "expectedUpdatedAt">;

export interface PublishRulesOutput {
  constraintsPublished: number;
  rulesPublished: number;
  warnings?: string[];
}

export interface JobHandle {
  jobId: string;
  status: string;
}

export interface InferJobOutput {
  jobId: string;
  // Wire status vocabulary aligned with the Metrics async jobs after the
  // durability refactor: IN_PROGRESS while the worker runs, COMPLETED / FAILED
  // terminal. (Dry-run jobs stay on the legacy lowercase vocab — they remain
  // in-memory and were not part of this change.)
  status: "IN_PROGRESS" | "COMPLETED" | "FAILED";
  error?: string;
  inferredCount?: number;
  /** Candidate rules processed / total — metric-style progress readout. */
  processed?: number;
  total?: number;
  /** Structured error list when status is FAILED (parity with Metrics import). */
  errors?: string[];
  /**
   * Non-fatal advisories from inference — e.g. "no constraints could be
   * inferred from the ontology schema", or properties the generator skipped.
   * Parity with the import flow so a zero/partial-result infer is explained
   * rather than reading as a bare "0 added". Absent on older servers.
   */
  warnings?: string[];
}

export interface ImportRulesOutput {
  jobId: string;
  status: string;
  importedCount?: number;
  warnings?: string[];
}

/** Terminal shape of GET /rules/import/jobs/{id} — mirrors InferJobOutput. */
export interface ImportJobOutput {
  jobId: string;
  status: "IN_PROGRESS" | "COMPLETED" | "FAILED";
  error?: string;
  importedCount?: number;
  skippedUnchanged?: number;
  changed?: number;
  /** Rules processed / total — metric-style progress readout. */
  processed?: number;
  total?: number;
  /** Structured error list when status is FAILED (parity with Metrics import). */
  errors?: string[];
  warnings?: string[];
}

/**
 * Per-Rule dry-run outcome — the FOUR authoring-time validation states the UI
 * must distinguish. A dry-run is a
 * non-destructive preview against a bounded data sample; it never publishes or
 * enables the Rule. `conforms` ALWAYS carries `sampleSize` so the UI says "no
 * violations in a sample of N" and never implies a full-population proof.
 */
export type DryRunStatus =
  | "conforms" // validated against a non-empty sample, zero violations
  | "violations" // N violations found; `examples` lists offender instances
  | "not_evaluable" // nothing to judge: empty KG / no data / Rule has no shapes
  | "error"; // validation could not run — Rule left unchanged

/** One example offending instance surfaced for a `violations` result. */
export interface DryRunViolationExample {
  focusNode: string;
  shapeUri: string;
  /** Sanitized, value-free message (no raw PII literal) from the validator. */
  message: string;
}

export interface DryRunRuleResult {
  ruleId: string;
  name: string;
  kind: RuleKind;
  /** Instances/rows validated against. Always present; 0 when not_evaluable. */
  sampleSize: number;
  status: DryRunStatus;
  violationCount?: number;
  examples?: DryRunViolationExample[];
  /** For not_evaluable (`no_data` | `no_shapes`) / error — why it couldn't judge. */
  reason?: string;
}

/** Terminal shape of GET /rules/dry-run/jobs/{id} — mirrors ImportJobOutput. */
export interface DryRunJobOutput {
  jobId: string;
  status: "pending" | "running" | "completed" | "failed";
  error?: string;
  results?: DryRunRuleResult[];
  warnings?: string[];
}

// ── CRUD ────────────────────────────────────────────────────────────────

export function useListRules(
  namespaceId: string,
  opts?: { kind?: RuleKind; status?: RuleStatus },
) {
  const client = useApiClient();
  return useQuery<ListRulesOutput, Error>({
    queryKey: ["rules", namespaceId, opts?.kind, opts?.status],
    // Every page: the table, the Active and Pending counts and the Publish gate
    // all need the whole set, and a page holds at most 200 rules.
    queryFn: async () => {
      let first: ListRulesOutput | undefined;
      const rules = await collectAllPages("ListRules", async (nextToken) => {
        const params = new URLSearchParams();
        if (opts?.kind) params.set("kind", opts.kind);
        if (opts?.status) params.set("status", opts.status);
        if (nextToken) params.set("nextToken", nextToken);
        const q = params.toString();
        const page = await client.get<ListRulesOutput>(
          `/namespaces/${namespaceId}/rules${q ? `?${q}` : ""}`,
        );
        first ??= page;
        return { items: page.rules ?? [], nextToken: page.nextToken };
      });
      return {
        rules,
        publishedOutsideRules: first?.publishedOutsideRules === true,
        ontologyRemoved: first?.ontologyRemoved === true,
      };
    },
    enabled: !!namespaceId,
    // A 403 won't change on retry; fail at once so the page can say so
    // instead of spinning through the retries.
    retry: (failureCount, error) =>
      !(error instanceof ApiError && error.status === 403) && failureCount < 3,
  });
}

export function useGetRule(namespaceId: string, ruleId: string) {
  const client = useApiClient();
  return useQuery<{ rule: Rule }, Error>({
    queryKey: ["rules", namespaceId, ruleId],
    queryFn: () =>
      client.get<{ rule: Rule }>(`/namespaces/${namespaceId}/rules/${ruleId}`),
    enabled: !!namespaceId && !!ruleId,
    // The edit form fills from this once: a refetch when the window regains
    // focus would bring a newer version into a form that may hold unsaved edits.
    refetchOnWindowFocus: false,
  });
}

/**
 * Compile a single Rule to its SHACL (Turtle) on demand (GET
 * /rules/{ruleId}/turtle). Lets the editor show an EDITABLE SHACL view of a
 * spec-based Rule (e.g. an LLM_INFERRED one) that has no materialized `turtle`
 * yet — the engine compiles its spec with the same compilers publish uses, so
 * the Turtle shown is exactly what would be enforced. Persists nothing. Pass
 * `enabled: false` to skip the call for checks that already carry turtle.
 */
export function useGetRuleTurtle(
  namespaceId: string,
  ruleId: string,
  enabled: boolean,
) {
  const client = useApiClient();
  return useQuery<{ turtle: string }, Error>({
    queryKey: ["ruleTurtle", namespaceId, ruleId],
    queryFn: () =>
      client.get<{ turtle: string }>(
        `/namespaces/${namespaceId}/rules/${ruleId}/turtle`,
      ),
    enabled: !!namespaceId && !!ruleId && enabled,
    // The compiled Turtle is derived from the stored spec; it only changes when
    // the rule is edited (which invalidates ["rules", ns, id] anyway). No need
    // to refetch aggressively.
    staleTime: 60_000,
    retry: false,
  });
}

export function useCreateRule(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();
  return useMutation<MutateRuleOutput, Error, RuleInput>({
    mutationFn: (input) =>
      client.post<MutateRuleOutput>(`/namespaces/${namespaceId}/rules`, input),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["rules", namespaceId] });
    },
  });
}

export function useUpdateRule(namespaceId: string, ruleId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["rules", namespaceId] });
    queryClient.invalidateQueries({
      queryKey: ["rules", namespaceId, ruleId],
    });
  };
  return useMutation<MutateRuleOutput, Error, UpdateRuleBody>({
    mutationFn: (input) =>
      client.put<MutateRuleOutput>(
        `/namespaces/${namespaceId}/rules/${ruleId}`,
        input,
      ),
    onSuccess: refresh,
    // A 409 `rule_changed` means the rule changed since it was loaded: fetch
    // the current one.
    onError: (error) => {
      if (isStaleRuleError(error)) refresh();
    },
  });
}

export function useDeleteRule(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();
  return useMutation<void, Error, string>({
    mutationFn: (ruleId: string) =>
      client.del<void>(`/namespaces/${namespaceId}/rules/${ruleId}`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["rules", namespaceId] });
    },
  });
}

/**
 * Generate a draft rule from a one-sentence NL description (POST
 * /rules/draft). Persists NOTHING — returns {spec, turtle, enforceable,
 * warnings, modelId} for the form to drop into the editable Turtle box.
 */
export function useDraftRule(namespaceId: string) {
  const client = useApiClient();
  return useMutation<DraftRuleOutput, Error, DraftRuleInput>({
    mutationFn: (input) =>
      client.post<DraftRuleOutput>(
        `/namespaces/${namespaceId}/rules/draft`,
        input,
      ),
  });
}

/** Review shortcut: enable (active) or disable a pending/inferred/imported Rule. */
export function useReviewRule(namespaceId: string, ruleId: string) {
  const update = useUpdateRule(namespaceId, ruleId);
  return {
    ...update,
    approve: () => update.mutateAsync({ status: "active" }),
    reject: () => update.mutateAsync({ status: "disabled" }),
  };
}

// ── Publish ───────────────────────────────────────────────────────────────

export function usePublishRules(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();
  // `confirmEmpty`: the steward confirmed that publishing with no Active rule
  // removes every applied rule. The API refuses such a publish without it.
  return useMutation<PublishRulesOutput, Error, { confirmEmpty?: boolean }>({
    mutationFn: ({ confirmEmpty } = {}) =>
      client.post<PublishRulesOutput>(
        `/namespaces/${namespaceId}/rules/publish`,
        confirmEmpty ? { confirmEmpty: true } : {},
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["rules", namespaceId] });
    },
  });
}

// ── Inference (namespace-level) ─────────────────────────────────────────────

export function useInferRules(namespaceId: string) {
  const client = useApiClient();
  return useMutation<JobHandle, Error, void>({
    mutationFn: () =>
      client.post<JobHandle>(`/namespaces/${namespaceId}/rules/infer`, {}),
  });
}

/**
 * A jobId state that survives navigation by mirroring into sessionStorage,
 * keyed per namespace + job kind. An async infer/import kicked off, then left
 * by navigating away, is otherwise orphaned — the component remounts with a
 * null jobId and the running job's outcome is invisible. Rehydrating the id
 * lets the poller pick the job back up (the GET job route is still valid until
 * the server evicts it). The stored id is cleared when set back to null (e.g.
 * on modal reset), so a finished flow doesn't resurrect a stale alert.
 */
export function usePersistentJobId(
  kind: "infer" | "import" | "dryRun" | "inferDismissed" | "dryRunDismissed",
  namespaceId: string,
): [string | null, (id: string | null) => void] {
  const key = `coa.rules.${kind}Job.${namespaceId}`;
  const read = (): string | null => {
    if (!namespaceId || typeof window === "undefined") return null;
    try {
      return window.sessionStorage.getItem(key);
    } catch {
      return null;
    }
  };
  const [jobId, setJobIdState] = React.useState<string | null>(read);

  // Re-read when the namespace changes (same component, different route param).
  React.useEffect(() => {
    setJobIdState(read());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  const setJobId = React.useCallback(
    (id: string | null) => {
      setJobIdState(id);
      try {
        if (id) window.sessionStorage.setItem(key, id);
        else window.sessionStorage.removeItem(key);
      } catch {
        // sessionStorage unavailable (private mode / SSR) — in-memory state
        // still works for the current mount; persistence is best-effort.
      }
    },
    [key],
  );

  return [jobId, setJobId];
}

// Polling safety rails shared by the job-status hooks. Without a cap a job the
// backend never transitions out of "running" would poll forever; the backoff
// keeps early polls responsive while easing off a long-running job.
const POLL_BASE_MS = 5000;
const POLL_MAX_MS = 30_000;
/** Hard stop: after this many polls we stop refetching even if still running. */
export const POLL_MAX_ATTEMPTS = 60;

// Async-job status is vocab-mixed across flows after the durability refactor:
// infer/import use the Metrics-aligned IN_PROGRESS/COMPLETED/FAILED, while
// dry-run stays on the legacy lowercase pending/running/completed/failed (it is
// still in-memory and out of scope). These predicates normalize both so the
// shared poller's terminal/in-progress logic stays identical across flows.
export function isJobInProgress(status?: string): boolean {
  return (
    status === "IN_PROGRESS" || status === "pending" || status === "running"
  );
}
export function isJobTerminal(status?: string): boolean {
  return (
    status === "COMPLETED" ||
    status === "FAILED" ||
    status === "completed" ||
    status === "failed"
  );
}

/** Exponential-with-ceiling backoff for the Nth poll (0-indexed). Exported for test. */
export function pollBackoffMs(attempt: number): number {
  const ms = POLL_BASE_MS * 2 ** Math.floor(attempt / 4);
  return Math.min(ms, POLL_MAX_MS);
}

/** A polled job query plus whether polling stopped at the attempt cap. */
export type JobQuery<T> = ReturnType<typeof useQuery<T, Error>> & {
  /**
   * True once polling has stopped at POLL_MAX_ATTEMPTS while the job is STILL
   * non-terminal. The job may yet finish server-side, but the UI is no longer
   * watching — callers must render a "still working, check back" affordance and
   * offer a manual refresh instead of spinning forever. False in every terminal
   * state (completed/failed) and while polling is still live.
   */
  pollExhausted: boolean;
};

/**
 * Shared poller for the async Rule jobs (infer + import). Polls `path` with
 * capped exponential backoff, invalidates the rules list once on a terminal
 * status, and reports `pollExhausted` when the cap is hit while still running.
 * Both job hooks delegate here so the safety rails and the dead-end signal stay
 * identical across flows.
 */
function useRulesJobPoller<T extends { status?: string }>(
  queryKey: string,
  namespaceId: string,
  jobId: string | null,
  path: string,
): JobQuery<T> {
  const client = useApiClient();
  const queryClient = useQueryClient();
  const [pollExhausted, setPollExhausted] = React.useState(false);
  React.useEffect(() => {
    setPollExhausted(false);
  }, [jobId]);

  const query = useQuery<T, Error>({
    queryKey: [queryKey, namespaceId, jobId],
    queryFn: () => client.get<T>(path),
    enabled: !!namespaceId && !!jobId,
    refetchInterval: (q) => {
      const status = q.state.data?.status;
      // A first fetch that failed leaves no status yet; keep polling (it counts
      // toward the cap) rather than giving up on a job that is likely running.
      const firstFetchFailed =
        status === undefined && q.state.errorUpdateCount > 0;
      if (!isJobInProgress(status) && !firstFetchFailed) return false;
      // Count the polls from the query's own state. React Query also evaluates
      // this callback whenever the component re-renders, so a counter kept here
      // would count renders and stop polling early. The query key includes the
      // job id, so a new job starts again from zero.
      const polls = q.state.dataUpdateCount + q.state.errorUpdateCount;
      if (polls > POLL_MAX_ATTEMPTS) {
        // Defer the state update out of render so React doesn't warn about
        // setState-in-render.
        setTimeout(() => setPollExhausted(true), 0);
        return false;
      }
      return pollBackoffMs(Math.max(0, polls - 1));
    },
  });

  // Invalidate the rules list once, when the job reaches a terminal state, via
  // an effect keyed on the observed status — rather than as a side effect inside
  // refetchInterval (which runs on the scheduler and can fire before the cache
  // settles). The effect de-dupes naturally: it only acts on a terminal status
  // and the query key changes with jobId.
  const status = query.data?.status;
  React.useEffect(() => {
    if (isJobTerminal(status)) {
      queryClient.invalidateQueries({ queryKey: ["rules", namespaceId] });
    }
  }, [status, namespaceId, queryClient]);

  return { ...query, pollExhausted };
}

export function useInferRulesJob(
  namespaceId: string,
  jobId: string | null,
): JobQuery<InferJobOutput> {
  return useRulesJobPoller<InferJobOutput>(
    "checksInferJob",
    namespaceId,
    jobId,
    `/namespaces/${namespaceId}/rules/infer/jobs/${jobId}`,
  );
}

// ── File import → auto-generate rules for review ────────────────────────────

/** Upload a file to S3 via presigned URL, then import → pending-review rules. */
export function useImportRulesFile(namespaceId: string) {
  const client = useApiClient();
  return useMutation<ImportRulesOutput, Error, File>({
    mutationFn: async (file: File) => {
      const { uploadUrl, s3Key } = await client.post<{
        uploadUrl: string;
        s3Key: string;
      }>(`/namespaces/${namespaceId}/rules/import/upload-url`, {
        filename: file.name,
      });
      const uploadResponse = await fetch(uploadUrl, {
        method: "PUT",
        body: file,
        // Use the browser-reported MIME type; fall back to a generic binary
        // type when the browser can't determine one (file.type is "" for some
        // extensions / OSes) so the PUT never sends an empty Content-Type.
        headers: { "Content-Type": file.type || "application/octet-stream" },
      });
      if (!uploadResponse.ok) {
        throw new Error(`S3 upload failed: ${uploadResponse.status}`);
      }
      return client.post<ImportRulesOutput>(
        `/namespaces/${namespaceId}/rules/import`,
        { s3Key },
      );
    },
    // NOTE: do NOT invalidate the checks list here. For documents the POST
    // resolves at 202 "pending" — the LLM extraction is still running, so no
    // checks exist yet. The import-job poller (useImportRulesJob) invalidates
    // once the job reaches a terminal state, same as the infer flow. For the
    // synchronous CSV/Turtle path the POST returns "completed" and the poller
    // also fires on that terminal status, so the list still refreshes.
  });
}

/**
 * Poll GET /rules/import/jobs/{id} until terminal — mirrors useInferRulesJob.
 * Drives the modal's "working…" state and the success/failure feedback for the
 * async document-import path (and the sync path, which starts already
 * "completed"). Without this the modal closed on the 202 and background
 * success/failure was invisible. Exposes `pollExhausted` so a job that never
 * reaches a terminal state before the poll cap stops spinning and offers a
 * manual refresh instead.
 */
export function useImportRulesJob(
  namespaceId: string,
  jobId: string | null,
): JobQuery<ImportJobOutput> {
  return useRulesJobPoller<ImportJobOutput>(
    "checksImportJob",
    namespaceId,
    jobId,
    `/namespaces/${namespaceId}/rules/import/jobs/${jobId}`,
  );
}

// ── Dry-run: validate a Rule against sampled data (authoring-time) ──────────

/**
 * Kick off a non-destructive dry-run. Omit `ruleId` to validate every
 * PENDING_REVIEW Rule in the namespace (the reviewer-queue batch sweep); pass a
 * `ruleId` to preview one Rule. Resolves to a job handle to poll. The Rule's
 * status/published artifact is NEVER mutated — this only reads sampled data.
 *
 * Deliberately does NOT invalidate the rules list: a dry-run changes no Rule,
 * so there is nothing to refetch (unlike infer/import which create Rules).
 */
export function useDryRunRules(namespaceId: string) {
  const client = useApiClient();
  return useMutation<JobHandle, Error, { ruleId?: string } | void>({
    mutationFn: (vars) =>
      client.post<JobHandle>(`/namespaces/${namespaceId}/rules/dry-run`, {
        ruleId: vars && "ruleId" in vars ? vars.ruleId : undefined,
      }),
  });
}

/**
 * Poll GET /rules/dry-run/jobs/{id} until terminal — mirrors
 * useInferRulesJob/useImportRulesJob and reuses the shared poller, so the
 * poll-cap / backoff / `pollExhausted` dead-end signal stay identical across all
 * three async Rule flows. `results` carries the per-Rule four-state outcome.
 */
export function useDryRunRulesJob(
  namespaceId: string,
  jobId: string | null,
): JobQuery<DryRunJobOutput> {
  return useRulesJobPoller<DryRunJobOutput>(
    "checksDryRunJob",
    namespaceId,
    jobId,
    `/namespaces/${namespaceId}/rules/dry-run/jobs/${jobId}`,
  );
}
