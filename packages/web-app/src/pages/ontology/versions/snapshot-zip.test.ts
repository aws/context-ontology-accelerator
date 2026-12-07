// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiClient } from "@components/ApiClientProvider";
import {
  downloadVersionSnapshot,
  SnapshotFileError,
  snapshotJson,
} from "./snapshot-zip";

const getOntologyVersion = vi.fn();
vi.mock("../../../services/ontology-engine", () => ({
  getOntologyVersion: (...a: unknown[]) => getOntologyVersion(...a),
}));
const downloadBlob = vi.fn();
vi.mock("@utils/download", () => ({
  downloadBlob: (...a: unknown[]) => downloadBlob(...a),
}));
const zipStored = vi.hoisted(() => vi.fn());
vi.mock("@utils/zip", async (importOriginal) => {
  const zip = await importOriginal<typeof import("@utils/zip")>();
  zipStored.mockImplementation(zip.zipStored);
  return {
    ...zip,
    zipStored: (...a: Parameters<typeof zip.zipStored>) => zipStored(...a),
  };
});

const api = { get: vi.fn() } as unknown as ApiClient;

const FILES: Record<string, string> = {
  "ontology.ttl": "@prefix ex: <http://e/> .\nex:Order a ex:Thing .\n",
  "diff.json": '{"classes": {"added": ["http://e/Order"]}}\n',
  "vkg/schema.sql": "CREATE TABLE orders (id int);\n",
};
const bytes = (text: string) => new TextEncoder().encode(text);
const sha256 = (text: string) =>
  createHash("sha256").update(text, "utf8").digest("hex");

const MANIFEST = {
  formatVersion: 1,
  namespace: "ns",
  version: 5,
  createdBy: "ユーザー",
  files: Object.fromEntries(
    Object.entries(FILES).map(([file, text]) => [
      file,
      { sha256: sha256(text), bytes: bytes(text).length },
    ]),
  ),
};

/** The answer to the fresh GetOntologyVersion: links this download has not seen before. */
const FRESH = {
  version: {
    version: 5,
    status: "PUBLISHED",
    createdAt: "2026-10-24T07:51:24Z",
  },
  manifest: MANIFEST,
  diff: {},
  downloadUrls: Object.fromEntries(
    Object.keys(FILES).map((file) => [
      file,
      `https://s3.example/fresh/${file}`,
    ]),
  ),
  breakingMetrics: [],
};

const fetchMock = vi.fn();

/** Serves each fresh link its file, unless `override` answers for it. */
function serveFiles(
  override: (file: string) => Response | undefined = () => undefined,
) {
  fetchMock.mockImplementation(async (url: string) => {
    const file = url.replace("https://s3.example/fresh/", "");
    return override(file) ?? new Response(bytes(FILES[file]));
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("fetch", fetchMock);
  getOntologyVersion.mockResolvedValue(FRESH);
  serveFiles();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("snapshotJson", () => {
  it("writes JSON the way the engine's snapshot.dumps does", () => {
    // Python: json.dumps(value, sort_keys=True, indent=2) + "\n".
    expect(
      snapshotJson({
        version: 5,
        createdBy: "ユーザー",
        files: {
          "vkg/schema.sql": { sha256: "ab", bytes: 10 },
          "diff.json": { sha256: "cd", bytes: 2 },
        },
        parentVersion: null,
        sourceProposals: [],
        "10": 1,
        "9": 2,
        "😀": 3,
        "！": 4,
      }),
    ).toBe(
      '{\n  "10": 1,\n  "9": 2,\n  "createdBy": "\\u30e6\\u30fc\\u30b6\\u30fc",\n  "files": {\n    "diff.json": {\n      "bytes": 2,\n      "sha256": "cd"\n    },\n    "vkg/schema.sql": {\n      "bytes": 10,\n      "sha256": "ab"\n    }\n  },\n  "parentVersion": null,\n  "sourceProposals": [],\n  "version": 5,\n  "\\uff01": 4,\n  "\\ud83d\\ude00": 3\n}\n',
    );
  });
});

describe("downloadVersionSnapshot", () => {
  it("zips every file from fresh links, with manifest.json, under one folder", async () => {
    const name = await downloadVersionSnapshot(
      api,
      "ns",
      5,
      new AbortController().signal,
    );

    expect(name).toBe("ns-v5.zip");
    expect(getOntologyVersion).toHaveBeenCalledWith(api, "ns", 5);
    expect(fetchMock.mock.calls.map(([url]) => url).sort()).toEqual(
      Object.values(FRESH.downloadUrls).sort(),
    );
    const [entries, modified] = zipStored.mock.calls[0];
    expect(entries.map((e: { name: string }) => e.name)).toEqual([
      "ns-v5/diff.json",
      "ns-v5/ontology.ttl",
      "ns-v5/vkg/schema.sql",
      "ns-v5/manifest.json",
    ]);
    for (const [file, text] of Object.entries(FILES)) {
      const entry = entries.find(
        (e: { name: string }) => e.name === `ns-v5/${file}`,
      );
      expect(entry.data).toEqual(bytes(text));
    }
    expect(new TextDecoder().decode(entries[3].data)).toBe(
      snapshotJson(MANIFEST),
    );
    expect(modified).toEqual(new Date("2026-10-24T07:51:24Z"));

    expect(downloadBlob).toHaveBeenCalledTimes(1);
    const [saved, blob] = downloadBlob.mock.calls[0];
    expect(saved).toBe("ns-v5.zip");
    expect(blob).toBe(zipStored.mock.results[0].value);
  });

  it("names the file a link refused, and saves nothing", async () => {
    serveFiles((file) =>
      file === "ontology.ttl"
        ? new Response("denied", { status: 403 })
        : undefined,
    );
    const failure = downloadVersionSnapshot(
      api,
      "ns",
      5,
      new AbortController().signal,
    );
    await expect(failure).rejects.toBeInstanceOf(SnapshotFileError);
    await expect(failure).rejects.toMatchObject({
      file: "ontology.ttl",
      problem: { kind: "status", status: 403 },
    });
    expect(downloadBlob).not.toHaveBeenCalled();
  });

  it("names the file a network or CORS error stopped", async () => {
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(
      downloadVersionSnapshot(api, "ns", 5, new AbortController().signal),
    ).rejects.toMatchObject({
      file: "diff.json",
      problem: { kind: "network", message: "Failed to fetch" },
    });
    expect(downloadBlob).not.toHaveBeenCalled();
  });

  it("rejects a file whose size differs from the manifest", async () => {
    serveFiles((file) =>
      file === "diff.json" ? new Response(bytes("{}\n")) : undefined,
    );
    await expect(
      downloadVersionSnapshot(api, "ns", 5, new AbortController().signal),
    ).rejects.toMatchObject({
      file: "diff.json",
      problem: {
        kind: "size",
        expected: MANIFEST.files["diff.json"].bytes,
        received: 3,
      },
    });
    expect(downloadBlob).not.toHaveBeenCalled();
  });

  it("rejects a file whose SHA-256 differs from the manifest", async () => {
    // Same length, other bytes.
    const tampered = FILES["vkg/schema.sql"].replace("orders", "ORDERS");
    serveFiles((file) =>
      file === "vkg/schema.sql" ? new Response(bytes(tampered)) : undefined,
    );
    await expect(
      downloadVersionSnapshot(api, "ns", 5, new AbortController().signal),
    ).rejects.toMatchObject({
      file: "vkg/schema.sql",
      problem: { kind: "checksum" },
    });
    expect(downloadBlob).not.toHaveBeenCalled();
  });

  it("passes on the API's error when the fresh links cannot be had", async () => {
    getOntologyVersion.mockRejectedValue(new Error("Version 5 not found"));
    await expect(
      downloadVersionSnapshot(api, "ns", 5, new AbortController().signal),
    ).rejects.toThrow("Version 5 not found");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("saves nothing once aborted", async () => {
    const controller = new AbortController();
    serveFiles(() => {
      controller.abort();
      return undefined;
    });
    await expect(
      downloadVersionSnapshot(api, "ns", 5, controller.signal),
    ).rejects.toThrow();
    expect(fetchMock.mock.calls[0][1]).toEqual({ signal: controller.signal });
    expect(downloadBlob).not.toHaveBeenCalled();
  });
});
