// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  expect,
  type Download,
  type Locator,
  type Page,
} from "@playwright/test";
import { objectField } from "@utils/object-field";
import { isGet, listOf } from "../fixtures/responses";

/** The namespace's versions, as every page of GET /namespaces/:id/ontology/versions lists them. */
export interface ListedVersions {
  versions: number[];
  active: number | null;
  /**
   * Latest: the newest published version above the reset floor, which the
   * next version starts from (the engine's head version), or null.
   */
  latest: number | null;
  /**
   * The published versions whose change summary counts a change: their
   * counts in the table link to the Changes tab of their page.
   */
  changed: number[];
}

/** One version's snapshot, as GET /namespaces/:id/ontology/versions/:version returns it. */
export interface VersionSnapshot {
  /** The file paths its manifest lists. */
  files: string[];
  /** The terms its diff lists: one row each in its page's change table. */
  changes: number;
  /** The proposal it was published from, or null when no proposal is named. */
  proposalId: string | null;
  /** The version its changes are compared with, or null for a first version. */
  parentVersion: number | null;
}

/** The tabs of a version's page. */
export type VersionTab = "Changes" | "Deployment";

/**
 * Page Object for a namespace's Ontology page (/namespaces/:id/ontology,
 * titled Induction), for its Versions tab and the page of a version that the
 * Versions tab links to. Opening a tab or a page resolves what it fetched, so a spec checks the page against the engine's
 * own answer.
 */
export class OntologyPage {
  constructor(private readonly page: Page) {}

  /** Open the page; `tab` goes into its address as `?tab=<tab>`. */
  async goto(namespaceId: string, tab?: string): Promise<void> {
    await this.page.goto(
      `/namespaces/${namespaceId}/ontology${tab === undefined ? "" : `?tab=${tab}`}`,
    );
    await expect(
      this.page.getByRole("heading", { name: "Induction", level: 1 }),
    ).toBeVisible({ timeout: 30_000 });
  }

  private async openTab(name: string): Promise<void> {
    await this.page.getByRole("tab", { name, exact: true }).click();
    await expect(
      this.page.getByRole("tabpanel", { name, exact: true }),
    ).toBeVisible();
  }

  /**
   * Open the Versions tab; resolves the versions the engine listed, the
   * active one and those whose changes the table links to.
   */
  async openVersions(): Promise<ListedVersions> {
    const versions = new Set<number>();
    const published = new Set<number>();
    const changed = new Set<number>();
    // The tab reads every page in turn; the last one has no nextToken.
    const last = this.page.waitForResponse(async (response) => {
      if (!isGet(/\/ontology\/versions$/)(response)) return false;
      const page: unknown = await response.json();
      for (const v of listOf(objectField(page, "versions"))) {
        const version = numberOf(objectField(v, "version"));
        if (version === null) continue;
        versions.add(version);
        if (objectField(v, "status") !== "PUBLISHED") continue;
        published.add(version);
        if (countsChange(objectField(v, "diffSummary"))) changed.add(version);
      }
      return typeof objectField(page, "nextToken") !== "string";
    });
    await this.openTab("Versions");
    const body: unknown = await (await last).json();
    const active = numberOf(objectField(body, "activeVersion"));
    // Versions at or below the reset floor belong to a deleted ontology.
    const floor = numberOf(objectField(body, "resetAfterVersion")) ?? 0;
    const heads = [...published].filter((v) => v > floor);
    const latest = heads.length > 0 ? Math.max(...heads) : null;
    return { versions: [...versions], active, latest, changed: [...changed] };
  }

  /**
   * The value of the Active or Latest pointer above the table, such as "v4
   * (served)".
   */
  versionPointer(label: "Active" | "Latest"): Locator {
    return this.page
      .getByRole("tabpanel", { name: "Versions", exact: true })
      .locator("dt", { hasText: new RegExp(`^${label}$`) })
      .locator("xpath=following-sibling::dd[1]");
  }

  get versionsTable(): Locator {
    return this.page.getByRole("table", { name: "Versions" });
  }

  /** The table's title and count: "Versions (5)", and "Versions (0)" while it loads. */
  get versionsHeading(): Locator {
    return this.page.getByRole("heading", { name: /^Versions \(\d+\)$/ });
  }

  /**
   * The table's rows of versions: not its header row, nor the one row of its
   * loading or empty state.
   */
  get versionRows(): Locator {
    return this.versionsTable.getByRole("row").filter({
      has: this.page.getByRole("rowheader", { name: /^v\d+( |$)/ }),
    });
  }

  /** The row of a version: its row header reads "v5". */
  versionRow(version: number): Locator {
    return this.versionRows.filter({
      has: this.page.getByRole("rowheader", {
        name: new RegExp(`^v${version}( |$)`),
      }),
    });
  }

  /** The Status cell of a version's row, such as "Active, Latest". */
  versionStatus(version: number): Locator {
    return this.versionRow(version).getByRole("cell").first();
  }

  /**
   * The link of a version's change counts in the table, such as "From v4:
   * classes 3 added, 1 removed", which opens the Changes tab of its page.
   */
  changesLink(version: number): Locator {
    return this.versionRow(version).getByRole("link", {
      name: /^(From v\d+: |First version$)/,
    });
  }

  /**
   * Open a version's page from its link in the table; resolves to the
   * snapshot the page fetched.
   */
  async openVersionPage(version: number): Promise<VersionSnapshot> {
    const fetched = this.page.waitForResponse(
      isGet(new RegExp(`/ontology/versions/${version}$`)),
    );
    await this.versionRow(version)
      .getByRole("link", { name: `v${version}`, exact: true })
      .click();
    await expect(this.versionHeading(version)).toBeVisible();
    const body: unknown = await (await fetched).json();
    const files = objectField(objectField(body, "manifest"), "files");
    const diff = objectField(body, "diff");
    const changes = ["classes", "objectProperties", "datatypeProperties"]
      .flatMap((kind) =>
        ["added", "removed", "changed"].map(
          (change) =>
            listOf(objectField(objectField(diff, kind), change)).length,
        ),
      )
      .reduce((a, b) => a + b, 0);
    const row = objectField(body, "version");
    const proposalId = objectField(row, "sourceProposalId");
    return {
      files: files && typeof files === "object" ? Object.keys(files) : [],
      changes,
      proposalId:
        objectField(row, "source") === "PROPOSAL" &&
        typeof proposalId === "string"
          ? proposalId
          : null,
      parentVersion: numberOf(objectField(row, "parentVersion")),
    };
  }

  /** A version's page: the app's main content once its link is followed. */
  get versionPage(): Locator {
    return this.page.getByRole("main");
  }

  /** The title of a version's page: "v5" alone; its status is in its summary. */
  versionHeading(version: number): Locator {
    return this.page.getByRole("heading", {
      level: 1,
      name: new RegExp(`^v${version}$`),
    });
  }

  /**
   * The value of a field of a version's summary, by its label. Use a label
   * only the summary has, such as Version source: the Deployment tab shows
   * fields too, Status among them.
   */
  summaryValue(label: string): Locator {
    return this.versionPage
      .locator("dt", { hasText: new RegExp(`^${label}$`) })
      .locator("xpath=following-sibling::dd[1]");
  }

  /**
   * The labels of a version's summary, in order, while its Changes tab is
   * shown: the Deployment tab adds labels of its own.
   */
  get summaryLabels(): Locator {
    return this.versionPage.locator("dt");
  }

  /**
   * Open the help of the page shown from an Info link, such as "Info about
   * versions"; resolves to the help drawer, named `drawer`.
   */
  async openHelp(infoLink: string, drawer: string): Promise<Locator> {
    await this.page.getByRole("button", { name: infoLink }).click();
    // The app layout shows a drawer as an aside named by its drawerName.
    const help = this.page.getByRole("complementary", { name: drawer });
    await expect(help).toBeVisible();
    return help;
  }

  /** The tab of a version's page that is shown. */
  get selectedVersionTab(): Locator {
    return this.versionPage.getByRole("tab", { selected: true });
  }

  /** Show a tab of a version's page. */
  async openVersionTab(name: VersionTab): Promise<void> {
    await this.versionPage.getByRole("tab", { name, exact: true }).click();
    await expect(this.selectedVersionTab).toHaveText(name);
  }

  /** The rows of the change table on a version's page, on its current page. */
  get changeRows(): Locator {
    return this.versionPage
      .getByRole("table", { name: /^Changes/ })
      .getByRole("row")
      .filter({ has: this.page.getByRole("rowheader") });
  }

  /** Download all (.zip) on a version's page; resolves once the browser has the file. */
  async downloadAllZip(): Promise<Download> {
    const download = this.page.waitForEvent("download");
    await this.versionPage
      .getByRole("button", { name: "Download all (.zip)" })
      .click();
    return download;
  }
}

function numberOf(value: unknown): number | null {
  return typeof value === "number" ? value : null;
}

/**
 * Whether a version's diffSummary, as the list returns it, counts a class or
 * property added, removed or changed: the table links only such counts.
 */
function countsChange(summary: unknown): boolean {
  return ["classes", "objectProperties", "datatypeProperties"].some((kind) =>
    ["added", "removed", "changed"].some((change) => {
      const count = numberOf(objectField(objectField(summary, kind), change));
      return count !== null && count !== 0;
    }),
  );
}
