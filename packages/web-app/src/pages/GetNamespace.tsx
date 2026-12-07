// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Namespace detail page — displays summary info plus Data Sources, Ontologies,
 * and Metrics for a single namespace. Permissions (roles + members) live on a
 * dedicated page at /namespaces/:namespaceId/permissions.
 *
 * Route: /namespaces/:namespaceId
 */
import React, { useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import Popover from "@cloudscape-design/components/popover";
import Alert from "@cloudscape-design/components/alert";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Tabs from "@cloudscape-design/components/tabs";
import Textarea from "@cloudscape-design/components/textarea";
import type { TableProps } from "@cloudscape-design/components/table";
import { useGetNamespace } from "@api-hooks/use-get-namespace";
import { useUpdateNamespace } from "@api-hooks/use-update-namespace";
import { useSourceNames } from "@api-hooks/use-source-name-by-id";
import { useListSources } from "@api-hooks/use-list-sources";
import { useListMetrics } from "@api-hooks/use-metrics";
import { useMayAuthor } from "@api-hooks/use-authoring-access";
import { useEvaluateCatalog } from "@api-hooks/use-evaluate-metrics";
import { isSqlMetric, isSparqlMetric } from "@utils/metric-kind";
import type { SourceSummary } from "@coa/control-plane-client";
import {
  NamespaceStatus,
  SourceStatus,
  SourceType,
  VkgHealthStatus,
} from "@coa/control-plane-client";
import { useApiClient } from "@components/ApiClientProvider";
import { isForbiddenError, localizeNamespaceLanguage } from "@utils";
import {
  localizeNamespaceStatus,
  localizeVkgHealth,
} from "@utils/namespace-status";
import { localizeOntologyType } from "@utils/ontology-display";
import { NoSchemaAccess } from "@components/SchemaAccessGate";
import { listOntologies } from "../services/ontology-engine";
import type { OntologyRecord } from "../services/ontology-engine";
import { useAppI18n } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";

/** Formats an ISO timestamp into a localized short date+time string, or "—" if absent. */
function formatDate(iso: string | undefined, locale: string): string {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleDateString(locale, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

/**
 * Human-readable meaning of each VKG health status, surfaced as a tooltip on
 * the namespace detail page. Mirrors the VkgHealthStatus enum docs in
 * models/src/main/smithy/namespace.smithy.
 */
const VKG_HEALTH_DESCRIPTIONS: Record<VkgHealthStatus, AppMessage> = {
  [VkgHealthStatus.HEALTHY]:
    "The VKG translation service is running and able to translate queries.",
  [VkgHealthStatus.DEGRADED]:
    "A VKG task is running but its health check is failing, so it cannot translate queries (for example, the published mapping could not be loaded). Queries will fail — check the container's health status.",
  [VkgHealthStatus.UNAVAILABLE]:
    "The VKG service exists but is not serving — queries will fail.",
  [VkgHealthStatus.PROVISIONING]:
    "The VKG service is starting up (deployment in progress) and is expected to become healthy shortly.",
  [VkgHealthStatus.UNKNOWN]:
    "No VKG service is deployed yet for this namespace, or its state could not be determined.",
};

export const GetNamespace: React.FC = () => {
  const navigate = useNavigate();
  const { locale, t } = useAppI18n();
  const { namespaceId } = useParams<{ namespaceId: string }>();
  const { data, isLoading, error } = useGetNamespace(namespaceId ?? "");
  const [editVisible, setEditVisible] = useState(false);
  const mayEdit = useMayAuthor(namespaceId ?? "", "manageNamespace");

  const nsName =
    data?.namespace?.displayName ?? data?.namespace?.name ?? namespaceId ?? "";
  useBreadcrumbTrail([
    { text: t("Namespaces"), href: "/namespaces" },
    { text: nsName },
    ...(editVisible ? [{ text: t("Edit") }] : []),
  ]);

  if (isLoading) {
    return (
      <Box textAlign="center" padding="xxl">
        <Spinner size="large" />
      </Box>
    );
  }

  if (error) {
    return (
      <Box textAlign="center" padding="xxl">
        <StatusIndicator type="error">
          {t("Failed to load namespace: {message}", {
            message: error.message,
          })}
        </StatusIndicator>
      </Box>
    );
  }

  const ns = data?.namespace;
  if (!ns)
    return (
      <Box textAlign="center" padding="xxl">
        <StatusIndicator type="warning">
          {t("Namespace not found")}
        </StatusIndicator>
      </Box>
    );

  return (
    <SpaceBetween size="l">
      <Header
        variant="h1"
        actions={
          <SpaceBetween direction="horizontal" size="xs">
            {mayEdit && (
              <Button onClick={() => setEditVisible(true)}>{t("Edit")}</Button>
            )}
            <Button
              iconName="lock-private"
              onClick={() => navigate(`/namespaces/${namespaceId}/permissions`)}
            >
              {t("Permissions")}
            </Button>
          </SpaceBetween>
        }
      >
        {ns.displayName ?? ns.name}
      </Header>

      <Container header={<Header variant="h2">{t("Summary")}</Header>}>
        <KeyValuePairs
          columns={3}
          items={[
            { label: t("Namespace ID"), value: ns.namespaceId },
            { label: t("Name"), value: ns.name },
            { label: t("Owner"), value: ns.owner },
            {
              label: t("Language"),
              info: (
                <Popover
                  dismissButton={false}
                  position="top"
                  triggerType="text"
                  header={t("Namespace language")}
                  content={t(
                    "Set when the namespace was created and cannot be changed.",
                  )}
                >
                  {t("Info")}
                </Popover>
              ),
              value: localizeNamespaceLanguage(ns.language, t),
            },
            {
              label: t("Status"),
              value: (
                <StatusIndicator
                  type={
                    ns.status === NamespaceStatus.ACTIVE
                      ? "success"
                      : ns.status === NamespaceStatus.DELETE_FAILED ||
                          ns.status === NamespaceStatus.DELETED
                        ? "error"
                        : ns.status === NamespaceStatus.DELETING
                          ? "in-progress"
                          : "stopped"
                  }
                >
                  {localizeNamespaceStatus(ns.status, t)}
                </StatusIndicator>
              ),
            },
            {
              label: t("VKG health"),
              value: (() => {
                const vkgHealth = ns.vkgHealth ?? VkgHealthStatus.UNKNOWN;
                const vkgHealthContent =
                  ns.vkgHealthReason ?? t(VKG_HEALTH_DESCRIPTIONS[vkgHealth]);
                return (
                  <Popover
                    dismissButton={false}
                    position="top"
                    triggerType="text"
                    header={t("VKG health")}
                    content={vkgHealthContent}
                  >
                    <StatusIndicator
                      type={
                        vkgHealth === VkgHealthStatus.HEALTHY
                          ? "success"
                          : vkgHealth === VkgHealthStatus.UNAVAILABLE ||
                              vkgHealth === VkgHealthStatus.DEGRADED
                            ? "error"
                            : vkgHealth === VkgHealthStatus.PROVISIONING
                              ? "in-progress"
                              : "stopped"
                      }
                    >
                      {localizeVkgHealth(vkgHealth, t)}
                    </StatusIndicator>
                  </Popover>
                );
              })(),
            },
            {
              label: t("Sources"),
              value: String(ns.sourceCount ?? 0),
            },
            { label: t("Created"), value: formatDate(ns.createdAt, locale) },
            {
              label: t("Updated"),
              value: formatDate(ns.updatedAt, locale),
            },
            {
              label: t("Description"),
              value: ns.description ?? "—",
            },
          ]}
        />
      </Container>

      <NamespaceTabs namespaceId={namespaceId ?? ""} />

      <EditNamespaceModal
        namespaceId={namespaceId ?? ""}
        displayName={ns.displayName ?? ""}
        description={ns.description ?? ""}
        visible={editVisible}
        onDismiss={() => setEditVisible(false)}
      />
    </SpaceBetween>
  );
};

const NamespaceTabs: React.FC<{ namespaceId: string }> = ({ namespaceId }) => {
  const { t } = useAppI18n();
  return (
    <Tabs
      tabs={[
        {
          id: "sources",
          label: t("Sources"),
          content: <SourcesTab namespaceId={namespaceId} />,
        },
        {
          id: "ontologies",
          label: t("Ontologies"),
          content: <OntologiesTab namespaceId={namespaceId} />,
        },
        {
          id: "metrics",
          label: t("Metrics"),
          content: <MetricsTab namespaceId={namespaceId} />,
        },
      ]}
    />
  );
};

const SourcesTab: React.FC<{ namespaceId: string }> = ({ namespaceId }) => {
  const navigate = useNavigate();
  const { t } = useAppI18n();
  const { data, isLoading, error, refetch, isFetching } =
    useListSources(namespaceId);

  const sources: SourceSummary[] = useMemo(
    () => data?.pages.flatMap((p) => p.items ?? []) ?? [],
    [data],
  );

  const columns: TableProps.ColumnDefinition<SourceSummary>[] = [
    {
      id: "name",
      header: t("Source name"),
      isRowHeader: true,
      cell: (item) => (
        <Link
          href={`/namespaces/${namespaceId}/sources/${item.sourceId}`}
          onFollow={(e) => {
            e.preventDefault();
            navigate(`/namespaces/${namespaceId}/sources/${item.sourceId}`);
          }}
        >
          {item.name}
        </Link>
      ),
    },
    {
      id: "type",
      header: t("Type"),
      cell: (item) =>
        item.sourceType === SourceType.DATABASE
          ? t("Database")
          : t("Documents"),
    },
    {
      id: "status",
      header: t("Status"),
      cell: (item) => (
        <StatusIndicator
          type={item.status === SourceStatus.APPROVED ? "success" : "info"}
        >
          {item.status}
        </StatusIndicator>
      ),
    },
    {
      id: "tables",
      header: t("Tables"),
      cell: (item) =>
        item.sourceType === SourceType.DATABASE
          ? (item.tablesDiscovered ?? 0)
          : "—",
    },
  ];

  return (
    <Table<SourceSummary>
      variant="container"
      items={sources}
      trackBy="sourceId"
      loading={isLoading}
      loadingText={t("Loading sources…")}
      columnDefinitions={columns}
      header={
        <Header
          variant="h2"
          counter={`(${sources.length})`}
          actions={
            <Button
              iconName="refresh"
              loading={isFetching}
              onClick={() => refetch()}
            >
              {t("Refresh")}
            </Button>
          }
        >
          {t("Sources")}
        </Header>
      }
      empty={
        isForbiddenError(error) ? (
          <NoSchemaAccess kind="source" />
        ) : error ? (
          <StatusIndicator type="error">
            {t("Failed to load sources: {message}", {
              message: error.message,
            })}
          </StatusIndicator>
        ) : (
          <Box textAlign="center" color="text-body-secondary">
            {t("No sources in this namespace.")}
          </Box>
        )
      }
    />
  );
};

const OntologiesTab: React.FC<{ namespaceId: string }> = ({ namespaceId }) => {
  const navigate = useNavigate();
  const { locale, t } = useAppI18n();
  const apiClient = useApiClient();
  const [items, setItems] = useState<OntologyRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [forbidden, setForbidden] = useState(false);

  const fetchOntologies = React.useCallback(() => {
    if (!namespaceId) return;
    setLoading(true);
    setError(null);
    setForbidden(false);
    listOntologies(apiClient, namespaceId)
      .then((res) => {
        setItems(res);
      })
      .catch((e: unknown) => {
        if (isForbiddenError(e)) {
          setForbidden(true);
          return;
        }
        setError(
          e instanceof Error ? e.message : t("Failed to load ontologies"),
        );
      })
      .finally(() => {
        setLoading(false);
      });
  }, [apiClient, namespaceId, t]);

  useEffect(() => {
    fetchOntologies();
  }, [fetchOntologies]);

  const columns: TableProps.ColumnDefinition<OntologyRecord>[] = [
    {
      id: "title",
      header: t("Ontology"),
      isRowHeader: true,
      cell: (o) => (
        <Link
          href={`/namespaces/${namespaceId}/ontology`}
          onFollow={(e) => {
            e.preventDefault();
            navigate(`/namespaces/${namespaceId}/ontology`);
          }}
        >
          {o.title || o.ontologyId}
        </Link>
      ),
    },
    {
      id: "type",
      header: t("Type"),
      cell: (o) => localizeOntologyType(o.ontologyType, t),
    },
    { id: "classes", header: t("Classes"), cell: (o) => o.classCount },
    {
      id: "properties",
      header: t("Properties"),
      cell: (o) => o.propertyCount,
    },
    {
      id: "created",
      header: t("Created"),
      cell: (o) => formatDate(o.createdAt, locale),
    },
  ];

  return (
    <Table<OntologyRecord>
      variant="container"
      items={items}
      trackBy="ontologyId"
      loading={loading}
      loadingText={t("Loading ontologies…")}
      columnDefinitions={columns}
      header={
        <Header
          variant="h2"
          counter={`(${items.length})`}
          actions={
            <Button
              iconName="refresh"
              loading={loading}
              onClick={() => fetchOntologies()}
            >
              {t("Refresh")}
            </Button>
          }
        >
          {t("Ontologies")}
        </Header>
      }
      empty={
        forbidden ? (
          <NoSchemaAccess kind="ontology" />
        ) : error ? (
          <StatusIndicator type="error">
            {t("Failed to load ontologies: {message}", { message: error })}
          </StatusIndicator>
        ) : (
          <Box textAlign="center" color="text-body-secondary">
            {t("No ontologies in this namespace yet.")}
          </Box>
        )
      }
    />
  );
};

// ── Metrics tab ──────────────────────────────────────────────────────

/** One row of the Metrics tab: a metric of any of the three kinds the metrics page shows. */
interface MetricRow {
  key: string;
  name: string;
  label?: string;
  kind: "sql" | "graph" | "governed" | "query";
  description?: string;
  dataSourceId?: string;
  sourceTable?: string;
  href: string;
}

const MetricsTab: React.FC<{ namespaceId: string }> = ({ namespaceId }) => {
  const navigate = useNavigate();
  const { t } = useAppI18n();
  const { data, isLoading, error, refetch, isFetching } =
    useListMetrics(namespaceId);
  const {
    data: catalogData,
    isLoading: catalogLoading,
    error: catalogError,
    refetch: refetchCatalog,
    isFetching: catalogFetching,
  } = useEvaluateCatalog(namespaceId, { staleTime: 60_000 });
  const catalog = catalogError ? undefined : catalogData;
  const { data: sources } = useListSources(namespaceId);
  const sourceNameById = useSourceNames(sources);
  // As the metrics page decides: governed metrics are shown in a namespace with a graph source.
  const graphWorkspace = (sources?.pages ?? []).some((p) =>
    (p.items ?? []).some(
      (s) => (s.sourceSubType as string | undefined) === "RDF_SPARQL",
    ),
  );
  const base = `/namespaces/${namespaceId}`;

  const rows: MetricRow[] = useMemo(() => {
    const metrics = data?.pages.flatMap((p) => p.metrics ?? []) ?? [];
    const sqlNames = new Set(metrics.map((metric) => metric.name));
    return [
      ...metrics.map((m) => ({
        key: `sql:${m.name}`,
        name: m.name ?? "",
        label: m.label,
        kind: "sql" as const,
        description: m.description,
        dataSourceId: m.dataSourceId,
        sourceTable: m.sourceTable,
        href: `${base}/metrics/${encodeURIComponent(m.name ?? "")}`,
      })),
      ...(catalog?.segments ?? [])
        .filter((g) => g.body?.sparql || g.bodyKind === "sparql")
        .map((g) => ({
          key: `graph:${g.segmentId}`,
          name: g.name,
          kind: "graph" as const,
          description: g.description,
          href: `${base}/graph-metrics/${encodeURIComponent(g.segmentId)}`,
        })),
      // The SQL list can have more pages than the namespace tab has loaded.
      ...(graphWorkspace ? (catalog?.metrics ?? []) : [])
        .filter((metric) => !isSqlMetric(metric) || !sqlNames.has(metric.name))
        .map<MetricRow>((m) => ({
          key: `governed:${m.metricId}`,
          name: m.name,
          kind: isSqlMetric(m)
            ? "sql"
            : isSparqlMetric(m)
              ? "query"
              : "governed",
          description: m.description,
          href: isSqlMetric(m)
            ? `${base}/metrics/${encodeURIComponent(m.name)}`
            : `${base}/metrics`,
        })),
    ];
  }, [data, catalog, graphWorkspace, base]);
  const KIND = {
    sql: t("SQL metric"),
    graph: t("Graph metric"),
    governed: t("Aggregate metric"),
    query: t("SPARQL query"),
  };

  const columns: TableProps.ColumnDefinition<MetricRow>[] = [
    {
      id: "name",
      header: t("Metric"),
      isRowHeader: true,
      // As on the Metrics page: the display label, when the metric has one,
      // with the name it is addressed by underneath.
      cell: (m) => (
        <>
          <Link
            href={m.href}
            onFollow={(e) => {
              e.preventDefault();
              navigate(m.href);
            }}
          >
            {m.label || m.name}
          </Link>
          {m.label && (
            <Box variant="small" display="block" color="text-body-secondary">
              {m.name}
            </Box>
          )}
        </>
      ),
    },
    {
      id: "kind",
      header: t("Kind"),
      cell: (m) => KIND[m.kind],
    },
    {
      id: "description",
      header: t("Description"),
      cell: (m) => m.description || "—",
    },
    {
      id: "dataSourceId",
      header: t("Data source"),
      cell: (m) =>
        m.dataSourceId
          ? (sourceNameById.get(m.dataSourceId) ?? m.dataSourceId)
          : "—",
    },
    {
      id: "sourceTable",
      header: t("Table"),
      cell: (m) => m.sourceTable ?? "—",
    },
  ];

  return (
    <SpaceBetween size="s">
      {graphWorkspace && catalogError && (
        <Alert type="warning">
          {t(
            "The graph metrics could not be read: {message}. Only the SQL metrics are listed.",
            { message: catalogError.message },
          )}
        </Alert>
      )}
      <Table<MetricRow>
        variant="container"
        items={rows}
        trackBy="key"
        loading={isLoading || catalogLoading}
        loadingText={t("Loading metrics…")}
        columnDefinitions={columns}
        header={
          <Header
            variant="h2"
            counter={`(${rows.length})`}
            actions={
              <Button
                iconName="refresh"
                loading={isFetching || catalogFetching}
                onClick={() => {
                  void refetch();
                  void refetchCatalog();
                }}
              >
                {t("Refresh")}
              </Button>
            }
          >
            {t("Metrics")}
          </Header>
        }
        empty={
          error ? (
            <StatusIndicator type="error">
              {t("Failed to load metrics: {message}", {
                message: error.message,
              })}
            </StatusIndicator>
          ) : (
            <Box textAlign="center" color="text-body-secondary">
              {t("No metrics in this namespace yet.")}
            </Box>
          )
        }
      />
    </SpaceBetween>
  );
};

interface EditNamespaceModalProps {
  namespaceId: string;
  displayName: string;
  description: string;
  visible: boolean;
  onDismiss: () => void;
}

const EditNamespaceModal: React.FC<EditNamespaceModalProps> = ({
  namespaceId,
  displayName: initialDisplayName,
  description: initialDescription,
  visible,
  onDismiss,
}) => {
  const { t } = useAppI18n();
  const [displayName, setDisplayName] = useState(initialDisplayName);
  const [description, setDescription] = useState(initialDescription);
  const updateNamespace = useUpdateNamespace();
  const [error, setError] = useState<string | null>(null);

  React.useEffect(() => {
    if (visible) {
      setDisplayName(initialDisplayName);
      setDescription(initialDescription);
      setError(null);
    }
  }, [visible, initialDisplayName, initialDescription]);

  const handleSubmit = () => {
    setError(null);
    updateNamespace.mutate(
      { namespaceId, displayName, description },
      {
        onSuccess: () => onDismiss(),
        onError: (e) => setError(e.message ?? t("Failed to update namespace")),
      },
    );
  };

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={t("Edit namespace")}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              onClick={handleSubmit}
              loading={updateNamespace.isPending}
            >
              {t("Save")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="l">
        {error && <StatusIndicator type="error">{error}</StatusIndicator>}
        <FormField label={t("Display name")}>
          <Input
            value={displayName}
            onChange={({ detail }) => setDisplayName(detail.value)}
          />
        </FormField>
        <FormField label={t("Description")}>
          <Textarea
            value={description}
            onChange={({ detail }) => setDescription(detail.value)}
            rows={4}
          />
        </FormField>
      </SpaceBetween>
    </Modal>
  );
};
