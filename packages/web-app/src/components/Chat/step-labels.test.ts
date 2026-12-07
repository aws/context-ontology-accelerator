// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import {
  mapTraceStatus,
  humanizeStepId,
  stepLabel,
  shaclStepStatus,
  STEP_LABELS,
  STEP_DISPLAY_NAMES,
  CEDAR_STEP_IDS,
  FIREWALL_STEP_IDS,
  localizeLiveStep,
  localizeTraceStep,
  firewallLabel,
  isGraphAnswer,
  routingPlanType,
  zeroTierResolution,
} from "./step-labels";
import type { AppTranslate } from "../../i18n/LocaleProvider";
import { MESSAGES_JA } from "../../i18n/messages.ja";

describe("mapTraceStatus", () => {
  it.each([
    [
      "maps success-like statuses to success",
      "success",
      "completed",
      "ok",
      "allow",
      "success",
    ],
    [
      "maps degraded-but-continued statuses to warning",
      "retry",
      "retrying",
      "timeout",
      "degraded",
      "warning",
    ],
  ] as const)("%s", (_title, value0, value1, value2, value3, expected) => {
    for (const s of [value0, value1, value2, value3]) {
      expect(mapTraceStatus(s)).toBe(expected);
    }
  });

  it("maps hard-failure statuses to error", () => {
    for (const s of ["error", "denied", "failed"]) {
      expect(mapTraceStatus(s)).toBe("error");
    }
  });

  it("maps routine not-applicable statuses to stopped (muted)", () => {
    for (const s of [
      "skipped",
      "miss",
      "empty",
      "multi_metric_bypass",
      "residual_qualifier_bypass",
    ]) {
      expect(mapTraceStatus(s)).toBe("stopped");
    }
  });

  it("falls back to info for unknown statuses", () => {
    expect(mapTraceStatus("something_else")).toBe("info");
  });
});

describe("humanizeStepId", () => {
  it("strips tier prefix and title-cases", () => {
    expect(humanizeStepId("t3.vector_search")).toBe("Vector Search");
    expect(humanizeStepId("t2.vkg.compile")).toBe("Vkg Compile");
  });
});

describe("label maps cover the boundary-control step IDs", () => {
  it("every Cedar/Firewall step ID has a display name", () => {
    for (const id of [...CEDAR_STEP_IDS, ...FIREWALL_STEP_IDS]) {
      expect(STEP_DISPLAY_NAMES[id]).toBeTruthy();
    }
  });

  it("live STEP_LABELS and plan STEP_DISPLAY_NAMES share the core tier IDs", () => {
    for (const id of [
      "t1.metric_match",
      "t2.sql.generate",
      "t2.vkg.translate",
      "t3.synthesize",
    ]) {
      expect(STEP_LABELS[id]).toBeTruthy();
      expect(STEP_DISPLAY_NAMES[id]).toBeTruthy();
    }
  });
});

describe("agentic mode trace rendering", () => {
  const AGENTIC_STEP_IDS = [
    "agentic_session_start",
    "decompose",
    "subquestion_start",
    "next_step_select",
    "tools_gated",
    "ontology_resolved",
    "ontology_edge_filter",
    "present_edges_discovered",
    "exploration_branch",
    "no_progress_step",
    "ad_hoc_query",
    "agentic_working_answer",
    "agentic_final_semantic_search",
    "agentic_retrieval_stop",
    "stop_signals",
    "subquestion_stop",
    "sufficiency_confidence_hold",
    "answer_stability",
    "llm_synthesize",
  ];

  it("every agentic step ID has a live label", () => {
    for (const id of AGENTIC_STEP_IDS) {
      expect(STEP_LABELS[id]).toBeTruthy();
    }
  });

  it("labels the stop-signal steps in the live and trace maps", () => {
    const translate: AppTranslate = (message) => message;
    expect(localizeLiveStep(translate, "stop_signals")).toBe(
      "Checking stop signals",
    );
    expect(localizeLiveStep(translate, "sufficiency_confidence_hold")).toBe(
      "Confidence too low, continuing",
    );
    expect(localizeTraceStep(translate, "subquestion_stop")).toBe(
      "Subquestion Stop",
    );
    expect(localizeTraceStep(translate, "answer_stability")).toBe(
      "Answer Stability",
    );
  });

  it("has a Japanese translation for every stop-signal label", () => {
    for (const id of [
      "stop_signals",
      "subquestion_stop",
      "sufficiency_confidence_hold",
      "answer_stability",
    ]) {
      expect(MESSAGES_JA).toHaveProperty([STEP_LABELS[id]]);
    }
    for (const traceName of [
      "Stop Signals",
      "Subquestion Stop",
      "Sufficiency Confidence Hold",
      "Answer Stability",
    ]) {
      expect(MESSAGES_JA).toHaveProperty(traceName);
    }
  });

  it('maps "succeeded" to success, not the info default', () => {
    // The controller/retriever record "succeeded" (not "success") on the paths that
    // report a tool actually working; falling through to `default` rendered every
    // successful agentic tool call as a neutral info dot.
    expect(mapTraceStatus("succeeded")).toBe("success");
    expect(mapTraceStatus("success")).toBe("success");
  });

  it("maps agentic per-step degradations to warning", () => {
    expect(mapTraceStatus("timeout")).toBe("warning");
    expect(mapTraceStatus("unknown_tool")).toBe("warning");
    expect(mapTraceStatus("invalid_input")).toBe("warning");
  });
});

describe("structured-request engine step", () => {
  it("labels t1.evaluate live and in the plan", () => {
    expect(STEP_LABELS["t1.evaluate"]).toBe(
      "Evaluating with COA EvaluateMetrics",
    );
    expect(STEP_DISPLAY_NAMES["t1.evaluate"]).toBe("COA EvaluateMetrics");
  });
});

describe("native SPARQL steps", () => {
  const ids = [
    "t2.sparql.context",
    "t2.sparql.translate",
    "t2.sparql.validate",
    "t2.sparql.firewall",
    "t2.sparql.execute",
  ];

  it("labels every t2.sparql.* step the backend emits", () => {
    for (const id of ids) {
      expect(STEP_LABELS[id]).toBeTruthy();
      expect(STEP_DISPLAY_NAMES[id]).toBeTruthy();
    }
    expect(STEP_DISPLAY_NAMES["t2.sparql.failed"]).toBeTruthy();
  });

  it("treats the SPARQL firewall as a boundary control with its own label", () => {
    expect(FIREWALL_STEP_IDS.has("t2.sparql.firewall")).toBe(true);
    expect(firewallLabel("t2.sparql.firewall")).toBe("SPARQL Firewall");
    expect(firewallLabel("t2.sql.firewall")).toBe("SQL Firewall");
    expect(firewallLabel(undefined)).toBe("SQL Firewall");
  });

  it("recognizes a graph answer only from a successful graph execution", () => {
    expect(
      isGraphAnswer([{ step: "t2.sparql.execute", status: "success" }]),
    ).toBe(true);
    expect(
      isGraphAnswer([{ step: "t2.sparql.execute", status: "error" }]),
    ).toBe(false);
    expect(isGraphAnswer([{ step: "t2.vkg.execute", status: "success" }])).toBe(
      false,
    );
  });
});

describe("shacl_validate step", () => {
  it("has both a live and a display label (no raw fallback)", () => {
    expect(STEP_LABELS.shacl_validate).toBe("Checking rules");
    expect(STEP_DISPLAY_NAMES.shacl_validate).toBe("Rule validation");
    // stepLabel prefers the curated display name over humanizeStepId
    expect(stepLabel("shacl_validate")).toBe("Rule validation");
    // guards against the raw "Shacl Validate" fallback
    expect(stepLabel("shacl_validate")).not.toBe(
      humanizeStepId("shacl_validate"),
    );
  });

  it("shaclStepStatus flags success-with-warnings as amber warning", () => {
    // success + warnings → warning (rule warnings are visible)
    expect(shaclStepStatus("success", 3)).toBe("warning");
    // success + no warnings → green success
    expect(shaclStepStatus("success", 0)).toBe("success");
    // skipped (early-exit) → muted stopped regardless
    expect(shaclStepStatus("skipped", 0)).toBe("stopped");
    // a hard error stays an error
    expect(shaclStepStatus("error", 0)).toBe("error");
  });
});

describe("routingPlanType", () => {
  const english: AppTranslate = (message) => message;

  it("reads planType from the top-level routing.select step", () => {
    expect(
      routingPlanType([
        { step: "routing.select", detail: { planType: "task" } },
        { step: "routing.select", detail: { planType: "single_tier" } },
      ]),
    ).toBe("task");
  });

  it("is undefined when no routing.select step is present", () => {
    expect(routingPlanType([{ step: "t2.sql.execute" }])).toBeUndefined();
  });

  it("is undefined when the detail is a string or carries no planType", () => {
    expect(
      routingPlanType([{ step: "routing.select", detail: "Intent routed" }]),
    ).toBeUndefined();
    expect(
      routingPlanType([{ step: "routing.select", detail: { tiers: [] } }]),
    ).toBeUndefined();
  });

  it("names the four tier-0 plan labels through the shared helper", () => {
    for (const [planType, label] of [
      ["task", "Task plan"],
      ["compound", "Compound answer"],
      ["clarify", "Follow-up question"],
      ["no_source", "No matching source"],
    ] as const) {
      expect(
        zeroTierResolution(english, {}, [
          { step: "routing.select", detail: { planType } },
        ]),
      ).toBe(label);
    }
  });
});

describe("zeroTierResolution", () => {
  const english: AppTranslate = (message) => message;

  it("names a blocked answer before any plan type", () => {
    expect(
      zeroTierResolution(english, { guardrailBlocked: true }, [
        { step: "routing.select", detail: { planType: "task" } },
      ]),
    ).toBe("Blocked by guardrail");
  });

  it("names a clarification from its presence, even without a routing trace", () => {
    expect(
      zeroTierResolution(
        english,
        { clarification: { question: "which?" } },
        [],
      ),
    ).toBe("Follow-up question");
  });

  it("falls back to a generic multi-part label when sub-answers exist but no plan type is recorded", () => {
    expect(
      zeroTierResolution(english, { subAnswers: [{ id: "sub:1" }] }, []),
    ).toBe("Multi-part answer");
  });

  it("returns null when nothing identifies the answer, so the caller can show a neutral label", () => {
    expect(zeroTierResolution(english, {}, [])).toBeNull();
  });
});
