// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useRef } from "react";
import HelpPanel from "@cloudscape-design/components/help-panel";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import {
  VersionDefinitions,
  VersionLifecycle,
} from "../versions/VersionHelpSections";

/**
 * The proposal page's help, in the app's tools drawer: the version lifecycle
 * and its definitions, as the version pages show them, what each status of a
 * proposal means, what the Ontology designer's draft is, what accepting
 * publishes, what the Actions menu does, and the Summary's novel classes and
 * the R2RML mapping.
 *
 * The Info links open the drawer, or find it open, without moving focus to
 * it. So they set `focusTarget` and bump `focusRequest`: the panel then moves
 * focus to its heading and clears `focusTarget`. Opened later from its
 * toolbar button, the panel leaves focus to the app layout, which moves it to
 * the drawer's close button.
 */
export function ProposalHelpPanel({
  focusRequest,
  focusTarget,
}: {
  focusRequest: number;
  focusTarget: React.MutableRefObject<boolean>;
}) {
  const { t } = useAppI18n();
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!focusTarget.current) return;
    focusTarget.current = false;
    heading.current?.focus();
  }, [focusRequest, focusTarget]);
  return (
    <HelpPanel
      header={
        <h2 ref={heading} tabIndex={-1}>
          {t("About proposals")}
        </h2>
      }
    >
      {/* The lifecycle and the definitions the version pages and the dialogs use too. */}
      <VersionLifecycle />
      <VersionDefinitions />
      <h3>{t("Status")}</h3>
      <p>{t("Pending: ready to review and edit.")}</p>
      <p>{t("Updated: edits saved, not yet accepted.")}</p>
      <p>
        {t("Accepting: publishing the draft as the next ontology version.")}
      </p>
      <p>
        {t(
          "Accepted: published as the next version. The namespace serves it once it is deployed.",
        )}
      </p>
      <p>
        {t(
          "Accept failed: the accept did not finish. Fix the cause shown on the page, then accept again.",
        )}
      </p>
      <p>
        {t(
          "Rejected / Cancelled: closed without publishing. A designer draft it had stays readable.",
        )}
      </p>
      <h3>{t("Ontology designer")}</h3>
      <p>
        {t(
          "Open in Ontology designer creates the proposal's draft. From then on you edit the proposal there, and this page shows it before its designer edits.",
        )}
      </p>
      <p>
        {t(
          "Continue in Ontology designer goes back to the draft while you can still edit it. Otherwise, View in Ontology designer shows the draft read-only.",
        )}
      </p>
      <h3>{t("Accepting and versions")}</h3>
      <p>
        {t(
          "Accepting publishes the next version: Latest plus this proposal's changes, including any edits made in the Ontology designer. This is true even if an older version is active.",
        )}
      </p>
      <p>
        {t(
          "With Deploy immediately checked, accepting also deploys the new version as soon as it is published. Otherwise, deploy it from its page.",
        )}
      </p>
      <h3>{t("Actions")}</h3>
      <dl>
        <dt>{t("Validate")}</dt>
        <dd>
          {t(
            "Read-only quality checks: reasoner consistency (HermiT), structural metrics, and design pitfalls (OoPS!, if enabled). Doesn't change the proposal.",
          )}
        </dd>
        <dt>{t("Save changes")}</dt>
        <dd>
          {t(
            "Saves your edits (Turtle, R2RML, grounding choices) to the proposal without accepting it.",
          )}
        </dd>
        <dt>{t("Cancel proposal")}</dt>
        <dd>
          {t(
            "You can't edit or accept a cancelled proposal, here or in the Ontology designer.",
          )}
        </dd>
      </dl>
      <h3>{t("Novel classes")}</h3>
      <p>
        {t(
          "New concepts created because they didn't match any grounding target.",
        )}
      </p>
      <p>
        {t(
          "A run counts every table it induces that matched no grounding target, also one the latest version already has. The accept dialog lists what accepting adds to Latest.",
        )}
      </p>
      <p>
        {t(
          "Classes that did match are reused (grounded) and not counted here. The graph colors them apart from the classes that are not grounded.",
        )}
      </p>
      <h3>{t("R2RML mapping")}</h3>
      <p>
        {t(
          "Maps each class and property back to its SQL table and columns, so questions about this ontology can be answered by querying the source database.",
        )}
      </p>
    </HelpPanel>
  );
}
