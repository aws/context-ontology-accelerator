# Rules

Rules are what a namespace's data must follow. Context Ontology Accelerator validates query results against the namespace's published rules, so records that violate a rule are flagged — and, optionally, withheld — instead of being served as answers.

Together, a namespace's value rules and cross-field rules are its data and business rules, powered by SHACL.

!!! tip "Full request/response schemas"
    For the complete request/response schema for every rule and review
    endpoint, see the **[API Reference](#/api-reference)** (Control Plane API
    → Rules) — it's generated directly from the API contract and always
    current.

## What is a rule?

A rule is something your data must satisfy. When a query is answered, every published rule in the namespace is evaluated against the result rows; any row that fails a rule is recorded as a **violation**. Rules let you catch bad data at answer time rather than discovering it downstream.

There are two kinds, distinguished by what they look at:

| Kind | Looks at | Example |
|------|----------|---------|
| **Value rule** | A single property on one ontology class | An amount must be zero or more; a claim must have a claim ID |
| **Cross-field rule** | A relationship across fields or rows | A resolved date must be on or after the date the case was filed |

The kind follows from what you describe: simple single-field rules become value rules, and rules that compare fields or records become cross-field rules. The API also accepts a kind when a rule is created, and rules imported from a CSV are always cross-field.

!!! note "Under the hood"
    Value rules and cross-field rules compile to SHACL (value rules to SHACL core
    shapes, cross-field rules to SHACL-AF). You only need to work with SHACL directly if you choose
    the advanced hand-authoring option described in
    [Authoring a rule by hand](#authoring-a-rule-by-hand); everywhere else the
    console works in plain language.

## Adding rules

In the web app, open your namespace → **Rules**. There are three ways to add a rule:

| Way | Console action | Use when |
|-----|----------------|----------|
| **Infer** | **Infer from ontology** | You have no rules yet and want the system to suggest a starting set from your data model |
| **Import** | **Import rules** | You already have rules in a file — a rules file, a plain-language document, or a spreadsheet (CSV) |
| **Describe** | **Add rule** → describe in plain language | You want to author one rule by writing what should be true |

Infer and Import are **asynchronous**: the console submits the job and the new rules arrive as **Pending review** when it finishes. The page shows the job's progress (running → succeeded / failed) while you wait, and surfaces a message if a run completes with partial results or an error rather than failing silently.

Things to know:

- **New manually-added rules are Active immediately.** A rule you write
  yourself via **Add rule** is Active as soon as you save it. Inferred and
  imported rules instead land as **Pending review** so you can vet them first.
- **One inference at a time per namespace.** A second Infer request while one is
  in flight returns `409` until the first finishes. Import has no such limit.
- **Nothing takes effect until you Publish.** Adding, approving or editing a
  rule changes its stored definition; it does not change what is enforced at
  query time until the namespace is published (see
  [Publishing](#publishing-rules)).
- **Rule logic must compile.** Creating, editing or importing a rule whose
  logic can't be compiled is refused with `422` and the reason, so a broken
  rule is never saved. A rule with only a description (no logic yet) is still
  accepted.
- **Repeats are skipped.** An import skips a rule that repeats one the
  namespace already has, even when it comes in another format (for example,
  the same check in a rules file and in a spreadsheet), and the import result
  names each one it skipped.
- **A deleted suggestion stays deleted.** If you delete a rule that Infer
  suggested, Infer does not suggest it again. There is no way to undo this yet.
- **Archived namespaces are read-only.** The Rules page of an archived
  namespace shows its rules but every action is unavailable, with the reason.
  Users who aren't allowed to manage rules in a namespace see an access-denied
  message instead of the rules.

### Importing rules from a document

Besides rules files and spreadsheets, **Import rules** accepts a document that
states your rules in prose, such as a data policy or a requirements document.
The import reads the document, picks out each rule it states, drafts a check
for each one, and adds them as **Pending review**. Review each rule (and its
draft check) before you approve it.

Limits:

- **File types.** Documents must be `.pdf`, `.md` or `.txt`. Rules files
  (`.ttl`) and spreadsheets (`.csv`) are imported as before. Any other type,
  such as a Word file (`.docx`), is refused with the reason.
- **Size.** Files up to 5 MB.
- **Length.** Only the first 60,000 characters are read. A longer document is
  still imported, and the result warns that rules stated after that point were
  not imported.
- **Scanned PDFs.** There is no text recognition. A scanned PDF has no text
  layer, so nothing can be read from it; the import finishes with no rules and
  says "No text could be read from this document." Export the PDF with text,
  or paste the text into a `.txt` or `.md` file.
- **Upload only.** You upload the document on the Rules page. Rules are not
  read from documents the namespace has already ingested as sources.
- **Rules without logic.** A rule the import can't turn into a check arrives
  with its description only. It checks nothing until you edit it and add its
  logic; Publish leaves it out and names it. If drafting the logic fails (for
  example, the rule model can't be invoked in your Region; see
  `bedrockRuleModelId` in
  [Deploying: Bedrock model availability](deploying.md#bedrock-model-availability)),
  the import still completes, and its result warns how many rules arrived
  without a definition. Open each one and generate or write its logic.
- **One record at a time.** Rules are checked against the values of a single
  record. A rule that follows a relationship to another record (for example,
  "the claim's policy must be active") does not run. Put the value it needs on
  the same record and write the rule against that.

## The review lifecycle

Rules move through a small set of states:

| State | Meaning |
|-------|---------|
| **Pending review** | Inferred or imported; awaiting your decision. Not enforced. |
| **Active** | Approved; included the next time you Publish. |
| **Disabled** | Rejected or turned off; not published. |

Approve a Pending rule to make it **Active**; reject it to **Disable** it. An Active rule can also be **Disabled**, which stops it applying from the next Publish while keeping it for later. A Disabled rule, including a rejected one, can be approved again. You can edit a rule's definition at any time.

If someone else changes a rule after you opened it, your save is refused and nothing is overwritten. The page says "This rule was changed by someone else since you opened it. Reload it to see the latest version." Reload the rule and make your change again. API callers get this check by sending the rule's `updatedAt` as `expectedUpdatedAt` when they update it; the API then answers `409` if the rule has changed since. Without `expectedUpdatedAt` an update applies to the stored rule as before.

## Trying a rule before you commit

Before approving, you can **validate pending rules against a sample of real data** — a dry run. This is non-destructive: nothing is published or enforced. The dry run reports, per rule:

| Result | Meaning |
|--------|---------|
| **Violation** | A record in the sample did not pass the rule. The result shows an example failing record and the reason. |
| **Conforms** | Every sampled record passed. |
| **Not evaluated** | There was nothing to test: the sample has no record of the rule's class, or the rule has no logic yet. |
| **Error** | The rule could not be run — for example, it references a class or property that isn't in the published ontology yet. |

Use a dry run to see what a rule *would* flag — and fix either the data or the rule — before you commit to it.

## Publishing rules

**Publish** compiles every Active rule into the namespace's published artifact. This is what takes effect at query time. Until you publish, changes you make to rules are not enforced. A publish replaces everything applied before it, including rules applied from an accepted ontology proposal: those have no entry on the Rules page, so no later publish brings them back, and only adding them as rules (infer, import or add) restores them.

An Active rule that would check nothing (for example, a description with no rule logic) is not published, and Publish names it. So is a rule on a class the namespace's ontology doesn't have, and so are two hand-written rules that define the same named SHACL node differently; the other rules still publish. A rule whose definition cannot be compiled is left out and named in the same way. Publish is refused, with the reason, and the rules already applied stay in force, when an Active rule exists and the namespace has no ontology, when a rule that cannot be compiled or loaded is left out and no rule is left, or when the merged result is invalid. If every Active rule is instead left out because it checks nothing, uses a pattern or definition COA no longer allows, or conflicts with another rule, Publish asks you to confirm before it removes every applied rule (see the warning below), and names each rule it left out. If someone else publishes the same namespace at the same moment, one of the two publishes is refused and asks you to publish again.

!!! warning "Publishing with nothing to apply removes every applied rule"
    Publishing when no rule would be published asks you to confirm, then removes
    every rule currently applied, so no rules are enforced. That is the case when
    no rule is Active, and also when every Active rule is left out, for example
    because each one targets a class the ontology no longer has. API callers
    confirm by sending `confirmEmpty: true`; without it such a publish is refused
    with `422` and `code: "confirm_empty_required"`, and nothing is written. That
    includes rules applied from an accepted ontology proposal. This works even
    when the namespace has no published ontology, so you can always stop the
    rules.

Two notices on the Rules page explain what is applied. If another writer changed the published rules after the Rules page last published them, for example by accepting an ontology proposal, the page says so; they stay in force until you publish from the Rules page, which replaces them with the Active rules. Rules published before the Rules page recorded its own publishes show no notice. If the page says the namespace's ontology was deleted, its published rules were removed when its last ontology was deleted. Your rules are kept; publish again once a new ontology is in place.

## How rules are enforced at query time

Once published, rules run automatically whenever the namespace answers a query, with one exception: answers from the metric engine (graph Tier 1 and structured requests) are not checked yet, and their trace says so. How a violation is handled depends on the enforcement mode:

| Mode | Behavior on a violating row |
|------|-----------------------------|
| **Informational** *(default)* | The row is still returned, and the violation is recorded on the query trace. Validation is advisory. |
| **Blocking** | Rows carrying a violation are **withheld** from the response. |

Blocking is **off by default** and opt-in — set it as a service default (`SHACL_BLOCKING`) or per request (`shaclBlocking`). A request may turn blocking on, but may not turn it off below the service default.

### Which rules the trace names

The rule-check step of a query's trace names each rule it applied (`rulesApplied`, with the total in `rulesAppliedCount`, in the step's detail; each violation group and warning also carries the rule's name as `rule`), by the name shown on the Rules page, and whether the rule passed, was violated, or could not be checked on this result. A violation is listed under its rule's name rather than as "cross-field rule". The same applies to answers from databases and from documents, and to the rule-check steps of a Deep Reasoning answer.

- **Passed** — the rule ran on this result and nothing broke it.
- **Violated** — the rule flagged at least one row or instance.
- **Not checked** — a column the rule reads was not part of a database result, so it could not run. A rule made of several checks counts as checked when any of them could run.

Only the rule's name is shown, never a value from the data. Up to 50 rules are listed, with the total beside them. Rules published before this was recorded appear by count only until you publish again from the Rules page.

### When validation can't run

Validation can be skipped — for example on a very large result set (a capacity limit), if the request runs out of time before the check can start (reason `deadline_exhausted`), if the columns a rule checks come back with no values while a rule could fail on a missing value (reason `values_not_checked`), if the validator times out (it has a 3-second budget by default, `SHACL_TIMEOUT_S`) or errors, or if the published rules can't be read. The capacity limit is a work estimate sized to fit inside that budget: rows (or instances, for answers from documents) times the checks that run on each, where one cross-field rule counts as much as 135 value constraints. With the default (`SHACL_MAX_VALIDATION_WORK`, 40,000) one cross-field rule is checked on up to 296 rows, and 8 value constraints on up to 5,000 rows. Behavior in that case depends on the mode and on the `shacl_block_on_skip` policy:

- **Informational mode** — rows are always returned; the skip reason is recorded on the trace.
- **Blocking mode, `shacl_block_on_skip` on (default)** — if validation could not verify the rows (the validator errored, timed out or was overloaded, the request ran out of time, the checked columns had no values to check, the rules could not be read, the result was over the row or work cap, the Deep Reasoning row check is switched off, or the answer came from the metric engine, whose answers are not validated yet), the result batch is **withheld** and a warning is surfaced on the trace. "Couldn't verify" is treated as "don't serve," so blocking mode never silently stops enforcing.
- **Blocking mode, `shacl_block_on_skip` off** — rows are returned even when validation was skipped (availability over strict enforcement).

Benign skips — there were no applicable rules, or nothing to evaluate — always pass rows through, because there is nothing to block against.

## Authoring a rule by hand

Most rules are best written by describing them in plain language. For advanced cases where you want full control, the rule editor offers an **Edit the rule (SHACL)** tab: write the rule logic by hand in SHACL (Turtle). This is the one place the console works in SHACL directly — the hand-authored definition is validated and merged into the published artifact. Use it only when describing the rule isn't expressive enough.

A hand-written rule may use SHACL Core shapes and constraints, SPARQL constraints (`sh:sparql` with `sh:select` or `sh:ask`), and inference rules (`sh:SPARQLRule` with `sh:construct`, and `sh:TripleRule`). Rule queries may read only the namespace's own data: `SERVICE`, `FROM`/`FROM NAMED`, updates and non-standard functions are refused, as are SPARQL-based targets (`sh:target`), custom constraint components and SPARQL functions. Patterns (`sh:pattern` and `REGEX`) run in a linear-time regex engine, so they cannot slow validation down; backreferences and lookahead/lookbehind are not supported and are refused with that reason.

The regex engine (RE2) matches a few things differently from the XSD regex dialect SHACL describes:

- `\d` matches only the ASCII digits 0-9, not other Unicode digits. Use an explicit class such as `\p{Nd}` if you need them.
- `$` matches only at the very end of the value, not before a trailing newline, unless the `m` flag is set.
- Only the flags `i`, `m` and `s` are accepted.
- In `REPLACE`, a `$` in the replacement text must be followed by a group number (`$1`). A pattern built at query time (for example with `CONCAT`) is not checked when the rule is saved; if RE2 cannot run it, that rule is reported as not checked and the run is marked partial.

A few limits keep every rule cheap to run. Each embedded query may be at most 16 KB and 400 lines, with at most 32 triple patterns. Every pattern in a query must share a variable with the rest (directly or through `$this`), so a query cannot join two unrelated sets of data. As SHACL requires, rule queries may not use `MINUS` or `VALUES`, may not rebind `$this`, `$value` or `$PATH` with `AS`, and a nested `SELECT` must select `$this`. `$PATH` may only be used in a query on a shape that has a `sh:path`, and `sh:pattern` and `sh:flags` must be plain strings.

On query results, a value rule's property shape is checked when it uses at least one of `sh:minCount`, `sh:datatype`, `sh:minInclusive`, `sh:maxInclusive`, `sh:minExclusive`, `sh:maxExclusive`, `sh:minLength`, `sh:maxLength`, `sh:pattern`, `sh:hasValue`, `sh:in` or `sh:sparql`; cross-field rules are checked when the published set has at least one `sh:sparql` or `sh:rule`. Publish names every rule component that is not checked on query results (for example `sh:nodeKind` or `sh:class` on their own), and a rule with nothing checked is not counted as published.

## See also

- [Ontologies](ontologies.md) — rules validate the classes and properties defined by your namespace's ontology.
- [Serve](serve.md) — how queries are answered and where rules run in the answer path.
- [Workflow Agents](workflow-agents/guide.md) — manage and publish rules from an MCP client.
