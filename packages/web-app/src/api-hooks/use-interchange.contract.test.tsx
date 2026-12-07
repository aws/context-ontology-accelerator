// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiClientProvider, ApiError } from "@components/ApiClientProvider";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import { OIDCProvider } from "@auth";
import { useImportInterchangeFile } from "./use-interchange";

/**
 * The real API client and the real import hook on the server's refusal of a file naming a
 * source the namespace does not hold. The dialog shows `Import failed: ${error.message}`
 * (MetricInterchange.test.tsx), so the server's sentence must arrive as the error's message.
 */
vi.mock("@auth", () => ({
  OIDCProvider: { build: vi.fn() },
  UserProvider: ({ children }: { children: React.ReactNode }) => children,
}));

const NS_ID = "550e8400-e29b-41d4-a716-446655440000";
const OSSIE = JSON.stringify({
  version: "0.2.0.dev0",
  name: NS_ID,
  datasets: [{ name: "orders", source: "sales.orders" }],
});
const UPLOAD_URL = "https://bucket.example.com/upload";
const NOT_REGISTERED = `sources ['nope'] are not registered in namespace '${NS_ID}'`;

const runtimeContext = {
  apiEndpoint: "https://api.example.com/",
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

/** The upload URL, the upload, then the import answered with ``status`` and ``body``. */
function serverAnswering(status: number, body: unknown) {
  const fetchMock = vi.fn((url: string) => {
    if (url.endsWith("/import-osi/upload-url"))
      return Promise.resolve(
        response(200, {
          uploadUrl: UPLOAD_URL,
          s3Key: `${NS_ID}/imports/u1/tv.yaml`,
        }),
      );
    if (url === UPLOAD_URL) return Promise.resolve(response(200, {}));
    return Promise.resolve(response(status, body));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

async function importRefusal(): Promise<ApiError> {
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
  const { result } = renderHook(() => useImportInterchangeFile(NS_ID), {
    wrapper,
  });
  const file = new File([OSSIE], "tv.json", { type: "application/json" });
  vi.spyOn(file, "text").mockResolvedValue(OSSIE);
  await act(async () => {
    await result.current.mutateAsync({ file }).catch(() => undefined);
  });
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(result.current.error).toBeInstanceOf(ApiError);
  return result.current.error as ApiError;
}

describe("useImportInterchangeFile on a source the namespace does not hold", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.mocked(OIDCProvider.build).mockReturnValue({
      getIdToken: vi.fn().mockResolvedValue("id-token"),
    } as unknown as ReturnType<typeof OIDCProvider.build>);
  });

  it("carries the server's 404 sentence as the error message", async () => {
    const fetchMock = serverAnswering(404, { message: NOT_REGISTERED });
    const error = await importRefusal();
    expect([error.status, error.message]).toEqual([404, NOT_REGISTERED]);
    expect(fetchMock.mock.calls.map(([url]) => url).at(-1)).toBe(
      `https://api.example.com/namespaces/${NS_ID}/import-metrics`,
    );
  });

  it("still carries the sentence of the 400 the catalog answered before", async () => {
    serverAnswering(400, {
      code: "invalid_dataset",
      message: "source 'nope' is not registered here",
    });
    const error = await importRefusal();
    expect([error.status, error.code, error.message]).toEqual([
      400,
      "invalid_dataset",
      "source 'nope' is not registered here",
    ]);
  });
});
