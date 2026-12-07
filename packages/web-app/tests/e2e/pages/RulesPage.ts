// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { expect, type Locator, type Page } from "@playwright/test";

/**
 * Page Object for Governance › Rules (/namespaces/:id/governance/rules), the
 * rule editor (…/rules/new, …/rules/:ruleId/edit) and the Import rules dialog.
 *
 * Labels are the English copy; pass `ja` strings to the few lookups that also
 * run while the UI is Japanese. Header actions are ButtonWithHint controls: the
 * hint is a Cloudscape Tooltip shown while the pointer is over the wrapper, so
 * `hintFor` hovers the wrapper (works for disabled buttons too).
 *
 * The API helpers read the app's live id token, like control-plane-api.ts, and
 * are used only to reset and inspect the fixture namespaces.
 */
export interface ApiRule {
  ruleId: string;
  name: string;
  kind: "value" | "cross_field";
  status: "pending_review" | "active" | "disabled";
  source: string;
  classUri?: string;
  property?: string;
  description?: string;
  spec?: Record<string, unknown>;
  turtle?: string;
  updatedAt?: string;
}

export class RulesPage {
  constructor(
    readonly page: Page,
    readonly namespaceId: string,
  ) {}

  get path(): string {
    return `/namespaces/${this.namespaceId}/governance/rules`;
  }

  /**
   * Load the page and wait for its data: the rule list and the ontology list
   * drive the table and the enabled/disabled state (and hint) of every action.
   */
  async goto(heading = "Rules"): Promise<void> {
    const ns = this.namespaceId;
    const rules = this.page.waitForResponse(
      (r) =>
        r.request().method() === "GET" &&
        new RegExp(`/namespaces/${ns}/rules(\\?|$)`).test(r.url()),
      { timeout: 60_000 },
    );
    const ontologies = this.page.waitForResponse(
      (r) =>
        r.request().method() === "GET" &&
        new RegExp(`/namespaces/${ns}/ontologies(\\?|$)`).test(r.url()),
      { timeout: 60_000 },
    );
    await this.page.goto(this.path);
    const [r, o] = await Promise.all([rules, ontologies]);
    expect(r.status(), `GET rules → ${r.status()}`).toBeLessThan(500);
    expect(o.status(), `GET ontologies → ${o.status()}`).toBeLessThan(500);
    await this.expectLoaded(heading);
  }

  async expectLoaded(heading = "Rules"): Promise<void> {
    await expect(
      this.page.getByRole("heading", { name: heading, level: 1 }),
    ).toBeVisible({ timeout: 30_000 });
    await expect(this.table).toBeVisible();
  }

  /** Open the page the way a person does: Namespaces list → namespace → Governance › Rules. */
  async gotoViaNavigation(): Promise<void> {
    await this.page.goto("/namespaces");
    const name = await this.namespaceName();
    await this.page.getByPlaceholder("Find namespaces").fill(name);
    await this.page.getByRole("link", { name, exact: true }).click();
    await expect(this.page).toHaveURL(
      new RegExp(`/namespaces/${this.namespaceId}`),
    );
    const nav = this.page.getByRole("navigation", { name: "Side navigation" });
    // Wait for the rules list too, so callers see the loaded table, not the
    // loading state.
    const ns = this.namespaceId;
    const rules = this.page.waitForResponse(
      (r) =>
        r.request().method() === "GET" &&
        new RegExp(`/namespaces/${ns}/rules(\\?|$)`).test(r.url()),
      { timeout: 60_000 },
    );
    await nav.getByRole("link", { name: "Rules", exact: true }).click();
    await expect(this.page).toHaveURL(new RegExp(`${this.path}$`));
    await rules;
    await this.expectLoaded();
  }

  // ── Header controls ──────────────────────────────────────────────────────

  /** The Info control next to the page title (opens the help side panel). */
  infoLink(label = "Info"): Locator {
    return this.page
      .getByRole("main")
      .getByRole("button", { name: new RegExp(`^${label}`) })
      .first();
  }

  button(name: string): Locator {
    // The page header's action, which comes first; the empty state repeats
    // Add rule and Import rules further down.
    return this.page.getByRole("button", { name, exact: true }).first();
  }
  get inferButton(): Locator {
    return this.button("Infer from ontology");
  }
  get importButton(): Locator {
    return this.button("Import rules");
  }
  get validateButton(): Locator {
    return this.page.getByTestId("rules-dry-run-btn");
  }
  get publishButton(): Locator {
    return this.button("Publish");
  }
  get addRuleButton(): Locator {
    return this.button("Add rule");
  }

  /** Hover a ButtonWithHint (or any control) and return its tooltip text. */
  async hintFor(control: Locator): Promise<string> {
    await this.page.mouse.move(0, 0);
    await expect(this.page.getByRole("tooltip")).toHaveCount(0);
    await control.scrollIntoViewIfNeeded();
    const box = await control.boundingBox();
    if (!box) throw new Error("control has no box to hover");
    await this.page.mouse.move(box.x + box.width / 2, box.y + box.height / 2, {
      steps: 3,
    });
    // The tooltip root is a zero-height portal; its first child is the bubble.
    const tip = this.page.getByRole("tooltip").last().locator("xpath=./*[1]");
    await expect(tip).toBeVisible({ timeout: 5_000 });
    return (await tip.innerText()).trim();
  }

  // ── Table ────────────────────────────────────────────────────────────────

  get table(): Locator {
    return this.page.getByTestId("rules-table");
  }

  /** Data rows (excludes the header row). */
  get rows(): Locator {
    return this.table.locator("tbody tr");
  }

  row(name: string): Locator {
    return this.rows.filter({
      has: this.page.getByText(name, { exact: true }),
    });
  }

  /** Cells in column order: name, status, source, description, actions. */
  cell(name: string, column: 0 | 1 | 2 | 3 | 4): Locator {
    return this.row(name).locator("td, th").nth(column);
  }

  async expectRow(
    name: string,
    status: string,
    source?: string,
  ): Promise<void> {
    await expect(this.row(name)).toHaveCount(1, { timeout: 30_000 });
    await expect(this.cell(name, 1)).toHaveText(status);
    if (source) await expect(this.cell(name, 2)).toHaveText(source);
  }

  /** A row action button; its accessible name is the action plus the rule name. */
  rowAction(name: string, action: string): Locator {
    return this.row(name).getByRole("button", {
      name: `${action} ${name}`,
      exact: true,
    });
  }

  /** Every rule name in the table. */
  async ruleNames(): Promise<string[]> {
    const names: string[] = [];
    for (const r of await this.rows.all()) {
      names.push(
        ((await r.locator("td, th").first().innerText()) ?? "").trim(),
      );
    }
    return names.filter(Boolean);
  }

  /** Cloudscape alerts render as a group whose status icon is named by type. */
  alertOfType(
    type: "Error" | "Warning" | "Info" | "Success",
    scope?: Locator,
  ): Locator {
    return (scope ?? this.page.getByRole("main"))
      .getByRole("group")
      .filter({ has: this.page.getByRole("img", { name: type, exact: true }) });
  }

  async ruleCount(): Promise<number> {
    await expect(this.table).toBeVisible();
    return this.rows.filter({ has: this.page.getByRole("button") }).count();
  }

  get pendingBanner(): Locator {
    return this.page.getByText(/rule\(s\) pending review — approve/);
  }

  alert(testId: string): Locator {
    return this.page.getByTestId(testId);
  }

  async dismiss(testId: string): Promise<void> {
    await this.alert(testId).getByRole("button", { name: "Dismiss" }).click();
    await expect(this.alert(testId)).toHaveCount(0);
  }

  // ── Help panel ───────────────────────────────────────────────────────────

  get helpPanel(): Locator {
    return this.page
      .getByRole("region", { name: "Rules help" })
      .or(
        this.page.locator("aside, [role=region]").filter({
          has: this.page.getByRole("heading", { name: "What is a rule?" }),
        }),
      )
      .first();
  }

  // ── Rule editor (Add rule / Edit rule) ───────────────────────────────────

  async openAddRule(): Promise<void> {
    await this.addRuleButton.click();
    await expect(
      this.page.getByRole("heading", { name: "Add rule", level: 1 }),
    ).toBeVisible();
  }

  /** Open the editor and wait until it has loaded the rule. */
  async openEdit(name: string): Promise<void> {
    await this.rowAction(name, "Edit").click();
    await expect(
      this.page.getByRole("heading", { name: "Edit rule", level: 1 }),
    ).toBeVisible();
    await expect(this.nameInput).toHaveValue(name, { timeout: 30_000 });
  }

  textbox(label: string): Locator {
    return this.page
      .getByRole("main")
      .getByRole("textbox", { name: label, exact: true });
  }
  get nameInput(): Locator {
    return this.textbox("Name");
  }
  get classUriInput(): Locator {
    // A class picker (autosuggest) over the namespace ontology's classes.
    return this.page
      .getByRole("main")
      .getByRole("combobox", { name: "Class URI", exact: true });
  }
  get propertyInput(): Locator {
    return this.textbox("Property");
  }
  get descriptionInput(): Locator {
    return this.textbox("Description");
  }
  get describeInput(): Locator {
    return this.page.getByTestId("rules-form-nl-prompt").locator("textarea");
  }
  get generateButton(): Locator {
    return this.page.getByTestId("rules-form-generate");
  }
  get turtleInput(): Locator {
    return this.page.getByTestId("rules-form-turtle").locator("textarea");
  }
  get submitButton(): Locator {
    return this.page.getByTestId("rules-form-submit");
  }
  get draftWarnings(): Locator {
    return this.page.getByTestId("rules-form-draft-warning");
  }
  tab(name: string): Locator {
    return this.page.getByRole("tab", { name, exact: true });
  }

  /** The Form's error text (shown under the actions when Create/Save fails). */
  get formError(): Locator {
    return this.alertOfType("Error");
  }

  async cancelForm(): Promise<void> {
    await this.button("Cancel").click();
    await expect(this.page).toHaveURL(new RegExp(`${this.path}$`));
  }

  /** Name + SHACL on the "Edit the rule (SHACL)" tab, then Create. */
  async createShaclRule(name: string, turtle: string): Promise<void> {
    await this.openAddRule();
    await this.nameInput.fill(name);
    await this.tab("Edit the rule (SHACL)").click();
    await this.turtleInput.fill(turtle);
    await this.submitButton.click();
  }

  // ── Import dialog ────────────────────────────────────────────────────────

  get importDialog(): Locator {
    return this.page
      .getByRole("dialog")
      .filter({ hasText: "Import rules from a file" });
  }
  get fileInput(): Locator {
    return this.importDialog.locator("input[type=file]");
  }
  get importSubmit(): Locator {
    return this.importDialog.getByRole("button", {
      name: "Import",
      exact: true,
    });
  }

  async openImport(): Promise<void> {
    await this.importButton.click();
    await expect(this.importDialog).toBeVisible();
  }

  async chooseFile(path: string): Promise<void> {
    await this.fileInput.setInputFiles(path);
  }

  /**
   * Drag a file onto the dialog: Cloudscape's FileUpload shows its dropzone
   * ("Drop file to upload") while a drag is over the document, then accepts
   * the drop on the zone.
   */
  async dropFile(name: string, body: Buffer, mime: string): Promise<void> {
    const dt = await this.page.evaluateHandle(
      ({ name, b64, mime }) => {
        const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
        const transfer = new DataTransfer();
        transfer.items.add(new File([bytes], name, { type: mime }));
        return transfer;
      },
      { name, b64: body.toString("base64"), mime },
    );
    await this.page.dispatchEvent("body", "dragenter", { dataTransfer: dt });
    await this.page.dispatchEvent("body", "dragover", { dataTransfer: dt });
    const zone = this.importDialog.getByText("Drop file to upload");
    await expect(zone).toBeVisible();
    await zone.dispatchEvent("dragover", { dataTransfer: dt });
    await zone.dispatchEvent("drop", { dataTransfer: dt });
  }

  /** Select Import and wait for a terminal result in the dialog. */
  async submitImport(timeout = 240_000): Promise<Locator> {
    await this.importSubmit.click();
    const result = this.page
      .getByTestId("rules-import-success")
      .or(this.alertOfType("Error", this.importDialog))
      .or(this.page.getByTestId("rules-import-stalled"));
    await expect(result.first()).toBeVisible({ timeout });
    return result.first();
  }

  /** Close the dialog with its footer button ("Close" after a result, else "Cancel"). */
  async closeImport(
    label: "Close" | "Cancel" | "any" = "Close",
  ): Promise<void> {
    const name = label === "any" ? /^(Close|Cancel)$/ : label;
    await this.importDialog
      .getByRole("button", { name, exact: label !== "any" })
      .last()
      .click();
    await expect(this.importDialog).toBeHidden();
  }

  // ── Job/session storage helpers ──────────────────────────────────────────

  /** Clear the persisted infer/import/dry-run job ids for this namespace. */
  async clearPersistedJobs(): Promise<void> {
    await this.page.evaluate((ns) => {
      for (const k of Object.keys(sessionStorage)) {
        if (k.startsWith("coa.rules.") && k.endsWith(`.${ns}`)) {
          sessionStorage.removeItem(k);
        }
      }
    }, this.namespaceId);
  }

  // ── API (fixture namespaces only) ────────────────────────────────────────

  async api<T>(
    method: string,
    path: string,
    body?: unknown,
  ): Promise<{ status: number; json: T | null }> {
    const token = await this.page.evaluate(() => {
      const k = Object.keys(localStorage).find((key) =>
        key.startsWith("oidc.user:"),
      );
      return k
        ? (JSON.parse(localStorage.getItem(k) ?? "{}").id_token ?? null)
        : null;
    });
    const base = await apiEndpoint(this.page);
    const res = await fetch(`${base}${path}`, {
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    let json: T | null;
    try {
      json = text ? JSON.parse(text) : null;
    } catch {
      json = null;
    }
    return { status: res.status, json };
  }

  /** Every rule, following nextToken (a page holds at most 200). */
  async listRules(): Promise<ApiRule[]> {
    const all: ApiRule[] = [];
    let nextToken: string | undefined;
    for (let page = 0; page < 100; page++) {
      const q = nextToken ? `?nextToken=${encodeURIComponent(nextToken)}` : "";
      const { json } = await this.api<{
        rules?: ApiRule[];
        nextToken?: string;
      }>("GET", `/namespaces/${this.namespaceId}/rules${q}`);
      all.push(...(json?.rules ?? []));
      nextToken = json?.nextToken || undefined;
      if (!nextToken) break;
    }
    return all;
  }

  async deleteAllRules(): Promise<void> {
    for (const r of await this.listRules()) {
      await this.api(
        "DELETE",
        `/namespaces/${this.namespaceId}/rules/${r.ruleId}`,
      );
    }
  }

  /**
   * Put back a rule set saved with listRules(): delete what is there, recreate
   * each saved rule with its status, then publish so the applied rules match.
   * Recreated rules are user-added (the API sets the source).
   */
  async restoreRules(saved: ApiRule[]): Promise<void> {
    await this.deleteAllRules();
    for (const r of saved) {
      const { json } = await this.api<{ rule?: ApiRule }>(
        "POST",
        `/namespaces/${this.namespaceId}/rules`,
        {
          name: r.name,
          kind: r.kind,
          classUri: r.classUri,
          property: r.property,
          description: r.description,
          spec: r.spec,
          turtle: r.turtle,
        },
      );
      const id = json?.rule?.ruleId;
      if (id && json?.rule?.status !== r.status) {
        await this.api("PUT", `/namespaces/${this.namespaceId}/rules/${id}`, {
          status: r.status,
        });
      }
    }
    await this.api("POST", `/namespaces/${this.namespaceId}/rules/publish`, {});
  }

  async namespaceName(id = this.namespaceId): Promise<string> {
    const { json } = await this.api<{
      namespace?: { name?: string };
      name?: string;
    }>("GET", `/namespaces/${id}`);
    return json?.namespace?.name ?? json?.name ?? "";
  }
}

let cachedEndpoint: string | null = null;
async function apiEndpoint(page: Page): Promise<string> {
  if (cachedEndpoint) return cachedEndpoint;
  const origin = new URL(page.url()).origin;
  const res = await fetch(`${origin}/runtime-config.json`);
  const cfg: { apiEndpoint?: string } = await res.json();
  cachedEndpoint = (cfg.apiEndpoint ?? "").replace(/\/$/, "");
  return cachedEndpoint;
}
