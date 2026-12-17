// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The competency questions the assistant suggested in one turn, in the Chat
 * tab (a `question_suggestions` event). None is saved until the user adds it:
 * **Add** saves one as a question of the namespace, **Add all** the rest. Each
 * suggestion has an id made from its turn and place. One the namespace holds
 * already, by that id or by its text (compared as the engine compares repeats),
 * is not saved again: Add only marks it added, so an edit made to it since
 * stays and another card's copy adds nothing.
 */
import React, { useState } from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import type { ApiClient } from "@components/ApiClientProvider";
import {
  listStudioQuestions,
  putStudioQuestion,
  type StudioSuggestedQuestion,
} from "../../../services/studio";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import { errorMessage } from "./studio-helpers";
import { WITHHELD } from "./studio-messages";

/** The id a suggestion is saved under: its turn and place. */
export function suggestionQuestionId(turnId: string, index: number): string {
  return `${turnId.replace(/[^0-9A-Za-z-]/g, "-").slice(0, 60)}-${index}`;
}

/** A question's text as repeats compare: width (NFKC), case, spacing and a closing "?" aside, as the engine does. */
export function questionKey(text: string): string {
  return text
    .normalize("NFKC")
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .join(" ")
    .replace(/[? ]+$/, "");
}

/** The ids and the texts (as `questionKey` gives them) of the namespace's questions, every page. */
async function heldQuestions(
  apiClient: ApiClient,
  namespace: string,
): Promise<Set<string>> {
  const held = new Set<string>();
  let nextToken: string | undefined;
  do {
    const page = await listStudioQuestions(apiClient, namespace, {
      maxResults: 100,
      nextToken,
    });
    for (const q of page.questions) {
      held.add(`id:${q.questionId}`);
      held.add(`text:${questionKey(q.text)}`);
    }
    nextToken = page.nextToken;
  } while (nextToken);
  return held;
}

export interface SuggestedQuestionsCardProps {
  apiClient: ApiClient;
  namespace: string;
  turnId: string;
  questions: StudioSuggestedQuestion[];
  /** The caller's grant may not read what the turn wrote. */
  withheld?: boolean;
  /** The draft is read-only: the suggestions show without Add. */
  readOnly?: boolean;
  /** Questions can be saved (the draft is under review and the role may). */
  editable: boolean;
  /** Why the caller's role may not save a question. */
  deniedReason?: string;
}

export function SuggestedQuestionsCard({
  apiClient,
  namespace,
  turnId,
  questions,
  withheld = false,
  readOnly = false,
  editable,
  deniedReason,
}: SuggestedQuestionsCardProps) {
  const { t } = useAppI18n();
  const [added, setAdded] = useState<ReadonlySet<number>>(new Set());
  const [adding, setAdding] = useState<"all" | number | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function add(indexes: number[], which: "all" | number) {
    setAdding(which);
    setError(null);
    try {
      const held = await heldQuestions(apiClient, namespace);
      for (const i of indexes) {
        const q = questions[i];
        const questionId = suggestionQuestionId(turnId, i);
        const key = `text:${questionKey(q.text)}`;
        if (!held.has(`id:${questionId}`) && !held.has(key)) {
          await putStudioQuestion(
            apiClient,
            namespace,
            questionId,
            q.text,
            q.expectation || null,
          );
          held.add(key);
        }
        setAdded((done) => new Set([...done, i]));
      }
    } catch (e) {
      setError(errorMessage(e, t));
    } finally {
      setAdding(null);
    }
  }

  const left = questions.flatMap((_, i) => (added.has(i) ? [] : [i]));
  return (
    <Container
      header={
        <Header
          variant="h3"
          description={
            withheld || readOnly
              ? undefined
              : t(
                  "None is saved until you add it. Added questions appear in the Questions tab.",
                )
          }
        >
          {t("Suggested questions")}
        </Header>
      }
    >
      <SpaceBetween size="s">
        {withheld ? (
          <Box color="text-body-secondary">{t(WITHHELD)}</Box>
        ) : (
          <>
            {questions.map((q, i) => (
              <SpaceBetween key={i} size="xxs">
                <Box fontWeight="bold">{q.text}</Box>
                {q.expectation && (
                  <Box variant="small" color="text-body-secondary">
                    {t("Expected: {expectation}", {
                      expectation: q.expectation,
                    })}
                  </Box>
                )}
                {!readOnly &&
                  (added.has(i) ? (
                    <StatusIndicator type="success">
                      {t("Added to the questions")}
                    </StatusIndicator>
                  ) : (
                    <div>
                      <Button
                        ariaLabel={t('Add question "{question}"', {
                          question: q.text,
                        })}
                        disabled={!editable || adding !== null}
                        disabledReason={deniedReason}
                        loading={adding === i}
                        onClick={() => void add([i], i)}
                      >
                        {t("Add")}
                      </Button>
                    </div>
                  ))}
              </SpaceBetween>
            ))}
            {!readOnly && left.length > 1 && (
              <div>
                <Button
                  disabled={!editable || adding !== null}
                  disabledReason={deniedReason}
                  loading={adding === "all"}
                  onClick={() => void add(left, "all")}
                >
                  {t("Add all")}
                </Button>
              </div>
            )}
            {error && <StatusIndicator type="error">{error}</StatusIndicator>}
          </>
        )}
      </SpaceBetween>
    </Container>
  );
}
