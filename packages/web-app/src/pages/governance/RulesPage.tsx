// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Governance > Rules
 *
 * Central home for a namespace's SHACL **constraints** and
 * eligibility **rules**, relocated out of the proposal/induction flow so
 * governance artifacts are authored and reviewed independently of induction.
 *
 * Capabilities:
 *   1. Manual authoring — create/edit Rules like the Metric flow (RulesForm).
 *   2. Keep auto-inferred constraints — inferred Rules land PENDING_REVIEW and
 *      are approved/rejected here, not on the proposal page.
 *   3. Import a file → auto-generate rules for human review (import modal).
 *
 * UX conventions (match the Metric/Proposal pages):
 *   - Each kind is a full (non-embedded) Cloudscape Table inside standard
 *     container padding — NOT disableContentPaddings (that was the "messed up
 *     spacing").
 *   - Row actions use the shared ButtonWithHint so Approve/Reject/Edit/Disable/
 *     Delete render on one line with a tooltip, consistent with the proposal page.
 *   - Publish applies the Active rules. With none Active it asks to confirm,
 *     then removes every applied rule; rules it could not apply are listed.
 *   - Inline help explains what a constraint vs a rule is and when to use each.
 */

import React from "react";
import { useNavigate, useParams } from "react-router-dom";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import type { ButtonProps } from "@cloudscape-design/components/button";
import Table from "@cloudscape-design/components/table";
import Badge from "@cloudscape-design/components/badge";
import Alert from "@cloudscape-design/components/alert";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Modal from "@cloudscape-design/components/modal";
import FileUpload from "@cloudscape-design/components/file-upload";
import FileDropzone from "@cloudscape-design/components/file-dropzone";
import { useQueryClient } from "@tanstack/react-query";
import FormField from "@cloudscape-design/components/form-field";
import Popover from "@cloudscape-design/components/popover";
import Link from "@cloudscape-design/components/link";
import { ButtonWithHint } from "@components/ButtonWithHint";
import { useToolsPanel } from "@components/ToolsPanelProvider";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useNamespace } from "@api-hooks/use-namespace";
import { useListOntologies } from "@api-hooks/use-list-ontologies";
import { useAppI18n } from "../../i18n/LocaleProvider";
import { RulesHelpPanel } from "./RulesHelpPanel";
import {
  useListRules,
  useDeleteRule,
  useUpdateRule,
  usePublishRules,
  useInferRules,
  useInferRulesJob,
  useImportRulesFile,
  useImportRulesJob,
  useDryRunRules,
  useDryRunRulesJob,
  usePersistentJobId,
  isJobInProgress,
  RuleSource,
  RuleStatus,
  type Rule,
} from "@api-hooks/use-rules";
import { ApiError } from "@components/ApiClientProvider";
import { isConfirmEmptyError, isStaleRuleError } from "@api-hooks/rule-errors";
import { errorText } from "./errorText";
import { localizeJobWarning } from "./jobWarnings";
import "../pages.css";

/** True when a request failed because the rule or namespace is gone (HTTP 404). */
function isNotFound(error: Error | null | undefined): boolean {
  return error instanceof ApiError && error.status === 404;
}

/** True when a request failed because the caller isn't allowed (HTTP 403). */
function isForbidden(error: Error | null | undefined): boolean {
  return error instanceof ApiError && error.status === 403;
}

function StatusBadge({ status }: { status: Rule["status"] }) {
  const { t } = useAppI18n();
  if (status === RuleStatus.ACTIVE)
    return <Badge color="green">{t("Active")}</Badge>;
  if (status === RuleStatus.PENDING_REVIEW)
    return <Badge color="blue">{t("Pending review")}</Badge>;
  return <Badge color="grey">{t("Disabled")}</Badge>;
}

function SourceBadge({ source }: { source: Rule["source"] }) {
  const { t } = useAppI18n();
  const label =
    source === RuleSource.LLM_INFERRED
      ? t("Inferred")
      : source === RuleSource.IMPORTED
        ? t("Imported")
        : source === RuleSource.DB_CONSTRAINT
          ? t("Database")
          : t("Manual");
  return <Badge>{label}</Badge>;
}

/** User-facing explanation of what a rule is. */
function RulesHelp() {
  const { t } = useAppI18n();
  return (
    <Popover
      header={t("Rules")}
      content={
        <Box variant="p">
          {t(
            "A rule is something your data must follow. Value rules look at a single field on its own — e.g. an amount must be 0 or more. Cross-field rules compare fields or records — e.g. a resolved date must fall on or after the filed date. Describe a rule in plain language and we'll turn it into something the system can run against your data.",
          )}
        </Box>
      }
      triggerType="custom"
      dismissButton={false}
    >
      <Link variant="info">{t("Info")}</Link>
    </Popover>
  );
}

/**
 * Clamp a long free-text cell to two lines so every row stays the same height —
 * this keeps the Approve/Reject actions on-screen without scrolling (rule
 * descriptions are longer free-text than constraints). The full text is one
 * click away in a popover.
 */
function ClampedText({ text }: { text: string }) {
  const { t } = useAppI18n();
  const clamp: React.CSSProperties = {
    display: "-webkit-box",
    WebkitLineClamp: 2,
    WebkitBoxOrient: "vertical",
    overflow: "hidden",
    maxWidth: 320,
  };
  const isLong = text.length > 140 || text.includes("\n");
  if (!isLong) return <>{text}</>;
  return (
    <Popover
      header={t("Description")}
      size="large"
      content={<Box variant="p">{text}</Box>}
      dismissButton={false}
    >
      <span style={clamp}>{text}</span>
    </Popover>
  );
}

/** The "still working" notice shown once polling gives up on a job that has not finished. */
function JobStalledAlert({
  testId,
  job,
  message,
}: {
  testId: string;
  job: { isFetching: boolean; refetch: () => unknown };
  message: string;
}) {
  const { t } = useAppI18n();
  return (
    <Alert
      type="info"
      header={t("Still working")}
      data-testid={testId}
      action={
        <Button loading={job.isFetching} onClick={() => job.refetch()}>
          {t("Check again")}
        </Button>
      }
    >
      {message}
    </Alert>
  );
}

/** A failed job's reasons, each once: its errors, or its error when it lists none. */
function jobReasons(
  job: { error?: string | null; errors?: string[] } | undefined,
): string[] {
  const reasons = job?.errors?.length
    ? job.errors
    : job?.error
      ? [job.error]
      : [];
  return [...new Set(reasons)];
}

/** The first few errors of a failed job, as a list; nothing when there are none. */
function JobErrorList({ errors }: { errors?: string[] }) {
  if (!errors?.length) return null;
  return (
    <ul className="coa-compact-list">
      {errors.slice(0, 5).map((e, i) => (
        <li key={i}>{e}</li>
      ))}
    </ul>
  );
}

/** Single unified rules table with review + edit/delete actions. */
function RulesTable({
  namespaceId,
  readOnly,
  onImport,
}: {
  namespaceId: string;
  readOnly: boolean;
  onImport: () => void;
}) {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useListRules(namespaceId, {});
  const del = useDeleteRule(namespaceId);
  const rows = data?.rules ?? [];
  const denied = isForbidden(error);
  // Another steward deleted a rule this page still listed: say so in full and
  // reload the list, so the row goes away instead of failing again.
  const [goneRule, setGoneRule] = React.useState<string | null>(null);
  const onGone = (name: string) => {
    setGoneRule(name);
    void queryClient.invalidateQueries({ queryKey: ["rules", namespaceId] });
  };
  const addRule = () =>
    navigate(`/namespaces/${namespaceId}/governance/rules/new`);
  const deletingName = React.useRef("");
  const deleteGone = isNotFound(del.error);
  React.useEffect(() => {
    if (deleteGone) onGone(deletingName.current);
    // onGone is stable in effect: it only sets state and invalidates the list.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [deleteGone]);

  return (
    <SpaceBetween size="xs">
      {goneRule !== null && (
        <Alert
          type="warning"
          dismissible
          dismissAriaLabel={t("Dismiss")}
          onDismiss={() => setGoneRule(null)}
          data-testid="rules-gone"
        >
          {t(
            "The rule \u201c{name}\u201d was deleted by someone else, so it couldn't be changed. The list has been refreshed.",
            { name: goneRule },
          )}
        </Alert>
      )}
      {del.isError && !deleteGone && (
        <Alert type="error" data-testid="rules-delete-error">
          {errorText(
            del.error,
            t("Couldn't delete this rule. Please try again."),
          )}
        </Alert>
      )}
      <Table<Rule>
        loading={isLoading}
        items={rows}
        trackBy="ruleId"
        data-testid="rules-table"
        resizableColumns
        wrapLines={false}
        columnDefinitions={[
          {
            id: "name",
            header: t("Name"),
            cell: (c) => c.name,
            isRowHeader: true,
            minWidth: 180,
            width: 240,
          },
          {
            id: "status",
            header: t("Status"),
            cell: (c) => <StatusBadge status={c.status} />,
            minWidth: 120,
            width: 130,
          },
          {
            id: "source",
            header: t("Added by"),
            cell: (c) => <SourceBadge source={c.source} />,
            minWidth: 120,
            width: 130,
          },
          {
            id: "description",
            header: t("Description"),
            minWidth: 220,
            cell: (c) =>
              c.description ? <ClampedText text={c.description} /> : "—",
          },
          {
            id: "actions",
            header: t("Actions"),
            minWidth: 180,
            width: 190,
            cell: (c) => (
              <ReviewActions
                namespaceId={namespaceId}
                rule={c}
                readOnly={readOnly}
                onGone={() => onGone(c.name)}
                onDelete={() => {
                  deletingName.current = c.name;
                  del.mutate(c.ruleId);
                }}
              />
            ),
          },
        ]}
        empty={
          denied ? (
            <Box textAlign="center" color="text-status-inactive" padding="m">
              {t("The rules can't be shown because you don't have access.")}
            </Box>
          ) : error ? (
            <Alert type="error">
              {errorText(
                error,
                t("Couldn't load the rules. Please try again."),
              )}
            </Alert>
          ) : (
            <Box textAlign="center" padding="m" data-testid="rules-empty">
              <SpaceBetween size="s">
                <Box variant="strong">{t("No rules yet")}</Box>
                <Box variant="p" color="text-body-secondary">
                  {t(
                    "A rule is something your data must follow, such as an amount that must be 0 or more. Rules are checked against query answers once you approve and publish them.",
                  )}
                </Box>
                {!readOnly && (
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button onClick={addRule} data-testid="rules-empty-add">
                      {t("Add rule")}
                    </Button>
                    <Button onClick={onImport} data-testid="rules-empty-import">
                      {t("Import rules")}
                    </Button>
                  </SpaceBetween>
                )}
              </SpaceBetween>
            </Box>
          )
        }
        header={
          <Header
            counter={error ? undefined : `(${rows.length})`}
            info={<RulesHelp />}
            description={t(
              "Rules your data must follow, checked automatically against query results.",
            )}
            actions={
              <ButtonWithHint
                iconName="add-plus"
                hint={
                  readOnly
                    ? t(
                        "This namespace is archived, so its rules can't be changed.",
                      )
                    : t(
                        "Add a rule: describe it in plain language, or write its definition yourself.",
                      )
                }
                disabled={denied || readOnly}
                onClick={addRule}
              >
                {t("Add rule")}
              </ButtonWithHint>
            }
          >
            {t("Rules")}
          </Header>
        }
      />
    </SpaceBetween>
  );
}

/**
 * Approve/reject for pending Rules; edit/delete otherwise. Uses ButtonWithHint
 * (same primitive as the proposal page) so actions render on one line with a
 * tooltip, instead of inline-link buttons that wrapped inconsistently.
 */
function ReviewActions({
  namespaceId,
  rule,
  readOnly,
  onDelete,
  onGone,
}: {
  namespaceId: string;
  rule: Rule;
  readOnly: boolean;
  onDelete: () => void;
  onGone: () => void;
}) {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  const update = useUpdateRule(namespaceId, rule.ruleId);
  const names = { name: rule.name };
  // A 404 means another steward deleted the rule: the table refreshes and says so.
  const gone = isNotFound(update.error);
  React.useEffect(() => {
    if (gone) onGone();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gone]);
  // A 409 means someone else changed the rule after this row was drawn: the
  // hook refetches the list, and the row says why nothing changed.
  const stale = isStaleRuleError(update.error);
  const updateFailed = update.isError && !gone && !stale;
  // Send the updatedAt this row shows, so a change made since is not overwritten.
  const setStatus = (status: RuleStatus) =>
    update.mutate({ status, expectedUpdatedAt: rule.updatedAt });
  const failure = stale ? (
    <StatusIndicator type="warning" data-testid="rules-row-stale">
      {t(
        "This rule was changed by someone else since you opened it. The list has been refreshed; review it and try again.",
      )}
    </StatusIndicator>
  ) : updateFailed ? (
    <StatusIndicator type="error">
      {t("Couldn't update this rule. Please try again.")}
    </StatusIndicator>
  ) : null;
  if (readOnly) {
    return (
      <Box color="text-status-inactive" data-testid="rules-row-read-only">
        {t("Read-only")}
      </Box>
    );
  }

  if (rule.status === RuleStatus.PENDING_REVIEW) {
    return (
      <SpaceBetween direction="horizontal" size="xs">
        <ButtonWithHint
          variant="inline-link"
          hint={t(
            "Review or correct this suggested rule before deciding — opens the editor. Your edits are saved while it stays Pending review.",
          )}
          ariaLabel={t("Edit {name}", names)}
          onClick={() =>
            navigate(
              `/namespaces/${namespaceId}/governance/rules/${rule.ruleId}/edit`,
            )
          }
        >
          {t("Edit")}
        </ButtonWithHint>
        <ButtonWithHint
          variant="inline-link"
          hint={t(
            "Approve this rule — it becomes Active and is included the next time you Publish.",
          )}
          ariaLabel={t("Approve {name}", names)}
          disabled={update.isPending}
          onClick={() => setStatus(RuleStatus.ACTIVE)}
        >
          {t("Approve")}
        </ButtonWithHint>
        <ButtonWithHint
          variant="inline-link"
          hint={t("Reject this rule — it is Disabled and never published.")}
          ariaLabel={t("Reject {name}", names)}
          disabled={update.isPending}
          onClick={() => setStatus(RuleStatus.DISABLED)}
        >
          {t("Reject")}
        </ButtonWithHint>
        {failure}
      </SpaceBetween>
    );
  }
  return (
    <SpaceBetween direction="horizontal" size="xs">
      <ButtonWithHint
        variant="inline-link"
        hint={t("Edit this rule's definition.")}
        ariaLabel={t("Edit {name}", names)}
        onClick={() =>
          navigate(
            `/namespaces/${namespaceId}/governance/rules/${rule.ruleId}/edit`,
          )
        }
      >
        {t("Edit")}
      </ButtonWithHint>
      {rule.status === RuleStatus.ACTIVE && (
        <ButtonWithHint
          variant="inline-link"
          hint={t(
            "Disable this rule — it stops being applied the next time you Publish. The rule is kept, so you can approve it again later.",
          )}
          ariaLabel={t("Disable {name}", names)}
          disabled={update.isPending}
          onClick={() => setStatus(RuleStatus.DISABLED)}
          data-testid="rules-disable-btn"
        >
          {t("Disable")}
        </ButtonWithHint>
      )}
      {rule.status === RuleStatus.DISABLED && (
        <ButtonWithHint
          variant="inline-link"
          hint={t(
            "Approve this rule again — it becomes Active and is included the next time you Publish.",
          )}
          ariaLabel={t("Approve {name}", names)}
          disabled={update.isPending}
          onClick={() => setStatus(RuleStatus.ACTIVE)}
          data-testid="rules-reapprove-btn"
        >
          {t("Approve")}
        </ButtonWithHint>
      )}
      <ButtonWithHint
        variant="inline-link"
        hint={t("Delete this rule permanently.")}
        ariaLabel={t("Delete {name}", names)}
        onClick={onDelete}
      >
        {t("Delete")}
      </ButtonWithHint>
      {failure}
    </SpaceBetween>
  );
}

/** The file types Import reads (the server refuses any other). */
const IMPORT_EXTENSIONS = [
  ".ttl",
  ".turtle",
  ".pdf",
  ".md",
  ".markdown",
  ".txt",
  ".csv",
];

function ImportRulesModal({
  namespaceId,
  visible,
  onDismiss,
}: {
  namespaceId: string;
  visible: boolean;
  onDismiss: () => void;
}) {
  const { t } = useAppI18n();
  const [files, setFiles] = React.useState<File[]>([]);
  // Persist across navigation (parity with infer) so a document import left
  // mid-run is resumed, not orphaned.
  const [importJobId, setImportJobId] = usePersistentJobId(
    "import",
    namespaceId,
  );
  const importFile = useImportRulesFile(namespaceId);
  const importJob = useImportRulesJob(namespaceId, importJobId);

  // The import is "working" from the moment we submit until the job reaches a
  // terminal state. For documents the POST resolves at 202 "pending" while the
  // LLM keeps extracting; for CSV/Turtle it resolves already "completed". Either
  // way we drive the UI off the polled job status, not the mutation alone.
  const jobStatus = importJob.data?.status;
  const importDone = jobStatus === "COMPLETED";
  const importFailed = jobStatus === "FAILED";
  // Poll cap reached while the job is still non-terminal: stop spinning and
  // offer a manual re-rule rather than an endless loader. The job may still
  // finish in the background, so this is informational, not an error.
  const importStalled = importJob.pollExhausted && isJobInProgress(jobStatus);
  // "Working" drives the loader and disables Import. Once polling has given up
  // (stalled) we stop showing the loader even though the job is non-terminal —
  // the stalled alert and its "Check again" button take over.
  const importWorking =
    !importStalled && (importFile.isPending || isJobInProgress(jobStatus));

  // Closing keeps the last job (persisted per namespace), so reopening Import,
  // also after the session was lost, shows its result. Choosing a new file
  // starts over.
  const resetAndClose = () => {
    setFiles([]);
    onDismiss();
  };
  const [typeError, setTypeError] = React.useState<string | null>(null);
  const chooseFiles = (value: File[]) => {
    setFiles(value);
    setTypeError(null);
    if (value.length && (importDone || importFailed)) setImportJobId(null);
  };

  // Import disables itself while it runs, which drops keyboard focus out of the
  // dialog. Once the job ends, put focus on Close so a keyboard user can close
  // the dialog (Enter or Escape) without hunting for it.
  const closeRef = React.useRef<ButtonProps.Ref>(null);
  React.useEffect(() => {
    if (visible && (importDone || importFailed)) closeRef.current?.focus();
  }, [visible, importDone, importFailed]);

  const onImport = async () => {
    if (!files[0]) return;
    const ext = files[0].name.toLowerCase().match(/\.[a-z0-9]+$/)?.[0] ?? "";
    if (!IMPORT_EXTENSIONS.includes(ext)) {
      setTypeError(
        t(
          "This file type ({ext}) can't be imported. Use a rules file (.ttl), a spreadsheet (.csv), or a document (.md, .txt or .pdf).",
          { ext: ext || files[0].name },
        ),
      );
      return;
    }
    try {
      const res = await importFile.mutateAsync(files[0]);
      // Keep the modal OPEN and start polling the job to completion so the user
      // sees "working → imported N / failed", instead of the modal vanishing on
      // the 202 with the background job's outcome invisible.
      setImportJobId(res.jobId);
    } catch {
      // Synchronous upload/launch failure surfaces on importFile.error below.
    }
  };

  return (
    <Modal
      visible={visible}
      onDismiss={resetAndClose}
      header={t("Import rules from a file")}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={resetAndClose} ref={closeRef}>
              {importDone || importFailed ? t("Close") : t("Cancel")}
            </Button>
            <Button
              variant="primary"
              loading={importWorking}
              disabled={!files.length || importWorking || importDone}
              onClick={onImport}
            >
              {t("Import")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        <Box variant="p">
          {t(
            "Import existing rules from a file. A single file may contain both value rules and cross-field rules — they are separated automatically and held as Pending review before they take effect.",
          )}
        </Box>
        <Alert type="info" header={t("Supported formats")}>
          <ul className="coa-compact-list">
            <li>
              {t(
                "A rules file — value rules and cross-field rules in the same file are detected and split automatically.",
              )}
            </li>
            <li>
              {t(
                "A document — rules written in plain language are extracted into draft rules for review.",
              )}
            </li>
            <li>
              {t(
                "A spreadsheet — one rule per row, with a column for the name, the data it applies to, and a description.",
              )}
            </li>
          </ul>
        </Alert>
        {typeError && (
          <Alert type="error" data-testid="rules-import-type-error">
            {typeError}
          </Alert>
        )}
        {importFile.error && (
          <Alert type="error">
            {errorText(importFile.error, t("Import failed. Please try again."))}
          </Alert>
        )}
        {importWorking && (
          <Alert
            type="info"
            header={t("Import in progress")}
            data-testid="rules-import-progress"
          >
            <span aria-live="polite">
              {importJob.data?.total
                ? t(
                    "Extracting rules from the file: {processed}/{total}. This panel will update automatically.",
                    {
                      processed: importJob.data?.processed ?? 0,
                      total: importJob.data?.total ?? 0,
                    },
                  )
                : t("Extracting rules from the file — this can take a moment…")}
            </span>
          </Alert>
        )}
        {importStalled && (
          <JobStalledAlert
            testId="rules-import-stalled"
            job={importJob}
            message={t(
              "This import is taking longer than expected. It may still be running in the background — check again in a moment, or close this and reopen Import later to see the result.",
            )}
          />
        )}
        {importDone && (
          <Alert
            type={
              (importJob.data?.importedCount ?? 0) === 0 &&
              (importJob.data?.warnings?.length ?? 0) > 0
                ? "warning"
                : "success"
            }
            data-testid="rules-import-success"
          >
            <SpaceBetween size="xs">
              <Box>
                {t(
                  "Imported {n} rule(s) — review them below before publishing.",
                  {
                    n: importJob.data?.importedCount ?? 0,
                  },
                )}
              </Box>
              {(importJob.data?.warnings?.length ?? 0) > 0 && (
                <ul className="coa-compact-list">
                  {importJob.data?.warnings?.map((w: string, i: number) => (
                    <li key={i}>{localizeJobWarning(w, t)}</li>
                  ))}
                </ul>
              )}
            </SpaceBetween>
          </Alert>
        )}
        {importFailed && (
          <Alert type="error" data-testid="rules-import-failed">
            <SpaceBetween size="xs">
              <Box>
                {importJob.data?.total
                  ? t(
                      "Import failed after processing {processed}/{total} rule(s).",
                      {
                        processed: importJob.data?.processed ?? 0,
                        total: importJob.data?.total ?? 0,
                      },
                    )
                  : t("Import failed.")}
              </Box>
              <JobErrorList errors={jobReasons(importJob.data)} />
            </SpaceBetween>
          </Alert>
        )}
        <FileDropzone onChange={({ detail }) => chooseFiles(detail.value)}>
          <Box textAlign="center" data-testid="rules-import-dropzone">
            {t("Drag a file here to upload it, or choose one below.")}
          </Box>
        </FileDropzone>
        <FormField label={t("Source file")}>
          <FileUpload
            value={files}
            onChange={({ detail }) => chooseFiles(detail.value)}
            i18nStrings={{
              uploadButtonText: () => t("Choose file"),
              dropzoneText: () => t("Drop file to upload"),
              removeFileAriaLabel: (i) => `${t("Remove")} ${i + 1}`,
              limitShowFewer: t("Show fewer"),
              limitShowMore: t("Show more"),
              errorIconAriaLabel: t("Error"),
            }}
            accept={IMPORT_EXTENSIONS.join(",")}
            constraintText={t("A rules file, a document, or a spreadsheet.")}
          />
        </FormField>
      </SpaceBetween>
    </Modal>
  );
}

export const RulesPage: React.FC = () => {
  const { t } = useAppI18n();
  const { namespaceId = "" } = useParams();
  const { name: nsName, archived } = useNamespace(namespaceId);
  const { registerDrawer, unregisterDrawer, openDrawer } = useToolsPanel();
  const [importOpen, setImportOpen] = React.useState(false);

  // Register the dedicated Rules help side-panel in the AppLayout tools
  // drawer — same mechanism HomePage (onboarding) and the app shell (help)
  // use. The Header `info` link opens it via openDrawer("rules-help").
  React.useEffect(() => {
    registerDrawer({
      id: "rules-help",
      content: <RulesHelpPanel />,
      trigger: {
        iconSvg: (
          <svg
            viewBox="0 0 16 16"
            xmlns="http://www.w3.org/2000/svg"
            focusable="false"
            aria-hidden="true"
          >
            <circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" />
            <path d="M8 12V7M8 6V4" stroke="currentColor" />
          </svg>
        ),
      },
      ariaLabels: {
        drawerName: t("Rules help"),
        closeButton: t("Close Rules help"),
      },
    });
    return () => unregisterDrawer("rules-help");
  }, [registerDrawer, unregisterDrawer, t]);
  // Persist the active infer jobId across navigation so a job kicked off and
  // left (navigate away → back) is picked back up by the poller instead of
  // orphaned. Superseded only when a NEW infer starts (onInfer resets it).
  const [inferJobId, setInferJobId] = usePersistentJobId("infer", namespaceId);
  // Cloudscape's `dismissible` only renders the X button — the parent must
  // actually hide the Alert in onDismiss. Without this, clicking X does nothing
  // because the alerts are rendered purely off job/publish status. We key the
  // dismissal to the current job id / publish so a NEW inference or publish
  // shows a fresh alert again. Persisted (sessionStorage) so a dismissed
  // terminal alert stays dismissed across navigate-away→back, instead of
  // resurrecting when the persisted jobId rehydrates and the poller re-reads
  // the still-terminal job.
  const [dismissedInferJobId, setDismissedInferJobId] = usePersistentJobId(
    "inferDismissed",
    namespaceId,
  );
  const [publishAlertDismissed, setPublishAlertDismissed] =
    React.useState(false);

  const publish = usePublishRules(namespaceId);
  const infer = useInferRules(namespaceId);
  const inferJob = useInferRulesJob(namespaceId, inferJobId);

  // Dry-run (authoring-time validation against sampled data). Non-destructive:
  // validates pending rules against a bounded data sample without publishing or
  // enabling them, so a reviewer can see what a rule WOULD flag before approving.
  // Persisted + poller-driven exactly like infer/import.
  const [dryRunJobId, setDryRunJobId] = usePersistentJobId(
    "dryRun",
    namespaceId,
  );
  const [dismissedDryRunJobId, setDismissedDryRunJobId] = usePersistentJobId(
    "dryRunDismissed",
    namespaceId,
  );
  const dryRun = useDryRunRules(namespaceId);
  const dryRunJob = useDryRunRulesJob(namespaceId, dryRunJobId);

  // Every rule, all pages; the counts and the Publish gate are derived from it.
  // Publish with no Active rules is allowed: it removes every rule currently
  // applied, so it asks for confirmation first. It also works with no ontology
  // (there is nothing to compile). Until the list has loaded, the page does not
  // know whether any rule is Active, so Publish stays disabled.
  const allRules = useListRules(namespaceId, {});
  const rulesLoaded = allRules.isSuccess;
  // The caller may not manage rules here. Nothing the page offers can work, so
  // say so once and turn the actions off instead of leaving them to fail.
  const accessDenied = isForbidden(allRules.error);
  const rulesList = allRules.data?.rules ?? [];
  const activeCount = rulesList.filter(
    (r) => r.status === RuleStatus.ACTIVE,
  ).length;
  const pendingCount = rulesList.filter(
    (r) => r.status === RuleStatus.PENDING_REVIEW,
  ).length;
  const canPublish =
    !publish.isPending && rulesLoaded && !accessDenied && !archived;
  const publishedOutsideRules = allRules.data?.publishedOutsideRules === true;
  const ontologyRemoved = allRules.data?.ontologyRemoved === true;
  const archivedHint = t(
    "This namespace is archived, so its rules can't be changed.",
  );
  const [confirmClearOpen, setConfirmClearOpen] = React.useState(false);
  // The server asks for the confirmation too: this page's view of the rules was
  // stale, or every Active rule was left out at compile. Ask instead of showing its text.
  const publishNeedsConfirm = isConfirmEmptyError(publish.error);
  React.useEffect(() => {
    if (publishNeedsConfirm) setConfirmClearOpen(true);
  }, [publishNeedsConfirm]);

  // No-ontology handling. The backend gates Publish (422) and Infer (404 /
  // async-fail) on the namespace having a usable registered ontology, and an
  // ontology can be DELETED out from under existing rules at any time — so
  // this is not just an initial empty state. Mirror that gate in the UI:
  //   - disable the actions that genuinely cannot work (Infer always; Publish
  //     also when no ontology), with the reason in the tooltip, and
  //   - show a state-aware banner explaining the consequence.
  // A row in "deleting" status is being torn down and is NOT usable (Publish /
  // Infer will fail against it), so it does not count as a published ontology.
  const ontologies = useListOntologies(namespaceId);
  const ontologiesLoaded = ontologies.isSuccess;
  // A failed ontology lookup (for example, no access) is not "no ontology":
  // the page doesn't know, so it must not claim the namespace has none.
  const ontologiesUnknown = !ontologiesLoaded;
  const hasPublishedOntology = (ontologies.data ?? []).some(
    (o) => o.status !== "deleting",
  );
  // Any rule at all (active / pending / disabled) means the namespace is not a
  // clean slate — if the ontology is also gone, this is the hazardous
  // post-deletion / orphaned state rather than a fresh start.
  const anyRulesExist = rulesList.length > 0;
  // Only act once the ontology list has actually loaded, so we never flash a
  // "no ontology" banner or disable buttons during the initial fetch.
  const noOntology = ontologiesLoaded && !hasPublishedOntology;
  const canPublishNow =
    canPublish && (hasPublishedOntology || activeCount === 0);
  const runPublish = (confirmEmpty = false) => {
    setPublishAlertDismissed(false);
    publish.mutate({ confirmEmpty });
  };
  const publishWarnings = (publish.data?.warnings ?? []).map((w) =>
    localizeJobWarning(w, t),
  );

  useBreadcrumbTrail([
    { text: nsName, href: `/namespaces/${namespaceId}` },
    {
      text: t("Governance"),
      href: `/namespaces/${namespaceId}/governance/rules`,
    },
    { text: t("Rules"), href: `/namespaces/${namespaceId}/governance/rules` },
  ]);

  const onInfer = async () => {
    try {
      const res = await infer.mutateAsync();
      setInferJobId(res.jobId);
      // A fresh run supersedes any prior dismissal.
      setDismissedInferJobId(null);
    } catch {
      // The rejection is also captured on `infer.error`, which renders a
      // user-facing error Alert below. Swallow here so the unhandled rejection
      // does not surface as a console error.
    }
  };

  const onDryRun = async () => {
    try {
      // No ruleId → validate every pending-review rule (batch sweep).
      const res = await dryRun.mutateAsync();
      setDryRunJobId(res.jobId);
      setDismissedDryRunJobId(null);
    } catch {
      // Captured on dryRun.error; the error Alert renders below. Swallow the
      // unhandled rejection so it doesn't surface as a console error.
    }
  };

  const inferStatus = inferJob.data?.status;
  // Poll cap reached while inference is still non-terminal — stop the button
  // spinner and show a "still working / check again" affordance (parity with
  // the import modal) instead of spinning forever.
  const inferStalled = inferJob.pollExhausted && isJobInProgress(inferStatus);
  const inferRunning =
    !inferStalled && (infer.isPending || isJobInProgress(inferStatus));
  // A persisted job whose status hasn't been read yet may still be running.
  const inferJobPending = !!inferJobId && !inferJob.data && !inferJob.isError;

  const dryRunStatus = dryRunJob.data?.status;
  const dryRunStalled =
    dryRunJob.pollExhausted &&
    (dryRunStatus === "pending" || dryRunStatus === "running");
  const dryRunRunning =
    !dryRunStalled &&
    (dryRun.isPending ||
      dryRunStatus === "pending" ||
      dryRunStatus === "running");

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          info={
            <Link variant="info" onFollow={() => openDrawer("rules-help")}>
              {t("Info")}
            </Link>
          }
          description={t(
            "Rules applied to this namespace's answers. Author or review rules here, then Publish to make the Active ones take effect at query time.",
          )}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <ButtonWithHint
                hint={
                  archived
                    ? archivedHint
                    : accessDenied
                      ? t(
                          "You don't have access to manage rules in this namespace.",
                        )
                      : ontologiesUnknown
                        ? t(
                            "Unavailable — this namespace's ontology couldn't be checked.",
                          )
                        : hasPublishedOntology
                          ? t(
                              "Generate suggested rules from this namespace's ONTOLOGY SCHEMA (its classes and properties) using an LLM — use this when you have no rules yet and want a starting point. To bring in rules you already have in a file instead, use Import. Suggestions land as Pending review; nothing takes effect until you approve and publish.",
                            )
                          : t(
                              "Unavailable until this namespace has a published ontology — there is no schema to infer rules from. Import rules from a file, or author them directly, instead.",
                            )
                }
                loading={inferRunning}
                disabled={
                  archived ||
                  accessDenied ||
                  ontologiesUnknown ||
                  !hasPublishedOntology ||
                  inferRunning ||
                  inferJobPending
                }
                onClick={onInfer}
              >
                {t("Infer from ontology")}
              </ButtonWithHint>
              <ButtonWithHint
                hint={
                  archived
                    ? archivedHint
                    : t(
                        "Import rules you already have from a file — a rules file, a plain-language document, or a spreadsheet. Unlike Infer from ontology, this reads your file, not the ontology. A single file may hold both value rules and cross-field rules; they are split automatically and land as Pending review.",
                      )
                }
                disabled={accessDenied || archived}
                onClick={() => setImportOpen(true)}
              >
                {t("Import rules")}
              </ButtonWithHint>
              <ButtonWithHint
                hint={
                  archived
                    ? archivedHint
                    : accessDenied
                      ? t(
                          "You don't have access to manage rules in this namespace.",
                        )
                      : ontologiesUnknown
                        ? t(
                            "Unavailable — this namespace's ontology couldn't be checked.",
                          )
                        : !hasPublishedOntology
                          ? t(
                              "Unavailable until this namespace has a published ontology — there is no data graph to validate rules against.",
                            )
                          : pendingCount === 0
                            ? t(
                                "No rules are pending review. Validate against data checks what a pending rule WOULD flag, so there's nothing to run.",
                              )
                            : t(
                                "Dry-run every pending-review rule against a SAMPLE of this namespace's data, without publishing or enabling anything. Shows what each rule would flag so you can review before approving. Non-destructive — no rule is changed.",
                              )
                }
                loading={dryRunRunning}
                disabled={
                  archived ||
                  accessDenied ||
                  ontologiesUnknown ||
                  !hasPublishedOntology ||
                  pendingCount === 0 ||
                  dryRunRunning
                }
                onClick={onDryRun}
                data-testid="rules-dry-run-btn"
              >
                {t("Validate pending against data")}
              </ButtonWithHint>
              <ButtonWithHint
                variant="primary"
                hint={
                  archived
                    ? archivedHint
                    : accessDenied
                      ? t(
                          "You don't have access to manage rules in this namespace.",
                        )
                      : allRules.isError
                        ? t(
                            "Can't publish — the rules couldn't be loaded, so it isn't known which are Active. Reload the page and try again.",
                          )
                        : !rulesLoaded
                          ? t("Loading the rules…")
                          : activeCount === 0
                            ? t(
                                "No rule is Active, so publishing removes every rule currently applied to this namespace. You'll be asked to confirm.",
                              )
                            : !hasPublishedOntology
                              ? t(
                                  "Can't publish — this namespace has no published ontology to compile rules against. Publish an ontology first.",
                                )
                              : t(
                                  "Apply every Active rule to this namespace. This is what takes effect at query time; pending rules are not applied until approved.",
                                )
                }
                loading={publish.isPending}
                disabled={!canPublishNow}
                onClick={() =>
                  activeCount === 0
                    ? setConfirmClearOpen(true)
                    : runPublish(false)
                }
                data-testid="rules-publish-btn"
              >
                {t("Publish")}
              </ButtonWithHint>
            </SpaceBetween>
          }
        >
          {t("Rules")}
        </Header>
      }
    >
      <SpaceBetween size="l">
        {accessDenied && (
          <Alert
            type="error"
            header={t("Access denied")}
            data-testid="rules-access-denied"
          >
            {t(
              "You don't have access to view or manage rules in this namespace. Ask a namespace administrator for access.",
            )}
          </Alert>
        )}
        {archived && (
          <Alert
            type="info"
            header={t("This namespace is archived")}
            data-testid="rules-archived"
          >
            {t(
              "Its rules are shown read-only. Adding, importing, editing, deleting, inferring, validating and publishing rules are turned off until the namespace is restored.",
            )}
          </Alert>
        )}
        {publishedOutsideRules && !accessDenied && (
          <Alert
            type="info"
            header={t("Rules published outside the Rules page are applied")}
            data-testid="rules-published-outside"
          >
            {t(
              "This namespace has rules applied that were published another way, for example by accepting an ontology proposal. They are not listed here. Publish from this page to replace them with the Active rules below.",
            )}
          </Alert>
        )}
        {noOntology && !accessDenied && (
          <Alert
            type={ontologyRemoved ? "warning" : "info"}
            header={
              ontologyRemoved
                ? t("This namespace's ontology was deleted")
                : t("No ontology published yet")
            }
            data-testid="rules-no-ontology-banner"
          >
            {ontologyRemoved
              ? t(
                  "The rules applied to this namespace were removed when its last ontology was deleted. Your rules are kept here; publish an ontology, then Publish to apply them again.",
                )
              : anyRulesExist
                ? t(
                    "Your rules are kept, but they won't be enforced, and \u201cInfer from ontology\u201d is unavailable, until this namespace has a published ontology.",
                  )
                : t(
                    "You can author and import rules now, but they won't be enforced — and \u201cInfer from ontology\u201d is unavailable — until this namespace has a published ontology.",
                  )}
          </Alert>
        )}
        {pendingCount > 0 && (
          <Alert type="info">
            {t(
              "{n} rule(s) pending review — approve the ones you want, then Publish to apply them.",
              { n: pendingCount },
            )}
          </Alert>
        )}
        <Modal
          visible={confirmClearOpen}
          onDismiss={() => setConfirmClearOpen(false)}
          header={t("Remove every applied rule?")}
          data-testid="rules-publish-clear-modal"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="link"
                  onClick={() => setConfirmClearOpen(false)}
                >
                  {t("Cancel")}
                </Button>
                <Button
                  variant="primary"
                  onClick={() => {
                    setConfirmClearOpen(false);
                    runPublish(true);
                  }}
                  data-testid="rules-publish-clear-confirm"
                >
                  {t("Publish and remove all")}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          {activeCount === 0 && !publishNeedsConfirm
            ? t(
                "No rule is Active. Publishing now removes every rule currently applied to this namespace's answers, including rules published before the Rules page existed, until you approve and publish rules again.",
              )
            : t(
                "Publishing now would apply no rule: no rule is Active, or every Active rule is left out (for example, each one targets a class the ontology doesn't have). It removes every rule currently applied to this namespace's answers, including rules published before the Rules page existed, until you approve and publish rules again.",
              )}
        </Modal>
        {publish.isSuccess && !publishAlertDismissed && (
          <Alert
            type={publishWarnings.length > 0 ? "warning" : "success"}
            dismissible
            dismissAriaLabel={t("Dismiss")}
            onDismiss={() => setPublishAlertDismissed(true)}
            header={
              publishWarnings.length > 0 ? t("Rules published.") : undefined
            }
            data-testid="rules-publish-success"
          >
            {publishWarnings.length > 0 ? (
              <SpaceBetween size="xxs">
                <Box>
                  {t(
                    "Some Active rules were not applied, or are not fully checked:",
                  )}
                </Box>
                <ul data-testid="rules-publish-warnings">
                  {publishWarnings.map((w) => (
                    <li key={w}>{w}</li>
                  ))}
                </ul>
              </SpaceBetween>
            ) : (
              t("Rules published.")
            )}
          </Alert>
        )}
        {publish.isError && !publishNeedsConfirm && (
          <Alert type="error" data-testid="rules-publish-error">
            {errorText(
              publish.error,
              t("Couldn't publish rules. Please try again."),
            )}
          </Alert>
        )}
        {infer.isError && (
          <Alert type="error" data-testid="rules-infer-error">
            {errorText(
              infer.error,
              t("Couldn't start inference. Please try again."),
            )}
          </Alert>
        )}
        {inferRunning && (
          <Alert
            type="info"
            header={t("Inference in progress")}
            data-testid="rules-infer-progress"
          >
            <span aria-live="polite">
              {(inferJob.data?.total ?? 0) > 0
                ? t(
                    "Inferring rules from the ontology: {processed}/{total}. This page will update automatically.",
                    {
                      processed: inferJob.data?.processed ?? 0,
                      total: inferJob.data?.total ?? 0,
                    },
                  )
                : t(
                    "Inferring rules from the ontology — this can take a moment. This page will update automatically.",
                  )}
            </span>
          </Alert>
        )}
        {inferStalled && (
          <JobStalledAlert
            testId="rules-infer-stalled"
            job={inferJob}
            message={t(
              "This inference is taking longer than expected. It may still be running in the background — check again in a moment, or come back to this page later to see the result.",
            )}
          />
        )}
        {inferStatus === "COMPLETED" &&
          dismissedInferJobId !== inferJobId &&
          (() => {
            const n = inferJob.data?.inferredCount ?? 0;
            const warnings = inferJob.data?.warnings ?? [];
            const hasWarnings = warnings.length > 0;
            return (
              <Alert
                // Zero rules or advisories present → neutral/caution, not a
                // green "success"; a bare "0 added" success read as a silent
                // failure before. With rules added it stays a success.
                type={n === 0 || hasWarnings ? "warning" : "success"}
                dismissible
                dismissAriaLabel={t("Dismiss")}
                onDismiss={() => {
                  // Keyed dismissal: hide this job's alert without nulling the
                  // jobId (nulling would make `dismissed !== id` true again and
                  // re-show it). The persisted id is cleared when the next job
                  // starts, so navigation won't resurrect a dismissed alert in
                  // the same session.
                  setDismissedInferJobId(inferJobId);
                }}
                data-testid="rules-infer-complete"
              >
                <SpaceBetween size="xs">
                  <Box>
                    {n === 0
                      ? t("Inference complete — no new rules were added.")
                      : t(
                          "Inference complete — {n} rule(s) added. Review the pending rules below.",
                          { n },
                        )}
                  </Box>
                  {hasWarnings && (
                    <ul className="coa-compact-list">
                      {warnings.map((w: string, i: number) => (
                        <li key={i}>{localizeJobWarning(w, t)}</li>
                      ))}
                    </ul>
                  )}
                </SpaceBetween>
              </Alert>
            );
          })()}
        {inferStatus === "FAILED" && dismissedInferJobId !== inferJobId && (
          <Alert
            type="error"
            dismissible
            dismissAriaLabel={t("Dismiss")}
            onDismiss={() => {
              setDismissedInferJobId(inferJobId);
            }}
            data-testid="rules-infer-failed"
          >
            <SpaceBetween size="xs">
              <Box>
                {(inferJob.data?.total ?? 0) > 0
                  ? t(
                      "Inference failed after processing {processed}/{total} candidate(s).",
                      {
                        processed: inferJob.data?.processed ?? 0,
                        total: inferJob.data?.total ?? 0,
                      },
                    )
                  : t("Inference failed.")}
              </Box>
              <JobErrorList errors={jobReasons(inferJob.data)} />
            </SpaceBetween>
          </Alert>
        )}
        {dryRun.isError && (
          <Alert type="error" data-testid="rules-dry-run-error">
            {errorText(
              dryRun.error,
              t("Couldn't start validation. Please try again."),
            )}
          </Alert>
        )}
        {dryRunStalled && (
          <JobStalledAlert
            testId="rules-dry-run-stalled"
            job={dryRunJob}
            message={t(
              "This validation is taking longer than expected. It may still be running in the background — check again in a moment, or come back to this page later to see the result.",
            )}
          />
        )}
        {dryRunStatus === "failed" && dismissedDryRunJobId !== dryRunJobId && (
          <Alert
            type="error"
            dismissible
            dismissAriaLabel={t("Dismiss")}
            onDismiss={() => setDismissedDryRunJobId(dryRunJobId)}
            data-testid="rules-dry-run-failed"
          >
            {dryRunJob.data?.error || t("Validation failed.")}
          </Alert>
        )}
        {dryRunStatus === "completed" &&
          dismissedDryRunJobId !== dryRunJobId &&
          (() => {
            const results = dryRunJob.data?.results ?? [];
            const jobWarnings = dryRunJob.data?.warnings ?? [];
            const byStatus = {
              conforms: results.filter((r) => r.status === "conforms"),
              violations: results.filter((r) => r.status === "violations"),
              not_evaluable: results.filter(
                (r) => r.status === "not_evaluable",
              ),
              error: results.filter((r) => r.status === "error"),
            };
            // Description-only rules (no rule logic yet) are not evaluable for a
            // different reason than "no data" — say so separately.
            const noDefinition = byStatus.not_evaluable.filter(
              (r) => r.reason === "no_definition",
            );
            const noData = byStatus.not_evaluable.filter(
              (r) => r.reason !== "no_definition",
            );
            const hasViolations = byStatus.violations.length > 0;
            const hasUnclear =
              byStatus.not_evaluable.length > 0 || byStatus.error.length > 0;
            const nothingRan = results.length === 0;
            // Four-state UX: a bare green is ONLY shown when every evaluated
            // rule conformed against real data AND nothing was un-evaluable or
            // errored. Violations → warning; any not_evaluable/error or an empty
            // run → caution, never a misleading "all good".
            const type: "success" | "warning" =
              hasViolations || hasUnclear || nothingRan ? "warning" : "success";
            return (
              <Alert
                type={type}
                dismissible
                dismissAriaLabel={t("Dismiss")}
                onDismiss={() => setDismissedDryRunJobId(dryRunJobId)}
                data-testid="rules-dry-run-complete"
                header={t("Validation against data complete")}
              >
                <SpaceBetween size="xs">
                  {nothingRan && (
                    <Box>
                      {(jobWarnings[0] &&
                        localizeJobWarning(jobWarnings[0], t)) ||
                        t(
                          "No pending rules were validated — there was nothing to run.",
                        )}
                    </Box>
                  )}
                  {byStatus.violations.length > 0 && (
                    <Box variant="small" color="text-body-secondary">
                      {t(
                        "A violation is a record that didn't pass the rule. Before approving, either fix the data or refine the rule so it matches what you mean.",
                      )}
                    </Box>
                  )}
                  {byStatus.violations.map((r) => (
                    <Box key={r.ruleId}>
                      <strong>{r.name}</strong>:{" "}
                      {t("{n} violation(s) in a sample of {s} instance(s).", {
                        n: r.violationCount ?? 0,
                        s: r.sampleSize,
                      })}
                      {r.examples && r.examples.length > 0 && (
                        <ul
                          className="coa-compact-list"
                          data-testid="rules-dry-run-examples"
                        >
                          {r.examples.map((ex, i) => (
                            <li key={i}>
                              {t("Example:")} <code>{ex.focusNode}</code> —{" "}
                              {ex.message}
                            </li>
                          ))}
                        </ul>
                      )}
                    </Box>
                  ))}
                  {byStatus.conforms.length > 0 && (
                    <Box data-testid="rules-dry-run-conforms">
                      {t(
                        "{n} rule(s) found no violations (validated against a sample — not a full-population guarantee).",
                        { n: byStatus.conforms.length },
                      )}
                    </Box>
                  )}
                  {noData.length > 0 && (
                    <Box data-testid="rules-dry-run-not-evaluable">
                      {t(
                        "{n} rule(s) could not be evaluated (no matching data in the sample, or the rule didn't apply to any data in the sample).",
                        { n: noData.length },
                      )}
                    </Box>
                  )}
                  {noDefinition.length > 0 && (
                    <Box data-testid="rules-dry-run-no-definition">
                      {t(
                        "{n} rule(s) have no runnable definition yet — add the rule logic to validate them.",
                        { n: noDefinition.length },
                      )}
                    </Box>
                  )}
                  {byStatus.error.length > 0 && (
                    <Box data-testid="rules-dry-run-errored">
                      {t(
                        "{n} rule(s) could not be run — they are unchanged. Try again, or check the rule definition.",
                        { n: byStatus.error.length },
                      )}
                    </Box>
                  )}
                  {jobWarnings.length > 0 && !nothingRan && (
                    <ul className="coa-compact-list">
                      {jobWarnings.map((w: string, i: number) => (
                        <li key={i}>{localizeJobWarning(w, t)}</li>
                      ))}
                    </ul>
                  )}
                </SpaceBetween>
              </Alert>
            );
          })()}
        <div data-testid="rules-section">
          <RulesTable
            namespaceId={namespaceId}
            readOnly={archived}
            onImport={() => setImportOpen(true)}
          />
        </div>
      </SpaceBetween>
      <ImportRulesModal
        namespaceId={namespaceId}
        visible={importOpen}
        onDismiss={() => setImportOpen(false)}
      />
    </ContentLayout>
  );
};
