// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import { describe, it, expect } from "vitest";
import { ApiError } from "@components/ApiClientProvider";
import {
  acceptFlashType,
  acceptStepLines,
  datatypeLabel,
  diffCounts,
  errorMessage,
  historyFates,
  iriTail,
  MAX_REQUEST_BYTES,
  nextVersionNumber,
  requestBytes,
  revisionLine,
  splitProperties,
  sqlName,
  toFlowEdges,
  toFlowNodes,
  type AcceptDeploy,
} from "./studio-helpers";
import { formatAppMessage } from "../../../i18n/appMessages";
import type { OntologyVersion } from "../../../services/ontology-engine";
import type {
  StudioGraph,
  StudioGraphNode,
  StudioHistoryEntry,
  StudioTermProperty,
} from "../../../services/studio";

const NODE: StudioGraphNode = {
  iri: "http://e/o#Customer",
  label: "Customer",
  grounded: false,
  editable: true,
  attributes: [{ iri: "http://e/o#email", label: "email", range: null }],
  attributeCount: 1,
};

describe("studio helpers", () => {
  it("shows the tail of an IRI", () => {
    expect(iriTail("http://e/o#Customer")).toBe("Customer");
    expect(iriTail("http://e/o/class/%EA%B3%A0%EA%B0%9D")).toBe("고객");
    expect(iriTail("http://e/o/")).toBe("o");
  });

  it("shows an IRI tail that is not valid percent-encoding as it is", () => {
    // decodeURIComponent throws URIError on a stray "%"; a render must not.
    expect(iriTail("http://e/o#100%")).toBe("100%");
    expect(iriTail("http://e/o#%E0%A4%A")).toBe("%E0%A4%A");
  });

  it("maps the graph API onto the flow component", () => {
    const graph: StudioGraph = {
      revision: 1,
      mode: "full",
      focus: null,
      totalClasses: 2,
      truncated: false,
      nodes: [NODE, { ...NODE, iri: "http://e/o#Order", grounded: true }],
      edges: [
        {
          id: "op|p|c|o",
          kind: "objectProperty",
          source: "http://e/o#Order",
          target: "http://e/o#Customer",
          iri: "http://e/o#placedBy",
          label: "placed by",
        },
        {
          id: "sub|a|b",
          kind: "subClassOf",
          source: "http://e/o#Order",
          target: "http://e/o#Customer",
        },
      ],
    };
    const nodes = toFlowNodes(graph);
    expect(nodes[0]).toMatchObject({
      id: "http://e/o#Customer",
      kind: "class",
      attributes: [{ label: "email", range: undefined }],
    });
    expect(nodes[1].kind).toBe("grounded");
    expect(toFlowEdges(graph).map((e) => [e.kind, e.label])).toEqual([
      ["objectProperty", "placed by"],
      ["subClassOf", undefined],
    ]);
  });

  it("carries a preview's marks as highlights", () => {
    const edge = {
      id: "sub|a|b",
      kind: "subClassOf" as const,
      source: "http://e/o#Order",
      target: "http://e/o#Customer",
    };
    const graph: StudioGraph = {
      revision: 1,
      mode: "full",
      focus: null,
      totalClasses: 2,
      truncated: false,
      nodes: [NODE, { ...NODE, iri: "http://e/o#Order" }],
      edges: [edge, { ...edge, id: "sub|b|a" }],
    };
    const preview = {
      ...graph,
      nodes: [
        { ...graph.nodes[0], preview: "added" as const },
        { ...graph.nodes[1], preview: null },
      ],
      edges: [
        { ...graph.edges[0], preview: "changed" as const },
        { ...graph.edges[1], preview: null },
      ],
    };
    expect(toFlowNodes(preview).map((n) => n.highlight)).toEqual([
      "added",
      undefined,
    ]);
    expect(toFlowEdges(preview).map((e) => e.highlight)).toEqual([
      "changed",
      undefined,
    ]);
    expect(toFlowNodes(graph).every((n) => n.highlight === undefined)).toBe(
      true,
    );
  });

  it("describes the revision and counts a diff", () => {
    expect(revisionLine({ revision: 7, baseVersion: 3 } as never)).toBe(
      "Revision 7, built on v3",
    );
    expect(revisionLine({ revision: 0, baseVersion: null } as never)).toBe(
      "Revision 0, built on no version",
    );
    expect(
      diffCounts({
        classes: { added: ["a"], removed: ["b", "c"], changed: [] },
        objectProperties: { added: [], removed: ["d"], changed: ["e"] },
        datatypeProperties: { added: [], removed: [], changed: [] },
      }),
    ).toEqual({ added: 1, removed: 3, changed: 1 });
  });

  it("says what went wrong in words the engine chose, or in general ones", () => {
    const studio = new ApiError(409, "InvalidChange", "x is not a class", {
      detail: { code: "InvalidChange", message: "x is not a class" },
    });
    const plain = new ApiError(409, "UNKNOWN_ERROR", "Cannot accept", {
      detail: "Cannot accept a rejected proposal",
    });
    const list = new ApiError(422, "UNKNOWN_ERROR", "API POST /x failed", {
      detail: [{ loc: ["body", "ops"], msg: "field required" }],
    });
    const gateway = new ApiError(404, "UNKNOWN_ERROR", "Not Found", {
      message: "Missing Authentication Token",
    });
    const noBody = new ApiError(502, "UNKNOWN_ERROR", "API GET /x failed");
    expect(errorMessage(studio)).toBe("x is not a class");
    expect(errorMessage(plain)).toBe("Cannot accept a rejected proposal");
    expect(errorMessage(list)).toBe(
      "The request failed (HTTP 422). Reload the page and try again.",
    );
    expect(errorMessage(gateway)).toBe("Missing Authentication Token");
    expect(errorMessage(noBody)).toBe(
      "The request failed (HTTP 502). Reload the page and try again.",
    );
    expect(errorMessage(new TypeError("Failed to fetch"))).toBe(
      "Failed to fetch",
    );
  });

  it("explains the bare 403 of the API's WAF instead of showing 'Forbidden'", () => {
    // API Gateway's answer for a request the WAF blocked, as the client parses it.
    const blocked = new ApiError(403, "UNKNOWN_ERROR", "Forbidden", {
      message: "Forbidden",
    });
    expect(errorMessage(blocked)).toMatch(
      /^The request was blocked before it reached the server, most likely because it is larger than 8 KB/,
    );
    // A refusal the engine words itself is shown as it is.
    const engine = new ApiError(
      403,
      "UNKNOWN_ERROR",
      "This endpoint is internal",
      {
        detail: "This endpoint is internal",
      },
    );
    expect(errorMessage(engine)).toBe("This endpoint is internal");
  });

  it("words an authorizer's refusal as the console's permission message", () => {
    // The authorizer denies a role that may read the draft but not change it.
    for (const body of [
      {
        message:
          "User is not authorized to access this resource with an explicit deny in an identity-based policy",
      },
      { Message: "User is not authorized to access this resource" },
      undefined,
    ]) {
      const denied = new ApiError(403, "FORBIDDEN", "denied", body);
      expect(errorMessage(denied)).toBe(
        "You are not authorized to perform this action.",
      );
    }
  });

  it("measures a request body in the UTF-8 bytes the API client sends", () => {
    expect(requestBytes({ text: "abc" })).toBe('{"text":"abc"}'.length);
    // Hangul takes three bytes a character.
    expect(requestBytes({ text: "가".repeat(2800) })).toBe(
      '{"text":""}'.length + 3 * 2800,
    );
    expect(requestBytes({ text: "가".repeat(2800) })).toBeGreaterThan(
      MAX_REQUEST_BYTES,
    );
    expect(requestBytes({ text: "a".repeat(4000) })).toBeLessThan(
      MAX_REQUEST_BYTES,
    );
  });
});

describe("nextVersionNumber", () => {
  const row = (version: number, status: OntologyVersion["status"]) => ({
    version,
    status,
    ontologyId: "o",
    source: "PROPOSAL" as const,
  });

  it("is one past the newest version, whatever became of it", () => {
    expect(nextVersionNumber({ versions: [row(6, "PUBLISHED")] })).toBe(7);
    // A publish that failed keeps its number, and so does a retired version.
    expect(
      nextVersionNumber({
        versions: [row(7, "PUBLISH_FAILED"), row(6, "PUBLISHED")],
      }),
    ).toBe(8);
  });

  it("is v1 in a namespace without a version", () => {
    expect(nextVersionNumber({ versions: [] })).toBe(1);
  });
});

describe("sqlName", () => {
  it("is the last segment of a mapping's table or column, without its SQL quotes", () => {
    expect(sqlName('"email"')).toBe("email");
    expect(sqlName("email")).toBe("email");
    expect(sqlName('"sales"."orders"')).toBe("orders");
    expect(sqlName('"q1.results"')).toBe("q1.results");
    expect(sqlName('"say""hi"')).toBe('say"hi');
  });
});

describe("datatypeLabel", () => {
  it("names an XSD datatype with its prefix and any other by its tail", () => {
    expect(datatypeLabel("http://www.w3.org/2001/XMLSchema#date")).toBe(
      "xsd:date",
    );
    expect(datatypeLabel("http://www.w3.org/2000/01/rdf-schema#Literal")).toBe(
      "Literal",
    );
  });
});

describe("splitProperties", () => {
  const property = (
    label: string,
    kind: StudioTermProperty["kind"],
    direction: StudioTermProperty["direction"] = "outgoing",
  ): StudioTermProperty => ({
    iri: `http://e/o#${label}`,
    label,
    kind,
    direction,
    other: null,
    otherLabel: null,
    otherDeclared: false,
  });

  it("lists attributes and relationships apart, from the class first, then by label", () => {
    const { attributes, relationships } = splitProperties([
      property("treats", "objectProperty"),
      property("dose", "datatypeProperty"),
      property("prescribed", "objectProperty", "incoming"),
      property("administered date", "datatypeProperty"),
      property("allergen", "objectProperty", "incoming"),
      property("brand", "objectProperty"),
    ]);
    expect(attributes.map((p) => p.label)).toEqual([
      "administered date",
      "dose",
    ]);
    expect(relationships.map((p) => p.label)).toEqual([
      "brand",
      "treats",
      "allergen",
      "prescribed",
    ]);
  });

  it("sorts by the locale it is given", () => {
    const labels = ["b", "Ä", "a"].map((l) => property(l, "datatypeProperty"));
    expect(
      splitProperties(labels, "de").attributes.map((p) => p.label),
    ).toEqual(["a", "Ä", "b"]);
  });
});

describe("historyFates", () => {
  const entry = (
    revision: number,
    kind: StudioHistoryEntry["kind"],
    target: number | null = null,
    undone = false,
  ): StudioHistoryEntry => ({
    revision,
    kind,
    source: "user",
    rationale: null,
    changeSetId: null,
    author: "alice",
    at: null,
    summary: [],
    opCount: 1,
    target,
    warnings: [],
    active: !undone,
    undone,
  });

  it("says which revision undid a change, and whether Redo can restore it", () => {
    const fates = historyFates([
      entry(3, "undo", 2),
      entry(2, "apply", null, true),
      entry(1, "apply"),
    ]);
    expect(fates.get(2)).toEqual({
      kind: "undone",
      revision: 3,
      restorable: true,
    });
    // A change no undo names, and the undo itself, have no fate.
    expect(fates.has(1)).toBe(false);
    expect(fates.has(3)).toBe(false);
  });

  it("keeps an undone change undone once a later change emptied the redo stack", () => {
    const fates = historyFates([
      entry(52, "apply"),
      entry(51, "undo", 50),
      entry(50, "apply"),
    ]);
    expect(fates.get(50)).toEqual({
      kind: "undone",
      revision: 51,
      restorable: false,
    });
  });

  it("follows a redo to the undo of the redo", () => {
    // Change 1, undone at 2, redone at 3; the redo undone at 4: Redo holds 3.
    const fates = historyFates([
      entry(4, "undo", 3),
      entry(3, "redo", 1, true),
      entry(2, "undo", 1),
      entry(1, "apply"),
    ]);
    expect(fates.get(1)).toEqual({
      kind: "undone",
      revision: 4,
      restorable: true,
    });
    expect(fates.get(3)).toEqual({
      kind: "undone",
      revision: 4,
      restorable: true,
    });
  });

  it("says when a change was redone and the redo is still in effect", () => {
    const fates = historyFates([
      entry(3, "redo", 1),
      entry(2, "undo", 1),
      entry(1, "apply"),
    ]);
    expect(fates.get(1)).toEqual({
      kind: "redone",
      revision: 3,
      restorable: false,
    });
    expect(fates.has(3)).toBe(false);
  });

  it("ends on a malformed page whose redos name each other in a loop", () => {
    const fates = historyFates([
      entry(4, "undo", 3),
      entry(3, "redo", 1),
      entry(2, "undo", 1),
      entry(1, "redo", 3),
    ]);
    expect(fates.has(1)).toBe(true);
  });
});

describe("the accept's flash", () => {
  /** The flash of an accept that published v4. */
  function lines(deploy: AcceptDeploy) {
    return acceptStepLines({ id: "studio-1", version: 4, deploy });
  }

  // The version's own page shows it: the page links the version where
  // {version} stands, and no tab after the line.
  const PUBLISHED = {
    icon: "status-positive",
    text: "Published as version {version}.",
    tab: null,
    version: 4,
  };

  it("is a sentence, not steps, when there is no deployment to follow", () => {
    expect(lines({ kind: "not-asked" })).toBeNull();
    expect(lines({ kind: "unrecorded" })).toBeNull();
    expect(
      lines({ kind: "held", held: { reason: "DEPLOY_IN_PROGRESS" } }),
    ).toBeNull();
  });

  it("names the published version for a link to its page, and in Japanese", () => {
    const [published] =
      acceptStepLines(
        { id: "studio-1", version: 4, deploy: { kind: "deploying" } },
        (message, values) => formatAppMessage("ja", message, values),
      ) ?? [];
    expect(published).toEqual({
      icon: "status-positive",
      text: "バージョン {version} として公開しました。",
      tab: null,
      version: 4,
    });
  });

  it("follows the deployment on the Versions tab, once it started", () => {
    expect(lines({ kind: "starting" })).toEqual([
      PUBLISHED,
      {
        icon: "status-pending",
        text: "Waiting for the deployment to start…",
        tab: null,
      },
    ]);
    expect(lines({ kind: "deploying" })).toEqual([
      PUBLISHED,
      { icon: "status-in-progress", text: "Deploying v4…", tab: "versions" },
    ]);
    expect(lines({ kind: "late" })).toEqual([
      PUBLISHED,
      {
        icon: "status-in-progress",
        text: "The deployment of v4 is still running.",
        tab: "versions",
      },
    ]);
  });

  it("shows a failed deployment with its error", () => {
    expect(lines({ kind: "failed", error: "RuntimeError: boom" })).toEqual([
      PUBLISHED,
      {
        icon: "status-negative",
        text: "The deployment of v4 failed. RuntimeError: boom",
        tab: "versions",
      },
    ]);
    expect(lines({ kind: "failed", error: null })?.[1].text).toBe(
      "The deployment of v4 failed.",
    );
  });

  it("ends with the deployment once the version is deployed", () => {
    expect(lines({ kind: "deployed" })).toEqual([
      PUBLISHED,
      {
        icon: "status-positive",
        text: "v4 is deployed. Database queries use this version within a few minutes.",
        tab: "versions",
      },
    ]);
  });

  it("shows a running step as loading, and its end as the flash's type", () => {
    expect(acceptFlashType({ kind: "not-asked" })).toEqual({
      type: "success",
      loading: false,
    });
    expect(
      acceptFlashType({ kind: "held", held: { reason: "BREAKING_METRICS" } }),
    ).toEqual({ type: "warning", loading: false });
    expect(acceptFlashType({ kind: "starting" }).loading).toBe(true);
    expect(acceptFlashType({ kind: "deploying" }).loading).toBe(true);
    expect(acceptFlashType({ kind: "unrecorded" })).toEqual({
      type: "info",
      loading: false,
    });
    expect(acceptFlashType({ kind: "late" })).toEqual({
      type: "info",
      loading: false,
    });
    expect(acceptFlashType({ kind: "failed", error: null })).toEqual({
      type: "error",
      loading: false,
    });
    // Deployed is the last step: nothing runs after it.
    expect(acceptFlashType({ kind: "deployed" })).toEqual({
      type: "success",
      loading: false,
    });
  });
});
