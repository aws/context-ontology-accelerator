// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Textarea from "@cloudscape-design/components/textarea";
import type {
  GraphParameterInput,
  GraphParameterType,
} from "./graph-metric-documents";
import type { GraphMetricField } from "./graph-metric-errors";
import {
  COMPARATORS,
  MEASURE_AGGS,
  canonical,
  compareKinds,
  conditionPath,
  literalDatatype,
  type Comparator,
  type Condition,
  type ConditionValue,
  type Measure,
  type ParameterDoc,
  type ValueKind,
} from "./sparql-segment-builder";
import type { AppTranslate } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";
import { isOneOf } from "@utils/type-guards";
interface Choice {
  value: string;
  label: string;
}
const COMPARE_WITH: readonly ConditionValue["kind"][] = ["value", "parameter"];

const TYPE_OPTIONS: Array<{ value: GraphParameterType; label: AppMessage }> = [
  { value: "number", label: "Number" },
  { value: "enum", label: "Enum" },
  { value: "entity", label: "Entity (IRI)" },
];
const PARAMETER_TYPES: readonly GraphParameterType[] = TYPE_OPTIONS.map(
  (o) => o.value,
);

const EMPTY_PARAMETER: GraphParameterInput = { name: "", type: "number" };
const AGG_LABELS: Record<(typeof MEASURE_AGGS)[number], AppMessage> = {
  COUNT: "COUNT of members",
  SUM: "SUM of a property",
  AVG: "AVG of a property",
  MIN: "MIN of a property",
  MAX: "MAX of a property",
};

const COMPARATOR_CHOICES: Record<ValueKind, Comparator[]> = {
  iri: ["="],
  number: [...COMPARATORS],
  text: ["=", "!="],
};

function parameterControls(
  row: GraphParameterInput,
  change: (patch: Partial<GraphParameterInput>) => void,
  t: AppTranslate,
  error?: string,
): React.ReactNode[] {
  const numeric = row.type === "number";
  const typeOptions = TYPE_OPTIONS.map((o) => ({ ...o, label: t(o.label) }));
  const classLabel =
    row.type === "enum" ? t("Allowed values") : t("Entity class IRI");
  const text = (
    label: string,
    key: "name" | "minimum" | "maximum" | "default" | "operator",
    enabled = true,
  ) => (
    <FormField
      key={key}
      label={label}
      errorText={key === "name" ? error : undefined}
    >
      <Input
        ariaLabel={label}
        value={row[key] ?? ""}
        disabled={!enabled}
        onChange={({ detail }) => change({ [key]: detail.value })}
      />
    </FormField>
  );
  return [
    text(t("Parameter name"), "name"),
    <FormField key="type" label={t("Type")}>
      <Select
        selectedOption={typeOptions.find((o) => o.value === row.type) ?? null}
        onChange={({ detail }) => {
          const type = detail.selectedOption.value;
          if (isOneOf(PARAMETER_TYPES, type)) change({ type });
        }}
        options={typeOptions}
      />
    </FormField>,
    text(t("Minimum"), "minimum", numeric),
    text(t("Maximum"), "maximum", numeric),
    text(t("Default"), "default"),
    text(t("Operator"), "operator", numeric),
    <FormField key="class" label={classLabel}>
      <Input
        ariaLabel={classLabel}
        value={
          row.type === "enum"
            ? (row.allowedValues ?? []).join(", ")
            : (row.entityClass ?? "")
        }
        disabled={numeric}
        onChange={({ detail }) =>
          change(
            row.type === "enum"
              ? {
                  allowedValues: detail.value
                    .split(",")
                    .map((v) => v.trim())
                    .filter(Boolean),
                }
              : { entityClass: detail.value },
          )
        }
      />
    </FormField>,
  ];
}

export function GraphMetricConditionRow({
  c,
  i,
  pathOptions,
  choosePath,
  chooseComparator,
  compareWith,
  setCondition,
  setParameter,
  remove,
  t,
}: {
  c: Condition;
  i: number;
  pathOptions: readonly Choice[];
  choosePath: (index: number, key: string) => void;
  chooseComparator: (index: number, comparator: Comparator) => void;
  compareWith: (index: number, kind: ConditionValue["kind"]) => void;
  setCondition: (index: number, next: Condition) => void;
  setParameter: (index: number, patch: Partial<ParameterDoc>) => void;
  remove: () => void;
  t: AppTranslate;
}) {
  const comparatorOptions = COMPARATOR_CHOICES[c.valueKind].map((v) => ({
    value: v,
    label: c.valueKind === "iri" ? t("is") : v,
  }));
  // A stored condition keeps its own kind on show, even one the builder no longer offers (a number value).
  const offered = new Set([...compareKinds(c.valueKind), c.value.kind]);
  const compareLabels: Record<ConditionValue["kind"], string> = {
    value: t("a value"),
    parameter: t("a parameter"),
  };
  const compareOptions = COMPARE_WITH.filter((kind) => offered.has(kind)).map(
    (kind) => ({ value: kind, label: compareLabels[kind] }),
  );
  const valuePlaceholder: Record<ValueKind, AppMessage> = {
    iri: "The related item's IRI",
    number: "A number",
    text: "Text",
  };
  const p = c.value.kind === "parameter" ? c.value.parameter : null;
  return (
    <Container key={i} variant="stacked">
      <SpaceBetween size="s">
        <ColumnLayout columns={3}>
          <FormField label={t("Property")}>
            <Select
              data-testid={`graph-condition-${i}-property`}
              ariaLabel={t("Property")}
              selectedOption={
                pathOptions.find(
                  (o) => o.value === canonical(conditionPath(c)),
                ) ?? null
              }
              onChange={({ detail }) =>
                choosePath(i, detail.selectedOption.value ?? "")
              }
              options={pathOptions}
              filteringType="auto"
            />
          </FormField>
          <FormField label={t("Comparator")}>
            <Select
              data-testid={`graph-condition-${i}-comparator`}
              ariaLabel={t("Comparator")}
              selectedOption={
                comparatorOptions.find((o) => o.value === c.comparator) ?? null
              }
              onChange={({ detail }) => {
                const comparator = detail.selectedOption.value;
                if (isOneOf(COMPARATORS, comparator))
                  chooseComparator(i, comparator);
              }}
              options={comparatorOptions}
            />
          </FormField>
          <FormField label={t("Compare with")}>
            <Select
              data-testid={`graph-condition-${i}-compare`}
              ariaLabel={t("Compare with")}
              selectedOption={
                compareOptions.find((o) => o.value === c.value.kind) ?? null
              }
              onChange={({ detail }) => {
                const kind = detail.selectedOption.value;
                if (isOneOf(COMPARE_WITH, kind)) compareWith(i, kind);
              }}
              options={compareOptions}
            />
          </FormField>
        </ColumnLayout>
        {c.value.kind === "value" ? (
          <FormField label={t("Value")}>
            <Input
              ariaLabel={t("Value")}
              value={c.value.text}
              placeholder={t(valuePlaceholder[c.valueKind])}
              onChange={({ detail }) =>
                setCondition(i, {
                  ...c,
                  value: {
                    kind: "value",
                    text: detail.value,
                    // A number is typed from its digits; any other value keeps its stored type.
                    datatype:
                      c.valueKind === "number"
                        ? literalDatatype(detail.value)
                        : c.value.kind === "value"
                          ? c.value.datatype
                          : undefined,
                  },
                })
              }
            />
          </FormField>
        ) : (
          p && (
            <ColumnLayout columns={4}>
              <FormField label={t("Parameter name")}>
                <Input
                  ariaLabel={t("Parameter name")}
                  value={p.name}
                  onChange={({ detail }) =>
                    setParameter(i, { name: detail.value })
                  }
                />
              </FormField>
              <FormField label={t("Default")}>
                <Input
                  ariaLabel={t("Default")}
                  value={p.default ?? ""}
                  onChange={({ detail }) =>
                    setParameter(i, { default: detail.value })
                  }
                />
              </FormField>
              {p.type === "number" && (
                <>
                  <FormField label={t("Minimum")}>
                    <Input
                      ariaLabel={t("Minimum")}
                      value={p.minimum ?? ""}
                      onChange={({ detail }) =>
                        setParameter(i, { minimum: detail.value })
                      }
                    />
                  </FormField>
                  <FormField label={t("Maximum")}>
                    <Input
                      ariaLabel={t("Maximum")}
                      value={p.maximum ?? ""}
                      onChange={({ detail }) =>
                        setParameter(i, { maximum: detail.value })
                      }
                    />
                  </FormField>
                </>
              )}
              {p.type === "entity" && (
                <FormField label={t("Entity class IRI")}>
                  <Input
                    ariaLabel={t("Entity class IRI")}
                    value={p.entityClass ?? ""}
                    onChange={({ detail }) =>
                      setParameter(i, { entityClass: detail.value })
                    }
                  />
                </FormField>
              )}
            </ColumnLayout>
          )
        )}
        <Button
          ariaLabel={t("Remove condition {number}", { number: i + 1 })}
          onClick={remove}
        >
          {t("Remove condition")}
        </Button>
      </SpaceBetween>
    </Container>
  );
}
export function GraphAggregationFields({
  vocabularyUnavailable = false,
  stored,
  measure,
  setMeasure,
  optionsFor,
  measureOptions,
  inexactLeftOut,
  conditionRows,
  addCondition,
  pathOptions,
  classIri,
  preview,
  t,
}: {
  vocabularyUnavailable?: boolean;
  stored: boolean;
  measure: Measure;
  setMeasure: (measure: Measure) => void;
  optionsFor: (agg: Measure["agg"]) => Choice[];
  measureOptions: readonly Choice[];
  inexactLeftOut: boolean;
  conditionRows: React.ReactNode;
  addCondition: (key: string) => void;
  pathOptions: readonly Choice[];
  classIri: string;
  preview: string | null;
  t: AppTranslate;
}) {
  return (
    <SpaceBetween size="m">
      {!stored && (
        <FormField
          label={t("Measure")}
          description={t(
            "COUNT counts the members; SUM, AVG, MIN and MAX aggregate a number each member has. AVG answers to 2 decimal places; SUM, MIN and MAX answer with the digits the values have, or at the scale the member dataset declares for the property.",
          )}
        >
          <SpaceBetween size="s" direction="horizontal">
            <Select
              data-testid="graph-measure"
              ariaLabel={t("Measure")}
              selectedOption={{
                value: measure.agg,
                label: t(AGG_LABELS[measure.agg]),
              }}
              onChange={({ detail }) => {
                const agg = detail.selectedOption.value;
                if (!isOneOf(MEASURE_AGGS, agg)) return;
                const allowed = agg === "COUNT" ? [] : optionsFor(agg);
                // The property stays while the new measure can use it; otherwise the first one it can.
                const kept =
                  measure.agg !== "COUNT" &&
                  allowed.some((o) => o.value === measure.property)
                    ? measure.property
                    : undefined;
                setMeasure(
                  agg === "COUNT"
                    ? { agg }
                    : { agg, property: kept ?? allowed[0]?.value ?? "" },
                );
              }}
              options={MEASURE_AGGS.map((agg) => ({
                value: agg,
                label: t(AGG_LABELS[agg]),
              }))}
            />
            {measure.agg !== "COUNT" && (
              <Select
                data-testid="graph-measure-property"
                ariaLabel={t("Measured property")}
                selectedOption={
                  measureOptions.find((o) => o.value === measure.property) ??
                  null
                }
                onChange={({ detail }) =>
                  setMeasure({
                    agg: measure.agg,
                    property: detail.selectedOption.value ?? "",
                  })
                }
                options={measureOptions}
                placeholder={t("Choose a numeric property")}
                disabled={vocabularyUnavailable}
                empty={
                  vocabularyUnavailable
                    ? undefined
                    : t("The ontology gives this class no numeric property")
                }
              />
            )}
          </SpaceBetween>
          {inexactLeftOut && (
            <Box variant="small">
              {t(
                "SUM and AVG leave out double and float properties, which the engine can't add exactly; MIN and MAX can use them.",
              )}
            </Box>
          )}
        </FormField>
      )}
      <FormField
        label={t("Conditions")}
        description={t(
          "Members match every condition. Conditions through the same relationship describe the same related item.",
        )}
      >
        <SpaceBetween size="s">
          {conditionRows}
          <Select
            data-testid="graph-add-condition"
            ariaLabel={t("Add condition")}
            selectedOption={null}
            placeholder={t("Add a condition on…")}
            onChange={({ detail }) =>
              addCondition(detail.selectedOption.value ?? "")
            }
            options={pathOptions}
            filteringType="auto"
            disabled={!classIri || vocabularyUnavailable}
            empty={
              vocabularyUnavailable
                ? undefined
                : t("The ontology gives this class no properties")
            }
          />
        </SpaceBetween>
      </FormField>
      <div>
        <Box variant="awsui-key-label">{t("Query preview")}</Box>
        <Box variant="small">
          {t(
            "The query the metric runs, with parameter defaults filled in. Read-only.",
          )}
        </Box>
        {preview ? (
          <Box variant="code">
            <pre
              data-testid="graph-query-preview"
              className="coa-definition-text"
            >
              {preview}
            </pre>
          </Box>
        ) : (
          <Box color="text-status-inactive">
            {t("Choose the property to measure.")}
          </Box>
        )}
      </div>
    </SpaceBetween>
  );
}
export function GraphRawFields({
  rawMember,
  setRawMember,
  rawText,
  setRawText,
  rawParameters,
  setRawParameters,
  fieldErrors,
  t,
}: {
  rawMember: string;
  setRawMember: (value: string) => void;
  rawText: string;
  setRawText: (value: string) => void;
  rawParameters: GraphParameterInput[];
  setRawParameters: React.Dispatch<React.SetStateAction<GraphParameterInput[]>>;
  fieldErrors: Partial<Record<GraphMetricField, string>>;
  t: AppTranslate;
}) {
  return (
    <SpaceBetween size="m">
      <FormField
        label={t("Member variable")}
        description={t("The SPARQL variable that binds each member.")}
        errorText={fieldErrors.memberVariable}
      >
        <Input
          ariaLabel={t("Member variable")}
          value={rawMember}
          onChange={({ detail }) => setRawMember(detail.value)}
        />
      </FormField>
      <FormField
        label={t("SPARQL body")}
        description={t(
          "A full SELECT ?{variable} WHERE { … }, run as written and marked custom; it is not composable. PREFIX, 'a', ';', ',' and && in FILTER work. Parameters appear as ?name.",
          { variable: rawMember },
        )}
        errorText={fieldErrors.text}
      >
        <Textarea
          ariaLabel={t("SPARQL body")}
          value={rawText}
          onChange={({ detail }) => setRawText(detail.value)}
          placeholder={t(
            "SELECT ?member WHERE { ?member <property IRI> ?value . FILTER (?value > ?threshold) }",
          )}
          rows={8}
        />
      </FormField>
      <FormField label={t("Parameters")}>
        <SpaceBetween size="s">
          {rawParameters.map((row, i) => (
            <ColumnLayout key={i} columns={4} variant="text-grid">
              {parameterControls(
                row,
                (change) =>
                  setRawParameters((rows) =>
                    rows.map((r, j) => (j === i ? { ...r, ...change } : r)),
                  ),
                t,
                fieldErrors[`parameter:${row.name}`],
              )}
              <Button
                ariaLabel={
                  row.name.trim()
                    ? t("Remove parameter {name}", { name: row.name.trim() })
                    : t("Remove parameter {number}", { number: i + 1 })
                }
                onClick={() =>
                  setRawParameters((rows) => rows.filter((_, j) => j !== i))
                }
              >
                {t("Remove")}
              </Button>
            </ColumnLayout>
          ))}
          <Button
            onClick={() =>
              setRawParameters((rows) => [...rows, { ...EMPTY_PARAMETER }])
            }
          >
            {t("Add parameter")}
          </Button>
        </SpaceBetween>
      </FormField>
    </SpaceBetween>
  );
}
