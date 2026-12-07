// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Pure helpers for the Ontology designer. Helpers that build copy take the
 * caller's `t` and default to English (as the Versions tab helpers do).
 */
import type { FlashbarProps } from "@cloudscape-design/components/flashbar";
import type { IconProps } from "@cloudscape-design/components/icon";
import { ApiError } from "@components/ApiClientProvider";
import { objectField } from "@utils/object-field";
import type {
  GraphEdgeData,
  GraphNodeData,
} from "@components/graph/OntologyGraphFlow";
import type {
  AutoDeployHeld,
  OntologyVersionList,
} from "../../../services/ontology-engine";
import {
  studioErrorDetail,
  type StudioDiff,
  type StudioDraft,
  type StudioGraph,
  type StudioHistoryEntry,
  type StudioPreviewGraph,
  type StudioTermProperty,
} from "../../../services/studio";
import { formatAppMessage } from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";
import { splitSqlIdentPath } from "@pages/ontology/induce/grounding";
import type { OntologyTab } from "@pages/ontology/ontology-links";

const englishTranslate: AppTranslate = (message, values) =>
  formatAppMessage("en", message, values);

/** Shown when a write lost to another change (409 DraftConflict). */
export function conflictMessage(t: AppTranslate = englishTranslate): string {
  return t(
    "Another change was applied first. The draft was reloaded; check it and try again.",
  );
}

/**
 * The largest request body the designer sends, in UTF-8 bytes. The API's WAF
 * (AWSManagedRulesCommonRuleSet, SizeRestrictions_BODY) blocks a body over
 * 8 KB with a bare 403 before the engine sees it. The engine's limits count
 * characters, and Japanese or Korean text takes three bytes a character, so a
 * message or description well inside them can still be blocked.
 */
export const MAX_REQUEST_BYTES = 8000;

/** The size of `body` as the API client sends it: JSON, in UTF-8 bytes. */
export function requestBytes(body: unknown): number {
  return new TextEncoder().encode(JSON.stringify(body)).length;
}

/**
 * What to tell the user about a failed request: the engine's own message (a
 * designer `detail.message`, or the plain-string `detail` of the accept errors
 * that predate the designer), else a general one. A FastAPI list-form 422 or a body
 * that is not JSON leaves `ApiError.message` as raw request text, never shown.
 */
export function errorMessage(
  e: unknown,
  t: AppTranslate = englishTranslate,
): string {
  if (!(e instanceof ApiError)) {
    return e instanceof Error ? e.message : String(e);
  }
  const message = studioErrorDetail(e)?.message;
  if (typeof message === "string" && message) return message;
  const detail = objectField(e.body, "detail");
  if (typeof detail === "string" && detail) return detail;
  const bodyMessage = objectField(e.body, "message");
  // API Gateway's answer for a request its WAF blocked: no word on why.
  if (e.status === 403 && bodyMessage === "Forbidden")
    return t(
      "The request was blocked before it reached the server, most likely because it is larger than 8 KB (Japanese, Korean and other non-Latin characters take up to 3 bytes each). Shorten the text and try again.",
    );
  // The authorizer's refusal (a role that may read the draft but not change
  // it): its text names IAM policies, so say it as the API client does.
  if (e.status === 403)
    return t("You are not authorized to perform this action.");
  if (typeof bodyMessage === "string" && bodyMessage) return bodyMessage;
  return t(
    "The request failed (HTTP {status}). Reload the page and try again.",
    { status: e.status },
  );
}

const XSD = "http://www.w3.org/2001/XMLSchema#";

/** The XSD datatypes offered for a new or changed attribute range. */
export const DATATYPES = [
  "string",
  "integer",
  "decimal",
  "boolean",
  "date",
  "dateTime",
  "double",
  "long",
].map((local) => ({
  value: `${XSD}${local}`,
  label: `xsd:${local}`,
}));

/** A datatype as the designer names it: "xsd:date" for an XSD type, the IRI's tail for any other. */
export function datatypeLabel(iri: string): string {
  return iri.startsWith(XSD) ? `xsd:${iri.slice(XSD.length)}` : iriTail(iri);
}

/**
 * A class's properties as the Inspector lists them: its attributes and its
 * relationships, each with the ones from the class before the ones into it,
 * and by label within each.
 */
export function splitProperties(
  properties: StudioTermProperty[],
  locale?: string,
): { attributes: StudioTermProperty[]; relationships: StudioTermProperty[] } {
  const order = (a: StudioTermProperty, b: StudioTermProperty) =>
    a.direction === b.direction
      ? a.label.localeCompare(b.label, locale)
      : a.direction === "outgoing"
        ? -1
        : 1;
  return {
    attributes: properties
      .filter((p) => p.kind === "datatypeProperty")
      .sort(order),
    relationships: properties
      .filter((p) => p.kind === "objectProperty")
      .sort(order),
  };
}

/** What became of a change in a later revision of the loaded history. */
export interface HistoryFate {
  /**
   * "undone": its newest revision (the change, or the last redo of it) was
   * undone; "redone": it was undone and redone, and the redo is in effect.
   */
  kind: "undone" | "redone";
  /** The undo or the redo that decided it. */
  revision: number;
  /** Undone, and Redo can still restore it (the engine holds it for Redo). */
  restorable: boolean;
}

/**
 * The fate of each loaded entry that a later undo or redo names. An undo or a
 * redo names its target. A redo is a revision of its own, so a later undo
 * names the redo, not the change: the chain is followed to its newest link.
 * Pages load newest first, so the undo or redo of a loaded entry is loaded
 * too. Entries no undo names have no fate.
 */
export function historyFates(
  entries: StudioHistoryEntry[],
): Map<number, HistoryFate> {
  const byRevision = new Map(entries.map((e) => [e.revision, e]));
  const undoneBy = new Map<number, number>();
  const redoneBy = new Map<number, number>();
  for (const e of entries) {
    if (e.target === null) continue;
    if (e.kind === "undo") undoneBy.set(e.target, e.revision);
    if (e.kind === "redo") redoneBy.set(e.target, e.revision);
  }
  const fates = new Map<number, HistoryFate>();
  for (const e of entries) {
    let link = e.revision;
    let fate: HistoryFate | undefined;
    // Each step moves to a newer revision, so the walk ends; the bound only
    // guards against a malformed page that names its targets in a loop.
    for (let step = 0; step <= entries.length; step++) {
      const undo = undoneBy.get(link);
      if (undo === undefined) break;
      const redo = redoneBy.get(link);
      if (redo === undefined) {
        fate = {
          kind: "undone",
          revision: undo,
          restorable: byRevision.get(link)?.undone ?? false,
        };
        break;
      }
      fate = { kind: "redone", revision: redo, restorable: false };
      link = redo;
    }
    if (fate) fates.set(e.revision, fate);
  }
  return fates;
}

/** The last path or fragment segment of an IRI, for display. */
export function iriTail(iri: string): string {
  const parts = iri.replace(/[#/]+$/, "").split(/[#/]/);
  const tail = parts[parts.length - 1] || iri;
  try {
    return decodeURIComponent(tail);
  } catch {
    // A stray "%" is not valid percent-encoding; show the tail as it is.
    return tail;
  }
}

/**
 * A mapping's table or column as the engine names it in its messages: the last
 * segment of the ``rr:tableName`` or ``rr:column`` value, without SQL quotes.
 */
export function sqlName(name: string): string {
  const segments = splitSqlIdentPath(name);
  return segments[segments.length - 1];
}

/** The nodes of the draft graph, or of a change set preview with its marks. */
export function toFlowNodes(
  graph: StudioGraph | StudioPreviewGraph,
): GraphNodeData[] {
  return graph.nodes.map((n) => ({
    id: n.iri,
    uri: n.iri,
    label: n.label,
    kind: n.grounded ? "grounded" : "class",
    attributes: n.attributes.map((a) => ({
      label: a.label,
      range: a.range ?? undefined,
    })),
    highlight: ("preview" in n && n.preview) || undefined,
  }));
}

export function toFlowEdges(
  graph: StudioGraph | StudioPreviewGraph,
): GraphEdgeData[] {
  return graph.edges.map((e) => ({
    id: e.id,
    source: e.source,
    target: e.target,
    kind: e.kind,
    label: e.kind === "objectProperty" ? e.label : undefined,
    highlight: ("preview" in e && e.preview) || undefined,
  }));
}

/** "Revision 7, built on v3" for the top bar. */
export function revisionLine(
  draft: StudioDraft,
  t: AppTranslate = englishTranslate,
): string {
  return draft.baseVersion === null
    ? t("Revision {revision}, built on no version", {
        revision: draft.revision,
      })
    : t("Revision {revision}, built on v{version}", {
        revision: draft.revision,
        version: draft.baseVersion,
      });
}

/**
 * The number the accept of a designer draft publishes: one past the
 * namespace's newest version (the first of `list`, newest first), as the
 * engine numbers it, a failed publish and a retired version included; v1
 * when there is none. Opening the draft already captured an ontology that
 * predates versioning as a version of its own.
 */
export function nextVersionNumber(
  list: Pick<OntologyVersionList, "versions">,
): number {
  return (list.versions[0]?.version ?? 0) + 1;
}

/** How many terms a diff removes and adds, over every kind. */
export function diffCounts(diff: StudioDiff): {
  added: number;
  removed: number;
  changed: number;
} {
  const kinds = Object.values(diff);
  return {
    added: kinds.reduce((n, k) => n + k.added.length, 0),
    removed: kinds.reduce((n, k) => n + k.removed.length, 0),
    changed: kinds.reduce((n, k) => n + k.changed.length, 0),
  };
}

/**
 * What became of the deployment an accept asked for, as its flash follows
 * it. `not-asked`: the accept did not ask for one. `starting`: the accept
 * worker has not recorded the deployment yet, and `unrecorded`: it had not
 * by the end of that wait. `held`: it did not start. `late`: it was still
 * running when its wait ended.
 */
export type AcceptDeploy =
  | { kind: "not-asked" }
  | { kind: "starting" }
  | { kind: "unrecorded" }
  | { kind: "held"; held: AutoDeployHeld }
  | { kind: "deploying" }
  | { kind: "late" }
  | { kind: "failed"; error: string | null }
  | { kind: "deployed" };

/** An accept from the designer that published `version`, as its one flash follows it. */
export interface AcceptFlow {
  /** The flash's id: the flow's updates go to that flash only. */
  id: string;
  version: number;
  deploy: AcceptDeploy;
}

/**
 * A line of the accept's flash: how far a step got, and the tab of the
 * Ontology page that shows it. The line of the published version links the
 * version's own page instead: it has `version`, and its text names that
 * version where `{version}` stands.
 */
export interface AcceptStepLine {
  icon: IconProps.Name;
  text: string;
  tab: Extract<OntologyTab, "versions"> | null;
  version?: number;
}

/**
 * The lines of the accept's flash while there is a deployment to follow: the
 * version published, then the deployment. Null when no deployment started or
 * none was asked for: the flash says why in a sentence instead.
 */
export function acceptStepLines(
  flow: AcceptFlow,
  t: AppTranslate = englishTranslate,
): AcceptStepLine[] | null {
  const { deploy } = flow;
  const values = { version: flow.version };
  const versions = (icon: IconProps.Name, text: string): AcceptStepLine => ({
    icon,
    text,
    tab: "versions",
  });
  let deployment: AcceptStepLine;
  switch (deploy.kind) {
    case "not-asked":
    case "held":
    case "unrecorded":
      return null;
    case "starting":
      // Nothing to follow yet.
      deployment = {
        icon: "status-pending",
        text: t("Waiting for the deployment to start…"),
        tab: null,
      };
      break;
    case "deploying":
      deployment = versions(
        "status-in-progress",
        t("Deploying v{version}…", values),
      );
      break;
    case "late":
      deployment = versions(
        "status-in-progress",
        t("The deployment of v{version} is still running.", values),
      );
      break;
    case "failed": {
      const failed = t("The deployment of v{version} failed.", values);
      deployment = versions(
        "status-negative",
        deploy.error ? `${failed} ${deploy.error}` : failed,
      );
      break;
    }
    case "deployed":
      deployment = versions(
        "status-positive",
        `${t("v{version} is deployed.", values)} ${t("Database queries use this version within a few minutes.")}`,
      );
      break;
  }
  return [
    {
      icon: "status-positive",
      text: t("Published as version {version}."),
      tab: null,
      version: flow.version,
    },
    deployment,
  ];
}

/** The accept flash's type, and whether a step it shows is still running. */
export function acceptFlashType(deploy: AcceptDeploy): {
  type: FlashbarProps.Type;
  loading: boolean;
} {
  switch (deploy.kind) {
    case "not-asked":
      return { type: "success", loading: false };
    case "held":
      return { type: "warning", loading: false };
    case "starting":
    case "deploying":
      return { type: "info", loading: true };
    case "unrecorded":
    case "late":
      return { type: "info", loading: false };
    case "failed":
      return { type: "error", loading: false };
    case "deployed":
      return { type: "success", loading: false };
  }
}
