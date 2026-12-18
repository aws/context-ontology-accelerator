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
import { MemoryRouter, useLocation } from "react-router-dom";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import type { ApiClient } from "@components/ApiClientProvider";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import type {
  StudioAcceptPreview,
  StudioStructuredCheck,
} from "../../../services/studio";
import { AcceptDialog } from "./AcceptDialog";

const studio = vi.hoisted(() => ({ getStudioAcceptPreview: vi.fn() }));
vi.mock("../../../services/studio", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../services/studio")>()),
  getStudioAcceptPreview: (...a: unknown[]) =>
    studio.getStudioAcceptPreview(...a),
}));
const engine = vi.hoisted(() => ({ listOntologyVersionsPage: vi.fn() }));
vi.mock("../../../services/ontology-engine", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../../../services/ontology-engine")
  >()),
  listOntologyVersionsPage: (...a: unknown[]) =>
    engine.listOntologyVersionsPage(...a),
}));

/** The namespace's versions, newest first, as one page lists them. */
function versions(...numbers: number[]) {
  return {
    versions: numbers.map((version) => ({
      version,
      status: "PUBLISHED",
      ontologyId: "o",
      source: "PROPOSAL",
    })),
    activeVersion: numbers[numbers.length - 1] ?? null,
  };
}

const api = {} as ApiClient;
const O = "http://e/o#";
const NONE = { count: 0, terms: [] };
const STRUCTURED: StudioStructuredCheck = {
  unmappedClasses: {
    count: 2,
    terms: [
      { iri: `${O}LoyaltyProgramme`, label: "Loyalty programme" },
      { iri: `${O}PremiumCustomer`, label: "Premium customer" },
    ],
  },
  unmappedProperties: {
    count: 1,
    terms: [
      {
        iri: `${O}customers_loyaltyTier`,
        label: "loyalty tier",
        domainIri: `${O}Customers`,
      },
    ],
  },
  labelDiffers: NONE,
  multiTableClasses: NONE,
  mapsNoTable: false,
  error: null,
};

function preview(overrides: Partial<StudioAcceptPreview> = {}) {
  return {
    revision: 2,
    baseVersion: 1,
    headVersion: 1,
    rebaseRequired: false,
    diff: {
      classes: { added: [], removed: [], changed: [] },
      objectProperties: { added: [], removed: [], changed: [] },
      datatypeProperties: { added: [], removed: [], changed: [] },
    },
    renamed: [],
    breakingMetrics: [],
    breakingMetricsError: null,
    structured: STRUCTURED,
    ...overrides,
  } satisfies StudioAcceptPreview;
}

const VERSIONS_TAB = "/namespaces/ns/ontology?tab=versions";

/** Where the app is, as the router has it. */
function Where() {
  const { pathname, search } = useLocation();
  return <div data-testid="where">{pathname + search}</div>;
}

function renderDialog(onAccept = vi.fn()) {
  return render(
    <MemoryRouter
      initialEntries={["/namespaces/ns/ontology/proposals/p-1/designer"]}
    >
      <AcceptDialog
        visible
        apiClient={api}
        namespace="ns"
        proposalId="p-1"
        revision={2}
        accepting={false}
        onDismiss={vi.fn()}
        onAccept={onAccept}
        onPreview={vi.fn()}
      />
      <Where />
    </MemoryRouter>,
  );
}

describe("AcceptDialog", () => {
  beforeEach(() => {
    studio.getStudioAcceptPreview.mockReset().mockResolvedValue(preview());
    // v1 is the newest version: the accept publishes v2.
    engine.listOntologyVersionsPage.mockReset().mockResolvedValue(versions(1));
  });

  it("names the version it publishes, with the revision as secondary text", async () => {
    renderDialog();
    expect(
      await screen.findByRole("dialog", { name: "Publish as v2" }),
    ).toBeTruthy();
    expect(engine.listOntologyVersionsPage).toHaveBeenCalledWith(api, "ns", {
      maxResults: 1,
    });
    expect(screen.getByText("Draft revision 2")).toBeTruthy();
    expect(
      screen.getByText(
        "Accepting publishes v2: Latest (v1) plus this proposal's changes. This is true even if an older version is active.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Terms compared with v1: 0 added, 0 changed, 0 removed.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/Accept revision/)).toBeNull();
    // Its button says what the header says.
    expect(
      screen.getByRole("button", { name: "Accept and publish as v2" }),
    ).toBeTruthy();
  });

  it("counts the competency questions this draft can answer or express", async () => {
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({
        questions: {
          total: 5,
          answerable: 1,
          expressible: 1,
          notExpressible: 1,
          unchecked: 2,
        },
      }),
    );
    renderDialog();
    expect(
      await screen.findByText("2 of 5 competency questions answerable"),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "1 can answer, 1 can express with no data, 1 can't express yet and 2 not checked on this draft.",
      ),
    ).toBeTruthy();
  });

  it.each([
    [
      "no question",
      {
        total: 0,
        answerable: 0,
        expressible: 0,
        notExpressible: 0,
        unchecked: 0,
      },
    ],
    ["an engine that does not count them", undefined],
  ])("says nothing of competency questions with %s", async (_, questions) => {
    studio.getStudioAcceptPreview.mockResolvedValue(preview({ questions }));
    renderDialog();
    await screen.findByText("Draft revision 2");
    expect(screen.queryByText(/competency question/)).toBeNull();
  });

  it("numbers on from the newest version, also one that failed or was retired", async () => {
    // A failed publish kept v7; v6 is Latest.
    engine.listOntologyVersionsPage.mockResolvedValue(versions(7, 6));
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({ baseVersion: 6, headVersion: 6 }),
    );
    renderDialog();
    expect(
      await screen.findByRole("dialog", { name: "Publish as v8" }),
    ).toBeTruthy();
    expect(
      await screen.findByText(/^Accepting publishes v8: Latest \(v6\)/),
    ).toBeTruthy();
  });

  it("names the next version without a number until it can read the newest one", async () => {
    engine.listOntologyVersionsPage.mockRejectedValue(
      new Error("Service Unavailable"),
    );
    renderDialog();
    expect(
      await screen.findByText(
        "Accepting publishes the next version: Latest (v1) plus this proposal's changes. This is true even if an older version is active.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByRole("dialog", { name: "Publish as the next version" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Accept and publish" }),
    ).toBeTruthy();
  });

  it("publishes the first version, or the first of a new history, from the proposal's changes alone", async () => {
    engine.listOntologyVersionsPage.mockResolvedValue(versions());
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({ baseVersion: null, headVersion: null }),
    );
    renderDialog();
    expect(
      await screen.findByRole("dialog", { name: "Publish as v1" }),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Accepting publishes v1: this proposal's changes, with no Latest version to start from.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Terms compared with no version: 0 added, 0 changed, 0 removed.",
      ),
    ).toBeTruthy();
  });

  it("puts the most serious consequence first: metrics, then structured queries, removals, renames and what they cannot answer", async () => {
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({
        diff: {
          classes: { added: [], removed: [`${O}Gone`], changed: [] },
          objectProperties: { added: [], removed: [], changed: [] },
          datatypeProperties: { added: [], removed: [], changed: [] },
        },
        renamed: [{ fromIri: `${O}A`, toIri: `${O}B`, kind: "renamed" }],
        breakingMetrics: [
          { metricId: "m1", name: "Customers", missingClassIri: `${O}C` },
        ],
        structured: {
          ...STRUCTURED,
          removedMappedClasses: {
            count: 1,
            terms: [{ iri: `${O}Orders`, label: "orders", tables: ["orders"] }],
          },
        },
      }),
    );
    renderDialog();
    await screen.findByText("Governed metrics this version breaks");
    const text = screen.getByRole("dialog").textContent ?? "";
    const order = [
      "Governed metrics this version breaks",
      "Removed from structured queries (1)",
      "Classes removed (1)",
      "Renamed or merged (1)",
      "Not answered by structured queries (3)",
      "Deploy immediately",
    ].map((title) => text.indexOf(title));
    expect(order.every((at) => at >= 0)).toBe(true);
    expect([...order].sort((a, b) => a - b)).toEqual(order);
    // Both structured-query headings say what structured queries are.
    expect(
      within(screen.getByRole("dialog")).getAllByRole("button", {
        name: "What structured queries are",
      }),
    ).toHaveLength(2);
  });

  it("says that breaking metrics the caller's grant leaves out exist, without naming them", async () => {
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({ breakingMetrics: [], breakingMetricsHidden: true }),
    );
    renderDialog();
    expect(
      await screen.findByText("Governed metrics this version breaks"),
    ).toBeTruthy();
    expect(
      screen.getByText("Governed metrics that your role cannot see"),
    ).toBeTruthy();
  });

  it("links the Versions tab where the held deployment is made", async () => {
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({
        breakingMetrics: [
          { metricId: "m1", name: "Customers", missingClassIri: `${O}C` },
        ],
      }),
    );
    renderDialog();
    await screen.findByText("Governed metrics this version breaks");
    const alert = createWrapper()
      .findAllAlerts()
      .find(
        (a) =>
          a.findHeader()?.getElement().textContent ===
          "Governed metrics this version breaks",
      )!
      .getElement();
    expect(alert.textContent).toContain(
      "An automatic deployment is held until you deploy this version from Ontology › Induction › Versions and acknowledge them.",
    );
    const link = within(alert).getByRole("link", {
      name: "Ontology › Induction › Versions",
    });
    expect(link.getAttribute("href")).toBe(VERSIONS_TAB);
    fireEvent.click(link);
    expect(screen.getByTestId("where").textContent).toBe(VERSIONS_TAB);
  });

  it("lists the added or changed terms that structured queries cannot answer", async () => {
    renderDialog();
    expect(
      await screen.findByText("Not answered by structured queries (3)"),
    ).toBeTruthy();
    expect(screen.getByText("Loyalty programme")).toBeTruthy();
    expect(screen.getByText("Premium customer")).toBeTruthy();
    expect(screen.getByText("loyalty tier").getAttribute("title")).toBe(
      `${O}customers_loyaltyTier`,
    );
    expect(screen.queryByText(/structured queries are off/)).toBeNull();
  });

  it("says what Deploy immediately does, as the proposal page's accept dialogs do", async () => {
    renderDialog();
    const deploy = await screen.findByRole("checkbox", {
      name: "Deploy immediately",
    });
    expect(deploy).toBeChecked();
    // Read as text: its accessible description here reads a space after the
    // link to the Versions tab, which a browser does not.
    const description = document.getElementById(
      deploy.getAttribute("aria-describedby") ?? "",
    );
    expect(description?.textContent).toBe(
      "Deploys the new version as soon as it is published, so it becomes the served ontology. Clear this to deploy it later from Ontology › Induction › Versions.",
    );
  });

  it("opens the Versions tab from what Deploy immediately says, and leaves the choice as it was", async () => {
    const onAccept = vi.fn();
    renderDialog(onAccept);
    const deploy = await screen.findByRole("checkbox", {
      name: "Deploy immediately",
    });
    const link = screen.getByRole("link", {
      name: "Ontology › Induction › Versions",
    });
    expect(link.getAttribute("href")).toBe(VERSIONS_TAB);
    fireEvent.click(link);
    expect(screen.getByTestId("where").textContent).toBe(VERSIONS_TAB);
    expect(deploy).toBeChecked();
    // A click on the rest of the description still turns it over.
    fireEvent.click(screen.getByText(/^Deploys the new version/));
    expect(deploy).not.toBeChecked();
    fireEvent.click(
      screen.getByRole("button", { name: /^Accept and publish/ }),
    );
    await waitFor(() => expect(onAccept).toHaveBeenCalledWith(false));
  });

  /** The versions after another accept reserved v2 and failed: v1 is still Latest. */
  const V2_FAILED = {
    versions: [
      { version: 2, status: "FAILED", ontologyId: "o", source: "PROPOSAL" },
      { version: 1, status: "PUBLISHED", ontologyId: "o", source: "PROPOSAL" },
    ],
    activeVersion: 1,
  };

  it("reads the newest version again on Accept, and asks again when another took the number", async () => {
    const onAccept = vi.fn();
    renderDialog(onAccept);
    const button = await screen.findByRole("button", {
      name: "Accept and publish as v2",
    });
    engine.listOntologyVersionsPage.mockResolvedValue(V2_FAILED);
    fireEvent.click(button);
    expect(
      await screen.findByText(
        "Another version took the number while this dialog was open: the accept now publishes v3. Choose Accept and publish as v3 to go on.",
      ),
    ).toBeTruthy();
    expect(screen.getByRole("dialog", { name: "Publish as v3" })).toBeTruthy();
    // It read the preview again: still built on Latest, so the accept can go ahead.
    expect(studio.getStudioAcceptPreview).toHaveBeenCalledTimes(2);
    expect(onAccept).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: "Accept and publish as v3" }),
    );
    await waitFor(() => expect(onAccept).toHaveBeenCalledWith(true));
    expect(engine.listOntologyVersionsPage).toHaveBeenCalledTimes(3);
  });

  it("asks for an update, not a new number, when another accept published the version", async () => {
    const onAccept = vi.fn();
    renderDialog(onAccept);
    const button = await screen.findByRole("button", {
      name: "Accept and publish as v2",
    });
    engine.listOntologyVersionsPage.mockResolvedValue(versions(2, 1));
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({ rebaseRequired: true, headVersion: 2 }),
    );
    fireEvent.click(button);
    expect(
      await screen.findByText("Update to the latest version first"),
    ).toBeTruthy();
    expect(screen.queryByText(/^Another version took the number/)).toBeNull();
    expect(
      (
        screen.getByRole("button", {
          name: "Accept and publish as v3",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
    expect(onAccept).not.toHaveBeenCalled();
  });

  it("starts no accept from a click the dialog went away from", async () => {
    // The proposal page closes the dialog by unmounting it.
    const onAccept = vi.fn();
    const { unmount } = renderDialog(onAccept);
    const button = await screen.findByRole("button", {
      name: "Accept and publish as v2",
    });
    let answer: (v: unknown) => void = () => undefined;
    engine.listOntologyVersionsPage.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    fireEvent.click(button);
    // The choice is fixed while the accept starts.
    expect(
      screen.getByRole("checkbox", { name: "Deploy immediately" }),
    ).toBeDisabled();
    unmount();
    await act(async () => answer(versions(1)));
    expect(onAccept).not.toHaveBeenCalled();
  });

  it("takes no lower number for another's: it reads the preview again and waits", async () => {
    const onAccept = vi.fn();
    renderDialog(onAccept);
    const button = await screen.findByRole("button", {
      name: "Accept and publish as v2",
    });
    // The versions were purged meanwhile.
    engine.listOntologyVersionsPage.mockResolvedValue(versions());
    fireEvent.click(button);
    expect(
      await screen.findByRole("button", { name: "Accept and publish as v1" }),
    ).toBeTruthy();
    expect(screen.queryByText(/^Another version took the number/)).toBeNull();
    expect(onAccept).not.toHaveBeenCalled();
  });

  it("accepts as named when the newest version cannot be read again", async () => {
    const onAccept = vi.fn();
    renderDialog(onAccept);
    const button = await screen.findByRole("button", {
      name: "Accept and publish as v2",
    });
    engine.listOntologyVersionsPage.mockRejectedValue(
      new Error("Service Unavailable"),
    );
    fireEvent.click(button);
    await waitFor(() => expect(onAccept).toHaveBeenCalledWith(true));
  });

  it("counts the terms past the first 20", async () => {
    const terms = Array.from({ length: 100 }, (_, i) => ({
      iri: `${O}C${i}`,
      label: `C${i}`,
    }));
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({
        structured: {
          ...STRUCTURED,
          unmappedClasses: { count: 140, terms },
        },
      }),
    );
    renderDialog();
    expect(
      await screen.findByText("Not answered by structured queries (141)"),
    ).toBeTruthy();
    expect(screen.getByText("C19")).toBeTruthy();
    expect(screen.queryByText("C20")).toBeNull();
    // Each group shows its first 20: the attribute, then C0 to C19.
    expect(screen.getByText("and 120 more")).toBeTruthy();
  });

  it("keeps the attributes and relationships of mapped classes in view next to many new classes", async () => {
    // A first documents induction can add dozens of classes; a mapped class's new attribute stays listed.
    const classes = Array.from({ length: 21 }, (_, i) => ({
      iri: `${O}Concept${i}`,
      label: `Document concept ${i}`,
    }));
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({
        structured: {
          ...STRUCTURED,
          unmappedClasses: { count: 21, terms: classes },
          unmappedProperties: {
            count: 2,
            terms: [
              ...STRUCTURED.unmappedProperties.terms,
              {
                iri: `${O}customers_preferredOrder`,
                label: "preferred order",
                domainIri: `${O}Customers`,
              },
            ],
          },
        },
      }),
    );
    renderDialog();
    expect(
      await screen.findByText("Not answered by structured queries (23)"),
    ).toBeTruthy();
    expect(screen.getByText("loyalty tier")).toBeTruthy();
    expect(screen.getByText("preferred order")).toBeTruthy();
    expect(screen.getByText("Document concept 19")).toBeTruthy();
    expect(screen.getByText("and 1 more")).toBeTruthy();
  });

  it("lists the mapped terms the draft takes out of structured queries, with their tables and columns", async () => {
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({
        structured: {
          ...STRUCTURED,
          removedMappedClasses: {
            count: 1,
            terms: [{ iri: `${O}Orders`, label: "orders", tables: ["orders"] }],
          },
          removedMappedProperties: {
            count: 22,
            terms: Array.from({ length: 22 }, (_, i) => ({
              iri: `${O}customers_c${i}`,
              label: `c${i}`,
              domainIri: `${O}Customers`,
              physicalName: `c${i}`,
            })),
          },
        },
      }),
    );
    renderDialog();
    expect(
      await screen.findByText("Removed from structured queries (23)"),
    ).toBeTruthy();
    expect(screen.getByText("orders (orders)").getAttribute("title")).toBe(
      `${O}Orders`,
    );
    expect(screen.getByText("c18 (c18)")).toBeTruthy();
    expect(screen.queryByText("c19 (c19)")).toBeNull();
    expect(screen.getByText("and 3 more")).toBeTruthy();
  });

  it("shows no removed list when the draft deletes nothing mapped, or for an engine that does not say", async () => {
    renderDialog();
    expect(
      await screen.findByText("Not answered by structured queries (3)"),
    ).toBeTruthy();
    expect(screen.queryByText(/Removed from structured queries/)).toBeNull();
  });

  it("warns that a draft mapping no table turns structured queries off", async () => {
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({
        structured: {
          ...STRUCTURED,
          unmappedClasses: NONE,
          unmappedProperties: NONE,
          mapsNoTable: true,
        },
      }),
    );
    renderDialog();
    expect(
      await screen.findByText(
        "This draft maps no table; structured queries are off after deploy.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/Not answered by structured queries/)).toBeNull();
  });

  it("says when the no-table check could not run, as the engine wrote it", async () => {
    const error =
      "The table mappings of the version the draft was built on could not be read.";
    studio.getStudioAcceptPreview.mockResolvedValue(
      preview({ structured: { ...STRUCTURED, error } }),
    );
    renderDialog();
    expect(await screen.findByText(error)).toBeTruthy();
    expect(
      screen.getByText("Not answered by structured queries (3)"),
    ).toBeTruthy();
  });

  it("shows no structured-query list for an engine that does not send it", async () => {
    const { structured: _s, ...older } = preview();
    studio.getStudioAcceptPreview.mockResolvedValue(older);
    renderDialog();
    expect(await screen.findByText(/^Accepting publishes/)).toBeTruthy();
    expect(screen.queryByText(/Not answered by structured queries/)).toBeNull();
  });

  describe("in Japanese", () => {
    const METRICS =
      "Breaking metrics could not be checked; the graph database may be unreachable.";
    const BASE_MAPPING =
      "The table mappings of the version the draft was built on could not be read.";

    afterEach(() => {
      window.localStorage.clear();
      document.documentElement.lang = "";
    });

    it("names the version it publishes in Japanese", async () => {
      renderInJapanese();
      expect(
        await screen.findByRole("dialog", { name: "v2 として公開" }),
      ).toBeTruthy();
      expect(
        await screen.findByText(
          "承認すると v2 が公開されます。内容は「最新」（v1）にこの提案の変更を加えたものです。古いバージョンがアクティブな場合も同じです。",
        ),
      ).toBeTruthy();
    });

    it("reads as one sentence in Japanese while the version's number is unknown", async () => {
      engine.listOntologyVersionsPage.mockRejectedValue(
        new Error("Service Unavailable"),
      );
      renderInJapanese();
      expect(
        await screen.findByText(
          "承認すると次のバージョンが公開されます。内容は「最新」（v1）にこの提案の変更を加えたものです。古いバージョンがアクティブな場合も同じです。",
        ),
      ).toBeTruthy();
    });

    function renderInJapanese() {
      window.localStorage.setItem("scl.locale", "ja");
      return render(
        <LocaleProvider>
          <MemoryRouter>
            <AcceptDialog
              visible
              apiClient={api}
              namespace="ns"
              proposalId="p-1"
              revision={2}
              accepting={false}
              onDismiss={vi.fn()}
              onAccept={vi.fn()}
              onPreview={vi.fn()}
            />
          </MemoryRouter>
        </LocaleProvider>,
      );
    }

    it("writes the engine's fixed errors in Japanese by their codes", async () => {
      studio.getStudioAcceptPreview.mockResolvedValue(
        preview({
          breakingMetricsError: METRICS,
          breakingMetricsErrorCode: "METRICS_UNCHECKED",
          structured: {
            ...STRUCTURED,
            error: BASE_MAPPING,
            errorCode: "BASE_MAPPING_UNREADABLE",
          },
        }),
      );
      renderInJapanese();
      expect(
        await screen.findByText(
          "壊れるメトリクスを確認できませんでした。グラフデータベースに接続できない可能性があります。",
        ),
      ).toBeTruthy();
      expect(
        screen.getByText(
          "ドラフトがベースにしているバージョンのテーブルマッピングを読み取れませんでした。",
        ),
      ).toBeTruthy();
    });

    it("shows them as the engine wrote them from an engine that sends no codes", async () => {
      studio.getStudioAcceptPreview.mockResolvedValue(
        preview({
          breakingMetricsError: METRICS,
          structured: { ...STRUCTURED, error: BASE_MAPPING },
        }),
      );
      renderInJapanese();
      expect(await screen.findByText(METRICS)).toBeTruthy();
      expect(screen.getByText(BASE_MAPPING)).toBeTruthy();
    });
  });
});
