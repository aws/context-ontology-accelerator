// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * One Import, which reads the format from the file (OSI 1.0, Ossie 0.2 or COA-native) and sends it to that
 * format's import, and the Ossie 0.2 and COA-native half of the one Export. An Ossie file can name the workspace's
 * Data source its foreign datasets go to.
 */

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { ApiError } from "@components/ApiClientProvider";
import { MetricImportModal, useInterchangeExport } from "./MetricInterchange";
import { LocaleProvider } from "../i18n/LocaleProvider";

const mockExport = vi.fn();
const mockImport = vi.fn();

vi.mock("../api-hooks/use-interchange", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api-hooks/use-interchange")>()),
  useExportOssie: () => ({ mutate: mockExport, isPending: false }),
  useImportInterchangeFile: () => ({
    mutate: mockImport,
    reset: vi.fn(),
    isPending: false,
    isError: false,
  }),
}));

vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: {
      pages: [
        {
          items: [
            {
              sourceId: "ds-sql",
              name: "sales warehouse",
              status: "APPROVED",
              sourceSubType: "GLUE_DATABASE",
            },
            {
              sourceId: "ds-graph",
              name: "affinity graph",
              status: "APPROVED",
              sourceSubType: "RDF_SPARQL",
            },
          ],
        },
      ],
    },
  }),
}));

// Cloudscape's FileUpload sets `input.files`, which the test DOM does not allow; a plain input stands in.
vi.mock("@cloudscape-design/components/file-upload", () => ({
  default: ({
    onChange,
  }: {
    onChange: (e: { detail: { value: File[] } }) => void;
  }) => (
    <input
      type="file"
      onChange={(e) =>
        onChange({ detail: { value: Array.from(e.target.files ?? []) } })
      }
    />
  ),
}));

const NS = "ns-1";
const OSSIE = JSON.stringify({ version: "0.2.0.dev0", name: "m" });
const NATIVE = JSON.stringify({ format: "coa-native-governed-model" });
const OSI = "osi_spec_version: '1.0'\nmetrics: []\n";

const json = (content: string, name: string) =>
  new File([content], name, { type: "application/json" });

describe("MetricImportModal", () => {
  const onResult = vi.fn();
  const onImportOsi = vi.fn();
  const onDismiss = vi.fn();

  beforeEach(() => {
    mockImport.mockReset();
    onResult.mockReset();
    onImportOsi.mockReset();
    onDismiss.mockReset();
  });

  function open() {
    const view = render(
      <MetricImportModal
        namespaceId={NS}
        visible
        onDismiss={onDismiss}
        onResult={onResult}
        onImportOsi={onImportOsi}
        osiPending={false}
      />,
    );
    const input = view.baseElement.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    return { dialog: within(screen.getByRole("dialog")), input };
  }

  it("is one dialog for every format", () => {
    const { dialog } = open();
    expect(dialog.getByText("Import metrics")).toBeInTheDocument();
    expect(
      dialog.getByText(
        "An OSI 1.0, Ossie 0.2 or COA-native file. The format is read from the file.",
      ),
    ).toBeInTheDocument();
  });

  it("an OSI 1.0 file goes to the OSI import, and nothing to the interchange import", async () => {
    const { dialog, input } = open();
    const chosen = new File([OSI], "m.osi.yaml", {
      type: "application/x-yaml",
    });
    await userEvent.upload(input, chosen);
    expect(await dialog.findByText("Format: OSI 1.0")).toBeInTheDocument();
    await userEvent.click(dialog.getByRole("button", { name: "Import" }));
    expect(onImportOsi).toHaveBeenCalledWith(chosen);
    expect(mockImport).not.toHaveBeenCalled();
  });

  it("rejects oversized files before reading them", async () => {
    const { dialog, input } = open();
    const chosen = new File(["x".repeat(3 * 1024 * 1024 + 1)], "big.yaml");
    const read = vi.spyOn(chosen, "text");
    await userEvent.upload(input, chosen);
    expect(
      await dialog.findByText(
        "Metric files for upload must be 3 MiB or smaller.",
      ),
    ).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Import" })).toBeDisabled();
    expect(read).not.toHaveBeenCalled();
  });

  it("a COA-native file goes to the interchange import, with no data source choice, and the count is reported", async () => {
    mockImport.mockImplementation(
      (_: unknown, opts: { onSuccess: (r: unknown) => void }) =>
        opts.onSuccess({ format: "coa-native", imported: 7 }),
    );
    const { dialog, input } = open();
    const chosen = json(NATIVE, "tv.coa-native.json");
    await userEvent.upload(input, chosen);
    expect(
      await dialog.findByText("Format: COA-native (graph definitions)"),
    ).toBeInTheDocument();
    expect(
      dialog.queryByText("Target data source (optional)"),
    ).not.toBeInTheDocument();
    await userEvent.click(dialog.getByRole("button", { name: "Import" }));
    expect(mockImport).toHaveBeenCalledWith(
      { file: chosen },
      expect.anything(),
    );
    expect(onImportOsi).not.toHaveBeenCalled();
    expect(onResult).toHaveBeenCalledWith({
      type: "success",
      message: "Imported 7 objects from a COA-native file.",
    });
  });

  it.each([2, 1])(
    "reports the service's Ossie imported count %s in the success banner",
    async (imported) => {
      mockImport.mockImplementation(
        (_: unknown, opts: { onSuccess: (r: unknown) => void }) =>
          opts.onSuccess({ format: "ossie", imported }),
      );
      const { dialog, input } = open();
      await userEvent.upload(input, json(OSSIE, "orders.ossie.json"));
      await dialog.findByText("Format: Ossie 0.2 (SQL definitions)");
      await userEvent.click(dialog.getByRole("button", { name: "Import" }));
      expect(onResult).toHaveBeenCalledWith({
        type: "success",
        message: `Imported ${imported} objects from an Ossie 0.2 file.`,
      });
    },
  );

  it("an Ossie file offers the workspace's SQL sources as its target, and sends the chosen one", async () => {
    const { dialog, input } = open();
    const chosen = json(OSSIE, "dbt.ossie.json");
    await userEvent.upload(input, chosen);
    expect(
      await dialog.findByText("Format: Ossie 0.2 (SQL definitions)"),
    ).toBeInTheDocument();
    expect(
      dialog.getByText("Target data source (optional)"),
    ).toBeInTheDocument();
    await userEvent.click(
      dialog.getByRole("button", { name: /the file names its own sources/i }),
    );
    expect(dialog.queryByText("affinity graph")).not.toBeInTheDocument();
    await userEvent.click(dialog.getByText("sales warehouse"));
    await userEvent.click(dialog.getByRole("button", { name: "Import" }));
    expect(mockImport).toHaveBeenCalledWith(
      { file: chosen, dataSourceId: "ds-sql" },
      expect.anything(),
    );
  });

  it("an Ossie file with no target chosen sends the file alone, as before", async () => {
    const { dialog, input } = open();
    const chosen = json(OSSIE, "sql.ossie.json");
    await userEvent.upload(input, chosen);
    await dialog.findByText("Format: Ossie 0.2 (SQL definitions)");
    await userEvent.click(dialog.getByRole("button", { name: "Import" }));
    expect(mockImport).toHaveBeenCalledWith(
      { file: chosen },
      expect.anything(),
    );
  });

  it("a file of no known format is named before any upload and cannot be imported", async () => {
    const { dialog, input } = open();
    await userEvent.upload(input, json('{"hello": 1}', "other.json"));
    expect(
      await dialog.findByText(
        "The file is neither an OSI 1.0, an Ossie 0.2 nor a COA-native document.",
      ),
    ).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Import" })).toBeDisabled();
    expect(mockImport).not.toHaveBeenCalled();
    expect(onImportOsi).not.toHaveBeenCalled();
  });

  it("a file that cannot be read says so and cannot be imported", async () => {
    const { dialog, input } = open();
    const unreadable = json(OSSIE, "sql.ossie.json");
    vi.spyOn(unreadable, "text").mockRejectedValue(new Error("gone"));
    await userEvent.upload(input, unreadable);
    expect(
      await dialog.findByText("The file could not be read. Choose it again."),
    ).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Import" })).toBeDisabled();
    expect(mockImport).not.toHaveBeenCalled();
  });

  it("Import stays disabled until a file is chosen", () => {
    const { dialog } = open();
    expect(dialog.getByRole("button", { name: "Import" })).toBeDisabled();
  });

  it("an interchange import failure is reported", async () => {
    mockImport.mockImplementation(
      (_: unknown, opts: { onError: (e: Error) => void }) =>
        opts.onError(new Error("duplicate_name")),
    );
    const { dialog, input } = open();
    await userEvent.upload(input, json(OSSIE, "tv.ossie.json"));
    await dialog.findByText("Format: Ossie 0.2 (SQL definitions)");
    await userEvent.click(dialog.getByRole("button", { name: "Import" }));
    await waitFor(() =>
      expect(onResult).toHaveBeenCalledWith({
        type: "error",
        message: "Import failed: duplicate_name",
      }),
    );
  });

  const LOSSES = [
    {
      object: "metric:gross_profit",
      path: "expression",
      reason: "metric_not_stored",
      message: "measure text 'SUM(a) - SUM(b)' is outside the measure grammar",
    },
    {
      object: "dataset:users",
      path: "",
      reason: "dataset_not_stored",
      message: "dataset.source.table must be a name",
    },
  ];

  async function refusedWithLosses() {
    mockImport.mockImplementationOnce(
      (_: unknown, opts: { onError: (e: Error) => void }) =>
        opts.onError(
          new ApiError(400, "unsupported_syntax", "outside", LOSSES),
        ),
    );
    const view = open();
    const chosen = json(OSSIE, "dbt.ossie.json");
    await userEvent.upload(view.input, chosen);
    await view.dialog.findByText("Format: Ossie 0.2 (SQL definitions)");
    await userEvent.click(view.dialog.getByRole("button", { name: "Import" }));
    return { ...view, chosen };
  }

  it("a file that would lose items shows every loss and imports nothing until the user accepts", async () => {
    const { dialog } = await refusedWithLosses();
    expect(
      await dialog.findByText("2 items in this file cannot be stored"),
    ).toBeInTheDocument();
    for (const loss of LOSSES)
      expect(
        dialog.getByText(`${loss.object}: ${loss.message}`),
      ).toBeInTheDocument();
    expect(onResult).not.toHaveBeenCalled();
    expect(onDismiss).not.toHaveBeenCalled();
    expect(
      dialog.getByRole("button", { name: "Import the rest" }),
    ).toBeEnabled();
  });

  it("Import the rest sends the same file with acceptLosses, and the result names what was not stored", async () => {
    const { dialog, chosen } = await refusedWithLosses();
    mockImport.mockImplementationOnce(
      (_: unknown, opts: { onSuccess: (r: unknown) => void }) =>
        opts.onSuccess({
          format: "ossie",
          imported: 4,
          lost: 2,
          losses: LOSSES,
        }),
    );
    await userEvent.click(
      await dialog.findByRole("button", { name: "Import the rest" }),
    );
    expect(mockImport).toHaveBeenLastCalledWith(
      { file: chosen, acceptLosses: true },
      expect.anything(),
    );
    expect(onResult).toHaveBeenCalledWith({
      type: "warning",
      message:
        "Imported 4 objects from an Ossie 0.2 file. 2 items were not stored: " +
        "metric:gross_profit (measure text 'SUM(a) - SUM(b)' is outside the measure grammar), " +
        "dataset:users (dataset.source.table must be a name).",
    });
  });

  it("a loss the import accepts without asking is still named in the result, never silent", async () => {
    const day = {
      object: "field:orders.day",
      path: "expression",
      reason: "computed_field",
      message: "a computed field is not stored as a field",
    };
    mockImport.mockImplementation(
      (_: unknown, opts: { onSuccess: (r: unknown) => void }) =>
        opts.onSuccess({
          format: "ossie",
          imported: 3,
          lost: 1,
          losses: [day],
        }),
    );
    const { dialog, input } = open();
    await userEvent.upload(input, json(OSSIE, "dbt.ossie.json"));
    await dialog.findByText("Format: Ossie 0.2 (SQL definitions)");
    await userEvent.click(dialog.getByRole("button", { name: "Import" }));
    expect(onResult).toHaveBeenCalledWith({
      type: "warning",
      message:
        "Imported 3 objects from an Ossie 0.2 file. 1 item was not stored: " +
        "field:orders.day (a computed field is not stored as a field).",
    });
  });

  it("choosing another target source clears the losses shown: they were previewed for the first", async () => {
    const { dialog } = await refusedWithLosses();
    await dialog.findByText("2 items in this file cannot be stored");
    await userEvent.click(
      dialog.getByRole("button", { name: /the file names its own sources/i }),
    );
    await userEvent.click(dialog.getByText("sales warehouse"));
    expect(
      dialog.queryByText("2 items in this file cannot be stored"),
    ).not.toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Import" })).toBeEnabled();
  });

  it("choosing another file clears the losses shown", async () => {
    const { dialog, input } = await refusedWithLosses();
    await dialog.findByText("2 items in this file cannot be stored");
    await userEvent.upload(input, json(NATIVE, "g.coa-native.json"));
    await dialog.findByText("Format: COA-native (graph definitions)");
    expect(
      dialog.queryByText("2 items in this file cannot be stored"),
    ).not.toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Import" })).toBeEnabled();
  });
});

const ExportHarness: React.FC<{ onResult: (r: unknown) => void }> = ({
  onResult,
}) => {
  const { run } = useInterchangeExport(NS, onResult);
  return <button onClick={() => run()}>run export</button>;
};

describe("useInterchangeExport", () => {
  const onResult = vi.fn();

  beforeEach(() => {
    mockExport.mockReset();
    onResult.mockReset();
    URL.createObjectURL = vi.fn(() => "blob:x");
    URL.revokeObjectURL = vi.fn();
  });

  it("downloads one file per type", async () => {
    const clicked: string[] = [];
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push(this.download);
      });
    mockExport.mockImplementation(
      (_: unknown, opts: { onSuccess: (f: unknown) => void }) =>
        opts.onSuccess({
          files: [
            { name: `${NS}.ossie.json`, content: "{}" },
            { name: `${NS}.coa-native.json`, content: "{}" },
          ],
          notExported: [],
        }),
    );
    render(<ExportHarness onResult={onResult} />);
    await userEvent.click(screen.getByRole("button", { name: "run export" }));
    expect(clicked).toEqual([`${NS}.ossie.json`, `${NS}.coa-native.json`]);
    expect(onResult).toHaveBeenCalledWith({
      type: "success",
      message: `Exported 2 files: ${NS}.ossie.json (SQL definitions), ${NS}.coa-native.json (graph definitions).`,
    });
    click.mockRestore();
  });

  it("names what neither file holds, and where legacy-store metrics go", async () => {
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    mockExport.mockImplementation(
      (_: unknown, opts: { onSuccess: (f: unknown) => void }) =>
        opts.onSuccess({
          files: [{ name: `${NS}.coa-native.json`, content: "{}" }],
          notExported: [
            { object: "metric:console_count", reason: "legacy_metric" },
            { object: "metric:ledger_balance", reason: "unregistered_source" },
          ],
        }),
    );
    render(<ExportHarness onResult={onResult} />);
    await userEvent.click(screen.getByRole("button", { name: "run export" }));
    expect(onResult).toHaveBeenCalledWith({
      type: "warning",
      message:
        `Exported 1 file: ${NS}.coa-native.json (graph definitions). ` +
        "Not in either file: metric:console_count (legacy_metric), metric:ledger_balance (unregistered_source). " +
        "These metrics are not included in the JSON export. Export them using OSI 1.0.",
    });
  });

  it("an export failure is reported", async () => {
    mockExport.mockImplementation(
      (_: unknown, opts: { onError: (e: Error) => void }) =>
        opts.onError(new Error("unavailable")),
    );
    render(<ExportHarness onResult={onResult} />);
    await userEvent.click(screen.getByRole("button", { name: "run export" }));
    expect(onResult).toHaveBeenCalledWith({
      type: "error",
      message: "Export failed: unavailable",
    });
  });
});

describe("the composed import and export results in Japanese", () => {
  const onResult = vi.fn();

  beforeEach(() => {
    window.localStorage.setItem("scl.locale", "ja");
    mockImport.mockReset();
    mockExport.mockReset();
    onResult.mockReset();
  });
  afterEach(() => window.localStorage.removeItem("scl.locale"));

  it("lists the items an import did not store with 、", async () => {
    mockImport.mockImplementation(
      (_: unknown, opts: { onSuccess: (r: unknown) => void }) =>
        opts.onSuccess({
          format: "ossie",
          imported: 3,
          lost: 2,
          losses: [
            { object: "field:orders.day", message: "a computed field" },
            { object: "dataset:users", message: "no table" },
          ],
        }),
    );
    const view = render(
      <LocaleProvider>
        <MetricImportModal
          namespaceId={NS}
          visible
          onDismiss={vi.fn()}
          onResult={onResult}
          onImportOsi={vi.fn()}
          osiPending={false}
        />
      </LocaleProvider>,
    );
    const input = view.baseElement.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    await userEvent.upload(input, json(OSSIE, "dbt.ossie.json"));
    const dialog = within(screen.getByRole("dialog"));
    await dialog.findByText("形式: Ossie 0.2（SQL の定義）");
    await userEvent.click(dialog.getByRole("button", { name: "インポート" }));
    expect(onResult).toHaveBeenCalledWith({
      type: "warning",
      message:
        "Ossie 0.2 ファイルから 3 件のオブジェクトをインポートしました。" +
        "2 件の項目は保存されませんでした: " +
        "field:orders.day (a computed field)、dataset:users (no table)。",
    });
  });

  it("lists the exported files and what neither file holds with 、", async () => {
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    URL.createObjectURL = vi.fn(() => "blob:x");
    URL.revokeObjectURL = vi.fn();
    mockExport.mockImplementation(
      (_: unknown, opts: { onSuccess: (f: unknown) => void }) =>
        opts.onSuccess({
          files: [
            { name: `${NS}.ossie.json`, content: "{}" },
            { name: `${NS}.coa-native.json`, content: "{}" },
          ],
          notExported: [
            { object: "metric:console_count", reason: "legacy_metric" },
            { object: "metric:ledger_balance", reason: "unregistered_source" },
          ],
        }),
    );
    render(
      <LocaleProvider>
        <ExportHarness onResult={onResult} />
      </LocaleProvider>,
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "run export" }),
    );
    expect(onResult).toHaveBeenCalledWith({
      type: "warning",
      message:
        `2 件のファイルをエクスポートしました: ${NS}.ossie.json（SQL の定義）、${NS}.coa-native.json（グラフの定義）。` +
        "どちらのファイルにも含まれていないもの: metric:console_count (legacy_metric)、metric:ledger_balance (unregistered_source)。" +
        "これらのメトリクスは JSON エクスポートに含まれません。OSI 1.0 でエクスポートしてください。",
    });
  });
});
