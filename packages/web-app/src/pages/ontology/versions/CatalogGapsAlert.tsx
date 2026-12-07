// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import Alert from "@cloudscape-design/components/alert";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import { WithVersionLink } from "../ontology-links";
import {
  catalogGapNames,
  listNames,
  type FoundCatalogGaps,
} from "./versions-helpers";

/**
 * The warning that the active version maps tables or columns the approved
 * source catalog does not list, so the queries that read them fail. Render it
 * only for what catalogGapsFound found: it is a block of its own in the
 * page's spacing. Given a namespace, as on the Versions tab, it links the
 * version to its page.
 */
export function CatalogGapsAlert({
  version,
  gaps,
  namespace,
}: {
  version: number;
  gaps: FoundCatalogGaps;
  /** The namespace of the version's page to link to; that page itself leaves it out. */
  namespace?: string;
}) {
  const { t } = useAppI18n();
  // A missing table fails every query that reads it, so it names the header.
  const header: AppMessage =
    gaps.missingTables.length > 0
      ? "{version}, the active version, maps tables that are not in the approved source catalog"
      : "{version}, the active version, maps columns that are not in the approved source catalog";
  return (
    <Alert
      type="warning"
      header={
        namespace ? (
          <WithVersionLink
            text={t(header)}
            namespace={namespace}
            version={version}
          />
        ) : (
          t(header, { version: t("v{version}", { version }) })
        )
      }
    >
      {t(
        "Queries that read {columns} fail. Approve the source's re-scan, or re-induce the source and accept its proposal and deploy the new version, or roll back to a version that does not map them.",
        { columns: listNames(catalogGapNames(gaps), t) },
      )}
    </Alert>
  );
}
