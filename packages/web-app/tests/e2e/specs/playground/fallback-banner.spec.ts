// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { copyFile } from "node:fs/promises";
import type { Page, Route } from "@playwright/test";
import { test, expect } from "../../fixtures/test";
import { readE2EEnv, MISSING_ENV_REASON } from "../../fixtures/env";

/**
 * Tier-2 drop visibility: when serve drops a low-confidence Tier-2 result and
 * another tier answers, the Rationale panel shows a banner, and the trace shows
 * the deferral as kept and the drop step, from the step messages alone.
 *
 * The Playground's streaming response is served by the test (page.route), so
 * the spec needs no namespace that really drops a result. It runs against a
 * deployed environment (E2E_BASE_URL / E2E_USERNAME / E2E_PASSWORD), or, with
 * E2E_PLAYGROUND_MOCK_BACKEND=1, against a local Vite dev server
 * (E2E_BASE_URL=http://127.0.0.1:5173): the test then also serves
 * runtime-config.json with the dev sign-in bypass and answers every API call,
 * so nothing leaves the machine. E2E_FALLBACK_BANNER_SCREENSHOT, when set, is
 * where a copy of the screenshot is written.
 */
const mockBackend = process.env.E2E_PLAYGROUND_MOCK_BACKEND === "1";
const screenshotCopy = process.env.E2E_FALLBACK_BANNER_SCREENSHOT;

// Unroutable on purpose: the test answers every request to it.
const LOCAL_API = "http://127.0.0.1:9/api";
// "LOCAL" in the authority turns on the Vite-dev-only sign-in bypass (components/Auth).
const LOCAL_AUTHORITY = "https://LOCAL.invalid";
const LOCAL_CLIENT_ID = "local";

const DEFERRAL =
  "NL→SQL returned 42 rows at confidence 0.15 (below 0.3); kept as a fallback in case no other Tier-2 engine answers.";
const DROP =
  "Tier 2 (NL→SQL) found 42 rows, but its confidence (0.15) is below the 0.3 threshold, so they were not used.";
const ANSWER =
  "Orders grew 12% in the last quarter, according to the Q3 report.";

function requestIdOf(body: string): string {
  try {
    const parsed: unknown = JSON.parse(body);
    if (
      typeof parsed === "object" &&
      parsed !== null &&
      "requestId" in parsed &&
      typeof parsed.requestId === "string"
    ) {
      return parsed.requestId;
    }
  } catch {
    // keep the placeholder id
  }
  return "e2e-fallback";
}

/** The SSE stream serve sends for a cascade answer after a Tier-2 gate drop. */
function fallbackStream(requestId: string): string {
  const timestamp = new Date().toISOString();
  const step = (payload: Record<string, unknown>) => ({
    type: "step",
    requestId,
    timestamp,
    payload,
  });
  const events = [
    step({ stepName: "t2.sql.generate", status: "success", durationMs: 40 }),
    step({
      stepName: "t2.sql.failed",
      status: "deferred",
      durationMs: 0,
      message: DEFERRAL,
    }),
    step({
      stepName: "t2.dropped",
      status: "skipped",
      durationMs: 0,
      message: DROP,
    }),
    step({ stepName: "t3.synthesize", status: "success", durationMs: 900 }),
    {
      type: "done",
      requestId,
      timestamp,
      payload: {
        result: {
          tier: 3,
          confidence: { score: 0.72, rationale: "Grounded in one document" },
          synthesizedAnswer: ANSWER,
          partial: false,
          fallback: true,
          fallbackReason: "tier2_low_confidence",
          droppedResult: {
            tier: 2,
            strategy: "nl_to_sql",
            confidence: 0.15,
            threshold: 0.3,
            rowCount: 42,
            truncated: false,
          },
          // As a schema-blind caller gets it: no step detail, messages kept.
          trace: [
            { step: "t2.sql.generate", status: "success", durationMs: 40 },
            {
              step: "t2.sql.failed",
              status: "deferred",
              durationMs: 0,
              message: DEFERRAL,
            },
            {
              step: "t2.dropped",
              status: "skipped",
              durationMs: 0,
              message: `${DROP} The answer came from Tier 3.`,
            },
            { step: "t3.synthesize", status: "success", durationMs: 900 },
          ],
        },
      },
    },
  ];
  return events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("");
}

async function serveFallbackAnswer(page: Page): Promise<void> {
  await page.route(/bedrock-agentcore\..*\/invocations/, (route: Route) => {
    const body = route.request().postData() ?? "";
    if (route.request().method() !== "POST" || !body.includes('"stream"')) {
      return route.fallback();
    }
    return route.fulfill({
      status: 200,
      contentType: "text/event-stream",
      body: fallbackStream(requestIdOf(body)),
    });
  });
}

/** Local dev server only: the sign-in bypass config, and an answer for every API call. */
async function serveLocalBackend(page: Page): Promise<void> {
  await page.route("**/runtime-config.json", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        region: "us-east-1",
        authority: LOCAL_AUTHORITY,
        clientId: LOCAL_CLIENT_ID,
        scope: "openid",
        apiEndpoint: LOCAL_API,
        serveRuntimeArn:
          "arn:aws:bedrock-agentcore:us-east-1:000000000000:runtime/local",
        version: "local",
      }),
    }),
  );
  // A signed-in user in oidc-client-ts's store, so the stream has a bearer to
  // send. The token is a placeholder: the test answers the stream itself.
  await page.addInitScript(
    ({ key, value }) => window.localStorage.setItem(key, value),
    {
      key: `oidc.user:${LOCAL_AUTHORITY}:${LOCAL_CLIENT_ID}`,
      value: JSON.stringify({
        id_token: "local-placeholder",
        access_token: "local-placeholder",
        token_type: "Bearer",
        scope: "openid",
        profile: {
          sub: "local-e2e-user-0000000000000000000000",
          exp: 4102444800,
        },
        expires_at: 4102444800,
      }),
    },
  );
  await page.route(`${LOCAL_API}/**`, (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { "access-control-allow-origin": "*" },
      body: "{}",
    }),
  );
}

test.describe("playground: Tier-2 fallback banner", () => {
  test.skip(!readE2EEnv() && !mockBackend, MISSING_ENV_REASON);
  if (mockBackend) {
    // No sign-in happened, so there is no stored session to load.
    test.use({ storageState: { cookies: [], origins: [] } });
  }

  test("a dropped Tier-2 result shows the banner and the kept deferral", async ({
    page,
    playgroundPage,
  }, testInfo) => {
    if (mockBackend) await serveLocalBackend(page);
    await serveFallbackAnswer(page);

    await playgroundPage.goto();
    await playgroundPage.waitForConnected();
    await playgroundPage.submitQuery("How did orders change last quarter?");
    await expect(page.getByText(ANSWER)).toBeVisible({ timeout: 30_000 });

    await playgroundPage.showTraceButtons().last().click();
    const banner = page.getByTestId("rationale-fallback-banner");
    await expect(banner).toBeVisible();
    await expect(banner).toContainText(
      "Tier 2 result not used: 42 rows at confidence 0.15, below the 0.3 threshold",
    );
    await expect(banner).toContainText("The answer came from Tier 3.");
    await expect(
      page.getByText("NL→SQL result kept as fallback"),
    ).toBeVisible();
    await expect(
      page.getByText("Tier 2 result not used (low confidence)"),
    ).toBeVisible();
    await expect(page.getByText("NL→SQL strategy failed")).toHaveCount(0);

    const shot = testInfo.outputPath("playground-fallback-banner.png");
    await page.screenshot({ path: shot, fullPage: true });
    await testInfo.attach("playground-fallback-banner", {
      path: shot,
      contentType: "image/png",
    });
    if (screenshotCopy) await copyFile(shot, screenshotCopy);
  });
});
