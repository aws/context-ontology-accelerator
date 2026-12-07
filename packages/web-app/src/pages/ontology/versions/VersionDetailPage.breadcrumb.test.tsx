// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A version's page joins the app's breadcrumb trail below the Versions tab:
 * COA › {Namespace} › Ontology › Induction › Versions › v{N}, as the proposal
 * page publishes Induction above a proposal.
 */
import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  StaticApiClientProvider,
  type ApiClient,
} from "@components/ApiClientProvider";
import type { BreadcrumbItem } from "@components/BreadcrumbProvider";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { VersionDetailRoute } from "./VersionDetailPage";

// This is a breadcrumb-trail test, so it opts out of the global
// vitest-setup mocks that no-op useBreadcrumbTrail and stub useNamespace.
vi.unmock("@api-hooks/use-breadcrumb-trail");
vi.unmock("@api-hooks/use-namespace");

vi.mock("@api-hooks/use-get-namespace", () => ({
  useGetNamespace: () => ({
    data: { namespace: { displayName: "My Namespace" } },
    isSuccess: true,
    isLoading: false,
  }),
}));

let captured: BreadcrumbItem[] = [];
vi.mock("@components/BreadcrumbProvider", () => ({
  useBreadcrumbs: () => ({
    setBreadcrumbs: (items: BreadcrumbItem[]) => {
      captured = items;
    },
    clearBreadcrumbs: () => {
      captured = [];
    },
  }),
}));

// The trail does not wait for the version: every read stays pending.
vi.mock("../../../services/ontology-engine", () => ({
  getOntologyVersion: () => new Promise<never>(() => {}),
  listOntologyVersions: () => new Promise<never>(() => {}),
}));
const api = {} as ApiClient;

function Where() {
  const { pathname, search } = useLocation();
  return <p data-testid="where">{pathname + search}</p>;
}

function renderAt(path: string) {
  return render(
    <LocaleProvider>
      <StaticApiClientProvider client={api}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/ontology/versions/:version"
              element={<VersionDetailRoute />}
            />
            <Route path="*" element={<Where />} />
          </Routes>
        </MemoryRouter>
      </StaticApiClientProvider>
    </LocaleProvider>,
  );
}

beforeEach(() => {
  captured = [];
});

describe("VersionDetailPage breadcrumb trail", () => {
  it("names the namespace, the Induction page and its Versions tab above the version", async () => {
    renderAt("/namespaces/ns/ontology/versions/5");

    await waitFor(() => expect(captured.length).toBeGreaterThan(1));
    expect(captured.map((c) => c.text)).toEqual([
      "COA",
      "My Namespace",
      "Ontology",
      "Induction",
      "Versions",
      "v5",
    ]);
    // The version is the current page and Ontology a grouping label: no link.
    expect(captured.at(-1)?.onClick).toBeUndefined();
    expect(captured[2].onClick).toBeUndefined();
    expect(captured[1].onClick).toBeTypeOf("function");
    expect(captured[3].onClick).toBeTypeOf("function");

    act(() => captured[4].onClick?.());
    expect(await screen.findByTestId("where")).toHaveTextContent(
      "/namespaces/ns/ontology?tab=versions",
    );
  });

  it("leads to the Induction page", async () => {
    renderAt("/namespaces/ns/ontology/versions/5");
    await waitFor(() => expect(captured.length).toBeGreaterThan(1));
    act(() => captured[3].onClick?.());
    expect(await screen.findByTestId("where")).toHaveTextContent(
      "/namespaces/ns/ontology",
    );
  });

  it("names an address that is no version number as it reads", async () => {
    renderAt("/namespaces/ns/ontology/versions/latest");
    await waitFor(() =>
      expect(captured.map((c) => c.text)).toEqual([
        "COA",
        "My Namespace",
        "Ontology",
        "Induction",
        "Versions",
        "latest",
      ]),
    );
  });

  it("translates the fixed crumbs in Japanese and leaves the names verbatim", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    try {
      renderAt("/namespaces/ns/ontology/versions/5");
      await waitFor(() =>
        expect(captured.map((c) => c.text)).toEqual([
          "COA",
          "My Namespace",
          "オントロジー",
          "誘導",
          "バージョン",
          "v5",
        ]),
      );
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});
