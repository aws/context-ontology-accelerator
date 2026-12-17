// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { StudioHelpPanel, type HelpTopic } from "./StudioHelpPanel";
import { STRUCTURED_QUERIES } from "./studio-messages";

function heading(): HTMLElement {
  return screen.getByRole("heading", {
    name: "About the Ontology designer",
    level: 2,
  });
}

describe("StudioHelpPanel", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("explains Accept and the terms every help defines, then each part of the page", () => {
    render(
      <StudioHelpPanel focusRequest={0} focusTarget={{ current: null }} />,
    );
    expect(
      screen.getByText(
        "The designer edits this proposal's draft. Accept publishes the draft, exactly as shown, as the next version. With Deploy immediately checked, it also deploys that version.",
      ),
    ).toBeTruthy();
    // The draft, Latest and Active in the words of the Versions help.
    expect(
      screen.getByText(
        "Latest with the proposal applied, as you edit it in the designer. Each saved edit is a revision.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "The newest published version. Every new version starts from it.",
      ),
    ).toBeTruthy();
    expect(
      screen
        .getAllByRole("heading", { level: 3 })
        .map((section) => section.textContent),
    ).toEqual([
      "Definitions",
      "Editing",
      "Inspector",
      "Undo, Redo and History",
      "Chat",
      "Checks",
      "Structured queries",
      "Query",
      "Query targets",
      "Questions",
      "When a newer version is published",
      "Full screen",
    ]);
    // What the Inspector edits, for a class and for a property, and what it only shows.
    expect(
      screen.getByText(
        /^The Inspector edits the class selected in the graph: its label and description, its parents and subclasses, its attributes and relationships, and its grounding\. Open an attribute or a relationship from its class to edit its label, description, domain, and datatype or range\. .* The Inspector shows mappings but does not edit them\.$/,
      ),
    ).toBeTruthy();
    // The one definition of structured queries, which the Checks, the Accept
    // dialog and the Inspector show behind an info icon.
    expect(screen.getByText(STRUCTURED_QUERIES)).toBeTruthy();
    // The Query tab's three targets, as its list names them: what each
    // reads, and the SQL a database query used.
    const targets = Object.fromEntries(
      [...document.querySelectorAll("dt")]
        .filter((dt) =>
          ["This draft", "Documents", "Database"].includes(
            dt.textContent ?? "",
          ),
        )
        .map((dt) => [dt.textContent, dt.nextElementSibling?.textContent]),
    );
    expect(targets).toEqual({
      "This draft":
        "SPARQL on the draft's classes, attributes and relationships. The draft holds no data rows, so a query on it shows what the draft can express, not what the data holds.",
      Documents:
        "Cypher on the entities and facts extracted from the documents, in the namespace's lexical graph.",
      Database:
        "SPARQL on the live rows of the source databases, through the VKG, with your own table grants. The VKG maps the active version, not this draft. If your role can view the namespace's sources, the result also shows the SQL query used.",
    });
    expect(
      screen.getByText(
        /Update to the latest version merges the proposal onto the newest version again and replays your changes on it\. Changes that no longer apply are listed, and you can update without them\.$/,
      ),
    ).toBeTruthy();
  });

  it("says what each result of a question's check means", () => {
    render(
      <StudioHelpPanel focusRequest={0} focusTarget={{ current: null }} />,
    );
    const results = Object.fromEntries(
      [...document.querySelectorAll("dt")]
        .filter((dt) =>
          [
            "Not checked",
            "Not checked on this draft",
            "Can answer",
            "Can express, no data",
            "Can't express yet",
          ].includes(dt.textContent ?? ""),
        )
        .map((dt) => [dt.textContent, dt.nextElementSibling?.textContent]),
    );
    expect(results).toEqual({
      "Not checked":
        "No check has run since the question was written or its text changed.",
      "Not checked on this draft":
        "The last check ran on another proposal's draft; its result shows in parentheses. Choose Check to test the question against this draft.",
      "Can answer": "The assistant's query on this draft returns rows.",
      "Can express, no data":
        "The draft can express the question, but its query returns no rows: a draft holds no data rows. Run on database runs the query on the database's rows.",
      "Can't express yet":
        "The draft has no terms to express the question. The assistant also suggests the change set that would add them, which View suggested change opens in the Chat tab.",
    });
  });

  it("moves focus to the query targets when the Query field's Info link asks for it", () => {
    const target: { current: HelpTopic | null } = { current: "queryTargets" };
    render(<StudioHelpPanel focusRequest={1} focusTarget={target} />);
    expect(
      screen.getByRole("heading", { name: "Query targets", level: 3 }),
    ).toBe(document.activeElement);
    expect(target.current).toBeNull();
  });

  it("moves focus to its heading once when the Info link asks for it", () => {
    const target: { current: HelpTopic | null } = { current: "designer" };
    const view = render(
      <StudioHelpPanel focusRequest={1} focusTarget={target} />,
    );
    expect(heading()).toBe(document.activeElement);
    expect(target.current).toBeNull();

    // Drawn again for another reason: focus stays where the user moved it.
    heading().blur();
    view.rerender(<StudioHelpPanel focusRequest={1} focusTarget={target} />);
    expect(heading()).not.toBe(document.activeElement);
  });

  it("leaves focus alone when nothing asked for it", () => {
    render(
      <StudioHelpPanel focusRequest={0} focusTarget={{ current: null }} />,
    );
    expect(heading()).not.toBe(document.activeElement);
  });

  it("reads in Japanese", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    render(
      <LocaleProvider>
        <StudioHelpPanel focusRequest={0} focusTarget={{ current: null }} />
      </LocaleProvider>,
    );
    expect(
      await screen.findByRole("heading", {
        name: "オントロジーデザイナーについて",
      }),
    ).toBeTruthy();
    expect(
      screen.getByRole("heading", { name: "新しいバージョンが公開されたとき" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("heading", { name: "インスペクター" }),
    ).toBeTruthy();
    expect(
      screen.getByText(/^インスペクターでは、グラフで選択したクラスの/),
    ).toBeTruthy();
  });
});
