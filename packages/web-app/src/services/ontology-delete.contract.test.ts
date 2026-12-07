// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The console's ontology delete always names the ontology. The API now refuses a DELETE on
 * /namespaces/{ns}/ontologies without a non-empty `ontology_id` (and the camelCase spelling), because the engine reads
 * a bare DELETE as "wipe the namespace". This pins that the console's only caller sends the query parameter the API
 * requires, under the name the API requires, and that no other console code issues that DELETE.
 */
import * as fs from "fs";
import * as path from "path";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "@components/ApiClientProvider";
import { deleteOntology } from "./ontology-engine";

const SRC = path.resolve(__dirname, "..");

function sources(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return sources(full);
    return /\.(ts|tsx)$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name)
      ? [full]
      : [];
  });
}

describe("the console's ontology delete", () => {
  it("names the ontology in ontology_id", async () => {
    const del = vi.fn().mockResolvedValue(undefined);
    const apiClient = {
      get: vi.fn(),
      post: vi.fn(),
      put: vi.fn(),
      del,
    } as unknown as ApiClient;
    await deleteOntology(apiClient, "ns-1", "https://example.org/onto#v1");
    const [[sent]] = del.mock.calls;
    const url = new URL(String(sent), "https://api.example.test");
    expect(url.pathname).toBe("/namespaces/ns-1/ontologies");
    expect(url.searchParams.get("ontology_id")).toBe(
      "https://example.org/onto#v1",
    );
    expect(url.searchParams.has("ontologyId")).toBe(false);
  });

  it("is the only console code that deletes on the ontologies collection", () => {
    const callers = sources(SRC).filter((file) =>
      /del<[^>]*>\(\s*`[^`]*\/ontologies[?`]/.test(
        fs.readFileSync(file, "utf8"),
      ),
    );
    expect(callers.map((file) => path.relative(SRC, file))).toEqual([
      path.join("services", "ontology-engine.ts"),
    ]);
  });
});
