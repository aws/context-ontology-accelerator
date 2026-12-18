// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Navigate, useNavigate, useParams } from "react-router-dom";
import Box from "@cloudscape-design/components/box";
import Form from "@cloudscape-design/components/form";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Textarea from "@cloudscape-design/components/textarea";
import Select from "@cloudscape-design/components/select";
import Autosuggest from "@cloudscape-design/components/autosuggest";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Alert from "@cloudscape-design/components/alert";
import Modal from "@cloudscape-design/components/modal";
import AttributeEditor from "@cloudscape-design/components/attribute-editor";
import Grid from "@cloudscape-design/components/grid";
import {
  useCreateMetric,
  useGetMetric,
  useUpdateMetric,
} from "../api-hooks/use-metrics";
import type {
  CreateMetricInput,
  MetricDefinition,
  MetricDialect,
} from "../api-hooks/use-metrics";
import type {
  FragmentSpec,
  TimeGrain,
  SqlDialect,
} from "@coa/control-plane-client";
import {
  SourceType,
  SqlDialect as SqlDialectEnum,
} from "@coa/control-plane-client";
import { isMetricDefinitionWithheld } from "../api-hooks/metric-withheld";
import { useListSources } from "../api-hooks/use-list-sources";
import { useListSourceTables } from "../api-hooks/use-list-source-tables";
import { useGetSourceTable } from "../api-hooks/use-get-source-table";
import { useApiClient } from "@components/ApiClientProvider";
import { searchEntities } from "../services/ontology-engine";
import { isSubmitEnter } from "@utils/keyboard";
import { GraphMetricForm } from "./GraphMetricForm";
import {
  EMPTY_AGGREGATION,
  SqlDefinition,
  type AggregationFields,
  type DialectRow,
  type SqlMode,
} from "./SqlDefinition";
import {
  composeDialects,
  isFullSelectSql,
  rawEntriesToSave,
  readComposedDialects,
} from "./sql-aggregation";
import {
  useStoredGraphMetric,
  type StoredGraphMetric,
} from "../api-hooks/use-graph-definitions";
import type * as DefinitionPaste from "./definition-paste";
import type { LoadableMetric } from "./definition-paste";
import { useEvaluateCatalog } from "../api-hooks/use-evaluate-metrics";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useNamespace } from "@api-hooks/use-namespace";
import { useAppI18n } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";
import { isOneOf } from "@utils/type-guards";
import "./pages.css";

/** `MetricLabel` in metric-service.smithy: 1-256 code points after NFC. */
const LABEL_MAX_LENGTH = 256;

const DIALECT_OPTIONS: Array<{ value: SqlDialect; label: string }> = [
  { value: SqlDialectEnum.POSTGRESQL, label: "PostgreSQL" },
  { value: SqlDialectEnum.TRINO, label: "Trino" },
  { value: SqlDialectEnum.REDSHIFT, label: "Redshift" },
  { value: SqlDialectEnum.SNOWFLAKE, label: "Snowflake" },
  { value: SqlDialectEnum.DATABRICKS, label: "Databricks" },
  { value: SqlDialectEnum.MYSQL, label: "MySQL" },
];

// A stored dialect can be mis-cased, and the Select matches values case-sensitively:
// upper-case a known dialect, and leave an unknown one untouched.
const _DIALECT_VALUES = DIALECT_OPTIONS.map((o) => o.value);
/**
 * The metric's definition body for create/update: a fragment metric keeps its fragment
 * (sent back unchanged — update replaces the whole definition), an expression metric
 * needs at least one dialect. A metric is one or the other, never both.
 */
export function metricBody(
  fragment: FragmentSpec | undefined,
  dialects: DialectRow[],
):
  | { fragment: FragmentSpec }
  | { expression: { dialects: MetricDialect[] } }
  | { error: AppMessage } {
  if (fragment) {
    return dialects.length > 0
      ? {
          error:
            "This is a fragment metric — it cannot also have a SQL expression. Remove the expressions.",
        }
      : { fragment };
  }
  const typedDialects: MetricDialect[] = [];
  for (const row of dialects) {
    if (!isOneOf(_DIALECT_VALUES, row.dialect))
      return { error: "Choose a supported SQL dialect for every expression." };
    typedDialects.push({ dialect: row.dialect, expression: row.expression });
  }
  return typedDialects.length > 0
    ? { expression: { dialects: typedDialects } }
    : { error: "At least one dialect expression is required" };
}

export const normalizeLoadedDialect = (raw: string): string => {
  if (!raw) return "";
  const upper = raw.toUpperCase();
  return isOneOf(_DIALECT_VALUES, upper) ? upper : raw;
};

const TIME_GRAIN_OPTIONS: Array<{ value: string; label: AppMessage }> = [
  { value: "", label: "None" },
  { value: "DAY", label: "Day" },
  { value: "WEEK", label: "Week" },
  { value: "MONTH", label: "Month" },
  { value: "QUARTER", label: "Quarter" },
  { value: "YEAR", label: "Year" },
];

export const MetricForm: React.FC = () => {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  const { namespaceId, metricName, segmentId } = useParams<{
    namespaceId: string;
    metricName: string;
    segmentId: string;
  }>();

  // A graph (SPARQL) metric is edited at /graph-metrics/:segmentId/edit, in the graph form only.
  const graphEdit = !!segmentId;
  const isEdit = !graphEdit && !!metricName && metricName !== "create";

  const { data: existingData, error: existingError } = useGetMetric(
    namespaceId ?? "",
    isEdit ? metricName : "",
  );
  const graphStored = useStoredGraphMetric(namespaceId ?? "", segmentId ?? "");
  const { data: catalog } = useEvaluateCatalog(
    isEdit && existingError ? (namespaceId ?? "") : "",
  );
  const sparqlNamed = catalog?.segments.find(
    (s) => s.name === metricName && s.body?.sparql,
  );
  const editedName = graphEdit
    ? String(graphStored.stored?.segment.document.name ?? segmentId)
    : (metricName ?? "");

  const createMutation = useCreateMetric(namespaceId ?? "");
  const updateMutation = useUpdateMetric(namespaceId ?? "", metricName ?? "");

  const { name: nsName } = useNamespace(namespaceId);
  useBreadcrumbTrail([
    { text: nsName, href: `/namespaces/${namespaceId}`, namespaceId },
    { text: t("Ontology") },
    {
      text: t("Metrics"),
      href: `/namespaces/${namespaceId}/metrics`,
      namespaceId,
    },
    ...(isEdit || graphEdit
      ? [
          {
            text: editedName,
            href: graphEdit
              ? `/namespaces/${namespaceId}/graph-metrics/${segmentId}`
              : `/namespaces/${namespaceId}/metrics/${metricName}`,
            namespaceId,
          },
          { text: t("Edit") },
        ]
      : [{ text: t("Create") }]),
  ]);

  const timeGrainOptions = useMemo(
    () =>
      TIME_GRAIN_OPTIONS.map((option) => ({
        ...option,
        label: t(option.label),
      })),
    [t],
  );

  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [dataSourceId, setDataSourceId] = useState("");
  const [sourceTable, setSourceTable] = useState("");
  const [defaultTimeGrain, setDefaultTimeGrain] = useState("");
  const [unit, setUnit] = useState("");
  const [returnType, setReturnType] = useState("");
  // Display-only label. UpdateMetric is a full replace, so the stored label is
  // loaded here and sent back as it is, or a save would clear it. A field that
  // is empty or only whitespace sends no label (an empty string is rejected by
  // the 1-256 rule), so clearing the field and saving removes the label.
  const [label, setLabel] = useState("");
  // Spread into an array to count code points, not UTF-16 units, as the
  // service counts them after NFC.
  const labelLength = [...label.normalize("NFC")].length;
  const labelError =
    labelLength > LABEL_MAX_LENGTH
      ? t("Display label must be {max} characters or fewer", {
          max: LABEL_MAX_LENGTH,
        })
      : undefined;

  const { data: sourcesData } = useListSources(
    namespaceId ?? "",
    SourceType.DATABASE,
  );
  const usableSources = useMemo(() => {
    const items = sourcesData?.pages.flatMap((p) => p.items ?? []) ?? [];
    return items.filter(
      (s) => s.status === "APPROVED" || s.status === "COMPLETED",
    );
  }, [sourcesData]);
  const sourceOptions = useMemo(
    () =>
      usableSources.map((s) => ({
        value: s.sourceId ?? "",
        label: s.name ?? s.sourceId ?? "",
      })),
    [usableSources],
  );
  // A graph (SPARQL) source makes the create page a graph metric form.
  const isGraphSource = (s: (typeof usableSources)[number]) =>
    (s.sourceSubType as string | undefined) === "RDF_SPARQL";
  const graphMode =
    graphEdit ||
    (!isEdit &&
      usableSources.some(
        (s) => s.sourceId === dataSourceId && isGraphSource(s),
      ));
  // Only the fields of the workspace's kind. A workspace with no graph source is a SQL workspace, as
  // before; one with a graph source shows the SQL fields only once a SQL source is chosen, so a graph workspace
  // never shows them.
  const hasGraphSource = usableSources.some(isGraphSource);
  const sqlMode =
    !graphEdit &&
    (isEdit || (!graphMode && (!hasGraphSource || dataSourceId !== "")));

  // Fetch tables for the selected source
  // A graph source has no tables: graph mode never asks for them.
  const {
    data: tablesData,
    isFetching: tablesFetching,
    isLoadingMore: tablesLoadingMore,
    isError: tablesError,
  } = useListSourceTables(namespaceId ?? "", graphMode ? "" : dataSourceId);
  const tablesComplete =
    !!tablesData && !tablesFetching && !tablesLoadingMore && !tablesError;
  const tableOptions = useMemo(() => {
    const items = tablesData?.items ?? [];
    return items.map((t) => ({
      value: t.name ?? t.tableId ?? "",
      label: t.name ?? t.tableId ?? "",
    }));
  }, [tablesData]);
  const selectedTable =
    tablesData?.items?.find((table) => table.tableId === sourceTable) ??
    tablesData?.items?.find((table) => table.name === sourceTable);
  const { data: tableData, isFetching: columnsFetching } = useGetSourceTable(
    namespaceId ?? "",
    graphMode ? "" : dataSourceId,
    selectedTable?.tableId ?? "",
  );
  const columnOptions = useMemo(
    () =>
      (tableData?.columns ?? []).map((c) => ({
        value: c.name ?? "",
        label: c.name ?? "",
        description: c.dataType,
      })),
    [tableData],
  );
  // E1: Aggregation is the default for a new SQL metric; an edit opens in the mode its SQL reads back to.
  const [sqlDefinitionMode, setSqlDefinitionMode] =
    useState<SqlMode>("aggregation");
  const [aggregation, setAggregation] =
    useState<AggregationFields>(EMPTY_AGGREGATION);
  const [aggregationDialect, setAggregationDialect] = useState<string>(
    SqlDialectEnum.POSTGRESQL,
  );
  // A pasted table is checked against the source's full table list: one it lacks is cleared and named.
  const [pastedTable, setPastedTable] = useState("");
  const [missingTable, setMissingTable] = useState("");
  /** A column and filters picked on one table name nothing on another, so a new table starts them afresh. */
  const changeSourceTable = (table: string) => {
    if (table !== sourceTable)
      setAggregation((current) => ({
        ...current,
        column: "",
        filters: [],
      }));
    setSourceTable(table);
    setPastedTable("");
    setMissingTable("");
  };
  useEffect(() => {
    if (!pastedTable || !tablesComplete) return;
    if (!selectedTable) {
      setSourceTable("");
      setAggregation((current) => ({ ...current, column: "", filters: [] }));
      setMissingTable(pastedTable);
    }
    setPastedTable("");
  }, [pastedTable, tablesComplete, selectedTable]);

  const [dialects, setDialects] = useState<DialectRow[]>([
    { dialect: SqlDialectEnum.POSTGRESQL, expression: "" },
  ]);
  const [synonyms, setSynonyms] = useState<string[]>([]);
  const [synonymInput, setSynonymInput] = useState("");
  const [instructions, setInstructions] = useState("");
  const [examples, setExamples] = useState<Array<{ value: string }>>([]);
  const [ontologyConcepts, setOntologyConcepts] = useState<string[]>([]);
  // Whether the user added or removed a concept.
  const [conceptsTouched, setConceptsTouched] = useState(false);
  const changeConcepts = (next: string[]) => {
    setConceptsTouched(true);
    setOntologyConcepts(next);
  };
  // A fragment (parameterized) metric's body has no editor here yet. It is kept as
  // loaded and sent back unchanged, so an edit never drops it or turns the metric
  // into an expression metric (update replaces the whole definition).
  const [fragment, setFragment] = useState<FragmentSpec | undefined>(undefined);
  const [compiled, setCompiled] = useState<DialectRow[]>([]);
  // The SQL entries the metric was loaded with: a raw edit of the builder's pair keeps its Trino form in step.
  const [loadedDialects, setLoadedDialects] = useState<DialectRow[]>([]);
  const [conceptInput, setConceptInput] = useState("");
  const [conceptOptions, setConceptOptions] = useState<
    Array<{ value: string; label: string; description?: string }>
  >([]);
  const [conceptLoading, setConceptLoading] = useState(false);
  const [conceptError, setConceptError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);

  const apiClient = useApiClient();

  const handleConceptSearch = useCallback(
    async (text: string) => {
      if (!text.trim() || !namespaceId) {
        setConceptOptions([]);
        return;
      }
      setConceptLoading(true);
      setConceptError(null);
      try {
        const hits = await searchEntities(apiClient, namespaceId, text, {
          kind: "class",
          exclude_ontology_id: "urn:coa:vocab#GovernedMetrics",
          limit: 15,
        });
        setConceptOptions(
          hits.map((h) => ({
            value: h.uri,
            label: h.label,
            description: h.uri,
          })),
        );
      } catch (err) {
        setConceptOptions([]);
        setConceptError(
          err instanceof Error
            ? err.message
            : t("Failed to search ontology classes"),
        );
      } finally {
        setConceptLoading(false);
      }
    },
    [apiClient, namespaceId, t],
  );

  /** Fill the form from a metric record: the stored metric when editing, or a pasted record (E6). */
  const loadRecord = (m: LoadableMetric) => {
    const loadedFragment = m.fragment ?? undefined;
    setName(m.name ?? "");
    setDescription(m.description ?? "");
    setDataSourceId(m.dataSourceId ?? "");
    setSourceTable(m.sourceTable ?? "");
    setDefaultTimeGrain(m.defaultTimeGrain ?? "");
    setUnit(m.unit ?? "");
    setReturnType(m.returnType ?? "");
    setFragment(loadedFragment);
    setLabel(typeof m.label === "string" ? m.label : "");
    const loaded = (m.expression?.dialects ?? []).map((d) => ({
      dialect: normalizeLoadedDialect(d.dialect ?? ""),
      expression: d.expression ?? "",
    }));
    // A fragment metric's dialects are its compiled SQL: shown read-only, never sent back as an expression.
    setDialects(loadedFragment ? [] : loaded);
    setLoadedDialects(loadedFragment ? [] : loaded);
    setCompiled(loadedFragment ? loaded : []);
    // A SELECT the Aggregation builder composed reopens in it; any other SQL is raw (until fragments name their kind).
    const composed = loadedFragment ? null : readComposedDialects(loaded);
    if (composed && composed.aggregation.table === (m.sourceTable ?? "")) {
      setSqlDefinitionMode("aggregation");
      setAggregation({
        aggregate: composed.aggregation.aggregate,
        column: composed.aggregation.column,
        filters: composed.aggregation.filters,
      });
      setAggregationDialect(composed.dialect);
    } else {
      setSqlDefinitionMode("raw");
    }
    // Every field is set, so a second paste never keeps the first one's values.
    setSynonyms([...(m.aiContext?.synonyms ?? [])]);
    setInstructions(m.aiContext?.instructions ?? "");
    setExamples((m.aiContext?.examples ?? []).map((e) => ({ value: e })));
    setOntologyConcepts([...(m.ontologyConcepts ?? [])]);
  };

  useEffect(() => {
    if (isEdit && existingData?.metric) loadRecord(existingData.metric);
  }, [isEdit, existingData]);

  useEffect(() => {
    const stored = graphStored.stored;
    if (!stored) return;
    setName(String(stored.segment.document.name ?? ""));
    setDescription(String(stored.segment.document.description ?? ""));
    if (stored.dataSourceId) setDataSourceId(stored.dataSourceId);
  }, [graphStored.stored]);

  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasteText, setPasteText] = useState("");
  const [pasteError, setPasteError] = useState<string | null>(null);
  const [graphPrefill, setGraphPrefill] = useState<
    StoredGraphMetric | undefined
  >(undefined);
  // A new key remounts the graph form, so a second paste fills it afresh.
  const [pasteKey, setPasteKey] = useState(0);
  const [pasteNote, setPasteNote] = useState<string | null>(null);
  // The paste parser, with its YAML library, is loaded on demand.
  const [definitionPaste, setDefinitionPaste] =
    useState<typeof DefinitionPaste>();
  const [pasteUnavailable, setPasteUnavailable] = useState(false);
  useEffect(() => {
    const load = async () => {
      try {
        setDefinitionPaste(await import("./definition-paste"));
      } catch (err) {
        console.error(
          "MetricForm: the definition reader could not be loaded",
          err,
        );
        setPasteUnavailable(true);
      }
    };
    void load();
  }, []);

  /** Fill the form from a pasted metric record, COA-native segment or Ossie metric. */
  const fillFromPaste = () => {
    if (!definitionPaste) return;
    const { loadableRecord, readDefinition } = definitionPaste;
    const pasted = readDefinition(pasteText);
    if (pasted.kind === "error") {
      setPasteError(t(pasted.message, pasted.values));
      return;
    }
    setPasteNote(null);
    setMissingTable("");
    if (pasted.kind === "record") {
      setGraphPrefill(undefined);
      const record = loadableRecord(pasted.record);
      loadRecord(record);
      setPastedTable(record.sourceTable ?? "");
      setConceptsTouched(true); // a pasted record's concepts are the user's choice
    } else if (pasted.kind === "ossie") {
      const m = pasted.measure;
      setGraphPrefill(undefined);
      setName(m.name);
      setDescription(m.description ?? "");
      // The export names the exporting namespace's source; keep it only when it is one the user can pick here.
      if (usableSources.some((s) => s.sourceId === m.dataSourceId))
        setDataSourceId(m.dataSourceId ?? "");
      setSourceTable(m.table);
      setPastedTable(m.table);
      setSqlDefinitionMode("aggregation");
      setAggregation({ aggregate: m.aggregate, column: m.column, filters: [] });
      setPasteNote(
        t(
          "Filled from an Ossie metric's measure. Its Ossie-only fields are not kept: check the table and dialect.",
        ),
      );
    } else {
      const doc = pasted.segment.document;
      setName(String(doc.name ?? ""));
      setDescription(String(doc.description ?? ""));
      const graph = usableSources.find(isGraphSource);
      if (graph?.sourceId) setDataSourceId(graph.sourceId);
      setGraphPrefill({ segment: pasted.segment, entity: pasted.entity });
      setPasteKey((k) => k + 1);
    }
    setPasteError(null);
    setPasteText("");
    setPasteOpen(false);
  };

  /** A field's label in words, with the record key it fills beside it (E7): "Source table · sourceTable". */
  /** The record key a field fills, shown beside its label (E7): "Source table  · sourceTable". It sits in the
   *  FormField's info slot, outside the <label>, so the label (and the field's accessible name) stays its words. */
  const recordKey = (key: string) => (
    <Box variant="small" display="inline" color="text-body-secondary">
      {t("· {key}", { key })}
    </Box>
  );

  // The server withholds a metric's SQL, source table and fragment body from a
  // caller without source-schema visibility (or when it cannot evaluate that
  // right). Saving such a form would write the blanks back over the stored
  // definition, so the edit is blocked instead.
  const definitionWithheld = useMemo(() => {
    if (!isEdit || !existingData?.metric) return false;
    return isMetricDefinitionWithheld(existingData.metric as MetricDefinition);
  }, [isEdit, existingData]);

  // The server leaves `ontologyConcepts` out both when a metric has none and
  // when the caller's role cannot see them, so the form cannot tell the two
  // apart from the response alone.
  const loadedHadConcepts = Boolean(
    isEdit &&
    existingData?.metric &&
    Object.prototype.hasOwnProperty.call(
      existingData.metric,
      "ontologyConcepts",
    ),
  );

  const handleSubmit = () => {
    setFormError(null);
    setWarnings([]);

    if (definitionWithheld) {
      setFormError(
        t(
          "This metric's definition is hidden for your role, so it can't be edited.",
        ),
      );
      return;
    }

    if (!name.trim()) {
      setFormError(t("Name is required"));
      return;
    }
    if (labelError) {
      setFormError(labelError);
      return;
    }
    if (!description.trim()) {
      setFormError(t("Description is required"));
      return;
    }
    if (!dataSourceId.trim()) {
      setFormError(t("Data source is required"));
      return;
    }
    if (!sourceTable.trim()) {
      setFormError(t("Source table is required"));
      return;
    }
    let validDialects: DialectRow[] = [];
    if (!fragment && sqlDefinitionMode === "aggregation") {
      if (!aggregation.column && aggregation.aggregate !== "COUNT") {
        setFormError(t("Choose the column to aggregate"));
        return;
      }
      validDialects = composeDialects(
        { ...aggregation, table: sourceTable.trim() },
        aggregationDialect,
      );
    } else if (!fragment) {
      const typed = dialects.filter((d) => d.dialect && d.expression.trim());
      validDialects = rawEntriesToSave(typed, loadedDialects).entries;
      if (validDialects.some((d) => !isFullSelectSql(d.expression))) {
        setFormError(
          t(
            "A full SELECT is required, for example SELECT SUM(o.total_amount) FROM orders o.",
          ),
        );
        return;
      }
    }
    const body = metricBody(fragment, validDialects);
    if ("error" in body) {
      setFormError(t(body.error));
      return;
    }

    const input: CreateMetricInput = {
      name: name.trim(),
      description: description.trim(),
      dataSourceId: dataSourceId.trim(),
      sourceTable: sourceTable.trim(),
      ...body,
      ...(defaultTimeGrain && {
        defaultTimeGrain: defaultTimeGrain as TimeGrain,
      }),
      ...(unit.trim() && { unit: unit.trim() }),
      ...(returnType.trim() && { returnType: returnType.trim() }),
      // Sent untrimmed; the service normalizes it.
      ...(label.trim() !== "" && { label }),
    };

    const exList = examples.map((e) => e.value).filter(Boolean);
    if (synonyms.length > 0 || instructions.trim() || exList.length > 0) {
      input.aiContext = {
        ...(synonyms.length > 0 && { synonyms }),
        ...(instructions.trim() && { instructions: instructions.trim() }),
        ...(exList.length > 0 && { examples: exList }),
      };
    }

    // Create: send only a non-empty list. Update: an omitted field keeps the
    // stored concepts, so never send `[]` for a list the user did not change
    // and the response did not carry (it may have been withheld).
    const sendConcepts = isEdit
      ? conceptsTouched || loadedHadConcepts
      : ontologyConcepts.length > 0;
    if (sendConcepts) {
      (input as Record<string, unknown>).ontologyConcepts = ontologyConcepts;
    }

    const mutation = isEdit ? updateMutation : createMutation;
    mutation.mutate(input, {
      onSuccess: (result) => {
        if (result.warnings && result.warnings.length > 0) {
          setWarnings(result.warnings.map((w) => `${w.field}: ${w.message}`));
        }
        navigate(`/namespaces/${namespaceId}/metrics/${result.metric.name}`);
      },
      onError: (err) => {
        setFormError(err.message);
      },
    });
  };

  const isPending = createMutation.isPending || updateMutation.isPending;

  if (sparqlNamed)
    return (
      <Navigate
        replace
        to={`/namespaces/${namespaceId}/graph-metrics/${encodeURIComponent(sparqlNamed.segmentId)}/edit`}
      />
    );

  return (
    <Form
      header={
        <Header
          variant="h1"
          actions={
            !isEdit && !graphEdit ? (
              <Button onClick={() => setPasteOpen(true)}>
                {t("Import or paste a definition")}
              </Button>
            ) : undefined
          }
        >
          {isEdit || graphEdit
            ? t("Edit {name}", { name: editedName })
            : t("Create metric")}
        </Header>
      }
      actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button
            variant="link"
            onClick={() => navigate(`/namespaces/${namespaceId}/metrics`)}
          >
            {t("Cancel")}
          </Button>
          {sqlMode && (
            <Button
              variant="primary"
              onClick={handleSubmit}
              loading={isPending}
              disabled={definitionWithheld || (isEdit && !existingData?.metric)}
            >
              {isEdit ? t("Save changes") : t("Create metric")}
            </Button>
          )}
        </SpaceBetween>
      }
      errorText={formError}
    >
      <SpaceBetween size="l">
        {definitionWithheld && (
          <Alert type="info" data-testid="metric-definition-withheld">
            {t(
              "This metric's definition is hidden for your role, so it can't be edited.",
            )}
          </Alert>
        )}
        {pasteOpen && (
          <Modal
            visible
            onDismiss={() => setPasteOpen(false)}
            header={t("Import or paste a definition")}
            footer={
              <Box float="right">
                <SpaceBetween direction="horizontal" size="xs">
                  <Button variant="link" onClick={() => setPasteOpen(false)}>
                    {t("Cancel")}
                  </Button>
                  <Button
                    variant="primary"
                    onClick={fillFromPaste}
                    loading={!definitionPaste && !pasteUnavailable}
                    disabled={pasteUnavailable}
                  >
                    {t("Fill the form")}
                  </Button>
                </SpaceBetween>
              </Box>
            }
          >
            <FormField
              label={t("Definition (JSON or YAML)")}
              description={t(
                "A metric record, the one metric of a metric-record file, a COA-native segment, or an Ossie metric, in JSON or YAML.",
              )}
              errorText={
                pasteUnavailable
                  ? t(
                      "Pasting is unavailable: the definition reader could not be loaded. Reload the page to try again.",
                    )
                  : pasteError
              }
            >
              <Textarea
                ariaLabel={t("Definition (JSON or YAML)")}
                value={pasteText}
                onChange={({ detail }) => setPasteText(detail.value)}
                rows={12}
              />
            </FormField>
          </Modal>
        )}
        {pasteNote && (
          <Alert type="info" dismissible onDismiss={() => setPasteNote(null)}>
            {pasteNote}
          </Alert>
        )}
        {warnings.length > 0 && (
          <Alert type="warning" dismissible onDismiss={() => setWarnings([])}>
            {warnings.join("; ")}
          </Alert>
        )}

        <Container
          header={<Header variant="h2">{t("Basic information")}</Header>}
        >
          <SpaceBetween size="m">
            <FormField
              label={t("Name")}
              info={recordKey("name")}
              constraintText={t(
                "Alphanumeric and underscores, 1-128 characters",
              )}
            >
              <Input
                value={name}
                name="name"
                ariaLabel={t("Name")}
                onChange={({ detail }) => setName(detail.value)}
                disabled={isEdit || graphEdit}
                placeholder={t("monthly_revenue")}
              />
            </FormField>
            {sqlMode && (
              <FormField
                label={t("Display label (optional)")}
                description={t(
                  "Shown in the console instead of the name. Questions are not matched against it; use synonyms for that.",
                )}
                constraintText={t(
                  "{count}/{max} characters, counted after Unicode NFC normalization",
                  { count: labelLength, max: LABEL_MAX_LENGTH },
                )}
                errorText={labelError}
              >
                <Input
                  value={label}
                  onChange={({ detail }) => setLabel(detail.value)}
                  placeholder={t("Monthly revenue")}
                />
              </FormField>
            )}
            <FormField label={t("Description")} info={recordKey("description")}>
              <Textarea
                value={description}
                name="description"
                ariaLabel={t("Description")}
                onChange={({ detail }) => setDescription(detail.value)}
                placeholder={t(
                  "Total revenue from all orders in a calendar month",
                )}
              />
            </FormField>
          </SpaceBetween>
        </Container>

        <Container header={<Header variant="h2">{t("Source")}</Header>}>
          <SpaceBetween size="m">
            <FormField
              label={t("Data source")}
              info={recordKey("dataSourceId")}
            >
              <Select
                selectedOption={
                  sourceOptions.find((o) => o.value === dataSourceId) ?? null
                }
                onChange={({ detail }) => {
                  const newId = detail.selectedOption.value ?? "";
                  setDataSourceId(newId);
                  if (newId !== dataSourceId) changeSourceTable("");
                }}
                options={sourceOptions}
                disabled={graphEdit}
                placeholder={t("Select a data source")}
                filteringType="auto"
                loadingText={t("Loading sources")}
                empty={t("No sources available")}
              />
            </FormField>
            {sqlMode && (
              <>
                <FormField
                  label={t("Source table")}
                  info={recordKey("sourceTable")}
                  errorText={
                    missingTable
                      ? t(
                          "The pasted table {table} is not one of this source's tables. Choose a table.",
                          { table: missingTable },
                        )
                      : undefined
                  }
                >
                  <Select
                    // The table the form will save shows even before the list arrives.
                    selectedOption={
                      tableOptions.find((o) => o.value === sourceTable) ??
                      (sourceTable
                        ? { value: sourceTable, label: sourceTable }
                        : null)
                    }
                    onChange={({ detail }) =>
                      changeSourceTable(detail.selectedOption.value ?? "")
                    }
                    options={tableOptions}
                    placeholder={t("Select a table")}
                    filteringType="auto"
                    statusType={tablesFetching ? "loading" : "finished"}
                    loadingText={t("Loading tables")}
                    empty={
                      dataSourceId
                        ? t("No tables found for this source")
                        : t("Select a data source first")
                    }
                    disabled={!dataSourceId}
                  />
                </FormField>
                <FormField
                  label={t("Default time grain (optional)")}
                  info={recordKey("defaultTimeGrain")}
                  description={t(
                    "Default time granularity for aggregation (e.g., DAY, MONTH). Used when no grain is specified in a query.",
                  )}
                >
                  <Select
                    selectedOption={
                      timeGrainOptions.find(
                        (o) => o.value === defaultTimeGrain,
                      ) ?? timeGrainOptions[0]
                    }
                    onChange={({ detail }) =>
                      setDefaultTimeGrain(detail.selectedOption.value ?? "")
                    }
                    options={timeGrainOptions}
                  />
                </FormField>
                <FormField
                  label={t("Unit (optional)")}
                  info={recordKey("unit")}
                  description={t(
                    "Unit of measurement for the metric result (e.g., USD, claims, percentage).",
                  )}
                >
                  <Input
                    value={unit}
                    name="unit"
                    ariaLabel={t("Unit (optional)")}
                    onChange={({ detail }) => setUnit(detail.value)}
                    placeholder={t("currency")}
                  />
                </FormField>
                <FormField
                  label={t("Return type (optional)")}
                  info={recordKey("returnType")}
                  description={t(
                    'Data type of the value the metric returns, for example "integer" or "decimal".',
                  )}
                >
                  <Input
                    value={returnType}
                    name="returnType"
                    ariaLabel={t("Return type (optional)")}
                    onChange={({ detail }) => setReturnType(detail.value)}
                    placeholder={t("decimal")}
                  />
                </FormField>
              </>
            )}
          </SpaceBetween>
        </Container>

        {graphEdit ? (
          graphStored.stored ? (
            <GraphMetricForm
              key={segmentId}
              namespaceId={namespaceId ?? ""}
              dataSourceId={dataSourceId}
              name={name}
              description={description}
              stored={graphStored.stored}
              onCreated={(saved) =>
                navigate(
                  `/namespaces/${namespaceId}/graph-metrics/${segmentId}`,
                  {
                    state: {
                      flash: {
                        type: "success",
                        content: t("Graph metric {name} saved.", {
                          name: saved,
                        }),
                      },
                    },
                  },
                )
              }
            />
          ) : graphStored.loaded ? (
            <Alert type="error">
              {t("Graph metric {name} was not found.", {
                name: segmentId ?? "",
              })}
            </Alert>
          ) : graphStored.error ? (
            <Alert type="error">{graphStored.error.message}</Alert>
          ) : null
        ) : graphMode ? (
          <GraphMetricForm
            key={pasteKey}
            prefill={graphPrefill}
            namespaceId={namespaceId ?? ""}
            dataSourceId={dataSourceId}
            name={name}
            description={description}
            onCreated={(created) =>
              navigate(`/namespaces/${namespaceId}/metrics`, {
                state: {
                  flash: {
                    type: "success",
                    content: t("Graph metric {name} created.", {
                      name: created,
                    }),
                  },
                },
              })
            }
          />
        ) : sqlMode ? (
          <>
            {fragment && (
              <Alert type="info" header={t("Parameterized SQL metric")}>
                {t(
                  "This metric's member definition, parameters and dimensions are read-only here. Saving updates its metadata. Use the metrics API to change the definition.",
                )}
              </Alert>
            )}
            {fragment ? (
              // A server that returns no compiled SQL gets no empty box.
              compiled.length > 0 && (
                <Container
                  header={
                    <Header
                      variant="h2"
                      description={t(
                        "The SQL this metric's fragment compiles to. Read-only: it follows the fragment.",
                      )}
                    >
                      {t("Compiled SQL")}
                    </Header>
                  }
                >
                  <SpaceBetween size="s">
                    {compiled.map((d) => (
                      <div key={d.dialect}>
                        <Box variant="awsui-key-label">{d.dialect}</Box>
                        <Box variant="code">
                          <pre className="coa-definition-text">
                            {d.expression}
                          </pre>
                        </Box>
                      </div>
                    ))}
                  </SpaceBetween>
                </Container>
              )
            ) : (
              <SqlDefinition
                mode={sqlDefinitionMode}
                onMode={setSqlDefinitionMode}
                table={sourceTable}
                aggregation={aggregation}
                onAggregation={setAggregation}
                dialect={aggregationDialect}
                onDialect={setAggregationDialect}
                dialects={dialects}
                onDialects={setDialects}
                droppedTrinoFor={(() => {
                  const plan = rawEntriesToSave(
                    dialects.filter((d) => d.dialect && d.expression.trim()),
                    loadedDialects,
                  );
                  return plan.droppedTrino
                    ? plan.entries[0].dialect
                    : undefined;
                })()}
                dialectOptions={DIALECT_OPTIONS}
                columns={columnOptions}
                columnsLoading={columnsFetching}
              />
            )}

            <Container
              header={
                <Header variant="h2">{t("AI Context (optional)")}</Header>
              }
            >
              <SpaceBetween size="m">
                <FormField
                  label={t("Synonyms")}
                  info={recordKey("aiContext.synonyms")}
                  description={t(
                    "Alternative names users might use when asking about this metric.",
                  )}
                >
                  <SpaceBetween size="xs">
                    <Grid gridDefinition={[{ colspan: 10 }, { colspan: 2 }]}>
                      <Input
                        value={synonymInput}
                        onChange={({ detail }) => setSynonymInput(detail.value)}
                        placeholder={t("Add synonym and press Enter")}
                        onKeyDown={({ detail }) => {
                          if (isSubmitEnter(detail) && synonymInput.trim()) {
                            setSynonyms([...synonyms, synonymInput.trim()]);
                            setSynonymInput("");
                          }
                        }}
                      />
                      <Button
                        onClick={() => {
                          if (synonymInput.trim()) {
                            setSynonyms([...synonyms, synonymInput.trim()]);
                            setSynonymInput("");
                          }
                        }}
                      >
                        {t("Add")}
                      </Button>
                    </Grid>
                    {synonyms.length > 0 && (
                      <SpaceBetween direction="horizontal" size="xs">
                        {synonyms.map((s, i) => (
                          <Button
                            key={i}
                            variant="inline-link"
                            onClick={() =>
                              setSynonyms(
                                synonyms.filter((_, idx) => idx !== i),
                              )
                            }
                          >
                            {s} ✕
                          </Button>
                        ))}
                      </SpaceBetween>
                    )}
                  </SpaceBetween>
                </FormField>
                <FormField
                  label={t("Instructions")}
                  info={recordKey("aiContext.instructions")}
                  description={t(
                    "Guidance for the AI on when and how to use this metric.",
                  )}
                >
                  <Textarea
                    value={instructions}
                    onChange={({ detail }) => setInstructions(detail.value)}
                    placeholder={t("Use with order_date as time dimension.")}
                    rows={3}
                  />
                </FormField>
                <FormField
                  label={t("Examples")}
                  info={recordKey("aiContext.examples")}
                  description={t(
                    "Example natural language questions this metric answers.",
                  )}
                >
                  <AttributeEditor
                    items={examples}
                    onAddButtonClick={() =>
                      setExamples([...examples, { value: "" }])
                    }
                    onRemoveButtonClick={({ detail }) => {
                      const updated = [...examples];
                      updated.splice(detail.itemIndex, 1);
                      setExamples(updated);
                    }}
                    addButtonText={t("Add example")}
                    removeButtonText={t("Remove")}
                    definition={[
                      {
                        label: t("Question"),
                        control: (item, itemIndex) => (
                          <Input
                            value={item.value}
                            onChange={({ detail }) => {
                              const updated = [...examples];
                              updated[itemIndex] = { value: detail.value };
                              setExamples(updated);
                            }}
                            placeholder={t(
                              "What was the total revenue last month?",
                            )}
                          />
                        ),
                      },
                    ]}
                  />
                </FormField>
              </SpaceBetween>
            </Container>

            <Container
              header={
                <Header variant="h2">{t("Ontology Links (optional)")}</Header>
              }
            >
              <FormField
                label={t("Ontology classes")}
                info={recordKey("ontologyConcepts")}
                description={t(
                  "Search for classes from your ontology to link to this metric.",
                )}
                errorText={conceptError}
              >
                <SpaceBetween size="xs">
                  <Autosuggest
                    value={conceptInput}
                    onChange={({ detail }) => setConceptInput(detail.value)}
                    onLoadItems={({ detail }) =>
                      handleConceptSearch(detail.filteringText)
                    }
                    onSelect={({ detail }) => {
                      const uri = detail.value;
                      if (uri && !ontologyConcepts.includes(uri)) {
                        changeConcepts([...ontologyConcepts, uri]);
                      }
                      setConceptInput("");
                    }}
                    options={conceptOptions}
                    statusType={conceptLoading ? "loading" : "finished"}
                    placeholder={t("Type to search classes…")}
                    empty={t("No classes found")}
                    loadingText={t("Searching…")}
                    filteringType="manual"
                    enteredTextLabel={(value) => t('Use: "{value}"', { value })}
                  />
                  {ontologyConcepts.length > 0 && (
                    <SpaceBetween direction="horizontal" size="xs">
                      {ontologyConcepts.map((c, i) => (
                        <Button
                          key={i}
                          variant="inline-link"
                          onClick={() =>
                            changeConcepts(
                              ontologyConcepts.filter((_, idx) => idx !== i),
                            )
                          }
                        >
                          {c.includes("/") ? c.split("/").pop() : c} ✕
                        </Button>
                      ))}
                    </SpaceBetween>
                  )}
                </SpaceBetween>
              </FormField>
            </Container>
          </>
        ) : null}
      </SpaceBetween>
    </Form>
  );
};
