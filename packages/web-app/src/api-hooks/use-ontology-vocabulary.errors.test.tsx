// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ListOntologiesCommand,
  GetOntologyOverviewCommand,
} from "@coa/control-plane-client";
import { useOntologyVocabulary } from "./use-graph-definitions";

const client = vi.hoisted(() => ({ send: vi.fn() }));
vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => client,
}));
const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {children}
  </QueryClientProvider>
);
const cls = { uri: "https://example.test/Household", label: "Household" };

const vocabulary = () =>
  renderHook(() => useOntologyVocabulary("ns"), { wrapper }).result;
const unexpected = (command: unknown) =>
  new Error(
    `unexpected command: ${command instanceof Object ? command.constructor.name : typeof command}`,
  );

beforeEach(() => {
  client.send.mockReset();
});

describe("ontology vocabulary read failures", () => {
  it("reports an ontology-list failure and recovers its class choices on retry", async () => {
    client.send.mockRejectedValueOnce(new Error("ontology list unavailable"));
    const result = vocabulary();
    await waitFor(() =>
      expect(result.current.error?.message).toBe("ontology list unavailable"),
    );
    expect(result.current.classes).toEqual([]);
    client.send.mockImplementation(async (command: unknown) => {
      if (command instanceof ListOntologiesCommand)
        return { ontologies: [{ ontologyId: "o1", name: "Households" }] };
      if (command instanceof GetOntologyOverviewCommand)
        return { classes: [cls] };
      throw unexpected(command);
    });
    await act(async () => {
      await result.current.retry();
    });
    await waitFor(() => expect(result.current.classes).toEqual([cls]));
    expect(result.current.error).toBeNull();
  });

  it("reports a failed overview even when another ontology returns choices, then retries it", async () => {
    let failed = true;
    client.send.mockImplementation(async (command: unknown) => {
      if (command instanceof ListOntologiesCommand)
        return {
          ontologies: [
            { ontologyId: "o1", name: "First" },
            { ontologyId: "o2", name: "Second" },
          ],
        };
      if (command instanceof GetOntologyOverviewCommand) {
        if (command.input.ontologyId === "o1" && failed)
          throw new Error("overview unavailable");
        return { classes: [cls] };
      }
      throw unexpected(command);
    });
    const result = vocabulary();
    await waitFor(() =>
      expect(result.current.error?.message).toBe("overview unavailable"),
    );
    expect(result.current.classes).toEqual([cls]);
    failed = false;
    await act(async () => {
      await result.current.retry();
    });
    await waitFor(() => expect(result.current.error).toBeNull());
    expect(result.current.classes).toEqual([cls]);
  });

  it("keeps a successful empty ontology list distinct from a failed read", async () => {
    client.send.mockResolvedValue({ ontologies: [] });
    const result = vocabulary();
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.error).toBeNull();
    expect(result.current.classes).toEqual([]);
    expect(result.current.properties).toEqual([]);
    expect(client.send).toHaveBeenCalledTimes(1);
  });
});
