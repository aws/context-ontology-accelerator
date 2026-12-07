// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import * as exactJson from "./exact-json";
import { ExactNumber, exactJsonParse } from "./exact-json";

// A number parameter must reach the API as the digits the user typed. The API
// reads JSON numbers as exact decimals (parse_float=Decimal) and refuses numeric strings, so the
// body carries a raw number token, never a value passed through Number().
describe("exact JSON numbers", () => {
  it("writes the typed digits as a raw JSON number", () => {
    const body = {
      params: {
        minRevenue: exactJson.exactNumber("12345678901234567.89"),
        n: 3,
        s: "x",
      },
    };
    expect(exactJson.exactJsonStringify(body)).toBe(
      '{"params":{"minRevenue":12345678901234567.89,"n":3,"s":"x"}}',
    );
  });

  it("is JSON.stringify for bodies without exact numbers", () => {
    const body = { a: [1, "two", { b: null }], c: true };
    expect(exactJson.exactJsonStringify(body)).toBe(JSON.stringify(body));
    expect(exactJson.exactJsonStringify(undefined)).toBeUndefined();
  });

  it.each(["1.", "+3", "0x10", "1e", "", "NaN", " 2"])(
    "keeps %o, which is not a JSON number, as a string",
    (text) => {
      expect(exactJson.exactNumber(text)).toBe(text);
    },
  );

  it("refuses to build an exact number from text that is not a JSON number", () => {
    expect(() => new ExactNumber('1,"admin":true')).toThrow(
      "not a JSON number",
    );
    expect(new ExactNumber("-1.5e3").text).toBe("-1.5e3");
  });

  it("cannot be spoofed by a string that looks like the marker", () => {
    const sneaky = { a: "\u0000exact:1\u0000" };
    expect(JSON.parse(exactJson.exactJsonStringify(sneaky)!)).toEqual(sneaky);
  });

  it("reads back, as their digits, the numbers JSON.parse would round", () => {
    expect(
      exactJsonParse(
        '{"big":9007199254740993,"digits":0.12345678901234567891,"n":3,"half":0.5,"s":"x","list":[1,12345678901234567.89]}',
      ),
    ).toEqual({
      big: "9007199254740993",
      digits: "0.12345678901234567891",
      n: 3,
      half: 0.5,
      s: "x",
      list: [1, "12345678901234567.89"],
    });
  });
});
