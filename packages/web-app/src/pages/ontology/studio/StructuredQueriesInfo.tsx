// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Popover from "@cloudscape-design/components/popover";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import { STRUCTURED_QUERIES } from "./studio-messages";

/**
 * An info icon that says what structured queries are, with the definition of
 * the designer's help. A popover rather than a link to the help: the Accept
 * dialog would cover the help drawer.
 */
export function StructuredQueriesInfo() {
  const { t } = useAppI18n();
  return (
    <Popover
      triggerType="custom"
      size="medium"
      dismissButton={false}
      renderWithPortal
      content={<Box variant="p">{t(STRUCTURED_QUERIES)}</Box>}
    >
      <Button
        variant="inline-icon"
        iconName="status-info"
        ariaLabel={t("What structured queries are")}
      />
    </Popover>
  );
}
