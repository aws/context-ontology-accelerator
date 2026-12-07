// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import type { OntologyDeployment } from "../../../services/ontology-engine";
import { DeploymentError, DeploymentSteps } from "./DeploymentSteps";
import {
  actionPhrase,
  deployActionLabel,
  type DeployAction,
  type DeploymentAlertSet,
} from "./versions-helpers";

function RequestedBy({ deployment }: { deployment: OntologyDeployment }) {
  const { t } = useAppI18n();
  if (!deployment.requestedBy) return null;
  return (
    <Box color="text-body-secondary">
      {t("Requested by {user}", { user: deployment.requestedBy })}
    </Box>
  );
}

interface DeploymentAlertsProps {
  /** What deploymentAlerts picked, or the part of it one version's page shows. */
  alerts: DeploymentAlertSet;
  canDeploy: boolean;
  /** A deployment is running: Redeploy waits for it. */
  running: boolean;
  activeVersion: number | null;
  servingDeployment: OntologyDeployment | null;
  onDeploy: (version: number, action: DeployAction) => void;
  onDismiss: (deploymentId: string) => void;
}

/**
 * The deployment alerts of the Versions tab and of a version's page: a
 * deployment running, one to finish with a redeploy, one that failed before
 * its swap, and one this visit saw end. Render it only when `alerts` holds one:
 * it is a block of its own in the page's spacing.
 */
export function DeploymentAlerts({
  alerts: { deploying, redeploy, failed, deployed },
  canDeploy,
  running,
  activeVersion,
  servingDeployment,
  onDeploy,
  onDismiss,
}: DeploymentAlertsProps) {
  const { t } = useAppI18n();
  return (
    <SpaceBetween size="l">
      {deploying && (
        <Alert
          type="info"
          header={t("Deploying v{version}", { version: deploying.version })}
        >
          <SpaceBetween size="s">
            <DeploymentSteps deployment={deploying} />
            <RequestedBy deployment={deploying} />
          </SpaceBetween>
        </Alert>
      )}

      {redeploy && (
        <Alert
          type="warning"
          header={t("Redeploy required")}
          action={
            canDeploy && (
              <Button
                disabled={running}
                disabledReason={
                  running ? t("A deployment is running") : undefined
                }
                onClick={() => onDeploy(redeploy.version, "Redeploy")}
              >
                {actionPhrase("Redeploy", redeploy.version, t)}
              </Button>
            )
          }
        >
          <SpaceBetween size="s">
            <Box color="inherit">
              {t(
                "v{version}'s deployment stopped partway, so parts of what is served may still be from the old version. Redeploy v{version} to finish.",
                { version: redeploy.version },
              )}
            </Box>
            <DeploymentSteps deployment={redeploy.attempt} />
            <DeploymentError deployment={redeploy.attempt} />
            <RequestedBy deployment={redeploy.attempt} />
          </SpaceBetween>
        </Alert>
      )}

      {failed && (
        <Alert
          type="error"
          dismissible
          onDismiss={() => onDismiss(failed.deploymentId)}
          header={t("Deployment of v{version} failed", {
            version: failed.version,
          })}
          action={
            canDeploy && (
              <Button
                onClick={() =>
                  onDeploy(
                    failed.version,
                    deployActionLabel(
                      failed.version,
                      activeVersion,
                      servingDeployment,
                    ),
                  )
                }
              >
                {t("Retry")}
              </Button>
            )
          }
        >
          {/* The failed step says that what is served did not change. */}
          <SpaceBetween size="s">
            <DeploymentSteps deployment={failed} />
            <DeploymentError deployment={failed} />
            <RequestedBy deployment={failed} />
          </SpaceBetween>
        </Alert>
      )}

      {deployed && (
        <Alert
          type="success"
          dismissible
          onDismiss={() => onDismiss(deployed.deploymentId)}
          header={t("v{version} is deployed", { version: deployed.version })}
        >
          {t("Database queries use this version within a few minutes.")}
        </Alert>
      )}
    </SpaceBetween>
  );
}
