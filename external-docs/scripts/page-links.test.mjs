// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A link from one docs page to another (`](other.md)`, `](other.md#part)`) works in the docs site only when
 * `MarkdownPage` maps the file to a page id; an unmapped one stays a relative href that leads nowhere.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const contentDir = join(root, "content");
const mapped = new Set(
  [
    ...readFileSync(join(root, "src", "components", "MarkdownPage.tsx"), "utf8").matchAll(
      /'([\w.-]+\.md)':\s*'[\w-]+'/g,
    ),
  ].map((m) => m[1]),
);

test("every link to another docs page names a page the site maps", () => {
  const unmapped = [];
  for (const file of readdirSync(contentDir).filter((f) => f.endsWith(".md"))) {
    const text = readFileSync(join(contentDir, file), "utf8");
    for (const m of text.matchAll(/\]\(([\w.-]+\.md)(?:#[^)]*)?\)/g)) {
      if (!mapped.has(m[1])) unmapped.push(`${file} -> ${m[1]}`);
    }
  }
  assert.deepEqual(unmapped, []);
});
