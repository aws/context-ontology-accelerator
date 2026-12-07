// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Test support: the browser's Fullscreen API, which happy-dom lacks, on the
 * document. A request shows the whole document full screen and fires
 * fullscreenchange, as a browser does; `refuse` rejects every request, as a
 * frame without permission does, and with `deferred` a request waits until
 * the test calls `grant`, as a browser can take a moment to answer. The fake
 * is removed when the test ends.
 */
import { act } from "@testing-library/react";
import { onTestFinished, vi } from "vitest";

export function fakeBrowserFullScreen({
  refuse = false,
  deferred = false,
} = {}) {
  let element: Element | null = null;
  let answer: (() => void) | null = null;
  const change = (next: Element | null) => {
    element = next;
    document.dispatchEvent(new Event("fullscreenchange"));
  };
  const requestFullscreen = vi.fn(async () => {
    if (refuse) throw new TypeError("Permissions check failed");
    if (deferred) await new Promise<void>((resolve) => (answer = resolve));
    change(document.documentElement);
  });
  const exitFullscreen = vi.fn(async () => change(null));
  const own = [
    [document, "fullscreenEnabled", { value: true }],
    [document, "fullscreenElement", { get: () => element }],
    [document, "exitFullscreen", { value: exitFullscreen }],
    [
      document.documentElement,
      "requestFullscreen",
      { value: requestFullscreen },
    ],
  ] as const;
  for (const [target, name, descriptor] of own)
    Object.defineProperty(target, name, { configurable: true, ...descriptor });
  onTestFinished(() => {
    for (const [target, name] of own) Reflect.deleteProperty(target, name);
  });
  return {
    requestFullscreen,
    exitFullscreen,
    /** The browser leaves full screen by itself (Escape, its own controls). */
    leave: () => act(() => change(null)),
    /** Another element of the page goes full screen (a graph's own button). */
    showAlone: (other: Element) => act(() => change(other)),
    /** With `deferred`: the browser grants the waiting request. */
    grant: () => act(async () => answer?.()),
  };
}
