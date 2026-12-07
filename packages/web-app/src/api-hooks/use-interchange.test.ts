// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { ApiError } from "@components/ApiClientProvider";
import {
  interchangeFormat,
  useExportOssie,
  useImportInterchangeFile,
} from "./use-interchange";

const mockPost = vi.fn();
const mockGet = vi.fn();

vi.mock("@components/ApiClientProvider", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@components/ApiClientProvider")>();
  return {
    ...actual,
    useApiClient: () => ({
      post: mockPost,
      get: mockGet,
      put: vi.fn(),
      del: vi.fn(),
    }),
  };
});

const NS_ID = "550e8400-e29b-41d4-a716-446655440000";
const NATIVE = JSON.stringify({
  documents: [{ kind: "segment", key: "appAffinity", document: {} }],
  format: "coa-native-governed-model",
  formatVersion: 1,
  loss: [],
  name: NS_ID,
  schema: "urn:coa:schema:governed-model:1",
});
const EMPTY_NATIVE = JSON.stringify({
  documents: [],
  format: "coa-native-governed-model",
  formatVersion: 1,
  loss: [],
  name: NS_ID,
  schema: "urn:coa:schema:governed-model:1",
});
const OSSIE = JSON.stringify({
  version: "0.2.0.dev0",
  name: NS_ID,
  datasets: [{ name: "orders", source: "sales.orders" }],
});

function harness() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: React.ReactNode }) =>
    React.createElement(QueryClientProvider, { client: queryClient }, children);
  return { wrapper, queryClient };
}

function file(content: string, name: string): File {
  const f = new File([content], name, { type: "application/json" });
  vi.spyOn(f, "text").mockResolvedValue(content);
  return f;
}

describe("interchangeFormat", () => {
  it.each([
    [NATIVE, "coa-native"],
    [OSSIE, "ossie"],
    ["version: 0.2.0.dev0\nname: sales\ndatasets: []\n", "ossie"],
    ["version: '0.2.0.dev0'\nname: sales\ndatasets: []\n", "ossie"],
    // The server reads COA-native in YAML too, so the console recognizes its marker there.
    [
      "format: coa-native-governed-model\nformatVersion: 1\ndocuments: []\n",
      "coa-native",
    ],
    [
      'formatVersion: 1\nformat: "coa-native-governed-model"\ndocuments: []\n',
      "coa-native",
    ],
    // As native ExportMetrics with as=yaml writes it: the marker comes after the documents.
    [
      "documents:\n- document:\n    name: appAffinity\n  key: appAffinity\n  kind: segment\nformat: coa-native-governed-model\nformatVersion: 1\n",
      "coa-native",
    ],
    // A "format:" inside a document is not the file's marker.
    [
      "documents:\n- document:\n    format: coa-native-governed-model\n",
      "unknown",
    ],
    ['osi_spec_version: "1.0"\nmetrics: []\n', "osi"],
    ['{"osi_spec_version": "1.0"}', "osi"],
    ["not a model", "unknown"],
    // Every Ossie 0.2.x release the server imports reads as Ossie by its version alone, as 0.2.0.dev0 does.
    ['{"version": "0.2.0", "name": "sales"}', "ossie"],
    ['{"version": "0.2.5", "name": "sales"}', "ossie"],
    ['{"version": "0.2.3rc1", "name": "sales"}', "ossie"],
    ["version: 0.2.0\nname: sales\n", "ossie"],
    ['version: "0.2.1"\nname: sales\n', "ossie"],
    ["version: 0.2.0-rc.1\nname: sales\n", "ossie"],
    // Another Ossie release (a semver version and Ossie's datasets) reads as Ossie, so the server's
    // unsupported_version refusal names the version it reads; without datasets it is not Ossie.
    ['{"version": "0.3.0", "name": "sales", "datasets": []}', "ossie"],
    ["version: 1.0.0\nname: sales\ndatasets: []\n", "ossie"],
    ['{"version": "0.3.0", "name": "sales"}', "unknown"],
    ['{"version": "0.20.0", "name": "sales"}', "unknown"],
    ["version: 0.1.9\nname: sales\n", "unknown"],
    // Not Ossie: a dbt or Cube file's integer version, a non-semver version, or no datasets (package.json).
    ["version: 2\nmodels: []\n", "unknown"],
    ["version: 2\ndatasets: []\n", "unknown"],
    ['{"version": "9", "datasets": []}', "unknown"],
    ['{"version": 2, "datasets": []}', "unknown"],
    ['{"name": "web-app", "version": "1.2.3"}', "unknown"],
    ["version: 1.2.3\nname: web-app\n", "unknown"],
    // OSI 1.0's own marker wins over a version key it may also carry.
    ['osi_spec_version: "1.0"\nversion: "3.0.0"\ndatasets: []\n', "osi"],
  ])("reads the marker of %s as %s", (text, expected) => {
    expect(interchangeFormat(text)).toBe(expected);
  });
});

describe("useExportOssie", () => {
  beforeEach(() => {
    mockGet.mockReset();
  });

  it("a mixed namespace gives one Ossie file and one COA-native file", async () => {
    mockGet.mockImplementation((path: string) =>
      Promise.resolve(
        path.endsWith("/export-metrics?documentFormat=ossie")
          ? { content: OSSIE, conversions: [], losses: [] }
          : { content: NATIVE },
      ),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    const { files, notExported } = await result.current.mutateAsync();
    expect(notExported).toEqual([]);
    expect(mockGet).toHaveBeenCalledWith(
      `/namespaces/${NS_ID}/export-metrics?documentFormat=ossie`,
    );
    expect(mockGet).toHaveBeenCalledWith(
      `/namespaces/${NS_ID}/export-metrics?documentFormat=coa-native`,
    );
    expect(files).toEqual([
      { name: `${NS_ID}.ossie.json`, content: OSSIE },
      { name: `${NS_ID}.coa-native.json`, content: NATIVE },
    ]);
  });

  it("an inline export cannot silently deliver a response with only a download URL", async () => {
    mockGet.mockResolvedValue({ downloadUrl: "https://example.test/export" });
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    await expect(result.current.mutateAsync()).rejects.toThrow(
      "the metric service refused this metric",
    );
  });

  it("a graph-only namespace gives only the COA-native file", async () => {
    mockGet.mockImplementation((path: string) =>
      path.endsWith("/export-metrics?documentFormat=ossie")
        ? Promise.reject(
            new ApiError(400, "graph_only_namespace", "graph-only namespace"),
          )
        : path.endsWith("/export-metrics?documentFormat=coa-native")
          ? Promise.resolve({ content: NATIVE })
          : Promise.resolve({ metrics: [] }),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    expect(await result.current.mutateAsync()).toEqual({
      files: [{ name: `${NS_ID}.coa-native.json`, content: NATIVE }],
      notExported: [],
    });
  });

  it("a graph-only namespace names the legacy-store metrics, which neither file holds", async () => {
    mockGet.mockImplementation((path: string) =>
      path.endsWith("/export-metrics?documentFormat=ossie")
        ? Promise.reject(
            new ApiError(400, "graph_only_namespace", "graph-only namespace"),
          )
        : path.endsWith("/export-metrics?documentFormat=coa-native")
          ? Promise.resolve({ content: NATIVE })
          : path.includes("nextToken=t2")
            ? Promise.resolve({ metrics: [{ name: "console_fragment" }] })
            : Promise.resolve({
                metrics: [{ name: "console_count" }],
                nextToken: "t2",
              }),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    const { files, notExported } = await result.current.mutateAsync();
    expect(files.map((f) => f.name)).toEqual([`${NS_ID}.coa-native.json`]);
    expect(notExported).toEqual([
      { object: "metric:console_count", reason: "legacy_metric" },
      { object: "metric:console_fragment", reason: "legacy_metric" },
    ]);
  });

  it("the Ossie export's losses that are in neither file are returned, the others are not", async () => {
    const losses = [
      {
        object: "dataset:households",
        path: "dataset",
        reason: "graph_source",
        message: "m",
      },
      {
        object: "metric:order_total",
        path: "measure",
        reason: "dialect_not_exact",
        message: "m",
      },
      {
        object: "metric:console_count",
        path: "record",
        reason: "legacy_metric",
        message: "m",
      },
      {
        object: "metric:frag",
        path: "record",
        reason: "fragment_metric",
        message: "m",
      },
      {
        object: "metric:ledger_balance",
        path: "record",
        reason: "unregistered_source",
        message: "m",
      },
      {
        object: "metric:x",
        path: "record",
        reason: "unreadable_record",
        message: "m",
      },
      {
        object: "segment:y",
        path: "record",
        reason: "corrupt_record",
        message: "m",
      },
    ];
    mockGet.mockImplementation((path: string) =>
      Promise.resolve(
        path.endsWith("/export-metrics?documentFormat=ossie")
          ? { content: OSSIE, conversions: [], losses }
          : { content: NATIVE },
      ),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    const { notExported } = await result.current.mutateAsync();
    expect(notExported).toEqual([
      { object: "metric:console_count", reason: "legacy_metric" },
      { object: "metric:frag", reason: "fragment_metric" },
      { object: "metric:ledger_balance", reason: "unregistered_source" },
      { object: "metric:x", reason: "unreadable_record" },
      { object: "segment:y", reason: "corrupt_record" },
    ]);
  });

  it("every loss neither delivered file holds is returned with the withheld count, from both reports", async () => {
    const loss = (object: string, reason: string) => ({
      object,
      path: "record",
      reason,
      message: "m",
    });
    const ossieLosses = [
      loss("metric:secret_revenue", "outside_grant"),
      loss("metric:order_total", "dialect_not_exact"),
      loss("metric:churn", "shadowed_metric"),
      loss("segment:appAffinity", "graph_source"),
    ];
    const nativeLosses = [
      loss("metric:console_count", "legacy_metric"),
      loss("metric:order_total", "sql_object"),
      loss("metric:secret_revenue", "outside_grant"),
    ];
    mockGet.mockImplementation((path: string) =>
      Promise.resolve(
        path.endsWith("/export-metrics?documentFormat=ossie")
          ? {
              content: OSSIE,
              conversions: [],
              losses: ossieLosses,
              withheld: 2,
            }
          : { content: NATIVE, losses: nativeLosses, withheld: 2 },
      ),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    const { notExported, withheld } = await result.current.mutateAsync();
    expect(notExported).toEqual([
      { object: "metric:secret_revenue", reason: "outside_grant" },
      { object: "metric:churn", reason: "shadowed_metric" },
      { object: "metric:console_count", reason: "legacy_metric" },
    ]);
    expect(withheld).toBe(2);
  });

  it.each([
    {
      location: "the COA model extension",
      members: {
        custom_extensions: [
          {
            vendor_name: "COA",
            data: JSON.stringify({
              formatVersion: 1,
              metrics: [{ name: "carried_raw" }],
            }),
          },
        ],
      },
    },
    {
      location: "the Ossie metrics",
      members: {
        metrics: [
          {
            name: "carried_raw",
            expression: {
              dialects: [{ dialect: "ANSI_SQL", expression: "COUNT(*)" }],
            },
          },
        ],
      },
    },
  ])(
    "a metric carried in $location is not reported as absent, while actual omissions remain",
    async ({ members }) => {
      const content = JSON.stringify({
        version: "0.2.0.dev0",
        name: NS_ID,
        datasets: [{ name: "orders", source: "sales.orders" }],
        ...members,
      });
      const loss = (object: string, reason: string) => ({
        object,
        path: "record",
        reason,
        message: "m",
      });
      mockGet.mockImplementation((path: string) =>
        Promise.resolve(
          path.endsWith("/export-metrics?documentFormat=ossie")
            ? {
                content,
                losses: [loss("metric:omitted_fragment", "fragment_metric")],
              }
            : {
                content: NATIVE,
                losses: [
                  loss("metric:carried_raw", "legacy_metric"),
                  loss("metric:not_carried", "legacy_metric"),
                ],
              },
        ),
      );
      const { result } = renderHook(() => useExportOssie(NS_ID), harness());
      const { files, notExported } = await result.current.mutateAsync();
      expect(files[0].content).toBe(content);
      expect(notExported).toEqual([
        { object: "metric:omitted_fragment", reason: "fragment_metric" },
        { object: "metric:not_carried", reason: "legacy_metric" },
      ]);
    },
  );

  it.each([
    {
      shape: "another vendor",
      vendor_name: "OTHER",
      data: JSON.stringify({
        formatVersion: 1,
        metrics: [{ name: "not_carried" }],
      }),
    },
    { shape: "invalid JSON", vendor_name: "COA", data: "{" },
    {
      shape: "an unsupported COA version",
      vendor_name: "COA",
      data: JSON.stringify({
        formatVersion: 2,
        metrics: [{ name: "not_carried" }],
      }),
    },
    {
      shape: "unnamed or invalid metrics",
      vendor_name: "COA",
      data: JSON.stringify({
        formatVersion: 1,
        metrics: [null, "not_carried", { name: 7 }],
      }),
    },
  ])(
    "an extension with $shape cannot hide an actual omission",
    async ({ vendor_name, data }) => {
      mockGet.mockImplementation((path: string) =>
        Promise.resolve(
          path.endsWith("/export-metrics?documentFormat=ossie")
            ? {
                content: JSON.stringify({
                  version: "0.2.0.dev0",
                  name: NS_ID,
                  custom_extensions: [{ vendor_name, data }],
                }),
              }
            : {
                content: NATIVE,
                losses: [
                  {
                    object: "metric:not_carried",
                    path: "record",
                    reason: "legacy_metric",
                    message: "m",
                  },
                ],
              },
        ),
      );
      const { result } = renderHook(() => useExportOssie(NS_ID), harness());
      expect((await result.current.mutateAsync()).notExported).toEqual([
        { object: "metric:not_carried", reason: "legacy_metric" },
      ]);
    },
  );

  it("an export whose report is unknown says so, and its withheld count is unknown", async () => {
    const unknown = {
      object: "governed store",
      path: "store",
      reason: "unavailable",
      message: "m",
    };
    mockGet.mockImplementation((path: string) =>
      Promise.resolve(
        path.endsWith("/export-metrics?documentFormat=ossie")
          ? {
              content: OSSIE,
              conversions: [],
              losses: [unknown],
            }
          : { content: NATIVE, losses: [], withheld: 0 },
      ),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    const { notExported, withheld } = await result.current.mutateAsync();
    expect(notExported).toEqual([
      { object: "governed store", reason: "unavailable" },
    ]);
    expect(withheld).toBeNull();
  });

  it("a namespace with no graph objects gives only the Ossie file", async () => {
    mockGet.mockImplementation((path: string) =>
      Promise.resolve(
        path.endsWith("/export-metrics?documentFormat=ossie")
          ? { content: OSSIE, conversions: [], losses: [] }
          : { content: EMPTY_NATIVE },
      ),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    expect(await result.current.mutateAsync()).toEqual({
      files: [{ name: `${NS_ID}.ossie.json`, content: OSSIE }],
      notExported: [],
    });
  });

  it("any other export failure fails the export", async () => {
    mockGet.mockImplementation((path: string) =>
      path.endsWith("/export-metrics?documentFormat=ossie")
        ? Promise.reject(new ApiError(503, "", "unavailable"))
        : Promise.resolve({ content: NATIVE }),
    );
    const { result } = renderHook(() => useExportOssie(NS_ID), harness());
    await expect(result.current.mutateAsync()).rejects.toThrow("unavailable");
  });
});

describe("useImportInterchangeFile", () => {
  beforeEach(() => {
    mockPost.mockReset();
    vi.unstubAllGlobals();
  });

  function reply(format: string, report: Record<string, unknown>) {
    return {
      documentFormat: format,
      result: format === "ossie" ? { ossie: report } : { coaNative: report },
    };
  }

  function uploadsTo(s3Key: string) {
    mockPost.mockImplementation(
      (path: string, body: { documentFormat?: string }) =>
        Promise.resolve(
          path.endsWith("/upload-url")
            ? { uploadUrl: "https://s3.example.test/put", s3Key }
            : reply(body.documentFormat ?? "", {
                imported: 7,
                refused: [],
                loss: [],
              }),
        ),
    );
    const fetchSpy = vi.fn().mockResolvedValue({ ok: true, status: 200 });
    vi.stubGlobal("fetch", fetchSpy);
    return fetchSpy;
  }

  it.each([
    [NATIVE, "tv.coa-native.json", "coa-native"],
    [OSSIE, "tv.ossie.json", "ossie"],
  ])(
    "uploads the file, then imports it by its s3Key (%#)",
    async (content, name, documentFormat) => {
      const s3Key = `${NS_ID}/imports/u1/tv.yaml`;
      const fetchSpy = uploadsTo(s3Key);
      const { result } = renderHook(
        () => useImportInterchangeFile(NS_ID),
        harness(),
      );
      const answer = await result.current.mutateAsync({
        file: file(content, name),
      });
      expect(mockPost).toHaveBeenNthCalledWith(
        1,
        `/namespaces/${NS_ID}/import-osi/upload-url`,
        { filename: name.replace(/\.json$/, ".yaml") },
      );
      expect(fetchSpy).toHaveBeenCalledWith(
        "https://s3.example.test/put",
        expect.objectContaining({ method: "PUT" }),
      );
      expect(mockPost).toHaveBeenNthCalledWith(
        2,
        `/namespaces/${NS_ID}/import-metrics`,
        { s3Key, documentFormat },
      );
      expect(answer.imported).toBe(7);
    },
  );

  it.each([
    [
      "an OSI 1.0 file is pointed to the OSI 1.0 import and nothing is sent",
      'osi_spec_version: "1.0"\nmetrics: []\n',
      "m.yaml",
      "This is an OSI 1.0 file: the OSI 1.0 import reads it.",
    ],
    [
      "a file with no known marker is refused and nothing is sent",
      "hello",
      "m.json",
      "neither",
    ],
  ] as const)("%s", async (_title, content, nameValue, input) => {
    uploadsTo("unused");
    const { result } = renderHook(
      () => useImportInterchangeFile(NS_ID),
      harness(),
    );
    await expect(
      result.current.mutateAsync({
        file: file(content, nameValue),
      }),
    ).rejects.toThrow(input);
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("sends an Ossie 0.3.0 file to the server, whose unsupported_version refusal is the error shown", async () => {
    const refusal = new ApiError(
      400,
      "unsupported_version",
      "Ossie version '0.3.0' is not supported: this service imports Ossie 0.2.x",
    );
    mockPost.mockImplementation((path: string) =>
      path.endsWith("/upload-url")
        ? Promise.resolve({
            uploadUrl: "https://s3.example.test/put",
            s3Key: "k",
          })
        : Promise.reject(refusal),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, status: 200 }),
    );
    const { result } = renderHook(
      () => useImportInterchangeFile(NS_ID),
      harness(),
    );
    await expect(
      result.current.mutateAsync({
        file: file(
          JSON.stringify({ version: "0.3.0", name: NS_ID, datasets: [] }),
          "m.json",
        ),
      }),
    ).rejects.toThrow(
      "Ossie version '0.3.0' is not supported: this service imports Ossie 0.2.x",
    );
    expect(mockPost).toHaveBeenLastCalledWith(
      `/namespaces/${NS_ID}/import-metrics`,
      { s3Key: "k", documentFormat: "ossie" },
    );
  });

  it("a COA-native import names each record its exported file could not read", async () => {
    const s3Key = `${NS_ID}/imports/u1/tv.yaml`;
    mockPost.mockImplementation(
      (path: string, _body: { documentFormat?: string }) =>
        Promise.resolve(
          path.endsWith("/upload-url")
            ? { uploadUrl: "https://s3.example.test/put", s3Key }
            : reply("coa-native", {
                imported: 3,
                refused: [],
                loss: [{ kind: "segment", key: "broken_seg", code: "corrupt" }],
              }),
        ),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, status: 200 }),
    );
    const { result } = renderHook(
      () => useImportInterchangeFile(NS_ID),
      harness(),
    );
    const answer = await result.current.mutateAsync({
      file: file(NATIVE, "tv.coa-native.json"),
    });
    expect(answer.lost).toBe(1);
    expect(answer.losses.map((loss) => loss.object)).toEqual([
      "segment:broken_seg",
    ]);
    expect(answer.warnings).toBeUndefined();
  });

  it("an Ossie import sends the chosen target data source", async () => {
    const s3Key = `${NS_ID}/imports/u1/tv.yaml`;
    uploadsTo(s3Key);
    const { result } = renderHook(
      () => useImportInterchangeFile(NS_ID),
      harness(),
    );
    await result.current.mutateAsync({
      file: file(OSSIE, "dbt.ossie.json"),
      dataSourceId: "ds-sql",
    });
    expect(mockPost).toHaveBeenNthCalledWith(
      2,
      `/namespaces/${NS_ID}/import-metrics`,
      { s3Key, documentFormat: "ossie", dataSourceId: "ds-sql" },
    );
  });

  it("an accepted Ossie import sends acceptLosses, and names every item not stored, even one it cannot read", async () => {
    const s3Key = `${NS_ID}/imports/u1/tv.yaml`;
    uploadsTo(s3Key);
    mockPost.mockImplementation(
      (path: string, _body: { documentFormat?: string }) =>
        Promise.resolve(
          path.endsWith("/upload-url")
            ? { uploadUrl: "https://s3.example.test/put", s3Key }
            : reply("ossie", {
                imported: 4,
                refused: [],
                losses: [
                  {
                    object: "metric:gross_profit",
                    path: "expression",
                    reason: "metric_not_stored",
                    message: "outside the grammar",
                  },
                  { object: 1 },
                ],
              }),
        ),
    );
    const { result } = renderHook(
      () => useImportInterchangeFile(NS_ID),
      harness(),
    );
    const answer = await result.current.mutateAsync({
      file: file(OSSIE, "dbt.ossie.json"),
      dataSourceId: "ds-sql",
      acceptLosses: true,
    });
    expect(mockPost).toHaveBeenNthCalledWith(
      2,
      `/namespaces/${NS_ID}/import-metrics`,
      {
        s3Key,
        documentFormat: "ossie",
        dataSourceId: "ds-sql",
        acceptLosses: true,
      },
    );
    expect(answer).toEqual({
      format: "ossie",
      imported: 4,
      lost: 2,
      losses: [
        {
          object: "metric:gross_profit",
          path: "expression",
          reason: "metric_not_stored",
          message: "outside the grammar",
        },
        {
          object: "unrecognised_loss",
          path: "",
          reason: "unrecognised_loss",
          message:
            "the import reported an item it did not store, in a form the console cannot read",
        },
      ],
    });
  });

  it("a COA-native import never sends a data source: its route takes none", async () => {
    const s3Key = `${NS_ID}/imports/u1/tv.yaml`;
    uploadsTo(s3Key);
    const { result } = renderHook(
      () => useImportInterchangeFile(NS_ID),
      harness(),
    );
    await result.current.mutateAsync({
      file: file(NATIVE, "tv.coa-native.json"),
      dataSourceId: "ds-sql",
    });
    expect(mockPost).toHaveBeenNthCalledWith(
      2,
      `/namespaces/${NS_ID}/import-metrics`,
      { s3Key, documentFormat: "coa-native" },
    );
  });
});
