// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A version's page, opened from its number on the Versions tab and laid out
 * as a source's page is: its status, the proposal it came from, the terms it
 * changed and the deployments of it that the API names, with the actions that
 * download it and deploy it. Each fact shows once, each of its tabs has its
 * own URL, and its help is in the app's tools drawer.
 */
import React, { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import LiveRegion from "@cloudscape-design/components/live-region";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Tabs from "@cloudscape-design/components/tabs";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useCanManageOntology } from "@api-hooks/use-can-manage-ontology";
import { useNamespace } from "@api-hooks/use-namespace";
import {
  ApiError,
  useApiClient,
  type ApiClient,
} from "@components/ApiClientProvider";
import {
  INFO_ICON,
  useToolsPanel,
  type DrawerDefinition,
} from "@components/ToolsPanelProvider";
import { formatCloudscapeTimestamp } from "@utils/timestamps";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import {
  getOntologyDeployment,
  getOntologyVersion,
  getProposal,
  listOntologyVersions,
  type CatalogGaps,
  type OntologyDeployment,
  type OntologyVersion,
  type OntologyVersionDetail,
  type OntologyVersionList,
} from "../../../services/ontology-engine";
import { AppLink, ontologyTabHref, proposalHref } from "../ontology-links";
import { CatalogGapsAlert } from "./CatalogGapsAlert";
import { DeploymentAlerts } from "./DeploymentAlerts";
import { DeploymentError, DeploymentSteps } from "./DeploymentSteps";
import { DeployVersionDialog } from "./DeployVersionDialog";
import { downloadVersionSnapshot, snapshotZipName } from "./snapshot-zip";
import {
  ChangesTable,
  SnapshotDownloadButton,
  ZipFailedAlert,
  type ZipState,
} from "./VersionDetailsPanel";
import { VersionHelpPanel, type VersionHelpTopic } from "./VersionHelpPanel";
import {
  alertsOfVersion,
  catalogGapsFound,
  deployButtonState,
  deploymentAlerts,
  deploymentNews,
  deploymentStatusDisplay,
  isRetiredVersion,
  knownDeployments,
  publishedHead,
  versionNumberOf,
  versionPageTab,
  versionRowStatus,
  type DeployAction,
  type KnownDeploymentRole,
  type VersionPageTab,
} from "./versions-helpers";

const POLL_INTERVAL_MS = 3000;
/**
 * Reads of the namespace's deployments to make after the version stops
 * publishing, or while its accept has not yet recorded how its deploy went:
 * an accept's auto-deploy writes its DEPLOYING row a few seconds after the
 * publish ends, and that must not end polling.
 */
const TRAILING_POLLS = 4;
/** Failed reads in a row after which a poll stops; Refresh and Retry read again. */
const MAX_FAILED_POLLS = 4;
/**
 * The download links of a published version expire an hour after they were
 * made, so the version is read again for new ones after 50 minutes. A
 * snapshot never changes, so nothing else calls for a new read.
 */
const LINKS_MAX_AGE_MS = 50 * 60 * 1000;
/** The tools drawer that holds the page's help, while the page is shown. */
const HELP_DRAWER_ID = "version-help";

/** The namespace's deployments, its active version and Latest, as the list of versions reports them. */
type Deployments = Pick<
  OntologyVersionList,
  | "activeVersion"
  | "latestDeployment"
  | "servingDeployment"
  | "resetAfterVersion"
> & {
  /** Latest: the newest published version (publishedHead). */
  headVersion: number | null;
};

/** GetOntologyVersion's answer for the page's version. */
type VersionRead =
  | { status: "loading" }
  | { status: "missing" }
  | { status: "failed"; message: string }
  | { status: "loaded"; detail: OntologyVersionDetail; fetchedAt: number };

const DEPLOYMENT_ROLE: Record<KnownDeploymentRole, AppMessage> = {
  latest: "Latest deployment",
  serving: "Serving now",
  accept: "At publish",
};

function errorMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/**
 * The page's help, as the app's tools drawer takes it: its own help, so it
 * takes the place of the app-wide help, under its icon.
 */
function helpDrawer(
  t: AppTranslate,
  focusRequest: number,
  focusTarget: React.MutableRefObject<VersionHelpTopic | null>,
): DrawerDefinition {
  return {
    id: HELP_DRAWER_ID,
    content: (
      <VersionHelpPanel focusRequest={focusRequest} focusTarget={focusTarget} />
    ),
    trigger: { iconSvg: INFO_ICON },
    ariaLabels: {
      drawerName: t("Version page help"),
      // The toolbar shows its button as an icon alone: this is its only name.
      triggerButton: t("Version page help"),
      closeButton: t("Close version page help"),
    },
  };
}

/** The Info link of a part of the page, which opens the page's help on that part. */
function InfoLink({
  ariaLabel,
  onFollow,
}: {
  ariaLabel: string;
  onFollow: () => void;
}) {
  const { t } = useAppI18n();
  return (
    <Link variant="info" ariaLabel={ariaLabel} onFollow={onFollow}>
      {t("Info")}
    </Link>
  );
}

/** "Proposal 4c9d71fc…", linked to the proposal's page, or what else the version came from. */
function VersionSource({
  namespace,
  version,
}: {
  namespace: string;
  version: OntologyVersion;
}) {
  const { t } = useAppI18n();
  if (version.source === "BOOTSTRAP") return <>{t("Existing ontology")}</>;
  const id = version.sourceProposalId;
  if (!id) return <>{t("Proposal")}</>;
  return (
    <AppLink href={proposalHref(namespace, id)}>
      {id.length > 8
        ? t("Proposal {id}…", { id: id.slice(0, 8) })
        : t("Proposal {id}", { id })}
    </AppLink>
  );
}

/** The trail down to the version: the namespace, Ontology, Induction, Versions, then `label`. */
function useVersionTrail(namespace: string, label: string) {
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
      text: t("Versions"),
      href: ontologyTabHref(namespace, "versions"),
      namespaceId: namespace,
    },
    { text: label },
  ]);
}

function BackToVersions({ namespace }: { namespace: string }) {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  return (
    <Button onClick={() => navigate(ontologyTabHref(namespace, "versions"))}>
      {t("Back to versions")}
    </Button>
  );
}

/** What an address with no such version shows: `label` is the version as it reads there. */
function NotFoundAlert({
  namespace,
  label,
}: {
  namespace: string;
  label: string;
}) {
  const { t } = useAppI18n();
  return (
    <Alert
      type="error"
      header={t("Version not found")}
      action={<BackToVersions namespace={namespace} />}
    >
      {t("This namespace has no version {version}.", { version: label })}
    </Alert>
  );
}

/** An address whose version is not a version number: the page is never opened. */
function VersionNotFound({
  namespace,
  label,
}: {
  namespace: string;
  label: string;
}) {
  useVersionTrail(namespace, label);
  return <NotFoundAlert namespace={namespace} label={label} />;
}

/**
 * /namespaces/:namespaceId/ontology/versions/:version. Keyed by version, so
 * going from one version's address to another's, such as with Back, starts
 * that page from scratch.
 */
export function VersionDetailRoute() {
  const { namespaceId, version } = useParams<{
    namespaceId: string;
    version: string;
  }>();
  const apiClient = useApiClient();
  if (!namespaceId) return null;
  const number = versionNumberOf(version);
  // The engine reads only a whole number from 1 to 1,000,000,000.
  if (number === null)
    return <VersionNotFound namespace={namespaceId} label={version ?? ""} />;
  return (
    <VersionDetailPage
      key={`${namespaceId}/${number}`}
      apiClient={apiClient}
      namespace={namespaceId}
      version={number}
    />
  );
}

function DeploymentTab({
  version,
  deployments,
  accept,
  onInfo,
}: {
  version: number;
  deployments: Deployments | null;
  accept: OntologyDeployment | null;
  onInfo: () => void;
}) {
  const { t, locale } = useAppI18n();
  const known = knownDeployments(version, deployments ?? {}, accept);
  const retired = isRetiredVersion(version, deployments?.resetAfterVersion);
  return (
    <SpaceBetween size="l">
      {/* No API lists every deployment of a version (knownDeployments); the
          engine keeps them all, but this tab can name only these three. */}
      <Header
        variant="h2"
        info={
          <InfoLink ariaLabel={t("Info about deployments")} onFollow={onInfo} />
        }
        description={t(
          "Up to three recent deployments of v{version}: the latest one, the one serving now, and the one started when v{version} was published. Older deployments are not shown.",
          { version },
        )}
      >
        {t("Recent deployments")}
      </Header>
      {known.length === 0 && (
        <Container>
          <Box textAlign="center" color="inherit">
            {t("No deployments to show.")}
          </Box>
        </Container>
      )}
      {known.map(({ role, deployment }) => {
        const shown = deploymentStatusDisplay(deployment, t, retired);
        return (
          <Container
            key={deployment.deploymentId}
            header={<Header variant="h3">{t(DEPLOYMENT_ROLE[role])}</Header>}
          >
            <SpaceBetween size="l">
              <KeyValuePairs
                columns={4}
                items={[
                  {
                    label: t("Status"),
                    value: (
                      <StatusIndicator type={shown.type}>
                        {shown.label}
                      </StatusIndicator>
                    ),
                  },
                  {
                    label: t("Requested by"),
                    value: deployment.requestedBy ?? "-",
                  },
                  {
                    label: t("Started"),
                    value: formatCloudscapeTimestamp(
                      deployment.createdAt,
                      locale,
                    ),
                  },
                  {
                    label: t("Last updated"),
                    value: formatCloudscapeTimestamp(
                      deployment.updatedAt,
                      locale,
                    ),
                  },
                ]}
              />
              <DeploymentSteps deployment={deployment} />
              <DeploymentError deployment={deployment} />
            </SpaceBetween>
          </Container>
        );
      })}
    </SpaceBetween>
  );
}

interface VersionDetailPageProps {
  apiClient: ApiClient;
  namespace: string;
  version: number;
}

export function VersionDetailPage({
  apiClient,
  namespace,
  version,
}: VersionDetailPageProps) {
  const { t, locale } = useAppI18n();
  // A role that only reads (a platform viewer) is not offered a deploy the API would refuse it.
  const canDeploy = useCanManageOntology(namespace);
  useVersionTrail(namespace, t("v{version}", { version }));

  const { registerDrawer, unregisterDrawer, openDrawer } = useToolsPanel();
  // The part of the page whose Info link asked for the focus, until the help
  // moved it to that part's heading.
  const helpFocus = useRef<VersionHelpTopic | null>(null);
  const helpRequests = useRef(0);
  // The page's help is in the tools drawer while the page is shown.
  useEffect(() => {
    registerDrawer(helpDrawer(t, helpRequests.current, helpFocus));
    return () => unregisterDrawer(HELP_DRAWER_ID);
  }, [registerDrawer, unregisterDrawer, t]);
  // Registered again with a new request, so that help already open moves
  // focus to the heading too.
  function openHelp(topic: VersionHelpTopic) {
    helpFocus.current = topic;
    helpRequests.current += 1;
    registerDrawer(helpDrawer(t, helpRequests.current, helpFocus));
    openDrawer(HELP_DRAWER_ID);
  }

  // The tab is read from the URL, so a link can open one and a reload keeps
  // it. Showing another tab replaces the URL rather than adding to the
  // history, and keeps its other parameters, as the Ontology page's tabs do.
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = versionPageTab(searchParams.get("tab"));
  const showTab = useCallback(
    (next: VersionPageTab) =>
      setSearchParams(
        (params) => {
          params.set("tab", next);
          return params;
        },
        { replace: true },
      ),
    [setSearchParams],
  );

  const [read, setRead] = useState<VersionRead>({ status: "loading" });
  const [versionRead, setVersionRead] = useState({ key: 0, background: false });
  // Only the reads the user waits on (the first one, Refresh, Retry) spin Refresh.
  const [readingVersion, setReadingVersion] = useState(true);
  // A read after the first one that failed: the page keeps what it showed.
  const [rereadError, setRereadError] = useState<string | null>(null);
  // Bumped each time a read of the version settles; the next poll is scheduled from it.
  const [versionSettled, setVersionSettled] = useState(0);
  const [versionFailures, setVersionFailures] = useState(0);
  // The active version's mapping against the approved source catalog, from a
  // check of its own (see below).
  const [catalogGaps, setCatalogGaps] = useState<CatalogGaps | null>(null);

  const [deployments, setDeployments] = useState<Deployments | null>(null);
  const [deploymentsRead, setDeploymentsRead] = useState(0);
  const [deploymentsError, setDeploymentsError] = useState<string | null>(null);
  const [deploymentsSettled, setDeploymentsSettled] = useState(0);
  const [failedPolls, setFailedPolls] = useState(0);
  const [trailingPolls, setTrailingPolls] = useState(0);
  // Deployments this visit started or saw running: how they end is news.
  const [watched, setWatched] = useState<ReadonlySet<string>>(() => new Set());
  // Deployment alerts the user closed, by deployment, for this visit.
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  // The deployment that accepting the version's proposal started.
  const [accept, setAccept] = useState<OntologyDeployment | null>(null);
  const [refreshes, setRefreshes] = useState(0);

  const [deploy, setDeploy] = useState<{
    request: number;
    action: DeployAction;
  } | null>(null);
  const deployRequests = useRef(0);
  const [zip, setZip] = useState<ZipState | undefined>(undefined);
  const [downloadNews, setDownloadNews] = useState("");
  // Aborts a download still running when the page goes away, and only then.
  const zipAbort = useRef<AbortController | null>(null);

  const watch = useCallback((deploymentId: string) => {
    setWatched((w) => (w.has(deploymentId) ? w : new Set(w).add(deploymentId)));
  }, []);

  useEffect(() => {
    let cancelled = false;
    if (!versionRead.background) setReadingVersion(true);
    getOntologyVersion(apiClient, namespace, version)
      .then(
        (detail) => {
          if (cancelled) return;
          setRead({ status: "loaded", detail, fetchedAt: Date.now() });
          setRereadError(null);
          setVersionFailures(0);
          if (detail.version.status === "PUBLISHING")
            setTrailingPolls(TRAILING_POLLS);
        },
        (e: unknown) => {
          if (cancelled) return;
          if (e instanceof ApiError && e.status === 404) {
            setRead({ status: "missing" });
          } else {
            const message = errorMessage(e);
            setRead((r) =>
              r.status === "loaded" ? r : { status: "failed", message },
            );
            setRereadError(message);
          }
          setVersionFailures((n) => n + 1);
        },
      )
      .finally(() => {
        if (cancelled) return;
        setReadingVersion(false);
        setVersionSettled((n) => n + 1);
      });
    return () => {
      cancelled = true;
    };
  }, [apiClient, namespace, version, versionRead]);

  useEffect(() => {
    let cancelled = false;
    // Every page of the list carries the namespace's deployments, but Latest
    // is the newest published version, which any page can hold: the whole
    // list is read, as the Versions tab reads it.
    listOntologyVersions(apiClient, namespace)
      .then(
        (list) => {
          if (cancelled) return;
          setDeployments({
            activeVersion: list.activeVersion ?? null,
            latestDeployment: list.latestDeployment ?? null,
            servingDeployment: list.servingDeployment ?? null,
            resetAfterVersion: list.resetAfterVersion ?? null,
            headVersion: publishedHead(list.versions, list.resetAfterVersion),
          });
          if (list.latestDeployment?.status === "DEPLOYING")
            watch(list.latestDeployment.deploymentId);
          setDeploymentsError(null);
          setFailedPolls(0);
        },
        (e: unknown) => {
          if (cancelled) return;
          setDeploymentsError(errorMessage(e));
          setFailedPolls((n) => n + 1);
        },
      )
      .finally(() => {
        if (cancelled) return;
        setTrailingPolls((n) => Math.max(0, n - 1));
        setDeploymentsSettled((n) => n + 1);
      });
    return () => {
      cancelled = true;
    };
  }, [apiClient, namespace, deploymentsRead, watch]);

  const loaded = read.status === "loaded" ? read : null;
  const row = loaded?.detail.version ?? null;
  const published = row?.status === "PUBLISHED";
  const publishing = row?.status === "PUBLISHING";
  const running = deployments?.latestDeployment?.status === "DEPLOYING";

  // While the version publishes, it is read again until it is published: such
  // a read is cheap, as the engine builds the links and the impact check only
  // for a published version. Each read is scheduled once the one before
  // settled.
  useEffect(() => {
    if (!publishing || versionFailures >= MAX_FAILED_POLLS) return;
    const id = window.setTimeout(
      () => setVersionRead((r) => ({ key: r.key + 1, background: true })),
      POLL_INTERVAL_MS,
    );
    return () => window.clearTimeout(id);
  }, [publishing, versionFailures, versionSettled]);

  // The namespace's deployments are read again while one runs (live step
  // progress and the deploy button), while the version publishes and for a
  // few reads after (an accept's auto-deploy starts once it is published).
  // Failed reads keep the last answer, so they bound how long it drives the
  // poll: failed reads of the list for a running deployment, and failed reads
  // of the version for a publish, which then reads as publishing for good.
  const polling =
    (failedPolls < MAX_FAILED_POLLS &&
      (running || (publishing && versionFailures < MAX_FAILED_POLLS))) ||
    trailingPolls > 0;
  useEffect(() => {
    if (!polling) return;
    const id = window.setTimeout(
      () => setDeploymentsRead((n) => n + 1),
      POLL_INTERVAL_MS,
    );
    return () => window.clearTimeout(id);
  }, [polling, deploymentsSettled]);

  const fetchedAt = loaded?.fetchedAt ?? null;
  useEffect(() => {
    if (!published || fetchedAt === null) return;
    const id = window.setTimeout(
      () => setVersionRead((r) => ({ key: r.key + 1, background: true })),
      Math.max(0, fetchedAt + LINKS_MAX_AGE_MS - Date.now()),
    );
    return () => window.clearTimeout(id);
  }, [published, fetchedAt]);

  // The accept's deployment is named only by the proposal. It is read again
  // when another deployment becomes the latest, since the copy read while it
  // ran would otherwise stay as it was.
  const proposalId =
    row?.source === "PROPOSAL" ? (row.sourceProposalId ?? null) : null;
  const deploymentsKnown = deployments !== null;
  const latestId = deployments?.latestDeployment?.deploymentId ?? null;
  useEffect(() => {
    if (!published || !proposalId || !deploymentsKnown) return;
    let cancelled = false;
    const load = async () => {
      // It only adds a deployment to the Deployment tab, so a failed read
      // leaves that one out and nothing else.
      try {
        const proposal = await getProposal(apiClient, namespace, proposalId);
        if (cancelled) return;
        if (!proposal.auto_deploy_id) {
          // The accept records how its deploy went only seconds after the
          // version is published, and links to this page appear in between.
          // So the namespace's deployments are read a few times more: a
          // deployment the accept starts then shows, and runs the poll, with
          // no Refresh. A held deploy starts none, so it is not waited for.
          // An accept that asked for no deploy records nothing, which reads
          // the same as nothing recorded yet, so it costs those few reads.
          if (!proposal.auto_deploy_held) setTrailingPolls(TRAILING_POLLS);
          return;
        }
        const started = await getOntologyDeployment(
          apiClient,
          namespace,
          proposal.auto_deploy_id,
        );
        if (cancelled || started.version !== version) return;
        setAccept(started);
        // Running, but not yet in the list this page read: one more read of
        // the list shows it, and then it keeps the poll going.
        if (started.status === "DEPLOYING" && started.deploymentId !== latestId)
          setTrailingPolls(TRAILING_POLLS);
      } catch {
        // Left out.
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [
    apiClient,
    namespace,
    version,
    published,
    proposalId,
    deploymentsKnown,
    latestId,
    refreshes,
  ]);

  // The active version's mapping is checked against the approved source
  // catalog in a read of its own, once the page has loaded and again each
  // time the version becomes active, never by Refresh or a poll: the check
  // reads the catalog and can take seconds. Best effort: a check that fails
  // shows nothing, as the deploy dialog checks for itself.
  const pageLoaded = loaded !== null;
  const active = deployments?.activeVersion === version;
  useEffect(() => {
    if (!pageLoaded || !active) return;
    let cancelled = false;
    getOntologyVersion(apiClient, namespace, version, {
      checkCatalog: true,
    }).then(
      (detail) => {
        if (!cancelled) setCatalogGaps(detail.catalogGaps ?? null);
      },
      () => {
        if (!cancelled) setCatalogGaps(null);
      },
    );
    return () => {
      cancelled = true;
      // Found while the version was active; a later activation checks anew.
      setCatalogGaps(null);
    };
  }, [apiClient, namespace, version, pageLoaded, active]);

  useEffect(() => {
    const controller = new AbortController();
    zipAbort.current = controller;
    return () => controller.abort();
  }, []);

  function refresh() {
    setVersionRead((r) => ({ key: r.key + 1, background: false }));
    setDeploymentsRead((n) => n + 1);
    setRefreshes((n) => n + 1);
  }

  async function downloadAll() {
    const signal = zipAbort.current?.signal;
    if (!signal) return;
    setZip({ status: "running" });
    setDownloadNews("");
    try {
      const name = await downloadVersionSnapshot(
        apiClient,
        namespace,
        version,
        signal,
      );
      setZip({ status: "done", name });
      setDownloadNews(t("Downloaded {name}.", { name }));
    } catch (error) {
      if (signal.aborted) return;
      setZip({ status: "failed", error });
      setDownloadNews(
        t("Could not download {name}", {
          name: snapshotZipName(namespace, version),
        }),
      );
    }
  }

  function openDeploy(action: DeployAction) {
    deployRequests.current += 1;
    setDeploy({ request: deployRequests.current, action });
  }

  if (read.status === "loading")
    return (
      <Box textAlign="center" padding="xxl">
        <Spinner size="large" />
      </Box>
    );
  if (read.status === "missing")
    return (
      <NotFoundAlert
        namespace={namespace}
        label={t("v{version}", { version })}
      />
    );
  if (read.status === "failed")
    return (
      <Alert
        type="error"
        header={t("Could not load version details")}
        action={
          <Button
            loading={readingVersion}
            onClick={() =>
              setVersionRead((r) => ({ key: r.key + 1, background: false }))
            }
          >
            {t("Retry")}
          </Button>
        }
      >
        {read.message}
      </Alert>
    );

  const { detail } = read;
  const info = detail.version;
  const resetAfter = deployments?.resetAfterVersion ?? null;
  // The same one status as the version's row on the Versions tab.
  const status = versionRowStatus(info, deployments ?? {}, t);
  const deployButton = deployments
    ? deployButtonState(info, { ...deployments, canDeploy }, t)
    : null;
  const alerts = alertsOfVersion(
    deploymentAlerts(deployments ?? {}, watched, dismissed),
    version,
  );
  // The catalog warning is for the version the namespace serves.
  const catalogFound = active ? catalogGapsFound(catalogGaps) : null;
  const latest = deployments?.latestDeployment ?? null;
  const news = deploymentNews(
    alerts,
    latest?.version === version ? latest : null,
    resetAfter,
    t,
  );
  // When and by whom, in the Cloudscape timestamp pattern; only a published
  // version has been published.
  const publishedAt =
    published && info.createdAt
      ? formatCloudscapeTimestamp(info.createdAt, locale)
      : null;
  const publishedLine =
    publishedAt === null
      ? undefined
      : info.createdBy
        ? t("Published {time} by {user}", {
            time: publishedAt,
            user: info.createdBy,
          })
        : t("Published {time}", { time: publishedAt });

  return (
    <>
      {/* Outside the SpaceBetween, which would leave a gap for each. */}
      <LiveRegion hidden>{news}</LiveRegion>
      <LiveRegion hidden>{downloadNews}</LiveRegion>
      <SpaceBetween size="l">
        {/* The status is in the summary below, once; the breadcrumb leads
            back to the Versions tab. Refresh is the lightest action: the page
            polls while a deployment runs, and others can change it. */}
        <Header
          variant="h1"
          description={publishedLine}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button
                variant="icon"
                iconName="refresh"
                ariaLabel={t("Refresh")}
                loading={readingVersion}
                onClick={refresh}
              />
              <SnapshotDownloadButton
                version={info}
                detail={detail}
                zip={zip}
                onDownloadAll={() => void downloadAll()}
              />
              {deployButton && (
                <Button
                  disabled={!!deployButton.disabledReason}
                  disabledReason={deployButton.disabledReason}
                  onClick={() => openDeploy(deployButton.action)}
                >
                  {deployButton.label}
                </Button>
              )}
            </SpaceBetween>
          }
        >
          {t("v{version}", { version })}
        </Header>

        {rereadError && (
          <Alert
            type="error"
            header={t("Could not load version details")}
            action={
              <Button
                onClick={() =>
                  setVersionRead((r) => ({ key: r.key + 1, background: false }))
                }
              >
                {t("Retry")}
              </Button>
            }
          >
            {rereadError}
          </Alert>
        )}
        {deploymentsError && (
          <Alert
            type="error"
            header={t("Could not load deployments")}
            action={
              <Button onClick={() => setDeploymentsRead((n) => n + 1)}>
                {t("Retry")}
              </Button>
            }
          >
            {deploymentsError}
          </Alert>
        )}
        {Object.values(alerts).some(Boolean) && (
          <DeploymentAlerts
            alerts={alerts}
            canDeploy={canDeploy}
            running={running}
            activeVersion={deployments?.activeVersion ?? null}
            servingDeployment={deployments?.servingDeployment ?? null}
            onDeploy={(_version, action) => openDeploy(action)}
            onDismiss={(deploymentId) =>
              setDismissed((d) => new Set(d).add(deploymentId))
            }
          />
        )}
        {catalogFound && (
          <CatalogGapsAlert version={version} gaps={catalogFound} />
        )}
        {zip?.status === "failed" && (
          <ZipFailedAlert
            namespace={namespace}
            version={version}
            error={zip.error}
            onDismiss={() => setZip(undefined)}
          />
        )}
        {info.status === "PUBLISHING" && (
          <Alert type="info">
            {t(
              "This version is still publishing. Its changes and files appear when it is published.",
            )}
          </Alert>
        )}
        {info.status === "PUBLISH_FAILED" && (
          <Alert type="error" header={t("Publish failed")}>
            {info.error || t("No reason was recorded.")}
          </Alert>
        )}

        {/* The source is the one proposal the version was published from.
            The manifest's sourceProposals is not shown: it also lists every
            proposal of the versions this one was built on. */}
        <Container
          header={
            <Header
              variant="h2"
              info={
                <InfoLink
                  ariaLabel={t("Info about the version summary")}
                  onFollow={() => openHelp("summary")}
                />
              }
            >
              {t("Version summary")}
            </Header>
          }
        >
          <KeyValuePairs
            columns={4}
            items={[
              {
                label: t("Status"),
                value: (
                  <StatusIndicator type={status.type}>
                    {status.label}
                  </StatusIndicator>
                ),
              },
              {
                label: t("Version source"),
                value: <VersionSource namespace={namespace} version={info} />,
              },
            ]}
          />
        </Container>

        {/* The Changes tab counts its terms in its table's header. Download
            all (.zip) and its menu hold the files and their checksums. */}
        {published && (
          <Tabs
            activeTabId={tab}
            onChange={({ detail: { activeTabId } }) =>
              showTab(versionPageTab(activeTabId))
            }
            tabs={[
              {
                id: "changes",
                label: t("Changes"),
                content: (
                  <ChangesTable
                    namespace={namespace}
                    version={info}
                    detail={detail}
                  />
                ),
                // Its filter, sort and page survive a look at another tab.
                contentRenderStrategy: "lazy",
              },
              {
                id: "deployment",
                label: t("Deployment"),
                content: (
                  <DeploymentTab
                    version={version}
                    deployments={deployments}
                    accept={accept}
                    onInfo={() => openHelp("deployment")}
                  />
                ),
              },
            ]}
          />
        )}
      </SpaceBetween>

      {deploy && (
        <DeployVersionDialog
          key={deploy.request}
          apiClient={apiClient}
          namespace={namespace}
          version={version}
          action={deploy.action}
          latestVersion={deployments?.headVersion ?? null}
          running={running}
          onDismiss={() => setDeploy(null)}
          onStarted={(deploymentId) => {
            if (deploymentId) watch(deploymentId);
            setDeploy(null);
          }}
          onSettled={() => setDeploymentsRead((n) => n + 1)}
        />
      )}
    </>
  );
}
