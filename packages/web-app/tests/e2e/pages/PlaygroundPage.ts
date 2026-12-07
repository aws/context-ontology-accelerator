// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { expect, type Page } from "@playwright/test";

/**
 * Page Object for the Playground chat (/playground).
 * Uses SSE streaming for query responses. Input is a
 * Cloudscape Input labelled "Query"; submit is the "Run query" icon button.
 * Responses stream into the chat list, so assertions are on visible text.
 */
export class PlaygroundPage {
  constructor(private readonly page: Page) {}

  async goto(): Promise<void> {
    await this.page.goto("/playground");
    await expect(
      this.page.getByRole("heading", {
        name: "Playground",
      }),
    ).toBeVisible();
  }

  get queryInput() {
    // "Query" / "クエリ" so the Japanese-UI specs can reuse it.
    return this.page.getByRole("textbox", { name: /^(Query|クエリ)$/ });
  }

  get runButton() {
    return this.page.getByRole("button", { name: "Run query" });
  }

  /**
   * Wait until the playground is ready for input. The Query input is enabled
   * only once connected (Playground's `isReady`), so it's a stable ready signal
   * regardless of existing chat history.
   */
  async waitForConnected(): Promise<void> {
    await expect(this.queryInput).toBeEnabled({ timeout: 30_000 });
  }

  /** Submit a query and wait for it to echo into the chat. */
  async submitQuery(query: string): Promise<void> {
    await this.queryInput.fill(query);
    await this.runButton.click();
    await expect(
      this.page.getByText(query, { exact: false }).first(),
    ).toBeVisible();
  }

  /** Assert a response streamed in (input clears once a new bubble appears). */
  async expectResponse(): Promise<void> {
    await expect(this.queryInput).toHaveValue("", { timeout: 30_000 });
  }

  async switchNamespace(displayName: string): Promise<void> {
    await this.namespaceSwitcher.click();
    await this.page.getByRole("menuitem", { name: displayName }).click();
  }

  /**
   * Top-nav namespace switcher. Cloudscape exposes the ariaLabel ("Namespace
   * switcher") as the accessible name while the visible text is "Namespace:
   * <name>" — match the aria label for stability.
   */
  get namespaceSwitcher() {
    return this.page.getByRole("button", { name: "Namespace switcher" });
  }

  /** Assert a submitted query is still in the conversation. */
  async expectInHistory(query: string): Promise<void> {
    await expect(
      this.page.getByText(query, { exact: false }).first(),
    ).toBeVisible();
  }

  /**
   * Assert the conversation has been cleared. "New chat" clears only after the
   * server confirms a new session (an HTTP round-trip), which can lag while
   * prior turns are still streaming — so allow a generous window.
   */
  async expectHistoryCleared(query: string): Promise<void> {
    await expect(this.page.getByText(query, { exact: false })).toHaveCount(0, {
      timeout: 30_000,
    });
  }

  async newChat(): Promise<void> {
    await this.page.getByRole("button", { name: "New chat" }).click();
  }

  /**
   * Open the full Trace detail page for the latest answer: "Show trace" opens
   * the Rationale side panel, whose "Open full trace" link routes to
   * /playground/trace/:sessionId/:requestId.
   */
  async openLatestFullTrace(): Promise<void> {
    await this.page
      .getByRole("button", { name: "Show trace" })
      .last()
      .click({ timeout: 90_000 });
    await this.page.getByRole("button", { name: "Open full trace" }).click();
    await expect(
      this.page.getByRole("heading", { name: "Trace detail" }),
    ).toBeVisible();
  }

  /**
   * Open the Playground with a namespace current. The current namespace is
   * in-memory (not persisted), so open the namespace first and follow the side
   * navigation instead of a full page load. `label` is the nav link text.
   */
  async gotoForNamespace(
    namespaceId: string,
    label = "Playground",
  ): Promise<void> {
    // A full load of most namespace routes redirects until the namespace list
    // has loaded; the Rules route loads directly.
    await this.page.goto(`/namespaces/${namespaceId}/governance/rules`);
    await expect(this.page.getByRole("heading", { level: 1 })).toBeVisible({
      timeout: 30_000,
    });
    await this.page
      .getByRole("navigation")
      .getByRole("link", { name: label, exact: true })
      .first()
      .click();
    await expect(this.page).toHaveURL(/\/playground/);
  }

  /** "Show trace" buttons, one per finished answer. */
  showTraceButtons(label = "Show trace") {
    return this.page.getByRole("button", { name: label, exact: true });
  }

  /**
   * Ask a question and wait until its answer has finished (its "Show trace"
   * control appears). Model answers can take minutes.
   */
  async ask(
    query: string,
    traceLabel = "Show trace",
    timeout = 300_000,
  ): Promise<void> {
    const before = await this.showTraceButtons(traceLabel).count();
    await this.queryInput.fill(query);
    await this.queryInput.press("Enter");
    await expect(this.showTraceButtons(traceLabel)).toHaveCount(before + 1, {
      timeout,
    });
  }

  /** Open the Rationale side panel for the latest answer. */
  async openLatestTrace(traceLabel = "Show trace"): Promise<void> {
    await this.showTraceButtons(traceLabel).last().click();
  }

  /** Steps rows in the open Rationale panel whose header is `label`. */
  traceSteps(label = "Rule validation") {
    return this.page
      .locator("li")
      .filter({ has: this.page.getByText(label, { exact: true }) });
  }

  /** The latest answer bubble's "Rule explanation" alert. */
  ruleExplanation(label = "Rule explanation") {
    return this.page
      .getByRole("group")
      .filter({ has: this.page.getByRole("img", { name: label, exact: true }) })
      .last();
  }
}
