// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { GetOsiUploadUrlOutput } from "@coa/control-plane-client";
import type { ApiClient } from "@components/ApiClientProvider";

export const METRIC_UPLOAD_MAX_BYTES = 3 * 1024 * 1024;
export const METRIC_UPLOAD_SIZE_ERROR =
  "Metric files for upload must be 3 MiB or smaller.";

export async function uploadMetricFile(
  client: ApiClient,
  namespaceId: string,
  file: File,
): Promise<string> {
  if (file.size > METRIC_UPLOAD_MAX_BYTES)
    throw new Error(METRIC_UPLOAD_SIZE_ERROR);
  const { uploadUrl, s3Key } = await client.post<GetOsiUploadUrlOutput>(
    `/namespaces/${namespaceId}/import-osi/upload-url`,
    { filename: file.name.replace(/\.json$/i, ".yaml") },
  );
  if (!uploadUrl || !s3Key)
    throw new Error("The upload response is missing the URL or S3 key.");
  const response = await fetch(uploadUrl, {
    method: "PUT",
    body: file,
    headers: { "Content-Type": "application/x-yaml" },
  });
  if (!response.ok) throw new Error(`S3 upload failed: ${response.status}`);
  return s3Key;
}
