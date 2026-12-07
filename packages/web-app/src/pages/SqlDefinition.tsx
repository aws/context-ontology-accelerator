// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import Alert from "@cloudscape-design/components/alert";
import AttributeEditor from "@cloudscape-design/components/attribute-editor";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Textarea from "@cloudscape-design/components/textarea";
import {
  AGGREGATES,
  SQL_OPERATORS,
  composeDialects,
  valueTypeOf,
  type Aggregate,
  type SqlAggregation,
  type SqlFilter,
} from "./sql-aggregation";
import { isOneOf } from "@utils/type-guards";
import { useAppI18n } from "../i18n/LocaleProvider";
import "./pages.css";

export type SqlMode = "aggregation" | "raw";

export interface DialectRow {
  dialect: string;
  expression: string;
}

/** The builder's fields; the table is the metric's sourceTable. */
export type AggregationFields = Omit<SqlAggregation, "table">;

export const EMPTY_AGGREGATION: AggregationFields = {
  aggregate: "SUM",
  column: "",
  filters: [],
};

/** SQL keywords, shown as written in every language (as the dialect names are). */
const AGGREGATE_LABELS: Record<Aggregate, string> = {
  SUM: "SUM",
  COUNT: "COUNT",
  AVG: "AVG",
  MIN: "MIN",
  MAX: "MAX",
  COUNT_DISTINCT: "COUNT DISTINCT",
};

const EMPTY_FILTER: SqlFilter = { column: "", operator: "=", value: "" };

/** The SQL part of the Create and Edit metric page (E1, E2): Aggregation composes a full SELECT from the
 *  table, an aggregate of a column and row filters, with a read-only preview in the chosen dialect; Raw SQL takes
 *  a full SELECT per dialect, of which Tier 1 runs the TRINO one, or else the first, read as Trino SQL. */
export const SqlDefinition: React.FC<{
  mode: SqlMode;
  onMode: (mode: SqlMode) => void;
  table: string;
  aggregation: AggregationFields;
  onAggregation: (next: AggregationFields) => void;
  dialect: string;
  onDialect: (dialect: string) => void;
  dialects: DialectRow[];
  onDialects: (rows: DialectRow[]) => void;
  /** When a raw edit drops the builder's Trino form on save (rawEntriesToSave): the first row's dialect, which Tier 1
   *  then runs, to say so first. */
  droppedTrinoFor?: string;
  dialectOptions: Array<{ value: string; label: string }>;
  columns: Array<{ value: string; label: string; description?: string }>;
  columnsLoading: boolean;
}> = ({
  mode,
  onMode,
  table,
  aggregation,
  onAggregation,
  dialect,
  onDialect,
  dialects,
  onDialects,
  droppedTrinoFor,
  dialectOptions,
  columns,
  columnsLoading,
}) => {
  const { t } = useAppI18n();
  const [preview, trino] = composeDialects({ ...aggregation, table }, dialect);
  const setFilter = (index: number, patch: Partial<SqlFilter>) =>
    onAggregation({
      ...aggregation,
      filters: aggregation.filters.map((f, i) =>
        i === index ? { ...f, ...patch } : f,
      ),
    });
  const columnSelect = (
    testId: string,
    label: string,
    value: string,
    onChange: (value: string) => void,
    allRows = false,
  ) => {
    const options = [
      ...(allRows ? [{ value: "", label: t("All rows (*)") }] : []),
      ...columns,
    ];
    return (
      <Select
        data-testid={testId}
        ariaLabel={label}
        // A loaded column shows before the table's columns arrive.
        selectedOption={
          options.find((o) => o.value === value) ??
          (value ? { value, label: value } : null)
        }
        onChange={({ detail }) => onChange(detail.selectedOption.value ?? "")}
        options={options}
        filteringType="auto"
        placeholder={t("Choose a column")}
        statusType={columnsLoading ? "loading" : "finished"}
        loadingText={t("Loading columns")}
        empty={
          table ? t("This table has no columns") : t("Select a table first")
        }
        disabled={!table}
      />
    );
  };

  const aggregationFields = (
    <SpaceBetween size="m">
      <ColumnLayout columns={2}>
        <FormField label={t("Aggregation")}>
          <Select
            data-testid="sql-aggregate"
            ariaLabel={t("Aggregation")}
            selectedOption={{
              value: aggregation.aggregate,
              label: AGGREGATE_LABELS[aggregation.aggregate],
            }}
            onChange={({ detail }) => {
              const value = detail.selectedOption.value;
              if (isOneOf(AGGREGATES, value))
                onAggregation({ ...aggregation, aggregate: value });
            }}
            options={AGGREGATES.map((a) => ({
              value: a,
              label: AGGREGATE_LABELS[a],
            }))}
          />
        </FormField>
        <FormField
          label={t("Column")}
          description={t("COUNT may count all rows instead of a column.")}
        >
          {columnSelect(
            "sql-column",
            t("Column"),
            aggregation.column,
            (column) => onAggregation({ ...aggregation, column }),
            aggregation.aggregate === "COUNT",
          )}
        </FormField>
      </ColumnLayout>
      <FormField
        label={t("Filters")}
        description={t("Rows the metric counts must match every filter.")}
      >
        <SpaceBetween size="s">
          {aggregation.filters.map((f, i) => (
            <ColumnLayout key={i} columns={4}>
              {columnSelect(
                `sql-filter-${i}-column`,
                t("Filter column"),
                f.column,
                (column) =>
                  setFilter(i, {
                    column,
                    type: valueTypeOf(
                      columns.find((c) => c.value === column)?.description,
                    ),
                  }),
              )}
              <Select
                data-testid={`sql-filter-${i}-operator`}
                ariaLabel={t("Operator")}
                selectedOption={{ value: f.operator, label: f.operator }}
                onChange={({ detail }) => {
                  const value = detail.selectedOption.value;
                  if (isOneOf(SQL_OPERATORS, value))
                    setFilter(i, { operator: value });
                }}
                options={SQL_OPERATORS.map((o) => ({ value: o, label: o }))}
              />
              <Input
                ariaLabel={t("Filter value")}
                value={f.value}
                placeholder={t("A number or text")}
                // An edited value is written by its column's type: an older unquoted one is re-written only here.
                onChange={({ detail }) => {
                  const column = columns.find((c) => c.value === f.column);
                  setFilter(i, {
                    value: detail.value,
                    type: column ? valueTypeOf(column.description) : f.type,
                  });
                }}
              />
              <Button
                ariaLabel={t("Remove filter {number}", { number: i + 1 })}
                onClick={() =>
                  onAggregation({
                    ...aggregation,
                    filters: aggregation.filters.filter((_, j) => j !== i),
                  })
                }
              >
                {t("Remove")}
              </Button>
            </ColumnLayout>
          ))}
          <Button
            disabled={!table}
            onClick={() =>
              onAggregation({
                ...aggregation,
                filters: [...aggregation.filters, { ...EMPTY_FILTER }],
              })
            }
          >
            {t("Add filter")}
          </Button>
        </SpaceBetween>
      </FormField>
      <FormField label={t("Dialect")}>
        <Select
          data-testid="sql-dialect"
          ariaLabel={t("Dialect")}
          selectedOption={
            dialectOptions.find((o) => o.value === dialect) ?? null
          }
          onChange={({ detail }) =>
            onDialect(detail.selectedOption.value ?? dialect)
          }
          options={dialectOptions}
        />
      </FormField>
      <div>
        <Box variant="awsui-key-label">{t("Query preview")}</Box>
        <Box variant="small">
          {t("The SELECT the metric saves, in the chosen dialect. Read-only.")}
        </Box>
        {table && !preview.expression ? (
          <Box color="text-status-inactive">
            {t("Choose the column to aggregate")}
          </Box>
        ) : (
          <Box variant="code">
            <pre
              data-testid="sql-query-preview"
              className="coa-definition-text"
            >
              {preview.expression}
            </pre>
          </Box>
        )}
        {trino && (
          <>
            <Box variant="small">
              {t(
                "Metrics run as Trino SQL. The Trino expression is used when present; otherwise the first expression is read as Trino SQL.",
              )}
            </Box>
            <Box variant="code">
              <pre
                data-testid="sql-query-preview-trino"
                className="coa-definition-text"
              >
                {trino.expression}
              </pre>
            </Box>
          </>
        )}
      </div>
    </SpaceBetween>
  );

  const rawRows = (
    <AttributeEditor
      items={dialects}
      onAddButtonClick={() =>
        onDialects([...dialects, { dialect: dialect, expression: "" }])
      }
      onRemoveButtonClick={({ detail }) =>
        onDialects(dialects.filter((_, i) => i !== detail.itemIndex))
      }
      addButtonText={t("Add dialect")}
      removeButtonText={t("Remove")}
      definition={[
        {
          label: t("Dialect"),
          control: (item, itemIndex) => (
            <Select
              selectedOption={
                dialectOptions.find((o) => o.value === item.dialect) ??
                dialectOptions[0]
              }
              onChange={({ detail }) =>
                onDialects(
                  dialects.map((d, i) =>
                    i === itemIndex
                      ? {
                          ...d,
                          dialect: detail.selectedOption.value ?? d.dialect,
                        }
                      : d,
                  ),
                )
              }
              options={dialectOptions}
            />
          ),
        },
        {
          label: t("SQL Expression"),
          control: (item, itemIndex) => (
            <Textarea
              ariaLabel={t("SQL Expression")}
              value={item.expression}
              onChange={({ detail }) =>
                onDialects(
                  dialects.map((d, i) =>
                    i === itemIndex ? { ...d, expression: detail.value } : d,
                  ),
                )
              }
              placeholder={t(
                "SELECT SUM(o.total_amount) FROM orders o WHERE o.status = 'completed'",
              )}
              rows={3}
            />
          ),
        },
      ]}
    />
  );

  const rawFields = (
    <SpaceBetween size="s">
      {rawRows}
      {droppedTrinoFor && (
        <Alert type="info">
          {t(
            "The Trino expression no longer matches these rows and will be removed on save. The metric will run the first row, the {dialect} SELECT, as Trino SQL; backslashes and quotes may be interpreted differently.",
            { dialect: droppedTrinoFor },
          )}
        </Alert>
      )}
    </SpaceBetween>
  );

  return (
    <Container
      header={
        <Header
          variant="h2"
          description={
            mode === "aggregation"
              ? t(
                  "Build the metric from its table: an aggregate of one column, over the rows that match the filters.",
                )
              : t(
                  "A full SELECT that returns one value, per dialect. It runs as Trino SQL, using the Trino expression when present or the first expression otherwise. Raw SQL runs independently; other metrics cannot reuse its calculation.",
                )
          }
        >
          {t("Definition")}
        </Header>
      }
    >
      <SpaceBetween size="m">
        <SegmentedControl
          label={t("Definition mode")}
          selectedId={mode}
          onChange={({ detail }) => {
            const value = detail.selectedId;
            if (value === "aggregation" || value === "raw") onMode(value);
          }}
          options={[
            { id: "aggregation", text: t("Aggregation") },
            { id: "raw", text: t("Raw SQL") },
          ]}
        />
        {mode === "aggregation" ? aggregationFields : rawFields}
      </SpaceBetween>
    </Container>
  );
};
