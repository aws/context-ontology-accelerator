// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { test, expect } from "@playwright/test";
import { readE2EEnv, MISSING_ENV_REASON } from "../../fixtures/env";
import {
  MISSING_RULES_ENV_REASON,
  minTotalTurtle,
  readAnalystEnv,
  readRulesFixtures,
} from "../../fixtures/rules-files";
import { LoginPage } from "../../pages/LoginPage";
import { NamespacesPage } from "../../pages/NamespacesPage";
import { RulesPage } from "../../pages/RulesPage";

/**
 * Rules UAT Test 17 (steps 1 and 3): who can manage rules.
 *
 * Runs in the `rules-analyst` project (trace and video off) because it types
 * the analyst's password into the sign-in form. Each test uses its own browser
 * context; the steward test reuses the stored steward session.
 */
const fx = readRulesFixtures();
const analyst = readAnalystEnv();
const STEWARD_STATE = "tests/e2e/.auth/user.json";

test.describe("rules UAT: who can manage rules", () => {
  test.skip(!readE2EEnv(), MISSING_ENV_REASON);
  test.skip(!fx, MISSING_RULES_ENV_REASON);
  test.setTimeout(180_000);

  test("analyst: the Rules page shows access denied and no rule data; changes are refused", async ({
    browser,
  }) => {
    test.skip(!analyst, "E2E_ANALYST_USERNAME / E2E_ANALYST_PASSWORD not set");
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await new LoginPage(page).login(analyst!.username, analyst!.password);
      const rules = new RulesPage(page, fx!.structuredNs);
      await page.goto(rules.path);
      await expect(
        page.getByRole("heading", { name: "Rules", level: 1 }),
      ).toBeVisible({ timeout: 30_000 });

      const denied = rules.alertOfType("Error").filter({
        hasText: /not authorized|access denied|forbidden|permission/i,
      });
      await expect(denied.first()).toBeVisible({ timeout: 30_000 });
      test.info().annotations.push({
        type: "observed",
        description: (await denied.first().innerText()).trim(),
      });
      await expect(
        rules.rows.filter({ has: page.getByRole("button") }),
      ).toHaveCount(0);

      // The page says so once, shows no "no ontology" claim, and offers no
      // action: Add, Import, Infer, Validate and Publish are all disabled.
      await expect(page.getByTestId("rules-access-denied")).toBeVisible();
      await expect(page.getByTestId("rules-no-ontology-banner")).toHaveCount(0);
      await expect(page.getByText("Rules (0)")).toHaveCount(0);
      await expect(rules.addRuleButton).toBeDisabled();
      await expect(rules.importButton).toBeDisabled();
      await expect(rules.inferButton).toBeDisabled();
      await expect(rules.validateButton).toBeDisabled();
      await expect(rules.publishButton).toBeDisabled();
      // The table is not left spinning.
      await expect(
        page.locator('[data-testid="rules-table"] [role="progressbar"]'),
      ).toHaveCount(0);
    } finally {
      await context.close();
    }
  });

  test("archived namespace: a read-only notice, every rule change unavailable, and the API refuses writes", async ({
    browser,
  }) => {
    const context = await browser.newContext({ storageState: STEWARD_STATE });
    const page = await context.newPage();
    try {
      const rules = new RulesPage(page, fx!.archiveNs);
      await page.goto("/namespaces");
      const name = await rules.namespaceName();
      const { json } = await rules.api<{ namespace?: { status?: string } }>(
        "GET",
        `/namespaces/${fx!.archiveNs}`,
      );
      const namespaces = new NamespacesPage(page);
      if (json?.namespace?.status !== "ARCHIVED") {
        await namespaces.gotoList();
        await namespaces.archive(name);
      }
      await rules.goto();
      await expect(page.getByTestId("rules-archived")).toBeVisible({
        timeout: 30_000,
      });
      for (const button of [
        rules.addRuleButton,
        rules.importButton,
        rules.inferButton,
        rules.validateButton,
        rules.publishButton,
      ]) {
        await expect(button).toBeDisabled();
      }
      // Disabled with a reason: the control still takes keyboard focus.
      await rules.publishButton.focus();
      await expect(rules.publishButton).toBeFocused();
      const before = (await rules.listRules()).length;
      const res = await rules.api(
        "POST",
        `/namespaces/${fx!.archiveNs}/rules`,
        {
          name: "UAT archived rule",
          kind: "value",
          turtle: minTotalTurtle(fx!, "UatArchived", 0),
        },
      );
      test.info().annotations.push({
        type: "observed",
        description: `create on archived: ${res.status}`,
      });
      expect([403, 409, 422]).toContain(res.status);
      expect((await rules.listRules()).length).toBe(before);
    } finally {
      await context.close();
    }
  });
});
