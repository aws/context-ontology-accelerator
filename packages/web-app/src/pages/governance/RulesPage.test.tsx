// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RulesPage (Governance > Rules) — render, breadcrumb, data binding, and the
 * review/publish/infer/import controls. The use-rules hooks are mocked so the
 * page is exercised without a live API client; mutation spies prove the buttons
 * are wired to the right hooks.
 */
import {
  render,
  screen,
  waitFor,
  cleanup,
  fireEvent,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import * as React from "react";
import { RulesPage } from "./RulesPage";
import { ApiError } from "@components/ApiClientProvider";
import { LocaleProvider } from "../../i18n/LocaleProvider";

/**
 * A control the user can't use: disabled, or disabled with a reason (Cloudscape
 * `disabledReason` keeps it focusable and marks it aria-disabled).
 */
const isUnavailable = (el: Element | null): boolean =>
  !!el &&
  (el.hasAttribute("disabled") || el.getAttribute("aria-disabled") === "true");

let namespaceArchived = false;
vi.mock("@api-hooks/use-namespace", () => ({
  useNamespace: () => ({
    name: "My Namespace",
    canAccess: true,
    isLoading: false,
    archived: namespaceArchived,
  }),
}));

let capturedTrail: Array<{ text: string; href?: string }> = [];
vi.mock("@api-hooks/use-breadcrumb-trail", () => ({
  useBreadcrumbTrail: (trail: Array<{ text: string; href?: string }>) => {
    capturedTrail = trail ?? [];
  },
}));

// ── use-rules hook mocks ────────────────────────────────────────────────
const publishMutate = vi.fn();
const inferMutateAsync = vi
  .fn()
  .mockResolvedValue({ jobId: "j1", status: "pending" });
const updateMutate = vi.fn();
let updatePending = false;
const deleteMutate = vi.fn();
let updateError: Error | null = null;
let importJobNeedsId = false;
let deleteError: Error | null = null;

type MockRule = { kind: string; status: string; [field: string]: unknown };
let listData: {
  rules: MockRule[];
  publishedOutsideRules?: boolean;
  ontologyRemoved?: boolean;
} = { rules: [] };
// The rules list query state: Publish waits for a loaded list.
let listState: "success" | "loading" | "error" | "forbidden" = "success";
let inferJobData:
  | {
      status: string;
      error?: string;
      inferredCount?: number;
      processed?: number;
      total?: number;
      errors?: string[];
      warnings?: string[];
    }
  | undefined = undefined;
let importJobData:
  | {
      status: string;
      error?: string;
      importedCount?: number;
      processed?: number;
      total?: number;
      errors?: string[];
      warnings?: string[];
    }
  | undefined = undefined;
// Poll-cap dead-end. The hooks expose `pollExhausted`; tests
// flip these to assert the "still working / check again" affordance. `refetch`
// spies prove the "Check again" button re-polls.
let inferPollExhausted = false;
let importPollExhausted = false;
const inferRefetch = vi.fn();
const importRefetch = vi.fn();
// Dry-run (authoring-time validation). Mirrors the infer/import job mocks:
// `dryRunJobData` drives the completion banner's four-state breakdown,
// `dryRunMutateAsync` captures the kickoff, `dryRunRefetch` proves re-poll.
let dryRunJobData:
  | {
      status: string;
      error?: string;
      results?: Array<{
        ruleId: string;
        name: string;
        kind: string;
        sampleSize: number;
        status: string;
        violationCount?: number;
        examples?: Array<{
          focusNode: string;
          shapeUri: string;
          message: string;
        }>;
        reason?: string;
      }>;
      warnings?: string[];
    }
  | undefined = undefined;
let dryRunPollExhausted = false;
const dryRunRefetch = vi.fn();
const dryRunMutateAsync = vi
  .fn()
  .mockResolvedValue({ jobId: "dr-1", status: "pending" });
// Mutation error flags are mutable so a test can assert the error Alert.
let publishIsError = false;
let publishError: Error | null = null;
let publishIsSuccess = false;
let publishData:
  | {
      constraintsPublished: number;
      rulesPublished: number;
      warnings?: string[];
    }
  | undefined = undefined;
// Ontology list drives the no-ontology banner + Infer/Publish gating. Default
// to one usable ontology so the pre-existing button-wiring tests (which expect
// Infer/Publish enabled) keep passing; the no-ontology tests override this.
let ontologyData: Array<{ ontologyId: string; status?: string }> = [
  { ontologyId: "o1", status: "ready" },
];
let ontologyLoaded = true;

vi.mock("@api-hooks/use-list-ontologies", () => ({
  useListOntologies: () => ({
    data: ontologyData,
    isSuccess: ontologyLoaded,
    isLoading: !ontologyLoaded,
    error: null,
  }),
}));

vi.mock("@api-hooks/use-rules", async (importOriginal) => ({
  // The generated rule enums are plain data; the hooks below are mocked.
  RuleSource: (await importOriginal<typeof import("@api-hooks/use-rules")>())
    .RuleSource,
  RuleStatus: (await importOriginal<typeof import("@api-hooks/use-rules")>())
    .RuleStatus,
  useListRules: (_ns: string, opts?: { kind?: string; status?: string }) => ({
    data:
      listState === "success"
        ? {
            publishedOutsideRules: listData.publishedOutsideRules,
            ontologyRemoved: listData.ontologyRemoved,
            rules: listData.rules.filter(
              (c) =>
                (!opts?.kind || c.kind === opts.kind) &&
                (!opts?.status || c.status === opts.status),
            ),
          }
        : undefined,
    isLoading: listState === "loading",
    isSuccess: listState === "success",
    isError: listState === "error" || listState === "forbidden",
    error:
      listState === "forbidden"
        ? new ApiError(403, "FORBIDDEN", "You are not authorized.")
        : listState === "error"
          ? new Error("Forbidden")
          : null,
  }),
  useDeleteRule: () => ({
    mutate: deleteMutate,
    isError: deleteError !== null,
    error: deleteError,
  }),
  useUpdateRule: () => ({
    mutate: updateMutate,
    isPending: updatePending,
    isError: updateError !== null,
    error: updateError,
  }),
  usePublishRules: () => ({
    mutate: publishMutate,
    isPending: false,
    isSuccess: publishIsSuccess,
    isError: publishIsError,
    error: publishError,
    data: publishData,
  }),
  useInferRules: () => ({ mutateAsync: inferMutateAsync, isPending: false }),
  useInferRulesJob: () => ({
    data: inferJobData,
    pollExhausted: inferPollExhausted,
    isFetching: false,
    refetch: inferRefetch,
  }),
  useImportRulesFile: () => ({
    mutateAsync: vi
      .fn()
      .mockResolvedValue({ jobId: "imp-1", status: "pending" }),
    isPending: false,
    error: null,
  }),
  useImportRulesJob: (_ns: string, jobId: string | null) => ({
    // importJobNeedsId: answer only for a started job, as the real poller does.
    data: importJobNeedsId && !jobId ? undefined : importJobData,
    pollExhausted: importPollExhausted,
    isFetching: false,
    refetch: importRefetch,
  }),
  useDryRunRules: () => ({
    mutateAsync: dryRunMutateAsync,
    isPending: false,
    isError: false,
    error: null,
  }),
  useDryRunRulesJob: () => ({
    data: dryRunJobData,
    pollExhausted: dryRunPollExhausted,
    isFetching: false,
    refetch: dryRunRefetch,
  }),
  // Navigation-durable jobId. In tests behave like plain useState so
  // the setInferJobId/setImportJobId round-trip drives the completion alerts
  // (dismissal is keyed to the id). Persistence itself is covered by the
  // use-rules unit test.
  usePersistentJobId: (_kind: string, _ns: string) =>
    React.useState<string | null>(null),
  // Pure status-vocab predicates — mirror the real implementations so the
  // component's in-progress/terminal rules behave identically under the mock.
  isJobInProgress: (status?: string) =>
    status === "IN_PROGRESS" || status === "pending" || status === "running",
  isJobTerminal: (status?: string) =>
    status === "COMPLETED" ||
    status === "FAILED" ||
    status === "completed" ||
    status === "failed",
}));

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <LocaleProvider>
        <MemoryRouter initialEntries={["/namespaces/ns/governance/rules"]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/governance/rules"
              element={<RulesPage />}
            />
          </Routes>
        </MemoryRouter>
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  listData = { rules: [] };
  namespaceArchived = false;
  updateError = null;
  deleteError = null;
  importJobNeedsId = false;
  listState = "success";
  updatePending = false;
  inferJobData = undefined;
  importJobData = undefined;
  inferPollExhausted = false;
  importPollExhausted = false;
  dryRunJobData = undefined;
  dryRunPollExhausted = false;
  dryRunRefetch.mockClear();
  dryRunMutateAsync.mockClear();
  inferRefetch.mockClear();
  importRefetch.mockClear();
  publishIsError = false;
  publishError = null;
  publishIsSuccess = false;
  publishData = undefined;
  ontologyData = [{ ontologyId: "o1", status: "ready" }];
  ontologyLoaded = true;
  publishMutate.mockClear();
  inferMutateAsync.mockClear();
  updateMutate.mockClear();
  deleteMutate.mockClear();
});

afterEach(() => {
  capturedTrail = [];
  cleanup();
});

describe("RulesPage — Governance > Rules", () => {
  it("shows access denied and turns every action off when the rules list is forbidden", async () => {
    listState = "forbidden";
    // The ontology lookup is denied too: it must not read as "no ontology".
    ontologyData = [];
    ontologyLoaded = false;
    renderPage();
    const alert = await screen.findByTestId("rules-access-denied");
    expect(alert.textContent).toContain("Access denied");
    expect(screen.queryByTestId("rules-no-ontology-banner")).toBeNull();
    expect(screen.queryByText(/^\(0\)$/)).toBeNull();
    for (const label of [
      "Add rule",
      "Import rules",
      "Infer from ontology",
      "Validate pending against data",
      "Publish",
    ]) {
      expect(screen.getByText(label).closest("button")).toSatisfy(
        isUnavailable,
      );
    }
  });

  it("does not claim there is no ontology when the ontology lookup has not loaded", async () => {
    ontologyData = [];
    ontologyLoaded = false;
    renderPage();
    await screen.findByTestId("rules-section");
    expect(screen.queryByTestId("rules-no-ontology-banner")).toBeNull();
    expect(screen.getByText("Infer from ontology").closest("button")).toSatisfy(
      isUnavailable,
    );
  });

  it("renders a single unified Rules table (one concept, no kind split)", async () => {
    renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("rules-section")).toBeInTheDocument(),
    );
    // One table, one Add button — the constraint/rule split is gone.
    expect(screen.getByTestId("rules-table")).toBeInTheDocument();
    expect(screen.queryByTestId("rules-constraints-section")).toBeNull();
    expect(screen.queryByTestId("rules-rules-section")).toBeNull();
    expect(screen.getAllByText("Add rule")[0]).toBeInTheDocument();
    // One "Add rule" entry point — no per-kind buttons.
    expect(screen.queryByText("Add constraint")).toBeNull();
    expect(screen.queryByText("Add cross-field rule")).toBeNull();
  });

  it("publishes a Governance > Rules breadcrumb trail", async () => {
    renderPage();
    await waitFor(() => expect(capturedTrail.length).toBeGreaterThan(0));
    const texts = capturedTrail.map((c) => c.text);
    expect(texts).toContain("Governance");
    expect(texts).toContain("Rules");
    const nsCrumb = capturedTrail.find((c) => c.text === "My Namespace");
    expect(nsCrumb?.href).toBe("/namespaces/ns");
  });

  it("wires the Publish button to usePublishRules", async () => {
    // Publish is gated: it is disabled until at least one rule is
    // Active, so seed one so the click actually fires.
    listData = {
      rules: [
        {
          ruleId: "a1",
          name: "Active constraint",
          kind: "constraint",
          source: "user_added",
          status: "active",
          description: "d",
        },
      ],
    };
    renderPage();
    const publishBtn = await screen.findByText("Publish");
    fireEvent.click(publishBtn);
    expect(publishMutate).toHaveBeenCalledTimes(1);
  });

  it("asks to confirm before publishing with no Active rule, then clears them", async () => {
    listData = {
      rules: [
        {
          ruleId: "p1",
          name: "Pending constraint",
          kind: "constraint",
          source: "llm_inferred",
          status: "pending_review",
          description: "d",
        },
      ],
    };
    renderPage();
    const publishBtn = (await screen.findByText("Publish")).closest("button")!;
    expect(publishBtn).not.toSatisfy(isUnavailable);
    fireEvent.click(publishBtn);
    expect(publishMutate).not.toHaveBeenCalled();
    const modal = await screen.findByTestId("rules-publish-clear-modal");
    expect(modal.textContent).toContain("removes every rule currently applied");
    fireEvent.click(within(modal).getByText("Cancel"));
    expect(publishMutate).not.toHaveBeenCalled();

    fireEvent.click(publishBtn);
    fireEvent.click(await screen.findByTestId("rules-publish-clear-confirm"));
    expect(publishMutate).toHaveBeenCalledTimes(1);
    // The API refuses a 0-rule publish without the confirmation flag.
    expect(publishMutate).toHaveBeenCalledWith({ confirmEmpty: true });
  });

  it("does not send confirmEmpty when Active rules are published", async () => {
    listData = {
      rules: [
        {
          ruleId: "a1",
          name: "Active",
          kind: "value",
          source: "user_added",
          status: "active",
          description: "d",
        },
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Publish"));
    expect(publishMutate).toHaveBeenCalledWith({ confirmEmpty: false });
  });

  it("asks the steward to confirm when the server refuses an unconfirmed empty publish", async () => {
    // The page saw an Active rule, but the server left every one out at compile.
    listData = {
      rules: [
        {
          ruleId: "a1",
          name: "Active",
          kind: "value",
          source: "user_added",
          status: "active",
          description: "d",
        },
      ],
    };
    publishIsError = true;
    publishError = new ApiError(
      422,
      "confirm_empty_required",
      "every Active rule was left out, so publishing would remove every rule",
    );
    renderPage();
    const modal = await screen.findByTestId("rules-publish-clear-modal");
    expect(modal.textContent).toContain("every Active rule is left out");
    expect(screen.queryByTestId("rules-publish-error")).toBeNull();
    expect(screen.queryByText(/every Active rule was left out/)).toBeNull();
    fireEvent.click(await screen.findByTestId("rules-publish-clear-confirm"));
    expect(publishMutate).toHaveBeenCalledWith({ confirmEmpty: true });
  });

  it("still shows another publish refusal as an error", async () => {
    publishIsError = true;
    publishError = new ApiError(
      422,
      "",
      "namespace has no registered ontology",
    );
    renderPage();
    expect(
      await screen.findByTestId("rules-publish-error"),
    ).toBeInTheDocument();
  });

  it("shows the archived notice and turns every rule change off", async () => {
    namespaceArchived = true;
    listData = {
      rules: [
        {
          ruleId: "a1",
          name: "Active",
          kind: "value",
          source: "user_added",
          status: "active",
          description: "d",
        },
      ],
    };
    renderPage();
    expect(await screen.findByTestId("rules-archived")).toBeInTheDocument();
    for (const label of [
      "Infer from ontology",
      "Import rules",
      "Validate pending against data",
      "Publish",
      "Add rule",
    ]) {
      expect(screen.getAllByText(label)[0].closest("button")).toSatisfy(
        isUnavailable,
      );
    }
    expect(screen.queryByText("Edit")).toBeNull();
    expect(screen.queryByText("Delete")).toBeNull();
    expect(screen.getByTestId("rules-row-read-only")).toBeInTheDocument();
  });

  it("says in full when a rule was deleted by another steward, and refreshes", async () => {
    updateError = new ApiError(404, "NOT_FOUND", "Rule 'p1' not found");
    listData = {
      rules: [
        {
          ruleId: "p1",
          name: "Gone rule",
          kind: "value",
          source: "imported",
          status: "pending_review",
          description: "d",
        },
      ],
    };
    renderPage();
    const gone = await screen.findByTestId("rules-gone");
    expect(gone.textContent).toContain("Gone rule");
    expect(gone.textContent).toContain("deleted by someone else");
    expect(
      screen.queryByText("Couldn't update this rule. Please try again."),
    ).toBeNull();
  });

  it("sends the updatedAt each row shows with Approve, Reject, Disable and re-approve", async () => {
    listData = {
      rules: [
        {
          ruleId: "p1",
          name: "Pending rule",
          kind: "value",
          source: "imported",
          status: "pending_review",
          updatedAt: "2026-11-20T15:00:00+00:00",
        },
        {
          ruleId: "a1",
          name: "Active rule",
          kind: "value",
          source: "user_added",
          status: "active",
          updatedAt: "2026-11-20T15:01:00+00:00",
        },
        {
          ruleId: "d1",
          name: "Disabled rule",
          kind: "value",
          source: "user_added",
          status: "disabled",
          updatedAt: "2026-11-20T15:02:00+00:00",
        },
      ],
    };
    renderPage();
    fireEvent.click(
      await screen.findByRole("button", { name: "Approve Pending rule" }),
    );
    expect(updateMutate).toHaveBeenLastCalledWith({
      status: "active",
      expectedUpdatedAt: "2026-11-20T15:00:00+00:00",
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Reject Pending rule" }),
    );
    expect(updateMutate).toHaveBeenLastCalledWith({
      status: "disabled",
      expectedUpdatedAt: "2026-11-20T15:00:00+00:00",
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Disable Active rule" }),
    );
    expect(updateMutate).toHaveBeenLastCalledWith({
      status: "disabled",
      expectedUpdatedAt: "2026-11-20T15:01:00+00:00",
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Approve Disabled rule" }),
    );
    expect(updateMutate).toHaveBeenLastCalledWith({
      status: "active",
      expectedUpdatedAt: "2026-11-20T15:02:00+00:00",
    });
  });

  it("says a rule changed since the list was drawn, not a generic failure", async () => {
    updateError = new ApiError(
      409,
      "rule_changed",
      "This rule was changed by someone else since you opened it. Reload it to see the latest version.",
    );
    listData = {
      rules: [
        {
          ruleId: "p1",
          name: "Changed rule",
          kind: "value",
          source: "imported",
          status: "pending_review",
        },
      ],
    };
    renderPage();
    const stale = await screen.findByTestId("rules-row-stale");
    expect(stale.textContent).toContain("changed by someone else");
    expect(stale.textContent).toContain("The list has been refreshed");
    expect(
      screen.queryByText("Couldn't update this rule. Please try again."),
    ).toBeNull();
  });

  it("shows a name clash 409 as an ordinary failure", async () => {
    updateError = new ApiError(409, "", "a Rule named 'x' already exists");
    listData = {
      rules: [
        {
          ruleId: "p1",
          name: "Clash rule",
          kind: "value",
          source: "imported",
          status: "pending_review",
        },
      ],
    };
    renderPage();
    expect(
      await screen.findByText("Couldn't update this rule. Please try again."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("rules-row-stale")).toBeNull();
  });

  it("shows a failed inference's reason once", async () => {
    inferJobData = {
      status: "FAILED",
      error: "Rule inference failed: ThrottlingException",
      errors: ["Rule inference failed: ThrottlingException"],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Infer from ontology"));
    const failed = await screen.findByTestId("rules-infer-failed");
    expect(failed.textContent).toContain("Inference failed.");
    expect(
      failed.textContent?.split("Rule inference failed: ThrottlingException")
        .length,
    ).toBe(2);
  });

  it("refuses a file type it can't import with a readable reason", async () => {
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    const dropzone = await screen.findByTestId("rules-import-dropzone");
    expect(dropzone.textContent).toContain("Drag a file here");
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    const docx = new File(["x"], "notes.docx", {
      type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });
    fireEvent.change(input, { target: { files: [docx] } });
    fireEvent.click(screen.getByText("Import"));
    const err = await screen.findByTestId("rules-import-type-error");
    expect(err.textContent).toContain(".docx");
    expect(err.textContent).toContain("can't be imported");
  });

  it("shows the last import's result again when Import is reopened", async () => {
    importJobData = { status: "COMPLETED", importedCount: 2, warnings: [] };
    importJobNeedsId = true;
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    fireEvent.change(input, {
      target: { files: [new File(["x"], "mixed.ttl")] },
    });
    fireEvent.click(screen.getByText("Import"));
    expect(
      await screen.findByTestId("rules-import-success"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByText("Close"));
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    expect(
      await screen.findByTestId("rules-import-success"),
    ).toBeInTheDocument();
  });

  it("says when rules published outside the Rules page are applied", async () => {
    listData = { rules: [], publishedOutsideRules: true };
    renderPage();
    expect(
      await screen.findByTestId("rules-published-outside"),
    ).toBeInTheDocument();
  });

  it("uses neutral copy when rules exist and no ontology was ever deleted", async () => {
    ontologyData = [];
    listData = {
      rules: [
        {
          ruleId: "c1",
          name: "Rule",
          kind: "value",
          source: "user_added",
          status: "active",
          description: "d",
        },
      ],
    };
    renderPage();
    const banner = await screen.findByTestId("rules-no-ontology-banner");
    expect(banner.textContent).toContain("No ontology published yet");
    expect(banner.textContent).not.toContain("deleted");
  });

  it("explains rules in the empty state and offers Add rule and Import", async () => {
    listData = { rules: [] };
    renderPage();
    const empty = await screen.findByTestId("rules-empty");
    expect(empty.textContent).toContain(
      "A rule is something your data must follow",
    );
    expect(within(empty).getByTestId("rules-empty-add")).toBeInTheDocument();
    fireEvent.click(within(empty).getByTestId("rules-empty-import"));
    expect(
      await screen.findByText("Import rules from a file"),
    ).toBeInTheDocument();
  });

  it("allows the 0-rule publish on a namespace with no ontology", async () => {
    ontologyData = [];
    listData = { rules: [] };
    renderPage();
    const publishBtn = (await screen.findByText("Publish")).closest("button")!;
    expect(publishBtn).not.toSatisfy(isUnavailable);
  });

  it("names the Active rules a publish could not apply", async () => {
    publishIsSuccess = true;
    publishData = {
      constraintsPublished: 1,
      rulesPublished: 0,
      warnings: [
        "rule 'Polite orders' (r-9) was not published: it has no runnable definition, so it checks nothing",
      ],
    };
    renderPage();
    const list = await screen.findByTestId("rules-publish-warnings");
    expect(list.textContent).toContain(
      "Polite orders: it has no runnable definition, so it checks nothing",
    );
    expect(list.textContent).not.toContain("r-9");
  });

  it("does not call an applied rule with an unchecked component 'not applied'", async () => {
    publishIsSuccess = true;
    publishData = {
      constraintsPublished: 1,
      rulesPublished: 0,
      warnings: [
        "rule 'Trust ref' (r-3): sh:class is not checked on query results",
      ],
    };
    renderPage();
    const list = await screen.findByTestId("rules-publish-warnings");
    expect(list.textContent).toContain("Trust ref: sh:class not checked");
    expect(
      screen.queryByText("These Active rules were not applied:"),
    ).toBeNull();
    expect(
      screen.getByText(
        "Some Active rules were not applied, or are not fully checked:",
      ),
    ).toBeInTheDocument();
  });

  it("wires the Infer button to useInferRules", async () => {
    renderPage();
    const inferBtn = await screen.findByText("Infer from ontology");
    fireEvent.click(inferBtn);
    await waitFor(() => expect(inferMutateAsync).toHaveBeenCalledTimes(1));
  });

  it("renders pending-review rules with Edit/Approve/Reject actions", async () => {
    listData = {
      rules: [
        {
          ruleId: "c1",
          name: "C001 coverage",
          kind: "constraint",
          source: "llm_inferred",
          status: "pending_review",
          description: "inferred",
        },
      ],
    };
    renderPage();
    expect(await screen.findByText("C001 coverage")).toBeInTheDocument();
    // Edit is now offered on pending rules too, so a suggested (e.g. inferred)
    // rule can be corrected before it is approved — not only after.
    expect(screen.getByText("Edit")).toBeInTheDocument();
    expect(screen.getByText("Approve")).toBeInTheDocument();
    expect(screen.getByText("Reject")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Approve"));
    expect(updateMutate).toHaveBeenCalledWith({ status: "active" });
  });

  it("renders active rules with Edit/Delete actions", async () => {
    listData = {
      rules: [
        {
          ruleId: "c2",
          name: "Manual rule",
          kind: "rule",
          source: "user_added",
          status: "active",
          description: "d",
        },
      ],
    };
    renderPage();
    expect(await screen.findByText("Manual rule")).toBeInTheDocument();
    expect(screen.getByText("Edit")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Delete"));
    expect(deleteMutate).toHaveBeenCalledWith("c2");
  });

  it("offers Disable on an Active rule, which sets it Disabled", async () => {
    listData = {
      rules: [
        {
          ruleId: "c3",
          name: "Active rule",
          kind: "rule",
          source: "user_added",
          status: "active",
          description: "d",
        },
        {
          ruleId: "c4",
          name: "Disabled rule",
          kind: "rule",
          source: "user_added",
          status: "disabled",
          description: "d",
        },
      ],
    };
    renderPage();
    expect(await screen.findByText("Active rule")).toBeInTheDocument();
    const disable = screen.getAllByTestId("rules-disable-btn");
    expect(disable).toHaveLength(1);
    fireEvent.click(disable[0]);
    expect(updateMutate).toHaveBeenCalledWith({ status: "disabled" });
  });

  it("offers Approve on a Disabled or Rejected rule, and not on an Active one", async () => {
    listData = {
      rules: [
        { ruleId: "c3", name: "Active rule", kind: "rule", status: "active" },
        {
          ruleId: "c4",
          name: "Disabled rule",
          kind: "rule",
          status: "disabled",
        },
      ],
    };
    renderPage();
    const approve = await screen.findByRole("button", {
      name: "Approve Disabled rule",
    });
    expect(screen.getAllByTestId("rules-reapprove-btn")).toHaveLength(1);
    expect(
      screen.queryByRole("button", { name: "Approve Active rule" }),
    ).not.toBeInTheDocument();
    fireEvent.click(approve);
    expect(updateMutate).toHaveBeenCalledWith({ status: "active" });
  });

  it("disables Disable while its request is pending", async () => {
    updatePending = true;
    listData = {
      rules: [
        { ruleId: "c3", name: "Active rule", kind: "rule", status: "active" },
      ],
    };
    renderPage();
    const disable = await screen.findByTestId("rules-disable-btn");
    expect(disable).toSatisfy(isUnavailable);
  });

  it("names the rule in each row action's accessible name and describes it with the hint", async () => {
    listData = {
      rules: [
        { ruleId: "c3", name: "Amount rule", kind: "rule", status: "active" },
        {
          ruleId: "p1",
          name: "Date rule",
          kind: "rule",
          status: "pending_review",
        },
      ],
    };
    renderPage();
    const disable = await screen.findByRole("button", {
      name: "Disable Amount rule",
    });
    expect(
      screen.getByRole("button", { name: "Delete Amount rule" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve Date rule" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Edit Date rule" }),
    ).toBeInTheDocument();
    const hint = document.getElementById(
      disable.getAttribute("aria-describedby") ?? "",
    );
    expect(hint?.textContent).toContain(
      "stops being applied the next time you Publish",
    );
  });

  it.each(["loading", "error"] as const)(
    "keeps Publish disabled while the rules list is %s",
    async (state) => {
      listState = state;
      renderPage();
      const publishBtn = (await screen.findByText("Publish")).closest(
        "button",
      )!;
      expect(publishBtn).toSatisfy(isUnavailable);
      fireEvent.click(publishBtn);
      expect(publishMutate).not.toHaveBeenCalled();
    },
  );

  it("says the 0-Active publish also removes rules published before the Rules page", async () => {
    renderPage();
    fireEvent.click((await screen.findByText("Publish")).closest("button")!);
    const modal = await screen.findByTestId("rules-publish-clear-modal");
    expect(modal.textContent).toContain(
      "including rules published before the Rules page existed",
    );
  });

  it("shows the inference warnings in the page language", async () => {
    inferJobData = {
      status: "COMPLETED",
      inferredCount: 0,
      warnings: [
        "3 property/properties were skipped — the inference step could not derive a usable rule for them.",
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Infer from ontology"));
    const alert = await screen.findByTestId("rules-infer-complete");
    // Routed through the catalogue (the English locale renders the key).
    expect(alert.textContent).toContain(
      "3 property/properties were skipped — the inference step could not derive a usable rule for them.",
    );
  });

  it("dismisses the 'Inference complete' alert when its close icon is clicked", async () => {
    // Regression: the alert was `dismissible` (renders an X) but had no
    // onDismiss/state, so clicking X did nothing — the alert re-rendered off
    // job status. Now dismissal hides it for the current job.
    // inferMutateAsync resolves { jobId: "j1" }; the completed job data is
    // keyed to that id (dismissal compares dismissedInferJobId === inferJobId).
    inferJobData = { status: "COMPLETED", inferredCount: 3 };
    renderPage();
    fireEvent.click(await screen.findByText("Infer from ontology"));
    const msg =
      "Inference complete — 3 rule(s) added. Review the pending rules below.";
    expect(await screen.findByText(msg)).toBeInTheDocument();

    // The dismiss control now carries an accessible name (dismissAriaLabel).
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(screen.queryByText(msg)).toBeNull());
  });

  it("shows an INFO banner and disables Infer when a fresh namespace has no ontology", async () => {
    ontologyData = []; // no ontology at all
    listData = { rules: [] }; // clean slate
    renderPage();
    const banner = await screen.findByTestId("rules-no-ontology-banner");
    expect(banner.textContent).toContain("No ontology published yet");
    expect(banner.textContent).toContain("won't be enforced");
    // Infer is impossible without a schema → disabled. Clicking must not fire.
    const inferBtn = screen.getByText("Infer from ontology").closest("button")!;
    expect(inferBtn).toSatisfy(isUnavailable);
    fireEvent.click(inferBtn);
    expect(inferMutateAsync).not.toHaveBeenCalled();
  });

  it("shows the ontology-deleted WARNING only when an ontology was deleted", async () => {
    ontologyData = []; // ontology removed...
    listData = {
      // ...and the store says so (its rules were cleared on delete)
      ontologyRemoved: true,
      rules: [
        {
          ruleId: "c1",
          name: "Orphaned rule",
          kind: "constraint",
          source: "user_added",
          status: "active",
          description: "d",
        },
      ],
    };
    renderPage();
    const banner = await screen.findByTestId("rules-no-ontology-banner");
    expect(banner.textContent).toContain(
      "This namespace's ontology was deleted",
    );
    expect(banner.textContent).toContain("were removed when its last ontology");
    // Publish is blocked (no ontology to compile against) even though a rule
    // is Active.
    const publishBtn = screen.getByText("Publish").closest("button")!;
    expect(publishBtn).toSatisfy(isUnavailable);
  });

  it("treats an ontology in 'deleting' status as not published", async () => {
    ontologyData = [{ ontologyId: "o1", status: "deleting" }];
    listData = { rules: [] };
    renderPage();
    // A tearing-down ontology is not usable → banner shows, Infer disabled.
    expect(
      await screen.findByTestId("rules-no-ontology-banner"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Infer from ontology").closest("button")!,
    ).toSatisfy(isUnavailable);
  });

  it("shows no banner and enables Infer when a usable ontology exists", async () => {
    ontologyData = [{ ontologyId: "o1", status: "ready" }];
    renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("rules-section")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("rules-no-ontology-banner")).toBeNull();
    expect(
      screen.getByText("Infer from ontology").closest("button")!,
    ).not.toSatisfy(isUnavailable);
  });

  it("surfaces an error Alert when publishing rules fails", async () => {
    // A rejected mutation must not fail silently — the user sees a dismissible
    // error, not a no-op button click.
    publishIsError = true;
    renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("rules-section")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("rules-publish-error")).toBeInTheDocument();
    expect(
      screen.getByText("Couldn't publish rules. Please try again."),
    ).toBeInTheDocument();
  });

  // --- Import async-flow UX: status reminder + partial-failure handling.
  it("shows a 'working' status while an import job is still running", async () => {
    // The document path resolves at 202 "pending"; the modal must stay open and
    // show progress instead of closing with the background job's outcome hidden.
    importJobData = { status: "IN_PROGRESS" };
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    expect(
      await screen.findByText(
        "Extracting rules from the file — this can take a moment…",
      ),
    ).toBeInTheDocument();
  });

  it("shows imported count + warnings when an import job completes", async () => {
    importJobData = {
      status: "COMPLETED",
      importedCount: 4,
      warnings: ["2 rule(s) already present were skipped (unchanged)."],
    };
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    const ok = await screen.findByTestId("rules-import-success");
    expect(ok).toBeInTheDocument();
    expect(
      screen.getByText(
        "Imported 4 rule(s) — review them below before publishing.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("2 rule(s) already present were skipped (unchanged)."),
    ).toBeInTheDocument();
  });

  it("warns, not celebrates, when an import brought in no rules and says why", async () => {
    importJobData = {
      status: "COMPLETED",
      importedCount: 0,
      warnings: [
        "No text could be read from this document. A scanned PDF has no text layer; export it with text, or paste the text into a .txt or .md file.",
      ],
    };
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    const note = await screen.findByTestId("rules-import-success");
    expect(note.querySelector('[class*="type-warning"]')).not.toBeNull();
  });

  it("shows the green banner when rules were imported", async () => {
    importJobData = { status: "COMPLETED", importedCount: 2, warnings: [] };
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    const note = await screen.findByTestId("rules-import-success");
    expect(note.querySelector('[class*="type-success"]')).not.toBeNull();
  });

  it("moves keyboard focus to Close when an import job ends", async () => {
    // Import disables itself while it runs, so focus would otherwise fall out of
    // the dialog and Escape would no longer reach it.
    importJobData = { status: "COMPLETED", importedCount: 1, warnings: [] };
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    await screen.findByTestId("rules-import-success");
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "Close" }),
      ),
    );
  });

  it("surfaces the error when an import job fails in the background", async () => {
    // A failed async extraction used to be invisible (modal closed on the 202).
    // Now the poller's terminal "failed" status renders the job error.
    importJobData = {
      status: "FAILED",
      error: "could not parse uploaded file",
    };
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    const err = await screen.findByTestId("rules-import-failed");
    expect(err).toBeInTheDocument();
    expect(
      screen.getByText("could not parse uploaded file"),
    ).toBeInTheDocument();
  });

  // --- Poll-cap dead-end. A job that never reaches a terminal
  // state before the poll cap must stop spinning and offer a manual re-rule.
  it("shows a 'still working' notice with 'Check again' when import polling is exhausted", async () => {
    importJobData = { status: "IN_PROGRESS" };
    importPollExhausted = true;
    renderPage();
    fireEvent.click((await screen.findAllByText("Import rules"))[0]);
    const stalled = await screen.findByTestId("rules-import-stalled");
    expect(stalled).toBeInTheDocument();
    // The endless loader is gone.
    expect(
      screen.queryByText(
        "Extracting rules from the file — this can take a moment…",
      ),
    ).toBeNull();
    // "Check again" re-polls the job.
    fireEvent.click(screen.getByText("Check again"));
    expect(importRefetch).toHaveBeenCalledTimes(1);
  });

  it("shows a 'still working' notice with 'Check again' when infer polling is exhausted", async () => {
    inferJobData = { status: "IN_PROGRESS" };
    inferPollExhausted = true;
    renderPage();
    const stalled = await screen.findByTestId("rules-infer-stalled");
    expect(stalled).toBeInTheDocument();
    fireEvent.click(screen.getByText("Check again"));
    expect(inferRefetch).toHaveBeenCalledTimes(1);
  });

  // --- Infer partial/zero-result feedback (parity with import).
  it("shows the count when inference adds rules", async () => {
    inferJobData = { status: "COMPLETED", inferredCount: 3, warnings: [] };
    renderPage();
    // Kick off a job so inferJobId is set (dismissal/render is keyed to it).
    fireEvent.click(await screen.findByText("Infer from ontology"));
    const done = await screen.findByTestId("rules-infer-complete");
    expect(done).toBeInTheDocument();
    expect(
      screen.getByText(
        "Inference complete — 3 rule(s) added. Review the pending rules below.",
      ),
    ).toBeInTheDocument();
  });

  it("shows distinct copy (not a bare '0 added') when inference adds nothing", async () => {
    inferJobData = {
      status: "COMPLETED",
      inferredCount: 0,
      warnings: [
        "No rules could be inferred from the ontology schema — its properties carry no datatype, cardinality or range information to turn into rules. Author rules directly or import them from a file instead.",
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Infer from ontology"));
    const done = await screen.findByTestId("rules-infer-complete");
    expect(done).toBeInTheDocument();
    expect(
      screen.getByText("Inference complete — no new rules were added."),
    ).toBeInTheDocument();
    // The backend advisory is surfaced verbatim.
    expect(screen.getByText(/No rules could be inferred/)).toBeInTheDocument();
  });

  it("renders infer warnings alongside a partial result", async () => {
    inferJobData = {
      status: "COMPLETED",
      inferredCount: 2,
      warnings: [
        "1 property/properties were skipped — the inference step could not derive a usable rule for them.",
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Infer from ontology"));
    expect(
      await screen.findByTestId("rules-infer-complete"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Inference complete — 2 rule(s) added. Review the pending rules below.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/1 property\/properties were skipped/),
    ).toBeInTheDocument();
  });

  // ── Authoring-time dry-run: "Validate pending against data" ──
  const PENDING = {
    ruleId: "c1",
    name: "Amount<=100",
    kind: "constraint",
    status: "pending_review",
  };

  it("disables 'Validate pending against data' when nothing is pending", async () => {
    listData = { rules: [] };
    renderPage();
    const btn = await screen.findByTestId("rules-dry-run-btn");
    expect(btn).toSatisfy(isUnavailable);
  });

  it("disables 'Validate pending against data' when no ontology is published", async () => {
    listData = { rules: [PENDING] };
    ontologyData = [];
    renderPage();
    const btn = await screen.findByTestId("rules-dry-run-btn");
    expect(btn).toSatisfy(isUnavailable);
  });

  it("kicks off a batch dry-run (no ruleId) when there are pending rules", async () => {
    listData = { rules: [PENDING] };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    expect(dryRunMutateAsync).toHaveBeenCalledTimes(1);
  });

  it("lists violations with a sample size and example offenders", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = {
      status: "completed",
      results: [
        {
          ruleId: "c1",
          name: "Amount<=100",
          kind: "constraint",
          sampleSize: 50,
          status: "violations",
          violationCount: 3,
          examples: [
            {
              focusNode: "ind:claim-7",
              shapeUri: "s#Shape",
              message: "above the allowed maximum",
            },
          ],
        },
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    const done = await screen.findByTestId("rules-dry-run-complete");
    expect(done).toBeInTheDocument();
    // "sample of N" framing — never implies a full-population guarantee.
    expect(
      screen.getByText(/3 violation\(s\) in a sample of 50 instance\(s\)/),
    ).toBeInTheDocument();
    expect(screen.getByText("ind:claim-7")).toBeInTheDocument();
  });

  it("shows a bare success ONLY when every rule conforms", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = {
      status: "completed",
      results: [
        {
          ruleId: "c1",
          name: "Amount<=100",
          kind: "constraint",
          sampleSize: 50,
          status: "conforms",
          violationCount: 0,
        },
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    const done = await screen.findByTestId("rules-dry-run-complete");
    // Cloudscape renders the alert type into an aria label / class; assert the
    // conforms copy is present and it explicitly says "sample" (not "all good").
    expect(done).toBeInTheDocument();
    expect(
      screen.getByText(/found no violations \(validated against a sample/),
    ).toBeInTheDocument();
  });

  it("surfaces not_evaluable honestly (never a silent pass)", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = {
      status: "completed",
      results: [
        {
          ruleId: "c1",
          name: "Amount<=100",
          kind: "constraint",
          sampleSize: 0,
          status: "not_evaluable",
          reason: "no_data",
        },
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    expect(
      await screen.findByTestId("rules-dry-run-not-evaluable"),
    ).toBeInTheDocument();
  });

  it("reports a description-only rule as having no runnable definition, not as no data", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = {
      status: "completed",
      results: [
        {
          ruleId: "c1",
          name: "Order must have an id",
          kind: "constraint",
          sampleSize: 0,
          status: "not_evaluable",
          reason: "no_definition",
        },
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    expect(
      await screen.findByTestId("rules-dry-run-no-definition"),
    ).toHaveTextContent("1 rule(s) have no runnable definition yet");
    expect(
      screen.queryByTestId("rules-dry-run-not-evaluable"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("rules-dry-run-errored"),
    ).not.toBeInTheDocument();
  });

  it("surfaces a could-not-run (error) result as unchanged, not a pass", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = {
      status: "completed",
      results: [
        {
          ruleId: "c1",
          name: "Amount<=100",
          kind: "constraint",
          sampleSize: 0,
          status: "error",
          reason: "validator_error",
        },
      ],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    expect(
      await screen.findByTestId("rules-dry-run-errored"),
    ).toBeInTheDocument();
  });

  it("explains an empty dry-run run rather than reading as success", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = {
      status: "completed",
      results: [],
      warnings: ["No pending Rules to validate."],
    };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    const done = await screen.findByTestId("rules-dry-run-complete");
    expect(done).toBeInTheDocument();
    expect(
      screen.getByText("No pending Rules to validate."),
    ).toBeInTheDocument();
  });

  it("surfaces a background dry-run failure", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = { status: "failed", error: "Neptune unavailable" };
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    expect(
      await screen.findByTestId("rules-dry-run-failed"),
    ).toBeInTheDocument();
    expect(screen.getByText("Neptune unavailable")).toBeInTheDocument();
  });

  it("shows a 'still working' notice with re-poll when dry-run polling is exhausted", async () => {
    listData = { rules: [PENDING] };
    dryRunJobData = { status: "running" };
    dryRunPollExhausted = true;
    renderPage();
    fireEvent.click(await screen.findByText("Validate pending against data"));
    const stalled = await screen.findByTestId("rules-dry-run-stalled");
    expect(stalled).toBeInTheDocument();
    fireEvent.click(within(stalled).getByText("Check again"));
    expect(dryRunRefetch).toHaveBeenCalled();
  });
});
