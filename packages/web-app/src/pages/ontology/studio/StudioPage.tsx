// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The Ontology designer: edit a proposal's draft directly, or with the
 * assistant. The graph and the Inspector send typed change sets; the Chat
 * tab's assistant proposes change sets that the user previews on the graph
 * and applies. The Checks, Query and Questions tabs check the draft, query it
 * and test it against the namespace's competency questions. Every write names
 * the revision on screen and a 409 DraftConflict reloads the draft. Accept
 * publishes the reviewed revision as the next version; one flash then follows
 * the deployment it asked for. The draft of a proposal that left review
 * (accepted or cancelled) opens read-only, without the controls that only
 * edit. Info opens the page's help in the app's tools drawer.
 *
 * The page fills the window: the graph, and beside it the tabs in a side
 * panel the user can resize or hide, each scroll on their own. Full screen
 * asks the app shell to hide its chrome (see FullScreenProvider).
 */
import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useCanManageOntology } from "@api-hooks/use-can-manage-ontology";
import { useNamespace } from "@api-hooks/use-namespace";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ButtonGroup, {
  type ButtonGroupProps,
} from "@cloudscape-design/components/button-group";
import Checkbox from "@cloudscape-design/components/checkbox";
import Container from "@cloudscape-design/components/container";
import Flashbar, {
  type FlashbarProps,
} from "@cloudscape-design/components/flashbar";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Icon from "@cloudscape-design/components/icon";
import Input from "@cloudscape-design/components/input";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import PanelLayout from "@cloudscape-design/components/panel-layout";
import RadioGroup from "@cloudscape-design/components/radio-group";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Tabs from "@cloudscape-design/components/tabs";
import {
  ApiError,
  useApiClient,
  type ApiClient,
} from "@components/ApiClientProvider";
import { useFullScreen } from "@components/FullScreenProvider";
import {
  INFO_ICON,
  useToolsPanel,
  type DrawerDefinition,
} from "@components/ToolsPanelProvider";
import {
  acceptProposal,
  getOntologyDeployment,
  getProposal,
  listOntologyVersionsPage,
  type OntologyDeployment,
  type Proposal,
} from "../../../services/ontology-engine";
import {
  applyStudioChangeSet,
  applyStudioChanges,
  getStudioDraft,
  getStudioGraph,
  getStudioTerm,
  isDraftConflict,
  isRebaseRequired,
  listStudioHistory,
  openStudioDraft,
  previewStudioChangeSet,
  rebaseFailures,
  rebaseStudioDraft,
  redoStudioChange,
  searchStudioTerms,
  studioErrorDetail,
  undoStudioChange,
  type StudioAcceptPreview,
  type StudioChangeResult,
  type StudioChangeSet,
  type StudioChangeSetPreview,
  type StudioDraft,
  type StudioGraph as StudioGraphData,
  type StudioHistory,
  type StudioOp,
  type StudioPreviewGraph,
  type StudioRebaseFailure,
  type StudioTerm,
  type StudioTermHit,
  type StudioTermKind,
} from "../../../services/studio";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import { proposalStatusText } from "@pages/OntologyPage";
import {
  isAcceptTerminalFailure,
  isProposalAcceptInProgress,
} from "@pages/ontology/induce/helpers";
import {
  AppLink,
  ontologyTabHref,
  proposalHref,
  versionHref,
  WithVersionLink,
} from "@pages/ontology/ontology-links";
import { autoDeployHeldMessage } from "@pages/ontology/versions/versions-helpers";
import { AcceptDialog } from "./AcceptDialog";
import { ChatPanel } from "./ChatPanel";
import { ChecksPanel } from "./ChecksPanel";
import { HistoryPanel } from "./HistoryPanel";
import { Inspector } from "./Inspector";
import { QueryConsole, type ConsoleQuery } from "./QueryConsole";
import { QuestionsPanel } from "./QuestionsPanel";
import { StudioGraph, type GraphAction } from "./StudioGraph";
import { StudioHelpPanel, type HelpTopic } from "./StudioHelpPanel";
import {
  acceptFlashType,
  acceptStepLines,
  conflictMessage,
  errorMessage,
  iriTail,
  MAX_REQUEST_BYTES,
  requestBytes,
  revisionLine,
  type AcceptDeploy,
  type AcceptFlow,
} from "./studio-helpers";
import {
  isNarrowLayout,
  maxPanelSize,
  MIN_PANEL_SIZE,
  NARROW_WINDOW,
  panelDisplay,
  useStoredPanelSize,
  workspaceFloor,
} from "./studio-layout";
import { studioMessageLines } from "./studio-messages";
import { TermPicker } from "./TermPicker";
import "./studio.css";

const ACCEPT_POLL_MS = 2000;
const ACCEPT_TIMEOUT_MS = 5 * 60 * 1000;
/** The accept worker records the auto-deploy outcome a little after "accepted". */
const DEPLOY_OUTCOME_WAIT_MS = 30 * 1000;
/**
 * How long the accept's flash follows the deployment it started, read every
 * ACCEPT_POLL_MS. One usually ends about 30 seconds after the accept.
 */
const DEPLOY_WAIT_MS = 10 * 60 * 1000;
/** How often the page reads an accept that started elsewhere, as the proposal page does. */
const OTHER_ACCEPT_POLL_MS = 3000;
const SEARCH_LIMIT = 15;
/** The tools drawer that holds the designer's help, while the page is shown. */
const HELP_DRAWER_ID = "designer-help";
/** The proposal statuses a draft opens from. */
const OPENABLE_STATUSES = ["pending", "updated", "accept_failed"];
/** The ops that create a term; each creates exactly one, in order. */
const CREATING_OPS: ReadonlySet<StudioOp["op"]> = new Set([
  "add_class",
  "add_object_property",
  "add_datatype_property",
]);

type Dialog =
  | { kind: "addSubclass"; iri: string; label: string; text: string }
  | {
      kind: "addRelationship";
      iri: string;
      label: string;
      text: string;
      target: StudioTermHit | null;
    }
  | { kind: "rename"; iri: string; label: string; text: string }
  | {
      kind: "delete";
      iris: string[];
      label: string;
      cascade: "detach" | "delete";
    }
  | {
      kind: "merge";
      iris: [string, string];
      labels: [string, string];
      target: string;
    };

/** The versions a rebase prompt names. */
type Versions = Pick<StudioDraft, "baseVersion" | "headVersion">;

/** A write was applied, or the page reloaded because the draft moved on or locked, or it was refused. */
type WriteOutcome = "applied" | "reloaded" | "failed";

/** The term the Inspector shows, or why it could not be read. */
interface ShownTerm {
  iri: string;
  term: StudioTerm | null;
  error: string | null;
}

function versionText(version: number | null, t: AppTranslate): string {
  return version === null ? t("no version") : t("v{version}", { version });
}

function versionOf(value: unknown): number | null {
  return typeof value === "number" ? value : null;
}

/**
 * What the flash of an accept from this page says. While a deployment can be
 * followed, a line per step: the published version links its own page, and
 * the deployment, once it started, the Versions tab. The icons take the
 * flash's own colour, as its text does: a status indicator's colours would
 * not show on the flash's coloured background. Otherwise a sentence: no
 * deployment was asked for, it was held, or the accept worker did not say in
 * time whether it started one.
 */
function AcceptFlashContent({
  flow,
  namespace,
}: {
  flow: AcceptFlow;
  namespace: string;
}) {
  const { t } = useAppI18n();
  const lines = acceptStepLines(flow, t);
  if (lines === null) {
    const { deploy, version } = flow;
    const published = t("Published as version {version}.");
    const text =
      deploy.kind === "held"
        ? `${t("Published as version {version}, but not deployed.")} ${autoDeployHeldMessage(deploy.held, t)}`
        : deploy.kind === "not-asked"
          ? `${published} ${t("Deploy it from {versions}.")}`
          : `${published} ${t("Deployment requested. Check {versions} for its status.")}`;
    return (
      <WithVersionLink text={text} namespace={namespace} version={version} />
    );
  }
  return (
    <SpaceBetween size="xxs">
      {lines.map((line) => (
        <div key={line.text}>
          <Icon name={line.icon} />{" "}
          {line.version === undefined ? (
            line.text
          ) : (
            <WithVersionLink
              text={line.text}
              namespace={namespace}
              version={line.version}
            />
          )}
          {line.tab && (
            <>
              {" "}
              <AppLink href={ontologyTabHref(namespace, line.tab)}>
                {t("View versions")}
              </AppLink>
            </>
          )}
        </div>
      ))}
    </SpaceBetween>
  );
}

/**
 * The designer's help, as the app's tools drawer takes it: the page's own
 * help, so it takes the place of the app-wide help, under its icon.
 */
function helpDrawer(
  t: AppTranslate,
  focusRequest: number,
  focusTarget: React.MutableRefObject<HelpTopic | null>,
): DrawerDefinition {
  return {
    id: HELP_DRAWER_ID,
    content: (
      <StudioHelpPanel focusRequest={focusRequest} focusTarget={focusTarget} />
    ),
    trigger: { iconSvg: INFO_ICON },
    ariaLabels: {
      drawerName: t("Ontology designer help"),
      // The toolbar shows its button as an icon alone: this is its only name.
      triggerButton: t("Ontology designer help"),
      closeButton: t("Close Ontology designer help"),
    },
  };
}

/**
 * A selection of several classes holds only the ones on screen, so "Delete
 * selected" and "Merge…" never reach a class the user cannot see. One IRI is
 * left alone: it can be a property or a class the Inspector opened.
 */
function onScreen(ids: string[], graph: StudioGraphData): string[] {
  if (ids.length < 2) return ids;
  const present = new Set(graph.nodes.map((n) => n.iri));
  const kept = ids.filter((i) => present.has(i));
  return kept.length === ids.length ? ids : kept;
}

/**
 * The selection once `ops` were applied: a class they created becomes it, a
 * renamed or merged term is followed to its new IRI, a deleted one leaves.
 */
function selectionAfter(
  selected: string[],
  ops: StudioOp[],
  created: string[],
): string[] {
  const newClass = ops
    .filter((o) => CREATING_OPS.has(o.op))
    .findIndex((o) => o.op === "add_class");
  if (newClass >= 0 && created[newClass]) return [created[newClass]];
  let next = selected;
  for (const op of ops) {
    if (op.op === "change_iri") {
      next = next.map((i) => (i === op.iri ? op.newIri : i));
    } else if (op.op === "merge_classes") {
      next = [...new Set(next.map((i) => (i === op.source ? op.target : i)))];
    } else if (op.op === "delete_class" || op.op === "delete_property") {
      next = next.filter((i) => i !== op.iri);
    }
  }
  const same =
    next.length === selected.length && next.every((i, n) => i === selected[n]);
  return same ? selected : next;
}

function dialogHeader(dialog: Dialog | null, t: AppTranslate): string {
  switch (dialog?.kind) {
    case "addSubclass":
      return t("Add a subclass of {label}", { label: dialog.label });
    case "addRelationship":
      return t("Add a relationship from {label}", { label: dialog.label });
    case "rename":
      return t("Rename {label}", { label: dialog.label });
    case "delete":
      return t("Delete {label}", { label: dialog.label });
    case "merge":
      return t("Merge classes");
    default:
      return "";
  }
}

function dialogReady(dialog: Dialog): boolean {
  switch (dialog.kind) {
    case "addSubclass":
      return !!dialog.text.trim();
    case "addRelationship":
      return !!dialog.text.trim() && dialog.target !== null;
    case "rename":
      return !!dialog.text.trim() && dialog.text.trim() !== dialog.label;
    default:
      return true;
  }
}

/**
 * The change set a confirmed dialog sends (field names as in the engine's
 * ops.py). `lang` is the language of the label a renamed class shows.
 */
function dialogOps(dialog: Dialog, lang?: string | null): StudioOp[] {
  switch (dialog.kind) {
    case "addSubclass":
      return [
        { op: "add_class", label: dialog.text.trim(), parents: [dialog.iri] },
      ];
    case "addRelationship":
      return dialog.target
        ? [
            {
              op: "add_object_property",
              label: dialog.text.trim(),
              domain: dialog.iri,
              range: dialog.target.iri,
            },
          ]
        : [];
    case "rename":
      return [
        {
          op: "set_label",
          iri: dialog.iri,
          label: dialog.text.trim(),
          ...(lang ? { lang } : {}),
        },
      ];
    case "delete":
      return dialog.iris.map((iri) => ({
        op: "delete_class",
        iri,
        cascade: dialog.cascade,
      }));
    case "merge":
      return [
        {
          op: "merge_classes",
          source:
            dialog.iris.find((i) => i !== dialog.target) ?? dialog.iris[0],
          target: dialog.target,
        },
      ];
  }
}

export function StudioRoute() {
  const { namespaceId, proposalId } = useParams<{
    namespaceId: string;
    proposalId: string;
  }>();
  const apiClient = useApiClient();
  if (!namespaceId || !proposalId) return null;
  return (
    <StudioPage
      key={`${namespaceId}/${proposalId}`}
      apiClient={apiClient}
      namespace={namespaceId}
      proposalId={proposalId}
    />
  );
}

export interface StudioPageProps {
  apiClient: ApiClient;
  namespace: string;
  proposalId: string;
}

export function StudioPage({
  apiClient,
  namespace,
  proposalId,
}: StudioPageProps) {
  const navigate = useNavigate();
  const { t } = useAppI18n();
  const { name: nsName } = useNamespace(namespace);
  useBreadcrumbTrail([
    { text: nsName, href: `/namespaces/${namespace}`, namespaceId: namespace },
    { text: t("Ontology") },
    {
      text: t("Induction"),
      href: `/namespaces/${namespace}/ontology`,
      namespaceId: namespace,
    },
    {
      text: proposalId,
      href: proposalHref(namespace, proposalId),
      namespaceId: namespace,
    },
    { text: t("Ontology designer") },
  ]);
  // A role that only reads (a platform viewer) is not offered what the API would refuse it.
  const canChange = useCanManageOntology(namespace);
  const denied = canChange
    ? undefined
    : t("Your role on this namespace does not allow this.");
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [draft, setDraft] = useState<StudioDraft | null>(null);
  const [graph, setGraph] = useState<StudioGraphData | null>(null);
  // The graph's focus view starts on the engine's choice: no class was asked for.
  const [defaultFocus, setDefaultFocus] = useState(false);
  const [notOpen, setNotOpen] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [shown, setShown] = useState<ShownTerm | null>(null);
  const [history, setHistory] = useState<StudioHistory | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [flash, setFlash] = useState<FlashbarProps.MessageDefinition[]>([]);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [dialogError, setDialogError] = useState<string | null>(null);
  const [tab, setTab] = useState("inspector");
  // The layout: full screen, whether the side panel shows beside the graph,
  // and whether it shows in the graph's place in a layout too narrow for both
  // (the graph shows first there), the workspace width PanelLayout measured
  // (0 until it has), and the workspace height that keeps the canvas readable.
  const { fullScreen, setFullScreen } = useFullScreen();
  const [panelShown, setPanelShown] = useState(true);
  const [narrowPanelShown, setNarrowPanelShown] = useState(false);
  const [layoutWidth, setLayoutWidth] = useState(0);
  const [panelSize, onPanelResize] = useStoredPanelSize();
  const [workspaceMin, setWorkspaceMin] = useState<number | null>(null);
  const workspaceRef = useRef<HTMLDivElement>(null);
  // What another tab hands to the chat or the query console when it opens
  // it: a message, a query, or the change set the chat brings into view.
  const [chatPrefill, setChatPrefill] = useState<string | null>(null);
  const [queryPrefill, setQueryPrefill] = useState<ConsoleQuery | null>(null);
  const [shownChangeSet, setShownChangeSet] = useState<string | null>(null);
  const takeChatPrefill = useCallback(() => setChatPrefill(null), []);
  const takeQueryPrefill = useCallback(() => setQueryPrefill(null), []);
  const takeShownChangeSet = useCallback(() => setShownChangeSet(null), []);
  const [failures, setFailures] = useState<StudioRebaseFailure[] | null>(null);
  const [skips, setSkips] = useState<string[]>([]);
  const [rebaseOffer, setRebaseOffer] = useState<Versions | null>(null);
  const [acceptOpen, setAcceptOpen] = useState(false);
  const [accepting, setAccepting] = useState(false);
  // The accept that landed from this page, while its flash follows it; it
  // shows in place of the other notices.
  const [acceptFlow, setAcceptFlow] = useState<AcceptFlow | null>(null);
  // The served version: after a rollback it is older than the one the next version builds on.
  const [activeVersion, setActiveVersion] = useState<number | null>(null);
  // The change set previewed on the graph, with the graph after it.
  const [preview, setPreview] = useState<{
    changeSetId: string;
    graph: StudioPreviewGraph;
  } | null>(null);
  // The class the user focused on; null asks for the graph without a focus.
  const focus = useRef<string | null>(null);
  // Each bumped per request: only the latest answer is shown.
  const loadRequest = useRef(0);
  const historyRequest = useRef(0);
  const activeRequest = useRef(0);
  const termRequest = useRef(0);
  // The term the Inspector wants and the revision on screen, as of the last
  // render: a reload that finds another revision reads that term again.
  const inspected = useRef<{ iri: string | null; revision?: number }>({
    iri: null,
  });
  // `busy` only takes effect on the next render; this is set at once, so a
  // second write cannot start before the first one has disabled the forms.
  const writing = useRef(false);
  const flashId = useRef(0);
  // The id of the accept flow on screen, set at once (the state shows only
  // on the next render): its follow-up stops once the flash goes.
  const followedAccept = useRef<string | null>(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // ── Help ──
  // Where an Info link asked the help to move focus, until it did.
  const helpFocus = useRef<HelpTopic | null>(null);
  const helpRequests = useRef(0);
  const { registerDrawer, unregisterDrawer, openDrawer } = useToolsPanel();
  useEffect(() => {
    registerDrawer(helpDrawer(t, helpRequests.current, helpFocus));
    return () => unregisterDrawer(HELP_DRAWER_ID);
  }, [registerDrawer, unregisterDrawer, t]);
  // Registered again with a new request, so that help already open takes
  // focus too.
  function openHelp(topic: HelpTopic) {
    helpFocus.current = topic;
    helpRequests.current += 1;
    registerDrawer(helpDrawer(t, helpRequests.current, helpFocus));
    openDrawer(HELP_DRAWER_ID);
  }

  /** Shows one notice in place of the one shown, the accept's flash included. */
  const notify = useCallback(
    (type: FlashbarProps.Type, content: React.ReactNode) => {
      const id = `studio-${++flashId.current}`;
      followedAccept.current = null;
      setAcceptFlow(null);
      setFlash([
        {
          id,
          type,
          content,
          dismissible: true,
          dismissLabel: t("Dismiss"),
          onDismiss: () => setFlash([]),
        },
      ]);
    },
    [t],
  );

  /** Starts the one flash that follows an accept which published `version`. */
  function showAcceptFlow(version: number, deploy: AcceptDeploy): string {
    const id = `studio-${++flashId.current}`;
    followedAccept.current = id;
    setFlash([]);
    setAcceptFlow({ id, version, deploy });
    return id;
  }

  /** Moves the accept's flash `id` on to `deploy`, unless it has gone. */
  function followUp(id: string, deploy: AcceptDeploy) {
    setAcceptFlow((f) => (f?.id === id ? { ...f, deploy } : f));
  }

  const loadHistory = useCallback(async () => {
    const request = ++historyRequest.current;
    setHistoryLoading(true);
    try {
      const h = await listStudioHistory(apiClient, namespace, proposalId);
      if (request !== historyRequest.current) return;
      setHistory(h);
      setHistoryError(null);
    } catch (e) {
      if (request === historyRequest.current)
        setHistoryError(errorMessage(e, t));
    } finally {
      if (request === historyRequest.current) setHistoryLoading(false);
    }
  }, [apiClient, namespace, proposalId, t]);

  // Appends the next (older) page; a reload of the first page supersedes it.
  const loadOlderHistory = useCallback(async () => {
    const nextToken = history?.nextToken;
    if (!nextToken) return;
    const request = ++historyRequest.current;
    setHistoryLoading(true);
    try {
      const page = await listStudioHistory(apiClient, namespace, proposalId, {
        nextToken,
      });
      if (request !== historyRequest.current) return;
      setHistory((h) =>
        h ? { ...page, entries: [...h.entries, ...page.entries] } : page,
      );
      setHistoryError(null);
    } catch (e) {
      if (request === historyRequest.current)
        setHistoryError(errorMessage(e, t));
    } finally {
      if (request === historyRequest.current) setHistoryLoading(false);
    }
  }, [apiClient, namespace, proposalId, history?.nextToken, t]);

  /**
   * Reads the active version again: a deploy or a rollback made elsewhere changes
   * it, as a publish there changes the head the draft reports. Best effort:
   * without it the page only leaves out the notice.
   */
  const loadActiveVersion = useCallback(async () => {
    const request = ++activeRequest.current;
    try {
      const page = await listOntologyVersionsPage(apiClient, namespace, {
        maxResults: 1,
      });
      if (mounted.current && request === activeRequest.current)
        setActiveVersion(page.activeVersion ?? null);
    } catch {
      // Keeps the last one read.
    }
  }, [apiClient, namespace]);

  /**
   * Reads the Inspector's term `iri`. Resolves what shows the answer: the
   * term, why it could not be read, or nothing to inspect when the draft no
   * longer has it. Only the newest read shows anything.
   */
  const readTerm = useCallback(
    async (iri: string): Promise<() => void> => {
      const request = ++termRequest.current;
      let show: () => void;
      try {
        const term = await getStudioTerm(apiClient, namespace, proposalId, iri);
        show = () => setShown({ iri, term, error: null });
      } catch (e) {
        if (e instanceof ApiError && e.code === "TermNotFound") {
          // No longer in the draft (deleted elsewhere, undone): nothing to inspect.
          show = () => {
            setSelected((s) => (s.length === 1 && s[0] === iri ? [] : s));
            setShown(null);
          };
        } else {
          const error = errorMessage(e, t);
          show = () => setShown({ iri, term: null, error });
        }
      }
      return () => {
        if (request === termRequest.current) show();
      };
    },
    [apiClient, namespace, proposalId, t],
  );

  /**
   * Reads the proposal, the draft, its graph and history again. `nextFocus`
   * moves the focus (null: none); left out, the focus stays. `background`
   * (after a deployment) leaves out the history, which a deployment does not
   * change, and keeps the page as it is when a read fails.
   * Resolves the draft now on screen, or null when this load was not shown.
   */
  const reload = useCallback(
    async (
      nextFocus?: string | null,
      { background = false }: { background?: boolean } = {},
    ): Promise<StudioDraft | null> => {
      if (nextFocus !== undefined) focus.current = nextFocus;
      const request = ++loadRequest.current;
      const latest = () => mounted.current && request === loadRequest.current;
      const fetchGraph = (at: string | null) =>
        at === null
          ? getStudioGraph(apiClient, namespace, proposalId)
          : getStudioGraph(apiClient, namespace, proposalId, at);
      try {
        const [p, d] = await Promise.all([
          getProposal(apiClient, namespace, proposalId),
          getStudioDraft(apiClient, namespace, proposalId).catch(
            (e: unknown) => {
              if (e instanceof ApiError && e.code === "StudioDraftNotOpen")
                return null;
              throw e;
            },
          ),
        ]);
        if (!latest()) return null;
        if (d === null) {
          setProposal(p);
          setNotOpen(true);
          setLoadError(null);
          return null;
        }
        if (!background) void loadHistory();
        void loadActiveVersion();
        const at = focus.current;
        // A new revision can change the Inspector's term too (its parents, its
        // properties, the label an undo restored): read it with the graph and
        // show the two together, so the header never runs ahead of the Inspector.
        const { iri: inspect, revision: shownAt } = inspected.current;
        const termRead =
          inspect !== null && d.revision !== shownAt ? readTerm(inspect) : null;
        let g: StudioGraphData;
        // The focus this graph was read with: an older load can change the
        // shared one meanwhile.
        let readWith = at;
        try {
          g = await fetchGraph(at);
        } catch (e) {
          // The focused class is gone (deleted, renamed, undone): show the graph without it.
          if (
            at === null ||
            !(e instanceof ApiError && e.code === "TermNotFound")
          )
            throw e;
          focus.current = null;
          readWith = null;
          g = await fetchGraph(null);
        }
        const showTerm = await termRead;
        if (!latest()) return null;
        setProposal(p);
        setDraft(d);
        setGraph(g);
        setDefaultFocus(readWith === null);
        setNotOpen(false);
        setLoadError(null);
        showTerm?.();
        return d;
      } catch (e) {
        if (latest() && !background) setLoadError(errorMessage(e, t));
        return null;
      }
    },
    [
      apiClient,
      namespace,
      proposalId,
      loadHistory,
      loadActiveVersion,
      readTerm,
      t,
    ],
  );

  useEffect(() => {
    void reload();
  }, [reload]);

  // An accept that started elsewhere (another tab or another user), not the
  // one this page follows itself: the proposal is read every few seconds and,
  // once that accept ends, the draft again, so the page shows the version it
  // published, or the draft back in review with why the accept failed. A
  // failed read of the draft keeps the page, and the next read tries again.
  const otherAccept =
    draft !== null && isProposalAcceptInProgress(draft.status) && !accepting;
  useEffect(() => {
    if (!otherAccept) return;
    let stopped = false;
    let failureShown = false;
    const timer = window.setInterval(() => {
      getProposal(apiClient, namespace, proposalId)
        .then((p) => {
          if (stopped || isProposalAcceptInProgress(p.status)) return;
          if (!failureShown && isAcceptTerminalFailure(p)) {
            failureShown = true;
            notify(
              "error",
              p.accept_error || t("Accept failed. Accept again to retry."),
            );
          }
          return reload(undefined, { background: true });
        })
        .catch(() => {
          // A transient read error: the next read tries again.
        });
    }, OTHER_ACCEPT_POLL_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [otherAccept, apiClient, namespace, proposalId, reload, notify, t]);

  // The Inspector's term: read when another term is wanted. Each reload that
  // finds a new revision reads it again and shows it with the draft, so until
  // then the old one stays on screen.
  const wanted = selected.length === 1 ? selected[0] : null;
  const revision = draft?.revision;
  inspected.current = { iri: wanted, revision };
  useEffect(() => {
    if (wanted === null) return;
    const load = async () => {
      const show = await readTerm(wanted);
      show();
    };
    void load();
  }, [wanted, readTerm]);

  // A new graph (a reload, another focus) can leave selected classes off screen.
  useEffect(() => {
    if (graph) setSelected((s) => onScreen(s, graph));
  }, [graph]);

  // Full screen ends with the page, and whenever the page cannot show the
  // draft: the shell's navigation comes back with the error or the notice.
  useEffect(() => () => setFullScreen(false), [setFullScreen]);
  useEffect(() => {
    if (loadError || notOpen) setFullScreen(false);
  }, [loadError, notOpen, setFullScreen]);

  // A layout too narrow for both side by side shows the graph or the panel.
  // Until PanelLayout has measured it, the window says whether it is.
  const narrow =
    layoutWidth > 0
      ? isNarrowLayout(layoutWidth)
      : window.innerWidth < NARROW_WINDOW;
  // Each layout keeps its own choice: a narrow spell (the side navigation
  // open in a small window) leaves the panel beside the graph for after it.
  const panelVisible = narrow ? narrowPanelShown : panelShown;
  const setPanelVisible = narrow ? setNarrowPanelShown : setPanelShown;

  // The workspace's minimum height keeps the canvas readable; below it the
  // page scrolls. Measured before the workspace is first drawn, then when the
  // canvas or the workspace changes size: notes above the canvas, a narrow
  // layout showing the graph again.
  const workspaceShown =
    draft !== null && graph !== null && !loadError && !notOpen;
  useLayoutEffect(() => {
    const workspace = workspaceRef.current;
    if (!workspaceShown || !workspace) return;
    const measure = () => {
      const floor = workspaceFloor(workspace);
      if (floor !== null) setWorkspaceMin(floor);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(workspace);
    const canvas = workspace.querySelector(".coa-studio-canvas");
    if (canvas) observer.observe(canvas);
    return () => observer.disconnect();
  }, [workspaceShown]);

  // Bumped by each preview request and each hide, so only the newest answer
  // is drawn: an older one arriving late, or one for a hidden preview, is not.
  const previewRequest = useRef(0);
  const shownRevision = useRef(revision);
  shownRevision.current = revision;
  const hidePreview = useCallback(() => {
    previewRequest.current++;
    setPreview(null);
  }, []);

  // A preview shows one revision: any change of the draft ends it.
  useEffect(() => {
    hidePreview();
  }, [revision, hidePreview]);

  /** Previews ops of a change set on the graph (all for null), around the graph's focus. */
  const previewChangeSet = useCallback(
    async (
      changeSet: StudioChangeSet,
      opIndexes: number[] | null,
    ): Promise<StudioChangeSetPreview | null> => {
      const request = ++previewRequest.current;
      try {
        const result = await previewStudioChangeSet(
          apiClient,
          namespace,
          proposalId,
          changeSet.changeSetId,
          opIndexes,
          graph?.mode === "focus" ? graph.focus : null,
        );
        if (request !== previewRequest.current) return result;
        if (result.revision !== shownRevision.current) {
          // Built on another revision than the one on screen: show the draft as it is now.
          setPreview(null);
          void reload();
          return result;
        }
        setPreview(
          result.applies && result.graph
            ? { changeSetId: changeSet.changeSetId, graph: result.graph }
            : null,
        );
        return result;
      } catch (e) {
        if (request === previewRequest.current)
          notify("error", errorMessage(e, t));
        return null;
      }
    },
    [apiClient, namespace, proposalId, graph, reload, notify, t],
  );

  // A Shift-click adds to whatever was selected, even a term the Inspector opened.
  const changeSelection = useCallback(
    (ids: string[]) => setSelected(graph ? onScreen(ids, graph) : ids),
    [graph],
  );

  // The accept preview can know more than the draft on screen: a version
  // published since, or a change made elsewhere.
  const onPreview = useCallback(
    (preview: StudioAcceptPreview) => {
      if (preview.rebaseRequired) {
        setRebaseOffer({
          baseVersion: preview.baseVersion,
          headVersion: preview.headVersion,
        });
      }
      if (preview.revision !== revision) void reload();
    },
    [revision, reload],
  );

  const search = useCallback(
    async (q: string, kind?: StudioTermKind): Promise<StudioTermHit[]> =>
      (
        await searchStudioTerms(apiClient, namespace, proposalId, q, {
          kind,
          limit: SEARCH_LIMIT,
        })
      ).terms,
    [apiClient, namespace, proposalId],
  );

  /** Marks a write as running, or answers false when one already is. */
  function begin(): boolean {
    if (writing.current) return false;
    writing.current = true;
    setBusy(true);
    return true;
  }

  function end() {
    writing.current = false;
    setBusy(false);
  }

  /** The draft moved on under this page (409 DraftConflict): say so and show it as it is now. */
  async function reloadAfterConflict() {
    notify("info", conflictMessage(t));
    await reload();
  }

  /**
   * Runs one write against the revision on screen and reloads after it. A
   * refusal goes to `onError` (the flash bar unless a dialog shows it).
   */
  async function write(
    run: (revision: number) => Promise<StudioChangeResult>,
    {
      onApplied,
      onError = (m: string) => notify("error", m),
    }: {
      onApplied?: (result: StudioChangeResult) => void;
      onError?: (message: string) => void;
    } = {},
  ): Promise<WriteOutcome> {
    if (!draft || !begin()) return "failed";
    try {
      const result = await run(draft.revision);
      onApplied?.(result);
      if (result.warnings.length > 0) {
        const warnings = studioMessageLines(
          t,
          result.warningMessages,
          result.warnings,
        );
        notify("warning", warnings.join(" "));
      } else {
        setFlash([]);
      }
      await reload();
      return "applied";
    } catch (e) {
      if (isDraftConflict(e)) {
        await reloadAfterConflict();
        return "reloaded";
      }
      if (e instanceof ApiError && e.code === "ProposalNotEditable") {
        // Accepted or cancelled meanwhile: the reload shows it read-only.
        notify("error", errorMessage(e, t));
        await reload();
        return "reloaded";
      }
      onError(errorMessage(e, t));
      return "failed";
    } finally {
      end();
    }
  }

  function apply(
    ops: StudioOp[],
    onError: (message: string) => void = (m) => notify("error", m),
  ): Promise<WriteOutcome> {
    // Measured as applyStudioChanges sends it: past MAX_REQUEST_BYTES the WAF
    // would answer a bare 403.
    if (
      draft &&
      requestBytes({ ops, expectedRevision: draft.revision, dryRun: false }) >
        MAX_REQUEST_BYTES
    ) {
      onError(
        t(
          "This change is too large to send: a change is at most 8 KB, and Japanese, Korean and other non-Latin characters take up to 3 bytes each. Shorten the text.",
        ),
      );
      return Promise.resolve("failed");
    }
    return write(
      (rev) => applyStudioChanges(apiClient, namespace, proposalId, ops, rev),
      {
        onApplied: (result) =>
          setSelected((s) => selectionAfter(s, ops, result.created)),
        onError,
      },
    );
  }

  /** Applies ops of a change set (all for null); resolves why it was refused, or null. */
  async function applyChangeSet(
    changeSet: StudioChangeSet,
    opIndexes: number[] | null,
  ): Promise<string | null> {
    let refusal: string | null = null;
    const outcome = await write(
      (rev) =>
        applyStudioChangeSet(
          apiClient,
          namespace,
          proposalId,
          changeSet.changeSetId,
          rev,
          opIndexes,
        ),
      {
        onError: (m) => {
          refusal = m;
        },
      },
    );
    if (outcome === "applied") hidePreview();
    return refusal;
  }

  async function open() {
    if (!begin()) return;
    try {
      await openStudioDraft(apiClient, namespace, proposalId);
      await reload();
    } catch (e) {
      notify("error", errorMessage(e, t));
    } finally {
      end();
    }
  }

  async function rebase(skipOps: string[] = []) {
    if (!draft || !begin()) return;
    try {
      const result = await rebaseStudioDraft(
        apiClient,
        namespace,
        proposalId,
        draft.revision,
        skipOps,
      );
      setFailures(null);
      setRebaseOffer(null);
      const values = {
        version: versionText(result.baseVersion, t),
        replayed: result.replayed,
        skipped: result.skipped.length,
      };
      notify(
        "success",
        result.skipped.length
          ? t(
              "Updated to {version}: {replayed} change(s) replayed, {skipped} skipped.",
              values,
            )
          : t("Updated to {version}: {replayed} change(s) replayed.", values),
      );
      await reload();
    } catch (e) {
      const failed = rebaseFailures(e);
      if (failed.length > 0) {
        // The ops this try skipped stay listed and skipped, beside the ones that failed now:
        // the engine does not replay the skipped ones, so it cannot report them again.
        const kept = (failures ?? []).filter((f) => skipOps.includes(f.opId));
        const shown = [
          ...kept,
          ...failed.filter((f) => !skipOps.includes(f.opId)),
        ];
        setFailures(shown);
        setSkips(shown.map((f) => f.opId));
        return;
      }
      setFailures(null);
      if (isDraftConflict(e)) {
        await reloadAfterConflict();
      } else if (e instanceof ApiError && e.code === "NothingToRebase") {
        setRebaseOffer(null);
        notify("info", t("The draft is already built on the newest version."));
        await reload();
      } else {
        notify("error", errorMessage(e, t));
      }
    } finally {
      end();
    }
  }

  /**
   * Moves the accept's flash `id` on as the deployment the accept asked for
   * goes: the accept worker records it (or why it held it) a little after
   * "accepted", then the deployment runs until it is deployed or fails. Each
   * wait is bounded: past it, the flash says what still runs and where to
   * follow it. This stops when the page closes or the flash goes.
   */
  async function followDeployment(id: string, accepted: Proposal) {
    const shown = () => mounted.current && followedAccept.current === id;
    let p = accepted;
    const recordedBy = Date.now() + DEPLOY_OUTCOME_WAIT_MS;
    while (
      !p.auto_deploy_id &&
      !p.auto_deploy_held &&
      Date.now() < recordedBy
    ) {
      await new Promise((r) => setTimeout(r, ACCEPT_POLL_MS));
      if (!shown()) return;
      try {
        p = await getProposal(apiClient, namespace, proposalId);
      } catch {
        // A transient read error: keep polling until the deadline.
      }
    }
    if (!shown()) return;
    if (p.auto_deploy_held) {
      followUp(id, { kind: "held", held: p.auto_deploy_held });
      return;
    }
    const deploymentId = p.auto_deploy_id;
    if (!deploymentId) {
      followUp(id, { kind: "unrecorded" });
      return;
    }
    followUp(id, { kind: "deploying" });
    let deployment: OntologyDeployment | null = null;
    const deployedBy = Date.now() + DEPLOY_WAIT_MS;
    while (
      (deployment === null || deployment.status === "DEPLOYING") &&
      Date.now() < deployedBy
    ) {
      await new Promise((r) => setTimeout(r, ACCEPT_POLL_MS));
      if (!shown()) return;
      try {
        deployment = await getOntologyDeployment(
          apiClient,
          namespace,
          deploymentId,
        );
      } catch {
        // A transient read error: keep polling until the deadline.
      }
    }
    if (!shown()) return;
    if (deployment === null || deployment.status === "DEPLOYING") {
      followUp(id, { kind: "late" });
      return;
    }
    // The deployment moved the active version, or may have when it failed
    // part-way: read the draft and the active version again.
    void reload(undefined, { background: true });
    followUp(
      id,
      deployment.status === "DEPLOYED"
        ? { kind: "deployed" }
        : { kind: "failed", error: deployment.error ?? null },
    );
  }

  /** Polls the proposal after a 202 until its accept lands, as ProposalDetail does. */
  async function followAccept(deploy: boolean) {
    const start = Date.now();
    while (Date.now() - start < ACCEPT_TIMEOUT_MS) {
      await new Promise((r) => setTimeout(r, ACCEPT_POLL_MS));
      if (!mounted.current) return;
      let fresh: Proposal;
      try {
        fresh = await getProposal(apiClient, namespace, proposalId);
      } catch {
        continue; // A transient read error: keep polling until the deadline.
      }
      if (!mounted.current) return;
      setProposal(fresh);
      if (fresh.status === "accepted") {
        const version = fresh.published_version;
        if (version == null) {
          notify("success", t("Accepted."));
          await reload();
          return;
        }
        const id = showAcceptFlow(
          version,
          !deploy
            ? { kind: "not-asked" }
            : fresh.auto_deploy_held
              ? { kind: "held", held: fresh.auto_deploy_held }
              : fresh.auto_deploy_id
                ? { kind: "deploying" }
                : { kind: "starting" },
        );
        await reload();
        // Followed in the background: the accept itself has landed.
        if (deploy && !fresh.auto_deploy_held) void followDeployment(id, fresh);
        return;
      }
      if (isAcceptTerminalFailure(fresh)) {
        notify(
          "error",
          fresh.accept_error || t("Accept failed. Accept again to retry."),
        );
        const d = await reload();
        // The code outlives a later rebase: trust it only while the accept is failed.
        if (
          d &&
          fresh.status === "accept_failed" &&
          fresh.accept_progress?.code === "RebaseRequired"
        ) {
          setRebaseOffer({
            baseVersion: d.baseVersion,
            headVersion: d.headVersion,
          });
        }
        return;
      }
    }
    notify(
      "warning",
      t("Accept is still running after 5 minutes; refresh the page to check."),
    );
  }

  /**
   * Says why the engine refused this page's accept with a 409, once the draft
   * was read again: another accept, from another tab or another user, can
   * have taken the draft first (DraftConflict at the revision sent,
   * ProposalNotEditable, or the 409 of an accept already running). The page
   * then follows that accept until it ends. Otherwise a change landed first,
   * or the refusal says why. A failed read keeps the page as it is.
   */
  async function refusedAccept(e: ApiError) {
    const d = await reload(undefined, { background: true });
    if (d) void loadHistory();
    if (
      d &&
      (isProposalAcceptInProgress(d.status) || d.status === "accepted")
    ) {
      notify(
        "info",
        t(
          "This draft was accepted first in another tab or by someone else, so this accept did not run. The page shows that accept's result when it ends.",
        ),
      );
    } else if (isDraftConflict(e)) {
      notify("info", conflictMessage(t));
    } else {
      notify("error", errorMessage(e, t));
    }
  }

  async function accept(deploy: boolean) {
    if (!draft || accepting) return;
    setAccepting(true);
    try {
      await acceptProposal(apiClient, namespace, proposalId, {
        deploy,
        expectedRevision: draft.revision,
      });
    } catch (e) {
      setAccepting(false);
      setAcceptOpen(false);
      if (isRebaseRequired(e)) {
        const detail = studioErrorDetail(e);
        setRebaseOffer({
          baseVersion: versionOf(detail?.baseVersion),
          headVersion: versionOf(detail?.headVersion),
        });
        await reload();
      } else if (e instanceof ApiError && e.status === 409) {
        await refusedAccept(e);
      } else {
        notify("error", errorMessage(e, t));
      }
      return;
    }
    setAcceptOpen(false);
    try {
      await followAccept(deploy);
    } finally {
      if (mounted.current) setAccepting(false);
    }
  }

  function openDialog(next: Dialog) {
    setDialogError(null);
    setDialog(next);
  }

  /** The Add relationship dialog's target class: a pick sets it, an edit of the box drops it. */
  function setTarget(target: StudioTermHit | null) {
    // Functional: a pick's own edit and the pick arrive in one batch, and
    // the pick has to be what stands.
    setDialog((d) => (d?.kind === "addRelationship" ? { ...d, target } : d));
  }

  function onAction(action: GraphAction) {
    const { iri, label } = action;
    switch (action.kind) {
      case "addSubclass":
        openDialog({ kind: "addSubclass", iri, label, text: "" });
        break;
      case "addRelationship":
        openDialog({
          kind: "addRelationship",
          iri,
          label,
          text: "",
          target: null,
        });
        break;
      case "rename":
        openDialog({ kind: "rename", iri, label, text: label });
        break;
      case "delete":
        openDialog({ kind: "delete", iris: [iri], label, cascade: "detach" });
        break;
    }
  }

  /**
   * The language of the label `iri` shows, which set_label replaces (as the
   * Inspector does): sent untagged, it would add a second label beside it.
   */
  async function shownLabelLang(iri: string): Promise<string | null> {
    const term = await getStudioTerm(apiClient, namespace, proposalId, iri);
    return term.labels.find((l) => l.value === term.label)?.lang ?? null;
  }

  async function confirmDialog() {
    if (!dialog || !dialogReady(dialog)) return;
    setDialogError(null);
    let lang: string | null = null;
    if (dialog.kind === "rename") {
      if (!begin()) return;
      try {
        lang = await shownLabelLang(dialog.iri);
      } catch (e) {
        // Without the label's language the rename could duplicate it: send nothing.
        setDialogError(errorMessage(e, t));
        return;
      } finally {
        end();
      }
    }
    // A refusal stays in the dialog, where the user is looking.
    const outcome = await apply(dialogOps(dialog, lang), setDialogError);
    if (outcome !== "failed") setDialog(null);
  }

  if (loadError) {
    return (
      <Alert
        type="error"
        header={t("Could not load the designer draft")}
        action={<Button onClick={() => void reload()}>{t("Retry")}</Button>}
      >
        {loadError}
      </Alert>
    );
  }

  const proposalLabel = proposal?.metadata?.label;
  const shortId = proposalId.slice(0, 8);
  // One pattern, editable or not: what the page is, then which proposal.
  const heading = (readOnlyView: boolean) =>
    typeof proposalLabel === "string"
      ? t(
          readOnlyView
            ? "Ontology designer (read-only): {label} ({id})"
            : "Ontology designer: {label} ({id})",
          { label: proposalLabel, id: shortId },
        )
      : t(
          readOnlyView
            ? "Ontology designer (read-only): Proposal {id}"
            : "Ontology designer: Proposal {id}",
          { id: shortId },
        );
  const notices: FlashbarProps.MessageDefinition[] = acceptFlow
    ? [
        {
          id: acceptFlow.id,
          ...acceptFlashType(acceptFlow.deploy),
          content: (
            <AcceptFlashContent flow={acceptFlow} namespace={namespace} />
          ),
          dismissible: true,
          dismissLabel: t("Dismiss"),
          onDismiss: () => {
            followedAccept.current = null;
            setAcceptFlow(null);
          },
        },
      ]
    : flash;
  const flashbar = notices.length > 0 && <Flashbar items={notices} />;

  if (notOpen) {
    const canOpen = !!proposal && OPENABLE_STATUSES.includes(proposal.status);
    return (
      <SpaceBetween size="m">
        {flashbar}
        <Container header={<Header variant="h1">{heading(false)}</Header>}>
          <SpaceBetween size="m">
            <Box>
              {t("This proposal is not open in the Ontology designer.")}
            </Box>
            {proposal && !canOpen && (
              <Box color="text-body-secondary">
                {t(
                  "It is {status}. Only a pending or updated proposal, or one whose accept failed, opens in the Ontology designer.",
                  { status: proposalStatusText(proposal.status, t) },
                )}
              </Box>
            )}
            <Button
              variant="primary"
              loading={busy}
              disabled={!canOpen || !canChange}
              disabledReason={canOpen ? denied : undefined}
              onClick={() => void open()}
            >
              {t("Open in Ontology designer")}
            </Button>
          </SpaceBetween>
        </Container>
      </SpaceBetween>
    );
  }

  if (!draft || !graph) return <Spinner size="large" />;

  // An accepted or cancelled proposal's draft: the page is a review view,
  // without the controls that only edit.
  const readOnly = !draft.editable;
  // Nothing here can change the draft, also for a role that only reads.
  const inspectOnly = readOnly || !canChange;
  const publishedVersion =
    draft.status === "accepted" &&
    typeof proposal?.published_version === "number"
      ? proposal.published_version
      : null;
  // Nothing is left to validate on a read-only draft: as on the proposal
  // page, an accepted one names the version it published.
  const closedReason = !readOnly
    ? undefined
    : publishedVersion !== null
      ? t("This proposal was accepted as v{version}.", {
          version: publishedVersion,
        })
      : draft.status === "accepted"
        ? t("This proposal was accepted.")
        : t("This proposal is {status}; its draft is read-only.", {
            status: proposalStatusText(draft.status, t),
          });
  const editable = draft.editable && !busy && !accepting && canChange;
  const rebaseNeeded =
    draft.editable && (draft.rebaseRequired || rebaseOffer !== null);
  const versions = rebaseOffer ?? draft;
  const multi = selected.length > 1;
  const selectedNodes = graph.nodes.filter((n) => selected.includes(n.iri));
  const selectionEditable =
    editable &&
    selectedNodes.length > 0 &&
    selectedNodes.every((n) => n.editable);
  const termShown = shown !== null && shown.iri === wanted ? shown : null;
  const classes = draft.counts.classes;
  // What a message is about: the selected terms, by the labels on screen.
  const selectionLabels = selected.map((iri) => ({
    iri,
    label:
      graph.nodes.find((n) => n.iri === iri)?.label ??
      (shown?.iri === iri && shown.term ? shown.term.label : iriTail(iri)),
  }));

  /** Selects a tab, and shows the side panel if it is hidden. */
  function showTab(id: string) {
    setTab(id);
    setPanelVisible(true);
  }

  /** Show a term (from a finding or a result cell) in the Inspector. */
  function openTerm(iri: string) {
    setSelected([iri]);
    showTab("inspector");
  }

  /** Prefill the chat with a message for the assistant and show it. */
  function ask(text: string) {
    setChatPrefill(text);
    showTab("chat");
  }

  function openQuery(q: ConsoleQuery) {
    setQueryPrefill(q);
    showTab("query");
  }

  const display = panelDisplay(panelVisible, narrow);
  // The graph frames itself again when the room around it changes.
  const frameKey = `${fullScreen ? "full-screen" : "page"} ${display}`;
  // Why Undo or Redo is off. A disabled icon button with a reason keeps its
  // name and its focus, and shows the reason as its tooltip. A read-only
  // draft has neither.
  const writesOff = !canChange
    ? denied
    : accepting
      ? t("This proposal is being accepted.")
      : busy
        ? t("Working…")
        : undefined;
  const undoOff =
    writesOff ?? (draft.canUndo ? undefined : t("Nothing to undo."));
  const redoOff =
    writesOff ?? (draft.canRedo ? undefined : t("Nothing to redo."));
  const editGroup: ButtonGroupProps.ItemOrGroup = {
    type: "group",
    text: t("Edit"),
    items: [
      {
        type: "icon-button",
        id: "undo",
        iconName: "undo",
        text: t("Undo"),
        disabled: undoOff !== undefined,
        disabledReason: undoOff,
      },
      {
        type: "icon-button",
        id: "redo",
        iconName: "redo",
        text: t("Redo"),
        disabled: redoOff !== undefined,
        disabledReason: redoOff,
      },
    ],
  };
  const toolbar: ButtonGroupProps.ItemOrGroup[] = [
    ...(readOnly ? [] : [editGroup]),
    {
      type: "group",
      text: t("View"),
      items: [
        {
          type: "icon-button",
          id: "full-screen",
          iconName: fullScreen ? "exit-full-screen" : "full-screen",
          text: fullScreen ? t("Exit full screen") : t("Full screen"),
        },
        // Named, as Full screen is, for what it does next.
        {
          type: "icon-button",
          id: "side-panel",
          iconName: panelVisible ? "view-full" : "view-vertical",
          text: panelVisible ? t("Hide side panel") : t("Show side panel"),
        },
      ],
    },
  ];

  function onToolbar(id: string) {
    switch (id) {
      case "undo":
        void write((rev) =>
          undoStudioChange(apiClient, namespace, proposalId, rev),
        );
        break;
      case "redo":
        void write((rev) =>
          redoStudioChange(apiClient, namespace, proposalId, rev),
        );
        break;
      case "full-screen":
        setFullScreen(!fullScreen);
        break;
      case "side-panel":
        setPanelVisible(!panelVisible);
        break;
    }
  }

  const inspector = multi ? (
    <Container
      header={
        <Header variant="h2">
          {t("{count} classes selected", { count: selected.length })}
        </Header>
      }
    >
      {!readOnly && (
        <SpaceBetween size="s">
          <Button
            disabled={!selectionEditable}
            onClick={() =>
              openDialog({
                kind: "delete",
                iris: selectedNodes.map((n) => n.iri),
                label: t("{count} classes", { count: selectedNodes.length }),
                cascade: "detach",
              })
            }
          >
            {t("Delete selected")}
          </Button>
          {selectedNodes.length === 2 && (
            <Button
              disabled={!selectionEditable}
              onClick={() =>
                openDialog({
                  kind: "merge",
                  iris: [selectedNodes[0].iri, selectedNodes[1].iri],
                  labels: [selectedNodes[0].label, selectedNodes[1].label],
                  target: selectedNodes[1].iri,
                })
              }
            >
              {t("Merge…")}
            </Button>
          )}
        </SpaceBetween>
      )}
    </Container>
  ) : termShown?.error ? (
    <Alert type="error" header={t("Could not load the term")}>
      {termShown.error}
    </Alert>
  ) : (
    <Inspector
      term={termShown?.term ?? null}
      // Only while another term is on its way: a refetch of the shown one
      // keeps the forms, and what was typed in them, on screen.
      loading={wanted !== null && termShown === null}
      editable={
        draft.editable && !accepting && canChange && !!termShown?.term?.editable
      }
      // On a read-only draft no role can edit: the Inspector offers no edit
      // at all, rather than the role's reason on each one.
      deniedReason={readOnly ? undefined : denied}
      readOnly={inspectOnly}
      busy={busy}
      // A dialog in the Inspector passes onError to show a refusal itself.
      onApply={(ops, onError) => apply(ops, onError)}
      search={search}
      onOpenTerm={(iri) => setSelected([iri])}
      onAction={onAction}
      pageDialogOpen={dialog !== null}
    />
  );

  return (
    <div
      className={
        fullScreen ? "coa-studio coa-studio-full-screen" : "coa-studio"
      }
    >
      <Header
        variant="h1"
        info={
          <Link
            variant="info"
            ariaLabel={t("Info about the Ontology designer")}
            onFollow={() => openHelp("designer")}
          >
            {t("Info")}
          </Link>
        }
        description={t(
          classes === 1
            ? "{revision}, {count} class"
            : "{revision}, {count} classes",
          { revision: revisionLine(draft, t), count: classes },
        )}
        actions={
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <ButtonGroup
              variant="icon"
              ariaLabel={t("Designer actions")}
              items={toolbar}
              onItemClick={({ detail }) => onToolbar(detail.id)}
            />
            <Button
              onClick={() => navigate(proposalHref(namespace, proposalId))}
            >
              {t("Back to proposal")}
            </Button>
            {!readOnly && (
              <Button
                variant="primary"
                disabled={!editable || rebaseNeeded}
                disabledReason={
                  denied ??
                  (rebaseNeeded
                    ? t(
                        "A newer version was published. Update to the latest version first.",
                      )
                    : undefined)
                }
                loading={accepting}
                onClick={() => setAcceptOpen(true)}
              >
                {t("Accept")}
              </Button>
            )}
          </SpaceBetween>
        }
      >
        {heading(readOnly)}
      </Header>
      {flashbar}
      {publishedVersion !== null ? (
        <Alert
          type="info"
          action={
            <Button
              href={versionHref(namespace, publishedVersion)}
              onFollow={(e) => {
                e.preventDefault();
                navigate(versionHref(namespace, publishedVersion));
              }}
            >
              {t("View v{version}", { version: publishedVersion })}
            </Button>
          }
        >
          {t(
            "This proposal was accepted as v{version}. The draft can't be changed.",
            { version: publishedVersion },
          )}
        </Alert>
      ) : (
        readOnly && (
          <Alert type="info">
            {t("This proposal is {status}; its draft is read-only.", {
              status: proposalStatusText(draft.status, t),
            })}
          </Alert>
        )
      )}
      {draft.editable && !canChange && (
        <Alert type="info">
          {t(
            "Your role on this namespace can read and query this draft, but not change it.",
          )}
        </Alert>
      )}
      {/* Only while the draft starts from Latest: otherwise the notice below
          says to update it first. */}
      {draft.editable &&
        !rebaseNeeded &&
        draft.headVersion !== null &&
        activeVersion !== null &&
        activeVersion < draft.headVersion && (
          <Alert type="warning">
            {t(
              "This draft starts from Latest (v{latest}). Active is v{active}.",
              { latest: draft.headVersion, active: activeVersion },
            )}
          </Alert>
        )}
      {rebaseNeeded && (
        <Alert
          type="warning"
          header={t("A newer version was published")}
          action={
            <Button
              loading={busy}
              disabled={accepting || !canChange}
              disabledReason={denied}
              onClick={() => void rebase()}
            >
              {t("Update to the latest version")}
            </Button>
          }
        >
          {versions.headVersion === null
            ? t(
                "This draft no longer starts from Latest. Update the draft to keep your changes. Accept is off until you update.",
              )
            : t(
                "v{version} was published after this draft started. Update the draft to v{version} to keep your changes on top of it. Accept is off until you update.",
                { version: versions.headVersion },
              )}
        </Alert>
      )}
      <div
        ref={workspaceRef}
        className="coa-studio-workspace"
        style={workspaceMin === null ? undefined : { minHeight: workspaceMin }}
      >
        <PanelLayout
          panelPosition="side-end"
          resizable
          display={display}
          defaultPanelSize={panelSize}
          minPanelSize={MIN_PANEL_SIZE}
          maxPanelSize={maxPanelSize(layoutWidth)}
          onPanelResize={({ detail }) => onPanelResize(detail.panelSize)}
          onLayoutChange={({ detail }) => setLayoutWidth(detail.totalSize)}
          i18nStrings={{ resizeHandleAriaLabel: t("Resize the side panel") }}
          mainContent={
            <Container fitHeight>
              <StudioGraph
                graph={graph}
                selected={selected}
                editable={editable}
                readOnly={readOnly}
                onSelectionChange={changeSelection}
                onFocus={(iri) => {
                  hidePreview();
                  void reload(iri);
                }}
                onAction={onAction}
                search={search}
                preview={preview?.graph ?? null}
                onHidePreview={hidePreview}
                frameKey={frameKey}
                defaultFocus={defaultFocus}
              />
            </Container>
          }
          panelContent={
            <Tabs
              fitHeight
              activeTabId={tab}
              onChange={({ detail }) => setTab(detail.activeTabId)}
              // Every tab that holds typed text, results or a running job stays
              // mounted once opened ("lazy"), so a visit to another tab (also one
              // the page makes itself, such as Ask the assistant) loses none of it.
              tabs={[
                {
                  id: "inspector",
                  label: t("Inspector"),
                  contentRenderStrategy: "lazy",
                  // The tab says what it is for above whatever it shows: one
                  // term, several classes, or why a term could not be read.
                  content: (
                    <SpaceBetween size="m">
                      <Box color="text-body-secondary">
                        {inspectOnly
                          ? t(
                              "Inspect the class selected in the graph, its attributes and its relationships.",
                            )
                          : t(
                              "Edit the class selected in the graph, its attributes and its relationships. Mappings are read-only here.",
                            )}
                      </Box>
                      {inspector}
                    </SpaceBetween>
                  ),
                },
                {
                  id: "chat",
                  label: t("Chat"),
                  contentRenderStrategy: "lazy",
                  content: (
                    <ChatPanel
                      apiClient={apiClient}
                      namespace={namespace}
                      proposalId={proposalId}
                      editable={draft.editable && !accepting && canChange}
                      readOnly={readOnly}
                      deniedReason={denied}
                      busy={busy}
                      revision={draft.revision}
                      selection={selectionLabels}
                      previewId={preview?.changeSetId ?? null}
                      onPreview={previewChangeSet}
                      onHidePreview={hidePreview}
                      onApply={applyChangeSet}
                      prefill={chatPrefill}
                      onPrefillTaken={takeChatPrefill}
                      onOpenQuery={openQuery}
                      shownChangeSet={shownChangeSet}
                      onChangeSetShown={takeShownChangeSet}
                      active={tab === "chat" && panelVisible}
                    />
                  ),
                },
                {
                  id: "checks",
                  label: t("Checks"),
                  contentRenderStrategy: "lazy",
                  content: (
                    <ChecksPanel
                      apiClient={apiClient}
                      namespace={namespace}
                      proposalId={proposalId}
                      revision={draft.revision}
                      editable={draft.editable && !accepting && canChange}
                      readOnly={readOnly}
                      closedReason={closedReason}
                      deniedReason={denied}
                      onOpenTerm={openTerm}
                      onAsk={ask}
                    />
                  ),
                },
                {
                  id: "query",
                  label: t("Query"),
                  contentRenderStrategy: "lazy",
                  content: (
                    <QueryConsole
                      apiClient={apiClient}
                      namespace={namespace}
                      proposalId={proposalId}
                      editable={draft.editable && !accepting && canChange}
                      readOnly={readOnly}
                      deniedReason={denied}
                      // The engine refuses a draft query from the moment the
                      // accept starts, while the draft read before it still
                      // says editable.
                      draftClosedReason={
                        !draft.editable
                          ? t(
                              "This proposal is {status}, so its draft can no longer be queried.",
                              { status: proposalStatusText(draft.status, t) },
                            )
                          : accepting
                            ? t(
                                "This proposal is being accepted, so its draft cannot be queried.",
                              )
                            : undefined
                      }
                      activeVersion={activeVersion}
                      prefill={queryPrefill}
                      onPrefillTaken={takeQueryPrefill}
                      onOpenTerm={openTerm}
                      onAsk={ask}
                      onTargetsHelp={() => openHelp("queryTargets")}
                    />
                  ),
                },
                {
                  id: "questions",
                  label: t("Questions"),
                  contentRenderStrategy: "lazy",
                  content: (
                    <QuestionsPanel
                      apiClient={apiClient}
                      namespace={namespace}
                      proposalId={proposalId}
                      editable={draft.editable && !accepting && canChange}
                      readOnly={readOnly}
                      deniedReason={denied}
                      onChecking={() => showTab("chat")}
                      onOpenQuery={(query) =>
                        openQuery({
                          language: "sparql",
                          target: "draft",
                          query,
                        })
                      }
                      // The draft holds no data rows: the database does.
                      onRunOnDatabase={(query) =>
                        openQuery({
                          language: "sparql",
                          target: "vkg",
                          query,
                          run: true,
                        })
                      }
                      onViewChangeSet={(changeSetId) => {
                        setShownChangeSet(changeSetId);
                        showTab("chat");
                      }}
                      active={tab === "questions" && panelVisible}
                    />
                  ),
                },
                {
                  id: "history",
                  label: t("History"),
                  contentRenderStrategy: "lazy",
                  content: (
                    <HistoryPanel
                      history={history}
                      loading={historyLoading}
                      error={historyError}
                      onRefresh={() => void loadHistory()}
                      onLoadOlder={() => void loadOlderHistory()}
                      readOnly={readOnly}
                    />
                  ),
                },
              ]}
            />
          }
        />
      </div>

      <Modal
        visible={dialog !== null}
        onDismiss={() => setDialog(null)}
        header={dialogHeader(dialog, t)}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setDialog(null)}>
                {t("Cancel")}
              </Button>
              <Button
                variant="primary"
                loading={busy}
                disabled={!dialog || !dialogReady(dialog) || !draft.editable}
                disabledReason={
                  dialog?.kind === "addRelationship" && dialog.target === null
                    ? t("Pick a target class first.")
                    : undefined
                }
                onClick={() => void confirmDialog()}
              >
                {dialog?.kind === "delete"
                  ? t("Delete")
                  : dialog?.kind === "merge"
                    ? t("Merge")
                    : t("Save")}
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="s">
          {dialogError && <Alert type="error">{dialogError}</Alert>}
          {dialog && "text" in dialog && (
            <FormField
              label={
                dialog.kind === "addRelationship"
                  ? t("Relationship label")
                  : t("Label")
              }
            >
              <Input
                value={dialog.text}
                onChange={({ detail }) =>
                  setDialog({ ...dialog, text: detail.value })
                }
              />
            </FormField>
          )}
          {dialog?.kind === "addRelationship" && (
            <FormField label={t("Target class")}>
              <TermPicker
                ariaLabel={t("Target class")}
                kind="class"
                search={search}
                // Typed text is not a class: Save waits for a picked suggestion.
                onTextChange={() => setTarget(null)}
                onPick={setTarget}
              />
            </FormField>
          )}
          {dialog?.kind === "delete" && (
            <FormField label={t("Properties that use the class")}>
              <RadioGroup
                value={dialog.cascade}
                onChange={({ detail }) =>
                  setDialog({
                    ...dialog,
                    cascade: detail.value === "delete" ? "delete" : "detach",
                  })
                }
                items={[
                  {
                    value: "detach",
                    label: t("Keep them"),
                    description: t(
                      "Remove the class from their domain or range. Their table mappings are removed with the class.",
                    ),
                  },
                  {
                    value: "delete",
                    label: t("Delete them"),
                    description: t("Delete them and their mappings too."),
                  },
                ]}
              />
            </FormField>
          )}
          {dialog?.kind === "merge" && (
            <FormField
              label={t("Keep")}
              description={t(
                "The other class's references move to it and its labels become alternative labels.",
              )}
            >
              <Select
                selectedOption={{
                  value: dialog.target,
                  label: dialog.labels[dialog.iris.indexOf(dialog.target)],
                }}
                options={dialog.iris.map((iri, i) => ({
                  value: iri,
                  label: dialog.labels[i],
                }))}
                onChange={({ detail }) =>
                  setDialog({
                    ...dialog,
                    target: detail.selectedOption.value ?? dialog.target,
                  })
                }
              />
            </FormField>
          )}
        </SpaceBetween>
      </Modal>

      <Modal
        visible={failures !== null}
        onDismiss={() => setFailures(null)}
        header={t("Some changes do not apply to the newest version")}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setFailures(null)}>
                {t("Cancel")}
              </Button>
              <Button
                variant="primary"
                loading={busy}
                disabled={skips.length === 0}
                onClick={() => void rebase(skips)}
              >
                {t("Update without the checked changes")}
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="s">
          {(failures ?? []).map((f) => (
            <Checkbox
              key={f.opId}
              checked={skips.includes(f.opId)}
              onChange={({ detail }) =>
                setSkips((s) =>
                  detail.checked
                    ? [...s, f.opId]
                    : s.filter((x) => x !== f.opId),
                )
              }
            >
              {f.op.op} ({f.opId}): {f.error}
            </Checkbox>
          ))}
        </SpaceBetween>
      </Modal>

      {!readOnly && (
        <AcceptDialog
          visible={acceptOpen}
          apiClient={apiClient}
          namespace={namespace}
          proposalId={proposalId}
          revision={draft.revision}
          accepting={accepting}
          onDismiss={() => setAcceptOpen(false)}
          onAccept={(deploy) => void accept(deploy)}
          onPreview={onPreview}
        />
      )}
    </div>
  );
}
