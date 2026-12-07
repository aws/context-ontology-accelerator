// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Citation tags in an answer: `[^doc:n]`, `[^sql:n]` and `[^sub:n]`.
 *
 * Serve writes these tags into `synthesizedAnswer` and lists what each points at
 * in `supportingContent` (the nth passage is `doc:n`), `sqlSources` (`sql:n`) and
 * `subAnswers` (`sub:n` is step `sqn`). The remark plugin below replaces each tag
 * with a `<sup data-cite="kind:n">` element that the chat bubble renders as a
 * numbered marker; a tag that names no source the response carries is removed,
 * except in a restored answer, which keeps no document passages and may have
 * dropped other sources: there the tag keeps a marker that says so.
 * Tags inside code are left alone, because remark keeps code out of text nodes.
 */
import type {
  SqlSourceView,
  SubAnswerView,
  SupportingContentItem,
} from "@app-types/playground";

export type CitationKind = "doc" | "sql" | "sub";

export interface CitationSources {
  readonly supportingContent?: readonly SupportingContentItem[];
  readonly sqlSources?: readonly SqlSourceView[];
  readonly subAnswers?: readonly SubAnswerView[];
  /**
   * True for an answer restored from session history, which keeps no document
   * passages and may have dropped other sources to fit its size limit: a tag
   * whose source is missing still gets a marker, marked unavailable.
   */
  readonly restored?: boolean;
}

/** What a resolved tag points at, as plain text for the marker's popover. */
export interface ResolvedCitation {
  readonly kind: CitationKind;
  /** 1-based position among the answer's distinct cited sources. */
  readonly number: number;
  /** Document name, step question or query id. */
  readonly title: string;
  /** Passage text, step answer or query text; may be empty. */
  readonly body: string;
  /** The step's 1-based index, for a `sub` citation. */
  readonly step?: number;
  /** The source is not kept in a restored chat; title and body are empty. */
  readonly unavailable?: boolean;
}

const TAG_RE = /\[\^(doc|sql|sub):(\d+)\]/g;

/** The source a `kind:n` tag names in this response, or undefined when it names nothing. */
export function resolveCitation(
  kind: string,
  n: number,
  sources: CitationSources,
): Omit<ResolvedCitation, "number"> | undefined {
  if (!Number.isInteger(n) || n < 1) return undefined;
  if (kind === "doc") {
    const item = sources.supportingContent?.[n - 1];
    if (!item) return undefined;
    const title =
      item.sourceDocumentName ?? item.sourceDoc ?? item.label ?? `doc:${n}`;
    return { kind, title: String(title), body: String(item.text ?? "") };
  }
  if (kind === "sql") {
    const source = sources.sqlSources?.find((s) => s.id === `sql:${n}`);
    if (!source) return undefined;
    return { kind, title: source.id, body: source.query ?? "" };
  }
  if (kind !== "sub") return undefined;
  const sub = sources.subAnswers?.find((s) => s.id === `sq${n}`);
  if (!sub) return undefined;
  // A step's own answer carries its own tags, which mean nothing in the popover.
  return {
    kind,
    title: sub.question,
    body: stripCitationTags(sub.answer ?? ""),
    step: n,
  };
}

interface MdNode {
  type: string;
  value?: string;
  children?: MdNode[];
  data?: { hName?: string; hProperties?: Record<string, string> };
}

/**
 * A remark plugin that turns every citation tag in a text node into a
 * `<sup data-cite="kind:n" data-number="m">` element, numbering the distinct
 * sources in order of first use, and drops tags that name no source.
 * `onResolve` receives each resolved source once, keyed by `kind:n`.
 */
export function remarkCitations(
  sources: CitationSources,
  onResolve: (key: string, citation: ResolvedCitation) => void,
) {
  return () => (tree: MdNode) => {
    const numbers = new Map<string, number>();
    const visit = (node: MdNode): void => {
      if (!node.children) return;
      const next: MdNode[] = [];
      for (const child of node.children) {
        if (
          child.type !== "text" ||
          !child.value ||
          !child.value.includes("[^")
        ) {
          visit(child);
          next.push(child);
          continue;
        }
        let last = 0;
        for (const match of child.value.matchAll(TAG_RE)) {
          const start = match.index ?? 0;
          if (start > last)
            next.push({ type: "text", value: child.value.slice(last, start) });
          last = start + match[0].length;
          const key = `${match[1]}:${match[2]}`;
          const n = Number(match[2]);
          const resolved =
            resolveCitation(match[1], n, sources) ??
            (sources.restored && n >= 1 && isCitationKind(match[1])
              ? { kind: match[1], title: "", body: "", unavailable: true }
              : undefined);
          if (!resolved) continue; // a tag naming nothing is dropped
          let number = numbers.get(key);
          if (number === undefined) {
            number = numbers.size + 1;
            numbers.set(key, number);
            onResolve(key, { ...resolved, number });
          }
          next.push({
            type: "citation",
            data: { hName: "sup", hProperties: { dataCite: key } },
            children: [{ type: "text", value: String(number) }],
          });
        }
        if (last < child.value.length)
          next.push({ type: "text", value: child.value.slice(last) });
      }
      node.children = next;
    };
    visit(tree);
  };
}

function isCitationKind(value: string): value is CitationKind {
  return value === "doc" || value === "sql" || value === "sub";
}

/** The answer with every citation tag removed, for copying as plain text. */
export function stripCitationTags(text: string): string {
  return text.replace(/ ?\[\^(?:doc|sql|sub):\d+\]/g, "");
}
