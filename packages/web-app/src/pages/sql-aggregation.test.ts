// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import tier1 from "@test-fixtures/sql-builder-tier1.json";
import {
  composeDialects,
  composeSql,
  isFullSelectSql,
  rawEntriesToSave,
  readComposedDialects,
  readComposedSql,
  valueTypeOf,
  type SqlAggregation,
} from "./sql-aggregation";

const COMPLETED_REVENUE: SqlAggregation = {
  table: "orders",
  aggregate: "SUM",
  column: "total_amount",
  filters: [
    { column: "status", operator: "=", value: "completed", type: "text" },
  ],
};

describe("the SQL Aggregation builder", () => {
  it("composes a full SELECT from the table, aggregate, column and filters", () => {
    expect(composeSql(COMPLETED_REVENUE, "POSTGRESQL")).toBe(
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed'",
    );
  });

  it("counts rows without a column, and distinct values with one", () => {
    expect(
      composeSql(
        { table: "orders", aggregate: "COUNT", column: "", filters: [] },
        "TRINO",
      ),
    ).toBe("SELECT COUNT(*) AS value FROM orders o");
    expect(
      composeSql(
        {
          table: "orders",
          aggregate: "COUNT_DISTINCT",
          column: "customer_id",
          filters: [{ column: "total_amount", operator: ">=", value: "100" }],
        },
        "TRINO",
      ),
    ).toBe(
      "SELECT COUNT(DISTINCT o.customer_id) AS value FROM orders o WHERE o.total_amount >= 100",
    );
  });

  it("quotes names and text as the dialect does", () => {
    const input: SqlAggregation = {
      table: "order lines",
      aggregate: "MAX",
      column: "unit price",
      filters: [{ column: "note", operator: "<>", value: "it's" }],
    };
    expect(composeSql(input, "POSTGRESQL")).toBe(
      `SELECT MAX(o."unit price") AS value FROM "order lines" o WHERE o.note <> 'it''s'`,
    );
    expect(composeSql(input, "MYSQL")).toBe(
      "SELECT MAX(o.`unit price`) AS value FROM `order lines` o WHERE o.note <> 'it''s'",
    );
  });

  it("composes nothing until a table is chosen", () => {
    expect(composeSql({ ...COMPLETED_REVENUE, table: "" }, "TRINO")).toBe("");
  });

  it.each(["SUM", "AVG", "MIN", "MAX", "COUNT_DISTINCT"] as const)(
    "composes nothing for %s until a column is chosen: only COUNT takes all rows (*)",
    (aggregate) => {
      expect(
        composeSql({ ...COMPLETED_REVENUE, aggregate, column: "" }, "TRINO"),
      ).toBe("");
    },
  );

  it("opens a stored SUM(*) as raw SQL, never as a builder SUM with no column", () => {
    expect(
      readComposedSql("SELECT SUM(*) AS value FROM orders o", "TRINO"),
    ).toBeNull();
  });
});

describe("a stored SELECT reopens in the builder only when the builder composed it", () => {
  it.each([
    ["POSTGRESQL", COMPLETED_REVENUE],
    ["TRINO", { table: "orders", aggregate: "COUNT", column: "", filters: [] }],
    [
      "MYSQL",
      {
        table: "order lines",
        aggregate: "AVG",
        column: "unit price",
        filters: [
          { column: "note", operator: "<>", value: "it's", type: "text" },
          { column: "qty", operator: "<", value: "-2.5", type: "number" },
        ],
      },
    ],
  ] as Array<[string, SqlAggregation]>)(
    "%s: reads back exactly what it composed",
    (dialect, input) => {
      expect(readComposedSql(composeSql(input, dialect), dialect)).toEqual(
        input,
      );
    },
  );

  it.each([
    "SELECT SUM(total_amount) FROM orders",
    "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed' OR o.id = 1",
    "SELECT SUM(o.total_amount) AS value FROM orders o GROUP BY o.region",
    "select sum(o.total_amount) as value from orders o",
    'SELECT SUM(o."total_amount") AS value FROM orders o',
  ])("opens %j as raw SQL", (sql) => {
    expect(readComposedSql(sql, "POSTGRESQL")).toBeNull();
  });
});

describe("raw SQL needs a full SELECT", () => {
  it.each([
    ["SELECT SUM(total) FROM orders", true],
    ["  with t as (select 1) select * from t", true],
    ["(SELECT 1) UNION (SELECT 2)", true],
    ["-- revenue\nSELECT SUM(total) FROM orders", true],
    ["/* revenue */ SELECT SUM(total) FROM orders", true],
    ["/* a */\n-- b\n  (SELECT 1)", true],
    ["-- SELECT\nSUM(orders.total)", false],
    ["/* SELECT */ SUM(orders.total)", false],
    ["/* SELECT 1", false],
    ["SUM(orders.total)", false],
    ["COUNT(*)", false],
    ["", false],
  ])("%j is a full SELECT: %s", (sql, full) => {
    expect(isFullSelectSql(sql)).toBe(full);
  });
});

describe("composing values and names as the database reads them", () => {
  const zip = (type?: "text" | "number"): SqlAggregation => ({
    table: "orders",
    aggregate: "COUNT",
    column: "",
    filters: [{ column: "zip", operator: "=", value: "02139", type }],
  });

  it("quotes a text column's value even when it looks like a number, and reopens it as text", () => {
    const sql = composeSql(zip("text"), "POSTGRESQL");
    expect(sql).toBe(
      "SELECT COUNT(*) AS value FROM orders o WHERE o.zip = '02139'",
    );
    expect(readComposedSql(sql, "POSTGRESQL")?.filters[0]).toEqual({
      column: "zip",
      operator: "=",
      value: "02139",
      type: "text",
    });
  });

  it("writes a number column's value as a number", () => {
    expect(composeSql(zip("number"), "TRINO")).toBe(
      "SELECT COUNT(*) AS value FROM orders o WHERE o.zip = 02139",
    );
  });

  it("reopens a composed SELECT whose text value holds ' AND '", () => {
    const input: SqlAggregation = {
      table: "orders",
      aggregate: "COUNT",
      column: "",
      filters: [
        {
          column: "note",
          operator: "=",
          value: "fish AND chips",
          type: "text",
        },
        { column: "qty", operator: ">", value: "2", type: "number" },
      ],
    };
    const sql = composeSql(input, "POSTGRESQL");
    expect(sql).toBe(
      "SELECT COUNT(*) AS value FROM orders o WHERE o.note = 'fish AND chips' AND o.qty > 2",
    );
    expect(readComposedSql(sql, "POSTGRESQL")).toEqual(input);
  });

  it("escapes a backslash where the dialect reads it as an escape (MySQL, Databricks), and reads it back", () => {
    const input: SqlAggregation = {
      table: "files",
      aggregate: "COUNT",
      column: "",
      filters: [
        { column: "path", operator: "=", value: "C:\\temp", type: "text" },
      ],
    };
    const mysql = composeSql(input, "MYSQL");
    expect(mysql).toBe(
      "SELECT COUNT(*) AS value FROM files f WHERE f.path = 'C:\\\\temp'",
    );
    expect(readComposedSql(mysql, "MYSQL")).toEqual(input);
    expect(composeSql(input, "POSTGRESQL")).toBe(
      "SELECT COUNT(*) AS value FROM files f WHERE f.path = 'C:\\temp'",
    );
  });

  it("quotes a name that is not all lower case, so its case is kept", () => {
    const input: SqlAggregation = {
      table: "Orders",
      aggregate: "SUM",
      column: "TotalAmount",
      filters: [],
    };
    expect(composeSql(input, "POSTGRESQL")).toBe(
      'SELECT SUM(o."TotalAmount") AS value FROM "Orders" o',
    );
    expect(composeSql(input, "DATABRICKS")).toBe(
      "SELECT SUM(o.`TotalAmount`) AS value FROM `Orders` o",
    );
    expect(
      readComposedSql(composeSql(input, "POSTGRESQL"), "POSTGRESQL"),
    ).toEqual(input);
  });
});

/** How each dialect reads one single-quoted literal, written from its documented rules (not from the builder): the
 *  value, or null when the text is not exactly one literal (it ends early, or runs into a second literal). */
const BACKSLASH_READERS = new Set([
  "MYSQL",
  "DATABRICKS",
  "SNOWFLAKE",
  "REDSHIFT",
]);
function engineReads(literal: string, dialect: string): string | null {
  if (!literal.startsWith("'")) return null;
  const backslash = BACKSLASH_READERS.has(dialect);
  // Spark SQL has no '' escape: two quotes end one literal and start the next.
  const doubled = dialect !== "DATABRICKS";
  let out = "";
  for (let i = 1; i < literal.length; i++) {
    const c = literal[i];
    if (backslash && c === "\\") {
      const next = literal[++i];
      out += next === "n" ? "\n" : next === "t" ? "\t" : next;
    } else if (c === "'") {
      if (doubled && literal[i + 1] === "'") {
        out += "'";
        i++;
      } else return i === literal.length - 1 ? out : null;
    } else out += c;
  }
  return null;
}

const DIALECTS = [
  "POSTGRESQL",
  "TRINO",
  "REDSHIFT",
  "SNOWFLAKE",
  "DATABRICKS",
  "MYSQL",
];

describe("what the builder shows is what the database runs, in every dialect", () => {
  const one = (value: string): SqlAggregation => ({
    table: "orders",
    aggregate: "COUNT",
    column: "",
    filters: [{ column: "note", operator: "=", value, type: "text" }],
  });
  const VALUES = [
    "plain",
    "x\\",
    "it's",
    "C:\\new",
    "a\\'b",
    "' OR 1=1 --",
    "\\\\",
    "x' AND o.b = 'y",
  ];
  const PREFIX = "SELECT COUNT(*) AS value FROM orders o WHERE o.note = ";

  it.each(DIALECTS.flatMap((d) => VALUES.map((v) => [d, v] as const)))(
    "%s reads the value %j exactly as the builder shows it, and the SELECT reopens with it",
    (dialect, value) => {
      const sql = composeSql(one(value), dialect);
      expect(sql.startsWith(PREFIX)).toBe(true);
      expect(engineReads(sql.slice(PREFIX.length), dialect)).toBe(value);
      expect(readComposedSql(sql, dialect)).toEqual(one(value));
    },
  );

  it.each([
    ["POSTGRESQL", "o.a = 'x\\' AND o.b = 'OR 1=1 --'"],
    ["TRINO", "o.a = 'x\\' AND o.b = 'OR 1=1 --'"],
    ["REDSHIFT", "o.a = 'x\\\\' AND o.b = 'OR 1=1 --'"],
    ["SNOWFLAKE", "o.a = 'x\\\\' AND o.b = 'OR 1=1 --'"],
    ["DATABRICKS", "o.a = 'x\\\\' AND o.b = 'OR 1=1 --'"],
    ["MYSQL", "o.a = 'x\\\\' AND o.b = 'OR 1=1 --'"],
  ])(
    "%s: a trailing backslash cannot end the string early (the next filter stays a value)",
    (dialect, where) => {
      const input: SqlAggregation = {
        table: "orders",
        aggregate: "COUNT",
        column: "",
        filters: [
          { column: "a", operator: "=", value: "x\\", type: "text" },
          { column: "b", operator: "=", value: "OR 1=1 --", type: "text" },
        ],
      };
      const sql = composeSql(input, dialect);
      expect(sql).toBe(`SELECT COUNT(*) AS value FROM orders o WHERE ${where}`);
      expect(readComposedSql(sql, dialect)).toEqual(input);
    },
  );

  it("Databricks: an apostrophe is written \\' (Spark reads '' as two strings joined) and reopens as written", () => {
    const sql = composeSql(one("it's"), "DATABRICKS");
    expect(sql).toBe(`${PREFIX}'it\\'s'`);
    expect(readComposedSql(sql, "DATABRICKS")).toEqual(one("it's"));
    expect(composeSql(one("it's"), "MYSQL")).toBe(`${PREFIX}'it''s'`);
  });

  it.each([undefined, "", "  "])(
    "a column whose type is missing (%j) takes text, so the value is quoted",
    (dataType) => {
      expect(valueTypeOf(dataType)).toBe("text");
    },
  );

  it.each([
    ["int", "number"],
    ["decimal(10,2)", "number"],
    ["double precision", "number"],
    ["varchar(10)", "text"],
    ["interval", "text"],
    ["date", "text"],
  ])("a column of type %s takes %s", (dataType, type) => {
    expect(valueTypeOf(dataType)).toBe(type);
  });
});

describe("the builder saves what Tier 1 runs: the Trino form beside the dialect's, when they differ", () => {
  const cases = tier1.cases.map((c) => [c.name, c] as const);

  it.each(cases)("%s: the saved entries (the shared fixture)", (_name, c) => {
    expect(composeDialects(c.input as SqlAggregation, c.dialect)).toEqual(
      c.dialects,
    );
  });

  it("quotes a name only where the dialect reserves it, so an older save over such a name still reopens in the builder", () => {
    const sum = (dialect: string) =>
      composeSql(
        { table: "events", aggregate: "SUM", column: "range", filters: [] },
        dialect,
      );
    expect(sum("MYSQL")).toBe("SELECT SUM(e.`range`) AS value FROM events e");
    expect(sum("POSTGRESQL")).toBe(
      "SELECT SUM(e.range) AS value FROM events e",
    );
    expect(
      readComposedDialects([
        { dialect: "POSTGRESQL", expression: sum("POSTGRESQL") },
      ]),
    ).not.toBeNull();
  });

  it.each(cases)("%s: the saved entries reopen in the builder", (_name, c) => {
    expect(readComposedDialects(c.dialects)).toEqual({
      aggregation: c.input,
      dialect: c.dialect,
    });
  });

  const path = (value: string): SqlAggregation => ({
    table: "files",
    aggregate: "COUNT",
    column: "",
    filters: [{ column: "path", operator: "=", value, type: "text" }],
  });

  it("an older save of one MySQL entry whose value Tier 1 misreads opens as raw SQL, as stored", () => {
    const older = [
      { dialect: "MYSQL", expression: composeSql(path("C:\\new"), "MYSQL") },
    ];
    expect(readComposedDialects(older)).toBeNull();
  });

  it("an older save of one entry Tier 1 reads right still reopens in the builder", () => {
    const older = [
      { dialect: "MYSQL", expression: composeSql(path("completed"), "MYSQL") },
    ];
    expect(readComposedDialects(older)).toEqual({
      aggregation: path("completed"),
      dialect: "MYSQL",
    });
  });

  it.each([
    [
      "a Trino form that is not the builder's",
      (e: string) => e.replace("C:", "D:"),
    ],
    ["the entries in another order", undefined],
  ])("opens as raw SQL with %s", (_name, change) => {
    const saved = composeDialects(path("C:\\new"), "MYSQL");
    const entries = change
      ? [saved[0], { ...saved[1], expression: change(saved[1].expression) }]
      : [saved[1], saved[0]];
    expect(readComposedDialects(entries)).toBeNull();
  });
});

describe("a raw edit of the dialect's SELECT keeps the Trino form Tier 1 runs in step", () => {
  const path = (value: string): SqlAggregation => ({
    table: "files",
    aggregate: "COUNT",
    column: "",
    filters: [{ column: "path", operator: "=", value, type: "text" }],
  });
  const saved = composeDialects(path("C:\\new"), "MYSQL");
  const mysql = (value: string) => ({
    dialect: "MYSQL",
    expression: composeSql(path(value), "MYSQL"),
  });
  const CUSTOM = {
    dialect: "MYSQL",
    expression: "SELECT COUNT(*) AS value FROM files f WHERE f.path LIKE 'C:%'",
  };

  it("rebuilds the Trino form from an edit the builder still writes", () => {
    expect(rawEntriesToSave([mysql("D:\\new"), saved[1]], saved)).toEqual({
      entries: composeDialects(path("D:\\new"), "MYSQL"),
      droppedTrino: false,
    });
  });

  it("saves one entry when the edit no longer needs a Trino form", () => {
    expect(rawEntriesToSave([mysql("plain"), saved[1]], saved)).toEqual({
      entries: [mysql("plain")],
      droppedTrino: false,
    });
  });

  it("drops the stale Trino form, and says so, when the builder can't read the edit", () => {
    expect(rawEntriesToSave([CUSTOM, saved[1]], saved)).toEqual({
      entries: [CUSTOM],
      droppedTrino: true,
    });
  });

  it.each(["POSTGRESQL", "DATABRICKS"])(
    "rebuilds the Trino form when the MySQL row is relabelled %s and still reads as the builder's",
    (dialect) => {
      const relabelled = { ...saved[0], dialect };
      const aggregation = readComposedSql(relabelled.expression, dialect)!;
      expect(rawEntriesToSave([relabelled, saved[1]], saved)).toEqual({
        entries: composeDialects(aggregation, dialect),
        droppedTrino: false,
      });
    },
  );

  it("saves the row alone when it is relabelled TRINO: it is the Trino form now", () => {
    const relabelled = { ...saved[0], dialect: "TRINO" };
    expect(rawEntriesToSave([relabelled, saved[1]], saved)).toEqual({
      entries: [relabelled],
      droppedTrino: false,
    });
  });

  it.each([
    ["the dialect row is left as it was", [saved[0]]],
    ["the dialect row is edited too", [mysql("D:\\new")]],
  ])(
    "says so when the author removes the Trino form and %s: Tier 1 then reads the MySQL row as Trino SQL",
    (_name, rows) => {
      expect(rawEntriesToSave(rows, saved)).toEqual({
        entries: rows,
        droppedTrino: true,
      });
    },
  );

  it("says nothing when the Trino form is removed and the row left needs none", () => {
    expect(rawEntriesToSave([mysql("plain")], saved)).toEqual({
      entries: [mysql("plain")],
      droppedTrino: false,
    });
  });

  it("drops the stale Trino form, and says so, when a row is added", () => {
    const added = { dialect: "SNOWFLAKE", expression: "SELECT 1 AS value" };
    expect(rawEntriesToSave([saved[0], saved[1], added], saved)).toEqual({
      entries: [saved[0], added],
      droppedTrino: true,
    });
  });

  it.each([
    [
      "the author edited the Trino form too",
      [CUSTOM, { ...saved[1], expression: "SELECT 1 AS value" }],
    ],
    ["nothing was edited", saved],
  ])("saves the rows as they are when %s", (_name, rows) => {
    expect(rawEntriesToSave(rows, saved)).toEqual({
      entries: rows,
      droppedTrino: false,
    });
  });

  it("saves the rows as they are when the metric was not the builder's pair", () => {
    const loaded = [CUSTOM];
    const rows = [{ ...CUSTOM, expression: CUSTOM.expression + " " }];
    expect(rawEntriesToSave(rows, loaded)).toEqual({
      entries: rows,
      droppedTrino: false,
    });
  });
});
