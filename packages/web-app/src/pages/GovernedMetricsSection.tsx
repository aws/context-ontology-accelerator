// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Box from "@cloudscape-design/components/box";
import Header from "@cloudscape-design/components/header";
import Table from "@cloudscape-design/components/table";
import {
  useEvaluateCatalog,
  type EvaluateMetricInfo,
} from "../api-hooks/use-evaluate-metrics";
import { useListSources } from "../api-hooks/use-list-sources";
import { GovernedDeleteModal } from "./GovernedDeleteModal";
import { useMayAuthor } from "@api-hooks/use-authoring-access";
import { useAppI18n } from "../i18n/LocaleProvider";
import { isSqlMetric, isSparqlMetric } from "@utils/metric-kind";

/**
 * Aggregate measures over relational or graph datasets, from the caller's evaluate catalog; SQL statements and
 * fragments are listed in the SQL table instead. A metric is deleted by name (DeleteMetric with `?view=models`).
 */
export const GovernedMetricsSection: React.FC<{
  namespaceId: string;
  /** Show an empty section as its header and one line (the metrics page of a graph namespace). */
  showEmpty?: boolean;
}> = ({ namespaceId, showEmpty = false }) => {
  const { t } = useAppI18n();
  const { data: catalog, isLoading, error } = useEvaluateCatalog(namespaceId);
  // The page's own all-sources query (useSourceNameById's), every page of it: no second read.
  const { data: sources } = useListSources(namespaceId);
  const graphWorkspace = (sources?.pages ?? []).some((p) =>
    (p.items ?? []).some(
      (s) => (s.sourceSubType as string | undefined) === "RDF_SPARQL",
    ),
  );
  const mayAuthor = useMayAuthor(namespaceId, "manageMetric");
  const [choice, setChoice] = useState<{
    namespaceId: string;
    id: string;
    name: string;
  } | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [deleted, setDeleted] = useState<string | null>(null);
  const metrics = (catalog?.metrics ?? []).filter(
    (metric) => !isSqlMetric(metric),
  );
  const visible = graphWorkspace && !error;
  const selected =
    visible && mayAuthor && choice?.namespaceId === namespaceId
      ? metrics.find(
          (row) => row.metricId === choice.id && row.name === choice.name,
        )
      : undefined;
  useEffect(() => {
    if (choice && !selected) {
      setChoice(null);
      setConfirming(false);
    }
  }, [choice, selected]);
  if (!visible) return null;
  const empty = metrics.length === 0;
  if (empty && !deleted && (!showEmpty || isLoading)) return null;
  const header = (
    <Header
      counter={`(${metrics.length})`}
      description={t(
        "Aggregate metrics: COUNT, SUM, AVG, MIN or MAX over a dataset field, optionally filtered by a segment. Evaluate them on the Evaluate page.",
      )}
      actions={
        (!empty || !!deleted) &&
        mayAuthor && (
          <Button disabled={!selected} onClick={() => setConfirming(true)}>
            {t("Delete metric")}
          </Button>
        )
      }
    >
      {t("Aggregate metrics")}
    </Header>
  );
  if (empty && !deleted)
    return (
      <Container header={header}>
        <Box color="text-body-secondary">
          {t("No aggregate metrics in this namespace yet.")}
        </Box>
      </Container>
    );
  return (
    <>
      {deleted && (
        <Alert type="success" dismissible onDismiss={() => setDeleted(null)}>
          {t("Metric “{name}” deleted.", { name: deleted })}
        </Alert>
      )}
      {confirming && selected && (
        <GovernedDeleteModal
          namespaceId={namespaceId}
          kind="metric"
          id={selected.name}
          name={selected.name}
          onClose={() => setConfirming(false)}
          onDeleted={(name) => {
            setConfirming(false);
            setChoice(null);
            setDeleted(name);
          }}
        />
      )}
      <Table<EvaluateMetricInfo>
        header={header}
        loading={isLoading}
        items={metrics}
        trackBy="metricId"
        selectionType={mayAuthor ? "single" : undefined}
        selectedItems={selected ? [selected] : []}
        onSelectionChange={({ detail }) => {
          const row = detail.selectedItems[0];
          setConfirming(false);
          setChoice(
            row ? { namespaceId, id: row.metricId, name: row.name } : null,
          );
        }}
        ariaLabels={{
          tableLabel: t("Aggregate metrics"),
          selectionGroupLabel: t("Aggregate metric selection"),
          itemSelectionLabel: (_, m) => t("Select {name}", { name: m.name }),
        }}
        columnDefinitions={[
          { id: "name", header: t("Name"), cell: (m) => m.name },
          {
            id: "kind",
            header: t("Kind"),
            cell: (m) =>
              m.measure?.agg ?? (isSparqlMetric(m) ? t("SPARQL query") : "—"),
          },
          {
            id: "dataset",
            header: t("Dataset"),
            cell: (m) => m.dataset ?? "—",
          },
          {
            id: "description",
            header: t("Description"),
            cell: (m) => m.description ?? "—",
          },
        ]}
      />
    </>
  );
};
