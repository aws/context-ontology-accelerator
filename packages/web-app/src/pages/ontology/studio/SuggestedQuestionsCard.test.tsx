// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import {
  questionKey,
  SuggestedQuestionsCard,
  suggestionQuestionId,
} from "./SuggestedQuestionsCard";

const studio = vi.hoisted(() => ({
  putStudioQuestion: vi.fn(),
  listStudioQuestions: vi.fn(),
}));
vi.mock("../../../services/studio", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../services/studio")>()),
  putStudioQuestion: (...a: unknown[]) => studio.putStudioQuestion(...a),
  listStudioQuestions: (...a: unknown[]) => studio.listStudioQuestions(...a),
}));

const api = {} as ApiClient;
const TURN = "20261021T092000000000Z-6b7c8d9e";
const QUESTIONS = [
  {
    text: "Which customers placed an order?",
    expectation: "Customer names",
  },
  { text: "What is the total of each order?" },
  { text: "Which items does each order hold?" },
];

function renderCard(
  overrides: Partial<React.ComponentProps<typeof SuggestedQuestionsCard>> = {},
) {
  return render(
    <SuggestedQuestionsCard
      apiClient={api}
      namespace="ns"
      turnId={TURN}
      questions={QUESTIONS}
      editable
      {...overrides}
    />,
  );
}

function addButton(text: string): HTMLButtonElement {
  return screen.getByRole("button", {
    name: `Add question "${text}"`,
  }) as HTMLButtonElement;
}

/** Disabled, or busy: Cloudscape marks a loading button aria-disabled. */
function isDisabled(button: HTMLButtonElement): boolean {
  return button.disabled || button.getAttribute("aria-disabled") === "true";
}

describe("SuggestedQuestionsCard", () => {
  beforeEach(() => {
    studio.putStudioQuestion.mockReset();
    studio.putStudioQuestion.mockResolvedValue({});
    studio.listStudioQuestions.mockReset();
    studio.listStudioQuestions.mockResolvedValue({ questions: [] });
  });

  it("shows the suggestions and saves one only when it is added", async () => {
    renderCard();
    expect(screen.getByText("Suggested questions")).toBeTruthy();
    expect(screen.getByText("Expected: Customer names")).toBeTruthy();
    expect(
      screen.getByText(
        "None is saved until you add it. Added questions appear in the Questions tab.",
      ),
    ).toBeTruthy();
    expect(studio.putStudioQuestion).not.toHaveBeenCalled();
    fireEvent.click(addButton(QUESTIONS[0].text));
    expect(await screen.findByText("Added to the questions")).toBeTruthy();
    expect(studio.putStudioQuestion).toHaveBeenCalledWith(
      api,
      "ns",
      suggestionQuestionId(TURN, 0),
      QUESTIONS[0].text,
      "Customer names",
    );
    expect(
      screen.queryByRole("button", {
        name: `Add question "${QUESTIONS[0].text}"`,
      }),
    ).toBeNull();
  });

  it("adds the rest at once, in order, and keeps those added before a failure", async () => {
    studio.putStudioQuestion.mockResolvedValueOnce({}).mockRejectedValueOnce(
      new ApiError(409, "TooManyQuestions", "full", {
        detail: {
          code: "TooManyQuestions",
          message: "A namespace holds at most 200 questions",
        },
      }),
    );
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Add all" }));
    expect(
      await screen.findByText("A namespace holds at most 200 questions"),
    ).toBeTruthy();
    expect(
      studio.putStudioQuestion.mock.calls.map((call) => [call[2], call[4]]),
    ).toEqual([
      [suggestionQuestionId(TURN, 0), "Customer names"],
      [suggestionQuestionId(TURN, 1), null],
    ]);
    expect(screen.getAllByText("Added to the questions")).toHaveLength(1);
    expect(isDisabled(addButton(QUESTIONS[1].text))).toBe(false);
  });

  it("does not save again a suggestion the namespace holds, so an edit made to it since stays", async () => {
    studio.listStudioQuestions
      .mockResolvedValueOnce({
        questions: [{ questionId: "other", text: "Which regions sell most?" }],
        nextToken: "page-2",
      })
      .mockResolvedValueOnce({
        questions: [
          {
            questionId: suggestionQuestionId(TURN, 0),
            text: "Which customers placed an order this year?",
          },
        ],
      });
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Add all" }));
    await waitFor(() =>
      expect(screen.getAllByText("Added to the questions")).toHaveLength(3),
    );
    expect(studio.listStudioQuestions).toHaveBeenLastCalledWith(api, "ns", {
      maxResults: 100,
      nextToken: "page-2",
    });
    expect(studio.putStudioQuestion.mock.calls.map((call) => call[2])).toEqual([
      suggestionQuestionId(TURN, 1),
      suggestionQuestionId(TURN, 2),
    ]);
  });

  it("does not save a suggestion whose text the namespace holds, as another card's copy", async () => {
    studio.listStudioQuestions.mockResolvedValueOnce({
      questions: [
        {
          questionId: "typed-earlier",
          text: "ＷＨＩＣＨ  customers placed an order ？",
        },
      ],
    });
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Add all" }));
    await waitFor(() =>
      expect(screen.getAllByText("Added to the questions")).toHaveLength(3),
    );
    expect(studio.putStudioQuestion.mock.calls.map((call) => call[3])).toEqual([
      QUESTIONS[1].text,
      QUESTIONS[2].text,
    ]);
  });

  it("compares texts as the engine compares repeats", () => {
    expect(questionKey("  ＷＨＩＣＨ  Orders\tship ？ ")).toBe(
      questionKey("which orders ship"),
    );
    expect(questionKey("Which orders ship?")).not.toBe(
      questionKey("Which order ships?"),
    );
  });

  it("offers no Add all for the last suggestion left", async () => {
    renderCard({ questions: QUESTIONS.slice(0, 2) });
    fireEvent.click(addButton(QUESTIONS[0].text));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Add all" })).toBeNull(),
    );
  });

  it("says why a suggestion cannot be added where questions cannot be saved", () => {
    renderCard({
      editable: false,
      deniedReason: "Your role on this namespace does not allow this.",
    });
    expect(isDisabled(addButton(QUESTIONS[0].text))).toBe(true);
    expect(isDisabled(screen.getByRole("button", { name: "Add all" }))).toBe(
      true,
    );
  });

  it("shows a read-only draft's suggestions without Add", () => {
    renderCard({ readOnly: true, editable: false });
    expect(screen.getByText(QUESTIONS[0].text)).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByText(/None is saved/)).toBeNull();
  });

  it("says that the caller's grant may not read the suggestions", () => {
    renderCard({ questions: [], withheld: true });
    expect(
      screen.getByText(
        "Hidden because it may name governed metrics that your role cannot see.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("saves each suggestion under an id the server takes, the same each time", () => {
    for (const turnId of [TURN, `${"x".repeat(80)}.y`]) {
      const id = suggestionQuestionId(turnId, 4);
      expect(id).toMatch(/^[0-9A-Za-z-]{1,64}$/);
      expect(suggestionQuestionId(turnId, 4)).toBe(id);
      expect(suggestionQuestionId(turnId, 3)).not.toBe(id);
    }
  });
});
