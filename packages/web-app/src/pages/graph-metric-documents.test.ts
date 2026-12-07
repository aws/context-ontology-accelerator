// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import contract from "@test-fixtures/graph-segment-create-body.json";
import measured from "@test-fixtures/graph-measure-save-body.json";
import {
  MemberDatasetError,
  measuredMetricRequests,
  entityNameTaken,
  measuredNameTaken,
  parameterDocument,
  segmentModelBody,
  type GovernedDocument,
  type GraphEntityInput,
  type GraphParameterInput,
  type MeasuredMetricInput,
  type SegmentModelInput,
} from "./graph-metric-documents";

/** The shared contract form as segmentModelBody's input, its SPARQL as authoring text. */
function contractSegment(
  overrides: Partial<SegmentModelInput> = {},
): SegmentModelInput {
  const form = contract.form;
  return {
    dataSourceId: form.dataSourceId,
    name: form.name,
    description: form.description,
    entity: form.entity as GraphEntityInput,
    parameters: [],
    sparql: {
      languageVersion: "1.1",
      memberVariable: form.entity.memberVariable,
      text: form.text,
    },
    ...overrides,
  };
}

describe("segmentModelBody", () => {
  it.each(["", "   ", "\n\t", undefined])(
    "sends no description for a blank one (%j)",
    (description) => {
      const body = segmentModelBody(contractSegment({ description }));
      expect(body.documents.at(-1)!.document).not.toHaveProperty("description");
    },
  );

  it.each([
    ["\u001c\u001d", undefined],
    ["\u0085 x \u0085", "x"],
    ["\uFEFF", "\uFEFF"],
  ])(
    "trims and judges blank as the server's str.strip() does: %j (FB-3)",
    (description, sent) => {
      const body = segmentModelBody(contractSegment({ description }));
      expect(body.documents.at(-1)!.document.description).toBe(sent);
    },
  );

  it("sends the description trimmed", () => {
    const body = segmentModelBody(
      contractSegment({ description: "  Streamflix fans.\n" }),
    );
    expect(body.documents.at(-1)!.document.description).toBe(
      "Streamflix fans.",
    );
  });

  it("an existing entity is named by its id and no dataset or entity is sent", () => {
    const body = segmentModelBody(
      contractSegment({
        entity: {
          kind: "existing",
          entityId: "01HZENTITY",
          memberVariable: "m",
        },
      }),
    );
    expect(body.documents.map((d) => d.kind)).toEqual(["segment"]);
    expect(body.documents[0].document.scope).toEqual({
      entityId: "01HZENTITY",
    });
  });
});

describe("parameterDocument", () => {
  it("sends each parameter's fields as typed, and leaves out the empty ones", () => {
    const parameters: GraphParameterInput[] = [
      {
        name: "app",
        type: "entity",
        entityClass: "https://example.test/affinity/schema/App",
        minimum: "",
        default: "",
      },
      {
        name: "tier",
        type: "enum",
        allowedValues: ["gold", "silver"],
        default: "gold",
      },
    ];
    expect(parameters.map(parameterDocument)).toEqual([
      {
        name: "app",
        type: "entity",
        entityClass: "https://example.test/affinity/schema/App",
      },
      {
        name: "tier",
        type: "enum",
        allowedValues: ["gold", "silver"],
        default: "gold",
      },
    ]);
  });
});

describe("measuredMetricRequests: SUM, AVG, MIN and MAX of a member property", () => {
  it.each(measured.cases.map((c) => [c.name, c] as const))(
    "%s (the shared contract fixture)",
    (_name, c) => {
      expect(
        measuredMetricRequests(
          c.input as MeasuredMetricInput,
          c.stored as GovernedDocument[],
        ).requests,
      ).toEqual(c.requests);
    },
  );

  it.each(measured.cases.map((c) => [c.name, c] as const))(
    "%s: replace carries only the member dataset, so no segment or metric is ever overwritten",
    (_name, c) => {
      const { requests } = measuredMetricRequests(
        c.input as MeasuredMetricInput,
        c.stored as GovernedDocument[],
      );
      for (const r of requests.filter((r) => r.replace))
        expect(r.documents.map((d) => d.kind)).toEqual(["dataset"]);
      expect(requests.at(-1)!.replace).toBe(false);
    },
  );

  const [newEntity, widened, , demo] = measured.cases;
  const input = newEntity.input as MeasuredMetricInput;
  const last = (requests: Array<{ documents: GovernedDocument[] }>) =>
    requests.at(-1)!.documents.at(-1)!.document;

  it("names the field it adds, for saying what was saved when the metric is not", () => {
    const plan = (c: (typeof measured.cases)[number]) =>
      measuredMetricRequests(
        c.input as MeasuredMetricInput,
        c.stored as GovernedDocument[],
      ).widened;
    expect(plan(widened)).toEqual({
      dataset: "household_members",
      field: "income",
    });
    expect(plan(demo)).toEqual({ dataset: "households", field: "income" });
    expect(plan(newEntity)).toBeUndefined();
  });

  it.each(["SUM", "MIN", "MAX"] as const)(
    "aggregates the field with %s as chosen, at the same scale 2",
    (agg) => {
      const { requests } = measuredMetricRequests(
        { ...input, measure: { ...input.measure, agg } },
        [],
      );
      expect(last(requests).measure).toEqual({
        agg,
        field: "household_members.income",
      });
      expect(last(requests).scale).toBe(2);
    },
  );

  it("keeps a stored field it can't read, and still adds the measured one", () => {
    const stored = (widened.stored as GovernedDocument[]).map((d) =>
      d.kind === "dataset"
        ? {
            ...d,
            document: {
              ...d.document,
              fields: [null, ...((d.document.fields as unknown[]) ?? [])],
            },
          }
        : d,
    );
    const { requests } = measuredMetricRequests(
      widened.input as MeasuredMetricInput,
      stored,
    );
    const fields = requests[0].documents[0].document.fields as unknown[];
    expect(fields[0]).toBeNull();
    expect(fields.at(-1)).toMatchObject({ name: "income" });
  });

  it("refuses an entity with no readable member dataset", () => {
    const entity = (widened.stored as GovernedDocument[]).filter(
      (d) => d.kind === "entity",
    );
    expect(() =>
      measuredMetricRequests(widened.input as MeasuredMetricInput, entity),
    ).toThrow(MemberDatasetError);
  });

  it("says an entity with no class has no class, not that its member dataset is missing", () => {
    const stored = (widened.stored as GovernedDocument[]).map((d) =>
      d.kind === "entity"
        ? { ...d, document: { ...d.document, identity: { kind: "RDF_IRI" } } }
        : d,
    );
    let error: unknown;
    try {
      measuredMetricRequests(widened.input as MeasuredMetricInput, stored);
    } catch (e) {
      error = e;
    }
    expect(error).toBeInstanceOf(MemberDatasetError);
    expect((error as MemberDatasetError).reason).toBe("noClass");
  });

  it("refuses to choose between two member datasets when neither is <entity>_members", () => {
    const stored = demo.stored as GovernedDocument[];
    const households = stored.find(
      (d) => d.kind === "dataset" && d.key === "households",
    )!;
    const twin = {
      ...households,
      key: "households_copy",
      document: { ...households.document, name: "households_copy" },
    };
    expect(() =>
      measuredMetricRequests(demo.input as MeasuredMetricInput, [
        ...stored,
        twin,
      ]),
    ).toThrow(MemberDatasetError);
  });

  it.each([
    ["integer", "http://www.w3.org/2001/XMLSchema#integer"],
    ["integer", "http://www.w3.org/2001/XMLSchema#nonNegativeInteger"],
    ["integer", "http://www.w3.org/2001/XMLSchema#unsignedInt"],
    ["integer", "http://www.w3.org/2001/XMLSchema#unsignedByte"],
    ["double", "http://www.w3.org/2001/XMLSchema#double"],
    ["double", "http://www.w3.org/2001/XMLSchema#float"],
    ["decimal", "http://www.w3.org/2001/XMLSchema#decimal"],
    ["decimal", undefined],
  ])("declares the field as %s for the range %s", (datatype, range) => {
    const { requests } = measuredMetricRequests(
      { ...input, measure: { ...input.measure, range } },
      [],
    );
    const fields = requests[0].documents[0].document.fields as Array<{
      name: string;
      datatype: string;
    }>;
    expect(fields.at(-1)).toMatchObject({ name: "income", datatype });
  });

  it("names the field afresh when the property's name is taken by another field", () => {
    const stored = widened.stored as GovernedDocument[];
    const dataset = stored.find((d) => d.kind === "dataset")!;
    const taken = {
      ...dataset,
      document: {
        ...dataset.document,
        fields: [
          ...(dataset.document.fields as unknown[]),
          {
            name: "income",
            datatype: "decimal",
            expr: { predicate: "https://example.test/other/income" },
          },
        ],
      },
    };
    const { requests } = measuredMetricRequests(
      widened.input as MeasuredMetricInput,
      [...stored.filter((d) => d !== dataset), taken],
    );
    expect(last(requests).measure).toEqual({
      agg: "AVG",
      field: "household_members.income2",
    });
  });

  it.each([
    [
      "a metric of that name",
      { kind: "metric", key: "01JMETRIC", document: { name: "avg_income" } },
    ],
    [
      "a metric keyed by that name",
      { kind: "metric", key: "avg_income", document: { name: "other" } },
    ],
    [
      "the segment it would save",
      { kind: "segment", key: "avg_income_segment", document: { name: "x" } },
    ],
    [
      "a segment named as it would be",
      {
        kind: "segment",
        key: "01JSEG",
        document: { name: "avg_income_segment" },
      },
    ],
  ])("finds the name taken by %s", (_name, doc) => {
    expect(measuredNameTaken("avg_income", [doc as GovernedDocument])).toBe(
      true,
    );
  });

  it.each([
    ["free", "avg_income", false],
    ["case-sensitive, as the server is", "Avg_Income", false],
  ])("finds the name %s", (_name, name, taken) => {
    const stored = [
      ...(widened.stored as GovernedDocument[]),
      { kind: "metric", key: "01JM", document: { name: "avg_income_x" } },
    ] as GovernedDocument[];
    expect(measuredNameTaken(name, stored)).toBe(taken);
  });
});

describe("entityNameTaken: a new entity's name, and its member dataset's", () => {
  const S = "https://example.test/affinity/schema/";
  it.each([
    [
      "an entity of that name, of another class",
      {
        kind: "entity",
        key: "01JENT",
        document: {
          name: "household",
          identity: { kind: "RDF_IRI", class: `${S}Other` },
        },
      },
    ],
    [
      "an entity keyed by that name",
      { kind: "entity", key: "household", document: { name: "x" } },
    ],
    [
      "the member dataset it would create",
      { kind: "dataset", key: "household_members", document: { name: "x" } },
    ],
  ])("finds it taken by %s", (_name, doc) => {
    expect(entityNameTaken("household", [doc as GovernedDocument])).toBe(true);
  });

  it("finds it free otherwise, and case-sensitively", () => {
    const stored = [
      { kind: "entity", key: "01JE", document: { name: "Household" } },
      { kind: "dataset", key: "households", document: { name: "households" } },
    ] as GovernedDocument[];
    expect(entityNameTaken("household", stored)).toBe(false);
  });
});
