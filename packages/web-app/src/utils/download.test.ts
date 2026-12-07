// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect, vi, afterEach } from "vitest";
import { downloadBlob, downloadTextFile } from "./download";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** Stubs the object URL calls and captures the anchor the util clicks. */
function stubDownload() {
  const createObjectURL = vi.fn().mockReturnValue("blob:mock");
  const revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", { ...URL, createObjectURL, revokeObjectURL });
  const anchor = document.createElement("a");
  const click = vi.spyOn(anchor, "click").mockImplementation(() => {});
  const createElement = vi
    .spyOn(document, "createElement")
    .mockReturnValue(anchor);
  return { createObjectURL, revokeObjectURL, anchor, click, createElement };
}

describe("downloadBlob", () => {
  it("clicks an anchor with the download name and revokes the URL a while later", () => {
    vi.useFakeTimers();
    const download = stubDownload();
    const blob = new Blob(["zip"], { type: "application/zip" });

    downloadBlob("ns-v5.zip", blob);

    expect(download.createElement).toHaveBeenCalledWith("a");
    expect(download.createObjectURL).toHaveBeenCalledWith(blob);
    expect(download.anchor.download).toBe("ns-v5.zip");
    expect(download.anchor.href).toContain("blob:mock");
    expect(download.click).toHaveBeenCalledTimes(1);
    expect(document.body.contains(download.anchor)).toBe(false);
    // Not at once: a browser may still be reading a large blob.
    expect(download.revokeObjectURL).not.toHaveBeenCalled();
    vi.advanceTimersByTime(40_000);
    expect(download.revokeObjectURL).toHaveBeenCalledWith("blob:mock");
  });
});

describe("downloadTextFile", () => {
  it("downloads the text under the given name and cleans up", () => {
    vi.useFakeTimers();
    const download = stubDownload();

    downloadTextFile("policy.shapes.ttl", "@prefix sh: <> .");

    expect(download.anchor.download).toBe("policy.shapes.ttl");
    expect(download.click).toHaveBeenCalledTimes(1);
    vi.runAllTimers();
    // Object URL is revoked after the click to avoid leaking blobs.
    expect(download.revokeObjectURL).toHaveBeenCalledWith("blob:mock");
  });

  it("defaults to the turtle mime type and honors an override", () => {
    const blobs: Blob[] = [];
    const OriginalBlob = Blob;
    vi.stubGlobal(
      "Blob",
      class extends OriginalBlob {
        constructor(parts?: BlobPart[], options?: BlobPropertyBag) {
          super(parts, options);
          blobs.push(this);
        }
      },
    );
    stubDownload();

    downloadTextFile("a.ttl", "x");
    downloadTextFile("b.json", "y", "application/json");

    expect(blobs[0].type).toBe("text/turtle");
    expect(blobs[1].type).toBe("application/json");
  });
});
