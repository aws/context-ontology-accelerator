// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Helpers shared by the Rules UAT specs: forced failure/stall states via
 * `page.route`, the English copy of the Rules UI (read from the source so the
 * Japanese check tracks the catalogue), and visible-text capture.
 */
import { readFileSync } from "node:fs";
import type { Locator, Page, Route } from "@playwright/test";
import { DRAFT_RULE_WARNING_COPY } from "../../../src/pages/governance/draftRuleWarnings";

export const REFERENCE_QUERY =
  "list every order with its order id, status and total amount";
export const DEEP_REASONING_QUERY =
  "which cancelled orders still have a non-zero total?";

/** Rules cache TTL in serve (2 minutes), plus a margin. */
export const RULES_CACHE_WAIT_MS = 150_000;

/** What API Gateway returns when an integration fails. */
const GATEWAY_500 = {
  status: 500,
  contentType: "application/json",
  body: JSON.stringify({ message: "Internal server error" }),
};

/** Make every `method` request whose URL matches `url` fail with a 500. */
export async function failRequests(
  page: Page,
  url: string | RegExp,
  method: string,
): Promise<void> {
  await page.route(url, async (route: Route) => {
    if (route.request().method() === method) await route.fulfill(GATEWAY_500);
    else await route.fallback();
  });
}

/**
 * Replace the infer job with a forced one: POST /rules/infer returns a fake job
 * id and GET /rules/infer/jobs/<id> always returns `job`. No real job starts.
 */
export async function forceInferJob(
  page: Page,
  job: Record<string, unknown>,
): Promise<string> {
  const jobId = `uat-forced-${Date.now()}`;
  await page.route(/\/rules\/infer$/, async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    await route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({ jobId, status: "IN_PROGRESS" }),
    });
  });
  await page.route(new RegExp(`/rules/infer/jobs/${jobId}$`), (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ jobId, ...job }),
    }),
  );
  return jobId;
}

// ── English copy of the Rules UI ───────────────────────────────────────────

const RULES_UI_SOURCES = [
  "src/pages/governance/RulesPage.tsx",
  "src/pages/governance/RulesForm.tsx",
  "src/pages/governance/RulesHelpPanel.tsx",
];

/** Every `t("…")` key in the Rules UI sources plus the draft-warning copy. */
export function rulesUiEnglishStrings(): string[] {
  const out = new Set<string>(Object.values(DRAFT_RULE_WARNING_COPY));
  for (const file of RULES_UI_SOURCES) {
    const src = readFileSync(file, "utf8");
    for (const m of src.matchAll(/\bt\(\s*"((?:[^"\\]|\\.)*)"/g)) {
      out.add(JSON.parse(`"${m[1]}"`));
    }
    for (const m of src.matchAll(/\bt\(\s*'((?:[^'\\]|\\.)*)'/g)) {
      out.add(m[1].replace(/\\'/g, "'"));
    }
  }
  return [...out];
}

/**
 * English UI strings found in `text`. Placeholders split a key into literal
 * fragments; single words match on word boundaries so a Japanese sentence that
 * legitimately contains an acronym (URI, SHACL) is not flagged.
 */
export function findEnglish(text: string, keys: string[]): string[] {
  const hits: string[] = [];
  for (const key of keys) {
    const fragments = key
      .split(/\{[^}]+\}/)
      .map((f) => f.trim())
      .filter((f) => f.length >= 4 || (!key.includes("{") && f.length >= 2));
    for (const f of fragments) {
      const isWord = /^[A-Za-z][A-Za-z.:-]*$/.test(f);
      const found = isWord
        ? new RegExp(
            `(^|[^A-Za-z])${f.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}([^A-Za-z]|$)`,
          ).test(text)
        : text.includes(f);
      if (found) {
        hits.push(f);
        break;
      }
    }
  }
  return hits;
}

/**
 * Visible text of `scope` minus user data: the rules table body, rule names in
 * results (<strong>), example ids (<code>) and model-written answer bodies.
 * Placeholder attributes are included — they are UI copy too.
 */
export async function visibleUiText(scope: Locator): Promise<string> {
  return scope.evaluate((root) => {
    const el = root instanceof HTMLElement ? root : document.body;
    let text = el.innerText;
    const dataNodes = el.querySelectorAll(
      "[data-testid='rules-table'] tbody, strong, code, pre, .chat-answer-body, textarea, input",
    );
    for (const n of Array.from(dataNodes)) {
      const t = n instanceof HTMLElement ? n.innerText : "";
      if (t) text = text.split(t).join(" ");
    }
    const placeholders = Array.from(el.querySelectorAll("[placeholder]"))
      .map((n) => n.getAttribute("placeholder") ?? "")
      .join("\n");
    return `${text}\n${placeholders}`;
  });
}
