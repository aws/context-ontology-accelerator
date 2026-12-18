// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Badge,
  Box,
  ExpandableSection,
  KeyValuePairs,
  Link,
  SpaceBetween,
  StatusIndicator,
  Steps,
} from "@cloudscape-design/components";
import type { StepsProps } from "@cloudscape-design/components/steps";
import type {
  TraceStep,
  ChatMessage,
  DroppedResultView,
  QueryResult,
} from "@app-types";
import { formatStepDetail } from "./format-step-detail";
import { confidenceBand, type ConfidenceBand } from "../confidence";
import {
  countText,
  getShaclSummary,
  groupLineText,
  ruleLineText,
  rulesHeadingText,
} from "@components/Chat/shacl-summary";
import {
  CEDAR_STEP_IDS,
  FIREWALL_STEP_IDS,
  firewallLabel,
  GUARDRAIL_STEP_IDS,
  localizeDisplayStep,
  mapTraceStatus,
  tier2FamiliesIn,
  tier2Title,
  isShaclStep,
  shaclStepCount,
  shaclStepStatus,
  zeroTierResolution,
} from "@components/Chat/step-labels";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";

export interface RationalePanelProps {
  message: ChatMessage | undefined;
  sessionId?: string | null;
  userQuery?: string;
  /** The section to bring into view: "Why?" asks for the confidence, "Show trace" for the execution plan. A new
   *  `request` number scrolls again, even with the panel already open. */
  focus?: RationaleFocusRequest;
}

/** Where an answer's rationale opens. */
export type RationaleFocus = "confidence" | "trace";

export interface RationaleFocusRequest {
  section: RationaleFocus;
  request: number;
}

const TIER_LABELS: Readonly<Record<number, AppMessage>> = {
  1: "Tier 1 — Metric Match",
  2: "Tier 2 — Structured Query",
  2.5: "Tier 2.5 — Structured Query",
  3: "Tier 3 — Knowledge Retrieval",
};

// Deep Reasoning is an execution mode, not a tier. It resolves through the
// tier-3 assembly path but is labelled by its mode.
const DEEP_REASONING_LABEL = "Deep Reasoning";

// Only surface a parallel-savings hint when it's material — for fast sources
// the delta is just the quicker source's time and adds noise, not insight.
const MIN_NOTABLE_SAVINGS_MS = 500;

/**
 * Resolution label shown in the metadata header. For Tier 2 it delegates to
 * tier2Title so the header and the execution-plan section title never disagree
 * about which strategy/strategies ran.
 */
function resolutionLabel(
  t: AppTranslate,
  result: QueryResult,
  trace: TraceStep[],
): string {
  // A tier-0 result did not resolve at a single tier: it is a blocked answer, a
  // clarification, a compound answer or a task plan (serve returns tier 0 for
  // all of these), or a restored chat the web defaulted to tier 0. Show what the
  // answer actually is, not "Tier 0". Checked BEFORE executionMode because a
  // compound or task answer can carry mode "deep-reasoning" (one part ran the
  // loop) yet is a compound/task answer, not a Deep Reasoning one.
  if (result.tier === 0) {
    return (
      zeroTierResolution(
        t,
        {
          guardrailBlocked: result.guardrailBlocked,
          clarification: result.clarification,
          subAnswers: result.subAnswers,
        },
        trace,
      ) ?? "—"
    );
  }
  // Mode wins over tier: a Deep Reasoning answer resolves at tier 3 but is not
  // Standard mode's Tier-3 result. Standard / unset falls through to the
  // tier label below.
  if (result.executionMode === "deep-reasoning") {
    return t(DEEP_REASONING_LABEL);
  }
  if (result.tier === 2) {
    return tier2Title(t, trace);
  }
  const label = TIER_LABELS[result.tier];
  return label ? t(label) : t("Tier {tier}", { tier: result.tier });
}

function formatStepName(t: AppTranslate, step: TraceStep): string {
  return localizeDisplayStep(t, step.step, step.status);
}

function formatDuration(ms: number): string {
  if (ms === 0) return "0ms";
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function confidenceBadgeColor(
  band: ConfidenceBand,
): "green" | "severity-medium" | "red" {
  if (band === "High") return "green";
  if (band === "Medium") return "severity-medium";
  return "red";
}

const STATUS_LABELS: Readonly<Record<string, AppMessage>> = {
  success: "Resolved",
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

function getStepDetail(t: AppTranslate, step: TraceStep): React.ReactNode {
  const detail = formatStepDetail(step, t);
  const statusMessage = STATUS_LABELS[step.status];
  const statusLabel = statusMessage ? t(statusMessage) : step.status;
  // Parallel-group wrappers (e.g. t3.retrieve) carry their elapsed time in
  // wallMs, not durationMs — prefer it and label it as wall-clock time.
  const timeLabel =
    step.wallMs != null
      ? t("{duration} wall", { duration: formatDuration(step.wallMs) })
      : formatDuration(step.durationMs);
  // Grouped rule-validation summary (shared with TracePanel / TraceDetail): one
  // line per (shape, constraint-component) with a distinct-row count, capped
  // with "+N more rule groups". Prefers the backend violationsByGroup
  // aggregate (exact past the raw-list cap) via getShaclSummary.
  const shaclSummary =
    step.step === "shacl_validate" ? getShaclSummary([step]) : null;
  const groups = shaclSummary?.groups ?? [];
  const rules = shaclSummary?.rules ?? [];
  const rulesTotal = shaclSummary?.rulesTotal ?? 0;
  const MAX_GROUPS = 8;
  const MAX_RULES = 8;

  return (
    <Box variant="small" color="text-body-secondary">
      {detail && <>{detail}</>}
      <Box
        variant="small"
        display="inline"
        padding={{ left: "s" }}
        color="text-status-inactive"
      >
        {statusLabel} · {timeLabel}
      </Box>
      {groups.length > 0 && (
        <ul className="shacl-warning-list">
          {groups.slice(0, MAX_GROUPS).map((grp, i) => (
            <li key={`${grp.label}-${i}`}>
              <Box variant="small" color="text-status-warning">
                {groupLineText(grp, shaclSummary?.unit ?? "row", t)}
              </Box>
            </li>
          ))}
          {groups.length > MAX_GROUPS && (
            <li>
              <Box variant="small" color="text-body-secondary">
                +{countText(groups.length - MAX_GROUPS, "more rule group", t)}
              </Box>
            </li>
          )}
        </ul>
      )}
      {rules.length > 0 && (
        <>
          <Box
            variant="small"
            color="text-body-secondary"
            margin={{ top: "xs" }}
          >
            {rulesHeadingText(Math.min(rules.length, MAX_RULES), rulesTotal, t)}
          </Box>
          <ul className="shacl-warning-list">
            {rules.slice(0, MAX_RULES).map((rule, i) => (
              <li key={`${rule.name}-${i}`}>
                <Box variant="small" color="text-body-secondary">
                  {ruleLineText(rule, shaclSummary?.unit ?? "row", groups, t)}
                </Box>
              </li>
            ))}
          </ul>
        </>
      )}
    </Box>
  );
}

/** A confidence or threshold as short text: two decimals at most (0.15, 0.3). */
function formatScore(value: number): string {
  return String(Math.round(value * 100) / 100);
}

/** One line on the Tier-2 result that was not used, from `droppedResult` alone. */
function droppedResultSummary(
  t: AppTranslate,
  dropped: DroppedResultView | undefined,
): string {
  const { rowCount, confidence, threshold, truncated } = dropped ?? {};
  if (
    rowCount === undefined ||
    confidence === undefined ||
    threshold === undefined
  ) {
    return t("A Tier 2 result was not used because its confidence was low.");
  }
  const values = {
    rows: countText(rowCount, "row", t),
    confidence: formatScore(confidence),
    threshold: formatScore(threshold),
  };
  return truncated
    ? t(
        "Tier 2 result not used: {rows} (capped) at confidence {confidence}, below the {threshold} threshold",
        values,
      )
    : t(
        "Tier 2 result not used: {rows} at confidence {confidence}, below the {threshold} threshold",
        values,
      );
}

/**
 * The message of the last gate-drop step, which serve completes with what
 * produced the answer. `droppedResult` describes the last drop, so this matches.
 */
function lastDropMessage(trace: readonly TraceStep[]): string | undefined {
  for (let i = trace.length - 1; i >= 0; i--) {
    const { step, message } = trace[i];
    if (step === "t2.dropped" && message) return message;
  }
  return undefined;
}

/**
 * Banner for an answer produced after a Tier-2 result was dropped. It reads
 * only `droppedResult` and the step message, never `detail`, so a caller who
 * cannot see the schema gets the same banner.
 */
function FallbackBanner({
  result,
  trace,
}: {
  result: QueryResult;
  trace: readonly TraceStep[];
}) {
  const { t } = useAppI18n();
  const message = lastDropMessage(trace);
  return (
    <Alert
      type="info"
      header={droppedResultSummary(t, result.droppedResult)}
      data-testid="rationale-fallback-banner"
    >
      {message}
    </Alert>
  );
}

export const RationalePanel: React.FC<RationalePanelProps> = ({
  message,
  sessionId,
  userQuery,
  focus,
}) => {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  const confidenceRef = useRef<HTMLDivElement>(null);
  const planRef = useRef<HTMLDivElement>(null);
  const handledRequest = useRef(0);
  const hasPlan =
    (message?.response?.result.trace ?? message?.liveTraceSteps ?? []).length >
    0;
  useEffect(() => {
    if (!focus || focus.request === handledRequest.current) return;
    const target =
      focus.section === "trace" ? planRef.current : confidenceRef.current;
    // A trace still streaming has no plan yet: the request waits for it.
    if (!target) return;
    handledRequest.current = focus.request;
    target.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [focus, hasPlan]);
  if (!message || !message.response) {
    return (
      <Box padding="l" textAlign="center" color="text-body-secondary">
        {t("Select a response to view its rationale.")}
      </Box>
    );
  }

  const { result, requestId } = message.response;
  const band = confidenceBand(result.confidence.score);
  const trace = result.trace ?? message.liveTraceSteps ?? [];
  const metadata = result.metadata ?? {};
  const { namespace, modelId, principal } = metadata;
  const latencyMs =
    typeof metadata.totalMs === "number"
      ? metadata.totalMs
      : trace.reduce((sum, t) => sum + t.durationMs, 0);

  return (
    <SpaceBetween size="l">
      {result.fallback && <FallbackBanner result={result} trace={trace} />}
      <KeyValuePairs
        columns={2}
        items={[
          {
            label: t("Resolution"),
            value: resolutionLabel(t, result, trace),
          },
          { label: t("Latency"), value: `${latencyMs}ms` },
          {
            label: t("Model"),
            value: modelId ?? "—",
          },
          {
            label: t("Principal"),
            value: principal ?? "—",
          },
          {
            label: t("Namespace"),
            value: namespace ?? "—",
          },
          {
            label: t("Request ID"),
            value: requestId ?? "—",
          },
        ]}
      />

      <div ref={confidenceRef}>
        <SpaceBetween size="xxs">
          <Box variant="h5">{t("Confidence")}</Box>
          <SpaceBetween size="xs" direction="horizontal" alignItems="center">
            {band === null ? (
              <Badge color="grey">{t("Unknown")}</Badge>
            ) : (
              <Badge color={confidenceBadgeColor(band)}>{t(band)}</Badge>
            )}
            <Box variant="span" color="text-body-secondary" fontSize="body-s">
              {result.confidence.rationale}
            </Box>
          </SpaceBetween>
        </SpaceBetween>
      </div>

      <SpaceBetween size="xxs">
        <Box variant="h5">{t("Boundary controls")}</Box>
        <SpaceBetween size="xs" direction="horizontal">
          <BoundaryBadge label="Cedar" status={getCedarStatus(trace)} />
          <BoundaryBadge
            label={firewallLabel(
              trace.find((s) => FIREWALL_STEP_IDS.has(s.step))?.step,
            )}
            status={getFirewallStatus(trace)}
          />
          <BoundaryBadge
            label="Guardrails"
            status={getGuardrailStatus(trace, result.guardrailBlocked ?? false)}
          />
        </SpaceBetween>
      </SpaceBetween>

      {result.dataSources && result.dataSources.length > 0 && (
        <SpaceBetween size="xxs">
          <Box variant="h5">{t("Data sources")}</Box>
          <SpaceBetween size="xs" direction="horizontal">
            {result.dataSources.map((ds) => (
              <Badge key={ds} color="blue">
                {ds}
              </Badge>
            ))}
          </SpaceBetween>
        </SpaceBetween>
      )}

      {result.supportingContent && result.supportingContent.length > 0 && (
        <ExpandableSection
          headerText={t("Supporting content ({count})", {
            count: result.supportingContent.length,
          })}
          variant="footer"
        >
          <SpaceBetween size="s">
            {result.supportingContent.map((item, idx) => {
              const sourceLabel =
                [
                  item.sourceDocumentName,
                  item.sourceDoc,
                  item.label,
                  item.sourceDocumentId,
                ].find((value) => typeof value === "string" && value.trim()) ??
                undefined;
              return (
                <Box
                  key={item.chunkId ?? `evidence-${idx}`}
                  padding={{ vertical: "xs" }}
                >
                  <SpaceBetween size="xxs">
                    {sourceLabel && (
                      <Box variant="span" fontWeight="bold" fontSize="body-s">
                        {sourceLabel}
                      </Box>
                    )}
                    {item.text && (
                      <Box
                        variant="span"
                        fontSize="body-s"
                        color="text-body-secondary"
                      >
                        {item.text.slice(0, 200)}
                        {item.text.length > 200 ? "…" : ""}
                      </Box>
                    )}
                    {item.relevanceScore != null && (
                      <Box
                        variant="span"
                        fontSize="body-s"
                        color="text-body-secondary"
                      >
                        {t("Relevance: {score}%", {
                          score: Math.round(item.relevanceScore * 100),
                        })}
                      </Box>
                    )}
                  </SpaceBetween>
                </Box>
              );
            })}
          </SpaceBetween>
        </ExpandableSection>
      )}

      {trace.length > 0 && (
        <div ref={planRef}>
          <SpaceBetween size="s">
            <Box variant="h3">{t("Execution plan")}</Box>
            {buildTierSections(t, trace).map((section) => (
              <SpaceBetween size="xxs" key={section.key}>
                <Box variant="h5" color="text-body-secondary">
                  {section.title}
                </Box>
                {section.steps.length > 0 && (
                  <Steps ariaLabel={section.title} steps={section.steps} />
                )}
                {section.subgroups?.map((sub) => (
                  <SpaceBetween size="xxs" key={sub.label}>
                    <Box
                      variant="small"
                      fontWeight="bold"
                      color="text-body-secondary"
                      padding={{ left: "s" }}
                    >
                      {sub.label}
                    </Box>
                    <Box padding={{ left: "s" }}>
                      <Steps
                        ariaLabel={`${section.title} — ${sub.label}`}
                        steps={sub.steps}
                      />
                    </Box>
                  </SpaceBetween>
                ))}
                {section.trailingSteps && section.trailingSteps.length > 0 && (
                  <Steps
                    ariaLabel={section.title}
                    steps={section.trailingSteps}
                  />
                )}
              </SpaceBetween>
            ))}
            <Link
              fontSize="body-s"
              onFollow={() => {
                const rid = message.response?.requestId ?? message.requestId;
                if (!sessionId || !rid) return;
                navigate(`/playground/trace/${sessionId}/${rid}`, {
                  state: { message, query: userQuery },
                });
              }}
            >
              {t("Open full trace")}
            </Link>
          </SpaceBetween>
        </div>
      )}
    </SpaceBetween>
  );
};

interface StrategySubgroup {
  label: string;
  steps: StepsProps.Step[];
}

interface TierSection {
  key: string;
  title: string;
  steps: StepsProps.Step[];
  // When set, the section's strategy-specific steps are split into labeled
  // subgroups (e.g. NL→SQL vs VKG) so each maps to a name in the title.
  subgroups?: StrategySubgroup[];
  // Steps shown after the subgroups: the gate drop, which belongs to no strategy.
  trailingSteps?: StepsProps.Step[];
}

// Tier-2 steps outside every strategy family that must still show when the
// section is split into subgroups.
const TIER2_TRAILING_STEP_IDS = new Set(["t2.dropped"]);

const SECTION_TITLES: Readonly<Record<string, AppMessage>> = {
  routing: "Routing",
  t1: "Tier 1 — Metric Match",
  t2: "Tier 2 — Structured Query",
  t3: "Tier 3 — Knowledge Retrieval",
  other: "Other",
};

// Stable display order for sections.
const SECTION_ORDER = ["routing", "t1", "t2", "t3", "other"];

// The routing decision runs before any tier and picks which ones run, so it has
// its own section rather than being filed under a tier it may not have chosen.
const ROUTING_STEP_IDS = new Set(["routing.select"]);

// The embedding runs once Tier 1 misses, as a lead-in to the retrieval tiers —
// it is folded into the first retrieval section that ran.
const SETUP_STEP_IDS = new Set(["query.embed"]);

/**
 * Classify a step ID into a tier-section key. Setup steps are routed to the
 * first retrieval tier that ran (Tier 2, else Tier 3) so they appear as a
 * lead-in rather than a free-floating section.
 */
function sectionKeyFor(stepId: string, setupTarget: string): string {
  if (ROUTING_STEP_IDS.has(stepId)) return "routing";
  if (SETUP_STEP_IDS.has(stepId)) return setupTarget;
  if (stepId.startsWith("t1.")) return "t1";
  if (stepId.startsWith("t2.")) return "t2";
  if (stepId.startsWith("t3.")) return "t3";
  // The lexical retriever emits this Tier-3 step without a "t3." prefix.
  if (stepId === "lexical_baseline_retrieve") return "t3";
  return "other";
}

/**
 * Group the trace into tier sections for display. Parallel children (those
 * tagged with a parallelGroup) are pulled out and rendered nested inside their
 * group wrapper's detail, so each section reflects the true execution shape.
 */
function buildTierSections(t: AppTranslate, trace: TraceStep[]): TierSection[] {
  const childrenByGroup = new Map<string, TraceStep[]>();
  for (const step of trace) {
    if (step.parallelGroup) {
      const list = childrenByGroup.get(step.parallelGroup) ?? [];
      list.push(step);
      childrenByGroup.set(step.parallelGroup, list);
    }
  }

  // Fold setup steps into the first retrieval tier that actually ran; when only Tier 1 ran (a Tier 1 answer), into
  // Tier 1, so source gating's "Route intent" does not open a Tier 3 section.
  const ran = (prefix: string) => trace.some((s) => s.step.startsWith(prefix));
  const setupTarget = ran("t2.")
    ? "t2"
    : ran("t3.") || ran("lexical_baseline_retrieve") || !ran("t1.")
      ? "t3"
      : "t1";

  const toRow = (step: TraceStep): StepsProps.Step => {
    const children = childrenByGroup.get(step.step);
    const status = isShaclStep(step.step)
      ? shaclStepStatus(step.status, shaclStepCount(step))
      : mapTraceStatus(step.status);
    return {
      status,
      header: formatStepName(t, step),
      details: children
        ? getGroupDetail(t, step, children)
        : getStepDetail(t, step),
    };
  };

  const stepsByKey = new Map<string, StepsProps.Step[]>();
  for (const step of trace) {
    if (step.parallelGroup) continue; // rendered nested under its group wrapper
    const key = sectionKeyFor(step.step, setupTarget);
    const list = stepsByKey.get(key) ?? [];
    list.push(toRow(step));
    stepsByKey.set(key, list);
  }

  // When more than one Tier 2 strategy ran, split the t2 section's steps into
  // labeled subgroups so each maps to a name in the title. Setup steps folded
  // into t2 (embed) stay as the section's lead-in steps.
  const families = tier2FamiliesIn(trace);
  const splitTier2 = families.length > 1;

  return SECTION_ORDER.filter((key) => stepsByKey.has(key)).map((key) => {
    if (key === "t2" && splitTier2) {
      const leadIn = trace.filter(
        (s) => !s.parallelGroup && SETUP_STEP_IDS.has(s.step),
      );
      return {
        key,
        title: t(SECTION_TITLES.t2),
        steps: leadIn.map(toRow),
        subgroups: families.map((f) => ({
          label: f.label,
          steps: trace
            .filter((s) => !s.parallelGroup && s.step.startsWith(f.prefix))
            .map(toRow),
        })),
        trailingSteps: trace
          .filter(
            (s) => !s.parallelGroup && TIER2_TRAILING_STEP_IDS.has(s.step),
          )
          .map(toRow),
      };
    }
    return {
      key,
      title:
        key === "t2" ? tier2Title(t, trace) : t(SECTION_TITLES[key] ?? "Other"),
      steps: stepsByKey.get(key) ?? [],
    };
  });
}

/** Detail renderer for a parallel-group wrapper: nested children + speedup hint. */
function getGroupDetail(
  t: AppTranslate,
  group: TraceStep,
  children: TraceStep[],
): React.ReactNode {
  const wall = group.wallMs ?? group.durationMs;
  const sum = children.reduce((acc, c) => acc + c.durationMs, 0);
  const saved = sum - wall;
  const statusMessage = STATUS_LABELS[group.status];
  const statusLabel = statusMessage ? t(statusMessage) : group.status;

  return (
    <Box variant="small" color="text-body-secondary">
      {t("{count} sources in parallel", { count: children.length })}
      <Box
        variant="small"
        display="inline"
        padding={{ left: "s" }}
        color="text-status-inactive"
      >
        {statusLabel} ·{" "}
        {t("{duration} wall", { duration: formatDuration(wall) })}
      </Box>
      <SpaceBetween size="xxs">
        {children.map((child, i) => {
          const childDetail = formatStepDetail(child, t);
          return (
            <Box
              key={`${child.step}-${i}`}
              variant="small"
              padding={{ left: "l" }}
            >
              <StatusIndicator type={mapTraceStatus(child.status)}>
                {formatStepName(t, child)}
              </StatusIndicator>
              <Box
                variant="small"
                display="inline"
                padding={{ left: "xs" }}
                color="text-status-inactive"
              >
                {childDetail ? `${childDetail} · ` : ""}
                {formatDuration(child.durationMs)}
                {child.toolUsed ? ` · ${child.toolUsed}` : ""}
              </Box>
            </Box>
          );
        })}
      </SpaceBetween>
      {saved >= MIN_NOTABLE_SAVINGS_MS && (
        <Box variant="small" color="text-status-success">
          {t("~{duration} saved by running in parallel", {
            duration: formatDuration(saved),
          })}
        </Box>
      )}
    </Box>
  );
}

type BoundaryStatus = "allow" | "ok" | "passed" | "blocked" | "n/a";

function getCedarStatus(trace: TraceStep[]): BoundaryStatus {
  const step = trace.find((s) => CEDAR_STEP_IDS.has(s.step));
  if (!step) return "n/a";
  if (step.status === "allow" || step.status === "success") return "allow";
  if (step.status === "denied" || step.status === "error") return "blocked";
  return "n/a";
}

function getFirewallStatus(trace: TraceStep[]): BoundaryStatus {
  const step = trace.find((s) => FIREWALL_STEP_IDS.has(s.step));
  if (!step) return "n/a";
  if (step.status === "ok" || step.status === "success") return "ok";
  if (step.status === "denied" || step.status === "error") return "blocked";
  return "n/a";
}

// Guardrails render "passed" when a t3.guardrail step was recorded and
// succeeded, "blocked" when it was recorded and denied, and "n/a" when no
// guardrail ran. Fall back to the guardrailBlocked boolean for traces
// recorded before this step existed so the block path stays visible.
function getGuardrailStatus(
  trace: TraceStep[],
  guardrailBlocked: boolean,
): BoundaryStatus {
  const step = trace.find((s) => GUARDRAIL_STEP_IDS.has(s.step));
  if (step) {
    if (step.status === "success" || step.status === "ok") return "passed";
    if (step.status === "denied" || step.status === "error") return "blocked";
    return "n/a";
  }
  return guardrailBlocked ? "blocked" : "n/a";
}

const BOUNDARY_COLORS: Record<BoundaryStatus, "green" | "red" | "grey"> = {
  allow: "green",
  ok: "green",
  passed: "green",
  blocked: "red",
  "n/a": "grey",
};

function BoundaryBadge({
  label,
  status,
}: {
  label: string;
  status: BoundaryStatus;
}) {
  const { t } = useAppI18n();

  return (
    <Badge color={BOUNDARY_COLORS[status]}>
      {t("{label}: {status}", { label, status: t(status) })}
    </Badge>
  );
}
