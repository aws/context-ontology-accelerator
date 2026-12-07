// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A minimal ZIP writer: stored (uncompressed) entries with UTF-8 names, no
 * ZIP64. Storing keeps every entry's bytes exactly as given, so a snapshot
 * file's SHA-256 still matches its manifest after extraction. The format caps
 * an archive at 4 GiB and 65,535 entries; snapshots are a few megabytes.
 * Ported from the build's Node writer (scripts/pack-mcp-proxy.mjs) without
 * Buffer or zlib.
 */

export interface ZipEntry {
  /** Path inside the archive, "/"-separated. */
  readonly name: string;
  readonly data: Uint8Array;
}

// CRC-32 (IEEE 802.3) table.
const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c >>> 0;
  }
  return table;
})();

export function crc32(data: Uint8Array): number {
  let c = 0xffffffff;
  for (let i = 0; i < data.length; i++) {
    c = CRC_TABLE[(c ^ data[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

/** General purpose flag bit 11: the entry name is UTF-8. */
const UTF8_NAME = 0x0800;
const VERSION = 20;

/**
 * The MS-DOS date and time of `date` in UTC. The format starts at 1980, which
 * an earlier or invalid date becomes.
 */
function dosDateTime(date: Date): { date: number; time: number } {
  const d =
    date.getUTCFullYear() >= 1980 ? date : new Date(Date.UTC(1980, 0, 1));
  return {
    time:
      (d.getUTCHours() << 11) |
      (d.getUTCMinutes() << 5) |
      (d.getUTCSeconds() >> 1),
    date:
      ((d.getUTCFullYear() - 1980) << 9) |
      ((d.getUTCMonth() + 1) << 5) |
      d.getUTCDate(),
  };
}

/** A name that an unzip tool could write outside its target folder (zip slip). */
function isUnsafeName(name: string): boolean {
  return /^[/\\]/.test(name) || name.split(/[/\\]/).includes("..");
}

/**
 * A ZIP archive of `entries`, each stamped with `modified`, so the same input
 * always gives the same bytes. Throws on a name that is absolute or climbs
 * out with "..".
 */
export function zipStored(entries: readonly ZipEntry[], modified: Date): Blob {
  const { date, time } = dosDateTime(modified);
  const encoder = new TextEncoder();
  const local: BlobPart[] = [];
  const central: BlobPart[] = [];
  let offset = 0;
  let centralSize = 0;
  for (const entry of entries) {
    if (isUnsafeName(entry.name)) {
      throw new Error(`Unsafe zip entry name: ${entry.name}`);
    }
    const name = encoder.encode(entry.name);
    const crc = crc32(entry.data);
    const size = entry.data.length;

    const header = new DataView(new ArrayBuffer(30));
    header.setUint32(0, 0x04034b50, true);
    header.setUint16(4, VERSION, true);
    header.setUint16(6, UTF8_NAME, true);
    header.setUint16(8, 0, true); // stored
    header.setUint16(10, time, true);
    header.setUint16(12, date, true);
    header.setUint32(14, crc, true);
    header.setUint32(18, size, true); // compressed size
    header.setUint32(22, size, true); // uncompressed size
    header.setUint16(26, name.length, true);
    local.push(header, name, entry.data);

    // The extra field, comment, disk number and attributes stay 0.
    const record = new DataView(new ArrayBuffer(46));
    record.setUint32(0, 0x02014b50, true);
    record.setUint16(4, VERSION, true); // made by
    record.setUint16(6, VERSION, true); // needed to extract
    record.setUint16(8, UTF8_NAME, true);
    record.setUint16(10, 0, true);
    record.setUint16(12, time, true);
    record.setUint16(14, date, true);
    record.setUint32(16, crc, true);
    record.setUint32(20, size, true);
    record.setUint32(24, size, true);
    record.setUint16(28, name.length, true);
    record.setUint32(42, offset, true); // where the local header starts
    central.push(record, name);

    offset += header.byteLength + name.length + size;
    centralSize += record.byteLength + name.length;
  }

  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, entries.length, true); // entries on this disk
  end.setUint16(10, entries.length, true); // entries in total
  end.setUint32(12, centralSize, true);
  end.setUint32(16, offset, true); // where the central directory starts
  return new Blob([...local, ...central, end], { type: "application/zip" });
}
