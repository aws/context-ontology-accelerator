// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  act,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import {
  describe,
  it,
  expect,
  vi,
  beforeEach,
  afterEach,
  onTestFinished,
} from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import {
  FullScreenProvider,
  useFullScreen,
} from "@components/FullScreenProvider";
import { fakeBrowserFullScreen } from "@components/FullScreenProvider/fake-browser-full-screen";
import {
  INFO_ICON,
  isPageHelpDrawer,
  ToolsPanelProvider,
  useToolsPanel,
  type DrawerDefinition,
} from "@components/ToolsPanelProvider";
import type {
  StudioAcceptPreview,
  StudioDraft,
  StudioGraph as StudioGraphData,
  StudioTerm,
} from "../../../services/studio";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { VALIDATION_POLL_MS } from "./ChecksPanel";
import { sampleQuery } from "./QueryConsole";
import { StudioPage } from "./StudioPage";
import { conflictMessage } from "./studio-helpers";

// The graph is a stub with one button per thing the real one reports.
const ACTION_WORDS = {
  delete: "delete",
  addSubclass: "subclass",
  addRelationship: "relate",
  rename: "rename",
} as const;
vi.mock("./StudioGraph", () => ({
  StudioGraph: (p: {
    graph: StudioGraphData;
    selected: string[];
    onSelectionChange: (ids: string[]) => void;
    onFocus: (iri: string | null) => void;
    onAction: (a: { kind: string; iri: string; label: string }) => void;
    preview: StudioGraphData | null;
    onHidePreview: () => void;
    frameKey?: string;
    readOnly?: boolean;
    defaultFocus?: boolean;
  }) => (
    <div>
      <span>frame: {p.frameKey}</span>
      {p.readOnly && <span>read-only graph</span>}
      {p.defaultFocus && <span>the engine's start class</span>}
      {p.preview && (
        <div>
          previewing {p.preview.nodes.map((n) => n.label).join(", ")}
          <button onClick={() => p.onHidePreview()}>hide the preview</button>
        </div>
      )}
      {p.graph.nodes.map((n) => (
        <span key={n.iri}>
          <button onClick={() => p.onSelectionChange([n.iri])}>
            select {n.label}
          </button>
          {/* A Shift-click: adds to the selection, as OntologyGraphFlow does. */}
          <button onClick={() => p.onSelectionChange([...p.selected, n.iri])}>
            add {n.label}
          </button>
          <button onClick={() => p.onFocus(n.iri)}>focus {n.label}</button>
          {Object.entries(ACTION_WORDS).map(([kind, word]) => (
            <button
              key={kind}
              onClick={() => p.onAction({ kind, iri: n.iri, label: n.label })}
            >
              {word} {n.label}
            </button>
          ))}
        </span>
      ))}
      <button
        onClick={() => p.onSelectionChange(p.graph.nodes.map((n) => n.iri))}
      >
        select all
      </button>
      <button onClick={() => p.onFocus(null)}>show all</button>
    </div>
  ),
}));

// The caller's role: true for one that can change the ontology (a data steward).
const access = vi.hoisted(() => ({ canManage: true }));
vi.mock("@api-hooks/use-can-manage-ontology", () => ({
  useCanManageOntology: () => access.canManage,
}));

const studio = vi.hoisted(() => ({
  openStudioDraft: vi.fn(),
  getStudioDraft: vi.fn(),
  getStudioGraph: vi.fn(),
  getStudioTerm: vi.fn(),
  searchStudioTerms: vi.fn(),
  applyStudioChanges: vi.fn(),
  undoStudioChange: vi.fn(),
  redoStudioChange: vi.fn(),
  listStudioHistory: vi.fn(),
  rebaseStudioDraft: vi.fn(),
  getStudioAcceptPreview: vi.fn(),
  listStudioEvents: vi.fn(),
  listStudioChangeSets: vi.fn(),
  previewStudioChangeSet: vi.fn(),
  applyStudioChangeSet: vi.fn(),
  sendStudioMessage: vi.fn(),
  getStudioChecks: vi.fn(),
  runStudioQuery: vi.fn(),
  runSparqlQuery: vi.fn(),
  listStudioQuestions: vi.fn(),
  checkStudioQuestion: vi.fn(),
}));
vi.mock("../../../services/studio", async (importOriginal) => {
  const real =
    await importOriginal<typeof import("../../../services/studio")>();
  return {
    ...real,
    ...Object.fromEntries(
      Object.entries(studio).map(([name, fn]) => [
        name,
        (...a: unknown[]) => fn(...a),
      ]),
    ),
  };
});
const getProposal = vi.fn();
const acceptProposal = vi.fn();
const validateProposal = vi.fn();
const getProposalValidationJob = vi.fn();
const listOntologyVersionsPage = vi.fn();
const getOntologyDeployment = vi.fn();
vi.mock("../../../services/ontology-engine", () => ({
  getProposal: (...a: unknown[]) => getProposal(...a),
  acceptProposal: (...a: unknown[]) => acceptProposal(...a),
  listOntologyVersionsPage: (...a: unknown[]) => listOntologyVersionsPage(...a),
  getOntologyDeployment: (...a: unknown[]) => getOntologyDeployment(...a),
  validateProposal: (...a: unknown[]) => validateProposal(...a),
  getProposalValidationJob: (...a: unknown[]) => getProposalValidationJob(...a),
}));

const api = {} as ApiClient;
const CUSTOMER = "http://e/o#Customer";
const ORDER = "http://e/o#Order";

function draft(overrides: Partial<StudioDraft> = {}): StudioDraft {
  return {
    proposalId: "p-1",
    status: "updated",
    editable: true,
    revision: 2,
    baseVersion: 3,
    headVersion: 3,
    rebaseRequired: false,
    ontologyId: "http://e/o#",
    counts: {
      classes: 2,
      objectProperties: 0,
      datatypeProperties: 0,
      triplesMaps: 0,
    },
    canUndo: true,
    canRedo: false,
    openedAt: "2026-10-19T00:00:00Z",
    openedBy: "alice",
    updatedAt: "2026-10-19T00:00:00Z",
    updatedBy: "alice",
    ...overrides,
  };
}

function node(iri: string): StudioGraphData["nodes"][number] {
  return {
    iri,
    label: iri.split("#")[1],
    grounded: false,
    editable: true,
    attributes: [],
    attributeCount: 0,
  };
}

const GRAPH: StudioGraphData = {
  revision: 2,
  mode: "full",
  focus: null,
  totalClasses: 2,
  truncated: false,
  nodes: [CUSTOMER, ORDER].map((iri) => node(iri)),
  edges: [],
};
const RESULT = {
  revision: 3,
  dryRun: false,
  warnings: [],
  created: [],
  diff: {},
  canUndo: true,
  canRedo: false,
};
const CUSTOMER_TERM: StudioTerm = {
  iri: CUSTOMER,
  kind: "class",
  label: "Customer",
  labels: [{ value: "Customer", lang: null }],
  altLabels: [],
  comment: "",
  editable: true,
  parents: [],
  children: [],
  matches: [],
  properties: [],
  mappings: [],
};
const PREVIEW: StudioAcceptPreview = {
  revision: 2,
  baseVersion: 3,
  headVersion: 3,
  rebaseRequired: false,
  diff: {
    classes: { added: [], removed: [CUSTOMER], changed: [] },
    objectProperties: { added: [], removed: [], changed: [] },
    datatypeProperties: { added: [], removed: [], changed: [] },
  },
  renamed: [],
  breakingMetrics: [
    { metricId: "m1", name: "Customers", missingClassIri: CUSTOMER },
  ],
  breakingMetricsError: null,
};

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

/** The ops of the latest change set, compared strictly: no stray or undefined keys. */
function lastOps(): unknown {
  return studio.applyStudioChanges.mock.lastCall?.[3];
}

/** The top bar's Accept (the accept dialog's own reads "Accept and publish …"). */
function topBarAccept(): HTMLButtonElement {
  return screen.getByRole("button", {
    name: "Accept",
  }) as HTMLButtonElement;
}

/** Off: disabled, or aria-disabled where the button says why. */
function isOff(button: HTMLElement): boolean {
  return (
    (button as HTMLButtonElement).disabled ||
    button.getAttribute("aria-disabled") === "true"
  );
}

const VERSIONS_TAB = "/namespaces/ns/ontology?tab=versions";
/** The namespace's newest version, as the versions list names it. */
const VERSION_3 = {
  version: 3,
  status: "PUBLISHED",
  ontologyId: "http://e/o#",
  source: "PROPOSAL",
};
const VERSION_4_PAGE = "/namespaces/ns/ontology/versions/4";
/** The notice of a draft that started from v3 while v4 was published. */
const NEWER_V4 =
  "v4 was published after this draft started. Update the draft to v4 to keep your changes on top of it. Accept is off until you update.";
/** The engine's message with a RebaseRequired refusal of a draft built on v3 while v4 is the newest. */
const REBASE_REQUIRED =
  "The draft was built on v3, but the newest version is v4; update it to the latest version first.";
/** What the page says when another tab's or user's accept took the draft first. */
const ACCEPTED_FIRST =
  "This draft was accepted first in another tab or by someone else, so this accept did not run. The page shows that accept's result when it ends.";
/** The notice of a draft whose proposal another accept is publishing. */
const READ_ONLY_WHILE_ACCEPTING =
  /^This proposal is .+; its draft is read-only\.$/;

/** Lets `ms` pass on the fake clock, and what it starts settle. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

/** The page's one notice, as the flash bar shows it. */
function onlyNotice() {
  const items = createWrapper().findFlashbar()?.findItems() ?? [];
  expect(items).toHaveLength(1);
  return items[0];
}

/** What the page's one notice says. */
function noticeContent(): HTMLElement {
  const content = onlyNotice().findContent();
  if (!content) throw new Error("the notice says nothing");
  return content.getElement();
}

/** `content` says v4 was published, and its name links the version's own page. */
function expectPublishedV4(content: HTMLElement) {
  expect(content.textContent).toContain("Published as version v4.");
  expect(
    within(content).getByRole("link", { name: "v4" }).getAttribute("href"),
  ).toBe(VERSION_4_PAGE);
}

function renderPage() {
  return render(
    <MemoryRouter>
      <StudioPage apiClient={api} namespace="ns" proposalId="p-1" />
    </MemoryRouter>,
  );
}

/** The page with the console set to Japanese; the caller clears the setting. */
function renderPageInJapanese() {
  window.localStorage.setItem("scl.locale", "ja");
  return render(
    <LocaleProvider>
      <MemoryRouter>
        <StudioPage apiClient={api} namespace="ns" proposalId="p-1" />
      </MemoryRouter>
    </LocaleProvider>,
  );
}

/** Hides or shows the side panel with its toolbar button, once the draft shows. */
async function toggleSidePanel(name: "Hide side panel" | "Show side panel") {
  fireEvent.click(await screen.findByRole("button", { name }));
}

/** Chooses an item of the Inspector's Actions menu, once its term shows. */
async function chooseInspectorAction(name: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Actions" }));
  await user.click(await screen.findByRole("menuitem", { name }));
}

/** Opens the accept dialog, waits for its preview and confirms. */
async function acceptInDialog() {
  await screen.findByText(TITLE);
  fireEvent.click(topBarAccept());
  const dialog = screen.getByRole("dialog", { name: /^Publish as / });
  await within(dialog).findByText(/^Accepting publishes/);
  fireEvent.click(
    within(dialog).getByRole("button", { name: /^Accept and publish/ }),
  );
  return dialog;
}

/** The editable designer's title once the page has read the proposal "Shipping" (p-1). */
const TITLE = "Ontology designer: Shipping (p-1)";

describe("StudioPage", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    access.canManage = true;
    getProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "updated",
      metadata: { label: "Shipping" },
    });
    studio.getStudioDraft.mockResolvedValue(draft());
    studio.getStudioGraph.mockResolvedValue(GRAPH);
    studio.listStudioHistory.mockResolvedValue({
      revision: 2,
      entries: [],
      canUndo: true,
      canRedo: false,
    });
    studio.getStudioTerm.mockResolvedValue(null);
    studio.applyStudioChanges.mockResolvedValue(RESULT);
    studio.getStudioAcceptPreview.mockResolvedValue(PREVIEW);
    // v3 is the newest version and the active one: the next accept publishes v4.
    listOntologyVersionsPage.mockResolvedValue({
      versions: [VERSION_3],
      activeVersion: 3,
    });
  });

  afterEach(() => vi.useRealTimers());

  it("says the draft starts from Latest, not from the active version, after a rollback", async () => {
    listOntologyVersionsPage.mockResolvedValue({
      versions: [VERSION_3],
      activeVersion: 2,
    });
    renderPage();
    expect(
      await screen.findByText(
        "This draft starts from Latest (v3). Active is v2.",
      ),
    ).toBeTruthy();
    expect(listOntologyVersionsPage).toHaveBeenCalledWith(api, "ns", {
      maxResults: 1,
    });
  });

  it("reads the active version again with the draft, so the notice follows a rollback and a deploy made elsewhere", async () => {
    studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
    renderPage(); // v3 is both Latest and the active version
    await screen.findByText(TITLE);
    await waitFor(() =>
      expect(listOntologyVersionsPage).toHaveBeenCalledTimes(1),
    );
    expect(screen.queryByText(/^This draft starts from Latest/)).toBeNull();
    // Another tab rolls back to v2.
    listOntologyVersionsPage.mockResolvedValue({
      versions: [VERSION_3],
      activeVersion: 2,
    });
    studio.getStudioDraft.mockResolvedValue(draft({ revision: 3 }));
    fireEvent.click(await screen.findByText("rename Customer"));
    const dialog = screen.getByRole("dialog", { name: "Rename Customer" });
    const input = within(dialog).getByLabelText("Label") as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe("Customer"));
    fireEvent.change(input, { target: { value: "Client" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(
        "This draft starts from Latest (v3). Active is v2.",
      ),
    ).toBeTruthy();
    // It deploys v3 again: the next reload of the draft reads v3 as active, and the notice goes.
    listOntologyVersionsPage.mockResolvedValue({
      versions: [VERSION_3],
      activeVersion: 3,
    });
    studio.undoStudioChange.mockResolvedValue(RESULT);
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() =>
      expect(screen.queryByText(/^This draft starts from Latest/)).toBeNull(),
    );
  });

  it("says to update the draft, not where it starts, once a newer version was published", async () => {
    // v4 was published elsewhere, and v3 is still active: the draft does not start from Latest.
    studio.getStudioDraft.mockResolvedValue(
      draft({ headVersion: 4, rebaseRequired: true }),
    );
    renderPage();
    expect(await screen.findByText(NEWER_V4)).toBeTruthy();
    await waitFor(() => expect(listOntologyVersionsPage).toHaveBeenCalled());
    await act(async () => {}); // the active version has arrived
    expect(screen.queryByText(/^This draft starts from Latest/)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Update to the latest version" }),
    ).toBeTruthy();
  });

  it("says nothing about the next version on a read-only draft", async () => {
    listOntologyVersionsPage.mockResolvedValue({
      versions: [],
      activeVersion: 2,
    });
    studio.getStudioDraft.mockResolvedValue(
      draft({ editable: false, status: "accepted" }),
    );
    renderPage();
    await screen.findByText(
      "This proposal is accepted; its draft is read-only.",
    );
    await waitFor(() => expect(listOntologyVersionsPage).toHaveBeenCalled());
    await act(async () => {}); // the active version has arrived
    expect(screen.queryByText(/^This draft starts from Latest/)).toBeNull();
  });

  it("says nothing about the active version when it is the newest one or cannot be read", async () => {
    const { unmount } = renderPage();
    await screen.findByText(TITLE);
    await waitFor(() => expect(listOntologyVersionsPage).toHaveBeenCalled());
    expect(screen.queryByText(/^This draft starts from Latest/)).toBeNull();
    unmount();
    listOntologyVersionsPage.mockRejectedValue(
      new Error("Service Unavailable"),
    );
    renderPage();
    await screen.findByText(TITLE);
    await waitFor(() =>
      expect(listOntologyVersionsPage).toHaveBeenCalledTimes(2),
    );
    expect(screen.queryByText(/^This draft starts from Latest/)).toBeNull();
  });

  it("shows the draft's name, revision and base", async () => {
    renderPage();
    // What the page is, then which proposal: its label and the start of its id.
    expect(
      await screen.findByRole("heading", {
        level: 1,
        name: "Ontology designer: Shipping (p-1)",
      }),
    ).toBeTruthy();
    expect(screen.getByText("Revision 2, built on v3, 2 classes")).toBeTruthy();
  });

  it("names the draft after its proposal when the label is not text", async () => {
    getProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "updated",
      metadata: { label: 7 },
    });
    renderPage();
    expect(
      await screen.findByText("Ontology designer: Proposal p-1"),
    ).toBeTruthy();
  });

  describe("context-menu actions", () => {
    it("says that keeping the properties of a deleted class drops their table mappings", async () => {
      renderPage();
      fireEvent.click(await screen.findByText("delete Customer"));
      const dialog = screen.getByRole("dialog", { name: "Delete Customer" });
      expect(
        within(dialog).getByText(
          "Remove the class from their domain or range. Their table mappings are removed with the class.",
        ),
      ).toBeTruthy();
    });

    it("deletes a class from the context menu against the revision on screen", async () => {
      renderPage();
      fireEvent.click(await screen.findByText("delete Customer"));
      // Every Cloudscape Modal stays in the DOM: find the open one by its header.
      const dialog = screen.getByRole("dialog", { name: "Delete Customer" });
      fireEvent.click(within(dialog).getByText("Delete them"));
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
      await waitFor(() =>
        expect(studio.applyStudioChanges).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          [{ op: "delete_class", iri: CUSTOMER, cascade: "delete" }],
          2,
        ),
      );
      expect(lastOps()).toStrictEqual([
        { op: "delete_class", iri: CUSTOMER, cascade: "delete" },
      ]);
      await waitFor(() =>
        expect(studio.getStudioDraft).toHaveBeenCalledTimes(2),
      );
    });

    it("keeps the properties of a deleted class unless told otherwise", async () => {
      renderPage();
      fireEvent.click(await screen.findByText("delete Order"));
      const dialog = screen.getByRole("dialog", { name: "Delete Order" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
      await waitFor(() => expect(studio.applyStudioChanges).toHaveBeenCalled());
      expect(lastOps()).toStrictEqual([
        { op: "delete_class", iri: ORDER, cascade: "detach" },
      ]);
    });

    it("adds a subclass named in the dialog and selects it", async () => {
      const RETURN = "http://e/o#Return";
      studio.applyStudioChanges.mockResolvedValue({
        ...RESULT,
        created: [RETURN],
      });
      renderPage();
      fireEvent.click(await screen.findByText("subclass Order"));
      const dialog = screen.getByRole("dialog", {
        name: "Add a subclass of Order",
      });
      fireEvent.change(within(dialog).getByLabelText("Label"), {
        target: { value: " Return " },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(studio.applyStudioChanges).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          [{ op: "add_class", label: "Return", parents: [ORDER] }],
          2,
        ),
      );
      expect(lastOps()).toStrictEqual([
        { op: "add_class", label: "Return", parents: [ORDER] },
      ]);
      await waitFor(() =>
        expect(studio.getStudioTerm).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          RETURN,
        ),
      );
    });

    describe("rename", () => {
      /** Renames Customer to Client through the context menu. */
      async function renameToClient() {
        renderPage();
        fireEvent.click(await screen.findByText("rename Customer"));
        const dialog = screen.getByRole("dialog", { name: "Rename Customer" });
        const input = within(dialog).getByLabelText(
          "Label",
        ) as HTMLInputElement;
        expect(input.value).toBe("Customer");
        fireEvent.change(input, { target: { value: "Client" } });
        fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
        return dialog;
      }

      it("replaces the shown label in its language", async () => {
        studio.getStudioTerm.mockResolvedValue({
          ...CUSTOMER_TERM,
          labels: [
            { value: "Kunde", lang: "de" },
            { value: "Customer", lang: "en" },
          ],
        });
        await renameToClient();
        await waitFor(() =>
          expect(studio.applyStudioChanges).toHaveBeenCalled(),
        );
        expect(studio.getStudioTerm).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          CUSTOMER,
        );
        expect(lastOps()).toStrictEqual([
          { op: "set_label", iri: CUSTOMER, label: "Client", lang: "en" },
        ]);
        expect(studio.applyStudioChanges.mock.lastCall?.[4]).toBe(2);
      });

      it("sends no lang for an untagged label", async () => {
        studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
        await renameToClient();
        await waitFor(() =>
          expect(studio.applyStudioChanges).toHaveBeenCalled(),
        );
        expect(lastOps()).toStrictEqual([
          { op: "set_label", iri: CUSTOMER, label: "Client" },
        ]);
      });

      it("sends nothing when the label's language cannot be read", async () => {
        studio.getStudioTerm.mockRejectedValue(
          new ApiError(404, "TermNotFound", "not in the draft", {
            detail: { code: "TermNotFound", message: "not in the draft" },
          }),
        );
        const dialog = await renameToClient();
        expect(
          await within(dialog).findByText("not in the draft"),
        ).toBeTruthy();
        expect(studio.applyStudioChanges).not.toHaveBeenCalled();
        expect(
          screen.getByRole("dialog", { name: "Rename Customer" }),
        ).toBeTruthy();
      });
    });

    it("adds a relationship to a class picked in the dialog", async () => {
      studio.searchStudioTerms.mockResolvedValue({
        revision: 2,
        terms: [{ iri: ORDER, label: "Order", kind: "class" }],
      });
      renderPage();
      fireEvent.click(await screen.findByText("relate Customer"));
      const dialog = screen.getByRole("dialog", {
        name: "Add a relationship from Customer",
      });
      const save = within(dialog).getByRole("button", {
        name: "Save",
      }) as HTMLButtonElement;
      fireEvent.change(within(dialog).getByLabelText("Relationship label"), {
        target: { value: "places" },
      });
      expect(save).toHaveAttribute("aria-disabled", "true");
      const target = within(dialog).getByRole("combobox", {
        name: "Target class",
      });
      fireEvent.focus(target);
      fireEvent.change(target, { target: { value: "zzz" } });
      fireEvent.mouseUp(await screen.findByRole("option", { name: /Order/ }));
      expect(studio.searchStudioTerms).toHaveBeenCalledWith(
        api,
        "ns",
        "p-1",
        "zzz",
        { kind: "class", limit: 15 },
      );
      fireEvent.click(save);
      await waitFor(() => expect(studio.applyStudioChanges).toHaveBeenCalled());
      expect(lastOps()).toStrictEqual([
        {
          op: "add_object_property",
          label: "places",
          domain: CUSTOMER,
          range: ORDER,
        },
      ]);
    });

    it("drops the picked target class when its box is typed over or cleared", async () => {
      studio.searchStudioTerms.mockResolvedValue({
        revision: 2,
        terms: [{ iri: ORDER, label: "Order", kind: "class" }],
      });
      renderPage();
      fireEvent.click(await screen.findByText("relate Customer"));
      const dialog = screen.getByRole("dialog", {
        name: "Add a relationship from Customer",
      });
      fireEvent.change(within(dialog).getByLabelText("Relationship label"), {
        target: { value: "places" },
      });
      const target = within(dialog).getByRole("combobox", {
        name: "Target class",
      }) as HTMLInputElement;
      fireEvent.focus(target);
      fireEvent.change(target, { target: { value: "zzz" } });
      fireEvent.mouseUp(await screen.findByRole("option", { name: /Order/ }));
      const save = within(dialog).getByRole("button", { name: "Save" });
      expect(save).not.toHaveAttribute("aria-disabled");
      expect(save).not.toBeDisabled();

      // Typed over without a pick: the box no longer names Order.
      fireEvent.change(target, { target: { value: "Invoice" } });
      expect(save).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(save);
      fireEvent.change(target, { target: { value: "" } });
      expect(save).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(save);
      expect(studio.applyStudioChanges).not.toHaveBeenCalled();
    });

    it("explains in the dialog why a change from a stale menu does not apply", async () => {
      const why = `${CUSTOMER} is not a class of the draft`;
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      studio.applyStudioChanges.mockRejectedValue(
        new ApiError(409, "InvalidChange", why, {
          detail: { code: "InvalidChange", message: why, opIndex: 0 },
        }),
      );
      renderPage();
      fireEvent.click(await screen.findByText("rename Customer"));
      const dialog = screen.getByRole("dialog", { name: "Rename Customer" });
      fireEvent.change(within(dialog).getByLabelText("Label"), {
        target: { value: "Client" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      expect(await within(dialog).findByText(why)).toBeTruthy();
      // Still open, so the label can be fixed or the dialog cancelled.
      expect(
        screen.getByRole("dialog", { name: "Rename Customer" }),
      ).toBeTruthy();
    });

    it("reloads and explains a conflict with another change", async () => {
      studio.applyStudioChanges.mockRejectedValue(
        new ApiError(409, "DraftConflict", "moved", {
          detail: { code: "DraftConflict", revision: 5 },
        }),
      );
      renderPage();
      fireEvent.click(await screen.findByText("delete Order"));
      fireEvent.click(
        within(screen.getByRole("dialog", { name: "Delete Order" })).getByRole(
          "button",
          { name: "Delete" },
        ),
      );
      expect(await screen.findByText(conflictMessage())).toBeTruthy();
      expect(studio.getStudioDraft).toHaveBeenCalledTimes(2);
      expect(screen.queryByRole("dialog", { name: "Delete Order" })).toBeNull();
    });
  });

  it("undoes the newest change", async () => {
    studio.undoStudioChange.mockResolvedValue(RESULT);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Undo" }));
    await waitFor(() =>
      expect(studio.undoStudioChange).toHaveBeenCalledWith(api, "ns", "p-1", 2),
    );
    // Off, but still named and focusable, with the reason as its description.
    const redo = screen.getByRole("button", { name: "Redo" });
    expect(redo).toHaveAttribute("aria-disabled", "true");
    expect(redo).toHaveAccessibleDescription("Nothing to redo.");
  });

  it("writes a change's warnings from their codes, and as the engine wrote them without", async () => {
    studio.applyStudioChanges.mockResolvedValue({
      ...RESULT,
      warnings: ["As the engine wrote it", "A warning without its code"],
      warningMessages: [
        {
          code: "RANGE_UNCONFIRMED",
          params: { property: "placed_by", range: "Party" },
        },
      ],
    });
    renderPage();
    fireEvent.click(await screen.findByText("delete Order"));
    const dialog = screen.getByRole("dialog", { name: "Delete Order" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    expect(
      await screen.findByText(
        "placed_by is mapped through an IRI template, so the mapping cannot confirm its range Party A warning without its code",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/As the engine wrote it/)).toBeNull();
  });

  describe("several selected classes", () => {
    it("merges two selected classes", async () => {
      renderPage();
      fireEvent.click(await screen.findByText("select all"));
      fireEvent.click(await screen.findByRole("button", { name: "Merge…" }));
      fireEvent.click(
        within(screen.getByRole("dialog", { name: "Merge classes" })).getByRole(
          "button",
          { name: "Merge" },
        ),
      );
      await waitFor(() =>
        expect(studio.applyStudioChanges).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          [{ op: "merge_classes", source: CUSTOMER, target: ORDER }],
          2,
        ),
      );
      expect(lastOps()).toStrictEqual([
        { op: "merge_classes", source: CUSTOMER, target: ORDER },
      ]);
    });

    it("deletes every selected class", async () => {
      renderPage();
      fireEvent.click(await screen.findByText("select all"));
      fireEvent.click(
        await screen.findByRole("button", { name: "Delete selected" }),
      );
      fireEvent.click(
        within(
          screen.getByRole("dialog", { name: "Delete 2 classes" }),
        ).getByRole("button", { name: "Delete" }),
      );
      await waitFor(() => expect(studio.applyStudioChanges).toHaveBeenCalled());
      expect(lastOps()).toStrictEqual([
        { op: "delete_class", iri: CUSTOMER, cascade: "detach" },
        { op: "delete_class", iri: ORDER, cascade: "detach" },
      ]);
    });

    it("deletes only the selected classes still on screen", async () => {
      const RETURN = "http://e/o#Return";
      const all: StudioGraphData = {
        ...GRAPH,
        totalClasses: 3,
        nodes: [CUSTOMER, ORDER, RETURN].map((iri) => node(iri)),
      };
      const focused: StudioGraphData = {
        ...all,
        mode: "focus",
        focus: ORDER,
        nodes: [CUSTOMER, ORDER].map((iri) => node(iri)),
      };
      studio.getStudioGraph.mockImplementation(
        (_a: unknown, _n: unknown, _p: unknown, focus?: string) =>
          Promise.resolve(focus === ORDER ? focused : all),
      );
      renderPage();
      fireEvent.click(await screen.findByText("select all"));
      expect(await screen.findByText("3 classes selected")).toBeTruthy();
      // Return leaves the screen with the new focus, and so the selection.
      fireEvent.click(screen.getByText("focus Order"));
      expect(await screen.findByText("2 classes selected")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Delete selected" }));
      fireEvent.click(
        within(
          screen.getByRole("dialog", { name: "Delete 2 classes" }),
        ).getByRole("button", { name: "Delete" }),
      );
      await waitFor(() => expect(studio.applyStudioChanges).toHaveBeenCalled());
      expect(lastOps()).toStrictEqual([
        { op: "delete_class", iri: CUSTOMER, cascade: "detach" },
        { op: "delete_class", iri: ORDER, cascade: "detach" },
      ]);
    });

    it("keeps the inspected class off screen, but adds to a selection only classes on screen", async () => {
      const orderOnly: StudioGraphData = {
        ...GRAPH,
        mode: "focus",
        focus: ORDER,
        nodes: [node(ORDER)],
      };
      studio.getStudioGraph.mockImplementation(
        (_a: unknown, _n: unknown, _p: unknown, focus?: string) =>
          Promise.resolve(focus === ORDER ? orderOnly : GRAPH),
      );
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      await screen.findByRole("textbox", { name: "Label" });
      fireEvent.click(screen.getByText("focus Order"));
      await waitFor(() =>
        expect(screen.queryByText("select Customer")).toBeNull(),
      );
      // One selected term is the Inspector's, whatever the graph shows.
      expect(
        (screen.getByRole("textbox", { name: "Label" }) as HTMLInputElement)
          .value,
      ).toBe("Customer");
      // A Shift-click on Order: Customer is off screen, so Order alone is selected.
      fireEvent.click(screen.getByText("add Order"));
      await waitFor(() =>
        expect(studio.getStudioTerm).toHaveBeenLastCalledWith(
          api,
          "ns",
          "p-1",
          ORDER,
        ),
      );
      expect(screen.queryByText(/classes selected/)).toBeNull();
    });
  });

  it("keeps the focus across reloads and leaves it on null", async () => {
    studio.undoStudioChange.mockResolvedValue(RESULT);
    renderPage();
    // No class asked for: the graph starts on the engine's choice, and says so.
    expect(await screen.findByText("the engine's start class")).toBeTruthy();
    fireEvent.click(await screen.findByText("focus Customer"));
    await waitFor(() => expect(studio.getStudioGraph).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.queryByText("the engine's start class")).toBeNull(),
    );
    expect(studio.getStudioGraph.mock.calls[0]).toStrictEqual([
      api,
      "ns",
      "p-1",
    ]);
    expect(studio.getStudioGraph.mock.lastCall).toStrictEqual([
      api,
      "ns",
      "p-1",
      CUSTOMER,
    ]);

    // A reload after a change keeps the focus ...
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(studio.getStudioGraph).toHaveBeenCalledTimes(3));
    expect(studio.getStudioGraph.mock.lastCall).toStrictEqual([
      api,
      "ns",
      "p-1",
      CUSTOMER,
    ]);

    // ... and null asks for the graph without one.
    fireEvent.click(screen.getByText("show all"));
    await waitFor(() => expect(studio.getStudioGraph).toHaveBeenCalledTimes(4));
    expect(studio.getStudioGraph.mock.lastCall).toStrictEqual([
      api,
      "ns",
      "p-1",
    ]);
    expect(await screen.findByText("the engine's start class")).toBeTruthy();
  });

  it("drops the focus on a class that is gone", async () => {
    studio.getStudioGraph.mockImplementation(
      (_a: unknown, _n: unknown, _p: unknown, focus?: string) =>
        focus === CUSTOMER
          ? Promise.reject(
              new ApiError(404, "TermNotFound", "gone", {
                detail: { code: "TermNotFound", message: "gone" },
              }),
            )
          : Promise.resolve(GRAPH),
    );
    renderPage();
    fireEvent.click(await screen.findByText("focus Customer"));
    await waitFor(() => expect(studio.getStudioGraph).toHaveBeenCalledTimes(3));
    expect(studio.getStudioGraph.mock.lastCall).toStrictEqual([
      api,
      "ns",
      "p-1",
    ]);
    expect(screen.queryByText("Could not load the designer draft")).toBeNull();
    expect(screen.getByText("show all")).toBeTruthy();
    // The graph without the class starts on the engine's choice again.
    expect(await screen.findByText("the engine's start class")).toBeTruthy();
  });

  it("shows the draft read-only when a write finds the proposal left review", async () => {
    studio.getStudioDraft
      .mockResolvedValueOnce(draft())
      .mockResolvedValue(draft({ editable: false, status: "cancelled" }));
    studio.applyStudioChanges.mockRejectedValue(
      new ApiError(409, "ProposalNotEditable", "The proposal is cancelled", {
        detail: {
          code: "ProposalNotEditable",
          message: "The proposal is cancelled",
          status: "cancelled",
        },
      }),
    );
    renderPage();
    fireEvent.click(await screen.findByText("delete Order"));
    fireEvent.click(
      within(screen.getByRole("dialog", { name: "Delete Order" })).getByRole(
        "button",
        { name: "Delete" },
      ),
    );
    expect(await screen.findByText("The proposal is cancelled")).toBeTruthy();
    expect(
      await screen.findByText(
        "This proposal is cancelled; its draft is read-only.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole("dialog", { name: "Delete Order" })).toBeNull();
  });

  describe("the Inspector", () => {
    it("says what it edits above whatever it shows", async () => {
      const LINE =
        "Edit the class selected in the graph, its attributes and its relationships. Mappings are read-only here.";
      studio.getStudioTerm.mockRejectedValue(new Error("Service Unavailable"));
      renderPage();
      expect(await screen.findByText(LINE)).toBeTruthy();
      expect(
        screen.getByText(
          "Select a class in the graph, or find one below, to inspect and edit it.",
        ),
      ).toBeTruthy();
      // A term that could not be read.
      fireEvent.click(screen.getByText("select Customer"));
      expect(await screen.findByText("Could not load the term")).toBeTruthy();
      expect(screen.getByText(LINE)).toBeTruthy();
      // Several classes.
      fireEvent.click(screen.getByText("select all"));
      expect(await screen.findByText("2 classes selected")).toBeTruthy();
      expect(screen.getByText(LINE)).toBeTruthy();
    });

    it("keeps the forms and what was typed while the edited term reloads", async () => {
      studio.getStudioDraft
        .mockResolvedValueOnce(draft())
        .mockResolvedValue(draft({ revision: 3 }));
      const written = deferred<typeof RESULT>();
      studio.applyStudioChanges.mockReturnValue(written.promise);
      const refetched = deferred<StudioTerm>();
      studio.getStudioTerm
        .mockResolvedValueOnce(CUSTOMER_TERM)
        .mockReturnValueOnce(refetched.promise);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      const input = (await screen.findByRole("textbox", {
        name: "Label",
      })) as HTMLInputElement;
      fireEvent.change(input, { target: { value: "Client" } });
      const save = screen.getByRole("button", {
        name: "Save changes",
      }) as HTMLButtonElement;
      fireEvent.click(save);
      // Busy at once: a second click sends nothing.
      expect(save.disabled).toBe(true);
      fireEvent.click(save);
      expect(studio.applyStudioChanges).toHaveBeenCalledTimes(1);
      expect(lastOps()).toStrictEqual([
        { op: "set_label", iri: CUSTOMER, label: "Client" },
      ]);

      await act(async () => written.resolve(RESULT));
      await waitFor(() =>
        expect(studio.getStudioTerm).toHaveBeenCalledTimes(2),
      );
      // The term of revision 3 is still on its way: the same form, same text.
      expect(input.isConnected).toBe(true);
      expect(input.value).toBe("Client");
      await act(async () =>
        refetched.resolve({
          ...CUSTOMER_TERM,
          label: "Client",
          labels: [{ value: "Client", lang: null }],
        }),
      );
      expect(screen.getByRole("textbox", { name: "Label" })).toBe(input);
    });

    it("refuses a description too large for the API, and keeps it in the form", async () => {
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      const description = (await screen.findByRole("textbox", {
        name: "Description",
      })) as HTMLTextAreaElement;
      // 3,000 Hangul characters: under the engine's 4,000, over 8 KB as UTF-8.
      const text = "설명".repeat(1500);
      fireEvent.change(description, { target: { value: text } });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      expect(
        await screen.findByText(/^This change is too large to send/),
      ).toBeTruthy();
      expect(studio.applyStudioChanges).not.toHaveBeenCalled();
      expect(description.value).toBe(text);
    });

    it("lets go of a selected class the draft no longer has", async () => {
      studio.undoStudioChange.mockResolvedValue(RESULT);
      studio.getStudioDraft
        .mockResolvedValueOnce(draft())
        .mockResolvedValue(draft({ revision: 3 }));
      studio.getStudioTerm
        .mockResolvedValueOnce(CUSTOMER_TERM)
        .mockRejectedValue(
          new ApiError(404, "TermNotFound", "not in the draft", {
            detail: { code: "TermNotFound", message: "not in the draft" },
          }),
        );
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      await screen.findByRole("textbox", { name: "Label" });
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      expect(
        await screen.findByText(
          "Select a class in the graph, or find one below, to inspect and edit it.",
        ),
      ).toBeTruthy();
      expect(screen.queryByText("not in the draft")).toBeNull();
    });

    it("selects the new IRI after the IRI changed", async () => {
      const CLIENT = "http://e/o#Client";
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      const user = userEvent.setup();
      await user.click(await screen.findByRole("button", { name: "Actions" }));
      await user.click(
        await screen.findByRole("menuitem", { name: "Change IRI" }),
      );
      const dialog = screen.getByRole("dialog", {
        name: "Change the IRI of Customer",
      });
      fireEvent.change(within(dialog).getByLabelText("New IRI"), {
        target: { value: CLIENT },
      });
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Change IRI" }),
      );
      await waitFor(() =>
        expect(studio.getStudioTerm).toHaveBeenLastCalledWith(
          api,
          "ns",
          "p-1",
          CLIENT,
        ),
      );
      expect(lastOps()).toStrictEqual([
        { op: "change_iri", iri: CUSTOMER, newIri: CLIENT },
      ]);
      // The dialog outlived the term it was opened from, and closes once applied.
      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", { name: "Change the IRI of Customer" }),
        ).toBeNull(),
      );
    });

    it("keeps a refused IRI and the reason in its dialog, not in the page's notifications", async () => {
      const CLIENT = "http://e/o#Client";
      const why = `Change 1: ${CLIENT} already exists in the draft`;
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      studio.applyStudioChanges.mockRejectedValue(
        new ApiError(409, "InvalidChange", why, {
          detail: { code: "InvalidChange", message: why, opIndex: 0 },
        }),
      );
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      await chooseInspectorAction("Change IRI");
      const dialog = screen.getByRole("dialog", {
        name: "Change the IRI of Customer",
      });
      const input = within(dialog).getByLabelText(
        "New IRI",
      ) as HTMLInputElement;
      fireEvent.change(input, { target: { value: CLIENT } });
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Change IRI" }),
      );
      expect(await within(dialog).findByText(why)).toBeTruthy();
      // Said once, in the dialog: not also in the flash bar behind it.
      expect(screen.getAllByText(why)).toHaveLength(1);
      // Still open with what was typed, so the IRI can be fixed.
      expect(
        screen.getByRole("dialog", { name: "Change the IRI of Customer" }),
      ).toBe(dialog);
      expect(input.value).toBe(CLIENT);
    });

    it("closes the Change IRI dialog when another change came first, and the page says so", async () => {
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      studio.applyStudioChanges.mockRejectedValue(
        new ApiError(409, "DraftConflict", "moved", {
          detail: { code: "DraftConflict", revision: 5 },
        }),
      );
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      await chooseInspectorAction("Change IRI");
      const dialog = screen.getByRole("dialog", {
        name: "Change the IRI of Customer",
      });
      fireEvent.change(within(dialog).getByLabelText("New IRI"), {
        target: { value: "http://e/o#Client" },
      });
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Change IRI" }),
      );
      expect(await screen.findByText(conflictMessage())).toBeTruthy();
      expect(studio.getStudioDraft).toHaveBeenCalledTimes(2);
      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", { name: "Change the IRI of Customer" }),
        ).toBeNull(),
      );
    });

    it("deletes the class it shows through the page's dialog, from its Actions menu", async () => {
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      await chooseInspectorAction("Delete class");
      // The dialog of the graph's menu, which asks about the class's properties.
      const dialog = screen.getByRole("dialog", { name: "Delete Customer" });
      expect(
        within(dialog).getByText("Properties that use the class"),
      ).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", { name: "Delete Customer" }),
        ).toBeNull(),
      );
      expect(lastOps()).toStrictEqual([
        { op: "delete_class", iri: CUSTOMER, cascade: "detach" },
      ]);
      // The class left the draft, and so the Inspector.
      expect(
        screen.getByText(
          "Select a class in the graph, or find one below, to inspect and edit it.",
        ),
      ).toBeTruthy();
    });

    it("opens the page's Add relationship and Add subclass dialogs for the class it shows", async () => {
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      fireEvent.click(
        await screen.findByRole("button", { name: "Add relationship" }),
      );
      const relationship = screen.getByRole("dialog", {
        name: "Add a relationship from Customer",
      });
      expect(
        within(relationship).getByRole("combobox", { name: "Target class" }),
      ).toBeTruthy();
      fireEvent.click(
        within(relationship).getByRole("button", { name: "Cancel" }),
      );

      fireEvent.click(screen.getByRole("button", { name: "Add subclass" }));
      const subclass = screen.getByRole("dialog", {
        name: "Add a subclass of Customer",
      });
      fireEvent.change(within(subclass).getByLabelText("Label"), {
        target: { value: "VIP customer" },
      });
      fireEvent.click(within(subclass).getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", { name: "Add a subclass of Customer" }),
        ).toBeNull(),
      );
      expect(studio.applyStudioChanges).toHaveBeenCalledTimes(1);
      expect(lastOps()).toStrictEqual([
        { op: "add_class", label: "VIP customer", parents: [CUSTOMER] },
      ]);
    });

    describe("focus after the page's dialogs", () => {
      /** The element the Inspector moves the focus to: a term's title, or the empty Inspector. */
      function focusedInspectorSpot(): Element | null {
        const active = document.activeElement;
        return active?.hasAttribute("data-inspector-focus") ? active : null;
      }

      it("moves it to the empty Inspector once Delete class took the class and its Actions menu away", async () => {
        studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
        renderPage();
        fireEvent.click(await screen.findByText("select Customer"));
        await chooseInspectorAction("Delete class");
        const dialog = screen.getByRole("dialog", { name: "Delete Customer" });
        await userEvent
          .setup()
          .click(within(dialog).getByRole("button", { name: "Delete" }));
        await waitFor(() =>
          expect(focusedInspectorSpot()).toHaveTextContent(
            "Select a class in the graph, or find one below, to inspect and edit it.",
          ),
        );
      });

      it("moves it to the new class's title once Add subclass selected it", async () => {
        const VIP = "http://e/o#VipCustomer";
        studio.getStudioTerm.mockImplementation(
          async (_a: unknown, _n: unknown, _p: unknown, iri: string) =>
            iri === VIP
              ? {
                  ...CUSTOMER_TERM,
                  iri: VIP,
                  label: "VIP customer",
                  labels: [{ value: "VIP customer", lang: null }],
                }
              : CUSTOMER_TERM,
        );
        studio.applyStudioChanges.mockResolvedValue({
          ...RESULT,
          created: [VIP],
        });
        renderPage();
        fireEvent.click(await screen.findByText("select Customer"));
        const user = userEvent.setup();
        await user.click(
          await screen.findByRole("button", { name: "Add subclass" }),
        );
        const dialog = screen.getByRole("dialog", {
          name: "Add a subclass of Customer",
        });
        await user.type(within(dialog).getByLabelText("Label"), "VIP customer");
        await user.click(within(dialog).getByRole("button", { name: "Save" }));
        await waitFor(() =>
          expect(focusedInspectorSpot()).toHaveTextContent("VIP customer"),
        );
      });

      it("leaves it to the dialog, which gives it back to what opened it, when the class is still shown", async () => {
        studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
        renderPage();
        fireEvent.click(await screen.findByText("select Customer"));
        const user = userEvent.setup();
        const opener = await screen.findByRole("button", {
          name: "Add relationship",
        });
        await user.click(opener);
        const dialog = screen.getByRole("dialog", {
          name: "Add a relationship from Customer",
        });
        await user.click(
          within(dialog).getByRole("button", { name: "Cancel" }),
        );
        await waitFor(() => expect(document.activeElement).toBe(opener));
        // Delete class asked, then cancelled: the focus is on Actions again.
        await chooseInspectorAction("Delete class");
        await user.click(
          within(
            screen.getByRole("dialog", { name: "Delete Customer" }),
          ).getByRole("button", { name: "Cancel" }),
        );
        await waitFor(() =>
          expect(document.activeElement).toBe(
            screen.getByRole("button", { name: "Actions" }),
          ),
        );
      });
    });

    it("shows a saved change in the Inspector's lists with the revision it made", async () => {
      const PARTY = "http://e/o#Party";
      studio.getStudioDraft
        .mockResolvedValueOnce(draft())
        .mockResolvedValue(draft({ revision: 3 }));
      const reread = deferred<StudioTerm>();
      studio.getStudioTerm
        .mockResolvedValueOnce({
          ...CUSTOMER_TERM,
          parents: [{ iri: PARTY, label: "Party", declared: true }],
        })
        .mockReturnValueOnce(reread.promise);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      fireEvent.click(
        await screen.findByRole("button", { name: "Remove parent Party" }),
      );
      await waitFor(() =>
        expect(studio.getStudioTerm).toHaveBeenCalledTimes(2),
      );
      // The term of revision 3 is on its way: the page still shows revision 2, whole.
      expect(
        screen.getByText("Revision 2, built on v3, 2 classes"),
      ).toBeTruthy();
      expect(
        screen.getByRole("button", { name: "Remove parent Party" }),
      ).toBeTruthy();
      await act(async () => reread.resolve(CUSTOMER_TERM));
      expect(
        await screen.findByText("Revision 3, built on v3, 2 classes"),
      ).toBeTruthy();
      expect(
        screen.queryByRole("button", { name: "Remove parent Party" }),
      ).toBeNull();
      expect(studio.getStudioTerm).toHaveBeenCalledTimes(2);
    });

    it("shows the label an undo restores with its revision, and keeps what is typed after it", async () => {
      studio.undoStudioChange.mockResolvedValue(RESULT);
      studio.getStudioDraft
        .mockResolvedValueOnce(draft())
        .mockResolvedValue(draft({ revision: 3 }));
      const reread = deferred<StudioTerm>();
      studio.getStudioTerm
        .mockResolvedValueOnce({
          ...CUSTOMER_TERM,
          label: "Client",
          labels: [{ value: "Client", lang: null }],
        })
        .mockReturnValueOnce(reread.promise);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      const input = (await screen.findByRole("textbox", {
        name: "Label",
      })) as HTMLInputElement;
      expect(input.value).toBe("Client");
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      await waitFor(() =>
        expect(studio.getStudioTerm).toHaveBeenCalledTimes(2),
      );
      // Until the undone term is read the page shows revision 2, and nothing
      // can be typed: the label only reads, and keeps the focus.
      expect(
        screen.getByText("Revision 2, built on v3, 2 classes"),
      ).toBeTruthy();
      expect(input.readOnly).toBe(true);
      await act(async () => reread.resolve(CUSTOMER_TERM));
      expect(
        await screen.findByText("Revision 3, built on v3, 2 classes"),
      ).toBeTruthy();
      await waitFor(() => expect(input.readOnly).toBe(false));
      expect(input.value).toBe("Customer");
      fireEvent.change(input, { target: { value: "Customer account" } });
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 50));
      });
      expect(input.value).toBe("Customer account");
      expect(studio.getStudioTerm).toHaveBeenCalledTimes(2);
    });

    it("reads the term again only for a new revision, not for another focus", async () => {
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      await screen.findByRole("textbox", { name: "Label" });
      fireEvent.click(screen.getByText("focus Order"));
      await waitFor(() =>
        expect(studio.getStudioGraph).toHaveBeenCalledTimes(2),
      );
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 50));
      });
      expect(studio.getStudioTerm).toHaveBeenCalledTimes(1);
    });
  });

  it("shows the history on its tab and refreshes only the history", async () => {
    studio.listStudioHistory.mockResolvedValue({
      revision: 2,
      canUndo: true,
      canRedo: false,
      entries: [
        {
          revision: 2,
          kind: "apply",
          author: "alice",
          at: null,
          summary: ["Added class Return"],
          opCount: 1,
          target: null,
          warnings: [],
          active: true,
          undone: false,
        },
      ],
    });
    renderPage();
    fireEvent.click(await screen.findByRole("tab", { name: "History" }));
    expect(
      screen.getByRole("tab", { name: "History", selected: true }),
    ).toBeTruthy();
    expect(await screen.findByText("Added class Return")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Refresh history" }));
    await waitFor(() =>
      expect(studio.listStudioHistory).toHaveBeenCalledTimes(2),
    );
    expect(studio.getStudioDraft).toHaveBeenCalledTimes(1);
  });

  it("appends the older history page after the newest one", async () => {
    const entry = (revision: number, line: string) => ({
      revision,
      kind: "apply",
      author: "alice",
      at: null,
      summary: [line],
      opCount: 1,
      target: null,
      warnings: [],
      active: true,
      undone: false,
    });
    const page = { revision: 2, canUndo: true, canRedo: false };
    studio.listStudioHistory
      .mockResolvedValueOnce({
        ...page,
        entries: [entry(2, "Added class Return")],
        nextToken: "t-1",
      })
      .mockResolvedValueOnce({
        ...page,
        entries: [entry(1, "Added class Refund")],
      });
    renderPage();
    fireEvent.click(await screen.findByRole("tab", { name: "History" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Load older revisions" }),
    );
    expect(await screen.findByText("Added class Refund")).toBeTruthy();
    expect(screen.getByText("Added class Return")).toBeTruthy();
    expect(studio.listStudioHistory).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.anything(),
      expect.anything(),
      { nextToken: "t-1" },
    );
    expect(
      screen.queryByRole("button", { name: "Load older revisions" }),
    ).toBeNull();
  });

  describe("rebase", () => {
    it("says why Accept is off while the draft waits for the newer version, and keeps it focusable", async () => {
      studio.getStudioDraft.mockResolvedValue(
        draft({ rebaseRequired: true, headVersion: 4 }),
      );
      renderPage();
      await screen.findByText("A newer version was published");
      const accept = topBarAccept();
      expect(accept).toHaveAttribute("aria-disabled", "true");
      expect(accept).not.toHaveAttribute("disabled");
      expect(accept).toHaveAccessibleDescription(
        "A newer version was published. Update to the latest version first.",
      );
      // It opens no accept dialog, which would read the accept preview.
      fireEvent.click(accept);
      await act(async () => {});
      expect(studio.getStudioAcceptPreview).not.toHaveBeenCalled();
    });

    it("rebases, and offers to skip the ops that no longer apply", async () => {
      studio.getStudioDraft.mockResolvedValue(
        draft({ rebaseRequired: true, headVersion: 4 }),
      );
      studio.rebaseStudioDraft
        .mockRejectedValueOnce(
          new ApiError(409, "RebaseFailed", "1 op", {
            detail: {
              code: "RebaseFailed",
              revision: 2,
              failures: [
                {
                  opId: "3:0",
                  op: { op: "add_class", label: "Warehouse" },
                  error: "already exists",
                },
              ],
            },
          }),
        )
        .mockResolvedValueOnce({
          revision: 4,
          baseVersion: 4,
          replayed: 0,
          skipped: ["3:0"],
          canUndo: false,
          canRedo: false,
        });
      renderPage();
      expect(
        await screen.findByText("A newer version was published"),
      ).toBeTruthy();
      expect(isOff(topBarAccept())).toBe(true);
      fireEvent.click(
        screen.getByRole("button", { name: "Update to the latest version" }),
      );
      await waitFor(() =>
        expect(studio.rebaseStudioDraft).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          2,
          [],
        ),
      );
      expect(
        await screen.findByText(/add_class \(3:0\): already exists/),
      ).toBeTruthy();
      fireEvent.click(
        screen.getByRole("button", {
          name: "Update without the checked changes",
        }),
      );
      await waitFor(() =>
        expect(studio.rebaseStudioDraft).toHaveBeenLastCalledWith(
          api,
          "ns",
          "p-1",
          2,
          ["3:0"],
        ),
      );
      expect(await screen.findByText(/Updated to v4/)).toBeTruthy();
    });

    it("keeps the ops it skipped listed and ticked when the retry fails on another op", async () => {
      const failure = (opId: string, label: string) => ({
        opId,
        op: { op: "add_class", label },
        error: "already exists",
      });
      const failed = (...failures: ReturnType<typeof failure>[]) =>
        new ApiError(409, "RebaseFailed", "ops", {
          detail: { code: "RebaseFailed", revision: 2, failures },
        });
      studio.getStudioDraft.mockResolvedValue(
        draft({ rebaseRequired: true, headVersion: 4 }),
      );
      studio.rebaseStudioDraft
        .mockRejectedValueOnce(failed(failure("3:0", "Warehouse")))
        // The skipped op is not replayed, so only the new failure is reported.
        .mockRejectedValueOnce(failed(failure("4:0", "Depot")))
        .mockResolvedValueOnce({
          revision: 4,
          baseVersion: 4,
          replayed: 0,
          skipped: ["3:0", "4:0"],
          canUndo: false,
          canRedo: false,
        });
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", {
          name: "Update to the latest version",
        }),
      );
      expect(
        await screen.findByText(/add_class \(3:0\): already exists/),
      ).toBeTruthy();
      fireEvent.click(
        screen.getByRole("button", {
          name: "Update without the checked changes",
        }),
      );
      await waitFor(() =>
        expect(studio.rebaseStudioDraft).toHaveBeenLastCalledWith(
          api,
          "ns",
          "p-1",
          2,
          ["3:0"],
        ),
      );
      // Both ops are listed, and both stay ticked.
      expect(
        await screen.findByText(/add_class \(4:0\): already exists/),
      ).toBeTruthy();
      expect(
        screen.getByText(/add_class \(3:0\): already exists/),
      ).toBeTruthy();
      const ticked = screen
        .getAllByRole("checkbox")
        .map((c) => (c as HTMLInputElement).checked);
      expect(ticked).toEqual([true, true]);
      fireEvent.click(
        screen.getByRole("button", {
          name: "Update without the checked changes",
        }),
      );
      await waitFor(() =>
        expect(studio.rebaseStudioDraft).toHaveBeenLastCalledWith(
          api,
          "ns",
          "p-1",
          2,
          ["3:0", "4:0"],
        ),
      );
      expect(await screen.findByText(/Updated to v4/)).toBeTruthy();
    });

    it("says when there is nothing to rebase and stops asking", async () => {
      // The accept asked for a rebase, but someone rebased the draft meanwhile.
      acceptProposal.mockRejectedValue(
        new ApiError(409, "RebaseRequired", REBASE_REQUIRED, {
          detail: { code: "RebaseRequired", baseVersion: 3, headVersion: 4 },
        }),
      );
      studio.rebaseStudioDraft.mockRejectedValue(
        new ApiError(409, "NothingToRebase", "already on v3", {
          detail: { code: "NothingToRebase", message: "already on v3" },
        }),
      );
      renderPage();
      await acceptInDialog();
      fireEvent.click(
        await screen.findByRole("button", {
          name: "Update to the latest version",
        }),
      );
      expect(
        await screen.findByText(
          "The draft is already built on the newest version.",
        ),
      ).toBeTruthy();
      await waitFor(() => expect(topBarAccept().disabled).toBe(false));
      expect(screen.queryByText("A newer version was published")).toBeNull();
    });
  });

  describe("accept", () => {
    /** The deployment of v4 the accept started (GET .../deployments/d-1). */
    function deployment(status: string, extra: Record<string, unknown> = {}) {
      return {
        deploymentId: "d-1",
        version: 4,
        status,
        partial: false,
        progress: {},
        ...extra,
      };
    }

    /** The flash bar's notices of `type`. */
    function noticesOfType(type: "success" | "warning" | "info" | "error") {
      return createWrapper().findFlashbar()?.findItemsByType(type) ?? [];
    }

    /** Whether the notice shows a step still running. */
    function noticeLoading(): boolean {
      return createWrapper(onlyNotice().getElement()).findSpinner() !== null;
    }

    it("accepts the reviewed revision and reports the published version", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      acceptProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepting",
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(topBarAccept());
      const dialog = screen.getByRole("dialog", { name: /^Publish as / });
      expect(
        await within(dialog).findByText("Classes removed (1)"),
      ).toBeTruthy();
      expect(
        within(dialog).getByText(/Customers \(uses Customer\)/),
      ).toBeTruthy();
      // The held deployment is made on the Versions tab, which it links.
      const held = within(dialog).getByText(
        /^An automatic deployment is held until you deploy this version from/,
      );
      expect(held.textContent).toContain(
        "An automatic deployment is held until you deploy this version from Ontology › Induction › Versions and acknowledge them.",
      );
      expect(
        within(held)
          .getByRole("link", { name: "Ontology › Induction › Versions" })
          .getAttribute("href"),
      ).toBe(VERSIONS_TAB);
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepted",
        published_version: 4,
        metadata: { label: "Shipping" },
      });
      fireEvent.click(
        within(dialog).getByRole("button", { name: /^Accept and publish/ }),
      );
      await waitFor(() =>
        expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
          deploy: true,
          expectedRevision: 2,
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2100);
      });
      await screen.findByRole("link", { name: "v4" });
      expectPublishedV4(noticeContent());
    });

    /**
     * Accepts in the dialog, with Deploy immediately as `deploy` says, and
     * lets the first poll of the proposal read it accepted as v4 with each of
     * `fresh` in turn (the last one stays).
     */
    async function acceptReturning(
      fresh: Record<string, unknown>[],
      { deploy = true }: { deploy?: boolean } = {},
    ) {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      acceptProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepting",
      });
      const view = renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(topBarAccept());
      const dialog = screen.getByRole("dialog", { name: /^Publish as / });
      await within(dialog).findByText("Classes removed (1)");
      if (!deploy)
        fireEvent.click(
          within(dialog).getByRole("checkbox", { name: "Deploy immediately" }),
        );
      const accepted = {
        proposal_id: "p-1",
        status: "accepted",
        published_version: 4,
        metadata: { label: "Shipping" },
      };
      for (const f of fresh)
        getProposal.mockResolvedValueOnce({ ...accepted, ...f });
      getProposal.mockResolvedValue({
        ...accepted,
        ...fresh[fresh.length - 1],
      });
      fireEvent.click(
        within(dialog).getByRole("button", { name: /^Accept and publish/ }),
      );
      await advance(2100);
      return view;
    }

    it("says where to deploy the version when the accept asked for no deployment", async () => {
      await acceptReturning([{}], { deploy: false });
      expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
        deploy: false,
        expectedRevision: 2,
      });
      expect(noticeContent().textContent).toBe(
        "Published as version v4. Deploy it from Ontology › Induction › Versions.",
      );
      // The version links its own page, and the deployment the Versions tab.
      expectPublishedV4(noticeContent());
      expect(
        within(noticeContent())
          .getByRole("link", { name: "Ontology › Induction › Versions" })
          .getAttribute("href"),
      ).toBe(VERSIONS_TAB);
      expect(noticesOfType("success")).toHaveLength(1);
      await advance(60_000);
      expect(getOntologyDeployment).not.toHaveBeenCalled();
    });

    it("says when the deployment the accept asked for was held", async () => {
      await acceptReturning([
        {
          auto_deploy_held: {
            reason: "BREAKING_METRICS",
            metrics: [
              { metricId: "m-1", name: "visit_count", missingClassIri: "x" },
            ],
          },
        },
      ]);
      expect(noticeContent().textContent).toBe(
        "Published as version v4, but not deployed. Deploying would break governed metrics: visit_count. Review the impact, then open this version from Ontology › Induction › Versions and deploy it.",
      );
      expect(
        within(noticeContent())
          .getByRole("link", { name: "v4" })
          .getAttribute("href"),
      ).toBe(VERSION_4_PAGE);
      expect(
        within(noticeContent())
          .getByRole("link", { name: "Ontology › Induction › Versions" })
          .getAttribute("href"),
      ).toBe(VERSIONS_TAB);
      expect(noticesOfType("warning")).toHaveLength(1);
      await advance(60_000);
      expect(getOntologyDeployment).not.toHaveBeenCalled();
    });

    it("says where to look when the accept worker did not record the deployment in time", async () => {
      await acceptReturning([{}]);
      expect(
        within(noticeContent()).getByText(
          "Waiting for the deployment to start…",
        ),
      ).toBeTruthy();
      await advance(30_000 + 2100);
      expect(noticeContent().textContent).toBe(
        "Published as version v4. Deployment requested. Check Ontology › Induction › Versions for its status.",
      );
      expectPublishedV4(noticeContent());
      expect(
        within(noticeContent())
          .getByRole("link", { name: "Ontology › Induction › Versions" })
          .getAttribute("href"),
      ).toBe(VERSIONS_TAB);
      expect(noticesOfType("info")).toHaveLength(1);
      expect(noticeLoading()).toBe(false);
      expect(getOntologyDeployment).not.toHaveBeenCalled();
    });

    it("follows the deployment once the accept worker records it", async () => {
      getOntologyDeployment.mockResolvedValue(deployment("DEPLOYING"));
      await acceptReturning([{}, { auto_deploy_id: "d-1" }]);
      let content = noticeContent();
      expectPublishedV4(content);
      expect(
        within(content).getByText("Waiting for the deployment to start…"),
      ).toBeTruthy();
      // Nothing to follow yet: only the published version links, to its page.
      expect(
        within(content).queryAllByRole("link", { name: "View versions" }),
      ).toHaveLength(0);
      expect(noticeLoading()).toBe(true);
      await advance(2100);
      content = noticeContent();
      expectPublishedV4(content);
      expect(within(content).getByText("Deploying v4…")).toBeTruthy();
      expect(
        within(content)
          .getAllByRole("link", { name: "View versions" })
          .map((link) => link.getAttribute("href")),
      ).toEqual([VERSIONS_TAB]);
      await advance(2100);
      expect(getOntologyDeployment).toHaveBeenCalledWith(api, "ns", "d-1");
    });

    it("follows the deployment until it is deployed, in one flash with a link at each step", async () => {
      getOntologyDeployment
        .mockResolvedValueOnce(deployment("DEPLOYING"))
        .mockResolvedValue(deployment("DEPLOYED"));
      await acceptReturning([{ auto_deploy_id: "d-1" }]);
      expect(within(noticeContent()).getByText("Deploying v4…")).toBeTruthy();
      expect(noticesOfType("info")).toHaveLength(1);
      expect(noticeLoading()).toBe(true);

      // The deployment runs, then ends: the draft is read again.
      await advance(2100);
      expect(getOntologyDeployment).toHaveBeenCalledWith(api, "ns", "d-1");
      expect(within(noticeContent()).getByText("Deploying v4…")).toBeTruthy();
      const graphReads = studio.getStudioGraph.mock.calls.length;
      await advance(2100);
      const content = noticeContent();
      expectPublishedV4(content);
      expect(
        within(content).getByText(
          "v4 is deployed. Database queries use this version within a few minutes.",
        ),
      ).toBeTruthy();
      // The version links its own page, and the deployment the Versions tab.
      expect(
        within(content)
          .getAllByRole("link")
          .map((link) => link.getAttribute("href")),
      ).toEqual([VERSION_4_PAGE, VERSIONS_TAB]);
      expect(studio.getStudioGraph.mock.calls.length).toBeGreaterThan(
        graphReads,
      );
      expect(noticesOfType("success")).toHaveLength(1);
      expect(noticeLoading()).toBe(false);

      // Nothing is left to follow.
      const deployedReads = studio.getStudioGraph.mock.calls.length;
      await advance(60_000);
      expect(studio.getStudioGraph).toHaveBeenCalledTimes(deployedReads);
      expect(getOntologyDeployment).toHaveBeenCalledTimes(2);
    });

    it("shows a failed deployment with its error, and follows nothing after it", async () => {
      getOntologyDeployment.mockResolvedValue(
        deployment("DEPLOY_FAILED", { error: "RuntimeError: boom" }),
      );
      await acceptReturning([{ auto_deploy_id: "d-1" }]);
      await advance(2100);
      const content = noticeContent();
      expect(
        within(content).getByText(
          "The deployment of v4 failed. RuntimeError: boom",
        ),
      ).toBeTruthy();
      expect(
        within(content).getAllByRole("link", { name: "View versions" }),
      ).toHaveLength(1);
      expect(noticesOfType("error")).toHaveLength(1);
      await advance(60_000);
      expect(getOntologyDeployment).toHaveBeenCalledTimes(1);
    });

    it("says the deployment is still running once the flash stops waiting for it", async () => {
      getOntologyDeployment.mockResolvedValue(deployment("DEPLOYING"));
      await acceptReturning([{ auto_deploy_id: "d-1" }]);
      await advance(10 * 60_000 + 2100);
      const content = noticeContent();
      expect(
        within(content).getByText("The deployment of v4 is still running."),
      ).toBeTruthy();
      expect(
        within(content).getAllByRole("link", { name: "View versions" }),
      ).toHaveLength(1);
      expect(noticesOfType("info")).toHaveLength(1);
      expect(noticeLoading()).toBe(false);
      const reads = getOntologyDeployment.mock.calls.length;
      await advance(60_000);
      expect(getOntologyDeployment).toHaveBeenCalledTimes(reads);
    });

    it("stops following once the flash is dismissed", async () => {
      getOntologyDeployment.mockResolvedValue(deployment("DEPLOYING"));
      await acceptReturning([{ auto_deploy_id: "d-1" }]);
      await advance(2100);
      expect(getOntologyDeployment).toHaveBeenCalledTimes(1);
      act(() => onlyNotice().findDismissButton()!.click());
      expect(createWrapper().findFlashbar()).toBeNull();
      await advance(60_000);
      expect(getOntologyDeployment).toHaveBeenCalledTimes(1);
      expect(createWrapper().findFlashbar()).toBeNull();
    });

    it("stops following when the page closes", async () => {
      getOntologyDeployment.mockResolvedValue(deployment("DEPLOYING"));
      const view = await acceptReturning([{ auto_deploy_id: "d-1" }]);
      await advance(2100);
      expect(getOntologyDeployment).toHaveBeenCalledTimes(1);
      view.unmount();
      await advance(60_000);
      expect(getOntologyDeployment).toHaveBeenCalledTimes(1);
    });

    it("shows the fixed message when breaking metrics could not be checked", async () => {
      const unchecked =
        "Breaking metrics could not be checked; the graph database may be unreachable.";
      studio.getStudioAcceptPreview.mockResolvedValue({
        ...PREVIEW,
        breakingMetrics: [],
        breakingMetricsError: unchecked,
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(topBarAccept());
      const dialog = screen.getByRole("dialog", { name: /^Publish as / });
      expect(await within(dialog).findByText(unchecked)).toBeTruthy();
    });

    it("offers the rebase the accept preview found once the dialog is dismissed", async () => {
      studio.getStudioAcceptPreview.mockResolvedValue({
        ...PREVIEW,
        rebaseRequired: true,
        headVersion: 4,
      });
      renderPage();
      await screen.findByText(TITLE);
      expect(screen.queryByText("A newer version was published")).toBeNull();
      fireEvent.click(topBarAccept());
      const dialog = screen.getByRole("dialog", { name: /^Publish as / });
      expect(
        await within(dialog).findByText("Update to the latest version first"),
      ).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(screen.getByText("A newer version was published")).toBeTruthy();
      expect(screen.getByText(NEWER_V4)).toBeTruthy();
      expect(
        screen.getByRole("button", { name: "Update to the latest version" }),
      ).toBeTruthy();
      expect(isOff(topBarAccept())).toBe(true);
    });

    it("reloads when the accept preview is of a newer revision", async () => {
      studio.getStudioDraft
        .mockResolvedValueOnce(draft())
        .mockResolvedValue(draft({ revision: 3 }));
      studio.getStudioAcceptPreview.mockResolvedValue({
        ...PREVIEW,
        revision: 3,
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(topBarAccept());
      expect(
        await screen.findByText("Revision 3, built on v3, 2 classes"),
      ).toBeTruthy();
      // The dialog reviews revision 3 now.
      expect(
        within(screen.getByRole("dialog", { name: /^Publish as / })).getByText(
          "Draft revision 3",
        ),
      ).toBeTruthy();
      // The preview of revision 3 then matches: no further reload.
      await waitFor(() =>
        expect(studio.getStudioAcceptPreview).toHaveBeenCalledTimes(2),
      );
      expect(studio.getStudioDraft).toHaveBeenCalledTimes(2);
    });

    it("reloads when another change landed before the accept", async () => {
      acceptProposal.mockRejectedValue(
        new ApiError(409, "DraftConflict", "moved", {
          detail: { code: "DraftConflict", message: "moved", revision: 3 },
        }),
      );
      renderPage();
      await acceptInDialog();
      expect(await screen.findByText(conflictMessage())).toBeTruthy();
      expect(studio.getStudioDraft).toHaveBeenCalledTimes(2);
      expect(screen.queryByText(ACCEPTED_FIRST)).toBeNull();
    });

    describe("when another accept took the draft first", () => {
      const ACCEPTING = {
        proposal_id: "p-1",
        status: "accepting",
        metadata: { label: "Shipping" },
      };
      const ACCEPTED_AS_V7 = {
        proposal_id: "p-1",
        status: "accepted",
        published_version: 7,
        metadata: { label: "Shipping" },
      };

      /** The other accept flips the proposal as this page's accept arrives, which `error` refuses. */
      function refusedForAnotherAccept(error: ApiError) {
        acceptProposal.mockImplementation(async () => {
          getProposal.mockResolvedValue(ACCEPTING);
          studio.getStudioDraft.mockResolvedValue(
            draft({ status: "accepting", editable: false }),
          );
          throw error;
        });
      }

      /** That accept publishes v7. */
      function otherAcceptPublishes() {
        getProposal.mockResolvedValue(ACCEPTED_AS_V7);
        studio.getStudioDraft.mockResolvedValue(
          draft({ status: "accepted", editable: false }),
        );
      }

      it.each([
        [
          "the flip it lost, as a draft conflict at the revision it sent",
          new ApiError(409, "DraftConflict", "moved", {
            detail: {
              code: "DraftConflict",
              message:
                "Another change was applied first; the draft is now at revision 2.",
              revision: 2,
            },
          }),
        ],
        [
          "the flip it lost, as a proposal no longer editable",
          new ApiError(
            409,
            "ProposalNotEditable",
            "The proposal is accepting; its draft can no longer change",
            {
              detail: {
                code: "ProposalNotEditable",
                message:
                  "The proposal is accepting; its draft can no longer change",
                status: "accepting",
              },
            },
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
        "says so after %s, and shows the version that accept published once it ends",
        async (_, error) => {
          vi.useFakeTimers({ shouldAdvanceTime: true });
          refusedForAnotherAccept(error);
          renderPage();
          await acceptInDialog();
          expect(await screen.findByText(ACCEPTED_FIRST)).toBeTruthy();
          expect(noticesOfType("info")).toHaveLength(1);
          expect(screen.queryByText(conflictMessage())).toBeNull();
          expect(
            screen.queryByText(
              /its draft can no longer change|Accept already in progress/,
            ),
          ).toBeNull();
          // Read-only while that accept runs.
          expect(screen.getByText(READ_ONLY_WHILE_ACCEPTING)).toBeTruthy();
          expect(
            screen.queryByRole("button", { name: /^Accept( and publish|$)/ }),
          ).toBeNull();

          // It ends: the page reads it on its own, without a reload by the user.
          otherAcceptPublishes();
          await advance(3100);
          expect(
            await screen.findByText(
              "This proposal was accepted as v7. The draft can't be changed.",
            ),
          ).toBeTruthy();
          expect(
            screen.getByRole("link", { name: "View v7" }).getAttribute("href"),
          ).toBe("/namespaces/ns/ontology/versions/7");
          expect(acceptProposal).toHaveBeenCalledTimes(1);
        },
      );

      it("follows an accept that runs when the page opens until it publishes, then reads nothing more", async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        getProposal.mockResolvedValue(ACCEPTING);
        studio.getStudioDraft.mockResolvedValue(
          draft({ status: "accepting", editable: false }),
        );
        renderPage();
        expect(await screen.findByText(READ_ONLY_WHILE_ACCEPTING)).toBeTruthy();
        // Still running at the next read: the draft is not read again.
        await advance(3100);
        expect(getProposal.mock.calls.length).toBeGreaterThanOrEqual(2);
        expect(studio.getStudioDraft).toHaveBeenCalledTimes(1);
        otherAcceptPublishes();
        await advance(3100);
        expect(
          await screen.findByText(
            "This proposal was accepted as v7. The draft can't be changed.",
          ),
        ).toBeTruthy();
        const reads = getProposal.mock.calls.length;
        await advance(30_000);
        expect(getProposal).toHaveBeenCalledTimes(reads);
      });

      it("says why an accept that ran elsewhere failed, and takes edits again", async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        getProposal.mockResolvedValue(ACCEPTING);
        studio.getStudioDraft.mockResolvedValue(
          draft({ status: "accepting", editable: false }),
        );
        renderPage();
        await screen.findByText(READ_ONLY_WHILE_ACCEPTING);
        getProposal.mockResolvedValue({
          proposal_id: "p-1",
          status: "accept_failed",
          accept_error: "ingest failed",
          metadata: { label: "Shipping" },
        });
        studio.getStudioDraft.mockResolvedValue(
          draft({ status: "accept_failed" }),
        );
        await advance(3100);
        expect(await screen.findByText("ingest failed")).toBeTruthy();
        expect(noticesOfType("error")).toHaveLength(1);
        await waitFor(() => expect(isOff(topBarAccept())).toBe(false));
        expect(screen.queryByText(READ_ONLY_WHILE_ACCEPTING)).toBeNull();
      });
    });

    it("asks for a rebase when a newer version was published first", async () => {
      acceptProposal.mockRejectedValue(
        new ApiError(409, "RebaseRequired", REBASE_REQUIRED, {
          detail: {
            code: "RebaseRequired",
            message: REBASE_REQUIRED,
            baseVersion: 3,
            headVersion: 4,
          },
        }),
      );
      studio.rebaseStudioDraft.mockResolvedValue({
        revision: 3,
        baseVersion: 4,
        replayed: 1,
        skipped: [],
        canUndo: false,
        canRedo: false,
      });
      renderPage();
      await acceptInDialog();
      expect(
        await screen.findByText("A newer version was published"),
      ).toBeTruthy();
      expect(screen.getByText(NEWER_V4)).toBeTruthy();
      expect(isOff(topBarAccept())).toBe(true);
      fireEvent.click(
        screen.getByRole("button", { name: "Update to the latest version" }),
      );
      await waitFor(() =>
        expect(studio.rebaseStudioDraft).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          2,
          [],
        ),
      );
      await waitFor(() =>
        expect(screen.queryByText("A newer version was published")).toBeNull(),
      );
    });

    it("offers a rebase when the publish found a newer version", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      acceptProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepting",
      });
      renderPage();
      await acceptInDialog();
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accept_failed",
        accept_error:
          "The designer draft was built on v3, but the newest version is v4; update the draft to the latest version in the Ontology designer and accept again.",
        accept_progress: {
          step: "publish",
          state: "failed",
          code: "RebaseRequired",
        },
        metadata: { label: "Shipping" },
      });
      studio.getStudioDraft.mockResolvedValue(
        draft({
          status: "accept_failed",
          rebaseRequired: true,
          headVersion: 4,
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2100);
      });
      expect(
        await screen.findByText(/the newest version is v4; update the draft/),
      ).toBeTruthy();
      expect(screen.getByText("A newer version was published")).toBeTruthy();
      expect(
        screen.getByRole("button", { name: "Update to the latest version" }),
      ).toBeTruthy();
    });

    it("trusts the failure code only while the accept is failed", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      acceptProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepting",
      });
      renderPage();
      await acceptInDialog();
      // The older failure shape (pending + accept_error) with a code an
      // earlier failed accept left behind.
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "pending",
        accept_error: "ingest failed",
        accept_progress: {
          step: "publish",
          state: "failed",
          code: "RebaseRequired",
        },
        metadata: { label: "Shipping" },
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2100);
      });
      expect(await screen.findByText("ingest failed")).toBeTruthy();
      expect(screen.queryByText("A newer version was published")).toBeNull();
      expect(topBarAccept().disabled).toBe(false);
    });

    it.each([
      [
        "a designer error",
        new ApiError(
          422,
          "ExpectedRevisionRequired",
          "Accept it with the expectedRevision you reviewed.",
          {
            detail: {
              code: "ExpectedRevisionRequired",
              message: "Accept it with the expectedRevision you reviewed.",
            },
          },
        ),
        "Accept it with the expectedRevision you reviewed.",
      ],
      [
        "an accept error with a plain detail",
        new ApiError(
          409,
          "UNKNOWN_ERROR",
          "Accept already in progress for this proposal",
          { detail: "Accept already in progress for this proposal" },
        ),
        "Accept already in progress for this proposal",
      ],
      [
        "a request the engine could not parse",
        new ApiError(
          422,
          "UNKNOWN_ERROR",
          'API POST /accept failed (422): {"detail":[{"loc":["body"]}]}',
          { detail: [{ loc: ["body"], msg: "bad", type: "value_error" }] },
        ),
        "The request failed (HTTP 422). Reload the page and try again.",
      ],
    ])("shows why the accept was refused: %s", async (_, error, shown) => {
      acceptProposal.mockRejectedValue(error);
      renderPage();
      await acceptInDialog();
      expect(await screen.findByText(shown)).toBeTruthy();
      expect(screen.queryByText(/API POST/)).toBeNull();
    });
  });

  describe("a proposal not open in the designer", () => {
    it("offers to open a proposal that is not open in the designer yet", async () => {
      studio.getStudioDraft
        .mockRejectedValueOnce(
          new ApiError(404, "StudioDraftNotOpen", "not open", {
            detail: { code: "StudioDraftNotOpen" },
          }),
        )
        .mockResolvedValue(draft({ revision: 0 }));
      studio.openStudioDraft.mockResolvedValue(draft({ revision: 0 }));
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", {
          name: "Open in Ontology designer",
        }),
      );
      await waitFor(() =>
        expect(studio.openStudioDraft).toHaveBeenCalledWith(api, "ns", "p-1"),
      );
      expect(await screen.findByText(/Revision 0/)).toBeTruthy();
    });

    it("cannot open a proposal that left review", async () => {
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepted",
        metadata: { label: "Shipping" },
      });
      studio.getStudioDraft.mockRejectedValue(
        new ApiError(404, "StudioDraftNotOpen", "not open", {
          detail: { code: "StudioDraftNotOpen" },
        }),
      );
      renderPage();
      const open = (await screen.findByRole("button", {
        name: "Open in Ontology designer",
      })) as HTMLButtonElement;
      expect(open.disabled).toBe(true);
    });

    it("names the status of a proposal that left review in Japanese", async () => {
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "cancelled",
        metadata: { label: "Shipping" },
      });
      studio.getStudioDraft.mockRejectedValue(
        new ApiError(404, "StudioDraftNotOpen", "not open", {
          detail: { code: "StudioDraftNotOpen" },
        }),
      );
      try {
        renderPageInJapanese();
        expect(
          await screen.findByText(
            "この提案の状態は「キャンセル済み」です。オントロジーデザイナーで開けるのは、レビュー待ちまたは更新済みの提案か、承認に失敗した提案だけです。",
          ),
        ).toBeTruthy();
      } finally {
        window.localStorage.clear();
        document.documentElement.lang = "";
      }
    });
  });

  describe("on a read-only draft", () => {
    beforeEach(() => {
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepted",
        published_version: 4,
        metadata: { label: "Shipping" },
      });
      studio.getStudioDraft.mockResolvedValue(
        draft({ editable: false, status: "accepted" }),
      );
    });

    it("names a proposal with no label by its id, read-only", async () => {
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "accepted",
        published_version: 4,
        metadata: {},
      });
      renderPage();
      expect(
        await screen.findByRole("heading", {
          level: 1,
          name: "Ontology designer (read-only): Proposal p-1",
        }),
      ).toBeTruthy();
    });

    it("is a review view: says what the proposal was accepted as, and links that version", async () => {
      renderPage();
      expect(
        await screen.findByRole("heading", {
          level: 1,
          name: "Ontology designer (read-only): Shipping (p-1)",
        }),
      ).toBeTruthy();
      expect(
        screen.getByText(
          "This proposal was accepted as v4. The draft can't be changed.",
        ),
      ).toBeTruthy();
      expect(
        screen.getByRole("link", { name: "View v4" }).getAttribute("href"),
      ).toBe(VERSION_4_PAGE);
      expect(screen.queryByText(/its draft is read-only/)).toBeNull();
    });

    it("leaves out the controls that only edit", async () => {
      renderPage();
      await screen.findByText(
        "This proposal was accepted as v4. The draft can't be changed.",
      );
      for (const name of ["Undo", "Redo", "Accept"])
        expect(screen.queryByRole("button", { name })).toBeNull();
      // What reads and what moves around stay.
      expect(
        screen.getByRole("button", { name: "Back to proposal" }),
      ).toBeTruthy();
      expect(screen.getByRole("button", { name: "Full screen" })).toBeTruthy();
      expect(screen.getByText("read-only graph")).toBeTruthy();
      expect(
        screen.getByText(
          "Inspect the class selected in the graph, its attributes and its relationships.",
        ),
      ).toBeTruthy();
      expect(
        screen.getByText(
          "Select a class in the graph, or find one below, to inspect it.",
        ),
      ).toBeTruthy();
      // Several classes: nothing to delete or merge.
      fireEvent.click(screen.getByText("select all"));
      expect(await screen.findByText("2 classes selected")).toBeTruthy();
      expect(
        screen.queryByRole("button", { name: "Delete selected" }),
      ).toBeNull();
      expect(screen.queryByRole("button", { name: "Merge…" })).toBeNull();
    });

    it("runs no full validation of the draft, as the proposal page runs no Validate, and says why", async () => {
      studio.getStudioChecks.mockResolvedValue({
        revision: 2,
        instant: {
          findings: [],
          counts: { error: 0, warning: 0, info: 0 },
          truncated: false,
        },
        data: {
          tables: { checked: false, missing: [], error: null },
          metrics: { breaking: [], error: null },
        },
      });
      renderPage();
      fireEvent.click(await screen.findByRole("tab", { name: "Checks" }));
      fireEvent.click(await screen.findByText("Full validation"));
      const run = screen.getByRole("button", { name: "Run full validation" });
      expect(isOff(run)).toBe(true);
      expect(run).toHaveAccessibleDescription(
        "This proposal was accepted as v4.",
      );
      fireEvent.click(run);
      expect(validateProposal).not.toHaveBeenCalled();
    });

    it("offers no edit in the Inspector, also to a role that only reads", async () => {
      access.canManage = false;
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      expect(
        await screen.findByText(
          "This term is read-only here: the draft cannot change, or the term belongs to another ontology.",
        ),
      ).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Actions" })).toBeNull();
      expect(
        screen.queryByText("Your role on this namespace does not allow this."),
      ).toBeNull();
    });

    it("shows the conversation without the message box", async () => {
      studio.listStudioEvents.mockResolvedValue({
        events: [],
        lastSeq: 0,
        more: false,
        turn: null,
      });
      studio.listStudioChangeSets.mockResolvedValue({
        revision: 2,
        changeSets: [],
      });
      renderPage();
      fireEvent.click(await screen.findByRole("tab", { name: "Chat" }));
      expect(
        await screen.findByText("No messages were sent on this draft."),
      ).toBeTruthy();
      expect(screen.queryByLabelText("Message to the assistant")).toBeNull();
    });

    it("says a cancelled proposal's draft is read-only, with nothing to view", async () => {
      getProposal.mockResolvedValue({
        proposal_id: "p-1",
        status: "cancelled",
        metadata: { label: "Shipping" },
      });
      studio.getStudioDraft.mockResolvedValue(
        draft({ editable: false, status: "cancelled" }),
      );
      renderPage();
      expect(
        await screen.findByText(
          "This proposal is cancelled; its draft is read-only.",
        ),
      ).toBeTruthy();
      expect(
        screen.getByRole("heading", {
          level: 1,
          name: "Ontology designer (read-only): Shipping (p-1)",
        }),
      ).toBeTruthy();
      expect(screen.queryByRole("link", { name: /^View v/ })).toBeNull();
      expect(
        screen.queryByRole("button", { name: /^Accept( and publish|$)/ }),
      ).toBeNull();
      // Nor does its draft take a full validation.
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      fireEvent.click(await screen.findByText("Full validation"));
      expect(
        screen.getByRole("button", { name: "Run full validation" }),
      ).toHaveAccessibleDescription(
        "This proposal is cancelled; its draft is read-only.",
      );
    });
  });

  it("names the status of a read-only draft in Japanese", async () => {
    studio.getStudioDraft.mockResolvedValue(
      draft({ editable: false, status: "accepted" }),
    );
    try {
      renderPageInJapanese();
      expect(
        await screen.findByText(
          "この提案の状態は「承認済み」のため、ドラフトは読み取り専用です。",
        ),
      ).toBeTruthy();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });

  describe("Chat tab", () => {
    const CHANGE_SET = {
      changeSetId: "cs-1",
      turnId: "t-1",
      status: "pending" as const,
      createdAt: null,
      createdRevision: 2,
      createdBy: "alice",
      rationale: "Suppliers appear in the contracts",
      ops: [{ op: "add_class" as const, label: "Supplier" }],
      summary: ["Added class Supplier"],
      warnings: [],
      diffCounts: null,
      appliedRevision: null,
      appliedOpIndexes: null,
      appliedBy: null,
      appliedAt: null,
      discardedBy: null,
      discardedAt: null,
      stale: null,
    };

    beforeEach(() => {
      studio.listStudioEvents.mockResolvedValue({
        events: [
          {
            seq: 1,
            turnId: "t-1",
            at: null,
            type: "user_message",
            text: "Add suppliers",
            author: "alice",
            selection: [],
          },
          {
            seq: 2,
            turnId: "t-1",
            at: null,
            type: "change_set",
            changeSetId: "cs-1",
            opSummaries: ["Added class Supplier"],
          },
        ],
        lastSeq: 2,
        more: false,
        turn: {
          turnId: "t-1",
          status: "completed",
          author: "alice",
          startedAt: null,
          endedAt: null,
        },
      });
      studio.listStudioChangeSets.mockResolvedValue({
        revision: 2,
        changeSets: [CHANGE_SET],
      });
    });

    async function openChat() {
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      return screen.findByText("Suppliers appear in the contracts");
    }

    it("applies a change set through the page's write path", async () => {
      studio.applyStudioChangeSet.mockResolvedValue({
        ...RESULT,
        changeSet: { ...CHANGE_SET, status: "applied", appliedRevision: 3 },
      });
      renderPage();
      await openChat();
      const draftReads = studio.getStudioDraft.mock.calls.length;
      fireEvent.click(screen.getByRole("button", { name: "Apply all" }));
      await waitFor(() =>
        expect(studio.applyStudioChangeSet).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          "cs-1",
          2,
          null,
        ),
      );
      await waitFor(() =>
        expect(studio.getStudioDraft.mock.calls.length).toBeGreaterThan(
          draftReads,
        ),
      );
    });

    it("reloads after a conflicting apply and says so", async () => {
      studio.applyStudioChangeSet.mockRejectedValue(
        new ApiError(409, "DraftConflict", "moved", {
          detail: { code: "DraftConflict", message: "moved", revision: 3 },
        }),
      );
      renderPage();
      await openChat();
      fireEvent.click(screen.getByRole("button", { name: "Apply all" }));
      expect(await screen.findByText(conflictMessage())).toBeTruthy();
    });

    it("shows why a change set no longer applies on its card", async () => {
      studio.applyStudioChangeSet.mockRejectedValue(
        new ApiError(409, "ChangeSetStale", "stale", {
          detail: {
            code: "ChangeSetStale",
            message:
              "The draft changed after the assistant proposed this change set",
          },
        }),
      );
      renderPage();
      await openChat();
      fireEvent.click(screen.getByRole("button", { name: "Apply all" }));
      expect(
        await screen.findByText(
          "The draft changed after the assistant proposed this change set",
        ),
      ).toBeTruthy();
      expect(studio.listStudioChangeSets.mock.calls.length).toBeGreaterThan(1);
    });

    it("draws a preview on the graph until it is hidden", async () => {
      studio.previewStudioChangeSet.mockResolvedValue({
        revision: 2,
        changeSetId: "cs-1",
        opIndexes: [0],
        applies: true,
        error: null,
        warnings: [],
        created: [],
        diff: null,
        graph: {
          ...GRAPH,
          nodes: [
            ...GRAPH.nodes,
            { ...node("http://e/o#Supplier"), preview: "added" },
          ].map((n) => ({ preview: null, ...n })),
          edges: [],
        },
      });
      renderPage();
      await openChat();
      fireEvent.click(screen.getByRole("button", { name: "Show on graph" }));
      expect(
        await screen.findByText(/previewing Customer, Order, Supplier/),
      ).toBeTruthy();
      expect(studio.previewStudioChangeSet).toHaveBeenCalledWith(
        api,
        "ns",
        "p-1",
        "cs-1",
        null,
        null,
      );
      fireEvent.click(screen.getByRole("button", { name: "hide the preview" }));
      expect(screen.queryByText(/previewing/)).toBeNull();
    });

    it("draws only the newest preview when answers arrive out of order", async () => {
      const answer = (label: string) => ({
        revision: 2,
        changeSetId: "cs-1",
        opIndexes: [0],
        applies: true,
        error: null,
        warnings: [],
        created: [],
        diff: null,
        graph: {
          ...GRAPH,
          nodes: [
            { ...node("http://e/o#" + label), preview: "added" as const },
          ],
          edges: [],
        },
      });
      const first = deferred<ReturnType<typeof answer>>();
      const second = deferred<ReturnType<typeof answer>>();
      studio.previewStudioChangeSet
        .mockReturnValueOnce(first.promise)
        .mockReturnValueOnce(second.promise);
      renderPage();
      await openChat();
      fireEvent.click(screen.getByRole("button", { name: "Show on graph" }));
      fireEvent.click(screen.getByRole("button", { name: "Show on graph" }));
      await act(async () => second.resolve(answer("Newest")));
      await act(async () => first.resolve(answer("Older")));
      expect(screen.getByText(/previewing Newest/)).toBeTruthy();
      expect(screen.queryByText(/previewing Older/)).toBeNull();
    });

    it("drops a preview that arrives after it was hidden", async () => {
      const late = deferred<unknown>();
      studio.previewStudioChangeSet.mockReturnValueOnce(late.promise);
      renderPage();
      await openChat();
      fireEvent.click(screen.getByRole("button", { name: "Show on graph" }));
      fireEvent.click(screen.getByRole("tab", { name: "Inspector" }));
      fireEvent.click(screen.getByRole("button", { name: "focus Customer" }));
      await act(async () =>
        late.resolve({
          revision: 2,
          changeSetId: "cs-1",
          opIndexes: [0],
          applies: true,
          error: null,
          warnings: [],
          created: [],
          diff: null,
          graph: {
            ...GRAPH,
            nodes: GRAPH.nodes.map((n) => ({ ...n, preview: null })),
            edges: [],
          },
        }),
      );
      expect(screen.queryByText(/previewing/)).toBeNull();
    });

    it("sends the selected classes with a message", async () => {
      studio.sendStudioMessage.mockResolvedValue({ turnId: "t-2", seq: 3 });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("button", { name: "select Customer" }));
      await openChat();
      expect(
        screen.getByText("Context: Customer (selected in the graph)"),
      ).toBeTruthy();
      fireEvent.change(screen.getByLabelText("Message to the assistant"), {
        target: { value: "Is this right?" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await waitFor(() =>
        expect(studio.sendStudioMessage).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          "Is this right?",
          [CUSTOMER],
        ),
      );
    });
  });
  describe("checks, queries and questions", () => {
    const FINDING =
      "The range of placed by is Ghost, which is not a class of the draft";
    beforeEach(() => {
      studio.getStudioChecks.mockResolvedValue({
        revision: 2,
        instant: {
          findings: [
            {
              code: "DANGLING_RANGE",
              severity: "error",
              message: FINDING,
              iris: [ORDER],
            },
          ],
          counts: { error: 1, warning: 0, info: 0 },
          truncated: false,
        },
        data: {
          tables: { checked: false, missing: [], error: null },
          metrics: { breaking: [], error: null },
        },
      });
      studio.listStudioEvents.mockResolvedValue({
        events: [],
        lastSeq: 0,
        more: false,
        turn: null,
      });
      studio.listStudioChangeSets.mockResolvedValue({
        revision: 2,
        changeSets: [],
      });
      studio.listStudioQuestions.mockResolvedValue({ questions: [] });
    });

    it("offers the six tabs in order", async () => {
      renderPage();
      await screen.findByText(TITLE);
      expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual([
        "Inspector",
        "Chat",
        "Checks",
        "Query",
        "Questions",
        "History",
      ]);
    });

    it("asks the assistant about the findings in the chat", async () => {
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      await screen.findByText(FINDING);
      fireEvent.click(
        screen.getByRole("button", { name: "Ask the assistant" }),
      );
      const box = (await screen.findByLabelText(
        "Message to the assistant",
      )) as HTMLTextAreaElement;
      await waitFor(() => expect(box.value).toContain(FINDING));
    });

    it("does not offer to ask the assistant on a read-only draft", async () => {
      studio.getStudioDraft.mockResolvedValue(
        draft({ editable: false, status: "cancelled" }),
      );
      renderPage();
      await screen.findByText(
        "This proposal is cancelled; its draft is read-only.",
      );
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      await screen.findByText(FINDING);
      const asks = () =>
        screen.queryAllByRole("button", { name: "Ask the assistant" });
      expect(asks()).toEqual([]);
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      // The Checks tab stays mounted, hidden: neither panel offers it.
      await screen.findByLabelText("Query text");
      expect(asks()).toEqual([]);
    });

    it("starts the query console on the VKG once the proposal is no longer under review, and says why on the draft only", async () => {
      // The engine refuses a draft query then: 409 ProposalNotEditable.
      studio.getStudioDraft.mockResolvedValue(
        draft({ editable: false, status: "accepted" }),
      );
      renderPage();
      await screen.findByText(
        "This proposal is accepted; its draft is read-only.",
      );
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      expect(
        (screen.getByLabelText("Query text") as HTMLTextAreaElement).value,
      ).toBe(sampleQuery("vkg", "ns"));
      fireEvent.mouseDown(
        screen.getByRole("button", { name: /What the query reads/ }),
      );
      const draftTarget = screen
        .getAllByRole("option")
        .find((o) => within(o).queryAllByText("This draft").length > 0);
      expect(draftTarget).toHaveAttribute("aria-disabled", "true");
      // In the list only: under Database, which still runs, it would read as
      // if the database could not be queried either.
      expect(
        screen.getAllByText(
          "This proposal is accepted, so its draft can no longer be queried.",
        ),
      ).toHaveLength(1);
    });

    describe("while the accept runs", () => {
      // The engine refuses a draft query from the moment the accept starts
      // (409 ProposalNotEditable: the proposal is accepting), before the page
      // reads the draft again.
      const ACCEPTING =
        "This proposal is being accepted, so its draft cannot be queried.";
      const ACCEPTED =
        "This proposal is accepted, so its draft can no longer be queried.";

      function runButton(): HTMLButtonElement {
        return screen.getByRole("button", { name: "Run" }) as HTMLButtonElement;
      }

      function isOff(button: HTMLButtonElement): boolean {
        return (
          button.disabled || button.getAttribute("aria-disabled") === "true"
        );
      }

      /** Opens the target list and returns the draft's option. */
      function draftOption(): HTMLElement {
        fireEvent.mouseDown(
          screen.getByRole("button", { name: /What the query reads/ }),
        );
        const option = screen
          .getAllByRole("option")
          .find((o) => within(o).queryAllByText("This draft").length > 0);
        if (!option) throw new Error("No draft option");
        return option;
      }

      function closeTargets() {
        fireEvent.mouseDown(
          screen.getByRole("button", { name: /What the query reads/ }),
        );
      }

      async function startAccept() {
        getProposal.mockResolvedValue({
          proposal_id: "p-1",
          status: "accepting",
          metadata: { label: "Shipping" },
        });
        await acceptInDialog();
        await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
      }

      beforeEach(() => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        acceptProposal.mockResolvedValue({
          proposal_id: "p-1",
          status: "accepting",
        });
      });

      it("keeps a draft query in the console but does not run it, and runs it again once the accept fails", async () => {
        renderPage();
        await screen.findByText(TITLE);
        fireEvent.click(screen.getByRole("tab", { name: "Query" }));
        expect(isOff(runButton())).toBe(false);
        await startAccept();
        expect(
          (screen.getByLabelText("Query text") as HTMLTextAreaElement).value,
        ).toBe(sampleQuery("draft", "ns"));
        expect(isOff(runButton())).toBe(true);
        expect(runButton()).toHaveAccessibleDescription(ACCEPTING);
        const option = draftOption();
        expect(option).toHaveAttribute("aria-disabled", "true");
        expect(option).toHaveAccessibleDescription(ACCEPTING);
        closeTargets();
        fireEvent.keyDown(screen.getByLabelText("Query text"), {
          key: "Enter",
          ctrlKey: true,
        });
        expect(studio.runStudioQuery).not.toHaveBeenCalled();
        // The accept fails: accept_failed is under review, and the draft can be queried again.
        getProposal.mockResolvedValue({
          proposal_id: "p-1",
          status: "accept_failed",
          accept_error: "ingest failed",
          metadata: { label: "Shipping" },
        });
        studio.getStudioDraft.mockResolvedValue(
          draft({ status: "accept_failed" }),
        );
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2100);
        });
        expect(await screen.findByText("ingest failed")).toBeTruthy();
        await waitFor(() => expect(isOff(runButton())).toBe(false));
        expect(draftOption()).not.toHaveAttribute("aria-disabled", "true");
      });

      it("starts a console first opened during the accept on the VKG, and says the proposal is accepted once it is", async () => {
        renderPage();
        await screen.findByText(TITLE);
        await startAccept();
        fireEvent.click(screen.getByRole("tab", { name: "Query" }));
        expect(
          (screen.getByLabelText("Query text") as HTMLTextAreaElement).value,
        ).toBe(sampleQuery("vkg", "ns"));
        expect(isOff(runButton())).toBe(false);
        const option = draftOption();
        expect(option).toHaveAttribute("aria-disabled", "true");
        expect(option).toHaveAccessibleDescription(ACCEPTING);
        closeTargets();
        // The accept lands.
        getProposal.mockResolvedValue({
          proposal_id: "p-1",
          status: "accepted",
          published_version: 4,
          metadata: { label: "Shipping" },
        });
        studio.getStudioDraft.mockResolvedValue(
          draft({ editable: false, status: "accepted" }),
        );
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2100);
        });
        await screen.findByText(
          "This proposal was accepted as v4. The draft can't be changed.",
        );
        expect(draftOption()).toHaveAccessibleDescription(ACCEPTED);
        // Still within the accept: the page waits for the deployment it asked for.
        expect(
          screen.getByText(/Waiting for the deployment to start/),
        ).toBeTruthy();
      });
    });

    it("keeps the query console's text after a visit to another tab", async () => {
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      const editor = screen.getByLabelText("Query text") as HTMLTextAreaElement;
      fireEvent.change(editor, { target: { value: "ASK { ?s ?p ?o }" } });
      fireEvent.click(screen.getByRole("tab", { name: "Inspector" }));
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      expect(
        (screen.getByLabelText("Query text") as HTMLTextAreaElement).value,
      ).toBe("ASK { ?s ?p ?o }");
    });

    it("keeps an unsaved description in the Inspector after a visit to another tab", async () => {
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      fireEvent.change(
        await screen.findByRole("textbox", { name: "Description" }),
        { target: { value: "Typed but not saved" } },
      );
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      fireEvent.click(screen.getByRole("tab", { name: "Inspector" }));
      expect(
        (
          screen.getByRole("textbox", {
            name: "Description",
          }) as HTMLTextAreaElement
        ).value,
      ).toBe("Typed but not saved");
    });

    it("keeps a typed chat message after a visit to another tab", async () => {
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      fireEvent.change(
        await screen.findByLabelText("Message to the assistant"),
        { target: { value: "Is Order right?" } },
      );
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      expect(
        (
          screen.getByLabelText(
            "Message to the assistant",
          ) as HTMLTextAreaElement
        ).value,
      ).toBe("Is Order right?");
    });

    it("keeps All entries in the History after a visit to another tab", async () => {
      const entry = (revision: number, kind: string, line: string) => ({
        revision,
        kind,
        author: "alice",
        at: null,
        summary: [line],
        opCount: 1,
        target: null,
        warnings: [],
        active: false,
        undone: false,
      });
      studio.listStudioHistory.mockResolvedValue({
        revision: 2,
        canUndo: false,
        canRedo: true,
        entries: [
          { ...entry(2, "undo", "Undid revision 1"), target: 1 },
          { ...entry(1, "apply", "Added class Return"), undone: true },
          entry(0, "open", "Opened the draft on v3"),
        ],
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "History" }));
      await screen.findByText("Opened the draft on v3");
      // The changes in effect leave out the undo and the change it took back.
      expect(screen.queryByText("Undid revision 1")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "All entries" }));
      expect(screen.getByText("Undid revision 1")).toBeTruthy();
      fireEvent.click(screen.getByRole("tab", { name: "Inspector" }));
      fireEvent.click(screen.getByRole("tab", { name: "History" }));
      expect(
        screen.getByRole("button", { name: "All entries" }),
      ).toHaveAttribute("aria-pressed", "true");
      expect(screen.getByText("Undid revision 1")).toBeTruthy();
    });

    it("follows a running full validation through a visit to another tab", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      validateProposal.mockResolvedValue({
        job_id: "j-1",
        proposal_id: "p-1",
        status: "running",
        created_at: "",
      });
      getProposalValidationJob.mockResolvedValue({
        job_id: "j-1",
        proposal_id: "p-1",
        status: "completed",
        created_at: "",
        report: {
          job_id: "j-1",
          proposal_id: "p-1",
          passed: true,
          findings: [],
          tiers_run: ["1"],
          created_at: "",
        },
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      await screen.findByText(FINDING);
      fireEvent.click(screen.getByText("Full validation"));
      fireEvent.click(
        screen.getByRole("button", { name: "Run full validation" }),
      );
      await waitFor(() => expect(validateProposal).toHaveBeenCalledTimes(1));
      fireEvent.click(screen.getByRole("tab", { name: "Inspector" }));
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(VALIDATION_POLL_MS + 100);
      });
      expect(await screen.findByText("The validation passed.")).toBeTruthy();
      expect(getProposalValidationJob).toHaveBeenCalledWith(
        api,
        "ns",
        "p-1",
        "j-1",
      );
    });

    it("keeps a question being added after Check opened the chat", async () => {
      const QUESTION = {
        questionId: "q-1",
        text: "Which orders shipped late?",
        expectation: null,
        lastCheck: null,
        createdAt: "",
        updatedAt: "",
        updatedBy: "alice",
      };
      studio.listStudioQuestions.mockResolvedValue({ questions: [QUESTION] });
      studio.checkStudioQuestion.mockResolvedValue({ turnId: "t-1", seq: 1 });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      await screen.findByText("Which orders shipped late?");
      fireEvent.change(screen.getByLabelText("Question"), {
        target: { value: "Who placed each order?" },
      });
      fireEvent.click(
        screen.getByRole("button", {
          name: 'Check question "Which orders shipped late?"',
        }),
      );
      expect(
        await screen.findByRole("tab", { name: "Chat", selected: true }),
      ).toBeTruthy();
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      expect(
        (screen.getByLabelText("Question") as HTMLTextAreaElement).value,
      ).toBe("Who placed each order?");
    });

    it("shows the check's turn in a chat opened before, and its verdict back on Questions", async () => {
      const QUESTION = {
        questionId: "q-1",
        text: "Which orders shipped late?",
        expectation: null,
        lastCheck: null,
        createdAt: "",
        updatedAt: "",
        updatedBy: "alice",
      };
      studio.listStudioQuestions.mockResolvedValue({ questions: [QUESTION] });
      studio.checkStudioQuestion.mockResolvedValue({ turnId: "t-1", seq: 1 });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      await screen.findByText(/^No messages yet\. Ask about the draft/);
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      await screen.findByText("Which orders shipped late?");

      // The check starts a turn on the server, then opens the chat.
      studio.listStudioEvents.mockResolvedValue({
        events: [
          {
            seq: 1,
            turnId: "t-1",
            at: null,
            type: "user_message",
            text: "Check: Which orders shipped late?",
            author: "alice",
            selection: [],
          },
        ],
        lastSeq: 1,
        more: false,
        turn: {
          turnId: "t-1",
          status: "running",
          author: "alice",
          startedAt: null,
          endedAt: null,
        },
      });
      fireEvent.click(
        screen.getByRole("button", {
          name: 'Check question "Which orders shipped late?"',
        }),
      );
      expect(
        await screen.findByLabelText("The assistant is working"),
      ).toBeTruthy();
      expect(studio.listStudioEvents).toHaveBeenLastCalledWith(
        api,
        "ns",
        "p-1",
        0,
      );

      // The turn stored its verdict on the question.
      studio.listStudioQuestions.mockResolvedValue({
        questions: [
          {
            ...QUESTION,
            lastCheck: {
              proposalId: "p-1",
              revision: 2,
              status: "answerable",
              query: "SELECT ?o WHERE { ?o a ?c }",
              rowCount: 3,
              sample: [],
              explanation: null,
              checkedAt: "",
            },
          },
        ],
      });
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      expect(await screen.findByText("Can answer")).toBeTruthy();
    });

    it("runs a question's query on the database in the Query tab, and shows a suggested change set in the chat", async () => {
      const QUERY = "SELECT ?c WHERE { ?c a <http://e/o#Customer> }";
      const check = {
        proposalId: "p-1",
        revision: 2,
        rowCount: 0,
        sample: [],
        explanation: null,
        checkedAt: "",
      };
      const question = (id: string, text: string, lastCheck: object) => ({
        questionId: id,
        text,
        expectation: null,
        lastCheck: { ...check, ...lastCheck },
        createdAt: "",
        updatedAt: "",
        updatedBy: "alice",
      });
      studio.listStudioQuestions.mockResolvedValue({
        questions: [
          question("q-1", "Which customers are Gold?", {
            status: "expressible",
            query: QUERY,
          }),
          question("q-2", "Which suppliers ship late?", {
            status: "not_expressible",
            query: null,
            changeSetId: "cs-9",
          }),
        ],
      });
      studio.runSparqlQuery.mockResolvedValue({
        columns: ["c"],
        rows: [["Gold customer"]],
        rowCount: 1,
        truncated: false,
        executedSql: null,
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      fireEvent.click(
        await screen.findByRole("button", {
          name: 'Run query of question "Which customers are Gold?" on the database',
        }),
      );
      expect(
        await screen.findByRole("tab", { name: "Query", selected: true }),
      ).toBeTruthy();
      expect(await screen.findByText("Gold customer")).toBeTruthy();
      expect(studio.runSparqlQuery).toHaveBeenCalledWith(api, "ns", QUERY);

      studio.listStudioEvents.mockResolvedValue({
        events: [
          {
            seq: 1,
            turnId: "t-1",
            at: null,
            type: "change_set",
            changeSetId: "cs-9",
            opSummaries: ["Added class Supplier"],
          },
        ],
        lastSeq: 1,
        more: false,
        turn: null,
      });
      studio.listStudioChangeSets.mockResolvedValue({
        revision: 2,
        changeSets: [
          {
            changeSetId: "cs-9",
            turnId: "t-1",
            status: "pending",
            createdAt: null,
            createdRevision: 2,
            createdBy: "alice",
            rationale: "Contracts name suppliers",
            ops: [{ op: "add_class", label: "Supplier" }],
            summary: ["Added class Supplier"],
            warnings: [],
            diffCounts: null,
            appliedRevision: null,
            appliedOpIndexes: null,
            appliedBy: null,
            appliedAt: null,
            discardedBy: null,
            discardedAt: null,
            stale: null,
          },
        ],
      });
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      fireEvent.click(
        await screen.findByRole("button", {
          name: 'View the change suggested for question "Which suppliers ship late?"',
        }),
      );
      expect(
        await screen.findByRole("tab", { name: "Chat", selected: true }),
      ).toBeTruthy();
      await waitFor(() =>
        expect(document.activeElement).toBe(
          document.querySelector('[data-change-set="cs-9"]'),
        ),
      );
      expect(document.activeElement?.textContent).toContain(
        "Contracts name suppliers",
      );
    });

    it("opens a finding's term in the Inspector", async () => {
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      await screen.findByText(FINDING);
      fireEvent.click(screen.getByText("Order", { selector: "a, a *" }));
      await waitFor(() =>
        expect(studio.getStudioTerm).toHaveBeenCalledWith(
          api,
          "ns",
          "p-1",
          ORDER,
        ),
      );
      expect(
        screen.getByRole("tab", { name: "Inspector", selected: true }),
      ).toBeTruthy();
    });
  });

  describe("a role that only reads", () => {
    const READ_ONLY =
      "Your role on this namespace can read and query this draft, but not change it.";
    const DENIED = "Your role on this namespace does not allow this.";
    const QUESTION = {
      questionId: "q-1",
      text: "Which orders shipped late?",
      expectation: null,
      lastCheck: null,
      createdAt: "",
      updatedAt: "",
      updatedBy: "alice",
    };
    const CHANGE_SET = {
      changeSetId: "cs-1",
      turnId: "t-1",
      status: "pending" as const,
      createdAt: null,
      createdRevision: 2,
      createdBy: "alice",
      rationale: "Suppliers appear in the contracts",
      ops: [{ op: "add_class" as const, label: "Supplier" }],
      summary: ["Added class Supplier"],
      warnings: [],
      diffCounts: null,
      appliedRevision: null,
      appliedOpIndexes: null,
      appliedBy: null,
      appliedAt: null,
      discardedBy: null,
      discardedAt: null,
      stale: null,
    };

    function expectDenied(button: HTMLElement) {
      expect(isOff(button)).toBe(true);
      expect(button).toHaveAccessibleDescription(DENIED);
    }

    beforeEach(() => {
      access.canManage = false;
      studio.getStudioChecks.mockResolvedValue({
        revision: 2,
        instant: {
          findings: [],
          counts: { error: 0, warning: 0, info: 0 },
          truncated: false,
        },
        data: {
          tables: { checked: false, missing: [], error: null },
          metrics: { breaking: [], error: null },
        },
      });
      studio.listStudioEvents.mockResolvedValue({
        events: [
          {
            seq: 1,
            turnId: "t-1",
            at: null,
            type: "change_set",
            changeSetId: "cs-1",
            opSummaries: ["Added class Supplier"],
          },
        ],
        lastSeq: 1,
        more: false,
        turn: null,
      });
      studio.listStudioChangeSets.mockResolvedValue({
        revision: 2,
        changeSets: [CHANGE_SET],
      });
      studio.listStudioQuestions.mockResolvedValue({ questions: [QUESTION] });
    });

    it("says what the role can do and turns off the top bar's changes", async () => {
      studio.getStudioDraft.mockResolvedValue(
        draft({ canRedo: true, rebaseRequired: true }),
      );
      renderPage();
      expect(await screen.findByText(READ_ONLY)).toBeTruthy();
      expectDenied(screen.getByRole("button", { name: "Undo" }));
      expectDenied(screen.getByRole("button", { name: "Redo" }));
      expectDenied(
        screen.getByRole("button", { name: "Update to the latest version" }),
      );
      expectDenied(topBarAccept());
    });

    it("turns off the Inspector's edits, and says why", async () => {
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      fireEvent.click(await screen.findByText("select Customer"));
      // Read only: the details as text, the actions off with the reason.
      const details = await screen.findByRole("group", { name: "Details" });
      expect(within(details).getByText("Customer")).toBeTruthy();
      expect(screen.queryByRole("textbox", { name: "Label" })).toBeNull();
      expectDenied(screen.getByRole("button", { name: "Actions" }));
      // In the Inspector, not only in the reasons of the buttons that are off.
      expect(
        screen.getAllByText(DENIED).filter((e) => !e.closest("button")),
      ).toHaveLength(1);
      expect(
        screen.queryByText(
          "This term is read-only here: the draft cannot change, or the term belongs to another ontology.",
        ),
      ).toBeNull();
    });

    it("turns off asking the assistant from Checks and Query, and says why", async () => {
      studio.getStudioChecks.mockResolvedValue({
        revision: 2,
        instant: {
          findings: [
            {
              code: "DANGLING_RANGE",
              severity: "error",
              message: "The range of placed by is not a class of the draft",
              iris: [ORDER],
            },
          ],
          counts: { error: 1, warning: 0, info: 0 },
          truncated: false,
        },
        data: {
          tables: { checked: false, missing: [], error: null },
          metrics: { breaking: [], error: null },
        },
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      await screen.findByText(
        "The range of placed by is not a class of the draft",
      );
      expectDenied(screen.getByRole("button", { name: "Ask the assistant" }));
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      // The Checks tab stays mounted, hidden: the second is the console's.
      const asks = screen.getAllByRole("button", { name: "Ask the assistant" });
      expect(asks).toHaveLength(2);
      expectDenied(asks[1]);
      fireEvent.click(asks[1]);
      expect(
        screen.getByRole("tab", { name: "Query", selected: true }),
      ).toBeTruthy();
    });

    it("turns off sending a message, and applying or discarding a change set", async () => {
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      await screen.findByText("Suppliers appear in the contracts");
      const box = screen.getByLabelText("Message to the assistant");
      expect(box).toBeDisabled();
      expect(box).toHaveAttribute("placeholder", DENIED);
      expectDenied(screen.getByRole("button", { name: "Send" }));
      expectDenied(screen.getByRole("button", { name: "Apply all" }));
      expectDenied(screen.getByRole("button", { name: "Discard" }));
      // Previewing only reads, so it stays offered.
      expect(isOff(screen.getByRole("button", { name: "Show on graph" }))).toBe(
        false,
      );
    });

    it("turns off a full validation, and saving, deleting or checking a question", async () => {
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Checks" }));
      fireEvent.click(await screen.findByText("Full validation"));
      expectDenied(screen.getByRole("button", { name: "Run full validation" }));
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      await screen.findByText(QUESTION.text);
      // Edit and Delete are in the ⋮ menu, which is off with the same reason.
      for (const action of ["Check", "More actions for"]) {
        expectDenied(
          screen.getByRole("button", {
            name: `${action} question "${QUESTION.text}"`,
          }),
        );
      }
      expect(screen.queryByRole("button", { name: "Add question" })).toBeNull();
    });

    it("still queries the draft: the role reads it", async () => {
      renderPage();
      await screen.findByText(READ_ONLY);
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      expect(
        (screen.getByLabelText("Query text") as HTMLTextAreaElement).value,
      ).toBe(sampleQuery("draft", "ns"));
      expect(isOff(screen.getByRole("button", { name: "Run" }))).toBe(false);
    });

    it("cannot open a draft for a proposal still in review", async () => {
      studio.getStudioDraft.mockRejectedValue(
        new ApiError(404, "StudioDraftNotOpen", "not open", {
          detail: { code: "StudioDraftNotOpen" },
        }),
      );
      renderPage();
      expectDenied(
        await screen.findByRole("button", {
          name: "Open in Ontology designer",
        }),
      );
      expect(studio.openStudioDraft).not.toHaveBeenCalled();
    });

    it("offers every change to a role that can change the ontology", async () => {
      access.canManage = true;
      studio.getStudioTerm.mockResolvedValue(CUSTOMER_TERM);
      renderPage();
      await screen.findByText(TITLE);
      expect(screen.queryByText(READ_ONLY)).toBeNull();
      expect(isOff(screen.getByRole("button", { name: "Undo" }))).toBe(false);
      expect(isOff(topBarAccept())).toBe(false);
      fireEvent.click(screen.getByText("select Customer"));
      expect(
        await screen.findByRole("textbox", { name: "Label" }),
      ).toBeEnabled();
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      expect(
        isOff(screen.getByRole("button", { name: "Ask the assistant" })),
      ).toBe(false);
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      await screen.findByText("Suppliers appear in the contracts");
      expect(isOff(screen.getByRole("button", { name: "Apply all" }))).toBe(
        false,
      );
      expect(isOff(screen.getByRole("button", { name: "Discard" }))).toBe(
        false,
      );
      fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
      await screen.findByText(QUESTION.text);
      expect(screen.getByRole("button", { name: "Add question" })).toBeTruthy();
    });
  });

  describe("help", () => {
    /**
     * The app shell as App.tsx has it, for the drawers: a toolbar button for
     * each one, named by its triggerButton alone, and the open drawer beside
     * the page. `page` false closes the page.
     */
    function Shell({ page }: { page: boolean }) {
      const { state, openDrawer, closeDrawer } = useToolsPanel();
      drawers = state.drawers;
      const drawer = state.drawers.find((d) => d.id === state.activeDrawerId);
      return (
        <>
          <div role="toolbar" aria-label="Drawers">
            {state.drawers.map((d) => (
              <button
                key={d.id}
                type="button"
                aria-label={d.ariaLabels.triggerButton}
                onClick={() =>
                  state.activeDrawerId === d.id
                    ? closeDrawer()
                    : openDrawer(d.id)
                }
              />
            ))}
          </div>
          {page && (
            <StudioPage apiClient={api} namespace="ns" proposalId="p-1" />
          )}
          {drawer && (
            <aside aria-label={drawer.ariaLabels.drawerName}>
              {drawer.content}
            </aside>
          )}
        </>
      );
    }

    function renderInShell() {
      const app = (page: boolean) => (
        <MemoryRouter>
          <FullScreenProvider>
            <ToolsPanelProvider>
              <Shell page={page} />
            </ToolsPanelProvider>
          </FullScreenProvider>
        </MemoryRouter>
      );
      const view = render(app(true));
      return { closePage: () => view.rerender(app(false)) };
    }

    const help = () =>
      screen.getByRole("complementary", { name: "Ontology designer help" });

    /** The drawers the shell holds, as of its last render. */
    let drawers: DrawerDefinition[] = [];

    it("registers its help as the page's own, under the help icon, so the app offers it in place of its own", async () => {
      renderInShell();
      await screen.findByText(TITLE);
      const designer = drawers.find((d) => d.id !== "help")!;
      expect(isPageHelpDrawer(designer.id)).toBe(true);
      expect(designer.trigger).toEqual({ iconSvg: INFO_ICON });
    });

    it("opens the designer's help from Info in the header, and moves focus into it", async () => {
      renderInShell();
      const info = await screen.findByRole("button", {
        name: "Info about the Ontology designer",
      });
      expect(info).toHaveTextContent("Info");
      // Cloudscape reads keyCode; Enter opens it, as a click does.
      fireEvent.keyDown(info, { key: "Enter", keyCode: 13 });
      expect(
        within(help()).getByRole("heading", {
          name: "About the Ontology designer",
        }),
      ).toBe(document.activeElement);
    });

    it("opens the help at the query targets from Info on the Query field", async () => {
      renderInShell();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      fireEvent.click(
        await screen.findByRole("button", { name: "Info about query targets" }),
      );
      expect(
        within(help()).getByRole("heading", { name: "Query targets" }),
      ).toBe(document.activeElement);
    });

    it("names its toolbar button, and goes with the page", async () => {
      const { closePage } = renderInShell();
      await screen.findByText(TITLE);
      const button = screen.getByRole("button", {
        name: "Ontology designer help",
      });
      button.focus();
      fireEvent.click(button);
      // Opened from the toolbar, it leaves focus to the app layout.
      expect(help()).toBeTruthy();
      expect(button).toBe(document.activeElement);
      closePage();
      expect(
        screen.queryByRole("complementary", { name: "Ontology designer help" }),
      ).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Ontology designer help" }),
      ).toBeNull();
    });

    it("opens the help from Info in full screen too", async () => {
      renderInShell();
      fireEvent.click(
        await screen.findByRole("button", { name: "Full screen" }),
      );
      expect(
        await screen.findByRole("button", { name: "Exit full screen" }),
      ).toBeTruthy();
      fireEvent.click(
        screen.getByRole("button", {
          name: "Info about the Ontology designer",
        }),
      );
      expect(
        within(help()).getByRole("heading", {
          name: "About the Ontology designer",
        }),
      ).toBe(document.activeElement);
    });
  });

  describe("the page layout", () => {
    /** What the app shell reads of full screen. */
    function ShellProbe() {
      const { fullScreen } = useFullScreen();
      return <p>{fullScreen ? "chrome hidden" : "chrome shown"}</p>;
    }

    /** The page as the app shell holds it, beside what the shell reads; false closes it. */
    function inShell(page = true) {
      return (
        <MemoryRouter>
          <FullScreenProvider>
            <ShellProbe />
            {page && (
              <StudioPage apiClient={api} namespace="ns" proposalId="p-1" />
            )}
          </FullScreenProvider>
        </MemoryRouter>
      );
    }

    /** The workspace's graph (main content) and side panel, each null while hidden. */
    function workspace(container: HTMLElement) {
      const layout = createWrapper(container).findPanelLayout();
      if (!layout) throw new Error("the page has no workspace");
      return {
        graph: layout.findMainContent(),
        panel: layout.findPanelContent(),
      };
    }

    /**
     * Has PanelLayout measure the workspace `width` wide. happy-dom lays out
     * nothing and reports 0, which the page takes for not measured yet.
     */
    function measureWidth(width: number) {
      const box = vi
        .spyOn(HTMLElement.prototype, "getBoundingClientRect")
        .mockReturnValue(new DOMRect(0, 0, width, 600));
      onTestFinished(() => box.mockRestore());
    }

    /**
     * Stands in for the browser's ResizeObserver, which happy-dom never
     * fires; set up before the page renders. The function it returns reports
     * `target` resized to `width` to whatever observes it, as PanelLayout
     * observes the workspace.
     */
    function observeResizes(): (target: Element, width: number) => void {
      const observers = new Set<{
        report: ResizeObserverCallback;
        targets: Set<Element>;
      }>();
      class FakeResizeObserver {
        private readonly own: {
          report: ResizeObserverCallback;
          targets: Set<Element>;
        };
        constructor(report: ResizeObserverCallback) {
          this.own = { report, targets: new Set() };
          observers.add(this.own);
        }
        observe(target: Element) {
          this.own.targets.add(target);
        }
        unobserve(target: Element) {
          this.own.targets.delete(target);
        }
        disconnect() {
          observers.delete(this.own);
        }
      }
      vi.stubGlobal("ResizeObserver", FakeResizeObserver);
      onTestFinished(() => {
        vi.unstubAllGlobals();
      });
      return (target, width) => {
        const size = [{ inlineSize: width, blockSize: 600 }];
        const entry = {
          target,
          contentBoxSize: size,
          borderBoxSize: size,
        } as unknown as ResizeObserverEntry;
        act(() => {
          for (const { report, targets } of observers)
            if (targets.has(target)) report([entry], {} as ResizeObserver);
        });
      };
    }

    function toolbarNames(toolbar: HTMLElement): (string | null)[] {
      return within(toolbar)
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label"));
    }

    it("groups Undo, Redo, Full screen and Hide side panel in the Designer actions toolbar, before Back to proposal and Accept", async () => {
      renderPage();
      await screen.findByText(TITLE);
      const toolbar = screen.getByRole("toolbar", { name: "Designer actions" });
      expect(
        within(toolbar)
          .getAllByRole("group")
          .map((g) => g.getAttribute("aria-label")),
      ).toEqual(["Edit", "View"]);
      expect(toolbarNames(toolbar)).toEqual([
        "Undo",
        "Redo",
        "Full screen",
        "Hide side panel",
      ]);
      // One button for the side panel, not a menu of one item.
      expect(within(toolbar).queryByRole("button", { expanded: false })).toBe(
        null,
      );
      const back = screen.getByRole("button", { name: "Back to proposal" });
      const accept = topBarAccept();
      expect(toolbar.contains(back) || toolbar.contains(accept)).toBe(false);
      const buttons = screen.getAllByRole("button");
      const side = within(toolbar).getByRole("button", {
        name: "Hide side panel",
      });
      expect(buttons.indexOf(side)).toBeLessThan(buttons.indexOf(back));
      expect(buttons.indexOf(back)).toBeLessThan(buttons.indexOf(accept));
    });

    it("says why Undo and Redo are off, and keeps them focusable", async () => {
      studio.getStudioDraft.mockResolvedValue(
        draft({ canUndo: false, canRedo: false }),
      );
      renderPage();
      await screen.findByText(TITLE);
      const undo = screen.getByRole("button", { name: "Undo" });
      expect(undo).toHaveAttribute("aria-disabled", "true");
      expect(undo).not.toHaveAttribute("disabled");
      expect(undo).toHaveAccessibleDescription("Nothing to undo.");
      expect(
        screen.getByRole("button", { name: "Redo" }),
      ).toHaveAccessibleDescription("Nothing to redo.");
    });

    it("says that a change is running while Undo is off", async () => {
      const undone = deferred<typeof RESULT>();
      studio.undoStudioChange.mockReturnValue(undone.promise);
      renderPage();
      await screen.findByText(TITLE);
      const undo = () => screen.getByRole("button", { name: "Undo" });
      expect(undo()).not.toHaveAttribute("aria-disabled");
      fireEvent.click(undo());
      await waitFor(() =>
        expect(undo()).toHaveAccessibleDescription("Working…"),
      );
      await act(async () => undone.resolve(RESULT));
      await waitFor(() => expect(undo()).not.toHaveAttribute("aria-disabled"));
    });

    it("says that the proposal is being accepted while Undo is off", async () => {
      acceptProposal.mockReturnValue(new Promise(() => {}));
      renderPage();
      await acceptInDialog();
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Undo", hidden: true }),
        ).toHaveAccessibleDescription("This proposal is being accepted."),
      );
    });

    it("asks the shell to hide its chrome on Full screen, keeps the page as it is, and brings the chrome back on Exit full screen", async () => {
      const browser = fakeBrowserFullScreen();
      render(inShell());
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      const editor = screen.getByLabelText("Query text");
      fireEvent.change(editor, { target: { value: "ASK { ?s ?p ?o }" } });
      const tabs = screen.getAllByRole("tab");
      expect(screen.getByText("chrome shown")).toBeTruthy();
      expect(screen.getByText("frame: page all")).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
      expect(screen.getByText("chrome hidden")).toBeTruthy();
      expect(browser.requestFullscreen).toHaveBeenCalledTimes(1);
      // The graph frames itself in the new room.
      expect(screen.getByText("frame: full-screen all")).toBeTruthy();
      // The same page, not a new one: the same tabs, and what was typed.
      expect(screen.getAllByRole("tab")).toEqual(tabs);
      expect(screen.getByLabelText("Query text")).toBe(editor);
      expect(editor).toHaveValue("ASK { ?s ?p ?o }");

      fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
      expect(screen.getByText("chrome shown")).toBeTruthy();
      expect(browser.exitFullscreen).toHaveBeenCalledTimes(1);
      expect(screen.getByText("frame: page all")).toBeTruthy();
      expect(screen.getByLabelText("Query text")).toBe(editor);
    });

    it("leaves full screen when the browser does", async () => {
      const browser = fakeBrowserFullScreen();
      render(inShell());
      fireEvent.click(
        await screen.findByRole("button", { name: "Full screen" }),
      );
      expect(screen.getByText("chrome hidden")).toBeTruthy();
      browser.leave();
      expect(screen.getByText("chrome shown")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Full screen" })).toBeTruthy();
    });

    it("leaves full screen when the page closes, and when the draft cannot be loaded", async () => {
      const view = render(inShell());
      fireEvent.click(
        await screen.findByRole("button", { name: "Full screen" }),
      );
      expect(screen.getByText("chrome hidden")).toBeTruthy();
      view.rerender(inShell(false));
      expect(screen.getByText("chrome shown")).toBeTruthy();

      view.rerender(inShell());
      fireEvent.click(
        await screen.findByRole("button", { name: "Full screen" }),
      );
      expect(screen.getByText("chrome hidden")).toBeTruthy();
      studio.undoStudioChange.mockResolvedValue(RESULT);
      studio.getStudioDraft.mockRejectedValue(new Error("Service Unavailable"));
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      expect(
        await screen.findByText("Could not load the designer draft"),
      ).toBeTruthy();
      expect(screen.getByText("chrome shown")).toBeTruthy();
    });

    it("hides the side panel, and Show side panel brings it back on the tab it had open", async () => {
      const { container } = renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "History" }));
      // Not measured (happy-dom lays nothing out), so wide: side by side.
      expect(workspace(container).graph).not.toBeNull();
      expect(workspace(container).panel).not.toBeNull();
      await toggleSidePanel("Hide side panel");
      expect(workspace(container).panel).toBeNull();
      expect(workspace(container).graph).not.toBeNull();
      expect(screen.getByText("frame: page main-only")).toBeTruthy();
      // The same button, named for what it does now.
      const toolbar = screen.getByRole("toolbar", { name: "Designer actions" });
      expect(toolbarNames(toolbar)).toEqual([
        "Undo",
        "Redo",
        "Full screen",
        "Show side panel",
      ]);
      fireEvent.click(
        within(toolbar).getByRole("button", { name: "Show side panel" }),
      );
      expect(workspace(container).panel).not.toBeNull();
      expect(
        screen.getByRole("tab", { name: "History", selected: true }),
      ).toBeTruthy();
      expect(screen.getByText("frame: page all")).toBeTruthy();
    });

    it("reads the conversation again when the side panel shows the Chat tab again", async () => {
      studio.listStudioEvents.mockResolvedValue({
        events: [],
        lastSeq: 0,
        more: false,
        turn: null,
      });
      studio.listStudioChangeSets.mockResolvedValue({
        revision: 2,
        changeSets: [],
      });
      renderPage();
      await screen.findByText(TITLE);
      fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
      await waitFor(() =>
        expect(studio.listStudioEvents).toHaveBeenCalledTimes(1),
      );
      await toggleSidePanel("Hide side panel");
      await toggleSidePanel("Show side panel");
      await waitFor(() =>
        expect(studio.listStudioEvents).toHaveBeenCalledTimes(2),
      );
    });

    it("names the side panel's resize handle", async () => {
      renderPage();
      await screen.findByText(TITLE);
      expect(
        screen.getByRole("slider", { name: "Resize the side panel" }),
      ).toBeTruthy();
    });

    it("opens the side panel at the width kept in this browser", async () => {
      window.localStorage.setItem("scl.designerPanelSize", "500");
      onTestFinished(() =>
        window.localStorage.removeItem("scl.designerPanelSize"),
      );
      measureWidth(1200);
      const { container } = renderPage();
      await screen.findByText(TITLE);
      const panel = () =>
        workspace(container).panel?.getElement().parentElement;
      await waitFor(() =>
        expect(panel()?.getAttribute("style")).toContain("inline-size: 500px"),
      );
    });

    it("draws the side panel again at the width last dragged to, after a failed read and Retry", async () => {
      onTestFinished(() =>
        window.localStorage.removeItem("scl.designerPanelSize"),
      );
      measureWidth(1200);
      const { container } = renderPage();
      await screen.findByText(TITLE);
      const panel = () =>
        workspace(container).panel?.getElement().parentElement;
      // Home on the handle: the widest panel that leaves the graph 480 pixels.
      fireEvent.keyDown(
        screen.getByRole("slider", { name: "Resize the side panel" }),
        { key: "Home", keyCode: 36 },
      );
      await waitFor(() =>
        expect(panel()?.getAttribute("style")).toContain("inline-size: 720px"),
      );
      // The draft cannot be read after an Undo; Retry draws the workspace again.
      studio.undoStudioChange.mockResolvedValue(RESULT);
      studio.getStudioDraft.mockRejectedValueOnce(
        new Error("Service Unavailable"),
      );
      fireEvent.click(screen.getByRole("button", { name: "Undo" }));
      fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
      await waitFor(() =>
        expect(panel()?.getAttribute("style")).toContain("inline-size: 720px"),
      );
    });

    it("in a layout too narrow for both, shows the graph first, and the side panel in its place", async () => {
      measureWidth(700);
      const { container } = renderPage();
      await screen.findByText(TITLE);
      await waitFor(() => expect(workspace(container).panel).toBeNull());
      expect(workspace(container).graph).not.toBeNull();
      await toggleSidePanel("Show side panel");
      expect(workspace(container).panel).not.toBeNull();
      expect(workspace(container).graph).toBeNull();
      expect(screen.getByText("frame: page panel-only")).toBeTruthy();
      await toggleSidePanel("Hide side panel");
      expect(workspace(container).graph).not.toBeNull();
      expect(workspace(container).panel).toBeNull();
    });

    it("brings the side panel back beside the graph once the layout is wide again, and never shows it alone on the way", async () => {
      const resize = observeResizes();
      measureWidth(1200);
      const { container } = renderPage();
      await screen.findByText(TITLE);
      const layout = createWrapper(container).findPanelLayout()!.getElement();
      expect(screen.getByText("frame: page all")).toBeTruthy();
      // Each frame key the graph was given, as it changed.
      const frames = new MutationObserver(() => {});
      frames.observe(container, {
        characterData: true,
        characterDataOldValue: true,
        subtree: true,
      });
      onTestFinished(() => frames.disconnect());

      // The side navigation opens in a small window: the graph shows alone,
      // without the panel taking its place first.
      resize(layout, 700);
      expect(workspace(container).panel).toBeNull();
      expect(workspace(container).graph).not.toBeNull();
      expect(frames.takeRecords().map((r) => r.oldValue)).toEqual(["page all"]);
      // It closes again: the panel is back, as it was before.
      resize(layout, 1200);
      expect(workspace(container).panel).not.toBeNull();
      expect(workspace(container).graph).not.toBeNull();
      expect(screen.getByText("frame: page all")).toBeTruthy();
    });

    it("opens with the side panel hidden in a narrow window", async () => {
      const width = vi.spyOn(window, "innerWidth", "get").mockReturnValue(700);
      onTestFinished(() => width.mockRestore());
      const { container } = renderPage();
      await screen.findByText(TITLE);
      expect(workspace(container).panel).toBeNull();
      expect(workspace(container).graph).not.toBeNull();
    });

    it("names the toolbar, its reasons and the resize handle in Japanese", async () => {
      try {
        renderPageInJapanese();
        const toolbar = await screen.findByRole("toolbar", {
          name: "デザイナーのアクション",
        });
        expect(toolbarNames(toolbar)).toEqual([
          "元に戻す",
          "やり直す",
          "全画面表示",
          "サイドパネルを非表示",
        ]);
        expect(
          within(toolbar).getByRole("button", { name: "やり直す" }),
        ).toHaveAccessibleDescription("やり直す変更はありません。");
        expect(
          screen.getByRole("slider", { name: "サイドパネルのサイズを変更" }),
        ).toBeTruthy();
        fireEvent.click(
          within(toolbar).getByRole("button", {
            name: "サイドパネルを非表示",
          }),
        );
        expect(
          within(toolbar).getByRole("button", { name: "サイドパネルを表示" }),
        ).toBeTruthy();
      } finally {
        window.localStorage.clear();
        document.documentElement.lang = "";
      }
    });
  });
});
