// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ChatBubble } from "./ChatBubble";
import { resolveCitation, stripCitationTags } from "./citations";

const SOURCES = {
  supportingContent: [
    {
      chunkId: "c1",
      text: "The Beech crashed near Sitka.",
      sourceDocumentName: "20080814X01247.md",
    },
  ],
  sqlSources: [{ id: "sql:1", query: "SELECT ev_state, COUNT(*) FROM events" }],
  subAnswers: [
    {
      id: "sq1",
      question: "Which state had the most fatal accidents in 2008?",
      answer: "AK, with 2.",
    },
    {
      id: "sq2",
      question: "What was the most common make in AK?",
      answer: "BEECH.",
    },
  ],
};

function renderAnswer(answer: string) {
  render(
    <LocaleProvider>
      <ChatBubble
        role="assistant"
        state="success"
        content=""
        timestamp={new Date("2026-01-01T12:00:00Z")}
        response={{
          tier: 0,
          confidence: 1,
          synthesizedAnswer: answer,
          ...SOURCES,
        }}
      />
    </LocaleProvider>,
  );
}

describe("resolveCitation", () => {
  it("resolves each kind to the source the response carries", () => {
    expect(resolveCitation("sub", 2, SOURCES)?.title).toBe(
      "What was the most common make in AK?",
    );
    expect(resolveCitation("doc", 1, SOURCES)?.title).toBe("20080814X01247.md");
    expect(resolveCitation("sql", 1, SOURCES)?.body).toContain("SELECT");
    const tagged = {
      subAnswers: [{ id: "sq1", question: "q", answer: "| AK | 2 [^sql:1] |" }],
    };
    expect(resolveCitation("sub", 1, tagged)?.body).toBe("| AK | 2 |");
  });

  it("returns nothing for a tag that names no source", () => {
    expect(resolveCitation("sub", 3, SOURCES)).toBeUndefined();
    expect(resolveCitation("doc", 2, SOURCES)).toBeUndefined();
    expect(resolveCitation("sql", 9, SOURCES)).toBeUndefined();
    expect(resolveCitation("doc", 0, SOURCES)).toBeUndefined();
  });
});

describe("citation tags in an answer", () => {
  it("shows numbered markers instead of raw tags and drops a tag that names nothing", () => {
    renderAnswer(
      "AK had the most [^sub:1]. The make was BEECH [^sub:2][^doc:1]. Forged [^sql:9].",
    );
    expect(screen.queryByText(/\[\^/)).toBeNull();
    expect(screen.getByLabelText("Source 1")).toBeTruthy();
    expect(screen.getByLabelText("Source 2")).toBeTruthy();
    expect(screen.getByLabelText("Source 3")).toBeTruthy();
    expect(screen.queryByLabelText("Source 4")).toBeNull(); // sql:9 names no query
  });

  it("numbers a source once however often it is cited", () => {
    renderAnswer("First [^sub:1], again [^sub:1].");
    expect(screen.getAllByLabelText("Source 1")).toHaveLength(2);
    expect(screen.queryByLabelText("Source 2")).toBeNull();
  });

  it("opens the cited step from its marker", () => {
    renderAnswer("AK had the most [^sub:1].");
    fireEvent.click(screen.getByLabelText("Source 1"));
    expect(
      screen.getByText(
        "Step 1: Which state had the most fatal accidents in 2008?",
      ),
    ).toBeTruthy();
    expect(screen.getByText("AK, with 2.")).toBeTruthy();
  });

  it("shows a step's table answer as a table in its popover", () => {
    render(
      <LocaleProvider>
        <ChatBubble
          role="assistant"
          state="success"
          content=""
          timestamp={new Date("2026-01-01T12:00:00Z")}
          response={{
            tier: 0,
            confidence: 1,
            synthesizedAnswer: "AK [^sub:1].",
            subAnswers: [
              {
                id: "sq1",
                question: "Which state?",
                answer: "| state | n |\n| --- | --- |\n| AK | 2 [^sql:1] |",
              },
            ],
          }}
        />
      </LocaleProvider>,
    );
    fireEvent.click(screen.getByLabelText("Source 1"));
    expect(screen.getByRole("table")).toBeTruthy();
    expect(screen.getByRole("cell", { name: "AK" })).toBeTruthy();
    expect(screen.queryByText(/\| AK \|/)).toBeNull();
  });

  it("does not load an image from a cited passage", () => {
    render(
      <LocaleProvider>
        <ChatBubble
          role="assistant"
          state="success"
          content=""
          timestamp={new Date("2026-01-01T12:00:00Z")}
          response={{
            tier: 0,
            confidence: 1,
            synthesizedAnswer: "See [^doc:1].",
            supportingContent: [
              {
                chunkId: "c1",
                text: "Text ![x](https://example.invalid/p.png) end",
                sourceDocumentName: "d.md",
              },
            ],
          }}
        />
      </LocaleProvider>,
    );
    fireEvent.click(screen.getByLabelText("Source 1"));
    expect(document.querySelector('img[src*="example.invalid"]')).toBeNull();
  });

  it("leaves a tag inside code as written", () => {
    renderAnswer("Literal `[^doc:1]` here.");
    expect(screen.getByText("[^doc:1]")).toBeTruthy();
  });

  it("shows a row table's [^sql:n] tags as markers", () => {
    renderAnswer("| state | n |\n| --- | --- |\n| AK | 2 [^sql:1] |");
    expect(screen.getByLabelText("Source 1")).toBeTruthy();
    expect(screen.queryByText(/\[\^sql/)).toBeNull();
  });
});

describe("citation tags in a restored answer", () => {
  it("keeps a marker for a passage a restored chat does not keep, marked unavailable", () => {
    render(
      <LocaleProvider>
        <ChatBubble
          role="assistant"
          state="success"
          content=""
          timestamp={new Date("2026-01-01T12:00:00Z")}
          response={{
            tier: 0,
            confidence: 1,
            synthesizedAnswer: "AK [^sub:1], per the report [^doc:1].",
            subAnswers: [{ id: "sq1", question: "Which state?", answer: "AK" }],
            restored: true,
          }}
        />
      </LocaleProvider>,
    );
    expect(screen.queryByText(/\[\^/)).toBeNull();
    expect(screen.getByLabelText("Source 1")).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Source 2"));
    expect(screen.getByText("Source not kept in a restored chat")).toBeTruthy();
  });
});

describe("stripCitationTags", () => {
  it("removes tags for the copied text", () => {
    expect(stripCitationTags("AK [^sub:1] and BEECH [^doc:2].")).toBe(
      "AK and BEECH.",
    );
  });
});
