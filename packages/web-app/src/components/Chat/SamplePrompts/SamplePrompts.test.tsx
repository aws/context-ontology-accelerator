// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import { SamplePrompts } from "./SamplePrompts";
import { STUB_DISCLOSURE, type StructuredSample } from "./structured-samples";

const sample: StructuredSample = {
  label: "Single condition",
  question: "How many households have a YouTube app affinity above 0.8?",
  request: {
    entity: "household",
    metrics: ["member_count"],
    segments: [
      {
        segment: "appAffinity",
        params: {
          app: "https://example.test/affinity/id/app/youtube",
          minScore: 0.8,
        },
      },
    ],
  },
};

describe("SamplePrompts", () => {
  it("sends a structured sample's request on click and discloses the stub", () => {
    const onSelect = vi.fn();
    const onSelectStructured = vi.fn();
    render(
      <SamplePrompts
        questions={[]}
        onSelect={onSelect}
        structuredSamples={[sample]}
        onSelectStructured={onSelectStructured}
      />,
    );
    expect(screen.getByText(STUB_DISCLOSURE)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: sample.question }));
    expect(onSelectStructured).toHaveBeenCalledWith(sample);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("keeps free-text sample questions working", () => {
    const onSelect = vi.fn();
    render(
      <SamplePrompts
        questions={[{ question: "What is revenue?" }]}
        onSelect={onSelect}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "What is revenue?" }));
    expect(onSelect).toHaveBeenCalledWith("What is revenue?");
    expect(screen.queryByText(STUB_DISCLOSURE)).not.toBeInTheDocument();
  });
});
