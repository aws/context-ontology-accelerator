// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { test, expect } from "../../fixtures/test";
import {
  readE2EEnv,
  readDesignerEnv,
  requireDesignerEnv,
  MISSING_ENV_REASON,
  MISSING_DESIGNER_ENV_REASON,
} from "../../fixtures/env";
import type { DesignerClass } from "../../pages/OntologyDesignerPage";

/**
 * The Ontology designer on a draft that is already open (inducing one takes
 * minutes): open it from the proposal page, the proposal page's header
 * actions, the page layout and full screen, inspect a class, change its label
 * and undo the change, the Checks tab and the Query console.
 *
 * The tests run in order in one worker, so the label change never runs beside
 * a test that reads the same class. The change is undone in the test, and the
 * fixture puts the label back if the test fails before its Undo. Nothing is
 * accepted, deployed or deleted.
 *
 * Not covered: the assistant in the Chat tab. A chat turn saves its history
 * and the conversation's memory into the draft, which is shared, and no API
 * removes them.
 */

/** A class to select and rename: editable, and the only one with its label. */
function pickClass(classes: DesignerClass[]): DesignerClass {
  const pick = classes.find(
    (c) =>
      c.editable && classes.filter((o) => o.label === c.label).length === 1,
  );
  if (!pick) {
    throw new Error("the draft has no editable class with a label of its own");
  }
  return pick;
}

test.describe("ontology-designer: draft", () => {
  test.skip(!readE2EEnv(), MISSING_ENV_REASON);
  test.skip(!readDesignerEnv(), MISSING_DESIGNER_ENV_REASON);
  test.describe.configure({ mode: "default" });
  test.setTimeout(90_000);

  test("opens the draft from the proposal page", async ({
    page,
    ontologyDesignerPage: designer,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    const title = await designer.gotoProposal(namespaceId, proposalId);
    const classes = await designer.continueInDesigner();

    // The same proposal, the revision on screen, and every class the graph has.
    // Both titles name the first 8 characters of the proposal's id.
    const shortId = proposalId.slice(0, 8);
    expect(title).toContain(shortId);
    await expect(designer.title).toHaveText(
      new RegExp(`^Ontology designer: .*\\b${shortId}\\b`),
    );
    await expect(designer.revisionLine).toHaveText(
      /^Revision \d+, built on (v\d+|no version), \d+ class(es)?$/,
    );
    await expect(
      page.getByRole("tab", { name: "Inspector", selected: true }),
    ).toBeVisible();
    // Under the tab's standing description line, the Inspector waits for a selection.
    await expect(
      designer.inspector.getByRole("heading", {
        level: 2,
        name: "No class selected",
      }),
    ).toBeVisible();
    await expect(designer.inspector).toContainText(
      "Select a class in the graph, or find one below, to inspect and edit it.",
    );
    expect(classes.length).toBeGreaterThan(0);
    for (const cls of classes) {
      await expect(designer.graphNode(cls.iri)).toBeAttached();
    }
    // An editing page: the console's side navigation starts closed there.
    await expect(designer.navigationToggle).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  test("the graph and the side panel fill the page, and the panel hides and comes back", async ({
    page,
    ontologyDesignerPage: designer,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    await designer.goto(namespaceId, proposalId);
    const canvas = await designer.canvas.boundingBox();
    expect(canvas?.height ?? 0).toBeGreaterThanOrEqual(479);

    // A long tab scrolls inside the panel: the page is no taller on History
    // (each run of these tests adds to it) than on the Inspector. It lists all
    // entries, because each run undoes its changes, so the newest loaded
    // revisions can hold no change in effect.
    const pageHeight = () =>
      page.evaluate(() => document.documentElement.scrollHeight);
    const onInspector = await pageHeight();
    await designer.openTab("History");
    await designer.showAllHistoryEntries();
    await expect(page.getByTestId(/^history-\d+$/).first()).toBeVisible();
    expect(await pageHeight()).toBeLessThanOrEqual(onInspector + 1);

    await designer.toggleSidePanel("Hide side panel");
    await expect(page.getByRole("tab", { name: "History" })).toBeHidden();
    expect((await designer.canvas.boundingBox())?.width ?? 0).toBeGreaterThan(
      canvas?.width ?? 0,
    );
    await designer.toggleSidePanel("Show side panel");
    await expect(
      page.getByRole("tab", { name: "History", selected: true }),
    ).toBeVisible();
    await expect(
      designer.toolbar.getByRole("button", {
        name: "Hide side panel",
        exact: true,
      }),
    ).toBeVisible();
  });

  test("full screen keeps the side panel, the right-click menu and its dialog, and ends with the browser's", async ({
    page,
    ontologyDesignerPage: designer,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    const cls = pickClass(await designer.goto(namespaceId, proposalId));
    const topNav = page.locator("#top-nav");
    const breadcrumbs = page.getByRole("navigation", { name: "Breadcrumbs" });
    await expect(topNav).toBeVisible();
    await expect(breadcrumbs).toBeVisible();
    const browserShowsFullScreen = {
      message:
        "the browser shows the page full screen (a runner that refuses requestFullscreen cannot run this test)",
    };

    await designer.fullScreenButton.click();
    await expect(topNav).toBeHidden();
    await expect(breadcrumbs).toHaveCount(0);
    await expect(
      page.getByRole("tab", { name: "Inspector", selected: true }),
    ).toBeVisible();
    await expect
      .poll(() => designer.inBrowserFullScreen(), browserShowsFullScreen)
      .toBe(true);

    // A dialog opened from the graph shows above the full-screen page. It is
    // cancelled: nothing is saved.
    await page.getByRole("button", { name: "Fit View" }).click();
    await designer.graphNode(cls.iri).click({ button: "right" });
    await page.getByRole("menuitem", { name: "Rename", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: `Rename ${cls.label}` });
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(dialog).toBeHidden();
    await expect(topNav).toBeHidden();

    await designer.exitFullScreenButton.click();
    await expect(topNav).toBeVisible();
    await expect(breadcrumbs).toBeVisible();
    await expect(designer.fullScreenButton).toBeVisible();
    await expect.poll(() => designer.inBrowserFullScreen()).toBe(false);

    // Escape leaves the browser's full screen, and the console comes back
    // with it. The browser takes that key itself, so the test leaves it as
    // the browser does; pressing Escape is a check in a headed browser.
    await designer.fullScreenButton.click();
    await expect(topNav).toBeHidden();
    await expect
      .poll(() => designer.inBrowserFullScreen(), browserShowsFullScreen)
      .toBe(true);
    await designer.leaveBrowserFullScreen();
    await expect(topNav).toBeVisible();
    await expect(breadcrumbs).toBeVisible();
    await expect(designer.fullScreenButton).toBeVisible();
    await expect.poll(() => designer.inBrowserFullScreen()).toBe(false);
  });

  test("the proposal page keeps its actions in one menu beside Accept proposal", async ({
    page,
    ontologyDesignerPage: designer,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    await designer.gotoProposal(namespaceId, proposalId);
    const main = page.getByRole("main");
    // The header's, first: the notice that the designer is editing the
    // proposal can offer Continue in Ontology designer too.
    for (const name of [
      "Refresh",
      "Continue in Ontology designer",
      "Accept proposal",
    ]) {
      await expect(
        main.getByRole("button", { name, exact: true }).first(),
      ).toBeVisible();
    }
    // The breadcrumb leads back, and the accept dialogs ask about deploying.
    await expect(
      main.getByRole("button", { name: "Back", exact: true }),
    ).toHaveCount(0);
    await expect(
      main.getByRole("checkbox", { name: "Deploy immediately" }),
    ).toHaveCount(0);

    // Opening the menu changes nothing; no action is chosen.
    const items = await designer.proposalActions();
    await expect(items).toHaveText([
      "Validate",
      "Save changes",
      "Cancel proposal",
    ]);
    // The designer owns the draft, so nothing is saved from this page.
    await expect(items.filter({ hasText: "Save changes" })).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("menu")).toHaveCount(0);
  });

  test("a class selected in the graph shows in the Inspector with its mappings", async ({
    ontologyDesignerPage: designer,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    const cls = pickClass(await designer.goto(namespaceId, proposalId));
    const term = await designer.selectClass(cls);

    await expect(
      designer.graphNode(cls.iri).getByTitle(cls.label, { exact: true }),
    ).toHaveAttribute("data-selected", "true");
    await expect(designer.inspectorTitle(cls.label)).toBeVisible();
    await expect(
      designer.inspector.getByText(cls.iri, { exact: true }),
    ).toBeVisible();
    await designer.expectLabel(cls.label);

    // The Mappings section: each table the class is mapped from, or, in its
    // header while it is closed, that it has none.
    await expect(designer.inspectorSection("Mappings")).toBeVisible();
    const notMapped = designer.inspector.getByText("Not mapped to a table", {
      exact: true,
    });
    if (term.mappings === 0) {
      await expect(notMapped).toBeVisible();
    } else {
      await expect(notMapped).toHaveCount(0);
      await designer.expandSection("Mappings");
      // A list item per mapping: a table two mappings read is listed twice.
      for (const table of new Set(term.tables)) {
        await expect(
          designer.inspector
            .getByRole("listitem")
            .filter({ hasText: `(table ${table})` }),
        ).toHaveCount(term.tables.filter((t) => t === table).length);
      }
    }
  });

  test("a label change shows in the History, and Undo puts the label back", async ({
    ontologyDesignerPage: designer,
    uniqueName,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    const cls = pickClass(await designer.goto(namespaceId, proposalId));
    const term = await designer.selectClass(cls);
    const label = uniqueName("designer");

    const changed = await designer.rename(term, label);
    await expect(designer.inspectorTitle(label)).toBeVisible();
    await expect(designer.graphNode(cls.iri)).toContainText(label);

    await designer.openTab("History");
    const change = designer.historyEntry(changed);
    await expect(change).toContainText(`Revision ${changed}`);
    await expect(change).toContainText(`Renamed ${term.label} to ${label}`);

    const undone = await designer.undo();
    // No longer in effect: the default view leaves out the change and its undo.
    await expect(change).toHaveCount(0);
    await designer.showAllHistoryEntries();
    await expect(designer.historyEntry(undone)).toContainText(
      `Undid revision ${changed}`,
    );
    // Redo can still restore it, and the entry says so.
    await expect(change).toContainText(
      `Undone in revision ${undone}. Redo can restore it.`,
    );

    await designer.openTab("Inspector");
    await expect(designer.inspectorTitle(term.label)).toBeVisible();
    await expect(designer.labelInput).toHaveValue(term.label);
    await expect(designer.graphNode(cls.iri)).toContainText(term.label);
  });

  test("the Checks tab lists the classes structured queries cannot answer", async ({
    page,
    ontologyDesignerPage: designer,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    await designer.goto(namespaceId, proposalId);
    const revision = await designer.revision();
    const checks = await designer.openChecks();
    const { unmapped } = checks;
    expect(
      unmapped.labels.length,
      "the draft has a class with no table mapping",
    ).toBeGreaterThan(0);

    await expect(
      page.getByRole("heading", {
        name: `Checks of revision ${revision}`,
        exact: true,
      }),
    ).toBeVisible();
    // One line counts every section's lines by severity, and each section's
    // title counts its own, as the checks' answer has them.
    await expect(page.getByText(checks.summary, { exact: true })).toBeVisible();
    await expect(designer.structuredQueriesToggle).toHaveAccessibleName(
      checks.structuredTitle,
    );
    await expect(designer.structuredQueriesToggle).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    await expect(designer.structuredQueries).toContainText(
      unmapped.count === 1
        ? "1 class has no table mapping."
        : `${unmapped.count} classes have no table mapping.`,
    );
    // The finding names its classes, each a link to it.
    await expect(
      designer.structuredQueries.getByRole("button", {
        name: unmapped.labels[0],
        exact: true,
      }),
    ).toBeVisible();
  });

  test("the Query console runs SPARQL on the draft and shows the rows", async ({
    page,
    ontologyDesignerPage: designer,
  }) => {
    const { namespaceId, proposalId } = requireDesignerEnv();
    await designer.goto(namespaceId, proposalId);
    const revision = await designer.revision();
    const panel = await designer.runSampleQuery();

    // "14 rows, 95 ms, revision 6": how many rows, and the revision queried.
    const summary = panel.getByText(/^\d+ rows?, \d+ ms, revision \d+/);
    await expect(summary).toBeVisible({ timeout: 30_000 });
    const [, rows, queried] =
      /^(\d+) rows?, \d+ ms, revision (\d+)/.exec(await summary.innerText()) ??
      [];
    expect(Number(queried)).toBe(revision);
    expect(Number(rows)).toBeGreaterThan(0);

    const table = panel.getByRole("table");
    await expect(
      table.getByRole("columnheader", { name: "class", exact: true }),
    ).toBeVisible();
    await expect(
      table.getByRole("columnheader", { name: "label", exact: true }),
    ).toBeVisible();
    await expect(
      table.getByRole("row").filter({ has: page.getByRole("cell") }),
    ).toHaveCount(Number(rows));
  });
});
