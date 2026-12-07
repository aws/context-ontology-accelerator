// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ImportMetricsInput } from "@coa/control-plane-client";
import { describe, expectTypeOf, it } from "vitest";
import type { InterchangeFormat } from "./use-interchange";

describe("recognized interchange formats", () => {
  it("keeps the generated file-format subset and the unknown result", () => {
    expectTypeOf<InterchangeFormat>().toEqualTypeOf<
      | Extract<
          ImportMetricsInput["documentFormat"],
          "ossie" | "coa-native" | "osi"
        >
      | "unknown"
    >();
    expectTypeOf<"metric-records">().not.toMatchTypeOf<InterchangeFormat>();
    expectTypeOf<"governed-documents">().not.toMatchTypeOf<InterchangeFormat>();
  });
});
