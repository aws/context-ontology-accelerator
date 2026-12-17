// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type {
  OntologyVersion,
  OntologyVersionDetail,
} from "../../../services/ontology-engine";
import { ChangesTable } from "./VersionDetailsPanel";

const V2: OntologyVersion = {
  version: 2,
  status: "PUBLISHED",
  parentVersion: 1,
  ontologyId: "o",
  source: "PROPOSAL",
};

const DIFF: OntologyVersionDetail["diff"] = {
  classes: {
    added: ["https://e/o#Order", "https://e/o#Claim"],
    removed: ["https://e/o#Legacy"],
    changed: [],
  },
  objectProperties: {
    added: ["https://e/o#placedBy"],
    removed: [],
    changed: ["https://e/o#covers"],
  },
  datatypeProperties: {
    added: ["https://e/o#amount"],
    removed: [],
    changed: [],
  },
};

function loaded(diff: OntologyVersionDetail["diff"]): OntologyVersionDetail {
  return {
    version: V2,
    manifest: {},
    diff,
    downloadUrls: {},
    breakingMetrics: [],
  };
}

function table(
  version: OntologyVersion = V2,
  detail: OntologyVersionDetail = loaded(DIFF),
) {
  return (
    <MemoryRouter>
      <ChangesTable namespace="ns 1" version={version} detail={detail} />
    </MemoryRouter>
  );
}

function changesTable(): HTMLElement {
  return screen.getByRole("table", { name: /^Changes/ });
}

/** The name of each row of the change table, in order. */
function rowNames(): string[] {
  return within(changesTable())
    .queryAllByRole("rowheader")
    .map((cell) => cell.textContent ?? "");
}

function filterText(text: string) {
  fireEvent.change(screen.getByRole("searchbox", { name: "Filter changes" }), {
    target: { value: text },
  });
}

/** Picks `option` in the select labelled `label`. */
async function choose(label: string, option: RegExp) {
  fireEvent.mouseDown(screen.getByRole("button", { name: new RegExp(label) }));
  const item = await screen.findByRole("option", { name: option });
  fireEvent.mouseUp(item);
  fireEvent.click(item);
}

describe("ChangesTable", () => {
  it("lists every term with its change, kind, name and IRI, removed first", () => {
    render(table());
    expect(rowNames()).toEqual([
      "Legacy",
      "covers",
      "Claim",
      "Order",
      "placedBy",
      "amount",
    ]);
    const [legacy] = within(changesTable()).getAllByRole("row").slice(1);
    expect(within(legacy).getByText("Removed")).toBeInTheDocument();
    expect(within(legacy).getByText("Class")).toBeInTheDocument();
    expect(within(legacy).getByText("https://e/o#Legacy")).toBeInTheDocument();
    expect(
      within(legacy).getByRole("button", { name: "Copy IRI" }),
    ).toBeInTheDocument();
    // A short IRI shows whole, with no tooltip to repeat it.
    expect(
      within(legacy).getByText("https://e/o#Legacy").closest("[title]"),
    ).toBeNull();
    // The header names the version they are compared with, and links it.
    const heading = screen.getByRole("heading", { name: /^Changes/ });
    expect(heading).toHaveTextContent("Changes from v1 (6)");
    expect(within(heading).getByRole("link", { name: "v1" })).toHaveAttribute(
      "href",
      "/namespaces/ns%201/ontology/versions/1",
    );
  });

  it("shows a long IRI by its end, with the whole IRI to copy and as the tooltip", async () => {
    const long =
      "https://coa.example.com/ns/1234/ontology/unstructured/class/Premium-customer";
    render(
      table(
        V2,
        loaded({
          classes: { added: [long], removed: [], changed: [] },
          objectProperties: { added: [], removed: [], changed: [] },
          datatypeProperties: { added: [], removed: [], changed: [] },
        }),
      ),
    );
    const [row] = within(changesTable()).getAllByRole("row").slice(1);
    const shown = within(row).getByText("…/class/Premium-customer");
    expect(shown.closest("[title]")).toHaveAttribute("title", long);
    expect(within(row).queryByText(long)).toBeNull();
    // The whole IRI opens from it too, for a keyboard or a touch screen.
    fireEvent.click(shown);
    expect(await screen.findByText(long)).toBeInTheDocument();
    // Copy IRI copies the whole IRI, not what the cell shows.
    const writeText = vi.fn().mockResolvedValue(undefined);
    const own = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    try {
      fireEvent.click(within(row).getByRole("button", { name: "Copy IRI" }));
      expect(writeText).toHaveBeenCalledWith(long);
    } finally {
      if (own) Object.defineProperty(navigator, "clipboard", own);
      else delete (navigator as { clipboard?: unknown }).clipboard;
    }
  });

  it("tells two attributes of one name apart by the class in their IRIs", () => {
    const NS = "https://coa.example.com/ns/1234/ontology/unstructured";
    render(
      table(
        V2,
        loaded({
          classes: { added: [], removed: [], changed: [] },
          objectProperties: { added: [], removed: [], changed: [] },
          datatypeProperties: {
            added: [
              `${NS}/Company/DatatypeProperty/name`,
              `${NS}/Person/DatatypeProperty/name`,
            ],
            removed: [],
            changed: [],
          },
        }),
      ),
    );
    expect(
      within(changesTable()).getByText("…/Company/DatatypeProperty/name"),
    ).toBeInTheDocument();
    expect(
      within(changesTable()).getByText("…/Person/DatatypeProperty/name"),
    ).toBeInTheDocument();
  });

  it("finds rows by what they show: name, IRI, change or kind", () => {
    render(table());
    filterText("ord");
    expect(rowNames()).toEqual(["Order"]);
    expect(screen.getByRole("heading", { name: /^Changes/ })).toHaveTextContent(
      "Changes from v1 (1/6)",
    );
    // Shown beside the filter, and read out.
    expect(screen.getAllByText("1 matches").length).toBeGreaterThan(0);

    filterText("e/o#cl");
    expect(rowNames()).toEqual(["Claim"]);
    filterText("attribute");
    expect(rowNames()).toEqual(["amount"]);
    filterText("changed");
    expect(rowNames()).toEqual(["covers"]);
  });

  it("filters by change and by kind, each option with its count", async () => {
    render(table());
    fireEvent.mouseDown(
      screen.getByRole("button", { name: /Filter by change/ }),
    );
    expect(
      await screen.findByRole("option", { name: /Added 4/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: /Removed 1/ }),
    ).toBeInTheDocument();
    const changed = screen.getByRole("option", { name: /Changed 1/ });
    fireEvent.mouseUp(changed);
    fireEvent.click(changed);
    expect(rowNames()).toEqual(["covers"]);

    await choose("Filter by change", /Added/);
    await choose("Filter by kind", /Classes 3/);
    expect(rowNames()).toEqual(["Claim", "Order"]);
    expect(screen.getByRole("heading", { name: /^Changes/ })).toHaveTextContent(
      "Changes from v1 (2/6)",
    );
  });

  it("offers to clear the filters when nothing matches", async () => {
    render(table());
    await choose("Filter by kind", /Attributes/);
    filterText("Order");
    expect(rowNames()).toEqual([]);
    expect(screen.getByText("No matches")).toBeInTheDocument();
    expect(
      screen.getByText("No changes match the filter."),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    expect(rowNames()).toHaveLength(6);
    expect(
      screen.getByRole("searchbox", { name: "Filter changes" }),
    ).toHaveValue("");
    expect(
      screen.getByRole("button", { name: /Filter by kind/ }),
    ).toHaveTextContent("All kinds");
  });

  it("shows 20 changes a page", () => {
    const many = Array.from(
      { length: 25 },
      (_, i) => `https://e/o#C${String(i).padStart(2, "0")}`,
    );
    render(
      table(V2, loaded({ classes: { added: many, removed: [], changed: [] } })),
    );
    expect(rowNames()).toHaveLength(20);
    expect(rowNames()[0]).toBe("C00");
    fireEvent.click(screen.getByRole("button", { name: "2" }));
    expect(rowNames()).toEqual(["C20", "C21", "C22", "C23", "C24"]);
  });

  it("keeps the filter and the page when the page's polls render it again", () => {
    const view = render(table());
    filterText("order");
    view.rerender(table({ ...V2 }, loaded(DIFF)));
    expect(rowNames()).toEqual(["Order"]);
  });

  it("says when a version changed nothing", () => {
    render(table(V2, loaded({})));
    expect(
      screen.getByText("No changes compared with v1."),
    ).toBeInTheDocument();
  });

  it("says in its header that a version without a base is the first, so every term is added", () => {
    render(table({ ...V2, version: 3, parentVersion: null }));
    const heading = screen.getByRole("heading", { name: /^First version/ });
    expect(heading).toHaveTextContent("First version: every term is added (6)");
    expect(within(heading).queryByRole("link")).toBeNull();
  });
});
