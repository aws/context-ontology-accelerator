// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import stored from "@test-fixtures/definition-text.json";
import parity from "@test-fixtures/yaml-parity.json";
import { loadableRecord, readDefinition } from "./definition-paste";

const RECORD = {
  name: "completed_revenue",
  description: "Revenue of completed orders.",
  dataSourceId: "s1",
  sourceTable: "orders",
  expression: {
    dialects: [
      {
        dialect: "POSTGRESQL",
        expression:
          "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed'",
      },
    ],
  },
  unit: "USD",
  aiContext: { synonyms: ["revenue"] },
};

const OSSIE = {
  version: "0.2.0",
  name: "GOLDEN",
  datasets: [
    {
      name: "orders",
      source: "sales.orders",
      primary_key: ["order_id"],
      fields: [],
      custom_extensions: [
        {
          vendor_name: "COA",
          data: '{"dataSourceId": "affinity_sql", "sourceKind": "table"}',
        },
      ],
    },
  ],
  metrics: [
    {
      name: "revenue",
      description: "Total order amount",
      expression: {
        dialects: [{ dialect: "ANSI_SQL", expression: "SUM(orders.amount)" }],
      },
      custom_extensions: [],
    },
  ],
};

describe("reading a pasted definition", () => {
  it("reads a metric record as it is", () => {
    expect(readDefinition(JSON.stringify(RECORD))).toEqual({
      kind: "record",
      record: RECORD,
    });
  });

  it("reads the one record of a metric-record file", () => {
    const file = { format: "coa-metric-records", metrics: [RECORD] };
    expect(readDefinition(JSON.stringify(file))).toEqual({
      kind: "record",
      record: RECORD,
    });
  });

  it("asks for one metric when a file holds several", () => {
    const file = { format: "coa-metric-records", metrics: [RECORD, RECORD] };
    expect(readDefinition(JSON.stringify(file))).toEqual({
      kind: "error",
      message:
        "The file holds {count} metrics; paste one, or import the file instead.",
      values: { count: 2 },
    });
  });

  it("names a field the record shape does not have", () => {
    expect(
      readDefinition(JSON.stringify({ ...RECORD, owner: "x", tier: 1 })),
    ).toEqual({
      kind: "error",
      message: "A metric record has no field {fields}.",
      values: { fields: "owner, tier" },
    });
  });

  it("reads a COA-native segment entry, and a file's one segment with its entity", () => {
    expect(readDefinition(JSON.stringify(stored.entry))).toEqual({
      kind: "segment",
      segment: stored.entry,
    });
    const entity = {
      kind: "entity",
      key: "housemate",
      document: { name: "housemate" },
    };
    const file = {
      format: "coa-native-governed-model",
      documents: [entity, stored.entry],
    };
    expect(readDefinition(JSON.stringify(file))).toEqual({
      kind: "segment",
      segment: stored.entry,
      entity,
    });
  });

  it("reads an Ossie file's one metric as an aggregate over its dataset's table", () => {
    expect(readDefinition(JSON.stringify(OSSIE))).toEqual({
      kind: "ossie",
      measure: {
        name: "revenue",
        description: "Total order amount",
        table: "orders",
        aggregate: "SUM",
        column: "amount",
        dataSourceId: "affinity_sql",
      },
    });
  });

  it.each(["0.2.0.dev0", "0.2.5", "0.2.3rc1"])(
    "reads an Ossie %s file's metric as it reads a 0.2.0 file's",
    (version) => {
      expect(readDefinition(JSON.stringify({ ...OSSIE, version }))).toEqual(
        readDefinition(JSON.stringify(OSSIE)),
      );
    },
  );

  describe("a parameterized metric in COA's own Ossie export", () => {
    const fragmentRecord = {
      name: "big_spenders",
      description: "Customers whose total spending exceeds the chosen amount.",
      dataSourceId: "shop_sales",
      sourceTable: "customers",
      aiContext: { synonyms: ["spent", "big spenders"] },
      fragment: {
        memberKey: "c.customer_id",
        subject: ["customer", "customers"],
        dimensions: { city: "c.city" },
        filters: [{ column: "t.total_amount", op: "gt", param: "min_total" }],
        parameters: [{ name: "min_total", type: "number", default: "100" }],
        presets: { vip: { min_total: "500" } },
      },
    };
    const exported = (record: unknown, name = "big_spenders") => ({
      ...OSSIE,
      datasets: [
        { ...OSSIE.datasets[0], name: "customers", source: "shop.customers" },
      ],
      metrics: [
        {
          name,
          description: fragmentRecord.description,
          expression: {
            dialects: [
              {
                dialect: "ANSI_SQL",
                expression: "COUNT(DISTINCT customers.customer_id)",
              },
            ],
          },
          custom_extensions: [
            {
              vendor_name: "COA",
              data: JSON.stringify({ fragmentMetric: JSON.stringify(record) }),
            },
          ],
        },
      ],
    });

    const { dataSourceId: _exportingSource, ...portable } = fragmentRecord;
    const carrying = (entry: unknown) => {
      const file = exported(fragmentRecord);
      file.metrics[0].custom_extensions = [
        { vendor_name: "COA", data: JSON.stringify({ fragmentMetric: entry }) },
      ];
      return file;
    };

    it("fills the form with the whole parameterized metric, not an unfiltered count", () => {
      expect(readDefinition(JSON.stringify(exported(fragmentRecord)))).toEqual({
        kind: "record",
        record: portable,
      });
    });

    it("leaves the data source for the user to pick: the export's is the exporting namespace's", () => {
      const read = readDefinition(JSON.stringify(exported(fragmentRecord)));
      expect(read.kind === "record" && "dataSourceId" in read.record).toBe(
        false,
      );
    });

    it("reads an entry that is already an object as one that is a JSON string", () => {
      expect(readDefinition(JSON.stringify(carrying(fragmentRecord)))).toEqual({
        kind: "record",
        record: portable,
      });
    });

    it("fills the form from one Ossie metric copied out of the export", () => {
      const metric = exported(fragmentRecord).metrics[0];
      expect(readDefinition(JSON.stringify(metric))).toEqual({
        kind: "record",
        record: portable,
      });
    });

    it("refuses a carried record with a field the form does not know, and never falls back to the count", () => {
      const read = readDefinition(
        JSON.stringify(
          carrying(JSON.stringify({ ...fragmentRecord, id: "m-1" })),
        ),
      );
      expect(read.kind).toBe("error");
      expect(JSON.stringify(read)).not.toContain("COUNT(DISTINCT");
    });

    it("keeps the name the file gives the metric", () => {
      const read = readDefinition(
        JSON.stringify(exported(fragmentRecord, "big_spenders_copy")),
      );
      expect(read).toMatchObject({
        kind: "record",
        record: { name: "big_spenders_copy" },
      });
    });

    it.each([
      ["is not JSON", "{not json"],
      ["has no fragment", JSON.stringify({ name: "big_spenders" })],
      [
        "has a fragment that is not an object",
        JSON.stringify({ name: "x", fragment: "x" }),
      ],
      ["is null", null],
      ["is a number", 7],
    ])(
      "refuses a fragmentMetric entry that %s, rather than filling a count",
      (_why, entry) => {
        const file = exported(fragmentRecord);
        file.metrics[0].custom_extensions = [
          {
            vendor_name: "COA",
            data: JSON.stringify({ fragmentMetric: entry }),
          },
        ];
        expect(readDefinition(JSON.stringify(file))).toMatchObject({
          kind: "error",
          message:
            "The Ossie metric {name} carries a parameterized metric the console cannot read. Use Import instead.",
          values: { name: "big_spenders" },
        });
      },
    );
  });

  it.each([
    ['SUM("window"."order")', "SUM", "order"],
    ['COUNT(DISTINCT window."order")', "COUNT_DISTINCT", "order"],
    ['MAX("window".amount)', "MAX", "amount"],
  ])(
    "reads quoted simple identifiers from %s",
    (expression, aggregate, column) => {
      const doc = structuredClone(OSSIE);
      doc.datasets[0].name = "window";
      doc.metrics[0].expression.dialects[0].expression = expression;
      expect(readDefinition(JSON.stringify(doc))).toMatchObject({
        kind: "ossie",
        measure: {
          table: "orders",
          column,
          aggregate,
          dataSourceId: "affinity_sql",
        },
      });
    },
  );

  function fragmentCountWithMemberField(field: Record<string, unknown>) {
    return JSON.stringify({
      ...OSSIE,
      datasets: [{ ...OSSIE.datasets[0], fields: [field] }],
      metrics: [
        {
          name: "members",
          expression: {
            dialects: [
              {
                dialect: "ANSI_SQL",
                expression: "COUNT(DISTINCT orders.order_id_2)",
              },
            ],
          },
        },
      ],
    });
  }

  function fragmentCountWithMember(expression: string, dialect = "ANSI_SQL") {
    return fragmentCountWithMemberField({
      name: "order_id_2",
      expression: { dialects: [{ dialect, expression }] },
    });
  }

  it.each([
    ["order_id", "order_id"],
    ['"order"', "order"],
  ])(
    "resolves a fragment's renamed field to source column %s",
    (expression, column) => {
      expect(readDefinition(fragmentCountWithMember(expression))).toMatchObject(
        {
          kind: "ossie",
          measure: { aggregate: "COUNT_DISTINCT", table: "orders", column },
        },
      );
    },
  );

  it.each([
    ["SNOWFLAKE", "amount"],
    ["DATABRICKS", "`amount`"],
  ])("reads a source column from a %s-only field", (dialect, expression) => {
    expect(
      readDefinition(fragmentCountWithMember(expression, dialect)),
    ).toMatchObject({
      kind: "ossie",
      measure: { column: "amount" },
    });
  });

  it("refuses a declared Ossie field that computes its value", () => {
    expect(readDefinition(fragmentCountWithMember("order_id + 1"))).toEqual({
      kind: "error",
      message:
        "The Ossie field {field} does not read a single source column, so it cannot fill the form.",
      values: { field: "orders.order_id_2" },
    });
  });

  it.each<[string, Record<string, unknown>]>([
    ["has no dialects", { name: "order_id_2", expression: {} }],
    [
      "has a non-string expression",
      {
        name: "order_id_2",
        expression: { dialects: [{ dialect: "ANSI_SQL", expression: 42 }] },
      },
    ],
  ])(
    "cannot fill the form when the counted field's expression %s",
    (_description, field) => {
      expect(readDefinition(fragmentCountWithMemberField(field))).toEqual({
        kind: "error",
        message:
          "The Ossie field {field} does not read a single source column, so it cannot fill the form.",
        values: { field: "orders.order_id_2" },
      });
    },
  );

  it("uses the counted token as the column when the dataset does not declare it as a field", () => {
    const field = {
      name: "elsewhere",
      expression: { dialects: [{ dialect: "ANSI_SQL", expression: "amount" }] },
    };
    expect(readDefinition(fragmentCountWithMemberField(field))).toMatchObject({
      kind: "ossie",
      measure: {
        aggregate: "COUNT_DISTINCT",
        table: "orders",
        column: "order_id_2",
      },
    });
  });

  it("reads an Ossie 0.2.0 file in YAML as its JSON", () => {
    const yaml = `version: 0.2.0
name: GOLDEN
datasets:
  - name: orders
    source: sales.orders
    custom_extensions:
      - vendor_name: COA
        data: '{"dataSourceId": "affinity_sql"}'
metrics:
  - name: revenue
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: SUM(orders.amount)
`;
    expect(readDefinition(yaml)).toMatchObject({
      kind: "ossie",
      measure: { name: "revenue", table: "orders", column: "amount" },
    });
  });

  it.each(["0.3.0", "0.1.9", "1.0.0"])(
    "does not read an Ossie %s file as Ossie",
    (version) => {
      expect(
        readDefinition(JSON.stringify({ ...OSSIE, version })).kind,
      ).not.toBe("ossie");
    },
  );

  it("cannot fill the form from an Ossie measure that is not one aggregate of one field", () => {
    const file = structuredClone(OSSIE);
    file.metrics[0].expression.dialects[0].expression =
      "SUM(orders.amount) / COUNT(orders.order_id)";
    expect(readDefinition(JSON.stringify(file)).kind).toBe("error");
  });

  it("refuses, typed, a COA-native file whose documents are not documents", () => {
    for (const documents of [
      [null, 5],
      [{ kind: "segment", key: "no-body" }],
      [{ kind: "segment", key: "s", document: null }],
    ]) {
      const file = { format: "coa-native-governed-model", documents };
      expect(readDefinition(JSON.stringify(file))).toEqual({
        kind: "error",
        message: "The file holds no metric.",
      });
    }
    const mixed = {
      format: "coa-native-governed-model",
      documents: [null, "x", stored.entry],
    };
    expect(readDefinition(JSON.stringify(mixed))).toEqual({
      kind: "segment",
      segment: stored.entry,
    });
  });

  it("refuses JSON that does not parse, naming why", () => {
    const pasted = readDefinition('{"name": "x",');
    expect(pasted.kind).toBe("error");
    expect(pasted.kind === "error" && pasted.message).toBe(
      "The definition is not valid JSON: {reason}",
    );
  });
});

const YAML_RECORD = `name: completed_revenue
description: Revenue of completed orders.
dataSourceId: s1
sourceTable: orders
expression:
  dialects:
    - dialect: POSTGRESQL
      expression: "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed'"
unit: USD
aiContext:
  synonyms:
    - revenue
`;

describe("reading a pasted YAML definition, as strictly as the server reads it", () => {
  it.each([
    ["a mapping", "<<: {description: merged}"],
    ["a number", "<<: 5"],
  ])("refuses a merge key whose value is %s, naming the field", (_, line) => {
    const pasted = readDefinition(`${YAML_RECORD}${line}\n`);
    expect(pasted).toEqual({
      kind: "error",
      message:
        "{field} uses a merge key (<<), which a YAML definition may not.",
      values: { field: "<<" },
    });
  });

  it("reads a quoted '<<' as an ordinary key", () => {
    const pasted = readDefinition(`${YAML_RECORD}"<<": x\n`);
    expect(pasted).toEqual({
      kind: "error",
      message: "A metric record has no field {fields}.",
      values: { fields: "<<" },
    });
  });

  it("reads a YAML metric record as the same record its JSON would be", () => {
    expect(readDefinition(YAML_RECORD)).toEqual({
      kind: "record",
      record: {
        name: "completed_revenue",
        description: "Revenue of completed orders.",
        dataSourceId: "s1",
        sourceTable: "orders",
        expression: {
          dialects: [
            {
              dialect: "POSTGRESQL",
              expression:
                "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed'",
            },
          ],
        },
        unit: "USD",
        aiContext: { synonyms: ["revenue"] },
      },
    });
  });

  it("reads a COA-native file in YAML as its JSON", () => {
    const yaml = `format: coa-native-governed-model
formatVersion: 1
documents:
  - kind: segment
    key: s1
    document:
      name: s1
      scope:
        entityId: housemate
      body:
        sparql:
          languageVersion: "1.1"
          memberVariable: member
          pattern: []
`;
    const pasted = readDefinition(yaml);
    expect(pasted.kind).toBe("segment");
  });

  it.each([
    [
      "a repeated key",
      "name: a\nname: b\nexpression: {}\n",
      {
        message: "{field} is given twice; a key may appear only once.",
        values: { field: "name" },
      },
    ],
    [
      "an anchor",
      "name: &n revenue\nexpression: {}\n",
      {
        message:
          "{field} uses an anchor or alias, which a YAML definition may not.",
        values: { field: "name" },
      },
    ],
    [
      "an alias",
      "base: &b {}\nname: revenue\nexpression: *b\n",
      {
        message:
          "{field} uses an anchor or alias, which a YAML definition may not.",
        values: { field: "base" },
      },
    ],
    [
      "an explicit tag",
      "name: !!str revenue\nexpression: {}\n",
      {
        message: "{field} has a tag, which a YAML definition may not use.",
        values: { field: "name" },
      },
    ],
    [
      "a custom tag",
      "name: revenue\nexpression: !sql SELECT 1\n",
      {
        message: "{field} has a tag, which a YAML definition may not use.",
        values: { field: "expression" },
      },
    ],
    [
      "the non-specific tag !",
      "name: revenue\nexpression: {}\nunit: ! 010\n",
      {
        message: "{field} has a tag, which a YAML definition may not use.",
        values: { field: "unit" },
      },
    ],
    [
      "a %YAML 2.0 directive, which the server's loader can't read",
      "%YAML 2.0\n---\nname: revenue\nexpression: {}\n",
      {
        message:
          "The definition's %YAML {version} directive names a YAML version the server can't read; use 1.1, or leave the line out.",
        values: { version: "2.0" },
      },
    ],
    [
      "a %YAML directive given twice",
      "%YAML 1.2\n%YAML 1.1\n---\nname: revenue\nexpression: {}\n",
      {
        message:
          "The definition gives the %YAML directive twice; give it once.",
      },
    ],
    [
      "two documents",
      "name: a\nexpression: {}\n---\nname: b\n",
      { message: "The definition is not valid YAML: {reason}" },
    ],
  ])("refuses %s", (_case, text, refusal) => {
    const pasted = readDefinition(text);
    expect(pasted).toMatchObject({ kind: "error", ...refusal });
  });

  it("types values as the server's YAML 1.1 loader does: `no` is false, so a record named no has no name", () => {
    expect(readDefinition("name: no\nexpression: {}\n")).toEqual({
      kind: "error",
      message: "A metric record needs a name.",
    });
  });
});

describe("YAML 1.1 values read as the server's loader reads them", () => {
  const jsonable = (value: unknown) =>
    value instanceof Date ? { date: value.toISOString().slice(0, 10) } : value;

  it.each(parity.cases.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    const pasted = readDefinition(c.text);
    expect(pasted.kind).toBe("record");
    const record =
      pasted.kind === "record"
        ? (pasted.record as Record<string, unknown>)
        : {};
    expect(jsonable(record[c.field])).toEqual(c.value);
  });

  it.each(parity.refused.map((c) => [c.name, c] as const))(
    "refuses %s, as the server's record reader does",
    (_name, c) => {
      expect(readDefinition(c.text).kind).toBe("error");
    },
  );

  it.each(parity.consoleRefused.map((c) => [c.name, c] as const))(
    "refuses %s, which the server reads, rather than change it",
    (_name, c) => {
      expect(readDefinition(c.text).kind).toBe("error");
    },
  );

  const unit = (text: string) => {
    const pasted = readDefinition(text);
    return pasted.kind === "record"
      ? (pasted.record as Record<string, unknown>).unit
      : pasted;
  };
  const yaml = (scalar: string) =>
    `name: revenue\nexpression: {}\nunit: ${scalar}\n`;
  const json = (number: string) =>
    `{"name": "revenue", "expression": {}, "unit": ${number}}`;

  it.each([
    [
      "keys 1 and '1', one name in the console",
      "name: revenue\nexpression: {1: a, '1': b}\n",
      "{field} reads as the same key as another key here; rename one of them.",
      { field: "expression.1" },
    ],
    [
      "a YAML integer no double holds",
      yaml("9007199254740993"),
      "{field} holds the number {number}, which the console can't keep exactly.",
      { field: "unit", number: "9007199254740993" },
    ],
    [
      "a JSON decimal no double carries",
      json("0.10000000000000001"),
      "{field} holds the number {number}, which the console can't keep exactly.",
      { field: "unit", number: "0.10000000000000001" },
    ],
    [
      "a number past a double's range",
      yaml("1.0e+400"),
      "{field} holds the number {number}, which the console can't keep exactly.",
      { field: "unit", number: "1.0e+400" },
    ],
    [
      "a YAML .inf",
      yaml(".inf"),
      "{field} holds {number}, which is not a finite number.",
      { field: "unit", number: ".inf" },
    ],
    [
      "an invalid date",
      yaml("2002-02-30"),
      "{field} holds {text}, which is not a valid date.",
      { field: "unit", text: "2002-02-30" },
    ],
    [
      "keys y and 'y'",
      "name: revenue\nexpression: {y: a, 'y': b}\n",
      "{field} is given twice; a key may appear only once.",
      { field: "expression.y" },
    ],
    [
      "a JSON key given twice in a nested object",
      '{"name": "revenue", "expression": {"a": 1, "a": 2}}',
      "{field} is given twice; a key may appear only once.",
      { field: "expression.a" },
    ],
    [
      "a number in a list",
      "name: revenue\nexpression: {values: [1, 9007199254740993]}\n",
      "{field} holds the number {number}, which the console can't keep exactly.",
      { field: "expression.values[1]", number: "9007199254740993" },
    ],
  ])("names the field it refuses: %s", (_name, text, message, values) => {
    expect(readDefinition(text)).toEqual({ kind: "error", message, values });
  });

  it.each([
    ["1e20", 1e20],
    ["1.0e+20", 1e20],
    ["9007199254740994", 9007199254740994],
  ])(
    "keeps the JSON number %s, which a double holds exactly",
    (number, value) => {
      expect(unit(json(number))).toBe(value);
    },
  );

  it.each([
    ["0.80", 0.8],
    ["1000", 1000],
    ["-2.5e-3", -0.0025],
    ["9007199254740991", 9007199254740991],
  ])(
    "keeps the JSON number %s, which a double carries exactly",
    (number, value) => {
      expect(unit(json(number))).toBe(value);
    },
  );
});

describe("a pasted record as the form loads it", () => {
  it("loads each field of the right type and leaves a field of another type empty", () => {
    const loaded = loadableRecord({
      name: "revenue",
      description: 5,
      sourceTable: "orders",
      expression: {
        dialects: [null, { dialect: "TRINO", expression: "SELECT 1" }],
      },
      aiContext: { synonyms: ["sales", 3], instructions: "Use it." },
      ontologyConcepts: "https://example.test/Order",
      fragment: { joins: [] },
    });
    expect(loaded).toEqual({
      name: "revenue",
      description: undefined,
      dataSourceId: undefined,
      sourceTable: "orders",
      defaultTimeGrain: undefined,
      unit: undefined,
      returnType: undefined,
      fragment: undefined,
      expression: { dialects: [{ dialect: "TRINO", expression: "SELECT 1" }] },
      aiContext: { synonyms: ["sales"], instructions: "Use it.", examples: [] },
      ontologyConcepts: [],
    });
  });
});
