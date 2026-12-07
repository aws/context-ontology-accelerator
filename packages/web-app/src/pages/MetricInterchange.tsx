// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useEffect, useMemo, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import FileUpload from "@cloudscape-design/components/file-upload";
import FormField from "@cloudscape-design/components/form-field";
import Modal from "@cloudscape-design/components/modal";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import {
  type InterchangeExport,
  type InterchangeFile,
  type InterchangeImportResult,
  type InterchangeFormat,
  interchangeFormat,
  useExportOssie,
  useImportInterchangeFile,
} from "../api-hooks/use-interchange";
import {
  METRIC_UPLOAD_MAX_BYTES,
  METRIC_UPLOAD_SIZE_ERROR,
} from "../api-hooks/metric-upload";
import { useListSources } from "../api-hooks/use-list-sources";
import { SourceType } from "@coa/control-plane-client";
import { ApiError, type ApiLoss } from "@components/ApiClientProvider";
import { useAppI18n, type AppTranslate } from "../i18n/LocaleProvider";
import { isForbiddenError } from "@utils";
import type { AppMessage } from "../i18n/appMessages";

export interface InterchangeResult {
  type: "success" | "warning" | "error";
  message: string;
}

const KIND_OF_FILE: Record<string, AppMessage> = {
  ".ossie.json": "SQL definitions",
  ".coa-native.json": "graph definitions",
};

const FORMAT_NAME: Record<Exclude<InterchangeFormat, "unknown">, AppMessage> = {
  osi: "OSI 1.0",
  ossie: "Ossie 0.2 (SQL definitions)",
  "coa-native": "COA-native (graph definitions)",
};

function described(file: InterchangeFile, t: AppTranslate): string {
  const suffix = Object.keys(KIND_OF_FILE).find((s) => file.name.endsWith(s));
  return suffix
    ? t("{file} ({kind})", { file: file.name, kind: t(KIND_OF_FILE[suffix]) })
    : file.name;
}

const LEGACY_REASONS = new Set(["legacy_metric", "fragment_metric"]);

function exportResult(
  { files, notExported }: InterchangeExport,
  t: AppTranslate,
): InterchangeResult {
  const values = {
    count: files.length,
    files: files.map((f) => described(f, t)).join(t(", ")),
  };
  const exported =
    files.length === 1
      ? t("Exported {count} file: {files}.", values)
      : t("Exported {count} files: {files}.", values);
  if (notExported.length === 0) return { type: "success", message: exported };
  const named = notExported
    .map((n) => `${n.object} (${n.reason})`)
    .join(t(", "));
  const legacy = notExported.some((n) => LEGACY_REASONS.has(n.reason))
    ? t(
        " These metrics are not included in the JSON export. Export them using OSI 1.0.",
      )
    : "";
  return {
    type: "warning",
    message: t("{exported} Not in either file: {named}.{legacy}", {
      exported,
      named,
      legacy,
    }),
  };
}

function download(file: InterchangeFile): void {
  const url = URL.createObjectURL(
    new Blob([file.content], { type: "application/json" }),
  );
  const a = document.createElement("a");
  a.href = url;
  a.download = file.name;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

/** Export's Ossie 0.2 and COA-native format: the whole namespace, one file per type, and the banner's result. */
export function useInterchangeExport(
  namespaceId: string,
  onResult: (result: InterchangeResult) => void,
) {
  const { t } = useAppI18n();
  const mutation = useExportOssie(namespaceId);
  const run = (onDone?: () => void) =>
    mutation.mutate(undefined, {
      onSuccess: (exported) => {
        exported.files.forEach(download);
        onResult(exportResult(exported, t));
        onDone?.();
      },
      onError: (err) =>
        onResult(
          isForbiddenError(err)
            ? {
                // Export carries source schema, so a schema-blind role is
                // denied it by design: a notice, not an error.
                type: "warning",
                message: t(
                  "Your role doesn't include access to source schemas, so metrics can't be exported.",
                ),
              }
            : {
                type: "error",
                message: t("Export failed: {error}", { error: err.message }),
              },
        ),
    });
  return { run, isPending: mutation.isPending };
}

/** The workspace's SQL sources, which an Ossie file's foreign datasets may go to. */
function useSqlSourceOptions(namespaceId: string) {
  const { data } = useListSources(namespaceId, SourceType.DATABASE);
  return useMemo(
    () =>
      (data?.pages.flatMap((p) => p.items ?? []) ?? [])
        .filter(
          (s) =>
            (s.status === "APPROVED" || s.status === "COMPLETED") &&
            s.sourceSubType !== "RDF_SPARQL",
        )
        .map((s) => ({
          value: s.sourceId ?? "",
          label: s.name ?? s.sourceId ?? "",
        })),
    [data],
  );
}

/** The format a chosen file declares, read once per file; "unreadable" when the file cannot be read, null while it
 *  is read. */
function useDetectedFormat(
  file: File | undefined,
): InterchangeFormat | "unreadable" | null {
  const [format, setFormat] = useState<InterchangeFormat | "unreadable" | null>(
    null,
  );
  useEffect(() => {
    setFormat(null);
    if (!file) return;
    let current = true;
    const detect = async () => {
      let detected: InterchangeFormat | "unreadable";
      try {
        detected = interchangeFormat(await file.text());
      } catch {
        detected = "unreadable";
      }
      if (current) setFormat(detected);
    };
    void detect();
    return () => {
      current = false;
    };
  }, [file]);
  return format;
}

/**
 * The one Import: the format is read from the file. An OSI 1.0 file goes to ``onImportOsi`` (the
 * metric list's OSI import, with its background job); an Ossie 0.2 or COA-native file to the interchange import.
 */
export const MetricImportModal: React.FC<{
  namespaceId: string;
  visible: boolean;
  onDismiss: () => void;
  onResult: (result: InterchangeResult) => void;
  onImportOsi: (file: File) => void;
  osiPending: boolean;
  osiError?: string;
}> = ({
  namespaceId,
  visible,
  onDismiss,
  onResult,
  onImportOsi,
  osiPending,
  osiError,
}) => {
  const { t } = useAppI18n();
  const importMutation = useImportInterchangeFile(namespaceId);
  const sourceOptions = useSqlSourceOptions(namespaceId);
  const [files, setFiles] = useState<File[]>([]);
  const [dataSourceId, setDataSourceId] = useState("");
  // The items a refused Ossie import would not store: shown until the user imports the rest or cancels.
  const [losses, setLosses] = useState<ApiLoss[]>([]);
  const oversized = files[0]?.size > METRIC_UPLOAD_MAX_BYTES;
  const detected = useDetectedFormat(oversized ? undefined : files[0]);
  const format = oversized ? null : detected;
  const knownFormat =
    format !== null && format !== "unknown" && format !== "unreadable";

  const close = () => {
    setFiles([]);
    setDataSourceId("");
    setLosses([]);
    importMutation.reset();
    onDismiss();
  };

  const succeeded = (result: InterchangeImportResult) => {
    close();
    const imported =
      result.format === "ossie"
        ? t("Imported {count} objects from an Ossie 0.2 file.", {
            count: result.imported,
          })
        : t("Imported {count} objects from a COA-native file.", {
            count: result.imported,
          });
    const named = (listed: ApiLoss[]) =>
      listed.map((loss) => `${loss.object} (${loss.message})`).join(t(", "));
    const warnings = result.warnings ?? [];
    const warned = warnings.length
      ? t(" Imported with warnings: {items}.", { items: named(warnings) })
      : "";
    if (!result.lost) {
      onResult(
        warned
          ? { type: "warning", message: `${imported}${warned}` }
          : { type: "success", message: imported },
      );
      return;
    }
    // Name every item not stored, whether the user accepted the previewed losses or a successful import reported them.
    const items = named(result.losses);
    const notStored =
      result.lost === 1
        ? t("{imported} 1 item was not stored: {items}.", { imported, items })
        : t("{imported} {count} items were not stored: {items}.", {
            imported,
            count: result.lost,
            items,
          });
    onResult({ type: "warning", message: `${notStored}${warned}` });
  };

  const failed = (err: Error) => {
    if (
      err instanceof ApiError &&
      err.losses.length > 0 &&
      losses.length === 0
    ) {
      setLosses(err.losses);
      return;
    }
    close();
    onResult({
      type: "error",
      message: t("Import failed: {error}", { error: err.message }),
    });
  };

  const runImport = () => {
    const file = files[0];
    if (!file || !knownFormat) return;
    if (format === "osi") {
      onImportOsi(file);
      return;
    }
    const input = {
      file,
      ...(format === "ossie" && dataSourceId ? { dataSourceId } : {}),
      ...(losses.length > 0 ? { acceptLosses: true } : {}),
    };
    importMutation.mutate(input, { onSuccess: succeeded, onError: failed });
  };

  const chooseFiles = (chosen: File[]) => {
    setFiles(chosen);
    setLosses([]);
    importMutation.reset();
  };

  const noTarget = {
    value: "",
    label: t("None (the file names its own sources)"),
  };
  const targetOptions = [noTarget, ...sourceOptions];

  return (
    <Modal
      visible={visible}
      onDismiss={close}
      header={t("Import metrics")}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={close}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              onClick={runImport}
              loading={importMutation.isPending || osiPending}
              disabled={!knownFormat}
            >
              {losses.length > 0 ? t("Import the rest") : t("Import")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        <FormField
          errorText={oversized ? t(METRIC_UPLOAD_SIZE_ERROR) : undefined}
          label={t("Metrics file")}
          description={t(
            "An OSI 1.0, Ossie 0.2 or COA-native file. The format is read from the file.",
          )}
        >
          <FileUpload
            value={files}
            onChange={({ detail }) => chooseFiles(detail.value)}
            accept=".json,.yaml,.yml"
            i18nStrings={{
              uploadButtonText: (multiple) =>
                multiple ? t("Choose files") : t("Choose file"),
              dropzoneText: (multiple) =>
                multiple ? t("Drop files to upload") : t("Drop file to upload"),
              removeFileAriaLabel: (fileIndex) =>
                t("Remove file {index}", { index: fileIndex + 1 }),
              limitShowFewer: t("Show fewer files"),
              limitShowMore: t("Show more files"),
              errorIconAriaLabel: t("Error"),
            }}
            constraintText={t(
              "Accepted format: .json, .yaml, .yml (OSI 1.0, Ossie 0.2 or COA-native)",
            )}
          />
        </FormField>
        {format === "unknown" && (
          <Alert type="error">
            {t(
              "The file is neither an OSI 1.0, an Ossie 0.2 nor a COA-native document.",
            )}
          </Alert>
        )}
        {format === "unreadable" && (
          <Alert type="error">
            {t("The file could not be read. Choose it again.")}
          </Alert>
        )}
        {knownFormat && (
          <Box>{t("Format: {format}", { format: t(FORMAT_NAME[format]) })}</Box>
        )}
        {format === "ossie" && (
          <FormField
            label={t("Target data source (optional)")}
            description={t(
              "Choose the data source in this namespace for datasets imported from another tool. A file exported from COA names its own sources.",
            )}
          >
            <Select
              selectedOption={
                targetOptions.find((o) => o.value === dataSourceId) ?? noTarget
              }
              onChange={({ detail }) => {
                // Losses were previewed for the target chosen then.
                setDataSourceId(detail.selectedOption.value ?? "");
                setLosses([]);
                importMutation.reset();
              }}
              options={targetOptions}
            />
          </FormField>
        )}
        {losses.length > 0 && (
          <Alert
            type="warning"
            header={
              losses.length === 1
                ? t("1 item in this file cannot be stored")
                : t("{count} items in this file cannot be stored", {
                    count: losses.length,
                  })
            }
          >
            <SpaceBetween size="xxs">
              <Box>
                {t(
                  "Nothing has been imported. Import the rest to store everything else, or cancel to import nothing.",
                )}
              </Box>
              <ul>
                {losses.map((loss) => (
                  <li key={`${loss.object}/${loss.path}`}>
                    {`${loss.object}: ${loss.message}`}
                  </li>
                ))}
              </ul>
            </SpaceBetween>
          </Alert>
        )}
        {importMutation.isError && losses.length === 0 && (
          <Alert type="error">
            {importMutation.error?.message ?? t("Import failed")}
          </Alert>
        )}
        {osiError && <Alert type="error">{osiError}</Alert>}
      </SpaceBetween>
    </Modal>
  );
};
