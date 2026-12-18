// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  act,
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import type { StudioQuestion } from "../../../services/studio";
import { QuestionsPanel } from "./QuestionsPanel";

const studio = vi.hoisted(() => ({
  listStudioQuestions: vi.fn(),
  putStudioQuestion: vi.fn(),
  deleteStudioQuestion: vi.fn(),
  checkStudioQuestion: vi.fn(),
  suggestStudioQuestions: vi.fn(),
}));
vi.mock("../../../services/studio", async (importOriginal) => {
  const real =
    await importOriginal<typeof import("../../../services/studio")>();
  return {
    ...real,
    ...Object.fromEntries(
      Object.entries(studio).map(([name, fn]) => [
        name,
        (...a: unknown[]) => fn(...a),
      ]),
    ),
  };
});

const api = {} as ApiClient;
const CHECKED: StudioQuestion = {
  questionId: "q-1",
  text: "Which medications did each patient receive?",
  expectation: "Patient and medication names",
  lastCheck: {
    proposalId: "p-1",
    revision: 4,
    status: "expressible",
    query: "SELECT ?p ?m WHERE { ?p ?r ?m }",
    rowCount: 0,
    sample: [],
    explanation: "No document mentions one yet.",
    checkedAt: "2026-10-21T09:10:00+00:00",
  },
  createdAt: "2026-10-21T09:00:00+00:00",
  updatedAt: "2026-10-21T09:00:00+00:00",
  updatedBy: "alice",
};
const NEW: StudioQuestion = {
  ...CHECKED,
  questionId: "q-2",
  text: "Who ships late?",
  expectation: null,
  lastCheck: null,
};
const HOW_TO_START =
  "Write a question below and choose Add question, or choose Suggest questions to have the assistant suggest some from this draft and the documents. Then choose Check to test one against this draft.";

function suggestButton(): HTMLButtonElement {
  return screen.getByRole("button", {
    name: "Suggest questions",
  }) as HTMLButtonElement;
}

function renderPanel(
  overrides: Partial<React.ComponentProps<typeof QuestionsPanel>> = {},
) {
  const props = {
    apiClient: api,
    namespace: "ns",
    proposalId: "p-1",
    editable: true,
    onChecking: vi.fn(),
    onOpenQuery: vi.fn(),
    onRunOnDatabase: vi.fn(),
    onViewChangeSet: vi.fn(),
    ...overrides,
  };
  return { props, ...render(<QuestionsPanel {...props} />) };
}

/** A button of a question's card, by its name, which says the question it acts on. */
function cardButton(
  action: "Check" | "Open query of" | "More actions for",
  q: StudioQuestion = CHECKED,
): HTMLButtonElement {
  return screen.getByRole("button", {
    name: `${action} question "${q.text}"`,
  }) as HTMLButtonElement;
}

/** Choose Edit or Delete in the ⋮ menu of a question's card. */
function chooseInMenu(action: "Edit" | "Delete", q: StudioQuestion = CHECKED) {
  fireEvent.click(cardButton("More actions for", q));
  fireEvent.click(screen.getByRole("menuitem", { name: action }));
}

const DOWN = 40;
const ENTER = 13;
const ESCAPE = 27;

/** Press keys on the ⋮ menu of a question's card, as a keyboard user does. */
function pressOnMenu(keyCodes: number[], q: StudioQuestion = CHECKED) {
  const trigger = cardButton("More actions for", q);
  trigger.focus();
  for (const keyCode of keyCodes) fireEvent.keyDown(trigger, { keyCode });
}

/** The "Show reasoning" section of a question's card. */
function reasoning(q: StudioQuestion = CHECKED) {
  const section = createWrapper()
    .findAllExpandableSections()
    .find(
      (s) =>
        s.findExpandButton().getElement().getAttribute("aria-label") ===
        `Show reasoning for question "${q.text}"`,
    );
  if (!section) throw new Error(`no reasoning for "${q.text}"`);
  return section;
}

/** Each question's verdict, in order: what its status indicator says, and its type. */
function verdicts(): { text: string; type: string | undefined }[] {
  return createWrapper()
    .findAllStatusIndicators()
    .map((indicator) => {
      const element = indicator.getElement();
      return {
        text: element.textContent ?? "",
        type: /awsui_status-([a-z-]+?)_/.exec(element.className)?.[1],
      };
    });
}

/** Disabled, or busy: Cloudscape marks a loading button aria-disabled. */
function isDisabled(button: HTMLButtonElement): boolean {
  return button.disabled || button.getAttribute("aria-disabled") === "true";
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

describe("QuestionsPanel", () => {
  beforeEach(() => {
    for (const fn of Object.values(studio)) fn.mockReset();
    studio.listStudioQuestions.mockResolvedValue({ questions: [CHECKED] });
  });

  it("lists the questions with their verdict and opens a checked query", async () => {
    const { props } = renderPanel();
    expect(await screen.findByText(CHECKED.text)).toBeTruthy();
    expect(verdicts()).toEqual([
      { text: "Can express, no data", type: "info" },
    ]);
    expect(
      screen.getByText(
        "Revision 4 of this draft can express it, but the query finds no data.",
      ),
    ).toBeTruthy();
    fireEvent.click(cardButton("Open query of"));
    expect(props.onOpenQuery).toHaveBeenCalledWith(CHECKED.lastCheck!.query);
  });

  it.each([false, true])(
    "runs a checked question's query on the database, which has the rows a draft has not (read-only: %s)",
    async (readOnly) => {
      const { props } = renderPanel({ editable: !readOnly, readOnly });
      await screen.findByText(CHECKED.text);
      const run = screen.getByRole("button", {
        name: `Run query of question "${CHECKED.text}" on the database`,
      });
      expect(run).toHaveTextContent("Run on database");
      fireEvent.click(run);
      expect(props.onRunOnDatabase).toHaveBeenCalledWith(
        CHECKED.lastCheck!.query,
      );
      expect(props.onOpenQuery).not.toHaveBeenCalled();
    },
  );

  it("offers the change set that a check on this draft suggested for a question it can't express, and no other", async () => {
    const view = (
      id: string,
      text: string,
      check: Partial<NonNullable<StudioQuestion["lastCheck"]>>,
    ): StudioQuestion => ({
      ...CHECKED,
      questionId: id,
      text,
      lastCheck: { ...CHECKED.lastCheck!, query: null, ...check },
    });
    const suggested = view("q-1", "Which suppliers ship late?", {
      status: "not_expressible",
      changeSetId: "cs-1",
    });
    studio.listStudioQuestions.mockResolvedValue({
      questions: [
        suggested,
        // None was proposed, another draft's, and a verdict that needs none.
        view("q-2", "Which ports?", { status: "not_expressible" }),
        view("q-3", "Which ships?", {
          status: "not_expressible",
          changeSetId: "cs-2",
          proposalId: "p-other",
        }),
        view("q-4", "Which docks?", {
          status: "expressible",
          changeSetId: "cs-3",
        }),
      ],
    });
    const { props } = renderPanel();
    await screen.findByText(suggested.text);
    const offered = screen.getAllByRole("button", {
      name: /^View the change suggested for question/,
    });
    expect(offered.map((b) => b.getAttribute("aria-label"))).toEqual([
      `View the change suggested for question "${suggested.text}"`,
    ]);
    expect(offered[0]).toHaveTextContent("View suggested change");
    fireEvent.click(offered[0]);
    expect(props.onViewChangeSet).toHaveBeenCalledWith("cs-1");
  });

  it("leads the result with a plain sentence and keeps the assistant's reasoning behind Show reasoning", async () => {
    renderPanel();
    await screen.findByText(CHECKED.text);
    const sentence = screen.getByText(
      "Revision 4 of this draft can express it, but the query finds no data.",
    );
    const section = reasoning();
    expect(
      sentence.compareDocumentPosition(section.getElement()) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(section.findHeaderText()?.getElement().textContent).toBe(
      "Show reasoning",
    );
    expect(section.findExpandedContent()).toBeNull();
    section.findExpandButton().click();
    expect(section.findExpandedContent()?.getElement().textContent).toBe(
      "No document mentions one yet.",
    );
  });

  it.each([
    [
      "answerable",
      "p-1",
      1,
      "Revision 4 of this draft can answer it: the query returns 1 row.",
    ],
    [
      "answerable",
      "p-1",
      12,
      "Revision 4 of this draft can answer it: the query returns 12 rows.",
    ],
    [
      "not_expressible",
      "p-1",
      0,
      "Revision 4 of this draft can't express it yet.",
    ],
  ] as const)(
    "says in a sentence what the draft a %s check ran on (%s, %d rows) can do",
    async (status, checkedOn, rowCount, sentence) => {
      studio.listStudioQuestions.mockResolvedValue({
        questions: [
          {
            ...CHECKED,
            lastCheck: {
              ...CHECKED.lastCheck!,
              proposalId: checkedOn,
              status,
              rowCount,
            },
          },
        ],
      });
      renderPanel();
      expect(await screen.findByText(sentence)).toBeTruthy();
    },
  );

  it("asks for a question and its expected answer without suggesting a domain", async () => {
    studio.listStudioQuestions.mockResolvedValue({ questions: [] });
    renderPanel();
    await screen.findByText(HOW_TO_START);
    const [question, expectation] = screen.getAllByRole("textbox");
    expect(question.getAttribute("placeholder")).toBe(
      "A question this ontology must be able to answer",
    );
    expect(expectation.getAttribute("placeholder")).toBe(
      "What a correct answer contains",
    );
  });

  it("makes Check the card's primary action and Open query a link", async () => {
    renderPanel();
    await screen.findByText(CHECKED.text);
    expect(cardButton("Check").className).toMatch(/variant-primary/);
    expect(cardButton("Open query of").className).toMatch(/variant-link/);
    // Edit and Delete are in the ⋮ menu, not buttons of their own.
    expect(
      screen.queryByRole("button", { name: /^(Edit|Delete)( question|$)/ }),
    ).toBeNull();
    fireEvent.click(cardButton("More actions for"));
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual(["Edit", "Delete"]);
  });

  it("opens Edit from the ⋮ menu with the keyboard", async () => {
    renderPanel();
    await screen.findByText(CHECKED.text);
    pressOnMenu([DOWN, ENTER]);
    expect(screen.getByDisplayValue(CHECKED.text)).toBeTruthy();
  });

  it("opens neither Edit nor Delete from the keyboard where the role may not change questions", async () => {
    // A trigger disabled with a reason keeps its focus and its keys.
    renderPanel({
      editable: false,
      deniedReason: "Your role on this namespace does not allow this.",
    });
    await screen.findByText(CHECKED.text);
    pressOnMenu([DOWN, ENTER]);
    pressOnMenu([ESCAPE, DOWN, DOWN, ENTER]);
    expect(screen.queryByDisplayValue(CHECKED.text)).toBeNull();
    expect(
      screen.queryByRole("dialog", { name: "Delete question?" }),
    ).toBeNull();
  });

  it("opens no edit form from the keyboard on a question being deleted", async () => {
    const deleted = deferred<undefined>();
    studio.deleteStudioQuestion.mockReturnValue(deleted.promise);
    renderPanel();
    await screen.findByText(CHECKED.text);
    chooseInMenu("Delete");
    fireEvent.click(
      within(
        screen.getByRole("dialog", { name: "Delete question?" }),
      ).getByRole("button", { name: "Delete" }),
    );
    // A loading trigger keeps its keys too.
    pressOnMenu([DOWN, ENTER]);
    expect(screen.queryByDisplayValue(CHECKED.text)).toBeNull();
    await act(async () => deleted.resolve(undefined));
  });

  it("edits a question from its ⋮ menu", async () => {
    studio.putStudioQuestion.mockResolvedValue({
      ...CHECKED,
      text: "Which medications did each patient get?",
      lastCheck: null,
    });
    renderPanel();
    await screen.findByText(CHECKED.text);
    chooseInMenu("Edit");
    const box = screen.getByDisplayValue(CHECKED.text);
    fireEvent.change(box, {
      target: { value: "Which medications did each patient get?" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("Which medications did each patient get?", {
        selector: "*:not(textarea)",
      }),
    ).toBeTruthy();
    expect(studio.putStudioQuestion).toHaveBeenCalledWith(
      api,
      "ns",
      "q-1",
      "Which medications did each patient get?",
      CHECKED.expectation,
    );
  });

  it("adds a question once, however quickly Add question is chosen again", async () => {
    const saved = deferred<StudioQuestion>();
    studio.putStudioQuestion.mockReturnValue(saved.promise);
    renderPanel();
    await screen.findByText(CHECKED.text);
    // With an edit form open, the add form showed no spinner, and took a second click.
    chooseInMenu("Edit");
    const boxes = screen.getAllByRole("textbox");
    fireEvent.change(boxes[boxes.length - 2], {
      target: { value: NEW.text },
    });
    const add = screen.getByRole("button", { name: "Add question" });
    // Both clicks before the page draws again: only the guard turns the second away.
    act(() => {
      add.click();
      add.click();
    });
    expect(studio.putStudioQuestion).toHaveBeenCalledTimes(1);
    // The button that saves stays focusable: loading, not disabled.
    expect(add.disabled).toBe(false);
    expect(add.getAttribute("aria-disabled")).toBe("true");
    // Every other form waits for it too.
    expect(isDisabled(screen.getByRole("button", { name: "Save" }))).toBe(true);
    await act(async () => saved.resolve(NEW));
    expect(studio.putStudioQuestion).toHaveBeenCalledTimes(1);
    expect(isDisabled(screen.getByRole("button", { name: "Save" }))).toBe(
      false,
    );
  });

  it("closes only the edit form of the question saved", async () => {
    const OTHER: StudioQuestion = {
      ...NEW,
      questionId: "q-3",
      text: "Who pays?",
    };
    studio.listStudioQuestions.mockResolvedValue({
      questions: [CHECKED, OTHER],
    });
    const saved = deferred<StudioQuestion>();
    studio.putStudioQuestion.mockReturnValue(saved.promise);
    renderPanel();
    await screen.findByText(OTHER.text);
    chooseInMenu("Edit");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    // While the first saves, the steward opens another question's form.
    chooseInMenu("Edit", OTHER);
    await act(async () => saved.resolve(CHECKED));
    expect(screen.getByDisplayValue(OTHER.text)).toBeTruthy();
  });

  it("closes an open edit form once the draft turns read-only", async () => {
    const { props, rerender } = renderPanel();
    await screen.findByText(CHECKED.text);
    chooseInMenu("Edit");
    expect(screen.getByDisplayValue(CHECKED.text)).toBeTruthy();
    // An accept took the draft out of review.
    rerender(<QuestionsPanel {...props} editable={false} readOnly />);
    expect(screen.queryByDisplayValue(CHECKED.text)).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.getByText(CHECKED.text)).toBeTruthy();
  });

  it("says a check's query matched more rows than it returns", async () => {
    studio.listStudioQuestions.mockResolvedValue({
      questions: [
        {
          ...CHECKED,
          lastCheck: {
            ...CHECKED.lastCheck!,
            status: "answerable",
            rowCount: 1000,
            truncated: true,
          },
        },
      ],
    });
    renderPanel();
    expect(
      await screen.findByText(
        "Revision 4 of this draft can answer it: the query returns more than 1000 rows.",
      ),
    ).toBeTruthy();
  });

  it("says why it shows no explanation or query the caller's grant may not read", async () => {
    const lastCheck = {
      ...CHECKED.lastCheck!,
      query: null,
      explanation: null,
      withheld: true,
    };
    studio.listStudioQuestions.mockResolvedValue({
      questions: [{ ...CHECKED, lastCheck }],
    });
    renderPanel();
    await screen.findByText(CHECKED.text);
    // In sight, not behind Show reasoning: there is no reasoning to show.
    expect(
      screen.getByText(
        "Hidden because it may name governed metrics that your role cannot see.",
      ),
    ).toBeTruthy();
    expect(createWrapper().findAllExpandableSections()).toHaveLength(0);
    expect(verdicts()).toEqual([
      { text: "Can express, no data", type: "info" },
    ]);
    expect(
      screen.queryByRole("button", {
        name: `Open query of question "${CHECKED.text}"`,
      }),
    ).toBeNull();
  });

  it("shows each verdict as a status, and says when another draft was checked", async () => {
    studio.listStudioQuestions.mockResolvedValue({
      questions: [
        {
          ...CHECKED,
          lastCheck: {
            ...CHECKED.lastCheck!,
            status: "answerable",
            rowCount: 1,
            explanation: null,
          },
        },
        {
          ...CHECKED,
          questionId: "q-3",
          text: "Which suppliers ship parts?",
          lastCheck: {
            ...CHECKED.lastCheck!,
            proposalId: "p-other",
            status: "not_expressible",
            explanation: null,
          },
        },
        NEW,
      ],
    });
    renderPanel();
    await screen.findByText(NEW.text);
    expect(verdicts()).toEqual([
      { text: "Can answer", type: "success" },
      {
        text: "Not checked on this draft (last result on another draft: Can't express yet)",
        type: "not-started",
      },
      { text: "Not checked", type: "not-started" },
    ]);
    expect(createWrapper().findBadge()).toBeNull();
    expect(
      screen.getByText(
        "Revision 4 of this draft can answer it: the query returns 1 row.",
      ),
    ).toBeTruthy();
    // Not this draft's result: no sentence and no row count for it, only the
    // one of the check on this draft.
    expect(screen.getAllByText(/^Revision \d+ of this draft/)).toHaveLength(1);
    expect(screen.queryByText(/^Another draft/)).toBeNull();
    // A check without an explanation has no reasoning to show.
    expect(createWrapper().findAllExpandableSections()).toHaveLength(0);
  });

  it("reads every page of the questions", async () => {
    studio.listStudioQuestions
      .mockResolvedValueOnce({ questions: [CHECKED], nextToken: "page-2" })
      .mockResolvedValueOnce({ questions: [NEW] });
    renderPanel();
    expect(await screen.findByText(NEW.text)).toBeTruthy();
    expect(screen.getByText(CHECKED.text)).toBeTruthy();
    expect(studio.listStudioQuestions).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.any(String),
      { maxResults: 100, nextToken: "page-2" },
    );
  });

  it("adds a question with a new id", async () => {
    studio.putStudioQuestion.mockResolvedValue(NEW);
    renderPanel();
    await screen.findByText(CHECKED.text);
    const box = screen.getAllByRole("textbox")[0];
    fireEvent.change(box, { target: { value: "Who ships late?" } });
    fireEvent.click(screen.getByRole("button", { name: "Add question" }));
    expect(
      await screen.findByText("Who ships late?", {
        selector: "*:not(textarea)",
      }),
    ).toBeTruthy();
    const [, ns, id, text, expectation] =
      studio.putStudioQuestion.mock.calls[0];
    expect([ns, text, expectation]).toEqual(["ns", "Who ships late?", null]);
    expect(id).toMatch(/^[0-9A-Za-z-]{1,64}$/);
  });

  it("checks a question and shows the chat, or says a turn is running", async () => {
    studio.checkStudioQuestion.mockResolvedValueOnce({ turnId: "t-1", seq: 3 });
    const { props } = renderPanel();
    await screen.findByText(CHECKED.text);
    fireEvent.click(cardButton("Check"));
    await waitFor(() => expect(props.onChecking).toHaveBeenCalled());
    expect(studio.checkStudioQuestion).toHaveBeenCalledWith(
      api,
      "ns",
      "p-1",
      "q-1",
    );

    studio.checkStudioQuestion.mockRejectedValueOnce(
      new ApiError(409, "TurnInProgress", "busy"),
    );
    fireEvent.click(cardButton("Check"));
    const busy = await screen.findByText(/still working on another message/);
    // Not a failure: the check waits for the turn that runs.
    expect(busy.closest('[class*="type-info"]')).not.toBeNull();
  });

  it("asks for suggested questions and shows the chat, or says a turn is running", async () => {
    studio.suggestStudioQuestions.mockResolvedValueOnce({
      turnId: "t-2",
      seq: 9,
    });
    const { props } = renderPanel();
    await screen.findByText(CHECKED.text);
    fireEvent.click(suggestButton());
    await waitFor(() => expect(props.onChecking).toHaveBeenCalled());
    expect(studio.suggestStudioQuestions).toHaveBeenCalledWith(
      api,
      "ns",
      "p-1",
    );
    expect(studio.putStudioQuestion).not.toHaveBeenCalled();

    studio.suggestStudioQuestions.mockRejectedValueOnce(
      new ApiError(409, "TurnInProgress", "busy"),
    );
    fireEvent.click(suggestButton());
    const busy = await screen.findByText(/ask for suggestions again/);
    expect(busy.closest('[class*="type-info"]')).not.toBeNull();

    studio.suggestStudioQuestions.mockRejectedValueOnce(
      new ApiError(409, "TooManyQuestions", "full", {
        detail: {
          code: "TooManyQuestions",
          message: "A namespace holds at most 200 questions",
        },
      }),
    );
    fireEvent.click(suggestButton());
    const full = await screen.findByText(
      "A namespace holds at most 200 questions",
    );
    expect(full.closest('[class*="type-error"]')).not.toBeNull();
  });

  it("offers suggestions first while there is no question", async () => {
    studio.listStudioQuestions.mockResolvedValue({ questions: [] });
    renderPanel();
    await screen.findByText(HOW_TO_START);
    expect(suggestButton().className).toMatch(/variant-primary/);
  });

  it("offers suggestions next to the questions there are", async () => {
    renderPanel();
    await screen.findByText(CHECKED.text);
    expect(suggestButton().className).not.toMatch(/variant-primary/);
    expect(isDisabled(suggestButton())).toBe(false);
  });

  it("says why suggestions are off where questions cannot be saved, and has none on a read-only draft", async () => {
    const { unmount } = renderPanel({
      editable: false,
      deniedReason: "Your role on this namespace does not allow this.",
    });
    await screen.findByText(CHECKED.text);
    expect(isDisabled(suggestButton())).toBe(true);
    unmount();
    renderPanel({ editable: false, readOnly: true });
    await screen.findByText(CHECKED.text);
    expect(
      screen.queryByRole("button", { name: "Suggest questions" }),
    ).toBeNull();
  });

  it("shows a save or a check that failed as an error", async () => {
    // A read-only role: the authorizer denies the PUT and the check's POST.
    const denied = new ApiError(403, "UNKNOWN_ERROR", "API PUT failed (403)", {
      Message:
        "User is not authorized to access this resource with an explicit deny",
    });
    studio.putStudioQuestion.mockRejectedValue(denied);
    studio.checkStudioQuestion.mockRejectedValue(denied);
    renderPanel();
    await screen.findByText(CHECKED.text);
    fireEvent.change(screen.getAllByRole("textbox")[0], {
      target: { value: "Who ships late?" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add question" }));
    let failure = await screen.findByText(
      "You are not authorized to perform this action.",
    );
    expect(failure.closest('[class*="type-error"]')).not.toBeNull();
    expect(failure.closest('[class*="type-info"]')).toBeNull();

    fireEvent.click(cardButton("Check"));
    await waitFor(() =>
      expect(studio.checkStudioQuestion).toHaveBeenCalledTimes(1),
    );
    failure = await screen.findByText(
      "You are not authorized to perform this action.",
    );
    expect(failure.closest('[class*="type-error"]')).not.toBeNull();
  });

  it("lists the questions again when it is shown again, keeping a question being added", async () => {
    const { props, rerender } = renderPanel();
    await screen.findByText(CHECKED.text);
    fireEvent.change(screen.getAllByRole("textbox")[0], {
      target: { value: "Who ships late?" },
    });
    rerender(<QuestionsPanel {...props} active={false} />);
    expect(studio.listStudioQuestions).toHaveBeenCalledTimes(1);

    // A check run meanwhile stored a new verdict on the question.
    studio.listStudioQuestions.mockResolvedValue({
      questions: [
        {
          ...CHECKED,
          lastCheck: { ...CHECKED.lastCheck!, status: "answerable" },
        },
      ],
    });
    rerender(<QuestionsPanel {...props} active />);
    expect(await screen.findByText("Can answer")).toBeTruthy();
    expect(
      (screen.getAllByRole("textbox")[0] as HTMLTextAreaElement).value,
    ).toBe("Who ships late?");
  });

  it("deletes a question once the deletion is confirmed", async () => {
    const deleted = deferred<undefined>();
    studio.deleteStudioQuestion.mockReturnValue(deleted.promise);
    renderPanel();
    await screen.findByText(CHECKED.text);
    chooseInMenu("Delete");
    // Every draft shares the question and the deletion cannot be undone.
    const dialog = screen.getByRole("dialog", { name: "Delete question?" });
    expect(within(dialog).getByText(CHECKED.text)).toBeTruthy();
    expect(
      within(dialog).getByText(
        "It is removed, with its last check, for every draft of this namespace and cannot be undone.",
      ),
    ).toBeTruthy();
    expect(studio.deleteStudioQuestion).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    expect(studio.deleteStudioQuestion).toHaveBeenCalledWith(api, "ns", "q-1");
    expect(
      screen.queryByRole("dialog", { name: "Delete question?" }),
    ).toBeNull();
    // While the deletion runs the card takes no other action.
    expect(isDisabled(cardButton("More actions for"))).toBe(true);
    expect(cardButton("Check").disabled).toBe(true);
    await act(async () => deleted.resolve(undefined));
    expect(screen.queryByText(CHECKED.text)).toBeNull();
  });

  it("keeps the question when the deletion is cancelled", async () => {
    studio.listStudioQuestions.mockResolvedValue({ questions: [NEW] });
    renderPanel();
    await screen.findByText(NEW.text);
    chooseInMenu("Delete", NEW);
    const dialog = screen.getByRole("dialog", { name: "Delete question?" });
    // A question never checked has no check to lose.
    expect(
      within(dialog).getByText(
        "It is removed for every draft of this namespace and cannot be undone.",
      ),
    ).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(
      screen.queryByRole("dialog", { name: "Delete question?" }),
    ).toBeNull();
    expect(screen.getByText(NEW.text)).toBeTruthy();
    expect(studio.deleteStudioQuestion).not.toHaveBeenCalled();
  });

  it("keeps a question whose deletion failed, and says why as an error", async () => {
    studio.deleteStudioQuestion.mockRejectedValue(
      new ApiError(500, "UNKNOWN_ERROR", "API DELETE failed (500)"),
    );
    renderPanel();
    await screen.findByText(CHECKED.text);
    chooseInMenu("Delete");
    fireEvent.click(
      within(
        screen.getByRole("dialog", { name: "Delete question?" }),
      ).getByRole("button", { name: "Delete" }),
    );
    const failure = await screen.findByText(/The request failed \(HTTP 500\)/);
    expect(failure.closest('[class*="type-error"]')).not.toBeNull();
    expect(screen.getByText(CHECKED.text)).toBeTruthy();
    expect(isDisabled(cardButton("More actions for"))).toBe(false);
  });

  it("names the question in the accessible name of each of its buttons", async () => {
    studio.listStudioQuestions.mockResolvedValue({ questions: [CHECKED, NEW] });
    renderPanel();
    await screen.findByText(NEW.text);
    for (const q of [CHECKED, NEW])
      for (const action of ["Check", "More actions for"])
        expect(
          screen.getByRole("button", {
            name: `${action} question "${q.text}"`,
          }),
        ).toBeTruthy();
    // Only a checked question has a query to open and reasoning to show.
    for (const action of ["Open query of", "Show reasoning for"]) {
      expect(
        screen.getAllByRole("button", {
          name: new RegExp(`^${action} question `),
        }),
      ).toHaveLength(1);
      expect(
        screen.getByRole("button", {
          name: `${action} question "${CHECKED.text}"`,
        }),
      ).toBeTruthy();
    }
  });

  it("says how to start while there is no question, until one is added", async () => {
    studio.listStudioQuestions.mockResolvedValue({ questions: [] });
    studio.putStudioQuestion.mockResolvedValue(NEW);
    renderPanel();
    // It names the form's button below it, and the button each question gets.
    expect(await screen.findByText(HOW_TO_START)).toBeTruthy();
    expect(screen.queryByText("No questions yet.")).toBeNull();
    fireEvent.change(screen.getAllByRole("textbox")[0], {
      target: { value: NEW.text },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add question" }));
    expect(
      await screen.findByRole("button", {
        name: `Check question "${NEW.text}"`,
      }),
    ).toBeTruthy();
    expect(screen.queryByText(HOW_TO_START)).toBeNull();
  });

  it("only says there is no question where questions cannot be added", async () => {
    studio.listStudioQuestions.mockResolvedValue({ questions: [] });
    renderPanel({
      editable: false,
      deniedReason: "Your role on this namespace does not allow this.",
    });
    expect(await screen.findByText("No questions yet.")).toBeTruthy();
    expect(screen.queryByText(HOW_TO_START)).toBeNull();
    expect(screen.queryByRole("button", { name: "Add question" })).toBeNull();
  });

  it("takes no change while the draft takes no edits", async () => {
    renderPanel({ editable: false });
    await screen.findByText(CHECKED.text);
    expect(cardButton("Check").disabled).toBe(true);
    expect(screen.queryByRole("button", { name: "Add question" })).toBeNull();
  });

  it("shows a read-only draft's questions with their verdicts, and only the button that reads", async () => {
    const { props } = renderPanel({ editable: false, readOnly: true });
    await screen.findByText(CHECKED.text);
    expect(verdicts()).toEqual([
      { text: "Can express, no data", type: "info" },
    ]);
    expect(
      screen.getByText(
        "Competency questions are what this ontology must be able to answer. Every draft in the namespace shares them.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/Choose Check/)).toBeNull();
    for (const name of [/^Check question/, /^More actions for question/])
      expect(screen.queryByRole("button", { name })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add question" })).toBeNull();
    fireEvent.click(cardButton("Open query of"));
    expect(props.onOpenQuery).toHaveBeenCalledWith(CHECKED.lastCheck!.query);
  });

  it("says what the questions are for and what Check does", async () => {
    renderPanel();
    await screen.findByText(CHECKED.text);
    expect(
      screen.getByText(
        "Competency questions are what this ontology must be able to answer. Every draft in the namespace shares them. Choose Check to have the assistant test a question against this draft. It reports whether the draft can answer it, can express it but finds no data, or can't express it yet.",
      ),
    ).toBeTruthy();
  });
});
