// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";
import { ProposalStatus } from "@coa/control-plane-client";
import { ApiError } from "@components/ApiClientProvider";
import {
  proposalScope,
  proposalScopeSortKey,
  proposalSourceTypeLabel,
  proposalStatusIndicator,
  proposalStatusLabel,
  resolveConstraintConfig,
  shouldRehydratePaste,
  validationBusyMessage,
  validationStartFailure,
} from "./helpers";
import { formatAppMessage } from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";

describe("shouldRehydratePaste (ProposalDetail unsaved-paste guard)", () => {
  it("rehydrates when there is no unsaved paste edit", () => {
    expect(shouldRehydratePaste(false)).toBe(true);
  });

  it("does NOT rehydrate (preserves the edit) when a paste is unsaved", () => {
    // This is the regression: a refresh()/poll must not clobber the steward's
    // in-progress typing with the persisted value.
    expect(shouldRehydratePaste(true)).toBe(false);
  });
});

describe("validationBusyMessage — a 429 from Validate is a retry, not a failure", () => {
  it("returns a retry message for an HTTP 429", () => {
    const msg = validationBusyMessage(
      new ApiError(
        429,
        "UNKNOWN_ERROR",
        "At most 4 proposal validations run at once; retry shortly",
      ),
    );
    expect(msg).toMatch(/busy/i);
    expect(msg).toMatch(/Validate again/);
  });

  it("returns null for other API errors and non-API errors", () => {
    expect(validationBusyMessage(new ApiError(500, "X", "boom"))).toBeNull();
    expect(validationBusyMessage(new ApiError(404, "X", "missing"))).toBeNull();
    expect(validationBusyMessage(new Error("network"))).toBeNull();
    expect(validationBusyMessage("429")).toBeNull();
  });
});

describe("validationStartFailure — what Validate shows when it fails", () => {
  const busy = new ApiError(429, "UNKNOWN_ERROR", "retry shortly");

  it("shows a refused start as busy, not as an error", () => {
    const failure = validationStartFailure(busy, false);
    expect(failure.busy).toMatch(/busy/i);
    expect(failure.error).toBeNull();
  });

  it("shows a 429 after the job started as an error", () => {
    expect(validationStartFailure(busy, true)).toEqual({
      busy: null,
      error: "retry shortly",
    });
  });

  it("shows an Error's message", () => {
    expect(validationStartFailure(new Error("network"), false)).toEqual({
      busy: null,
      error: "network",
    });
  });

  it("shows a thrown value that is not an Error as text, never as empty", () => {
    expect(validationStartFailure("socket hang up", false)).toEqual({
      busy: null,
      error: "socket hang up",
    });
    expect(validationStartFailure(undefined, true).error).toBe("undefined");
  });
});

describe("proposalSourceTypeLabel", () => {
  it("maps the source-type enum to a human label", () => {
    expect(proposalSourceTypeLabel("STRUCTURED")).toBe("Structured");
    expect(proposalSourceTypeLabel("UNSTRUCTURED")).toBe("Unstructured");
  });

  it("treats a missing source_type as structured, matching the backend's asymmetric backfill", () => {
    expect(proposalSourceTypeLabel(undefined)).toBe("Structured");
  });
});

describe("proposalStatusIndicator", () => {
  const ja: AppTranslate = (m, v) => formatAppMessage("ja", m, v);

  it("words every proposal status in Japanese, inducing and failed included", () => {
    for (const status of Object.values(ProposalStatus)) {
      const { container, unmount } = render(
        proposalStatusIndicator(status, ja),
      );
      expect(container.textContent).toMatch(/[\u3040-\u30ff\u4e00-\u9fff]/);
      unmount();
    }
    const { container } = render(proposalStatusIndicator("failed", ja));
    expect(container.textContent).toBe("失敗");
  });

  it.each([
    // Running: the list polls until it ends.
    ["inducing", "in-progress", "Inducing…"],
    ["accepting", "in-progress", "Accepting…"],
    ["embeddings_sync", "in-progress", "Syncing embeddings…"],
    // Waiting for review, edited or not.
    ["pending", "pending", "Pending"],
    ["updated", "pending", "Proposal updated"],
    ["accepted", "success", "Accepted"],
    // A failed accept is an error, not a fresh proposal.
    ["accept_failed", "error", "Accept failed"],
    ["rejected", "error", "Rejected"],
    ["failed", "error", "Failed"],
    ["cancelled", "stopped", "Cancelled"],
  ])("shows a %s proposal as %s, %s", (status, type, label) => {
    const { container } = render(proposalStatusIndicator(status));
    const indicator = container.firstElementChild;
    expect(indicator?.textContent).toBe(label);
    expect(indicator?.className).toMatch(new RegExp(`status-${type}_`));
    expect(proposalStatusLabel(status)).toBe(label);
  });

  it("shows a status it does not know as it is", () => {
    const { container } = render(proposalStatusIndicator("mystery"));
    expect(container.textContent).toBe("mystery");
    expect(proposalStatusLabel("mystery")).toBe("mystery");
  });
});

describe("proposalScope", () => {
  it("reports table count for structured runs", () => {
    expect(proposalScope({ tables_processed: 46 }, "STRUCTURED")).toBe(
      "46 tables",
    );
  });

  it("reports class count for unstructured runs (and ignores tables_processed there)", () => {
    // Unstructured proposals carry class_count but not tables_processed.
    // Even if some pathological row had both, the source_type decides
    // which metric is meaningful — mixing them would be misleading.
    expect(
      proposalScope({ class_count: 18, tables_processed: 999 }, "UNSTRUCTURED"),
    ).toBe("18 classes");
  });

  it("pluralises correctly at 1", () => {
    expect(proposalScope({ tables_processed: 1 }, "STRUCTURED")).toBe(
      "1 table",
    );
    expect(proposalScope({ class_count: 1 }, "UNSTRUCTURED")).toBe("1 class");
  });

  it("preserves a legitimate zero", () => {
    expect(proposalScope({ tables_processed: 0 }, "STRUCTURED")).toBe(
      "0 tables",
    );
  });

  it("treats a missing source_type as structured, matching the backend's asymmetric backfill", () => {
    expect(proposalScope({ tables_processed: 12 }, undefined)).toBe(
      "12 tables",
    );
  });

  it("returns null when the relevant metric is absent, non-numeric, or metadata missing", () => {
    expect(proposalScope({}, "STRUCTURED")).toBeNull();
    expect(proposalScope({ tables_processed: "12" }, "STRUCTURED")).toBeNull();
    expect(
      proposalScope({ class_count: Number.NaN }, "UNSTRUCTURED"),
    ).toBeNull();
    expect(proposalScope(undefined, "STRUCTURED")).toBeNull();
  });

  it("rejects negative counts as corrupted data rather than rendering '-5 tables'", () => {
    expect(proposalScope({ tables_processed: -5 }, "STRUCTURED")).toBeNull();
    expect(proposalScope({ class_count: -1 }, "UNSTRUCTURED")).toBeNull();
  });
});

describe("proposalScopeSortKey", () => {
  it("returns the numeric metric for the source type", () => {
    expect(proposalScopeSortKey({ tables_processed: 46 }, "STRUCTURED")).toBe(
      46,
    );
    expect(proposalScopeSortKey({ class_count: 18 }, "UNSTRUCTURED")).toBe(18);
  });

  it("sinks rows with no metric to the bottom on ascending sort", () => {
    expect(proposalScopeSortKey({}, "STRUCTURED")).toBe(-1);
    expect(proposalScopeSortKey(undefined, "UNSTRUCTURED")).toBe(-1);
  });

  it("treats a negative count as no metric (-1), consistent with proposalScope", () => {
    expect(proposalScopeSortKey({ tables_processed: -5 }, "STRUCTURED")).toBe(
      -1,
    );
  });
});

describe("resolveConstraintConfig — the constraints out-of-band read path", () => {
  const CONFIG = { classes: [{ class_uri: "http://ex.org#A" }] };

  it("fetches from constraints_url when the response carries no inline copy", async () => {
    // The regression this guards: GET /proposals/{id} strips
    // metadata.constraint_config whenever an S3 artifact exists, and constraints
    // are offloaded for EVERY proposal that has them. Without this fetch the
    // editor silently shows no constraints and the Infer merge dedups against an
    // empty set, duplicating classes and dropping prior edits.
    const fetchJson = vi.fn().mockResolvedValue(CONFIG);

    await expect(
      resolveConstraintConfig(
        {
          metadata: { has_constraint_config: true },
          constraints_url: "s3://x",
        },
        fetchJson,
      ),
    ).resolves.toEqual(CONFIG);
    expect(fetchJson).toHaveBeenCalledWith("s3://x");
  });

  it("prefers an inline copy and skips the fetch (legacy proposals)", async () => {
    const fetchJson = vi.fn();

    await expect(
      resolveConstraintConfig(
        { metadata: { constraint_config: CONFIG }, constraints_url: null },
        fetchJson,
      ),
    ).resolves.toEqual(CONFIG);
    expect(fetchJson).not.toHaveBeenCalled();
  });

  it("returns undefined when the proposal has neither copy", async () => {
    const fetchJson = vi.fn();

    await expect(
      resolveConstraintConfig({}, fetchJson),
    ).resolves.toBeUndefined();
    expect(fetchJson).not.toHaveBeenCalled();
  });

  it("degrades to undefined on a failed fetch rather than rejecting", async () => {
    // It is awaited alongside the ontology Turtle, so a rejection would blank
    // the whole detail page over secondary review content.
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const fetchJson = vi.fn().mockRejectedValue(new Error("403 expired"));

    await expect(
      resolveConstraintConfig({ constraints_url: "s3://x" }, fetchJson),
    ).resolves.toBeUndefined();
    warn.mockRestore();
  });
});
