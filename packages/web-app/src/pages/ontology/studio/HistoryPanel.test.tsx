// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, fireEvent, within } from "@testing-library/react";
import { afterEach, describe, it, expect, vi } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { formatCloudscapeTimestamp } from "../../../utils/timestamps";
import {
  HistoryPanel,
  shortAuthor,
  type HistoryPanelProps,
} from "./HistoryPanel";
import type {
  StudioHistory,
  StudioHistoryEntry,
} from "../../../services/studio";

const HISTORY = {
  revision: 3,
  canUndo: true,
  canRedo: true,
  entries: [
    {
      revision: 3,
      kind: "undo" as const,
      source: "user" as const,
      rationale: null,
      changeSetId: null,
      author: "bob",
      at: null,
      summary: ["Undid revision 2"],
      opCount: 1,
      target: 2,
      warnings: [],
      active: false,
      undone: false,
    },
    {
      revision: 2,
      kind: "apply" as const,
      source: "agent" as const,
      rationale: "Legacy duplicates Customer",
      changeSetId: "cs-1",
      author: "alice",
      at: null,
      summary: ["Deleted class Legacy (detach its properties)"],
      opCount: 1,
      target: null,
      warnings: ["Another class is also labelled 'Order'"],
      active: false,
      undone: true,
    },
  ],
};

/** An entry of the history; a plain change by alice unless `fields` say otherwise. */
function entry(
  revision: number,
  fields: Partial<StudioHistoryEntry> = {},
): StudioHistoryEntry {
  return {
    revision,
    kind: "apply",
    source: "user",
    rationale: null,
    changeSetId: null,
    author: "alice",
    at: null,
    summary: [`Change ${revision}`],
    opCount: 1,
    target: null,
    warnings: [],
    active: true,
    undone: false,
    ...fields,
  };
}

function page(
  entries: StudioHistoryEntry[],
  more: Partial<StudioHistory> = {},
): StudioHistory {
  return {
    revision: entries[0]?.revision ?? 0,
    canUndo: true,
    canRedo: false,
    entries,
    ...more,
  };
}

function renderPanel(props: Partial<HistoryPanelProps> = {}) {
  const all: HistoryPanelProps = {
    history: HISTORY,
    loading: false,
    error: null,
    onRefresh: vi.fn(),
    onLoadOlder: vi.fn(),
    ...props,
  };
  const view = render(<HistoryPanel {...all} />);
  return {
    rerender: (next: Partial<HistoryPanelProps>) =>
      view.rerender(<HistoryPanel {...all} {...next} />),
  };
}

function showAll(name = "All entries") {
  fireEvent.click(screen.getByRole("button", { name }));
}

/** The revisions listed, top to bottom. */
function listed(): string[] {
  return within(screen.getByRole("list", { name: "Change history" }))
    .getAllByRole("listitem")
    .map((li) => li.getAttribute("data-testid") ?? "");
}

describe("HistoryPanel", () => {
  it("lists revisions newest first and marks undone ones", () => {
    renderPanel();
    // The changes in effect: the undo and the change it undid are left out.
    expect(screen.queryByTestId("history-3")).toBeNull();
    expect(screen.queryByTestId("history-2")).toBeNull();
    showAll();
    expect(listed()).toEqual(["history-3", "history-2"]);
    const newest = screen.getByTestId("history-3");
    // The line says what the entry is: no badge says it again.
    expect(within(newest).getByText("Undid revision 2")).toBeTruthy();
    expect(within(newest).queryByText("Undo")).toBeNull();
    const undone = screen.getByTestId("history-2");
    expect(within(undone).queryByText("Undone")).toBeNull();
    expect(
      within(undone).getByText("Undone in revision 3. Redo can restore it."),
    ).toBeTruthy();
    expect(within(undone).getByText(/also labelled 'Order'/)).toBeTruthy();
    // The last page offers no older revisions.
    expect(
      screen.queryByRole("button", { name: "Load older revisions" }),
    ).toBeNull();
  });

  it("offers older revisions while there is a next page", () => {
    const onLoadOlder = vi.fn();
    renderPanel({ history: { ...HISTORY, nextToken: "t-2" }, onLoadOlder });
    fireEvent.click(
      screen.getByRole("button", { name: "Load older revisions" }),
    );
    expect(onLoadOlder).toHaveBeenCalled();
  });

  it("marks an applied assistant change set and shows its rationale", () => {
    renderPanel();
    showAll();
    const agent = screen.getByTestId("history-2");
    expect(within(agent).getByText("Assistant")).toBeTruthy();
    expect(within(agent).getByText("Legacy duplicates Customer")).toBeTruthy();
    expect(
      within(screen.getByTestId("history-3")).queryByText("Assistant"),
    ).toBeNull();
  });

  it("says why it shows no rationale the caller's grant may not read", () => {
    const entries = HISTORY.entries.map((e) =>
      e.source === "agent"
        ? { ...e, rationale: null, rationaleWithheld: true }
        : e,
    );
    renderPanel({ history: { ...HISTORY, entries } });
    showAll();
    const agent = screen.getByTestId("history-2");
    expect(
      within(agent).getByText(
        "Hidden because it may name governed metrics that your role cannot see.",
      ),
    ).toBeTruthy();
  });

  it("refreshes on demand and shows a load error", () => {
    const onRefresh = vi.fn();
    renderPanel({
      history: null,
      error: "Could not read the history",
      onRefresh,
    });
    fireEvent.click(screen.getByRole("button", { name: "Refresh history" }));
    expect(onRefresh).toHaveBeenCalled();
    expect(screen.getByText("Could not read the history")).toBeTruthy();
  });

  it("says it is loading until the first page arrives", () => {
    renderPanel({ history: null, loading: true });
    expect(screen.getByText("Loading")).toBeTruthy();
  });

  it("shows the changes in effect, and every entry on demand", () => {
    renderPanel({
      history: page([
        entry(7, {
          source: "agent",
          summary: ["Added class Ward"],
          rationale: "Wards house patients",
        }),
        entry(6, { kind: "undo", target: 4, summary: ["Undid revision 4"] }),
        entry(5, { kind: "redo", target: 2, summary: ["Added class Clinic"] }),
        entry(4, {
          summary: ["Renamed care_site to site"],
          active: false,
          undone: true,
        }),
        entry(3, { kind: "undo", target: 2, summary: ["Undid revision 2"] }),
        entry(2, { summary: ["Added class Clinic"], active: false }),
        entry(0, { kind: "open", summary: ["Opened the draft on v5"] }),
      ]),
    });
    expect(
      screen.getByRole("button", { name: "Changes in effect" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(listed()).toEqual(["history-7", "history-2", "history-0"]);
    expect(screen.getByText("Showing 3 of 7 loaded revisions")).toBeTruthy();
    // The change Redo put back says so; the open says what it is in its line.
    expect(
      within(screen.getByTestId("history-2")).getByText(
        "Redone in revision 5.",
      ),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("history-0")).getByText(
        "Opened the draft on v5",
      ),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("history-0")).queryByText("Opened"),
    ).toBeNull();

    showAll();
    expect(listed()).toEqual([
      "history-7",
      "history-6",
      "history-5",
      "history-4",
      "history-3",
      "history-2",
      "history-0",
    ]);
    expect(screen.getByText("Showing 7 of 7 loaded revisions")).toBeTruthy();
    const redo = screen.getByTestId("history-5");
    // A redo says which revision it redid, then what that revision changed.
    expect(within(redo).getByText("Redid revision 2")).toBeTruthy();
    expect(within(redo).getByText("Added class Clinic")).toBeTruthy();
    expect(within(redo).queryByText("Redo")).toBeNull();
    const undone = screen.getByTestId("history-4");
    expect(within(undone).queryByText("Undone")).toBeNull();
    expect(
      within(undone).getByText("Undone in revision 6. Redo can restore it."),
    ).toBeTruthy();
    // Dimmed, and said in words as well.
    expect(
      within(undone)
        .getByText("Renamed care_site to site")
        .closest('[class*="text-status-inactive"]'),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("history-7"))
        .getByText("Added class Ward")
        .closest('[class*="text-status-inactive"]'),
    ).toBeNull();
  });

  it("follows a redo to its undo: the change is undone, and Redo can restore it", () => {
    renderPanel({
      history: page([
        entry(4, { kind: "undo", target: 3, summary: ["Undid revision 3"] }),
        entry(3, {
          kind: "redo",
          target: 1,
          summary: ["Added class Ward"],
          active: false,
          undone: true,
        }),
        entry(2, { kind: "undo", target: 1, summary: ["Undid revision 1"] }),
        entry(1, { summary: ["Added class Ward"], active: false }),
      ]),
    });
    expect(screen.queryByRole("list", { name: "Change history" })).toBeNull();
    expect(
      screen.getByText("No changes in effect among the loaded revisions."),
    ).toBeTruthy();
    showAll();
    const change = screen.getByTestId("history-1");
    // Redo holds the redo, not the change: the change still says Redo can
    // restore it.
    expect(
      within(change).getByText("Undone in revision 4. Redo can restore it."),
    ).toBeTruthy();
    const redo = screen.getByTestId("history-3");
    expect(within(redo).getByText("Redid revision 1")).toBeTruthy();
    expect(
      within(redo).getByText("Undone in revision 4. Redo can restore it."),
    ).toBeTruthy();
  });

  it("lists a redo in the changes in effect when the change it redid is on an older page", () => {
    // Revision 1, the change, and revision 2, its undo, are not loaded yet.
    const older = [
      entry(4, { kind: "undo", target: 3, summary: ["Undid revision 3"] }),
      entry(3, { summary: ["Added class Ward"], active: false }),
      entry(2, {
        kind: "redo",
        target: 1,
        summary: ["Renamed care_site to site"],
      }),
    ];
    const view = renderPanel({
      history: page(older, { nextToken: "t-2" }),
    });
    expect(listed()).toEqual(["history-2"]);
    expect(
      within(screen.getByTestId("history-2")).getByText("Redid revision 1"),
    ).toBeTruthy();
    expect(
      screen.queryByText("No changes in effect among the loaded revisions."),
    ).toBeNull();

    // Once the redo is undone, the change is out of effect again.
    view.rerender({
      history: page(
        [
          entry(5, { kind: "undo", target: 2, summary: ["Undid revision 2"] }),
          ...older,
        ],
        { nextToken: "t-2" },
      ),
    });
    expect(
      screen.getByText("No changes in effect among the loaded revisions."),
    ).toBeTruthy();
  });

  it("no longer says Redo can restore a change once a later change emptied the redo stack", () => {
    renderPanel({
      history: page([
        entry(52, { summary: ["Renamed care_site to site"] }),
        entry(51, { kind: "undo", target: 50, summary: ["Undid revision 50"] }),
        entry(50, {
          source: "agent",
          summary: ["Added class Ward"],
          active: false,
        }),
      ]),
    });
    expect(listed()).toEqual(["history-52"]);
    showAll();
    const ward = screen.getByTestId("history-50");
    expect(within(ward).getByText("Undone in revision 51.")).toBeTruthy();
    expect(within(ward).queryByText(/Redo can restore it/)).toBeNull();
    expect(
      within(ward)
        .getByText("Added class Ward")
        .closest('[class*="text-status-inactive"]'),
    ).toBeTruthy();
  });

  it("does not say Redo can restore a change on a read-only draft", () => {
    // The engine keeps the redo stack when review ends, but nothing can be redone.
    renderPanel({ readOnly: true });
    showAll();
    const undone = screen.getByTestId("history-2");
    expect(within(undone).getByText("Undone in revision 3.")).toBeTruthy();
    expect(within(undone).queryByText(/Redo can restore it/)).toBeNull();
  });

  it("gives a plain change no badge, and each warning a line of its own", () => {
    renderPanel({
      history: page([
        entry(2, {
          warnings: [
            "Another class is also labelled 'Order'",
            "Another attribute is also labelled 'email'",
          ],
        }),
      ]),
    });
    const change = screen.getByTestId("history-2");
    expect(within(change).queryByText("Change")).toBeNull();
    expect(
      within(change).getByText("Another class is also labelled 'Order'"),
    ).toBeTruthy();
    expect(
      within(change).getByText("Another attribute is also labelled 'email'"),
    ).toBeTruthy();
    expect(within(change).getByText("Revision 2, alice")).toBeTruthy();
  });

  it("counts the loaded revisions in the header, with a + while older ones remain", () => {
    const view = renderPanel({ history: page([entry(2), entry(1)]) });
    const heading = () => screen.getByRole("heading", { level: 2 });
    expect(heading()).toHaveTextContent("Change history (2)");
    view.rerender({ history: page([entry(2), entry(1)], { nextToken: "t" }) });
    expect(heading()).toHaveTextContent("Change history (2+)");
    expect(screen.getByText("Showing 2 of 2 loaded revisions")).toBeTruthy();
  });

  it("folds a long change set, and keeps it unfolded when newer entries arrive", () => {
    const long = entry(2, {
      summary: ["Line 1", "Line 2", "Line 3", "Line 4", "Line 5"],
    });
    const view = renderPanel({ history: page([long]) });
    const row = () => screen.getByTestId("history-2");
    expect(within(row()).getByText("Line 2")).toBeTruthy();
    expect(within(row()).queryByText("Line 3")).toBeNull();
    const more = within(row()).getByRole("button", { name: "Show 3 more" });
    expect(more).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(more);
    expect(within(row()).getByText("Line 5")).toBeTruthy();
    expect(
      within(row()).getByRole("button", { name: "Show less" }),
    ).toHaveAttribute("aria-expanded", "true");

    view.rerender({ history: page([entry(3), long]) });
    expect(within(row()).getByText("Line 5")).toBeTruthy();
    expect(
      within(screen.getByTestId("history-3")).getByText("Change 3"),
    ).toBeTruthy();
  });

  it("shows a summary of up to three lines whole", () => {
    renderPanel({
      history: page([entry(2, { summary: ["Line 1", "Line 2", "Line 3"] })]),
    });
    expect(screen.getByText("Line 3")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Show / })).toBeNull();
  });

  it("says so when there is no revision", () => {
    renderPanel({ history: page([]) });
    expect(screen.getByText("No revisions.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "All entries" })).toBeNull();
  });

  it("says what a revision is and what accepting publishes, also while it loads", () => {
    const LINE =
      "Each edit to this draft is saved as a revision, newest first. Accepting the draft publishes its latest revision as a new version.";
    const { rerender } = renderPanel({ history: null, loading: true });
    expect(screen.getByText(LINE)).toBeTruthy();
    rerender({ history: HISTORY, loading: false });
    expect(screen.getByText(LINE)).toBeTruthy();
  });

  it("names an author by an email address's name alone, and any other author whole", () => {
    expect(shortAuthor("sewoong@example.com")).toBe("sewoong…");
    expect(shortAuthor("alice")).toBe("alice");
    expect(shortAuthor("@team")).toBe("@team");
  });

  it("says what Changes in effect leaves out of All entries, beside the choice", () => {
    renderPanel();
    expect(
      screen.getByText(
        "Changes in effect lists the changes the draft still has. All entries also lists undone changes and each undo and redo.",
      ),
    ).toBeTruthy();
  });

  it("writes the time of a revision in the Cloudscape format, after its number and author", () => {
    const at = "2026-10-23T22:51:00Z";
    renderPanel({
      history: page([entry(57, { author: "sewoong@example.com", at })]),
    });
    // "Revision 57, sewoong…, October 23, 2026, 18:51 (UTC-4:00)" in New York:
    // the author's address cut short, whole in the line's title.
    const line = screen.getByText(
      `Revision 57, sewoong…, ${formatCloudscapeTimestamp(at, "en")}`,
    );
    expect(line.getAttribute("title")).toBe("sewoong@example.com");
    expect(formatCloudscapeTimestamp(at, "en")).toMatch(
      /^October 2[34], 2026, \d{2}:\d{2} \(UTC[+-]\d{1,2}:\d{2}\)$/,
    );
  });

  describe("in Japanese", () => {
    afterEach(() => {
      window.localStorage.clear();
      document.documentElement.lang = "";
    });

    it("writes the time of a revision for the Japanese locale", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      const at = "2026-10-24T07:51:24Z";
      render(
        <LocaleProvider>
          <HistoryPanel
            history={page([entry(4, { author: "bob", at })])}
            loading={false}
            error={null}
            onRefresh={vi.fn()}
            onLoadOlder={vi.fn()}
          />
        </LocaleProvider>,
      );
      expect(
        await screen.findByText(
          `リビジョン 4、bob、${formatCloudscapeTimestamp(at, "ja")}`,
        ),
      ).toBeTruthy();
    });

    it("writes the coded lines in Japanese and the others as the engine stored them", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      const coded = {
        ...HISTORY.entries[1],
        revision: 5,
        undone: false,
        summary: ["Added class Supplier", "Made Supplier a subclass of Party"],
        summaryMessages: [
          { code: "ADD_CLASS", params: { label: "Supplier" } },
          { code: "A_LATER_CODE", params: { term: "Supplier" } },
        ],
      };
      render(
        <LocaleProvider>
          <HistoryPanel
            history={{ ...HISTORY, entries: [coded, HISTORY.entries[0]] }}
            loading={false}
            error={null}
            onRefresh={vi.fn()}
            onLoadOlder={vi.fn()}
          />
        </LocaleProvider>,
      );
      const entry = await screen.findByTestId("history-5");
      expect(
        await within(entry).findByText("クラス Supplier を追加しました"),
      ).toBeTruthy();
      // A code this app does not know yet keeps the engine's English line.
      expect(
        within(entry).getByText("Made Supplier a subclass of Party"),
      ).toBeTruthy();
      // An entry stored before the codes has its English lines only.
      showAll("すべての項目");
      expect(
        within(screen.getByTestId("history-3")).getByText("Undid revision 2"),
      ).toBeTruthy();
    });

    it("writes coded warnings in Japanese, and those of an older revision as the engine stored them", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      const warned = {
        ...HISTORY.entries[1],
        revision: 6,
        undone: false,
        warnings: [
          "customer_email is mapped from table customer; with the domain Party, SPARQL through the VKG no longer offers it on Customer, but NL-to-SQL still does.",
        ],
        warningMessages: [
          {
            code: "DOMAIN_ON_PARENT_TABLE",
            params: {
              property: "customer_email",
              tables: "customer",
              domain: "Party",
              mappedClass: "Customer",
            },
          },
        ],
      };
      render(
        <LocaleProvider>
          <HistoryPanel
            history={{ ...HISTORY, entries: [warned, HISTORY.entries[1]] }}
            loading={false}
            error={null}
            onRefresh={vi.fn()}
            onLoadOlder={vi.fn()}
          />
        </LocaleProvider>,
      );
      expect(
        await within(await screen.findByTestId("history-6")).findByText(
          "customer_email はテーブル customer からマッピングされています。ドメインを Party にすると、VKG 経由の SPARQL では Customer で使えなくなりますが、NL-to-SQL では引き続き使えます。",
        ),
      ).toBeTruthy();
      showAll("すべての項目");
      expect(
        within(screen.getByTestId("history-2")).getByText(
          "Another class is also labelled 'Order'",
        ),
      ).toBeTruthy();
    });
  });
});
