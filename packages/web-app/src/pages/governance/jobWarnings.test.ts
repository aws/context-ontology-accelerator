// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { formatAppMessage, formatEnglishMessage } from "../../i18n/appMessages";
import type { AppTranslate } from "../../i18n/LocaleProvider";
import { localizeJobWarning } from "./jobWarnings";

const ja: AppTranslate = (m, v) => formatAppMessage("ja", m, v);
const KNOWN = [
  "Some Rules could not be evaluated — the namespace has no sampled data for their target class yet.",
  "No pending Rules to validate in this namespace.",
  "no rules found in the uploaded file",
  "2 rule(s) already present were skipped (unchanged).",
  "1 rule(s) matched an existing name but changed — added as new Pending review so you can supersede the current one.",
  "Some rules have no runnable definition yet — add their rule logic to validate them.",
  "No classes were found in the published ontology, so there was nothing to infer rules from. Publish an ontology with classes and properties, or import rules from a file instead.",
  "No rules could be inferred from the ontology schema — its properties carry no datatype, cardinality or range information to turn into rules. Author rules directly or import them from a file instead.",
  "4 property/properties were skipped — the inference step could not derive a usable rule for them.",
];

describe("localizeJobWarning", () => {
  it("keeps English readable and the counts intact", () => {
    expect(localizeJobWarning(KNOWN[3], formatEnglishMessage)).toBe(KNOWN[3]);
    expect(localizeJobWarning(KNOWN[0], formatEnglishMessage)).toBe(
      "Some rules could not be evaluated — the namespace has no sampled data for their target class yet.",
    );
  });

  it("translates every known backend sentence", () => {
    for (const w of KNOWN) {
      const out = localizeJobWarning(w, ja);
      expect(out, w).not.toMatch(/[A-Za-z]{3,}/);
    }
    expect(localizeJobWarning(KNOWN[3], ja)).toContain("2");
  });

  it("names the components publish says are not checked on query results", () => {
    const w =
      "rule 'kind only' (r-1): sh:class, sh:nodeKind are not checked on query results";
    expect(localizeJobWarning(w, formatEnglishMessage)).toBe(
      "kind only: sh:class, sh:nodeKind not checked on query results",
    );
    expect(localizeJobWarning(w, ja)).toBe(
      "kind only: sh:class, sh:nodeKind はクエリ結果では検査されません",
    );
    expect(
      localizeJobWarning(
        'rule "one" (r-2): sh:maxCount is not checked on query results',
        ja,
      ),
    ).toBe("one: sh:maxCount はクエリ結果では検査されません");
  });

  it("explains a document with no readable text and a cut-off document", () => {
    const noText =
      "No text could be read from this document. A scanned PDF has no text layer; export it with text, or paste the text into a .txt or .md file.";
    expect(localizeJobWarning(noText, formatEnglishMessage)).toBe(noText);
    expect(localizeJobWarning(noText, ja)).toContain(
      "テキストを読み取れませんでした",
    );
    const cut =
      "the document is 72,000 characters long; only the first 60,000 were read, so rules stated after that point were not imported";
    expect(localizeJobWarning(cut, formatEnglishMessage)).toBe(
      "The document is 72,000 characters long. Only the first 60,000 were read, so rules stated after that point were not imported.",
    );
    expect(localizeJobWarning(cut, ja)).toContain("60,000 文字だけ");
  });

  it("passes unknown text through", () => {
    expect(localizeJobWarning("something new", ja)).toBe("something new");
  });

  it.each([
    ["backreferences are not supported", "後方参照"],
    ["lookahead and lookbehind are not supported", "先読み"],
    ["the pattern is longer than 512 characters", "512"],
  ])("translates the publish detail %p", (detail, expected) => {
    const out = localizeJobWarning(
      `rule 'Codes' (r-1) was not published: its pattern cannot be used (${detail})`,
      ja,
    );
    expect(out).toContain(expected);
    expect(out).not.toContain(detail);
  });

  it("translates the shared-node publish reason", () => {
    const out = localizeJobWarning(
      "rule 'a' (r-1) was not published: it defines the named SHACL node https://example.org/ind#Q differently from another Active rule",
      ja,
    );
    expect(out).toContain("https://example.org/ind#Q");
    expect(out).not.toContain("differently");
  });

  it.each([
    [
      "it is not valid SHACL (sh:minCount: Value is not Literal with datatype xsd:integer)",
      "有効な SHACL ではありません",
    ],
    ["it could not be compiled (ValueError)", "コンパイルできませんでした"],
    [
      "merged with the other Active rules it is not valid SHACL (for example, it gives a shared named shape a different path)",
      "他の有効なルールと統合すると",
    ],
  ])("translates the publish load reason %p", (reason, expected) => {
    const out = localizeJobWarning(
      `rule 'a' (r-1) was not published: ${reason}`,
      ja,
    );
    expect(out).toContain(expected);
  });
});
