// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// @examples for com.amazon.semanticcontext.ontologygraph operations.
// Extracted from the service definition to keep operation/shape
// definitions readable. `apply` merges the @examples trait back onto
// each operation, so the doc-coverage gate in linters.smithy still holds.
$version: "2"

namespace com.amazon.semanticcontext.ontologygraph

apply ListOntologies @examples([
    {
        title: "List induced ontologies in a namespace"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyType: "induced", maxResults: 20 }
        output: {
            ontologies: [
                {
                    ontologyId: "http://coa.amazon.com/onto/sales-crm"
                    uri: "http://coa.amazon.com/onto/sales-crm"
                    title: "Sales CRM"
                    description: "Induced ontology for the CRM sales schema."
                    ontologyType: "induced"
                    format: "text/turtle"
                    domainTags: ["sales", "crm"]
                    classCount: 12
                    propertyCount: 34
                    axiomCount: 210
                    embeddingCount: 46
                    graphUri: "http://coa.amazon.com/onto/sales-crm"
                    createdAt: "2026-07-20T14:03:11Z"
                    updatedAt: "2026-07-21T09:15:42Z"
                }
            ]
        }
    }
])

apply GetOntology @examples([
    {
        title: "Get an ontology by ID"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "01J9ZQ8XN4T7VBR6C2K9YHMED0" }
        output: {
            ontology: { ontologyId: "http://coa.amazon.com/onto/sales-crm", uri: "http://coa.amazon.com/onto/sales-crm", title: "Sales CRM", ontologyType: "induced", classCount: 12 }
        }
    }
])

apply DeleteOntology @examples([
    {
        title: "Delete an induced ontology (async, 202)"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "http://coa.amazon.com/onto/sales-crm" }
        output: {}
    }
])

apply UploadOntology @examples([
    {
        title: "Upload a Turtle ontology file"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "sales-crm", body: "QHByZWZpeCBleDogPGh0dHA6Ly9leGFtcGxlLmNvbS9vbnRvIz4gLgpleDpDdXN0b21lciBhIG93bDpDbGFzcyAuCg==" }
        output: {
            result: { ontologyId: "sales-crm", classCount: 12, status: "uploaded" }
        }
    }
])

apply DownloadOntology @examples([
    {
        title: "Download an ontology as Turtle"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "sales-crm" }
        output: { downloadUrl: "https://coa-artifacts.s3.amazonaws.com/downloads/sales-analytics/sales-crm.ttl?X-Amz-Signature=abc123", expiresInSeconds: 3600 }
    }
])

apply FetchOntology @examples([
    {
        title: "Fetch a foundational ontology from a URL"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "foaf", sourceUrl: "https://xmlns.com/foaf/spec/index.rdf" }
        output: {
            result: { ontologyId: "foaf", classCount: 13, status: "ingested" }
        }
    }
])

apply GetOntologyUploadUrl @examples([
    {
        title: "Get a presigned upload URL for an ontology file"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", filename: "sales-crm.ttl", contentType: "text/turtle", ontologyId: "sales-crm", title: "Sales CRM" }
        output: { uploadUrl: "https://coa-uploads.s3.amazonaws.com/sales-analytics/sales-crm.ttl?X-Amz-Signature=abc123", s3Key: "uploads/sales-analytics/sales-crm.ttl", ontologyId: "sales-crm" }
    }
])

apply IngestOntologyFromS3 @examples([
    {
        title: "Kick off an async ingest from S3"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "sales-crm", s3Key: "uploads/sales-analytics/sales-crm.ttl", format: "turtle", title: "Sales CRM", ontologyType: "induced" }
        output: {
            result: { jobId: "01J9ZQ8XN4T7VBR6C2K9YHMED0", ontologyId: "sales-crm", status: "pending" }
        }
    }
])

apply GetIngestStatus @examples([
    {
        title: "Poll a completed ingest job"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "sales-crm", jobId: "01J9ZQ8XN4T7VBR6C2K9YHMED0" }
        output: {
            result: {
                jobId: "01J9ZQ8XN4T7VBR6C2K9YHMED0"
                ontologyId: "sales-crm"
                status: "completed"
                result: { ontologyId: "sales-crm", classCount: 12, embeddingCount: 46 }
            }
        }
    }
])

apply GraphSearch @examples([
    {
        title: "Search for class vertices matching a term"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", q: "customer", kind: "class", limit: 10, offset: 0 }
        output: {
            hits: [
                {
                    uri: "http://example.com/onto#Customer"
                    label: "Customer"
                    kind: "class"
                    graphUris: ["http://coa.amazon.com/onto/sales-crm"]
                }
            ]
            totalCount: 1
        }
    }
])

apply GetGraphClass @examples([
    {
        title: "Look up a class vertex by IRI"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", uri: "http://example.com/onto#Customer" }
        output: {
            uri: "http://example.com/onto#Customer"
            kind: "class"
            namespace: "sales-analytics"
            types: ["http://www.w3.org/2002/07/owl#Class"]
            labels: ["Customer"]
            comments: ["A party that purchases goods or services."]
            altLabels: ["Client", "Account"]
            graphUris: ["http://coa.amazon.com/onto/sales-crm"]
            isMapped: true
            edges: [
                {
                    predicate: "http://example.com/onto#placedOrder"
                    predicateLabel: "placed order"
                    direction: "outbound"
                    neighbor: { uri: "http://example.com/onto#Order", label: "Order", kind: "class" }
                }
            ]
        }
    }
])

apply GetGraphObjectProperty @examples([
    {
        title: "Look up an object-property vertex by IRI"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", uri: "http://example.com/onto#placedOrder" }
        output: {
            uri: "http://example.com/onto#placedOrder"
            kind: "object-property"
            namespace: "sales-analytics"
            types: ["http://www.w3.org/2002/07/owl#ObjectProperty"]
            labels: ["placed order"]
            graphUris: ["http://coa.amazon.com/onto/sales-crm"]
            edges: [
                {
                    predicate: "http://www.w3.org/2000/01/rdf-schema#domain"
                    direction: "outbound"
                    neighbor: { uri: "http://example.com/onto#Customer", label: "Customer", kind: "class" }
                }
            ]
        }
    }
])

apply GetGraphDatatypeProperty @examples([
    {
        title: "Look up a datatype-property vertex by IRI"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", uri: "http://example.com/onto#emailAddress" }
        output: {
            uri: "http://example.com/onto#emailAddress"
            kind: "datatype-property"
            namespace: "sales-analytics"
            types: ["http://www.w3.org/2002/07/owl#DatatypeProperty"]
            labels: ["email address"]
            graphUris: ["http://coa.amazon.com/onto/sales-crm"]
            edges: [
                {
                    predicate: "http://www.w3.org/2000/01/rdf-schema#range"
                    direction: "outbound"
                    neighbor: { uri: "http://www.w3.org/2001/XMLSchema#string", kind: "literal" }
                }
            ]
        }
    }
])

apply GetOntologyOverview @examples([
    {
        title: "Enumerate the classes and properties in an ontology's graph"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", ontologyId: "http://coa.amazon.com/onto/sales-crm" }
        output: {
            ontologyId: "http://coa.amazon.com/onto/sales-crm"
            namespace: "sales-analytics"
            graphUri: "http://coa.amazon.com/onto/sales-crm"
            classes: [
                {
                    uri: "http://example.com/onto#Customer"
                    label: "Customer"
                    comment: "A party that purchases goods or services."
                    groundedTo: "urn:coa:class:Party"
                    matchType: "close"
                }
            ]
            objectProperties: [
                {
                    uri: "http://example.com/onto#placedOrder"
                    label: "placed order"
                    domain: "http://example.com/onto#Customer"
                    range: "http://example.com/onto#Order"
                }
            ]
            datatypeProperties: [
                {
                    uri: "http://example.com/onto#emailAddress"
                    label: "email address"
                    domain: "http://example.com/onto#Customer"
                    range: "http://www.w3.org/2001/XMLSchema#string"
                }
            ]
            totalClasses: 1
            totalObjectProperties: 1
            totalDatatypeProperties: 1
        }
    }
])

apply ListOntologyVersions @examples([
    {
        title: "List versions with the one being served"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d" }
        output: {
            versions: [
                {
                    version: 2
                    status: "PUBLISHED"
                    parentVersion: 1
                    ontologyId: "http://coa/namespace/sales/ontology/induced#"
                    source: "PROPOSAL"
                    sourceProposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e"
                    createdBy: "alice@example.com"
                    createdAt: "2026-10-14T09:00:00+00:00"
                    diffSummary: {
                        classes: { added: 3, removed: 1, changed: 2 }
                    }
                }
                {
                    version: 1
                    status: "PUBLISHED"
                    ontologyId: "http://coa/namespace/sales/ontology/induced#"
                    source: "BOOTSTRAP"
                    createdBy: "system"
                    createdAt: "2026-10-01T09:00:00+00:00"
                }
            ]
            activeVersion: 1
        }
    }
    {
        title: "A namespace that serves an ontology accepted before it had versions"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d" }
        output: {
            versions: []
            servesUnversionedOntology: true
        }
    }
])

apply GetOntologyVersion @examples([
    {
        title: "Inspect a version before deploying it"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", version: 2 }
        output: {
            version: { version: 2, status: "PUBLISHED", parentVersion: 1, ontologyId: "http://coa/namespace/sales/ontology/induced#", source: "PROPOSAL" }
            manifest: {
                formatVersion: 1
                version: 2
                sourceProposals: ["7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e"]
            }
            diff: {
                classes: {
                    added: ["http://coa/namespace/sales/ontology/induced#Invoice"]
                    removed: []
                    changed: []
                }
            }
            downloadUrls: { "ontology.ttl": "https://s3.amazonaws.com/presigned-get" }
            breakingMetrics: [
                {
                    metricId: "monthly_revenue"
                    name: "monthly_revenue"
                    missingClassIri: "http://coa/namespace/sales/ontology/induced#Order"
                }
            ]
        }
    }
    {
        title: "Compare a version with the source catalog before rolling back to it"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", version: 1, checkCatalog: true }
        output: {
            version: { version: 1, status: "PUBLISHED", ontologyId: "http://coa/namespace/sales/ontology/induced#", source: "PROPOSAL" }
            manifest: {
                formatVersion: 1
                version: 1
                sourceProposals: ["5b1d8f2a-3c4e-4d6f-8a9b-0c1d2e3f4a5b"]
            }
            diff: {
                classes: {
                    added: ["http://coa/namespace/sales/ontology/induced#Customer"]
                    removed: []
                    changed: []
                }
            }
            downloadUrls: { "ontology.ttl": "https://s3.amazonaws.com/presigned-get" }
            breakingMetrics: []
            catalogGaps: {
                missingTables: []
                missingColumns: [
                    {
                        table: "customer"
                        column: "home_state"
                        iris: ["http://coa/namespace/sales/ontology/induced#customer_homeState"]
                    }
                ]
            }
        }
    }
])

apply DeployOntologyVersion @examples([
    {
        title: "Deploy v2, acknowledging the metric it breaks"
        input: {
            namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
            version: 2
            acknowledgedBreakingMetrics: ["monthly_revenue"]
        }
        output: { deploymentId: "20261014T090500Z-1a2b3c4d" }
    }
])

apply GetOntologyDeployment @examples([
    {
        title: "Poll a running deployment"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", deploymentId: "20261014T090500Z-1a2b3c4d" }
        output: {
            deploymentId: "20261014T090500Z-1a2b3c4d"
            version: 2
            status: "DEPLOYING"
            partial: false
            progress: { stage: "done", swap: "done" }
            requestedBy: "alice@example.com"
            createdAt: "2026-10-14T09:05:00+00:00"
            updatedAt: "2026-10-14T09:05:20+00:00"
        }
    }
])
