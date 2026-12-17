// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProposalDetailPage } from "./ProposalDetail";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import type { ApiClient } from "@components/ApiClientProvider";
import type { Proposal } from "../../../services/ontology-engine";
import { formatCloudscapeTimestamp } from "@utils/timestamps";

// The proposal page's Summary in the reader's language.

vi.mock("@components/graph/OntologyGraphFlow", () => ({
  OntologyGraphFlow: () => null,
}));
const api = { get: vi.fn(), post: vi.fn() } as unknown as ApiClient;
vi.mock("@components/ApiClientProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@components/ApiClientProvider")>()),
  useApiClient: () => api,
}));
vi.mock("@components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({ current: undefined }),
}));
const getProposal = vi.fn();
vi.mock("../../../services/ontology-engine", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../../../services/ontology-engine")
  >()),
  getProposal: (...a: unknown[]) => getProposal(...a),
  listOntologyVersions: vi
    .fn()
    .mockResolvedValue({ versions: [], activeVersion: null }),
}));

const CREATED = "2026-10-23T22:54:50.002066+00:00";

function proposal(overrides: Partial<Proposal> = {}): Proposal {
  return {
    proposal_id: "p-1",
    job_id: "j-1",
    namespace: "ns",
    ontology_id: "ont",
    proposal_type: "induced",
    status: "pending",
    created_at: CREATED,
    updated_at: CREATED,
    ontology_turtle: "",
    r2rml_turtle: "",
    ...overrides,
  };
}

function renderInJapanese() {
  window.localStorage.setItem("scl.locale", "ja");
  return render(
    <LocaleProvider>
      <MemoryRouter initialEntries={["/namespaces/ns/proposals/p-1"]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/proposals/:proposalId"
            element={<ProposalDetailPage />}
          />
        </Routes>
      </MemoryRouter>
    </LocaleProvider>,
  );
}

describe("ProposalDetail summary in Japanese", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("shows when the proposal was created in the reader's date format", async () => {
    getProposal.mockResolvedValue(proposal());
    renderInJapanese();
    // In the Cloudscape format, as the version pages write a time.
    expect(
      await screen.findByText(formatCloudscapeTimestamp(CREATED, "ja")),
    ).toBeInTheDocument();
    expect(screen.queryByText(CREATED)).toBeNull();
    expect(
      screen.queryByText(new Date(CREATED).toLocaleString("ja")),
    ).toBeNull();
  });

  it("words a failed proposal's status in Japanese", async () => {
    getProposal.mockResolvedValue(proposal({ status: "failed" }));
    renderInJapanese();
    await screen.findByText(formatCloudscapeTimestamp(CREATED, "ja"));
    expect(screen.getByText("失敗")).toBeInTheDocument();
    expect(screen.queryByText("failed")).toBeNull();
  });
});

describe("ProposalDetail summary", () => {
  afterEach(() => {
    window.localStorage.clear();
  });

  function renderInEnglish() {
    window.localStorage.setItem("scl.locale", "en");
    return render(
      <LocaleProvider>
        <MemoryRouter initialEntries={["/namespaces/ns/proposals/p-1"]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/proposals/:proposalId"
              element={<ProposalDetailPage />}
            />
          </Routes>
        </MemoryRouter>
      </LocaleProvider>,
    );
  }

  it("names a documents proposal's one source, the lexical graph, in the singular", async () => {
    getProposal.mockResolvedValue(
      proposal({
        source_type: "UNSTRUCTURED",
        metadata: { datasource_ids: ["ds-1", "ds-2"] },
      }),
    );
    renderInEnglish();
    expect(await screen.findByText("Lexical Graph")).toBeTruthy();
    expect(screen.getByText("Data source")).toBeTruthy();
    expect(screen.queryByText("Data sources")).toBeNull();
  });

  it("lists only the ids it can read, and a dash for none", async () => {
    getProposal.mockResolvedValue(
      proposal({ metadata: { datasource_ids: ["ds-1", 7] } }),
    );
    const { unmount } = renderInEnglish();
    expect(await screen.findByText("ds-1")).toBeTruthy();
    expect(screen.getByText("Data source")).toBeTruthy();
    unmount();
    getProposal.mockResolvedValue(
      proposal({ metadata: { datasource_ids: [] } }),
    );
    renderInEnglish();
    expect(await screen.findByText("Data source")).toBeTruthy();
  });

  it.each([
    [["ds-1"], "Data source"],
    [["ds-1", "ds-2"], "Data sources"],
  ])("names %j as the summary's %s", async (ids, label) => {
    window.localStorage.setItem("scl.locale", "en");
    getProposal.mockResolvedValue(
      proposal({ metadata: { datasource_ids: ids } }),
    );
    render(
      <LocaleProvider>
        <MemoryRouter initialEntries={["/namespaces/ns/proposals/p-1"]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/proposals/:proposalId"
              element={<ProposalDetailPage />}
            />
          </Routes>
        </MemoryRouter>
      </LocaleProvider>,
    );
    expect(await screen.findByText(label)).toBeTruthy();
    expect(screen.getByText(ids.join(", "))).toBeTruthy();
    expect(screen.queryByText("Datasource(s)")).toBeNull();
  });
});
