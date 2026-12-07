// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useContext, useState } from "react";
import {
  RuntimeConfigContext,
  evaluatePanelEnabled,
} from "@components/RuntimeContext";
import { Navigate, useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useNamespace } from "@api-hooks/use-namespace";
import { useMayAuthor } from "@api-hooks/use-authoring-access";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Button from "@cloudscape-design/components/button";
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Table from "@cloudscape-design/components/table";
import Badge from "@cloudscape-design/components/badge";
import Alert from "@cloudscape-design/components/alert";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import Input from "@cloudscape-design/components/input";
import FormField from "@cloudscape-design/components/form-field";
import Spinner from "@cloudscape-design/components/spinner";
import { isMetricDefinitionWithheld } from "../api-hooks/metric-withheld";
import { isInUseError } from "@utils/errors";
import { useGetMetric, useDeleteMetric } from "../api-hooks/use-metrics";
import type { FragmentSpec } from "../api-hooks/use-metrics";
import { useSourceNameById } from "../api-hooks/use-source-name-by-id";
import { useEvaluateCatalog } from "../api-hooks/use-evaluate-metrics";
import { definitionTextPath } from "../api-hooks/use-graph-definitions";
import { DefinitionDocument } from "./DefinitionDocument";
import { readComposedDialects } from "./sql-aggregation";
import { normalizeLoadedDialect } from "./MetricForm";
import { useAppI18n } from "../i18n/LocaleProvider";

const FILTER_OP_SYMBOL: Record<string, string> = {
  EQ: "=",
  NE: "!=",
  GT: ">",
  GTE: ">=",
  LT: "<",
  LTE: "<=",
};

const code = (text: string) => (
  <code style={{ fontFamily: "monospace" }}>{text}</code>
);

function bounds(minimum?: number, maximum?: number): string {
  if (minimum !== undefined && maximum !== undefined)
    return `${minimum} – ${maximum}`;
  if (minimum !== undefined) return `≥ ${minimum}`;
  if (maximum !== undefined) return `≤ ${maximum}`;
  return "—";
}

/** Read-only view of a fragment metric's member body and inputs, as stored. */
const FragmentView: React.FC<{ fragment: FragmentSpec }> = ({ fragment }) => {
  const { t } = useAppI18n();
  const dimensions = Object.entries(fragment.dimensions ?? {}).map(
    ([name, column]) => ({
      name,
      column,
      join: fragment.dimensionJoins?.[name],
    }),
  );
  return (
    <Container
      data-testid="metric-fragment"
      header={
        <Header
          variant="h2"
          description={t(
            "The members this parameterized metric selects, and the inputs it takes.",
          )}
        >
          {t("Member definition (fragment)")}
        </Header>
      }
    >
      <SpaceBetween size="l">
        <ColumnLayout columns={2} variant="text-grid">
          <div>
            <Box variant="awsui-key-label">{t("Member key")}</Box>
            <div>{code(fragment.memberKey ?? "")}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Subject")}</Box>
            <div>
              {fragment.subject?.length ? fragment.subject.join(", ") : "—"}
            </div>
          </div>
        </ColumnLayout>
        <Table
          header={<Header variant="h3">{t("Joins")}</Header>}
          items={fragment.joins ?? []}
          columnDefinitions={[
            {
              id: "table",
              header: t("Table"),
              cell: (j) => code(j.table ?? ""),
            },
            {
              id: "alias",
              header: t("Alias"),
              cell: (j) => code(j.alias ?? ""),
            },
            {
              id: "on",
              header: t("On"),
              cell: (j) =>
                code(
                  (j.on ?? [])
                    .map((o) => `${o.left} = ${o.right}`)
                    .join(" AND "),
                ),
            },
            {
              id: "relationship",
              header: t("Relationship"),
              cell: (j) => j.relationship ?? "—",
            },
          ]}
          empty={<Box color="text-status-inactive">{t("No joins")}</Box>}
          variant="embedded"
        />
        <Table
          header={<Header variant="h3">{t("Filters")}</Header>}
          items={fragment.filters ?? []}
          columnDefinitions={[
            {
              id: "column",
              header: t("Column"),
              cell: (f) => code(f.column ?? ""),
            },
            {
              id: "op",
              header: t("Operator"),
              cell: (f) => code(FILTER_OP_SYMBOL[f.op ?? ""] ?? f.op ?? ""),
            },
            {
              id: "value",
              header: t("Value"),
              cell: (f) => code(f.param ? `:${f.param}` : (f.value ?? "—")),
            },
          ]}
          empty={<Box color="text-status-inactive">{t("No filters")}</Box>}
          variant="embedded"
        />
        <Table
          header={<Header variant="h3">{t("Parameters")}</Header>}
          items={fragment.parameters ?? []}
          columnDefinitions={[
            {
              id: "name",
              header: t("Name"),
              cell: (p) => code(p.name ?? ""),
            },
            {
              id: "type",
              header: t("Type"),
              cell: (p) =>
                p.entityClass ? `${p.type} (${p.entityClass})` : (p.type ?? ""),
            },
            {
              id: "default",
              header: t("Default"),
              cell: (p) => p.defaultValue ?? "—",
            },
            {
              id: "bounds",
              header: t("Bounds"),
              cell: (p) => bounds(p.minimum, p.maximum),
            },
            {
              id: "allowed",
              header: t("Allowed values"),
              cell: (p) =>
                p.allowedValues?.length ? (
                  <SpaceBetween size="xxxs">
                    {p.allowedValues.map((v) => (
                      <div key={v}>{code(v)}</div>
                    ))}
                  </SpaceBetween>
                ) : (
                  "—"
                ),
            },
          ]}
          empty={<Box color="text-status-inactive">{t("No parameters")}</Box>}
          variant="embedded"
        />
        <Table
          header={<Header variant="h3">{t("Dimensions")}</Header>}
          items={dimensions}
          columnDefinitions={[
            { id: "name", header: t("Name"), cell: (d) => d.name },
            {
              id: "column",
              header: t("Column"),
              cell: (d) =>
                code(
                  d.join
                    ? t("{column} via {table} {alias}", {
                        column: d.column,
                        table: String(d.join.table),
                        alias: String(d.join.alias),
                      })
                    : d.column,
                ),
            },
          ]}
          empty={<Box color="text-status-inactive">{t("No dimensions")}</Box>}
          variant="embedded"
        />
      </SpaceBetween>
    </Container>
  );
};

/** How the metric is defined (E1, E2): by a fragment, by a SELECT the Aggregation builder composed (saved as SQL
 *  until fragments carry SQL metrics), or by custom SQL. */
function definitionMode(
  metric: {
    fragment?: unknown;
    sourceTable?: string;
    expression?: {
      dialects?: Array<{ dialect?: string; expression?: string }>;
    };
  },
  t: ReturnType<typeof useAppI18n>["t"],
): string {
  if (metric.fragment) return t("Fragment");
  const composed = readComposedDialects(
    (metric.expression?.dialects ?? []).map((d) => ({
      dialect: normalizeLoadedDialect(d.dialect ?? ""),
      expression: d.expression ?? "",
    })),
  );
  return composed && composed.aggregation.table === metric.sourceTable
    ? t("Aggregation")
    : t("Raw SQL (custom)");
}

export const MetricDetail: React.FC = () => {
  const { t } = useAppI18n();
  const evaluatePage = evaluatePanelEnabled(useContext(RuntimeConfigContext));
  const navigate = useNavigate();
  const { namespaceId, metricName } = useParams<{
    namespaceId: string;
    metricName: string;
  }>();

  const { data, isLoading, error } = useGetMetric(
    namespaceId ?? "",
    metricName ?? "",
  );
  const deleteMutation = useDeleteMetric(namespaceId ?? "");
  // A SPARQL metric has its own page; its name here opens that page, never this SQL one.
  const { data: catalog } = useEvaluateCatalog(
    error ? (namespaceId ?? "") : "",
  );
  const sparqlNamed = catalog?.segments.find(
    (s) => s.name === metricName && s.body?.sparql,
  );

  const { name: nsName } = useNamespace(namespaceId);
  useBreadcrumbTrail([
    { text: nsName, href: `/namespaces/${namespaceId}`, namespaceId },
    { text: t("Ontology") },
    {
      text: t("Metrics"),
      href: `/namespaces/${namespaceId}/metrics`,
      namespaceId,
    },
    { text: metricName ?? "" },
  ]);

  const sourceNameById = useSourceNameById(namespaceId ?? "");
  const mayAuthor = useMayAuthor(namespaceId ?? "", "manageMetric");

  const [deleteModalVisible, setDeleteModalVisible] = useState(false);
  const [deleteConfirmText, setDeleteConfirmText] = useState("");

  const metric = data?.metric;

  const handleDelete = () => {
    if (!metricName) return;
    deleteMutation.mutate(metricName, {
      onSuccess: () => {
        navigate(`/namespaces/${namespaceId}/metrics`, {
          state: {
            flash: {
              type: "success",
              content: t("Metric “{name}” deleted.", { name: metricName }),
            },
          },
        });
      },
    });
  };

  if (sparqlNamed)
    return (
      <Navigate
        replace
        to={`/namespaces/${namespaceId}/graph-metrics/${encodeURIComponent(sparqlNamed.segmentId)}`}
      />
    );

  if (isLoading) {
    return (
      <Box textAlign="center" padding="xxl">
        <Spinner size="large" />
      </Box>
    );
  }

  if (error) {
    return (
      <Alert type="error">
        {t("Failed to load metric: {message}", { message: error.message })}
      </Alert>
    );
  }

  if (!metric) {
    return <Alert type="warning">{t("Metric not found.")}</Alert>;
  }

  // Withheld for a role without source-schema visibility: say so rather than
  // render a blank source table and an empty expressions table.
  const definitionWithheld = isMetricDefinitionWithheld(metric);
  const fragment = metric.fragment;
  const withheldNotice = (
    <Alert type="info" data-testid="metric-source-withheld">
      {t("Your role doesn't include access to this metric's source schema.")}
    </Alert>
  );
  // The notice is said once, in Source; the other withheld sections say only that.
  const withheldLine = (
    <Box color="text-status-inactive" data-testid="metric-withheld-line">
      {t("Withheld for your role.")}
    </Box>
  );

  return (
    <SpaceBetween size="l">
      <Alert type="info" header={t("Answered in the Playground")}>
        <div data-testid="metric-answered-in-playground">
          {evaluatePage
            ? t(
                "Ask for this SQL metric by name in the Playground. Evaluate metrics runs graph metrics and aggregate metrics. A metric you just created can take up to 5 minutes to be found.",
              )
            : t(
                "Ask for this SQL metric by name in the Playground. A metric you just created can take up to 5 minutes to be found.",
              )}{" "}
          <Link href="/playground">{t("Open the Playground")}</Link>
        </div>
      </Alert>

      {/* Overview */}
      <Container
        header={
          <Header
            variant="h1"
            actions={
              mayAuthor && (
                <SpaceBetween direction="horizontal" size="xs">
                  {/* The edit form refuses a withheld definition. */}
                  {!definitionWithheld && (
                    <Button
                      onClick={() =>
                        navigate(
                          `/namespaces/${namespaceId}/metrics/${metricName}/edit`,
                        )
                      }
                    >
                      {t("Edit")}
                    </Button>
                  )}
                  <Button
                    variant="normal"
                    onClick={() => setDeleteModalVisible(true)}
                  >
                    {t("Delete")}
                  </Button>
                </SpaceBetween>
              )
            }
          >
            {metric.label || metric.name}
          </Header>
        }
      >
        <ColumnLayout columns={3} variant="text-grid">
          <div>
            <Box variant="awsui-key-label">{t("Name")}</Box>
            <div>{metric.name}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Display label")}</Box>
            <div>{metric.label || "—"}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Description")}</Box>
            <div>{metric.description}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Unit")}</Box>
            <div>{metric.unit ?? "—"}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Return type")}</Box>
            <div>{metric.returnType ?? "—"}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Defined by")}</Box>
            <div>{metric.definedBy ?? "—"}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Effective from")}</Box>
            <div>{metric.effectiveFrom ?? "—"}</div>
          </div>
          <div>
            <Box variant="awsui-key-label">{t("Default time grain")}</Box>
            <div>{metric.defaultTimeGrain ?? "—"}</div>
          </div>
        </ColumnLayout>
      </Container>

      <Container header={<Header variant="h2">{t("Source")}</Header>}>
        <SpaceBetween size="m">
          {definitionWithheld && withheldNotice}
          <ColumnLayout columns={3} variant="text-grid">
            <div>
              <Box variant="awsui-key-label">{t("Data source")}</Box>
              <div>
                {metric.dataSourceId
                  ? (sourceNameById.get(metric.dataSourceId) ??
                    metric.dataSourceId)
                  : "—"}
              </div>
            </div>
            <div>
              <Box variant="awsui-key-label">{t("Source table")}</Box>
              <div>{metric.sourceTable || "—"}</div>
            </div>

            <div>
              <Box variant="awsui-key-label">{t("Definition")}</Box>
              <div data-testid="metric-definition-mode">
                {definitionMode(metric, t)}
              </div>
            </div>

            <div>
              <Box variant="awsui-key-label">{t("Time grain")}</Box>
              <div>{metric.defaultTimeGrain ?? "—"}</div>
            </div>
          </ColumnLayout>
        </SpaceBetween>
      </Container>

      {fragment && <FragmentView fragment={fragment} />}

      {/* Expressions */}
      {(definitionWithheld ||
        !fragment ||
        (metric.expression?.dialects?.length ?? 0) > 0) && (
        <Container
          header={
            <Header
              variant="h2"
              description={
                fragment
                  ? t(
                      "The SQL this metric's fragment compiles to. Read-only: it follows the fragment.",
                    )
                  : undefined
              }
            >
              {/* A fragment metric's dialects are its compiled SQL, not authored expressions. */}
              {fragment ? t("Compiled SQL") : t("Expressions")}
            </Header>
          }
        >
          {definitionWithheld ? (
            withheldLine
          ) : (
            <Table
              items={metric.expression?.dialects ?? []}
              columnDefinitions={[
                {
                  id: "dialect",
                  header: t("Dialect"),
                  cell: (item) => <Badge>{item.dialect}</Badge>,
                  width: 150,
                },
                {
                  id: "expression",
                  header: t("SQL Expression"),
                  cell: (item) => (
                    <code
                      style={{
                        fontFamily: "monospace",
                        whiteSpace: "pre-wrap",
                      }}
                    >
                      {item.expression}
                    </code>
                  ),
                },
              ]}
              variant="embedded"
            />
          )}
        </Container>
      )}

      {metric.aiContext && (
        <Container header={<Header variant="h2">{t("AI Context")}</Header>}>
          <SpaceBetween size="m">
            {metric.aiContext.synonyms &&
              metric.aiContext.synonyms.length > 0 && (
                <div>
                  <Box variant="awsui-key-label">{t("Synonyms")}</Box>
                  <SpaceBetween direction="horizontal" size="xs">
                    {metric.aiContext.synonyms.map((s) => (
                      <Badge key={s} color="blue">
                        {s}
                      </Badge>
                    ))}
                  </SpaceBetween>
                </div>
              )}
            {metric.aiContext.instructions && (
              <div>
                <Box variant="awsui-key-label">{t("Instructions")}</Box>
                <div>{metric.aiContext.instructions}</div>
              </div>
            )}
            {metric.aiContext.examples &&
              metric.aiContext.examples.length > 0 && (
                <div>
                  <Box variant="awsui-key-label">{t("Examples")}</Box>
                  <ul>
                    {metric.aiContext.examples.map((e, i) => (
                      <li key={i}>{e}</li>
                    ))}
                  </ul>
                </div>
              )}
          </SpaceBetween>
        </Container>
      )}

      <Container header={<Header variant="h2">{t("Ontology Links")}</Header>}>
        {metric.ontologyConcepts && metric.ontologyConcepts.length > 0 ? (
          <SpaceBetween direction="horizontal" size="xs">
            {metric.ontologyConcepts.map((c) => (
              <Badge key={c}>{c}</Badge>
            ))}
          </SpaceBetween>
        ) : (
          <Box color="text-status-inactive">
            {mayAuthor && !definitionWithheld
              ? t(
                  "No ontology classes linked. Edit this metric to associate it with classes from your ontology.",
                )
              : t("No ontology classes linked.")}
          </Box>
        )}
      </Container>

      <Container
        header={<Header variant="h2">{t("Definition (JSON/YAML)")}</Header>}
      >
        {/* Its export route needs source-schema visibility, so a withheld definition is not requested. */}
        {definitionWithheld ? (
          withheldLine
        ) : (
          <DefinitionDocument
            testId="metric-definition-document"
            pathFor={(format) =>
              definitionTextPath(
                namespaceId ?? "",
                { kind: "record", name: metric.name ?? metricName ?? "" },
                format,
              )
            }
          />
        )}
      </Container>

      {/* Delete Modal */}
      {mayAuthor && (
        <Modal
          visible={deleteModalVisible}
          onDismiss={() => {
            setDeleteModalVisible(false);
            setDeleteConfirmText("");
            deleteMutation.reset();
          }}
          header={t("Delete metric")}
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="link"
                  onClick={() => {
                    setDeleteModalVisible(false);
                    setDeleteConfirmText("");
                  }}
                >
                  {t("Cancel")}
                </Button>
                <Button
                  variant="primary"
                  onClick={handleDelete}
                  loading={deleteMutation.isPending}
                  disabled={deleteConfirmText !== metricName}
                >
                  {t("Delete")}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            <Box>
              {t("Permanently delete metric {name}?", {
                name: metricName ?? "",
              })}{" "}
              {t(
                "This action cannot be undone. The metric will be removed from the ontology graph and will no longer be discoverable.",
              )}
            </Box>
            <FormField
              label={t("Type “{name}” to confirm", { name: metricName ?? "" })}
            >
              <Input
                value={deleteConfirmText}
                onChange={({ detail }) => setDeleteConfirmText(detail.value)}
                placeholder={metricName}
              />
            </FormField>
            {deleteMutation.isError && (
              <Alert type="error">
                {isInUseError(deleteMutation.error)
                  ? t(
                      "“{name}” can't be deleted because other metric definitions use it. Remove it from them first.",
                      { name: metricName ?? "" },
                    )
                  : (deleteMutation.error?.message ?? t("Delete failed"))}
              </Alert>
            )}
          </SpaceBetween>
        </Modal>
      )}
    </SpaceBetween>
  );
};
