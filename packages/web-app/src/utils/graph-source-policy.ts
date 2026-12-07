// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SparqlConfiguration } from "@coa/control-plane-client";

type PredicatePolicy = NonNullable<SparqlConfiguration["predicatePolicy"]>;
type PolicyResult =
  | { readonly status: "ok"; readonly policy: PredicatePolicy | undefined }
  | { readonly status: "invalid" };
const ABSOLUTE_IRI = /^[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|\\^`]+$/;

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function declaration(value: unknown): value is PredicatePolicy[string] {
  if (!record(value)) return false;
  return Object.entries(value).every(([key, field]) => {
    if (key === "datatypes") {
      return (
        Array.isArray(field) &&
        field.every(
          (item: unknown) =>
            typeof item === "string" && ABSOLUTE_IRI.test(item),
        )
      );
    }
    return (
      ["functional", "inverseFunctional", "iriValued"].includes(key) &&
      typeof field === "boolean"
    );
  });
}

/** Parse an owner's declarations in the generated create/update API shape; never infer a constraint. */
export function graphPredicatePolicy(
  text: string,
  allowed: readonly string[] | undefined,
): PolicyResult {
  if (!text.trim()) return { status: "ok", policy: undefined };
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return { status: "invalid" };
  }
  if (!record(value) || !allowed?.length) return { status: "invalid" };
  const predicates = new Set(allowed);
  const policy: PredicatePolicy = {};
  for (const [iri, entry] of Object.entries(value)) {
    if (!ABSOLUTE_IRI.test(iri) || !predicates.has(iri) || !declaration(entry))
      return { status: "invalid" };
    policy[iri] = entry;
  }
  return { status: "ok", policy };
}
