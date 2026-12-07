// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { afterEach, describe, expect, it, vi } from "vitest";

import { FOCUS_ATTEMPTS, focusWhenShown } from "./focus";

/** An element that refuses the focus for its first `refusals` calls, as a hidden panel's content does. */
function target(refusals: number) {
  const element = document.createElement("div");
  element.tabIndex = -1;
  document.body.append(element);
  const focus = HTMLElement.prototype.focus;
  let calls = 0;
  element.focus = function (options?: FocusOptions) {
    calls += 1;
    if (calls > refusals) focus.call(this, options);
  };
  return { element, calls: () => calls };
}

describe("focusWhenShown", () => {
  afterEach(() => {
    document.body.replaceChildren();
    vi.useRealTimers();
  });

  it("focuses at once when it can", () => {
    const { element, calls } = target(0);
    focusWhenShown(element);
    expect(document.activeElement).toBe(element);
    expect(calls()).toBe(1);
  });

  it("tries again on the next frames until the element takes the focus", async () => {
    const { element } = target(3);
    focusWhenShown(element);
    expect(document.activeElement).not.toBe(element);
    await vi.waitFor(() => expect(document.activeElement).toBe(element));
  });

  it("gives up after its attempts", async () => {
    const { element, calls } = target(Number.MAX_SAFE_INTEGER);
    focusWhenShown(element);
    await vi.waitFor(() => expect(calls()).toBe(FOCUS_ATTEMPTS));
    await new Promise((r) => setTimeout(r, 100));
    expect(calls()).toBe(FOCUS_ATTEMPTS);
  });

  it("leaves the focus alone once something else took it", async () => {
    const { element, calls } = target(Number.MAX_SAFE_INTEGER);
    const other = document.createElement("button");
    document.body.append(other);
    focusWhenShown(element);
    other.focus();
    await new Promise((r) => setTimeout(r, 100));
    expect(document.activeElement).toBe(other);
    expect(calls()).toBeLessThan(FOCUS_ATTEMPTS);
  });

  it("says whether the focus landed, but not when the element left the page", async () => {
    const landed = vi.fn();
    focusWhenShown(target(2).element, undefined, landed);
    await vi.waitFor(() => expect(landed).toHaveBeenCalledWith(true));

    const missed = vi.fn();
    focusWhenShown(target(Number.MAX_SAFE_INTEGER).element, undefined, missed);
    await vi.waitFor(() => expect(missed).toHaveBeenCalledWith(false));

    const replaced = vi.fn();
    const gone = target(Number.MAX_SAFE_INTEGER).element;
    focusWhenShown(gone, undefined, replaced);
    gone.remove();
    await new Promise((r) => setTimeout(r, 100));
    expect(replaced).not.toHaveBeenCalled();
  });

  it("stops when cancelled", async () => {
    const { element, calls } = target(Number.MAX_SAFE_INTEGER);
    const cancel = focusWhenShown(element);
    cancel();
    await new Promise((r) => setTimeout(r, 100));
    expect(calls()).toBe(1);
  });
});
