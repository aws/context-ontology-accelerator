// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { formatStepDetail } from "./format-step-detail";
import { formatAppMessage } from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";

const jaTranslate: AppTranslate = (message, values) =>
  formatAppMessage("ja", message, values);

describe("formatStepDetail", () => {
  it("explains a Tier 2 statement refused for a privacy-masked value", () => {
    const detail = {
      reason: "guardrail_masked_literal",
      message: "The question contained a value the privacy filter masked.",
    };
    expect(formatStepDetail({ step: "t2.sql.failed", detail })).toBe(
      "A value in the question was masked by the privacy filter, so the SQL was not run.",
    );
    expect(
      formatStepDetail({ step: "t2.sql.failed", detail }, jaTranslate),
    ).toBe(
      "質問内の値がプライバシーフィルターでマスクされたため、SQL を実行しませんでした。",
    );
  });

  it("explains an Ontop no-mapping placeholder rejection in both languages", () => {
    const detail = {
      strategy: "ontop",
      reason: "degenerate_no_mapping",
      confidence: 0.9,
    };
    expect(formatStepDetail({ step: "t2.vkg.failed", detail })).toBe(
      "The query matched no mapping in the ontology, so it carried no data — trying another approach.",
    );
    expect(
      formatStepDetail({ step: "t2.vkg.failed", detail }, jaTranslate),
    ).toBe(
      "クエリがオントロジーのどのマッピングにも一致せず、データを含んでいなかったため、別の方法を試します。",
    );
  });

  it("says that a retried Ontop query read a column the source no longer has", () => {
    const detail = { reason: "retry also failed: query_column_missing" };
    // The retry line's own wording, then the code in words.
    expect(formatStepDetail({ step: "t2.vkg.retry", detail })).toMatch(
      /^Retry failed .+ a column the query reads is not in the source\.$/,
    );
    expect(
      formatStepDetail({ step: "t2.vkg.retry", detail }, jaTranslate),
    ).toMatch(
      /^再試行に失敗しました .+ クエリが読み取る列がソースにありません。$/,
    );
  });

  it("formats application-owned trace details in Japanese", () => {
    expect(
      formatStepDetail(
        {
          step: "t1.metric_match",
          detail: {
            metricName: "total_revenue",
            matchSource: "exact",
            confidence: 0.95,
          },
        },
        jaTranslate,
      ),
    ).toBe("total_revenue に解決しました（完全一致、信頼度 0.95）。");
    expect(
      formatStepDetail(
        { step: "t2.vkg.firewall", detail: { denied: false } },
        jaTranslate,
      ),
    ).toBe(
      "SQL ファイアウォールを通過しました — 安全な読み取り専用 SELECT です。",
    );
  });

  describe("returns fallback for missing/empty detail", () => {
    it("returns fallback when detail is undefined", () => {
      expect(
        formatStepDetail({ step: "t1.metric_match", detail: undefined }),
      ).toBe("Checked metric catalog.");
    });

    it("returns fallback when detail is null", () => {
      expect(formatStepDetail({ step: "t1.metric_match", detail: null })).toBe(
        "Checked metric catalog.",
      );
    });

    it("returns fallback when detail is empty object", () => {
      expect(formatStepDetail({ step: "t1.metric_match", detail: {} })).toBe(
        "Checked metric catalog.",
      );
    });

    it("returns empty string for unknown step with no detail", () => {
      expect(
        formatStepDetail({ step: "unknown_step", detail: undefined }),
      ).toBe("");
    });
  });

  describe("t1.metric_match formatter", () => {
    it("formats success with metricName, matchSource, confidence", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: {
          metricName: "loss_ratio",
          matchSource: "fuzzy",
          confidence: 0.92,
        },
      });
      expect(result).toBe("Resolved to loss_ratio (fuzzy, confidence 0.92).");
    });

    it("uses defaults for matchSource and confidence", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: {
          metricName: "claim_count",
        },
      });
      expect(result).toBe("Resolved to claim_count (exact, confidence 1).");
    });

    it("formats miss without echoing the query", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: {
          query: "total revenue",
        },
      });
      expect(result).toBe("No matching metric; routing to structured query.");
    });

    it("treats the {query_length} miss detail as a miss", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: { query_length: 53 },
      });
      expect(result).toBe("No matching metric; routing to structured query.");
    });

    it("names the qualifier Tier 1 could not apply", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: {
          metricName: "total_revenue",
          matchSource: "name",
          unhandledQualifier: "gold loyalty tier",
        },
      });
      expect(result).toBe(
        'Matched total_revenue but "gold loyalty tier" can\'t be applied to it; routing to structured query.',
      );
    });

    it("prefers the bypass wording over the resolved wording", () => {
      // A bypass detail carries metricName too (the metric that matched), but it
      // is NOT a resolution — the confidence branch must not win.
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: {
          metricName: "total_revenue",
          unhandledQualifier: "last quarter",
        },
      });
      expect(result).not.toContain("Resolved to");
      expect(result).toContain("last quarter");
    });

    it("falls back to a generic subject when the bypass omits metricName", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: {
          unhandledQualifier: "north region",
        },
      });
      expect(result).toBe(
        'Matched a metric but "north region" can\'t be applied to it; routing to structured query.',
      );
    });

    // The backend records match_count > 1 as a bare string ("3 metrics").
    it("explains the multi-metric bypass instead of showing the raw count", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: "3 metrics",
      });
      expect(result).toBe(
        "Question matched 3 metrics, so it is ambiguous for the single-metric path; routing to structured query.",
      );
    });

    it("pluralizes the count rather than interpolating it bare", () => {
      expect(
        formatStepDetail({ step: "t1.metric_match", detail: "1 metric" }),
      ).toBe(
        "Question matched 1 metric, so it is ambiguous for the single-metric path; routing to structured query.",
      );
      expect(
        formatStepDetail({ step: "t1.metric_match", detail: "1 metrics" }),
      ).toContain("matched 1 metric,");
    });

    it("leaves an unrelated string detail alone", () => {
      // Guard the regex: only "<n> metric(s)" is the bypass shape.
      expect(
        formatStepDetail({
          step: "t1.metric_match",
          detail: "3 metrics matched foo",
        }),
      ).toBe("3 metrics matched foo");
    });
  });

  describe("t2.sql.generate error humanization", () => {
    // The backend records this step's FAILURE detail as a bare string
    // (nl_to_sql/strategy.py records detail=err), not an object — so these
    // string cases are the ones that actually reach the UI in production.
    it("humanizes the retrieve_failed proxy error string as a fallthrough", () => {
      const result = formatStepDetail({
        step: "t2.sql.generate",
        detail: "retrieve_failed: Vector search proxy returned an error",
      });
      expect(result).toBe(
        "NL→SQL skipped (the search backend was unavailable); falling back to VKG.",
      );
    });

    it("humanizes the empty_sql error string via the code label", () => {
      const result = formatStepDetail({
        step: "t2.sql.generate",
        detail: "empty_sql",
      });
      expect(result).toBe(
        "NL→SQL skipped (the model returned no SQL); falling back to VKG.",
      );
    });

    it("humanizes an unmapped snake_case error string", () => {
      const result = formatStepDetail({
        step: "t2.sql.generate",
        detail: "generate_failed",
      });
      expect(result).toBe(
        "NL→SQL skipped (generate failed); falling back to VKG.",
      );
    });

    it("also humanizes the object error shape (defensive)", () => {
      const result = formatStepDetail({
        step: "t2.sql.generate",
        detail: {
          error: "retrieve_failed: Vector search proxy returned an error",
        },
      });
      expect(result).toBe(
        "NL→SQL skipped (the search backend was unavailable); falling back to VKG.",
      );
    });

    it("formats the success object shape (not the skipped copy)", () => {
      const result = formatStepDetail({
        step: "t2.sql.generate",
        detail: {
          confidence: 0.9,
          tables: ["claim", "policy"],
        },
      });
      expect(result).not.toContain("skipped");
      expect(result).toContain("0.9");
    });
  });

  describe("query.embed formatter", () => {
    it("formats success with dimensions", () => {
      const result = formatStepDetail({
        step: "query.embed",
        detail: { dimensions: 1536 },
      });
      expect(result).toBe("Embedded query (1536 dimensions).");
    });

    it("formats error with message", () => {
      const result = formatStepDetail({
        step: "query.embed",
        detail: {
          error: "ModelTimeout",
          message: "Embedding model timed out",
        },
      });
      expect(result).toBe("Embedding failed: Embedding model timed out");
    });

    it("formats error without message (uses error string)", () => {
      const result = formatStepDetail({
        step: "query.embed",
        detail: {
          error: "ServiceUnavailable",
        },
      });
      expect(result).toBe("Embedding failed: ServiceUnavailable");
    });
  });

  describe("t2.sql.vote formatter", () => {
    it("reports how many candidates agreed", () => {
      expect(
        formatStepDetail({ step: "t2.sql.vote", detail: { k: 3, votes: 2 } }),
      ).toBe("2 of 3 SQL candidates agreed on the result.");
    });

    it("explains a deadline skip", () => {
      expect(
        formatStepDetail({
          step: "t2.sql.vote",
          detail: { k: 3, skippedReason: "deadline" },
        }),
      ).toBe("Vote skipped: not enough time left before the deadline.");
    });

    it("translates the agreement summary", () => {
      expect(
        formatStepDetail(
          { step: "t2.sql.vote", detail: { k: 3, votes: 3 } },
          jaTranslate,
        ),
      ).toBe("3 件の SQL 候補のうち 3 件の結果が一致しました。");
    });
  });

  describe("t1.execute formatter", () => {
    it("formats with rowCount and table", () => {
      const result = formatStepDetail({
        step: "t1.execute",
        detail: {
          rowCount: 42,
          table: "claims",
        },
      });
      expect(result).toBe("42 row(s) returned from claims.");
    });

    it("appends truncated indicator", () => {
      const result = formatStepDetail({
        step: "t1.execute",
        detail: {
          rowCount: 1000,
          table: "policies",
          truncated: true,
        },
      });
      expect(result).toBe("1000 row(s) returned from policies. (truncated)");
    });

    it("uses defaults for missing fields", () => {
      const result = formatStepDetail({ step: "t1.execute", detail: {} });
      expect(result).toBe("0 row(s) returned.");
    });
  });

  describe("t2.strategy_selected formatter", () => {
    it("renders the chosen strategy with a friendly name", () => {
      expect(
        formatStepDetail({
          step: "t2.strategy_selected",
          detail: { strategy: "ontop" },
        }),
      ).toBe("Chose VKG (Ontop).");
      expect(
        formatStepDetail({
          step: "t2.strategy_selected",
          detail: { strategy: "nl_to_sql" },
        }),
      ).toBe("Chose NL→SQL.");
    });

    it("falls back gracefully for an unknown/absent strategy", () => {
      expect(
        formatStepDetail({ step: "t2.strategy_selected", detail: {} }),
      ).toBe("Strategy selected.");
    });
  });

  describe("table-list capping and error suppression", () => {
    it("caps a long table list to 5 with +N more", () => {
      const result = formatStepDetail({
        step: "t2.sql.generate",
        detail: {
          confidence: 0.2,
          tables: ["a", "b", "c", "d", "e", "f", "g"],
        },
      });
      expect(result).toBe(
        "SQL generated (confidence 0.2, tables: a, b, c, d, e, +2 more).",
      );
    });

    it("shows full list when 5 or fewer", () => {
      const result = formatStepDetail({
        step: "t2.sql.generate",
        detail: {
          confidence: 0.5,
          tables: ["a", "b", "c"],
        },
      });
      expect(result).toBe("SQL generated (confidence 0.5, tables: a, b, c).");
    });

    it("suppresses a raw exception class name on vkg compile failure", () => {
      const result = formatStepDetail({
        step: "t2.vkg.compile",
        detail: {
          error: "VKGTranslationError",
        },
      });
      expect(result).toBe("Ontop could not translate SPARQL to SQL.");
    });

    it("names both versions when serve refuses a translation for another ontology version", () => {
      // The VKG translated the query, but against the mapping of the version it still serves.
      const detail = {
        error: "vkg_version_skew",
        reason: "The VKG still serves v1; the ontology is v2.",
        vkgVersion: "v1",
        ontologyVersion: "v2",
      };
      expect(formatStepDetail({ step: "t2.vkg.compile", detail })).toBe(
        "The VKG still serves v1; the ontology is v2.",
      );
      expect(
        formatStepDetail({ step: "t2.vkg.compile", detail }, jaTranslate),
      ).toBe("VKG はまだ v1 を提供しています。オントロジーは v2 です。");
    });

    it("keeps a meaningful error code on vkg compile failure", () => {
      const result = formatStepDetail({
        step: "t2.vkg.compile",
        detail: {
          error: "vkg_translation_error",
        },
      });
      expect(result).toBe(
        "Ontop could not translate SPARQL to SQL: Ontop could not translate the SPARQL to SQL.",
      );
    });
  });

  describe("t1.authorize formatter", () => {
    it.each([
      [
        "formats allow decision",
        "user::alice",
        "allow",
        "Access authorized for user::alice (no row/column restrictions).",
      ],
      [
        "formats deny decision",
        "user::bob",
        "deny",
        "Access denied for principal user::bob.",
      ],
    ] as const)("%s", (_title, casePrincipal, caseDecision, expected) => {
      const result = formatStepDetail({
        step: "t1.authorize",
        detail: {
          principal: casePrincipal,
          decision: caseDecision,
        },
      });
      expect(result).toBe(expected);
    });

    it("uses unknown for missing principal", () => {
      const result = formatStepDetail({
        step: "t1.authorize",
        detail: {
          decision: "allow",
        },
      });
      expect(result).toBe(
        "Access authorized for unknown (no row/column restrictions).",
      );
    });
  });

  describe("firewall formatter", () => {
    it("formats the VKG pass path ({denied:false}) as passed", () => {
      const result = formatStepDetail({
        step: "t2.vkg.firewall",
        detail: { denied: false },
      });
      expect(result).toBe(
        "SQL firewall passed — query is a safe read-only SELECT.",
      );
    });

    it("formats the authorized path as passed", () => {
      const result = formatStepDetail({
        step: "t2.sql.firewall",
        detail: {
          decision: "authorized",
        },
      });
      expect(result).toBe(
        "SQL firewall passed — query is a safe read-only SELECT.",
      );
    });

    it("formats a block ({denied:true})", () => {
      const result = formatStepDetail({
        step: "t2.vkg.firewall",
        detail: { denied: true },
      });
      expect(result).toBe("SQL firewall blocked the query.");
    });

    it("humanizes an error detail (UnsafeSQLError) instead of showing the raw name", () => {
      const result = formatStepDetail({
        step: "t2.vkg.firewall",
        detail: {
          error: "UnsafeSQLError",
        },
      });
      expect(result).toBe(
        "SQL firewall blocked the query — the generated SQL was not a safe read-only SELECT.",
      );
    });

    it("falls back to passed when no detail", () => {
      const result = formatStepDetail({
        step: "t2.vkg.firewall",
        detail: undefined,
      });
      expect(result).toBe("SQL firewall passed.");
    });
  });

  describe("lexical_baseline_retrieve formatter", () => {
    it("parses the backend success string into a clean sentence", () => {
      const result = formatStepDetail({
        step: "lexical_baseline_retrieve",
        detail: "strategy=chunk_based_semantic; 5 nodes retrieved",
      });
      expect(result).toBe("Retrieved 5 document chunk(s).");
    });

    it("parses a graph error string as a retrieval failure", () => {
      const result = formatStepDetail({
        step: "lexical_baseline_retrieve",
        detail: "strategy=chunk_based_semantic; GraphQueryError",
      });
      expect(result).toBe(
        "No documents retrieved — the graph store did not respond in time.",
      );
    });

    it("parses a timeout string as a retrieval failure", () => {
      const result = formatStepDetail({
        step: "lexical_baseline_retrieve",
        detail: "strategy=chunk_based_semantic; TimeoutError after 15.0s",
      });
      expect(result).toBe(
        "No documents retrieved — the graph store timed out.",
      );
    });

    it("formats a structured detail object", () => {
      const result = formatStepDetail({
        step: "lexical_baseline_retrieve",
        detail: {
          nodes: 5,
          strategy: "chunk_based_semantic",
        },
      });
      expect(result).toBe(
        "Retrieved 5 document chunk(s) via chunk_based_semantic.",
      );
    });

    it("falls back when no detail", () => {
      const result = formatStepDetail({
        step: "lexical_baseline_retrieve",
        detail: undefined,
      });
      expect(result).toBe("Document chunks retrieved.");
    });
  });

  describe("t2.vkg.translate formatter", () => {
    it("formats with dialect and tables array", () => {
      const result = formatStepDetail({
        step: "t2.vkg.translate",
        detail: {
          dialect: "Athena",
          tables: ["claims", "policies"],
        },
      });
      expect(result).toBe("Dialect=Athena. Tables: claims, policies.");
    });

    it("formats with dialect only", () => {
      const result = formatStepDetail({
        step: "t2.vkg.translate",
        detail: {
          dialect: "Presto",
        },
      });
      expect(result).toBe("Dialect=Presto.");
    });

    it("formats with tables string (non-array)", () => {
      const result = formatStepDetail({
        step: "t2.vkg.translate",
        detail: { tables: "claims" },
      });
      expect(result).toBe("Tables: claims.");
    });
  });

  describe("legacy string details", () => {
    it("passes through clean strings", () => {
      expect(
        formatStepDetail({
          step: "t1.metric_match",
          detail: "Query matched successfully",
        }),
      ).toBe("Query matched successfully");
    });

    it("converts snake_case strings to Title Case", () => {
      expect(
        formatStepDetail({
          step: "t1.metric_match",
          detail: "query_executed_ok",
        }),
      ).toBe("Query Executed Ok");
    });
  });

  describe("noise filtering", () => {
    it('filters "ok"', () => {
      expect(formatStepDetail({ step: "t1.metric_match", detail: "ok" })).toBe(
        "Checked metric catalog.",
      );
    });

    it('filters "empty"', () => {
      expect(formatStepDetail({ step: "query.embed", detail: "empty" })).toBe(
        "Query embedded.",
      );
    });

    it('filters "{}"', () => {
      expect(formatStepDetail({ step: "t1.execute", detail: "{}" })).toBe(
        "Query executed.",
      );
    });

    it('filters "[]"', () => {
      expect(formatStepDetail({ step: "t2.vkg.translate", detail: "[]" })).toBe(
        "SPARQL generated.",
      );
    });

    it("is case-insensitive for noise values", () => {
      expect(formatStepDetail({ step: "t1.metric_match", detail: "OK" })).toBe(
        "Checked metric catalog.",
      );
    });
  });

  describe("Python-style dicts (single quotes)", () => {
    it.each([
      [
        "extracts message from Python dict",
        "{'error': 'timeout', 'message': 'Connection timed out'}",
        "t1.execute",
        "timeout",
      ],
      [
        "extracts message when only message is present",
        "{'message': 'Connection timed out'}",
        "t1.execute",
        "Connection timed out",
      ],
      [
        "returns fallback for empty Python dict values",
        "{'items': [], 'rows': []}",
        "t1.metric_match",
        "Checked metric catalog.",
      ],
    ] as const)("%s", (_title, casePyDict, stepName, expected) => {
      // error field takes precedence over message in extraction order
      const pyDict = casePyDict;
      expect(formatStepDetail({ step: stepName, detail: pyDict })).toBe(
        expected,
      );
    });
  });

  describe("unknown structured objects", () => {
    it("extracts message from unknown step", () => {
      const result = formatStepDetail({
        step: "unknown_step",
        detail: {
          message: "Something happened",
        },
      });
      expect(result).toBe("Something happened");
    });

    it("extracts error from unknown step", () => {
      const result = formatStepDetail({
        step: "unknown_step",
        detail: {
          error: "Unexpected failure",
        },
      });
      expect(result).toBe("Unexpected failure");
    });

    it("extracts reason from unknown step", () => {
      const result = formatStepDetail({
        step: "unknown_step",
        detail: {
          reason: "Rate limited",
        },
      });
      expect(result).toBe("Rate limited");
    });

    it("returns fallback for step with no extractable fields", () => {
      const result = formatStepDetail({
        step: "t1.metric_match",
        detail: {
          foo: 123,
          bar: true,
        },
      });
      expect(result).toBe("Checked metric catalog.");
    });
  });

  describe("native SPARQL (t2.sparql.*) steps", () => {
    it("explains a firewall rejection by rule", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.firewall",
          detail: {
            strategy: "nl_to_sparql",
            reason: "sparql_firewall_rejected",
            rule: "F1_read_only",
          },
        }),
      ).toBe("Blocked — only read-only queries are allowed");
    });

    it("explains a federated-query rejection in English and Japanese", () => {
      const detail = {
        reason: "sparql_firewall_rejected",
        rule: "F5_federated",
      };
      expect(formatStepDetail({ step: "t2.sparql.firewall", detail })).toBe(
        "Blocked — federated (SERVICE) queries are not allowed",
      );
      const ja = formatStepDetail(
        { step: "t2.sparql.firewall", detail },
        jaTranslate,
      );
      expect(ja).not.toContain("F5_federated");
      expect(ja).not.toBe(
        formatStepDetail({ step: "t2.sparql.firewall", detail }),
      );
    });

    it("has a label for every rule the SPARQL firewall can name", () => {
      const firewall = readFileSync(
        join(
          dirname(fileURLToPath(import.meta.url)),
          "../../../../../context-manager/src/coa_serve/tier2/sparql/firewall.py",
        ),
        "utf8",
      );
      const rules = [...firewall.matchAll(/= "(F\d+_[a-z0-9_]+)"/g)].map(
        (m) => m[1],
      );
      expect(rules.length).toBeGreaterThan(4);
      for (const rule of rules) {
        const en = formatStepDetail({
          step: "t2.sparql.firewall",
          detail: { rule },
        });
        const ja = formatStepDetail(
          { step: "t2.sparql.firewall", detail: { rule } },
          jaTranslate,
        );
        expect([rule, en]).not.toContainEqual(
          expect.stringContaining(`Blocked — ${rule}`),
        );
        expect(ja, rule).not.toContain(rule);
        expect(ja, rule).not.toBe(en);
      }
    });

    it("reports the row cap of a passed firewall check", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.firewall",
          detail: { form: "SELECT", limit: 100 },
        }),
      ).toBe("Passed; capped at 100 rows.");
    });

    it("reports rows and source of a graph query", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.execute",
          detail: {
            rowCount: 3,
            dataSourceId: "src-g1",
          },
        }),
      ).toBe("Returned 3 row(s) from source src-g1.");
    });

    it("reports rows of a graph query without a source", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.execute",
          detail: { rowCount: 0 },
        }),
      ).toBe("Returned 0 row(s).");
    });

    it("falls back when a graph query reports no row count", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.execute",
          detail: { dataSourceId: "src-g1" },
        }),
      ).toBe("Graph query executed.");
    });

    it("passes a firewall check without a row cap", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.firewall",
          detail: { form: "SELECT" },
        }),
      ).toBe("Passed.");
    });

    it("translates the native SPARQL firewall and execute details", () => {
      expect(
        formatStepDetail(
          {
            step: "t2.sparql.firewall",
            detail: { form: "SELECT", limit: 100 },
          },
          jaTranslate,
        ),
      ).toBe("通過しました。上限は 100 行です。");
      expect(
        formatStepDetail(
          {
            step: "t2.sparql.execute",
            detail: { rowCount: 3, dataSourceId: "src-g1" },
          },
          jaTranslate,
        ),
      ).toBe("ソース src-g1 から 3 行を返しました。");
      expect(
        formatStepDetail(
          { step: "t2.sparql.execute", detail: { rowCount: 3 } },
          jaTranslate,
        ),
      ).toBe("3 行を返しました。");
    });

    it("humanizes a graph query failure", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.execute",
          detail: {
            reason: "sparql_strategy_exec_failed",
            error: "TimeoutError",
          },
        }),
      ).toBe("Graph query failed — the request timed out");
    });

    it("explains a misconfigured graph namespace", () => {
      expect(
        formatStepDetail({
          step: "t2.sparql.failed",
          detail: {
            strategy: "nl_to_sparql",
            reason: "sparql_strategy_misconfigured",
          },
        }),
      ).toBe(
        "Abandoned — no imported ontology links a class to this namespace's graph source.",
      );
    });

    it("names the graph strategy when it is selected", () => {
      expect(
        formatStepDetail({
          step: "t2.strategy_selected",
          detail: { strategy: "nl_to_sparql" },
        }),
      ).toBe("Chose NL→SPARQL (graph).");
    });
  });

  describe("shacl_validate formatter", () => {
    it("never reads a partial run as all passed", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 5,
          violationCount: 0,
          constraintsChecked: 3,
          partialError: "validator_error",
          partial: true,
        },
      });
      expect(result).toBe(
        "3 value rules checked across 5 rows. Some rules could not be checked — the validator hit an error (rows were returned unaffected).",
      );
      expect(result).not.toContain("all passed");
    });

    it("explains a guardrail-blocked skip in plain language", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          skipReason: "guardrail_blocked",
        },
      });
      expect(result).toBe(
        "Rules: validation skipped — the answer was blocked by the content guardrail, so no rules were run.",
      );
    });

    it("explains an answer path that is not validated", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          skipReason: "path_not_validated",
        },
      });
      expect(result).toBe(
        "Rules: validation skipped — answers from the metric engine are not checked against rules yet.",
      );
    });

    it("summarizes conformance warnings when violations exist", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 8,
          violationCount: 2,
        },
      });
      expect(result).toBe(
        "2 rule warnings across 8 rows (rows still returned).",
      );
    });

    it("uses singular phrasing for a single warning/row", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 1,
          violationCount: 1,
        },
      });
      expect(result).toBe("1 rule warning across 1 row (rows still returned).");
    });

    it("reports a clean pass with kind-aware counts (constraints only)", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 5,
          violationCount: 0,
          constraintsChecked: 3,
          rulesChecked: 0,
          shapesEvaluated: 1,
        },
      });
      expect(result).toBe("3 value rules checked across 5 rows — all passed.");
    });

    it("reports constraints AND rules when both ran", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 4,
          violationCount: 0,
          constraintsChecked: 3,
          rulesChecked: 1,
          shapesEvaluated: 2,
        },
      });
      expect(result).toBe(
        "3 value rules and 1 cross-field rule checked across 4 rows — all passed.",
      );
    });

    it("reports a cross-field-only run as cross-field rules, never '0 value rules'", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 6,
          violationCount: 0,
          constraintsChecked: 0,
          rulesChecked: 2,
          shapesEvaluated: 1,
        },
      });
      expect(result).toBe(
        "2 cross-field rules checked across 6 rows — all passed.",
      );
      expect(result).not.toContain("0 constraint");
    });

    it("singularizes a single constraint and a single row", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 1,
          violationCount: 0,
          constraintsChecked: 1,
          rulesChecked: 0,
          shapesEvaluated: 1,
        },
      });
      expect(result).toBe("1 value rule checked across 1 row — all passed.");
    });

    it("falls back to neutral wording when counts are absent (older traces)", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 5,
          violationCount: 0,
        },
      });
      expect(result).toBe("Rules checked across 5 rows — all passed.");
    });

    it("uses INSTANCE wording (not rows) for the Tier-3 graph source with violations", () => {
      // The unstructured path validates namespace INSTANCES and
      // returns no rows, so "across 0 rows (rows still returned)" was wrong. The
      // graph source emits {source: "tier3-graph", instancesValidated}.
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          source: "tier3-graph",
          instancesValidated: 2,
          violationCount: 5,
        },
      });
      expect(result).toBe("5 rule warnings across 2 instances.");
      expect(result).not.toContain("row");
      expect(result).not.toContain("rows still returned");
    });

    it("singularizes a single instance on the graph source", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          source: "tier3-graph",
          instancesValidated: 1,
          violationCount: 1,
        },
      });
      expect(result).toBe("1 rule warning across 1 instance.");
    });

    it("reports a clean graph-source pass in instance wording", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          source: "tier3-graph",
          instancesValidated: 4,
          violationCount: 0,
          constraintsChecked: 3,
          rulesChecked: 1,
          shapesEvaluated: 2,
        },
      });
      expect(result).toBe(
        "3 value rules and 1 cross-field rule checked across 4 instances — all passed.",
      );
      expect(result).not.toContain("row");
    });

    it("treats presence of instancesValidated as the graph source even without source tag", () => {
      const result = formatStepDetail({
        step: "shacl_validate",
        detail: {
          instancesValidated: 3,
          violationCount: 2,
        },
      });
      expect(result).toBe("2 rule warnings across 3 instances.");
    });

    it("falls back for shacl_validate with no detail", () => {
      expect(
        formatStepDetail({ step: "shacl_validate", detail: undefined }),
      ).toBe("Result rows validated against rules.");
    });

    it("formats shacl_blocking as a suppression with withheld + returned counts", () => {
      expect(
        formatStepDetail({
          step: "shacl_blocking",
          detail: {
            blocking: true,
            rowsWithheld: 2,
            rowsReturned: 2,
          },
        }),
      ).toBe(
        "2 rows suppressed — did not satisfy rules (strict mode); 2 conforming rows returned.",
      );
      expect(
        formatStepDetail({
          step: "shacl_blocking",
          detail: {
            rowsWithheld: 1,
            rowsReturned: 3,
          },
        }),
      ).toContain("1 row suppressed");
    });

    it("renders an honest per-reason message for each skip (never 'all passed')", () => {
      // row_cap carries the numbers.
      expect(
        formatStepDetail({
          step: "shacl_validate",
          detail: {
            rowsValidated: 0,
            violationCount: 0,
            skipReason: "row_cap",
            resultRowCount: 52000,
            rowCap: 10000,
          },
        }),
      ).toBe(
        "Rules: validation skipped — result set (52,000 rows) exceeds the validation cap (10,000).",
      );
      // Each reason maps to a distinct phrase, and NONE says "all passed".
      const reasons = [
        "no_shapes",
        "no_constrained_column",
        "pruned",
        "validator_error",
        "validator_timeout",
        "validator_saturated",
        "disabled",
      ];
      for (const reason of reasons) {
        const out = formatStepDetail({
          step: "shacl_validate",
          detail: {
            rowsValidated: 0,
            violationCount: 0,
            skipReason: reason,
          },
        });
        expect(out).toContain("validation skipped —");
        expect(out).not.toContain("all passed");
      }
    });
  });
});
