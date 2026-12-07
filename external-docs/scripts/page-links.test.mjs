// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A link from one docs page to another (`](other.md)`, `](other.md#part)`, `](../other.md)`) works in the docs
 * site only when `MarkdownPage` maps the file it resolves to, relative to the linking page's folder, to a page id;
 * an unmapped one stays a relative href that leads nowhere.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { resolvePagePath } from "../src/utils/pageLinks.ts";
import { contentDir, pagesUnder } from "./pages-under.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const mapped = new Set(
  [
    ...readFileSync(join(root, "src", "components", "MarkdownPage.tsx"), "utf8").matchAll(
      /'([\w./-]+\.md)':\s*'[\w-]+'/g,
    ),
  ].map((m) => m[1]),
);

test("every link to another docs page names a page the site maps", () => {
  const unmapped = [];
  for (const file of pagesUnder()) {
    const text = readFileSync(join(contentDir, file), "utf8");
    for (const m of text.matchAll(/\]\(((?:\.\.\/|[\w-]+\/)*[\w.-]+\.md)(?:#[^)]*)?\)/g)) {
      const target = resolvePagePath(m[1], file);
      if (!mapped.has(target)) unmapped.push(`${file} -> ${m[1]}`);
    }
  }
  assert.deepEqual(unmapped, []);
});

test("the page walk finds pages in subfolders", () => {
  assert.ok(pagesUnder().includes("workflow-agents/guide.md"));
});

test("resolvePagePath resolves a link against the folder of the page it is on", () => {
  assert.equal(resolvePagePath("guide.md", "workflow-agents/runbook.md"), "workflow-agents/guide.md");
  assert.equal(resolvePagePath("../rules.md", "workflow-agents/runbook.md"), "rules.md");
  assert.equal(resolvePagePath("./guide.md#safety-model", "workflow-agents/runbook.md"), "workflow-agents/guide.md");
  assert.equal(resolvePagePath("workflow-agents/guide.md", "rules.md"), "workflow-agents/guide.md");
  assert.equal(resolvePagePath("rules.md"), "rules.md");
});
