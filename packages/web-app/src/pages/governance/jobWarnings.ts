// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AppTranslate } from "../../i18n/LocaleProvider";

/**
 * Localize the fixed warning sentences the rules infer, import, dry-run and
 * publish calls return. The backend sends English; each known sentence maps to a catalogue
 * message so a non-English UI never shows it raw. Anything unrecognised is
 * shown as sent rather than dropped.
 */
export function localizeJobWarning(warning: string, t: AppTranslate): string {
  const w = warning.trim();
  if (
    /^some rules could not be evaluated — the namespace has no sampled data for their target class yet\.$/i.test(
      w,
    )
  ) {
    return t(
      "Some rules could not be evaluated — the namespace has no sampled data for their target class yet.",
    );
  }
  if (
    /^some rules have no runnable definition yet — add their rule logic to validate them\.$/i.test(
      w,
    )
  ) {
    return t(
      "Some rules have no runnable definition yet — add their rule logic to validate them.",
    );
  }
  if (/^no pending rules to validate in this namespace\.$/i.test(w)) {
    return t("No pending rules to validate in this namespace.");
  }
  if (/^no rules found in the uploaded file\.?$/i.test(w)) {
    return t("No rules were found in the uploaded file.");
  }
  if (/^no text could be read from this document\./i.test(w)) {
    return t(
      "No text could be read from this document. A scanned PDF has no text layer; export it with text, or paste the text into a .txt or .md file.",
    );
  }
  const truncated =
    /^the document is ([\d,]+) characters long; only the first ([\d,]+) were read, so rules stated after that point were not imported$/.exec(
      w,
    );
  if (truncated) {
    return t(
      "The document is {length} characters long. Only the first {limit} were read, so rules stated after that point were not imported.",
      { length: truncated[1], limit: truncated[2] },
    );
  }
  const skipped =
    /^(\d+) rule\(s\) already present were skipped \(unchanged\)\.$/.exec(w);
  if (skipped) {
    return t("{n} rule(s) already present were skipped (unchanged).", {
      n: Number(skipped[1]),
    });
  }
  const repeats =
    /^(\d+) rule\(s\) repeat an existing rule and were skipped: (.*)$/.exec(w);
  if (repeats) {
    return t("{n} rule(s) repeat an existing rule and were skipped: {names}", {
      n: Number(repeats[1]),
      names: repeats[2].replace(/ repeats /g, " → "),
    });
  }
  const changed =
    /^(\d+) rule\(s\) matched an existing name but changed — added as new Pending review so you can supersede the current one\.$/.exec(
      w,
    );
  if (changed) {
    return t(
      "{n} rule(s) matched an existing name but changed — added as new Pending review so you can supersede the current one.",
      { n: Number(changed[1]) },
    );
  }
  if (
    /^no classes were found in the published ontology, so there was nothing to infer rules from\. publish an ontology with classes and properties, or import rules from a file instead\.$/i.test(
      w,
    )
  ) {
    return t(
      "No classes were found in the published ontology, so there was nothing to infer rules from. Publish an ontology with classes and properties, or import rules from a file instead.",
    );
  }
  if (
    /^no rules could be inferred from the ontology schema — its properties carry no datatype, cardinality or range information to turn into rules\. author rules directly or import them from a file instead\.$/i.test(
      w,
    )
  ) {
    return t(
      "No rules could be inferred from the ontology schema — its properties carry no datatype, cardinality or range information to turn into rules. Author rules directly or import them from a file instead.",
    );
  }
  const skippedProps =
    /^(\d+) property\/properties were skipped — the inference step could not derive a usable rule for them\.$/.exec(
      w,
    );
  if (skippedProps) {
    return t(
      "{n} property/properties were skipped — the inference step could not derive a usable rule for them.",
      { n: Number(skippedProps[1]) },
    );
  }
  const unchecked =
    /^rule (['"])(.*)\1 \(([^)]+)\): (.+) (?:is|are) not checked on query results$/.exec(
      w,
    );
  if (unchecked) {
    return t("{name}: {components} not checked on query results", {
      name: unchecked[2],
      components: unchecked[4],
    });
  }
  const notPublished =
    /^rule (['"])(.*)\1 \(([^)]+)\) was not published: (.*)$/.exec(w);
  if (notPublished) {
    return t("{name}: {reason}", {
      name: notPublished[2],
      reason: localizePublishSkipReason(notPublished[4], t),
    });
  }
  return warning;
}

/** The reason publish gives for leaving an Active rule out, in the UI language. */
function localizePublishSkipReason(reason: string, t: AppTranslate): string {
  if (/^it has no runnable definition, so it checks nothing$/.test(reason)) {
    return t("it has no runnable definition, so it checks nothing");
  }
  const pattern = /^its pattern cannot be used \((.*)\)$/.exec(reason);
  if (pattern) {
    return t("its pattern cannot be used ({detail})", {
      detail: localizeDetail(pattern[1], t),
    });
  }
  const disallowed = /^its definition is no longer allowed \((.*)\)$/.exec(
    reason,
  );
  if (disallowed) {
    return t("its definition is no longer allowed ({detail})", {
      detail: localizeDetail(disallowed[1], t),
    });
  }
  const shared =
    /^it defines the named SHACL node (\S+) differently from another Active rule$/.exec(
      reason,
    );
  if (shared) {
    return t(
      "it defines the named node {node} differently from another Active rule",
      { node: shared[1] },
    );
  }
  const noClass = /^the ontology has no class (.+)$/.exec(reason);
  if (noClass) {
    return t("the ontology has no class {classes}", { classes: noClass[1] });
  }
  const invalid = /^it is not valid SHACL \((.*)\)$/.exec(reason);
  if (invalid) {
    return t("it is not valid SHACL ({detail})", { detail: invalid[1] });
  }
  const compile = /^it could not be (compiled|loaded) \((.*)\)$/.exec(reason);
  if (compile) {
    return compile[1] === "compiled"
      ? t("it could not be compiled ({detail})", { detail: compile[2] })
      : t("it could not be loaded ({detail})", { detail: compile[2] });
  }
  if (
    /^merged with the other Active rules it is not valid SHACL/.test(reason)
  ) {
    return t(
      "merged with the other Active rules it is not valid SHACL (for example, it gives a shared named shape a different path)",
    );
  }
  return reason;
}

/**
 * The known reasons a pattern or definition is refused, in the UI language.
 * A reason not listed here is shown as sent.
 */
function localizeDetail(detail: string, t: AppTranslate): string {
  const known: Record<string, string> = {
    "backreferences are not supported": t("backreferences are not supported"),
    "lookahead and lookbehind are not supported": t(
      "lookahead and lookbehind are not supported",
    ),
    "the pattern is empty": t("the pattern is empty"),
  };
  const found = Object.hasOwn(known, detail) ? known[detail] : undefined;
  if (found !== undefined) return found;
  const long = /^the pattern is longer than (\d+) characters$/.exec(detail);
  if (long) {
    return t("the pattern is longer than {n} characters", {
      n: Number(long[1]),
    });
  }
  return detail;
}
