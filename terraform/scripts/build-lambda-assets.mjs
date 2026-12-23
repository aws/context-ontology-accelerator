#!/usr/bin/env node
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Builds the Lambda code zips of one CDK stack for its Terraform root, with the CDK itself.
 *
 *   node terraform/scripts/build-lambda-assets.mjs <stack-name> [cdk context args...]
 *   node terraform/scripts/build-lambda-assets.mjs namespace -c env=dev -c resource_prefix=coa
 *
 * Runs `cdk synth <prefix>-<env>-<stack-name> --exclusively` in infra/ (so the CDK bundles the
 * stack's assets exactly as `cdk deploy` would) into terraform/build/cdk.out, then zips the asset
 * directory of every AWS::Lambda::Function and AWS::Lambda::LayerVersion in the stack's template,
 * except inline-code (ZipFile) and prebuilt-image functions, which have no zip asset, to
 * terraform/build/<stack-name>/<construct id>.zip. The zips are deterministic (sorted entries,
 * fixed timestamps), so `source_code_hash` changes only when the code does. Pass the same
 * `-c key=value` context as the deploy; `env` and `resource_prefix` also pick the stack.
 */

import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import zlib from "node:zlib";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const buildDir = path.join(root, "terraform/build");
const cdkOut = path.join(buildDir, "cdk.out");

function fail(message) {
  console.error(`build-lambda-assets: ${message}`);
  process.exit(1);
}

const [stack, ...cdkArgs] = process.argv.slice(2);
if (!stack || stack.startsWith("-")) {
  fail("usage: build-lambda-assets.mjs <stack-name> [cdk context args...]");
}

// The context the CDK app resolves the stack id from (infra/bin/app.ts): `-c k=v`,
// `--context k=v` or `--context=k=v`, else cdk.json's env and DEFAULT_RESOURCE_PREFIX.
const context = {};
cdkArgs.forEach((arg, i) => {
  const kv = arg.startsWith("--context=")
    ? arg.slice("--context=".length)
    : arg === "-c" || arg === "--context"
      ? cdkArgs[i + 1]
      : undefined;
  if (kv?.includes("=")) {
    context[kv.slice(0, kv.indexOf("="))] = kv.slice(kv.indexOf("=") + 1);
  }
});
const env = context.env ?? JSON.parse(fs.readFileSync(path.join(root, "infra/cdk.json"), "utf8")).context.env;
const prefix =
  context.resource_prefix ??
  fs
    .readFileSync(path.join(root, "libs/ts-shared/src/constants.ts"), "utf8")
    .match(/DEFAULT_RESOURCE_PREFIX = "([^"]+)"/)?.[1];
if (!env || !prefix) {
  fail("could not resolve env and resource_prefix");
}
const stackId = `${prefix}-${env}-${stack}`;

try {
  execFileSync(
    "pnpm",
    ["--filter", "coa-infra", "exec", "cdk", "synth", stackId, "--exclusively", "--quiet", "-o", cdkOut, ...cdkArgs],
    { cwd: root, stdio: "inherit" },
  );
} catch {
  fail(`cdk synth ${stackId} failed (its output is above)`);
}

const artifact = JSON.parse(fs.readFileSync(path.join(cdkOut, "manifest.json"), "utf8")).artifacts[stackId];
if (!artifact) {
  fail(`stack ${stackId} is not in ${cdkOut}/manifest.json`);
}
const template = JSON.parse(fs.readFileSync(path.join(cdkOut, artifact.properties.templateFile), "utf8"));

/**
 * Files under dir as sorted [posix relative path, absolute path] pairs. Symlinks are followed;
 * a directory link back into its own ancestry fails instead of recursing forever.
 */
function listFiles(dir, rel = "", ancestors = new Set([fs.realpathSync(dir)])) {
  return fs
    .readdirSync(path.join(dir, rel))
    .flatMap((name) => {
      const relPath = rel ? `${rel}/${name}` : name;
      const abs = path.join(dir, relPath);
      if (!fs.statSync(abs).isDirectory()) {
        return [[relPath, abs]];
      }
      const real = fs.realpathSync(abs);
      if (ancestors.has(real)) {
        fail(`symlink loop in ${dir}: ${relPath} points back to ${real}`);
      }
      return listFiles(dir, relPath, new Set([...ancestors, real]));
    })
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
}

/**
 * A zip of the files under dir: sorted entries, every timestamp 1980-01-01 00:00, each entry
 * deflated unless that would make it larger (then stored).
 */
function zipDir(dir) {
  const DOS_DATE = (1 << 5) | 1; // 1980-01-01
  const parts = [];
  const central = [];
  let offset = 0;
  const files = listFiles(dir);
  if (files.length > 0xffff) {
    fail(`${dir} has ${files.length} files; this writer has no zip64`);
  }
  for (const [name, file] of files) {
    const data = fs.readFileSync(file);
    const deflated = zlib.deflateRawSync(data, { level: 9 });
    const method = deflated.length < data.length ? 8 : 0;
    const body = method === 8 ? deflated : data;
    const nameBuf = Buffer.from(name, "utf8");
    const crc = zlib.crc32(data);
    const mode = fs.statSync(file).mode & 0o111 ? 0o100755 : 0o100644;

    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4); // version needed
    local.writeUInt16LE(0x0800, 6); // UTF-8 names
    local.writeUInt16LE(method, 8);
    local.writeUInt16LE(0, 10); // time 00:00
    local.writeUInt16LE(DOS_DATE, 12);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(body.length, 18);
    local.writeUInt32LE(data.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    local.writeUInt16LE(0, 28);

    const entry = Buffer.alloc(46);
    entry.writeUInt32LE(0x02014b50, 0);
    entry.writeUInt16LE(0x0314, 4); // made by: unix, 2.0
    local.copy(entry, 6, 4, 30); // version needed .. name length, as in the local header
    entry.writeUInt32LE(mode * 0x10000, 38); // unix mode in the high 16 bits
    entry.writeUInt32LE(offset, 42);
    central.push(entry, nameBuf);

    parts.push(local, nameBuf, body);
    offset += local.length + nameBuf.length + body.length;
    if (offset > 0xffffffff) {
      fail(`${dir} zips past 4 GiB; this writer has no zip64`);
    }
  }
  const centralBuf = Buffer.concat(central);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(files.length, 8);
  end.writeUInt16LE(files.length, 10);
  end.writeUInt32LE(centralBuf.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...parts, centralBuf, end]);
}

const outDir = path.join(buildDir, stack);
fs.rmSync(outDir, { recursive: true, force: true });
fs.mkdirSync(outDir, { recursive: true });

const codeProperty = { "AWS::Lambda::Function": "Code", "AWS::Lambda::LayerVersion": "Content" };
const seen = new Map();
for (const [logicalId, resource] of Object.entries(template.Resources ?? {})) {
  const property = codeProperty[resource.Type];
  if (!property) {
    continue;
  }
  const cdkPath = resource.Metadata?.["aws:cdk:path"];
  if (!cdkPath) {
    fail(`${logicalId} has no aws:cdk:path metadata`);
  }
  // A construct's L1 child is "Resource": the id is its parent's (".../DeleteSourcesFn/Resource").
  const segments = cdkPath.split("/");
  const id = segments.at(-1) === "Resource" ? segments.at(-2) : segments.at(-1);
  if (resource.Properties?.[property]?.ZipFile !== undefined) {
    console.log(`skipped ${id}: inline code, nothing to zip`);
    continue;
  }
  // A prebuilt ECR image (DockerImageCode.fromEcr): the root names the image, nothing to zip.
  if (resource.Properties?.PackageType === "Image" && !resource.Metadata["aws:asset:path"]) {
    console.log(`skipped ${id}: prebuilt image, nothing to zip`);
    continue;
  }
  const asset = resource.Metadata["aws:asset:path"];
  if (!asset || resource.Properties?.PackageType === "Image") {
    fail(`${id} (${logicalId}) has no zip asset (aws:asset:path ${asset ?? "missing"})`);
  }
  if (seen.has(id)) {
    fail(`construct id ${id} is used by both ${seen.get(id)} and ${logicalId}`);
  }
  seen.set(id, logicalId);

  const assetPath = path.resolve(cdkOut, asset);
  const zip = fs.statSync(assetPath).isDirectory() ? zipDir(assetPath) : fs.readFileSync(assetPath);
  fs.writeFileSync(path.join(outDir, `${id}.zip`), zip);
  console.log(`${id}.zip  ${asset}  sha256 ${createHash("sha256").update(zip).digest("hex")}`);
}
