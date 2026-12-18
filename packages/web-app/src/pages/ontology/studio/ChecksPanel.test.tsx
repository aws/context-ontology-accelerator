// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  act,
  render,
  screen,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import type {
  ProposalValidationFinding,
  ProposalValidationJob,
} from "../../../services/ontology-engine";
import type {
  StudioChecks,
  StudioStructuredCheck,
  StudioStructuredGroup,
} from "../../../services/studio";
import { formatAppMessage } from "../../../i18n/appMessages";
import summaryCases from "@test-fixtures/studio-checks-summary.json";
import {
  LocaleProvider,
  type AppTranslate,
} from "../../../i18n/LocaleProvider";
import {
  ChecksPanel,
  MAX_FAILED_POLLS,
  VALIDATION_POLL_MS,
  askAboutFindings,
  dataCounts,
  groupFindings,
  structuredCounts,
} from "./ChecksPanel";

const english: AppTranslate = (message, values) =>
  formatAppMessage("en", message, values);

const studio = vi.hoisted(() => ({ getStudioChecks: vi.fn() }));
const engine = vi.hoisted(() => ({
  validateProposal: vi.fn(),
  getProposalValidationJob: vi.fn(),
}));
vi.mock("../../../services/studio", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../services/studio")>()),
  getStudioChecks: (...a: unknown[]) => studio.getStudioChecks(...a),
}));
vi.mock("../../../services/ontology-engine", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../../../services/ontology-engine")
  >()),
  validateProposal: (...a: unknown[]) => engine.validateProposal(...a),
  getProposalValidationJob: (...a: unknown[]) =>
    engine.getProposalValidationJob(...a),
}));

const api = {} as ApiClient;
const ORDER = "http://e/o#Order";
const GHOST = "http://e/o#Ghost";

const CHECKS: StudioChecks = {
  revision: 4,
  instant: {
    findings: [
      {
        code: "DANGLING_RANGE",
        severity: "error",
        message:
          "The range of placed by is Ghost, which is not a class of the draft",
        iris: [GHOST, ORDER],
      },
      {
        code: "ISOLATED_CLASS",
        severity: "info",
        message: "Item has no relationship, parent or attribute",
        iris: ["http://e/o#Item"],
      },
    ],
    counts: { error: 1, warning: 0, info: 1 },
    truncated: false,
  },
  data: {
    tables: { checked: true, missing: ["orders"], error: null },
    metrics: { breaking: [], error: null },
  },
};

const NONE: StudioStructuredGroup = { count: 0, terms: [] };
const CLEAR: StudioStructuredCheck = {
  unmappedClasses: NONE,
  unmappedProperties: NONE,
  labelDiffers: NONE,
  multiTableClasses: NONE,
  mapsNoTable: false,
  error: null,
};
const PREMIUM = "http://e/o#PremiumCustomer";
const CUSTOMER = "http://e/o#Customer";

function withStructured(structured: StudioStructuredCheck): StudioChecks {
  return { ...CHECKS, structured };
}

function renderPanel(
  overrides: Partial<React.ComponentProps<typeof ChecksPanel>> = {},
) {
  const props = {
    apiClient: api,
    namespace: "ns",
    proposalId: "p-1",
    revision: 4,
    editable: true,
    onOpenTerm: vi.fn(),
    onAsk: vi.fn(),
    ...overrides,
  };
  return { props, ...render(<ChecksPanel {...props} />) };
}

const RUNNING: ProposalValidationJob = {
  job_id: "j-1",
  proposal_id: "p-1",
  status: "running",
  created_at: "",
};
const PASSED: ProposalValidationJob = {
  ...RUNNING,
  status: "completed",
  report: {
    job_id: "j-1",
    proposal_id: "p-1",
    passed: true,
    findings: [],
    tiers_run: ["1"],
    created_at: "",
  },
};

/** What the full validation says when its run was given no SHACL rules to check. */
const SHACL_NOT_CHECKED =
  "SHACL rules: not checked (no rules were given to this run)";
const OTHER_VALIDATORS: ProposalValidationFinding[] = [
  {
    validator: "consistency",
    tier: "tier1_blocking",
    severity: "info",
    code: "CONSISTENT",
    message: "The ontology is consistent",
  },
  {
    validator: "label_completeness",
    tier: "tier3_review",
    severity: "info",
    code: "MISSING_COMMENT",
    message: "Item has no rdfs:comment",
  },
  {
    validator: "structural_metrics",
    tier: "tier2_scoring",
    severity: "info",
    code: "LOW_ATTRIBUTE_RICHNESS",
    message: "Few attributes per class",
  },
];
const CONSISTENCY_ERROR: ProposalValidationFinding = {
  validator: "consistency",
  tier: "tier1_blocking",
  severity: "error",
  code: "INCONSISTENT",
  message: "The ontology is inconsistent",
};
const SHACL_PASS: ProposalValidationFinding = {
  validator: "shacl",
  tier: "tier1_blocking",
  severity: "info",
  code: "SHACL_PASS",
  message: "All SHACL shape constraints satisfied",
};

/** A completed validation with `findings`. */
function completed(
  findings: ProposalValidationFinding[],
  passed = true,
): ProposalValidationJob {
  return {
    ...RUNNING,
    status: "completed",
    report: {
      job_id: "j-1",
      proposal_id: "p-1",
      passed,
      findings,
      tiers_run: ["1"],
      created_at: "",
    },
  };
}

/** Advance fake timers inside act, so the state updates of the polls they fire are flushed. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function runButton(): HTMLButtonElement {
  return screen.getByRole("button", {
    name: "Run full validation",
  }) as HTMLButtonElement;
}

/** Disabled, or busy: Cloudscape marks a loading button aria-disabled. */
function isDisabled(button: HTMLButtonElement): boolean {
  return button.disabled || button.getAttribute("aria-disabled") === "true";
}

/**
 * Click Run full validation inside an async act. The started job is set when
 * validateProposal settles, after the click's own act: left to React's
 * scheduler, it and its poll timer could come after advance() has fixed its
 * window of fake time, and the poll would fall outside it.
 */
async function clickRun() {
  await act(async () => {
    fireEvent.click(runButton());
  });
}

/** Opens Full validation and starts it. */
async function runFullValidation() {
  await screen.findByText("Checks of revision 4");
  fireEvent.click(screen.getByText("Full validation"));
  await clickRun();
  expect(engine.validateProposal).toHaveBeenCalled();
}

describe("ChecksPanel", () => {
  beforeEach(() => {
    studio.getStudioChecks.mockReset().mockResolvedValue(CHECKS);
    engine.validateProposal.mockReset();
    engine.getProposalValidationJob.mockReset();
  });

  it("lists the findings and the data sections", async () => {
    renderPanel();
    expect(
      await screen.findByText(/which is not a class of the draft/),
    ).toBeTruthy();
    expect(screen.getByText("Checks of revision 4")).toBeTruthy();
    // The structural error and info, and the missing table.
    expect(screen.getByText("2 errors, 0 warnings, 1 info")).toBeTruthy();
    expect(screen.getByText(/Not in the source catalog: orders/)).toBeTruthy();
    expect(screen.getByText("No metric would break.")).toBeTruthy();
  });

  it("sums the lines of every section in one line, with no badge", async () => {
    studio.getStudioChecks.mockResolvedValue({
      revision: 4,
      instant: {
        findings: [
          {
            code: "DUPLICATE_LABEL",
            severity: "warning",
            message: "2 classes share the label 'Order'",
            iris: [ORDER, "http://e/o#Order2"],
          },
          {
            code: "MISSING_LABEL",
            severity: "warning",
            message: "Item has no label",
            iris: ["http://e/o#Item"],
          },
        ],
        counts: { error: 0, warning: 2, info: 0 },
        truncated: false,
      },
      structured: {
        ...CLEAR,
        unmappedProperties: { count: 1, terms: [] },
        unmappedClasses: { count: 2, terms: [] },
        labelDiffers: { count: 1, terms: [] },
      },
      data: {
        tables: { checked: true, missing: [], error: null },
        metrics: { breaking: [], error: null },
      },
    });
    const { container } = renderPanel();
    // Badges of the structural findings alone read 0 errors, 2 warnings, 0 info.
    expect(
      await screen.findByText("0 errors, 3 warnings, 2 info"),
    ).toBeTruthy();
    expect(createWrapper(container).findAllBadges()).toHaveLength(0);
  });

  it.each(summaryCases.cases)(
    "writes the line the assistant's run_checks writes too: $name",
    async ({ checks, summary }) => {
      studio.getStudioChecks.mockResolvedValue(checks);
      renderPanel();
      expect(await screen.findByText(summary)).toBeTruthy();
    },
  );

  it("counts each problem line the data sections show as an error, and a section that could not be checked as a warning", async () => {
    studio.getStudioChecks.mockResolvedValue({
      ...CHECKS,
      data: {
        tables: {
          checked: true,
          missing: ["orders"],
          missingColumns: [{ table: "visit", column: "store_id", iris: [] }],
          error: null,
        },
        metrics: {
          breaking: [
            { metricId: "m-1", name: "Revenue", missingClassIri: ORDER },
            { metricId: "m-2", name: "Order count", missingClassIri: ORDER },
          ],
          error: null,
        },
      },
    });
    const { props, rerender } = renderPanel();
    // The structural error and info, the missing tables, the missing columns
    // and the metrics that would break, all of them on one line.
    expect(
      await screen.findByText("4 errors, 0 warnings, 1 info"),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Compared with the data (3 errors)" }),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "These governed metrics would break: Revenue (needs Order), Order count (needs Order)",
      ),
    ).toBeTruthy();
    studio.getStudioChecks.mockResolvedValue({
      ...withStructured({
        ...CLEAR,
        error:
          "The table mappings of the version the draft was built on could not be read.",
      }),
      data: {
        tables: { error: "The source catalog could not be read." },
        metrics: {
          error:
            "Breaking metrics could not be checked; the graph database may be unreachable.",
        },
      },
    });
    rerender(<ChecksPanel {...props} revision={5} />);
    expect(await screen.findByText("1 error, 3 warnings, 1 info")).toBeTruthy();
  });

  it("names no severity in the header of a section that has nothing to report", async () => {
    studio.getStudioChecks.mockResolvedValue({
      ...withStructured(CLEAR),
      data: {
        tables: { checked: true, missing: [], error: null },
        metrics: { breaking: [], error: null },
      },
    });
    renderPanel();
    expect(
      await screen.findByRole("button", { name: "Structured queries" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Compared with the data" }),
    ).toBeTruthy();
  });

  it("colours only the icon of a line, which names its severity, and leaves its text outside the status indicator", async () => {
    const { container } = renderPanel();
    const line = await screen.findByText(
      "The range of placed by is Ghost, which is not a class of the draft",
    );
    const indicators = createWrapper(container).findAllStatusIndicators();
    expect(indicators.length).toBeGreaterThan(0);
    for (const indicator of indicators) {
      expect(indicator.getElement().textContent).toBe("");
      expect(indicator.getElement().contains(line)).toBe(false);
    }
    expect(screen.getAllByRole("img", { name: "Error" }).length).toBe(2);
  });

  /** The checks with `tables` as their source tables section. */
  function withTables(tables: StudioChecks["data"]["tables"]): StudioChecks {
    return { ...CHECKS, data: { ...CHECKS.data, tables } };
  }

  it("lists the mapped columns the source catalog does not have, after its missing tables", async () => {
    studio.getStudioChecks.mockResolvedValue(
      withTables({
        checked: true,
        missing: ["orders"],
        missingColumns: [
          {
            table: "member",
            column: "home_state",
            iris: ["http://e/o#member_homeState"],
          },
          { table: "visit", column: "store_id", iris: [] },
        ],
        error: null,
      }),
    );
    renderPanel();
    const columns = await screen.findByText(
      "Columns not in the source catalog: member.home_state, visit.store_id",
    );
    const tables = screen.getByText("Not in the source catalog: orders");
    expect(
      tables.compareDocumentPosition(columns) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // A line that wraps between words, as the panel's other lines do.
    expect(columns.tagName).toBe("SPAN");
    expect(screen.queryByText(/is in the source catalog/)).toBeNull();
  });

  it("lists missing columns alone when every mapped table is in the catalog", async () => {
    studio.getStudioChecks.mockResolvedValue(
      withTables({
        checked: true,
        missing: [],
        missingColumns: [
          {
            table: "member",
            column: "home_state",
            iris: ["http://e/o#member_homeState"],
          },
        ],
        error: null,
      }),
    );
    renderPanel();
    expect(
      await screen.findByText(
        "Columns not in the source catalog: member.home_state",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/^Not in the source catalog/)).toBeNull();
    expect(screen.queryByText(/is in the source catalog/)).toBeNull();
  });

  it.each([
    ["one that checks columns", []],
    ["an older engine that checks tables only", undefined],
  ])(
    "says every mapped table and column is in the catalog, from %s",
    async (_engine, missingColumns) => {
      studio.getStudioChecks.mockResolvedValue(
        withTables({ checked: true, missing: [], missingColumns, error: null }),
      );
      renderPanel();
      expect(
        await screen.findByText(
          "Every mapped table and column is in the source catalog.",
        ),
      ).toBeTruthy();
      expect(screen.queryByText(/not in the source catalog/i)).toBeNull();
    },
  );

  it("says that breaking metrics the caller's grant leaves out exist, without naming them", async () => {
    studio.getStudioChecks.mockResolvedValue({
      ...CHECKS,
      data: {
        ...CHECKS.data,
        metrics: { breaking: [], hidden: true, error: null },
      },
    });
    renderPanel();
    expect(
      await screen.findByText("Governed metrics that your role cannot see"),
    ).toBeTruthy();
    expect(screen.queryByText("No metric would break.")).toBeNull();
  });

  it("lists what structured queries cannot answer, with the terms of each finding", async () => {
    studio.getStudioChecks.mockResolvedValue(
      withStructured({
        ...CLEAR,
        unmappedClasses: {
          count: 2,
          terms: [
            { iri: "http://e/o#LoyaltyProgramme", label: "Loyalty programme" },
            { iri: PREMIUM, label: "Premium customer" },
          ],
        },
        unmappedProperties: {
          count: 1,
          terms: [
            {
              iri: "http://e/o#customers_loyaltyTier",
              label: "loyalty tier",
              domainIri: CUSTOMER,
            },
          ],
        },
        labelDiffers: {
          count: 1,
          terms: [
            { iri: CUSTOMER, label: "Client", physicalName: "customers" },
          ],
        },
        multiTableClasses: {
          count: 1,
          terms: [
            { iri: ORDER, label: "Order", tables: ["orders", "returns"] },
          ],
        },
      }),
    );
    const { props } = renderPanel();
    // Its title counts its findings by severity, and it opens at first.
    expect(
      await screen.findByRole("button", {
        name: "Structured queries (2 warnings, 2 info)",
        expanded: true,
      }),
    ).toBeTruthy();
    // Beside it, the info icon that says what structured queries are.
    expect(
      screen.getByRole("button", { name: "What structured queries are" }),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "2 classes have no table mapping. Structured queries cannot answer them.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "1 attribute or relationship of a mapped class, or relationship into one, has no column or join behind it. Structured queries do not use it.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "1 mapped term has a label that differs from its table or column name. Structured queries keep using the table or column name.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "1 class is mapped from more than one table; structured queries treat it as one table.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("Client (customers)")).toBeTruthy();
    expect(screen.getByText("Order (orders, returns)")).toBeTruthy();
    expect(screen.getByText("loyalty tier")).toBeTruthy();
    fireEvent.click(screen.getByText("Premium customer"));
    expect(props.onOpenTerm).toHaveBeenCalledWith(PREMIUM);
    expect(screen.queryByText(/structured queries are off/)).toBeNull();
    expect(screen.queryByText(/^Every class has a table mapping/)).toBeNull();
  });

  it("lists the mapped classes and properties the draft deletes, with their tables and columns, as text", async () => {
    studio.getStudioChecks.mockResolvedValue(
      withStructured({
        ...CLEAR,
        removedMappedClasses: {
          count: 1,
          terms: [{ iri: ORDER, label: "orders", tables: ["orders"] }],
        },
        removedMappedProperties: {
          count: 2,
          terms: [
            {
              iri: "http://e/o#customers_signupDate",
              label: "signup_date",
              domainIri: CUSTOMER,
              physicalName: "signup_date",
            },
            {
              iri: "http://e/o#orders_customerId",
              label: "customer_id",
              domainIri: ORDER,
            },
          ],
        },
      }),
    );
    const { props } = renderPanel();
    expect(
      await screen.findByText(
        "1 mapped class is deleted; structured queries no longer answer from its tables.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "2 mapped attributes or relationships are deleted; structured queries no longer use their columns or joins.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("customer_id")).toBeTruthy();
    // The draft no longer has them, so they are not links to the Inspector.
    fireEvent.click(screen.getByText("orders (orders)"));
    fireEvent.click(screen.getByText("signup_date (signup_date)"));
    expect(props.onOpenTerm).not.toHaveBeenCalled();
    expect(screen.queryByText(/^Every class has a table mapping/)).toBeNull();
  });

  it("wraps each line between words, not inside a word", async () => {
    // A StatusIndicator breaks its text between any two letters: "no longer u / se its column".
    studio.getStudioChecks.mockResolvedValue(
      withStructured({
        ...CLEAR,
        removedMappedProperties: {
          count: 1,
          terms: [
            {
              iri: "http://e/o#customers_signupDate",
              label: "signup_date",
              domainIri: CUSTOMER,
            },
          ],
        },
      }),
    );
    renderPanel();
    const lines = [
      await screen.findByText(
        "1 mapped attribute or relationship is deleted; structured queries no longer use its column or join.",
      ),
      screen.getByText(
        "The range of placed by is Ghost, which is not a class of the draft",
      ),
      screen.getByText("Not in the source catalog: orders"),
      screen.getByText("No metric would break."),
    ];
    for (const line of lines) {
      expect(line.tagName).toBe("SPAN");
      expect(line).toHaveStyle({
        wordBreak: "normal",
        overflowWrap: "anywhere",
      });
    }
  });

  it("links the first 20 terms of a structured finding and counts the others", async () => {
    const terms = Array.from({ length: 25 }, (_, i) => ({
      iri: `http://e/o#C${i}`,
      label: `C${i}`,
    }));
    studio.getStudioChecks.mockResolvedValue(
      withStructured({
        ...CLEAR,
        unmappedClasses: { count: 130, terms },
      }),
    );
    renderPanel();
    expect(
      await screen.findByText(/^130 classes have no table mapping/),
    ).toBeTruthy();
    expect(screen.getByText("C19")).toBeTruthy();
    expect(screen.queryByText("C20")).toBeNull();
    expect(screen.getByText("and 110 more")).toBeTruthy();
  });

  it("warns when the draft maps no table, and says when every term is mapped", async () => {
    studio.getStudioChecks.mockResolvedValue(
      withStructured({ ...CLEAR, mapsNoTable: true }),
    );
    const { props, rerender } = renderPanel();
    expect(
      await screen.findByText(
        "This draft maps no table; structured queries are off after deploy.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/^Every class has a table mapping/)).toBeNull();
    studio.getStudioChecks.mockResolvedValue(withStructured(CLEAR));
    rerender(<ChecksPanel {...props} revision={5} />);
    expect(
      await screen.findByText(
        "Every class has a table mapping, and so do the attributes and relationships of mapped classes and the relationships into them.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/structured queries are off/)).toBeNull();
  });

  it("shows the structured check's error as the engine wrote it", async () => {
    const error =
      "The table mappings of the version the draft was built on could not be read.";
    studio.getStudioChecks.mockResolvedValue(
      withStructured({ ...CLEAR, error }),
    );
    renderPanel();
    expect(await screen.findByText(error)).toBeTruthy();
  });

  it("leaves the structured section out for an engine that does not send it", async () => {
    renderPanel();
    await screen.findByText("Checks of revision 4");
    expect(screen.queryByText(/^Structured queries/)).toBeNull();
    expect(screen.queryByText(/^Rules/)).toBeNull();
  });

  it("lists the Active rules that name terms the draft removed or renamed, or check another datatype", async () => {
    const XSD = "http://www.w3.org/2001/XMLSchema#";
    const email = { iri: "http://e/o#customer_email", label: "email" };
    studio.getStudioChecks.mockResolvedValue({
      ...CHECKS,
      rules: {
        active: 4,
        removed: {
          count: 2,
          rules: [
            { ruleId: "r-1", name: "Email required", terms: [email] },
            { ruleId: "r-2", name: "Email format", terms: [email] },
          ],
        },
        renamed: {
          count: 1,
          rules: [
            {
              ruleId: "r-3",
              name: "Total positive",
              terms: [{ iri: ORDER, newIri: "http://e/o#Purchase" }],
            },
          ],
        },
        datatypes: {
          count: 1,
          rules: [
            {
              ruleId: "r-4",
              name: "Amounts are integers",
              attributes: [
                {
                  iri: "http://e/o#order_total",
                  label: "total",
                  datatype: `${XSD}integer`,
                  range: `${XSD}decimal`,
                },
                {
                  iri: "http://e/o#order_tax",
                  label: "",
                  datatype: `${XSD}integer`,
                  range: `${XSD}decimal`,
                },
              ],
            },
          ],
        },
        error: null,
      },
    });
    renderPanel();
    expect(await screen.findByText("Rules (3 warnings)")).toBeTruthy();
    expect(
      screen.getByText("2 rules name terms this draft removed"),
    ).toBeTruthy();
    expect(screen.getByText("Email required (email)")).toBeTruthy();
    expect(screen.getByText("Email format (email)")).toBeTruthy();
    expect(
      screen.getByText("1 rule names terms this draft renamed or merged"),
    ).toBeTruthy();
    expect(
      screen.getByText("Total positive (Order is now Purchase)"),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "1 rule checks a datatype other than its attribute's range",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Amounts are integers (total is decimal, the rule checks integer, order_tax is decimal, the rule checks integer)",
      ),
    ).toBeTruthy();
    // The structural error and info, the missing table and the three kinds of rule.
    expect(screen.getByText("2 errors, 3 warnings, 1 info")).toBeTruthy();
  });

  it("says when the Active rules match the draft, when no rule is Active, and when the rules could not be checked", async () => {
    const none = { count: 0, rules: [] };
    const clear = {
      removed: none,
      renamed: none,
      datatypes: none,
      error: null,
    };
    studio.getStudioChecks.mockResolvedValue({
      ...CHECKS,
      rules: { ...clear, active: 2 },
    });
    const view = renderPanel();
    expect(
      await screen.findByText(
        "The Active rules name only terms this draft keeps, with their datatypes.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("Rules")).toBeTruthy();
    view.unmount();
    studio.getStudioChecks.mockResolvedValue({
      ...CHECKS,
      rules: { ...clear, active: 0 },
    });
    const next = renderPanel();
    expect(
      await screen.findByText("No rule is Active in this namespace."),
    ).toBeTruthy();
    next.unmount();
    studio.getStudioChecks.mockResolvedValue({
      ...CHECKS,
      rules: {
        error: "The rules could not be checked.",
        errorCode: "RULES_UNCHECKED",
      },
    });
    renderPanel();
    expect(
      await screen.findByText("The rules could not be checked."),
    ).toBeTruthy();
    expect(screen.getByText("Rules (1 warning)")).toBeTruthy();
  });

  it("opens a finding's term and asks the assistant about the problems", async () => {
    const { props } = renderPanel();
    fireEvent.click(await screen.findByText("Ghost"));
    expect(props.onOpenTerm).toHaveBeenCalledWith(GHOST);
    fireEvent.click(screen.getByRole("button", { name: "Ask the assistant" }));
    const text = (props.onAsk as ReturnType<typeof vi.fn>).mock
      .calls[0][0] as string;
    expect(text).toContain("which is not a class of the draft");
    expect(text).not.toContain("Item has no relationship"); // info is not a problem
  });

  it("does not let the assistant be asked while the draft takes no edits", async () => {
    // Its chat takes no message.
    renderPanel({ editable: false });
    await screen.findByText(/which is not a class of the draft/);
    expect(
      isDisabled(
        screen.getByRole("button", {
          name: "Ask the assistant",
        }) as HTMLButtonElement,
      ),
    ).toBe(true);
  });

  it("does not offer to ask the assistant on a read-only draft", async () => {
    renderPanel({ editable: false, readOnly: true });
    await screen.findByText(/which is not a class of the draft/);
    expect(
      screen.queryByRole("button", { name: "Ask the assistant" }),
    ).toBeNull();
  });

  it("says why a read-only draft takes no full validation, before the role's reason", async () => {
    renderPanel({
      editable: false,
      readOnly: true,
      closedReason: "This proposal was accepted as v5.",
      deniedReason: "Your role cannot change it.",
    });
    // The checks themselves still run.
    await screen.findByText("Checks of revision 4");
    fireEvent.click(screen.getByText("Full validation"));
    expect(isDisabled(runButton())).toBe(true);
    expect(runButton()).toHaveAccessibleDescription(
      "This proposal was accepted as v5.",
    );
    fireEvent.click(runButton());
    expect(engine.validateProposal).not.toHaveBeenCalled();
  });

  it("groups the findings by kind with their counts by severity, the kinds with an error first and open", async () => {
    studio.getStudioChecks.mockResolvedValue({
      ...CHECKS,
      instant: {
        // As an engine that does not sort them might send them.
        findings: [
          {
            code: "DUPLICATE_LABEL",
            severity: "warning",
            message: "2 classes share the label 'Order'",
            iris: [ORDER, "http://e/o#Order2"],
          },
          ...CHECKS.instant.findings,
          {
            code: "DUPLICATE_LABEL",
            severity: "warning",
            message: "2 relationships share the label 'has'",
            iris: ["http://e/o#has", "http://e/o#has2"],
          },
        ],
        counts: { error: 1, warning: 2, info: 1 },
        truncated: false,
      },
    });
    renderPanel();
    const unknown = await screen.findByRole("button", {
      name: "Unknown ranges (1 error)",
    });
    const shared = screen.getByRole("button", {
      name: "Shared labels (2 warnings)",
    });
    const unconnected = screen.getByRole("button", {
      name: "Unconnected classes (1 info)",
    });
    expect(unknown).toHaveAttribute("aria-expanded", "true");
    expect(shared).toHaveAttribute("aria-expanded", "false");
    expect(unconnected).toHaveAttribute("aria-expanded", "false");
    // The kind with an error comes first, then the others in the engine's order.
    const sections = screen
      .getAllByRole("button", { name: /\(\d+ (errors?|warnings?|info)\)$/ })
      .map((b) => b.textContent);
    expect(sections.slice(0, 3)).toEqual([
      "Unknown ranges (1 error)",
      "Shared labels (2 warnings)",
      "Unconnected classes (1 info)",
    ]);
    // A section shows its findings once opened.
    fireEvent.click(shared);
    expect(shared).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByText("2 relationships share the label 'has'"),
    ).toBeTruthy();
  });

  it("says what it checks and when, also before the checks arrive or when they fail", async () => {
    const LINE =
      "Problems in the draft, what structured queries can't answer, and how the draft differs from the data. Updated after every change.";
    studio.getStudioChecks.mockRejectedValue(new Error("Service Unavailable"));
    const { rerender, props } = renderPanel();
    expect(screen.getByText(LINE)).toBeTruthy();
    expect(await screen.findByText("Service Unavailable")).toBeTruthy();
    expect(screen.getByText(LINE)).toBeTruthy();
    studio.getStudioChecks.mockResolvedValue(CHECKS);
    rerender(<ChecksPanel {...props} revision={5} />);
    expect(await screen.findByText("Checks of revision 4")).toBeTruthy();
    expect(screen.getByText(LINE)).toBeTruthy();
  });

  it("does not say that a read-only draft's checks update", async () => {
    renderPanel({ editable: false, readOnly: true });
    expect(
      screen.getByText(
        "Problems in the draft, what structured queries can't answer, and how the draft differs from the data.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/Updated after every change/)).toBeNull();
    await screen.findByText("Checks of revision 4");
  });

  it("checks again for a new revision", async () => {
    const { rerender, props } = renderPanel();
    await screen.findByText("Checks of revision 4");
    rerender(<ChecksPanel {...props} revision={5} />);
    await waitFor(() =>
      expect(studio.getStudioChecks).toHaveBeenCalledTimes(2),
    );
  });

  it("runs the full validation and lists its findings", async () => {
    engine.validateProposal.mockResolvedValue({
      job_id: "j-1",
      proposal_id: "p-1",
      status: "running",
      created_at: "",
    });
    engine.getProposalValidationJob.mockResolvedValue({
      job_id: "j-1",
      proposal_id: "p-1",
      status: "completed",
      created_at: "",
      report: {
        job_id: "j-1",
        proposal_id: "p-1",
        passed: false,
        findings: [
          {
            validator: "shacl",
            tier: "1",
            severity: "error",
            code: "SHACL_VIOLATION",
            message: "Order needs a total",
          },
        ],
        tiers_run: ["1"],
        created_at: "",
      },
    });
    renderPanel();
    await screen.findByText("Checks of revision 4");
    fireEvent.click(screen.getByText("Full validation"));
    fireEvent.click(
      screen.getByRole("button", { name: "Run full validation" }),
    );
    expect(
      await screen.findByText("Order needs a total", {}, { timeout: 4000 }),
    ).toBeTruthy();
    // A report with a SHACL finding checked the rules.
    expect(screen.queryByText(SHACL_NOT_CHECKED)).toBeNull();
    expect(engine.validateProposal).toHaveBeenCalledWith(api, "ns", "p-1");
    expect(engine.getProposalValidationJob).toHaveBeenCalledWith(
      api,
      "ns",
      "p-1",
      "j-1",
    );
  });

  it("answers a refused full validation (429) with the retry prompt, not an error", async () => {
    engine.validateProposal.mockRejectedValue(
      new ApiError(429, "Busy", "Too many validations"),
    );
    renderPanel();
    await screen.findByText("Checks of revision 4");
    fireEvent.click(screen.getByText("Full validation"));
    await clickRun();
    expect(await screen.findByText("Validation not started")).toBeTruthy();
    expect(screen.queryByText("Too many validations")).toBeNull();
    // Nothing started: the button is free to try again.
    expect(isDisabled(runButton())).toBe(false);
  });

  it("keeps polling the full validation through a failed read", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      engine.validateProposal.mockResolvedValue(RUNNING);
      engine.getProposalValidationJob
        .mockRejectedValueOnce(new Error("Failed to fetch"))
        .mockResolvedValue(PASSED);
      renderPanel();
      await runFullValidation();
      await advance(VALIDATION_POLL_MS);
      expect(screen.getByText("Failed to fetch")).toBeTruthy();
      expect(isDisabled(runButton())).toBe(true);
      // The job finished on the server meanwhile: the next read brings it.
      await advance(VALIDATION_POLL_MS);
      expect(screen.getByText("The validation passed.")).toBeTruthy();
      expect(screen.queryByText("Failed to fetch")).toBeNull();
      expect(engine.getProposalValidationJob).toHaveBeenCalledTimes(2);
      expect(isDisabled(runButton())).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each<[string, ProposalValidationFinding[], boolean, boolean]>([
    ["no finding", [], true, true],
    ["the other validators' findings only", OTHER_VALIDATORS, true, true],
    ["a consistency error alone", [CONSISTENCY_ERROR], false, true],
    [
      "a SHACL result among the others",
      [...OTHER_VALIDATORS, SHACL_PASS],
      true,
      false,
    ],
  ])(
    "says that the SHACL rules were not checked, after a report with %s, only when it has no SHACL result",
    async (_report, findings, passed, said) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        engine.validateProposal.mockResolvedValue(RUNNING);
        engine.getProposalValidationJob.mockResolvedValue(
          completed(findings, passed),
        );
        renderPanel();
        await runFullValidation();
        expect(screen.queryByText(SHACL_NOT_CHECKED)).toBeNull(); // not while it runs
        await advance(VALIDATION_POLL_MS);
        expect(
          screen.getByText(
            passed
              ? "The validation passed."
              : "The validation found problems.",
          ),
        ).toBeTruthy();
        expect(screen.queryByText(SHACL_NOT_CHECKED) !== null).toBe(said);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("says what the full validation checks, in a popover beside its button", async () => {
    renderPanel();
    await screen.findByText("Checks of revision 4");
    fireEvent.click(screen.getByText("Full validation"));
    fireEvent.click(
      screen.getByRole("button", { name: "About full validation" }),
    );
    expect(await screen.findByText(/HermiT/)).toBeTruthy();
    expect(screen.getByText(/OoPS!/)).toBeTruthy();
    // Some of its checks, and that accepting the proposal does not wait for them.
    expect(
      screen.getByText(
        /missing labels, among other things\. It reports problems but doesn't block Accept\./,
      ),
    ).toBeTruthy();
  });

  it("gives a job up after failed reads in a row, so another one can start", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      engine.validateProposal.mockResolvedValue(RUNNING);
      engine.getProposalValidationJob.mockRejectedValue(
        new Error("Service Unavailable"),
      );
      renderPanel();
      await runFullValidation();
      for (let n = 0; n < MAX_FAILED_POLLS + 3; n++)
        await advance(VALIDATION_POLL_MS);
      expect(engine.getProposalValidationJob).toHaveBeenCalledTimes(
        MAX_FAILED_POLLS,
      );
      expect(
        screen.getByText("The validation's status could not be read"),
      ).toBeTruthy();
      expect(isDisabled(runButton())).toBe(false);
      await clickRun();
      expect(engine.validateProposal).toHaveBeenCalledTimes(2);
      expect(
        screen.queryByText("The validation's status could not be read"),
      ).toBeNull();
      // The new job is polled from a fresh count.
      await advance(VALIDATION_POLL_MS);
      expect(engine.getProposalValidationJob).toHaveBeenCalledTimes(
        MAX_FAILED_POLLS + 1,
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("says a full validation is out of date once the draft moved on", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      engine.validateProposal.mockResolvedValue(RUNNING);
      engine.getProposalValidationJob.mockResolvedValue(PASSED);
      const { props, rerender } = renderPanel();
      await runFullValidation();
      await advance(VALIDATION_POLL_MS);
      expect(screen.getByText("The validation passed.")).toBeTruthy();
      expect(screen.queryByText(/out of date/)).toBeNull();
      // An Undo, or an edit from the graph, while the Checks tab is open.
      rerender(<ChecksPanel {...props} revision={5} />);
      expect(
        screen.getByText(
          "Validation of revision 4, out of date: run it again.",
        ),
      ).toBeTruthy();
      // A run of the revision on screen is current again.
      await clickRun();
      expect(engine.validateProposal).toHaveBeenCalledTimes(2);
      await advance(VALIDATION_POLL_MS);
      expect(screen.getByText("The validation passed.")).toBeTruthy();
      expect(screen.queryByText(/out of date/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says a validation that was running when the draft moved on is out of date", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      engine.validateProposal.mockResolvedValue(RUNNING);
      // Each read is a new object, as a parsed response is.
      engine.getProposalValidationJob
        .mockResolvedValueOnce({ ...RUNNING })
        .mockResolvedValue(PASSED);
      const { props, rerender } = renderPanel();
      await runFullValidation();
      await advance(VALIDATION_POLL_MS);
      rerender(<ChecksPanel {...props} revision={5} />);
      await advance(VALIDATION_POLL_MS);
      expect(screen.getByText("The validation passed.")).toBeTruthy();
      expect(
        screen.getByText(
          "Validation of revision 4, out of date: run it again.",
        ),
      ).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  describe("in Japanese", () => {
    afterEach(() => {
      window.localStorage.clear();
      document.documentElement.lang = "";
    });

    it("writes coded findings and section errors in Japanese, and the others as the engine wrote them", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      const [dangling, isolated] = CHECKS.instant.findings;
      studio.getStudioChecks.mockResolvedValue({
        ...CHECKS,
        instant: {
          ...CHECKS.instant,
          findings: [
            {
              ...dangling,
              messageCode: "DANGLING_RANGE",
              messageParams: { property: "placed by", range: "Ghost" },
            },
            // A code this app does not know yet keeps the engine's English.
            { ...isolated, messageCode: "A_LATER_CODE", messageParams: {} },
          ],
        },
        data: {
          ...CHECKS.data,
          tables: {
            error: "The source catalog could not be read.",
            errorCode: "TABLES_UNREADABLE",
          },
          metrics: {
            error:
              "Breaking metrics could not be checked; the graph database may be unreachable.",
          },
        },
      });
      const onAsk = vi.fn();
      render(
        <LocaleProvider>
          <ChecksPanel
            apiClient={api}
            namespace="ns"
            proposalId="p-1"
            revision={4}
            editable
            onOpenTerm={vi.fn()}
            onAsk={onAsk}
          />
        </LocaleProvider>,
      );
      expect(
        await screen.findByText(
          "placed by の範囲 Ghost はドラフトのクラスではありません",
        ),
      ).toBeTruthy();
      expect(
        screen.getByText("Item has no relationship, parent or attribute"),
      ).toBeTruthy();
      expect(
        screen.getByText("ソースカタログを読み取れませんでした。"),
      ).toBeTruthy();
      // From an engine that sends no code, the error stays as it wrote it.
      expect(
        screen.getByText(
          "Breaking metrics could not be checked; the graph database may be unreachable.",
        ),
      ).toBeTruthy();
      fireEvent.click(
        screen.getByRole("button", { name: "アシスタントに質問" }),
      );
      expect(onAsk.mock.calls[0][0]).toContain(
        "- placed by の範囲 Ghost はドラフトのクラスではありません",
      );
    });

    it("wraps a Japanese line as it wraps an English one", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      studio.getStudioChecks.mockResolvedValue(
        withStructured({
          ...CLEAR,
          removedMappedProperties: {
            count: 1,
            terms: [
              {
                iri: "http://e/o#customers_signupDate",
                label: "signup_date",
                domainIri: CUSTOMER,
              },
            ],
          },
        }),
      );
      render(
        <LocaleProvider>
          <ChecksPanel
            apiClient={api}
            namespace="ns"
            proposalId="p-1"
            revision={4}
            editable
            onOpenTerm={vi.fn()}
            onAsk={vi.fn()}
          />
        </LocaleProvider>,
      );
      const line = await screen.findByText(
        "マッピング済みの 1 件の属性またはリレーションシップが削除されます。構造化クエリはその列や結合を使用しなくなります。",
      );
      expect(line.tagName).toBe("SPAN");
      expect(line).toHaveStyle({
        wordBreak: "normal",
        overflowWrap: "anywhere",
      });
    });

    it("sums the lines and names a section's severities in Japanese", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      studio.getStudioChecks.mockResolvedValue(
        withStructured({
          ...CLEAR,
          unmappedProperties: { count: 1, terms: [] },
          unmappedClasses: { count: 1, terms: [] },
        }),
      );
      render(
        <LocaleProvider>
          <ChecksPanel
            apiClient={api}
            namespace="ns"
            proposalId="p-1"
            revision={4}
            editable
            onOpenTerm={vi.fn()}
            onAsk={vi.fn()}
          />
        </LocaleProvider>,
      );
      // The structural error and info, the missing table, and the
      // structured-query warning and info.
      expect(
        await screen.findByText("エラー 2 件、警告 1 件、情報 2 件"),
      ).toBeTruthy();
      expect(
        screen.getByRole("button", {
          name: "構造化クエリ（警告 1 件、情報 1 件）",
        }),
      ).toBeTruthy();
    });

    it("says in Japanese that the SHACL rules were not checked", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        engine.validateProposal.mockResolvedValue(RUNNING);
        engine.getProposalValidationJob.mockResolvedValue(PASSED);
        render(
          <LocaleProvider>
            <ChecksPanel
              apiClient={api}
              namespace="ns"
              proposalId="p-1"
              revision={4}
              editable
              onOpenTerm={vi.fn()}
              onAsk={vi.fn()}
            />
          </LocaleProvider>,
        );
        await screen.findByText("リビジョン 4 のチェック");
        fireEvent.click(screen.getByText("完全な検証"));
        await act(async () => {
          fireEvent.click(
            screen.getByRole("button", { name: "完全な検証を実行" }),
          );
        });
        await advance(VALIDATION_POLL_MS);
        expect(
          screen.getByText(
            "SHACL ルール: チェックしていません（この実行には SHACL ルールが渡されていません）",
          ),
        ).toBeTruthy();
      } finally {
        vi.useRealTimers();
      }
    });

    it("lists the missing columns in Japanese, and says in Japanese when none is missing", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      studio.getStudioChecks.mockResolvedValue({
        ...CHECKS,
        data: {
          ...CHECKS.data,
          tables: {
            checked: true,
            missing: [],
            missingColumns: [
              { table: "member", column: "home_state", iris: [] },
            ],
            error: null,
          },
        },
      });
      const view = render(
        <LocaleProvider>
          <ChecksPanel
            apiClient={api}
            namespace="ns"
            proposalId="p-1"
            revision={4}
            editable
            onOpenTerm={vi.fn()}
            onAsk={vi.fn()}
          />
        </LocaleProvider>,
      );
      expect(
        await screen.findByText("ソースカタログにない列: member.home_state"),
      ).toBeTruthy();

      studio.getStudioChecks.mockResolvedValue({
        ...CHECKS,
        data: {
          ...CHECKS.data,
          tables: { checked: true, missing: [], error: null },
        },
      });
      view.rerender(
        <LocaleProvider>
          <ChecksPanel
            apiClient={api}
            namespace="ns"
            proposalId="p-1"
            revision={5}
            editable
            onOpenTerm={vi.fn()}
            onAsk={vi.fn()}
          />
        </LocaleProvider>,
      );
      expect(
        await screen.findByText(
          "マッピングされたテーブルと列はすべてソースカタログにあります。",
        ),
      ).toBeTruthy();
    });

    it("writes the structured check's error in Japanese by its code", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      studio.getStudioChecks.mockResolvedValue(
        withStructured({
          ...CLEAR,
          error:
            "The table mappings of the version the draft was built on could not be read.",
          errorCode: "BASE_MAPPING_UNREADABLE",
        }),
      );
      render(
        <LocaleProvider>
          <ChecksPanel
            apiClient={api}
            namespace="ns"
            proposalId="p-1"
            revision={4}
            editable
            onOpenTerm={vi.fn()}
            onAsk={vi.fn()}
          />
        </LocaleProvider>,
      );
      expect(
        await screen.findByText(
          "ドラフトがベースにしているバージョンのテーブルマッピングを読み取れませんでした。",
        ),
      ).toBeTruthy();
    });
  });

  it("groups the findings by kind, a kind with an error before the kinds without one", () => {
    const finding = (code: string, severity: "error" | "warning" | "info") => ({
      code,
      severity,
      message: code,
      iris: [],
    });
    const groups = groupFindings([
      finding("MISSING_LABEL", "warning"),
      finding("A_LATER_CODE", "warning"),
      finding("DANGLING_DOMAIN", "warning"),
      finding("DANGLING_DOMAIN", "error"),
      finding("ANOTHER_LATER_CODE", "info"),
      finding("MISSING_LABEL", "warning"),
    ]);
    expect(groups.map((g) => [g.code, g.findings.length, g.hasError])).toEqual([
      ["DANGLING_DOMAIN", 2, true],
      ["MISSING_LABEL", 2, false],
      // The kinds this panel does not know, together.
      ["", 2, false],
    ]);
    expect(groupFindings([])).toEqual([]);
  });

  it("counts the lines the structured-query section lists, by severity", () => {
    expect(structuredCounts(CLEAR)).toEqual({ error: 0, warning: 0, info: 0 });
    expect(
      structuredCounts({
        ...CLEAR,
        mapsNoTable: true,
        unmappedClasses: { count: 3, terms: [] },
        removedMappedProperties: { count: 1, terms: [] },
      }),
    ).toEqual({ error: 0, warning: 2, info: 1 });
    // The version it was built on could not be read: a warning line.
    expect(structuredCounts({ ...CLEAR, error: "could not be read" })).toEqual({
      error: 0,
      warning: 1,
      info: 0,
    });
  });

  it("counts breaking metrics the caller cannot see as one error line", () => {
    expect(
      dataCounts({
        tables: { checked: false, missing: [], error: null },
        metrics: { breaking: [], hidden: true, error: null },
      }),
    ).toEqual({ error: 1, warning: 0, info: 0 });
  });

  it("counts the missing tables as one line and the missing columns as another, however many there are", () => {
    expect(
      dataCounts({
        tables: {
          checked: true,
          missing: ["orders", "returns"],
          missingColumns: [
            { table: "visit", column: "store_id", iris: [] },
            { table: "visit", column: "visited_at", iris: [] },
          ],
          error: null,
        },
        metrics: { breaking: [], error: null },
      }),
    ).toEqual({ error: 2, warning: 0, info: 0 });
  });

  it("counts the metrics that would break as one line, beside a source catalog that could not be read", () => {
    expect(
      dataCounts({
        tables: { error: "The source catalog could not be read." },
        metrics: {
          breaking: [
            { metricId: "m-1", name: "Revenue", missingClassIri: ORDER },
            { metricId: "m-2", name: "Order count", missingClassIri: ORDER },
          ],
          error: null,
        },
      }),
    ).toEqual({ error: 1, warning: 1, info: 0 });
  });

  it("counts the metrics that would break as the one line it shows to a caller who may not see them", () => {
    const visible = dataCounts({
      tables: { checked: false, missing: [], error: null },
      metrics: {
        breaking: [
          { metricId: "m-1", name: "Revenue", missingClassIri: ORDER },
          { metricId: "m-2", name: "Order count", missingClassIri: ORDER },
          { metricId: "m-3", name: "Margin", missingClassIri: ORDER },
        ],
        error: null,
      },
    });
    const hidden = dataCounts({
      tables: { checked: false, missing: [], error: null },
      metrics: { breaking: [], hidden: true, error: null },
    });
    expect(visible).toEqual({ error: 1, warning: 0, info: 0 });
    expect(hidden).toEqual(visible);
  });

  it("counts the deleted mapped classes as one warning line, however many there are", () => {
    expect(
      structuredCounts({
        ...CLEAR,
        removedMappedClasses: { count: 2, terms: [] },
      }),
    ).toEqual({ error: 0, warning: 1, info: 0 });
  });

  it("names at most ten findings in a message", () => {
    const many = Array.from({ length: 15 }, (_, n) => ({
      code: "MISSING_LABEL",
      severity: "warning" as const,
      message: `T${n} has no label`,
      iris: [],
    }));
    const text = askAboutFindings(many, english);
    expect(text).toContain("T9 has no label");
    expect(text).not.toContain("T10 has no label");
  });
});
