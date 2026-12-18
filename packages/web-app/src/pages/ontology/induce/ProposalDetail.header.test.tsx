// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useEffect, type ReactNode } from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProposalDetailPage } from "./ProposalDetail";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import { formatCloudscapeDate } from "@utils/timestamps";
import {
  APP_HELP_DRAWER_ID,
  INFO_ICON,
  shownDrawers,
  ToolsPanelProvider,
  useToolsPanel,
} from "@components/ToolsPanelProvider";
import type {
  Proposal,
  ProposalValidationJob,
} from "../../../services/ontology-engine";

// The proposal page's header: Refresh, the designer button, the Actions menu
// (Validate, Save changes, Cancel proposal) and Accept proposal, with the
// alerts under it that act on the same things, and the page's help.

vi.mock("@components/graph/OntologyGraphFlow", () => ({
  OntologyGraphFlow: () => null,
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

const getProposal = vi.fn();
const cancelProposal = vi.fn();
const validateProposal = vi.fn();
const getProposalValidationJob = vi.fn();
const repairProposalDatatypes = vi.fn();
const listOntologyVersions = vi.fn();
const getProposalUploadUrls = vi.fn();
const putToPresignedUrl = vi.fn();
const updateProposal = vi.fn();
vi.mock("../../../services/ontology-engine", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../../../services/ontology-engine")
  >()),
  getProposal: (...a: unknown[]) => getProposal(...a),
  cancelProposal: (...a: unknown[]) => cancelProposal(...a),
  validateProposal: (...a: unknown[]) => validateProposal(...a),
  getProposalValidationJob: (...a: unknown[]) => getProposalValidationJob(...a),
  repairProposalDatatypes: (...a: unknown[]) => repairProposalDatatypes(...a),
  listOntologyVersions: (...a: unknown[]) => listOntologyVersions(...a),
  getProposalUploadUrls: (...a: unknown[]) => getProposalUploadUrls(...a),
  putToPresignedUrl: (...a: unknown[]) => putToPresignedUrl(...a),
  updateProposal: (...a: unknown[]) => updateProposal(...a),
}));

// One block per entity, as the inducer writes it: the entities panel lists the class.
const TURTLE = `@prefix ex: <http://e/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .

ex:A a owl:Class .`;
const R2RML =
  "@prefix rr: <http://www.w3.org/ns/r2rml#> . <#M> a rr:TriplesMap .";

function proposal(overrides: Partial<Proposal> = {}): Proposal {
  return {
    proposal_id: "p-1",
    job_id: "j-1",
    namespace: "ns",
    ontology_id: "ont",
    proposal_type: "induced",
    status: "pending",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    metadata: { label: "Orders induction" },
    ontology_turtle: TURTLE,
    r2rml_turtle: "",
    ...overrides,
  };
}

const IN_DESIGNER = proposal({
  studio: {
    base_version: 2,
    revision: 3,
    opened_at: "2026-10-19T00:00:00Z",
    opened_by: "alice",
  },
});

const DENIED = "Your role on this namespace does not allow this.";
const STATUS_REASON = "This action is unavailable for the current status.";

/** Past this many renders the shell drops the page, which ends a render loop. */
const RENDER_LIMIT = 200;
let shellRenders = 0;

/**
 * The app shell as App.tsx has it: it registers the app-wide help, it reads
 * the drawers, so every change of them renders the page again, and it shows
 * the open drawer. It offers the drawers App.tsx offers (shownDrawers), each
 * with a toolbar button, as the app layout's toolbar renders it: an icon,
 * named by its triggerButton alone.
 */
function Shell({ children }: { children: ReactNode }) {
  const { state, openDrawer, closeDrawer, registerDrawer, unregisterDrawer } =
    useToolsPanel();
  useEffect(() => {
    registerDrawer({
      id: APP_HELP_DRAWER_ID,
      content: <p>Playground help</p>,
      trigger: { iconSvg: INFO_ICON },
      ariaLabels: { drawerName: "Info", triggerButton: "App help" },
    });
    return () => unregisterDrawer(APP_HELP_DRAWER_ID);
  }, [registerDrawer, unregisterDrawer]);
  shellRenders += 1;
  if (shellRenders > RENDER_LIMIT) return <p>render loop</p>;
  const tools = shownDrawers(state);
  const drawer = tools.drawers.find((d) => d.id === tools.activeDrawerId);
  return (
    <>
      <div role="toolbar" aria-label="Drawers">
        {tools.drawers.map((d) => (
          <button
            key={d.id}
            type="button"
            aria-label={d.ariaLabels.triggerButton}
            onClick={() =>
              tools.activeDrawerId === d.id ? closeDrawer() : openDrawer(d.id)
            }
          />
        ))}
      </div>
      {children}
      {drawer && (
        <aside aria-label={drawer.ariaLabels.drawerName}>
          {drawer.content}
        </aside>
      )}
    </>
  );
}

function renderPage() {
  shellRenders = 0;
  const app = (page = true) => (
    <MemoryRouter initialEntries={["/namespaces/ns/proposals/p-1"]}>
      <ToolsPanelProvider>
        <Shell>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/proposals/:proposalId"
              element={page && <ProposalDetailPage />}
            />
            <Route
              path="/namespaces/:namespaceId/ontology"
              element={<p>induction page</p>}
            />
          </Routes>
        </Shell>
      </ToolsPanelProvider>
    </MemoryRouter>
  );
  const view = render(app());
  // Another page is shown instead.
  return { ...view, leavePage: () => view.rerender(app(false)) };
}

function tick(ms = 2000) {
  return act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function isDisabled(element: HTMLElement): boolean {
  return (
    (element as HTMLButtonElement).disabled ||
    element.getAttribute("aria-disabled") === "true"
  );
}

/** The button whose label starts with `text` (Cloudscape appends a disabled reason). */
function buttonLabelled(text: string): HTMLElement {
  const button = screen
    .getAllByRole("button")
    .find((b) => b.textContent?.startsWith(text));
  if (!button) throw new Error(`no button labelled ${text}`);
  return button;
}

function actionsButton(): HTMLElement {
  return screen.getByRole("button", { name: "Actions" });
}

/**
 * The page's Info links that open its help, in the order of the page: the
 * title's, then the Summary's.
 */
function proposalInfoLinks(): HTMLElement[] {
  return screen.getAllByRole("button", { name: "About proposals" });
}

/** The help drawer, as the shell shows it while it is open. */
function helpDrawer(): HTMLElement {
  return screen.getByRole("complementary", { name: "Proposal help" });
}

/** Opens the Actions menu; resolves its items in order. */
async function openActions(): Promise<HTMLElement[]> {
  fireEvent.click(actionsButton());
  const menu = await screen.findByRole("menu");
  return within(menu).getAllByRole("menuitem");
}

async function actionsItem(name: string): Promise<HTMLElement> {
  fireEvent.click(actionsButton());
  return screen.findByRole("menuitem", { name });
}

/** Opens the cancel dialog from the Actions menu. */
async function openCancelDialog(): Promise<HTMLElement> {
  fireEvent.click(await actionsItem("Cancel proposal"));
  return screen.findByRole("dialog", {
    name: 'Cancel proposal "Orders induction"?',
  });
}

/** The alert that says `text`, with its action (beside its message group). */
async function alertSaying(text: string | RegExp): Promise<HTMLElement> {
  const message = await screen.findByText(text);
  const group = message.closest('[role="group"]');
  if (!group?.parentElement) throw new Error(`no alert says ${text}`);
  return group.parentElement;
}

/** Makes the form dirty with an applied Turtle edit. */
function editTurtle() {
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.change(screen.getByLabelText("Ontology Turtle"), {
    target: { value: `${TURTLE}\n# edited` },
  });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
}

function validationJob(
  overrides: Partial<ProposalValidationJob> = {},
): ProposalValidationJob {
  return {
    job_id: "v-1",
    proposal_id: "p-1",
    status: "pending",
    created_at: "2026-10-19T00:00:00Z",
    ...overrides,
  };
}

const PASSED = validationJob({
  status: "completed",
  report: {
    job_id: "v-1",
    proposal_id: "p-1",
    passed: true,
    findings: [],
    tiers_run: ["tier1_blocking"],
    created_at: "2026-10-19T00:00:00Z",
  },
});

describe("ProposalDetail header", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.resetAllMocks();
    access.canManage = true;
    getProposal.mockResolvedValue(proposal());
    cancelProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "cancelled",
    });
    repairProposalDatatypes.mockResolvedValue({
      repaired_count: 0,
      changes: [],
    });
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: null,
      latestDeployment: null,
    });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("titles the page with the proposal's kind, id and the day it was made", async () => {
    renderPage();
    expect(
      await screen.findByRole("heading", {
        level: 1,
        // The day as the viewer's clock has it.
        name: `Orders induction · p-1 · ${formatCloudscapeDate("2026-01-01T00:00:00Z", "en")}`,
      }),
    ).toBeTruthy();
  });

  describe("the actions", () => {
    it("are Refresh, the designer button, Actions and Accept proposal, in that order", async () => {
      renderPage();
      const accept = await screen.findByRole("button", {
        name: "Accept proposal",
      });
      const order = [
        ...["Refresh", "Open in Ontology designer", "Actions"].map((name) =>
          screen.getByRole("button", { name }),
        ),
        accept,
      ];
      for (let i = 1; i < order.length; i++) {
        expect(
          order[i - 1].compareDocumentPosition(order[i]) &
            Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
      }
      // The breadcrumb leads back; the accept dialogs ask about deploying.
      expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
      expect(
        screen.queryByRole("checkbox", { name: "Deploy immediately" }),
      ).toBeNull();
      expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    });

    it("lists Validate, Save changes and Cancel proposal in the menu, with nothing else in their names", async () => {
      renderPage();
      await screen.findByText("Proposed classes");
      const items = await openActions();
      expect(items.map((item) => item.textContent)).toEqual([
        "Validate",
        "Save changes",
        "Cancel proposal",
      ]);
    });

    it("says in the page's help what Validate and Save changes do", async () => {
      renderPage();
      await screen.findByText("Proposed classes");
      fireEvent.click(proposalInfoLinks()[0]);
      const help = within(helpDrawer());
      expect(
        help.getByText(
          "Read-only quality checks: reasoner consistency (HermiT), structural metrics, and design pitfalls (OoPS!, if enabled). Doesn't change the proposal.",
        ),
      ).toBeInTheDocument();
      expect(
        help.getByText(
          "Saves your edits (Turtle, R2RML, grounding choices) to the proposal without accepting it.",
        ),
      ).toBeInTheDocument();
    });

    it("turns the menu off, and says why, for a role that only reads", async () => {
      access.canManage = false;
      renderPage();
      await screen.findByText("Proposed classes");
      const actions = actionsButton();
      expect(isDisabled(actions)).toBe(true);
      expect(actions).toHaveAccessibleDescription(DENIED);
      fireEvent.click(actions);
      expect(screen.queryByRole("menu")).toBeNull();
    });

    it.each(["inducing", "failed"])(
      "turns the menu off, and says why, while a proposal is %s",
      async (status) => {
        getProposal.mockResolvedValue(
          proposal({ status, ontology_turtle: undefined }),
        );
        renderPage();
        const actions = await screen.findByRole("button", { name: "Actions" });
        expect(isDisabled(actions)).toBe(true);
        expect(actions).toHaveAccessibleDescription(STATUS_REASON);
      },
    );

    it.each(["rejected", "cancelled"])(
      "offers only Validate for a %s proposal, and says why the others are off",
      async (status) => {
        getProposal.mockResolvedValue(proposal({ status }));
        renderPage();
        await screen.findByText("Proposed classes");
        expect(isDisabled(actionsButton())).toBe(false);
        const [validate, save, cancel] = await openActions();
        expect(isDisabled(validate)).toBe(false);
        for (const item of [save, cancel]) {
          expect(isDisabled(item)).toBe(true);
          expect(item).toHaveAccessibleDescription(STATUS_REASON);
        }
      },
    );

    it.each([true, false])(
      "turns Accept proposal and the whole menu off once the proposal is accepted, naming its version (role can change: %s)",
      async (canManage) => {
        access.canManage = canManage;
        getProposal.mockResolvedValue(
          proposal({ status: "accepted", published_version: 5 }),
        );
        renderPage();
        await screen.findByText("Proposed classes");
        const reason = "This proposal was accepted as v5.";
        // Still the action, not a status, and off for that reason.
        const accept = buttonLabelled("Accept proposal");
        expect(isDisabled(accept)).toBe(true);
        expect(accept).toHaveAccessibleDescription(reason);
        expect(screen.queryByText("Already accepted")).toBeNull();
        // Nothing is left to validate, save or cancel: the menu is off, with
        // the same reason.
        const actions = actionsButton();
        expect(isDisabled(actions)).toBe(true);
        expect(actions).toHaveAccessibleDescription(reason);
        fireEvent.click(actions);
        expect(screen.queryByRole("menu")).toBeNull();
        fireEvent.click(accept);
        expect(repairProposalDatatypes).not.toHaveBeenCalled();
      },
    );

    it("says only that a proposal from before versions was accepted", async () => {
      getProposal.mockResolvedValue(proposal({ status: "accepted" }));
      renderPage();
      await screen.findByText("Proposed classes");
      expect(buttonLabelled("Accept proposal")).toHaveAccessibleDescription(
        "This proposal was accepted.",
      );
      expect(actionsButton()).toHaveAccessibleDescription(
        "This proposal was accepted.",
      );
    });

    it.each(["accepting", "embeddings_sync"])(
      "keeps Save changes and Cancel proposal off while the proposal is %s",
      async (status) => {
        getProposal.mockResolvedValue(proposal({ status }));
        renderPage();
        await screen.findByText("Proposed classes");
        // Edits stay possible, but the engine saves none until the accept ends.
        editTurtle();
        const notice = buttonLabelled("Save changes");
        expect(isDisabled(notice)).toBe(true);
        expect(notice).toHaveAccessibleDescription(STATUS_REASON);
        const [validate, save, cancel] = await openActions();
        expect(isDisabled(validate)).toBe(false);
        for (const item of [save, cancel]) {
          expect(isDisabled(item)).toBe(true);
          expect(item).toHaveAccessibleDescription(STATUS_REASON);
        }
      },
    );

    it("keeps Cancel proposal off while the check of an accept runs", async () => {
      repairProposalDatatypes.mockReturnValue(new Promise(() => {}));
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", { name: "Accept proposal" }),
      );
      await waitFor(() =>
        expect(repairProposalDatatypes).toHaveBeenCalledTimes(1),
      );
      expect(isDisabled(await actionsItem("Cancel proposal"))).toBe(true);
    });
  });

  describe("Cancel proposal", () => {
    it("asks first, and Keep proposal cancels nothing", async () => {
      renderPage();
      await screen.findByText("Proposed classes");
      const dialog = await openCancelDialog();
      expect(
        within(dialog).getByText(
          "You can't edit or accept a cancelled proposal, here or in the Ontology designer.",
        ),
      ).toBeInTheDocument();
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Keep proposal" }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(cancelProposal).not.toHaveBeenCalled();
      expect(screen.getByText("Proposed classes")).toBeInTheDocument();
    });

    it("cancels once and returns to the Induction page", async () => {
      renderPage();
      await screen.findByText("Proposed classes");
      const dialog = await openCancelDialog();
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Cancel proposal" }),
      );
      expect(await screen.findByText("induction page")).toBeInTheDocument();
      expect(cancelProposal).toHaveBeenCalledTimes(1);
      expect(cancelProposal).toHaveBeenCalledWith(api, "ns", "p-1");
    });

    it("ignores dismissal while the cancel runs", async () => {
      let finish!: (v: unknown) => void;
      cancelProposal.mockReturnValue(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      renderPage();
      await screen.findByText("Proposed classes");
      const dialog = await openCancelDialog();
      const confirm = within(dialog).getByRole("button", {
        name: "Cancel proposal",
      });
      fireEvent.click(confirm);
      await waitFor(() => expect(isDisabled(confirm)).toBe(true));
      expect(
        within(dialog).getByRole("button", { name: "Keep proposal" }),
      ).toBeDisabled();
      fireEvent.keyDown(confirm, { key: "Escape", keyCode: 27 });
      expect(screen.getByRole("dialog")).toBeInTheDocument();

      await act(async () => {
        finish({ proposal_id: "p-1", status: "cancelled" });
      });
      expect(await screen.findByText("induction page")).toBeInTheDocument();
    });

    it("shows a refused cancel in the dialog and leaves the page as it is", async () => {
      const refusal = "Cannot cancel a accepting proposal";
      cancelProposal.mockRejectedValue(
        new ApiError(409, "Conflict", refusal, { detail: refusal }),
      );
      renderPage();
      await screen.findByText("Proposed classes");
      const dialog = await openCancelDialog();
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Cancel proposal" }),
      );
      expect(await within(dialog).findByText(refusal)).toBeInTheDocument();
      // Announced, since focus stays on the dialog's Cancel proposal.
      await tick(1500);
      expect(
        [...document.querySelectorAll("[aria-live]")].map(
          (region) => region.textContent,
        ),
      ).toContain(refusal);
      expect(screen.queryByText("Could not load proposal")).toBeNull();
      expect(screen.getByText("Proposed classes")).toBeInTheDocument();
      // A fresh attempt starts without the old error.
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Keep proposal" }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(within(await openCancelDialog()).queryByText(refusal)).toBeNull();
    });
  });

  describe("Validate", () => {
    it("shows the pending validation at once, and stays off until the job ends", async () => {
      let created!: (job: ProposalValidationJob) => void;
      validateProposal.mockReturnValue(
        new Promise((resolve) => {
          created = resolve;
        }),
      );
      getProposalValidationJob.mockResolvedValue(PASSED);
      renderPage();
      await screen.findByText("Proposed classes");

      fireEvent.click(await actionsItem("Validate"));
      // Before the engine has even answered.
      expect(
        (await screen.findAllByText("Validation pending…")).length,
      ).toBeGreaterThan(0);
      expect(isDisabled(await actionsItem("Validate"))).toBe(true);
      fireEvent.keyDown(screen.getByRole("menu"), {
        key: "Escape",
        keyCode: 27,
      });

      await act(async () => {
        created(validationJob());
      });
      await tick();
      expect(
        (await screen.findAllByText("Validation passed")).length,
      ).toBeGreaterThan(0);
      expect(isDisabled(await actionsItem("Validate"))).toBe(false);
      expect(validateProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
        tiers: ["tier1_blocking", "tier2_scoring", "tier3_review"],
      });
    });

    it("announces the result, since focus stays on the menu", async () => {
      validateProposal.mockResolvedValue(validationJob());
      getProposalValidationJob.mockResolvedValue(PASSED);
      renderPage();
      await screen.findByText("Proposed classes");

      fireEvent.click(await actionsItem("Validate"));
      await tick();
      // The live region's announcement lands after its short delay.
      await tick(1500);
      const announced = [...document.querySelectorAll("[aria-live]")].map(
        (region) => region.textContent,
      );
      expect(announced).toContain("Validation passed");
    });
  });

  describe("the alerts under the header", () => {
    it("continue in the Ontology designer from the Editing in Ontology designer alert, as the header does", async () => {
      getProposal.mockResolvedValue(IN_DESIGNER);
      renderPage();
      const alert = await alertSaying("Editing in Ontology designer");
      expect(
        within(alert)
          .getAllByRole("button")
          .map((b) => b.textContent),
      ).toEqual(["Continue in Ontology designer"]);
      // The header's button comes first, then the alert's action.
      const [header, action] = screen.getAllByRole("button", {
        name: "Continue in Ontology designer",
      });
      expect(within(alert).getByRole("button")).toBe(action);
      expect(
        header.compareDocumentPosition(alert) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(isDisabled(header)).toBe(false);
    });

    it("save the edits from the unsaved-edits notice, which closes once saved", async () => {
      let saved!: (v: unknown) => void;
      updateProposal.mockReturnValue(
        new Promise((resolve) => {
          saved = resolve;
        }),
      );
      getProposalUploadUrls.mockResolvedValue({
        revisionId: "r-1",
        ontologyPutUrl: "https://s3.test/ontology",
        r2rmlPutUrl: "https://s3.test/r2rml",
      });
      putToPresignedUrl.mockResolvedValue(undefined);
      renderPage();
      await screen.findByText("Proposed classes");
      editTurtle();

      const notice = screen.getByText(
        "Unsaved edits. Click Save changes to upload.",
      );
      const save = screen.getByRole("button", { name: "Save changes" });
      fireEvent.click(save);
      await waitFor(() => expect(updateProposal).toHaveBeenCalledTimes(1));
      // The save's progress shows on the notice's button.
      expect(save).toHaveAttribute("aria-disabled", "true");
      expect(notice).toBeInTheDocument();

      getProposal.mockResolvedValue(proposal({ status: "updated" }));
      await act(async () => {
        saved({ proposal_id: "p-1", status: "updated" });
      });
      await waitFor(() =>
        expect(
          screen.queryByText("Unsaved edits. Click Save changes to upload."),
        ).toBeNull(),
      );
      expect(updateProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
        ontology_uploaded: true,
        upload_revision_id: "r-1",
      });
    });

    it("offer Refresh where edits cannot be saved, which drops them", async () => {
      // Edits made before the 3 s poll of an accept in flight learned of the draft.
      getProposal
        .mockResolvedValueOnce(proposal({ status: "accepting" }))
        .mockResolvedValue(
          proposal({ status: "accept_failed", studio: IN_DESIGNER.studio }),
        );
      renderPage();
      await screen.findByText("Proposed classes");
      editTurtle();
      await tick(3000);
      const warning = await alertSaying(/These edits cannot be saved/);

      fireEvent.click(within(warning).getByRole("button", { name: "Refresh" }));
      await waitFor(() =>
        expect(screen.queryByText(/These edits cannot be saved/)).toBeNull(),
      );
      expect(getProposal.mock.calls.length).toBeGreaterThanOrEqual(3);
    });

    it("turn Accept proposal off while edits are unsaved", async () => {
      renderPage();
      await screen.findByText("Proposed classes");
      expect(isDisabled(buttonLabelled("Accept proposal"))).toBe(false);
      editTurtle();
      const accept = buttonLabelled("Accept proposal");
      expect(isDisabled(accept)).toBe(true);
      expect(accept).toHaveAccessibleDescription(
        "Save or discard your edits first",
      );
    });

    it("keep Accept proposal on once an edit is taken back, and Save changes then clears the notice", async () => {
      getProposal.mockResolvedValue(proposal({ r2rml_turtle: R2RML }));
      renderPage();
      await screen.findByText("Proposed classes");
      // The R2RML section's Edit comes before the Turtle section's.
      fireEvent.click(screen.getAllByRole("button", { name: "Edit" })[0]);
      const editor = screen.getByLabelText("R2RML Turtle");
      fireEvent.change(editor, { target: { value: `${R2RML}x` } });
      expect(isDisabled(buttonLabelled("Accept proposal"))).toBe(true);
      fireEvent.change(editor, { target: { value: R2RML } });
      expect(isDisabled(buttonLabelled("Accept proposal"))).toBe(false);

      // Nothing is left to save: Save changes sends nothing and closes the notice.
      expect(
        screen.getByText("Unsaved edits. Click Save changes to upload."),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      await waitFor(() =>
        expect(
          screen.queryByText("Unsaved edits. Click Save changes to upload."),
        ).toBeNull(),
      );
      expect(getProposalUploadUrls).not.toHaveBeenCalled();
      expect(updateProposal).not.toHaveBeenCalled();
      expect(isDisabled(buttonLabelled("Accept proposal"))).toBe(false);
    });
  });

  describe("help", () => {
    it("opens the help panel, not a popover, from the title's, the Summary's and the R2RML mapping's Info links", async () => {
      getProposal.mockResolvedValue(proposal({ r2rml_turtle: R2RML }));
      renderPage();
      await screen.findByText("Proposed classes");
      const infos = screen.getAllByRole("button", {
        name: /^About (proposals|R2RML mapping)$/,
      });
      expect(infos.map((info) => info.getAttribute("aria-label"))).toEqual([
        "About proposals",
        "About proposals",
        "About R2RML mapping",
      ]);
      for (const info of infos) {
        expect(info).toHaveTextContent("Info");
        fireEvent.click(info);
        // No popover opens; the help panel does, with focus on its heading.
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(
          within(helpDrawer()).getByRole("heading", {
            name: "About proposals",
          }),
        ).toBe(document.activeElement);
      }
    });

    it("says what each status means, what the designer draft is and what accepting publishes", async () => {
      renderPage();
      await screen.findByText("Proposed classes");
      // The Summary's Info link.
      fireEvent.click(proposalInfoLinks()[1]);
      const help = within(helpDrawer());
      expect(help.getAllByRole("heading").map((h) => h.textContent)).toEqual(
        expect.arrayContaining([
          "About proposals",
          "Status",
          "Ontology designer",
          "Accepting and versions",
        ]),
      );
      expect(
        help.getByText(
          "Accepting publishes the next version: Latest plus this proposal's changes, including any edits made in the Ontology designer. This is true even if an older version is active.",
        ),
      ).toBeInTheDocument();
      // The Summary's fields are explained there, not in popovers of their own.
      for (const name of ["About proposal status", "About novel classes"])
        expect(screen.queryByRole("button", { name })).toBeNull();
    });

    it("names its toolbar button, offered in place of the app's help, and opens without moving focus", async () => {
      renderPage();
      await screen.findByText("Proposed classes");
      // One help icon, which opens the page's help.
      const toolbar = within(screen.getByRole("toolbar", { name: "Drawers" }));
      expect(
        toolbar.getAllByRole("button").map((b) => b.getAttribute("aria-label")),
      ).toEqual(["Proposal help"]);
      const button = screen.getByRole("button", { name: "Proposal help" });
      fireEvent.click(button);
      expect(helpDrawer()).toBeInTheDocument();
      // The app layout moves focus to the drawer's close button then.
      expect(
        within(helpDrawer()).getByRole("heading", { name: "About proposals" }),
      ).not.toBe(document.activeElement);
      fireEvent.click(button);
      expect(
        screen.queryByRole("complementary", { name: "Proposal help" }),
      ).toBeNull();
      expect(screen.queryByText("render loop")).toBeNull();
    });

    it("takes its help away with the page", async () => {
      const view = renderPage();
      await screen.findByText("Proposed classes");
      fireEvent.click(proposalInfoLinks()[0]);
      expect(helpDrawer()).toBeInTheDocument();
      view.leavePage();
      expect(
        screen.queryByRole("complementary", { name: "Proposal help" }),
      ).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Proposal help" }),
      ).toBeNull();
      // The app's help is offered again.
      expect(
        screen.getByRole("button", { name: "App help" }),
      ).toBeInTheDocument();
    });
  });
});
