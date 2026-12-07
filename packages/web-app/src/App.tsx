// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useContext, useEffect, useMemo, useState } from "react";
import {
  Navigate,
  Routes,
  Route,
  useNavigate,
  useLocation,
  useParams,
} from "react-router-dom";
import AppLayout from "@cloudscape-design/components/app-layout-toolbar";
import Flashbar from "@cloudscape-design/components/flashbar";
import SideNavigation from "@cloudscape-design/components/side-navigation";
import TopNavigation, {
  type TopNavigationProps,
} from "@cloudscape-design/components/top-navigation";
import SplitPanel from "@cloudscape-design/components/split-panel";
import {
  applyMode,
  applyDensity,
  Mode,
  Density,
} from "@cloudscape-design/global-styles";
import { NamespaceList } from "./pages/NamespaceList";
import { CreateNamespace } from "./pages/CreateNamespace";
import { HomePage } from "./pages/HomePage";
import { GetNamespace } from "./pages/GetNamespace";
import { NamespacePermissions } from "./pages/NamespacePermissions";
import { TableDetail } from "./pages/TableDetail";
import { ProfilePage } from "./pages/ProfilePage";
import { Playground } from "./pages/Playground";
import { McpPage } from "./pages/McpPage";
import { TraceDetail } from "./pages/TraceDetail";
import { SourceList } from "./pages/SourceList";
import { ConnectSource } from "./pages/ConnectSource";
import { SourceDetail } from "./pages/SourceDetail";
import { OntologyPage } from "./pages/OntologyPage";
import { ProposalDetailRoute } from "./pages/ontology/induce/ProposalDetail";
import { StudioRoute } from "./pages/ontology/studio/StudioPage";
import { designerHref } from "./pages/ontology/ontology-links";
import { VersionDetailRoute } from "./pages/ontology/versions/VersionDetailPage";
import { GraphSearchPage } from "./pages/ontology/GraphSearch";
import { InducedOntologyDetailPage } from "./pages/ontology/InducedOntologyDetail";
import { OntologyClassDetailPage } from "./pages/ontology/OntologyClassDetail";
import { MetricList } from "./pages/MetricList";
import { RulesPage } from "./pages/governance/RulesPage";
import { RulesForm } from "./pages/governance/RulesForm";
import { IdentityPage } from "./pages/IdentityPage";
import { SystemHealthPage } from "./pages/SystemHealthPage";
import { MetricDetail } from "./pages/MetricDetail";
import { GraphMetricDetail } from "./pages/GraphMetricDetail";
import { EvaluateMetrics } from "./pages/EvaluateMetrics";
import {
  RuntimeConfigContext,
  evaluatePanelEnabled,
} from "@components/RuntimeContext";
import { MetricForm } from "./pages/MetricForm";
import { useUser } from "./auth";
import {
  NamespaceProvider,
  useCurrentNamespace,
} from "./components/NamespaceProvider";
import {
  SplitPanelProvider,
  useSplitPanel,
} from "@components/SplitPanelProvider";
import {
  APP_HELP_DRAWER_ID,
  INFO_ICON,
  shownDrawers,
  ToolsPanelProvider,
  useToolsPanel,
} from "@components/ToolsPanelProvider";
import type { DrawerDefinition } from "@components/ToolsPanelProvider";
import { SchemaAccessGate } from "@components/SchemaAccessGate";
import {
  BreadcrumbProvider,
  useBreadcrumbs,
  type BreadcrumbItem,
} from "@components/BreadcrumbProvider";
import { FullScreenProvider } from "@components/FullScreenProvider";
import BreadcrumbGroup from "@cloudscape-design/components/breadcrumb-group";
import type { ButtonDropdownProps } from "@cloudscape-design/components/button-dropdown";
import { PlaygroundHelpPanel } from "./pages/PlaygroundHelpPanel";
import { PageErrorBoundary } from "@components/PageErrorBoundary";
import {
  isSupported,
  useLocale,
  useAppI18n,
  LOCALE_LABELS,
  SUPPORTED_LOCALES,
} from "./i18n/LocaleProvider";
import { VersionBadge } from "@components/VersionBadge";
import { useShellLayout, useSplitPanelSize } from "./shell-layout";
import { namespaceSwitcherName } from "@utils/namespace-status";

const DARK_MODE_KEY = "scl.darkMode";
const DENSITY_KEY = "scl.densityCompact";

function readDarkMode(): boolean {
  if (typeof window === "undefined") return true;
  try {
    const stored = window.localStorage.getItem(DARK_MODE_KEY);
    return stored === null ? true : stored === "1";
  } catch {
    return true;
  }
}

function readDensity(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return window.localStorage.getItem(DENSITY_KEY) === "1";
  } catch {
    return false;
  }
}

const initialDark = readDarkMode();
const initialCompact = readDensity();
if (typeof document !== "undefined") {
  applyMode(initialDark ? Mode.Dark : Mode.Light);
  applyDensity(initialCompact ? Density.Compact : Density.Comfortable);
}

/**
 * The Ontology designer's earlier address, …/studio: a link shared before
 * the rename opens the designer, with its query string and hash.
 */
function DesignerRedirect() {
  const { namespaceId = "", proposalId = "" } = useParams();
  const { search, hash } = useLocation();
  return (
    <Navigate
      replace
      to={`${designerHref(namespaceId, proposalId)}${search}${hash}`}
    />
  );
}

export default function App() {
  return (
    <NamespaceProvider>
      <SplitPanelProvider>
        <ToolsPanelProvider>
          <BreadcrumbProvider>
            <FullScreenProvider>
              <AppShell />
            </FullScreenProvider>
          </BreadcrumbProvider>
        </ToolsPanelProvider>
      </SplitPanelProvider>
    </NamespaceProvider>
  );
}

function AppShell() {
  const navigate = useNavigate();
  const location = useLocation();
  const { user, logout } = useUser();
  const { navigationOpen, setNavigationOpen, maxContentWidth, chromeHidden } =
    useShellLayout();
  const [darkMode, setDarkMode] = useState(initialDark);
  const [densityCompact, setDensityCompact] = useState(initialCompact);
  const { locale, setLocale } = useLocale();
  const { t } = useAppI18n();
  const {
    current,
    namespaces,
    setNamespace,
    namespaceId,
    isLoading,
    unavailable,
  } = useCurrentNamespace();
  const { state: splitPanelState, closePanel } = useSplitPanel();
  const { items: breadcrumbItems } = useBreadcrumbs();
  const {
    state: toolsPanelState,
    openDrawer,
    closeDrawer,
    registerDrawer,
    unregisterDrawer,
  } = useToolsPanel();

  // The app-wide help. A page with help of its own offers that one instead
  // (see shownDrawers).
  useEffect(() => {
    registerDrawer({
      id: APP_HELP_DRAWER_ID,
      content: <PlaygroundHelpPanel />,
      trigger: { iconSvg: INFO_ICON },
      ariaLabels: {
        drawerName: t("Info"),
        // The toolbar shows its button as an icon alone: this is its only name.
        triggerButton: t("Info"),
        closeButton: t("Close info"),
      },
    });
    return () => unregisterDrawer(APP_HELP_DRAWER_ID);
  }, [registerDrawer, unregisterDrawer, t]);
  const offered = shownDrawers(toolsPanelState);
  // The position the user picked in the panel's preferences wins over the
  // one the page opened it with.
  const [chosenSplitPanelPosition, setChosenSplitPanelPosition] = useState<
    "side" | "bottom" | null
  >(null);
  const splitPanelPosition =
    chosenSplitPanelPosition ?? splitPanelState.defaultPosition ?? "side";
  const splitPanelPreferences = useMemo(
    () => ({ position: splitPanelPosition }),
    [splitPanelPosition],
  );
  const [splitPanelSize, setSplitPanelSize] =
    useSplitPanelSize(splitPanelPosition);
  const [namespaceWarning, setNamespaceWarning] = useState(false);

  // The namespace list and create routes have no "current namespace" and
  // are deliberately rendered without the namespace-scoped side-nav. Mirror
  // that in the top nav by hiding the namespace switcher utility there.
  const isNamespaceListRoute = location.pathname === "/namespaces/create";

  useEffect(() => {
    window.localStorage.setItem(DARK_MODE_KEY, darkMode ? "1" : "0");
    applyMode(darkMode ? Mode.Dark : Mode.Light);
  }, [darkMode]);

  useEffect(() => {
    window.localStorage.setItem(DENSITY_KEY, densityCompact ? "1" : "0");
    applyDensity(densityCompact ? Density.Compact : Density.Comfortable);
  }, [densityCompact]);

  const nsPath = namespaceId ? `/namespaces/${namespaceId}` : "#";
  // Off unless runtime-config.json turns on the Evaluate page.
  const showEvaluate = evaluatePanelEnabled(useContext(RuntimeConfigContext));
  const namespaceScopedNavItems = [
    {
      type: "section" as const,
      text: t("Scan"),
      items: [
        {
          type: "link" as const,
          text: t("Sources"),
          href: `${nsPath}/sources`,
        },
      ],
    },
    {
      type: "section" as const,
      text: t("Ontology"),
      items: [
        {
          type: "link" as const,
          text: t("Induction"),
          href: `${nsPath}/ontology`,
        },
        {
          type: "link" as const,
          text: t("Explorer"),
          href: `${nsPath}/ontology/graph`,
        },
      ],
    },
    {
      type: "section" as const,
      text: t("Governance"),
      items: [
        {
          type: "link" as const,
          text: t("Metrics"),
          href: `${nsPath}/metrics`,
        },
        ...(showEvaluate
          ? [
              {
                type: "link" as const,
                text: t("Evaluate metrics"),
                href: `${nsPath}/evaluate`,
              },
            ]
          : []),
        {
          type: "link" as const,
          text: t("Rules"),
          href: `${nsPath}/governance/rules`,
        },
      ],
    },
  ];

  // Flat [section, label, href] index of every left-nav link, used to derive a
  // default breadcrumb (COA › Section › Page) for pages that don't publish
  // their own richer trail via useBreadcrumbs.
  const navIndex: Array<{
    section: string | null;
    label: string;
    href: string;
  }> = [
    { section: null, label: t("Home"), href: "/" },
    ...namespaceScopedNavItems.flatMap((s) =>
      s.items.map((i) => ({ section: s.text, label: i.text, href: i.href })),
    ),
    {
      section: t("Serve"),
      label: t("Playground"),
      href: "/playground",
    },
    {
      section: t("Serve"),
      label: t("MCP Server"),
      href: "/mcp",
    },
    {
      section: t("Administration"),
      label: t("Namespaces"),
      href: "/namespaces",
    },
    {
      section: t("Administration"),
      label: t("Identity"),
      href: "/identity",
    },
    {
      section: t("Administration"),
      label: t("System Health"),
      href: "/system-health",
    },
  ];

  // Longest-prefix match of the current path against known nav hrefs, so detail
  // routes (e.g. /namespaces/:id/metrics/:id) still resolve to their nav page.
  const matchedNav = navIndex
    .filter((n) => n.href !== "#" && location.pathname.startsWith(n.href))
    .sort((a, b) => b.href.length - a.href.length)[0];

  const routeDefaultCrumbs: BreadcrumbItem[] = matchedNav
    ? [
        { text: "COA", onClick: () => navigate("/") },
        ...(matchedNav.section ? [{ text: matchedNav.section }] : []),
        {
          text: matchedNav.label,
          onClick: () => navigate(matchedNav.href),
        },
      ]
    : [{ text: "COA", onClick: () => navigate("/") }];

  // A page's own published trail wins; otherwise fall back to the route default.
  const effectiveCrumbs =
    breadcrumbItems.length > 0 ? breadcrumbItems : routeDefaultCrumbs;

  // Cloudscape's TopNavigation re-measures itself (and can loop into React's
  // "maximum update depth" guard) whenever the `utilities` prop changes
  // identity. Keep the array stable across AppShell re-renders.
  const topNavUtilities: TopNavigationProps["utilities"] = useMemo(
    () => [
      ...(isNamespaceListRoute
        ? []
        : [
            {
              type: "menu-dropdown" as const,
              text: t("Namespace: {name}", {
                name: namespaceSwitcherName(
                  { isLoading, current, unavailable },
                  t,
                ),
              }),
              ariaLabel: t("Namespace switcher"),
              title: t("Namespace"),
              onItemClick: ({ detail }: { detail: { id: string } }) =>
                setNamespace(detail.id),
              items:
                namespaces.length > 0
                  ? [...namespaces]
                      .sort((a, b) =>
                        (a.displayName ?? a.name ?? "").localeCompare(
                          b.displayName ?? b.name ?? "",
                          undefined,
                          { sensitivity: "base" },
                        ),
                      )
                      .map((n) => ({
                        id: n.namespaceId!,
                        text: n.displayName ?? n.name ?? "",
                      }))
                  : [
                      {
                        id: "none",
                        text: t("No namespaces — create one first"),
                        disabled: true,
                      },
                    ],
            },
          ]),
      {
        type: "button",
        iconSvg: React.createElement(
          "svg",
          { viewBox: "0 0 16 16", xmlns: "http://www.w3.org/2000/svg" },
          React.createElement("circle", {
            cx: 8,
            cy: 8,
            r: 5.5,
            fill: "none",
            stroke: "currentColor",
            strokeWidth: 1.5,
          }),
          React.createElement("path", {
            d: "M8 2.5v11A5.5 5.5 0 0 1 8 2.5z",
            fill: "currentColor",
          }),
        ),
        ariaLabel: darkMode
          ? t("Switch to light mode")
          : t("Switch to dark mode"),
        title: darkMode ? t("Light mode") : t("Dark mode"),
        onClick: () => {
          const next = !darkMode;
          setDarkMode(next);
          applyMode(next ? Mode.Dark : Mode.Light);
        },
      },
      {
        type: "menu-dropdown",
        iconName: "settings",
        ariaLabel: t("Settings"),
        title: t("Settings"),
        onItemClick: ({ detail }) => {
          if (detail.id === "theme") {
            setDarkMode((prev) => !prev);
          } else if (detail.id === "density") {
            setDensityCompact((prev) => !prev);
          } else if (detail.id.startsWith("locale-")) {
            const requested = detail.id.slice("locale-".length);
            if (isSupported(requested)) setLocale(requested);
          }
        },
        items: [
          {
            id: "density",
            text: densityCompact
              ? t("Switch to comfortable density")
              : t("Switch to compact density"),
          },
          {
            id: "theme",
            text: darkMode
              ? t("Switch to light mode")
              : t("Switch to dark mode"),
          },
          {
            id: "language",
            text: t("Language"),
            items: SUPPORTED_LOCALES.map(
              (l): ButtonDropdownProps.Item => ({
                id: `locale-${l}`,
                // Each language names itself, so these labels are
                // deliberately not translated.
                text: LOCALE_LABELS[l],
                iconName: l === locale ? "check" : undefined,
                disabled: l === locale,
              }),
            ),
          },
        ],
      },
      {
        type: "menu-dropdown",
        text: user?.email || "",
        iconName: "user-profile",
        ariaLabel: t("User menu"),
        items: [
          { id: "profile", text: t("Profile") },
          { id: "signout", text: t("Sign out") },
        ],
        onItemClick: ({ detail }) => {
          if (detail.id === "profile") {
            navigate("/profile");
          } else if (detail.id === "signout") {
            logout().catch((err) => console.error("Logout failed:", err));
          }
        },
      },
    ],
    [
      isNamespaceListRoute,
      isLoading,
      current,
      unavailable,
      namespaces,
      setNamespace,
      darkMode,
      densityCompact,
      locale,
      setLocale,
      // `t` closes over the active locale's bundle, so the memo must recompute
      // when it changes — otherwise the top nav keeps the previous language's
      // labels after a switch.
      t,
      user?.email,
      navigate,
      logout,
    ],
  );

  // A full-screen page keeps its place in the layout (so nothing remounts),
  // while the chrome around it is hidden, also from the tab order and the
  // accessibility tree.
  return (
    <>
      <div
        id="top-nav"
        style={{
          position: "sticky",
          top: 0,
          zIndex: 1001,
          display: chromeHidden ? "none" : undefined,
        }}
      >
        <TopNavigation
          identity={{
            href: "/",
            title: "Context Ontology Accelerator",
            logo: { src: "/aws-logo-white.svg", alt: "COA" },
            onFollow: (e) => {
              e.preventDefault();
              navigate("/");
            },
          }}
          utilities={topNavUtilities}
        />
      </div>
      <AppLayout
        headerSelector="#top-nav"
        maxContentWidth={maxContentWidth}
        disableContentPaddings={chromeHidden}
        breadcrumbs={
          chromeHidden ? undefined : (
            <BreadcrumbGroup
              ariaLabel={t("Breadcrumbs")}
              // Encode each crumb's index in its href so the click handler can
              // resolve back to the source item and run its onClick action.
              items={effectiveCrumbs.map((b, i) => ({
                text: b.text,
                href: `#${i}`,
              }))}
              onClick={(e) => {
                e.preventDefault();
                const idx = Number(e.detail.href.replace("#", ""));
                effectiveCrumbs[idx]?.onClick?.();
              }}
            />
          )
        }
        notifications={
          namespaceWarning && !chromeHidden ? (
            <Flashbar
              items={[
                {
                  type: "warning",
                  content: t("Please select or create a namespace first."),
                  dismissible: true,
                  onDismiss: () => setNamespaceWarning(false),
                  id: "ns-warning",
                },
              ]}
            />
          ) : undefined
        }
        splitPanel={
          splitPanelState.isOpen && splitPanelState.content && !chromeHidden ? (
            <SplitPanel
              header={splitPanelState.header}
              headerActions={splitPanelState.headerActions}
            >
              {splitPanelState.content}
            </SplitPanel>
          ) : undefined
        }
        splitPanelOpen={splitPanelState.isOpen}
        onSplitPanelToggle={() => closePanel()}
        splitPanelSize={splitPanelSize}
        onSplitPanelResize={({ detail }) => setSplitPanelSize(detail.size)}
        splitPanelPreferences={splitPanelPreferences}
        onSplitPanelPreferencesChange={({ detail }) =>
          setChosenSplitPanelPosition(detail.position)
        }
        navigation={
          <SideNavigation
            activeHref={location.pathname}
            header={{ href: "/", text: "Context Ontology Accelerator" }}
            items={[
              { type: "link", text: t("Home"), href: "/" },
              ...namespaceScopedNavItems,
              {
                type: "section",
                text: t("Serve"),
                items: [
                  {
                    type: "link",
                    text: t("Playground"),
                    href: "/playground",
                  },
                  {
                    type: "link",
                    text: "MCP Server",
                    href: "/mcp",
                  },
                ],
              },
              { type: "divider" },
              {
                type: "section",
                text: t("Administration"),
                items: [
                  {
                    type: "link",
                    text: t("Namespaces"),
                    href: "/namespaces",
                  },
                  { type: "link", text: t("Identity"), href: "/identity" },
                  {
                    type: "link",
                    text: t("System Health"),
                    href: "/system-health",
                  },
                ],
              },
            ]}
            onFollow={(e) => {
              e.preventDefault();
              if (e.detail.href.startsWith("#")) {
                setNamespaceWarning(true);
                navigate("/namespaces");
              } else {
                setNamespaceWarning(false);
                navigate(e.detail.href);
              }
            }}
          />
        }
        navigationHide={chromeHidden}
        navigationOpen={navigationOpen}
        onNavigationChange={({ detail }) => setNavigationOpen(detail.open)}
        toolsHide
        // The drawers stay in full screen, so a page's Info link still opens
        // its help there. Their buttons are then all the layout's toolbar
        // holds: it has no menu button or breadcrumbs to show.
        drawers={offered.drawers.map((d: DrawerDefinition) => ({
          id: d.id,
          content: d.content,
          trigger: d.trigger,
          ariaLabels: d.ariaLabels,
        }))}
        activeDrawerId={offered.activeDrawerId}
        onDrawerChange={({ detail }) => {
          if (detail.activeDrawerId) openDrawer(detail.activeDrawerId);
          else closeDrawer();
        }}
        content={
          <PageErrorBoundary>
            <Routes>
              <Route path="/" element={<HomePage />} />
              <Route path="/namespaces" element={<NamespaceList />} />
              <Route path="/namespaces/create" element={<CreateNamespace />} />
              <Route
                path="/namespaces/:namespaceId"
                element={<GetNamespace />}
              />
              <Route
                path="/namespaces/:namespaceId/permissions"
                element={<NamespacePermissions />}
              />
              <Route
                path="/namespaces/:namespaceId/sources"
                element={
                  <SchemaAccessGate kind="source">
                    <SourceList />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/sources/connect"
                element={<ConnectSource />}
              />
              <Route
                path="/namespaces/:namespaceId/sources/:sourceId"
                element={
                  <SchemaAccessGate kind="source">
                    <SourceDetail />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/sources/:dataSourceId/tables/:tableId"
                element={
                  <SchemaAccessGate kind="source">
                    <TableDetail />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/ontology"
                element={
                  <SchemaAccessGate kind="ontology">
                    <OntologyPage />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/ontology/proposals/:proposalId"
                element={
                  <SchemaAccessGate kind="ontology">
                    <ProposalDetailRoute />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/ontology/proposals/:proposalId/designer"
                element={
                  <SchemaAccessGate kind="ontology">
                    <StudioRoute />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/ontology/proposals/:proposalId/studio"
                element={<DesignerRedirect />}
              />
              <Route
                path="/namespaces/:namespaceId/ontology/versions/:version"
                element={
                  <SchemaAccessGate kind="ontology">
                    <VersionDetailRoute />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/ontology/graph"
                element={
                  <SchemaAccessGate kind="ontology">
                    <GraphSearchPage />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/ontology/induced"
                element={
                  <SchemaAccessGate kind="ontology">
                    <InducedOntologyDetailPage />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/ontology/induced/class"
                element={
                  <SchemaAccessGate kind="ontology">
                    <OntologyClassDetailPage />
                  </SchemaAccessGate>
                }
              />
              <Route
                path="/namespaces/:namespaceId/metrics"
                element={<MetricList />}
              />
              <Route
                path="/namespaces/:namespaceId/governance/rules"
                element={<RulesPage />}
              />
              <Route
                path="/namespaces/:namespaceId/governance/rules/new"
                element={<RulesForm />}
              />
              <Route
                path="/namespaces/:namespaceId/governance/rules/:ruleId/edit"
                element={<RulesForm />}
              />
              <Route
                path="/namespaces/:namespaceId/metrics/create"
                element={<MetricForm />}
              />
              <Route
                path="/namespaces/:namespaceId/metrics/:metricName"
                element={<MetricDetail />}
              />
              <Route
                path="/namespaces/:namespaceId/metrics/:metricName/edit"
                element={<MetricForm />}
              />
              <Route
                path="/namespaces/:namespaceId/graph-metrics/:segmentId"
                element={<GraphMetricDetail />}
              />
              <Route
                path="/namespaces/:namespaceId/graph-metrics/:segmentId/edit"
                element={<MetricForm />}
              />
              {showEvaluate && (
                <Route
                  path="/namespaces/:namespaceId/evaluate"
                  element={<EvaluateMetrics />}
                />
              )}
              <Route path="/identity" element={<IdentityPage />} />
              <Route path="/system-health" element={<SystemHealthPage />} />
              <Route path="/profile" element={<ProfilePage />} />
              <Route path="/playground" element={<Playground />} />
              <Route path="/mcp" element={<McpPage />} />
              <Route
                path="/playground/trace/:sessionId/:requestId"
                element={<TraceDetail />}
              />
            </Routes>
          </PageErrorBoundary>
        }
      />
      {!chromeHidden && <VersionBadge />}
    </>
  );
}
