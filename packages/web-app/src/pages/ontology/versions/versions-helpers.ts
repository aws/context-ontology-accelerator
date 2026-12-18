// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Pure display helpers for the ontology Versions tab, exported separately so
 * they are unit-tested without rendering (same approach as proposalStatusDisplay).
 * Helpers that build copy take the caller's `t` and default to English.
 */
import type { StatusIndicatorProps } from "@cloudscape-design/components/status-indicator";
import { formatAppMessage, type AppMessage } from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";
import type {
  AutoDeployHeld,
  CatalogGaps,
  DiffCounts,
  OntologyDeployment,
  OntologyVersion,
  OntologyVersionDetail,
  OntologyVersionList,
  SchemaKind,
} from "../../../services/ontology-engine";
import {
  DEPLOY_STEPS,
  type DeployStep,
} from "../../../services/ontology-versions-types";
import { splitSqlIdentPath } from "@pages/ontology/induce/grounding";
import { iriTail } from "@pages/ontology/studio/studio-helpers";
import { versionHref } from "../ontology-links";

export { DEPLOY_STEPS, type DeployStep };

const englishTranslate: AppTranslate = (message, values) =>
  formatAppMessage("en", message, values);

/** Catalogue keys; render them through `t`. */
export const DEPLOY_STEP_LABELS: Record<DeployStep, AppMessage> = {
  stage: "Prepare ontology",
  swap: "Switch served ontology",
  embeddings: "Update search index",
  registry: "Record active version",
  latest: "Publish database query files",
  // The step sends the reload event; the VKG serves the version once its new task starts.
  notify: "Reload database queries",
};

/** What each step does (versions/deploy.py), for the help panels; catalogue keys. */
export const DEPLOY_STEP_DESCRIPTIONS: Record<DeployStep, AppMessage> = {
  stage:
    "Loads the version into a separate staging graph. Nothing served changes yet.",
  swap: "Replaces the served ontology graph with the staging graph in one update, and marks the version active.",
  embeddings:
    "Computes search embeddings for the version's terms and replaces the previous ones.",
  registry: "Records the version as the namespace's served ontology.",
  latest:
    "Copies the version's mapping and ontology files to where the VKG loads them.",
  notify: "Tells the VKG to reload. It serves the version a few minutes later.",
};

export function versionStatusDisplay(
  status: string,
  t: AppTranslate = englishTranslate,
): {
  type: StatusIndicatorProps["type"];
  label: string;
} {
  if (status === "PUBLISHED") return { type: "info", label: t("Published") };
  if (status === "PUBLISHING")
    return { type: "in-progress", label: t("Publishing…") };
  if (status === "PUBLISH_FAILED")
    return { type: "error", label: t("Publish failed") };
  return { type: "pending", label: status };
}

/**
 * `retired`: the version belongs to a deleted ontology (isRetiredVersion). Nothing
 * serves it any more and it cannot be deployed again, so its last deployment must
 * read neither as deployed nor as one to finish.
 */
export function deploymentStatusDisplay(
  deployment: Pick<OntologyDeployment, "status" | "partial">,
  t: AppTranslate = englishTranslate,
  retired = false,
): { type: StatusIndicatorProps["type"]; label: string } {
  if (retired)
    return { type: "stopped", label: t("Retired: its ontology was deleted") };
  if (deployment.status === "DEPLOYED")
    return { type: "success", label: t("Deployed") };
  if (deployment.status === "DEPLOYING")
    return { type: "in-progress", label: t("Deploying…") };
  if (deployment.status === "DEPLOY_FAILED") {
    return deployment.partial
      ? {
          type: "warning",
          label: t("Partially deployed: redeploy to finish"),
        }
      : { type: "error", label: t("Deploy failed") };
  }
  return { type: "pending", label: deployment.status };
}

export type DeployStepState = "done" | "failed" | "in-progress" | "pending";

/**
 * One step's state. The engine records only finished steps ("done" / "failed"),
 * so while a deployment is DEPLOYING the first step not yet done is the one
 * running.
 */
export function deployStepState(
  deployment: Pick<OntologyDeployment, "status" | "progress">,
  step: DeployStep,
): DeployStepState {
  const recorded = deployment.progress?.[step];
  if (recorded) return recorded;
  if (
    deployment.status === "DEPLOYING" &&
    DEPLOY_STEPS.find((s) => deployment.progress?.[s] !== "done") === step
  )
    return "in-progress";
  return "pending";
}

/** What deploying a version does to the namespace. */
export type DeployAction = "Deploy" | "Redeploy" | "Roll back";

export function deployActionLabel(
  version: number,
  activeVersion: number | null | undefined,
  servingDeployment?: Pick<OntologyDeployment, "version" | "partial"> | null,
): DeployAction {
  // A partial failure left this version half-served: deploying it again finishes the job.
  if (servingDeployment?.partial && servingDeployment.version === version)
    return "Redeploy";
  if (activeVersion == null) return "Deploy";
  if (version === activeVersion) return "Redeploy";
  return version < activeVersion ? "Roll back" : "Deploy";
}

/** "Deploy v2" / "Redeploy v2" / "Roll back to v1". */
export function actionPhrase(
  action: DeployAction,
  version: number,
  t: AppTranslate = englishTranslate,
): string {
  if (action === "Roll back") return t("Roll back to v{version}", { version });
  if (action === "Redeploy") return t("Redeploy v{version}", { version });
  return t("Deploy v{version}", { version });
}

type DeploymentState = Pick<
  OntologyVersionList,
  "latestDeployment" | "servingDeployment" | "resetAfterVersion"
>;

/** What a version's status depends on besides the version itself. */
export type VersionStatusContext = DeploymentState &
  Pick<OntologyVersionList, "activeVersion"> & {
    /** Latest: the newest published version, which the next one starts from (publishedHead). */
    headVersion?: number | null;
  };

/**
 * A version's one status, the first that applies. A deployment of it that is
 * running, that left it half-served, or that was its latest and failed comes
 * first, but never on a retired version: nothing serves that any more. Then
 * Active and Latest, together when both apply; Retired; and last the
 * version's own status: Published, Publishing… or Publish failed. Only a
 * published version is Active or Latest, whatever an older read of the list
 * says (a version's page reads the version and the list apart).
 */
export function versionRowStatus(
  version: Pick<OntologyVersion, "version" | "status">,
  context: VersionStatusContext,
  t: AppTranslate = englishTranslate,
): { type: StatusIndicatorProps["type"]; label: string } {
  const latest = context.latestDeployment;
  const serving = context.servingDeployment;
  const retired = isRetiredVersion(version.version, context.resetAfterVersion);
  if (!retired) {
    if (latest?.version === version.version && latest.status === "DEPLOYING")
      return { type: "in-progress", label: t("Deploying…") };
    // Ahead of a later attempt that failed before its swap: serving is still half-swapped.
    if (serving?.partial && serving.version === version.version)
      return { type: "warning", label: t("Partially deployed") };
    if (
      latest?.version === version.version &&
      latest.status === "DEPLOY_FAILED" &&
      !latest.partial
    )
      return { type: "error", label: t("Deploy failed") };
  }
  const published = version.status === "PUBLISHED";
  const active = published && version.version === context.activeVersion;
  const head = published && version.version === context.headVersion;
  if (active && head) return { type: "success", label: t("Active, Latest") };
  if (active) return { type: "success", label: t("Active") };
  if (head) return { type: "info", label: t("Latest") };
  if (retired) return { type: "stopped", label: t("Retired") };
  return versionStatusDisplay(version.status, t);
}

/**
 * The deploy action offered for a version, and why it cannot be taken. A role
 * that can never deploy hears that first, then a running deployment, then
 * what keeps this version from being deployed.
 */
export function deployButtonState(
  version: Pick<OntologyVersion, "version" | "status">,
  context: DeploymentState & {
    activeVersion?: number | null;
    canDeploy: boolean;
  },
  t: AppTranslate = englishTranslate,
): { action: DeployAction; label: string; disabledReason?: string } {
  const action = deployActionLabel(
    version.version,
    context.activeVersion,
    context.servingDeployment,
  );
  const disabledReason = !context.canDeploy
    ? t("Your role on this namespace cannot deploy or roll back versions.")
    : context.latestDeployment?.status === "DEPLOYING"
      ? t("A deployment is running")
      : isRetiredVersion(version.version, context.resetAfterVersion)
        ? t(
            "v{version} belongs to a deleted ontology and cannot be deployed.",
            {
              version: version.version,
            },
          )
        : version.status !== "PUBLISHED"
          ? t("Only a published version can be deployed.")
          : undefined;
  return {
    action,
    label: actionPhrase(action, version.version, t),
    disabledReason,
  };
}

/** The deployment alerts to show; each is absent unless its condition holds. */
export interface DeploymentAlertSet {
  deploying?: OntologyDeployment;
  redeploy?: { version: number; attempt: OntologyDeployment };
  failed?: OntologyDeployment;
  deployed?: OntologyDeployment;
}

/**
 * The deployment alerts the Versions tab shows. None is shown for a retired
 * version, which nothing serves and nobody can deploy again, except a
 * deployment still running.
 *
 * - `deploying`: the latest deployment is running.
 * - `redeploy`: serving is half-swapped on a version. `attempt` is the
 *   deployment whose steps and error explain it: the latest one when it was
 *   another try at that version, else the one that left it half-swapped. Not
 *   shown while that version is being deployed again.
 * - `failed`: the latest deployment failed before its swap. Not shown when the
 *   redeploy alert already explains it, or once dismissed.
 * - `deployed`: a deployment this visit started or saw running has finished,
 *   until dismissed. A deployment that had finished before is not news.
 */
export function deploymentAlerts(
  deployments: DeploymentState,
  watched: ReadonlySet<string>,
  dismissed: ReadonlySet<string>,
): DeploymentAlertSet {
  const latest = deployments.latestDeployment ?? null;
  const serving = deployments.servingDeployment ?? null;
  const retired = (version: number) =>
    isRetiredVersion(version, deployments.resetAfterVersion);
  const sameVersion = !!latest && latest.version === serving?.version;
  const redeploy =
    serving?.partial &&
    !retired(serving.version) &&
    !(sameVersion && latest?.status === "DEPLOYING")
      ? {
          version: serving.version,
          attempt: sameVersion && latest ? latest : serving,
        }
      : undefined;
  const current = latest && !retired(latest.version) ? latest : null;
  const open = (d: OntologyDeployment) => !dismissed.has(d.deploymentId);
  return {
    deploying: latest?.status === "DEPLOYING" ? latest : undefined,
    redeploy,
    failed:
      current?.status === "DEPLOY_FAILED" &&
      !current.partial &&
      redeploy?.version !== current.version &&
      open(current)
        ? current
        : undefined,
    deployed:
      current?.status === "DEPLOYED" &&
      watched.has(current.deploymentId) &&
      open(current)
        ? current
        : undefined,
  };
}

/** The alerts about deployments of `version`: the ones its page shows. */
export function alertsOfVersion(
  alerts: DeploymentAlertSet,
  version: number,
): DeploymentAlertSet {
  const of = <T extends { version: number }>(alert: T | undefined) =>
    alert?.version === version ? alert : undefined;
  return {
    deploying: of(alerts.deploying),
    redeploy: of(alerts.redeploy),
    failed: of(alerts.failed),
    deployed: of(alerts.deployed),
  };
}

/**
 * What to read out when a deployment starts, fails or ends: the alerts are not
 * live regions. `latest` is the latest deployment the page reports on; its
 * failure is news even when the redeploy alert explains it, or once its own
 * alert is closed.
 */
export function deploymentNews(
  alerts: DeploymentAlertSet,
  latest: OntologyDeployment | null | undefined,
  resetAfterVersion: number | null | undefined,
  t: AppTranslate = englishTranslate,
): string {
  if (alerts.deploying)
    return t("Deploying v{version}", { version: alerts.deploying.version });
  if (
    latest?.status === "DEPLOY_FAILED" &&
    !isRetiredVersion(latest.version, resetAfterVersion)
  )
    return t("Deployment of v{version} failed", { version: latest.version });
  if (alerts.deployed)
    return t("v{version} is deployed", { version: alerts.deployed.version });
  return "";
}

/** Why a version's page can show a deployment of it. */
export type KnownDeploymentRole = "latest" | "serving" | "accept";

/**
 * The deployments of `version` that today's API names, newest first, each
 * once with the first role it has: the namespace's latest deployment, its
 * serving one (`servingDeployment`), and `accept`, the one that accepting the
 * version's proposal started. No API lists every deployment of a version.
 */
export function knownDeployments(
  version: number,
  deployments: Pick<
    OntologyVersionList,
    "latestDeployment" | "servingDeployment"
  >,
  accept: OntologyDeployment | null,
): { role: KnownDeploymentRole; deployment: OntologyDeployment }[] {
  const named: [KnownDeploymentRole, OntologyDeployment | null | undefined][] =
    [
      ["latest", deployments.latestDeployment],
      ["serving", deployments.servingDeployment],
      ["accept", accept],
    ];
  const known: { role: KnownDeploymentRole; deployment: OntologyDeployment }[] =
    [];
  for (const [role, deployment] of named) {
    if (
      deployment?.version === version &&
      !known.some((k) => k.deployment.deploymentId === deployment.deploymentId)
    )
      known.push({ role, deployment });
  }
  // Deployment ids start with the time they were made, so they sort by it.
  return known.sort((a, b) =>
    a.deployment.deploymentId < b.deployment.deploymentId ? 1 : -1,
  );
}

/** OntologyVersionNumber's upper bound in the API (its @range). */
const MAX_VERSION_NUMBER = 1_000_000_000;

/**
 * The version a page address names: a whole number from 1 to 1,000,000,000,
 * written as versionHref writes it, or null for anything else.
 */
export function versionNumberOf(text: string | undefined): number | null {
  if (!text || !/^[1-9]\d{0,9}$/.test(text)) return null;
  const version = Number(text);
  return version <= MAX_VERSION_NUMBER ? version : null;
}

/**
 * The tabs of a version's page. Each has its own URL, `?tab=<id>`, so a link
 * can open one and a reload keeps it.
 */
const VERSION_PAGE_TABS = ["changes", "deployment"] as const;
export type VersionPageTab = (typeof VERSION_PAGE_TABS)[number];

/** The tab a `?tab=` value names; a missing or unknown one shows Changes. */
export function versionPageTab(value: string | null): VersionPageTab {
  return VERSION_PAGE_TABS.find((tab) => tab === value) ?? "changes";
}

/** The URL of one tab of a version's page. */
export function versionTabHref(
  namespace: string,
  version: number,
  tab: VersionPageTab,
): string {
  return `${versionHref(namespace, version)}?tab=${tab}`;
}

/**
 * The version the next publish builds on: the newest published one above the
 * reset floor (the engine's `registry.head_version`), or null.
 */
export function publishedHead(
  versions: readonly Pick<OntologyVersion, "version" | "status">[],
  resetAfterVersion: number | null | undefined,
): number | null {
  const heads = versions
    .filter(
      (v) =>
        v.status === "PUBLISHED" &&
        !isRetiredVersion(v.version, resetAfterVersion),
    )
    .map((v) => v.version);
  return heads.length > 0 ? Math.max(...heads) : null;
}

/** A version at or below the reset floor belongs to a deleted ontology and cannot be deployed. */
export function isRetiredVersion(
  version: number,
  resetAfterVersion: number | null | undefined,
): boolean {
  return resetAfterVersion != null && version <= resetAfterVersion;
}

const CHANGE_COUNTS: readonly [change: keyof DiffCounts, label: AppMessage][] =
  [
    ["added", "{count} added"],
    ["removed", "{count} removed"],
    ["changed", "{count} changed"],
  ];

/** Each kind's count of one change, summed over `kinds`. */
function totals(
  summary: Partial<Record<SchemaKind, DiffCounts>>,
  kinds: readonly SchemaKind[],
): [count: number, label: AppMessage][] {
  return CHANGE_COUNTS.map(([change, label]) => [
    kinds.reduce((n, kind) => n + (summary[kind]?.[change] ?? 0), 0),
    label,
  ]);
}

/** "8 added, 1 removed": the counts that are not zero, added, removed, changed. */
function countsLabel(
  summary: Partial<Record<SchemaKind, DiffCounts>>,
  kinds: readonly SchemaKind[],
  t: AppTranslate,
): string {
  return totals(summary, kinds)
    .filter(([count]) => count !== 0)
    .map(([count, label]) => t(label, { count }))
    .join(t(", "));
}

/**
 * A version's changes as the Versions table shows them, with the version
 * they are counted from, classes first: "From v4: classes 8 added, 1 removed;
 * properties 80 added, 8 changed". Properties add up relationships and
 * attributes per change, and a count of zero is left out. A version with no
 * base (parent) reads "First version", and one with no counts recorded "-".
 */
export function changesSummary(
  version: Pick<OntologyVersion, "parentVersion" | "diffSummary">,
  t: AppTranslate = englishTranslate,
): string {
  const base = version.parentVersion ?? null;
  if (base === null) return t("First version");
  const summary = version.diffSummary;
  if (!summary) return "-";
  const classes = countsLabel(summary, ["classes"], t);
  const properties = countsLabel(
    summary,
    ["objectProperties", "datatypeProperties"],
    t,
  );
  const changes =
    classes && properties
      ? t("classes {classes}; properties {properties}", { classes, properties })
      : classes
        ? t("classes {counts}", { counts: classes })
        : properties
          ? t("properties {counts}", { counts: properties })
          : null;
  return changes === null
    ? t("From v{version}: no changes", { version: base })
    : t("From v{version}: {changes}", { version: base, changes });
}

/**
 * Whether a version's change counts link to the Changes tab of its page. Only
 * a published version's page has the tab, and a summary that counts no change,
 * or none recorded, has nothing to show there.
 */
export function linksToChanges(
  version: Pick<OntologyVersion, "status" | "diffSummary">,
): boolean {
  return (
    version.status === "PUBLISHED" &&
    !!version.diffSummary &&
    totals(version.diffSummary, [
      "classes",
      "objectProperties",
      "datatypeProperties",
    ]).some(([count]) => count !== 0)
  );
}

export type ChangeType = "added" | "removed" | "changed";
export type TermKind = "class" | "relationship" | "attribute";

/** One term a version added, removed or changed. */
export interface VersionChange {
  change: ChangeType;
  kind: TermKind;
  iri: string;
  /** The IRI's last segment: the diff records IRIs only, not labels. */
  name: string;
}

export const CHANGE_TYPES: readonly ChangeType[] = [
  "removed",
  "changed",
  "added",
];
export const TERM_KINDS: readonly TermKind[] = [
  "class",
  "relationship",
  "attribute",
];
const KIND_OF: Record<TermKind, SchemaKind> = {
  class: "classes",
  relationship: "objectProperties",
  attribute: "datatypeProperties",
};

/** Removed, then changed, then added: what a deploy takes away comes first. */
export function byChange(a: VersionChange, b: VersionChange): number {
  return CHANGE_TYPES.indexOf(a.change) - CHANGE_TYPES.indexOf(b.change);
}

export function byKind(a: VersionChange, b: VersionChange): number {
  return TERM_KINDS.indexOf(a.kind) - TERM_KINDS.indexOf(b.kind);
}

/**
 * Every term of a version's diff, a row each: removed, changed, added; within
 * that classes, relationships, attributes; then by name.
 */
export function versionChanges(
  diff: OntologyVersionDetail["diff"],
): VersionChange[] {
  const rows: VersionChange[] = [];
  for (const change of CHANGE_TYPES) {
    for (const kind of TERM_KINDS) {
      for (const iri of diff[KIND_OF[kind]]?.[change] ?? []) {
        rows.push({ change, kind, iri, name: iriTail(iri) });
      }
    }
  }
  return rows.sort(
    (a, b) => byChange(a, b) || byKind(a, b) || a.name.localeCompare(b.name),
  );
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// The engine's refusal of a version at or below the reset floor (versions/deploy.py
// start_deployment); such a version stays undeployable, so no retry is offered.
const RETIRED_VERSION_ERROR = "belongs to a deleted ontology";

/** `text` without the trailing periods it may carry, so a template can add exactly one. */
function withoutFinalPeriod(text: string): string {
  return text.trim().replace(/\.+$/, "");
}

/**
 * Why an accept's deployment was held, and what to do: open the version from
 * the Versions tab and deploy it from its page, as the tab deploys only from
 * its deployment alerts. Neither page that shows the message, the designer
 * page or the proposal page, has the tab itself, so the copy names it with a
 * `{versions}` placeholder that the page shows as a link to it
 * (WithVersionsLink).
 */
/** The line of a breaking-metrics list for the metrics the caller's grant leaves out, which the API does not count. */
export function hiddenMetricsText(t: AppTranslate = englishTranslate): string {
  return t("Governed metrics that your role cannot see");
}

export function autoDeployHeldMessage(
  held: AutoDeployHeld,
  t: AppTranslate = englishTranslate,
): string {
  if (held.reason === "BREAKING_METRICS") {
    // One metric can lose several classes, so it appears once per missing class.
    const names = [...new Set((held.metrics ?? []).map((m) => m.name))].join(
      ", ",
    );
    // The caller's grant leaves the metrics out: the API says only that some break.
    if (!names && held.metricsHidden)
      return t(
        "Deploying would break governed metrics that your role cannot see. Someone who can see them has to deploy this version.",
      );
    return t(
      "Deploying would break governed metrics: {names}. Review the impact, then open this version from {versions} and deploy it.",
      { names: withoutFinalPeriod(names) },
    );
  }
  if (held.reason === "DEPLOY_IN_PROGRESS") {
    return t(
      "Another deployment was running. When it finishes, open this version from {versions} and deploy it.",
    );
  }
  const reason = withoutFinalPeriod(held.error ?? t("unknown error"));
  return held.error?.includes(RETIRED_VERSION_ERROR)
    ? t("The deployment could not start: {reason}.", { reason })
    : t(
        "The deployment could not start: {reason}. Open this version from {versions} and deploy it again.",
        { reason },
      );
}

/** The tables and columns a version maps that the approved source catalog does not list. */
export type FoundCatalogGaps = Pick<
  CatalogGaps,
  "missingTables" | "missingColumns"
>;

/**
 * What a check of a version's mapping against the approved source catalog
 * found missing; null when it found nothing, or did not run or could not read
 * the catalog, as a failed check blocks nothing.
 */
export function catalogGapsFound(
  gaps: CatalogGaps | null | undefined,
): FoundCatalogGaps | null {
  if (!gaps || gaps.error) return null;
  const { missingTables, missingColumns } = gaps;
  return missingTables.length > 0 || missingColumns.length > 0
    ? { missingTables, missingColumns }
    : null;
}

/**
 * A missing table as a catalog warning names it: the mapping's rr:tableName
 * without its SQL quotes, as the engine names the table of a missing column.
 */
export function catalogTableName(literal: string): string {
  return splitSqlIdentPath(literal).join(".");
}

/** What a catalog check found missing, by name: the tables, then each column as table.column. */
export function catalogGapNames(found: FoundCatalogGaps): string[] {
  return [
    ...found.missingTables.map(catalogTableName),
    ...found.missingColumns.map((c) => `${c.table}.${c.column}`),
  ];
}

/** The most names a sentence lists; it counts the others. */
const NAMES_IN_A_SENTENCE = 10;

/** Names for a sentence: the first ten, then how many more there are. */
export function listNames(
  names: readonly string[],
  t: AppTranslate = englishTranslate,
): string {
  const listed = names.slice(0, NAMES_IN_A_SENTENCE).join(", ");
  return names.length > NAMES_IN_A_SENTENCE
    ? listed +
        t(", and {count} more", { count: names.length - NAMES_IN_A_SENTENCE })
    : listed;
}

/** IRIs up to this long show whole in a table cell. */
const SHORT_IRI = 40;

/**
 * The end of `iri` from its `segments`-th path or fragment segment from the
 * last, after an ellipsis, as in "…/class/Premium-customer"; the whole IRI
 * once it has no more. A trailing separator ends no segment. One with no
 * separator at all (a URN, say) first shows its last characters.
 */
function iriEnd(iri: string, segments: number): string {
  const end = iri.replace(/[#/]+$/, "").length;
  const separators: number[] = [];
  for (let i = 0; i < end; i++)
    if (iri[i] === "/" || iri[i] === "#") separators.push(i);
  if (segments <= separators.length) {
    const start = separators[separators.length - segments];
    return start > 0 ? `…${iri.slice(start)}` : iri;
  }
  const chars = Array.from(iri);
  return separators.length === 0 && segments === 2 && chars.length > SHORT_IRI
    ? `…${chars.slice(-(SHORT_IRI - 1)).join("")}`
    : iri;
}

/**
 * How a table shows its IRIs: a short one whole, a long one by its end, at
 * least its last two segments, and as many more as it takes to tell it from
 * the others (two classes' attributes of one name, for example). The table
 * keeps the whole IRI to copy and to show on demand.
 */
export function shortIris(
  iris: readonly string[],
): ReadonlyMap<string, string> {
  const shown = new Map<string, string>();
  const unique = [...new Set(iris)];
  let pending = unique.filter((iri) => iri.length > SHORT_IRI);
  for (const iri of unique) if (iri.length <= SHORT_IRI) shown.set(iri, iri);
  for (let segments = 2; pending.length > 0; segments++) {
    const ends = new Map(unique.map((iri) => [iri, iriEnd(iri, segments)]));
    const counts = new Map<string, number>();
    for (const end of ends.values())
      counts.set(end, (counts.get(end) ?? 0) + 1);
    pending = pending.filter((iri) => {
      const end = ends.get(iri) ?? iri;
      if (end !== iri && counts.get(end) !== 1) return true;
      shown.set(iri, end);
      return false;
    });
  }
  return shown;
}
