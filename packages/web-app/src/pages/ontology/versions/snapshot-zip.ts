// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Download all (.zip) of a version's snapshot, built in the browser from the
 * engine's presigned links: no zip endpoint, and the API stays as it is.
 */
import type { ApiClient } from "@components/ApiClientProvider";
import { downloadBlob } from "@utils/download";
import { zipStored, type ZipEntry } from "@utils/zip";
import { getOntologyVersion } from "../../../services/ontology-engine";

/** Why one snapshot file could not go into the zip. */
export type SnapshotFileProblem =
  | { kind: "status"; status: number }
  | { kind: "network"; message: string }
  | { kind: "size"; expected: number; received: number }
  | { kind: "checksum" };

export class SnapshotFileError extends Error {
  constructor(
    readonly file: string,
    readonly problem: SnapshotFileProblem,
  ) {
    super(`${file}: ${problem.kind}`);
    this.name = "SnapshotFileError";
  }
}

export function snapshotZipName(namespace: string, version: number): string {
  return `${namespace}-v${version}.zip`;
}

function byCodePoint(a: string, b: string): number {
  const x = Array.from(a, (c) => c.codePointAt(0) ?? 0);
  const y = Array.from(b, (c) => c.codePointAt(0) ?? 0);
  for (let i = 0; i < Math.min(x.length, y.length); i++) {
    if (x[i] !== y[i]) return x[i] - y[i];
  }
  return x.length - y.length;
}

/** A JSON string the way Python's json module writes it by default: ASCII only. */
function quote(text: string): string {
  return JSON.stringify(text).replace(
    /[\u007f-\uffff]/g,
    (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
}

function serialize(value: unknown, indent: string): string {
  if (typeof value === "string") return quote(value);
  if (typeof value === "number" || typeof value === "boolean")
    return JSON.stringify(value);
  const inner = `${indent}  `;
  if (Array.isArray(value)) {
    if (value.length === 0) return "[]";
    const items = value.map((v) => inner + serialize(v, inner));
    return `[\n${items.join(",\n")}\n${indent}]`;
  }
  if (value && typeof value === "object") {
    const entries = Object.entries(value).sort(([a], [b]) => byCodePoint(a, b));
    if (entries.length === 0) return "{}";
    const items = entries.map(
      ([key, v]) => `${inner}${quote(key)}: ${serialize(v, inner)}`,
    );
    return `{\n${items.join(",\n")}\n${indent}}`;
  }
  return "null";
}

/**
 * `value` as the engine writes manifest.json (snapshot.dumps): json.dumps with
 * sort_keys and indent=2, then a newline. Keys sort by code point, non-ASCII
 * characters are escaped as \uXXXX, so the zip's copy has the stored bytes.
 */
export function snapshotJson(value: unknown): string {
  return `${serialize(value, "")}\n`;
}

async function sha256Hex(data: Uint8Array): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
  return Array.from(digest, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** One file from its presigned link, checked against the manifest. */
async function fetchFile(
  file: string,
  url: string,
  expected: { sha256: string; bytes: number },
  signal: AbortSignal,
): Promise<Uint8Array> {
  let data: Uint8Array;
  try {
    const response = await fetch(url, { signal });
    if (!response.ok) {
      throw new SnapshotFileError(file, {
        kind: "status",
        status: response.status,
      });
    }
    data = new Uint8Array(await response.arrayBuffer());
  } catch (e) {
    // A refused CORS read and a dropped connection both end up here.
    if (e instanceof SnapshotFileError || signal.aborted) throw e;
    throw new SnapshotFileError(file, {
      kind: "network",
      message: e instanceof Error ? e.message : String(e),
    });
  }
  if (data.length !== expected.bytes) {
    throw new SnapshotFileError(file, {
      kind: "size",
      expected: expected.bytes,
      received: data.length,
    });
  }
  if ((await sha256Hex(data)) !== expected.sha256) {
    throw new SnapshotFileError(file, { kind: "checksum" });
  }
  return data;
}

/**
 * Save `{namespace}-v{version}.zip`: every file the version's manifest lists,
 * verified against its size and SHA-256, plus manifest.json, in one
 * `{namespace}-v{version}/` folder. The links are asked for again first,
 * because the ones on screen expire after an hour. Resolves to the file name;
 * rejects with a SnapshotFileError naming the file that failed, or the API's
 * error. Once `signal` is aborted nothing is saved.
 */
export async function downloadVersionSnapshot(
  apiClient: ApiClient,
  namespace: string,
  version: number,
  signal: AbortSignal,
): Promise<string> {
  const detail = await getOntologyVersion(apiClient, namespace, version);
  signal.throwIfAborted();
  const folder = `${namespace}-v${version}`;
  const files = Object.entries(detail.manifest.files ?? {}).sort(([a], [b]) =>
    byCodePoint(a, b),
  );
  const entries: ZipEntry[] = await Promise.all(
    files.map(async ([file, expected]) => ({
      name: `${folder}/${file}`,
      data: await fetchFile(file, detail.downloadUrls[file], expected, signal),
    })),
  );
  entries.push({
    name: `${folder}/manifest.json`,
    data: new TextEncoder().encode(snapshotJson(detail.manifest)),
  });
  signal.throwIfAborted();
  const name = snapshotZipName(namespace, version);
  downloadBlob(
    name,
    zipStored(entries, new Date(detail.version.createdAt ?? Number.NaN)),
  );
  return name;
}
