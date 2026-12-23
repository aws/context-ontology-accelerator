# Ontologies

Ontologies are formal knowledge models that describe the concepts, relationships, and rules in your data domain. Context Ontology Accelerator uses ontologies to understand your data semantics — enabling accurate natural language to SQL translation and knowledge graph traversal.

!!! tip "Full request/response schemas"
    For the complete request/response schema for every ontology and induction
    endpoint, see the **[API Reference](#/api-reference)** (Control Plane API
    → Ontology graph + catalog, Ontology induction) — it's generated directly
    from the API contract and always current.

## What is an Ontology?

An ontology defines:

- **Classes**: concepts in your domain (e.g. `Customer`, `Order`, `Product`)
- **Properties**: attributes of classes (e.g. `Customer.email`, `Order.total_amount`)
- **Relationships**: how classes connect (e.g. `Customer places Order`, `Order contains Product`)
- **Constraints**: rules and cardinality (e.g. "every Order must have exactly one Customer")

Context Ontology Accelerator stores ontologies in OWL/Turtle format and materializes them in the Neptune knowledge graph.

## Creating Ontologies

### Automatic Induction

Context Ontology Accelerator can induce an ontology from your approved data
sources. The console offers two induction strategies, one per kind of source:

| Strategy | Console label | Induces from | Output |
|----------|---------------|--------------|--------|
| `table_to_ontology` *(default)* | **Table to Ontology** | Connected database sources: table and column names, keys and the approved catalog metadata | OWL classes and properties **plus R2RML mappings**, so the classes are SQL-queryable |
| `unstructured_lexical_graph` | **Unstructured (Lexical Graph)** | [Document sources](sources.md#document-sources): the lexical knowledge graph built when the documents were ingested | OWL classes, properties and SKOS concepts, with **no R2RML mappings** |

To run an induction in the web app:

1. Navigate to your namespace → **Ontology** → **Induction**
2. Click **Start induction**
3. Choose a **Strategy**. The data source list then shows only sources of the
   matching kind: database sources for **Table to Ontology**, document sources
   for **Unstructured (Lexical Graph)**
4. Select the data sources and, optionally, the grounding ontologies (see
   [Grounding](#grounding) below)
5. Review and refine the generated proposal, then accept it: it is published as
   the namespace's next ontology version and, by default, deployed (see
   "Ontology versions" below)

Both strategies use Amazon Bedrock (Claude) to describe the induced classes
and to verify grounding matches.

#### Unstructured induction (documents)

`unstructured_lexical_graph` turns the knowledge COA extracts from your
documents into a formal ontology. When a document source is ingested (see
[Document Processing Pipeline](sources.md#document-processing-pipeline)), COA
builds a knowledge graph of the entities, facts and topics found in the text.
Unstructured induction generalizes that graph:

| From your documents | Becomes |
|---------------------|---------|
| Recurring entity types (e.g. `Aircraft`, `Engine`) | Classes, each with a generated description. Near-duplicate types are merged, and closely related ones are linked |
| Relationships between entities | Object properties between those classes |
| Attribute values of entities | Datatype properties (typically few) |
| Topics | SKOS concepts |

Things to know:

- **Ingest first.** Induction works from the processed documents, so wait
  until the document source has finished processing. A run with too little
  extracted content completes with an empty or sparse proposal; reject it and
  re-run later. To influence which entity types are extracted, use
  [`extractionConfig`](sources.md#configuring-document-extraction) when you
  create the source — or, once an ontology is already registered in this
  namespace, point a new source's extraction at it directly (see
  [Ontology-guided extraction: `ontologyGuide`](sources.md#ontology-guided-extraction-ontologyguide)).
- **Scope is the namespace.** The run covers all document content in the
  namespace, not only the sources you select.
- **Grounding works the same way** as for structured induction (see
  [Grounding](#grounding)).
- **Not SQL-queryable.** The induced classes have no table behind them, so
  they are [unmapped](#mapped-classes-and-tier-2-answerability) and serve
  Tier-3 knowledge retrieval rather than NL→SQL/SPARQL. Which Tier-3 paths
  use the ontology is described in
  [Which Tier-3 path consults the published ontology?](serve.md#which-tier-3-path-consults-the-published-ontology).
- **Flat class model.** Induced classes are not arranged into a hierarchy;
  parent classes come only from grounding against a loaded ontology.
- **One run at a time.** A pending unstructured proposal does not block a
  structured induction, and vice versa, but only one induction can run in a
  namespace at a time; a second request returns `409` until the first
  finishes.

Review, edit and accept the proposal the same way as a structured one.

#### Grounding

During induction, Context Ontology Accelerator can **ground** new classes against existing ontologies — aligning them to concepts in a loaded foundational ontology (e.g. FIBO) or to your namespace's previously accepted induced ontologies. Grounding emits `rdfs:subClassOf` / `skos:*Match` links so related concepts converge instead of proliferating as duplicates.

The **`groundingMode`** parameter controls how aggressively this runs:

| Mode | Behavior |
|------|----------|
| `NONE` | Grounding is disabled — every class is treated as novel. |
| `STANDARD` | No LLM. A unique exact-name match is grounded as `exact`; several exact-name matches are told apart by embedding score (`high_confidence`, or novel on a tie). With no exact-name match, the best embedding-recall candidate is classified by its similarity score: `exact` at 0.95 or above, `high_confidence` at `confidenceThreshold` (default 0.80) or above, `ambiguous` at 0.50 or above, otherwise novel; a score from a recall whose candidates scored almost alike is capped at `ambiguous`. Fast and deterministic, but there is no domain check, so a same-name-different-meaning concept can be grounded. |
| `ENHANCED` *(default)* | Always defers to the LLM reranker to verify domain alignment before grounding — catches semantic matches that names miss, and rejects same-name-different-meaning false matches (e.g. Dublin Core "Policy" ≠ insurance "policy"). |

`ENHANCED` is the default and the right choice for most cases. Use `STANDARD` when you want speed and no LLM cost and can review the embedding-score matches yourself, or `NONE` to keep an induced ontology fully independent.

Grounding targets are the ontologies you list in `groundingOntologyIds` (foundational, uploaded or previously accepted induced ontologies); with none listed, every class is treated as novel. The console pre-selects the namespace's accepted induced ontologies so new runs stay consistent with earlier ones. When calling the API, include them yourself.

In `ENHANCED` mode the LLM reranker returns a small JSON verdict per class or table. Reasoning models spend part of their output budget on internal thinking before that JSON, so on a very long or complex source the answer can be truncated. When that happens the induction job **fails with a clear error** (rather than silently marking everything novel) and the error tells you to raise **`rerankMaxTokens`**. This optional `StartInduction` parameter caps the reranker's output-token budget; it defaults to `1000` (ample for the short verdict on all current models) and accepts `1`–`8192`. You only need to set it in the rare case that error names it — raise it (e.g. to `2000`) and re-run. It has no effect in `STANDARD` or `NONE` mode, which don't call the LLM.

#### Namespace language

Induction writes the text it generates, such as class descriptions,
foreign-key notes and default proposal titles, in the
[namespace language](namespaces.md#namespace-language). Table names, column
names and source-authored metadata are kept as-is.

- **Strategies:** both `table_to_ontology` and `unstructured_lexical_graph`
  work in every namespace language. For document sources, the lexical graph is
  already extracted in the namespace language (see
  [Language of Extracted Content](sources.md#language-of-extracted-content)).
- **`rigor_ontology`:** still accepted by the API for compatibility but not
  offered in the console, and it works only in English namespaces. In other
  namespaces **StartInduction** rejects it with `400`; use `table_to_ontology`.
- **RDF language tags:** in a Japanese (`ja`), Korean (`ko`) or Chinese
  (exactly `zh`) namespace, a generated literal written only in that
  language's scripts carries the namespace tag, e.g. `"制御盤"@ja`. Catalog
  descriptions, synonyms, glossary terms and tags are tagged only when COA
  generated them, and a foreign-key note joined to a column's description only
  when COA generated that description too. A literal that mixes in Latin
  letters, such as `PLC制御盤`, stays untagged, as does every literal in a
  namespace of another language. English namespaces produce the same untagged
  output as before.

#### Overriding grounding choices

A pending proposal shows each class's grounding candidates in its **Grounding**
tab. Select a candidate to replace the automatic choice, or choose **Mark novel
(no grounding)** to keep the class independent. The selection is staged until
you choose **Save changes**, in the notice about unsaved edits or under
**Actions** in the page header.

The API exposes the same workflow through **UpdateProposal**. The modeled
**GetProposal** output names the out-of-band match URL `matchesUrl`, while the
current raw REST JSON still emits `matches_url`. Fetch that presigned URL to
read the grounding candidates. Its JSON uses a `matches` envelope and raw
artifact field names.

```json
{
  "matches": [
    {
      "source_table_identity": "DS#sales::warehouse.public.orders",
      "source_table": "orders",
      "candidates": [
        { "entity_uri": "https://schema.org/Order" }
      ]
    }
  ]
}
```

These nested fields are part of the match artifact, not `ProposalMetadata`.
Use `source_table_identity` as the `groundingOverrides` or `novelTables` key
when it is present. Fall back to `source_table` only when that table name is
unique in the proposal. Use the selected `candidates[].entity_uri` as the
grounding override value. An ambiguous bare table name returns `409 Conflict`
and saves nothing.

```json
{
  "proposalId": "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e",
  "groundingOverrides": {
    "DS#sales::warehouse.public.orders": "https://schema.org/Order"
  },
  "novelTables": ["DS#sales::warehouse.public.customers"]
}
```

To keep a table novel, list it in `novelTables`. `groundingOverrides` values
must be class URIs: a `null` value, which earlier releases accepted as "mark
novel", now returns `422 Unprocessable Entity` and saves nothing. Clients that
sent `"groundingOverrides": {"orders": null}` should send
`"novelTables": ["orders"]` instead, using the same key. A key cannot appear in
both fields.

Grounding choices rebuild the generated ontology and mappings. Save them in a
separate request from `ontologyTurtle` or `r2rmlTurtle` edits; the service
rejects a mixed request and saves neither change.

For **unstructured proposals**, the match artifact has no
`source_table_identity`; use the class label in `source_table` as the key.

#### Bridging documents to tables

An ontology induced from both database sources and document sources holds two
separate halves: table classes (one per mapped table, one property per column)
and document classes (concepts found in your documents). Often the business
meaning of a table or column, such as what a coded value stands for or which
of two similar columns to use, is written only in the documents. The
**document-to-table bridge** links the two halves and copies that meaning onto
the tables and columns, where natural-language-to-SQL answering reads it.

The bridge is **off unless you ask for it**. Nothing runs at query time and no
existing induction changes behavior.

**Before you start**, you need:

- an accepted ontology induced from your database sources (with its mappings),
  and
- document induction (`unstructured_lexical_graph`) accepted into **that same
  ontology** (the same `ontologyUriPrefix`), so the ontology holds document
  classes. Document passages are read from the namespace's document index.

**Running it.** In the console, open the namespace's **Ontology** page, choose
**Start induction**, and pick the **Bridge documents to tables** strategy; it
needs no source selection. Through the API, call **StartInduction** with
`strategy: "bridge_to_tables"`. `ontologyUriPrefix` names the accepted ontology
to bridge (the console uses the namespace's induced ontology), and
`datasourceIds` is ignored (send `[]`). The bridge writes nothing itself: it
creates a **pending proposal** with the tables it changes, which you review and
accept like any other proposal (in the console it opens when the run finishes).
Nothing reaches the ontology until you accept it.

```json
POST /namespaces/{namespaceId}/induce
{
  "datasourceIds": [],
  "ontologyUriPrefix": "https://ontology.example.com/sales#",
  "strategy": "bridge_to_tables"
}
```

The call returns a `jobId`. It returns `404` if the namespace has no ontology
with that ID or has not deployed any version of it yet (an accept with
**Deploy immediately** cleared only publishes), `400` if `bridgeOptions` is set
on another strategy, and `409` if another induction is running in the
namespace or a proposal accept is in
progress when the call is made. The job holds the namespace's induction lock,
so no other induction starts while it runs. A proposal accepted in the
namespace while the job runs is not reflected in the bridge's proposal: run the
bridge again afterwards. The bridge plans on the newest published version, the
one an accept of its proposal builds on (see [Ontology versions](#ontology-versions)),
even while an older version is deployed.

**What the proposal changes**, for each table and column that the documents
support:

| Change | Meaning |
|---------|---------|
| `skos:closeMatch` / `skos:relatedMatch` | A link from the table or column class to the document class it matches (close) or is related to. |
| `skos:definition` | The definition written from the document evidence, in the namespace language. |
| `rdfs:comment` (description) | If the current description says nothing beyond the name, data type and storage constraints (for example "The order_status column" or "varchar(20); not null"), or the LLM judges it a load or provenance stamp, it is **replaced** by the definition. Otherwise the definition is **appended** after the existing text. |

The proposal holds each changed table whole (the class, its columns and
relationships, and its mapping), so accepting it works exactly like accepting a
table induction: it publishes the next ontology version, with the descriptions
replaced and the earlier text kept as history on the class or property
(`superseded` on `GET /graph/class`). Deploying that version, right away unless
you clear **Deploy immediately**, rebuilds the search entries so the new
definitions reach query answering, and refreshes the virtual knowledge graph.
Running the bridge again starts from the description as it was before the first
bridge run, so definitions do not pile up.

A later accept of a table induction for the same tables replaces their
descriptions again, including the bridge's definitions: run the bridge again
after it. To go back, roll back to the version before it (open that version on
**Ontology › Induction › Versions** and choose **Roll back to v*N***), restore a
description from its history, or re-accept the earlier table proposal (the bridge's links stay, as relationships
do on any re-accept).

The definitions are written by an LLM from your documents. Text in a document
can therefore end up in the descriptions that guide SQL generation for
everyone in the namespace. Document text is passed to the LLM as data, marked
off from the instructions, and the LLM is told never to follow instructions
found in it or copy SQL into a definition. Still, only bridge documents you
trust, and review the proposal before accepting it. The report lists, in
`replacedByModelSubjects`, the descriptions the LLM alone judged to be
placeholders; those are the ones to check, since a description the word-based
check keeps is never replaced on the LLM's say-so without showing up there.

**Dry run.** With `bridgeOptions.dryRun: true` the bridge does all the reading
and LLM work and reports what it would change, but creates no proposal.

**Options** (`bridgeOptions`, all optional):

| Option | Default | Range | What it does |
|--------|---------|-------|--------------|
| `dryRun` | `false` | | Report only, create no proposal. |
| `maxTables` | 60 | 1–200 | Most tables considered (the first in name order). When a namespace has more mapped tables, `bridgeReport.notes` says how many were left out. |
| `concurrency` | 6 | 1–16 | Tables processed in parallel. |

An unknown option is rejected rather than ignored.

**Cost and time.** All cost is paid once, when the bridge runs. For a run over
*T* tables, of which *E* have document evidence, with *c*ᵢ columns in table *i*
(at most 120 count):

- definition LLM calls: the sum over the *E* tables of ⌈*c*ᵢ / 25⌉, plus a few
  more when an answer comes back cut off and its columns are split;
- grounding: one alignment per document class, for at most 150 document
  classes (each may make one LLM rerank call);
- embeddings: one batch over the *T* tables, their columns and the document
  classes; deploying the version its accept publishes then re-embeds the
  ontology, as every deployment does;
- passage search: at most two searches per table.

Tables without document evidence cost no LLM call. Time is roughly the
definition calls times the time of one call, divided by `concurrency`. Lower
`maxTables` to make a run cheaper, and raise `concurrency` to make it faster.
Afterwards, query answering makes no extra calls; it reads the longer
descriptions as part of the context it already uses.

**Following the job.** Poll **GetInductionJob** with the returned `jobId`. A
bridge job goes `pending` → `running` → `completed` or `failed`, its source
type is `BRIDGE`, and while it runs `progress` names the current step. A
completed job carries a `bridgeReport` with the `proposalId` to review and
accept, and what was found: table and column definition counts, links,
`replacedBoilerplate` (split into `replacedByRule` and `replacedByModel`), LLM
calls and failures, the tables with no document evidence, and notes such as a
missing passage index. The job fails, proposing nothing, when the ontology has
no document classes yet, when every definition call fails, when the LLM returns
an error that every call would hit (for example the model is not enabled), when
several definition calls in a row fail, or when the run uses most of the
induction lock's timeout (default one hour). As with the rest
of the induction job response, the raw REST JSON currently uses snake_case
field names (`bridge_report`, `tables_considered`, `source_type`).

### Manual Upload

Upload an existing ontology file:

1. Navigate to your namespace → **Ontology** → **Induction**, then use the ontology upload on that page
2. Select your file (formats: Turtle `.ttl`, RDF/XML `.xml`, OWL/XML, JSON-LD)
3. The ontology is ingested into the knowledge graph

A JSON-LD file must carry its `@context` inline, as an object. A `@context`
given by reference (a URL with any scheme, such as `https://` or `file://`, or
a file path) and any `@import` are not loaded, and the file is refused as a
parse error. This also applies to a foundational ontology whose source serves
JSON-LD.

To have a class answered by a graph source, see the graph-backed classes in
[Mapped classes and Tier-2 answerability](#mapped-classes-and-tier-2-answerability).

### Via the API

Ontologies are managed under `/namespaces/{namespaceId}/ontologies`. To
import a Turtle, RDF/XML or JSON-LD file, get a pre-signed URL with
**GetOntologyUploadUrl**, upload the file to it, then call
**IngestOntologyFromS3** (the direct **UploadOntology** path answers `501`).
To induce one, call **StartInduction** (with optional `groundingOntologyIds` /
`groundingMode`, defaulting to `ENHANCED`). See the
[API Reference](#/api-reference) for the full request/response schemas.
StartInduction, IngestOntologyFromS3, and LoadFoundationalOntology are
retry-safe with an optional `clientToken` — see
[Retrying Creates Safely](namespaces.md#retrying-creates-safely).

### Listing proposals

`GET /namespaces/{namespaceId}/proposals` (**ListProposals**) returns a page
object, not a bare array:

```json
{
  "proposals": [{ "proposal_id": "…", "status": "pending", "…": "…" }],
  "nextToken": "eyJ…"
}
```

The proposals carry the stored keys in snake_case (for example `proposal_id`),
not the camelCase names in the API Reference example.

Pass the returned `nextToken` back to get the next page, and keep going until a
response has no `nextToken`. A client that reads only the first page can miss an
open proposal, and starting an induction while a proposal from the same kind of
source is still open fails with `409`.

The `status` and `source_type` filters accept only the values defined in the
API Reference (`ProposalStatus` and `InductionSourceType`); any other value
returns `400` with a message listing the allowed values. An empty value means no
filter. The same check applies to the induction-job `status` filter, the
`ontology_type` filter on the ontology routes and the `kind` filter on the graph
routes.

### Saving large proposal edits

The console uses this workflow automatically when a user saves edited proposal
Turtle. Direct API clients can use the same workflow so large `ontologyTurtle`
or `r2rmlTurtle` revisions do not have to fit in the API proxy's 6 MB request
payload.

1. Call **GetProposalUploadUrls** for the pending proposal. Its camelCase
   response contains a `revisionId` plus separate `ontologyPutUrl` and
   `r2rmlPutUrl` targets.
2. Upload each changed Turtle artifact directly to its URL with an HTTP `PUT`,
   `Content-Type: text/turtle`, and `If-None-Match: *`. The precondition is a
   required signed S3 header. The URL carries its own authorization, so do not
   send the control-plane authorization header to S3.
3. After every requested PUT succeeds, call **UpdateProposal** with the same
   `revisionId` as `uploadRevisionId`. Set `ontologyUploaded`, `r2rmlUploaded`,
   or both to `true` to match the artifacts you uploaded.

A shortened ontology-only request follows.

```text
POST /namespaces/<namespaceId>/proposals/<proposalId>/upload-url
{}

200 OK
{
  "revisionId": "d3bc58e9-52a4-43cf-b8b2-44a2f05b43f8",
  "ontologyPutUrl": "https://<signed-s3-url>",
  "r2rmlPutUrl": "https://<signed-s3-url>"
}

PUT <ontologyPutUrl>
Content-Type: text/turtle
If-None-Match: *

<revised ontology Turtle>

POST /namespaces/<namespaceId>/proposals/update
{
  "proposalId": "<proposalId>",
  "ontologyUploaded": true,
  "uploadRevisionId": "d3bc58e9-52a4-43cf-b8b2-44a2f05b43f8"
}
```

Each artifact URL permits one successful object creation. If a PUT returns 409
or 412, or its network outcome is ambiguous, request a fresh revision and
re-upload every changed artifact. Do not reuse the earlier URLs or continue to
**UpdateProposal** with an uncertain write outcome.

**UpdateProposal** reads and validates the created bytes before it points the
proposal at that revision. A missing or invalid artifact leaves the proposal's
current revision unchanged. Keep grounding-choice changes in a separate
**UpdateProposal** request.

### R2RML table names must be SQL identifiers

`rr:tableName` values must be a plain SQL identifier (`orders`) or a
double-quoted one (`"Orders"`), optionally schema-qualified with `.`
(`sales."Orders"`). Inside a double-quoted name, write an embedded quote twice
(`"we""ird"`).

Any other value — one containing `;`, spaces, a comment marker, unbalanced
quotes, or a trailing newline — returns `422` listing the rejected names, and
nothing is saved:

```
422 Invalid R2RML: rr:tableName must be a SQL identifier path
    (e.g. "schema"."table"); rejected ['x; CREATE ALIAS …']
```

This applies to both inline `r2rmlTurtle` and `r2rmlUploaded` revisions. The
reason the rule is this strict: these literals are written into the SQL schema
the virtual knowledge graph container loads at startup, where a value the SQL
parser reads as more than one identifier would be executable SQL rather than a
table name.

!!! note "A proposal saved before this check fails at accept"
    The `422` guards the edit path only. A pending proposal whose R2RML was
    stored before this validation existed, and whose `rr:tableName` is not a
    valid identifier path, is not published: its accept fails
    (`accept_failed`) before any version is written, with an error that names
    the offending literals, and opening it in the Ontology designer is refused
    too. Edit the mapping to a valid identifier path, save it with
    **UpdateProposal**, then accept. Such a name in an ontology version
    published before this check is not carried into the next version: the
    accept leaves out its table mapping (see below).

A logical table must name a table (`rr:tableName`); an `rr:sqlQuery` view is
refused because the virtual knowledge graph container must not run SQL supplied
by a mapping. (Ontop no longer connects to its H2 database as an administrator;
it connects as the non-admin, read-only `VKG_ONTOP` user, so the read-only
connection is a second layer of protection, not the reason the view is refused.)
**UpdateProposal** and **AcceptProposal** both return `422` for a mapping that
declares one.

A view, or an `rr:tableName` that is not a valid identifier path, already in the
mapping of an ontology version is left out of the next version: the accept that
merges a proposal onto that mapping drops the table mappings that read the view
or name the table, and the joins into them. An Ontology designer draft is built
the same way. The rest of the ontology still publishes, and deploying the new
version serves its mappings without them. A view in the namespace's VKG mappings
from before it had versions is left out of its first version as well, but a
table name that is not a valid identifier path stays in that first version,
which a deployment therefore refuses (see below); the accept that publishes the
next version leaves it out. The ontology engine logs each drop as an error that
names the dropped maps and the mapping they came from (`latest/` instead of a
version for the mappings from before versions):

```
publish: dropped 1 map(s) that read an rr:sqlQuery view from the v3 mapping of sales: [...]
publish: dropped 1 map(s) whose rr:tableName is not a SQL identifier path from the v3 mapping of sales: [...]
```

When structured queries stop answering a class after an accept that reported no
error, look for these lines.

Deploying, rolling back to or redeploying a version that still holds a view, or
an `rr:tableName` that is not a valid identifier path, is refused with
`409 Conflict`, and nothing served changes. So is a version whose H2 schema
(`vkg/schema.sql`) holds a statement the schema generator does not write: a
namespace's first version takes the schema from its VKG files as they were, and
a generator from before these checks could write SQL from such a name into it,
even where the mapping no longer holds the name. The VKG container also checks
the mapping it loads each time it starts: a container whose mapping fails the
check starts degraded instead of serving it (see `DEGRADED` in
[VKG Health Monitoring](namespaces.md#vkg-health-monitoring)). A deployment
never writes such a mapping, so a failure there points at VKG files written
before these checks existed, or uploaded by hand; deploying a version replaces
them.

## Ontology Lifecycle

| Action | Description |
|--------|-------------|
| **Induce** | Auto-generate from database source schemas or from the document lexical graph |
| **Upload** | Import a Turtle, RDF/XML or JSON-LD file: get a pre-signed URL with **GetOntologyUploadUrl**, upload the file, then call **IngestOntologyFromS3** |
| **Fetch** | Re-fetch an already registered ontology from its source URL (**FetchOntology**; `404` if it isn't registered) |
| **Change** | An accepted ontology is not edited in place. It changes only through a proposal in review, which you accept as it is or edit in the Ontology designer first: the designer's draft holds the whole newest version with the proposal merged onto it. With no proposal in review there is nothing to edit (see "From one version to the next" below). For an uploaded or fetched ontology, delete it and import the corrected file |
| **Validate** | Run consistency + quality checks on a proposal before accepting, including datatype checks (see "Validating and repairing datatype issues" below) |
| **Accept** | Publish a proposal as the namespace's next ontology version, deployed right away by default (see "Ontology versions" below) |
| **Deploy / Roll back** | Serve a published version, newer or older, from **Ontology › Induction › Versions** |
| **Delete** | Remove an ontology's graph triples, vector embeddings, and registry entry from the namespace (see "Deleting ontologies" below) |

### What creates a version

A version is published only when a proposal is accepted, and the namespace
serves it once it is deployed (see "Ontology versions" below). How the accept
builds the version depends on the proposal:

- A proposal that was never opened in the Ontology designer is merged onto the
  newest published version (see "Curating an ontology: re-induce and
  re-accept" below).
- A proposal open in the designer is published as its draft, exactly as the
  designer shows it (see "Accepting" below). The draft must be built on the
  newest version; when a newer one was published, update the draft to the
  latest version first (see "Updating to the latest version" below).

The one exception is a namespace that had an induced ontology before it had
versions. The first time one of its proposals is accepted or opened in the
designer, the ontology it serves is captured as v1, whose **Version source**
reads **Existing ontology**, and v1 becomes the active version without a
deployment. An accept then publishes v2 on top of it. Until then the namespace
has no version, and the Versions tab says that it serves an ontology accepted
before versions (see "The Versions tab" below).

Nothing else creates a version. Deploying, redeploying and rolling back do
not, and neither do editing a draft in the designer, **Undo**, **Redo** or
updating a draft to the latest version. Editing a proposal on its page,
uploading, fetching or loading a reference ontology, and adding, re-scanning
or deleting a source do not create one either.

Version numbers are never reused. A publish that fails keeps its number, which
the Versions tab shows as **Publish failed**, and the next version takes the
number after it. After the induced ontology is deleted, the numbering carries
on: when v3 was the newest version, the next accept publishes v4, with no
parent (see "Deleting ontologies" below).

### From one version to the next

What to do for the next version depends on what changed:

| What changed | How to publish the next version |
|--------------|---------------------------------|
| **A new database source** | Induce it and accept the proposal. The next version is the newest published version plus the source's classes and mappings. A table with the same name as a table of a source you induced before lands on the same class: the later accept replaces that class's text and its table mapping. |
| **The schema of a source you induced** | Re-scan the source, approve its re-scan review, induce it again and accept the proposal. Nothing re-induces on its own (see "Re-scanning and re-induction" below). Inducing again creates a new proposal only when the re-scan added, removed or renamed a table or a column, moved a column to another type family, or changed a foreign key. Any other change, such as a primary key or a type change within one family, counts as no change, as new metadata does (last row). When the re-scan dropped a table or a column that the mapping reads, accept the re-induction before any other proposal: an accept whose mapping still names a table, or reads a column, that the approved source catalog no longer has fails. If earlier versions hold Ontology designer edits, open the re-induction in the designer and fix what came back before you accept it (see "Curating an ontology: re-induce and re-accept" below). |
| **Documents** | Induce the document sources with **Unstructured (Lexical Graph)**, or propose a bridge to tables (see "Bridging documents to tables" above), and accept the proposal. |
| **Only edits in the Ontology designer** | Open a proposal that is in review in the designer, edit the draft and accept it, which publishes that proposal too. The draft holds the whole newest version, so you can change any class or property in it: labels, descriptions, IRIs, the hierarchy, attributes, relationships and grounding, but not mappings, synonyms, glossary terms or tags. With no proposal in review there is nothing to open: an accepted proposal's draft stays readable but cannot be edited, and an accepted proposal without a draft cannot get one. |
| **New metadata on an unchanged schema** | Not supported in place. Inducing the source again creates no proposal, because the duplicate check leaves descriptions, synonyms, glossary terms and tags out (see the warning in "Curating an ontology: re-induce and re-accept" below). Delete the ontology and induce again, which discards the designer edits and the classes of the other sources, or induce into a new namespace. |

While a source that the namespace's mapping reads is being re-scanned, waits
for its re-scan review (`RESCAN_REVIEW`) or ended its re-scan in `SCAN_FAILED`,
every accept in the namespace fails with an error that begins "Mapped
table(s) ... are not available in the source catalog". Approve or reject the
review, which returns the source to `APPROVED` (after `SCAN_FAILED`, fix the
cause and re-scan), then accept again (see
[Upgrading to ontology versions](deploying.md#upgrading-to-ontology-versions)).

A new induction of database sources, or a new bridge, is refused while a
proposal of either kind is in review (pending, updated, or after a failed
accept) or being accepted. Accept or cancel that proposal first. On the
**Induction** page, **Start induction** is off while a proposal is awaiting
review, and it says which one by the start of its ID, for example "Proposal
74906220 is awaiting review. Accept or cancel it before starting a new
induction." The page says the same above its tabs, with the ID as a link to
the proposal's page. While an induction or an accept is still running,
**Start induction** says "An induction is already in progress or a proposal
is awaiting review. Finish reviewing it before starting a new one."

## Curating an ontology: re-induce and re-accept

Induction reads whatever the catalog says about a table or column at the time
it runs — including any description, synonyms, glossary terms and tags a steward has written (see
[Editing Metadata as a Steward](sources.md#editing-metadata-as-a-steward)). To
get curated text into an accepted ontology, **re-induce the source and accept
the new proposal into the same ontology**. Accepting publishes the namespace's
next ontology version: the new proposal is merged onto the newest published
version, and the namespace serves the result once that version is deployed,
the VKG a few minutes later (see "Ontology versions" below).

!!! warning "An unchanged schema creates no new proposal"
    Re-inducing a source whose structure has not changed creates no new
    proposal: the console reports that an accepted proposal already has the
    same structure, and an accepted proposal cannot be edited. The structure is
    the table and column names, the type family of each column (for example,
    `VARCHAR`, `CHAR` and `TEXT` are one family, and `INT` and `BIGINT`
    another) and the foreign keys of all the selected tables, whichever source they come
    from. Descriptions, synonyms, glossary terms and tags are not part of it,
    and neither are primary keys, other column constraints or a type change
    within one family. So edited metadata alone does not count as a change. To
    get it into the ontology, either:

    - **Delete the ontology and induce again** (Explorer → Ontologies →
      **Delete ontology**). The new proposal carries the current metadata,
      including edits made after the source was approved. Deleting the
      ontology also removes the classes that other sources accepted into it,
      so re-induce and re-accept those sources too. Until the new proposal is
      accepted and deployed, nothing is served in its place: the delete
      retires the ontology's versions (see "Ontology versions" below). The delete also discards every edit made in
      the Ontology designer (new IRIs, deleted or merged classes, and added
      classes, attributes and relationships): the next accepted proposal
      starts a new version history without a parent, so none of those edits
      carries over. Open the new proposal in the designer and make them again
      before you accept it. Governed metrics linked to a class the new version
      lacks, such as one you gave a new IRI or added in the designer, are not
      listed as breaking when that version is deployed, because nothing is
      served after the delete to compare it with; check those metrics
      yourself.
    - **Induce into a new namespace** and accept the proposal there.

What happens to the class or property you curated, in the new version:

| Surface | On re-accept |
|---------|--------------|
| Description (`rdfs:comment`), definitions (`skos:definition`), synonyms (`skos:altLabel`), glossary terms (`coa:glossaryTerm`), tags (`coa:tag`) | **Replaced.** Only the text in the new proposal is live, even when the proposal has none. The previous text is not deleted: it is kept as history on the vertex (`superseded` on `GET /graph/class`), where you can see what the class used to say. |
| Label (`rdfs:label`) | **Added to.** The proposal's label, the table or column name, is added next to the label there. A term whose label was changed then has two, and which one a query uses is not guaranteed. |
| Relationships and hierarchy (`owl:ObjectProperty`, `rdfs:domain`, `rdfs:range`, `rdfs:subClassOf`) | **Kept and added to.** Inferred join paths survive a re-accept. The proposal's axioms are added next to the ones there, so where a domain, range or parent was changed, the inducer's comes back beside the new one. |
| Table mappings | **Replaced** for each source the re-induction maps, when it was made with the default **Table to Ontology** strategy: a table that is gone from the source loses its mapping, and its class stays without one, so structured queries stop answering it. A re-induction made with another strategy, such as the API's `rigor_ontology`, replaces only the mappings it defines again. |
| Other classes and properties in the same ontology | **Untouched.** Only the classes and properties present in the new proposal are affected. Class identity is the IRI, minted from the table name, so a class whose IRI does not appear in the new proposal is left alone. Two sources induced separately that each have a table with the same name resolve to the same IRI, for the class and for its table mapping: the later accept replaces the earlier text on that class and the earlier source's mapping of it (last writer wins). A renamed table becomes a new class, and the old class stays without its table mapping. |
| Semantic search | The embeddings of the replaced text are retired with it, so search stops returning the old phrasing. |

This means a curated description **wins** over the AI-generated one it
replaces: the model that answers questions sees one definition, not two.

Edits made in the Ontology designer are part of the version you accept them
into and of the versions built on it. A re-induction is built from the source
catalog without them. Accepted without opening it in the designer, it is merged
onto the newest version as the table above describes, and each kind of earlier
designer edit ends up like this:

| Earlier edit in the Ontology designer | After a re-induction is accepted without the designer |
|---------------------------------------|---------------------------------------------------------|
| A class, attribute or relationship you added, and any term the proposal does not define | **Kept.** |
| A new IRI for a class or property | **Kept**, with two exceptions. The re-induced term of its table or column takes that IRI (see "What structured queries answer after an edit" below), but not after the ontology has been deleted (see the warning above), and not when the term was new in the accept that gave it the IRI, as every term of a namespace's first version is when that version comes from the designer: no earlier version had the inducer's IRI, so the re-induction brings that term back with its table mapping, and the term you renamed loses the mapping. |
| A description of a term the proposal defines | **Replaced** by the proposal's, even when the proposal has none. Yours is kept as history. |
| A label, domain, range or parent of a re-induced term | **Doubled.** The inducer's value comes back next to yours: for a label, the table or column name. |
| A class or property you deleted, or a class you merged into another | **Undone.** It comes back whenever you accept a proposal that defines it again, with its table mapping when the proposal re-induces its table, and the **Changes** tab of the version's page lists it as **Added**. A merged class comes back next to the class you kept, which keeps the merged class's properties too. One case differs: when no table maps the class you kept, for example a class you added in the designer, the re-induction maps the merged class's table onto the class you kept. The merged class does not come back; the class you kept gets its label next to its own, and the proposal's description of the merged class, or none, in place of yours (yours is kept as history). |

Nothing flags these changes. The **Accept proposal** dialog does not list what
the accept changes. The designer's **Accept** dialog counts the added and changed terms but names
only the removed, renamed and merged ones and those structured queries cannot
answer, so a deleted class that comes back with its table mapping shows only in
the count of added terms. To keep your edits, open the re-induction proposal in
the Ontology designer before you accept it. Its draft is the merged result, the
version a plain accept would publish, so you can delete, merge and fix again
what came back there, and **Accept** publishes the draft as it is.

!!! tip "Starting from a clean synonym list"
    The metadata editor pre-fills the synonyms that are already stored, which
    for an enriched source are the AI's suggestions. If you only *add* terms,
    the suggestions are saved too. Use **Clear all** in the synonyms field to
    start from an empty, authored list — saving replaces the whole list.

!!! tip "Curate before the first induction"
    Edit descriptions and synonyms while the source is still in review, then
    approve, then induce. An edit made after the source is approved is saved
    and reaches the next induction too, but for an unchanged schema that next
    induction needs the ontology deleted first (see above).

## Ontology versions

Accepting a proposal does not write into the served ontology directly. It
**publishes** the namespace's next **ontology version**: an immutable snapshot
of the ontology, its mappings and the files the text-to-SQL service (VKG)
loads, merged onto the newest published version. What the namespace serves
(the knowledge graph, the search embeddings and the VKG files) changes only
when a version is **deployed**.

The Versions help, the help of a version's page, of a proposal's page and of
the Ontology designer, and the dialogs use these terms:

| Term | Definition |
| --- | --- |
| Proposal | A suggested ontology change from an induction. You review it on its page or in the Ontology designer. |
| Draft | Latest with the proposal applied, as you edit it in the designer. Each saved edit is a revision. |
| Published | A version created when a proposal is accepted. It is numbered v1, v2 and so on, never changes, and can be deployed. |
| Latest | The newest published version. Every new version starts from it. |
| Active | The one version the namespace serves now. Deploying a version makes it active. |
| Retired | A version of a deleted ontology. It stays in the list as history and cannot be deployed. |
| Deploy | Make a version newer than the active one active. |
| Roll back | Make an older version active. No version is created or removed. |
| Redeploy | Run the active version's deployment again, for example to finish a partial deployment. |

!!! note "Versioning and rollback in this release"
    - A version is created only when a proposal is accepted. The one
      exception is a namespace that had an induced ontology before it had
      versions: that ontology is captured once as v1 (see "What creates a
      version" above). Edits in the Ontology designer, deploys and rollbacks
      never create a version.
    - The active version is the one that is live: answers use it. The top of
      the Versions tab names it as **Active**, next to **Latest**, the version
      the next accept starts from. Its help, **About versions**, explains each
      status a version can have.
    - A rollback deploys an older version, which changes which version is
      live. It does not undo changes to your data, and unlike a
      CloudFormation rollback, it does not roll back infrastructure.
    - After a rollback, the next accepted proposal still starts from Latest,
      not from the version you rolled back to.
    - Editing works only on a proposal in review. A published version cannot
      be edited.
    - Re-inducing a source can overwrite your earlier designer edits. To keep
      them, open the re-induction proposal in the designer and redo the edits
      it overwrote before you accept it.

1. **Accept** a reviewed proposal: choose **Accept proposal** on its page,
   then **Accept** in the dialog (**Accept and publish as v7** for a proposal
   opened in the Ontology designer, which gets the designer's dialog; see
   "Accepting" below). The dialog names the version the accept
   publishes, for example "Accepting publishes v7: Latest (v6) plus this
   proposal's changes. This is true even if an older version is active."
   While the namespace has no Latest version, it says "Accepting publishes
   this proposal as the namespace's next ontology version." With
   **Deploy immediately** checked in the dialog (the default) the new version
   is deployed as soon as it is published; clear it to look at the version
   before serving it. The dialog starts from the choice you confirmed last on
   the page. **Accept proposal** stays off while the page has unsaved edits,
   because an accept publishes the saved proposal.
2. **Deploy** the version from its page (see "A version's page" below).

### The Versions tab

![The Versions tab of a namespace where v4 is active and v6 is the latest version: Active v4 (served) and Latest v6 (the next version starts from here) at the top, then the table of six versions, newest first, with one status each (v6 Latest, v5 Published, v4 Active, v3 Published, v2 and v1 Retired), the changes from each version's base in words, and when and by whom each was published (replaced with a placeholder here)](images/ontologies/versions-tab.png)

**Ontology › Induction › Versions** starts with the two versions that matter
most, each a link to its page: **Active**, for example "v4 (served)", and
**Latest**, for example "v6 (the next version starts from here)". The two
differ after a rollback, or while a newer version is published but not
deployed: the next accepted proposal then still starts from Latest, so it
includes the changes of the versions after the active one. While nothing is
served, **Active** reads "None (nothing is served)", and after the ontology
is deleted, **Latest** reads "None (the next version starts a new
history)". A namespace that serves an ontology accepted before it had versions
has no version until its next accept: **Active** reads "The ontology accepted
before versions (recorded as v1 by the next accept)", **Latest** is not shown,
and the table says "No versions yet. This namespace serves an ontology accepted
before versions. The next accept, or opening a proposal in the Ontology
designer, records it as v1." The table below lists the versions, newest first:

- **Version**: the version number, such as **v5**, which opens the version's
  page.
- **Status**: one status per version, **Active**, **Latest**, **Published**
  or **Retired**, as defined above. A version that is both active and the
  newest reads **Active, Latest**. While a deployment or a publish concerns
  a version, its status says so instead:
  - **Deploying…**: a deployment of the version is running.
  - **Partially deployed**: a deployment of the version stopped partway, so
    parts of what is served may still be from the old version. **Redeploy**
    finishes it.
  - **Deploy failed**: the version's latest deployment stopped before it
    switched the served ontology. What the namespace serves did not change.
  - **Publishing…**: the version's snapshot is being saved. It can be
    deployed once it is published.
  - **Publish failed**: the version's snapshot could not be saved, so it
    cannot be deployed. Its page says why.
- **Changes from base version**: what the version changed compared with the
  version it was built on, its base, for example **From v5: classes 4 added,
  7 changed; properties 5 added, 11 changed**. Properties count relationships
  and attributes together, and a count of zero is left out. The base is not
  always the row below: after a rollback, the next version starts from
  Latest, not from the active version. A version with no base, v1 or the
  first version after the ontology was deleted, reads **First version**. The
  changes cover classes and properties only: a version that changes only
  mappings or shapes reads **From v5: no changes**, and a new IRI counts as
  one term removed and one added. A published version's changes, when it
  has any, open its page on the **Changes** tab.
- **Published**: when and by whom the version was published, for example
  **November 19, 2026, 20:35 (UTC-5:00)** and **by** the user's identifier.

A running deployment shows its steps above the table. One that failed shows
its steps, where the step that failed says "The deployment stopped here,
before it changed what is served.", with **Retry**. One that stopped after it
may have switched what is served reads **Redeploy required**, "v6's
deployment stopped partway, so parts of what is served may still be from the
old version. Redeploy v6 to finish.", with **Redeploy v6**, and its failed
step says "The deployment stopped here, after it began to change what is
served." One you started or watched reads **v*N* is deployed**
when it ends, with "Database queries use this version within a few
minutes." The error a failed deployment reported is under **Details**.

While the active version maps tables or columns that the namespace's approved
source catalog does not have, a warning above **Active** and **Latest** says
so, for example "v6, the active version, maps columns that are not in the
approved source catalog" ("maps tables" when a mapped table is missing), and
"Queries that read customer.home_state fail. Approve the source's re-scan, or
re-induce the source and accept its proposal and deploy the new version, or
roll back to a version that does not map them." It names up to 10 tables and
columns, then how many more, and **v6** opens the version's page. A column is
missing once a re-scan that removed it is approved, or when it was rejected in
review. While a source waits for its re-scan review, none of its tables is in
the approved catalog, so the warning names all of them until the review is
approved or rejected. The tab checks the catalog when it opens and when another
version becomes active, not while it polls or on **Refresh**.

**Info** next to the **Versions** heading opens **About versions** in the help
panel: a small diagram of a version's lifecycle, from a proposal through
**Accept** to a published version (Latest) and through **Deploy** to the
active one, with rolling back and retiring as side paths; the terms above;
what creates a version; every status the table can show; what a version's
changes are counted from; what deploying, redeploying and rolling back change
for answers; the deployment steps; and how long a deployment takes. While the
tab is shown, the toolbar's help button, **Versions help**, opens it too. A
page with help of its own (the Versions tab, a version's page, a proposal's
page and the Ontology designer) offers that help in the toolbar in place of
the console's general help.

Each tab of the **Induction** page has its own address, so a link, a bookmark
or a reload opens that tab: `/namespaces/<namespace-id>/ontology?tab=versions`
for the Versions tab, and `?tab=proposals` and `?tab=ontologies` for the
others. An address with no `tab`, or with one the page does not have, opens
the Proposals tab. Where the proposal page and the Ontology
designer name **Ontology › Induction › Versions** in a message, the name is a
link to the Versions tab, and where they name the version an accept
published, such as **v6**, the name is a link to the version's page.

### A version's page

![The page of v6: the breadcrumbs, the title v6 with "Published November 20, 2026, 10:35 (UTC+9:00) by" and a placeholder user, the Refresh icon, Download all (.zip) and Deploy v6; the Version summary with Status Latest and Version source Proposal 5775f4da…; and the Changes tab, whose table is headed Changes from v5 (27) and lists each changed term with its kind, name and IRI](images/ontologies/version-page.png)

A version's page has its own address,
`/namespaces/<namespace-id>/ontology/versions/5` for v5, and its breadcrumbs
lead back to the Versions tab. Under its title, **v5**, a line says when and by
whom it was published, for example "Published November 19, 2026, 20:35
(UTC-5:00) by" and the user's identifier. The header's actions are
**Refresh**, a small icon button, **Download all (.zip)** and the deploy action
that applies. The **Version summary** shows the version's **Status**, the same
one as on the Versions tab, and its **Version source**: the proposal it was
published from, such as "Proposal 4c9d71fc…", as a link to that proposal's
page, or **Existing ontology** for the v1 captured from an ontology served
before the namespace had versions. **Info** next to **Version summary** opens
**About the version page** in the help panel: what the page shows and what
**Download all (.zip)** saves, the terms above, each status, the version's
source, what its changes are compared with, what deploying, redeploying and
rolling back change, and each deployment step. Two tabs show the rest:

- **Changes** lists every term the version added, removed or changed
  compared with its base. The table's header names the base, as a link to its
  page, and counts the terms, as in **Changes from v4 (27)**. Each term shows
  its kind (class, relationship or attribute), its name (the last part of its
  IRI) and its IRI. A long IRI shows its last two parts, as in
  `…/class/Premium-customer`, with the whole IRI as its tooltip and **Copy IRI**
  to copy it. Find terms by text, whole IRIs included, or filter by change and
  by kind. For a
  version with no base, the header reads **First version: every term is
  added**.
- **Deployment** shows **Recent deployments**: "Up to three recent
  deployments of v5: the latest one, the one serving now, and the one started
  when v5 was published. Older deployments are not shown." They are **Latest
  deployment**, the namespace's latest deployment when it is of this version;
  **Serving now**, the last deployment that changed what the namespace
  serves, when it is of this version; and **At publish**, the one that
  accepting the version's proposal started. Each shows its status, who
  requested it, when it started and was last updated, its steps and, under
  **Details**, any error.
  **Info** there opens the page's help at **Deployment steps**.

Each tab adds `?tab=changes` or `?tab=deployment` to the page's address.
Without one, or with one the page does not have, the page opens on
**Changes**. A version that is not published has no tabs: its page says that it
is still publishing, or why it failed to publish. An address that names no
version of the namespace shows **Version not found**.

While the page's version is the active one and maps tables or columns that the
approved source catalog does not have, the page shows the same warning as the
Versions tab, after its deployment alerts (see "The Versions tab" above). The
page checks the catalog after it has loaded, and again if its version becomes
the active one while the page is open.

**Download all (.zip)** saves `<namespace-id>-v5.zip`: every snapshot file
and the `manifest.json` that lists each file's size and SHA-256 checksum, in
one folder. Each file is checked against them before the zip is saved. The
menu next to it downloads one file at a time.

### Deploying, rolling back and redeploying

The deploy action on a version's page is **Deploy v*N*** for a version newer
than the active one, or for any version while none is active, **Roll back to
v*N*** for an older one, and **Redeploy v*N*** for the active version, which
it runs again (or finishes a deployment that stopped partway); when it
cannot run, it says why. The dialog is named after the action, such as
**Roll back to v4**, and says first what happens: "v4 becomes active.
Answers use it within a few minutes.", or for a redeploy "v4 is deployed
again. Answers use it within a few minutes." For a rollback it adds: "No
version is created or removed, and the next version still starts from Latest
(v6). To drop the changes made after v4, revert them in a designer draft."
When the version removes classes that governed metrics link to, the dialog
then lists those metrics, and when its mapping reads tables or columns that the
approved source catalog does not have, it lists those too (see the warnings
below).

A deployment runs these steps, in order. Each step is retried before the
deployment fails.

| Step | What it does |
| --- | --- |
| **Prepare ontology** | Loads the version into a separate staging graph. Nothing served changes yet. |
| **Switch served ontology** | Replaces the served ontology graph with the staging graph in one update, and marks the version active. |
| **Update search index** | Computes search embeddings for the version's terms and replaces the previous ones. |
| **Record active version** | Records the version as the namespace's served ontology. |
| **Publish database query files** | Copies the version's mapping and ontology files to where the VKG loads them. |
| **Reload database queries** | Tells the VKG to reload. It serves the version a few minutes later. |

Until the VKG has loaded the version, it keeps serving the previous mappings:
a deployment that reads **Deployed** has only asked for the reload, which
takes a few minutes more.

A failed step stops the deployment. A failure before **Switch served
ontology** leaves what the namespace serves unchanged. Once the switch may
have happened, a failure marks the version **Partially deployed**: parts of
what is served may still be from the previous version, and **Redeploy v*N***
finishes the deployment. The failed step says which, "The deployment stopped
here, before it changed what is served." or "The deployment stopped here,
after it began to change what is served." The search embeddings are not versioned: only the
active version has them, and every deployment, a rollback included, computes
them again.

A proposal that reads `accepted` has been **published**, not yet served: the
deployment the accept started changes the knowledge graph, the search
embeddings and the ontology list (`ListOntologies`) step by step and usually
finishes about 30 seconds later on a small ontology, later on a larger one; the
VKG follows within a few minutes. While
the deployment replaces the search embeddings, a question that would be
answered from the tables can be answered from the documents instead. A client
that reads served state after an accept takes the version from the proposal's
`publishedVersion` and waits until `ListOntologyVersions` reports
`latestDeployment` for that version with status `DEPLOYED` (or polls
`GetOntologyDeployment` with the proposal's `autoDeployId`, or `GetProposal`
until its `autoDeployStatus`, the status of that deployment, reads `DEPLOYED`),
and a few minutes more before it queries the VKG. When `autoDeployHeld` is set
instead, no deployment started. An accept of a proposal open in the Ontology
designer is refused with 409 and `detail.code` `RebaseRequired` when a newer
version was published after its draft was built;
when one is published while the accept runs, the proposal reads
`accept_failed` instead and its `acceptProgress.code` is `RebaseRequired`.
Either way, update the draft to the latest version (see "Updating to the
latest version" below) and accept again.

A namespace runs one deployment at a time: another deployment, or a delete of
an ontology, is refused while one runs.

**Rolling back** deploys an older version. It publishes nothing, so the list of
versions stays as it is and only **Active** moves. Like any deployment, it
replaces the knowledge graph, the search embeddings, the ontology's entry in
the ontology list and the VKG files with those of the version's snapshot.
Nothing else goes back: the sources, the documents and the deployed stacks
stay as they are. The newer versions stay published, and **Deploy v*N*** serves one of them again. **Redeploy v*N***
also builds from the version's snapshot, so the ontology and the VKG files it
serves do not pick up a change made to a source since the version was
published. To pick one up, re-scan the source, approve its re-scan review,
then induce it again and accept the new proposal (see "From one version to
the next" above).

The next version always starts from Latest, the newest published version, not
from the active one. After a rollback from v2 to v1, the next accept publishes
v3 on top of v2, so v2's changes come back, and with **Deploy immediately**
checked they are served again unless the deployment is held. The top of the
Versions tab then reads **Active** "v1 (served)" and **Latest** "v2 (the next
version starts from here)". The Ontology designer says "This draft starts
from Latest (v2). Active is v1.", both accept dialogs say that the accept
publishes Latest plus the proposal's changes, and the rollback dialog says so
before you roll back. To keep a change you rolled back from out of the next
version, revert it by hand in a designer draft before you accept: delete the
terms it added, add back the ones it removed and edit again the ones it
changed, as the **Changes** tab of each newer version lists them. **Undo**
cannot do it, because those changes are already in the draft's starting
point. A mapping that a newer version removed
or replaced cannot be restored in the designer, and there is no action yet
that publishes an older version again as the next one.

!!! warning "Governed metrics a version would break"
    When governed metrics are linked to classes the version removes, the deploy
    dialog lists them: each metric with a link to its page, which opens in a
    new tab, and the class it loses by its name, the last part of its IRI,
    with the IRI below. The dialog's button stays disabled until you tick **I
    understand these metrics will break**. An automatic deploy after accept is
    held instead, and the proposal says why; once you have reviewed the impact,
    deploy that version from its page.

!!! warning "Mapped tables and columns the source catalog does not have"
    Each time it opens, the deploy dialog also compares the version's mapping
    with the namespace's approved source catalog. After the governed metrics,
    it lists the mapped tables (without their SQL quotes), then the mapped
    columns, that the catalog does not have, for example "1 mapped column is not in the approved source
    catalog" with `customer.home_state (customer_homeState)`: each column with
    the terms that read it, named by the last part of their IRIs (the whole
    IRIs show when you point at the line), at most 20 lines and then how many
    more.
    It then says "Queries that read them fail once v4 is active. A source that
    waits for its re-scan review reads as missing until it is approved again."
    The button stays disabled until you tick **I understand that queries
    reading these columns will fail** (for tables, **I understand that queries
    reading these tables will fail**). A version published before a re-scan
    removed a column still deploys: only the queries that read the column fail.
    When the catalog cannot be read within 8 seconds, or the ontology engine is
    already running four other catalog checks, the dialog says "The source
    catalog could not be checked." and holds nothing back. A check of the same
    version at most 5 seconds earlier, such as the version page's, answers for
    the dialog without reading the catalog again. The deploy itself does not
    check the catalog, so a deploy through the API is not refused for it.

**Retired versions.** Deleting the namespace's induced ontology stops serving
it: nothing stays deployed, and the namespace's VKG service is scaled to zero.
Its versions stay in the list as history, marked **Retired**, and can no longer
be deployed (the API answers `409 Conflict`). The next accepted proposal starts
a new version history without a base, numbered on from the newest version, and
deploying it serves the namespace again.

### Via the API

**AcceptProposal** (`POST /namespaces/{namespaceId}/proposals/{proposalId}/accept`)
publishes the next version and deploys it, unless the request sets `deploy` to
`false`. It answers `409 Conflict` when the target ontology (the proposal's
own, or the one the request names) is a foundational, uploaded or user-created
ontology, or
the governed metrics graph: deploying the version would replace it. The
versions and their deployments are read and deployed with:

- **ListOntologyVersions**, `GET /namespaces/{namespaceId}/ontology/versions`:
  the versions, newest first, one page at a time. Every page also carries
  `activeVersion`, `latestDeployment`, `servingDeployment` and
  `resetAfterVersion` (a retired version is at or below it). A namespace that
  has no version yet and serves an ontology accepted before versions gets
  `servesUnversionedOntology` set to `true`, and no `activeVersion`; other
  namespaces do not get the field.
- **GetOntologyVersion**, `GET /namespaces/{namespaceId}/ontology/versions/{version}`:
  the manifest, the diff, download links for the snapshot files and, in
  `breakingMetrics`, the governed metrics that deploying the version would break.
  With `?checkCatalog=true` it also compares the version's mapping with the
  namespace's approved source catalog and returns what the catalog does not
  have in `catalogGaps`: `missingTables`, the `rr:tableName` literals as the
  mapping writes them, and `missingColumns`, each a `table`, a `column` and the
  `iris` of the terms that read it. The comparison gives up after 8 seconds;
  then, when the catalog cannot be read, and at once while the engine already
  runs four other comparisons, both lists are empty, `error` is "The source
  catalog could not be checked." and `errorCode` is `CATALOG_UNREADABLE`,
  and the rest of the answer is as usual. A comparison's answer also serves the
  requests for the same version for 5 seconds, so a change to the catalog can
  take that long to show. `catalogGaps` is absent without `checkCatalog`, for a
  version that is not published, and for one whose mapping maps no table.
  The comparison reads the catalog, so leave it off when you poll a version.
- **DeployOntologyVersion**, `POST /namespaces/{namespaceId}/ontology/versions/{version}/deploy`:
  deploys the version, newer or older than the active one, and answers 202 with
  a `deploymentId`. It answers `409 Conflict` while another deployment runs,
  for a version that is not published or is retired, for a version of a
  foundational, uploaded or user-created ontology or of the governed metrics
  graph (the deployment would replace it), for a version whose
  mapping maps a class an uploaded ontology binds to a graph source (a class is
  answered by exactly one backend), for a version whose mapping holds an
  `rr:sqlQuery` view or an `rr:tableName` that is not a SQL identifier path, or
  whose `vkg/schema.sql` holds a statement the schema generator does not write
  (see "R2RML table names must be SQL identifiers" above), and for a version with
  `breakingMetrics` unless the request names every one of their `metricId`s in
  `acknowledgedBreakingMetrics`; that 409 lists them in its body's
  `detail.breakingMetrics`. It answers `503 Service Unavailable` when the
  knowledge graph cannot be read to check the classes bound to graph sources;
  retry the request. It does not compare the version's mapping with the source
  catalog: read `catalogGaps` first.
- **GetOntologyDeployment**, `GET /namespaces/{namespaceId}/ontology/deployments/{deploymentId}`:
  the deployment's status (`DEPLOYING`, `DEPLOYED` or `DEPLOY_FAILED`) and its
  progress step by step.

Listing, reading a version and polling a deployment need `viewOntology`, which
every built-in role but `data-analyst` holds; accepting and deploying need
`manageOntology`. See the [API Reference](#/api-reference) for the full request
and response shapes.

## Editing a proposal in the Ontology designer

The **Ontology designer** edits a proposal as the ontology it would become. The
draft is the namespace's newest version with the proposal merged onto it,
exactly what accepting the proposal would publish, and you edit it as a graph.
Open it with **Open in Ontology designer** on the proposal page; the proposal
must still be in review (pending, updated, or after a failed accept). Once the
draft is open, the same button reads **Continue in Ontology designer**. It
reads **View in Ontology designer** once the proposal is being accepted,
accepted, rejected or cancelled, and for a role that can only read the draft.
A proposal out of review that was never opened in the designer has no
designer button.
The proposal page's title tells proposals apart: their kind, the start of
their id and the day they were made, as in **Unstructured Induction · bc829899 ·
November 19, 2026**. The designer's title names the same proposal, as in
**Ontology designer: Unstructured Induction (bc829899)**.
The designer's address is
`/namespaces/<namespace-id>/ontology/proposals/<proposal-id>/designer`; a link
to the address it had before, which ends in `/studio`, opens the same page.

![The Ontology designer at revision 4 with the class Medication selected: the graph on the left shows Medication highlighted with its attributes and relationships around it, and the Inspector in the side panel on the right starts with a line on what it edits, then shows the class's name and Class badge, its IRI with a copy button, the Actions menu, the open Details section with its label, description and Save changes, and the closed Hierarchy, Attributes and Relationships sections with their summaries. The header shows Undo, Redo, Full screen and More actions as icons, then Back to proposal and Accept](images/ontologies/designer-graph-inspector.png)

### The designer page

The side navigation starts closed in the designer. The menu button at the left
of the breadcrumbs opens it, and it stays as you leave it on designer pages
until you reload the console. The page fills the window: the graph on the left,
and a side panel on the right with the **Inspector**, **Chat**, **Checks**,
**Query**, **Questions** and **History** tabs. Each tab starts with a line that
says what it is for, except **Chat** on a read-only draft, which only shows
the messages sent on it; the sections below describe the tabs. The tab list stays
in view and only the open tab scrolls, so the graph and the buttons at the top
of the page stay where they are. In a window too short for a graph about 480
pixels tall, the page scrolls as a whole.

The buttons at the top of the page are **Undo**, **Redo**, **Full screen** and
**Hide side panel**, which show their names as tooltips, then **Back to
proposal** and **Accept**. When **Undo** or **Redo** is off, its tooltip says
why, for example "Nothing to undo." While the side panel is hidden, **Hide side
panel** reads **Show side panel**. The **History** tab is in the side panel.

**Info** next to the page's title opens **About the Ontology designer** in the
help panel: what the draft is and what **Accept** does, the terms of a
version's lifecycle (see "Ontology versions" above), editing, the
**Inspector**, **Undo**, **Redo** and **History**, the other tabs of the side
panel, what structured queries are and what each result of a competency
question means, what to do when a
newer version is published, and full screen. While the designer is shown, the
**Ontology designer help** button in the toolbar opens it too.

Once the proposal is accepted, rejected or cancelled, its draft is read-only,
and the designer is a view of it: its title reads **Ontology designer
(read-only)**, as in **Ontology designer (read-only): Unstructured Induction
(bc829899)**. For an accepted proposal it says "This proposal was accepted as
v5. The draft can't be changed.", with **View v5**, which opens the version's
page; for a rejected or cancelled one, that its draft is read-only. The
controls that only edit are hidden: **Undo**, **Redo** and **Accept**, the
graph's right-click menu, **Delete selected** and **Merge…**, the Inspector's
editing, the chat's message box and the buttons of its change sets, **Ask the
assistant** on the **Query** tab, and **Check**, **Edit** and **Delete** on the
**Questions** tab. The graph, the **Inspector**, the conversation, **Checks**,
**Query**, **Questions** and **History** stay readable. **Run full
validation** on the **Checks** tab is off, as **Validate** is on the proposal
page, and says why, for example "This proposal was accepted as v5."

In a window wide enough, the side panel first opens wide enough for its six
tabs' names. Drag the handle between the graph and the side panel to resize the
panel, or focus the handle and use the arrow keys; this browser keeps the width,
and the panel opens at that width from then on. **Hide
side panel** gives the graph the whole width, and **Show side panel** brings the
panel back on the tab you had open. When the page is narrower than about 800
pixels (a narrow window, or the side navigation open in a small one), the graph
and the panel take turns: the graph shows first, and **Show side panel** shows
the panel in its place. Once the page is wide enough again, the graph and the
panel are side by side again, unless you had hidden the panel.

**Full screen** hides the console's top bar, breadcrumbs and side navigation,
so the designer fills the window, with the side panel, the dialogs, the help
panel and every action still there. Where the browser allows it, the page also
goes full screen in the browser, without the browser's own toolbars. **Exit full
screen** leaves it, and so does leaving the designer, with **Back to proposal**
or the browser's back button. While the browser shows the page full screen, it
takes Escape to leave full screen, and the designer leaves full screen with it.

### Editing

- **Right-click a class** in the graph to add a subclass, add a relationship to
  another class, rename it or delete it. Deleting asks whether the properties
  that use the class are kept (it is removed from their domain or range, and
  their table mappings go with the class) or deleted with it. Its subclasses
  move up to its parents, and its table mapping and the joins into it are
  removed so the mapping stays valid. A kept attribute or relationship that is
  mapped from another class's table, and whose domain or range was moved up to
  the deleted class, gets that mapped class back as its domain or range, with a
  warning.
- **Click a class** to edit it in the **Inspector** (see "The Inspector"
  below).
- **Shift-click** (or Ctrl/Cmd-click) several classes to delete them together
  (**Delete selected**) or, for two, to merge one into the other (**Merge…**).
  References move to the class you keep. The other class's labels become
  alternative labels, its parents, restrictions and other axioms move to the
  class you keep, and its descriptions move for the languages the class you keep
  has none in. Only classes shown in the graph are deleted.
- New classes and properties get IRIs made from their labels the way the
  proposal's induction makes them, whatever class you add them under: in the
  draft of a documents proposal, `.../ontology/unstructured/class/Premium-customer`
  for a class and `.../ontology/unstructured/Customer/DatatypeProperty/loyalty-tier`
  for an attribute; in the draft of a database proposal, the ontology's prefix
  and the label, such as `.../ontology/induced#PremiumCustomer` and
  `.../ontology/induced#customer_loyaltyTier`. Labels in any script are kept
  readable. A label needs at least one letter or digit. **Actions** › **Change
  IRI** in the Inspector gives a term another IRI in the namespace.
- **Undo** and **Redo** step through your changes, and the **History** tab
  lists them (see "Undo, Redo and History" below).
- **Click a class** also keeps its attributes (the small red circles) around it
  on the graph after the pointer leaves it, until you click elsewhere.

Every change is checked before it is applied: a parent, domain or range must be
a class of the draft, a subclass cycle is refused, and a change that cannot
apply changes nothing. A label shared with another term of the same kind is
allowed but reported.

A property mapped to a table keeps what its mapping gives it, so a change that
contradicts the mapping is refused with the reason: its domain must stay the
class of its table or one of that class's parents, an attribute's datatype must
stay its column's, and a relationship's range must stay the class it joins to
or one of that class's parents. The reason names each class by its label, and
adds the class's IRI in parentheses when another class has the same label; so
does the refusal of a parent or a grounding that would make a subclass cycle.
Moving the domain or range to one of those
parents is allowed with a warning: SPARQL through the VKG then offers the
attribute on its new domain and the join on its new range only, not on their
subclasses, while NL-to-SQL keeps reading them from the table the mapping
names.
While a mapped property's domain or range relies on such a parent, removing
that parent from the class, or a grounding change that removes it, is refused.
The Inspector does not offer **Change datatype** for a mapped attribute and
says which column decides it. A change that replaces a datatype everywhere in
the draft, as the assistant may propose, is refused too when a mapped column
has that datatype, or when a mapped attribute would get another datatype than
its column's; the error names each such attribute with its column. Repairing a
malformed datatype name (see "Datatype issues" below) still works. A
relationship mapped through an IRI template can
change its range, with a warning, because its target class is not known.
Merging two classes mapped from different tables is allowed with a warning:
structured queries then describe them as one table. Tables with the same name
in two schemas or two datasources are different tables.

If someone else changed the draft first, your change is not applied and the
page says **Another change was applied first** and reloads the draft; check it
and apply your change again. What you typed in the Inspector stays, so you can
apply it again.

While a proposal is open in the Ontology designer, its Turtle, entity and
grounding editors on the proposal page are read-only, and so is the business
vocabulary in a class's side panel. **Validate** and **Cancel proposal**, under
**Actions**, still work on the proposal page, and Validate checks the draft.
**Cancel proposal** asks for confirmation first. Once the proposal is
accepted, rejected or cancelled, its draft stays readable but no change is
accepted any more.

The proposal page keeps showing the proposal as it was when it was first opened
in the designer: its graph, its classes, its R2RML and its Turtle. Its alert,
**Editing in Ontology designer**, says so: "This proposal is being edited in
the Ontology designer. The page below shows it before those edits.", with
**Continue in Ontology designer** as its button. A change made in the
designer, by hand or by applying one of the assistant's change sets, is saved
in the draft only, so a class you add there shows in the designer's graph,
**Inspector** and **History** but not on the proposal page. **Accept**
publishes the draft, with those changes. The business vocabulary panel works
the same way (see "Business vocabulary review" below).

Once the draft is accepted, the proposal page's alert reads **Published as v5
from the Ontology designer**: "This page shows the proposal before its
designer edits. The published ontology is v5. Open v5 to see what was
published and what changed.", with **View v5**, which opens the version's
page. On an accepted proposal, **Accept proposal** and the **Actions** menu
are off and say "This proposal was accepted as v5.", and **View in Ontology
designer** opens the draft read-only (see "The designer page" above).

**Info** next to the proposal page's title, and next to its **Summary**, opens
**About proposals** in the help panel: the terms the version pages use, what
each status of a proposal means, what the Ontology designer's draft is, what
accepting publishes, what the **Actions** menu does, and the summary's novel
classes and R2RML mapping.

A role that reads the ontology but cannot change it (`platform-viewer`) can
open a draft with **View in Ontology designer**, read it, its checks, history
and questions, and query it. The console turns off, and says why, what the API
would refuse that role: editing, undo and redo, messages to the assistant,
applying or discarding a change set, full validation, saving, deleting or
checking a question, updating to the latest version, accepting and opening a
draft; on the proposal page, editing, validating, inferring constraints,
cancelling and accepting the proposal; starting an induction; deploying on the
**Versions** tab; loading, uploading and deleting a reference ontology;
deleting an induced ontology. The API still decides whatever the console
offers.

A `data-analyst` sees no ontology schema (see
[Role & Permission Management](role-permission-management.md)). In place of the
Ontology pages and the Ontology designer, with their **Versions** and **Query**
tabs, the console shows it **Your role doesn't include access to this
namespace's ontology.** The API refuses it the reads behind them (403).

### The Inspector

The **Inspector** tab edits the class you click in the graph. With no class
selected, **Find a class to inspect** finds one by name, which helps in a large
draft whose graph shows only part of it. Its header shows
the class's name and IRI, with a button that copies the IRI, and an **Actions**
menu with **Change IRI** and **Delete class**. The rest is in sections. Each one
says what it holds while it is closed (a count, or a line such as **Not mapped
to a table**), and the sections you open stay open as you select other classes:

- **Details**, open at first: the label and the description. **Save changes**
  saves both as one change, which one Undo takes back.
- **Hierarchy**: the parents, which you add with **Add a parent class…** and
  remove with the close button next to each, and the subclasses, with **Add
  subclass**.
- **Attributes** and **Relationships**: the class's properties, by label, each
  with its datatype or the class at its other end. Click one to open it: its
  header shows its IRI with the button that copies it, **Copy IRI**. **Add
  attribute**, at the end of the list, opens a dialog for the label and the
  datatype, and **Add relationship** opens one for the label and the target
  class.
- **Grounding**: the reference-ontology class the class stands for. An exact
  match is the same concept, a close match a similar one, and the graph's
  legend tells **Grounded class** from **Not grounded**.
- **Mappings**: the class's table mappings. They cannot be edited: table
  mappings come from induction.

**Add subclass**, **Add relationship** and **Delete class** open the same
dialogs as the graph's right-click menu: **Delete class** asks whether the
properties that use the class are kept or deleted with it.
**Change IRI** opens a dialog too. Deleting an attribute or a relationship,
with the button next to it or from its own **Actions** menu, asks first,
because its mappings are deleted with it; Undo brings both back. A property
shows its **Details**, its **Domain and range** (**Domain and datatype** for
an attribute) and its **Mappings**. **Mappings** lists a term's own maps when
it has them. A class with no map of its own reads "Structured queries can use
this term only through a mapped class below it or equivalent to it." when
structured queries still answer it that way, and "Structured queries cannot
use this term." when they do not, with an info icon that says what structured
queries are, as the designer's help defines them. A parent, a domain or a range is a link
only when the draft declares it. One that comes from a reference ontology, an
XSD datatype range or an anonymous class is shown as plain text, because there
is nothing to open. Where a term cannot change (for a role that may only read
the draft, on an accepted draft, or for a term of another ontology), the
Inspector shows it read only.

### Asking the assistant

The **Chat** tab talks with an assistant about the draft. Ask it to review a
part of the ontology or to make a change, for example "person needs an attribute
for the preferred language", and send it with **Send** or Ctrl+Enter (⌘+Enter on
a Mac). The classes selected in the graph go with your message, so "this class"
means them; the line under the box names them, as in "Context: Person (selected
in the graph)", and its ✕ leaves them out of your messages until the selection
changes. The assistant reads the draft (classes, properties and mappings) and
answers. Expand **Steps** to see what it
looked at.

The deployment's content filter, when it has one, screens what people wrote
before the assistant reads it: your message with the labels and IRIs of the
selected terms, the lines of the newest change sets that go with each message,
and what the assistant's tools return (the draft's terms, the checks, query
results, the lines and warnings of a change set it proposes, and the reason a
tool refused a request). A message it blocks is not answered. The line below it
says "The content filter blocked this message or the terms sent with it, so the
assistant did not answer. Change the message or the selected terms and send it
again.", and the assistant does not remember the message in later turns. A
result it blocks is withheld from the assistant, which is told to go on without
it and to say that a result was withheld, and **Steps** shows that step as
"withheld by the content filter". A change set whose lines it blocks is still
proposed: its card shows you the lines, and the assistant learns only that it
was stored. A result too large to screen, over 91,000 characters (a query that
returns whole documents, for example), is withheld too, and the assistant is
told to ask for less, such as fewer rows or columns; **Steps** shows "withheld:
too large to screen". Nothing is
masked: a name reaches the assistant as it is written. The filter does not
screen what the assistant writes itself, nor its memory of earlier messages,
and when the filter cannot be reached, the text goes to the assistant
unscreened.

The assistant never changes the draft itself. It **proposes change sets**,
shown as cards in the chat with one line per change, then the reason:

- **Show on graph** draws the draft as the change set would leave it: added
  classes and edges in green, changed ones in orange and removed ones in red
  (dashed). **Hide preview** goes back to the draft.
- **Apply all** applies the change set as one revision. Untick changes to
  preview and apply only the others (**Apply selected**). If a change you keep
  needs one you left out, for example a relationship to a class the same change
  set adds, the card says which change does not apply and nothing changes.
- **Discard** drops it.

![The Chat tab after the message "Medication needs an attribute for the preferred language", sent with the selected class Medication: under the tab's one-line description and the assistant's four steps, the change set, marked Pending, gives its reason and the change Added attribute preferred language to Medication, with Show on graph, Apply all and Discard, and the assistant's answer follows](images/ontologies/designer-chat-change-set.png)

A change set is not in the draft until you apply it. While its card reads
**Pending**, even with **Show on graph** drawing it, the other tabs and
**Accept** work on the draft without it.

An applied change set is a revision like any other: **History** marks it
**Assistant** with its reason, and **Undo** takes it back. If the draft changed
after the assistant proposed a change set, applying it checks it again; when it
no longer fits, the card says **The draft changed** and nothing is applied.

One message is answered at a time per proposal. The assistant answers with what
it has after 25 tool calls or 5 minutes. It remembers the last few exchanges and a
summary of earlier ones. If your metric grant hides the governed metrics, it
remembers only the messages written in turns that hid them too, reads the summary
only when it was folded from such turns' messages alone, and learns which recent
change sets and changes there are, not their lines or reasons. A read-only draft
(accepted, rejected or cancelled) takes no messages, and a change set it left
pending reads **Not applied**.

The conversation, the change sets and the questions' checks are shared by
everyone who opens the draft. If your metric grant hides the governed metrics,
what was written in a turn that showed them, or in a turn from before the
designer recorded this, may name them, so it is not shown to you. The message,
the assistant's text while it worked, its tools' inputs and results and its
answer, a change set's reason (on its card and in **History**) and a check's
explanation on the **Questions** tab each say "Hidden because it may name
governed metrics that your role cannot see." in its place. The queries the
assistant ran, and a check's query and the rows it returned, are left out. A
change set's changes, and their lines on its card, in the conversation and in
its preview, are shown as the assistant wrote them, also while the change set
waits to be applied: a label or comment in them can name a governed metric, and
applying the change set writes them into the draft, which you read anyway. A
check's verdict and row count are still shown.

The assistant answers in the namespace's language. The lines the console adds
follow the console's language, among them the line under a turn that ended
early: "The assistant reached its tool or time budget for this message.", "The
assistant could not finish this message. Try again.", "The assistant stopped
unexpectedly. Send your message again.", or one of the content filter's lines.

### Checking the draft

The **Checks** tab checks the revision on screen, again after every change.
Each finding is a line whose icon, the only coloured part, shows its severity:
an error, a warning or info.

- First comes one line that counts the lines of the sections below by
  severity, such as "0 errors, 3 warnings, 2 info"; the findings of a full
  validation are not in it. Then come the structural problems, grouped by kind
  in sections whose headers count their lines by severity, such as **Unknown
  ranges (1 error)**, errors first:
  a domain or range that is not a class of the draft (**Unknown domains** and
  **Unknown ranges**), a subclass cycle (**Subclass cycles**), a class used as
  an attribute's datatype (**Classes used as datatypes**), a missing or shared
  label (**Missing labels**, **Shared labels**), and classes with no
  relationship, parent or attribute (**Unconnected classes**). A section that
  holds an error starts open. Click a term to open it in the Inspector, or
  **Ask the assistant** to have the problems explained and fixes proposed.
  **Ask the assistant** names these structural problems in a message for you to
  send; the assistant reads the structured-query and data checks below itself.
- **Structured queries** lists what the structured query path (SQL over the
  mapped tables) cannot answer once the draft is deployed: classes with no
  table mapping (a class is left out when structured queries answer it through
  a mapped class: when a mapped class reaches it by going up `rdfs:subClassOf`
  and across `owl:equivalentClass`, at any depth, or when the class itself
  states `owl:equivalentClass` to a mapped
  class), and the attributes and relationships of a mapped class (or
  relationships into one) that have no column or join behind them. It also
  lists classes mapped from more than one table, which structured queries treat
  as one table, and mapped terms whose label is not their table or column name:
  structured queries keep using the table or column name. A draft that maps no
  table any more, although the version it was built on did, is a warning:
  structured queries are off after deploy. So are mapped classes, attributes and
  relationships of that version that the draft deletes: structured queries no
  longer answer from those classes' tables, or use those columns and joins. Each
  deleted class is shown with its tables and each deleted attribute with its
  column. A class you rename or merge, or an attribute or relationship you
  rename, keeps its table mapping and is not listed. The header counts the
  section's lines by severity, such as **Structured queries (1 warning, 2
  info)**: classes with no table mapping and mapped terms whose label is not
  their table or column name are info, the other lines warnings. The info
  icon at the right of the section's header says what structured queries are.
  Click a term to open it in the Inspector; a deleted one is shown as text.
- **Compared with the data** says which mapped tables and columns the approved
  source catalog does not have ("Columns not in the source catalog:
  customer.home_state"), as accepting checks them, and which governed metrics
  would break. A column is compared without its SQL quotes and regardless of
  case. The catalog holds only approved sources and approved columns, so a column
  rejected in review reads as missing, and so does every table of a source whose
  re-scan waits for review. The missing tables are one error line, the missing
  columns another, and the governed metrics that would break a third, which
  names them all; for a caller who may not see them it says only that some
  would break. The header counts these lines, such as **Compared with the data
  (2 errors)**. Each part is checked on its own; one that cannot be checked
  says so, as a warning.
- **Rules** compares the draft with the Active rules of **Governance** ›
  **Rules**, which serve checks query results against once they are published.
  It lists, a warning line for each kind, the rules that name a class or
  property the draft removed ("2 rules name terms this draft removed", then
  each rule with the terms), the rules that name one the draft renamed or
  merged, which still name its old IRI, and the rules that check an
  attribute's values against a datatype other than its range in the draft.
  A term the version the draft was built on did not have is not listed, so
  rules about another ontology of the namespace stay out. A rule is read by
  its class, the classes and properties its SHACL or its settings name and the
  datatypes it checks; the SPARQL of a rule is not read. Edit or disable the
  listed rules in **Governance** › **Rules**, then publish them again.
- **Full validation**, a section that starts collapsed, holds **Run full
  validation**. It runs the proposal's validation (the same as **Actions** ›
  **Validate** on the proposal page) on the draft and lists its findings. The
  info icon beside the button names some of what it checks: logical
  consistency (HermiT), subclass cycles, disconnected classes and missing
  labels. It reports problems but doesn't block **Accept**. The OoPS!
  pitfall scan runs only when an endpoint is configured, and then sends the
  draft to that service. The button gives the validation no SHACL rules,
  and without rules it checks none, so the result says "SHACL rules: not
  checked (no rules were given to this run)".

![The Checks tab for revision 4 with 0 errors, 9 warnings and 0 info: the Shared labels section (9) is closed, the Structured queries section says that 12 classes have no table mapping and links each of them, and Compared with the data says that every mapped table is in the source catalog and that no governed metric would break](images/ontologies/designer-checks.png)

### Querying

The **Query** tab runs read-only queries, at most 1,000 rows within 20 seconds.
Not sure how to write one? **Insert sample** puts a query that returns rows in
the box, and **Ask the assistant** asks for help with the one in it. Each
target says what it reads, with its query language as a tag: **This draft**
reads "Classes, attributes and relationships, no data rows.", **Documents**
"Entities and facts extracted from the documents.", and **Database** "Live rows
through active v6, not this draft." with the active version's number. **Info**
next to the field opens the help at **Query targets**.

- **This draft** (SPARQL) reads the draft's classes and properties. Write the query
  without `FROM`, `FROM NAMED`, `GRAPH` or `SERVICE`, query hints or `\u`
  escapes; the console chooses the graphs and the timeout. A `LIMIT` above
  1,000 is refused.
- **Documents** (Cypher) reads the documents' entities, facts and chunks.
  Every node pattern needs one of the namespace's labels, such as
  `` `__Entity__<tenant>__` ``; **Insert sample** writes one for you. After a
  `WITH`, label the nodes again. Write one query that starts with `MATCH`,
  `OPTIONAL MATCH`, `WITH`, `UNWIND` or `RETURN`. `UNION`, `CALL`, `START` and
  write clauses are refused. A variable-length relationship needs an upper
  bound written in digits, at least as large as its lower bound, and those of
  one query span at most 4 hops in total, such as `-[*1..4]-`: `[*]`, `[*2..]`,
  `[*9..1]`, two `[*1..4]` in one query and quantified path patterns are
  refused. A query that needs more memory than the graph
  database can give it fails with a message to narrow it, for example with fewer
  hops or a `LIMIT`. The console reads the graph as stored, so rows from earlier
  ingestion runs, and from documents removed from a source since, can still
  appear, while answers read only each source's committed run (see
  [Ingestion Runs](sources.md#ingestion-runs)).
- **Database** (SPARQL) runs `SELECT` or `ASK` on the source databases
  through the namespace's virtual knowledge graph, with your own table grants.
  It follows the deployed version's mappings, not the draft's. Right after a
  deploy, until the VKG has loaded that version, a query is refused with a message
  that names the version the VKG still serves; run it again shortly. If the
  refusal does not go away, the VKG did not load the deployed version. A query
  whose answers need an IRI the deployed ontology does not have, a class no table
  maps, or an attribute or relationship added to a mapped class in the designer
  is refused at once with a message that names each such IRI. Only the terms
  every answer needs count: one inside `OPTIONAL`, `MINUS`, a `FILTER` or a
  subquery, or in only one branch of a `UNION`, leaves the query to the VKG. Any
  other query that no table mapping matches, such as one on an attribute of a
  class added in the designer, or an attribute used on a class whose table does
  not have it, is refused with "No table mapping matches this query, so the VKG
  cannot answer it." A parent class of a mapped class can be queried: the VKG
  answers it with the rows of its mapped subclasses. A query that reads a column
  the source no longer has, because a re-scan removed it while the deployed
  version still maps it, is refused with "Column customer.home_state is not in
  the source, so the query cannot run. The deployed ontology version still maps
  it: re-scan the source and deploy a version that does not map it." (the column
  alone when the table cannot be told from the SQL). Re-induce the source,
  accept its proposal and deploy the new version, or roll back to a version
  that does not map the column. A role that may see the
  namespace's sources (`viewSource`) also sees the SQL sent to the database,
  under **SQL query used**, and the table and column in that refusal; for
  another role it reads "A column this query reads is not in the source, so the
  query cannot run." with the same remedy. Serve writes the messages of this
  target in English, whatever the console's language.

Each target has a sample query that returns rows: the draft's classes, the
entities found in the documents, or five rows of the database's mapped classes,
each an instance and its class. The database sample leaves out the documents'
topics, which an unstructured induction adds to the ontology as SKOS concepts;
the VKG could otherwise answer from them alone. **Insert sample** puts it in
the box; it is off while the box already holds the sample. Once the proposal is
accepted, rejected or cancelled, the console starts on **Database**, and **This
draft** is off in the list of targets with the reason, for example "This
proposal is accepted, so its draft can no longer be queried." **Documents** and
**Database** read no draft, so they still run, and the reason shows under the
target only while **This draft** is chosen, as it is for a draft query opened
from the chat or a question.

IRIs in the results open the term in the Inspector. A query the assistant ran
shows in the chat with **Open in Query console** and the query's first 80
characters below it, so two queries with as many rows can be told apart.

### Competency questions

The **Questions** tab keeps the questions the ontology must answer, for example
"Which medications did each patient receive?". Every draft of the namespace
shares them. **Check** asks the assistant to test a question against this draft:
it writes a SPARQL query, runs it, and records its verdict on the question,
which you follow in the Chat tab:

- **Can answer**: the query returns rows.
- **Can express, no data**: the draft can express the question, but its query
  returns no rows, as a draft holds no data rows. A verdict of answerable whose
  query returns nothing is stored as this. **Run on database** runs the query on
  the database's rows.
- **Can't express yet**: classes or relationships the question needs are
  missing; the assistant also proposes a change set that adds them, which
  **View suggested change** opens in the Chat tab.
- **Not checked**: no check has run since the question was written or its
  text changed.
- **Not checked on this draft**: the latest check ran on another proposal's
  draft, and its result shows in parentheses, as in "Not checked on this draft
  (last result on another draft: Can answer)".

Below a question checked on this draft, one sentence says what the revision its
check ran on can do with it, as in "Revision 12 of this draft can answer it: the
query returns 5 rows.". A query that matched more rows than a query returns
reads "the query returns more than 1000 rows". **Show reasoning** opens the
assistant's explanation.
**Check** is the question's main button. **Open query** opens the query of the
latest check in the Query tab, and **Run on database** opens it there on
**Database** and runs it. **Edit** and **Delete** are in its ⋮ menu.
Changing a question's text clears its verdict.

The content filter (see "Asking the assistant" above) screens a question's id,
text and expected answer before the check. A question it blocks is not checked:
the chat says "The content filter blocked this competency question, so the
assistant did not check it. Change the question and choose Check again.", and
no verdict is recorded.

**Suggest questions** asks the assistant for 3 to 5 questions, which helps when
the tab is still empty. It reads the draft's classes, relationships, attributes
and table mappings, and the documents when the namespace has them; it does not
read the database's rows. It also gets the namespace's 20 newest questions so
that it suggests others, and a suggestion that repeats a question the namespace
has is left out. Follow its work in the Chat tab, where the questions show on a
card. None is saved until you choose **Add** next to it, or **Add all**; added
questions appear in the Questions tab. A suggestion you added, or one whose
text a question of the namespace already has, is not saved again, so an edit
you made to it since stays. The assistant suggests with the governed metrics
hidden, whoever asks, so its questions name none and everyone who can read the
namespace's questions can read them. A namespace holds at most 200 questions, so
a namespace that has 200 gets no suggestions.

### Undo, Redo and History

**Undo** and **Redo** step through your changes, back as far as the draft's
starting point: the version it was built on, with the proposal merged onto it.
The **History** tab lists the revisions newest first, each with what it
changed, then its revision, who made it and when. At first it shows the
**Changes in effect**, without the undo and redo entries and the changes an
undo took back; **All entries** shows every revision. A redo stays in the
**Changes in effect** while the change it redid is on an older page, not loaded
yet. An undo reads "Undid revision n", and a redo "Redid revision n" above
what that revision changed. A change that was undone is dimmed and reads
"Undone in revision n.", with "Redo can restore it." while **Redo** can. Only
a change set the assistant proposed has a badge, **Assistant**. A long change
set shows
its first lines and **Show n more**. **Load older revisions** reads the next
50.

![The History tab with Changes in effect chosen: the tab's description, the Change history (5) header, a line on what Changes in effect and All entries list, and the one change in effect, Opened the draft on v5, at revision 0, with its author (replaced with a placeholder here) and its time](images/ontologies/designer-history.png)

### Large ontologies

Above 150 classes the graph shows one class and its neighbours up to two steps
away, starting with the most connected class, and says so above the graph:
"This draft has more than 150 classes, so the graph shows one class and its
neighbours. Use Find a class to move around.", and, until you focus on another
class, "It starts on the class linked to the most other classes." Use
**Find a class**, or double-click a class, to move around. For an ontology of 150 classes or fewer,
**Show all classes** goes back to the whole graph.

The graph keeps class names readable: as you zoom out, classes are drawn
larger, up to twice their size. A graph too large to show whole at that size
opens around the selected class or the class you focused on, else around its
most connected class or its middle; the minimap shows the rest, and the
fit-view control shows the whole graph.

### Updating to the latest version

If another version is published after you opened the draft, Accept is disabled,
and its tooltip says "A newer version was published. Update to the latest
version first." The page shows **A newer version was published**: "v7 was
published after this draft started. Update the draft to v7 to keep your
changes on top of it. Accept is off until you update.", with an **Update to the
latest version** button: the proposal is merged onto the newest version again
and your changes are replayed on it. After the ontology is deleted, the alert
says instead "This draft no longer starts from Latest. Update the draft to keep
your changes. Accept is off until you update." The Accept dialog can find
this out too: if it learns of a newer version that the page has not seen yet,
it says **Update to the latest version first** and the same banner appears
behind it. A change that no longer applies (for example, a class the new
version already has) is listed in **Some changes do not apply to the newest
version**. A change that refers to a term created by a change you skip, or by
one that does not apply, is listed with it. They all start ticked, and **Update
without the checked changes** leaves them out and replays the rest. **History**
lists the update as **Updated to v*N***. Right after it, one Undo takes back all
replayed changes at once.

### Datatype issues

A malformed datatype name, such as `xsd:datetime` instead of `xsd:dateTime`, is
found in the draft just as in any proposal: by **Actions** › **Validate** on the
proposal page and by the check that runs when you accept from that page.
**Repair** rewrites the name in the draft, in its ontology and in its mappings,
as one new revision.
It appears in **History**, and Undo takes it back. **Repair & accept** repairs
the draft and then accepts the revision the repair wrote. If someone changed the
draft in the meantime, nothing is repaired and the draft reloads. A repair that
would give a mapped attribute another datatype than its column's is refused with
the column's name and datatype, and nothing is repaired. A column typed with
another malformed name for the same datatype, such as `xsd:timestamp` for
`xsd:dateTime`, counts as that datatype and is repaired too. As a
property's datatype, the Ontology designer accepts the common XSD datatypes
(strings, numbers, dates and times, binary, URIs and names), spelled exactly:
`xsd:dateTime`, not `xsd:datetime`. It also accepts `rdfs:Literal`,
`rdf:langString` and `rdf:PlainLiteral`. `xsd:ID`, `xsd:IDREF`, `xsd:IDREFS`,
`xsd:ENTITY`, `xsd:ENTITIES`, `xsd:NMTOKENS`, `xsd:NOTATION` and the abstract
`xsd:anyType`, `xsd:anySimpleType` and `xsd:anyAtomicType` are not accepted.
Accepting from the Ontology designer does not run this check.

### Accepting

**Accept** opens **Publish as v7**, named after the version the accept
publishes (**Publish as the next version** while the console has not read the
newest version yet), with the draft's revision below it. Its button says the same:
**Accept and publish as v7**, or **Accept and publish** while the number is
unknown. The button reads the newest version again before it starts the
accept. When another accept took the number meanwhile, the dialog reads its
preview again: if that accept published the version, it asks you to update the
draft first; if it only reserved the number, the dialog names the next one, says
so, and waits for you to choose the button again. An accept that takes the
number after that read, before yours starts, still makes yours publish the next
number. "Deploy immediately" is fixed while the accept starts. The dialog says
"Accepting publishes v7: Latest (v6) plus this proposal's changes. This is
true even if an older version is active.", and counts the terms added, changed
and removed compared with the version the draft was built on. When the
namespace has competency questions, it also counts those this draft answers,
as in "2 of 3 competency questions answerable": a question counts when its
latest check on this draft can answer or express it (**Can answer** or **Can
express, no data**, as a draft holds no data rows), and a line below gives each
result's count, questions not checked on this draft included. Below that, the
most serious consequence comes first: the governed metrics that link to removed
classes (**Governed metrics this version breaks**; an automatic deploy is held
until you deploy the version from its page and acknowledge them); the mapped
classes, attributes and relationships the draft deletes, with their tables or
column (**Removed from structured queries**); the removed classes and
properties; the renamed or merged classes (**Renamed or merged**); and the
added or changed terms that structured queries cannot answer (**Not answered by
structured queries**), with any class an edit to another term leaves unanswered
(a parent that a mapped class no longer sits below), and any attribute or
relationship that the version the draft was built on maps and the draft no
longer does, which the diff does not name (one whose column a re-induction after
a re-scan no longer maps, for example).
Both structured-query headings have the info icon that says what structured
queries are.
The next version is the draft exactly as shown, so
deleted and renamed terms are gone from it,
and the version's diff lists them. Accepting a proposal that was never opened in
the Ontology designer still merges it onto the newest version as before.

![The Accept dialog, headed Publish as v6 with Draft revision 4 under it: accepting publishes v6, Latest (v5) plus this proposal's changes, even if an older version is active; compared with v5, 0 added, 23 changed and 0 removed terms; seven classes are listed as not answered by structured queries; and Deploy immediately is checked, with a line that says what it does and a link to the Versions tab](images/ontologies/designer-accept.png)

After **Accept**, one message below the page's title follows the new version
through its publication and then its deployment, one line each. The version's
name, such as **v6**, opens the version's page, and the deployment's line has
**View versions** once the deployment has started. When the version is
deployed, that line adds "Database queries use this version within a few
minutes." With **Deploy immediately** cleared, or when the deployment is held,
the message is one sentence instead, in which the version's name opens its page
too and **Ontology › Induction › Versions** is a link to the Versions tab. When
the console cannot tell within 30 seconds whether the deployment started, the
message says that it was requested, with the link to the Versions tab. The
message follows the deployment for up to 10 minutes; past that, its line says
that the deployment is still running. Dismissing the message stops it following
the accept.

If the draft is accepted first, in another tab or by someone else, your accept
does not run. The page says "This draft was accepted first in another tab or by
someone else, so this accept did not run. The page shows that accept's result
when it ends.", shows the draft read-only while that accept runs, and then shows
the version it published ("This proposal was accepted as v6. The draft can't be
changed.", with **View v6**), or why it failed, with the draft back in review.
The proposal page says the same in an information alert and follows that accept.

An accept whose draft names a table, or reads a column, that the approved source
catalog does not have fails with a message that names them, for example
"Mapped column(s) customer.home_state are not in the approved source catalog
(removed by a re-scan, or not approved). Re-induce the source and accept its
proposal, or delete the attribute or class that reads them in the Ontology
designer, then accept again." When tables are missing too, the message names
only the tables and begins "Mapped table(s)". **Compared with the data** on
the **Checks** tab lists both before you accept (see "Checking the draft"
above).

If a newer version exists when you accept from the proposal page, or is
published while the accept is running, the proposal page says **Update to the
latest version first** with a link to the Ontology designer: update the draft
to the latest version there, review it, and accept again.

!!! note "Limits in this release"
    The Ontology designer does not create new table mappings; database mappings
    come from induction. A class, attribute or relationship added in the draft
    therefore has no table mapping, and structured queries cannot answer it
    until its datasource is re-induced; the Checks tab and the Accept dialog
    list them. A class added as a parent of a mapped class, or as an equivalent
    of one, is the exception: structured queries answer it through that mapped
    class, and it is not listed. A class that itself states
    `owl:equivalentClass` to a class that is only answered that way is listed,
    because that hop reaches only a mapped class. A class or property renamed
    in the draft loses the compiled constraints (SHACL shapes) of its old IRI.

### What structured queries answer after an edit

Structured queries (Tier 2: SPARQL through the VKG, and NL-to-SQL) read the
tables the version's mappings name. Once the accepted draft is deployed and the
VKG has loaded it:

- **A class you added**, a subclass included, has no table mapping, so
  structured queries do not offer it. A class a mapped class reaches, by going up
  `rdfs:subClassOf` and across `owl:equivalentClass` at any depth, is answered
  through that mapped class instead, and so is a class that itself states
  `owl:equivalentClass` to a mapped class; neither is listed. The hop the other
  way round reaches only a mapped class: a class that states
  `owl:equivalentClass` to a class that is itself only answered that way is
  listed.
- **An attribute or relationship you added** to a mapped class, or a
  relationship you added from another class into a mapped class, has no column
  or join behind it. The deploy marks it unmapped, and structured queries leave
  it out (see "Mapped classes and Tier-2 answerability" below).
- **A question about one of these terms**, or about a term you deleted, is not
  answered from the closest table or column (every client for "the gold loyalty
  tier", say). Structured queries are told the terms no table maps that hang off
  the mapped classes (the attributes and relationships you added, and the
  classes you added below a mapped class or at either end of such a
  relationship) and decline such a question, so it goes on to the documents
  (Tier 3). The rule comes with that list, so when the version lists nothing it
  covers neither a class you added with no link to a mapped class nor a term you
  deleted. Whether a question is about such a term is the model's call. A measure
  that no column holds and that is not on the list, one you deleted say, gets a
  refusal row instead, whether the version lists anything or not; the refusal goes
  on to the documents only when the namespace has document sources (see "Tier 2"
  in [Serve](serve.md)).
- **A new label** on a mapped class or attribute does not rename its table or
  column. The deploy records the table and column names from the mappings, and
  NL-to-SQL keeps writing those names; the new label goes along as a synonym of
  the table or a hint on the column. A class mapped from more than one table is
  still described by its labels.
- **A new IRI** for a mapped class or property replaces the old one in its
  mappings too, so structured queries keep answering it. When its table is induced again
  later, accepting that proposal (or opening it in the Ontology designer) keeps
  the IRI you chose and maps the re-induced table to it, so the inducer's IRI
  does not come back beside it. This does not hold for a class that is also
  mapped from a table the new induction leaves out, such as one you merged with
  another table's class: the re-induced table brings its own class back. Nor
  does it hold for a term that was new in the accept that changed its IRI, for
  example in a namespace's first version from the designer: no earlier version
  had the inducer's IRI, so the re-induced table brings the inducer's term back
  with its mapping. Nor does it hold once the ontology has been deleted: the
  next accept has no earlier version to keep the IRI from (see "Curating an
  ontology: re-induce and re-accept" above).
- **Deleting a mapped class** removes its table mapping and the joins into it.
- **A domain or range moved up to a parent** of its mapped class (allowed, with
  a warning) moves the property in SPARQL through the VKG, which then offers it
  on the parent. NL-to-SQL keeps the column or join on the table the mapping
  reads: the deploy records which class that is. Deleting that parent later
  puts the property back on its mapped class.
- **An edit that contradicts a mapping** is refused when you make it (see
  "Editing" above).

### Via the API

See **OpenStudioDraft**, **GetStudioDraft**, **GetStudioGraph**,
**GetStudioTerm**, **SearchStudioTerms**, **ApplyStudioChanges**,
**UndoStudioChange**, **RedoStudioChange**, **ListStudioHistory**,
**RebaseStudioDraft** and **GetStudioAcceptPreview** in the
[API Reference](#/api-reference), and for the assistant **SendStudioMessage**,
**ListStudioEvents**, **ListStudioChangeSets**, **PreviewStudioChangeSet**,
**ApplyStudioChangeSet** and **DiscardStudioChangeSet**, and for checks and
queries **GetStudioChecks**, **RunStudioQuery**, **ListStudioQuestions**,
**PutStudioQuestion**, **DeleteStudioQuestion**, **CheckStudioQuestion**,
**SuggestStudioQuestions** and the data layer's **RunSparqlQuery**. Reading,
checking and running a query need `viewOntology` (**RunSparqlQuery** needs
`query` too, and returns the SQL it ran, `executedSql`, only to a caller who also
holds `viewSource`); opening, every change, sending a message, applying or
discarding a change set, and saving, deleting, checking or suggesting questions
need `manageOntology`. Every change names the
revision it was made against (`expectedRevision`) and answers with the new one;
accepting a proposal open in the Ontology designer, and repairing its datatypes,
also need `expectedRevision`. A proposal that is no longer in review refuses
every change (409 `ProposalNotEditable`). So does an accept that another
accept, a reject or a cancel overtook while it ran: its `detail.status` names
the proposal's status, and with `accepting`, GetProposal shows the other
accept's result once it ends. A 409 `DraftConflict` means that a change landed
first while the proposal is still in review.

The `turn_ended` event of a turn that ended early carries a `messageCode` next
to its English `message`: `TURN_LIMITED`, `MESSAGE_BLOCKED` or
`QUESTION_BLOCKED` for a turn that ended `limited`, and `TURN_FAILED` or
`TURN_STOPPED` for one that `failed`. A tool result the content filter
withheld has a `tool_result` event with the status `error` and the summary
`withheld by the content filter`, or `withheld: too large to screen` for one
over 91,000 characters. The `tables` section of GetStudioChecks lists
mapped columns the approved source catalog does not have in `missingColumns`,
each a `table`, a `column` and the `iris` of the terms that read it. A 502
`QueryFailed` of RunStudioQuery says only that the graph database could not run
the query, or ran out of memory for it, and never names the database's own
error.

Through the REST API, the API's web application firewall refuses a request
body over 8 KB with a bare 403 before the service sees it, so send a larger
change set in several requests, and shorten a longer message or query; the
console checks the size before it sends.

## Re-scanning and re-induction

Connected database sources can be **re-scanned** to pick up schema changes, and a re-scan goes through steward review before it is applied (see [Reviewing a Re-scan](sources.md#reviewing-a-re-scan-rescan_review)). An induction reflects the source schema **at the time it was induced**, so once a source is re-scanned, an earlier induction can fall out of date. Nothing re-induces on its own: to bring the ontology up to date, induce the source again and accept the new proposal. While a source that the namespace's mapping reads waits for its re-scan review, every accept in the namespace fails (see "From one version to the next" above). Once a re-scan that removed a mapped column is approved, an accept whose mapping still reads the column fails too, and the Versions tab warns while the active version maps it. Console queries that read the column are refused as soon as the source no longer has it (see "The Versions tab" and "Querying" above).

The **Induction** page shows a warning naming any approved database source whose re-scan was approved after its newest induction. There are two cases:

- **The accepted ontology is out of date**: the source's newest induction was accepted before the re-scan. Induce the source again, and open the new proposal in the Ontology designer before you accept it. Accepting merges the re-induction onto the newest version. The class of a table dropped at the source stays, but a default (**Table to Ontology**) re-induction removes the table's mapping, so structured queries stop answering the class. A label that was changed gets the table or column name added next to it, and classes you deleted or merged in the designer come back (see "Curating an ontology: re-induce and re-accept" above). In the designer, delete the classes of the dropped tables and check the rest, then accept: the draft is published exactly as it is. **Delete ontology** is the full reset instead: it removes the classes of every source, retires all versions and discards every designer edit (see "Deleting ontologies" below).
- **A pending induction predates the re-scan**: a proposal is still in review (pending, updated, or after a failed accept), but the source was re-scanned after that induction started, so the proposal was built on the older schema. A new induction is refused until that proposal is accepted, rejected or cancelled. Cancel it (**Cancel proposal**, under **Actions** on its page), then induce the source again and accept the new proposal. A cancelled proposal's draft, if it has one, stays readable but can no longer be edited or accepted.

The warning compares the source's newest induction that is accepted or still in review with its newest approved re-scan. A rejected re-scan restores the source as it was, so it does not count. The warning clears once you induce the source again, and it stays clear while that proposal is in review, also after you change it in the Ontology designer. It does not clear when inducing again creates no proposal because the structure is unchanged (see the warning in "Curating an ontology: re-induce and re-accept" above). A source that was never induced is never flagged.

## Induction Job Status and Troubleshooting

Induction runs **asynchronously**. When you trigger it (via **Start induction** or the **StartInduction** operation), Context Ontology Accelerator returns a job that moves through several in-progress stages before reaching one of two terminal states:

| Status | Meaning |
|--------|---------|
| `pending` | Queued, not yet started. |
| *in-progress* (`fetching_metadata`, `matching`, `building_ontology`, `storing`, …) | The job is running through its stages. Unstructured runs report their own stage names. |
| `running` | A document-to-table bridge job is in progress (see [Bridging documents to tables](#bridging-documents-to-tables)). |
| `completed` | Success — a proposal is ready to review and accept. A bridge job also reports what it proposes in `bridgeReport`; there is no proposal on a dry run or when nothing would change. |
| `failed` | No proposal was produced; check the job's `error` field. |

### Why a job fails

- **Grounding can't reach OpenSearch (the vector search backend).** The most common cause: the grounding step hits a transport error against OpenSearch — throttling (`429`), a `5xx`, or a connection/timeout — that persists after automatic retries. Transient OpenSearch errors are retried automatically (6 attempts with increasing backoff), so most blips never surface as a failure.
- **Data or configuration problems** — for example, no tables were found in the selected database sources.

### Fail-loud reliability guarantee

A failed job means the ontology was **not** silently degraded. If grounding cannot complete, the system refuses to hand back an ontology with missing grounding — which would look like a legitimately all-novel schema, with no signal that anything went wrong — and fails the job instead. A `failed` status is a clear, honest signal, not a misleading result.

### Checking status and re-running

Poll the job returned by **StartInduction** to see its current status; on failure, the `error` field names the failure type, so you can tell a transient outage from a configuration problem. See **StartInduction** in the [API Reference](#/api-reference) for the request/response schema.

- **Failed on a transient OpenSearch error?** Just re-run the induction — the error is often gone on retry.
- **Failed on a data or configuration problem?** Fix the source selection or configuration first (e.g. make sure the selected sources actually contain tables), then re-run.

## Deleting ontologies

Deleting an ontology removes its named graph triples from Neptune, its vector
embeddings from the search index, and its registry entry. The delete runs
asynchronously: the ontology stays listed as **Delete in progress** until the
graph, the embeddings and the proposals tied to it are actually clean, then the
row disappears. Deleting an
ontology also removes the proposals tied to it (those that fed into it and those
grounded against it), with their Ontology designer drafts. Deleting the
induced ontology also stops serving it and retires its versions (see "Ontology
versions" above). If a delete fails, the
row says so and **Delete** stays available, so you can retry it. While a delete
runs, uploading an ontology file to the namespace is refused; upload it again
once the delete has finished. If a delete stopped before it finished, uploads
of other ontologies wait up to 30 minutes, and an upload of that ontology does
not go through until you delete it again. When the stopped delete left the
ontology unlisted, so there is no **Delete** to choose, the upload runs that
delete again itself; upload the ontology again once it has finished. A failed
delete of a reference ontology can be retried while an induced ontology exists:
it finishes when it had already removed the ontology's graph, and is refused
when it had not. An upload of an ontology that another
upload of it is still loading is refused too; upload it again once that one has
finished. An upload that stopped unexpectedly is reported failed after six
hours; delete the ontology, then upload it again.

For the namespace's versions, deleting the induced ontology means:

- No version is active any more. The versions stay in the list, marked
  **Retired**, and cannot be deployed. Nothing is served until a new proposal
  is accepted and deployed.
- The next accepted proposal publishes the next number with no base: after
  v3, it is v4, whose changes the Versions tab shows as **First version**,
  and its **Changes** tab lists every term as added.
- Nothing of the deleted ontology carries over to that version: neither the
  edits made in the Ontology designer nor the classes other sources accepted
  into it. Induce and accept those sources again.
- A proposal still in review keeps its Ontology designer draft, but the draft
  was built on a version that is now retired, so **Accept** stays off until
  you update it to the latest version. The update rebuilds the draft from the
  proposal alone and replays your edits on it (see "Updating to the latest
  version" above).

The **Delete ontology** dialog of the induced ontology says this before you
type `delete` to confirm: "Deleting the ontology retires all its versions.
They stay in the list but can't be deployed. Nothing is served until a new
proposal is accepted and deployed. The next proposal you accept starts a new
history, numbered on from the newest version. Any other open Ontology
designer draft has to be updated before you can accept it."

Each API request deletes one ontology, named by its full IRI in the
`ontology_id` query parameter. A request with a missing, empty or blank
`ontology_id`, or one that sends `ontologyId`, is rejected with `400`. To remove every ontology
in a namespace, delete the namespace (see
[Deleting a Namespace](namespaces.md#deleting-a-namespace)).

Deleting the last ontology in a namespace also stops applying that namespace's
published rules, because they were written against its classes. Your rules are
kept; publish them again from the Rules page once a new ontology is in place. If
another ontology's delete failed and it is still listed, the rules stay applied.

**Reversibility depends on the ontology type:**

- **Foundational** (curated references such as FIBO or Schema.org, loaded from
  the catalog): removal is **reversible** — you can re-load the same ontology
  from the catalog afterward if you need it again.
- **Uploaded** (your own OWL/Turtle/RDF file) and **induced** (auto-generated
  from your data): removal is **permanent** — this is your own content and
  cannot be recovered. Re-creating it means uploading the file again or
  re-running induction.

**Dependency guard.** While any **induced** ontology exists in the namespace,
you cannot delete a **non-induced** (foundational or uploaded) ontology — the
induced ontology is derived from and grounded against those references, so
removing one out from under it would leave it dangling. The API rejects this
with `409 Conflict`, and the UI disables the **Delete** action on those rows
(with an explanation) rather than letting you click into an error. Deleting an
**induced** ontology itself is always allowed (it excludes itself from the
check). To resolve a blocked delete: first delete the induced ontology (or
ontologies) that depend on the reference, then delete the reference.

**Upload in progress.** While an upload of the ontology is running, or may
still start, its delete is refused with `409 Conflict`; delete it once the
upload has finished.

**Where each Delete lives in the web app:**

- **Foundational / uploaded** — **Induction** page → **Reference ontologies**
  tab → the row's **Delete** action.
- **Induced** — **Explorer** → **Ontologies** tab → open the ontology → **Delete
  ontology**. (Induced ontologies aren't listed on the Induction page, so this is
  the path to use when the guard above tells you to remove one first.)

## Validating and repairing datatype issues

Before you accept a proposal, **Validate** (under **Actions** on the proposal
page) runs consistency and quality checks on it. One of those checks looks at
the **datatype names** on your properties.

Some datatype tokens are *malformed* — a mis-cased XSD type (`xsd:datetime` with a
lowercase "t" instead of the correct `xsd:dateTime`) or a SQL-style alias that
isn't a real XSD type (`xsd:varchar`, which should be `xsd:string`). These usually
come from hand-editing a proposal's Turtle or uploading an ontology authored
elsewhere — induction itself always emits valid types.

**Editing a proposal keeps your Turtle exactly as you wrote it.** The system no
longer silently rewrites datatype tokens when you save — your ontology is your
data. Instead, when malformed tokens are present, Validate surfaces them as a
`MALFORMED_DATATYPE_TOKENS` finding (a non-blocking warning) that lists each one
and the correctly-spelled type it would become.

**Repairing is a one-click, opt-in action.** The finding shows a **Repair** button;
clicking it previews the exact changes (e.g. `datetime → dateTime`, and how many
properties are affected) and, on confirm, rewrites the tokens in your saved
ontology. Nothing changes until you consent.

**Repair is recommended but optional.** Your queries work either way — when a
proposal is accepted, the copy served to the query engine is automatically
normalized, so malformed tokens never break querying. Repairing matters for
*consistency*: it keeps your **saved** ontology (and anything you download from it)
spelled the same as what actually gets served. If you accept a proposal that still
has unrepaired tokens, you'll get a confirmation prompt first: you can repair then,
or accept as-is. For a proposal not open in the Ontology designer, that prompt also
holds **Deploy immediately**.

## Mapped classes and Tier-2 answerability

Not every class in an ontology can answer a **structured** query. Only classes
backed by a real SQL table can — Context Ontology Accelerator marks these as **mapped**.

- **What makes a class "mapped"?** A class is mapped when it is the target of an
  R2RML mapping (the `rr:class` of a TriplesMap) — i.e. it corresponds to a real
  table/view in a data source and is therefore SQL-queryable. Classes from
  **document (unstructured) induction** or from a **loaded foundational ontology**
  (e.g. FIBO, Schema.org) have no table behind them and are **unmapped**.
- **Why it matters:** the structured-query path (Tier 2 — NL→SPARQL via the VKG,
  and NL→SQL) is filtered to **mapped** classes only. This stops the system from
  authoring a query against a class that has no data behind it (which would
  return nothing). Unmapped classes still power Tier-3 knowledge retrieval and
  graph traversal — they're only excluded from structured queries.
- **A namespace with no mapped class gets no Tier 2 answer.** If the namespace
  has only document sources, or its structured induction proposal has not been
  accepted yet, Tier 2 finds no tables and the question is answered from Tier 3.
  Accept the structured induction proposal to enable Tier 2. A namespace built
  before v0.1.0 (2026-07-31) gets its markers back when a version is deployed
  (its first accept after the update publishes v2 and, by default, deploys it),
  or with a fresh structured induction or a new namespace: re-accepting an
  already-accepted proposal does not add the marker.
- **Uploaded ontologies (no R2RML).** Their classes are not mapped. When a
  namespace has no mapped class, NL→SQL searches the classes of its uploaded
  (`user_created` or `user_uploaded`) ontologies instead, so a top-down ontology describing your
  tables still works. Upload an ontology of concepts with no tables behind them
  as `foundational` so NL→SQL does not treat its classes as tables.
- **Graph-backed classes (`coa_import:dataSourceName`).** A class can instead be
  answered by a graph (`RDF_SPARQL`) source. Give it
  `coa_import:dataSourceName "<source name>"` in the uploaded ontology (example in
  [Binding an ontology to the source](sources.md#binding-an-ontology-to-the-source)).
  On upload the name is resolved to the source and the directive itself is not
  stored. A class is answered by exactly one backend, so the upload is rejected with
  **422** when the name does not match exactly one graph source in the namespace,
  when a class names more than one source, when the directive is not on a named
  `owl:Class`, or when the class is already mapped by R2RML
  (`graph_source_conflicts_r2rml`). An R2RML import of a class already bound to a
  graph source is rejected the same way (`r2rml_conflicts_graph_source`). Only an
  upload binds a class this way: accepting a proposal whose ontology carries the
  directive fails (`accept_failed`), and so does opening it in the Ontology designer.
- **Attributes and relationships need a mapping too.** An attribute or
  relationship (an `owl:DatatypeProperty` or `owl:ObjectProperty`) of a mapped
  class that no R2RML mapping maps (for example one added in the Ontology
  designer, with no column or join behind it) is marked unmapped when its version
  is deployed. So is a relationship from another class into a
  mapped class that no mapping maps, because the NL-to-SQL foreign-key walk
  follows a relationship from either end. Structured queries leave them out:
  neither query writer is offered them, and a generated SPARQL query that names
  one goes back to the writer as naming an unknown term. A class bound to a graph
  source is not affected: the marker comes from the R2RML alone, so the
  `nl_to_sparql` engine is still offered such an attribute on that class. A
  namespace deployed
  before properties were marked keeps every property.
- **A question about an unmapped term goes to the documents.** Leaving a term out
  is not enough: asked about it, a writer that had never seen it answered from
  the closest table or column. So both writers are also told the terms no table
  maps (unmapped attributes and relationships, and the unmapped classes of induced
  ontologies that are below a mapped class or at either end of such a
  relationship, other than a parent of a mapped class or one named like a mapped
  class or column), and decline a question about one, which then goes on to
  Tier 3. See the `strategy` notes in [Serve](serve.md).
- **Tables and columns keep their names.** The deploy also records the table a
  mapped class is read from and the column a mapped attribute is read from
  (`coa:physicalName`, when the class reads one table and the attribute one
  column). The NL-to-SQL class documents and the foreign-key walk name tables
  and columns by it, so a label edited in the Ontology designer never renames
  what the SQL writer uses; the label goes along as a synonym or a hint. When
  the domain or range of a mapped attribute or relationship is not the class its
  mapping reads it from or joins it to (it was moved up to a parent), the deploy
  records that class (`coa:mappedDomain`, `coa:mappedRange`), and NL-to-SQL
  places the column or join there.
- **How to tell:** `GET /graph/class` returns an **`is_mapped`** boolean per
  class. `true` means R2RML-backed and eligible for Tier 2; `false`/absent means
  it is not.
- **Trust boundary:** `is_mapped` is **server-derived** from the R2RML mapping
  when a version is deployed (and at ingest). It cannot be set by uploading an
  ontology that asserts the marker itself: any caller-supplied `coa:isMapped` or
  `coa:physicalName` triple is stripped from an uploaded ontology and from a
  proposal before it is published, so the flag always reflects a genuine SQL
  mapping.

## Business vocabulary review

An induction proposal can carry a preferred business term and several observed
variants for the same class or property. Select a class in **Proposed classes**
on the proposal detail page; its side panel lists, under **Business
vocabulary**, the labels of that class and of its own properties:

- the preferred label is `rdfs:label`, which induction writes and the rest of
  the console shows. If a term also has `skos:prefLabel`, the panel treats
  `skos:prefLabel` as the preferred label and edits only that; the class list,
  the graph and Tier 2 keep using `rdfs:label`;
- spelling, abbreviation, and business-language variants use `skos:altLabel`;
- each label can carry a BCP 47 language tag such as `ja` or `en`. Tags compare
  case-insensitively and are stored lowercased, so `en-US` and `en-us` are the
  same language, and each language has at most one preferred label. The panel
  checks a tag against the Turtle `LANGTAG` syntax only and keeps it as typed
  apart from case, so `iw` is not rewritten to `he` and a private-use tag such
  as `x-foo` is accepted.

Topics (`skos:Concept`) and properties that no class lists are not shown. Edit
those in the proposal's Turtle.

The actions are:

| Action | Use it when |
|--------|-------------|
| **Edit** | The induced preferred label is wrong or awkward |
| **Add language** | The term needs a preferred label in another language |
| **Make preferred** | A variant is the term people actually use. The old preferred label for that language becomes a variant |
| **Add variant** | Induction missed a synonym |
| **Reject** | The variant is not a synonym |

These edits change the proposal Turtle, not the physical source. A Japanese
preferred label such as `解約` and a variant such as `顧客離脱` can sit on the
same class while table and column identifiers remain unchanged. Save the
proposal after reviewing the vocabulary, then validate and accept it as usual.

Review the vocabulary and save it before you open the proposal in the Ontology
designer. Once the proposal is open in the designer, this panel is read-only
and shows the proposal on this page, not the draft. The designer has no action
that adds, rejects or promotes a variant. Merging two classes there does change
them: the other class's labels become variants of the class you keep.

Edits apply to this proposal only. A re-induction builds a new proposal from
the source metadata, without these edits. Accepting it replaces
`skos:altLabel` (see "Curating an ontology: re-induce and re-accept" above), so
a variant added here is lost and a rejected one comes back. `rdfs:label` is not
replaced: an edited preferred label stays in the ontology, and the re-induced
label is added next to it. The class then has two `rdfs:label` values, and
which one a query uses is not guaranteed. To keep a synonym, add it to the source metadata
(see [Editing Metadata as a Steward](sources.md#editing-metadata-as-a-steward)).

Accepted variants are stored as `skos:altLabel`. Once the version the accept
publishes is deployed (the accept deploys it unless you clear
**Deploy immediately** or the deployment is held; see "Ontology versions"
above), they reach Tier 2 the same way source synonyms do (see
[Where Each Reviewed Field Is Used](sources.md#where-each-reviewed-field-is-used)):
they are embedded with the class that Tier 2 uses to find a question's tables,
and passed to the model as synonyms. There is no exact lookup from a variant to
its class yet, so a question using `顧客離脱` is not guaranteed to find the
class whose preferred Japanese label is `解約`.

## How Ontologies Power Queries

Once an ontology is ingested:

1. **Tier 2 (structured queries — NL-to-SPARQL / NL-to-SQL)**: The ontology provides semantic context for translating natural language into SPARQL/SQL. The VKG (Virtual Knowledge Graph) uses the ontology to map between the conceptual model and the physical database schema. **Only mapped classes** (see above) are exposed to this path.

2. **Tier 3 (Knowledge Retrieval)**: The Neptune knowledge graph stores ontology entities as nodes. Semantic search and graph traversal use these to find relevant context for answers.

3. **Embeddings**: Ontology classes and properties are embedded in OpenSearch for vector similarity search, enabling the system to match natural language queries to the right concepts.

## Viewing Ontologies

The web app separates *starting* ontology work from *browsing* what already exists:

- The **Induction** page is where you start an induction run, review and accept
  proposals, and manage the reference ontologies (foundational + uploaded) used
  for grounding.
- The **Explorer** page (reachable from Induction via **Open Explorer**) is where
  you browse what exists in the namespace. It has three tabs:
  - **Classes** — the class hierarchy, relationships, and properties, with an
    interactive graph view of the knowledge graph.
  - **Ontologies** — an inventory of every ontology in the namespace (induced,
    foundational, and uploaded), filterable by type.
  - **Inducted sources** — the data sources that have fed an induction run.

The Classes tab's graph view seeds with every class in the namespace on first
open (across all its ontologies) **plus each ontology's object-property
relationships**, so the initial picture matches the graph shown on an accepted
proposal's detail page rather than a class-only skeleton. A relationship is
drawn as an edge when the property declares an `rdfs:domain` and `rdfs:range`
that are both classes in the view — which is what the induction engine emits
for foreign-key and inferred relationships. (Some imported foundational
vocabularies describe their properties differently, so they may show as a
class hierarchy with few or no relationship edges; their classes still render
in full.)

Very large ontologies are bounded so layout and rendering stay responsive, and
the limit applies **per ontology** rather than to the namespace total:

- An ontology with **500 classes or fewer** renders in full, with its
  relationships.
- One above that is reduced to a bounded set (its largest-subtree root classes
  plus a capped number of descendants).
- Across the whole view, at most **1500** classes and **1000** relationship
  edges are drawn up front; ontologies are filled in induced-first, then
  smallest-first.

Because the limit is per ontology, loading a large reference ontology for
grounding (Schema.org, FIBO) reduces only *that* ontology — your induced
ontology keeps every class and relationship beside it. Anything not drawn up
front is still reachable through search and by selecting a node, which upgrades
it to the full class detail including all its relationships and attributes.

## Best Practices

- **Start with induction**: let Context Ontology Accelerator generate a baseline ontology from your sources, then refine
- **Pick the strategy by source kind**: `table_to_ontology` for databases you want to query with SQL, `unstructured_lexical_graph` for document collections you want to retrieve from
- **One ontology per domain**: keep ontologies focused on a single business domain. Spread ontologies across logically separated namespaces as needed.
