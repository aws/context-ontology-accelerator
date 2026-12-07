// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderWithAppProviders } from "../../tests/helpers/render";
import { GovernedDeleteModal } from "./GovernedDeleteModal";
import { MetricImportModal } from "./MetricInterchange";

const idle = {
  mutate: vi.fn(),
  reset: vi.fn(),
  isPending: false,
  isError: false,
};
vi.mock("../api-hooks/use-graph-metric", () => ({
  useDeleteGovernedObject: () => idle,
}));
vi.mock("../api-hooks/use-interchange", async (original) => ({
  ...(await original<typeof import("../api-hooks/use-interchange")>()),
  useImportInterchangeFile: () => idle,
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: {
      pages: [
        {
          items: [
            {
              sourceId: "source",
              name: "Warehouse",
              status: "APPROVED",
              sourceSubType: "GLUE_DATABASE",
            },
          ],
        },
      ],
    },
  }),
}));
vi.mock("@cloudscape-design/components/file-upload", () => ({
  default: ({
    onChange,
  }: {
    onChange: (event: { detail: { value: File[] } }) => void;
  }) => (
    <input
      type="file"
      aria-label="File"
      onChange={(event) =>
        onChange({ detail: { value: Array.from(event.target.files ?? []) } })
      }
    />
  ),
}));
afterEach(() => window.localStorage.removeItem("scl.locale"));

describe.each([
  {
    locale: "en",
    deleteText: "It is removed from this namespace. This cannot be undone.",
    importText:
      "Choose the data source in this namespace for datasets imported from another tool. A file exported from COA names its own sources.",
  },
  {
    locale: "ja",
    deleteText: "この名前空間から削除されます。この操作は元に戻せません。",
    importText:
      "他のツールからインポートするデータセットの格納先として、この名前空間のデータソースを選択してください。COA からエクスポートしたファイルは自身のソースを指定します。",
  },
])("metric dialogs in $locale", ({ locale, deleteText, importText }) => {
  it("describes deletion from a namespace", async () => {
    window.localStorage.setItem("scl.locale", locale);
    renderWithAppProviders(
      <GovernedDeleteModal
        namespaceId="ns"
        kind="metric"
        id="metric"
        name="metric"
        onClose={vi.fn()}
        onDeleted={vi.fn()}
      />,
    );
    await waitFor(() =>
      expect(screen.getByRole("dialog")).toHaveTextContent(deleteText),
    );
  });

  it("describes the import target as a data source in this namespace", async () => {
    window.localStorage.setItem("scl.locale", locale);
    renderWithAppProviders(
      <MetricImportModal
        namespaceId="ns"
        visible
        onDismiss={vi.fn()}
        onResult={vi.fn()}
        onImportOsi={vi.fn()}
        osiPending={false}
      />,
    );
    await userEvent.upload(
      screen.getByLabelText("File"),
      new File(
        [JSON.stringify({ version: "0.2.0.dev0", name: "m" })],
        "metrics.json",
        { type: "application/json" },
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole("dialog")).toHaveTextContent(importText),
    );
  });
});
