// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

"use strict";

const COOKIE = "scl-test-session=authorized";

function redirect(location, cookie) {
  const headers = {
    location: [{ key: "Location", value: location }],
    "cache-control": [{ key: "Cache-Control", value: "no-store" }],
  };
  if (cookie) {
    headers["set-cookie"] = [{ key: "Set-Cookie", value: cookie }];
  }
  return { status: "302", statusDescription: "Found", headers };
}

exports.handler = async (event) => {
  const request = event.Records[0].cf.request;
  if (request.uri === "/__auth/login") {
    return redirect("/__auth/callback", `${COOKIE}; Path=/; Secure; HttpOnly`);
  }
  if (request.uri === "/__auth/callback") {
    return redirect("/", `${COOKIE}; Path=/; Secure; HttpOnly`);
  }
  if (request.uri === "/__auth/logout") {
    return redirect(
      "/__auth/login",
      "scl-test-session=; Path=/; Max-Age=0; Secure; HttpOnly",
    );
  }
  const cookies = request.headers.cookie ?? [];
  if (cookies.some(({ value }) => value.includes(COOKIE))) {
    return request;
  }
  return redirect("/__auth/login");
};
