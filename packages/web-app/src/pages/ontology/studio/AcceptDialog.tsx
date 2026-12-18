// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Accepting a designer draft publishes exactly the revision on screen as the
 * next version, numbered as the dialog's header says once it has read the
 * newest one. Before the user confirms, the dialog shows what that does, the
 * most serious first: the governed metrics it would break, the mapped terms
 * it takes out of structured queries, what it removes, renames and merges,
 * and the terms it adds or changes that structured queries cannot answer.
 * Its summary also counts the competency questions the draft answers.
 */
import React, { useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import Link from "@cloudscape-design/components/link";
import LiveRegion from "@cloudscape-design/components/live-region";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import type { ApiClient } from "@components/ApiClientProvider";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import { WithVersionsLink } from "../ontology-links";
import { hiddenMetricsText } from "../versions/versions-helpers";
import { listOntologyVersionsPage } from "../../../services/ontology-engine";
import {
  getStudioAcceptPreview,
  type StudioAcceptPreview,
} from "../../../services/studio";
import {
  diffCounts,
  errorMessage,
  iriTail,
  nextVersionNumber,
} from "./studio-helpers";
import { errorSentence, studioMessageText } from "./studio-messages";
import { StructuredQueriesInfo } from "./StructuredQueriesInfo";
import "@pages/pages.css";

const SHOWN = 20;
/** The kinds of term whose removed ones the dialog lists, in this order. */
const KINDS = ["classes", "objectProperties", "datatypeProperties"] as const;
const KIND_TITLES: Record<(typeof KINDS)[number], AppMessage> = {
  classes: "Classes removed ({count})",
  objectProperties: "Relationships removed ({count})",
  datatypeProperties: "Attributes removed ({count})",
};

export interface AcceptDialogProps {
  visible: boolean;
  apiClient: ApiClient;
  namespace: string;
  proposalId: string;
  revision: number;
  accepting: boolean;
  onDismiss: () => void;
  onAccept: (deploy: boolean) => void;
  /** Each preview as it arrives: it can know of a newer version or revision before the page does. */
  onPreview: (preview: StudioAcceptPreview) => void;
  /** The "Deploy immediately" choice the dialog starts with (read when it mounts). */
  defaultDeploy?: boolean;
  /** Set by a page other than the designer page: the rebase notice then links here. */
  onOpenStudio?: () => void;
}

/**
 * "Deploy immediately", with what it means. Every accept dialog, here and on
 * the proposal page, asks it this way. The meaning names the Versions tab of
 * `namespace` with a link to it.
 */
export function DeployImmediatelyCheckbox({
  checked,
  onChange,
  disabled,
  namespace,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  namespace: string;
}) {
  const { t } = useAppI18n();
  return (
    <Checkbox
      checked={checked}
      disabled={disabled}
      onChange={({ detail }) => onChange(detail.checked)}
      description={
        // The checkbox turns over on a click anywhere in its label and its
        // description, so a click on the link (one that opens the tab in a
        // new browser tab, too) would also change the choice.
        <span
          onClick={(e) => {
            if (e.target instanceof Element && e.target.closest("a"))
              e.stopPropagation();
          }}
        >
          <WithVersionsLink
            text={t(
              "Deploys the new version as soon as it is published, so it becomes the served ontology. Clear this to deploy it later from {versions}.",
            )}
            namespace={namespace}
          />
        </span>
      }
    >
      {t("Deploy immediately")}
    </Checkbox>
  );
}

export function AcceptDialog({
  visible,
  apiClient,
  namespace,
  proposalId,
  revision,
  accepting,
  onDismiss,
  onAccept,
  onPreview,
  defaultDeploy = true,
  onOpenStudio,
}: AcceptDialogProps) {
  const { t } = useAppI18n();
  const [preview, setPreview] = useState<StudioAcceptPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [deploy, setDeploy] = useState(defaultDeploy);
  // The version the accept publishes, once the newest one was read.
  const [next, setNext] = useState<number | null>(null);
  // Accept reads the newest version again: another accept may have taken the
  // number meanwhile. Then the dialog reads its preview again (a published
  // version means updating the draft first), names the new number, and the
  // user confirms it.
  const [rereading, setRereading] = useState(false);
  const [moved, setMoved] = useState(false);
  const [previewRequest, setPreviewRequest] = useState(0);
  // Bumped when the dialog opens, closes or goes away (the proposal page
  // closes it by unmounting it): a read answers only the click that sent it.
  const acceptRun = useRef(0);
  useEffect(() => {
    acceptRun.current += 1;
    setRereading(false);
    setMoved(false);
    return () => {
      acceptRun.current += 1;
    };
  }, [visible]);

  async function accept() {
    const run = ++acceptRun.current;
    setRereading(true);
    let latest: number | null = null;
    try {
      latest = nextVersionNumber(
        await listOntologyVersionsPage(apiClient, namespace, { maxResults: 1 }),
      );
    } catch {
      // Unread: the accept goes ahead as the dialog names it.
    }
    if (run !== acceptRun.current) return;
    setRereading(false);
    if (latest !== null && next !== null && latest !== next) {
      setNext(latest);
      // A lower number (the versions were purged) takes no other's number.
      setMoved(latest > next);
      setPreviewRequest((n) => n + 1);
      return;
    }
    if (latest !== null) setNext(latest);
    setMoved(false);
    onAccept(deploy);
  }

  useEffect(() => {
    if (!visible) return;
    let live = true;
    setPreview(null);
    setError(null);
    const load = async () => {
      try {
        const p = await getStudioAcceptPreview(
          apiClient,
          namespace,
          proposalId,
        );
        if (!live) return;
        setPreview(p);
        onPreview(p);
      } catch (e) {
        if (live) setError(errorMessage(e, t));
      }
    };
    void load();
    return () => {
      live = false;
    };
  }, [
    visible,
    apiClient,
    namespace,
    proposalId,
    revision,
    onPreview,
    t,
    previewRequest,
  ]);

  // Best effort: unread, the dialog names the next version without its number.
  useEffect(() => {
    if (!visible) return;
    let live = true;
    setNext(null);
    const load = async () => {
      try {
        const page = await listOntologyVersionsPage(apiClient, namespace, {
          maxResults: 1,
        });
        if (live) setNext(nextVersionNumber(page));
      } catch {
        // Keeps the number unknown.
      }
    };
    void load();
    return () => {
      live = false;
    };
  }, [visible, apiClient, namespace, revision]);

  const counts = preview ? diffCounts(preview.diff) : null;
  const structured = preview?.structured;
  const questions = preview?.questions;
  // The added or changed terms that no table mapping backs: the first terms of
  // each group, attributes and relationships of mapped classes first, as the
  // Checks tab lists them, so many new classes cannot hide them.
  const unanswered = structured
    ? [
        ...structured.unmappedProperties.terms.slice(0, SHOWN),
        ...structured.unmappedClasses.terms.slice(0, SHOWN),
      ]
    : [];
  const unansweredCount = structured
    ? structured.unmappedClasses.count + structured.unmappedProperties.count
    : 0;
  // The mapped terms of the base version that the draft deletes, with the
  // tables or the column structured queries stop reading.
  const removedGroups = structured
    ? [structured.removedMappedClasses, structured.removedMappedProperties]
    : [];
  const removedTerms = removedGroups.flatMap((g) => g?.terms ?? []);
  const removedCount = removedGroups.reduce((n, g) => n + (g?.count ?? 0), 0);
  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={
        next === null
          ? t("Publish as the next version")
          : t("Publish as v{version}", { version: next })
      }
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              loading={accepting || rereading}
              disabled={!preview || preview.rebaseRequired}
              onClick={() => void accept()}
            >
              {/* What the header says the accept does. */}
              {next === null
                ? t("Accept and publish")
                : t("Accept and publish as v{version}", { version: next })}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      {error && <Alert type="error">{error}</Alert>}
      {/* Once the preview read again still lets the accept go ahead: a
          published version asks for an update instead (below). Announced, as
          the focus stays on the button whose name changed. */}
      {moved && next !== null && preview && !preview.rebaseRequired && (
        <Alert type="info">
          <LiveRegion tagName="span">
            {t(
              "Another version took the number while this dialog was open: the accept now publishes v{version}. Choose Accept and publish as v{version} to go on.",
              { version: next },
            )}
          </LiveRegion>
        </Alert>
      )}
      {!preview && !error && <Spinner />}
      {preview && counts && (
        <SpaceBetween size="m">
          <SpaceBetween size="xxs">
            <Box color="text-body-secondary">
              {t("Draft revision {revision}", { revision })}
            </Box>
            {/* A sentence for each case, numbered or not, so that each
                reads as a whole in every language. */}
            <Box>
              {preview.headVersion === null
                ? next === null
                  ? t(
                      "Accepting publishes the next version: this proposal's changes, with no Latest version to start from.",
                    )
                  : t(
                      "Accepting publishes v{version}: this proposal's changes, with no Latest version to start from.",
                      { version: next },
                    )
                : next === null
                  ? t(
                      "Accepting publishes the next version: Latest (v{latest}) plus this proposal's changes. This is true even if an older version is active.",
                      { latest: preview.headVersion },
                    )
                  : t(
                      "Accepting publishes v{version}: Latest (v{latest}) plus this proposal's changes. This is true even if an older version is active.",
                      { version: next, latest: preview.headVersion },
                    )}
            </Box>
            <Box>
              {preview.baseVersion === null
                ? t(
                    "Terms compared with no version: {added} added, {changed} changed, {removed} removed.",
                    { ...counts },
                  )
                : t(
                    "Terms compared with v{version}: {added} added, {changed} changed, {removed} removed.",
                    { ...counts, version: preview.baseVersion },
                  )}
            </Box>
            {/* Answerable: this draft's last check can answer the question
                or express it, as a draft holds no data rows. */}
            {questions && questions.total > 0 && (
              <div>
                <Box>
                  {t(
                    questions.total === 1
                      ? "{count} of {total} competency question answerable"
                      : "{count} of {total} competency questions answerable",
                    {
                      count: questions.answerable + questions.expressible,
                      total: questions.total,
                    },
                  )}
                </Box>
                <Box variant="small" color="text-body-secondary">
                  {t(
                    "{answer} can answer, {express} can express with no data, {cannot} can't express yet and {unchecked} not checked on this draft.",
                    {
                      answer: questions.answerable,
                      express: questions.expressible,
                      cannot: questions.notExpressible,
                      unchecked: questions.unchecked,
                    },
                  )}
                </Box>
              </div>
            )}
          </SpaceBetween>
          {preview.rebaseRequired && (
            <Alert
              type="error"
              header={t("Update to the latest version first")}
            >
              {t(
                "A newer version was published after this draft was built. Update the draft to the latest version, review it, and accept again.",
              )}
              {onOpenStudio && (
                <>
                  {" "}
                  <Link
                    href="#"
                    onFollow={(e) => {
                      e.preventDefault();
                      onOpenStudio();
                    }}
                  >
                    {t("Open the Ontology designer to update it.")}
                  </Link>
                </>
              )}
            </Alert>
          )}
          {/* The most serious consequence first: the metrics it breaks,
              then what structured queries stop reading, then what it
              removes, renames or merges, then what they cannot answer. */}
          {(preview.breakingMetrics.length > 0 ||
            preview.breakingMetricsHidden) && (
            <Alert
              type="warning"
              header={t("Governed metrics this version breaks")}
            >
              <ul className="coa-compact-list">
                {preview.breakingMetrics.map((m) => (
                  <li key={m.metricId}>
                    {t("{name} (uses {class})", {
                      name: m.name,
                      class: iriTail(m.missingClassIri),
                    })}
                  </li>
                ))}
                {preview.breakingMetricsHidden && (
                  <li>{hiddenMetricsText(t)}</li>
                )}
              </ul>
              <WithVersionsLink
                text={t(
                  "An automatic deployment is held until you deploy this version from {versions} and acknowledge them.",
                )}
                namespace={namespace}
              />
            </Alert>
          )}
          {/* A fixed message from the engine, in the user's language by its code. */}
          {preview.breakingMetricsError && (
            <Alert type="info">
              {studioMessageText(
                t,
                errorSentence(preview.breakingMetricsErrorCode),
                preview.breakingMetricsError,
              )}
            </Alert>
          )}
          {structured?.mapsNoTable && (
            <Alert type="warning">
              {t(
                "This draft maps no table; structured queries are off after deploy.",
              )}
            </Alert>
          )}
          {/* A fixed message from the engine: the no-table check did not run. */}
          {structured?.error && (
            <Alert type="info">
              {studioMessageText(
                t,
                errorSentence(structured.errorCode),
                structured.error,
              )}
            </Alert>
          )}
          {removedCount > 0 && (
            <div>
              <Box variant="h4">
                {t("Removed from structured queries ({count})", {
                  count: removedCount,
                })}{" "}
                <StructuredQueriesInfo />
              </Box>
              <ul className="coa-compact-list">
                {removedTerms.slice(0, SHOWN).map((term) => {
                  const read = term.tables?.join(", ") ?? term.physicalName;
                  return (
                    <li key={term.iri} title={term.iri}>
                      {read
                        ? t("{label} ({name})", {
                            label: term.label,
                            name: read,
                          })
                        : term.label}
                    </li>
                  );
                })}
              </ul>
              {removedCount > Math.min(removedTerms.length, SHOWN) && (
                <Box variant="small">
                  {t("and {count} more", {
                    count: removedCount - Math.min(removedTerms.length, SHOWN),
                  })}
                </Box>
              )}
            </div>
          )}
          {KINDS.map((kind) => {
            const removed = preview.diff[kind].removed;
            if (removed.length === 0) return null;
            return (
              <div key={kind}>
                <Box variant="h4">
                  {t(KIND_TITLES[kind], { count: removed.length })}
                </Box>
                <ul className="coa-compact-list">
                  {removed.slice(0, SHOWN).map((iri) => (
                    <li key={iri} title={iri}>
                      {iriTail(iri)}
                    </li>
                  ))}
                </ul>
                {removed.length > SHOWN && (
                  <Box variant="small">
                    {t("and {count} more", {
                      count: removed.length - SHOWN,
                    })}
                  </Box>
                )}
              </div>
            );
          })}
          {preview.renamed.length > 0 && (
            <div>
              <Box variant="h4">
                {t("Renamed or merged ({count})", {
                  count: preview.renamed.length,
                })}
              </Box>
              <ul className="coa-compact-list">
                {preview.renamed.map((r) => (
                  <li key={r.fromIri}>
                    {t(
                      r.kind === "merged"
                        ? "{from} merged into {to}"
                        : "{from} renamed to {to}",
                      { from: iriTail(r.fromIri), to: iriTail(r.toIri) },
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {unansweredCount > 0 && (
            <div>
              <Box variant="h4">
                {t("Not answered by structured queries ({count})", {
                  count: unansweredCount,
                })}{" "}
                <StructuredQueriesInfo />
              </Box>
              <ul className="coa-compact-list">
                {unanswered.map((term) => (
                  <li key={term.iri} title={term.iri}>
                    {term.label}
                  </li>
                ))}
              </ul>
              {unansweredCount > unanswered.length && (
                <Box variant="small">
                  {t("and {count} more", {
                    count: unansweredCount - unanswered.length,
                  })}
                </Box>
              )}
            </div>
          )}
          {/* Fixed while the accept starts: it runs with the choice it was given. */}
          <DeployImmediatelyCheckbox
            checked={deploy}
            onChange={setDeploy}
            disabled={rereading || accepting}
            namespace={namespace}
          />
        </SpaceBetween>
      )}
    </Modal>
  );
}
