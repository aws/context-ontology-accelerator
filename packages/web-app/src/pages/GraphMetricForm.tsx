// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useMemo, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import {
  useCreateGraphMetric,
  useSaveMeasuredMetric,
} from "../api-hooks/use-graph-metric";
import {
  useCoaNativeExport,
  useReadCoaNativeExport,
  useOntologyVocabulary,
  type StoredGraphMetric,
} from "../api-hooks/use-graph-definitions";
import {
  editedSegmentDocument,
  MemberDatasetError,
  entityNameTaken,
  measuredMetricRequests,
  measuredNameTaken,
  objectOf,
  segmentModelBody,
  segmentDocOf,
  segmentReplaceBody,
  serverStrip,
  textOf,
  type GovernedDocument,
  type SegmentModelInput,
  type GraphEntityInput,
  type GraphParameterInput,
} from "./graph-metric-documents";
import {
  GraphMetricRefusal,
  MeasuredSaveIncomplete,
  fieldError,
  type GraphMetricField,
} from "./graph-metric-errors";
import { sparqlText } from "./graph-metric-definition";
import {
  PARAMETER_TYPE,
  builderParameters,
  builderTree,
  canonical,
  conditionPath,
  conditionsFromTree,
  freshVariable,
  isFullSelect,
  localName,
  measureChoices,
  newCondition,
  pathChoices,
  rawSelect,
  segmentQuery,
  takenNames,
  type Comparator,
  type Condition,
  type Measure,
  type ParameterDoc,
} from "./sparql-segment-builder";
import { useAppI18n } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";
import { isOneOf } from "@utils/type-guards";
import {
  entityDocs,
  parameterInput,
  rawParameter,
  snakeName,
  withPrefill,
} from "./graph-metric-form-state";
import {
  GraphAggregationFields,
  GraphMetricConditionRow,
  GraphRawFields,
} from "./graph-metric-form-fields";
import "./pages.css";

const MODES: readonly Mode[] = ["aggregation", "raw"];

/** The server's segment description bound (libs/common segments DESCRIPTION_MAX). */
const DESCRIPTION_MAX = 2048;
const OTHER_CLASS = "__other__";
const RAW_NEEDS_SELECT: AppMessage =
  "Raw SPARQL needs a full SELECT … WHERE { … }. To build from conditions, use Aggregation.";
/** The comparisons a parameter may declare (libs/common segments COMPARISON_OPERATORS). */
const PARAMETER_OPERATORS = new Set([">", ">=", "<", "<=", "="]);

type Mode = "aggregation" | "raw";

/** The graph (SPARQL) part of the Create metric page: Aggregation builds a segment from its
 *  member class and conditions; Raw SPARQL takes a full SELECT. With `stored`, the form edits that metric in its
 *  own mode, prefilled. */
export const GraphMetricForm: React.FC<{
  namespaceId: string;
  dataSourceId: string;
  name: string;
  description: string;
  stored?: StoredGraphMetric;
  /** A pasted segment: the form opens filled from it, and saving creates a new metric. */
  prefill?: StoredGraphMetric;
  onCreated: (name: string) => void;
}> = ({
  namespaceId,
  dataSourceId,
  name,
  description,
  stored,
  prefill,
  onCreated,
}) => {
  const { t } = useAppI18n();
  const { data: exported } = useCoaNativeExport(namespaceId);
  const vocabulary = useOntologyVocabulary(namespaceId);
  const createMutation = useCreateGraphMetric(namespaceId);
  const saveMeasured = useSaveMeasuredMetric(namespaceId);
  const readExport = useReadCoaNativeExport(namespaceId);
  const [reading, setReading] = useState(false);

  // What the form opens with: the metric being edited, or a pasted one.
  const seed = stored ?? prefill;
  const storedDoc = segmentDocOf(seed?.segment.document);
  const storedTree = storedDoc?.body?.sparql;
  const storedParameters = useMemo(
    () => storedDoc?.parameters ?? [],
    [storedDoc],
  );
  const [initial] = useState(() => {
    const builder = storedTree
      ? conditionsFromTree(storedTree, storedParameters)
      : null;
    const rawText = storedTree
      ? rawSelect(storedTree, sparqlText({ sparql: storedTree }) ?? "")
      : "";
    return {
      builder,
      rawText,
      rawParameters: storedParameters.map(parameterInput),
    };
  });

  const [mode, setMode] = useState<Mode>(
    seed && !initial.builder ? "raw" : "aggregation",
  );
  const storedEntity = seed?.entity ? entityDocs([seed.entity])[0] : undefined;
  const [classChoice, setClassChoice] = useState(storedEntity?.classIri ?? "");
  const [otherClass, setOtherClass] = useState("");
  // Null until the user types one: the new entity is then named after its class.
  const [entityName, setEntityName] = useState<string | null>(null);
  const [measure, setMeasure] = useState<Measure>({ agg: "COUNT" });
  const [conditions, setConditions] = useState<Condition[]>(
    initial.builder?.conditions ?? [],
  );
  const [rawText, setRawText] = useState(initial.rawText);
  const [rawMember, setRawMember] = useState(
    storedTree?.memberVariable ?? "member",
  );
  const [rawParameters, setRawParameters] = useState<GraphParameterInput[]>(
    initial.rawParameters,
  );
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<
    Partial<Record<GraphMetricField, string>>
  >({});

  const entities = useMemo(
    () => entityDocs(exported?.documents ?? []),
    [exported],
  );
  // A pasted segment without its entity names the entity by id: take that entity's class once it is known.
  const prefillEntityId = textOf(
    objectOf(prefill?.segment.document.scope)?.entityId,
  );
  useEffect(() => {
    if (classChoice || !prefillEntityId) return;
    const known = entities.find((e) => e.key === prefillEntityId);
    if (known) setClassChoice(known.classIri);
  }, [classChoice, prefillEntityId, entities]);
  const classIri =
    classChoice === OTHER_CLASS ? otherClass.trim() : classChoice;
  // An edit keeps its own entity; a new metric, pasted or not, uses this namespace's entity for the class.
  const existing = stored
    ? storedEntity
    : entities.find((e) => e.classIri === classIri);
  const builderMember =
    existing?.memberVariable ?? storedTree?.memberVariable ?? "member";
  const memberVariable = mode === "raw" ? rawMember.trim() : builderMember;
  const entity: GraphEntityInput = existing
    ? { kind: "existing", entityId: existing.key, memberVariable }
    : {
        kind: "new",
        name: (entityName ?? snakeName(classIri)).trim(),
        classIri,
        memberVariable,
      };

  const labelOf = useMemo(() => {
    const labels = new Map(
      [...vocabulary.classes, ...vocabulary.properties].map((x) => [
        x.uri,
        x.label,
      ]),
    );
    return (iri: string) => labels.get(iri) ?? localName(iri);
  }, [vocabulary.classes, vocabulary.properties]);

  const classOptions = useMemo(() => {
    const seen = new Set<string>();
    const options: Array<{
      value: string;
      label: string;
      description?: string;
    }> = [];
    for (const uri of [
      ...entities.map((e) => e.classIri),
      ...vocabulary.classes.map((c) => c.uri),
      ...(storedEntity ? [storedEntity.classIri] : []),
    ]) {
      if (!uri || seen.has(uri)) continue;
      seen.add(uri);
      options.push({ value: uri, label: labelOf(uri), description: uri });
    }
    return [...options, { value: OTHER_CLASS, label: t("Other class IRI…") }];
  }, [entities, vocabulary.classes, storedEntity, labelOf, t]);

  const paths = useMemo(() => {
    const choices = pathChoices(classIri, vocabulary.properties);
    for (const c of conditions) {
      const path = conditionPath(c);
      if (!choices.some((p) => canonical(p.path) === canonical(path)))
        choices.push({
          path,
          label: path.map(labelOf).join(" › "),
          valueKind: c.valueKind,
        });
    }
    return choices;
  }, [classIri, vocabulary.properties, conditions, labelOf]);
  const pathOptions = paths.map((p) => ({
    value: canonical(p.path),
    label: p.label,
  }));
  const optionsFor = (agg: Measure["agg"]) =>
    measureChoices(classIri, vocabulary.properties, agg).map((p) => ({
      value: p.uri,
      label: p.label,
    }));
  const measureOptions = optionsFor(measure.agg);
  // SUM and AVG leave out double and float properties: say so when the class has any.
  const inexactLeftOut =
    measureOptions.length <
    measureChoices(classIri, vocabulary.properties).length;

  const state = { memberVariable: builderMember, conditions };
  const tree = builderTree(state);
  const parameters = builderParameters(state);
  const preview = segmentQuery(classIri, tree, parameters, measure);

  const setCondition = (index: number, next: Condition) =>
    setConditions((rows) => rows.map((row, i) => (i === index ? next : row)));
  const others = (index: number) => ({
    memberVariable: builderMember,
    conditions: conditions.filter((_, i) => i !== index),
  });
  const choosePath = (index: number | null, key: string) => {
    const choice = paths.find((p) => canonical(p.path) === key);
    if (!choice) return;
    const base = index === null ? state : others(index);
    const next = newCondition(base, choice.path, choice.valueKind);
    if (index === null) setConditions((rows) => [...rows, next]);
    else setCondition(index, next);
  };
  const chooseComparator = (index: number, comparator: Comparator) => {
    const c = conditions[index];
    if (c.value.kind !== "parameter") {
      setCondition(index, { ...c, comparator });
      return;
    }
    const p = c.value.parameter;
    const follows = p.operator === undefined || p.operator === c.comparator;
    const parameter =
      p.type === "number" && follows && PARAMETER_OPERATORS.has(comparator)
        ? { ...p, operator: comparator }
        : p;
    setCondition(index, {
      ...c,
      comparator,
      value: { kind: "parameter", parameter },
    });
  };
  const compareWith = (index: number, kind: "value" | "parameter") => {
    const c = conditions[index];
    if (kind === "value") {
      setCondition(index, { ...c, value: { kind: "value", text: "" } });
      return;
    }
    const type = PARAMETER_TYPE[c.valueKind];
    const taken = takenNames(state);
    const parameter: ParameterDoc = {
      name: freshVariable(`${localName(c.property)}Value`, taken),
      type,
      ...(type === "number" && PARAMETER_OPERATORS.has(c.comparator)
        ? { operator: c.comparator }
        : {}),
      ...(type === "entity" ? { entityClass: "" } : {}),
    };
    setCondition(index, { ...c, value: { kind: "parameter", parameter } });
  };
  const setParameter = (index: number, patch: Partial<ParameterDoc>) => {
    const c = conditions[index];
    if (c.value.kind !== "parameter") return;
    setCondition(index, {
      ...c,
      value: {
        kind: "parameter",
        parameter: { ...c.value.parameter, ...patch },
      },
    });
  };

  const fail = (text: string, field?: GraphMetricField) => {
    setError(text);
    setFieldErrors(field ? { [field]: text } : {});
  };

  const aggregationProblem = (): string | null => {
    if (!classIri) return t("Choose the member class.");
    if (conditions.length === 0) return t("Add at least one condition.");
    if (measure.agg !== "COUNT" && !measure.property)
      return t("Choose the property to measure.");
    for (const c of conditions) {
      if (c.value.kind === "parameter" && !c.value.parameter.name.trim())
        return t("Every parameter needs a name.");
      if (c.value.kind === "value" && !c.value.text.trim())
        return t("Every condition needs a value or a parameter.");
    }
    return null;
  };

  const submit = () => {
    if (!name.trim()) {
      setError(t("Name is required"));
      return;
    }
    // Counted in code points, as the server counts them: an emoji is one character, not two.
    if ([...serverStrip(description)].length > DESCRIPTION_MAX) {
      setError(
        t("Description is longer than {max} characters", {
          max: DESCRIPTION_MAX,
        }),
      );
      return;
    }
    setError(null);
    setFieldErrors({});
    let edit: {
      parameters: Array<Record<string, unknown>>;
      sparql: Record<string, unknown>;
    };
    if (mode === "raw") {
      if (!isFullSelect(rawText)) {
        fail(t(RAW_NEEDS_SELECT), "text");
        return;
      }
      if (
        stored &&
        rawText === initial.rawText &&
        canonical(rawParameters) === canonical(initial.rawParameters) &&
        serverStrip(description) ===
          serverStrip(String(stored.segment.document.description ?? ""))
      ) {
        onCreated(name.trim());
        return;
      }
      edit = {
        parameters: rawParameters.map((r) => rawParameter(r, storedParameters)),
        sparql: { languageVersion: "1.1", memberVariable, text: rawText },
      };
    } else {
      const problem = aggregationProblem();
      if (problem) {
        fail(problem);
        return;
      }
      edit = { parameters: [...parameters], sparql: { ...tree } };
      if (!stored && measure.agg !== "COUNT") {
        void saveMeasure(edit);
        return;
      }
    }
    const body = stored
      ? (() => {
          const document = editedSegmentDocument(stored.segment.document, {
            description,
            ...edit,
          });
          return canonical(document) === canonical(stored.segment.document)
            ? null
            : segmentReplaceBody(dataSourceId, stored.segment.key, document);
        })()
      : withPrefill(
          segmentModelBody({
            dataSourceId,
            name: name.trim(),
            description,
            entity,
            ...edit,
          }),
          prefill,
          description,
          edit,
        );
    if (body === null) {
      onCreated(name.trim());
      return;
    }
    send(body);
  };

  /** A measured metric is saved from the namespace as it is now: the name is checked and the requests are built
   *  from a fresh read, and every refusal of a taken name reads the same, whoever can see the record. */
  const saveMeasure = async (
    edit: Pick<SegmentModelInput, "parameters" | "sparql">,
  ) => {
    if (measure.agg === "COUNT") return;
    const metric = name.trim();
    const taken = t(
      "A metric named {name}, or its segment {segment}, already exists.",
      { name: metric, segment: `${metric}_segment` },
    );
    setReading(true);
    let documents: GovernedDocument[] | null;
    try {
      documents = (await readExport()).documents;
    } catch {
      documents = null;
    }
    setReading(false);
    if (!documents) {
      fail(
        t(
          "The namespace's definitions could not be read, so nothing was saved. Try again.",
        ),
      );
      return;
    }
    if (measuredNameTaken(metric, documents)) {
      fail(taken);
      return;
    }
    if (entity.kind === "new" && entityNameTaken(entity.name, documents)) {
      fail(
        t(
          "An entity named {name}, or its dataset {dataset}, already exists. Name the new entity differently.",
          { name: entity.name, dataset: `${entity.name}_members` },
        ),
        "entityName",
      );
      return;
    }
    const range = vocabulary.properties.find(
      (p) => p.uri === measure.property,
    )?.range;
    let plan: ReturnType<typeof measuredMetricRequests>;
    try {
      plan = measuredMetricRequests(
        {
          dataSourceId,
          name: metric,
          description,
          entity,
          ...edit,
          measure: { ...measure, range },
        },
        documents,
      );
    } catch (err) {
      if (!(err instanceof MemberDatasetError)) throw err;
      fail(
        err.reason === "noClass"
          ? t(
              "The property can't be added: {entity} has no class, so no member dataset is known.",
              { entity: err.entity },
            )
          : t(
              "The property can't be added: {entity} needs exactly one readable member dataset.",
              { entity: err.entity },
            ),
      );
      return;
    }
    const refusal = (err: Error) => {
      if (!(err instanceof GraphMetricRefusal)) return err.message;
      if (err.code === "duplicate_name") return taken;
      if (err.code === "in_use")
        return t(
          "The namespace changed while saving. Save again: the form reads it afresh.",
        );
      return fieldError(err.code, err.message, t).text;
    };
    saveMeasured.mutate(
      plan.requests.map((r) => withPrefill(r, prefill, description, edit)),
      {
        onSuccess: () => onCreated(metric),
        onError: (err) => {
          const why = refusal(
            err instanceof MeasuredSaveIncomplete ? err.cause : err,
          );
          fail(
            err instanceof MeasuredSaveIncomplete && plan.widened
              ? t(
                  "{field} was added to the dataset {dataset}, but the metric was not saved: {reason}",
                  { ...plan.widened, reason: why },
                )
              : why,
          );
        },
      },
    );
  };

  const send = (body: ReturnType<typeof segmentModelBody>) =>
    createMutation.mutate(body, {
      onSuccess: () => onCreated(name.trim()),
      onError: (err) => {
        if (!(err instanceof GraphMetricRefusal)) {
          setError(err.message);
          return;
        }
        const shown = fieldError(err.code, err.message, t);
        setError(shown.text);
        if (shown.field) setFieldErrors({ [shown.field]: shown.text });
      },
    });

  const switchMode = (next: Mode) => {
    if (
      next === "raw" &&
      mode === "aggregation" &&
      !rawText.trim() &&
      conditions.length
    )
      setRawText(rawSelect(tree, sparqlText({ sparql: tree }) ?? ""));
    setMode(next);
    setError(null);
    setFieldErrors({});
  };

  return (
    <Container
      header={
        <Header
          variant="h2"
          description={t(
            "A graph metric is a segment: the members of a class that match conditions. The metric service checks it before saving.",
          )}
        >
          {t("Graph (SPARQL) definition")}
        </Header>
      }
    >
      <SpaceBetween size="m">
        {vocabulary.error && (
          <Alert type="error">
            <SpaceBetween size="s">
              <Box>
                {t(
                  "The ontology could not be loaded: {message}. Retry to load the class and property choices.",
                  { message: vocabulary.error.message },
                )}
              </Box>
              <Button
                onClick={() => void vocabulary.retry()}
                loading={vocabulary.isLoading}
              >
                {t("Retry")}
              </Button>
            </SpaceBetween>
          </Alert>
        )}
        <FormField label={t("Definition")}>
          <SegmentedControl
            label={t("Definition mode")}
            selectedId={mode}
            onChange={({ detail }) => {
              if (isOneOf(MODES, detail.selectedId))
                switchMode(detail.selectedId);
            }}
            options={[
              { id: "aggregation", text: t("Aggregation") },
              { id: "raw", text: t("Raw SPARQL") },
            ]}
          />
        </FormField>
        <FormField
          label={t("Member class")}
          description={t("The class whose members the metric selects.")}
          errorText={
            classChoice === OTHER_CLASS ? undefined : fieldErrors.classIri
          }
        >
          <Select
            data-testid="graph-member-class"
            ariaLabel={t("Member class")}
            selectedOption={
              classOptions.find((o) => o.value === classChoice) ?? null
            }
            onChange={({ detail }) => {
              // Conditions walk the old class's properties: a new class starts them afresh.
              setClassChoice(detail.selectedOption.value ?? "");
              setConditions([]);
              setMeasure({ agg: "COUNT" });
            }}
            options={classOptions}
            filteringType="auto"
            disabled={!!stored}
            placeholder={t("Choose a class")}
            statusType={vocabulary.isLoading ? "loading" : "finished"}
            loadingText={t("Loading classes")}
          />
        </FormField>
        {classChoice === OTHER_CLASS && (
          <FormField
            label={t("Member class IRI")}
            description={t(
              "The rdf:type of the entity's members in the graph, for example https://example.test/affinity/schema/Household.",
            )}
            // A refusal of the class belongs to the IRI the user typed.
            errorText={fieldErrors.classIri}
          >
            <Input
              ariaLabel={t("Member class IRI")}
              value={otherClass}
              onChange={({ detail }) => {
                // As a class chosen from the list does: the old class's properties no longer apply.
                if (detail.value.trim() !== otherClass.trim()) {
                  setConditions([]);
                  setMeasure({ agg: "COUNT" });
                }
                setOtherClass(detail.value);
              }}
              placeholder={t("Paste the class IRI")}
            />
          </FormField>
        )}
        {!stored && !existing && (classIri || classChoice === OTHER_CLASS) && (
          <FormField
            label={t("New entity name")}
            description={t(
              "A name for the kind of member, for example household.",
            )}
            errorText={fieldErrors.entityName}
          >
            <Input
              ariaLabel={t("New entity name")}
              value={entityName ?? snakeName(classIri)}
              onChange={({ detail }) => setEntityName(detail.value)}
              placeholder={t("Name the entity")}
            />
          </FormField>
        )}
        {mode === "aggregation" ? (
          <GraphAggregationFields
            vocabularyUnavailable={!!vocabulary.error || vocabulary.isLoading}
            stored={!!stored}
            measure={measure}
            setMeasure={setMeasure}
            optionsFor={optionsFor}
            measureOptions={measureOptions}
            inexactLeftOut={inexactLeftOut}
            conditionRows={conditions.map((c, i) => (
              <GraphMetricConditionRow
                key={i}
                c={c}
                i={i}
                pathOptions={pathOptions}
                choosePath={choosePath}
                chooseComparator={chooseComparator}
                compareWith={compareWith}
                setCondition={setCondition}
                setParameter={setParameter}
                remove={() =>
                  setConditions((rows) => rows.filter((_, j) => j !== i))
                }
                t={t}
              />
            ))}
            addCondition={(key) => choosePath(null, key)}
            pathOptions={pathOptions}
            classIri={classIri}
            preview={preview}
            t={t}
          />
        ) : (
          <GraphRawFields
            rawMember={rawMember}
            setRawMember={setRawMember}
            rawText={rawText}
            setRawText={setRawText}
            rawParameters={rawParameters}
            setRawParameters={setRawParameters}
            fieldErrors={fieldErrors}
            t={t}
          />
        )}
        {error && <Alert type="error">{error}</Alert>}
        <Box float="right">
          <Button
            variant="primary"
            onClick={submit}
            loading={
              createMutation.isPending || saveMeasured.isPending || reading
            }
          >
            {stored ? t("Save changes") : t("Create graph metric")}
          </Button>
        </Box>
      </SpaceBetween>
    </Container>
  );
};
