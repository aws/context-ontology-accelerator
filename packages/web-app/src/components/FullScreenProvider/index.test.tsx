// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { fakeBrowserFullScreen } from "./fake-browser-full-screen";
import { FullScreenProvider, useFullScreen } from "./index";

let renders = 0;
let mode: ReturnType<typeof useFullScreen> | null = null;

/** Reads the mode as the app shell does, and counts its renders. */
function Consumer() {
  mode = useFullScreen();
  renders += 1;
  return <p>{mode.fullScreen ? "full screen" : "page"}</p>;
}

function renderMode() {
  renders = 0;
  render(
    <FullScreenProvider>
      <Consumer />
    </FullScreenProvider>,
  );
}

/** Turns the mode on or off, and lets the browser's answer arrive. */
async function setMode(on: boolean) {
  await act(async () => mode?.setFullScreen(on));
}

describe("FullScreenProvider", () => {
  it("is off, and outside a provider stays off whatever is asked", async () => {
    render(<Consumer />);
    expect(screen.getByText("page")).toBeInTheDocument();
    await setMode(true);
    expect(screen.getByText("page")).toBeInTheDocument();
  });

  it("turns on and off", async () => {
    renderMode();
    expect(screen.getByText("page")).toBeInTheDocument();
    await setMode(true);
    expect(screen.getByText("full screen")).toBeInTheDocument();
    await setMode(false);
    expect(screen.getByText("page")).toBeInTheDocument();
  });

  it("does not render its consumers again when set to the value it has", async () => {
    renderMode();
    const before = renders;
    await setMode(false);
    await setMode(false);
    expect(renders).toBe(before);
    await setMode(true);
    const on = renders;
    await setMode(true);
    expect(renders).toBe(on);
  });

  it("works where the browser offers no full screen", async () => {
    renderMode();
    expect(document.documentElement.requestFullscreen).toBeUndefined();
    await setMode(true);
    expect(screen.getByText("full screen")).toBeInTheDocument();
  });

  it("asks the browser to show the whole page full screen, and leaves it with the mode", async () => {
    const browser = fakeBrowserFullScreen();
    renderMode();
    await setMode(true);
    expect(browser.requestFullscreen).toHaveBeenCalledTimes(1);
    expect(document.fullscreenElement).toBe(document.documentElement);
    await setMode(false);
    expect(browser.exitFullscreen).toHaveBeenCalledTimes(1);
    expect(document.fullscreenElement).toBeNull();
    expect(screen.getByText("page")).toBeInTheDocument();
  });

  it("stays on when the browser refuses full screen", async () => {
    const browser = fakeBrowserFullScreen({ refuse: true });
    renderMode();
    await setMode(true);
    expect(browser.requestFullscreen).toHaveBeenCalledTimes(1);
    expect(screen.getByText("full screen")).toBeInTheDocument();
    await setMode(false);
    // Nothing to leave.
    expect(browser.exitFullscreen).not.toHaveBeenCalled();
  });

  it("leaves the browser's full screen when the mode turned off before the browser granted it", async () => {
    const browser = fakeBrowserFullScreen({ deferred: true });
    renderMode();
    await setMode(true);
    expect(browser.requestFullscreen).toHaveBeenCalledTimes(1);
    // A quick second press, or the page closing: nothing is full screen yet.
    await setMode(false);
    expect(browser.exitFullscreen).not.toHaveBeenCalled();
    await browser.grant();
    await waitFor(() =>
      expect(browser.exitFullscreen).toHaveBeenCalledTimes(1),
    );
    expect(document.fullscreenElement).toBeNull();
    expect(screen.getByText("page")).toBeInTheDocument();
  });

  it("keeps the browser's full screen when the mode is on again by the time it is granted", async () => {
    const browser = fakeBrowserFullScreen({ deferred: true });
    renderMode();
    await setMode(true);
    await setMode(false);
    await setMode(true);
    await browser.grant();
    expect(document.fullscreenElement).toBe(document.documentElement);
    expect(browser.exitFullscreen).not.toHaveBeenCalled();
    expect(screen.getByText("full screen")).toBeInTheDocument();
  });

  it("turns off when the browser leaves full screen", async () => {
    const browser = fakeBrowserFullScreen();
    renderMode();
    await setMode(true);
    expect(screen.getByText("full screen")).toBeInTheDocument();
    browser.leave();
    expect(screen.getByText("page")).toBeInTheDocument();
  });

  it("leaves alone a full screen that another part of the page asked for", async () => {
    const browser = fakeBrowserFullScreen();
    renderMode();
    const graph = document.body.appendChild(document.createElement("div"));
    browser.showAlone(graph);
    await setMode(true);
    expect(browser.requestFullscreen).not.toHaveBeenCalled();
    await setMode(false);
    expect(browser.exitFullscreen).not.toHaveBeenCalled();
    expect(document.fullscreenElement).toBe(graph);
    graph.remove();
  });
});
