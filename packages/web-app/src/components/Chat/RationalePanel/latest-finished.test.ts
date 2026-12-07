// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { ChatMessage } from "@app-types";
import { latestFinishedMessage } from "./latest-finished";

const at = new Date("2026-01-01T12:00:00Z");
const answered: ChatMessage = {
  id: "a1",
  role: "assistant",
  content: "",
  timestamp: at,
  response: {
    result: {
      tier: 3,
      confidence: { score: 1, rationale: "" },
      partial: false,
    },
  },
};
const failed: ChatMessage = {
  id: "a2",
  role: "assistant",
  content: "",
  timestamp: at,
  error: { error: "QueryRejectedError", message: "bad", statusCode: 400 },
};
const loading: ChatMessage = {
  id: "a3",
  role: "assistant",
  content: "",
  timestamp: at,
  isLoading: true,
};
const user: ChatMessage = {
  id: "u1",
  role: "user",
  content: "q",
  timestamp: at,
};

describe("latestFinishedMessage", () => {
  it("is the newest answer or error, skipping a request still running", () => {
    expect(
      latestFinishedMessage([answered, user, failed, user, loading])?.id,
    ).toBe("a2");
  });

  it("is undefined before any answer", () => {
    expect(latestFinishedMessage([user, loading])).toBeUndefined();
  });
});
