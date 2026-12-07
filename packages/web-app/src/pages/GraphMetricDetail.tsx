// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useMemo, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useNamespace } from "@api-hooks/use-namespace";
import { useMayAuthor } from "@api-hooks/use-authoring-access";
import {
  definitionTextPath,
  useOntologyVocabulary,
  useStoredGraphMetric,
} from "../api-hooks/use-graph-definitions";
import {
  useEvaluateCatalog,
  type EvaluateParameter,
  type EvaluateSegmentInfo,
} from "../api-hooks/use-evaluate-metrics";
import { ApiError } from "@components/ApiClientProvider";
import {
  ABSENCE_TEXT,
  parameterDetails,
  presetText,
  sparqlText,
} from "./graph-metric-definition";
import { DefinitionDocument } from "./DefinitionDocument";
import { GovernedDeleteModal } from "./GovernedDeleteModal";
import {
  conditionText,
  conditionsFromTree,
  localName,
  segmentQuery,
} from "./sparql-segment-builder";
import {
  objectOf,
  segmentDocOf,
  textOf,
  type SegmentDoc,
} from "./graph-metric-documents";
import { useAppI18n } from "../i18n/LocaleProvider";
import "./pages.css";

// The code style of a SQL metric's page (its Compiled SQL table).
const code = (testId: string, text: string) => (
  <code data-testid={testId} className="coa-definition-code">
    {text}
  </code>
);

const keyValue = (label: string, value: React.ReactNode) => (
  <div key={label}>
    <Box variant="awsui-key-label">{label}</Box>
    <div>{value}</div>
  </div>
);

const ParametersTable: React.FC<{ parameters: EvaluateParameter[] }> = ({
  parameters,
}) => {
  const { t } = useAppI18n();
  return (
    <div data-testid="graph-definition-parameters">
      <Table<EvaluateParameter>
        variant="embedded"
        header={<Header variant="h3">{t("Parameters")}</Header>}
        items={parameters}
        trackBy="name"
        empty={t("No parameters")}
        columnDefinitions={[
          { id: "name", header: t("Name"), cell: (p) => p.name },
          { id: "type", header: t("Type"), cell: (p) => p.type },
          {
            id: "details",
            header: t("Details"),
            cell: (p) => parameterDetails(p, t),
          },
        ]}
      />
    </div>
  );
};

/** Render only the details the scoped catalog supplied when a caller cannot export the definition. */
const CatalogGraphMetric: React.FC<{
  segment: EvaluateSegmentInfo;
  entity: string;
}> = ({ segment, entity }) => {
  const { t } = useAppI18n();
  const body = segment.bodyKind ? null : sparqlText(segment.body);
  return (
    <SpaceBetween size="l">
      {!body && (
        <Alert type="info" data-testid="graph-metric-definition-withheld">
          {t(
            "Graph metric definitions are hidden for your role: you can see their names and parameters, not their queries.",
          )}
        </Alert>
      )}
      <Container header={<Header variant="h1">{segment.name}</Header>}>
        <ColumnLayout columns={3} variant="text-grid">
          {keyValue(
            t("Description"),
            segment.description ?? (
              <Box color="text-status-inactive">{t("No description")}</Box>
            ),
          )}
          {keyValue(t("Entity"), entity)}
          {keyValue(t("Measure"), t("COUNT of members"))}
        </ColumnLayout>
      </Container>
      <Container>
        <ParametersTable parameters={segment.parameters ?? []} />
      </Container>
      {body && (
        <Container header={<Header variant="h2">{t("SPARQL query")}</Header>}>
          {code("graph-definition-sparql", body)}
        </Container>
      )}
    </SpaceBetween>
  );
};

/** A graph (SPARQL) metric's page, laid out as a SQL metric's page: the name with Edit and Delete and its key
 *  facts, its conditions and parameters, the SPARQL it runs, and its definition as the COA-native export holds it.
 *  Edit opens the graph form in the metric's own mode; Delete removes the graph metric (its segment). A caller whose
 *  role may not read definitions (the export answers 403) gets the metric as the Evaluate catalog lists it. */
export const GraphMetricDetail: React.FC = () => {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  const location = useLocation();
  const { namespaceId = "", segmentId = "" } = useParams<{
    namespaceId: string;
    segmentId: string;
  }>();
  const { name: nsName } = useNamespace(namespaceId);
  const { stored, isLoading, error, loaded } = useStoredGraphMetric(
    namespaceId,
    segmentId,
  );
  const vocabulary = useOntologyVocabulary(namespaceId);
  const withheld = error instanceof ApiError && error.status === 403;
  const {
    data: catalog,
    isLoading: catalogLoading,
    error: catalogError,
  } = useEvaluateCatalog(withheld ? namespaceId : "");
  const listed = catalog?.segments.find((s) => s.segmentId === segmentId);
  const flash = textOf(objectOf(objectOf(location.state)?.flash)?.content);
  const [deleting, setDeleting] = useState(false);
  const mayAuthor = useMayAuthor(namespaceId, "manageMetric");

  const doc: SegmentDoc = segmentDocOf(stored?.segment.document) ?? {
    parameters: [],
    presets: {},
  };
  const name = doc.name ?? listed?.name ?? segmentId;
  useBreadcrumbTrail([
    { text: nsName, href: `/namespaces/${namespaceId}`, namespaceId },
    { text: t("Ontology") },
    {
      text: t("Metrics"),
      href: `/namespaces/${namespaceId}/metrics`,
      namespaceId,
    },
    { text: name },
  ]);

  const labelOf = useMemo(() => {
    const labels = new Map(
      [...vocabulary.classes, ...vocabulary.properties].map((x) => [
        x.uri,
        x.label,
      ]),
    );
    return (iri: string) => labels.get(iri) ?? localName(iri);
  }, [vocabulary.classes, vocabulary.properties]);

  if (isLoading || (withheld && catalogLoading))
    return <Spinner size="large" />;
  if (withheld && catalogError)
    return <Alert type="error">{catalogError.message}</Alert>;
  if (withheld && listed) {
    const entityId = listed.scope.entityId ?? "";
    const entity =
      catalog?.entities.find((e) => e.entityId === entityId)?.name ?? entityId;
    return <CatalogGraphMetric segment={listed} entity={entity} />;
  }
  if (error && !(withheld && catalog))
    return <Alert type="error">{error.message}</Alert>;
  if ((loaded && !stored) || withheld)
    return (
      <Alert type="error">
        {t("Graph metric {name} was not found.", { name: segmentId })}
      </Alert>
    );
  if (!stored) return null;

  const tree = doc.body?.sparql;
  const parameters = doc.parameters;
  const builder = tree ? conditionsFromTree(tree, parameters) : null;
  const classIri =
    textOf(objectOf(stored.entity?.document.identity)?.class) ?? "";
  const query = tree ? segmentQuery(classIri, tree, parameters) : "";
  const presets = Object.entries(doc.presets);

  return (
    <SpaceBetween size="l">
      {flash && <Alert type="success">{flash}</Alert>}
      <Container
        header={
          <Header
            variant="h1"
            actions={
              mayAuthor && (
                <SpaceBetween direction="horizontal" size="xs">
                  <Button
                    onClick={() =>
                      navigate(
                        `/namespaces/${namespaceId}/graph-metrics/${encodeURIComponent(segmentId)}/edit`,
                      )
                    }
                  >
                    {t("Edit")}
                  </Button>
                  <Button variant="normal" onClick={() => setDeleting(true)}>
                    {t("Delete")}
                  </Button>
                </SpaceBetween>
              )
            }
          >
            {name}
          </Header>
        }
      >
        <ColumnLayout columns={3} variant="text-grid">
          {keyValue(
            t("Description"),
            doc.description ?? (
              <Box color="text-status-inactive">{t("No description")}</Box>
            ),
          )}
          {keyValue(
            t("Member class"),
            classIri ? `${labelOf(classIri)} (${classIri})` : "—",
          )}
          {keyValue(
            t("Entity"),
            String(stored.entity?.document.name ?? stored.entity?.key ?? ""),
          )}
          {keyValue(
            t("Definition"),
            builder ? t("Aggregation") : t("Raw SPARQL (custom)"),
          )}
          {keyValue(t("Measure"), t("COUNT of members"))}
          {keyValue(
            t("Absence"),
            doc.absence
              ? Object.hasOwn(ABSENCE_TEXT, doc.absence)
                ? t(ABSENCE_TEXT[doc.absence])
                : doc.absence
              : t("Not declared"),
          )}
          {keyValue(
            t("Presets"),
            presets.length ? (
              <SpaceBetween size="xxs">
                {presets.map(([preset, values]) => (
                  <span key={preset}>{presetText(preset, values)}</span>
                ))}
              </SpaceBetween>
            ) : (
              t("None")
            ),
          )}
        </ColumnLayout>
      </Container>

      <Container
        header={
          <Header
            variant="h2"
            description={t(
              "The members this graph metric selects, and the inputs it takes.",
            )}
          >
            {t("Conditions and parameters")}
          </Header>
        }
      >
        <SpaceBetween size="l">
          {builder ? (
            <div data-testid="graph-definition-conditions">
              <Header variant="h3">{t("Conditions")}</Header>
              <ul style={{ margin: 0 }}>
                {builder.conditions.map((c, i) => (
                  <li key={i}>{conditionText(c, labelOf)}</li>
                ))}
              </ul>
            </div>
          ) : null}
          <ParametersTable parameters={parameters} />
        </SpaceBetween>
      </Container>

      <Container
        header={
          <Header
            variant="h2"
            description={t(
              "A preview the console builds from the definition, with parameter defaults filled in; a parameter with no default stays a variable. Evaluate builds and checks its own query, scoped to the source's graph, and the Evaluate page shows it with each answer. The body is shown as stored. Read-only.",
            )}
          >
            {t("SPARQL query")}
          </Header>
        }
      >
        <Table
          variant="embedded"
          items={[
            {
              form: t("Preview"),
              testId: "graph-definition-query",
              text: query,
            },
            {
              form: t("Body"),
              testId: "graph-definition-sparql",
              text: tree ? (sparqlText({ sparql: tree }) ?? "") : "",
            },
          ]}
          trackBy="testId"
          columnDefinitions={[
            {
              id: "form",
              header: t("Form"),
              cell: (item) => <Badge>{item.form}</Badge>,
              width: 150,
            },
            {
              id: "sparql",
              header: "SPARQL",
              cell: (item) => code(item.testId, item.text),
            },
          ]}
        />
      </Container>

      <Container
        header={<Header variant="h2">{t("Definition (JSON/YAML)")}</Header>}
      >
        <DefinitionDocument
          testId="graph-definition-document"
          pathFor={(format) =>
            definitionTextPath(
              namespaceId,
              { kind: "segment", segmentId },
              format,
            )
          }
        />
      </Container>

      {deleting && (
        <GovernedDeleteModal
          namespaceId={namespaceId}
          kind="segment"
          id={segmentId}
          name={name}
          onClose={() => setDeleting(false)}
          onDeleted={(deleted) =>
            navigate(`/namespaces/${namespaceId}/metrics`, {
              state: {
                flash: {
                  type: "success",
                  content: t("Graph metric “{name}” deleted.", {
                    name: deleted,
                  }),
                },
              },
            })
          }
        />
      )}
    </SpaceBetween>
  );
};
