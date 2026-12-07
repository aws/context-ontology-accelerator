// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { LocaleProvider } from "../../i18n/LocaleProvider";
import {
  ONTOLOGY_TABS,
  ontologyTabHref,
  versionHref,
  proposalHref,
  designerHref,
  WithVersionLink,
  WithVersionsLink,
} from "./ontology-links";

function Where() {
  const { pathname, search } = useLocation();
  return <div data-testid="where">{pathname + search}</div>;
}

function renderMessage(message: React.ReactNode) {
  return render(
    <LocaleProvider>
      <MemoryRouter
        initialEntries={["/namespaces/ns%201/ontology/proposals/p-1/studio"]}
      >
        <Routes>
          <Route
            path="*"
            element={
              <>
                <p data-testid="message">{message}</p>
                <Where />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </LocaleProvider>,
  );
}

function renderLink(text: string) {
  return renderMessage(<WithVersionsLink text={text} namespace="ns 1" />);
}

describe("ontology links", () => {
  afterEach(() => window.localStorage.clear());

  it("gives each tab of the Ontology page its own URL", () => {
    expect(ontologyTabHref("ns 1", "versions")).toBe(
      "/namespaces/ns%201/ontology?tab=versions",
    );
    expect(ontologyTabHref("ns", "proposals")).toBe(
      "/namespaces/ns/ontology?tab=proposals",
    );
  });

  it("links the Proposals and Versions tabs", () => {
    expect(ONTOLOGY_TABS).toEqual(["proposals", "versions"]);
  });

  it("links to a proposal and to the designer on its draft", () => {
    expect(proposalHref("ns 1", "p/1")).toBe(
      "/namespaces/ns%201/ontology/proposals/p%2F1",
    );
    expect(designerHref("ns 1", "p/1")).toBe(
      "/namespaces/ns%201/ontology/proposals/p%2F1/designer",
    );
  });

  it("gives each version its own page", () => {
    expect(versionHref("ns 1", 4)).toBe(
      "/namespaces/ns%201/ontology/versions/4",
    );
  });

  it("shows {versions} as a link that opens the Versions tab in the app", () => {
    renderLink("Deploy it from {versions}.");
    expect(screen.getByTestId("message").textContent).toBe(
      "Deploy it from Ontology › Induction › Versions.",
    );
    const link = screen.getByRole("link", {
      name: "Ontology › Induction › Versions",
    });
    expect(link.getAttribute("href")).toBe(
      "/namespaces/ns%201/ontology?tab=versions",
    );
    fireEvent.click(link);
    expect(screen.getByTestId("where").textContent).toBe(
      "/namespaces/ns%201/ontology?tab=versions",
    );
  });

  it("shows a message without the placeholder as it is", () => {
    renderLink("Accepted.");
    expect(screen.getByTestId("message").textContent).toBe("Accepted.");
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("shows {version} as a link that opens the version's page, and {versions} as the tab's", () => {
    renderMessage(
      <WithVersionLink
        text="Published as version {version}. Deploy it from {versions}."
        namespace="ns 1"
        version={4}
      />,
    );
    expect(screen.getByTestId("message").textContent).toBe(
      "Published as version v4. Deploy it from Ontology › Induction › Versions.",
    );
    expect(
      screen
        .getByRole("link", { name: "Ontology › Induction › Versions" })
        .getAttribute("href"),
    ).toBe("/namespaces/ns%201/ontology?tab=versions");
    const link = screen.getByRole("link", { name: "v4" });
    expect(link.getAttribute("href")).toBe(
      "/namespaces/ns%201/ontology/versions/4",
    );
    fireEvent.click(link);
    expect(screen.getByTestId("where").textContent).toBe(
      "/namespaces/ns%201/ontology/versions/4",
    );
  });

  it("shows a message that names no version as WithVersionsLink does", () => {
    renderMessage(
      <WithVersionLink
        text="Deployment requested. Check {versions} for its status."
        namespace="ns"
        version={4}
      />,
    );
    expect(screen.getByTestId("message").textContent).toBe(
      "Deployment requested. Check Ontology › Induction › Versions for its status.",
    );
    expect(screen.getAllByRole("link")).toHaveLength(1);
  });

  it("names the tab in the user's language", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    renderLink("{versions}からデプロイしてください。");
    expect(
      await screen.findByRole("link", {
        name: "オントロジー › 誘導 › バージョン",
      }),
    ).toBeTruthy();
  });
});
