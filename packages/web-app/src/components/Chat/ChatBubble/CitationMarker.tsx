// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import Box from "@cloudscape-design/components/box";
import TextContent from "@cloudscape-design/components/text-content";
import Popover from "@cloudscape-design/components/popover";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import type { ResolvedCitation } from "./citations";

const MAX_BODY_CHARS = 600;

/**
 * A numbered marker for one cited source; its popover names the source and
 * shows the cited text: a query as code, a step answer or passage as Markdown.
 */
export function CitationMarker({ citation }: { citation: ResolvedCitation }) {
  const { t } = useAppI18n();
  const header = citation.unavailable
    ? t("Source not kept in a restored chat")
    : citation.kind === "sub"
      ? t("Step {n}: {question}", {
          n: citation.step ?? citation.number,
          question: citation.title,
        })
      : citation.kind === "sql"
        ? t("Database query {id}", { id: citation.title })
        : citation.title;
  const body =
    citation.body.length > MAX_BODY_CHARS
      ? `${citation.body.slice(0, MAX_BODY_CHARS)}…`
      : citation.body;
  return (
    <sup className="chat-citation">
      <Popover
        size="large"
        position="top"
        triggerType="text"
        dismissButton={false}
        // Outside the answer's paragraph, which cannot hold the popover's blocks.
        renderWithPortal
        header={header}
        content={
          citation.unavailable ? (
            <Box color="text-body-secondary" fontSize="body-s">
              {t("Run the question again to see its sources.")}
            </Box>
          ) : body ? (
            citation.kind === "sql" ? (
              <Box variant="code" fontSize="body-s">
                <span className="chat-citation-body">{body}</span>
              </Box>
            ) : (
              // A step answer or passage is Markdown (a step's rows arrive as a
              // table). No raw HTML is rendered, as in the answer itself.
              <div className="chat-citation-markdown">
                <TextContent>
                  <Markdown
                    remarkPlugins={[remarkGfm]}
                    // Passage text is untrusted: an image would make the browser fetch its URL.
                    disallowedElements={["img"]}
                    unwrapDisallowed
                  >
                    {body}
                  </Markdown>
                </TextContent>
              </div>
            )
          ) : (
            <Box color="text-body-secondary" fontSize="body-s">
              {t("No text for this source.")}
            </Box>
          )
        }
      >
        <span aria-label={t("Source {number}", { number: citation.number })}>
          [{citation.number}]
        </span>
      </Popover>
    </sup>
  );
}
