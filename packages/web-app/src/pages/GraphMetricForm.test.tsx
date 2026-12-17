// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import contract from "@test-fixtures/graph-segment-create-body.json";
import trees from "@test-fixtures/sparql-builder-trees.json";
import definition from "@test-fixtures/definition-text.json";
import measured from "@test-fixtures/graph-measure-save-body.json";
import { GraphMetricForm } from "./GraphMetricForm";
import {
  GraphMetricRefusal,
  MeasuredSaveIncomplete,
} from "./graph-metric-errors";
import type { GovernedDocument } from "./graph-metric-documents";
import type { StoredGraphMetric } from "../api-hooks/use-graph-definitions";

const S = "https://example.test/affinity/schema/";
const YOUTUBE = "https://example.test/affinity/id/app/youtube";
const XSD = "http://www.w3.org/2001/XMLSchema#";

const mockCreate = vi.fn();
const mockSave = vi.fn();
let mockDocuments: GovernedDocument[] = [];
/** What a fresh read of the namespace finds at submit (by default, what the page loaded). */
const mockRead = vi.fn();

vi.mock("../api-hooks/use-graph-metric", () => ({
  useCreateGraphMetric: () => ({ mutate: mockCreate, isPending: false }),
  useSaveMeasuredMetric: () => ({ mutate: mockSave, isPending: false }),
}));
vi.mock("../api-hooks/use-graph-definitions", () => ({
  useCoaNativeExport: () => ({ data: { documents: mockDocuments } }),
  useReadCoaNativeExport: () => mockRead,
  useOntologyVocabulary: () => ({
    classes: [{ uri: `${S}Housemate`, label: "Housemate" }],
    properties: [
      {
        uri: `${S}appAffinity`,
        label: "App affinity",
        domain: `${S}Housemate`,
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
        range: `${XSD}decimal`,
        kind: "datatype",
      },
      {
        uri: `${S}income`,
        label: "Income",
        domain: `${S}Housemate`,
        range: `${XSD}decimal`,
        kind: "datatype",
      },
      {
        uri: `${S}rating`,
        label: "Rating",
        domain: `${S}Housemate`,
        range: `${XSD}double`,
        kind: "datatype",
      },
    ],
    isLoading: false,
  }),
}));

const HOUSEMATE: GovernedDocument = {
  kind: "entity",
  key: "housemate",
  document: {
    name: "housemate",
    identity: {
      kind: "RDF_IRI",
      class: `${S}Housemate`,
      memberVariable: "member",
    },
  },
};

const FORM = contract.form;
/** The order the builder offers a Housemate's paths in (pathChoices). */
const PATH = { target: 2, score: 3 };

function renderForm(
  props: Partial<React.ComponentProps<typeof GraphMetricForm>> = {},
) {
  const onCreated = vi.fn();
  const view = render(
    <GraphMetricForm
      namespaceId="ns-1"
      dataSourceId={FORM.dataSourceId}
      name={FORM.name}
      description={FORM.description}
      onCreated={onCreated}
      {...props}
    />,
  );
  return { onCreated, wrapper: createWrapper(view.container) };
}

type Wrapper = ReturnType<typeof createWrapper>;

function select(wrapper: Wrapper, testId: string, value: string | number) {
  const field = wrapper.findSelect(`[data-testid="${testId}"]`)!;
  field.openDropdown();
  if (typeof value === "number") field.selectOption(value);
  else field.selectOptionByValue(value);
}

/** A user enters Housemate, COUNT, YouTube affinity > ?threshold (0.8). */
async function buildYoutubeExample(wrapper: Wrapper) {
  const user = userEvent.setup();
  select(wrapper, "graph-member-class", `${S}Housemate`);
  select(wrapper, "graph-add-condition", PATH.target);
  await user.click(screen.getByLabelText("Value"));
  await user.paste(YOUTUBE);
  select(wrapper, "graph-add-condition", PATH.score);
  select(wrapper, "graph-condition-1-comparator", ">");
  select(wrapper, "graph-condition-1-compare", "parameter");
  const parameterName = screen.getByLabelText("Parameter name");
  await user.clear(parameterName);
  await user.type(parameterName, "threshold");
  await user.type(screen.getByLabelText("Default"), "0.8");
  return user;
}

const create = (user: ReturnType<typeof userEvent.setup>) =>
  user.click(screen.getByRole("button", { name: "Create graph metric" }));

describe("GraphMetricForm: building a metric in Aggregation, the default mode", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockDocuments = [HOUSEMATE];
  });

  it("builds the example into the stored segment with a query preview", async () => {
    const { wrapper } = renderForm();
    const user = await buildYoutubeExample(wrapper);
    const e3 = trees.cases.find(
      (c) => c.name === "an app affinity above a parameter",
    )!;
    expect(screen.getByTestId("graph-query-preview").textContent).toBe(
      [
        `PREFIX : <${S}>`,
        "SELECT (COUNT(DISTINCT ?member) AS ?value) WHERE {",
        "  ?member a :Housemate .",
        "  ?member :appAffinity ?appAffinity .",
        `  ?appAffinity :target <${YOUTUBE}> .`,
        "  ?appAffinity :score ?score .",
        "  FILTER (?score > 0.8)",
        "}",
      ].join("\n"),
    );
    await create(user);
    expect(mockCreate).toHaveBeenCalledWith(
      {
        dataSourceId: FORM.dataSourceId,
        documents: [
          {
            kind: "segment",
            key: FORM.name,
            document: {
              name: FORM.name,
              description: FORM.description,
              scope: { entityId: "housemate" },
              parameters: e3.parameters,
              absence: "no_row_or_edge",
              body: { sparql: e3.tree },
            },
          },
        ],
        loss: [],
        replace: false,
      },
      expect.anything(),
    );
  });

  const INCOME = {
    name: "income",
    datatype: "decimal",
    expr: { predicate: `${S}income` },
  };
  /** What the server exports after the console saved a COUNT graph metric on a new entity. */
  const AFTER_COUNT = measured.cases[1].stored as GovernedDocument[];
  const STORED_MEMBERS = AFTER_COUNT.find((d) => d.kind === "dataset")!;
  const TAKEN = `A metric named ${FORM.name}, or its segment ${FORM.name}_segment, already exists.`;

  beforeEach(() => {
    mockSave.mockReset();
    mockRead.mockReset();
    mockRead.mockImplementation(() =>
      Promise.resolve({ documents: mockDocuments }),
    );
  });

  const measureAndSave = async (agg = "AVG") => {
    const { wrapper, onCreated } = renderForm();
    const user = await buildYoutubeExample(wrapper);
    select(wrapper, "graph-measure", agg);
    await create(user);
    return { onCreated };
  };
  const sent = async () => {
    await waitFor(() => expect(mockSave).toHaveBeenCalledTimes(1));
    return mockSave.mock.calls[0];
  };

  it.each(["SUM", "AVG", "MIN", "MAX"])(
    "saves %s of a property for a new entity in one request, without replace",
    async (agg) => {
      mockDocuments = [];
      const { onCreated } = await measureAndSave(agg);
      const [requests, handlers] = await sent();
      const e3 = trees.cases.find(
        (c) => c.name === "an app affinity above a parameter",
      )!;
      expect(requests).toEqual([
        {
          dataSourceId: FORM.dataSourceId,
          documents: [
            {
              kind: "dataset",
              key: "housemate_members",
              document: {
                name: "housemate_members",
                source: {
                  dataSourceId: FORM.dataSourceId,
                  graphClass: `${S}Housemate`,
                },
                primaryKey: ["housemate"],
                fields: [{ name: "housemate", datatype: "iri" }, INCOME],
              },
            },
            {
              kind: "entity",
              key: "housemate",
              document: {
                name: "housemate",
                identity: {
                  kind: "RDF_IRI",
                  class: `${S}Housemate`,
                  memberVariable: "member",
                },
              },
            },
            {
              kind: "segment",
              key: `${FORM.name}_segment`,
              document: {
                name: `${FORM.name}_segment`,
                description: FORM.description,
                scope: { entityId: "housemate" },
                parameters: e3.parameters,
                absence: "no_row_or_edge",
                body: { sparql: e3.tree },
              },
            },
            {
              kind: "metric",
              key: FORM.name,
              document: {
                name: FORM.name,
                description: FORM.description,
                dataset: "housemate_members",
                measure: { agg, field: "housemate_members.income" },
                scale: 2,
                filters: [{ segment: `${FORM.name}_segment` }],
              },
            },
          ],
          loss: [],
          replace: false,
        },
      ]);
      handlers.onSuccess();
      expect(onCreated).toHaveBeenCalledWith(FORM.name);
    },
  );

  it("adds the property to the stored member dataset alone under replace, then creates the segment and metric without it", async () => {
    mockDocuments = AFTER_COUNT;
    await measureAndSave();
    const [requests] = await sent();
    expect(requests.map((r: { replace: boolean }) => r.replace)).toEqual([
      true,
      false,
    ]);
    expect(requests[0].documents).toEqual([
      {
        ...STORED_MEMBERS,
        document: {
          ...STORED_MEMBERS.document,
          fields: [...(STORED_MEMBERS.document.fields as unknown[]), INCOME],
        },
      },
    ]);
    expect(requests[1].documents.map((d: GovernedDocument) => d.kind)).toEqual([
      "segment",
      "metric",
    ]);
  });

  it("checks the name against the namespace as it is at submit, not as the page loaded it", async () => {
    mockDocuments = AFTER_COUNT;
    mockRead.mockResolvedValue({
      documents: [
        ...AFTER_COUNT,
        {
          kind: "segment",
          key: `${FORM.name}_segment`,
          document: { name: "x" },
        },
      ],
    });
    await measureAndSave();
    expect(await screen.findByText(TAKEN)).toBeInTheDocument();
    expect(mockSave).not.toHaveBeenCalled();
  });

  it("builds the requests from the fresh read: a field added meanwhile is not added again", async () => {
    mockDocuments = AFTER_COUNT;
    mockRead.mockResolvedValue({ documents: measured.cases[2].stored });
    await measureAndSave();
    const [requests] = await sent();
    expect(requests).toHaveLength(1);
    expect(requests[0].replace).toBe(false);
  });

  it("says nothing was saved when the namespace can't be read at submit", async () => {
    mockRead.mockRejectedValue(new Error("503"));
    await measureAndSave();
    expect(
      await screen.findByText(
        "The namespace's definitions could not be read, so nothing was saved. Try again.",
      ),
    ).toBeInTheDocument();
    expect(mockSave).not.toHaveBeenCalled();
  });

  it("refuses a name a metric already has before sending", async () => {
    mockDocuments = [
      ...AFTER_COUNT,
      { kind: "metric", key: "01JTAKEN", document: { name: FORM.name } },
    ];
    await measureAndSave();
    expect(await screen.findByText(TAKEN)).toBeInTheDocument();
    expect(mockSave).not.toHaveBeenCalled();
  });

  it("shows the server's duplicate_name as the same message, never its own text (a name hidden from this caller too)", async () => {
    mockDocuments = [];
    await measureAndSave();
    const [, handlers] = await sent();
    handlers.onError(
      new GraphMetricRefusal(
        "duplicate_name",
        `segment '${FORM.name}_segment' already exists in this scope`,
      ),
    );
    expect(await screen.findByText(TAKEN)).toBeInTheDocument();
    expect(screen.queryByText(/already exists in this scope/)).toBeNull();
  });

  it("says exactly what was saved when the metric is refused after the field was added", async () => {
    mockDocuments = AFTER_COUNT;
    await measureAndSave();
    const [, handlers] = await sent();
    handlers.onError(
      new MeasuredSaveIncomplete(
        1,
        new GraphMetricRefusal("duplicate_name", "metric 'x' already exists"),
      ),
    );
    expect(
      await screen.findByText(
        `income was added to the dataset housemate_members, but the metric was not saved: ${TAKEN}`,
      ),
    ).toBeInTheDocument();
  });

  it("asks to save again when the namespace changed while saving", async () => {
    mockDocuments = AFTER_COUNT;
    await measureAndSave();
    const [, handlers] = await sent();
    handlers.onError(
      new GraphMetricRefusal(
        "in_use",
        "the change would break ['entity:housemate', 'metric:sum_income']",
      ),
    );
    expect(
      await screen.findByText(
        "The namespace changed while saving. Save again: the form reads it afresh.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/would break/)).toBeNull();
  });

  it("says the property can't be added when the entity read at submit has no class", async () => {
    mockDocuments = AFTER_COUNT;
    mockRead.mockResolvedValue({
      documents: AFTER_COUNT.map((d) =>
        d.kind === "entity"
          ? { ...d, document: { ...d.document, identity: { kind: "RDF_IRI" } } }
          : d,
      ),
    });
    await measureAndSave();
    expect(
      await screen.findByText(
        "The property can't be added: housemate has no class, so no member dataset is known.",
      ),
    ).toBeInTheDocument();
    expect(mockSave).not.toHaveBeenCalled();
  });

  it("says the property can't be added when the entity has no readable member dataset", async () => {
    mockDocuments = [HOUSEMATE];
    await measureAndSave();
    expect(
      await screen.findByText(
        "The property can't be added: housemate needs exactly one readable member dataset.",
      ),
    ).toBeInTheDocument();
    expect(mockSave).not.toHaveBeenCalled();
  });

  it("says a taken new-entity name is the entity's, not the metric's, and sends nothing", async () => {
    const OTHER: GovernedDocument = {
      kind: "entity",
      key: "01JOTHER",
      document: {
        name: "housemate",
        identity: {
          kind: "RDF_IRI",
          class: `${S}Other`,
          memberVariable: "member",
        },
      },
    };
    mockDocuments = [OTHER];
    await measureAndSave();
    expect(
      (
        await screen.findAllByText(
          "An entity named housemate, or its dataset housemate_members, already exists. Name the new entity differently.",
        )
      ).length,
    ).toBeGreaterThanOrEqual(2); // the form's alert and the new entity name's field (and any announcer)
    expect(screen.queryByText(TAKEN)).toBeNull();
    expect(mockSave).not.toHaveBeenCalled();
  });

  it("offers SUM and AVG no double or float property, and says why; MIN and MAX keep it", async () => {
    const { wrapper } = renderForm();
    await buildYoutubeExample(wrapper);
    const offered = () => {
      const field = wrapper.findSelect(
        '[data-testid="graph-measure-property"]',
      )!;
      field.openDropdown();
      const labels = field
        .findDropdown()
        .findOptions()
        .map((o) => o.getElement().textContent);
      field.closeDropdown();
      return labels;
    };
    const why =
      "SUM and AVG leave out double and float properties, which the engine can't add exactly; MIN and MAX can use them.";
    select(wrapper, "graph-measure", "MIN");
    expect(offered()).toEqual(["Income", "Rating"]);
    expect(screen.queryByText(why)).toBeNull();
    select(wrapper, "graph-measure-property", `${S}rating`);
    select(wrapper, "graph-measure", "AVG");
    expect(offered()).toEqual(["Income"]);
    expect(screen.getByText(why)).toBeInTheDocument();
    expect(screen.getByTestId("graph-query-preview").textContent).toContain(
      ":income ?measured",
    );
  });

  it("shows a hint, not a query with an empty predicate, while SUM has no property to measure", async () => {
    const { wrapper } = renderForm();
    const user = userEvent.setup();
    select(wrapper, "graph-member-class", "__other__");
    await user.type(
      screen.getByLabelText("Member class IRI"),
      "https://example.test/other/Thing",
    );
    select(wrapper, "graph-measure", "SUM");
    expect(screen.queryByTestId("graph-query-preview")).toBeNull();
    expect(
      screen.getByText("Choose the property to measure."),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("<>");
  });

  it("starts the measure and conditions afresh when the member class IRI is retyped, as choosing a class does", async () => {
    const { wrapper } = renderForm();
    const user = userEvent.setup();
    select(wrapper, "graph-member-class", "__other__");
    const iri = screen.getByLabelText("Member class IRI");
    await user.type(iri, `${S}Housemate`);
    select(wrapper, "graph-add-condition", PATH.target);
    await user.type(screen.getByLabelText("Value"), YOUTUBE);
    select(wrapper, "graph-measure", "SUM");
    select(wrapper, "graph-measure-property", `${S}income`);
    expect(screen.getByTestId("graph-query-preview").textContent).toContain(
      ":income ?measured",
    );
    await user.clear(iri);
    await user.type(iri, "https://example.test/other/Thing");
    expect(screen.queryByLabelText("Value")).toBeNull();
    expect(
      wrapper
        .findSelect('[data-testid="graph-measure"]')!
        .findTrigger()
        .getElement().textContent,
    ).toContain("COUNT");
    expect(document.body.textContent).not.toContain("income");
  });

  it("says AVG answers to 2 decimal places, and SUM, MIN and MAX with the values' own digits unless the field declares a scale", async () => {
    const { wrapper } = renderForm();
    await buildYoutubeExample(wrapper);
    select(wrapper, "graph-measure", "SUM");
    expect(
      screen.getByText(
        "COUNT counts the members; SUM, AVG, MIN and MAX aggregate a number each member has. AVG answers to 2 decimal places; SUM, MIN and MAX answer with the digits the values have, or at the scale the member dataset declares for the property.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Create graph metric" }),
    ).toBeEnabled();
  });

  it("needs at least one condition before anything is sent", async () => {
    const { wrapper } = renderForm();
    select(wrapper, "graph-member-class", `${S}Housemate`);
    await create(userEvent.setup());
    expect(screen.getByText("Add at least one condition.")).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });
});

/** The contract form (tests/unit/fixtures/graph-segment-create-body.json) in Raw SPARQL, a new entity. */
async function fillRawContractForm(wrapper: Wrapper, text: string) {
  const user = userEvent.setup();
  select(wrapper, "graph-member-class", "__other__");
  await user.click(screen.getByLabelText("Member class IRI"));
  await user.paste(FORM.entity.classIri);
  await user.click(screen.getByText("Raw SPARQL"));
  await user.click(screen.getByLabelText("SPARQL body"));
  await user.paste(text);
  await user.click(screen.getByRole("button", { name: "Add parameter" }));
  const p = FORM.parameters[0];
  await user.type(screen.getByLabelText("Parameter name"), p.name);
  await user.type(screen.getByLabelText("Minimum"), p.minimum);
  await user.type(screen.getByLabelText("Maximum"), p.maximum);
  await user.type(screen.getByLabelText("Default"), p.default);
  await user.type(screen.getByLabelText("Operator"), p.operator);
  return user;
}

const FULL_SELECT = `SELECT ?member WHERE {\n${FORM.text}\n}`;

describe("GraphMetricForm: writing a metric in Raw SPARQL", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockDocuments = [];
  });

  it("sends a full SELECT as written, with the contract's new entity and parameter", async () => {
    const { wrapper } = renderForm();
    const user = await fillRawContractForm(wrapper, FULL_SELECT);
    expect(screen.getByLabelText("New entity name")).toHaveValue(
      FORM.entity.name,
    );
    await create(user);
    const [dataset, entity, segment] = contract.body.documents;
    expect(mockCreate).toHaveBeenCalledWith(
      {
        ...contract.body,
        documents: [
          dataset,
          entity,
          {
            ...segment,
            document: {
              ...segment.document,
              body: {
                sparql: { ...segment.document.body!.sparql, text: FULL_SELECT },
              },
            },
          },
        ],
      },
      expect.anything(),
    );
  });

  it("rejects a bare pattern as bad input, pointing to Aggregation, and sends nothing", async () => {
    const { wrapper } = renderForm();
    const user = await fillRawContractForm(wrapper, FORM.text);
    await create(user);
    expect(
      screen.getAllByText(
        "Raw SPARQL needs a full SELECT … WHERE { … }. To build from conditions, use Aggregation.",
      ),
    ).toHaveLength(2); // under the field and in the alert
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it("shows a class refusal under the Member class IRI the user typed", async () => {
    mockCreate.mockImplementation(
      (_: unknown, opts: { onError: (e: Error) => void }) =>
        opts.onError(
          new GraphMetricRefusal(
            "schema_validation",
            "dataset.source.graphClass must be a full IRI such as https://example.test/schema/Housemate (got 'Housemate')",
          ),
        ),
    );
    const { wrapper } = renderForm();
    const user = await fillRawContractForm(wrapper, FULL_SELECT);
    await create(user);
    expect(
      screen.getByLabelText("Member class IRI"),
    ).toHaveAccessibleDescription(/Member class IRI must be a full IRI/);
  });

  it("shows a SPARQL refusal under the SPARQL body, without its code", async () => {
    mockCreate.mockImplementation(
      (_: unknown, opts: { onError: (e: Error) => void }) =>
        opts.onError(
          new GraphMetricRefusal(
            "unsupported_syntax",
            "OPTIONAL is not supported in a graph metric body (line 4, column 1).",
          ),
        ),
    );
    const { wrapper } = renderForm();
    const user = await fillRawContractForm(wrapper, FULL_SELECT);
    await create(user);
    expect(
      await screen.findAllByText(/^SPARQL body: OPTIONAL is not supported/),
    ).toHaveLength(2);
    expect(screen.queryByText(/unsupported_syntax/)).toBeNull();
  });

  it("a metric needs a name before anything is sent", async () => {
    const unnamed = renderForm({ name: "" });
    await create(await fillRawContractForm(unnamed.wrapper, FULL_SELECT));
    expect(screen.getByText("Name is required")).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it("counts the description in code points, as the server does", async () => {
    const { wrapper } = renderForm({ description: "x".repeat(2049) });
    await create(await fillRawContractForm(wrapper, FULL_SELECT));
    expect(
      screen.getByText("Description is longer than 2048 characters"),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });
});

const AT_LEAST: StoredGraphMetric = {
  segment: definition.entry as GovernedDocument,
  entity: HOUSEMATE,
  dataSourceId: "affinity_graph",
};

describe("GraphMetricForm: editing a stored graph metric", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockDocuments = [HOUSEMATE];
  });

  const renderStored = (stored: StoredGraphMetric) =>
    renderForm({
      name: String(stored.segment.document.name),
      description: "",
      dataSourceId: "affinity_graph",
      stored,
    });

  it("offers no measure: an edit saves the segment, whose members are its count", () => {
    renderStored(AT_LEAST);
    expect(screen.queryByTestId("graph-measure")).not.toBeInTheDocument();
  });

  it("opens a segment that fits in Aggregation, prefilled, and saving unchanged sends nothing", async () => {
    const { onCreated } = renderStored(AT_LEAST);
    expect(screen.getByTestId("graph-query-preview").textContent).toContain(
      "FILTER (?score >= 0.5)",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(mockCreate).not.toHaveBeenCalled();
    expect(onCreated).toHaveBeenCalledWith("appAffinityAtLeast");
  });

  it("replaces the segment with the edit, keeping what the form does not show", async () => {
    renderStored(AT_LEAST);
    const user = userEvent.setup();
    const defaults = screen.getAllByLabelText("Default");
    const minScore = defaults[defaults.length - 1];
    await user.clear(minScore);
    await user.type(minScore, "0.6");
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    const stored = definition.entry.document;
    expect(mockCreate).toHaveBeenCalledWith(
      {
        dataSourceId: "affinity_graph",
        documents: [
          {
            kind: "segment",
            key: "appAffinityAtLeast",
            document: {
              ...stored,
              parameters: [
                stored.parameters[0],
                { ...stored.parameters[1], default: "0.6" },
              ],
            },
          },
        ],
        loss: [],
        replace: true,
      },
      expect.anything(),
    );
  });

  it("opens a segment that does not fit as Raw SPARQL, its full SELECT prefilled, and saving unchanged sends nothing", async () => {
    const stored = structuredClone(AT_LEAST);
    const sparql = (
      stored.segment.document.body as {
        sparql: { filters: Array<{ value: unknown }> };
      }
    ).sparql;
    sparql.filters[0].value = { var: "a" };
    const { onCreated } = renderStored(stored);
    expect(screen.getByLabelText("SPARQL body")).toHaveValue(
      [
        "SELECT ?member WHERE {",
        `  ?member <${S}appAffinity> ?a .`,
        `  ?a <${S}target> ?app .`,
        `  ?a <${S}score> ?score .`,
        "  FILTER (?score >= ?a)",
        "}",
      ].join("\n"),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(mockCreate).not.toHaveBeenCalled();
    expect(onCreated).toHaveBeenCalled();
  });

  it("opens a segment written in Raw SPARQL as `?member a :Housemate` as Raw SPARQL, never as a type condition", async () => {
    // What the server stores for SELECT DISTINCT ?member WHERE { ?member a <…Housemate> . }: the tree, no text.
    const stored = structuredClone(AT_LEAST);
    stored.segment.document = {
      ...stored.segment.document,
      parameters: [],
      presets: {},
      body: {
        sparql: {
          languageVersion: "1.1",
          memberVariable: "member",
          pattern: [
            {
              s: { var: "member" },
              p: "http://www.w3.org/1999/02/22-rdf-syntax-ns#type",
              o: { iri: `${S}Housemate` },
            },
          ],
        },
      },
    };
    const { onCreated } = renderStored(stored);
    expect(screen.getByLabelText("SPARQL body")).toHaveValue(
      [
        "SELECT ?member WHERE {",
        `  ?member <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <${S}Housemate> .`,
        "}",
      ].join("\n"),
    );
    expect(screen.queryByTestId("graph-query-preview")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(mockCreate).not.toHaveBeenCalled();
    expect(onCreated).toHaveBeenCalled();
  });
});

describe("GraphMetricForm: filled from a pasted segment", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockDocuments = [HOUSEMATE];
  });

  it("opens a pasted segment whose parameters are not a list as one with no parameters, not as an error", () => {
    const entry = definition.entry as GovernedDocument;
    renderForm({
      name: "appAffinityAtLeast",
      description: "",
      dataSourceId: "affinity_graph",
      prefill: {
        segment: { ...entry, document: { ...entry.document, parameters: {} } },
      },
    });
    expect(
      screen.getByRole("button", { name: "Create graph metric" }),
    ).toBeInTheDocument();
  });

  it("does not take a stored entity's class that is not text as its class IRI", () => {
    mockDocuments = [
      {
        kind: "entity",
        key: "broken",
        document: { name: "broken", identity: { kind: "RDF_IRI", class: 42 } },
      },
      HOUSEMATE,
    ];
    const { wrapper } = renderForm();
    select(wrapper, "graph-member-class", `${S}Housemate`);
    expect(screen.getByTestId("graph-query-preview").textContent).not.toContain(
      "42",
    );
  });

  it("opens filled from the pasted segment and creates exactly that segment as a new metric on this namespace's entity", async () => {
    renderForm({
      name: "appAffinityAtLeast",
      description: "",
      dataSourceId: "affinity_graph",
      prefill: { segment: definition.entry as GovernedDocument },
    });
    expect(screen.getByTestId("graph-query-preview").textContent).toContain(
      "FILTER (?score >= 0.5)",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Create graph metric" }),
    );
    const body = mockCreate.mock.calls[0][0] as {
      documents: GovernedDocument[];
      replace: boolean;
    };
    expect(body.replace).toBe(false);
    expect(body.documents).toHaveLength(1);
    const doc = definition.entry.document;
    // The pasted document itself, presets and operatorOverride included: it round-trips.
    expect(body.documents[0].document).toEqual(doc);
  });
});

describe("GraphMetricForm: a stored typed value keeps its type when edited", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockDocuments = [HOUSEMATE];
  });

  it("an xsd:date value stays a date after its text is changed", async () => {
    const dated: StoredGraphMetric = {
      segment: {
        kind: "segment",
        key: "joined_on",
        document: {
          name: "joined_on",
          scope: { entityId: "housemate" },
          parameters: [],
          presets: {},
          absence: "no_row_or_edge",
          body: {
            sparql: {
              languageVersion: "1.1",
              memberVariable: "member",
              pattern: [
                { s: { var: "member" }, p: `${S}joined`, o: { var: "joined" } },
              ],
              filters: [
                {
                  var: "joined",
                  op: "EQ",
                  value: { literal: "2024-01-01", datatype: `${XSD}date` },
                },
              ],
            },
          },
        },
      },
      entity: HOUSEMATE,
      dataSourceId: "affinity_graph",
    };
    renderForm({
      name: "joined_on",
      description: "",
      dataSourceId: "affinity_graph",
      stored: dated,
    });
    const user = userEvent.setup();
    const value = screen.getByLabelText("Value");
    await user.clear(value);
    await user.type(value, "2024-02-01");
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    const body = mockCreate.mock.calls[0][0] as {
      documents: Array<{
        document: { body: { sparql: { filters: Array<{ value: unknown }> } } };
      }>;
    };
    expect(body.documents[0].document.body.sparql.filters[0].value).toEqual({
      literal: "2024-02-01",
      datatype: `${XSD}date`,
    });
  });
});
