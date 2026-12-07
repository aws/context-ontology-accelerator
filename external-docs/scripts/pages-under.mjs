// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { readdirSync } from "node:fs";
import { dirname, join, posix } from "node:path";
import { fileURLToPath } from "node:url";

export const contentDir = join(dirname(fileURLToPath(import.meta.url)), "..", "content");

// Every page under content/, as a path relative to it ("rules.md", "workflow-agents/guide.md").
export const pagesUnder = (dir = "") =>
  readdirSync(join(contentDir, dir), { withFileTypes: true }).flatMap((e) =>
    e.isDirectory() ? pagesUnder(posix.join(dir, e.name)) : e.name.endsWith(".md") ? [posix.join(dir, e.name)] : [],
  );
