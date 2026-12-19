# Asking Questions

This page is for anyone who asks the system a question, a person in the Playground or an agent over REST, streaming or
MCP. It shows the questions Tier 1 answers exactly, how to read the answer, and what to do when a question is not
answered that way. How to define the segments and metrics a question names is in [Metrics](metrics.md); every option
of the query APIs is in [Serve](serve.md).

## Tier 1 first

Tier 1 reads a question against the namespace's governed metrics and segments. A deterministic matcher reads it by
fixed word rules; when that declines, the LLM matcher (on by default) may propose a reading, kept only when every part
of it is confirmed against the catalog. Either way the query is composed from the definitions; no model writes it.
Its answers have `tier: 1`. A question Tier 1 cannot read goes on to Tier 2 (a model writes SQL or SPARQL) and then
Tier 3 (an answer from documents); check `tier` to know which kind you got (see
[Resolution Tiers](serve.md#resolution-tiers)). On graph sources, Tier 1 is off by default (`serve_graph_tier1`); the
words it reads there and how many members each route reads are in [Graph Tier 1](serve.md#graph-tier-1).

## Worked examples

The examples on this page use a store namespace with a `customer` entity, a `city` dimension and a `big_spenders`
segment: customers whose total spending is over a number, 100 by default. The segment has a `vip` preset that raises
the number to 500. These are the answers it gave:

| Question | Answer | What it shows |
|---|---|---|
| How many big spenders? | 14 | A count of a segment, by its name |
| How many big spenders in Denver? | 4 | A filter on a dimension value |
| How many VIP big spenders? | 3 | A preset of the segment (over 500) |
| How many VIP big spenders in Denver? | 0 | Both together. Zero is an answer, not a decline |
| Give me 2 examples of big spenders | 2 customer ids, `partial: true` | Examples; `partial` says more members qualify |
| How many big spenders spent more than 50? | 20 | A stated threshold replaces the default 100 |
| How many customers spent more than 250? | 9 | "spent" is read as `big_spenders` (the rationale names it), and the threshold binds to it |

Each of these answers has `tier: 1`, `confidence.score` 1.0 and `confidence.rationale`
"Deterministic metric: big_spenders".

## Read the answer

| Field | What it tells you |
|---|---|
| `tier` | `1` governed (exact), `2` model-written SQL or SPARQL, `3` an answer from documents, `0` not from one tier: a follow-up question (when `clarification` is set), an answer composed from several parts (`subAnswers`, each with its own `tier`), or an outcome with no answer (`guardrailBlocked`, `outcomeCode` such as `NO_ANSWERING_SOURCE`) |
| `resultRows` | The rows. A count is one row, for example `[{"n": "14"}]`; values arrive as strings. Examples are one row per member, such as `[{"customer_id": "3"}, {"customer_id": "4"}]` |
| `confidence.rationale` | How it was read. A fragment metric: "Deterministic metric: big_spenders", or "\<stage\>, grounded and validated: big_spenders" when the LLM matcher read it. A governed segment answered by the metric service: "Deterministic: COA EvaluateMetrics", with "; the question was read by a language model" added when the LLM matcher read it (its score is then at most 0.9 by default) |
| `metadata.matchedBy`, `metadata.matcher` | Which matcher read the question: `spacy` (deterministic) or `llm`. A fragment metric's answer carries `matchedBy`; a governed segment's carries `matcher`. A plain metric matched by name carries neither |
| `partial` | `true` on examples when more members qualify than you asked for |
| `clarification` | Set when the system asks which meaning you meant (with `tier: 0`) |
| `metadata.governedRefusal` | Set on a Tier 2 or 3 answer when a governed definition matched but could not be evaluated (see below) |

A Tier 1 count from a fragment metric has no `synthesizedAnswer`; read the number from `resultRows`. Check for
`clarification` before you read `tier: 0` as an answer.

## The shape of a question

| You want | Ask | Words Tier 1 reads |
|---|---|---|
| A count | "How many big spenders?" | `how many`, `number of`, `count`, among others |
| Examples | "Give me 2 examples of big spenders" | `give me <N> examples of` |
| A filter | "How many big spenders in Denver?" | a value the catalog holds for a dimension |
| A grouping | "How many \<segment\> by \<dimension\>?" | `by`, `per` and a dimension the entity declares |
| A threshold | "How many big spenders spent more than 50?" | see [Thresholds](#thresholds) |

`N` in "give me N examples" is a number; an unclear quantity such as "five or six" or "0" is declined. The examples
come in a fixed order, not ranked by any score. Tier 1 answers an examples question only when the deterministic
matcher reads it; the LLM matcher never answers one.

## Name the segment

A segment or metric is picked by its name, a synonym or a trigger the author declared, not by a paraphrase. Use the
names the catalog shows (in the Playground's metric catalog, or the MCP `list_segments` and `get_metric_catalog`
tools; see [Agent Access](agent-access.md)).

A preset changes a segment; it does not pick one. "How many VIP big spenders?" applies the `vip` preset to
`big_spenders`, but in "How many VIP customers?" the deterministic matcher finds no segment for "VIP" to change and
declines it. Name the segment with the preset. A segment that takes a value is picked by the value, so there a preset
beside the value is enough ("customers who love reality"). The terms preset, trigger and fixed condition are defined
in [One Phrase, One Meaning](metrics.md#one-phrase-one-meaning).

## Thresholds

A segment's threshold is read from these words before the number: `over`, `above` and `more than` (greater than),
`under`, `below` and `less than` (less than), `at least` and `at most`. (A numeric dimension reads more forms, such as
"between 18 and 34".) A number binds to the segment the question names just before it, by its name or a synonym
("big spenders ... more than 50"). The rules:

- **Use the comparison the segment declares.** `big_spenders` compares "greater than", so "over 50" and "more than 50"
  are read, and "under 50" is declined. `at least` and `at most` bind only to a segment that declares that
  comparison. The comparison is part of the segment's definition in the catalog.
- **Write a bare number.** "over 40%", "over 50 dollars", "over 50 percent" and a negative number are declined. Write
  decimals with a leading zero ("0.5").
- **No noun or unit after the number.** "with more than 6 orders" is declined: a noun after the number may count
  something the segment does not compare.
- **One value per segment.** A preset and a stated number both set the threshold, so "How many VIP big spenders who
  spent over 50?" is declined. Ask for one of the two.
- **Name what is compared.** A number alone, with no segment or dimension named, is never assumed to mean the only
  numeric column.

A question the deterministic matcher declines can still be read by the LLM matcher, which is on by default
([Tier-1 LLM matcher](deploying.md#tier-1-llm-matcher)); its answers show `llm` as the matcher. A question neither
reads goes to Tier 2.

## Follow-up questions

Ask a full question each time. A complete question is answered as you typed it, even after earlier turns. A short
follow-up that depends on the previous question ("In Denver?") is read together with it only inside a session. The
Playground keeps one. On the streaming endpoint and the MCP `query` tool, send `startSession: true` with the first
question and pass the returned `sessionId` back with each follow-up ([Agent Access](agent-access.md#best-practices)).
REST has no sessions ([Sessions and Conversation History](serve.md#sessions-and-conversation-history)).

## When a question is not answered by Tier 1

| You see | What happened | What to do |
|---|---|---|
| `tier: 2` or `3` | Tier 1 did not read the question; a model answered it | Rephrase with the saved names and the words above, or accept the answer. Tier 3 answers have a lower confidence and may carry no number |
| `tier: 0` and `clarification` | The question has more than one meaning | Send one of `clarification.options[].query`, or reply with `answersClarification` ([Follow-up questions](serve.md#follow-up-questions)). With no person to answer, send `allowClarification: false` |
| `metadata.governedRefusal` | A governed definition matched, but the metric service refused the call; its `code` says why | `row_limit`: the result is larger than the route reads; ask for fewer members or a narrower segment. `out_of_bounds`: a number or a members bound is outside what the definition allows |
| HTTP 404 with `tierOverride: 1` | You pinned Tier 1 and it had no answer | The message says "No result for the requested tier (tierOverride=1)", and names the refusal code when a governed call was refused |

By default a refused governed call hands the question to Tier 2 and 3, and their answer carries `governedRefusal`. A
deployment can set the refusal policy to `answer` instead (the `governed_refusal_policy` CDK context,
`COA_GOVERNED_REFUSAL_POLICY` at runtime), and the refusal then is the answer.

To learn whether Tier 1 can answer a question at all, pin it with `tierOverride: 1`. The answer's `trace` lists the
steps that ran (such as `t1.metric_match` and `t1.execute`) with their status.

## For agents

1. Ask one full question per call. Send `allowClarification: false` when no person can answer a follow-up question.
2. If `clarification` is set, send one of `clarification.options[].query` with `answersClarification`.
3. If `tier` is 1, read the number from `resultRows`.
4. If `tier` is 0 with no `clarification`, read `synthesizedAnswer`; check `guardrailBlocked` and `outcomeCode`.
5. If `tier` is 2 or 3, or `metadata.governedRefusal` is set, rephrase once with the catalog's names (`list_segments`,
   `get_metric_catalog`); if that is not answered by Tier 1 either, treat the answer as unverified prose.
6. Never use a number from a Tier 2 or 3 answer as a governed count.

Phrasings that Tier 1 reads (see [The shape of a question](#the-shape-of-a-question) and [Thresholds](#thresholds)):

- "How many \<segment\>?"
- "How many \<segment\> in \<value\>?"
- "How many \<preset\> \<segment\>?"
- "Give me \<N\> examples of \<segment\>"
- "How many \<segment\> spent more than \<number\>?", with the comparison the segment declares

Avoid:

- a preset without its segment ("VIP customers");
- `$`, `%`, a unit or a noun after a number, and a decimal without its leading zero;
- a preset and a stated number for the same segment;
- a paraphrase of a segment or metric name;
- a follow-up fragment over REST, which has no session.
