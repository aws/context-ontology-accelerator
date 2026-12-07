// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** How many animation frames focusWhenShown keeps trying (about half a second). */
export const FOCUS_ATTEMPTS = 30;

/**
 * Moves the focus to `element` once it can take it, and returns a cancel
 * function.
 *
 * The app layout mounts a split panel's content before it shows the panel,
 * so a focus() at mount does nothing and the focus stays on the link that
 * opened it. This tries again on the next animation frames. It stops as soon
 * as the focus lands, when something else takes the focus first (the user
 * moved on), when the element leaves the page, or after FOCUS_ATTEMPTS frames.
 *
 * `onDone` hears whether the focus landed whenever it stops, except when the
 * element left the page (its replacement can try again) or on cancel.
 */
export function focusWhenShown(
  element: HTMLElement,
  options?: FocusOptions,
  onDone?: (landed: boolean) => void,
): () => void {
  const start = document.activeElement;
  let frame = 0;
  let tries = 0;
  const attempt = () => {
    if (!element.isConnected) return;
    const active = document.activeElement;
    if (active !== start && active !== document.body && active !== element) {
      onDone?.(false);
      return;
    }
    element.focus(options);
    if (document.activeElement === element) onDone?.(true);
    else if (++tries < FOCUS_ATTEMPTS) frame = requestAnimationFrame(attempt);
    else onDone?.(false);
  };
  attempt();
  return () => cancelAnimationFrame(frame);
}
