// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useMemo, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Alert,
  Badge,
  Box,
  Button,
  ExpandableSection,
  KeyValuePairs,
  SpaceBetween,
  StatusIndicator,
  Table,
  TextContent,
} from "@cloudscape-design/components";
import type {
  TraceStep,
  SupportingContentItem,
  GraphContextItem,
  ExecutionMode,
  ClarificationReply,
  ClarificationView,
  SqlSourceView,
  SubAnswerView,
} from "@app-types";
import { LiveSteps } from "./LiveSteps";
import { EvidencePanel } from "./EvidencePanel";
import { ClarificationPrompt } from "./ClarificationPrompt";
import { CitationMarker } from "./CitationMarker";
import {
  remarkCitations,
  stripCitationTags,
  type ResolvedCitation,
} from "./citations";
import { describePlaygroundError } from "../playground-errors";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import type { AppMessage } from "../../../i18n/appMessages";
import {
  flaggedRowPositions,
  flaggedRowsTruncated,
  getShaclSummary,
} from "@components/Chat/shacl-summary";
import "../chat.css";
import { confidenceBand } from "../confidence";
import type { RationaleFocus } from "../RationalePanel/RationalePanel";

export type ChatBubbleState = "loading" | "error" | "success";

export interface EngineQualifiers {
  overlap?: boolean;
  grain?: string;
  resolvedRange?: { start: string; end: string };
}

export interface ChatBubbleProps {
  role: "user" | "assistant";
  state: ChatBubbleState;
  content: string;
  timestamp: Date;
  /** Message ID for memoization keys. */
  messageId?: string;
  response?: {
    tier: number;
    /** The answer's confidence (0-1), when serve reports one. */
    confidence?: number;
    rationale?: string;
    synthesizedAnswer?: string;
    resultRows?: Record<string, unknown>[];
    queryUsed?: string;
    sparqlGenerated?: string;
    executionMode?: ExecutionMode;
    latencyMs?: number;
    guardrailBlocked?: boolean;
    suppressedRows?: number;
    trace?: TraceStep[];
    supportingContent?: SupportingContentItem[];
    graphContext?: GraphContextItem;
    /** Our engine, when it answered (a structured sample prompt): its compiled query is shown expanded. */
    engineLabel?: string;
    /** The engine's own reading of its compiled query (SQL, SPARQL or unknown). */
    queryLanguage?: string;
    /** What the engine says about its numbers, passed through by serve unchanged. */
    qualifiers?: EngineQualifiers;
    clarification?: ClarificationView;
    subAnswers?: SubAnswerView[];
    sqlSources?: SqlSourceView[];
    /** The answer was restored from session history (no document passages kept). */
    restored?: boolean;
  };
  /** The question this answer replies to; a typed clarification answer is sent with it. */
  originalQuestion?: string;
  /** Sends a reply to the response's clarification. */
  onClarificationAnswer?: (reply: ClarificationReply) => boolean;
  /** True while another request is running, so a clarification cannot be answered yet. */
  clarificationDisabled?: boolean;
  errorMessage?: string;
  errorDetails?: {
    error: string;
    statusCode: number;
    requestId?: string;
    details?: { field: string; type: string }[];
  };
  // Streaming state
  stage?: string;
  streamingTokens?: string;
  liveTraceSteps?: TraceStep[];
  /** Callback to open the rationale panel for this message: at its confidence ("Why?") or its trace. */
  onRationaleClick?: (section: RationaleFocus) => void;
  /** Callback to retry the query when an error occurs. */
  onRetry?: () => void;
}

/** What the bubble says when Tier 1 did not answer (one constant). */
export const FALLBACK_TEXT = {
  generatedQuery:
    "No saved metric matched this question; this answer comes from a generated query.",
  relatedDocuments:
    "No saved metric matched this question; this answer comes from related documents.",
} as const satisfies Record<string, AppMessage>;

/** The fallback line for an answer's tier: Tier 2 (and 2.5) a generated query, Tier 3 related documents. */
function fallbackText(tier: number): AppMessage | null {
  if (tier >= 3) return FALLBACK_TEXT.relatedDocuments;
  if (tier >= 2) return FALLBACK_TEXT.generatedQuery;
  return null;
}

export const ChatBubble: React.FC<ChatBubbleProps> = ({
  role,
  state,
  content,
  response,
  errorMessage,
  errorDetails,
  messageId: _messageId,
  stage: _stage,
  streamingTokens: _streamingTokens,
  liveTraceSteps,
  onRationaleClick,
  onRetry,
  originalQuestion,
  onClarificationAnswer,
  clarificationDisabled,
}) => {
  const { locale, t } = useAppI18n();
  const isUser = role === "user";

  if (isUser) {
    return <Box variant="p">{content}</Box>;
  }

  if (state === "loading") {
    return <LiveSteps steps={liveTraceSteps} />;
  }

  if (state === "error") {
    if (errorDetails && errorDetails.statusCode === 400) {
      return (
        <ValidationErrorBubble
          message={errorMessage || content}
          errorDetails={errorDetails}
        />
      );
    }
    const errorText = describePlaygroundError(
      errorDetails?.error,
      errorMessage || content,
      locale,
      t,
    );
    return (
      <SpaceBetween size="xs">
        <StatusIndicator type="error">{errorText.summary}</StatusIndicator>
        {errorText.detail && (
          <Box variant="small" color="text-body-secondary">
            {errorText.detail}
          </Box>
        )}
        {onRetry && errorText.retryable && (
          <Button variant="inline-link" onClick={onRetry}>
            {t("Retry")}
          </Button>
        )}
      </SpaceBetween>
    );
  }

  if (!response) return null;

  if (response.guardrailBlocked) {
    // Render the blocked answer through Markdown inside a warning Alert.
    return (
      <Alert type="warning" statusIconAriaLabel={t("Warning")}>
        <div className="chat-answer-body">
          <TextContent>
            <Markdown remarkPlugins={[remarkGfm]}>
              {response.synthesizedAnswer || content}
            </Markdown>
          </TextContent>
        </div>
      </Alert>
    );
  }

  if (response.clarification) {
    // A follow-up instead of an answer: the options replace the prose version.
    return (
      <SpaceBetween size="xs">
        <ClarificationPrompt
          clarification={response.clarification}
          originalQuestion={originalQuestion}
          onAnswer={onClarificationAnswer}
          disabled={clarificationDisabled}
        />
        {onRationaleClick && (
          <div style={{ marginLeft: "-12px" }}>
            <Button
              variant="link"
              iconName="angle-right"
              onClick={() => onRationaleClick("trace")}
            >
              {t("Show trace")}
            </Button>
          </div>
        )}
      </SpaceBetween>
    );
  }

  const suppressedText = response.suppressedRows
    ? t(" ({count} suppressed by SQL Firewall)", {
        count: response.suppressedRows.toLocaleString(locale),
      })
    : "";

  const displayAnswer = response.synthesizedAnswer || content;

  // Opt-in SHACL denial explanation (present only when the request set
  // options.explainViolations AND validation found violations). Rendered
  // directly under the answer so a flagged result carries a plain-language
  // "why" instead of only the raw non-conforming shapes.
  const shaclSummary = getShaclSummary(response.trace ?? []);
  const shaclExplanation = shaclSummary?.explanation;
  // Developer diagnostic gate for the technical "Validation details" panel
  // (per-shape / per-constraint SHACL summary). Default OFF — this is an
  // internal diagnostic surface, not an end-user feature. A developer opts in
  // by setting VITE_SHACL_DEV_TRACE=true; anything else keeps it hidden.
  const shaclDevTrace = import.meta.env.VITE_SHACL_DEV_TRACE === "true";
  // s1 answer-faithfulness caveat: when the gate found the synthesized answer
  // contradicts the SHACL outcome (e.g. it approves an entity that failed
  // validation), warn ABOVE the answer so the reader never trusts the prose at
  // face value. This is the core unstructured-trust payload of the demo.
  const faithfulness = shaclSummary?.faithfulness;
  const answerContradicts = faithfulness?.verdict === "contradictory";

  // Which engine actually executed the SQL, read from the execute trace step's
  // engine tag (athena | redshift | jdbc). Falls back to a neutral label when the
  // tag is absent (older responses / non-SQL paths).
  const executionEngineLabel = ((): string => {
    const engineTag = (response.trace ?? [])
      .map((s) =>
        s && typeof s.detail === "object" && s.detail
          ? (s.detail as Record<string, unknown>).engine
          : undefined,
      )
      .find((e): e is string => typeof e === "string" && e.length > 0);
    switch ((engineTag ?? "").toLowerCase()) {
      case "athena":
        return "Athena";
      case "redshift":
        return "Redshift";
      case "jdbc":
        return t("the JDBC engine");
      default:
        return t("the query engine");
    }
  })();

  const engineQueryNoun =
    response.queryLanguage === "unknown"
      ? t("query")
      : response.sparqlGenerated
        ? "SPARQL"
        : "SQL";
  // The SPARQL provenance differs by mode. Standard mode's Tier-2 VKG strategy
  // emits SPARQL that Ontop compiles to SQL, so "(Tier 2)" is accurate there.
  // Deep Reasoning also emits SPARQL/SQL but through its agentic loop, not the
  // Tier-2 cascade — labelling its artifacts "(Tier 2)" mislabels them (#1166).
  // A native graph answer carries SPARQL and no SQL: it ran directly against the
  // graph source. Ontop answers carry both — the SPARQL and the SQL it compiled to.
  const isDeepReasoning = response.executionMode === "deep-reasoning";
  const sqlArtifactCaption = response.engineLabel
    ? t("The {noun} {engine} compiled and ran.", {
        noun: engineQueryNoun,
        engine: response.engineLabel,
      })
    : response.sparqlGenerated
      ? isDeepReasoning
        ? t(
            "The SPARQL and SQL Deep Reasoning generated and {engine} executed.",
            { engine: executionEngineLabel },
          )
        : response.queryUsed
          ? t(
              "The SPARQL the LLM emitted (Tier 2) and the SQL {engine} executed.",
              { engine: executionEngineLabel },
            )
          : t(
              "The SPARQL the LLM emitted (Tier 2), executed directly against the graph.",
            )
      : t("The SQL {engine} executed.", { engine: executionEngineLabel });

  const fallback = fallbackText(response.tier);
  const band = confidenceBand(response.confidence);
  return (
    <SpaceBetween size="s">
      {fallback && (
        <SpaceBetween direction="horizontal" size="xs" alignItems="center">
          <StatusIndicator type="info">{t(fallback)}</StatusIndicator>
          {band !== null && (
            <Box variant="small" color="text-body-secondary">
              {t("Confidence: {band}", { band: t(band) })}
            </Box>
          )}
          {onRationaleClick && (
            <Button
              variant="inline-link"
              onClick={() => onRationaleClick("confidence")}
            >
              {t("Why?")}
            </Button>
          )}
        </SpaceBetween>
      )}
      {response.engineLabel && (
        <Badge color="blue">{response.engineLabel}</Badge>
      )}
      {answerContradicts && (
        <Alert
          type="error"
          statusIconAriaLabel={t("Answer contradicts rule findings")}
          header={t("This answer may not be trustworthy")}
        >
          <div className="chat-answer-body">
            {faithfulness?.contradictingEntities &&
            faithfulness.contradictingEntities.length > 0
              ? t(
                  "The generated answer indicates approval, but rule validation found blocking violations on the underlying data ({entities}). Treat the stated decision with caution and review the rule findings below.",
                  {
                    entities: faithfulness.contradictingEntities.join(", "),
                  },
                )
              : t(
                  "The generated answer indicates approval, but rule validation found blocking violations on the underlying data. Treat the stated decision with caution and review the rule findings below.",
                )}
          </div>
        </Alert>
      )}
      <div className="chat-answer-body">
        <TextContent>
          <AnswerMarkdown
            text={displayAnswer}
            supportingContent={response.supportingContent}
            subAnswers={response.subAnswers}
            sqlSources={response.sqlSources}
            restored={response.restored}
          />
        </TextContent>
        {suppressedText && (
          <Box variant="span" fontSize="body-s" color="text-body-secondary">
            {suppressedText}
          </Box>
        )}
      </div>

      {shaclExplanation && (
        <Alert
          type="warning"
          statusIconAriaLabel={t("Rule explanation")}
          header={t("Why this result was flagged")}
        >
          <SpaceBetween size="xs">
            <div className="chat-answer-body">
              <TextContent>
                <Markdown remarkPlugins={[remarkGfm]}>
                  {shaclExplanation.text}
                </Markdown>
              </TextContent>
            </div>
            {shaclDevTrace && shaclExplanation.summary && (
              <ExpandableSection
                headerText={t("Validation details")}
                variant="footer"
              >
                <Box variant="small" color="text-body-secondary">
                  <i>
                    {t(
                      "Technical summary of the rules that flagged this result.",
                    )}
                  </i>
                  <div className="chat-detail-indent">
                    {shaclExplanation.summary}
                  </div>
                </Box>
              </ExpandableSection>
            )}
          </SpaceBetween>
        </Alert>
      )}

      {response.resultRows && response.resultRows.length > 0 && (
        <ResultTable
          rows={response.resultRows}
          flagged={flaggedRowPositions(response.trace ?? [])}
          moreFlagged={flaggedRowsTruncated(response.trace ?? [])}
        />
      )}

      {response.engineLabel && response.qualifiers && (
        <QualifierLine qualifiers={response.qualifiers} />
      )}

      <EvidencePanel
        supportingContent={response.supportingContent}
        graphContext={response.graphContext}
      />

      {(response.sparqlGenerated || response.queryUsed) && (
        <ExpandableSection
          headerText={t("Compiled artifacts")}
          headerDescription={sqlArtifactCaption}
          variant="footer"
          defaultExpanded={!!response.engineLabel}
        >
          <SpaceBetween size="s">
            {response.sparqlGenerated && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SPARQL
                </Box>
                <CodeBlock code={response.sparqlGenerated} />
              </Box>
            )}
            {response.queryUsed && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SQL
                </Box>
                <CodeBlock code={response.queryUsed} />
              </Box>
            )}
          </SpaceBetween>
        </ExpandableSection>
      )}

      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
        }}
      >
        {onRationaleClick ? (
          <div style={{ marginLeft: "-12px" }}>
            <Button
              variant="link"
              iconName="angle-right"
              onClick={() => onRationaleClick("trace")}
            >
              {t("Show trace")}
            </Button>
          </div>
        ) : (
          <span />
        )}
        <CopyButton content={stripCitationTags(displayAnswer)} />
      </div>
    </SpaceBetween>
  );
};

// ── Internal components ─────────────────────────────────────────────

/**
 * The answer's Markdown with its citation tags shown as numbered source
 * markers; a tag that names no source in the response is removed.
 */
function AnswerMarkdown({
  text,
  supportingContent,
  subAnswers,
  sqlSources,
  restored,
}: {
  text: string;
  supportingContent?: SupportingContentItem[];
  subAnswers?: SubAnswerView[];
  sqlSources?: SqlSourceView[];
  restored?: boolean;
}) {
  const { plugins, cited } = useMemo(() => {
    const found = new Map<string, ResolvedCitation>();
    const plugin = remarkCitations(
      { supportingContent, subAnswers, sqlSources, restored },
      (key, citation) => found.set(key, citation),
    );
    return { plugins: [remarkGfm, plugin], cited: found };
  }, [supportingContent, subAnswers, sqlSources, restored]);
  return (
    <Markdown
      remarkPlugins={plugins}
      components={{
        sup: ({ node, children, ...rest }) => {
          const key = node?.properties?.dataCite;
          const citation = typeof key === "string" ? cited.get(key) : undefined;
          return citation ? (
            <CitationMarker citation={citation} />
          ) : (
            <sup {...rest}>{children}</sup>
          );
        },
      }}
    >
      {text}
    </Markdown>
  );
}

function ValidationErrorBubble({
  message,
  errorDetails,
}: {
  message: string;
  errorDetails: {
    error: string;
    statusCode: number;
    requestId?: string;
    details?: { field: string; type: string }[];
  };
}) {
  const { t } = useAppI18n();

  return (
    <SpaceBetween size="s">
      <Badge color="red">{t("Validation error")}</Badge>
      <Alert
        type="error"
        header={`${errorDetails.statusCode} ${errorDetails.error}`}
      >
        <SpaceBetween size="s">
          <Box variant="p">{message}</Box>
          {errorDetails.details && errorDetails.details.length > 0 && (
            <KeyValuePairs
              columns={2}
              items={errorDetails.details.flatMap((d) => [
                { label: t("Field"), value: d.field },
                { label: t("Type"), value: d.type },
              ])}
            />
          )}
          <Box variant="small" color="text-body-secondary">
            {t(
              "Zero compute consumed. Boundary checks: namespace regex, query length, character allowlist.",
            )}
          </Box>
        </SpaceBetween>
      </Alert>
      {errorDetails.requestId && (
        <Box variant="small" color="text-body-secondary">
          {errorDetails.requestId}
        </Box>
      )}
    </SpaceBetween>
  );
}

function QualifierLine({ qualifiers }: { qualifiers: EngineQualifiers }) {
  const { t } = useAppI18n();
  const parts = [
    typeof qualifiers.overlap === "boolean" &&
      t("Groups overlap: {answer}", {
        answer: qualifiers.overlap ? t("yes") : t("no"),
      }),
    qualifiers.grain && t("Grain: {grain}", { grain: qualifiers.grain }),
    qualifiers.resolvedRange &&
      t("Range: {start} to {end}", {
        start: String(qualifiers.resolvedRange.start),
        end: String(qualifiers.resolvedRange.end),
      }),
  ].filter((p): p is string => typeof p === "string");
  if (parts.length === 0) return null;
  return (
    <SpaceBetween direction="horizontal" size="m">
      {parts.map((p) => (
        <Box key={p} variant="small" color="text-body-secondary">
          {p}
        </Box>
      ))}
    </SpaceBetween>
  );
}

const MAX_DISPLAY_ROWS = 50;

export function ResultTable({
  rows,
  flagged,
  moreFlagged = false,
}: {
  rows: Record<string, unknown>[];
  /** 0-based positions of the rows a rule flagged. */
  flagged: Set<number>;
  /** More rows were flagged than the positions the server listed. */
  moreFlagged?: boolean;
}) {
  const { t } = useAppI18n();
  const firstRow = rows[0];
  if (!firstRow || Object.keys(firstRow).length === 0) return null;
  const columns = Object.keys(firstRow);
  const displayRows = rows.slice(0, MAX_DISPLAY_ROWS);
  const truncated = rows.length > MAX_DISPLAY_ROWS;
  const position = new Map(displayRows.map((row, i) => [row, i]));
  const flagColumn =
    flagged.size > 0
      ? [
          {
            id: "__flagged",
            header: t("Flagged"),
            cell: (item: Record<string, unknown>) =>
              flagged.has(position.get(item) ?? -1) ? (
                <StatusIndicator
                  type="warning"
                  iconAriaLabel={t("Flagged by a rule")}
                >
                  {t("Flagged")}
                </StatusIndicator>
              ) : null,
          },
        ]
      : [];

  return (
    <SpaceBetween size="xs">
      <Table
        items={displayRows}
        columnDefinitions={[
          ...flagColumn,
          ...columns.map((col) => ({
            id: col,
            header: col
              .replace(/_/g, " ")
              .replace(/\b\w/g, (c) => c.toUpperCase()),
            cell: (item: Record<string, unknown>) => String(item[col] ?? ""),
          })),
        ]}
        variant="embedded"
        wrapLines
        stripedRows
        contentDensity="compact"
      />
      {moreFlagged && (
        <Box variant="span" fontSize="body-s" color="text-status-warning">
          {t("More rows were flagged than are marked here.")}
        </Box>
      )}
      {truncated && (
        <Box variant="span" fontSize="body-s" color="text-body-secondary">
          {t("Showing {shown} of {total} rows", {
            shown: MAX_DISPLAY_ROWS,
            total: rows.length,
          })}
        </Box>
      )}
    </SpaceBetween>
  );
}

function CodeBlock({ code }: { code: string }) {
  return (
    <Box variant="code">
      <pre className="coa-code-block">{code}</pre>
    </Box>
  );
}

function CopyButton({ content }: { content: string }) {
  const { t } = useAppI18n();
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    navigator.clipboard.writeText(content).catch(() => {
      // Silently fail if clipboard access is denied
    });
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <Button
      iconName={copied ? "status-positive" : "copy"}
      variant="icon"
      ariaLabel={t("Copy answer")}
      onClick={handleCopy}
    />
  );
}
