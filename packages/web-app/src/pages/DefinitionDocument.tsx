// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import {
  useDefinitionText,
  type DefinitionFormat,
} from "../api-hooks/use-graph-definitions";
import { useAppI18n } from "../i18n/LocaleProvider";
import { isOneOf } from "@utils/type-guards";
import "./pages.css";

const FORMATS: readonly DefinitionFormat[] = ["json", "yaml"];

/** A metric's "Definition (JSON/YAML)": the text its export route writes for that one metric, shown as it
 *  arrives, so it is byte-identical to the export. */
export const DefinitionDocument: React.FC<{
  pathFor: (format: DefinitionFormat) => string;
  testId: string;
}> = ({ pathFor, testId }) => {
  const { t } = useAppI18n();
  const [format, setFormat] = useState<DefinitionFormat>("json");
  const { data, isLoading, error } = useDefinitionText(pathFor(format));
  return (
    <SpaceBetween size="s">
      <Box variant="small">
        {t(
          "This metric exactly as its export writes it: the same file an export of this one metric holds.",
        )}
      </Box>
      <SegmentedControl
        label={t("Definition format")}
        selectedId={format}
        onChange={({ detail }) => {
          if (isOneOf(FORMATS, detail.selectedId)) setFormat(detail.selectedId);
        }}
        options={[
          { id: "json", text: "JSON" },
          { id: "yaml", text: "YAML" },
        ]}
      />
      {isLoading ? (
        <Spinner />
      ) : error ? (
        <Alert type="error">{error.message}</Alert>
      ) : (
        <Box variant="code">
          <pre data-testid={testId} className="coa-definition-text">
            {data}
          </pre>
        </Box>
      )}
    </SpaceBetween>
  );
};
