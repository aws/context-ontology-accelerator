// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Ontology Versions tab: published versions, which one is served (Active) and
 * which one the next version starts from (Latest), the deployments to follow
 * or finish, and whether the active version maps tables or columns the
 * approved source catalog lacks. Each version's number links to its page,
 * which deploys it, and its change counts to that page's Changes tab; the
 * tab's help is in the app's tools drawer.
 */
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import LiveRegion from "@cloudscape-design/components/live-region";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { useCanManageOntology } from "@api-hooks/use-can-manage-ontology";
import {
  INFO_ICON,
  useToolsPanel,
  type DrawerDefinition,
} from "@components/ToolsPanelProvider";
import { formatCloudscapeTimestamp } from "@utils/timestamps";
import type { ApiClient } from "@components/ApiClientProvider";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import {
  getOntologyVersion,
  listOntologyVersions,
  type CatalogGaps,
  type OntologyVersion,
  type OntologyVersionList,
} from "../../../services/ontology-engine";
import { AppLink, versionHref, WithVersionLink } from "../ontology-links";
import { CatalogGapsAlert } from "./CatalogGapsAlert";
import { DeploymentAlerts } from "./DeploymentAlerts";
import { DeployVersionDialog } from "./DeployVersionDialog";
import { VersionsHelpPanel } from "./VersionsHelpPanel";
import {
  catalogGapsFound,
  changesSummary,
  deploymentAlerts,
  deploymentNews,
  linksToChanges,
  publishedHead,
  versionRowStatus,
  versionTabHref,
  type DeployAction,
} from "./versions-helpers";

const POLL_INTERVAL_MS = 3000;
/**
 * Polls to keep making after the last PUBLISHING version is published: an
 * accept's auto-deploy writes its DEPLOYING row a few seconds later (it first
 * parses the snapshot and runs the impact check), and that must not end polling.
 */
const TRAILING_POLLS = 4;
/**
 * Failed list fetches in a row after which the last answer (a running deployment,
 * a publishing version) stops driving the poll; the next success resumes it.
 */
const MAX_FAILED_POLLS = 4;
/** The tools drawer that holds this tab's help, while the tab is shown. */
const HELP_DRAWER_ID = "versions-help";

function errorMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function isPublishing(list: OntologyVersionList): boolean {
  return list.versions.some((v) => v.status === "PUBLISHING");
}

/**
 * The tab's help, as the app's tools drawer takes it: the page's own help, so
 * it takes the place of the app-wide help, under its icon.
 */
function helpDrawer(
  t: AppTranslate,
  focusRequest: number,
  focusTarget: React.MutableRefObject<boolean>,
): DrawerDefinition {
  return {
    id: HELP_DRAWER_ID,
    content: (
      <VersionsHelpPanel
        focusRequest={focusRequest}
        focusTarget={focusTarget}
      />
    ),
    trigger: { iconSvg: INFO_ICON },
    ariaLabels: {
      drawerName: t("Versions help"),
      // The toolbar shows its button as an icon alone: this is its only name.
      triggerButton: t("Versions help"),
      closeButton: t("Close versions help"),
    },
  };
}

/**
 * The two versions that matter, as Lambda shows an alias and $LATEST: Active,
 * which the namespace serves, and Latest, which the next version starts from.
 * After a rollback they differ, and the next version still starts from Latest.
 * A namespace accepted before versions serves an ontology that is no version
 * yet, and has no Latest.
 */
function VersionPointers({
  namespace,
  active,
  latest,
  unversioned,
}: {
  namespace: string;
  active: number | null;
  latest: number | null;
  unversioned: boolean;
}) {
  const { t } = useAppI18n();
  return (
    <Container>
      <KeyValuePairs
        columns={2}
        items={[
          {
            label: t("Active"),
            value:
              active === null ? (
                unversioned ? (
                  t(
                    "The ontology accepted before versions (recorded as v1 by the next accept)",
                  )
                ) : (
                  t("None (nothing is served)")
                )
              ) : (
                <WithVersionLink
                  text={t("{version} (served)")}
                  namespace={namespace}
                  version={active}
                />
              ),
          },
          ...(unversioned
            ? []
            : [
                {
                  label: t("Latest"),
                  value:
                    latest === null ? (
                      t("None (the next version starts a new history)")
                    ) : (
                      <WithVersionLink
                        text={t(
                          "{version} (the next version starts from here)",
                        )}
                        namespace={namespace}
                        version={latest}
                      />
                    ),
                },
              ]),
        ]}
      />
    </Container>
  );
}

interface VersionsTabProps {
  apiClient: ApiClient;
  namespace?: string;
}

/**
 * Keyed by namespace, so switching namespaces starts from scratch: no rows or
 * deploy dialog of the previous namespace survive (nothing of it can be
 * deployed against the new one), and its in-flight answers are dropped.
 */
export function VersionsTab(props: VersionsTabProps) {
  return <NamespaceVersions key={props.namespace ?? ""} {...props} />;
}

function NamespaceVersions({ apiClient, namespace }: VersionsTabProps) {
  const { t, locale } = useAppI18n();
  // A role that only reads (a platform viewer) is not offered a deploy the API would refuse it.
  const canDeploy = useCanManageOntology(namespace);
  const { registerDrawer, unregisterDrawer, openDrawer } = useToolsPanel();
  // Whether the Info link asked for the focus, until the help moved it to
  // its heading.
  const helpFocus = useRef(false);
  const helpRequests = useRef(0);
  // The tab's help is in the tools drawer while the tab is shown.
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
  const [data, setData] = useState<OntologyVersionList | null>(null);
  // Only loads the user waits on (the first one, Refresh) set this; background
  // polls leave the Refresh button alone.
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState({ key: 0, background: false });
  // Bumped each time a list fetch settles; the next poll is scheduled from it.
  const [settled, setSettled] = useState(0);
  const [trailingPolls, setTrailingPolls] = useState(0);
  const [failedPolls, setFailedPolls] = useState(0);
  // Deployments this visit started or saw running: how they end is news.
  const [watched, setWatched] = useState<ReadonlySet<string>>(() => new Set());
  // Deployment alerts the user closed, by deployment, for this visit.
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  // The deploy dialog an alert opened; each opening is a new request.
  const [deploy, setDeploy] = useState<{
    request: number;
    version: number;
    action: DeployAction;
  } | null>(null);
  const deployRequests = useRef(0);

  const watch = useCallback((deploymentId: string) => {
    setWatched((w) => (w.has(deploymentId) ? w : new Set(w).add(deploymentId)));
  }, []);

  useEffect(() => {
    if (!namespace) return;
    let cancelled = false;
    if (!reload.background) setLoading(true);
    const load = async () => {
      try {
        const list = await listOntologyVersions(apiClient, namespace);
        if (cancelled) return;
        setData(list);
        if (list.latestDeployment?.status === "DEPLOYING")
          watch(list.latestDeployment.deploymentId);
        setLoadError(null);
        setFailedPolls(0);
        setTrailingPolls((n) =>
          isPublishing(list) ? TRAILING_POLLS : Math.max(0, n - 1),
        );
      } catch (e) {
        if (cancelled) return;
        setLoadError(errorMessage(e));
        setFailedPolls((n) => n + 1);
        setTrailingPolls((n) => Math.max(0, n - 1));
      }
      if (cancelled) return;
      setLoading(false);
      setSettled((n) => n + 1);
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [apiClient, namespace, reload, watch]);

  const running = data?.latestDeployment?.status === "DEPLOYING";
  // Poll while a deployment runs (live step progress), while a version is still
  // publishing and for a few polls after (an accept's auto-deploy starts once it
  // is published). Each poll is scheduled only after the previous fetch settled,
  // so a backend slower than the interval still gets its answer applied. Failed
  // fetches keep the last answer, so they bound how long it drives the poll.
  const polling =
    (failedPolls < MAX_FAILED_POLLS &&
      (running || (!!data && isPublishing(data)))) ||
    trailingPolls > 0;
  useEffect(() => {
    if (!namespace || !polling) return;
    const id = window.setTimeout(
      () => setReload((r) => ({ key: r.key + 1, background: true })),
      POLL_INTERVAL_MS,
    );
    return () => window.clearTimeout(id);
  }, [namespace, polling, settled]);

  const active = data?.activeVersion ?? null;
  // The active version's mapping against the approved source catalog: checked
  // when the tab loads and when another version becomes active, never by a
  // poll, as the check reads the catalog. Best effort: a check that fails
  // shows nothing.
  const [activeGaps, setActiveGaps] = useState<{
    version: number;
    gaps: CatalogGaps | null;
  } | null>(null);
  useEffect(() => {
    if (!namespace || active === null) return;
    let cancelled = false;
    getOntologyVersion(apiClient, namespace, active, {
      checkCatalog: true,
    }).then(
      (detail) => {
        if (!cancelled)
          setActiveGaps({ version: active, gaps: detail.catalogGaps ?? null });
      },
      () => {
        if (!cancelled) setActiveGaps({ version: active, gaps: null });
      },
    );
    return () => {
      cancelled = true;
    };
  }, [apiClient, namespace, active]);
  const activeCatalogGaps =
    activeGaps && activeGaps.version === active
      ? catalogGapsFound(activeGaps.gaps)
      : null;
  // Accepted before versions: served, though no version exists until its next accept.
  const unversioned =
    data?.servesUnversionedOntology === true && data.versions.length === 0;
  // Not `latest`: an attempt that failed before its swap leaves an earlier partial one in place.
  const serving = data?.servingDeployment ?? null;
  const resetAfter = data?.resetAfterVersion ?? null;
  const deployments = useMemo(
    () => ({
      latestDeployment: data?.latestDeployment ?? null,
      servingDeployment: data?.servingDeployment ?? null,
      resetAfterVersion: data?.resetAfterVersion ?? null,
    }),
    [data],
  );
  const alerts = deploymentAlerts(deployments, watched, dismissed);
  // Latest: the version the next publish starts from. After a rollback, or
  // before a new version is deployed, the active version is older.
  const head = data ? publishedHead(data.versions, resetAfter) : null;
  const statusContext = {
    ...deployments,
    activeVersion: active,
    headVersion: head,
  };
  // The basics first, for someone new to the tab: what creates a version,
  // which one answers use and what a rollback is. The help has the rest.
  const tableDescription = [
    t(
      "Accepting a proposal publishes a new version. Edits in the Ontology designer, deploys and rollbacks never create one. Deploying a version makes it live: it is marked Active, and answers use it. Rolling back deploys an older version and does not undo changes to your data or infrastructure.",
    ),
    canDeploy
      ? null
      : t("Your role on this namespace cannot deploy or roll back versions."),
    active === null && resetAfter !== null
      ? t(
          "Nothing is served: the ontology was deleted, so its versions are retired.",
        )
      : null,
  ]
    .filter((line) => line !== null)
    .join(" ");

  return (
    <>
      {/* Outside the SpaceBetween, which would leave a gap for each. */}
      <LiveRegion hidden>
        {deploymentNews(alerts, deployments.latestDeployment, resetAfter, t)}
      </LiveRegion>
      <SpaceBetween size="l">
        {loadError && (
          <Alert type="error" header={t("Could not load versions")}>
            {loadError}
          </Alert>
        )}

        {Object.values(alerts).some(Boolean) && (
          <DeploymentAlerts
            alerts={alerts}
            canDeploy={canDeploy}
            running={running}
            activeVersion={active}
            servingDeployment={serving}
            onDeploy={(version, action) => {
              deployRequests.current += 1;
              setDeploy({ request: deployRequests.current, version, action });
            }}
            onDismiss={(deploymentId) =>
              setDismissed((d) => new Set(d).add(deploymentId))
            }
          />
        )}

        {namespace && active !== null && activeCatalogGaps && (
          <CatalogGapsAlert
            version={active}
            gaps={activeCatalogGaps}
            namespace={namespace}
          />
        )}

        {namespace && (!!data?.versions.length || unversioned) && (
          <VersionPointers
            namespace={namespace}
            active={active}
            latest={head}
            unversioned={unversioned}
          />
        )}

        <Table<OntologyVersion>
          loading={loading && !data}
          loadingText={t("Loading versions")}
          items={data?.versions ?? []}
          trackBy="version"
          empty={
            <Box textAlign="center">
              {unversioned
                ? t(
                    "No versions yet. This namespace serves an ontology accepted before versions. The next accept, or opening a proposal in the Ontology designer, records it as v1.",
                  )
                : t(
                    "No versions yet. Accepting a proposal publishes version 1.",
                  )}
            </Box>
          }
          header={
            <Header
              counter={`(${data?.versions.length ?? 0})`}
              info={
                <Link
                  variant="info"
                  ariaLabel={t("Info about versions")}
                  onFollow={openHelp}
                >
                  {t("Info")}
                </Link>
              }
              description={tableDescription}
              actions={
                <Button
                  iconName="refresh"
                  loading={loading}
                  onClick={() =>
                    setReload((r) => ({ key: r.key + 1, background: false }))
                  }
                >
                  {t("Refresh")}
                </Button>
              }
            >
              {t("Versions")}
            </Header>
          }
          columnDefinitions={[
            {
              id: "version",
              header: t("Version"),
              isRowHeader: true,
              cell: (v) => (
                <AppLink href={versionHref(namespace ?? "", v.version)}>
                  v{v.version}
                </AppLink>
              ),
            },
            {
              id: "status",
              header: t("Status"),
              // One status a row: Active and Latest are statuses, not badges.
              cell: (v) => {
                const status = versionRowStatus(v, statusContext, t);
                return (
                  <StatusIndicator type={status.type}>
                    {status.label}
                  </StatusIndicator>
                );
              },
            },
            {
              id: "changes",
              header: t("Changes from base version"),
              // The counts lead to the changes they count, on the Changes tab
              // of the version's page.
              cell: (v) =>
                linksToChanges(v) ? (
                  <AppLink
                    href={versionTabHref(namespace ?? "", v.version, "changes")}
                  >
                    {changesSummary(v, t)}
                  </AppLink>
                ) : (
                  changesSummary(v, t)
                ),
            },
            {
              id: "published",
              header: t("Published"),
              cell: (v) => (
                <>
                  <Box>{formatCloudscapeTimestamp(v.createdAt, locale)}</Box>
                  {v.createdBy && (
                    <Box variant="small" color="text-body-secondary">
                      {t("by {user}", { user: v.createdBy })}
                    </Box>
                  )}
                </>
              ),
            },
          ]}
        />
      </SpaceBetween>

      {deploy && namespace && (
        <DeployVersionDialog
          key={deploy.request}
          apiClient={apiClient}
          namespace={namespace}
          version={deploy.version}
          action={deploy.action}
          latestVersion={head}
          running={running}
          onDismiss={() => setDeploy(null)}
          onStarted={(deploymentId) => {
            if (deploymentId) watch(deploymentId);
            setDeploy(null);
          }}
          onSettled={() =>
            setReload((r) => ({ key: r.key + 1, background: true }))
          }
        />
      )}
    </>
  );
}
