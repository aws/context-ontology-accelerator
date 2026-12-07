// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { VersionHelpPanel, type VersionHelpTopic } from "./VersionHelpPanel";

function panel(
  focusRequest: number,
  focusTarget: { current: VersionHelpTopic | null },
) {
  return (
    <LocaleProvider>
      <VersionHelpPanel focusRequest={focusRequest} focusTarget={focusTarget} />
    </LocaleProvider>
  );
}

describe("VersionHelpPanel", () => {
  afterEach(() => window.localStorage.clear());

  it("says what the page shows, the shared definitions and statuses, the source, the changes and each deployment step", () => {
    render(panel(0, { current: null }));
    expect(screen.getAllByRole("heading").map((h) => h.textContent)).toEqual([
      "About the version page",
      "Definitions",
      "Status",
      "Version source",
      "Changes",
      "Deploy, redeploy and roll back",
      "Deployment steps",
      "How long a deployment takes",
    ]);
    expect(
      screen.getByText(
        "Download all (.zip) saves every file of the version in one folder, with manifest.json, which lists each file's size and SHA-256 checksum. Each file is checked against them before the zip is saved. The menu next to it downloads one file at a time.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "The proposal the version was published from, or Existing ontology for a version that holds the ontology the namespace had before it used versions.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("term").map((term) => term.textContent),
    ).toContain("Reload database queries");
  });

  it("leaves the focus alone unless an Info link asked for it", () => {
    render(panel(3, { current: null }));
    expect(
      screen.getByRole("heading", { name: "About the version page" }),
    ).not.toBe(document.activeElement);
  });

  it("moves the focus to the heading of the part an Info link is about, once for each request", () => {
    const focusTarget: { current: VersionHelpTopic | null } = {
      current: "summary",
    };
    const view = render(panel(1, focusTarget));
    const top = screen.getByRole("heading", { name: "About the version page" });
    const steps = screen.getByRole("heading", { name: "Deployment steps" });
    expect(top).toBe(document.activeElement);
    expect(focusTarget.current).toBeNull();

    focusTarget.current = "deployment";
    view.rerender(panel(2, focusTarget));
    expect(steps).toBe(document.activeElement);

    // Rendered again without a new request: the focus stays where it went.
    steps.blur();
    view.rerender(panel(2, focusTarget));
    expect(steps).not.toBe(document.activeElement);
  });

  it("reads in Japanese", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    render(panel(0, { current: null }));
    expect(
      await screen.findByRole("heading", {
        name: "バージョンのページについて",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "用語の定義" }),
    ).toBeInTheDocument();
    expect(screen.getByText("検索インデックスを更新")).toBeInTheDocument();
  });
});
