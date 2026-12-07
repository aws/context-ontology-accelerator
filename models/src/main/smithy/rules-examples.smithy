// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// @examples for the Governance → Rules operations (rules.smithy).
// Extracted from the operation definitions to keep them readable; `apply`
// merges the @examples trait back on so the doc-coverage gate in linters.smithy
// is satisfied.
$version: "2"

namespace com.amazon.semanticcontext.ontologyinduction

apply CreateRule @examples([
    {
        title: "Create a manual value Rule on Claim.coverageActive"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", name: "Coverage must be active", kind: "value", classUri: "https://ontology.example.com/claims/Claim", property: "coverageActive", description: "A claim's coverage must be active at filing time." }
        output: {
            rule: { ruleId: "c1a2b3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", name: "Coverage must be active", kind: "value", source: "user_added", status: "active", classUri: "https://ontology.example.com/claims/Claim", property: "coverageActive", description: "A claim's coverage must be active at filing time.", createdAt: "2026-10-24T18:00:00Z", updatedAt: "2026-10-24T18:00:00Z" }
        }
    }
])

apply DraftRule @examples([
    {
        title: "Draft a Rule from a single plain-language sentence"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", description: "the resolved date must be on or after the filed date", classUri: "https://ontology.example.com/claims/Claim", property: "https://ontology.example.com/claims/resolvedDate" }
        output: {
            turtle: "@prefix sh: <http://www.w3.org/ns/shacl#> .\n# generated SHACL shape"
            enforceable: true
            modelId: "us.anthropic.claude-opus-5-5"
            warnings: []
        }
    }
])

apply GetRule @examples([
    {
        title: "Get a single Rule by id"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", ruleId: "c1a2b3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d" }
        output: {
            rule: { ruleId: "c1a2b3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", name: "Coverage must be active", kind: "value", source: "user_added", status: "active", classUri: "https://ontology.example.com/claims/Claim", property: "coverageActive", description: "A claim's coverage must be active at filing time.", createdAt: "2026-10-24T18:00:00Z", updatedAt: "2026-10-24T18:00:00Z" }
        }
    }
])

apply GetRuleTurtle @examples([
    {
        title: "Compile an inferred Rule to editable SHACL Turtle"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", ruleId: "d2b3c4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e" }
        output: { turtle: "@prefix sh: <http://www.w3.org/ns/shacl#> .\n@prefix ex: <https://ontology.example.com/claims/> .\nex:ClaimShape a sh:NodeShape ;\n  sh:targetClass ex:Claim ;\n  sh:property [ sh:path ex:coverageAmount ; sh:minExclusive 0 ] ." }
    }
])

apply ListRules @examples([
    {
        title: "List all cross-field Rules pending review"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", kind: "cross_field", status: "pending_review" }
        output: {
            rules: [
                {
                    ruleId: "d2b3c4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e"
                    name: "Late filing over 90 days"
                    kind: "cross_field"
                    source: "llm_inferred"
                    status: "pending_review"
                    classUri: "https://ontology.example.com/claims/Claim"
                    description: "Flags claims filed more than 90 days after the incident."
                    createdAt: "2026-10-24T18:05:00Z"
                    updatedAt: "2026-10-24T18:05:00Z"
                }
            ]
        }
    }
])

apply UpdateRule @examples([
    {
        title: "Review an inferred Rule by enabling it (status to active)"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", ruleId: "d2b3c4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e", status: "active" }
        output: {
            rule: { ruleId: "d2b3c4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e", name: "Late filing over 90 days", kind: "cross_field", source: "llm_inferred", status: "active", classUri: "https://ontology.example.com/claims/Claim", description: "Flags claims filed more than 90 days after the incident.", createdAt: "2026-10-24T18:05:00Z", updatedAt: "2026-10-24T18:10:00Z" }
        }
    }
    {
        title: "Refuse an edit made from an out-of-date copy of a Rule"
        documentation: "The caller loaded the Rule when its updatedAt was 2026-10-24T18:10:00Z. Someone else has changed it since, so the update is refused and nothing is saved."
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", ruleId: "d2b3c4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e", description: "Flags claims filed more than 60 days after the incident.", expectedUpdatedAt: "2026-10-24T18:10:00Z" }
        error: {
            shapeId: "com.amazon.semanticcontext.common#ConflictError"
            content: { message: "This rule was changed by someone else since you opened it. Reload it to see the latest version." }
        }
    }
])

apply DeleteRule @examples([
    {
        title: "Delete a Rule by id"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", ruleId: "c1a2b3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d" }
        output: {}
    }
])

apply PublishRules @examples([
    {
        title: "Publish the namespace's active Rules to SHACL artifacts"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0" }
        output: { constraintsPublished: 5, rulesPublished: 2 }
    }
])

apply InferRules @examples([
    {
        title: "Start inference of Rules from the namespace ontology"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0" }
        output: { jobId: "3f8a1c2d-9b4e-4a6f-8c1d-2e5f7a9b0c3d", status: "pending" }
    }
])

apply GetInferRulesJob @examples([
    {
        title: "Poll a completed Rule-inference job"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", jobId: "3f8a1c2d-9b4e-4a6f-8c1d-2e5f7a9b0c3d" }
        output: { jobId: "3f8a1c2d-9b4e-4a6f-8c1d-2e5f7a9b0c3d", status: "completed", inferredCount: 4 }
    }
])

apply GetRuleUploadUrl @examples([
    {
        title: "Get a presigned URL to upload a rules source file"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", filename: "eligibility-rules.csv" }
        output: { uploadUrl: "https://example-bucket.s3.amazonaws.com/rules-import/eligibility-rules.csv?X-Amz-Signature=redacted", s3Key: "rules-import/8e1eaf86/eligibility-rules.csv" }
    }
])

apply ImportRules @examples([
    {
        title: "Generate Rules from an uploaded file (synchronous)"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", s3Key: "rules-import/8e1eaf86/eligibility-rules.csv" }
        output: { jobId: "9b0c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e", status: "completed", importedCount: 3 }
    }
])

apply GetRuleImportJob @examples([
    {
        title: "Poll a completed Rule-import job"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", jobId: "9b0c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e" }
        output: { jobId: "9b0c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e", status: "completed", importedCount: 3 }
    }
])

apply DryRunRules @examples([
    {
        title: "Start a dry-run of all pending Rules against sampled data"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0" }
        output: { jobId: "a1b2c3d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d", status: "pending" }
    }
])

apply GetDryRunRulesJob @examples([
    {
        title: "Poll a completed dry-run job (one Rule flagged violations on the sample)"
        input: { namespaceId: "8e1eaf86-6e9b-4cf4-91a7-285c74b485c0", jobId: "a1b2c3d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d" }
        output: {
            jobId: "a1b2c3d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
            status: "completed"
            results: [
                {
                    ruleId: "7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f"
                    status: "violations"
                    violationCount: 5
                    sampleSize: 500
                    examples: [
                        {
                            focusNode: "https://example.org/coa/insurance#claim-00042"
                            shapeUri: "https://example.org/coa/insurance#Claims-claims_claimAmount"
                            message: "Value 125000.0 exceeds sh:maxInclusive 100000.0"
                        }
                    ]
                }
            ]
        }
    }
])
