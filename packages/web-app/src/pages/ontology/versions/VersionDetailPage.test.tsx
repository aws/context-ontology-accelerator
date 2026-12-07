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
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import {
  ApiError,
  StaticApiClientProvider,
  type ApiClient,
} from "@components/ApiClientProvider";
import {
  INFO_ICON,
  isPageHelpDrawer,
  ToolsPanelProvider,
  useToolsPanel,
  type DrawerDefinition,
} from "@components/ToolsPanelProvider";
import { SnapshotFileError } from "./snapshot-zip";
import { VersionDetailRoute } from "./VersionDetailPage";

// The caller's role: true for one that can change the ontology (a data steward).
const access = vi.hoisted(() => ({ canManage: true }));
vi.mock("@api-hooks/use-can-manage-ontology", () => ({
  useCanManageOntology: () => access.canManage,
}));

const getOntologyVersion = vi.fn();
const listOntologyVersions = vi.fn();
const getProposal = vi.fn();
const getOntologyDeployment = vi.fn();
const deployOntologyVersion = vi.fn();
vi.mock("../../../services/ontology-engine", () => ({
  getOntologyVersion: (...a: unknown[]) => getOntologyVersion(...a),
  listOntologyVersions: (...a: unknown[]) => listOntologyVersions(...a),
  getProposal: (...a: unknown[]) => getProposal(...a),
  getOntologyDeployment: (...a: unknown[]) => getOntologyDeployment(...a),
  deployOntologyVersion: (...a: unknown[]) => deployOntologyVersion(...a),
}));
const downloadVersionSnapshot = vi.fn();
vi.mock("./snapshot-zip", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./snapshot-zip")>()),
  downloadVersionSnapshot: (...a: unknown[]) => downloadVersionSnapshot(...a),
}));

const api = { get: vi.fn(), post: vi.fn() } as unknown as ApiClient;

const V1 = {
  version: 1,
  status: "PUBLISHED",
  ontologyId: "o",
  source: "BOOTSTRAP",
  createdBy: "system",
  createdAt: "2026-11-18T10:00:00Z",
};
const V2 = {
  version: 2,
  status: "PUBLISHED",
  parentVersion: 1,
  ontologyId: "o",
  source: "PROPOSAL",
  sourceProposalId: "p-2",
  createdBy: "alice",
  createdAt: "2026-11-19T10:00:00Z",
  diffSummary: { classes: { added: 3, removed: 1, changed: 0 } },
};

/** GetOntologyVersion for a published version: two files, four changed classes. */
function published(version: object = V2) {
  return {
    version,
    manifest: {
      formatVersion: 1,
      tripleCount: 1234,
      sourceProposals: ["p-1", "p-2"],
      files: {
        "ontology.ttl": { sha256: "abc123", bytes: 2048 },
        "diff.json": { sha256: "def456", bytes: 100 },
      },
    },
    diff: {
      classes: {
        added: ["https://e/o#Order", "https://e/o#Claim", "https://e/o#Policy"],
        removed: ["https://e/o#Legacy"],
        changed: [],
      },
    },
    downloadUrls: {
      "ontology.ttl": "https://s3.example/ontology.ttl?sig=1",
      "diff.json": "https://s3.example/diff.json?sig=1",
    },
    breakingMetrics: [],
  };
}

/** GetOntologyVersion for a version that is not published: no snapshot fields. */
function unpublished(version: object) {
  return {
    version,
    manifest: {},
    diff: {},
    downloadUrls: {},
    breakingMetrics: [],
  };
}

const ALL_DONE = {
  stage: "done",
  swap: "done",
  embeddings: "done",
  registry: "done",
  latest: "done",
  notify: "done",
};

/** Deployment ids start with the time they were made. */
function deployment(id: string, version: number, extra: object = {}) {
  return {
    deploymentId: id,
    version,
    status: "DEPLOYED",
    partial: false,
    progress: ALL_DONE,
    requestedBy: "alice@example.com",
    createdAt: "2026-11-19T10:05:00Z",
    updatedAt: "2026-11-19T10:06:00Z",
    ...extra,
  };
}

const DEPLOYED_V2 = deployment("20261119T100500Z-aaaa", 2);

/** A page of ListOntologyVersions: what the namespace serves and its deployments. */
function deploymentsState(state: object = {}) {
  return {
    versions: [V2],
    activeVersion: 2,
    latestDeployment: DEPLOYED_V2,
    servingDeployment: DEPLOYED_V2,
    ...state,
  };
}

/** A rollback to v1 while v2 is Latest. */
const ROLLBACK_NOTE =
  "No version is created or removed, and the next version still starts from Latest (v2). To drop the changes made after v1, revert them in a designer draft.";

/** A time in the Cloudscape absolute format, as the page writes it in any time zone. */
const CLOUDSCAPE_TIME = String.raw`\w+ \d{1,2}, \d{4}, \d{2}:\d{2} \(UTC[+-]\d{1,2}:\d{2}\)`;

function Where() {
  const { pathname, search } = useLocation();
  return <p data-testid="where">{pathname + search}</p>;
}

/**
 * Where the router is, on every page, and the browser's Back, which goes one
 * entry back in its history.
 */
function Browser() {
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <p data-testid="location">{pathname + search}</p>
      <button type="button" onClick={() => navigate(-1)}>
        Browser back
      </button>
    </>
  );
}

/** The drawers the shell holds, as of its last render. */
let drawers: DrawerDefinition[] = [];

/**
 * The app shell's tools drawer as App.tsx has it: it shows the open drawer,
 * and each drawer has a toolbar button named by its triggerButton alone.
 */
function Drawers() {
  const { state, openDrawer, closeDrawer } = useToolsPanel();
  drawers = state.drawers;
  const open = state.drawers.find((d) => d.id === state.activeDrawerId);
  return (
    <>
      {state.drawers.map((d) => (
        <button
          key={d.id}
          type="button"
          aria-label={d.ariaLabels.triggerButton}
          onClick={() =>
            state.activeDrawerId === d.id ? closeDrawer() : openDrawer(d.id)
          }
        />
      ))}
      {open && (
        <aside aria-label={open.ariaLabels.drawerName}>{open.content}</aside>
      )}
    </>
  );
}

/** The page at the last of `entries`, with the others before it in the history. */
function renderPage(...entries: string[]) {
  const history =
    entries.length > 0 ? entries : ["/namespaces/ns/ontology/versions/2"];
  return render(
    <StaticApiClientProvider client={api}>
      <ToolsPanelProvider>
        <MemoryRouter
          initialEntries={history}
          initialIndex={history.length - 1}
        >
          <Routes>
            <Route
              path="/namespaces/:namespaceId/ontology/versions/:version"
              element={<VersionDetailRoute />}
            />
            <Route path="*" element={<Where />} />
          </Routes>
          <Browser />
          <Drawers />
        </MemoryRouter>
      </ToolsPanelProvider>
    </StaticApiClientProvider>,
  );
}

/** The page's help, as the shell shows it while it is open. */
function help() {
  return within(
    screen.getByRole("complementary", { name: "Version page help" }),
  );
}

/** Opens the Details of a deployment's error in `scope`; resolves to its content. */
function openDetails(scope: HTMLElement): HTMLElement {
  fireEvent.click(within(scope).getByRole("button", { name: "Details" }));
  return within(scope).getByRole("group", { name: "Details" });
}

/** The heading of the open deploy dialog. */
async function dialogHeading(): Promise<HTMLElement> {
  return within(await screen.findByRole("dialog")).getByRole("heading");
}

/** The router's path and query, as the Browser shows them. */
function address(): string | null {
  return screen.getByTestId("location").textContent;
}

function selectedTab(): string | null {
  return screen.getByRole("tab", { selected: true }).textContent;
}

/** The page's heading, once the version is read. */
async function heading(): Promise<HTMLElement> {
  return screen.findByRole("heading", { level: 1 });
}

/** The values of the key-value pairs in `scope`, by label. */
function pairs(scope: HTMLElement): Record<string, HTMLElement> {
  const terms = within(scope).getAllByRole("term");
  const values = within(scope).getAllByRole("definition");
  return Object.fromEntries(
    terms.map((term, i) => [(term.textContent ?? "").trim(), values[i]]),
  );
}

/** The values of the "Version summary" container, by label. */
function summary(): Record<string, HTMLElement> {
  const container = createWrapper(document.body)
    .findAllContainers()
    .find(
      (c) =>
        c.findHeader()?.getElement().querySelector("h2")?.textContent ===
        "Version summary",
    );
  if (!container) throw new Error("no version summary");
  return pairs(container.getElement());
}

function openTab(name: RegExp | string): HTMLElement {
  fireEvent.click(screen.getByRole("tab", { name }));
  return screen.getByRole("tabpanel", { name });
}

/** The alert headed `header`, found as Cloudscape's test utilities find it. */
function alertHeaded(header: string) {
  const alert = createWrapper(document.body)
    .findAllAlerts()
    .find((a) => a.findHeader()?.getElement().textContent === header);
  if (!alert) throw new Error(`no alert headed "${header}"`);
  return {
    element: alert.getElement(),
    action: () => alert.findActionSlot()?.getElement() ?? null,
    dismiss: () => alert.findDismissButton()?.click(),
  };
}

function alertHeadings(): string[] {
  return createWrapper(document.body)
    .findAllAlerts()
    .map((a) => a.findHeader()?.getElement().textContent ?? "");
}

/** The step of a deployment's steps that reads `label`. */
function step(scope: HTMLElement, label: string): HTMLElement {
  const item = within(
    within(scope).getByRole("list", { name: "Deployment steps" }),
  )
    .getAllByRole("listitem")
    .find((li) => li.textContent?.includes(label));
  if (!item) throw new Error(`no step ${label}`);
  return item;
}

/** What the live regions have announced so far. */
function announced(): string[] {
  return Array.from(document.querySelectorAll("[aria-live]"), (e) =>
    (e.textContent ?? "").trim(),
  ).filter(Boolean);
}

/** Advance fake timers inside act, so the state updates of the reads they fire are flushed. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("VersionDetailPage", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    access.canManage = true;
    getOntologyVersion.mockResolvedValue(published());
    listOntologyVersions.mockResolvedValue(deploymentsState());
    // Its accept started the deployment that is the namespace's last one.
    getProposal.mockResolvedValue({
      proposal_id: "p-2",
      auto_deploy_id: DEPLOYED_V2.deploymentId,
    });
    getOntologyDeployment.mockResolvedValue(DEPLOYED_V2);
    deployOntologyVersion.mockResolvedValue({ deploymentId: "d-new" });
  });

  it("shows the version, when and by whom it was published, its summary and its tabs, each fact once", async () => {
    renderPage();
    // The title is the version alone: its one status is in the summary.
    expect(await heading()).toHaveTextContent(/^v2$/);
    // When and by whom, once, under the title, in the Cloudscape format.
    expect(
      screen.getByText(new RegExp(`^Published ${CLOUDSCAPE_TIME} by alice$`)),
    ).toBeInTheDocument();

    await screen.findByRole("button", { name: "Redeploy v2" });
    const shown = summary();
    // Neither the version it was built on, the proposals of the versions
    // before it, its size, its change counts nor its files: the Changes tab
    // and Download all (.zip) say those.
    expect(Object.keys(shown)).toEqual(["Status", "Version source"]);
    // It is served and the newest: Active and Latest.
    expect(shown.Status).toHaveTextContent("Active, Latest");
    // The one proposal it was published from, linked to its page.
    expect(shown["Version source"]).toHaveTextContent(/^Proposal p-2$/);
    expect(
      within(shown["Version source"]).getByRole("link", {
        name: "Proposal p-2",
      }),
    ).toHaveAttribute("href", "/namespaces/ns/ontology/proposals/p-2");
    // The manifest's list of every proposal merged so far is not shown.
    expect(screen.queryByText("p-1")).toBeNull();

    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      "Changes",
      "Deployment",
    ]);
    expect(selectedTab()).toBe("Changes");
    // The changes against the version it was built on, which the table's
    // header names and counts.
    const changes = screen.getByRole("table", { name: /^Changes/ });
    expect(within(changes).getAllByRole("rowheader")).toHaveLength(4);
    expect(
      screen.getByRole("heading", { name: /^Changes from/ }),
    ).toHaveTextContent("Changes from v1 (4)");
  });

  it("shortens a long proposal ID in the version source", async () => {
    const id = "4c9d71fc-1111-2222-3333-444455556666";
    getOntologyVersion.mockResolvedValue(
      published({ ...V2, sourceProposalId: id }),
    );
    renderPage();
    await heading();
    expect(
      within(summary()["Version source"]).getByRole("link", {
        name: "Proposal 4c9d71fc…",
      }),
    ).toHaveAttribute("href", `/namespaces/ns/ontology/proposals/${id}`);
  });

  it("shows Proposal with no link when the version names no proposal ID", async () => {
    getOntologyVersion.mockResolvedValue(
      published({ ...V2, sourceProposalId: null }),
    );
    renderPage();
    await heading();
    expect(summary()["Version source"]).toHaveTextContent(/^Proposal$/);
    expect(within(summary()["Version source"]).queryByRole("link")).toBeNull();
  });

  it("names a version Latest when an older one is active, and an older one Active", async () => {
    listOntologyVersions.mockResolvedValue(
      deploymentsState({ versions: [V2, V1], activeVersion: 1 }),
    );
    renderPage();
    await screen.findByRole("button", { name: "Deploy v2" });
    expect(summary().Status).toHaveTextContent(/^Latest$/);
  });

  it("reads the version and the namespace's versions and deployments once", async () => {
    renderPage();
    await screen.findByRole("button", { name: "Redeploy v2" });
    // Its own read, then, as v2 is active, its catalog check in a read of its
    // own (the source catalog, below).
    await waitFor(() =>
      expect(getOntologyVersion.mock.calls).toEqual([
        [api, "ns", 2],
        [api, "ns", 2, { checkCatalog: true }],
      ]),
    );
    // Every version, as Latest can be on any page of the list.
    expect(listOntologyVersions).toHaveBeenCalledWith(api, "ns");
    expect(listOntologyVersions).toHaveBeenCalledTimes(1);
  });

  it("follows the link to its proposal", async () => {
    renderPage();
    await heading();
    fireEvent.click(within(summary()["Version source"]).getByRole("link"));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/namespaces/ns/ontology/proposals/p-2",
    );
  });

  it("starts from scratch on the address of another version, such as with Back", async () => {
    // By version, as v2's page also checks the active v2 against the catalog.
    getOntologyVersion.mockImplementation(
      (_api: unknown, _ns: unknown, version: number) =>
        Promise.resolve(version === 1 ? published(V1) : published()),
    );
    renderPage(
      "/namespaces/ns/ontology/versions/1",
      "/namespaces/ns/ontology/versions/2",
    );
    expect(await heading()).toHaveTextContent(/^v2/);
    fireEvent.click(screen.getByRole("button", { name: "Browser back" }));
    await waitFor(() =>
      expect(getOntologyVersion).toHaveBeenLastCalledWith(api, "ns", 1),
    );
    expect(await heading()).toHaveTextContent(/^v1/);
    // A bootstrap version came from the ontology that was there before.
    expect(summary()["Version source"]).toHaveTextContent("Existing ontology");
    expect(within(summary()["Version source"]).queryByRole("link")).toBeNull();
  });

  it("leaves going back to the breadcrumb, and gives Refresh less weight than the deploy action", async () => {
    renderPage();
    await screen.findByRole("button", { name: "Redeploy v2" });
    expect(
      screen.queryByRole("button", { name: "Back to versions" }),
    ).toBeNull();
    // An icon button, named for screen readers, with no text of its own.
    const refresh = screen.getByRole("button", { name: "Refresh" });
    expect(refresh).toHaveTextContent(/^$/);
    expect(
      screen.getByRole("button", { name: "Redeploy v2" }),
    ).toHaveTextContent("Redeploy v2");
  });

  it("lists each file in the download menu with its size, as the Files tab is gone", async () => {
    renderPage();
    await heading();
    expect(screen.queryByRole("tab", { name: /^Files/ })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Download one file" }));
    const item = await screen.findByRole("menuitem", { name: /ontology\.ttl/ });
    expect(item).toHaveAttribute(
      "href",
      "https://s3.example/ontology.ttl?sig=1",
    );
    expect(item).toHaveTextContent("2.0 KB");
  });

  it("says when it was published when no publisher was recorded", async () => {
    getOntologyVersion.mockResolvedValue(published({ ...V2, createdBy: null }));
    renderPage();
    await heading();
    expect(
      screen.getByText(new RegExp(`^Published ${CLOUDSCAPE_TIME}$`)),
    ).toBeInTheDocument();
  });

  describe("help", () => {
    it("registers its help as the page's own, under the (i) icon of the app's help", async () => {
      renderPage();
      await heading();
      const pageHelp = drawers.find((d) => d.id === "version-help")!;
      expect(isPageHelpDrawer(pageHelp.id)).toBe(true);
      expect(pageHelp.trigger).toEqual({ iconSvg: INFO_ICON });
    });

    it("opens its own help from the Version summary's Info link, and moves focus to its heading", async () => {
      renderPage();
      await screen.findByRole("button", { name: "Redeploy v2" });
      fireEvent.click(
        screen.getByRole("button", { name: "Info about the version summary" }),
      );
      expect(
        help().getByRole("heading", { name: "About the version page" }),
      ).toBe(document.activeElement);
      // The definitions the Versions help also gives, word for word.
      expect(
        help().getByText(
          "The newest published version. Every new version starts from it.",
        ),
      ).toBeInTheDocument();
      expect(
        help().getByText(
          "Make an older version active. No version is created or removed.",
        ),
      ).toBeInTheDocument();
      // What Download all (.zip) saves, now that the Files tab is gone.
      expect(
        help().getByText(
          /manifest\.json, which lists each file's size and SHA-256 checksum/,
        ),
      ).toBeInTheDocument();
      // Each deployment step, and what a failed one leaves.
      expect(help().getByText("Update search index")).toBeInTheDocument();
      expect(
        help().getByText(
          "Computes search embeddings for the version's terms and replaces the previous ones.",
        ),
      ).toBeInTheDocument();
      expect(
        help().getByText(/^Each step is retried and checkpointed\./),
      ).toBeInTheDocument();
      expect(
        help().getByText(/^Search embeddings are not versioned/),
      ).toBeInTheDocument();
    });

    it("opens the help on the deployment steps from the Deployment tab's Info link", async () => {
      renderPage();
      await screen.findByRole("button", { name: "Redeploy v2" });
      const panel = openTab("Deployment");
      fireEvent.click(
        within(panel).getByRole("button", { name: "Info about deployments" }),
      );
      expect(help().getByRole("heading", { name: "Deployment steps" })).toBe(
        document.activeElement,
      );
    });

    it("names its toolbar button, and takes its help away with the page", async () => {
      const view = renderPage();
      await heading();
      fireEvent.click(
        screen.getByRole("button", { name: "Version page help" }),
      );
      expect(
        screen.getByRole("complementary", { name: "Version page help" }),
      ).toBeInTheDocument();
      view.unmount();
      expect(
        screen.queryByRole("complementary", { name: "Version page help" }),
      ).toBeNull();
    });
  });

  describe("each tab has its own URL", () => {
    it.each([
      ["?tab=changes", "Changes"],
      ["?tab=deployment", "Deployment"],
    ])("opens %s on its tab, %s", async (search, label) => {
      renderPage(`/namespaces/ns/ontology/versions/2${search}`);
      await heading();
      expect(selectedTab()).toBe(label);
    });

    // A link to the Files tab, which is gone, opens Changes.
    it.each(["", "?tab=", "?tab=history", "?tab=files", "?tab=Files"])(
      "opens Changes for %j",
      async (search) => {
        renderPage(`/namespaces/ns/ontology/versions/2${search}`);
        await heading();
        expect(selectedTab()).toBe("Changes");
      },
    );

    it("puts the tab chosen into the URL in place of the entry, and keeps the URL's other parameters", async () => {
      renderPage(
        "/namespaces/ns/ontology?tab=versions",
        "/namespaces/ns/ontology/versions/2?from=home",
      );
      await heading();
      openTab("Deployment");
      expect(address()).toBe(
        "/namespaces/ns/ontology/versions/2?from=home&tab=deployment",
      );
      openTab("Changes");
      expect(address()).toBe(
        "/namespaces/ns/ontology/versions/2?from=home&tab=changes",
      );

      // Back leaves the page: the tabs added nothing to the history.
      fireEvent.click(screen.getByRole("button", { name: "Browser back" }));
      expect(screen.getByTestId("where")).toHaveTextContent(
        "/namespaces/ns/ontology?tab=versions",
      );
    });

    it("links the base version in the Changes tab's header to its page", async () => {
      renderPage();
      await heading();
      fireEvent.click(
        within(
          screen.getByRole("heading", { name: /^Changes from/ }),
        ).getByRole("link", { name: "v1" }),
      );
      // v1's own page, read anew.
      expect(address()).toBe("/namespaces/ns/ontology/versions/1");
      await waitFor(() =>
        expect(getOntologyVersion).toHaveBeenLastCalledWith(api, "ns", 1),
      );
    });
  });

  describe("the deploy action", () => {
    it("deploys a version newer than the active one", async () => {
      listOntologyVersions.mockResolvedValue(
        deploymentsState({
          activeVersion: 1,
          latestDeployment: null,
          servingDeployment: null,
        }),
      );
      renderPage();
      expect(await heading()).toHaveTextContent(/^v2$/);
      fireEvent.click(await screen.findByRole("button", { name: "Deploy v2" }));
      expect(await dialogHeading()).toHaveTextContent(/^Deploy v2$/);
      expect(
        within(screen.getByRole("dialog")).getByText(
          "v2 becomes active. Answers use it within a few minutes.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/^No version is created or removed/),
      ).toBeNull();
    });

    it("rolls back to an older version, saying first that it creates no version", async () => {
      getOntologyVersion.mockResolvedValue(published(V1));
      renderPage("/namespaces/ns/ontology/versions/1");
      fireEvent.click(
        await screen.findByRole("button", { name: "Roll back to v1" }),
      );
      const dialog = within(await screen.findByRole("dialog"));
      expect(dialog.getByRole("heading")).toHaveTextContent(
        /^Roll back to v1$/,
      );
      // Latest is v2, the newest published version the page read.
      expect(dialog.getByText(ROLLBACK_NOTE)).toBeInTheDocument();
      const confirm = dialog.getByRole("button", { name: "Roll back to v1" });
      await waitFor(() =>
        expect(confirm).not.toHaveAttribute("aria-disabled", "true"),
      );
      fireEvent.click(confirm);
      await waitFor(() =>
        expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 1, []),
      );
      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
      // The deploy is followed: the namespace's deployments are read again.
      await waitFor(() =>
        expect(listOntologyVersions).toHaveBeenCalledTimes(2),
      );
    });

    it("is not offered to a role that only reads, which can still download", async () => {
      access.canManage = false;
      renderPage();
      const redeploy = await screen.findByRole("button", {
        name: "Redeploy v2",
      });
      expect(redeploy).toHaveAttribute("aria-disabled", "true");
      expect(redeploy).toHaveAccessibleDescription(
        "Your role on this namespace cannot deploy or roll back versions.",
      );
      fireEvent.click(redeploy);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Download all (.zip)" }),
      ).not.toHaveAttribute("aria-disabled", "true");
    });

    it("waits for the namespace's deployments before it is offered", async () => {
      listOntologyVersions.mockReturnValue(new Promise(() => {}));
      renderPage();
      await heading();
      expect(screen.queryByRole("button", { name: /v2$/ })).toBeNull();
    });
  });

  it("marks a version of a deleted ontology as retired and offers no deploy for it", async () => {
    listOntologyVersions.mockResolvedValue(
      deploymentsState({ activeVersion: null, resetAfterVersion: 2 }),
    );
    renderPage();
    expect(await heading()).toHaveTextContent(/^v2$/);
    const deploy = await screen.findByRole("button", { name: "Deploy v2" });
    expect(summary().Status).toHaveTextContent(/^Retired$/);
    expect(deploy).toHaveAttribute("aria-disabled", "true");
    expect(deploy).toHaveAccessibleDescription(
      "v2 belongs to a deleted ontology and cannot be deployed.",
    );
    // Its last deployment says what became of it.
    const panel = openTab("Deployment");
    expect(
      within(panel).getByText("Retired: its ontology was deleted"),
    ).toBeInTheDocument();
  });

  describe("the Deployment tab", () => {
    it("shows the namespace's last deployment when it is of this version, with who requested it and each step", async () => {
      renderPage();
      await screen.findByRole("button", { name: "Redeploy v2" });
      const panel = openTab("Deployment");
      expect(
        within(panel)
          .getAllByRole("heading")
          .map((h) => h.textContent),
      ).toEqual(["Recent deployments", "Latest deployment"]);
      const shown = pairs(panel);
      expect(shown.Status).toHaveTextContent("Deployed");
      expect(shown["Requested by"]).toHaveTextContent("alice@example.com");
      expect(shown.Started).toHaveTextContent(
        new RegExp(`^${CLOUDSCAPE_TIME}$`),
      );
      expect(within(panel).getAllByRole("img", { name: "Done" })).toHaveLength(
        6,
      );
      // Which deployments these are, and that older ones are left out.
      expect(
        within(panel).getByText(
          "Up to three recent deployments of v2: the latest one, the one serving now, and the one started when v2 was published. Older deployments are not shown.",
        ),
      ).toBeInTheDocument();
    });

    it("adds the deployment its accept started and the one that changed what is served, newest first", async () => {
      const accepted = deployment("20261119T100500Z-acpt", 2, {
        requestedBy: "carol",
      });
      const serving = deployment("20261119T120000Z-srv", 2, {
        requestedBy: "dave",
      });
      listOntologyVersions.mockResolvedValue(
        deploymentsState({
          // A later deployment of v3 failed before its swap: v2 is still served.
          latestDeployment: deployment("20261119T130000Z-v3", 3, {
            status: "DEPLOY_FAILED",
            progress: { stage: "failed" },
          }),
          servingDeployment: serving,
        }),
      );
      getProposal.mockResolvedValue({
        proposal_id: "p-2",
        auto_deploy_id: accepted.deploymentId,
      });
      getOntologyDeployment.mockResolvedValue(accepted);
      renderPage();
      await screen.findByRole("button", { name: "Redeploy v2" });
      await waitFor(() =>
        expect(getOntologyDeployment).toHaveBeenCalledWith(
          api,
          "ns",
          accepted.deploymentId,
        ),
      );
      expect(getProposal).toHaveBeenCalledWith(api, "ns", "p-2");
      const panel = openTab("Deployment");
      await waitFor(() =>
        expect(
          within(panel)
            .getAllByRole("heading")
            .map((h) => h.textContent),
        ).toEqual(["Recent deployments", "Serving now", "At publish"]),
      );
      expect(within(panel).getByText("dave")).toBeInTheDocument();
      expect(within(panel).getByText("carol")).toBeInTheDocument();
    });

    it("shows a deployment once when it has several roles", async () => {
      getProposal.mockResolvedValue({
        proposal_id: "p-2",
        auto_deploy_id: DEPLOYED_V2.deploymentId,
      });
      getOntologyDeployment.mockResolvedValue(DEPLOYED_V2);
      renderPage();
      await waitFor(() => expect(getOntologyDeployment).toHaveBeenCalled());
      const panel = openTab("Deployment");
      expect(within(panel).getAllByRole("heading")).toHaveLength(2);
    });

    it("says when none of the deployments it can show is of this version", async () => {
      listOntologyVersions.mockResolvedValue(
        deploymentsState({
          activeVersion: 3,
          latestDeployment: deployment("20261120T100000Z-v3", 3),
          servingDeployment: deployment("20261120T100000Z-v3", 3),
        }),
      );
      // The accept started a deployment, but of another version.
      getProposal.mockResolvedValue({
        proposal_id: "p-2",
        auto_deploy_id: "20261119T100500Z-other",
      });
      getOntologyDeployment.mockResolvedValue(
        deployment("20261119T100500Z-other", 3),
      );
      renderPage();
      await waitFor(() => expect(getOntologyDeployment).toHaveBeenCalled());
      const panel = openTab("Deployment");
      expect(
        within(panel).getByText("No deployments to show."),
      ).toBeInTheDocument();
    });

    it("does not look for an accept's deployment of a version no proposal published", async () => {
      getOntologyVersion.mockResolvedValue(published(V1));
      listOntologyVersions.mockResolvedValue(
        deploymentsState({
          activeVersion: 1,
          latestDeployment: null,
          servingDeployment: null,
        }),
      );
      renderPage("/namespaces/ns/ontology/versions/1");
      await screen.findByRole("button", { name: "Redeploy v1" });
      expect(getProposal).not.toHaveBeenCalled();
    });

    it("leaves the accept's deployment out when it cannot be read", async () => {
      getProposal.mockRejectedValue(new Error("Forbidden"));
      renderPage();
      await waitFor(() => expect(getProposal).toHaveBeenCalled());
      await screen.findByRole("button", { name: "Redeploy v2" });
      expect(alertHeadings()).toEqual([]);
      const panel = openTab("Deployment");
      expect(within(panel).getAllByRole("heading")).toHaveLength(2);
    });
  });

  describe("deployment alerts", () => {
    const FAILED_V2 = deployment("20261119T110000Z-fail", 2, {
      status: "DEPLOY_FAILED",
      progress: { stage: "done", swap: "failed" },
      error: "SwapFailed: boom",
      requestedBy: "bob",
    });

    it("explains a failed deployment of this version, retries it, and keeps the reason in the Deployment tab", async () => {
      listOntologyVersions.mockResolvedValue(
        deploymentsState({
          activeVersion: 1,
          latestDeployment: FAILED_V2,
          servingDeployment: null,
        }),
      );
      // The deployment its accept started is the one that failed.
      getProposal.mockResolvedValue({
        proposal_id: "p-2",
        auto_deploy_id: FAILED_V2.deploymentId,
      });
      getOntologyDeployment.mockResolvedValue(FAILED_V2);
      renderPage();
      expect(
        await screen.findByText(
          "The deployment stopped here, before it changed what is served.",
        ),
      ).toBeInTheDocument();
      const failed = alertHeaded("Deployment of v2 failed");
      expect(
        within(openDetails(failed.element)).getByText("SwapFailed: boom"),
      ).toBeInTheDocument();
      expect(summary().Status).toHaveTextContent("Deploy failed");

      const action = failed.action();
      if (!action) throw new Error("the alert has no action");
      fireEvent.click(within(action).getByRole("button", { name: "Retry" }));
      expect(await dialogHeading()).toHaveTextContent(/^Deploy v2$/);
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Cancel",
        }),
      );

      failed.dismiss();
      await waitFor(() =>
        expect(alertHeadings()).not.toContain("Deployment of v2 failed"),
      );
      const panel = openTab("Deployment");
      expect(
        within(openDetails(panel)).getByText("SwapFailed: boom"),
      ).toBeInTheDocument();
      const failedStep = step(panel, "Switch served ontology");
      expect(
        within(failedStep).getByRole("img", { name: "Failed" }),
      ).toBeInTheDocument();
      // The card's status says only that it failed: the step says that what
      // is served did not change.
      expect(
        within(failedStep).getByText(
          "The deployment stopped here, before it changed what is served.",
        ),
      ).toBeInTheDocument();
    });

    it("asks to redeploy a version left half-deployed, from the alert and the header", async () => {
      const partial = deployment("20261119T110000Z-part", 2, {
        status: "DEPLOY_FAILED",
        partial: true,
        progress: { stage: "done", swap: "done", embeddings: "failed" },
      });
      listOntologyVersions.mockResolvedValue(
        deploymentsState({
          activeVersion: 1,
          latestDeployment: partial,
          servingDeployment: partial,
        }),
      );
      renderPage();
      expect(await screen.findByText("Redeploy required")).toBeInTheDocument();
      expect(summary().Status).toHaveTextContent("Partially deployed");
      expect(
        screen.getAllByRole("button", { name: "Redeploy v2" }),
      ).toHaveLength(2);
      const action = alertHeaded("Redeploy required").action();
      if (!action) throw new Error("the alert has no action");
      fireEvent.click(
        within(action).getByRole("button", { name: "Redeploy v2" }),
      );
      expect(await dialogHeading()).toHaveTextContent(/^Redeploy v2$/);
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Cancel",
        }),
      );
      // Its card's failed step came after it began to change what is served.
      const panel = openTab("Deployment");
      expect(
        within(panel)
          .getByText(
            "The deployment stopped here, after it began to change what is served.",
          )
          .closest("li"),
      ).toHaveTextContent(/^Update search index/);
    });

    it("shows no alert about a deployment of another version, but waits for it to deploy", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const running = deployment("20261119T130000Z-v3", 3, {
          status: "DEPLOYING",
          progress: { stage: "done" },
        });
        listOntologyVersions
          .mockResolvedValueOnce(
            deploymentsState({ latestDeployment: running }),
          )
          .mockResolvedValue(
            deploymentsState({
              activeVersion: 3,
              latestDeployment: { ...running, status: "DEPLOYED" },
              servingDeployment: { ...running, status: "DEPLOYED" },
            }),
          );
        renderPage();
        const deploy = await screen.findByRole("button", {
          name: "Redeploy v2",
        });
        expect(deploy).toHaveAttribute("aria-disabled", "true");
        expect(deploy).toHaveAccessibleDescription("A deployment is running");
        expect(alertHeadings()).toEqual([]);

        // Once v3 is deployed, v2 is the older one.
        await advance(3100);
        expect(
          await screen.findByRole("button", { name: "Roll back to v2" }),
        ).not.toHaveAttribute("aria-disabled", "true");
        // Its end is not news on this page.
        expect(alertHeadings()).toEqual([]);
      } finally {
        vi.useRealTimers();
      }
    });

    it("follows a deployment of this version step by step and says when it is deployed", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const running = deployment("20261119T130000Z-v2", 2, {
          status: "DEPLOYING",
          progress: { stage: "done" },
          requestedBy: "carol",
        });
        listOntologyVersions
          .mockResolvedValueOnce(
            deploymentsState({ activeVersion: 1, latestDeployment: running }),
          )
          .mockResolvedValue(
            deploymentsState({
              latestDeployment: { ...running, status: "DEPLOYED" },
            }),
          );
        renderPage();
        expect(
          await screen.findByText("Requested by carol"),
        ).toBeInTheDocument();
        const deploying = alertHeaded("Deploying v2").element;
        expect(
          within(step(deploying, "Switch served ontology")).getByRole("img", {
            name: "In progress",
          }),
        ).toBeInTheDocument();
        expect(summary().Status).toHaveTextContent("Deploying…");
        await advance(1100);
        expect(announced()).toContain("Deploying v2");

        await advance(3100);
        expect(
          await screen.findByText(
            "Database queries use this version within a few minutes.",
          ),
        ).toBeInTheDocument();
        expect(alertHeadings()).toEqual(["v2 is deployed"]);
        await advance(1100);
        expect(announced()).toContain("v2 is deployed");

        // DEPLOYED ends the polling.
        const reads = listOntologyVersions.mock.calls.length;
        for (let i = 0; i < 5; i++) await advance(3100);
        expect(listOntologyVersions).toHaveBeenCalledTimes(reads);
      } finally {
        vi.useRealTimers();
      }
    });
  });

  describe("the source catalog", () => {
    /** The catalog check's answer for v2, which finds member.home_state missing. */
    function withGaps(gaps: object = {}) {
      return {
        ...published(),
        catalogGaps: {
          missingTables: [],
          missingColumns: [
            {
              table: "member",
              column: "home_state",
              iris: ["https://e/o#member_homeState"],
            },
          ],
          ...gaps,
        },
      };
    }
    /**
     * GetOntologyVersion as the page calls it: its own reads answer
     * published(), and its catalog check (checkCatalog) answers `check()`.
     */
    function answerCheck(check: () => Promise<unknown>) {
      getOntologyVersion.mockImplementation(
        (
          _api: unknown,
          _ns: unknown,
          _version: unknown,
          opts?: { checkCatalog?: boolean },
        ) => (opts?.checkCatalog ? check() : Promise.resolve(published())),
      );
    }
    /** The page's own read, then the catalog check in a read of its own. */
    const READ_THEN_CHECK = [
      [api, "ns", 2],
      [api, "ns", 2, { checkCatalog: true }],
    ];
    const HEADER =
      "v2, the active version, maps columns that are not in the approved source catalog";
    const BODY =
      "Queries that read member.home_state fail. Approve the source's re-scan, or re-induce the source and accept its proposal and deploy the new version, or roll back to a version that does not map them.";

    it("loads with its own read, then checks the active version in a read of its own and warns after the deployment alerts", async () => {
      const partial = deployment("20261119T110000Z-part", 2, {
        status: "DEPLOY_FAILED",
        partial: true,
        progress: { stage: "done", swap: "done", embeddings: "failed" },
      });
      listOntologyVersions.mockResolvedValue(
        deploymentsState({
          latestDeployment: partial,
          servingDeployment: partial,
        }),
      );
      answerCheck(() => Promise.resolve(withGaps()));
      renderPage();
      await screen.findByText("Redeploy required");
      await waitFor(() =>
        expect(alertHeadings()).toEqual(["Redeploy required", HEADER]),
      );
      // The page does not wait for the catalog: its own read leaves it out.
      expect(getOntologyVersion.mock.calls).toEqual(READ_THEN_CHECK);
      const alert = alertHeaded(HEADER).element;
      expect(within(alert).getByText(BODY)).toBeInTheDocument();
      // The page is the version's own: nothing to link to.
      expect(within(alert).queryByRole("link")).toBeNull();
    });

    it("makes no catalog read on the page of a version that is not active", async () => {
      listOntologyVersions.mockResolvedValue(
        deploymentsState({ versions: [V2, V1], activeVersion: 1 }),
      );
      answerCheck(() => Promise.resolve(withGaps()));
      renderPage();
      await screen.findByRole("button", { name: "Deploy v2" });
      // The proposal is read once the deployments are, when a check would start.
      await waitFor(() => expect(getProposal).toHaveBeenCalled());
      expect(getOntologyVersion.mock.calls).toEqual([[api, "ns", 2]]);
      expect(alertHeadings()).toEqual([]);
    });

    it.each([
      [
        "finds nothing",
        () => Promise.resolve(withGaps({ missingColumns: [] })),
      ],
      [
        "cannot read the catalog",
        () =>
          Promise.resolve(
            withGaps({
              missingColumns: [],
              error: "The source catalog could not be checked.",
              errorCode: "CATALOG_UNREADABLE",
            }),
          ),
      ],
      ["did not run", () => Promise.resolve(published())],
      ["fails", () => Promise.reject(new Error("Throttled"))],
    ])("says nothing when the check %s", async (_case, check) => {
      answerCheck(check);
      renderPage();
      await screen.findByRole("button", { name: "Redeploy v2" });
      await waitFor(() =>
        expect(getOntologyVersion.mock.calls).toEqual(READ_THEN_CHECK),
      );
      expect(alertHeadings()).toEqual([]);
      expect(screen.queryByText("Throttled")).toBeNull();
    });

    it("checks the catalog once a visit, not on Refresh or the read for fresh links, and keeps its warning", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        answerCheck(() => Promise.resolve(withGaps()));
        renderPage();
        await waitFor(() => expect(alertHeadings()).toEqual([HEADER]));

        fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
        await waitFor(() =>
          expect(getOntologyVersion).toHaveBeenCalledTimes(3),
        );
        // The links last an hour; the version is read again after 50 minutes.
        await advance(50 * 60 * 1000);
        await waitFor(() =>
          expect(getOntologyVersion).toHaveBeenCalledTimes(4),
        );
        expect(getOntologyVersion.mock.calls).toEqual([
          ...READ_THEN_CHECK,
          [api, "ns", 2],
          [api, "ns", 2],
        ]);
        expect(alertHeadings()).toEqual([HEADER]);
      } finally {
        vi.useRealTimers();
      }
    });

    it("does not check the catalog again on the polls while a deployment runs", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        listOntologyVersions.mockResolvedValue(
          deploymentsState({
            latestDeployment: deployment("20261119T130000Z-v2", 2, {
              status: "DEPLOYING",
              progress: { stage: "done" },
            }),
          }),
        );
        answerCheck(() => Promise.resolve(withGaps()));
        renderPage();
        await waitFor(() => expect(alertHeadings()).toContain(HEADER));

        await advance(3100);
        await advance(3100);
        expect(listOntologyVersions).toHaveBeenCalledTimes(3);
        expect(getOntologyVersion.mock.calls).toEqual(READ_THEN_CHECK);
        expect(alertHeadings()).toContain(HEADER);
      } finally {
        vi.useRealTimers();
      }
    });

    it("checks the catalog once the page loads, also by Retry after its first read failed", async () => {
      answerCheck(() => Promise.resolve(withGaps()));
      getOntologyVersion.mockRejectedValueOnce(
        new Error("Service Unavailable"),
      );
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
      await waitFor(() => expect(alertHeadings()).toEqual([HEADER]));
      expect(getOntologyVersion.mock.calls).toEqual([
        [api, "ns", 2],
        ...READ_THEN_CHECK,
      ]);
    });

    it("checks the catalog when this version becomes active, and warns", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const running = deployment("20261119T130000Z-v2", 2, {
          status: "DEPLOYING",
          progress: { stage: "done" },
        });
        listOntologyVersions
          .mockResolvedValueOnce(
            deploymentsState({ activeVersion: 1, latestDeployment: running }),
          )
          .mockResolvedValue(
            deploymentsState({
              latestDeployment: { ...running, status: "DEPLOYED" },
            }),
          );
        answerCheck(() => Promise.resolve(withGaps()));
        renderPage();
        // Not active yet: v1 is, so nothing is checked.
        await waitFor(() => expect(alertHeadings()).toEqual(["Deploying v2"]));
        expect(getOntologyVersion.mock.calls).toEqual([[api, "ns", 2]]);

        await advance(3100);
        await waitFor(() =>
          expect(alertHeadings()).toEqual(["v2 is deployed", HEADER]),
        );
        expect(getOntologyVersion.mock.calls).toEqual(READ_THEN_CHECK);
      } finally {
        vi.useRealTimers();
      }
    });
  });

  describe("a version not published", () => {
    it("waits for a publishing version, then shows its changes and catches the accept's deployment", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        getOntologyVersion
          .mockResolvedValueOnce(
            unpublished({ ...V2, status: "PUBLISHING", diffSummary: null }),
          )
          .mockResolvedValue(published());
        listOntologyVersions
          .mockResolvedValueOnce(
            deploymentsState({
              activeVersion: 1,
              latestDeployment: null,
              servingDeployment: null,
            }),
          )
          .mockResolvedValueOnce(
            deploymentsState({
              activeVersion: 1,
              latestDeployment: null,
              servingDeployment: null,
            }),
          )
          .mockResolvedValue(
            deploymentsState({
              activeVersion: 1,
              latestDeployment: deployment("20261119T100500Z-auto", 2, {
                status: "DEPLOYING",
                progress: {},
              }),
              servingDeployment: null,
            }),
          );
        renderPage();
        expect(
          await screen.findByText(
            "This version is still publishing. Its changes and files appear when it is published.",
          ),
        ).toBeInTheDocument();
        expect(summary().Status).toHaveTextContent("Publishing…");
        expect(screen.queryByRole("tab")).toBeNull();
        // Not published yet, so no line says when it was.
        expect(screen.queryByText(/^Published /)).toBeNull();
        expect(
          await screen.findByRole("button", { name: "Deploy v2" }),
        ).toHaveAccessibleDescription(
          "Only a published version can be deployed.",
        );
        expect(
          screen.getByRole("button", { name: "Download all (.zip)" }),
        ).toHaveAccessibleDescription(
          "Only a published version has files to download.",
        );

        await advance(3100);
        expect(
          await screen.findByRole("tab", { name: "Changes" }),
        ).toBeInTheDocument();
        expect(
          screen.queryByText(/This version is still publishing/),
        ).toBeNull();
        // A published version is not read again while the page stays open.
        expect(getOntologyVersion).toHaveBeenCalledTimes(2);

        // The deployments are read a few times more, which catches the auto-deploy.
        await advance(3100);
        await advance(3100);
        await waitFor(() => expect(alertHeadings()).toContain("Deploying v2"));
        expect(getOntologyVersion).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    });

    it("stops reading the deployments once a publishing version can no longer be read", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        getOntologyVersion
          .mockResolvedValueOnce(
            unpublished({ ...V2, status: "PUBLISHING", diffSummary: null }),
          )
          .mockRejectedValue(new Error("Service Unavailable"));
        listOntologyVersions.mockResolvedValue(
          deploymentsState({
            activeVersion: 1,
            latestDeployment: null,
            servingDeployment: null,
          }),
        );
        renderPage();
        expect(
          await screen.findByText(
            "This version is still publishing. Its changes and files appear when it is published.",
          ),
        ).toBeInTheDocument();

        // Four failed reads of the version in a row end its poll, and with
        // it the poll of the deployments, though the list still answers.
        for (let i = 0; i < 6; i++) await advance(3100);
        expect(alertHeadings()).toContain("Could not load version details");
        expect(getOntologyVersion).toHaveBeenCalledTimes(5);
        const reads = listOntologyVersions.mock.calls.length;
        for (let i = 0; i < 5; i++) await advance(3100);
        expect(getOntologyVersion).toHaveBeenCalledTimes(5);
        expect(listOntologyVersions).toHaveBeenCalledTimes(reads);
      } finally {
        vi.useRealTimers();
      }
    });

    it("says why a version failed to publish", async () => {
      getOntologyVersion.mockResolvedValue(
        unpublished({
          ...V2,
          status: "PUBLISH_FAILED",
          error: "The Turtle did not parse",
        }),
      );
      renderPage();
      expect(
        await screen.findByText("The Turtle did not parse"),
      ).toBeInTheDocument();
      expect(alertHeadings()).toContain("Publish failed");
      expect(screen.queryByRole("tab")).toBeNull();
      // It was never published, so it says so nowhere.
      expect(screen.queryByText(/^Published /)).toBeNull();
      expect(summary().Status).toHaveTextContent("Publish failed");
    });

    it("says when no reason was recorded", async () => {
      getOntologyVersion.mockResolvedValue(
        unpublished({ ...V2, status: "PUBLISH_FAILED" }),
      );
      renderPage();
      expect(
        await screen.findByText("No reason was recorded."),
      ).toBeInTheDocument();
    });
  });

  describe("reads", () => {
    it("does not poll a published version, and reads it again for fresh download links after 50 minutes", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        renderPage();
        await screen.findByRole("button", { name: "Redeploy v2" });
        await advance(10_000);
        // Its read, and the active version's catalog check.
        expect(getOntologyVersion).toHaveBeenCalledTimes(2);
        expect(listOntologyVersions).toHaveBeenCalledTimes(1);

        // The links last an hour; the version is read again after 50 minutes.
        await advance(50 * 60 * 1000);
        await waitFor(() =>
          expect(getOntologyVersion).toHaveBeenCalledTimes(3),
        );
        await advance(10_000);
        expect(getOntologyVersion).toHaveBeenCalledTimes(3);
      } finally {
        vi.useRealTimers();
      }
    });

    it("catches the deployment its accept starts after the page opened on the published version", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const auto = deployment("20261119T100500Z-auto", 2, {
          status: "DEPLOYING",
          progress: {},
        });
        listOntologyVersions
          .mockResolvedValueOnce(
            deploymentsState({
              activeVersion: 1,
              latestDeployment: null,
              servingDeployment: null,
            }),
          )
          .mockResolvedValue(
            deploymentsState({
              activeVersion: 1,
              latestDeployment: auto,
              servingDeployment: null,
            }),
          );
        // v2 is published, but its accept has not yet recorded the deployment it starts.
        getProposal
          .mockResolvedValueOnce({ proposal_id: "p-2", status: "accepted" })
          .mockResolvedValue({
            proposal_id: "p-2",
            status: "accepted",
            auto_deploy_id: auto.deploymentId,
          });
        getOntologyDeployment.mockResolvedValue(auto);
        renderPage();
        expect(
          await screen.findByRole("button", { name: "Deploy v2" }),
        ).not.toHaveAttribute("aria-disabled", "true");
        await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(1));

        await advance(3100);
        await waitFor(() => expect(alertHeadings()).toContain("Deploying v2"));
        expect(
          screen.getByRole("button", { name: "Deploy v2" }),
        ).toHaveAccessibleDescription("A deployment is running");
        // The new latest deployment sends it back to the proposal, which names it now.
        await waitFor(() =>
          expect(getOntologyDeployment).toHaveBeenCalledWith(
            api,
            "ns",
            auto.deploymentId,
          ),
        );
        expect(getProposal).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    });

    it("does not wait for a deployment when its accept held it", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        listOntologyVersions.mockResolvedValue(
          deploymentsState({
            activeVersion: 1,
            latestDeployment: null,
            servingDeployment: null,
          }),
        );
        getProposal.mockResolvedValue({
          proposal_id: "p-2",
          status: "accepted",
          auto_deploy_held: { reason: "DEPLOY_IN_PROGRESS" },
        });
        renderPage();
        await screen.findByRole("button", { name: "Deploy v2" });
        await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(1));
        await advance(15_000);
        expect(listOntologyVersions).toHaveBeenCalledTimes(1);
      } finally {
        vi.useRealTimers();
      }
    });

    it("reads everything again on Refresh", async () => {
      renderPage();
      await screen.findByRole("button", { name: "Redeploy v2" });
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      // After its read and the active version's catalog check, which Refresh
      // does not make again.
      await waitFor(() => expect(getOntologyVersion).toHaveBeenCalledTimes(3));
      expect(getOntologyVersion).toHaveBeenLastCalledWith(api, "ns", 2);
      expect(listOntologyVersions).toHaveBeenCalledTimes(2);
      await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(2));
    });

    it("keeps what it shows when a later read fails, and says so", async () => {
      getOntologyVersion
        .mockResolvedValueOnce(published())
        // The active version's catalog check, made once the page loaded.
        .mockResolvedValueOnce(published())
        .mockRejectedValueOnce(new Error("Service Unavailable"));
      renderPage();
      await screen.findByRole("button", { name: "Redeploy v2" });
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      expect(
        await screen.findByText("Service Unavailable"),
      ).toBeInTheDocument();
      expect(alertHeadings()).toContain("Could not load version details");
      expect(screen.getByRole("tab", { name: "Changes" })).toBeInTheDocument();

      fireEvent.click(
        within(alertHeaded("Could not load version details").element).getByRole(
          "button",
          { name: "Retry" },
        ),
      );
      await waitFor(() =>
        expect(alertHeadings()).not.toContain("Could not load version details"),
      );
    });

    it("offers Retry when the version cannot be read", async () => {
      getOntologyVersion
        .mockRejectedValueOnce(new Error("Version 2 has a corrupt diff.json"))
        .mockResolvedValue(published());
      renderPage();
      expect(
        await screen.findByText("Version 2 has a corrupt diff.json"),
      ).toBeInTheDocument();
      expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await heading()).toHaveTextContent(/^v2$/);
    });

    it("says when the namespace has no such version", async () => {
      getOntologyVersion.mockRejectedValue(
        new ApiError(404, "NotFound", "Version 7 not found"),
      );
      renderPage("/namespaces/ns/ontology/versions/7");
      expect(await screen.findByText("Version not found")).toBeInTheDocument();
      expect(
        screen.getByText("This namespace has no version v7."),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Back to versions" }));
      expect(screen.getByTestId("where")).toHaveTextContent(
        "/namespaces/ns/ontology?tab=versions",
      );
    });

    it("offers Retry when the namespace's deployments cannot be read, and the deploy action once they are", async () => {
      listOntologyVersions
        .mockRejectedValueOnce(new Error("Throttled"))
        .mockResolvedValue(deploymentsState());
      renderPage();
      expect(await screen.findByText("Throttled")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Redeploy v2" })).toBeNull();
      fireEvent.click(
        within(alertHeaded("Could not load deployments").element).getByRole(
          "button",
          { name: "Retry" },
        ),
      );
      expect(
        await screen.findByRole("button", { name: "Redeploy v2" }),
      ).toBeInTheDocument();
      expect(alertHeadings()).toEqual([]);
    });
  });

  describe("Download all (.zip)", () => {
    it("saves the zip and shows that it is working meanwhile", async () => {
      let finish: (name: string) => void = () => {};
      downloadVersionSnapshot.mockReturnValue(
        new Promise((resolve) => (finish = resolve)),
      );
      renderPage();
      await heading();
      fireEvent.click(
        screen.getByRole("button", { name: "Download all (.zip)" }),
      );
      expect(downloadVersionSnapshot).toHaveBeenCalledWith(
        api,
        "ns",
        2,
        expect.any(AbortSignal),
      );
      expect(await screen.findByText("Preparing download")).toBeInTheDocument();

      await act(async () => finish("ns-v2.zip"));
      await waitFor(() =>
        expect(screen.queryByText("Preparing download")).toBeNull(),
      );
      expect(alertHeadings()).not.toContain("Could not download ns-v2.zip");
      // The browser shows the file; a screen reader hears that it is done.
      await waitFor(
        () => expect(announced()).toContain("Downloaded ns-v2.zip."),
        { timeout: 2500 },
      );
    });

    it("names what failed and points at the single files", async () => {
      downloadVersionSnapshot.mockRejectedValue(
        new SnapshotFileError("ontology.ttl", { kind: "status", status: 403 }),
      );
      renderPage();
      await heading();
      fireEvent.click(
        screen.getByRole("button", { name: "Download all (.zip)" }),
      );
      expect(
        await screen.findByText("Could not download ontology.ttl: HTTP 403"),
      ).toBeInTheDocument();
      const failed = alertHeaded("Could not download ns-v2.zip");
      expect(
        within(failed.element).getByText(
          "You can still download each file from the menu next to Download all (.zip).",
        ),
      ).toBeInTheDocument();

      // Trying again asks for fresh links again.
      downloadVersionSnapshot.mockRejectedValue(
        new Error("Version 2 not found"),
      );
      fireEvent.click(
        screen.getByRole("button", { name: "Download all (.zip)" }),
      );
      expect(
        await screen.findByText(
          "Could not prepare the download: Version 2 not found",
        ),
      ).toBeInTheDocument();
      expect(downloadVersionSnapshot).toHaveBeenCalledTimes(2);

      alertHeaded("Could not download ns-v2.zip").dismiss();
      await waitFor(() =>
        expect(alertHeadings()).not.toContain("Could not download ns-v2.zip"),
      );
    });

    it("stops a running zip when the page goes away", async () => {
      downloadVersionSnapshot.mockReturnValue(new Promise(() => {}));
      const view = renderPage();
      await heading();
      fireEvent.click(
        screen.getByRole("button", { name: "Download all (.zip)" }),
      );
      const signal: AbortSignal = downloadVersionSnapshot.mock.calls[0][3];
      expect(signal.aborted).toBe(false);
      view.unmount();
      expect(signal.aborted).toBe(true);
    });
  });
});
