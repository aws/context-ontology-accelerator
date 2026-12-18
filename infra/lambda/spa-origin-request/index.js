// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

"use strict";

/**
 * Rewrite SPA navigation requests before S3 origin lookup.
 *
 * CloudFront custom error responses cannot distinguish an S3 403 from a WAF
 * 403. Rewriting only navigation-shaped requests avoids masking either WAF
 * blocks or missing assets.
 */
exports.handler = async (event) => {
  const request = event.Records[0].cf.request;
  const method = request.method;
  const terminalSegment = request.uri.split("/").pop() ?? "";

  if (
    (method === "GET" || method === "HEAD") &&
    (request.uri === "/" || !terminalSegment.includes("."))
  ) {
    request.uri = "/index.html";
  }

  return request;
};
