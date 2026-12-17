// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  cleanup,
  within,
  act,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { ProposalStatus } from "@coa/control-plane-client";
import {
  ToolsPanelProvider,
  useToolsPanel,
} from "@components/ToolsPanelProvider";
import {
  OntologyPage,
  proposalStatusDisplay,
  proposalStatusText,
  resolveCompletedInductionAction,
} from "./OntologyPage";
import {
  deleteOntologyCopy,
  ontologyIngestState,
  ONTOLOGY_INGEST_STATUS,
  ONTOLOGY_INGEST_TERMINAL,
} from "@utils/ontology-display";
import type { OntologyRecord } from "../services/ontology-engine";
import { formatAppMessage } from "../i18n/appMessages";
import { LocaleProvider, type AppTranslate } from "../i18n/LocaleProvider";
import { formatCloudscapeTimestamp } from "@utils/timestamps";

function record(overrides: Partial<OntologyRecord>): OntologyRecord {
  return {
    ontologyId: "http://ex.org/o",
    uri: "http://ex.org/o",
    title: "Onto",
    ontologyType: "foundational",
    format: "turtle",
    domainTags: [],
    classCount: 0,
    propertyCount: 0,
    axiomCount: 0,
    embeddingCount: 0,
    createdAt: "",
    updatedAt: "",
    ...overrides,
  };
}

describe("ontologyIngestState derivation", () => {
  it("maps parseStatus ok → ready", () => {
    expect(ontologyIngestState(record({ parseStatus: "ok" }))).toBe("ready");
  });
  it("maps parseStatus parse_error → failed", () => {
    expect(ontologyIngestState(record({ parseStatus: "parse_error" }))).toBe(
      "failed",
    );
  });
  it("maps parseStatus pending (no embeddings yet) → ingesting", () => {
    expect(ontologyIngestState(record({ parseStatus: "pending" }))).toBe(
      "ingesting",
    );
  });
  it("treats pending-with-embeddings as ready (foundational-load leaves parseStatus stuck at pending)", () => {
    // Regression: FIBO ontologies load embeddings but the append path can
    // leave parseStatus="pending" — a positive embeddingCount means DONE,
    // so it must NOT show "Ingesting" forever (which also hung the poll).
    expect(
      ontologyIngestState(
        record({ parseStatus: "pending", embeddingCount: 11 }),
      ),
    ).toBe("ready");
  });
  it("parse_error wins even with embeddings present", () => {
    expect(
      ontologyIngestState(
        record({ parseStatus: "parse_error", embeddingCount: 5 }),
      ),
    ).toBe("failed");
  });
  it("falls back to ready for legacy rows (no parseStatus, embeddings > 0)", () => {
    expect(
      ontologyIngestState(record({ parseStatus: null, embeddingCount: 42 })),
    ).toBe("ready");
  });
  it("treats a legacy row with no embeddings as still ingesting", () => {
    expect(
      ontologyIngestState(record({ parseStatus: null, embeddingCount: 0 })),
    ).toBe("ingesting");
  });

  it("marks ready + failed as terminal, ingesting as non-terminal", () => {
    expect(ONTOLOGY_INGEST_TERMINAL.has("ready")).toBe(true);
    expect(ONTOLOGY_INGEST_TERMINAL.has("failed")).toBe(true);
    expect(ONTOLOGY_INGEST_TERMINAL.has("ingesting")).toBe(false);
    expect(ONTOLOGY_INGEST_STATUS.ready.label).toBe("Ready");
    expect(ONTOLOGY_INGEST_STATUS.failed.type).toBe("error");
  });
});

describe("resolveCompletedInductionAction", () => {
  it("returns a duplicate action (no navigation) when duplicate_of is set", () => {
    const action = resolveCompletedInductionAction(
      {
        duplicate_of: "accepted-123",
        report: { induced_ontology_id: "job-1" },
      },
      "job-1",
    );
    // duplicate_of wins even when a report id is present — the run made no new
    // proposal, so we must point at the pre-existing one and NOT navigate.
    expect(action).toEqual({ kind: "duplicate", proposalId: "accepted-123" });
  });

  it("navigates to induced_ontology_id when present on a normal run", () => {
    const action = resolveCompletedInductionAction(
      { report: { induced_ontology_id: "prop-9" } },
      "job-9",
    );
    expect(action).toEqual({ kind: "navigate", proposalId: "prop-9" });
  });

  it("falls back to the polled job id when the report id is absent", () => {
    // proposal_id == job_id on the normal path; resilient when induced_ontology_id
    // isn't hydrated on the DDB-fallback poll response.
    const action = resolveCompletedInductionAction({ report: {} }, "job-7");
    expect(action).toEqual({ kind: "navigate", proposalId: "job-7" });
  });

  it("navigates to a bridge job's own proposal", () => {
    const action = resolveCompletedInductionAction(
      { bridge_report: { proposal_id: "bridge-prop" } },
      "bridge-job",
    );
    expect(action).toEqual({ kind: "navigate", proposalId: "bridge-prop" });
  });

  it("refreshes, not navigates to the job id, when a bridge job proposed nothing", () => {
    // No proposal row exists for that job id: navigating would open a 404.
    const action = resolveCompletedInductionAction(
      { bridge_report: {} },
      "bridge-job",
    );
    expect(action).toEqual({ kind: "refresh" });
  });

  it("refreshes when there is neither a duplicate nor any id to navigate to", () => {
    const action = resolveCompletedInductionAction({}, null);
    expect(action).toEqual({ kind: "refresh" });
  });
});

describe("deleteOntologyCopy", () => {
  it("frames foundational deletion as re-loadable (reversible)", () => {
    const copy = deleteOntologyCopy("foundational");
    expect(copy.reloadable).toBe(true);
    expect(copy.header).toMatch(/foundational/i);
  });
  it("frames user-uploaded deletion as permanent", () => {
    const copy = deleteOntologyCopy("user_uploaded");
    expect(copy.reloadable).toBe(false);
    expect(copy.header).toMatch(/cannot be undone/i);
  });
  it("frames induced deletion as permanent", () => {
    expect(deleteOntologyCopy("induced").reloadable).toBe(false);
  });
  it("defaults unknown types to permanent (safer framing)", () => {
    expect(deleteOntologyCopy("something_else").reloadable).toBe(false);
  });
});

// The caller's role: true for one that can change the ontology (a data steward).
const access = vi.hoisted(() => ({ canManage: true }));
vi.mock("@api-hooks/use-can-manage-ontology", () => ({
  useCanManageOntology: () => access.canManage,
}));

const listOntologies = vi.fn();
const listFoundationalOntologies = vi.fn();
const loadFoundationalOntology = vi.fn();
const listAllProposals = vi.fn();
const triggerInduction = vi.fn();
const getInductionJob = vi.fn();
const deleteOntology = vi.fn();
// The Versions tab is the real one: it lists the namespace's versions.
const listOntologyVersions = vi.fn();
vi.mock("../services/ontology-engine", () => ({
  listOntologies: (...args: unknown[]) => listOntologies(...args),
  listFoundationalOntologies: (...args: unknown[]) =>
    listFoundationalOntologies(...args),
  listAllProposals: (...args: unknown[]) => listAllProposals(...args),
  triggerInduction: (...args: unknown[]) => triggerInduction(...args),
  getInductionJob: (...args: unknown[]) => getInductionJob(...args),
  uploadOntologyFile: vi.fn(),
  loadFoundationalOntology: (...args: unknown[]) =>
    loadFoundationalOntology(...args),
  deleteOntology: (...args: unknown[]) => deleteOntology(...args),
  listOntologyVersions: (...args: unknown[]) => listOntologyVersions(...args),
  getOntologyVersion: vi.fn(),
  deployOntologyVersion: vi.fn(),
}));

// ApiError defined INSIDE the factory (vi.mock is hoisted above top-level
// declarations, so it can't close over an outer class). Its shape mirrors the
// real ApiError (public numeric `status`) so startInduction's
// `e instanceof ApiError && e.status === 409` branch works under the mock.
const mockApiGet = vi.fn();
vi.mock("@components/ApiClientProvider", () => {
  class ApiError extends Error {
    constructor(
      public readonly status: number,
      public readonly code: string,
      message: string,
    ) {
      super(message);
    }
  }
  // The client object identity MUST be stable across renders: OntologyPage's
  // source-loading effects list `apiClient` in their dep arrays, so returning a
  // fresh `{ get }` literal per call would re-run them on every render. Each
  // re-run sets `cancelled = true` on the previous pass, swallowing the error
  // the DOCUMENTS test asserts on (and destabilising the whole file).
  // Delegate through a closure so per-test `mockApiGet` overrides still apply.
  const stableClient = {
    get: (...args: unknown[]) => mockApiGet(...args),
  };
  return {
    useApiClient: () => stableClient,
    ApiError,
  };
});

vi.mock("./ontology/induce/InductionStages", () => ({
  InductionStages: () => null,
}));

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/namespaces/ns/ontology"]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/ontology"
          element={<OntologyPage />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

/**
 * Render and switch to the "Reference ontologies" tab. The page defaults to the
 * Proposals tab (the review queue), so tests that assert reference-ontology
 * table/actions content must open that tab first.
 */
async function renderReferenceOntologiesTab() {
  const result = renderPage();
  // Scope ALL queries — including the tab switch itself — to THIS render's
  // container. A prior test's tree can linger briefly before cleanup(), so a
  // page-global `screen` query would match its stale (detached) tab/"Load"/
  // "Delete" nodes; clicking a stale tab leaves the live page on Proposals and
  // the reference-ontologies content never mounts. `within(container)` pins
  // every lookup to this mount.
  const view = within(result.container);
  // Cloudscape renders inactive tab panels lazily, so the reference-ontologies
  // content (and its listOntologies fetch) only mounts after this click.
  fireEvent.click(await view.findByText("Reference ontologies"));
  return view;
}

describe("OntologiesTab Actions cell", () => {
  beforeEach(() => {
    // Unmount any prior test's tree first. The table's ingest/delete poll
    // (setInterval bumping refreshKey while a row is non-terminal) keeps
    // re-rendering a detached tree; without an explicit unmount, findAllByText
    // can match those stale nodes in the next test.
    cleanup();
    vi.clearAllMocks();
    // Default: no proposals → induction lock stays open. Individual tests
    // override to exercise the in-progress / awaiting-review lock.
    listAllProposals.mockResolvedValue([]);
    // Default: sources API succeeds with empty lists. Individual tests override.
    mockApiGet.mockResolvedValue({ items: [] });
  });

  it("shows an ingest StatusIndicator for a loaded row and Load for an available foundational", async () => {
    // One registered (loaded, ready) ontology.
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/loaded",
        uri: "http://ex.org/loaded",
        title: "Loaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
        classCount: 5,
      }),
    ]);
    // One curated foundational NOT yet loaded → placeholder "Load" row.
    listFoundationalOntologies.mockResolvedValue({
      items: [
        {
          key: "fibo",
          uri: "http://ex.org/fibo",
          title: "FIBO",
          description: "",
          format: "turtle",
          domainTags: [],
        },
      ],
    });

    const view = await renderReferenceOntologiesTab();

    // Loaded row → ingest state indicator.
    await view.findByText("Ready");
    // Available foundational → Load action.
    expect(view.getByText("Load")).toBeInTheDocument();
  });

  it("clicking Load fires the 202 POST and refreshes — without a button-side ingest-status poll", async () => {
    listOntologies.mockResolvedValue([]);
    listFoundationalOntologies.mockResolvedValue({
      items: [
        {
          key: "fibo",
          uri: "http://ex.org/fibo",
          title: "FIBO",
          description: "",
          format: "turtle",
          domainTags: [],
        },
      ],
    });
    // 202 → PENDING job keyed by the ontology URI. The backend has already
    // written an `ingesting` registry row synchronously, so the table's own
    // ingest poll (not the button) drives it to a terminal state.
    loadFoundationalOntology.mockResolvedValue({
      jobId: "job-1",
      ontologyId: "http://ex.org/fibo",
      status: "pending",
    });

    const view = await renderReferenceOntologiesTab();
    const listCallsBefore = listOntologies.mock.calls.length;
    // The table re-renders as listOntologies/listFoundationalOntologies resolve,
    // so a Load node grabbed once can be detached by a pending re-render before
    // the click lands (its handler then never fires). Re-query and click inside
    // waitFor so it retries against the live node until the POST actually fires.
    await waitFor(() => {
      fireEvent.click(view.getByText("Load"));
      expect(loadFoundationalOntology).toHaveBeenCalledWith(
        expect.anything(),
        "ns",
        "fibo",
      );
    });
    // It then refreshes the list (bumped refreshKey) so the new `ingesting`
    // row appears — the table poll takes over from there.
    await waitFor(() =>
      expect(listOntologies.mock.calls.length).toBeGreaterThan(listCallsBefore),
    );
  }, 10000);

  it("offers a Delete action for BOTH loaded foundational and uploaded rows", async () => {
    // Every LOADED reference ontology is deletable (uploaded = user content;
    // foundational = re-loadable curated reference). A not-yet-loaded catalog
    // placeholder (_available) stays Load-only and is covered separately.
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/mine",
        uri: "http://ex.org/mine",
        title: "My Uploaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
      }),
      record({
        ontologyId: "http://ex.org/fibo",
        uri: "http://ex.org/fibo",
        title: "FIBO Loaded",
        ontologyType: "foundational",
        parseStatus: "ok",
        embeddingCount: 10,
      }),
    ]);
    // A curated foundational NOT yet loaded → placeholder Load row, no Delete.
    listFoundationalOntologies.mockResolvedValue({
      items: [
        {
          key: "schema-org",
          uri: "http://ex.org/schema",
          title: "Schema.org (available)",
          description: "",
          format: "turtle",
          domainTags: [],
        },
      ],
    });

    const view = await renderReferenceOntologiesTab();

    // Both LOADED rows (uploaded + foundational) expose Delete; the available
    // placeholder shows Load, not Delete → exactly two Delete buttons.
    await view.findByText("My Uploaded Onto");
    await view.findByText("FIBO Loaded");
    const deleteButtons = await view.findAllByText("Delete");
    expect(deleteButtons).toHaveLength(2);
    // The not-yet-loaded catalog row offers Load, not Delete.
    expect(await view.findAllByText("Load")).toHaveLength(1);
  });

  it("disables Delete on a foundational row while an induced ontology exists (mirrors backend 409 guard)", async () => {
    // A loaded foundational + an induced ontology in the same namespace. The
    // induced one is grounded against the foundational, so the backend refuses
    // to delete the foundational (409); the UI disables its Delete to match.
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/fibo",
        uri: "http://ex.org/fibo",
        title: "FIBO Loaded",
        ontologyType: "foundational",
        parseStatus: "ok",
        embeddingCount: 10,
      }),
      record({
        ontologyId: "http://ex.org/induced",
        uri: "http://ex.org/induced",
        title: "Induced Onto",
        ontologyType: "induced",
        parseStatus: "ok",
        embeddingCount: 10,
      }),
    ]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });

    const view = await renderReferenceOntologiesTab();

    await view.findByText("FIBO Loaded");
    // The foundational row's Delete is disabled while an induced ontology
    // exists (mirrors the backend 409 grounding guard).
    const deletes = await view.findAllByText("Delete");
    const disabled = deletes.filter((el) =>
      el.closest("button")?.hasAttribute("disabled"),
    );
    expect(disabled.length).toBeGreaterThanOrEqual(1);
  });

  it("shows 'Delete in progress' and no Delete action while an uploaded row is deleting", async () => {
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/mine",
        uri: "http://ex.org/mine",
        title: "My Uploaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
        status: "deleting",
      }),
    ]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });

    const view = await renderReferenceOntologiesTab();

    await view.findByText("Delete in progress");
    // The Delete trigger stays rendered but is disabled while mid-delete, so
    // the row can't be queued for deletion twice. The deleting row runs a
    // status poll that bumps refreshKey and re-renders the table, so retry the
    // lookup+assertion inside waitFor rather than querying a node a pending
    // re-render may have just detached.
    await waitFor(() =>
      expect(view.getByRole("button", { name: "Delete" })).toBeDisabled(),
    );
  });

  it("shows a failed delete as retryable and keeps its Delete action enabled", async () => {
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/mine",
        uri: "http://ex.org/mine",
        title: "My Uploaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
        status: "deleting",
        deleteError: "Neptune DROP timed out",
      }),
    ]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });

    const view = await renderReferenceOntologiesTab();

    await view.findByText("Delete failed");
    expect(view.queryByText("Delete in progress")).toBeNull();
    await waitFor(() =>
      expect(view.getByRole("button", { name: "Delete" })).toBeEnabled(),
    );
  });

  it("keeps a failed delete's Delete enabled while an induced ontology exists, for the API to finish it", async () => {
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/mine",
        uri: "http://ex.org/mine",
        title: "My Uploaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
        status: "deleting",
        deleteError: "Proposal delete failed: p-1",
      }),
      record({
        ontologyId: "http://ex.org/induced",
        uri: "http://ex.org/induced",
        title: "Induced Onto",
        ontologyType: "induced",
        parseStatus: "ok",
        embeddingCount: 10,
      }),
    ]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });

    const view = await renderReferenceOntologiesTab();

    await view.findByText("Delete failed");
    await waitFor(() =>
      expect(view.getByRole("button", { name: "Delete" })).toBeEnabled(),
    );
  });

  it.each([
    ["keeps polling while a delete runs", undefined, true],
    ["stops polling once a delete failed", "Neptune DROP timed out", false],
  ])("%s", async (_name, deleteError, polls) => {
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/mine",
        uri: "http://ex.org/mine",
        title: "My Uploaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
        status: "deleting",
        deleteError,
      }),
    ]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const view = await renderReferenceOntologiesTab();
      await view.findByText(polls ? "Delete in progress" : "Delete failed");
      const callsBefore = listOntologies.mock.calls.length;
      await vi.advanceTimersByTimeAsync(8200);
      if (polls) {
        await waitFor(() =>
          expect(listOntologies.mock.calls.length).toBeGreaterThan(callsBefore),
        );
      } else {
        expect(listOntologies.mock.calls.length).toBe(callsBefore);
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it("deletes an uploaded ontology after the user types 'delete' to confirm", async () => {
    deleteOntology.mockResolvedValue(undefined);
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/mine",
        uri: "http://ex.org/mine",
        title: "My Uploaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
      }),
    ]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });

    const view = await renderReferenceOntologiesTab();

    // Open the confirm modal from the uploaded row's Delete action. The table
    // re-renders as its fetches resolve, so a Delete node grabbed once can be
    // detached before the click lands; re-query and click inside waitFor until
    // the modal's confirm Input (unique to the open dialog) appears.
    await waitFor(() => {
      fireEvent.click(view.getByRole("button", { name: "Delete" }));
      expect(screen.getByPlaceholderText("delete")).toBeInTheDocument();
    });

    // Scope to the modal dialog: once it's open, the table row's inline-link
    // Delete AND the modal's primary Delete both exist, so an unscoped query
    // would be ambiguous. The confirm-text Input is unique to the modal, so
    // anchor on it and walk up to the dialog container (Cloudscape's dialog
    // <div> isn't surfaced by RTL's accessibility-tree getByRole).
    const confirmInput = screen.getByPlaceholderText("delete");
    const dialog = confirmInput.closest('[role="dialog"]');
    if (!(dialog instanceof HTMLElement)) {
      throw new Error("delete modal dialog not found");
    }
    const confirmButton = within(dialog).getByRole("button", {
      name: "Delete",
    });
    // The confirm button stays disabled until the exact word is typed.
    expect(confirmButton).toBeDisabled();
    fireEvent.change(confirmInput, { target: { value: "delete" } });
    expect(confirmButton).toBeEnabled();
    fireEvent.click(confirmButton);

    // The delete call fired with the row's ontologyId (a full IRI).
    await waitFor(() =>
      expect(deleteOntology).toHaveBeenCalledWith(
        expect.anything(),
        "ns",
        "http://ex.org/mine",
      ),
    );
  });
});

describe("Induce Ontology modal — grounding is available for both strategies", () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    listOntologies.mockResolvedValue([]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });
    listAllProposals.mockResolvedValue([]);
    mockApiGet.mockResolvedValue({ items: [] });
  });

  // Cloudscape disables a button with the native attribute, or with
  // aria-disabled when it also shows a disabled reason: check both.
  function isButtonDisabled(button: HTMLElement | null | undefined): boolean {
    return (
      !!button &&
      (button.hasAttribute("disabled") ||
        button.getAttribute("aria-disabled") === "true")
    );
  }

  async function openInductionModal() {
    renderPage();
    fireEvent.click(await screen.findByText("Start induction"));
    // The modal is open once its "Strategy" form field renders.
    await screen.findByText("Strategy");
  }

  it("shows an error alert when document sources fail to load", async () => {
    // Only the DOCUMENTS fetch fails (403, network, ...); DATABASE succeeds.
    // Both effects write the SAME `datasourceError` state behind one Alert, so
    // the DATABASE call must resolve — otherwise its own catch populates the
    // Alert and the assertion passes even when the DOCUMENTS catch is a no-op
    // (i.e. the test would not detect the bug it exists to pin).
    const docError = "403 Forbidden: docs are gated";
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DOCUMENTS")) {
        return Promise.reject(new Error(docError));
      }
      return Promise.resolve({ items: [] });
    });

    const { container } = renderPage();
    const view = within(container);

    // The Alert must carry the DOCUMENTS error text specifically — asserting on
    // the generic header alone would also pass on a DATABASE-path failure.
    await view.findByText(docError);
    expect(view.getByText("Could not load data sources")).toBeInTheDocument();
  });

  it("shows the grounding option for the default (structured) strategy", async () => {
    await openInductionModal();
    // Default strategy is table_to_ontology → grounding field is present.
    expect(
      screen.getByText("Grounding ontologies (optional)"),
    ).toBeInTheDocument();
  });

  it("keeps the grounding option when the unstructured strategy is selected", async () => {
    await openInductionModal();
    expect(
      screen.getByText("Grounding ontologies (optional)"),
    ).toBeInTheDocument();

    // Open the strategy Select (mousedown on the Cloudscape button trigger,
    // not the label span) and pick the unstructured option by its role. The
    // Cloudscape option is a div that commits selection on mouseup, so fire
    // both mouseUp and click to be robust.
    const strategyTrigger = screen
      .getByText("Table to Ontology")
      .closest("button");
    expect(strategyTrigger).not.toBeNull();
    fireEvent.mouseDown(strategyTrigger!);
    const unstructuredOption = await screen.findByRole("option", {
      name: /Unstructured \(Lexical Graph\)/,
    });
    fireEvent.mouseUp(unstructuredOption);
    fireEvent.click(unstructuredOption);

    await waitFor(() =>
      expect(
        screen.getByText("Grounding ontologies (optional)"),
      ).toBeInTheDocument(),
    );
  });

  it("starts the document-to-table bridge without a source selection", async () => {
    triggerInduction.mockResolvedValue({ job_id: "bridge-job" });
    await openInductionModal();
    const strategyTrigger = screen
      .getByText("Table to Ontology")
      .closest("button");
    expect(strategyTrigger).not.toBeNull();
    fireEvent.mouseDown(strategyTrigger!);
    const bridgeOption = await screen.findByRole("option", {
      name: /Bridge documents to tables/,
    });
    fireEvent.mouseUp(bridgeOption);
    fireEvent.click(bridgeOption);

    // The bridge reads no sources and no grounding: those fields go, the
    // explanation shows, and Start is enabled with nothing selected.
    await screen.findByText(
      /The bridge runs on this namespace's accepted ontology/,
    );
    expect(screen.queryByText("Data sources")).toBeNull();
    expect(screen.queryByText("Grounding ontologies (optional)")).toBeNull();
    const start = screen
      .getAllByText("Start induction")
      .map((el) => el.closest("button"))
      .at(-1);
    expect(isButtonDisabled(start)).toBe(false);

    fireEvent.click(start!);
    await waitFor(() => expect(triggerInduction).toHaveBeenCalledTimes(1));
    const [, namespace, body] = triggerInduction.mock.calls[0];
    expect(namespace).toBe("ns");
    expect(body).toEqual({
      datasource_ids: [],
      ontology_uri_prefix:
        "http://coa.amazon.com/namespace/ns/ontology/induced#",
      namespace: "ns",
      strategy: "bridge_to_tables",
    });
  });

  it("keeps Start disabled for table induction until a source is selected", async () => {
    await openInductionModal();
    const start = screen
      .getAllByText("Start induction")
      .map((el) => el.closest("button"))
      .at(-1);
    expect(isButtonDisabled(start)).toBe(true);
  });

  it("offers induced ontologies as selectable (pre-checked) grounding options alongside foundational", async () => {
    // Namespace has one accepted-induced and one loaded-foundational ontology,
    // both embedded. The backend grounds against EXACTLY the selected pool, so
    // BOTH are selectable in the dropdown; the induced one is pre-checked by
    // default (deselectable) so new runs converge with prior ones.
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ns/induced-a",
        uri: "http://ns/induced-a",
        title: "My Induced Ontology",
        ontologyType: "induced",
        embeddingCount: 12,
      }),
      record({
        ontologyId: "http://fibo/loaded",
        uri: "http://fibo/loaded",
        title: "FIBO Loaded",
        ontologyType: "foundational",
        embeddingCount: 9,
      }),
    ]);
    await openInductionModal();

    // Open the dropdown.
    // `findByText`, not `getByText`: openInductionModal() only awaits the
    // modal's "Strategy" field, while this trigger renders on a separate async
    // chain (the listOntologies fetch resolving). A synchronous query races
    // that chain and throws "unable to find element" under parallel-suite load.
    const groundingTrigger = (
      await screen.findByText("Pick loaded ontologies to ground against")
    ).closest("button");
    expect(groundingTrigger).not.toBeNull();
    fireEvent.mouseDown(groundingTrigger!);

    const foundationalOpt = await screen.findByRole("option", {
      name: /FIBO Loaded/,
    });
    const inducedOpt = await screen.findByRole("option", {
      name: /My Induced Ontology/,
    });
    expect(foundationalOpt).toBeInTheDocument();
    expect(inducedOpt).toBeInTheDocument();

    // The induced ontology is pre-selected by default; the foundational is not.
    // Cloudscape marks the selected option with aria-selected="true".
    expect(inducedOpt).toHaveAttribute("aria-selected", "true");
    expect(foundationalOpt).toHaveAttribute("aria-selected", "false");
  });

  it("surfaces not-ready ontologies as disabled with a per-row status label", async () => {
    // One ready, one still-embedding, one failed, and one legacy (no parseStatus
    // but embedded) ontology.
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ns/ready",
        uri: "http://ns/ready",
        title: "Ready Onto",
        ontologyType: "foundational",
        parseStatus: "ok",
        embeddingCount: 9,
      }),
      record({
        ontologyId: "http://ns/embedding",
        uri: "http://ns/embedding",
        title: "Embedding Onto",
        ontologyType: "foundational",
        parseStatus: "pending",
        embeddingCount: 0,
      }),
      record({
        ontologyId: "http://ns/failed",
        uri: "http://ns/failed",
        title: "Failed Onto",
        ontologyType: "foundational",
        parseStatus: "parse_error",
        embeddingCount: 0,
      }),
      record({
        ontologyId: "http://ns/legacy",
        uri: "http://ns/legacy",
        title: "Legacy Onto",
        ontologyType: "foundational",
        // Legacy row persisted before parseStatus existed: null parseStatus
        // but embeddings present ⇒ ready (matches ontologyIngestState()).
        parseStatus: null,
        embeddingCount: 7,
      }),
    ]);
    await openInductionModal();

    const groundingTrigger = (
      await screen.findByText("Pick loaded ontologies to ground against")
    ).closest("button");
    expect(groundingTrigger).not.toBeNull();
    fireEvent.mouseDown(groundingTrigger!);

    // Ready + legacy(embedded) rows are ENABLED (selectable).
    const readyOpt = await screen.findByRole("option", { name: /Ready Onto/ });
    const legacyOpt = await screen.findByRole("option", {
      name: /Legacy Onto/,
    });
    expect(readyOpt).toHaveAttribute("aria-disabled", "false");
    expect(legacyOpt).toHaveAttribute("aria-disabled", "false");

    // Still-embedding row is SHOWN but DISABLED with the embedding label.
    const embeddingOpt = await screen.findByRole("option", {
      name: /Embedding Onto/,
    });
    expect(embeddingOpt).toHaveAttribute("aria-disabled", "true");
    expect(embeddingOpt).toHaveTextContent("⏳ Embedding…");

    // Failed-ingest row is SHOWN but DISABLED with a label distinct from pending.
    const failedOpt = await screen.findByRole("option", {
      name: /Failed Onto/,
    });
    expect(failedOpt).toHaveAttribute("aria-disabled", "true");
    expect(failedOpt).toHaveTextContent("⚠️ Ingest failed");
  });
});

describe("Induction in-flight visibility + trigger lock", () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    listOntologies.mockResolvedValue([]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });
    listAllProposals.mockResolvedValue([]);
    // The page also reads the database sources: on its own, a test here needs it too.
    mockApiGet.mockResolvedValue({ items: [] });
  });

  function proposal(overrides: Record<string, unknown>) {
    return {
      proposal_id: "p1",
      job_id: "p1",
      namespace: "ns",
      ontology_id: "http://ex.org/namespace/ns/ontology/induced#",
      proposal_type: "induction",
      status: "inducing",
      created_at: "2026-07-10T00:00:00Z",
      updated_at: "2026-07-10T00:00:00Z",
      ...overrides,
    };
  }

  it("words proposal statuses for a sentence (inducing/failed/pending)", () => {
    // Tested on the helper: the live poll keeps the Tabs render from settling.
    // The list's indicators are tested with proposalStatusIndicator.
    expect(proposalStatusDisplay("inducing")).toEqual({ label: "Inducing…" });
    expect(proposalStatusDisplay("failed")).toEqual({ label: "failed" });
    expect(proposalStatusDisplay("embeddings_sync")).toEqual({
      label: "Syncing embeddings…",
    });
    expect(proposalStatusDisplay("accepted")).toEqual({ label: "accepted" });
    expect(proposalStatusDisplay("accept_failed")).toEqual({
      label: "accept failed",
    });
    expect(proposalStatusDisplay("pending")).toEqual({ label: "pending" });
  });

  it("locks the Start-induction button when a proposal is in flight (survives refresh via server state)", async () => {
    listAllProposals.mockResolvedValue([proposal({ status: "inducing" })]);
    renderPage();
    // The header Start-induction button is disabled purely from the server
    // proposal list (no in-session trigger needed) — this is the refresh-safe
    // lock. A disabled Cloudscape button carries aria-disabled="true".
    await waitFor(() => {
      const btn = screen.getByText("Start induction").closest("button");
      expect(btn).toHaveAttribute("aria-disabled", "true");
    });
  });

  it("keeps Start-induction enabled when there are no in-flight/pending proposals", async () => {
    listAllProposals.mockResolvedValue([proposal({ status: "accepted" })]);
    renderPage();
    await waitFor(() => {
      const btn = screen.getByText("Start induction").closest("button");
      expect(btn).not.toHaveAttribute("aria-disabled", "true");
    });
  });

  it.each([
    ["updated", "Proposal updated"],
    ["accepted", "Accepted"],
    ["cancelled", "Cancelled"],
    ["accept_failed", "Accept failed"],
  ])(
    "words a %s proposal's status as the proposal page does",
    async (status, label) => {
      listAllProposals.mockResolvedValue([proposal({ status })]);
      renderPage();
      expect(await screen.findByText(label)).toBeTruthy();
      expect(screen.queryByText(status)).toBeNull();
    },
  );

  it("also locks when a completed proposal is awaiting review (pending)", async () => {
    listAllProposals.mockResolvedValue([proposal({ status: "pending" })]);
    renderPage();
    await waitFor(() => {
      const btn = screen.getByText("Start induction").closest("button");
      expect(btn).toHaveAttribute("aria-disabled", "true");
    });
  });

  const REVIEW_ID = "74906220-1b2c-4d5e-8f90-123456789abc";
  const AWAITING_REVIEW =
    "Proposal 74906220 is awaiting review. Accept or cancel it before starting a new induction.";

  it.each(["pending", "updated", "accept_failed"])(
    "names a %s proposal in Start induction's reason, and links it from a notice",
    async (status) => {
      listAllProposals.mockResolvedValue([
        proposal({ status: "accepted" }),
        proposal({ proposal_id: REVIEW_ID, status }),
      ]);
      render(
        <MemoryRouter initialEntries={["/namespaces/ns/ontology"]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/ontology"
              element={<OntologyPage />}
            />
            <Route
              path="/namespaces/:namespaceId/ontology/proposals/:proposalId"
              element={<ProposalPage />}
            />
          </Routes>
        </MemoryRouter>,
      );
      const start = await screen.findByRole("button", {
        name: "Start induction",
      });
      await waitFor(() =>
        expect(start).toHaveAccessibleDescription(AWAITING_REVIEW),
      );
      expect(start).toHaveAttribute("aria-disabled", "true");
      // A disabled button's reason can't hold a link: the notice says the
      // same, with the proposal's id as a link to its page.
      const link = screen.getByRole("link", { name: "74906220" });
      expect(link.parentElement?.textContent).toBe(AWAITING_REVIEW);
      expect(link).toHaveAttribute(
        "href",
        `/namespaces/ns/ontology/proposals/${REVIEW_ID}`,
      );
      fireEvent.click(link);
      expect(
        await screen.findByText(`proposal page ${REVIEW_ID}`),
      ).toBeInTheDocument();
    },
  );

  it.each(["inducing", "accepting", "embeddings_sync"])(
    "keeps the general reason, and no notice, while a proposal is %s",
    async (status) => {
      listAllProposals.mockResolvedValue([
        proposal({ proposal_id: REVIEW_ID, status }),
      ]);
      renderPage();
      const start = await screen.findByRole("button", {
        name: "Start induction",
      });
      await waitFor(() =>
        expect(start).toHaveAccessibleDescription(
          "An induction is already in progress or a proposal is awaiting review. Finish reviewing it before starting a new one.",
        ),
      );
      expect(
        screen.queryByText(/is awaiting review\. Accept or cancel/),
      ).toBeNull();
      expect(screen.queryByRole("link", { name: "74906220" })).toBeNull();
    },
  );

  it("tells a role that only reads why it can't induce, without the notice", async () => {
    access.canManage = false;
    try {
      listAllProposals.mockResolvedValue([
        proposal({ proposal_id: REVIEW_ID, status: "pending" }),
      ]);
      renderPage();
      const start = await screen.findByRole("button", {
        name: "Start induction",
      });
      await waitFor(() => expect(listAllProposals).toHaveBeenCalled());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(start).toHaveAccessibleDescription(
        "Your role on this namespace does not allow this.",
      );
      expect(screen.queryByRole("link", { name: "74906220" })).toBeNull();
    } finally {
      access.canManage = true;
    }
  });
});

/** The proposal page, named by the id in its address. */
function ProposalPage() {
  const { pathname } = useLocation();
  return <p>proposal page {pathname.split("/").pop()}</p>;
}

describe("Ontology page — re-scanned-source warning", () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    listOntologies.mockResolvedValue([]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });
    listAllProposals.mockResolvedValue([]);
  });

  const WARNING = /A re-scanned source has an out-of-date induction/;
  const PENDING_WARNING = /A pending induction predates a re-scan/;

  // One APPROVED database source (src-1) whose scan history has an approved
  // re-scan (REVIEW row with isRescan) at `rescanAt`. Other fetches stay empty.
  function mockSourceRescannedAt(rescanAt: string) {
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DATABASE")) {
        return Promise.resolve({
          items: [{ sourceId: "src-1", name: "Orders DB", status: "APPROVED" }],
        });
      }
      if (path.includes("/sources/src-1/scan")) {
        return Promise.resolve({
          items: [
            {
              eventType: "REVIEW",
              isRescan: true,
              decision: "APPROVED",
              at: rescanAt,
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
  }

  function inductionProposal(
    sourceId: string,
    createdAt: string,
    status = "accepted",
  ) {
    return {
      proposal_id: `p-${status}-${createdAt}`,
      proposal_type: "induction",
      status,
      created_at: createdAt,
      metadata: { datasource_ids: [sourceId] },
    };
  }

  async function awaitScanFetched() {
    await waitFor(() =>
      expect(mockApiGet).toHaveBeenCalledWith(
        expect.stringContaining("/sources/src-1/scan"),
      ),
    );
    await waitFor(() => expect(listAllProposals).toHaveBeenCalled());
    // The banner state is set inside a Promise.all(...).then(...) that resolves
    // several microtasks after the scan fetch is issued (and listAllProposals is
    // also called by a separate effect, so the wait above does not sync this
    // chain). A macrotask boundary drains all pending microtasks, so after this
    // the staleness callback has run and re-rendered — otherwise a "does NOT
    // warn" assertion could run first and pass vacuously.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }

  it("warns when the source was re-scanned after its latest induction", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z"), // induction is older
    ]);
    renderPage();
    await screen.findByText(WARNING);
    // The banner names the stale source.
    await screen.findByText(/Orders DB/);
    // The advice: re-induce and check the merged result in the designer, or
    // start over by deleting the ontology in Explorer. A re-induction does
    // drop the mappings of dropped tables, and an induction cannot be
    // deleted on its own, so neither old claim is left.
    screen.getByText(
      /open the new proposal in the Ontology designer before you accept it/,
    );
    screen.getByText(/keeps its class but loses its mapping/);
    expect(screen.queryByText(/append-only/)).toBeNull();
    expect(screen.queryByText(/delete the affected induction/)).toBeNull();
    const startOver = screen
      .getByText(/To start over instead, open the induced ontology in Explorer/)
      .closest("p");
    expect(startOver).not.toBeNull();
    // The delete removes every class, this source's included.
    expect(startOver).toHaveTextContent(
      /That also removes the classes other sources accepted into it/,
    );
    expect(
      within(startOver as HTMLElement).getByRole("link", {
        name: "View in Explorer",
      }),
    ).toHaveAttribute("href", "/namespaces/ns/ontology/graph?tab=ontologies");
  });

  it("says in Japanese that an edited term gets a second label, not a longer one", () => {
    // The re-induction's label is added beside the edited one (rdfs:label is merged).
    expect(
      formatAppMessage(
        "ja",
        "Induce the source again and open the new proposal in the Ontology designer before you accept it. Accepting merges it onto the newest version: a table dropped at the source keeps its class but loses its mapping, an edited label gets the table or column name added next to it, and classes deleted or merged in the designer come back. In the designer, delete the classes of dropped tables and check what came back, then accept.",
      ),
    ).toContain(
      "ラベルを編集した用語には、テーブル名または列名のラベルがもう 1 つ追加され",
    );
  });

  it("pages the scan history until it finds the newest re-scan", async () => {
    // ListSourceScanJobs is paginated newest first: the re-scan can sit past a
    // first page of ordinary scan rows, or past an empty page with a token.
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DATABASE")) {
        return Promise.resolve({
          items: [{ sourceId: "src-1", name: "Orders DB", status: "APPROVED" }],
        });
      }
      if (path.endsWith("/sources/src-1/scan")) {
        return Promise.resolve({
          items: [{ eventType: "SCAN", at: "2026-07-01T00:00:00Z" }],
          nextToken: "a",
        });
      }
      if (path.endsWith("/sources/src-1/scan?nextToken=a")) {
        return Promise.resolve({ items: [], nextToken: "b" });
      }
      if (path.endsWith("/sources/src-1/scan?nextToken=b")) {
        return Promise.resolve({
          items: [
            {
              eventType: "REVIEW",
              isRescan: true,
              decision: "APPROVED",
              at: "2026-06-01T00:00:00Z",
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z"),
    ]);
    renderPage();
    await screen.findByText(WARNING);
    expect(mockApiGet).toHaveBeenCalledWith(
      expect.stringContaining("/sources/src-1/scan?nextToken=b"),
    );
  });

  it("lists every stale source when multiple were re-scanned after induction", async () => {
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DATABASE")) {
        return Promise.resolve({
          items: [
            { sourceId: "src-1", name: "Orders DB", status: "APPROVED" },
            { sourceId: "src-2", name: "Payments DB", status: "APPROVED" },
          ],
        });
      }
      if (
        path.includes("/sources/src-1/scan") ||
        path.includes("/sources/src-2/scan")
      ) {
        return Promise.resolve({
          items: [
            {
              eventType: "REVIEW",
              isRescan: true,
              decision: "APPROVED",
              at: "2026-06-01T00:00:00Z",
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z"), // both older
      inductionProposal("src-2", "2026-01-01T00:00:00Z"),
    ]);
    renderPage();
    // Both stale sources appear together, comma-joined, in one banner.
    await screen.findByText(/Orders DB, Payments DB/);
  });

  it("does NOT warn when the source was re-induced after the re-scan", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-06-02T00:00:00Z"), // induction is newer
    ]);
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(WARNING)).toBeNull();
  });

  it("does NOT warn when the re-scanned source has no induction", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([]); // nothing induced this source
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(WARNING)).toBeNull();
  });

  it("does NOT warn when the source has no resolved re-scan", async () => {
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DATABASE")) {
        return Promise.resolve({
          items: [{ sourceId: "src-1", name: "Orders DB", status: "APPROVED" }],
        });
      }
      if (path.includes("/sources/src-1/scan")) {
        return Promise.resolve({
          items: [
            { eventType: "SCAN" },
            { eventType: "REVIEW", isRescan: false },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z"),
    ]);
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(WARNING)).toBeNull();
  });

  it("warns (pending) when a PENDING induction predates the re-scan", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z", "pending"), // older
    ]);
    renderPage();
    await screen.findByText(PENDING_WARNING);
    // The banner names the source, and it is the pending message — not the
    // accepted-induction one.
    await screen.findByText(/Orders DB/);
    expect(screen.queryByText(WARNING)).toBeNull();
    // A new induction is refused while that proposal is pending, so the
    // advice is to cancel it first, not to run the induction again beside it.
    screen.getByText(
      /A new induction can't start while it is pending: cancel it on its page/,
    );
    expect(screen.queryByText(/Re-run the induction/)).toBeNull();
  });

  it("does NOT warn when a PENDING induction postdates the re-scan", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-06-02T00:00:00Z", "pending"), // newer
    ]);
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(PENDING_WARNING)).toBeNull();
    expect(screen.queryByText(WARNING)).toBeNull();
  });

  it("does NOT warn when a newer PENDING re-induction follows a stale accepted one", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z", "accepted"), // stale
      inductionProposal("src-1", "2026-06-02T00:00:00Z", "pending"), // fresh
    ]);
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(WARNING)).toBeNull();
    expect(screen.queryByText(PENDING_WARNING)).toBeNull();
  });

  // The warning's advice changes the re-induction in the Ontology designer
  // (updated); an accept can fail, or still run. None of them may bring the
  // warning back, which would ask for an induction the page cannot start.
  it.each(["updated", "accept_failed", "accepting"])(
    "does NOT warn while the re-induction after the re-scan is %s",
    async (status) => {
      mockSourceRescannedAt("2026-06-01T00:00:00Z");
      listAllProposals.mockResolvedValue([
        inductionProposal("src-1", "2026-01-01T00:00:00Z", "accepted"), // stale
        inductionProposal("src-1", "2026-06-02T00:00:00Z", status), // fresh
      ]);
      renderPage();
      await awaitScanFetched();
      expect(screen.queryByText(WARNING)).toBeNull();
      expect(screen.queryByText(PENDING_WARNING)).toBeNull();
    },
  );

  it("warns (pending) when an induction changed in the Ontology designer predates the re-scan", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z", "updated"), // older
    ]);
    renderPage();
    await screen.findByText(PENDING_WARNING);
    expect(screen.queryByText(WARNING)).toBeNull();
  });

  it("does NOT warn when the re-scan after the induction was rejected", async () => {
    // A rejected re-scan restores the source as it was. Only the approved one
    // before it counts, and the induction is newer than that one.
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DATABASE")) {
        return Promise.resolve({
          items: [{ sourceId: "src-1", name: "Orders DB", status: "APPROVED" }],
        });
      }
      if (path.includes("/sources/src-1/scan")) {
        return Promise.resolve({
          items: [
            {
              eventType: "REVIEW",
              isRescan: true,
              decision: "REJECTED",
              at: "2026-06-01T00:00:00Z",
            },
            {
              eventType: "REVIEW",
              isRescan: true,
              decision: "APPROVED",
              at: "2026-02-01T00:00:00Z",
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-03-01T00:00:00Z"),
    ]);
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(WARNING)).toBeNull();
    expect(screen.queryByText(PENDING_WARNING)).toBeNull();
  });

  it("does NOT warn when the only induction is for a different datasource", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    listAllProposals.mockResolvedValue([
      inductionProposal("other-src", "2026-01-01T00:00:00Z"), // not src-1
    ]);
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(WARNING)).toBeNull();
    expect(screen.queryByText(PENDING_WARNING)).toBeNull();
  });

  it("treats a numeric epoch-seconds re-scan time as stale vs an older induction", async () => {
    // Real scan histories deliver `at` as epoch SECONDS (a number), not ISO.
    const rescanEpochSeconds = Math.floor(
      Date.parse("2026-06-01T00:00:00Z") / 1000,
    );
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DATABASE")) {
        return Promise.resolve({
          items: [{ sourceId: "src-1", name: "Orders DB", status: "APPROVED" }],
        });
      }
      if (path.includes("/sources/src-1/scan")) {
        return Promise.resolve({
          items: [
            {
              eventType: "REVIEW",
              isRescan: true,
              decision: "APPROVED",
              at: rescanEpochSeconds,
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z"), // older than re-scan
    ]);
    renderPage();
    await screen.findByText(WARNING);
  });

  it("shows both banners when one source is accepted-stale and another pending-stale", async () => {
    mockApiGet.mockImplementation((url: unknown) => {
      const path = String(url);
      if (path.includes("sourceType=DATABASE")) {
        return Promise.resolve({
          items: [
            { sourceId: "src-1", name: "Orders DB", status: "APPROVED" },
            { sourceId: "src-2", name: "Payments DB", status: "APPROVED" },
          ],
        });
      }
      if (
        path.includes("/sources/src-1/scan") ||
        path.includes("/sources/src-2/scan")
      ) {
        return Promise.resolve({
          items: [
            {
              eventType: "REVIEW",
              isRescan: true,
              decision: "APPROVED",
              at: "2026-06-01T00:00:00Z",
            },
          ],
        });
      }
      return Promise.resolve({ items: [] });
    });
    listAllProposals.mockResolvedValue([
      inductionProposal("src-1", "2026-01-01T00:00:00Z", "accepted"),
      inductionProposal("src-2", "2026-01-01T00:00:00Z", "pending"),
    ]);
    renderPage();
    await screen.findByText(WARNING);
    await screen.findByText(PENDING_WARNING);
  });

  // The page reads every proposal page (listAllProposals), so nothing is capped:
  // the newest induction is found however many other proposals there are.
  function mockStoredProposals(stored: Array<Record<string, unknown>>) {
    listAllProposals.mockImplementation(
      (
        _client: unknown,
        _namespace: unknown,
        opts?: {
          type?: string;
          status?: string;
          source_type?: string;
        },
      ) => {
        let rows = stored;
        if (opts?.type)
          rows = rows.filter((p) => p.proposal_type === opts.type);
        if (opts?.status) rows = rows.filter((p) => p.status === opts.status);
        if (opts?.source_type === "STRUCTURED")
          // Rows written before source_type existed count as structured.
          rows = rows.filter(
            (p) =>
              p.source_type === undefined || p.source_type === "STRUCTURED",
          );
        else if (opts?.source_type)
          rows = rows.filter((p) => p.source_type === opts.source_type);
        return Promise.resolve(rows);
      },
    );
  }

  // 60 document (unstructured) inductions. They share the "induction" type,
  // and none can cover a database source.
  function documentInductions(createdAt: string) {
    return Array.from({ length: 60 }, (_, i) => ({
      proposal_id: `doc-${i}`,
      proposal_type: "induction",
      source_type: "UNSTRUCTURED",
      status: "accepted",
      created_at: createdAt,
      metadata: { datasource_ids: [`doc-src-${i}`] },
    }));
  }

  it("does NOT warn when the re-induction after the re-scan sits behind 60 other proposals", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    mockStoredProposals([
      inductionProposal("src-1", "2026-01-01T00:00:00Z"), // stale accepted
      ...documentInductions("2026-03-01T00:00:00Z"),
      inductionProposal("src-1", "2026-06-02T00:00:00Z"), // re-induced after re-scan
    ]);
    renderPage();
    await awaitScanFetched();
    expect(screen.queryByText(WARNING)).toBeNull();
    expect(screen.queryByText(PENDING_WARNING)).toBeNull();
  });

  it("warns when the only induction of a re-scanned source sits behind 60 other proposals", async () => {
    mockSourceRescannedAt("2026-06-01T00:00:00Z");
    mockStoredProposals([
      ...documentInductions("2026-03-01T00:00:00Z"),
      inductionProposal("src-1", "2026-01-01T00:00:00Z"), // older than re-scan
    ]);
    renderPage();
    await screen.findByText(WARNING);
    await screen.findByText(/Orders DB/);
  });
});

describe("Ontology page: tabs", () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    listOntologies.mockResolvedValue([]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });
    listAllProposals.mockResolvedValue([]);
    mockApiGet.mockResolvedValue({ items: [] });
  });

  it("offers Proposals, Versions and Reference ontologies", async () => {
    const view = within(renderPage().container);
    const tabs = (await view.findAllByRole("tab")).map((t) => t.textContent);
    expect(tabs).toEqual(["Proposals", "Versions", "Reference ontologies"]);
  });
});

describe("Ontology page: each tab has its own URL", () => {
  const NO_VERSIONS =
    "No versions yet. Accepting a proposal publishes version 1.";

  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    listOntologies.mockResolvedValue([]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });
    listAllProposals.mockResolvedValue([]);
    mockApiGet.mockResolvedValue({ items: [] });
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: null,
      latestDeployment: null,
    });
  });

  /**
   * Where the router is, and the browser's Back, which goes one entry back in
   * its history.
   */
  function Browser() {
    const { pathname, search } = useLocation();
    const navigate = useNavigate();
    return (
      <>
        <p data-testid="where">{pathname + search}</p>
        <button type="button" onClick={() => navigate(-1)}>
          Browser back
        </button>
      </>
    );
  }

  /**
   * The app layout's drawer toolbar: a button for each registered drawer,
   * named by the drawer's triggerButton.
   */
  function DrawerToolbar() {
    const { state } = useToolsPanel();
    return (
      <div role="toolbar" aria-label="Drawers">
        {state.drawers.map((d) => (
          <button
            key={d.id}
            type="button"
            aria-label={d.ariaLabels.triggerButton}
          />
        ))}
      </div>
    );
  }

  /** The page at the last of `entries`, with the others before it in the history. */
  function renderAt(...entries: string[]) {
    const view = within(
      render(
        <ToolsPanelProvider>
          <MemoryRouter
            initialEntries={entries}
            initialIndex={entries.length - 1}
          >
            <DrawerToolbar />
            <Routes>
              <Route
                path="/namespaces/:namespaceId/ontology"
                element={<OntologyPage />}
              />
              <Route path="*" element={<p>Another page</p>} />
            </Routes>
            <Browser />
          </MemoryRouter>
        </ToolsPanelProvider>,
      ).container,
    );
    return {
      ...view,
      where: () => view.getByTestId("where").textContent,
      selectedTab: () => view.getByRole("tab", { selected: true }).textContent,
      helpButtons: () =>
        within(view.getByRole("toolbar", { name: "Drawers" }))
          .queryAllByRole("button")
          .map((b) => b.getAttribute("aria-label")),
    };
  }

  /** Starts the document-to-table bridge, which needs no source selected. */
  async function startBridge(view: ReturnType<typeof renderAt>) {
    fireEvent.click(await view.findByText("Start induction"));
    const strategy = (await screen.findByText("Table to Ontology")).closest(
      "button",
    );
    fireEvent.mouseDown(strategy!);
    const bridge = await screen.findByRole("option", {
      name: /Bridge documents to tables/,
    });
    fireEvent.mouseUp(bridge);
    fireEvent.click(bridge);
    await screen.findByText(
      /The bridge runs on this namespace's accepted ontology/,
    );
    fireEvent.click(
      screen
        .getAllByText("Start induction")
        .map((el) => el.closest("button"))
        .at(-1)!,
    );
    await waitFor(() => expect(triggerInduction).toHaveBeenCalledTimes(1));
  }

  it.each([
    ["versions", "Versions", NO_VERSIONS],
    [
      "ontologies",
      "Reference ontologies",
      "Ontologies available for grounding. Load one from the catalog, or upload your own.",
    ],
  ])("opens ?tab=%s on its tab, %s", async (tab, label, shown) => {
    const view = renderAt(`/namespaces/ns/ontology?tab=${tab}`);
    expect(await view.findByText(shown)).toBeInTheDocument();
    expect(view.selectedTab()).toBe(label);
  });

  it.each(["", "?tab=", "?tab=history", "?tab=Versions"])(
    "opens Proposals for %j",
    async (search) => {
      const view = renderAt(`/namespaces/ns/ontology${search}`);
      await waitFor(() => expect(listAllProposals).toHaveBeenCalled());
      expect(view.selectedTab()).toBe("Proposals");
      expect(listOntologyVersions).not.toHaveBeenCalled();
    },
  );

  it("puts the tab chosen into the URL in place of the entry, and keeps the URL's other parameters", async () => {
    const view = renderAt(
      "/namespaces/ns/other-page",
      "/namespaces/ns/ontology?from=home",
    );
    fireEvent.click(await view.findByRole("tab", { name: "Versions" }));
    expect(await view.findByText(NO_VERSIONS)).toBeInTheDocument();
    expect(view.where()).toBe("/namespaces/ns/ontology?from=home&tab=versions");

    fireEvent.click(view.getByRole("tab", { name: "Reference ontologies" }));
    expect(
      await view.findByText(
        "Ontologies available for grounding. Load one from the catalog, or upload your own.",
      ),
    ).toBeInTheDocument();
    expect(view.where()).toBe(
      "/namespaces/ns/ontology?from=home&tab=ontologies",
    );

    // Back leaves the page: the tabs added nothing to the history.
    fireEvent.click(view.getByRole("button", { name: "Browser back" }));
    expect(await view.findByText("Another page")).toBeInTheDocument();
  });

  it("keeps only the shown tab's help in the drawers", async () => {
    const view = renderAt("/namespaces/ns/ontology?tab=versions");
    await view.findByText(NO_VERSIONS);
    expect(view.helpButtons()).toEqual(["Versions help"]);

    fireEvent.click(view.getByRole("tab", { name: "Reference ontologies" }));
    await waitFor(() =>
      expect(view.selectedTab()).toBe("Reference ontologies"),
    );
    expect(view.helpButtons()).toEqual([]);

    fireEvent.click(view.getByRole("tab", { name: "Versions" }));
    await view.findByText(NO_VERSIONS);
    expect(view.helpButtons()).toEqual(["Versions help"]);

    fireEvent.click(view.getByRole("tab", { name: "Proposals" }));
    await waitFor(() => expect(view.selectedTab()).toBe("Proposals"));
    expect(view.helpButtons()).toEqual([]);
  });

  it("leaves the URL alone once the page closed, when the induction it started answers", async () => {
    let answer: (job: { job_id: string }) => void = () => {};
    triggerInduction.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const view = renderAt("/namespaces/ns/ontology");
    await startBridge(view);
    // The user opens another page before the induction's start answers.
    fireEvent.click(view.getByRole("button", { name: "Open Explorer" }));
    expect(await view.findByText("Another page")).toBeInTheDocument();
    await act(async () => {
      answer({ job_id: "bridge-job" });
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(view.where()).toBe("/namespaces/ns/ontology/graph");
  });

  describe("when an induction ends without a proposal to open", () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      triggerInduction.mockResolvedValue({ job_id: "bridge-job" });
      // A bridge run that proposed nothing. The proposal list it leaves
      // behind is served only from then on.
      getInductionJob.mockImplementation(async () => {
        listAllProposals.mockResolvedValue([
          {
            proposal_id: "p-after",
            job_id: "p-after",
            namespace: "ns",
            ontology_id: "http://ex.org/namespace/ns/ontology/induced#",
            proposal_type: "induction",
            status: "rejected",
            created_at: "2026-07-10T00:00:00Z",
            updated_at: "2026-07-10T00:00:00Z",
          },
        ]);
        return { job_id: "bridge-job", status: "completed", bridge_report: {} };
      });
    });

    afterEach(() => {
      vi.useRealTimers();
      getInductionJob.mockReset();
    });

    /** Lets the induction poll find the run completed. */
    async function finishRun() {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
    }

    it("loads the proposals again on the Proposals tab", async () => {
      const view = renderAt("/namespaces/ns/ontology");
      await startBridge(view);
      await waitFor(() => expect(view.selectedTab()).toBe("Proposals"));
      expect(view.queryByText("p-after")).toBeNull();

      await finishRun();
      expect(await view.findByText("p-after")).toBeInTheDocument();
      expect(view.where()).toBe("/namespaces/ns/ontology?tab=proposals");
    });

    it("goes back to the Proposals tab from another tab", async () => {
      const view = renderAt("/namespaces/ns/ontology");
      await startBridge(view);
      fireEvent.click(view.getByRole("tab", { name: "Versions" }));
      await view.findByText(NO_VERSIONS);

      await finishRun();
      expect(await view.findByText("p-after")).toBeInTheDocument();
      expect(view.selectedTab()).toBe("Proposals");
      expect(view.where()).toBe("/namespaces/ns/ontology?tab=proposals");
    });
  });
});

describe("Proposals tab in Japanese", () => {
  const ja: AppTranslate = (m, v) => formatAppMessage("ja", m, v);
  const en: AppTranslate = (m, v) => formatAppMessage("en", m, v);
  const CREATED = "2026-07-10T00:00:00Z";

  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    listOntologies.mockResolvedValue([]);
    listFoundationalOntologies.mockResolvedValue({ items: [] });
    mockApiGet.mockResolvedValue({ items: [] });
  });

  it("words every proposal status from the catalogue", () => {
    for (const status of Object.values(ProposalStatus)) {
      // Japanese text, not the raw value, for each status the API defines.
      expect(proposalStatusText(status, ja)).toMatch(
        /[\u3040-\u30ff\u4e00-\u9fff]/,
      );
    }
    expect(proposalStatusText("cancelled", ja)).toBe("キャンセル済み");
    expect(proposalStatusText("cancelled", en)).toBe("cancelled");
    expect(proposalStatusText("accept_failed", en)).toBe("accept failed");
    // A status this console does not know yet is shown as it is.
    expect(proposalStatusText("archived", ja)).toBe("archived");
  });

  it("shows a cancelled proposal's status and creation date in Japanese", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    try {
      listAllProposals.mockResolvedValue([
        {
          proposal_id: "p1",
          job_id: "p1",
          namespace: "ns",
          ontology_id: "http://ex.org/namespace/ns/ontology/induced#",
          proposal_type: "induction",
          status: "cancelled",
          created_at: CREATED,
          updated_at: CREATED,
        },
      ]);
      const view = within(
        render(
          <LocaleProvider>
            <MemoryRouter initialEntries={["/namespaces/ns/ontology"]}>
              <Routes>
                <Route
                  path="/namespaces/:namespaceId/ontology"
                  element={<OntologyPage />}
                />
              </Routes>
            </MemoryRouter>
          </LocaleProvider>,
        ).container,
      );
      expect(await view.findByText("キャンセル済み")).toBeInTheDocument();
      // In the Cloudscape format, as the version pages write a time.
      expect(
        view.getByText(formatCloudscapeTimestamp(CREATED, "ja")),
      ).toBeInTheDocument();
      expect(
        view.queryByText(new Date(CREATED).toLocaleString("ja")),
      ).toBeNull();
    } finally {
      window.localStorage.removeItem("scl.locale");
    }
  });
});

describe("Induction page by role", () => {
  const DENIED = "Your role on this namespace does not allow this.";
  const CANNOT_CHANGE_REFERENCES =
    "Ontologies available for grounding. Your role on this namespace cannot load, upload or delete them.";

  /** The Induction page, built anew for each render so it can be rendered again. */
  const inductionPage = () => (
    <MemoryRouter initialEntries={["/namespaces/ns/ontology"]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/ontology"
          element={<OntologyPage />}
        />
      </Routes>
    </MemoryRouter>
  );

  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    access.canManage = true;
    listAllProposals.mockResolvedValue([]);
    mockApiGet.mockResolvedValue({ items: [] });
    // One uploaded ontology (Delete) and one curated one not loaded yet (Load).
    listOntologies.mockResolvedValue([
      record({
        ontologyId: "http://ex.org/mine",
        uri: "http://ex.org/mine",
        title: "My Uploaded Onto",
        ontologyType: "user_uploaded",
        parseStatus: "ok",
        embeddingCount: 10,
      }),
    ]);
    listFoundationalOntologies.mockResolvedValue({
      items: [
        {
          key: "fibo",
          uri: "http://ex.org/fibo",
          title: "FIBO",
          description: "",
          format: "turtle",
          domainTags: [],
        },
      ],
    });
  });

  afterEach(() => {
    access.canManage = true;
  });

  it("offers a role that only reads no induction, and says why", async () => {
    access.canManage = false;
    const view = within(renderPage().container);
    const start = await view.findByRole("button", { name: "Start induction" });
    expect(start).toHaveAttribute("aria-disabled", "true");
    expect(start).toHaveAccessibleDescription(DENIED);
    fireEvent.click(start);
    expect(screen.queryByText("Strategy")).toBeNull();
    // Reading stays offered.
    expect(view.getByRole("button", { name: "Open Explorer" })).toBeEnabled();
  });

  it("turns off the induction dialog's Start induction too, when the role is known only after it opened", async () => {
    // The grants load after the page: until then every action is offered.
    const { rerender } = render(inductionPage());
    fireEvent.click(await screen.findByText("Start induction"));
    await screen.findByText("Strategy");
    access.canManage = false;
    rerender(inductionPage());
    const dialog = screen.getByRole("dialog");
    const start = within(dialog).getByRole("button", {
      name: "Start induction",
    });
    expect(start).toHaveAttribute("aria-disabled", "true");
    expect(start).toHaveAccessibleDescription(DENIED);
  });

  it("offers a role that only reads no upload, load or delete of a reference ontology, and says why", async () => {
    access.canManage = false;
    const view = await renderReferenceOntologiesTab();
    await view.findByText("My Uploaded Onto");
    expect(view.getByText(CANNOT_CHANGE_REFERENCES)).toBeInTheDocument();
    const upload = view.getByRole("button", {
      name: "Upload your own ontology",
    });
    expect(upload).toHaveAttribute("aria-disabled", "true");
    expect(upload).toHaveAccessibleDescription(DENIED);
    // Inline links take no reason of their own: the table header gives it.
    await waitFor(() => {
      expect(view.getByRole("button", { name: "Load" })).toBeDisabled();
      expect(view.getByRole("button", { name: "Delete" })).toBeDisabled();
    });
    fireEvent.click(view.getByRole("button", { name: "Load" }));
    fireEvent.click(view.getByRole("button", { name: "Delete" }));
    expect(loadFoundationalOntology).not.toHaveBeenCalled();
    expect(screen.queryByPlaceholderText("delete")).toBeNull();
  });

  it("offers induction and every reference ontology change to a role that can change the ontology", async () => {
    const view = await renderReferenceOntologiesTab();
    await view.findByText("My Uploaded Onto");
    expect(view.queryByText(CANNOT_CHANGE_REFERENCES)).toBeNull();
    expect(
      view.getByText(
        "Ontologies available for grounding. Load one from the catalog, or upload your own.",
      ),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(view.getByRole("button", { name: "Load" })).toBeEnabled();
      expect(view.getByRole("button", { name: "Delete" })).toBeEnabled();
    });
    for (const name of ["Upload your own ontology", "Start induction"]) {
      expect(view.getByRole("button", { name })).not.toHaveAttribute(
        "aria-disabled",
        "true",
      );
    }
  });
});
