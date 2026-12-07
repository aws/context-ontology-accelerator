// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * How long the object URL outlives the click. Revoking it at once can cancel a
 * large download in some browsers before they have read it.
 */
const REVOKE_AFTER_MS = 40_000;

/** Download a blob client-side via an object URL. */
export function downloadBlob(filename: string, blob: Blob): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  window.setTimeout(() => URL.revokeObjectURL(url), REVOKE_AFTER_MS);
}

/** Download a text file client-side via a Blob object URL. */
export function downloadTextFile(
  filename: string,
  text: string,
  mime = "text/turtle",
): void {
  downloadBlob(filename, new Blob([text], { type: mime }));
}
