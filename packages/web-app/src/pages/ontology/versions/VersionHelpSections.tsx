// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The sections that the Versions help and a version page's help share, written
 * once so that both say the same thing in the same words: the definitions of a
 * version's lifecycle, each status, what a version's changes are counted from,
 * what Deploy, Roll back and Redeploy change, the deployment steps and how long
 * a deployment takes. Each renders its heading and its text for a HelpPanel,
 * whose styles set the headings, paragraphs and definition lists.
 */
import React, { useId } from "react";
import Icon from "@cloudscape-design/components/icon";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import {
  DEPLOY_STEP_DESCRIPTIONS,
  DEPLOY_STEP_LABELS,
  DEPLOY_STEPS,
} from "./versions-helpers";
import "./versions.css";

/** The terms of a version's lifecycle, as the dialogs and the docs also use them. */
const DEFINITIONS: readonly [term: AppMessage, definition: AppMessage][] = [
  [
    "Proposal",
    "A suggested ontology change from an induction. You review it on its page or in the Ontology designer.",
  ],
  [
    "Draft",
    "Latest with the proposal applied, as you edit it in the designer. Each saved edit is a revision.",
  ],
  [
    "Published",
    "A version created when a proposal is accepted. It is numbered v1, v2 and so on, never changes, and can be deployed.",
  ],
  ["Latest", "The newest published version. Every new version starts from it."],
  [
    "Active",
    "The one version the namespace serves now. Deploying a version makes it active.",
  ],
  [
    "Retired",
    "A version of a deleted ontology. It stays in the list as history and cannot be deployed.",
  ],
  ["Deploy", "Make a version newer than the active one active."],
  [
    "Roll back",
    "Make an older version active. No version is created or removed.",
  ],
  [
    "Redeploy",
    "Run the active version's deployment again, for example to finish a partial deployment.",
  ],
];

/** The statuses a deployment or a publish puts in place of Active, Latest, Published or Retired. */
const PROGRESS_STATUSES: readonly [status: AppMessage, meaning: AppMessage][] =
  [
    ["Deploying…", "A deployment of the version is running."],
    [
      "Partially deployed",
      "A deployment of the version stopped partway, so parts of what is served may still be from the old version. Redeploy finishes it.",
    ],
    [
      "Deploy failed",
      "The version's latest deployment stopped before it switched the served ontology. What the namespace serves did not change.",
    ],
    [
      "Publishing…",
      "The version's snapshot is being saved. It can be deployed once it is published.",
    ],
    [
      "Publish failed",
      "The version's snapshot could not be saved, so it cannot be deployed. Its page says why.",
    ],
  ];

function DefinitionList({
  items,
}: {
  items: readonly [term: AppMessage, definition: AppMessage][];
}) {
  const { t } = useAppI18n();
  return (
    <dl>
      {items.map(([term, definition]) => (
        <React.Fragment key={term}>
          <dt>{t(term)}</dt>
          <dd>{t(definition)}</dd>
        </React.Fragment>
      ))}
    </dl>
  );
}

/**
 * The path from a proposal to the version the namespace serves, one state
 * under the other with the action between them, and the two side paths. The
 * arrows are icons and hidden from screen readers, which read the states and
 * actions in order as a list.
 */
export function VersionLifecycle() {
  const { t } = useAppI18n();
  const heading = useId();
  const step = (label: AppMessage) => (
    <div role="listitem" className="coa-version-lifecycle-step">
      <Icon name="arrow-down" /> {t(label)}
    </div>
  );
  const state = (label: AppMessage) => (
    <div role="listitem" className="coa-version-lifecycle-state">
      {t(label)}
    </div>
  );
  return (
    <>
      <h3 id={heading}>{t("Version lifecycle")}</h3>
      <div
        role="group"
        aria-labelledby={heading}
        className="coa-version-lifecycle"
      >
        <div role="list" className="coa-version-lifecycle-path">
          {state("Proposal")}
          {step("Accept")}
          {state("Published (Latest)")}
          {step("Deploy")}
          {state("Active")}
        </div>
        <div
          role="list"
          aria-label={t("Side paths")}
          className="coa-version-lifecycle-side"
        >
          <div role="listitem">
            <Icon name="undo" /> {t("Roll back makes an older version active.")}
          </div>
          <div role="listitem">
            <Icon name="status-stopped" />{" "}
            {t("Deleting the ontology retires its versions.")}
          </div>
        </div>
      </div>
    </>
  );
}

/** The terms of a version's lifecycle, defined once for every help that uses them. */
export function VersionDefinitions() {
  const { t } = useAppI18n();
  return (
    <>
      <h3>{t("Definitions")}</h3>
      <DefinitionList items={DEFINITIONS} />
    </>
  );
}

/** Every status the Versions table and a version's page can show. Follows VersionDefinitions. */
export function VersionStatusHelp() {
  const { t } = useAppI18n();
  return (
    <>
      <h3>{t("Status")}</h3>
      <p>
        {t(
          "Each version shows one status: Active, Latest, Published or Retired, as defined above. A version that is both Active and Latest shows both. While a deployment or a publish concerns a version, its status shows that instead:",
        )}
      </p>
      <DefinitionList items={PROGRESS_STATUSES} />
    </>
  );
}

/** What a version's changes are compared with: its base. */
export function VersionChangesHelp() {
  const { t } = useAppI18n();
  return (
    <>
      <h3>{t("Changes")}</h3>
      <p>
        {t(
          "A version's changes are the terms it added, removed or changed compared with its base version: the version its changes were applied to, which was Latest when it was published. The first version, and the first after the ontology is deleted, has no base version, so every term is added.",
        )}
      </p>
    </>
  );
}

/** What Deploy, Roll back and Redeploy change, and what a rollback does not. */
export function DeployActionsHelp() {
  const { t } = useAppI18n();
  return (
    <>
      <h3>{t("Deploy, redeploy and roll back")}</h3>
      <p>
        {t(
          "Answers use the active version. Deploy, Roll back and Redeploy each replace the served ontology graph, its search embeddings and the VKG files with the version, which becomes the active one.",
        )}
      </p>
      <p>
        {t(
          "A rollback does not undo changes to your data, and unlike a CloudFormation rollback, it does not roll back infrastructure. To serve a newer version again, deploy it.",
        )}
      </p>
      <p>
        {t(
          "After a rollback, the next version still starts from Latest, not from the active version. To drop the changes made after the active version, revert them in a designer draft before you accept.",
        )}
      </p>
      <p>
        {t(
          "If a version removes classes that governed metrics link to, the deploy dialog lists those metrics, and you have to confirm that they will break before you can deploy.",
        )}
      </p>
      <p>
        {t(
          "If a version maps tables or columns that are not in the approved source catalog, the deploy dialog lists them, and you have to confirm that queries reading them will fail before you can deploy. While the active version maps any, the Versions tab and the version's page warn about them.",
        )}
      </p>
    </>
  );
}

/**
 * The steps of a deployment, what each does, and what a failed step leaves.
 * `headingRef` lets a page's Info link move the focus to its heading.
 */
export function DeploymentStepsHelp({
  headingRef,
}: {
  headingRef?: React.Ref<HTMLHeadingElement>;
}) {
  const { t } = useAppI18n();
  return (
    <>
      <h3 ref={headingRef} tabIndex={-1}>
        {t("Deployment steps")}
      </h3>
      <p>{t("A deployment runs these steps in order:")}</p>
      <DefinitionList
        items={DEPLOY_STEPS.map((step) => [
          DEPLOY_STEP_LABELS[step],
          DEPLOY_STEP_DESCRIPTIONS[step],
        ])}
      />
      <p>
        {t(
          "Each step is retried and checkpointed. If a step still fails, the deployment stops there. A failure before Switch served ontology leaves the served ontology unchanged. Once the switch may have happened, a failure marks the version Partially deployed, and Redeploy finishes the job.",
        )}
      </p>
      <p>
        {t(
          "Search embeddings are not versioned: only the served version has them, and a rollback recomputes them.",
        )}
      </p>
    </>
  );
}

/** How long a deployment takes, and that a namespace runs one at a time. */
export function DeploymentTimeHelp() {
  const { t } = useAppI18n();
  return (
    <>
      <h3>{t("How long a deployment takes")}</h3>
      <p>
        {t(
          "A deployment usually finishes in about 30 seconds for a small ontology and takes longer for a larger one. Database queries use the version within a few minutes after the deployment ends.",
        )}
      </p>
      <p>{t("A namespace runs one deployment at a time.")}</p>
    </>
  );
}
