// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The demo panel's own request builder on the affinity presentation spec's steps.
// Usage (bundled by tools/client_contract/capture.sh): node cap.cjs <panel_catalog.json>
import { readFileSync } from "node:fs";
import { buildRequest } from "./src/packages/web-app/src/pages/EvaluatePanel";
import { exactJsonStringify } from "./src/packages/web-app/src/utils/exact-json";

const ID = "https://example.test/affinity/id";
type Cond = { seg: string; params: Record<string, string>; exclude?: boolean };
type Step = { conds: Cond[]; logic?: "AND" | "OR"; metric?: string; groupBy?: string };
const youtube = (minScore: string): Cond => ({ seg: "appAffinity", params: { app: `${ID}/app/youtube`, minScore } });
const youtubeTv = (minScore: string, exclude = false): Cond => ({
  seg: "appAffinity", params: { app: `${ID}/app/youtube_tv`, minScore }, exclude,
});
const chatgptAd: Cond = { seg: "brandAffinity", params: { brand: `${ID}/brand/chatgpt_ad`, minScore: "0.0" } };
const sports = (minScore: string): Cond => ({ seg: "genreAffinity", params: { genre: `${ID}/genre/sports`, minScore } });
const sportsnet: Cond = { seg: "networkAffinity", params: { network: `${ID}/network/sportsnet`, minScore: "0.7" } };

// The affinity demo walkthrough's steps 2-7 (steps 2-4 list members; 5-7 count).
const steps: Record<string, Step> = {
  "2_one_condition": { conds: [youtube("0.8")], metric: "members" },
  "3_three_and": { conds: [youtube("0.8"), chatgptAd, youtubeTv("0.8")], logic: "AND", metric: "members" },
  "4_threshold_change": { conds: [youtube("0.8"), chatgptAd, youtubeTv("0.5")], logic: "AND", metric: "members" },
  "5_exclusion": { conds: [youtube("0.8"), youtubeTv("0.5", true)], logic: "AND" },
  "6_two_and_by_dma": { conds: [youtube("0.5"), sports("0.5")], logic: "AND", groupBy: "households.dma" },
  "7_two_or": { conds: [sportsnet, sports("0.9")], logic: "OR" },
};

const catalog = JSON.parse(readFileSync(process.argv[2], "utf8"));
const out: Record<string, string | undefined> = {};
for (const [name, s] of Object.entries(steps)) {
  const conditions = s.conds.map((c) => {
    const segment = catalog.segments.find((x: { segmentId: string }) => x.segmentId === c.seg);
    if (!segment) throw new Error(`no segment ${c.seg}`);
    return { segmentId: segment.segmentId, segment, preset: "", params: c.params, exclude: c.exclude };
  });
  const choices = { conditions, logic: s.logic ?? "AND", metric: s.metric, groupBy: s.groupBy ?? "", grain: "", start: "", end: "" };
  out[name] = exactJsonStringify(buildRequest(catalog, choices as never));
}
console.log(JSON.stringify(out, null, 1));
