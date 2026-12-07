// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MetricForm } from "./MetricForm";

// These tests type whole SELECTs through userEvent and run near vitest's 5 s default under CI load.
vi.setConfig({ testTimeout: 15000 });

/** For SQL, Aggregation is the default and saves its composed SELECT; Raw SQL needs a full
 *  SELECT; an edit opens in the mode its stored SQL reads back to. */

const COMPOSED =
  "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed'";
const mockCreate = vi.fn();
const mockUpdate = vi.fn();
let mockStored: { metric: Record<string, unknown> } | undefined;

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: (_ns: string, name: string) => ({
    data: name ? mockStored : undefined,
    error: null,
  }),
  useCreateMetric: () => ({ mutate: mockCreate, isPending: false }),
  useUpdateMetric: () => ({ mutate: mockUpdate, isPending: false }),
}));
vi.mock("../api-hooks/use-graph-definitions", () => ({
  useStoredGraphMetric: () => ({ stored: undefined, loaded: false }),
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: undefined }),
}));
const SOURCES = {
  pages: [
    {
      items: [
        {
          sourceId: "s1",
          name: "orders db",
          status: "APPROVED",
          sourceSubType: "GLUE_DATABASE",
        },
      ],
    },
  ],
};
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({ data: SOURCES }),
}));
const TABLES = {
  items: [
    { tableId: "t1", name: "orders" },
    { tableId: "t2", name: "customers" },
  ],
};
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({ data: TABLES, isFetching: false }),
}));
const TABLE = {
  columns: [
    { name: "total_amount", dataType: "decimal" },
    { name: "status", dataType: "string" },
    { name: "zip" },
  ],
};
// Undefined while the table's columns are still loading.
let mockTable: typeof TABLE | undefined = TABLE;
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: (_ns: string, _s: string, tableId: string) => ({
    data: tableId ? mockTable : undefined,
    isFetching: tableId !== "" && !mockTable,
  }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn() }),
}));
vi.mock("../services/ontology-engine", () => ({ searchEntities: vi.fn() }));

function renderAt(path: string) {
  const view = render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/metrics/create"
          element={<MetricForm />}
        />
        <Route
          path="/namespaces/:namespaceId/metrics/:metricName/edit"
          element={<MetricForm />}
        />
      </Routes>
    </MemoryRouter>,
  );
  return createWrapper(view.container);
}

type Wrapper = ReturnType<typeof createWrapper>;

function select(wrapper: Wrapper, testId: string, value: string) {
  const field = wrapper.findSelect(`[data-testid="${testId}"]`)!;
  field.openDropdown();
  field.selectOptionByValue(value);
}

type User = ReturnType<typeof userEvent.setup>;

// Fills an empty field in one change, as a paste does: typing it key by key re-renders the whole form per key, which
// under a loaded runner took this file's tests past vitest's 5 s timeout.
async function enter(user: User, field: HTMLElement, text: string) {
  await user.click(field);
  await user.paste(text);
}

async function fillBasics(wrapper: Wrapper) {
  const user = userEvent.setup();
  await enter(user, screen.getAllByRole("textbox")[0], "completed_revenue");
  await enter(
    user,
    screen.getByPlaceholderText(
      "Total revenue from all orders in a calendar month",
    ),
    "Revenue of completed orders.",
  );
  await user.click(
    screen.getByRole("button", { name: /select a data source/i }),
  );
  await user.click(screen.getByText("orders db"));
  await user.click(screen.getByRole("button", { name: /select a table/i }));
  await user.click(screen.getByText("orders"));
  void wrapper;
  return user;
}

// The save runs after the click resolves; on a loaded CI runner it can land after the
// click returns, so the sent body is read once the mock has been called.
const sentDialects = async (mock: ReturnType<typeof vi.fn>) => {
  await waitFor(() => expect(mock).toHaveBeenCalled(), { timeout: 5000 });
  return (mock.mock.calls[0][0] as { expression?: { dialects: unknown } })
    .expression?.dialects;
};

describe("switching the table of a SQL metric", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockStored = undefined;
  });

  it("drops the column and filters picked on the previous table", async () => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    select(wrapper, "sql-column", "total_amount");
    await user.click(screen.getByRole("button", { name: "Add filter" }));
    select(wrapper, "sql-filter-0-column", "status");
    await enter(user, screen.getByLabelText("Filter value"), "completed");
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(COMPOSED);

    await user.click(screen.getByText("orders"));
    await user.click(screen.getByText("customers"));
    const preview = screen.queryByTestId("sql-query-preview")?.textContent;
    expect(preview ?? "").not.toMatch(/total_amount|status/);
    expect(screen.queryByLabelText("Filter value")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(JSON.stringify(mockCreate.mock.calls)).not.toMatch(
      /total_amount|status/,
    );
  });
});

describe("a new SQL metric", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockStored = undefined;
  });

  it("builds in Aggregation by default and saves the SELECT the preview shows", async () => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    select(wrapper, "sql-column", "total_amount");
    await user.click(screen.getByRole("button", { name: "Add filter" }));
    select(wrapper, "sql-filter-0-column", "status");
    await enter(user, screen.getByLabelText("Filter value"), "completed");
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(COMPOSED);
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(await sentDialects(mockCreate)).toEqual([
      { dialect: "POSTGRESQL", expression: COMPOSED },
    ]);
  });

  it.each([
    [
      "quotes a filter value by its column's type: a text column's 501 stays text",
      "status",
      "501",
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = '501'",
    ],
    [
      "quotes the value of a column whose type is missing: a loud type error beats a silent wrong match",
      "zip",
      "02139",
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.zip = '02139'",
    ],
  ] as const)("%s", async (_title, value, input, expected) => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    select(wrapper, "sql-column", "total_amount");
    await user.click(screen.getByRole("button", { name: "Add filter" }));
    select(wrapper, "sql-filter-0-column", value);
    await user.type(screen.getByLabelText("Filter value"), input);
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(expected);
  });

  it("previews no SUM(*) while SUM has no column, asks for one, and sends nothing", async () => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    select(wrapper, "sql-aggregate", "SUM");
    expect(screen.queryByTestId("sql-query-preview")).toBeNull();
    expect(
      screen.getByText("Choose the column to aggregate"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it("previews and saves in the chosen dialect", async () => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    select(wrapper, "sql-column", "total_amount");
    select(wrapper, "sql-dialect", "TRINO");
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(await sentDialects(mockCreate)).toEqual([
      {
        dialect: "TRINO",
        expression: "SELECT SUM(o.total_amount) AS value FROM orders o",
      },
    ]);
  });

  it("saves the Trino form Tier 1 runs beside a MySQL SELECT that writes a value differently, and shows both", async () => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    select(wrapper, "sql-column", "total_amount");
    select(wrapper, "sql-dialect", "MYSQL");
    await user.click(screen.getByRole("button", { name: "Add filter" }));
    select(wrapper, "sql-filter-0-column", "status");
    await user.type(screen.getByLabelText("Filter value"), "C:\\new");
    const mysql =
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'C:\\\\new'";
    const trino =
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'C:\\new'";
    expect(
      screen.getByText(
        "Metrics run as Trino SQL. The Trino expression is used when present; otherwise the first expression is read as Trino SQL.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Tier 1 runs metrics/)).not.toBeInTheDocument();
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(mysql);
    expect(screen.getByTestId("sql-query-preview-trino").textContent).toBe(
      trino,
    );
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(await sentDialects(mockCreate)).toEqual([
      { dialect: "MYSQL", expression: mysql },
      { dialect: "TRINO", expression: trino },
    ]);
  });

  it("saves one entry, and shows no Trino form, when the dialect writes the SELECT as Trino does", async () => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    select(wrapper, "sql-column", "total_amount");
    select(wrapper, "sql-dialect", "MYSQL");
    expect(screen.queryByTestId("sql-query-preview-trino")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(await sentDialects(mockCreate)).toEqual([
      {
        dialect: "MYSQL",
        expression: "SELECT SUM(o.total_amount) AS value FROM orders o",
      },
    ]);
  });

  it("refuses a bare aggregate in Raw SQL and sends nothing", async () => {
    const wrapper = renderAt("/namespaces/ns-1/metrics/create");
    const user = await fillBasics(wrapper);
    await user.click(screen.getByText("Raw SQL"));
    const sql = screen.getByLabelText("SQL Expression");
    expect(sql).toHaveAttribute(
      "placeholder",
      "SELECT SUM(o.total_amount) FROM orders o WHERE o.status = 'completed'",
    );
    await user.type(sql, "SUM(orders.total_amount)");
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(
      screen.getByText(
        "A full SELECT is required, for example SELECT SUM(o.total_amount) FROM orders o.",
      ),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });
});

const STORED = (expression: string) => ({
  metric: {
    name: "completed_revenue",
    description: "Revenue of completed orders.",
    dataSourceId: "s1",
    sourceTable: "orders",
    expression: { dialects: [{ dialect: "POSTGRESQL", expression }] },
  },
});

describe("editing a SQL metric", () => {
  beforeEach(() => {
    mockUpdate.mockReset();
    mockTable = TABLE;
  });

  it("shows the stored column while the table's columns load, never an empty picker", () => {
    mockTable = undefined;
    mockStored = STORED(COMPOSED);
    const wrapper = renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    expect(
      wrapper
        .findSelect('[data-testid="sql-column"]')!
        .findTrigger()
        .getElement().textContent,
    ).toBe("total_amount");
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(COMPOSED);
  });

  it("opens a SELECT the builder writes, but on a table other than the metric's, as Raw SQL, as written", async () => {
    mockStored = {
      metric: { ...STORED(COMPOSED).metric, sourceTable: "customers" },
    };
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    expect(screen.queryByTestId("sql-query-preview")).toBeNull();
    expect(screen.getByLabelText("SQL Expression")).toHaveValue(COMPOSED);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "POSTGRESQL", expression: COMPOSED },
    ]);
  });

  it("reopens a SELECT the builder composed in Aggregation, and saves it unchanged", async () => {
    mockStored = STORED(COMPOSED);
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(COMPOSED);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "POSTGRESQL", expression: COMPOSED },
    ]);
  });

  const UNQUOTED =
    "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 501";

  it("reopens an older unquoted value as written, and saving it untouched sends it unchanged", async () => {
    mockStored = STORED(UNQUOTED);
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(UNQUOTED);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "POSTGRESQL", expression: UNQUOTED },
    ]);
  });

  it("writes an older unquoted value by its column's type once the author edits it, and saves that", async () => {
    mockStored = STORED(UNQUOTED);
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    const user = userEvent.setup();
    const value = screen.getByLabelText("Filter value");
    await user.clear(value);
    await user.type(value, "502");
    const edited =
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = '502'";
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(edited);
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "POSTGRESQL", expression: edited },
    ]);
  });

  it("reopens a MySQL SELECT saved with its Trino form in Aggregation, and saves both unchanged", async () => {
    const mysql =
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'C:\\\\new'";
    const trino =
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'C:\\new'";
    mockStored = {
      metric: {
        ...STORED(mysql).metric,
        expression: {
          dialects: [
            { dialect: "MYSQL", expression: mysql },
            { dialect: "TRINO", expression: trino },
          ],
        },
      },
    };
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(mysql);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "MYSQL", expression: mysql },
      { dialect: "TRINO", expression: trino },
    ]);
  });

  const PAIR = (value: string) => ({
    mysql: `SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = '${value.replace(/\\/g, "\\\\")}'`,
    trino: `SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = '${value}'`,
  });
  const storePair = (value: string) => {
    const { mysql, trino } = PAIR(value);
    mockStored = {
      metric: {
        ...STORED(mysql).metric,
        expression: {
          dialects: [
            { dialect: "MYSQL", expression: mysql },
            { dialect: "TRINO", expression: trino },
          ],
        },
      },
    };
  };
  const editMysqlRow = async (expression: string) => {
    const user = userEvent.setup();
    await user.click(screen.getByText("Raw SQL"));
    const row = screen.getAllByLabelText("SQL Expression")[0];
    await user.clear(row);
    await user.type(row, expression);
    return user;
  };

  it("rebuilds the Trino form when a raw edit of the MySQL SELECT is still one the builder writes", async () => {
    storePair("C:\\new");
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    const user = await editMysqlRow(PAIR("D:\\new").mysql);
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "MYSQL", expression: PAIR("D:\\new").mysql },
      { dialect: "TRINO", expression: PAIR("D:\\new").trino },
    ]);
  });

  it("drops the stale Trino form when the builder can't read the edit, and says Tier 1 will run the SQL read as Trino", async () => {
    storePair("C:\\new");
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    const custom =
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status LIKE 'C:%'";
    const user = await editMysqlRow(custom);
    expect(
      screen.getByText(
        "The Trino expression no longer matches these rows and will be removed on save. The metric will run the first row, the MYSQL SELECT, as Trino SQL; backslashes and quotes may be interpreted differently.",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "MYSQL", expression: custom },
    ]);
  });

  it("drops the stale Trino form when a row is added, and says so before saving", async () => {
    storePair("C:\\new");
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    const user = userEvent.setup();
    await user.click(screen.getByText("Raw SQL"));
    await user.click(screen.getByRole("button", { name: "Add dialect" }));
    const rows = screen.getAllByLabelText("SQL Expression");
    await user.type(rows[rows.length - 1], "SELECT 1 AS value");
    expect(
      screen.getByText(
        "The Trino expression no longer matches these rows and will be removed on save. The metric will run the first row, the MYSQL SELECT, as Trino SQL; backslashes and quotes may be interpreted differently.",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    const sent = (await sentDialects(mockUpdate)) as Array<{ dialect: string }>;
    expect(sent.map((d) => d.dialect)).not.toContain("TRINO");
  });

  it("opens an older one-entry MySQL SELECT that Tier 1 misreads as Raw SQL, unchanged", async () => {
    const older =
      "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'C:\\\\new'";
    mockStored = {
      metric: {
        ...STORED(older).metric,
        expression: { dialects: [{ dialect: "MYSQL", expression: older }] },
      },
    };
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    expect(screen.queryByTestId("sql-query-preview")).toBeNull();
    expect(screen.getByLabelText("SQL Expression")).toHaveValue(older);
  });

  it("opens any other SELECT as Raw SQL, as written", async () => {
    const custom =
      "SELECT SUM(total_amount) FROM orders WHERE status IN ('completed', 'shipped')";
    mockStored = STORED(custom);
    renderAt("/namespaces/ns-1/metrics/completed_revenue/edit");
    expect(screen.queryByTestId("sql-query-preview")).toBeNull();
    expect(screen.getByLabelText("SQL Expression")).toHaveValue(custom);
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await sentDialects(mockUpdate)).toEqual([
      { dialect: "POSTGRESQL", expression: custom },
    ]);
  });
});
