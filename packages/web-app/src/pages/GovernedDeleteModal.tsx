// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { ApiError } from "@components/ApiClientProvider";
import { isInUseError } from "@utils/errors";
import {
  useDeleteGovernedObject,
  type GovernedObjectKind,
} from "../api-hooks/use-graph-metric";
import { useAppI18n } from "../i18n/LocaleProvider";

/**
 * Delete one governed segment (by id) or governed metric (by name), the name typed to confirm. The routes' answers
 * in words: 404 (deleted elsewhere, or hidden from the caller), 409 with the service's reason (in use), 503 as a busy
 * service to retry, anything else as a failed delete.
 */
export const GovernedDeleteModal: React.FC<{
  namespaceId: string;
  kind: GovernedObjectKind;
  id: string;
  name: string;
  onClose: () => void;
  onDeleted: (name: string) => void;
}> = ({ namespaceId, kind, id, name, onClose, onDeleted }) => {
  const { t } = useAppI18n();
  const [typed, setTyped] = useState("");
  const remove = useDeleteGovernedObject(namespaceId, kind);
  const title =
    kind === "segment" ? t("Delete graph metric") : t("Delete metric");
  const failure = (e: Error) => {
    const status = e instanceof ApiError ? e.status : 0;
    if (status === 404)
      return t("“{name}” was not found; it may already have been deleted.", {
        name,
      });
    if (isInUseError(e))
      return t(
        "“{name}” can't be deleted because other metric definitions use it. Remove it from them first.",
        { name },
      );
    if (status === 409)
      return t("Cannot delete “{name}”: {message}", {
        name,
        message: e.message,
      });
    if (status === 503) return t("The service is busy; try again in a moment.");
    return t("Delete failed: {message}", { message: e.message });
  };
  return (
    <Modal
      visible
      onDismiss={onClose}
      header={title}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onClose}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              loading={remove.isPending}
              disabled={typed !== name || remove.isPending}
              onClick={() =>
                remove.mutate(id, {
                  onSuccess: () => onDeleted(name),
                })
              }
            >
              {t("Delete")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        <Box>
          {kind === "segment"
            ? t("Permanently delete graph metric {name}?", { name })
            : t("Permanently delete metric {name}?", { name })}{" "}
          {t("It is removed from this namespace. This cannot be undone.")}
        </Box>
        <FormField label={t("Type “{name}” to confirm", { name })}>
          <Input
            value={typed}
            onChange={({ detail }) => setTyped(detail.value)}
            placeholder={name}
          />
        </FormField>
        {remove.isError && remove.error && (
          <Alert type="error">{failure(remove.error)}</Alert>
        )}
      </SpaceBetween>
    </Modal>
  );
};
