// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The catalog measures of a raw SQL, a fragment and a raw SPARQL metric, as a caller who may and may not read the schema sees them. */
export const SCHEMA_MEASURES = [
  {
    schema: "readable",
    rawMeasure: {
      sqlStatement: {
        dataSourceId: "sql-source",
        sourceTable: "orders",
        dialects: { TRINO: "SELECT 1 FROM orders" },
      },
    },
    fragmentMeasure: {
      fragment: {
        dataSourceId: "sql-source",
        sourceTable: "orders",
        spec: {
          member_key: "o.order_id",
          measures: [{ name: "amount", agg: "sum", column: "o.amount" }],
        },
      },
    },
    sparqlMeasure: {
      sparqlStatement: {
        query: "SELECT ?member WHERE { ?member ?p ?o }",
        dataSourceId: "affinity_graph",
      },
    },
  },
  {
    schema: "hidden",
    rawMeasure: { bodyKind: "sql" },
    fragmentMeasure: { bodyKind: "sql" },
    sparqlMeasure: { bodyKind: "sparql" },
  },
];
