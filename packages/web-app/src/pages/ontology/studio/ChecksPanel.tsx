// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The Checks tab of the Ontology designer: the structural findings of
 * the revision on screen, grouped by kind with the errors first, what
 * structured queries cannot answer in it, and its comparison with the data
 * outside the draft, fetched again for every revision. Each is a section that
 * says how many findings it holds. **Run full validation** starts the
 * proposal's validate job, which reads the draft too, and polls it.
 */
import React, { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator, {
  type StatusIndicatorProps,
} from "@cloudscape-design/components/status-indicator";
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
  type StudioStructuredCheck,
  type StudioStructuredGroup,
  type StudioStructuredTerm,
} from "../../../services/studio";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import { hiddenMetricsText } from "../versions/versions-helpers";
import { errorMessage, iriTail } from "./studio-helpers";
import {
  errorSentence,
  findingMessage,
  studioMessageText,
} from "./studio-messages";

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

const STATUS: Record<StudioFindingSeverity, StatusIndicatorProps.Type> = {
  error: "error",
  warning: "warning",
  info: "info",
};

/** The section of each kind of finding (the engine's `code`), with its count. */
const GROUP_TITLES: Readonly<Record<string, AppMessage>> = {
  DANGLING_DOMAIN: "Unknown domains ({count})",
  DANGLING_RANGE: "Unknown ranges ({count})",
  DATATYPE_RANGE_NOT_DATATYPE: "Classes used as datatypes ({count})",
  SUBCLASS_CYCLE: "Subclass cycles ({count})",
  MISSING_LABEL: "Missing labels ({count})",
  DUPLICATE_LABEL: "Shared labels ({count})",
  ISOLATED_CLASS: "Unconnected classes ({count})",
};
/** A kind of finding this panel does not know. */
const OTHER_FINDINGS: AppMessage = "Other findings ({count})";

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

/** A group's section title, with its count. */
function groupTitle(group: FindingGroup, t: AppTranslate): string {
  return t(GROUP_TITLES[group.code] ?? OTHER_FINDINGS, {
    count: group.findings.length,
  });
}

/**
 * A line of the panel, after its status icon. StatusIndicator lets its text
 * break between any two letters (`word-break: break-all`), so a sentence
 * wrapped inside its words; this text wraps between words, and breaks a word
 * only when it is longer than the line (a long IRI).
 */
function StatusLine({
  type,
  children,
}: {
  type: StatusIndicatorProps.Type;
  children: React.ReactNode;
}) {
  return (
    <StatusIndicator type={type}>
      <span style={{ wordBreak: "normal", overflowWrap: "anywhere" }}>
        {children}
      </span>
    </StatusIndicator>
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
      <StatusLine type={STATUS[finding.severity]}>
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
  type: StatusIndicatorProps.Type;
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

/** How many findings the structured-query section lists, as its title counts them. */
export function structuredFindingCount(
  structured: StudioStructuredCheck,
): number {
  const groups = [
    structured.removedMappedClasses ?? NO_TERMS,
    structured.removedMappedProperties ?? NO_TERMS,
    structured.unmappedProperties,
    structured.multiTableClasses,
    structured.unmappedClasses,
    structured.labelDiffers,
  ];
  return (
    (structured.mapsNoTable ? 1 : 0) + groups.filter((g) => g.count > 0).length
  );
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
          breaking.map((m) => (
            <StatusLine key={m.metricId} type="error">
              {t("{metric} needs {class}", {
                metric: m.name || m.metricId,
                class: iriTail(m.missingClassIri),
              })}
            </StatusLine>
          ))
        )}
      </SpaceBetween>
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
      if (mounted.current) setError(errorMessage(e, t));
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
      <Button
        loading={starting || polling}
        disabled={starting || polling || disabledReason !== undefined}
        disabledReason={disabledReason}
        onClick={() => void start()}
      >
        {t("Run full validation")}
      </Button>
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
            <StatusLine key={n} type={STATUS[f.severity]}>
              <code>{f.code}</code> {f.message}
            </StatusLine>
          ))}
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
  const counts = checks?.instant.counts;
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
      {checks && counts && (
        <SpaceBetween size="m">
          <SpaceBetween direction="horizontal" size="xs">
            <Badge color={counts.error ? "red" : "grey"}>
              {t(counts.error === 1 ? "{count} error" : "{count} errors", {
                count: counts.error,
              })}
            </Badge>
            <Badge color={counts.warning ? "blue" : "grey"}>
              {t(
                counts.warning === 1 ? "{count} warning" : "{count} warnings",
                { count: counts.warning },
              )}
            </Badge>
            <Badge color="grey">
              {t("{count} info", { count: counts.info })}
            </Badge>
          </SpaceBetween>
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
              headerText={t("Structured queries ({count})", {
                count: structuredFindingCount(checks.structured),
              })}
              defaultExpanded
            >
              <StructuredSection
                structured={checks.structured}
                onOpenTerm={onOpenTerm}
              />
            </ExpandableSection>
          )}
          <ExpandableSection
            headerText={t("Compared with the data")}
            defaultExpanded
          >
            <DataSections data={checks.data} />
          </ExpandableSection>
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
