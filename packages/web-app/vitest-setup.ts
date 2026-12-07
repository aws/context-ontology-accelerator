// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import "@testing-library/jest-dom/vitest";
import { afterEach, vi } from "vitest";
import { cleanup } from "@testing-library/react";

// Page tests provide no control-plane client, so the breadcrumb hook is a no-op
// here. use-breadcrumb-trail.test.ts unmocks it to test it.
vi.mock("@api-hooks/use-breadcrumb-trail", () => ({
  useBreadcrumbTrail: () => undefined,
}));

// The stub echoes the id as the name with canAccess false, so namespace crumbs
// render as plain text. Breadcrumb tests supply their own mock.
vi.mock("@api-hooks/use-namespace", () => ({
  useNamespace: (namespaceId?: string) => ({
    name: namespaceId ?? "",
    canAccess: false,
    isLoading: false,
  }),
}));

// Page tests run as a role that can change the ontology. Read-only page tests
// mock this to false; use-can-manage-ontology.test.ts unmocks it.
vi.mock("@api-hooks/use-can-manage-ontology", () => ({
  useCanManageOntology: () => true,
}));

// Page tests act as a caller who may author; access tests supply their own mock.
vi.mock("@api-hooks/use-authoring-access", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("./src/api-hooks/use-authoring-access")
  >()),
  useMayAuthor: () => true,
}));

// Unmount any component rendered by a test after it finishes. Without this,
// happy-dom accumulates every test's DOM in one document, so a test that
// asserts the ABSENCE of text (e.g. `queryByText(...).toBeNull()`) can match a
// leaked node from an earlier test's render and flake under parallel load.
afterEach(() => {
  cleanup();
});
