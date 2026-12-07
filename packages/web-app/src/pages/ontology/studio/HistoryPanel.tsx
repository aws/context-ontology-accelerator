// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The draft's change history, newest first (``GET .../studio/history``). */
import React, { useMemo, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Icon, { type IconProps } from "@cloudscape-design/components/icon";
import List from "@cloudscape-design/components/list";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { formatCloudscapeTimestamp } from "@utils/timestamps";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import type {
  StudioHistory,
  StudioHistoryEntry,
} from "../../../services/studio";
import { historyFates } from "./studio-helpers";
import { studioMessageLines } from "./studio-messages";
import "@pages/pages.css";

/** The kinds a badge names; a plain change needs none. */
const KIND_BADGES: Partial<Record<StudioHistoryEntry["kind"], AppMessage>> = {
  open: "Opened",
  undo: "Undo",
  redo: "Redo",
  rebase: "Update",
};

/** A summary up to this many lines shows whole; a longer one shows its first lines. */
const SUMMARY_WHOLE = 3;
const SUMMARY_FIRST = 2;

type View = "effect" | "all";

/**
 * An author as a row's meta line names it: an email address by the name
 * before its @, cut short as the ellipsis says. The line's title holds the
 * whole address.
 */
export function shortAuthor(author: string): string {
  const at = author.indexOf("@");
  return at > 0 ? `${author.slice(0, at)}…` : author;
}

function kindIcon(e: StudioHistoryEntry): IconProps.Name {
  switch (e.kind) {
    case "open":
      return "file-open";
    case "undo":
      return "undo";
    case "redo":
      return "redo";
    case "rebase":
      return "refresh";
    case "apply":
      return e.source === "agent" ? "gen-ai" : "edit";
  }
}

export interface HistoryPanelProps {
  history: StudioHistory | null;
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
  /** Reads the next (older) page; offered while `history.nextToken` is set. */
  onLoadOlder: () => void;
}

export function HistoryPanel({
  history,
  loading,
  error,
  onRefresh,
  onLoadOlder,
}: HistoryPanelProps) {
  const { t, locale } = useAppI18n();
  const [view, setView] = useState<View>("effect");
  // By revision, so the entries a refresh puts on top leave it where it was.
  const [unfolded, setUnfolded] = useState<ReadonlySet<number>>(new Set());
  const fates = useMemo(() => historyFates(history?.entries ?? []), [history]);
  const entries = history?.entries ?? [];

  /** Not in effect: undone, here or by the undo of a later redo of it. */
  const isUndone = (e: StudioHistoryEntry) =>
    e.undone || fates.get(e.revision)?.kind === "undone";
  const loaded = new Set(entries.map((e) => e.revision));
  // Changes in effect: an undo or a redo entry only moves a change in or out
  // of effect, which the change's own entry notes, so both kinds are left
  // out, and so are the changes an undo took back. A redo of a change on an
  // older page, not loaded yet, stays: it is what shows that change.
  const inEffect = (e: StudioHistoryEntry) => {
    switch (e.kind) {
      case "undo":
        return false;
      case "redo":
        return e.target !== null && !loaded.has(e.target) && !isUndone(e);
      default:
        return !isUndone(e);
    }
  };
  const shown = view === "all" ? entries : entries.filter(inEffect);

  function toggleLines(revision: number) {
    setUnfolded((s) => {
      const next = new Set(s);
      if (!next.delete(revision)) next.add(revision);
      return next;
    });
  }

  function renderEntry(e: StudioHistoryEntry) {
    const undone = isUndone(e);
    const fate = fates.get(e.revision);
    const lines = studioMessageLines(t, e.summaryMessages, e.summary);
    const folds = lines.length > SUMMARY_WHOLE;
    const open = unfolded.has(e.revision);
    const visible = folds && !open ? lines.slice(0, SUMMARY_FIRST) : lines;
    const kindBadge = KIND_BADGES[e.kind];
    const author = e.author ?? t("unknown");
    const badges = [
      kindBadge && (
        <Badge key="kind" color="grey">
          {t(kindBadge)}
        </Badge>
      ),
      e.source === "agent" && (
        <Badge key="agent" color="green">
          {t("Assistant")}
        </Badge>
      ),
      // What Redo can restore, as the engine keeps it for Redo.
      (e.undone || (fate?.kind === "undone" && fate.restorable)) && (
        <Badge key="undone" color="grey">
          {t("Undone")}
        </Badge>
      ),
    ].filter(Boolean);
    const notes = [
      e.kind === "redo" &&
        e.target !== null &&
        t("Redo of revision {revision}.", { revision: e.target }),
      fate &&
        (fate.kind === "undone"
          ? t("Undone in revision {revision}.", { revision: fate.revision })
          : t("Redone in revision {revision}.", { revision: fate.revision })),
    ].filter((note): note is string => typeof note === "string");
    return {
      id: `history-${e.revision}`,
      icon: <Icon name={kindIcon(e)} variant={undone ? "subtle" : "normal"} />,
      content: (
        <Box color={undone ? "text-status-inactive" : undefined}>
          {visible.length === 1
            ? visible[0]
            : visible.length > 1 && (
                <ul className="coa-compact-list">
                  {visible.map((line, i) => (
                    <li key={i}>{line}</li>
                  ))}
                </ul>
              )}
          {folds && (
            <Button
              variant="inline-link"
              ariaExpanded={open}
              onClick={() => toggleLines(e.revision)}
            >
              {open
                ? t("Show less")
                : t("Show {count} more", {
                    count: lines.length - SUMMARY_FIRST,
                  })}
            </Button>
          )}
        </Box>
      ),
      secondaryContent: (
        <SpaceBetween size="xxs">
          <Box variant="small" color="text-body-secondary">
            <span title={author}>
              {e.at
                ? t("Revision {revision}, {author}, {time}", {
                    revision: e.revision,
                    author: shortAuthor(author),
                    time: formatCloudscapeTimestamp(e.at, locale),
                  })
                : t("Revision {revision}, {author}", {
                    revision: e.revision,
                    author: shortAuthor(author),
                  })}
            </span>
          </Box>
          {badges.length > 0 && (
            <SpaceBetween direction="horizontal" size="xxs">
              {badges}
            </SpaceBetween>
          )}
          {notes.length > 0 && (
            <Box variant="small" color="text-body-secondary">
              {notes.join(" ")}
            </Box>
          )}
          {e.rationale && (
            <Box variant="small" color="text-body-secondary">
              {e.rationale}
            </Box>
          )}
          {studioMessageLines(t, e.warningMessages, e.warnings).map(
            (warning, i) => (
              <StatusIndicator key={i} type="warning">
                {warning}
              </StatusIndicator>
            ),
          )}
        </SpaceBetween>
      ),
    };
  }

  return (
    <SpaceBetween size="m">
      <Box color="text-body-secondary">
        {t(
          "Each edit to this draft is saved as a revision, newest first. Accepting the draft publishes its latest revision as a new version.",
        )}
      </Box>
      <Container
        header={
          <Header
            variant="h2"
            // The loaded count: the history has no total, only another page.
            counter={
              history
                ? `(${entries.length}${history.nextToken ? "+" : ""})`
                : undefined
            }
            actions={
              <Button
                iconName="refresh"
                ariaLabel={t("Refresh history")}
                loading={loading}
                onClick={onRefresh}
              />
            }
          >
            {t("Change history")}
          </Header>
        }
      >
        <SpaceBetween size="s">
          {error && <Alert type="error">{error}</Alert>}
          {loading && !history && (
            <StatusIndicator type="loading">{t("Loading")}</StatusIndicator>
          )}
          {history && entries.length === 0 && (
            <Box color="text-body-secondary">{t("No revisions.")}</Box>
          )}
          {entries.length > 0 && (
            <SpaceBetween size="xxs">
              <SegmentedControl
                label={t("Entries to show")}
                selectedId={view}
                options={[
                  { id: "effect", text: t("Changes in effect") },
                  { id: "all", text: t("All entries") },
                ]}
                onChange={({ detail }) =>
                  setView(detail.selectedId === "all" ? "all" : "effect")
                }
              />
              <Box variant="small" color="text-body-secondary">
                {t(
                  "Changes in effect lists the changes the draft still has. All entries also lists undone changes and each undo and redo.",
                )}
              </Box>
              <Box variant="small" color="text-body-secondary">
                {t(
                  entries.length === 1
                    ? "Showing {shown} of {count} loaded revision"
                    : "Showing {shown} of {count} loaded revisions",
                  { shown: shown.length, count: entries.length },
                )}
              </Box>
            </SpaceBetween>
          )}
          {entries.length > 0 &&
            (shown.length === 0 ? (
              <Box color="text-body-secondary">
                {t("No changes in effect among the loaded revisions.")}
              </Box>
            ) : (
              <List
                ariaLabel={t("Change history")}
                items={shown}
                renderItem={renderEntry}
              />
            ))}
          {history?.nextToken && (
            <Button onClick={onLoadOlder} loading={loading}>
              {t("Load older revisions")}
            </Button>
          )}
        </SpaceBetween>
      </Container>
    </SpaceBetween>
  );
}
