// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Annotations, Template, Match } from "aws-cdk-lib/assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { StorageStack } from "../../lib/stacks/foundation/storage-stack";

const TEST_ENV = { account: "123456789012", region: "us-east-1" };

function buildStacks(context: Record<string, string> = {}): {
  network: NetworkStack;
  template: Template;
} {
  const app = new cdk.App({ context });
  const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
  const storage = new StorageStack(app, "TestStorage", {
    network,
    env: TEST_ENV,
  });
  return { network, template: Template.fromStack(storage) };
}

describe("StorageStack", () => {
  describe("Neptune", () => {
    it("creates a Neptune subnet group in private subnets", () => {
      const { template } = buildStacks();
      template.resourceCountIs("AWS::Neptune::DBSubnetGroup", 1);
    });

    it("creates a Neptune cluster with IAM auth and encryption enabled", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::Neptune::DBCluster", {
        IamAuthEnabled: true,
        StorageEncrypted: true,
      });
    });

    it("sets backup retention to 7 days", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::Neptune::DBCluster", {
        BackupRetentionPeriod: 7,
      });
    });

    it("deletion protection is off for non-prod environments", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::Neptune::DBCluster", {
        DeletionProtection: false,
      });
    });

    it("deletion protection is enabled for prod environment", () => {
      const app = new cdk.App();
      app.node.setContext("env", "prod");
      const network = new NetworkStack(app, "TestNetworkProd", {
        env: TEST_ENV,
      });
      const storage = new StorageStack(app, "TestStorageProd", {
        network,
        env: TEST_ENV,
      });
      const template = Template.fromStack(storage);
      template.hasResourceProperties("AWS::Neptune::DBCluster", {
        DeletionProtection: true,
      });
    });

    it("creates a Neptune instance with r8g.large by default", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::Neptune::DBInstance", {
        DBInstanceClass: "db.r8g.large",
      });
    });

    it("honours the neptune_instance_class context override", () => {
      const app = new cdk.App();
      app.node.setContext("neptune_instance_class", "db.r8g.2xlarge");
      const network = new NetworkStack(app, "TestNetworkNeptune", {
        env: TEST_ENV,
      });
      const storage = new StorageStack(app, "TestStorageNeptune", {
        network,
        env: TEST_ENV,
      });
      Template.fromStack(storage).hasResourceProperties(
        "AWS::Neptune::DBInstance",
        {
          DBInstanceClass: "db.r8g.2xlarge",
        },
      );
    });

    it("applies DESTROY removal policy to cluster and instance", () => {
      const { template } = buildStacks();
      // DESTROY removal policy adds DeletionPolicy: Delete to the resource
      template.hasResource("AWS::Neptune::DBCluster", {
        DeletionPolicy: "Delete",
      });
      template.hasResource("AWS::Neptune::DBInstance", {
        DeletionPolicy: "Delete",
      });
    });
  });

  describe("OpenSearch Serverless", () => {
    it("creates a VECTORSEARCH collection", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::OpenSearchServerless::Collection", {
        Type: "VECTORSEARCH",
      });
    });

    it("creates an encryption policy with AWS-owned key", () => {
      const { template } = buildStacks();
      template.hasResourceProperties(
        "AWS::OpenSearchServerless::SecurityPolicy",
        {
          Type: "encryption",
          Policy: Match.stringLikeRegexp('"AWSOwnedKey":true'),
        },
      );
    });

    it("creates a network policy with VPC endpoint for private access", () => {
      const { template } = buildStacks();
      template.hasResourceProperties(
        "AWS::OpenSearchServerless::SecurityPolicy",
        {
          Type: "network",
          Policy: {
            "Fn::Join": Match.arrayWith([
              Match.arrayWith([Match.stringLikeRegexp("SourceVPCEs")]),
            ]),
          },
        },
      );
    });

    it("allows the created aoss-data endpoint in the network policy", () => {
      const { template } = buildStacks();
      template.hasResourceProperties(
        "AWS::OpenSearchServerless::SecurityPolicy",
        {
          Type: "network",
          Policy: {
            "Fn::Join": [
              "",
              Match.arrayWith([
                Match.stringLikeRegexp('"SourceVPCEs":\\["$'),
                {
                  "Fn::ImportValue": Match.stringLikeRegexp("AossEndpoint"),
                },
              ]),
            ],
          },
        },
      );
    });

    it.each(["dev", "tst", "demo", "pentest", "beta", "prod", undefined])(
      "network policy is VPC-only for env=%s",
      (envName) => {
        const app = new cdk.App();
        if (envName) app.node.setContext("env", envName);
        const network = new NetworkStack(app, "N", { env: TEST_ENV });
        const storage = new StorageStack(app, "S", { network, env: TEST_ENV });
        const policies = Template.fromStack(storage).findResources(
          "AWS::OpenSearchServerless::SecurityPolicy",
          { Properties: { Type: "network" } },
        );
        const docs = Object.values(policies).map((p) =>
          JSON.stringify(p.Properties.Policy),
        );
        expect(docs).toHaveLength(1);
        expect(docs[0]).toContain("SourceVPCEs");
        expect(docs[0]).not.toContain("AllowFromPublic");
      },
    );

    it.each(["dev", "tst"])(
      "allows the supplied aoss-data endpoint when importing a VPC (env %s)",
      (envName) => {
        const { template } = buildStacks({
          env: envName,
          vpc_id: "vpc-0abc123",
          aoss_vpc_endpoint_id: "vpce-0abc123def4567890",
        });
        const [policy] = Object.values(
          template.findResources("AWS::OpenSearchServerless::SecurityPolicy", {
            Properties: { Type: "network" },
          }),
        );
        const rules = JSON.parse(String(policy.Properties.Policy));
        expect(rules[0].SourceVPCEs).toEqual(["vpce-0abc123def4567890"]);
      },
    );

    it("synthesizes an imported VPC with no explicit stack env, as app.ts does", () => {
      // app.ts passes no env: the account and region come from the CDK CLI.
      const saved = { ...process.env };
      process.env.CDK_DEFAULT_ACCOUNT = "123456789012";
      process.env.CDK_DEFAULT_REGION = "us-west-2";
      try {
        const app = new cdk.App({
          context: {
            env: "tst",
            vpc_id: "vpc-0abc123",
            aoss_vpc_endpoint_id: "vpce-0abc123def4567890",
          },
        });
        const network = new NetworkStack(app, "TestNetwork");
        const storage = new StorageStack(app, "TestStorage", { network });
        const template = Template.fromStack(storage);

        expect(storage.account).toBe(network.account);
        expect(storage.region).toBe(network.region);
        expect(storage.region).toBe("us-west-2");
        const [policy] = Object.values(
          template.findResources("AWS::OpenSearchServerless::SecurityPolicy", {
            Properties: { Type: "network" },
          }),
        );
        const rules = JSON.parse(String(policy.Properties.Policy));
        expect(rules[0].SourceVPCEs).toEqual(["vpce-0abc123def4567890"]);
        app.synth();
      } finally {
        process.env = { ...saved };
      }
    });

    it("collection depends on encryption and network policies", () => {
      const { template } = buildStacks();
      const collections = template.findResources(
        "AWS::OpenSearchServerless::Collection",
      );
      const collection = Object.values(collections)[0] as any;
      expect(collection.DependsOn).toBeDefined();
      expect(collection.DependsOn.length).toBeGreaterThanOrEqual(2);
    });

    it("does NOT create a broad admin/data-access policy on the collection", () => {
      const { template } = buildStacks();
      // Data-plane access is granted to specific workload roles in their own
      // service stacks — the storage stack must not seed a standing admin grant.
      const dataPolicies = template.findResources(
        "AWS::OpenSearchServerless::AccessPolicy",
      );
      for (const p of Object.values(dataPolicies) as any[]) {
        expect(JSON.stringify(p.Properties.Policy)).not.toContain(
          ":role/Admin",
        );
      }
    });
  });

  describe("Ontology artifacts bucket", () => {
    it("has a CORS rule allowing browser GET/HEAD/PUT (presigned upload + large-Turtle download)", () => {
      const { template } = buildStacks();
      // Without this rule the browser blocks the presigned request with a
      // NetworkError, even though server-side access succeeds. GET/HEAD are
      // needed to fetch large proposal Turtle directly from S3 (too big to
      // inline through the 6 MB API Gateway / Lambda response limit).
      template.hasResourceProperties("AWS::S3::Bucket", {
        BucketName: Match.stringLikeRegexp("ontology-artifacts-"),
        CorsConfiguration: {
          CorsRules: Match.arrayWith([
            Match.objectLike({
              AllowedMethods: ["GET", "HEAD", "PUT"],
              AllowedHeaders: ["*"],
              ExposedHeaders: ["ETag", "Content-Length", "Content-Type"],
              AllowedOrigins: ["*"],
            }),
          ]),
        },
      });
    });

    it("uses the provided allowedOrigin in the CORS rule when set", () => {
      const app = new cdk.App();
      const network = new NetworkStack(app, "TestNetwork2", { env: TEST_ENV });
      const storage = new StorageStack(app, "TestStorage2", {
        network,
        env: TEST_ENV,
        allowedOrigin: "https://example.cloudfront.net",
      });
      Template.fromStack(storage).hasResourceProperties("AWS::S3::Bucket", {
        BucketName: Match.stringLikeRegexp("ontology-artifacts-"),
        CorsConfiguration: {
          CorsRules: Match.arrayWith([
            Match.objectLike({
              AllowedOrigins: ["https://example.cloudfront.net"],
            }),
          ]),
        },
      });
    });
  });

  describe("S3 access logging", () => {
    it("provisions a dedicated access-logs target bucket", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::S3::Bucket", {
        BucketName: Match.stringLikeRegexp("storage-logs-"),
        PublicAccessBlockConfiguration: {
          BlockPublicAcls: true,
          BlockPublicPolicy: true,
          IgnorePublicAcls: true,
          RestrictPublicBuckets: true,
        },
        LifecycleConfiguration: {
          Rules: Match.arrayWith([
            Match.objectLike({ ExpirationInDays: 90, Status: "Enabled" }),
          ]),
        },
      });
    });

    it("versions the access-logs bucket and keeps an old version only a week", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::S3::Bucket", {
        BucketName: Match.stringLikeRegexp("storage-logs-"),
        VersioningConfiguration: { Status: "Enabled" },
        LifecycleConfiguration: {
          Rules: Match.arrayWith([
            Match.objectLike({
              Id: "expire-access-logs",
              ExpirationInDays: 90,
              NoncurrentVersionExpiration: { NoncurrentDays: 7 },
            }),
            Match.objectLike({
              Id: "remove-expired-delete-markers",
              ExpiredObjectDeleteMarker: true,
            }),
          ]),
        },
      });
    });

    it("enables server access logging on each data bucket with a distinct prefix", () => {
      const { template } = buildStacks();
      for (const [namePattern, prefix] of [
        ["athena-results-", "athena-results/"],
        ["athena-spill-", "athena-spill/"],
        ["ontology-artifacts-", "ontology-artifacts/"],
      ] as const) {
        template.hasResourceProperties("AWS::S3::Bucket", {
          BucketName: Match.stringLikeRegexp(namePattern),
          LoggingConfiguration: Match.objectLike({
            LogFilePrefix: prefix,
          }),
        });
      }
    });

    it("does not make the access-logs bucket self-log (avoids a delivery loop)", () => {
      const { template } = buildStacks();
      const buckets = template.findResources("AWS::S3::Bucket");
      const logBucket = Object.values(buckets).find((b: any) =>
        JSON.stringify(b.Properties?.BucketName ?? "").includes("storage-logs"),
      ) as any;
      expect(logBucket).toBeDefined();
      expect(logBucket.Properties.LoggingConfiguration).toBeUndefined();
    });
  });

  describe("Outputs", () => {
    it("exports Neptune endpoint, port, OpenSearch endpoint and collection name", () => {
      const { template } = buildStacks();
      expect(
        Object.keys(template.findOutputs("NeptuneClusterEndpointOutput"))
          .length,
      ).toBe(1);
      expect(
        Object.keys(template.findOutputs("NeptunePortOutput")).length,
      ).toBe(1);
      expect(
        Object.keys(template.findOutputs("OpenSearchEndpointOutput")).length,
      ).toBe(1);
      expect(
        Object.keys(template.findOutputs("OpenSearchCollectionNameOutput"))
          .length,
      ).toBe(1);
    });
  });

  describe("OCU capacity validation", () => {
    // NEXTGEN valid OCU values (both min and max): 0, 2, 4, 8, 16, or a
    // multiple of 16, up to 1696. max additionally cannot be 0.
    function buildWithOcu(min?: unknown, max?: unknown): () => void {
      return () => {
        const app = new cdk.App({
          context: {
            ...(min !== undefined ? { aoss_min_ocu: min } : {}),
            ...(max !== undefined ? { aoss_max_ocu: max } : {}),
          },
        });
        const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
        const storage = new StorageStack(app, "TestStorage", {
          network,
          env: TEST_ENV,
        });
        Template.fromStack(storage);
      };
    }

    it("accepts valid NEXTGEN values (0, 2, 16, multiple of 16)", () => {
      expect(buildWithOcu(0, 2)).not.toThrow();
      expect(buildWithOcu(16, 96)).not.toThrow();
      expect(buildWithOcu(32, 48)).not.toThrow();
    });

    it("rejects a min OCU that is not a NEXTGEN valid value", () => {
      expect(buildWithOcu(3, 96)).toThrow(/min OCU must be/);
      expect(buildWithOcu(6, 96)).toThrow(/min OCU must be/);
    });

    it("rejects a max OCU that is not a NEXTGEN valid value (not just odd)", () => {
      // 6, 10, 12 are even but NOT NEXTGEN-valid; the old `% 2` check wrongly allowed them.
      expect(buildWithOcu(2, 6)).toThrow(/max OCU must be/);
      expect(buildWithOcu(2, 10)).toThrow(/max OCU must be/);
      expect(buildWithOcu(2, 12)).toThrow(/max OCU must be/);
    });

    it("rejects max OCU of 0 (ceiling cannot be zero)", () => {
      expect(buildWithOcu(0, 0)).toThrow(/max OCU must be/);
    });

    it("rejects values above the 1696 NEXTGEN ceiling", () => {
      expect(buildWithOcu(2, 1712)).toThrow(/max OCU must be/);
      expect(buildWithOcu(1712, 1712)).toThrow(/min OCU must be/);
    });

    it("rejects min OCU greater than max OCU", () => {
      expect(buildWithOcu(16, 8)).toThrow(/cannot exceed/);
    });
  });

  describe("OCU capacity limits", () => {
    // `cdk deploy --context aoss_min_ocu=4` (what deploy.sh passes) arrives as a string.
    function storageWithContext(context: Record<string, string>): StorageStack {
      const app = new cdk.App({ context });
      const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
      return new StorageStack(app, "TestStorage", { network, env: TEST_ENV });
    }

    function capacityLimits(min: number, max: number) {
      return {
        CapacityLimits: {
          MinIndexingCapacityInOcu: min,
          MinSearchCapacityInOcu: min,
          MaxIndexingCapacityInOcu: max,
          MaxSearchCapacityInOcu: max,
        },
      };
    }

    const ZERO_FLOOR_WARNING = Match.stringLikeRegexp("AOSS min OCU is 0");

    it("defaults to a floor of 2 and a ceiling of 96 without a warning", () => {
      const storage = storageWithContext({});
      Template.fromStack(storage).hasResourceProperties(
        "AWS::OpenSearchServerless::CollectionGroup",
        capacityLimits(2, 96),
      );
      Annotations.fromStack(storage).hasNoWarning("*", ZERO_FLOOR_WARNING);
    });

    it("applies string context values to indexing and search", () => {
      const storage = storageWithContext({
        aoss_min_ocu: "4",
        aoss_max_ocu: "32",
      });
      Template.fromStack(storage).hasResourceProperties(
        "AWS::OpenSearchServerless::CollectionGroup",
        capacityLimits(4, 32),
      );
    });

    it("warns on a string floor of 0", () => {
      const storage = storageWithContext({ aoss_min_ocu: "0" });
      Template.fromStack(storage).hasResourceProperties(
        "AWS::OpenSearchServerless::CollectionGroup",
        capacityLimits(0, 96),
      );
      Annotations.fromStack(storage).hasWarning("*", ZERO_FLOOR_WARNING);
    });

    it("rejects an invalid string value", () => {
      expect(() => storageWithContext({ aoss_min_ocu: "3" })).toThrow(
        /min OCU must be/,
      );
    });
  });
});
