// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { afterEach, describe, expect, it, vi } from "vitest";
import { isApplePlatform } from "./platform";

describe("isApplePlatform", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    ["Chrome on a Mac", { userAgentData: { platform: "macOS" } }],
    ["Safari on a Mac", { platform: "MacIntel" }],
    [
      "an iPad, which asks for desktop sites as a Mac",
      { platform: "MacIntel" },
    ],
    ["an older iPad", { platform: "iPad" }],
    ["an iPhone", { platform: "iPhone" }],
  ])("is true for %s", (_name, hints) => {
    expect(isApplePlatform(hints)).toBe(true);
  });

  it.each([
    ["Chrome on Windows", { userAgentData: { platform: "Windows" } }],
    ["Firefox on Windows", { platform: "Win32" }],
    ["Linux", { platform: "Linux x86_64" }],
    ["Android", { userAgentData: { platform: "Android" } }],
    ["a browser that says nothing", {}],
  ])("is false for %s", (_name, hints) => {
    expect(isApplePlatform(hints)).toBe(false);
  });

  it("reads the client hint first, and the older platform when the hint is empty", () => {
    expect(
      isApplePlatform({
        userAgentData: { platform: "Windows" },
        platform: "MacIntel",
      }),
    ).toBe(false);
    expect(
      isApplePlatform({
        userAgentData: { platform: "" },
        platform: "MacIntel",
      }),
    ).toBe(true);
  });

  it("asks the browser's navigator by default", () => {
    const platform = vi.spyOn(navigator, "platform", "get");
    platform.mockReturnValue("MacIntel");
    expect(isApplePlatform()).toBe(true);
    platform.mockReturnValue("Win32");
    expect(isApplePlatform()).toBe(false);
  });

  it("is false where there is no navigator", () => {
    // Removed, not set to undefined: reading an undeclared `navigator` throws,
    // which is what the guard is for.
    const own = Object.getOwnPropertyDescriptor(globalThis, "navigator");
    delete (globalThis as { navigator?: Navigator }).navigator;
    try {
      expect(typeof navigator).toBe("undefined");
      expect(isApplePlatform()).toBe(false);
    } finally {
      if (own) Object.defineProperty(globalThis, "navigator", own);
    }
  });
});
