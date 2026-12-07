// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { act, renderHook } from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { describe, expect, it, onTestFinished, vi } from "vitest";
import {
  FullScreenProvider,
  useFullScreen,
} from "@components/FullScreenProvider";
import {
  useShellLayout,
  useSplitPanelSize,
  type SplitPanelPosition,
} from "./shell-layout";

const DESIGNER = "/namespaces/ns/ontology/proposals/p-1/designer";
const OTHER_DESIGNER = "/namespaces/ns/ontology/proposals/p-2/designer";
const PROPOSAL = "/namespaces/ns/ontology/proposals/p-1";

/** The shell's layout on `path`, with a way to move to another route and to ask for full screen. */
function renderShell(path: string) {
  return renderHook(
    () => ({
      shell: useShellLayout(),
      navigate: useNavigate(),
      mode: useFullScreen(),
    }),
    {
      wrapper: ({ children }: { children: React.ReactNode }) => (
        <MemoryRouter initialEntries={[path]}>
          <FullScreenProvider>{children}</FullScreenProvider>
        </MemoryRouter>
      ),
    },
  );
}

describe("useShellLayout", () => {
  it("closes the side navigation and lifts the width cap on the designer only", () => {
    const { result } = renderShell(PROPOSAL);
    expect(result.current.shell.navigationOpen).toBe(true);
    expect(result.current.shell.maxContentWidth).toBeUndefined();
    act(() => result.current.navigate(DESIGNER));
    expect(result.current.shell.navigationOpen).toBe(false);
    expect(result.current.shell.maxContentWidth).toBe(Number.MAX_VALUE);
  });

  it("keeps the user's navigation choice on designer pages, apart from the other pages'", () => {
    const { result } = renderShell(DESIGNER);
    act(() => result.current.shell.setNavigationOpen(true));
    expect(result.current.shell.navigationOpen).toBe(true);
    // Another proposal's designer keeps it open.
    act(() => result.current.navigate(OTHER_DESIGNER));
    expect(result.current.shell.navigationOpen).toBe(true);
    // Closing it on another page leaves the designer's choice alone.
    act(() => result.current.navigate(PROPOSAL));
    act(() => result.current.shell.setNavigationOpen(false));
    expect(result.current.shell.navigationOpen).toBe(false);
    act(() => result.current.navigate(DESIGNER));
    expect(result.current.shell.navigationOpen).toBe(true);
    act(() => result.current.navigate(PROPOSAL));
    expect(result.current.shell.navigationOpen).toBe(false);
  });

  it("hides the chrome only while the designer is full screen, and shows it again on another route", () => {
    const { result } = renderShell(DESIGNER);
    expect(result.current.shell.chromeHidden).toBe(false);
    act(() => result.current.mode.setFullScreen(true));
    expect(result.current.shell.chromeHidden).toBe(true);
    // Still asked for (the designer turns it off as it closes), but only
    // the designer is shown full screen.
    act(() => result.current.navigate(PROPOSAL));
    expect(result.current.mode.fullScreen).toBe(true);
    expect(result.current.shell.chromeHidden).toBe(false);
    act(() => result.current.navigate(DESIGNER));
    act(() => result.current.mode.setFullScreen(false));
    expect(result.current.shell.chromeHidden).toBe(false);
  });
});

describe("useSplitPanelSize", () => {
  /** A window `width` by `height`, as the app layout measures it. */
  function windowOf(width: number, height: number) {
    const root = document.documentElement;
    const spies = [
      vi.spyOn(root, "clientWidth", "get").mockReturnValue(width),
      vi.spyOn(root, "clientHeight", "get").mockReturnValue(height),
    ];
    onTestFinished(() => spies.forEach((spy) => spy.mockRestore()));
  }

  function renderSize(position: SplitPanelPosition) {
    return renderHook((p: SplitPanelPosition) => useSplitPanelSize(p), {
      initialProps: position,
    });
  }

  it("opens at the app layout's default for each position: a third of the width at the side, half the height at the bottom", () => {
    windowOf(1440, 900);
    const { result, rerender } = renderSize("side");
    expect(result.current[0]).toBe(480);
    rerender("bottom");
    expect(result.current[0]).toBe(450);
  });

  it("keeps the width dragged at the side apart from the height dragged at the bottom", () => {
    windowOf(1440, 900);
    const { result, rerender } = renderSize("side");
    act(() => result.current[1](700));
    expect(result.current[0]).toBe(700);
    // The next panel at the bottom (moved there in its preferences) is not 700 tall.
    rerender("bottom");
    expect(result.current[0]).toBe(450);
    act(() => result.current[1](250));
    expect(result.current[0]).toBe(250);
    // Nor is the next one at the side (an instance) 250 wide.
    rerender("side");
    expect(result.current[0]).toBe(700);
    rerender("bottom");
    expect(result.current[0]).toBe(250);
  });
});
