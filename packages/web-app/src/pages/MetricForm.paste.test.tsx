// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import stored from "@test-fixtures/definition-text.json";
import { MetricForm } from "./MetricForm";
import { RECORD_KEYS } from "./definition-paste";

/** Import or paste a definition fills the form, and a record saved unchanged is sent back as it was.
 * The form's fields are named after the record's keys. */

const mockCreate = vi.fn();

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: undefined, error: null }),
  useCreateMetric: () => ({ mutate: mockCreate, isPending: false }),
  useUpdateMetric: () => ({ mutate: vi.fn(), isPending: false }),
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
        {
          sourceId: "g1",
          name: "affinity graph",
          status: "APPROVED",
          sourceSubType: "RDF_SPARQL",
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
    { tableId: "t2", name: "housemates" },
  ],
};
let mockTables: {
  data?: typeof TABLES;
  isFetching: boolean;
  isLoadingMore?: boolean;
  isError?: boolean;
} = {
  data: TABLES,
  isFetching: false,
};
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => mockTables,
}));
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: () => ({
    data: { columns: [{ name: "amount", dataType: "decimal" }] },
    isFetching: false,
  }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn() }),
}));
vi.mock("../services/ontology-engine", () => ({ searchEntities: vi.fn() }));
vi.mock("./GraphMetricForm", () => ({
  GraphMetricForm: ({
    dataSourceId,
    name,
    prefill,
  }: {
    dataSourceId: string;
    name: string;
    prefill?: { segment: { key: string } };
  }) => (
    <div>
      graph form for {dataSourceId} named {name} filled from{" "}
      {prefill?.segment.key ?? "nothing"}
    </div>
  ),
}));

const COMPOSED =
  "SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed'";
const RECORD = {
  name: "completed_revenue",
  description: "Revenue of completed orders.",
  dataSourceId: "s1",
  sourceTable: "orders",
  expression: { dialects: [{ dialect: "POSTGRESQL", expression: COMPOSED }] },
  unit: "USD",
  returnType: "decimal",
  aiContext: { synonyms: ["revenue"], instructions: "Completed only." },
};

const createPage = () => (
  <MemoryRouter initialEntries={["/namespaces/ns-1/metrics/create"]}>
    <Routes>
      <Route
        path="/namespaces/:namespaceId/metrics/create"
        element={<MetricForm />}
      />
    </Routes>
  </MemoryRouter>
);

function renderCreate() {
  return render(createPage());
}

/** The text a Select shows, found by its field's label. */
function selectShown(container: HTMLElement, label: string) {
  const field = createWrapper(container)
    .findAllFormFields()
    .find((f) => f.findLabel()?.getElement().textContent === label);
  return field?.findControl()?.findSelect()?.findTrigger().getElement()
    .textContent;
}

async function paste(value: unknown) {
  const user = userEvent.setup();
  await user.click(
    screen.getByRole("button", { name: "Import or paste a definition" }),
  );
  await user.click(screen.getByLabelText("Definition (JSON or YAML)"));
  await user.paste(typeof value === "string" ? value : JSON.stringify(value));
  await user.click(screen.getByRole("button", { name: "Fill the form" }));
  return user;
}

const sent = () => mockCreate.mock.calls[0][0] as Record<string, unknown>;

describe("Import or paste a definition", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockTables = { data: TABLES, isFetching: false };
  });

  it("fills the form from a metric record, and saving it unchanged sends the same record", async () => {
    renderCreate();
    const user = await paste(RECORD);
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(COMPOSED);
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(sent()).toEqual(RECORD);
  });

  it("round-trips a raw SQL record and a fragment record the same way", async () => {
    const raw = {
      ...RECORD,
      expression: {
        dialects: [
          {
            dialect: "TRINO",
            expression:
              "SELECT SUM(amount) FROM orders WHERE status IN ('a', 'b')",
          },
        ],
      },
    };
    renderCreate();
    let user = await paste(raw);
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(sent()).toEqual(raw);

    mockCreate.mockReset();
    const fragment = {
      name: "app_fans",
      description: "Housemates with an app affinity.",
      dataSourceId: "s1",
      sourceTable: "housemates",
      fragment: { memberKey: "h.housemate_id", subject: ["housemates"] },
    };
    user = await paste(fragment);
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(sent()).toEqual(fragment);
  });

  it("fills the Aggregation fields from an Ossie metric's measure, and says what is not kept", async () => {
    renderCreate();
    await paste({
      version: "0.2.0",
      name: "GOLDEN",
      datasets: [
        {
          name: "orders",
          source: "sales.orders",
          custom_extensions: [
            { vendor_name: "COA", data: '{"dataSourceId": "s1"}' },
          ],
        },
      ],
      metrics: [
        {
          name: "revenue",
          description: "Total order amount",
          expression: {
            dialects: [
              { dialect: "ANSI_SQL", expression: "SUM(orders.amount)" },
            ],
          },
        },
      ],
    });
    expect(screen.getByTestId("sql-query-preview").textContent).toBe(
      "SELECT SUM(o.amount) AS value FROM orders o",
    );
    expect(
      screen.getByText(
        "Filled from an Ossie metric's measure. Its Ossie-only fields are not kept: check the table and dialect.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["one of this namespace's sources", "s1", true],
    ["another namespace's source", "shop_sales", false],
  ])(
    "keeps an Ossie metric's data source only when it is %s",
    async (_label, source, kept) => {
      renderCreate();
      const user = await paste({
        version: "0.2.0",
        name: "GOLDEN",
        datasets: [
          {
            name: "orders",
            source: "sales.orders",
            custom_extensions: [
              {
                vendor_name: "COA",
                data: JSON.stringify({ dataSourceId: source }),
              },
            ],
          },
        ],
        metrics: [
          {
            name: "revenue",
            description: "Total order amount",
            expression: {
              dialects: [
                { dialect: "ANSI_SQL", expression: "SUM(orders.amount)" },
              ],
            },
          },
        ],
      });
      if (kept) {
        expect(screen.getByText("orders db")).toBeInTheDocument();
        await user.click(screen.getByRole("button", { name: "Create metric" }));
        expect(sent()).toMatchObject({ dataSourceId: "s1" });
      } else {
        // No source is chosen, so nothing names the foreign one and nothing can be sent with it.
        expect(screen.queryByText("orders db")).toBeNull();
        expect(
          screen.queryByRole("button", { name: "Create metric" }),
        ).toBeNull();
        expect(mockCreate).not.toHaveBeenCalled();
      }
    },
  );

  it("opens the graph form filled from a COA-native segment", async () => {
    renderCreate();
    await paste(stored.entry);
    expect(
      screen.getByText(
        "graph form for g1 named appAffinityAtLeast filled from appAffinityAtLeast",
      ),
    ).toBeInTheDocument();
  });

  it("shows the pasted table while the source's tables load, and keeps it once they arrive", async () => {
    mockTables = { data: undefined, isFetching: true };
    const view = renderCreate();
    const user = await paste({ ...RECORD, sourceTable: "housemates" });
    expect(selectShown(view.container, "Source table")).toBe("housemates");
    mockTables = { data: TABLES, isFetching: false };
    view.rerender(createPage());
    expect(selectShown(view.container, "Source table")).toBe("housemates");
    expect(screen.queryByText(/is not one of this source's tables/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(sent()).toMatchObject({ sourceTable: "housemates" });
  });

  it("retains the qualified table, column and filter from a pasted definition", async () => {
    mockTables = {
      data: { items: [{ tableId: "public.orders", name: "orders" }] },
      isFetching: false,
    };
    const sql = COMPOSED.replace("FROM orders", "FROM public.orders");
    const record = {
      ...RECORD,
      sourceTable: "public.orders",
      expression: { dialects: [{ dialect: "POSTGRESQL", expression: sql }] },
    };
    const view = renderCreate();
    const user = await paste(record);
    expect(selectShown(view.container, "Source table")).toBe("public.orders");
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(sent()).toEqual(record);
  });

  it("clears a pasted table the source's full list does not have, says so, and saves nothing until one is chosen", async () => {
    const view = renderCreate();
    const user = await paste({ ...RECORD, sourceTable: "returns" });
    expect(selectShown(view.container, "Source table")).toBe("Select a table");
    expect(
      screen.getByText(
        "The pasted table returns is not one of this source's tables. Choose a table.",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Create metric" }));
    expect(screen.getByText("Source table is required")).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it.each([
    ["a page is being fetched", { isFetching: true }],
    // The drain's render between pages: page 1 landed, the next not yet asked for.
    [
      "more pages are still to load",
      { isFetching: false, isLoadingMore: true },
    ],
    ["a later page failed to load", { isFetching: false, isError: true }],
  ])(
    "keeps a pasted table the list may not have reached while %s",
    async (_state, state) => {
      mockTables = { data: TABLES, ...state };
      const view = renderCreate();
      await paste({ ...RECORD, sourceTable: "returns" });
      expect(selectShown(view.container, "Source table")).toBe("returns");
      expect(
        screen.queryByText(/The pasted table returns is not one/),
      ).toBeNull();
    },
  );

  it("says why a paste cannot fill the form, and changes nothing", async () => {
    renderCreate();
    await paste({ ...RECORD, owner: "someone" });
    expect(
      screen.getByText("A metric record has no field owner."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("sql-query-preview")).toBeNull();
  });
});

describe("the form's fields are named after the record's keys", () => {
  it("names each text field by its record key", () => {
    const { container } = renderCreate();
    const named = [...container.querySelectorAll("[name]")].map((el) =>
      el.getAttribute("name"),
    );
    expect(named).toEqual(expect.arrayContaining(["name", "description"]));
    for (const key of named)
      expect(RECORD_KEYS as readonly string[]).toContain(key);
  });
});

describe("each field shows its record key beside its label", () => {
  it.each([
    ["Name", "name"],
    ["Description", "description"],
    ["Data source", "dataSourceId"],
    ["Source table", "sourceTable"],
    ["Default time grain (optional)", "defaultTimeGrain"],
    ["Unit (optional)", "unit"],
    ["Return type (optional)", "returnType"],
    ["Synonyms", "aiContext.synonyms"],
    ["Instructions", "aiContext.instructions"],
    ["Examples", "aiContext.examples"],
    ["Ontology classes", "ontologyConcepts"],
  ])("%s · %s", async (label, key) => {
    renderCreate();
    await paste(RECORD);
    // The <label> holds the words alone (getByLabel and assistive technology match it); the key is beside it.
    const shown = screen.getByText(label);
    expect(shown.closest("label")?.textContent).toBe(label);
    expect(
      within(shown.closest("label")!.parentElement!).getByText(`· ${key}`),
    ).toBeInTheDocument();
  });
});

describe("the record key beside a label is visual only", () => {
  it.each(["Name", "Description", "Unit (optional)", "Return type (optional)"])(
    "the %s field's accessible name is its label alone",
    async (label) => {
      renderCreate();
      await paste(RECORD);
      expect(screen.getByRole("textbox", { name: label })).toBeInTheDocument();
    },
  );
});
