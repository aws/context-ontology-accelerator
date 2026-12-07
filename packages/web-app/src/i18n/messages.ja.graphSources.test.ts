// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { MESSAGES_JA } from "./messages.ja";

// The graph-source screens are translated; a catalogue edit must not put the English back.
const GRAPH_SOURCE_KEYS = [
  "Graph endpoint",
  "Named graph",
  "SPARQL endpoint",
  "SPARQL endpoint is required.",
  "Answered from",
  "Last verified",
];

describe("the Japanese catalogue's graph-source strings", () => {
  const catalogue: Record<string, string> = MESSAGES_JA;

  it.each(GRAPH_SOURCE_KEYS)("translates %s", (english) => {
    expect(catalogue[english]).toBeTruthy();
    expect(catalogue[english]).not.toBe(english);
  });
});
