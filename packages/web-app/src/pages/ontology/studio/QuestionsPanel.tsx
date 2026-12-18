// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The Questions tab of the Ontology designer: the namespace's competency
 * questions, which every draft shares. **Check** asks the assistant to decide,
 * with a query on this draft, whether the draft answers a question; the verdict
 * comes back on the question, in one plain sentence with the assistant's
 * reasoning behind it, and the work shows in the Chat tab. A check on another
 * proposal's draft shows only as the last result there. **Run on database**
 * runs the check's query on the database, which has the rows a draft does
 * not, and **View suggested change** shows in the chat the change set a check
 * that could not express the question proposed. **Suggest questions** asks
 * the assistant for some from the draft and the documents; they show in the
 * Chat tab, where the user adds the ones they want. The help panel says what
 * each verdict means.
 */
import React, { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ButtonDropdown from "@cloudscape-design/components/button-dropdown";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator, {
  type StatusIndicatorProps,
} from "@cloudscape-design/components/status-indicator";
import Textarea from "@cloudscape-design/components/textarea";
import type { ApiClient } from "@components/ApiClientProvider";
import {
  checkStudioQuestion,
  deleteStudioQuestion,
  isTurnInProgress,
  listStudioQuestions,
  newQuestionId,
  putStudioQuestion,
  suggestStudioQuestions,
  type StudioQuestion,
  type StudioQuestionStatus,
} from "../../../services/studio";
import type { AppMessage } from "../../../i18n/appMessages";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import { errorMessage } from "./studio-helpers";
import { WITHHELD } from "./studio-messages";

/** The longest question and expectation the engine takes. */
export const MAX_QUESTION = 1000;
export const MAX_EXPECTATION = 500;

const VERDICTS: Record<
  StudioQuestionStatus,
  { label: AppMessage; type: StatusIndicatorProps.Type }
> = {
  answerable: { label: "Can answer", type: "success" },
  expressible: { label: "Can express, no data", type: "info" },
  not_expressible: { label: "Can't express yet", type: "error" },
};

/**
 * The plain sentence the result of a check on this draft starts with: what
 * the revision it checked can do with the question. An answerable verdict
 * always has rows: the engine stores one whose query returns none as
 * expressible.
 */
function resultSentence(
  check: NonNullable<StudioQuestion["lastCheck"]>,
  t: AppTranslate,
): string {
  const values = { revision: check.revision, count: check.rowCount };
  switch (check.status) {
    // A query that matched more rows than a query returns has the cap as its count.
    case "answerable":
      return t(
        check.truncated
          ? "Revision {revision} of this draft can answer it: the query returns more than {count} rows."
          : check.rowCount === 1
            ? "Revision {revision} of this draft can answer it: the query returns {count} row."
            : "Revision {revision} of this draft can answer it: the query returns {count} rows.",
        values,
      );
    case "expressible":
      return t(
        "Revision {revision} of this draft can express it, but the query finds no data.",
        values,
      );
    case "not_expressible":
      return t(
        "Revision {revision} of this draft can't express it yet.",
        values,
      );
  }
}

export interface QuestionsPanelProps {
  apiClient: ApiClient;
  namespace: string;
  proposalId: string;
  /** Questions can be saved and checked (the draft is under review). */
  editable: boolean;
  /**
   * The draft is read-only (its proposal left review): the questions show
   * with their verdicts, without the buttons that check or change them.
   */
  readOnly?: boolean;
  /**
   * Why the caller's role may not save, delete or check a question: set, the
   * buttons say so.
   */
  deniedReason?: string;
  /** A check or a suggestion started: show the chat, where the assistant works on it. */
  onChecking: () => void;
  /** Open a question's query in the query console. */
  onOpenQuery: (query: string) => void;
  /** Run a question's query on the database, in the query console. */
  onRunOnDatabase: (query: string) => void;
  /** Show the change set a check suggested, in the chat. */
  onViewChangeSet: (changeSetId: string) => void;
  /**
   * The panel is on screen. It stays mounted while another tab is, and lists
   * the questions again when it is shown again: a check stores its verdict
   * on the question meanwhile.
   */
  active?: boolean;
}

interface Editing {
  questionId: string | null;
  text: string;
  expectation: string;
}

function QuestionForm({
  editing,
  saving,
  busy,
  onChange,
  onSave,
  onCancel,
}: {
  editing: Editing;
  /** This form's question is being saved. */
  saving: boolean;
  /** A save runs, this form's or another's: one at a time. */
  busy: boolean;
  onChange: (next: Editing) => void;
  onSave: () => void;
  onCancel?: () => void;
}) {
  const { t } = useAppI18n();
  const tooLong =
    editing.text.length > MAX_QUESTION ||
    editing.expectation.length > MAX_EXPECTATION;
  return (
    <SpaceBetween size="xs">
      <FormField label={t("Question")}>
        <Textarea
          value={editing.text}
          rows={2}
          placeholder={t("A question this ontology must be able to answer")}
          invalid={editing.text.length > MAX_QUESTION}
          onChange={({ detail }) =>
            onChange({ ...editing, text: detail.value })
          }
        />
      </FormField>
      <FormField label={t("Expected answer (optional)")}>
        <Input
          value={editing.expectation}
          placeholder={t("What a correct answer contains")}
          invalid={editing.expectation.length > MAX_EXPECTATION}
          onChange={({ detail }) =>
            onChange({ ...editing, expectation: detail.value })
          }
        />
      </FormField>
      <SpaceBetween direction="horizontal" size="xs">
        <Button
          variant="primary"
          loading={saving}
          // The form that saves keeps its button focusable: loading, not disabled.
          disabled={(busy && !saving) || !editing.text.trim() || tooLong}
          onClick={onSave}
        >
          {editing.questionId ? t("Save") : t("Add question")}
        </Button>
        {onCancel && (
          <Button variant="link" onClick={onCancel}>
            {t("Cancel")}
          </Button>
        )}
      </SpaceBetween>
    </SpaceBetween>
  );
}

const EMPTY: Editing = { questionId: null, text: "", expectation: "" };
/** What `saving` holds while the form that adds a question saves. */
const ADDING = "";

export function QuestionsPanel({
  apiClient,
  namespace,
  proposalId,
  editable,
  readOnly = false,
  deniedReason,
  onChecking,
  onOpenQuery,
  onRunOnDatabase,
  onViewChangeSet,
  active = true,
}: QuestionsPanelProps) {
  const { t } = useAppI18n();
  const [questions, setQuestions] = useState<StudioQuestion[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // A request that failed is an error; a check refused for a turn still
  // running is not.
  const [notice, setNotice] = useState<{
    type: "info" | "error";
    text: string;
  } | null>(null);
  const [adding, setAdding] = useState<Editing>(EMPTY);
  const [editing, setEditing] = useState<Editing | null>(null);
  // The form being saved: a question's id, or ADDING for the form that adds
  // one. One save at a time; the ref turns a second click away before the
  // page draws again.
  const [saving, setSaving] = useState<string | null>(null);
  const inFlight = useRef(false);
  const [checking, setChecking] = useState<string | null>(null);
  const [suggesting, setSuggesting] = useState(false);
  // Every draft shares a question and its deletion cannot be undone, so a
  // Delete waits for a confirmation; then the id of the one being deleted.
  const [confirming, setConfirming] = useState<StudioQuestion | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const load = useCallback(async () => {
    try {
      const listed: StudioQuestion[] = [];
      let nextToken: string | undefined;
      do {
        const page = await listStudioQuestions(apiClient, namespace, {
          maxResults: 100,
          nextToken,
        });
        listed.push(...page.questions);
        nextToken = page.nextToken;
      } while (nextToken);
      if (mounted.current) {
        setQuestions(listed);
        setError(null);
      }
    } catch (e) {
      if (mounted.current) setError(errorMessage(e, t));
    }
  }, [apiClient, namespace, t]);

  useEffect(() => {
    if (active) void load();
  }, [load, active]);

  const canEdit = (q: StudioQuestion) => editable && deleting !== q.questionId;
  const canDelete = editable && deleting === null;

  async function save(form: Editing, done: () => void) {
    if (inFlight.current) return;
    inFlight.current = true;
    setSaving(form.questionId ?? ADDING);
    setNotice(null);
    try {
      const saved = await putStudioQuestion(
        apiClient,
        namespace,
        form.questionId ?? newQuestionId(),
        form.text.trim(),
        form.expectation.trim() || null,
      );
      if (!mounted.current) return;
      setQuestions((all) => {
        const list = all ?? [];
        return list.some((q) => q.questionId === saved.questionId)
          ? list.map((q) => (q.questionId === saved.questionId ? saved : q))
          : [...list, saved];
      });
      done();
    } catch (e) {
      if (mounted.current)
        setNotice({ type: "error", text: errorMessage(e, t) });
    } finally {
      inFlight.current = false;
      if (mounted.current) setSaving(null);
    }
  }

  async function remove(q: StudioQuestion) {
    setConfirming(null);
    setDeleting(q.questionId);
    setNotice(null);
    try {
      await deleteStudioQuestion(apiClient, namespace, q.questionId);
      if (mounted.current)
        setQuestions((all) =>
          (all ?? []).filter((x) => x.questionId !== q.questionId),
        );
    } catch (e) {
      if (mounted.current)
        setNotice({ type: "error", text: errorMessage(e, t) });
    } finally {
      if (mounted.current) setDeleting(null);
    }
  }

  async function check(q: StudioQuestion) {
    setChecking(q.questionId);
    setNotice(null);
    try {
      await checkStudioQuestion(apiClient, namespace, proposalId, q.questionId);
      onChecking();
    } catch (e) {
      if (mounted.current)
        setNotice(
          isTurnInProgress(e)
            ? {
                type: "info",
                text: t(
                  "The assistant is still working on another message; check again when it is done.",
                ),
              }
            : { type: "error", text: errorMessage(e, t) },
        );
    } finally {
      if (mounted.current) setChecking(null);
    }
  }

  async function suggest() {
    setSuggesting(true);
    setNotice(null);
    try {
      await suggestStudioQuestions(apiClient, namespace, proposalId);
      onChecking();
    } catch (e) {
      if (mounted.current)
        setNotice(
          isTurnInProgress(e)
            ? {
                type: "info",
                text: t(
                  "The assistant is still working on another message; ask for suggestions again when it is done.",
                ),
              }
            : { type: "error", text: errorMessage(e, t) },
        );
    } finally {
      if (mounted.current) setSuggesting(false);
    }
  }

  return (
    <SpaceBetween size="m">
      <Box color="text-body-secondary">
        {readOnly
          ? t(
              "Competency questions are what this ontology must be able to answer. Every draft in the namespace shares them.",
            )
          : t(
              "Competency questions are what this ontology must be able to answer. Every draft in the namespace shares them. Choose Check to have the assistant test a question against this draft. It reports whether the draft can answer it, can express it but finds no data, or can't express it yet.",
            )}
      </Box>
      {error && <Alert type="error">{error}</Alert>}
      {notice && (
        <Alert type={notice.type} dismissible onDismiss={() => setNotice(null)}>
          {notice.text}
        </Alert>
      )}
      {questions === null && !error && <Spinner />}
      {/* Where questions can be saved and checked, the empty list says how to
          start with the form below it. Elsewhere there is no form, so it only
          says that there is no question. */}
      {questions?.length === 0 && (
        <Box color="text-body-secondary">
          {editable
            ? t(
                "Write a question below and choose Add question, or choose Suggest questions to have the assistant suggest some from this draft and the documents. Then choose Check to test one against this draft.",
              )
            : t("No questions yet.")}
        </Box>
      )}
      {/* The assistant reads the draft and the documents, never the
          database's rows, and shows its questions in the Chat tab. */}
      {!readOnly && questions !== null && (
        <div>
          <Button
            variant={questions.length === 0 ? "primary" : "normal"}
            disabled={!editable || suggesting || checking !== null}
            disabledReason={deniedReason}
            loading={suggesting}
            onClick={() => void suggest()}
          >
            {t("Suggest questions")}
          </Button>
        </div>
      )}
      {questions?.map((q) => {
        const lastQuery = q.lastCheck?.query;
        // A check on another proposal's draft is not this draft's result:
        // only its verdict shows, as the last one elsewhere.
        const here = q.lastCheck?.proposalId === proposalId;
        const suggested =
          here && q.lastCheck?.status === "not_expressible"
            ? q.lastCheck.changeSetId
            : undefined;
        // An edit form shows only while questions can be saved: once the
        // draft turns read-only (an accept), the card is back.
        return editing?.questionId === q.questionId && editable && !readOnly ? (
          <Container key={q.questionId}>
            <QuestionForm
              editing={editing}
              saving={saving === q.questionId}
              busy={saving !== null}
              onChange={setEditing}
              // Closes this question's form: another may have opened meanwhile.
              onSave={() =>
                void save(editing, () =>
                  setEditing((open) =>
                    open?.questionId === q.questionId ? null : open,
                  ),
                )
              }
              onCancel={() => setEditing(null)}
            />
          </Container>
        ) : (
          <Container key={q.questionId}>
            <SpaceBetween size="xs">
              <SpaceBetween
                direction="horizontal"
                size="xs"
                alignItems="center"
              >
                {q.lastCheck && here ? (
                  <StatusIndicator type={VERDICTS[q.lastCheck.status].type}>
                    {t(VERDICTS[q.lastCheck.status].label)}
                  </StatusIndicator>
                ) : q.lastCheck ? (
                  <StatusIndicator type="not-started">
                    {t(
                      "Not checked on this draft (last result on another draft: {result})",
                      { result: t(VERDICTS[q.lastCheck.status].label) },
                    )}
                  </StatusIndicator>
                ) : (
                  <StatusIndicator type="not-started">
                    {t("Not checked")}
                  </StatusIndicator>
                )}
                <Box fontWeight="bold">{q.text}</Box>
              </SpaceBetween>
              {q.expectation && (
                <Box variant="small" color="text-body-secondary">
                  {t("Expected: {expectation}", {
                    expectation: q.expectation,
                  })}
                </Box>
              )}
              {q.lastCheck && here && (
                <Box>{resultSentence(q.lastCheck, t)}</Box>
              )}
              {/* Why the query and the reasoning are missing stays in sight. */}
              {q.lastCheck?.withheld && (
                <Box variant="small" color="text-body-secondary">
                  {t(WITHHELD)}
                </Box>
              )}
              {q.lastCheck?.explanation && (
                <ExpandableSection
                  variant="footer"
                  headerText={t("Show reasoning")}
                  headerAriaLabel={t(
                    'Show reasoning for question "{question}"',
                    { question: q.text },
                  )}
                >
                  <Box variant="small" color="text-body-secondary">
                    {q.lastCheck.explanation}
                  </Box>
                </ExpandableSection>
              )}
              {/* Every card has the same buttons: their names say which
                  question each one acts on. A read-only draft has only the
                  one that reads. */}
              <SpaceBetween direction="horizontal" size="xs">
                {!readOnly && (
                  <Button
                    variant="primary"
                    ariaLabel={t('Check question "{question}"', {
                      question: q.text,
                    })}
                    disabled={
                      !editable ||
                      checking !== null ||
                      suggesting ||
                      deleting === q.questionId
                    }
                    disabledReason={deniedReason}
                    loading={checking === q.questionId}
                    onClick={() => void check(q)}
                  >
                    {t("Check")}
                  </Button>
                )}
                {lastQuery && (
                  <Button
                    variant="link"
                    ariaLabel={t('Open query of question "{question}"', {
                      question: q.text,
                    })}
                    onClick={() => onOpenQuery(lastQuery)}
                  >
                    {t("Open query")}
                  </Button>
                )}
                {/* The draft holds no data rows; the database does. */}
                {lastQuery && (
                  <Button
                    variant="link"
                    ariaLabel={t(
                      'Run query of question "{question}" on the database',
                      { question: q.text },
                    )}
                    onClick={() => onRunOnDatabase(lastQuery)}
                  >
                    {t("Run on database")}
                  </Button>
                )}
                {suggested && (
                  <Button
                    variant="link"
                    ariaLabel={t(
                      'View the change suggested for question "{question}"',
                      { question: q.text },
                    )}
                    onClick={() => onViewChangeSet(suggested)}
                  >
                    {t("View suggested change")}
                  </Button>
                )}
                {!readOnly && (
                  <ButtonDropdown
                    variant="icon"
                    ariaLabel={t('More actions for question "{question}"', {
                      question: q.text,
                    })}
                    disabled={!editable}
                    disabledReason={deniedReason}
                    loading={deleting === q.questionId}
                    expandToViewport
                    // A trigger that is disabled with a reason, or loading,
                    // still takes the arrow keys and Enter: each item is off
                    // on its own, and a choice of one that is off is ignored.
                    items={[
                      { id: "edit", text: t("Edit"), disabled: !canEdit(q) },
                      // One deletion at a time.
                      { id: "delete", text: t("Delete"), disabled: !canDelete },
                    ]}
                    onItemClick={({ detail }) => {
                      if (detail.id === "edit" && canEdit(q))
                        setEditing({
                          questionId: q.questionId,
                          text: q.text,
                          expectation: q.expectation ?? "",
                        });
                      else if (detail.id === "delete" && canDelete)
                        setConfirming(q);
                    }}
                  />
                )}
              </SpaceBetween>
            </SpaceBetween>
          </Container>
        );
      })}
      {editable && (
        <Container>
          <QuestionForm
            editing={adding}
            saving={saving === ADDING}
            busy={saving !== null}
            onChange={setAdding}
            onSave={() => void save(adding, () => setAdding(EMPTY))}
          />
        </Container>
      )}
      {confirming && (
        <Modal
          visible
          onDismiss={() => setConfirming(null)}
          header={t("Delete question?")}
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="link" onClick={() => setConfirming(null)}>
                  {t("Cancel")}
                </Button>
                <Button
                  variant="primary"
                  onClick={() => void remove(confirming)}
                >
                  {t("Delete")}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="s">
            <Box fontWeight="bold">{confirming.text}</Box>
            <Box>
              {confirming.lastCheck
                ? t(
                    "It is removed, with its last check, for every draft of this namespace and cannot be undone.",
                  )
                : t(
                    "It is removed for every draft of this namespace and cannot be undone.",
                  )}
            </Box>
          </SpaceBetween>
        </Modal>
      )}
    </SpaceBetween>
  );
}
