// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useMemo, useState } from "react";
import { useNavigate, useParams, useLocation } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useNamespace } from "@api-hooks/use-namespace";
import { useMayAuthor } from "@api-hooks/use-authoring-access";
import { useCollection } from "@cloudscape-design/collection-hooks";
import Table from "@cloudscape-design/components/table";
import Header from "@cloudscape-design/components/header";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import PropertyFilter from "@cloudscape-design/components/property-filter";
import type { PropertyFilterProps } from "@cloudscape-design/components/property-filter";
import Pagination from "@cloudscape-design/components/pagination";
import CollectionPreferences from "@cloudscape-design/components/collection-preferences";
import Alert from "@cloudscape-design/components/alert";
import Modal from "@cloudscape-design/components/modal";
import RadioGroup from "@cloudscape-design/components/radio-group";
import Link from "@cloudscape-design/components/link";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import type { CollectionPreferencesProps } from "@cloudscape-design/components/collection-preferences";
import {
  useListMetrics,
  useImportOsiFile,
  useExportOsi,
  useGetImportJob,
  useBulkDeleteMetrics,
} from "../api-hooks/use-metrics";
import type { MetricDefinition } from "../api-hooks/use-metrics";
import { useSourceNameById } from "../api-hooks/use-source-name-by-id";
import { isForbiddenError, isInUseError, isNotFoundError } from "@utils";
import { GovernedMetricsSection } from "./GovernedMetricsSection";
import { useEvaluateCatalog } from "../api-hooks/use-evaluate-metrics";
import { isSqlMetric } from "@utils/metric-kind";
import { useListSources } from "../api-hooks/use-list-sources";
import { GraphMetricsSection } from "./GraphMetricsSection";
import { describeFilter } from "./metric-filter-text";
import { MetricImportModal, useInterchangeExport } from "./MetricInterchange";
import { useAppI18n } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";

type MetricWithDataSource = MetricDefinition & { dataSourceName: string };

const PAGE_SIZE_OPTIONS: Array<{ value: number; label: AppMessage }> = [
  { value: 20, label: "20 metrics" },
  { value: 50, label: "50 metrics" },
  { value: 100, label: "100 metrics" },
];

const COLUMNS: Array<{
  id: string;
  label: AppMessage;
  alwaysVisible?: boolean;
}> = [
  { id: "name", label: "Name", alwaysVisible: true },
  { id: "description", label: "Description" },
  { id: "dataSourceId", label: "Data source" },
  { id: "sourceTable", label: "Table" },
  { id: "defaultTimeGrain", label: "Time grain" },
  { id: "unit", label: "Unit" },
  { id: "dialects", label: "Dialects" },
  { id: "definedBy", label: "Defined by" },
];

// The Name column shows the label when there is one, so it sorts on what it
// shows, compared the way the table sorts its other text columns.
const byShownName = (
  a: MetricWithDataSource,
  b: MetricWithDataSource,
): number => (a.label || a.name || "").localeCompare(b.label || b.name || "");

// The service stores labels NFC, so typed text is compared in NFC too.
const nfc = (value: unknown): string =>
  typeof value === "string" ? value.normalize("NFC") : "";
const labelContains = (value: unknown, token: unknown): boolean =>
  nfc(value).toLowerCase().includes(nfc(token).toLowerCase());
const LABEL_OPERATORS: PropertyFilterProps.FilteringProperty["operators"] = [
  { operator: "=", match: (value, token) => nfc(value) === nfc(token) },
  { operator: "!=", match: (value, token) => nfc(value) !== nfc(token) },
  { operator: ":", match: labelContains },
  { operator: "!:", match: (value, token) => !labelContains(value, token) },
];

export const MetricList: React.FC = () => {
  const { t } = useAppI18n();
  const { namespaceId } = useParams<{ namespaceId: string }>();
  const navigate = useNavigate();
  const location = useLocation();

  const { name: nsName, error: namespaceError } = useNamespace(namespaceId);
  useBreadcrumbTrail([
    { text: nsName, href: `/namespaces/${namespaceId}`, namespaceId },
    { text: t("Ontology") },
    { text: t("Metrics") },
  ]);

  const sourceNameById = useSourceNameById(namespaceId ?? "");
  // Export needs no manageMetric, so it is offered to every reader.
  const mayAuthor = useMayAuthor(namespaceId ?? "", "manageMetric");
  const [importModalVisible, setImportModalVisible] = useState(false);
  const [queryErrorDismissed, setQueryErrorDismissed] = useState(false);
  const [importResult, setImportResult] = useState<{
    type: "success" | "warning" | "error";
    message: string;
  } | null>(() => {
    const state = location.state as {
      flash?: { type: "success"; content: string };
    } | null;
    if (state?.flash) {
      window.history.replaceState({}, "");
      return { type: state.flash.type, message: state.flash.content };
    }
    return null;
  });

  const [preferences, setPreferences] =
    useState<CollectionPreferencesProps.Preferences>({
      pageSize: 20,
      wrapLines: false,
      stripedRows: true,
      contentDensity: "comfortable",
      contentDisplay: COLUMNS.map((c) => ({ id: c.id, visible: true })),
    });
  const pageSizeOptions = useMemo(
    () =>
      PAGE_SIZE_OPTIONS.map((option) => ({
        ...option,
        label: t(option.label),
      })),
    [t],
  );
  const filteringProperties = useMemo<PropertyFilterProps.FilteringProperty[]>(
    () => [
      {
        key: "name",
        propertyLabel: t("Name"),
        groupValuesLabel: t("Name values"),
        operators: ["=", "!=", ":", "!:"],
      },
      {
        key: "label",
        propertyLabel: t("Display label"),
        groupValuesLabel: t("Display label values"),
        operators: LABEL_OPERATORS,
      },
      {
        key: "dataSourceName",
        propertyLabel: t("Data source"),
        groupValuesLabel: t("Data source values"),
        operators: ["=", "!=", ":", "!:"],
      },
      {
        key: "sourceTable",
        propertyLabel: t("Source table"),
        groupValuesLabel: t("Source table values"),
        operators: ["=", "!=", ":", "!:"],
      },
      {
        key: "definedBy",
        propertyLabel: t("Defined by"),
        groupValuesLabel: t("Defined by values"),
        operators: ["=", "!=", ":", "!:"],
      },
    ],
    [t],
  );

  const {
    data,
    isLoading,
    error,
    refetch,
    isFetching,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useListMetrics(namespaceId ?? "");
  const importMutation = useImportOsiFile(namespaceId ?? "");
  const exportMutation = useExportOsi(namespaceId ?? "");
  const interchangeExport = useInterchangeExport(
    namespaceId ?? "",
    setImportResult,
  );
  const bulkDeleteMutation = useBulkDeleteMetrics(namespaceId ?? "");

  const [selectedMetrics, setSelectedMetrics] = useState<
    MetricWithDataSource[]
  >([]);
  const [bulkDeleteModalVisible, setBulkDeleteModalVisible] = useState(false);
  const [deleteMode, setDeleteMode] = useState<"selected" | "filtered">(
    "selected",
  );

  // Export scope modal — mirrors the bulk-delete selected/filtered/all
  // pattern so users can export a subset instead of always the full namespace.
  const [exportModalVisible, setExportModalVisible] = useState(false);
  // Client-side download errors, shown in the export modal.
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [exportMode, setExportMode] = useState<"all" | "selected" | "filtered">(
    "all",
  );
  // Export's format: OSI 1.0 for the chosen metrics, or the whole
  // workspace as Ossie 0.2 and COA-native files, one per type.
  const [exportFormat, setExportFormat] = useState<"osi" | "interchange">(
    "osi",
  );

  // Track async import job (persisted in localStorage to survive page reload)
  const storageKey = `import-job-${namespaceId}`;
  const [activeJobId, setActiveJobId] = useState<string | null>(() => {
    const stored = localStorage.getItem(storageKey);
    return stored || null;
  });
  const { data: importJob } = useGetImportJob(namespaceId ?? "", activeJobId);

  React.useEffect(() => {
    if (
      importJob &&
      (importJob.status === "COMPLETED" || importJob.status === "FAILED")
    ) {
      localStorage.removeItem(storageKey);
    }
  }, [importJob, storageKey]);

  const clearActiveJob = () => {
    setActiveJobId(null);
    localStorage.removeItem(storageKey);
  };

  const startJobPolling = (jobId: string) => {
    setActiveJobId(jobId);
    localStorage.setItem(storageKey, jobId);
  };

  const allMetricsRaw = useMemo(
    () => data?.pages.flatMap((p) => p.metrics ?? []) ?? [],
    [data],
  );

  const allMetrics: MetricWithDataSource[] = useMemo(
    () =>
      allMetricsRaw.map((m) => ({
        ...m,
        // Free text reads a missing value as the string "undefined", so "fin"
        // would match every metric without a label or definedBy, and the
        // filtered bulk delete would take them too.
        label: m.label ?? "",
        definedBy: m.definedBy ?? "",
        dataSourceName: m.dataSourceId
          ? (sourceNameById.get(m.dataSourceId) ?? m.dataSourceId)
          : "",
      })),
    [allMetricsRaw, sourceNameById],
  );
  const sqlEmptyAdvice =
    "No SQL metrics have been defined yet. Create a metric, or import an OSI or Ossie 0.2 file.";
  // A store with no metrics is one line under its header (the page's actions), not an empty table.
  const storeEmpty = !isLoading && !hasNextPage && allMetrics.length === 0;
  const {
    data: catalog,
    error: catalogError,
    refetch: refetchCatalog,
    isFetching: catalogFetching,
  } = useEvaluateCatalog(namespaceId ?? "");
  const { data: sourcePages } = useListSources(namespaceId ?? "");
  // A graph namespace shows its governed-model sections even when empty; an empty one goes after the other.
  const graphWorkspace = (sourcePages?.pages ?? []).some((p) =>
    (p.items ?? []).some(
      (src) => (src.sourceSubType as string | undefined) === "RDF_SPARQL",
    ),
  );
  const graphCount = (catalog?.segments ?? []).filter(
    (g) => g.body?.sparql || g.bodyKind === "sparql",
  ).length;
  const governedFirst =
    graphCount === 0 &&
    (catalog?.metrics ?? []).some((metric) => !isSqlMetric(metric));

  // Prune the selection to rows still present so a stale count cannot linger,
  // without clearing a still-valid selection.
  React.useEffect(() => {
    setSelectedMetrics((prev) => {
      if (prev.length === 0) return prev;
      const next = prev.filter((s) =>
        allMetrics.some((m) => m.name === s.name),
      );
      return next.length === prev.length ? prev : next;
    });
  }, [allMetrics]);

  const {
    items,
    allPageItems,
    collectionProps,
    propertyFilterProps,
    paginationProps,
    filteredItemsCount,
  } = useCollection(allMetrics, {
    propertyFiltering: {
      filteringProperties,
      empty: (
        <Box textAlign="center" color="inherit">
          <b>{t("No metrics")}</b>
          <Box padding={{ bottom: "s" }} variant="p" color="inherit">
            {t(sqlEmptyAdvice)}
          </Box>
          <Button onClick={() => setImportModalVisible(true)}>
            {t("Import")}
          </Button>
        </Box>
      ),
      noMatch: (
        <Box textAlign="center" color="inherit">
          <SpaceBetween size="m">
            <b>{t("No matches")}</b>
            <Box variant="p" color="text-body-secondary">
              {t("No metrics matched the filter criteria.")}
            </Box>
          </SpaceBetween>
        </Box>
      ),
    },
    pagination: { pageSize: preferences.pageSize ?? 20 },
    sorting: {
      defaultState: { sortingColumn: { sortingComparator: byShownName } },
    },
  });

  const pagesCount = paginationProps.pagesCount ?? 1;
  React.useEffect(() => {
    if (
      paginationProps.currentPageIndex >= pagesCount &&
      hasNextPage &&
      !isFetchingNextPage
    ) {
      fetchNextPage();
    }
  }, [
    paginationProps.currentPageIndex,
    pagesCount,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  ]);

  // Filtered operations run over `allPageItems` after draining the remaining
  // server pages, never over `items` (the current client page only).
  const [pendingFilteredOp, setPendingFilteredOp] = useState<
    null | "export" | "delete"
  >(null);

  // Discard the confirmation before effects can complete its pending delete.
  if (
    !mayAuthor &&
    (bulkDeleteModalVisible || pendingFilteredOp === "delete")
  ) {
    setBulkDeleteModalVisible(false);
    if (pendingFilteredOp === "delete") setPendingFilteredOp(null);
  }

  const isDeleteMode = (value: string): value is "selected" | "filtered" =>
    value === "selected" || value === "filtered";
  const isExportFormat = (value: string): value is "osi" | "interchange" =>
    value === "osi" || value === "interchange";
  const isExportMode = (
    value: string,
  ): value is "all" | "selected" | "filtered" =>
    value === "all" || value === "selected" || value === "filtered";

  // Drain remaining server pages while a filtered operation is pending; a failed
  // page fetch cancels the pending operation and shows the error.
  React.useEffect(() => {
    if (pendingFilteredOp && hasNextPage && !isFetchingNextPage) {
      Promise.resolve(fetchNextPage()).catch((err: unknown) => {
        setPendingFilteredOp(null);
        setImportResult({
          type: "error",
          message: t(
            "Failed to load all metrics for the filtered operation: {message}",
            {
              message: err instanceof Error ? err.message : t("Unknown error"),
            },
          ),
        });
      });
    }
  }, [pendingFilteredOp, hasNextPage, isFetchingNextPage, fetchNextPage, t]);

  const filteredNamesComplete = React.useMemo(
    () =>
      allPageItems
        .map((m) => m.name)
        .filter((name): name is string => Boolean(name)),
    [allPageItems],
  );

  const openImportModal = () => {
    importMutation.reset();
    setImportModalVisible(true);
  };

  const closeImportModal = () => {
    setImportModalVisible(false);
    importMutation.reset();
  };

  // The one Import hands an OSI 1.0 file here: the OSI import, with its background job.
  const handleImportOsi = (file: File) => {
    try {
      importMutation.mutate(file, {
        onSuccess: (result) => {
          setImportModalVisible(false);

          if (result.status === "IN_PROGRESS" && result.jobId) {
            // Async — start polling
            startJobPolling(result.jobId);
            setImportResult({
              type: "success",
              message: t("Import started. Processing in the background…"),
            });
          } else {
            // Sync — completed immediately
            const parts: string[] = [];
            if (result.metricsCreated > 0)
              parts.push(
                t("{count} created", { count: result.metricsCreated }),
              );
            if (result.metricsUpdated > 0)
              parts.push(
                t("{count} updated", { count: result.metricsUpdated }),
              );
            if (result.datasetsResolved > 0)
              parts.push(
                t("{count} datasets resolved", {
                  count: result.datasetsResolved,
                }),
              );
            setImportResult({
              type: "success",
              message: t("Import successful: {result}.{warnings}", {
                result: parts.join(", "),
                warnings: result.warnings?.length
                  ? t(" Warnings: {warnings}", {
                      warnings: result.warnings.join("; "),
                    })
                  : "",
              }),
            });
          }
        },
        onError: (err) => {
          setImportResult({
            type: "error",
            message: t("Import failed: {message}", { message: err.message }),
          });
        },
      });
    } catch (err) {
      setImportResult({
        type: "error",
        message: t("Failed to read file: {message}", {
          message: err instanceof Error ? err.message : t("Unknown error"),
        }),
      });
    }
  };

  // ── Export handler ──────────────────────────────────────────────────

  const openExportModal = () => {
    // Default to a scoped mode when one is available, mirroring the
    // bulk-delete modal's preference for the more targeted option.
    if (selectedMetrics.length > 0) {
      setExportMode("selected");
    } else if (propertyFilterProps.query.tokens.length > 0) {
      setExportMode("filtered");
    } else {
      setExportMode("all");
    }
    setExportFormat(allMetrics.length > 0 ? "osi" : "interchange");
    setDownloadError(null);
    setExportModalVisible(true);
  };

  const runExport = (names: string[] | undefined) => {
    setDownloadError(null);
    exportMutation.mutate(names ? { names } : undefined, {
      onSuccess: (result) => {
        try {
          const blob = new Blob([result.content], {
            type: "application/x-yaml",
          });
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = `${namespaceId}-metrics.osi.yaml`;
          document.body.appendChild(a);
          a.click();
          document.body.removeChild(a);
          URL.revokeObjectURL(url);
          // Close only after the download succeeds.
          setExportModalVisible(false);
        } catch (err) {
          setDownloadError(
            t("Download failed: {message}", {
              message: err instanceof Error ? err.message : t("Unknown error"),
            }),
          );
        }
      },
      // exportMutation.error drives the modal's inline Alert.
    });
  };

  // One wording for a refused bulk delete, in its dialog and on the page.
  const bulkDeleteFailure = (err: Error | null): string =>
    isInUseError(err)
      ? t(
          "Nothing was deleted: other metric definitions use some of these metrics. Remove them from those definitions first.",
        )
      : t("Bulk delete failed: {message}", {
          message: err?.message ?? t("Delete failed"),
        });

  const runBulkDelete = (names: string[]) => {
    bulkDeleteMutation.mutate(
      { names },
      {
        onSuccess: (result) => {
          setBulkDeleteModalVisible(false);
          setSelectedMetrics([]);
          setImportResult({
            type: "success",
            message: t("Deleted {count} metrics.{notFound}", {
              count: result.deleted,
              notFound: result.notFound?.length
                ? t(" {count} not found.", {
                    count: result.notFound.length,
                  })
                : "",
            }),
          });
        },
        onError: (err) => {
          setImportResult({
            type: "error",
            message: bulkDeleteFailure(err),
          });
        },
      },
    );
  };

  const handleConfirmExport = () => {
    if (exportFormat === "interchange") {
      interchangeExport.run(() => setExportModalVisible(false));
      return;
    }
    if (exportMode === "all") {
      runExport(undefined);
      return;
    }
    if (exportMode === "selected") {
      const names = selectedMetrics
        .map((m) => m.name)
        .filter((name): name is string => Boolean(name));
      if (names.length === 0) {
        setDownloadError(t("No metrics selected to export."));
        return;
      }
      runExport(names);
      return;
    }
    if (hasNextPage || isFetchingNextPage) {
      setPendingFilteredOp("export");
      return;
    }
    if (filteredNamesComplete.length === 0) {
      setDownloadError(t("No metrics match the current filter to export."));
      return;
    }
    runExport(filteredNamesComplete);
  };

  // Execute a pending filtered operation once every server page is loaded.
  // Runs render-driven (not inside the confirm handler) so the names are
  // derived from the complete, fresh `allPageItems` — an async handler would
  // capture a stale closure from before the drain.
  React.useEffect(() => {
    if (!pendingFilteredOp || hasNextPage || isFetchingNextPage) return;
    const op = pendingFilteredOp;
    setPendingFilteredOp(null);
    // If the infinite query errored during the drain, the loaded set may be
    // incomplete — cancel rather than run a partial export/delete.
    if (error) {
      setImportResult({
        type: "error",
        message: t(
          "Cancelled filtered {operation}: the metric list failed to load completely ({message}).",
          { operation: op, message: error.message },
        ),
      });
      return;
    }
    if (op === "export") {
      if (filteredNamesComplete.length === 0) {
        setDownloadError(t("No metrics match the current filter to export."));
        return;
      }
      runExport(filteredNamesComplete);
    } else {
      runBulkDelete(filteredNamesComplete);
    }
    // runExport/runBulkDelete are intentionally omitted from the deps:
    // they are recreated per render but stable in behavior, and the
    // `pendingFilteredOp` guard makes extra invocations impossible.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    pendingFilteredOp,
    hasNextPage,
    isFetchingNextPage,
    error,
    filteredNamesComplete,
  ]);

  const filterText = describeFilter(
    propertyFilterProps.query.tokens,
    filteringProperties,
    t,
    propertyFilterProps.query.operation,
  );
  const oneMatching = filteredItemsCount === 1 && !hasNextPage;
  const matchingCount = `${filteredItemsCount ?? 0}${hasNextPage ? "+" : ""}`;
  const oneSelected = selectedMetrics.length === 1;

  const storeHeader = (
    <Header
      variant="h1"
      counter={`(${allMetrics.length}${hasNextPage ? "+" : ""})`}
      description={t(
        "SQL metrics: each one a SELECT over a source table, built in Aggregation, written as raw SQL, or parameterized.",
      )}
      actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button
            iconName="refresh"
            ariaLabel={t("Refresh")}
            loading={isFetching || catalogFetching}
            onClick={() => {
              void refetch();
              void refetchCatalog();
            }}
          />
          {mayAuthor && (
            <Button
              disabled={selectedMetrics.length === 0}
              onClick={() => setBulkDeleteModalVisible(true)}
            >
              {selectedMetrics.length > 0
                ? t("Delete {count} selected", {
                    count: selectedMetrics.length,
                  })
                : t("Delete")}
            </Button>
          )}
          {mayAuthor && (
            <Button iconName="upload" onClick={openImportModal}>
              {t("Import")}
            </Button>
          )}
          <Button
            iconName="download"
            onClick={openExportModal}
            loading={exportMutation.isPending || interchangeExport.isPending}
          >
            {t("Export")}
          </Button>
          {mayAuthor && (
            <Button
              variant="primary"
              onClick={() =>
                navigate(`/namespaces/${namespaceId}/metrics/create`)
              }
            >
              {t("Create metric")}
            </Button>
          )}
        </SpaceBetween>
      }
    >
      {t("SQL metrics")}
    </Header>
  );

  // A deleted namespace still answers an empty metric list, so its own read decides.
  if (namespaceError)
    return (
      <Box textAlign="center" padding="xxl">
        {isNotFoundError(namespaceError) ? (
          <StatusIndicator type="warning">
            {t("Namespace not found")}
          </StatusIndicator>
        ) : (
          <StatusIndicator type="error">
            {t("Failed to load namespace: {message}", {
              message: namespaceError.message,
            })}
          </StatusIndicator>
        )}
      </Box>
    );

  return (
    <SpaceBetween size="l">
      {importResult && (
        <Alert
          type={importResult.type}
          dismissible
          onDismiss={() => setImportResult(null)}
        >
          {importResult.message}
        </Alert>
      )}

      {graphWorkspace && catalogError && (
        <Alert type="error" data-testid="metric-catalog-error">
          {t(
            "The graph metrics could not be read: {message}. Only the SQL metrics are listed.",
            { message: catalogError.message },
          )}
        </Alert>
      )}

      {error && !queryErrorDismissed && (
        <Alert
          type="error"
          dismissible
          onDismiss={() => setQueryErrorDismissed(true)}
        >
          {t("Failed to load metrics: {message}", {
            message: error.message,
          })}
        </Alert>
      )}

      {importJob && importJob.status === "IN_PROGRESS" && (
        <Alert type="info" header={t("Import in progress")}>
          {t(
            "Processing metrics: {processed}/{total} ({created} created, {updated} updated). This page will update automatically.",
            {
              processed: importJob.metricsProcessed,
              total: importJob.metricsTotal,
              created: importJob.metricsCreated,
              updated: importJob.metricsUpdated,
            },
          )}
        </Alert>
      )}

      {importJob && importJob.status === "COMPLETED" && activeJobId && (
        <Alert type="success" dismissible onDismiss={() => clearActiveJob()}>
          {t("Import complete: {created} created, {updated} updated.", {
            created: importJob.metricsCreated,
            updated: importJob.metricsUpdated,
          })}
          {importJob.warnings &&
            importJob.warnings.length > 0 &&
            t(" Warnings: {warnings}", {
              warnings: importJob.warnings.join("; "),
            })}
        </Alert>
      )}

      {importJob && importJob.status === "FAILED" && activeJobId && (
        <Alert type="error" dismissible onDismiss={() => clearActiveJob()}>
          {t("Import failed after processing {processed}/{total} metrics.", {
            processed: importJob.metricsProcessed,
            total: importJob.metricsTotal,
          })}
          {importJob.errors &&
            importJob.errors.length > 0 &&
            t(" Errors: {errors}", {
              errors: importJob.errors.slice(0, 5).join("; "),
            })}
        </Alert>
      )}

      {storeEmpty ? (
        <Container header={storeHeader}>
          <SpaceBetween direction="horizontal" size="s" alignItems="center">
            <Box color="text-body-secondary">{t(sqlEmptyAdvice)}</Box>
            {mayAuthor && (
              <Button onClick={() => setImportModalVisible(true)}>
                {t("Import")}
              </Button>
            )}
          </SpaceBetween>
        </Container>
      ) : (
        <Table
          {...collectionProps}
          loading={isLoading}
          loadingText={t("Loading metrics")}
          items={items}
          selectionType="multi"
          selectedItems={selectedMetrics}
          onSelectionChange={({ detail }) =>
            setSelectedMetrics(detail.selectedItems)
          }
          trackBy="name"
          resizableColumns
          stickyHeader
          wrapLines={preferences.wrapLines}
          stripedRows={preferences.stripedRows}
          contentDensity={preferences.contentDensity}
          columnDisplay={preferences.contentDisplay}
          columnDefinitions={[
            {
              id: "name",
              header: t("Name"),
              // The display label, when the metric has one, with the name it is
              // addressed by underneath.
              cell: (item: MetricDefinition) => (
                <>
                  <Link
                    href={`/namespaces/${namespaceId}/metrics/${item.name}`}
                    onFollow={(e) => {
                      e.preventDefault();
                      navigate(
                        `/namespaces/${namespaceId}/metrics/${item.name}`,
                      );
                    }}
                  >
                    {item.label || item.name}
                  </Link>
                  {item.label && (
                    <Box
                      variant="small"
                      display="block"
                      color="text-body-secondary"
                    >
                      {item.name}
                    </Box>
                  )}
                </>
              ),
              sortingComparator: byShownName,
              minWidth: 180,
            },
            {
              id: "description",
              header: t("Description"),
              cell: (item: MetricDefinition) => item.description,
            },
            {
              id: "dataSourceId",
              header: t("Data source"),
              cell: (item: MetricDefinition) =>
                item.dataSourceId
                  ? (sourceNameById.get(item.dataSourceId) ?? item.dataSourceId)
                  : "—",
            },
            {
              id: "sourceTable",
              header: t("Table"),
              cell: (item: MetricDefinition) => item.sourceTable,
            },
            {
              id: "dialects",
              header: t("Dialects"),
              cell: (item: MetricDefinition) =>
                (item.expression?.dialects ?? [])
                  .map((d: { dialect?: string }) => d.dialect ?? "")
                  .join(", "),
            },
            {
              id: "defaultTimeGrain",
              header: t("Time grain"),
              cell: (item: MetricDefinition) => item.defaultTimeGrain ?? "—",
              sortingField: "defaultTimeGrain",
            },
            {
              id: "unit",
              header: t("Unit"),
              cell: (item: MetricDefinition) => item.unit ?? "—",
            },
            {
              id: "definedBy",
              header: t("Defined by"),
              cell: (item: MetricDefinition) => item.definedBy ?? "—",
              sortingField: "definedBy",
            },
          ]}
          header={storeHeader}
          filter={
            <PropertyFilter
              {...propertyFilterProps}
              filteringAriaLabel={t("Filter metrics")}
              filteringPlaceholder={t("Find metrics")}
              i18nStrings={{
                // App copy the Cloudscape bundle does not carry (the free-text
                // token offer); everything else comes from the I18nProvider.
                enteredTextLabel: (text) =>
                  t('Use: "{value}"', { value: text }),
              }}
              countText={t("{count} matches", {
                count: filteredItemsCount ?? 0,
              })}
              expandToViewport
            />
          }
          pagination={<Pagination {...paginationProps} openEnd={hasNextPage} />}
          preferences={
            <CollectionPreferences
              title={t("Preferences")}
              confirmLabel={t("Confirm")}
              cancelLabel={t("Cancel")}
              preferences={preferences}
              onConfirm={({ detail }) => setPreferences(detail)}
              pageSizePreference={{
                title: t("Page size"),
                options: pageSizeOptions,
              }}
              wrapLinesPreference={{
                label: t("Wrap lines"),
                description: t("Wrap long text to multiple lines."),
              }}
              stripedRowsPreference={{
                label: t("Striped rows"),
                description: t("Alternate row background."),
              }}
              contentDensityPreference={{
                label: t("Density"),
                description: t("Use compact density for scanning."),
              }}
              contentDisplayPreference={{
                title: t("Column preferences"),
                description: t("Customize column visibility and order."),
                options: COLUMNS.map((c) => ({
                  id: c.id,
                  label: t(c.label),
                  alwaysVisible: c.alwaysVisible,
                })),
              }}
            />
          }
        />
      )}

      {governedFirst ? (
        <>
          <GovernedMetricsSection
            namespaceId={namespaceId ?? ""}
            showEmpty={graphWorkspace}
          />
          <GraphMetricsSection
            namespaceId={namespaceId ?? ""}
            showEmpty={graphWorkspace}
          />
        </>
      ) : (
        <>
          <GraphMetricsSection
            namespaceId={namespaceId ?? ""}
            showEmpty={graphWorkspace}
          />
          <GovernedMetricsSection
            namespaceId={namespaceId ?? ""}
            showEmpty={graphWorkspace}
          />
        </>
      )}

      {bulkDeleteModalVisible && mayAuthor && (
        <Modal
          visible
          onDismiss={() => {
            // Closing the modal is a cancel — a filtered delete pending on the
            // page drain must NOT execute after the user dismissed it.
            setBulkDeleteModalVisible(false);
            setPendingFilteredOp(null);
          }}
          header={t("Delete metrics")}
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="link"
                  onClick={() => {
                    setBulkDeleteModalVisible(false);
                    setPendingFilteredOp(null);
                  }}
                >
                  {t("Cancel")}
                </Button>
                <Button
                  variant="primary"
                  onClick={() => {
                    if (deleteMode === "filtered") {
                      if (hasNextPage || isFetchingNextPage) {
                        setPendingFilteredOp("delete");
                        return;
                      }
                      runBulkDelete(filteredNamesComplete);
                      return;
                    }
                    runBulkDelete(
                      selectedMetrics
                        .map((m) => m.name)
                        .filter((name): name is string => Boolean(name)),
                    );
                  }}
                  loading={
                    bulkDeleteMutation.isPending ||
                    pendingFilteredOp === "delete"
                  }
                >
                  {t("Delete")}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {propertyFilterProps.query.tokens.length > 0 &&
            selectedMetrics.length > 0 ? (
              <RadioGroup
                value={deleteMode}
                onChange={({ detail }) => {
                  if (isDeleteMode(detail.value)) setDeleteMode(detail.value);
                }}
                items={[
                  {
                    value: "selected",
                    label: oneSelected
                      ? t("Delete 1 selected metric")
                      : t("Delete {count} selected metrics", {
                          count: selectedMetrics.length,
                        }),
                  },
                  {
                    value: "filtered",
                    label: oneMatching
                      ? t("Delete the 1 metric matching: {filter}", {
                          filter: filterText,
                        })
                      : t("Delete all {count} metrics matching: {filter}", {
                          count: matchingCount,
                          filter: filterText,
                        }),
                  },
                ]}
              />
            ) : (
              <Box>
                {oneSelected
                  ? t(
                      "Permanently delete 1 selected metric? This action cannot be undone.",
                    )
                  : t(
                      "Permanently delete {count} selected metrics? This action cannot be undone.",
                      { count: selectedMetrics.length },
                    )}
              </Box>
            )}
            {propertyFilterProps.query.tokens.length > 0 &&
              selectedMetrics.length > 0 && (
                <Box color="text-body-secondary">
                  {t("This action cannot be undone.")}
                </Box>
              )}
            {bulkDeleteMutation.isError && (
              <Alert type="error">
                {bulkDeleteFailure(bulkDeleteMutation.error)}
              </Alert>
            )}
          </SpaceBetween>
        </Modal>
      )}

      <Modal
        visible={exportModalVisible}
        onDismiss={() => {
          // Closing the modal is a cancel — a filtered export pending on the
          // page drain must NOT execute after the user dismissed it.
          setExportModalVisible(false);
          setPendingFilteredOp(null);
        }}
        header={t("Export metrics")}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button
                variant="link"
                onClick={() => {
                  setExportModalVisible(false);
                  setPendingFilteredOp(null);
                }}
              >
                {t("Cancel")}
              </Button>
              <Button
                variant="primary"
                onClick={handleConfirmExport}
                loading={
                  exportMutation.isPending ||
                  interchangeExport.isPending ||
                  pendingFilteredOp === "export"
                }
              >
                {t("Export")}
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="m">
          <RadioGroup
            ariaLabel={t("Format")}
            value={exportFormat}
            onChange={({ detail }) => {
              if (isExportFormat(detail.value)) setExportFormat(detail.value);
            }}
            items={[
              {
                value: "osi",
                label: t("OSI 1.0 (YAML)"),
                description: t("The metrics you choose below."),
                disabled: allMetrics.length === 0,
              },
              {
                value: "interchange",
                label: t("All metric definitions (JSON)"),
                description: t(
                  "SQL metrics are exported in Ossie 0.2 format and graph metrics in COA-native format. You get one file for each kind this namespace holds.",
                ),
              },
            ]}
          />

          {exportFormat === "osi" && (
            <RadioGroup
              value={exportMode}
              onChange={({ detail }) => {
                if (isExportMode(detail.value)) setExportMode(detail.value);
              }}
              items={[
                {
                  value: "all",
                  label: t("Export all {count} metrics in this namespace", {
                    count: allMetrics.length,
                  }),
                },
                {
                  value: "selected",
                  label: oneSelected
                    ? t("Export 1 selected metric")
                    : t("Export {count} selected metrics", {
                        count: selectedMetrics.length,
                      }),
                  disabled: selectedMetrics.length === 0,
                },
                {
                  value: "filtered",
                  label:
                    propertyFilterProps.query.tokens.length > 0
                      ? oneMatching
                        ? t("Export the 1 metric matching: {filter}", {
                            filter: filterText,
                          })
                        : t("Export all {count} metrics matching: {filter}", {
                            count: matchingCount,
                            filter: filterText,
                          })
                      : t("Export filtered metrics (no filter applied)"),
                  disabled: propertyFilterProps.query.tokens.length === 0,
                },
              ]}
            />
          )}
          {exportMutation.isError &&
            (isForbiddenError(exportMutation.error) ? (
              // Export carries source schema, so a schema-blind role is
              // denied it by design: a neutral notice, not an error.
              <Alert type="info" data-testid="export-osi-no-schema-access">
                {t(
                  "Your role doesn't include access to source schemas, so metrics can't be exported.",
                )}
              </Alert>
            ) : (
              <Alert type="error">
                {exportMutation.error?.message ?? t("Export failed")}
              </Alert>
            ))}
          {downloadError && <Alert type="error">{downloadError}</Alert>}
        </SpaceBetween>
      </Modal>

      {/* Mounted only while open: it reads the workspace's sources, and each opening starts empty. */}
      {importModalVisible && (
        <MetricImportModal
          namespaceId={namespaceId ?? ""}
          visible={importModalVisible}
          onDismiss={closeImportModal}
          onResult={setImportResult}
          onImportOsi={handleImportOsi}
          osiPending={importMutation.isPending}
          osiError={
            importMutation.isError
              ? (importMutation.error?.message ?? t("Import failed"))
              : undefined
          }
        />
      )}
    </SpaceBetween>
  );
};
