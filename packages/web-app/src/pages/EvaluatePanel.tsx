// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useMemo, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Input from "@cloudscape-design/components/input";
import Select, { type SelectProps } from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import {
  MAX_CONDITIONS,
  MAX_MEMBERS,
  MEMBER_COUNT,
  MEMBERS_READ,
  TIME_GRAINS,
  useEvaluateCatalog,
  useEvaluateMetrics,
  type EvaluateCatalog,
  type EvaluateMember,
  type EvaluateMetricsInput,
  type EvaluateMetricsOutput,
  type EvaluateParamValue,
  type EvaluateParameter,
  type EvaluateSegment,
  type EvaluateSegmentInfo,
  type EvaluateSegmentLogic,
  type EvaluateValue,
  type EvaluateWarning,
  type MemberListOmission,
} from "../api-hooks/use-evaluate-metrics";
import { exactNumber } from "../utils/exact-json";
import { isOneOf } from "@utils/type-guards";
import { useAppI18n, type AppTranslate } from "../i18n/LocaleProvider";
import { formatAppMessage, type AppMessage } from "../i18n/appMessages";
import "./pages.css";

const SEGMENT_LOGICS: readonly EvaluateSegmentLogic[] = ["AND", "OR"];

/** English, for the exported helpers when no locale is passed (their tests read English). */
const english: AppTranslate = (message, values) =>
  formatAppMessage("en", message, values);

/** What a typed refusal means, in the words a caller can act on. */
const REFUSAL_MESSAGES: Record<string, AppMessage> = {
  out_of_bounds: "A parameter value is outside its declared bounds.",
  not_in_enum: "A parameter value is not one of its allowed values.",
  invalid_type:
    "A value does not fit the type its field or parameter declares.",
  unbound_parameter: "A parameter without a default was left empty.",
  unknown_preset: "The segment declares no such preset.",
  undeclared_dimension: "The metric does not allow grouping by that field.",
  undeclared_filter: "The metric does not allow filtering on that field.",
  grain_mismatch: "That grain is not served for this field.",
  time_not_queryable: "The metric cannot be read over a time range.",
  invalid_time_range: "The time range is not a valid [start, end).",
  fan_out_refused:
    "The read would count some facts more than once, so it is refused.",
  unsupported_kind: "The source's query language or dialect is not served.",
  graph_source_unusable:
    "This entity's graph source cannot answer here yet; the reason and the fix are below.",
  unknown_metric: "The namespace declares no such metric.",
  unsupported_composition: "A call takes at most {max} segment conditions.",
  unsupported_feature: "The API does not serve a feature this call uses.",
  undeclared_field: "The request carries a field this API does not accept.",
  incompatible_member: "The conditions select different kinds of members.",
  resource_limit: "The call exceeds a configured resource limit.",
  ambiguous_join_path:
    "More than one declared relationship joins the datasets this read needs, so it can't choose one.",
  binding_conflict:
    "A parameter is bound twice with different values, for example by a preset and by a value.",
  conflicting_control:
    "The request gives the same import or export option different values. Use one value for each option.",
  multiple_data_sources:
    "This document export can use only one data source. This namespace uses more than one; choose another document format.",
  cross_source:
    "The read spans datasets on different sources, which one call can't join.",
  deadline_exhausted:
    "The call ran out of time before its query was sent; try again.",
  final_query_shape:
    "The compiled query is not a shape the service runs, so it was not sent.",
  graph_scope: "A graph body reaches outside the source's graph.",
  guard_denied: "The query guard refused the compiled query; it was not sent.",
  inexact_measure_type:
    "The measured field's type can't be added exactly, for example a double.",
  internal_refusal:
    "The service refused the call for an internal reason it does not show.",
  invalid_iri: "A value that must be a full IRI is not one.",
  invalid_query: "The compiled query does not parse.",
  invalid_shape: "A part of the request has the wrong shape.",
  missing_declaration:
    "The read needs a declaration the metric doesn't have, such as a time dimension.",
  pending_decision:
    "The service can't answer this yet: the outcome waits on a pending decision.",
  predicate_scope: "A graph body uses a predicate the source does not allow.",
  revision_mismatch:
    "An object the call names has changed since it was read; reload and try again.",
  undeclared_calendar:
    "The time range names a calendar the source does not declare.",
  unreachable_dimension:
    "That field can't be reached through the metric's declared relationships.",
  unsupported_capability:
    "The source does not support something this call needs, such as a filtered metric beside other metrics or segment groups joined by OR.",
  unsupported_query:
    "The compiled query uses a form the query guard does not allow.",
  unsupported_read: "The service does not serve this kind of read yet.",
  wrong_kind:
    "The call names an object of the wrong kind in one of its places.",
  engine_error: "The query failed in the engine; nothing was retried.",
  source_access_denied:
    "The metric service may not read this metric's source, so the query did not run. Ask your administrator to give it access.",
  fan_out_detected:
    "The result counted some facts more than once, so the answer is refused.",
  incomplete_dimension:
    "Some members have no value for the grouping field, so the groups would not add up.",
  invalid_measure_value:
    "A measured value is not a number of the field's type.",
  invalid_member:
    "The engine returned a member that is not valid for the entity.",
  malformed_result: "The engine's result could not be read.",
  row_limit:
    "The answer has more rows or groups than the call's limit; nothing partial is shown.",
  timeout: "The engine did not answer in time; try again, or narrow the call.",
  alias_conflict: "Two definitions in this namespace claim the same alias.",
  ambiguous_term:
    "A phrase used in questions would have two meanings: two metrics or segments answer to it. Give each phrase to one definition.",
  backfill_pending:
    "A stored object waits for a backfill and cannot be answered yet.",
  conflicting_entity: "An entity is declared again with a different identity.",
  corrupt_record:
    "A stored record cannot be read; it is reported, not skipped.",
  disconnected_body:
    "A graph body's patterns do not all connect to the member variable.",
  duplicate_key: "A document repeats a key.",
  duplicate_metric: "Two metric definitions in one import share a name.",
  duplicate_definition:
    "This metric repeats the measure and filters of a stored metric that answers to the same phrase.",
  duplicate_name:
    "A definition with that name already exists in this namespace.",
  already_exists:
    "The metric-record file names a metric that already exists in this namespace, including one created during import. Nothing in the file was imported.",
  too_many_records:
    "The metric-record file contains more than 200 records, the limit for one import. Nothing in the file was imported.",
  unreadable_file:
    "The metric-record file could not be read under the strict JSON or YAML rules. Anchors, aliases, duplicate keys, explicit tags and non-finite numbers are not allowed. Nothing in the file was imported.",
  graph_only_namespace:
    "This namespace has no relational dataset for an Ossie export; use the COA-native export.",
  in_use: "Another definition refers to this one, so it cannot be removed.",
  kind_mismatch:
    "Saving this would turn a fragment metric into a raw SQL metric. Send its fragment to keep it, or opt in to the conversion.",
  incoherent_metadata:
    "A definition's metadata contradicts itself, for example a grain that is not among its grains.",
  incompatible_source: "A definition is bound to a source of the wrong kind.",
  invalid_dataset:
    "The dataset or its data source does not exist here or does not fit, for example a data source that is not registered in this namespace.",
  invalid_file: "A configured catalog or policy file cannot be read.",
  malformed_json: "A JSON document does not parse.",
  malformed_yaml: "A YAML document does not parse.",
  registration_probe_failed:
    "A registration check found data that contradicts a declaration.",
  revision_conflict:
    "The object changed since it was read; reload it and try again.",
  schema_validation: "A definition or document does not fit the schema.",
  shadowed_metric:
    "Two metric definitions share this name; the definition used by Evaluate is the one answered.",
  stale_catalog: "The catalog changed after it was read; try again.",
  stale_registration:
    "A registration no longer matches the declarations it was made for.",
  unbound_variable: "A graph body uses a variable no pattern binds.",
  unknown_reference: "A definition refers to an object that does not exist.",
  unsupported_syntax: "A body uses syntax outside the admitted grammar.",
  unsupported_yaml:
    "A YAML document uses anchors, aliases or tags, which a definition may not.",
};

const EXCLUSION_RULE: AppMessage =
  "Exclusion (NOT) needs All conditions (AND) and at least one included condition; the API will refuse this call.";

export const refusalMessage = (t: AppTranslate, code?: string) => {
  if (code === "") return "";
  // Own keys only: an inherited name such as "constructor" is an unknown code, not a message.
  const message =
    code !== undefined && Object.hasOwn(REFUSAL_MESSAGES, code)
      ? REFUSAL_MESSAGES[code]
      : "The call was refused before it could be answered.";
  return t(message, { max: MAX_CONDITIONS });
};

const option = (value: string, label = value): SelectProps.Option => ({
  value,
  label,
});

/** A displayed value: exact decimals as sent, an average with its components; an average over no members, like an
 *  empty sum, is no value. */
export function formatValue(
  value: EvaluateValue | undefined,
  t: AppTranslate = english,
): string {
  if (
    value === null ||
    value === undefined ||
    (typeof value === "object" && value.avg === null)
  )
    return t("No value");
  if (typeof value === "object")
    return t("{avg} (sum {sum} over {count})", {
      avg: String(value.avg),
      sum: String(value.sum),
      count: String(value.count),
    });
  return String(value);
}

const executions = (n: number, t: AppTranslate) =>
  n === 1
    ? t("{count} execution", { count: n })
    : t("{count} executions", { count: n });

const memberId = (m: EvaluateMember) => (typeof m === "string" ? m : m.value);

const membersLine = (n: number, t: AppTranslate) =>
  n === 1
    ? t("{count} member", { count: n })
    : t("{count} members", { count: n });

/** The unit after a member count's bare number. */
const countUnit = (value: EvaluateValue | undefined, t: AppTranslate) =>
  typeof value === "number" || typeof value === "string"
    ? String(value) === "1"
      ? t(" member")
      : t(" members")
    : "";

const omittedListNote = (reason: MemberListOmission, t: AppTranslate) =>
  t(
    reason === "row_limit"
      ? " (too many to list)"
      : " (member list unavailable)",
  );

/** An answer in one line, for showing it beside the next answer. */
export function summarize(
  answer: EvaluateMetricsOutput,
  counts = false,
  t: AppTranslate = english,
): string {
  if (answer.status === "refused")
    return t("Refused ({code})", { code: String(answer.code) });
  if (answer.members) return membersLine(answer.members.length, t);
  if (answer.memberListOmission)
    return (
      formatValue(answer.value, t) +
      countUnit(answer.value, t) +
      omittedListNote(answer.memberListOmission, t)
    );
  if (answer.groups)
    return answer.groups
      .map((g) => `${String(g.key ?? t("(none)"))} ${formatValue(g.value, t)}`)
      .join(" · ");
  return (
    formatValue(answer.value, t) + (counts ? countUnit(answer.value, t) : "")
  );
}

/** The query language of the chosen segments' bodies, for labelling the compiled query. */
function queryLanguage(
  segments: Array<EvaluateSegmentInfo | undefined>,
): string | undefined {
  if (segments.some((s) => s?.body?.sparql !== undefined)) return "SPARQL";
  if (segments.some((s) => s?.body?.sql !== undefined)) return "SQL";
  return undefined;
}

function defaults(
  segment: EvaluateSegmentInfo | undefined,
): Record<string, string> {
  return Object.fromEntries(
    (segment?.parameters ?? []).map((p) => [p.name, p.default ?? ""]),
  );
}

/** A parameter value as the API types it: a JSON number for a number parameter, else a string. */
function typedValue(
  param: EvaluateParameter,
  text: string,
): EvaluateParamValue {
  // The digits typed, never through Number(); text that is not a number is sent as typed and refused.
  return param.type === "number" ? exactNumber(text) : text;
}

/** One segment condition as chosen: its segment, preset and typed parameter text. */
interface ConditionChoice {
  segmentId?: string;
  preset: string;
  params: Record<string, string>;
  exclude?: boolean;
}

interface Choices {
  conditions: Array<ConditionChoice & { segment?: EvaluateSegmentInfo }>;
  logic: EvaluateSegmentLogic;
  metric?: string;
  groupBy: string;
  grain: string;
  start: string;
  end: string;
}

const EMPTY_CONDITION: ConditionChoice = { preset: "", params: {} };

/** Condition 1 keeps the single-segment test ids; condition n carries the suffix -n. */
const suffix = (index: number) => (index === 0 ? "" : `-${index + 1}`);

function segmentEntry(
  segment: EvaluateSegmentInfo,
  c: ConditionChoice,
): EvaluateSegment {
  const params = Object.fromEntries(
    (segment.parameters ?? [])
      .filter((p) => c.params[p.name] !== undefined && c.params[p.name] !== "")
      .map((p) => [p.name, typedValue(p, c.params[p.name])]),
  );
  return {
    segment: segment.segmentId,
    ...(c.preset ? { preset: c.preset } : {}),
    params,
    ...(c.exclude ? { polarity: "exclude" as const } : {}),
  };
}

/** Whether an exclusion breaks the exclusion rule: it needs an AND group and an included condition. */
function exclusionRefused(c: Choices): boolean {
  const chosen = c.conditions.filter((x) => x.segment !== undefined);
  if (!chosen.some((x) => x.exclude)) return false;
  const or = chosen.length > 1 && c.logic === "OR";
  return or || chosen.every((x) => x.exclude);
}

function memberEntity(
  catalog: EvaluateCatalog,
  choices: Choices,
): string | undefined {
  if (choices.conditions.some((c) => c.segmentId && !c.segment))
    return undefined;
  const segment = choices.conditions.find(
    (c) => c.segment !== undefined,
  )?.segment;
  if (segment) {
    const name =
      segment.entity ??
      catalog.entities.find((e) => e.entityId === segment.scope.entityId)?.name;
    return catalog.entities.some((e) => e.name === name) ? name : undefined;
  }
  const builtIn =
    (choices.metric ?? MEMBER_COUNT) === MEMBER_COUNT ||
    choices.metric === MEMBERS_READ;
  const names = builtIn
    ? catalog.entities.map((e) => e.name)
    : (catalog.metrics.find((m) => m.metricId === choices.metric)?.entities ??
      []);
  const eligible = new Set(
    names.filter((name) => catalog.entities.some((e) => e.name === name)),
  );
  const [name] = eligible;
  return eligible.size === 1 ? name : undefined;
}

export function buildRequest(
  catalog: EvaluateCatalog,
  c: Choices,
): EvaluateMetricsInput {
  const chosen = c.conditions.filter((x) => x.segment !== undefined);
  const entity = memberEntity(catalog, c) ?? "";
  const request: EvaluateMetricsInput = { entity };
  if (chosen.length > 0)
    request.segments = chosen.map((x) => segmentEntry(x.segment!, x));
  // One condition needs no logic, so the single-segment request is unchanged.
  if (chosen.length > 1) request.segmentLogic = c.logic;
  if (c.metric === MEMBERS_READ) {
    request.read = "members";
    request.maxMembers = MAX_MEMBERS;
  } else request.metrics = [c.metric ?? MEMBER_COUNT];
  if (c.groupBy)
    request.groupBy = [
      { field: c.groupBy, ...(c.grain ? { grain: c.grain } : {}) },
    ];
  if (c.start || c.end)
    request.timeRange = {
      ...(c.start ? { start: c.start } : {}),
      ...(c.end ? { end: c.end } : {}),
    };
  return request;
}

/** The parameters a condition still needs: no default, no preset value and left empty. */
export function missingParameters(
  segment: EvaluateSegmentInfo | undefined,
  c: ConditionChoice,
): string[] {
  const preset = (c.preset && segment?.presets?.[c.preset]) || {};
  return (segment?.parameters ?? [])
    .filter(
      (p) =>
        p.default === undefined &&
        (c.params[p.name] ?? "") === "" &&
        preset[p.name] === undefined,
    )
    .map((p) => p.name);
}

/** An entity class IRI's short name, the part after its last "#" or "/". */
export function classShortName(iri: string): string {
  return iri.split(/[#/]/).filter(Boolean).pop() ?? iri;
}

const ParameterField: React.FC<{
  param: EvaluateParameter;
  value: string;
  onChange: (value: string) => void;
  testIdSuffix?: string;
  /** Empty with no default and no preset value: Run waits for it. */
  required?: boolean;
}> = ({ param, value, onChange, testIdSuffix = "", required = false }) => {
  const { t } = useAppI18n();
  const testId = `param-${param.name}${testIdSuffix}`;
  const requiredText = required ? t("Required") : undefined;
  if (param.type === "enum") {
    return (
      <FormField label={param.name} constraintText={requiredText}>
        <Select
          data-testid={testId}
          selectedOption={value ? option(value) : null}
          options={(param.allowedValues ?? []).map((v) => option(v))}
          onChange={({ detail }) => onChange(detail.selectedOption.value ?? "")}
        />
      </FormField>
    );
  }
  const bounded = param.minimum !== undefined && param.maximum !== undefined;
  const outside =
    param.type === "number" &&
    value !== "" &&
    ((param.minimum !== undefined && Number(value) < Number(param.minimum)) ||
      (param.maximum !== undefined && Number(value) > Number(param.maximum)));
  const entityName = param.entityClass
    ? classShortName(param.entityClass)
    : undefined;
  return (
    <FormField
      label={param.name}
      description={param.entityClass}
      constraintText={
        [
          bounded
            ? t("Between {minimum} and {maximum}", {
                minimum: String(param.minimum),
                maximum: String(param.maximum),
              })
            : undefined,
          requiredText,
        ]
          .filter(Boolean)
          .join(". ") || undefined
      }
      warningText={
        outside
          ? t("Outside the declared bounds; the API will refuse it.")
          : undefined
      }
    >
      <Input
        data-testid={testId}
        type={param.type === "number" ? "number" : "text"}
        placeholder={
          param.type === "date"
            ? "YYYY-MM-DD"
            : entityName && t("The {entity} IRI", { entity: entityName })
        }
        value={value}
        onChange={({ detail }) => onChange(detail.value)}
      />
    </FormField>
  );
};

const DefinitionWarnings: React.FC<{
  warnings?: EvaluateWarning[];
  testId: string;
}> = ({ warnings, testId }) => {
  const { t } = useAppI18n();
  const unique = [
    ...new Map(
      (warnings ?? []).map((warning) => [
        JSON.stringify([
          warning.code,
          warning.metric,
          warning.code === "shadowed_metric" ? "" : warning.message,
        ]),
        warning,
      ]),
    ).values(),
  ];
  if (unique.length === 0) return null;
  return (
    <Alert
      type="warning"
      header={t("Metric definition warning")}
      data-testid={testId}
    >
      <ul>
        {unique.map((warning, index) => (
          <li key={index}>
            {warning.code === "shadowed_metric"
              ? t(
                  "More than one definition uses the name “{name}”. This answer uses the definition selected by Evaluate.",
                  { name: warning.metric },
                )
              : t("Diagnostic for {metric} ({code}): {message}", {
                  metric: warning.metric,
                  code: warning.code,
                  message: warning.message,
                })}
          </li>
        ))}
      </ul>
    </Alert>
  );
};

const AnswerView: React.FC<{
  answer: EvaluateMetricsOutput;
  previous?: string;
  language?: string;
  /** The value is a member count, so it reads with its unit ("3 members"). */
  counts?: boolean;
}> = ({ answer, previous, language, counts }) => {
  const { t } = useAppI18n();
  const before = previous && (
    <Box data-testid="evaluate-previous" color="text-body-secondary">
      {t("Before this change: {previous}", { previous })}
    </Box>
  );
  if (answer.status === "refused") {
    // The earlier answer sits below the refusal, never inside it.
    return (
      <SpaceBetween size="s">
        <Alert
          type="error"
          header={t("Refused: {code}", { code: answer.code ?? t("unknown") })}
          data-testid="evaluate-refusal"
        >
          {refusalMessage(t, answer.code)} {t("Code")}{" "}
          <Box variant="code">{answer.code}</Box>
          {t(", ")}
          {executions(answer.answerExecutions, t)}
          {t(".")}
          {answer.message && (
            <Box data-testid="evaluate-refusal-message">
              {t("API: {message}", { message: answer.message })}
            </Box>
          )}
        </Alert>
        <DefinitionWarnings
          warnings={answer.warnings}
          testId="evaluate-answer-warnings"
        />
        {before}
      </SpaceBetween>
    );
  }
  return (
    <SpaceBetween size="m">
      <DefinitionWarnings
        warnings={answer.warnings}
        testId="evaluate-answer-warnings"
      />
      {answer.overlap && (
        <Alert type="info" data-testid="evaluate-overlap">
          {t(
            "Some members fall in more than one group, so the group values need not add up to the total.",
          )}
        </Alert>
      )}
      {answer.members ? (
        <SpaceBetween size="xs">
          <Box variant="h2">{membersLine(answer.members.length, t)}</Box>
          <ul data-testid="evaluate-members">
            {answer.members.map(memberId).map((m) => (
              <li key={m}>{m}</li>
            ))}
          </ul>
        </SpaceBetween>
      ) : answer.groups ? (
        <div data-testid="evaluate-groups">
          <Table
            variant="embedded"
            columnDefinitions={[
              {
                id: "key",
                header: t("Group"),
                cell: (g) => String(g.key ?? t("(none)")),
              },
              {
                id: "value",
                header: t("Value"),
                cell: (g) => formatValue(g.value, t),
              },
            ]}
            items={answer.groups}
          />
        </div>
      ) : (
        <Box variant="h2" data-testid="evaluate-value-line">
          <span data-testid="evaluate-value">
            {formatValue(answer.value, t)}
          </span>
          {(counts || answer.memberListOmission) && countUnit(answer.value, t)}
          {answer.memberListOmission &&
            omittedListNote(answer.memberListOmission, t)}
        </Box>
      )}
      {before}
      <ColumnLayout columns={3} variant="text-grid">
        <Box>{executions(answer.answerExecutions, t)}</Box>
        {answer.grain && (
          <Box>{t("Grain: {grain}", { grain: answer.grain })}</Box>
        )}
        {answer.resolvedRange && (
          <Box data-testid="evaluate-resolved-range">
            {t("{start} to {end}", {
              start: String(answer.resolvedRange.start),
              end: String(answer.resolvedRange.end),
            })}
          </Box>
        )}
      </ColumnLayout>
      <ExpandableSection
        headerText={
          language
            ? t("Compiled query ({language})", { language })
            : t("Compiled query")
        }
      >
        {answer.query ? (
          <Box variant="code">
            <pre
              data-testid="evaluate-compiled-query"
              className="coa-definition-text"
            >
              {answer.query}
            </pre>
          </Box>
        ) : (
          <Box>{t("This API did not return the compiled query.")}</Box>
        )}
      </ExpandableSection>
    </SpaceBetween>
  );
};

/** One condition's preset and typed parameters (its segment select sits with the metric for condition 1). */
const ConditionValues: React.FC<{
  index: number;
  segment: EvaluateSegmentInfo;
  condition: ConditionChoice;
  onChange: (next: ConditionChoice) => void;
}> = ({ index, segment, condition, onChange }) => {
  const { t } = useAppI18n();
  const presets = Object.keys(segment.presets ?? {});
  const choosePreset = (name: string) =>
    onChange({
      ...condition,
      preset: name,
      params: {
        ...defaults(segment),
        ...(name ? segment.presets?.[name] : {}),
      },
    });
  return (
    <SpaceBetween size="s">
      <Checkbox
        data-testid={`evaluate-exclude${suffix(index)}`}
        checked={!!condition.exclude}
        description={t("Leave out the members this condition selects")}
        onChange={({ detail }) =>
          onChange({ ...condition, exclude: detail.checked })
        }
      >
        {t("Exclude (NOT)")}
      </Checkbox>
      {presets.length > 0 && (
        <FormField
          label={t("Preset")}
          description={t("A named set of parameter values")}
        >
          <Select
            data-testid={`evaluate-preset${suffix(index)}`}
            selectedOption={option(
              condition.preset,
              condition.preset || t("None"),
            )}
            options={[option("", t("None")), ...presets.map((p) => option(p))]}
            onChange={({ detail }) =>
              choosePreset(detail.selectedOption.value ?? "")
            }
          />
        </FormField>
      )}
      <ColumnLayout columns={3}>
        {(segment.parameters ?? []).map((p) => (
          <ParameterField
            key={p.name}
            param={p}
            testIdSuffix={suffix(index)}
            value={condition.params[p.name] ?? ""}
            required={missingParameters(segment, condition).includes(p.name)}
            onChange={(v) =>
              onChange({
                ...condition,
                params: { ...condition.params, [p.name]: v },
              })
            }
          />
        ))}
      </ColumnLayout>
    </SpaceBetween>
  );
};

export const EvaluatePanel: React.FC<{ namespaceId: string }> = ({
  namespaceId,
}) => {
  const { t } = useAppI18n();
  const catalog = useEvaluateCatalog(namespaceId);
  const evaluate = useEvaluateMetrics(namespaceId);
  const [conditions, setConditions] = useState<ConditionChoice[]>([
    EMPTY_CONDITION,
  ]);
  const [logic, setLogic] = useState<EvaluateSegmentLogic>("AND");
  const [metric, setMetric] = useState<string>();
  const [groupBy, setGroupBy] = useState("");
  const [grain, setGrain] = useState("");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  // The inputs the shown answer was computed for: any change hides it until the next Run, so an
  // old number never sits next to new inputs.
  const inputs = JSON.stringify([
    conditions,
    logic,
    metric,
    groupBy,
    grain,
    start,
    end,
  ]);
  const [ranWith, setRanWith] = useState<string>();
  const current = ranWith === inputs;
  // The answer shown before the inputs changed, kept beside the next answer.
  const [previous, setPrevious] = useState<string>();
  // Whether the shown answer is a member count, so the earlier answer keeps its unit.
  const [ranCounts, setRanCounts] = useState(false);
  // The metric the shown answer was for: another metric's answer is not "before this change".
  const [ranMetric, setRanMetric] = useState<string>();

  const segmentOf = (c: ConditionChoice) =>
    catalog.data?.segments.find((s) => s.segmentId === c.segmentId);
  const metricInfo = catalog.data?.metrics.find((m) => m.metricId === metric);
  const metricOptions = useMemo(
    () => [
      option(MEMBER_COUNT, t("member_count (built-in)")),
      option(MEMBERS_READ, t("members (list or count)")),
      ...(catalog.data?.metrics ?? []).map((m) => option(m.metricId, m.name)),
    ],
    [catalog.data, t],
  );

  if (catalog.isLoading) {
    return (
      <Box textAlign="center" padding="xxl">
        <Spinner size="large" />
      </Box>
    );
  }
  if (catalog.error || !catalog.data) {
    return (
      <Alert type="error">
        {t("Failed to load the namespace catalog: {error}", {
          error: catalog.error?.message ?? "",
        })}
      </Alert>
    );
  }
  const data = catalog.data;
  const choices: Choices = {
    conditions: conditions.map((c) => ({ ...c, segment: segmentOf(c) })),
    logic,
    metric,
    groupBy,
    grain,
    start,
    end,
  };

  // A member count groups by the entity's own dimensions; a metric by those it allows.
  const entity = memberEntity(data, choices);
  const dimensions =
    metric === MEMBER_COUNT
      ? (data.entities.find((e) => e.name === entity)?.dimensions ?? [])
      : (metricInfo?.allowedDimensions ?? []);
  const setCondition = (index: number, next: ConditionChoice) =>
    setConditions((prev) => prev.map((c, i) => (i === index ? next : c)));
  const chooseSegment = (index: number, id: string) =>
    setCondition(index, {
      segmentId: id,
      preset: "",
      params: defaults(data.segments.find((s) => s.segmentId === id)),
      exclude: conditions[index].exclude,
    });
  const segmentSelect = (index: number) => {
    const chosen = segmentOf(conditions[index]);
    return (
      <Select
        data-testid={`evaluate-segment${suffix(index)}`}
        placeholder={t("Choose a segment")}
        selectedOption={chosen ? option(chosen.segmentId, chosen.name) : null}
        options={data.segments.map((s) => option(s.segmentId, s.name))}
        onChange={({ detail }) =>
          chooseSegment(index, detail.selectedOption.value ?? "")
        }
      />
    );
  };
  const values = (index: number) => {
    const chosen = segmentOf(conditions[index]);
    return (
      chosen && (
        <ConditionValues
          index={index}
          segment={chosen}
          condition={conditions[index]}
          onChange={(next) => setCondition(index, next)}
        />
      )
    );
  };
  const chooseMetric = (id: string) => {
    setMetric(id);
    setGroupBy("");
    setGrain("");
  };
  const run = () => {
    if (!entity) return;
    setPrevious(
      evaluate.data && ranWith !== inputs && ranMetric === metric
        ? summarize(evaluate.data, ranCounts, t)
        : undefined,
    );
    setRanWith(inputs);
    setRanCounts(metric === MEMBER_COUNT);
    setRanMetric(metric);
    evaluate.mutate(buildRequest(data, choices));
  };
  const copyLast = () =>
    setConditions((prev) => {
      const last = prev[prev.length - 1];
      return [...prev, { ...last, params: { ...last.params } }];
    });

  // The sentence is one message so a translation can place the link anywhere in it.
  const [beforeLink, afterLink] = t(
    "Evaluate a graph metric over a segment's members. SQL metrics are answered in the {playground}.",
  ).split("{playground}");

  return (
    <Container
      header={
        <Header
          variant="h1"
          description={
            <span data-testid="evaluate-what-it-runs">
              {beforeLink}
              <Link href="/playground">{t("Playground")}</Link>
              {afterLink}
            </span>
          }
        >
          {t("Evaluate metrics")}
        </Header>
      }
    >
      <SpaceBetween size="l">
        <DefinitionWarnings
          warnings={data.warnings}
          testId="evaluate-catalog-warnings"
        />
        <ColumnLayout columns={2}>
          <FormField label={t("Segment")}>{segmentSelect(0)}</FormField>
          <FormField label={t("Metric")}>
            <Select
              data-testid="evaluate-metric"
              placeholder={t("Choose a metric")}
              selectedOption={
                metricOptions.find((o) => o.value === metric) ?? null
              }
              options={metricOptions}
              onChange={({ detail }) =>
                chooseMetric(detail.selectedOption.value ?? "")
              }
            />
          </FormField>
        </ColumnLayout>
        {values(0)}
        {conditions.slice(1).map((_, k) => {
          const index = k + 1;
          return (
            <Container
              key={index}
              header={
                <Header
                  variant="h3"
                  actions={
                    <Button
                      data-testid={`evaluate-remove-condition-${index + 1}`}
                      onClick={() =>
                        setConditions((prev) =>
                          prev.filter((__, i) => i !== index),
                        )
                      }
                    >
                      {t("Remove")}
                    </Button>
                  }
                >
                  {t("Condition {number}", { number: index + 1 })}
                </Header>
              }
            >
              <SpaceBetween size="s">
                <FormField label={t("Segment")}>
                  {segmentSelect(index)}
                </FormField>
                {values(index)}
              </SpaceBetween>
            </Container>
          );
        })}
        <SpaceBetween direction="horizontal" size="s">
          <Button
            data-testid="evaluate-add-condition"
            iconName="add-plus"
            onClick={() => setConditions((prev) => [...prev, EMPTY_CONDITION])}
          >
            {t("Add condition")}
          </Button>
          <Button
            data-testid="evaluate-copy-condition"
            iconName="copy"
            onClick={copyLast}
          >
            {t("Copy last condition")}
          </Button>
          {conditions.length > 1 && (
            <FormField label={t("Combine the conditions")}>
              <Select
                data-testid="evaluate-segment-logic"
                selectedOption={option(
                  logic,
                  logic === "AND"
                    ? t("All conditions (AND)")
                    : t("Any condition (OR)"),
                )}
                options={[
                  option("AND", t("All conditions (AND)")),
                  option("OR", t("Any condition (OR)")),
                ]}
                onChange={({ detail }) => {
                  const chosen = detail.selectedOption.value;
                  setLogic(isOneOf(SEGMENT_LOGICS, chosen) ? chosen : "AND");
                }}
              />
            </FormField>
          )}
        </SpaceBetween>
        {conditions.length > MAX_CONDITIONS && (
          <Alert type="warning" data-testid="evaluate-condition-limit">
            {t(
              "{count} conditions; the API takes at most {max}, so it will refuse this call.",
              { count: conditions.length, max: MAX_CONDITIONS },
            )}
          </Alert>
        )}
        {exclusionRefused(choices) && (
          <Alert type="warning" data-testid="evaluate-exclusion-rule">
            {t(EXCLUSION_RULE)}
          </Alert>
        )}
        <ColumnLayout columns={4}>
          <FormField label={t("Group by (optional)")}>
            <Select
              data-testid="evaluate-group-by"
              selectedOption={option(groupBy, groupBy || t("None"))}
              options={[
                option("", t("None")),
                ...dimensions.map((d) => option(d)),
              ]}
              onChange={({ detail }) => {
                setGroupBy(detail.selectedOption.value ?? "");
                setGrain("");
              }}
            />
          </FormField>
          {groupBy && groupBy === metricInfo?.timeDimension && (
            <FormField label={t("Grain")}>
              <Select
                data-testid="evaluate-grain"
                selectedOption={option(
                  grain,
                  grain ||
                    t("Default ({grain})", {
                      grain: metricInfo.defaultTimeGrain ?? t("metric"),
                    }),
                )}
                options={[
                  option("", t("Default")),
                  ...TIME_GRAINS.map((g) => option(g)),
                ]}
                onChange={({ detail }) =>
                  setGrain(detail.selectedOption.value ?? "")
                }
              />
            </FormField>
          )}
          <FormField
            label={t("From (optional)")}
            constraintText={t("Inclusive")}
          >
            <Input
              data-testid="range-start"
              placeholder="YYYY-MM-DD"
              value={start}
              onChange={({ detail }) => setStart(detail.value)}
            />
          </FormField>
          <FormField label={t("To (optional)")} constraintText={t("Exclusive")}>
            <Input
              data-testid="range-end"
              placeholder="YYYY-MM-DD"
              value={end}
              onChange={({ detail }) => setEnd(detail.value)}
            />
          </FormField>
        </ColumnLayout>
        <Button
          data-testid="evaluate-run"
          variant="primary"
          loading={evaluate.isPending}
          disabled={
            !entity ||
            !metric ||
            conditions.some(
              (c) => missingParameters(segmentOf(c), c).length > 0,
            )
          }
          onClick={run}
        >
          {t("Run")}
        </Button>
        {!entity && (
          <Alert type="info">
            {t("Choose a segment or metric that identifies one member entity.")}
          </Alert>
        )}
        {current && evaluate.isError && (
          <Alert type="error">{evaluate.error.message}</Alert>
        )}
        {current && evaluate.data && !evaluate.isPending && (
          <AnswerView
            answer={evaluate.data}
            previous={previous}
            language={queryLanguage(choices.conditions.map((c) => c.segment))}
            counts={metric === MEMBER_COUNT}
          />
        )}
      </SpaceBetween>
    </Container>
  );
};
