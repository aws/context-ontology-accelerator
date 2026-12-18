// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { Paths } from "../../lib/paths";
import {
  addGatewayResponseParameters,
  headerMappings,
  injectLambdaProxyIntegrations,
  mergeOpenApiPaths,
  readOpenApiSpec,
  stripOpenApiDescriptions,
  stripOpenApiExamples,
  stripProxyResponseHeaders,
} from "../../lib/utils/api-utils";

describe("mergeOpenApiPaths", () => {
  it("throws when both specs define the same path and method", () => {
    // A plain spread would let the overlay win, publishing the overlay's
    // parameters and response schema in front of the base operation's integration.
    const base = {
      paths: {
        "/namespaces/{namespaceId}/metrics": {
          get: { operationId: "ListMetrics" },
        },
      },
    };
    const overlay = {
      paths: {
        "/namespaces/{namespaceId}/metrics": {
          get: { operationId: "ServeListMetrics" },
        },
      },
    };

    expect(() => mergeOpenApiPaths(base, overlay)).toThrow(
      /merge conflict on "\/namespaces\/\{namespaceId\}\/metrics": \[get\]/,
    );
  });

  it("merges different methods on a shared path", () => {
    const base = {
      paths: { "/things": { post: { operationId: "CreateThing" } } },
    };
    const overlay = {
      paths: { "/things": { get: { operationId: "ListThings" } } },
    };

    const merged = mergeOpenApiPaths(base, overlay);

    expect(Object.keys(merged.paths["/things"]).sort()).toEqual([
      "get",
      "post",
    ]);
    expect(merged.paths["/things"].post.operationId).toBe("CreateThing");
    expect(merged.paths["/things"].get.operationId).toBe("ListThings");
  });

  it("adds paths the base spec does not have", () => {
    const base = { paths: { "/a": { get: { operationId: "GetA" } } } };
    const overlay = { paths: { "/b": { get: { operationId: "GetB" } } } };

    const merged = mergeOpenApiPaths(base, overlay);

    expect(Object.keys(merged.paths).sort()).toEqual(["/a", "/b"]);
  });

  it("tolerates a base spec with no paths", () => {
    const base = {};
    const overlay = { paths: { "/a": { get: { operationId: "GetA" } } } };

    expect(mergeOpenApiPaths(base, overlay).paths["/a"].get.operationId).toBe(
      "GetA",
    );
  });
});

describe("stripOpenApiExamples", () => {
  it("drops parameter, media-type and response examples", () => {
    const spec = {
      paths: {
        "/x": {
          get: {
            parameters: [{ name: "id", examples: { a: { value: "1" } } }],
            responses: {
              "200": {
                content: {
                  "application/json": { examples: { b: { value: {} } } },
                },
              },
            },
          },
        },
      },
    };
    stripOpenApiExamples(spec);
    expect(JSON.stringify(spec)).not.toContain("examples");
    expect(spec.paths["/x"].get.parameters[0].name).toBe("id");
  });

  it("keeps a schema field named examples, schema example values and API Gateway extensions", () => {
    const spec = {
      components: {
        schemas: {
          Doc: {
            type: "object",
            example: { examples: { kept: true } },
            properties: { examples: { type: "array" } },
          },
        },
      },
      "x-amazon-apigateway-integration": { type: "aws_proxy" },
    };
    stripOpenApiExamples(spec);
    expect(spec.components.schemas.Doc.properties.examples).toEqual({
      type: "array",
    });
    expect(spec.components.schemas.Doc.example).toEqual({
      examples: { kept: true },
    });
    expect(spec["x-amazon-apigateway-integration"]).toEqual({
      type: "aws_proxy",
    });
  });

  it("drops parameter and media-type examples and keeps a schema property named examples", () => {
    const json = { "application/json": { schema: {}, examples: { a: {} } } };
    const spec = {
      paths: {
        "/things/{id}": {
          get: {
            parameters: [{ name: "id", examples: { a: {} } }],
            responses: { "200": { content: structuredClone(json) } },
          },
          post: { requestBody: { content: structuredClone(json) } },
        },
      },
      components: {
        schemas: {
          Thing: { properties: { examples: { type: "string" } } },
        },
      },
    };

    stripOpenApiExamples(spec);

    const get = spec.paths["/things/{id}"].get;
    expect(get.parameters[0]).toEqual({ name: "id" });
    expect(get.responses["200"].content).toEqual({
      "application/json": { schema: {} },
    });
    expect(spec.paths["/things/{id}"].post.requestBody.content).toEqual({
      "application/json": { schema: {} },
    });
    expect(spec.components.schemas.Thing.properties.examples).toEqual({
      type: "string",
    });
  });
});

describe("stripOpenApiDescriptions", () => {
  it("drops operation and schema descriptions and keeps a property named description and response descriptions", () => {
    const spec = {
      paths: {
        "/things": {
          get: {
            description: "List the things.",
            responses: { "200": { description: "ListThings 200 response" } },
          },
        },
      },
      components: {
        schemas: {
          Thing: {
            description: "A thing.",
            properties: {
              description: { type: "string", description: "Its text." },
              parts: {
                type: "array",
                description: "Its parts.",
                items: { description: "A part.", type: "string" },
              },
              owner: { allOf: [{ description: "The owner." }] },
            },
          },
        },
      },
    };

    stripOpenApiDescriptions(spec);

    expect(spec.paths["/things"].get).toEqual({
      responses: { "200": { description: "ListThings 200 response" } },
    });
    expect(spec.components.schemas.Thing).toEqual({
      properties: {
        description: { type: "string" },
        parts: { type: "array", items: { type: "string" } },
        owner: { allOf: [{}] },
      },
    });
  });
});

/** The parts of an inlined definition the stripProxyResponseHeaders tests read. */
interface InlinedOperation {
  responses?: Record<string, { headers?: Record<string, unknown> }>;
  "x-amazon-apigateway-integration"?: { type?: string };
}
interface InlinedSpec {
  paths: Record<string, Record<string, InlinedOperation>>;
}

describe("stripProxyResponseHeaders", () => {
  const proxy = {
    type: "aws_proxy",
    httpMethod: "POST",
    uri: "arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/fn/invocations",
  };
  const mock = {
    type: "mock",
    responses: {
      default: {
        statusCode: "200",
        responseParameters: {
          "method.response.header.Access-Control-Allow-Origin": "'*'",
        },
      },
    },
  };
  const header = { schema: { type: "string" } };

  it("drops the response headers of a Lambda proxy method and keeps a mock's and an unintegrated one's", () => {
    const spec = {
      paths: {
        "/things": {
          get: {
            responses: {
              "200": {
                description: "ListThings 200 response",
                headers: { "X-Frame-Options": header },
                content: { "application/json": { schema: { type: "object" } } },
              },
              "404": {
                description: "NotFound",
                headers: { "Cache-Control": header },
              },
            },
            "x-amazon-apigateway-integration": proxy,
          },
          options: {
            responses: {
              "200": {
                description: "Canned",
                headers: { "Access-Control-Allow-Origin": header },
              },
            },
            "x-amazon-apigateway-integration": mock,
          },
          put: {
            responses: {
              "200": {
                description: "Put",
                headers: { "X-Frame-Options": header },
              },
            },
          },
        },
      },
    };

    stripProxyResponseHeaders(spec);

    expect(spec.paths["/things"].get.responses).toEqual({
      "200": {
        description: "ListThings 200 response",
        content: { "application/json": { schema: { type: "object" } } },
      },
      "404": { description: "NotFound" },
    });
    expect(spec.paths["/things"].options.responses["200"].headers).toEqual({
      "Access-Control-Allow-Origin": header,
    });
    expect(spec.paths["/things"].put.responses["200"].headers).toEqual({
      "X-Frame-Options": header,
    });
  });

  it("keeps every integration and mock response of the generated control-plane definition, and only the proxy responses' headers go", () => {
    // The generated definition with the stack's proxy integrations and a mock
    // on GET /health. The stack test checks the full pipeline, the data layer
    // and the real /health mock included.
    const spec = readOpenApiSpec(Paths.controlPlaneOpenApiSpec, {
      CorsOrigin: "https://example.com",
    });
    const fn = "arn:aws:lambda:us-east-1:123456789012:function:fn";
    injectLambdaProxyIntegrations(spec, {
      pathLambdaMap: Object.fromEntries(
        Object.keys(spec.paths).map((path) => [path, fn]),
      ),
      region: "us-east-1",
    });
    spec.paths["/health"].get["x-amazon-apigateway-integration"] = mock;
    const before: InlinedSpec = JSON.parse(JSON.stringify(spec));

    stripProxyResponseHeaders(spec);

    const after: InlinedSpec = { paths: spec.paths };
    let proxies = 0;
    let mocks = 0;
    for (const [path, methods] of Object.entries(before.paths)) {
      for (const [method, operation] of Object.entries(methods)) {
        const stripped = after.paths[path][method];
        const integration = operation["x-amazon-apigateway-integration"];
        expect(stripped["x-amazon-apigateway-integration"]).toEqual(
          integration,
        );
        if (integration?.type === "aws_proxy") {
          proxies += 1;
          const headerless = Object.fromEntries(
            Object.entries(operation.responses ?? {}).map(
              ([code, { headers: _headers, ...response }]) => [code, response],
            ),
          );
          expect(stripped.responses ?? {}).toEqual(headerless);
        } else {
          mocks += 1;
          expect(stripped.responses).toEqual(operation.responses);
        }
      }
    }
    expect(proxies).toBeGreaterThan(100);
    expect(mocks).toBeGreaterThan(50);
  });
});

describe("headerMappings", () => {
  it("names each header under the prefix and quotes its value", () => {
    expect(
      headerMappings("method.response.header.", {
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
      }),
    ).toEqual({
      "method.response.header.X-Frame-Options": "'DENY'",
      "method.response.header.Cache-Control": "'no-store'",
    });
  });
});

describe("addGatewayResponseParameters", () => {
  it("adds the parameters to DEFAULT_4XX and DEFAULT_5XX and keeps theirs and the other responses", () => {
    const template = {
      "application/json": '{"message":$context.error.messageString}',
    };
    const spec = {
      "x-amazon-apigateway-gateway-responses": {
        DEFAULT_4XX: {
          responseTemplates: template,
          responseParameters: {
            "gatewayresponse.header.Access-Control-Allow-Origin": "'*'",
          },
        },
        THROTTLED: { statusCode: 429 },
      },
    };
    addGatewayResponseParameters(spec, {
      "gatewayresponse.header.X-Content-Type-Options": "'nosniff'",
    });
    expect(spec["x-amazon-apigateway-gateway-responses"]).toEqual({
      DEFAULT_4XX: {
        responseTemplates: template,
        responseParameters: {
          "gatewayresponse.header.Access-Control-Allow-Origin": "'*'",
          "gatewayresponse.header.X-Content-Type-Options": "'nosniff'",
        },
      },
      DEFAULT_5XX: {
        responseParameters: {
          "gatewayresponse.header.X-Content-Type-Options": "'nosniff'",
        },
      },
      THROTTLED: { statusCode: 429 },
    });
  });
});
