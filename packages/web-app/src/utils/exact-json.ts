// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Exact numbers in JSON request bodies. The API reads JSON numbers as exact decimals and
// refuses numeric strings for number parameters, so a value must travel as a JSON number
// token with the digits the user typed; Number() would round past 15-17 significant digits.

const JSON_NUMBER = /^-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?$/;

/** A number kept as its literal text; serialized by exactJsonStringify as a raw JSON number. */
export class ExactNumber {
  constructor(readonly text: string) {
    // The text is written into the body as it is, so it must be a JSON number and nothing else.
    if (!JSON_NUMBER.test(text))
      throw new Error(`not a JSON number: ${JSON.stringify(text)}`);
  }

  toString(): string {
    return this.text;
  }
}

/** ``text`` as an ExactNumber when it is a JSON number, else unchanged (the API refuses it, typed). */
export function exactNumber(text: string): ExactNumber | string {
  return JSON_NUMBER.test(text) ? new ExactNumber(text) : text;
}

/** JSON.stringify, writing every ExactNumber as its literal digits. */
export function exactJsonStringify(value: unknown): string | undefined {
  // A per-call marker, so no string in the body can pose as an exact number.
  const marker = `exact-${Math.random().toString(36).slice(2)}-${Date.now().toString(36)}`;
  const json = JSON.stringify(value, (_key, v: unknown) =>
    v instanceof ExactNumber ? `${marker}:${v.text}:${marker}` : v,
  );
  return json?.replace(new RegExp(`"${marker}:([^"]*):${marker}"`, "g"), "$1");
}

const DECIMAL = /^(-?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/;

/** A JSON number's value as sign, significant digits and exponent ("210.0" and "210" agree). */
function canonical(text: string): string {
  const found = DECIMAL.exec(text);
  if (!found) return text;
  const [, sign, whole, fraction = "", exponent = "0"] = found;
  const digits = (whole + fraction).replace(/^0+/, "");
  const significant = digits.replace(/0+$/, "");
  if (!significant) return "0";
  const scale =
    Number(exponent) - fraction.length + (digits.length - significant.length);
  return `${sign}${significant}e${scale}`;
}

/** A JSON.parse reviver keeping a number's source text where a double would not hold it exactly. ``context`` is
 *  the reviver's third argument (its ``source`` is the value's JSON text), passed by engines that support it. */
function keepDigits(
  _key: string,
  value: unknown,
  context?: { source?: string },
): unknown {
  return typeof value === "number" &&
    context?.source !== undefined &&
    canonical(context.source) !== canonical(String(value))
    ? context.source
    : value;
}

/** JSON.parse, keeping as its digits (a string) every number a double would not hold exactly. */
export function exactJsonParse(text: string): unknown {
  return JSON.parse(text, keepDigits);
}
