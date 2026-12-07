// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useMemo } from "react";
import { useListSources } from "./use-list-sources";

export function useSourceNameById(namespaceId: string): Map<string, string> {
  const { data } = useListSources(namespaceId);
  return useSourceNames(data);
}

export function useSourceNames(
  data: ReturnType<typeof useListSources>["data"],
) {
  return useMemo(() => {
    const map = new Map<string, string>();
    const items = data?.pages.flatMap((p) => p.items ?? []) ?? [];
    for (const s of items) {
      if (s.sourceId) map.set(s.sourceId, s.name ?? s.sourceId);
    }
    return map;
  }, [data]);
}
