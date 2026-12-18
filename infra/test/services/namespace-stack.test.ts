// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import { expectIdempotencyWiring } from "../utils/idempotency-assertions";
import { NamespaceStack } from "../../lib/stacks/services";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";
import {
  LONG_PREFIX_CONTEXT,
  expectValidAossNames,
} from "../utils/aoss-name-assertions";

// Mock bundlePython to avoid running pip install and hashing the monorepo root.
jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  "aws:cdk:bundling-stacks": [],
};

const TEST_ONTOLOGY_ENDPOINT = "http://ontology-engine.example.internal:8001";

describe("NamespaceStack", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });

    // Provide VPC and DynamoDB tables from a dependency stack
    const depStack = new cdk.Stack(app, "DepStack");
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const lambdaSecurityGroup = new ec2.SecurityGroup(depStack, "LambdaSG", {
      vpc,
      allowAllOutbound: true,
    });
    const rolesTable = new dynamodb.Table(depStack, "Roles", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
    const rrmTable = new dynamodb.Table(depStack, "RRM", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });

    template = Template.fromStack(
      new NamespaceStack(app, "TestNamespace", {
        ontologyEngineEndpoint: TEST_ONTOLOGY_ENDPOINT,
        vpc,
        lambdaSecurityGroup,
        rolesTable,
        resourceRoleMappingsTable: rrmTable,
      }),
    );
  });

  it.each(["namespace-api", "ns-deletion-ontology"])(
    "wires the configured ontology endpoint to %s",
    (name) => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-${name}`,
        Environment: {
          Variables: { ONTOLOGY_ENGINE_ENDPOINT: TEST_ONTOLOGY_ENDPOINT },
        },
      });
    },
  );

  it("lets the namespace API stop the deletion pipeline's executions only", () => {
    const stop = Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
      .filter((s: any) => [s.Action].flat().includes("states:StopExecution"));
    expect(stop).toHaveLength(1);
    expect([stop[0].Action].flat()).toEqual(["states:StopExecution"]);
    const resource = JSON.stringify(stop[0].Resource);
    expect(resource).toContain(":execution:");
    const machines = Object.entries(
      template.findResources("AWS::StepFunctions::StateMachine"),
    ).filter(([, r]: [string, any]) =>
      JSON.stringify(r.Properties.StateMachineName).includes(
        "namespace-deletion-pipeline",
      ),
    );
    expect(machines).toHaveLength(1);
    expect(resource).toContain(`{"Ref":"${machines[0][0]}"}`);
  });

  describe("CoaTableMetadata form and CoaRelationalTable asset type", () => {
    it("declares the optional generatedFields member on the form model", () => {
      const forms = template.findResources("AWS::DataZone::FormType");
      const model = JSON.stringify(Object.values(forms));
      expect(model).toContain("generatedFields: smithy.api#String");
    });

    it("pins the asset type to the form's current revision", () => {
      template.hasResourceProperties("AWS::CloudFormation::CustomResource", {
        Name: "CoaRelationalTable",
        FormName: "CoaTableMetadata",
        FormRevision: {
          "Fn::GetAtt": [
            Match.stringLikeRegexp("CoaTableMetadataForm"),
            "Revision",
          ],
        },
      });
    });

    it("lets the asset-type custom resource read the asset type it updates", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: [
                "datazone:CreateAssetType",
                "datazone:GetAssetType",
                "datazone:DeleteAssetType",
              ],
            }),
          ]),
        },
      });
    });
  });

  it("wires only the create-operation Lambda(s) to the idempotency table", () => {
    expectIdempotencyWiring(template, ["-namespace-api", "-grants-api"]);
  });

  // Build a fresh NamespaceStack with extra context and return the smus-login
  // role's AssumeRolePolicyDocument as a JSON string for trust-principal checks.
  function loginRoleTrustJson(
    id: string,
    extraContext: Record<string, string>,
  ): string {
    const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extraContext } });
    const depStack = new cdk.Stack(app, `${id}Dep`);
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const lambdaSecurityGroup = new ec2.SecurityGroup(depStack, "LambdaSG", {
      vpc,
      allowAllOutbound: true,
    });
    const rolesTable = new dynamodb.Table(depStack, "Roles", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
    const rrmTable = new dynamodb.Table(depStack, "RRM", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
    const tpl = Template.fromStack(
      new NamespaceStack(app, id, {
        ontologyEngineEndpoint: TEST_ONTOLOGY_ENDPOINT,
        vpc,
        lambdaSecurityGroup,
        rolesTable,
        resourceRoleMappingsTable: rrmTable,
      }),
    );
    const role = Object.values(
      tpl.findResources("AWS::IAM::Role", {
        Properties: {
          RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-login`,
        },
      }),
    )[0] as any;
    return JSON.stringify(role.Properties.AssumeRolePolicyDocument);
  }

  test("roles, platform-roles and grants Lambdas share the platform Lambda SG", () => {
    // A per-function auto SG is a new Hyperplane ENI combination, which costs
    // ~228 s on first deploy; the shared SG reuses the pre-warmed ENI.
    for (const name of ["roles-api", "platform-roles-api", "grants-api"]) {
      const fns = template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-${name}`,
        },
      });
      const [fn] = Object.values(fns);
      expect(fn).toBeDefined();
      const sgs: unknown[] = fn.Properties.VpcConfig.SecurityGroupIds;
      expect(sgs).toHaveLength(1);
      expect(JSON.stringify(sgs[0])).toContain("LambdaSG");
    }
    const autoSgs = Object.keys(
      template.findResources("AWS::EC2::SecurityGroup"),
    ).filter((id) =>
      /^(Roles|PlatformRoles|Grants)ApiFnSecurityGroup/.test(id),
    );
    expect(autoSgs).toEqual([]);
  });

  test("creates Namespaces table with PK/SK", () => {
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      TableName: Match.stringLikeRegexp("namespaces$"),
      KeySchema: Match.arrayWith([
        { AttributeName: "PK", KeyType: "HASH" },
        { AttributeName: "SK", KeyType: "RANGE" },
      ]),
    });
  });

  test("Namespaces table has NameByIndex GSI", () => {
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      TableName: Match.stringLikeRegexp("namespaces$"),
      GlobalSecondaryIndexes: Match.arrayWith([
        Match.objectLike({
          IndexName: "NameByIndex",
          KeySchema: [{ AttributeName: "name", KeyType: "HASH" }],
          Projection: { ProjectionType: "ALL" },
        }),
      ]),
    });
  });

  test("creates DataZone domain with IAM auth (no SSO)", () => {
    template.hasResourceProperties("AWS::DataZone::Domain", {
      Name: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-catalog`,
      DomainVersion: "V2",
    });
    // Verify no SingleSignOn property is set (IAM-based)
    const domains = template.findResources("AWS::DataZone::Domain");
    const domainKey = Object.keys(domains)[0];
    expect(domains[domainKey].Properties).not.toHaveProperty("SingleSignOn");
  });

  test("every native DataZone L1 resource has RemovalPolicy.RETAIN", () => {
    // DataZone rejects direct CFN deletes: a FormType must be DISABLED
    // before DeleteFormType, and DeleteDomain fails while any project exists.
    // The L1 resources have no delete hook, so RETAIN keeps CFN from trying;
    // destroy.sh calls delete-domain --skip-deletion-check instead.
    // CoaRelationalTable is a custom resource (no native CFN AssetType).
    const RETAINED_TYPES = [
      "AWS::DataZone::Domain",
      "AWS::DataZone::UserProfile",
      "AWS::DataZone::ProjectProfile",
      "AWS::DataZone::PolicyGrant",
      "AWS::DataZone::Project",
      "AWS::DataZone::FormType",
      "AWS::DataZone::ProjectMembership",
      "AWS::DataZone::Owner",
    ];
    for (const type of RETAINED_TYPES) {
      const resources = template.findResources(type);
      const ids = Object.keys(resources);
      expect(ids.length).toBeGreaterThan(0);
      for (const id of ids) {
        expect(resources[id].DeletionPolicy).toBe("Retain");
        expect(resources[id].UpdateReplacePolicy).toBe("Retain");
      }
    }
  });

  test("creates domain execution role with DataZone service principal", () => {
    template.hasResourceProperties("AWS::IAM::Role", {
      RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec`,
      AssumeRolePolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Principal: { Service: "datazone.amazonaws.com" },
          }),
        ]),
      },
    });
  });

  test("trust policy includes sts:SetContext with source account condition", () => {
    template.hasResourceProperties("AWS::IAM::Role", {
      RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec`,
      AssumeRolePolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["sts:AssumeRole", "sts:SetContext"]),
            Condition: {
              StringEquals: { "aws:SourceAccount": Match.anyValue() },
            },
          }),
        ]),
      },
    });
  });

  test("domain execution role uses scoped custom policy, not permissive AWS-managed policy", () => {
    // The role must NOT have SageMakerStudioAdminIAMPermissiveExecutionPolicy,
    // which grants overly broad iam:* and s3:* wildcards (CWE-269).
    const executionRole = Object.values(
      template.findResources("AWS::IAM::Role", {
        Properties: {
          RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec`,
        },
      }),
    )[0] as any;

    const managedPolicies = executionRole.Properties.ManagedPolicyArns || [];
    const managedPolicyNames = managedPolicies
      .map((arn: any) => {
        if (typeof arn === "string") return arn;
        if (arn["Fn::Join"]) {
          const parts = arn["Fn::Join"][1];
          return parts[parts.length - 1];
        }
        return "";
      })
      .filter(Boolean);

    expect(managedPolicyNames).not.toContain(
      "SageMakerStudioAdminIAMPermissiveExecutionPolicy",
    );

    // Verify a custom managed policy is attached instead
    template.hasResourceProperties("AWS::IAM::ManagedPolicy", {
      ManagedPolicyName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec-policy`,
    });
  });

  test("domain execution role custom policy has scoped S3 access, not s3:*", () => {
    // S3 permissions must be scoped to deployment prefix, not wildcard.
    const policy = Object.values(
      template.findResources("AWS::IAM::ManagedPolicy", {
        Properties: {
          ManagedPolicyName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec-policy`,
        },
      }),
    )[0] as any;

    expect(policy).toBeDefined();
    const s3Statement = policy.Properties.PolicyDocument.Statement.find(
      (stmt: any) =>
        Array.isArray(stmt.Action) && stmt.Action.includes("s3:GetObject"),
    );
    expect(s3Statement).toBeDefined();
    // Verify resources are scoped to prefix, not wildcard
    expect(s3Statement.Resource).toContain(
      `arn:aws:s3:::${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-*`,
    );
    expect(s3Statement.Resource).not.toContain("arn:aws:s3:::*");
  });

  test("domain execution role custom policy has scoped IAM access, not iam:*", () => {
    // IAM permissions must be scoped to roles with deployment prefix, not wildcard.
    const policy = Object.values(
      template.findResources("AWS::IAM::ManagedPolicy", {
        Properties: {
          ManagedPolicyName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec-policy`,
        },
      }),
    )[0] as any;

    expect(policy).toBeDefined();
    const iamStatement = policy.Properties.PolicyDocument.Statement.find(
      (stmt: any) =>
        Array.isArray(stmt.Action) && stmt.Action.includes("iam:GetRole"),
    );
    expect(iamStatement).toBeDefined();
    // Verify resource scoped to prefixed roles, not all roles
    const resourceStr = JSON.stringify(iamStatement.Resource);
    expect(resourceStr).toContain(
      `:role/${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-*`,
    );
    expect(resourceStr).not.toContain(":role/*");
  });

  // The smus-exec-policy's statements, for the PassRole and DataZone tests below.
  const smusExecStatements = (): any[] => {
    const policy = Object.values(
      template.findResources("AWS::IAM::ManagedPolicy", {
        Properties: {
          ManagedPolicyName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec-policy`,
        },
      }),
    )[0] as any;
    expect(policy).toBeDefined();
    return policy.Properties.PolicyDocument.Statement;
  };

  const actionsOf = (stmt: any): string[] =>
    Array.isArray(stmt.Action) ? stmt.Action : [stmt.Action];

  const domainsInThisAccountAndRegion = {
    "Fn::Join": [
      "",
      [
        "arn:aws:datazone:",
        { Ref: "AWS::Region" },
        ":",
        { Ref: "AWS::AccountId" },
        ":domain/*",
      ],
    ],
  };

  // Whether an IAM action pattern (with * and ? wildcards) matches an action,
  // case-insensitively as IAM does, so `iam:Pass*` counts as a PassRole grant.
  const grants = (pattern: string, action: string): boolean =>
    new RegExp(
      "^" +
        pattern
          .split("")
          .map((c) =>
            c === "*"
              ? ".*"
              : c === "?"
                ? "."
                : c.replace(/[.+^${}()|[\]\\]/g, "\\$&"),
          )
          .join("") +
        "$",
      "i",
    ).test(action);

  test("domain execution role custom policy conditions every PassRole on PassedToService", () => {
    const passRoleStatements = smusExecStatements().filter(
      (stmt) =>
        stmt.Effect === "Allow" &&
        actionsOf(stmt).some((a) => grants(a, "iam:PassRole")),
    );
    expect(passRoleStatements.length).toBeGreaterThan(0);

    for (const stmt of passRoleStatements) {
      // Exactly the SMUS services, under StringEquals: widening the list to
      // lambda or ec2 would let the role hand itself to arbitrary compute.
      expect(Object.keys(stmt.Condition ?? {})).toEqual(["StringEquals"]);
      const services: string[] =
        stmt.Condition.StringEquals["iam:PassedToService"];
      expect([...services].sort()).toEqual([
        "athena.amazonaws.com",
        "datazone.amazonaws.com",
        "glue.amazonaws.com",
        "lakeformation.amazonaws.com",
        "sagemaker.amazonaws.com",
      ]);
      // ...and only the execution role itself, never the prefixed wildcard
      // that would cover the Lake Formation admin and data-access roles.
      const resourceStr = JSON.stringify(stmt.Resource);
      expect(resourceStr).toContain(
        `:role/${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec"`,
      );
      expect(resourceStr).not.toContain("*");
    }
  });

  test("domain execution role PassRole names the role this stack creates", () => {
    // The grant and the role share one name; if they drifted, the role could
    // not pass itself and nothing would fail until runtime.
    const roles = template.findResources("AWS::IAM::Role", {
      Properties: {
        RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec`,
      },
    });
    expect(Object.keys(roles)).toHaveLength(1);
  });

  test("domain execution role custom policy grants no DataZone domain lifecycle or delete actions", () => {
    const granted = smusExecStatements()
      .filter((stmt) => stmt.Effect === "Allow")
      .flatMap(actionsOf);
    for (const forbidden of [
      "datazone:CreateDomain",
      "datazone:UpdateDomain",
      "datazone:DeleteDomain",
      "datazone:ListDomains",
      "datazone:DeleteProject",
      "datazone:DeleteEnvironment",
    ]) {
      // Matched as patterns, so datazone:* or datazone:Delete* also fails.
      expect(granted.filter((pattern) => grants(pattern, forbidden))).toEqual(
        [],
      );
    }
  });

  test("domain execution role custom policy still grants the DataZone project and environment actions SMUS needs", () => {
    const statement = smusExecStatements().find(
      (stmt) => stmt.Sid === "DataZoneProjectEnvironment",
    );
    expect(statement).toBeDefined();
    expect([...actionsOf(statement)].sort()).toEqual([
      "datazone:CreateEnvironment",
      "datazone:CreateProject",
      "datazone:GetEnvironment",
      "datazone:GetProject",
      "datazone:UpdateEnvironment",
      "datazone:UpdateProject",
    ]);
    // DataZone authorizes these against the domain ARN, so they are scoped
    // like GetDomain rather than granted on every domain in the account.
    expect(statement.Resource).toEqual(domainsInThisAccountAndRegion);
  });

  test("domain execution role grants no DataZone action on Resource *", () => {
    const unscoped = smusExecStatements().filter(
      (stmt) =>
        stmt.Effect === "Allow" &&
        actionsOf(stmt).some((a) => a.toLowerCase().startsWith("datazone:")) &&
        JSON.stringify(stmt.Resource) === JSON.stringify("*"),
    );
    expect(unscoped).toEqual([]);
  });

  test("domain execution role GetDomain is scoped to domains in this account and region", () => {
    const statement = smusExecStatements().find(
      (stmt) => stmt.Sid === "DataZoneDomainRead",
    );
    expect(statement).toBeDefined();
    expect(actionsOf(statement)).toEqual(["datazone:GetDomain"]);
    expect(statement.Resource).toEqual(domainsInThisAccountAndRegion);
  });

  test("domain execution role custom policy has scoped SageMaker resources", () => {
    // SageMaker operations must be scoped to specific resource types, not wildcard.
    const policy = Object.values(
      template.findResources("AWS::IAM::ManagedPolicy", {
        Properties: {
          ManagedPolicyName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-exec-policy`,
        },
      }),
    )[0] as any;

    expect(policy).toBeDefined();
    const sagemakerStatement = policy.Properties.PolicyDocument.Statement.find(
      (stmt: any) =>
        Array.isArray(stmt.Action) &&
        stmt.Action.includes("sagemaker:CreateDomain"),
    );
    expect(sagemakerStatement).toBeDefined();
    // Verify resources are scoped to specific types, not wildcard
    const resourceStr = JSON.stringify(sagemakerStatement.Resource);
    expect(resourceStr).toContain(":domain/*");
    expect(resourceStr).toContain(":user-profile/*");
    expect(resourceStr).toContain(":space/*");
  });

  test("domain login role has PassExecutionRole inline policy", () => {
    template.hasResourceProperties("AWS::IAM::Role", {
      Policies: Match.arrayWith([
        Match.objectLike({
          PolicyName: "PassExecutionRole",
        }),
      ]),
    });
  });

  test("domain login role trusts a specific admin role, not account root", () => {
    const loginRole = Object.values(
      template.findResources("AWS::IAM::Role", {
        Properties: {
          RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-login`,
        },
      }),
    )[0] as any;
    const trustJson = JSON.stringify(
      loginRole.Properties.AssumeRolePolicyDocument,
    );
    // Trust targets the specific admin federation role...
    expect(trustJson).toContain(":role/Admin");
    // ...and NOT the whole account root.
    expect(trustJson).not.toContain(":root");
  });

  test("domain login role has NO MFA deny by default", () => {
    const loginRole = Object.values(
      template.findResources("AWS::IAM::Role", {
        Properties: {
          RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-login`,
        },
      }),
    )[0] as any;
    const trustJson = JSON.stringify(
      loginRole.Properties.AssumeRolePolicyDocument,
    );
    // Default (no smus_require_mfa): some federated sessions report
    // mfaAuthenticated=false, so a BoolIfExists MFA deny would lock admins out.
    expect(trustJson).not.toContain("MultiFactorAuthPresent");
  });

  test("domain login role adds an MFA deny when smus_require_mfa is set", () => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, smus_require_mfa: "true" },
    });
    const depStack = new cdk.Stack(app, "DepStack2");
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const lambdaSecurityGroup = new ec2.SecurityGroup(depStack, "LambdaSG", {
      vpc,
      allowAllOutbound: true,
    });
    const rolesTable = new dynamodb.Table(depStack, "Roles", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
    const rrmTable = new dynamodb.Table(depStack, "RRM", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
    const mfaTemplate = Template.fromStack(
      new NamespaceStack(app, "TestNamespaceMfa", {
        ontologyEngineEndpoint: TEST_ONTOLOGY_ENDPOINT,
        vpc,
        lambdaSecurityGroup,
        rolesTable,
        resourceRoleMappingsTable: rrmTable,
      }),
    );
    mfaTemplate.hasResourceProperties("AWS::IAM::Role", {
      RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-smus-login`,
      AssumeRolePolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Sid: "DenyAssumeWithoutMFA",
            Effect: "Deny",
            Action: "sts:AssumeRole",
            Condition: {
              BoolIfExists: { "aws:MultiFactorAuthPresent": "false" },
            },
          }),
        ]),
      },
    });
  });

  describe("smus_admin_principal_arns parsing", () => {
    const A = "arn:aws:iam::111122223333:role/AdminA";
    const B = "arn:aws:iam::111122223333:role/AdminB";

    test("uses multiple comma-separated ARNs", () => {
      const trust = loginRoleTrustJson("MultiArn", {
        smus_admin_principal_arns: `${A},${B}`,
      });
      expect(trust).toContain(A);
      expect(trust).toContain(B);
      expect(trust).not.toContain(":root");
    });

    test("trims leading/trailing whitespace around ARNs", () => {
      const trust = loginRoleTrustJson("WhitespaceArn", {
        smus_admin_principal_arns: `  ${A} ,  ${B}  `,
      });
      // Trimmed ARNs are present; no space-prefixed variant leaks through.
      expect(trust).toContain(A);
      expect(trust).toContain(B);
      expect(trust).not.toContain(` ${A}`);
    });

    test("drops empty segments from mixed valid/empty input", () => {
      const trust = loginRoleTrustJson("MixedArn", {
        smus_admin_principal_arns: `${A},,${B}, `,
      });
      expect(trust).toContain(A);
      expect(trust).toContain(B);
      // No empty principal artifact.
      expect(trust).not.toContain('"AWS":[""]');
      expect(trust).not.toContain('""');
    });

    test("falls back to the default Admin role when value is whitespace-only", () => {
      const trust = loginRoleTrustJson("WhitespaceOnly", {
        smus_admin_principal_arns: "   ",
      });
      expect(trust).toContain(":role/Admin");
      expect(trust).not.toContain(":root");
    });

    test("falls back to the default Admin role when value is commas-only", () => {
      const trust = loginRoleTrustJson("CommasOnly", {
        smus_admin_principal_arns: ",, ,",
      });
      expect(trust).toContain(":role/Admin");
      expect(trust).not.toContain(":root");
    });

    test("rejects a wildcard principal (over-broad trust)", () => {
      expect(() =>
        loginRoleTrustJson("WildcardArn", {
          smus_admin_principal_arns: "*",
        }),
      ).toThrow(/invalid IAM role\/user ARNs/);
    });

    test("rejects a malformed ARN string", () => {
      expect(() =>
        loginRoleTrustJson("MalformedArn", {
          smus_admin_principal_arns: "not-an-arn",
        }),
      ).toThrow(/invalid IAM role\/user ARNs/);
    });

    test("accepts a valid IAM user ARN (not just roles)", () => {
      const userArn = "arn:aws:iam::111122223333:user/break-glass-admin";
      const trust = loginRoleTrustJson("UserArn", {
        smus_admin_principal_arns: userArn,
      });
      expect(trust).toContain(userArn);
    });
  });

  test("creates SSM parameter for domain ID", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/smus/domain-id`,
    });
  });

  test("creates Create Namespace Lambda in VPC with private subnets", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-namespace-api`,
      Runtime: "python3.12",
      Timeout: 15,
      MemorySize: 256,
      VpcConfig: {
        SubnetIds: Match.anyValue(),
        SecurityGroupIds: Match.anyValue(),
      },
      Environment: {
        Variables: Match.objectLike({
          NAMESPACES_TABLE: Match.anyValue(),
          ROLES_TABLE: Match.anyValue(),
          RESOURCE_ROLE_MAPPINGS_TABLE: Match.anyValue(),
          DATAZONE_DOMAIN_ID: Match.anyValue(),
        }),
      },
    });
  });

  test("Lambda has least-privilege DataZone CreateProject permission", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["datazone:CreateProject"]),
            Effect: "Allow",
          }),
        ]),
      },
    });
  });

  test("does not create the legacy datazone-project-access role", () => {
    const roles = template.findResources("AWS::IAM::Role");
    const legacy = Object.values(roles).find(
      (r) =>
        r.Properties?.RoleName ===
        `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-datazone-project-access`,
    );
    expect(legacy).toBeUndefined();
  });

  test("does not publish the legacy project-access-role-arn SSM param", () => {
    const params = template.findResources("AWS::SSM::Parameter");
    const legacy = Object.values(params).find(
      (p) =>
        p.Properties?.Name ===
        `/${DEFAULT_RESOURCE_PREFIX}/smus/project-access-role-arn`,
    );
    expect(legacy).toBeUndefined();
  });

  test("publishes the new dz-project-access-role-arn SSM param", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/smus/dz-project-access-role-arn`,
    });
  });

  test("lets same-account callers with tagged sessions assume dz-project-access", () => {
    const roles = template.findResources("AWS::IAM::Role", {
      Properties: {
        RoleName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-dz-project-access`,
      },
    });
    const [role] = Object.values(roles);
    expect(role).toBeDefined();
    // A session with transitive tags can only assume a role whose trust policy
    // also allows sts:TagSession. The principal stays this account only.
    expect(role.Properties.AssumeRolePolicyDocument.Statement).toEqual([
      {
        Effect: "Allow",
        Action: ["sts:AssumeRole", "sts:TagSession"],
        Principal: {
          AWS: {
            "Fn::Join": [
              "",
              [
                "arn:",
                { Ref: "AWS::Partition" },
                ":iam::",
                { Ref: "AWS::AccountId" },
                ":root",
              ],
            ],
          },
        },
      },
    ]);
  });

  test("NamespaceApiFn is granted read-only Query on the sources table ByNamespace GSI for the active-sources precondition check", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "dynamodb:Query",
            Resource: Match.arrayWith([
              {
                "Fn::Join": [
                  "",
                  Match.arrayWith([
                    Match.stringLikeRegexp("sources/index/ByNamespace"),
                  ]),
                ],
              },
            ]),
          }),
        ]),
      },
      PolicyName: Match.stringLikeRegexp("NamespaceApiFn"),
    });
  });

  test("NamespaceApiFn has SOURCES_TABLE in its environment", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("namespace-api$"),
      Environment: {
        Variables: Match.objectLike({
          SOURCES_TABLE: Match.anyValue(),
        }),
      },
    });
  });

  // When a VKG cluster is wired in, GetNamespace resolves VKG health from ECS
  // (resolve_vkg_health), which needs both VKG_CLUSTER_ARN and a scoped
  // ecs:DescribeServices grant. Without these, health resolves to UNKNOWN for
  // every namespace.
  describe("with vkgClusterArn", () => {
    const vkgClusterArn =
      "arn:aws:ecs:us-east-1:123456789012:cluster/coa-test-vkg";
    let vkgTemplate: Template;

    beforeAll(() => {
      const app = new cdk.App({ context: TEST_CONTEXT });
      const depStack = new cdk.Stack(app, "VkgDepStack");
      const vpc = new ec2.Vpc(depStack, "Vpc");
      const lambdaSecurityGroup = new ec2.SecurityGroup(depStack, "LambdaSG", {
        vpc,
        allowAllOutbound: true,
      });
      const rolesTable = new dynamodb.Table(depStack, "Roles", {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });
      const rrmTable = new dynamodb.Table(depStack, "RRM", {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });
      vkgTemplate = Template.fromStack(
        new NamespaceStack(app, "TestNamespaceVkg", {
          ontologyEngineEndpoint: TEST_ONTOLOGY_ENDPOINT,
          vpc,
          lambdaSecurityGroup,
          rolesTable,
          resourceRoleMappingsTable: rrmTable,
          vkgClusterArn,
        }),
      );
    });

    test("NamespaceApiFn has VKG_CLUSTER_ARN in its environment", () => {
      vkgTemplate.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("namespace-api$"),
        Environment: {
          Variables: Match.objectLike({
            VKG_CLUSTER_ARN: vkgClusterArn,
          }),
        },
      });
    });

    test("NamespaceApiFn is granted ecs read actions scoped to the VKG cluster", () => {
      vkgTemplate.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: [
                "ecs:DescribeServices",
                "ecs:ListTasks",
                "ecs:DescribeTasks",
              ],
              Effect: "Allow",
              Resource: "*",
              Condition: {
                ArnLike: { "ecs:cluster": vkgClusterArn },
              },
            }),
          ]),
        },
        PolicyName: Match.stringLikeRegexp("NamespaceApiFn"),
      });
    });
  });

  test("NamespaceApiFn omits VKG_CLUSTER_ARN when no cluster is wired in", () => {
    const fn = Object.values(
      template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-namespace-api`,
        },
      }),
    )[0] as any;
    expect(fn.Properties.Environment.Variables).not.toHaveProperty(
      "VKG_CLUSTER_ARN",
    );
  });
});

describe("NamespaceStack with a long resource_prefix", () => {
  it("keeps the namespace-deletion OpenSearch Serverless policy name valid", () => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, ...LONG_PREFIX_CONTEXT },
    });
    const depStack = new cdk.Stack(app, "LongPrefixDep");
    const vpc = new ec2.Vpc(depStack, "Vpc");
    const lambdaSecurityGroup = new ec2.SecurityGroup(depStack, "LambdaSG", {
      vpc,
      allowAllOutbound: true,
    });
    const table = (id: string) =>
      new dynamodb.Table(depStack, id, {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });
    const template = Template.fromStack(
      new NamespaceStack(app, "TestNamespaceLongPrefix", {
        ontologyEngineEndpoint: TEST_ONTOLOGY_ENDPOINT,
        vpc,
        lambdaSecurityGroup,
        rolesTable: table("Roles"),
        resourceRoleMappingsTable: table("RRM"),
      }),
    );
    expectValidAossNames(template);
  });
});
