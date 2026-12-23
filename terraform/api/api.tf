# The REST API (SpecRestApi in api-stack.ts). Its definition is built here from the two
# Smithy-generated OpenAPI specs exactly as the stack builds it at synth time
# (infra/lib/utils/api-utils.ts): the ${CorsOrigin} substitution, the per-method path merge, one
# Lambda proxy integration per route, the security response headers (declared on the GET /health mock
# only: a Lambda proxy method declares no response headers), the GET /health mock and the
# authorizer parameters. The specs are generated, not committed: run `scripts/smithy-generate.sh`
# before `plan`.

locals {
  spec_dir     = "${path.module}/../../smithy-generated/openapi/openapi"
  spec_files   = { control_plane = "ControlPlaneService.openapi.json", data_layer = "DataLayerService.openapi.json" }
  spec_present = { for k, f in local.spec_files : k => fileexists("${local.spec_dir}/${f}") }
  # An empty spec stands in for a missing file, so `validate` (CI) passes without the generated
  # specs; the API's precondition fails `plan` until they are generated.
  empty_spec   = jsonencode({ openapi = "3.0.2", info = {}, paths = {}, components = {} })
  spec_missing = "No OpenAPI spec in smithy-generated/openapi/openapi: run `scripts/smithy-generate.sh` before plan."

  # readOpenApiSpec: string substitution of ${CorsOrigin} before parsing.
  specs = {
    for k, f in local.spec_files : k => jsondecode(replace(
      local.spec_present[k] ? file("${local.spec_dir}/${f}") : local.empty_spec,
      "$${CorsOrigin}", local.allowed_origin,
    ))
  }
  cp_spec = local.specs.control_plane
  dl_spec = local.specs.data_layer

  # mergeOpenApiPaths: per method; a path+method in both specs is an error.
  merged_paths = {
    for p in distinct(concat(keys(local.cp_spec.paths), keys(local.dl_spec.paths))) :
    p => merge(try(local.cp_spec.paths[p], {}), try(local.dl_spec.paths[p], {}))
  }
  merge_clashes = flatten([
    for p, methods in local.dl_spec.paths : [for m in keys(methods) : "${p} ${m}" if contains(keys(try(local.cp_spec.paths[p], {})), m)]
  ])

  # ── Route handlers (apiSsmPathHandlers in infra/lib/api-routes.ts) ──
  # API path -> the SSM parameter (under /<prefix>/) holding the ARN of the Lambda serving it.
  route_parameters = {
    # Namespace CRUD + status lifecycle (GET/PUT/DELETE + PATCH status)
    "/namespaces"                                                   = "namespace/api-fn-arn"
    "/namespaces/{namespaceId}"                                     = "namespace/api-fn-arn"
    "/namespaces/{namespaceId}/status"                              = "namespace/api-fn-arn"
    "/namespaces/{namespaceId}/sources"                             = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}"                  = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/rescan"           = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/stop"             = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/tables"           = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}" = "sources/api-fn-arn"
    # Resource-oriented review endpoints (replaces the bulk POST /review god endpoint)
    "/namespaces/{namespaceId}/sources/{sourceId}/approve"                   = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/reject"                    = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review"   = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata" = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys"     = "sources/api-fn-arn"
    # Re-scan: keep (decline) a table/column the re-scan flagged as removed
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keep"                          = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review"   = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata" = "sources/api-fn-arn"
    # Scan history: list a source's scan + steward-review events. Without an
    # entry here the route falls back to the not-implemented stub (501).
    "/namespaces/{namespaceId}/sources/{sourceId}/scan"            = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}"    = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/rescan-schedule" = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/event-rescan"    = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/{sourceId}/metadata"        = "sources/api-fn-arn"
    "/namespaces/{namespaceId}/sources/upload-urls"                = "sources/api-fn-arn"
    "/roles"                                                       = "namespace/platform-roles-api-fn-arn"
    "/namespaces/{namespaceId}/roles"                              = "namespace/roles-api-fn-arn"
    "/namespaces/{namespaceId}/roles/{roleId}"                     = "namespace/roles-api-fn-arn"
    "/namespaces/{namespaceId}/grants"                             = "namespace/grants-api-fn-arn"
    "/namespaces/{namespaceId}/grants/{grantId}"                   = "namespace/grants-api-fn-arn"
    "/principals/{principalId}/grants"                             = "namespace/grants-api-fn-arn"
    # Platform-scoped grants (cross-namespace roles: platform-admin/viewer)
    "/grants"           = "namespace/grants-api-fn-arn"
    "/grants/{grantId}" = "namespace/grants-api-fn-arn"
    # ── Metric service ──────────────────────────────────────────
    "/namespaces/{namespaceId}/metrics"                  = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/metrics/{name}"           = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/metrics/validate"         = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/bulk-delete-metrics"      = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/import-osi"               = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/import-osi/upload-url"    = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/import-jobs/{jobId}"      = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/export-osi"               = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/export-metrics"           = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/import-metrics"           = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/evaluate-metrics"         = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/evaluate-metrics/catalog" = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/evaluate-metrics/compile" = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/segments"                 = "metric/api-fn-arn"
    "/namespaces/{namespaceId}/segments/{segmentId}"     = "metric/api-fn-arn"
    # ── Ontology induction ────────────────────────────────────────
    "/namespaces/{namespaceId}/induce"                                                = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/induce/jobs"                                           = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/induce/jobs/{jobId}"                                   = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/induce/datasources/induced"                            = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals"                                             = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}"                                = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/accept"                         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/cancel"                         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints"              = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}" = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints"            = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate"                       = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}"          = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/repair-datatypes"               = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/upload-url"                     = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/update"                                      = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/reject"                                      = "ontology-engine/api-fn-arn"
    # ── Governance → Rules (standalone SHACL value + cross-field rules) ──
    "/namespaces/{namespaceId}/rules"                      = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/import"               = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/import/upload-url"    = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/import/jobs/{jobId}"  = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/infer"                = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/infer/jobs/{jobId}"   = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/dry-run"              = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/dry-run/jobs/{jobId}" = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/publish"              = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/draft"                = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/{ruleId}"             = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/rules/{ruleId}/turtle"      = "ontology-engine/api-fn-arn"
    # ── Ontology engine — graph, ontologies, embeddings, validation ─
    "/namespaces/{namespaceId}/ontology/foundational"                         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontology/foundational/{key}/load"              = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/graph/search"                                  = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/graph/ontology-overview"                       = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/graph/class"                                   = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/graph/object-property"                         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/graph/datatype-property"                       = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontologies"                                    = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontologies/{ontologyId}"                       = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/download"              = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontologies/upload-url"                         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/fetch"                 = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3"        = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-status/{jobId}" = "ontology-engine/api-fn-arn"
    # ── Ontology designer and ontology versions ─────────────────────
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio"                = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/graph"          = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/term"           = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/terms"          = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changes"        = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/undo"           = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/redo"           = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/history"        = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/rebase"         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/accept-preview" = "ontology-engine/api-fn-arn"
    # Ontology designer: the assistant chat and its change sets
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages"                         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/events"                           = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets"                       = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/preview" = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/apply"   = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/discard" = "ontology-engine/api-fn-arn"
    # Ontology designer checks, the query console and competency questions
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/checks"                       = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/queries"                      = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check" = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions"         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/studio/questions"                                           = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/studio/questions/{questionId}"                              = "ontology-engine/api-fn-arn"
    # Ontology versions and their deployments
    "/namespaces/{namespaceId}/ontology/versions"                   = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontology/versions/{version}"         = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontology/versions/{version}/deploy"  = "ontology-engine/api-fn-arn"
    "/namespaces/{namespaceId}/ontology/deployments/{deploymentId}" = "ontology-engine/api-fn-arn"
    # ── System health ──────────────────────────────────────────────
    "/system-health" = "ontology-engine/api-fn-arn"
    # ── Data Layer (Serve) — runtime query/retrieval ───────────────
    "/namespaces/{namespaceId}/query"          = "data-layer/api-fn-arn"
    "/namespaces/{namespaceId}/translate"      = "data-layer/api-fn-arn"
    "/namespaces/{namespaceId}/kb/search"      = "data-layer/api-fn-arn"
    "/namespaces/{namespaceId}/graph/traverse" = "data-layer/api-fn-arn"
    # DescribeSchema — data-layer proxies to the ontology-engine api-fn.
    "/namespaces/{namespaceId}/schema" = "data-layer/api-fn-arn"
    # RunSparqlQuery: the Ontology designer query console over the VKG.
    "/namespaces/{namespaceId}/sparql" = "data-layer/api-fn-arn"
  }

  data_layer_paths = [
    "/namespaces/{namespaceId}/query",
    "/namespaces/{namespaceId}/translate",
    "/namespaces/{namespaceId}/kb/search",
    "/namespaces/{namespaceId}/graph/traverse",
    "/namespaces/{namespaceId}/schema",
    # RunSparqlQuery: the Ontology designer query console over the VKG.
    "/namespaces/{namespaceId}/sparql",
  ]
  query_integration_paths = [
    "/namespaces/{namespaceId}/evaluate-metrics",
    "/namespaces/{namespaceId}/evaluate-metrics/compile",
  ]

  # withServe in infra/bin/app.ts, then the extraStubbedPaths it passes: the data-layer routes
  # without serve.
  with_serve    = var.playground || var.serve
  extra_stubbed = local.with_serve ? [] : local.data_layer_paths
  # INTENTIONALLY_STUBBED in api-stack.ts.
  intentionally_stubbed = ["/health", "/namespaces/{namespaceId}/ontologies/{ontologyId}/upload"]
  wired_routes          = { for p, param in local.route_parameters : p => param if !contains(local.extra_stubbed, p) }

  # The metric and data-layer stacks deploy after this one, so their functions are named, not read
  # from SSM, and invoked through an integration role: API Gateway binds a named Lambda before it
  # exists when it assumes a role (identityConsumerNames, prefixedLambdaArn).
  identity_consumers = { "metric/api-fn-arn" = "metric-api", "data-layer/api-fn-arn" = "data-layer-api" }
  handler_parameters = toset([for param in values(local.wired_routes) : param if !contains(keys(local.identity_consumers), param)])
  parameter_arns = merge(
    { for param in local.handler_parameters : param => data.aws_ssm_parameter.handler[param].insecure_value },
    { for param, fn in local.identity_consumers : param => "arn:${local.partition}:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-${fn}" },
  )
  identity_consumer_arns = distinct([for param in values(local.wired_routes) : local.parameter_arns[param] if contains(keys(local.identity_consumers), param)])
  integration_role_arn   = one(aws_iam_role.integration[*].arn)

  path_lambda_arn = {
    for p in keys(local.merged_paths) : p => contains(keys(local.wired_routes), p) ? local.parameter_arns[local.wired_routes[p]] : aws_lambda_function.not_implemented.arn
  }

  # The synth-time wiring checks of the stack.
  unexpected_stubs   = [for p in keys(local.merged_paths) : p if !contains(keys(local.wired_routes), p) && !contains(local.intentionally_stubbed, p) && !contains(local.extra_stubbed, p)]
  not_in_spec        = distinct([for p in concat(keys(local.wired_routes), local.extra_stubbed) : p if !contains(keys(local.merged_paths), p)])
  wired_but_stubbed  = [for p in keys(local.wired_routes) : p if contains(local.intentionally_stubbed, p)]
  health_get_present = can(local.merged_paths["/health"].get)

  # ── injectLambdaProxyIntegrations, the /health mock, fillAuthorizerParameters ──
  http_methods = ["get", "put", "post", "delete", "patch", "head"]
  # API_SECURITY_HEADERS (infra/lib/constants.ts): the security headers every answer of the API but a CORS preflight carries.
  # The Lambdas write them on their proxy answers; API Gateway's own answers get them here.
  security_header_values = {
    "Strict-Transport-Security" = "max-age=63072000; includeSubDomains; preload"
    "X-Content-Type-Options"    = "nosniff"
    "X-Frame-Options"           = "DENY"
    "Referrer-Policy"           = "strict-origin-when-cross-origin"
    "Cache-Control"             = "no-store"
  }
  security_headers = { for h in keys(local.security_header_values) : h => { schema = { type = "string" } } }
  lambda_integration = {
    for p, arn in local.path_lambda_arn : p => merge(
      { for k, v in { credentials = local.integration_role_arn } : k => v if contains(local.identity_consumer_arns, arn) },
      {
        type                = "aws_proxy"
        httpMethod          = "POST"
        uri                 = "arn:aws:apigateway:${var.aws_region}:lambda:path/2015-03-31/functions/${arn}/invocations"
        passthroughBehavior = "when_no_match"
      },
    )
  }
  # GET /health is answered by API Gateway itself; a mock has no Lambda to set the headers.
  health_mock = {
    type                = "mock"
    passthroughBehavior = "when_no_match"
    requestTemplates    = { "application/json" = "{\"statusCode\": 200}" }
    responses = {
      default = {
        statusCode = "200"
        responseParameters = merge(
          { "method.response.header.Access-Control-Allow-Origin" = "'${local.allowed_origin}'" },
          { for h, v in local.security_header_values : "method.response.header.${h}" => "'${v}'" },
        )
        responseTemplates = { "application/json" = "{\"status\":\"ok\"}" }
      }
    }
  }
  unsecured_paths = ["/health"]
  scheme_names    = keys(try(local.cp_spec.components.securitySchemes, {}))
  security_entry  = [for n in local.scheme_names : { (n) = [] }]

  # Conditional parts are merged in through one-element-or-empty lists, as HCL conditionals cannot
  # mix object types.

  # stripOpenApiExamples (api-utils.ts): the documentation-only `examples` maps go, which keeps the
  # inlined spec inside the CloudFormation template limit. The Smithy specs carry them on
  # parameters, request bodies and response contents only. stripOpenApiDescriptions (api-utils.ts)
  # also drops each operation's string `description`.
  no_examples = {
    for p, methods in local.merged_paths : p => {
      for m, op in methods : m => merge(concat(
        [{ for k, v in op : k => v if k != "description" || !can(tostring(v)) }],
        [for ps in [try(op.parameters, [])] : { parameters = [for prm in ps : { for k, v in prm : k => v if k != "examples" }] } if can(op.parameters)],
        [for b in [try(op.requestBody, {})] : { requestBody = merge(b, { content = { for mt, c in b.content : mt => { for k, v in c : k => v if k != "examples" } } }) } if can(op.requestBody.content)],
        [for rs in [try(op.responses, {})] : { responses = { for code, r in rs : code => merge(concat(
          [r],
          [for cs in [try(r.content, {})] : { content = { for mt, c in cs : mt => { for k, v in c : k => v if k != "examples" } } } if can(r.content)],
        )...) } } if can(op.responses)],
      )...)
    }
  }

  # stripOpenApiDescriptions (api-utils.ts): the string `description` of every components schema
  # goes, nested property, items, additionalProperties, not and allOf/anyOf/oneOf schemas
  # included. A property named `description` stays, and so do the response, parameter and info
  # descriptions. HCL has no recursion: sd_nodes_N holds every schema N steps deep keyed by its
  # path, sd_kept_N rebuilds them from the deepest level up, and the API's precondition fails plan
  # on a spec nested deeper than the levels unrolled here.
  sd_single   = ["items", "additionalProperties", "not"]
  sd_composed = ["allOf", "anyOf", "oneOf"]
  sd_nodes_0  = merge(try(local.cp_spec.components.schemas, {}), try(local.dl_spec.components.schemas, {}))
  sd_nodes_1 = merge([for p, s in local.sd_nodes_0 : merge(
    { for n, c in try(s.properties, {}) : "${p}/properties/${n}" => c if can(keys(c)) },
    { for k in local.sd_single : "${p}/${k}" => s[k] if can(keys(s[k])) },
    merge([for k in local.sd_composed : { for i, c in try(s[k], []) : "${p}/${k}/${i}" => c if can(keys(c)) }]...),
  )]...)
  sd_nodes_2 = merge([for p, s in local.sd_nodes_1 : merge(
    { for n, c in try(s.properties, {}) : "${p}/properties/${n}" => c if can(keys(c)) },
    { for k in local.sd_single : "${p}/${k}" => s[k] if can(keys(s[k])) },
    merge([for k in local.sd_composed : { for i, c in try(s[k], []) : "${p}/${k}/${i}" => c if can(keys(c)) }]...),
  )]...)
  sd_nodes_3 = merge([for p, s in local.sd_nodes_2 : merge(
    { for n, c in try(s.properties, {}) : "${p}/properties/${n}" => c if can(keys(c)) },
    { for k in local.sd_single : "${p}/${k}" => s[k] if can(keys(s[k])) },
    merge([for k in local.sd_composed : { for i, c in try(s[k], []) : "${p}/${k}/${i}" => c if can(keys(c)) }]...),
  )]...)
  sd_nodes_4 = merge([for p, s in local.sd_nodes_3 : merge(
    { for n, c in try(s.properties, {}) : "${p}/properties/${n}" => c if can(keys(c)) },
    { for k in local.sd_single : "${p}/${k}" => s[k] if can(keys(s[k])) },
    merge([for k in local.sd_composed : { for i, c in try(s[k], []) : "${p}/${k}/${i}" => c if can(keys(c)) }]...),
  )]...)
  sd_nodes_5 = merge([for p, s in local.sd_nodes_4 : merge(
    { for n, c in try(s.properties, {}) : "${p}/properties/${n}" => c if can(keys(c)) },
    { for k in local.sd_single : "${p}/${k}" => s[k] if can(keys(s[k])) },
    merge([for k in local.sd_composed : { for i, c in try(s[k], []) : "${p}/${k}/${i}" => c if can(keys(c)) }]...),
  )]...)
  sd_kept_4 = { for p, s in local.sd_nodes_4 : p => { for k, v in s : k => v if k != "description" || !can(tostring(v)) } }
  sd_kept_3 = { for p, s in local.sd_nodes_3 : p => merge(
    { for k, v in s : k => v if k != "description" || !can(tostring(v)) },
    { for k, v in s : k => { for n, c in v : n => try(local.sd_kept_4["${p}/properties/${n}"], c) } if k == "properties" && can(keys(v)) },
    { for k, v in s : k => local.sd_kept_4["${p}/${k}"] if contains(local.sd_single, k) && can(keys(v)) },
    { for k, v in s : k => [for i, c in v : try(local.sd_kept_4["${p}/${k}/${i}"], c)] if contains(local.sd_composed, k) && can(concat(v, [])) },
  ) }
  sd_kept_2 = { for p, s in local.sd_nodes_2 : p => merge(
    { for k, v in s : k => v if k != "description" || !can(tostring(v)) },
    { for k, v in s : k => { for n, c in v : n => try(local.sd_kept_3["${p}/properties/${n}"], c) } if k == "properties" && can(keys(v)) },
    { for k, v in s : k => local.sd_kept_3["${p}/${k}"] if contains(local.sd_single, k) && can(keys(v)) },
    { for k, v in s : k => [for i, c in v : try(local.sd_kept_3["${p}/${k}/${i}"], c)] if contains(local.sd_composed, k) && can(concat(v, [])) },
  ) }
  sd_kept_1 = { for p, s in local.sd_nodes_1 : p => merge(
    { for k, v in s : k => v if k != "description" || !can(tostring(v)) },
    { for k, v in s : k => { for n, c in v : n => try(local.sd_kept_2["${p}/properties/${n}"], c) } if k == "properties" && can(keys(v)) },
    { for k, v in s : k => local.sd_kept_2["${p}/${k}"] if contains(local.sd_single, k) && can(keys(v)) },
    { for k, v in s : k => [for i, c in v : try(local.sd_kept_2["${p}/${k}/${i}"], c)] if contains(local.sd_composed, k) && can(concat(v, [])) },
  ) }
  sd_kept_0 = { for p, s in local.sd_nodes_0 : p => merge(
    { for k, v in s : k => v if k != "description" || !can(tostring(v)) },
    { for k, v in s : k => { for n, c in v : n => try(local.sd_kept_1["${p}/properties/${n}"], c) } if k == "properties" && can(keys(v)) },
    { for k, v in s : k => local.sd_kept_1["${p}/${k}"] if contains(local.sd_single, k) && can(keys(v)) },
    { for k, v in s : k => [for i, c in v : try(local.sd_kept_1["${p}/${k}/${i}"], c)] if contains(local.sd_composed, k) && can(concat(v, [])) },
  ) }

  api_paths = {
    for p, methods in local.no_examples : p => merge(methods, {
      for m, op in methods : m => merge(concat(
        [op],
        # stripProxyResponseHeaders (api-utils.ts): a Lambda proxy method's response goes out as its Lambda
        # wrote it, so it declares no headers; the /health mock maps static values onto its declared ones.
        [for rs in [try(op.responses, {})] : { responses = { for code, r in rs : code => merge(concat(
          [{ for k, v in r : k => v if k != "headers" }],
          [for h in [merge(try(r.headers, {}), local.security_headers)] : { headers = h } if p == "/health" && m == "get"],
        )...) } } if can(op.responses)],
        [{ "x-amazon-apigateway-integration" = merge(local.lambda_integration[p], {
          for k, v in { timeoutInMillis = var.query_integration_timeout_s * 1000 } : k => v
          if m == "post" && contains(local.query_integration_paths, p) && var.query_integration_timeout_s > 29
        }) }],
        [for i in [local.health_mock] : { "x-amazon-apigateway-integration" = i } if p == "/health" && m == "get"],
        [for s in [local.security_entry] : { security = try(op.security, s) } if length(local.scheme_names) > 0 && !contains(local.unsecured_paths, p)],
        [for s in [[]] : { security = s } if length(local.scheme_names) > 0 && contains(local.unsecured_paths, p)],
        )...
      ) if contains(local.http_methods, m)
    })
  }

  authorizer_uri = "arn:aws:apigateway:${var.aws_region}:lambda:path/2015-03-31/functions/${aws_lambda_function.authorizer.arn}/invocations"
  security_schemes = {
    for n, s in try(local.cp_spec.components.securitySchemes, {}) : n => merge(concat(
      [for x in [s] : x if !can(x["x-amazon-apigateway-authorizer"])],
      [for x in [s] : merge(
        { for k, v in x : k => v if !contains(["scheme", "description"], k) },
        {
          type = "apiKey"
          name = "Authorization"
          in   = "header"
          "x-amazon-apigateway-authorizer" = merge(x["x-amazon-apigateway-authorizer"], {
            authorizerUri         = local.authorizer_uri
            authorizerCredentials = aws_iam_role.authorizer_invoke.arn
          })
        },
      ) if can(x["x-amazon-apigateway-authorizer"])],
    )...)
  }

  # addGatewayResponseParameters (api-utils.ts): the definition's own DEFAULT_4XX and DEFAULT_5XX take precedence
  # over the gateway responses below whenever a changed definition is put, so they carry the security headers too.
  definition_gateway_responses = merge(
    try(local.cp_spec["x-amazon-apigateway-gateway-responses"], {}),
    { for t in ["DEFAULT_4XX", "DEFAULT_5XX"] : t => merge(
      try(local.cp_spec["x-amazon-apigateway-gateway-responses"][t], {}),
      { responseParameters = merge(
        try(local.cp_spec["x-amazon-apigateway-gateway-responses"][t].responseParameters, {}),
        { for h, v in local.security_header_values : "gatewayresponse.header.${h}" => "'${v}'" },
      ) },
    ) },
  )

  api_body = merge(local.cp_spec, {
    info                                    = merge(local.cp_spec.info, { description = "Context Ontology Accelerator REST API — namespace, ingestion, and query management." })
    paths                                   = local.api_paths
    "x-amazon-apigateway-gateway-responses" = local.definition_gateway_responses
    components = merge(local.cp_spec.components, {
      schemas         = local.sd_kept_0
      securitySchemes = local.security_schemes
    })
  })

  # ── Per-operation throttling (EXPENSIVE_API_OPERATIONS in infra/lib/constants.ts) ──
  # Only routes the served spec defines get a method setting.
  expensive_operations = [
    { method = "POST", path = "/namespaces/{namespaceId}/induce" },
    { method = "POST", path = "/namespaces/{namespaceId}/sources/{sourceId}/rescan" },
    { method = "POST", path = "/namespaces/{namespaceId}/sources/{sourceId}/stop" },
    { method = "POST", path = "/namespaces/{namespaceId}/import-osi" },
    { method = "POST", path = "/namespaces/{namespaceId}/import-metrics" },
    { method = "GET", path = "/namespaces/{namespaceId}/export-metrics" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/validate" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/accept" },
    { method = "POST", path = "/namespaces/{namespaceId}/ontology/versions/{version}/deploy" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/queries" },
    { method = "POST", path = "/namespaces/{namespaceId}/sparql" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check" },
    { method = "POST", path = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions" },
    { method = "POST", path = "/namespaces/{namespaceId}/evaluate-metrics" },
  ]
  expensive_method_settings = {
    for op in local.expensive_operations : "${op.path}/${op.method}" => op if contains(keys(try(local.merged_paths[op.path], {})), lower(op.method))
  }

  api_name   = "${local.name_prefix}-api"
  stage_name = "prod" # the SpecRestApi deployOptions default

  # REGIONAL custom domain, TLS 1.2, execute-api endpoint off: all five custom-domain keys set.
  custom_domain = var.api_domain != "" && var.api_cert_arn != ""

  # The DEFAULT_4XX and DEFAULT_5XX the stack puts with addGatewayResponse, which prefixes each name with
  # `gatewayresponse.header.`: the CORS origin, the error type header a browser may read and the security
  # headers.
  gateway_response_parameters = merge(
    {
      "gatewayresponse.header.Access-Control-Allow-Origin"   = "'${local.allowed_origin}'"
      "gatewayresponse.header.Access-Control-Expose-Headers" = "'x-amzn-ErrorType'"
    },
    { for h, v in local.security_header_values : "gatewayresponse.header.${h}" => "'${v}'" },
  )
}

# The route handlers' ARNs, at the parameters the namespace, sources and ontology roots write
# (CfnDynamicReference to SSM in the CDK, resolved at deploy).
data "aws_ssm_parameter" "handler" {
  for_each = local.handler_parameters
  name     = "${local.ssm_prefix}/${each.key}"
}

# ── IAM roles API Gateway assumes ───────────────────────────────────

# AuthorizerRole: API Gateway invokes the authorizer with it.
resource "aws_iam_role" "authorizer_invoke" {
  name               = "${local.name_prefix}-apigw-authorizer-role"
  assume_role_policy = local.apigateway_assume_role
}

resource "aws_iam_role_policy" "authorizer_invoke" {
  name = "InvokeAuthorizer"
  role = aws_iam_role.authorizer_invoke.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "lambda:InvokeFunction", Effect = "Allow", Resource = aws_lambda_function.authorizer.arn }]
  })
}

# MetricGrantIntegrationRole: the integration credentials of the metric and data-layer routes.
resource "aws_iam_role" "integration" {
  count              = length(local.identity_consumer_arns) > 0 ? 1 : 0
  name_prefix        = substr("${local.stack_name}-MetricGrantIntegrationRole", 0, 38)
  assume_role_policy = local.apigateway_assume_role
}

resource "aws_iam_role_policy" "integration" {
  count = length(aws_iam_role.integration)
  name  = "InvokeHandlers"
  role  = aws_iam_role.integration[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    # A single ARN is a string in the template, a list otherwise; IAM reads both the same.
    Statement = [{ Action = "lambda:InvokeFunction", Effect = "Allow", Resource = local.identity_consumer_arns }]
  })
}

# cloudWatchRole: the region's account-wide API Gateway logging role (retained by the CDK).
resource "aws_iam_role" "cloudwatch" {
  count              = var.api_gateway_cloudwatch_role ? 1 : 0
  name_prefix        = substr("${local.stack_name}-RestApiCloudWatchRole", 0, 38)
  assume_role_policy = local.apigateway_assume_role
}

resource "aws_iam_role_policy_attachment" "cloudwatch" {
  count      = length(aws_iam_role.cloudwatch)
  role       = aws_iam_role.cloudwatch[0].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs"
}

resource "aws_api_gateway_account" "this" {
  count               = length(aws_iam_role.cloudwatch)
  cloudwatch_role_arn = aws_iam_role.cloudwatch[0].arn
  depends_on          = [aws_api_gateway_rest_api.this, aws_iam_role_policy_attachment.cloudwatch]
}

# ── The REST API, its deployment and stage ──────────────────────────

resource "aws_cloudwatch_log_group" "access_logs" {
  name              = "${local.name_prefix}-api-access-logs"
  retention_in_days = 30
}

resource "aws_api_gateway_rest_api" "this" {
  name                         = local.api_name
  body                         = jsonencode(local.api_body)
  disable_execute_api_endpoint = local.custom_domain
  # Private mode (#1769): the resource policy is aws_api_gateway_rest_api_policy.private (private.tf).

  endpoint_configuration {
    types            = [local.private_mode ? "PRIVATE" : upper(var.api_endpoint_type)]
    vpc_endpoint_ids = local.private_mode ? [local.private_vpce_id] : null
  }

  lifecycle {
    precondition {
      condition     = alltrue(values(local.spec_present))
      error_message = local.spec_missing
    }
    precondition {
      condition     = !(local.private_mode && local.custom_domain)
      error_message = "A private API (deployment_mode=private) cannot have a custom domain; the internal ALB is the only front door."
    }
    precondition {
      condition     = length(local.merge_clashes) == 0
      error_message = "OpenAPI merge conflict: ${join(", ", local.merge_clashes)} defined by both specs. A path+method resolves to a single API Gateway integration."
    }
    precondition {
      condition     = local.health_get_present
      error_message = "GET /health is missing from the merged API spec, so the health mock cannot be attached."
    }
    precondition {
      condition     = length(local.not_in_spec) == 0
      error_message = "API handler or stub paths are not in the OpenAPI spec: ${join(", ", local.not_in_spec)}. Regenerate smithy-generated/ (scripts/smithy-generate.sh) or drop the entry."
    }
    precondition {
      condition     = length(local.unexpected_stubs) == 0
      error_message = "API paths would fall through to the 501 stub: ${join(", ", local.unexpected_stubs)}. Add a route_parameters entry here (and in infra/lib/api-routes.ts), or list the path in INTENTIONALLY_STUBBED."
    }
    precondition {
      condition     = length(local.wired_but_stubbed) == 0
      error_message = "API paths are wired to a handler but still listed in INTENTIONALLY_STUBBED: ${join(", ", local.wired_but_stubbed)}."
    }
    precondition {
      condition     = length(local.sd_nodes_5) == 0
      error_message = "OpenAPI schemas nest deeper than the description strip unrolls (sd_nodes_N): ${join(", ", keys(local.sd_nodes_5))}. Add a level."
    }
  }
}

# addGatewayResponse DEFAULT_4XX and DEFAULT_5XX. Putting the definition (overwrite mode) resets the
# gateway responses to the definition's own (definition_gateway_responses), which carry the same CORS
# origin, security headers and template as these. So a definition change leaves them as this state
# has them, and they are not recreated: a replacement would be create-before-destroy, as the
# deployment that depends on them is, and deleting the deposed response would reset the new one to
# API Gateway's defaults.
resource "aws_api_gateway_gateway_response" "default" {
  for_each            = toset(["DEFAULT_4XX", "DEFAULT_5XX"])
  rest_api_id         = aws_api_gateway_rest_api.this.id
  response_type       = each.key
  response_parameters = local.gateway_response_parameters
  # The template API Gateway gives a response put without one (the CDK sets none); declared so the
  # plan does not try to remove it every time.
  response_templates = { "application/json" = "{\"message\":$context.error.messageString}" }

  # The web root puts its site-origin CORS headers on these responses (UpdateApiCors4XX/5XX in
  # web-stack.ts); applying api again must not undo them. A definition change resets them to the
  # definition's own, and the deployment id published below makes the web root patch them again.
  lifecycle {
    ignore_changes = [response_parameters]
  }
}

# The CDK names the Deployment by a hash of the API definition, so a changed definition gets a new
# deployment and the stage moves to it; the trigger does the same, and an unchanged definition
# plans nothing.
locals {
  # API Gateway applies a changed resource policy only on the next deployment. Private mode adds
  # the policy and the bound endpoint, so a replaced execute-api endpoint redeploys; public
  # mode's list, and so its hash, is unchanged.
  redeployment_inputs = concat(
    [aws_api_gateway_rest_api.this.body, local.gateway_response_parameters],
    # The policy as written, not the resource's attribute: the provider rewrites that on create,
    # which would change the trigger between plan and apply.
    local.private_mode ? [jsonencode(local.private_api_policy), local.private_vpce_id] : [],
  )
}

resource "aws_api_gateway_deployment" "this" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  description = "Context Ontology Accelerator REST API"

  triggers = {
    redeployment = sha1(jsonencode(local.redeployment_inputs))
  }

  lifecycle {
    create_before_destroy = true
  }

  # A PRIVATE API cannot be deployed before it has a resource policy.
  depends_on = [aws_api_gateway_gateway_response.default, aws_api_gateway_rest_api_policy.private]
}

resource "aws_api_gateway_stage" "this" {
  rest_api_id          = aws_api_gateway_rest_api.this.id
  deployment_id        = aws_api_gateway_deployment.this.id
  stage_name           = local.stage_name
  xray_tracing_enabled = true

  # The custom access-log format: logs the authorizer-resolved caller ($context.authorizer.principalId).
  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.access_logs.arn
    # Private mode adds vpceId, so the public format is unchanged.
    format = local.private_mode ? "{\"requestId\":\"$context.requestId\",\"ip\":\"$context.identity.sourceIp\",\"requestTime\":\"$context.requestTime\",\"httpMethod\":\"$context.httpMethod\",\"resourcePath\":\"$context.resourcePath\",\"status\":\"$context.status\",\"protocol\":\"$context.protocol\",\"responseLength\":\"$context.responseLength\",\"principalId\":\"$context.authorizer.principalId\",\"caller\":\"$context.identity.caller\",\"user\":\"$context.identity.user\",\"vpceId\":\"$context.identity.vpceId\"}" : "{\"requestId\":\"$context.requestId\",\"ip\":\"$context.identity.sourceIp\",\"requestTime\":\"$context.requestTime\",\"httpMethod\":\"$context.httpMethod\",\"resourcePath\":\"$context.resourcePath\",\"status\":\"$context.status\",\"protocol\":\"$context.protocol\",\"responseLength\":\"$context.responseLength\",\"principalId\":\"$context.authorizer.principalId\",\"caller\":\"$context.identity.caller\",\"user\":\"$context.identity.user\"}"
  }

  # The web root's CORS patch deploys the stage again (RedeployApi in web-stack.ts), so the stage
  # then runs a deployment this root does not own; moving it back would drop the patched gateway
  # responses. The stage follows this root's deployment only when that changes (below), as the
  # CDK's stage follows its Deployment only when the definition hash changes.
  lifecycle {
    ignore_changes = [deployment_id]
  }

  depends_on = [aws_api_gateway_account.this]
}

# Moves the stage to a new deployment of this root (a changed definition), before the old deployment
# is deleted. A stage already on a newer deployment (the web root's redeploy, when this resource is
# first added to an existing root) is left there. Needs the AWS CLI on the apply host with the same
# credentials, as the web root's patches.
resource "terraform_data" "stage_deployment" {
  triggers_replace = aws_api_gateway_deployment.this.id

  provisioner "local-exec" {
    command = <<-EOT
      created() { aws apigateway get-deployment --region "$REGION" --rest-api-id "$API" --deployment-id "$1" --query createdDate --output text; }
      cur=$(aws apigateway get-stage --region "$REGION" --rest-api-id "$API" --stage-name "$STAGE" --query deploymentId --output text) || exit 1
      [ "$cur" = "$DEPLOYMENT" ] && exit 0
      [ "$(printf '%s\n%s\n' "$(created "$cur")" "$(created "$DEPLOYMENT")" | sort | tail -n 1)" = "$(created "$DEPLOYMENT")" ] || exit 0
      aws apigateway update-stage --region "$REGION" --rest-api-id "$API" --stage-name "$STAGE" --patch-operations "op=replace,path=/deploymentId,value=$DEPLOYMENT" > /dev/null
    EOT
    environment = {
      REGION     = var.aws_region
      API        = aws_api_gateway_rest_api.this.id
      STAGE      = aws_api_gateway_stage.this.stage_name
      DEPLOYMENT = aws_api_gateway_deployment.this.id
    }
  }
}

# The stage-wide default (the wildcard MethodSetting): INFO logging, payload logging only in dev,
# DEFAULT_THROTTLE_RATE_LIMIT / DEFAULT_THROTTLE_BURST_LIMIT.
resource "aws_api_gateway_method_settings" "all" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  stage_name  = aws_api_gateway_stage.this.stage_name
  method_path = "*/*"

  settings {
    logging_level          = "INFO"
    data_trace_enabled     = var.env == "dev"
    throttling_rate_limit  = 50
    throttling_burst_limit = 100
  }

  # After the per-operation overrides: API Gateway seeds a new override from the wildcard setting,
  # and the provider does not send a false data_trace_enabled on create, so an override created
  # after this one would keep INFO logging and (in dev) payload logging, unlike the CDK's.
  depends_on = [aws_api_gateway_method_settings.expensive]
}

# DEFAULT_EXPENSIVE_THROTTLE_RATE_LIMIT / _BURST_LIMIT on each expensive operation.
resource "aws_api_gateway_method_settings" "expensive" {
  for_each    = local.expensive_method_settings
  rest_api_id = aws_api_gateway_rest_api.this.id
  stage_name  = aws_api_gateway_stage.this.stage_name
  # The resource path with every `/` escaped as `~1`, as the stage keys it (the CDK's
  # MethodSetting ResourcePath): an unescaped nested path is stored as given and matches no method.
  method_path = "${replace(each.value.path, "/", "~1")}/${each.value.method}"

  settings {
    data_trace_enabled     = false
    throttling_rate_limit  = 5
    throttling_burst_limit = 10
  }
}

# ── Invoke permissions: one per distinct Lambda, except the role-invoked identity consumers ──
# CfnPermission in this stack, so the permission lives here even for another stack's function.
resource "aws_lambda_permission" "api" {
  for_each = merge(
    { stub = aws_lambda_function.not_implemented.arn },
    { for param in local.handler_parameters : param => local.parameter_arns[param] },
  )
  action        = "lambda:InvokeFunction"
  function_name = each.value
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.this.execution_arn}/*/*/*"
}

# ── Custom domain and its Route53 alias ─────────────────────────────

resource "aws_api_gateway_domain_name" "api" {
  count                    = local.custom_domain ? 1 : 0
  domain_name              = var.api_domain
  regional_certificate_arn = var.api_cert_arn
  security_policy          = "TLS_1_2"

  endpoint_configuration {
    types = ["REGIONAL"]
  }
}

resource "aws_api_gateway_base_path_mapping" "api" {
  count       = local.custom_domain ? 1 : 0
  api_id      = aws_api_gateway_rest_api.this.id
  stage_name  = aws_api_gateway_stage.this.stage_name
  domain_name = aws_api_gateway_domain_name.api[0].domain_name
}

resource "aws_route53_record" "api_alias" {
  count   = local.custom_domain && var.hosted_zone_id != "" ? 1 : 0
  zone_id = var.hosted_zone_id
  name    = "${var.api_domain}."
  type    = "A"

  alias {
    name                   = aws_api_gateway_domain_name.api[0].regional_domain_name
    zone_id                = aws_api_gateway_domain_name.api[0].regional_zone_id
    evaluate_target_health = false
  }
}

# ── WAF: the given REGIONAL WebACL, else the stack's own ────────────

locals {
  waf_name = "${local.name_prefix}-api-waf"
  # The template's rules, as JSON: rule_json keeps ExcludedRules on the managed rule group, which
  # the aws provider's rule blocks no longer take.
  waf_rules = concat([
    {
      # Block query strings over 4096 bytes except on the paginated /tables paths (DataZone tokens).
      Name     = "SizeRestrictions-QueryString-ExceptPaginatedTables"
      Priority = 0
      Action   = { Block = {} }
      Statement = {
        AndStatement = {
          Statements = [
            { SizeConstraintStatement = { ComparisonOperator = "GT", FieldToMatch = { QueryString = {} }, Size = 4096, TextTransformations = [{ Priority = 0, Type = "NONE" }] } },
            { NotStatement = { Statement = { ByteMatchStatement = { FieldToMatch = { UriPath = {} }, PositionalConstraint = "CONTAINS", SearchString = "/tables", TextTransformations = [{ Priority = 0, Type = "LOWERCASE" }] } } } },
          ]
        }
      }
      VisibilityConfig = { CloudWatchMetricsEnabled = true, MetricName = "${local.waf_name}-size-qs-custom", SampledRequestsEnabled = true }
    },
    {
      Name           = "AWS-AWSManagedRulesCommonRuleSet"
      Priority       = 1
      OverrideAction = { None = {} }
      Statement = {
        ManagedRuleGroupStatement = { ExcludedRules = [{ Name = "SizeRestrictions_QUERYSTRING" }], Name = "AWSManagedRulesCommonRuleSet", VendorName = "AWS" }
      }
      VisibilityConfig = { CloudWatchMetricsEnabled = true, MetricName = "${local.waf_name}-common-rule-set", SampledRequestsEnabled = true }
    },
    ],
    # DEFAULT_WAF_RATE_LIMIT_PER_5MIN per source IP. Not in private mode: every request comes from
    # the internal ALB, and X-Forwarded-For's first entry is client controlled; the ALB's WAF limits
    # each real source IP (api-stack.ts). A filtered for-expression keeps the public rules unchanged.
    [for r in [{
      Name             = "RateLimitPerIp"
      Priority         = 2
      Action           = { Block = {} }
      Statement        = { RateBasedStatement = { AggregateKeyType = "IP", Limit = 2000 } }
      VisibilityConfig = { CloudWatchMetricsEnabled = true, MetricName = "${local.waf_name}-rate-limit-per-ip", SampledRequestsEnabled = true }
    }] : r if !local.private_mode],
  )
}

# The CDK leaves the name to CloudFormation (no collision while a prior WebACL is replaced); the
# aws provider needs one, so it gets a generated suffix.
resource "aws_wafv2_web_acl" "api" {
  count       = var.api_web_acl_id == "" ? 1 : 0
  name_prefix = "${local.waf_name}-"
  scope       = "REGIONAL"
  rule_json   = jsonencode(local.waf_rules)

  default_action {
    allow {}
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = local.waf_name
    sampled_requests_enabled   = true
  }
}

resource "aws_wafv2_web_acl_association" "api" {
  resource_arn = aws_api_gateway_stage.this.arn
  web_acl_arn  = var.api_web_acl_id != "" ? var.api_web_acl_id : aws_wafv2_web_acl.api[0].arn
}
