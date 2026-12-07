// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@components/ApiClientProvider";
import {
  definitionTextPath,
  useCoaNativeExport,
} from "./use-graph-definitions";

const mockGet = vi.fn();
vi.mock("@components/ApiClientProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@components/ApiClientProvider")>()),
  useApiClient: () => ({ get: mockGet }),
}));

const wrapper: React.FC<React.PropsWithChildren> = ({ children }) => (
  <QueryClientProvider client={new QueryClient()}>
    {children}
  </QueryClientProvider>
);

describe("useCoaNativeExport", () => {
  beforeEach(() => {
    mockGet.mockReset();
  });

  it("reads the selected native export and keeps its governed definitions", async () => {
    const segment = {
      kind: "segment",
      key: "households",
      document: { name: "households", body: { sparql: {} } },
    };
    mockGet.mockResolvedValue({
      documentFormat: "coa-native",
      content: JSON.stringify({ documents: [segment] }),
    });
    const { result } = renderHook(() => useCoaNativeExport("ns-1"), {
      wrapper,
    });
    await waitFor(() =>
      expect(result.current.data).toEqual({ documents: [segment] }),
    );
    expect(mockGet).toHaveBeenCalledWith(
      "/namespaces/ns-1/export-metrics?documentFormat=coa-native",
    );
  });

  it("does not retry a refusal: a role without read rights gets its answer at once", async () => {
    mockGet.mockRejectedValue(
      new ApiError(403, "FORBIDDEN", "User is not authorized"),
    );
    const { result } = renderHook(() => useCoaNativeExport("ns-1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.error).toBeInstanceOf(ApiError), {
      timeout: 1500,
    });
    expect(mockGet).toHaveBeenCalledTimes(1);
  });
});

describe("definitionTextPath", () => {
  it.each(["json", "yaml"] as const)(
    "selects and encodes a stored graph segment as %s",
    (format) => {
      expect(
        definitionTextPath(
          "ns-1",
          { kind: "segment", segmentId: "a/b" },
          format,
        ),
      ).toBe(
        `/namespaces/ns-1/export-metrics?documentFormat=coa-native&kind=segment&key=a%2Fb&as=${format}`,
      );
    },
  );

  it.each(["json", "yaml"] as const)(
    "selects and encodes a metric record as %s",
    (format) => {
      expect(
        definitionTextPath("ns-1", { kind: "record", name: "a/b" }, format),
      ).toBe(
        `/namespaces/ns-1/export-metrics?documentFormat=metric-records&name=a%2Fb&as=${format}`,
      );
    },
  );
});
