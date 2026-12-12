// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { formatStepDetail } from "./format-step-detail";

const ID = "https://example.test/affinity/id/";
const seg = (
  kind: string,
  target: string,
  minScore: number,
  exclude = false,
) => ({
  segment: `${kind}Affinity`,
  params: { [kind]: `${ID}${kind}/${target}`, minScore },
  ...(exclude ? { polarity: "exclude" } : {}),
});

describe("t1.graph_match with one level of grouping", () => {
  it("shows the brackets carried by a grouped call", () => {
    const call = {
      entity: "household",
      metrics: ["member_count"],
      segmentLogic: "AND",
      segments: [seg("genre", "news", 0.5, true)],
      segmentGroups: [
        {
          logic: "OR",
          segments: [seg("app", "youtube", 0.8), seg("genre", "sports", 0.5)],
        },
      ],
    };
    expect(formatStepDetail({ step: "t1.graph_match", detail: { call } })).toBe(
      "Matched (appAffinity (app = youtube, minScore = 0.8) or genreAffinity (genre = sports, minScore = 0.5))" +
        " and not genreAffinity (genre = news, minScore = 0.5) on household, counting members.",
    );
  });

  it("shows an AND group under an OR call, and a call with groups only", () => {
    const andUnderOr = {
      entity: "household",
      segmentLogic: "OR",
      segments: [seg("genre", "sports", 0.5)],
      segmentGroups: [
        {
          logic: "AND",
          segments: [
            seg("app", "youtube", 0.8),
            seg("app", "youtube_tv", 0.8, true),
          ],
        },
      ],
    };
    expect(
      formatStepDetail({
        step: "t1.graph_match",
        detail: { call: andUnderOr },
      }),
    ).toBe(
      "Matched genreAffinity (genre = sports, minScore = 0.5) or (appAffinity (app = youtube, minScore = 0.8)" +
        " and not appAffinity (app = youtube_tv, minScore = 0.8)) on household, counting members.",
    );
    const groupsOnly = {
      entity: "household",
      segmentLogic: "AND",
      segments: [],
      segmentGroups: [
        {
          logic: "OR",
          segments: [seg("app", "youtube", 0.5), seg("genre", "sports", 0.5)],
        },
        {
          logic: "OR",
          segments: [seg("genre", "comedy", 0.5), seg("genre", "drama", 0.5)],
        },
      ],
    };
    expect(
      formatStepDetail({
        step: "t1.graph_match",
        detail: { call: groupsOnly },
      }),
    ).toBe(
      "Matched (appAffinity (app = youtube, minScore = 0.5) or genreAffinity (genre = sports, minScore = 0.5))" +
        " and (genreAffinity (genre = comedy, minScore = 0.5) or genreAffinity (genre = drama, minScore = 0.5))" +
        " on household, counting members.",
    );
  });

  it("leaves a flat call exactly as before", () => {
    const flat = {
      entity: "household",
      segments: [seg("app", "youtube", 0.8)],
    };
    expect(
      formatStepDetail({ step: "t1.graph_match", detail: { call: flat } }),
    ).toBe(
      "Matched appAffinity (app = youtube, minScore = 0.8) on household, counting members.",
    );
  });

  it.each([
    [
      "groupBy is not a list",
      { segments: [seg("app", "youtube", 0.8)], groupBy: "genre" },
    ],
    ["segments are not a list", { segments: "appAffinity" }],
    [
      "a group's segments are not a list",
      { segmentGroups: [{ logic: "OR", segments: 3 }] },
    ],
    ["a segment is not an object", { segments: ["appAffinity"] }],
  ])("shows nothing, rather than failing, for a call where %s", (_, call) => {
    expect(formatStepDetail({ step: "t1.graph_match", detail: { call } })).toBe(
      "",
    );
  });
});
