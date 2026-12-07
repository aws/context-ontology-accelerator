// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  cleanup,
  act,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useParams,
} from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import {
  INFO_ICON,
  isPageHelpDrawer,
  ToolsPanelProvider,
  useToolsPanel,
  type DrawerDefinition,
} from "@components/ToolsPanelProvider";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { VersionsTab } from "./VersionsTab";

// The caller's role: true for one that can change the ontology (a data steward).
const access = vi.hoisted(() => ({ canManage: true }));
vi.mock("@api-hooks/use-can-manage-ontology", () => ({
  useCanManageOntology: () => access.canManage,
}));

const listOntologyVersions = vi.fn();
const getOntologyVersion = vi.fn();
const deployOntologyVersion = vi.fn();
vi.mock("../../../services/ontology-engine", () => ({
  listOntologyVersions: (...a: unknown[]) => listOntologyVersions(...a),
  getOntologyVersion: (...a: unknown[]) => getOntologyVersion(...a),
  deployOntologyVersion: (...a: unknown[]) => deployOntologyVersion(...a),
}));

const api = {
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  del: vi.fn(),
} as unknown as ApiClient;

const V1 = {
  version: 1,
  status: "PUBLISHED",
  ontologyId: "o",
  source: "BOOTSTRAP",
  createdBy: "system",
};
const V2 = {
  version: 2,
  status: "PUBLISHED",
  parentVersion: 1,
  ontologyId: "o",
  source: "PROPOSAL",
  sourceProposalId: "p-2",
  createdBy: "alice",
  // Noon UTC is the same calendar day in every time zone from UTC-11 to UTC+11.
  createdAt: "2026-11-19T12:00:00Z",
  diffSummary: { classes: { added: 3, removed: 1, changed: 0 } },
};

/** V2's change counts, as its row shows them. */
const V2_CHANGES = "From v1: classes 3 added, 1 removed";

function detail() {
  return {
    version: V2,
    manifest: {},
    diff: {},
    downloadUrls: {},
    breakingMetrics: [],
  };
}

/** A column a re-scan removed from the source, which a version still maps. */
const HOME_STATE = {
  table: "member",
  column: "home_state",
  iris: ["https://e/o#member_homeState"],
};

/** GetOntologyVersion with the catalog check, for a version that maps HOME_STATE. */
function withGaps(gaps: object = {}) {
  return {
    ...detail(),
    catalogGaps: { missingTables: [], missingColumns: [HOME_STATE], ...gaps },
  };
}

/** The warning for the active version, v{version}, with its columns. */
const CATALOG_HEADER = (version: number) =>
  `v${version}, the active version, maps columns that are not in the approved source catalog`;
const CATALOG_BODY = (columns: string) =>
  `Queries that read ${columns} fail. Approve the source's re-scan, or re-induce the source and accept its proposal and deploy the new version, or roll back to a version that does not map them.`;

/** A deployment of v2 that failed after its swap, so serving is half-swapped. */
const PARTIAL_V2 = {
  deploymentId: "d",
  version: 2,
  status: "DEPLOY_FAILED",
  partial: true,
  progress: { stage: "done", swap: "done", embeddings: "failed" },
};

const DEPLOYING_V2 = {
  deploymentId: "d",
  version: 2,
  status: "DEPLOYING",
  partial: false,
  progress: {},
};

/** A deployment of v2 that failed before its swap: what is served did not change. */
const FAILED_V2 = {
  deploymentId: "d-9",
  version: 2,
  status: "DEPLOY_FAILED",
  partial: false,
  progress: { stage: "done", swap: "failed" },
  error: "SwapFailed: boom",
  requestedBy: "bob",
};

/** Advance fake timers inside act, so the state updates of the polls they fire are flushed. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

const PUBLISHING_LIST = {
  versions: [{ ...V2, status: "PUBLISHING" }, V1],
  activeVersion: 1,
  latestDeployment: null,
};
const PUBLISHED_LIST = {
  versions: [V2, V1],
  activeVersion: 1,
  latestDeployment: null,
};
const FAILED_LIST = {
  versions: [V2, V1],
  activeVersion: 1,
  latestDeployment: FAILED_V2,
};

/**
 * What the Versions table's header says to everyone, before what it says
 * about the caller's role or a deleted ontology: what creates a version,
 * which one is live and what a rollback is.
 */
const BASICS =
  "Accepting a proposal publishes a new version. Edits in the Ontology designer, deploys and rollbacks never create one. Deploying a version makes it live: it is marked Active, and answers use it. Rolling back deploys an older version and does not undo changes to your data or infrastructure.";

/** Past this many renders the shell drops the page, which ends a render loop. */
const RENDER_LIMIT = 200;
let shellRenders = 0;
/** The drawers the shell holds, as of its last render. */
let drawers: DrawerDefinition[] = [];

/**
 * The app shell as App.tsx has it: it reads the drawers, so every change of
 * them renders the page again, and it shows the open drawer. Each drawer has
 * a toolbar button, as the app layout's toolbar renders it: an icon, named by
 * the drawer's triggerButton alone.
 */
function Shell({ children }: { children: React.ReactNode }) {
  const { state: tools, openDrawer, closeDrawer } = useToolsPanel();
  shellRenders += 1;
  drawers = tools.drawers;
  if (shellRenders > RENDER_LIMIT) return <p>render loop</p>;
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

function VersionPage() {
  const { namespaceId, version } = useParams();
  const { search } = useLocation();
  return (
    <p>
      version page {namespaceId} {version}
      {search}
    </p>
  );
}

function renderTab(namespace = "ns") {
  shellRenders = 0;
  const app = (ns: string, tab = true) => (
    <MemoryRouter initialEntries={["/namespaces/ns/ontology"]}>
      <ToolsPanelProvider>
        <Shell>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/ontology"
              element={tab && <VersionsTab apiClient={api} namespace={ns} />}
            />
            <Route
              path="/namespaces/:namespaceId/ontology/versions/:version"
              element={<VersionPage />}
            />
          </Routes>
        </Shell>
      </ToolsPanelProvider>
    </MemoryRouter>
  );
  const view = render(app(namespace));
  return {
    ...view,
    showNamespace: (ns: string) => view.rerender(app(ns)),
    // Another tab of the page is shown instead.
    hideTab: () => view.rerender(app(namespace, false)),
  };
}

function versionsTable(): HTMLElement {
  return screen.getByRole("table", { name: /^Versions/ });
}

/** The link of a version's number in the table, once the table lists it. */
async function versionLink(version: number): Promise<HTMLElement> {
  return within(
    await screen.findByRole("table", { name: /^Versions/ }),
  ).findByRole("link", { name: `v${version}` });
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

/** The button `name` in the action slot of the alert headed `header`. */
function alertButton(header: string, name: string): HTMLElement {
  const action = alertHeaded(header).action();
  if (!action) throw new Error(`the alert "${header}" has no action`);
  return within(action).getByRole("button", { name });
}

/**
 * Opens the deploy dialog from the failed deployment's Retry; resolves to its
 * confirm button once the impact check is done.
 */
async function retryFailedDeploy(): Promise<HTMLElement> {
  await screen.findByText(
    "The deployment stopped here, before it changed what is served.",
  );
  fireEvent.click(alertButton("Deployment of v2 failed", "Retry"));
  const confirm = within(await screen.findByRole("dialog")).getByRole(
    "button",
    { name: "Deploy v2" },
  );
  await waitFor(() =>
    expect(confirm).not.toHaveAttribute("aria-disabled", "true"),
  );
  return confirm;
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

/** The Status cell of a version's row. */
function statusOf(version: number): string {
  const row = within(versionsTable())
    .getAllByRole("row")
    .find((r) => within(r).queryByRole("rowheader", { name: `v${version}` }));
  if (!row) throw new Error(`no row of v${version}`);
  return within(row).getAllByRole("cell")[0].textContent ?? "";
}

/** The Active and Latest pointers above the table, by label. */
function pointers(): Record<string, string> {
  const terms = screen.queryAllByRole("term");
  const values = screen.queryAllByRole("definition");
  return Object.fromEntries(
    terms.map((term, i) => [term.textContent ?? "", values[i].textContent]),
  );
}

/** Opens the Details of a deployment's error in `scope`; resolves to its content. */
function openDetails(scope: HTMLElement): HTMLElement {
  fireEvent.click(within(scope).getByRole("button", { name: "Details" }));
  return within(scope).getByRole("group", { name: "Details" });
}

/** What the live regions have announced so far. */
function announced(): string[] {
  return Array.from(document.querySelectorAll("[aria-live]"), (e) =>
    (e.textContent ?? "").trim(),
  ).filter(Boolean);
}

describe("VersionsTab", () => {
  beforeEach(() => {
    cleanup();
    // Reset, not just clear: a test that fails early must not leave queued
    // mockResolvedValueOnce answers for the next one.
    vi.resetAllMocks();
    access.canManage = true;
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: 1,
      latestDeployment: null,
    });
    getOntologyVersion.mockResolvedValue(detail());
    deployOntologyVersion.mockResolvedValue({ deploymentId: "d-1" });
  });

  describe("by role", () => {
    const CANNOT_DEPLOY =
      "Your role on this namespace cannot deploy or roll back versions.";

    it("offers no redeploy or retry to a role that only reads, and says why", async () => {
      access.canManage = false;
      listOntologyVersions.mockResolvedValue({
        versions: [V2, V1],
        activeVersion: 1,
        latestDeployment: PARTIAL_V2,
        servingDeployment: PARTIAL_V2,
      });
      renderTab();
      expect(
        await screen.findByText(`${BASICS} ${CANNOT_DEPLOY}`),
      ).toBeInTheDocument();
      expect(alertHeaded("Redeploy required").action()).toBeNull();
    });

    it("offers the redeploy to a role that can change the ontology", async () => {
      listOntologyVersions.mockResolvedValue({
        versions: [V2, V1],
        activeVersion: 1,
        latestDeployment: PARTIAL_V2,
        servingDeployment: PARTIAL_V2,
      });
      renderTab();
      await screen.findByText("Redeploy required");
      expect(
        alertButton("Redeploy required", "Redeploy v2"),
      ).not.toHaveAttribute("aria-disabled", "true");
      // The table's header says the basics alone.
      expect(screen.getByText(BASICS)).toBeInTheDocument();
      expect(screen.queryByText(CANNOT_DEPLOY, { exact: false })).toBeNull();
    });
  });

  describe("help", () => {
    /** The help drawer, as the shell shows it while it is open. */
    function help() {
      return within(
        screen.getByRole("complementary", { name: "Versions help" }),
      );
    }

    it("registers its help as the page's own, under the (i) icon of the app's help", async () => {
      renderTab();
      await versionLink(2);
      const versionsHelp = drawers.find((d) => d.id === "versions-help")!;
      expect(isPageHelpDrawer(versionsHelp.id)).toBe(true);
      expect(versionsHelp.trigger).toEqual({ iconSvg: INFO_ICON });
    });

    it("says the basics in the table's header, with an Info link", async () => {
      renderTab();
      await versionLink(2);
      expect(screen.getByText(BASICS)).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Info about versions" }),
      ).toHaveTextContent("Info");
    });

    it("opens the help panel from Info with the keyboard, and moves focus into it", async () => {
      renderTab();
      await versionLink(2);
      const info = screen.getByRole("button", { name: "Info about versions" });
      // Cloudscape reads keyCode; Enter opens it, as a click does.
      fireEvent.keyDown(info, { key: "Enter", keyCode: 13 });
      expect(help().getByRole("heading", { name: "About versions" })).toBe(
        document.activeElement,
      );
      // What each deploy action changes, and how long a deployment takes.
      expect(
        help().getByText(/^Answers use the active version\./),
      ).toBeInTheDocument();
      expect(
        help().getByText(/^A deployment usually finishes in about 30 seconds/),
      ).toBeInTheDocument();
    });

    it("moves focus to its heading again from Info while the help is open", async () => {
      renderTab();
      await versionLink(2);
      const info = screen.getByRole("button", { name: "Info about versions" });
      fireEvent.click(info);
      const heading = help().getByRole("heading", { name: "About versions" });
      expect(heading).toBe(document.activeElement);
      info.focus();
      fireEvent.click(info);
      expect(heading).toBe(document.activeElement);
      expect(screen.queryByText("render loop")).not.toBeInTheDocument();
    });

    it("names its toolbar button, which opens the help without moving focus to its heading", async () => {
      renderTab();
      await versionLink(2);
      const button = screen.getByRole("button", { name: "Versions help" });
      fireEvent.click(
        screen.getByRole("button", { name: "Info about versions" }),
      );
      expect(help().getByRole("heading", { name: "About versions" })).toBe(
        document.activeElement,
      );

      // Closed, and opened again from the toolbar: the app layout moves focus
      // then (to the drawer's close button), so the help leaves it alone.
      fireEvent.click(button);
      expect(
        screen.queryByRole("complementary", { name: "Versions help" }),
      ).not.toBeInTheDocument();
      button.focus();
      fireEvent.click(button);
      expect(
        screen.getByRole("complementary", { name: "Versions help" }),
      ).toBeInTheDocument();
      expect(button).toBe(document.activeElement);
    });

    it("takes its help away with the tab", async () => {
      const view = renderTab();
      await versionLink(2);
      fireEvent.click(
        screen.getByRole("button", { name: "Info about versions" }),
      );
      expect(
        screen.getByRole("complementary", { name: "Versions help" }),
      ).toBeInTheDocument();
      view.hideTab();
      expect(
        screen.queryByRole("complementary", { name: "Versions help" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Versions help" }),
      ).not.toBeInTheDocument();
    });
  });

  it("lists versions with one status each, their changes from their base, and who published them when", async () => {
    renderTab();
    expect(await versionLink(2)).toBeInTheDocument();
    const table = versionsTable();
    // A status per row, not a badge: v1 is served, v2 is the newest.
    expect(statusOf(1)).toBe("Active");
    expect(statusOf(2)).toBe("Latest");
    expect(
      within(table).getByRole("columnheader", {
        name: "Changes from base version",
      }),
    ).toBeInTheDocument();
    expect(within(table).getByText(V2_CHANGES)).toBeInTheDocument();
    expect(within(table).getByText("First version")).toBeInTheDocument();
    // The Cloudscape absolute format: the full date, a 24-hour time and the offset.
    expect(
      within(table).getByText(
        /^November 19, 2026, \d{2}:\d{2} \(UTC[+-]\d{1,2}:\d{2}\)$/,
      ),
    ).toBeInTheDocument();
    expect(within(table).getByText("by alice")).toBeInTheDocument();
    // The version alone is each row's header.
    expect(
      within(table).getByRole("rowheader", { name: "v2" }),
    ).toBeInTheDocument();
  });

  it("links each version to its own page", async () => {
    renderTab("ns 1");
    const link = await versionLink(2);
    // A real address: it opens in a new tab, and can be bookmarked or shared.
    expect(link).toHaveAttribute(
      "href",
      "/namespaces/ns%201/ontology/versions/2",
    );
    fireEvent.click(link);
    expect(await screen.findByText("version page ns 1 2")).toBeInTheDocument();
    // The tab reads no version to show its row, as the page reads its own:
    // it reads only the active one, to check it against the source catalog.
    expect(getOntologyVersion.mock.calls).toEqual([
      [api, "ns 1", 1, { checkCatalog: true }],
    ]);
  });

  it("links the change counts of a version to the Changes tab of its page", async () => {
    renderTab("ns 1");
    const link = await screen.findByRole("link", { name: V2_CHANGES });
    expect(link).toHaveAttribute(
      "href",
      "/namespaces/ns%201/ontology/versions/2?tab=changes",
    );
    fireEvent.click(link);
    expect(
      await screen.findByText("version page ns 1 2?tab=changes"),
    ).toBeInTheDocument();
  });

  it("links no change counts when there is nothing to show on the Changes tab", async () => {
    const V3 = { ...V2, version: 3, parentVersion: 2 };
    listOntologyVersions.mockResolvedValue({
      versions: [
        // Still publishing: its page has no Changes tab yet.
        { ...V3, version: 4, status: "PUBLISHING", diffSummary: null },
        // Only its mappings changed.
        {
          ...V3,
          diffSummary: { classes: { added: 0, removed: 0, changed: 0 } },
        },
        V2,
        // No summary was recorded.
        V1,
      ],
      activeVersion: 2,
      latestDeployment: null,
    });
    renderTab();
    await versionLink(2);
    expect(
      within(versionsTable()).getByText("From v2: no changes"),
    ).toBeInTheDocument();
    // Only v2's counts lead to changes; every row links its version.
    expect(
      within(versionsTable())
        .getAllByRole("link")
        .map((l) => l.textContent),
    ).toEqual(["v4", "v3", "v2", V2_CHANGES, "v1"]);
  });

  it("shows no deployment alert for a deployment that had finished before", async () => {
    const deployed = { ...DEPLOYING_V2, status: "DEPLOYED" };
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: 2,
      latestDeployment: deployed,
      servingDeployment: deployed,
    });
    renderTab();
    await versionLink(2);
    expect(alertHeadings()).toEqual([]);
    // Served and the newest: both pointers name it, and its row shows both.
    expect(statusOf(2)).toBe("Active, Latest");
  });

  it("shows Active and Latest at the top, which differ after a rollback", async () => {
    renderTab("ns 1");
    await versionLink(2);
    // v1 is served, but the next version starts from v2.
    expect(pointers()).toEqual({
      Active: "v1 (served)",
      Latest: "v2 (the next version starts from here)",
    });
    // Each pointer leads to its version's page.
    const top = screen.getAllByRole("definition");
    expect(within(top[0]).getByRole("link", { name: "v1" })).toHaveAttribute(
      "href",
      "/namespaces/ns%201/ontology/versions/1",
    );
    expect(within(top[1]).getByRole("link", { name: "v2" })).toHaveAttribute(
      "href",
      "/namespaces/ns%201/ontology/versions/2",
    );
    // No warning repeats it.
    expect(alertHeadings()).toEqual([]);
    expect(screen.queryByText(/The next version builds on/)).toBeNull();
  });

  it("names the same version Active and Latest when the newest version is active", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: 2,
      latestDeployment: null,
    });
    renderTab();
    await versionLink(2);
    expect(pointers()).toEqual({
      Active: "v2 (served)",
      Latest: "v2 (the next version starts from here)",
    });
  });

  it("keeps naming the active version while a deployment of another one runs", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: 1,
      latestDeployment: DEPLOYING_V2,
    });
    renderTab();
    await versionLink(2);
    expect(pointers().Active).toBe("v1 (served)");
    expect(statusOf(2)).toBe("Deploying…");
  });

  it("does not count a version still publishing as Latest", async () => {
    listOntologyVersions.mockResolvedValue(PUBLISHING_LIST);
    renderTab();
    await versionLink(2);
    expect(pointers()).toEqual({
      Active: "v1 (served)",
      Latest: "v1 (the next version starts from here)",
    });
    expect(statusOf(1)).toBe("Active, Latest");
    expect(statusOf(2)).toBe("Publishing…");
  });

  it("shows no pointers before there is a version", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: null,
      latestDeployment: null,
    });
    renderTab();
    expect(
      await screen.findByText(
        "No versions yet. Accepting a proposal publishes version 1.",
      ),
    ).toBeInTheDocument();
    expect(pointers()).toEqual({});
  });

  it("says that a namespace accepted before versions still serves its ontology, which its next accept records as v1", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: null,
      latestDeployment: null,
      servesUnversionedOntology: true,
    });
    renderTab();
    expect(
      await screen.findByText(
        "No versions yet. This namespace serves an ontology accepted before versions. The next accept, or opening a proposal in the Ontology designer, records it as v1.",
      ),
    ).toBeInTheDocument();
    // Something is served, and there is no Latest yet to start from.
    expect(pointers()).toEqual({
      Active:
        "The ontology accepted before versions (recorded as v1 by the next accept)",
    });
    expect(
      screen.queryByText(/Accepting a proposal publishes version 1/),
    ).toBeNull();
    expect(screen.queryByText("None (nothing is served)")).toBeNull();
  });

  describe("the active version against the source catalog", () => {
    it("warns above the table while the active version maps a column the catalog lacks, and links the version to its page", async () => {
      getOntologyVersion.mockResolvedValue(withGaps());
      renderTab("ns 1");
      await versionLink(2);
      const alert = await waitFor(() => alertHeaded(CATALOG_HEADER(1)));
      expect(
        within(alert.element).getByText(CATALOG_BODY("member.home_state")),
      ).toBeInTheDocument();
      expect(
        within(alert.element).getByRole("link", { name: "v1" }),
      ).toHaveAttribute("href", "/namespaces/ns%201/ontology/versions/1");
      expect(
        alert.element.compareDocumentPosition(versionsTable()) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      // The active version only, with its catalog check.
      expect(getOntologyVersion.mock.calls).toEqual([
        [api, "ns 1", 1, { checkCatalog: true }],
      ]);
    });

    it("names tables in its header when a mapped table is missing, and lists the tables before the columns", async () => {
      getOntologyVersion.mockResolvedValue(
        withGaps({ missingTables: ['"visit"'] }),
      );
      renderTab();
      const alert = await waitFor(() =>
        alertHeaded(
          "v1, the active version, maps tables that are not in the approved source catalog",
        ),
      );
      expect(
        within(alert.element).getByText(
          CATALOG_BODY("visit, member.home_state"),
        ),
      ).toBeInTheDocument();
    });

    it("names the first ten tables and columns, and counts the others", async () => {
      getOntologyVersion.mockResolvedValue(
        withGaps({
          missingColumns: Array.from({ length: 12 }, (_, i) => ({
            table: "member",
            column: `c${i}`,
            iris: [],
          })),
        }),
      );
      renderTab();
      const alert = await waitFor(() => alertHeaded(CATALOG_HEADER(1)));
      const listed = Array.from({ length: 10 }, (_, i) => `member.c${i}`);
      expect(
        within(alert.element).getByText(
          CATALOG_BODY(`${listed.join(", ")}, and 2 more`),
        ),
      ).toBeInTheDocument();
    });

    it.each([
      [
        "the check finds nothing",
        () =>
          getOntologyVersion.mockResolvedValue(
            withGaps({ missingColumns: [] }),
          ),
      ],
      [
        "the check could not read the catalog",
        () =>
          getOntologyVersion.mockResolvedValue(
            withGaps({
              missingColumns: [],
              error: "The source catalog could not be checked.",
              errorCode: "CATALOG_UNREADABLE",
            }),
          ),
      ],
      [
        "the version cannot be read",
        () => getOntologyVersion.mockRejectedValue(new Error("Throttled")),
      ],
      [
        "the engine does not check",
        () => getOntologyVersion.mockResolvedValue(detail()),
      ],
    ])("says nothing when %s", async (_case, answer) => {
      answer();
      renderTab();
      await versionLink(2);
      await waitFor(() => expect(getOntologyVersion).toHaveBeenCalled());
      expect(alertHeadings()).toEqual([]);
      expect(screen.queryByText("Throttled")).toBeNull();
    });

    it("checks nothing when no version is active", async () => {
      listOntologyVersions.mockResolvedValue({
        versions: [V2, V1],
        activeVersion: null,
        resetAfterVersion: 2,
        latestDeployment: null,
      });
      renderTab();
      await versionLink(2);
      expect(getOntologyVersion).not.toHaveBeenCalled();
    });

    it("checks the active version once, not on each poll, and again when another version becomes active", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const DEPLOYING_LIST = {
          versions: [V2, V1],
          activeVersion: 1,
          latestDeployment: DEPLOYING_V2,
        };
        listOntologyVersions
          .mockResolvedValueOnce(DEPLOYING_LIST)
          .mockResolvedValueOnce(DEPLOYING_LIST)
          .mockResolvedValueOnce(DEPLOYING_LIST)
          .mockResolvedValue({
            versions: [V2, V1],
            activeVersion: 2,
            latestDeployment: { ...DEPLOYING_V2, status: "DEPLOYED" },
          });
        // v1 maps the column; v2 maps nothing the catalog lacks.
        getOntologyVersion.mockImplementation(
          (_api: unknown, _ns: unknown, version: number) =>
            Promise.resolve(
              version === 1 ? withGaps() : withGaps({ missingColumns: [] }),
            ),
        );
        renderTab();
        await waitFor(() => alertHeaded(CATALOG_HEADER(1)));

        await advance(3100);
        await advance(3100);
        expect(listOntologyVersions).toHaveBeenCalledTimes(3);
        expect(getOntologyVersion).toHaveBeenCalledTimes(1);

        await advance(3100);
        await waitFor(() =>
          expect(getOntologyVersion).toHaveBeenLastCalledWith(api, "ns", 2, {
            checkCatalog: true,
          }),
        );
        await waitFor(() =>
          expect(alertHeadings()).not.toContain(CATALOG_HEADER(1)),
        );
        expect(alertHeadings()).toEqual(["v2 is deployed"]);
        expect(getOntologyVersion).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    });

    it("warns once a rollback makes active a version that maps a column the source no longer has", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        // v2 is active and maps nothing the catalog lacks; v1 still maps home_state.
        listOntologyVersions
          .mockResolvedValueOnce({
            versions: [V2, V1],
            activeVersion: 2,
            latestDeployment: { ...DEPLOYING_V2, version: 1 },
          })
          .mockResolvedValue({
            versions: [V2, V1],
            activeVersion: 1,
            latestDeployment: {
              ...DEPLOYING_V2,
              version: 1,
              status: "DEPLOYED",
            },
          });
        getOntologyVersion.mockImplementation(
          (_api: unknown, _ns: unknown, version: number) =>
            Promise.resolve(
              version === 1 ? withGaps() : withGaps({ missingColumns: [] }),
            ),
        );
        renderTab();
        await waitFor(() =>
          expect(getOntologyVersion).toHaveBeenCalledWith(api, "ns", 2, {
            checkCatalog: true,
          }),
        );
        expect(alertHeadings()).toEqual(["Deploying v1"]);

        await advance(3100);
        const alert = await waitFor(() => alertHeaded(CATALOG_HEADER(1)));
        expect(
          within(alert.element).getByText(CATALOG_BODY("member.home_state")),
        ).toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it("reads in Japanese", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      try {
        getOntologyVersion.mockResolvedValue(withGaps());
        render(
          <MemoryRouter>
            <LocaleProvider>
              <ToolsPanelProvider>
                <VersionsTab apiClient={api} namespace="ns" />
              </ToolsPanelProvider>
            </LocaleProvider>
          </MemoryRouter>,
        );
        const alert = await waitFor(() =>
          alertHeaded(
            "アクティブなバージョン v1 は、承認済みのソースカタログにない列をマッピングしています",
          ),
        );
        expect(
          within(alert.element).getByRole("link", { name: "v1" }),
        ).toBeInTheDocument();
        expect(
          within(alert.element).getByText(
            "member.home_state を読み取るクエリは失敗します。データソースの再スキャンを承認するか、データソースを誘導し直してその提案を承認し、新しいバージョンをデプロイするか、これらをマッピングしていないバージョンにロールバックしてください。",
          ),
        ).toBeInTheDocument();
      } finally {
        window.localStorage.clear();
        document.documentElement.lang = "";
      }
    });
  });

  it("does not ask to redeploy a partially deployed version that is now retired", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: null,
      resetAfterVersion: 2,
      latestDeployment: PARTIAL_V2,
      servingDeployment: PARTIAL_V2,
    });
    renderTab();
    expect(
      await screen.findByText(
        `${BASICS} Nothing is served: the ontology was deleted, so its versions are retired.`,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Partially deployed")).not.toBeInTheDocument();
    expect(screen.queryByText("Redeploy required")).not.toBeInTheDocument();
    expect(alertHeadings()).toEqual([]);
    // Nothing is served, and nothing is left to start from.
    expect(pointers()).toEqual({
      Active: "None (nothing is served)",
      Latest: "None (the next version starts a new history)",
    });
    expect(statusOf(2)).toBe("Retired");
  });

  it("does not report a retired version's deployment as deployed", async () => {
    const deployed = { ...DEPLOYING_V2, status: "DEPLOYED" };
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: null,
      resetAfterVersion: 2,
      latestDeployment: deployed,
      servingDeployment: deployed,
    });
    renderTab();
    expect(
      await screen.findByText(
        `${BASICS} Nothing is served: the ontology was deleted, so its versions are retired.`,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Deployed")).not.toBeInTheDocument();
  });

  it("warns when the latest deployment is partial", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: 2,
      latestDeployment: PARTIAL_V2,
      servingDeployment: PARTIAL_V2,
    });
    renderTab();
    expect(
      await within(versionsTable()).findByText("Partially deployed"),
    ).toBeInTheDocument();
    expect(alertHeadings()).toEqual(["Redeploy required"]);
  });

  it("shows a redeploy-required banner whose Redeploy opens the dialog for that version", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      // The registry step never ran, so the registry still names v1 as active.
      activeVersion: 1,
      latestDeployment: PARTIAL_V2,
      servingDeployment: PARTIAL_V2,
    });
    renderTab();
    expect(await screen.findByText("Redeploy required")).toBeInTheDocument();
    // What happened and what to do, without the deploy's internals.
    expect(
      within(alertHeaded("Redeploy required").element).getByText(
        "v2's deployment stopped partway, so parts of what is served may still be from the old version. Redeploy v2 to finish.",
      ),
    ).toBeInTheDocument();
    // Its failed step came after the switch had begun to change what is served.
    expect(
      within(
        step(alertHeaded("Redeploy required").element, "Update search index"),
      ).getByText(
        "The deployment stopped here, after it began to change what is served.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(alertButton("Redeploy required", "Redeploy v2"));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByRole("heading")).toHaveTextContent(/^Redeploy v2$/);
    const confirm = dialog.getByRole("button", {
      name: "Redeploy v2",
    });
    await waitFor(() =>
      expect(confirm).not.toHaveAttribute("aria-disabled", "true"),
    );
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 2, []),
    );
  });

  it("keeps asking for the redeploy after a later attempt failed before its swap", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      // v2's MOVE landed but ACTIVE was never moved off v1.
      activeVersion: 1,
      // The redeploy failed while staging, so serving is still what PARTIAL_V2 left.
      latestDeployment: {
        deploymentId: "d-2",
        version: 2,
        status: "DEPLOY_FAILED",
        partial: false,
        progress: { stage: "failed" },
        error: "StageFailed: the graph did not load",
      },
      servingDeployment: PARTIAL_V2,
    });
    renderTab();
    expect(await screen.findByText("Redeploy required")).toBeInTheDocument();
    // The redeploy alert shows that attempt; no second alert repeats it.
    expect(alertHeadings()).not.toContain("Deployment of v2 failed");
    const redeploy = alertHeaded("Redeploy required");
    const failedStep = step(redeploy.element, "Prepare ontology");
    expect(
      within(failedStep).getByRole("img", { name: "Failed" }),
    ).toBeInTheDocument();
    // The failed step says the deployment stopped there, before this
    // attempt changed what is served; the engine's own message is behind
    // Details.
    expect(
      within(failedStep).getByText(
        "The deployment stopped here, before it changed what is served.",
      ),
    ).toBeInTheDocument();
    expect(
      within(openDetails(redeploy.element)).getByText(
        "StageFailed: the graph did not load",
      ),
    ).toBeInTheDocument();
    expect(alertButton("Redeploy required", "Redeploy v2")).toBeInTheDocument();
  });

  it("keeps the failure of another version apart from the redeploy, each with its own error", async () => {
    const V3 = { ...V2, version: 3, parentVersion: 2 };
    listOntologyVersions.mockResolvedValue({
      versions: [V3, V2, V1],
      activeVersion: 1,
      latestDeployment: {
        deploymentId: "d-3",
        version: 3,
        status: "DEPLOY_FAILED",
        partial: false,
        progress: { stage: "failed" },
        error: "v3 did not stage",
      },
      servingDeployment: { ...PARTIAL_V2, error: "v2 embeddings failed" },
    });
    renderTab();
    expect(await screen.findByText("Redeploy required")).toBeInTheDocument();
    const redeploy = openDetails(alertHeaded("Redeploy required").element);
    const failed = openDetails(alertHeaded("Deployment of v3 failed").element);
    expect(
      within(redeploy).getByText("v2 embeddings failed"),
    ).toBeInTheDocument();
    expect(within(redeploy).queryByText("v3 did not stage")).toBeNull();
    expect(within(failed).getByText("v3 did not stage")).toBeInTheDocument();
    expect(within(failed).queryByText("v2 embeddings failed")).toBeNull();
  });

  it("explains a failed deployment, retries it and lets the alert go", async () => {
    listOntologyVersions.mockResolvedValue(FAILED_LIST);
    renderTab();
    expect(
      await screen.findByText(
        "The deployment stopped here, before it changed what is served.",
      ),
    ).toBeInTheDocument();
    const failed = alertHeaded("Deployment of v2 failed");
    const failedStep = step(failed.element, "Switch served ontology");
    expect(
      within(failedStep).getByRole("img", { name: "Failed" }),
    ).toBeInTheDocument();
    // Where it stopped, and that what is served did not change: said once,
    // on the failed step.
    expect(
      within(failedStep).getByText(
        "The deployment stopped here, before it changed what is served.",
      ),
    ).toBeInTheDocument();
    expect(
      within(failed.element).getAllByText(/what is served|did not change/),
    ).toHaveLength(1);
    // The engine's message is not shown as a code block in the alert, but
    // behind Details.
    const details = within(failed.element).getByRole("button", {
      name: "Details",
    });
    expect(details).toHaveAttribute("aria-expanded", "false");
    expect(
      within(openDetails(failed.element)).getByText("SwapFailed: boom"),
    ).toBeInTheDocument();
    expect(details).toHaveAttribute("aria-expanded", "true");
    expect(
      within(failed.element).getByText("Requested by bob"),
    ).toBeInTheDocument();
    expect(
      within(versionsTable()).getByText("Deploy failed"),
    ).toBeInTheDocument();

    fireEvent.click(alertButton("Deployment of v2 failed", "Retry"));
    expect(
      within(await screen.findByRole("dialog")).getByRole("heading"),
    ).toHaveTextContent(/^Deploy v2$/);
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );

    failed.dismiss();
    await waitFor(() =>
      expect(alertHeadings()).not.toContain("Deployment of v2 failed"),
    );
  });

  it("names a retry of an older version than the active one a rollback", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: 2,
      latestDeployment: { ...FAILED_V2, version: 1 },
    });
    getOntologyVersion.mockResolvedValue({ ...detail(), version: V1 });
    renderTab();
    await screen.findByText(
      "The deployment stopped here, before it changed what is served.",
    );
    fireEvent.click(alertButton("Deployment of v1 failed", "Retry"));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByRole("heading")).toHaveTextContent(/^Roll back to v1$/);
    // The next version still starts from Latest, which the tab knows.
    expect(
      dialog.getByText(
        "No version is created or removed, and the next version still starts from Latest (v2). To drop the changes made after v1, revert them in a designer draft.",
      ),
    ).toBeInTheDocument();
  });

  it("marks versions of a deleted ontology as retired", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [{ ...V2, parentVersion: null, ontologyId: "o2" }, V1],
      activeVersion: null,
      latestDeployment: null,
      resetAfterVersion: 1,
    });
    renderTab();
    await versionLink(2);
    // A retired version is never shown as published, let alone deployed.
    expect(statusOf(1)).toBe("Retired");
    // The first version of the new history is Latest, and not yet served.
    expect(statusOf(2)).toBe("Latest");
    expect(pointers()).toEqual({
      Active: "None (nothing is served)",
      Latest: "v2 (the next version starts from here)",
    });
  });

  it("closes the dialog, re-reads the list and says the deployment it started is deployed once it finishes", async () => {
    listOntologyVersions.mockResolvedValueOnce(FAILED_LIST).mockResolvedValue({
      ...PUBLISHED_LIST,
      activeVersion: 2,
      latestDeployment: {
        ...DEPLOYING_V2,
        deploymentId: "d-1",
        status: "DEPLOYED",
      },
    });
    renderTab();
    fireEvent.click(await retryFailedDeploy());

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 2, []);
    await waitFor(() => expect(listOntologyVersions).toHaveBeenCalledTimes(2));
    expect(
      await screen.findByText(
        "Database queries use this version within a few minutes.",
      ),
    ).toBeInTheDocument();
    const deployed = alertHeaded("v2 is deployed");
    deployed.dismiss();
    await waitFor(() => expect(alertHeadings()).toEqual([]));
  });

  it("re-reads the list after a refused deploy and disables confirm when that finds a running deployment", async () => {
    deployOntologyVersion.mockRejectedValueOnce(
      new ApiError(409, "UNKNOWN_ERROR", "Deployment d-auto is in progress", {
        detail: "Deployment d-auto is in progress",
      }),
    );
    listOntologyVersions.mockResolvedValueOnce(FAILED_LIST).mockResolvedValue({
      ...PUBLISHED_LIST,
      latestDeployment: { ...DEPLOYING_V2, deploymentId: "d-auto" },
    });
    renderTab();
    fireEvent.click(await retryFailedDeploy());

    expect(
      await within(versionsTable()).findByText("Deploying…"),
    ).toBeInTheDocument();
    const confirm = within(screen.getByRole("dialog")).getByRole("button", {
      name: "Deploy v2",
    });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription("A deployment is running");
  });

  it("starts from scratch when the namespace changes", async () => {
    listOntologyVersions.mockResolvedValue(FAILED_LIST);
    const view = renderTab();
    await retryFailedDeploy();

    // The other namespace is still loading.
    listOntologyVersions.mockReturnValue(new Promise(() => {}));
    view.showNamespace("other");

    expect(listOntologyVersions).toHaveBeenLastCalledWith(api, "other");
    expect(screen.getByText("Loading versions")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "v2" })).not.toBeInTheDocument();
    // Leaving the namespace closed its dialog.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("follows an in-flight deployment step by step and blocks a redeploy meanwhile", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [V2, V1],
      activeVersion: 1,
      latestDeployment: {
        ...DEPLOYING_V2,
        deploymentId: "d-3",
        version: 1,
        progress: { stage: "done" },
        requestedBy: "carol",
      },
      // v2 was left half-swapped before this run started.
      servingDeployment: PARTIAL_V2,
    });
    renderTab();
    expect(await screen.findByText("Requested by carol")).toBeInTheDocument();
    const deploying = alertHeaded("Deploying v1").element;
    expect(
      within(step(deploying, "Switch served ontology")).getByRole("img", {
        name: "In progress",
      }),
    ).toBeInTheDocument();
    expect(
      within(step(deploying, "Prepare ontology")).getByRole("img", {
        name: "Done",
      }),
    ).toBeInTheDocument();
    expect(
      within(deploying).getAllByRole("img", { name: "Done" }),
    ).toHaveLength(1);
    expect(
      within(deploying).getAllByRole("img", { name: "Not started" }),
    ).toHaveLength(4);
    expect(
      within(deploying).getByText("Requested by carol"),
    ).toBeInTheDocument();
    expect(within(versionsTable()).getByText("Deploying…")).toBeInTheDocument();

    const redeploy = alertButton("Redeploy required", "Redeploy v2");
    expect(redeploy).toHaveAttribute("aria-disabled", "true");
    expect(redeploy).toHaveAccessibleDescription("A deployment is running");
  });

  it("reads out when a deployment starts and when it is deployed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listOntologyVersions
        .mockResolvedValueOnce({
          versions: [V2, V1],
          activeVersion: 1,
          latestDeployment: DEPLOYING_V2,
        })
        .mockResolvedValue({
          versions: [V2, V1],
          activeVersion: 2,
          latestDeployment: { ...DEPLOYING_V2, status: "DEPLOYED" },
        });
      renderTab();
      await versionLink(2);
      await advance(1100);
      expect(announced()).toContain("Deploying v2");

      await advance(3100);
      await advance(1100);
      expect(announced()).toContain("v2 is deployed");
    } finally {
      vi.useRealTimers();
    }
  });

  it("reads out a failed deployment", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listOntologyVersions.mockResolvedValue({
        versions: [V2, V1],
        activeVersion: 1,
        latestDeployment: PARTIAL_V2,
        servingDeployment: PARTIAL_V2,
      });
      renderTab();
      await screen.findByText("Redeploy required");
      await advance(1100);
      expect(announced()).toContain("Deployment of v2 failed");
    } finally {
      vi.useRealTimers();
    }
  });

  it("polls while a deployment runs and stops when unmounted", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const setTimeoutSpy = vi.spyOn(window, "setTimeout");
    const clearTimeoutSpy = vi.spyOn(window, "clearTimeout");
    try {
      listOntologyVersions.mockResolvedValue({
        versions: [V2, V1],
        activeVersion: 1,
        latestDeployment: DEPLOYING_V2,
      });
      const view = renderTab();
      await versionLink(2);
      const callsBefore = listOntologyVersions.mock.calls.length;

      await advance(3100);
      await waitFor(() =>
        expect(listOntologyVersions.mock.calls.length).toBeGreaterThan(
          callsBefore,
        ),
      );

      // Unmounting must clear the pending poll timer, not just stop re-rendering.
      const pollTimers = setTimeoutSpy.mock.calls.flatMap((call, i) =>
        call[1] === 3000 ? [setTimeoutSpy.mock.results[i].value] : [],
      );
      expect(pollTimers.length).toBeGreaterThan(0);
      view.unmount();
      expect(clearTimeoutSpy).toHaveBeenCalledWith(pollTimers.at(-1));
      const callsAtUnmount = listOntologyVersions.mock.calls.length;
      await advance(10_000);
      expect(listOntologyVersions.mock.calls.length).toBe(callsAtUnmount);
    } finally {
      // Restore the spies before the real timers, or restoring would put the
      // fake functions back.
      setTimeoutSpy.mockRestore();
      clearTimeoutSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("applies a poll answer that takes longer than the poll interval", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listOntologyVersions
        .mockResolvedValueOnce({
          versions: [V2, V1],
          activeVersion: 1,
          latestDeployment: DEPLOYING_V2,
        })
        .mockImplementation(
          () =>
            new Promise((resolve) =>
              setTimeout(
                () =>
                  resolve({
                    versions: [V2, V1],
                    activeVersion: 2,
                    latestDeployment: { ...DEPLOYING_V2, status: "DEPLOYED" },
                  }),
                5000,
              ),
            ),
        );
      renderTab();
      expect(
        await within(
          await screen.findByRole("table", { name: /^Versions/ }),
        ).findByText("Deploying…"),
      ).toBeInTheDocument();

      await advance(3100);
      expect(listOntologyVersions).toHaveBeenCalledTimes(2);
      // A background poll does not spin the Refresh button.
      expect(
        screen.getByRole("button", { name: "Refresh" }),
      ).not.toHaveAttribute("aria-disabled", "true");

      // No further poll starts (and supersedes it) while the slow one is in flight.
      await advance(3100);
      expect(listOntologyVersions).toHaveBeenCalledTimes(2);

      await advance(2000);
      // The tab watched it run, so its end is news.
      expect(
        await screen.findByText(
          "Database queries use this version within a few minutes.",
        ),
      ).toBeInTheDocument();
      expect(alertHeadings()).toEqual(["v2 is deployed"]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("polls while a version is still publishing", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listOntologyVersions.mockResolvedValue(PUBLISHING_LIST);
      renderTab();
      await versionLink(2);
      expect(listOntologyVersions).toHaveBeenCalledTimes(1);

      await advance(3100);
      await waitFor(() =>
        expect(listOntologyVersions).toHaveBeenCalledTimes(2),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps polling after publishing until the auto-deploy shows up", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listOntologyVersions
        .mockResolvedValueOnce(PUBLISHING_LIST)
        // Published, but the auto-deploy has not written its DEPLOYING row yet.
        .mockResolvedValueOnce(PUBLISHED_LIST)
        .mockResolvedValueOnce(PUBLISHED_LIST)
        .mockResolvedValue({
          ...PUBLISHED_LIST,
          latestDeployment: {
            ...DEPLOYING_V2,
            deploymentId: "d-auto",
            progress: { stage: "done" },
          },
        });
      renderTab();
      expect(await screen.findByText("Publishing…")).toBeInTheDocument();

      await advance(3100);
      await advance(3100);
      await advance(3100);
      expect(await screen.findByText("Deploying…")).toBeInTheDocument();
      expect(
        screen.getByRole("img", { name: "In progress" }),
      ).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops polling a few polls after publishing when no deployment appears", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listOntologyVersions
        .mockResolvedValueOnce(PUBLISHING_LIST)
        .mockResolvedValue(PUBLISHED_LIST);
      renderTab();
      expect(await screen.findByText("Publishing…")).toBeInTheDocument();

      for (let i = 0; i < 10; i++) await advance(3100);
      // The publishing answer, then 4 trailing polls.
      expect(listOntologyVersions).toHaveBeenCalledTimes(5);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops polling a few polls after publishing when the list keeps failing", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listOntologyVersions
        .mockResolvedValueOnce(PUBLISHING_LIST)
        .mockRejectedValue(new Error("Service Unavailable"));
      renderTab();
      expect(await screen.findByText("Publishing…")).toBeInTheDocument();

      for (let i = 0; i < 10; i++) await advance(3100);
      // The publishing answer, then 4 failed trailing polls.
      expect(listOntologyVersions).toHaveBeenCalledTimes(5);
      expect(screen.getByText("Could not load versions")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps polling a running deployment through one failed fetch", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const DEPLOYING_LIST = {
        versions: [V2, V1],
        activeVersion: 1,
        latestDeployment: DEPLOYING_V2,
      };
      listOntologyVersions
        .mockResolvedValueOnce(DEPLOYING_LIST)
        .mockRejectedValueOnce(new Error("Service Unavailable"))
        .mockResolvedValueOnce(DEPLOYING_LIST)
        .mockResolvedValue({
          versions: [V2, V1],
          activeVersion: 2,
          latestDeployment: { ...DEPLOYING_V2, status: "DEPLOYED" },
        });
      renderTab();
      expect(await screen.findByText("Deploying…")).toBeInTheDocument();

      // One failure is below MAX_FAILED_POLLS: the running deployment still drives the poll.
      await advance(3100);
      expect(listOntologyVersions).toHaveBeenCalledTimes(2);
      await advance(3100);
      expect(listOntologyVersions).toHaveBeenCalledTimes(3);
      await advance(3100);
      expect(listOntologyVersions).toHaveBeenCalledTimes(4);
      expect(
        await screen.findByText(
          "Database queries use this version within a few minutes.",
        ),
      ).toBeInTheDocument();

      // DEPLOYED ends the polling.
      for (let i = 0; i < 5; i++) await advance(3100);
      expect(listOntologyVersions).toHaveBeenCalledTimes(4);
      expect(alertHeadings()).toEqual(["v2 is deployed"]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not poll when no deployment is running", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderTab();
      await versionLink(2);
      await advance(10_000);
      expect(listOntologyVersions).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });
});
