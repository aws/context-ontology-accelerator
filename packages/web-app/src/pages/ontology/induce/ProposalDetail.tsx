// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MutableRefObject,
  type ReactNode,
} from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useCanManageOntology } from "@api-hooks/use-can-manage-ontology";
import { useNamespace } from "@api-hooks/use-namespace";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ButtonDropdown, {
  type ButtonDropdownProps,
} from "@cloudscape-design/components/button-dropdown";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import LiveRegion from "@cloudscape-design/components/live-region";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";

import {
  acceptProposal,
  cancelProposal,
  getProposal,
  fetchTurtleFromUrl,
  fetchJsonFromUrl,
  getProposalUploadUrls,
  putToPresignedUrl,
  getProposalValidationJob,
  listOntologyVersions,
  repairProposalDatatypes,
  updateProposal,
  validateProposal,
  type DatatypeOffender,
  type Proposal,
  type ProposalValidationFinding,
  type ProposalValidationJob,
} from "../../../services/ontology-engine";
import {
  isDraftConflict,
  isRebaseRequired,
  openStudioDraft,
  type StudioAcceptPreview,
} from "../../../services/studio";
import { ApiError, useApiClient } from "@components/ApiClientProvider";
import {
  INFO_ICON,
  useToolsPanel,
  type DrawerDefinition,
} from "@components/ToolsPanelProvider";
import {
  OntologyGraphFlow,
  type GraphAttribute,
  type GraphEdgeData,
  type GraphEdgeKind,
  type GraphNodeData,
} from "@components/graph/OntologyGraphFlow";
import { turtleToGraph } from "@components/graph/turtleToGraph";
import { ClassDetailCard } from "@components/ontology/ClassDetailCard";
import { useCurrentNamespace } from "@components/NamespaceProvider";
import {
  isAcceptTerminalFailure,
  isProposalAcceptInProgress,
  proposalStatusIndicator,
  validationStartFailure,
} from "./helpers";
import {
  parseConceptMatches,
  parseConceptMatchesEnvelope,
  type ConceptMatch,
} from "./grounding";
import { TurtleHighlight } from "@components/TurtleHighlight";
import { parseTurtleEntities, type TurtleEntity } from "./turtle";
import { ProposalEntitiesPanel } from "./ProposalEntitiesPanel";
import { ProposalHelpPanel } from "./ProposalHelpPanel";
import {
  formatCloudscapeDate,
  formatCloudscapeTimestamp,
} from "@utils/timestamps";
import { isRecord } from "@utils/type-guards";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import {
  autoDeployHeldMessage,
  publishedHead,
} from "@pages/ontology/versions/versions-helpers";
import {
  AcceptDialog,
  DeployImmediatelyCheckbox,
} from "@pages/ontology/studio/AcceptDialog";
import {
  conflictMessage,
  errorMessage,
} from "@pages/ontology/studio/studio-helpers";
import {
  designerHref,
  versionHref,
  WithVersionLink,
  WithVersionsLink,
} from "@pages/ontology/ontology-links";

/** Whether a computed ontology exists to show constraints for. */
const _NO_ONTOLOGY_STATUSES = new Set(["inducing", "failed"]);

export function proposalHasComputedOntology(status: string): boolean {
  return !_NO_ONTOLOGY_STATUSES.has(status);
}

/** Whether the proposal disables every edit and accept control. */
const _READ_ONLY_STATUSES = new Set([
  "accepted",
  "rejected",
  "cancelled",
  "failed",
  "inducing",
]);

export function proposalIsReadOnly(status: string): boolean {
  return _READ_ONLY_STATUSES.has(status);
}

/** The statuses a designer draft can be opened from (the same rule as the designer page). */
const STUDIO_OPENABLE_STATUSES = ["pending", "updated", "accept_failed"];

/**
 * The tools drawer that holds the page's help, while the page is shown. Its id
 * ends in "-help", so the app-wide help is not offered beside it.
 */
const HELP_DRAWER_ID = "proposal-help";

/** The page's help, as the app's tools drawer takes it. */
function helpDrawer(
  t: AppTranslate,
  focusRequest: number,
  focusTarget: MutableRefObject<boolean>,
): DrawerDefinition {
  return {
    id: HELP_DRAWER_ID,
    content: (
      <ProposalHelpPanel
        focusRequest={focusRequest}
        focusTarget={focusTarget}
      />
    ),
    trigger: { iconSvg: INFO_ICON },
    ariaLabels: {
      drawerName: t("Proposal help"),
      // The toolbar shows its button as an icon alone: this is its only name.
      triggerButton: t("Proposal help"),
      closeButton: t("Close proposal help"),
    },
  };
}

/**
 * Read the steward's persisted SHACL-AF rules paste out of a fetched proposal.
 *
 * The paste is stored as a sibling key inside the ``constraint_config`` artifact
 * (hydrated server-side from S3), NOT as a ConstraintConfig field. Without this
 * the rules box renders EMPTY after a reload and on every accepted proposal
 * while the rules are still live in ``rules_shacl.ttl`` — which reads as "my
 * rules were lost". Returns "" when nothing was persisted.
 */
export function persistedRulesTurtle(metadata: unknown): string {
  return _persistedPaste(metadata, "custom_rules_turtle");
}

/**
 * Read the steward's persisted CONSTRAINTS shapes paste (sibling of the rules
 * paste, destined for constraints_shacl.ttl). Same rehydration requirement.
 */
export function persistedShapesTurtle(metadata: unknown): string {
  return _persistedPaste(metadata, "custom_turtle");
}

function _persistedPaste(metadata: unknown, key: string): string {
  const cfg = isRecord(metadata) ? metadata.constraint_config : undefined;
  const paste = isRecord(cfg) ? cfg[key] : undefined;
  return typeof paste === "string" ? paste : "";
}

/**
 * Origin-based node kind for graph color coding, derived from a
 * ``turtleToGraph`` node's ``data``. Grounding is read from the parsed
 * ``data.isGrounded`` flag.
 */
export function nodeKindFromData(
  data: Record<string, unknown>,
): GraphNodeData["kind"] {
  if (data.typeIri === "http://www.w3.org/2002/07/owl#ObjectProperty") {
    return "object-property";
  }
  if (data.isGrounded === true) {
    return "grounded";
  }
  return "class";
}

/**
 * Narrow the untyped ``data.attributes`` from turtleToGraph into GraphAttribute[]
 * without a type assertion. Silently drops anything malformed.
 */
export function toGraphAttributes(
  value: unknown,
): GraphAttribute[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const out: GraphAttribute[] = [];
  for (const item of value) {
    if (item && typeof item === "object" && "label" in item) {
      const label = item.label;
      if (typeof label !== "string") continue;
      const range =
        "range" in item && typeof item.range === "string"
          ? item.range
          : undefined;
      out.push({ label, range });
    }
  }
  return out;
}

export function edgeKindFromData(
  data: Record<string, unknown> | undefined,
): GraphEdgeKind {
  const kind = data?.kind;
  if (kind === "subClassOf" || kind === "suggestedSubClassOf") return kind;
  return "objectProperty";
}

/**
 * Turn a failed save into a message saying whether to retry or fix input: a 503
 * means the attempt was abandoned before any write (safe to repeat), a 409 or
 * 400 means the request was refused. The server's own sentence is always kept.
 */
export function describeSaveFailure(error: unknown, t: AppTranslate): string {
  if (error instanceof ApiError) {
    switch (error.status) {
      case 503:
        return t(
          "{message} Nothing was saved, so you can retry this save as-is.",
          { message: error.message },
        );
      case 409:
        return t(
          "The server refused this save: {message} Retrying unchanged will fail the same way.",
          { message: error.message },
        );
      case 400:
        return t("This save was rejected as malformed: {message}", {
          message: error.message,
        });
      // 401/403 messages are already written for the reader, and a 5xx other
      // than 503 carries no retry promise, so neither gets a prefix.
      default:
        return error.message;
    }
  }
  // Local guards (the mixed grounding/Turtle check) and presigned-PUT failures
  // throw ordinary Errors whose messages are already the whole story.
  return error instanceof Error
    ? error.message
    : t("Failed to save proposal changes");
}

const DATATYPE_FINDING_CODE = "MALFORMED_DATATYPE_TOKENS";

function localName(iri: string): string {
  const hash = iri.lastIndexOf("#");
  const slash = iri.lastIndexOf("/");
  return iri.slice(Math.max(hash, slash) + 1) || iri;
}

/** Narrow a finding's untyped `details.offenders` to DatatypeOffender[] via runtime guards. */
function isDatatypeOffender(item: unknown): item is DatatypeOffender {
  if (typeof item !== "object" || item === null) return false;
  return (
    "subject" in item &&
    typeof item.subject === "string" &&
    "predicate" in item &&
    typeof item.predicate === "string" &&
    "found" in item &&
    typeof item.found === "string" &&
    "canonical" in item &&
    typeof item.canonical === "string"
  );
}

export function extractOffenders(
  finding: ProposalValidationFinding | undefined,
): DatatypeOffender[] {
  const raw = finding?.details?.offenders;
  if (!Array.isArray(raw)) return [];
  return raw.filter(isDatatypeOffender);
}

/** Group offenders by (found → canonical) so the preview reads "N affected", not N near-identical rows. */
interface DatatypeFixGroup {
  found: string;
  canonical: string;
  reason: string;
  affected: number;
}

export function groupOffenders(
  offenders: ReadonlyArray<{ found: string; canonical: string }>,
): DatatypeFixGroup[] {
  const map = new Map<string, DatatypeFixGroup>();
  for (const o of offenders) {
    const key = `${o.found} ${o.canonical}`;
    const existing = map.get(key);
    if (existing) {
      existing.affected += 1;
    } else {
      // Non-standard capitalization vs SQL alias: if the found token differs
      // from its canonical only by case, it's a casing fix; otherwise it's an
      // alias/type substitution (e.g. xsd:varchar → xsd:string).
      const foundLocal = localName(o.found);
      const canonicalLocal = localName(o.canonical);
      const reason =
        foundLocal.toLowerCase() === canonicalLocal.toLowerCase()
          ? "non-standard capitalization"
          : "not a valid XSD datatype name";
      map.set(key, {
        found: o.found,
        canonical: o.canonical,
        reason,
        affected: 1,
      });
    }
  }
  return [...map.values()];
}

function DatatypeRepairModal({
  visible,
  offenders,
  repairing,
  onApply,
  onDismiss,
}: {
  visible: boolean;
  offenders: DatatypeOffender[];
  repairing: boolean;
  onApply: () => void;
  onDismiss: () => void;
}) {
  const { t } = useAppI18n();
  const groups = useMemo(() => groupOffenders(offenders), [offenders]);
  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={t(
        offenders.length === 1
          ? groups.length === 1
            ? "Repair {issues} datatype issue across {names} datatype name"
            : "Repair {issues} datatype issue across {names} datatype names"
          : groups.length === 1
            ? "Repair {issues} datatype issues across {names} datatype name"
            : "Repair {issues} datatype issues across {names} datatype names",
        { issues: offenders.length, names: groups.length },
      )}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss} disabled={repairing}>
              {t("Cancel")}
            </Button>
            <Button variant="primary" onClick={onApply} loading={repairing}>
              {t("Apply repair")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="s">
        <Box>
          {t(
            "These datatype names use non-standard spelling. Applying the repair rewrites them to the correct XSD datatype in your saved proposal. Your queries already work (the served copy is auto-corrected) — repairing keeps the saved ontology consistent with what gets served.",
          )}
        </Box>
        <Table
          variant="embedded"
          columnDefinitions={[
            {
              id: "change",
              header: t("Change"),
              cell: (g: DatatypeFixGroup) => (
                <span>
                  <code>{localName(g.found)}</code> →{" "}
                  <code>{localName(g.canonical)}</code>
                </span>
              ),
            },
            {
              id: "reason",
              header: t("Reason"),
              cell: (g: DatatypeFixGroup) =>
                g.reason === "non-standard capitalization"
                  ? t("non-standard capitalization")
                  : t("not a valid XSD datatype name"),
            },
            {
              id: "affected",
              header: t("Affected"),
              cell: (g: DatatypeFixGroup) =>
                t(
                  g.affected === 1 ? "{count} reference" : "{count} references",
                  { count: g.affected },
                ),
            },
          ]}
          items={groups}
        />
      </SpaceBetween>
    </Modal>
  );
}

function ValidationResults({
  job,
  onRepair,
  repairing,
  repairDisabledReason,
}: {
  job: ProposalValidationJob;
  onRepair?: (offenders: DatatypeOffender[]) => void;
  repairing?: boolean;
  repairDisabledReason?: string;
}) {
  const { t } = useAppI18n();
  // The headers are announced: Validate is chosen from the Actions menu, which
  // returns focus to its trigger, and this alert is the only progress shown.
  if (job.status === "pending" || job.status === "running") {
    return (
      <Alert
        type="info"
        header={
          <LiveRegion tagName="span">
            {t("Validation {status}…", {
              status: job.status,
            })}
          </LiveRegion>
        }
      >
        <SpaceBetween direction="horizontal" size="xs">
          <Spinner />
          <Box>
            {t(
              "Running HermiT reasoner + structural metrics + OoPS! (if enabled)",
            )}
          </Box>
        </SpaceBetween>
      </Alert>
    );
  }
  if (job.status === "failed") {
    return (
      <Alert
        type="error"
        header={
          <LiveRegion tagName="span">{t("Validation failed")}</LiveRegion>
        }
        dismissible
      >
        {job.error ?? t("Unknown error")}
      </Alert>
    );
  }
  const report = job.report;
  if (!report) return null;

  const errors = report.findings.filter((f) => f.severity === "error");
  const warnings = report.findings.filter((f) => f.severity === "warning");
  const infos = report.findings.filter((f) => f.severity === "info");

  return (
    <Alert
      type={report.passed ? "success" : "error"}
      header={
        <LiveRegion tagName="span">
          {report.passed
            ? t("Validation passed")
            : t(
                errors.length === 1
                  ? "Validation failed: {count} error"
                  : "Validation failed: {count} errors",
                { count: errors.length },
              )}
        </LiveRegion>
      }
    >
      <SpaceBetween size="s">
        <Box>
          <Badge color={report.passed ? "green" : "red"}>
            {t("{errors} error · {warnings} warning · {infos} info", {
              errors: errors.length,
              warnings: warnings.length,
              infos: infos.length,
            })}
          </Badge>
        </Box>
        {report.metrics && (
          <KeyValuePairs
            columns={4}
            items={[
              {
                label: t("Classes"),
                value: String(report.metrics.class_count ?? 0),
              },
              {
                label: t("Object props"),
                value: String(report.metrics.object_property_count ?? 0),
              },
              {
                label: t("Datatype props"),
                value: String(report.metrics.datatype_property_count ?? 0),
              },
              {
                label: t("Max depth"),
                value: String(report.metrics.max_depth ?? 0),
              },
            ]}
          />
        )}
        {/* Findings list: full list, height capped so many findings do not
            stretch the page. */}
        <div
          style={{
            maxHeight: 320,
            overflowY: "auto",
            paddingRight: 8,
            display: "flex",
            flexDirection: "column",
            gap: 6,
          }}
        >
          {[...errors, ...warnings, ...infos].map((f, i) => {
            const offenders =
              f.code === DATATYPE_FINDING_CODE ? extractOffenders(f) : [];
            const canRepair = offenders.length > 0 && !!onRepair;
            return (
              <Box key={`${f.code}-${i}`}>
                <Badge
                  color={
                    f.severity === "error"
                      ? "red"
                      : f.severity === "warning"
                        ? "severity-medium"
                        : "blue"
                  }
                >
                  {f.severity}
                </Badge>{" "}
                <strong>{f.code}</strong>: {f.message}
                {canRepair && (
                  <Box margin={{ top: "xxs" }}>
                    <Button
                      variant="normal"
                      iconName="edit"
                      loading={repairing}
                      disabled={!!repairDisabledReason}
                      onClick={() => onRepair?.(offenders)}
                    >
                      {t(
                        offenders.length === 1
                          ? "Repair {count} datatype issue"
                          : "Repair {count} datatype issues",
                        { count: offenders.length },
                      )}
                    </Button>
                    {repairDisabledReason && (
                      <Box
                        color="text-status-inactive"
                        fontSize="body-s"
                        display="inline-block"
                        margin={{ left: "xs" }}
                      >
                        {repairDisabledReason}
                      </Box>
                    )}
                  </Box>
                )}
              </Box>
            );
          })}
        </div>
      </SpaceBetween>
    </Alert>
  );
}

function CodeBlock({ children }: { children: ReactNode }) {
  return (
    <pre
      style={{
        whiteSpace: "pre-wrap",
        fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
        fontSize: 12,
        lineHeight: 1.5,
        background: "#f1f5f9",
        color: "#0f172a",
        padding: 12,
        borderRadius: 4,
        border: "1px solid #e2e8f0",
        overflow: "auto",
        maxHeight: 400,
      }}
    >
      {children}
    </pre>
  );
}

const POLL_INTERVAL_MS = 2000;
// The accept worker starts the auto-deploy after flipping the proposal to
// "accepted" (it parses the merged ontology and queries the graph first), so
// the outcome can take a while to be recorded. Stop waiting after this long.
const AUTO_DEPLOY_OUTCOME_WAIT_MS = 30 * 1000;

/**
 * What to tell the reviewer about the deployment their accept asked for ("" for
 * nothing). Its `{versions}` is shown as a link to the Versions tab.
 */
function deployNoteAfterAccept(
  t: AppTranslate,
  deployRequested: boolean,
  proposal: Pick<Proposal, "auto_deploy_id" | "auto_deploy_held">,
  waitingForOutcome: boolean,
  gaveUpWaiting: boolean,
): string {
  if (!deployRequested) return t("Deploy it from {versions}.");
  if (proposal.auto_deploy_id)
    return t("Deployment started. Follow it in {versions}.");
  // A held deploy is explained by the warning banner.
  if (proposal.auto_deploy_held) return "";
  if (gaveUpWaiting)
    return t("Deployment requested. Check {versions} for its status.");
  return waitingForOutcome ? t("Waiting for the deployment to start…") : "";
}

export function ProposalDetailPage() {
  const { t, locale } = useAppI18n();
  const { namespaceId, proposalId } = useParams<{
    namespaceId: string;
    proposalId: string;
  }>();
  const navigate = useNavigate();
  const apiClient = useApiClient();
  const { current: currentNamespace } = useCurrentNamespace();

  const { name: nsName } = useNamespace(namespaceId);
  useBreadcrumbTrail([
    { text: nsName, href: `/namespaces/${namespaceId}`, namespaceId },
    { text: t("Ontology") },
    {
      text: t("Induction"),
      href: `/namespaces/${namespaceId}/ontology`,
      namespaceId,
    },
    { text: proposalId ?? "" },
  ]);
  // A role that only reads (a platform viewer) is not offered what the API would refuse it.
  const canChange = useCanManageOntology(namespaceId);
  const denied = canChange
    ? undefined
    : t("Your role on this namespace does not allow this.");
  const { registerDrawer, unregisterDrawer, openDrawer } = useToolsPanel();
  // Whether an Info link asked for the focus, until the help moved it to its
  // heading.
  const helpFocus = useRef(false);
  const helpRequests = useRef(0);
  // The page's help is in the tools drawer while the page is shown.
  useEffect(() => {
    registerDrawer(helpDrawer(t, helpRequests.current, helpFocus));
    return () => unregisterDrawer(HELP_DRAWER_ID);
  }, [registerDrawer, unregisterDrawer, t]);
  // Registered again with a new request, so that help already open moves
  // focus to its heading too.
  function openHelp() {
    helpFocus.current = true;
    helpRequests.current += 1;
    registerDrawer(helpDrawer(t, helpRequests.current, helpFocus));
    openDrawer(HELP_DRAWER_ID);
  }

  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Recoverable editing errors, kept off the page-level `error`, which replaces
  // the page with a retry screen.
  const [saveError, setSaveError] = useState<string | null>(null);
  const [editError, setEditError] = useState<string | null>(null);
  const [parseError, setParseError] = useState<string | null>(null);
  const [accepting, setAccepting] = useState(false);
  // The "Deploy immediately" choice confirmed last on this page: every accept
  // dialog starts from it.
  const [deployAfterAccept, setDeployAfterAccept] = useState(true);
  // doAccept can run from a stale closure (after the datatype check or
  // "Repair & accept"), so it reads the choice through this ref.
  const deployAfterAcceptRef = useRef(true);
  // The choice in this page's own accept dialogs (Accept proposal, and the
  // datatype issues dialog of a proposal not open in the designer). It becomes
  // the page's choice only when the dialog is confirmed.
  const [dialogDeploy, setDialogDeploy] = useState(true);
  // The Accept proposal dialog of a proposal not open in the designer.
  const [confirmingAccept, setConfirmingAccept] = useState(false);
  // What that dialog says an accept publishes: the next version's number and
  // Latest, the version it starts from. Null when the versions could not be
  // read, or when there is no Latest (the first version, or the first after the
  // ontology was deleted).
  const [lineage, setLineage] = useState<{
    next: number;
    latest: number;
  } | null>(null);
  const lineageRequest = useRef(0);
  // What this tab's accept asked for; null until it has accepted one.
  const [acceptedWithDeploy, setAcceptedWithDeploy] = useState<boolean | null>(
    null,
  );
  const [outcomeWaitExpired, setOutcomeWaitExpired] = useState(false);
  // Bumped by Refresh so the active-version lookup below re-runs.
  const [versionsRefresh, setVersionsRefresh] = useState(0);
  // The namespace's active ontology version, looked up to tell whether a held
  // auto-deploy is still pending. undefined = not looked up yet.
  const [activeVersion, setActiveVersion] = useState<number | null | undefined>(
    undefined,
  );
  const [cancelling, setCancelling] = useState(false);
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  // A refused cancel shows in its dialog, and the page stays as it is.
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [updating, setUpdating] = useState(false);
  const [validating, setValidating] = useState(false);
  const [validation, setValidation] = useState<ProposalValidationJob | null>(
    null,
  );
  // Set when a Validate request was refused with 429 (service busy): shown as
  // a retry prompt instead of a failed validation.
  const [validationBusy, setValidationBusy] = useState<string | null>(null);
  const [repairing, setRepairing] = useState(false);
  const [repairOffenders, setRepairOffenders] = useState<
    DatatypeOffender[] | null
  >(null);
  // Accept-time datatype guard: the (found→canonical) changes a dry-run repair
  // found when the user clicked Accept. null = no pending confirm; a non-empty
  // array opens the "you have unrepaired datatype issues" modal, which shows the
  // same grouped preview as the Repair flow so the user can investigate in place.
  const [acceptDatatypeWarning, setAcceptDatatypeWarning] = useState<Array<{
    found: string;
    canonical: string;
  }> | null>(null);
  const [checkingAccept, setCheckingAccept] = useState(false);
  const [openingStudio, setOpeningStudio] = useState(false);
  // The designer draft revision being reviewed in the accept dialog; null = closed.
  const [acceptRevision, setAcceptRevision] = useState<number | null>(null);
  // An accept or repair answered 409 RebaseRequired: a newer version was published
  // after the designer draft was built (the same advice comes from a failed accept).
  const [rebaseRequired, setRebaseRequired] = useState(false);
  // `version` is the version a successful accept published: `message` names
  // it with a `{version}` placeholder, shown as a link to its page.
  const [acceptResult, setAcceptResult] = useState<{
    ok: boolean;
    message: string;
    version?: number;
  } | null>(null);
  // This tab's accept was refused because another accept, from another tab
  // or another user, took the designer draft first.
  const [acceptedFirst, setAcceptedFirst] = useState(false);
  const [editedTurtle, setEditedTurtle] = useState<string | null>(null);
  const [editedR2rml, setEditedR2rml] = useState<string | null>(null);
  // Parsed grounding matches. They may arrive out-of-band via ``matches_url``
  // (a presigned S3 GET) to stay under the 6 MB response cap, so they are state
  // set in refresh(). Legacy proposals carry them inline.
  const [groundingMatches, setGroundingMatches] = useState<ConceptMatch[]>([]);
  const [dirty, setDirty] = useState(false);
  // Staged grounding overrides (not yet persisted): table identity → chosen
  // foundational URI, or ``null`` to keep the table novel. Sent on the next
  // explicit Save.
  const [pendingGroundingOverrides, setPendingGroundingOverrides] = useState<
    Record<string, string | null>
  >({});
  // Snapshot of the Turtle as loaded, so save can detect which artifact
  // actually changed. The read path omits inline ``ontology_turtle`` for
  // large proposals, so we cannot compare against ``proposal`` directly.
  const originalTurtleRef = useRef<string | null>(null);
  const originalR2rmlRef = useRef<string | null>(null);
  const [editingEntity, setEditingEntity] = useState<{
    entity: TurtleEntity;
    index: number;
  } | null>(null);
  const [editValue, setEditValue] = useState("");
  const [selectedClass, setSelectedClass] = useState<string | null>(null);
  const [r2rmlEditMode, setR2rmlEditMode] = useState(false);
  const [turtleEditMode, setTurtleEditMode] = useState(false);
  // Draft buffer for the full-Turtle editor: edits accumulate here and are only
  // committed into editedTurtle (+ marked dirty) on Apply — mirroring the
  // class/entity editors. The top-bar "Save changes" then persists.
  const [turtleDraft, setTurtleDraft] = useState<string | null>(null);

  /** Reloads the proposal; resolves it, or null when it could not be read. */
  const refresh = useCallback((): Promise<Proposal | null> => {
    if (!proposalId || !namespaceId) return Promise.resolve(null);
    setError(null);
    setSaveError(null);
    setLoading(true);
    return getProposal(apiClient, namespaceId, proposalId)
      .then(async (p) => {
        // Prefer inline content (present for normal-size proposals). Large
        // artifacts are omitted from the response to stay under the 6 MB limit,
        // so fall back to fetching each directly from its presigned S3 URL:
        //   - ontology / r2rml Turtle -> ontology_url / r2rml_url
        //   - grounding matches       -> matches_url (JSON envelope)
        const inlineMatches = p.metadata?.matches;
        const [ontologyTtl, r2rmlTtl, matches] = await Promise.all([
          p.ontology_turtle != null
            ? Promise.resolve(p.ontology_turtle)
            : p.ontology_url
              ? fetchTurtleFromUrl(p.ontology_url)
              : Promise.resolve(null),
          p.r2rml_turtle != null
            ? Promise.resolve(p.r2rml_turtle)
            : p.r2rml_url
              ? fetchTurtleFromUrl(p.r2rml_url)
              : Promise.resolve(null),
          inlineMatches !== undefined
            ? Promise.resolve(parseConceptMatches(inlineMatches))
            : p.matches_url
              ? fetchJsonFromUrl(p.matches_url)
                  .then(parseConceptMatchesEnvelope)
                  // Grounding matches are secondary review content. A transient
                  // matches fetch/parse failure must NOT reject the whole
                  // Promise.all and blank the page (discarding the ontology
                  // Turtle that loaded fine) — degrade to "no grounding shown".
                  // Retrying refresh re-presigns and recovers.
                  .catch((e: unknown) => {
                    console.warn("Failed to load grounding matches:", e);
                    const none: ConceptMatch[] = [];
                    return none;
                  })
              : Promise.resolve([]),
        ]);
        setProposal(p);
        setEditedTurtle(ontologyTtl);
        setEditedR2rml(r2rmlTtl);
        setGroundingMatches(matches);
        originalTurtleRef.current = ontologyTtl;
        originalR2rmlRef.current = r2rmlTtl;
        setDirty(false);
        setPendingGroundingOverrides({});
        setEditingEntity(null);
        return p;
      })
      .catch((e: Error) => {
        setError(e.message);
        return null;
      })
      .finally(() => setLoading(false));
  }, [apiClient, proposalId, namespaceId]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // Poll while an accept is in progress so a returning user sees the final status.
  useEffect(() => {
    if (!isProposalAcceptInProgress(proposal?.status ?? "")) return;
    if (!proposalId || !namespaceId) return;
    let cancelled = false;
    const id = window.setInterval(() => {
      getProposal(apiClient, namespaceId, proposalId)
        .then((p) => {
          // A read that outlives its effect (status moved on, or unmounted)
          // must not overwrite newer state.
          if (!cancelled) setProposal(p);
        })
        .catch(() => {
          /* Transient errors during polling are non-fatal. */
        });
    }, 3000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [apiClient, proposal?.status, proposalId, namespaceId]);

  const autoDeployHeld = proposal?.auto_deploy_held != null;
  const hasAutoDeployOutcome =
    autoDeployHeld || proposal?.auto_deploy_id != null;
  const publishedVersion = proposal?.published_version;
  const isAcceptedProposal = proposal?.status === "accepted";

  // The accept worker records the auto-deploy outcome (auto_deploy_id or
  // auto_deploy_held) some time after flipping the proposal to "accepted".
  // Follow up until it shows, for a bounded time. This also covers a page
  // loaded mid-accept, and skips the wait when the outcome is already there or
  // this tab accepted without asking for a deployment. (A proposal accepted
  // without a deployment in an earlier session looks the same on load, so it
  // gets one bounded follow-up too.)
  const awaitingAutoDeployOutcome =
    isAcceptedProposal &&
    publishedVersion != null &&
    !hasAutoDeployOutcome &&
    acceptedWithDeploy !== false;
  useEffect(() => {
    if (!awaitingAutoDeployOutcome || !proposalId || !namespaceId) return;
    let cancelled = false;
    let timer: number;
    const deadline = Date.now() + AUTO_DEPLOY_OUTCOME_WAIT_MS;
    const poll = async () => {
      try {
        const fresh = await getProposal(apiClient, namespaceId, proposalId);
        if (cancelled) return;
        if (fresh.auto_deploy_id != null || fresh.auto_deploy_held != null) {
          // Merge just the outcome this poll waits for; the accept flow's own
          // reads replace the proposal wholesale.
          setProposal((prev) =>
            prev
              ? {
                  ...prev,
                  auto_deploy_id: fresh.auto_deploy_id,
                  auto_deploy_held: fresh.auto_deploy_held,
                }
              : fresh,
          );
          return;
        }
      } catch {
        /* Transient: keep polling until the deadline. */
      }
      if (cancelled) return;
      if (Date.now() >= deadline) {
        setOutcomeWaitExpired(true);
        return;
      }
      timer = window.setTimeout(poll, POLL_INTERVAL_MS);
    };
    timer = window.setTimeout(poll, POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [apiClient, awaitingAutoDeployOutcome, proposalId, namespaceId]);

  // A held auto-deploy only needs attention while its version is not yet
  // covered by the active one (deploying it from the Versions tab clears the
  // banner), so look up the active version. Keyed on whether the hold is
  // present rather than on the proposal object, so polling doesn't refetch; the
  // hold can arrive after the status flips to "accepted", and a changed
  // published_version or a Refresh refetches.
  useEffect(() => {
    if (!isAcceptedProposal || !autoDeployHeld || !namespaceId) return;
    let cancelled = false;
    const lookUp = async () => {
      let active: number | null;
      try {
        const list = await listOntologyVersions(apiClient, namespaceId);
        active = list.activeVersion ?? null;
      } catch {
        // The lookup only dismisses a stale banner; if it fails, keep showing it.
        active = null;
      }
      if (!cancelled) setActiveVersion(active);
    };
    void lookUp();
    return () => {
      cancelled = true;
    };
  }, [
    apiClient,
    namespaceId,
    isAcceptedProposal,
    autoDeployHeld,
    publishedVersion,
    versionsRefresh,
  ]);

  // Parsing a multi-MB Turtle blocks the main thread for ~1-2s, so it runs in a
  // deferred effect (setTimeout 0) and the loading placeholder paints first;
  // ``parsing`` gates that placeholder.
  const [turtleParse, setTurtleParse] = useState<ReturnType<
    typeof parseTurtleEntities
  > | null>(null);
  const [graphData, setGraphData] = useState<ReturnType<
    typeof turtleToGraph
  > | null>(null);
  const [parsing, setParsing] = useState(false);

  useEffect(() => {
    if (editedTurtle == null) {
      setTurtleParse(null);
      setGraphData(null);
      setParsing(false);
      return;
    }
    setParsing(true);
    const handle = window.setTimeout(() => {
      try {
        setTurtleParse(parseTurtleEntities(editedTurtle));
        setGraphData(turtleToGraph(editedTurtle));
        setParseError(null);
      } catch (e) {
        // A malformed Turtle (common mid-edit) must not strand the spinner or
        // replace the page. Surface it inline via parseError and clear the
        // now-stale parse results; the editor stays intact.
        setParseError(
          e instanceof Error ? e.message : t("Failed to parse ontology Turtle"),
        );
        setTurtleParse(null);
        setGraphData(null);
      } finally {
        setParsing(false);
      }
    }, 0);
    return () => window.clearTimeout(handle);
  }, [editedTurtle, t]);

  const flowNodes: GraphNodeData[] = useMemo(() => {
    if (!graphData) return [];
    return graphData.nodes.map((n) => {
      const data = n.data;
      return {
        id: n.id,
        label:
          typeof data.prefLabel === "string"
            ? data.prefLabel
            : (n.id.split(/[#/]/).pop() ?? n.id),
        kind: nodeKindFromData(data),
        uri: n.id,
        attributes: toGraphAttributes(data.attributes),
      };
    });
    // ``graphData`` is derived from ``editedTurtle`` upstream, so it is the only
    // dependency (isGrounded already lives on each node's data).
  }, [graphData]);

  const flowEdges: GraphEdgeData[] = useMemo(() => {
    if (!graphData) return [];
    return graphData.edges.map((e) => ({
      id: e.id,
      source: e.source,
      target: e.target,
      label: e.label,
      kind: edgeKindFromData(e.data),
    }));
  }, [graphData]);

  // Large proposed ontologies (100+ classes) are unreadable and slow to lay
  // out, so we skip the graph entirely and point users at the table / Turtle.
  const MAX_GRAPH_CLASSES = 100;
  const classCount = flowNodes.filter(
    (n) => n.kind === "class" || n.kind === "grounded",
  ).length;

  function handleEditEntity(entity: TurtleEntity, index: number) {
    setEditingEntity({ entity, index });
    setEditValue(entity.body);
    setEditError(null);
  }

  function applyEdit() {
    if (!editingEntity || !editedTurtle) return;
    const newBody = editValue.trim();
    // Unchanged — nothing to apply; just close the editor.
    if (newBody === editingEntity.entity.body) {
      setEditingEntity(null);
      return;
    }
    const updated = editedTurtle.replace(editingEntity.entity.body, newBody);
    // String.replace is a silent no-op when the original body isn't found
    // verbatim (e.g. the Turtle changed since the entry was opened). Surface
    // that instead of dropping the edit and leaving the user to discover it
    // later, and keep the editor open so the in-progress value isn't lost.
    if (updated === editedTurtle) {
      setEditError(
        t(
          "Could not apply this edit: the entry's original text was not found in the Turtle (it may have changed since you opened it). Close and re-open the entry, then try again.",
        ),
      );
      return;
    }
    setEditError(null);
    setEditedTurtle(updated);
    setDirty(true);
    setEditingEntity(null);
  }

  const ontologyChanged =
    editedTurtle != null && editedTurtle !== originalTurtleRef.current;
  const r2rmlChanged =
    editedR2rml != null && editedR2rml !== originalR2rmlRef.current;
  const groundingChanged = Object.keys(pendingGroundingOverrides).length > 0;
  const hasMixedEdits = groundingChanged && (ontologyChanged || r2rmlChanged);

  function discardGroundingChanges() {
    setPendingGroundingOverrides({});
    setDirty(ontologyChanged || r2rmlChanged);
    setSaveError(null);
  }

  function discardTurtleChanges() {
    setEditedTurtle(originalTurtleRef.current);
    setEditedR2rml(originalR2rmlRef.current);
    setTurtleDraft(originalTurtleRef.current);
    setTurtleEditMode(false);
    setR2rmlEditMode(false);
    setEditingEntity(null);
    setEditError(null);
    setParseError(null);
    setDirty(groundingChanged);
    setSaveError(null);
  }

  async function saveChanges() {
    if (!proposalId || !namespaceId || !dirty) return;
    setSaveError(null);
    setUpdating(true);
    try {
      if (!ontologyChanged && !r2rmlChanged && !groundingChanged) {
        // The edits were taken back: nothing is left unsaved.
        setDirty(false);
        setUpdating(false);
        return;
      }
      if (groundingChanged && (ontologyChanged || r2rmlChanged)) {
        throw new Error(
          t("Grounding overrides and Turtle edits must be saved separately"),
        );
      }
      const fields: {
        ontology_uploaded?: boolean;
        r2rml_uploaded?: boolean;
        grounding_overrides?: Record<string, string>;
        novel_tables?: string[];
        upload_revision_id?: string;
      } = {};
      // Upload edited Turtle straight to S3 via presigned PUT, bypassing the
      // 6 MB API Gateway / Lambda request limit (mirror of the presigned-GET
      // read path), then commit with the *_uploaded flags rather than sending
      // the (potentially multi-MB) Turtle inline. Only fetch upload URLs when a
      // Turtle artifact actually changed.
      if (ontologyChanged || r2rmlChanged) {
        const urls = await getProposalUploadUrls(
          apiClient,
          namespaceId,
          proposalId,
        );
        fields.upload_revision_id = urls.revisionId;
        if (ontologyChanged && editedTurtle) {
          await putToPresignedUrl(urls.ontologyPutUrl, editedTurtle);
          fields.ontology_uploaded = true;
        }
        if (r2rmlChanged && editedR2rml) {
          await putToPresignedUrl(urls.r2rmlPutUrl, editedR2rml);
          fields.r2rml_uploaded = true;
        }
      }
      // Grounding overrides are small and are sent inline only when no Turtle
      // artifact changed; the server rejects mixed requests as a second guard.
      if (groundingChanged) {
        const groundingOverrides: Record<string, string> = {};
        const novelTables: string[] = [];
        for (const [table, uri] of Object.entries(pendingGroundingOverrides)) {
          if (uri === null) {
            novelTables.push(table);
          } else {
            groundingOverrides[table] = uri;
          }
        }
        if (Object.keys(groundingOverrides).length > 0) {
          fields.grounding_overrides = groundingOverrides;
        }
        if (novelTables.length > 0) {
          fields.novel_tables = novelTables;
        }
      }
      await updateProposal(apiClient, namespaceId, proposalId, fields);
      setDirty(false);
      setPendingGroundingOverrides({});
      refresh();
    } catch (error: unknown) {
      setSaveError(describeSaveFailure(error, t));
    } finally {
      setUpdating(false);
    }
  }

  // Stage a chosen grounding candidate for a stable match key. Memoized so the
  // ProposalEntitiesPanel effect that mounts the split panel doesn't re-run on
  // every render (which would reopen the panel each keystroke). Selections are
  // ignored while a save is in flight — saveChanges → refresh() clears the
  // staged map, so a mid-save selection would be lost.
  const stageGroundingCandidate = useCallback(
    (matchKey: string, uri: string) => {
      if (updating) return;
      setPendingGroundingOverrides((prev) => ({ ...prev, [matchKey]: uri }));
      setDirty(true);
      setSaveError(null);
    },
    [updating],
  );
  // Stage "keep novel" (serialized as novel_tables by saveChanges).
  const stageGroundingNovel = useCallback(
    (matchKey: string) => {
      if (updating) return;
      setPendingGroundingOverrides((prev) => ({ ...prev, [matchKey]: null }));
      setDirty(true);
      setSaveError(null);
    },
    [updating],
  );
  // Edits from the entities panel: one entity's Turtle, or the whole document.
  // Memoized for the same effect. As new functions on every render they re-ran
  // it on every render, and each run opened or closed the split panel, which
  // renders the app shell and this page again: an endless stream of updates
  // that held off every navigation away from the page.
  const updateEntityTurtle = useCallback(
    (entity: TurtleEntity, updatedBody: string) => {
      if (!editedTurtle) return;
      setEditedTurtle(editedTurtle.replace(entity.body, updatedBody));
      setDirty(true);
    },
    [editedTurtle],
  );
  const updateTurtle = useCallback((updatedTurtle: string) => {
    setEditedTurtle(updatedTurtle);
    setDirty(true);
  }, []);

  // The accept preview can know more than this page: a version published since, or a
  // change made elsewhere.
  const onAcceptPreview = useCallback(
    (preview: StudioAcceptPreview) => {
      setRebaseRequired(preview.rebaseRequired);
      if (preview.revision !== acceptRevision) {
        setAcceptRevision(preview.revision);
        void refresh();
      }
    },
    [acceptRevision, refresh],
  );

  async function requestAccept() {
    // Accept-time datatype guard: before accepting, cheaply check (dry-run, no
    // reasoner) whether the proposal still has malformed datatype tokens. If it
    // does, surface a confirm — the tokens will be stored as-is in the ontology
    // and downloads (only the served copy is auto-corrected). If clean, proceed.
    if (!proposalId || !namespaceId) return;
    setDialogDeploy(deployAfterAcceptRef.current);
    setCheckingAccept(true);
    // Read beside the check, for the dialog of a proposal not open in the designer.
    const lineageRead = proposal?.studio ? undefined : lookUpLineage();
    let issues: typeof acceptDatatypeWarning = null;
    try {
      const preview = await repairProposalDatatypes(
        apiClient,
        namespaceId,
        proposalId,
        {
          dryRun: true,
        },
      );
      if (preview.repaired_count > 0) issues = preview.changes;
    } catch {
      // A guard failure must never block accept: fall through to the confirmation.
    }
    // The Accept proposal dialog waits for the read, so that it names the versions
    // when it opens. The read never fails: without the versions it names none.
    if (!issues) await lineageRead;
    setCheckingAccept(false);
    if (issues) {
      setAcceptDatatypeWarning(issues);
      return; // wait for the user's choice in the confirm modal
    }
    if (proposal?.studio) await acceptOrReview();
    else setConfirmingAccept(true);
  }

  /**
   * The version the accept publishes and Latest, the one it starts from, also after
   * a rollback left an older version active. Best effort: without them the dialog
   * says only that the accept publishes the next version.
   */
  async function lookUpLineage() {
    if (!namespaceId) return;
    const request = ++lineageRequest.current;
    setLineage(null);
    try {
      const list = await listOntologyVersions(apiClient, namespaceId);
      if (request !== lineageRequest.current) return;
      const latest = publishedHead(list.versions, list.resetAfterVersion);
      // Numbered on from the newest version, whatever its status (the engine's
      // registry.reserve_next_version).
      const newest = Math.max(0, ...list.versions.map((v) => v.version));
      setLineage(latest !== null ? { next: newest + 1, latest } : null);
    } catch {
      // The dialog says only that the accept publishes the next version.
    }
  }

  /** Makes the choice confirmed in an accept dialog the one the next dialog starts from. */
  function commitDeployChoice(deploy: boolean) {
    deployAfterAcceptRef.current = deploy;
    setDeployAfterAccept(deploy);
  }

  /** Accept in the Accept proposal dialog. */
  function confirmAccept() {
    setConfirmingAccept(false);
    commitDeployChoice(dialogDeploy);
    void doAccept(undefined, dialogDeploy);
  }

  /** "Accept anyway" in the datatype issues dialog. */
  function acceptAnyway() {
    // A designer draft asks in its own accept dialog.
    if (!proposal?.studio) commitDeployChoice(dialogDeploy);
    void acceptOrReview();
  }

  /**
   * Accepts once the datatype check is settled and, for a proposal not open in the
   * designer, confirmed. A designer draft is first reviewed in the
   * accept dialog: what it removes and renames, and the metrics it breaks.
   * ``revision`` is the draft revision to review: the one on screen, or the one a repair
   * just wrote (this runs from a closure that predates it).
   */
  async function acceptOrReview(revision?: number) {
    if (!proposal?.studio) {
      await doAccept();
      return;
    }
    setAcceptDatatypeWarning(null);
    setAcceptRevision(revision ?? proposal.studio.revision);
  }

  async function repairThenAccept() {
    // "Repair & accept" path from the confirm modal: apply the repair, then accept.
    // The modal stays open, and ignores dismissal, until the repair ends: the
    // accept then closes it (or opens the designer's accept dialog), and a
    // failure closes it to show on the page.
    if (!proposalId || !namespaceId) return;
    if (!proposal?.studio) commitDeployChoice(dialogDeploy);
    setRebaseRequired(false);
    setRepairing(true);
    // The repair of a designer draft writes a new revision: that is the one to accept.
    let repairedRevision: number | undefined;
    try {
      const repaired = await repairDatatypes(namespaceId, proposalId);
      if (proposal?.studio) repairedRevision = repaired.revision;
      // Wait for the reload so a slow read can't land a stale row after accept.
      await refresh();
    } catch (e) {
      setAcceptDatatypeWarning(null);
      if (!(await handleStudioFailure(e))) {
        setAcceptResult({
          ok: false,
          message: t("Datatype repair failed: {error}", {
            error: (e as Error).message,
          }),
        });
      }
      return;
    } finally {
      setRepairing(false);
    }
    await acceptOrReview(repairedRevision);
  }

  /** Repairs the datatype tokens. A designer draft is repaired at the revision on screen. */
  function repairDatatypes(namespace: string, id: string) {
    return proposal?.studio
      ? repairProposalDatatypes(apiClient, namespace, id, {
          expectedRevision: proposal.studio.revision,
        })
      : repairProposalDatatypes(apiClient, namespace, id);
  }

  /**
   * The failures only a proposal open in the Ontology designer gets from accept and
   * datatype repair: a lost race reloads the draft, a stale page reloads too, and a
   * newer published version sends the user to the designer to rebase. Any other
   * 409 of a designer draft reloads it as well: another accept can have taken it
   * first. False for any other error.
   */
  async function handleStudioFailure(e: unknown): Promise<boolean> {
    if (isDraftConflict(e)) {
      await reloadAfterRefusal(conflictMessage(t));
      return true;
    }
    if (isRebaseRequired(e)) {
      setRebaseRequired(true);
      return true;
    }
    // Sent without a revision because this page did not know the draft was open.
    if (e instanceof ApiError && e.code === "ExpectedRevisionRequired") {
      // Shown when an accept found the proposal open in the designer although this page did not know.
      await reloadAfterRefusal(
        t(
          "This proposal is open in the Ontology designer. The page was reloaded; review the draft and accept again.",
        ),
      );
      return true;
    }
    // ProposalNotEditable, or the 409 of an accept already running.
    if (proposal?.studio && e instanceof ApiError && e.status === 409) {
      await reloadAfterRefusal(errorMessage(e, t));
      return true;
    }
    return false;
  }

  /**
   * Reloads the proposal after a refused accept or repair and says why, unless
   * another accept, from another tab or another user, took the draft first: the
   * page then says so and shows that accept, still running (its poll follows it
   * to the end) or accepted, with nothing to accept again.
   */
  async function reloadAfterRefusal(message: string) {
    const fresh = await refresh();
    if (
      fresh &&
      (fresh.status === "accepted" || isProposalAcceptInProgress(fresh.status))
    ) {
      setAcceptedFirst(true);
      return;
    }
    setAcceptResult({ ok: false, message });
  }

  async function doAccept(
    expectedRevision?: number,
    deploy = deployAfterAcceptRef.current,
  ) {
    // POST /accept returns 202 immediately; the worker runs ingestion
    // in the background. We poll the proposal until ``status`` leaves the
    // in-progress states (terminal: ``accepted``, or ``accept_failed`` with
    // ``accept_error`` naming the failed step; legacy: ``pending`` +
    // ``accept_error``). Time out after 5 minutes.
    // ``expectedRevision`` is the designer draft revision the user reviewed.
    if (!proposalId || !namespaceId) return;
    setAcceptDatatypeWarning(null);
    setAcceptResult(null);
    setAcceptedFirst(false);
    setRebaseRequired(false);
    setOutcomeWaitExpired(false);
    setAccepting(true);
    try {
      await acceptProposal(apiClient, namespaceId, proposalId, {
        deploy,
        ...(expectedRevision !== undefined ? { expectedRevision } : {}),
      });
      setAcceptedWithDeploy(deploy);
      const start = Date.now();
      const POLL_TIMEOUT_MS = 5 * 60 * 1000;
      while (Date.now() - start < POLL_TIMEOUT_MS) {
        await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
        const fresh = await getProposal(apiClient, namespaceId, proposalId);
        setProposal(fresh);
        if (fresh.status === "accepted") {
          // The deployment note is added at render, once the outcome is known.
          setAcceptResult({
            ok: true,
            message:
              fresh.published_version !== undefined
                ? t("Published as version {version}.")
                : t("Merged into ontology {id}", {
                    id: fresh.ontology_id,
                  }),
            version: fresh.published_version,
          });
          return;
        }
        // Terminal failure (``accept_failed``, or the legacy ``pending`` +
        // ``accept_error``) — stop polling and surface the reason. The proposal
        // stays re-acceptable, so the Accept button re-enables and the user can
        // retry once the cause is resolved. See isAcceptTerminalFailure.
        if (isAcceptTerminalFailure(fresh)) {
          setAcceptResult({
            ok: false,
            message:
              fresh.accept_error ??
              t(
                "Accept failed. Re-accept to retry once the cause is resolved.",
              ),
          });
          return;
        }
      }
      setAcceptResult({
        ok: false,
        message: t(
          "Accept is still in progress after 5 minutes. The ingest may complete in the background — refresh the page to recheck.",
        ),
      });
    } catch (e) {
      if (!(await handleStudioFailure(e))) {
        setAcceptResult({ ok: false, message: (e as Error).message });
      }
    } finally {
      setAccepting(false);
    }
  }

  const studioPath = designerHref(namespaceId ?? "", proposalId ?? "");

  async function openInStudio() {
    if (!proposalId || !namespaceId) return;
    if (proposal?.studio) {
      navigate(studioPath);
      return;
    }
    setOpeningStudio(true);
    try {
      await openStudioDraft(apiClient, namespaceId, proposalId);
      navigate(studioPath);
    } catch (e) {
      setError(errorMessage(e, t));
    } finally {
      setOpeningStudio(false);
    }
  }

  /** "Cancel proposal" in its confirmation dialog. */
  async function cancel() {
    if (!proposalId || !namespaceId) return;
    setCancelError(null);
    setCancelling(true);
    try {
      await cancelProposal(apiClient, namespaceId, proposalId);
      navigate(`/namespaces/${namespaceId}/ontology`);
    } catch (e) {
      setCancelError(errorMessage(e, t));
    } finally {
      setCancelling(false);
    }
  }

  /** Refresh: reloads the proposal, dropping unsaved edits, and the active version. */
  function refreshPage() {
    setVersionsRefresh((n) => n + 1);
    void refresh();
  }

  async function validate() {
    if (!proposalId || !namespaceId) return;
    // Shown until the job exists: the validation alert is the progress.
    setValidation({
      job_id: "",
      proposal_id: proposalId,
      status: "pending",
      created_at: new Date().toISOString(),
    });
    setValidationBusy(null);
    setValidating(true);
    let started = false;
    try {
      const initial = await validateProposal(
        apiClient,
        namespaceId,
        proposalId,
        {
          tiers: ["tier1_blocking", "tier2_scoring", "tier3_review"],
        },
      );
      started = true;
      setValidation(initial);

      const start = Date.now();
      while (Date.now() - start < 90_000) {
        await new Promise((r) => setTimeout(r, 2000));
        const job = await getProposalValidationJob(
          apiClient,
          namespaceId,
          proposalId,
          initial.job_id,
        );
        setValidation(job);
        if (job.status === "completed" || job.status === "failed") return;
      }
    } catch (e) {
      // Only a refused start is "not started"; a 429 while polling a running
      // job keeps the normal error handling.
      const failure = validationStartFailure(e, started, t);
      if (failure.busy !== null) {
        // The placeholder above stood for a job that never started.
        setValidation(null);
        setValidationBusy(failure.busy);
        return;
      }
      setValidation({
        job_id: "",
        proposal_id: proposalId,
        status: "failed",
        created_at: new Date().toISOString(),
        error: failure.error,
      });
    } finally {
      setValidating(false);
    }
  }

  async function applyDatatypeRepair() {
    if (!proposalId || !namespaceId) return;
    setRepairing(true);
    try {
      await repairDatatypes(namespaceId, proposalId);
      setRepairOffenders(null);
      // Reload the (now-repaired) proposal and re-run validation so the
      // MALFORMED_DATATYPE_TOKENS finding clears.
      refresh();
      await validate();
    } catch (e) {
      // Another change landed in the draft first: show it as it is now.
      if (isDraftConflict(e)) refresh();
      setValidation({
        job_id: "",
        proposal_id: proposalId,
        status: "failed",
        created_at: new Date().toISOString(),
        error: t("Datatype repair failed: {error}", {
          error: (e as Error).message,
        }),
      });
    } finally {
      setRepairing(false);
    }
  }

  if (loading && !proposal)
    return (
      <Box padding="l" textAlign="center">
        <Spinner size="big" />
      </Box>
    );
  if (error)
    return (
      <Alert
        type="error"
        header={t("Could not load proposal")}
        action={<Button onClick={refresh}>{t("Retry")}</Button>}
      >
        {error}
      </Alert>
    );
  if (!proposal) return null;

  const md = (proposal.metadata ?? {}) as Record<string, unknown>;
  const datasourceIds = Array.isArray(md.datasource_ids)
    ? md.datasource_ids.filter((id): id is string => typeof id === "string")
    : [];
  // Gates every edit + accept control on this page. See proposalIsReadOnly.
  const isReadOnly = proposalIsReadOnly(proposal.status);
  // The Ontology designer owns the draft once opened: the Turtle, entity and
  // grounding editors below go read-only (the engine refuses /update with 409).
  const studioOpen = !!proposal.studio;
  const editLocked = isReadOnly || studioOpen || !canChange;
  // In review: a draft can be opened, and an open one edited.
  const inReview = STUDIO_OPENABLE_STATUSES.includes(proposal.status);
  const canOpenInStudio = studioOpen || inReview;
  // The designer button says what the user can do there: open a draft,
  // continue editing it, or only view it (accepted or closed, being accepted,
  // or a role that only reads).
  const studioLabel = !studioOpen
    ? t("Open in Ontology designer")
    : inReview && canChange
      ? t("Continue in Ontology designer")
      : t("View in Ontology designer");
  // A new draft is built from the saved proposal, so unsaved edits would be lost. An
  // open draft is only continued, and its edits can no longer be saved here anyway.
  // Opening one is a change, which a role that only reads cannot make; continuing reads.
  const studioDisabledReason =
    !studioOpen && !canChange
      ? denied
      : dirty && !studioOpen
        ? t("Save or discard your edits first")
        : undefined;
  // A newer version beat the draft's publish. The failure code outlives a later
  // rebase, so it counts only while the accept is failed.
  const needsRebase =
    rebaseRequired ||
    (proposal.status === "accept_failed" &&
      proposal.accept_progress?.code === "RebaseRequired");
  // One sentence; the link to the designer stands where {studio} is.
  const [rebaseBefore, rebaseAfter = ""] = t(
    "A newer ontology version was published after this draft was built. Update the draft to the latest version in the {studio}, review the result, and accept again.",
  ).split("{studio}");
  // The graph, classes and Turtle on this page come from the proposal's own
  // Turtle, which stops changing once the proposal is opened in the designer:
  // every change made there goes into the draft, and accepting publishes the
  // draft. So both designer notices say that the page shows the proposal
  // before those edits.
  const published =
    typeof proposal.published_version === "number"
      ? proposal.published_version
      : undefined;
  const publishedFromDesigner = studioOpen ? published : undefined;
  // Nothing on the page can act on an accepted proposal: Accept and every
  // action of the menu say so, naming the version it published.
  const acceptedReason =
    proposal.status !== "accepted"
      ? undefined
      : published !== undefined
        ? t("This proposal was accepted as v{version}.", {
            version: published,
          })
        : t("This proposal was accepted.");
  const isAccepting = isProposalAcceptInProgress(proposal.status) || accepting;
  // Hidden until the active version is known, so an already-deployed version
  // doesn't flash a stale warning. A newer active version already contains this
  // one, so deploying this one would roll back: no banner then either.
  const showAutoDeployHeld =
    proposal.auto_deploy_held != null &&
    activeVersion !== undefined &&
    (activeVersion === null ||
      proposal.published_version === undefined ||
      proposal.published_version > activeVersion);
  // The line of a successful accept's result about the deployment it asked for.
  const deployNote =
    acceptResult?.ok && acceptedWithDeploy !== null
      ? deployNoteAfterAccept(
          t,
          acceptedWithDeploy,
          proposal,
          awaitingAutoDeployOutcome,
          outcomeWaitExpired,
        )
      : "";
  const hasComputedOntology = proposalHasComputedOntology(proposal.status);
  const shortId = proposalId?.slice(0, 8) ?? "";
  const label = typeof md.label === "string" ? md.label : "";
  const name = label || t("Proposal {id}…", { id: shortId });
  // A title that tells proposals apart: their kind, id and the day they were made.
  const title = label
    ? t("{label} · {id} · {date}", {
        label,
        id: shortId,
        date: formatCloudscapeDate(proposal.created_at, locale),
      })
    : name;
  const statusReason = t("This action is unavailable for the current status.");
  // The engine saves edits only while the proposal is in review, so not during an accept.
  const saveLocked = editLocked || isAccepting;
  const saveLockedReason =
    acceptedReason ??
    (!canChange
      ? denied
      : isReadOnly || isAccepting
        ? statusReason
        : undefined);
  // An accept publishes the saved draft, so it would leave these edits out. The
  // edits of a draft open in the designer cannot be saved, and are not published.
  // Edits that were taken back leave `dirty` set, but nothing to save.
  const unsavedEdits =
    dirty &&
    !studioOpen &&
    (ontologyChanged || r2rmlChanged || groundingChanged);
  const acceptDisabledReason =
    acceptedReason ??
    (!canChange
      ? denied
      : unsavedEdits && !isReadOnly && !isAccepting && !checkingAccept
        ? t("Save or discard your edits first")
        : undefined);
  const actionItems = [
    {
      id: "validate",
      text: t("Validate"),
      // Nothing is left to validate once the proposal is accepted.
      disabled:
        !editedTurtle ||
        validating ||
        !canChange ||
        acceptedReason !== undefined,
      disabledReason:
        acceptedReason ??
        (!canChange ? denied : !hasComputedOntology ? statusReason : undefined),
    },
    {
      id: "save-changes",
      text: t("Save changes"),
      disabled: saveLocked || !dirty || updating,
      disabledReason: saveLockedReason,
    },
    {
      id: "cancel-proposal",
      text: t("Cancel proposal"),
      // The engine cancels only a proposal in review, and a cancel must not
      // race the check of an accept that is starting.
      disabled:
        isReadOnly || isAccepting || checkingAccept || cancelling || !canChange,
      disabledReason:
        acceptedReason ??
        (!canChange
          ? denied
          : isReadOnly || isAccepting
            ? statusReason
            : undefined),
    },
  ] satisfies ButtonDropdownProps.Item[];
  // Every action off for one reason: the menu itself is off, with that reason.
  const sharedReason = actionItems[0].disabledReason;
  const actionsDisabledReason = actionItems.every(
    (item) => item.disabled && item.disabledReason === sharedReason,
  )
    ? sharedReason
    : undefined;

  return (
    <div style={{ display: "flex", gap: 16, alignItems: "flex-start" }}>
      <div style={{ flex: 1, minWidth: 0 }}>
        <SpaceBetween size="m">
          <Header
            variant="h1"
            info={
              <Link
                variant="info"
                ariaLabel={t("About proposals")}
                onFollow={openHelp}
              >
                {t("Info")}
              </Link>
            }
            actions={
              <SpaceBetween
                direction="horizontal"
                size="xs"
                alignItems="center"
              >
                <Button iconName="refresh" onClick={refreshPage}>
                  {t("Refresh")}
                </Button>
                {/* Only while there is a draft to view or one can be
                    opened: a proposal out of review without one has nothing
                    in the designer. */}
                {canOpenInStudio && (
                  <Button
                    onClick={openInStudio}
                    loading={openingStudio}
                    disabled={studioDisabledReason !== undefined}
                    disabledReason={studioDisabledReason}
                  >
                    {studioLabel}
                  </Button>
                )}
                <ButtonDropdown
                  items={actionItems}
                  disabled={actionsDisabledReason !== undefined}
                  disabledReason={actionsDisabledReason}
                  onItemClick={({ detail }) => {
                    if (detail.id === "validate") void validate();
                    if (detail.id === "save-changes") void saveChanges();
                    if (detail.id === "cancel-proposal") {
                      setCancelError(null);
                      setConfirmingCancel(true);
                    }
                  }}
                >
                  {t("Actions")}
                </ButtonDropdown>
                <Button
                  variant="primary"
                  onClick={requestAccept}
                  loading={isAccepting || checkingAccept}
                  disabled={
                    isReadOnly ||
                    isAccepting ||
                    checkingAccept ||
                    !canChange ||
                    unsavedEdits
                  }
                  disabledReason={acceptDisabledReason}
                >
                  {isAccepting ? t("Accepting…") : t("Accept proposal")}
                </Button>
              </SpaceBetween>
            }
          >
            {title}
          </Header>
          {!canChange && !isReadOnly && (
            <Alert type="info">
              {t(
                "Your role on this namespace can read this proposal, but not change, validate, cancel or accept it.",
              )}
            </Alert>
          )}
          {studioOpen && inReview && (
            <Alert
              type="info"
              header={t("Editing in Ontology designer")}
              action={<Button onClick={openInStudio}>{studioLabel}</Button>}
            >
              {t(
                "This proposal is being edited in the Ontology designer. The page below shows it before those edits.",
              )}
            </Alert>
          )}
          {dirty && studioOpen && (
            <Alert
              type="warning"
              action={<Button onClick={refreshPage}>{t("Refresh")}</Button>}
            >
              {t(
                "These edits cannot be saved: this proposal is open in the Ontology designer, which owns its draft. Refresh to discard them.",
              )}
            </Alert>
          )}
          {dirty && !studioOpen && !hasMixedEdits && (
            <Alert
              type="info"
              action={
                <Button
                  onClick={saveChanges}
                  loading={updating}
                  disabled={saveLocked}
                  disabledReason={saveLockedReason}
                >
                  {t("Save changes")}
                </Button>
              }
            >
              {t("Unsaved edits. Click Save changes to upload.")}
            </Alert>
          )}
          {hasMixedEdits && !studioOpen && (
            <Alert
              type="warning"
              header={t("Choose which edits to save")}
              action={
                <SpaceBetween direction="horizontal" size="xs">
                  <Button onClick={discardGroundingChanges}>
                    {t("Discard grounding choices")}
                  </Button>
                  <Button onClick={discardTurtleChanges}>
                    {t("Discard Turtle edits")}
                  </Button>
                </SpaceBetween>
              }
            >
              {t(
                "Grounding choices rebuild the ontology, so grounding and Turtle edits must be saved separately.",
              )}
            </Alert>
          )}
          {saveError && (
            <Alert
              type="error"
              header={t("Could not save changes")}
              dismissible
              onDismiss={() => setSaveError(null)}
            >
              {saveError}
            </Alert>
          )}
          {publishedFromDesigner !== undefined && (
            <Alert
              type="info"
              header={t("Published as v{version} from the Ontology designer", {
                version: publishedFromDesigner,
              })}
              action={
                <Button
                  onClick={() =>
                    navigate(
                      versionHref(namespaceId ?? "", publishedFromDesigner),
                    )
                  }
                >
                  {t("View v{version}", { version: publishedFromDesigner })}
                </Button>
              }
            >
              {t(
                "This page shows the proposal before its designer edits. The published ontology is v{version}. Open v{version} to see what was published and what changed.",
                { version: publishedFromDesigner },
              )}
            </Alert>
          )}
          {acceptedFirst && (
            <Alert
              type="info"
              dismissible
              onDismiss={() => setAcceptedFirst(false)}
            >
              {t(
                "This draft was accepted first in another tab or by someone else, so this accept did not run. The page shows that accept's result when it ends.",
              )}
            </Alert>
          )}
          {acceptResult && (
            <Alert
              type={acceptResult.ok ? "success" : "error"}
              header={acceptResult.ok ? t("Accepted") : t("Failed")}
              dismissible
              onDismiss={() => setAcceptResult(null)}
            >
              {/* A success is plain text, a line each for the version and its
                  deployment; a failure keeps the worker's error as it is. */}
              {acceptResult.ok ? (
                <SpaceBetween size="xxs">
                  <Box>
                    {acceptResult.version !== undefined ? (
                      <WithVersionLink
                        text={acceptResult.message}
                        namespace={namespaceId ?? ""}
                        version={acceptResult.version}
                      />
                    ) : (
                      acceptResult.message
                    )}
                  </Box>
                  {deployNote ? (
                    <Box>
                      <WithVersionsLink
                        text={deployNote}
                        namespace={namespaceId ?? ""}
                      />
                    </Box>
                  ) : null}
                </SpaceBetween>
              ) : (
                <CodeBlock>{acceptResult.message}</CodeBlock>
              )}
            </Alert>
          )}
          {needsRebase && (
            <Alert
              type="warning"
              header={t("Update to the latest version first")}
            >
              {rebaseBefore}
              <Link
                href={studioPath}
                onFollow={(e) => {
                  e.preventDefault();
                  navigate(studioPath);
                }}
              >
                {t("Ontology designer")}
              </Link>
              {rebaseAfter}
            </Alert>
          )}
          {showAutoDeployHeld && proposal.auto_deploy_held && (
            <Alert
              type="warning"
              header={
                // The version links its page, where it is deployed.
                proposal.published_version !== undefined ? (
                  <WithVersionLink
                    text={t("Version {version} was published but not deployed")}
                    namespace={namespaceId ?? ""}
                    version={proposal.published_version}
                  />
                ) : (
                  t("Version {version} was published but not deployed", {
                    version: "?",
                  })
                )
              }
            >
              <WithVersionsLink
                text={autoDeployHeldMessage(proposal.auto_deploy_held, t)}
                namespace={namespaceId ?? ""}
              />
            </Alert>
          )}

          {/* Survives a page reload: `acceptResult` only exists while this tab
              ran the accept, so a returning user sees the stored error instead.
              Reuses the same predicate the poll loop stops on (it already covers
              accept_failed AND the legacy pending+error shape) so the two can't
              disagree about what counts as a failed accept. */}
          {!acceptResult &&
            isAcceptTerminalFailure(proposal) &&
            proposal.accept_error && (
              <Alert
                type="error"
                header={t("Previous accept attempt failed")}
                dismissible
              >
                <CodeBlock>{proposal.accept_error}</CodeBlock>
              </Alert>
            )}

          {isAccepting && !acceptResult && (
            <Alert
              type="info"
              header={
                proposal.status === "embeddings_sync"
                  ? t("Syncing embeddings…")
                  : t("Accepting proposal…")
              }
            >
              <SpaceBetween direction="horizontal" size="xs">
                <Spinner />
                <Box>
                  {proposal.status === "embeddings_sync"
                    ? t(
                        "Waiting for embeddings to become searchable in the vector index.",
                      )
                    : t(
                        "Publishing a new ontology version (merge, snapshot, VKG artifacts).",
                      )}
                </Box>
              </SpaceBetween>
            </Alert>
          )}

          {validationBusy && (
            <Alert
              type="warning"
              header={t("Validation not started")}
              dismissible
              onDismiss={() => setValidationBusy(null)}
            >
              {validationBusy}
            </Alert>
          )}
          {validation && (
            <ValidationResults
              job={validation}
              onRepair={setRepairOffenders}
              repairing={repairing}
              repairDisabledReason={
                dirty ? t("Save or discard your edits first") : undefined
              }
            />
          )}
          {repairOffenders !== null && (
            <DatatypeRepairModal
              visible
              offenders={repairOffenders}
              repairing={repairing}
              onApply={applyDatatypeRepair}
              onDismiss={() => setRepairOffenders(null)}
            />
          )}
          {acceptDatatypeWarning !== null && (
            <Modal
              visible
              // Dismissing means cancel, so it is ignored while Repair & accept runs.
              onDismiss={() => {
                if (!repairing) setAcceptDatatypeWarning(null);
              }}
              header={t("Accept with unrepaired datatype issues?")}
              footer={
                <Box float="right">
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      variant="link"
                      onClick={() => setAcceptDatatypeWarning(null)}
                      disabled={repairing || accepting}
                    >
                      {t("Cancel")}
                    </Button>
                    <Button
                      onClick={acceptAnyway}
                      disabled={repairing || accepting}
                    >
                      {t("Accept anyway")}
                    </Button>
                    <Button
                      variant="primary"
                      onClick={repairThenAccept}
                      loading={repairing}
                    >
                      {t("Repair & accept")}
                    </Button>
                  </SpaceBetween>
                </Box>
              }
            >
              <SpaceBetween size="s">
                <Box>
                  {t(
                    acceptDatatypeWarning.length === 1
                      ? "This proposal has {count} datatype reference that uses non-standard spelling. If you accept without repairing, it is stored as-is in your ontology and any downloads (queries still work — the served copy is auto-corrected). Repairing first keeps your saved ontology consistent everywhere."
                      : "This proposal has {count} datatype references that use non-standard spelling. If you accept without repairing, they are stored as-is in your ontology and any downloads (queries still work — the served copy is auto-corrected). Repairing first keeps your saved ontology consistent everywhere.",
                    { count: acceptDatatypeWarning.length },
                  )}
                </Box>
                <Table
                  variant="embedded"
                  columnDefinitions={[
                    {
                      id: "change",
                      header: t("Change"),
                      cell: (g: DatatypeFixGroup) => (
                        <span>
                          <code>{localName(g.found)}</code> →{" "}
                          <code>{localName(g.canonical)}</code>
                        </span>
                      ),
                    },
                    {
                      id: "reason",
                      header: t("Reason"),
                      cell: (g: DatatypeFixGroup) =>
                        g.reason === "non-standard capitalization"
                          ? t("non-standard capitalization")
                          : t("not a valid XSD datatype name"),
                    },
                    {
                      id: "affected",
                      header: t("Affected"),
                      cell: (g: DatatypeFixGroup) =>
                        t(
                          g.affected === 1
                            ? "{count} reference"
                            : "{count} references",
                          { count: g.affected },
                        ),
                    },
                  ]}
                  items={groupOffenders(acceptDatatypeWarning)}
                />
                {/* A designer draft is asked in its own accept dialog. */}
                {!studioOpen && (
                  <DeployImmediatelyCheckbox
                    checked={dialogDeploy}
                    onChange={setDialogDeploy}
                    disabled={repairing}
                    namespace={namespaceId ?? ""}
                  />
                )}
              </SpaceBetween>
            </Modal>
          )}

          {confirmingAccept && (
            <Modal
              visible
              onDismiss={() => setConfirmingAccept(false)}
              header={t("Accept proposal")}
              footer={
                <Box float="right">
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      variant="link"
                      onClick={() => setConfirmingAccept(false)}
                    >
                      {t("Cancel")}
                    </Button>
                    <Button variant="primary" onClick={confirmAccept}>
                      {t("Accept")}
                    </Button>
                  </SpaceBetween>
                </Box>
              }
            >
              <SpaceBetween size="m">
                <Box>
                  {/* The designer's accept dialog says the same. Without Latest,
                      the accept may first record the ontology served before
                      versions as v1, so the dialog names no number. */}
                  {lineage
                    ? t(
                        "Accepting publishes v{version}: Latest (v{latest}) plus this proposal's changes. This is true even if an older version is active.",
                        { version: lineage.next, latest: lineage.latest },
                      )
                    : t(
                        "Accepting publishes this proposal as the namespace's next ontology version.",
                      )}
                </Box>
                <DeployImmediatelyCheckbox
                  checked={dialogDeploy}
                  onChange={setDialogDeploy}
                  namespace={namespaceId ?? ""}
                />
              </SpaceBetween>
            </Modal>
          )}

          {confirmingCancel && (
            <Modal
              visible
              onDismiss={() => {
                if (!cancelling) setConfirmingCancel(false);
              }}
              header={t('Cancel proposal "{name}"?', { name })}
              footer={
                <Box float="right">
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      variant="link"
                      onClick={() => setConfirmingCancel(false)}
                      disabled={cancelling}
                    >
                      {t("Keep proposal")}
                    </Button>
                    <Button
                      variant="primary"
                      onClick={cancel}
                      loading={cancelling}
                    >
                      {t("Cancel proposal")}
                    </Button>
                  </SpaceBetween>
                </Box>
              }
            >
              <SpaceBetween size="m">
                <Box>
                  {t(
                    "You can't edit or accept a cancelled proposal, here or in the Ontology designer.",
                  )}
                </Box>
                {/* Announced: focus stays on the dialog's Cancel proposal. */}
                {cancelError && (
                  <Alert type="error">
                    <LiveRegion>{cancelError}</LiveRegion>
                  </Alert>
                )}
              </SpaceBetween>
            </Modal>
          )}

          {proposal.studio &&
            acceptRevision !== null &&
            namespaceId &&
            proposalId && (
              <AcceptDialog
                visible
                apiClient={apiClient}
                namespace={namespaceId}
                proposalId={proposalId}
                revision={acceptRevision}
                accepting={accepting}
                defaultDeploy={deployAfterAccept}
                onDismiss={() => setAcceptRevision(null)}
                onAccept={(deploy) => {
                  // The reviewed revision, and the choice made in the dialog.
                  setAcceptRevision(null);
                  commitDeployChoice(deploy);
                  void doAccept(acceptRevision, deploy);
                }}
                onPreview={onAcceptPreview}
                onOpenStudio={() => navigate(studioPath)}
              />
            )}

          <ExpandableSection
            variant="container"
            defaultExpanded
            headerText={t("Summary")}
            headerInfo={
              <Link
                variant="info"
                ariaLabel={t("About proposals")}
                onFollow={openHelp}
              >
                {t("Info")}
              </Link>
            }
          >
            <KeyValuePairs
              columns={3}
              items={[
                {
                  label: t("Proposal ID"),
                  value: <Box variant="code">{proposal.proposal_id}</Box>,
                },
                {
                  label: t("Status"),
                  value: proposalStatusIndicator(proposal.status, t),
                },
                {
                  label: t("Type"),
                  value:
                    proposal.source_type === "UNSTRUCTURED"
                      ? t("Unstructured Induction")
                      : t("Structured Induction"),
                },
                {
                  label: t("Namespace"),
                  value:
                    currentNamespace?.displayName ??
                    currentNamespace?.name ??
                    proposal.namespace,
                },
                {
                  label: t("Created"),
                  value: formatCloudscapeTimestamp(proposal.created_at, locale),
                },
                {
                  label:
                    proposal.source_type !== "UNSTRUCTURED" &&
                    datasourceIds.length > 1
                      ? t("Data sources")
                      : t("Data source"),
                  value:
                    proposal.source_type === "UNSTRUCTURED"
                      ? t("Lexical Graph")
                      : datasourceIds.join(", ") || "—",
                },
                ...(proposal.source_type !== "UNSTRUCTURED"
                  ? [
                      {
                        label: t("Tables / columns"),
                        value: `${md.tables_processed ?? "?"} / ${md.columns_processed ?? "?"}`,
                      },
                    ]
                  : []),
                {
                  label:
                    proposal.source_type === "UNSTRUCTURED"
                      ? t("Classes")
                      : t("Novel classes"),
                  value: String(
                    md.novel_classes_created ?? md.class_count ?? 0,
                  ),
                },
              ]}
            />
          </ExpandableSection>

          {(loading || parsing) && (
            <Container>
              <Box
                padding="xxl"
                textAlign="center"
                color="text-status-inactive"
              >
                <SpaceBetween size="s">
                  <Spinner size="big" />
                  <span>
                    {loading
                      ? t("Loading ontology from storage…")
                      : t("Rendering ontology…")}
                  </span>
                </SpaceBetween>
              </Box>
            </Container>
          )}

          {parseError && (
            <Alert
              type="warning"
              dismissible
              onDismiss={() => setParseError(null)}
              header={t("Ontology Turtle isn't valid")}
            >
              {t(
                "{error} The class list and graph won't update until the Turtle parses cleanly.",
                { error: parseError },
              )}
            </Alert>
          )}
          {flowNodes.length > 0 && (
            <ExpandableSection
              variant="container"
              defaultExpanded
              headerText={t("Proposal graph")}
              headerDescription={
                classCount > MAX_GRAPH_CLASSES
                  ? undefined
                  : t(
                      "Each cluster is a group of related classes; dashed purple arrows show subclass relationships. Click a class to inspect it, zoom in to read relationship names.",
                    )
              }
            >
              {classCount > MAX_GRAPH_CLASSES ? (
                <Alert type="info">
                  {t(
                    "This proposal has {count} classes — too large to render as a graph (hidden above {maximum} for performance). Use the table and Turtle editor below to review and edit.",
                    {
                      count: classCount,
                      maximum: MAX_GRAPH_CLASSES,
                    },
                  )}
                </Alert>
              ) : (
                <div style={{ height: 560, position: "relative" }}>
                  <OntologyGraphFlow
                    nodes={flowNodes}
                    edges={flowEdges}
                    layout="force"
                    onNodeSelect={(d) => setSelectedClass(d?.id ?? null)}
                  />
                </div>
              )}
            </ExpandableSection>
          )}

          {updating && groundingMatches.length > 0 && (
            <Box variant="small" color="text-status-info">
              {t("Rebuilding ontology with updated grounding...")}
            </Box>
          )}

          {turtleParse && (
            <ProposalEntitiesPanel
              entities={turtleParse.entities}
              prelude={turtleParse.prelude}
              fullTurtle={editedTurtle}
              r2rmlTurtle={editedR2rml}
              isReadOnly={editLocked}
              onEditEntity={handleEditEntity}
              groundingMatches={groundingMatches}
              pendingGroundingOverrides={pendingGroundingOverrides}
              onSelectGroundingCandidate={stageGroundingCandidate}
              onMarkGroundingNovel={stageGroundingNovel}
              onUpdateEntityTurtle={updateEntityTurtle}
              onUpdateTurtle={updateTurtle}
            />
          )}

          {editedR2rml && (
            <ExpandableSection
              variant="container"
              headerText={t("R2RML Mapping")}
              headerInfo={
                <Link
                  variant="info"
                  ariaLabel={t("About R2RML mapping")}
                  onFollow={openHelp}
                >
                  {t("Info")}
                </Link>
              }
              defaultExpanded={false}
              headerActions={
                !editLocked && (
                  <Button
                    variant="inline-link"
                    onClick={() => setR2rmlEditMode((m) => !m)}
                  >
                    {r2rmlEditMode ? t("View") : t("Edit")}
                  </Button>
                )
              }
            >
              {r2rmlEditMode ? (
                <Textarea
                  value={editedR2rml}
                  onChange={({ detail }) => {
                    setEditedR2rml(detail.value);
                    setDirty(true);
                  }}
                  rows={20}
                  disabled={editLocked}
                  ariaLabel={t("R2RML Turtle")}
                />
              ) : (
                <TurtleHighlight>{editedR2rml}</TurtleHighlight>
              )}
            </ExpandableSection>
          )}

          {editedTurtle && (
            <ExpandableSection
              variant="container"
              headerText={t("Ontology Source (Turtle)")}
              defaultExpanded={false}
              headerActions={
                !editLocked && (
                  <Button
                    variant="inline-link"
                    onClick={() => {
                      if (turtleEditMode) {
                        setTurtleEditMode(false);
                        setTurtleDraft(null);
                      } else {
                        setTurtleDraft(editedTurtle);
                        setTurtleEditMode(true);
                      }
                    }}
                  >
                    {turtleEditMode ? t("View") : t("Edit")}
                  </Button>
                )
              }
            >
              {turtleEditMode ? (
                <SpaceBetween size="s">
                  <Textarea
                    value={turtleDraft ?? ""}
                    onChange={({ detail }) => setTurtleDraft(detail.value)}
                    rows={25}
                    disabled={editLocked}
                    ariaLabel={t("Ontology Turtle")}
                  />
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      onClick={() => {
                        setTurtleEditMode(false);
                        setTurtleDraft(null);
                      }}
                    >
                      {t("Cancel")}
                    </Button>
                    <Button
                      variant="primary"
                      disabled={editLocked || turtleDraft === editedTurtle}
                      onClick={() => {
                        if (turtleDraft != null) {
                          setEditedTurtle(turtleDraft);
                          setDirty(true);
                        }
                        setTurtleEditMode(false);
                        setTurtleDraft(null);
                      }}
                    >
                      {t("Apply")}
                    </Button>
                  </SpaceBetween>
                </SpaceBetween>
              ) : (
                <TurtleHighlight>{editedTurtle}</TurtleHighlight>
              )}
            </ExpandableSection>
          )}
        </SpaceBetween>
      </div>

      {editingEntity && (
        <div
          style={{
            width: 420,
            flexShrink: 0,
            overflowY: "auto",
            borderLeft:
              "1px solid var(--color-border-divider-default, #e9ebed)",
            paddingLeft: 16,
          }}
        >
          <Container
            header={
              <Header variant="h3">
                {t("Edit: {name}", { name: editingEntity.entity.subject })}
              </Header>
            }
          >
            <SpaceBetween size="m">
              {editError && (
                <Alert
                  type="error"
                  dismissible
                  onDismiss={() => setEditError(null)}
                >
                  {editError}
                </Alert>
              )}
              <Box variant="small" color="text-status-inactive">
                {editingEntity.entity.kind}
              </Box>
              <Textarea
                value={editValue}
                onChange={({ detail }) => setEditValue(detail.value)}
                rows={20}
                // Opened before the page learned the designer owns the draft.
                disabled={studioOpen}
                ariaLabel={t("Edit Turtle for {name}", {
                  name: editingEntity.entity.subject,
                })}
              />
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setEditingEntity(null)}>
                  {t("Cancel")}
                </Button>
                <Button
                  variant="primary"
                  onClick={applyEdit}
                  disabled={studioOpen}
                >
                  {t("Apply")}
                </Button>
              </SpaceBetween>
            </SpaceBetween>
          </Container>
        </div>
      )}

      {!editingEntity && selectedClass && editedTurtle && (
        <div
          style={{
            width: 420,
            flexShrink: 0,
            overflowY: "auto",
            borderLeft:
              "1px solid var(--color-border-divider-default, #e9ebed)",
            paddingLeft: 16,
          }}
        >
          <ClassDetailCard
            iri={selectedClass}
            turtle={editedTurtle}
            onSelectClass={setSelectedClass}
            // Without it the card offers no suggestion to confirm (a Turtle edit).
            onTurtleEdit={
              studioOpen
                ? undefined
                : (t) => {
                    setEditedTurtle(t);
                    setDirty(true);
                  }
            }
            onClose={() => setSelectedClass(null)}
          />
        </div>
      )}
    </div>
  );
}

/**
 * Route element: keys the page by proposal so per-proposal state (accept
 * result, auto-deploy follow-up, active-version lookup) starts fresh when the
 * user navigates from one proposal to another.
 */
export function ProposalDetailRoute() {
  const { proposalId } = useParams<{ proposalId: string }>();
  return <ProposalDetailPage key={proposalId} />;
}
