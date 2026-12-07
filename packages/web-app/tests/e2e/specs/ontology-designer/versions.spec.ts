// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { test, expect } from "../../fixtures/test";
import { zipEntryNames } from "../../fixtures/zip-entries";
import {
  readE2EEnv,
  readDesignerNamespaceId,
  requireDesignerNamespaceId,
  MISSING_ENV_REASON,
  MISSING_DESIGNER_NAMESPACE_REASON,
} from "../../fixtures/env";

/** A time in the Cloudscape absolute format, "November 19, 2026, 20:35 (UTC-5:00)". */
const CLOUDSCAPE_TIME = String.raw`\w+ \d{1,2}, \d{4}, \d{2}:\d{2} \(UTC[+-]\d{1,2}:\d{2}\)`;

/** "Proposal 4c9d71fc…": how a version's source names a proposal, shortened. */
function proposalLabel(id: string): string {
  return id.length > 8 ? `Proposal ${id.slice(0, 8)}…` : `Proposal ${id}`;
}

/**
 * The Ontology page's Versions tab and the pages of its versions, for the
 * designer namespace (E2E_DESIGNER_NAMESPACE_ID), which has a deployed
 * version. Read-only: nothing is deployed or rolled back; a version's
 * snapshot is downloaded.
 */
test.describe("ontology-designer: versions", () => {
  test.skip(!readE2EEnv(), MISSING_ENV_REASON);
  test.skip(!readDesignerNamespaceId(), MISSING_DESIGNER_NAMESPACE_REASON);
  test.setTimeout(60_000);

  test("the Versions tab names Active and Latest, and gives each version one status", async ({
    ontologyPage,
  }) => {
    await ontologyPage.goto(requireDesignerNamespaceId());
    const { versions, active, latest } = await ontologyPage.openVersions();
    if (active === null || latest === null) {
      throw new Error("the namespace has no active or no latest version");
    }

    // Once loaded, the table lists the versions the engine did, a row each.
    await expect(ontologyPage.versionsHeading).toHaveText(
      `Versions (${versions.length})`,
    );
    await expect(ontologyPage.versionRows).toHaveCount(versions.length);
    for (const version of versions) {
      await expect(ontologyPage.versionRow(version)).toHaveCount(1);
    }
    // Which version is served, and which one the next version starts from.
    await expect(ontologyPage.versionPointer("Active")).toHaveText(
      `v${active} (served)`,
    );
    await expect(ontologyPage.versionPointer("Latest")).toHaveText(
      `v${latest} (the next version starts from here)`,
    );
    // The served version's row says so in its one status, with Latest too
    // when it is also the newest; no other row is active.
    await expect(ontologyPage.versionStatus(active)).toHaveText(
      active === latest ? "Active, Latest" : "Active",
    );
    await expect(
      ontologyPage.versionsTable.getByText(/^Active(, Latest)?$/),
    ).toHaveCount(1);
  });

  test("the Versions help defines the terms and draws the lifecycle", async ({
    ontologyPage,
  }) => {
    await ontologyPage.goto(requireDesignerNamespaceId());
    await ontologyPage.openVersions();
    const help = await ontologyPage.openHelp(
      "Info about versions",
      "Versions help",
    );
    // Where the focus goes is a unit test's (VersionsTab.test.tsx).
    await expect(
      help.getByRole("heading", { name: "About versions" }),
    ).toBeVisible();
    await expect(
      help.getByText(
        "The newest published version. Every new version starts from it.",
      ),
    ).toBeVisible();
    await expect(
      help.getByRole("group", { name: "Version lifecycle" }),
    ).toBeVisible();
  });

  test("a version's page names its proposal, lists its changes, and Download all (.zip) saves its snapshot", async ({
    page,
    ontologyPage,
  }) => {
    const namespaceId = requireDesignerNamespaceId();
    await ontologyPage.goto(namespaceId);
    const { active } = await ontologyPage.openVersions();
    if (active === null) {
      throw new Error("the namespace has no active ontology version");
    }

    const snapshot = await ontologyPage.openVersionPage(active);
    // The version has an address of its own; its title is the version alone,
    // with when and by whom it was published under it.
    await expect(page).toHaveURL(new RegExp(`/ontology/versions/${active}$`));
    await expect(ontologyPage.versionHeading(active)).toBeVisible();
    const versionPage = ontologyPage.versionPage;
    await expect(
      versionPage.getByText(new RegExp(`^Published ${CLOUDSCAPE_TIME}`)),
    ).toBeVisible();

    // Its summary has its one status and its source, and nothing else.
    await expect(ontologyPage.summaryLabels).toHaveText([
      "Status",
      "Version source",
    ]);
    await expect(ontologyPage.summaryValue("Status")).toHaveText(
      /^Active(, Latest)?$/,
    );
    // Its source is the one proposal it was published from, with a link to
    // that proposal's page.
    const source = ontologyPage.summaryValue("Version source");
    if (snapshot.proposalId) {
      const label = proposalLabel(snapshot.proposalId);
      await expect(source).toHaveText(label);
      await expect(
        source.getByRole("link", { name: label, exact: true }),
      ).toHaveAttribute(
        "href",
        `/namespaces/${namespaceId}/ontology/proposals/${snapshot.proposalId}`,
      );
    } else {
      await expect(source).toHaveText(/^(Existing ontology|Proposal)$/);
    }

    // A row per term of the engine's diff, 20 to a page, under a header that
    // names what they are compared with.
    await expect(
      versionPage.getByRole("heading", { name: /^(Changes from|First)/ }),
    ).toHaveText(
      snapshot.parentVersion === null
        ? `First version: every term is added (${snapshot.changes})`
        : `Changes from v${snapshot.parentVersion} (${snapshot.changes})`,
    );
    await expect(ontologyPage.changeRows).toHaveCount(
      Math.min(snapshot.changes, 20),
    );

    // Every file the manifest lists, and the manifest, in one folder.
    const download = await ontologyPage.downloadAllZip();
    expect(download.suggestedFilename()).toBe(`${namespaceId}-v${active}.zip`);
    const folder = `${namespaceId}-v${active}`;
    expect((await zipEntryNames(await download.path())).sort()).toEqual(
      [...snapshot.files, "manifest.json"].map((f) => `${folder}/${f}`).sort(),
    );
    await expect(
      versionPage.getByText(`Could not download ${folder}.zip`),
    ).toHaveCount(0);
  });

  test("a version's page has its own help, from the Info links of its summary and its deployments", async ({
    ontologyPage,
  }) => {
    await ontologyPage.goto(requireDesignerNamespaceId());
    const { active } = await ontologyPage.openVersions();
    if (active === null) {
      throw new Error("the namespace has no active ontology version");
    }
    await ontologyPage.openVersionPage(active);

    const help = await ontologyPage.openHelp(
      "Info about the version summary",
      "Version page help",
    );
    // Where the focus goes is a unit test's (VersionDetailPage.test.tsx).
    await expect(
      help.getByRole("heading", { name: "About the version page" }),
    ).toBeVisible();

    await ontologyPage.openVersionTab("Deployment");
    await ontologyPage.openHelp("Info about deployments", "Version page help");
    await expect(
      help.getByRole("heading", { name: "Deployment steps" }),
    ).toBeVisible();
    await expect(help.getByText("Update search index")).toBeVisible();
  });

  test("a version's change counts open its Changes tab, and each tab of its page has its own address", async ({
    page,
    ontologyPage,
  }) => {
    await ontologyPage.goto(requireDesignerNamespaceId());
    // The first published version of a history lists every term as added,
    // so at least one version counts a change.
    const { changed } = await ontologyPage.openVersions();
    const version = changed[0];
    if (version === undefined) {
      throw new Error("no published version of the namespace counts a change");
    }
    const tabUrl = (tab: string) =>
      new RegExp(`/ontology/versions/${version}\\?tab=${tab}$`);

    await ontologyPage.changesLink(version).click();
    await expect(page).toHaveURL(tabUrl("changes"));
    await expect(ontologyPage.versionHeading(version)).toBeVisible();
    await expect(ontologyPage.selectedVersionTab).toHaveText("Changes");

    // A tab chosen is in the address, so a reload opens it again.
    await ontologyPage.openVersionTab("Deployment");
    await expect(page).toHaveURL(tabUrl("deployment"));
    await page.reload();
    await expect(ontologyPage.versionHeading(version)).toBeVisible();
    await expect(ontologyPage.selectedVersionTab).toHaveText("Deployment");

    await ontologyPage.openVersionTab("Changes");
    await expect(page).toHaveURL(tabUrl("changes"));

    // The tabs added nothing to the history: Back returns to the Versions tab.
    await page.goBack();
    await expect(page).toHaveURL(/\/ontology\?tab=versions$/);
    await expect(ontologyPage.versionsHeading).toBeVisible();
  });
});
