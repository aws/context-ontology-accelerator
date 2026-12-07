// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, {
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useInView } from "react-intersection-observer";
import {
  Box,
  Button,
  Flashbar,
  Header,
  SpaceBetween,
  StatusIndicator,
} from "@cloudscape-design/components";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import { useCurrentNamespace } from "@components/NamespaceProvider";
import { useSplitPanel } from "@components/SplitPanelProvider";
import { useToolsPanel } from "@components/ToolsPanelProvider";
import {
  ChatContainer,
  ChatMessage,
  ChatErrorBoundary,
  SamplePrompts,
} from "@components/Chat";
import {
  RationalePanel,
  type RationaleFocus,
  type RationaleFocusRequest,
} from "@components/Chat/RationalePanel";
import {
  structuredSamplesFor,
  type StructuredSample,
} from "@components/Chat/SamplePrompts/structured-samples";
import type {
  ChatBubbleProps,
  EngineQualifiers,
} from "@components/Chat/ChatBubble/ChatBubble";
import { latestFinishedMessage } from "@components/Chat/RationalePanel/latest-finished";
import { usePlaygroundChatSSE } from "@api-hooks/use-playground-chat-sse";
import { PLAYGROUND_UNAVAILABLE_MESSAGE } from "@api-hooks/use-playground-stream";
import { sentQueryOf } from "@api-hooks/playground-reducer";
import { useExampleQuestions } from "@api-hooks/use-example-questions";
import type {
  ChatMessage as ChatMessageType,
  ClarificationReply,
  PlaygroundResponse,
  TraceStep,
} from "@app-types";
import { HomeHelpPanel } from "./HomeHelpPanel";
import { ONBOARDING_ICON } from "@constants/drawer-icons";
import { scrollToBottom } from "@utils/scroll";

import { buildQueryEndpoint } from "@utils/build-query-endpoint";
import { useAppI18n } from "../i18n/LocaleProvider";

/** The user-facing notice when the Playground has no query service, or none. */
export function playgroundNotice(
  queryEndpoint: string | undefined,
): typeof PLAYGROUND_UNAVAILABLE_MESSAGE | undefined {
  return queryEndpoint ? undefined : PLAYGROUND_UNAVAILABLE_MESSAGE;
}

/** Whether the user may ask now: a query service, a namespace, and nothing restoring or streaming. */
export function canAskPlayground(s: {
  queryEndpoint: string | undefined;
  namespaceId: string | undefined;
  isRestoring: boolean;
  isStreaming: boolean;
}): boolean {
  return (
    !!s.queryEndpoint && !!s.namespaceId && !s.isRestoring && !s.isStreaming
  );
}

/** The structured samples, offered in a dev build only. */
export function playgroundStructuredSamples(
  namespaceId: string,
  isDev: boolean,
): readonly StructuredSample[] {
  return isDev ? structuredSamplesFor(namespaceId) : [];
}

/** The engine's qualifiers and query language from an engine answer's metadata; nothing for other answers. */
export function engineQualifiersOf(
  metadata: Record<string, unknown> | undefined,
): { qualifiers?: EngineQualifiers; queryLanguage?: string } {
  if (!engineLabelOf(metadata) || !metadata) return {};
  const range = metadata.resolvedRange as
    | { start?: unknown; end?: unknown }
    | undefined;
  const qualifiers: EngineQualifiers = {
    ...(typeof metadata.overlap === "boolean" && {
      overlap: metadata.overlap,
    }),
    ...(typeof metadata.grain === "string" && { grain: metadata.grain }),
    ...(typeof range?.start === "string" &&
      typeof range?.end === "string" && {
        resolvedRange: { start: range.start, end: range.end },
      }),
  };
  return {
    ...(Object.keys(qualifiers).length > 0 && { qualifiers }),
    ...(typeof metadata.queryLanguage === "string" && {
      queryLanguage: metadata.queryLanguage,
    }),
  };
}

/** The engine serve names in an answer's metadata (a structured sample prompt's answer). */
/** An answer's confidence score as serve sent it: missing stays missing, never 0. */
export function confidenceOf(
  result: { confidence?: { score?: number } } | undefined,
): number | undefined {
  return result?.confidence?.score;
}

/** What the answer bubble shows for a response (exported, so the whole path is tested). */
export function bubbleResponse(
  response: PlaygroundResponse,
  restored?: boolean,
): ChatBubbleProps["response"] {
  return {
    tier: response.result?.tier ?? 0,
    confidence: confidenceOf(response.result),
    rationale: response.result?.confidence?.rationale ?? "",
    synthesizedAnswer: response.result?.synthesizedAnswer,
    resultRows: response.result?.resultRows,
    queryUsed: response.result?.queryUsed,
    sparqlGenerated: response.result?.sparqlGenerated,
    latencyMs: (response.result?.trace ?? []).reduce(
      (sum, t) => sum + t.durationMs,
      0,
    ),
    guardrailBlocked: response.result?.guardrailBlocked ?? false,
    suppressedRows: response.result?.metadata?.suppressedRows,
    trace: response.result?.trace,
    supportingContent: response.result?.supportingContent,
    graphContext: response.result?.graphContext,
    executionMode: response.result?.executionMode,
    engineLabel: engineLabelOf(response.result?.metadata),
    ...engineQualifiersOf(response.result?.metadata),
    clarification: response.result?.clarification,
    subAnswers: response.result?.subAnswers,
    sqlSources: response.result?.sqlSources,
    restored,
  };
}

export function engineLabelOf(
  metadata: Record<string, unknown> | undefined,
): string | undefined {
  const engine = metadata?.engine;
  return typeof engine === "string" && engine.length > 0 ? engine : undefined;
}

/**
 * True when serve recorded that the data source rejected a table or column name
 * (the fixed code serve emits on the trace; the engine's own text never reaches
 * the client).
 */
export function hasFederationIdentifierRejection(trace?: TraceStep[]): boolean {
  // Keyed on t2.sql.failed, which serve records only when every strategy
  // failed. A per-shot t2.sql.execute error carries the same category, but a
  // later shot can recover, so matching any step would show the line under a
  // valid answer.
  return (trace ?? []).some(
    (step) =>
      step.step === "t2.sql.failed" &&
      typeof step.detail === "object" &&
      step.detail.failureCategory === "FEDERATION_INVALID_IDENTIFIER",
  );
}

/**
 * The serve runtime now routes every question automatically, so the Playground
 * sends no execution mode and shows no mode, tier or strategy setting.
 * `deep-reasoning` stays an API pin for callers that want to force it.
 */
export const Playground: React.FC = () => {
  const { t } = useAppI18n();
  const runtimeContext = useContext(RuntimeConfigContext);
  const queryEndpoint = buildQueryEndpoint(runtimeContext);
  const { namespaceId: urlNamespaceId } = useParams<{ namespaceId: string }>();
  const { namespaceId: providerNamespaceId } = useCurrentNamespace();

  const namespaceId =
    providerNamespaceId ||
    urlNamespaceId ||
    (import.meta.env.DEV ? "demo" : "");

  useBreadcrumbTrail([{ text: t("Serve") }, { text: t("Playground") }]);

  const [inputValue, setInputValue] = useState("");
  const [selectedMessage, setSelectedMessage] = useState<
    ChatMessageType | undefined
  >();

  const { state: splitPanel, openPanel, closePanel } = useSplitPanel();
  const { registerDrawer, unregisterDrawer } = useToolsPanel();

  const {
    state,
    sessionId,
    isRestoring,
    restoreTimedOut,
    dismissRestoreWarning,
    isStreaming,
    sendQuery,
    sendClarificationReply,
    newChat,
    retryQuery,
    hasMoreHistory,
    isLoadingOlderHistory,
    requestOlderHistory,
  } = usePlaygroundChatSSE({
    queryEndpoint,
    oidcConfig: runtimeContext?.oidcConfig,
    namespaceId,
  });

  const exampleQuestions = useExampleQuestions(namespaceId);
  const structuredSamples = playgroundStructuredSamples(
    namespaceId,
    import.meta.env.DEV,
  );

  // Auto-load older history when sentinel scrolls into view.
  // onChange fires only on visibility TRANSITIONS (not while staying visible),
  // which prevents the re-trigger loop after prepend.
  const { ref: loadMoreRef } = useInView({
    threshold: 0,
    onChange: (visible) => {
      if (visible && hasMoreHistory && !isLoadingOlderHistory) {
        requestOlderHistory();
      }
    },
  });

  const chatScrollRef = useRef<HTMLDivElement>(null);

  const handleSubmit = () => {
    const query = inputValue.trim();
    if (!query || !namespaceId) return;
    sendQuery(query);
    setInputValue("");
    requestAnimationFrame(() => {
      scrollToBottom(chatScrollRef.current);
    });
  };

  const handleSamplePrompt = useCallback(
    (question: string) => {
      if (!namespaceId) return;
      sendQuery(question);
      setInputValue("");
    },
    [namespaceId, sendQuery],
  );

  // The sample sends its structured request; the answer is the engine's.
  const handleStructuredSample = useCallback(
    (sample: StructuredSample) => {
      if (!namespaceId) return;
      sendQuery(sample.question, undefined, undefined, { ...sample.request });
      setInputValue("");
    },
    [namespaceId, sendQuery],
  );

  const findUserQuery = useCallback(
    (msg: ChatMessageType): string | undefined => {
      if (!msg.replyToId) return undefined;
      const userMsg = state.messages.find((m) => m.id === msg.replyToId);
      return userMsg?.content;
    },
    [state.messages],
  );

  // A new request on every Why? or Show trace, so a panel already open for this answer still scrolls.
  const [focus, setFocus] = useState<RationaleFocusRequest>();
  // The question actually sent, which for a typed clarification answer is not the shown text.
  const findSentQuery = useCallback(
    (msg: ChatMessageType): string | undefined => {
      if (!msg.replyToId) return undefined;
      const userMsg = state.messages.find((m) => m.id === msg.replyToId);
      return userMsg ? sentQueryOf(userMsg) : undefined;
    },
    [state.messages],
  );

  const handleClarificationAnswer = useCallback(
    (reply: ClarificationReply): boolean => {
      const sent = sendClarificationReply(reply);
      if (sent) {
        requestAnimationFrame(() => {
          scrollToBottom(chatScrollRef.current);
        });
      }
      return sent;
    },
    [sendClarificationReply],
  );

  const latestFinished = latestFinishedMessage(state.messages);
  const latestFinishedId = latestFinished?.id;
  // The newest finished message the open panel has already seen, so the panel
  // moves on to a new answer but not away from an older one the user picked.
  const panelSeenLatestRef = useRef<string | undefined>(undefined);

  const handleRationaleClick = useCallback(
    (msg: ChatMessageType, section: RationaleFocus) => {
      panelSeenLatestRef.current = latestFinishedId;
      setSelectedMessage(msg);
      const query = findUserQuery(msg);
      const next = { section, request: (focus?.request ?? 0) + 1 };
      setFocus(next);
      openPanel(
        t("Rationale"),
        <RationalePanel
          message={msg}
          sessionId={sessionId}
          userQuery={query}
          focus={next}
        />,
      );
    },
    [openPanel, sessionId, findUserQuery, t, focus, latestFinishedId],
  );

  // While the panel is open, a new finished answer replaces what it shows; a
  // clarification or an error has no answer trace of its own otherwise, and the
  // panel would keep showing the previous request's rationale next to it.
  useEffect(() => {
    if (!splitPanel.isOpen || !latestFinished) return;
    if (latestFinished.id === panelSeenLatestRef.current) return;
    panelSeenLatestRef.current = latestFinished.id;
    if (latestFinished.id === selectedMessage?.id) return;
    setSelectedMessage(latestFinished);
    openPanel(
      t("Rationale"),
      <RationalePanel
        message={latestFinished}
        sessionId={sessionId}
        userQuery={findUserQuery(latestFinished)}
      />,
    );
  }, [
    splitPanel.isOpen,
    latestFinished,
    selectedMessage?.id,
    openPanel,
    sessionId,
    findUserQuery,
    t,
  ]);

  // Update the split panel content when the selected message's response arrives
  const selectedMessageId = selectedMessage?.id;
  useEffect(() => {
    if (!selectedMessageId) return;
    const updated = state.messages.find((m) => m.id === selectedMessageId);
    if (updated && updated.response && updated !== selectedMessage) {
      setSelectedMessage(updated);
      const query = findUserQuery(updated);
      openPanel(
        t("Rationale"),
        <RationalePanel
          message={updated}
          sessionId={sessionId}
          userQuery={query}
          focus={focus}
        />,
      );
    }
  }, [
    state.messages,
    selectedMessageId,
    selectedMessage,
    openPanel,
    sessionId,
    findUserQuery,
    t,
    focus,
  ]);

  useEffect(() => {
    registerDrawer({
      id: "onboarding",
      content: <HomeHelpPanel />,
      trigger: {
        iconSvg: ONBOARDING_ICON,
      },
      ariaLabels: {
        drawerName: t("Get started"),
        closeButton: t("Close Get started"),
      },
    });
    return () => {
      closePanel();
      unregisterDrawer("onboarding");
    };
  }, [registerDrawer, unregisterDrawer, closePanel, t]);

  const isReady = !isRestoring && !isStreaming && !!namespaceId;
  const canAsk = canAskPlayground({
    queryEndpoint,
    namespaceId,
    isRestoring,
    isStreaming,
  });
  const canSubmit = canAsk && inputValue.trim().length > 0;
  const notice = playgroundNotice(queryEndpoint);

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        height: "calc(100vh - 120px)",
        overflow: "hidden",
      }}
    >
      <Header
        variant="h1"
        actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Button
              variant="normal"
              onClick={newChat}
              disabled={state.messages.length === 0}
            >
              {t("New chat")}
            </Button>
          </SpaceBetween>
        }
      >
        {t("Playground")}
      </Header>

      {notice && <StatusIndicator type="warning">{t(notice)}</StatusIndicator>}
      {!namespaceId && (
        <StatusIndicator type="warning">
          {t("No namespace selected. Choose one from the top navigation.")}
        </StatusIndicator>
      )}

      <div
        style={{
          flex: 1,
          position: "relative",
          marginTop: "16px",
          minHeight: 0,
        }}
      >
        <div style={{ position: "absolute", inset: 0 }}>
          {restoreTimedOut && (
            <Flashbar
              items={[
                {
                  type: "warning",
                  content: t("Previous session history may not have loaded"),
                  dismissible: true,
                  onDismiss: dismissRestoreWarning,
                  id: "restore-timeout-warning",
                },
              ]}
            />
          )}
          <ChatContainer
            isEmpty={state.messages.length === 0 && isReady && !hasMoreHistory}
            inputValue={inputValue}
            onInputChange={setInputValue}
            onSubmit={handleSubmit}
            inputDisabled={!canAsk}
            submitDisabled={!canSubmit}
            emptyStateContent={
              <SamplePrompts
                questions={exampleQuestions}
                onSelect={handleSamplePrompt}
                structuredSamples={structuredSamples}
                onSelectStructured={handleStructuredSample}
                disabled={!canAsk}
              />
            }
          >
            {!isReady && !isStreaming && state.messages.length === 0 && (
              <Box textAlign="center" padding="l">
                <StatusIndicator type="loading">
                  {!namespaceId ? t("Connecting") : t("Restoring session")}
                </StatusIndicator>
              </Box>
            )}
            {hasMoreHistory && !isRestoring && (
              <div ref={loadMoreRef}>
                <Box
                  textAlign="center"
                  padding={{ vertical: "xs" }}
                  color="text-body-secondary"
                  fontSize="body-s"
                >
                  {isLoadingOlderHistory ? (
                    <StatusIndicator type="loading">
                      {t("Loading earlier messages")}
                    </StatusIndicator>
                  ) : (
                    <Button
                      iconName="angle-up"
                      variant="normal"
                      onClick={requestOlderHistory}
                    >
                      {t("Load earlier messages")}
                    </Button>
                  )}
                </Box>
              </div>
            )}
            <div ref={chatScrollRef} />
            {(isReady || state.messages.length > 0) &&
              state.messages.map((msg) => (
                <ChatErrorBoundary
                  key={msg.id}
                  onRetry={
                    msg.role === "assistant" && !msg.isLoading
                      ? () => retryQuery(msg)
                      : undefined
                  }
                >
                  <ChatMessage
                    role={msg.role}
                    messageId={msg.id}
                    state={
                      msg.isLoading
                        ? "loading"
                        : msg.error
                          ? "error"
                          : "success"
                    }
                    content={msg.content}
                    timestamp={msg.timestamp}
                    errorMessage={msg.error?.message}
                    errorDetails={
                      msg.error
                        ? {
                            error: msg.error.error,
                            statusCode: msg.error.statusCode,
                            requestId: msg.error.requestId,
                            details: msg.error.details,
                          }
                        : undefined
                    }
                    onRetry={
                      msg.role === "assistant" && msg.error
                        ? () => retryQuery(msg)
                        : undefined
                    }
                    originalQuestion={
                      msg.role === "assistant" ? findSentQuery(msg) : undefined
                    }
                    onClarificationAnswer={
                      msg.role === "assistant" && !msg.isRestored
                        ? handleClarificationAnswer
                        : undefined
                    }
                    clarificationDisabled={!isReady || isStreaming}
                    stage={msg.stage}
                    streamingTokens={msg.streamingTokens}
                    liveTraceSteps={msg.liveTraceSteps}
                    onRationaleClick={
                      msg.role === "assistant" &&
                      msg.response &&
                      (!msg.isRestored ||
                        (msg.response.result?.trace?.length ?? 0) > 0)
                        ? (section) => handleRationaleClick(msg, section)
                        : undefined
                    }
                    response={
                      msg.response
                        ? bubbleResponse(msg.response, msg.isRestored)
                        : undefined
                    }
                  />
                  {msg.role === "assistant" &&
                    !msg.isLoading &&
                    !msg.response?.result?.resultRows?.length &&
                    hasFederationIdentifierRejection(
                      msg.response?.result?.trace,
                    ) && (
                      <Box variant="small" color="text-status-warning">
                        {t(
                          "The data source rejected a table or column name in the generated query. Names with non-ASCII characters, punctuation, or spaces cannot be queried through this source.",
                        )}
                      </Box>
                    )}
                </ChatErrorBoundary>
              ))}
          </ChatContainer>
        </div>
      </div>
    </div>
  );
};
