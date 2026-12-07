// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { test, expect } from "../../fixtures/test";
import { readE2EEnv, MISSING_ENV_REASON } from "../../fixtures/env";
import {
  MISSING_RULES_ENV_REASON,
  minTotalTurtle,
  readRulesFixtures,
} from "../../fixtures/rules-files";
import { RulesPage } from "../../pages/RulesPage";

/**
 * Rules UAT Test 18 on the fixture namespace that has no published ontology:
 * the notice, the unavailable actions with their reasons, and authoring still
 * working. Resets that namespace's rules first.
 */
const fx = readRulesFixtures();

test.describe("rules UAT: namespace with no ontology", () => {
  test.skip(!readE2EEnv(), MISSING_ENV_REASON);
  test.skip(!fx, MISSING_RULES_ENV_REASON);
  test.setTimeout(120_000);

  test("no ontology: notice, Infer/Validate unavailable with reasons, a 0-rule Publish allowed, authoring still works", async ({
    page,
  }) => {
    const rules = new RulesPage(page, fx!.noOntologyNs);
    await rules.goto();
    await rules.deleteAllRules();
    await page.reload();
    await rules.expectLoaded();

    const banner = rules.alert("rules-no-ontology-banner");
    await expect(banner).toBeVisible();
    await expect(banner).toContainText("No ontology published yet");
    await expect(banner).toContainText(
      "You can author and import rules now, but they won't be enforced",
    );

    await expect(rules.inferButton).toBeDisabled();
    expect(await rules.hintFor(rules.inferButton)).toBe(
      "Unavailable until this namespace has a published ontology — there is no schema to infer rules from. Import rules from a file, or author them directly, instead.",
    );
    await expect(rules.validateButton).toBeDisabled();
    expect(await rules.hintFor(rules.validateButton)).toBe(
      "Unavailable until this namespace has a published ontology — there is no data graph to validate rules against.",
    );
    // With nothing to compile, publishing (to clear applied rules) still works.
    await expect(rules.publishButton).toBeEnabled();
    expect(await rules.hintFor(rules.publishButton)).toBe(
      "No rule is Active, so publishing removes every rule currently applied to this namespace. You'll be asked to confirm.",
    );

    // Authoring still works.
    const name = "UAT no-ontology rule";
    await rules.createShaclRule(
      name,
      minTotalTurtle(
        {
          ...fx!,
          ordersClass: "https://uat.example/noont#Order",
          totalProp: "https://uat.example/noont#total",
        },
        "UatNoOntology",
        0,
      ),
    );
    await rules.expectLoaded();
    await rules.expectRow(name, "Active", "Manual");
    // Now there is something to compile, so Publish needs an ontology.
    await expect(rules.publishButton).toBeDisabled();
    expect(await rules.hintFor(rules.publishButton)).toBe(
      "Can't publish — this namespace has no published ontology to compile rules against. Publish an ontology first.",
    );
    await expect(banner).toBeVisible();
  });
});
