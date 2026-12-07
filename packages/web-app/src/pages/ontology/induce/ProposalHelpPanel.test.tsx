// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ProposalHelpPanel } from "./ProposalHelpPanel";

function panel(focusRequest: number, focusTarget: { current: boolean }) {
  return (
    <LocaleProvider>
      <ProposalHelpPanel
        focusRequest={focusRequest}
        focusTarget={focusTarget}
      />
    </LocaleProvider>
  );
}

describe("ProposalHelpPanel", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("says what each status means, what the designer draft is and how accepting relates to versions", () => {
    render(panel(0, { current: false }));
    expect(screen.getAllByRole("heading").map((h) => h.textContent)).toEqual(
      expect.arrayContaining([
        "About proposals",
        "Status",
        "Ontology designer",
        "Accepting and versions",
        "Actions",
        "Novel classes",
        "R2RML mapping",
      ]),
    );
    // The lifecycle's terms, worded as in every other help that uses them.
    for (const definition of [
      "A suggested ontology change from an induction. You review it on its page or in the Ontology designer.",
      "Latest with the proposal applied, as you edit it in the designer. Each saved edit is a revision.",
      "A version created when a proposal is accepted. It is numbered v1, v2 and so on, never changes, and can be deployed.",
      "The newest published version. Every new version starts from it.",
      "The one version the namespace serves now. Deploying a version makes it active.",
    ])
      expect(screen.getByText(definition)).toBeInTheDocument();
    // The proposal's own lifecycle, from review to accepted or closed.
    for (const status of [
      "Pending: ready to review and edit.",
      "Updated: edits saved, not yet accepted.",
      "Accepting: publishing the draft as the next ontology version.",
      "Accepted: published as the next version. The namespace serves it once it is deployed.",
      "Accept failed: the accept did not finish. Fix the cause shown on the page, then accept again.",
      "Rejected / Cancelled: closed without publishing. A designer draft it had stays readable.",
    ])
      expect(screen.getByText(status)).toBeInTheDocument();
    // What the designer's draft is to this page, and what an accept publishes.
    expect(
      screen.getByText(
        "Open in Ontology designer creates the proposal's draft. From then on you edit the proposal there, and this page shows it before its designer edits.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Continue in Ontology designer goes back to the draft while you can still edit it. Otherwise, View in Ontology designer shows the draft read-only.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Accepting publishes the next version: Latest plus this proposal's changes, including any edits made in the Ontology designer. This is true even if an older version is active.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "With Deploy immediately checked, accepting also deploys the new version as soon as it is published. Otherwise, deploy it from its page.",
      ),
    ).toBeInTheDocument();
    // The Summary's and the R2RML mapping's help, which were popovers.
    expect(
      screen.getByText(
        "New concepts created because they didn't match any grounding target.",
      ),
    ).toBeInTheDocument();
    // Novel is not new to the namespace: what accepting adds is in the accept dialog.
    expect(
      screen.getByText(
        "A run counts every table it induces that matched no grounding target, also one the latest version already has. The accept dialog lists what accepting adds to Latest.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/^Maps each class and property back to its SQL table/),
    ).toBeInTheDocument();
    // The status the Versions tab no longer shows.
    expect(screen.queryByText(/shows Deployed/)).toBeNull();
  });

  it("leaves the focus alone unless an Info link asked for it", () => {
    render(panel(3, { current: false }));
    expect(screen.getByRole("heading", { name: "About proposals" })).not.toBe(
      document.activeElement,
    );
  });

  it("moves the focus to its heading once for each request of an Info link", () => {
    const focusTarget = { current: true };
    const view = render(panel(1, focusTarget));
    const heading = screen.getByRole("heading", { name: "About proposals" });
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
      await screen.findByRole("heading", { name: "提案について" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "承認とバージョン" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "承認すると次のバージョンが公開されます。その内容は、「最新」にこの提案の変更（オントロジーデザイナーでの編集を含む）を加えたものです。古いバージョンがアクティブな場合も同じです。",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "承認済み: 次のバージョンとして公開されました。デプロイすると名前空間で提供されます。",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "誘導の実行では、誘導したテーブルのうちグラウンディング対象に一致しなかったものをすべて数えます。「最新」のバージョンにすでにあるテーブルも含まれます。承認によって「最新」に追加されるものは、承認のダイアログに一覧表示されます。",
      ),
    ).toBeInTheDocument();
  });
});
