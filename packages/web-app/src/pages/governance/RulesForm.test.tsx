// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RulesForm — the "Describe & generate" (NL authoring) affordance. The
 * use-rules hooks are mocked; this proves Generate calls useDraftRule with the
 * typed body, drops the returned Turtle into the editable box, and renders the
 * localized (code-based) warning copy.
 */
import {
  render,
  screen,
  cleanup,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, afterEach } from "vitest";
import { RulesForm } from "./RulesForm";
import { LocaleProvider } from "../../i18n/LocaleProvider";
import { ApiError } from "@components/ApiClientProvider";

vi.mock("@api-hooks/use-namespace", () => ({
  useNamespace: () => ({ name: "My Namespace", isLoading: false }),
}));
vi.mock("@api-hooks/use-breadcrumb-trail", () => ({
  useBreadcrumbTrail: () => {},
}));
// The class picker lists the namespace ontology's classes.
vi.mock("@api-hooks/use-graph-classes", () => ({
  useGraphClasses: () => ({
    data: {
      pages: [
        {
          hits: [
            {
              uri: "http://example.org/insurance#Claim",
              label: "Claim",
              kind: "class",
              graph_uris: [],
            },
          ],
          total_count: 1,
        },
      ],
    },
    isLoading: false,
    isSuccess: true,
    hasNextPage: false,
  }),
}));

const draftMutateAsync = vi.fn();
const createMutateAsync = vi.fn().mockResolvedValue({ rule: {} });
const updateMutateAsync = vi.fn().mockResolvedValue({ rule: {} });
const updateReset = vi.fn();
let updateError: Error | null = null;
let createError: Error | null = null;
// Mutable so an edit-mode test can supply an existing rule (e.g. an inferred
// rule with a spec but no turtle). Defaults to create mode (undefined).
let getRuleData: { rule: Record<string, unknown> } | undefined = undefined;
// Mutable compiled-TTL response for the edit-as-SHACL path (GetRuleTurtle).
let getRuleTurtleState: {
  data?: { turtle: string };
  isLoading: boolean;
  isError: boolean;
} = { data: undefined, isLoading: false, isError: false };

vi.mock("@api-hooks/use-rules", () => ({
  useGetRule: () => ({
    data: getRuleData,
    refetch: async () => ({ data: getRuleData }),
  }),
  useGetRuleTurtle: () => getRuleTurtleState,
  useCreateRule: () => ({
    mutateAsync: createMutateAsync,
    isPending: false,
    error: createError,
  }),
  useUpdateRule: () => ({
    mutateAsync: updateMutateAsync,
    reset: updateReset,
    isPending: false,
    error: updateError,
  }),
  useDraftRule: () => ({
    mutateAsync: draftMutateAsync,
    isPending: false,
    error: null,
  }),
}));

function renderForm() {
  const qc = new QueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <LocaleProvider>
        <MemoryRouter
          initialEntries={["/namespaces/ns1/governance/rules/new?kind=rule"]}
        >
          <Routes>
            <Route
              path="/namespaces/:namespaceId/governance/rules/new"
              element={<RulesForm />}
            />
          </Routes>
        </MemoryRouter>
      </LocaleProvider>
    </QueryClientProvider>,
  );
}

function editFormTree(qc: QueryClient, ruleId = "c1") {
  return (
    <QueryClientProvider client={qc}>
      <LocaleProvider>
        <MemoryRouter
          initialEntries={[`/namespaces/ns1/governance/rules/${ruleId}/edit`]}
        >
          <Routes>
            <Route
              path="/namespaces/:namespaceId/governance/rules/:ruleId/edit"
              element={<RulesForm />}
            />
          </Routes>
        </MemoryRouter>
      </LocaleProvider>
    </QueryClientProvider>
  );
}

function renderEditForm(ruleId = "c1") {
  const qc = new QueryClient();
  const view = render(editFormTree(qc, ruleId));
  return {
    ...view,
    rerenderSame: () => view.rerender(editFormTree(qc, ruleId)),
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  getRuleData = undefined;
  updateError = null;
  getRuleTurtleState = { data: undefined, isLoading: false, isError: false };
});

describe("RulesForm — Describe & generate", () => {
  it("calls useDraftRule with the NL body and fills the Turtle box", async () => {
    draftMutateAsync.mockResolvedValueOnce({
      spec: {},
      turtle: "ex:Shape a sh:NodeShape .",
      enforceable: true,
      warnings: [],
      modelId: "us.anthropic.claude-opus-5-5",
    });
    renderForm();

    const prompt = screen.getByPlaceholderText(
      "e.g. the resolved date must be on or after the filed date",
    );
    fireEvent.change(prompt, {
      target: { value: "resolved date on or after filed date" },
    });
    fireEvent.click(screen.getByTestId("rules-form-generate"));

    await waitFor(() => expect(draftMutateAsync).toHaveBeenCalledTimes(1));
    // The UI follows the existing pattern: it does NOT let the user pick a
    // drafting model — the server defaults it (BEDROCK_RULE_MODEL_ID). So the
    // request body carries no modelId, and no Model picker is rendered.
    expect(draftMutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        description: "resolved date on or after filed date",
      }),
    );
    expect(draftMutateAsync.mock.calls[0][0]).not.toHaveProperty("modelId");
    expect(screen.queryByText("Model")).toBeNull();
    // Generated SHACL lands in the editable Turtle textarea.
    await waitFor(() =>
      expect(
        screen.getByDisplayValue("ex:Shape a sh:NodeShape ."),
      ).toBeInTheDocument(),
    );
  });

  it("shows one concept — no Constraint/Rule picker or jargon blurb", () => {
    renderForm();
    // The old kind picker + its labels are gone.
    expect(screen.queryByText("Kind")).toBeNull();
    expect(
      screen.queryByText(/validates a relationship across fields or rows/),
    ).toBeNull();
    // The jargon-free helper is present instead.
    expect(
      screen.getByText(/A rule is something your data must follow/),
    ).toBeInTheDocument();
  });

  it("does not show any Enforceable/Advisory type badge (removed — blocking is a global policy, not a per-rule label)", () => {
    renderForm();
    expect(screen.queryByText("Enforceable")).toBeNull();
    expect(screen.queryByText("Advisory")).toBeNull();
    // Switch to the manual authoring tab and type hand-written SHACL — this
    // must NOT introduce any such badge either.
    fireEvent.click(screen.getByRole("tab", { name: "Edit the rule (SHACL)" }));
    const ttl = screen
      .getByTestId("rules-form-turtle")
      .querySelector("textarea")!;
    fireEvent.change(ttl, {
      target: { value: "ex:S a sh:NodeShape ; sh:targetClass ex:Claim ." },
    });
    expect(screen.queryByText("Enforceable")).toBeNull();
    expect(screen.queryByText("Advisory")).toBeNull();
  });

  it("offers two authoring tabs, defaulting to Describe & generate", () => {
    renderForm();
    const genTab = screen.getByRole("tab", { name: "Describe & generate" });
    expect(genTab).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("tab", { name: "Edit the rule (SHACL)" }),
    ).toBeInTheDocument();
    // The NL prompt (generate tab) is visible by default; the Turtle box
    // (manual tab) is not rendered until its tab is selected.
    expect(screen.getByTestId("rules-form-nl-prompt")).toBeInTheDocument();
    expect(screen.queryByTestId("rules-form-turtle")).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Edit the rule (SHACL)" }));
    expect(screen.getByTestId("rules-form-turtle")).toBeInTheDocument();
  });

  it("persists the generated structured spec on save even with an EMPTY Turtle box", async () => {
    // The common case: the generator returns a compilable spec and no raw
    // turtle. The spec must be persisted on save — not silently dropped — so
    // the backend can compile it into the published artifact.
    draftMutateAsync.mockResolvedValueOnce({
      spec: { property_name: "resolvedDate", constraint_type: "custom" },
      turtle: null,
      enforceable: true,
      warnings: [],
      modelId: "us.anthropic.claude-opus-5-5",
    });
    renderForm();
    fireEvent.change(
      screen.getByPlaceholderText(
        "e.g. the resolved date must be on or after the filed date",
      ),
      { target: { value: "resolved date on or after filed date" } },
    );
    fireEvent.click(screen.getByTestId("rules-form-generate"));
    await waitFor(() => expect(draftMutateAsync).toHaveBeenCalledTimes(1));
    // No turtle was generated → we stay on the generate tab and the Turtle box
    // is not rendered. The structured spec must still be persisted on save.
    expect(screen.queryByTestId("rules-form-turtle")).toBeNull();

    // Saving must carry the structured spec through (else it persists empty).
    fireEvent.change(
      screen.getByPlaceholderText(/e.g. Claim must have a claim ID/i),
      {
        target: { value: "My rule" },
      },
    );
    fireEvent.click(screen.getByTestId("rules-form-submit"));
    await waitFor(() => expect(createMutateAsync).toHaveBeenCalledTimes(1));
    expect(createMutateAsync.mock.calls[0][0]).toMatchObject({
      spec: { property_name: "resolvedDate", constraint_type: "custom" },
    });
  });

  it("renders the localized (code-based) draft warning", async () => {
    draftMutateAsync.mockResolvedValueOnce({
      spec: null,
      turtle: null,
      enforceable: false,
      warnings: [
        { code: "advisory_no_shacl", message: "raw engine fallback — ignored" },
      ],
      modelId: "us.anthropic.claude-opus-5-5",
    });
    renderForm();

    fireEvent.change(
      screen.getByPlaceholderText(
        "e.g. the resolved date must be on or after the filed date",
      ),
      { target: { value: "something unmappable" } },
    );
    fireEvent.click(screen.getByTestId("rules-form-generate"));

    // No Enforceable/Advisory badge is rendered any more.
    await waitFor(() =>
      expect(
        screen.getByTestId("rules-form-draft-warning"),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByText("Advisory")).toBeNull();
    expect(screen.queryByText("Enforceable")).toBeNull();
    // The UI renders the localized code copy, NOT the raw engine fallback.
    const warning = screen.getByTestId("rules-form-draft-warning");
    expect(warning.textContent).toContain("recorded as a note only");
    expect(warning.textContent).not.toContain("raw engine fallback");
  });
});

describe("RulesForm — spec-based (inferred) rule edited as SHACL", () => {
  const inferredRule = {
    ruleId: "c1",
    name: "Claim must have an ID",
    status: "pending_review",
    source: "llm_inferred",
    description: "",
    turtle: "",
    spec: {
      property_name: "claim_claimId",
      constraint_type: "minCount",
      params: { min_exclusive: 0 },
    },
  };

  it("compiles the spec to a single editable SHACL box — no Tabs, no params editor", async () => {
    // Inferred rules store a structured spec but no materialized turtle.
    // the engine compiles the spec to Turtle on open; the user edits the SHACL
    // directly. There are no authoring Tabs and no generic key/value editor.
    getRuleData = { rule: inferredRule };
    getRuleTurtleState = {
      data: {
        turtle:
          "@prefix sh: <http://www.w3.org/ns/shacl#> .\nex:Shape a sh:NodeShape .",
      },
      isLoading: false,
      isError: false,
    };
    renderEditForm();

    // The compiled SHACL lands in the single editable textarea…
    await waitFor(() =>
      expect(screen.getByTestId("rules-form-turtle")).toBeInTheDocument(),
    );
    const ta = screen
      .getByTestId("rules-form-turtle")
      .querySelector("textarea")!;
    expect(ta.value).toContain("sh:NodeShape");

    // …the old params editor is gone (no duplicate Property, no add-param)…
    expect(screen.queryByTestId("rules-params-editor")).toBeNull();
    expect(screen.queryByTestId("rules-param-add")).toBeNull();
    // …and authoring Tabs are not offered for a spec-based rule.
    expect(screen.queryByText("Describe & generate")).toBeNull();
    expect(screen.queryByText("Edit the rule (SHACL)")).toBeNull();
  });

  it("shows a compiling placeholder until the TTL arrives", () => {
    getRuleData = { rule: inferredRule };
    getRuleTurtleState = { data: undefined, isLoading: true, isError: false };
    renderEditForm();
    expect(
      screen.getByText("Compiling the rule definition…"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("rules-form-turtle")).toBeNull();
  });

  it("surfaces a compile error (e.g. no published ontology)", () => {
    getRuleData = { rule: inferredRule };
    getRuleTurtleState = { data: undefined, isLoading: false, isError: true };
    renderEditForm();
    expect(
      screen.getByText(/Couldn't compile this rule to SHACL/i),
    ).toBeInTheDocument();
  });

  it("on save, persists the edited Turtle and CLEARS the spec (spec: null)", async () => {
    // Core guarantee: the edited Turtle becomes the source of truth, so the
    // now-superseded spec is dropped (sent as null) — else publish would
    // recompile from the stale spec and silently discard the hand edits.
    getRuleData = { rule: inferredRule };
    getRuleTurtleState = {
      data: { turtle: "ex:Shape a sh:NodeShape ." },
      isLoading: false,
      isError: false,
    };
    renderEditForm();

    const ta = (await screen.findByTestId("rules-form-turtle")).querySelector(
      "textarea",
    )!;
    fireEvent.change(ta, {
      target: { value: "ex:Shape2 a sh:NodeShape ; sh:targetClass ex:Claim ." },
    });

    fireEvent.click(screen.getByTestId("rules-form-submit"));
    await waitFor(() => expect(updateMutateAsync).toHaveBeenCalled());
    const sent = updateMutateAsync.mock.calls[0][0];
    expect(sent.turtle).toContain("ex:Shape2");
    expect(sent.spec).toBeNull();
  });

  it("keeps the two-tab authoring layout when the rule already HAS turtle", async () => {
    getRuleData = {
      rule: {
        ruleId: "c2",
        name: "Custom shape",
        status: "active",
        source: "user_added",
        description: "",
        turtle: "ex:Shape a sh:NodeShape .",
        spec: {},
      },
    };
    renderEditForm("c2");

    // A turtle-bearing rule keeps the manual tab (now relabeled).
    fireEvent.click(await screen.findByText("Edit the rule (SHACL)"));
    await waitFor(() =>
      expect(screen.getByTestId("rules-form-turtle")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("rules-params-editor")).toBeNull();
  });
});

describe("RulesForm — class picker", () => {
  it("warns on a class the namespace ontology doesn't have", async () => {
    renderForm();
    const field = screen.getByTestId("rules-form-class");
    const input = field.querySelector("input")!;
    fireEvent.change(input, {
      target: { value: "http://example.org/insurance#Policy" },
    });
    expect(
      await screen.findByText(/has no such class, so the rule won't fire/),
    ).toBeInTheDocument();
    fireEvent.change(input, {
      target: { value: "http://example.org/insurance#Claim" },
    });
    expect(screen.queryByText(/has no such class/)).toBeNull();
  });
});

describe("RulesForm — an edit made from an out-of-date copy", () => {
  const loaded = {
    ruleId: "c1",
    name: "Premium positive",
    status: "active",
    source: "user_added",
    description: "Premium must be positive",
    turtle: "ex:S a sh:NodeShape .",
    updatedAt: "2026-11-20T15:00:00+00:00",
  };

  it("sends the updatedAt it loaded when saving", async () => {
    getRuleData = { rule: loaded };
    renderEditForm();
    await waitFor(() =>
      expect(screen.getByDisplayValue("Premium positive")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByTestId("rules-form-submit"));
    await waitFor(() => expect(updateMutateAsync).toHaveBeenCalled());
    expect(updateMutateAsync.mock.calls[0][0].expectedUpdatedAt).toBe(
      "2026-11-20T15:00:00+00:00",
    );
  });

  it("keeps the steward's edits when the rule is refetched, until Reload", async () => {
    getRuleData = { rule: loaded };
    const view = renderEditForm();
    const nameInput = (await screen.findByDisplayValue(
      "Premium positive",
    )) as HTMLInputElement;
    fireEvent.change(nameInput, { target: { value: "My edit" } });
    // Someone else saves; the refetch brings a newer version.
    getRuleData = {
      rule: {
        ...loaded,
        name: "Their edit",
        updatedAt: "2026-11-20T15:05:00+00:00",
      },
    };
    updateError = new ApiError(
      409,
      "rule_changed",
      "This rule was changed by someone else since you opened it. Reload it to see the latest version.",
    );
    view.rerenderSame();
    expect(screen.getByDisplayValue("My edit")).toBeInTheDocument();
    expect(screen.getAllByTestId("rules-form-stale")[0].textContent).toBe(
      "This rule was changed by someone else since you opened it. Reload it to see the latest version.",
    );
    fireEvent.click(screen.getAllByTestId("rules-form-reload")[0]);
    await waitFor(() =>
      expect(screen.getByDisplayValue("Their edit")).toBeInTheDocument(),
    );
    expect(updateReset).toHaveBeenCalled();
  });

  it("shows the newer version a refetch brings when nothing was edited", async () => {
    // Reopening a just-saved rule: the cached copy renders first, then the refetch.
    getRuleData = { rule: loaded };
    const view = renderEditForm();
    await screen.findByDisplayValue("Premium positive");
    getRuleData = {
      rule: {
        ...loaded,
        name: "Saved version",
        updatedAt: "2026-11-20T15:05:00+00:00",
      },
    };
    view.rerenderSame();
    await waitFor(() =>
      expect(screen.getByDisplayValue("Saved version")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByTestId("rules-form-submit"));
    await waitFor(() => expect(updateMutateAsync).toHaveBeenCalled());
    expect(updateMutateAsync.mock.calls[0][0].expectedUpdatedAt).toBe(
      "2026-11-20T15:05:00+00:00",
    );
  });

  it("shows a name clash 409 as the server's reason, not the reload message", () => {
    getRuleData = { rule: loaded };
    updateError = new ApiError(409, "", "a Rule named 'x' already exists");
    renderEditForm();
    expect(screen.queryByTestId("rules-form-stale")).toBeNull();
    expect(
      screen.getByText("a Rule named 'x' already exists"),
    ).toBeInTheDocument();
  });
});

describe("RulesForm — a newer version while the SHACL tab holds unsaved edits", () => {
  const withTurtle = {
    ruleId: "c1",
    name: "Premium positive",
    status: "active",
    source: "user_added",
    description: "Premium must be positive",
    turtle: "ex:S a sh:NodeShape .",
    updatedAt: "2026-11-20T15:00:00+00:00",
  };

  it("keeps the edited Turtle, says the rule changed, and saves with the version it began from", async () => {
    getRuleData = { rule: withTurtle };
    updateError = null;
    const view = renderEditForm();
    fireEvent.click(await screen.findByText("Edit the rule (SHACL)"));
    const box = within(
      await screen.findByTestId("rules-form-turtle"),
    ).getByRole("textbox") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "ex:Mine a sh:NodeShape ." } });

    // A refetch (for example on window focus) brings a newer version.
    getRuleData = {
      rule: {
        ...withTurtle,
        turtle: "ex:Theirs a sh:NodeShape .",
        updatedAt: "2026-11-20T15:05:00+00:00",
      },
    };
    view.rerenderSame();

    expect(box.value).toBe("ex:Mine a sh:NodeShape .");
    expect(screen.getByTestId("rules-form-changed")).toHaveTextContent(
      "This rule changed since you opened it.",
    );
    fireEvent.click(screen.getByTestId("rules-form-submit"));
    await waitFor(() => expect(updateMutateAsync).toHaveBeenCalled());
    expect(updateMutateAsync.mock.calls.at(-1)?.[0].expectedUpdatedAt).toBe(
      "2026-11-20T15:00:00+00:00",
    );
  });

  it("shows no notice when the rule is unchanged", async () => {
    getRuleData = { rule: withTurtle };
    renderEditForm();
    await screen.findByDisplayValue("Premium positive");
    expect(screen.queryByTestId("rules-form-changed")).toBeNull();
  });
});

describe("RulesForm — a 404 when creating a rule", () => {
  it("does not say the rule was deleted by someone else", () => {
    getRuleData = undefined;
    createError = new ApiError(404, "", "namespace not found");
    renderForm();
    expect(screen.queryByText(/deleted by someone else/)).toBeNull();
    createError = null;
  });
});

describe("RulesForm — a newer version while a spec-based rule's SHACL is edited", () => {
  it("keeps the edited compiled Turtle and says the rule changed", async () => {
    const rule = {
      ruleId: "c1",
      name: "Claim must have an ID",
      status: "pending_review",
      source: "llm_inferred",
      description: "",
      turtle: "",
      spec: { property_name: "claim_claimId", constraint_type: "required" },
      updatedAt: "2026-11-20T15:00:00+00:00",
    };
    getRuleData = { rule };
    getRuleTurtleState = {
      data: { turtle: "ex:Compiled a sh:NodeShape ." },
      isLoading: false,
      isError: false,
    };
    updateError = null;
    const view = renderEditForm();
    const box = (await screen.findByTestId("rules-form-turtle")).querySelector(
      "textarea",
    )!;
    await waitFor(() => expect(box.value).toContain("ex:Compiled"));
    fireEvent.change(box, { target: { value: "ex:Mine a sh:NodeShape ." } });

    getRuleData = {
      rule: {
        ...rule,
        name: "Theirs",
        updatedAt: "2026-11-20T15:05:00+00:00",
      },
    };
    view.rerenderSame();

    expect(box.value).toBe("ex:Mine a sh:NodeShape .");
    expect(
      screen.getByDisplayValue("Claim must have an ID"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("rules-form-changed")).toBeInTheDocument();
  });
});
