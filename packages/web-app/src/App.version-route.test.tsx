// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Each ontology version has a page of its own at
// /namespaces/:namespaceId/ontology/versions/:version, and each of its tabs an
// address of its own, ?tab=changes or deployment. The engine reads only
// a whole number from 1 to 1,000,000,000 there and answers 404 for a version
// the namespace does not have; the app says the version was not found either
// way.

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  StaticApiClientProvider,
  type ApiClient,
} from "@components/ApiClientProvider";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import App from "./App";

vi.mock("./auth", () => ({
  useUser: () => ({
    user: { profile: { email: "demo@example.test" } },
    logout: vi.fn(),
  }),
}));

vi.mock("./components/NamespaceProvider", () => ({
  NamespaceProvider: ({ children }: { children: React.ReactNode }) => children,
  useCurrentNamespace: () => ({
    current: { namespaceId: "ns-1", name: "demo" },
    namespaces: [{ namespaceId: "ns-1", name: "demo" }],
    setNamespace: vi.fn(),
    namespaceId: "ns-1",
    isLoading: false,
  }),
}));

// The gate's own access probe is tested with it; here it lets the page through.
vi.mock("@components/SchemaAccessGate", () => ({
  SchemaAccessGate: ({ children }: { children: React.ReactNode }) => children,
}));

const getOntologyVersion = vi.fn();
vi.mock("./services/ontology-engine", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./services/ontology-engine")>()),
  getOntologyVersion: (...a: unknown[]) => getOntologyVersion(...a),
  listOntologyVersions: () =>
    Promise.resolve({ versions: [], activeVersion: 2 }),
}));

const api = { get: vi.fn(), post: vi.fn() } as unknown as ApiClient;

function renderAt(path: string) {
  const runtime = {
    region: "us-east-1",
    authority: "https://idp.example.test",
    clientId: "client",
    oidcConfig: { authority: "https://idp.example.test", clientId: "client" },
  } as unknown as React.ContextType<typeof RuntimeConfigContext>;
  return render(
    <RuntimeConfigContext.Provider value={runtime}>
      <QueryClientProvider client={new QueryClient()}>
        <StaticApiClientProvider client={api}>
          <MemoryRouter initialEntries={[path]}>
            <App />
          </MemoryRouter>
        </StaticApiClientProvider>
      </QueryClientProvider>
    </RuntimeConfigContext.Provider>,
  );
}

const VERSION = {
  version: 2,
  status: "PUBLISHED",
  ontologyId: "o",
  source: "BOOTSTRAP",
};

describe("the version page route", () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it("opens the page of a version", async () => {
    getOntologyVersion.mockResolvedValue({
      version: VERSION,
      manifest: { files: {} },
      diff: {},
      downloadUrls: {},
      breakingMetrics: [],
    });
    renderAt("/namespaces/ns-1/ontology/versions/2");
    expect(
      await screen.findByRole("heading", { level: 1, name: /^v2/ }),
    ).toBeInTheDocument();
    // The page's first read leaves out the catalog check, which the page
    // then makes for the active v2 in a read of its own.
    expect(getOntologyVersion).toHaveBeenNthCalledWith(1, api, "ns-1", 2);
    await waitFor(() =>
      expect(getOntologyVersion).toHaveBeenNthCalledWith(2, api, "ns-1", 2, {
        checkCatalog: true,
      }),
    );
  });

  it("opens the tab of the version's page that the address names", async () => {
    getOntologyVersion.mockResolvedValue({
      version: VERSION,
      manifest: { files: {} },
      diff: {},
      downloadUrls: {},
      breakingMetrics: [],
    });
    renderAt("/namespaces/ns-1/ontology/versions/2?tab=deployment");
    expect(
      await screen.findByRole("tab", { name: "Deployment", selected: true }),
    ).toBeInTheDocument();
  });

  it("opens the Changes tab for an address of the Files tab, which is gone", async () => {
    getOntologyVersion.mockResolvedValue({
      version: VERSION,
      manifest: { files: {} },
      diff: {},
      downloadUrls: {},
      breakingMetrics: [],
    });
    renderAt("/namespaces/ns-1/ontology/versions/2?tab=files");
    expect(
      await screen.findByRole("tab", { name: "Changes", selected: true }),
    ).toBeInTheDocument();
  });

  it("reads the largest version number the engine accepts", async () => {
    getOntologyVersion.mockReturnValue(new Promise(() => {}));
    renderAt("/namespaces/ns-1/ontology/versions/1000000000");
    await vi.waitFor(() =>
      expect(getOntologyVersion).toHaveBeenCalledWith(api, "ns-1", 1000000000),
    );
  });

  it("says the version was not found when the namespace has no such version", async () => {
    getOntologyVersion.mockRejectedValue(
      new ApiError(404, "NotFound", "Version 7 not found"),
    );
    renderAt("/namespaces/ns-1/ontology/versions/7");
    expect(await screen.findByText("Version not found")).toBeInTheDocument();
    expect(
      screen.getByText("This namespace has no version v7."),
    ).toBeInTheDocument();
  });

  it.each(["latest", "0", "-1", "1.5", "2e3", "007", "1000000001"])(
    "says the version was not found for /versions/%s, without reading one",
    async (version) => {
      renderAt(`/namespaces/ns-1/ontology/versions/${version}`);
      expect(await screen.findByText("Version not found")).toBeInTheDocument();
      expect(
        screen.getByText(`This namespace has no version ${version}.`),
      ).toBeInTheDocument();
      expect(getOntologyVersion).not.toHaveBeenCalled();
    },
  );
});
