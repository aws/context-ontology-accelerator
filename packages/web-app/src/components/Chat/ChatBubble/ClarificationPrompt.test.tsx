// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ClarificationView } from "@app-types";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ChatBubble } from "./ChatBubble";
import { ClarificationPrompt } from "./ClarificationPrompt";
import { MAX_CLARIFICATION_ANSWER_CHARS } from "@app-types";

const CLARIFICATION: ClarificationView = {
  clarificationId: "clr_abc",
  question: "Which revenue did you mean?",
  options: [
    { id: "1", label: "Net revenue", query: "What was net revenue in Q3?" },
    { id: "2", label: "Gross revenue", query: "What was gross revenue in Q3?" },
  ],
};

function renderPrompt(
  props: Partial<React.ComponentProps<typeof ClarificationPrompt>> = {},
  locale: "en" | "ja" = "en",
) {
  window.localStorage.setItem("scl.locale", locale);
  const onAnswer = vi.fn(() => true);
  render(
    <LocaleProvider>
      <ClarificationPrompt
        clarification={CLARIFICATION}
        originalQuestion="What was revenue in Q3?"
        onAnswer={onAnswer}
        {...props}
      />
    </LocaleProvider>,
  );
  return onAnswer;
}

describe("ClarificationPrompt", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("shows the question and one button per meaning", () => {
    renderPrompt();
    expect(screen.getByText("Which revenue did you mean?")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Net revenue" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Gross revenue" })).toBeTruthy();
  });

  it("sends a chosen meaning's reworded question with the clarification id", () => {
    const onAnswer = renderPrompt();
    fireEvent.click(screen.getByRole("button", { name: "Gross revenue" }));
    expect(onAnswer).toHaveBeenCalledWith({
      query: "What was gross revenue in Q3?",
      answersClarification: { id: "clr_abc" },
      display: "What was gross revenue in Q3?",
    });
  });

  it("sends the original question with the user's own answer", () => {
    const onAnswer = renderPrompt();
    const input = screen.getByRole("textbox", { name: "Your own answer" });
    fireEvent.change(input, {
      target: { value: "  net, excluding returns  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send answer" }));
    expect(onAnswer).toHaveBeenCalledWith({
      query: "What was revenue in Q3?",
      answersClarification: { id: "clr_abc", text: "net, excluding returns" },
      display: "net, excluding returns",
    });
  });

  it("sends the own answer on Enter", () => {
    const onAnswer = renderPrompt();
    const input = screen.getByRole("textbox", { name: "Your own answer" });
    fireEvent.change(input, { target: { value: "net" } });
    fireEvent.keyDown(input, { key: "Enter", keyCode: 13 });
    expect(onAnswer).toHaveBeenCalledWith(
      expect.objectContaining({
        answersClarification: { id: "clr_abc", text: "net" },
      }),
    );
  });

  it("sends once when the same button fires twice before a re-render", () => {
    const onAnswer = renderPrompt();
    const button = screen.getByRole("button", { name: "Net revenue" });
    act(() => {
      button.click();
      button.click();
    });
    expect(onAnswer).toHaveBeenCalledTimes(1);
  });

  it("stays open and says so when the reply could not be sent", () => {
    const onAnswer = vi.fn(() => false);
    renderPrompt({ onAnswer });
    fireEvent.click(screen.getByRole("button", { name: "Net revenue" }));
    expect(
      screen.getByText("Your answer was not sent. Try again in a moment."),
    ).toBeTruthy();
    const net = screen.getByRole("button", { name: "Net revenue" });
    expect(net.hasAttribute("disabled")).toBe(false);
    onAnswer.mockReturnValue(true);
    fireEvent.click(net);
    expect(onAnswer).toHaveBeenCalledTimes(2);
    expect(
      screen.queryByText("Your answer was not sent. Try again in a moment."),
    ).toBeNull();
    expect(net.hasAttribute("disabled")).toBe(true);
  });

  it("does not send an answer longer than the contract allows", () => {
    const onAnswer = renderPrompt();
    const input = screen.getByRole("textbox", { name: "Your own answer" });
    fireEvent.change(input, {
      target: { value: "x".repeat(MAX_CLARIFICATION_ANSWER_CHARS + 1) },
    });
    const send = screen.getByRole("button", { name: "Send answer" });
    expect(send.hasAttribute("disabled")).toBe(true);
    fireEvent.keyDown(input, { key: "Enter", keyCode: 13 });
    expect(onAnswer).not.toHaveBeenCalled();
    expect(
      screen.getByText(
        `Your answer can be at most ${MAX_CLARIFICATION_ANSWER_CHARS} characters.`,
      ),
    ).toBeTruthy();
    // Exactly the limit, counted in code points (an astral character is one).
    fireEvent.change(input, {
      target: { value: "😀".repeat(MAX_CLARIFICATION_ANSWER_CHARS) },
    });
    expect(send.hasAttribute("disabled")).toBe(false);
  });

  it("sends nothing for a blank own answer", () => {
    const onAnswer = renderPrompt();
    const send = screen.getByRole("button", { name: "Send answer" });
    expect(send.hasAttribute("disabled")).toBe(true);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "   " } });
    fireEvent.click(send);
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it("answers only once", () => {
    const onAnswer = renderPrompt();
    fireEvent.click(screen.getByRole("button", { name: "Net revenue" }));
    fireEvent.click(screen.getByRole("button", { name: "Gross revenue" }));
    expect(onAnswer).toHaveBeenCalledTimes(1);
    expect(
      screen
        .getByRole("button", { name: "Gross revenue" })
        .hasAttribute("disabled"),
    ).toBe(true);
  });

  it("offers nothing while another request runs", () => {
    const onAnswer = renderPrompt({ disabled: true });
    fireEvent.click(screen.getByRole("button", { name: "Net revenue" }));
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it("has no own-answer box when the original question is unknown", () => {
    renderPrompt({ originalQuestion: undefined });
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("shows the meanings without offering them when it cannot send a reply", () => {
    renderPrompt({ onAnswer: undefined });
    expect(
      screen.getByText("Possible meanings", { selector: "*:not([role])" }),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("button", { name: "Net revenue" })
        .hasAttribute("disabled"),
    ).toBe(true);
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("shows labels as plain text, not Markdown", () => {
    renderPrompt({
      clarification: {
        ...CLARIFICATION,
        options: [
          { id: "1", label: "**bold** [x](http://a.example)", query: "a" },
          { id: "2", label: "b", query: "b" },
        ],
      },
    });
    expect(
      screen.getByRole("button", { name: "**bold** [x](http://a.example)" }),
    ).toBeTruthy();
    expect(document.querySelector("a[href]")).toBeNull();
  });

  it("is translated into Japanese", async () => {
    renderPrompt({}, "ja");
    expect(
      await screen.findByText(
        "意図に近いものを選ぶか、ご自身の言葉で回答してください。",
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "回答を送信" })).toBeTruthy();
    expect(screen.getByRole("textbox", { name: "ご自身の回答" })).toBeTruthy();
  });
});

describe("ChatBubble with a clarification", () => {
  it("shows the options instead of the prose answer", () => {
    render(
      <LocaleProvider>
        <ChatBubble
          role="assistant"
          state="success"
          content=""
          timestamp={new Date("2026-01-01T12:00:00Z")}
          response={{
            tier: 0,
            confidence: 0,
            synthesizedAnswer: "PROSE-VERSION",
            clarification: CLARIFICATION,
          }}
          onClarificationAnswer={vi.fn(() => true)}
          originalQuestion="What was revenue in Q3?"
        />
      </LocaleProvider>,
    );
    expect(screen.getByRole("button", { name: "Net revenue" })).toBeTruthy();
    expect(screen.queryByText("PROSE-VERSION")).toBeNull();
  });

  it("shows the prose when there is no clarification", () => {
    render(
      <LocaleProvider>
        <ChatBubble
          role="assistant"
          state="success"
          content=""
          timestamp={new Date("2026-01-01T12:00:00Z")}
          response={{ tier: 1, confidence: 1, synthesizedAnswer: "PLAIN" }}
        />
      </LocaleProvider>,
    );
    expect(screen.getByText("PLAIN")).toBeTruthy();
  });

  it("offers the trace for a clarification, so its routing is not hidden", () => {
    const onRationaleClick = vi.fn();
    render(
      <LocaleProvider>
        <ChatBubble
          role="assistant"
          state="success"
          content=""
          timestamp={new Date("2026-01-01T12:00:00Z")}
          response={{
            tier: 0,
            confidence: 0,
            synthesizedAnswer: "PROSE-VERSION",
            clarification: CLARIFICATION,
          }}
          onClarificationAnswer={vi.fn(() => true)}
          onRationaleClick={onRationaleClick}
          originalQuestion="What was revenue in Q3?"
        />
      </LocaleProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Show trace" }));
    expect(onRationaleClick).toHaveBeenCalledTimes(1);
  });
});
