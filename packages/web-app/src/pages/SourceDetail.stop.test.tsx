// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { ControlPlaneServiceServiceException } from "@coa/control-plane-client";
import { SourceDetail } from "./SourceDetail";

// Stopping a document ingestion names the exact run the page read
// (currentRunId + ingestionGeneration), so a late stop cannot stop a later run.
// STOPPING blocks every action until cleanup ends, SCAN_STOPPED is idle, and
// STOP_FAILED offers the stop again or a delete.
const mockGetSource = vi.hoisted(() => vi.fn());
const mockStopIngestion = vi.hoisted(() => vi.fn());
const refetchMock = vi.hoisted(() => vi.fn());

vi.mock("@api-hooks", () => ({
  useGetSource: mockGetSource,
  useDeleteSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRescanSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useStopIngestion: mockStopIngestion,
  useListSourceTables: () => ({ data: { items: [] }, isLoading: false }),
  useApproveSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRejectSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useGetSourceScanJob: () => ({ data: undefined }),
  useListSourceScanJobs: () => ({ data: undefined }),
  useKeepRescanRemoval: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("@coa/control-plane-client", () => ({
  // A real class so extractErrorMessage's instanceof check holds for the
  // exceptions built below.
  ControlPlaneServiceServiceException: class extends Error {},
  ReviewDecision: { APPROVED: "APPROVED", REJECTED: "REJECTED" },
  ReviewStatus: {
    APPROVED: "APPROVED",
    PENDING_REVIEW: "PENDING_REVIEW",
    REJECTED: "REJECTED",
  },
  SourceStatus: {
    REGISTERED: "REGISTERED",
    SCANNING: "SCANNING",
    SCANNING_ENTITY_EXTRACTION: "SCANNING_ENTITY_EXTRACTION",
    SCANNING_KG_BUILD: "SCANNING_KG_BUILD",
    ENRICHING: "ENRICHING",
    PENDING_REVIEW: "PENDING_REVIEW",
    APPROVED: "APPROVED",
    APPROVING: "APPROVING",
    REJECTING: "REJECTING",
    COMPLETED: "COMPLETED",
    DELETING: "DELETING",
    RESCAN_REVIEW: "RESCAN_REVIEW",
    SCAN_FAILED: "SCAN_FAILED",
    STOPPING: "STOPPING",
    SCAN_STOPPED: "SCAN_STOPPED",
    STOP_FAILED: "STOP_FAILED",
    APPROVAL_FAILED: "APPROVAL_FAILED",
    REJECTION_FAILED: "REJECTION_FAILED",
  },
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

const RUN_ID = "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03";
const UUID_V4 =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/namespaces/ns-1/sources/src-1"]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/sources/:sourceId"
          element={children}
        />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>
);

const user = userEvent.setup({ delay: null });

function setDocumentSource(
  status: string,
  documentDetails: Record<string, unknown> = {
    currentRunId: RUN_ID,
    ingestionGeneration: 3,
  },
) {
  mockGetSource.mockReturnValue({
    data: {
      body: {
        sourceId: "src-1",
        name: "Product manuals",
        sourceType: "DOCUMENTS",
        sourceSubType: "S3",
        status,
        createdAt: "2026-01-01T00:00:00Z",
        updatedAt: "2026-01-02T00:00:00Z",
        documentDetails: { s3Prefixes: [], ...documentDetails },
      },
    },
    isLoading: false,
    error: null,
    refetch: refetchMock,
  });
}

function setStopHook(
  overrides: { mutate?: ReturnType<typeof vi.fn>; error?: unknown } = {},
) {
  const state = {
    mutate: overrides.mutate ?? vi.fn(),
    isPending: false,
    error: overrides.error ?? null,
    reset: vi.fn(),
  };
  mockStopIngestion.mockReturnValue(state);
  return state;
}

// Mirrors what the client throws for an unmodeled 409: the exception is named
// after the body's `code`, its message is "UnknownError", and every body field
// is copied onto it.
function conflict(body: Record<string, unknown>) {
  return Object.assign(
    Object.create(ControlPlaneServiceServiceException.prototype),
    {
      name: typeof body.code === "string" ? body.code : "Unknown",
      message: "UnknownError",
      $metadata: { httpStatusCode: 409 },
      ...body,
    },
  );
}

// The Overview status indicator, told apart from an Alert header with the same
// words by the indicator's own type class.
function statusIndicator(label: string, type: string) {
  const match = screen
    .getAllByText(label)
    .find((el) => el.closest(`[class*="awsui_status-${type}_"]`));
  expect(match, `${label} as a ${type} status indicator`).toBeDefined();
  return match;
}

const stopButton = () => screen.queryByRole("button", { name: "Stop" });
const retryStopButton = () =>
  screen.queryByRole("button", { name: "Retry stop" });

describe("SourceDetail — stop ingestion", () => {
  beforeEach(() => {
    mockGetSource.mockReset();
    mockStopIngestion.mockReset();
    refetchMock.mockReset();
  });

  it("asks first, then stops the run the page read with a fresh UUID token", async () => {
    setDocumentSource("SCANNING_KG_BUILD");
    const stop = setStopHook();
    render(<SourceDetail />, { wrapper });

    await user.click(stopButton()!);

    const dialog = within(screen.getByRole("dialog"));
    expect(
      dialog.getByText(/^Stop the running ingestion of Product manuals\?/),
    ).toBeInTheDocument();
    expect(dialog.getByText(/partial data/i)).toBeInTheDocument();
    expect(
      dialog.getByText(/earlier completed ingestions is kept/i),
    ).toBeInTheDocument();
    // Opening the dialog must not have sent anything.
    expect(stop.mutate).not.toHaveBeenCalled();

    await user.click(dialog.getByRole("button", { name: "Stop ingestion" }));

    expect(stop.mutate).toHaveBeenCalledTimes(1);
    expect(stop.mutate).toHaveBeenCalledWith({
      expectedRunId: RUN_ID,
      expectedGeneration: 3,
      clientRequestToken: expect.stringMatching(UUID_V4),
    });
  });

  it("keeps the dialog's text for the status the steward clicked Stop in", async () => {
    setDocumentSource("SCANNING_KG_BUILD");
    setStopHook();
    const { rerender } = render(<SourceDetail />, { wrapper });

    await user.click(stopButton()!);
    setDocumentSource("STOPPING");
    rerender(<SourceDetail />);

    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("Stop this ingestion?")).toBeInTheDocument();
    expect(
      dialog.getByRole("button", { name: "Stop ingestion" }),
    ).toBeInTheDocument();
  });

  it("warns that a stop can cost previous versions when the source deletes them", async () => {
    setDocumentSource("SCANNING_KG_BUILD", {
      currentRunId: RUN_ID,
      ingestionGeneration: 3,
      extractionConfig: { enableVersioning: true, deletePrevVersions: true },
    });
    setStopHook();
    render(<SourceDetail />, { wrapper });

    await user.click(stopButton()!);

    expect(
      within(screen.getByRole("dialog")).getByText(
        /deletes its previous versions/i,
      ),
    ).toBeInTheDocument();
  });

  it("does not warn about previous versions for a source that keeps them", async () => {
    setDocumentSource("SCANNING_KG_BUILD");
    setStopHook();
    render(<SourceDetail />, { wrapper });

    await user.click(stopButton()!);

    expect(
      within(screen.getByRole("dialog")).queryByText(
        /deletes its previous versions/i,
      ),
    ).not.toBeInTheDocument();
  });

  it("uses a new token for every confirmed click", async () => {
    setDocumentSource("SCANNING");
    const stop = setStopHook();
    render(<SourceDetail />, { wrapper });

    for (let i = 0; i < 2; i++) {
      await user.click(stopButton()!);
      await user.click(screen.getByRole("button", { name: "Stop ingestion" }));
    }

    const tokens = stop.mutate.mock.calls.map(
      ([vars]) => (vars as { clientRequestToken: string }).clientRequestToken,
    );
    expect(tokens).toHaveLength(2);
    expect(tokens[0]).not.toBe(tokens[1]);
  });

  it("sends nothing when the confirmation is cancelled", async () => {
    setDocumentSource("REGISTERED");
    const stop = setStopHook();
    render(<SourceDetail />, { wrapper });

    await user.click(stopButton()!);
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(stop.mutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it.each(["COMPLETED", "SCAN_STOPPED", "SCAN_FAILED"])(
    "offers no Stop for a %s document source",
    (status) => {
      setDocumentSource(status);
      setStopHook();
      render(<SourceDetail />, { wrapper });

      expect(stopButton()).not.toBeInTheDocument();
      expect(retryStopButton()).not.toBeInTheDocument();
    },
  );

  it("offers no Stop for a database source, even while it scans", () => {
    mockGetSource.mockReturnValue({
      data: {
        body: {
          sourceId: "src-1",
          name: "Sales warehouse",
          sourceType: "DATABASE",
          sourceSubType: "GLUE_DATABASE",
          status: "SCANNING",
          createdAt: "2026-01-01T00:00:00Z",
          databaseDetails: { tablesDiscovered: 0, tablesApproved: 0 },
        },
      },
      isLoading: false,
      error: null,
      refetch: refetchMock,
    });
    setStopHook();
    render(<SourceDetail />, { wrapper });

    expect(stopButton()).not.toBeInTheDocument();
  });

  it("offers no Stop when the read carries no run identity to name", () => {
    setDocumentSource("SCANNING", {});
    setStopHook();
    render(<SourceDetail />, { wrapper });

    expect(stopButton()).not.toBeInTheDocument();
  });

  it("renders STOPPING as in progress with Re-scan and Delete unavailable", () => {
    setDocumentSource("STOPPING");
    setStopHook();
    render(<SourceDetail />, { wrapper });

    statusIndicator("Stopping", "in-progress");
    expect(screen.getByRole("button", { name: "Re-scan" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(stopButton()).not.toBeInTheDocument();
    expect(
      screen.getByText(/this page will update automatically/i),
    ).toBeInTheDocument();
  });

  it("offers Retry stop in STOPPING, which restarts the removal for the same run", async () => {
    setDocumentSource("STOPPING");
    const stop = setStopHook();
    render(<SourceDetail />, { wrapper });

    await user.click(retryStopButton()!);
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("Restart the removal?")).toBeInTheDocument();
    expect(dialog.getByText(/not started twice/i)).toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Retry stop" }));

    expect(stop.mutate).toHaveBeenCalledWith({
      expectedRunId: RUN_ID,
      expectedGeneration: 3,
      clientRequestToken: expect.stringMatching(UUID_V4),
    });
  });

  it("renders SCAN_STOPPED as a neutral Stopped state with Re-scan and Delete enabled", () => {
    setDocumentSource("SCAN_STOPPED");
    setStopHook();
    render(<SourceDetail />, { wrapper });

    statusIndicator("Stopped", "stopped");
    expect(screen.getByRole("button", { name: "Re-scan" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeEnabled();
  });

  it("renders STOP_FAILED with its error, a retry stop and Delete, but no Re-scan", async () => {
    const cleanupError =
      "STOP_CLEANUP_FAILED: the stopped run's data could not be removed (States.Timeout).";
    setDocumentSource("STOP_FAILED", {
      currentRunId: RUN_ID,
      ingestionGeneration: 3,
      errorMessage: cleanupError,
    });
    const stop = setStopHook();
    render(<SourceDetail />, { wrapper });

    statusIndicator("Stop failed", "error");
    expect(screen.getByText(cleanupError)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Re-scan" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeEnabled();

    await user.click(retryStopButton()!);
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText(/could not be removed/i)).toBeInTheDocument();
    expect(
      dialog.getByText(/earlier completed ingestions is kept/i),
    ).toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Retry stop" }));

    expect(stop.mutate).toHaveBeenCalledWith({
      expectedRunId: RUN_ID,
      expectedGeneration: 3,
      clientRequestToken: expect.stringMatching(UUID_V4),
    });
  });

  it("explains a RUN_CHANGED refusal and refetches the source on request", async () => {
    setDocumentSource("SCANNING");
    const stop = setStopHook({
      error: conflict({
        code: "RUN_CHANGED",
        error:
          "The source is no longer running the ingestion the request names.",
      }),
    });
    render(<SourceDetail />, { wrapper });

    expect(
      screen.getByText("The ingestion changed since this page loaded"),
    ).toBeInTheDocument();
    expect(refetchMock).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Refresh source" }));

    expect(refetchMock).toHaveBeenCalledTimes(1);
    expect(stop.reset).toHaveBeenCalledTimes(1);
  });

  it("shows the API's error text for any other stop failure", () => {
    setDocumentSource("SCANNING");
    setStopHook({
      error: conflict({
        code: "EXECUTION_NOT_READY",
        error: "The ingestion has not registered its workflow yet; retry.",
      }),
    });
    render(<SourceDetail />, { wrapper });

    expect(screen.getByText("Failed to stop ingestion")).toBeInTheDocument();
    expect(
      screen.getByText(
        "The ingestion has not registered its workflow yet; retry.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("The ingestion changed since this page loaded"),
    ).not.toBeInTheDocument();
  });
});
