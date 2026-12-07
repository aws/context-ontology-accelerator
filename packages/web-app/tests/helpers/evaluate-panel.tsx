// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { screen, waitFor } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { expect } from "vitest";
import { EvaluatePanel } from "../../src/pages/EvaluatePanel";
import { renderWithAppProviders } from "./render";

/** The Evaluate page of namespace "namespace" once its catalog loads, with ``segment`` and ``metric`` chosen. */
export async function evaluatePanelWith(segment: string, metric: string) {
  const view = renderWithAppProviders(
    <EvaluatePanel namespaceId="namespace" />,
  );
  await waitFor(() =>
    expect(screen.getByTestId("evaluate-segment")).toBeInTheDocument(),
  );
  const wrapper = createWrapper(view.container);
  for (const [id, value] of [
    ["evaluate-segment", segment],
    ["evaluate-metric", metric],
  ]) {
    const field = wrapper.findSelect(`[data-testid="${id}"]`);
    if (!field) throw new Error(`No select ${id}`);
    field.openDropdown();
    field.selectOptionByValue(value);
  }
  return wrapper;
}
