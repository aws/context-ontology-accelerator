// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useLayoutEffect, useRef, useState } from "react";
import Box from "@cloudscape-design/components/box";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Steps from "@cloudscape-design/components/steps";
import type { StatusIndicatorProps } from "@cloudscape-design/components/status-indicator";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import type { OntologyDeployment } from "../../../services/ontology-engine";
import {
  DEPLOY_STEP_LABELS,
  DEPLOY_STEPS,
  deployStepState,
  type DeployStepState,
} from "./versions-helpers";

const STEP_INDICATOR: Record<
  DeployStepState,
  { type: StatusIndicatorProps.Type; ariaLabel: AppMessage }
> = {
  done: { type: "success", ariaLabel: "Done" },
  failed: { type: "error", ariaLabel: "Failed" },
  "in-progress": { type: "in-progress", ariaLabel: "In progress" },
  pending: { type: "pending", ariaLabel: "Not started" },
};

/** Below this width six steps side by side would squeeze their labels. */
const HORIZONTAL_MIN_WIDTH = 720;

/** Whether the element is laid out narrower than `width`; unmeasured counts as wide. */
function useNarrowerThan(
  ref: React.RefObject<HTMLElement | null>,
  width: number,
): boolean {
  const [narrow, setNarrow] = useState(false);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const measure = () => {
      const shown = element.getBoundingClientRect().width;
      setNarrow(shown > 0 && shown < width);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref, width]);
  return narrow;
}

/**
 * The six steps of a deployment, each with its state. Side by side where there
 * is room; one under the other in a narrow space, or when `vertical`. A step
 * is retried before it fails, and a failed one stops the deployment, so the
 * failed step says that the deployment stopped there, and whether that was
 * before it changed what is served or after (`partial`: the engine's
 * may-have-moved, which leaves the version Partially deployed).
 */
export function DeploymentSteps({
  deployment,
  vertical = false,
}: {
  deployment: Pick<OntologyDeployment, "status" | "progress" | "partial">;
  vertical?: boolean;
}) {
  const { t } = useAppI18n();
  const ref = useRef<HTMLDivElement>(null);
  const narrow = useNarrowerThan(ref, HORIZONTAL_MIN_WIDTH);
  return (
    <div ref={ref}>
      <Steps
        orientation={vertical || narrow ? "vertical" : "horizontal"}
        ariaLabel={t("Deployment steps")}
        steps={DEPLOY_STEPS.map((step) => {
          const state = deployStepState(deployment, step);
          const indicator = STEP_INDICATOR[state];
          return {
            status: indicator.type,
            statusIconAriaLabel: t(indicator.ariaLabel),
            header: t(DEPLOY_STEP_LABELS[step]),
            details:
              state !== "failed"
                ? undefined
                : deployment.partial
                  ? t(
                      "The deployment stopped here, after it began to change what is served.",
                    )
                  : t(
                      "The deployment stopped here, before it changed what is served.",
                    ),
          };
        })}
      />
    </div>
  );
}

/**
 * A failed deployment's own error message, behind Details: it is the engine's,
 * and the steps above it already say where the deployment stopped.
 */
export function DeploymentError({
  deployment,
}: {
  deployment: Pick<OntologyDeployment, "error">;
}) {
  const { t } = useAppI18n();
  if (!deployment.error) return null;
  return (
    <ExpandableSection headerText={t("Details")}>
      <Box variant="code">{deployment.error}</Box>
    </ExpandableSection>
  );
}
