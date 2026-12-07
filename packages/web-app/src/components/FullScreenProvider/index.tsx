// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * FullScreenProvider: lets a page ask the app shell to hide its chrome (the
 * top navigation, breadcrumbs, side navigation, notifications, split panel
 * and version badge), so the page fills the window; the drawers stay, so a
 * page's help still opens. Mirrors the SplitPanelProvider pattern: the shell
 * reads `fullScreen`, a page calls `setFullScreen`.
 *
 * Turning it on also asks the browser to show the whole document full screen,
 * where it offers that; a refusal leaves the in-app mode on. The whole
 * document, not one element, goes full screen, so dialogs, popovers and
 * dropdowns rendered into document.body stay visible. When the browser leaves
 * full screen (Escape, or its own controls), the mode turns off too.
 */
import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

interface FullScreenContextValue {
  /** A page asked the shell to hide its chrome. */
  fullScreen: boolean;
  setFullScreen: (on: boolean) => void;
}

const FullScreenContext = createContext<FullScreenContextValue>({
  fullScreen: false,
  setFullScreen: () => {},
});

/**
 * Asks the browser to show the whole document full screen, where it can. The
 * request is made before the first await, so it still counts as part of the
 * click that asked for it. When the mode was turned off while the browser was
 * still answering (a quick second press, or the page closing), the full
 * screen it then shows is left at once.
 */
async function enterBrowserFullScreen(
  stillWanted: () => boolean,
): Promise<void> {
  const root = document.documentElement;
  if (
    document.fullscreenElement ||
    !document.fullscreenEnabled ||
    typeof root.requestFullscreen !== "function"
  )
    return;
  try {
    await root.requestFullscreen();
  } catch {
    // Refused (a frame without permission, say): the in-app mode still applies.
    return;
  }
  if (!stillWanted()) await leaveBrowserFullScreen();
}

/** Leaves the browser's full screen, when it shows the document this mode asked for. */
async function leaveBrowserFullScreen(): Promise<void> {
  if (document.fullscreenElement !== document.documentElement) return;
  try {
    await document.exitFullscreen();
  } catch {
    // Already left.
  }
}

export function FullScreenProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [fullScreen, setState] = useState(false);
  // The mode last asked for, read when the browser answers a request.
  const wanted = useRef(false);

  // Setting the value the mode already has keeps the state, so consumers do
  // not render again.
  const setFullScreen = useCallback((on: boolean) => {
    wanted.current = on;
    setState(on);
    void (on
      ? enterBrowserFullScreen(() => wanted.current)
      : leaveBrowserFullScreen());
  }, []);

  useEffect(() => {
    if (!fullScreen) return;
    const onChange = () => {
      if (document.fullscreenElement) return;
      wanted.current = false;
      setState(false);
    };
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, [fullScreen]);

  const value = useMemo(
    () => ({ fullScreen, setFullScreen }),
    [fullScreen, setFullScreen],
  );
  return (
    <FullScreenContext.Provider value={value}>
      {children}
    </FullScreenContext.Provider>
  );
}

export function useFullScreen() {
  return useContext(FullScreenContext);
}
