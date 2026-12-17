// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Parts of a version's page: the table of the terms it changed, the Download
 * all (.zip) button with each file in its menu, and the alert that says why a
 * Download all (.zip) failed.
 */
import React, { useMemo, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge, { type BadgeProps } from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ButtonDropdown from "@cloudscape-design/components/button-dropdown";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import Header from "@cloudscape-design/components/header";
import Pagination from "@cloudscape-design/components/pagination";
import Popover from "@cloudscape-design/components/popover";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table, { type TableProps } from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import { useCollection } from "@cloudscape-design/collection-hooks";
import { matchesFilteringText } from "@utils/collection-filter";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import type {
  OntologyVersion,
  OntologyVersionDetail,
} from "../../../services/ontology-engine";
import { WithVersionLink } from "../ontology-links";
import { SnapshotFileError, snapshotZipName } from "./snapshot-zip";
import "./versions.css";
import {
  byChange,
  byKind,
  CHANGE_TYPES,
  formatBytes,
  shortIris,
  TERM_KINDS,
  versionChanges,
  type ChangeType,
  type TermKind,
  type VersionChange,
} from "./versions-helpers";

/** A Download all (.zip) of one version: running, or how the last one ended. */
export type ZipState =
  | { status: "running" }
  | { status: "failed"; error: unknown }
  | { status: "done"; name: string };

const CHANGES_PAGE_SIZE = 20;

const CHANGE_BADGE: Record<
  ChangeType,
  { label: AppMessage; color: NonNullable<BadgeProps["color"]> }
> = {
  added: { label: "Added", color: "green" },
  removed: { label: "Removed", color: "red" },
  changed: { label: "Changed", color: "blue" },
};
const KIND_LABEL: Record<TermKind, AppMessage> = {
  class: "Class",
  relationship: "Relationship",
  attribute: "Attribute",
};
const KIND_FILTER_LABEL: Record<TermKind, AppMessage> = {
  class: "Classes",
  relationship: "Relationships",
  attribute: "Attributes",
};
/** The change filter lists additions first, as people say it. */
const CHANGE_FILTER_ORDER: readonly ChangeType[] = [
  "added",
  "removed",
  "changed",
];
const ALL = "all";

function countBy<K extends string>(
  rows: readonly VersionChange[],
  key: (row: VersionChange) => K,
): Partial<Record<K, number>> {
  const counts: Partial<Record<K, number>> = {};
  for (const row of rows) counts[key(row)] = (counts[key(row)] ?? 0) + 1;
  return counts;
}

/** Why the last Download all (.zip) failed, naming the file when one did. */
function zipFailure(error: unknown, t: AppTranslate): string {
  if (error instanceof SnapshotFileError) {
    const { file, problem } = error;
    switch (problem.kind) {
      case "status":
        return t("Could not download {file}: {reason}", {
          file,
          reason: `HTTP ${problem.status}`,
        });
      case "network":
        return t("Could not download {file}: {reason}", {
          file,
          reason: problem.message,
        });
      case "size":
        return t(
          "{file} has {received} bytes, but the manifest lists {expected}.",
          { file, received: problem.received, expected: problem.expected },
        );
      case "checksum":
        return t("{file} does not match the SHA-256 in the manifest.", {
          file,
        });
    }
  }
  return t("Could not prepare the download: {reason}", {
    reason: error instanceof Error ? error.message : String(error),
  });
}

/**
 * Every term a published version added, removed or changed, headed by the
 * version they are compared with, which links to its page. Its filter, sort
 * and page survive the page's polls while it stays mounted.
 */
export function ChangesTable({
  namespace,
  version,
  detail,
}: {
  namespace: string;
  version: OntologyVersion;
  detail: OntologyVersionDetail;
}) {
  const { t } = useAppI18n();
  const all = useMemo(() => versionChanges(detail.diff), [detail]);
  // Each IRI by the end that tells it from the others of the table.
  const shown = useMemo(() => shortIris(all.map((row) => row.iri)), [all]);
  const shownIri = (iri: string) => shown.get(iri) ?? iri;
  const [change, setChange] = useState<ChangeType | null>(null);
  const [kind, setKind] = useState<TermKind | null>(null);
  const parent = version.parentVersion ?? null;
  const {
    items,
    actions,
    collectionProps,
    filterProps,
    paginationProps,
    filteredItemsCount,
  } = useCollection(all, {
    filtering: {
      // What the row shows, in the reader's language, besides its own values.
      filteringFunction: (row, text) =>
        (change === null || row.change === change) &&
        (kind === null || row.kind === kind) &&
        matchesFilteringText(row, text, [
          t(CHANGE_BADGE[row.change].label),
          t(KIND_LABEL[row.kind]),
          shownIri(row.iri),
        ]),
      empty: (
        <Box textAlign="center" color="inherit">
          {parent !== null
            ? t("No changes compared with v{version}.", { version: parent })
            : t("No changes")}
        </Box>
      ),
      noMatch: (
        <Box textAlign="center" color="inherit">
          <SpaceBetween size="xs">
            <Box variant="strong" color="inherit">
              {t("No matches")}
            </Box>
            <Box color="inherit">{t("No changes match the filter.")}</Box>
            <Button
              onClick={() => {
                actions.setFiltering("");
                setChange(null);
                setKind(null);
              }}
            >
              {t("Clear filter")}
            </Button>
          </SpaceBetween>
        </Box>
      ),
    },
    sorting: {},
    pagination: { pageSize: CHANGES_PAGE_SIZE },
  });

  const changeCounts = countBy(all, (row) => row.change);
  const kindCounts = countBy(all, (row) => row.kind);
  const changeOptions = [
    { value: ALL, label: t("All changes"), labelTag: String(all.length) },
    ...CHANGE_FILTER_ORDER.map((c) => ({
      value: c,
      label: t(CHANGE_BADGE[c].label),
      labelTag: String(changeCounts[c] ?? 0),
    })),
  ];
  const kindOptions = [
    { value: ALL, label: t("All kinds"), labelTag: String(all.length) },
    ...TERM_KINDS.map((k) => ({
      value: k,
      label: t(KIND_FILTER_LABEL[k]),
      labelTag: String(kindCounts[k] ?? 0),
    })),
  ];
  const filtered = !!filterProps.filteringText || !!change || !!kind;

  const columnDefinitions: TableProps.ColumnDefinition<VersionChange>[] = [
    {
      id: "change",
      header: t("Change"),
      cell: (row) => (
        <Badge color={CHANGE_BADGE[row.change].color}>
          {t(CHANGE_BADGE[row.change].label)}
        </Badge>
      ),
      sortingComparator: byChange,
    },
    {
      id: "kind",
      header: t("Kind"),
      cell: (row) => t(KIND_LABEL[row.kind]),
      sortingComparator: byKind,
    },
    {
      id: "name",
      header: t("Name"),
      cell: (row) => row.name,
      sortingField: "name",
      isRowHeader: true,
    },
    {
      id: "iri",
      header: t("IRI"),
      // A long IRI by its end, which tells it from the others: the whole IRI
      // is its tooltip, opens from it by keyboard or touch too, and is what
      // Copy IRI copies.
      cell: (row) => {
        const end = shownIri(row.iri);
        return (
          <CopyToClipboard
            variant="inline"
            textToCopy={row.iri}
            textToDisplay={
              end === row.iri ? (
                row.iri
              ) : (
                <span title={row.iri}>
                  <Popover
                    triggerType="text"
                    dismissButton={false}
                    size="large"
                    renderWithPortal
                    content={<span className="coa-version-iri">{row.iri}</span>}
                  >
                    {end}
                  </Popover>
                </span>
              )
            }
            copyButtonAriaLabel={t("Copy IRI")}
            copySuccessText={t("IRI copied")}
            copyErrorText={t("Failed to copy IRI")}
          />
        );
      },
      // In the order the column shows.
      sortingComparator: (a, b) =>
        shownIri(a.iri).localeCompare(shownIri(b.iri)) ||
        a.iri.localeCompare(b.iri),
    },
  ];

  return (
    <Table<VersionChange>
      {...collectionProps}
      variant="container"
      wrapLines
      items={items}
      trackBy={(row) => `${row.change}|${row.kind}|${row.iri}`}
      columnDefinitions={columnDefinitions}
      header={
        <Header
          variant="h2"
          counter={
            filtered
              ? `(${filteredItemsCount ?? 0}/${all.length})`
              : `(${all.length})`
          }
        >
          {parent !== null ? (
            <WithVersionLink
              text={t("Changes from {version}")}
              namespace={namespace}
              version={parent}
            />
          ) : (
            t("First version: every term is added")
          )}
        </Header>
      }
      filter={
        <SpaceBetween direction="horizontal" size="xs">
          <TextFilter
            {...filterProps}
            filteringPlaceholder={t("Find changes")}
            filteringAriaLabel={t("Filter changes")}
            filteringClearAriaLabel={t("Clear")}
            countText={t("{count} matches", { count: filteredItemsCount ?? 0 })}
          />
          <Select
            ariaLabel={t("Filter by change")}
            options={changeOptions}
            selectedOption={
              changeOptions.find((o) => o.value === (change ?? ALL)) ??
              changeOptions[0]
            }
            onChange={({ detail: { selectedOption } }) => {
              setChange(
                CHANGE_TYPES.find((c) => c === selectedOption.value) ?? null,
              );
              actions.setCurrentPage(1);
            }}
          />
          <Select
            ariaLabel={t("Filter by kind")}
            options={kindOptions}
            selectedOption={
              kindOptions.find((o) => o.value === (kind ?? ALL)) ??
              kindOptions[0]
            }
            onChange={({ detail: { selectedOption } }) => {
              setKind(
                TERM_KINDS.find((k) => k === selectedOption.value) ?? null,
              );
              actions.setCurrentPage(1);
            }}
          />
        </SpaceBetween>
      }
      pagination={<Pagination {...paginationProps} />}
    />
  );
}

/**
 * Download all (.zip), with each file on its own in the menu next to it. Only
 * a published version has files; `detail` holds their links.
 */
export function SnapshotDownloadButton({
  version,
  detail,
  zip,
  onDownloadAll,
}: {
  version: OntologyVersion;
  detail: OntologyVersionDetail;
  zip?: ZipState;
  onDownloadAll: () => void;
}) {
  const { t } = useAppI18n();
  const unavailable =
    version.status !== "PUBLISHED"
      ? t("Only a published version has files to download.")
      : undefined;
  const files = Object.entries(detail.manifest.files ?? {}).sort(([a], [b]) =>
    a < b ? -1 : a > b ? 1 : 0,
  );
  return (
    <ButtonDropdown
      variant="normal"
      ariaLabel={t("Download one file")}
      disabled={!!unavailable}
      disabledReason={unavailable}
      items={files.map(([file, { bytes }]) => ({
        id: file,
        text: file,
        labelTag: formatBytes(bytes),
        href: detail.downloadUrls[file],
        external: true,
        externalIconAriaLabel: t("Opens in a new tab"),
      }))}
      mainAction={{
        text: t("Download all (.zip)"),
        iconName: "download",
        loading: zip?.status === "running",
        loadingText: t("Preparing download"),
        disabled: !!unavailable,
        disabledReason: unavailable,
        onClick: onDownloadAll,
      }}
    />
  );
}

/** Why the last Download all (.zip) of a version failed, and what still works. */
export function ZipFailedAlert({
  namespace,
  version,
  error,
  onDismiss,
}: {
  namespace: string;
  version: number;
  error: unknown;
  onDismiss: () => void;
}) {
  const { t } = useAppI18n();
  return (
    <Alert
      type="error"
      dismissible
      onDismiss={onDismiss}
      header={t("Could not download {name}", {
        name: snapshotZipName(namespace, version),
      })}
    >
      <SpaceBetween size="xxs">
        <Box color="inherit">{zipFailure(error, t)}</Box>
        <Box color="inherit">
          {t(
            "You can still download each file from the menu next to Download all (.zip).",
          )}
        </Box>
      </SpaceBetween>
    </Alert>
  );
}
