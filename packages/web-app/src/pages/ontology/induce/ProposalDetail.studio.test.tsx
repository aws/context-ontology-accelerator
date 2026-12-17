// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
  type RenderOptions,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProposalDetailPage } from "./ProposalDetail";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import type { Proposal } from "../../../services/ontology-engine";
import type { StudioAcceptPreview } from "../../../services/studio";
import { conflictMessage } from "../studio/studio-helpers";

// The proposal page once the Ontology designer owns the draft.

// The graph is a stub with one button that selects class B, as a click on its node does.
vi.mock("@components/graph/OntologyGraphFlow", () => ({
  OntologyGraphFlow: (p: {
    onNodeSelect?: (d: { id: string } | null) => void;
  }) => (
    <button onClick={() => p.onNodeSelect?.({ id: "http://e/B" })}>
      select B
    </button>
  ),
}));

// The caller's role: true for one that can change the ontology (a data steward).
const access = vi.hoisted(() => ({ canManage: true }));
vi.mock("@api-hooks/use-can-manage-ontology", () => ({
  useCanManageOntology: () => access.canManage,
}));

const api = { get: vi.fn(), post: vi.fn() } as unknown as ApiClient;
vi.mock("@components/ApiClientProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@components/ApiClientProvider")>()),
  useApiClient: () => api,
}));
vi.mock("@components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({ current: undefined }),
}));

const acceptProposal = vi.fn();
const getProposal = vi.fn();
const listOntologyVersions = vi.fn();
const repairProposalDatatypes = vi.fn();
const validateProposal = vi.fn();
const getProposalValidationJob = vi.fn();
vi.mock("../../../services/ontology-engine", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../../../services/ontology-engine")
  >()),
  acceptProposal: (...a: unknown[]) => acceptProposal(...a),
  getProposal: (...a: unknown[]) => getProposal(...a),
  listOntologyVersions: (...a: unknown[]) => listOntologyVersions(...a),
  repairProposalDatatypes: (...a: unknown[]) => repairProposalDatatypes(...a),
  validateProposal: (...a: unknown[]) => validateProposal(...a),
  getProposalValidationJob: (...a: unknown[]) => getProposalValidationJob(...a),
}));
const openStudioDraft = vi.fn();
const getStudioAcceptPreview = vi.fn();
vi.mock("../../../services/studio", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../services/studio")>()),
  openStudioDraft: (...a: unknown[]) => openStudioDraft(...a),
  getStudioAcceptPreview: (...a: unknown[]) => getStudioAcceptPreview(...a),
}));

const TURTLE =
  "@prefix ex: <http://e/> . @prefix owl: <http://www.w3.org/2002/07/owl#> . ex:A a owl:Class .";
// One block per entity, as the inducer writes it: the entities panel lists these.
const CLASS_TURTLE = `@prefix ex: <http://e/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .

ex:A a owl:Class .`;
// Class B carries a suggestion, which the class card offers to confirm.
const SUGGESTED =
  "@prefix ex: <http://e/> . @prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix coa: <http://coa.amazon.com/vocab/coa#> . ex:A a owl:Class . ex:B a owl:Class ; coa:suggestedSubClassOf ex:A .";
const R2RML =
  "@prefix rr: <http://www.w3.org/ns/r2rml#> . <#M> a rr:TriplesMap .";
const XSD = "http://www.w3.org/2001/XMLSchema#";
const BAD_DATATYPE = [{ found: `${XSD}datetime`, canonical: `${XSD}dateTime` }];

function proposal(overrides: Partial<Proposal> = {}): Proposal {
  return {
    proposal_id: "p-1",
    job_id: "j-1",
    namespace: "ns",
    ontology_id: "ont",
    proposal_type: "induced",
    status: "updated",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ontology_turtle: TURTLE,
    r2rml_turtle: "",
    ...overrides,
  };
}

function studioAt(
  revision: number,
  classes = 12,
): NonNullable<Proposal["studio"]> {
  return {
    base_version: 2,
    revision,
    // The draft's counts: the whole next version, not only the proposal's terms.
    counts: {
      classes,
      objectProperties: 9,
      datatypeProperties: 30,
      triplesMaps: 6,
    },
    opened_at: "2026-10-19T00:00:00Z",
    opened_by: "alice",
  };
}

const IN_STUDIO = proposal({ studio: studioAt(3) });
/** What the page says when another tab's or user's accept took the draft first. */
const ACCEPTED_FIRST =
  "This draft was accepted first in another tab or by someone else, so this accept did not run. The page shows that accept's result when it ends.";

const CUSTOMER = "http://e/o#Customer";
const NO_CHANGES = { added: [], removed: [], changed: [] };

/** The accept preview of a draft that deletes Customer, which a governed metric uses. */
function acceptPreview(
  overrides: Partial<StudioAcceptPreview> = {},
): StudioAcceptPreview {
  return {
    revision: 3,
    baseVersion: 2,
    headVersion: 2,
    rebaseRequired: false,
    diff: {
      classes: { ...NO_CHANGES, removed: [CUSTOMER] },
      objectProperties: NO_CHANGES,
      datatypeProperties: NO_CHANGES,
    },
    renamed: [
      {
        fromIri: "http://e/o#Order",
        toIri: "http://e/o#Sale",
        kind: "renamed",
      },
    ],
    breakingMetrics: [
      { metricId: "m1", name: "Customers", missingClassIri: CUSTOMER },
    ],
    breakingMetricsError: null,
    ...overrides,
  };
}

function preview(changes: typeof BAD_DATATYPE | [] = []) {
  return {
    proposal_id: "p-1",
    repaired_count: changes.length,
    changes,
    dry_run: true,
  };
}

/** A finished validation that found one malformed datatype, with its Repair button. */
const VALIDATED = {
  job_id: "v-1",
  proposal_id: "p-1",
  status: "completed" as const,
  created_at: "2026-10-19T00:00:00Z",
  report: {
    job_id: "v-1",
    proposal_id: "p-1",
    passed: false,
    tiers_run: ["tier1_blocking"],
    created_at: "2026-10-19T00:00:00Z",
    findings: [
      {
        validator: "datatypes",
        tier: "tier1_blocking",
        severity: "error" as const,
        code: "MALFORMED_DATATYPE_TOKENS",
        message: "A datatype is spelled in a non-standard way",
        details: {
          offenders: [
            {
              subject: "http://e/amount",
              predicate: "http://www.w3.org/2000/01/rdf-schema#range",
              ...BAD_DATATYPE[0],
            },
          ],
        },
      },
    ],
  },
};

function apiError(status: number, code: string, message: string, extra = {}) {
  return new ApiError(status, code, message, {
    detail: { code, message, ...extra },
  });
}

function renderPage(wrapper?: RenderOptions["wrapper"]) {
  return render(
    <MemoryRouter initialEntries={["/namespaces/ns/proposals/p-1"]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/proposals/:proposalId"
          element={<ProposalDetailPage />}
        />
        <Route
          path="/namespaces/:namespaceId/ontology/proposals/:proposalId/designer"
          element={<div>studio page</div>}
        />
        <Route
          path="/namespaces/:namespaceId/ontology/versions/:version"
          element={<div>version page</div>}
        />
      </Routes>
    </MemoryRouter>,
    { wrapper },
  );
}

/** The alert that says `text`, in its header or its message. */
async function alertSaying(text: string | RegExp): Promise<HTMLElement> {
  const message = await screen.findByText(text);
  const group = message.closest('[role="group"]');
  if (!group?.parentElement) throw new Error(`no alert says ${text}`);
  return group.parentElement;
}

function tick(ms = 2000) {
  return act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

/**
 * The button whose label starts with `text`. Cloudscape appends a disabled reason to the
 * button's own text, and "Save changes" is also bolded in the unsaved-edits notice.
 */
function buttonLabelled(text: string): HTMLButtonElement {
  const button = screen
    .getAllByRole("button")
    .find((b) => b.textContent?.startsWith(text));
  if (!button) throw new Error(`no button labelled ${text}`);
  return button as HTMLButtonElement;
}

function isDisabled(button: HTMLElement): boolean {
  return (
    (button as HTMLButtonElement).disabled ||
    button.getAttribute("aria-disabled") === "true"
  );
}

/** Opens the header's Actions menu; resolves its item named `name`. */
async function actionsItem(name: string): Promise<HTMLElement> {
  fireEvent.click(screen.getByRole("button", { name: "Actions" }));
  return screen.findByRole("menuitem", { name });
}

/** Validate from the Actions menu, then repair what it found. */
async function applyRepairFromValidation() {
  await screen.findByText("Proposed classes");
  fireEvent.click(await actionsItem("Validate"));
  await tick();
  fireEvent.click(
    await screen.findByRole("button", { name: "Repair 1 datatype issue" }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Apply repair" }));
}

async function clickAccept() {
  fireEvent.click(
    await screen.findByRole("button", { name: "Accept proposal" }),
  );
}

/** The accept dialog of `revision`, once its preview is on screen. */
async function dialogFor(revision: number): Promise<HTMLElement> {
  const dialog = await screen.findByRole("dialog", { name: /^Publish as / });
  await within(dialog).findByText(`Draft revision ${revision}`);
  return dialog;
}

async function confirmInDialog(revision: number) {
  const dialog = await dialogFor(revision);
  fireEvent.click(
    within(dialog).getByRole("button", { name: /^Accept and publish/ }),
  );
}

/** Accept in the dialog of a proposal the page takes for one not open in the designer. */
async function confirmAcceptProposal() {
  const dialog = await screen.findByRole("dialog", {
    name: "Accept proposal",
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
}

describe("ProposalDetail with the Ontology designer", () => {
  beforeEach(() => {
    // The accept poll sleeps between reads: fake timers keep it from outliving a test.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.resetAllMocks();
    access.canManage = true;
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: 1,
      latestDeployment: null,
    });
    acceptProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "accepting",
    });
    repairProposalDatatypes.mockResolvedValue(preview());
    getStudioAcceptPreview.mockResolvedValue(acceptPreview());
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  describe("the lockout", () => {
    it("says the proposal is being edited in the designer and what the page shows, without the draft's revision", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      renderPage();
      const notice = await alertSaying("Editing in Ontology designer");
      expect(
        within(notice).getByText(
          "This proposal is being edited in the Ontology designer. The page below shows it before those edits.",
        ),
      ).toBeVisible();
      // Its action continues there; nothing in its sentence is a link, and the
      // draft's revision and class count are the designer's to show.
      expect(within(notice).queryByRole("link")).toBeNull();
      expect(notice.textContent).not.toMatch(/revision|12 classes/);
    });

    it.each(["the notice's", "the header's"])(
      "continues in the designer from %s button without opening a draft",
      async (where) => {
        getProposal.mockResolvedValue(IN_STUDIO);
        renderPage();
        const notice = await alertSaying("Editing in Ontology designer");
        const inNotice = within(notice).getByRole("button", {
          name: "Continue in Ontology designer",
        });
        const buttons = screen.getAllByRole("button", {
          name: "Continue in Ontology designer",
        });
        // The header's comes first; the notice's is its action.
        expect(buttons).toHaveLength(2);
        expect(buttons[1]).toBe(inNotice);
        fireEvent.click(where === "the notice's" ? inNotice : buttons[0]);
        expect(await screen.findByText("studio page")).toBeInTheDocument();
        expect(openStudioDraft).not.toHaveBeenCalled();
      },
    );

    it("writes the Japanese notice and its action", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      try {
        getProposal.mockResolvedValue(IN_STUDIO);
        renderPage(LocaleProvider);
        const notice = await alertSaying("オントロジーデザイナーで編集中");
        expect(
          within(notice).getByText(
            "この提案はオントロジーデザイナーで編集中です。以下には、それらの編集を行う前の内容が表示されます。",
          ),
        ).toBeVisible();
        expect(
          within(notice).getByRole("button", {
            name: "オントロジーデザイナーで続ける",
          }),
        ).toBeInTheDocument();
      } finally {
        window.localStorage.clear();
        document.documentElement.lang = "";
      }
    });

    it("leads an accepted designer proposal's notice with the version it published, and opens that version", async () => {
      getProposal.mockResolvedValue(
        proposal({
          status: "accepted",
          published_version: 4,
          studio: studioAt(3),
        }),
      );
      renderPage();
      const note = await alertSaying(
        "Published as v4 from the Ontology designer",
      );
      expect(
        within(note).getByText(
          "This page shows the proposal before its designer edits. The published ontology is v4. Open v4 to see what was published and what changed.",
        ),
      ).toBeVisible();
      // The draft's revision is of no use here.
      expect(note.textContent).not.toMatch(/revision/i);
      expect(screen.queryByText("Editing in Ontology designer")).toBeNull();
      fireEvent.click(within(note).getByRole("button", { name: "View v4" }));
      expect(await screen.findByText("version page")).toBeInTheDocument();
    });

    it("does not lead a proposal accepted without the designer with a designer notice", async () => {
      getProposal.mockResolvedValue(
        proposal({ status: "accepted", published_version: 4 }),
      );
      renderPage();
      await screen.findByText("Proposed classes");
      expect(screen.queryByText(/from the Ontology designer/)).toBeNull();
      expect(screen.queryByRole("button", { name: "View v4" })).toBeNull();
    });

    it("locks every edit control, also against edits made before the page learned of the draft", async () => {
      // Unsaved edits made while the proposal was not open in the designer. The 3 s poll
      // of an accept in flight then brings the row the designer owns (the edits stay in
      // the form).
      getProposal
        .mockResolvedValueOnce(
          proposal({
            status: "accepting",
            ontology_turtle: CLASS_TURTLE,
            r2rml_turtle: R2RML,
          }),
        )
        .mockResolvedValue(
          proposal({
            status: "accept_failed",
            ontology_turtle: CLASS_TURTLE,
            r2rml_turtle: R2RML,
            studio: studioAt(3),
          }),
        );
      renderPage();
      expect(await screen.findByText("Proposed classes")).toBeInTheDocument();

      // R2RML and Turtle editors, both left open with a change in them.
      const [r2rmlEdit, turtleEdit] = screen.getAllByRole("button", {
        name: "Edit",
      });
      fireEvent.click(r2rmlEdit);
      fireEvent.change(screen.getByLabelText("R2RML Turtle"), {
        target: { value: `${R2RML} # edited` },
      });
      fireEvent.click(turtleEdit);
      fireEvent.change(screen.getByLabelText("Ontology Turtle"), {
        target: { value: `${CLASS_TURTLE}\n# edited` },
      });
      // The entity editor, open on class A.
      fireEvent.click(screen.getByRole("row", { name: /ex:A/ }));
      fireEvent.click(screen.getByRole("button", { name: "Edit selected" }));

      // The form is dirty and every editor is live: the locks below are not vacuous.
      // Saving waits for the accept to end (the engine refuses it until then).
      expect(screen.getByText(/Unsaved edits\./)).toBeInTheDocument();
      expect(isDisabled(buttonLabelled("Save changes"))).toBe(true);
      expect(buttonLabelled("Save changes")).toHaveAccessibleDescription(
        "This action is unavailable for the current status.",
      );
      expect(
        (screen.getByLabelText("R2RML Turtle") as HTMLTextAreaElement).disabled,
      ).toBe(false);
      expect(
        (screen.getByLabelText("Ontology Turtle") as HTMLTextAreaElement)
          .disabled,
      ).toBe(false);
      const applies = screen.getAllByRole("button", { name: "Apply" });
      expect(applies).toHaveLength(2);
      expect(applies.map(isDisabled)).toEqual([false, false]);
      expect(
        (screen.getByLabelText(/^Edit Turtle for/) as HTMLTextAreaElement)
          .disabled,
      ).toBe(false);

      await tick(3000);
      expect(
        await screen.findByText("Editing in Ontology designer"),
      ).toBeInTheDocument();

      // Save is locked, so the notice must not send the user to it.
      expect(screen.queryByText(/Unsaved edits\./)).toBeNull();
      expect(
        screen.getByText(/These edits cannot be saved: this proposal is open/),
      ).toBeInTheDocument();
      // The accept has ended, and the designer owns the draft now.
      const save = await actionsItem("Save changes");
      expect(save).toHaveAttribute("aria-disabled", "true");
      expect(save).not.toHaveAccessibleDescription();
      fireEvent.keyDown(save, { key: "Escape", keyCode: 27 });
      // The edits are lost to nothing by continuing in the designer: no unsaved-edits guard there.
      expect(isDisabled(buttonLabelled("Continue in Ontology designer"))).toBe(
        false,
      );
      expect(
        (screen.getByLabelText("R2RML Turtle") as HTMLTextAreaElement).disabled,
      ).toBe(true);
      expect(
        (screen.getByLabelText("Ontology Turtle") as HTMLTextAreaElement)
          .disabled,
      ).toBe(true);
      expect(
        screen.getAllByRole("button", { name: "Apply" }).map(isDisabled),
      ).toEqual([true, true]);
      expect(
        (screen.getByLabelText(/^Edit Turtle for/) as HTMLTextAreaElement)
          .disabled,
      ).toBe(true);
      // The toggles (R2RML, Turtle, the entity editor) are gone.
      expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
      expect(screen.queryByRole("button", { name: "View" })).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Edit selected" }),
      ).toBeNull();
    });

    it("offers the class suggestions to confirm only while the draft is not in the designer", async () => {
      getProposal.mockResolvedValue(proposal({ ontology_turtle: SUGGESTED }));
      const { unmount } = renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "select B" }));
      expect(await screen.findByText("Suggested inheritance")).toBeVisible();
      unmount();

      getProposal.mockResolvedValue(
        proposal({ ontology_turtle: SUGGESTED, studio: studioAt(3) }),
      );
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "select B" }));
      // The card is there (it names the class) and offers nothing to change.
      expect(await screen.findByText("http://e/B")).toBeVisible();
      expect(screen.queryByText("Suggested inheritance")).toBeNull();
    });
  });

  describe("Open in Ontology designer", () => {
    it("opens a reviewable proposal in the designer", async () => {
      getProposal.mockResolvedValue(proposal());
      openStudioDraft.mockResolvedValue({ revision: 0 });
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", {
          name: "Open in Ontology designer",
        }),
      );
      await waitFor(() =>
        expect(openStudioDraft).toHaveBeenCalledWith(api, "ns", "p-1"),
      );
      expect(await screen.findByText("studio page")).toBeInTheDocument();
      expect(screen.queryByText("Editing in Ontology designer")).toBeNull();
    });

    it("says why the draft could not be opened when the failure is not an Error", async () => {
      getProposal.mockResolvedValue(proposal());
      openStudioDraft.mockRejectedValue("The engine is unreachable");
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", {
          name: "Open in Ontology designer",
        }),
      );
      expect(
        await screen.findByText("The engine is unreachable"),
      ).toBeInTheDocument();
    });

    it.each(["pending", "updated", "accept_failed"])(
      "is enabled for a %s proposal",
      async (status) => {
        getProposal.mockResolvedValue(proposal({ status }));
        renderPage();
        await screen.findByText("Proposed classes");
        expect(isDisabled(buttonLabelled("Open in Ontology designer"))).toBe(
          false,
        );
      },
    );

    it.each(["accepting", "embeddings_sync", "accepted", "rejected"])(
      "is not offered for a %s proposal that was not opened, which can no longer be edited",
      async (status) => {
        getProposal.mockResolvedValue(proposal({ status }));
        renderPage();
        await screen.findByText("Proposed classes");
        for (const name of [
          "Open in Ontology designer",
          "Continue in Ontology designer",
          "View in Ontology designer",
        ])
          expect(screen.queryByRole("button", { name })).toBeNull();
        expect(screen.getByRole("button", { name: "Actions" })).toBeTruthy();
      },
    );

    it("is disabled, with the reason, while the form has unsaved edits", async () => {
      getProposal.mockResolvedValue(
        proposal({ ontology_turtle: CLASS_TURTLE }),
      );
      renderPage();
      await screen.findByText("Proposed classes");
      expect(isDisabled(buttonLabelled("Open in Ontology designer"))).toBe(
        false,
      );
      // An applied Turtle edit makes the form dirty.
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      fireEvent.change(screen.getByLabelText("Ontology Turtle"), {
        target: { value: `${CLASS_TURTLE}\n# edited` },
      });
      fireEvent.click(screen.getByRole("button", { name: "Apply" }));
      expect(isDisabled(buttonLabelled("Save changes"))).toBe(false);
      // Opening, and accepting, would both leave the edits out.
      for (const name of ["Open in Ontology designer", "Accept proposal"]) {
        expect(isDisabled(buttonLabelled(name))).toBe(true);
        expect(buttonLabelled(name)).toHaveAccessibleDescription(
          "Save or discard your edits first",
        );
      }
      fireEvent.click(buttonLabelled("Open in Ontology designer"));
      fireEvent.click(buttonLabelled("Accept proposal"));
      expect(openStudioDraft).not.toHaveBeenCalled();
      expect(repairProposalDatatypes).not.toHaveBeenCalled();
    });

    it.each([
      "accepting",
      "embeddings_sync",
      "accepted",
      "rejected",
      "cancelled",
    ])(
      "drops the editing notice and only views the draft for a %s proposal whose draft is open",
      async (status) => {
        getProposal.mockResolvedValue(
          proposal({ status, studio: studioAt(3) }),
        );
        renderPage();
        await screen.findByText("Proposed classes");
        // The draft can't be edited, so nothing offers to continue editing it.
        expect(screen.queryByText("Editing in Ontology designer")).toBeNull();
        expect(
          screen.queryByRole("button", {
            name: "Continue in Ontology designer",
          }),
        ).toBeNull();
        const view = buttonLabelled("View in Ontology designer");
        expect(isDisabled(view)).toBe(false);
        fireEvent.click(view);
        expect(await screen.findByText("studio page")).toBeInTheDocument();
        expect(openStudioDraft).not.toHaveBeenCalled();
      },
    );
  });

  describe("accept", () => {
    it("checks the datatypes of the draft, shows what it publishes, then accepts the revision it shows", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      renderPage();
      await clickAccept();
      const dialog = await dialogFor(3);
      // The review: what the draft removes and renames, and the metrics it breaks.
      expect(within(dialog).getByText("Classes removed (1)")).toBeVisible();
      expect(within(dialog).getByText("Order renamed to Sale")).toBeVisible();
      expect(
        within(dialog).getByText("Governed metrics this version breaks"),
      ).toBeVisible();
      expect(
        within(dialog).getByText(/Customers \(uses Customer\)/),
      ).toBeVisible();
      expect(getStudioAcceptPreview).toHaveBeenCalledWith(api, "ns", "p-1");
      // Nothing is published before the user confirms.
      expect(acceptProposal).not.toHaveBeenCalled();
      fireEvent.click(
        within(dialog).getByRole("button", { name: /^Accept and publish/ }),
      );
      await waitFor(() =>
        expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
          deploy: true,
          expectedRevision: 3,
        }),
      );
      // The engine answers the datatype preview from the draft, so the check is the usual one.
      expect(repairProposalDatatypes).toHaveBeenCalledTimes(1);
      expect(repairProposalDatatypes).toHaveBeenCalledWith(api, "ns", "p-1", {
        dryRun: true,
      });
    });

    it("accepts nothing when the dialog is dismissed", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      renderPage();
      await clickAccept();
      const dialog = await dialogFor(3);
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", { name: /^Publish as / }),
        ).toBeNull(),
      );
      expect(acceptProposal).not.toHaveBeenCalled();
    });

    it("starts the dialog checked, then from the choice confirmed last on the page", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      acceptProposal.mockRejectedValueOnce(new Error("boom"));
      renderPage();
      // The page itself asks nothing: the dialog does.
      await screen.findByText("Editing in Ontology designer");
      expect(
        screen.queryByRole("checkbox", { name: "Deploy immediately" }),
      ).toBeNull();
      await clickAccept();
      let dialog = await dialogFor(3);
      const checkbox = within(dialog).getByRole("checkbox", {
        name: "Deploy immediately",
      });
      expect(checkbox).toBeChecked();
      // It says what the choice means, as the proposal page's own dialogs do,
      // with a link to the Versions tab. Read as text: its accessible
      // description here reads a space after the link, which a browser does not.
      const description = document.getElementById(
        checkbox.getAttribute("aria-describedby") ?? "",
      );
      expect(description?.textContent).toBe(
        "Deploys the new version as soon as it is published, so it becomes the served ontology. Clear this to deploy it later from Ontology › Induction › Versions.",
      );
      expect(
        within(description!).getByRole("link", {
          name: "Ontology › Induction › Versions",
        }),
      ).toHaveAttribute("href", "/namespaces/ns/ontology?tab=versions");
      fireEvent.click(checkbox);
      fireEvent.click(
        within(dialog).getByRole("button", { name: /^Accept and publish/ }),
      );
      expect(await screen.findByText("boom")).toBeInTheDocument();

      await clickAccept();
      dialog = await dialogFor(3);
      expect(
        within(dialog).getByRole("checkbox", { name: "Deploy immediately" }),
      ).not.toBeChecked();
      fireEvent.click(
        within(dialog).getByRole("button", { name: /^Accept and publish/ }),
      );
      await waitFor(() => expect(acceptProposal).toHaveBeenCalledTimes(2));
      expect(acceptProposal).toHaveBeenLastCalledWith(api, "ns", "p-1", {
        deploy: false,
        expectedRevision: 3,
      });
    });

    it("accepts with the choice made in the dialog", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      renderPage();
      await clickAccept();
      const dialog = await dialogFor(3);
      fireEvent.click(
        within(dialog).getByRole("checkbox", { name: "Deploy immediately" }),
      );
      fireEvent.click(
        within(dialog).getByRole("button", { name: /^Accept and publish/ }),
      );
      await waitFor(() =>
        expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
          deploy: false,
          expectedRevision: 3,
        }),
      );
    });

    it("reviews the shown revision even if the datatype warning is accepted anyway", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      repairProposalDatatypes.mockResolvedValue(preview(BAD_DATATYPE));
      renderPage();
      await clickAccept();
      fireEvent.click(
        await screen.findByRole("button", { name: "Accept anyway" }),
      );
      expect(acceptProposal).not.toHaveBeenCalled();
      await confirmInDialog(3);
      await waitFor(() =>
        expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
          deploy: true,
          expectedRevision: 3,
        }),
      );
      expect(repairProposalDatatypes).toHaveBeenCalledTimes(1);
    });

    it("repairs the draft at the revision shown, reviews the revision the repair wrote, then accepts it", async () => {
      // The reload after the repair may still show revision 3: the dialog and the accept
      // use the revision the repair returned.
      getProposal.mockResolvedValue(IN_STUDIO);
      getStudioAcceptPreview.mockResolvedValue(acceptPreview({ revision: 4 }));
      repairProposalDatatypes
        .mockResolvedValueOnce(preview(BAD_DATATYPE))
        .mockResolvedValueOnce({
          ...preview(BAD_DATATYPE),
          dry_run: false,
          revision: 4,
        });
      renderPage();
      await clickAccept();
      fireEvent.click(
        await screen.findByRole("button", { name: "Repair & accept" }),
      );
      // The dialog is for the revision the repair wrote, and nothing is accepted yet.
      await dialogFor(4);
      expect(getStudioAcceptPreview).toHaveBeenCalledTimes(1);
      expect(repairProposalDatatypes).toHaveBeenNthCalledWith(
        2,
        api,
        "ns",
        "p-1",
        { expectedRevision: 3 },
      );
      expect(acceptProposal).not.toHaveBeenCalled();
      await confirmInDialog(4);
      await waitFor(() =>
        expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
          deploy: true,
          expectedRevision: 4,
        }),
      );
    });

    it("blocks the accept and links to the designer when the preview finds a newer version", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      getStudioAcceptPreview.mockResolvedValue(
        acceptPreview({ rebaseRequired: true, headVersion: 4 }),
      );
      renderPage();
      await clickAccept();
      const dialog = await dialogFor(3);
      expect(
        within(dialog).getByText("Update to the latest version first"),
      ).toBeVisible();
      expect(
        isDisabled(
          within(dialog).getByRole("button", { name: /^Accept and publish/ }),
        ),
      ).toBe(true);
      expect(acceptProposal).not.toHaveBeenCalled();
      fireEvent.click(
        within(dialog).getByRole("link", {
          name: "Open the Ontology designer to update it.",
        }),
      );
      expect(await screen.findByText("studio page")).toBeInTheDocument();
    });

    it("reviews the newer revision when the preview is of one", async () => {
      getProposal
        .mockResolvedValueOnce(IN_STUDIO)
        .mockResolvedValue(proposal({ studio: studioAt(5) }));
      getStudioAcceptPreview.mockResolvedValue(acceptPreview({ revision: 5 }));
      renderPage();
      await clickAccept();
      // The dialog opens for revision 3, learns of 5 from its preview and follows it.
      await confirmInDialog(5);
      await waitFor(() =>
        expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
          deploy: true,
          expectedRevision: 5,
        }),
      );
      expect(getProposal).toHaveBeenCalledTimes(2);
    });

    it("reloads the draft when another change landed first", async () => {
      getProposal
        .mockResolvedValueOnce(IN_STUDIO)
        .mockResolvedValue(proposal({ studio: studioAt(5) }));
      getStudioAcceptPreview
        .mockResolvedValueOnce(acceptPreview())
        .mockResolvedValue(acceptPreview({ revision: 5 }));
      acceptProposal.mockRejectedValueOnce(
        apiError(409, "DraftConflict", "moved", { revision: 5 }),
      );
      renderPage();
      await clickAccept();
      await confirmInDialog(3);
      expect(await screen.findByText(conflictMessage())).toBeInTheDocument();
      // The page reloaded the draft, and the next accept reviews and sends its revision.
      await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(2));
      await clickAccept();
      await confirmInDialog(5);
      await waitFor(() => expect(acceptProposal).toHaveBeenCalledTimes(2));
      expect(acceptProposal).toHaveBeenLastCalledWith(api, "ns", "p-1", {
        deploy: true,
        expectedRevision: 5,
      });
      expect(screen.queryByText(ACCEPTED_FIRST)).toBeNull();
    });

    it.each([
      [
        "a draft conflict at the revision it sent",
        apiError(
          409,
          "DraftConflict",
          "Another change was applied first; the draft is now at revision 3.",
          { revision: 3 },
        ),
      ],
      [
        "a proposal no longer editable",
        apiError(
          409,
          "ProposalNotEditable",
          "The proposal is accepting; its draft can no longer change",
          { status: "accepting" },
        ),
      ],
      [
        "an accept already running",
        new ApiError(
          409,
          "UNKNOWN_ERROR",
          "Accept already in progress for this proposal",
          { detail: "Accept already in progress for this proposal" },
        ),
      ],
    ])(
      "says another accept took the draft first after %s, follows it, and shows no failure once it ends",
      async (_, error) => {
        getProposal
          .mockResolvedValueOnce(IN_STUDIO)
          .mockResolvedValue(
            proposal({ status: "accepting", studio: studioAt(3) }),
          );
        acceptProposal.mockRejectedValueOnce(error);
        renderPage();
        await clickAccept();
        await confirmInDialog(3);
        expect(await screen.findByText(ACCEPTED_FIRST)).toBeInTheDocument();
        // The page follows that accept as one it found running.
        expect(screen.getByText("Accepting proposal…")).toBeInTheDocument();
        expect(screen.queryByText("Failed")).toBeNull();
        expect(screen.queryByText(conflictMessage())).toBeNull();
        expect(
          screen.queryByText(
            /its draft can no longer change|Accept already in progress/,
          ),
        ).toBeNull();

        getProposal.mockResolvedValue(
          proposal({
            status: "accepted",
            published_version: 4,
            studio: studioAt(3),
          }),
        );
        await tick(3100);
        expect(
          await screen.findByText("Published as v4 from the Ontology designer"),
        ).toBeInTheDocument();
        expect(screen.queryByText("Accepting proposal…")).toBeNull();
        expect(screen.queryByText("Failed")).toBeNull();
        expect(screen.queryByText(conflictMessage())).toBeNull();
        expect(acceptProposal).toHaveBeenCalledTimes(1);
      },
    );

    it("shows why the accept was refused when no other accept took the draft", async () => {
      // A cancel landed first.
      getProposal
        .mockResolvedValueOnce(IN_STUDIO)
        .mockResolvedValue(
          proposal({ status: "cancelled", studio: studioAt(3) }),
        );
      acceptProposal.mockRejectedValueOnce(
        apiError(
          409,
          "ProposalNotEditable",
          "The proposal is cancelled; its draft can no longer change",
          { status: "cancelled" },
        ),
      );
      renderPage();
      await clickAccept();
      await confirmInDialog(3);
      const failed = await alertSaying("Failed");
      expect(
        within(failed).getByText(
          "The proposal is cancelled; its draft can no longer change",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(ACCEPTED_FIRST)).toBeNull();
      await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(2));
    });

    it("sends the user to the designer to rebase when a newer version was published", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      acceptProposal.mockRejectedValueOnce(
        apiError(
          409,
          "RebaseRequired",
          "The draft was built on v1, but the newest version is v2; update it to the latest version first.",
          { baseVersion: 1, headVersion: 2 },
        ),
      );
      renderPage();
      await clickAccept();
      await confirmInDialog(3);
      const rebase = await alertSaying("Update to the latest version first");
      expect(getProposal).toHaveBeenCalledTimes(1);
      fireEvent.click(
        within(rebase).getByRole("link", { name: "Ontology designer" }),
      );
      expect(await screen.findByText("studio page")).toBeInTheDocument();
    });

    it("reloads a page that did not know the proposal is open in the designer", async () => {
      getProposal
        .mockResolvedValueOnce(proposal())
        .mockResolvedValue(IN_STUDIO);
      acceptProposal.mockRejectedValueOnce(
        apiError(
          422,
          "ExpectedRevisionRequired",
          "This proposal is open in the Ontology designer; accept it with the expectedRevision you reviewed.",
        ),
      );
      renderPage();
      await clickAccept();
      await confirmAcceptProposal();
      expect(
        await screen.findByText(
          "This proposal is open in the Ontology designer. The page was reloaded; review the draft and accept again.",
        ),
      ).toBeInTheDocument();
      expect(
        await screen.findByText("Editing in Ontology designer"),
      ).toBeInTheDocument();
    });

    describe("on a page opened before another tab accepted the proposal", () => {
      const ACCEPTED_ELSEWHERE = proposal({
        status: "accepted",
        published_version: 4,
        studio: studioAt(5),
      });

      /** The reloaded page shows the proposal accepted, and no failure: that accept ran first. */
      async function expectShownAccepted() {
        expect(
          await screen.findByText("Published as v4 from the Ontology designer"),
        ).toBeInTheDocument();
        expect(screen.getByText(ACCEPTED_FIRST)).toBeInTheDocument();
        await tick();
        expect(buttonLabelled("Accept proposal")).toHaveAccessibleDescription(
          "This proposal was accepted as v4.",
        );
        expect(screen.queryByText("Failed")).toBeNull();
        expect(screen.queryByText(/accept again|try again/)).toBeNull();
        expect(acceptProposal).toHaveBeenCalledTimes(1);
      }

      it("shows it accepted when it did not know the draft was open", async () => {
        getProposal
          .mockResolvedValueOnce(proposal())
          .mockResolvedValue(ACCEPTED_ELSEWHERE);
        acceptProposal.mockRejectedValueOnce(
          apiError(
            422,
            "ExpectedRevisionRequired",
            "This proposal is open in the Ontology designer; accept it with the expectedRevision you reviewed.",
          ),
        );
        renderPage();
        await clickAccept();
        await confirmAcceptProposal();
        await expectShownAccepted();
      });

      it("shows it accepted when it reviewed an earlier revision", async () => {
        getProposal
          .mockResolvedValueOnce(IN_STUDIO)
          .mockResolvedValue(ACCEPTED_ELSEWHERE);
        acceptProposal.mockRejectedValueOnce(
          apiError(409, "DraftConflict", "moved", { revision: 5 }),
        );
        renderPage();
        await clickAccept();
        await confirmInDialog(3);
        await expectShownAccepted();
      });
    });

    it("reloads the draft when the repair finds another change landed first", async () => {
      getProposal
        .mockResolvedValueOnce(IN_STUDIO)
        .mockResolvedValue(proposal({ studio: studioAt(5) }));
      repairProposalDatatypes
        .mockResolvedValueOnce(preview(BAD_DATATYPE))
        .mockRejectedValueOnce(
          apiError(409, "DraftConflict", "moved", { revision: 5 }),
        );
      renderPage();
      await clickAccept();
      fireEvent.click(
        await screen.findByRole("button", { name: "Repair & accept" }),
      );
      expect(await screen.findByText(conflictMessage())).toBeInTheDocument();
      // The page reloaded the draft.
      await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(2));
      expect(acceptProposal).not.toHaveBeenCalled();
    });

    it("repairs the draft from the validation panel at the revision shown", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      validateProposal.mockResolvedValue(VALIDATED);
      getProposalValidationJob.mockResolvedValue(VALIDATED);
      repairProposalDatatypes.mockResolvedValue({
        ...preview(BAD_DATATYPE),
        dry_run: false,
        revision: 4,
      });
      renderPage();
      await applyRepairFromValidation();
      await waitFor(() =>
        expect(repairProposalDatatypes).toHaveBeenCalledWith(api, "ns", "p-1", {
          expectedRevision: 3,
        }),
      );
    });

    it("answers a refused Validate (429) with the retry prompt and no validation alert left behind", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      validateProposal.mockRejectedValue(new ApiError(429, "Busy", "busy"));
      renderPage();
      await screen.findByText("Proposed classes");
      fireEvent.click(await actionsItem("Validate"));
      await tick();
      expect(await screen.findByText("Validation not started")).toBeTruthy();
      expect(screen.queryByText(/Validation pending/)).toBeNull();
      expect(screen.queryByText(/Validation failed/)).toBeNull();
    });

    it("reloads the draft when the validation panel's repair finds another change landed first", async () => {
      getProposal
        .mockResolvedValueOnce(IN_STUDIO)
        .mockResolvedValue(proposal({ studio: studioAt(5) }));
      validateProposal.mockResolvedValue(VALIDATED);
      getProposalValidationJob.mockResolvedValue(VALIDATED);
      repairProposalDatatypes.mockRejectedValue(
        apiError(409, "DraftConflict", "moved", { revision: 5 }),
      );
      renderPage();
      await applyRepairFromValidation();
      expect(
        await screen.findByText("Datatype repair failed: moved"),
      ).toBeInTheDocument();
      // The page reloaded the draft.
      await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(2));
    });

    it("points to the designer when the publish found a newer version", async () => {
      getProposal.mockResolvedValueOnce(IN_STUDIO).mockResolvedValue(
        proposal({
          status: "accept_failed",
          studio: studioAt(3),
          accept_error:
            "The designer draft was built on v2, but the newest version is v3; update the draft to the latest version in the Ontology designer and accept again.",
          accept_progress: {
            step: "publish",
            state: "failed",
            code: "RebaseRequired",
          },
        }),
      );
      renderPage();
      await clickAccept();
      await confirmInDialog(3);
      await tick();
      const rebase = await alertSaying("Update to the latest version first");
      expect(
        within(rebase).getByRole("link", { name: "Ontology designer" }),
      ).toBeInTheDocument();
    });

    it("writes the Japanese alert to update to the latest version as one sentence around the link", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      try {
        getProposal.mockResolvedValue(
          proposal({
            status: "accept_failed",
            studio: studioAt(3),
            accept_progress: {
              step: "publish",
              state: "failed",
              code: "RebaseRequired",
            },
          }),
        );
        renderPage(LocaleProvider);
        const rebase =
          await alertSaying("先に最新バージョンに更新してください");
        const link = within(rebase).getByRole("link", {
          name: "オントロジーデザイナー",
        });
        // The link is katakana, so no space separates it from its particle.
        expect(link.parentElement?.textContent).toBe(
          "このドラフトの作成後に新しいオントロジーバージョンが公開されました。オントロジーデザイナーでドラフトを最新バージョンに更新し、結果を確認してから再度承認してください。",
        );
      } finally {
        window.localStorage.clear();
        document.documentElement.lang = "";
      }
    });

    it("reads the failure code only while the accept is failed", async () => {
      // After a rebase the row keeps the old code until the next accept.
      getProposal.mockResolvedValue(
        proposal({
          status: "updated",
          studio: studioAt(4),
          accept_progress: {
            step: "publish",
            state: "failed",
            code: "RebaseRequired",
          },
        }),
      );
      renderPage();
      await screen.findByText("Editing in Ontology designer");
      expect(
        screen.queryByText("Update to the latest version first"),
      ).toBeNull();
    });

    it("keeps the accept of a proposal that was never opened in the designer as it was", async () => {
      getProposal.mockResolvedValueOnce(proposal({ status: "pending" }));
      getProposal.mockResolvedValue(
        proposal({ status: "accepted", published_version: 3 }),
      );
      repairProposalDatatypes
        .mockResolvedValueOnce(preview(BAD_DATATYPE))
        .mockResolvedValueOnce({ ...preview(BAD_DATATYPE), dry_run: false });
      renderPage();
      await clickAccept();
      fireEvent.click(
        await screen.findByRole("button", { name: "Repair & accept" }),
      );
      await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
      expect(repairProposalDatatypes).toHaveBeenNthCalledWith(
        2,
        api,
        "ns",
        "p-1",
      );
      expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
        deploy: true,
      });
      expect(screen.queryByText("Editing in Ontology designer")).toBeNull();
      expect(screen.queryByRole("dialog", { name: /^Publish as / })).toBeNull();
      expect(getStudioAcceptPreview).not.toHaveBeenCalled();
    });

    it("accepts a proposal that was never opened in the designer without the designer dialog", async () => {
      getProposal.mockResolvedValueOnce(proposal({ status: "pending" }));
      getProposal.mockResolvedValue(
        proposal({ status: "accepted", published_version: 3 }),
      );
      renderPage();
      await clickAccept();
      expect(acceptProposal).not.toHaveBeenCalled();
      await confirmAcceptProposal();
      await waitFor(() =>
        expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
          deploy: true,
        }),
      );
      expect(screen.queryByRole("dialog", { name: /^Publish as / })).toBeNull();
      expect(getStudioAcceptPreview).not.toHaveBeenCalled();
    });

    it("closes the datatype dialog of a proposal not in the designer when its repair fails", async () => {
      getProposal.mockResolvedValue(proposal({ status: "pending" }));
      repairProposalDatatypes
        .mockResolvedValueOnce(preview(BAD_DATATYPE))
        .mockRejectedValueOnce(new Error("boom"));
      renderPage();
      await clickAccept();
      fireEvent.click(
        await screen.findByRole("button", { name: "Repair & accept" }),
      );
      expect(
        await screen.findByText("Datatype repair failed: boom"),
      ).toBeInTheDocument();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(acceptProposal).not.toHaveBeenCalled();
    });

    it("asks Deploy immediately of a designer draft in its accept dialog, not the datatype dialog", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      repairProposalDatatypes.mockResolvedValue(preview(BAD_DATATYPE));
      renderPage();
      await clickAccept();
      const datatypes = await screen.findByRole("dialog", {
        name: "Accept with unrepaired datatype issues?",
      });
      expect(
        within(datatypes).queryByRole("checkbox", {
          name: "Deploy immediately",
        }),
      ).toBeNull();
      fireEvent.click(
        within(datatypes).getByRole("button", { name: "Accept anyway" }),
      );
      const dialog = await dialogFor(3);
      expect(
        within(dialog).getByRole("checkbox", { name: "Deploy immediately" }),
      ).toBeChecked();
    });

    it("keeps the datatype dialog of a designer draft open, ignoring Escape, while Repair & accept runs", async () => {
      getProposal.mockResolvedValue(IN_STUDIO);
      getStudioAcceptPreview.mockResolvedValue(acceptPreview({ revision: 4 }));
      let finishRepair!: (v: unknown) => void;
      repairProposalDatatypes
        .mockResolvedValueOnce(preview(BAD_DATATYPE))
        .mockReturnValueOnce(
          new Promise((resolve) => {
            finishRepair = resolve;
          }),
        );
      renderPage();
      await clickAccept();
      const datatypes = await screen.findByRole("dialog", {
        name: "Accept with unrepaired datatype issues?",
      });
      fireEvent.click(
        within(datatypes).getByRole("button", { name: "Repair & accept" }),
      );
      await waitFor(() =>
        expect(repairProposalDatatypes).toHaveBeenCalledTimes(2),
      );
      fireEvent.keyDown(
        within(datatypes).getByRole("button", { name: "Accept anyway" }),
        { key: "Escape", keyCode: 27 },
      );
      expect(
        screen.getByRole("dialog", {
          name: "Accept with unrepaired datatype issues?",
        }),
      ).toBeInTheDocument();

      await act(async () => {
        finishRepair({ ...preview(BAD_DATATYPE), dry_run: false, revision: 4 });
      });
      // The repair ended: the designer's dialog reviews the revision it wrote.
      await dialogFor(4);
      expect(
        screen.queryByRole("dialog", {
          name: "Accept with unrepaired datatype issues?",
        }),
      ).toBeNull();
      expect(acceptProposal).not.toHaveBeenCalled();
    });
  });

  describe("by role", () => {
    const READ_ONLY =
      "Your role on this namespace can read this proposal, but not change, validate, cancel or accept it.";
    const DENIED = "Your role on this namespace does not allow this.";

    it("offers a role that only reads no change, and says why", async () => {
      access.canManage = false;
      getProposal.mockResolvedValue(proposal({ status: "pending" }));
      renderPage();
      expect(await screen.findByText(READ_ONLY)).toBeInTheDocument();
      // The Turtle source is shown, not offered for editing.
      expect(screen.getByText("Ontology Source (Turtle)")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
      // Validating, saving and cancelling are in the Actions menu.
      for (const button of [
        buttonLabelled("Accept proposal"),
        ...["Actions", "Open in Ontology designer"].map((name) =>
          screen.getByRole("button", { name }),
        ),
      ]) {
        expect(isDisabled(button)).toBe(true);
        expect(button).toHaveAccessibleDescription(DENIED);
      }
      fireEvent.click(screen.getByRole("button", { name: "Actions" }));
      expect(screen.queryByRole("menu")).toBeNull();
      fireEvent.click(
        screen.getByRole("button", { name: "Open in Ontology designer" }),
      );
      expect(openStudioDraft).not.toHaveBeenCalled();
      expect(api.post).not.toHaveBeenCalled();
      expect(screen.queryByText("Could not load proposal")).toBeNull();
    });

    it("still lets a role that only reads view an open designer draft, which it can't edit", async () => {
      access.canManage = false;
      getProposal.mockResolvedValue(IN_STUDIO);
      renderPage();
      // The notice's action and the header's button both only view the draft.
      const notice = await alertSaying("Editing in Ontology designer");
      const views = screen.getAllByRole("button", {
        name: "View in Ontology designer",
      });
      expect(views).toHaveLength(2);
      expect(within(notice).getByRole("button")).toBe(views[1]);
      expect(
        screen.queryByRole("button", { name: "Continue in Ontology designer" }),
      ).toBeNull();
      expect(isDisabled(views[0])).toBe(false);
      expect(isDisabled(buttonLabelled("Accept proposal"))).toBe(true);
      fireEvent.click(views[0]);
      expect(await screen.findByText("studio page")).toBeInTheDocument();
    });

    it("offers a role that can change the ontology every action", async () => {
      getProposal.mockResolvedValue(proposal({ status: "pending" }));
      renderPage();
      await screen.findByText("Proposed classes");
      expect(screen.queryByText(READ_ONLY)).toBeNull();
      expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
      for (const name of [
        "Actions",
        "Open in Ontology designer",
        "Accept proposal",
      ]) {
        expect(isDisabled(screen.getByRole("button", { name }))).toBe(false);
      }
      // Save changes waits for an edit; the other two are on.
      expect(await actionsItem("Validate")).not.toHaveAttribute(
        "aria-disabled",
      );
      expect(
        screen.getByRole("menuitem", { name: "Cancel proposal" }),
      ).not.toHaveAttribute("aria-disabled");
      expect(
        screen.getByRole("menuitem", { name: "Save changes" }),
      ).toHaveAttribute("aria-disabled", "true");
    });
  });
});
