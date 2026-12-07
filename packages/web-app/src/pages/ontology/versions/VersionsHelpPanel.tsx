// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useRef } from "react";
import HelpPanel from "@cloudscape-design/components/help-panel";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import {
  DeployActionsHelp,
  DeploymentStepsHelp,
  DeploymentTimeHelp,
  VersionChangesHelp,
  VersionDefinitions,
  VersionLifecycle,
  VersionStatusHelp,
} from "./VersionHelpSections";

/**
 * The Versions tab's help, in the app's tools drawer: what a version holds,
 * its lifecycle as a small diagram, the definitions a version's page and the
 * dialogs share, what accepting does to versions, every status the table
 * shows, what its changes are counted from, what Deploy, Redeploy and Roll
 * back change for answers, the deployment steps and how long a deployment
 * takes.
 *
 * The Info link opens the drawer, or finds it open, without moving focus to
 * it. So it sets `focusTarget` and bumps `focusRequest`: the panel then moves
 * focus to its heading and clears `focusTarget`. Opened later from its
 * toolbar button, the panel leaves focus to the app layout, which moves it to
 * the drawer's close button.
 */
export function VersionsHelpPanel({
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
          {t("About versions")}
        </h2>
      }
    >
      {/* What the definitions below do not say: what a version holds, and
          where the table leads. */}
      <p>
        {t(
          "A version is a snapshot of the ontology, its mappings and the files the VKG loads for database queries.",
        )}
      </p>
      <p>
        {t(
          "Choose a version number to open its page: where the version came from, each term it added, removed or changed compared with its base version, and its recent deployments.",
        )}
      </p>
      <VersionLifecycle />
      <VersionDefinitions />
      <h3>{t("Accepting and versions")}</h3>
      <p>
        {t(
          "Edits in the Ontology designer, deploys and rollbacks never create a version. You can edit only a proposal in review, not a published version.",
        )}
      </p>
      <p>
        {t(
          "Inducing a source again can overwrite earlier edits made in the Ontology designer. To keep them, open the new proposal in the designer and redo the edits it overwrote before you accept it.",
        )}
      </p>
      <p>
        {t(
          "With Deploy immediately checked, accepting also deploys the new version as soon as it is published. Otherwise, deploy it from its page.",
        )}
      </p>
      <p>
        {t(
          "After the ontology is deleted, the next proposal you accept starts a new history. Its version has no base version, and once it is deployed, the namespace serves an ontology again.",
        )}
      </p>
      <VersionStatusHelp />
      <VersionChangesHelp />
      <DeployActionsHelp />
      <DeploymentStepsHelp />
      <DeploymentTimeHelp />
    </HelpPanel>
  );
}
