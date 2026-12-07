// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  useMutation,
  useQueryClient,
  UseMutationOptions,
} from "@tanstack/react-query";
import {
  StopSourceIngestionCommand,
  ControlPlaneServiceServiceException,
} from "@coa/control-plane-client";
import type {
  StopSourceIngestionCommandInput,
  StopSourceIngestionCommandOutput,
} from "@coa/control-plane-client";
import { useControlPlaneClient } from "@components/ControlPlaneClientProvider";

/**
 * The run the caller is stopping, as read from the source
 * (`documentDetails.currentRunId` / `ingestionGeneration`), plus a fresh
 * idempotency token. Naming the run means a stop sent late cannot stop a later
 * run: the API answers 409 `RUN_CHANGED` instead.
 */
export type StopIngestionVariables = Pick<
  StopSourceIngestionCommandInput,
  "expectedRunId" | "expectedGeneration" | "clientRequestToken"
>;

export function useStopIngestion(
  namespaceId: string,
  sourceId: string,
  options?: Omit<
    UseMutationOptions<
      StopSourceIngestionCommandOutput,
      ControlPlaneServiceServiceException,
      StopIngestionVariables
    >,
    "mutationFn"
  >,
) {
  const client = useControlPlaneClient();
  const queryClient = useQueryClient();

  return useMutation<
    StopSourceIngestionCommandOutput,
    ControlPlaneServiceServiceException,
    StopIngestionVariables
  >({
    // Spread first so the caller's onSuccess cannot replace the invalidation
    // below; it is called from inside it instead.
    ...options,
    mutationFn: (variables: StopIngestionVariables) =>
      client.send(
        new StopSourceIngestionCommand({ namespaceId, sourceId, ...variables }),
      ),
    onSuccess: (...args) => {
      // The source is now STOPPING. Refetching it shows that status, and
      // useGetSource keeps polling while it lasts, so the page reaches
      // SCAN_STOPPED or STOP_FAILED on its own.
      queryClient.invalidateQueries({
        queryKey: ["source", namespaceId, sourceId],
      });
      return options?.onSuccess?.(...args);
    },
  });
}
