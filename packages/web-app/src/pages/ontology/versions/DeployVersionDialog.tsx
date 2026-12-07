// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The dialog that deploys a version, rolls back to it or deploys it again,
 * after an impact check: the governed metrics it breaks, and the tables and
 * columns it maps that the approved source catalog does not list. The
 * Versions tab opens it from its deployment alerts, a version's page from its
 * header and its alerts.
 */
import React, { useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { objectField } from "@utils/object-field";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import { iriTail } from "@pages/ontology/studio/studio-helpers";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import {
  deployOntologyVersion,
  getOntologyVersion,
  type BreakingMetric,
  type OntologyVersionDetail,
} from "../../../services/ontology-engine";
import {
  actionPhrase,
  catalogGapsFound,
  catalogTableName,
  hiddenMetricsText,
  type DeployAction,
} from "./versions-helpers";
import "@pages/pages.css";

/** The most tables or columns a catalog warning lists; it counts the others. */
const SHOWN_GAPS = 20;

/** A line of a catalog warning: a table, or a column with the terms that map it. */
interface GapItem {
  key: string;
  text: string;
  /** Shown on hover: a table as the mapping writes it, a column's terms by IRI. */
  title?: string;
}

/**
 * Tables or columns the version maps that the approved source catalog does
 * not list, and the acknowledgement the deploy waits for: queries that read
 * them fail once the version is active.
 */
function CatalogGapsWarning({
  header,
  items,
  version,
  acknowledgement,
  acknowledged,
  disabled,
  onAcknowledge,
}: {
  header: string;
  items: GapItem[];
  version: number;
  acknowledgement: string;
  acknowledged: boolean;
  disabled: boolean;
  onAcknowledge: (checked: boolean) => void;
}) {
  const { t } = useAppI18n();
  return (
    <SpaceBetween size="m">
      <Alert type="warning" header={header}>
        <SpaceBetween size="xs">
          <div>
            <ul className="coa-compact-list">
              {items.slice(0, SHOWN_GAPS).map((item) => (
                <li key={item.key} title={item.title}>
                  {item.text}
                </li>
              ))}
            </ul>
            {items.length > SHOWN_GAPS && (
              <Box variant="small" color="inherit">
                {t("and {count} more", { count: items.length - SHOWN_GAPS })}
              </Box>
            )}
          </div>
          <Box color="inherit">
            {t(
              "Queries that read them fail once v{version} is active. A source that waits for its re-scan review reads as missing until it is approved again.",
              { version },
            )}
          </Box>
        </SpaceBetween>
      </Alert>
      <Checkbox
        checked={acknowledged}
        disabled={disabled}
        onChange={({ detail }) => onAcknowledge(detail.checked)}
      >
        {acknowledgement}
      </Checkbox>
    </SpaceBetween>
  );
}

/**
 * A governed metric's page. Its id is the metric's name (the metric
 * service's `urn:…:metric:{name}`), which the metric page is addressed by.
 */
function metricHref(namespace: string, metricId: string): string {
  return `/namespaces/${encodeURIComponent(namespace)}/metrics/${encodeURIComponent(metricId)}`;
}

function isBreakingMetric(value: unknown): value is BreakingMetric {
  return (
    typeof objectField(value, "metricId") === "string" &&
    typeof objectField(value, "name") === "string" &&
    typeof objectField(value, "missingClassIri") === "string"
  );
}

/** Metrics a deploy was refused for (409) because they broke after the impact check ran. */
function breakingMetricsFromConflict(
  e: unknown,
): { metrics: BreakingMetric[]; hidden: boolean } | null {
  if (!(e instanceof ApiError) || e.status !== 409) return null;
  const detail = objectField(e.body, "detail");
  const metrics = objectField(detail, "breakingMetrics");
  const hidden = objectField(detail, "breakingMetricsHidden") === true;
  return Array.isArray(metrics) &&
    (metrics.length > 0 || hidden) &&
    metrics.every(isBreakingMetric)
    ? { metrics, hidden }
    : null;
}

function errorMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

interface DeployVersionDialogProps {
  apiClient: ApiClient;
  namespace: string;
  version: number;
  /** deployActionLabel at the time the dialog opened, e.g. "Roll back". */
  action: DeployAction;
  /** Latest, the newest published version, which the next version starts from (publishedHead). */
  latestVersion: number | null;
  /**
   * A deployment is running, as the opener last read it. One can appear while
   * the dialog is open, e.g. once the read after a refusal shows an accept's
   * auto-deploy.
   */
  running: boolean;
  onDismiss: () => void;
  /**
   * The engine took the deploy: the opener closes the dialog and follows the
   * deployment.
   */
  onStarted: (deploymentId: string | undefined) => void;
  /** The deploy request ended, either way: the opener reads the deployments again. */
  onSettled: () => void;
}

/**
 * Mount it once for each opening (give each a new key): it checks the impact
 * when it mounts, and drops the answers that arrive after it closed.
 */
export function DeployVersionDialog({
  apiClient,
  namespace,
  version,
  action,
  latestVersion,
  running,
  onDismiss,
  onStarted,
  onSettled,
}: DeployVersionDialogProps) {
  const { t } = useAppI18n();
  const [detail, setDetail] = useState<OntologyVersionDetail | null>(null);
  const [acknowledged, setAcknowledged] = useState(false);
  const [tablesAcknowledged, setTablesAcknowledged] = useState(false);
  const [columnsAcknowledged, setColumnsAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{
    header: AppMessage;
    message: string;
  } | null>(null);
  // Whether the dialog is still open, for the answer to the deploy request.
  const open = useRef(true);
  useEffect(() => {
    open.current = true;
    return () => {
      open.current = false;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    // Read on each opening: the breaking metrics depend on what is linked now,
    // and the catalog check on what the sources' last approved scans hold; the
    // engine gives the answer of another check of this version only when that
    // check is at most 5 s old.
    getOntologyVersion(apiClient, namespace, version, {
      checkCatalog: true,
    }).then(
      (fresh) => {
        if (!cancelled) setDetail(fresh);
      },
      (e: unknown) => {
        if (!cancelled)
          setError({
            header: "Could not check deployment impact",
            message: errorMessage(e),
          });
      },
    );
    return () => {
      cancelled = true;
    };
  }, [apiClient, namespace, version]);

  async function confirmDeploy() {
    if (!detail) return;
    const acknowledgedIds = acknowledged
      ? [...new Set(detail.breakingMetrics.map((m) => m.metricId))]
      : [];
    setBusy(true);
    setError(null);
    try {
      const started = await deployOntologyVersion(
        apiClient,
        namespace,
        version,
        acknowledgedIds,
      );
      if (open.current) onStarted(started?.deploymentId);
    } catch (e) {
      if (!open.current) return;
      // Metrics can break between the impact check and the deploy (e.g. a
      // metric was linked meanwhile): show them and ask for a fresh acknowledgement.
      const raced = breakingMetricsFromConflict(e);
      if (raced) {
        setDetail(
          (d) =>
            d && {
              ...d,
              breakingMetrics: raced.metrics,
              breakingMetricsHidden: raced.hidden,
            },
        );
        setAcknowledged(false);
      } else {
        setError({ header: "Deploy failed", message: errorMessage(e) });
      }
      setBusy(false);
    } finally {
      // Read again either way: a refusal such as "a deployment is in progress"
      // (e.g. an accept's auto-deploy) should surface that run and start polling.
      onSettled();
    }
  }

  const breaking = detail?.breakingMetrics ?? [];
  const breakingMetricCount = new Set(breaking.map((m) => m.metricId)).size;
  // Breaking metrics the caller's grant does not show: it cannot acknowledge them.
  const hiddenBreaking = detail?.breakingMetricsHidden === true;
  // A check that could not read the catalog holds nothing back, and the
  // deploy itself does not check the catalog.
  const gaps = catalogGapsFound(detail?.catalogGaps);
  const missingTables = gaps?.missingTables ?? [];
  const missingColumns = gaps?.missingColumns ?? [];
  const catalogAcknowledged =
    (missingTables.length === 0 || tablesAcknowledged) &&
    (missingColumns.length === 0 || columnsAcknowledged);
  const canConfirm =
    !!detail &&
    !busy &&
    !running &&
    !hiddenBreaking &&
    (breaking.length === 0 || acknowledged) &&
    catalogAcknowledged;
  const confirmDisabledReason = !detail
    ? error
      ? t("The deployment impact could not be checked.")
      : t("Checking deployment impact…")
    : running
      ? t("A deployment is running")
      : hiddenBreaking
        ? t("This deploy breaks governed metrics that your role cannot see.")
        : breaking.length > 0 && !acknowledged
          ? t("Acknowledge the metrics this deploy breaks first.")
          : !catalogAcknowledged
            ? t("Acknowledge the queries that will fail first.")
            : undefined;
  const phrase = actionPhrase(action, version, t);

  return (
    <Modal
      visible
      closeAriaLabel={t("Close dialog")}
      onDismiss={() => {
        // The deploy request cannot be withdrawn; keep its outcome visible.
        if (!busy) onDismiss();
      }}
      header={phrase}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss} disabled={busy}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              loading={busy}
              disabled={!canConfirm}
              disabledReason={confirmDisabledReason}
              onClick={() => void confirmDeploy()}
            >
              {phrase}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {/* What the action does comes first, whatever the impact check finds. */}
        <Box>
          {action === "Redeploy"
            ? t(
                "v{version} is deployed again. Answers use it within a few minutes.",
                { version },
              )
            : t(
                "v{version} becomes active. Answers use it within a few minutes.",
                { version },
              )}
        </Box>
        {/* A rollback only moves Active: the next accept still starts from
            Latest, so say so before it happens. A rollback always has a
            Latest, at least as new as the active version. */}
        {action === "Roll back" && latestVersion !== null && (
          <Alert type="warning">
            {t(
              "No version is created or removed, and the next version still starts from Latest (v{latest}). To drop the changes made after v{version}, revert them in a designer draft.",
              { version, latest: latestVersion },
            )}
          </Alert>
        )}
        {!detail && !error && (
          <StatusIndicator type="loading">
            {t("Checking deployment impact…")}
          </StatusIndicator>
        )}
        {breaking.length > 0 && (
          <SpaceBetween size="m">
            <Alert
              type="warning"
              header={t(
                breakingMetricCount === 1
                  ? "{count} governed metric will lose its linked class"
                  : "{count} governed metrics will lose their linked class",
                { count: breakingMetricCount },
              )}
            >
              {t(
                "These metrics stay defined but point at classes v{version} no longer contains.",
                { version },
              )}
            </Alert>
            <Table
              variant="embedded"
              items={breaking}
              trackBy={(m) => `${m.metricId}|${m.missingClassIri}`}
              columnDefinitions={[
                {
                  id: "name",
                  header: t("Metric"),
                  // In a new tab: the dialog and its acknowledgement stay.
                  cell: (m) => (
                    <Link
                      href={metricHref(namespace, m.metricId)}
                      external
                      externalIconAriaLabel={t("Opens in a new tab")}
                    >
                      {m.name}
                    </Link>
                  ),
                },
                {
                  id: "class",
                  header: t("Removed class"),
                  // The impact check names the class by IRI only, so its
                  // name is the IRI's last segment, as on the Changes tab.
                  cell: (m) => (
                    <>
                      <Box>{iriTail(m.missingClassIri)}</Box>
                      <Box variant="small" color="text-body-secondary">
                        {m.missingClassIri}
                      </Box>
                    </>
                  ),
                },
              ]}
            />
            <Checkbox
              checked={acknowledged}
              disabled={busy}
              onChange={({ detail: change }) => setAcknowledged(change.checked)}
            >
              {t("I understand these metrics will break")}
            </Checkbox>
          </SpaceBetween>
        )}
        {hiddenBreaking && (
          <Alert type="error" header={hiddenMetricsText(t)}>
            {t(
              "This deploy would break them, and acknowledging needs each one. Someone who can see them has to deploy this version.",
            )}
          </Alert>
        )}
        {missingTables.length > 0 && (
          <CatalogGapsWarning
            header={t(
              missingTables.length === 1
                ? "{count} mapped table is not in the approved source catalog"
                : "{count} mapped tables are not in the approved source catalog",
              { count: missingTables.length },
            )}
            items={missingTables.map((table) => {
              const text = catalogTableName(table);
              return {
                key: table,
                text,
                title: text === table ? undefined : table,
              };
            })}
            version={version}
            acknowledgement={t(
              "I understand that queries reading these tables will fail",
            )}
            acknowledged={tablesAcknowledged}
            disabled={busy}
            onAcknowledge={setTablesAcknowledged}
          />
        )}
        {missingColumns.length > 0 && (
          <CatalogGapsWarning
            header={t(
              missingColumns.length === 1
                ? "{count} mapped column is not in the approved source catalog"
                : "{count} mapped columns are not in the approved source catalog",
              { count: missingColumns.length },
            )}
            // The check names the terms by IRI only, so each is named by
            // the IRI's last segment, as the removed classes are.
            items={missingColumns.map((c) => {
              const column = `${c.table}.${c.column}`;
              return {
                key: column,
                text:
                  c.iris.length > 0
                    ? t("{label} ({name})", {
                        label: column,
                        name: c.iris.map(iriTail).join(", "),
                      })
                    : column,
                title: c.iris.length > 0 ? c.iris.join(", ") : undefined,
              };
            })}
            version={version}
            acknowledgement={t(
              "I understand that queries reading these columns will fail",
            )}
            acknowledged={columnsAcknowledged}
            disabled={busy}
            onAcknowledge={setColumnsAcknowledged}
          />
        )}
        {detail?.catalogGaps?.error && (
          <Alert type="info">
            {t("The source catalog could not be checked.")}
          </Alert>
        )}
        {error && (
          <Alert type="error" header={t(error.header)}>
            {error.message}
          </Alert>
        )}
      </SpaceBetween>
    </Modal>
  );
}
