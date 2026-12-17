// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
  act,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi, beforeEach, onTestFinished } from "vitest";
import {
  Inspector,
  type InspectorProps,
  type InspectorWriteOutcome,
} from "./Inspector";
import type {
  StudioTerm,
  StudioTermHit,
  StudioTermProperty,
  StudioTermRef,
} from "../../../services/studio";

const CUSTOMER = "http://e/o#Customer";
const PARTY = "http://e/o#Party";
const VIP = "http://e/o#VipCustomer";
const ORDER = "http://e/o#Order";
const EMAIL = "http://e/o#customer_email";
const PLACED = "http://e/o#placed";
const FIBO_AGENT = "https://fibo/Agent";
const FIBO_ORDER = "https://fibo/Order";
const XSD = "http://www.w3.org/2001/XMLSchema#";

const PARTY_REF: StudioTermRef = { iri: PARTY, label: "Party", declared: true };
const FIBO_REF: StudioTermRef = {
  iri: FIBO_AGENT,
  label: "FIBO Agent",
  declared: false,
};

const EMAIL_PROPERTY: StudioTermProperty = {
  iri: EMAIL,
  label: "email",
  kind: "datatypeProperty",
  direction: "outgoing",
  other: `${XSD}string`,
  otherLabel: "string",
  otherDeclared: false,
};

const CLASS_TERM: StudioTerm = {
  iri: CUSTOMER,
  kind: "class",
  label: "Customer",
  labels: [{ value: "Customer", lang: null }],
  altLabels: [],
  comment: "A buyer",
  editable: true,
  parents: [PARTY_REF],
  children: [],
  matches: [{ target: FIBO_AGENT, kind: "exact" }],
  properties: [EMAIL_PROPERTY],
  mappings: [
    { triplesMap: "http://e/o#TriplesMap_Customer", table: "customer" },
  ],
};

const PROPERTY_TERM: StudioTerm = {
  iri: EMAIL,
  kind: "datatypeProperty",
  label: "email",
  labels: [],
  altLabels: [],
  comment: "",
  editable: true,
  domain: [{ iri: CUSTOMER, label: "Customer", declared: true }],
  range: [{ iri: `${XSD}string`, label: "string", declared: false }],
  mappings: [{ triplesMap: "http://e/o#TriplesMap_Customer", column: "email" }],
};

/** An attribute no column backs (one the designer added): only its datatype can change. */
const UNMAPPED_PROPERTY_TERM: StudioTerm = { ...PROPERTY_TERM, mappings: [] };

const OBJECT_PROPERTY_TERM: StudioTerm = {
  iri: PLACED,
  kind: "objectProperty",
  label: "placed",
  labels: [],
  altLabels: [],
  comment: "",
  editable: true,
  domain: [{ iri: CUSTOMER, label: "Customer", declared: true }],
  range: [{ iri: ORDER, label: "Order", declared: true }],
  mappings: [],
};

/** Pick `option` in the Cloudscape Select labelled `label` (it opens on mousedown, picks on mouseup). */
function pickOption(label: RegExp, option: string) {
  fireEvent.mouseDown(screen.getByRole("button", { name: label }));
  const match = screen
    .getAllByRole("option")
    .find((o) => within(o).queryAllByText(option).length > 0);
  if (!match) throw new Error(`No option ${option}`);
  fireEvent.mouseUp(match);
}

type Rendered = InspectorProps & {
  rerender: (overrides: Partial<InspectorProps>) => void;
};

function renderInspector(overrides: Partial<InspectorProps> = {}): Rendered {
  let props: InspectorProps = {
    term: CLASS_TERM,
    loading: false,
    editable: true,
    busy: false,
    onApply: vi.fn().mockResolvedValue(true),
    search: vi.fn().mockResolvedValue([]),
    onOpenTerm: vi.fn(),
    ...overrides,
  };
  const view = render(<Inspector {...props} />);
  return Object.assign(props, {
    rerender(next: Partial<InspectorProps>) {
      props = { ...props, ...next };
      view.rerender(<Inspector {...props} />);
    },
  });
}

/** The ops of the last `onApply` call; `toStrictEqual` on it also catches an extra key or an explicit undefined. */
function sent(p: InspectorProps): unknown {
  const calls = vi.mocked(p.onApply).mock.calls;
  return calls[calls.length - 1]?.[0];
}

/** Types in a designer term picker and picks the hit it offers. */
async function searchAndPick(
  p: InspectorProps,
  field: string,
  hit: StudioTermHit,
) {
  vi.mocked(p.search).mockResolvedValue([hit]);
  const input = screen.getByRole("combobox", { name: field });
  fireEvent.focus(input);
  // A query the label does not contain: highlighting a match splits the option's text.
  fireEvent.change(input, { target: { value: "zzz" } });
  fireEvent.mouseUp(
    await screen.findByRole("option", { name: new RegExp(hit.label) }),
  );
}

/** Choose `name` in the Inspector's Actions menu. */
async function chooseAction(name: string) {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Actions" }));
  await user.click(await screen.findByRole("menuitem", { name }));
}

/** Off: disabled, or aria-disabled where the button says why. */
function isOff(name: string | RegExp): boolean {
  const button = screen.getByRole("button", { name });
  return (
    (button as HTMLButtonElement).disabled ||
    button.getAttribute("aria-disabled") === "true"
  );
}

/** The titles of the Inspector's sections, in order. */
function sections(): (string | null)[] {
  return screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
}

/** A promise the test settles, as a write the page has not answered yet. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

const DENIED = "Your role on this namespace does not allow this.";

describe("Inspector", () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  describe("states", () => {
    it("asks for a selection when nothing is selected", () => {
      renderInspector({ term: null });
      // One empty state: a heading and one line.
      expect(
        screen.getByRole("heading", { level: 2, name: "No class selected" }),
      ).toBeTruthy();
      expect(
        screen.getByText(
          "Select a class in the graph, or find one below, to inspect and edit it.",
        ),
      ).toBeTruthy();
    });

    it("asks for a class to inspect, not to edit, where nothing can change", () => {
      renderInspector({ term: null, readOnly: true });
      expect(
        screen.getByRole("heading", { level: 2, name: "No class selected" }),
      ).toBeTruthy();
      expect(
        screen.getByText(
          "Select a class in the graph, or find one below, to inspect it.",
        ),
      ).toBeTruthy();
      expect(screen.queryByText(/inspect and edit/)).toBeNull();
    });

    it("finds a class to inspect from the empty state, read-only drafts included", async () => {
      const p = renderInspector({ term: null, readOnly: true });
      await searchAndPick(p, "Find a class to inspect", {
        iri: "http://e/o#Customer",
        label: "Customer",
        kind: "class",
      });
      expect(p.search).toHaveBeenCalledWith("zzz", "class");
      expect(p.onOpenTerm).toHaveBeenCalledWith("http://e/o#Customer");
      // The box goes with the empty state: once the class shows, its title has the focus.
      p.rerender({ term: null, loading: true });
      p.rerender({ term: CLASS_TERM, loading: false });
      await waitFor(() =>
        expect(
          document.activeElement?.getAttribute("data-inspector-focus"),
        ).toBe(""),
      );
      expect(document.activeElement?.textContent).toContain("Customer");
    });

    it("shows no forms while a term is loading", () => {
      renderInspector({ loading: true });
      expect(screen.getByText("Loading")).toBeTruthy();
      expect(screen.queryByLabelText("Label")).toBeNull();
      expect(screen.queryByText(/Select a class in the graph/)).toBeNull();
    });

    it("keeps nothing typed for one class when another class is selected", () => {
      const p = renderInspector();
      fireEvent.change(screen.getByLabelText("Grounding target"), {
        target: { value: "https://fibo/Typed" },
      });
      p.rerender({ term: { ...CLASS_TERM, iri: VIP, label: "VIP customer" } });
      expect(
        (screen.getByLabelText("Grounding target") as HTMLInputElement).value,
      ).toBe(FIBO_AGENT);
    });

    it("starts the forms again for another term, and again when the saved values change", () => {
      const p = renderInspector();
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Typed for Customer" },
      });
      // Another term: nothing typed for Customer may reach it.
      p.rerender({ term: PROPERTY_TERM });
      expect((screen.getByLabelText("Label") as HTMLInputElement).value).toBe(
        "email",
      );
      // The same term, saved: the form shows what the draft now says.
      p.rerender({ term: { ...PROPERTY_TERM, label: "e-mail" } });
      expect((screen.getByLabelText("Label") as HTMLInputElement).value).toBe(
        "e-mail",
      );
    });

    it("keeps what was typed when the saved value changes under it, and follows the saved value otherwise", () => {
      const p = renderInspector();
      const label = () =>
        (screen.getByLabelText("Label") as HTMLInputElement).value;
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Clientele" },
      });
      // A later read of the same term, as after an undo: another label and description.
      p.rerender({
        term: {
          ...CLASS_TERM,
          label: "Client",
          labels: [{ value: "Client", lang: null }],
          comment: "A client",
        },
      });
      expect(label()).toBe("Clientele");
      expect(isOff("Save changes")).toBe(false);
      // The description was not edited: it shows the draft's.
      expect(
        (screen.getByLabelText("Description") as HTMLTextAreaElement).value,
      ).toBe("A client");

      // Saved, with spaces the save trims: the typed label is the draft's now.
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Clientele " },
      });
      p.rerender({
        term: {
          ...CLASS_TERM,
          label: "Clientele",
          labels: [{ value: "Clientele", lang: null }],
        },
      });
      expect(isOff("Save changes")).toBe(true);
      // So the label follows the draft again, here to the one an undo restores.
      p.rerender({ term: CLASS_TERM });
      expect(label()).toBe("Customer");
    });
  });

  describe("details and IRI", () => {
    it("saves a new label as set_label, without a lang when the label has none", () => {
      const p = renderInspector();
      expect(screen.queryByText(/^Language:/)).toBeNull();
      expect(isOff("Save changes")).toBe(true);
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "  Client " },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "set_label", iri: CUSTOMER, label: "Client" },
      ]);
    });

    it("saves the label in the language it is shown in", () => {
      const p = renderInspector({
        term: {
          ...CLASS_TERM,
          labels: [
            { value: "Customer", lang: "en" },
            { value: "고객", lang: "ko" },
          ],
        },
      });
      expect(screen.getByText("Language: en")).toBeTruthy();
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Client" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      expect(sent(p)).toStrictEqual([
        { op: "set_label", iri: CUSTOMER, label: "Client", lang: "en" },
      ]);
    });

    it("saves nothing for a blank label, or for text that only adds spaces", () => {
      renderInspector();
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "   " },
      });
      expect(isOff("Save changes")).toBe(true);
      expect(screen.getByText("Enter a label.")).toBeTruthy();
      // A description to save does not take the blank label with it.
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "Changed" },
      });
      expect(isOff("Save changes")).toBe(true);
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: " A buyer " },
      });
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Customer  " },
      });
      expect(screen.queryByText("Enter a label.")).toBeNull();
      expect(isOff("Save changes")).toBe(true);
    });

    it("saves the description as set_comment, and an empty one clears it", () => {
      const p = renderInspector();
      expect(isOff("Save changes")).toBe(true);
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      expect(sent(p)).toStrictEqual([
        { op: "set_comment", iri: CUSTOMER, comment: "" },
      ]);
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "Someone who buys" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      expect(sent(p)).toStrictEqual([
        { op: "set_comment", iri: CUSTOMER, comment: "Someone who buys" },
      ]);
    });

    it("saves a changed label and description together, as one change set", () => {
      const p = renderInspector({
        term: { ...CLASS_TERM, labels: [{ value: "Customer", lang: "en" }] },
      });
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Client" },
      });
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "Someone who buys" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      // One call is one change set: one revision, one Undo step.
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "set_label", iri: CUSTOMER, label: "Client", lang: "en" },
        { op: "set_comment", iri: CUSTOMER, comment: "Someone who buys" },
      ]);
    });

    it("puts both fields back on Cancel, and sends nothing", () => {
      const p = renderInspector();
      expect(isOff("Cancel")).toBe(true);
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Client" },
      });
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "Someone who buys" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect((screen.getByLabelText("Label") as HTMLInputElement).value).toBe(
        "Customer",
      );
      expect(
        (screen.getByLabelText("Description") as HTMLTextAreaElement).value,
      ).toBe("A buyer");
      expect(isOff("Cancel")).toBe(true);
      expect(isOff("Save changes")).toBe(true);
      expect(p.onApply).not.toHaveBeenCalled();
    });

    it("saves on Enter in the label, but not on an Enter that confirms an IME conversion", () => {
      const p = renderInspector();
      const label = screen.getByLabelText("Label");
      fireEvent.change(label, { target: { value: "顧客ランク" } });
      fireEvent.keyDown(label, { key: "Enter", isComposing: true });
      fireEvent.keyDown(label, { key: "Enter", keyCode: 229 });
      expect(p.onApply).not.toHaveBeenCalled();
      fireEvent.keyDown(label, { key: "Enter", keyCode: 13 });
      expect(sent(p)).toStrictEqual([
        { op: "set_label", iri: CUSTOMER, label: "顧客ランク" },
      ]);
    });

    it("keeps the focus in the label while the change Enter started runs, and saves it once", async () => {
      const write = deferred<boolean>();
      const p = renderInspector({
        onApply: vi.fn().mockReturnValue(write.promise),
      });
      const label = screen.getByLabelText("Label") as HTMLInputElement;
      label.focus();
      fireEvent.change(label, { target: { value: "Client" } });
      fireEvent.keyDown(label, { key: "Enter", keyCode: 13 });
      // The page runs the change.
      p.rerender({ busy: true });
      expect(label.readOnly).toBe(true);
      expect(label.disabled).toBe(false);
      expect(document.activeElement).toBe(label);
      fireEvent.keyDown(label, { key: "Enter", keyCode: 13 });
      expect(p.onApply).toHaveBeenCalledTimes(1);
      // Applied: the page shows the term again, as the change left it.
      await act(async () => write.resolve(true));
      p.rerender({
        busy: false,
        term: {
          ...CLASS_TERM,
          label: "Client",
          labels: [{ value: "Client", lang: null }],
        },
      });
      expect(screen.getByLabelText("Label")).toBe(label);
      expect(label.readOnly).toBe(false);
      expect(document.activeElement).toBe(label);
    });

    it("shows the whole IRI and copies it", async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      const own = Object.getOwnPropertyDescriptor(navigator, "clipboard");
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      try {
        renderInspector();
        expect(screen.getByText(CUSTOMER)).toBeTruthy();
        fireEvent.click(screen.getByRole("button", { name: "Copy IRI" }));
        expect(writeText).toHaveBeenCalledWith(CUSTOMER);
        expect(await screen.findByText("IRI copied")).toBeTruthy();
      } finally {
        if (own) Object.defineProperty(navigator, "clipboard", own);
        else delete (navigator as { clipboard?: unknown }).clipboard;
      }
    });

    it("changes the IRI in a dialog with change_iri and newIri", async () => {
      const p = renderInspector();
      await chooseAction("Change IRI");
      const dialog = screen.getByRole("dialog", {
        name: "Change the IRI of Customer",
      });
      const input = within(dialog).getByLabelText(
        "New IRI",
      ) as HTMLInputElement;
      // Prefilled and focused, ready for the edit.
      expect(input.value).toBe(CUSTOMER);
      await waitFor(() => expect(document.activeElement).toBe(input));
      const change = within(dialog).getByRole("button", {
        name: "Change IRI",
      }) as HTMLButtonElement;
      expect(change.disabled).toBe(true);
      fireEvent.change(input, { target: { value: " http://e/o#Client " } });
      expect(change.disabled).toBe(false);
      fireEvent.click(change);
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "change_iri", iri: CUSTOMER, newIri: "http://e/o#Client" },
      ]);
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("closes the IRI dialog on Cancel without a change, and gives the focus back to Actions", async () => {
      const p = renderInspector();
      await chooseAction("Change IRI");
      const dialog = screen.getByRole("dialog");
      fireEvent.change(within(dialog).getByLabelText("New IRI"), {
        target: { value: "http://e/o#Client" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(p.onApply).not.toHaveBeenCalled();
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "Actions" }),
      );
    });

    it("keeps a refused IRI and the reason in the dialog, and closes it once the page read the draft again", async () => {
      const onApply = vi.fn<InspectorProps["onApply"]>(
        async (_ops, onError) => {
          onError?.("http://e/o#Client already exists in the draft");
          return "failed";
        },
      );
      renderInspector({ onApply });
      await chooseAction("Change IRI");
      const dialog = screen.getByRole("dialog");
      const input = within(dialog).getByLabelText(
        "New IRI",
      ) as HTMLInputElement;
      fireEvent.change(input, { target: { value: "http://e/o#Client" } });
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Change IRI" }),
      );
      expect(
        await within(dialog).findByText(
          "http://e/o#Client already exists in the draft",
        ),
      ).toBeTruthy();
      expect(input.value).toBe("http://e/o#Client");
      // Another change came first: the page read the draft again and says so.
      onApply.mockResolvedValueOnce("reloaded");
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Change IRI" }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("changes the IRI on Enter, but not on an Enter that confirms an IME conversion", async () => {
      const p = renderInspector();
      await chooseAction("Change IRI");
      const input = within(screen.getByRole("dialog")).getByLabelText(
        "New IRI",
      );
      fireEvent.change(input, { target: { value: "http://e/o#顧客" } });
      fireEvent.keyDown(input, { key: "Enter", isComposing: true });
      fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
      expect(p.onApply).not.toHaveBeenCalled();
      fireEvent.keyDown(input, { key: "Enter", keyCode: 13 });
      expect(sent(p)).toStrictEqual([
        { op: "change_iri", iri: CUSTOMER, newIri: "http://e/o#顧客" },
      ]);
    });

    it("moves the focus to the title of the renamed term once it is shown", async () => {
      const write = deferred<InspectorWriteOutcome>();
      const p = renderInspector({ onApply: vi.fn(() => write.promise) });
      await chooseAction("Change IRI");
      const dialog = screen.getByRole("dialog");
      fireEvent.change(within(dialog).getByLabelText("New IRI"), {
        target: { value: "http://e/o#Client" },
      });
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Change IRI" }),
      );
      // The page selects the new IRI and reads it before the write resolves:
      // the dialog outlives the term it was opened from.
      p.rerender({ loading: true, term: null });
      expect(screen.getByRole("dialog")).toBeTruthy();
      p.rerender({
        loading: false,
        term: { ...CLASS_TERM, iri: "http://e/o#Client" },
      });
      await act(async () => write.resolve("applied"));
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(document.activeElement).toHaveTextContent("Customer Class");
      expect(document.activeElement?.closest("h2")).toBeTruthy();
    });
  });

  describe("hierarchy", () => {
    it("removes a parent with remove_parent", () => {
      const p = renderInspector();
      fireEvent.click(
        screen.getByRole("button", { name: "Remove parent Party" }),
      );
      expect(sent(p)).toStrictEqual([
        { op: "remove_parent", iri: CUSTOMER, parent: PARTY },
      ]);
    });

    it("adds a parent picked from the draft's classes, then empties the picker", async () => {
      const p = renderInspector();
      await searchAndPick(p, "Parents", {
        iri: "http://e/o#Agent",
        label: "Agent",
        kind: "class",
      });
      expect(p.search).toHaveBeenCalledWith("zzz", "class");
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "add_parent", iri: CUSTOMER, parent: "http://e/o#Agent" },
      ]);
      await waitFor(() =>
        expect(
          (
            screen.getByRole("combobox", {
              name: "Parents",
            }) as HTMLInputElement
          ).value,
        ).toBe(""),
      );
    });

    it("empties the parent picker as soon as a parent is picked, applied or not", async () => {
      // A refused add (the class is already a parent) must not leave the
      // picked class in the box for a second pick that fails the same way.
      const p = renderInspector({ onApply: vi.fn().mockResolvedValue(false) });
      await searchAndPick(p, "Parents", {
        iri: "http://e/o#Agent",
        label: "Agent",
        kind: "class",
      });
      await waitFor(() =>
        expect(
          (
            screen.getByRole("combobox", {
              name: "Parents",
            }) as HTMLInputElement
          ).value,
        ).toBe(""),
      );
      expect(p.onApply).toHaveBeenCalledTimes(1);
    });

    it("links a declared parent and shows an undeclared one as plain text", () => {
      const p = renderInspector({
        term: { ...CLASS_TERM, parents: [PARTY_REF, FIBO_REF] },
      });
      fireEvent.click(screen.getByRole("button", { name: "Party" }));
      expect(p.onOpenTerm).toHaveBeenCalledTimes(1);
      expect(p.onOpenTerm).toHaveBeenCalledWith(PARTY);

      expect(screen.queryByRole("button", { name: "FIBO Agent" })).toBeNull();
      const external = screen.getByText("FIBO Agent");
      expect(external.getAttribute("title")).toBe(FIBO_AGENT);
      expect(external.closest("a, button")).toBeNull();
      fireEvent.click(external);
      expect(p.onOpenTerm).toHaveBeenCalledTimes(1);

      // An external parent can still be taken away, in one click, as any
      // parent: no dialog, though only Undo brings it back.
      fireEvent.click(
        screen.getByRole("button", { name: "Remove parent FIBO Agent" }),
      );
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(sent(p)).toStrictEqual([
        { op: "remove_parent", iri: CUSTOMER, parent: FIBO_AGENT },
      ]);
    });

    it("links a declared subclass and shows an undeclared one as plain text", () => {
      const p = renderInspector({
        term: {
          ...CLASS_TERM,
          children: [
            { iri: VIP, label: "VIP customer", declared: true },
            { iri: "http://e/o#Loose", label: "Loose", declared: false },
          ],
        },
      });
      const subclasses = screen.getByRole("list", { name: "Subclasses" });
      fireEvent.click(
        within(subclasses).getByRole("button", { name: "VIP customer" }),
      );
      expect(p.onOpenTerm).toHaveBeenCalledWith(VIP);
      expect(screen.queryByRole("button", { name: "Loose" })).toBeNull();
      expect(screen.getByText("Loose").getAttribute("title")).toBe(
        "http://e/o#Loose",
      );
    });

    it("lists no subclasses for a class without them, unless the page can add one", () => {
      const onAction = vi.fn();
      const p = renderInspector();
      expect(screen.queryByText("Subclasses")).toBeNull();
      expect(screen.queryByRole("button", { name: "Add subclass" })).toBeNull();
      p.rerender({ onAction });
      expect(screen.getByText("Subclasses")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Add subclass" }));
      expect(onAction).toHaveBeenCalledWith({
        kind: "addSubclass",
        iri: CUSTOMER,
        label: "Customer",
      });
    });

    it("after a dialog of the page, moves the focus only once it has closed and the class it was opened for is gone", () => {
      const p = renderInspector({ onAction: vi.fn() });
      // The page's dialog takes the focus, and keeps it on its hidden buttons once closed.
      const inDialog = document.body.appendChild(
        document.createElement("button"),
      );
      onTestFinished(() => inDialog.remove());
      const ask = () => {
        fireEvent.click(screen.getByRole("button", { name: "Add subclass" }));
        p.rerender({ pageDialogOpen: true });
        inDialog.focus();
      };

      ask();
      // Cancelled with the class still shown: the dialog itself gives the
      // focus back to Add subclass.
      p.rerender({ pageDialogOpen: false });
      expect(document.activeElement).toBe(inDialog);

      ask();
      // Its write took the class away; the focus waits for the dialog to close.
      p.rerender({ term: null });
      expect(document.activeElement).toBe(inDialog);
      p.rerender({ pageDialogOpen: false });
      expect(document.activeElement).toBe(
        screen.getByText(
          "Select a class in the graph, or find one below, to inspect and edit it.",
        ).parentElement,
      );
    });

    it("counts the parents and subclasses in its header", () => {
      const p = renderInspector();
      expect(
        screen.getByRole("button", { name: "Hierarchy" }),
      ).toHaveAccessibleDescription("1 parent, 0 subclasses");
      p.rerender({
        term: {
          ...CLASS_TERM,
          parents: [PARTY_REF, FIBO_REF],
          children: [{ iri: VIP, label: "VIP customer", declared: true }],
        },
      });
      expect(
        screen.getByRole("button", { name: "Hierarchy" }),
      ).toHaveAccessibleDescription("2 parents, 1 subclass");
    });
  });

  describe("attributes and relationships", () => {
    const property = (
      label: string,
      kind: StudioTermProperty["kind"],
      direction: StudioTermProperty["direction"],
      other: string,
      otherDeclared = true,
    ): StudioTermProperty => ({
      iri: `http://e/o#${label.replace(/ /g, "_")}`,
      label,
      kind,
      direction,
      other,
      otherLabel: otherDeclared ? other.split("#")[1] : null,
      otherDeclared,
    });

    it("lists attributes and relationships apart, by label, with the relationships from the class first", () => {
      renderInspector({
        term: {
          ...CLASS_TERM,
          properties: [
            property(
              "treats",
              "objectProperty",
              "outgoing",
              "http://e/o#Disease",
            ),
            property(
              "dose",
              "datatypeProperty",
              "outgoing",
              `${XSD}string`,
              false,
            ),
            property(
              "prescribed",
              "objectProperty",
              "incoming",
              "http://e/o#Person",
            ),
            property(
              "administered date",
              "datatypeProperty",
              "outgoing",
              `${XSD}date`,
              false,
            ),
            property("brand", "objectProperty", "outgoing", "http://e/o#Brand"),
          ],
        },
      });
      const rows = (name: string) =>
        within(screen.getByRole("list", { name }))
          .getAllByRole("listitem")
          .map((li) => li.textContent);
      expect(
        screen.getByRole("button", { name: "Attributes (2)" }),
      ).toBeTruthy();
      expect(rows("Attributes")).toEqual([
        "administered date xsd:date",
        "dose xsd:string",
      ]);
      expect(
        screen.getByRole("button", { name: "Relationships (3)" }),
      ).toBeTruthy();
      expect(rows("Relationships")).toEqual([
        "brand to Brand",
        "treats to Disease",
        "prescribed from Person",
      ]);
    });

    it("asks before it deletes a property with delete_property", async () => {
      const p = renderInspector();
      fireEvent.click(
        screen.getByRole("button", { name: "Delete property email" }),
      );
      const dialog = screen.getByRole("dialog", { name: "Delete email" });
      expect(
        within(dialog).getByText(
          "This deletes the attribute email and any mappings of it from the draft. You can undo this.",
        ),
      ).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(p.onApply).not.toHaveBeenCalled();

      fireEvent.click(
        screen.getByRole("button", { name: "Delete property email" }),
      );
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Delete",
        }),
      );
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([{ op: "delete_property", iri: EMAIL }]);
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("moves the focus to the list's header once the deleted row is gone", async () => {
      const write = deferred<InspectorWriteOutcome>();
      const p = renderInspector({ onApply: vi.fn(() => write.promise) });
      fireEvent.click(
        screen.getByRole("button", { name: "Delete property email" }),
      );
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Delete",
        }),
      );
      p.rerender({ term: { ...CLASS_TERM, properties: [] } });
      await act(async () => write.resolve("applied"));
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "Attributes (0)" }),
      );
    });

    it("adds an attribute in a dialog with add_datatype_property", async () => {
      const p = renderInspector();
      fireEvent.click(screen.getByRole("button", { name: "Add attribute" }));
      const dialog = screen.getByRole("dialog", {
        name: "Add an attribute to Customer",
      });
      const label = within(dialog).getByLabelText("Attribute label");
      await waitFor(() => expect(document.activeElement).toBe(label));
      const save = within(dialog).getByRole("button", {
        name: "Save",
      }) as HTMLButtonElement;
      expect(save.disabled).toBe(true);
      fireEvent.change(label, { target: { value: " phone " } });
      fireEvent.click(save);
      expect(sent(p)).toStrictEqual([
        {
          op: "add_datatype_property",
          label: "phone",
          domain: CUSTOMER,
          range: `${XSD}string`,
        },
      ]);
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("sends the datatype picked for a new attribute", () => {
      const p = renderInspector();
      fireEvent.click(screen.getByRole("button", { name: "Add attribute" }));
      const dialog = screen.getByRole("dialog");
      fireEvent.change(within(dialog).getByLabelText("Attribute label"), {
        target: { value: "age" },
      });
      pickOption(/Datatype/, "xsd:integer");
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      expect(sent(p)).toStrictEqual([
        {
          op: "add_datatype_property",
          label: "age",
          domain: CUSTOMER,
          range: `${XSD}integer`,
        },
      ]);
    });

    it("keeps the dialog, the typed attribute and the reason when the change was not applied", async () => {
      const p = renderInspector({
        onApply: vi.fn<InspectorProps["onApply"]>(async (_ops, onError) => {
          onError?.("Another attribute is also labelled 'phone'");
          return false;
        }),
      });
      fireEvent.click(screen.getByRole("button", { name: "Add attribute" }));
      const dialog = screen.getByRole("dialog");
      fireEvent.change(within(dialog).getByLabelText("Attribute label"), {
        target: { value: "phone" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      expect(
        await within(dialog).findByText(
          "Another attribute is also labelled 'phone'",
        ),
      ).toBeTruthy();
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(
        (within(dialog).getByLabelText("Attribute label") as HTMLInputElement)
          .value,
      ).toBe("phone");
    });

    it("adds an attribute on Enter, but not on an Enter that confirms an IME conversion", () => {
      const p = renderInspector();
      fireEvent.click(screen.getByRole("button", { name: "Add attribute" }));
      const label = within(screen.getByRole("dialog")).getByLabelText(
        "Attribute label",
      );
      fireEvent.change(label, { target: { value: "顧客ランク" } });
      fireEvent.keyDown(label, { key: "Enter", isComposing: true });
      fireEvent.keyDown(label, { key: "Enter", keyCode: 229 });
      expect(p.onApply).not.toHaveBeenCalled();
      fireEvent.keyDown(label, { key: "Enter", keyCode: 13 });
      expect(sent(p)).toStrictEqual([
        {
          op: "add_datatype_property",
          label: "顧客ランク",
          domain: CUSTOMER,
          range: `${XSD}string`,
        },
      ]);
    });

    it("links the other end of a property only when the draft declares it", () => {
      const p = renderInspector({
        term: {
          ...CLASS_TERM,
          properties: [
            EMAIL_PROPERTY,
            {
              iri: PLACED,
              label: "placed",
              kind: "objectProperty",
              direction: "outgoing",
              other: ORDER,
              otherLabel: "Order",
              otherDeclared: true,
            },
            {
              iri: "http://e/o#bought",
              label: "bought",
              kind: "objectProperty",
              direction: "outgoing",
              other: FIBO_ORDER,
              otherLabel: "FIBO Order",
              otherDeclared: false,
            },
          ],
        },
      });
      // Declared: a link that opens the term.
      fireEvent.click(screen.getByRole("button", { name: "Order" }));
      expect(p.onOpenTerm).toHaveBeenCalledTimes(1);
      expect(p.onOpenTerm).toHaveBeenCalledWith(ORDER);
      // Undeclared: plain text, the IRI in its tooltip; an attribute names its XSD datatype.
      for (const [label, iri] of [
        ["xsd:string", `${XSD}string`],
        ["FIBO Order", FIBO_ORDER],
      ]) {
        expect(screen.queryByRole("button", { name: label })).toBeNull();
        const text = screen.getByText(label);
        expect(text.getAttribute("title")).toBe(iri);
        fireEvent.click(text);
      }
      expect(p.onOpenTerm).toHaveBeenCalledTimes(1);
    });

    it("keeps the link to the class at the end of an attribute whose range is a class", () => {
      const p = renderInspector({
        term: {
          ...CLASS_TERM,
          properties: [
            {
              ...EMAIL_PROPERTY,
              other: ORDER,
              otherLabel: "Order",
              otherDeclared: true,
            },
          ],
        },
      });
      fireEvent.click(screen.getByRole("button", { name: "Order" }));
      expect(p.onOpenTerm).toHaveBeenCalledWith(ORDER);
    });

    it("does not show the id of an anonymous class, nor link it", () => {
      const p = renderInspector({
        term: {
          ...CLASS_TERM,
          properties: [
            {
              iri: PLACED,
              label: "placed",
              kind: "objectProperty",
              direction: "outgoing",
              other: "N0c5f3a91d2",
              otherLabel: "N0c5f3a91d2",
              otherDeclared: false,
            },
            {
              iri: EMAIL,
              label: "email",
              kind: "datatypeProperty",
              direction: "outgoing",
              other: "N77aa",
              otherLabel: "N77aa",
              otherDeclared: false,
            },
          ],
        },
      });
      expect(screen.getByText(/\(anonymous class\)/)).toBeTruthy();
      expect(screen.getByText(/\(anonymous datatype\)/)).toBeTruthy();
      expect(screen.queryByText(/N0c5f3a91d2/)).toBeNull();
      expect(screen.queryByText(/N77aa/)).toBeNull();
      expect(screen.queryByRole("button", { name: /anonymous/ })).toBeNull();
      expect(p.onOpenTerm).not.toHaveBeenCalled();
    });

    it("offers the page's dialogs for a class only when the page gives them", async () => {
      const onAction = vi.fn();
      const p = renderInspector();
      expect(
        screen.queryByRole("button", { name: "Add relationship" }),
      ).toBeNull();
      const user = userEvent.setup();
      await user.click(screen.getByRole("button", { name: "Actions" }));
      expect(
        await screen.findByRole("menuitem", { name: "Change IRI" }),
      ).toBeTruthy();
      expect(
        screen.queryByRole("menuitem", { name: "Delete class" }),
      ).toBeNull();
      await user.keyboard("{Escape}");

      p.rerender({ onAction });
      fireEvent.click(screen.getByRole("button", { name: "Add relationship" }));
      expect(onAction).toHaveBeenLastCalledWith({
        kind: "addRelationship",
        iri: CUSTOMER,
        label: "Customer",
      });
      await chooseAction("Delete class");
      expect(onAction).toHaveBeenLastCalledWith({
        kind: "delete",
        iri: CUSTOMER,
        label: "Customer",
      });
      // The page's own dialog asks about the class's properties.
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(p.onApply).not.toHaveBeenCalled();
    });
  });

  describe("sections", () => {
    it("groups a class into sections that say what they hold while closed", () => {
      renderInspector();
      expect(sections()).toEqual([
        "Details",
        "Hierarchy",
        "Attributes (1)",
        "Relationships (0)",
        "Grounding",
        "Mappings (1)",
      ]);
      expect(screen.getByRole("button", { name: "Details" })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
      for (const name of [
        "Hierarchy",
        "Attributes (1)",
        "Relationships (0)",
        "Grounding",
        "Mappings (1)",
      ]) {
        expect(screen.getByRole("button", { name })).toHaveAttribute(
          "aria-expanded",
          "false",
        );
      }
      expect(
        screen.getByRole("button", { name: "Grounding" }),
      ).toHaveAccessibleDescription("Exact match to Agent");
      // The term's title stays the one heading above them.
      expect(
        screen.getByRole("heading", { level: 2, name: "Customer Class" }),
      ).toBeTruthy();
    });

    it("says in the Grounding header how a class is grounded, or that it is not", () => {
      const p = renderInspector({
        term: {
          ...CLASS_TERM,
          matches: [{ target: FIBO_AGENT, kind: "close" }],
        },
      });
      const header = () => screen.getByRole("button", { name: "Grounding" });
      expect(header()).toHaveAccessibleDescription("Close match to Agent");
      p.rerender({ term: { ...CLASS_TERM, matches: [] } });
      expect(header()).toHaveAccessibleDescription("No grounding");
    });

    it("groups a property into its details, its domain and range or datatype, and its mappings", () => {
      const p = renderInspector({ term: PROPERTY_TERM });
      expect(sections()).toEqual([
        "Details",
        "Domain and datatype",
        "Mappings (1)",
      ]);
      expect(
        screen.getByRole("button", { name: "Domain and datatype" }),
      ).toHaveAttribute("aria-expanded", "true");
      p.rerender({ term: OBJECT_PROPERTY_TERM });
      expect(sections()).toEqual(["Details", "Domain and range", "Mappings"]);
    });

    it("keeps a section open or closed for the next term shown", () => {
      const p = renderInspector();
      fireEvent.click(screen.getByRole("button", { name: "Attributes (1)" }));
      fireEvent.click(screen.getByRole("button", { name: "Details" }));
      p.rerender({ term: { ...CLASS_TERM, iri: VIP, label: "VIP customer" } });
      expect(
        screen.getByRole("button", { name: "Attributes (1)" }),
      ).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByRole("button", { name: "Details" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
    });
  });

  describe("grounding", () => {
    it("clears the grounding with kind none and no target", () => {
      const p = renderInspector();
      pickOption(/Grounding kind/, "No grounding");
      fireEvent.click(screen.getByRole("button", { name: "Save grounding" }));
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "set_match", iri: CUSTOMER, kind: "none" },
      ]);
    });

    it("grounds a class exactly to a target", () => {
      const p = renderInspector({
        term: { ...CLASS_TERM, matches: [] },
      });
      pickOption(/Grounding kind/, "Exact match");
      fireEvent.change(screen.getByLabelText("Grounding target"), {
        target: { value: " https://fibo/Person " },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save grounding" }));
      expect(sent(p)).toStrictEqual([
        {
          op: "set_match",
          iri: CUSTOMER,
          kind: "exact",
          target: "https://fibo/Person",
        },
      ]);
    });

    it("grounds a class closely to a target", () => {
      const p = renderInspector();
      pickOption(/Grounding kind/, "Close match");
      fireEvent.change(screen.getByLabelText("Grounding target"), {
        target: { value: "https://fibo/Party" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save grounding" }));
      expect(sent(p)).toStrictEqual([
        {
          op: "set_match",
          iri: CUSTOMER,
          kind: "close",
          target: "https://fibo/Party",
        },
      ]);
    });

    it("starts from the current grounding, and saves only a change or a complete one", () => {
      renderInspector();
      expect(
        (screen.getByLabelText("Grounding target") as HTMLInputElement).value,
      ).toBe(FIBO_AGENT);
      expect(isOff("Save grounding")).toBe(true);
      fireEvent.change(screen.getByLabelText("Grounding target"), {
        target: { value: "  " },
      });
      expect(isOff("Save grounding")).toBe(true);
      fireEvent.change(screen.getByLabelText("Grounding target"), {
        target: { value: "https://fibo/Other" },
      });
      expect(isOff("Save grounding")).toBe(false);
    });

    it("has nothing to save for a class with no grounding that stays without one", () => {
      renderInspector({ term: { ...CLASS_TERM, matches: [] } });
      expect(isOff("Save grounding")).toBe(true);
    });
  });

  describe("properties", () => {
    it("changes the domain with update_property and domain, and empties the picker", async () => {
      const p = renderInspector({ term: PROPERTY_TERM });
      await searchAndPick(p, "Domain", {
        iri: "http://e/o#Client",
        label: "Client",
        kind: "class",
      });
      expect(p.search).toHaveBeenCalledWith("zzz", "class");
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "update_property", iri: EMAIL, domain: "http://e/o#Client" },
      ]);
      await waitFor(() =>
        expect(
          (screen.getByRole("combobox", { name: "Domain" }) as HTMLInputElement)
            .value,
        ).toBe(""),
      );
    });

    it("keeps the picked class in the picker when the change was not applied", async () => {
      const p = renderInspector({
        term: PROPERTY_TERM,
        onApply: vi.fn().mockResolvedValue(false),
      });
      await searchAndPick(p, "Domain", {
        iri: "http://e/o#Client",
        label: "Client",
        kind: "class",
      });
      await act(async () => {});
      expect(
        (screen.getByRole("combobox", { name: "Domain" }) as HTMLInputElement)
          .value,
      ).toBe("Client");
    });

    it("changes an object property's range with update_property and range", async () => {
      const p = renderInspector({ term: OBJECT_PROPERTY_TERM });
      await searchAndPick(p, "Range", {
        iri: "http://e/o#Invoice",
        label: "Invoice",
        kind: "class",
      });
      expect(p.search).toHaveBeenCalledWith("zzz", "class");
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "update_property", iri: PLACED, range: "http://e/o#Invoice" },
      ]);
      await act(async () => {});
    });

    it("has a class picker, not a datatype select, for the range of an object property", () => {
      renderInspector({ term: OBJECT_PROPERTY_TERM });
      expect(screen.getByRole("combobox", { name: "Range" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: /^Datatype/ })).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Change datatype" }),
      ).toBeNull();
    });

    it("changes a datatype property's range, and deletes it after asking", async () => {
      const p = renderInspector({ term: UNMAPPED_PROPERTY_TERM });
      expect(isOff("Change datatype")).toBe(true);
      pickOption(/^Datatype/, "xsd:integer");
      fireEvent.click(screen.getByRole("button", { name: "Change datatype" }));
      expect(sent(p)).toStrictEqual([
        { op: "update_property", iri: EMAIL, range: `${XSD}integer` },
      ]);
      await chooseAction("Delete attribute");
      const dialog = screen.getByRole("dialog", { name: "Delete email" });
      expect(
        within(dialog).getByText(
          "This deletes the attribute email and any mappings of it from the draft. You can undo this.",
        ),
      ).toBeTruthy();
      expect(p.onApply).toHaveBeenCalledTimes(1);
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
      expect(p.onApply).toHaveBeenCalledTimes(2);
      expect(sent(p)).toStrictEqual([{ op: "delete_property", iri: EMAIL }]);
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("deletes a relationship from its own Actions after asking", async () => {
      const p = renderInspector({ term: OBJECT_PROPERTY_TERM });
      await chooseAction("Delete relationship");
      const dialog = screen.getByRole("dialog", { name: "Delete placed" });
      expect(
        within(dialog).getByText(
          "This deletes the relationship placed and any mappings of it from the draft. You can undo this.",
        ),
      ).toBeTruthy();
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
      expect(sent(p)).toStrictEqual([{ op: "delete_property", iri: PLACED }]);
    });

    it("leaves the focus in the empty Inspector after deleting the property it showed", async () => {
      const write = deferred<InspectorWriteOutcome>();
      const p = renderInspector({
        term: PROPERTY_TERM,
        onApply: vi.fn(() => write.promise),
      });
      await chooseAction("Delete attribute");
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Delete",
        }),
      );
      // The page lets go of the deleted term before the write resolves.
      p.rerender({ term: null });
      await act(async () => write.resolve("applied"));
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(document.activeElement).toBe(
        screen.getByText(
          "Select a class in the graph, or find one below, to inspect and edit it.",
        ).parentElement,
      );
    });

    it("shows a range outside the offered datatypes as it is, not as xsd:string", () => {
      const p = renderInspector({
        term: {
          ...UNMAPPED_PROPERTY_TERM,
          range: [{ iri: `${XSD}float`, label: "float", declared: false }],
        },
      });
      expect(
        screen.getByRole("button", { name: /^Datatype/ }).textContent,
      ).toContain("xsd:float");
      expect(isOff("Change datatype")).toBe(true);
      pickOption(/^Datatype/, "xsd:string");
      fireEvent.click(screen.getByRole("button", { name: "Change datatype" }));
      expect(sent(p)).toStrictEqual([
        { op: "update_property", iri: EMAIL, range: `${XSD}string` },
      ]);
    });

    it("offers no datatype as selected for a property without a range", () => {
      const p = renderInspector({
        term: { ...UNMAPPED_PROPERTY_TERM, range: [] },
      });
      const select = screen.getByRole("button", { name: /^Datatype/ });
      expect(select.textContent).toContain("Choose a datatype");
      expect(select.textContent).not.toContain("xsd:string");
      expect(isOff("Change datatype")).toBe(true);
      pickOption(/^Datatype/, "xsd:string");
      fireEvent.click(screen.getByRole("button", { name: "Change datatype" }));
      expect(sent(p)).toStrictEqual([
        { op: "update_property", iri: EMAIL, range: `${XSD}string` },
      ]);
    });

    it("keeps the datatype of a mapped attribute, which follows its column", () => {
      renderInspector({ term: PROPERTY_TERM });
      expect(
        screen.getByText("The datatype follows column email."),
      ).toBeTruthy();
      expect(isOff("Change datatype")).toBe(true);
      const select = screen.getByRole("button", { name: /^Datatype/ });
      expect(
        select.getAttribute("aria-disabled") === "true" ||
          (select as HTMLButtonElement).disabled,
      ).toBe(true);
    });

    it("names the column as the engine does, without the mapping's SQL quotes", () => {
      // The inducers write rr:column as a quoted SQL identifier, and the term view passes it on.
      renderInspector({
        term: {
          ...PROPERTY_TERM,
          mappings: [
            { triplesMap: "http://e/o#TriplesMap_Customer", column: '"email"' },
          ],
        },
      });
      expect(
        screen.getByText("The datatype follows column email."),
      ).toBeTruthy();
    });

    it("says nothing about a column for an attribute no column backs", () => {
      renderInspector({ term: UNMAPPED_PROPERTY_TERM });
      expect(screen.queryByText(/The datatype follows column/)).toBeNull();
    });

    it("links the domain and range of a property only when the draft declares them", () => {
      const p = renderInspector({
        term: {
          ...OBJECT_PROPERTY_TERM,
          domain: [{ iri: CUSTOMER, label: "Customer", declared: true }],
          range: [{ iri: FIBO_ORDER, label: "FIBO Order", declared: false }],
        },
      });
      fireEvent.click(screen.getByRole("button", { name: "Customer" }));
      expect(p.onOpenTerm).toHaveBeenCalledTimes(1);
      expect(p.onOpenTerm).toHaveBeenCalledWith(CUSTOMER);
      expect(screen.queryByRole("button", { name: "FIBO Order" })).toBeNull();
      const external = screen.getByText("FIBO Order");
      expect(external.getAttribute("title")).toBe(FIBO_ORDER);
      fireEvent.click(external);
      expect(p.onOpenTerm).toHaveBeenCalledTimes(1);
    });

    it("links a declared range of an object property", () => {
      const p = renderInspector({ term: OBJECT_PROPERTY_TERM });
      fireEvent.click(screen.getByRole("button", { name: "Order" }));
      expect(p.onOpenTerm).toHaveBeenCalledWith(ORDER);
    });

    it("sends a label and a description for a property too, as one change set", () => {
      const p = renderInspector({ term: PROPERTY_TERM });
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "e-mail" },
      });
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "Where to write" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      expect(p.onApply).toHaveBeenCalledTimes(1);
      expect(sent(p)).toStrictEqual([
        { op: "set_label", iri: EMAIL, label: "e-mail" },
        { op: "set_comment", iri: EMAIL, comment: "Where to write" },
      ]);
    });
  });

  describe("mappings", () => {
    it("shows a class's mapping, read only", () => {
      renderInspector();
      expect(
        screen.getByText(/TriplesMap_Customer \(table customer\)/),
      ).toBeTruthy();
    });

    it("names the table and the column as the Datatype hint does, without the mapping's SQL quotes", () => {
      // The inducers write rr:tableName and rr:column as quoted SQL identifiers.
      const p = renderInspector({
        term: {
          ...CLASS_TERM,
          mappings: [
            {
              triplesMap: "http://e/o#TriplesMap_Customer",
              table: '"sales"."customers"',
            },
          ],
        },
      });
      expect(
        screen.getByText("TriplesMap_Customer (table customers)"),
      ).toBeTruthy();
      p.rerender({
        term: {
          ...PROPERTY_TERM,
          mappings: [
            { triplesMap: "http://e/o#TriplesMap_Customer", column: '"email"' },
          ],
        },
      });
      expect(
        screen.getByText("TriplesMap_Customer (column email)"),
      ).toBeTruthy();
      expect(
        screen.getByText("The datatype follows column email."),
      ).toBeTruthy();
    });

    it("shows a property's mapping and says when there is none", () => {
      const p = renderInspector({ term: PROPERTY_TERM });
      expect(
        screen.getByText(/TriplesMap_Customer \(column email\)/),
      ).toBeTruthy();
      expect(
        screen.queryByText("Structured queries cannot use this term."),
      ).toBeNull();
      p.rerender({ term: { ...PROPERTY_TERM, mappings: [] } });
      expect(screen.getByText("Not mapped to a table")).toBeTruthy();
      expect(
        screen.getByText("Structured queries cannot use this term."),
      ).toBeTruthy();
      // With the info icon that says what structured queries are.
      expect(
        screen.getByRole("button", { name: "What structured queries are" }),
      ).toBeTruthy();
    });

    it("says in the header how many maps a term has, or that it has none", () => {
      const p = renderInspector();
      expect(
        screen.getByRole("button", { name: "Mappings (1)" }),
      ).not.toHaveAttribute("aria-describedby");
      p.rerender({ term: { ...CLASS_TERM, mappings: [] } });
      // Read while the section is closed: its header says it.
      const header = screen.getByRole("button", { name: "Mappings" });
      expect(header).toHaveAttribute("aria-expanded", "false");
      expect(header).toHaveAccessibleDescription("Not mapped to a table");
    });

    it("reads how structured queries reach an unmapped class off the term, not off its subclasses", () => {
      const THROUGH =
        "Structured queries can use this term only through a mapped class below it or equivalent to it.";
      const NOT_AT_ALL = "Structured queries cannot use this term.";
      const VIP_REF = { iri: VIP, label: "VIP customer", declared: true };
      // As the Checks tab counts it: a class above or equivalent to a mapped one
      // is answered through it, whatever subclasses the term itself lists.
      const p = renderInspector({
        term: { ...CLASS_TERM, mappings: [], structuredAnswered: true },
      });
      expect(screen.getByText("Not mapped to a table")).toBeTruthy();
      expect(screen.getByText(THROUGH)).toBeTruthy();
      expect(screen.queryByText(NOT_AT_ALL)).toBeNull();
      // Structured queries do use it: no info icon that says they use only mapped classes.
      expect(
        screen.queryByRole("button", { name: "What structured queries are" }),
      ).toBeNull();

      // Subclasses, none of them mapped: the Checks tab lists the class too.
      p.rerender({
        term: {
          ...CLASS_TERM,
          mappings: [],
          structuredAnswered: false,
          children: [VIP_REF],
        },
      });
      expect(screen.getByText(NOT_AT_ALL)).toBeTruthy();
      expect(screen.queryByText(THROUGH)).toBeNull();

      // An older engine leaves the field out: the same reading.
      p.rerender({
        term: { ...CLASS_TERM, mappings: [], children: [VIP_REF] },
      });
      expect(screen.getByText(NOT_AT_ALL)).toBeTruthy();
      expect(screen.queryByText(THROUGH)).toBeNull();

      // Mapped itself: its maps, and neither sentence.
      p.rerender({ term: { ...CLASS_TERM, structuredAnswered: true } });
      expect(
        screen.getByText(/TriplesMap_Customer \(table customer\)/),
      ).toBeTruthy();
      expect(screen.queryByText(NOT_AT_ALL)).toBeNull();
      expect(screen.queryByText(THROUGH)).toBeNull();
    });
  });

  describe("when nothing may change", () => {
    it("turns off every form and action while a change is being applied, and turns them on otherwise", () => {
      const p = renderInspector({
        term: { ...CLASS_TERM, parents: [PARTY_REF], matches: [] },
      });
      // Give each form something to save, so only `busy` can hold it back.
      fireEvent.change(screen.getByLabelText("Label"), {
        target: { value: "Client" },
      });
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "Changed" },
      });
      pickOption(/Grounding kind/, "Exact match");
      fireEvent.change(screen.getByLabelText("Grounding target"), {
        target: { value: "https://fibo/Person" },
      });
      const gated = [
        "Save changes",
        "Cancel",
        "Actions",
        "Remove parent Party",
        "Delete property email",
        "Add attribute",
        "Save grounding",
      ];
      for (const name of gated) expect(isOff(name)).toBe(false);
      expect(
        (screen.getByRole("combobox", { name: "Parents" }) as HTMLInputElement)
          .disabled,
      ).toBe(false);

      p.rerender({ busy: true });
      for (const name of gated) expect(isOff(name)).toBe(true);
      // Off without a reason: there is nothing to explain while a change runs.
      expect(
        screen.getByRole("button", { name: "Actions" }),
      ).not.toHaveAttribute("aria-describedby");
      expect(
        (screen.getByRole("combobox", { name: "Parents" }) as HTMLInputElement)
          .disabled,
      ).toBe(true);
      // The details fields only read: they keep the focus of an Enter that saves.
      const label = screen.getByLabelText("Label") as HTMLInputElement;
      const description = screen.getByLabelText(
        "Description",
      ) as HTMLTextAreaElement;
      expect([label.readOnly, label.disabled]).toEqual([true, false]);
      expect([description.readOnly, description.disabled]).toEqual([
        true,
        false,
      ]);
    });

    it("shows a term that cannot change read only, without its actions, and says why", () => {
      renderInspector({ editable: false });
      expect(screen.getByText(/read-only here/)).toBeTruthy();
      expect(screen.queryByRole("textbox")).toBeNull();
      expect(screen.queryByRole("combobox")).toBeNull();
      const details = screen.getByRole("group", { name: "Details" });
      expect(within(details).getByText("Customer")).toBeTruthy();
      expect(within(details).getByText("A buyer")).toBeTruthy();
      for (const name of [
        "Actions",
        "Remove parent Party",
        "Delete property email",
        "Add attribute",
        "Save changes",
        "Save grounding",
      ]) {
        expect(screen.queryByRole("button", { name })).toBeNull();
      }
      const grounding = screen.getByRole("group", { name: "Grounding" });
      expect(within(grounding).getByText("Exact match")).toBeTruthy();
      expect(within(grounding).getByText(FIBO_AGENT)).toBeTruthy();
    });

    it("keeps the actions of a role that only reads in view, off, with the reason", () => {
      renderInspector({
        editable: false,
        deniedReason: DENIED,
        onAction: vi.fn(),
      });
      // Said once in the Inspector, and by each action that is off.
      expect(
        screen.getAllByText(DENIED).filter((e) => !e.closest("button")),
      ).toHaveLength(1);
      expect(screen.queryByText(/read-only here/)).toBeNull();
      for (const name of [
        "Actions",
        "Remove parent Party",
        "Delete property email",
        "Add attribute",
        "Add subclass",
        "Add relationship",
      ]) {
        const button = screen.getByRole("button", { name });
        expect(button).toHaveAttribute("aria-disabled", "true");
        expect(button).toHaveAccessibleDescription(DENIED);
      }
      expect(screen.queryByRole("textbox", { name: "Label" })).toBeNull();
    });

    it("shows a property read only", () => {
      renderInspector({ term: PROPERTY_TERM, editable: false });
      expect(screen.queryByRole("combobox", { name: "Domain" })).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Change datatype" }),
      ).toBeNull();
      expect(screen.queryByRole("button", { name: "Actions" })).toBeNull();
      const facts = screen.getByRole("group", { name: "Domain and datatype" });
      expect(within(facts).getByText("xsd:string").getAttribute("title")).toBe(
        `${XSD}string`,
      );
      expect(
        within(facts).getByText("The datatype follows column email."),
      ).toBeTruthy();
      fireEvent.click(within(facts).getByRole("button", { name: "Customer" }));
    });

    it("keeps links to related terms usable", () => {
      const p = renderInspector({ editable: false });
      fireEvent.click(screen.getByRole("button", { name: "Party" }));
      expect(p.onOpenTerm).toHaveBeenCalledWith(PARTY);
    });
  });
});
