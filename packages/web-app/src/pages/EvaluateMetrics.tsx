// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { useParams } from "react-router-dom";
import { EvaluatePanel } from "./EvaluatePanel";

/** The namespace's Evaluate page: one structured EvaluateMetrics call at a time. */
export const EvaluateMetrics: React.FC = () => {
  const { namespaceId } = useParams<{ namespaceId: string }>();
  return <EvaluatePanel namespaceId={namespaceId ?? ""} />;
};
