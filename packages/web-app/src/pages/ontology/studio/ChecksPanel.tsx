// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The Checks tab of the Ontology designer: the structural findings of
 * the revision on screen, grouped by kind with the errors first, what
 * structured queries cannot answer in it, and its comparison with the data
 * outside the draft, fetched again for every revision. A line under the
 * heading counts the lines of all of them by severity, and each is a section
 * whose header counts its own. **Run full validation** starts the
 * proposal's validate job, which reads the draft too, and polls it.
 */
import React, { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Link from "@cloudscape-design/components/link";
import Popover from "@cloudscape-design/components/popover";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import type { ApiClient } from "@components/ApiClientProvider";
import type { AppMessage } from "../../../i18n/appMessages";
import {
  getProposalValidationJob,
  validateProposal,
  type ProposalValidationJob,
} from "../../../services/ontology-engine";
import {
  getStudioChecks,
  type StudioChecks,
  type StudioDataChecks,
  type StudioFinding,
  type StudioFindingSeverity,
  type StudioRuleFinding,
  type StudioRuleGroup,
  type StudioRulesCheck,
  type StudioStructuredCheck,
  type StudioStructuredGroup,
  type StudioStructuredTerm,
} from "../../../services/studio";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import { hiddenMetricsText } from "../versions/versions-helpers";
import { validationStartFailure } from "../induce/helpers";
import { errorMessage, iriTail } from "./studio-helpers";
import { StructuredQueriesInfo } from "./StructuredQueriesInfo";
import {
  errorSentence,
  findingMessage,
  studioMessageText,
} from "./studio-messages";
import "./studio.css";

/** How often a running validation job is polled. */
export const VALIDATION_POLL_MS = 2000;
/**
 * Failed reads of a running validation job in a row after which it is given
 * up on, so Run full validation can start another one.
 */
export const MAX_FAILED_POLLS = 4;
/** The findings an "Ask the assistant" message names. */
const ASKED_FINDINGS = 10;
/** The terms each structured-query finding links to. */
const SHOWN_TERMS = 20;

/** What a line of the panel says, shown by the colour of its icon. */
type LineType = StudioFindingSeverity | "success";

/** The name of each line's icon, for a screen reader: only the icon is coloured. */
const LINE_TYPE_NAMES: Record<LineType, AppMessage> = {
  error: "Error",
  warning: "Warning",
  info: "Info",
  success: "Success",
};

/** How many lines of each severity the panel, or one of its sections, shows. */
export type SeverityCounts = Record<StudioFindingSeverity, number>;

/** The section of each kind of finding (the engine's `code`), with its counts by severity. */
const GROUP_TITLES: Readonly<Record<string, AppMessage>> = {
  DANGLING_DOMAIN: "Unknown domains ({findings})",
  DANGLING_RANGE: "Unknown ranges ({findings})",
  DATATYPE_RANGE_NOT_DATATYPE: "Classes used as datatypes ({findings})",
  SUBCLASS_CYCLE: "Subclass cycles ({findings})",
  MISSING_LABEL: "Missing labels ({findings})",
  DUPLICATE_LABEL: "Shared labels ({findings})",
  ISOLATED_CLASS: "Unconnected classes ({findings})",
};
/** A kind of finding this panel does not know. */
const OTHER_FINDINGS: AppMessage = "Other findings ({findings})";

/** The findings of one kind, worst first. */
export interface FindingGroup {
  code: string;
  findings: StudioFinding[];
  /** It holds an error. */
  hasError: boolean;
}

/**
 * The findings by kind (the kinds this panel does not know together), each
 * kind where its first finding is in the engine's list, worst first; a kind
 * with an error comes before every kind without one.
 */
export function groupFindings(findings: StudioFinding[]): FindingGroup[] {
  const groups = new Map<string, FindingGroup>();
  for (const f of findings) {
    const code = Object.hasOwn(GROUP_TITLES, f.code) ? f.code : "";
    let group = groups.get(code);
    if (!group) {
      group = { code, findings: [], hasError: false };
      groups.set(code, group);
    }
    group.findings.push(f);
    if (f.severity === "error") group.hasError = true;
  }
  const all = [...groups.values()];
  return [...all.filter((g) => g.hasError), ...all.filter((g) => !g.hasError)];
}

function sumCounts(parts: SeverityCounts[]): SeverityCounts {
  return parts.reduce(
    (sum, part) => ({
      error: sum.error + part.error,
      warning: sum.warning + part.warning,
      info: sum.info + part.info,
    }),
    { error: 0, warning: 0, info: 0 },
  );
}

/** One severity's count: "1 error", "2 warnings", "3 info". */
function severityCount(
  severity: StudioFindingSeverity,
  count: number,
  t: AppTranslate,
): string {
  switch (severity) {
    case "error":
      return t(count === 1 ? "{count} error" : "{count} errors", { count });
    case "warning":
      return t(count === 1 ? "{count} warning" : "{count} warnings", {
        count,
      });
    default:
      return t("{count} info", { count });
  }
}

/**
 * The counts as a list, errors first: every severity ("0 errors, 3 warnings,
 * 2 info"), or with `nonZero` only those a section holds ("1 warning, 2
 * info"), empty when it holds none.
 */
function countsText(
  counts: SeverityCounts,
  t: AppTranslate,
  nonZero = false,
): string {
  const severities: StudioFindingSeverity[] = ["error", "warning", "info"];
  return joinList(
    severities
      .filter((s) => !nonZero || counts[s] > 0)
      .map((s) => severityCount(s, counts[s], t)),
    t,
  );
}

/** A list joined as the reader's language joins it, empty when it has no item. */
function joinList(items: string[], t: AppTranslate): string {
  const [first = "", ...rest] = items;
  return rest.reduce((joined, item) => joinItem(joined, item, t), first);
}

/** Two items of a list joined as the reader's language joins them. */
function joinItem(items: string, item: string, t: AppTranslate): string {
  return t("{items}, {item}", { items, item });
}

/** A group's section title, with its counts by severity. */
function groupTitle(group: FindingGroup, t: AppTranslate): string {
  const counts: SeverityCounts = { error: 0, warning: 0, info: 0 };
  for (const f of group.findings) counts[f.severity]++;
  return t(GROUP_TITLES[group.code] ?? OTHER_FINDINGS, {
    findings: countsText(counts, t, true),
  });
}

/**
 * A line of the panel: its status icon, the only coloured part, then its
 * text. The text wraps between words, and breaks a word only when it is
 * longer than the line (a long IRI).
 */
function StatusLine({
  type,
  children,
}: {
  type: LineType;
  children: React.ReactNode;
}) {
  const { t } = useAppI18n();
  return (
    <div className="coa-status-line">
      <StatusIndicator type={type} iconAriaLabel={t(LINE_TYPE_NAMES[type])} />
      <span style={{ wordBreak: "normal", overflowWrap: "anywhere" }}>
        {children}
      </span>
    </div>
  );
}

export interface ChecksPanelProps {
  apiClient: ApiClient;
  namespace: string;
  proposalId: string;
  /**
   * The revision on screen; a new one checks again, and a full validation of
   * an earlier one says it is out of date.
   */
  revision: number;
  /** The draft is under review: only then does its chat take a message. */
  editable: boolean;
  /**
   * The draft is read-only (its proposal left review): Ask the assistant is
   * not offered, and the description does not say that the checks update.
   */
  readOnly?: boolean;
  /**
   * Why a read-only draft is closed, such as "This proposal was accepted as
   * v5.": nothing is left to validate, so Run full validation gives it instead
   * of running, as Validate does on the proposal page.
   */
  closedReason?: string;
  /**
   * Why the caller's role may not change the draft. Set, a full validation
   * (a `manageOntology` request) is not offered either, whatever the draft's state.
   */
  deniedReason?: string;
  onOpenTerm: (iri: string) => void;
  /** Prefill the chat with a message and switch to it. */
  onAsk: (text: string) => void;
}

function Finding({
  finding,
  onOpenTerm,
}: {
  finding: StudioFinding;
  onOpenTerm: (iri: string) => void;
}) {
  const { t } = useAppI18n();
  return (
    <SpaceBetween size="xxs">
      <StatusLine type={finding.severity}>
        {studioMessageText(t, findingMessage(finding), finding.message)}
      </StatusLine>
      <SpaceBetween direction="horizontal" size="xs">
        {finding.iris.map((iri) => (
          <Link
            key={iri}
            variant="secondary"
            fontSize="body-s"
            onFollow={(e) => {
              e.preventDefault();
              onOpenTerm(iri);
            }}
          >
            {iriTail(iri)}
          </Link>
        ))}
      </SpaceBetween>
    </SpaceBetween>
  );
}

function SectionError({ error }: { error: string }) {
  return <StatusLine type="warning">{error}</StatusLine>;
}

const NO_TERMS: StudioStructuredGroup = { count: 0, terms: [] };

/**
 * One structured-query finding: its sentence, then its first terms, as links
 * when they can be opened (a term the draft deleted cannot).
 */
function StructuredFinding({
  type,
  text,
  group,
  detail,
  onOpenTerm,
}: {
  type: LineType;
  text: string;
  group: StudioStructuredGroup;
  /** What to show after a term's label, such as its table name. */
  detail?: (term: StudioStructuredTerm) => string | undefined;
  onOpenTerm?: (iri: string) => void;
}) {
  const { t } = useAppI18n();
  const shown = group.terms.slice(0, SHOWN_TERMS);
  return (
    <SpaceBetween size="xxs">
      <StatusLine type={type}>{text}</StatusLine>
      <SpaceBetween direction="horizontal" size="xs">
        {shown.map((term) => {
          const extra = detail?.(term);
          const name = extra
            ? t("{label} ({name})", { label: term.label, name: extra })
            : term.label;
          if (!onOpenTerm)
            return (
              <Box key={term.iri} variant="small">
                {name}
              </Box>
            );
          return (
            <Link
              key={term.iri}
              variant="secondary"
              fontSize="body-s"
              onFollow={(e) => {
                e.preventDefault();
                onOpenTerm(term.iri);
              }}
            >
              {name}
            </Link>
          );
        })}
        {group.count > shown.length && (
          <Box variant="small" color="text-body-secondary">
            {t("and {count} more", { count: group.count - shown.length })}
          </Box>
        )}
      </SpaceBetween>
    </SpaceBetween>
  );
}

/**
 * The lines the structured-query section lists, by severity, as its icons
 * show them: the version the draft was built on could not be read, the draft
 * maps no table, and each kind of term it lists.
 */
export function structuredCounts(
  structured: StudioStructuredCheck,
): SeverityCounts {
  const warnings = [
    structured.error,
    structured.mapsNoTable,
    (structured.removedMappedClasses ?? NO_TERMS).count,
    (structured.removedMappedProperties ?? NO_TERMS).count,
    structured.unmappedProperties.count,
    structured.multiTableClasses.count,
  ];
  const info = [
    structured.unmappedClasses.count,
    structured.labelDiffers.count,
  ];
  return {
    error: 0,
    warning: warnings.filter(Boolean).length,
    info: info.filter(Boolean).length,
  };
}

/**
 * The lines the data sections list, by severity, as their icons show them:
 * each problem line is an error (the missing tables, the missing columns,
 * and the governed metrics that would break, one line however many and
 * whether or not the caller may see them), and a section that could not be
 * checked is a warning.
 */
export function dataCounts({
  tables,
  metrics,
}: StudioDataChecks): SeverityCounts {
  const missing = [tables.missing?.length, tables.missingColumns?.length];
  const breaking =
    (metrics.breaking ?? []).length > 0 || metrics.hidden ? 1 : 0;
  return {
    error:
      (tables.error ? 0 : missing.filter(Boolean).length) +
      (metrics.error ? 0 : breaking),
    warning: [tables.error, metrics.error].filter(Boolean).length,
    info: 0,
  };
}

/**
 * The lines the rules section lists, by severity, as its icons show them: a
 * warning for each kind of rule it lists, however many rules, or for the
 * section when the rules could not be checked.
 */
export function rulesCounts(rules: StudioRulesCheck): SeverityCounts {
  const groups = [rules.removed, rules.renamed, rules.datatypes];
  return {
    error: 0,
    warning: rules.error ? 1 : groups.filter((g) => (g?.count ?? 0) > 0).length,
    info: 0,
  };
}

/** The lines of every section of the checks, by severity; the full validation is not one of them. */
function checkCounts(checks: StudioChecks): SeverityCounts {
  return sumCounts([
    checks.instant.counts,
    dataCounts(checks.data),
    ...(checks.structured ? [structuredCounts(checks.structured)] : []),
    ...(checks.rules ? [rulesCounts(checks.rules)] : []),
  ]);
}

/** A section's header: its title, with its counts by severity when it holds a finding. */
function sectionTitle(
  title: AppMessage,
  withFindings: AppMessage,
  counts: SeverityCounts,
  t: AppTranslate,
): string {
  const findings = countsText(counts, t, true);
  return findings ? t(withFindings, { findings }) : t(title);
}

/** What structured queries (Ontop and NL-to-SQL) cannot answer in the draft. */
function StructuredSection({
  structured,
  onOpenTerm,
}: {
  structured: StudioStructuredCheck;
  onOpenTerm: (iri: string) => void;
}) {
  const { t } = useAppI18n();
  const {
    unmappedClasses,
    unmappedProperties,
    labelDiffers,
    multiTableClasses,
    mapsNoTable,
    error,
  } = structured;
  const removedClasses = structured.removedMappedClasses ?? NO_TERMS;
  const removedProperties = structured.removedMappedProperties ?? NO_TERMS;
  const clear =
    !mapsNoTable &&
    unmappedClasses.count +
      unmappedProperties.count +
      labelDiffers.count +
      multiTableClasses.count +
      removedClasses.count +
      removedProperties.count ===
      0;
  return (
    <SpaceBetween size="s">
      {error && (
        <SectionError
          error={studioMessageText(
            t,
            errorSentence(structured.errorCode),
            error,
          )}
        />
      )}
      {mapsNoTable && (
        <StatusLine type="warning">
          {t(
            "This draft maps no table; structured queries are off after deploy.",
          )}
        </StatusLine>
      )}
      {/* Deleted from the draft: nothing to open, so the terms are not links. */}
      {removedClasses.count > 0 && (
        <StructuredFinding
          type="warning"
          text={t(
            removedClasses.count === 1
              ? "{count} mapped class is deleted; structured queries no longer answer from its tables."
              : "{count} mapped classes are deleted; structured queries no longer answer from their tables.",
            { count: removedClasses.count },
          )}
          group={removedClasses}
          detail={(term) => term.tables?.join(", ")}
        />
      )}
      {removedProperties.count > 0 && (
        <StructuredFinding
          type="warning"
          text={t(
            removedProperties.count === 1
              ? "{count} mapped attribute or relationship is deleted; structured queries no longer use its column or join."
              : "{count} mapped attributes or relationships are deleted; structured queries no longer use their columns or joins.",
            { count: removedProperties.count },
          )}
          group={removedProperties}
          detail={(term) => term.physicalName}
        />
      )}
      {unmappedProperties.count > 0 && (
        <StructuredFinding
          type="warning"
          text={t(
            unmappedProperties.count === 1
              ? "{count} attribute or relationship of a mapped class, or relationship into one, has no column or join behind it. Structured queries do not use it."
              : "{count} attributes or relationships of mapped classes, or relationships into them, have no column or join behind them. Structured queries do not use them.",
            { count: unmappedProperties.count },
          )}
          group={unmappedProperties}
          onOpenTerm={onOpenTerm}
        />
      )}
      {multiTableClasses.count > 0 && (
        <StructuredFinding
          type="warning"
          text={t(
            multiTableClasses.count === 1
              ? "{count} class is mapped from more than one table; structured queries treat it as one table."
              : "{count} classes are mapped from more than one table; structured queries treat each of them as one table.",
            { count: multiTableClasses.count },
          )}
          group={multiTableClasses}
          detail={(term) => term.tables?.join(", ")}
          onOpenTerm={onOpenTerm}
        />
      )}
      {unmappedClasses.count > 0 && (
        <StructuredFinding
          type="info"
          text={t(
            unmappedClasses.count === 1
              ? "{count} class has no table mapping. Structured queries cannot answer it."
              : "{count} classes have no table mapping. Structured queries cannot answer them.",
            { count: unmappedClasses.count },
          )}
          group={unmappedClasses}
          onOpenTerm={onOpenTerm}
        />
      )}
      {labelDiffers.count > 0 && (
        <StructuredFinding
          type="info"
          text={t(
            labelDiffers.count === 1
              ? "{count} mapped term has a label that differs from its table or column name. Structured queries keep using the table or column name."
              : "{count} mapped terms have a label that differs from their table or column name. Structured queries keep using the table and column names.",
            { count: labelDiffers.count },
          )}
          group={labelDiffers}
          detail={(term) => term.physicalName}
          onOpenTerm={onOpenTerm}
        />
      )}
      {clear && (
        <StatusLine type="success">
          {t(
            "Every class has a table mapping, and so do the attributes and relationships of mapped classes and the relationships into them.",
          )}
        </StatusLine>
      )}
    </SpaceBetween>
  );
}

function DataSections({ data }: { data: StudioDataChecks }) {
  const { t } = useAppI18n();
  const { tables, metrics } = data;
  // A section's error in the user's language, or as the engine wrote it.
  const failed = (error: string, code?: string | null) =>
    studioMessageText(t, errorSentence(code), error);
  const breaking = metrics.breaking ?? [];
  const missingTables = tables.missing ?? [];
  // Older engines check tables only.
  const missingColumns = tables.missingColumns ?? [];
  return (
    <SpaceBetween size="s">
      <SpaceBetween size="xxs">
        <Box variant="h4">{t("Source tables")}</Box>
        {tables.error ? (
          <SectionError error={failed(tables.error, tables.errorCode)} />
        ) : !tables.checked ? (
          <Box color="text-body-secondary">
            {t("The draft maps no tables.")}
          </Box>
        ) : missingTables.length > 0 || missingColumns.length > 0 ? (
          <>
            {missingTables.length > 0 && (
              <StatusLine type="error">
                {t("Not in the source catalog: {tables}", {
                  tables: missingTables.join(", "),
                })}
              </StatusLine>
            )}
            {missingColumns.length > 0 && (
              <StatusLine type="error">
                {t("Columns not in the source catalog: {columns}", {
                  columns: missingColumns
                    .map((c) => `${c.table}.${c.column}`)
                    .join(", "),
                })}
              </StatusLine>
            )}
          </>
        ) : (
          <StatusLine type="success">
            {t("Every mapped table and column is in the source catalog.")}
          </StatusLine>
        )}
      </SpaceBetween>
      <SpaceBetween size="xxs">
        <Box variant="h4">{t("Governed metrics")}</Box>
        {metrics.error ? (
          <SectionError error={failed(metrics.error, metrics.errorCode)} />
        ) : breaking.length === 0 && !metrics.hidden ? (
          <StatusLine type="success">{t("No metric would break.")}</StatusLine>
        ) : breaking.length === 0 ? (
          <StatusLine type="error">{hiddenMetricsText(t)}</StatusLine>
        ) : (
          // One line, as for a caller who may not see them: the counts of
          // the tab then read the same to everyone.
          <StatusLine type="error">
            {t("These governed metrics would break: {metrics}", {
              metrics: joinList(
                breaking.map((m) =>
                  t("{metric} (needs {class})", {
                    metric: m.name || m.metricId,
                    class: iriTail(m.missingClassIri),
                  }),
                ),
                t,
              ),
            })}
          </StatusLine>
        )}
      </SpaceBetween>
    </SpaceBetween>
  );
}

const NO_RULES: StudioRuleGroup = { count: 0, rules: [] };

/** One kind of rule the draft no longer matches: its sentence, then its first rules with what each names. */
function RuleFinding({
  text,
  group,
  detail,
}: {
  text: string;
  group: StudioRuleGroup;
  detail: (rule: StudioRuleFinding) => string;
}) {
  const { t } = useAppI18n();
  const shown = group.rules.slice(0, SHOWN_TERMS);
  return (
    <SpaceBetween size="xxs">
      <StatusLine type="warning">{text}</StatusLine>
      <SpaceBetween direction="horizontal" size="xs">
        {shown.map((rule) => (
          <Box key={rule.ruleId} variant="small">
            {t("{label} ({name})", { label: rule.name, name: detail(rule) })}
          </Box>
        ))}
        {group.count > shown.length && (
          <Box variant="small" color="text-body-secondary">
            {t("and {count} more", { count: group.count - shown.length })}
          </Box>
        )}
      </SpaceBetween>
    </SpaceBetween>
  );
}

/** The Active rules of Governance > Rules that the draft no longer matches. */
function RulesSection({ rules }: { rules: StudioRulesCheck }) {
  const { t } = useAppI18n();
  if (rules.error)
    return (
      <SectionError
        error={studioMessageText(
          t,
          errorSentence(rules.errorCode),
          rules.error,
        )}
      />
    );
  const removed = rules.removed ?? NO_RULES;
  const renamed = rules.renamed ?? NO_RULES;
  const datatypes = rules.datatypes ?? NO_RULES;
  if (!rules.active)
    return (
      <Box color="text-body-secondary">
        {t("No rule is Active in this namespace.")}
      </Box>
    );
  if (removed.count + renamed.count + datatypes.count === 0)
    return (
      <StatusLine type="success">
        {t(
          "The Active rules name only terms this draft keeps, with their datatypes.",
        )}
      </StatusLine>
    );
  return (
    <SpaceBetween size="s">
      {removed.count > 0 && (
        <RuleFinding
          text={t(
            removed.count === 1
              ? "{count} rule names terms this draft removed"
              : "{count} rules name terms this draft removed",
            { count: removed.count },
          )}
          group={removed}
          detail={(rule) =>
            joinList(
              (rule.terms ?? []).map((term) => term.label || iriTail(term.iri)),
              t,
            )
          }
        />
      )}
      {renamed.count > 0 && (
        <RuleFinding
          text={t(
            renamed.count === 1
              ? "{count} rule names terms this draft renamed or merged"
              : "{count} rules name terms this draft renamed or merged",
            { count: renamed.count },
          )}
          group={renamed}
          detail={(rule) =>
            joinList(
              (rule.terms ?? []).map((term) =>
                t("{old} is now {new}", {
                  old: iriTail(term.iri),
                  new: iriTail(term.newIri ?? ""),
                }),
              ),
              t,
            )
          }
        />
      )}
      {datatypes.count > 0 && (
        <RuleFinding
          text={t(
            datatypes.count === 1
              ? "{count} rule checks a datatype other than its attribute's range"
              : "{count} rules check a datatype other than their attribute's range",
            { count: datatypes.count },
          )}
          group={datatypes}
          detail={(rule) =>
            joinList(
              (rule.attributes ?? []).map((attribute) =>
                t("{attribute} is {range}, the rule checks {datatype}", {
                  attribute: attribute.label || iriTail(attribute.iri),
                  range: iriTail(attribute.range),
                  datatype: iriTail(attribute.datatype),
                }),
              ),
              t,
            )
          }
        />
      )}
    </SpaceBetween>
  );
}

function FullValidation({
  apiClient,
  namespace,
  proposalId,
  revision,
  closedReason,
  deniedReason,
}: Pick<
  ChecksPanelProps,
  | "apiClient"
  | "namespace"
  | "proposalId"
  | "revision"
  | "closedReason"
  | "deniedReason"
>) {
  const { t } = useAppI18n();
  const [job, setJob] = useState<ProposalValidationJob | null>(null);
  // The revision on screen when the job started, the one it validates: the
  // draft moves on under an open Checks tab (Undo, an edit from the graph).
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [failedPolls, setFailedPolls] = useState(0);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const running = job?.status === "pending" || job?.status === "running";
  // A failed read keeps the last answer, so it bounds how long a running job
  // drives the poll.
  const polling = running && failedPolls < MAX_FAILED_POLLS;
  const jobId = job?.job_id;
  useEffect(() => {
    if (!polling || !jobId) return;
    const handle = window.setTimeout(() => {
      void (async () => {
        try {
          const next = await getProposalValidationJob(
            apiClient,
            namespace,
            proposalId,
            jobId,
          );
          if (!mounted.current) return;
          setJob(next);
          setError(null);
          setFailedPolls(0);
        } catch (e) {
          if (!mounted.current) return;
          setError(errorMessage(e, t));
          // The new count runs this effect again, which reads again.
          setFailedPolls((n) => n + 1);
        }
      })();
    }, VALIDATION_POLL_MS);
    return () => window.clearTimeout(handle);
  }, [apiClient, namespace, proposalId, jobId, polling, job, failedPolls, t]);

  async function start() {
    setStarting(true);
    setError(null);
    setBusy(null);
    // The new run replaces the last one: a job given up on is not read again.
    setJob(null);
    setFailedPolls(0);
    try {
      const started = await validateProposal(apiClient, namespace, proposalId);
      if (mounted.current) {
        setJob(started);
        setStartedAt(revision);
      }
    } catch (e) {
      if (mounted.current) {
        // A start the service refused (429) is "try again", not a failure.
        const failure = validationStartFailure(e, false, t);
        if (failure.busy !== null) setBusy(failure.busy);
        else setError(errorMessage(e, t));
      }
    } finally {
      if (mounted.current) setStarting(false);
    }
  }

  const findings = job?.report?.findings ?? [];
  const outdated = job !== null && !running && startedAt !== revision;
  // Closed applies to everyone, so it is said before the role.
  const disabledReason = closedReason ?? deniedReason;
  return (
    <SpaceBetween size="xs">
      <SpaceBetween direction="horizontal" size="xs" alignItems="center">
        <Button
          loading={starting || polling}
          disabled={starting || polling || disabledReason !== undefined}
          disabledReason={disabledReason}
          onClick={() => void start()}
        >
          {t("Run full validation")}
        </Button>
        <Popover
          triggerType="custom"
          size="large"
          dismissButton={false}
          content={
            <Box variant="p">
              {t(
                "Checks logical consistency (HermiT), subclass cycles, disconnected classes and missing labels, among other things. It reports problems but doesn't block Accept. Takes a few seconds. The OoPS! scan runs only when an endpoint is configured, and then sends the draft to that service.",
              )}
            </Box>
          }
        >
          <Button
            variant="inline-icon"
            iconName="status-info"
            ariaLabel={t("About full validation")}
          />
        </Popover>
      </SpaceBetween>
      {busy && (
        <Alert
          type="warning"
          header={t("Validation not started")}
          dismissible
          onDismiss={() => setBusy(null)}
        >
          {busy}
        </Alert>
      )}
      {error && (
        <Alert
          type="error"
          header={
            running && !polling
              ? t("The validation's status could not be read")
              : undefined
          }
        >
          {error}
        </Alert>
      )}
      {outdated && (
        <StatusLine type="warning">
          {t("Validation of revision {revision}, out of date: run it again.", {
            revision: startedAt ?? 0,
          })}
        </StatusLine>
      )}
      {job?.status === "failed" && (
        <Alert type="error">{job.error ?? t("The validation failed.")}</Alert>
      )}
      {job?.status === "completed" && job.report && (
        <SpaceBetween size="xxs">
          <StatusLine type={job.report.passed ? "success" : "error"}>
            {job.report.passed
              ? t("The validation passed.")
              : t("The validation found problems.")}
          </StatusLine>
          {findings.map((f, n) => (
            <StatusLine key={n} type={f.severity}>
              <code>{f.code}</code> {f.message}
            </StatusLine>
          ))}
          {/* The designer sends no shapes, and without shapes the engine runs
              no SHACL check at all; given some, it checks the draft. */}
          {!findings.some((f) => f.validator === "shacl") && (
            <StatusLine type="info">
              {t("SHACL rules: not checked (no rules were given to this run)")}
            </StatusLine>
          )}
        </SpaceBetween>
      )}
    </SpaceBetween>
  );
}

/** A message asking the assistant to fix the worst findings. */
export function askAboutFindings(
  findings: StudioFinding[],
  t: AppTranslate,
): string {
  const listed = findings
    .slice(0, ASKED_FINDINGS)
    .map((f) => `- ${studioMessageText(t, findingMessage(f), f.message)}`)
    .join("\n");
  return `${t("The checks found these problems in the draft. Explain them and propose fixes:")}\n${listed}`;
}

export function ChecksPanel({
  apiClient,
  namespace,
  proposalId,
  revision,
  editable,
  readOnly = false,
  closedReason,
  deniedReason,
  onOpenTerm,
  onAsk,
}: ChecksPanelProps) {
  const { t } = useAppI18n();
  const [checks, setChecks] = useState<StudioChecks | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const request = useRef(0);

  const load = useCallback(async () => {
    const mine = ++request.current;
    setLoading(true);
    try {
      const result = await getStudioChecks(apiClient, namespace, proposalId);
      if (mine === request.current) {
        setChecks(result);
        setError(null);
      }
    } catch (e) {
      if (mine === request.current) setError(errorMessage(e, t));
    } finally {
      if (mine === request.current) setLoading(false);
    }
  }, [apiClient, namespace, proposalId, t]);

  useEffect(() => {
    void load();
    // A new revision is checked again.
  }, [load, revision]);

  // Unmounted (another tab): an answer still on its way is dropped.
  useEffect(
    () => () => {
      request.current++;
    },
    [],
  );

  const findings = checks?.instant.findings ?? [];
  return (
    <SpaceBetween size="m">
      <Box color="text-body-secondary">
        {/* A read-only draft does not change. */}
        {readOnly
          ? t(
              "Problems in the draft, what structured queries can't answer, and how the draft differs from the data.",
            )
          : t(
              "Problems in the draft, what structured queries can't answer, and how the draft differs from the data. Updated after every change.",
            )}
      </Box>
      <SpaceBetween direction="horizontal" size="xs" alignItems="center">
        <Box variant="h3">
          {checks
            ? t("Checks of revision {revision}", { revision: checks.revision })
            : t("Checks")}
        </Box>
        <Button
          iconName="refresh"
          variant="icon"
          ariaLabel={t("Check again")}
          loading={loading}
          onClick={() => void load()}
        />
      </SpaceBetween>
      {error && <Alert type="error">{error}</Alert>}
      {!checks && loading && <Spinner />}
      {checks && (
        <SpaceBetween size="m">
          <Box>{countsText(checkCounts(checks), t)}</Box>
          {findings.length === 0 ? (
            <StatusLine type="success">
              {t("No structural problem found.")}
            </StatusLine>
          ) : (
            <SpaceBetween size="s">
              {/* A kind with an error opens at first, as the sections
                  below do; the other kinds say only how many they hold. */}
              {groupFindings(findings).map((group) => (
                <ExpandableSection
                  key={group.code}
                  headerText={groupTitle(group, t)}
                  defaultExpanded={group.hasError}
                >
                  <SpaceBetween size="s">
                    {group.findings.map((f) => (
                      <Finding
                        key={`${f.code} ${f.iris.join(" ")}`}
                        finding={f}
                        onOpenTerm={onOpenTerm}
                      />
                    ))}
                  </SpaceBetween>
                </ExpandableSection>
              ))}
              {checks.instant.truncated && (
                <Box variant="small" color="text-body-secondary">
                  {t("Only the worst {count} findings are listed.", {
                    count: findings.length,
                  })}
                </Box>
              )}
              {!readOnly && (
                <Button
                  iconName="contact"
                  onClick={() =>
                    onAsk(
                      askAboutFindings(
                        findings.filter((f) => f.severity !== "info"),
                        t,
                      ),
                    )
                  }
                  disabled={
                    !editable || findings.every((f) => f.severity === "info")
                  }
                  disabledReason={deniedReason}
                >
                  {t("Ask the assistant")}
                </Button>
              )}
            </SpaceBetween>
          )}
          {checks.structured && (
            <ExpandableSection
              headerText={sectionTitle(
                "Structured queries",
                "Structured queries ({findings})",
                structuredCounts(checks.structured),
                t,
              )}
              headerActions={<StructuredQueriesInfo />}
              defaultExpanded
            >
              <StructuredSection
                structured={checks.structured}
                onOpenTerm={onOpenTerm}
              />
            </ExpandableSection>
          )}
          <ExpandableSection
            headerText={sectionTitle(
              "Compared with the data",
              "Compared with the data ({findings})",
              dataCounts(checks.data),
              t,
            )}
            defaultExpanded
          >
            <DataSections data={checks.data} />
          </ExpandableSection>
          {checks.rules && (
            <ExpandableSection
              headerText={sectionTitle(
                "Rules",
                "Rules ({findings})",
                rulesCounts(checks.rules),
                t,
              )}
              defaultExpanded
            >
              <RulesSection rules={checks.rules} />
            </ExpandableSection>
          )}
        </SpaceBetween>
      )}
      <ExpandableSection headerText={t("Full validation")}>
        <FullValidation
          apiClient={apiClient}
          namespace={namespace}
          proposalId={proposalId}
          revision={revision}
          closedReason={closedReason}
          deniedReason={deniedReason}
        />
      </ExpandableSection>
    </SpaceBetween>
  );
}
