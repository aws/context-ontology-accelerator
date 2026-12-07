// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

export type ConfidenceBand = "High" | "Medium" | "Low";

// Display bands only, independent of the backend routing filter. A score is banded at its whole percent, so 0.796
// is High.
const HIGH_MIN_PERCENT = 80;
const MEDIUM_MIN_PERCENT = 50;

/** The display band of an answer's confidence (0-1); null when it is missing or not a finite number. */
export function confidenceBand(
  confidence: number | undefined,
): ConfidenceBand | null {
  if (confidence === undefined || !Number.isFinite(confidence)) return null;
  const percent = Math.round(Math.min(1, Math.max(0, confidence)) * 100);
  if (percent >= HIGH_MIN_PERCENT) return "High";
  if (percent >= MEDIUM_MIN_PERCENT) return "Medium";
  return "Low";
}
