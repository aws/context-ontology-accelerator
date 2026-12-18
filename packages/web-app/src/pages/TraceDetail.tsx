// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import {
  Badge,
  Box,
  Button,
  ColumnLayout,
  Container,
  ExpandableSection,
  Header,
  KeyValuePairs,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import type { ConformanceWarning, ExecutionMode, TraceStep } from "@app-types";
import {
  localizeTraceStatus,
  localizeTraceStep,
  mapTraceStatus,
  tier2Title,
  isShaclStep,
  shaclStepCount,
  shaclStepStatus,
  CEDAR_STEP_IDS,
  FIREWALL_STEP_IDS,
  firewallLabel,
  isGraphAnswer,
  GUARDRAIL_STEP_IDS,
  zeroTierResolution,
} from "@components/Chat/step-labels";
import { formatStepDetail } from "@components/Chat/RationalePanel/format-step-detail";
import {
  countText,
  getShaclSummary,
  groupLineText,
  pickWorstShaclStep,
  plural,
  ruleLineText,
  rulesHeadingText,
  shaclRulesLabel,
  shortShapeName,
  skipReasonText,
} from "@components/Chat/shacl-summary";
import { useTraceData } from "@api-hooks/use-trace-data";
import { useCurrentNamespace } from "@components/NamespaceProvider";
import { isRecord } from "@utils/type-guards";
import { useAppI18n, type AppTranslate } from "../i18n/LocaleProvider";

function tierBadgeColor(
  tier: number,
  executionMode?: ExecutionMode,
): "green" | "blue" | "grey" | "severity-low" {
  if (executionMode === "deep-reasoning") return "severity-low";
  if (tier === 1) return "green";
  if (tier === 2) return "blue";
  return "grey";
}

/**
 * Tier outcome badge text. A tier-0 answer did not resolve at a single tier
 * (blocked / clarification / compound / task); name what it actually is, from
 * the routing trace, so the full-trace page agrees with the Rationale panel
 * instead of reading "Tier 0 — knowledge". Otherwise mode wins over tier: a
 * Deep Reasoning answer resolves at tier 3 but must read "Deep Reasoning", not
 * "Tier 3 — knowledge". Tier 2 names the strategy that ran (NL→SQL
 * and/or VKG (Ontop)) through the same tier2Title the Rationale panel uses, so
 * the two views of one answer agree.
 */
function tierOutcome(
  tier: number,
  trace: TraceStep[],
  t: AppTranslate,
  executionMode?: ExecutionMode,
  guardrailBlocked?: boolean,
): string {
  if (tier === 0) {
    return zeroTierResolution(t, { guardrailBlocked }, trace) ?? "—";
  }
  if (executionMode === "deep-reasoning") return t("Deep Reasoning");
  if (tier === 2) return tier2Title(t, trace);
  return t("Tier {tier} — {label}", {
    tier,
    label: tier === 1 ? t("metric") : t("knowledge"),
  });
}

function formatDurationMs(ms: number): string {
  return `${ms} ms`;
}

export function TraceDetail() {
  const { t } = useAppI18n();
  const { requestId } = useParams<{
    sessionId: string;
    requestId: string;
  }>();
  const navigate = useNavigate();
  const { setNamespace } = useCurrentNamespace();
  const {
    data: resolvedTrace,
    loading: fetching,
    error: fetchError,
    retry: fetchRetry,
  } = useTraceData();

  useBreadcrumbTrail([
    { text: t("Serve") },
    { text: t("Playground"), href: "/playground" },
    {
      text: requestId
        ? t("Trace {requestId}", { requestId })
        : t("Trace detail"),
    },
  ]);

  if (!resolvedTrace) {
    return (
      <SpaceBetween size="l">
        <Header variant="h1">{t("Trace detail")}</Header>
        <Container>
          <SpaceBetween size="m">
            {fetching ? (
              <StatusIndicator type="loading">
                {t("Loading trace for request {id}...", {
                  id: requestId ?? t("unknown"),
                })}
              </StatusIndicator>
            ) : fetchError ? (
              <SpaceBetween size="s">
                <StatusIndicator type="error">{fetchError}</StatusIndicator>
                <SpaceBetween size="xs" direction="horizontal">
                  <Button onClick={fetchRetry} iconName="refresh">
                    {t("Retry")}
                  </Button>
                  <Button
                    variant="link"
                    onClick={() => navigate("/playground")}
                  >
                    {t("Back to Playground")}
                  </Button>
                </SpaceBetween>
              </SpaceBetween>
            ) : (
              <StatusIndicator type="loading">
                {t("Loading trace...")}
              </StatusIndicator>
            )}
          </SpaceBetween>
        </Container>
      </SpaceBetween>
    );
  }

  const {
    trace,
    tier,
    content,
    queryUsed,
    sparqlGenerated,
    guardrailBlocked,
    metadata,
    userQuery,
    executionMode,
  } = resolvedTrace;

  const totalLatencyMs =
    typeof metadata.totalMs === "number"
      ? metadata.totalMs
      : trace.reduce((sum, t) => sum + t.durationMs, 0);

  const cedarStatus = getCedarStatus(trace);
  const firewallStatus = getFirewallStatus(trace);
  const guardrailStatus = getGuardrailStatus(trace, guardrailBlocked);
  const shaclStatus = getShaclStatus(trace);

  // Restore the namespace on back-nav: NamespaceProvider reads it only from /namespaces/:id paths.
  const backNamespace =
    (typeof metadata.namespace === "string" && metadata.namespace) || undefined;
  const onBack = () => {
    if (backNamespace) setNamespace(backNamespace);
    navigate("/playground");
  };

  return (
    <SpaceBetween size="l">
      <Header
        variant="h1"
        actions={
          <Button
            iconName="arrow-left"
            onClick={onBack}
            data-testid="trace-detail-back"
          >
            {t("Back to Playground")}
          </Button>
        }
      >
        {t("Trace detail")}
      </Header>

      <Container
        header={<Header variant="h2">{t("Resolution summary")}</Header>}
      >
        <SpaceBetween size="m">
          <ColumnLayout columns={3} variant="text-grid">
            <KeyValuePairs
              items={[
                { label: t("Question"), value: userQuery },
                {
                  label: t("Answer"),
                  value: content
                    ? content.length > 120
                      ? `${content.slice(0, 120)}...`
                      : content
                    : "—",
                },
              ]}
            />
            <KeyValuePairs
              items={[
                {
                  label: t("Total latency"),
                  value: formatDurationMs(totalLatencyMs),
                },
                {
                  label: t("Tier outcome"),
                  value: (
                    <Badge color={tierBadgeColor(tier, executionMode)}>
                      {tierOutcome(
                        tier,
                        trace,
                        t,
                        executionMode,
                        guardrailBlocked,
                      )}
                    </Badge>
                  ),
                },
                {
                  label: t("Request ID"),
                  value: (
                    <button
                      type="button"
                      onClick={() =>
                        navigator.clipboard.writeText(requestId ?? "")
                      }
                      style={{
                        fontFamily:
                          "ui-monospace, SFMono-Regular, Menlo, monospace",
                        fontSize: 12,
                        padding: "2px 6px",
                        background: "transparent",
                        border:
                          "1px solid var(--color-border-input-default, #ccc)",
                        borderRadius: 3,
                        cursor: "pointer",
                        color: "inherit",
                      }}
                    >
                      {requestId ?? "—"}
                    </button>
                  ),
                },
              ]}
            />
            <KeyValuePairs
              items={[
                {
                  label: t("Principal"),
                  value: metadata.principal ? (
                    <>
                      <Badge color="green">{t("human")}</Badge>{" "}
                      {String(metadata.principal)}
                    </>
                  ) : (
                    "—"
                  ),
                },
                {
                  label: t("Namespace"),
                  value: metadata.namespace ? String(metadata.namespace) : "—",
                },
                {
                  label: t("Model"),
                  value: metadata.modelId ? String(metadata.modelId) : "—",
                },
                ...(isGraphAnswer(trace)
                  ? [
                      {
                        label: t("Answered from"),
                        value: (
                          <Badge color="blue">{t("Graph (SPARQL)")}</Badge>
                        ),
                      },
                    ]
                  : []),
              ]}
            />
          </ColumnLayout>
          <SpaceBetween size="xs">
            <Box variant="small" fontWeight="bold">
              {t("Boundary controls")}
            </Box>
            <SpaceBetween size="xxs" direction="horizontal">
              <Badge color={boundaryColor(cedarStatus)}>
                {t("Cedar: {status}", {
                  status: boundaryStatusLabel(cedarStatus, t),
                })}
              </Badge>
              <Badge color={boundaryColor(firewallStatus)}>
                {firewallLabel(
                  trace.find((s) => FIREWALL_STEP_IDS.has(s.step))?.step,
                ) === "SPARQL Firewall"
                  ? t("SPARQL Firewall: {status}", {
                      status: boundaryStatusLabel(firewallStatus, t),
                    })
                  : t("SQL Firewall: {status}", {
                      status: boundaryStatusLabel(firewallStatus, t),
                    })}
              </Badge>
              <Badge color={boundaryColor(guardrailStatus)}>
                {t("Guardrails: {status}", {
                  status: boundaryStatusLabel(guardrailStatus, t),
                })}
              </Badge>
              <Badge color={boundaryColor(shaclStatus)}>
                {t("Rules: {status}", {
                  status: shaclBadgeLabel(trace, shaclStatus),
                })}
              </Badge>
            </SpaceBetween>
          </SpaceBetween>
        </SpaceBetween>
      </Container>

      <Container
        header={<Header variant="h2">{t("Compiled artifacts")}</Header>}
      >
        <ExpandableSection
          headerText={t("SPARQL & SQL")}
          defaultExpanded={true}
        >
          <SpaceBetween size="s">
            {sparqlGenerated && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SPARQL
                </Box>
                <Box variant="code">
                  <pre className="coa-code-block">{sparqlGenerated}</pre>
                </Box>
              </Box>
            )}
            {queryUsed && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SQL
                </Box>
                <Box variant="code">
                  <pre className="coa-code-block">{queryUsed}</pre>
                </Box>
              </Box>
            )}
            {!sparqlGenerated && !queryUsed && (
              <Box color="text-body-secondary">
                {t("No compiled artifacts for this request.")}
              </Box>
            )}
          </SpaceBetween>
        </ExpandableSection>
      </Container>

      <TraceTable trace={trace} />

      <ShaclConformanceSection trace={trace} />

      <RuleWarningsSection trace={trace} />
    </SpaceBetween>
  );
}

// ── Rule (SHACL) warnings ───────────────────────────────────────────

/**
 * Compact rule conformance summary for the full trace page: one summary
 * line (issues · shapes · constraints · duration) plus one line per
 * (shape, constraint-component) group. Renders only when validation actually ran
 * AND found violations — a clean pass / skip is already conveyed by the Boundary
 * controls "Rules" badge, so this section stays out of the way otherwise.
 *
 * Group counts come from the backend `violationsByGroup` aggregate (exact even
 * when the raw per-row warning list is capped), and the visible group list is
 * itself capped with a "+N more" line so a large violation set stays readable.
 */
const MAX_SHOWN_GROUPS = 10;
const MAX_SHOWN_RULES = 10;

export function ShaclConformanceSection({ trace }: { trace: TraceStep[] }) {
  const { t } = useAppI18n();
  const summary = getShaclSummary(trace);
  if (!summary) return null;

  // Skipped: surface the honest reason (never a clean "all passed"). A benign
  // "no shapes published" skip is not worth a whole section, so only the
  // operationally-interesting skips (row cap / error / timeout / saturated /
  // disabled) render here; the boundary badge covers the rest as "n/a".
  const NOTABLE_SKIPS = new Set([
    "row_cap",
    "validator_error",
    "validator_timeout",
    "validator_saturated",
    "disabled",
  ]);
  if (!summary.ran) {
    if (!summary.skipReason || !NOTABLE_SKIPS.has(summary.skipReason)) {
      return null;
    }
    return (
      <Container
        header={
          <Header
            variant="h2"
            description={t(
              "Runtime rule validation did not run for this result.",
            )}
          >
            {t("Rule conformance")}
          </Header>
        }
      >
        <Box variant="small" color="text-body-secondary">
          <StatusIndicator type="info" />{" "}
          {t("Skipped — {reason}.", {
            reason: skipReasonText(summary.skipReason, summary.detail, t),
          })}
        </Box>
      </Container>
    );
  }

  // Show section when: violations exist, partial run, or rules were checked (even if all passed)
  const hasViolations = summary.violationCount > 0;
  const hasRules = summary.rules.length > 0;
  if (!hasViolations && !summary.partial && !hasRules) {
    return null;
  }
  const shown = summary.groups.slice(0, MAX_SHOWN_GROUPS);
  const hiddenGroups = summary.groups.length - shown.length;
  const shownRules = summary.rules.slice(0, MAX_SHOWN_RULES);

  return (
    <Container
      header={
        <Header
          variant="h2"
          description={
            !hasViolations && !summary.partial
              ? t("The rules checked on this result.")
              : summary.source === "tier3-graph"
                ? t(
                    "Rules that some namespace instances did not satisfy. Informational — the answer was still returned.",
                  )
                : t(
                    "Rules that some returned rows did not satisfy. Informational — the rows were still returned in the answer.",
                  )
          }
        >
          {t("Rule conformance")}
        </Header>
      }
    >
      <SpaceBetween size="s">
        <Box variant="small" color="text-body-secondary">
          {t("{issues} · {rules} checked · {duration} ms", {
            issues: countText(summary.violationCount, "issue", t),
            rules: shaclRulesLabel(summary, t),
            duration: summary.durationMs,
          })}
        </Box>
        {summary.partial && (
          <Box variant="small" data-testid="shacl-partial">
            <StatusIndicator type="warning" />{" "}
            {t(
              "Some rules could not be checked ({reason}); the results shown are from the rules that ran.",
              {
                reason: skipReasonText(
                  summary.partialReason ?? "validator_error",
                  summary.detail,
                  t,
                ),
              },
            )}
          </Box>
        )}
        {hasViolations && (
          <SpaceBetween size="xxs">
            {shown.map((g, i) => (
              <Box key={`${g.label}-${g.component}-${i}`} variant="small">
                <StatusIndicator type="warning" />{" "}
                {groupLineText(g, summary.unit, t)}
              </Box>
            ))}
            {hiddenGroups > 0 && (
              <Box variant="small" color="text-body-secondary">
                +{countText(hiddenGroups, "more rule group", t)}
              </Box>
            )}
          </SpaceBetween>
        )}
        {hasRules && (
          <>
            <Box variant="small" color="text-body-secondary" fontWeight="bold">
              {rulesHeadingText(shownRules.length, summary.rulesTotal, t)}
            </Box>
            <SpaceBetween size="xxs">
              {shownRules.map((rule, i) => {
                const statusType =
                  rule.result === "passed"
                    ? "success"
                    : rule.result === "violated"
                      ? "warning"
                      : "info";
                return (
                  <Box key={`${rule.name}-${i}`} variant="small">
                    <StatusIndicator type={statusType} />{" "}
                    {ruleLineText(rule, summary.unit, summary.groups, t)}
                  </Box>
                );
              })}
            </SpaceBetween>
          </>
        )}
      </SpaceBetween>
    </Container>
  );
}

interface IndexedWarning extends ConformanceWarning {
  _index: number;
}

/**
 * Actionable per-row SHACL conformance warnings for the full trace page. Unlike
 * the inline panels (which summarize), this surfaces every warning as a sortable
 * table — Row / Constraint / Reason — so a user can see exactly which returned
 * rows violated which published constraint and why. Rows were still returned
 * (validation is informational/non-blocking), so this is a rule report,
 * not an error.
 */
export function RuleWarningsSection({ trace }: { trace: TraceStep[] }) {
  const { t } = useAppI18n();
  // Select the WORST shacl_validate step, not the first. A trace
  // can carry several shacl_validate steps (row path + Tier-3, or retried folds);
  // `trace.find` returned the FIRST, so a later violation could sit under this
  // panel while an earlier clean step rendered nothing. pickWorstShaclStep ranks
  // ran-over-skipped and higher-violation-count first — the same helper the badge
  // uses — so the detail table and the badge now agree on which step they show.
  const shaclStep = pickWorstShaclStep(trace);
  const warnings = shaclStep?.conformanceWarnings ?? [];
  // Columns that carried NO constraint. "8 rows validated" must not be
  // read as "every column of those 8 rows was checked".
  const rawDetail = shaclStep?.detail;
  const detail = isRecord(rawDetail) ? rawDetail : undefined;
  const rawColumns = detail?.unvalidatedColumns;
  const unvalidatedColumns: string[] = Array.isArray(rawColumns)
    ? rawColumns.filter((c): c is string => typeof c === "string")
    : [];
  const unvalidatedCount =
    typeof detail?.unvalidatedColumnCount === "number"
      ? detail.unvalidatedColumnCount
      : unvalidatedColumns.length;

  // Render when there is EITHER a violation to show or a coverage gap to
  // disclose. Zero warnings + unvalidated columns is precisely the case where a
  // silent panel reads as "everything checked out" — the note must still appear.
  if (
    !shaclStep ||
    (warnings.length === 0 && unvalidatedColumns.length === 0)
  ) {
    return null;
  }
  const items: IndexedWarning[] = warnings.map((w, i) => ({
    ...w,
    _index: i,
  }));
  // Tier-3 graph validation has no result rows — each warning names the namespace
  // ENTITY (focusNode IRI) that failed, not a row index. Switch the first column
  // and copy accordingly so the unstructured demo shows the offending instance.
  const isGraph =
    detail?.source === "tier3-graph" ||
    detail?.instancesValidated !== undefined ||
    items.some(
      (w) => typeof w.focusNode === "string" && w.focusNode.length > 0,
    );

  return (
    <Container
      header={
        <Header
          variant="h2"
          description={
            warnings.length > 0
              ? isGraph
                ? t(
                    "Namespace instances that did not conform to the published rules. These are informational — the answer was still returned.",
                  )
                : t(
                    "Rows that did not conform to the namespace's published rules. These are informational — the rows were still returned in the answer.",
                  )
              : t(
                  "No rule violations were found in the validated columns. Coverage is limited to the columns listed below.",
                )
          }
          counter={`(${warnings.length})`}
        >
          {t("Rule warnings")}
        </Header>
      }
    >
      {unvalidatedColumns.length > 0 && (
        <Box
          variant="small"
          color="text-status-inactive"
          padding={{ bottom: "s" }}
        >
          Coverage: {unvalidatedCount} projected{" "}
          {unvalidatedCount === 1 ? "column has" : "columns have"} no published
          constraint and {unvalidatedCount === 1 ? "was" : "were"} not validated
          — {unvalidatedColumns.join(", ")}
          {unvalidatedCount > unvalidatedColumns.length &&
            ` (+${unvalidatedCount - unvalidatedColumns.length} more)`}
          . Absence of a warning for these columns does not mean the values are
          correct.
        </Box>
      )}
      <Table
        variant="borderless"
        columnDefinitions={[
          {
            id: "row",
            header: isGraph ? "Entity" : "Result row",
            cell: (item: IndexedWarning) =>
              isGraph
                ? item.focusNode
                  ? shortShapeName(item.focusNode)
                  : "(instance)"
                : `Row ${item.row}`,
            width: isGraph ? 200 : 110,
          },
          {
            id: "constraint",
            header: "Rule",
            cell: (item: IndexedWarning) => (
              <Box variant="span" fontSize="body-s">
                {item.rule || shortShapeName(item.shape)}
                {item.derived && (
                  <>
                    {" "}
                    <Box
                      variant="span"
                      fontSize="body-s"
                      color="text-status-info"
                    >
                      (rule-derived)
                    </Box>
                  </>
                )}
              </Box>
            ),
            width: 260,
          },
          {
            id: "reason",
            header: "Reason",
            cell: (item: IndexedWarning) => item.message,
          },
        ]}
        items={items}
        trackBy={(item) => `${item.row}-${item._index}`}
        empty={t("No rule warnings.")}
      />
    </Container>
  );
}

// ── Trace Table ─────────────────────────────────────────────────────

interface IndexedTraceStep extends TraceStep {
  _index: number;
}

function TraceTable({ trace }: { trace: TraceStep[] }) {
  const { t } = useAppI18n();
  const items: IndexedTraceStep[] = trace.map((step, i) => ({
    ...step,
    _index: i,
  }));

  return (
    <Table
      variant="borderless"
      header={
        <Header
          variant="h2"
          description={t(
            "Every tier the request passed through, with the MCP tool invoked and the per-step latency.",
          )}
        >
          {t("Tier trace")}
        </Header>
      }
      columnDefinitions={[
        {
          id: "step",
          header: t("Step"),
          cell: (item: IndexedTraceStep) => item._index + 1,
          width: 60,
        },
        {
          id: "tier",
          header: t("Tier"),
          cell: (item: IndexedTraceStep) => {
            const tierNum = extractTier(item.step);
            return tierNum ? (
              <Badge color={tierBadgeColor(tierNum)}>
                {t("Tier {tier}", { tier: tierNum })}
              </Badge>
            ) : (
              "—"
            );
          },
        },
        {
          id: "stage",
          header: t("Stage"),
          cell: (item: IndexedTraceStep) =>
            localizeTraceStep(t, item.step, item.status),
        },
        {
          id: "status",
          header: t("Status"),
          cell: (item: IndexedTraceStep) => (
            <StatusIndicator
              type={
                isShaclStep(item.step)
                  ? shaclStepStatus(item.status, shaclStepCount(item))
                  : mapTraceStatus(item.status)
              }
            >
              {localizeTraceStatus(t, item.status)}
            </StatusIndicator>
          ),
        },
        {
          id: "duration",
          header: t("Duration"),
          cell: (item: IndexedTraceStep) => formatDurationMs(item.durationMs),
          width: 100,
        },
        {
          id: "detail",
          header: t("Detail"),
          cell: (item: IndexedTraceStep) =>
            // Use the curated per-step formatter for shacl_validate so the cell
            // reads "N rule warnings across M rows"; the actionable
            // per-row list is rendered in its own section below the table.
            item.step === "shacl_validate"
              ? formatStepDetail(item, t)
              : formatDetail(item.detail),
        },
      ]}
      items={items}
      trackBy={(item) => `${item.step}-${item._index}`}
    />
  );
}

// ── Helpers ─────────────────────────────────────────────────────────

type BoundaryStatus =
  | "allow"
  | "ok"
  | "passed"
  | "conforms"
  | "warnings"
  | "suppressed"
  | "blocked"
  | "n/a";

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

// Falls back to guardrailBlocked for traces without a guardrail step.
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

// SHACL rule validation is INFORMATIONAL and non-blocking: the step is
// status="success" whether or not rows conformed, so we distinguish conforms vs
// warnings from the violation count rather than status. A skip is "n/a".
export function getShaclStatus(trace: TraceStep[]): BoundaryStatus {
  const summary = getShaclSummary(trace);
  if (!summary) return "n/a";
  // Strict-mode blocking that withheld rows is a suppression (red), which takes
  // precedence over the informational warnings/conforms states.
  if (summary.blockingRan) return "suppressed";
  if (!summary.ran) return "n/a";
  return summary.violationCount > 0 ? "warnings" : "conforms";
}

// Boundary-controls badge label: show the violation count on the warnings path
// ("1 warning" / "3 warnings"), else the plain status ("conforms" / "n/a").
export function shaclBadgeLabel(
  trace: TraceStep[],
  status: BoundaryStatus,
): string {
  if (status === "suppressed") {
    const summary = getShaclSummary(trace);
    return `${plural(summary?.suppressedCount ?? 0, "row")} suppressed`;
  }
  if (status !== "warnings") return status;
  const summary = getShaclSummary(trace);
  return plural(summary?.violationCount ?? 0, "warning");
}

function boundaryColor(
  status: BoundaryStatus | string,
): "green" | "red" | "blue" | "grey" {
  if (
    status === "allow" ||
    status === "ok" ||
    status === "passed" ||
    status === "conforms"
  )
    return "green";
  if (status === "blocked" || status === "suppressed") return "red";
  // Informational (non-blocking) rule warnings — not a failure.
  if (status === "warnings") return "blue";
  return "grey";
}

function boundaryStatusLabel(status: BoundaryStatus, t: AppTranslate): string {
  switch (status) {
    case "allow":
      return t("allow");
    case "ok":
      return t("ok");
    case "passed":
      return t("passed");
    case "blocked":
      return t("blocked");
    default:
      return t("n/a");
  }
}

function extractTier(stepId: string): number | null {
  if (stepId.startsWith("t1.") || stepId.startsWith("tier1")) return 1;
  if (stepId.startsWith("t2.") || stepId.startsWith("tier2")) return 2;
  if (stepId.startsWith("t3.") || stepId.startsWith("tier3")) return 3;
  return null;
}

function formatDetail(
  detail: string | Record<string, unknown> | undefined,
): string {
  if (!detail) return "—";
  if (typeof detail === "string") return detail;
  const entries = Object.entries(detail);
  if (entries.length === 0) return "—";
  return entries
    .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(", ");
}
