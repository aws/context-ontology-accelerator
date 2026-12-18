// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { afterEach, describe, it, expect, vi } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import type {
  StudioChangeSet,
  StudioChangeSetPreview,
} from "../../../services/studio";
import { ChangeSetCard, type ChangeSetCardProps } from "./ChangeSetCard";

const CS: StudioChangeSet = {
  changeSetId: "cs-1",
  turnId: "t-1",
  status: "pending",
  createdAt: null,
  createdRevision: 4,
  createdBy: "alice",
  rationale: "Contracts name suppliers of items",
  ops: [
    { op: "add_class", label: "Supplier", iri: "http://e/o#Supplier" },
    {
      op: "add_object_property",
      label: "supplies",
      domain: "http://e/o#Supplier",
      range: "http://e/o#Item",
    },
  ],
  summary: [
    "Added class Supplier",
    "Added relationship supplies from Supplier to Item",
  ],
  warnings: [],
  diffCounts: null,
  appliedRevision: null,
  appliedOpIndexes: null,
  appliedBy: null,
  appliedAt: null,
  discardedBy: null,
  discardedAt: null,
  stale: null,
};

function preview(
  overrides: Partial<StudioChangeSetPreview> = {},
): StudioChangeSetPreview {
  return {
    revision: 4,
    changeSetId: "cs-1",
    opIndexes: [0, 1],
    applies: true,
    error: null,
    warnings: [],
    created: [],
    diff: null,
    graph: null,
    ...overrides,
  };
}

/** The change set's status: what its status indicator says, and its type. */
function status(): { text: string; type: string | undefined } {
  const indicators = createWrapper().findAllStatusIndicators();
  expect(indicators).toHaveLength(1);
  const element = indicators[0].getElement();
  return {
    text: element.textContent ?? "",
    type: /awsui_status-([a-z-]+?)_/.exec(element.className)?.[1],
  };
}

function renderCard(overrides: Partial<ChangeSetCardProps> = {}) {
  const props: ChangeSetCardProps = {
    changeSet: CS,
    editable: true,
    busy: false,
    previewing: false,
    onPreview: vi.fn().mockResolvedValue(preview()),
    onHidePreview: vi.fn(),
    onApply: vi.fn().mockResolvedValue(null),
    onDiscard: vi.fn().mockResolvedValue(null),
    ...overrides,
  };
  return { props, ...render(<ChangeSetCard {...props} />) };
}

describe("ChangeSetCard", () => {
  it("shows the rationale and every op checked, and applies them all", async () => {
    const { props } = renderCard();
    expect(screen.getByText("Contracts name suppliers of items")).toBeTruthy();
    expect(status()).toEqual({ text: "Pending", type: "pending" });
    expect(createWrapper().findBadge()).toBeNull();
    const boxes = screen.getAllByRole("checkbox") as HTMLInputElement[];
    expect(boxes.map((b) => b.checked)).toEqual([true, true]);
    fireEvent.click(screen.getByRole("button", { name: "Apply all" }));
    await waitFor(() => expect(props.onApply).toHaveBeenCalledWith(null));
  });

  it("lists the changes before the rationale", () => {
    renderCard();
    const change = screen.getByText("Added class Supplier");
    const rationale = screen.getByText("Contracts name suppliers of items");
    expect(
      change.compareDocumentPosition(rationale) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("says why it shows no rationale the caller's grant may not read", () => {
    renderCard({
      changeSet: { ...CS, rationale: "", rationaleWithheld: true },
    });
    expect(
      screen.getByText(
        "Hidden because it may name governed metrics that your role cannot see.",
      ),
    ).toBeTruthy();
  });

  it("applies only the checked ops", async () => {
    const { props } = renderCard();
    fireEvent.click(screen.getAllByRole("checkbox")[1]);
    fireEvent.click(screen.getByRole("button", { name: "Apply selected (1)" }));
    await waitFor(() => expect(props.onApply).toHaveBeenCalledWith([0]));
    fireEvent.click(screen.getAllByRole("checkbox")[0]);
    expect(
      (
        screen.getByRole("button", {
          name: "Apply selected (0)",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });

  it("previews on the graph and says which op does not apply", async () => {
    const failing = preview({
      applies: false,
      opIndexes: [1],
      error: {
        message: "domain Supplier is not a class of the draft",
        opIndex: 1,
      },
    });
    const onPreview = vi.fn().mockResolvedValue(failing);
    renderCard({ onPreview });
    fireEvent.click(screen.getAllByRole("checkbox")[0]);
    fireEvent.click(screen.getByRole("button", { name: "Show on graph" }));
    await waitFor(() => expect(onPreview).toHaveBeenCalledWith([1]));
    expect(
      await screen.findByText(
        "“Added relationship supplies from Supplier to Item” does not apply: domain Supplier is not a class of the draft",
      ),
    ).toBeTruthy();
  });

  it("says that a change set previewed on the graph is not applied", () => {
    const NOT_APPLIED =
      "The graph shows a preview of this change set. The draft stays as it is until you apply it.";
    const { props, rerender } = renderCard();
    expect(screen.queryByText(NOT_APPLIED)).toBeNull();
    rerender(<ChangeSetCard {...props} previewing />);
    expect(screen.getByText(NOT_APPLIED)).toBeTruthy();
    expect(screen.getByText("Pending")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply all" })).toBeTruthy();
    // Applied, the change set has no preview left to explain.
    rerender(
      <ChangeSetCard
        {...props}
        previewing
        changeSet={{ ...CS, status: "applied", appliedRevision: 5 }}
      />,
    );
    expect(screen.queryByText(NOT_APPLIED)).toBeNull();
  });

  it("previews again when the checked ops change while the preview is shown", async () => {
    const { props } = renderCard({ previewing: true });
    fireEvent.click(screen.getAllByRole("checkbox")[1]);
    await waitFor(() => expect(props.onPreview).toHaveBeenCalledWith([0]));
    fireEvent.click(screen.getByRole("button", { name: "Hide preview" }));
    expect(props.onHidePreview).toHaveBeenCalled();
  });

  it("shows why an apply or a discard failed", async () => {
    renderCard({
      onApply: vi.fn().mockResolvedValue("Change 1: no longer applies"),
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply all" }));
    expect(await screen.findByText("Change 1: no longer applies")).toBeTruthy();
  });

  it("warns that a stale change set no longer applies", () => {
    renderCard({
      changeSet: {
        ...CS,
        stale: {
          revision: 6,
          message:
            "The draft changed after the assistant proposed this change set",
          opIndex: 0,
        },
      },
    });
    // The status says the draft changed; the alert says how, once.
    expect(status()).toEqual({ text: "The draft changed", type: "warning" });
    const alert = createWrapper().findAlert()!;
    expect(alert.findHeader()).toBeNull();
    expect(alert.getElement().textContent).toBe(
      "The draft changed after the assistant proposed this change set",
    );
  });

  it("says once why an apply refused as stale failed", async () => {
    const reason =
      "The draft changed after the assistant proposed this change set, and it no longer applies: Change 1: x is not a class of the draft";
    const { props, rerender } = renderCard({
      onApply: vi.fn().mockResolvedValue(reason),
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply all" }));
    await waitFor(() => expect(props.onApply).toHaveBeenCalled());
    // The panel reloads the change set, now marked stale with the same reason.
    rerender(
      <ChangeSetCard
        {...props}
        changeSet={{
          ...CS,
          stale: { revision: 6, message: reason, opIndex: 1 },
        }}
      />,
    );
    await waitFor(() => expect(screen.getAllByText(reason)).toHaveLength(1));
    expect(status().text).toBe("The draft changed");
  });

  it("discards", async () => {
    const { props } = renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(props.onDiscard).toHaveBeenCalled());
  });

  it("shows an applied change set without choices", () => {
    renderCard({
      changeSet: {
        ...CS,
        status: "applied",
        appliedRevision: 5,
        appliedOpIndexes: [0],
      },
    });
    expect(status()).toEqual({
      text: "Applied in revision 5",
      type: "success",
    });
    expect(screen.queryAllByRole("checkbox")).toEqual([]);
    expect(screen.queryByRole("button", { name: /Apply/ })).toBeNull();
  });

  it("shows a discarded change set as stopped, without choices", () => {
    renderCard({ changeSet: { ...CS, status: "discarded" } });
    expect(status()).toEqual({ text: "Discarded", type: "stopped" });
    expect(screen.queryAllByRole("checkbox")).toEqual([]);
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  it("offers no apply while the draft takes no edits", () => {
    renderCard({ editable: false });
    expect(screen.queryAllByRole("checkbox")).toEqual([]);
    expect(
      (screen.getByRole("button", { name: "Apply all" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("offers nothing on a read-only draft, not even a preview", () => {
    renderCard({ editable: false, readOnly: true });
    expect(status()).toEqual({ text: "Not applied", type: "stopped" });
    expect(screen.getByText("Added class Supplier")).toBeTruthy();
    expect(screen.queryAllByRole("checkbox")).toEqual([]);
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  describe("in Japanese", () => {
    afterEach(() => {
      window.localStorage.clear();
      document.documentElement.lang = "";
    });

    function renderInJapanese(overrides: Partial<ChangeSetCardProps>) {
      window.localStorage.setItem("scl.locale", "ja");
      const props: ChangeSetCardProps = {
        changeSet: CS,
        editable: true,
        busy: false,
        previewing: false,
        onPreview: vi.fn().mockResolvedValue(preview()),
        onHidePreview: vi.fn(),
        onApply: vi.fn().mockResolvedValue(null),
        onDiscard: vi.fn().mockResolvedValue(null),
        ...overrides,
      };
      return render(
        <LocaleProvider>
          <ChangeSetCard {...props} />
        </LocaleProvider>,
      );
    }

    it("writes the coded op lines and warnings in Japanese, and the others as the engine stored them", async () => {
      const vendor = "http://e/o#Vendor";
      renderInJapanese({
        changeSet: {
          ...CS,
          summaryMessages: [
            { code: "ADD_CLASS", params: { label: "Supplier" } },
            // A code this app does not know yet keeps the engine's English line.
            { code: "A_LATER_CODE", params: {} },
          ],
          warnings: [`Another class is also labelled 'Supplier': ${vendor}`],
          warningMessages: [
            {
              code: "ANOTHER_CLASS_LABELLED",
              params: { label: "Supplier", iri: vendor },
            },
          ],
        },
        onPreview: vi.fn().mockResolvedValue(
          preview({
            applies: false,
            error: { message: "taken", opIndex: 0 },
          }),
        ),
      });
      expect(
        await screen.findByText("クラス Supplier を追加しました"),
      ).toBeTruthy();
      expect(
        screen.getByText("Added relationship supplies from Supplier to Item"),
      ).toBeTruthy();
      expect(
        screen.getByText(
          `別のクラスにも同じラベル「Supplier」が付いています: ${vendor}`,
        ),
      ).toBeTruthy();
      // The op that does not apply is named by its line in Japanese too.
      fireEvent.click(screen.getByRole("button", { name: "グラフに表示" }));
      expect(
        await screen.findByText(
          "「クラス Supplier を追加しました」を適用できません: taken",
        ),
      ).toBeTruthy();
    });

    it("keeps the English lines of a change set proposed before the codes", async () => {
      renderInJapanese({});
      expect(await screen.findByText("Added class Supplier")).toBeTruthy();
      expect(screen.getByRole("button", { name: "グラフに表示" })).toBeTruthy();
    });
  });
});
