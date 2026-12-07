// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { CATALOGUES, formatAppMessage, type AppMessage } from "./appMessages";

function placeholders(message: string): string[] {
  return [
    ...new Set(
      [...message.matchAll(/\{([A-Za-z][A-Za-z0-9_]*)\}/g)].map(
        (match) => match[1],
      ),
    ),
  ].sort();
}

describe("formatAppMessage", () => {
  it.each([
    [
      "returns the English key unchanged for the default locale",
      "en",
      "Sources",
      "Sources",
    ],
    ["returns the Japanese catalogue entry", "ja", "Sources", "データソース"],
    [
      "leaves an unresolved placeholder visible",
      "ja",
      "Welcome, {name}.",
      "ようこそ、{name} さん。",
    ],
  ] as const)("%s", (_title, locale, message, expected) => {
    expect(formatAppMessage(locale, message)).toBe(expected);
  });

  it("interpolates named values after selecting the locale", () => {
    expect(
      formatAppMessage("ja", "Namespace: {name}", { name: "設備管理" }),
    ).toBe("名前空間: 設備管理");
  });

  it.each([
    "No metrics have been defined yet. Create a metric, or import an OSI, Ossie 0.2 or COA-native file.",
    "Kind",
    "Graph metric “{name}” deleted.",
    "Metric “{name}” deleted.",
  ] as const)(
    "translates the metrics pages' %j, not leaving the English",
    (message) => {
      expect(CATALOGUES.ja[message]).not.toBe(message);
    },
  );

  // The metrics pages: the list and its sections, the delete dialog, both metric pages, the condition wording, and
  // the namespace page's Metrics tab. Format names and a code sample read the same in Japanese.
  const METRICS_PAGES = [
    "MetricList.tsx",
    "GraphMetricsSection.tsx",
    "GovernedMetricsSection.tsx",
    "GovernedDeleteModal.tsx",
    "GraphMetricDetail.tsx",
    "MetricDetail.tsx",
    "graph-metric-definition.ts",
    "GetNamespace.tsx",
  ];
  const SAME_IN_JAPANESE = new Set(["OSI 1.0 (YAML)"]);

  it("translates the all-definitions export label into Japanese", () => {
    expect(formatAppMessage("ja", "All metric definitions (JSON)")).toBe(
      "すべてのメトリクス定義（JSON）",
    );
  });

  it("translates the combined-export description into Japanese", () => {
    expect(
      formatAppMessage(
        "ja",
        "SQL metrics are exported in Ossie 0.2 format and graph metrics in COA-native format. You get one file for each kind this namespace holds.",
      ),
    ).toBe(
      "SQL メトリクスは Ossie 0.2 形式、グラフメトリクスは COA-native 形式でエクスポートされます。この名前空間にある種類ごとに 1 つのファイルを取得します。",
    );
  });
  const shown = [
    ...new Set(
      METRICS_PAGES.flatMap((file) =>
        [
          ...readFileSync(
            // vitest runs from the web app's folder.
            resolve(process.cwd(), "src/pages", file),
            "utf8",
          ).matchAll(/\bt\(\s*"((?:[^"\\]|\\.)*)"/g),
        ].map((m) => JSON.parse(`"${m[1]}"`) as string),
      ),
    ),
  ].filter((message) => !SAME_IN_JAPANESE.has(message));

  it("reads some strings from the metrics pages", () => {
    expect(shown.length).toBeGreaterThan(200);
  });

  it.each(shown)("translates the metrics pages' %j", (message) => {
    expect(CATALOGUES.ja[message as AppMessage]).not.toBe(message);
  });

  it("keeps every English placeholder in each catalogue translation", () => {
    for (const [locale, catalogue] of Object.entries(CATALOGUES)) {
      for (const [english, translated] of Object.entries(catalogue)) {
        expect(placeholders(translated), `${locale}: ${english}`).toEqual(
          placeholders(english),
        );
      }
    }
  });

  it("keeps blank translations limited to deliberate Japanese word-order fragments", () => {
    const blankMessages = Object.entries(CATALOGUES.ja)
      .filter(([, japanese]) => japanese === "")
      .map(([english]) => english)
      .sort();

    expect(blankMessages).toEqual(["Deleting ", "Removing "]);
  });

  it("keeps Japanese identical to the English only for names, codes and symbols", () => {
    const untranslated = Object.entries(CATALOGUES.ja)
      .filter(([english, japanese]) => japanese === english)
      .map(([english]) => english)
      .sort();

    expect(untranslated).toEqual(
      [
        // Product, service and format names
        "Context Ontology Accelerator",
        "COA EvaluateMetrics",
        "Databricks",
        "Databricks SQL Warehouse",
        "Glue",
        "IRI",
        "JDBC",
        "OSI 1.0",
        "R2RML Turtle",
        "Raw SPARQL",
        "Raw SQL",
        "Redshift Serverless",
        "S3",
        "SQL Warehouse",
        // Example names and values shown as written
        "My Databricks Warehouse",
        "My Glue Database",
        "My JDBC Database",
        "SELECT SUM(o.total_amount) FROM orders o WHERE o.status = 'completed'",
        "SUM(orders.total_amount)",
        "decimal",
        "monthly_revenue",
        // Operators, labels and layouts with no words to translate
        "AND",
        "API: {message}",
        "Cedar: {status}",
        "OR",
        "Tier",
        "Tier {tier}",
        "Tier {tier} — {label}",
        "v{version}",
        "{duration}ms",
        "{label}: {count} — {problem}",
        "{label}: {status}",
        "{name}: {reason}",
        "· {key}",
      ].sort(),
    );
  });
});
