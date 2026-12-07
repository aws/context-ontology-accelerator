// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { EvaluateMetricInfo } from "@api-hooks/use-evaluate-metrics";

/** The SQL table already lists statements and fragments, including those with hidden schema. */
export function isSqlMetric(metric: EvaluateMetricInfo): boolean {
  const measure = metric.measure;
  return (
    !!measure &&
    ("sqlStatement" in measure ||
      "fragment" in measure ||
      ("bodyKind" in measure && measure.bodyKind === "sql"))
  );
}

/** Stored raw SPARQL queries remain visible even when their query schema is withheld. */
export function isSparqlMetric(metric: EvaluateMetricInfo): boolean {
  const measure = metric.measure;
  return (
    !!measure &&
    ("sparqlStatement" in measure ||
      ("bodyKind" in measure && measure.bodyKind === "sparql"))
  );
}
