// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The runtime SHACL feature is called "rules" in the UI. The older name
 * "data quality" must not return in an English string, a Japanese string or
 * the comments that describe the feature. This scans every non-test source
 * file under src (the English `t("…")` literals and `messages.ja.ts` included).
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, it, expect } from "vitest";

const SRC = join(__dirname, "..");
const E2E = join(__dirname, "..", "..", "tests", "e2e");

const BANNED_EN = /data[\s-]+quality/i;
const BANNED_JA = /データ品質/;

function findBannedTerms(text: string): string[] {
  const hits: string[] = [];
  text.split("\n").forEach((line, i) => {
    if (BANNED_EN.test(line) || BANNED_JA.test(line)) {
      hits.push(`${i + 1}: ${line.trim()}`);
    }
  });
  return hits;
}

/** Every file under `dir` that `include` accepts, skipping node_modules. */
function walk(dir: string, include: (name: string) => boolean): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) {
      if (name !== "node_modules") out.push(...walk(full, include));
    } else if (include(name)) {
      out.push(full);
    }
  }
  return out;
}

const isSource = (name: string): boolean =>
  /\.(ts|tsx|css)$/.test(name) && !/\.(test|spec)\.(ts|tsx)$/.test(name);
const isE2eFile = (name: string): boolean => name.endsWith(".ts");

/** The banned-term hits in `files`, as `path:line: text`, relative to `root`. */
function offendersIn(root: string, files: string[]): string[] {
  return files.flatMap((file) =>
    findBannedTerms(readFileSync(file, "utf8")).map(
      (hit) => `${relative(root, file)}:${hit}`,
    ),
  );
}

describe("rule terminology", () => {
  it("flags the retired names", () => {
    expect(findBannedTerms('t("Data quality validation")')).toHaveLength(1);
    expect(findBannedTerms('t("2 data-quality warnings")')).toHaveLength(1);
    expect(findBannedTerms('"データ品質検証": "x"')).toHaveLength(1);
    expect(findBannedTerms('t("Rule validation")')).toHaveLength(0);
  });

  it("keeps the retired name out of user-facing source and the Japanese catalog", () => {
    expect(offendersIn(SRC, walk(SRC, isSource))).toEqual([]);
  });

  it("keeps the retired name out of the end-to-end specs and page objects", () => {
    expect(offendersIn(E2E, walk(E2E, isE2eFile))).toEqual([]);
  });
});
