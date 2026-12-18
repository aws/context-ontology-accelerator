// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Processing trace panel — shows step-by-step pipeline trace with timing.
 */
import React, { useState } from "react";
import {
  Badge,
  Box,
  ExpandableSection,
  SpaceBetween,
  Spinner,
  StatusIndicator,
} from "@cloudscape-design/components";
import type { TraceStep } from "@app-types";
import { formatStepDetail } from "@components/Chat/RationalePanel/format-step-detail";
import {
  countText,
  getShaclSummary,
  groupLineText,
  ruleLineText,
  rulesHeadingText,
  type ShaclSummary,
} from "@components/Chat/shacl-summary";
import {
  HIDDEN_UNLESS_DENIED,
  PARALLEL_RETRIEVE_GROUP,
  RETRIEVE_CHILD_STEPS,
  localizeTraceStep,
  isShaclStep,
  mapTraceStatus,
  shaclStepCount,
  shaclStepStatus,
} from "@components/Chat/step-labels";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import "../chat.css";

export interface TracePanelProps {
  steps: TraceStep[];
  /** Whether more steps may still arrive (live streaming mode). */
  isLive: boolean;
}

function shouldShowStep(step: TraceStep): boolean {
  if (RETRIEVE_CHILD_STEPS.has(step.step)) {
    return false;
  }
  if (HIDDEN_UNLESS_DENIED.has(step.step)) {
    return step.status === "denied" || step.status === "error";
  }
  return true;
}

/**
 * Expandable trace panel showing each pipeline step with status + timing.
 */
export const TracePanel: React.FC<TracePanelProps> = ({ steps, isLive }) => {
  const { t } = useAppI18n();
  if (steps.length === 0 && !isLive) return null;

  const visibleSteps = steps.filter(shouldShowStep);

  return (
    <ExpandableSection
      headerText={t(
        visibleSteps.length === 1
          ? "Processing trace ({count} step)"
          : "Processing trace ({count} steps)",
        { count: visibleSteps.length },
      )}
      variant="footer"
      defaultExpanded={false}
    >
      <SpaceBetween size="xs">
        {visibleSteps.map((step, index) => {
          const children =
            step.step === PARALLEL_RETRIEVE_GROUP
              ? steps.filter((s) => s.parallelGroup === PARALLEL_RETRIEVE_GROUP)
              : [];
          return (
            <TraceStepRow
              key={`${step.step}-${index}`}
              step={step}
              childSteps={children}
            />
          );
        })}
        {isLive && (
          <Box padding={{ top: "xs" }}>
            <Spinner size="normal" />
          </Box>
        )}
      </SpaceBetween>
    </ExpandableSection>
  );
};

function TraceStepRow({
  step,
  childSteps = [],
}: {
  step: TraceStep;
  childSteps?: TraceStep[];
}) {
  const { t } = useAppI18n();
  const [expanded, setExpanded] = useState(false);
  const warnings = step.conformanceWarnings ?? [];
  const hasWarnings = warnings.length > 0;
  const summary =
    step.step === "shacl_validate" ? getShaclSummary([step]) : null;
  const hasRules = summary && summary.ran && summary.rules.length > 0;
  const hasDetail = Boolean(
    step.detail || step.message || step.toolUsed || hasWarnings || hasRules,
  );
  const durationLabel =
    step.wallMs != null
      ? t("{duration}ms wall", { duration: step.wallMs })
      : t("{duration}ms", { duration: step.durationMs });
  // Both SHACL steps report status="success" even when degraded (warnings /
  // withheld rows), so route them through shaclStepStatus. isShaclStep keeps
  // shacl_blocking from being missed the way an inline == "shacl_validate" did.
  const statusType = isShaclStep(step.step)
    ? shaclStepStatus(step.status, shaclStepCount(step))
    : mapTraceStatus(step.status);
  // localizeTraceStep resolves the curated SHACL display label (via
  // STEP_DISPLAY_NAMES) for SHACL steps and the i18n label for all others.
  const label = localizeTraceStep(t, step.step, step.status);

  return (
    <div>
      <div
        className="trace-step-row"
        style={{ cursor: hasDetail ? "pointer" : "default" }}
        onClick={() => hasDetail && setExpanded(!expanded)}
        onKeyDown={(e) => {
          if (hasDetail && (e.key === "Enter" || e.key === " ")) {
            e.preventDefault();
            setExpanded(!expanded);
          }
        }}
        role={hasDetail ? "button" : undefined}
        tabIndex={hasDetail ? 0 : undefined}
        aria-expanded={hasDetail ? expanded : undefined}
        aria-label={t("Trace step: {step}", { step: label })}
      >
        <StatusIndicator type={statusType}>{label}</StatusIndicator>
        <Badge color="blue">{durationLabel}</Badge>
        {hasWarnings && (
          <Badge color="severity-medium">
            {countText(warnings.length, "rule warning", t)}
          </Badge>
        )}
        {hasDetail && (
          <Box variant="span" fontSize="body-s" color="text-body-secondary">
            {expanded ? "▾" : "▸"}
          </Box>
        )}
      </div>
      {expanded && hasDetail && (
        <div className="trace-step-detail">
          {step.toolUsed && (
            <Box variant="span" fontSize="body-s" color="text-body-secondary">
              {t("Tool: {tool}", { tool: step.toolUsed })}
            </Box>
          )}
          {(step.detail || step.message) && (
            <pre className="trace-step-code">{formatStepDetail(step, t)}</pre>
          )}
          {summary && (hasWarnings || hasRules) && (
            <ConformanceWarnings summary={summary} />
          )}
        </div>
      )}
      {childSteps.length > 0 && (
        <div className="trace-step-children">
          <SpaceBetween size="xxs">
            {childSteps.map((child, i) => (
              <div key={`${child.step}-${i}`} className="trace-step-row">
                <Box
                  variant="span"
                  fontSize="body-s"
                  color="text-body-secondary"
                >
                  ├
                </Box>
                <StatusIndicator type={mapTraceStatus(child.status)}>
                  {localizeTraceStep(t, child.step, child.status)}
                </StatusIndicator>
                <Badge color="grey">
                  {t("{duration}ms", { duration: child.durationMs })}
                </Badge>
                {child.toolUsed && (
                  <Box
                    variant="span"
                    fontSize="body-s"
                    color="text-body-secondary"
                  >
                    {child.toolUsed}
                  </Box>
                )}
              </div>
            ))}
          </SpaceBetween>
        </div>
      )}
    </div>
  );
}

/**
 * Grouped SHACL conformance summary for the shacl_validate step in the inline
 * trace panel: one line per (shape, constraint-component) with a distinct-row
 * count, capped with a "+N more" line. Uses the shared summary helper so it reads
 * the backend `violationsByGroup` aggregate (exact even when the raw per-row list
 * is capped) and matches the full TraceDetail page. Informational — rows were
 * still returned to the user.
 */
function ConformanceWarnings({ summary }: { summary: ShaclSummary }) {
  const { t } = useAppI18n();
  const MAX_SHOWN = 6;
  const MAX_RULES = 6;
  const shown = summary.groups.slice(0, MAX_SHOWN);
  const hidden = summary.groups.length - shown.length;
  const hasWarnings = summary.groups.length > 0;
  const rules = summary.rules.slice(0, MAX_RULES);
  const rulesTotal = summary.rulesTotal;
  const hasRules = summary.ran && rules.length > 0;

  if (!hasWarnings && !hasRules) return null;

  return (
    <Box padding={{ top: "xxs" }}>
      {hasWarnings && (
        <>
          <Box fontSize="body-s" color="text-status-warning" fontWeight="bold">
            {summary.unit === "instance"
              ? t(
                  "Rule warnings (informational — the answer was still returned):",
                )
              : t("Rule warnings (informational — rows were still returned):")}
          </Box>
          <ul className="shacl-warning-list">
            {shown.map((g, i) => (
              <li key={`${g.label}-${g.component}-${i}`}>
                <Box variant="span" fontSize="body-s">
                  {groupLineText(g, summary.unit, t)}
                </Box>
              </li>
            ))}
          </ul>
          {hidden > 0 && (
            <Box fontSize="body-s" color="text-body-secondary">
              +{countText(hidden, "more rule group", t)}
            </Box>
          )}
        </>
      )}
      {hasRules && (
        <>
          <Box
            fontSize="body-s"
            color="text-body-secondary"
            fontWeight="bold"
            margin={{ top: hasWarnings ? "xs" : undefined }}
          >
            {rulesHeadingText(rules.length, rulesTotal, t)}
          </Box>
          <ul className="shacl-warning-list">
            {rules.map((rule, i) => (
              <li key={`${rule.name}-${i}`}>
                <Box variant="span" fontSize="body-s">
                  {ruleLineText(rule, summary.unit, summary.groups, t)}
                </Box>
              </li>
            ))}
          </ul>
        </>
      )}
    </Box>
  );
}
