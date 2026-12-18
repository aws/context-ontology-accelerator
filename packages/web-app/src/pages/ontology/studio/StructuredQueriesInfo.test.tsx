// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StructuredQueriesInfo } from "./StructuredQueriesInfo";
import { STRUCTURED_QUERIES } from "./studio-messages";

describe("StructuredQueriesInfo", () => {
  it("says what structured queries are, in the words of the designer's help", () => {
    render(<StructuredQueriesInfo />);
    expect(screen.queryByText(STRUCTURED_QUERIES)).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "What structured queries are" }),
    );
    expect(screen.getByText(STRUCTURED_QUERIES)).toBeTruthy();
  });
});
