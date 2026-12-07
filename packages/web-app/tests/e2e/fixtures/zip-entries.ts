// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { readFile } from "node:fs/promises";

/**
 * The entry names of the zip file at `path`, as its central directory lists
 * them: the end record, then one record per entry. An archive comment is not
 * expected (the console's zip writer adds none).
 */
export async function zipEntryNames(path: string): Promise<string[]> {
  const bytes = await readFile(path);
  const end = bytes.length - 22;
  if (end < 0 || bytes.readUInt32LE(end) !== 0x06054b50) {
    throw new Error(`${path} does not end with a zip end record`);
  }
  const count = bytes.readUInt16LE(end + 10);
  let at = bytes.readUInt32LE(end + 16);
  const names: string[] = [];
  for (let i = 0; i < count; i++) {
    if (bytes.readUInt32LE(at) !== 0x02014b50) {
      throw new Error(`${path} has no central directory record ${i + 1}`);
    }
    const nameLength = bytes.readUInt16LE(at + 28);
    names.push(bytes.toString("utf8", at + 46, at + 46 + nameLength));
    at +=
      46 +
      nameLength +
      bytes.readUInt16LE(at + 30) +
      bytes.readUInt16LE(at + 32);
  }
  return names;
}
