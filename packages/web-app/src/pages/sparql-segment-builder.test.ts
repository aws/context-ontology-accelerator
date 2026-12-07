// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import trees from "@test-fixtures/sparql-builder-trees.json";
import {
  builderParameters,
  builderTree,
  compareKinds,
  conditionText,
  conditionsFromTree,
  isFullSelect,
  localName,
  newCondition,
  pathChoices,
  segmentQuery,
  type BuilderState,
  type ParameterDoc,
  type PropertyInfo,
  type SparqlTree,
  measureChoices,
} from "./sparql-segment-builder";

const S = "https://example.test/affinity/schema/";
const YOUTUBE = "https://example.test/affinity/id/app/youtube";

/** appAffinity as the affinity demo stores it (packages/metric-graph/tests/fixtures/affinity/demo_catalog.json). */
const APP_AFFINITY: SparqlTree = {
  languageVersion: "1.1",
  memberVariable: "member",
  pattern: [
    { s: { var: "member" }, p: `${S}appAffinity`, o: { var: "a" } },
    { s: { var: "a" }, p: `${S}target`, o: { param: "app" } },
    { s: { var: "a" }, p: `${S}score`, o: { var: "score" } },
  ],
  filters: [{ var: "score", op: "GT", value: { param: "minScore" } }],
};
const APP_PARAMETERS: ParameterDoc[] = [
  { name: "app", type: "entity", entityClass: `${S}App` },
  {
    name: "minScore",
    type: "number",
    minimum: "0",
    maximum: "1",
    default: "0.5",
    operator: ">=",
    operatorOverride: true,
  },
];

const PROPERTIES: PropertyInfo[] = [
  {
    uri: `${S}appAffinity`,
    label: "App affinity",
    domain: `${S}Household`,
    range: `${S}AppAffinity`,
    kind: "object",
  },
  {
    uri: `${S}target`,
    label: "Target",
    domain: `${S}AppAffinity`,
    range: `${S}App`,
    kind: "object",
  },
  {
    uri: `${S}score`,
    label: "Score",
    domain: `${S}AppAffinity`,
    range: "http://www.w3.org/2001/XMLSchema#decimal",
    kind: "datatype",
  },
  {
    uri: `${S}dma`,
    label: "DMA",
    domain: `${S}Household`,
    range: "http://www.w3.org/2001/XMLSchema#string",
    kind: "datatype",
  },
];

/** Household, COUNT, YouTube affinity > ?threshold (0.8), built through the form. */
function youtubeExample(): BuilderState {
  let state: BuilderState = { memberVariable: "member", conditions: [] };
  const target = newCondition(state, [`${S}appAffinity`, `${S}target`], "iri");
  target.value = { kind: "value", text: YOUTUBE };
  state = { ...state, conditions: [target] };
  const score = newCondition(state, [`${S}appAffinity`, `${S}score`], "number");
  score.comparator = ">";
  score.value = {
    kind: "parameter",
    parameter: {
      name: "threshold",
      type: "number",
      default: "0.8",
      operator: ">",
    },
  };
  return { ...state, conditions: [target, score] };
}

describe("the SPARQL Aggregation builder", () => {
  it("builds the example as stored text: both App affinity conditions describe one affinity", () => {
    const state = youtubeExample();
    expect(state.conditions[1].hops).toEqual(state.conditions[0].hops);
    const server = trees.cases.find(
      (c) => c.name === "an app affinity above a parameter",
    )!;
    expect(builderTree(state)).toEqual(server.tree);
    expect(builderParameters(state)).toEqual(server.parameters);
  });

  it("previews the query the metric runs, defaults filled in, IRIs in the class namespace compacted", () => {
    const state = youtubeExample();
    expect(
      segmentQuery(
        `${S}Household`,
        builderTree(state),
        builderParameters(state),
      ),
    ).toBe(
      [
        `PREFIX : <${S}>`,
        "SELECT (COUNT(DISTINCT ?member) AS ?value) WHERE {",
        "  ?member a :Household .",
        "  ?member :appAffinity ?appAffinity .",
        `  ?appAffinity :target <${YOUTUBE}> .`,
        "  ?appAffinity :score ?score .",
        "  FILTER (?score > 0.8)",
        "}",
      ].join("\n"),
    );
  });

  it.each(["SUM", "AVG", "MIN", "MAX"] as const)(
    "has no query to preview for %s until a property is chosen (never an empty predicate)",
    (agg) => {
      const state = youtubeExample();
      expect(
        segmentQuery(
          `${S}Household`,
          builderTree(state),
          builderParameters(state),
          { agg, property: "" },
        ),
      ).toBe("");
    },
  );

  it("previews SUM of a property once per member, not once per matching pattern", () => {
    const state = youtubeExample();
    const query = segmentQuery(
      `${S}Household`,
      builderTree(state),
      builderParameters(state),
      { agg: "SUM", property: `${S}income` },
    );
    expect(query).toBe(
      [
        `PREFIX : <${S}>`,
        "SELECT (SUM(?measured) AS ?value) WHERE {",
        "  {",
        "    SELECT DISTINCT ?member WHERE {",
        "      ?member a :Household .",
        "      ?member :appAffinity ?appAffinity .",
        `      ?appAffinity :target <${YOUTUBE}> .`,
        "      ?appAffinity :score ?score .",
        "      FILTER (?score > 0.8)",
        "    }",
        "  }",
        "  ?member :income ?measured .",
        "}",
      ].join("\n"),
    );
  });

  it("keeps a text value that looks like a number a plain literal: zip 02139 is not the integer 2139", () => {
    const state: BuilderState = { memberVariable: "member", conditions: [] };
    const zip = newCondition(state, [`${S}zip`], "text");
    zip.value = { kind: "value", text: "02139" };
    expect(
      builderTree({ ...state, conditions: [zip] }).filters?.[0].value,
    ).toEqual({ literal: "02139" });
  });

  it("previews a text value as written, even when it holds an IRI of the class namespace", () => {
    const state: BuilderState = { memberVariable: "member", conditions: [] };
    const note = newCondition(state, [`${S}note`], "text");
    note.value = { kind: "value", text: `<${S}App>` };
    const query = segmentQuery(
      `${S}Household`,
      builderTree({ ...state, conditions: [note] }),
      [],
    );
    expect(query).toContain(`FILTER (?note = "<${S}App>")`);
  });

  it("types a number value as the server's text parser does: decimal with a dot, integer without", () => {
    const state = youtubeExample();
    const score = state.conditions[1];
    score.value = { kind: "value", text: "0.8" };
    expect(builderTree(state).filters?.[0].value).toEqual({
      literal: "0.8",
      datatype: "http://www.w3.org/2001/XMLSchema#decimal",
    });
    score.value = { kind: "value", text: "3" };
    expect(builderTree(state).filters?.[0].value).toEqual({
      literal: "3",
      datatype: "http://www.w3.org/2001/XMLSchema#integer",
    });
  });

  it("starts a number condition as a number parameter (> ?incomeValue), never a typed literal save refuses", () => {
    const state: BuilderState = { memberVariable: "member", conditions: [] };
    const income = newCondition(state, [`${S}income`], "number");
    expect([income.comparator, income.value]).toEqual([
      ">",
      {
        kind: "parameter",
        parameter: { name: "incomeValue", type: "number", operator: ">" },
      },
    ]);
    const built = { ...state, conditions: [income] };
    expect(builderTree(built).filters).toEqual([
      { var: "income", op: "GT", value: { param: "incomeValue" } },
    ]);
    expect(builderParameters(built)).toEqual([
      { name: "incomeValue", type: "number", operator: ">" },
    ]);
  });

  it.each([
    ["number", ["parameter"]],
    ["text", ["value", "parameter"]],
    ["iri", ["value", "parameter"]],
  ] as const)("offers a %s condition to compare with %j", (kind, expected) => {
    expect(compareKinds(kind)).toEqual(expected);
  });

  it("offers each property of the class, and each property one relationship away", () => {
    expect(
      pathChoices(`${S}Household`, PROPERTIES).map((c) => [
        c.label,
        c.valueKind,
      ]),
    ).toEqual([
      ["App affinity", "iri"],
      ["App affinity › Target", "iri"],
      ["App affinity › Score", "number"],
      ["DMA", "text"],
    ]);
  });

  it("says a condition in words", () => {
    const [target, score] = youtubeExample().conditions;
    const label = (iri: string) =>
      PROPERTIES.find((p) => p.uri === iri)?.label ?? localName(iri);
    expect(conditionText(target, label)).toBe(
      "App affinity › Target = youtube",
    );
    expect(conditionText(score, label)).toBe(
      "App affinity › Score > ?threshold",
    );
  });
});

describe("a stored segment opens in the builder only when it fits", () => {
  it("reads the affinity demo's appAffinity back to the identical tree and parameters", () => {
    const state = conditionsFromTree(APP_AFFINITY, APP_PARAMETERS);
    expect(state).not.toBeNull();
    expect(
      state!.conditions.map((c) => [c.property, c.comparator, c.inline]),
    ).toEqual([
      [`${S}target`, "=", true],
      [`${S}score`, ">", false],
    ]);
    expect(builderTree(state!)).toEqual(APP_AFFINITY);
    expect(builderParameters(state!)).toEqual(APP_PARAMETERS);
  });

  it("opens as raw when a filter compares two variables", () => {
    const tree: SparqlTree = {
      ...APP_AFFINITY,
      filters: [{ var: "score", op: "GT", value: { var: "a" } }],
    };
    expect(conditionsFromTree(tree, APP_PARAMETERS)).toBeNull();
  });

  it("opens as raw when the triples are in an order the builder would not write", () => {
    const tree: SparqlTree = {
      ...APP_AFFINITY,
      pattern: [
        APP_AFFINITY.pattern[1],
        APP_AFFINITY.pattern[0],
        APP_AFFINITY.pattern[2],
      ],
    };
    expect(conditionsFromTree(tree, APP_PARAMETERS)).toBeNull();
  });

  it("opens as raw when a declared parameter is not used by any condition", () => {
    expect(
      conditionsFromTree(APP_AFFINITY, [
        ...APP_PARAMETERS,
        { name: "unused", type: "number" },
      ]),
    ).toBeNull();
  });

  it("opens as raw when a variable is reached twice", () => {
    const tree: SparqlTree = {
      languageVersion: "1.1",
      memberVariable: "member",
      pattern: [
        { s: { var: "member" }, p: `${S}appAffinity`, o: { var: "a" } },
        { s: { var: "member" }, p: `${S}brandAffinity`, o: { var: "a" } },
        { s: { var: "a" }, p: `${S}score`, o: { var: "score" } },
      ],
      filters: [
        { var: "score", op: "GT", value: { literal: "1", datatype: "x" } },
      ],
    };
    expect(conditionsFromTree(tree, [])).toBeNull();
  });

  it("opens as raw when a triple states a type (?member a :Household): the builder takes the class from the entity", () => {
    const tree: SparqlTree = {
      languageVersion: "1.1",
      memberVariable: "member",
      pattern: [
        {
          s: { var: "member" },
          p: "http://www.w3.org/1999/02/22-rdf-syntax-ns#type",
          o: { iri: `${S}Household` },
        },
      ],
    };
    expect(conditionsFromTree(tree, [])).toBeNull();
  });

  // A case marked refusedAtSave is a typed-literal tree an earlier release stored: it still opens and reads back,
  // but the server refuses it at save, so it is the only kind that holds a typed literal.
  it.each(trees.cases.map((c) => [c.name, c] as const))(
    "%s: holds a typed literal only when marked refusedAtSave",
    (_name, c) => {
      const tree = c.tree as SparqlTree;
      const terms = [
        ...tree.pattern.flatMap((t) => [t.s, t.o]),
        ...(tree.filters ?? []).map((f) => f.value),
      ];
      const typed = terms.filter((t) => t.datatype !== undefined);
      expect(typed.length > 0).toBe(
        "refusedAtSave" in c && c.refusedAtSave === true,
      );
    },
  );

  it.each(trees.cases.map((c) => [c.name, c] as const))(
    "%s: the builder writes the tree the server stores for the same text",
    (_name, c) => {
      const state = conditionsFromTree(
        c.tree as SparqlTree,
        c.parameters as ParameterDoc[],
      );
      expect(state).not.toBeNull();
      expect(builderTree(state!)).toEqual(c.tree);
    },
  );
});

describe("raw SPARQL needs a full SELECT", () => {
  it.each([
    ["SELECT ?member WHERE { ?member <p> ?o . }", true],
    [
      "PREFIX s: <https://example.test/>\nSELECT ?member WHERE {\n ?member s:p ?o .\n}",
      true,
    ],
    ["# a comment\nselect distinct ?member where { ?member <p> ?o }", true],
    ["?member <p> ?o .", false],
    ["{ ?member <p> ?o . }", false],
    ["SELECT ?member { ?member <p> ?o }", false],
  ])("%j is a full SELECT: %s", (text, full) => {
    expect(isFullSelect(text)).toBe(full);
  });

  const prefixes = (n: number) =>
    Array.from(
      { length: n },
      (_, i) => `PREFIX p${i}: <https://example.test/${i}/>`,
    ).join(" ");

  it.each([
    [`${prefixes(3)}\nSELECT ?member WHERE { ?member <p> ?o }`, true],
    [`${prefixes(3)} SELECT ?member WHERE { ?member <p> ?o }`, true],
    [`${prefixes(3)}\nSELECT ?member`, false],
  ])(
    "reads PREFIX declarations that share a line: %j is a full SELECT: %s",
    (text, full) => {
      expect(isFullSelect(text)).toBe(full);
    },
  );

  it("answers at once for many PREFIX declarations on one line before a SELECT with no WHERE", () => {
    const started = performance.now();
    expect(isFullSelect(`${prefixes(16)}\nSELECT ?x`)).toBe(false);
    expect(performance.now() - started).toBeLessThan(200);
  });

  // The reading must not change from the pattern the console used before,
  // /^\s*(?:(?:PREFIX\s+[^\n]*|#[^\n]*)\s*)*SELECT\b[\s\S]*\bWHERE\s*\{[\s\S]*\}\s*$/i, on the short
  // texts below. That pattern backtracks exponentially on long prologues, so it is not run here:
  // these are the only texts it read as a full SELECT, recorded once from it.
  const FULL_BEFORE = new Set([
    "SELECT ?m WHERE { ?m <p> ?o }",
    "SELECT ?m\nWHERE\n{ ?m <p> ?o }",
    "SELECT ?m where { ?m <p> ?o }",
    "SELECT ?m\nwhere\n{ ?m <p> ?o }",
    "select ?m WHERE { ?m <p> ?o }",
    "select ?m\nWHERE\n{ ?m <p> ?o }",
    "select ?m where { ?m <p> ?o }",
    "select ?m\nwhere\n{ ?m <p> ?o }",
  ]);
  const pieces = [
    "",
    " ",
    "\n",
    "PREFIX s: <x>",
    "prefix s: <x>",
    "# note",
    "SELECT ?m",
    "select ?m",
    "WHERE",
    "where",
    "{",
    "}",
    "{ ?m <p> ?o }",
    "SELECTED",
    "PREFIXED",
  ];
  const texts: string[] = [];
  for (const a of pieces)
    for (const b of pieces)
      for (const c of pieces)
        for (const d of [" ", "\n", ""]) texts.push(a + d + b + d + c);

  it("reads every short combination of prologue, SELECT, WHERE and braces as the old pattern did", () => {
    const differ = texts.filter((t) => isFullSelect(t) !== FULL_BEFORE.has(t));
    expect(differ).toEqual([]);
  });
});

describe("the properties a measure can aggregate", () => {
  const XSD_ = "http://www.w3.org/2001/XMLSchema#";
  const H = "https://example.test/affinity/schema/Household";
  const property = (name: string, range: string) => ({
    uri: `https://example.test/affinity/schema/${name}`,
    label: name,
    domain: H,
    range: XSD_ + range,
    kind: "datatype" as const,
  });
  const properties = [
    property("income", "decimal"),
    property("rating", "double"),
    property("weight", "float"),
    property("visits", "integer"),
  ];
  const names = (agg?: "SUM" | "AVG" | "MIN" | "MAX") =>
    measureChoices(H, properties, agg).map((p) => p.label);

  it.each(["SUM", "AVG"] as const)(
    "%s leaves out double and float properties, which the engine can't add exactly",
    (agg) => {
      expect(names(agg)).toEqual(["income", "visits"]);
    },
  );

  it.each(["MIN", "MAX", undefined] as const)(
    "%s offers every numeric property",
    (agg) => {
      expect(names(agg)).toEqual(["income", "rating", "weight", "visits"]);
    },
  );
});
