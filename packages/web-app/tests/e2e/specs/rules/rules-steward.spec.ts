// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { existsSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { Locator, Page, TestInfo } from "@playwright/test";
import { test, expect } from "../../fixtures/test";
import { readE2EEnv, MISSING_ENV_REASON } from "../../fixtures/env";
import {
  CSV_RULES,
  LARGE_RULE,
  MIXED_CROSS_RULE,
  MIXED_VALUE_RULE,
  MISSING_RULES_ENV_REASON,
  generateUatFiles,
  minTotalTurtle,
  readRulesFixtures,
  serviceTurtle,
  unrunnablePatternTurtle,
  unsafePatternTurtle,
  type UatFileName,
} from "../../fixtures/rules-files";
import {
  DEEP_REASONING_QUERY,
  REFERENCE_QUERY,
  RULES_CACHE_WAIT_MS,
  failRequests,
  findEnglish,
  forceInferJob,
  rulesUiEnglishStrings,
  visibleUiText,
} from "../../fixtures/rules-uat";
import { RulesPage, type ApiRule } from "../../pages/RulesPage";
import { PlaygroundPage } from "../../pages/PlaygroundPage";
import { LanguageMenu } from "../../pages/LanguageMenu";

/**
 * Rules UAT, browser steps, steward user, on the structured fixture namespace.
 * Tests run in file order and build on each other's rule state (import →
 * review → publish → query), so the first test saves the namespace's rules
 * and clears them, and the last test puts the saved rules back and publishes
 * them. Forced states use page.route. Known limits assert the documented
 * behaviour.
 */

const fx = readRulesFixtures();
const files = fx ? generateUatFiles(fx) : null;

const GEN_RULE = "UAT order total is non-negative";
const NOTE_RULE = "UAT polite handling note";
const SHACL_RULE = "UAT total minimum zero";
const LONG_RULE = "UAT long description rule";
const DRY_RUN_RESULTS = join(tmpdir(), "rules-uat-dry-run.json");
const SAVED_RULES = join(tmpdir(), "rules-uat-saved-rules.json");

const rp = (page: Page) => new RulesPage(page, fx!.structuredNs);
const file = (name: UatFileName) => files![name];

function note(info: TestInfo, type: string, description: string) {
  info.annotations.push({ type, description });
}

async function byName(
  rules: RulesPage,
  name: string,
): Promise<ApiRule | undefined> {
  return (await rules.listRules()).find((r) => r.name === name);
}

/**
 * Ask until the rule-validation step satisfies `ok`: the serve rules cache keeps
 * the previous rules for up to RULES_CACHE_WAIT_MS after a publish.
 */
async function pollDataQualityStep(
  page: Page,
  ok: (step: string) => boolean,
): Promise<string> {
  let step = "";
  await expect
    .poll(
      async () => {
        step = await latestDataQualityStep(
          await askAndOpenTrace(page, REFERENCE_QUERY),
        );
        return ok(step);
      },
      { timeout: RULES_CACHE_WAIT_MS, intervals: [20_000] },
    )
    .toBe(true);
  return step;
}

/** Rule-validation step text from the open Rationale panel of the latest answer. */
async function latestDataQualityStep(pg: PlaygroundPage): Promise<string> {
  const steps = pg.traceSteps();
  await expect(steps.first()).toBeVisible({ timeout: 30_000 });
  return (await steps.last().innerText()).trim();
}

async function askAndOpenTrace(
  page: Page,
  query: string,
): Promise<PlaygroundPage> {
  const pg = new PlaygroundPage(page);
  await pg.gotoForNamespace(fx!.structuredNs);
  await pg.waitForConnected();
  await pg.ask(query);
  await pg.openLatestTrace();
  return pg;
}

interface PublishResult {
  constraintsPublished?: number;
  rulesPublished?: number;
  warnings?: string[];
}

/** Each Active rule of `kind` is in `counted`, or its id is named in a publish warning. */
function expectEveryRuleCountedOrNamed(
  out: PublishResult,
  active: { ruleId: string; kind: string }[],
  kind: string,
  counted: number | undefined,
): void {
  const ofKind = active.filter((r) => r.kind === kind);
  const named = ofKind.filter((r) =>
    (out.warnings ?? []).some((w) => w.includes(r.ruleId)),
  ).length;
  expect(counted ?? -1).toBeGreaterThanOrEqual(ofKind.length - named);
  expect(counted ?? -1).toBeLessThanOrEqual(ofKind.length);
}

test.describe("rules UAT: steward, structured namespace", () => {
  test.skip(!readE2EEnv(), MISSING_ENV_REASON);
  test.skip(!fx, MISSING_RULES_ENV_REASON);
  test.setTimeout(180_000);

  test("setup: start from a namespace with no rules", async ({ page }) => {
    const rules = rp(page);
    await rules.goto();
    // Saved for the last test, which restores them (other scripts share this
    // namespace). A file left by an aborted run is kept: it holds the
    // original rules, not this run's.
    if (!existsSync(SAVED_RULES)) {
      writeFileSync(SAVED_RULES, JSON.stringify(await rules.listRules()));
    }
    await rules.deleteAllRules();
    await rules.clearPersistedJobs();
    expect(await rules.listRules()).toHaveLength(0);
    // Test 1 first run: an empty state that says what rules are, with Add rule and Import.
    await page.reload();
    const empty = page.getByTestId("rules-empty");
    await expect(empty).toBeVisible({ timeout: 30_000 });
    await expect(empty).toContainText(
      "A rule is something your data must follow",
    );
    await expect(page.getByTestId("rules-empty-add")).toBeVisible();
    await expect(page.getByTestId("rules-empty-import")).toBeVisible();
  });

  // ── Test 4 forced states first: they fast-forward the page clock ~30 min. ──

  test("job that never finishes (forced) shows Still working and Check again re-polls", async ({
    page,
  }) => {
    test.setTimeout(300_000);
    const rules = rp(page);
    await page.clock.install();
    const jobId = await forceInferJob(page, {
      status: "IN_PROGRESS",
      processed: 1,
      total: 4,
    });
    await rules.goto();
    await rules.inferButton.click();
    await expect(rules.alert("rules-infer-progress")).toContainText(
      "Inferring rules from the ontology: 1/4. This page will update automatically.",
    );
    const stalled = rules.alert("rules-infer-stalled");
    for (let i = 0; i < 120 && !(await stalled.isVisible()); i++) {
      await page.clock.fastForward(31_000);
      await page.waitForTimeout(150);
    }
    await expect(stalled).toBeVisible();
    await expect(stalled).toContainText("Still working");
    await expect(stalled).not.toContainText(/fail/i);
    await expect(rules.alert("rules-infer-progress")).toHaveCount(0);
    const repoll = page.waitForRequest(
      (r) =>
        r.method() === "GET" && r.url().endsWith(`/rules/infer/jobs/${jobId}`),
    );
    await stalled.getByRole("button", { name: "Check again" }).click();
    await repoll;
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await rules.clearPersistedJobs();
  });

  test("job failure (forced) shows Inference failed with a readable reason; rules unchanged", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const before = await rules.listRules();
    await forceInferJob(page, {
      status: "FAILED",
      error: "Rule inference failed: RuntimeError",
      errors: ["Rule inference failed: RuntimeError"],
    });
    await rules.inferButton.click();
    const failed = rules.alert("rules-infer-failed");
    await expect(failed).toBeVisible({ timeout: 30_000 });
    await expect(failed).toContainText(/Inference failed/i);
    await expect(failed).toContainText("RuntimeError");
    expect((await rules.listRules()).length).toBe(before.length);
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await rules.clearPersistedJobs();
  });

  // ── Test 1 ────────────────────────────────────────────────────────────────

  test("help panel opens with the five plain-language sections and closes back to the table", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.gotoViaNavigation();
    for (const col of [
      "Name",
      "Status",
      "Added by",
      "Description",
      "Actions",
    ]) {
      await expect(
        rules.table.getByRole("columnheader", { name: col }),
      ).toBeVisible();
    }
    for (const b of [
      rules.inferButton,
      rules.importButton,
      rules.validateButton,
      rules.publishButton,
      rules.addRuleButton,
    ]) {
      await expect(b).toBeVisible();
    }
    // The table body is empty until the list renders (rows or the empty state).
    await expect(rules.table.locator("tbody")).toContainText(/\S/);
    const tableBefore = await rules.table.innerText();

    await rules.infoLink().click();
    const panel = rules.helpPanel;
    await expect(panel).toBeVisible();
    await expect(
      panel.getByRole("heading", { name: "Rules", exact: true }),
    ).toBeVisible();
    for (const h of [
      "What is a rule?",
      "Kinds of rules",
      "Ways to add rules",
      "The review lifecycle",
      "Trying a rule before you commit",
    ]) {
      await expect(panel.getByRole("heading", { name: h })).toBeVisible();
    }
    const text = await panel.innerText();
    expect(text).not.toMatch(/SHACL|Turtle/i);
    expect(text).toContain("Value rules look at a single field");
    expect(text).toContain("Cross-field rules compare fields or records");

    await page.getByRole("button", { name: "Close Rules help" }).click();
    await expect(panel).toBeHidden();
    expect(await rules.table.innerText()).toBe(tableBefore);
  });

  // ── Test 2 ────────────────────────────────────────────────────────────────

  test("Describe & generate drafts a rule without saving; Create lists it Active, Manual", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openAddRule();
    await expect(rules.tab("Describe & generate")).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await rules.nameInput.fill(GEN_RULE);
    await rules.classUriInput.fill(fx!.ordersClass);
    await rules.propertyInput.fill(fx!.totalProp);
    await rules.describeInput.fill(
      "an order's total amount must be zero or more",
    );
    const draft = page.waitForResponse(
      (r) => r.url().endsWith("/rules/draft"),
      {
        timeout: 120_000,
      },
    );
    await rules.generateButton.click();
    const res = await draft;
    expect(res.status()).toBe(200);
    const body: { turtle?: string; spec?: unknown } = await res.json();
    expect(body.turtle || body.spec).toBeTruthy();
    if (body.turtle) {
      await expect(rules.tab("Edit the rule (SHACL)")).toHaveAttribute(
        "aria-selected",
        "true",
      );
      await expect(rules.turtleInput).toHaveValue(/sh:/);
    }
    expect(await byName(rules, GEN_RULE)).toBeUndefined();

    await rules.submitButton.click();
    await rules.expectLoaded();
    await rules.expectRow(GEN_RULE, "Active", "Manual");
  });

  test("edge: empty description — Generate is unavailable", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openAddRule();
    await rules.nameInput.fill("UAT empty description");
    await expect(rules.describeInput).toHaveValue("");
    await expect(rules.generateButton).toBeDisabled();
    await rules.cancelForm();
  });

  test("edge: description with no checkable logic is recorded as a note only", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openAddRule();
    await rules.nameInput.fill(NOTE_RULE);
    await rules.classUriInput.fill(fx!.ordersClass);
    await rules.describeInput.fill("orders should be handled politely");
    await rules.generateButton.click();
    await expect(rules.draftWarnings.first()).toContainText(
      "recorded as a note only (not checked against your data)",
      { timeout: 120_000 },
    );
    await rules.submitButton.click();
    await rules.expectLoaded();
    await expect(rules.row(NOTE_RULE)).toHaveCount(1);
  });

  test("edge: no target class — a notice asks which record type the rule applies to", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openAddRule();
    await rules.nameInput.fill("UAT no target class");
    await rules.describeInput.fill(
      "the status must be one of pending, completed or cancelled",
    );
    await rules.generateButton.click();
    await expect(
      rules.draftWarnings.filter({
        hasText: "Pick which record type this rule applies to",
      }),
    ).toBeVisible({ timeout: 120_000 });
    await rules.cancelForm();
    expect(await byName(rules, "UAT no target class")).toBeUndefined();
  });

  test("edge: Cancel returns to the Rules page and saves nothing", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const before = (await rules.listRules()).length;
    await rules.openAddRule();
    await rules.nameInput.fill("UAT cancelled draft");
    await rules.classUriInput.fill(fx!.ordersClass);
    await rules.describeInput.fill("an order must have an order id");
    await rules.cancelForm();
    await rules.expectLoaded();
    await expect(rules.row("UAT cancelled draft")).toHaveCount(0);
    expect((await rules.listRules()).length).toBe(before);
  });

  // ── Test 3 ────────────────────────────────────────────────────────────────

  test("Edit the rule (SHACL) is the only SHACL surface; a valid rule is created Active, Manual", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    expect(await visibleUiText(page.getByRole("main"))).not.toMatch(
      /SHACL|Turtle/,
    );
    await rules.openAddRule();
    const describePanel = page.getByRole("tabpanel");
    expect(await describePanel.innerText()).not.toMatch(/SHACL|Turtle/);
    await rules.nameInput.fill(SHACL_RULE);
    await rules.tab("Edit the rule (SHACL)").click();
    await expect(page.getByRole("tabpanel")).toContainText("SHACL (Turtle)");
    await rules.turtleInput.fill(minTotalTurtle(fx!, "UatTotalMinZero", 0));
    await rules.submitButton.click();
    await rules.expectLoaded();
    await rules.expectRow(SHACL_RULE, "Active", "Manual");
  });

  const refusedRules: Array<[string, string, () => string, RegExp]> = [
    [
      "Invalid Turtle is refused with a readable parse error",
      "UAT invalid turtle",
      () => "this is not turtle",
      /Turtle|syntax|parse/i,
    ],
    [
      "Federated SPARQL (SERVICE) is refused",
      "UAT federated",
      () => serviceTurtle(fx!),
      /SERVICE|federat|read-only/i,
    ],
    [
      "A pattern the regex engine cannot run (backreference) is refused with the reason",
      "UAT unrunnable pattern",
      () => unrunnablePatternTurtle(fx!),
      /backreferences are not supported/i,
    ],
  ];

  test("edge: a nested-quantifier pattern is accepted (matching runs in linear time)", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const name = "UAT nested quantifier pattern";
    await rules.createShaclRule(name, unsafePatternTurtle(fx!));
    await rules.expectLoaded();
    await rules.expectRow(name, "Active", "Manual");
    await rules.rowAction(name, "Delete").click();
    await expect(rules.row(name)).toHaveCount(0);
  });
  for (const [title, name, turtle, reason] of refusedRules) {
    test(`edge: ${title}; no rule is created`, async ({ page }) => {
      const rules = rp(page);
      await rules.goto();
      await rules.createShaclRule(name, turtle());
      await expect(rules.formError).toBeVisible({ timeout: 30_000 });
      await expect(rules.formError).toContainText(reason);
      note(test.info(), "observed", (await rules.formError.innerText()).trim());
      await expect(
        page.getByRole("heading", { name: "Add rule", level: 1 }),
      ).toBeVisible();
      expect(await byName(rules, name)).toBeUndefined();
    });
  }

  test("known limit: a large rule (8–64 KB) is blocked at the API firewall with HTTP 403", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const body = readFileSync(file("large-rule.ttl"), "utf8");
    expect(Buffer.byteLength(body)).toBeGreaterThan(8 * 1024);
    expect(Buffer.byteLength(body)).toBeLessThan(64 * 1024);
    const created = page.waitForResponse(
      (r) => r.request().method() === "POST" && /\/rules$/.test(r.url()),
    );
    await rules.createShaclRule(LARGE_RULE, body);
    const res = await created;
    note(
      test.info(),
      "known issue",
      `POST /rules with a ${Buffer.byteLength(body)}-byte rule → HTTP ${res.status()}`,
    );
    expect(res.status()).toBe(403);
    await expect(rules.formError).toBeVisible();
    expect(await byName(rules, LARGE_RULE)).toBeUndefined();
  });

  // ── Test 4 ────────────────────────────────────────────────────────────────

  test("Infer from ontology: progress, no second job, then Pending review / Inferred rules", async ({
    page,
  }) => {
    test.setTimeout(720_000);
    const rules = rp(page);
    await rules.goto();
    const inferredBefore = (await rules.listRules()).filter(
      (r) => r.source === "llm_inferred",
    ).length;
    let starts = 0;
    page.on("request", (r) => {
      if (r.method() === "POST" && r.url().endsWith("/rules/infer")) starts++;
    });
    await rules.inferButton.click();
    const progress = rules.alert("rules-infer-progress");
    const complete = rules.alert("rules-infer-complete");
    await expect(progress.or(complete)).toBeVisible({ timeout: 30_000 });
    if (await progress.isVisible()) {
      await expect(progress).toContainText(
        /Inferring rules from the ontology(: \d+\/\d+\.| — this can take a moment\.) This page will update automatically\./,
      );
      note(test.info(), "observed", (await progress.innerText()).trim());
      // Second click while running: the control is unavailable.
      await expect(rules.inferButton).toBeDisabled();
      await rules.inferButton.click({ force: true }).catch(() => undefined);
    }
    await expect(complete.or(rules.alert("rules-infer-failed"))).toBeVisible({
      timeout: 600_000,
    });
    await expect(complete).toBeVisible();
    const msg = (await complete.innerText()).trim();
    note(test.info(), "observed", msg);
    expect(starts).toBe(1);
    const m = msg.match(
      /Inference complete — (\d+) rule\(s\) added\. Review the pending rules below\./,
    );
    expect(m, msg).not.toBeNull();
    const n = Number(m![1]);
    await rules.dismiss("rules-infer-complete");
    const inferred = (await rules.listRules()).filter(
      (r) => r.source === "llm_inferred",
    );
    expect(inferred.length - inferredBefore).toBe(n);
    for (const r of inferred)
      await rules.expectRow(r.name, "Pending review", "Inferred");
  });

  test("navigate away during Infer and return: the job's progress or result is shown again (the nothing-new message)", async ({
    page,
  }) => {
    test.setTimeout(720_000);
    const rules = rp(page);
    const jobLog: string[] = [];
    page.on("response", async (r) => {
      if (/\/rules\/infer(\/jobs\/[^/]+)?$/.test(r.url())) {
        jobLog.push(
          `${new Date().toISOString()} ${r.request().method()} ${r.url().split("/rules/")[1]} → ${r.status()} ${(await r.text().catch(() => "")).slice(0, 200)}`,
        );
      }
    });
    await rules.goto();
    // Leave only once the page is tracking the job (its first status poll).
    const firstPoll = page.waitForResponse(
      (r) => /\/rules\/infer\/jobs\/[^/]+$/.test(r.url()),
      {
        timeout: 60_000,
      },
    );
    await rules.inferButton.click();
    const progress = rules.alert("rules-infer-progress");
    const complete = rules.alert("rules-infer-complete");
    await expect(progress.or(complete)).toBeVisible({ timeout: 30_000 });
    await firstPoll;
    jobLog.push(
      `stored before leaving: ${JSON.stringify(await page.evaluate((ns) => sessionStorage.getItem(`coa.rules.inferJob.${ns}`), fx!.structuredNs))}`,
    );
    jobLog.push(
      `before leaving: ${(await progress.or(complete).first().innerText()).trim()}`,
    );
    const nav = page.getByRole("navigation", { name: "Side navigation" });
    await nav.getByRole("link", { name: "Metrics", exact: true }).click();
    await expect(page).toHaveURL(/\/metrics/);
    await nav.getByRole("link", { name: "Rules", exact: true }).click();
    await rules.expectLoaded();
    const stored = await page.evaluate(
      (ns) =>
        Object.fromEntries(
          Object.keys(sessionStorage)
            .filter((k) => k.endsWith(ns))
            .map((k) => [k, sessionStorage.getItem(k)]),
        ),
      fx!.structuredNs,
    );
    try {
      await expect(progress.or(complete)).toBeVisible({ timeout: 30_000 });
    } finally {
      jobLog.push(`sessionStorage on return: ${JSON.stringify(stored)}`);
      await page.screenshot({
        path: test.info().outputPath("c9-after-return.png"),
        fullPage: true,
      });
      await test.info().attach("infer-requests.txt", {
        body: jobLog.join("\n"),
        contentType: "text/plain",
      });
    }
    await expect(complete).toBeVisible({ timeout: 600_000 });
    const msg = (await complete.innerText()).trim();
    note(test.info(), "observed", msg);
    if (msg.includes("no new rules were added")) {
      // Nothing inferred → explanation + pointer to authoring/importing.
      expect(msg).toContain("Inference complete — no new rules were added.");
      expect(
        msg.replace("Inference complete — no new rules were added.", ""),
      ).toMatch(/import|author|add/i);
    } else {
      note(
        test.info(),
        "info",
        "the second inference added rules, so the nothing-inferred message was not produced in this run",
      );
      expect(msg).toMatch(/Inference complete — \d+ rule\(s\) added\./);
    }
    await rules.dismiss("rules-infer-complete");
  });

  // ── Test 5 ────────────────────────────────────────────────────────────────

  test("import mixed.ttl (drag and drop) splits into value + cross-field, pending review", async ({
    page,
  }) => {
    const rules = rp(page);
    // The Infer test left suggestions; one checks the same status values as the
    // mixed.ttl value rule, so Import would skip that rule as a repeat. Remove
    // the suggestions first so this test imports both rules.
    await rules.goto();
    for (const r of await rules.listRules()) {
      if (r.source === "llm_inferred") {
        await rules.api(
          "DELETE",
          `/namespaces/${fx!.structuredNs}/rules/${r.ruleId}`,
        );
      }
    }
    await rules.goto();
    await rules.openImport();
    await expect(
      rules.importDialog.getByText("Supported formats"),
    ).toBeVisible();
    await rules.dropFile(
      "mixed.ttl",
      readFileSync(file("mixed.ttl")),
      "text/turtle",
    );
    await expect(rules.importDialog.getByText("mixed.ttl")).toBeVisible();
    await rules.importSubmit.click();
    const result = page.getByTestId("rules-import-success");
    await expect(result, "the dialog shows the import result").toBeVisible({
      timeout: 60_000,
    });
    const text = await result.innerText();
    note(test.info(), "observed", text.trim());
    // The suggestions were removed above, so neither rule repeats an existing one.
    expect(text).toContain(
      "Imported 2 rule(s) — review them below before publishing.",
    );
    await page.screenshot({
      path: test.info().outputPath("t5-mixed-result.png"),
    });
    await rules.closeImport("any");
    await expect
      .soft(
        rules.row(MIXED_CROSS_RULE),
        "imported rules appear without a reload",
      )
      .toHaveCount(1, { timeout: 15_000 });
    await page.reload();
    await rules.expectLoaded();
    await rules.expectRow(MIXED_CROSS_RULE, "Pending review", "Imported");
    await rules.expectRow(MIXED_VALUE_RULE, "Pending review", "Imported");
    await expect(rules.cell(MIXED_VALUE_RULE, 3)).toHaveText(
      "Imported value rule from uploaded Turtle.",
    );
    await expect(rules.cell(MIXED_CROSS_RULE, 3)).toHaveText(
      "Imported cross-field rule from uploaded Turtle.",
    );
  });

  test("import rules.csv: one rule per row, pending review", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openImport();
    await rules.chooseFile(file("rules.csv"));
    await rules.importSubmit.click();
    await expect
      .soft(
        page.getByTestId("rules-import-success"),
        "the dialog shows the import result",
      )
      .toContainText("Imported 2 rule(s)", { timeout: 60_000 });
    await page.screenshot({
      path: test.info().outputPath("t5-csv-result.png"),
    });
    await rules.closeImport("any");
    await expect
      .soft(rules.row(CSV_RULES[0]), "imported rules appear without a reload")
      .toHaveCount(1, { timeout: 15_000 });
    await page.reload();
    await rules.expectLoaded();
    for (const n of CSV_RULES)
      await rules.expectRow(n, "Pending review", "Imported");
  });

  const documents: UatFileName[] = ["policy.md", "policy.pdf", "policy.txt"];
  for (const doc of documents) {
    test(`import ${doc}: rules extracted as drafts, pending review`, async ({
      page,
    }) => {
      test.setTimeout(420_000);
      const rules = rp(page);
      await rules.goto();
      const before = new Set((await rules.listRules()).map((r) => r.ruleId));
      await rules.openImport();
      await rules.chooseFile(file(doc));
      let sawProgress = false;
      const progress = page.getByTestId("rules-import-progress");
      const watch = expect(progress)
        .toContainText("Extracting rules from the file", { timeout: 30_000 })
        .then(() => (sawProgress = true))
        .catch(() => undefined);
      const result = await rules.submitImport(360_000);
      await watch;
      const text = (await result.innerText()).trim();
      note(test.info(), "observed", text);
      expect(
        sawProgress,
        "progress shows 'Extracting rules from the file'",
      ).toBe(true);
      await expect(page.getByTestId("rules-import-success")).toBeVisible();
      const n = Number(text.match(/Imported (\d+) rule\(s\)/)?.[1] ?? -1);
      await rules.closeImport();
      const added = (await rules.listRules()).filter(
        (r) => !before.has(r.ruleId),
      );
      expect(added.length).toBe(n);
      if (doc === "policy.md") expect(n).toBeGreaterThan(0);
      else if (n === 0) expect(text).toMatch(/already present were skipped/);
      // Names can repeat: a same-name rule whose content changed is added as a
      // new Pending review rule, so match a pending row rather than a unique one.
      for (const r of added) {
        expect(r.status).toBe("pending_review");
        expect(r.source).toBe("imported");
        await expect(
          rules
            .row(r.name)
            .filter({ hasText: "Pending review" })
            .filter({ hasText: "Imported" })
            .first(),
        ).toBeVisible();
      }
    });
  }

  test("edge: same file again — no duplicates; the result says how many were skipped", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const before = (await rules.listRules()).length;
    await rules.openImport();
    await rules.chooseFile(file("mixed.ttl"));
    const posted = page.waitForResponse(
      (r) =>
        r.request().method() === "POST" && /\/rules\/import$/.test(r.url()),
    );
    await rules.importSubmit.click();
    note(test.info(), "POST /rules/import", await (await posted).text());
    const result = page.getByTestId("rules-import-success");
    await expect
      .soft(result, "the dialog says how many were skipped")
      .toContainText("2 rule(s) already present were skipped (unchanged).", {
        timeout: 60_000,
      });
    await rules.closeImport("any");
    expect((await rules.listRules()).length).toBe(before);
    await expect(rules.row(MIXED_VALUE_RULE)).toHaveCount(1);
  });

  const refusedImports: Array<[string, UatFileName[], RegExp]> = [
    [
      "Malformed Turtle (not-turtle.ttl) fails with a readable reason",
      ["not-turtle.ttl"],
      /parse|Turtle/i,
    ],
    [
      "Unsafe rule in a file (service.ttl, then mixed-bad.ttl) refuses the whole import",
      ["service.ttl", "mixed-bad.ttl"],
      /SERVICE|federat|read-only|invalid/i,
    ],
    [
      "File over 5 MB (big.ttl) is refused as too large",
      ["big.ttl"],
      /too large/i,
    ],
  ];
  for (const [title, names, reason] of refusedImports) {
    test(`edge: ${title}; rule count unchanged`, async ({ page }) => {
      test.setTimeout(300_000);
      const rules = rp(page);
      await rules.goto();
      const before = (await rules.listRules()).map((r) => r.ruleId).sort();
      for (const name of names) {
        await rules.openImport();
        await rules.chooseFile(file(name));
        const result = await rules.submitImport();
        const text = (await result.innerText()).trim();
        note(test.info(), `observed ${name}`, text);
        await expect(page.getByTestId("rules-import-success")).toHaveCount(0);
        expect(text).toMatch(reason);
        await rules.closeImport("Cancel");
      }
      expect((await rules.listRules()).map((r) => r.ruleId).sort()).toEqual(
        before,
      );
    });
  }

  test("edge: unsupported type (notes.docx) is not offered by the file picker", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openImport();
    const accept = (await rules.fileInput.getAttribute("accept")) ?? "";
    note(test.info(), "observed", `accept="${accept}"`);
    expect(accept).not.toBe("");
    expect(accept.split(",").map((s) => s.trim())).not.toContain(".docx");
    expect(accept).not.toMatch(/word|officedocument|\*/);
    await rules.closeImport("Cancel");
  });

  test("Import offers a visible drop area and refuses a .docx with a readable reason", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openImport();
    await expect(page.getByTestId("rules-import-dropzone")).toBeVisible();
    await rules.fileInput.setInputFiles({
      name: "notes.docx",
      mimeType:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      buffer: Buffer.from("PK not a rules file"),
    });
    await rules.importSubmit.click();
    const err = page.getByTestId("rules-import-type-error");
    await expect(err).toBeVisible();
    await expect(err).toContainText(".docx");
    note(test.info(), "observed", (await err.innerText()).trim());
  });

  test("edge: Cancel closes the dialog and imports nothing", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const before = (await rules.listRules()).length;
    let posted = false;
    page.on("request", (r) => {
      if (r.method() === "POST" && /\/rules\/import$/.test(r.url()))
        posted = true;
    });
    await rules.openImport();
    await rules.chooseFile(file("rules.csv"));
    await rules.closeImport("Cancel");
    expect(posted).toBe(false);
    expect((await rules.listRules()).length).toBe(before);
  });

  test("edge: import failure (forced) shows 'Import failed. Please try again.'", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await failRequests(page, /\/rules\/import$/, "POST");
    await rules.openImport();
    await rules.chooseFile(file("rules.csv"));
    await rules.importSubmit.click();
    const err = rules.alertOfType("Error", rules.importDialog);
    await expect(err).toBeVisible({ timeout: 30_000 });
    note(test.info(), "observed", (await err.innerText()).trim());
    await expect(err).toContainText("Import failed. Please try again.");
  });

  // ── Test 8 (while rules are pending) ──────────────────────────────────────

  test("Validate pending against data: every pending rule gets one of four outcomes; nothing changes", async ({
    page,
  }) => {
    test.setTimeout(720_000);
    const rules = rp(page);
    await rules.goto();
    const before = await rules.listRules();
    const pending = before.filter((r) => r.status === "pending_review");
    expect(pending.length).toBeGreaterThan(0);
    await expect(rules.pendingBanner).toContainText(
      `${pending.length} rule(s) pending review`,
    );
    let publishCalled = false;
    let lastJob: {
      status?: string;
      results?: Array<{
        ruleId: string;
        name: string;
        status: string;
        reason?: string;
        sampleSize: number;
      }>;
    } | null = null;
    page.on("request", (r) => {
      if (r.url().endsWith("/rules/publish")) publishCalled = true;
    });
    page.on("response", async (r) => {
      if (/\/rules\/dry-run\/jobs\/[^/]+$/.test(r.url()) && r.ok()) {
        lastJob = await r.json().catch(() => lastJob);
      }
    });
    await expect(rules.validateButton).toBeEnabled();
    await rules.validateButton.click();
    const done = rules.alert("rules-dry-run-complete");
    await expect(done.or(rules.alert("rules-dry-run-failed"))).toBeVisible({
      timeout: 600_000,
    });
    await expect(done).toBeVisible();
    const text = (await done.innerText()).trim();
    note(test.info(), "observed", text);
    // Save the job first so the dependent edge tests never read a stale run.
    writeFileSync(DRY_RUN_RESULTS, JSON.stringify(lastJob ?? {}));

    const count = (re: RegExp) => Number(text.match(re)?.[1] ?? 0);
    const violations = await done.locator("strong").count();
    const conforms = count(
      /(\d+) rule\(s\) found no violations \(validated against a sample — not a full-population guarantee\)/,
    );
    const notEvaluable =
      count(/(\d+) rule\(s\) could not be evaluated/) +
      count(/(\d+) rule\(s\) have no runnable definition yet/);
    const errored = count(/(\d+) rule\(s\) could not be run/);
    expect(violations + conforms + notEvaluable + errored).toBe(pending.length);
    if (violations > 0) {
      expect(text).toMatch(
        /\d+ violation\(s\) in a sample of \d+ instance\(s\)\./,
      );
    }
    const after = await rules.listRules();
    expect(after.map((r) => `${r.ruleId}:${r.status}`).sort()).toEqual(
      before.map((r) => `${r.ruleId}:${r.status}`).sort(),
    );
    expect(publishCalled).toBe(false);
    await test.info().attach("dry-run-job.json", {
      body: JSON.stringify(lastJob, null, 1),
      contentType: "application/json",
    });
  });

  test("edge: a description-only rule from rules.csv is not evaluable — it has no runnable definition yet", async ({
    page,
  }) => {
    test.skip(!existsSync(DRY_RUN_RESULTS), "needs the dry-run result");
    const rules = rp(page);
    await rules.goto();
    const job: {
      results?: Array<{ name: string; status: string; reason?: string }>;
    } = JSON.parse(readFileSync(DRY_RUN_RESULTS, "utf8"));
    const csv = (job.results ?? []).filter((r) => CSV_RULES.includes(r.name));
    note(test.info(), "observed", JSON.stringify(csv));
    expect(csv.length).toBe(CSV_RULES.length);
    for (const r of csv) {
      expect(r.status).toBe("not_evaluable");
      expect(r.reason).toBe("no_definition");
    }
  });

  test("edge: structured namespace — every rule with a definition gets one of the dry-run outcomes, with its sample size", async ({
    page,
  }) => {
    test.skip(!existsSync(DRY_RUN_RESULTS), "needs the dry-run result");
    const rules = rp(page);
    await rules.goto();
    const job: {
      results?: Array<{
        name: string;
        status: string;
        reason?: string;
        sampleSize: number;
      }>;
    } = JSON.parse(readFileSync(DRY_RUN_RESULTS, "utf8"));
    const withShapes = (job.results ?? []).filter(
      (r) => !CSV_RULES.includes(r.name),
    );
    note(
      test.info(),
      "observed",
      withShapes
        .map(
          (r) =>
            `${r.name}=${r.status}${r.reason ? `(${r.reason})` : ""} n=${r.sampleSize}`,
        )
        .join("; "),
    );
    expect(withShapes.length).toBeGreaterThan(0);
    // The dry-run samples instances of each rule's target class; a structured
    // namespace with mapped data is evaluated, one without data is not evaluable.
    for (const r of withShapes) {
      expect(["conforms", "violations", "not_evaluable"]).toContain(r.status);
      if (r.status === "not_evaluable") expect(r.reason ?? "").not.toBe("");
      else expect(r.sampleSize).toBeGreaterThan(0);
    }
  });

  // ── Test 20 (part 1, while rules are pending) ─────────────────────────────

  test("Japanese: help panel, Add rule (to Generate), Import dialog and Validate show no English; rule terms are consistent", async ({
    page,
  }) => {
    test.setTimeout(720_000);
    const rules = rp(page);
    const english = rulesUiEnglishStrings();
    await rules.goto();
    const lang = new LanguageMenu(page);
    await lang.choose("日本語");
    await lang.expectDocumentLang("ja");
    await rules.expectLoaded("ルール");
    const surfaces: Record<string, string> = {};

    surfaces["Rules page"] = await visibleUiText(page.getByRole("main"));
    // Test 1: help panel.
    await rules.infoLink("情報").click();
    const panel = page.getByRole("heading", { name: "ルールとは？" });
    await expect(panel).toBeVisible();
    const drawer = page
      .locator("aside, [role=region], [role=complementary]")
      .filter({ has: panel })
      .last();
    surfaces["Help panel"] = await visibleUiText(drawer);
    await page.getByRole("button", { name: "ルールのヘルプを閉じる" }).click();

    // Test 5: import dialog (open only).
    await page
      .getByRole("button", { name: "ルールをインポート", exact: true })
      .first()
      .click();
    const dialog = page
      .getByRole("dialog")
      .filter({ hasText: "ファイルからルールをインポート" });
    await expect(dialog).toBeVisible();
    surfaces["Import dialog"] = await visibleUiText(dialog);
    await dialog.getByRole("button", { name: "キャンセル" }).click();

    // Test 8: validate pending.
    await rules.validateButton.click();
    const done = rules.alert("rules-dry-run-complete");
    await expect(done).toBeVisible({ timeout: 600_000 });
    surfaces["Validate result"] = await visibleUiText(done);
    await done.getByRole("button", { name: "閉じる" }).click();

    // Test 2: Add rule up to Generate.
    await page
      .getByRole("button", { name: "ルールを追加", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: "ルールを追加", level: 1 }),
    ).toBeVisible();
    await page
      .getByTestId("rules-form-name")
      .locator("input")
      .fill("UAT 日本語");
    await page
      .getByTestId("rules-form-nl-prompt")
      .locator("textarea")
      .fill("注文の合計金額は0以上でなければならない");
    await rules.generateButton.click();
    await expect(rules.generateButton).toBeEnabled({ timeout: 120_000 });
    await page.getByRole("tab").first().click();
    surfaces["Add rule (Describe & generate)"] = await visibleUiText(
      page.getByRole("main"),
    );
    await page.getByRole("tab").nth(1).click();
    surfaces["Add rule (SHACL tab)"] = await visibleUiText(
      page.getByRole("main"),
    );

    const leaks: Record<string, string[]> = {};
    for (const [name, text] of Object.entries(surfaces)) {
      const hits = findEnglish(text, english);
      if (hits.length) leaks[name] = hits;
    }
    note(test.info(), "observed English", JSON.stringify(leaks));
    writeFileSync(
      test.info().outputPath("surfaces.json"),
      JSON.stringify({ surfaces, leaks }, null, 1),
    );
    expect.soft(leaks).toEqual({});
    const all = Object.values(surfaces).join("\n");
    expect.soft(all).toContain("ルール");
    expect.soft(surfaces["Help panel"]).toContain("値ルール");
    expect.soft(surfaces["Help panel"]).toContain("フィールド間ルール");
    // チェック appears as the verb "checked"; the nouns that would compete with ルール are 制約 / 規則.
    expect
      .soft(all, "one word for rule: no 制約 / 規則")
      .not.toMatch(/制約|規則/);
  });

  // ── Test 6 / C5 ───────────────────────────────────────────────────────────

  test("review pending rules: hints, Edit keeps Pending review with the change, Approve → Active, Reject → Disabled", async ({
    page,
  }) => {
    test.setTimeout(300_000);
    const rules = rp(page);
    await rules.goto();
    const pending = (await rules.listRules()).filter(
      (r) => r.status === "pending_review",
    );
    await expect(rules.pendingBanner).toContainText(
      `${pending.length} rule(s) pending review`,
    );
    expect(await rules.hintFor(rules.rowAction(MIXED_VALUE_RULE, "Edit"))).toBe(
      "Review or correct this suggested rule before deciding — opens the editor. Your edits are saved while it stays Pending review.",
    );
    expect(
      await rules.hintFor(rules.rowAction(MIXED_VALUE_RULE, "Approve")),
    ).toBe(
      "Approve this rule — it becomes Active and is included the next time you Publish.",
    );
    expect(
      await rules.hintFor(rules.rowAction(MIXED_VALUE_RULE, "Reject")),
    ).toBe("Reject this rule — it is Disabled and never published.");

    // Edit: tighten the allowed statuses to pending/completed (the documented value rule).
    await rules.openEdit(MIXED_VALUE_RULE);
    await rules.tab("Edit the rule (SHACL)").click();
    await expect(rules.turtleInput).toHaveValue(/"cancelled"/);
    const edited = (await rules.turtleInput.inputValue()).replace(
      /\s*"cancelled"/,
      "",
    );
    await rules.turtleInput.fill(edited);
    await rules.submitButton.click();
    await rules.expectLoaded();
    await rules.expectRow(MIXED_VALUE_RULE, "Pending review");
    await rules.openEdit(MIXED_VALUE_RULE);
    await rules.tab("Edit the rule (SHACL)").click();
    await expect(rules.turtleInput).not.toHaveValue(/"cancelled"/);
    await expect(rules.turtleInput).toHaveValue(/"completed"/);
    await rules.cancelForm();

    await rules.rowAction(MIXED_VALUE_RULE, "Approve").click();
    await rules.expectRow(MIXED_VALUE_RULE, "Active");
    await rules.rowAction(MIXED_CROSS_RULE, "Approve").click();
    await rules.expectRow(MIXED_CROSS_RULE, "Active");
    await rules.rowAction(CSV_RULES[0], "Reject").click();
    await rules.expectRow(CSV_RULES[0], "Disabled");
    await expect(rules.pendingBanner).toContainText(
      `${pending.length - 3} rule(s) pending review`,
    );
    // A rejected rule can be approved again: it becomes Active. Disable it
    // afterwards so the later tests see the same rule state as before.
    await rules.rowAction(CSV_RULES[0], "Approve").click();
    await rules.expectRow(CSV_RULES[0], "Active");
    expect((await byName(rules, CSV_RULES[0]))?.status).toBe("active");
    await rules.rowAction(CSV_RULES[0], "Disable").click();
    await rules.expectRow(CSV_RULES[0], "Disabled");
  });

  test("edit while pending: the edit is kept and the rule stays Pending review", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const desc =
      "UAT C5 edited while pending: an order total should be a sensible amount";
    await rules.openEdit(CSV_RULES[1]);
    await rules.descriptionInput.fill(desc);
    await rules.submitButton.click();
    await rules.expectLoaded();
    await rules.expectRow(CSV_RULES[1], "Pending review");
    await expect(rules.cell(CSV_RULES[1], 3)).toContainText(
      "UAT C5 edited while pending",
    );
    const r = await byName(rules, CSV_RULES[1]);
    expect(r?.status).toBe("pending_review");
    expect(r?.description).toBe(desc);
  });

  // ── Test 7 ────────────────────────────────────────────────────────────────

  test("edit an Active rule: Save keeps it Active with the new definition", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.openEdit(SHACL_RULE);
    await rules.tab("Edit the rule (SHACL)").click();
    const turtle = await rules.turtleInput.inputValue();
    expect(turtle).toMatch(/sh:minInclusive 0\b/);
    await rules.turtleInput.fill(
      turtle.replace(/sh:minInclusive 0\b/, "sh:minInclusive -1"),
    );
    await rules.submitButton.click();
    await rules.expectLoaded();
    await rules.expectRow(SHACL_RULE, "Active");
    await rules.openEdit(SHACL_RULE);
    await rules.tab("Edit the rule (SHACL)").click();
    await expect(rules.turtleInput).toHaveValue(/sh:minInclusive -1\b/);
    await rules.cancelForm();
  });

  test("edit an Active rule then Cancel: unchanged", async ({ page }) => {
    const rules = rp(page);
    await rules.goto();
    const before = await byName(rules, GEN_RULE);
    const cellBefore = await rules.cell(GEN_RULE, 3).innerText();
    await rules.openEdit(GEN_RULE);
    await rules.descriptionInput.fill("UAT this edit is cancelled");
    await rules.cancelForm();
    await expect(rules.cell(GEN_RULE, 3)).toHaveText(cellBefore);
    const after = await byName(rules, GEN_RULE);
    expect(after?.description).toBe(before?.description);
    expect(after?.status).toBe("active");
  });

  test("edit from an out-of-date copy: Save says the rule changed and nothing is overwritten; Reload shows the other change", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const name = "UAT stale edit";
    try {
      await rules.createShaclRule(name, minTotalTurtle(fx!, "UatStaleEdit", 0));
      await rules.expectLoaded();
      await rules.openEdit(name);
      // Someone else saves the rule while this form is open.
      const opened = await byName(rules, name);
      const theirs = await rules.api(
        "PUT",
        `/namespaces/${fx!.structuredNs}/rules/${opened!.ruleId}`,
        {
          description: "UAT changed elsewhere",
          expectedUpdatedAt: opened!.updatedAt,
        },
      );
      expect(theirs.status).toBe(200);
      await rules.descriptionInput.fill("UAT my edit");
      await rules.submitButton.click();
      await expect(page.getByTestId("rules-form-stale").first()).toHaveText(
        "This rule was changed by someone else since you opened it. Reload it to see the latest version.",
      );
      expect((await byName(rules, name))?.description).toBe(
        "UAT changed elsewhere",
      );
      await page.getByTestId("rules-form-reload").first().click();
      await expect(rules.descriptionInput).toHaveValue("UAT changed elsewhere");
      await expect(page.getByTestId("rules-form-stale")).toHaveCount(0);
      await rules.cancelForm();
    } finally {
      const left = await byName(rules, name);
      if (left) {
        await rules.api(
          "DELETE",
          `/namespaces/${fx!.structuredNs}/rules/${left.ruleId}`,
        );
      }
    }
  });

  test("Delete removes an Active rule immediately, with no confirmation step", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await rules.expectRow(NOTE_RULE, "Active");
    await rules.rowAction(NOTE_RULE, "Delete").click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(rules.row(NOTE_RULE)).toHaveCount(0);
    note(test.info(), "recorded", "Delete has no confirmation step");
    expect(await byName(rules, NOTE_RULE)).toBeUndefined();
  });

  test("edge: delete failure (forced) shows 'Couldn't delete this rule. Please try again.' and the rule stays", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const target = await byName(rules, SHACL_RULE);
    await failRequests(page, new RegExp(`/rules/${target!.ruleId}$`), "DELETE");
    await rules.rowAction(SHACL_RULE, "Delete").click();
    const err = rules.alert("rules-delete-error");
    await expect(err).toBeVisible();
    note(test.info(), "observed", (await err.innerText()).trim());
    await expect(rules.row(SHACL_RULE)).toHaveCount(1);
    await expect(err).toContainText(
      "Couldn't delete this rule. Please try again.",
    );
  });

  test("edge: update failure (forced Approve) shows 'Couldn't update this rule. Please try again.' next to the rule", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const target = await byName(rules, CSV_RULES[1]);
    await failRequests(page, new RegExp(`/rules/${target!.ruleId}$`), "PUT");
    await rules.rowAction(CSV_RULES[1], "Approve").click();
    await expect(rules.row(CSV_RULES[1])).toContainText(
      "Couldn't update this rule. Please try again.",
    );
    await rules.expectRow(CSV_RULES[1], "Pending review");
  });

  test("edge: nothing pending — Validate is unavailable with its reason", async ({
    page,
  }) => {
    test.setTimeout(300_000);
    const rules = rp(page);
    await rules.goto();
    // Reject every remaining pending rule (rejected rules are never published).
    // Each row action's accessible name includes the rule name ("Reject <name>").
    const reject = rules.rows.getByRole("button", { name: /^Reject / });
    // Drive the loop from the real pending count, not from what has rendered.
    const pending = async () =>
      (await rules.listRules()).filter((r) => r.status === "pending_review")
        .length;
    for (let i = 0; i < 200 && (await pending()) > 0; i++) {
      await expect(reject.first()).toBeVisible({ timeout: 30_000 });
      const n = await pending();
      // The row just rejected re-renders under the pointer, and its action's
      // hint can cover the next row's Reject; move the pointer off first.
      await page.mouse.move(0, 0);
      await reject.first().click();
      await expect.poll(pending, { timeout: 30_000 }).toBe(n - 1);
    }
    await expect(rules.pendingBanner).toHaveCount(0);
    await expect(rules.validateButton).toBeDisabled();
    expect(await rules.hintFor(rules.validateButton)).toBe(
      "No rules are pending review. Validate against data checks what a pending rule WOULD flag, so there's nothing to run.",
    );
  });

  // ── Test 9 / 10 / 13 ──────────────────────────────────────────────────────

  test("Publish: not applied before, 'Rules published.' after, exactly the Active rules apply, publishing again is a no-op", async ({
    page,
  }) => {
    test.setTimeout(900_000);
    const rules = rp(page);
    // Step 1: before Publish the newly approved rules are not applied.
    const pg = await askAndOpenTrace(page, REFERENCE_QUERY);
    const beforeStep = await latestDataQualityStep(pg);
    note(test.info(), "before publish", beforeStep);
    // On a namespace's first run nothing is published yet; on a rerun the last
    // published set (value rules only, see the cross-field test) still applies. Either
    // way the newly approved cross-field rule must not be applied yet.
    expect(beforeStep).not.toContain(MIXED_CROSS_RULE);
    expect(beforeStep).not.toMatch(/cross-field rule/);

    // Step 2: publish.
    await rules.goto();
    const active = (await rules.listRules()).filter(
      (r) => r.status === "active",
    );
    const value = active.filter((r) => r.kind === "value").length;
    const cross = active.filter((r) => r.kind === "cross_field").length;
    expect(value).toBeGreaterThan(0);
    expect(cross).toBeGreaterThan(0);
    expect(await rules.hintFor(rules.publishButton)).toBe(
      "Apply every Active rule to this namespace. This is what takes effect at query time; pending rules are not applied until approved.",
    );
    const published = page.waitForResponse((r) =>
      r.url().endsWith("/rules/publish"),
    );
    await rules.publishButton.click();
    const res = await published;
    const out: PublishResult = await res.json();
    note(test.info(), "publish", JSON.stringify(out));
    await expect(rules.alert("rules-publish-success")).toHaveText(
      "Rules published.",
    );
    await rules.dismiss("rules-publish-success");
    // Every Active rule is counted, or named in the warnings (a rule whose checks
    // are not run on query results is named and may be left out of the count).
    expectEveryRuleCountedOrNamed(
      out,
      active,
      "value",
      out.constraintsPublished,
    );
    expectEveryRuleCountedOrNamed(
      out,
      active,
      "cross_field",
      out.rulesPublished,
    );

    // Step 3: once the rules cache expires the validation step runs. The
    // reference data has a cancelled order with a non-zero total, so the
    // newly published cross-field rule fires.
    const crossFires = new RegExp(`${MIXED_CROSS_RULE}|cross-field rule`);
    const afterStep = await pollDataQualityStep(page, (text) =>
      crossFires.test(text),
    );
    note(test.info(), "after publish", afterStep);
    expect(afterStep).not.toContain("validation skipped");

    // Step 4: publish again with no changes.
    await rules.goto();
    const again = page.waitForResponse((r) =>
      r.url().endsWith("/rules/publish"),
    );
    await rules.publishButton.click();
    const out2 = await (await again).json();
    await expect(rules.alert("rules-publish-success")).toHaveText(
      "Rules published.",
    );
    expect(out2).toEqual(out);
  });

  test("edge: publish failure (forced) shows 'Couldn't publish rules. Please try again.'", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    await failRequests(page, /\/rules\/publish$/, "POST");
    await rules.publishButton.click();
    const err = rules.alert("rules-publish-error");
    await expect(err).toBeVisible();
    note(test.info(), "observed", (await err.innerText()).trim());
    await expect(err).toContainText(
      "Couldn't publish rules. Please try again.",
    );
  });

  test("Playground: Rule validation reports the rules that ran, plain-language failures, and an explanation", async ({
    page,
  }) => {
    test.setTimeout(480_000);
    const rules = rp(page);
    await rules.goto();
    const active = (await rules.listRules()).filter(
      (r) => r.status === "active",
    );
    const value = active.filter((r) => r.kind === "value").length;
    const cross = active.filter((r) => r.kind === "cross_field").length;
    const pg = await askAndOpenTrace(page, REFERENCE_QUERY);
    const step = await latestDataQualityStep(pg);
    note(test.info(), "observed step", step);
    await page.screenshot({
      path: test.info().outputPath("t10-trace.png"),
      fullPage: true,
    });
    const label = (n: number, w: string) => `${n} ${w}${n === 1 ? "" : "s"}`;
    expect
      .soft(step, "names the rules that ran, with counts")
      .toContain(
        `${label(value, "value rule")} and ${label(cross, "cross-field rule")}`,
      );
    expect
      .soft(step, "failures are plain language, not shape/component ids")
      .not.toMatch(/ConstraintComponent|https?:\/\/|#|Shape\b/);
    if (/rule warning/.test(step)) {
      expect
        .soft(step, "failing rows are still returned")
        .toContain("(rows still returned)");
      const explanation = pg.ruleExplanation();
      await expect.soft(explanation).toBeVisible();
      if (await explanation.isVisible()) {
        const text = (await explanation.innerText()).trim();
        note(test.info(), "explanation", text);
        expect.soft(text).toContain("Why this result was flagged");
      }
    }
  });

  test("Playground multi-part question: the runtime routes it, the page sends no mode, and the trace lists steps", async ({
    page,
  }) => {
    test.setTimeout(600_000);
    let sentBody = "";
    page.on("request", (r) => {
      const body = r.postData() ?? "";
      if (body.includes(DEEP_REASONING_QUERY)) sentBody = body;
    });
    const pg = await askAndOpenTrace(page, DEEP_REASONING_QUERY);
    expect(sentBody).not.toBe("");
    expect(sentBody).not.toContain('"mode"');
    await expect(pg.traceSteps().first()).toBeVisible({ timeout: 30_000 });
    const steps = await pg.traceSteps().allInnerTexts();
    note(
      test.info(),
      "observed steps",
      steps.map((s) => s.replace(/\s+/g, " ")).join(" | "),
    );
    expect(steps.length).toBeGreaterThan(0);
    await page.screenshot({
      path: test.info().outputPath("t13-trace.png"),
      fullPage: true,
    });
  });

  test("Japanese: Playground rule-validation step and explanation show no English", async ({
    page,
  }) => {
    test.setTimeout(480_000);
    const lang = new LanguageMenu(page);
    await rp(page).goto();
    await lang.choose("日本語");
    await lang.expectDocumentLang("ja");
    const pg = new PlaygroundPage(page);
    await pg.gotoForNamespace(fx!.structuredNs, "プレイグラウンド");
    await pg.waitForConnected();
    await pg.ask(REFERENCE_QUERY, "トレースを表示");
    await pg.openLatestTrace("トレースを表示");
    const steps = pg.traceSteps("ルール検証");
    await expect(steps.first()).toBeVisible({ timeout: 30_000 });
    const stepText = (await steps.last().innerText()).trim();
    const ruleNames = (
      await new RulesPage(page, fx!.structuredNs).listRules()
    ).map((r) => r.name);
    let scrubbed = stepText;
    for (const n of ruleNames) scrubbed = scrubbed.split(n).join(" ");
    // Group labels ("orders_status:", "Shape.path:") name data, not UI copy.
    scrubbed = scrubbed.replace(/^\s*[A-Za-z0-9_.]+(?=:)/gm, " ");
    const words = scrubbed.match(/[A-Za-z][A-Za-z-]{2,}/g) ?? [];
    note(test.info(), "observed step", stepText);
    const explanation = pg.ruleExplanation("ルールの説明");
    const surfaces: string[] = [stepText];
    if (await explanation.isVisible()) {
      const head = await visibleUiText(explanation);
      surfaces.push(head);
      expect.soft(head).toContain("この結果がフラグ付けされた理由");
    }
    await page.screenshot({
      path: test.info().outputPath("t20-playground.png"),
      fullPage: true,
    });
    expect.soft(words, "English words in the rule-validation step").toEqual([]);
    expect
      .soft(
        findEnglish(surfaces.join("\n"), [
          "Why this result was flagged",
          "Rule validation",
          "value rule",
          "cross-field rule",
          "rows still returned",
          "all passed",
        ]),
      )
      .toEqual([]);
  });

  // ── Test 16 ───────────────────────────────────────────────────────────────

  test("turning cross-field rules off: after Publish no cross-field rule fires, value rules still do", async ({
    page,
  }) => {
    test.setTimeout(900_000);
    const rules = rp(page);
    await rules.goto();
    const cross = (await rules.listRules()).filter(
      (r) => r.status === "active" && r.kind === "cross_field",
    );
    expect(cross.length).toBeGreaterThan(0);
    for (const r of cross) {
      await rules.rowAction(r.name, "Delete").click();
      await expect(rules.row(r.name)).toHaveCount(0);
    }
    const value = (await rules.listRules()).filter(
      (r) => r.status === "active" && r.kind === "value",
    );
    expect(value.length).toBeGreaterThan(0);
    const published = page.waitForResponse((r) =>
      r.url().endsWith("/rules/publish"),
    );
    await rules.publishButton.click();
    const out: PublishResult = await (await published).json();
    await expect(rules.alert("rules-publish-success")).toHaveText(
      "Rules published.",
    );
    expect(out.rulesPublished).toBe(0);
    expectEveryRuleCountedOrNamed(
      out,
      value,
      "value",
      out.constraintsPublished,
    );

    const step = await pollDataQualityStep(
      page,
      (text) => !/cross-field rule/.test(text),
    );
    note(test.info(), "observed step", step);
    expect(step).not.toContain("validation skipped");
    expect(step).not.toMatch(/cross-field rule/);
    for (const r of cross) expect(step).not.toContain(r.name);
    const valueFires =
      /value rule/.test(step) ||
      value.some((r) => step.includes(r.name)) ||
      /rule warning/.test(step);
    expect(valueFires).toBe(true);
  });

  // ── Test 19 ───────────────────────────────────────────────────────────────

  test("long description: shortened to two lines, full text in a popover on click; every action has a hint", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const long =
      "UAT long description. " +
      "An order's total amount is the sum of its line items after discounts and before tax, and it must never be negative, because a negative total would mean the customer is owed money on an order that was never refunded through the refunds process. ".repeat(
        2,
      );
    expect(long.length).toBeGreaterThan(300);
    await rules.openAddRule();
    await rules.nameInput.fill(LONG_RULE);
    await rules.descriptionInput.fill(long);
    await rules.tab("Edit the rule (SHACL)").click();
    await rules.turtleInput.fill(minTotalTurtle(fx!, "UatLongDescription", 0));
    await rules.submitButton.click();
    await rules.expectLoaded();
    await rules.expectRow(LONG_RULE, "Active", "Manual");
    const url = page.url();

    const cell = rules.cell(LONG_RULE, 3);
    // The shortened description is the popover trigger; its text is clamped.
    const trigger = cell.getByRole("button", {
      name: /^UAT long description\./,
    });
    await expect(trigger).toBeVisible();
    const clamped = await trigger.evaluate((btn) => {
      const el = Array.from(btn.querySelectorAll<HTMLElement>("span")).find(
        (s) => getComputedStyle(s).webkitLineClamp === "2",
      );
      return !!el && el.scrollHeight > el.clientHeight + 1;
    });
    expect
      .soft(clamped, "long description is shortened to two lines in the table")
      .toBe(true);
    // Clicking it opens the full description; the page does not navigate.
    // Saving leaves the pointer where the submit button was, which can now be
    // over a row action whose hint would take the Escape below; move it off.
    await page.mouse.move(0, 0);
    await expect(page.getByRole("tooltip")).toHaveCount(0);
    await trigger.click();
    const full = cell.getByRole("heading", { name: "Description" });
    await expect
      .soft(full, "full description opens in a popover")
      .toBeVisible();
    await expect
      .soft(cell.getByText(long.trim(), { exact: true }).last())
      .toBeVisible();
    await page.keyboard.press("Escape");
    await expect.soft(full).toBeHidden();
    expect.soft(page.url()).toBe(url);
    await page.screenshot({
      path: test.info().outputPath("t19-description.png"),
      fullPage: true,
    });

    // Hints: actions on an Active rule, and the Source value.
    expect
      .soft(await rules.hintFor(rules.rowAction(LONG_RULE, "Edit")))
      .toBe("Edit this rule's definition.");
    expect
      .soft(await rules.hintFor(rules.rowAction(LONG_RULE, "Delete")))
      .toBe("Delete this rule permanently.");
    // Source is a plain label (Manual / Imported / Inferred / Database); the help
    // panel explains where rules come from, so the badge itself has no hint.
    await expect.soft(rules.cell(LONG_RULE, 2)).toHaveText("Manual");
  });

  // ── C14: keyboard only ────────────────────────────────────────────────────

  /** Focus a control and activate it with the keyboard; it must show focus. */
  async function pressWithKeyboard(control: Locator, key = "Enter") {
    await control.focus();
    await expect(control).toBeFocused();
    expect(
      await control.evaluate((el) => el.matches(":focus-visible")),
      "focused control shows a visible focus indicator",
    ).toBe(true);
    await control.press(key);
  }

  test("keyboard only: author a SHACL rule (Test 3), then review an imported one (Test 6)", async ({
    page,
  }) => {
    test.setTimeout(300_000);
    const rules = rp(page);
    await rules.goto();

    // Test 3 by keyboard: Add rule → SHACL tab → name and definition → Create.
    const name = "UAT keyboard rule";
    await pressWithKeyboard(rules.addRuleButton);
    await expect(
      page.getByRole("heading", { name: "Add rule", level: 1 }),
    ).toBeVisible();
    const shaclTab = page.getByRole("tab", { name: "Edit the rule (SHACL)" });
    await pressWithKeyboard(shaclTab);
    await expect(shaclTab).toHaveAttribute("aria-selected", "true");
    await rules.nameInput.focus();
    await page.keyboard.type(name);
    await rules.turtleInput.focus();
    await page.keyboard.insertText(minTotalTurtle(fx!, "UatKeyboardRule", 0));
    await pressWithKeyboard(rules.submitButton);
    await rules.expectLoaded();
    await rules.expectRow(name, "Active", "Manual");

    // Test 6 by keyboard: import one rule, then Approve it and Disable it.
    const imported = "UatKeyboardImported";
    const path = join(tmpdir(), `rules-uat-keyboard-${Date.now()}.ttl`);
    writeFileSync(path, minTotalTurtle(fx!, imported, 1));
    await pressWithKeyboard(rules.importButton);
    await expect(rules.importDialog).toBeVisible();
    await rules.fileInput.setInputFiles(path);
    await pressWithKeyboard(rules.importSubmit);
    await expect(
      rules.importDialog.getByText(/review them below before publishing/),
    ).toBeVisible({ timeout: 240_000 });
    await page.keyboard.press("Escape");
    await expect(rules.importDialog).toBeHidden();
    const pending = (await rules.listRules()).find(
      (r) => r.status === "pending_review" && r.name.includes(imported),
    );
    expect(pending, "the import created a pending rule").toBeDefined();
    await page.reload();
    await rules.expectLoaded();
    await pressWithKeyboard(rules.rowAction(pending!.name, "Approve"));
    await rules.expectRow(pending!.name, "Active");
    await pressWithKeyboard(rules.rowAction(pending!.name, "Disable"));
    await rules.expectRow(pending!.name, "Disabled");
    // A Disabled rule can be approved again, as the Disable hint says.
    expect(await rules.hintFor(rules.rowAction(pending!.name, "Approve"))).toBe(
      "Approve this rule again — it becomes Active and is included the next time you Publish.",
    );
    await pressWithKeyboard(rules.rowAction(pending!.name, "Approve"));
    await rules.expectRow(pending!.name, "Active");
    await pressWithKeyboard(rules.rowAction(pending!.name, "Disable"));
    await rules.expectRow(pending!.name, "Disabled");

    // Row actions on Active rules work by keyboard too.
    await pressWithKeyboard(rules.rowAction(name, "Delete"));
    await expect(rules.row(name)).toHaveCount(0);
  });

  // ── Test 16: Disable, then Test 9 edge: nothing Active (cleans up) ───────

  test("Disable on an Active rule makes it Disabled; it stops applying from the next Publish", async ({
    page,
  }) => {
    const rules = rp(page);
    await rules.goto();
    const name = "UAT disable me";
    const publishedValueRules = async () => {
      const res = await rules.api<{ constraintsPublished: number }>(
        "POST",
        `/namespaces/${fx!.structuredNs}/rules/publish`,
        {},
      );
      expect(res.status).toBe(200);
      return res.json?.constraintsPublished ?? -1;
    };
    try {
      await rules.createShaclRule(name, minTotalTurtle(fx!, "UatDisableMe", 0));
      await rules.expectLoaded();
      await rules.expectRow(name, "Active", "Manual");
      const applied = await publishedValueRules();
      const disable = rules.rowAction(name, "Disable");
      expect(await rules.hintFor(disable)).toBe(
        "Disable this rule — it stops being applied the next time you Publish. The rule is kept, so you can approve it again later.",
      );
      await disable.click();
      await rules.expectRow(name, "Disabled");
      await expect(rules.rowAction(name, "Disable")).toHaveCount(0);
      // The next publish applies one value rule fewer: this one.
      expect(await publishedValueRules()).toBe(applied - 1);
    } finally {
      const left = (await rules.listRules()).find((r) => r.name === name);
      if (left) {
        await rules.api(
          "DELETE",
          `/namespaces/${fx!.structuredNs}/rules/${left.ruleId}`,
        );
      }
    }
  });

  test("edge: nothing Active — Publish asks to confirm, then removes every applied rule", async ({
    page,
  }) => {
    test.setTimeout(300_000);
    const rules = rp(page);
    await rules.goto();
    for (const r of (await rules.listRules()).filter(
      (x) => x.status === "active",
    )) {
      await rules.rowAction(r.name, "Delete").click();
      await expect(rules.row(r.name)).toHaveCount(0);
    }
    await expect(rules.publishButton).toBeEnabled();
    expect(await rules.hintFor(rules.publishButton)).toBe(
      "No rule is Active, so publishing removes every rule currently applied to this namespace. You'll be asked to confirm.",
    );
    await rules.publishButton.click();
    const modal = page.getByTestId("rules-publish-clear-modal");
    await expect(modal).toBeVisible();
    await expect(modal).toContainText("removes every rule currently applied");
    await modal.getByRole("button", { name: "Cancel" }).click();
    await expect(modal).toBeHidden();

    await rules.publishButton.click();
    const published = page.waitForResponse(
      (r) =>
        r.request().method() === "POST" && /\/rules\/publish$/.test(r.url()),
    );
    await page.getByTestId("rules-publish-clear-confirm").click();
    const res = await published;
    expect(res.status()).toBe(200);
    expect(await res.json()).toMatchObject({
      constraintsPublished: 0,
      rulesPublished: 0,
    });
    await expect(rules.alert("rules-publish-success")).toContainText(
      "Rules published.",
    );
  });

  test("teardown: the rules saved at setup are restored and published", async ({
    page,
  }) => {
    test.setTimeout(300_000);
    test.skip(!existsSync(SAVED_RULES), "setup saved no rules");
    const rules = rp(page);
    await rules.goto();
    const saved: ApiRule[] = JSON.parse(readFileSync(SAVED_RULES, "utf8"));
    await rules.restoreRules(saved);
    const names = (await rules.listRules()).map((r) => r.name).sort();
    expect(names).toEqual(saved.map((r) => r.name).sort());
    rmSync(SAVED_RULES);
  });
});
