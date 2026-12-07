// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Metric as GeneratedMetric } from "@coa/control-plane-client";
import { describe, expectTypeOf, it } from "vitest";
import type { Metric } from "./use-metrics";

describe("Metric", () => {
  it("is the generated Smithy Metric, with the members the API always sends narrowed to present", () => {
    expectTypeOf<keyof Metric>().toEqualTypeOf<keyof GeneratedMetric>();
    expectTypeOf<Metric>().toMatchTypeOf<GeneratedMetric>();
    expectTypeOf<Metric["kind"]>().toEqualTypeOf<
      NonNullable<GeneratedMetric["kind"]>
    >();
    expectTypeOf<Metric["defaultTimeGrain"]>().toEqualTypeOf<
      GeneratedMetric["defaultTimeGrain"]
    >();
  });
});
