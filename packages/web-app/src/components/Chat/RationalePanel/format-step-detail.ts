// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  formatAppMessage,
  type AppMessage,
  type AppMessageValues,
} from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";
import { isRecord } from "@utils/type-guards";

/**
 * Per-step-type formatters that convert structured detail objects
 * from the backend into human-readable sentences for the execution plan.
 */

import {
  countText,
  shaclRulesLabel,
  skipReasonText,
} from "@components/Chat/shacl-summary";

type DetailRecord = Record<string, unknown>;

/** The last segment of an IRI ("…/ontology#hasAffinity" → "hasAffinity"); anything else as it is. */
const localName = (value: unknown): string => {
  const text = String(value);
  return /^https?:\/\//.test(text)
    ? (text.split(/[#/]/).filter(Boolean).pop() ?? text)
    : text;
};
type Formatter = (detail: DetailRecord, t: AppTranslate) => string;

const englishTranslate: AppTranslate = (
  message: AppMessage,
  values?: AppMessageValues,
) => formatAppMessage("en", message, values);

// Human-readable phrasing for raw backend error codes so the UI never shows
// snake_case identifiers like "vkg_translation_error".
const ERROR_CODE_LABELS: Readonly<Record<string, AppMessage>> = {
  vkg_translation_error: "Ontop could not translate the SPARQL to SQL",
  no_tables_retrieved: "no matching tables found",
  query_execution_error: "query execution failed",
  query_column_missing: "a column the query reads is not in the source",
  firewall_error: "firewall check failed",
  unsafe_sql: "generated SQL was not a safe SELECT",
  empty_sql: "the model returned no SQL",
  // Backend exception class names that reach the trace verbatim — map to a
  // reader-friendly cause so the demo never shows a raw "FooError".
  UnsafeSQLError: "the generated SQL was not a safe read-only SELECT",
  GraphQueryError: "the graph store did not respond in time",
  TimeoutError: "the request timed out",
  RetrieveError: "the search backend was unavailable",
  // Native SPARQL strategy decline reasons (t2.sparql.* steps).
  sparql_strategy_misconfigured:
    "no imported ontology links a class to this namespace's graph source",
  sparql_strategy_no_data_endpoint:
    "no verified graph source could be resolved for the matched classes",
  sparql_client_build_failed: "the graph source's engine is not supported",
  sparql_strategy_exec_failed: "the graph endpoint returned an error",
  sparql_firewall_rejected: "the generated SPARQL was rejected as unsafe",
  sparql_unstored_term:
    "the query names a term the data stores only under its sub-terms, and the rewrite did not fix it",
  sparql_label_mismatch:
    "a name in the query is stored differently in the data",
};

/** Plain-language reason for a SPARQL firewall rule (backend FirewallRule values). */
const SPARQL_FIREWALL_RULES: Readonly<Record<string, AppMessage>> = {
  F1_read_only: "only read-only queries are allowed",
  F2_graph_scope: "the query reached outside the source's graph",
  F3_result_bound: "the result could not be bounded",
  F4_fail_closed: "the query could not be checked safely",
  F5_federated: "federated (SERVICE) queries are not allowed",
  F6_work_bound: "the query could not carry the graph store's time limit",
  F7_grant: "the query reads a property your access does not include",
};

function humanizeError(value: unknown, t: AppTranslate): string {
  const raw = String(value ?? "").trim();
  const knownLabel = ERROR_CODE_LABELS[raw];
  if (knownLabel) return t(knownLabel);
  // Some backend errors arrive as "<code>: <detail>" (e.g.
  // "retrieve_failed: Vector search proxy returned an error"). Humanize the
  // leading code and keep a short, readable tail rather than leaking the raw
  // internal message.
  const prefixed = raw.match(/^([a-z][a-z0-9_]+):\s*(.+)$/);
  if (prefixed) {
    const code = prefixed[1];
    if (code === "retrieve_failed")
      return t("the search backend was unavailable");
    const label = ERROR_CODE_LABELS[code];
    return label ? t(label) : code.replace(/_/g, " ");
  }
  // Generic snake_case → sentence case for unknown codes.
  if (/^[a-z][a-z0-9_]+$/.test(raw)) return raw.replace(/_/g, " ");
  return raw;
}

// A bare exception class name (e.g. "VKGTranslationError") carries no useful
// info for end users — used to decide whether to append an error detail.
function isRawExceptionName(value: unknown): boolean {
  const raw = String(value ?? "").trim();
  return /^[A-Z][A-Za-z0-9]*(Error|Exception)$/.test(raw);
}

// Cap a list for inline display; full list stays in the raw detail/trace.
function summarizeList(items: unknown, t: AppTranslate, max = 5): string {
  if (!Array.isArray(items) || items.length === 0) return "";
  const shown = items.slice(0, max).join(", ");
  const extra = items.length - max;
  return extra > 0
    ? t("{items}, +{count} more", { items: shown, count: extra })
    : shown;
}

const _authorizeFormatter: Formatter = (d, t) => {
  const principal = d.principal ?? "unknown";
  if (d.decision === "allow")
    return t(
      "Access authorized for {principal} (no row/column restrictions).",
      { principal: String(principal) },
    );
  if (d.decision === "deny")
    return t("Access denied for principal {principal}.", {
      principal: String(principal),
    });
  return "";
};

const _firewallFormatter: Formatter = (d, t) => {
  // Backend emits {denied: false} on the pass path (t2.vkg.firewall) and
  // {decision: "authorized"} elsewhere.
  if (d.denied === false || d.decision === "authorized")
    return t("SQL firewall passed — query is a safe read-only SELECT.");
  // The firewall rejected the generated SQL; a non-fatal fallthrough to Tier 3.
  if (d.error)
    return t("SQL firewall blocked the query — {reason}.", {
      reason: humanizeError(d.error, t),
    });
  if (d.denied === true) return t("SQL firewall blocked the query.");
  if (d.reason) return String(d.reason);
  return "";
};

const _executeFormatter: Formatter = (d, t) => {
  const rows = d.rowCount ?? d.rows ?? 0;
  const tables = Array.isArray(d.tables)
    ? summarizeList(d.tables, t)
    : d.table
      ? String(d.table)
      : "";
  let msg = tables
    ? t("{rows} row(s) returned from {tables}.", {
        rows: String(rows),
        tables,
      })
    : t("{rows} row(s) returned.", { rows: String(rows) });
  if (d.truncated) msg += t(" (truncated)");
  return msg;
};

/** A graph value for display: an IRI by its last path segment, anything else as written. */
function graphValue(value: unknown): string {
  const text = String(value);
  return /^https?:\/\//.test(text) ? text.split(/[/#]/).pop() || text : text;
}

interface GraphCallSegment {
  readonly segment?: string;
  readonly params?: Readonly<Record<string, unknown>>;
  readonly polarity?: string;
}

interface GraphCallGroup {
  readonly logic?: string;
  readonly segments?: readonly GraphCallSegment[];
}

interface GraphCall {
  readonly entity?: string;
  readonly segments?: readonly GraphCallSegment[];
  readonly segmentLogic?: string;
  readonly segmentGroups?: readonly GraphCallGroup[];
  readonly read?: string;
  readonly groupBy?: readonly { readonly field?: string }[];
}

const optionalText = (value: unknown) =>
  value === undefined || typeof value === "string";

/** Absent, or a list whose every item passes ``item``. */
const optionalListOf = (value: unknown, item: (v: unknown) => boolean) =>
  value === undefined || (Array.isArray(value) && value.every(item));

const isGraphCallSegment = (value: unknown): value is GraphCallSegment =>
  isRecord(value) &&
  optionalText(value.segment) &&
  optionalText(value.polarity) &&
  (value.params === undefined || isRecord(value.params));

const isGraphCallGroup = (value: unknown): value is GraphCallGroup =>
  isRecord(value) &&
  optionalText(value.logic) &&
  optionalListOf(value.segments, isGraphCallSegment);

/** A graph call as the trace carries it, with every list it reads being one. */
function isGraphCall(value: unknown): value is GraphCall {
  return (
    isRecord(value) &&
    optionalText(value.entity) &&
    optionalText(value.segmentLogic) &&
    optionalText(value.read) &&
    optionalListOf(value.segments, isGraphCallSegment) &&
    optionalListOf(value.segmentGroups, isGraphCallGroup) &&
    optionalListOf(value.groupBy, (g) => isRecord(g) && optionalText(g.field))
  );
}

function graphSegment(s: GraphCallSegment, t: AppTranslate): string {
  const params = Object.entries(s.params ?? {})
    .map(([k, v]) => `${k} = ${graphValue(v)}`)
    .join(", ");
  return `${s.polarity === "exclude" ? t("not ") : ""}${s.segment ?? t("a segment")}${params ? ` (${params})` : ""}`;
}

const joiner = (logic: string | undefined, t: AppTranslate) =>
  logic === "OR" ? t(" or ") : t(" and ");

/** The call's conditions as read: a flat call in order; a grouped one positives and groups, then exclusions. */
function graphConditions(call: GraphCall, t: AppTranslate): string {
  const top = call.segments ?? [];
  const groups = call.segmentGroups ?? [];
  if (groups.length === 0)
    return top
      .map((s) => graphSegment(s, t))
      .join(joiner(call.segmentLogic, t));
  const bracketed = groups.map((g) =>
    t("({segments})", {
      segments: (g.segments ?? [])
        .map((s) => graphSegment(s, t))
        .join(joiner(g.logic, t)),
    }),
  );
  const positive = top
    .filter((s) => s.polarity !== "exclude")
    .map((s) => graphSegment(s, t));
  const excluded = top
    .filter((s) => s.polarity === "exclude")
    .map((s) => graphSegment(s, t));
  return [...positive, ...bracketed, ...excluded].join(
    joiner(call.segmentLogic, t),
  );
}

/** "Matched appAffinity (app = youtube, minScore = 0.8) on housemate, counting members." */
const _graphMatchFormatter: Formatter = (d, t) => {
  const call = d.call;
  if (!isGraphCall(call)) return "";
  const hasGroups = (call.segmentGroups ?? []).length > 0;
  if ((call.segments ?? []).length === 0 && !hasGroups) return "";
  const joined = graphConditions(call, t);
  const read =
    call.read === "members" ? t("listing members") : t("counting members");
  const groups = (call.groupBy ?? []).map((g) => g.field).filter(Boolean);
  const grouped = groups.length
    ? t(", grouped by {fields}", { fields: groups.join(", ") })
    : "";
  const entity = call.entity ? t(" on {entity}", { entity: call.entity }) : "";
  return t("Matched {segments}{entity}, {read}{grouped}.", {
    segments: joined,
    entity,
    read,
    grouped,
  });
};

/** "COA EvaluateMetrics answered ok (1 execution) as alice@example.com." */
const _evaluateFormatter: Formatter = (d, t) => {
  if (!d.engineStatus) return "";
  const n = Number(d.answerExecutions ?? 0);
  const as = d.principal
    ? t(" as {principal}", { principal: String(d.principal) })
    : "";
  return t(
    n === 1
      ? "COA EvaluateMetrics answered {status} ({count} execution){as}."
      : "COA EvaluateMetrics answered {status} ({count} executions){as}.",
    { status: String(d.engineStatus), count: String(n), as },
  );
};

/** The text of a shacl_validate step that ran (violations, or what passed). */
function shaclRanText(d: DetailRecord, t: AppTranslate): string {
  const isGraph =
    d.source === "tier3-graph" || d.instancesValidated !== undefined;
  const count = isGraph
    ? Number(d.instancesValidated ?? 0)
    : Number(d.rowsValidated ?? 0);
  const units = countText(count, isGraph ? "instance" : "row", t);
  const violations = Number(d.violationCount ?? 0);
  const constraints = Number(d.constraintsChecked ?? 0);
  const rules = Number(d.rulesChecked ?? 0);
  const counted = constraints > 0 || rules > 0;
  const checked = shaclRulesLabel(
    { constraintsChecked: constraints, rulesChecked: rules },
    t,
  );
  if (violations > 0) {
    const warnings = countText(violations, "rule warning", t);
    const values = { warnings, units, rules: checked };
    // Row path keeps the "(rows still returned)" reassurance (the answer did
    // include those rows); graph path has no rows to return, so it is omitted.
    // Older traces carry no rule counts — drop the "checked" clause then.
    if (isGraph) {
      return counted
        ? t("{warnings} across {units}; {rules} checked.", values)
        : t("{warnings} across {units}.", values);
    }
    return counted
      ? t(
          "{warnings} across {units} (rows still returned); {rules} checked.",
          values,
        )
      : t("{warnings} across {units} (rows still returned).", values);
  }
  const partial = typeof d.partialError === "string" && d.partialError;
  if (partial) {
    return counted
      ? t("{rules} checked across {units}.", { rules: checked, units })
      : t("Rules checked across {units}.", { units });
  }
  if (counted) {
    return t("{rules} checked across {units} — all passed.", {
      rules: checked,
      units,
    });
  }
  return t("Rules checked across {units} — all passed.", { units });
}

const stepFormatters: Record<string, Formatter> = {
  "t1.graph_match": _graphMatchFormatter,
  "t1.evaluate": _evaluateFormatter,
  "t1.metric_match": (d, t) => {
    // Tier-1 matched a metric but the question carried a qualifier the metric's
    // fixed SQL cannot express (a filter, grouping, or time window), so it
    // declined rather than return the unfiltered aggregate. Checked before the
    // metricName branch — a bypass is not a resolution and carries no confidence.
    if (d.unhandledQualifier) {
      return t(
        'Matched {metric} but "{qualifier}" can\'t be applied to it; routing to structured query.',
        {
          metric: String(d.metricName ?? t("a metric")),
          qualifier: String(d.unhandledQualifier),
        },
      );
    }
    if (d.metricName) {
      const matchSource = String(d.matchSource ?? "exact");
      return t("Resolved to {metric} ({source}, confidence {confidence}).", {
        metric: String(d.metricName),
        source: matchSource === "exact" ? t("exact") : matchSource,
        confidence: String(d.confidence ?? 1.0),
      });
    }
    // No metric matched — don't echo the query (it's already on screen above);
    // state what happens next instead. The backend miss detail is
    // {query_length: N} (no metricName), so treat any non-match detail as a miss.
    if (
      d.query !== undefined ||
      d.matchCount !== undefined ||
      d.query_length !== undefined
    ) {
      return t("No matching metric; routing to structured query.");
    }
    return "";
  },

  "query.embed": (d, t) => {
    if (d.dimensions)
      return t("Embedded query ({count} dimensions).", {
        count: String(d.dimensions),
      });
    if (d.error)
      return t("Embedding failed: {error}", {
        error: String(d.message || d.error),
      });
    return "";
  },

  "t2.vkg.context": (d, t) => {
    const classes = d.classCount ?? d.classes ?? 0;
    const props = d.propertyCount ?? d.properties ?? 0;
    return t(
      "{classes} classes, {properties} properties pulled from the published ontology.",
      { classes: String(classes), properties: String(props) },
    );
  },

  "t2.vkg.translate": (d, t) => {
    if (d.confidence)
      return t("NL → SPARQL with confidence {confidence}.", {
        confidence: String(d.confidence),
      });
    const parts: string[] = [];
    if (d.dialect)
      parts.push(t("Dialect={dialect}", { dialect: String(d.dialect) }));
    if (d.tables) {
      const tables = Array.isArray(d.tables)
        ? d.tables.join(", ")
        : String(d.tables);
      parts.push(t("Tables: {tables}", { tables }));
    }
    return parts.length > 0 ? `${parts.join(". ")}.` : "";
  },

  "t2.vkg.validate": (d, t) => {
    if (d.valid === true || d.status === "clean") return t("Parsed clean.");
    if (d.error)
      return t("Validation error: {error}", { error: String(d.error) });
    return "";
  },

  "t2.vkg.retry": (d, t) => {
    if (d.reason) {
      // Strip the "retry also failed: <code>" wrapper and humanize the code.
      const reason = String(d.reason).replace(/^retry also failed:\s*/i, "");
      return t("Retry failed — {reason}.", {
        reason: humanizeError(reason, t),
      });
    }
    if (d.error)
      return t("Retry failed — {reason}.", {
        reason: humanizeError(d.error, t),
      });
    return "";
  },

  "t2.vkg.compile": (d, t) => {
    // Ontop SPARQL→SQL translation. On failure this is what triggers the retry.
    // Suppress a bare exception class name (no user value); the base message
    // already explains the failure.
    // Serve refused a translation made against the mapping of another ontology
    // version (the VKG reloads after a deploy): not a translation failure.
    if (d.error === "vkg_version_skew") {
      return t(
        "The VKG still serves {vkgVersion}; the ontology is {ontologyVersion}.",
        {
          vkgVersion: String(d.vkgVersion ?? ""),
          ontologyVersion: String(d.ontologyVersion ?? ""),
        },
      );
    }
    if (d.error) {
      return isRawExceptionName(d.error)
        ? t("Ontop could not translate SPARQL to SQL.")
        : t("Ontop could not translate SPARQL to SQL: {reason}.", {
            reason: humanizeError(d.error, t),
          });
    }
    const parts: string[] = [];
    if (d.dialect)
      parts.push(t("dialect {dialect}", { dialect: String(d.dialect) }));
    const tables = summarizeList(d.tables, t);
    if (tables) parts.push(t("tables: {tables}", { tables }));
    return parts.length > 0
      ? t("Translated to SQL ({details}).", { details: parts.join(", ") })
      : t("Translated SPARQL to SQL.");
  },

  "t2.sql.generate": (d, t) => {
    // Error path: the NL→SQL strategy couldn't produce SQL (e.g. its schema
    // retrieval was unavailable). This is a non-fatal fallthrough — the VKG
    // (Ontop) strategy runs next — so phrase it as "skipped", not a hard error.
    if (d.error) {
      return t("NL→SQL skipped ({reason}); falling back to VKG.", {
        reason: humanizeError(d.error, t),
      });
    }
    const conf = d.confidence;
    const tables = summarizeList(d.tables, t);
    const parts: string[] = [];
    if (conf !== undefined)
      parts.push(t("confidence {confidence}", { confidence: String(conf) }));
    if (tables) parts.push(t("tables: {tables}", { tables }));
    return parts.length > 0
      ? t("SQL generated ({details}).", { details: parts.join(", ") })
      : t("SQL generated.");
  },

  "t1.authorize": _authorizeFormatter,
  "t2.sql.authorize": _authorizeFormatter,
  "t2.vkg.authorize": _authorizeFormatter,

  "t1.firewall": _firewallFormatter,
  "t2.sql.firewall": _firewallFormatter,
  "t2.vkg.firewall": _firewallFormatter,

  "t1.execute": _executeFormatter,
  "t2.sql.execute": _executeFormatter,

  "t2.sql.vote": (d, t) => {
    if (d.skippedReason === "deadline")
      return t("Vote skipped: not enough time left before the deadline.");
    if (typeof d.votes === "number" && typeof d.k === "number")
      return t("{votes} of {k} SQL candidates agreed on the result.", {
        votes: d.votes,
        k: d.k,
      });
    return t("SQL candidates compared.");
  },
  "t2.vkg.execute": _executeFormatter,

  "t3.vector_search": (d, t) => {
    if (d.chunks !== undefined)
      return t("{count} chunks retrieved.", { count: String(d.chunks) });
    if (d.itemCount !== undefined)
      return t("{count} items retrieved.", { count: String(d.itemCount) });
    return "";
  },

  "t3.graph_traverse": (d, t) => {
    if (d.entities !== undefined)
      return t("{count} entities found.", { count: String(d.entities) });
    if (d.itemCount !== undefined)
      return t("{count} items.", { count: String(d.itemCount) });
    return "";
  },

  "t3.synthesize": (d, t) => {
    if (d.outputTokens)
      return t("{input} → {output} tokens.", {
        input: String(d.inputTokens ?? "?"),
        output: String(d.outputTokens),
      });
    if (d.tokenCount)
      return t("Generated {count} tokens.", {
        count: String(d.tokenCount),
      });
    return "";
  },

  "t3.retrieve": (d, t) => {
    const count = Array.isArray(d.sources) ? d.sources.length : 0;
    return count
      ? t("{count} sources in parallel.", { count })
      : t("Parallel retrieval.");
  },

  // graphrag-toolkit lexical retriever (TIER3_STRATEGY=lexical-baseline).
  // Backend sends a STRING detail ("strategy=chunk_based_semantic; 5 nodes
  // retrieved"), which formatStepDetail passes through directly — this handler
  // only fires if the detail is ever upgraded to a structured object.
  lexical_baseline_retrieve: (d, t) => {
    const nodes = d.nodes ?? d.itemCount ?? d.count;
    if (nodes !== undefined)
      return d.strategy
        ? t("Retrieved {count} document chunk(s) via {strategy}.", {
            count: String(nodes),
            strategy: String(d.strategy),
          })
        : t("Retrieved {count} document chunk(s).", {
            count: String(nodes),
          });
    if (d.error)
      return t("Lexical retrieval failed: {reason}.", {
        reason: humanizeError(d.error, t),
      });
    return "";
  },

  "t2.sql.failed": (d, t) => strategyFailedDetail(d, t),
  "t2.vkg.failed": (d, t) => strategyFailedDetail(d, t),
  "t2.sparql.failed": (d, t) => strategyFailedDetail(d, t),

  // The data checks a graph query passes before it runs (backend StepId.T2_SPARQL_VALIDATE with a reason): a term
  // the store holds no data under, and names compared the way they are not stored. Each names what was found, so
  // the trace says why the query was rewritten rather than showing the reason code.
  "t2.sparql.validate": (d, t) => {
    if (d.reason === "sparql_unstored_term") {
      const children = isRecord(d.storedChildren) ? d.storedChildren : {};
      const pairs = Object.entries(children)
        .map(([term, kids]) =>
          t("{term} (its data is under {children})", {
            term: localName(term),
            children: (Array.isArray(kids) ? kids : [])
              .map(localName)
              .join(", "),
          }),
        )
        .join("; ");
      return t(
        "No data is stored under {pairs}. The store does not infer, so the query was rewritten to name the stored terms.",
        {
          pairs:
            pairs ||
            (Array.isArray(d.terms) ? d.terms.map(localName).join(", ") : ""),
        },
      );
    }
    if (d.reason === "sparql_label_mismatch") {
      const names = isRecord(d.names) ? d.names : {};
      const parts = Object.entries(names).map(([name, info]) => {
        const entry: { stored?: unknown; reason?: unknown } = isRecord(info)
          ? info
          : {};
        const raw = Array.isArray(info)
          ? info
          : Array.isArray(entry.stored)
            ? entry.stored
            : [];
        const stored = raw.map((s) => `"${localName(s)}"`).join(", ");
        if (entry.reason === "pattern")
          return t(
            '"{name}" was a pattern of spellings; asked for the name itself',
            { name },
          );
        if (entry.reason === "similar")
          return stored
            ? t(
                '"{name}" is not stored; the closest stored names are {stored}',
                { name, stored },
              )
            : t('"{name}" is not stored', { name });
        return stored
          ? t('"{name}" is stored as {stored}', { name, stored })
          : t('"{name}" is not stored as written', { name });
      });
      return t(
        "Names checked against the data: {parts}. The query was rewritten once.",
        {
          parts: parts.join("; "),
        },
      );
    }
    return "";
  },

  "t2.sparql.firewall": (d, t) => {
    if (d.rule) {
      const rule = SPARQL_FIREWALL_RULES[String(d.rule)];
      const why = rule ? t(rule) : humanizeError(d.rule, t);
      return t("Blocked — {reason}", { reason: why });
    }
    return d.limit
      ? t("Passed; capped at {limit} rows.", { limit: String(d.limit) })
      : t("Passed.");
  },

  "t2.sparql.execute": (d, t) => {
    if (d.reason || d.error) {
      return t("Graph query failed — {reason}", {
        reason: humanizeError(d.message ?? d.error ?? d.reason, t),
      });
    }
    if (typeof d.rowCount !== "number") return t("Graph query executed.");
    const rows = String(d.rowCount);
    return d.dataSourceId
      ? t("Returned {rows} row(s) from source {source}.", {
          rows,
          source: String(d.dataSourceId),
        })
      : t("Returned {rows} row(s).", { rows });
  },

  "t2.strategy_selected": (d, t) => {
    const friendly = STRATEGY_DISPLAY_NAMES[String(d.strategy)] ?? d.strategy;
    return friendly
      ? t("Chose {strategy}.", { strategy: String(friendly) })
      : t("Strategy selected.");
  },

  shacl_validate: (d, t) => {
    // runtime SHACL validation. Two sources with different units:
    //  - ROW path (Tier-1/Tier-2 structured): detail has {rowsValidated, ...} and
    //    the offending UNIT is a returned row ("across N rows (rows still returned)").
    //  - GRAPH path (Tier-3 unstructured): detail has {instancesValidated, source:
    //    "tier3-graph"} — there are NO rows (the answer is synthesized prose), so
    //    the offending unit is a validated namespace INSTANCE; use instance wording
    //    and omit the "rows still returned" clause.
    // A SKIP must never read as a clean pass — surface the honest reason first.
    if (typeof d.skipReason === "string" && d.skipReason) {
      return t("Rules: validation skipped — {reason}.", {
        reason: skipReasonText(d.skipReason, d, t),
      });
    }
    const summary = shaclRanText(d, t);
    // One plugin errored or timed out: what is shown is only part of the rules.
    if (typeof d.partialError === "string" && d.partialError) {
      return t("{summary} Some rules could not be checked — {reason}.", {
        summary,
        reason: skipReasonText(d.partialError, d, t),
      });
    }
    return summary;
  },
  shacl_blocking: (d, t) => {
    // strict-mode blocking. Detail: {blocking, rowsWithheld, rowsReturned}.
    const withheld = Number(d.rowsWithheld ?? 0);
    const returned = Number(d.rowsReturned ?? 0);
    return t(
      "{withheld} suppressed — did not satisfy rules (strict mode); {returned} returned.",
      {
        withheld: countText(withheld, "row", t),
        returned: countText(returned, "conforming row", t),
      },
    );
  },
};

/** Human-friendly names for the Tier-2 strategy identifiers. */
const STRATEGY_DISPLAY_NAMES: Record<string, string> = {
  nl_to_sql: "NL→SQL",
  ontop: "VKG (Ontop)",
  nl_to_sparql: "NL→SPARQL (graph)",
};

/** Detail for an abandoned-strategy step: explain why it was skipped. */
function strategyFailedDetail(d: DetailRecord, t: AppTranslate): string {
  if (d.reason === "guardrail_masked_literal") {
    return t(
      "A value in the question was masked by the privacy filter, so the SQL was not run.",
    );
  }
  if (typeof d.reason === "string" && d.reason.startsWith("sparql_")) {
    return t("Abandoned — {reason}.", { reason: humanizeError(d.reason, t) });
  }
  if (d.reason === "degenerate_no_mapping") {
    return t(
      "The query matched no mapping in the ontology, so it carried no data — trying another approach.",
    );
  }
  if (d.reason === "empty_low_confidence") {
    const conf =
      typeof d.confidence === "number"
        ? t(" (confidence {confidence})", {
            confidence: String(d.confidence),
          })
        : "";
    return t(
      "Returned no rows with low confidence{confidence} — trying another approach.",
      { confidence: conf },
    );
  }
  if (d.message)
    return t("Abandoned — {reason}.", {
      reason: humanizeError(d.message, t),
    });
  if (d.error)
    return t("Abandoned — {reason}.", {
      reason: humanizeError(d.error, t),
    });
  return t("Strategy abandoned; trying another approach.");
}

const NOISE_VALUES = new Set(["ok", "empty", "null", "{}", "[]", "none"]);

const STEP_FALLBACKS = {
  "t1.metric_match": "Checked metric catalog.",
  "query.embed": "Query embedded.",
  "t2.vkg.context": "Ontology context loaded.",
  "t2.vkg.translate": "SPARQL generated.",
  "t2.vkg.validate": "Passed.",
  "t2.vkg.compile": "Translated SPARQL to SQL.",
  "t2.sql.generate": "SQL generated.",
  "t1.authorize": "Authorized.",
  "t2.sql.authorize": "Authorized.",
  "t2.vkg.authorize": "Authorized.",
  "t1.firewall": "SQL firewall passed.",
  "t2.sql.firewall": "SQL firewall passed.",
  "t2.vkg.firewall": "SQL firewall passed.",
  "t1.execute": "Query executed.",
  "t2.sql.execute": "Query executed.",
  "t2.sql.vote": "SQL candidates compared.",
  "t2.vkg.execute": "Query executed.",
  "t3.vector_search": "Knowledge base searched.",
  "t3.graph_traverse": "Graph traversed.",
  "t3.synthesize": "Response synthesized.",
  "t3.retrieve": "Parallel retrieval complete.",
  lexical_baseline_retrieve: "Document chunks retrieved.",
  "t3.catalog_context": "Catalog context loaded.",
  "t2.vkg.retry": "Retry attempted.",
  "t2.sql.failed": "NL→SQL strategy abandoned.",
  "t2.vkg.failed": "VKG strategy abandoned.",
  "t2.sparql.context": "Graph ontology context loaded.",
  "t2.sparql.translate": "SPARQL generated.",
  "t2.sparql.validate": "Passed.",
  "t2.sparql.firewall": "SPARQL firewall passed.",
  "t2.sparql.execute": "Graph query executed.",
  "t2.sparql.failed": "NL→SPARQL strategy abandoned.",
  "t2.strategy_selected": "Strategy selected.",
  "t2.dropped": "A Tier 2 result was not used because its confidence was low.",
  "routing.select": "Intent routed.",
  shacl_validate: "Result rows validated against rules.",
  shacl_blocking: "Non-conforming rows withheld from the answer (strict mode).",
} satisfies Record<string, AppMessage>;

/** The parts of a trace step its description is built from. */
export interface StepDetailSource {
  readonly step: string;
  readonly detail?: string | Record<string, unknown> | null;
  readonly message?: string | null;
}

/**
 * Describe a trace step for the execution plan. Serve's plain-language
 * `message` wins: it is shown as is, even when `detail` was withheld from the
 * caller. Otherwise the detail is formatted, with a fallback description when
 * the backend sends no structured detail.
 */
export function formatStepDetail(
  { step: stepName, detail, message }: StepDetailSource,
  translate: AppTranslate = englishTranslate,
): string {
  if (message) return message;
  const fallback = STEP_FALLBACKS[stepName as keyof typeof STEP_FALLBACKS];
  if (!detail) return fallback ? translate(fallback) : "";

  if (typeof detail === "object") {
    const formatter = stepFormatters[stepName];
    if (formatter) {
      const result = formatter(detail, translate);
      if (result) return result;
    }
    if (detail.message && typeof detail.message === "string") {
      return String(detail.message);
    }
    if (detail.error && typeof detail.error === "string") {
      return String(detail.error);
    }
    if (detail.reason && typeof detail.reason === "string") {
      return String(detail.reason);
    }
    return fallback ? translate(fallback) : "";
  }

  const trimmed = detail.trim();
  if (NOISE_VALUES.has(trimmed.toLowerCase())) {
    return fallback ? translate(fallback) : "";
  }

  // Some backend steps send terse string details; turn them into sentences.
  if (stepName === "t2.vkg.context") {
    const m = trimmed.match(/(\d+)\s+classes?,\s*(\d+)\s+properties?/i);
    if (m)
      return translate(
        "{classes} classes, {properties} properties pulled from the published ontology.",
        { classes: m[1], properties: m[2] },
      );
  }
  if (stepName === "t2.vkg.translate") {
    const m = trimmed.match(/confidence=([\d.]+)/i);
    if (m)
      return translate("NL → SPARQL with confidence {confidence}.", {
        confidence: m[1],
      });
  }
  // Tier 1 declines when more than one metric matches. The backend sends a bare
  // "<n> metrics" string; pluralize the count.
  if (stepName === "t1.metric_match") {
    const m = trimmed.match(/^(\d+)\s+metrics?$/i);
    if (m) {
      const n = Number(m[1]);
      return translate(
        n === 1
          ? "Question matched {count} metric, so it is ambiguous for the single-metric path; routing to structured query."
          : "Question matched {count} metrics, so it is ambiguous for the single-metric path; routing to structured query.",
        { count: n },
      );
    }
  }
  // The NL→SQL generate step sends its failure detail as a bare string.
  if (stepName === "t2.sql.generate") {
    return translate("NL→SQL skipped ({reason}); falling back to VKG.", {
      reason: humanizeError(trimmed, translate),
    });
  }

  // Lexical retriever sends "strategy=<name>; <N nodes retrieved |
  // TimeoutError after Xs | GraphQueryError>". On error it returns no chunks.
  if (stepName === "lexical_baseline_retrieve") {
    const outcome = trimmed.replace(/^strategy=[^;]*;\s*/i, "");
    const nodeMatch = outcome.match(/^(\d+)\s+nodes?\s+retrieved/i);
    if (nodeMatch)
      return translate("Retrieved {count} document chunk(s).", {
        count: nodeMatch[1],
      });
    if (/timeouterror/i.test(outcome))
      return translate("No documents retrieved — the graph store timed out.");
    if (/^[A-Za-z]+Error/.test(outcome))
      return translate("No documents retrieved — {reason}.", {
        reason: humanizeError(outcome.match(/^[A-Za-z]+Error/)?.[0], translate),
      });
    return outcome || (fallback ? translate(fallback) : "");
  }

  // Python-style dicts or JSON — try to extract message
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      const jsonStr = trimmed.includes("'")
        ? trimmed.replace(/'/g, '"')
        : trimmed;
      const parsed = JSON.parse(jsonStr);
      if (typeof parsed === "object" && parsed !== null) {
        const msg =
          parsed.error || parsed.message || parsed.detail || parsed.reason;
        if (typeof msg === "string") return msg;
      }
      return fallback ? translate(fallback) : "";
    } catch {
      return fallback ? translate(fallback) : "";
    }
  }

  if (/^[a-z][a-z0-9_]+$/.test(trimmed)) {
    return trimmed.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
  }

  return trimmed;
}
