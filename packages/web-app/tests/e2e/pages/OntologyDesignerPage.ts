// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  expect,
  type Locator,
  type Page,
  type Response,
} from "@playwright/test";
import { objectField } from "@utils/object-field";
import { splitSqlIdentPath } from "@pages/ontology/induce/grounding";
import type { RenamedTerm } from "../fixtures/designer-api";
import { isGet, listOf } from "../fixtures/responses";

/** A class of the draft graph, as GET .../studio/graph lists it. */
export interface DesignerClass {
  iri: string;
  label: string;
  editable: boolean;
}

/** What the specs read of a term, as GET .../studio/term returns it. */
export interface DesignerTerm {
  iri: string;
  label: string;
  /** The language of the label shown; a rename replaces the label in it. */
  lang: string | null;
  mappings: number;
  /** The tables its mappings read, named as the Inspector names them. */
  tables: string[];
}

/** The classes GET .../studio/checks finds no table mapping for. */
export interface UnmappedClasses {
  count: number;
  labels: string[];
}

/** What GET .../studio/checks answered, and what the Checks tab should write for it. */
export interface ChecksAnswer {
  unmapped: UnmappedClasses;
  /** The Structured queries section's title, with its counts by severity. */
  structuredTitle: string;
  /** The line under the tab's heading that counts the lines of every section by severity. */
  summary: string;
}

export type DesignerTab = "Inspector" | "Checks" | "Query" | "History";

/** The toolbar's side panel button, named for what it does next. */
export type SidePanelButton = "Hide side panel" | "Show side panel";

/**
 * The title of the Checks tab's Structured queries section: its counts by
 * severity, such as "Structured queries (1 warning, 2 info)", or no counts
 * when it has nothing to report.
 */
const STRUCTURED_QUERIES =
  /^Structured queries(?: \(\d+ (?:errors?|warnings?|info)(?:, \d+ (?:errors?|warnings?|info))*\))?$/;

/**
 * Page Object for the Ontology designer
 * (/namespaces/:id/ontology/proposals/:proposalId/designer): the header's
 * toolbar, the class graph, and the side panel beside it with the Inspector
 * and the Checks, Query and History tabs. It reads the graph, a term and the
 * checks from the responses the page fetched, so a spec knows the draft's
 * classes without naming them.
 *
 * A rename is tracked before it is saved; the fixture's teardown puts back a
 * label the spec did not restore (see restoreLabels).
 */
export class OntologyDesignerPage {
  private readonly renamed: RenamedTerm[] = [];
  private namespaceId = "";
  private proposalId = "";

  constructor(private readonly page: Page) {}

  /** Open the designer on a proposal's draft; resolves the classes it draws. */
  async goto(
    namespaceId: string,
    proposalId: string,
  ): Promise<DesignerClass[]> {
    this.namespaceId = namespaceId;
    this.proposalId = proposalId;
    const reads = this.loadReads();
    await this.page.goto(designerPath(namespaceId, proposalId));
    return this.loaded(reads);
  }

  /** Open the proposal page of a draft open in the designer; resolves its title. */
  async gotoProposal(namespaceId: string, proposalId: string): Promise<string> {
    this.namespaceId = namespaceId;
    this.proposalId = proposalId;
    await this.page.goto(
      `/namespaces/${namespaceId}/ontology/proposals/${proposalId}`,
    );
    // Shown only while the designer owns the draft: Continue then opens it
    // as it is, where Open would start a draft.
    await expect(
      this.page.getByText("Editing in Ontology designer", { exact: true }),
    ).toBeVisible({ timeout: 30_000 });
    return this.title.innerText();
  }

  /** On the proposal page, open the header's Actions menu; resolves its items. */
  async proposalActions(): Promise<Locator> {
    await this.page
      .getByRole("main")
      .getByRole("button", { name: "Actions", exact: true })
      .click();
    const menu = this.page.getByRole("menu");
    await expect(menu).toBeVisible();
    return menu.getByRole("menuitem");
  }

  /**
   * From the proposal page, continue in the designer; resolves the classes it
   * draws. The page can offer it twice, in its header and in the notice that
   * the designer is editing the proposal: either opens the designer.
   */
  async continueInDesigner(): Promise<DesignerClass[]> {
    const reads = this.loadReads();
    await this.page
      .getByRole("button", { name: "Continue in Ontology designer" })
      .first()
      .click();
    await expect
      .poll(() => new URL(this.page.url()).pathname)
      .toBe(designerPath(this.namespaceId, this.proposalId));
    return this.loaded(reads);
  }

  /**
   * The reads the designer draws its first view from: the graph, and the
   * active version, whose answer can still add a notice above the graph
   * (after a rollback) once the graph shows.
   */
  private loadReads(): LoadReads {
    return {
      graph: this.page.waitForResponse(isGet(/\/studio\/graph$/)),
      activeVersion: this.page.waitForResponse(isActiveVersionRead),
    };
  }

  private async loaded({
    graph,
    activeVersion,
  }: LoadReads): Promise<DesignerClass[]> {
    await expect(this.revisionLine).toBeVisible({ timeout: 30_000 });
    // So a spec measures the page with the notice it will keep.
    await (await activeVersion).finished();
    return classesOf(await (await graph).json());
  }

  /** The page title, which names the proposal (its label and the start of its id). */
  get title(): Locator {
    return this.page.getByRole("main").getByRole("heading", { level: 1 });
  }

  /** The line under the title, e.g. "Revision 7, built on v5, 14 classes". */
  get revisionLine(): Locator {
    return this.page.getByText(/^Revision \d+, built on /);
  }

  /** The header's icon buttons: Undo, Redo, Full screen and Hide side panel. */
  get toolbar(): Locator {
    return this.page.getByRole("toolbar", { name: "Designer actions" });
  }

  get fullScreenButton(): Locator {
    return this.toolbar.getByRole("button", {
      name: "Full screen",
      exact: true,
    });
  }

  get exitFullScreenButton(): Locator {
    return this.toolbar.getByRole("button", {
      name: "Exit full screen",
      exact: true,
    });
  }

  /** Hide or show the side panel with the toolbar's button. */
  async toggleSidePanel(name: SidePanelButton): Promise<void> {
    await this.toolbar.getByRole("button", { name, exact: true }).click();
  }

  /** Whether the browser shows the page full screen, as Full screen asks it to. */
  inBrowserFullScreen(): Promise<boolean> {
    return this.page.evaluate(
      () => document.fullscreenElement === document.documentElement,
    );
  }

  /**
   * Leave the browser's full screen, as the browser does on Escape. A
   * headless browser does not pass a scripted Escape to its own full screen,
   * so the key itself is a check in a headed browser.
   */
  async leaveBrowserFullScreen(): Promise<void> {
    await this.page.evaluate(() => document.exitFullscreen());
  }

  /** The console's button that opens its side navigation, in the breadcrumbs bar. */
  get navigationToggle(): Locator {
    return this.page.getByRole("button", { name: "Open side navigation" });
  }

  /** The graph's canvas (React Flow's own test id). */
  get canvas(): Locator {
    return this.page.getByTestId("rf__wrapper");
  }

  /** The revision on screen. */
  async revision(): Promise<number> {
    const match = /^Revision (\d+),/.exec(await this.revisionLine.innerText());
    if (!match) throw new Error("the designer shows no revision");
    return Number(match[1]);
  }

  async expectRevision(revision: number): Promise<void> {
    await expect(this.revisionLine).toHaveText(
      new RegExp(`^Revision ${revision}, built on `),
      { timeout: 30_000 },
    );
  }

  /** A class of the graph, by IRI (React Flow's own test id). */
  graphNode(iri: string): Locator {
    return this.page.getByTestId(`rf__node-${iri}`);
  }

  /**
   * Select a class with a click on the graph; resolves the term the Inspector
   * read for it. The layout keeps labels readable, which can leave classes
   * outside the pane, so the graph is fitted to the pane first.
   */
  async selectClass(cls: DesignerClass): Promise<DesignerTerm> {
    const term = this.page.waitForResponse(
      (r) =>
        isGet(/\/studio\/term$/)(r) &&
        new URL(r.url()).searchParams.get("iri") === cls.iri,
    );
    await this.page.getByRole("button", { name: "Fit View" }).click();
    await this.graphNode(cls.iri).click();
    return termOf(await (await term).json());
  }

  get inspector(): Locator {
    return this.page.getByRole("tabpanel", { name: "Inspector" });
  }

  /** The Inspector's title for a class: its label, then the Class badge. */
  inspectorTitle(label: string): Locator {
    return this.inspector.getByRole("heading", {
      level: 2,
      name: `${label} Class`,
      exact: true,
    });
  }

  get labelInput(): Locator {
    return this.inspector.getByRole("textbox", { name: "Label", exact: true });
  }

  /**
   * The toggle of an Inspector section, by its title without the count it
   * may carry ("Mappings" finds "Mappings (2)").
   */
  inspectorSection(title: string): Locator {
    return this.inspector.getByRole("button", {
      name: new RegExp(`^${escapeRegExp(title)}( \\(\\d+\\))?$`),
    });
  }

  /** Open an Inspector section unless it is open: a closed one hides its content. */
  async expandSection(title: string): Promise<void> {
    const toggle = this.inspectorSection(title);
    if ((await toggle.getAttribute("aria-expanded")) !== "true") {
      await toggle.click();
    }
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
  }

  /**
   * The Inspector shows `label` in its Details: in the Label box where the
   * term can change, or as text where it is read only (a platform viewer).
   */
  async expectLabel(label: string): Promise<void> {
    const details = this.inspector.getByRole("group", {
      name: "Details",
      exact: true,
    });
    const box = details.getByRole("textbox", { name: "Label", exact: true });
    const text = details.getByRole("definition").filter({ hasText: label });
    await expect(box.or(text).first()).toBeVisible();
    if (await box.isVisible()) await expect(box).toHaveValue(label);
  }

  /** Rename the term shown in the Inspector; resolves the revision the rename made. */
  async rename(term: DesignerTerm, label: string): Promise<number> {
    const revision = (await this.revision()) + 1;
    // Before the save: the teardown restores the label even when the spec
    // fails after the save landed.
    this.renamed.push({
      namespaceId: this.namespaceId,
      proposalId: this.proposalId,
      iri: term.iri,
      label: term.label,
      lang: term.lang,
      revision,
    });
    await this.labelInput.fill(label);
    await this.inspector.getByRole("button", { name: "Save changes" }).click();
    await this.expectRevision(revision);
    return revision;
  }

  /** Undo the newest change; resolves the revision the undo made. */
  async undo(): Promise<number> {
    const revision = (await this.revision()) + 1;
    await this.page.getByRole("button", { name: "Undo", exact: true }).click();
    await this.expectRevision(revision);
    return revision;
  }

  /** The labels this page object changed, for the fixture's teardown. */
  renamedTerms(): RenamedTerm[] {
    return [...this.renamed];
  }

  /** Show a tab beside the graph; resolves its panel. */
  async openTab(name: DesignerTab): Promise<Locator> {
    await this.page.getByRole("tab", { name, exact: true }).click();
    const panel = this.page.getByRole("tabpanel", { name, exact: true });
    await expect(panel).toBeVisible();
    return panel;
  }

  /** One revision in the History tab. */
  historyEntry(revision: number): Locator {
    return this.page.getByTestId(`history-${revision}`);
  }

  /**
   * Show every History entry: by default the tab lists the changes in effect
   * only, without undo and redo entries and the changes they took back.
   */
  async showAllHistoryEntries(): Promise<void> {
    const all = this.page
      .getByRole("tabpanel", { name: "History", exact: true })
      .getByRole("button", { name: "All entries", exact: true });
    await all.click();
    await expect(all).toHaveAttribute("aria-pressed", "true");
  }

  /** Open the Checks tab; resolves what its checks answered and what the tab should write for that. */
  async openChecks(): Promise<ChecksAnswer> {
    const checks = this.page.waitForResponse(isGet(/\/studio\/checks$/));
    await this.openTab("Checks");
    return checksAnswer(await (await checks).json());
  }

  /** The Checks tab's Structured queries section, whose title counts its findings by severity. */
  get structuredQueries(): Locator {
    return this.page.getByRole("group", { name: STRUCTURED_QUERIES });
  }

  /** The toggle of the Checks tab's Structured queries section. */
  get structuredQueriesToggle(): Locator {
    return this.page.getByRole("button", { name: STRUCTURED_QUERIES });
  }

  /** Run the Query tab's sample query (the draft's classes) on the draft; resolves the tab's panel. */
  async runSampleQuery(): Promise<Locator> {
    const panel = await this.openTab("Query");
    await expect(
      panel.getByRole("button", { name: /What the query reads/ }),
    ).toContainText("This draft");
    await expect(
      panel.getByRole("textbox", { name: "Query text" }),
    ).toHaveValue(/SELECT \?class \?label/);
    await panel.getByRole("button", { name: "Run", exact: true }).click();
    return panel;
  }
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * The designer's address, as designerHref (pages/ontology/ontology-links)
 * writes it. Not imported from there: that module brings Cloudscape's
 * components, whose stylesheets the test runner cannot load.
 */
function designerPath(namespaceId: string, proposalId: string): string {
  return `/namespaces/${encodeURIComponent(namespaceId)}/ontology/proposals/${encodeURIComponent(proposalId)}/designer`;
}

/** The designer's first reads, as the page sends them. */
interface LoadReads {
  graph: Promise<Response>;
  activeVersion: Promise<Response>;
}

/**
 * The designer's read of the active version (GET .../ontology/versions with
 * maxResults=1). The proposal page reads every version, without maxResults,
 * so a late answer of its own is not taken for this one.
 */
function isActiveVersionRead(response: Response): boolean {
  return (
    isGet(/\/ontology\/versions$/)(response) &&
    new URL(response.url()).searchParams.get("maxResults") === "1"
  );
}

function classesOf(graph: unknown): DesignerClass[] {
  return listOf(objectField(graph, "nodes")).flatMap((node) => {
    const iri = objectField(node, "iri");
    const label = objectField(node, "label");
    return typeof iri === "string" && typeof label === "string"
      ? [{ iri, label, editable: objectField(node, "editable") === true }]
      : [];
  });
}

/**
 * A mapping's table as the Inspector names it (the designer's sqlName): the
 * last segment, unquoted, so a quoted "q1.results" stays whole.
 */
function tableName(table: string): string {
  return splitSqlIdentPath(table).pop() ?? table;
}

function termOf(term: unknown): DesignerTerm {
  const iri = objectField(term, "iri");
  const label = objectField(term, "label");
  if (typeof iri !== "string" || typeof label !== "string") {
    throw new Error("the term the Inspector read has no IRI or label");
  }
  const shown = listOf(objectField(term, "labels")).find(
    (l) => objectField(l, "value") === label,
  );
  const lang = objectField(shown, "lang");
  const mappings = listOf(objectField(term, "mappings"));
  return {
    iri,
    label,
    lang: typeof lang === "string" ? lang : null,
    mappings: mappings.length,
    tables: mappings.flatMap((m) => {
      const table = objectField(m, "table");
      return typeof table === "string" ? [tableName(table)] : [];
    }),
  };
}

type Severity = "error" | "warning" | "info";
type SeverityCounts = Record<Severity, number>;
const SEVERITIES: Severity[] = ["error", "warning", "info"];

/** The structural findings, by severity, as the answer counts them. */
function instantLines(instant: unknown): SeverityCounts {
  const counts = objectField(instant, "counts");
  const count = (severity: Severity) => {
    const n = objectField(counts, severity);
    return typeof n === "number" ? n : 0;
  };
  return {
    error: count("error"),
    warning: count("warning"),
    info: count("info"),
  };
}

/**
 * The structured-query section's lines, by severity: one for each kind of
 * term it lists, one when the draft maps no table, and one when the version
 * the draft was built on could not be read.
 */
function structuredLines(structured: unknown): SeverityCounts {
  const listed = (key: string) => {
    const n = objectField(objectField(structured, key), "count");
    return typeof n === "number" && n > 0;
  };
  const warnings = [
    "removedMappedClasses",
    "removedMappedProperties",
    "unmappedProperties",
    "multiTableClasses",
  ].filter(listed).length;
  return {
    error: 0,
    warning:
      warnings +
      (objectField(structured, "mapsNoTable") === true ? 1 : 0) +
      (objectField(structured, "error") ? 1 : 0),
    info: ["unmappedClasses", "labelDiffers"].filter(listed).length,
  };
}

/**
 * The data sections' lines, by severity: the missing tables, the missing
 * columns and the metrics that would break are an error line each, and a
 * section that could not be checked is a warning.
 */
function dataLines(data: unknown): SeverityCounts {
  const tables = objectField(data, "tables");
  const metrics = objectField(data, "metrics");
  const missing = ["missing", "missingColumns"].filter(
    (key) => listOf(objectField(tables, key)).length > 0,
  ).length;
  const breaking =
    listOf(objectField(metrics, "breaking")).length > 0 ||
    objectField(metrics, "hidden") === true
      ? 1
      : 0;
  return {
    error:
      (objectField(tables, "error") ? 0 : missing) +
      (objectField(metrics, "error") ? 0 : breaking),
    warning: [tables, metrics].filter((s) => objectField(s, "error")).length,
    info: 0,
  };
}

/**
 * The rules section's lines: a warning for each kind of rule it lists, or one
 * for the section when the rules could not be checked.
 */
function rulesLines(rules: unknown): SeverityCounts {
  const listed = ["removed", "renamed", "datatypes"].filter((key) => {
    const n = objectField(objectField(rules, key), "count");
    return typeof n === "number" && n > 0;
  }).length;
  return {
    error: 0,
    warning: objectField(rules, "error") ? 1 : listed,
    info: 0,
  };
}

/** A count as the tab writes it in English: "1 error", "2 warnings", "3 info". */
function countText(severity: Severity, n: number): string {
  return severity === "info"
    ? `${n} info`
    : `${n} ${severity}${n === 1 ? "" : "s"}`;
}

function checksAnswer(checks: unknown): ChecksAnswer {
  const structured = structuredLines(objectField(checks, "structured"));
  const sections = [
    instantLines(objectField(checks, "instant")),
    structured,
    dataLines(objectField(checks, "data")),
    rulesLines(objectField(checks, "rules")),
  ];
  const held = SEVERITIES.filter((s) => structured[s] > 0).map((s) =>
    countText(s, structured[s]),
  );
  return {
    unmapped: unmappedOf(checks),
    structuredTitle: held.length
      ? `Structured queries (${held.join(", ")})`
      : "Structured queries",
    summary: SEVERITIES.map((s) =>
      countText(
        s,
        sections.reduce((n, section) => n + section[s], 0),
      ),
    ).join(", "),
  };
}

function unmappedOf(checks: unknown): UnmappedClasses {
  const group = objectField(
    objectField(checks, "structured"),
    "unmappedClasses",
  );
  const count = objectField(group, "count");
  return {
    count: typeof count === "number" ? count : 0,
    labels: listOf(objectField(group, "terms")).flatMap((t) => {
      const label = objectField(t, "label");
      return typeof label === "string" ? [label] : [];
    }),
  };
}
