// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import type { Construct } from "constructs";
import {
  ApiStack,
  INTENTIONALLY_STUBBED,
} from "../../lib/stacks/services/api-stack";
import { apiSsmPathHandlers, DATA_LAYER_PATHS } from "../../lib/api-routes";
import { existsSync, readFileSync } from "node:fs";
import {
  API_SECURITY_HEADERS,
  DEFAULT_RESOURCE_PREFIX,
  DEFAULT_ENV,
} from "../../lib/constants";
import { Paths, fromRoot } from "../../lib/paths";
import { readOpenApiSpec } from "../../lib/utils/api-utils";

// Avoid running pip install / hashing the monorepo root during synth.
jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  "aws:cdk:bundling-stacks": [],
};

/**
 * Stub table for ApiStack props. Streams are ON for every table, not just the
 * two that need them: ApiStack attaches a DynamoEventSource to the Roles and
 * ResourceRoleMappings tables, and DynamoEventSource fails synth outright on a
 * stream-less table. Keeping this in ONE place means a new `describe` block
 * can't reintroduce that failure by declaring its own stream-less helper.
 */
const mkTestTable = (scope: Construct, id: string) =>
  new dynamodb.Table(scope, id, {
    partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    stream: dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
  });

/** The network-stack security groups ApiStack's VPC Lambdas require. */
const mkTestSgs = (scope: Construct, vpc: ec2.IVpc) => ({
  lambdaSecurityGroup: new ec2.SecurityGroup(scope, "LambdaSG", { vpc }),
  authorizerSecurityGroup: new ec2.SecurityGroup(scope, "AuthorizerSG", {
    vpc,
  }),
});

describe("ApiStack authorizer — ARCHIVED guard wiring", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });

    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);

    template = Template.fromStack(
      new ApiStack(app, "TestApi", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
      }),
    );
  });

  it("sets NAMESPACES_TABLE_NAME on the authorizer Lambda", () => {
    // The authorizer reads namespace status to enforce the ARCHIVED guard.
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp(".*authorizer$"),
      Environment: {
        Variables: Match.objectLike({
          NAMESPACES_TABLE_NAME: Match.anyValue(),
        }),
      },
    });
  });

  it("resolves GROUP_CLAIM_NAME from SSM (not a hardcoded Cognito default)", () => {
    // External IdPs configure their own claim name (e.g. plain "groups"), so
    // this must be an SSM dynamic reference to /authentication-group-token-name
    // (written by idp-authentication-stack.ts on every path), not a literal.
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp(".*authorizer$"),
      Environment: {
        Variables: Match.objectLike({
          GROUP_CLAIM_NAME: Match.anyValue(),
        }),
      },
    });
  });

  it("grants the authorizer dynamodb:GetItem on the Namespaces table", () => {
    // Without this grant the status lookup fails and (fail-closed) every
    // mutating request is denied across all namespaces — so pin the permission.
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: "dynamodb:GetItem",
          }),
        ]),
      },
    });
  });
});

describe("ApiStack gateway responses", () => {
  it("let a browser read API Gateway's own x-amzn-ErrorType on DEFAULT_4XX and DEFAULT_5XX", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const template = Template.fromStack(
      new ApiStack(app, "TestApi", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTestTable(depStack, "Roles"),
        resourceRoleMappingsTable: mkTestTable(depStack, "RRM"),
        cacheInvalidationTable: mkTestTable(depStack, "Cache"),
      }),
    );
    const responses = Object.values(
      template.findResources("AWS::ApiGateway::GatewayResponse"),
    );
    expect(
      responses.map((r) => r.Properties.ResponseType as string).sort(),
    ).toEqual(["DEFAULT_4XX", "DEFAULT_5XX"]);
    for (const response of responses) {
      const exposed = Object.entries(
        response.Properties.ResponseParameters as Record<string, string>,
      ).filter(([key]) => key.endsWith(".Access-Control-Expose-Headers"));
      expect(exposed.map(([, value]) => value)).toEqual(["'x-amzn-ErrorType'"]);
    }
  });
});

describe("ApiStack OE monitoring", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);

    template = Template.fromStack(
      new ApiStack(app, "TestApiOE", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
      }),
    );
  });

  it("emits API Gateway OE alarms (p99 latency + 5XX) and a dashboard", () => {
    template.resourceCountIs("AWS::CloudWatch::Dashboard", 1);
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(2);
  });
});

describe("ApiStack account-wide CloudWatch role", () => {
  const synth = (context: Record<string, unknown> = {}) => {
    const app = new cdk.App({ context: { ...TEST_CONTEXT, ...context } });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    return Template.fromStack(
      new ApiStack(app, "TestApiCwRole", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTestTable(depStack, "Roles"),
        resourceRoleMappingsTable: mkTestTable(depStack, "RRM"),
        cacheInvalidationTable: mkTestTable(depStack, "Cache"),
      }),
    );
  };

  it("sets the region's API Gateway CloudWatch role by default", () => {
    synth().resourceCountIs("AWS::ApiGateway::Account", 1);
  });

  it("leaves the region's role alone when api_gateway_cloudwatch_role is false", () => {
    synth({ api_gateway_cloudwatch_role: " FALSE " }).resourceCountIs(
      "AWS::ApiGateway::Account",
      0,
    );
  });

  it("refuses an api_gateway_cloudwatch_role that is neither true nor false", () => {
    expect(() => synth({ api_gateway_cloudwatch_role: "no" })).toThrow(
      /must be true or false, got "no"/,
    );
  });
});

describe("ApiStack WAF WebACL", () => {
  const mkApi = (webAclId?: string) => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    return Template.fromStack(
      new ApiStack(app, "TestApiWaf", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
        ...(webAclId ? { webAclId } : {}),
      }),
    );
  };

  it("keeps the synthesized template well under the 1 MB CloudFormation limit", () => {
    // The merged OpenAPI body is inlined into the template, so every modeled
    // operation, error response and constraint grows it. Fail at 900 KiB
    // (921,600 bytes) to leave headroom before CloudFormation's 1,000,000-byte
    // limit rejects a deploy outright; a deploy adds about 13 KB of metadata this
    // test leaves out. The template is about 640 KB since the Lambda proxy
    // methods' response headers were dropped (it was about 927 KB, past this
    // bound), so the bound leaves room for dozens of routes.
    const size = Buffer.byteLength(JSON.stringify(mkApi().toJSON()));
    expect(size).toBeLessThan(900 * 1024);
  });

  /** The parts of an inlined operation the next test reads. */
  interface InlinedOperation {
    responses?: Record<string, { headers?: Record<string, unknown> }>;
    "x-amazon-apigateway-integration"?: {
      type?: string;
      responses?: Record<
        string,
        { statusCode: string; responseParameters?: Record<string, string> }
      >;
    };
  }

  it("declares every header a mock integration maps, and none on a Lambda proxy method", () => {
    // A proxy method's response goes out as its Lambda wrote it, so the headers
    // it declares are dropped to keep the template small. A mock (the CORS
    // preflights, GET /health) maps static values onto declared method response
    // headers, and API Gateway refuses a mapping to one that is not declared.
    const paths: Record<
      string,
      Record<string, InlinedOperation>
    > = Object.values(mkApi().findResources("AWS::ApiGateway::RestApi"))[0]
      .Properties.Body.paths;
    let proxies = 0;
    const mocked: string[] = [];
    for (const [path, methods] of Object.entries(paths)) {
      for (const [method, operation] of Object.entries(methods)) {
        const integration = operation["x-amazon-apigateway-integration"];
        expect(integration).toBeDefined();
        if (integration?.type === "aws_proxy") {
          proxies += 1;
          for (const response of Object.values(operation.responses ?? {}))
            expect(response.headers).toBeUndefined();
          continue;
        }
        expect(integration?.type).toBe("mock");
        mocked.push(`${method.toUpperCase()} ${path}`);
        for (const mapped of Object.values(integration?.responses ?? {})) {
          const declared = Object.keys(
            operation.responses?.[mapped.statusCode]?.headers ?? {},
          );
          const headers = Object.keys(mapped.responseParameters ?? {}).map(
            (key) => key.replace("method.response.header.", ""),
          );
          expect(headers.length).toBeGreaterThan(0);
          expect(declared).toEqual(expect.arrayContaining(headers));
        }
      }
    }
    expect(proxies).toBeGreaterThan(100);
    expect(mocked).toContain("GET /health");
    expect(mocked).toContain("OPTIONS /namespaces");
  });

  it("puts the security headers, under their own names, on every answer API Gateway gives itself", () => {
    const template = mkApi();
    const security = Object.entries(API_SECURITY_HEADERS);
    expect(security.length).toBe(5);
    // The DEFAULT_4XX and DEFAULT_5XX the stack puts: addGatewayResponse adds the prefix once.
    for (const responseType of ["DEFAULT_4XX", "DEFAULT_5XX"])
      template.hasResourceProperties("AWS::ApiGateway::GatewayResponse", {
        ResponseType: responseType,
        ResponseParameters: Match.objectEquals({
          "gatewayresponse.header.Access-Control-Allow-Origin":
            Match.anyValue(),
          "gatewayresponse.header.Access-Control-Expose-Headers":
            "'x-amzn-ErrorType'",
          ...Object.fromEntries(
            security.map(([name, value]) => [
              `gatewayresponse.header.${name}`,
              `'${value}'`,
            ]),
          ),
        }),
      });
    expect(JSON.stringify(template.toJSON())).not.toContain(
      "gatewayresponse.header.gatewayresponse.header.",
    );
    // The definition's own, which take precedence whenever a changed
    // definition is put, and GET /health, a mock.
    const body: {
      "x-amazon-apigateway-gateway-responses": Record<
        string,
        { responseParameters: Record<string, string> }
      >;
      paths: Record<
        string,
        Record<
          string,
          {
            "x-amazon-apigateway-integration": {
              responses: Record<
                string,
                { responseParameters: Record<string, string> }
              >;
            };
          }
        >
      >;
    } = Object.values(template.findResources("AWS::ApiGateway::RestApi"))[0]
      .Properties.Body;
    const mapped = [
      ...["DEFAULT_4XX", "DEFAULT_5XX"].map((type) => ({
        prefix: "gatewayresponse.header.",
        parameters:
          body["x-amazon-apigateway-gateway-responses"][type]
            .responseParameters,
      })),
      {
        prefix: "method.response.header.",
        parameters:
          body.paths["/health"].get["x-amazon-apigateway-integration"].responses
            .default.responseParameters,
      },
    ];
    for (const { prefix, parameters } of mapped) {
      expect(parameters[`${prefix}Access-Control-Allow-Origin`]).toBeDefined();
      for (const [name, value] of security)
        expect(parameters[`${prefix}${name}`]).toBe(`'${value}'`);
    }
    // The 501 stub, a Lambda, writes them itself, with the CORS origin a
    // browser needs to read its answer.
    const stub = Object.values(
      template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: Match.stringLikeRegexp("api-not-implemented"),
        },
      }),
    )[0];
    for (const [name, value] of security)
      expect(stub.Properties.Code.ZipFile).toContain(`"${name}":"${value}"`);
    expect(stub.Properties.Code.ZipFile).toContain(
      `"Access-Control-Allow-Origin":"*"`,
    );
  });

  it("gives API Gateway's answers the security headers the Lambdas write", () => {
    // The Lambdas write theirs with coa_common.response.security_headers().
    const lambdas = readFileSync(
      fromRoot("libs/common/src/coa_common/response.py"),
      "utf8",
    );
    for (const [name, value] of Object.entries(API_SECURITY_HEADERS))
      expect(lambdas).toContain(`"${name}": "${value}"`);
  });

  // The public mirror ships no terraform/ and no ci/: skip only when both are
  // absent, so a source checkout that loses api.tf still fails.
  const terraformApi = fromRoot("terraform/api/api.tf");
  const itWithTerraform =
    existsSync(terraformApi) || existsSync(fromRoot("ci")) ? it : it.skip;

  itWithTerraform(
    "keeps the Terraform API root's gateway responses through a definition change",
    () => {
      // Replacing them would be create-before-destroy, as the deployment that
      // depends on them is, and deleting the deposed one would reset the new
      // one to API Gateway's defaults. The definition's own carry the same values.
      const api = readFileSync(terraformApi, "utf8");
      /** One resource block of api.tf, up to the brace that closes it at the start of a line. */
      const block = (type: string, name: string) =>
        new RegExp(`resource "${type}" "${name}" \\{[\\s\\S]*?\\n\\}`).exec(
          api,
        )?.[0] ?? "";
      const responses = block("aws_api_gateway_gateway_response", "default");
      expect(responses).toContain("ignore_changes");
      expect(responses).not.toContain("replace_triggered_by");
      expect(block("aws_api_gateway_deployment", "this")).toContain(
        "create_before_destroy = true",
      );
    },
  );

  it("inlines the spec without modelled examples or operation and schema descriptions", () => {
    // Examples and the operation and schema descriptions are left out to keep
    // the template under its size budget; API Gateway uses none of them for
    // routing or validation, and the generated openapi.json (the API
    // reference) keeps them all.
    const body = Object.values(
      mkApi().findResources("AWS::ApiGateway::RestApi"),
    )[0].Properties.Body;
    const operations = Object.values<Record<string, Record<string, unknown>>>(
      body.paths,
    ).flatMap((methods) => Object.values(methods));
    const parameters = operations.flatMap(
      (op) => (op.parameters as Record<string, unknown>[] | undefined) ?? [],
    );
    const mediaTypes = operations.flatMap((op) => {
      const contents = [
        (
          op.requestBody as
            | { content?: Record<string, Record<string, unknown>> }
            | undefined
        )?.content,
        ...Object.values(
          (op.responses as
            | Record<
                string,
                { content?: Record<string, Record<string, unknown>> }
              >
            | undefined) ?? {},
        ).map((r) => r.content),
      ];
      return contents.flatMap((c) =>
        Object.values<Record<string, unknown>>(c ?? {}),
      );
    });
    expect(parameters.length).toBeGreaterThan(0);
    expect(mediaTypes.length).toBeGreaterThan(0);
    for (const holder of [...parameters, ...mediaTypes]) {
      expect("examples" in holder || "example" in holder).toBe(false);
    }
    expect(operations.some((op) => "description" in op)).toBe(false);
    const schemas = Object.values<Record<string, unknown>>(
      body.components.schemas,
    );
    expect(schemas.length).toBeGreaterThan(0);
    expect(schemas.some((schema) => "description" in schema)).toBe(false);
    // The API reference keeps them.
    const reference = readOpenApiSpec(Paths.controlPlaneOpenApiSpec, {});
    const referenced = Object.values<Record<string, Record<string, unknown>>>(
      reference.paths,
    ).flatMap((methods) => Object.values(methods));
    expect(referenced.some((op) => typeof op.description === "string")).toBe(
      true,
    );
  });

  it("auto-creates a REGIONAL WebACL with the Common Rule Set when no ARN is given", () => {
    const template = mkApi();
    template.hasResourceProperties("AWS::WAFv2::WebACL", {
      Scope: "REGIONAL",
      Rules: Match.arrayWith([
        Match.objectLike({
          Statement: {
            ManagedRuleGroupStatement: {
              VendorName: "AWS",
              Name: "AWSManagedRulesCommonRuleSet",
            },
          },
        }),
      ]),
    });
    // Auto-created ACL is associated with the API stage.
    template.resourceCountIs("AWS::WAFv2::WebACLAssociation", 1);
  });

  it("associates a provided WebACL ARN and creates no WebACL", () => {
    const arn =
      "arn:aws:wafv2:us-east-1:123456789012:regional/webacl/byo-api/abc";
    const template = mkApi(arn);
    template.resourceCountIs("AWS::WAFv2::WebACL", 0);
    template.hasResourceProperties("AWS::WAFv2::WebACLAssociation", {
      WebACLArn: arn,
    });
  });

  it("adds a per-IP rate-based rule to the auto-created API WebACL", () => {
    // The API WAF must carry a per-entity (per-IP) rate limit,
    // not only the signature-based Common Rule Set.
    const template = mkApi();
    template.hasResourceProperties("AWS::WAFv2::WebACL", {
      Scope: "REGIONAL",
      Rules: Match.arrayWith([
        Match.objectLike({
          Name: "RateLimitPerIp",
          Action: { Block: {} },
          Statement: {
            RateBasedStatement: {
              AggregateKeyType: "IP",
              Limit: 2000,
            },
          },
        }),
      ]),
    });
  });
});

describe("ApiStack request throttling", () => {
  const mkApi = (
    overrides: {
      throttleRateLimit?: number;
      throttleBurstLimit?: number;
      expensiveThrottleRateLimit?: number;
      expensiveThrottleBurstLimit?: number;
    } = {},
  ) => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    return Template.fromStack(
      new ApiStack(app, "TestApiThrottle", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
        ...overrides,
      }),
    );
  };

  it("sets the stage-wide default throttle as the wildcard MethodSetting", () => {
    const template = mkApi();
    template.hasResourceProperties("AWS::ApiGateway::Stage", {
      MethodSettings: Match.arrayWith([
        Match.objectLike({
          HttpMethod: "*",
          ResourcePath: "/*",
          ThrottlingRateLimit: 50,
          ThrottlingBurstLimit: 100,
        }),
      ]),
    });
  });

  it("applies a tighter per-method throttle to POST /induce (expensive op)", () => {
    // A single caller hammering the multi-minute induction job must not be able
    // to consume the whole stage budget — it gets its own low ceiling.
    const template = mkApi();
    template.hasResourceProperties("AWS::ApiGateway::Stage", {
      MethodSettings: Match.arrayWith([
        Match.objectLike({
          HttpMethod: "POST",
          ResourcePath: "/~1namespaces~1{namespaceId}~1induce",
          ThrottlingRateLimit: 5,
          ThrottlingBurstLimit: 10,
        }),
      ]),
    });
  });

  describe("ontology version routes", () => {
    // A version deploy starts a graph swap and an embedding rebuild. Asserted on
    // the stage, not the constant: a route missing from the served spec is
    // skipped without a throttle.
    let template: Template;
    beforeAll(() => {
      template = mkApi();
    });

    it.each([
      ["POST", "/namespaces/{namespaceId}/ontology/versions/{version}/deploy"],
    ])("applies the per-method throttle to %s %s", (method, route) => {
      template.hasResourceProperties("AWS::ApiGateway::Stage", {
        MethodSettings: Match.arrayWith([
          Match.objectLike({
            HttpMethod: method,
            ResourcePath: `/${route.replaceAll("/", "~1")}`,
            ThrottlingRateLimit: 5,
            ThrottlingBurstLimit: 10,
          }),
        ]),
      });
    });
  });

  it("applies the per-method throttle to POST /evaluate-metrics", () => {
    // Each call runs composed SQL on the customer's warehouse within the
    // request (more than one statement for members and grouped reads), so it
    // gets the expensive-operation ceiling, not only the stage-wide one.
    const template = mkApi();
    template.hasResourceProperties("AWS::ApiGateway::Stage", {
      MethodSettings: Match.arrayWith([
        Match.objectLike({
          HttpMethod: "POST",
          ResourcePath: "/~1namespaces~1{namespaceId}~1evaluate-metrics",
          ThrottlingRateLimit: 5,
          ThrottlingBurstLimit: 10,
        }),
      ]),
    });
  });

  it.each(["import-metrics"])(
    "applies the per-method throttle to the synchronous import POST /%s",
    (route) => {
      // Each parses and writes a whole uploaded file inside one API call, as
      // import-osi does, so it gets the same low ceiling.
      const template = mkApi();
      template.hasResourceProperties("AWS::ApiGateway::Stage", {
        MethodSettings: Match.arrayWith([
          Match.objectLike({
            HttpMethod: "POST",
            ResourcePath: `/~1namespaces~1{namespaceId}~1${route.replaceAll("/", "~1")}`,
            ThrottlingRateLimit: 5,
            ThrottlingBurstLimit: 10,
          }),
        ]),
      });
    },
  );

  it("throttles GET /export-metrics per method (whole-namespace read)", () => {
    // It reads and serializes every readable object of the namespace in one call.
    const template = mkApi();
    template.hasResourceProperties("AWS::ApiGateway::Stage", {
      MethodSettings: Match.arrayWith([
        Match.objectLike({
          HttpMethod: "GET",
          ResourcePath: "/~1namespaces~1{namespaceId}~1export-metrics",
          ThrottlingRateLimit: 5,
          ThrottlingBurstLimit: 10,
        }),
      ]),
    });
  });

  it("honors per-operation throttle overrides", () => {
    const template = mkApi({
      expensiveThrottleRateLimit: 2,
      expensiveThrottleBurstLimit: 3,
    });
    template.hasResourceProperties("AWS::ApiGateway::Stage", {
      MethodSettings: Match.arrayWith([
        Match.objectLike({
          HttpMethod: "POST",
          ResourcePath: "/~1namespaces~1{namespaceId}~1induce",
          ThrottlingRateLimit: 2,
          ThrottlingBurstLimit: 3,
        }),
      ]),
    });
  });
});

describe("ApiStack cache invalidation stream handler", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });

    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);

    template = Template.fromStack(
      new ApiStack(app, "TestApiStream", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
      }),
    );
  });

  it("creates the cache-invalidation Lambda with correct handler and env", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp(".*cache-invalidation$"),
      // Must match the real package name — a stale module path here would
      // deploy a Lambda that ImportErrors on every stream record, silently
      // never invalidating the authorizer's cache.
      Handler: "coa_control_plane.authorization.stream_handler.handler",
      Environment: {
        Variables: Match.objectLike({
          CACHE_INVALIDATION_TABLE_NAME: Match.anyValue(),
        }),
      },
      VpcConfig: Match.objectLike({ SubnetIds: Match.anyValue() }),
    });
  });

  it("puts the VPC Lambdas on the network stack's SGs, so their ENIs can be pre-warmed", () => {
    // The authorizer keeps its own all-outbound SG (an external IdP may serve
    // its JWKS on any port); cache-invalidation uses the shared Lambda SG.
    const sgsOf = (name: string): string =>
      JSON.stringify(
        Object.values(
          template.findResources("AWS::Lambda::Function", {
            Properties: {
              FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-${name}`,
            },
          }),
        )[0].Properties.VpcConfig.SecurityGroupIds,
      );
    expect(sgsOf("authorizer")).toContain("AuthorizerSG");
    expect(sgsOf("cache-invalidation")).toContain("LambdaSG");
    template.resourceCountIs("AWS::EC2::SecurityGroup", 0);
  });

  it("creates two DynamoDB event source mappings (Roles + RRM)", () => {
    const mappings = template.findResources("AWS::Lambda::EventSourceMapping", {
      Properties: {
        StartingPosition: "LATEST",
        BatchSize: 10,
      },
    });
    expect(Object.keys(mappings).length).toBeGreaterThanOrEqual(2);
  });

  it("retries indefinitely and parks failed invalidations in a DLQ", () => {
    // A dropped record leaves the version counter stale, so revoked roles stay
    // cached. Retry until the record ages out, then DLQ it — never discard.
    const mappings = template.findResources("AWS::Lambda::EventSourceMapping");
    const streamMappings = Object.values(mappings).filter(
      (m) => m.Properties?.EventSourceArn !== undefined,
    );
    expect(streamMappings.length).toBeGreaterThanOrEqual(2);
    for (const m of streamMappings) {
      expect(m.Properties.MaximumRetryAttempts).toBe(-1);
      expect(
        m.Properties.DestinationConfig?.OnFailure?.Destination,
      ).toBeDefined();
    }
    template.hasResourceProperties("AWS::SQS::Queue", {
      QueueName: Match.stringLikeRegexp(".*cache-invalidation-dlq$"),
      SqsManagedSseEnabled: true,
    });
  });

  it("alarms when the cache-invalidation DLQ is non-empty", () => {
    // A silent DLQ defeats its purpose: operators must be told when an
    // invalidation was dropped, since that means revoked roles may stay cached.
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      AlarmName: Match.stringLikeRegexp(".*cache-invalidation-dlq$"),
      Namespace: "AWS/SQS",
      MetricName: "ApproximateNumberOfMessagesVisible",
      ComparisonOperator: "GreaterThanThreshold",
      Threshold: 0,
    });
  });

  it("grants read-write on the CacheInvalidation table", () => {
    // The Lambda needs dynamodb:UpdateItem for atomic_increment
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith([
              "dynamodb:BatchGetItem",
              "dynamodb:PutItem",
              "dynamodb:UpdateItem",
            ]),
          }),
        ]),
      },
    });
  });
});

describe("ApiStack REST integrations", () => {
  // The stack passes no ssmPathHandlers here, so every spec path except
  // /health resolves to the 501 stub. That is exactly the "before" state this
  // block asserts /health has been lifted out of.
  const mkStack = (
    allowedOrigin = "https://app.example.com",
    context: Record<string, unknown> = {},
  ) => {
    const app = new cdk.App({ context: { ...TEST_CONTEXT, ...context } });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    return new ApiStack(app, "TestApiHealth", {
      env: { account: "123456789012", region: "us-east-1" },
      allowedOrigin,
      vpc,
      ...mkTestSgs(depStack, vpc),
      rolesTable: mkTable("Roles"),
      resourceRoleMappingsTable: mkTable("RRM"),
      cacheInvalidationTable: mkTable("Cache"),
    });
  };

  /** The OpenAPI body API Gateway is created from. */
  const specBody = (stack: ApiStack): Record<string, any> => {
    const apis = Template.fromStack(stack).findResources(
      "AWS::ApiGateway::RestApi",
    );
    return Object.values(apis)[0].Properties.Body;
  };

  const healthGet = (stack: ApiStack): Record<string, any> =>
    specBody(stack).paths["/health"].get;

  it.each([
    [{}, undefined, undefined],
    [
      { api_endpoint_type: "REGIONAL", query_integration_timeout_s: "120" },
      ["REGIONAL"],
      120000,
    ],
  ])(
    "configures the endpoint and the two metric integrations for %j",
    (context, types, timeout) => {
      const template = Template.fromStack(
        mkStack(undefined, context as Record<string, unknown>),
      );
      const [api] = Object.values(
        template.findResources("AWS::ApiGateway::RestApi"),
      );
      expect(api.Properties.EndpointConfiguration?.Types).toEqual(types);
      const selected = ["evaluate-metrics", "evaluate-metrics/compile"].map(
        (suffix) => `/namespaces/{namespaceId}/${suffix}`,
      );
      for (const path of selected) {
        expect(
          api.Properties.Body.paths[path].post[
            "x-amazon-apigateway-integration"
          ].timeoutInMillis,
        ).toBe(timeout);
      }
      for (const [path, operations] of Object.entries<any>(
        api.Properties.Body.paths,
      )) {
        for (const [method, operation] of Object.entries<any>(operations)) {
          if (method !== "post" || !selected.includes(path)) {
            expect(
              operation["x-amazon-apigateway-integration"]?.timeoutInMillis,
            ).toBeUndefined();
          }
        }
      }
    },
  );

  it("creates a new stage deployment for a changed query timeout", () => {
    const stageDeployment = (seconds: number) => {
      const template = Template.fromStack(
        mkStack(undefined, {
          api_endpoint_type: "REGIONAL",
          query_integration_timeout_s: seconds,
        }),
      );
      const [id] = Object.keys(
        template.findResources("AWS::ApiGateway::Deployment"),
      );
      template.hasResourceProperties("AWS::ApiGateway::Stage", {
        DeploymentId: { Ref: id },
      });
      return id;
    };
    expect(stageDeployment(29)).not.toBe(stageDeployment(120));
  });

  it.each([
    { query_integration_timeout_s: "30" },
    { api_endpoint_type: "EDGE", query_integration_timeout_s: "120" },
    { api_endpoint_type: "REGIONAL", query_integration_timeout_s: "121" },
    { api_endpoint_type: "REGIONAL", query_integration_timeout_s: "29.5" },
    { query_integration_timeout_s: "28" },
    { api_endpoint_type: "REGIONAL", query_integration_timeout_s: [60] },
    { api_endpoint_type: ["REGIONAL"] },
    { api_endpoint_type: "unknown" },
  ])("rejects incompatible API integration configuration %j", (context) => {
    expect(() => mkStack(undefined, context)).toThrow(
      /api_endpoint_type|query_integration_timeout_s/,
    );
  });

  it("answers from a mock, not the 501 stub Lambda", () => {
    const integration = healthGet(mkStack())["x-amazon-apigateway-integration"];
    expect(integration.type).toBe("mock");
    expect(integration.uri).toBeUndefined();
  });

  it("returns 200 with the Smithy HealthCheck output shape", () => {
    const response =
      healthGet(mkStack())["x-amazon-apigateway-integration"].responses.default;
    expect(response.statusCode).toBe("200");
    expect(response.responseTemplates["application/json"]).toBe(
      '{"status":"ok"}',
    );
  });

  it("stays unauthenticated", () => {
    // HealthCheck is @optionalAuth and the sole unsecuredPaths entry — a probe
    // that needs a token is not a probe.
    expect(healthGet(mkStack()).security).toEqual([]);
  });

  it("marks the probe response uncacheable", () => {
    // A cached "ok" keeps reporting a healthy API after it stopped being one.
    const params =
      healthGet(mkStack())["x-amazon-apigateway-integration"].responses.default
        .responseParameters;
    expect(params["method.response.header.Cache-Control"]).toBe("'no-store'");
  });

  it("supplies the security headers the mock has no Lambda to set", () => {
    const params =
      healthGet(mkStack())["x-amazon-apigateway-integration"].responses.default
        .responseParameters;
    expect(
      params["method.response.header.Strict-Transport-Security"],
    ).toContain("max-age=");
    expect(params["method.response.header.X-Content-Type-Options"]).toBe(
      "'nosniff'",
    );
  });

  it("echoes the configured CORS origin, not a wildcard", () => {
    const params = healthGet(mkStack("https://app.example.com"))[
      "x-amazon-apigateway-integration"
    ].responses.default.responseParameters;
    expect(params["method.response.header.Access-Control-Allow-Origin"]).toBe(
      "'https://app.example.com'",
    );
  });
});

describe("Data-layer API authentication", () => {
  const HTTP_METHODS = [
    "get",
    "put",
    "post",
    "delete",
    "patch",
    "head",
  ] as const;

  /** The slice of an OpenAPI document these tests read. */
  type SecurityRequirement = Record<string, string[]>;
  type OpenApiSpec = {
    security?: SecurityRequirement[];
    components?: {
      securitySchemes?: Record<
        string,
        {
          "x-amazon-apigateway-authorizer"?: {
            authorizerResultTtlInSeconds?: number;
          };
        }
      >;
    };
    paths: Record<
      string,
      Partial<
        Record<
          (typeof HTTP_METHODS)[number],
          { security?: SecurityRequirement[] }
        >
      >
    >;
  };

  const dataLayerSpec = (): OpenApiSpec =>
    readOpenApiSpec(Paths.dataLayerOpenApiSpec) as OpenApiSpec;

  /** The merged control-plane + data-layer spec the RestApi is created from. */
  let deployedSpec: OpenApiSpec | undefined;
  const deployed = (): OpenApiSpec => {
    if (deployedSpec) return deployedSpec;
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DataLayerAuthDeps", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    const stack = new ApiStack(app, "TestApiDataLayerAuth", {
      env: { account: "123456789012", region: "us-east-1" },
      allowedOrigin: "https://app.example.com",
      vpc,
      ...mkTestSgs(depStack, vpc),
      rolesTable: mkTable("Roles"),
      resourceRoleMappingsTable: mkTable("RRM"),
      cacheInvalidationTable: mkTable("Cache"),
    });
    const apis = Template.fromStack(stack).findResources(
      "AWS::ApiGateway::RestApi",
    );
    deployedSpec = Object.values(apis)[0].Properties.Body as OpenApiSpec;
    return deployedSpec;
  };

  it("declares the TokenAuthorizer in the data-layer contract itself", () => {
    // Secure-by-default: the contract must say the data plane is authenticated,
    // not leave it to the merge with the control-plane spec to supply.
    const spec = dataLayerSpec();
    expect(spec.security).toEqual([{ TokenAuthorizer: [] }]);
    expect(
      spec.components?.securitySchemes?.TokenAuthorizer[
        "x-amazon-apigateway-authorizer"
      ]?.authorizerResultTtlInSeconds,
    ).toBe(0);
  });

  it("puts every data-layer operation behind the authorizer on the deployed API", () => {
    const checked: string[] = [];
    for (const [apiPath, methods] of Object.entries(dataLayerSpec().paths)) {
      for (const method of HTTP_METHODS) {
        if (!methods[method]) continue;
        expect(deployed().paths[apiPath][method]?.security).toEqual([
          { TokenAuthorizer: [] },
        ]);
        checked.push(`${method.toUpperCase()} ${apiPath}`);
      }
    }
    expect(checked.length).toBeGreaterThanOrEqual(5);
  });

  it("leaves only GET /health unauthenticated on the deployed API", () => {
    // fillAuthorizerParameters keeps an operation's existing `security: []`,
    // which is what the OpenAPI conversion emits for @optionalAuth / @auth([]).
    // So a new unauthenticated Smithy operation would reach API Gateway
    // without the authorizer; this pins the deployed allowlist to the probe.
    const unsecured: string[] = [];
    let operations = 0;
    for (const [apiPath, methods] of Object.entries(deployed().paths)) {
      for (const method of HTTP_METHODS) {
        const operation = methods[method];
        if (!operation) continue;
        operations++;
        const security = operation.security ?? [];
        const authorized = security.some((req) => "TokenAuthorizer" in req);
        if (!authorized) unsecured.push(`${method.toUpperCase()} ${apiPath}`);
      }
    }
    expect(unsecured).toEqual(["GET /health"]);
    expect(operations).toBeGreaterThan(50);
  });

  it("answers a CORS preflight on every path, the data layer's too", () => {
    // The Ontology designer's Query tab calls POST /namespaces/{namespaceId}/sparql
    // from the browser; without OPTIONS the preflight got API Gateway's 403.
    const paths = deployed().paths as Record<string, any>;
    const missing = Object.keys(paths).filter((p) => !paths[p].options);
    expect(missing).toEqual([]);
    expect(
      paths["/namespaces/{namespaceId}/sparql"].options[
        "x-amazon-apigateway-integration"
      ].type,
    ).toBe("mock");
  });
});

describe("ApiStack 501-stub guard", () => {
  // The paths the stack itself declares as deliberately unimplemented,
  // asserted against the exported INTENTIONALLY_STUBBED below so this list
  // can't silently drift from the guard it's meant to describe.
  const ALLOWED_STUBS = [
    "/health",
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/upload",
  ];

  it("keeps ALLOWED_STUBS in sync with the stack's own allowlist", () => {
    expect(new Set(ALLOWED_STUBS)).toEqual(INTENTIONALLY_STUBBED);
  });

  const specPaths = (): string[] => {
    const cp = readOpenApiSpec(Paths.controlPlaneOpenApiSpec, {
      CorsOrigin: "*",
    });
    const dl = readOpenApiSpec(Paths.dataLayerOpenApiSpec, { CorsOrigin: "*" });
    return [
      ...new Set([
        ...Object.keys(cp.paths ?? {}),
        ...Object.keys(dl.paths ?? {}),
      ]),
    ];
  };

  const synth = (
    ssmPathHandlers?: Record<string, string>,
    extraStubbedPaths?: readonly string[],
  ) => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    return () =>
      new ApiStack(app, "TestApiStubGuard", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
        ssmPathHandlers,
        extraStubbedPaths,
      });
  };

  const fullWiring = (omit: string[] = []): Record<string, string> =>
    Object.fromEntries(
      specPaths()
        .filter((p) => !ALLOWED_STUBS.includes(p) && !omit.includes(p))
        .map((p) => [p, "/coa/dev/some/api-fn-arn"]),
    );

  it("accepts wiring that covers every path except the declared stubs", () => {
    expect(synth(fullWiring())).not.toThrow();
  });

  it("fails synth when a wired-up operation has no handler entry", () => {
    // This is the same failure shape that let a fully implemented route ship
    // behind the 501 stub: the Smithy operation exists, but app.ts omits its
    // handler mapping.
    const sourcesPath = "/namespaces/{namespaceId}/sources";
    expect(specPaths()).toContain(sourcesPath);
    expect(synth(fullWiring([sourcesPath]))).toThrow(
      /would fall through to the 501 stub.*namespaces\/\{namespaceId\}\/sources/s,
    );
  });

  it("fails synth when a path is wired but still listed in INTENTIONALLY_STUBBED", () => {
    // The mirror-image mistake: a backend lands for a path that's still on the
    // allowlist, so the "unwired" guard never sees it and the stale entry goes
    // unnoticed. This must fail synth too, not just the reverse case above.
    const healthPath = "/health";
    expect(ALLOWED_STUBS).toContain(healthPath);
    const wiring = {
      ...fullWiring(),
      [healthPath]: "/coa/dev/some/api-fn-arn",
    };
    expect(synth(wiring)).toThrow(
      /still listed in INTENTIONALLY_STUBBED.*\/health/s,
    );
  });

  it("fails synth when the DescribeSchema wiring is dropped", () => {
    // A wired path must not be allowlisted as a stub; dropping its app.ts
    // wiring must fail synth.
    const schemaPath = "/namespaces/{namespaceId}/schema";
    expect(specPaths()).toContain(schemaPath);
    expect(ALLOWED_STUBS).not.toContain(schemaPath);
    expect(synth(fullWiring([schemaPath]))).toThrow(
      /would fall through to the 501 stub.*namespaces\/\{namespaceId\}\/schema/s,
    );
  });

  it("accepts the app's own wiring", () => {
    expect(synth(apiSsmPathHandlers("coa"))).not.toThrow();
  });

  it("accepts the app's wiring without the Playground when its paths are declared stubbed", () => {
    expect(
      synth(apiSsmPathHandlers("coa", { playground: false }), DATA_LAYER_PATHS),
    ).not.toThrow();
  });

  it("still fails synth on an unwired path that is not declared stubbed", () => {
    const sourcesPath = "/namespaces/{namespaceId}/sources";
    expect(
      synth(fullWiring([sourcesPath, ...DATA_LAYER_PATHS]), DATA_LAYER_PATHS),
    ).toThrow(/would fall through to the 501 stub.*\/sources(?!\/)/s);
  });

  it("fails synth when a declared-stubbed path is wired", () => {
    const schemaPath = "/namespaces/{namespaceId}/schema";
    expect(synth(fullWiring(), [schemaPath])).toThrow(
      /declared stubbed.*namespaces\/\{namespaceId\}\/schema/s,
    );
  });

  it("fails synth when a handler names a path the spec does not have", () => {
    // Such a key was ignored, so a stale spec or a
    // dropped Smithy operation shipped the API without the route.
    const missing = "/namespaces/{namespaceId}/no-such-route";
    expect(specPaths()).not.toContain(missing);
    expect(
      synth({ ...fullWiring(), [missing]: "/coa/dev/some/api-fn-arn" }),
    ).toThrow(/not in the OpenAPI spec.*no-such-route/s);
  });

  it("fails synth when a declared-stubbed path is not in the spec", () => {
    const missing = "/namespaces/{namespaceId}/no-such-route";
    expect(synth(fullWiring(), [missing])).toThrow(
      /not in the OpenAPI spec.*no-such-route/s,
    );
  });

  it("names only spec paths in the app's route map, with and without the Playground", () => {
    const spec = new Set(specPaths());
    for (const playground of [true, false]) {
      const unknown = Object.keys(
        apiSsmPathHandlers("coa", { playground }),
      ).filter((p) => !spec.has(p));
      expect([playground, unknown]).toEqual([playground, []]);
    }
  });

  it("stays quiet when no wiring was supplied at all", () => {
    // Most tests in this file construct the stack to assert on the authorizer or
    // the WAF and pass no handlers. For them every path stubs, which is correct.
    expect(synth()).not.toThrow();
  });
});

describe("ApiStack EvaluateMetrics routes", () => {
  const METRIC_PATHS = [
    "/namespaces/{namespaceId}/evaluate-metrics",
    "/namespaces/{namespaceId}/evaluate-metrics/catalog",
    "/namespaces/{namespaceId}/evaluate-metrics/compile",
    "/namespaces/{namespaceId}/segments",
    "/namespaces/{namespaceId}/segments/{segmentId}",
    "/namespaces/{namespaceId}/import-metrics",
  ];

  let body: { paths: Record<string, Record<string, unknown>> };

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-west-2" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    const template = Template.fromStack(
      new ApiStack(app, "TestApiMetricRoutes", {
        env: { account: "123456789012", region: "us-west-2" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
        ssmPathHandlers: apiSsmPathHandlers("coa", { playground: false }),
        extraStubbedPaths: DATA_LAYER_PATHS,
      }),
    );
    const [api] = Object.values(
      template.findResources("AWS::ApiGateway::RestApi"),
    );
    body = api.Properties.Body;
  });

  it.each(METRIC_PATHS)("the deployed API has %s", (apiPath) => {
    expect(Object.keys(body.paths)).toContain(apiPath);
  });

  it.each(METRIC_PATHS)(
    "%s uses the named metric Lambda and its invocation role",
    (apiPath) => {
      const methods = Object.entries(body.paths[apiPath]).filter(
        ([m]) => m !== "options",
      );
      expect(methods.length).toBeGreaterThan(0);
      for (const [method, operation] of methods) {
        const integration = JSON.stringify(
          (operation as Record<string, unknown>)[
            "x-amazon-apigateway-integration"
          ],
        );
        expect([
          method,
          integration.includes("-metric-api"),
          integration.includes("MetricGrantIntegrationRole"),
        ]).toEqual([method, true, true]);
      }
    },
  );
});

describe("ApiStack access log format", () => {
  // The API authenticates via a custom Lambda authorizer, so
  // $context.identity.caller/user are always "-" even on an authenticated
  // 200/201. The real caller is $context.authorizer.principalId (the validated
  // token's email). The access log must carry it (CWE-778).
  const mkTemplate = (): Template => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    return Template.fromStack(
      new ApiStack(app, "TestApiAccessLog", {
        env: { account: "123456789012", region: "us-east-1" },
        allowedOrigin: "*",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
      }),
    );
  };

  it("logs the authorizer principalId (not just the always-'-' IAM caller)", () => {
    mkTemplate().hasResourceProperties("AWS::ApiGateway::Stage", {
      AccessLogSetting: Match.objectLike({
        Format: Match.stringLikeRegexp(
          '"principalId":"\\$context\\.authorizer\\.principalId"',
        ),
      }),
    });
  });

  it("preserves the standard access-log fields after switching to custom format", () => {
    const template = mkTemplate();
    for (const token of [
      "$context.requestId",
      "$context.identity.sourceIp",
      "$context.httpMethod",
      "$context.resourcePath",
      "$context.status",
      "$context.identity.caller",
      "$context.identity.user",
    ]) {
      template.hasResourceProperties("AWS::ApiGateway::Stage", {
        AccessLogSetting: Match.objectLike({
          Format: Match.stringLikeRegexp(token.replace(/[.$]/g, "\\$&")),
        }),
      });
    }
  });
});
describe("ApiStack custom domain DNS", () => {
  const mkApi = (hostedZoneId?: string) => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-west-2" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const mkTable = (id: string) => mkTestTable(depStack, id);
    return Template.fromStack(
      new ApiStack(app, "TestApiDomain", {
        env: { account: "123456789012", region: "us-west-2" },
        allowedOrigin: "https://app.example.com",
        vpc,
        ...mkTestSgs(depStack, vpc),
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        cacheInvalidationTable: mkTable("Cache"),
        customDomain: {
          uiDomainName: "app.example.com",
          uiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/ui-cert",
          apiDomainName: "api.example.com",
          apiCertificateArn:
            "arn:aws:acm:us-west-2:123456789012:certificate/api-cert",
          ...(hostedZoneId ? { hostedZoneId } : {}),
        },
      }),
    );
  };
  it("creates the API custom domain and no DNS record without a hosted zone", () => {
    const template = mkApi();
    template.hasResourceProperties("AWS::ApiGateway::DomainName", {
      DomainName: "api.example.com",
      RegionalCertificateArn:
        "arn:aws:acm:us-west-2:123456789012:certificate/api-cert",
    });
    template.resourceCountIs("AWS::Route53::RecordSet", 0);
    template.hasOutput("ApiDomainDnsTarget", {
      Value: {
        "Fn::GetAtt": [Match.anyValue(), "RegionalDomainName"],
      },
    });
  });
  it("creates the A alias in the hosted zone when one is given", () => {
    const template = mkApi("Z123456ABCDEFG");
    template.resourceCountIs("AWS::Route53::RecordSet", 1);
    expect(
      Object.keys(template.findOutputs("ApiDomainDnsTarget")),
    ).toHaveLength(0);
    template.hasResourceProperties("AWS::Route53::RecordSet", {
      HostedZoneId: "Z123456ABCDEFG",
      Name: "api.example.com.",
      Type: "A",
    });
  });
});
