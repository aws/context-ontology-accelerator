// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

// Override the authoring stub installed by vitest-setup.ts.
vi.unmock("@api-hooks/use-authoring-access");

import { useMayAuthor } from "./use-authoring-access";
import { useListPrincipalGrants } from "./use-list-principal-grants";

vi.mock("./use-list-principal-grants", () => ({
  useListPrincipalGrants: vi.fn(),
}));

const mockGrants = vi.mocked(useListPrincipalGrants);
type GrantsQuery = ReturnType<typeof useListPrincipalGrants>;

const grant = (role: string, namespaceId = "ns-1") => ({ role, namespaceId });

function answer(
  query: Partial<GrantsQuery>,
  action: Parameters<typeof useMayAuthor>[1],
) {
  mockGrants.mockReturnValue(query as GrantsQuery);
  return renderHook(() => useMayAuthor("ns-1", action)).result.current;
}

describe("useMayAuthor", () => {
  it("hides controls while loading and offers them when grants cannot be read", () => {
    expect(answer({ isLoading: true }, "manageMetric")).toBe(false);
    expect(answer({ error: new Error("unavailable") }, "manageMetric")).toBe(
      true,
    );
  });

  it.each([
    ["data-analyst", [grant("data-analyst")], false, false, false],
    [
      "platform viewer",
      [grant("platform-viewer", "GLOBAL")],
      false,
      false,
      false,
    ],
    ["data steward", [grant("data-steward")], true, false, false],
    ["namespace owner", [grant("namespace-owner")], true, true, true],
    ["namespace maintainer", [grant("namespace-maintainer")], true, true, true],
    ["platform admin", [grant("platform-admin", "GLOBAL")], true, true, true],
    [
      "owner elsewhere",
      [grant("data-analyst"), grant("namespace-owner", "ns-2")],
      false,
      false,
      false,
    ],
    ["custom policy", [grant("metric-curators")], true, true, true],
    ["no grants", [], true, true, true],
  ] as const)(
    "offers the permitted actions for %s",
    (_name, grants, metric, namespace, permissions) => {
      const query = { data: { grants: [...grants] } } as Partial<GrantsQuery>;
      expect(answer(query, "manageMetric")).toBe(metric);
      expect(answer(query, "manageNamespace")).toBe(namespace);
      expect(answer(query, "grantPermissions")).toBe(permissions);
    },
  );
});
