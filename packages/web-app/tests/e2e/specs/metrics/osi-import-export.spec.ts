// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { test, expect } from "../../fixtures/test";
import { readE2EEnv, MISSING_ENV_REASON } from "../../fixtures/env";
import { readFile } from "node:fs/promises";

/**
 * OSI export control + import modal wiring. With no metrics the OSI 1.0 export format is unavailable,
 * so this creates a fresh namespace and asserts that — exercising
 * the list/control wiring without backend metric data. Deeper import validation
 * needs an approved source fixture.
 */
test.describe("metrics: OSI import/export", () => {
  test.skip(!readE2EEnv(), MISSING_ENV_REASON);
  test.setTimeout(120_000);

  test("export control reflects metric availability", async ({
    namespacesPage,
    metricsPage,
    uniqueName,
    page,
  }) => {
    const nsName = uniqueName("ns-osi");

    await namespacesPage.gotoList();
    await namespacesPage.create(nsName);
    await namespacesPage.openDetails(nsName);
    const namespaceId = namespacesPage.currentNamespaceId();

    await metricsPage.gotoList(namespaceId);
    await expect(page.getByRole("main")).not.toContainText(/governed/i);

    // A new namespace has no metrics, so Export offers no OSI 1.0 format (U2).
    const dialog = await metricsPage.openExport();
    await expect(
      dialog.getByRole("radio", { name: /^OSI 1\.0 \(YAML\)/ }),
    ).toBeDisabled();
    await expect(
      dialog.getByRole("radio", { name: /^All metric definitions \(JSON\)/ }),
    ).toBeChecked();
    await expect(
      dialog.getByText(
        "SQL metrics are exported in Ossie 0.2 format and graph metrics in COA-native format. You get one file for each kind this namespace holds.",
      ),
    ).toBeVisible();

    // Namespace teardown is handled by the fixture.
  });
});

const NAMESPACE_ID = process.env.E2E_METRIC_NAMESPACE_ID;

test.describe("metrics: selected OSI export", () => {
  test.skip(!readE2EEnv(), MISSING_ENV_REASON);
  test.skip(
    !NAMESPACE_ID,
    "E2E_METRIC_NAMESPACE_ID not set (a namespace with an APPROVED database source)",
  );
  test.setTimeout(180_000);
  const created: string[] = [];

  test.afterEach(async ({ metricsPage }) => {
    for (const name of created.splice(0).reverse())
      await metricsPage.delete(NAMESPACE_ID ?? "", name);
  });

  test("downloads both selected metrics and leaves the other metric out", async ({
    page,
    metricsPage,
  }, testInfo) => {
    const namespaceId = NAMESPACE_ID ?? "";
    const stamp = `${Date.now()}_${testInfo.workerIndex}`;
    const names = [0, 1, 2].map((i) => `e2e_export_${stamp}_${i}`);
    for (const name of names) {
      await metricsPage.gotoList(namespaceId);
      await metricsPage.create(name, {
        description: "Selected metric export check",
        expression: "SELECT COUNT(*) FROM orders",
      });
      created.push(name);
    }
    await metricsPage.gotoList(namespaceId);
    for (const name of names.slice(0, 2))
      await metricsPage.rowByName(name).getByRole("checkbox").check();
    const dialog = await metricsPage.openExport();
    await expect(
      dialog.getByRole("radio", { name: /export 2 selected metrics/i }),
    ).toBeChecked();
    const downloaded = page.waitForEvent("download");
    await dialog.getByRole("button", { name: "Export", exact: true }).click();
    const download = await downloaded;
    const path = await download.path();
    expect(path).not.toBeNull();
    const content = await readFile(path ?? "", "utf8");
    for (const name of names.slice(0, 2)) expect(content).toContain(name);
    expect(content).not.toContain(names[2]);
  });
});
