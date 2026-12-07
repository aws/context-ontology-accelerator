// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import Alert from "@cloudscape-design/components/alert";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Box from "@cloudscape-design/components/box";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Table from "@cloudscape-design/components/table";
import {
  useEvaluateCatalog,
  type EvaluateSegmentInfo,
} from "../api-hooks/use-evaluate-metrics";
import { GovernedDeleteModal } from "./GovernedDeleteModal";
import { useMayAuthor } from "@api-hooks/use-authoring-access";
import { useAppI18n } from "../i18n/LocaleProvider";

/** The namespace's graph (SPARQL) metrics: its governed segments with a SPARQL body, from the evaluate catalog.
 *  One at a time, a graph metric can be deleted (DeleteSegment). */
export const GraphMetricsSection: React.FC<{
  namespaceId: string;
  /** Show an empty section as its header and one line (the metrics page of a graph namespace). */
  showEmpty?: boolean;
}> = ({ namespaceId, showEmpty = false }) => {
  const { t } = useAppI18n();
  const { data: catalog, isLoading, error } = useEvaluateCatalog(namespaceId);
  const navigate = useNavigate();
  const mayAuthor = useMayAuthor(namespaceId, "manageMetric");
  const [choice, setChoice] = useState<{
    namespaceId: string;
    id: string;
    name: string;
  } | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [deleted, setDeleted] = useState<string | null>(null);
  // A graph segment whose body the server withheld for this role still lists, marked hidden.
  const graph = (catalog?.segments ?? []).filter(
    (s) => s.body?.sparql || s.bodyKind === "sparql",
  );
  const withheld = graph.some((s) => s.bodyKind === "sparql");
  const visible = !error;
  const selected =
    visible && mayAuthor && choice?.namespaceId === namespaceId
      ? graph.find(
          (row) => row.segmentId === choice.id && row.name === choice.name,
        )
      : undefined;
  useEffect(() => {
    if (choice && !selected) {
      setChoice(null);
      setConfirming(false);
    }
  }, [choice, selected]);
  if (!visible) return null;
  const empty = graph.length === 0;
  if (empty && !deleted && (!showEmpty || isLoading)) return null;
  const header = (
    <Header
      counter={`(${graph.length})`}
      actions={
        (!empty || !!deleted) &&
        mayAuthor && (
          <Button disabled={!selected} onClick={() => setConfirming(true)}>
            {t("Delete graph metric")}
          </Button>
        )
      }
      description={t(
        "Graph metrics: each one counts the members of an entity's class that match conditions in the graph (SPARQL). Open one to read or edit it; evaluate it on the Evaluate page.",
      )}
    >
      {t("Graph metrics")}
    </Header>
  );
  if (empty && !deleted)
    return (
      <Container header={header}>
        <Box color="text-body-secondary">
          {t("No graph metrics in this namespace yet.")}
        </Box>
      </Container>
    );
  const entityName = new Map(
    (catalog?.entities ?? []).map((e) => [e.entityId, e.name]),
  );
  const entityOf = (s: EvaluateSegmentInfo) =>
    entityName.get(s.scope.entityId ?? "") ??
    s.scope.entityId ??
    s.scope.dataset ??
    "";
  return (
    <>
      {withheld && (
        <Alert type="info" data-testid="graph-metric-definitions-withheld">
          {t(
            "Graph metric definitions are hidden for your role: you can see their names and parameters, not their queries.",
          )}
        </Alert>
      )}
      {deleted && (
        <Alert type="success" dismissible onDismiss={() => setDeleted(null)}>
          {t("Graph metric “{name}” deleted.", { name: deleted })}
        </Alert>
      )}
      {confirming && selected && (
        <GovernedDeleteModal
          namespaceId={namespaceId}
          kind="segment"
          id={selected.segmentId}
          name={selected.name}
          onClose={() => setConfirming(false)}
          onDeleted={(name) => {
            setConfirming(false);
            setChoice(null);
            setDeleted(name);
          }}
        />
      )}
      <Table<EvaluateSegmentInfo>
        header={header}
        loading={isLoading}
        items={graph}
        trackBy="segmentId"
        selectionType={mayAuthor ? "single" : undefined}
        selectedItems={selected ? [selected] : []}
        onSelectionChange={({ detail }) => {
          const row = detail.selectedItems[0];
          setConfirming(false);
          setChoice(
            row ? { namespaceId, id: row.segmentId, name: row.name } : null,
          );
        }}
        ariaLabels={{
          tableLabel: t("Graph metrics"),
          selectionGroupLabel: t("Graph metric selection"),
          itemSelectionLabel: (_, s) => t("Select {name}", { name: s.name }),
        }}
        columnDefinitions={[
          {
            id: "name",
            header: t("Name"),
            isRowHeader: true,
            cell: (s) => {
              const href = `/namespaces/${namespaceId}/graph-metrics/${encodeURIComponent(s.segmentId)}`;
              return (
                <Link
                  href={href}
                  onFollow={(event) => {
                    event.preventDefault();
                    navigate(href);
                  }}
                >
                  {s.name}
                </Link>
              );
            },
          },
          { id: "entity", header: t("Entity"), cell: entityOf },
          {
            id: "parameters",
            header: t("Parameters"),
            cell: (s) => (s.parameters ?? []).map((p) => p.name).join(", "),
          },
        ]}
      />
    </>
  );
};
