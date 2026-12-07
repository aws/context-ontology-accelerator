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
import {
  Link,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { ProposalDetailPage, ProposalDetailRoute } from "./ProposalDetail";
import type { ApiClient } from "@components/ApiClientProvider";
import type {
  OntologyVersion,
  Proposal,
} from "../../../services/ontology-engine";

// The accept dialogs with their Deploy immediately checkbox, the post-accept
// deployment note and the auto-deploy-held banner on the proposal accept
// screen. Kept apart from ProposalDetail.test.tsx, which tests the module's
// pure helpers; the page's help is tested in ProposalHelpPanel.test.tsx.

// The graph canvas pulls in d3-force (via layout.ts), which is irrelevant here.
vi.mock("@components/graph/OntologyGraphFlow", () => ({
  OntologyGraphFlow: () => null,
}));

const api = { get: vi.fn(), post: vi.fn() } as unknown as ApiClient;
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => api,
}));
vi.mock("@components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({ current: undefined }),
}));

const acceptProposal = vi.fn();
const getProposal = vi.fn();
const listOntologyVersions = vi.fn();
const repairProposalDatatypes = vi.fn();
vi.mock("../../../services/ontology-engine", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../../../services/ontology-engine")
  >()),
  acceptProposal: (...a: unknown[]) => acceptProposal(...a),
  getProposal: (...a: unknown[]) => getProposal(...a),
  listOntologyVersions: (...a: unknown[]) => listOntologyVersions(...a),
  repairProposalDatatypes: (...a: unknown[]) => repairProposalDatatypes(...a),
}));

const TURTLE =
  "@prefix ex: <http://e/> . @prefix owl: <http://www.w3.org/2002/07/owl#> . ex:A a owl:Class .";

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
    ontology_turtle: TURTLE,
    r2rml_turtle: "",
    ...overrides,
  };
}

const PENDING = proposal();
const ACCEPTED = proposal({ status: "accepted", published_version: 3 });
const STARTED = { ...ACCEPTED, auto_deploy_id: "d-1" };
const HELD_METRICS = {
  reason: "BREAKING_METRICS" as const,
  metrics: [
    { metricId: "revenue", name: "revenue", missingClassIri: "http://e/Order" },
  ],
};
const HELD = { ...ACCEPTED, auto_deploy_held: HELD_METRICS };
const HELD_IN_PROGRESS = {
  ...ACCEPTED,
  auto_deploy_held: { reason: "DEPLOY_IN_PROGRESS" as const },
};

/** Successive getProposal results; the last repeats. An Error rejects. */
function queueReads(...reads: Array<Proposal | Error>) {
  const next = () => {
    const r = reads.length > 1 ? reads.shift()! : reads[0];
    return r instanceof Error ? Promise.reject(r) : Promise.resolve(r);
  };
  getProposal.mockImplementation(next);
}

/** The Ontology page, with the query that names its tab. */
function OntologyPage() {
  const { search } = useLocation();
  return <div>Ontology page {search}</div>;
}

function renderPage(
  extra?: React.ReactNode,
  page: React.ReactElement = <ProposalDetailPage />,
) {
  return render(
    <MemoryRouter initialEntries={["/namespaces/ns/proposals/p-1"]}>
      {extra}
      <Routes>
        <Route
          path="/namespaces/:namespaceId/proposals/:proposalId"
          element={page}
        />
        <Route
          path="/namespaces/:namespaceId/ontology"
          element={<OntologyPage />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

function tick(ms = 2000) {
  return act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

/** Choose Accept proposal; resolves its dialog once the datatype check is clean. */
async function openAcceptDialog(): Promise<HTMLElement> {
  fireEvent.click(
    await screen.findByRole("button", { name: "Accept proposal" }),
  );
  return screen.findByRole("dialog", { name: "Accept proposal" });
}

/**
 * Accept proposal once the page shows the proposal accepted: still named for the
 * action, off, and saying which version the accept published. Found by its text,
 * which Cloudscape follows with the reason.
 */
async function acceptedButton(
  reason = "This proposal was accepted as v3.",
): Promise<HTMLElement> {
  return waitFor(() => {
    const button = screen
      .getAllByRole("button")
      .find((b) => b.textContent?.startsWith("Accept proposal"));
    expect(button).toHaveAccessibleDescription(reason);
    return button!;
  });
}

function deployCheckbox(dialog: HTMLElement): HTMLElement {
  return within(dialog).getByRole("checkbox", { name: "Deploy immediately" });
}

/** Accept in the Accept proposal dialog, then run the accept poll that sees the "accepted" status. */
async function clickAccept() {
  const dialog = await openAcceptDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
  await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
  await tick();
}

const DEPLOY_DESCRIPTION =
  "Deploys the new version as soon as it is published, so it becomes the served ontology. Clear this to deploy it later from Ontology › Induction › Versions.";

/**
 * The text of what describes `element` (aria-describedby), its links included.
 * Its accessible description would be the same in a browser, but here it
 * reads a space after the link, before the final full stop.
 */
function descriptionText(element: HTMLElement): string {
  return (element.getAttribute("aria-describedby") ?? "")
    .split(/\s+/)
    .map((id) => document.getElementById(id)?.textContent ?? "")
    .join(" ")
    .trim();
}

function version(
  n: number,
  status: OntologyVersion["status"] = "PUBLISHED",
): OntologyVersion {
  return { version: n, status, ontologyId: "ont", source: "PROPOSAL" };
}

const NOT_DEPLOYED = /was published but not deployed/;

/**
 * Matches the innermost element whose whole text reads `text`, links
 * included: the name of the Versions tab is a link in a line of the accept
 * result, whose text a plain text match leaves out.
 */
function wholeText(text: string) {
  const reads = (node: Element | null) => node?.textContent?.trim() === text;
  return (_: string, node: Element | null) =>
    reads(node) &&
    Array.from(node?.children ?? []).every((child) => !reads(child));
}

function screenTextExact(text: string): HTMLElement {
  return screen.getByText(wholeText(text));
}

/** The content of the Accepted alert, which reports this tab's accept. */
function acceptedContent(): HTMLElement {
  const alert = createWrapper()
    .findAllAlerts()
    .find((a) => a.findHeader()?.getElement().textContent === "Accepted");
  if (!alert) throw new Error("no Accepted alert");
  return alert.findContent().getElement();
}

/**
 * The lines of the accept result, each found whole in the Accepted alert, which
 * shows them as plain text (a failure keeps the code block).
 */
function acceptLines(...lines: string[]): HTMLElement[] {
  const content = acceptedContent();
  expect(content.querySelector("pre")).toBeNull();
  return lines.map((line) => within(content).getByText(wholeText(line)));
}

/** The held banner's header, whose version is a link to the version's page. */
function heldHeader(version: number) {
  return wholeText(`Version v${version} was published but not deployed`);
}

/** The page of version `n` of the namespace. */
function versionPage(n: number): string {
  return `/namespaces/ns/ontology/versions/${n}`;
}

const VERSIONS_TAB = "/namespaces/ns/ontology?tab=versions";

/** The link to the namespace's Versions tab in `element`. */
function versionsLink(element: HTMLElement): HTMLElement {
  return within(element).getByRole("link", {
    name: "Ontology › Induction › Versions",
  });
}

describe("ProposalDetail: accept with Deploy immediately", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.resetAllMocks();
    acceptProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "accepting",
    });
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: 1,
      latestDeployment: null,
    });
    repairProposalDatatypes.mockResolvedValue({
      repaired_count: 0,
      changes: [],
    });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("is checked by default, sends deploy: true, and skips the wait when the outcome is already there", async () => {
    queueReads(PENDING, STARTED);
    renderPage();

    expect(deployCheckbox(await openAcceptDialog())).toBeChecked();
    // Only the dialog asks: the page has no checkbox of its own.
    expect(
      screen.getAllByRole("checkbox", { name: "Deploy immediately" }),
    ).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Accept" }));
    await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
    await tick();

    expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
      deploy: true,
    });
    const [published, deploying] = acceptLines(
      "Published as version v3.",
      "Deployment started. Follow it in Ontology › Induction › Versions.",
    );
    // Two lines, each its own element.
    expect(published.contains(deploying) || deploying.contains(published)).toBe(
      false,
    );
    expect(versionsLink(deploying)).toHaveAttribute("href", VERSIONS_TAB);
    // Initial load + the accept poll; no follow-up reads.
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(2);
    // The accept dialog's lineage lookup only: the held banner needs none.
    expect(listOntologyVersions).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument();
  });

  it("sends deploy: false when unchecked, points to the Versions tab, and does not wait for an outcome", async () => {
    queueReads(PENDING, ACCEPTED);
    renderPage();

    const dialog = await openAcceptDialog();
    fireEvent.click(deployCheckbox(dialog));
    fireEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
    await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
    await tick();

    expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
      deploy: false,
    });
    const [published, deployLater] = acceptLines(
      "Published as version v3.",
      "Deploy it from Ontology › Induction › Versions.",
    );
    // The version is a link to its page, where it is deployed.
    expect(within(published).getByRole("link", { name: "v3" })).toHaveAttribute(
      "href",
      versionPage(3),
    );
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument();
    // The name of the tab is a link that opens it in the console.
    fireEvent.click(versionsLink(deployLater));
    expect(
      await screen.findByText("Ontology page ?tab=versions"),
    ).toBeInTheDocument();
  });

  it("keeps following up past two polls until the deployment starts", async () => {
    queueReads(PENDING, ACCEPTED, ACCEPTED, ACCEPTED, ACCEPTED, STARTED);
    renderPage();
    await clickAccept();

    const waiting = [
      "Published as version v3.",
      "Waiting for the deployment to start…",
    ];
    acceptLines(...waiting);
    // The "Publishing a new ontology version" progress text is not shown
    // while the outcome is still being waited for.
    expect(
      screen.queryByText(/Publishing a new ontology version/),
    ).not.toBeInTheDocument();
    for (let i = 0; i < 3; i++) {
      await tick();
      acceptLines(...waiting);
    }
    await tick();

    acceptLines(
      "Published as version v3.",
      "Deployment started. Follow it in Ontology › Induction › Versions.",
    );
    expect(getProposal).toHaveBeenCalledTimes(6);
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(6);
  });

  it("shows the held banner when the hold is recorded only after several polls", async () => {
    queueReads(PENDING, ACCEPTED, ACCEPTED, ACCEPTED, HELD);
    renderPage();
    await clickAccept();
    await tick(6000);

    const header = await screen.findByText(heldHeader(3));
    // The version in the header and in the result is a link to its page.
    expect(within(header).getByRole("link", { name: "v3" })).toHaveAttribute(
      "href",
      versionPage(3),
    );
    const banner = screenTextExact(
      "Deploying would break governed metrics: revenue. Review the impact, then open this version from Ontology › Induction › Versions and deploy it.",
    );
    expect(versionsLink(banner)).toHaveAttribute("href", VERSIONS_TAB);
    // A held deploy gets no deployment note; the banner explains it.
    const [result] = acceptLines("Published as version v3.");
    expect(acceptedContent()).toHaveTextContent(/^Published as version v3\.$/);
    expect(within(result).getByRole("link", { name: "v3" })).toHaveAttribute(
      "href",
      versionPage(3),
    );
    // The accept dialog's lineage lookup, then the held banner's.
    expect(listOntologyVersions).toHaveBeenCalledTimes(2);
    expect(listOntologyVersions).toHaveBeenCalledWith(api, "ns");
  });

  it("keeps polling through a failed read", async () => {
    queueReads(PENDING, ACCEPTED, new Error("503"), STARTED);
    renderPage();
    await clickAccept();
    await tick(4000);

    acceptLines(
      "Published as version v3.",
      "Deployment started. Follow it in Ontology › Induction › Versions.",
    );
  });

  it("stops after about 30 seconds and says the deployment was requested", async () => {
    queueReads(PENDING, ACCEPTED);
    renderPage();
    await clickAccept();
    const requested =
      "Deployment requested. Check Ontology › Induction › Versions for its status.";

    await tick(26_000);
    expect(screen.queryByText(wholeText(requested))).not.toBeInTheDocument();
    await tick(6_000);
    const [, line] = acceptLines("Published as version v3.", requested);
    expect(versionsLink(line)).toHaveAttribute("href", VERSIONS_TAB);

    const reads = getProposal.mock.calls.length;
    // One read per poll interval for the 30 seconds, plus load and accept polls.
    expect(reads).toBeGreaterThanOrEqual(12);
    expect(reads).toBeLessThanOrEqual(18);
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(reads);
  });

  it("still reports a failed accept with its error and does not wait for an outcome", async () => {
    queueReads(
      PENDING,
      proposal({
        status: "accept_failed",
        accept_error: "Step 's3_persist' failed: boom",
      }),
    );
    renderPage();
    const dialog = await openAcceptDialog();
    fireEvent.click(deployCheckbox(dialog));
    fireEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
    await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
    await tick();

    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(
      screen.getByText("Step 's3_persist' failed: boom"),
    ).toBeInTheDocument();
    // A worker's error keeps its code block, line breaks and all.
    expect(
      screen.getByText("Step 's3_persist' failed: boom").closest("pre"),
    ).not.toBeNull();
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(2);
    // A retry is offered, and its dialog starts from the choice confirmed last.
    const retry = screen.getByRole("button", { name: "Accept proposal" });
    expect(retry).not.toBeDisabled();
    expect(retry).not.toHaveAttribute("aria-disabled", "true");
    expect(deployCheckbox(await openAcceptDialog())).not.toBeChecked();
  });
});

describe("ProposalDetailRoute", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.resetAllMocks();
    acceptProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "accepting",
    });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("starts fresh when the user navigates to another proposal", async () => {
    let p1Reads = 0;
    getProposal.mockImplementation((_api, _ns, id: string) => {
      if (id === "p-2")
        return Promise.resolve({ ...PENDING, proposal_id: "p-2" });
      p1Reads += 1;
      return Promise.resolve(p1Reads === 1 ? PENDING : STARTED);
    });
    renderPage(
      <Link to="/namespaces/ns/proposals/p-2">next proposal</Link>,
      <ProposalDetailRoute />,
    );
    await clickAccept();
    expect(acceptedContent()).toHaveTextContent(/^Published as version v3\./);

    fireEvent.click(screen.getByText("next proposal"));

    await screen.findByRole("button", { name: "Accept proposal" });
    expect(screen.queryByText(/Published as version/)).not.toBeInTheDocument();
  });
});

describe("ProposalDetail: Deploy immediately in the accept dialogs", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.resetAllMocks();
    acceptProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "accepting",
    });
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: 1,
      latestDeployment: null,
    });
    repairProposalDatatypes.mockResolvedValue({
      repaired_count: 0,
      changes: [],
    });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  /** Datatype checks that find one issue, and a repair that waits for `finish`. */
  function issuesFoundAndSlowRepair() {
    const repair: { finish: (v: unknown) => void } = { finish: () => {} };
    repairProposalDatatypes.mockImplementation(
      (
        _api: unknown,
        _ns: unknown,
        _id: unknown,
        opts?: { dryRun?: boolean },
      ) =>
        opts?.dryRun
          ? Promise.resolve({
              repaired_count: 1,
              changes: [{ found: "xsd:strng", canonical: "xsd:string" }],
            })
          : new Promise((resolve) => {
              repair.finish = resolve;
            }),
    );
    return repair;
  }

  it("is not offered once the proposal is accepted", async () => {
    queueReads(STARTED);
    renderPage();

    const accepted = await acceptedButton();
    expect(accepted).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(accepted);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(repairProposalDatatypes).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("checkbox", { name: "Deploy immediately" }),
    ).not.toBeInTheDocument();
  });

  it("says in the dialog what it does and where to deploy the version later", async () => {
    queueReads(PENDING);
    renderPage();

    const dialog = await openAcceptDialog();
    expect(
      within(dialog).getByText(
        "Accepting publishes this proposal as the namespace's next ontology version.",
      ),
    ).toBeInTheDocument();
    expect(descriptionText(deployCheckbox(dialog))).toBe(DEPLOY_DESCRIPTION);
    // The Versions tab it names is this namespace's, as a link.
    expect(versionsLink(dialog)).toHaveAttribute("href", VERSIONS_TAB);
  });

  it("is not on the page for other read-only statuses", async () => {
    queueReads(proposal({ status: "rejected" }));
    renderPage();

    expect(
      await screen.findByRole("button", { name: "Accept proposal" }),
    ).toBeDisabled();
    expect(
      screen.queryByRole("checkbox", { name: "Deploy immediately" }),
    ).not.toBeInTheDocument();
  });

  it("opens the dialog once the accept check ends, and Accept sends its value", async () => {
    let finishCheck!: (v: unknown) => void;
    repairProposalDatatypes.mockReturnValue(
      new Promise((resolve) => {
        finishCheck = resolve;
      }),
    );
    queueReads(PENDING, STARTED);
    renderPage();

    const accept = await screen.findByRole("button", {
      name: "Accept proposal",
    });
    fireEvent.click(accept);
    // The check runs on the button; nothing is asked or sent yet.
    await waitFor(() => expect(accept).toBeDisabled());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(acceptProposal).not.toHaveBeenCalled();

    await act(async () => {
      finishCheck({ repaired_count: 0, changes: [] });
    });
    const dialog = await screen.findByRole("dialog", {
      name: "Accept proposal",
    });
    fireEvent.click(deployCheckbox(dialog));
    fireEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
    await waitFor(() =>
      expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
        deploy: false,
      }),
    );
    expect(
      screen.queryByRole("dialog", { name: "Accept proposal" }),
    ).not.toBeInTheDocument();
  });

  it("opens the dialog when the accept check itself fails", async () => {
    repairProposalDatatypes.mockRejectedValue(new Error("check failed"));
    queueReads(PENDING, STARTED);
    renderPage();

    const dialog = await openAcceptDialog();
    fireEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
    await waitFor(() =>
      expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
        deploy: true,
      }),
    );
  });

  it("sends nothing when dismissed, and the next dialog starts from the choice confirmed last", async () => {
    queueReads(PENDING);
    renderPage();

    // Cleared, then dismissed with Cancel: the choice is not kept.
    let dialog = await openAcceptDialog();
    fireEvent.click(deployCheckbox(dialog));
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    // Cleared, then dismissed with Escape.
    dialog = await openAcceptDialog();
    expect(deployCheckbox(dialog)).toBeChecked();
    fireEvent.click(deployCheckbox(dialog));
    fireEvent.keyDown(deployCheckbox(dialog), { key: "Escape", keyCode: 27 });
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    dialog = await openAcceptDialog();
    expect(deployCheckbox(dialog)).toBeChecked();
    expect(acceptProposal).not.toHaveBeenCalled();
  });

  it("starts the datatype issues dialog from the choice confirmed last, and stays open while Repair & accept runs", async () => {
    const repair = issuesFoundAndSlowRepair();
    queueReads(PENDING, PENDING, STARTED);
    renderPage();

    fireEvent.click(
      await screen.findByRole("button", { name: "Accept proposal" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Accept with unrepaired datatype issues?",
    });
    const checkbox = deployCheckbox(dialog);
    expect(checkbox).toBeChecked();
    expect(descriptionText(checkbox)).toBe(DEPLOY_DESCRIPTION);
    expect(versionsLink(dialog)).toHaveAttribute("href", VERSIONS_TAB);
    fireEvent.click(checkbox); // unchecked
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Repair & accept" }),
    );
    await waitFor(() => expect(checkbox).toBeDisabled());
    // Dismissing would mean cancel, but the accept follows the repair: it is ignored.
    fireEvent.keyDown(checkbox, { key: "Escape", keyCode: 27 });
    expect(
      screen.getByRole("dialog", {
        name: "Accept with unrepaired datatype issues?",
      }),
    ).toBeInTheDocument();
    for (const name of ["Cancel", "Accept anyway"]) {
      expect(within(dialog).getByRole("button", { name })).toBeDisabled();
    }
    expect(acceptProposal).not.toHaveBeenCalled();

    await act(async () => {
      repair.finish({ repaired_count: 1, changes: [] });
    });
    await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
    expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
      deploy: false,
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("sends the datatype issues dialog's value with Accept anyway", async () => {
    issuesFoundAndSlowRepair();
    queueReads(PENDING, STARTED);
    renderPage();

    fireEvent.click(
      await screen.findByRole("button", { name: "Accept proposal" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Accept with unrepaired datatype issues?",
    });
    fireEvent.click(deployCheckbox(dialog));
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Accept anyway" }),
    );
    await waitFor(() =>
      expect(acceptProposal).toHaveBeenCalledWith(api, "ns", "p-1", {
        deploy: false,
      }),
    );
    // No second confirmation: the datatype dialog was it.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("says the accept publishes Latest plus the proposal, also when an older version is active", async () => {
    listOntologyVersions.mockResolvedValue({
      versions: [version(4), version(3), version(2)],
      activeVersion: 3,
      latestDeployment: null,
    });
    queueReads(PENDING);
    renderPage();

    const dialog = await openAcceptDialog();
    expect(
      await within(dialog).findByText(
        "Accepting publishes v5: Latest (v4) plus this proposal's changes. This is true even if an older version is active.",
      ),
    ).toBeInTheDocument();
    // In place of the rollback warning it replaces.
    expect(within(dialog).queryByText(/builds on/)).not.toBeInTheDocument();
    expect(listOntologyVersions).toHaveBeenCalledWith(api, "ns");
  });

  it("opens the dialog only once a slow versions read is back, with the notice in it", async () => {
    let listed!: (list: unknown) => void;
    listOntologyVersions.mockReturnValue(
      new Promise((resolve) => {
        listed = resolve;
      }),
    );
    queueReads(PENDING);
    renderPage();

    fireEvent.click(
      await screen.findByRole("button", { name: "Accept proposal" }),
    );
    await waitFor(() => expect(repairProposalDatatypes).toHaveBeenCalled());
    await tick(0);
    // The datatype check is back; the versions are not.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    await act(async () => {
      listed({
        versions: [version(4), version(3)],
        activeVersion: 3,
        latestDeployment: null,
      });
    });
    const dialog = await screen.findByRole("dialog", {
      name: "Accept proposal",
    });
    expect(
      within(dialog).getByText(
        "Accepting publishes v5: Latest (v4) plus this proposal's changes. This is true even if an older version is active.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "the active version is Latest",
      { versions: [version(4), version(3)], activeVersion: 4 },
      "Accepting publishes v5: Latest (v4)",
    ],
    [
      "the newest version did not publish",
      {
        versions: [version(4, "PUBLISH_FAILED"), version(3)],
        activeVersion: 3,
      },
      // Numbered on from the failed one, built on the newest published one.
      "Accepting publishes v5: Latest (v3)",
    ],
    [
      "no version is active",
      { versions: [version(1)], activeVersion: null },
      "Accepting publishes v2: Latest (v1)",
    ],
    [
      "a deployment is running",
      {
        versions: [version(4), version(3)],
        activeVersion: 3,
        latestDeployment: {
          deploymentId: "d-4",
          version: 4,
          status: "DEPLOYING" as const,
          partial: false,
          progress: {},
        },
      },
      "Accepting publishes v5: Latest (v4)",
    ],
  ])("names the next version and Latest when %s", async (_, list, says) => {
    listOntologyVersions.mockResolvedValue(list);
    queueReads(PENDING);
    renderPage();

    const dialog = await openAcceptDialog();
    expect(
      within(dialog).getByText(
        `${says} plus this proposal's changes. This is true even if an older version is active.`,
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["there is no version yet", { versions: [], activeVersion: null }],
    [
      "the ontology was deleted, which retired every version",
      {
        versions: [version(4), version(3)],
        activeVersion: null,
        resetAfterVersion: 4,
      },
    ],
  ])(
    "says only that the accept publishes the next version when %s",
    async (_, list) => {
      listOntologyVersions.mockResolvedValue({
        ...list,
        latestDeployment: null,
      });
      queueReads(PENDING);
      renderPage();

      const dialog = await openAcceptDialog();
      expect(
        within(dialog).getByText(
          "Accepting publishes this proposal as the namespace's next ontology version.",
        ),
      ).toBeInTheDocument();
      expect(within(dialog).queryByText(/Latest/)).not.toBeInTheDocument();
    },
  );

  it("accepts, saying only that it publishes the next version, when the versions cannot be read", async () => {
    listOntologyVersions.mockRejectedValue(new Error("boom"));
    queueReads(PENDING, STARTED);
    renderPage();

    const dialog = await openAcceptDialog();
    await tick(0);
    expect(
      within(dialog).getByText(
        "Accepting publishes this proposal as the namespace's next ontology version.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
    await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
  });
});

describe("ProposalDetail: Repair & accept ordering", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.resetAllMocks();
    acceptProposal.mockResolvedValue({
      proposal_id: "p-1",
      status: "accepting",
    });
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: 1,
      latestDeployment: null,
    });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("waits for the reload to finish before accepting", async () => {
    repairProposalDatatypes.mockImplementation(
      (
        _api: unknown,
        _ns: unknown,
        _id: unknown,
        opts?: { dryRun?: boolean },
      ) =>
        Promise.resolve(
          opts?.dryRun
            ? {
                repaired_count: 1,
                changes: [{ found: "xsd:strng", canonical: "xsd:string" }],
              }
            : { repaired_count: 1, changes: [] },
        ),
    );
    let finishReload!: (p: Proposal) => void;
    let reads = 0;
    getProposal.mockImplementation(() => {
      reads += 1;
      if (reads === 2)
        // The reload that follows the repair.
        return new Promise<Proposal>((resolve) => {
          finishReload = resolve;
        });
      return Promise.resolve(reads === 1 ? PENDING : STARTED);
    });
    renderPage();

    fireEvent.click(
      await screen.findByRole("button", { name: "Accept proposal" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Repair & accept" }),
    );
    await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(2));
    await tick(5000);
    expect(acceptProposal).not.toHaveBeenCalled();

    await act(async () => {
      finishReload(PENDING);
    });
    await waitFor(() => expect(acceptProposal).toHaveBeenCalled());
  });
});

describe("ProposalDetail: auto-deploy follow-up and held banner on load", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.resetAllMocks();
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: 1,
      latestDeployment: null,
    });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("follows up on an accepted proposal with no outcome yet and shows the banner when the hold arrives", async () => {
    queueReads(ACCEPTED, ACCEPTED, HELD_IN_PROGRESS);
    renderPage();

    await acceptedButton();
    expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument();
    await tick();
    expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument();
    await tick();

    expect(await screen.findByText(heldHeader(3))).toBeInTheDocument();
    expect(acceptProposal).not.toHaveBeenCalled();
    expect(listOntologyVersions).toHaveBeenCalledTimes(1);
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(3);
  });

  it("gives up quietly after about 30 seconds", async () => {
    queueReads(ACCEPTED);
    renderPage();

    await acceptedButton();
    await tick(32_000);
    const reads = getProposal.mock.calls.length;
    expect(reads).toBeLessThanOrEqual(18);
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(reads);
    expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument();
  });

  it("does not follow up when the outcome is already recorded", async () => {
    queueReads(STARTED);
    renderPage();

    await acceptedButton();
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(1);
  });

  it("does not follow up for a proposal without a published version", async () => {
    queueReads(proposal({ status: "accepted" }));
    renderPage();

    await acceptedButton("This proposal was accepted.");
    await tick(10_000);
    expect(getProposal).toHaveBeenCalledTimes(1);
  });

  it("shows the held banner on load and looks up the active version once", async () => {
    queueReads(
      proposal({
        status: "accepted",
        published_version: 3,
        auto_deploy_held: {
          reason: "DEPLOY_FAILED_TO_START",
          error: "lock timeout",
        },
      }),
    );
    renderPage();

    expect(await screen.findByText(heldHeader(3))).toBeInTheDocument();
    const banner = screenTextExact(
      "The deployment could not start: lock timeout. Open this version from Ontology › Induction › Versions and deploy it again.",
    );
    expect(versionsLink(banner)).toHaveAttribute("href", VERSIONS_TAB);
    await tick(10_000);
    expect(listOntologyVersions).toHaveBeenCalledTimes(1);
  });

  it("keeps the held banner when the active version cannot be looked up", async () => {
    listOntologyVersions.mockRejectedValue(new Error("boom"));
    queueReads(HELD_IN_PROGRESS);
    renderPage();

    expect(await screen.findByText(heldHeader(3))).toBeInTheDocument();
  });

  it.each([
    ["the active version", 3],
    ["a newer version", 5],
  ])("hides the held banner when %s is already deployed", async (_, active) => {
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: active,
      latestDeployment: null,
    });
    queueReads(HELD_IN_PROGRESS);
    renderPage();

    await waitFor(() => expect(listOntologyVersions).toHaveBeenCalled());
    await tick(0);
    expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument();
  });

  it.each([
    ["an older version", 2],
    ["no version", null],
  ])("shows the held banner when %s is active", async (_, active) => {
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: active,
      latestDeployment: null,
    });
    queueReads(HELD_IN_PROGRESS);
    renderPage();

    expect(await screen.findByText(heldHeader(3))).toBeInTheDocument();
  });

  it("picks up auto_deploy_held when Refresh brings it in", async () => {
    queueReads(STARTED, HELD_IN_PROGRESS);
    renderPage();

    await acceptedButton();
    expect(listOntologyVersions).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByText(heldHeader(3))).toBeInTheDocument();
    expect(listOntologyVersions).toHaveBeenCalledTimes(1);
  });

  it("looks the active version up again on Refresh", async () => {
    queueReads(HELD_IN_PROGRESS);
    renderPage();
    expect(await screen.findByText(heldHeader(3))).toBeInTheDocument();
    expect(listOntologyVersions).toHaveBeenCalledTimes(1);

    // The version gets deployed from the Versions tab in the meantime.
    listOntologyVersions.mockResolvedValue({
      versions: [],
      activeVersion: 3,
      latestDeployment: null,
    });
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    await waitFor(() =>
      expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument(),
    );
    expect(listOntologyVersions).toHaveBeenCalledTimes(2);
  });

  it("looks the active version up again when the published version changes", async () => {
    getProposal.mockImplementation((_api, _ns, id: string) =>
      Promise.resolve(
        id === "p-1"
          ? HELD_IN_PROGRESS
          : { ...HELD_IN_PROGRESS, proposal_id: "p-2", published_version: 4 },
      ),
    );
    renderPage(<Link to="/namespaces/ns/proposals/p-2">next proposal</Link>);

    expect(await screen.findByText(heldHeader(3))).toBeInTheDocument();
    expect(listOntologyVersions).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText("next proposal"));

    expect(await screen.findByText(heldHeader(4))).toBeInTheDocument();
    await waitFor(() => expect(listOntologyVersions).toHaveBeenCalledTimes(2));
  });

  it("stops following up when the page is left", async () => {
    queueReads(ACCEPTED);
    const { unmount } = renderPage();

    await acceptedButton();
    await tick(4000);
    const reads = getProposal.mock.calls.length;
    expect(reads).toBeGreaterThan(1);

    unmount();
    await tick(40_000);
    expect(getProposal).toHaveBeenCalledTimes(reads);
  });

  it("keeps the held banner hidden while the active version is being looked up", async () => {
    listOntologyVersions.mockReturnValue(new Promise(() => {}));
    queueReads(HELD_IN_PROGRESS);
    renderPage();

    await waitFor(() => expect(listOntologyVersions).toHaveBeenCalled());
    await tick(0);
    expect(screen.queryByText(NOT_DEPLOYED)).not.toBeInTheDocument();
  });

  it("ignores a late accepting-poll read once the proposal has moved on", async () => {
    const ACCEPTING = proposal({ status: "accepting" });
    let finishLate!: (p: Proposal) => void;
    let reads = 0;
    getProposal.mockImplementation(() => {
      reads += 1;
      if (reads === 2)
        // The 3 s accepting poll, answered only after the proposal is accepted.
        return new Promise<Proposal>((resolve) => {
          finishLate = resolve;
        });
      return Promise.resolve(reads === 1 ? ACCEPTING : STARTED);
    });
    renderPage();

    await waitFor(() => expect(getProposal).toHaveBeenCalledTimes(1));
    await tick(3000);
    expect(getProposal).toHaveBeenCalledTimes(2);
    // In an act, so the poll's cleanup has run before the late read settles, as it has in a browser.
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    });
    await acceptedButton();

    await act(async () => {
      finishLate(ACCEPTING);
    });
    // Still accepted: the late read did not take the page back to accepting.
    expect(await acceptedButton()).toHaveTextContent(/^Accept proposal/);
    expect(screen.queryByText("Accepting…")).not.toBeInTheDocument();
  });
});
