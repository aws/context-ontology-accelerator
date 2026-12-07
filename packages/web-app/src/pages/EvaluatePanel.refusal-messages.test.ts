// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import registry from "../../../../libs/common/src/coa_common/refusal_codes.json";
import { formatAppMessage } from "../i18n/appMessages";
import { refusalMessage } from "./EvaluatePanel";

/** Every public refusal code the registry gives. An Evaluate call answers request- and execution-level codes, and
 *  definition-level ones too: a stored definition can be refused when the call reads it (invalid_dataset for a data
 *  source that is not registered, incoherent_metadata and schema_validation from the graph route). So each code
 *  has a message, whatever its level. */
const callCodes = registry.codes
  .filter((c) => c.visibility === "public")
  .map((c) => c.code);
const english = (message: Parameters<typeof formatAppMessage>[1]) =>
  formatAppMessage("en", message, { max: 8 });
const generic = english("The call was refused before it could be answered.");

describe("what the Evaluate panel says for each public refusal code", () => {
  it.each(callCodes)("says what %s means", (code) => {
    expect(refusalMessage(english, code)).not.toBe(generic);
  });

  it.each(["invalid_dataset", "incoherent_metadata", "schema_validation"])(
    "says what the definition-level %s means, which an Evaluate call can answer with",
    (code) => {
      expect(refusalMessage(english, code)).not.toBe(generic);
    },
  );

  it("says a filtered graph metric can't be named with OR'd segment groups (unsupported_capability)", () => {
    expect(refusalMessage(english, "unsupported_capability")).toMatch(
      /segment groups joined by OR/,
    );
  });
});
