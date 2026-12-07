// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { VersionsHelpPanel } from "./VersionsHelpPanel";

/** The element right after `element`: what the help puts under a heading or a line. */
function next(element: HTMLElement): HTMLElement {
  const sibling = element.nextElementSibling;
  if (!(sibling instanceof HTMLElement)) throw new Error("nothing follows it");
  return sibling;
}

function panel(focusRequest: number, focusTarget: { current: boolean }) {
  return (
    <LocaleProvider>
      <VersionsHelpPanel
        focusRequest={focusRequest}
        focusTarget={focusTarget}
      />
    </LocaleProvider>
  );
}

describe("VersionsHelpPanel", () => {
  afterEach(() => window.localStorage.clear());

  it("says what a version is, its lifecycle, the terms, each status, the deploy actions and steps, and how long a deployment takes", () => {
    render(panel(0, { current: false }));
    expect(screen.getAllByRole("heading").map((h) => h.textContent)).toEqual([
      "About versions",
      "Version lifecycle",
      "Definitions",
      "Accepting and versions",
      "Status",
      "Changes",
      "Deploy, redeploy and roll back",
      "Deployment steps",
      "How long a deployment takes",
    ]);
    // What a version holds, which the definitions do not say; they say
    // what Published means, so the opening does not say it again.
    expect(
      screen.getByText(
        "A version is a snapshot of the ontology, its mappings and the files the VKG loads for database queries.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/numbered v1, v2 and so on\. A version/),
    ).toBeNull();
    // What creates a version, what can be edited, and what a re-induction
    // does to earlier designer edits: under their own heading, not under
    // the definitions.
    expect(
      next(screen.getByRole("heading", { name: "Accepting and versions" })),
    ).toHaveTextContent(
      "Edits in the Ontology designer, deploys and rollbacks never create a version. You can edit only a proposal in review, not a published version.",
    );
    expect(
      screen.getByText(
        "Inducing a source again can overwrite earlier edits made in the Ontology designer. To keep them, open the new proposal in the designer and redo the edits it overwrote before you accept it.",
      ),
    ).toBeInTheDocument();
    // A version has a page, which deploys it.
    expect(
      screen.getByText(
        "With Deploy immediately checked, accepting also deploys the new version as soon as it is published. Otherwise, deploy it from its page.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Choose a version number to open its page: where the version came from, each term it added, removed or changed compared with its base version, and its recent deployments.",
      ),
    ).toBeInTheDocument();
    // What the next accept starts from after a rollback, in Active and Latest terms.
    expect(
      screen.getByText(
        "After a rollback, the next version still starts from Latest, not from the active version. To drop the changes made after the active version, revert them in a designer draft before you accept.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "A rollback does not undo changes to your data, and unlike a CloudFormation rollback, it does not roll back infrastructure. To serve a newer version again, deploy it.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "A deployment usually finishes in about 30 seconds for a small ontology and takes longer for a larger one. Database queries use the version within a few minutes after the deployment ends.",
      ),
    ).toBeInTheDocument();
  });

  it("says what the deploy dialog asks to acknowledge: the metrics a version breaks, then what it maps that the source catalog lacks", () => {
    render(panel(0, { current: false }));
    const metrics = screen.getByText(
      "If a version removes classes that governed metrics link to, the deploy dialog lists those metrics, and you have to confirm that they will break before you can deploy.",
    );
    expect(next(metrics)).toHaveTextContent(
      "If a version maps tables or columns that are not in the approved source catalog, the deploy dialog lists them, and you have to confirm that queries reading them will fail before you can deploy. While the active version maps any, the Versions tab and the version's page warn about them.",
    );
  });

  it("draws the lifecycle as a list a screen reader reads in order, with its side paths", () => {
    render(panel(0, { current: false }));
    const lifecycle = screen.getByRole("group", { name: "Version lifecycle" });
    const [path, side] = within(lifecycle).getAllByRole("list");
    expect(
      within(path)
        .getAllByRole("listitem")
        .map((item) => item.textContent?.trim()),
    ).toEqual(["Proposal", "Accept", "Published (Latest)", "Deploy", "Active"]);
    expect(side).toHaveAccessibleName("Side paths");
    expect(
      within(side)
        .getAllByRole("listitem")
        .map((item) => item.textContent?.trim()),
    ).toEqual([
      "Roll back makes an older version active.",
      "Deleting the ontology retires its versions.",
    ]);
  });

  it("defines each term of the lifecycle once, as the version page's help does", () => {
    render(panel(0, { current: false }));
    const definitions = within(
      next(screen.getByRole("heading", { name: "Definitions" })),
    );
    expect(
      definitions.getAllByRole("term").map((term) => term.textContent),
    ).toEqual([
      "Proposal",
      "Draft",
      "Published",
      "Latest",
      "Active",
      "Retired",
      "Deploy",
      "Roll back",
      "Redeploy",
    ]);
    expect(
      definitions.getByText(
        "The newest published version. Every new version starts from it.",
      ),
    ).toBeInTheDocument();
    expect(
      definitions.getByText(
        "Make an older version active. No version is created or removed.",
      ),
    ).toBeInTheDocument();
  });

  it("names every status the Versions table can show", () => {
    render(panel(0, { current: false }));
    expect(
      screen.getByText(
        /^Each version shows one status: Active, Latest, Published or Retired, as defined above\. A version that is both Active and Latest shows both\./,
      ),
    ).toBeInTheDocument();
    const statuses = within(
      next(screen.getByText(/^Each version shows one status/)),
    );
    expect(statuses.getAllByRole("term").map((t) => t.textContent)).toEqual([
      "Deploying…",
      "Partially deployed",
      "Deploy failed",
      "Publishing…",
      "Publish failed",
    ]);
  });

  it("names each deployment step for users, says what it does, and what a failure leaves", () => {
    render(panel(0, { current: false }));
    expect(screen.getByText("Switch served ontology")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Replaces the served ontology graph with the staging graph in one update, and marks the version active.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Each step is retried and checkpointed. If a step still fails, the deployment stops there. A failure before Switch served ontology leaves the served ontology unchanged. Once the switch may have happened, a failure marks the version Partially deployed, and Redeploy finishes the job.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Search embeddings are not versioned: only the served version has them, and a rollback recomputes them.",
      ),
    ).toBeInTheDocument();
  });

  it("leaves the focus alone unless the Info link asked for it", () => {
    render(panel(3, { current: false }));
    expect(screen.getByRole("heading", { name: "About versions" })).not.toBe(
      document.activeElement,
    );
  });

  it("moves the focus to its heading once for each request of the Info link", () => {
    const focusTarget = { current: true };
    const view = render(panel(1, focusTarget));
    const heading = screen.getByRole("heading", { name: "About versions" });
    expect(heading).toBe(document.activeElement);
    expect(focusTarget.current).toBe(false);

    // Rendered again without a new request: the focus stays where it went.
    heading.blur();
    view.rerender(panel(1, focusTarget));
    expect(heading).not.toBe(document.activeElement);

    focusTarget.current = true;
    view.rerender(panel(2, focusTarget));
    expect(heading).toBe(document.activeElement);
  });

  it("reads in Japanese", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    render(panel(0, { current: false }));
    expect(
      await screen.findByRole("heading", { name: "バージョンについて" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "デプロイにかかる時間" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("名前空間で同時に実行できるデプロイは 1 つだけです。"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "ロールバックしても、データへの変更は元に戻らず、CloudFormation のロールバックとは異なり、インフラストラクチャもロールバックされません。より新しいバージョンを再び提供するには、そのバージョンをデプロイしてください。",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "バージョンのライフサイクル" }),
    ).toBeInTheDocument();
    expect(screen.getByText("公開済み（最新）")).toBeInTheDocument();
    expect(
      screen.getByText(
        "古いバージョンをアクティブにします。バージョンが作成されたり削除されたりすることはありません。",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "データソースを誘導し直すと、以前にオントロジーデザイナーで行った編集が上書きされることがあります。編集を残すには、承認する前に新しい提案をデザイナーで開き、上書きされた編集をやり直してください。",
      ),
    ).toBeInTheDocument();
  });
});
