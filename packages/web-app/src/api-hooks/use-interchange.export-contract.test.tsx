// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiClientProvider } from "@components/ApiClientProvider";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import { OIDCProvider } from "@auth";
import { useExportOssie } from "./use-interchange";

/**
 * The real API client and the real export hook on a graph-only namespace that also
 * holds a metric Create metric wrote. The Ossie export refuses graph_only_namespace and the native file does not
 * hold the metric, so the export must still name it.
 */
vi.mock("@auth", () => ({
  OIDCProvider: { build: vi.fn() },
  UserProvider: ({ children }: { children: React.ReactNode }) => children,
}));

const NS_ID = "550e8400-e29b-41d4-a716-446655440000";
const API = "https://api.example.com";
const NATIVE = JSON.stringify({
  documents: [{ kind: "segment", key: "appAffinity", document: {} }],
  format: "coa-native-governed-model",
  formatVersion: 1,
  loss: [],
  name: NS_ID,
  schema: "urn:coa:schema:governed-model:1",
});
const REFUSAL = {
  code: "graph_only_namespace",
  message:
    "a graph-only namespace has no relational dataset Ossie can hold; nothing is exported. Use the COA-native" +
    " export (export-metrics?documentFormat=coa-native, format coa-native-governed-model). The legacy-store metrics" +
    " ['main_legacy'] are in neither file: export them with Export OSI (OSI 1.0), which reads the legacy metric store.",
};

const runtimeContext = {
  apiEndpoint: `${API}/`,
  oidcConfig: { authority: "https://auth", clientId: "client" },
} as unknown as React.ContextType<typeof RuntimeConfigContext>;

function response(status: number, body: unknown) {
  return {
    ok: status < 400,
    status,
    headers: new Headers(),
    text: () => Promise.resolve(JSON.stringify(body)),
  };
}

describe("useExportOssie on a graph-only namespace with a legacy-store metric", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.mocked(OIDCProvider.build).mockReturnValue({
      getIdToken: vi.fn().mockResolvedValue("id-token"),
    } as unknown as ReturnType<typeof OIDCProvider.build>);
  });

  it("downloads the COA-native file and names the metric neither file holds", async () => {
    const fetchMock = vi.fn((url: string) => {
      if (url.endsWith("/export-metrics?documentFormat=ossie"))
        return Promise.resolve(response(400, REFUSAL));
      if (url.endsWith("/export-metrics?documentFormat=coa-native"))
        return Promise.resolve(response(200, { content: NATIVE }));
      if (url.startsWith(`${API}/namespaces/${NS_ID}/metrics?`))
        return Promise.resolve(
          response(200, { metrics: [{ name: "main_legacy" }] }),
        );
      return Promise.resolve(response(404, { message: `unexpected ${url}` }));
    });
    vi.stubGlobal("fetch", fetchMock);
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <RuntimeConfigContext.Provider value={runtimeContext}>
        <QueryClientProvider client={queryClient}>
          <ApiClientProvider>{children}</ApiClientProvider>
        </QueryClientProvider>
      </RuntimeConfigContext.Provider>
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), { wrapper });
    let exported:
      | Awaited<ReturnType<typeof result.current.mutateAsync>>
      | undefined;
    await act(async () => {
      exported = await result.current.mutateAsync();
    });
    expect(exported?.files.map((f) => f.name)).toEqual([
      `${NS_ID}.coa-native.json`,
    ]);
    expect(exported?.notExported).toEqual([
      { object: "metric:main_legacy", reason: "legacy_metric" },
    ]);
    const listed = fetchMock.mock.calls
      .map(([url]) => url)
      .filter((url) => url.startsWith(`${API}/namespaces/${NS_ID}/metrics?`));
    expect(listed.length).toBeGreaterThan(0);
    for (const url of listed)
      expect(new URL(url).searchParams.get("view")).toBe("metrics");
  });
});
