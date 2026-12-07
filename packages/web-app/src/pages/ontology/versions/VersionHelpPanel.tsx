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
  VersionStatusHelp,
} from "./VersionHelpSections";

/** The part of a version's page an Info link is about: its help focuses that part's heading. */
export type VersionHelpTopic = "summary" | "deployment";

/**
 * A version page's help, in the app's tools drawer: what the page shows and
 * what Download all (.zip) saves, the definitions the Versions help shares,
 * each status, the version's source, what its changes are compared with, what
 * Deploy, Redeploy and Roll back change, and each deployment step.
 *
 * Opened from an Info link, as the Versions help is (VersionsHelpPanel), it
 * moves the focus to the heading of the part the link is about: the panel's
 * own for the Version summary, Deployment steps for the Deployment tab.
 */
export function VersionHelpPanel({
  focusRequest,
  focusTarget,
}: {
  focusRequest: number;
  focusTarget: React.MutableRefObject<VersionHelpTopic | null>;
}) {
  const { t } = useAppI18n();
  const heading = useRef<HTMLHeadingElement>(null);
  const steps = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    const topic = focusTarget.current;
    if (!topic) return;
    focusTarget.current = null;
    (topic === "deployment" ? steps : heading).current?.focus();
  }, [focusRequest, focusTarget]);
  return (
    <HelpPanel
      header={
        <h2 ref={heading} tabIndex={-1}>
          {t("About the version page")}
        </h2>
      }
    >
      <p>
        {t(
          "This page shows one version: its status, where it came from, the terms it changed and its recent deployments. Deploy it, roll back to it or redeploy it from the page's header.",
        )}
      </p>
      <p>
        {t(
          "Download all (.zip) saves every file of the version in one folder, with manifest.json, which lists each file's size and SHA-256 checksum. Each file is checked against them before the zip is saved. The menu next to it downloads one file at a time.",
        )}
      </p>
      <VersionDefinitions />
      <VersionStatusHelp />
      <h3>{t("Version source")}</h3>
      <p>
        {t(
          "The proposal the version was published from, or Existing ontology for a version that holds the ontology the namespace had before it used versions.",
        )}
      </p>
      <VersionChangesHelp />
      <DeployActionsHelp />
      <DeploymentStepsHelp headingRef={steps} />
      <DeploymentTimeHelp />
    </HelpPanel>
  );
}
