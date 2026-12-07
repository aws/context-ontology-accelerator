// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// @examples for com.amazon.semanticcontext.metric operations.
// Extracted from the service definition to keep operation/shape
// definitions readable. `apply` merges the @examples trait back onto
// each operation, so the doc-coverage gate in linters.smithy still holds.
$version: "2"

namespace com.amazon.semanticcontext.metric

apply CreateMetric @examples([
    {
        title: "Create a revenue metric"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            name: "total_revenue"
            description: "Sum of net revenue across all closed orders."
            expression: {
                dialects: [
                    {
                        dialect: "POSTGRESQL"
                        expression: "SELECT SUM(net_amount) FROM public.orders"
                    }
                ]
            }
            dataSourceId: "warehouse-pg-01"
            sourceTable: "public.orders"
            defaultTimeGrain: "MONTH"
            unit: "USD"
            returnType: "decimal"
        }
        output: {
            metric: {
                metricId: "01HZY8K3M4N5P6Q7R8S9T0V1W2"
                namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
                name: "total_revenue"
                description: "Sum of net revenue across all closed orders."
                expression: {
                    dialects: [
                        {
                            dialect: "POSTGRESQL"
                            expression: "SELECT SUM(net_amount) FROM public.orders"
                        }
                    ]
                }
                dataSourceId: "warehouse-pg-01"
                sourceTable: "public.orders"
                defaultTimeGrain: "MONTH"
                unit: "USD"
                returnType: "decimal"
                definedBy: "user-01HZY8K3M4N5P6Q7R8S9T0V1W2"
                effectiveFrom: "2026-07-23"
            }
            warnings: []
        }
    }
])

apply GetMetric @examples([
    {
        title: "Get a metric by name"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", name: "total_revenue" }
        output: {
            metric: {
                metricId: "01HZY8K3M4N5P6Q7R8S9T0V1W2"
                namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
                name: "total_revenue"
                description: "Sum of net revenue across all closed orders."
                expression: {
                    dialects: [
                        {
                            dialect: "POSTGRESQL"
                            expression: "SELECT SUM(net_amount) FROM public.orders"
                        }
                    ]
                }
                dataSourceId: "warehouse-pg-01"
                sourceTable: "public.orders"
                defaultTimeGrain: "MONTH"
                unit: "USD"
                returnType: "decimal"
                definedBy: "user-01HZY8K3M4N5P6Q7R8S9T0V1W2"
                effectiveFrom: "2026-07-23"
            }
        }
    }
])

apply ListMetrics @examples([
    {
        title: "List metrics filtered by source table"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", maxResults: 20, sourceTable: "public.orders" }
        output: {
            metrics: [
                {
                    metricId: "01HZY8K3M4N5P6Q7R8S9T0V1W2"
                    namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
                    name: "total_revenue"
                    description: "Sum of net revenue across all closed orders."
                    expression: {
                        dialects: [
                            {
                                dialect: "POSTGRESQL"
                                expression: "SELECT SUM(net_amount) FROM public.orders"
                            }
                        ]
                    }
                    dataSourceId: "warehouse-pg-01"
                    sourceTable: "public.orders"
                    defaultTimeGrain: "MONTH"
                    unit: "USD"
                    returnType: "decimal"
                }
            ]
            nextToken: "eyJvZmZzZXQiOjIwfQ"
        }
    }
])

apply UpdateMetric @examples([
    {
        title: "Refuse a raw SQL body over a fragment metric without the opt-in"
        documentation: "paid_with is stored as a fragment metric. A body with an expression and no fragment would make it a raw SQL metric, so without view=models it is refused and nothing changes."
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            name: "paid_with"
            description: "Orders paid with a given method."
            expression: {
                dialects: [
                    {
                        dialect: "POSTGRESQL"
                        expression: "SELECT COUNT(*) FROM public.orders"
                    }
                ]
            }
            dataSourceId: "warehouse-pg-01"
            sourceTable: "public.orders"
        }
        error: {
            shapeId: "com.amazon.semanticcontext.common#ConflictError"
            content: { code: "kind_mismatch", message: "Metric 'paid_with' is stored as a fragment metric, and this body sends no fragment, so it would become a raw SQL metric. Send its fragment to keep it a fragment metric, or send the request with ?view=models to convert it to raw SQL." }
        }
    }
    {
        title: "Update a metric's expression and description"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            name: "total_revenue"
            description: "Sum of net revenue across all closed and shipped orders."
            expression: {
                dialects: [
                    {
                        dialect: "POSTGRESQL"
                        expression: "SELECT SUM(net_amount) FROM public.orders"
                    }
                    {
                        dialect: "TRINO"
                        expression: "SELECT SUM(net_amount) FROM public.orders"
                    }
                ]
            }
            dataSourceId: "warehouse-pg-01"
            sourceTable: "public.orders"
            defaultTimeGrain: "MONTH"
            unit: "USD"
            returnType: "decimal"
        }
        output: {
            metric: {
                metricId: "01HZY8K3M4N5P6Q7R8S9T0V1W2"
                namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
                name: "total_revenue"
                description: "Sum of net revenue across all closed and shipped orders."
                expression: {
                    dialects: [
                        {
                            dialect: "POSTGRESQL"
                            expression: "SELECT SUM(net_amount) FROM public.orders"
                        }
                        {
                            dialect: "TRINO"
                            expression: "SELECT SUM(net_amount) FROM public.orders"
                        }
                    ]
                }
                dataSourceId: "warehouse-pg-01"
                sourceTable: "public.orders"
                defaultTimeGrain: "MONTH"
                unit: "USD"
                returnType: "decimal"
                definedBy: "user-01HZY8K3M4N5P6Q7R8S9T0V1W2"
                effectiveFrom: "2026-07-23"
            }
            warnings: []
        }
    }
])

apply DeleteMetric @examples([
    {
        title: "Delete a metric"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", name: "total_revenue" }
        output: {}
    }
])

apply ValidateMetric @examples([
    {
        title: "Validate a metric definition"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            name: "avg_order_value"
            description: "Average net revenue per order."
            expression: {
                dialects: [
                    {
                        dialect: "POSTGRESQL"
                        expression: "SELECT AVG(net_amount) FROM public.orders"
                    }
                ]
            }
            dataSourceId: "warehouse-pg-01"
            sourceTable: "public.orders"
            defaultTimeGrain: "DAY"
            unit: "USD"
            returnType: "decimal"
        }
        output: {
            warnings: [
                {
                    field: "unit"
                    message: "Unit 'USD' is not recognized by the currency registry; using as free-text."
                    severity: "INFO"
                }
            ]
        }
    }
])

apply BulkDeleteMetrics @examples([
    {
        title: "Delete metrics by name"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            names: ["total_revenue", "avg_order_value", "legacy_metric"]
        }
        output: {
            deleted: 2
            notFound: ["legacy_metric"]
        }
    }
])

apply ImportOsi @examples([
    {
        title: "Import metrics from inline OSI YAML"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", content: "osi_spec_version: '1.0'\nmetrics:\n- name: total_revenue\n  description: Total revenue from closed orders\n  expression:\n    dialects:\n    - dialect: ANSI_SQL\n      expression: SELECT SUM(net_amount) FROM public.orders\n  custom_extensions:\n  - vendor_name: COA\n    data:\n      data_source_id: warehouse-pg-01\n      source_table: public.orders\n" }
        output: { datasetsResolved: 0, metricsCreated: 0, metricsUpdated: 0, jobId: "01HZY8K3M4N5P6Q7R8S9T0V1W2", status: "IN_PROGRESS" }
    }
])

apply GetImportJob @examples([
    {
        title: "Poll an in-progress import job"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", jobId: "01HZY8K3M4N5P6Q7R8S9T0V1W2" }
        output: {
            jobId: "01HZY8K3M4N5P6Q7R8S9T0V1W2"
            status: "IN_PROGRESS"
            metricsTotal: 500
            metricsProcessed: 320
            metricsCreated: 300
            metricsUpdated: 20
            errors: []
            warnings: ["Metric 'legacy_gmv' skipped: no matching data source."]
        }
    }
])

apply GetOsiUploadUrl @examples([
    {
        title: "Request a pre-signed upload URL"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", filename: "metrics-export.yaml" }
        output: { uploadUrl: "https://coa-osi-uploads.s3.amazonaws.com/a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d/imports/u-64c5aa6554b57c4c9399936bbf728ca7/3f2c9e1a-7b4d-4e8f-9a6b-1c2d3e4f5a6b/metrics-export.yaml?X-Amz-Signature=abc123", s3Key: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d/imports/u-64c5aa6554b57c4c9399936bbf728ca7/3f2c9e1a-7b4d-4e8f-9a6b-1c2d3e4f5a6b/metrics-export.yaml", expiresIn: 900 }
    }
])

apply ExportOsi @examples([
    {
        title: "Export selected metrics inline"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            format: "inline"
            names: ["total_revenue"]
        }
        output: { content: "osi_spec_version: '1.0'\ndatasets:\n- name: orders\n  source: public.orders\n  data_source_id: warehouse-pg-01\nmetrics:\n- name: total_revenue\n  description: Total revenue from closed orders\n  expression:\n    dialects:\n    - dialect: ANSI_SQL\n      expression: SELECT SUM(net_amount) FROM public.orders\n  custom_extensions:\n  - vendor_name: COA\n    data:\n      data_source_id: warehouse-pg-01\n      source_table: public.orders\n" }
    }
])

apply CompileMetrics @examples([
    {
        title: "The SQL behind revenue of real customers"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            entity: "customer"
            segments: [
                {
                    segment: "real"
                }
            ]
            metrics: ["revenue"]
        }
        output: { status: "ok", language: "SQL", dialect: "POSTGRESQL", dataSourceId: "warehouse-pg-01", query: "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count, COUNT(DISTINCT f.order_id) AS fact_count\nFROM orders f\nWHERE EXISTS (SELECT 1 FROM customers s0 WHERE s0.customer_id = f.customer_id AND s0.is_test = FALSE)" }
    }
    {
        title: "A metric the caller cannot read is refused as an unknown one"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            entity: "customer"
            metrics: ["margin"]
        }
        output: { status: "refused", code: "unknown_metric" }
    }
])

apply EvaluateMetrics @examples([
    {
        title: "Revenue of real customers"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            entity: "customer"
            segments: [
                {
                    segment: "real"
                }
            ]
            metrics: ["revenue"]
        }
        output: { status: "ok", value: "180.00", answerExecutions: 1 }
    }
    {
        title: "Demo only (the local graph seam, not a deployed API): viewing minutes of sports-watching households, by DMA"
        input: {
            namespaceId: "7c6f0e5a-0000-4000-8000-000000000001"
            entity: "household"
            segments: [
                {
                    segment: "watched_genre"
                    params: { genre: "https://example.test/tv/id/genre/sports", minMinutes: 30 }
                }
            ]
            metrics: ["total_minutes"]
            groupBy: [
                {
                    field: "households.dma"
                }
            ]
        }
        output: {
            status: "ok"
            groups: [
                {
                    key: "Chicago"
                    value: "210"
                }
                {
                    key: "Los Angeles"
                    value: "105"
                }
                {
                    key: "New York"
                    value: "270"
                }
            ]
            answerExecutions: 1
            columns: [
                {
                    name: "households.dma"
                    role: "dimension"
                    datatype: "string"
                }
                {
                    name: "total_minutes"
                    role: "measure"
                    datatype: "decimal"
                }
            ]
            rows: [
                ["Chicago", "210"]
                ["Los Angeles", "105"]
                ["New York", "270"]
            ]
        }
    }
    {
        title: "A filter on a field not declared filterable is refused"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            entity: "customer"
            metrics: ["revenue"]
            filters: [
                {
                    field: "orders.secret"
                    op: "eq"
                    value: "x"
                }
            ]
        }
        output: { status: "refused", code: "undeclared_filter", answerExecutions: 0 }
    }
])

apply ListSegments @examples([
    {
        title: "List the segments a call can name"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", maxResults: 20 }
        output: {
            segments: [
                {
                    segmentId: "01HZY8K3M4N5P6Q7R8S9T0V1W3"
                    name: "interested_in"
                    revision: 1
                    entity: "customer"
                    parameters: [
                        {
                            name: "topic"
                            type: "enum"
                            allowedValues: ["sports", "news"]
                            default: "sports"
                        }
                        {
                            name: "threshold"
                            type: "number"
                            minimum: "0"
                            maximum: "1"
                            default: "0.5"
                        }
                    ]
                    presets: [
                        {
                            name: "fanatics"
                            values: { threshold: "0.8" }
                        }
                    ]
                }
            ]
        }
    }
])

apply GetSegment @examples([
    {
        title: "Describe one segment"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", segmentId: "01HZY8K3M4N5P6Q7R8S9T0V1W4" }
        output: {
            segment: {
                segmentId: "01HZY8K3M4N5P6Q7R8S9T0V1W4"
                name: "real"
                revision: 2
                entity: "customer"
                parameters: []
                presets: []
            }
        }
    }
])

apply DeleteSegment @examples([
    {
        title: "Delete one graph metric (a segment with a SPARQL body)"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", segmentId: "01HZY8K3M4N5P6Q7R8S9T0V1W4" }
    }
])

apply GetEvaluateCatalog @examples([
    {
        title: "Read what the Evaluate page offers"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d" }
        output: {
            entities: [
                {
                    entityId: "01HZY8K3M4N5P6Q7R8S9T0V1W5"
                    name: "household"
                    dimensions: ["households.dma"]
                }
            ]
            segments: [
                {
                    segmentId: "01HZY8K3M4N5P6Q7R8S9T0V1W3"
                    name: "appAffinity"
                }
            ]
            metrics: []
        }
    }
])

apply ImportMetrics @examples([
    {
        title: "Validate governed documents without writing"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            documentFormat: "governed-documents"
            dataSourceId: "warehouse-pg-01"
            documents: []
            dryRun: true
        }
        output: {
            documentFormat: "governed-documents"
            result: {
                validation: { valid: true }
            }
        }
    }
    {
        title: "Import a metric-record file from an upload"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", documentFormat: "metric-records", s3Key: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d/imports/u-64c5aa6554b57c4c9399936bbf728ca7/3f2c9e1a-7b4d-4e8f-9a6b-1c2d3e4f5a6b/metrics.yaml" }
        output: {
            documentFormat: "metric-records"
            result: {
                metricRecords: {
                    created: ["orders"]
                    warnings: []
                }
            }
        }
    }
])

apply ExportMetrics @examples([
    {
        title: "Export graph-native definitions inline"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", documentFormat: "coa-native", format: "inline" }
        output: {
            documentFormat: "coa-native"
            content: "{\"documents\": []}"
            losses: []
            withheld: 0
        }
    }
])
