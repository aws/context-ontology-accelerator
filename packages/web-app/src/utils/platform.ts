// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * What a browser says of the platform it runs on. Chromium browsers answer in
 * `userAgentData` (User-Agent Client Hints), which the DOM types do not
 * declare yet; every browser still fills the older `platform`.
 */
export interface PlatformHints {
  readonly userAgentData?: { readonly platform?: string };
  readonly platform?: string;
}

/**
 * True on a Mac, an iPad or an iPhone, where the Command key (⌘) does what
 * Ctrl does elsewhere, so a shortcut is named with ⌘ there. An iPad asks for
 * desktop sites as a Mac ("MacIntel"), so the same test covers it. False
 * where there is no navigator to ask.
 */
export function isApplePlatform(
  hints: PlatformHints | undefined = typeof navigator === "undefined"
    ? undefined
    : navigator,
): boolean {
  // An empty client hint (the browser withholds it) falls back too.
  const platform = hints?.userAgentData?.platform || hints?.platform || "";
  return /mac|iphone|ipad/i.test(platform);
}
