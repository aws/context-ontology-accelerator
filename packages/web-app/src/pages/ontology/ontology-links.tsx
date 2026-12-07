// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { useNavigate } from "react-router-dom";
import Link from "@cloudscape-design/components/link";
import { useAppI18n } from "../../i18n/LocaleProvider";

/**
 * The tabs of a namespace's Ontology page that other pages link to; each has
 * its own URL, `?tab=<id>`. The page adds Reference ontologies (`ontologies`).
 */
export const ONTOLOGY_TABS = ["proposals", "versions"] as const;
export type OntologyTab = (typeof ONTOLOGY_TABS)[number];

/** The URL of a tab of the namespace's Ontology page. */
export function ontologyTabHref(namespace: string, tab: OntologyTab): string {
  return `/namespaces/${encodeURIComponent(namespace)}/ontology?tab=${tab}`;
}

/** The page of one ontology version of the namespace. */
export function versionHref(namespace: string, version: number): string {
  return `/namespaces/${encodeURIComponent(namespace)}/ontology/versions/${version}`;
}

/** The page of one of the namespace's proposals. */
export function proposalHref(namespace: string, proposalId: string): string {
  return `/namespaces/${encodeURIComponent(namespace)}/ontology/proposals/${encodeURIComponent(proposalId)}`;
}

/** The Ontology designer opened on a proposal's draft. */
export function designerHref(namespace: string, proposalId: string): string {
  return `${proposalHref(namespace, proposalId)}/designer`;
}

/** A link to a page of the app, followed without reloading it. */
export function AppLink({
  href,
  children,
}: {
  href: string;
  children: React.ReactNode;
}) {
  const navigate = useNavigate();
  return (
    <Link
      href={href}
      onFollow={(e) => {
        e.preventDefault();
        navigate(href);
      }}
    >
      {children}
    </Link>
  );
}

/** Where a message names the Versions tab; it shows as a link there. */
const VERSIONS = "{versions}";

/**
 * A message with a link to the namespace's Versions tab where its
 * `{versions}` placeholder stands. A message without one shows as it is.
 */
export function WithVersionsLink({
  text,
  namespace,
}: {
  text: string;
  namespace: string;
}) {
  const { t } = useAppI18n();
  const at = text.indexOf(VERSIONS);
  if (at < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, at)}
      <AppLink href={ontologyTabHref(namespace, "versions")}>
        {t("Ontology › Induction › Versions")}
      </AppLink>
      {text.slice(at + VERSIONS.length)}
    </>
  );
}

/** Where a message names one version; it shows as vN, linked to the version's page. */
const VERSION = "{version}";

/**
 * A message that names a version, such as the result of an accept: `version`
 * shows as vN where the `{version}` placeholder stands, as a link to the
 * version's page, and `{versions}` as a link to the Versions tab.
 */
export function WithVersionLink({
  text,
  namespace,
  version,
}: {
  text: string;
  namespace: string;
  version: number;
}) {
  const { t } = useAppI18n();
  const at = text.indexOf(VERSION);
  if (at < 0) return <WithVersionsLink text={text} namespace={namespace} />;
  return (
    <>
      <WithVersionsLink text={text.slice(0, at)} namespace={namespace} />
      <AppLink href={versionHref(namespace, version)}>
        {t("v{version}", { version })}
      </AppLink>
      <WithVersionsLink
        text={text.slice(at + VERSION.length)}
        namespace={namespace}
      />
    </>
  );
}
