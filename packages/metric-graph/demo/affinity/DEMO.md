# Affinity demo: several conditions in one call

**Run it:** from this folder, `python run_demo.py ../../src` (about 4 seconds, local RDFLib 7.2.1); rebuild the data,
catalog and expected answers with `python build.py`. It checks every number against `EXPECTED.json` and exits 0 only
if all match.

**Data.** 40 synthetic housemates. Each has a DMA and affinity scores between 0 and 1 for apps, brands, genres and
networks. All names are illustrative.

**Catalog.** Four parameterized segments, each taking a target and a minimum score: `appAffinity(app, minScore)`,
`brandAffinity(brand, minScore)`, `genreAffinity(genre, minScore)` and `networkAffinity(network, minScore)`. A score
must be strictly greater than the minimum. A fifth segment, `appAffinityAtLeast(app, minScore)`, uses `>=`.

## The calls

1. **One condition:** YouStream affinity above 0.8 gives 9 housemates.
2. **Three conditions, AND:** YouStream above 0.8 AND ChatGPT-ad brand above 0.0 AND YouStream TV above 0.8 gives
   4 housemates (H01, H02, H03, H04). H05 has an ad score of exactly 0.00 and H06 a YouStream score of exactly 0.80,
   so neither qualifies: the comparison is strict.
3. **Two conditions, OR:** SportsNet network above 0.7 OR sports genre above 0.9 gives 15 housemates.
4. **Count by DMA:** YouStream above 0.5 AND sports above 0.5, grouped by DMA:
   Hill Country 1, Lakeside 2, Metro East 1, Metro West 2.
5. **Nine conditions:** refused with `unsupported_composition` before any query runs. The ceiling is a configurable
   limit, 8 by default.
6. **Strict versus at least:** YouStream above 0.8 OR SportsNet above 0.8 counts 9 housemates; the same call with
   YouStream at least 0.8 counts 20, because many housemates score exactly 0.80. The declared comparison decides.

Each call prints its compiled SPARQL. Under AND every condition is one more pattern on the same housemate; under OR
each condition is one branch of a UNION, and a housemate is counted once.

## What this proves, and what it doesn't

- It proves that 1 to 8 conditions combine in one AND or OR group, that each condition only narrows or widens the set
  of housemates, and that the cap refuses a ninth condition with a typed code.
- It runs on local RDFLib only. The OR shape and calls with three or more conditions have not run on Neptune.
- Exclusion (NOT) is not part of this demo.
