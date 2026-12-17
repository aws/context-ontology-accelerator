// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as s3 from "aws-cdk-lib/aws-s3";
import { PrivateModeAspect } from "../../lib/aspects/private-mode";
import {
  certificateRegion,
  isCidr,
  isOpenCidr,
  resolveDeploymentMode,
  resolvePrivateModeConfig,
} from "../../lib/utils/private-mode";

const CERT_USE1 =
  "arn:aws:acm:us-east-1:111122223333:certificate/00000000-0000-0000-0000-000000000000";
const CERT_USW2 =
  "arn:aws:acm:us-west-2:111122223333:certificate/00000000-0000-0000-0000-000000000000";

function nodeWith(context: Record<string, unknown>) {
  return new cdk.App({ context }).node;
}

const VALID = {
  deployment_mode: "private",
  ui_domain: "coa.acme.internal",
  ui_cert_arn: CERT_USE1,
  ingress_cidrs: "10.20.0.0/16, 10.30.0.0/16",
};

describe("resolveDeploymentMode", () => {
  it("defaults to public when unset, so existing deployments are unaffected", () => {
    expect(resolveDeploymentMode(nodeWith({}))).toBe("public");
  });

  it("treats an empty value as unset", () => {
    expect(resolveDeploymentMode(nodeWith({ deployment_mode: "  " }))).toBe(
      "public",
    );
  });

  it.each(["public", "private", "PRIVATE", " Private "])("accepts %p", (v) => {
    expect(resolveDeploymentMode(nodeWith({ deployment_mode: v }))).toBe(
      v.trim().toLowerCase(),
    );
  });

  it("fails on any other value instead of falling back", () => {
    expect(() =>
      resolveDeploymentMode(nodeWith({ deployment_mode: "hybrid" })),
    ).toThrow(
      /deployment_mode.*SCL_DEPLOYMENT_MODE.*public, private.*"hybrid"/,
    );
  });
});

describe("resolvePrivateModeConfig", () => {
  it("returns the settings for a valid private config", () => {
    const cfg = resolvePrivateModeConfig(nodeWith(VALID), "us-east-1");
    expect(cfg).toEqual({
      uiDomainName: "coa.acme.internal",
      uiCertificateArn: CERT_USE1,
      ingressCidrs: ["10.20.0.0/16", "10.30.0.0/16"],
      wafEnabled: true,
    });
  });

  it("keeps an optional private hosted zone", () => {
    const cfg = resolvePrivateModeConfig(
      nodeWith({ ...VALID, private_zone_id: "Z0123456789ABC" }),
      "us-east-1",
    );
    expect(cfg.privateZoneId).toBe("Z0123456789ABC");
  });

  it.each([
    ["off", false],
    ["false", false],
    ["on", true],
    ["yes", true],
  ])("private_waf=%p → wafEnabled=%p", (v, expected) => {
    const cfg = resolvePrivateModeConfig(
      nodeWith({ ...VALID, private_waf: v }),
      "us-east-1",
    );
    expect(cfg.wafEnabled).toBe(expected);
  });

  it("fails on a bad private_waf value", () => {
    expect(() =>
      resolvePrivateModeConfig(
        nodeWith({ ...VALID, private_waf: "maybe" }),
        "us-east-1",
      ),
    ).toThrow(/private_waf.*on or off/);
  });

  it("requires ui_domain", () => {
    const { ui_domain: _d, ...ctx } = VALID;
    expect(() => resolvePrivateModeConfig(nodeWith(ctx), "us-east-1")).toThrow(
      /requires context `ui_domain` \(env SCL_UI_DOMAIN\)/,
    );
  });

  it("requires ui_cert_arn", () => {
    const { ui_cert_arn: _c, ...ctx } = VALID;
    expect(() => resolvePrivateModeConfig(nodeWith(ctx), "us-east-1")).toThrow(
      /requires context `ui_cert_arn` \(env SCL_UI_CERT_ARN\)/,
    );
  });

  it("requires the certificate in the deploy region", () => {
    expect(() =>
      resolvePrivateModeConfig(
        nodeWith({ ...VALID, ui_cert_arn: CERT_USW2 }),
        "us-east-1",
      ),
    ).toThrow(/is in us-west-2.*deploy region us-east-1/);
  });

  it("skips the region check when no deploy region is known", () => {
    expect(() =>
      resolvePrivateModeConfig(
        nodeWith({ ...VALID, ui_cert_arn: CERT_USW2 }),
        undefined,
      ),
    ).not.toThrow();
  });

  it("requires ingress_cidrs", () => {
    const { ingress_cidrs: _i, ...ctx } = VALID;
    expect(() => resolvePrivateModeConfig(nodeWith(ctx), "us-east-1")).toThrow(
      /requires context `ingress_cidrs` \(env SCL_INGRESS_CIDRS\)/,
    );
  });

  it("rejects an ingress list with no CIDR", () => {
    expect(() =>
      resolvePrivateModeConfig(
        nodeWith({ ...VALID, ingress_cidrs: " , " }),
        "us-east-1",
      ),
    ).toThrow(/at least one CIDR/);
  });

  it.each(["0.0.0.0/0", "::/0", "10.0.0.0/8,0.0.0.0/0"])(
    "rejects open ingress %p",
    (c) => {
      expect(() =>
        resolvePrivateModeConfig(
          nodeWith({ ...VALID, ingress_cidrs: c }),
          "us-east-1",
        ),
      ).toThrow(/must not include/);
    },
  );

  it.each(["10.0.0.0", "10.0.0.0/33", "300.1.1.1/16", "corp-network"])(
    "rejects invalid CIDR %p",
    (c) => {
      expect(() =>
        resolvePrivateModeConfig(
          nodeWith({ ...VALID, ingress_cidrs: c }),
          "us-east-1",
        ),
      ).toThrow(/invalid CIDR/);
    },
  );

  it("accepts IPv6 ranges", () => {
    const cfg = resolvePrivateModeConfig(
      nodeWith({ ...VALID, ingress_cidrs: "fd00:10::/48" }),
      "us-east-1",
    );
    expect(cfg.ingressCidrs).toEqual(["fd00:10::/48"]);
  });
});

describe("CIDR and certificate helpers", () => {
  it.each(["10.0.0.0/16", "192.168.1.0/24", "0.0.0.0/0", "fd00::/8", "::/0"])(
    "isCidr(%p) is true",
    (c) => expect(isCidr(c)).toBe(true),
  );
  it("isOpenCidr flags /0 only", () => {
    expect(isOpenCidr("0.0.0.0/0")).toBe(true);
    expect(isOpenCidr("::/0")).toBe(true);
    expect(isOpenCidr("10.0.0.0/8")).toBe(false);
  });
  it("certificateRegion reads the ACM region, or undefined", () => {
    expect(certificateRegion(CERT_USE1)).toBe("us-east-1");
    expect(certificateRegion("not-an-arn")).toBeUndefined();
    expect(
      certificateRegion(cdk.Lazy.string({ produce: () => CERT_USE1 })),
    ).toBeUndefined();
  });
});

describe("PrivateModeAspect", () => {
  it("passes when no rule objects", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "S");
    new s3.Bucket(stack, "B");
    cdk.Aspects.of(app).add(new PrivateModeAspect([() => undefined]));
    expect(() => app.synth()).not.toThrow();
  });

  it("fails the synth with the rule's message and the construct path", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "S");
    new s3.Bucket(stack, "B");
    cdk.Aspects.of(app).add(
      new PrivateModeAspect([
        (n) =>
          n instanceof s3.CfnBucket
            ? "buckets are not allowed here"
            : undefined,
      ]),
    );
    expect(() => app.synth()).toThrow(
      /Private mode: buckets are not allowed here \(at S\/B\/Resource\)/,
    );
  });
});
