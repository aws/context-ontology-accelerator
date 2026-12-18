// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { readFileSync } from "fs";

const HTTP_METHODS = ["get", "put", "post", "delete", "patch", "head"] as const;

/**
 * Reads an OpenAPI JSON file and replaces placeholder values.
 *
 * NOTE: Placeholders are replaced via string substitution. Do not pass
 * user-controlled values — placeholder values must be trusted constants.
 */
export function readOpenApiSpec(
  filePath: string,
  placeholders?: Record<string, string>,
): Record<string, any> {
  let content = readFileSync(filePath, "utf-8");
  if (placeholders) {
    for (const [key, value] of Object.entries(placeholders)) {
      content = content.replaceAll(`\${${key}}`, value);
    }
  }
  return JSON.parse(content);
}

/** OpenAPI keys whose values are user data, not spec structure. */
const DATA_VALUED_KEYS = new Set(["example", "default", "enum", "const"]);

/**
 * Removes every OpenAPI `examples` map from `spec`, mutating it.
 *
 * The spec is inlined into the CloudFormation template, which has a 1 MB limit.
 * `examples` (parameter, media-type and response examples generated from the
 * Smithy `@examples` traits) are documentation only: API Gateway neither
 * validates nor serves them. The generated spec files keep them. Schema-level
 * `example` values and `x-amazon-apigateway-*` extensions are kept.
 */
export function stripOpenApiExamples(
  spec: unknown,
  inPropertyMap = false,
): void {
  if (Array.isArray(spec)) {
    for (const item of spec) stripOpenApiExamples(item);
    return;
  }
  if (typeof spec !== "object" || spec === null) return;
  const record: Record<string, unknown> = { ...spec };
  for (const [key, value] of Object.entries(record)) {
    // Inside a schema's `properties` map the keys are field names, so a field
    // called "examples" is data, not the OpenAPI keyword.
    if (
      !inPropertyMap &&
      key === "examples" &&
      typeof value === "object" &&
      value !== null &&
      !Array.isArray(value)
    ) {
      Reflect.deleteProperty(spec, key);
      continue;
    }
    // Example, default and enum values are data; never edit inside them.
    if (!inPropertyMap && DATA_VALUED_KEYS.has(key)) continue;
    stripOpenApiExamples(value, !inPropertyMap && key === "properties");
  }
}

/**
 * Merges the `paths` of an overlay OpenAPI spec into `base`, mutating `base`.
 *
 * One REST API fronts two Smithy services, so their generated specs are
 * combined at synth time. The merge is per method, which lets each spec
 * contribute a different method on a shared path.
 *
 * A path+method defined by BOTH specs is a modelling error, not a conflict to
 * resolve silently. API Gateway takes one integration per path, so a plain
 * object spread would publish the losing operation's contract (its query
 * parameters and response schema) in front of the winning operation's handler —
 * an API whose documentation contradicts its behaviour, with a green build.
 * Fail `cdk synth` instead.
 *
 * Scoped to `paths` deliberately: `components.schemas` legitimately overlaps,
 * because shapes shared via `common.smithy` (e.g. `ValidationError`) are
 * emitted identically into both specs.
 */
export function mergeOpenApiPaths(
  base: Record<string, any>,
  overlay: Record<string, any>,
): Record<string, any> {
  base.paths = base.paths ?? {};

  for (const [apiPath, methods] of Object.entries<any>(overlay.paths ?? {})) {
    const existing = base.paths[apiPath];
    if (!existing) {
      base.paths[apiPath] = methods;
      continue;
    }

    const clashes = Object.keys(methods).filter((method) => method in existing);
    if (clashes.length > 0) {
      throw new Error(
        `OpenAPI merge conflict on "${apiPath}": [${clashes.join(", ")}] ` +
          `defined by both specs. A path+method resolves to a single API Gateway ` +
          `integration, so give the duplicate operation its own path or remove it ` +
          `from its service.`,
      );
    }

    base.paths[apiPath] = { ...existing, ...methods };
  }

  return base;
}

/**
 * Removes the operation and schema descriptions from `spec`, mutating it.
 *
 * Like the examples (see `stripOpenApiExamples`), descriptions only grow the
 * inlined spec: API Gateway uses them neither for routing nor for request
 * validation, and the generated `openapi.json` keeps them for the API
 * reference. Removed are an operation's `description` and the `description`
 * of every schema under `components.schemas`, including nested property,
 * item and composed schemas. A property that happens to be named
 * `description` is part of the contract and stays, and so do the response
 * descriptions, which OpenAPI requires.
 */
export function stripOpenApiDescriptions(
  spec: Record<string, unknown>,
): Record<string, unknown> {
  const isObject = (v: unknown): v is Record<string, unknown> =>
    typeof v === "object" && v !== null && !Array.isArray(v);
  const dropSchema = (schema: unknown): void => {
    if (!isObject(schema)) return;
    if (typeof schema.description === "string") delete schema.description;
    if (isObject(schema.properties)) {
      Object.values(schema.properties).forEach(dropSchema);
    }
    dropSchema(schema.items);
    dropSchema(schema.additionalProperties);
    dropSchema(schema.not);
    for (const key of ["allOf", "anyOf", "oneOf"]) {
      const composed = schema[key];
      if (Array.isArray(composed)) composed.forEach(dropSchema);
    }
  };
  const paths = isObject(spec.paths) ? spec.paths : {};
  for (const methods of Object.values(paths)) {
    if (!isObject(methods)) continue;
    for (const operation of Object.values(methods)) {
      if (isObject(operation) && typeof operation.description === "string") {
        delete operation.description;
      }
    }
  }
  const components = isObject(spec.components) ? spec.components : {};
  if (isObject(components.schemas)) {
    Object.values(components.schemas).forEach(dropSchema);
  }
  return spec;
}

/**
 * Drops the response `headers` of every Lambda proxy (`aws_proxy`) method,
 * in place, to keep the inlined spec inside the CloudFormation template limit.
 *
 * API Gateway passes a proxy method's response through as its Lambda wrote
 * it, headers included, so the headers such a method declares (the model's,
 * and the security headers `injectLambdaProxyIntegrations` adds) change
 * nothing a caller receives. A mock integration (the CORS `OPTIONS` methods,
 * `GET /health`) maps static values onto its declared method response
 * headers, and API Gateway refuses a mapping to a header that is not
 * declared, so those keep theirs, and so does a method without an
 * integration. The generated `openapi.json` keeps every header for the API
 * reference.
 */
export function stripProxyResponseHeaders(
  spec: Record<string, unknown>,
): Record<string, unknown> {
  const isObject = (v: unknown): v is Record<string, unknown> =>
    typeof v === "object" && v !== null && !Array.isArray(v);
  const paths = isObject(spec.paths) ? spec.paths : {};
  for (const methods of Object.values(paths)) {
    if (!isObject(methods)) continue;
    for (const operation of Object.values(methods)) {
      if (!isObject(operation)) continue;
      const integration = operation["x-amazon-apigateway-integration"];
      if (!isObject(integration) || integration.type !== "aws_proxy") continue;
      const responses = isObject(operation.responses)
        ? operation.responses
        : {};
      for (const response of Object.values(responses)) {
        if (isObject(response)) delete response.headers;
      }
    }
  }
  return spec;
}

/**
 * `headers` as API Gateway response parameters: each name under `prefix`
 * (`method.response.header.`, `gatewayresponse.header.`, or none where the
 * construct adds it), each value quoted as a static value.
 */
export function headerMappings(
  prefix: string,
  headers: Readonly<Record<string, string>>,
): Record<string, string> {
  return Object.fromEntries(
    Object.entries(headers).map(([name, value]) => [
      `${prefix}${name}`,
      `'${value}'`,
    ]),
  );
}

/**
 * Adds `parameters` to the definition's own DEFAULT_4XX and DEFAULT_5XX
 * gateway responses (`x-amazon-apigateway-gateway-responses`), in place,
 * keeping theirs (Smithy's CORS origin, the message template).
 *
 * Whenever a changed definition is put, its gateway responses take precedence
 * over the ones the stack puts on the API afterwards, which CloudFormation
 * does not put again unless they changed; carried in the definition, the
 * headers survive every definition change.
 */
export function addGatewayResponseParameters(
  spec: Record<string, unknown>,
  parameters: Readonly<Record<string, string>>,
): Record<string, unknown> {
  const isObject = (v: unknown): v is Record<string, unknown> =>
    typeof v === "object" && v !== null && !Array.isArray(v);
  const key = "x-amazon-apigateway-gateway-responses";
  const responses = isObject(spec[key]) ? spec[key] : (spec[key] = {});
  for (const type of ["DEFAULT_4XX", "DEFAULT_5XX"]) {
    const existing = responses[type];
    const response = isObject(existing) ? existing : (responses[type] = {});
    const current = isObject(response.responseParameters)
      ? response.responseParameters
      : {};
    response.responseParameters = { ...current, ...parameters };
  }
  return spec;
}

/**
 * Mapping of API path to the Lambda ARN(s) that handle it.
 *
 * - A string value routes all HTTP methods to that Lambda.
 * - An object value routes specific methods to different Lambdas,
 *   with an optional `_default` fallback for unmapped methods.
 *
 * @example
 * ```ts
 * {
 *   "/namespaces": {
 *     GET: listNamespacesFn.functionArn,
 *     _default: createNamespaceFn.functionArn,
 *   },
 *   "/namespaces/{namespaceId}": namespaceByIdFn.functionArn,
 * }
 * ```
 */
export type MethodLambdaMap = { _default?: string } & Partial<
  Record<Uppercase<(typeof HTTP_METHODS)[number]>, string>
>;
export type PathLambdaMap = Record<string, string | MethodLambdaMap>;

/**
 * Injects `x-amazon-apigateway-integration` on every operation,
 * using AWS_PROXY (Lambda proxy) integration with one Lambda per API path.
 */
export function injectLambdaProxyIntegrations(
  spec: Record<string, any>,
  opts: {
    pathLambdaMap: PathLambdaMap;
    region: string;
    invocationCredentials?: ReadonlyMap<string, string>;
  },
): Record<string, any> {
  const paths = spec.paths ?? {};

  for (const [apiPath, methods] of Object.entries<any>(paths)) {
    const mapping = opts.pathLambdaMap[apiPath];
    if (!mapping) {
      throw new Error(
        `No Lambda ARN mapped for path "${apiPath}". ` +
          `Mapped paths: [${Object.keys(opts.pathLambdaMap).join(", ")}]`,
      );
    }

    const isSimple = typeof mapping === "string";
    const defaultArn = isSimple ? mapping : mapping._default;

    for (const method of HTTP_METHODS) {
      const operation = methods[method];
      if (!operation) continue;

      const methodKey = method.toUpperCase() as Uppercase<typeof method>;
      const lambdaArn = isSimple
        ? mapping
        : ((mapping as MethodLambdaMap)[methodKey] ?? defaultArn);

      if (!lambdaArn) {
        throw new Error(
          `No Lambda ARN for ${method.toUpperCase()} ${apiPath}. ` +
            `Provide a method-specific or _default mapping.`,
        );
      }

      const uri = `arn:aws:apigateway:${opts.region}:lambda:path/2015-03-31/functions/${lambdaArn}/invocations`;

      addSecurityResponseHeaders(operation);

      const credentials = opts.invocationCredentials?.get(lambdaArn);
      operation["x-amazon-apigateway-integration"] = {
        ...(credentials && { credentials }),
        type: "aws_proxy",
        httpMethod: "POST",
        uri,
        passthroughBehavior: "when_no_match",
      };
    }
  }

  return spec;
}

/**
 * Replaces `Fn::Sub` placeholders in the authorizer config with actual values.
 */
export function fillAuthorizerParameters(
  spec: Record<string, any>,
  opts: {
    authorizerLambdaArn: string;
    authorizerRoleArn: string;
    region: string;
    /** Paths that should remain unauthenticated (e.g. "/health"). */
    unsecuredPaths?: string[];
  },
): Record<string, any> {
  const invokeUri = `arn:aws:apigateway:${opts.region}:lambda:path/2015-03-31/functions/${opts.authorizerLambdaArn}/invocations`;
  const unsecured = new Set(opts.unsecuredPaths ?? []);

  const schemes = spec.components?.securitySchemes ?? {};
  const schemeNames = Object.keys(schemes);
  for (const scheme of Object.values<any>(schemes)) {
    const authorizer = scheme["x-amazon-apigateway-authorizer"];
    if (!authorizer) continue;

    // API Gateway requires apiKey type for custom Lambda authorizers;
    // Smithy generates "http"/"Bearer" which APIGW doesn't recognise.
    scheme.type = "apiKey";
    scheme.name = "Authorization";
    scheme.in = "header";
    delete scheme.scheme;
    delete scheme.description;

    authorizer.authorizerUri = invokeUri;
    authorizer.authorizerCredentials = opts.authorizerRoleArn;
  }

  // API Gateway ignores top-level `security`; it must be set per-operation.
  if (schemeNames.length > 0) {
    const securityEntry = schemeNames.map((name) => ({ [name]: [] }));
    const paths = spec.paths ?? {};
    for (const [apiPath, methods] of Object.entries<any>(paths)) {
      for (const method of HTTP_METHODS) {
        const operation = methods[method];
        if (!operation) continue;
        if (unsecured.has(apiPath)) {
          operation.security = [];
        } else if (!operation.security) {
          operation.security = securityEntry;
        }
      }
    }
  }

  return spec;
}

// ── Internal helpers ──────────────────────────────────────────────────────────

function addSecurityResponseHeaders(operation: any): void {
  const responses = operation.responses ?? {};
  for (const response of Object.values<any>(responses)) {
    response.headers = {
      ...(response.headers ?? {}),
      "Strict-Transport-Security": { schema: { type: "string" } },
      "X-Content-Type-Options": { schema: { type: "string" } },
      "X-Frame-Options": { schema: { type: "string" } },
      "Cache-Control": { schema: { type: "string" } },
      "Referrer-Policy": { schema: { type: "string" } },
    };
  }
}
