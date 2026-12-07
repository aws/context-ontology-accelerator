// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ChatMessage } from "@app-types";

/**
 * The newest assistant message that has finished, with an answer or an error.
 * The open rationale panel moves to it, so a clarification or an error is not
 * shown next to the previous request's rationale.
 */
export function latestFinishedMessage(
  messages: readonly ChatMessage[],
): ChatMessage | undefined {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role === "assistant" && (m.response || m.error)) return m;
  }
  return undefined;
}
