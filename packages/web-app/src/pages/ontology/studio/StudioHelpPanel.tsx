// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useRef } from "react";
import HelpPanel from "@cloudscape-design/components/help-panel";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import { VersionDefinitions } from "../versions/VersionHelpSections";
import { STRUCTURED_QUERIES } from "./studio-messages";

/** What each target of the Query tab reads, as its list names them. */
const QUERY_TARGETS: readonly [target: AppMessage, reads: AppMessage][] = [
  [
    "This draft",
    "SPARQL on the draft's classes, attributes and relationships. The draft holds no data rows, so a query on it shows what the draft can express, not what the data holds.",
  ],
  [
    "Documents",
    "Cypher on the entities and facts extracted from the documents, in the namespace's lexical graph.",
  ],
  [
    "Database",
    "SPARQL on the live rows of the source databases, through the VKG, with your own table grants. The VKG maps the active version, not this draft. If your role can view the namespace's sources, the result also shows the SQL query used.",
  ],
];

/** What each result of a question's check means, in the order a check reaches them. */
const QUESTION_RESULTS: readonly [result: AppMessage, meaning: AppMessage][] = [
  [
    "Not checked",
    "No check has run since the question was written or its text changed.",
  ],
  [
    "Not checked on this draft",
    "The last check ran on another proposal's draft; its result shows in parentheses. Choose Check to test the question against this draft.",
  ],
  ["Can answer", "The assistant's query on this draft returns rows."],
  [
    "Can express, no data",
    "The draft can express the question, but its query returns no rows: a draft holds no data rows. Run on database runs the query on the database's rows.",
  ],
  [
    "Can't express yet",
    "The draft has no terms to express the question. The assistant also suggests the change set that would add them, which View suggested change opens in the Chat tab.",
  ],
];

/** Where an Info link asks the help to move focus: its heading, or the section on query targets. */
export type HelpTopic = "designer" | "queryTargets";

/**
 * The Ontology designer's help, in the app's tools drawer: what Accept does,
 * the terms of a version's lifecycle as every help defines them, then
 * editing, the Inspector, Undo, Redo and History, and each other tab of the
 * side panel with what each query target reads, what a question's results
 * mean, what to do when a newer version was published, and full screen.
 *
 * An Info link opens the drawer, or finds it open, without moving focus to
 * it. So it sets `focusTarget` to its topic and bumps `focusRequest`: the
 * panel then moves focus to that topic's heading and clears `focusTarget`.
 * Opened later from its toolbar button, the panel leaves focus to the app
 * layout, which moves it to the drawer's close button.
 */
export function StudioHelpPanel({
  focusRequest,
  focusTarget,
}: {
  focusRequest: number;
  focusTarget: React.MutableRefObject<HelpTopic | null>;
}) {
  const { t } = useAppI18n();
  const heading = useRef<HTMLHeadingElement>(null);
  const queryTargets = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    const topic = focusTarget.current;
    if (topic === null) return;
    focusTarget.current = null;
    (topic === "queryTargets" ? queryTargets : heading).current?.focus();
  }, [focusRequest, focusTarget]);
  return (
    <HelpPanel
      header={
        <h2 ref={heading} tabIndex={-1}>
          {t("About the Ontology designer")}
        </h2>
      }
    >
      <p>
        {t(
          "The designer edits this proposal's draft. Accept publishes the draft, exactly as shown, as the next version. With Deploy immediately checked, it also deploys that version.",
        )}
      </p>
      <VersionDefinitions />
      <h3>{t("Editing")}</h3>
      <p>
        {t(
          "Right-click a class in the graph to add a subclass or a relationship, rename it or delete it. Click a class to edit it, its attributes and its relationships in the Inspector. Shift-click several classes to delete them together, or two of them to merge one into the other.",
        )}
      </p>
      <h3>{t("Inspector")}</h3>
      <p>
        {t(
          "The Inspector edits the class selected in the graph: its label and description, its parents and subclasses, its attributes and relationships, and its grounding. Open an attribute or a relationship from its class to edit its label, description, domain, and datatype or range. Change IRI and Delete are in the Actions menu. The Inspector shows mappings but does not edit them.",
        )}
      </p>
      <h3>{t("Undo, Redo and History")}</h3>
      <p>
        {t(
          "Undo and Redo step through your changes. The History tab lists the draft's revisions, newest first, with what each one changed, who made it and when.",
        )}
      </p>
      <h3>{t("Chat")}</h3>
      <p>
        {t(
          "Ask the assistant to review part of the ontology or to make a change. The classes selected in the graph go with your message; ✕ on the Context line under the box leaves them out until the selection changes. The assistant does not change the draft itself. It proposes change sets: Show on graph previews one, Apply all or Apply selected applies it as one revision, and Discard drops it.",
        )}
      </p>
      <h3>{t("Checks")}</h3>
      <p>
        {t(
          "After every change, the Checks tab lists the structural problems of the revision on screen, grouped by kind with errors first, what structured queries cannot answer in it, how it compares with the data, and the Active rules it no longer matches. Run full validation validates the draft as Validate does on the proposal page.",
        )}
      </p>
      <h3>{t("Structured queries")}</h3>
      <p>{t(STRUCTURED_QUERIES)}</p>
      <h3>{t("Query")}</h3>
      <p>
        {t(
          "The Query tab runs read-only queries on the target chosen above the box. Insert sample puts a query that returns rows in the box, and Ask the assistant asks for help with the one in it.",
        )}
      </p>
      <h3 ref={queryTargets} tabIndex={-1}>
        {t("Query targets")}
      </h3>
      <dl>
        {QUERY_TARGETS.map(([target, reads]) => (
          <React.Fragment key={target}>
            <dt>{t(target)}</dt>
            <dd>{t(reads)}</dd>
          </React.Fragment>
        ))}
      </dl>
      <h3>{t("Questions")}</h3>
      <p>
        {t(
          "The Questions tab keeps the competency questions the ontology must answer, shared by every draft of the namespace. Check asks the assistant to test a question against this draft with a query. Follow its work in the Chat tab; the result comes back on the question:",
        )}
      </p>
      <dl>
        {QUESTION_RESULTS.map(([result, meaning]) => (
          <React.Fragment key={result}>
            <dt>{t(result)}</dt>
            <dd>{t(meaning)}</dd>
          </React.Fragment>
        ))}
      </dl>
      <p>
        {t(
          "Suggest questions asks the assistant for 3 to 5 questions from the draft's classes, relationships, attributes and table mappings, and from the documents. It does not read the database's rows. The questions show in the Chat tab, and none is saved until you add it.",
        )}
      </p>
      <h3>{t("When a newer version is published")}</h3>
      <p>
        {t(
          "If another version is published after the draft was built, Accept is off until you update the draft. Update to the latest version merges the proposal onto the newest version again and replays your changes on it. Changes that no longer apply are listed, and you can update without them.",
        )}
      </p>
      <h3>{t("Full screen")}</h3>
      <p>
        {t(
          "Full screen hides the console's top bar, breadcrumbs and side navigation, so the designer fills the window. Exit full screen brings them back.",
        )}
      </p>
    </HelpPanel>
  );
}
