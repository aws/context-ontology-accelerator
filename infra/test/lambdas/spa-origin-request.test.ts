// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The deployed Lambda@Edge source is intentionally plain dependency-free JS so
// CDK and Terraform package the exact same bytes.
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { handler } = require("../../lambda/spa-origin-request/index.js");

function event(uri: string, method = "GET") {
  return {
    Records: [
      {
        cf: {
          request: {
            uri,
            method,
            querystring: "keep=this",
            headers: { host: [{ key: "Host", value: "example.com" }] },
          },
        },
      },
    ],
  };
}

describe("SPA origin-request rewriter", () => {
  test.each(["/", "/namespaces", "/namespaces/abc", "/namespaces/abc/"])(
    "rewrites GET navigation %s",
    async (uri) => {
      const result = await handler(event(uri));
      expect(result.uri).toBe("/index.html");
      expect(result.querystring).toBe("keep=this");
      expect(result.headers.host[0].value).toBe("example.com");
    },
  );

  it("rewrites HEAD navigation", async () => {
    expect((await handler(event("/namespaces", "HEAD"))).uri).toBe(
      "/index.html",
    );
  });

  test.each([
    "/assets/app.js",
    "/assets/app.css",
    "/image.png",
    "/source.map",
  ])("preserves file-like path %s", async (uri) => {
    expect((await handler(event(uri))).uri).toBe(uri);
  });

  test.each(["POST", "PUT", "DELETE", "OPTIONS"])(
    "preserves extensionless %s requests",
    async (method) => {
      expect((await handler(event("/namespaces", method))).uri).toBe(
        "/namespaces",
      );
    },
  );
});
