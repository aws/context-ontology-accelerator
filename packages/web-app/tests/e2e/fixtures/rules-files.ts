// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Fixtures for the Rules UAT specs: the namespace/IRI fixture file and the UAT
 * test files (mixed.ttl, rules.csv, policy.pdf, …), generated at runtime into a
 * temp dir so nothing data-specific is committed.
 *
 * E2E_RULES_FIXTURES points at a JSON file with `structured_ns`, `orders_class`,
 * `status_prop`, `total_prop`, `noont_ns` and `archive_ns`. The analyst user
 * comes from E2E_ANALYST_USERNAME / E2E_ANALYST_PASSWORD (env only).
 */
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { crc32 } from "node:zlib";

export interface RulesFixtures {
  structuredNs: string;
  ordersClass: string;
  statusProp: string;
  totalProp: string;
  noOntologyNs: string;
  archiveNs: string;
}

interface RawFixtures {
  structured_ns?: string;
  orders_class?: string;
  status_prop?: string;
  total_prop?: string;
  noont_ns?: string;
  archive_ns?: string;
  done?: boolean;
}

export const MISSING_RULES_ENV_REASON =
  "Rules UAT fixtures not configured (E2E_RULES_FIXTURES) — skipping";

/** Parsed fixtures, or null when the file is absent/incomplete (callers skip). */
export function readRulesFixtures(): RulesFixtures | null {
  const path = process.env.E2E_RULES_FIXTURES;
  if (!path) return null;
  let raw: RawFixtures;
  try {
    raw = JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return null;
  }
  const {
    structured_ns,
    orders_class,
    status_prop,
    total_prop,
    noont_ns,
    archive_ns,
    done,
  } = raw;
  if (
    !done ||
    !structured_ns ||
    !orders_class ||
    !status_prop ||
    !total_prop ||
    !noont_ns ||
    !archive_ns
  ) {
    return null;
  }
  return {
    structuredNs: structured_ns,
    ordersClass: orders_class,
    statusProp: status_prop,
    totalProp: total_prop,
    noOntologyNs: noont_ns,
    archiveNs: archive_ns,
  };
}

export interface AnalystEnv {
  username: string;
  password: string;
}

export function readAnalystEnv(): AnalystEnv | null {
  const username = process.env.E2E_ANALYST_USERNAME;
  const password = process.env.E2E_ANALYST_PASSWORD;
  return username && password ? { username, password } : null;
}

// ── Rule names used by the UAT files (shape local names become rule names) ──

export const MIXED_VALUE_RULE = "UatOrderStatusAllowed";
export const MIXED_CROSS_RULE = "UatCancelledOrderTotalsZero";
export const SERVICE_RULE = "UatFederatedLookup";
export const LARGE_RULE = "UatLargeStatusList";
export const CSV_RULES = [
  "UAT csv order id required",
  "UAT csv total sensible",
];

const PREFIXES = `@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix uat: <https://uat.example/rules#> .
`;

function valueShape(fx: RulesFixtures, name: string, values: string[]): string {
  const list = values.map((v) => `"${v}"`).join(" ");
  return `uat:${name} a sh:NodeShape ;
  sh:targetClass <${fx.ordersClass}> ;
  sh:property [ sh:path <${fx.statusProp}> ; sh:in ( ${list} ) ] .
`;
}

function crossFieldShape(fx: RulesFixtures): string {
  return `uat:${MIXED_CROSS_RULE} a sh:NodeShape ;
  sh:targetClass <${fx.ordersClass}> ;
  sh:sparql [ a sh:SPARQLConstraint ;
    sh:message "A cancelled order must total 0" ;
    sh:select """SELECT $this WHERE { $this <${fx.statusProp}> ?s ; <${fx.totalProp}> ?t . FILTER (?s = "cancelled" && ?t != 0) }""" ] .
`;
}

function serviceShape(fx: RulesFixtures): string {
  return `uat:${SERVICE_RULE} a sh:NodeShape ;
  sh:targetClass <${fx.ordersClass}> ;
  sh:sparql [ a sh:SPARQLConstraint ;
    sh:message "Remote lookup" ;
    sh:select """SELECT $this WHERE { SERVICE <https://example.com/sparql> { $this <${fx.statusProp}> ?s } }""" ] .
`;
}

/** Value rule on the total amount (Test 3 / Test 7 hand-authored SHACL). */
export function minTotalTurtle(
  fx: RulesFixtures,
  shapeName: string,
  min: number,
): string {
  return `${PREFIXES}uat:${shapeName} a sh:NodeShape ;
  sh:targetClass <${fx.ordersClass}> ;
  sh:property [ sh:path <${fx.totalProp}> ; sh:minInclusive ${min} ] .
`;
}

export function unsafePatternTurtle(fx: RulesFixtures): string {
  return `${PREFIXES}uat:UatUnsafePattern a sh:NodeShape ;
  sh:targetClass <${fx.ordersClass}> ;
  sh:property [ sh:path <${fx.statusProp}> ; sh:pattern "^(a+)+$" ] .
`;
}

/** A pattern RE2 cannot run (a backreference): refused with that reason. */
export function unrunnablePatternTurtle(fx: RulesFixtures): string {
  return `${PREFIXES}uat:UatUnrunnablePattern a sh:NodeShape ;
  sh:targetClass <${fx.ordersClass}> ;
  sh:property [ sh:path <${fx.statusProp}> ; sh:pattern "(a)\\\\1" ] .
`;
}

export function serviceTurtle(fx: RulesFixtures): string {
  return PREFIXES + serviceShape(fx);
}

export function mixedTurtle(fx: RulesFixtures): string {
  return (
    PREFIXES +
    valueShape(fx, MIXED_VALUE_RULE, ["pending", "completed", "cancelled"]) +
    crossFieldShape(fx)
  );
}

/** One value rule between 8 KB and 64 KB (a long sh:in list). */
export function largeRuleTurtle(fx: RulesFixtures): string {
  const values = Array.from(
    { length: 900 },
    (_, i) => `status-${String(i).padStart(4, "0")}`,
  );
  return PREFIXES + valueShape(fx, LARGE_RULE, values);
}

const POLICY_LINES = [
  "Order data policy",
  "",
  "1. Every order must have an order id.",
  "2. A cancelled order must total zero.",
];

/** A minimal, valid single-page PDF that renders the given lines. */
function minimalPdf(lines: string[]): Buffer {
  const esc = (s: string) => s.replace(/[\\()]/g, (c) => `\\${c}`);
  const text = lines
    .map((l, i) => `${i === 0 ? "" : "0 -18 Td "}(${esc(l)}) Tj`)
    .join("\n");
  const stream = `BT /F1 12 Tf 72 720 Td\n${text}\nET`;
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    `<< /Length ${Buffer.byteLength(stream)} >>\nstream\n${stream}\nendstream`,
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ];
  let body = "%PDF-1.4\n";
  const offsets: number[] = [];
  objects.forEach((o, i) => {
    offsets.push(Buffer.byteLength(body));
    body += `${i + 1} 0 obj\n${o}\nendobj\n`;
  });
  const xref = Buffer.byteLength(body);
  body += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  for (const off of offsets)
    body += `${String(off).padStart(10, "0")} 00000 n \n`;
  body += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return Buffer.from(body, "latin1");
}

/** A minimal Word document: a stored (uncompressed) OOXML zip. */
function minimalDocx(): Buffer {
  const files: Array<[string, string]> = [
    [
      "[Content_Types].xml",
      '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
    ],
    [
      "_rels/.rels",
      '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
    ],
    [
      "word/document.xml",
      '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Every order must have an order id.</w:t></w:r></w:p></w:body></w:document>',
    ],
  ];
  const locals: Buffer[] = [];
  const centrals: Buffer[] = [];
  let offset = 0;
  for (const [name, content] of files) {
    const data = Buffer.from(content, "utf8");
    const nameBuf = Buffer.from(name, "utf8");
    const crc = crc32(data);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(data.length, 18);
    local.writeUInt32LE(data.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt32LE(crc, 16);
    central.writeUInt32LE(data.length, 20);
    central.writeUInt32LE(data.length, 24);
    central.writeUInt16LE(nameBuf.length, 28);
    central.writeUInt32LE(offset, 42);
    locals.push(local, nameBuf, data);
    centrals.push(central, nameBuf);
    offset += local.length + nameBuf.length + data.length;
  }
  const centralBuf = Buffer.concat(centrals);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(files.length, 8);
  end.writeUInt16LE(files.length, 10);
  end.writeUInt32LE(centralBuf.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, centralBuf, end]);
}

export type UatFileName =
  | "mixed.ttl"
  | "rules.csv"
  | "policy.md"
  | "policy.pdf"
  | "policy.txt"
  | "not-turtle.ttl"
  | "service.ttl"
  | "mixed-bad.ttl"
  | "big.ttl"
  | "large-rule.ttl"
  | "notes.docx";

/** Write every UAT test file into a fresh temp dir; returns name → path. */
export function generateUatFiles(
  fx: RulesFixtures,
): Record<UatFileName, string> {
  const dir = mkdtempSync(join(tmpdir(), "rules-uat-"));
  const mixed = mixedTurtle(fx);
  const pad =
    "# padding line to push this valid Turtle file past the 5 MB import limit\n";
  const contents: Record<UatFileName, string | Buffer> = {
    "mixed.ttl": mixed,
    "rules.csv": [
      "name,class_uri,property,description",
      `${CSV_RULES[0]},${fx.ordersClass},order_id,Every order must have an order id`,
      `${CSV_RULES[1]},${fx.ordersClass},${fx.totalProp},An order total should be a sensible amount`,
    ].join("\n"),
    "policy.md": `# ${POLICY_LINES[0]}\n\n- Every order must have an order id.\n- A cancelled order must total zero.\n`,
    "policy.pdf": minimalPdf(POLICY_LINES),
    "policy.txt": POLICY_LINES.join("\n") + "\n",
    "not-turtle.ttl":
      "this is not turtle, just a sentence { with ; stray . punctuation\n",
    "service.ttl": serviceTurtle(fx),
    "mixed-bad.ttl": mixed + serviceShape(fx),
    "big.ttl": mixed + pad.repeat(Math.ceil((5.2 * 1024 * 1024) / pad.length)),
    "large-rule.ttl": largeRuleTurtle(fx),
    "notes.docx": minimalDocx(),
  };
  const write = (name: UatFileName): string => {
    const p = join(dir, name);
    writeFileSync(p, contents[name]);
    return p;
  };
  return {
    "mixed.ttl": write("mixed.ttl"),
    "rules.csv": write("rules.csv"),
    "policy.md": write("policy.md"),
    "policy.pdf": write("policy.pdf"),
    "policy.txt": write("policy.txt"),
    "not-turtle.ttl": write("not-turtle.ttl"),
    "service.ttl": write("service.ttl"),
    "mixed-bad.ttl": write("mixed-bad.ttl"),
    "big.ttl": write("big.ttl"),
    "large-rule.ttl": write("large-rule.ttl"),
    "notes.docx": write("notes.docx"),
  };
}
