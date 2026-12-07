// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import HelpPanel from "@cloudscape-design/components/help-panel";
import { useAppI18n } from "../../i18n/LocaleProvider";

/**
 * Dedicated Rules help side-panel. Mirrors the structure of
 * PlaygroundHelpPanel/HomeHelpPanel (a Cloudscape `HelpPanel` with headed
 * sections) and is wired into the AppLayout tools drawer by RulesPage via the
 * shared ToolsPanelProvider `registerDrawer` mechanism.
 *
 * Copy is deliberately plain-language and jargon-free (no "SHACL"/"Turtle"
 * except where naming the advanced hand-authoring option), describing rules in
 * terms of the outcomes a customer sees rather than the underlying engine.
 */
export const RulesHelpPanel: React.FC = () => {
  const { t } = useAppI18n();
  return (
    <HelpPanel header={<h2>{t("Rules")}</h2>}>
      <p>
        {t(
          "Rules are what this namespace's data must follow. Author or review them here, then Publish to make the active ones take effect when questions are answered.",
        )}
      </p>

      <h3>{t("What is a rule?")}</h3>
      <p>
        {t(
          "A rule is something your data must follow. When data is answered against, each rule flags the records that don't match — so you catch bad data instead of serving it.",
        )}
      </p>

      <h3>{t("Kinds of rules")}</h3>
      <p>
        {t(
          "Value rules look at a single field on a record — for example, an amount must be zero or more, or a status must be one of an allowed set. Cross-field rules compare fields or records — for example, a resolved date must be on or after the date a case was filed. You don't choose a kind up front; it follows from what you describe.",
        )}
      </p>

      <h3>{t("Ways to add rules")}</h3>
      <ul>
        <li>
          <strong>{t("Infer.")}</strong>{" "}
          {t(
            "Let the system suggest rules from your data model, as a starting point when you have none yet.",
          )}
        </li>
        <li>
          <strong>{t("Import.")}</strong>{" "}
          {t(
            "Bring in rules from a file you already have — a rules file, a plain-language document, or a spreadsheet.",
          )}
        </li>
        <li>
          <strong>{t("Describe.")}</strong>{" "}
          {t(
            "Write what should be true in plain language and we'll turn it into a rule the system can run.",
          )}
        </li>
      </ul>

      <h3>{t("The review lifecycle")}</h3>
      <p>
        {t(
          "New rules start as Pending review. Approve a rule to make it Active. Publish to make the Active rules take effect when questions are answered. Nothing you add is enforced until it is approved and published.",
        )}
      </p>

      <h3>{t("Trying a rule before you commit")}</h3>
      <p>
        {t(
          "Before approving, you can validate pending rules against a sample of real data. This is non-destructive — nothing is published or enforced — and it shows you which records didn't pass, so you can see what a rule would flag before you commit to it.",
        )}
      </p>
    </HelpPanel>
  );
};
