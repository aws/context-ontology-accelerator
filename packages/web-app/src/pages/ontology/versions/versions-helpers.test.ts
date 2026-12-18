// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import { formatAppMessage, type AppMessage } from "../../../i18n/appMessages";
import type { OntologyDeployment } from "../../../services/ontology-engine";
import {
  actionPhrase,
  alertsOfVersion,
  autoDeployHeldMessage,
  catalogGapNames,
  catalogGapsFound,
  catalogTableName,
  hiddenMetricsText,
  changesSummary,
  deployActionLabel,
  deployButtonState,
  deploymentAlerts,
  deploymentNews,
  isRetiredVersion,
  deploymentStatusDisplay,
  deployStepState,
  DEPLOY_STEP_DESCRIPTIONS,
  DEPLOY_STEP_LABELS,
  DEPLOY_STEPS,
  formatBytes,
  knownDeployments,
  linksToChanges,
  listNames,
  publishedHead,
  shortIris,
  versionChanges,
  versionNumberOf,
  versionPageTab,
  versionRowStatus,
  versionStatusDisplay,
  versionTabHref,
} from "./versions-helpers";

const ja = (message: AppMessage, values?: Record<string, string | number>) =>
  formatAppMessage("ja", message, values);

function deployment(
  overrides: Partial<OntologyDeployment> = {},
): OntologyDeployment {
  return {
    deploymentId: "d",
    version: 2,
    status: "DEPLOYED",
    partial: false,
    progress: {},
    ...overrides,
  };
}

describe("publishedHead", () => {
  it("is the newest published version above the reset floor", () => {
    const versions = [
      { version: 4, status: "PUBLISH_FAILED" },
      { version: 3, status: "PUBLISHING" },
      { version: 2, status: "PUBLISHED" },
      { version: 1, status: "PUBLISHED" },
    ];
    expect(publishedHead(versions, null)).toBe(2);
    expect(publishedHead([...versions].reverse(), null)).toBe(2); // in any order
    expect(publishedHead(versions, 2)).toBeNull(); // every published one is retired
    expect(publishedHead([], undefined)).toBeNull();
  });
});

describe("versionStatusDisplay", () => {
  it("maps each status", () => {
    expect(versionStatusDisplay("PUBLISHED")).toEqual({
      type: "info",
      label: "Published",
    });
    expect(versionStatusDisplay("PUBLISHING")).toEqual({
      type: "in-progress",
      label: "Publishing…",
    });
    expect(versionStatusDisplay("PUBLISH_FAILED")).toEqual({
      type: "error",
      label: "Publish failed",
    });
  });

  it("falls back to pending with the raw status", () => {
    expect(versionStatusDisplay("ARCHIVED")).toEqual({
      type: "pending",
      label: "ARCHIVED",
    });
  });
});

describe("deploymentStatusDisplay", () => {
  it("separates a partial failure from a clean one", () => {
    expect(
      deploymentStatusDisplay({ status: "DEPLOY_FAILED", partial: true }).type,
    ).toBe("warning");
    expect(
      deploymentStatusDisplay({ status: "DEPLOY_FAILED", partial: false }).type,
    ).toBe("error");
    expect(
      deploymentStatusDisplay({ status: "DEPLOYING", partial: false }).type,
    ).toBe("in-progress");
    expect(
      deploymentStatusDisplay({ status: "DEPLOYED", partial: false }).type,
    ).toBe("success");
  });

  it("falls back to pending with the raw status", () => {
    expect(
      deploymentStatusDisplay({
        status: "QUEUED" as OntologyDeployment["status"],
        partial: false,
      }),
    ).toEqual({ type: "pending", label: "QUEUED" });
  });

  it("reports a retired version's deployment as retired, never deployed or to finish", () => {
    const retired = {
      type: "stopped",
      label: "Retired: its ontology was deleted",
    };
    expect(
      deploymentStatusDisplay(
        { status: "DEPLOYED", partial: false },
        undefined,
        true,
      ),
    ).toEqual(retired);
    expect(
      deploymentStatusDisplay(
        { status: "DEPLOY_FAILED", partial: true },
        undefined,
        true,
      ),
    ).toEqual(retired);
  });
});

describe("deployStepState", () => {
  it("marks the first unfinished step of a running deployment in progress", () => {
    const running = {
      status: "DEPLOYING" as const,
      progress: { stage: "done", swap: "done" } as const,
    };
    expect(deployStepState(running, "stage")).toBe("done");
    expect(deployStepState(running, "swap")).toBe("done");
    expect(deployStepState(running, "embeddings")).toBe("in-progress");
    expect(deployStepState(running, "registry")).toBe("pending");
    expect(deployStepState(running, "notify")).toBe("pending");
  });

  it("starts a fresh deployment at the first step", () => {
    const fresh = { status: "DEPLOYING" as const, progress: {} };
    expect(deployStepState(fresh, "stage")).toBe("in-progress");
    expect(deployStepState(fresh, "swap")).toBe("pending");
  });

  it("reports recorded steps and leaves the rest pending once finished", () => {
    const failed = {
      status: "DEPLOY_FAILED" as const,
      progress: { stage: "done", swap: "failed" } as const,
    };
    expect(deployStepState(failed, "stage")).toBe("done");
    expect(deployStepState(failed, "swap")).toBe("failed");
    expect(deployStepState(failed, "embeddings")).toBe("pending");
  });
});

describe("DEPLOY_STEP_LABELS and DEPLOY_STEP_DESCRIPTIONS", () => {
  it("names each step for users, in the order the engine runs them", () => {
    expect(DEPLOY_STEPS.map((step) => DEPLOY_STEP_LABELS[step])).toEqual([
      "Prepare ontology",
      "Switch served ontology",
      "Update search index",
      "Record active version",
      "Publish database query files",
      "Reload database queries",
    ]);
  });

  it("says what each step does, and what does not change before the switch", () => {
    for (const step of DEPLOY_STEPS)
      expect(DEPLOY_STEP_DESCRIPTIONS[step]).toMatch(/\.$/);
    expect(DEPLOY_STEP_DESCRIPTIONS.stage).toBe(
      "Loads the version into a separate staging graph. Nothing served changes yet.",
    );
    expect(ja(DEPLOY_STEP_LABELS.swap)).toBe("提供するオントロジーを切り替え");
  });
});

describe("deployActionLabel", () => {
  it("names deploy, redeploy and rollback", () => {
    expect(deployActionLabel(2, null)).toBe("Deploy");
    expect(deployActionLabel(2, 2)).toBe("Redeploy");
    expect(deployActionLabel(1, 2)).toBe("Roll back");
    expect(deployActionLabel(3, 2)).toBe("Deploy");
  });

  it("offers a redeploy of the version a partial deployment left behind", () => {
    const partial = { version: 3, partial: true };
    expect(deployActionLabel(3, 2, partial)).toBe("Redeploy");
    expect(deployActionLabel(3, null, partial)).toBe("Redeploy");
    expect(deployActionLabel(1, 2, partial)).toBe("Roll back");
    expect(deployActionLabel(3, 2, { version: 3, partial: false })).toBe(
      "Deploy",
    );
  });
});

describe("isRetiredVersion", () => {
  it("retires the versions at or below the reset floor", () => {
    expect(isRetiredVersion(1, 2)).toBe(true);
    expect(isRetiredVersion(2, 2)).toBe(true);
    expect(isRetiredVersion(3, 2)).toBe(false);
  });

  it("retires nothing without a floor", () => {
    expect(isRetiredVersion(1, null)).toBe(false);
    expect(isRetiredVersion(1, undefined)).toBe(false);
    expect(isRetiredVersion(1, 0)).toBe(false);
  });
});

describe("changesSummary", () => {
  const from4 = (diffSummary: object | null) => ({
    parentVersion: 4,
    diffSummary,
  });

  it("names the base, then counts classes first and properties next, in words, leaving out zero counts", () => {
    expect(
      changesSummary(from4({ classes: { added: 3, removed: 1, changed: 0 } })),
    ).toBe("From v4: classes 3 added, 1 removed");
    expect(
      changesSummary(from4({ classes: { added: 0, removed: 0, changed: 2 } })),
    ).toBe("From v4: classes 2 changed");
  });

  it("adds up relationships and attributes per change", () => {
    // v5 of the UAT namespace: 8 classes added and 1 removed; relationships
    // 13 added, 7 changed and attributes 67 added, 1 changed.
    expect(
      changesSummary(
        from4({
          classes: { added: 8, removed: 1, changed: 0 },
          objectProperties: { added: 13, removed: 0, changed: 7 },
          datatypeProperties: { added: 67, removed: 0, changed: 1 },
        }),
      ),
    ).toBe(
      "From v4: classes 8 added, 1 removed; properties 80 added, 8 changed",
    );
    expect(
      changesSummary(
        from4({
          classes: { added: 0, removed: 0, changed: 0 },
          objectProperties: { added: 0, removed: 2, changed: 0 },
        }),
      ),
    ).toBe("From v4: properties 2 removed");
  });

  it("says when nothing changed, and shows a dash without a summary", () => {
    expect(
      changesSummary(
        from4({
          classes: { added: 0, removed: 0, changed: 0 },
          objectProperties: { added: 0, removed: 0, changed: 0 },
          datatypeProperties: { added: 0, removed: 0, changed: 0 },
        }),
      ),
    ).toBe("From v4: no changes");
    expect(changesSummary(from4(null))).toBe("-");
    expect(changesSummary({ parentVersion: 4 })).toBe("-");
  });

  it("reads First version for a version with no base, the first one or the first after a delete", () => {
    const counted = { classes: { added: 12, removed: 0, changed: 0 } };
    expect(changesSummary({ diffSummary: counted })).toBe("First version");
    expect(changesSummary({ parentVersion: null, diffSummary: counted })).toBe(
      "First version",
    );
    expect(changesSummary({ parentVersion: null })).toBe("First version");
  });

  it("reads in Japanese", () => {
    // Each kind's counts in brackets, so that the kinds stay apart as the
    // English semicolon keeps them.
    expect(
      changesSummary(
        from4({
          classes: { added: 3, removed: 1, changed: 0 },
          datatypeProperties: { added: 2, removed: 0, changed: 0 },
        }),
        ja,
      ),
    ).toBe("v4 から: クラス（3 件追加、1 件削除）、プロパティ（2 件追加）");
    expect(
      changesSummary(
        from4({ objectProperties: { added: 1, removed: 0, changed: 2 } }),
        ja,
      ),
    ).toBe("v4 から: プロパティ（1 件追加、2 件変更）");
    expect(changesSummary(from4({}), ja)).toBe("v4 から: 変更なし");
    expect(changesSummary({ parentVersion: null }, ja)).toBe(
      "最初のバージョン",
    );
  });
});

describe("linksToChanges", () => {
  const counted = { classes: { added: 3, removed: 1, changed: 0 } };

  it("links the counts of a published version that counts a change", () => {
    expect(linksToChanges({ status: "PUBLISHED", diffSummary: counted })).toBe(
      true,
    );
    expect(
      linksToChanges({
        status: "PUBLISHED",
        diffSummary: {
          classes: { added: 0, removed: 0, changed: 0 },
          datatypeProperties: { added: 0, removed: 0, changed: 2 },
        },
      }),
    ).toBe(true);
  });

  it("links nothing that reads No changes or a dash", () => {
    expect(
      linksToChanges({
        status: "PUBLISHED",
        diffSummary: {
          classes: { added: 0, removed: 0, changed: 0 },
          objectProperties: { added: 0, removed: 0, changed: 0 },
        },
      }),
    ).toBe(false);
    expect(linksToChanges({ status: "PUBLISHED", diffSummary: {} })).toBe(
      false,
    );
    expect(linksToChanges({ status: "PUBLISHED", diffSummary: null })).toBe(
      false,
    );
    expect(linksToChanges({ status: "PUBLISHED" })).toBe(false);
  });

  it("links nothing on a version that is not published, whose page has no Changes tab", () => {
    expect(linksToChanges({ status: "PUBLISHING", diffSummary: counted })).toBe(
      false,
    );
    expect(
      linksToChanges({ status: "PUBLISH_FAILED", diffSummary: counted }),
    ).toBe(false);
  });
});

describe("versionRowStatus", () => {
  const published = { version: 2, status: "PUBLISHED" };

  it("shows the version's own status when nothing else concerns it", () => {
    expect(versionRowStatus(published, {})).toEqual({
      type: "info",
      label: "Published",
    });
    expect(
      versionRowStatus(published, {
        activeVersion: 3,
        headVersion: 3,
        latestDeployment: deployment({ version: 3, status: "DEPLOYING" }),
      }).label,
    ).toBe("Published");
  });

  it("shows Active, Latest, or both when both apply", () => {
    expect(
      versionRowStatus(published, { activeVersion: 2, headVersion: 2 }),
    ).toEqual({ type: "success", label: "Active, Latest" });
    // After a rollback: v2 is served, v3 is the one the next version starts from.
    expect(
      versionRowStatus(published, { activeVersion: 2, headVersion: 3 }),
    ).toEqual({ type: "success", label: "Active" });
    expect(
      versionRowStatus(
        { version: 3, status: "PUBLISHED" },
        { activeVersion: 2, headVersion: 3 },
      ),
    ).toEqual({ type: "info", label: "Latest" });
  });

  it("marks a retired version as retired, never as published", () => {
    const retired = { type: "stopped", label: "Retired" };
    expect(versionRowStatus(published, { resetAfterVersion: 2 })).toEqual(
      retired,
    );
    expect(
      versionRowStatus(
        { version: 1, status: "PUBLISH_FAILED" },
        { resetAfterVersion: 2 },
      ),
    ).toEqual(retired);
  });

  it("names only a published version Active or Latest, whatever an older read of the list says", () => {
    expect(
      versionRowStatus(
        { version: 2, status: "PUBLISHING" },
        { activeVersion: 2, headVersion: 2 },
      ).label,
    ).toBe("Publishing…");
    expect(
      versionRowStatus(
        { version: 2, status: "PUBLISH_FAILED" },
        { activeVersion: 2, headVersion: 2 },
      ).label,
    ).toBe("Publish failed");
  });

  it("shows a publish still running or failed", () => {
    expect(
      versionRowStatus(
        { version: 3, status: "PUBLISHING" },
        { headVersion: 2 },
      ),
    ).toEqual({ type: "in-progress", label: "Publishing…" });
    expect(
      versionRowStatus(
        { version: 3, status: "PUBLISH_FAILED" },
        { headVersion: 2 },
      ),
    ).toEqual({ type: "error", label: "Publish failed" });
  });

  it("shows the deployment state on the row of the version it concerns, before Active and Latest", () => {
    const servedAndLatest = { activeVersion: 2, headVersion: 2 };
    expect(
      versionRowStatus(published, {
        ...servedAndLatest,
        latestDeployment: deployment({ status: "DEPLOYING" }),
      }),
    ).toEqual({ type: "in-progress", label: "Deploying…" });
    expect(
      versionRowStatus(published, {
        ...servedAndLatest,
        latestDeployment: deployment({ status: "DEPLOY_FAILED" }),
      }),
    ).toEqual({ type: "error", label: "Deploy failed" });
    // A later attempt that failed before its swap leaves serving half-swapped.
    expect(
      versionRowStatus(published, {
        ...servedAndLatest,
        latestDeployment: deployment({ status: "DEPLOY_FAILED" }),
        servingDeployment: deployment({
          status: "DEPLOY_FAILED",
          partial: true,
        }),
      }),
    ).toEqual({ type: "warning", label: "Partially deployed" });
  });

  it("never puts a deployment state on a retired version", () => {
    const partial = deployment({ status: "DEPLOY_FAILED", partial: true });
    expect(
      versionRowStatus(published, {
        latestDeployment: partial,
        servingDeployment: partial,
        resetAfterVersion: 2,
      }),
    ).toEqual({ type: "stopped", label: "Retired" });
  });

  it("reads in Japanese", () => {
    expect(
      versionRowStatus(published, { activeVersion: 2, headVersion: 2 }, ja),
    ).toEqual({ type: "success", label: "アクティブ、最新" });
  });
});

describe("deployButtonState", () => {
  const context = { canDeploy: true, activeVersion: 2 };

  it("names the action for each version", () => {
    expect(
      deployButtonState({ version: 3, status: "PUBLISHED" }, context),
    ).toEqual({
      action: "Deploy",
      label: "Deploy v3",
      disabledReason: undefined,
    });
    expect(
      deployButtonState({ version: 2, status: "PUBLISHED" }, context).label,
    ).toBe("Redeploy v2");
    expect(
      deployButtonState({ version: 1, status: "PUBLISHED" }, context).label,
    ).toBe("Roll back to v1");
  });

  it("gives the reason it cannot deploy: role, then a running deployment, then the version", () => {
    const retiredAndPublishing = { version: 1, status: "PUBLISHING" };
    const running = deployment({ version: 3, status: "DEPLOYING" });
    expect(
      deployButtonState(retiredAndPublishing, {
        canDeploy: false,
        latestDeployment: running,
        resetAfterVersion: 1,
      }).disabledReason,
    ).toBe("Your role on this namespace cannot deploy or roll back versions.");
    expect(
      deployButtonState(retiredAndPublishing, {
        canDeploy: true,
        latestDeployment: running,
        resetAfterVersion: 1,
      }).disabledReason,
    ).toBe("A deployment is running");
    expect(
      deployButtonState(retiredAndPublishing, {
        canDeploy: true,
        resetAfterVersion: 1,
      }).disabledReason,
    ).toBe("v1 belongs to a deleted ontology and cannot be deployed.");
    expect(
      deployButtonState(retiredAndPublishing, { canDeploy: true })
        .disabledReason,
    ).toBe("Only a published version can be deployed.");
  });
});

describe("deploymentAlerts", () => {
  const none = new Set<string>();

  it("shows nothing for a deployment that had finished before the visit", () => {
    const deployed = deployment();
    expect(
      deploymentAlerts(
        { latestDeployment: deployed, servingDeployment: deployed },
        none,
        none,
      ),
    ).toEqual({});
  });

  it("shows a deployment this visit watched once it has finished, until dismissed", () => {
    const deployed = deployment({ deploymentId: "d-1" });
    const list = { latestDeployment: deployed, servingDeployment: deployed };
    expect(deploymentAlerts(list, new Set(["d-1"]), none).deployed).toBe(
      deployed,
    );
    expect(deploymentAlerts(list, new Set(["d-1"]), new Set(["d-1"]))).toEqual(
      {},
    );
  });

  it("shows a running deployment", () => {
    const running = deployment({ status: "DEPLOYING" });
    expect(deploymentAlerts({ latestDeployment: running }, none, none)).toEqual(
      { deploying: running },
    );
  });

  it("shows a failure that left serving as it was, until dismissed", () => {
    const failed = deployment({ status: "DEPLOY_FAILED" });
    expect(deploymentAlerts({ latestDeployment: failed }, none, none)).toEqual({
      failed,
    });
    expect(
      deploymentAlerts({ latestDeployment: failed }, none, new Set(["d"])),
    ).toEqual({});
  });

  it("asks for a redeploy with the latest attempt when it was another try at that version", () => {
    const partial = deployment({
      deploymentId: "d-1",
      status: "DEPLOY_FAILED",
      partial: true,
    });
    const retry = deployment({
      deploymentId: "d-2",
      status: "DEPLOY_FAILED",
      progress: { stage: "failed" },
    });
    expect(
      deploymentAlerts(
        { latestDeployment: retry, servingDeployment: partial },
        none,
        none,
      ),
    ).toEqual({ redeploy: { version: 2, attempt: retry } });
  });

  it("keeps a failure of another version apart from the redeploy it does not explain", () => {
    const partial = deployment({
      deploymentId: "d-1",
      status: "DEPLOY_FAILED",
      partial: true,
      error: "embeddings failed",
    });
    const other = deployment({
      deploymentId: "d-2",
      version: 3,
      status: "DEPLOY_FAILED",
      error: "stage failed",
    });
    expect(
      deploymentAlerts(
        { latestDeployment: other, servingDeployment: partial },
        none,
        none,
      ),
    ).toEqual({ redeploy: { version: 2, attempt: partial }, failed: other });
  });

  it("shows the redeploy of another version beside a running deployment, not while that version runs again", () => {
    const partial = deployment({ status: "DEPLOY_FAILED", partial: true });
    const otherRunning = deployment({ version: 3, status: "DEPLOYING" });
    expect(
      deploymentAlerts(
        { latestDeployment: otherRunning, servingDeployment: partial },
        none,
        none,
      ),
    ).toEqual({
      deploying: otherRunning,
      redeploy: { version: 2, attempt: partial },
    });
    const redeploying = deployment({
      deploymentId: "d-2",
      status: "DEPLOYING",
    });
    expect(
      deploymentAlerts(
        { latestDeployment: redeploying, servingDeployment: partial },
        none,
        none,
      ),
    ).toEqual({ deploying: redeploying });
  });

  it("shows nothing about a retired version", () => {
    const partial = deployment({ status: "DEPLOY_FAILED", partial: true });
    const failed = deployment({ status: "DEPLOY_FAILED" });
    const deployed = deployment({ deploymentId: "d-1" });
    for (const list of [
      { latestDeployment: partial, servingDeployment: partial },
      { latestDeployment: failed },
      { latestDeployment: deployed, servingDeployment: deployed },
    ]) {
      expect(
        deploymentAlerts(
          { ...list, resetAfterVersion: 2 },
          new Set(["d-1"]),
          none,
        ),
      ).toEqual({});
    }
  });
});

describe("alertsOfVersion", () => {
  it("keeps the alerts about deployments of the version, and only those", () => {
    const running = deployment({ version: 3, status: "DEPLOYING" });
    const partial = deployment({
      deploymentId: "d-1",
      status: "DEPLOY_FAILED",
      partial: true,
    });
    const alerts = {
      deploying: running,
      redeploy: { version: 2, attempt: partial },
    };
    expect(alertsOfVersion(alerts, 2)).toEqual({
      redeploy: { version: 2, attempt: partial },
    });
    expect(alertsOfVersion(alerts, 3)).toEqual({ deploying: running });
    expect(alertsOfVersion(alerts, 1)).toEqual({});
  });
});

describe("deploymentNews", () => {
  it("reads out a deployment starting, failing or ending", () => {
    const running = deployment({ status: "DEPLOYING" });
    const failed = deployment({ status: "DEPLOY_FAILED" });
    const deployed = deployment();
    expect(deploymentNews({ deploying: running }, running, null)).toBe(
      "Deploying v2",
    );
    // Also once its alert is closed, or the redeploy alert explains it.
    expect(deploymentNews({}, failed, null)).toBe("Deployment of v2 failed");
    expect(deploymentNews({ deployed }, deployed, null)).toBe("v2 is deployed");
    expect(deploymentNews({}, deployed, null)).toBe("");
    expect(deploymentNews({}, null, null)).toBe("");
    expect(deploymentNews({ deploying: running }, running, null, ja)).toBe(
      "v2 をデプロイ中",
    );
  });

  it("does not read out the failure of a retired version", () => {
    const failed = deployment({ status: "DEPLOY_FAILED" });
    expect(deploymentNews({}, failed, 2)).toBe("");
  });
});

describe("knownDeployments", () => {
  // Deployment ids start with the time they were made.
  const latest = deployment({ deploymentId: "20261119T130000Z-c" });
  const serving = deployment({ deploymentId: "20261119T120000Z-b" });
  const accept = deployment({ deploymentId: "20261119T100000Z-a" });

  it("names each deployment of the version once, newest first, with the first role it has", () => {
    expect(
      knownDeployments(
        2,
        { latestDeployment: latest, servingDeployment: serving },
        accept,
      ),
    ).toEqual([
      { role: "latest", deployment: latest },
      { role: "serving", deployment: serving },
      { role: "accept", deployment: accept },
    ]);
    expect(
      knownDeployments(
        2,
        { latestDeployment: latest, servingDeployment: latest },
        latest,
      ),
    ).toEqual([{ role: "latest", deployment: latest }]);
    // By time, not by role: an accept's deployment after the serving one.
    const later = deployment({ deploymentId: "20261119T125000Z-d" });
    expect(
      knownDeployments(
        2,
        { latestDeployment: null, servingDeployment: serving },
        later,
      ).map((known) => known.role),
    ).toEqual(["accept", "serving"]);
  });

  it("leaves out the deployments of other versions", () => {
    expect(
      knownDeployments(
        1,
        { latestDeployment: latest, servingDeployment: serving },
        accept,
      ),
    ).toEqual([]);
    expect(knownDeployments(2, {}, null)).toEqual([]);
  });
});

describe("versionNumberOf", () => {
  it("reads a whole number from 1 to 1,000,000,000 written plainly", () => {
    expect(versionNumberOf("1")).toBe(1);
    expect(versionNumberOf("42")).toBe(42);
    expect(versionNumberOf("1000000000")).toBe(1_000_000_000);
  });

  it.each([
    undefined,
    "",
    "0",
    "-1",
    "01",
    "1.5",
    "2e3",
    " 2",
    "v2",
    "1000000001",
    "9999999999",
  ])("reads %j as no version", (text) => {
    expect(versionNumberOf(text)).toBeNull();
  });
});

describe("versionPageTab and versionTabHref", () => {
  it("reads the tab a ?tab= value names", () => {
    expect(versionPageTab("changes")).toBe("changes");
    expect(versionPageTab("deployment")).toBe("deployment");
  });

  // The Files tab is gone: an old link to it opens Changes.
  it.each([null, "", "files", "Files", "history", "deployments"])(
    "reads %j as the Changes tab",
    (value) => {
      expect(versionPageTab(value)).toBe("changes");
    },
  );

  it("writes the URL of a tab of a version's page", () => {
    expect(versionTabHref("ns 1", 4, "changes")).toBe(
      "/namespaces/ns%201/ontology/versions/4?tab=changes",
    );
    expect(versionTabHref("ns", 2, "deployment")).toBe(
      "/namespaces/ns/ontology/versions/2?tab=deployment",
    );
  });
});

describe("versionChanges", () => {
  it("lists every term, removed then changed then added, classes first, then by name", () => {
    const rows = versionChanges({
      classes: {
        added: ["https://e/o#Order", "https://e/o#Claim"],
        removed: ["https://e/o#Legacy"],
        changed: [],
      },
      objectProperties: {
        added: ["https://e/o#placedBy"],
        removed: [],
        changed: ["https://e/o#covers"],
      },
      datatypeProperties: {
        added: ["https://e/o/amount"],
        removed: [],
        changed: [],
      },
    });
    expect(rows.map((r) => [r.change, r.kind, r.name])).toEqual([
      ["removed", "class", "Legacy"],
      ["changed", "relationship", "covers"],
      ["added", "class", "Claim"],
      ["added", "class", "Order"],
      ["added", "relationship", "placedBy"],
      ["added", "attribute", "amount"],
    ]);
    expect(rows[0].iri).toBe("https://e/o#Legacy");
  });

  it("lists nothing for an empty diff", () => {
    expect(versionChanges({})).toEqual([]);
  });
});

describe("actionPhrase and formatBytes", () => {
  it("names the deploy action with its version", () => {
    expect(actionPhrase("Deploy", 3)).toBe("Deploy v3");
    expect(actionPhrase("Redeploy", 2)).toBe("Redeploy v2");
    expect(actionPhrase("Roll back", 1, ja)).toBe("v1 にロールバック");
  });

  it("formats sizes", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2.0 KB");
    expect(formatBytes(3 * 1024 * 1024)).toBe("3.0 MB");
  });
});

describe("hiddenMetricsText", () => {
  it("names the metrics a grant leaves out of a list without counting them", () => {
    expect(hiddenMetricsText()).toBe(
      "Governed metrics that your role cannot see",
    );
  });
});

describe("autoDeployHeldMessage", () => {
  it("names no metric that the caller's grant leaves out", () => {
    expect(
      autoDeployHeldMessage({
        reason: "BREAKING_METRICS",
        metrics: [],
        metricsHidden: true,
      }),
    ).toBe(
      "Deploying would break governed metrics that your role cannot see. Someone who can see them has to deploy this version.",
    );
  });

  it("does not offer a retry for a version of a deleted ontology", () => {
    expect(
      autoDeployHeldMessage({
        reason: "DEPLOY_FAILED_TO_START",
        error:
          "Version v1 belongs to a deleted ontology; accept a proposal to publish it again.",
      }),
    ).toBe(
      "The deployment could not start: Version v1 belongs to a deleted ontology; accept a proposal to publish it again.",
    );
  });

  it("never doubles the period after a reason that ends with one", () => {
    const messages = [
      autoDeployHeldMessage({
        reason: "DEPLOY_FAILED_TO_START",
        error: "boom.",
      }),
      autoDeployHeldMessage({ reason: "DEPLOY_FAILED_TO_START" }),
      autoDeployHeldMessage({
        reason: "BREAKING_METRICS",
        metrics: [
          { metricId: "r", name: "Revenue (net).", missingClassIri: "x" },
        ],
      }),
      autoDeployHeldMessage({ reason: "DEPLOY_IN_PROGRESS" }),
    ];
    for (const m of messages) expect(m).not.toContain("..");
    expect(messages[0]).toBe(
      "The deployment could not start: boom. Open this version from {versions} and deploy it again.",
    );
  });

  it("sends the user to the version's page, the only place that deploys a version no deployment alert names", () => {
    expect(
      autoDeployHeldMessage({
        reason: "BREAKING_METRICS",
        metrics: [
          { metricId: "revenue", name: "revenue", missingClassIri: "x" },
        ],
      }),
    ).toBe(
      "Deploying would break governed metrics: revenue. Review the impact, then open this version from {versions} and deploy it.",
    );
    expect(autoDeployHeldMessage({ reason: "DEPLOY_IN_PROGRESS" })).toBe(
      "Another deployment was running. When it finishes, open this version from {versions} and deploy it.",
    );
  });

  it("explains each hold reason", () => {
    expect(
      autoDeployHeldMessage({
        reason: "BREAKING_METRICS",
        metrics: [
          { metricId: "revenue", name: "revenue", missingClassIri: "x" },
        ],
      }),
    ).toContain("revenue");
    expect(autoDeployHeldMessage({ reason: "DEPLOY_IN_PROGRESS" })).toContain(
      "Another deployment",
    );
    expect(
      autoDeployHeldMessage({
        reason: "DEPLOY_FAILED_TO_START",
        error: "boom",
      }),
    ).toContain("boom");
  });

  it("names a metric once even when it loses several classes", () => {
    expect(
      autoDeployHeldMessage({
        reason: "BREAKING_METRICS",
        metrics: [
          { metricId: "revenue", name: "revenue", missingClassIri: "x" },
          { metricId: "revenue", name: "revenue", missingClassIri: "y" },
          { metricId: "orders", name: "orders", missingClassIri: "x" },
        ],
      }),
    ).toContain("governed metrics: revenue, orders.");
  });
});

describe("catalogGapsFound and catalogGapNames", () => {
  const HOME_STATE = {
    table: "member",
    column: "home_state",
    iris: ["https://e/o#member_homeState"],
  };

  it("finds the tables and the columns the check found missing, and names them", () => {
    const found = catalogGapsFound({
      missingTables: ["visit"],
      missingColumns: [HOME_STATE],
    });
    expect(found).toEqual({
      missingTables: ["visit"],
      missingColumns: [HOME_STATE],
    });
    // Tables first, then each column under its table.
    expect(catalogGapNames(found!)).toEqual(["visit", "member.home_state"]);
  });

  it("names a table without the SQL quotes of its rr:tableName, as the engine names a column's table", () => {
    expect(catalogTableName('"member"')).toBe("member");
    expect(catalogTableName('"crm"."member"')).toBe("crm.member");
    expect(catalogTableName('"q1.results"')).toBe("q1.results");
    expect(catalogTableName("visit")).toBe("visit");
    expect(
      catalogGapNames({
        missingTables: ['"crm"."visit"'],
        missingColumns: [HOME_STATE],
      }),
    ).toEqual(["crm.visit", "member.home_state"]);
  });

  it("finds nothing when the check found nothing, could not read the catalog, or did not run", () => {
    expect(
      catalogGapsFound({ missingTables: [], missingColumns: [] }),
    ).toBeNull();
    // A failed check blocks nothing, whatever its lists hold.
    expect(
      catalogGapsFound({
        missingTables: ["visit"],
        missingColumns: [HOME_STATE],
        error: "The source catalog could not be checked.",
        errorCode: "CATALOG_UNREADABLE",
      }),
    ).toBeNull();
    expect(catalogGapsFound(undefined)).toBeNull();
    expect(catalogGapsFound(null)).toBeNull();
  });
});

describe("listNames", () => {
  const names = Array.from({ length: 12 }, (_, i) => `t${i}`);

  it("lists up to ten names in a sentence", () => {
    expect(listNames(names.slice(0, 2))).toBe("t0, t1");
    expect(listNames(names.slice(0, 10))).toBe(
      "t0, t1, t2, t3, t4, t5, t6, t7, t8, t9",
    );
  });

  it("counts the names after the tenth, in the user's language", () => {
    expect(listNames(names)).toBe(
      "t0, t1, t2, t3, t4, t5, t6, t7, t8, t9, and 2 more",
    );
    expect(listNames(names, ja)).toBe(
      "t0, t1, t2, t3, t4, t5, t6, t7, t8, t9、ほか 2 件",
    );
  });
});

describe("shortIris", () => {
  const NS = "https://coa.example.com/ns/1234/ontology/unstructured";
  const one = (iri: string) => shortIris([iri]).get(iri);

  it("keeps a short IRI whole", () => {
    expect(one("https://e/o#Legacy")).toBe("https://e/o#Legacy");
  });

  it("shows a long one by its last two segments after an ellipsis", () => {
    expect(one(`${NS}/class/Premium-customer`)).toBe(
      "…/class/Premium-customer",
    );
    expect(one("https://coa.example.com/ns/1234/ontology/core#Customer")).toBe(
      "…/core#Customer",
    );
    // A trailing separator ends no segment.
    expect(one(`${NS}/class/Premium-customer/`)).toBe(
      "…/class/Premium-customer/",
    );
  });

  it("takes as many more segments as it needs to tell IRIs apart", () => {
    const company = `${NS}/Company/DatatypeProperty/name`;
    const person = `${NS}/Person/DatatypeProperty/name`;
    const other = `${NS}/Person/DatatypeProperty/age`;
    const shown = shortIris([company, person, other, company]);
    expect(shown.get(company)).toBe("…/Company/DatatypeProperty/name");
    expect(shown.get(person)).toBe("…/Person/DatatypeProperty/name");
    expect(shown.get(other)).toBe("…/DatatypeProperty/age");
  });

  it("keeps the end of a long IRI with no separator, by whole characters", () => {
    const iri = `urn:x-coa:${"𠮷".repeat(50)}`;
    // 39 whole characters, none of them cut in half.
    expect(one(iri)).toBe(`…${"𠮷".repeat(39)}`);
    // Two that end alike show whole, and the search still ends.
    const a = `urn:a:${"x".repeat(60)}`;
    const b = `urn:b:${"x".repeat(60)}`;
    const both = shortIris([a, b]);
    expect([both.get(a), both.get(b)]).toEqual([a, b]);
  });
});
