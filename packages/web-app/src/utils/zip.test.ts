// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { crc32 as nodeCrc32 } from "node:zlib";
import { describe, expect, it } from "vitest";
import { crc32, zipStored, type ZipEntry } from "./zip";

const encode = (text: string) => new TextEncoder().encode(text);

interface ReadEntry {
  name: string;
  flags: number;
  method: number;
  time: number;
  date: number;
  crc: number;
  data: Uint8Array;
}

/**
 * Reads an archive back the way an unzip tool does: the end record, then each
 * central directory record, then the local header and data it points at.
 */
function readZip(bytes: Uint8Array): ReadEntry[] {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const decode = (at: number, length: number) =>
    new TextDecoder().decode(bytes.subarray(at, at + length));
  const endAt = bytes.length - 22;
  expect(view.getUint32(endAt, true)).toBe(0x06054b50);
  const count = view.getUint16(endAt + 10, true);
  expect(view.getUint16(endAt + 8, true)).toBe(count);
  const centralSize = view.getUint32(endAt + 12, true);
  const centralAt = view.getUint32(endAt + 16, true);
  expect(centralAt + centralSize).toBe(endAt);

  const entries: ReadEntry[] = [];
  let at = centralAt;
  for (let i = 0; i < count; i++) {
    expect(view.getUint32(at, true)).toBe(0x02014b50);
    const nameLength = view.getUint16(at + 28, true);
    const entry = {
      name: decode(at + 46, nameLength),
      flags: view.getUint16(at + 8, true),
      method: view.getUint16(at + 10, true),
      time: view.getUint16(at + 12, true),
      date: view.getUint16(at + 14, true),
      crc: view.getUint32(at + 16, true),
    };
    const compressed = view.getUint32(at + 20, true);
    expect(view.getUint32(at + 24, true)).toBe(compressed);
    const localAt = view.getUint32(at + 42, true);

    // The local header repeats what the central record says.
    expect(view.getUint32(localAt, true)).toBe(0x04034b50);
    expect(view.getUint16(localAt + 6, true)).toBe(entry.flags);
    expect(view.getUint16(localAt + 8, true)).toBe(entry.method);
    expect(view.getUint16(localAt + 10, true)).toBe(entry.time);
    expect(view.getUint16(localAt + 12, true)).toBe(entry.date);
    expect(view.getUint32(localAt + 14, true)).toBe(entry.crc);
    expect(view.getUint32(localAt + 18, true)).toBe(compressed);
    expect(view.getUint32(localAt + 22, true)).toBe(compressed);
    expect(view.getUint16(localAt + 26, true)).toBe(nameLength);
    expect(decode(localAt + 30, nameLength)).toBe(entry.name);
    const dataAt =
      localAt + 30 + nameLength + view.getUint16(localAt + 28, true);
    entries.push({
      ...entry,
      data: bytes.slice(dataAt, dataAt + compressed),
    });
    at +=
      46 +
      nameLength +
      view.getUint16(at + 30, true) +
      view.getUint16(at + 32, true);
  }
  expect(at).toBe(endAt);
  return entries;
}

async function zipBytes(entries: ZipEntry[], modified = new Date()) {
  return new Uint8Array(await zipStored(entries, modified).arrayBuffer());
}

describe("crc32", () => {
  it("computes the IEEE CRC-32", () => {
    expect(crc32(encode("123456789"))).toBe(0xcbf43926);
    expect(crc32(encode("hello"))).toBe(0x3610a686);
    expect(crc32(new Uint8Array())).toBe(0);
  });
});

describe("zipStored", () => {
  const ENTRIES: ZipEntry[] = [
    { name: "ns-v5/ontology.ttl", data: encode("@prefix ex: <http://e/> .\n") },
    { name: "ns-v5/vkg/schema.sql", data: new Uint8Array([0, 1, 2, 255]) },
    { name: "ns-v5/名前.json", data: encode('{"é": 1}\n') },
    { name: "ns-v5/empty.txt", data: new Uint8Array() },
  ];

  it("stores every entry with its name and bytes unchanged", async () => {
    const entries = readZip(await zipBytes(ENTRIES));
    expect(entries.map((e) => e.name)).toEqual(ENTRIES.map((e) => e.name));
    entries.forEach((entry, i) => {
      expect(entry.data).toEqual(ENTRIES[i].data);
      expect(entry.method).toBe(0);
      expect(entry.flags).toBe(0x0800);
      expect(entry.crc).toBe(nodeCrc32(ENTRIES[i].data));
    });
  });

  it("gives the same bytes for the same input", async () => {
    const modified = new Date("2026-10-24T07:51:24Z");
    expect(await zipBytes(ENTRIES, modified)).toEqual(
      await zipBytes(ENTRIES, modified),
    );
  });

  it("stamps each entry with the given time as an MS-DOS date and time in UTC", async () => {
    const [entry] = readZip(
      await zipBytes(ENTRIES.slice(0, 1), new Date("2026-10-24T07:51:25Z")),
    );
    // Two-second resolution: 25 s is stored as 12 two-second units.
    expect(entry.time).toBe((7 << 11) | (51 << 5) | 12);
    expect(entry.date).toBe(((2026 - 1980) << 9) | (10 << 5) | 24);
  });

  it("stamps a date the format cannot hold as 1980-01-01", async () => {
    for (const modified of [new Date(0), new Date("invalid")]) {
      const [entry] = readZip(await zipBytes(ENTRIES.slice(0, 1), modified));
      expect(entry.time).toBe(0);
      expect(entry.date).toBe((1 << 5) | 1);
    }
  });

  it("writes only the end record for no entries", async () => {
    const bytes = await zipBytes([]);
    expect(bytes).toHaveLength(22);
    expect(readZip(bytes)).toEqual([]);
  });

  it("is a zip file", () => {
    expect(zipStored(ENTRIES, new Date()).type).toBe("application/zip");
  });

  it("rejects a name that is absolute or climbs out of the folder", () => {
    for (const name of [
      "/etc/passwd",
      "\\evil",
      "../evil",
      "ns-v5/../../evil",
      "ns-v5\\..\\evil",
      "..",
    ]) {
      expect(
        () => zipStored([{ name, data: new Uint8Array() }], new Date()),
        name,
      ).toThrow(/Unsafe zip entry name/);
    }
    // ".." inside a segment is an ordinary name.
    expect(() =>
      zipStored(
        [{ name: "ns-v5/a..b.ttl", data: new Uint8Array() }],
        new Date(),
      ),
    ).not.toThrow();
  });
});
