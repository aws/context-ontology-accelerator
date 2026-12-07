// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState } from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import { DeployVersionDialog } from "./DeployVersionDialog";
import type { DeployAction } from "./versions-helpers";

const getOntologyVersion = vi.fn();
const deployOntologyVersion = vi.fn();
vi.mock("../../../services/ontology-engine", () => ({
  getOntologyVersion: (...a: unknown[]) => getOntologyVersion(...a),
  deployOntologyVersion: (...a: unknown[]) => deployOntologyVersion(...a),
}));

const api = { get: vi.fn(), post: vi.fn() } as unknown as ApiClient;

const V2 = {
  version: 2,
  status: "PUBLISHED",
  parentVersion: 1,
  ontologyId: "o",
  source: "PROPOSAL",
};

function detail(breakingMetrics: unknown[] = [], catalogGaps?: unknown) {
  return {
    version: V2,
    manifest: {},
    diff: {},
    downloadUrls: {},
    breakingMetrics,
    ...(catalogGaps ? { catalogGaps } : {}),
  };
}

const ORDER_METRIC = {
  metricId: "revenue",
  name: "revenue",
  missingClassIri: "https://e/o#Order",
};

/** A column a re-scan removed from the source, which the version still maps. */
const HOME_STATE = {
  table: "member",
  column: "home_state",
  iris: ["https://e/o#member_homeState"],
};

/** What the dialog says after its list of missing tables or columns. */
const CATALOG_NOTE = (version: number) =>
  `Queries that read them fail once v${version} is active. A source that waits for its re-scan review reads as missing until it is approved again.`;

const COLUMNS_ACK = "I understand that queries reading these columns will fail";
const TABLES_ACK = "I understand that queries reading these tables will fail";

/** What a rollback to v1 leaves, with v3 as Latest. */
const ROLLBACK_NOTE =
  "No version is created or removed, and the next version still starts from Latest (v3). To drop the changes made after v1, revert them in a designer draft.";

/**
 * The dialog as an opener mounts it: once for each opening, with a new key,
 * and gone once closed. "Open again" opens it anew for the same version.
 */
function Opener({
  version = 2,
  action = "Deploy",
  latestVersion = 3,
  running = false,
  onStarted = vi.fn(),
  onSettled = vi.fn(),
}: {
  version?: number;
  action?: DeployAction;
  latestVersion?: number | null;
  running?: boolean;
  onStarted?: (deploymentId: string | undefined) => void;
  onSettled?: () => void;
}) {
  const [opening, setOpening] = useState<number | null>(1);
  return (
    <>
      <button type="button" onClick={() => setOpening((n) => (n ?? 0) + 1)}>
        Open again
      </button>
      {opening !== null && (
        <DeployVersionDialog
          key={opening}
          apiClient={api}
          namespace="ns"
          version={version}
          action={action}
          latestVersion={latestVersion}
          running={running}
          onDismiss={() => setOpening(null)}
          onStarted={(id) => {
            onStarted(id);
            setOpening(null);
          }}
          onSettled={onSettled}
        />
      )}
    </>
  );
}

function dialog() {
  return within(screen.getByRole("dialog"));
}

/** The dialog's header. */
function dialogHeading(): HTMLElement {
  return dialog().getByRole("heading");
}

/** The confirm button once the impact check is done. */
async function confirmButton(label = "Deploy v2") {
  const confirm = dialog().getByRole("button", { name: label });
  await waitFor(() =>
    expect(confirm).not.toHaveAttribute("aria-disabled", "true"),
  );
  return confirm;
}

describe("DeployVersionDialog", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    getOntologyVersion.mockResolvedValue(detail());
    deployOntologyVersion.mockResolvedValue({ deploymentId: "d-1" });
  });

  it("names the action and its result, and deploys with no metrics to acknowledge", async () => {
    const onStarted = vi.fn();
    const onSettled = vi.fn();
    render(<Opener onStarted={onStarted} onSettled={onSettled} />);
    // The header names the action, not a question; the result comes first,
    // before the impact check is done.
    expect(dialogHeading()).toHaveTextContent(/^Deploy v2$/);
    expect(
      dialog().getByText(
        "v2 becomes active. Answers use it within a few minutes.",
      ),
    ).toBeInTheDocument();
    // Until the impact check is done, the confirm button says it is running.
    expect(
      dialog().getByRole("button", { name: "Deploy v2" }),
    ).toHaveAccessibleDescription("Checking deployment impact…");
    const confirm = await confirmButton();
    fireEvent.click(confirm);
    await waitFor(() => expect(onStarted).toHaveBeenCalledWith("d-1"));
    expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 2, []);
    expect(onSettled).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    // The impact check reads the version itself, fresh, with its mapping
    // checked against the source catalog.
    expect(getOntologyVersion.mock.calls).toEqual([
      [api, "ns", 2, { checkCatalog: true }],
    ]);
  });

  it("says before a rollback that it creates no version and that the next one starts from Latest", async () => {
    render(<Opener version={1} action="Roll back" />);
    expect(dialogHeading()).toHaveTextContent(/^Roll back to v1$/);
    expect(
      dialog().getByText(
        "v1 becomes active. Answers use it within a few minutes.",
      ),
    ).toBeInTheDocument();
    expect(dialog().getByText(ROLLBACK_NOTE)).toBeInTheDocument();
    fireEvent.click(await confirmButton("Roll back to v1"));
    await waitFor(() =>
      expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 1, []),
    );
  });

  it("says a redeploy deploys the version again", async () => {
    render(<Opener action="Redeploy" />);
    expect(dialogHeading()).toHaveTextContent(/^Redeploy v2$/);
    expect(
      dialog().getByText(
        "v2 is deployed again. Answers use it within a few minutes.",
      ),
    ).toBeInTheDocument();
  });

  it.each(["Deploy", "Redeploy"] as const)(
    "has no rollback note for %s",
    async (action) => {
      render(<Opener action={action} />);
      await confirmButton(action === "Deploy" ? "Deploy v2" : "Redeploy v2");
      expect(
        screen.queryByText(/^No version is created or removed/),
      ).toBeNull();
    },
  );

  it("requires acknowledging breaking metrics before deploying, counting each metric once", async () => {
    getOntologyVersion.mockResolvedValue(
      detail([
        ORDER_METRIC,
        { ...ORDER_METRIC, missingClassIri: "https://e/o#Customer" },
      ]),
    );
    render(<Opener version={1} action="Roll back" />);
    expect(
      await dialog().findByText("1 governed metric will lose its linked class"),
    ).toBeInTheDocument();
    // What the action does, then the rollback note, then the metrics.
    const result = dialog().getByText(
      "v1 becomes active. Answers use it within a few minutes.",
    );
    const note = dialog().getByText(ROLLBACK_NOTE);
    const table = dialog().getByRole("table");
    expect(
      result.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      note.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Each removed class by its name, with its IRI below it; each metric
    // links to its page, in a new tab so that the dialog stays.
    const [, customer] = within(table).getAllByRole("row").slice(1);
    expect(within(customer).getByText("Customer")).toBeInTheDocument();
    expect(
      within(customer).getByText("https://e/o#Customer"),
    ).toBeInTheDocument();
    const metric = within(customer).getByRole("link", { name: /revenue/ });
    expect(metric).toHaveAttribute("href", "/namespaces/ns/metrics/revenue");
    expect(metric).toHaveAttribute("target", "_blank");
    const confirm = dialog().getByRole("button", { name: "Roll back to v1" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription(
      "Acknowledge the metrics this deploy breaks first.",
    );
    fireEvent.click(dialog().getByRole("checkbox"));
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 1, [
        "revenue",
      ]),
    );
  });

  describe("mapped tables and columns the source catalog lacks", () => {
    it("lists a column with the term that maps it, and waits until the user acknowledges it", async () => {
      getOntologyVersion.mockResolvedValue(
        detail([], { missingTables: [], missingColumns: [HOME_STATE] }),
      );
      render(<Opener version={1} action="Roll back" />);
      const header = await dialog().findByText(
        "1 mapped column is not in the approved source catalog",
      );
      // The column and the term it maps, named by the IRI's last segment,
      // with the whole IRI on hover; then what happens to its queries.
      const item = dialog().getByText("member.home_state (member_homeState)");
      expect(item).toHaveAttribute("title", "https://e/o#member_homeState");
      const note = dialog().getByText(CATALOG_NOTE(1));
      expect(
        header.compareDocumentPosition(item) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        item.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(dialog().queryByText(TABLES_ACK)).not.toBeInTheDocument();

      const confirm = dialog().getByRole("button", { name: "Roll back to v1" });
      expect(confirm).toHaveAttribute("aria-disabled", "true");
      expect(confirm).toHaveAccessibleDescription(
        "Acknowledge the queries that will fail first.",
      );
      fireEvent.click(dialog().getByRole("checkbox", { name: COLUMNS_ACK }));
      expect(confirm).not.toHaveAttribute("aria-disabled", "true");
      fireEvent.click(confirm);
      // The deploy takes no acknowledgement of them: it does not check the catalog.
      await waitFor(() =>
        expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 1, []),
      );
    });

    it("lists missing tables and missing columns apart, each with its own acknowledgement", async () => {
      getOntologyVersion.mockResolvedValue(
        detail([], {
          // As induction writes it, SQL-quoted.
          missingTables: ['"visit"'],
          missingColumns: [
            HOME_STATE,
            // Read by two terms; and a column whose terms the engine did not name.
            {
              table: "member",
              column: "member_id",
              iris: ["https://e/o#Member", "https://e/o#member_id"],
            },
            { table: "member", column: "zip", iris: [] },
          ],
        }),
      );
      render(<Opener />);
      expect(
        await dialog().findByText(
          "1 mapped table is not in the approved source catalog",
        ),
      ).toBeInTheDocument();
      expect(
        dialog().getByText(
          "3 mapped columns are not in the approved source catalog",
        ),
      ).toBeInTheDocument();
      // Without its SQL quotes, which show on hover.
      expect(dialog().getByText("visit")).toHaveAttribute("title", '"visit"');
      expect(
        dialog().getByText("member.member_id (Member, member_id)"),
      ).toBeInTheDocument();
      expect(dialog().getByText("member.zip")).toBeInTheDocument();
      expect(dialog().getAllByText(CATALOG_NOTE(2))).toHaveLength(2);

      const confirm = dialog().getByRole("button", { name: "Deploy v2" });
      fireEvent.click(dialog().getByRole("checkbox", { name: TABLES_ACK }));
      expect(confirm).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(dialog().getByRole("checkbox", { name: COLUMNS_ACK }));
      expect(confirm).not.toHaveAttribute("aria-disabled", "true");
    });

    it("comes after the breaking metrics, and the deploy waits for both acknowledgements", async () => {
      getOntologyVersion.mockResolvedValue(
        detail([ORDER_METRIC], {
          missingTables: [],
          missingColumns: [HOME_STATE],
        }),
      );
      render(<Opener />);
      const columns = await dialog().findByText(
        "1 mapped column is not in the approved source catalog",
      );
      const metrics = dialog().getByText(
        "1 governed metric will lose its linked class",
      );
      expect(
        metrics.compareDocumentPosition(columns) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      const confirm = dialog().getByRole("button", { name: "Deploy v2" });
      expect(confirm).toHaveAccessibleDescription(
        "Acknowledge the metrics this deploy breaks first.",
      );
      fireEvent.click(
        dialog().getByRole("checkbox", {
          name: "I understand these metrics will break",
        }),
      );
      expect(confirm).toHaveAttribute("aria-disabled", "true");
      expect(confirm).toHaveAccessibleDescription(
        "Acknowledge the queries that will fail first.",
      );
      fireEvent.click(dialog().getByRole("checkbox", { name: COLUMNS_ACK }));
      fireEvent.click(confirm);
      await waitFor(() =>
        expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 2, [
          "revenue",
        ]),
      );
    });

    it("lists the first 20 columns and counts the others", async () => {
      getOntologyVersion.mockResolvedValue(
        detail([], {
          missingTables: [],
          missingColumns: Array.from({ length: 23 }, (_, i) => ({
            table: "member",
            column: `c${i}`,
            iris: [],
          })),
        }),
      );
      render(<Opener />);
      expect(
        await dialog().findByText(
          "23 mapped columns are not in the approved source catalog",
        ),
      ).toBeInTheDocument();
      expect(dialog().getByText("member.c19")).toBeInTheDocument();
      expect(dialog().queryByText("member.c20")).not.toBeInTheDocument();
      expect(dialog().getByText("and 3 more")).toBeInTheDocument();
    });

    it("says when the source catalog could not be checked, and does not hold the deploy", async () => {
      getOntologyVersion.mockResolvedValue(
        detail([], {
          missingTables: [],
          missingColumns: [],
          error: "The source catalog could not be checked.",
          errorCode: "CATALOG_UNREADABLE",
        }),
      );
      render(<Opener />);
      const confirm = await confirmButton();
      // Information, not a warning: nothing was found missing.
      const info = dialog().getByText(
        "The source catalog could not be checked.",
      );
      expect(info.closest('[class*="type-info"]')).not.toBeNull();
      expect(dialog().queryByRole("checkbox")).not.toBeInTheDocument();
      fireEvent.click(confirm);
      await waitFor(() =>
        expect(deployOntologyVersion).toHaveBeenCalledWith(api, "ns", 2, []),
      );
    });

    it("says nothing of the catalog when the version maps nothing it lacks, or the engine did not check", async () => {
      getOntologyVersion.mockResolvedValue(
        detail([], { missingTables: [], missingColumns: [] }),
      );
      render(<Opener />);
      await confirmButton();
      expect(dialog().queryByText(/source catalog/)).not.toBeInTheDocument();
      expect(dialog().queryByRole("checkbox")).not.toBeInTheDocument();
    });
  });

  it("explains a failed impact check and keeps deploy disabled", async () => {
    getOntologyVersion.mockRejectedValue(
      new ApiError(409, "UNKNOWN_ERROR", "Version 2 has no snapshot manifest", {
        detail: "Version 2 has no snapshot manifest",
      }),
    );
    render(<Opener />);
    expect(
      await dialog().findByText("Could not check deployment impact"),
    ).toBeInTheDocument();
    expect(
      dialog().getByText("Version 2 has no snapshot manifest"),
    ).toBeInTheDocument();
    expect(dialog().queryByText("Deploy failed")).not.toBeInTheDocument();
    const confirm = dialog().getByRole("button", { name: "Deploy v2" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription(
      "The deployment impact could not be checked.",
    );
  });

  it("re-asks for acknowledgement when the deploy finds breaking metrics the check did not", async () => {
    deployOntologyVersion.mockRejectedValueOnce(
      new ApiError(
        409,
        "UNKNOWN_ERROR",
        "Deploying v2 breaks governed metrics",
        {
          detail: {
            message: "Deploying v2 breaks governed metrics",
            breakingMetrics: [ORDER_METRIC],
          },
        },
      ),
    );
    const onSettled = vi.fn();
    render(<Opener onSettled={onSettled} />);
    fireEvent.click(await confirmButton());

    expect(await dialog().findByText("https://e/o#Order")).toBeInTheDocument();
    expect(dialog().getByText("Order")).toBeInTheDocument();
    expect(dialog().getByRole("checkbox")).not.toBeChecked();
    expect(dialog().getByRole("button", { name: "Deploy v2" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(dialog().queryByText("Deploy failed")).not.toBeInTheDocument();
    // The refused deploy also has the opener read the deployments again.
    expect(onSettled).toHaveBeenCalledTimes(1);

    fireEvent.click(dialog().getByRole("checkbox"));
    fireEvent.click(dialog().getByRole("button", { name: "Deploy v2" }));
    await waitFor(() =>
      expect(deployOntologyVersion).toHaveBeenLastCalledWith(api, "ns", 2, [
        "revenue",
      ]),
    );
  });

  it("cannot deploy past breaking metrics that the caller's grant hides", async () => {
    deployOntologyVersion.mockRejectedValueOnce(
      new ApiError(
        409,
        "UNKNOWN_ERROR",
        "Deploying this version would break governed metrics that the caller's grant does not show.",
        {
          detail: {
            message:
              "Deploying this version would break governed metrics that the caller's grant does not show.",
            breakingMetrics: [],
            breakingMetricsHidden: true,
          },
        },
      ),
    );
    render(<Opener />);
    fireEvent.click(await confirmButton());

    expect(
      await dialog().findByText("Governed metrics that your role cannot see"),
    ).toBeInTheDocument();
    const confirm = dialog().getByRole("button", { name: "Deploy v2" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription(
      "This deploy breaks governed metrics that your role cannot see.",
    );
    expect(dialog().queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it("shows the server's message when a deploy is refused, and lets the user try again", async () => {
    deployOntologyVersion.mockRejectedValueOnce(
      new ApiError(409, "UNKNOWN_ERROR", "Another deployment is running", {
        detail: "Another deployment is running",
      }),
    );
    const onSettled = vi.fn();
    render(<Opener onSettled={onSettled} />);
    fireEvent.click(await confirmButton());

    expect(
      await dialog().findByText("Another deployment is running"),
    ).toBeInTheDocument();
    expect(dialog().getByText("Deploy failed")).toBeInTheDocument();
    // The refusal is not final: the user can try again once the lock frees up.
    const confirm = dialog().getByRole("button", { name: "Deploy v2" });
    expect(confirm).not.toHaveAttribute("aria-disabled", "true");
    expect(onSettled).toHaveBeenCalledTimes(1);
  });

  it("waits for a running deployment that the opener reports", async () => {
    const view = render(<Opener />);
    await confirmButton();
    view.rerender(<Opener running />);
    const confirm = dialog().getByRole("button", { name: "Deploy v2" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription("A deployment is running");
  });

  it("ignores a late impact-check failure from a dialog that was closed and opened again", async () => {
    let failFirstCheck: (e: unknown) => void = () => {};
    getOntologyVersion
      .mockReturnValueOnce(
        new Promise((_, reject) => (failFirstCheck = reject)),
      )
      .mockResolvedValueOnce(detail());
    render(<Opener />);
    fireEvent.click(dialog().getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Open again" }));
    const confirm = await confirmButton();

    await act(async () => failFirstCheck(new Error("stale failure")));
    expect(
      screen.queryByText("Could not check deployment impact"),
    ).not.toBeInTheDocument();
    expect(confirm).not.toHaveAttribute("aria-disabled", "true");
  });

  it("ignores a late impact-check result from a dialog that was closed and opened again", async () => {
    let finishFirstCheck: (value: unknown) => void = () => {};
    getOntologyVersion
      .mockReturnValueOnce(
        new Promise((resolve) => (finishFirstCheck = resolve)),
      )
      .mockResolvedValueOnce(detail());
    render(<Opener />);
    fireEvent.click(dialog().getByRole("button", { name: "Cancel" }));
    // Same version, a new opening: only its own check may apply.
    fireEvent.click(screen.getByRole("button", { name: "Open again" }));
    const confirm = await confirmButton();

    await act(async () => finishFirstCheck(detail([ORDER_METRIC])));
    expect(screen.queryByText("https://e/o#Order")).not.toBeInTheDocument();
    expect(confirm).not.toHaveAttribute("aria-disabled", "true");
  });

  it("closes on Escape or its close button when idle", async () => {
    render(<Opener />);
    fireEvent.keyDown(await confirmButton(), { key: "Escape", keyCode: 27 });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open again" }));
    fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("ignores Escape and the close button while the deploy request is in flight", async () => {
    let finishDeploy: (value: unknown) => void = () => {};
    deployOntologyVersion.mockReturnValueOnce(
      new Promise((resolve) => (finishDeploy = resolve)),
    );
    const onStarted = vi.fn();
    render(<Opener onStarted={onStarted} />);
    const confirm = await confirmButton();
    fireEvent.click(confirm);
    await waitFor(() => expect(deployOntologyVersion).toHaveBeenCalled());

    fireEvent.keyDown(confirm, { key: "Escape", keyCode: 27 });
    fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(dialog().getByRole("button", { name: "Cancel" })).toBeDisabled();

    await act(async () => finishDeploy({ deploymentId: "d-1" }));
    expect(onStarted).toHaveBeenCalledWith("d-1");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
