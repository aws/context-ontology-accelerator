// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AppMessage } from "../../i18n/appMessages";
import type { AppTranslate } from "../../i18n/LocaleProvider";
import { isRecord } from "@utils/type-guards";

/**
 * Canonical trace step taxonomy → human-readable labels.
 *
 * Single source of truth shared by every trace UI surface.
 *
 * Step IDs follow the `<tier>.<action>` taxonomy emitted by the Python
 * serve layer. Keep this in sync with the backend trace.record() call sites.
 */

/** Short, present-tense labels shown while a step is the current/live step. */
export const STEP_LABELS: Readonly<Record<string, AppMessage>> = {
  "t1.metric_match": "Searching metric catalog",
  "t1.execute": "Running query",
  "t1.evaluate": "Evaluating with COA EvaluateMetrics",
  "t1.graph_match": "Matching graph segments",
  "t1.governed_match": "Matching the governed catalog",
  "query.embed": "Embedding query",
  "routing.select": "Routing query",
  // Steps the routed plans add: the hybrid plan's report checks, and deep
  // reasoning's first pass (document search and prefetched results).
  "hybrid.verify": "Checking each record's report",
  find_documents_preload: "Finding relevant documents",
  prefetch_metric: "Fetching the governed metric",
  prefetch_sql: "Running a first query",
  prefetch_sql_late: "Running a first query",
  prefetch_read_documents: "Reading documents",
  prefetch_done: "Gathering first results",
  "t2.sql.generate": "Generating SQL",
  "t2.sql.execute": "Running query",
  "t2.vkg.context": "Loading ontology context",
  "t2.vkg.translate": "Translating to SPARQL",
  "t2.vkg.validate": "Validating query",
  "t2.vkg.compile": "Translating SPARQL to SQL",
  "t2.vkg.retry": "Retrying translation",
  "t2.vkg.execute": "Running knowledge graph query",
  // Native SPARQL against an RDF_SPARQL graph source (no VKG, no SQL).
  "t2.sparql.context": "Loading graph ontology context",
  "t2.sparql.translate": "Translating to SPARQL",
  "t2.sparql.validate": "Validating query",
  "t2.sparql.firewall": "Checking query safety",
  "t2.sparql.execute": "Querying the graph",
  "t2.dropped": "Tier 2 result not used (low confidence)",
  "t3.retrieve": "Searching knowledge sources",
  "t3.vector_search": "Searching knowledge base",
  "t3.graph_traverse": "Traversing knowledge graph",
  "t3.synthesize": "Synthesizing answer",
  "t3.guardrail": "Applying guardrail",
  "response.assemble": "Assembling response",
  shacl_validate: "Checking rules",
  shacl_blocking: "Withholding non-conforming rows",
  // Deep-reasoning mode (options.mode="deep-reasoning"). These IDs are emitted bare
  // — without a `t1./t2./t3.` prefix — by the reasoning loop, so they must be listed
  // explicitly or the whole deep-reasoning trace renders unlabeled. The IDs keep
  // their `agentic_` prefix: they are the backend's own step taxonomy, not a
  // user-facing label.
  agentic_session_start: "Planning approach",
  decompose: "Breaking down the question",
  subquestion_start: "Working on a sub-question",
  next_step_select: "Choosing the next tool",
  tools_gated: "Selecting applicable tools",
  ontology_resolved: "Loading ontology",
  ontology_edge_filter: "Focusing the graph traversal",
  present_edges_discovered: "Discovering relationships",
  exploration_branch: "Following up a lead",
  no_progress_step: "Trying a different approach",
  ad_hoc_query: "Running a custom query",
  agentic_working_answer: "Drafting an answer",
  agentic_final_semantic_search: "Final knowledge-base sweep",
  agentic_retrieval_stop: "Finishing retrieval",
  // Stop-signal checks (DEEP_REASONING_* stop knobs). stop_signals is recorded
  // per model reply when telemetry is on or a threshold is set.
  stop_signals: "Checking stop signals",
  subquestion_stop: "Finishing a sub-question",
  sufficiency_confidence_hold: "Confidence too low, continuing",
  answer_stability: "Checking answer stability",
  llm_synthesize: "Synthesizing answer",
};

/** Noun-phrase labels shown in the detailed execution plan (RationalePanel). */
export const STEP_DISPLAY_NAMES: Readonly<Record<string, AppMessage>> = {
  "t1.metric_match": "Match metric",
  "t1.authorize": "Cedar authorize",
  "t1.firewall": "SQL Firewall",
  "t1.execute": "Execute metric query",
  "t1.evaluate": "COA EvaluateMetrics",
  "t1.graph_match": "Match graph segments",
  "t1.governed_match": "Governed call",
  "t1.catalog": "Governed catalog",
  "t1.match": "Match",
  "t1.choose": "Choose subject",
  "query.embed": "Embed query",
  "routing.select": "Route intent",
  "hybrid.verify": "Check reports",
  find_documents_preload: "Find documents",
  "t2.sql.generate": "Generate SQL",
  "t2.sql.authorize": "Cedar authorize",
  "t2.sql.firewall": "SQL Firewall",
  "t2.sql.execute": "Execute SQL",
  "t2.sql.vote": "Vote across SQL candidates",
  "t2.vkg.context": "Assemble ontology context",
  "t2.vkg.translate": "Generate SPARQL",
  "t2.vkg.validate": "Validate SPARQL",
  "t2.vkg.compile": "Translate SPARQL → SQL",
  "t2.vkg.retry": "Retry SPARQL translation",
  "t2.vkg.authorize": "Cedar authorize",
  "t2.vkg.firewall": "SQL Firewall",
  "t2.vkg.execute": "Execute SQL via VKG",
  "t2.sql.failed": "NL→SQL strategy failed",
  "t2.vkg.failed": "VKG strategy failed",
  "t2.sparql.context": "Assemble graph ontology context",
  "t2.sparql.translate": "Generate SPARQL",
  "t2.sparql.validate": "Validate SPARQL",
  "t2.sparql.firewall": "SPARQL Firewall",
  "t2.sparql.execute": "Execute SPARQL on graph",
  "t2.sparql.failed": "NL→SPARQL strategy failed",
  "t2.strategy_selected": "Strategy selected",
  "t2.dropped": "Tier 2 result not used (low confidence)",
  "t3.retrieve": "Parallel retrieval",
  "t3.vector_search": "Vector search",
  "t3.graph_traverse": "Graph traversal",
  "t3.catalog_context": "Catalog context",
  "t3.synthesize": "Synthesize response",
  "t3.guardrail": "Bedrock guardrail",
  // Client-side only — emitted by use-playground-chat.ts, not the Python backend.
  "response.assemble": "Assemble response",
  // runtime SHACL validation of result rows (informational, non-blocking).
  shacl_validate: "Rule validation",
  // per-request blocking mode — withholds violating rows.
  shacl_blocking: "Rule blocking",
  // Legacy ID from the graphrag lexical-baseline retrieval path (not migrated
  // to the t3.* taxonomy); labeled explicitly so it doesn't fall back to raw.
  lexical_baseline_retrieve: "Lexical retrieval",
};

/**
 * Compact trace panel/table labels. Unknown step IDs use the generic fallback.
 */
const TRACE_STEP_NAMES = {
  "t1.metric_match": "Metric Match",
  "t1.authorize": "Authorize",
  "t1.firewall": "Firewall",
  "t1.execute": "Execute",
  "query.embed": "Embed",
  "routing.select": "Select",
  "t2.sql.generate": "Sql Generate",
  "t2.sql.authorize": "Sql Authorize",
  "t2.sql.firewall": "Sql Firewall",
  "t2.sql.execute": "Sql Execute",
  "t2.sql.vote": "Sql Vote",
  "t2.sql.failed": "Sql Failed",
  "t2.vkg.context": "Vkg Context",
  "t2.vkg.translate": "Vkg Translate",
  "t2.vkg.validate": "Vkg Validate",
  "t2.vkg.compile": "Vkg Compile",
  "t2.vkg.retry": "Vkg Retry",
  "t2.vkg.authorize": "Vkg Authorize",
  "t2.vkg.firewall": "Vkg Firewall",
  "t2.vkg.execute": "Vkg Execute",
  "t2.vkg.failed": "Vkg Failed",
  "t2.strategy_selected": "Strategy Selected",
  "t2.dropped": "Tier 2 result not used (low confidence)",
  "t3.retrieve": "Retrieve",
  "t3.vector_search": "Vector Search",
  "t3.graph_traverse": "Graph Traverse",
  "t3.catalog_context": "Catalog Context",
  "t3.synthesize": "Synthesize",
  "t3.guardrail": "Guardrail",
  "response.assemble": "Response Assemble",
  lexical_baseline_retrieve: "Lexical Baseline Retrieve",
  agentic_session_start: "Agentic Session Start",
  decompose: "Decompose",
  subquestion_start: "Subquestion Start",
  next_step_select: "Next Step Select",
  tools_gated: "Tools Gated",
  ontology_resolved: "Ontology Resolved",
  ontology_edge_filter: "Ontology Edge Filter",
  present_edges_discovered: "Present Edges Discovered",
  exploration_branch: "Exploration Branch",
  no_progress_step: "No Progress Step",
  ad_hoc_query: "Ad Hoc Query",
  agentic_working_answer: "Agentic Working Answer",
  agentic_final_semantic_search: "Agentic Final Semantic Search",
  agentic_retrieval_stop: "Agentic Retrieval Stop",
  stop_signals: "Stop Signals",
  subquestion_stop: "Subquestion Stop",
  sufficiency_confidence_hold: "Sufficiency Confidence Hold",
  answer_stability: "Answer Stability",
  llm_synthesize: "Llm Synthesize",
} satisfies Record<string, AppMessage>;

/**
 * Labels for a strategy step serve records with status `deferred`: the engine's
 * low-confidence result was kept as a fallback, so "strategy failed" is wrong.
 */
const DEFERRED_STEP_NAMES: Readonly<Record<string, AppMessage>> = {
  "t2.sql.failed": "NL→SQL result kept as fallback",
  "t2.vkg.failed": "VKG result kept as fallback",
  "t2.sparql.failed": "NL→SPARQL result kept as fallback",
};

/** The deferred-step label, when the step was deferred and has one. */
function deferredStepName(
  stepId: string,
  status: string | undefined,
): AppMessage | undefined {
  return status === "deferred" ? DEFERRED_STEP_NAMES[stepId] : undefined;
}

export function localizeLiveStep(t: AppTranslate, stepId: string): string {
  const message = STEP_LABELS[stepId as keyof typeof STEP_LABELS];
  return message ? t(message) : humanizeStepId(stepId);
}

export function localizeDisplayStep(
  t: AppTranslate,
  stepId: string,
  status?: string,
): string {
  const message =
    deferredStepName(stepId, status) ??
    STEP_DISPLAY_NAMES[stepId as keyof typeof STEP_DISPLAY_NAMES];
  return message ? t(message) : humanizeStepId(stepId);
}

export function localizeTraceStep(
  t: AppTranslate,
  stepId: string,
  status?: string,
): string {
  const deferred = deferredStepName(stepId, status);
  if (deferred) return t(deferred);
  // SHACL steps carry a curated display label (STEP_DISPLAY_NAMES) rather than
  // the compact trace name; TRACE_STEP_NAMES intentionally omits them so the one
  // reviewed wording ("Rule validation") is the single source of truth.
  if (isShaclStep(stepId)) {
    const curated: AppMessage | undefined = STEP_DISPLAY_NAMES[stepId];
    if (curated) return t(curated);
  }
  const message = TRACE_STEP_NAMES[stepId as keyof typeof TRACE_STEP_NAMES];
  return message ? t(message) : humanizeStepId(stepId);
}

/**
 * Trace step status → label. Same words as the Rationale panel's step list, so
 * one step reads the same in the panel and on the Trace detail page; the
 * colour comes from {@link mapTraceStatus}.
 */
const TRACE_STATUS_LABELS: Readonly<Record<string, AppMessage>> = {
  success: "Resolved",
  succeeded: "Resolved",
  ok: "Resolved",
  allow: "Resolved",
  completed: "Resolved",
  skipped: "Skipped",
  miss: "Skipped",
  empty: "Empty",
  error: "Error",
  denied: "Denied",
  failed: "Failed",
  deferred: "Deferred",
  retry: "Retried",
  retrying: "Retrying",
  timeout: "Timed out",
  degraded: "Degraded",
  multi_metric_bypass: "Skipped",
  residual_qualifier_bypass: "Skipped",
};

/** A trace step status in the reader's locale; unknown statuses stay raw. */
export function localizeTraceStatus(t: AppTranslate, status: string): string {
  const message = Object.prototype.hasOwnProperty.call(
    TRACE_STATUS_LABELS,
    status,
  )
    ? TRACE_STATUS_LABELS[status]
    : undefined;
  return message ? t(message) : status;
}

/**
 * Steps hidden from the inline TracePanel summary unless they failed/denied —
 * internal plumbing not useful to end users on the happy path.
 */
export const HIDDEN_UNLESS_DENIED = new Set<string>([
  "query.embed",
  "routing.select",
  "t2.vkg.context",
  "t2.vkg.validate",
  "t3.catalog_context",
  "t1.authorize",
  "t1.firewall",
  "t2.sql.authorize",
  "t2.sql.firewall",
  "t2.vkg.authorize",
  "t2.vkg.firewall",
  "t2.sparql.context",
  "t2.sparql.validate",
  "t2.sparql.firewall",
  "t2.strategy_selected",
  "t3.guardrail",
]);

/** Authorization (Cedar) step IDs across all tiers — for boundary controls. */
export const CEDAR_STEP_IDS = new Set<string>([
  "t1.authorize",
  "t2.sql.authorize",
  "t2.vkg.authorize",
]);

/**
 * Query-firewall step IDs across all tiers — for boundary controls. Includes
 * the SPARQL firewall, which gates native graph queries the way the SQL
 * firewall gates SQL; label the badge with {@link firewallLabel}.
 */
export const FIREWALL_STEP_IDS = new Set<string>([
  "t1.firewall",
  "t2.sql.firewall",
  "t2.vkg.firewall",
  "t2.sparql.firewall",
]);

/**
 * True when the answer came from a native SPARQL query against an RDF_SPARQL
 * graph source (the t2.sparql.execute step succeeded) rather than from SQL.
 */
export function isGraphAnswer(
  trace: ReadonlyArray<{ step: string; status: string }>,
): boolean {
  return trace.some(
    (s) =>
      s.step === "t2.sparql.execute" && mapTraceStatus(s.status) === "success",
  );
}

/** Badge label for the firewall step that ran: SPARQL for a graph answer, else SQL. */
export function firewallLabel(stepId: string | undefined): string {
  return stepId === "t2.sparql.firewall" ? "SPARQL Firewall" : "SQL Firewall";
}

/** Bedrock Guardrail step IDs — for boundary controls. Only Tier-3 today. */
export const GUARDRAIL_STEP_IDS = new Set<string>(["t3.guardrail"]);

/** Parallel retrieval group ID — children have parallelGroup set to this value. */
export const PARALLEL_RETRIEVE_GROUP = "t3.retrieve";

/** Step IDs rendered as indented children under the t3.retrieve group. */
export const RETRIEVE_CHILD_STEPS = new Set<string>([
  "t3.vector_search",
  "t3.graph_traverse",
]);

/** Title-case a raw step ID when no explicit label exists. */
export function humanizeStepId(stepId: string): string {
  return stepId
    .replace(/^t[123]\./i, "")
    .replace(/\./g, " ")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

/**
 * Tier-2 strategy families, keyed by their trace step prefix. NL→SQL generates
 * SQL; VKG (Ontop) generates SPARQL and compiles it to SQL; NL→SPARQL (graph)
 * runs SPARQL directly against an RDF_SPARQL graph source.
 */
const TIER2_FAMILIES: ReadonlyArray<{ prefix: string; label: string }> = [
  { prefix: "t2.sql.", label: "NL→SQL" },
  { prefix: "t2.vkg.", label: "VKG (Ontop)" },
  { prefix: "t2.sparql.", label: "NL→SPARQL (graph)" },
];

/** The Tier-2 strategy families whose steps appear in ``trace``, in display order. */
export function tier2FamiliesIn(
  trace: readonly { step: string }[],
): ReadonlyArray<{ prefix: string; label: string }> {
  return TIER2_FAMILIES.filter((f) =>
    trace.some((s) => s.step.startsWith(f.prefix)),
  );
}

/**
 * Title for a Tier 2 result, naming every strategy that ran. Shared by the
 * Rationale panel and the Trace detail page so both name the strategy the same way.
 */
export function tier2Title(
  t: AppTranslate,
  trace: readonly { step: string }[],
): string {
  const strategies = tier2FamiliesIn(trace).map((f) => f.label);
  return strategies.length
    ? t("Tier 2 — Structured Query ({strategies})", {
        strategies: strategies.join(" + "),
      })
    : t("Tier 2 — Structured Query");
}

/**
 * Resolve a display label for a trace step: prefer the curated noun-phrase in
 * STEP_DISPLAY_NAMES, then the live label, else a humanized fallback. Used by
 * the trace surfaces so curated steps (e.g. shacl_validate → "Rule
 * validation") never fall back to a raw title-cased ID.
 */
export function stepLabel(stepId: string): string {
  return (
    STEP_DISPLAY_NAMES[stepId] ?? STEP_LABELS[stepId] ?? humanizeStepId(stepId)
  );
}

/**
 * True for any SHACL trace step. Every trace surface must treat these specially
 * (curated label + warning-aware status), so keep the membership test HERE rather
 * than repeating `step.step === "shacl_validate"` inline — an inline check silently
 * excluded `shacl_blocking`, which then rendered green while withholding rows.
 */
export function isShaclStep(stepId: string): boolean {
  return stepId === "shacl_validate" || stepId === "shacl_blocking";
}

/**
 * Status for a SHACL trace step. The backend reports status="success" for BOTH
 * SHACL steps even when the outcome is degraded:
 *   - shacl_validate: conformance warnings are informational/non-blocking
 *   - shacl_blocking: rows were WITHHELD from the answer
 * A plain mapTraceStatus would show green in both cases. Surface an amber
 * "warning" instead so a degraded result is visible at a glance.
 *
 * Pass the relevant count for the step: warning count for shacl_validate,
 * withheld-row count for shacl_blocking. Use shaclStepCount() to derive it.
 */
export function shaclStepStatus(
  status: string,
  warningCount: number,
): TraceStatusType {
  if (status === "success" && warningCount > 0) return "warning";
  return mapTraceStatus(status);
}

/**
 * The count that makes a SHACL step "degraded", read off the step itself so no
 * caller has to know which field matters for which step.
 */
export function shaclStepCount(step: {
  step: string;
  detail?: string | Record<string, unknown> | null;
  conformanceWarnings?: unknown[] | null;
}): number {
  if (step.step === "shacl_blocking") {
    const d = step.detail;
    const rec =
      typeof d === "string"
        ? (() => {
            try {
              const parsed: unknown = JSON.parse(d);
              return isRecord(parsed) ? parsed : undefined;
            } catch {
              return undefined;
            }
          })()
        : (d ?? undefined);
    const withheld = rec?.["rowsWithheld"];
    return typeof withheld === "number" ? withheld : 0;
  }
  return (step.conformanceWarnings ?? []).length;
}

/**
 * The routing plan the request took, read from the `planType` recorded on the
 * top-level `routing.select` trace step (serve `_record_routing_select`). One
 * of `single_tier` / `agentic` / `compound` / `task` / `clarify` / `no_source`,
 * or `undefined` when no routing step is present (a pinned request, or a trace
 * recorded without it). A compound or task plan records a nested `routing.select`
 * per part, so the FIRST one — the top-level plan — is the one read here.
 */
export function routingPlanType(
  trace: readonly { step: string; detail?: string | Record<string, unknown> }[],
): string | undefined {
  const detail = trace.find((s) => s.step === "routing.select")?.detail;
  if (detail && typeof detail === "object") {
    const planType = detail.planType;
    if (typeof planType === "string") return planType;
  }
  return undefined;
}

/** The signals a tier-0 result carries that identify what it actually is. */
export interface ZeroTierSignals {
  readonly guardrailBlocked?: boolean;
  /** A follow-up returned instead of an answer; its presence is enough. */
  readonly clarification?: unknown;
  /** Part or step answers of a compound or task answer. */
  readonly subAnswers?: readonly unknown[];
}

const PLAN_TYPE_LABELS: Readonly<Record<string, AppMessage>> = {
  task: "Task plan",
  compound: "Compound answer",
  clarify: "Follow-up question",
  no_source: "No matching source",
};

/**
 * What a tier-0 result actually is. serve returns tier 0 for every answer that
 * did not resolve at a single tier — a blocked answer, a clarification, a
 * compound answer or a task plan (orchestrator `_composite_response`,
 * router/clarify `clarification_result`) — and the web defaults a restored chat
 * to tier 0, so "Tier 0" is never a real resolution. Derive the real label from
 * the fields the response already carries, preferring the routing plan type on
 * the `routing.select` trace step. Returns `null` when nothing identifies the
 * answer (e.g. a restored turn with no stored routing trace), so the caller can
 * show a neutral placeholder rather than a misleading tier.
 */
export function zeroTierResolution(
  t: AppTranslate,
  signals: ZeroTierSignals,
  trace: readonly { step: string; detail?: string | Record<string, unknown> }[],
): string | null {
  if (signals.guardrailBlocked) return t("Blocked by guardrail");
  if (signals.clarification) return t("Follow-up question");
  const planLabel = PLAN_TYPE_LABELS[routingPlanType(trace) ?? ""];
  if (planLabel) return t(planLabel);
  // No routing plan type to read (restored turn, or a pinned request). Sub-answers
  // still mark it as a multi-part answer, but without the plan type task and
  // compound can't be told apart, so name it generically.
  if (signals.subAnswers && signals.subAnswers.length > 0) {
    return t("Multi-part answer");
  }
  return null;
}

/**
 * Visual indicator type for a trace step's status. Single source of truth for
 * every trace surface (LiveSteps, TracePanel, RationalePanel) so a given status
 * always renders the same color. The return type matches both Cloudscape's
 * `StatusIndicator` `type` and `StepsProps.Status` (same union).
 */
export type TraceStatusType =
  | "success"
  | "error"
  | "warning"
  | "stopped"
  | "info";

export function mapTraceStatus(status: string): TraceStatusType {
  switch (status) {
    // The agentic controller records "succeeded".
    case "success":
    case "succeeded":
    case "completed":
    case "ok":
    case "allow":
      return "success";
    case "error":
    case "denied":
    case "failed":
      return "error";
    // unknown_tool / invalid_input are agentic per-step degradations: the planner
    // named an unregistered tool, or its inputs failed the tool's declared
    // contract. Neither is fatal (the loop continues) but both should read as
    // degradations rather than neutral info.
    case "retry":
    case "retrying":
    case "timeout":
    case "degraded":
    case "unknown_tool":
    case "invalid_input":
      return "warning";
    // Both bypasses are Tier 1 declining a question it cannot fully answer — more
    // than one metric matched, or the question carried a qualifier the matched
    // metric's fixed SQL cannot express — so Tier 2 answered instead. Routine
    // re-routing, not a degradation.
    case "skipped":
    case "miss":
    case "empty":
    case "multi_metric_bypass":
    case "residual_qualifier_bypass":
      return "stopped";
    default:
      return "info";
  }
}
