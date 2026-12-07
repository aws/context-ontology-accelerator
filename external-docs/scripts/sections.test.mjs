// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The collapsible-section split keeps every line, nests `###` under `##`, and ignores headings in code fences. */

import { test } from "node:test";
import assert from "node:assert/strict";
import { parseSections } from "../src/utils/sections.ts";

const flat = (parsed) => {
  const out = [parsed.intro];
  const walk = (s) => {
    out.push(s.heading, s.body);
    s.children.forEach(walk);
  };
  parsed.sections.forEach(walk);
  return out.join("\n");
};

const md = [
  "# Title", "lead", "## One", "text", "### Inner", "inner text", "## Two",
  "```bash", "## not a heading", "```", "tail",
].join("\n");

test("h2 split keeps h3 headings in the body", () => {
  const p = parseSections(md, [2]);
  assert.deepEqual(p.sections.map((s) => s.heading), ["## One", "## Two"]);
  assert.ok(p.sections[0].body.includes("### Inner"));
  assert.equal(p.intro, "# Title\nlead");
});

test("h2 and h3 split nests each h3 under its h2", () => {
  const p = parseSections(md, [2, 3]);
  assert.deepEqual(p.sections[0].children.map((s) => s.heading), ["### Inner"]);
  assert.equal(p.sections[1].children.length, 0);
});

test("a heading inside a code fence starts no section", () => {
  const p = parseSections(md, [2]);
  assert.ok(p.sections[1].body.includes("## not a heading"));
});

test("no line is lost", () => {
  for (const levels of [[2], [2, 3]]) assert.equal(flat(parseSections(md, levels)), md);
});
