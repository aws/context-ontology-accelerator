// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import * as fs from "fs";
import { apiSsmPathHandlers, DATA_LAYER_PATHS } from "../lib/api-routes";
import { fromRoot } from "../lib/paths";

const PREFIX = "coa";
const METRIC_FN = `/${PREFIX}/metric/api-fn-arn`;

/** Every `@http` uri the metric-service Smithy model declares. */
function metricServiceUris(): string[] {
  const model = fs.readFileSync(
    fromRoot("models/src/main/smithy/metric-service.smithy"),
    "utf8",
  );
  return [...model.matchAll(/@http\(method: "[A-Z]+", uri: "([^"]+)"/g)].map(
    (m) => m[1],
  );
}

describe("the metric-service routes reach the metric Lambda", () => {
  const handlers = apiSsmPathHandlers(PREFIX);

  it.each(metricServiceUris())("%s", (uri) => {
    expect(handlers[uri]).toBe(METRIC_FN);
  });

  it.each([
    "/namespaces/{namespaceId}/evaluate-metrics",
    "/namespaces/{namespaceId}/evaluate-metrics/catalog",
    "/namespaces/{namespaceId}/segments",
    "/namespaces/{namespaceId}/segments/{segmentId}",
    "/namespaces/{namespaceId}/import-metrics",
  ])("the deployed Evaluate flow's %s", (uri) => {
    expect(handlers[uri]).toBe(METRIC_FN);
  });
});

describe("the governed-metrics routes", () => {
  const handlers = apiSsmPathHandlers(PREFIX);

  it.each([
    "/namespaces/{namespaceId}/evaluate-metrics",
    "/namespaces/{namespaceId}/evaluate-metrics/catalog",
    "/namespaces/{namespaceId}/evaluate-metrics/compile",
    "/namespaces/{namespaceId}/segments",
    "/namespaces/{namespaceId}/segments/{segmentId}",
    "/namespaces/{namespaceId}/import-metrics",
    "/namespaces/{namespaceId}/export-metrics",
  ])("%s is wired without the Playground stacks too", (uri) => {
    expect(handlers[uri]).toBe(METRIC_FN);
    expect(apiSsmPathHandlers(PREFIX, { playground: false })[uri]).toBe(
      METRIC_FN,
    );
  });

  it("removes stack-only routes without aliases", () => {
    for (const route of [
      "import-ossie",
      "export-ossie",
      "import-coa-native",
      "export-coa-native",
      "import-metric-records",
      "export-metric-records",
      "governed-model/import",
      "governed-model/validate",
    ])
      expect(handlers[`/namespaces/{namespaceId}/${route}`]).toBeUndefined();
  });

  it("keeps the OSI import and export wired", () => {
    for (const uri of [
      "/namespaces/{namespaceId}/import-osi",
      "/namespaces/{namespaceId}/export-osi",
      "/namespaces/{namespaceId}/import-jobs/{jobId}",
    ])
      expect(handlers[uri]).toBe(METRIC_FN);
  });
});

describe("without the Playground stacks", () => {
  const all = apiSsmPathHandlers(PREFIX);
  const consoleOnly = apiSsmPathHandlers(PREFIX, { playground: false });

  it("names exactly the data-layer routes as DATA_LAYER_PATHS", () => {
    const dataLayer = Object.keys(all).filter(
      (p) => all[p] === `/${PREFIX}/data-layer/api-fn-arn`,
    );
    expect(new Set(dataLayer)).toEqual(new Set(DATA_LAYER_PATHS));
  });

  it("wires no data-layer route and keeps every other one", () => {
    const expected = Object.fromEntries(
      Object.entries(all).filter(([p]) => !DATA_LAYER_PATHS.includes(p)),
    );
    expect(consoleOnly).toEqual(expected);
  });
});

/** Every `/rules` `@http` uri the rules Smithy model declares. */
function rulesUris(): string[] {
  const model = fs.readFileSync(
    fromRoot("models/src/main/smithy/rules.smithy"),
    "utf8",
  );
  return [
    ...new Set(
      [
        ...model.matchAll(
          /@http\(method: "[A-Z]+", uri: "(\/namespaces\/\{namespaceId\}\/rules[^"]*)"/g,
        ),
      ].map((m) => m[1]),
    ),
  ];
}

describe("the rules routes reach the ontology-engine Lambda", () => {
  const ONTOLOGY_FN = `/${PREFIX}/ontology-engine/api-fn-arn`;
  const handlers = apiSsmPathHandlers(PREFIX);

  it("parses every rules path from the model", () => {
    expect(rulesUris()).toHaveLength(12);
  });

  it.each(rulesUris())("%s", (uri) => {
    expect(handlers[uri]).toBe(ONTOLOGY_FN);
  });

  it("wires the rules routes even without the playground stacks", () => {
    const noPlayground = apiSsmPathHandlers(PREFIX, { playground: false });
    for (const uri of rulesUris()) expect(noPlayground[uri]).toBe(ONTOLOGY_FN);
  });
});
