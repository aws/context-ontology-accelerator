// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Shared helpers for summarizing runtime SHACL (rule) validation
// results, used by both the inline chat TracePanel and the full TraceDetail page
// so the two surfaces stay consistent.

import type { ConformanceWarning, TraceStep } from "@app-types";
import { formatEnglishMessage, type AppMessage } from "../../i18n/appMessages";
import type { AppTranslate } from "../../i18n/LocaleProvider";

/** One violation group: a (shape, constraint-component, rule) pairing with a row count. */
export interface ShaclGroup {
  /** Short "ShapeName.path" label (plugin prefix + namespace stripped). */
  label: string;
  /** Raw SHACL constraint component local name, or "" when absent. */
  component: string;
  /** Distinct result rows that hit this (shape, component) pairing. */
  rowCount: number;
  /** Name of the steward-authored rule behind the group (free text). */
  rule?: string;
}

/** Result of checking one rule (passed, violated, or not_checked). */
export type ShaclRuleResult = "passed" | "violated" | "not_checked";

/** One rule that was checked or could not be checked. */
export interface ShaclRule {
  name: string;
  result: ShaclRuleResult;
}

/** Summary extracted from the shacl_validate trace step. */
export interface ShaclSummary {
  /** False when validation was skipped (nothing enforced). */
  ran: boolean;
  /** Skip reason value when not run (e.g. "row_cap"), else undefined. */
  skipReason?: string;
  /** Full detail record (carries reason-specific numbers like row-cap). */
  detail: Record<string, unknown>;
  /** True total number of conformance warnings (not the capped list length). */
  violationCount: number;
  constraintsChecked: number;
  rulesChecked: number;
  shapesEvaluated: number;
  /** Distinct shapes that carried at least one violation. */
  shapesWithViolations: number;
  durationMs: number;
  /** Grouped violations, exact when the backend aggregate is present. */
  groups: ShaclGroup[];
  /** True when strict-mode blocking ran and withheld ≥1 row. */
  blockingRan: boolean;
  /** Rows withheld from the response by strict-mode blocking (0 when not blocking). */
  suppressedCount: number;
  /**
   * Opt-in plain-language denial explanation (present only when the request set
   * `options.explainViolations` and validation found violations). `summary` is a
   * one-line internal technical summary; `text` is the customer-facing narrative.
   */
  explanation?: { text: string; summary: string };
  /**
   * The validation source: "tier3-graph" validates namespace INSTANCES (Tier-3
   * unstructured), everything else validates result ROWS (Tier-1/Tier-2). Drives
   * the unit noun ("instance" vs "row") so the unstructured demo never reads
   * "across 0 rows".
   */
  source?: string;
  /** Unit noun for this source: "instance" for the graph path, "row" otherwise. */
  unit: string;
  /**
   * True when some rules could not be checked on a step that ran (a plugin
   * errored or timed out), so the violations shown are from the rules that ran.
   */
  partial: boolean;
  /** Skip reason of the part that could not run, when {@link partial}. */
  partialReason?: string;
  /**
   * s1 answer-faithfulness gate (Tier-3 only): compares the synthesized answer's
   * disposition against the SHACL outcome. `verdict` is "contradictory" when the
   * answer approves an entity that failed validation, "consistent" when they
   * agree, "unverifiable" when no clear disposition could be read. Drives a
   * trust caveat on the answer when contradictory. Absent on non-graph paths.
   */
  faithfulness?: {
    verdict: "consistent" | "contradictory" | "unverifiable";
    rationale?: string;
    contradictingEntities?: string[];
  };
  /**
   * Rules applied, merged across all counted steps by name (worst result wins:
   * violated > not_checked > passed), including rules that could not be checked.
   */
  rules: ShaclRule[];
  /** True total count of rules (above the capped list length). */
  rulesTotal: number;
}

/** Shorten a shape/property URI to its local name (drops scheme + namespace). */
export function shortShapeName(uri: string): string {
  const cut = Math.max(uri.lastIndexOf("#"), uri.lastIndexOf("/"));
  return cut >= 0 && cut < uri.length - 1 ? uri.slice(cut + 1) : uri;
}

/**
 * True for a plain object we can safely index by string key. Narrows `unknown`
 * to `Record<string, unknown>` without an assertion so the frontend no-`as`
 * rule holds and malformed shapes (null, arrays, primitives) fall through to
 * safe defaults instead of throwing on property access.
 */
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Narrow an unknown to a string[] — keeps only string elements of an array. */
export function stringArray(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((e): e is string => typeof e === "string")
    : [];
}

/** Read a numeric field defensively: the value only when it is a real number. */
function numberOr(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

/**
 * Client-side grouping of raw per-row warnings by (shape, component, rule), counting
 * DISTINCT rows. Fallback for traces recorded before the backend emitted the
 * `violationsByGroup` aggregate; prefer the backend aggregate when present since
 * the raw list can be capped.
 */
export function groupViolations(warnings: ConformanceWarning[]): ShaclGroup[] {
  const groups = new Map<
    string,
    { shape: string; component: string; rule?: string; rows: Set<number> }
  >();
  for (const w of warnings) {
    const component = w.component ?? "";
    const rule = w.rule;
    const key = `${w.shape}\u0000${component}\u0000${rule ?? ""}`;
    let g = groups.get(key);
    if (!g) {
      g = { shape: w.shape, component, rule, rows: new Set<number>() };
      groups.set(key, g);
    }
    g.rows.add(w.row);
  }
  const out: ShaclGroup[] = [];
  for (const g of groups.values()) {
    out.push({
      label: shortShapeName(g.shape),
      component: g.component,
      rule: g.rule,
      rowCount: g.rows.size,
    });
  }
  out.sort((a, b) => b.rowCount - a.rowCount || a.label.localeCompare(b.label));
  return out;
}

/**
 * Read the violation count from a single shacl_validate step's detail, using the
 * SAME precedence as {@link getShaclSummary}: backend-exact `violationCount`,
 * else distinct row total across `violationsByGroup`, else the raw (possibly
 * capped) warning-list length. Never silently 0 while warnings exist. Used to
 * rank steps when a request recorded more than one validation.
 */
function stepViolationCount(step: TraceStep): number {
  const d: Record<string, unknown> = isRecord(step.detail) ? step.detail : {};
  if (typeof d.violationCount === "number") return d.violationCount;
  const rawGroups: unknown = d.violationsByGroup;
  if (Array.isArray(rawGroups)) {
    const total = rawGroups.reduce((n, g) => {
      const rec: Record<string, unknown> = isRecord(g) ? g : {};
      return n + numberOr(rec.rowCount, 0);
    }, 0);
    if (total > 0) return total;
  }
  return (step.conformanceWarnings ?? []).length;
}

/**
 * Pick the WORST shacl_validate step on a trace, NOT the first.
 *
 * A single Deep-Reasoning request records MANY `shacl_validate` steps (one per
 * structured sub-result in the agentic loop, plus the Tier-3 instance-graph
 * validation). `trace.find` returned the FIRST, so a green first step would hide
 * a later real violation under a clean badge. Rank by:
 * (1) a step that actually RAN beats a skipped one (a skip must never mask a run
 * that found violations); (2) higher violation count wins; (3) stable — the
 * earliest step breaks a tie, so a request with no violations is unchanged.
 * Returns null when there is no shacl_validate step.
 */
export function pickWorstShaclStep(trace: TraceStep[]): TraceStep | null {
  let worst: TraceStep | null = null;
  let worstRan = false;
  let worstViolations = -1;
  for (const s of trace) {
    if (s.step !== "shacl_validate") continue;
    const ran = s.status !== "skipped";
    const violations = stepViolationCount(s);
    // Prefer a ran step over a skipped one; among the same ran-ness, prefer more
    // violations. First writer wins ties (loop keeps the earliest).
    const better =
      worst === null ||
      (ran && !worstRan) ||
      (ran === worstRan && violations > worstViolations);
    if (better) {
      worst = s;
      worstRan = ran;
      worstViolations = violations;
    }
  }
  return worst;
}

function stepGroups(step: TraceStep): ShaclGroup[] {
  const d: Record<string, unknown> = isRecord(step.detail) ? step.detail : {};
  // Narrow violationsByGroup structurally (no `as` cast — the frontend rule
  // forbids assertions; read each field defensively from an unknown element).
  const rawGroups: unknown = d.violationsByGroup;
  return Array.isArray(rawGroups)
    ? rawGroups.map((g) => {
        const rec: Record<string, unknown> = isRecord(g) ? g : {};
        return {
          label: shortShapeName(typeof rec.shape === "string" ? rec.shape : ""),
          component: typeof rec.component === "string" ? rec.component : "",
          rule: typeof rec.rule === "string" ? rec.rule : undefined,
          rowCount: numberOr(rec.rowCount, 0),
        };
      })
    : groupViolations(step.conformanceWarnings ?? []);
}

/** Add up the groups of several steps by (label, component, rule). */
function mergeGroups(lists: ShaclGroup[][]): ShaclGroup[] {
  const merged = new Map<string, ShaclGroup>();
  for (const list of lists) {
    for (const g of list) {
      const key = `${g.label}\u0000${g.component}\u0000${g.rule ?? ""}`;
      const prior = merged.get(key);
      merged.set(
        key,
        prior ? { ...prior, rowCount: prior.rowCount + g.rowCount } : { ...g },
      );
    }
  }
  return [...merged.values()].sort(
    (a, b) => b.rowCount - a.rowCount || a.label.localeCompare(b.label),
  );
}

function stepPartialReason(step: TraceStep): string | undefined {
  const d: Record<string, unknown> = isRecord(step.detail) ? step.detail : {};
  if (d.partial !== true && step.status !== "partial") return undefined;
  if (typeof d.partialError === "string") return d.partialError;
  if (typeof d.partialReason === "string") return d.partialReason;
  return "validator_error";
}

/**
 * Build a ShaclSummary from the shacl_validate trace step. Prefers the backend
 * `violationsByGroup` aggregate (exact even when the raw warning list is capped)
 * and falls back to client-side grouping of `conformanceWarnings`. Returns null
 * when there is no shacl_validate step.
 *
 * When a request recorded MULTIPLE shacl_validate steps (Deep Reasoning runs one
 * per structured sub-result plus the Tier-3 instance-graph pass), the counts and
 * groups add up every step that ran, and `partial` is set when any of them
 * could not check every rule. Reason-specific fields (skip reason, explanation,
 * source) come from the WORST step (see {@link pickWorstShaclStep}).
 */
export function getShaclSummary(trace: TraceStep[]): ShaclSummary | null {
  const step = pickWorstShaclStep(trace);
  if (!step) return null;
  const d: Record<string, unknown> = isRecord(step.detail) ? step.detail : {};
  // Every step that ran counts: a Deep Reasoning request checks each
  // sub-result, and the summary is their total, not one of them.
  const validateSteps = trace.filter((s) => s.step === "shacl_validate");
  const ranSteps = validateSteps.filter((s) => s.status !== "skipped");
  const counted = dedupeGraphSteps(ranSteps.length > 0 ? ranSteps : [step]);
  const groups = mergeGroups(counted.map(stepGroups));
  const partialReason = counted
    .map(stepPartialReason)
    .find((r) => r !== undefined);

  // Count distinct shapes-with-violations from the RAW warning shapes (full
  // plugin-prefixed URIs) to match the backend's own count (orchestrator uses
  // len({g["shape"]...}) over full URIs). Deriving from the shortened group
  // labels would collapse two distinct shapes that share a local name (e.g. a
  // constraint and a rule on the same path), under-counting vs the backend.
  const shapesWithViolations = Math.max(
    0,
    ...counted.map((s) => {
      const sd: Record<string, unknown> = isRecord(s.detail) ? s.detail : {};
      return typeof sd.shapesWithViolations === "number"
        ? sd.shapesWithViolations
        : new Set((s.conformanceWarnings ?? []).map((w) => w.shape)).size;
    }),
  );

  // Strict-mode blocking is recorded as a separate shacl_blocking step; when it
  // withheld rows the response is a suppression, not just a warning.
  const blockingStep = trace.find((s) => s.step === "shacl_blocking");
  const bd: Record<string, unknown> = isRecord(blockingStep?.detail)
    ? blockingStep.detail
    : {};
  const suppressedCount = numberOr(bd.rowsWithheld, 0);

  // Opt-in denial explanation: serve attaches `shaclExplanation` to the
  // shacl_validate detail only when the request set options.explainViolations
  // AND at least one violation was found. Read defensively (unknown-narrowed).
  const rawExpl: unknown = d.shaclExplanation;
  let explanation: { text: string; summary: string } | undefined;
  if (isRecord(rawExpl)) {
    const text =
      typeof rawExpl.explanation === "string" ? rawExpl.explanation : "";
    const summary =
      typeof rawExpl.violation_summary === "string"
        ? rawExpl.violation_summary
        : "";
    if (text.length > 0) explanation = { text, summary };
  }

  // Violation count: prefer the backend's exact total. When absent (older
  // traces recorded before the aggregate was emitted) fall back to the distinct
  // rowCount across groups, then to the raw warning count — never silently 0
  // while warnings exist, which would render a "conforms" badge over a result
  // that actually has violations (shacl-summary violationCount
  // fallback). The raw list can be capped, so groups (backend-exact when
  // present) are preferred over the raw length.
  const violationCount = counted.reduce((n, s) => n + stepViolationCount(s), 0);

  // Tier-3 graph validation has no rows (synthesized-prose answer) — it validates
  // namespace instances. Pick the unit noun so no surface reads "across 0 rows".
  const source = typeof d.source === "string" ? d.source : undefined;
  const isGraph =
    source === "tier3-graph" || d.instancesValidated !== undefined;
  const unit = isGraph ? "instance" : "row";

  // s1 answer-faithfulness gate: present on the Tier-3 graph path. Narrow
  // defensively — only surface a verdict we recognize so an unexpected shape
  // never throws or mis-renders a trust caveat.
  const rawFaith: unknown = d.answerFaithfulness;
  let faithfulness: ShaclSummary["faithfulness"];
  if (isRecord(rawFaith)) {
    const v = rawFaith.verdict;
    if (v === "consistent" || v === "contradictory" || v === "unverifiable") {
      faithfulness = {
        verdict: v,
        rationale:
          typeof rawFaith.rationale === "string"
            ? rawFaith.rationale
            : undefined,
        contradictingEntities: Array.isArray(rawFaith.contradictingEntities)
          ? stringArray(rawFaith.contradictingEntities)
          : undefined,
      };
    }
  }

  const { rules, rulesTotal } = mergeRules(counted);

  return {
    ran: step.status !== "skipped",
    skipReason: typeof d.skipReason === "string" ? d.skipReason : undefined,
    detail: d,
    violationCount,
    constraintsChecked: maxOf(counted, "constraintsChecked"),
    rulesChecked: maxOf(counted, "rulesChecked"),
    shapesEvaluated: maxOf(counted, "shapesEvaluated"),
    shapesWithViolations,
    durationMs: validateSteps.reduce(
      (n, s) => n + numberOr(s.durationMs, 0),
      0,
    ),
    groups,
    blockingRan: suppressedCount > 0,
    suppressedCount,
    explanation,
    source,
    unit,
    faithfulness,
    partial: partialReason !== undefined,
    partialReason,
    rules,
    rulesTotal,
  };
}

/** True for the check of the namespace graph (Tier 3), which has instances rather than result rows. */
function isGraphStep(step: TraceStep): boolean {
  const d: Record<string, unknown> = isRecord(step.detail) ? step.detail : {};
  return d.source === "tier3-graph" || d.instancesValidated !== undefined;
}

/**
 * A namespace-graph check reads the same instances every time it runs, so the standard pass and a
 * Deep Reasoning pass in one trace would count one flagged instance twice. Keep the check that
 * found the most; result-row checks cover different results and all stay.
 */
function dedupeGraphSteps(steps: TraceStep[]): TraceStep[] {
  const graph = steps.filter(isGraphStep);
  if (graph.length < 2) return steps;
  const worst = graph.reduce((best, s) =>
    stepViolationCount(s) > stepViolationCount(best) ? s : best,
  );
  return steps.filter((s) => !isGraphStep(s) || s === worst);
}

/** Most rules the backend names on one step (`MAX_RULES_APPLIED`); the merged list is cut at the same number. */
const MAX_RULES_LISTED = 50;

/**
 * The rules the counted steps applied, merged by name (worst result wins), with the true
 * total. A rule a violation group names counts as violated even when `rulesApplied` is
 * absent. Each step's cap hides rules from its list, so the total adds what every step
 * counted but did not list.
 */
function mergeRules(steps: TraceStep[]): {
  rules: ShaclRule[];
  rulesTotal: number;
} {
  const byName = new Map<string, ShaclRuleResult>();
  const note = (name: string, result: ShaclRuleResult) => {
    const prior = byName.get(name);
    byName.set(name, prior ? worstRuleResult(result, prior) : result);
  };
  let notListed = 0;
  for (const s of steps) {
    const sd: Record<string, unknown> = isRecord(s.detail) ? s.detail : {};
    let listed = 0;
    const rawRules: unknown = sd.rulesApplied;
    for (const r of Array.isArray(rawRules) ? rawRules : []) {
      const rec: Record<string, unknown> = isRecord(r) ? r : {};
      const result = rec.result;
      if (
        typeof rec.name === "string" &&
        rec.name.length > 0 &&
        (result === "passed" ||
          result === "violated" ||
          result === "not_checked")
      ) {
        note(rec.name, result);
        listed += 1;
      }
    }
    const rawGroups: unknown = sd.violationsByGroup;
    for (const g of Array.isArray(rawGroups) ? rawGroups : []) {
      const rec: Record<string, unknown> = isRecord(g) ? g : {};
      if (typeof rec.rule === "string" && rec.rule.length > 0) {
        note(rec.rule, "violated");
      }
    }
    if (typeof sd.rulesAppliedCount === "number") {
      notListed += Math.max(0, sd.rulesAppliedCount - listed);
    }
  }
  const all = [...byName]
    .map(([name, result]) => ({ name, result }))
    .sort((a, b) => a.name.localeCompare(b.name));
  return {
    rules: all.slice(0, MAX_RULES_LISTED),
    rulesTotal: all.length + notListed,
  };
}

/** The largest value of a numeric detail field across steps (each step checks the same rules). */
function maxOf(steps: TraceStep[], field: string): number {
  return Math.max(
    0,
    ...steps.map((s) => numberOr(isRecord(s.detail) ? s.detail[field] : 0, 0)),
  );
}

/** Compare two rule results: violated > not_checked > passed. */
function worstRuleResult(
  a: ShaclRuleResult,
  b: ShaclRuleResult,
): ShaclRuleResult {
  if (a === "violated" || b === "violated") return "violated";
  if (a === "not_checked" || b === "not_checked") return "not_checked";
  return "passed";
}

/** Pluralize a count with its noun ("1 row" / "3 rows"). English only — UI copy uses {@link countText}. */
export function plural(n: number, word: string): string {
  return `${n} ${word}${n !== 1 ? "s" : ""}`;
}

/** Countable nouns used on the rule-validation surfaces, singular + plural message per noun. */
export type CountNoun =
  | "row"
  | "instance"
  | "conforming row"
  | "rule warning"
  | "value rule"
  | "cross-field rule"
  | "issue"
  | "more rule group";

const COUNT_NOUNS: Readonly<
  Record<CountNoun, readonly [AppMessage, AppMessage]>
> = {
  row: ["{count} row", "{count} rows"],
  instance: ["{count} instance", "{count} instances"],
  "conforming row": ["{count} conforming row", "{count} conforming rows"],
  "rule warning": ["{count} rule warning", "{count} rule warnings"],
  "value rule": ["{count} value rule", "{count} value rules"],
  "cross-field rule": ["{count} cross-field rule", "{count} cross-field rules"],
  issue: ["{count} issue", "{count} issues"],
  "more rule group": ["{count} more rule group", "{count} more rule groups"],
};

/** Localized "<n> <noun>" with the right singular/plural message. */
export function countText(
  n: number,
  noun: CountNoun,
  t: AppTranslate = formatEnglishMessage,
): string {
  const [one, many] = COUNT_NOUNS[noun];
  return t(n === 1 ? one : many, { count: n.toLocaleString() });
}

/** Unit noun for a summary source ("instance" on the graph path, else "row"). */
export function unitNoun(unit: string): CountNoun {
  return unit === "instance" ? "instance" : "row";
}

/**
 * Plain-language phrase for a SHACL constraint component, so a failure reads
 * "not an allowed value" rather than "InConstraintComponent". Unknown
 * components fall back to a neutral phrase — the raw id is never shown.
 */
const COMPONENT_PHRASES: Readonly<Record<string, AppMessage>> = {
  InConstraintComponent: "not an allowed value",
  SPARQLConstraintComponent: "breaks a cross-field rule",
  MinCountConstraintComponent: "a required value is missing",
  MaxCountConstraintComponent: "has more values than allowed",
  MinInclusiveConstraintComponent: "below the minimum",
  MinExclusiveConstraintComponent: "below the minimum",
  MaxInclusiveConstraintComponent: "above the maximum",
  MaxExclusiveConstraintComponent: "above the maximum",
  MinLengthConstraintComponent: "too short",
  MaxLengthConstraintComponent: "too long",
  PatternConstraintComponent: "not in the required format",
  DatatypeConstraintComponent: "the wrong type of value",
  NodeKindConstraintComponent: "the wrong type of value",
  ClassConstraintComponent: "the wrong type of value",
  HasValueConstraintComponent: "a required value is missing",
};

export function componentPhrase(
  component: string,
  t: AppTranslate = formatEnglishMessage,
): string {
  const local = shortShapeName(component);
  return t(COMPONENT_PHRASES[local] ?? "breaks a rule");
}

/**
 * Display label for a violation group: the property name, or a plain
 * "cross-field rule" for a rule with no property. A bare shape name (no
 * property, from an older trace) is never shown; it reads as a cross-field rule.
 * A group that carries its rule's name is labelled by {@link groupLineText}.
 */
export function groupLabel(
  rawLabel: string,
  t: AppTranslate = formatEnglishMessage,
): string {
  // The validator tags each warning with the plugin that produced it
  // ("shacl_rules:..."); that tag is plumbing, not part of the name.
  const label = rawLabel.replace(/^[a-z][a-z0-9_]*:(?!\/)/, "");
  const numbered = /^cross-field rule(?: (\d+))?$/.exec(label);
  if (numbered) {
    return numbered[1]
      ? t("cross-field rule {number}", { number: numbered[1] })
      : t("cross-field rule");
  }
  // "OrderShape.orders_status" → "orders_status" (the property is what failed).
  const dot = label.lastIndexOf(".");
  if (dot >= 0 && dot < label.length - 1) return label.slice(dot + 1);
  return /Shape$/.test(label) || label === "" ? t("cross-field rule") : label;
}

/** One group line: "orders_status: 7 rows — not an allowed value" or "Rule name: 7 rows — not an allowed value". */
export function groupLineText(
  g: ShaclGroup,
  unit: string,
  t: AppTranslate = formatEnglishMessage,
): string {
  return t("{label}: {count} — {problem}", {
    label: g.rule || groupLabel(g.label, t),
    count: countText(g.rowCount, unitNoun(unit), t),
    problem: componentPhrase(g.component, t),
  });
}

/** Heading of the per-rule list: "Rules checked:", with how many more rules are not shown. */
export function rulesHeadingText(
  shown: number,
  total: number,
  t: AppTranslate = formatEnglishMessage,
): string {
  return total > shown
    ? t("Rules checked (+{count} more):", {
        count: (total - shown).toLocaleString(),
      })
    : t("Rules checked:");
}

/**
 * One rule line: "<name> — passed", "<name> — 7 instances flagged", or
 * "<name> — not checked (a column it reads was not returned)".
 */
export function ruleLineText(
  rule: ShaclRule,
  unit: string,
  groups: ShaclGroup[] | undefined,
  t: AppTranslate = formatEnglishMessage,
): string {
  if (rule.result === "passed") {
    return t("{name} — passed", { name: rule.name });
  }
  if (rule.result === "not_checked") {
    return t("{name} — not checked (a column it reads was not returned)", {
      name: rule.name,
    });
  }
  // violated: show flagged count when available from groups
  let rowCount = 0;
  if (groups) {
    for (const g of groups) {
      if (g.rule === rule.name) {
        rowCount += g.rowCount;
      }
    }
  }
  if (rowCount > 0) {
    return t("{name} — {count} flagged", {
      name: rule.name,
      count: countText(rowCount, unitNoun(unit), t),
    });
  }
  return t("{name} — flagged", { name: rule.name });
}

/**
 * Kind-aware "what was checked" label: "3 value rules and 1 cross-field rule",
 * or just one part when only one kind ran. Falls back to a neutral
 * "rules" when neither count is present (older traces). Keeps the
 * two kinds visible on every surface so a cross-field-only run never reads as
 * "0 value rules".
 */
export function shaclRulesLabel(
  summary: {
    constraintsChecked: number;
    rulesChecked: number;
  },
  t: AppTranslate = formatEnglishMessage,
): string {
  const value =
    summary.constraintsChecked > 0
      ? countText(summary.constraintsChecked, "value rule", t)
      : "";
  const cross =
    summary.rulesChecked > 0
      ? countText(summary.rulesChecked, "cross-field rule", t)
      : "";
  if (value && cross) return t("{value} and {cross}", { value, cross });
  return value || cross || t("rules");
}

/**
 * User-facing text for a rule validation skip reason. Kept in sync with
 * the backend `SkipReason` enum (libs/common/src/coa_common/shacl/runtime_validator.py). Each maps
 * to an honest, value-free phrase so a skipped validation never reads as a clean
 * "all passed". `detail` supplies reason-specific numbers (e.g. row_cap).
 */
const SKIP_REASONS: Readonly<Record<string, AppMessage>> = {
  no_shapes: "no rules are published for this namespace",
  no_constrained_column: "no returned column maps to a constrained property",
  pruned:
    "the returned columns had nothing checkable (e.g. all values were null)",
  empty: "there were no rows to check",
  disabled: "rule validation is turned off for this environment",
  graph_validation_disabled:
    "rule validation of the knowledge graph is turned off for this environment",
  dr_validation_disabled:
    "rule validation of deep-reasoning results is turned off for this environment",
  guardrail_blocked:
    "the answer was blocked by the content guardrail, so no rules were run",
  path_not_validated:
    "answers from the metric engine are not checked against rules yet",
  values_not_checked:
    "the checked columns came back with no values, so the rules could not be checked",
  deadline_exhausted:
    "the request ran out of time before the rules could be checked",
  // Cumulative-work breaker — rows × shapes/rules exceeded the work budget.
  work_cap:
    "validating this result against the active shape set would exceed the validation work budget (rows were returned unaffected)",
  validator_error: "the validator hit an error (rows were returned unaffected)",
  validator_timeout:
    "validation exceeded its time budget (rows were returned unaffected)",
  validator_saturated:
    "the validator was at capacity and shed this validation (rows were returned unaffected)",
};

export function skipReasonText(
  reason: string,
  detail?: Record<string, unknown>,
  t: AppTranslate = formatEnglishMessage,
): string {
  const d = detail ?? {};
  if (reason === "row_cap") {
    const rows = numberOr(d.resultRowCount, 0);
    const cap = numberOr(d.rowCap, 0);
    if (rows > 0 && cap > 0) {
      return t("result set ({rows} rows) exceeds the validation cap ({cap})", {
        rows: rows.toLocaleString(),
        cap: cap.toLocaleString(),
      });
    }
    return t("the result set exceeds the validation row cap");
  }
  const message = SKIP_REASONS[reason];
  // An unknown reason (a newer server) gets a plain phrase, never the raw id.
  return message ? t(message) : t("validation was skipped");
}

/** True for a row-validation step (the graph path flags instances, not result rows). */
function isRowValidationStep(step: TraceStep): boolean {
  if (step.step !== "shacl_validate") return false;
  return !(isRecord(step.detail) && step.detail.source === "tier3-graph");
}

/** True when strict-mode blocking withheld rows, so positions no longer match the answer. */
function blockingRan(trace: ReadonlyArray<TraceStep>): boolean {
  return trace.some((step) => step.step === "shacl_blocking");
}

/**
 * Result-row positions (0-based) the row validation flagged: the step's
 * `flaggedRows` (every flagged row, apart from the capped warnings) and the rows
 * its warnings name. Empty for the graph path and when blocking withheld rows
 * (positions then refer to rows that are no longer in the answer).
 */
export function flaggedRowPositions(
  trace: ReadonlyArray<TraceStep>,
): Set<number> {
  const out = new Set<number>();
  if (blockingRan(trace)) return out;
  for (const step of trace) {
    if (!isRowValidationStep(step)) continue;
    for (const row of step.flaggedRows ?? []) out.add(row);
    for (const warning of step.conformanceWarnings ?? []) {
      if (typeof warning.row === "number") out.add(warning.row);
    }
  }
  return out;
}

/**
 * True when more rows were flagged than {@link flaggedRowPositions} lists: the
 * server caps the positions it sends and reports the exact total.
 */
export function flaggedRowsTruncated(trace: ReadonlyArray<TraceStep>): boolean {
  if (blockingRan(trace)) return false;
  return trace.some(
    (step) =>
      isRowValidationStep(step) &&
      typeof step.flaggedRowCount === "number" &&
      step.flaggedRowCount > (step.flaggedRows ?? []).length,
  );
}
