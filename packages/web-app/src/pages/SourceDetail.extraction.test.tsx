// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi } from "vitest";
import { SourceDetail } from "./SourceDetail";
import { LocaleProvider } from "../i18n/LocaleProvider";

// ---------------------------------------------------------------------------
// The extraction config a source was created with has to be visible afterwards.
// The vision mode is billed per page, so a run that read a few thousand pages
// with a model must be distinguishable from one that read the text layer for
// free — and the setting is chosen once at creation and never shown again
// otherwise. A separate file from SourceDetail.test.tsx because that suite pins
// useGetSource to a single fixture.
// ---------------------------------------------------------------------------

const NS = "550e8400-e29b-41d4-a716-446655440000";
const SRC = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";

const currentSource = vi.hoisted(() => ({
  value: {} as Record<string, unknown>,
}));

vi.mock("@api-hooks", () => ({
  useGetSource: () => ({
    data: { body: currentSource.value },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useDeleteSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRescanSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useStopIngestion: () => ({
    mutate: vi.fn(),
    isPending: false,
    error: null,
    reset: vi.fn(),
  }),
  useListSourceTables: () => ({ data: { items: [] }, isLoading: false }),
  useApproveSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRejectSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useGetSourceScanJob: () => ({ data: undefined }),
  // Re-scan review hooks the page calls unconditionally (main, #683). Not
  // exercised here, but the mock must expose every hook the component imports
  // or the render throws before reaching the extraction-config assertions.
  useListSourceScanJobs: () => ({ data: undefined }),
  useKeepRescanRemoval: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("@coa/control-plane-client", () => ({
  ReviewDecision: { APPROVED: "APPROVED", REJECTED: "REJECTED" },
  ReviewStatus: { APPROVED: "APPROVED", PENDING_REVIEW: "PENDING_REVIEW" },
  SourceStatus: { COMPLETED: "COMPLETED", SCAN_FAILED: "SCAN_FAILED" },
  ReviewSourceTableCommand: class {
    input: Record<string, unknown>;
    constructor(input: Record<string, unknown>) {
      this.input = input;
    }
  },
}));

vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: vi.fn() }),
}));

function renderWith(extractionConfig: Record<string, unknown> | undefined) {
  currentSource.value = {
    sourceId: SRC,
    namespaceId: NS,
    name: "vendor-catalogues",
    sourceType: "DOCUMENTS",
    sourceSubType: "LOCAL_UPLOAD",
    status: "COMPLETED",
    createdAt: 1785809229,
    updatedAt: 1785809229,
    documentDetails: {
      s3Prefixes: ["docs/"],
      filesTotal: 2,
      filesPreprocessed: 2,
      ...(extractionConfig ? { extractionConfig } : {}),
    },
  };
  return render(
    <LocaleProvider>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={[`/namespaces/${NS}/sources/${SRC}`]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/sources/:sourceId"
              element={<SourceDetail />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </LocaleProvider>,
  );
}

describe("SourceDetail — PDF text extraction is visible after the fact", () => {
  it("names the mode when the LLM read every page", () => {
    renderWith({
      pdfTextExtraction: "vision_llm",
      visionModelId: "us.anthropic.claude-sonnet-4-6",
      enableVersioning: true,
      deletePrevVersions: false,
    });

    expect(screen.getByText("PDF text extraction")).toBeInTheDocument();
    // The billing consequence is part of the label, not a footnote: this is the
    // only place a completed run discloses that it cost money per page.
    expect(screen.getByText(/billed per page/i)).toBeInTheDocument();
  });

  it("does not show a model id, because the source does not choose one", () => {
    // The model is deployment config (VISION_MODEL_ID on the task definition),
    // not a per-source field — a caller-supplied id could name a model the
    // deployment has no Bedrock access to, failing part-way through an ingestion
    // instead of at deploy time. Showing it here would imply this source pinned a
    // model it never chose, and would go stale the moment the deployment changed.
    //
    // A stale `visionModelId` is present in the fixture on purpose: sources
    // created while the field was still in the API have one stored, and it must
    // not be surfaced.
    renderWith({
      pdfTextExtraction: "vision_llm",
      visionModelId: "us.anthropic.claude-sonnet-4-6",
      enableVersioning: true,
      deletePrevVersions: false,
    });

    expect(screen.queryByText("Vision model")).not.toBeInTheDocument();
    expect(
      screen.queryByText("us.anthropic.claude-sonnet-4-6"),
    ).not.toBeInTheDocument();
  });

  it("names the text-layer mode without implying a model was involved", () => {
    renderWith({
      pdfTextExtraction: "embedded_text",
      visionModelId: "us.anthropic.claude-sonnet-4-6",
      enableVersioning: true,
      deletePrevVersions: false,
    });

    expect(screen.getByText("Text layer only")).toBeInTheDocument();
    expect(screen.queryByText("Vision model")).not.toBeInTheDocument();
  });

  it("reads an absent value as the text-layer default, not as unknown", () => {
    // Sources created before the option existed have nothing stored.
    renderWith({ enableVersioning: true, deletePrevVersions: false });

    expect(screen.getByText("Text layer only")).toBeInTheDocument();
  });

  it("still shows the pre-existing versioning fields", () => {
    renderWith({
      pdfTextExtraction: "vision_llm",
      enableVersioning: true,
      deletePrevVersions: false,
    });

    expect(screen.getByText("Versioning")).toBeInTheDocument();
    expect(screen.getByText("Delete previous versions")).toBeInTheDocument();
  });

  it("shows the mode in Japanese when the console is in Japanese", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    try {
      renderWith({
        pdfTextExtraction: "vision_llm",
        enableVersioning: true,
        deletePrevVersions: false,
      });
      expect(await screen.findByText("PDF のテキスト抽出")).toBeInTheDocument();
      expect(
        screen.getByText("LLM が全ページを読み取る（ページごとに課金）"),
      ).toBeInTheDocument();
      expect(screen.queryByText("PDF text extraction")).toBeNull();
    } finally {
      window.localStorage.removeItem("scl.locale");
    }
  });
});
