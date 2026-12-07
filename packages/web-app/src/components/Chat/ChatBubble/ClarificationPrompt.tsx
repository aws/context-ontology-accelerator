// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useRef, useState } from "react";
import {
  Box,
  Button,
  Input,
  SpaceBetween,
  StatusIndicator,
} from "@cloudscape-design/components";
import type { ClarificationReply, ClarificationView } from "@app-types";
import { MAX_CLARIFICATION_ANSWER_CHARS } from "@app-types";
import { useAppI18n } from "../../../i18n/LocaleProvider";

export interface ClarificationPromptProps {
  clarification: ClarificationView;
  /**
   * The question the clarification asks about. A typed answer is sent with it,
   * so the own-answer box is shown only when it is known.
   */
  originalQuestion?: string;
  /**
   * Sends the reply and returns whether it went out. Absent (for example on a
   * restored message): the options are shown, not offered.
   */
  onAnswer?: (reply: ClarificationReply) => boolean;
  /** True while another request is running or the chat is not ready. */
  disabled?: boolean;
}

/**
 * A follow-up question with its possible meanings. Choosing one sends that
 * meaning's reworded question; typing an answer sends the original question
 * with the typed text. Either way the request carries `answersClarification`,
 * so it is answered and never clarified again. Text is shown as plain text,
 * never as Markdown.
 */
export const ClarificationPrompt: React.FC<ClarificationPromptProps> = ({
  clarification,
  originalQuestion,
  onAnswer,
  disabled = false,
}) => {
  const { t } = useAppI18n();
  const [answered, setAnswered] = useState(false);
  const [refused, setRefused] = useState(false);
  const [ownAnswer, setOwnAnswer] = useState("");
  const locked = disabled || answered || !onAnswer;
  const id = clarification.clarificationId;
  const trimmed = ownAnswer.trim();
  // Code points, as the contract counts them.
  const tooLong = [...trimmed].length > MAX_CLARIFICATION_ANSWER_CHARS;

  // A ref, not only state: two clicks in the same tick both see the old state.
  const sentRef = useRef(false);
  const send = (reply: ClarificationReply) => {
    if (locked || sentRef.current || !onAnswer) return;
    sentRef.current = true;
    // Lock only once the reply actually went out; otherwise let the user try again.
    if (onAnswer(reply)) {
      setAnswered(true);
      setRefused(false);
    } else {
      sentRef.current = false;
      setRefused(true);
    }
  };

  const sendOwnAnswer = () => {
    const text = trimmed;
    if (!text || tooLong || !originalQuestion) return;
    send({
      query: originalQuestion,
      answersClarification: { id, text },
      display: text,
    });
  };

  return (
    <SpaceBetween size="s">
      <Box variant="p">{clarification.question}</Box>
      <Box variant="small" color="text-body-secondary">
        {onAnswer
          ? t("Choose what you meant, or answer in your own words.")
          : t("Possible meanings")}
      </Box>
      <div role="group" aria-label={t("Possible meanings")}>
        <SpaceBetween size="xs" direction="horizontal">
          {clarification.options.map((option) => (
            <Button
              key={option.id}
              disabled={locked}
              onClick={() =>
                send({
                  query: option.query,
                  answersClarification: { id },
                  display: option.query,
                })
              }
            >
              {option.label}
            </Button>
          ))}
        </SpaceBetween>
      </div>
      {onAnswer && originalQuestion && (
        <SpaceBetween size="xs" direction="horizontal">
          <Input
            value={ownAnswer}
            onChange={({ detail }) => setOwnAnswer(detail.value)}
            onKeyDown={({ detail }) => {
              if (detail.key === "Enter") sendOwnAnswer();
            }}
            disabled={locked}
            placeholder={t("Your own answer")}
            ariaLabel={t("Your own answer")}
          />
          <Button
            disabled={locked || !trimmed || tooLong}
            onClick={sendOwnAnswer}
          >
            {t("Send answer")}
          </Button>
        </SpaceBetween>
      )}
      {tooLong && (
        <Box variant="small" color="text-status-error">
          {t("Your answer can be at most {max} characters.", {
            max: MAX_CLARIFICATION_ANSWER_CHARS,
          })}
        </Box>
      )}
      {refused && (
        <StatusIndicator type="warning">
          {t("Your answer was not sent. Try again in a moment.")}
        </StatusIndicator>
      )}
    </SpaceBetween>
  );
};
