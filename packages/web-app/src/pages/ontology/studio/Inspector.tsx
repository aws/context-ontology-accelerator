// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Inspector: the selected class or property of the draft, in sections that
 * each say what they hold while collapsed. Frequent edits are inline forms;
 * a rare or destructive one (Change IRI, Add attribute, deleting a property)
 * opens a dialog. Every save sends one change set through `onApply`: one
 * revision, one Undo step.
 */
import React, { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ButtonDropdown, {
  type ButtonDropdownProps,
} from "@cloudscape-design/components/button-dropdown";
import Container from "@cloudscape-design/components/container";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Form from "@cloudscape-design/components/form";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input, { type InputProps } from "@cloudscape-design/components/input";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import List from "@cloudscape-design/components/list";
import Modal from "@cloudscape-design/components/modal";
import Select, { type SelectProps } from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Textarea from "@cloudscape-design/components/textarea";
import type {
  StudioOp,
  StudioTerm,
  StudioTermHit,
  StudioTermKind,
  StudioTermProperty,
  StudioTermRef,
} from "../../../services/studio";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import { isSubmitEnter } from "../../../utils/keyboard";
import {
  DATATYPES,
  datatypeLabel,
  iriTail,
  splitProperties,
  sqlName,
} from "./studio-helpers";
import { StructuredQueriesInfo } from "./StructuredQueriesInfo";
import { TermPicker } from "./TermPicker";
import "@pages/pages.css";

function matchKinds(t: AppTranslate): SelectProps.Option[] {
  return [
    { value: "exact", label: t("Exact match") },
    { value: "close", label: t("Close match") },
    { value: "none", label: t("No grounding") },
  ];
}

function kindLabel(kind: StudioTermKind, t: AppTranslate): string {
  switch (kind) {
    case "class":
      return t("Class");
    case "objectProperty":
      return t("Relationship");
    case "datatypeProperty":
      return t("Attribute");
  }
}

/** How a write ended: applied, or the page read the draft again instead (it moved on, or locked), or refused. */
export type InspectorWriteOutcome = "applied" | "reloaded" | "failed";

/** A change the page's own dialogs make: add a subclass or a relationship to a class, or delete it. */
export interface InspectorAction {
  kind: "addSubclass" | "addRelationship" | "delete";
  iri: string;
  label: string;
}

export interface InspectorProps {
  term: StudioTerm | null;
  loading: boolean;
  /** The draft is editable and the term is in the namespace's IRI space. */
  editable: boolean;
  /** Why the caller's role may not change the draft: set, it says so instead of why the term is read-only. */
  deniedReason?: string;
  /**
   * Nothing in the draft can be changed here: it is read-only, or the role
   * only reads. With no term shown, the Inspector asks for a class to
   * inspect, not to edit.
   */
  readOnly?: boolean;
  busy: boolean;
  /**
   * Sends `ops` as one change set. Resolves how the write ended, or true when
   * it was applied and false otherwise. With `onError`, a refusal goes there
   * (the dialog that sent it shows it) instead of to the page.
   */
  onApply: (
    ops: StudioOp[],
    onError?: (message: string) => void,
  ) => Promise<boolean | InspectorWriteOutcome>;
  search: (q: string, kind?: StudioTermKind) => Promise<StudioTermHit[]>;
  onOpenTerm: (iri: string) => void;
  /** Opens the page's dialog for a class; without it, Add subclass, Add relationship and Delete class are not offered. */
  onAction?: (action: InspectorAction) => void;
  /** A dialog of the page is open, such as one `onAction` opened. */
  pageDialogOpen?: boolean;
}

function isApplied(outcome: boolean | InspectorWriteOutcome): boolean {
  return outcome === true || outcome === "applied";
}

function isFailed(outcome: boolean | InspectorWriteOutcome): boolean {
  return outcome === false || outcome === "failed";
}

type SectionId =
  | "details"
  | "hierarchy"
  | "attributes"
  | "relationships"
  | "grounding"
  | "mappings"
  | "domainRange";

/** Open at first: what is edited most. The user's choice then holds for every term shown. */
const OPEN_AT_FIRST: Record<SectionId, boolean> = {
  details: true,
  hierarchy: false,
  attributes: false,
  relationships: false,
  grounding: false,
  mappings: false,
  domainRange: true,
};

/** Where the focus goes when a dialog's write took away the element that opened it. */
type FocusTarget = "title" | "attributes" | "relationships";

type InspectorDialog =
  | { kind: "changeIri"; iri: string; label: string; text: string }
  | {
      kind: "addAttribute";
      iri: string;
      label: string;
      text: string;
      datatype: string;
    }
  | {
      kind: "deleteProperty";
      iri: string;
      label: string;
      property: "objectProperty" | "datatypeProperty";
      /** Where it was asked from: the property's own header, or a list of the class shown. */
      from: FocusTarget;
    };

function dialogReady(dialog: InspectorDialog): boolean {
  switch (dialog.kind) {
    case "changeIri":
      return !!dialog.text.trim() && dialog.text.trim() !== dialog.iri;
    case "addAttribute":
      return !!dialog.text.trim();
    case "deleteProperty":
      return true;
  }
}

function dialogOps(dialog: InspectorDialog): StudioOp[] {
  switch (dialog.kind) {
    case "changeIri":
      return [
        { op: "change_iri", iri: dialog.iri, newIri: dialog.text.trim() },
      ];
    case "addAttribute":
      return [
        {
          op: "add_datatype_property",
          label: dialog.text.trim(),
          domain: dialog.iri,
          range: dialog.datatype,
        },
      ];
    case "deleteProperty":
      return [{ op: "delete_property", iri: dialog.iri }];
  }
}

/**
 * How the Inspector offers a change: "on"; "busy" while a write runs (off,
 * without a reason); "denied" for a role that only reads (off, with the
 * reason, as the role could be given the right); "none" where nothing can
 * change here (an accepted draft, an accept in progress, a term of another
 * ontology), so the actions are left out.
 */
type ActionMode = "on" | "busy" | "denied" | "none";

/** The form shows the saved value, compared as the forms compare before a save. */
function showsSaved<T>(value: T, saved: T): boolean {
  return typeof value === "string" && typeof saved === "string"
    ? value.trim() === saved.trim()
    : Object.is(value, saved);
}

/**
 * A form value that follows `source`, the saved value, while the form shows
 * it, and keeps what the user typed otherwise: a newer saved value (a save,
 * an undo, a change made elsewhere) never replaces text still being edited.
 */
function useEdited<T>(source: T): [T, (value: T) => void] {
  const [state, setState] = useState({ source, value: source });
  if (!Object.is(state.source, source)) {
    const value = showsSaved(state.value, state.source) ? source : state.value;
    setState({ source, value });
    return [value, (next) => setState({ source, value: next })];
  }
  return [state.value, (value) => setState({ source, value })];
}

/** A blank node's id has no scheme; every IRI, even a malformed "xsd:datetime", has one. */
function isAnonymous(iri: string): boolean {
  return !/^[A-Za-z][A-Za-z0-9+.-]*:/.test(iri);
}

function datatypeOption(iri: string): SelectProps.Option {
  return { value: iri, label: datatypeLabel(iri) };
}

/** A term the draft declares opens on click; one it only names (a reference ontology's, an XSD type) is text. */
function TermRefView({
  term,
  onOpenTerm,
}: {
  term: StudioTermRef;
  onOpenTerm: (iri: string) => void;
}) {
  return term.declared ? (
    <Button variant="inline-link" onClick={() => onOpenTerm(term.iri)}>
      {term.label}
    </Button>
  ) : (
    <span title={term.iri}>{term.label}</span>
  );
}

/** Terms as a value: each a link or text, or a dash for none. */
function TermRefs({
  terms,
  onOpenTerm,
}: {
  terms: StudioTermRef[];
  onOpenTerm: (iri: string) => void;
}) {
  if (terms.length === 0) return <>-</>;
  return (
    <SpaceBetween size="xxs">
      {terms.map((r) => (
        <TermRefView key={r.iri} term={r} onOpenTerm={onOpenTerm} />
      ))}
    </SpaceBetween>
  );
}

/**
 * A class picker that empties itself once its pick was applied, or at once
 * with `emptyOnPick` (a box that adds, such as Add parent: a refused pick
 * left in it would only be refused again).
 */
function ClassPicker({
  ariaLabel,
  placeholder,
  disabled,
  search,
  onPick,
  emptyOnPick = false,
}: {
  ariaLabel: string;
  placeholder: string;
  disabled: boolean;
  search: InspectorProps["search"];
  onPick: (hit: StudioTermHit) => Promise<boolean>;
  emptyOnPick?: boolean;
}) {
  const [resets, setResets] = useState(0);
  return (
    <TermPicker
      key={resets}
      ariaLabel={ariaLabel}
      placeholder={placeholder}
      kind="class"
      disabled={disabled}
      search={search}
      onPick={async (hit) => {
        if (emptyOnPick) setResets((n) => n + 1);
        if ((await onPick(hit)) && !emptyOnPick) setResets((n) => n + 1);
      }}
    />
  );
}

export function Inspector(props: InspectorProps) {
  const { term, loading, busy, onApply, onAction, pageDialogOpen, readOnly } =
    props;
  const { t } = useAppI18n();
  // Here, not in the forms of one term: the choice holds for every term shown.
  const [open, setOpen] = useState(OPEN_AT_FIRST);
  // Here too: a write can take the term away mid-dialog (a new IRI selects
  // the renamed term, a delete the nothing that is left).
  const [dialog, setDialog] = useState<InspectorDialog | null>(null);
  const [dialogError, setDialogError] = useState<string | null>(null);
  // Bumped by each dialog opened: a write answers only the dialog that sent it.
  const dialogRun = useRef(0);
  const focusAfter = useRef<FocusTarget | null>(null);
  // The term shown when a dialog of the page opened from here: its opener
  // (Actions, Add subclass, Add relationship) is on that term's forms.
  const pageDialogTerm = useRef<string | null>(null);
  const root = useRef<HTMLDivElement>(null);

  // A dialog that closed after its write gives the focus back to what opened
  // it. When that went with the change (the renamed term's Actions, the row
  // of a deleted property), the focus goes to the term's title once it is
  // shown, to the empty Inspector, or to the list the row was in. Only once
  // the dialog has closed: an earlier commit can still show it. The page's
  // dialogs stay on the page, hidden, and give the focus back after this
  // runs, so the focus is still in one here: what opened it is gone when the
  // term it was on no longer shows (Delete class, or Add subclass, which
  // shows the new class).
  useEffect(() => {
    const target = focusAfter.current;
    if (target === null || loading || dialog !== null || pageDialogOpen) return;
    focusAfter.current = null;
    const openedOn = pageDialogTerm.current;
    pageDialogTerm.current = null;
    if (openedOn !== null) {
      if (term?.iri === openedOn) return;
    } else {
      const active = document.activeElement;
      if (active && active !== document.body && active.isConnected) return;
    }
    const at = root.current;
    if (!at) return;
    const toggle =
      target === "title"
        ? null
        : at.querySelector<HTMLElement>(
            `[data-inspector-section="${target}"] [aria-expanded]`,
          );
    (
      toggle ?? at.querySelector<HTMLElement>("[data-inspector-focus]")
    )?.focus();
  });

  const toggle = useCallback(
    (id: SectionId, expanded: boolean) =>
      setOpen((o) => ({ ...o, [id]: expanded })),
    [],
  );
  const openDialog = useCallback((next: InspectorDialog) => {
    dialogRun.current += 1;
    setDialogError(null);
    setDialog(next);
  }, []);
  // Opens a dialog of the page for the term shown; once it closes, the
  // focus goes to what the Inspector shows then, if it no longer shows that term.
  const openPageDialog =
    onAction &&
    ((action: InspectorAction) => {
      focusAfter.current = "title";
      pageDialogTerm.current = action.iri;
      onAction(action);
    });

  async function submit() {
    const sent = dialog;
    if (!sent || busy || !dialogReady(sent)) return;
    const run = dialogRun.current;
    setDialogError(null);
    // A refusal stays in the dialog, with what was typed.
    const outcome = await onApply(dialogOps(sent), setDialogError);
    if (isFailed(outcome) || run !== dialogRun.current) return;
    // Applied, or the page read the draft again and says why: done here.
    setDialog(null);
    focusAfter.current =
      sent.kind === "deleteProperty"
        ? sent.from
        : sent.kind === "addAttribute"
          ? "attributes"
          : "title";
  }

  return (
    <div ref={root}>
      {loading ? (
        <Box padding="m">
          <StatusIndicator type="loading">{t("Loading")}</StatusIndicator>
        </Box>
      ) : !term ? (
        // One empty state, aligned with the tab's description above it. A
        // class can be found here too: a large draft's graph shows only part
        // of it.
        <SpaceBetween size="s">
          <div tabIndex={-1} data-inspector-focus="">
            <Box variant="h2" fontSize="heading-s" padding="n">
              {t("No class selected")}
            </Box>
            <Box color="text-body-secondary">
              {readOnly
                ? t(
                    "Select a class in the graph, or find one below, to inspect it.",
                  )
                : t(
                    "Select a class in the graph, or find one below, to inspect and edit it.",
                  )}
            </Box>
          </div>
          <TermPicker
            ariaLabel={t("Find a class to inspect")}
            placeholder={t("Find a class to inspect…")}
            kind="class"
            search={props.search}
            onPick={(hit) => {
              // The box goes with the empty state: focus the class once it shows.
              focusAfter.current = "title";
              props.onOpenTerm(hit.iri);
            }}
          />
        </SpaceBetween>
      ) : (
        // One set of forms per term: what was typed for one term never reaches another.
        <TermForms
          key={term.iri}
          {...props}
          term={term}
          onAction={openPageDialog}
          open={open}
          onToggle={toggle}
          onDialog={openDialog}
        />
      )}
      {dialog && (
        <InspectorDialogView
          dialog={dialog}
          error={dialogError}
          busy={busy}
          onChange={setDialog}
          onCancel={() => setDialog(null)}
          onSubmit={() => void submit()}
        />
      )}
    </div>
  );
}

/** One of the Inspector's dialogs. Mounted only while open: a hidden Modal keeps its buttons on the page. */
function InspectorDialogView({
  dialog,
  error,
  busy,
  onChange,
  onCancel,
  onSubmit,
}: {
  dialog: InspectorDialog;
  error: string | null;
  busy: boolean;
  onChange: (dialog: InspectorDialog) => void;
  onCancel: () => void;
  onSubmit: () => void;
}) {
  const { t } = useAppI18n();
  // The Modal renders its content a moment after it mounts and then focuses
  // its close button; the field is what the dialog is for, so it takes the
  // focus right after that.
  const field = useCallback((input: InputProps.Ref | null) => {
    if (input) setTimeout(() => input.focus(), 0);
  }, []);
  const submitOnEnter = ({ detail }: { detail: InputProps.KeyDetail }) => {
    if (isSubmitEnter(detail)) onSubmit();
  };

  let header: string;
  let primary: string;
  let body: React.ReactNode;
  switch (dialog.kind) {
    case "changeIri":
      header = t("Change the IRI of {label}", { label: dialog.label });
      primary = t("Change IRI");
      body = (
        <FormField
          label={t("New IRI")}
          description={t(
            "The draft and its mappings use the new IRI wherever they used the old one.",
          )}
          constraintText={t(
            "Use an IRI in this ontology's IRI space that the draft does not use yet.",
          )}
        >
          <Input
            ref={field}
            value={dialog.text}
            onChange={({ detail }) =>
              onChange({ ...dialog, text: detail.value })
            }
            onKeyDown={submitOnEnter}
          />
        </FormField>
      );
      break;
    case "addAttribute":
      header = t("Add an attribute to {label}", { label: dialog.label });
      primary = t("Save");
      body = (
        <>
          <FormField label={t("Attribute label")}>
            <Input
              ref={field}
              value={dialog.text}
              onChange={({ detail }) =>
                onChange({ ...dialog, text: detail.value })
              }
              onKeyDown={submitOnEnter}
            />
          </FormField>
          <FormField label={t("Datatype")}>
            <Select
              selectedOption={
                DATATYPES.find((d) => d.value === dialog.datatype) ?? null
              }
              options={DATATYPES}
              onChange={({ detail }) =>
                onChange({
                  ...dialog,
                  datatype: detail.selectedOption.value ?? dialog.datatype,
                })
              }
            />
          </FormField>
        </>
      );
      break;
    case "deleteProperty":
      header = t("Delete {label}", { label: dialog.label });
      primary = t("Delete");
      body = (
        <Box>
          {dialog.property === "datatypeProperty"
            ? t(
                "This deletes the attribute {label} and any mappings of it from the draft. You can undo this.",
                { label: dialog.label },
              )
            : t(
                "This deletes the relationship {label} and any mappings of it from the draft. You can undo this.",
                { label: dialog.label },
              )}
        </Box>
      );
      break;
  }
  return (
    <Modal
      visible
      onDismiss={onCancel}
      header={header}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onCancel}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              loading={busy}
              disabled={!dialogReady(dialog)}
              onClick={onSubmit}
            >
              {primary}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error">{error}</Alert>}
        {body}
      </SpaceBetween>
    </Modal>
  );
}

type TermFormsProps = InspectorProps & {
  term: StudioTerm;
  open: Record<SectionId, boolean>;
  onToggle: (id: SectionId, expanded: boolean) => void;
  onDialog: (dialog: InspectorDialog) => void;
};

function TermForms({
  term,
  editable,
  deniedReason,
  busy,
  onApply,
  search,
  onOpenTerm,
  onAction,
  open,
  onToggle,
  onDialog,
}: TermFormsProps) {
  const { t, locale } = useAppI18n();
  // The label the form edits is the one the term shows, in its own language.
  const labelLang = term.labels.find((l) => l.value === term.label)?.lang;
  const grounding = term.matches?.[0];
  const currentRange = term.range?.[0]?.iri;
  // A range outside the offered datatypes (xsd:float, rdfs:Literal) is still the selected one.
  const rangeOptions =
    currentRange && !DATATYPES.some((d) => d.value === currentRange)
      ? [datatypeOption(currentRange), ...DATATYPES]
      : DATATYPES;

  // Kept here, above the edit and read-only views, so what was typed
  // outlives a moment in which the term cannot change.
  const [label, setLabel] = useEdited(term.label);
  const [comment, setComment] = useEdited(term.comment);
  const [matchKind, setMatchKind] = useEdited<string>(
    grounding?.kind ?? "none",
  );
  const [matchTarget, setMatchTarget] = useEdited(grounding?.target ?? "");
  const [rangeIri, setRangeIri] = useEdited<string | null>(
    currentRange ?? null,
  );

  const mode: ActionMode = editable
    ? busy
      ? "busy"
      : "on"
    : deniedReason
      ? "denied"
      : "none";
  /** The state of a button that changes the draft (left out in mode "none"). */
  const action = {
    disabled: mode !== "on",
    disabledReason: mode === "denied" ? deniedReason : undefined,
  };
  const offered = mode !== "none";
  // A mapped attribute's datatype is its column's: the engine refuses another one.
  const mappedColumn =
    term.kind === "datatypeProperty"
      ? term.mappings.find((m) => m.column)?.column
      : undefined;
  const groundingKinds = matchKinds(t);
  const isClass = term.kind === "class";
  const groundingUnchanged =
    matchKind === (grounding?.kind ?? "none") &&
    (matchKind === "none" || matchTarget.trim() === grounding?.target);

  function section(
    id: SectionId,
    headerText: string,
    children: React.ReactNode,
    headerDescription?: string,
  ) {
    return (
      <ExpandableSection
        data-inspector-section={id}
        variant="default"
        headingTagOverride="h3"
        headerText={headerText}
        headerDescription={headerDescription}
        expanded={open[id]}
        onChange={({ detail }) => onToggle(id, detail.expanded)}
      >
        {children}
      </ExpandableSection>
    );
  }

  // Details: label and description, saved together as one change set.
  const labelChanged = label.trim() !== term.label;
  const commentChanged = comment.trim() !== term.comment.trim();
  const canSave = !busy && !!label.trim() && (labelChanged || commentChanged);
  const saveDetails = () => {
    if (!canSave) return;
    const ops: StudioOp[] = [];
    if (labelChanged) {
      ops.push({
        op: "set_label",
        iri: term.iri,
        label: label.trim(),
        ...(labelLang ? { lang: labelLang } : {}),
      });
    }
    if (commentChanged) {
      ops.push({ op: "set_comment", iri: term.iri, comment: comment.trim() });
    }
    void onApply(ops);
  };
  const languageLine = labelLang
    ? t("Language: {lang}", { lang: labelLang })
    : undefined;
  const details = editable ? (
    <Form
      actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button
            variant="link"
            disabled={
              busy || (label === term.label && comment === term.comment)
            }
            onClick={() => {
              setLabel(term.label);
              setComment(term.comment);
            }}
          >
            {t("Cancel")}
          </Button>
          <Button disabled={!canSave} onClick={saveDetails}>
            {t("Save changes")}
          </Button>
        </SpaceBetween>
      }
    >
      <SpaceBetween size="m">
        <FormField
          label={t("Label")}
          description={languageLine}
          errorText={
            !label.trim() && label !== term.label
              ? t("Enter a label.")
              : undefined
          }
        >
          {/* Read only while a change runs, not disabled: a disabled field
              loses the focus, and Enter here starts a change. */}
          <Input
            ariaLabel={t("Label")}
            value={label}
            readOnly={busy}
            onChange={({ detail }) => setLabel(detail.value)}
            onKeyDown={({ detail }) => {
              if (isSubmitEnter(detail)) saveDetails();
            }}
          />
        </FormField>
        <FormField label={t("Description")}>
          <Textarea
            ariaLabel={t("Description")}
            value={comment}
            rows={3}
            readOnly={busy}
            onChange={({ detail }) => setComment(detail.value)}
          />
        </FormField>
      </SpaceBetween>
    </Form>
  ) : (
    <KeyValuePairs
      columns={1}
      items={[
        {
          label: t("Label"),
          value: (
            <>
              {term.label}
              {languageLine && (
                <Box
                  variant="small"
                  display="block"
                  color="text-body-secondary"
                >
                  {languageLine}
                </Box>
              )}
            </>
          ),
        },
        { label: t("Description"), value: term.comment || "-" },
      ]}
    />
  );

  const actionItems: ButtonDropdownProps.Item[] = [
    { id: "changeIri", text: t("Change IRI") },
  ];
  if (!isClass) {
    actionItems.push({
      id: "delete",
      text:
        term.kind === "datatypeProperty"
          ? t("Delete attribute")
          : t("Delete relationship"),
    });
  } else if (onAction) {
    actionItems.push({ id: "delete", text: t("Delete class") });
  }
  const header = (
    <Header
      variant="h2"
      description={
        <CopyToClipboard
          variant="inline"
          textToCopy={term.iri}
          copyButtonAriaLabel={t("Copy IRI")}
          copySuccessText={t("IRI copied")}
          copyErrorText={t("Failed to copy IRI")}
          popoverRenderWithPortal
        />
      }
      actions={
        offered && (
          <ButtonDropdown
            items={actionItems}
            {...action}
            expandToViewport
            onItemClick={({ detail }) => {
              if (detail.id === "changeIri") {
                onDialog({
                  kind: "changeIri",
                  iri: term.iri,
                  label: term.label,
                  text: term.iri,
                });
              } else if (term.kind === "class") {
                onAction?.({
                  kind: "delete",
                  iri: term.iri,
                  label: term.label,
                });
              } else {
                onDialog({
                  kind: "deleteProperty",
                  iri: term.iri,
                  label: term.label,
                  property: term.kind,
                  from: "title",
                });
              }
            }}
          >
            {t("Actions")}
          </ButtonDropdown>
        )
      }
    >
      {/* The focus lands here after a dialog's change took away its opener. */}
      <span tabIndex={-1} data-inspector-focus="">
        {term.label} <Badge>{kindLabel(term.kind, t)}</Badge>
      </span>
    </Header>
  );

  const mappings = section(
    "mappings",
    term.mappings.length > 0
      ? t("Mappings ({count})", { count: term.mappings.length })
      : t("Mappings"),
    term.mappings.length === 0 ? (
      <Box variant="small" color="text-body-secondary">
        {/* The engine judges this as the Checks do; its subclasses say
            nothing about it, as none of them need be mapped. */}
        {isClass && term.structuredAnswered ? (
          t(
            "Structured queries can use this term only through a mapped class below it or equivalent to it.",
          )
        ) : (
          <>
            {t("Structured queries cannot use this term.")}{" "}
            <StructuredQueriesInfo />
          </>
        )}
      </Box>
    ) : (
      <List
        ariaLabel={t("Mappings")}
        items={term.mappings.map((m, i) => ({ m, i }))}
        renderItem={({ m, i }) => ({
          id: `${m.triplesMap ?? ""}-${i}`,
          content: [
            m.triplesMap ? iriTail(m.triplesMap) : t("Mapping"),
            m.table && t("(table {table})", { table: sqlName(m.table) }),
            m.column && t("(column {column})", { column: sqlName(m.column) }),
            m.parentTriplesMap &&
              t("(references {map})", { map: iriTail(m.parentTriplesMap) }),
          ]
            .filter(Boolean)
            .join(" "),
        })}
      />
    ),
    term.mappings.length === 0 ? t("Not mapped to a table") : undefined,
  );

  const readOnlyNote = !editable && (
    <Box color="text-body-secondary">
      {deniedReason ??
        t(
          "This term is read-only here: the draft cannot change, or the term belongs to another ontology.",
        )}
    </Box>
  );

  if (!isClass) {
    const ranges = term.range ?? [];
    const domainAndRange = editable ? (
      <SpaceBetween size="m">
        <FormField label={t("Domain")}>
          <SpaceBetween size="xs">
            {(term.domain ?? []).map((d) => (
              <TermRefView key={d.iri} term={d} onOpenTerm={onOpenTerm} />
            ))}
            <ClassPicker
              ariaLabel={t("Change domain")}
              placeholder={t("Change the domain class…")}
              disabled={busy}
              search={search}
              onPick={async (hit) =>
                isApplied(
                  await onApply([
                    { op: "update_property", iri: term.iri, domain: hit.iri },
                  ]),
                )
              }
            />
          </SpaceBetween>
        </FormField>
        {term.kind === "objectProperty" ? (
          <FormField label={t("Range")}>
            <SpaceBetween size="xs">
              {ranges.map((r) => (
                <TermRefView key={r.iri} term={r} onOpenTerm={onOpenTerm} />
              ))}
              <ClassPicker
                ariaLabel={t("Change range")}
                placeholder={t("Change the range class…")}
                disabled={busy}
                search={search}
                onPick={async (hit) =>
                  isApplied(
                    await onApply([
                      { op: "update_property", iri: term.iri, range: hit.iri },
                    ]),
                  )
                }
              />
            </SpaceBetween>
          </FormField>
        ) : (
          <FormField
            label={t("Datatype")}
            description={
              mappedColumn
                ? t("The datatype follows column {column}.", {
                    column: sqlName(mappedColumn),
                  })
                : undefined
            }
          >
            <SpaceBetween direction="horizontal" size="xs">
              <Select
                ariaLabel={t("Datatype")}
                placeholder={t("Choose a datatype")}
                selectedOption={
                  rangeOptions.find((d) => d.value === rangeIri) ?? null
                }
                disabled={busy || !!mappedColumn}
                options={rangeOptions}
                onChange={({ detail }) =>
                  setRangeIri(detail.selectedOption.value ?? null)
                }
              />
              <Button
                disabled={
                  busy ||
                  !!mappedColumn ||
                  !rangeIri ||
                  rangeIri === currentRange
                }
                onClick={() =>
                  rangeIri &&
                  void onApply([
                    { op: "update_property", iri: term.iri, range: rangeIri },
                  ])
                }
              >
                {t("Change datatype")}
              </Button>
            </SpaceBetween>
          </FormField>
        )}
      </SpaceBetween>
    ) : (
      <KeyValuePairs
        columns={1}
        items={[
          {
            label: t("Domain"),
            value: (
              <TermRefs terms={term.domain ?? []} onOpenTerm={onOpenTerm} />
            ),
          },
          term.kind === "objectProperty"
            ? {
                label: t("Range"),
                value: <TermRefs terms={ranges} onOpenTerm={onOpenTerm} />,
              }
            : {
                label: t("Datatype"),
                value: (
                  <>
                    {currentRange ? (
                      <span title={currentRange}>
                        {datatypeLabel(currentRange)}
                      </span>
                    ) : (
                      "-"
                    )}
                    {mappedColumn && (
                      <Box
                        variant="small"
                        display="block"
                        color="text-body-secondary"
                      >
                        {t("The datatype follows column {column}.", {
                          column: sqlName(mappedColumn),
                        })}
                      </Box>
                    )}
                  </>
                ),
              },
        ]}
      />
    );
    return (
      <Container header={header}>
        <SpaceBetween size="s">
          {readOnlyNote}
          {section("details", t("Details"), details)}
          {section(
            "domainRange",
            term.kind === "objectProperty"
              ? t("Domain and range")
              : t("Domain and datatype"),
            domainAndRange,
          )}
          {mappings}
        </SpaceBetween>
      </Container>
    );
  }

  // A class.
  const parents = term.parents ?? [];
  const children = term.children ?? [];
  const { attributes, relationships } = splitProperties(
    term.properties ?? [],
    locale,
  );
  const none = <Box color="text-body-secondary">{t("None")}</Box>;
  const addSubclass = onAction && offered && (
    <Button
      {...action}
      onClick={() =>
        onAction({ kind: "addSubclass", iri: term.iri, label: term.label })
      }
    >
      {t("Add subclass")}
    </Button>
  );
  const hierarchy = (
    <SpaceBetween size="m">
      <FormField label={t("Parents")}>
        <SpaceBetween size="xs">
          {parents.length === 0 ? (
            none
          ) : (
            <List
              ariaLabel={t("Parents")}
              items={parents}
              renderItem={(p) => ({
                id: p.iri,
                content: <TermRefView term={p} onOpenTerm={onOpenTerm} />,
                // One click, as re-adding a declared parent is one pick; an
                // undeclared one (a reference ontology's) only Undo brings back.
                actions: offered && (
                  <Button
                    variant="icon"
                    iconName="close"
                    ariaLabel={t("Remove parent {label}", { label: p.label })}
                    {...action}
                    onClick={() =>
                      void onApply([
                        { op: "remove_parent", iri: term.iri, parent: p.iri },
                      ])
                    }
                  />
                ),
              })}
            />
          )}
          {editable && (
            <ClassPicker
              ariaLabel={t("Add parent")}
              placeholder={t("Add a parent class…")}
              disabled={busy}
              emptyOnPick
              search={search}
              onPick={async (hit) =>
                isApplied(
                  await onApply([
                    { op: "add_parent", iri: term.iri, parent: hit.iri },
                  ]),
                )
              }
            />
          )}
        </SpaceBetween>
      </FormField>
      {(children.length > 0 || addSubclass) && (
        <FormField label={t("Subclasses")}>
          <SpaceBetween size="xs">
            {children.length === 0 ? (
              none
            ) : (
              <List
                ariaLabel={t("Subclasses")}
                items={children}
                renderItem={(c) => ({
                  id: c.iri,
                  content: <TermRefView term={c} onOpenTerm={onOpenTerm} />,
                })}
              />
            )}
            {addSubclass}
          </SpaceBetween>
        </FormField>
      )}
    </SpaceBetween>
  );

  /** The class at the other end of a property, or the datatype of an attribute. */
  function otherEnd(p: StudioTermProperty): React.ReactNode {
    if (p.other === null) return t("open");
    if (isAnonymous(p.other)) {
      return p.kind === "datatypeProperty" && p.direction === "outgoing"
        ? t("(anonymous datatype)")
        : t("(anonymous class)");
    }
    // A declared class stays a link, also at the end of an attribute whose
    // range is a class (the Checks report it), so it can be opened and fixed.
    const datatype =
      p.kind === "datatypeProperty" &&
      p.direction === "outgoing" &&
      !p.otherDeclared;
    return (
      <TermRefView
        term={{
          iri: p.other,
          label: datatype
            ? datatypeLabel(p.other)
            : (p.otherLabel ?? iriTail(p.other)),
          declared: p.otherDeclared,
        }}
        onOpenTerm={onOpenTerm}
      />
    );
  }

  function propertyList(
    id: "attributes" | "relationships",
    items: StudioTermProperty[],
    add: React.ReactNode,
  ) {
    return (
      <SpaceBetween size="xs">
        {items.length === 0 ? (
          none
        ) : (
          <List
            ariaLabel={
              id === "attributes" ? t("Attributes") : t("Relationships")
            }
            items={items}
            renderItem={(p) => ({
              id: p.iri,
              content: (
                <>
                  <TermRefView
                    term={{ iri: p.iri, label: p.label, declared: true }}
                    onOpenTerm={onOpenTerm}
                  />{" "}
                  <Box
                    variant="small"
                    display="inline"
                    color="text-body-secondary"
                  >
                    {/* An attribute names its datatype; anything else says which way it goes. */}
                    {id === "relationships" || p.direction === "incoming"
                      ? `${p.direction === "outgoing" ? t("to") : t("from")} `
                      : null}
                    {otherEnd(p)}
                  </Box>
                </>
              ),
              actions: offered && (
                <Button
                  variant="icon"
                  iconName="remove"
                  ariaLabel={t("Delete property {label}", { label: p.label })}
                  {...action}
                  onClick={() =>
                    onDialog({
                      kind: "deleteProperty",
                      iri: p.iri,
                      label: p.label,
                      property: p.kind,
                      from: id,
                    })
                  }
                />
              ),
            })}
          />
        )}
        {add}
      </SpaceBetween>
    );
  }

  const grounded =
    grounding?.kind === "exact"
      ? t("Exact match to {target}", { target: iriTail(grounding.target) })
      : grounding?.kind === "close"
        ? t("Close match to {target}", { target: iriTail(grounding.target) })
        : t("No grounding");
  const groundingSection = (
    <SpaceBetween size="s">
      <Box variant="small" color="text-body-secondary">
        {t(
          "Grounding names the reference-ontology class this class stands for: an exact match is the same concept, a close match a similar one. The graph draws grounded classes apart from the ones that are not grounded.",
        )}
      </Box>
      {editable ? (
        <Form
          actions={
            <Button
              disabled={
                busy ||
                groundingUnchanged ||
                (matchKind !== "none" && !matchTarget.trim())
              }
              onClick={() =>
                void onApply([
                  matchKind === "exact" || matchKind === "close"
                    ? {
                        op: "set_match",
                        iri: term.iri,
                        kind: matchKind,
                        target: matchTarget.trim(),
                      }
                    : { op: "set_match", iri: term.iri, kind: "none" },
                ])
              }
            >
              {t("Save grounding")}
            </Button>
          }
        >
          <SpaceBetween size="s">
            <FormField label={t("Grounding kind")}>
              <Select
                ariaLabel={t("Grounding kind")}
                selectedOption={
                  groundingKinds.find((k) => k.value === matchKind) ?? null
                }
                disabled={busy}
                options={groundingKinds}
                onChange={({ detail }) =>
                  setMatchKind(detail.selectedOption.value ?? "none")
                }
              />
            </FormField>
            <FormField label={t("Grounding target")}>
              <Input
                ariaLabel={t("Grounding target")}
                placeholder="https://…"
                value={matchTarget}
                disabled={busy || matchKind === "none"}
                onChange={({ detail }) => setMatchTarget(detail.value)}
              />
            </FormField>
          </SpaceBetween>
        </Form>
      ) : (
        <KeyValuePairs
          columns={1}
          items={[
            {
              label: t("Grounding kind"),
              value:
                groundingKinds.find(
                  (k) => k.value === (grounding?.kind ?? "none"),
                )?.label ?? "-",
            },
            {
              label: t("Grounding target"),
              value: grounding ? (
                <span style={{ wordBreak: "break-all" }}>
                  {grounding.target}
                </span>
              ) : (
                "-"
              ),
            },
          ]}
        />
      )}
    </SpaceBetween>
  );

  return (
    <Container header={header}>
      <SpaceBetween size="s">
        {readOnlyNote}
        {section("details", t("Details"), details)}
        {section(
          "hierarchy",
          t("Hierarchy"),
          hierarchy,
          t("{items}, {item}", {
            items: t(
              parents.length === 1 ? "{count} parent" : "{count} parents",
              {
                count: parents.length,
              },
            ),
            item: t(
              children.length === 1 ? "{count} subclass" : "{count} subclasses",
              { count: children.length },
            ),
          }),
        )}
        {section(
          "attributes",
          t("Attributes ({count})", { count: attributes.length }),
          propertyList(
            "attributes",
            attributes,
            offered && (
              <Button
                {...action}
                onClick={() =>
                  onDialog({
                    kind: "addAttribute",
                    iri: term.iri,
                    label: term.label,
                    text: "",
                    datatype: DATATYPES[0].value,
                  })
                }
              >
                {t("Add attribute")}
              </Button>
            ),
          ),
        )}
        {section(
          "relationships",
          t("Relationships ({count})", { count: relationships.length }),
          propertyList(
            "relationships",
            relationships,
            onAction && offered && (
              <Button
                {...action}
                onClick={() =>
                  onAction({
                    kind: "addRelationship",
                    iri: term.iri,
                    label: term.label,
                  })
                }
              >
                {t("Add relationship")}
              </Button>
            ),
          ),
        )}
        {section("grounding", t("Grounding"), groundingSection, grounded)}
        {mappings}
      </SpaceBetween>
    </Container>
  );
}
