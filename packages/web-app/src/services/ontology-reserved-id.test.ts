// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The ontology engine refuses an upload or import under the governed-metrics ontology id, the graph metric-service
 * writes, and refuses it on its graph and embedding reads too. This pins that the console never sends that id: its
 * upload request carries no ontology id at all, its import and its graph reads name only the id they are given, and
 * the only place the console names the reserved id is graph search's exclude filter.
 */
import * as fs from "fs";
import * as path from "path";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  getOntologyOverview,
  searchEntitiesPaged,
  uploadOntologyFile,
} from "./ontology-engine";
import type { ApiClient } from "@components/ApiClientProvider";

const RESERVED = "urn:coa:vocab#GovernedMetrics";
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

describe("the governed-metrics ontology id is never sent by the console", () => {
  let post: ReturnType<typeof vi.fn>;
  let apiClient: ApiClient;

  beforeEach(() => {
    post = vi
      .fn()
      .mockResolvedValueOnce({
        uploadUrl: "https://bucket.example.test/put",
        s3Key: "k",
      })
      .mockResolvedValueOnce({ jobId: "j" });
    apiClient = {
      get: vi.fn(),
      post,
      put: vi.fn(),
      del: vi.fn(),
    } as unknown as ApiClient;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true }));
  });

  it("asks for an upload URL with a file name and type only, and imports under the id the user typed", async () => {
    const file = new File(["@prefix ex: <http://example.org/> ."], "ex.ttl");
    await uploadOntologyFile(
      apiClient,
      "ns-1",
      "https://example.org/onto",
      "Example",
      file,
    );

    const [[uploadPath, uploadBody], [ingestPath, ingestBody]] =
      post.mock.calls;
    expect(uploadPath).toBe("/namespaces/ns-1/ontologies/upload-url");
    expect(Object.keys(uploadBody).sort()).toEqual([
      "content_type",
      "filename",
    ]);
    expect(ingestPath).toBe(
      `/namespaces/ns-1/ontologies/${encodeURIComponent("https://example.org/onto")}/ingest-from-s3`,
    );
    expect(JSON.stringify([uploadBody, ingestBody])).not.toContain(RESERVED);
  });

  it("names the reserved id only as a read filter", () => {
    const uses = sources(SRC).flatMap((file) =>
      fs
        .readFileSync(file, "utf8")
        .split("\n")
        .filter((line) => line.includes(RESERVED))
        .map((line) => `${path.relative(SRC, file)}: ${line.trim()}`),
    );
    expect(uses.length).toBeGreaterThan(0);
    for (const use of uses) {
      expect(use).toMatch(/exclude_ontology_id:/);
    }
  });

  it("scopes its graph reads only to the ontology it is given", async () => {
    const get = vi
      .fn()
      .mockResolvedValue({ hits: [], total_count: 0, classes: [] });
    const reader = { ...apiClient, get } as unknown as ApiClient;
    await searchEntitiesPaged(reader, "ns-1", "metric", {
      ontology_id: "https://example.org/onto",
    });
    await getOntologyOverview(reader, "ns-1", "https://example.org/onto");
    const paths = get.mock.calls.map(([p]) => decodeURIComponent(String(p)));
    expect(paths).toHaveLength(2);
    for (const p of paths) {
      expect(p).toContain("ontology_id=https://example.org/onto");
      expect(p).not.toContain(RESERVED);
    }
  });
});
